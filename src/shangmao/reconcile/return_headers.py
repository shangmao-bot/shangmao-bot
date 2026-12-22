"""净销归属的公共判断。单头金额不分摊到商品或品牌。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session


@dataclass(frozen=True)
class UnallocatedReturn:
    day: str
    week: str
    doc_no: str
    cents: int | None


def unallocated_header_returns(
    session: Session,
    tenant: str,
    start: str,
    end: str,
    as_of: str,
    *,
    join_sql: str = "",
    filter_sql: str = "",
    filters: dict[str, Any] | None = None,
) -> tuple[UnallocatedReturn, ...]:
    """仅使用调用端的固定维度/岗位 SQL。整单红冲归原单，补明细后不再计单头。"""
    rows = session.execute(
        text(f"""
        SELECT DISTINCT r.business_date::text,
               to_char(date_trunc('week', r.business_date)::date, 'IYYY-"W"IW'),
               r.doc_no, CASE WHEN r.is_reversal THEN NULL ELSE r.header_return_amount_cents END
        FROM std_returns r
        {join_sql}
        WHERE r.tenant_id=:t AND r.business_date>=:ps AND r.business_date<:pe
          AND r.business_date<=:as_of AND r.return_status='confirmed'
          AND r.header_return_amount_cents IS DISTINCT FROM 0
          AND NOT EXISTS (SELECT 1 FROM std_return_lines l WHERE l.return_id=r.return_id)
          AND (
              (NOT r.is_reversal AND NOT EXISTS (
                  SELECT 1 FROM std_returns rev
                  WHERE rev.tenant_id=r.tenant_id AND rev.original_doc_id=r.return_id
                    AND rev.return_status='confirmed' AND rev.is_reversal
                    AND rev.business_date<=:as_of
                    AND NOT EXISTS (
                        SELECT 1 FROM std_return_lines x WHERE x.return_id=rev.return_id
                    )
              ))
              OR (r.is_reversal AND NOT EXISTS (
                  SELECT 1 FROM std_returns orig
                  WHERE orig.tenant_id=r.tenant_id AND orig.return_id=r.original_doc_id
                    AND orig.return_status='confirmed' AND NOT orig.is_reversal
                    AND orig.business_date<=:as_of
              ))
          )
          {filter_sql}
        ORDER BY 1,3
    """),
        {**(filters or {}), "t": tenant, "ps": start, "pe": end, "as_of": as_of},
    )
    return tuple(UnallocatedReturn(*row) for row in rows)
