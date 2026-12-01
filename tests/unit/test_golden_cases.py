"""10 类手算黄金样例回归（WO-04 放行门禁）。

每个样例走真实导入器进库，再用 metrics 的 SQL 聚合对手算期望值。
期望值全是人工算好的；对不上就停，不许调值凑绿。
"""

from __future__ import annotations

import pytest
from sqlalchemy import text

from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.reconcile import metrics
from tests.fixtures import golden_erp_cases as G

pytestmark = pytest.mark.unit

NOV = ("2026-11-01", "2026-12-01")
OCT = ("2026-10-01", "2026-11-01")


def _import(seed, case: dict) -> tuple[object, str]:
    pkg = StandardPackage(
        tenant_id=seed.tenant_id,
        batch_hash=case["tables"].get("_hash", f"h-{id(case)}"),
        data_cutoff_at="2026-11-24T23:59:59+08:00",
        exporter_name="golden",
        tables={k: v for k, v in case["tables"].items() if not k.startswith("_")},
    )
    with seed.session() as s:
        summary = import_package(s, pkg)
        s.commit()
    return summary, seed.tenant_id


def test_01_split_order_net_sales(seed):
    _, t = _import(seed, G.CASE_01_SPLIT)
    with seed.session() as s:
        assert metrics.net_sales_cents(s, t, *NOV) == G.CASE_01_SPLIT["expect_net_sales_cents"]


def test_02_full_return_nets_zero(seed):
    _, t = _import(seed, G.CASE_02_FULL_RETURN)
    with seed.session() as s:
        assert metrics.net_sales_cents(s, t, *NOV) == 0


def test_03_cross_period_reversal(seed):
    _, t = _import(seed, G.CASE_03_CROSS_PERIOD_REVERSAL)
    with seed.session() as s:
        assert metrics.net_sales_cents(s, t, *OCT) == 200_00
        assert metrics.net_sales_cents(s, t, *NOV) == -200_00


def test_04_free_gift_excluded(seed):
    _, t = _import(seed, G.CASE_04_FREE_GIFT)
    with seed.session() as s:
        assert metrics.net_sales_cents(s, t, *NOV) == 100_00


def test_05_mixed_units(seed):
    _, t = _import(seed, G.CASE_05_MIXED_UNITS)
    with seed.session() as s:
        assert metrics.net_sales_cents(s, t, *NOV) == 480_00


def test_06_hq_billing_counted_once_and_terminal_zero(seed):
    _, t = _import(seed, G.CASE_06_HQ_BILLING)
    with seed.session() as s:
        assert metrics.net_sales_cents(s, t, *NOV) == 100_00
        assert metrics.net_sales_cents(s, t, *NOV, customer_roles=("terminal",)) == 0


def test_07_cross_warehouse_inventory_value(seed):
    _, t = _import(seed, G.CASE_07_CROSS_WAREHOUSE)
    with seed.session() as s:
        value, missing = metrics.inventory_value_cents(s, t)
        assert value == 150_00
        assert missing == 0


def test_08_one_payment_multi_order(seed):
    _, t = _import(seed, G.CASE_08_ONE_PAYMENT_MULTI_ORDER)
    with seed.session() as s:
        alloc_sum = s.execute(
            text("SELECT SUM(amount_cents) FROM std_payment_allocations WHERE tenant_id = :t"),
            {"t": t},
        ).scalar()
        pay_sum = s.execute(
            text("SELECT SUM(amount_cents) FROM std_payments WHERE tenant_id = :t"), {"t": t}
        ).scalar()
        assert int(alloc_sum) == int(pay_sum) == 300_00
        ar, _ = metrics.ar_balance_cents(s, t)
        assert ar == 0


def test_09_missing_cost_degrades_with_disclosure(seed):
    _, t = _import(seed, G.CASE_09_MISSING_COST_DEGRADE)
    with seed.session() as s:
        assert metrics.net_sales_cents(s, t, *NOV) == 200_00
        # 缺成本行收入与成本一并剔除：毛利一 0，缺成本收入 200 单列披露
        gp1, missing, missing_rev = metrics.gross_profit_one_cents(s, t, *NOV)
        assert gp1 == 0
        assert missing == 1
        assert missing_rev == 200_00
        # 无账期客户：payment_term_days 必须是 NULL，不是默认值
        term = s.execute(
            text("SELECT payment_term_days FROM std_customers WHERE tenant_id = :t"), {"t": t}
        ).scalar()
        assert term is None


def test_10_sub_distributor_excluded_from_terminal_baseline(seed):
    _, t = _import(seed, G.CASE_10_SUB_DISTRIBUTOR_EXCLUDE)
    with seed.session() as s:
        assert metrics.net_sales_cents(s, t, *NOV) == 800_00
        assert metrics.net_sales_cents(s, t, *NOV, customer_roles=("terminal",)) == 100_00
