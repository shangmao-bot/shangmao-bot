"""净额费用台账。

五金额字段：应收 / 实收 / 确认补偿 / 实际垫付 / 已冲减成本。
毛利二 = 毛利一 + 确认补偿 − 实际垫付
（已冲减成本的返利只披露，绝不重复计入毛利二）。
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.orm import Session


def upsert_fee_entry(
    session: Session,
    tenant: str,
    period: str,
    counterparty: str,
    item_name: str,
    *,
    receivable_cents: int = 0,
    received_cents: int = 0,
    confirmed_comp_cents: int = 0,
    advanced_cents: int = 0,
    cost_offset_cents: int = 0,
    due_date: str | None = None,
    owner_dept: str | None = None,
    evidence_status: str = "pending",
) -> int:
    row = session.execute(
        text(
            "INSERT INTO fin_fee_ledger"
            " (tenant_id, period, counterparty, item_name, receivable_cents, received_cents,"
            "  confirmed_comp_cents, advanced_cents, cost_offset_cents, due_date, owner_dept,"
            "  evidence_status)"
            " VALUES (:t, :p, :cp, :it, :r, :rc, :cc, :ad, :co, :dd, :od, :es)"
            " ON CONFLICT (tenant_id, period, counterparty, item_name) DO UPDATE SET"
            "  receivable_cents = EXCLUDED.receivable_cents,"
            "  received_cents = EXCLUDED.received_cents,"
            "  confirmed_comp_cents = EXCLUDED.confirmed_comp_cents,"
            "  advanced_cents = EXCLUDED.advanced_cents,"
            "  cost_offset_cents = EXCLUDED.cost_offset_cents,"
            "  due_date = EXCLUDED.due_date, owner_dept = EXCLUDED.owner_dept,"
            "  evidence_status = EXCLUDED.evidence_status, updated_at = now()"
            " RETURNING entry_id"
        ),
        {"t": tenant, "p": period, "cp": counterparty, "it": item_name,
         "r": receivable_cents, "rc": received_cents, "cc": confirmed_comp_cents,
         "ad": advanced_cents, "co": cost_offset_cents, "dd": due_date,
         "od": owner_dept, "es": evidence_status},
    ).scalar()
    assert row is not None
    return int(row)


def gross_profit_two_cents(
    session: Session, tenant: str, period: str, gross_profit_one_cents: int
) -> tuple[int, int]:
    """返回 (毛利二, 已冲减成本合计)。后者仅披露，防重复计入。"""
    row = session.execute(
        text(
            "SELECT COALESCE(SUM(confirmed_comp_cents), 0),"
            "       COALESCE(SUM(advanced_cents), 0),"
            "       COALESCE(SUM(cost_offset_cents), 0)"
            " FROM fin_fee_ledger WHERE tenant_id = :t AND period = :p"
        ),
        {"t": tenant, "p": period},
    ).one()
    comp, advanced, offset = int(row[0]), int(row[1]), int(row[2])
    gp2 = gross_profit_one_cents + comp - advanced
    return gp2, offset
