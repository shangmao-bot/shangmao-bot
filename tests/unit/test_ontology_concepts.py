"""WO-23 业务概念引擎、5 类表格导入与维度历史归属测试。"""

from __future__ import annotations

from pathlib import Path

import pytest
from openpyxl import Workbook
from sqlalchemy import text

from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.instance import events_log_path
from shangmao.ontology.concepts import (
    distribution_and_active_skus,
    reorder_cycle_alerts,
    stock_health_alerts,
    store_lifecycle,
)
from shangmao.ontology.event_log import OntologyEvent, record_and_apply
from shangmao.ontology.importer import import_ontology_table
from shangmao.ontology.inspect import inspect_ontology
from shangmao.ontology.registry import load_core_ontology
from shangmao.ontology.scenarios import net_sales_by_dimension

pytestmark = pytest.mark.unit


def _line(doc_no: str, sku: str, qty: str, price: str) -> dict[str, str]:
    return {
        "doc_no": doc_no,
        "sku": sku,
        "trade_unit": "瓶",
        "trade_qty": qty,
        "trade_unit_price": price,
        "base_unit": "瓶",
        "base_qty": qty,
    }


def test_core_v1_yaml_valid() -> None:
    core = load_core_ontology()
    assert core.version == "1.0"
    assert len(core.scenarios) == 8
    assert core.links["SETTLES_DOCUMENT"].carrier == "link_table_only"
    assert core.links["FULFILLS_ORDER_LINE"].carrier == "coalesce_view"


def test_five_table_importers_and_leading_zeros(seed, tmp_path: Path) -> None:
    t = seed.tenant_id
    log = events_log_path(tmp_path)
    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                t,
                "m1",
                "2026-11-25T18:00:00+08:00",
                "erp-a",
                {
                    "customers": [
                        {
                            "external_code": "0001",
                            "name": "兴旺便利店",
                            "customer_role": "terminal",
                        },
                        {"external_code": "0002", "name": "顺丰超市", "customer_role": "terminal"},
                    ],
                    "products": [
                        {"sku": "TEA-01", "name": "青禾无糖茶", "base_category": "茶饮"}
                    ],
                },
                source_system="erp-a",
            ),
        )

        # 1. 2 列线路 XLSX（含前导零 0001）
        wb = Workbook()
        ws = wb.active
        assert ws is not None
        ws.append(["客户编码", "线路"])
        ws.append([1, "城东线"])
        c = ws.cell(2, 1)
        c.number_format = "0000"
        ws.append(["0002", "城西线"])
        dim_xlsx = tmp_path / "routes.xlsx"
        wb.save(dim_xlsx)
        cnt_dim = import_ontology_table(
            "dimensions",
            dim_xlsx,
            log,
            s,
            t,
            actor="owner",
            evidence="线路表",
            source_system="erp-a",
        )
        assert cnt_dim > 0

        # 2. packs CSV（保留来源货号前导零）
        packs_csv = tmp_path / "packs.csv"
        packs_csv.write_text(
            "来源货号,本地SKU,交易单位,基础单位,箱规换算,条码,依据\n"
            "00037,TEA-01,箱,瓶,12,0690000000011,包装表\n",
            encoding="utf-8",
        )
        cnt_pack = import_ontology_table(
            "packs",
            packs_csv,
            log,
            s,
            t,
            actor="owner",
            evidence="包装表",
            source_system="erp-a",
        )
        assert cnt_pack == 2

        # 3. aliases / attributes / parties CSV
        aliases_csv = tmp_path / "aliases.csv"
        aliases_csv.write_text(
            "实体类型,实体编码,别名,范围\n商品,TEA-01,小绿瓶,company\n",
            encoding="utf-8",
        )
        cnt_alias = import_ontology_table(
            "aliases", aliases_csv, log, s, t, actor="owner", evidence="别名表"
        )
        assert cnt_alias == 1

        attrs_csv = tmp_path / "attrs.csv"
        attrs_csv.write_text(
            "实体类型,实体编码,属性名,属性类型,属性值\n客户,0001,has_cooler,bool,是\n",
            encoding="utf-8",
        )
        cnt_attr = import_ontology_table(
            "attributes",
            attrs_csv,
            log,
            s,
            t,
            actor="owner",
            evidence="门店属性",
            source_system="erp-a",
        )
        assert cnt_attr == 1

        parties_csv = tmp_path / "parties.csv"
        parties_csv.write_text("类型,编码,名称\n厂家,QH,青禾饮料厂\n", encoding="utf-8")
        cnt_party = import_ontology_table(
            "parties", parties_csv, log, s, t, actor="owner", evidence="厂家档"
        )
        assert cnt_party == 1

        # 校验前导零 0001 被精确绑定
        bound_keys = s.scalars(
            text(
                "SELECT entity_key FROM ont_entity_dimension_bindings"
                " WHERE tenant_id = :t ORDER BY entity_key"
            ),
            {"t": t},
        ).all()
        assert bound_keys == ["cust:erp-a:0001", "cust:erp-a:0002"]


def test_l1_concepts_and_historical_dimension_reassignment(seed, tmp_path: Path) -> None:
    """手算验证 4 组 L1 业务概念，及首次 -infinity 绑定与调区后历史月不被篡改。"""
    t = seed.tenant_id
    log = events_log_path(tmp_path)
    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                t,
                "seed-l1",
                "2026-11-26T18:00:00+08:00",
                "erp-a",
                {
                    "customers": [
                        {"external_code": "C1", "name": "活跃新店", "customer_role": "terminal"},
                        {"external_code": "C2", "name": "活跃老店", "customer_role": "terminal"},
                        {"external_code": "C3", "name": "沉默店", "customer_role": "terminal"},
                        {"external_code": "C4", "name": "流失店", "customer_role": "terminal"},
                        {
                            "external_code": "D1",
                            "name": "二批商",
                            "customer_role": "sub_distributor",
                        },
                    ],
                    "products": [
                        {"sku": "SKU-1", "name": "无糖茶", "base_category": "茶饮"},
                        {"sku": "SKU-2", "name": "果茶", "base_category": "茶饮"},
                    ],
                    "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
                    "sales_orders": [
                        {
                            "doc_no": "S-NEW",
                            "business_date": "2026-11-20",
                            "customer_name": "活跃新店",
                        },
                        {
                            "doc_no": "S-OLD-1",
                            "business_date": "2026-10-10",
                            "customer_name": "活跃老店",
                        },
                        {
                            "doc_no": "S-OLD-2",
                            "business_date": "2026-10-20",
                            "customer_name": "活跃老店",
                        },
                        {
                            "doc_no": "S-OLD-3",
                            "business_date": "2026-10-30",
                            "customer_name": "活跃老店",
                        },
                        {
                            "doc_no": "S-OLD-4",
                            "business_date": "2026-11-09",
                            "customer_name": "活跃老店",
                        },
                        {
                            "doc_no": "S-SIL",
                            "business_date": "2026-10-05",
                            "customer_name": "沉默店",
                        },
                        {
                            "doc_no": "S-CHURN",
                            "business_date": "2026-07-01",
                            "customer_name": "流失店",
                        },
                        {
                            "doc_no": "S-DIST",
                            "business_date": "2026-11-25",
                            "customer_name": "二批商",
                        },
                    ],
                    "sales_order_lines": [
                        _line("S-NEW", "SKU-1", "10", "3.00"),
                        _line("S-OLD-1", "SKU-1", "10", "3.00"),
                        _line("S-OLD-2", "SKU-1", "10", "3.00"),
                        _line("S-OLD-3", "SKU-1", "10", "3.00"),
                        _line("S-OLD-4", "SKU-1", "10", "3.00"),
                        _line("S-SIL", "SKU-2", "5", "4.00"),
                        _line("S-CHURN", "SKU-1", "5", "3.00"),
                        _line("S-DIST", "SKU-2", "100", "2.50"),
                    ],
                    "inventory_snapshots": [
                        {
                            "snapshot_date": "2026-11-26",
                            "warehouse_name": "主仓",
                            "sku": "SKU-1",
                            "on_hand": "3",
                            "available": "3",
                        },
                        {
                            "snapshot_date": "2026-11-26",
                            "warehouse_name": "主仓",
                            "sku": "SKU-2",
                            "on_hand": "50",
                            "available": "50",
                            "expiry_date": "2026-12-10",
                        },
                    ],
                },
                source_system="erp-a",
            ),
        )

        # 首次绑定 C2 到 城东线（默认 valid_from = -infinity）
        record_and_apply(
            s,
            log,
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION",
                actor="owner",
                payload={"dim_key": "route", "name": "线路", "target_entity_type": "customer"},
            ),
        )
        for code, name in (("EAST", "城东线"), ("WEST", "城西线")):
            record_and_apply(
                s,
                log,
                OntologyEvent(
                    tenant_id=t,
                    event_type="UPSERT_DIMENSION_NODE",
                    actor="owner",
                    payload={"dim_key": "route", "code": code, "name": name},
                ),
            )
        record_and_apply(
            s,
            log,
            OntologyEvent(
                tenant_id=t,
                event_type="BIND_DIMENSION",
                actor="owner",
                payload={
                    "entity_type": "customer",
                    "entity_key": "cust:erp-a:C2",
                    "dim_key": "route",
                    "node_code": "EAST",
                },
            ),
        )
        # 11-01 调区到 城西线
        record_and_apply(
            s,
            log,
            OntologyEvent(
                tenant_id=t,
                event_type="REASSIGN_DIMENSION",
                actor="owner",
                payload={
                    "entity_type": "customer",
                    "entity_key": "cust:erp-a:C2",
                    "dim_key": "route",
                    "node_code": "WEST",
                    "valid_from": "2026-11-01",
                },
            ),
        )

        # 10 月业务归属城东线，11 月归属城西线；且包含 -infinity 溯及历史注脚
        oct_res = net_sales_by_dimension(s, t, "2026-10-01", "2026-11-01", "route")
        nov_res = net_sales_by_dimension(s, t, "2026-11-01", "2026-12-01", "route")
        assert oct_res.rows == [
            {"node_code": "EAST", "node_name": "城东线", "row_count": 3, "net_sales_cents": 90_00}
        ]
        assert nov_res.rows == [
            {"node_code": "WEST", "node_name": "城西线", "row_count": 1, "net_sales_cents": 30_00}
        ]
        assert "首次配置溯及历史" in oct_res.disclosure.caliber_note

        # 1. 门店生命周期（只统计 4 家终端店，排除二批商）
        lc = store_lifecycle(s, t, "2026-11-26")
        assert lc.summary == {
            "total_terminals": 4,
            "new": 1,
            "active": 1,
            "silent": 1,
            "churn_risk": 1,
            "never_ordered": 0,
        }

        # 2. 铺货率与动销 SKU（近 30 天：10-28~11-26，只有 C1、C2 下了 SKU-1）
        dist = distribution_and_active_skus(s, t, "2026-11-26")
        assert dist.summary == {
            "terminal_base_count": 4,
            "ordered_terminal_count": 2,
            "distribution_rate": 0.5,
            "active_sku_count": 1,
        }

        # 3. 复购周期：C2(SKU-1) 有 4 单 -> overdue；其余 <4 单 -> insufficient_sample
        rc = reorder_cycle_alerts(s, t, "2026-11-26")
        assert rc.summary == {"overdue": 1, "normal": 0, "insufficient_sample": 3}

        # 4. 库存健康：SKU-1 缺货且缺效期标待核；SKU-2 无销量且临期
        sh = stock_health_alerts(s, t, "2026-11-26")
        assert sh.summary["stockout_risk"] == 1
        assert sh.summary["near_expiry"] == 1
        assert sh.disclosure.missing_expiry_rows == 1
        by_sku = {it["sku"]: it for it in sh.items}
        assert by_sku["SKU-1"]["expiry_status"] == "待核（缺效期依据）"

        # 5. inspect 动态推导：L1 四场景 ready，L2/L3 缺表 locked
        insp = inspect_ontology(s, t, role="boss")
        sc_map = {x.key: x.status for x in insp.scenarios}
        assert sc_map["route_weekly"] == "ready"
        assert sc_map["silent_stores"] == "ready"
        assert sc_map["fulfillment_gap"] == "locked"
        assert sc_map["settlement_trace"] == "locked"
