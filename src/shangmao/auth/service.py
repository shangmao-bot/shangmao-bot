"""多账号认证与用户管理核心服务层（V21-WO-04）。

职责边界：
- 登录前操作（检查初始化状态、创建首位管理员、账号密码登录、防爆破限流、自助改密/注销）
  经由 system_session + 最小化 SECURITY DEFINER 函数执行；
- 管理员在 Web 后台的增删改查经由 boss/admin 的 rls_session 直接操作表（受 FORCE RLS 硬隔离）；
- CLI 运维兜底（smb users ...）可传入 owner_session，防止管理员忘密锁死。
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from shangmao.auth.passwords import (
    PasswordPolicyError,
    dummy_verify_password,
    hash_password,
    verify_password,
)
from shangmao.auth.rate_limit import (
    LoginRateLimiter,
    get_login_rate_limiter,
    resolve_rate_limit_settings,
)
from shangmao.auth.sessions import (
    DEFAULT_ABSOLUTE_TTL_SECONDS,
    DEFAULT_API_TOKEN_TTL_SECONDS,
    DEFAULT_IDLE_TTL_SECONDS,
    AuthenticatedSession,
    create_session,
    hash_token,
    revoke_user_sessions,
)
from shangmao.db.engine import app_engine
from shangmao.db.session import _USER_IDENTIFIER, STAFF_ROLES, owner_session, system_session
from shangmao.instance_env import trusted_instance_dir

ALL_USER_ROLES: frozenset[str] = frozenset((*STAFF_ROLES, "sales"))
ADMIN_USER_ROLES: frozenset[str] = frozenset({"boss", "admin"})

_USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._@-]{1,63}$")
_SALES_REP_RE = _USER_IDENTIFIER
_TENANT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")

ROLE_LABELS_ZH: dict[str, str] = {
    "boss": "老板（全公司经营+财务+账号管理）",
    "admin": "管理员（全公司数据+账号与系统管理）",
    "finance": "财务（经营+毛利/费用/回款/对账确认）",
    "ops": "运营（经营/商品/门店分析，不可见成本与财务）",
    "scm": "供应链（采购/履约/库存分析，不可见毛利财务）",
    "sales": "业务员（仅看本人管辖门店，数据库层硬屏蔽成本）",
}


class AuthError(ValueError):
    """认证或账号管理领域异常。"""

    def __init__(self, message: str, *, status_code: int = 400, retry_after: int = 0) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


@dataclass(frozen=True)
class UserAccount:
    user_pk: int
    tenant_id: str
    username: str
    display_name: str
    role: str
    sales_rep_id: str | None
    is_active: bool
    must_change_password: bool
    created_by: str
    created_at: datetime | None
    last_login_at: datetime | None

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "user_pk": self.user_pk,
            "tenant_id": self.tenant_id,
            "username": self.username,
            "display_name": self.display_name,
            "role": self.role,
            "role_label": ROLE_LABELS_ZH.get(self.role, self.role),
            "sales_rep_id": self.sales_rep_id,
            "is_active": self.is_active,
            "must_change_password": self.must_change_password,
            "created_by": self.created_by,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "last_login_at": self.last_login_at.isoformat() if self.last_login_at else None,
        }


@dataclass(frozen=True)
class LoginResult:
    session_id: int
    raw_token: str
    session: AuthenticatedSession


def normalize_username(username: str) -> str:
    cleaned = (username or "").strip().lower()
    if not _USERNAME_RE.fullmatch(cleaned):
        raise AuthError(
            "账号需为 2～64 位小写字母、数字或 . _ @ -，且以字母或数字开头",
            status_code=422,
        )
    return cleaned


def normalize_tenant_id(tenant_id: str) -> str:
    cleaned = (tenant_id or "").strip()
    if not _TENANT_RE.fullmatch(cleaned):
        raise AuthError("企业账套标识（tenant_id）格式不合法", status_code=422)
    return cleaned


def normalize_sales_rep_id(sales_rep_id: str | None) -> str | None:
    if sales_rep_id is None:
        return None
    cleaned = sales_rep_id.strip()
    if not cleaned:
        return None
    if not _SALES_REP_RE.fullmatch(cleaned):
        raise AuthError(
            "绑定业务员标识仅允许中英文字符、数字、括号、斜杠或单个空格"
            "（长度 1～64，禁止特殊注入字符）",
            status_code=422,
        )
    return cleaned


def normalize_role(role: str) -> str:
    cleaned = (role or "").strip().lower()
    if cleaned not in ALL_USER_ROLES:
        raise AuthError(
            f"不支持的岗位角色：{role!r}，可选：{', '.join(sorted(ALL_USER_ROLES))}",
            status_code=422,
        )
    return cleaned


def record_auth_audit(
    *,
    tenant_id: str,
    event_type: str,
    username: str = "",
    actor_user_id: str = "",
    client_ip: str = "",
    user_agent: str = "",
    success: bool = True,
    detail: dict[str, Any] | None = None,
    engine: Engine | None = None,
) -> None:
    """写入认证与账号管理审计日志。"""
    eng = engine if engine is not None else app_engine()
    with system_session(engine=eng) as session:
        session.execute(
            text(
                "SELECT fn_auth_record_audit("
                "  :tenant, :ev, :uname, :actor, :ip, :ua, :ok, CAST(:detail AS jsonb)"
                ")"
            ),
            {
                "tenant": tenant_id,
                "ev": event_type,
                "uname": username,
                "actor": actor_user_id,
                "ip": client_ip,
                "ua": user_agent,
                "ok": success,
                "detail": json.dumps(detail or {}, ensure_ascii=False),
            },
        )


def has_any_admin(tenant_id: str = "", *, engine: Engine | None = None) -> bool:
    """检查系统（或指定租户）是否已存在至少 1 个活跃的老板/管理员账号。"""
    eng = engine if engine is not None else app_engine()
    with system_session(engine=eng) as session:
        return bool(
            session.execute(
                text("SELECT fn_auth_has_admin(:tenant)"),
                {"tenant": tenant_id},
            ).scalar_one()
        )


def detect_sole_data_tenant(*, engine: Engine | None = None) -> tuple[int, str | None]:
    """服务端静默探测库内非 demo 数据租户数（仅在唯一时返回租户名，零未认证枚举）。"""
    eng = engine if engine is not None else app_engine()
    with system_session(engine=eng) as session:
        row = (
            session.execute(
                text(
                    "SELECT candidate_count, sole_tenant_id"
                    " FROM fn_setup_detect_sole_data_tenant()"
                )
            )
            .mappings()
            .first()
        )
    if row is None:
        return 0, None
    count = int(row["candidate_count"] or 0)
    sole = str(row["sole_tenant_id"]).strip() if row["sole_tenant_id"] else None
    return count, (sole if count == 1 else None)


def bootstrap_initial_admin(
    *,
    tenant_id: str,
    username: str,
    display_name: str,
    password: str,
    role: str = "boss",
    client_ip: str = "",
    user_agent: str = "",
    engine: Engine | None = None,
) -> LoginResult:
    """原子初始化首位老板/管理员并直接签发登录会话（防并发抢注）。"""
    norm_tenant = normalize_tenant_id(tenant_id)
    norm_user = normalize_username(username)
    norm_name = (display_name or "").strip()
    if not norm_name or len(norm_name) > 80:
        raise AuthError("显示姓名长度需在 1～80 字之间", status_code=422)
    norm_role = normalize_role(role)
    if norm_role not in ADMIN_USER_ROLES:
        raise AuthError("初始管理员角色仅支持 boss 或 admin", status_code=422)
    try:
        pw_hash = hash_password(password, username=norm_user)
    except PasswordPolicyError as exc:
        raise AuthError(str(exc), status_code=422) from None

    eng = engine if engine is not None else app_engine()
    try:
        with system_session(engine=eng) as session:
            row = (
                session.execute(
                    text(
                        "SELECT user_pk, tenant_id, username, display_name, role"
                        " FROM fn_auth_bootstrap_admin(:t, :u, :d, :ph, :r, :ip)"
                    ),
                    {
                        "t": norm_tenant,
                        "u": norm_user,
                        "d": norm_name,
                        "ph": pw_hash,
                        "r": norm_role,
                        "ip": client_ip,
                    },
                )
                .mappings()
                .one()
            )
    except DBAPIError as exc:
        if "ADMIN_ALREADY_EXISTS" in str(exc):
            raise AuthError("系统已完成初始化，请直接前往登录页登录", status_code=409) from None
        raise

    user_pk = int(row["user_pk"])
    sid, raw_token = create_session(
        tenant_id=norm_tenant,
        user_pk=user_pk,
        kind="web",
        read_only=False,
        label="initial_setup",
        client_ip=client_ip,
        user_agent=user_agent,
        engine=eng,
    )
    return LoginResult(
        session_id=sid,
        raw_token=raw_token,
        session=AuthenticatedSession(
            session_id=sid,
            user_pk=user_pk,
            tenant_id=norm_tenant,
            username=norm_user,
            display_name=norm_name,
            role=norm_role,
            sales_rep_id=None,
            kind="web",
            read_only=False,
            must_change_password=False,
        ),
    )


def authenticate_password(
    *,
    username: str,
    password: str,
    tenant_id: str = "",
    client_ip: str = "",
    user_agent: str = "",
    limiter: LoginRateLimiter | None = None,
    engine: Engine | None = None,
) -> LoginResult:
    """账号密码登录：含双维度防爆破、恒定开销防枚举、审计日志与安全会话签发。"""
    norm_user = (username or "").strip().lower()
    norm_tenant = (tenant_id or "").strip()
    if not norm_user or not password:
        raise AuthError("请输入账号和密码", status_code=400)

    eng = engine if engine is not None else app_engine()
    rl = limiter if limiter is not None else get_login_rate_limiter()
    decision = rl.check(client_ip=client_ip, username=norm_user, engine=eng, check_db=True)
    if not decision.allowed:
        record_auth_audit(
            tenant_id=norm_tenant,
            event_type="login_locked",
            username=norm_user,
            client_ip=client_ip,
            user_agent=user_agent,
            success=False,
            detail={"retry_after": decision.retry_after_seconds},
            engine=eng,
        )
        raise AuthError(
            decision.reason,
            status_code=429,
            retry_after=decision.retry_after_seconds,
        )

    with system_session(engine=eng) as session:
        rows = (
            session.execute(
                text(
                    "SELECT user_pk, tenant_id, username, display_name, role,"
                    "       sales_rep_id, password_hash, is_active, must_change_password"
                    " FROM fn_auth_lookup_login(:u, :t)"
                ),
                {"u": norm_user, "t": norm_tenant},
            )
            .mappings()
            .all()
        )

    if len(rows) > 1:
        dummy_verify_password(password)
        raise AuthError(
            "检测到多个企业账套存在同名账号，请同时指定企业账套标识（tenant_id）",
            status_code=400,
        )

    if len(rows) == 0:
        dummy_verify_password(password)
        rl.record_failure(client_ip=client_ip, username=norm_user)
        record_auth_audit(
            tenant_id=norm_tenant,
            event_type="login_failed",
            username=norm_user,
            client_ip=client_ip,
            user_agent=user_agent,
            success=False,
            detail={"reason": "invalid_credentials"},
            engine=eng,
        )
        raise AuthError("账号或密码不正确", status_code=401)

    row = rows[0]
    row_tenant = str(row["tenant_id"])
    pw_ok = verify_password(password, str(row["password_hash"]))
    if not pw_ok or not bool(row["is_active"]):
        rl.record_failure(client_ip=client_ip, username=norm_user)
        record_auth_audit(
            tenant_id=row_tenant,
            event_type="login_failed",
            username=norm_user,
            client_ip=client_ip,
            user_agent=user_agent,
            success=False,
            detail={"reason": "disabled" if pw_ok else "invalid_credentials"},
            engine=eng,
        )
        raise AuthError("账号或密码不正确（或账号已停用）", status_code=401)

    user_pk = int(row["user_pk"])
    sid, raw_token = create_session(
        tenant_id=row_tenant,
        user_pk=user_pk,
        kind="web",
        read_only=False,
        label="web_login",
        client_ip=client_ip,
        user_agent=user_agent,
        idle_seconds=DEFAULT_IDLE_TTL_SECONDS,
        absolute_seconds=DEFAULT_ABSOLUTE_TTL_SECONDS,
        engine=eng,
    )
    rl.record_success(username=norm_user)
    record_auth_audit(
        tenant_id=row_tenant,
        event_type="login_success",
        username=norm_user,
        actor_user_id=norm_user,
        client_ip=client_ip,
        user_agent=user_agent,
        success=True,
        detail={"session_id": sid, "role": str(row["role"])},
        engine=eng,
    )
    return LoginResult(
        session_id=sid,
        raw_token=raw_token,
        session=AuthenticatedSession(
            session_id=sid,
            user_pk=user_pk,
            tenant_id=row_tenant,
            username=str(row["username"]),
            display_name=str(row["display_name"]),
            role=str(row["role"]),
            sales_rep_id=str(row["sales_rep_id"]) if row["sales_rep_id"] else None,
            kind="web",
            read_only=False,
            must_change_password=bool(row["must_change_password"]),
        ),
    )


def change_own_password(
    *,
    tenant_id: str,
    user_pk: int,
    username: str,
    current_password: str,
    new_password: str,
    keep_raw_token: str = "",
    client_ip: str = "",
    engine: Engine | None = None,
) -> None:
    """已登录用户自助修改密码，并自动作废除当前外的所有会话。"""
    eng = engine if engine is not None else app_engine()
    with system_session(engine=eng) as session:
        row = (
            session.execute(
                text(
                    "SELECT user_pk, password_hash, is_active"
                    " FROM fn_auth_lookup_login(:u, :t)"
                ),
                {"u": username, "t": tenant_id},
            )
            .mappings()
            .first()
        )
    if row is None or int(row["user_pk"]) != user_pk or not bool(row["is_active"]):
        raise AuthError("当前账号状态异常，无法修改密码", status_code=403)
    if not verify_password(current_password, str(row["password_hash"])):
        raise AuthError("原密码不正确", status_code=400)
    try:
        new_hash = hash_password(new_password, username=username)
    except PasswordPolicyError as exc:
        raise AuthError(str(exc), status_code=422) from None

    keep_hash = hash_token(keep_raw_token) if keep_raw_token else ""
    with system_session(engine=eng) as session:
        ok = bool(
            session.execute(
                text("SELECT fn_auth_change_own_password(:upk, :nh, :keep)"),
                {"upk": user_pk, "nh": new_hash, "keep": keep_hash},
            ).scalar_one()
        )
    if not ok:
        raise AuthError("密码更新失败，请确认账号处于启用状态", status_code=400)
    record_auth_audit(
        tenant_id=tenant_id,
        event_type="password_changed",
        username=username,
        actor_user_id=username,
        client_ip=client_ip,
        success=True,
        engine=eng,
    )


def _row_to_account(row: Any) -> UserAccount:
    return UserAccount(
        user_pk=int(row["user_pk"]),
        tenant_id=str(row["tenant_id"]),
        username=str(row["username"]),
        display_name=str(row["display_name"]),
        role=str(row["role"]),
        sales_rep_id=str(row["sales_rep_id"]) if row["sales_rep_id"] else None,
        is_active=bool(row["is_active"]),
        must_change_password=bool(row["must_change_password"]),
        created_by=str(row["created_by"]),
        created_at=row["created_at"],
        last_login_at=row["last_login_at"],
    )


def create_user_account(
    session: Session,
    *,
    tenant_id: str,
    username: str,
    display_name: str,
    role: str,
    password: str,
    sales_rep_id: str | None = None,
    must_change_password: bool = False,
    created_by: str = "admin",
) -> UserAccount:
    """在已授权的 boss/admin rls_session 或 CLI owner_session 内创建员工账号。"""
    norm_tenant = normalize_tenant_id(tenant_id)
    norm_user = normalize_username(username)
    norm_name = (display_name or "").strip()
    if not norm_name or len(norm_name) > 80:
        raise AuthError("员工姓名长度需在 1～80 字之间", status_code=422)
    norm_role = normalize_role(role)
    norm_rep = normalize_sales_rep_id(sales_rep_id)
    try:
        pw_hash = hash_password(password, username=norm_user)
    except PasswordPolicyError as exc:
        raise AuthError(str(exc), status_code=422) from None

    try:
        row = (
            session.execute(
                text(
                    "INSERT INTO sys_users ("
                    "  tenant_id, username, display_name, role, sales_rep_id,"
                    "  password_hash, must_change_password, created_by"
                    ") VALUES ("
                    "  :t, :u, :d, :r, :rep, :ph, :mcp, :by"
                    ") RETURNING user_pk, tenant_id, username, display_name, role,"
                    "            sales_rep_id, is_active, must_change_password,"
                    "            created_by, created_at, last_login_at"
                ),
                {
                    "t": norm_tenant,
                    "u": norm_user,
                    "d": norm_name,
                    "r": norm_role,
                    "rep": norm_rep,
                    "ph": pw_hash,
                    "mcp": must_change_password,
                    "by": created_by,
                },
            )
            .mappings()
            .one()
        )
    except IntegrityError:
        raise AuthError(f"账号 {norm_user} 在当前企业中已存在", status_code=409) from None
    return _row_to_account(row)


def list_user_accounts(session: Session, *, tenant_id: str) -> list[UserAccount]:
    """列出当前企业全部本地账号。"""
    rows = (
        session.execute(
            text(
                "SELECT user_pk, tenant_id, username, display_name, role,"
                "       sales_rep_id, is_active, must_change_password,"
                "       created_by, created_at, last_login_at"
                " FROM sys_users"
                " WHERE tenant_id = :t"
                " ORDER BY is_active DESC, user_pk ASC"
            ),
            {"t": tenant_id},
        )
        .mappings()
        .all()
    )
    return [_row_to_account(r) for r in rows]


def update_user_account(
    session: Session,
    *,
    tenant_id: str,
    user_pk: int,
    display_name: str | None = None,
    role: str | None = None,
    sales_rep_id: str | None = None,
    update_sales_rep: bool = False,
    is_active: bool | None = None,
) -> tuple[UserAccount, bool]:
    """修改员工姓名、岗位、绑定业务员或启停状态；返回 (更新后账号, 是否需作废其全部会话)。"""
    existing = (
        session.execute(
            text(
                "SELECT user_pk, tenant_id, username, display_name, role,"
                "       sales_rep_id, is_active, must_change_password,"
                "       created_by, created_at, last_login_at"
                " FROM sys_users"
                " WHERE tenant_id = :t AND user_pk = :pk"
            ),
            {"t": tenant_id, "pk": user_pk},
        )
        .mappings()
        .first()
    )
    if existing is None:
        raise AuthError("未找到指定员工账号", status_code=404)

    new_name = str(existing["display_name"])
    if display_name is not None:
        cleaned_name = display_name.strip()
        if not cleaned_name or len(cleaned_name) > 80:
            raise AuthError("员工姓名长度需在 1～80 字之间", status_code=422)
        new_name = cleaned_name

    old_role = str(existing["role"])
    new_role = normalize_role(role) if role is not None else old_role

    old_rep = str(existing["sales_rep_id"]) if existing["sales_rep_id"] else None
    new_rep = normalize_sales_rep_id(sales_rep_id) if update_sales_rep else old_rep

    old_active = bool(existing["is_active"])
    new_active = old_active if is_active is None else bool(is_active)

    # 保护：禁止停用或降权企业里最后一个活跃的老板/管理员账号
    losing_admin = old_active and old_role in ADMIN_USER_ROLES and (
        not new_active or new_role not in ADMIN_USER_ROLES
    )
    if losing_admin:
        other_admins = session.execute(
            text(
                "SELECT count(*) FROM sys_users"
                " WHERE tenant_id = :t AND user_pk <> :pk"
                "   AND is_active = TRUE AND role IN ('boss', 'admin')"
            ),
            {"t": tenant_id, "pk": user_pk},
        ).scalar_one()
        if int(other_admins or 0) == 0:
            raise AuthError(
                "不能停用或降权企业中最后一位活跃管理员，请先新建另一位管理员",
                status_code=400,
            )

    row = (
        session.execute(
            text(
                "UPDATE sys_users"
                " SET display_name = :d, role = :r, sales_rep_id = :rep,"
                "     is_active = :act, updated_at = now()"
                " WHERE tenant_id = :t AND user_pk = :pk"
                " RETURNING user_pk, tenant_id, username, display_name, role,"
                "           sales_rep_id, is_active, must_change_password,"
                "           created_by, created_at, last_login_at"
            ),
            {
                "d": new_name,
                "r": new_role,
                "rep": new_rep,
                "act": new_active,
                "t": tenant_id,
                "pk": user_pk,
            },
        )
        .mappings()
        .one()
    )

    must_revoke = (not new_active) or (new_role != old_role) or (new_rep != old_rep)
    if must_revoke:
        reason = "account_disabled" if not new_active else "role_or_scope_changed"
        session.execute(
            text(
                "UPDATE sys_sessions"
                " SET revoked_at = now(), revoke_reason = :reason"
                " WHERE tenant_id = :t AND user_pk = :pk AND revoked_at IS NULL"
            ),
            {"t": tenant_id, "pk": user_pk, "reason": reason},
        )
        session.execute(
            text(
                "UPDATE sys_api_tokens"
                " SET revoked_at = now(), revoked_reason = :reason"
                " WHERE tenant_id = :t AND user_pk = :pk AND revoked_at IS NULL"
            ),
            {"t": tenant_id, "pk": user_pk, "reason": reason},
        )
    return _row_to_account(row), must_revoke


def admin_reset_user_password(
    session: Session,
    *,
    tenant_id: str,
    user_pk: int,
    new_password: str,
    must_change_password: bool = True,
) -> tuple[UserAccount, int]:
    """管理员重置指定员工密码，并立即作废该员工全部活跃会话。"""
    existing = (
        session.execute(
            text(
                "SELECT user_pk, username FROM sys_users"
                " WHERE tenant_id = :t AND user_pk = :pk"
            ),
            {"t": tenant_id, "pk": user_pk},
        )
        .mappings()
        .first()
    )
    if existing is None:
        raise AuthError("未找到指定员工账号", status_code=404)
    username = str(existing["username"])
    try:
        pw_hash = hash_password(new_password, username=username)
    except PasswordPolicyError as exc:
        raise AuthError(str(exc), status_code=422) from None

    row = (
        session.execute(
            text(
                "UPDATE sys_users"
                " SET password_hash = :ph, must_change_password = :mcp, updated_at = now()"
                " WHERE tenant_id = :t AND user_pk = :pk"
                " RETURNING user_pk, tenant_id, username, display_name, role,"
                "           sales_rep_id, is_active, must_change_password,"
                "           created_by, created_at, last_login_at"
            ),
            {"ph": pw_hash, "mcp": must_change_password, "t": tenant_id, "pk": user_pk},
        )
        .mappings()
        .one()
    )
    revoked_rows = session.execute(
        text(
            "UPDATE sys_sessions"
            " SET revoked_at = now(), revoke_reason = 'admin_password_reset'"
            " WHERE tenant_id = :t AND user_pk = :pk AND revoked_at IS NULL"
            " RETURNING session_id"
        ),
        {"t": tenant_id, "pk": user_pk},
    ).all()
    session.execute(
        text(
            "UPDATE sys_api_tokens"
            " SET revoked_at = now(), revoked_reason = 'admin_password_reset'"
            " WHERE tenant_id = :t AND user_pk = :pk AND revoked_at IS NULL"
        ),
        {"t": tenant_id, "pk": user_pk},
    )
    return _row_to_account(row), len(revoked_rows)


def create_readonly_api_token(
    *,
    tenant_id: str,
    user_pk: int,
    label: str = "readonly_mcp",
    ttl_days: int = 90,
    client_ip: str = "",
    created_by: str = "",
    engine: Engine | None = None,
) -> tuple[int, str]:
    """签发受控只读 API Bearer Token（落库 sys_api_tokens，供只读接口 / WorkBuddy MCP 使用）。"""
    from shangmao.auth.api_tokens import create_personal_api_token

    _ = client_ip
    tid, raw_token, _prefix = create_personal_api_token(
        tenant_id=tenant_id,
        user_pk=user_pk,
        label=(label or "readonly_mcp")[:80],
        ttl_days=ttl_days,
        created_by=created_by,
        engine=engine,
    )
    return tid, raw_token


def list_auth_audit_logs(
    session: Session,
    *,
    tenant_id: str,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """按最新时间倒序查询当前企业认证与账号审计日志。"""
    clamped = max(1, min(200, int(limit)))
    rows = (
        session.execute(
            text(
                "SELECT log_id, event_type, username, actor_user_id, client_ip,"
                "       user_agent, success, detail, created_at"
                " FROM sys_auth_audit_logs"
                " WHERE tenant_id = :t"
                " ORDER BY created_at DESC, log_id DESC"
                " LIMIT :lim"
            ),
            {"t": tenant_id, "lim": clamped},
        )
        .mappings()
        .all()
    )
    return [
        {
            "log_id": int(r["log_id"]),
            "event_type": str(r["event_type"]),
            "username": str(r["username"]),
            "actor_user_id": str(r["actor_user_id"]),
            "client_ip": str(r["client_ip"]),
            "user_agent": str(r["user_agent"]),
            "success": bool(r["success"]),
            "detail": dict(r["detail"]) if r["detail"] else {},
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
        }
        for r in rows
    ]


def _atomic_write_json_0600(target: Path, payload: dict[str, Any]) -> None:
    """原子 0600 + O_NOFOLLOW 安全写入凭据文件（拒绝符号链接，零宽权限窗口）。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        if target.parent.is_symlink():
            raise AuthError(f"安全拦截：实例目录不得为符号链接（{target.parent}）", status_code=400)
        if target.is_symlink():
            raise AuthError(f"安全拦截：凭据文件不得为符号链接（{target}）", status_code=400)
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    if os.name != "nt" and tmp.is_symlink():
        tmp.unlink()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(tmp), flags, 0o600)
    try:
        try:
            view = memoryview(raw)
            written = 0
            while written < len(raw):
                written += os.write(fd, view[written:])
            os.fsync(fd)
        finally:
            os.close(fd)
        if os.name != "nt":
            os.chmod(tmp, 0o600)
        os.replace(tmp, target)
        if os.name != "nt":
            os.chmod(target, 0o600)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def ensure_local_boss_account(
    *,
    tenant_id: str = "default",
    runtime_dir: Path | None = None,
    engine: Engine | None = None,
) -> dict[str, Any]:
    """确保本机至少存在 1 个活跃老板账号（无账号时自动设密 0600 落盘，免填表单）。"""
    eng = engine if engine is not None else app_engine()
    resolved_dir = (
        runtime_dir.expanduser().resolve()
        if runtime_dir is not None
        else trusted_instance_dir()
    )
    cred_path = resolved_dir / "local_boss_credentials.json"
    norm_tenant = normalize_tenant_id(tenant_id or "default")

    if not has_any_admin(engine=eng):
        effective_tenant = norm_tenant
        if effective_tenant == "default":
            try:
                cand_count, sole_tid = detect_sole_data_tenant(engine=eng)
            except Exception:
                cand_count, sole_tid = 0, None
            if cand_count == 1 and sole_tid:
                effective_tenant = sole_tid
            elif cand_count > 1:
                raise AuthError(
                    "检测到库内存在多个企业账套数据，请通过 --tenant 指定目标账套",
                    status_code=409,
                )

        pw = f"Smb{secrets.token_urlsafe(18)}9a"
        res = bootstrap_initial_admin(
            tenant_id=effective_tenant,
            username="boss",
            display_name="本地老板",
            password=pw,
            role="boss",
            client_ip="127.0.0.1",
            user_agent="smb-open-cockpit",
            engine=eng,
        )
        _atomic_write_json_0600(
            cred_path,
            {
                "tenant_id": res.session.tenant_id,
                "username": res.session.username,
                "display_name": res.session.display_name,
                "role": res.session.role,
                "password": pw,
                "created_at": datetime.now(timezone.utc).isoformat(),
            },
        )
        return {
            "user_pk": res.session.user_pk,
            "tenant_id": res.session.tenant_id,
            "username": res.session.username,
            "display_name": res.session.display_name,
            "role": res.session.role,
            "created": True,
            "credentials_file": str(cred_path),
        }

    with owner_session(engine=engine) as session:
        sql = (
            "SELECT user_pk, tenant_id, username, display_name, role"
            " FROM sys_users"
            " WHERE is_active = TRUE AND role IN ('boss', 'admin')"
        )
        params: dict[str, Any] = {}
        if norm_tenant != "default":
            sql += " AND tenant_id = :t"
            params["t"] = norm_tenant
        sql += " ORDER BY CASE WHEN role = 'boss' THEN 0 ELSE 1 END, user_pk ASC LIMIT 1"
        row = session.execute(text(sql), params).mappings().first()

    if row is None:
        raise AuthError(f"账套 {norm_tenant} 下未找到活跃管理员账号", status_code=404)

    return {
        "user_pk": int(row["user_pk"]),
        "tenant_id": str(row["tenant_id"]),
        "username": str(row["username"]),
        "display_name": str(row["display_name"]),
        "role": str(row["role"]),
        "created": False,
        "credentials_file": str(cred_path) if cred_path.is_file() else None,
    }


def unlock_login_failures(
    *,
    username: str = "",
    client_ip: str = "",
    unlock_all: bool = False,
    engine: Engine | None = None,
) -> int:
    """管理员手工解除登录限流锁定（保留审计留痕，并将匹配失败标记转态为已解锁）。"""
    norm_user = (username or "").strip().lower()
    norm_ip = (client_ip or "").strip()
    if not unlock_all and not norm_user and not norm_ip:
        raise AuthError("请至少指定 --username、--ip 或 --all 之一", status_code=400)

    _, window_s = resolve_rate_limit_settings()
    clauses = [
        "event_type = 'login_failed'",
        "created_at >= now() - make_interval(secs => :win)",
    ]
    params: dict[str, Any] = {"win": window_s}
    if not unlock_all:
        sub_clauses: list[str] = []
        if norm_user:
            sub_clauses.append("lower(btrim(username)) = :u")
            params["u"] = norm_user
        if norm_ip:
            sub_clauses.append("client_ip = :ip")
            params["ip"] = norm_ip
        clauses.append("(" + " OR ".join(sub_clauses) + ")")

    where_sql = " AND ".join(clauses)
    with owner_session(engine=engine) as session:
        rows = session.execute(
            text(
                f"UPDATE sys_auth_audit_logs SET event_type = 'login_failed_unlocked'"
                f" WHERE {where_sql}"
                " RETURNING tenant_id"
            ),
            params,
        ).all()
        updated = len(rows)
        tenants = sorted({str(r[0]) for r in rows if r and r[0]}) or [""]
        for tid_row in tenants:
            session.execute(
                text(
                    "INSERT INTO sys_auth_audit_logs"
                    " (tenant_id, event_type, username, actor_user_id,"
                    "  client_ip, user_agent, success, detail)"
                    " VALUES (:tid, 'login_unlocked', :u, 'cli-admin',"
                    "         :ip, 'cli', TRUE, CAST(:detail AS jsonb))"
                ),
                {
                    "tid": tid_row,
                    "u": norm_user,
                    "ip": norm_ip,
                    "detail": json.dumps(
                        {
                            "unlock_all": bool(unlock_all),
                            "cleared_failures": updated,
                            "window_seconds": window_s,
                        },
                        ensure_ascii=False,
                    ),
                },
            )
    get_login_rate_limiter().unlock(client_ip=norm_ip, username=norm_user, unlock_all=unlock_all)
    return updated


__all__ = [
    "ADMIN_USER_ROLES",
    "ALL_USER_ROLES",
    "DEFAULT_API_TOKEN_TTL_SECONDS",
    "ROLE_LABELS_ZH",
    "AuthError",
    "LoginResult",
    "UserAccount",
    "admin_reset_user_password",
    "authenticate_password",
    "bootstrap_initial_admin",
    "change_own_password",
    "create_readonly_api_token",
    "create_user_account",
    "ensure_local_boss_account",
    "has_any_admin",
    "list_auth_audit_logs",
    "list_user_accounts",
    "normalize_role",
    "normalize_sales_rep_id",
    "normalize_tenant_id",
    "normalize_username",
    "record_auth_audit",
    "revoke_user_sessions",
    "unlock_login_failures",
    "update_user_account",
]
