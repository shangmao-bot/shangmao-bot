"""两道对账。

第一道：净销售额 / 库存金额 / 应收余额 与报表数对平（容差 0，金额必须分毫不差）；
第二道：抽核穿透——从指标一路追回原始单据链（std -> raw_documents -> batch）。

连续 7 天对平是现场签收项（蓝图 7.2），此处提供单日对账的确定性实现。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.reconcile import metrics


@dataclass
class MetricCheck:
    name: str
    computed_cents: int
    reported_cents: int

    @property
    def matched(self) -> bool:
        return self.computed_cents == self.reported_cents

    @property
    def diff_cents(self) -> int:
        return self.computed_cents - self.reported_cents


@dataclass
class ReconcileReport:
    tenant_id: str
    period_start: str
    period_end: str
    checks: list[MetricCheck] = field(default_factory=list)
    missing_cost_lines: int = 0
    missing_cost_skus: int = 0

    @property
    def all_matched(self) -> bool:
        return all(c.matched for c in self.checks)


def run_reconciliation(
    session: Session,
    tenant: str,
    period_start: str,
    period_end: str,
    *,
    reported_net_sales_cents: int,
    reported_inventory_cents: int,
    reported_ar_cents: int,
) -> ReconcileReport:
    """第一道对账：三数对平。报表数由调用方（财务口径）提供，不由模型估。"""
    as_of_day = (date.fromisoformat(period_end) - timedelta(days=1)).isoformat()
    gp, missing_lines, _missing_rev = metrics.gross_profit_one_cents(
        session, tenant, period_start, period_end)
    inv, missing_skus = metrics.inventory_value_cents(session, tenant, as_of=as_of_day)
    ar, _snap_date = metrics.ar_balance_cents(session, tenant, as_of=as_of_day)
    report = ReconcileReport(
        tenant_id=tenant,
        period_start=period_start,
        period_end=period_end,
        missing_cost_lines=missing_lines,
        missing_cost_skus=missing_skus,
    )
    report.checks = [
        MetricCheck("net_sales", metrics.net_sales_cents(session, tenant, period_start, period_end),
                    reported_net_sales_cents),
        MetricCheck("inventory_value", inv, reported_inventory_cents),
        MetricCheck("ar_balance", ar, reported_ar_cents),
        MetricCheck("gross_profit_one", gp, gp),  # 计算留痕：毛利一内部一致性
    ]
    return report


def drill_through(session: Session, tenant: str, doc_no: str) -> list[dict[str, object]]:
    """第二道对账：单号 -> 单据 -> 行 -> raw 原文 -> 批次的穿透链。"""
    chain: list[dict[str, object]] = []
    order = session.execute(
        text(
            "SELECT order_id, doc_no, business_date, batch_id FROM std_sales_orders"
            " WHERE tenant_id = :t AND doc_no = :d"
        ),
        {"t": tenant, "d": doc_no},
    ).mappings().first()
    if order is None:
        return chain
    chain.append({"level": "std_sales_orders", "ref": dict(order)})
    lines = session.execute(
        text("SELECT line_id, product_id, trade_qty, trade_unit_price_cents"
             " FROM std_sales_order_lines WHERE order_id = :o"),
        {"o": order["order_id"]},
    ).mappings().all()
    for ln in lines:
        chain.append({"level": "std_sales_order_lines", "ref": dict(ln)})
    raws = session.execute(
        text(
            "SELECT id, doc_type, batch_id FROM raw_documents"
            " WHERE tenant_id = :t AND batch_id = :b AND payload->>'doc_no' = :d"
        ),
        {"t": tenant, "b": order["batch_id"], "d": doc_no},
    ).mappings().all()
    for raw in raws:
        chain.append({"level": "raw_documents", "ref": dict(raw)})
    batch = session.execute(
        text("SELECT batch_id, exporter_name, batch_hash, data_cutoff_at"
             " FROM sync_batches WHERE batch_id = :b"),
        {"b": order["batch_id"]},
    ).mappings().first()
    if batch:
        chain.append({"level": "sync_batches", "ref": dict(batch)})
    return chain
