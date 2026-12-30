"""WO-23 四类统一实体消歧与管理命令/disclosure 权限安全测试。"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import text

from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.instance import events_log_path
from shangmao.ontology.concepts import store_lifecycle
from shangmao.ontology.event_log import OntologyEvent, record_and_apply
from shangmao.ontology.inspect import inspect_ontology
from shangmao.ontology.lint import lint_ontology
from shangmao.ontology.scenarios import net_sales_by_dimension
from shangmao.semantic.entity_resolver import (
    AmbiguousEntity,
    Resolved,
    ResolvedEntity,
    resolve_customer,
    resolve_entity,
)

pytestmark = pytest.mark.contract


def test_unified_entity_resolver_and_ambiguous_prompt(seed, as_role, tmp_path: Path) -> None:
    t = seed.tenant_id
    log = events_log_path(tmp_path)
    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                t,
                "res-1",
                "2026-11-26T18:00:00+08:00",
                "erp-a",
                {
                    "customers": [
                        {"external_code": "C1", "name": "桥西便利店", "customer_role": "terminal"}
                    ],
                    "products": [
                        {"sku": "TEA-ORIG", "name": "青禾绿茶原味", "base_category": "茶饮"},
                        {"sku": "TEA-ZERO", "name": "青禾绿茶无糖", "base_category": "茶饮"},
                        {"sku": "COMBO-1", "name": "自制双瓶组合装", "base_category": "组合"},
                    ],
                    "warehouses": [{"name": "城东分仓", "warehouse_type": "main"}],
                },
                source_system="erp-a",
            ),
        )
        for ev in [
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_PARTY",
                actor="owner",
                payload={
                    "party_key": "party:manufacturer:QH",
                    "party_code": "QH",
                    "name": "青禾饮料厂",
                    "party_kind": "manufacturer",
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_ALIAS",
                actor="owner",
                payload={
                    "entity_type": "customer",
                    "entity_key": "cust:erp-a:C1",
                    "alias_text": "桥西老王店",
                    "scope": "company",
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_ALIAS",
                actor="owner",
                payload={
                    "entity_type": "product",
                    "entity_key": "sku:TEA-ORIG",
                    "alias_text": "青禾小绿瓶",
                    "scope": "company",
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_ALIAS",
                actor="owner",
                payload={
                    "entity_type": "product",
                    "entity_key": "sku:TEA-ZERO",
                    "alias_text": "青禾小绿瓶",
                    "scope": "company",
                },
            ),
        ]:
            record_and_apply(s, log, ev)

    with as_role(t, "boss-1", "boss") as s:
        r_cust = resolve_customer(s, t, "桥西老王店")
        assert isinstance(r_cust, Resolved)
        assert r_cust.name == "桥西便利店"

        # 两个 SKU 同叫 "青禾小绿瓶" -> 必须返回 AmbiguousEntity 强制反问
        amb = resolve_entity(s, t, "青禾小绿瓶")
        assert isinstance(amb, AmbiguousEntity)
        assert len(amb.candidates) == 2

        # 无条码组合装凭本地 SKU/品名正常查出；仓库、厂家唯一命中
        r_prod = resolve_entity(s, t, "COMBO-1")
        assert isinstance(r_prod, ResolvedEntity)
        assert r_prod.entity_type == "product"
        r_wh = resolve_entity(s, t, "城东分仓")
        assert isinstance(r_wh, ResolvedEntity)
        assert r_wh.entity_type == "warehouse"
        r_party = resolve_entity(s, t, "青禾饮料厂")
        assert isinstance(r_party, ResolvedEntity)
        assert r_party.entity_type == "party"


def test_sales_role_blocked_on_inspect_lint_and_isolated_in_concepts_disclosure(
    seed, as_role, tmp_path: Path
) -> None:
    """业务员调 inspect/lint 被拒；调概念与单维度汇总时只见本人客户，且不泄挂起/同事总额。"""
    t = seed.tenant_id
    log = events_log_path(tmp_path)
    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                t,
                "sec-1",
                "2026-11-26T18:00:00+08:00",
                "erp-a",
                {
                    "customers": [
                        {"external_code": "A1", "name": "A线门店", "customer_role": "terminal"},
                        {"external_code": "B1", "name": "B线门店", "customer_role": "terminal"},
                    ],
                    "products": [{"sku": "TEA-1", "name": "无糖茶", "base_category": "茶饮"}],
                    "sales_orders": [
                        {
                            "doc_no": "SO-A",
                            "business_date": "2026-11-20",
                            "customer_name": "A线门店",
                        },
                        {
                            "doc_no": "SO-B",
                            "business_date": "2026-11-20",
                            "customer_name": "B线门店",
                        },
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "SO-A",
                            "sku": "TEA-1",
                            "trade_unit": "瓶",
                            "trade_qty": "10",
                            "trade_unit_price": "3.00",
                            "base_unit": "瓶",
                            "base_qty": "10",
                        },
                        {
                            "doc_no": "SO-B",
                            "sku": "TEA-1",
                            "trade_unit": "瓶",
                            "trade_qty": "90",
                            "trade_unit_price": "3.00",
                            "base_unit": "瓶",
                            "base_qty": "90",
                        },
                        {
                            "doc_no": "SO-B",
                            "sku": "UNCONFIRMED-X",
                            "trade_unit": "箱",
                            "trade_qty": "1",
                            "trade_unit_price": "99.00",
                            "base_unit": "瓶",
                            "base_qty": "12",
                        },
                    ],
                },
                source_system="erp-a",
            ),
            quarantine_unresolved=True,
        )
        c_a = s.scalar(
            text("SELECT customer_id FROM std_customers WHERE tenant_id = :t AND name = 'A线门店'"),
            {"t": t},
        )
        c_b = s.scalar(
            text("SELECT customer_id FROM std_customers WHERE tenant_id = :t AND name = 'B线门店'"),
            {"t": t},
        )
        s.execute(
            text(
                'WITH _ins AS (INSERT INTO sync_batches (tenant_id, data_cutoff_at, '
                "exporter_name, batch_hash) SELECT CAST(:t AS text), now(), 'test-fixture', "
                "'test-assign-' || CAST(:t AS text) WHERE NOT EXISTS (SELECT 1 FROM "
                'sync_batches WHERE tenant_id = CAST(:t AS text)) ON CONFLICT (tenant_id, '
                'batch_hash) DO NOTHING RETURNING batch_id), _b AS (SELECT batch_id FROM _ins '
                'UNION ALL SELECT batch_id FROM sync_batches WHERE tenant_id = CAST(:t AS '
                'text)) INSERT INTO std_assignments (tenant_id, customer_id, rep_user_id, '
                "valid_from, assignment_source, import_batch_id) VALUES (:t, :ca, 'rep-a', "
                "'2026-01-01', 'erp_master', (SELECT batch_id FROM _b LIMIT 1)), (:t, :cb, "
                "'rep-b', '2026-01-01', 'erp_master', (SELECT batch_id FROM _b LIMIT 1))"
            ),
            {"t": t, "ca": c_a, "cb": c_b},
        )
        for ev in [
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION",
                actor="owner",
                payload={"dim_key": "route", "name": "线路", "target_entity_type": "customer"},
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION_NODE",
                actor="owner",
                payload={"dim_key": "route", "code": "R1", "name": "同一线路"},
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="BIND_DIMENSION",
                actor="owner",
                payload={
                    "entity_type": "customer",
                    "entity_key": "cust:erp-a:A1",
                    "dim_key": "route",
                    "node_code": "R1",
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="BIND_DIMENSION",
                actor="owner",
                payload={
                    "entity_type": "customer",
                    "entity_key": "cust:erp-a:B1",
                    "dim_key": "route",
                    "node_code": "R1",
                },
            ),
        ]:
            record_and_apply(s, log, ev)

    with as_role(t, "rep-a", "sales") as s:
        with pytest.raises(PermissionError):
            inspect_ontology(s, t, role="sales")
        with pytest.raises(PermissionError):
            lint_ontology(s, t, role="sales")

        # 业务员只能看到自己 A 线的 30 元，绝看不到 B 线的 270 元和挂起金额
        dim_res = net_sales_by_dimension(s, t, "2026-11-01", "2026-12-01", "route")
        assert dim_res.total_cents == 30_00
        assert dim_res.disclosure.quarantine_pending_rows is None
        assert "管理岗" in dim_res.disclosure.note

        lc = store_lifecycle(s, t, "2026-11-26", dim_key="route")
        assert lc.summary["total_terminals"] == 1
        assert [it["customer_name"] for it in lc.items] == ["A线门店"]

    with as_role(t, "boss-1", "boss") as s:
        dim_boss = net_sales_by_dimension(s, t, "2026-11-01", "2026-12-01", "route")
        assert dim_boss.total_cents == 300_00
        assert dim_boss.disclosure.quarantine_pending_rows == 1
        assert dim_boss.disclosure.quarantine_pending_amount_cents == 99_00
