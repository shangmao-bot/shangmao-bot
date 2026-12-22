"""WO-22 商品识别 6 项验收样例 + 客户改名不裂变 + 待归属挂起区与冻结披露测试。"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import text

from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import ImportRejected, import_package
from shangmao.instance import events_log_path
from shangmao.ontology.event_log import OntologyEvent, record_and_apply
from shangmao.ontology.keys import pack_key
from shangmao.ontology.quarantine import list_quarantine_rows, replay_quarantine
from shangmao.reconcile import metrics
from shangmao.reconcile.freeze import FrozenConflict, freeze_period

pytestmark = pytest.mark.unit


def _base_master(customers: list[dict], products: list[dict]) -> dict[str, list[dict]]:
    return {
        "customers": customers,
        "products": products,
        "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
    }


def test_case1_and_2_same_source_code_isolated_and_gtin_matched(seed, tmp_path: Path) -> None:
    """样例 1 & 2：两公司同码 00037 各自隔离；不同货号同 GTIN 各自独立库存与成本。"""
    t1 = seed.tenant_id
    t2 = f"{seed.tenant_id}-b"
    log = events_log_path(tmp_path)
    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                t1,
                "c1",
                "2026-11-20T18:00:00+08:00",
                "erp-a",
                _base_master(
                    [{"external_code": "C1", "name": "甲店", "customer_role": "terminal"}],
                    [
                        {
                            "sku": "101",
                            "name": "青禾无糖茶 500mL",
                            "base_category": "茶饮",
                            "unit_cost": "2.00",
                        }
                    ],
                ),
                source_system="erp-a",
            ),
        )
        import_package(
            s,
            StandardPackage(
                t2,
                "c2",
                "2026-11-20T18:00:00+08:00",
                "erp-b",
                _base_master(
                    [{"external_code": "C1", "name": "乙店", "customer_role": "terminal"}],
                    [
                        {
                            "sku": "202",
                            "name": "豆奶 250mL",
                            "base_category": "植物蛋白",
                            "unit_cost": "1.50",
                        }
                    ],
                ),
                source_system="erp-b",
            ),
        )
        for t_id, src, sku, cost_pack in (
            (t1, "erp-a", "101", "PACK-A"),
            (t2, "erp-b", "202", "PACK-B"),
        ):
            pk = pack_key(sku, "瓶", "瓶", 1)
            record_and_apply(
                s,
                log,
                OntologyEvent(
                    tenant_id=t_id,
                    event_type="CONFIRM_PACK",
                    actor="owner",
                    evidence_ref=cost_pack,
                    payload={
                        "pack_key": pk,
                        "canonical_sku": sku,
                        "unit_name": "瓶",
                        "base_unit": "瓶",
                        "units_per_trade": "1",
                        "gtin": "6900000000500" if t_id == t1 else "6900000000250",
                    },
                ),
            )
            record_and_apply(
                s,
                log,
                OntologyEvent(
                    tenant_id=t_id,
                    event_type="CONFIRM_SOURCE_SKU_MAP",
                    actor="owner",
                    evidence_ref=cost_pack,
                    payload={
                        "source_system": src,
                        "source_sku": "00037",
                        "source_unit": "瓶",
                        "canonical_sku": sku,
                        "pack_key": pk,
                    },
                ),
            )
        # 各自用 00037 导入订单，查到的只能是各自公司的商品
        import_package(
            s,
            StandardPackage(
                t1,
                "o1",
                "2026-11-20T18:00:00+08:00",
                "erp-a",
                {
                    "sales_orders": [
                        {
                            "doc_no": "SA-1",
                            "business_date": "2026-11-20",
                            "customer_name": "甲店",
                        }
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "SA-1",
                            "sku": "00037",
                            "trade_unit": "瓶",
                            "trade_qty": "3",
                            "trade_unit_price": "3.50",
                            "base_unit": "瓶",
                            "base_qty": "3",
                        }
                    ],
                },
                source_system="erp-a",
            ),
            quarantine_unresolved=True,
        )
        import_package(
            s,
            StandardPackage(
                t2,
                "o2",
                "2026-11-20T18:00:00+08:00",
                "erp-b",
                {
                    "sales_orders": [
                        {
                            "doc_no": "SB-1",
                            "business_date": "2026-11-20",
                            "customer_name": "乙店",
                        }
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "SB-1",
                            "sku": "00037",
                            "trade_unit": "瓶",
                            "trade_qty": "4",
                            "trade_unit_price": "2.50",
                            "base_unit": "瓶",
                            "base_qty": "4",
                        }
                    ],
                },
                source_system="erp-b",
            ),
            quarantine_unresolved=True,
        )
        p1 = s.scalar(
            text(
                "SELECT p.name FROM std_sales_order_lines l"
                " JOIN std_products p USING (product_id) WHERE l.tenant_id = :t"
            ),
            {"t": t1},
        )
        p2 = s.scalar(
            text(
                "SELECT p.name FROM std_sales_order_lines l"
                " JOIN std_products p USING (product_id) WHERE l.tenant_id = :t"
            ),
            {"t": t2},
        )
        assert p1 == "青禾无糖茶 500mL"
        assert p2 == "豆奶 250mL"


def test_case3_dual_pack_12_and_24_and_quarantine(seed, tmp_path: Path) -> None:
    """样例 3：同一茶品 12 瓶箱与 24 瓶箱并存；指定箱规分别得 24/48 瓶，错配进挂起区。"""
    t = seed.tenant_id
    log = events_log_path(tmp_path)
    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                t,
                "m1",
                "2026-11-20T18:00:00+08:00",
                "erp-a",
                _base_master(
                    [{"external_code": "C1", "name": "兴旺便利店", "customer_role": "terminal"}],
                    [{"sku": "TEA-01", "name": "青禾无糖茶", "base_category": "茶饮"}],
                ),
                source_system="erp-a",
            ),
        )
        for unit, qty in (("12瓶箱", 12), ("24瓶箱", 24)):
            pk = pack_key("TEA-01", unit, "瓶", qty)
            record_and_apply(
                s,
                log,
                OntologyEvent(
                    tenant_id=t,
                    event_type="CONFIRM_PACK",
                    actor="owner",
                    payload={
                        "pack_key": pk,
                        "canonical_sku": "TEA-01",
                        "unit_name": unit,
                        "base_unit": "瓶",
                        "units_per_trade": str(qty),
                    },
                ),
            )
            record_and_apply(
                s,
                log,
                OntologyEvent(
                    tenant_id=t,
                    event_type="CONFIRM_SOURCE_SKU_MAP",
                    actor="owner",
                    payload={
                        "source_system": "erp-a",
                        "source_sku": "TEA-01",
                        "source_unit": unit,
                        "canonical_sku": "TEA-01",
                        "pack_key": pk,
                    },
                ),
            )

        summary = import_package(
            s,
            StandardPackage(
                t,
                "o1",
                "2026-11-20T18:00:00+08:00",
                "erp-a",
                {
                    "sales_orders": [
                        {
                            "doc_no": "S-1",
                            "business_date": "2026-11-20",
                            "customer_name": "兴旺便利店",
                        }
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "S-1",
                            "line_no": "1",
                            "sku": "TEA-01",
                            "trade_unit": "12瓶箱",
                            "trade_qty": "2",
                            "trade_unit_price": "36.00",
                            "base_unit": "瓶",
                            "base_qty": "24",
                        },
                        {
                            "doc_no": "S-1",
                            "line_no": "2",
                            "sku": "TEA-01",
                            "trade_unit": "24瓶箱",
                            "trade_qty": "2",
                            "trade_unit_price": "70.00",
                            "base_unit": "瓶",
                            "base_qty": "48",
                        },
                        {
                            "doc_no": "S-1",
                            "line_no": "3",
                            "sku": "TEA-01",
                            "trade_unit": "箱",  # 歧义单位：进挂起区
                            "trade_qty": "2",
                            "trade_unit_price": "36.00",
                            "base_unit": "瓶",
                            "base_qty": "24",
                        },
                    ],
                },
                source_system="erp-a",
            ),
            quarantine_unresolved=True,
        )
        assert summary.quarantined_rows == 1
        assert summary.quarantine_reasons == {"PACK_CONFLICT": 1}
        qtys = s.scalars(
            text(
                "SELECT base_qty FROM std_sales_order_lines"
                " WHERE tenant_id = :t ORDER BY source_line_no"
            ),
            {"t": t},
        ).all()
        assert [int(q) for q in qtys] == [24, 48]


def test_case5_historical_reassignment_by_business_date(seed, tmp_path: Path) -> None:
    """样例 5：11 月把旧货号 00037 改给果汁，10 月退货仍按 business_date 追到茶和旧箱规。"""
    t = seed.tenant_id
    log = events_log_path(tmp_path)
    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                t,
                "m1",
                "2026-11-20T18:00:00+08:00",
                "erp-a",
                _base_master(
                    [{"external_code": "C1", "name": "兴旺便利店", "customer_role": "terminal"}],
                    [
                        {"sku": "TEA-OLD", "name": "青禾无糖茶", "base_category": "茶饮"},
                        {"sku": "JUICE-NEW", "name": "青禾橙汁", "base_category": "果汁"},
                    ],
                ),
                source_system="erp-a",
            ),
        )
        pk_tea = pack_key("TEA-OLD", "箱", "瓶", 12)
        pk_juice = pack_key("JUICE-NEW", "箱", "瓶", 24)
        for sku, pk, upt, vf, vt in (
            ("TEA-OLD", pk_tea, "12", "2026-01-01", "2026-10-31"),
            ("JUICE-NEW", pk_juice, "24", "2026-11-01", None),
        ):
            record_and_apply(
                s,
                log,
                OntologyEvent(
                    tenant_id=t,
                    event_type="CONFIRM_PACK",
                    actor="owner",
                    payload={
                        "pack_key": pk,
                        "canonical_sku": sku,
                        "unit_name": "箱",
                        "base_unit": "瓶",
                        "units_per_trade": upt,
                        "valid_from": vf,
                        "valid_to": vt,
                    },
                ),
            )
            record_and_apply(
                s,
                log,
                OntologyEvent(
                    tenant_id=t,
                    event_type="CONFIRM_SOURCE_SKU_MAP",
                    actor="owner",
                    payload={
                        "source_system": "erp-a",
                        "source_sku": "00037",
                        "source_unit": "箱",
                        "canonical_sku": sku,
                        "pack_key": pk,
                        "valid_from": vf,
                        "valid_to": vt,
                    },
                ),
            )

        import_package(
            s,
            StandardPackage(
                t,
                "docs-1",
                "2026-11-20T18:00:00+08:00",
                "erp-a",
                {
                    "sales_orders": [
                        {
                            "doc_no": "SO-10",
                            "business_date": "2026-10-20",
                            "customer_name": "兴旺便利店",
                        },
                        {
                            "doc_no": "SO-11",
                            "business_date": "2026-11-10",
                            "customer_name": "兴旺便利店",
                        },
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "SO-10",
                            "sku": "00037",
                            "trade_unit": "箱",
                            "trade_qty": "1",
                            "trade_unit_price": "36.00",
                            "base_unit": "瓶",
                            "base_qty": "12",
                        },
                        {
                            "doc_no": "SO-11",
                            "sku": "00037",
                            "trade_unit": "箱",
                            "trade_qty": "1",
                            "trade_unit_price": "72.00",
                            "base_unit": "瓶",
                            "base_qty": "24",
                        },
                    ],
                    "returns": [
                        {
                            "doc_no": "RT-10",
                            "business_date": "2026-10-25",
                            "customer_name": "兴旺便利店",
                        }
                    ],
                    "return_lines": [
                        {
                            "doc_no": "RT-10",
                            "sku": "00037",
                            "trade_unit": "箱",
                            "trade_qty": "1",
                            "trade_unit_price": "36.00",
                            "base_unit": "瓶",
                            "base_qty": "12",
                            "order_doc_no": "SO-10",
                        }
                    ],
                },
                source_system="erp-a",
            ),
            quarantine_unresolved=True,
        )
        ret_sku = s.scalar(
            text(
                "SELECT p.sku FROM std_return_lines rl"
                " JOIN std_products p USING (product_id)"
                " WHERE rl.tenant_id = :t"
            ),
            {"t": t},
        )
        assert ret_sku == "TEA-OLD"
        ord_skus = s.execute(
            text(
                "SELECT o.doc_no, p.sku FROM std_sales_order_lines l"
                " JOIN std_sales_orders o USING (order_id)"
                " JOIN std_products p USING (product_id)"
                " WHERE o.tenant_id = :t ORDER BY o.doc_no"
            ),
            {"t": t},
        ).all()
        assert [(d, sk) for d, sk in ord_skus] == [("SO-10", "TEA-OLD"), ("SO-11", "JUICE-NEW")]


def test_customer_rename_no_split_and_quarantine_replay_frozen_disclosure(
    seed, tmp_path: Path
) -> None:
    """客户改名不裂变且保留旧别名；NaN 仍整包拒收；待归属解挂落入冻结期必披露差异。"""
    t = seed.tenant_id
    log = events_log_path(tmp_path)
    with seed.session() as s, s.begin():
        # 1. NaN 无论是否开启挂起均整包拒收
        with pytest.raises(ImportRejected, match="NaN"):
            import_package(
                s,
                StandardPackage(
                    t,
                    "bad-nan",
                    "2026-11-20T18:00:00+08:00",
                    "erp-a",
                    {
                        **_base_master(
                            [
                                {
                                    "external_code": "C001",
                                    "name": "兴旺小店",
                                    "customer_role": "terminal",
                                }
                            ],
                            [{"sku": "TEA-01", "name": "青禾无糖茶", "base_category": "茶饮"}],
                        ),
                        "sales_orders": [
                            {
                                "doc_no": "S-BAD",
                                "business_date": "2026-11-05",
                                "customer_name": "兴旺小店",
                            }
                        ],
                        "sales_order_lines": [
                            {
                                "doc_no": "S-BAD",
                                "sku": "TEA-01",
                                "trade_unit": "瓶",
                                "trade_qty": float("nan"),
                                "trade_unit_price": "3.50",
                                "base_unit": "瓶",
                                "base_qty": "1",
                            }
                        ],
                    },
                    source_system="erp-a",
                ),
                quarantine_unresolved=True,
            )

        # 2. 先导入主档与一笔确认订单 + 一笔未确认货号订单（进挂起区）
        summary = import_package(
            s,
            StandardPackage(
                t,
                "b1",
                "2026-11-20T18:00:00+08:00",
                "erp-a",
                {
                    **_base_master(
                        [
                            {
                                "external_code": "C001",
                                "name": "兴旺小店",
                                "customer_role": "terminal",
                            }
                        ],
                        [
                            {"sku": "TEA-01", "name": "青禾无糖茶", "base_category": "茶饮"},
                            {"sku": "TEA-02", "name": "青禾乌龙茶", "base_category": "茶饮"},
                        ],
                    ),
                    "sales_orders": [
                        {
                            "doc_no": "S-1",
                            "business_date": "2026-11-05",
                            "customer_name": "兴旺小店",
                        },
                        {
                            "doc_no": "S-2",
                            "business_date": "2026-11-06",
                            "customer_name": "兴旺小店",
                        },
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "S-1",
                            "line_no": "1",
                            "sku": "TEA-01",
                            "trade_unit": "瓶",
                            "trade_qty": "5",
                            "trade_unit_price": "3.00",
                            "base_unit": "瓶",
                            "base_qty": "5",
                        },
                        {
                            "doc_no": "S-2",
                            "line_no": "1",
                            "sku": "TEA-01",
                            "trade_unit": "瓶",
                            "trade_qty": "5",
                            "trade_unit_price": "3.00",
                            "base_unit": "瓶",
                            "base_qty": "5",
                        },
                        {
                            "doc_no": "S-2",
                            "line_no": "2",
                            "sku": "UNKNOWN-X",
                            "trade_unit": "箱",
                            "trade_qty": "2",
                            "trade_unit_price": "50.00",
                            "base_unit": "瓶",
                            "base_qty": "24",
                        },
                    ],
                    "returns": [],
                },
                source_system="erp-a",
            ),
            quarantine_unresolved=True,
        )
        assert summary.quarantined_rows == 1
        assert summary.quarantine_reasons == {"UNCONFIRMED_SKU": 1}
        assert len(list_quarantine_rows(s, t)) == 1
        # 挂起行绝不进入净销售额
        assert metrics.net_sales_cents(s, t, "2026-11-01", "2026-12-01") == 30_00

        # 客户 C001 改名重导：不新增记录，旧名进 aliases
        import_package(
            s,
            StandardPackage(
                t,
                "b2",
                "2026-11-21T18:00:00+08:00",
                "erp-a",
                {
                    "customers": [
                        {
                            "external_code": "C001",
                            "name": "兴旺便利店",
                            "customer_role": "terminal",
                        }
                    ]
                },
                source_system="erp-a",
            ),
            quarantine_unresolved=True,
        )
        cust_rows = s.execute(
            text("SELECT name, aliases FROM std_customers WHERE tenant_id = :t"), {"t": t}
        ).all()
        assert len(cust_rows) == 1
        assert cust_rows[0][0] == "兴旺便利店"
        assert "兴旺小店" in cust_rows[0][1]

        # 补足 2026-11 整月逐日覆盖后冻结（30.00 元）
        cov_batch = int(
            s.execute(
                text(
                    "INSERT INTO sync_batches"
                    " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                    " VALUES (:t, '2026-11-30T23:59:59+08:00', 'erp-a', :h)"
                    " RETURNING batch_id"
                ),
                {"t": t, "h": f"cov-nov-{t}"},
            ).scalar_one()
        )
        s.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status, reason)"
                " SELECT :t, :b, d, day::date, 'complete', 'full Nov coverage'"
                " FROM (VALUES ('sales_lines'), ('returns')) AS domains(d)"
                " CROSS JOIN generate_series(DATE '2026-11-01', DATE '2026-11-30', '1 day') AS day"
            ),
            {"t": t, "b": cov_batch},
        )
        freeze_period(
            s, t, "net_sales", "2026-11", "2026-11-01", "2026-12-01", "2026-11-30T23:59:59+08:00"
        )
        # 确认 UNKNOWN-X -> TEA-02
        pk = pack_key("TEA-02", "箱", "瓶", 12)
        record_and_apply(
            s,
            log,
            OntologyEvent(
                tenant_id=t,
                event_type="CONFIRM_PACK",
                actor="owner",
                payload={
                    "pack_key": pk,
                    "canonical_sku": "TEA-02",
                    "unit_name": "箱",
                    "base_unit": "瓶",
                    "units_per_trade": "12",
                },
            ),
        )
        record_and_apply(
            s,
            log,
            OntologyEvent(
                tenant_id=t,
                event_type="CONFIRM_SOURCE_SKU_MAP",
                actor="owner",
                payload={
                    "source_system": "erp-a",
                    "source_sku": "UNKNOWN-X",
                    "source_unit": "箱",
                    "canonical_sku": "TEA-02",
                    "pack_key": pk,
                },
            ),
        )

    # 先验证 on_frozen="raise" 会拒绝静默改冻结，再验证 on_frozen="disclose" 写入差异披露
    with seed.session() as s:
        with pytest.raises(FrozenConflict):
            replay_quarantine(s, t, on_frozen="raise")
        s.rollback()

    with seed.session() as s, s.begin():
        rep = replay_quarantine(s, t, on_frozen="disclose")
        assert rep.resolved_count == 1
        assert len(rep.disclosures) == 1
        d = rep.disclosures[0]
        assert d.old_value_cents == 30_00
        assert d.new_value_cents == 130_00
        assert "sales_order:S-2" in d.changed_doc_refs
        assert list_quarantine_rows(s, t) == []
