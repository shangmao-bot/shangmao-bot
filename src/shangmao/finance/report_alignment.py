"""口径对齐卡与变更双向确认流。

财务改口径 -> 发通知 -> 运营确认后才生效；未确认的变更不得进入报数。
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.orm import Session


class CaliberStateError(RuntimeError):
    pass


def propose_caliber_change(
    session: Session, tenant: str, caliber_key: str,
    old_definition: str, new_definition: str, *, proposed_by: str,
) -> int:
    row = session.execute(
        text(
            "INSERT INTO fin_caliber_notifications"
            " (tenant_id, caliber_key, old_definition, new_definition, proposed_by)"
            " VALUES (:t, :k, :o, :n, :p) RETURNING notification_id"
        ),
        {"t": tenant, "k": caliber_key, "o": old_definition, "n": new_definition,
         "p": proposed_by},
    ).scalar()
    assert row is not None
    return int(row)


def confirm_caliber_change(session: Session, notification_id: int, *, confirmed_by: str) -> None:
    row = session.execute(
        text(
            "UPDATE fin_caliber_notifications"
            " SET status = 'confirmed', confirmed_by = :u, confirmed_at = now()"
            " WHERE notification_id = :n AND status = 'pending_confirm'"
            " RETURNING notification_id"
        ),
        {"n": notification_id, "u": confirmed_by},
    ).scalar()
    if row is None:
        raise CaliberStateError(f"口径变更不存在或已处理: {notification_id}")


def active_caliber(session: Session, tenant: str, caliber_key: str) -> str | None:
    """取当前生效口径：最近一条已确认变更的新定义，否则 None（用默认口径）。"""
    row = session.execute(
        text(
            "SELECT new_definition FROM fin_caliber_notifications"
            " WHERE tenant_id = :t AND caliber_key = :k AND status = 'confirmed'"
            " ORDER BY confirmed_at DESC LIMIT 1"
        ),
        {"t": tenant, "k": caliber_key},
    ).scalar()
    return str(row) if row is not None else None
