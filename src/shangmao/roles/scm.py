"""供应链确定性规则：仓内 − 占用 − 当日承诺待交 < 0 -> 预警。"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.orm import Session


@dataclass(frozen=True)
class StockCommitWarning:
    warehouse_name: str
    sku: str
    gap: Decimal  # 缺口（负数）


def detect_stock_commit_gaps(session: Session, tenant: str, day: str) -> list[StockCommitWarning]:
    """当日已下单未出库承诺量 > 公司级可售量 的品项清单（按公司聚合，不按仓重复扣）。"""
    rows = session.execute(
        text(
            """
WITH latest_snap AS (
    SELECT DISTINCT ON (s.warehouse_id, s.product_id)
           s.warehouse_id, s.product_id, s.on_hand, s.allocated
    FROM std_inventory_snapshots s
    JOIN std_warehouses w ON w.warehouse_id = s.warehouse_id AND w.tenant_id = s.tenant_id
    WHERE s.tenant_id = :t AND w.is_sellable
      AND s.snapshot_date <= CAST(:d AS date)
      AND (s.retired_on IS NULL OR s.retired_on > CAST(:d AS date))
    ORDER BY s.warehouse_id, s.product_id, s.snapshot_date DESC, s.snapshot_id DESC
), snap AS (
    SELECT product_id, SUM(on_hand) AS on_hand, SUM(allocated) AS allocated
    FROM latest_snap
    GROUP BY product_id
), reversed_lines AS (
    SELECT rv.original_doc_id AS order_id, rl.product_id, SUM(rl.base_qty) AS rev_qty
    FROM std_sales_orders rv
    JOIN std_sales_order_lines rl
      ON rl.order_id = rv.order_id AND rl.tenant_id = rv.tenant_id
    WHERE rv.tenant_id = :t
      AND rv.order_status = 'confirmed'
      AND rv.is_reversal = TRUE
      AND rv.original_doc_id IS NOT NULL
      AND rv.business_date <= CAST(:d AS date)
    GROUP BY rv.original_doc_id, rl.product_id
), ordered AS (
    SELECT o.order_id, l.product_id,
           GREATEST(SUM(l.base_qty) - COALESCE(r.rev_qty, 0), 0) AS qty
    FROM std_sales_orders o
    JOIN std_sales_order_lines l
      ON l.order_id = o.order_id AND l.tenant_id = o.tenant_id
    LEFT JOIN reversed_lines r
      ON r.order_id = o.order_id AND r.product_id = l.product_id
    WHERE o.tenant_id = :t AND o.order_status = 'confirmed'
      AND o.business_date = CAST(:d AS date) AND NOT o.is_reversal
    GROUP BY o.order_id, l.product_id, r.rev_qty
    HAVING GREATEST(SUM(l.base_qty) - COALESCE(r.rev_qty, 0), 0) > 0
), shipped AS (
    SELECT d.sales_order_id, l.product_id,
           SUM(CASE WHEN d.is_reversal THEN -l.base_qty ELSE l.base_qty END) AS qty
    FROM std_deliveries d JOIN std_delivery_lines l ON l.delivery_id = d.delivery_id
    JOIN ordered o ON o.order_id = d.sales_order_id AND o.product_id = l.product_id
    WHERE d.tenant_id = :t AND d.business_date <= CAST(:d AS date)
    GROUP BY d.sales_order_id, l.product_id
), promised AS (
    SELECT o.product_id, SUM(GREATEST(o.qty - COALESCE(s.qty, 0), 0)) AS qty
    FROM ordered o LEFT JOIN shipped s ON s.sales_order_id = o.order_id
                                      AND s.product_id = o.product_id
    GROUP BY o.product_id
)
SELECT '全公司可售仓' AS wname, p.sku,
       snap.on_hand - snap.allocated - COALESCE(promised.qty, 0) AS gap
FROM snap
JOIN std_products p ON p.product_id = snap.product_id
LEFT JOIN promised ON promised.product_id = snap.product_id
WHERE snap.on_hand - snap.allocated - COALESCE(promised.qty, 0) < 0
"""
        ),
        {"t": tenant, "d": day},
    ).all()
    return [StockCommitWarning(str(w), str(sku), Decimal(str(g))) for w, sku, g in rows]
