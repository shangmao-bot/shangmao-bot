"""v1.3.7 PostgreSQL 契约测试：8 表 dealer_bundle 端到端入库 + 驾驶舱 5 大模块全部解锁验证。"""

from __future__ import annotations

import csv
from pathlib import Path

import pytest
from sqlalchemy import text

from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_queries import CockpitFilters, query_overview
from shangmao.api.cockpit_queries_l23 import (
    query_expenses_roi,
    query_finance,
    query_fulfillment,
    query_procurement,
)
from shangmao.connectors.adapters.dealer_bundle import (
    build_standard_package_from_dealer_bundle,
)
from shangmao.ingest.tabular_importer import import_package

pytestmark = pytest.mark.contract


def _write_csv(path: Path, headers: list[str], rows: list[list[str]]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(headers)
        w.writerows(rows)


def test_v137_dealer_bundle_eight_csv_pg_roundtrip_and_cockpit_unlock(
    seed, tmp_path: Path
) -> None:
    """验证 8 张标准 CSV（销售/库存效期/门店/应收/回款/采购/费用/盘点）无损入 PG 并点亮驾驶舱。"""
    t = seed.tenant_id

    _write_csv(
        tmp_path / "stores.csv",
        ["store_id", "store_name", "area", "store_type", "tier", "salesperson", "monthly_target"],
        [["C100", "华联测试超市", "东区", "终端门店", "A", "王业务", ""]],
    )
    _write_csv(
        tmp_path / "sales.csv",
        [
            "order_id", "origin_order_no", "order_date", "store_id", "store_name",
            "sku_id", "sku_name", "category", "warehouse",
            "quantity", "unit_price", "cost_price", "amount",
            "return_quantity", "return_amount", "salesman_name",
            "stock_time", "sign_time", "sign_diff_quantity", "order_status", "unit_basis",
        ],
        [
            [
                "1", "XD20261201001", "2026-12-01", "C100", "华联测试超市",
                "G100", "纯净水550ml", "饮料", "一号主仓",
                "100", "2.00", "1.20", "200.00",
                "0", "0.00", "王业务",
                "2026-12-01 11:00:00", "2026-12-01 15:00:00", "0", "confirmed", "瓶",
            ],
        ],
    )
    _write_csv(
        tmp_path / "inventory.csv",
        [
            "sku_id", "sku_name", "category", "brand",
            "quantity", "available_quantity", "unit_cost", "total_value",
            "expiry_date", "warehouse", "stocktake_at", "unit_basis",
        ],
        [
            [
                "G100", "纯净水550ml", "饮料", "示例牌",
                "500", "480", "1.20", "600.00",
                "2026-12-20", "一号主仓", "2026-12-03", "瓶",
            ],
        ],
    )
    _write_csv(
        tmp_path / "receivables.csv",
        ["snapshot_date", "store_id", "store_name", "balance", "salesman_name", "area_name",
         "snapshot_scope"],
        [["2026-12-03", "C100", "华联测试超市", "1580.50", "王业务", "东区", "full"]],
    )
    _write_csv(
        tmp_path / "payments.csv",
        [
            "doc_no", "business_date", "posted_at", "bill_type", "trader_type",
            "trader_id", "trader_name", "account_name", "income", "expenditure", "fee_amount",
        ],
        [
            [
                "SK20261201001", "2026-12-01", "2026-12-01 16:30:00", "CONSUMER_PAID", "STORE",
                "C100", "华联测试超市", "对公银行", "150.00", "", "0.50",
            ],
            [
                "SK20261201001", "2026-12-01", "2026-12-01 16:31:00", "CONSUMER_PAID", "STORE",
                "C100", "华联测试超市", "微信收款", "50.00", "", "",
            ],
        ],
    )
    _write_csv(
        tmp_path / "purchases.csv",
        [
            "doc_no", "business_date", "supplier_id", "supplier_name", "warehouse",
            "sku_id", "sku_name", "category", "unit_basis",
            "quantity", "amount", "return_quantity", "return_amount", "po_status",
        ],
        [
            [
                "ZP-PO-2026-12-01-aaa1", "2026-12-01", "S1", "饮品厂方", "一号主仓",
                "G100", "纯净水550ml", "饮料", "瓶",
                "1000", "1200.00", "10", "12.00", "confirmed",
            ],
        ],
    )
    _write_csv(
        tmp_path / "fees.csv",
        ["doc_no", "line_no", "business_date", "charge_type", "bill_type_name", "amount"],
        [["ZP-FEE-2026-12-01-10", "201", "2026-12-01", "大店冲差特价", "客户费用单", "35.00"]],
    )
    _write_csv(
        tmp_path / "inventory_moves.csv",
        [
            "doc_no", "line_no", "business_date", "source_doc_no",
            "move_kind", "direction", "warehouse", "sku_id", "sku_name", "quantity",
        ],
        [
            [
                "ZP-ADJ-2026-12-01-w1", "gain-G100", "2026-12-01", "ZP-ADJ-2026-12-01-w1",
                "adjust", "gain", "一号主仓", "G100", "纯净水550ml", "6",
            ],
            [
                "ZP-ADJ-2026-12-01-w1", "loss-G100", "2026-12-01", "ZP-ADJ-2026-12-01-w1",
                "adjust", "loss", "一号主仓", "G100", "纯净水550ml", "2",
            ],
        ],
    )

    conv = build_standard_package_from_dealer_bundle(
        tmp_path, tenant_id=t, source_system="zhoupu"
    )
    with seed.session() as s, s.begin():
        summary = import_package(s, conv.package)
        assert summary.skipped_as_duplicate is False

        # 验证全部目标标准表均真实落库（无 FK / CHECK 报错）
        for tbl, expected_min in (
            ("std_sales_orders", 1),
            ("std_deliveries", 1),
            ("std_inventory_snapshots", 1),
            ("std_ar_snapshots", 1),
            ("std_payments", 2),
            ("std_bank_receipts", 2),
            ("std_purchase_orders", 2),
            ("std_purchase_order_lines", 2),
            ("std_fee_items", 2),
            ("std_inventory_moves", 2),
        ):
            cnt = int(
                s.scalar(text(f"SELECT COUNT(*) FROM {tbl} WHERE tenant_id = :t"), {"t": t}) or 0
            )
            assert cnt >= expected_min, f"{tbl} 期望 >= {expected_min}，实际 {cnt}"

        # 验证驾驶舱全部核心 Tab 真实解锁并精确出数
        viewer = ViewerContext(
            tenant_id=t,
            user_id="boss_test",
            role="boss",
            display_name="老板",
            is_demo=False,
        )
        filters = CockpitFilters(
            period_start="2026-12-01", period_end="2026-12-04", as_of_date="2026-12-03"
        )

        ov = query_overview(s, viewer, filters)
        assert ov.data["kpi"]["gross_sales_cents"] == 20_000
        assert ov.data["kpi"]["returns_cents"] == 0
        assert ov.data["kpi"]["net_sales_cents"] == 20_000

        fin = query_finance(s, viewer, filters)
        assert fin.data["kpi"]["ar_balance_cents"] == 158_050
        assert fin.data["kpi"]["payment_total_cents"] == 20_000

        proc = query_procurement(s, viewer, filters)
        assert proc.availability.status == "ready"
        assert proc.data["kpi"]["po_count"] == 2
        assert proc.data["kpi"]["total_po_amount_cents"] == 118_800
        assert proc.data["kpi"]["pending_available"] == 0

        ful = query_fulfillment(s, viewer, filters)
        assert ful.data["kpi"]["adjust_gain_count"] == 1
        assert ful.data["kpi"]["adjust_loss_count"] == 1

        exp = query_expenses_roi(s, viewer, filters)
        assert exp.availability.status != "locked"
        assert exp.data["kpi"]["total_fee_cents"] == 3_550
