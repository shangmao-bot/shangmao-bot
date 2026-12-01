"""60 秒一次性手机扫码授权票据（V21-WO-04）。

安全边界：
1. 仅限已登录账号为自己签发（或 boss/admin 为同租户指定账号签发）；
2. 库内仅存 SHA-256 哈希；默认 60 秒过期（上限 120 秒）；
3. 核销走数据库单条原子 UPDATE，彻底阻断并发重放；
4. 签发人或目标账号一旦停用，未核销票据立即失效，且支持签发人随时主动撤销。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError

from shangmao.auth.sessions import (
    AuthenticatedSession,
    create_session,
    generate_token,
    hash_token,
)
from shangmao.db.engine import app_engine
from shangmao.db.session import system_session

DEFAULT_QR_TTL_SECONDS = 60
MIN_QR_TTL_SECONDS = 15
MAX_QR_TTL_SECONDS = 120


class QrTicketError(ValueError):
    """扫码票据签发、核销或撤销异常。"""


@dataclass(frozen=True)
class IssuedQrTicket:
    qr_id: int
    raw_token: str
    expires_at: datetime
    ttl_seconds: int
    target_user_pk: int


@dataclass(frozen=True)
class RedeemedQrResult:
    qr_id: int
    session_id: int
    raw_session_token: str
    session: AuthenticatedSession


def issue_qr_ticket(
    *,
    tenant_id: str,
    issuer_user_pk: int,
    target_user_pk: int | None = None,
    ttl_seconds: int = DEFAULT_QR_TTL_SECONDS,
    client_ip: str = "",
    actor_username: str = "",
    engine: Engine | None = None,
) -> IssuedQrTicket:
    """为本机登录用户（或管理员指定的同租户员工）签发 60 秒一次性扫码票据。"""
    target_pk = issuer_user_pk if target_user_pk is None else int(target_user_pk)
    clamped_ttl = max(MIN_QR_TTL_SECONDS, min(MAX_QR_TTL_SECONDS, int(ttl_seconds)))
    raw_token, token_digest = generate_token(prefix="smb_qr_")
    eng = engine if engine is not None else app_engine()
    try:
        with system_session(engine=eng) as session:
            row = (
                session.execute(
                    text(
                        "SELECT qr_id, expires_at FROM fn_auth_issue_qr_token("
                        "  :tenant, :issuer, :target, :thash, :ttl, :ip"
                        ")"
                    ),
                    {
                        "tenant": tenant_id,
                        "issuer": issuer_user_pk,
                        "target": target_pk,
                        "thash": token_digest,
                        "ttl": clamped_ttl,
                        "ip": client_ip,
                    },
                )
                .mappings()
                .one()
            )
            session.execute(
                text(
                    "SELECT fn_auth_record_audit("
                    "  :tenant, 'qr_issued', :uname, :actor, :ip, '', TRUE, CAST(:detail AS jsonb)"
                    ")"
                ),
                {
                    "tenant": tenant_id,
                    "uname": actor_username,
                    "actor": actor_username or str(issuer_user_pk),
                    "ip": client_ip,
                    "detail": json.dumps(
                        {
                            "qr_id": int(row["qr_id"]),
                            "target_user_pk": target_pk,
                            "ttl_seconds": clamped_ttl,
                        },
                        ensure_ascii=False,
                    ),
                },
            )
    except DBAPIError as exc:
        msg = str(exc)
        if "QR_TARGET_FORBIDDEN" in msg:
            raise QrTicketError("仅老板或管理员可为他人签发扫码授权码") from None
        if "ISSUER_NOT_ACTIVE" in msg or "TARGET_NOT_ACTIVE" in msg:
            raise QrTicketError("签发人或目标账号不可用") from None
        raise
    return IssuedQrTicket(
        qr_id=int(row["qr_id"]),
        raw_token=raw_token,
        expires_at=row["expires_at"],
        ttl_seconds=clamped_ttl,
        target_user_pk=target_pk,
    )


def redeem_qr_ticket(
    raw_token: str,
    *,
    client_ip: str = "",
    user_agent: str = "",
    engine: Engine | None = None,
) -> RedeemedQrResult:
    """原子核销一次性扫码票据并换取真实 Web 会话；过期/重放/停用一律拒绝。"""
    cleaned = (raw_token or "").strip()
    if len(cleaned) < 20 or len(cleaned) > 256:
        raise QrTicketError("扫码授权票据无效或已过期")
    digest = hash_token(cleaned)
    eng = engine if engine is not None else app_engine()
    with system_session(engine=eng) as session:
        row = (
            session.execute(
                text(
                    "SELECT qr_id, user_pk, tenant_id, username, display_name, role, sales_rep_id"
                    " FROM fn_auth_redeem_qr_token(:thash, :ip)"
                ),
                {"thash": digest, "ip": client_ip},
            )
            .mappings()
            .first()
        )
    if row is None:
        raise QrTicketError("扫码授权票据无效、已过期或已被使用")

    tenant_id = str(row["tenant_id"])
    user_pk = int(row["user_pk"])
    username = str(row["username"])
    qr_id = int(row["qr_id"])

    session_id, raw_session_token = create_session(
        tenant_id=tenant_id,
        user_pk=user_pk,
        kind="web",
        read_only=False,
        label="qr_mobile_login",
        client_ip=client_ip,
        user_agent=user_agent,
        engine=eng,
    )
    with system_session(engine=eng) as session:
        session.execute(
            text(
                "SELECT fn_auth_record_audit("
                "  :tenant, 'qr_redeemed', :uname, :uname, :ip, :ua, TRUE, CAST(:detail AS jsonb)"
                ")"
            ),
            {
                "tenant": tenant_id,
                "uname": username,
                "ip": client_ip,
                "ua": user_agent,
                "detail": json.dumps({"qr_id": qr_id, "session_id": session_id}),
            },
        )
    auth_session = AuthenticatedSession(
        session_id=session_id,
        user_pk=user_pk,
        tenant_id=tenant_id,
        username=username,
        display_name=str(row["display_name"]),
        role=str(row["role"]),
        sales_rep_id=str(row["sales_rep_id"]) if row["sales_rep_id"] else None,
        kind="web",
        read_only=False,
        must_change_password=False,
    )
    return RedeemedQrResult(
        qr_id=qr_id,
        session_id=session_id,
        raw_session_token=raw_session_token,
        session=auth_session,
    )


def revoke_qr_ticket(
    *,
    tenant_id: str,
    qr_id: int,
    actor_user_pk: int,
    actor_is_admin: bool = False,
    actor_username: str = "",
    client_ip: str = "",
    engine: Engine | None = None,
) -> bool:
    """撤销尚未核销的扫码授权票据。"""
    eng = engine if engine is not None else app_engine()
    with system_session(engine=eng) as session:
        revoked = bool(
            session.execute(
                text("SELECT fn_auth_revoke_qr_token(:tenant, :qid, :actor, :admin)"),
                {
                    "tenant": tenant_id,
                    "qid": qr_id,
                    "actor": actor_user_pk,
                    "admin": actor_is_admin,
                },
            ).scalar_one()
        )
        if revoked:
            session.execute(
                text(
                    "SELECT fn_auth_record_audit("
                    "  :tenant, 'qr_revoked', :uname, :actor, :ip, '', TRUE, CAST(:detail AS jsonb)"
                    ")"
                ),
                {
                    "tenant": tenant_id,
                    "uname": actor_username,
                    "actor": actor_username or str(actor_user_pk),
                    "ip": client_ip,
                    "detail": json.dumps({"qr_id": qr_id}),
                },
            )
    return revoked
