"""余货反馈的复核依据。只有同一送达店、相同商品的可比付费净采购才算反证。"""

from __future__ import annotations

from datetime import date

from sqlalchemy import text
from sqlalchemy.orm import Session


def purchase_evidence(
    session: Session,
    tenant: str,
    as_of: date,
    window: int,
    feedback_ids: list[int],
) -> dict[int, tuple[bool, bool, bool]]:
    """按反馈去重，返回同品、异品、包装待核。观察窗限制新购，红冲和实退追至查询日。"""
    if not feedback_ids:
        return {}
    rows = session.execute(
        text("""
        WITH purchases AS (
            SELECT DISTINCT f.feedback_id, f.product_id AS expected,
                   f.business_date AS feedback_day,
                   f.customer_id, o.order_id, o.business_date, l.product_id
            FROM distill_visit_card_feedbacks f
            JOIN std_sales_orders o ON o.tenant_id=f.tenant_id
                AND COALESCE(o.delivery_store_id, o.billing_customer_id) = f.customer_id
            JOIN std_sales_order_lines l ON l.order_id=o.order_id
            WHERE f.tenant_id=:t AND f.feedback_id=ANY(:ids) AND f.product_id IS NOT NULL
              AND o.order_status='confirmed' AND NOT o.is_reversal
              AND o.business_date>f.business_date AND o.business_date<=f.business_date+:days
              AND o.business_date <= :asof
              AND NOT l.is_free_gift AND l.trade_qty>0 AND l.trade_unit_price_cents>0
              AND NOT EXISTS (
                  SELECT 1 FROM std_sales_orders rv WHERE rv.tenant_id=:t
                    AND rv.is_reversal AND rv.original_doc_id=o.order_id
                    AND rv.order_status='confirmed' AND rv.business_date<=:asof
                    AND NOT EXISTS (
                        SELECT 1 FROM std_sales_order_lines x WHERE x.order_id=rv.order_id
                    )
              )
        ), movements AS (
            SELECT p.*,l.base_unit,l.base_qty AS qty,l.trade_qty*l.trade_unit_price_cents AS amount
            FROM purchases p JOIN std_sales_order_lines l USING(order_id,product_id)
            WHERE NOT l.is_free_gift AND l.trade_qty>0 AND l.trade_unit_price_cents>0
            UNION ALL
            SELECT p.*,l.base_unit,-l.base_qty,-l.trade_qty*l.trade_unit_price_cents
            FROM purchases p JOIN std_sales_orders rv ON rv.original_doc_id=p.order_id
            JOIN std_sales_order_lines l ON l.order_id=rv.order_id AND l.product_id=p.product_id
            WHERE rv.tenant_id=:t AND rv.is_reversal AND rv.order_status='confirmed'
              AND rv.business_date<=:asof AND NOT l.is_free_gift
            UNION ALL
            SELECT p.*,l.base_unit,
                   CASE WHEN r.is_reversal THEN 1 ELSE -1 END*l.base_qty,
                   CASE WHEN r.is_reversal THEN 1 ELSE -1 END*l.trade_qty*l.trade_unit_price_cents
            FROM purchases p JOIN std_return_lines l ON l.product_id=p.product_id
            JOIN std_returns r ON r.return_id=l.return_id AND r.tenant_id=:t
            LEFT JOIN std_sales_order_lines src ON src.line_id=l.source_line_id
            WHERE r.return_status='confirmed' AND r.return_kind='goods_return'
              AND r.business_date<=:asof AND NOT l.is_free_gift
              AND COALESCE(src.order_id,l.source_order_id)=p.order_id
              AND NOT EXISTS (
                  SELECT 1 FROM std_returns rv WHERE rv.tenant_id=:t AND rv.is_reversal
                    AND rv.original_doc_id=r.return_id AND rv.return_status='confirmed'
                    AND rv.business_date<=:asof AND NOT EXISTS (
                        SELECT 1 FROM std_return_lines x WHERE x.return_id=rv.return_id
                    )
              )
        ), remaining AS (
            SELECT feedback_id, expected, product_id, customer_id, feedback_day,
                   min(base_unit) AS unit, count(DISTINCT base_unit) AS units
            FROM movements GROUP BY feedback_id,expected,product_id,customer_id,feedback_day
            HAVING sum(qty)>0 AND sum(amount)>0
        ), checked AS (
            SELECT n.*,
                   n.units=1 AND btrim(n.unit)<>'' AND (previous.unit IS NULL
                       OR previous.unit=n.unit) AS comparable
            FROM remaining n LEFT JOIN LATERAL (
                SELECT l.base_unit AS unit FROM std_sales_orders o
                JOIN std_sales_order_lines l ON l.order_id=o.order_id
                WHERE o.tenant_id=:t AND o.business_date<=n.feedback_day
                  AND COALESCE(o.delivery_store_id,o.billing_customer_id)=n.customer_id
                  AND o.order_status='confirmed' AND NOT o.is_reversal
                  AND l.product_id=n.product_id AND NOT l.is_free_gift
                  AND l.trade_qty>0 AND l.trade_unit_price_cents>0
                ORDER BY o.business_date DESC,o.order_id DESC,l.line_id DESC LIMIT 1
            ) previous ON TRUE
        )
        SELECT feedback_id, bool_or(product_id=expected AND comparable),
               bool_or(product_id<>expected), bool_or(product_id=expected AND NOT comparable)
        FROM checked GROUP BY feedback_id
    """),
        {"t": tenant, "asof": as_of, "days": window, "ids": feedback_ids},
    )
    return {key: (same, other, unknown) for key, same, other, unknown in rows}
