"""跨部门漏跟检测。

规则（确定性）：
- 到期未收：due_date < today 且 received_cents < receivable_cents；
- 证据缺件：evidence_status = 'expired' 或到期仍 'pending'；
- 每条漏跟带金额与责任部门，输出私信清单（由 IM 层发送，本模块不碰网络）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from sqlalchemy import text
from sqlalchemy.orm import Session


@dataclass(frozen=True)
class LeakItem:
    kind: str              # overdue_receivable / missing_evidence
    counterparty: str
    item_name: str
    amount_cents: int
    owner_dept: str | None
    detail: str


def detect_leaks(session: Session, tenant: str, *, today: date) -> list[LeakItem]:
    rows = session.execute(
        text(
            "SELECT counterparty, item_name, receivable_cents, received_cents,"
            "       due_date, owner_dept, evidence_status"
            " FROM fin_fee_ledger WHERE tenant_id = :t"
        ),
        {"t": tenant},
    ).all()
    leaks: list[LeakItem] = []
    for cp, item, recv, got, due, dept, ev in rows:
        outstanding = int(recv) - int(got)
        if due is not None and due < today and outstanding > 0:
            leaks.append(LeakItem(
                "overdue_receivable", str(cp), str(item), outstanding,
                str(dept) if dept else None,
                f"{cp}/{item} 到期未收 {outstanding} cents（账期 {due}）",
            ))
        if ev == "expired" or (due is not None and due < today and ev == "pending"):
            leaks.append(LeakItem(
                "missing_evidence", str(cp), str(item), 0,
                str(dept) if dept else None,
                f"{cp}/{item} 证据缺件/过期（状态 {ev}）",
            ))
    return leaks
