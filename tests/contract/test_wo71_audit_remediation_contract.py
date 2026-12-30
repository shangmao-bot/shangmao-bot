"""WO-71 双窗口验收与 Opus 5.6 对抗审计全量修复回归测试（第一波 + 第二波）。"""

from __future__ import annotations

import base64
import csv
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from shangmao.api.app import create_app
from shangmao.api.cockpit_queries_core import CockpitFilters
from shangmao.api.cockpit_queries_l23 import query_procurement
from shangmao.api.cockpit_queries_overview import query_overview
from shangmao.api.distill_routes import build_distill_insights
from shangmao.auth.viewer import ViewerContext
from shangmao.connectors.adapters._common import add_customer, customer_rows
from shangmao.connectors.adapters.dealer_bundle import build_standard_package_from_dealer_bundle
from shangmao.connectors.adapters.lakala import load_lakala_package
from shangmao.connectors.manifest import ConnectorManifest
from shangmao.db.session import rls_session
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import ImportRejected, import_package
from shangmao.instance import init_instance

pytestmark = pytest.mark.contract


def _write_csv(path: Path, headers: list[str], rows: list[list[object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fp:
        w = csv.writer(fp)
        w.writerow(headers)
        w.writerows(rows)


def _lakala_manifest() -> ConnectorManifest:
    return ConnectorManifest.model_validate(
        {
            "schema_version": "1.0",
            "connector_id": "lakala-yunzhanggui",
            "system_code": "lakala-yunzhanggui",
            "display_name": "拉卡拉云掌柜",
            "version": "1.1.0",
            "route": "A",
            "mode": "file_import",
            "read_only": True,
            "capabilities": ["connector.file.import"],
            "entrypoint": {"adapter": "lakala"},
            "outputs": [
                {"table": "customers", "stage": "L1", "grain": "master"},
                {"table": "products", "stage": "L1", "grain": "master"},
                {"table": "sales_orders", "stage": "L1", "grain": "header"},
                {
                    "table": "sales_order_lines",
                    "stage": "L1",
                    "grain": "line",
                    "amount_unit": "yuan",
                },
            ],
        }
    )


def test_zk_b01_structured_line_no_hmac_preserves_uniqueness_and_blocks_real_dups(
    seed, tmp_path: Path
) -> None:
    """ZK-B-01：18 位类证件号显式 line_no 经租户加盐 HMAC 不碰撞且不落明文；真重号仍阻断。"""
    t = seed.tenant_id
    id_like_1 = "110101202601150011"
    id_like_2 = "11010120260115002X"
    bundle = tmp_path / "b01_ok"
    _write_csv(
        bundle / "stores.csv",
        ["store_id", "store_name", "area", "store_type", "salesperson"],
        [["S1", "合成甲店", "城东", "便利店", "业务甲"]],
    )
    _write_csv(
        bundle / "sales.csv",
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
            "order_status",
            "unit_basis",
            "line_no",
        ],
        [
            [
                "SO-1",
                "SO-1",
                "2026-11-10",
                "S1",
                "合成甲店",
                "SKU1",
                "绿茶",
                "饮料",
                "2",
                "10",
                "6",
                "20",
                "0",
                "0",
                "confirmed",
                "箱",
                id_like_1,
            ],
            [
                "SO-1",
                "SO-1",
                "2026-11-10",
                "S1",
                "合成甲店",
                "SKU2",
                "红茶",
                "饮料",
                "3",
                "10",
                "6",
                "30",
                "0",
                "0",
                "confirmed",
                "箱",
                id_like_2,
            ],
        ],
    )
    conv = build_standard_package_from_dealer_bundle(bundle, tenant_id=t, source_system="haobangni")
    assert conv.package is not None
    with seed.session() as s:
        summary = import_package(s, conv.package)
        s.commit()
        assert summary.db_rows_per_table["sales_order_lines"] == 2
        # 明文类证件号绝不入库
        leaked = s.scalar(
            text(
                "SELECT COUNT(*) FROM std_sales_order_lines"
                " WHERE tenant_id=:t AND source_line_no IN (:a, :b)"
            ),
            {"t": t, "a": id_like_1, "b": id_like_2},
        )
        assert leaked == 0

    # 真重号（两条完全相同的 18 位 line_no）仍须 Fail-Closed 拒收
    dup_bundle = tmp_path / "b01_dup"
    _write_csv(
        dup_bundle / "stores.csv",
        ["store_id", "store_name", "area", "store_type", "salesperson"],
        [["S1", "合成甲店", "城东", "便利店", "业务甲"]],
    )
    _write_csv(
        dup_bundle / "sales.csv",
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
            "order_status",
            "unit_basis",
            "line_no",
        ],
        [
            [
                "SO-DUP",
                "SO-DUP",
                "2026-11-10",
                "S1",
                "合成甲店",
                "SKU1",
                "绿茶",
                "饮料",
                "2",
                "10",
                "6",
                "20",
                "0",
                "0",
                "confirmed",
                "箱",
                id_like_1,
            ],
            [
                "SO-DUP",
                "SO-DUP",
                "2026-11-10",
                "S1",
                "合成甲店",
                "SKU2",
                "红茶",
                "饮料",
                "3",
                "10",
                "6",
                "30",
                "0",
                "0",
                "confirmed",
                "箱",
                id_like_1,
            ],
        ],
    )
    dup_conv = build_standard_package_from_dealer_bundle(
        dup_bundle, tenant_id=t, source_system="haobangni"
    )
    with seed.session() as s, pytest.raises(ImportRejected):
        import_package(s, dup_conv.package)


def test_zk_edge_distill_half_open_boundary_additive(seed) -> None:
    """ZK-EDGE：build_distill_insights 严格遵守左闭右开 [start, end)，相邻窗口相加差 0 分。"""
    t = seed.tenant_id
    pkg = StandardPackage(
        tenant_id=t,
        data_cutoff_at="2026-02-06T00:00:00+08:00",
        source_system="neutral_erp",
        exporter_name="wo71-test",
        batch_hash=f"wo71-edge-{t}",
        tables={
            "customers": [
                {"external_code": "S1", "name": "边店1", "customer_role": "terminal"},
                {"external_code": "S2", "name": "边店2", "customer_role": "terminal"},
            ],
            "products": [
                {"sku": "P1", "name": "边界茶", "base_category": "饮品", "unit_cost": "5.00"},
            ],
            "sales_orders": [
                {
                    "doc_no": "D04",
                    "business_date": "2026-02-04",
                    "customer_name": "边店1",
                    "customer_code": "S1",
                    "route_name": "东线",
                },
                {
                    "doc_no": "D05",
                    "business_date": "2026-02-05",
                    "customer_name": "边店2",
                    "customer_code": "S2",
                    "route_name": "东线",
                },
            ],
            "sales_order_lines": [
                {
                    "doc_no": "D04",
                    "line_no": "1",
                    "sku": "P1",
                    "trade_unit": "箱",
                    "trade_qty": "10",
                    "trade_unit_price": "10.00",
                    "base_unit": "箱",
                    "base_qty": "10",
                    "unit_cost": "5.00",
                },
                {
                    "doc_no": "D05",
                    "line_no": "1",
                    "sku": "P1",
                    "trade_unit": "箱",
                    "trade_qty": "25",
                    "trade_unit_price": "10.00",
                    "base_unit": "箱",
                    "base_qty": "25",
                    "unit_cost": "5.00",
                },
            ],
        },
    )
    with seed.session() as s:
        import_package(s, pkg)
        s.commit()

    viewer = ViewerContext(tenant_id=t, user_id="boss", role="boss", is_demo=False)
    with rls_session(t, user_id="boss", role="boss") as s:
        p1 = build_distill_insights(
            s,
            viewer,
            period_start=date(2026, 2, 4),
            period_end=date(2026, 2, 5),
            as_of_date=date(2026, 2, 4),
        )
        p2 = build_distill_insights(
            s,
            viewer,
            period_start=date(2026, 2, 5),
            period_end=date(2026, 2, 6),
            as_of_date=date(2026, 2, 5),
        )
        p_all = build_distill_insights(
            s,
            viewer,
            period_start=date(2026, 2, 4),
            period_end=date(2026, 2, 6),
            as_of_date=date(2026, 2, 5),
        )
    s1 = sum(pt["net_sales_cents"] for pt in p1["quadrant"]["points"])
    s2 = sum(pt["net_sales_cents"] for pt in p2["quadrant"]["points"])
    s_all = sum(pt["net_sales_cents"] for pt in p_all["quadrant"]["points"])
    assert s1 == 10000
    assert s2 == 25000
    assert s1 + s2 == s_all == 35000


def test_wave2_identity_row_order_invariance_and_codeless_no_silent_misbind(seed) -> None:
    """Opus 反例 1 & 2：同码多名与行序无关，且保留全部历史别名防止无编码退货静默错绑。"""
    # 1) 行序无关：顺发 / 顺发二店 无论谁先出现，结果主名与别名完全一致
    c_fwd: dict[str, dict[str, object]] = {}
    add_customer(c_fwd, "顺发", "001")
    add_customer(c_fwd, "顺发二店", "001")
    c_rev: dict[str, dict[str, object]] = {}
    add_customer(c_rev, "顺发二店", "001")
    add_customer(c_rev, "顺发", "001")
    assert customer_rows(c_fwd) == customer_rows(c_rev)
    row_001 = customer_rows(c_fwd)[0]
    assert {row_001["name"], *(row_001.get("aliases") or [])} == {"顺发", "顺发二店"}

    # 2) 反例 2：001 曾名顺发后改名顺发二店（stores.csv 主名优先），002 新开也叫顺发；
    # 无编码退货单「顺发」必须因历史别名冲突进入挂起隔离，绝不可静默绑给 002！
    t = seed.tenant_id
    c_map: dict[str, dict[str, object]] = {}
    add_customer(c_map, "顺发二店", "001", prefer_name=True)
    add_customer(c_map, "顺发", "001", prefer_name=False)
    add_customer(c_map, "顺发", "002", prefer_name=True)
    pkg = StandardPackage(
        tenant_id=t,
        data_cutoff_at="2026-11-04T00:00:00+08:00",
        source_system="lakala-yunzhanggui",
        exporter_name="wo71-id",
        batch_hash=f"wo71-id-{t}",
        tables={
            "customers": customer_rows(c_map),
            "products": [{"sku": "P1", "name": "水", "base_category": "饮品"}],
            "sales_orders": [
                {
                    "doc_no": "SO-001",
                    "business_date": "2026-11-01",
                    "customer_name": "顺发二店",
                    "customer_code": "001",
                },
                {
                    "doc_no": "SO-002",
                    "business_date": "2026-11-02",
                    "customer_name": "顺发",
                    "customer_code": "002",
                },
            ],
            "sales_order_lines": [
                {
                    "doc_no": "SO-001",
                    "line_no": "1",
                    "sku": "P1",
                    "trade_unit": "箱",
                    "trade_qty": "1",
                    "trade_unit_price": "10.00",
                    "base_unit": "箱",
                    "base_qty": "1",
                },
                {
                    "doc_no": "SO-002",
                    "line_no": "1",
                    "sku": "P1",
                    "trade_unit": "箱",
                    "trade_qty": "1",
                    "trade_unit_price": "10.00",
                    "base_unit": "箱",
                    "base_qty": "1",
                },
            ],
            "returns": [
                # 无编码退货单「顺发」：可能属于 001（曾用名）或 002，严禁静默绑给 002
                {
                    "doc_no": "RET-AMBIG",
                    "business_date": "2026-11-03",
                    "customer_name": "顺发",
                }
            ],
        },
    )
    with seed.session() as s:
        summary = import_package(s, pkg, quarantine_unresolved=True)
        s.commit()
        assert summary.pending_quarantined_rows == 1
        bound_ret = s.scalar(
            text("SELECT COUNT(*) FROM std_returns WHERE tenant_id=:t AND doc_no='RET-AMBIG'"),
            {"t": t},
        )
        assert bound_ret == 0


def test_wave2_lakala_4dec_qty_placeholder_cost_date_and_partial_lots(
    seed, tmp_path: Path
) -> None:
    """闭环 ZK-C/D-01、ZK-C/D-CENT(五态隔离占位成本)、ZK-D-DATE、ZK-D/C-INV 与 ZK-E-STOCK。"""
    t = seed.tenant_id
    src = tmp_path / "lakala_w2"
    _write_csv(
        src / "stores.csv",
        ["store_id", "store_name", "salesperson", "status"],
        [["S1", "测试门店A", "业务员1", "1"]],
    )
    _write_csv(
        src / "sales.csv",
        [
            "order_id",
            "order_line_id",
            "order_date",
            "store_id",
            "store_name",
            "sku_code",
            "sku_name",
            "category",
            "sale_unit",
            "unit_conversion",
            "quantity",
            "amount",
            "line_refund_amount",
            "line_refund_quantity",
            "cost_amount",
            "order_status_code",
        ],
        [
            # 1) 4 位小数退货数量 0.0417（原 3 位小数直接拒包）
            [
                "ORD-4DEC",
                "1",
                "2026-10-10",
                "S1",
                "测试门店A",
                "SKU-OK",
                "正常饮料",
                "饮品",
                "箱",
                "1",
                "10",
                "95.83",
                "4.17",
                "0.0417",
                "60.00",
                "5",
            ],
            # 2) ERP 占位异常成本：35 元实付行，行成本 0.0001 元 -> 隔离不进已核毛利
            [
                "ORD-PLACEHOLDER",
                "1",
                "2026-10-10",
                "S1",
                "测试门店A",
                "SKU-DUMMY",
                "占位成本品",
                "饮品",
                "箱",
                "1",
                "1",
                "35.00",
                "0",
                "0",
                "0.0001",
                "5",
            ],
            # 3) 真实微额小单：0.50 元实付行，行成本 0.004 元 -> known_sub_cent 计入已核毛利
            [
                "ORD-TINY",
                "1",
                "2026-10-10",
                "S1",
                "测试门店A",
                "SKU-TINY",
                "微额散件",
                "饮品",
                "袋",
                "1",
                "1",
                "0.50",
                "0",
                "0",
                "0.004",
                "5",
            ],
        ],
    )
    # 4) 无 stocktake_at 的 inventory.csv：带 fallback='2026-12-28' 时绝不借 2026-10-10；
    #    同仓品混有 1000 元已核价批次 + 缺价批次 -> partial_lots_sum 保留 1000 元且披露缺价
    _write_csv(
        src / "inventory.csv",
        [
            "sku_id",
            "source_record_id",
            "sku_name",
            "category",
            "brand",
            "quantity",
            "unit_cost",
            "total_value",
            "usable_quantity",
            "occupied_quantity",
            "sku_code",
            "warehouse",
            "batch_no",
            "expiry_date",
            "stocktake_at",
        ],
        [
            [
                "P1",
                "I1",
                "混合批次品",
                "饮品",
                "B",
                "100",
                "10.00",
                "1000.00",
                "100",
                "0",
                "SKU-MIX",
                "总仓",
                "LOT1",
                "20270601",
                "",
            ],
            [
                "P1",
                "I2",
                "混合批次品",
                "饮品",
                "B",
                "10",
                "0",
                "0",
                "10",
                "0",
                "SKU-MIX",
                "总仓",
                "LOT2",
                "20270701",
                "",
            ],
        ],
    )
    res = load_lakala_package(
        src,
        tenant_id=t,
        manifest=_lakala_manifest(),
        snapshot_date_fallback="2026-12-28",
    )
    assert res.package is not None, res.pre_errors
    assert res.package.tables["inventory_snapshots"][0]["snapshot_date"] == "2026-12-28"
    assert res.package.tables["inventory_snapshots"][0]["cost_source"] == "partial_lots_sum"
    assert res.package.tables["inventory_snapshots"][0]["book_value"] == "1000.00"

    with seed.session() as s:
        summary = import_package(s, res.package)
        s.commit()
        assert summary.db_rows_per_table["sales_order_lines"] == 3
        assert summary.db_rows_per_table["return_lines"] == 1
        ret_qty = s.scalar(
            text("SELECT trade_qty FROM std_return_lines WHERE tenant_id=:t"), {"t": t}
        )
        assert Decimal(str(ret_qty)) == Decimal("0.0417")
        states = dict(
            s.execute(
                text(
                    "SELECT p.sku, l.cost_state FROM std_sales_order_lines l"
                    " JOIN std_products p ON p.product_id=l.product_id"
                    " WHERE l.tenant_id=:t"
                ),
                {"t": t},
            ).all()
        )
        assert states == {
            "SKU-OK": "known_positive",
            "SKU-DUMMY": "suspicious_placeholder",
            "SKU-TINY": "known_sub_cent",
        }

    viewer = ViewerContext(tenant_id=t, user_id="boss", role="boss", is_demo=False)
    with rls_session(t, user_id="boss", role="boss") as s:
        # 1) ZK-B-04 / ZK-E-STOCK：截至 2026-10-10，2026-12-28 快照未到期 -> stock_ready 为 False
        proc_early = query_procurement(
            s,
            viewer,
            CockpitFilters(
                period_start="2026-10-01", period_end="2026-10-11", as_of_date="2026-10-10"
            ),
        )
        assert proc_early.data["kpi"]["snapshot_available"] is False
        assert proc_early.data["blocks"]["stock_ready"] is False

        # 2) 截至 2026-12-28：partial_lots_sum 保留 1000 元已核货值，且 missing_cost_skus 披露为 1
        proc_snap = query_procurement(
            s,
            viewer,
            CockpitFilters(
                period_start="2026-12-01", period_end="2026-12-29", as_of_date="2026-12-28"
            ),
        )
        assert proc_snap.data["blocks"]["stock_ready"] is True
        assert proc_snap.data["kpi"]["inventory_value_cents"] == 100000
        assert proc_snap.data["kpi"]["missing_cost_skus"] == 1

        # 3) 已核毛利一：隔离 SKU-DUMMY（35 元占位行不进已核），纳入 SKU-OK 与 SKU-TINY（0.50 元）
        ov = query_overview(
            s,
            viewer,
            CockpitFilters(
                period_start="2026-10-01", period_end="2026-10-11", as_of_date="2026-10-10"
            ),
        )
        # SKU-OK 净销 95.83 元，成本 60 - 0.0417*6 = 59.75 元 -> 毛利 3608 分；
        # SKU-TINY 收入 0.50 元，verified 0 成本 -> 50 分；合计 3658 分（绝不含 3500 分占位毛利）
        assert ov.data["kpi"]["gross_profit_one_cents"] == 3658


def test_zk_e_signed_priced_negative_inventory_included_in_net_value(
    seed, tmp_path: Path
) -> None:
    """ZK-E-SIGNED（老板已拍板口径）：有正进价的负库存按有符号货值计入可售仓净货值且不标缺价。"""
    t = seed.tenant_id
    bundle = tmp_path / "neg_inv"
    _write_csv(
        bundle / "inventory.csv",
        [
            "sku_id",
            "sku_name",
            "category",
            "warehouse",
            "quantity",
            "available_quantity",
            "unit_cost",
            "total_value",
            "stocktake_at",
        ],
        [
            ["P1", "正库存品", "饮品", "总仓", "10", "10", "20.00", "200.00", "2026-12-28"],
            ["P2", "有价负库存品", "饮品", "总仓", "-5", "-5", "10.89", "-54.45", "2026-12-28"],
        ],
    )
    conv = build_standard_package_from_dealer_bundle(
        bundle, tenant_id=t, source_system="zhongke-b2b", snapshot_date_fallback="2026-12-28"
    )
    assert conv.package is not None
    with seed.session() as s:
        import_package(s, conv.package)
        s.commit()

    viewer = ViewerContext(tenant_id=t, user_id="boss", role="boss", is_demo=False)
    with rls_session(t, user_id="boss", role="boss") as s:
        proc = query_procurement(
            s,
            viewer,
            CockpitFilters(
                period_start="2026-12-01", period_end="2026-12-29", as_of_date="2026-12-28"
            ),
        )
    assert proc.data["kpi"]["inventory_value_cents"] == 14555  # 20000 - 5445
    assert proc.data["kpi"]["missing_cost_skus"] == 0


def test_zk_sales_q_auth_before_disambiguation_and_zk_e_qreb_no_false_zero(
    seed, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ZK-SALES-Q（业务员问进价/应收直接 permission_denied）与 ZK-E-QREB（无返利不宣称均为0）。"""
    t = seed.tenant_id
    init_instance(tmp_path)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "wo71-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "wo71-secret-key-32bytes-12345678")
    # 写最小租户销售行以便激活驾驶舱
    pkg = StandardPackage(
        tenant_id=t,
        data_cutoff_at="2026-11-16T00:00:00+08:00",
        source_system="neutral_erp",
        exporter_name="wo71-qa",
        batch_hash=f"wo71-qa-{t}",
        tables={
            "customers": [{"external_code": "S1", "name": "甲店", "customer_role": "terminal"}],
            "products": [{"sku": "P1", "name": "冰红茶", "base_category": "饮品"}],
            "sales_orders": [
                {
                    "doc_no": "SO-1",
                    "business_date": "2026-11-15",
                    "customer_name": "甲店",
                    "customer_code": "S1",
                }
            ],
            "sales_order_lines": [
                {
                    "doc_no": "SO-1",
                    "line_no": "1",
                    "sku": "P1",
                    "trade_unit": "箱",
                    "trade_qty": "2",
                    "trade_unit_price": "50.00",
                    "base_unit": "箱",
                    "base_qty": "2",
                }
            ],
        },
    )
    with seed.session() as s:
        import_package(s, pkg)
        s.commit()

    # 1) 业务员问进价与应收：必须直接 permission_denied，绝不落入商品名澄清
    app_sales = create_app(config_dir=tmp_path, local_identity=(t, "rep-1", "sales"))
    tok_sales = base64.b64encode(b"rep-1:wo71-pass").decode("ascii")
    client_sales = TestClient(app_sales)
    for q in ("本期进货价和进价成本是多少？", "列出客户应收账款和逾期明细"):
        resp = client_sales.post(
            "/api/workbench/advisor/chat?preset=30d",
            headers={"Authorization": f"Basic {tok_sales}", "X-SMB-CSRF": "1"},
            json={"message": q, "allow_llm_polish": False},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["engine_mode"] == "permission_denied", body
        assert "核对商品" not in body["reply"]

    # 2) 老板问厂家返利（无返利台账）：绝不可宣称“均为 0”
    app_boss = create_app(config_dir=tmp_path, local_identity=(t, "boss-1", "boss"))
    tok_boss = base64.b64encode(b"boss-1:wo71-pass").decode("ascii")
    client_boss = TestClient(app_boss)
    resp_reb = client_boss.post(
        "/api/workbench/advisor/chat?preset=30d",
        headers={"Authorization": f"Basic {tok_boss}", "X-SMB-CSRF": "1"},
        json={
            "message": "本期厂家返利应收和台账实际到账各多少？",
            "allow_llm_polish": False,
        },
    )
    assert resp_reb.status_code == 200, resp_reb.text
    reb_reply = resp_reb.json()["reply"]
    assert "均为 0" not in reb_reply, reb_reply
    assert "均为0" not in reb_reply, reb_reply
