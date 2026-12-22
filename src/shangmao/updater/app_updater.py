"""核心程序版本检测与受控安全升级工具（V21-WO-08）。

安全红线：
1. 远端 releases-manifest.json 强制 HTTPS + 防 SSRF + Ed25519 数字签名校验（Fail-Closed）；
2. 下载目标安装包（.whl）强制校验精确 SHA-256，绝不执行任何未签名远端脚本；
3. 升级落盘前强制自动执行 pg_dump 备份数据库到受限权限（0600）目录；
4. 升级后执行 alembic upgrade head 与 smb doctor 自检，任一步失败给出完整回滚恢复命令。
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.engine import make_url

import shangmao
from shangmao.config import Settings, config_directory, template_dir
from shangmao.updater.http_fetch import (
    MAX_MANIFEST_BYTES,
    RemoteFetchError,
    UnsafeSourceUrlError,
    safe_https_fetch_bytes,
    validate_https_source_url,
)
from shangmao.updater.pack_schema import parse_semver
from shangmao.updater.trust import (
    canonical_json_bytes,
    sha256_hex,
    verify_ed25519_signature,
)

DEFAULT_RELEASES_MANIFEST_URL = (
    "https://github.com/shangmao-bot/shangmao-bot/releases/latest/download/releases-manifest.json"
)
MAX_WHEEL_BYTES = 50 * 1024 * 1024  # 50 MiB
_CACHE_TTL_SECONDS = 6 * 3600


class AppUpdateError(ValueError):
    """核心程序版本检测、备份或受控升级异常。"""


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ReleaseEntry(_StrictModel):
    version: str = Field(min_length=5, max_length=32)
    published_at: str = Field(min_length=10, max_length=40)
    changelog: str = Field(default="", max_length=2000)
    release_notes_url: str = Field(default="", max_length=512)
    wheel_url: str = Field(min_length=12, max_length=512)
    mirror_wheel_url: str | None = Field(default=None, max_length=512)
    wheel_sha256: str = Field(min_length=64, max_length=64)
    min_python: str = Field(default="3.11", max_length=16)
    requires_migration: bool = True
    git_tag: str = Field(default="", max_length=64)

    @field_validator("version")
    @classmethod
    def _val_ver(cls, v: str) -> str:
        parse_semver(v)
        return v

    @field_validator("wheel_url")
    @classmethod
    def _val_wheel(cls, v: str) -> str:
        return validate_https_source_url(v)

    @field_validator("mirror_wheel_url")
    @classmethod
    def _val_mirror(cls, v: str | None) -> str | None:
        if not v:
            return None
        return validate_https_source_url(v)

    @field_validator("wheel_sha256")
    @classmethod
    def _val_sha(cls, v: str) -> str:
        low = v.lower()
        if len(low) != 64 or any(c not in "0123456789abcdef" for c in low):
            raise ValueError("wheel_sha256 必须为 64 位十六进制 SHA-256")
        return low


class ReleasesManifest(_StrictModel):
    """官方/镜像核心版本清单 releases-manifest.json（带 Ed25519 整体签名）。"""

    schema_version: Literal["1.0"] = "1.0"
    generated_at: str = Field(min_length=10, max_length=40)
    key_id: str = Field(min_length=2, max_length=64)
    signature: str = Field(min_length=40, max_length=256)
    latest: ReleaseEntry

    def unsigned_payload_bytes(self) -> bytes:
        data = self.model_dump(mode="json")
        data.pop("signature", None)
        return canonical_json_bytes(data)


@dataclass(frozen=True)
class AppUpdateCheckResult:
    current_version: str
    latest_version: str
    update_available: bool
    published_at: str
    changelog: str
    release_notes_url: str
    wheel_url: str
    mirror_wheel_url: str | None
    wheel_sha256: str
    requires_migration: bool
    git_tag: str
    signer_key_id: str
    checked_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "current_version": self.current_version,
            "latest_version": self.latest_version,
            "update_available": self.update_available,
            "published_at": self.published_at,
            "changelog": self.changelog,
            "release_notes_url": self.release_notes_url,
            "wheel_url": self.wheel_url,
            "mirror_wheel_url": self.mirror_wheel_url,
            "wheel_sha256": self.wheel_sha256,
            "requires_migration": self.requires_migration,
            "git_tag": self.git_tag,
            "signer_key_id": self.signer_key_id,
            "checked_at": self.checked_at,
        }


@dataclass(frozen=True)
class DatabaseBackupResult:
    backup_path: Path
    size_bytes: int
    sha256: str
    method: str  # "pg_dump" | "docker_compose_pg_dump"
    restore_command: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "backup_path": str(self.backup_path),
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "method": self.method,
            "restore_command": self.restore_command,
        }


@dataclass(frozen=True)
class AppUpgradeReport:
    ok: bool
    dry_run: bool
    from_version: str
    target_version: str
    status: str  # "up_to_date" | "dry_run_verified" | "upgraded" | "failed"
    backup: DatabaseBackupResult | None
    steps: list[dict[str, Any]]
    rollback_hints: list[str]
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "dry_run": self.dry_run,
            "from_version": self.from_version,
            "target_version": self.target_version,
            "status": self.status,
            "backup": self.backup.to_dict() if self.backup else None,
            "steps": list(self.steps),
            "rollback_hints": list(self.rollback_hints),
            "error": self.error,
        }


_CACHE_LOCK = threading.Lock()
_CACHED_CHECK: tuple[float, AppUpdateCheckResult] | None = None


def get_cached_app_update() -> AppUpdateCheckResult | None:
    """读取进程内缓存的最近一次核心版本检查结果（不触发外网请求）。"""
    with _CACHE_LOCK:
        if _CACHED_CHECK is None:
            return None
        ts, res = _CACHED_CHECK
        if time.monotonic() - ts > _CACHE_TTL_SECONDS:
            return None
        return res


def clear_cached_app_update() -> None:
    global _CACHED_CHECK
    with _CACHE_LOCK:
        _CACHED_CHECK = None


def verify_releases_manifest(
    raw_bytes: bytes,
    *,
    extra_pubkeys: dict[str, str] | None = None,
) -> tuple[ReleasesManifest, str]:
    """解析并验签 releases-manifest.json（Fail-Closed）。"""
    try:
        obj = json.loads(raw_bytes.decode("utf-8"))
        manifest = ReleasesManifest.model_validate(obj)
    except Exception as exc:
        raise AppUpdateError(f"核心版本清单 releases-manifest.json 格式非法：{exc}") from None
    signer = verify_ed25519_signature(
        manifest.unsigned_payload_bytes(),
        manifest.signature,
        key_id=manifest.key_id,
        extra_pubkeys=extra_pubkeys,
        purpose="board_pack",
    )
    return manifest, signer


def check_app_update(
    *,
    manifest_url: str | None = None,
    mirror_url: str | None = None,
    http_client: httpx.Client | None = None,
    extra_pubkeys: dict[str, str] | None = None,
    current_version: str | None = None,
    update_cache: bool = True,
) -> AppUpdateCheckResult:
    """拉取并验签官方/镜像核心版本清单，对比本机 shangmao.__version__。"""
    primary = validate_https_source_url(
        manifest_url
        or os.getenv("SMB_RELEASES_MANIFEST_URL")
        or DEFAULT_RELEASES_MANIFEST_URL
    )
    mirror_raw = (
        mirror_url if mirror_url is not None else (os.getenv("SMB_RELEASES_MIRROR_URL") or "")
    ).strip()
    urls = [primary]
    if mirror_raw:
        urls.append(validate_https_source_url(mirror_raw))

    raw_bytes: bytes | None = None
    last_err: Exception | None = None
    for url in urls:
        try:
            raw_bytes = safe_https_fetch_bytes(
                url, max_bytes=MAX_MANIFEST_BYTES, http_client=http_client
            )
            break
        except (RemoteFetchError, UnsafeSourceUrlError, ValueError, httpx.HTTPError) as exc:
            last_err = exc
    if raw_bytes is None:
        raise AppUpdateError(f"拉取核心版本清单失败：{last_err}") from None

    manifest, signer = verify_releases_manifest(raw_bytes, extra_pubkeys=extra_pubkeys)
    cur_ver = current_version or shangmao.__version__
    latest = manifest.latest
    has_update = parse_semver(latest.version) > parse_semver(cur_ver)

    result = AppUpdateCheckResult(
        current_version=cur_ver,
        latest_version=latest.version,
        update_available=has_update,
        published_at=latest.published_at,
        changelog=latest.changelog,
        release_notes_url=latest.release_notes_url,
        wheel_url=latest.wheel_url,
        mirror_wheel_url=latest.mirror_wheel_url,
        wheel_sha256=latest.wheel_sha256,
        requires_migration=latest.requires_migration,
        git_tag=latest.git_tag,
        signer_key_id=signer,
        checked_at=datetime.now(timezone.utc).isoformat(),
    )
    if update_cache:
        global _CACHED_CHECK
        with _CACHE_LOCK:
            _CACHED_CHECK = (time.monotonic(), result)
    return result


CommandRunner = Callable[..., subprocess.CompletedProcess[bytes]]


def default_backup_dir(config_dir: Path | None = None) -> Path:
    resolved = config_directory(config_dir)
    if resolved != template_dir():
        return resolved / "backups"
    return Path.home() / ".shangmao" / "backups"


def _repo_compose_file() -> Path | None:
    candidate = Path(__file__).resolve().parents[3] / "docker-compose.yml"
    return candidate if candidate.is_file() else None


def _compose_pg_dump_cmd(
    *,
    db_user: str,
    db_name: str,
    compose_project: str,
    compose_file: Path | None,
) -> tuple[list[str], str]:
    base_cmd = ["docker", "compose"]
    if compose_file is not None:
        base_cmd.extend(["-f", str(compose_file)])
    base_cmd.extend(["-p", compose_project])
    dump_cmd = [
        *base_cmd,
        "exec",
        "-T",
        "pg",
        "pg_dump",
        "-U",
        db_user,
        "-d",
        db_name,
        "--format=custom",
    ]
    restore_prefix = " ".join(base_cmd)
    restore_cmd = (
        f"{restore_prefix} exec -T pg pg_restore -U {db_user} -d {db_name} --clean --if-exists"
    )
    return dump_cmd, restore_cmd


def _write_backup_0600_bytes(out_file: Path, data: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(out_file), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
    except BaseException:
        with contextlib.suppress(OSError):
            out_file.unlink()
        raise


def _stream_cmd_to_0600_file(
    cmd: list[str],
    out_file: Path,
    *,
    env: dict[str, str],
) -> tuple[int, int, str, str]:
    """将 pg_dump 输出流式直写 0600 文件，避免大库整库读入内存导致 OOM。"""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(out_file), flags, 0o600)
    hasher = hashlib.sha256()
    size_bytes = 0
    stderr_chunks: list[bytes] = []
    try:
        with os.fdopen(fd, "wb") as fh:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
            assert proc.stdout is not None and proc.stderr is not None
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                fh.write(chunk)
                hasher.update(chunk)
                size_bytes += len(chunk)
            stderr_chunks.append(proc.stderr.read())
            rc = proc.wait()
            fh.flush()
            os.fsync(fh.fileno())
    except BaseException:
        with contextlib.suppress(OSError):
            out_file.unlink()
        raise
    stderr_txt = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
    if rc != 0 or size_bytes == 0:
        with contextlib.suppress(OSError):
            out_file.unlink()
    return rc, size_bytes, hasher.hexdigest(), stderr_txt


def _is_pg_dump_version_mismatch(stderr_txt: str) -> bool:
    low = (stderr_txt or "").lower()
    return "server version mismatch" in low or "version mismatch" in low or "版本不匹配" in low


def backup_database_with_pg_dump(
    backup_dir: Path,
    *,
    settings: Settings | None = None,
    runner: CommandRunner | None = None,
    compose_project: str | None = None,
) -> DatabaseBackupResult:
    """升级前强制执行 pg_dump 数据库备份（不打印密码、0600 独占创建、版本不匹配自动回退容器）。"""
    cfg = settings if settings is not None else Settings()
    url = make_url(cfg.migration_database_url)
    db_name = url.database or "shangmao"
    db_user = url.username or "postgres"
    db_host = url.host or "127.0.0.1"
    db_port = str(url.port or 5433)
    db_password = url.password or ""
    eff_compose = (
        compose_project
        or os.getenv("SMB_COMPOSE_PROJECT")
        or os.getenv("COMPOSE_PROJECT_NAME")
        or "shangmao-bot"
    ).strip()
    compose_file = _repo_compose_file()

    backup_dir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(backup_dir, 0o700)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_file = backup_dir / f"shangmao_{db_name}_{ts}.dump"

    env = dict(os.environ)
    if db_password:
        env["PGPASSWORD"] = db_password

    from shangmao.db.embedded_pg import find_embedded_pg_dump

    embedded_dump = find_embedded_pg_dump()
    pg_dump_bin = shutil.which("pg_dump") or (str(embedded_dump) if embedded_dump else None)
    compose_cmd, compose_restore_base = _compose_pg_dump_cmd(
        db_user=db_user,
        db_name=db_name,
        compose_project=eff_compose,
        compose_file=compose_file,
    )
    if pg_dump_bin:
        method = "pg_dump"
        cmd = [
            pg_dump_bin,
            "-h",
            db_host,
            "-p",
            db_port,
            "-U",
            db_user,
            "-d",
            db_name,
            "--format=custom",
        ]
        restore_cmd = (
            f"pg_restore -h {db_host} -p {db_port} -U {db_user} -d {db_name} "
            f"--clean --if-exists {out_file}"
        )
    elif runner is None and not shutil.which("docker"):
        raise AppUpdateError(
            "未检测到 pg_dump 或 docker 命令，无法自动导出数据库逻辑备份。"
            "若您使用免 Docker 内置 PostgreSQL，可先执行 `uv run smb db stop` 并打包备份实例"
            " `pg-data` 目录，或安装 PostgreSQL 客户端工具（含 pg_dump）后重试"
            " `uv run smb update apply`。"
        )
    else:
        method = "docker_compose_pg_dump"
        cmd = compose_cmd
        restore_cmd = f"{compose_restore_base} < {out_file}"

    if runner is not None:
        proc = runner(cmd, capture_output=True, env=env, check=False)
        stderr_txt = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
        if (
            proc.returncode != 0
            and method == "pg_dump"
            and _is_pg_dump_version_mismatch(stderr_txt)
        ):
            method = "docker_compose_pg_dump"
            cmd = compose_cmd
            restore_cmd = f"{compose_restore_base} < {out_file}"
            proc = runner(cmd, capture_output=True, env=env, check=False)
            stderr_txt = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
        if proc.returncode != 0 or not proc.stdout:
            err_msg = stderr_txt or "空输出"
            raise AppUpdateError(
                f"升级前数据库备份失败（{method} 退出码 {proc.returncode}）：{err_msg}。"
                "已中止升级，未改动当前程序与数据库。"
            )
        _write_backup_0600_bytes(out_file, proc.stdout)
        return DatabaseBackupResult(
            backup_path=out_file,
            size_bytes=len(proc.stdout),
            sha256=sha256_hex(proc.stdout),
            method=method,
            restore_command=restore_cmd,
        )

    rc, size_bytes, digest, stderr_txt = _stream_cmd_to_0600_file(cmd, out_file, env=env)
    if rc != 0 and method == "pg_dump" and _is_pg_dump_version_mismatch(stderr_txt):
        method = "docker_compose_pg_dump"
        cmd = compose_cmd
        restore_cmd = f"{compose_restore_base} < {out_file}"
        rc, size_bytes, digest, stderr_txt = _stream_cmd_to_0600_file(cmd, out_file, env=env)
    if rc != 0 or size_bytes == 0:
        raise AppUpdateError(
            f"升级前数据库备份失败（{method} 退出码 {rc}）：{stderr_txt or '空输出'}。"
            "已中止升级，未改动当前程序与数据库。"
        )
    return DatabaseBackupResult(
        backup_path=out_file,
        size_bytes=size_bytes,
        sha256=digest,
        method=method,
        restore_command=restore_cmd,
    )


def apply_app_update(
    *,
    manifest_url: str | None = None,
    mirror_url: str | None = None,
    backup_dir: Path | None = None,
    dry_run: bool = False,
    http_client: httpx.Client | None = None,
    extra_pubkeys: dict[str, str] | None = None,
    current_version: str | None = None,
    settings: Settings | None = None,
    runner: CommandRunner | None = None,
) -> AppUpgradeReport:
    """受控核心升级：验签清单 -> 核验 wheel 哈希 -> pg_dump 备份 -> 安装 -> 迁移 -> 自检。"""
    steps: list[dict[str, Any]] = []
    check_res = check_app_update(
        manifest_url=manifest_url,
        mirror_url=mirror_url,
        http_client=http_client,
        extra_pubkeys=extra_pubkeys,
        current_version=current_version,
        update_cache=True,
    )
    steps.append(
        {
            "step": "verify_manifest",
            "ok": True,
            "detail": (
                f"已验证签名清单（key={check_res.signer_key_id}），"
                f"当前 {check_res.current_version} -> 最新 {check_res.latest_version}"
            ),
        }
    )

    if not check_res.update_available:
        return AppUpgradeReport(
            ok=True,
            dry_run=dry_run,
            from_version=check_res.current_version,
            target_version=check_res.latest_version,
            status="up_to_date",
            backup=None,
            steps=steps,
            rollback_hints=[],
        )

    # 下载目标 wheel 并严格校验 SHA-256（绝不执行未签名远端脚本）
    dl_urls = [check_res.wheel_url]
    if check_res.mirror_wheel_url:
        dl_urls.append(check_res.mirror_wheel_url)
    wheel_bytes: bytes | None = None
    last_err: Exception | None = None
    for dl in dl_urls:
        try:
            wheel_bytes = safe_https_fetch_bytes(
                dl, max_bytes=MAX_WHEEL_BYTES, http_client=http_client
            )
            break
        except Exception as exc:
            last_err = exc
    if wheel_bytes is None:
        raise AppUpdateError(f"下载核心升级包失败：{last_err}") from None

    actual_sha = sha256_hex(wheel_bytes)
    if not hmac.compare_digest(actual_sha, check_res.wheel_sha256):
        raise AppUpdateError(
            "核心升级包 SHA-256 校验失败，安装包可能已损坏或被篡改，已拒绝安装"
        )
    steps.append(
        {
            "step": "verify_wheel_sha256",
            "ok": True,
            "detail": f"安装包体积 {len(wheel_bytes)} 字节，SHA-256 核验通过",
        }
    )

    if dry_run:
        return AppUpgradeReport(
            ok=True,
            dry_run=True,
            from_version=check_res.current_version,
            target_version=check_res.latest_version,
            status="dry_run_verified",
            backup=None,
            steps=steps,
            rollback_hints=[],
        )

    # 强制先做 pg_dump 数据库备份
    target_backup_dir = backup_dir if backup_dir is not None else default_backup_dir()
    backup_res = backup_database_with_pg_dump(
        target_backup_dir, settings=settings, runner=runner
    )
    steps.append(
        {
            "step": "pg_dump_backup",
            "ok": True,
            "detail": f"数据库已备份至 {backup_res.backup_path}（{backup_res.size_bytes} 字节）",
        }
    )

    rollback_hints = [
        f"1. 如需恢复数据库至升级前状态，请运行：{backup_res.restore_command}",
        f"2. 如需回退程序版本，请重装旧版 shangmao-bot=={check_res.current_version} 后重启服务。",
    ]
    run_cmd: CommandRunner = runner if runner is not None else subprocess.run

    def _resolve_wheel_install_cmd(wheel_path: Path) -> list[str] | None:
        if importlib.util.find_spec("pip") is not None:
            return [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--upgrade",
                "--no-deps",
                str(wheel_path),
            ]
        uv_bin = shutil.which("uv")
        if uv_bin:
            return [
                uv_bin,
                "pip",
                "install",
                "--python",
                sys.executable,
                "--upgrade",
                "--no-deps",
                str(wheel_path),
            ]
        return None

    with tempfile.TemporaryDirectory(prefix="smb_upgrade_") as tmp_dir:
        wheel_name = f"shangmao_bot-{check_res.latest_version}-py3-none-any.whl"
        wheel_path = Path(tmp_dir) / wheel_name
        wheel_path.write_bytes(wheel_bytes)

        install_cmd = _resolve_wheel_install_cmd(wheel_path)
        if install_cmd is None:
            err_msg = (
                "当前虚拟环境缺少 pip 且未找到 uv，无法安装升级包（未执行数据库迁移）。"
                "请先安装 uv 或改用 git checkout + uv sync 方式升级。"
            )
            steps.append({"step": "install_wheel", "ok": False, "detail": err_msg})
            return AppUpgradeReport(
                ok=False,
                dry_run=False,
                from_version=check_res.current_version,
                target_version=check_res.latest_version,
                status="failed",
                backup=backup_res,
                steps=steps,
                rollback_hints=rollback_hints,
                error=err_msg,
            )

        plan_cmds: list[tuple[str, list[str]]] = [
            ("install_wheel", install_cmd),
        ]
        if check_res.requires_migration:
            plan_cmds.append(
                ("alembic_upgrade", [sys.executable, "-m", "alembic", "upgrade", "head"])
            )
        plan_cmds.append(("doctor_check", [sys.executable, "-m", "shangmao.cli", "doctor"]))

        repo_cwd = _repo_compose_file()
        run_cwd = str(repo_cwd.parent) if (repo_cwd is not None and runner is None) else None

        for step_name, cmd in plan_cmds:
            eff_cmd = list(cmd)
            kwargs: dict[str, Any] = {"capture_output": True, "check": False}
            if step_name == "alembic_upgrade" and runner is None:
                # 在 wheel 安装完毕后，向新安装进程查询其自带 alembic.ini 路径，
                # 避免源码仓存在 docker-compose.yml 时静默跑旧目录迁移而漏升新 schema。
                probe = subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        (
                            "from shangmao.db.migrations import find_alembic_paths; "
                            "p, _ = find_alembic_paths(); print(p)"
                        ),
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                resolved_ini = probe.stdout.strip() if probe.returncode == 0 else ""
                if resolved_ini and Path(resolved_ini).is_file():
                    eff_cmd = [
                        sys.executable,
                        "-m",
                        "alembic",
                        "-c",
                        resolved_ini,
                        "upgrade",
                        "head",
                    ]
                    kwargs["cwd"] = str(Path(resolved_ini).parent)
                elif run_cwd is not None:
                    kwargs["cwd"] = run_cwd
            proc = run_cmd(eff_cmd, **kwargs)
            if proc.returncode != 0:
                err_out = (
                    (proc.stderr or b"").decode("utf-8", errors="replace").strip()
                    or (proc.stdout or b"").decode("utf-8", errors="replace").strip()
                )
                steps.append({"step": step_name, "ok": False, "detail": err_out[:400]})
                return AppUpgradeReport(
                    ok=False,
                    dry_run=False,
                    from_version=check_res.current_version,
                    target_version=check_res.latest_version,
                    status="failed",
                    backup=backup_res,
                    steps=steps,
                    rollback_hints=rollback_hints,
                    error=f"步骤 {step_name} 执行失败（退出码 {proc.returncode}）：{err_out[:300]}",
                )
            steps.append({"step": step_name, "ok": True, "detail": "执行通过"})

    return AppUpgradeReport(
        ok=True,
        dry_run=False,
        from_version=check_res.current_version,
        target_version=check_res.latest_version,
        status="upgraded",
        backup=backup_res,
        steps=steps,
        rollback_hints=rollback_hints,
    )
