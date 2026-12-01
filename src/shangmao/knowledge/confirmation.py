"""5 秒确认卡：个人库 -> 公司客户档案的唯一通道。

- create_matter：从个人库记录抽出一条"客户事项"，状态 pending_confirm；
- confirm_matter：一键确认 -> 晋级为公司档事实（kb_company_customer_facts）；
- reject_matter：拒绝 -> 留在个人库，公司档不出现；
- 公司档只存晋级后的事实文本，绝不复制个人原文整段。
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.orm import Session


class MatterStateError(RuntimeError):
    """事项状态非法（重复确认、确认不存在的事项等）。"""


def create_matter(
    session: Session,
    tenant: str,
    customer_id: int,
    *,
    matter_text: str,
    source_record_id: int,
    created_by: str,
    speaker_role: str | None = None,
) -> int:
    """从个人库记录创建待确认事项（5 秒确认卡的卡面内容）。"""
    owner = session.execute(
        text("SELECT owner_user_id FROM kb_personal_records WHERE record_id = :r"),
        {"r": source_record_id},
    ).scalar()
    if owner is None or str(owner) != created_by:
        raise MatterStateError("只能对自己的个人库记录发起确认")
    row = session.execute(
        text(
            "INSERT INTO kb_customer_matters"
            " (tenant_id, customer_id, matter_text, speaker_role, source_record_id, created_by)"
            " VALUES (:t, :c, :m, :sr, :rid, :u) RETURNING matter_id"
        ),
        {"t": tenant, "c": customer_id, "m": matter_text, "sr": speaker_role,
         "rid": source_record_id, "u": created_by},
    ).scalar()
    assert row is not None
    return int(row)


def confirm_matter(session: Session, matter_id: int, *, confirmed_by: str) -> int:
    """确认晋级：返回新事实 fact_id。仅事项发起人（个人库记录所有者）可确认。"""
    confirmed = session.scalar(
        text("UPDATE kb_customer_matters SET status = 'confirmed', confirmed_at = now()"
             " WHERE matter_id = :m AND status = 'pending_confirm' AND created_by = :u"
             " AND created_by = current_setting('app.user_id', true) RETURNING matter_id"),
        {"m": matter_id, "u": confirmed_by},
    )
    if confirmed is None:
        raise MatterStateError("仅可确认本人尚待确认的事项")
    fact = session.execute(
        text("SELECT fact_id FROM kb_company_customer_facts WHERE source_matter_id = :m"),
        {"m": matter_id},
    ).scalar_one()
    return int(fact)


def reject_matter(session: Session, matter_id: int, *, rejected_by: str) -> None:
    result = session.execute(
        text("UPDATE kb_customer_matters SET status = 'rejected'"
             " WHERE matter_id = :m AND status = 'pending_confirm' AND created_by = :u"
             " AND created_by = current_setting('app.user_id', true) RETURNING matter_id"),
        {"m": matter_id, "u": rejected_by},
    )
    if result.scalar() is None:
        raise MatterStateError(f"事项不存在或已处理: {matter_id}（操作人 {rejected_by}）")
