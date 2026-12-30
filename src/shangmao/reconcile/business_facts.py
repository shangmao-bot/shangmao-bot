"""按基础单位追出入库，按整数分分别追结算、费用及回单。会话由上层提供 RLS 身份。"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session


def ordered_base_qty(
    session: Session, sku: str, *, period: tuple[str, str] | None = None
) -> Decimal | None:
    where_period = " AND o.business_date >= :ps AND o.business_date < :pe" if period else ""
    params: dict[str, Any] = {"sku": sku}
    if period:
        params["ps"], params["pe"] = period
    val = session.scalar(
        text(f"""
        SELECT SUM(
            (CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
            * COALESCE(l.ordered_base_qty, l.base_qty)
        )
        FROM std_sales_order_lines l JOIN std_sales_orders o USING(order_id)
        JOIN std_products p USING(product_id)
        WHERE o.order_status IN ('confirmed', 'header_only')
          AND (:sku = '' OR p.sku = :sku){where_period}
    """),
        params,
    )
    return None if val is None else Decimal(str(val))


def evidenced_shipped_base_qty(
    session: Session, sku: str, *, period: tuple[str, str] | None = None
) -> Decimal | None:
    """已取得出库/交接凭据的实发基础数量（不代表整盘全量已发齐）。"""
    where_period = " AND d.business_date >= :ps AND d.business_date < :pe" if period else ""
    params: dict[str, Any] = {"sku": sku}
    if period:
        params["ps"], params["pe"] = period
    val = session.scalar(
        text(f"""
        SELECT SUM((CASE WHEN d.is_reversal THEN -1 ELSE 1 END) * l.base_qty)
        FROM std_delivery_lines l JOIN std_deliveries d USING(delivery_id)
        JOIN std_products p USING(product_id)
        WHERE (:sku = '' OR p.sku = :sku){where_period}
    """),
        params,
    )
    return None if val is None else Decimal(str(val))


def delivery_coverage_summary(
    session: Session, sku: str = "", *, period: tuple[str, str] | None = None
) -> dict[str, Any]:
    """核查范围内非红冲销售订单行是否均已有出库凭据覆盖。"""
    where_o_period = " AND o.business_date >= :ps AND o.business_date < :pe" if period else ""
    where_d_period = " AND d.business_date >= :ps AND d.business_date < :pe" if period else ""
    params: dict[str, Any] = {"sku": sku}
    if period:
        params["ps"], params["pe"] = period
    rows = session.execute(
        text(f"""
        SELECT o.doc_no,
               EXISTS (
                   SELECT 1
                   FROM std_delivery_lines dl
                   JOIN std_deliveries d ON d.delivery_id = dl.delivery_id
                   LEFT JOIN v_link_fulfillment vf
                     ON vf.tenant_id = d.tenant_id
                    AND vf.source_kind = 'delivery_line'
                    AND vf.source_line_id_pk = dl.line_id
                   WHERE d.tenant_id = o.tenant_id
                     {where_d_period}
                     AND (
                         dl.source_line_id = l.line_id
                         OR vf.resolved_order_line_id = l.line_id
                         OR (
                             dl.source_line_id IS NULL
                             AND vf.resolved_order_line_id IS NULL
                             AND d.sales_order_id = o.order_id
                             AND dl.product_id = l.product_id
                             AND (
                                 SELECT COUNT(*)
                                 FROM std_sales_order_lines l2
                                 WHERE l2.order_id = o.order_id
                                   AND l2.product_id = l.product_id
                             ) = 1
                         )
                     )
               ) AS is_covered
        FROM std_sales_order_lines l
        JOIN std_sales_orders o ON o.order_id = l.order_id
        JOIN std_products p ON p.product_id = l.product_id
        WHERE NOT o.is_reversal
          AND o.order_status IN ('confirmed', 'header_only')
          AND (:sku = '' OR p.sku = :sku)
          {where_o_period}
        ORDER BY o.business_date, o.doc_no, l.line_id
    """),
        params,
    ).mappings().all()
    total = len(rows)
    covered = sum(1 for r in rows if bool(r["is_covered"]))
    uncovered_docs: list[str] = []
    for r in rows:
        if not bool(r["is_covered"]) and str(r["doc_no"]) not in uncovered_docs:
            uncovered_docs.append(str(r["doc_no"]))
    return {
        "total_order_lines": total,
        "covered_order_lines": covered,
        "uncovered_order_lines": total - covered,
        "uncovered_order_docs": uncovered_docs,
    }


def shipped_base_qty(
    session: Session, sku: str, *, period: tuple[str, str] | None = None
) -> Decimal | None:
    """全量实发基础数量；任一销售订单行缺少出库凭据覆盖时返回 None（待核）。"""
    evidenced = evidenced_shipped_base_qty(session, sku, period=period)
    if evidenced is None:
        return None
    cov = delivery_coverage_summary(session, sku, period=period)
    if cov["uncovered_order_lines"] > 0:
        return None
    return evidenced


def signed_base_qty(
    session: Session, sku: str, *, period: tuple[str, str] | None = None
) -> Decimal | None:
    where_period = " AND d.business_date >= :ps AND d.business_date < :pe" if period else ""
    params: dict[str, Any] = {"sku": sku}
    if period:
        params["ps"], params["pe"] = period
    val = session.scalar(
        text(f"""
        SELECT CASE WHEN COUNT(l.signed_base_qty)=COUNT(*) THEN
          SUM((CASE WHEN d.is_reversal THEN -1 ELSE 1 END) * l.signed_base_qty) END
        FROM std_delivery_lines l JOIN std_deliveries d USING(delivery_id)
        JOIN std_products p USING(product_id)
        WHERE (:sku = '' OR p.sku = :sku){where_period}
    """),
        params,
    )
    return None if val is None else Decimal(str(val))


def return_receipt_summary(
    session: Session, sku: str = "", *, period: tuple[str, str] | None = None
) -> dict[str, Any]:
    """核查销退行是否具备实物回仓凭据（received_base_qty 或 sale_return 库存移动流水）。"""
    where_period = " AND r.business_date >= :ps AND r.business_date < :pe" if period else ""
    params: dict[str, Any] = {"sku": sku}
    if period:
        params["ps"], params["pe"] = period
    rows = session.execute(
        text(f"""
        WITH mv AS (
            SELECT tenant_id, source_doc_no, sku, SUM(base_qty) AS move_qty
            FROM std_inventory_moves
            WHERE move_kind = 'sale_return'
            GROUP BY tenant_id, source_doc_no, sku
        )
        SELECT r.doc_no,
               p.sku,
               r.is_reversal,
               l.base_qty,
               l.received_base_qty,
               mv.move_qty
        FROM std_return_lines l
        JOIN std_returns r ON r.return_id = l.return_id
        JOIN std_products p ON p.product_id = l.product_id
        LEFT JOIN mv
          ON mv.tenant_id = r.tenant_id
         AND mv.source_doc_no = r.doc_no
         AND mv.sku = p.sku
        WHERE (:sku = '' OR p.sku = :sku)
          AND r.return_status = 'confirmed'
          {where_period}
        ORDER BY r.business_date, r.doc_no, l.line_id
    """),
        params,
    ).mappings().all()

    after_sales = Decimal(0)
    verified_received = Decimal(0)
    unverified_lines = 0
    seen_mv_keys: set[tuple[str, str, bool]] = set()
    for row in rows:
        sign = Decimal(-1) if row["is_reversal"] else Decimal(1)
        after_sales += sign * Decimal(str(row["base_qty"]))
        if row["received_base_qty"] is not None:
            verified_received += sign * Decimal(str(row["received_base_qty"]))
        elif row["move_qty"] is not None:
            mkey = (str(row["doc_no"]), str(row["sku"]), bool(row["is_reversal"]))
            if mkey not in seen_mv_keys:
                seen_mv_keys.add(mkey)
                verified_received += sign * Decimal(str(row["move_qty"]))
        else:
            unverified_lines += 1

    return {
        "return_lines": len(rows),
        "unverified_return_lines": unverified_lines,
        "after_sales_return_base_qty": after_sales if rows else Decimal(0),
        "verified_return_received_base_qty": (
            None if unverified_lines > 0 else (verified_received if rows else Decimal(0))
        ),
    }


def net_shipped_base_qty(
    session: Session, sku: str, *, period: tuple[str, str] | None = None
) -> Decimal | None:
    """净发货基础数量 = 全量实发 - 实证销退回仓；缺全量实发或缺回仓凭据时返回 None（待核）。"""
    shipped = shipped_base_qty(session, sku, period=period)
    if shipped is None:
        return None
    ret_info = return_receipt_summary(session, sku, period=period)
    if ret_info["unverified_return_lines"] > 0:
        return None
    verified_returned = ret_info["verified_return_received_base_qty"] or Decimal(0)
    return shipped - verified_returned


def count_differences(
    session: Session, sku: str, *, period: tuple[str, str] | None = None
) -> list[dict[str, Any]]:
    """每盘点仓品以最近期初为起点，仓内流入加、流出减。盘点日按日终。"""
    ps, pe = period or ("", "")
    return [
        dict(row)
        for row in session.execute(
            text("""
        SELECT c.doc_no,c.business_date,c.warehouse_name,l.sku,m.expected,l.counted_qty,
               l.counted_qty-m.expected AS difference
        FROM std_stock_counts c JOIN std_stock_count_lines l USING(tenant_id,doc_no)
        LEFT JOIN LATERAL (
            SELECT SUM(CASE WHEN i.to_warehouse=c.warehouse_name THEN i.base_qty
                            ELSE -i.base_qty END) AS expected
            FROM std_inventory_moves i WHERE i.sku=l.sku
              AND c.warehouse_name IN (i.from_warehouse,i.to_warehouse)
              AND i.business_date BETWEEN (
                  SELECT MAX(o.business_date) FROM std_inventory_moves o WHERE o.sku=l.sku
                    AND o.to_warehouse=c.warehouse_name AND o.move_kind='opening'
                    AND o.business_date<=c.business_date) AND c.business_date
        ) m ON TRUE
        WHERE (:sku='' OR l.sku=:sku)
          AND (:ps='' OR c.business_date>=CAST(:ps AS date))
          AND (:pe='' OR c.business_date<CAST(:pe AS date))
        ORDER BY c.business_date DESC,c.doc_no,l.sku
    """),
            {"sku": sku, "ps": ps, "pe": pe},
        ).mappings()
    ]


def settlement_evidence(
    session: Session, doc: str, *, period: tuple[str, str] | None = None
) -> list[dict[str, Any]]:
    ps, pe = period or ("", "")
    return [
        dict(row)
        for row in session.execute(
            text("""
        SELECT s.doc_no, s.counterparty,
          (SELECT SUM(l.amount_cents) FROM std_settlement_lines l
           WHERE l.tenant_id = s.tenant_id AND l.doc_no = s.doc_no) AS settled,
          (SELECT SUM(f.amount_cents) FROM v_link_fee_attribution f
           WHERE f.tenant_id = s.tenant_id
             AND f.effective_settlement_doc_no = s.doc_no) AS fees,
          (SELECT SUM(b.allocated_cents) FROM v_link_receipt_allocation b
           WHERE b.tenant_id = s.tenant_id
             AND b.target_doc_type = 'settlement'
             AND b.target_doc_no = s.doc_no) AS bank,
          ARRAY(SELECT source_doc_no FROM std_settlement_lines l
                WHERE l.tenant_id = s.tenant_id AND l.doc_no = s.doc_no
                ORDER BY l.line_no) AS sources,
          ARRAY(SELECT DISTINCT f.doc_no FROM v_link_fee_attribution f
                WHERE f.tenant_id = s.tenant_id AND f.effective_settlement_doc_no = s.doc_no
                ORDER BY f.doc_no) AS fee_docs,
          ARRAY(SELECT DISTINCT b.receipt_doc_no FROM v_link_receipt_allocation b
                WHERE b.tenant_id = s.tenant_id
                  AND b.target_doc_type = 'settlement'
                  AND b.target_doc_no = s.doc_no
                ORDER BY b.receipt_doc_no) AS bank_docs
        FROM std_settlements s
        WHERE (:doc = '' OR s.doc_no = :doc)
          AND (:ps = '' OR s.business_date >= CAST(:ps AS date))
          AND (:pe = '' OR s.business_date < CAST(:pe AS date))
        ORDER BY s.business_date, s.doc_no
    """),
            {"doc": doc, "ps": ps, "pe": pe},
        ).mappings()
    ]
