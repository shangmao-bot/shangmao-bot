"""安全会话 Cookie 与受控 API Bearer Token 管理（V21-WO-04）。

铁律：
1. 生成 256-bit 随机令牌，数据库只保存 SHA-256 摘要，绝不落明文令牌；
2. Cookie 强制 HttpOnly + SameSite=Lax，检测到 HTTPS / 可信反代 HTTPS 自动附带 Secure；
3. 支持滑动空闲过期 + 绝对最大过期；用户停用或改密时关联会话即时失效。
"""

from __future__ import annotations

import hashlib
import os
import secrets
from dataclasses import dataclass

from fastapi import Request, Response
from sqlalchemy import Engine, text

from shangmao.auth.rate_limit import is_trusted_proxy_ip
from shangmao.db.engine import app_engine
from shangmao.db.session import system_session

SESSION_COOKIE_NAME = "smb_session"
DEFAULT_IDLE_TTL_SECONDS = 8 * 3600  # 8 小时空闲过期
DEFAULT_ABSOLUTE_TTL_SECONDS = 7 * 24 * 3600  # 7 天绝对上限
DEFAULT_API_TOKEN_TTL_SECONDS = 90 * 24 * 3600  # 90 天只读令牌默认有效期


@dataclass(frozen=True)
class AuthenticatedSession:
    """已通过数据库核验的活跃会话或只读 API 令牌。"""

    session_id: int
    user_pk: int
    tenant_id: str
    username: str
    display_name: str
    role: str
    sales_rep_id: str | None
    kind: str  # 'web' | 'api_token'
    read_only: bool
    must_change_password: bool

    @property
    def effective_rls_user_id(self) -> str:
        """进入 rls_session 的稳定业务用户标识。

        业务员（sales）优先映射 sales_rep_id，精确命中 std_assignments.rep_user_id；
        其他岗位或未填 sales_rep_id 时使用归一化 username。
        """
        if self.role == "sales" and self.sales_rep_id:
            return self.sales_rep_id
        return self.username


def hash_token(raw_token: str) -> str:
    """对原始会话/API/扫码令牌做 SHA-256 十六进制摘要（64 字符）。"""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_token(*, prefix: str = "") -> tuple[str, str]:
    """生成 256-bit 加密随机令牌，返回 (raw_token, token_hash)。"""
    raw = f"{prefix}{secrets.token_urlsafe(32)}"
    return raw, hash_token(raw)


def is_secure_request(request: Request) -> bool:
    """判断当前请求是否走 HTTPS（支持可信反向代理透传 X-Forwarded-Proto）。"""
    if os.getenv("SMB_COOKIE_SECURE") == "1":
        return True
    if request.url.scheme.lower() == "https":
        return True
    peer = request.client.host if request.client else ""
    if peer and is_trusted_proxy_ip(peer, allow_loopback_default=True):
        proto = request.headers.get("X-Forwarded-Proto", "").split(",", 1)[0].strip().lower()
        if proto == "https":
            return True
    return False


def set_session_cookie(
    response: Response,
    raw_token: str,
    *,
    secure: bool,
    max_age: int = DEFAULT_ABSOLUTE_TTL_SECONDS,
) -> None:
    """写入标准安全会话 Cookie（HttpOnly + SameSite=Lax + HTTPS 自动 Secure）。"""
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=raw_token,
        max_age=max_age,
        path="/",
        httponly=True,
        samesite="lax",
        secure=secure,
    )


def clear_session_cookie(response: Response, *, secure: bool) -> None:
    """清除浏览器会话 Cookie。"""
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=secure,
    )


def create_session(
    *,
    tenant_id: str,
    user_pk: int,
    kind: str = "web",
    read_only: bool = False,
    label: str = "",
    client_ip: str = "",
    user_agent: str = "",
    idle_seconds: int = DEFAULT_IDLE_TTL_SECONDS,
    absolute_seconds: int = DEFAULT_ABSOLUTE_TTL_SECONDS,
    engine: Engine | None = None,
) -> tuple[int, str]:
    """签发 Web 会话或受控 API 令牌，返回 (session_id, raw_token)。"""
    prefix = "smb_pat_" if kind == "api_token" else ""
    raw_token, token_digest = generate_token(prefix=prefix)
    eng = engine if engine is not None else app_engine()
    with system_session(engine=eng) as session:
        sid = session.execute(
            text(
                "SELECT fn_auth_create_session("
                "  :tenant, :upk, :thash, :kind, :ro, :lbl, :ip, :ua, :idle, :abs"
                ")"
            ),
            {
                "tenant": tenant_id,
                "upk": user_pk,
                "thash": token_digest,
                "kind": kind,
                "ro": read_only,
                "lbl": label,
                "ip": client_ip,
                "ua": user_agent,
                "idle": idle_seconds,
                "abs": absolute_seconds,
            },
        ).scalar_one()
    return int(sid), raw_token


def validate_token(
    raw_token: str,
    *,
    kind: str = "web",
    touch: bool = True,
    slide_seconds: int = DEFAULT_IDLE_TTL_SECONDS,
    engine: Engine | None = None,
) -> AuthenticatedSession | None:
    """核验会话 Cookie 或 API Bearer Token；过期、撤销或账号停用一律返回 None。"""
    cleaned = (raw_token or "").strip()
    if len(cleaned) < 20 or len(cleaned) > 256:
        return None
    digest = hash_token(cleaned)
    eng = engine if engine is not None else app_engine()
    if kind == "api_token":
        with system_session(engine=eng) as session:
            tok_row = (
                session.execute(
                    text(
                        "SELECT token_id, user_pk, tenant_id, username, display_name,"
                        "       role, sales_rep_id, scopes, must_change_password"
                        " FROM fn_auth_lookup_api_token(:thash, :touch, '')"
                    ),
                    {"thash": digest, "touch": touch},
                )
                .mappings()
                .first()
            )
        if tok_row is not None and tuple(str(x) for x in (tok_row["scopes"] or ())) == (
            "readonly",
        ):
            return AuthenticatedSession(
                session_id=int(tok_row["token_id"]),
                user_pk=int(tok_row["user_pk"]),
                tenant_id=str(tok_row["tenant_id"]),
                username=str(tok_row["username"]),
                display_name=str(tok_row["display_name"]),
                role=str(tok_row["role"]),
                sales_rep_id=str(tok_row["sales_rep_id"]) if tok_row["sales_rep_id"] else None,
                kind="api_token",
                read_only=True,
                must_change_password=bool(tok_row["must_change_password"]),
            )
    with system_session(engine=eng) as session:
        row = (
            session.execute(
                text(
                    "SELECT session_id, user_pk, tenant_id, username, display_name,"
                    "       role, sales_rep_id, kind, read_only, must_change_password"
                    " FROM fn_auth_validate_session(:thash, :kind, :touch, :slide)"
                ),
                {
                    "thash": digest,
                    "kind": kind,
                    "touch": touch,
                    "slide": slide_seconds,
                },
            )
            .mappings()
            .first()
        )
    if row is None:
        return None
    return AuthenticatedSession(
        session_id=int(row["session_id"]),
        user_pk=int(row["user_pk"]),
        tenant_id=str(row["tenant_id"]),
        username=str(row["username"]),
        display_name=str(row["display_name"]),
        role=str(row["role"]),
        sales_rep_id=str(row["sales_rep_id"]) if row["sales_rep_id"] else None,
        kind=str(row["kind"]),
        read_only=bool(row["read_only"]),
        must_change_password=bool(row["must_change_password"]),
    )


def revoke_session_by_token(
    raw_token: str,
    *,
    reason: str = "logout",
    engine: Engine | None = None,
) -> int:
    """注销单条会话令牌，返回受影响行数。"""
    cleaned = (raw_token or "").strip()
    if not cleaned:
        return 0
    digest = hash_token(cleaned)
    eng = engine if engine is not None else app_engine()
    with system_session(engine=eng) as session:
        cnt = session.execute(
            text("SELECT fn_auth_revoke_sessions(:thash, NULL, :reason, '')"),
            {"thash": digest, "reason": reason},
        ).scalar_one()
    return int(cnt or 0)


def revoke_user_sessions(
    user_pk: int,
    *,
    reason: str = "admin_revoke",
    keep_raw_token: str = "",
    engine: Engine | None = None,
) -> int:
    """作废指定用户的全部（或除当前外的全部）活跃会话；强制全踢时同步吊销其只读 API Token。"""
    keep_hash = hash_token(keep_raw_token) if keep_raw_token else ""
    eng = engine if engine is not None else app_engine()
    with system_session(engine=eng) as session:
        cnt = session.execute(
            text("SELECT fn_auth_revoke_sessions('', :upk, :reason, :keep)"),
            {"upk": user_pk, "reason": reason, "keep": keep_hash},
        ).scalar_one()
        tok_cnt = 0
        if not keep_hash:
            tok_cnt = int(
                session.execute(
                    text("SELECT fn_auth_revoke_user_api_tokens(:upk, :reason)"),
                    {"upk": user_pk, "reason": reason},
                ).scalar_one()
                or 0
            )
    return int(cnt or 0) + tok_cnt
