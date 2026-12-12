"""免 Docker 便携原生 PostgreSQL 16 生命周期管理器（Windows / macOS / Linux）。

设计要点：
1. 零管理员权限、零 UAC、零 WSL2/Hyper-V：在用户受信任实例目录
   （--config-dir / SHANGMAO_HOME / ~/.shangmao）下载并校验便携 PG 16.16.0，仅监听 127.0.0.1；
2. 强完整性校验：所有平台产物均钉死字节大小与 SHA-256 摘要，先校验后解包，并拦截路径穿越；
3. 国内极速下载：优先阿里云 Maven 公共代理，失败自动回退 Maven Central，支持
   SMB_PG_BINARY_ARCHIVE 离线安装包；
4. Windows 安全防踩坑：
   - 非 ASCII 用户目录路径自动切至 C:\\Users\\Public\\.shangmao-pg\\<hash>，规避中文路径问题；
   - pg_ctl start 绝不使用 stdout/stderr PIPE，避免 Windows 子进程继承管道句柄导致永久卡死；
   - initdb 固定 --encoding=UTF8 --locale=C --auth=scram-sha-256 --pwfile=<0600 临时文件>；
5. 纯 Python psycopg 完成建库、smb_app/smb_staff/smb_sales 角色授权、pg_trgm 与可选 vector
   扩展初始化，不依赖 psql 二进制，完整保留 FORCE ROW LEVEL SECURITY 与全部数据隔离能力。
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import platform
import re
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql
from sqlalchemy.engine import make_url

from shangmao.config import Settings
from shangmao.instance_env import trusted_instance_dir

PG_VERSION = "16.16.0"
ALIYUN_MAVEN_BASE = "https://maven.aliyun.com/repository/public"
MAVEN_CENTRAL_BASE = "https://repo1.maven.org/maven2"
_GROUP_PATH = "io/zonky/test/postgres"
_MARKER_FILENAME = ".installed-ok"
_MANAGED_BLOCK_START = "# --- shangmao-embedded-pg start ---"
_MANAGED_BLOCK_END = "# --- shangmao-embedded-pg end ---"
_DB_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_-]{0,62}$")


class EmbeddedPgError(RuntimeError):
    """免 Docker 便携 PostgreSQL 初始化、启停或校验失败。"""


@dataclass(frozen=True)
class BinarySpec:
    platform_key: str
    artifact_id: str
    size_bytes: int
    sha256: str
    inner_txz_name: str

    @property
    def filename(self) -> str:
        return f"{self.artifact_id}-{PG_VERSION}.jar"

    @property
    def download_urls(self) -> tuple[str, str]:
        rel = f"{_GROUP_PATH}/{self.artifact_id}/{PG_VERSION}/{self.filename}"
        return (f"{ALIYUN_MAVEN_BASE}/{rel}", f"{MAVEN_CENTRAL_BASE}/{rel}")


EMBEDDED_PG_CATALOG: dict[str, BinarySpec] = {
    "windows-amd64": BinarySpec(
        platform_key="windows-amd64",
        artifact_id="embedded-postgres-binaries-windows-amd64",
        size_bytes=23547644,
        sha256="f9244f7a47415f8b777b6113b59209033de598965340926d992a70dcf3f557ad",
        inner_txz_name="postgres-windows-x86_64.txz",
    ),
    "darwin-arm64v8": BinarySpec(
        platform_key="darwin-arm64v8",
        artifact_id="embedded-postgres-binaries-darwin-arm64v8",
        size_bytes=61951880,
        sha256="f8c8cbd962a25a15e918fe094813a9ad48e6c99e0c9e93a1cf98b986cb840dd7",
        inner_txz_name="postgres-darwin-arm_64.txz",
    ),
    "darwin-amd64": BinarySpec(
        platform_key="darwin-amd64",
        artifact_id="embedded-postgres-binaries-darwin-amd64",
        size_bytes=61951880,
        sha256="551a49cfc9997905b271bc49e06e5e55f2874e1606d8ff88993700520addab30",
        inner_txz_name="postgres-darwin-x86_64.txz",
    ),
    "linux-amd64": BinarySpec(
        platform_key="linux-amd64",
        artifact_id="embedded-postgres-binaries-linux-amd64",
        size_bytes=14723129,
        sha256="585c1697098e5fbc8716b26901cdb3a829e6f3be5b5efa13dfe87b7e5cc55f5b",
        inner_txz_name="postgres-linux-x86_64.txz",
    ),
    "linux-arm64v8": BinarySpec(
        platform_key="linux-arm64v8",
        artifact_id="embedded-postgres-binaries-linux-arm64v8",
        size_bytes=13771171,
        sha256="7cdd4ec403fda0ddfceca8862efad3b319b2e45bf7bee63235c632b8d45e3536",
        inner_txz_name="postgres-linux-arm_64.txz",
    ),
}


@dataclass(frozen=True)
class EmbeddedPgPaths:
    instance_dir: Path
    pg_root: Path
    runtime_dir: Path
    data_dir: Path
    log_dir: Path
    socket_dir: Path | None
    ascii_fallback_used: bool

    def binary(self, name: str) -> Path:
        suffix = ".exe" if os.name == "nt" else ""
        return self.runtime_dir / "bin" / f"{name}{suffix}"


@dataclass(frozen=True)
class EmbeddedPgStatus:
    running: bool
    already_running: bool
    pg_version: str
    platform_key: str
    host: str
    port: int
    db_name: str
    pid: int | None
    runtime_dir: Path
    data_dir: Path
    log_file: Path
    ascii_fallback_used: bool
    vector_available: bool
    downloaded_binaries: bool

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "already_running": self.already_running,
            "pg_version": self.pg_version,
            "platform_key": self.platform_key,
            "host": self.host,
            "port": self.port,
            "db_name": self.db_name,
            "pid": self.pid,
            "runtime_dir": str(self.runtime_dir),
            "data_dir": str(self.data_dir),
            "log_file": str(self.log_file),
            "ascii_fallback_used": self.ascii_fallback_used,
            "vector_available": self.vector_available,
            "downloaded_binaries": self.downloaded_binaries,
        }


def detect_platform_key(
    *,
    system_name: str | None = None,
    machine_name: str | None = None,
) -> str:
    """将当前操作系统与 CPU 架构映射为固定白名单平台键。"""
    sys_low = (system_name or platform.system()).strip().lower()
    mach_low = (machine_name or platform.machine()).strip().lower()

    if sys_low == "windows":
        if mach_low in {"amd64", "x86_64", "x64"}:
            return "windows-amd64"
    elif sys_low == "darwin":
        if mach_low in {"arm64", "aarch64", "arm64v8"}:
            return "darwin-arm64v8"
        if mach_low in {"x86_64", "amd64"}:
            return "darwin-amd64"
    elif sys_low == "linux":
        if mach_low in {"x86_64", "amd64"}:
            return "linux-amd64"
        if mach_low in {"aarch64", "arm64", "arm64v8"}:
            return "linux-arm64v8"

    raise EmbeddedPgError(
        f"当前系统架构暂不支持免 Docker 内置 PostgreSQL 16（system={sys_low}, arch={mach_low}）。"
        "请改用系统本机 PostgreSQL 16 或 Docker Compose。"
    )


def resolve_embedded_pg_paths(
    config_dir: Path | None = None,
    *,
    is_windows: bool | None = None,
    public_root: Path | None = None,
) -> EmbeddedPgPaths:
    """解析受信任实例目录及免 Docker PG 运行时/数据/日志路径。"""
    instance_dir = trusted_instance_dir(config_dir)
    if instance_dir.is_symlink():
        raise EmbeddedPgError(f"安全拦截：实例目录不得为符号链接（{instance_dir}）")

    win_mode = (os.name == "nt") if is_windows is None else is_windows
    ascii_fallback_used = False
    pg_root = instance_dir
    if win_mode and not str(instance_dir).isascii():
        digest = hashlib.sha256(str(instance_dir).encode("utf-8")).hexdigest()[:12]
        pub = public_root or Path(os.environ.get("PUBLIC", r"C:\Users\Public"))
        pg_root = pub / ".shangmao-pg" / digest
        ascii_fallback_used = True

    runtime_dir = pg_root / "pg-runtime" / PG_VERSION
    data_dir = pg_root / "pg-data"
    log_dir = pg_root / "pg-logs"

    socket_dir: Path | None = None
    if not win_mode:
        candidate = pg_root / "pg-run"
        # macOS Unix Domain Socket 路径上限 104 字节，需给 /.s.PGSQL.65535.lock 预留空间
        if len(str(candidate).encode("utf-8")) <= 76:
            socket_dir = candidate
        else:
            digest = hashlib.sha256(str(data_dir).encode("utf-8")).hexdigest()[:10]
            tmp_base = Path("/tmp") if Path("/tmp").is_dir() else Path(tempfile.gettempdir())
            socket_dir = tmp_base / f"smb-pg-{digest}"

    return EmbeddedPgPaths(
        instance_dir=instance_dir,
        pg_root=pg_root,
        runtime_dir=runtime_dir,
        data_dir=data_dir,
        log_dir=log_dir,
        socket_dir=socket_dir,
        ascii_fallback_used=ascii_fallback_used,
    )


def _assert_not_root() -> None:
    if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() == 0:
        raise EmbeddedPgError(
            "安全与运行拦截：PostgreSQL 不能以 root 身份启动，"
            "请切换到普通用户后执行 `uv run smb db start`。"
        )


def _restrict_windows_dir_acl(target_dir: Path) -> None:
    """Windows 公用回退目录下收紧 NTFS ACL 仅允许当前用户完全控制（尽力加固）。"""
    if os.name != "nt":
        return
    username = (os.environ.get("USERNAME") or "").strip()
    if not username:
        return
    domain = (os.environ.get("USERDOMAIN") or "").strip()
    principal = f"{domain}\\{username}" if domain else username
    icacls = shutil.which("icacls")
    if not icacls:
        return
    with contextlib.suppress(OSError):
        subprocess.run(
            [icacls, str(target_dir), "/inheritance:r", "/grant:r", f"{principal}:(OI)(CI)F"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
        )


def _sha256_file(path: Path) -> tuple[int, str]:
    h = hashlib.sha256()
    total = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
            total += len(chunk)
    return total, h.hexdigest().lower()


def _verify_archive_integrity(archive_path: Path, spec: BinarySpec, source_label: str) -> None:
    if not archive_path.is_file():
        raise EmbeddedPgError(f"便携 PostgreSQL 安装包不存在：{archive_path}")
    size_bytes, digest = _sha256_file(archive_path)
    if size_bytes != spec.size_bytes:
        raise EmbeddedPgError(
            f"便携 PostgreSQL 包体积校验失败（来源={source_label}）："
            f"期望 {spec.size_bytes} 字节，实际 {size_bytes} 字节。"
        )
    if digest != spec.sha256:
        raise EmbeddedPgError(
            f"便携 PostgreSQL 包 SHA-256 校验失败（来源={source_label}）："
            f"期望 {spec.sha256}，实际 {digest}。已拒绝解包。"
        )


def _safe_extract_txz_stream(txz_stream: Any, staging_dir: Path) -> None:
    staging_root = staging_dir.resolve()
    with tarfile.open(fileobj=txz_stream, mode="r:xz") as tf:
        members = tf.getmembers()
        for member in members:
            raw_name = member.name
            if not raw_name or raw_name == ".":
                continue
            if raw_name.startswith(("/", "\\")) or (len(raw_name) >= 2 and raw_name[1] == ":"):
                raise EmbeddedPgError(f"安全拦截：安装包内含非法绝对路径条目：{raw_name!r}")
            parts = Path(raw_name.replace("\\", "/")).parts
            if ".." in parts:
                raise EmbeddedPgError(f"安全拦截：安装包内含路径穿越条目：{raw_name!r}")
            dest_path = (staging_root / Path(*parts)).resolve()
            if not dest_path.is_relative_to(staging_root):
                raise EmbeddedPgError(f"安全拦截：解包目标越界：{raw_name!r}")
            if member.issym():
                link_target = member.linkname
                if (
                    link_target.startswith(("/", "\\"))
                    or (len(link_target) >= 2 and link_target[1] == ":")
                    or not (dest_path.parent / link_target).resolve().is_relative_to(staging_root)
                ):
                    raise EmbeddedPgError(
                        f"安全拦截：安装包内含越界符号链接：{raw_name!r} -> {link_target!r}"
                    )
            elif member.islnk():
                link_target = member.linkname
                if (
                    link_target.startswith(("/", "\\"))
                    or (len(link_target) >= 2 and link_target[1] == ":")
                    or not (staging_root / link_target).resolve().is_relative_to(staging_root)
                ):
                    raise EmbeddedPgError(
                        f"安全拦截：安装包内含越界硬链接：{raw_name!r} -> {link_target!r}"
                    )
            elif member.isdev() or member.ischr() or member.isblk() or member.isfifo():
                raise EmbeddedPgError(f"安全拦截：安装包内含设备/FIFO 特殊条目：{raw_name!r}")
        if hasattr(tarfile, "tar_filter"):
            tf.extractall(path=staging_root, members=members, filter="tar")
        else:
            tf.extractall(path=staging_root, members=members)


def unpack_verified_jar_archive(
    archive_path: Path,
    spec: BinarySpec,
    runtime_dir: Path,
    *,
    source_label: str,
) -> None:
    """校验 SHA-256 后从 Zonky .jar 中安全提取内置 PostgreSQL 16 到目标目录。"""
    _verify_archive_integrity(archive_path, spec, source_label)
    runtime_dir.parent.mkdir(parents=True, exist_ok=True)

    staging_dir = Path(
        tempfile.mkdtemp(prefix=f".staging-{PG_VERSION}-", dir=str(runtime_dir.parent))
    )
    try:
        with zipfile.ZipFile(archive_path, "r") as zf:
            names = zf.namelist()
            if spec.inner_txz_name in names:
                txz_entry = spec.inner_txz_name
            else:
                txz_candidates = [n for n in names if n.endswith(".txz")]
                if len(txz_candidates) != 1:
                    raise EmbeddedPgError(
                        f"便携 PostgreSQL 包结构异常：未找到 {spec.inner_txz_name}"
                    )
                txz_entry = txz_candidates[0]
            with zf.open(txz_entry, "r") as txz_stream:
                _safe_extract_txz_stream(txz_stream, staging_dir)

        suffix = ".exe" if os.name == "nt" else ""
        for req_bin in ("initdb", "pg_ctl", "postgres"):
            bin_path = staging_dir / "bin" / f"{req_bin}{suffix}"
            if not bin_path.is_file():
                raise EmbeddedPgError(f"解包后缺少必需可执行文件：{bin_path}")

        if os.name != "nt":
            bin_dir = staging_dir / "bin"
            for item in bin_dir.iterdir():
                if item.is_file() and not item.is_symlink():
                    os.chmod(item, os.stat(item).st_mode | 0o755)

        marker = staging_dir / _MARKER_FILENAME
        marker.write_text(f"{PG_VERSION}:{spec.sha256}\n", encoding="utf-8")

        backup_old: Path | None = None
        if runtime_dir.exists():
            backup_old = runtime_dir.parent / f".old-{PG_VERSION}-{os.getpid()}"
            if backup_old.exists():
                shutil.rmtree(backup_old, ignore_errors=True)
            os.replace(runtime_dir, backup_old)
        try:
            os.replace(staging_dir, runtime_dir)
        except Exception:
            if backup_old is not None and backup_old.exists() and not runtime_dir.exists():
                os.replace(backup_old, runtime_dir)
            raise
        if backup_old is not None and backup_old.exists():
            shutil.rmtree(backup_old, ignore_errors=True)
    finally:
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)


def _download_file(url: str, dest: Path, expected_max_bytes: int, timeout: float = 90.0) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": f"shangmao-bot/{PG_VERSION}"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        total = 0
        with dest.open("wb") as out:
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > expected_max_bytes + 1024 * 1024:
                    raise EmbeddedPgError(f"下载体积超出预期上限：{url}")
                out.write(chunk)


def _binaries_ready(paths: EmbeddedPgPaths, spec: BinarySpec) -> bool:
    marker = paths.runtime_dir / _MARKER_FILENAME
    if not marker.is_file():
        return False
    try:
        content = marker.read_text(encoding="utf-8").strip()
    except OSError:
        return False
    if content != f"{PG_VERSION}:{spec.sha256}":
        return False
    return all(paths.binary(name).is_file() for name in ("initdb", "pg_ctl", "postgres"))


def ensure_pg_binaries(
    paths: EmbeddedPgPaths,
    *,
    platform_key: str | None = None,
) -> tuple[str, bool]:
    """确保便携 PG16 可执行文件已就绪并完成 SHA-256 校验；返回 (platform_key, downloaded)。"""
    pkey = platform_key or detect_platform_key()
    spec = EMBEDDED_PG_CATALOG[pkey]
    if _binaries_ready(paths, spec):
        return pkey, False

    paths.runtime_dir.parent.mkdir(parents=True, exist_ok=True)
    offline_override = (os.environ.get("SMB_PG_BINARY_ARCHIVE") or "").strip()
    if offline_override:
        archive_path = Path(offline_override).expanduser().resolve()
        unpack_verified_jar_archive(
            archive_path, spec, paths.runtime_dir, source_label="SMB_PG_BINARY_ARCHIVE"
        )
        return pkey, True

    fd, tmp_name = tempfile.mkstemp(prefix=f".dl-{pkey}-", suffix=".jar", dir=str(paths.pg_root))
    os.close(fd)
    tmp_jar = Path(tmp_name)
    errors: list[str] = []
    try:
        for url in spec.download_urls:
            try:
                _download_file(url, tmp_jar, expected_max_bytes=spec.size_bytes)
                unpack_verified_jar_archive(
                    tmp_jar, spec, paths.runtime_dir, source_label=url
                )
                return pkey, True
            except (urllib.error.URLError, TimeoutError, OSError, EmbeddedPgError) as exc:
                errors.append(f"{url} -> {exc}")
                continue
    finally:
        with contextlib.suppress(OSError):
            tmp_jar.unlink()

    raise EmbeddedPgError(
        "未能自动下载并校验免 Docker 便携 PostgreSQL 16 运行时。\n"
        + "\n".join(f"- {e}" for e in errors)
        + "\n排查建议：检查网络后重试，或提前下载上述 .jar 包并设置"
        " SMB_PG_BINARY_ARCHIVE=<本地路径>。"
    )


def find_embedded_pg_dump(config_dir: Path | None = None) -> Path | None:
    """若便携 PG 运行时内含 pg_dump，返回其路径；Zonky 精简包默认不含并返回 None。"""
    paths = resolve_embedded_pg_paths(config_dir)
    cand = paths.binary("pg_dump")
    return cand if cand.is_file() else None


def _pg_subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    env["LANG"] = "C"
    env["TZ"] = "UTC"
    if sys.platform.startswith("win"):
        env["PYTHONUTF8"] = "1"
    return env


def _create_0600_pwfile(secret: str, parent_dir: Path) -> Path:
    parent_dir.mkdir(parents=True, exist_ok=True)
    for _ in range(16):
        cand = parent_dir / f".pw-{os.getpid()}-{os.urandom(6).hex()}"
        try:
            fd = os.open(
                cand,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
            try:
                os.write(fd, secret.encode("utf-8"))
            finally:
                os.close(fd)
            return cand
        except FileExistsError:
            continue
    raise EmbeddedPgError("无法创建临时密码文件用于 initdb")


def render_managed_pg_conf_block(*, port: int, socket_dir: Path | None) -> str:
    """生成由啄客AI托管的 postgresql.conf 片段，统一仅监听 127.0.0.1。"""
    sock_val = "" if socket_dir is None else str(socket_dir).replace("\\", "/").replace("'", "''")
    lines = [
        _MANAGED_BLOCK_START,
        "listen_addresses = '127.0.0.1'",
        f"port = {int(port)}",
        "max_connections = 64",
        "shared_buffers = '128MB'",
        "log_timezone = 'UTC'",
        "timezone = 'UTC'",
        f"unix_socket_directories = '{sock_val}'",
        _MANAGED_BLOCK_END,
        "",
    ]
    return "\n".join(lines)


def _apply_managed_conf(paths: EmbeddedPgPaths, *, port: int) -> None:
    conf_path = paths.data_dir / "postgresql.conf"
    if not conf_path.is_file():
        raise EmbeddedPgError(f"数据目录缺少 postgresql.conf：{conf_path}")
    raw = conf_path.read_text(encoding="utf-8", errors="replace")
    pattern = re.compile(
        re.escape(_MANAGED_BLOCK_START) + r".*?" + re.escape(_MANAGED_BLOCK_END) + r"\n?",
        re.DOTALL,
    )
    cleaned = pattern.sub("", raw).rstrip()
    if paths.socket_dir is not None:
        paths.socket_dir.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            with contextlib.suppress(OSError):
                os.chmod(paths.socket_dir, 0o700)
    block = render_managed_pg_conf_block(port=port, socket_dir=paths.socket_dir)
    conf_path.write_text(f"{cleaned}\n\n{block}", encoding="utf-8")


def _tail_text(path: Path, max_lines: int = 35) -> str:
    if not path.is_file():
        return ""
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(lines[-max_lines:])


def _port_is_open(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.35)
        return sock.connect_ex((host, port)) == 0


def _read_postmaster_pid_port(data_dir: Path) -> tuple[int | None, int | None]:
    pid_file = data_dir / "postmaster.pid"
    if not pid_file.is_file():
        return None, None
    lines = pid_file.read_text(encoding="utf-8", errors="replace").splitlines()
    pid = int(lines[0].strip()) if len(lines) >= 1 and lines[0].strip().isdigit() else None
    port = int(lines[3].strip()) if len(lines) >= 4 and lines[3].strip().isdigit() else None
    return pid, port


def _pg_ctl_is_running(paths: EmbeddedPgPaths) -> tuple[bool, int | None, int | None]:
    pg_ctl = paths.binary("pg_ctl")
    if not pg_ctl.is_file() or not (paths.data_dir / "PG_VERSION").is_file():
        return False, None, None
    proc = subprocess.run(
        [str(pg_ctl), "-D", str(paths.data_dir), "status"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env=_pg_subprocess_env(),
    )
    if proc.returncode != 0:
        return False, None, None
    pid, port = _read_postmaster_pid_port(paths.data_dir)
    return True, pid, port


def _bootstrap_db_and_roles(
    *,
    host: str,
    port: int,
    db_name: str,
    super_password: str,
    app_password: str,
) -> bool:
    """用纯 Python psycopg 幂等建库、创建 smb_app/smb_staff/smb_sales 与默认权限。"""
    if not _DB_NAME_RE.fullmatch(db_name):
        raise EmbeddedPgError(f"非法的数据库名：{db_name!r}")

    with psycopg.connect(
        host=host,
        port=port,
        user="postgres",
        password=super_password,
        dbname="postgres",
        autocommit=True,
        connect_timeout=5,
    ) as maint_conn:
        exists = maint_conn.execute(
            "SELECT 1 FROM pg_database WHERE datname = %s",
            (db_name,),
        ).fetchone()
        if not exists:
            maint_conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))

    vector_available = False
    with psycopg.connect(
        host=host,
        port=port,
        user="postgres",
        password=super_password,
        dbname=db_name,
        autocommit=True,
        connect_timeout=5,
    ) as db_conn:
        has_app = db_conn.execute(
            "SELECT 1 FROM pg_roles WHERE rolname = 'smb_app'"
        ).fetchone()
        if not has_app:
            db_conn.execute(
                sql.SQL(
                    "CREATE ROLE smb_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                    "NOBYPASSRLS NOINHERIT PASSWORD {}"
                ).format(sql.Literal(app_password))
            )
        else:
            db_conn.execute(
                sql.SQL(
                    "ALTER ROLE smb_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                    "NOBYPASSRLS NOINHERIT PASSWORD {}"
                ).format(sql.Literal(app_password))
            )

        for grp in ("smb_staff", "smb_sales"):
            has_grp = db_conn.execute(
                "SELECT 1 FROM pg_roles WHERE rolname = %s",
                (grp,),
            ).fetchone()
            if not has_grp:
                db_conn.execute(
                    sql.SQL("CREATE ROLE {} NOLOGIN NOBYPASSRLS").format(sql.Identifier(grp))
                )

        db_conn.execute("GRANT smb_staff, smb_sales TO smb_app WITH INHERIT FALSE, SET TRUE")
        db_conn.execute(
            sql.SQL("GRANT CONNECT, TEMP ON DATABASE {} TO smb_app").format(sql.Identifier(db_name))
        )
        db_conn.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
        has_vec = db_conn.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'vector')"
        ).fetchone()
        if has_vec and has_vec[0]:
            db_conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
            vector_available = True

        db_conn.execute("GRANT USAGE ON SCHEMA public TO smb_app, smb_staff, smb_sales")
        # 严格对齐 deploy/pg-init/10_roles.sql 与 0018/0030 最小权限原则：
        # smb_app 仅作 NOINHERIT 登录角色，不持表/序列直访权限，并回收存量历史误授权限。
        db_conn.execute("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM smb_app")
        db_conn.execute("REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM smb_app")
        db_conn.execute(
            "ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public "
            "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO smb_staff"
        )
        db_conn.execute(
            "ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public "
            "GRANT USAGE, SELECT ON SEQUENCES TO smb_staff"
        )

    # 校验受限角色 smb_app 实连可用
    with psycopg.connect(
        host=host,
        port=port,
        user="smb_app",
        password=app_password,
        dbname=db_name,
        connect_timeout=5,
    ) as app_conn:
        row = app_conn.execute("SELECT 1").fetchone()
        if not row or row[0] != 1:
            raise EmbeddedPgError("smb_app 角色连接校验未通过")

    return vector_available


def _resolve_target_params(
    *,
    pg_port: int | None,
    db_name: str | None,
) -> tuple[str, int, str, str, str]:
    settings = Settings()
    url = make_url(settings.database_url)
    eff_host = "127.0.0.1"
    eff_port = int(pg_port if pg_port is not None else (url.port or settings.db_port))
    eff_db = (db_name or settings.db_name or "shangmao").strip()
    super_pw = os.environ.get("SMB_PG_SUPER_PASSWORD") or "shangmao_local_dev"
    app_pw = os.environ.get("SMB_PG_APP_PASSWORD") or "smb_app_local_dev"
    return eff_host, eff_port, eff_db, super_pw, app_pw


def start_embedded_pg(
    *,
    config_dir: Path | None = None,
    pg_port: int | None = None,
    db_name: str | None = None,
) -> EmbeddedPgStatus:
    """下载/校验便携 PG16，初始化并后台启动本地 127.0.0.1 数据库，完成角色授权。"""
    _assert_not_root()
    paths = resolve_embedded_pg_paths(config_dir)
    paths.pg_root.mkdir(parents=True, exist_ok=True)
    if os.name == "nt" and paths.ascii_fallback_used:
        _restrict_windows_dir_acl(paths.pg_root)
    paths.log_dir.mkdir(parents=True, exist_ok=True)

    host, port, eff_db, super_pw, app_pw = _resolve_target_params(pg_port=pg_port, db_name=db_name)
    pkey, downloaded = ensure_pg_binaries(paths)
    pg_log = paths.log_dir / "postgres.log"
    ctl_log = paths.log_dir / "pg_ctl.log"

    running, running_pid, running_port = _pg_ctl_is_running(paths)
    already_running = False
    if running:
        actual_port = running_port or port
        if actual_port != port:
            raise EmbeddedPgError(
                f"内置数据库已在运行但端口不一致（运行中={actual_port}，请求={port}）。"
                f"请先执行 `uv run smb db stop` 后再以 `--pg-port {port}` 启动。"
            )
        already_running = True
    else:
        if _port_is_open(host, port):
            raise EmbeddedPgError(
                f"端口 {host}:{port} 已被其他进程占用。"
                f"请先执行 `uv run smb setup-security --pg-port <空闲端口> --skip-db-alter`，"
                "再改用空闲端口启动数据库。"
            )

        if not (paths.data_dir / "PG_VERSION").is_file():
            if paths.data_dir.exists() and any(paths.data_dir.iterdir()):
                raise EmbeddedPgError(
                    f"数据目录 {paths.data_dir} 非空但缺少 PG_VERSION，为防误覆盖已中止初始化。"
                )
            paths.data_dir.parent.mkdir(parents=True, exist_ok=True)
            pwfile = _create_0600_pwfile(super_pw, paths.pg_root)
            try:
                init_proc = subprocess.run(
                    [
                        str(paths.binary("initdb")),
                        "-D",
                        str(paths.data_dir),
                        "-U",
                        "postgres",
                        "--encoding=UTF8",
                        "--locale=C",
                        "--auth=scram-sha-256",
                        f"--pwfile={pwfile}",
                    ],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                    env=_pg_subprocess_env(),
                )
                if init_proc.returncode != 0:
                    raise EmbeddedPgError(
                        f"initdb 初始化数据库目录失败（退出码 {init_proc.returncode}）：\n"
                        f"{init_proc.stdout}\n{init_proc.stderr}"
                    )
            finally:
                with contextlib.suppress(OSError):
                    pwfile.unlink()
            if os.name != "nt":
                with contextlib.suppress(OSError):
                    os.chmod(paths.data_dir, stat.S_IRWXU)

        _apply_managed_conf(paths, port=port)

        # Windows 关键要求：pg_ctl start 绝不使用 PIPE，避免子进程 postgres.exe 继承管道导致卡死
        with ctl_log.open("ab") as ctl_fh:
            start_proc = subprocess.run(
                [
                    str(paths.binary("pg_ctl")),
                    "-D",
                    str(paths.data_dir),
                    "-l",
                    str(pg_log),
                    "-w",
                    "-t",
                    "30",
                    "start",
                ],
                stdin=subprocess.DEVNULL,
                stdout=ctl_fh,
                stderr=subprocess.STDOUT,
                # Windows 关闭启动终端会终止同一控制台里的数据库，Web 仍可能存活。
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                close_fds=True,
                check=False,
                env=_pg_subprocess_env(),
            )
        if start_proc.returncode != 0:
            raise EmbeddedPgError(
                f"pg_ctl 启动 PostgreSQL 16 失败（退出码 {start_proc.returncode}）。\n"
                f"--- pg_ctl.log ---\n{_tail_text(ctl_log)}\n"
                f"--- postgres.log ---\n{_tail_text(pg_log)}"
            )
        running, running_pid, _ = _pg_ctl_is_running(paths)

    vector_available = _bootstrap_db_and_roles(
        host=host,
        port=port,
        db_name=eff_db,
        super_password=super_pw,
        app_password=app_pw,
    )

    return EmbeddedPgStatus(
        running=True if already_running else running,
        already_running=already_running,
        pg_version=PG_VERSION,
        platform_key=pkey,
        host=host,
        port=port,
        db_name=eff_db,
        pid=running_pid,
        runtime_dir=paths.runtime_dir,
        data_dir=paths.data_dir,
        log_file=pg_log,
        ascii_fallback_used=paths.ascii_fallback_used,
        vector_available=vector_available,
        downloaded_binaries=downloaded,
    )


def stop_embedded_pg(*, config_dir: Path | None = None) -> EmbeddedPgStatus:
    """安全停止内置便携 PostgreSQL 16。"""
    _assert_not_root()
    paths = resolve_embedded_pg_paths(config_dir)
    pkey = detect_platform_key()
    host, port, eff_db, _, _ = _resolve_target_params(pg_port=None, db_name=None)
    pg_log = paths.log_dir / "postgres.log"
    ctl_log = paths.log_dir / "pg_ctl.log"

    running, _, running_port = _pg_ctl_is_running(paths)
    if running:
        with ctl_log.open("ab") as ctl_fh:
            stop_proc = subprocess.run(
                [
                    str(paths.binary("pg_ctl")),
                    "-D",
                    str(paths.data_dir),
                    "-m",
                    "fast",
                    "-w",
                    "-t",
                    "20",
                    "stop",
                ],
                stdin=subprocess.DEVNULL,
                stdout=ctl_fh,
                stderr=subprocess.STDOUT,
                close_fds=True,
                check=False,
                env=_pg_subprocess_env(),
            )
        if stop_proc.returncode != 0:
            raise EmbeddedPgError(
                f"pg_ctl 停止 PostgreSQL 16 失败（退出码 {stop_proc.returncode}）：\n"
                f"{_tail_text(ctl_log)}"
            )

    return EmbeddedPgStatus(
        running=False,
        already_running=False,
        pg_version=PG_VERSION,
        platform_key=pkey,
        host=host,
        port=running_port or port,
        db_name=eff_db,
        pid=None,
        runtime_dir=paths.runtime_dir,
        data_dir=paths.data_dir,
        log_file=pg_log,
        ascii_fallback_used=paths.ascii_fallback_used,
        vector_available=False,
        downloaded_binaries=False,
    )


def status_embedded_pg(
    *,
    config_dir: Path | None = None,
    pg_port: int | None = None,
) -> EmbeddedPgStatus:
    """查询内置便携 PostgreSQL 16 运行状态。"""
    paths = resolve_embedded_pg_paths(config_dir)
    pkey = detect_platform_key()
    host, port, eff_db, _, _ = _resolve_target_params(pg_port=pg_port, db_name=None)
    pg_log = paths.log_dir / "postgres.log"
    running, pid, running_port = _pg_ctl_is_running(paths)
    return EmbeddedPgStatus(
        running=running,
        already_running=running,
        pg_version=PG_VERSION,
        platform_key=pkey,
        host=host,
        port=running_port or port,
        db_name=eff_db,
        pid=pid,
        runtime_dir=paths.runtime_dir,
        data_dir=paths.data_dir,
        log_file=pg_log,
        ascii_fallback_used=paths.ascii_fallback_used,
        vector_available=False,
        downloaded_binaries=False,
    )
