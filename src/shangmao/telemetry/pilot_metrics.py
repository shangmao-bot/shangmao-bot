"""无感观测：主动使用、线索转化、财务堵漏、FDE 工时。

只记录，不推送；留存 8 周（56 天，覆盖 30 天转化观察期）后硬删除。
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

RETENTION_DAYS = 56  # 须覆盖 14/30 天线索转化观察期（审计补修）


def log_event(
    session: Session, tenant: str, event_type: str,
    *, actor: str | None = None, payload: dict[str, Any] | None = None,
) -> None:
    session.execute(
        text(
            "INSERT INTO telemetry_events (tenant_id, event_type, actor_user_id, payload)"
            " VALUES (:t, :e, :a, CAST(:p AS jsonb))"
        ),
        {"t": tenant, "e": event_type, "a": actor,
         "p": json.dumps(payload or {}, ensure_ascii=False)},
    )


def purge_expired(session: Session) -> int:
    """删除超过留存期的事件，返回删除行数。"""
    row = session.execute(
        text(
            "DELETE FROM telemetry_events"
            " WHERE occurred_at < now() - make_interval(days => :d)"
            " RETURNING event_id"
        ),
        {"d": RETENTION_DAYS},
    ).all()
    return len(row)


def weekly_active_users(session: Session, tenant: str) -> list[str]:
    """近 7 天无催促主动使用人数（事件自发的，不含系统推送回执）。"""
    rows = session.execute(
        text(
            "SELECT DISTINCT actor_user_id FROM telemetry_events"
            " WHERE tenant_id = :t AND actor_user_id IS NOT NULL"
            " AND occurred_at >= now() - make_interval(days => 7)"
        ),
        {"t": tenant},
    ).all()
    return [str(r[0]) for r in rows]
