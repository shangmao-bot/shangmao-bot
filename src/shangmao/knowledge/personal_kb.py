"""个人知识库：免手工录入、幂等、锁死本人。

录音卡转译 / 会后 1 分钟口述 / 企微留言先入个人库（RLS 强制只有本人可见），
进公司档必须另走 5 秒确认卡。幂等键防重复落库。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session


@dataclass(frozen=True)
class PersonalRecord:
    record_id: int
    source: str
    content_text: str
    recorded_at: str
    duplicated: bool


def add_record(
    session: Session,
    tenant: str,
    owner_user_id: str,
    *,
    source: str,
    content: str,
    recorded_at: str,
    idempotency_key: str,
    speaker_label: str | None = None,
    consent_status: str = "unknown",
    external_ref: str | None = None,
) -> PersonalRecord:
    """落一条个人库记录。同一 (owner, idempotency_key) 重复提交返回已存在记录。"""
    existing = session.execute(
        text(
            "SELECT record_id, source, content_text, recorded_at FROM kb_personal_records"
            " WHERE tenant_id = :t AND owner_user_id = :u AND idempotency_key = :k"
        ),
        {"t": tenant, "u": owner_user_id, "k": idempotency_key},
    ).first()
    if existing is not None:
        return PersonalRecord(int(existing[0]), str(existing[1]), str(existing[2]),
                              str(existing[3]), duplicated=True)
    row = session.execute(
        text(
            "INSERT INTO kb_personal_records"
            " (tenant_id, owner_user_id, source, content_text, recorded_at,"
            "  speaker_label, consent_status, external_ref, idempotency_key)"
            " VALUES (:t, :u, :s, :c, CAST(:ra AS timestamptz), :sl, :cs, :er, :k)"
            " RETURNING record_id"
        ),
        {
            "t": tenant, "u": owner_user_id, "s": source, "c": content, "ra": recorded_at,
            "sl": speaker_label, "cs": consent_status, "er": external_ref, "k": idempotency_key,
        },
    ).scalar()
    assert row is not None
    return PersonalRecord(int(row), source, content, recorded_at, duplicated=False)


def list_own_records(
    session: Session, tenant: str, owner_user_id: str, *, limit: int = 50
) -> list[dict[str, Any]]:
    """本人查自己的记录。RLS 保证别人（包括老板）拿不到。"""
    rows = session.execute(
        text(
            "SELECT record_id, source, content_text, recorded_at, speaker_label, consent_status"
            " FROM kb_personal_records"
            " WHERE tenant_id = :t AND owner_user_id = :u"
            " ORDER BY recorded_at DESC LIMIT :lim"
        ),
        {"t": tenant, "u": owner_user_id, "lim": limit},
    ).mappings().all()
    return [dict(r) for r in rows]
