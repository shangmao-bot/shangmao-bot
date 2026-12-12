"""端到端测试：ERP 抓取标准三表 → 自动入库 PostgreSQL → 幂等复导 → 驾驶舱 API 出数。"""

from __future__ import annotations

import csv
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from shangmao.api.app import create_app
from shangmao.auth.service import create_user_account
from shangmao.connectors.auto_fetch import import_existing_bundle

pytestmark = pytest.mark.e2e


def _write_csv(path: Path, headers: list[str], rows: list[list[str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(headers)
        writer.writerows(rows)


@pytest.mark.parametrize("with_evidence", [True, False])
def test_fetched_dealer_bundle_imports_idempotently_and_powers_cockpit(
    with_evidence: bool, seed, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = seed.tenant_id
    monkeypatch.setenv("SMB_LINK_SECRET", "autofetch-e2e-secret-0123456789abcdef")

    _write_csv(
        tmp_path / "stores.csv",
        ["store_id", "store_name", "area", "store_type", "tier", "salesperson", "monthly_target"],
        [["S001", "示例便利店一号", "城区一线", "终端门店", "A", "业务员甲", "10000"]],
    )
    _write_csv(
        tmp_path / "sales.csv",
        [
            "order_id",
            "origin_order_no",
            "order_date",
            "store_id",
            "store_name",
            "sku_id",
            "sku_name",
            "category",
            "quantity",
            "unit_price",
            "cost_price",
            "amount",
            "return_quantity",
            "return_amount",
            "unit_basis", "source_system", "source_table", "data_confidence",
            "source_base_qty", "source_base_unit", "source_cost_price",
        ],
        [
            [
                "ZP001",
                "XD20261110001",
                "2026-11-10",
                "S001",
                "示例便利店一号",
                "SKU001",
                "示例苏打水350ml",
                "饮料",
                "20",
                "25.00",
                "18.00",
                "500.00",
                "0",
                "0",
                "瓶", "zhoupu", "toliman_report_sales_detail", "baseCostPrice",
                "20", "瓶", "18.00" if with_evidence else "",
            ]
        ],
    )
    _write_csv(
        tmp_path / "inventory.csv",
        [
            "sku_id",
            "sku_name",
            "category",
            "quantity",
            "unit_cost",
            "expiry_date",
            "warehouse",
            "stocktake_at",
        ],
        [["SKU001", "示例苏打水350ml", "饮料", "120", "18.00", "2027-05-01", "总仓", "2026-11-10"]],
    )

    # 1) 首次导入
    with seed.session() as session:
        res1 = import_existing_bundle(
            tmp_path, system="zhoupu", tenant_id=tenant, session=session, dry_run=False
        )
    assert res1.ok is True
    assert res1.batch_id is not None
    assert res1.skipped_as_duplicate is False

    # 2) 原样复导：严格幂等跳过，批次不翻倍
    with seed.session() as session:
        res2 = import_existing_bundle(
            tmp_path, system="zhoupu", tenant_id=tenant, session=session, dry_run=False
        )
    assert res2.ok is True
    assert res2.skipped_as_duplicate is True
    assert res2.batch_id == res1.batch_id

    # 3) 建老板账号登录后查驾驶舱总览，确认真实入库数字直接点亮看板（500 元 = 50000 分）
    with seed.session() as session, session.begin():
        create_user_account(
            session,
            tenant_id=tenant,
            username="boss_autofetch",
            password="StrongPass!2026",
            display_name="演示老板",
            role="boss",
        )

    app = create_app()
    with TestClient(app) as client:
        login = client.post(
            "/api/auth/login",
            json={"tenant_id": tenant, "username": "boss_autofetch", "password": "StrongPass!2026"},
            headers={"X-SMB-CSRF": "1"},
        )
        assert login.status_code == 200, login.text
        ov = client.get("/api/workbench/overview?date_from=2026-11-01&date_to=2026-11-30")
        assert ov.status_code == 200, ov.text
        data = ov.json()["data"]
        kpi = data["kpi"]
        assert kpi["gross_sales_cents"] == 50000
        assert kpi["net_sales_cents"] == 50000
        if with_evidence:
            assert kpi["gross_profit_one_cents"] == 14000  # (25 - 18) * 20 = 140 元
        else:
            # 即使成本列与库存进价一致，缺少原交易单价凭据仍须待核。
            assert kpi["gross_profit_one_cents"] is None
            assert kpi["missing_cost_rows"] == 1
        assert data["stock_summary"] is not None
        assert "expired_dead_stock_lots" in data["stock_summary"]
        proc = client.get("/api/workbench/procurement?date_from=2026-11-01&date_to=2026-11-30")
        assert proc.status_code == 200, proc.text
        proc_data = proc.json()["data"]
        assert proc_data["blocks"]["stock_ready"] is True
        assert proc_data["stock_items_total_count"] == 1
        assert proc_data["kpi"]["inventory_value_cents"] == 216000  # 120 * 18 元


def test_fetched_bundle_penny_conservation_and_duplicate_sku_inline_returns_e2e(
    seed, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证半厘单价 1 分钱守恒 + 同单同 SKU 双行内嵌退货端到端入库零误差、零 ImportRejected。"""
    tenant = "t-autofetch-penny-e2e"
    monkeypatch.setenv("SMB_LINK_SECRET", "autofetch-e2e-secret-0123456789abcdef")

    _write_csv(
        tmp_path / "stores.csv",
        ["store_id", "store_name", "area", "store_type"],
        [["S001", "示例精算门店", "南区", "终端门店"]],
    )
    _write_csv(
        tmp_path / "sales.csv",
        [
            "order_id",
            "origin_order_no",
            "order_date",
            "store_id",
            "store_name",
            "sku_id",
            "sku_name",
            "category",
            "quantity",
            "unit_price",
            "cost_price",
            "amount",
            "return_quantity",
            "return_amount",
            "unit_basis",
        ],
        [
            # 16587 × 0.8550 = 14181.89 元（若先四舍五入单价到 0.86 会多算 82.93 元！）
            [
                "ZP100",
                "XD20261112001",
                "2026-11-12",
                "S001",
                "示例精算门店",
                "SKU_BAG",
                "示例袋装零食",
                "休食",
                "16587",
                "0.8550",
                "0.50",
                "14181.89",
                "2",
                "1.71",
                "袋",
            ],
            # 同单同 SKU 第二行内嵌退货（验证 order_line_no 精准绑定不报 ImportRejected）
            [
                "ZP100",
                "XD20261112001",
                "2026-11-12",
                "S001",
                "示例精算门店",
                "SKU_BAG",
                "示例袋装零食",
                "休食",
                "10",
                "1.00",
                "0.50",
                "10.00",
                "1",
                "1.00",
                "袋",
            ],
        ],
    )
    _write_csv(
        tmp_path / "inventory.csv",
        ["sku_id", "sku_name", "quantity", "unit_cost", "warehouse"],
        [["SKU_BAG", "示例袋装零食", "100", "0.50", "主仓"]],
    )

    with seed.session() as session:
        res = import_existing_bundle(
            tmp_path, system="zhoupu", tenant_id=tenant, session=session, dry_run=False
        )
    assert res.ok is True
    assert res.db_rows_per_table["sales_order_lines"] == 2
    assert res.db_rows_per_table["return_lines"] == 2

    with seed.session() as session, session.begin():
        create_user_account(
            session,
            tenant_id=tenant,
            username="boss_penny",
            password="StrongPass!2026",
            display_name="演示精算老板",
            role="boss",
        )

    app = create_app()
    with TestClient(app) as client:
        login = client.post(
            "/api/auth/login",
            json={"username": "boss_penny", "password": "StrongPass!2026"},
            headers={"X-SMB-CSRF": "1"},
        )
        assert login.status_code == 200, login.text
        ov = client.get("/api/workbench/overview?date_from=2026-11-01&date_to=2026-11-30")
        assert ov.status_code == 200, ov.text
        kpi = ov.json()["data"]["kpi"]
        # 退前销售 = 14181.89 + 10.00 = 14191.89 元 = 1419189 分（精确到分，0 误差！）
        assert kpi["gross_sales_cents"] == 1419189
        # 销退 = 1.71 + 1.00 = 2.71 元 = 271 分 → 净销售 = 1418918 分
        assert kpi["net_sales_cents"] == 1418918
