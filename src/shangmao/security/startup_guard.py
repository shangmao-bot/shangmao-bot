"""启动期安全闸门：默认/弱数据库口令防呆与演示模式远端收敛（V21-WO-02）。"""

from __future__ import annotations

import ipaddress
import os
from collections.abc import Callable
from typing import TYPE_CHECKING

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from shangmao.security.signed_link import MIN_LINK_SECRET_BYTES

if TYPE_CHECKING:
    from shangmao.config import Settings

MIN_DB_PASSWORD_LENGTH = 12

KNOWN_WEAK_DB_PASSWORDS: frozenset[str] = frozenset(
    {
        "",
        "smb_app_local_dev",
        "shangmao_local_dev",
        "postgres",
        "password",
        "123456",
        "12345678",
        "123456789012",
        "admin",
        "admin123",
        "root",
        "changeme",
        "shangmao",
        "test",
    }
)


class StartupSecurityError(ValueError):
    """启动期安全闸门拦截异常（Fail-Closed）。"""


def is_loopback_host(host: str) -> bool:
    """判断监听地址是否严格属于本机回环地址。"""
    cleaned = (host or "").strip().lower().strip("[]")
    if cleaned == "localhost":
        return True
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def check_db_password_strength(url_str: str, *, label: str) -> str | None:
    """检查数据库连接串口令强度；合格返回 None，不合格返回可执行的整改提示。"""
    try:
        parsed = make_url(url_str)
    except ArgumentError:
        return f"{label} 连接串格式非法，无法校验口令强度"
    pw = parsed.password or ""
    if pw in KNOWN_WEAK_DB_PASSWORDS or pw.lower() in KNOWN_WEAK_DB_PASSWORDS:
        return (
            f"{label} 仍在使用默认或已知弱口令，禁止在生产/局域网模式启动。"
            "请通过 SMB_PG_APP_PASSWORD / SMB_PG_SUPER_PASSWORD 或 SMB_DATABASE_URL "
            "配置至少 12 位高强度随机口令（并同步在数据库执行 ALTER ROLE 修改口令）。"
        )
    if len(pw) < MIN_DB_PASSWORD_LENGTH:
        return (
            f"{label} 口令长度不足（当前 {len(pw)} 位，至少需要 {MIN_DB_PASSWORD_LENGTH} 位）。"
            "请配置高强度随机口令后再启动。"
        )
    return None


def validate_database_passwords(settings: Settings) -> list[str]:
    """同时检查应用库连接（smb_app）与迁移库连接（postgres）口令强度。"""
    errors: list[str] = []
    app_err = check_db_password_strength(
        settings.database_url, label="应用库连接(SMB_DATABASE_URL)"
    )
    if app_err:
        errors.append(app_err)
    mig_err = check_db_password_strength(
        settings.migration_database_url, label="迁移库连接(SMB_MIGRATION_DATABASE_URL)"
    )
    if mig_err:
        errors.append(mig_err)
    return errors


def validate_serve_startup(
    *,
    settings: Settings,
    host: str,
    demo_mode: bool,
    local_tenant: str | None,
    has_non_demo_data_fn: Callable[[], bool] | None = None,
) -> None:
    """smb serve 启动前安全闸门（Fail-Closed）。

    1. 生产模式（SMB_ENVIRONMENT=prod）或非回环监听（如 --lan / 0.0.0.0）：
       - 拒绝默认/弱数据库口令；
       - 拒绝缺失或长度不足 32 字节的 SMB_LINK_SECRET。
    2. 演示模式（SMB_DEMO_MODE=1）在非回环监听时：
       - 默认强制回环拒绝启动；
       - 仅当显式开启 SMB_DEMO_ALLOW_REMOTE=1 且 SMB_DEMO_ISOLATED_DB=1、
         未绑定企业 --local-tenant、且数据库不含真实企业租户数据时放行。
    """
    non_loopback = not is_loopback_host(host)
    strict_net = settings.environment == "prod" or non_loopback

    if strict_net:
        pw_errors = validate_database_passwords(settings)
        if pw_errors:
            raise StartupSecurityError("\n".join(pw_errors))

        secret_env = settings.link_secret_env
        secret_val = os.getenv(secret_env, "")
        if len(secret_val.encode("utf-8")) < MIN_LINK_SECRET_BYTES:
            raise StartupSecurityError(
                f"生产或非回环监听模式必须配置高强度 {secret_env}"
                f"（至少 {MIN_LINK_SECRET_BYTES} 字节随机密钥，可用 "
                'python -c "import secrets; print(secrets.token_urlsafe(32))" 生成）。'
            )

    if demo_mode and non_loopback:
        allow_remote = os.getenv("SMB_DEMO_ALLOW_REMOTE") == "1"
        isolated_flag = os.getenv("SMB_DEMO_ISOLATED_DB") == "1"
        if not (allow_remote and isolated_flag):
            raise StartupSecurityError(
                f"演示模式（SMB_DEMO_MODE=1）默认仅允许本机回环监听，已拒绝监听 {host}。"
                "如确需对外提供独立演示实例，请同时设置独立演示数据库并显式声明 "
                "SMB_DEMO_ALLOW_REMOTE=1 与 SMB_DEMO_ISOLATED_DB=1（严禁与真实企业账套混库）。"
            )
        if local_tenant:
            raise StartupSecurityError(
                "禁止在远端演示模式（SMB_DEMO_MODE=1）下同时挂载企业 --local-tenant 账套。"
            )
        if has_non_demo_data_fn is not None and has_non_demo_data_fn():
            raise StartupSecurityError(
                "检测到当前数据库存在非演示租户的企业业务数据，严禁在混库状态下开启远端演示模式。"
                "请为演示环境配置独立 SMB_DB_NAME。"
            )
