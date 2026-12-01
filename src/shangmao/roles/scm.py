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
WITH snap AS (
    SELECT s.product_id,
           SUM(s.on_hand) AS on_hand, SUM(s.allocated) AS allocated
    FROM std_inventory_snapshots s
    JOIN std_warehouses w ON w.warehouse_id = s.warehouse_id
    WHERE s.tenant_id = :t AND w.is_sellable
      AND s.snapshot_date = (SELECT MAX(snapshot_date) FROM std_inventory_snapshots
                             WHERE tenant_id = :t)
    GROUP BY s.product_id
), ordered AS (
    SELECT o.order_id, l.product_id, SUM(l.base_qty) AS qty
    FROM std_sales_orders o JOIN std_sales_order_lines l ON l.order_id = o.order_id
    WHERE o.tenant_id = :t AND o.business_date = :d AND NOT o.is_reversal
    GROUP BY o.order_id, l.product_id
), shipped AS (
    SELECT d.sales_order_id, l.product_id,
           SUM(CASE WHEN d.is_reversal THEN -l.base_qty ELSE l.base_qty END) AS qty
    FROM std_deliveries d JOIN std_delivery_lines l ON l.delivery_id = d.delivery_id
    JOIN ordered o ON o.order_id = d.sales_order_id AND o.product_id = l.product_id
    WHERE d.tenant_id = :t AND d.business_date <= :d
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
