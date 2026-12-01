"""保守事项-订单关联器（V1.2 §7.2）。

判定阶梯（宁缺毋滥）：
1. confirmed_by_ref：事项文本含明确采购单号（J-17 式）或 ERP 单号（S-217 式），
   且主体规格与订单行核对一致（SKU 或品名出现在事项文本里）；
2. candidate_unconfirmed：只有门店 + 规格 + 时间相近（±3 天），
   如实回答"待确认"，绝不当实锤；
3. UNIQUE(matter_id, erp_order_line_id) 从根上防重复计数。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import text
from sqlalchemy.orm import Session

_REF = re.compile(r"\b([A-Z]+-\d+)\b")


@dataclass
class LinkOutcome:
    confirmed: list[int] = field(default_factory=list)   # erp_order_line_id
    candidates: list[int] = field(default_factory=list)
    note: str = ""


def _insert_link(session: Session, tenant: str, matter_id: int, line_id: int, status: str) -> None:
    session.execute(
        text(
            "INSERT INTO kb_matter_order_links"
            " (tenant_id, matter_id, erp_order_line_id, link_status)"
            " VALUES (:t, :m, :l, :s) ON CONFLICT (matter_id, erp_order_line_id) DO NOTHING"
        ),
        {"t": tenant, "m": matter_id, "l": line_id, "s": status},
    )


def _spec_matches(matter_text: str, sku: str, product_name: str) -> bool:
    """主体规格核对：SKU 或品名要在事项文本里出现，才算"说的是同一物"。"""
    text_lower = matter_text.lower()
    return sku.lower() in text_lower or product_name.lower() in text_lower


def link_matter_to_orders(
    session: Session,
    tenant: str,
    matter_id: int,
    matter_text: str,
    customer_id: int,
    *,
    matter_date: date,
    window_days: int = 3,
) -> LinkOutcome:
    outcome = LinkOutcome()
    refs = set(_REF.findall(matter_text))

    # 路径 1：明确单号 + 规格核对 + 客户一致 -> confirmed_by_ref
    # （单号硬证据也不能挂到别的客户单据上）
    for ref in refs:
        rows = session.execute(
            text(
                """
SELECT l.line_id, p.sku, p.name
FROM std_sales_order_lines l
JOIN std_sales_orders o ON o.order_id = l.order_id
JOIN std_products p ON p.product_id = l.product_id
WHERE o.tenant_id = :t
  AND COALESCE(o.delivery_store_id, o.billing_customer_id) = :cid
  AND (o.doc_no = :ref
       OR EXISTS (
           SELECT 1 FROM raw_documents rd
           WHERE rd.tenant_id = :t AND rd.doc_type = 'sales_order_lines'
             AND rd.payload->>'doc_no' = o.doc_no
             AND rd.payload->>'sku' = p.sku
             AND CAST(rd.payload->>'trade_qty' AS numeric) = l.trade_qty
             AND CAST(rd.payload->>'trade_unit_price' AS numeric)
                 = l.trade_unit_price_cents / 100.0
             AND rd.payload->>'source_ref' = :ref))
"""
            ),
            {"t": tenant, "ref": ref, "cid": customer_id},
        ).all()
        for line_id, sku, name in rows:
            if _spec_matches(matter_text, str(sku), str(name)):
                _insert_link(session, tenant, matter_id, int(line_id), "confirmed_by_ref")
                outcome.confirmed.append(int(line_id))

    if outcome.confirmed:
        outcome.note = f"已按明确单号关联 {len(outcome.confirmed)} 行"
        return outcome

    # 路径 2：门店 + 规格 + 时间相近 -> 仅候选
    rows = session.execute(
        text(
            """
SELECT l.line_id, p.sku, p.name
FROM std_sales_order_lines l
JOIN std_sales_orders o ON o.order_id = l.order_id
JOIN std_products p ON p.product_id = l.product_id
WHERE o.tenant_id = :t
  AND COALESCE(o.delivery_store_id, o.billing_customer_id) = :c
  AND o.business_date BETWEEN :d0 AND :d1
"""
        ),
        {"t": tenant, "c": customer_id,
         "d0": matter_date.fromordinal(matter_date.toordinal() - window_days),
         "d1": matter_date.fromordinal(matter_date.toordinal() + window_days)},
    ).all()
    for line_id, sku, name in rows:
        if _spec_matches(matter_text, str(sku), str(name)):
            _insert_link(session, tenant, matter_id, int(line_id), "candidate_unconfirmed")
            outcome.candidates.append(int(line_id))
    outcome.note = (
        f"仅门店+规格+时间相近，{len(outcome.candidates)} 行待确认"
        if outcome.candidates else "无可关联订单行"
    )
    return outcome
