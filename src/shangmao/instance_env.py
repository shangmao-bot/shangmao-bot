"""实例目录外置运行时配置（runtime.env）受控读写与一键安全初始化（Plan A / P0-1 + P0-6）。

安全红线：
1. 本仓库代码库内严禁读取、创建或提交 `.env`；`Settings` 仍保持纯环境变量加载（无 env_file）；
2. 仅从显式受信任的实例目录（`--config-dir`、`SHANGMAO_HOME` 或 `~/.shangmao`）读取 `runtime.env`，
   绝不从 `cwd/shangmao-instance` 自动加载凭据，防止进入不受信任目录被植入恶意配置；
3. 强制校验非符号链接、POSIX 属主与 `0600` 权限、32 KiB 体积上限及严格白名单键集合；
   严禁从文件加载 `SMB_DATABASE_URL`、`SMB_DEMO_*`、`SMB_API_TOKEN` 等高危覆盖项；
4. 真实进程环境变量永远优先于 `runtime.env`（仅使用 `os.environ.setdefault`）；
5. 写入采用 `O_WRONLY | O_CREAT | O_EXCL`（`0o600`）+ `fsync` + `os.replace` 原子落盘，
   且一键改密严格遵循「写临时文件 -> ALTER ROLE -> 双角色新密验连 -> 原子替换（任一步失败回滚）」。
"""

from __future__ import annotations

import contextlib
import os
import re
import secrets
import stat
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from shangmao.security.signed_link import MIN_LINK_SECRET_BYTES
from shangmao.security.startup_guard import check_db_password_strength

RUNTIME_ENV_FILENAME = "runtime.env"
MAX_RUNTIME_ENV_BYTES = 32 * 1024  # 32 KiB

ALLOWED_RUNTIME_ENV_KEYS: frozenset[str] = frozenset(
    {
        "SMB_PG_HOST",
        "SMB_PG_PORT",
        "SMB_DB_NAME",
        "SMB_PG_APP_PASSWORD",
        "SMB_PG_SUPER_PASSWORD",
        "SMB_LINK_SECRET",
        "SMB_PUBLIC_BASE_URL",
        "SMB_ALLOWED_HOSTS",
        "SMB_TRUSTED_PROXY_CIDRS",
        "SMB_ENVIRONMENT",
        "SMB_COMPOSE_PROJECT",
        "SMB_IM_MORNING_TIME",
        "SMB_IM_EVENING_TIME",
        "SMB_UPDATE_HTTPS_PROXY",
        "SMB_RELEASES_MANIFEST_URL",
        "SMB_RELEASES_MIRROR_URL",
        "SMB_PACKS_MANIFEST_URL",
        "SMB_PACKS_MIRROR_URL",
        "SMB_ADVISOR_MANIFEST_URL",
        "SMB_ADVISOR_CLOUD_BASE_URL",
        "SMB_ADVISOR_ALLOWED_HOSTS",
        "SMB_LLM_BASE_URL",
        "SMB_LLM_MODEL",
        "SMB_LLM_API_KEY",
    }
)

FORBIDDEN_RUNTIME_ENV_KEYS: frozenset[str] = frozenset(
    {
        "SMB_DATABASE_URL",
        "SMB_MIGRATION_DATABASE_URL",
        "SMB_DEMO_MODE",
        "SMB_DEMO_ALLOW_REMOTE",
        "SMB_DEMO_ISOLATED_DB",
        "SMB_LOCAL_PASSWORD",
        "SMB_LOCAL_BASIC_ALLOW_NON_LOOPBACK",
        "SMB_API_TOKEN",
        "SMB_ALLOW_REMOTE_SETUP",
    }
)

_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
_COMPOSE_PROJECT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,48}$")
_HEX_SECRET_RE = re.compile(r"^[0-9a-f]{32,128}$")


class RuntimeEnvError(ValueError):
    """实例 runtime.env 校验、读写或安全初始化失败（Fail-Closed）。"""


@dataclass(frozen=True)
class RuntimeEnvLoadResult:
    path: Path | None
    loaded_keys: tuple[str, ...]
    skipped_existing_keys: tuple[str, ...]
    ignored_keys: tuple[str, ...]


@dataclass(frozen=True)
class SecuritySetupResult:
    runtime_env_path: Path
    pg_host: str
    pg_port: int
    db_name: str
    compose_project: str
    app_password_rotated: bool
    super_password_rotated: bool
    link_secret_rotated: bool
    db_roles_altered: bool
    app_password_fingerprint: str
    super_password_fingerprint: str
    link_secret_fingerprint: str

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "runtime_env_path": str(self.runtime_env_path),
            "pg_host": self.pg_host,
            "pg_port": self.pg_port,
            "db_name": self.db_name,
            "compose_project": self.compose_project,
            "app_password_rotated": self.app_password_rotated,
            "super_password_rotated": self.super_password_rotated,
            "link_secret_rotated": self.link_secret_rotated,
            "db_roles_altered": self.db_roles_altered,
            "app_password_fingerprint": self.app_password_fingerprint,
            "super_password_fingerprint": self.super_password_fingerprint,
            "link_secret_fingerprint": self.link_secret_fingerprint,
        }


def generate_url_safe_secret(nbytes: int = 24) -> str:
    """生成仅含小写十六进制字符的高强度随机口令/密钥（默认 48 字符，URL 绝对安全）。"""
    if nbytes < 16:
        raise ValueError("随机密钥熵长度至少需要 16 字节")
    return secrets.token_hex(nbytes)


def secret_fingerprint(secret: str) -> str:
    """仅保留末 4 位指纹供确认身份，绝不回显明文。"""
    cleaned = (secret or "").strip()
    if len(cleaned) <= 4:
        return "****"
    return f"****{cleaned[-4:]}"


def trusted_instance_dir(explicit: Path | None = None) -> Path:
    """解析受信任的实例目录：仅认显式 --config-dir、SHANGMAO_HOME 或 ~/.shangmao。

    绝不自动探测 cwd/shangmao-instance，防止在外部目录执行命令时被植入恶意 runtime.env。
    """
    if explicit is not None:
        return explicit.expanduser().resolve()
    env_home = (os.getenv("SHANGMAO_HOME") or "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve()
    return (Path.home() / ".shangmao").resolve()


def runtime_env_path(explicit: Path | None = None) -> Path:
    return trusted_instance_dir(explicit) / RUNTIME_ENV_FILENAME


def _validate_runtime_env_file(path: Path) -> None:
    if path.parent.is_symlink():
        raise RuntimeEnvError(f"安全拦截：实例目录不得为符号链接（{path.parent}）")
    if path.is_symlink():
        raise RuntimeEnvError(f"安全拦截：runtime.env 不得为符号链接（{path}）")
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        raise RuntimeEnvError(f"安全拦截：runtime.env 必须为普通文件（{path}）")
    if st.st_size > MAX_RUNTIME_ENV_BYTES:
        raise RuntimeEnvError(
            f"安全拦截：runtime.env 体积超过上限 {MAX_RUNTIME_ENV_BYTES} 字节（{path}）"
        )
    if os.name != "nt":
        if st.st_uid != os.getuid():
            raise RuntimeEnvError(f"安全拦截：runtime.env 属主与当前用户不一致（{path}）")
        if (st.st_mode & 0o077) != 0:
            mode_oct = oct(stat.S_IMODE(st.st_mode))
            raise RuntimeEnvError(
                f"安全拦截：runtime.env 权限过宽（当前 {mode_oct}，要求 0o600）：{path}。"
                f"请先执行 chmod 600 '{path}' 后重试。"
            )


def parse_runtime_env_text(raw: str) -> tuple[dict[str, str], tuple[str, ...]]:
    """严格解析 KEY=VALUE 文本（无 shell 执行、无变量展开、拒绝引号与控制字符）。"""
    parsed: dict[str, str] = {}
    ignored: list[str] = []
    seen_db_port: str | None = None
    seen_pg_port: str | None = None

    for lineno, raw_line in enumerate(raw.splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise RuntimeEnvError(f"runtime.env 第 {lineno} 行格式非法（必须为 KEY=VALUE）")
        key, value = line.split("=", 1)
        key = key.strip()
        if not _KEY_RE.fullmatch(key):
            raise RuntimeEnvError(f"runtime.env 第 {lineno} 行键名非法：{key!r}")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise RuntimeEnvError(f"runtime.env 第 {lineno} 行值包含非法控制字符")
        if value and (
            (value[0] in {"'", '"'} and value[-1] == value[0]) or '"' in value or "'" in value
        ):
            raise RuntimeEnvError(
                f"runtime.env 第 {lineno} 行值不得包含引号（{key}），请直接写裸值"
            )
        if key == "SMB_DB_PORT":
            seen_db_port = value
            ignored.append(key)
            continue
        if key == "SMB_PG_PORT":
            seen_pg_port = value
        if key in FORBIDDEN_RUNTIME_ENV_KEYS or key not in ALLOWED_RUNTIME_ENV_KEYS:
            ignored.append(key)
            continue
        parsed[key] = value

    if seen_db_port and seen_pg_port and seen_db_port != seen_pg_port:
        raise RuntimeEnvError(
            f"runtime.env 中 SMB_DB_PORT={seen_db_port} 与 SMB_PG_PORT={seen_pg_port} 冲突，"
            "请仅保留 SMB_PG_PORT。"
        )
    return parsed, tuple(ignored)


def read_runtime_env(path: Path) -> tuple[dict[str, str], tuple[str, ...]]:
    """校验并读取受控 runtime.env 文件；文件不存在时返回空字典。"""
    if not path.exists() and not path.is_symlink():
        return {}, ()
    _validate_runtime_env_file(path)
    raw = path.read_text(encoding="utf-8")
    return parse_runtime_env_text(raw)


def load_instance_runtime_env(
    explicit_config_dir: Path | None = None,
    *,
    environ: dict[str, str] | os._Environ[str] | None = None,
) -> RuntimeEnvLoadResult:
    """将受信任实例目录的 runtime.env 按白名单加载至进程环境（真实环境变量优先）。"""
    target_env = os.environ if environ is None else environ
    path = runtime_env_path(explicit_config_dir)
    if not path.exists() and not path.is_symlink():
        return RuntimeEnvLoadResult(
            path=None, loaded_keys=(), skipped_existing_keys=(), ignored_keys=()
        )
    values, ignored = read_runtime_env(path)
    loaded: list[str] = []
    skipped: list[str] = []
    for key, val in values.items():
        if key in target_env and target_env[key] != "":
            skipped.append(key)
        else:
            target_env[key] = val
            loaded.append(key)
    return RuntimeEnvLoadResult(
        path=path,
        loaded_keys=tuple(loaded),
        skipped_existing_keys=tuple(skipped),
        ignored_keys=ignored,
    )


def _format_runtime_env(values: dict[str, str]) -> str:
    lines = [
        "# 啄客AI 实例运行时配置（由 smb setup-security 自动生成，权限 0600，请勿提交至 Git）",
    ]
    for key in sorted(values):
        if key not in ALLOWED_RUNTIME_ENV_KEYS:
            raise RuntimeEnvError(f"拒绝写入非白名单键：{key}")
        val = str(values[key])
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in val) or '"' in val or "'" in val:
            raise RuntimeEnvError(f"拒绝写入含非法字符或引号的值：{key}")
        lines.append(f"{key}={val}")
    return "\n".join(lines) + "\n"


def _write_file_0600_exclusive(target: Path, content: str) -> None:
    payload = content.encode("utf-8")
    if len(payload) > MAX_RUNTIME_ENV_BYTES:
        raise RuntimeEnvError("写入内容超过 runtime.env 体积上限")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(target), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
    except BaseException:
        with contextlib.suppress(OSError):
            target.unlink()
        raise


def write_runtime_env_atomic(path: Path, values: dict[str, str]) -> Path:
    """原子落盘 runtime.env：严格 0o600 独占创建临时文件 + fsync + os.replace。"""
    if path.parent.is_symlink():
        raise RuntimeEnvError(f"安全拦截：实例目录不得为符号链接（{path.parent}）")
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(path.parent, 0o700)
    if path.is_symlink():
        raise RuntimeEnvError(f"安全拦截：目标路径不得为符号链接（{path}）")

    content = _format_runtime_env(values)
    tmp_path = path.parent / f".{path.name}.{secrets.token_hex(8)}.tmp"
    _write_file_0600_exclusive(tmp_path, content)
    try:
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise
    return path


def _is_strong_link_secret(val: str) -> bool:
    cleaned = (val or "").strip()
    return len(cleaned.encode("utf-8")) >= MIN_LINK_SECRET_BYTES


def _is_strong_db_password(pw: str) -> bool:
    if not pw:
        return False
    probe_url = f"postgresql+psycopg://smb_app:{quote(pw, safe='')}@127.0.0.1:5433/shangmao"
    return check_db_password_strength(probe_url, label="probe") is None


def _alter_and_verify_pg_roles(
    *,
    host: str,
    port: int,
    db_name: str,
    old_super_pw: str,
    old_app_pw: str,
    new_super_pw: str,
    new_app_pw: str,
) -> None:
    """使用旧超级口令执行 ALTER ROLE 并验证双角色新密可连；失败自动回滚旧口令。"""
    for label, pw in (("smb_app", new_app_pw), ("postgres", new_super_pw)):
        if not _HEX_SECRET_RE.fullmatch(pw) and (
            any(ch in pw for ch in ("'", '"', "\\", "\n", "\r", "\x00"))
        ):
            raise RuntimeEnvError(f"{label} 口令含非法字符")

    old_super_url = (
        f"postgresql+psycopg://postgres:{quote(old_super_pw, safe='')}@{host}:{port}/{db_name}"
    )
    new_super_url = (
        f"postgresql+psycopg://postgres:{quote(new_super_pw, safe='')}@{host}:{port}/{db_name}"
    )
    new_app_url = (
        f"postgresql+psycopg://smb_app:{quote(new_app_pw, safe='')}@{host}:{port}/{db_name}"
    )

    def _quote_pg_lit(s: str) -> str:
        return "'" + s.replace("'", "''") + "'"

    app_changed = False
    super_changed = False
    eng_old = create_engine(old_super_url, connect_args={"connect_timeout": 5})
    try:
        with eng_old.connect() as conn:
            if new_app_pw != old_app_pw:
                conn.execute(text(f"ALTER ROLE smb_app WITH PASSWORD {_quote_pg_lit(new_app_pw)}"))
                app_changed = True
            if new_super_pw != old_super_pw:
                conn.execute(
                    text(f"ALTER ROLE postgres WITH PASSWORD {_quote_pg_lit(new_super_pw)}")
                )
                super_changed = True
            conn.commit()
    except SQLAlchemyError as exc:
        raise RuntimeEnvError(
            f"连接数据库执行 ALTER ROLE 失败（请确认 PostgreSQL 正在运行且当前超级口令正确）：{exc}"
        ) from None
    finally:
        eng_old.dispose()

    # 用新口令逐一验证双角色连通性；任一失败则立刻回滚至旧口令
    try:
        for role_label, url in (("smb_app", new_app_url), ("postgres", new_super_url)):
            ver_eng = create_engine(url, connect_args={"connect_timeout": 5})
            try:
                with ver_eng.connect() as vconn:
                    if vconn.execute(text("SELECT 1")).scalar_one() != 1:
                        raise RuntimeEnvError(f"{role_label} 新口令连通性核验失败")
            finally:
                ver_eng.dispose()
    except Exception as exc:
        rollback_url = new_super_url if super_changed else old_super_url
        rb_eng = create_engine(rollback_url, connect_args={"connect_timeout": 5})
        try:
            with rb_eng.connect() as rconn:
                if app_changed:
                    rconn.execute(
                        text(f"ALTER ROLE smb_app WITH PASSWORD {_quote_pg_lit(old_app_pw)}")
                    )
                if super_changed:
                    rconn.execute(
                        text(f"ALTER ROLE postgres WITH PASSWORD {_quote_pg_lit(old_super_pw)}")
                    )
                rconn.commit()
        except Exception:
            pass
        finally:
            rb_eng.dispose()
        raise RuntimeEnvError(f"新数据库口令连通性验证失败，已回滚旧口令：{exc}") from None


def _pg_role_can_connect(*, host: str, port: int, db_name: str, user: str, password: str) -> bool:
    """探测指定 PostgreSQL 角色当前口令是否可正常连通。"""
    from sqlalchemy import create_engine, text
    from sqlalchemy.exc import SQLAlchemyError

    url = f"postgresql+psycopg://{user}:{quote(password, safe='')}@{host}:{port}/{db_name}"
    eng = create_engine(url, connect_args={"connect_timeout": 3})
    try:
        with eng.connect() as conn:
            return bool(conn.execute(text("SELECT 1")).scalar_one() == 1)
    except SQLAlchemyError:
        return False
    finally:
        eng.dispose()


RoleAlterFn = Callable[..., None]


def setup_instance_security(
    *,
    explicit_config_dir: Path | None = None,
    pg_host: str | None = None,
    pg_port: int | None = None,
    db_name: str | None = None,
    compose_project: str | None = None,
    rotate: bool = False,
    alter_db_roles: bool = True,
    role_alter_fn: RoleAlterFn | None = None,
) -> SecuritySetupResult:
    """幂等生成并持久化实例安全凭据（runtime.env 0600），可选同步执行 PG ALTER ROLE。

    执行顺序（严格防锁死）：
    1. 读取已有 runtime.env 与当前环境；已有强口令/强密钥且未传 --rotate 时保持不变（幂等）；
    2. 写入暂存文件 runtime.env.new（0600 独占创建）；
    3. 如需改库密，用旧超级口令执行 ALTER ROLE 并立即验证双角色新密可连（失败自动回滚）；
    4. 仅在全部验证通过后原子 os.replace 覆盖 runtime.env。
    """
    target_path = runtime_env_path(explicit_config_dir)
    existing, _ = read_runtime_env(target_path)

    cur_host = (
        pg_host or os.environ.get("SMB_PG_HOST") or existing.get("SMB_PG_HOST") or "127.0.0.1"
    ).strip()
    cur_port_str = (
        str(pg_port)
        if pg_port is not None
        else (os.environ.get("SMB_PG_PORT") or existing.get("SMB_PG_PORT") or "5433").strip()
    )
    try:
        cur_port = int(cur_port_str)
    except ValueError as exc:
        raise RuntimeEnvError(f"非法的数据库端口：{cur_port_str!r}") from exc
    if not (1 <= cur_port <= 65535):
        raise RuntimeEnvError(f"数据库端口超出范围：{cur_port}")

    cur_db_name = (
        db_name or os.environ.get("SMB_DB_NAME") or existing.get("SMB_DB_NAME") or "shangmao"
    ).strip()
    if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_-]{0,62}", cur_db_name):
        raise RuntimeEnvError(f"非法的数据库名：{cur_db_name!r}")

    cur_compose = (
        (
            compose_project
            or os.environ.get("SMB_COMPOSE_PROJECT")
            or existing.get("SMB_COMPOSE_PROJECT")
            or "shangmao-bot"
        )
        .strip()
        .lower()
    )
    if not _COMPOSE_PROJECT_RE.fullmatch(cur_compose):
        raise RuntimeEnvError(
            f"非法的 SMB_COMPOSE_PROJECT 项目名：{cur_compose!r}（仅允许小写字母、数字、- 和 _）"
        )

    # 检测当前生效的旧库密码（用于 ALTER ROLE 登录与失败回滚）
    old_app_pw = (
        os.environ.get("SMB_PG_APP_PASSWORD")
        or existing.get("SMB_PG_APP_PASSWORD")
        or "smb_app_local_dev"
    )
    old_super_pw = (
        os.environ.get("SMB_PG_SUPER_PASSWORD")
        or existing.get("SMB_PG_SUPER_PASSWORD")
        or "shangmao_local_dev"
    )
    if "SMB_MIGRATION_DATABASE_URL" in os.environ:
        with contextlib.suppress(Exception):
            parsed_mig = make_url(os.environ["SMB_MIGRATION_DATABASE_URL"])
            if parsed_mig.password:
                old_super_pw = parsed_mig.password
    if "SMB_DATABASE_URL" in os.environ:
        with contextlib.suppress(Exception):
            parsed_app = make_url(os.environ["SMB_DATABASE_URL"])
            if parsed_app.password:
                old_app_pw = parsed_app.password

    existing_link_secret = (
        os.environ.get("SMB_LINK_SECRET") or existing.get("SMB_LINK_SECRET") or ""
    )

    if not rotate and _is_strong_db_password(old_app_pw):
        new_app_pw = old_app_pw
        app_rotated = False
    else:
        new_app_pw = generate_url_safe_secret(24)
        app_rotated = True

    if not rotate and _is_strong_db_password(old_super_pw):
        new_super_pw = old_super_pw
        super_rotated = False
    else:
        new_super_pw = generate_url_safe_secret(24)
        super_rotated = True

    if not rotate and _is_strong_link_secret(existing_link_secret):
        new_link_secret = existing_link_secret
        link_rotated = False
    else:
        new_link_secret = generate_url_safe_secret(32)
        link_rotated = True

    merged = dict(existing)
    merged.update(
        {
            "SMB_PG_HOST": cur_host,
            "SMB_PG_PORT": str(cur_port),
            "SMB_DB_NAME": cur_db_name,
            "SMB_COMPOSE_PROJECT": cur_compose,
            "SMB_PG_APP_PASSWORD": new_app_pw,
            "SMB_PG_SUPER_PASSWORD": new_super_pw,
            "SMB_LINK_SECRET": new_link_secret,
        }
    )

    # 第 1 步：独占 0600 写入暂存文件 runtime.env.new
    if target_path.parent.is_symlink():
        raise RuntimeEnvError(f"安全拦截：实例目录不得为符号链接（{target_path.parent}）")
    target_path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(target_path.parent, 0o700)
    if target_path.is_symlink():
        raise RuntimeEnvError(f"安全拦截：目标文件不得为符号链接（{target_path}）")

    staged_path = target_path.parent / f".{RUNTIME_ENV_FILENAME}.{secrets.token_hex(8)}.new"
    _write_file_0600_exclusive(staged_path, _format_runtime_env(merged))

    altered = False
    rollback_super_pw = old_super_pw
    rollback_app_pw = old_app_pw
    try:
        # 第 2 步：若需同步改库密，先用旧密 ALTER ROLE 并验证双角色新密可连
        if alter_db_roles:
            alter_fn = role_alter_fn or _alter_and_verify_pg_roles
            if app_rotated or super_rotated:
                alter_fn(
                    host=cur_host,
                    port=cur_port,
                    db_name=cur_db_name,
                    old_super_pw=old_super_pw,
                    old_app_pw=old_app_pw,
                    new_super_pw=new_super_pw,
                    new_app_pw=new_app_pw,
                )
                altered = True
            elif role_alter_fn is None:
                # 先 --skip-db-alter 后启库 / 幂等重跑：核验 PG 实际口令是否已与 runtime.env 对齐
                super_ok = _pg_role_can_connect(
                    host=cur_host,
                    port=cur_port,
                    db_name=cur_db_name,
                    user="postgres",
                    password=new_super_pw,
                )
                app_ok = _pg_role_can_connect(
                    host=cur_host,
                    port=cur_port,
                    db_name=cur_db_name,
                    user="smb_app",
                    password=new_app_pw,
                )
                if not (super_ok and app_ok):
                    if super_ok:
                        sync_super_old = new_super_pw
                    elif _pg_role_can_connect(
                        host=cur_host,
                        port=cur_port,
                        db_name=cur_db_name,
                        user="postgres",
                        password="shangmao_local_dev",
                    ):
                        sync_super_old = "shangmao_local_dev"
                    else:
                        raise RuntimeEnvError(
                            "检测到 runtime.env 中的数据库口令与运行中的 PostgreSQL 不一致，"
                            "且无法用默认初始化口令登录；请确认数据库已启动或核对现有超级口令。"
                        )
                    sync_app_old = new_app_pw if app_ok else "smb_app_local_dev"
                    rollback_super_pw = sync_super_old
                    rollback_app_pw = sync_app_old
                    alter_fn(
                        host=cur_host,
                        port=cur_port,
                        db_name=cur_db_name,
                        old_super_pw=sync_super_old,
                        old_app_pw=sync_app_old,
                        new_super_pw=new_super_pw,
                        new_app_pw=new_app_pw,
                    )
                    altered = True

        # 第 3 步：仅在验证全部通过后原子替换正式 runtime.env
        os.replace(staged_path, target_path)
    except BaseException:
        with contextlib.suppress(OSError):
            staged_path.unlink()
        if altered:
            alter_fn = role_alter_fn or _alter_and_verify_pg_roles
            with contextlib.suppress(Exception):
                alter_fn(
                    host=cur_host,
                    port=cur_port,
                    db_name=cur_db_name,
                    old_super_pw=new_super_pw,
                    old_app_pw=new_app_pw,
                    new_super_pw=rollback_super_pw,
                    new_app_pw=rollback_app_pw,
                )
        raise

    return SecuritySetupResult(
        runtime_env_path=target_path,
        pg_host=cur_host,
        pg_port=cur_port,
        db_name=cur_db_name,
        compose_project=cur_compose,
        app_password_rotated=app_rotated,
        super_password_rotated=super_rotated,
        link_secret_rotated=link_rotated,
        db_roles_altered=altered,
        app_password_fingerprint=secret_fingerprint(new_app_pw),
        super_password_fingerprint=secret_fingerprint(new_super_pw),
        link_secret_fingerprint=secret_fingerprint(new_link_secret),
    )


def should_autoload_runtime_env() -> bool:
    """判断当前 CLI 进程是否应自动加载受信任实例目录的 runtime.env。"""
    if os.environ.get("SMB_SKIP_RUNTIME_ENV") == "1":
        return False
    if os.environ.get("SMB_ENVIRONMENT") == "test":
        return False
    if "PYTEST_CURRENT_TEST" in os.environ:
        return False
    return "pytest" not in sys.modules
