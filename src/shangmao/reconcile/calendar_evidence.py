"""期间证据。交易日可算与整段已核分开，范围为左闭右开。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.reconcile.metrics import return_coverage_for_period


@dataclass(frozen=True)
class CalendarEvidence:
    start: str
    end: str
    coverage_ids: tuple[int, ...]
    issues: tuple[str, ...]

    def proof(self) -> dict[str, object]:
        """只在完整时写入既有冻结快照，便于辨别历史局部结果和后补批次。"""
        if self.issues:
            raise ValueError("，".join(self.issues))
        return {"start": self.start, "end": self.end, "coverage_ids": list(self.coverage_ids)}


def calendar_evidence(
    session: Session, tenant: str, start: str, end: str, *, cutoff_at: str | None = None
) -> CalendarEvidence:
    first, until = date.fromisoformat(start), date.fromisoformat(end)
    if until <= first:
        raise ValueError("期间终点必须晚于起点")
    cov = return_coverage_for_period(session, tenant, start, end, require_calendar=True)
    params = {"t": tenant, "ps": start, "pe": end, "cut": cutoff_at}
    # 财务截点限制过账日，来源截数限制声明的业务日。月后导出的整月账仍可用于月结。
    # 先取最新声明，再验状态，较新的未知声明不能被旧的完整声明覆盖。
    rows = session.execute(
        text("""
        SELECT DISTINCT ON (c.domain,c.business_date)
               c.domain,c.business_date,c.coverage_id,c.status,
               c.business_date <= (b.data_cutoff_at AT TIME ZONE 'Asia/Shanghai')::date
                 AND (CAST(:cut AS timestamptz) IS NULL OR c.business_date <=
                      (CAST(:cut AS timestamptz) AT TIME ZONE 'Asia/Shanghai')::date)
        FROM sync_batch_coverage c JOIN sync_batches b USING(tenant_id,batch_id)
        WHERE c.tenant_id=:t AND c.business_date>=:ps AND c.business_date<:pe
          AND c.domain IN ('sales_lines','returns')
        ORDER BY c.domain,c.business_date,c.coverage_id DESC
    """),
        params,
    )
    known = {
        (key, day): int(i)
        for key, day, i, status, timely in rows
        if status == "complete" and timely
    }
    days = [first + timedelta(days=i) for i in range((until - first).days)]
    issues = []
    if not cov["complete"]:
        issues.append(str(cov.get("note") or "销售或退货待核"))
    for domain in ("sales_lines", "returns"):
        absent = [str(d) for d in days if (domain, d) not in known]
        if absent:
            issues.append(f"{domain} 未核日期 {'、'.join(absent)}")
    if cov.get("comparable") is not True and not issues:
        issues.append("销售与退货期间不可比")
    pending = session.scalars(
        text("""
        SELECT DISTINCT o.business_date FROM std_sales_orders o
        WHERE o.tenant_id=:t AND o.business_date>=:ps AND o.business_date<:pe
          AND (o.order_status IN ('pending_confirmation','header_only')
               OR (o.order_status='confirmed' AND NOT EXISTS (
                    SELECT 1 FROM std_sales_order_lines l
                    WHERE l.tenant_id=o.tenant_id AND l.order_id=o.order_id)))
        ORDER BY 1
    """),
        params,
    ).all()
    if pending:
        issues.append("sales_lines 单据或明细待核 " + "、".join(map(str, pending)))
    return CalendarEvidence(start, end, tuple(known.values()), tuple(issues))
