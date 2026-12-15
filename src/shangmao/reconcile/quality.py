"""两级数据体检。

- blocking：主销品成本待核 / 大额负库存等 -> 暂停受影响指标，明确披露；
- tolerable：历史尾差 / 长尾 -> 仅隔离标注，不派改账任务骚扰内勤。

阈值由 configs/customers/<tenant>/business_rules.yaml 给，缺省用保守默认。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.reconcile.cost_evidence import COSTED_SALES_LINES_SQL


class Severity(str, Enum):
    BLOCKING = "blocking"
    TOLERABLE = "tolerable"


@dataclass(frozen=True)
class QualityIssue:
    severity: Severity
    code: str
    detail: str


def run_quality_checks(
    session: Session,
    tenant: str,
    *,
    top_sales_limit_cents: int = 1_000_000,
    negative_stock_limit: float = 100.0,
) -> list[QualityIssue]:
    issues: list[QualityIssue] = []

    # 主销品成本待核 -> blocking（毛利不可信，暂停受影响指标）
    rows = session.execute(
        text(
            f"""
SELECT p.sku, SUM(l.trade_qty * l.trade_unit_price_cents) AS sales_cents
FROM {COSTED_SALES_LINES_SQL} l
JOIN std_sales_orders o ON o.order_id = l.order_id
JOIN std_products p ON p.product_id = l.product_id
WHERE o.tenant_id = :t
  AND l.unit_cost_cents IS NULL
  AND NULLIF(l.cost_amount_cents, 0) IS NULL
  AND NOT l.is_free_gift
GROUP BY p.sku HAVING SUM(l.trade_qty * l.trade_unit_price_cents) >= :lim
"""
        ),
        {"t": tenant, "lim": top_sales_limit_cents},
    ).all()
    for sku, sales in rows:
        issues.append(QualityIssue(Severity.BLOCKING, "main_sku_zero_cost",
                                   f"主销品 {sku} 交易成本待核（涉及销售额 {sales} 分），"
                                   "暂停毛利类指标"))
    # 长尾品成本待核 -> tolerable
    tail = session.execute(
        text(
            f"""
SELECT count(DISTINCT p.sku) FROM {COSTED_SALES_LINES_SQL} l
JOIN std_sales_orders o ON o.order_id = l.order_id
JOIN std_products p ON p.product_id = l.product_id
WHERE o.tenant_id = :t
  AND l.unit_cost_cents IS NULL
  AND NULLIF(l.cost_amount_cents, 0) IS NULL
  AND NOT l.is_free_gift
"""
        ),
        {"t": tenant},
    ).scalar()
    if tail and not rows:
        issues.append(QualityIssue(Severity.TOLERABLE, "tail_zero_cost",
                                   f"{tail} 个长尾品交易成本待核，隔离标注"))

    # 大额负库存 -> blocking；小额尾差 -> tolerable
    neg = session.execute(
        text(
            "SELECT w.name, p.sku, s.on_hand FROM std_inventory_snapshots s"
            " JOIN std_products p ON p.product_id = s.product_id"
            " JOIN std_warehouses w ON w.warehouse_id = s.warehouse_id"
            " WHERE s.tenant_id = :t AND s.on_hand < 0"
        ),
        {"t": tenant},
    ).all()
    for wh, sku, qty in neg:
        if abs(float(qty)) >= negative_stock_limit:
            issues.append(QualityIssue(Severity.BLOCKING, "large_negative_stock",
                                       f"{wh}/{sku} 大额负库存 {qty}，暂停库存类指标"))
        else:
            issues.append(QualityIssue(Severity.TOLERABLE, "tail_negative_stock",
                                       f"{wh}/{sku} 小额负库存 {qty}，隔离标注"))
    return issues
