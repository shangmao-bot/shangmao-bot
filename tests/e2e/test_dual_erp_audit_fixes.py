"""WO-33 双系统模拟验收四项缺陷专项端到端回归测试。

覆盖：
1. 拉卡拉同批重复出库单头 Fail-Closed 拦截 + 旧空单头无损补录留痕；
2. 中科按签收计价时分离 ordered_base_qty 与计价 base_qty，raw_documents 留存原字段；
3. 部分实发覆盖度门禁 + 退货实物回仓依据门禁（含真实零量凭据仍可显示 0）；
4. 全缺成本报「毛利待核」、部分缺成本披露覆盖范围、成本齐全盈亏相抵显示 0.00 元。
"""

from __future__ import annotations

import base64
import csv
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import text

from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import contains_sensitive_sales_keys
from shangmao.connectors.runner import run_file_import_connector
from shangmao.finance.fee_ledger import upsert_fee_entry
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.instance import init_instance
from shangmao.reconcile.business_facts import (
    evidenced_shipped_base_qty,
    net_shipped_base_qty,
    ordered_base_qty,
    shipped_base_qty,
    signed_base_qty,
)
from shangmao.semantic.registry import run_query

pytestmark = pytest.mark.e2e


def _auth(user: str, password: str) -> dict[str, str]:
    tok = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {tok}"}


def _write_csv(path: Path, headers: list[str], rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(headers)
        w.writerows(rows)


def _write_connector(folder: Path, connector_id: str, amount_unit: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema_version": "1.0",
        "connector_id": connector_id,
        "system_code": connector_id,
        "display_name": connector_id,
        "version": "1.0.0",
        "route": "A",
        "mode": "file_import",
        "read_only": True,
        "capabilities": [
            "connector.file.import",
            "connector.dry_run",
            "connector.contract_report",
        ],
        "entrypoint": {"mapping_file": "mapping.yaml"},
        "outputs": [
            {"table": "customers", "stage": "L1", "grain": "master", "required": True},
            {"table": "products", "stage": "L1", "grain": "master", "required": True},
            {"table": "warehouses", "stage": "L1", "grain": "master", "required": True},
            {"table": "sales_orders", "stage": "L1", "grain": "header", "required": True},
            {
                "table": "sales_order_lines",
                "stage": "L1",
                "grain": "line",
                "required": True,
                "amount_unit": amount_unit,
                "amount_unit_verified": True,
                "amount_unit_evidence": "合成演练核对",
            },
            {"table": "deliveries", "stage": "L1", "grain": "header", "required": True},
            {"table": "delivery_lines", "stage": "L1", "grain": "line", "required": True},
            {"table": "returns", "stage": "L1", "grain": "header", "required": True},
            {
                "table": "return_lines",
                "stage": "L1",
                "grain": "line",
                "required": True,
                "amount_unit": amount_unit,
                "amount_unit_verified": True,
                "amount_unit_evidence": "合成演练核对",
            },
        ],
    }
    mapping = {
        "tables": {
            "customers": {
                "file": "customers.csv",
                "amount_unit": amount_unit,
                "columns": {
                    "external_code": {"source": "客户编码"},
                    "name": {"source": "名称"},
                    "customer_role": {"source": "客户类型"},
                },
            },
            "products": {
                "file": "products.csv",
                "amount_unit": amount_unit,
                "columns": {
                    "sku": {"source": "商品编码"},
                    "name": {"source": "名称"},
                    "base_category": {"source": "品类"},
                },
            },
            "warehouses": {
                "file": "warehouses.csv",
                "amount_unit": amount_unit,
                "columns": {
                    "name": {"source": "名称"},
                    "warehouse_type": {"source": "仓库类型"},
                },
            },
            "sales_orders": {
                "file": "sales_orders.csv",
                "amount_unit": amount_unit,
                "columns": {
                    "doc_no": {"source": "单据号"},
                    "business_date": {"source": "业务日期"},
                    "customer_name": {"source": "客户名称"},
                },
            },
            "sales_order_lines": {
                "file": "sales_order_lines.csv",
                "amount_unit": amount_unit,
                "columns": {
                    "doc_no": {"source": "单据号"},
                    "line_no": {"source": "行号"},
                    "sku": {"source": "商品编码"},
                    "trade_unit": {"source": "交易单位"},
                    "trade_qty": {"source": "交易数量"},
                    "trade_unit_price": {"source": "成交单价", "convert": "amount"},
                    "base_unit": {"source": "基础单位"},
                    "base_qty": {"source": "基础数量"},
                    "ordered_base_qty": {"source": "订货数量"},
                },
            },
            "deliveries": {
                "file": "deliveries.csv",
                "amount_unit": amount_unit,
                "columns": {
                    "doc_no": {"source": "单据号"},
                    "business_date": {"source": "业务日期"},
                    "warehouse_name": {"source": "仓库名称"},
                    "sales_order_doc": {"source": "关联订单号"},
                },
            },
            "delivery_lines": {
                "file": "delivery_lines.csv",
                "amount_unit": amount_unit,
                "columns": {
                    "doc_no": {"source": "单据号"},
                    "line_no": {"source": "行号"},
                    "sku": {"source": "商品编码"},
                    "base_qty": {"source": "基础数量"},
                    "signed_base_qty": {"source": "签收数量"},
                    "order_doc_no": {"source": "关联订单号"},
                    "line_trade_qty": {"source": "原单行数量"},
                },
            },
            "returns": {
                "file": "returns.csv",
                "amount_unit": amount_unit,
                "columns": {
                    "doc_no": {"source": "单据号"},
                    "business_date": {"source": "业务日期"},
                    "customer_name": {"source": "客户名称"},
                },
            },
            "return_lines": {
                "file": "return_lines.csv",
                "amount_unit": amount_unit,
                "columns": {
                    "doc_no": {"source": "单据号"},
                    "line_no": {"source": "行号"},
                    "sku": {"source": "商品编码"},
                    "trade_unit": {"source": "交易单位"},
                    "trade_qty": {"source": "交易数量"},
                    "trade_unit_price": {"source": "成交单价", "convert": "amount"},
                    "base_unit": {"source": "基础单位"},
                    "base_qty": {"source": "基础数量"},
                    "order_doc_no": {"source": "关联订单号"},
                    "line_trade_qty": {"source": "原单行数量"},
                },
            },
        }
    }
    mpath = folder / "manifest.yaml"
    mpath.write_text(yaml.safe_dump(manifest, allow_unicode=True, sort_keys=False))
    (folder / "mapping.yaml").write_text(
        yaml.safe_dump(mapping, allow_unicode=True, sort_keys=False)
    )
    return mpath


def test_lakala_duplicate_header_blocked_and_partial_fulfillment_and_missing_cost(
    seed, as_role, monkeypatch, tmp_path: Path
) -> None:
    t = seed.tenant_id
    cfg = tmp_path / "inst_lk"
    init_instance(cfg)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "lk-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "lk-secret-synthetic-32bytes-test-key")

    mpath = _write_connector(cfg / "connectors" / "lakala", "lakala", "cents")

    b1_dir = tmp_path / "lk_b1_dup"
    _write_csv(
        b1_dir / "customers.csv",
        ["客户编码", "名称", "客户类型"],
        [["00081", "合成小泉店", "terminal"], ["00082", "合成新叶店", "terminal"]],
    )
    _write_csv(
        b1_dir / "products.csv",
        ["商品编码", "名称", "品类"],
        [["0008", "合成清茶", "饮料"], ["0062", "合成米饼", "休闲食品"]],
    )
    _write_csv(b1_dir / "warehouses.csv", ["名称", "仓库类型"], [["合成虚拟仓", "virtual"]])
    _write_csv(
        b1_dir / "sales_orders.csv",
        ["单据号", "业务日期", "客户名称"],
        [["L-101", "2026-10-05", "合成小泉店"], ["L-102", "2026-10-05", "合成新叶店"]],
    )
    _write_csv(
        b1_dir / "sales_order_lines.csv",
        [
            "单据号", "行号", "商品编码", "交易单位", "交易数量",
            "成交单价", "基础单位", "基础数量", "订货数量",
        ],
        [
            ["L-101", "L101-1", "0008", "件", "10", "350", "件", "10", "10"],
            ["L-101", "L101-2", "0062", "件", "4", "725", "件", "4", "4"],
            ["L-102", "L102-1", "0008", "件", "6", "350", "件", "6", "6"],
        ],
    )
    # 故意复制 CK-101 单头，复现缺陷 1
    _write_csv(
        b1_dir / "deliveries.csv",
        ["单据号", "业务日期", "仓库名称", "关联订单号"],
        [
            ["CK-101", "2026-10-05", "合成虚拟仓", "L-101"],
            ["CK-101", "2026-10-05", "合成虚拟仓", "L-101"],
        ],
    )
    _write_csv(
        b1_dir / "delivery_lines.csv",
        ["单据号", "行号", "商品编码", "基础数量", "签收数量", "关联订单号", "原单行数量"],
        [
            ["CK-101", "L101-1", "0008", "8", "", "L-101", "10"],
            ["CK-101", "L101-2", "0062", "4", "", "L-101", "4"],
        ],
    )
    _write_csv(
        b1_dir / "returns.csv",
        ["单据号", "业务日期", "客户名称"],
        [["R-L-101", "2026-10-05", "合成小泉店"]],
    )
    _write_csv(
        b1_dir / "return_lines.csv",
        [
            "单据号", "行号", "商品编码", "交易单位", "交易数量",
            "成交单价", "基础单位", "基础数量", "关联订单号", "原单行数量",
        ],
        [["R-L-101", "1", "0008", "件", "2", "350", "件", "2", "L-101", "10"]],
    )

    # 1. 重复单头必须在 dry-run 与正式运行中同时被拦截
    dry_dup = run_file_import_connector(mpath, source_dir=b1_dir, tenant_id=t, dry_run=True)
    assert dry_dup.report.contract_status == "blocked"
    assert any("CK-101" in e for e in dry_dup.report.blocking_errors)

    with seed.session() as s, s.begin():
        real_dup = run_file_import_connector(
            mpath, source_dir=b1_dir, tenant_id=t, dry_run=False, session=s
        )
        assert real_dup.report.contract_status == "blocked"
        assert real_dup.import_summary is None

    # 2. 去重单头后按批导入：首批 + 第二批 + 原样重导
    _write_csv(
        b1_dir / "deliveries.csv",
        ["单据号", "业务日期", "仓库名称", "关联订单号"],
        [["CK-101", "2026-10-05", "合成虚拟仓", "L-101"]],
    )
    b2_dir = tmp_path / "lk_b2"
    _write_csv(
        b2_dir / "customers.csv",
        ["客户编码", "名称", "客户类型"],
        [["00082", "合成新叶店", "terminal"]],
    )
    _write_csv(
        b2_dir / "products.csv",
        ["商品编码", "名称", "品类"],
        [["0062", "合成米饼", "休闲食品"]],
    )
    _write_csv(b2_dir / "warehouses.csv", ["名称", "仓库类型"], [["合成虚拟仓", "virtual"]])
    _write_csv(
        b2_dir / "sales_orders.csv",
        ["单据号", "业务日期", "客户名称"],
        [["L-201", "2026-10-12", "合成新叶店"]],
    )
    _write_csv(
        b2_dir / "sales_order_lines.csv",
        [
            "单据号", "行号", "商品编码", "交易单位", "交易数量",
            "成交单价", "基础单位", "基础数量", "订货数量",
        ],
        [["L-201", "L201-1", "0062", "件", "5", "725", "件", "5", "5"]],
    )
    _write_csv(
        b2_dir / "deliveries.csv",
        ["单据号", "业务日期", "仓库名称", "关联订单号"],
        [["CK-201", "2026-10-12", "合成虚拟仓", "L-201"]],
    )
    _write_csv(
        b2_dir / "delivery_lines.csv",
        ["单据号", "行号", "商品编码", "基础数量", "签收数量", "关联订单号", "原单行数量"],
        [["CK-201", "L201-1", "0062", "4", "", "L-201", "5"]],
    )
    _write_csv(
        b2_dir / "returns.csv",
        ["单据号", "业务日期", "客户名称"],
        [["R-L-201", "2026-10-12", "合成新叶店"]],
    )
    _write_csv(
        b2_dir / "return_lines.csv",
        [
            "单据号", "行号", "商品编码", "交易单位", "交易数量",
            "成交单价", "基础单位", "基础数量", "关联订单号", "原单行数量",
        ],
        [["R-L-201", "1", "0062", "件", "1", "725", "件", "1", "L-201", "5"]],
    )

    with seed.session() as s, s.begin():
        r1 = run_file_import_connector(mpath, source_dir=b1_dir, tenant_id=t, session=s)
        assert r1.report.contract_status == "passed"
        r2 = run_file_import_connector(mpath, source_dir=b2_dir, tenant_id=t, session=s)
        assert r2.report.contract_status == "passed"
        r_dup = run_file_import_connector(mpath, source_dir=b1_dir, tenant_id=t, session=s)
        assert r_dup.import_summary is not None
        assert r_dup.import_summary.skipped_as_duplicate

    client = TestClient(create_app(config_dir=cfg, local_identity=(t, "boss-lk", "boss")))
    hdr = _auth("boss-lk", "lk-pass")
    ov = client.get(
        "/api/workbench/overview?period_start=2026-10-01&period_end=2026-11-01", headers=hdr
    ).json()
    assert ov["data"]["kpi"]["gross_sales_cents"] == 12125
    assert ov["data"]["kpi"]["returns_cents"] == 1425
    assert ov["data"]["kpi"]["net_sales_cents"] == 10700
    assert ov["data"]["kpi"]["gross_profit_one_cents"] is None
    assert ov["data"]["kpi"]["cost_coverage_status"] == "none"
    assert ov["data"]["kpi"]["missing_cost_rows"] == 6
    assert "毛利待核" in ov["data"]["verdict"]
    assert "0.00" not in ov["data"]["verdict"]

    fin = client.get(
        "/api/workbench/finance?period_start=2026-10-01&period_end=2026-11-01", headers=hdr
    ).json()
    assert fin["data"]["kpi"]["gross_profit_one_cents"] is None
    assert fin["data"]["waterfall"][-1]["pending"] is True

    ful = client.get(
        "/api/workbench/fulfillment?period_start=2026-10-01&period_end=2026-11-01", headers=hdr
    ).json()
    fk = ful["data"]["kpi"]
    assert fk["ordered_base_qty"] == 25.0
    assert fk["evidenced_shipped_base_qty"] == 16.0
    assert fk["shipped_base_qty"] is None
    assert fk["fulfill_rate_pct"] is None
    assert fk["signed_base_qty"] is None
    assert fk["net_shipped_base_qty"] is None
    assert fk["after_sales_return_base_qty"] == 3.0
    assert [u["doc_no"] for u in ful["data"]["uncovered_orders"]] == ["L-102"]

    with as_role(t, "boss-lk", "boss") as rs:
        assert ordered_base_qty(rs, "") == 25
        assert evidenced_shipped_base_qty(rs, "") == 16
        assert shipped_base_qty(rs, "") is None
        assert net_shipped_base_qty(rs, "") is None


def test_zhongke_ordered_vs_signed_and_raw_fields_and_cost_cases(
    seed, as_role, monkeypatch, tmp_path: Path
) -> None:
    t = seed.tenant_id
    cfg = tmp_path / "inst_zk"
    init_instance(cfg)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "zk-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "zk-secret-synthetic-32bytes-test-key")

    mpath = _write_connector(cfg / "connectors" / "zksr", "zksr", "yuan")

    b1_dir = tmp_path / "zk_b1"
    _write_csv(
        b1_dir / "customers.csv",
        ["客户编码", "名称", "客户类型"],
        [["M1", "合成门店1", "terminal"], ["M2", "合成门店2", "terminal"]],
    )
    _write_csv(
        b1_dir / "products.csv",
        ["商品编码", "名称", "品类"],
        [
            ["DEMO-Z-A", "演练乌龙茶", "饮料"],
            ["DEMO-Z-B", "演练苏打水", "饮料"],
            ["DEMO-Z-C", "演练山楂汁", "饮料"],
        ],
    )
    _write_csv(b1_dir / "warehouses.csv", ["名称", "仓库类型"], [["合成虚拟履约仓", "virtual"]])
    _write_csv(
        b1_dir / "sales_orders.csv",
        ["单据号", "业务日期", "客户名称"],
        [["ZK-101", "2026-10-05", "合成门店1"], ["ZK-102", "2026-10-05", "合成门店2"]],
    )
    _write_csv(
        b1_dir / "sales_order_lines.csv",
        [
            "单据号", "行号", "商品编码", "交易单位", "交易数量",
            "成交单价", "基础单位", "基础数量", "订货数量",
            "demandNum", "totalNum", "signQty",
        ],
        [
            ["ZK-101", "1", "DEMO-Z-A", "瓶", "7", "7.50", "瓶", "7", "10", "10", "8", "7"],
            ["ZK-101", "2", "DEMO-Z-B", "瓶", "3", "12.00", "瓶", "3", "3", "3", "3", "3"],
            ["ZK-102", "1", "DEMO-Z-C", "瓶", "5", "6.25", "瓶", "5", "5", "5", "5", "5"],
        ],
    )
    _write_csv(
        b1_dir / "deliveries.csv",
        ["单据号", "业务日期", "仓库名称", "关联订单号"],
        [
            ["PF-ZK-101", "2026-10-05", "合成虚拟履约仓", "ZK-101"],
            ["PF-ZK-102", "2026-10-05", "合成虚拟履约仓", "ZK-102"],
        ],
    )
    _write_csv(
        b1_dir / "delivery_lines.csv",
        ["单据号", "行号", "商品编码", "基础数量", "签收数量", "关联订单号", "原单行数量"],
        [
            ["PF-ZK-101", "1", "DEMO-Z-A", "8", "7", "ZK-101", "7"],
            ["PF-ZK-101", "2", "DEMO-Z-B", "3", "3", "ZK-101", "3"],
            ["PF-ZK-102", "1", "DEMO-Z-C", "5", "5", "ZK-102", "5"],
        ],
    )
    _write_csv(
        b1_dir / "returns.csv",
        ["单据号", "业务日期", "客户名称"],
        [["ZKA-101", "2026-10-05", "合成门店1"]],
    )
    _write_csv(
        b1_dir / "return_lines.csv",
        [
            "单据号", "行号", "商品编码", "交易单位", "交易数量",
            "成交单价", "基础单位", "基础数量", "关联订单号", "原单行数量",
        ],
        [["ZKA-101", "1", "DEMO-Z-B", "瓶", "1", "12.00", "瓶", "1", "ZK-101", "3"]],
    )

    b2_dir = tmp_path / "zk_b2"
    _write_csv(
        b2_dir / "customers.csv",
        ["客户编码", "名称", "客户类型"],
        [["M1", "合成门店1", "terminal"]],
    )
    _write_csv(
        b2_dir / "products.csv",
        ["商品编码", "名称", "品类"],
        [["DEMO-Z-A", "演练乌龙茶", "饮料"], ["DEMO-Z-B", "演练苏打水", "饮料"]],
    )
    _write_csv(b2_dir / "warehouses.csv", ["名称", "仓库类型"], [["合成虚拟履约仓", "virtual"]])
    _write_csv(
        b2_dir / "sales_orders.csv",
        ["单据号", "业务日期", "客户名称"],
        [["ZK-201", "2026-10-12", "合成门店1"]],
    )
    _write_csv(
        b2_dir / "sales_order_lines.csv",
        [
            "单据号", "行号", "商品编码", "交易单位", "交易数量",
            "成交单价", "基础单位", "基础数量", "订货数量",
            "demandNum", "totalNum", "signQty",
        ],
        [
            ["ZK-201", "1", "DEMO-Z-A", "瓶", "10", "7.50", "瓶", "10", "12", "12", "11", "10"],
            ["ZK-201", "2", "DEMO-Z-B", "瓶", "4", "12.00", "瓶", "4", "4", "4", "4", "4"],
        ],
    )
    _write_csv(
        b2_dir / "deliveries.csv",
        ["单据号", "业务日期", "仓库名称", "关联订单号"],
        [["PF-ZK-201", "2026-10-12", "合成虚拟履约仓", "ZK-201"]],
    )
    _write_csv(
        b2_dir / "delivery_lines.csv",
        ["单据号", "行号", "商品编码", "基础数量", "签收数量", "关联订单号", "原单行数量"],
        [
            ["PF-ZK-201", "1", "DEMO-Z-A", "11", "10", "ZK-201", "10"],
            ["PF-ZK-201", "2", "DEMO-Z-B", "4", "4", "ZK-201", "4"],
        ],
    )
    _write_csv(
        b2_dir / "returns.csv",
        ["单据号", "业务日期", "客户名称"],
        [["ZKA-201", "2026-10-12", "合成门店1"]],
    )
    _write_csv(
        b2_dir / "return_lines.csv",
        [
            "单据号", "行号", "商品编码", "交易单位", "交易数量",
            "成交单价", "基础单位", "基础数量", "关联订单号", "原单行数量",
        ],
        [["ZKA-201", "1", "DEMO-Z-A", "瓶", "2", "7.50", "瓶", "2", "ZK-101", "7"]],
    )

    with seed.session() as s, s.begin():
        r_zk1 = run_file_import_connector(mpath, source_dir=b1_dir, tenant_id=t, session=s)
        assert r_zk1.report.contract_status == "passed"
        r_zk2 = run_file_import_connector(mpath, source_dir=b2_dir, tenant_id=t, session=s)
        assert r_zk2.report.contract_status == "passed"
        # 验证 ZKA-201 跨批关联 ZK-101 及 raw_documents 留存原字段
        linked_order = s.scalar(
            text(
                "SELECT o.doc_no FROM std_return_lines rl"
                " JOIN std_returns r ON r.return_id = rl.return_id"
                " JOIN std_sales_orders o ON o.order_id = rl.source_order_id"
                " WHERE r.tenant_id = :t AND r.doc_no = 'ZKA-201'"
            ),
            {"t": t},
        )
        assert linked_order == "ZK-101"
        raw_hits = s.scalar(
            text(
                "SELECT COUNT(*) FROM raw_documents"
                " WHERE tenant_id = :t AND doc_type = 'sales_order_lines'"
                "   AND payload ? 'demandNum' AND payload ? 'totalNum' AND payload ? 'signQty'"
            ),
            {"t": t},
        )
        assert raw_hits == 5

    client = TestClient(create_app(config_dir=cfg, local_identity=(t, "boss-zk", "boss")))
    hdr = _auth("boss-zk", "zk-pass")

    ful = client.get(
        "/api/workbench/fulfillment?period_start=2026-10-01&period_end=2026-11-01", headers=hdr
    ).json()
    fk = ful["data"]["kpi"]
    assert fk["ordered_base_qty"] == 34.0
    assert fk["shipped_base_qty"] == 31.0
    assert fk["signed_base_qty"] == 29.0
    assert fk["shortage_base_qty"] == 2.0
    assert fk["fulfill_rate_pct"] == 91.18
    assert fk["net_shipped_base_qty"] is None  # 缺回仓凭据

    ov = client.get(
        "/api/workbench/overview?period_start=2026-10-01&period_end=2026-11-01", headers=hdr
    ).json()
    assert ov["data"]["kpi"]["gross_sales_cents"] == 24275
    assert ov["data"]["kpi"]["returns_cents"] == 2700
    assert ov["data"]["kpi"]["net_sales_cents"] == 21575
    assert ov["data"]["kpi"]["gross_profit_one_cents"] is None
    assert "毛利待核" in ov["data"]["verdict"]

    with as_role(t, "boss-zk", "boss") as rs:
        assert ordered_base_qty(rs, "") == 34
        assert shipped_base_qty(rs, "") == 31
        assert signed_base_qty(rs, "") == 29
        assert net_shipped_base_qty(rs, "") is None
        q_res = run_query(rs, "order_line_fulfillment", {"doc_no": "ZK-101"})
        assert q_res[0]["ordered_base_qty"] == 10
        assert q_res[0]["delivered_base_qty"] == 8
        assert q_res[0]["signed_base_qty"] == 7
        assert q_res[0]["shortage_base_qty"] == 1
        assert q_res[0]["net_base_qty"] is None

    # 经典工作台与驾驶舱口径一致
    classic_html = client.get("/?page=inventory&selector=DEMO-Z-A", headers=hdr).text
    assert all(tok in classic_html for tok in ("22", "19", "17", "待核"))

    # 销售角色权限隔离验证
    sales_client = TestClient(create_app(config_dir=cfg, local_identity=(t, "rep-zk", "sales")))
    sh = _auth("rep-zk", "zk-pass")
    s_ov = sales_client.get(
        "/api/workbench/overview?period_start=2026-10-01&period_end=2026-11-01", headers=sh
    )
    assert s_ov.status_code == 200
    assert contains_sensitive_sales_keys(s_ov.json()) == []


def test_real_zero_evidence_and_partial_vs_breakeven_cost_cases(
    seed, as_role, monkeypatch, tmp_path: Path
) -> None:
    """验证真实零量凭据（实发0/签收0/回仓0）、部分成本覆盖披露、以及成本齐全盈亏相抵显示0.00元。"""
    t = seed.tenant_id
    cfg = tmp_path / "inst_cases"
    init_instance(cfg)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "c-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "c-sec-synthetic-32bytes-test-key-012")

    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"cases-{t}",
                data_cutoff_at="2026-10-31T23:59:59+08:00",
                exporter_name="test-cases",
                tables={
                    "customers": [
                        {"external_code": "C1", "name": "门甲", "customer_role": "terminal"}
                    ],
                    "products": [
                        {
                            "sku": "SKU-Z",
                            "name": "零量品",
                            "base_category": "饮品",
                            "unit_cost": "10.00",
                        },
                        {"sku": "SKU-M", "name": "缺本品", "base_category": "饮品"},
                    ],
                    "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
                    "sales_orders": [
                        {
                            "doc_no": "S-PART",
                            "business_date": "2026-10-05",
                            "customer_name": "门甲",
                        },
                        {
                            "doc_no": "S-ZERO",
                            "business_date": "2026-10-12",
                            "customer_name": "门甲",
                        },
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "S-PART", "line_no": "1", "sku": "SKU-Z",
                            "trade_unit": "瓶", "trade_qty": "2", "trade_unit_price": "10.00",
                            "base_unit": "瓶", "base_qty": "2", "unit_cost": "10.00",
                        },
                        {
                            "doc_no": "S-PART", "line_no": "2", "sku": "SKU-M",
                            "trade_unit": "瓶", "trade_qty": "1", "trade_unit_price": "15.00",
                            "base_unit": "瓶", "base_qty": "1",
                        },
                        {
                            "doc_no": "S-ZERO", "line_no": "1", "sku": "SKU-Z",
                            "trade_unit": "瓶", "trade_qty": "3", "trade_unit_price": "10.00",
                            "base_unit": "瓶", "base_qty": "3", "unit_cost": "10.00",
                        },
                    ],
                    "deliveries": [
                        {
                            "doc_no": "D-ZERO",
                            "business_date": "2026-10-12",
                            "warehouse_name": "主仓",
                            "sales_order_doc": "S-ZERO",
                        },
                    ],
                    "delivery_lines": [
                        {
                            "doc_no": "D-ZERO",
                            "line_no": "1",
                            "sku": "SKU-Z",
                            "base_qty": "0",
                            "signed_base_qty": "0",
                        },
                    ],
                    "returns": [
                        {
                            "doc_no": "R-ZERO",
                            "business_date": "2026-10-12",
                            "customer_name": "门甲",
                        }
                    ],
                    "return_lines": [
                        {
                            "doc_no": "R-ZERO", "line_no": "1", "sku": "SKU-Z",
                            "trade_unit": "瓶", "trade_qty": "0", "trade_unit_price": "10.00",
                            "base_unit": "瓶", "base_qty": "0", "received_base_qty": "0",
                        }
                    ],
                },
            ),
        )
        upsert_fee_entry(
            s,
            t,
            "2026-10",
            "厂",
            "月返",
            confirmed_comp_cents=0,
            advanced_cents=0,
            cost_offset_cents=0,
        )

    client = TestClient(create_app(config_dir=cfg, local_identity=(t, "boss-c", "boss")))
    hdr = _auth("boss-c", "c-pass")

    # 1. 部分成本可核（1/2 行有成本，盈亏相抵 0.00 元，仍披露覆盖 1/2 行、缺成本 1 行）
    ov_part = client.get(
        "/api/workbench/overview?period_start=2026-10-05&period_end=2026-10-06", headers=hdr
    ).json()
    assert ov_part["data"]["kpi"]["cost_coverage_status"] == "partial"
    assert ov_part["data"]["kpi"]["covered_cost_rows"] == 1
    assert ov_part["data"]["kpi"]["total_cost_rows"] == 2
    assert ov_part["data"]["kpi"]["missing_cost_rows"] == 1
    assert ov_part["data"]["kpi"]["gross_profit_one_cents"] == 0
    assert "覆盖 1/2 行" in ov_part["data"]["verdict"]

    # 2. 成本齐全且实际盈亏相抵（收 30，成 30）-> 仍显示 0.00 元 (complete)
    ov_even = client.get(
        "/api/workbench/overview?period_start=2026-10-12&period_end=2026-10-13", headers=hdr
    ).json()
    assert ov_even["data"]["kpi"]["cost_coverage_status"] == "complete"
    assert ov_even["data"]["kpi"]["missing_cost_rows"] == 0
    assert ov_even["data"]["kpi"]["gross_profit_one_cents"] == 0
    assert "已核毛利一 0.00 元" in ov_even["data"]["verdict"]

    # 3. 真实零量出库/签收/回仓凭据 -> 0 而非待核
    ful_zero = client.get(
        "/api/workbench/fulfillment?period_start=2026-10-12&period_end=2026-10-13", headers=hdr
    ).json()
    assert ful_zero["data"]["kpi"]["shipped_base_qty"] == 0.0
    assert ful_zero["data"]["kpi"]["signed_base_qty"] == 0.0
    assert ful_zero["data"]["kpi"]["net_shipped_base_qty"] == 0.0
    assert ful_zero["data"]["kpi"]["fulfill_rate_pct"] == 0.0
