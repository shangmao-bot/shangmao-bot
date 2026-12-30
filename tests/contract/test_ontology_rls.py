"""WO-22 本体层 FORCE RLS 渗透测试与安全红线校验。

验证要点：
1. public schema 零物化视图，且 v_canonical_customers 启用 security_invoker=true；
2. 跨租户严格隔离；
3. smb_sales 对 ingest_quarantine_rows 无访问权限；
4. 个人别名双盲（连 boss 也看不到 rep-a 的个人别名）；
5. rep-a 仅可见自己负责客户的合并/公司别名/维度绑定/属性，绝看不到 rep-b 的客户；
6. kb_fact_product_tags 随父 kb_company_customer_facts 片区收缩。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from shangmao.instance import events_log_path
from shangmao.knowledge.confirmation import confirm_matter, create_matter
from shangmao.knowledge.personal_kb import add_record
from shangmao.ontology.event_log import OntologyEvent, record_and_apply
from shangmao.ontology.keys import canonical_customer_key, customer_natural_key, dim_node_key

pytestmark = pytest.mark.contract


@pytest.fixture
def ont_two_lines(seed, tmp_path: Path):
    t = seed.tenant_id
    other_t = f"{t}-other"
    log = events_log_path(tmp_path)
    with seed.session() as s, s.begin():
        c_a = s.scalar(
            text(
                "INSERT INTO std_customers"
                " (tenant_id, source_system, external_code, name, customer_role)"
                " VALUES (:t, 'erp-a', 'A01', 'A线店', 'terminal') RETURNING customer_id"
            ),
            {"t": t},
        )
        c_b = s.scalar(
            text(
                "INSERT INTO std_customers"
                " (tenant_id, source_system, external_code, name, customer_role)"
                " VALUES (:t, 'erp-a', 'B01', 'B线店', 'terminal') RETURNING customer_id"
            ),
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
        nk_a, _ = customer_natural_key("erp-a", "A01", "A线店")
        nk_b, _ = customer_natural_key("erp-a", "B01", "B线店")
        ck_a = canonical_customer_key("CA")
        ck_b = canonical_customer_key("CB")

        events = [
            OntologyEvent(
                tenant_id=t,
                event_type="MERGE_ENTITY",
                actor="admin",
                payload={
                    "entity_type": "customer",
                    "member_key": nk_a,
                    "canonical_key": ck_a,
                    "is_survivor": True,
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="MERGE_ENTITY",
                actor="admin",
                payload={
                    "entity_type": "customer",
                    "member_key": nk_b,
                    "canonical_key": ck_b,
                    "is_survivor": True,
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_ALIAS",
                actor="admin",
                payload={
                    "entity_type": "customer",
                    "entity_key": ck_a,
                    "alias_text": "A店别名",
                    "scope": "company",
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_ALIAS",
                actor="admin",
                payload={
                    "entity_type": "customer",
                    "entity_key": ck_b,
                    "alias_text": "B店别名",
                    "scope": "company",
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_ALIAS",
                actor="rep-a",
                payload={
                    "entity_type": "customer",
                    "entity_key": ck_a,
                    "alias_text": "rep-a私人备注名",
                    "scope": "personal",
                    "owner_user_id": "rep-a",
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION",
                actor="admin",
                payload={"dim_key": "route", "name": "线路", "target_entity_type": "customer"},
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION_NODE",
                actor="admin",
                payload={"dim_key": "route", "code": "R1", "name": "一号线"},
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="BIND_DIMENSION",
                actor="admin",
                payload={
                    "entity_type": "customer",
                    "entity_key": ck_a,
                    "dim_key": "route",
                    "node_key": dim_node_key("route", "R1"),
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="BIND_DIMENSION",
                actor="admin",
                payload={
                    "entity_type": "customer",
                    "entity_key": ck_b,
                    "dim_key": "route",
                    "node_key": dim_node_key("route", "R1"),
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="SET_ENTITY_ATTR",
                actor="admin",
                payload={
                    "entity_type": "customer",
                    "entity_key": ck_a,
                    "attr_key": "area_sqm",
                    "value_type": "number",
                    "value": 80,
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="SET_ENTITY_ATTR",
                actor="admin",
                payload={
                    "entity_type": "customer",
                    "entity_key": ck_b,
                    "attr_key": "area_sqm",
                    "value_type": "number",
                    "value": 120,
                },
            ),
            # 另一租户数据，测跨租户隔离
            OntologyEvent(
                tenant_id=other_t,
                event_type="UPSERT_PARTY",
                actor="admin",
                payload={
                    "party_key": "party:supplier:S9",
                    "party_code": "S9",
                    "name": "他司供应商",
                    "party_kind": "supplier",
                },
            ),
        ]
        for ev in events:
            record_and_apply(s, log, ev)

        bid = s.scalar(
            text(
                "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                " VALUES (:t, now(), 'seed', :h) RETURNING batch_id"
            ),
            {"t": t, "h": f"q-{t}"},
        )
        s.execute(
            text(
                "INSERT INTO ingest_quarantine_rows"
                " (tenant_id, batch_id, source_system, table_name, natural_doc_key, row_index,"
                "  reason_code, reason_detail, raw_payload, affected_amount_cents)"
                " VALUES (:t, :b, 'erp-a', 'sales_order_lines', 'doc:sales_order:erp-a:S1', 0,"
                "  'UNCONFIRMED_SKU', '待确认', '{}'::jsonb, 10000)"
            ),
            {"t": t, "b": bid},
        )
    return {"tenant": t, "other_tenant": other_t, "c_a": int(c_a), "c_b": int(c_b)}


def test_no_materialized_views_and_security_invoker_view(seed, ont_two_lines) -> None:
    with seed.session() as s:
        matviews = s.execute(
            text("SELECT matviewname FROM pg_matviews WHERE schemaname = 'public'")
        ).all()
        assert matviews == []
        opts = s.scalar(
            text(
                "SELECT reloptions FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
                " WHERE n.nspname = 'public' AND c.relname = 'v_canonical_customers'"
            )
        )
        assert opts is not None
        assert "security_invoker=true" in opts


def test_quarantine_denied_for_sales_and_cross_tenant_isolated(as_role, ont_two_lines) -> None:
    t = ont_two_lines["tenant"]
    with as_role(t, "rep-a", "sales") as s, pytest.raises(ProgrammingError):
        s.execute(text("SELECT count(*) FROM ingest_quarantine_rows")).scalar()
    with as_role(t, "boss-1", "boss") as s:
        assert s.scalar(text("SELECT count(*) FROM ingest_quarantine_rows")) == 1
        assert s.scalar(text("SELECT count(*) FROM ont_parties")) == 0  # 他租户不可见


def test_personal_alias_blind_and_rep_scope_on_ontology_tables(as_role, ont_two_lines) -> None:
    t = ont_two_lines["tenant"]
    # boss 可见 2 条公司别名，但绝看不到 rep-a 的个人别名
    with as_role(t, "boss-1", "boss") as s:
        aliases = s.scalars(
            text("SELECT alias_text FROM ont_entity_aliases ORDER BY alias_text")
        ).all()
        assert aliases == ["A店别名", "B店别名"]

    # rep-a 仅见 A 线的合并/公司别名/维度绑定/属性 + 自己的个人别名
    with as_role(t, "rep-a", "sales") as s:
        merges = s.scalars(text("SELECT canonical_key FROM ont_canonical_merges")).all()
        assert merges == ["ccust:CA"]
        aliases = s.scalars(
            text("SELECT alias_text FROM ont_entity_aliases ORDER BY alias_text")
        ).all()
        assert aliases == ["A店别名", "rep-a私人备注名"]
        bindings = s.scalars(text("SELECT entity_key FROM ont_entity_dimension_bindings")).all()
        assert bindings == ["ccust:CA"]
        attrs = s.scalars(text("SELECT entity_key FROM ont_entity_attributes")).all()
        assert attrs == ["ccust:CA"]


def test_kb_fact_product_tags_follows_rep_assignment(seed, as_role, ont_two_lines) -> None:
    t = ont_two_lines["tenant"]
    c_a, c_b = ont_two_lines["c_a"], ont_two_lines["c_b"]
    with as_role(t, "rep-a", "sales") as s:
        r_a = add_record(
            s,
            t,
            "rep-a",
            source="wecom_note",
            content="A线茶品反馈",
            recorded_at="2026-11-25T10:00:00+08:00",
            idempotency_key="fa-1",
        )
        m_a = create_matter(
            s, t, c_a, matter_text="A线茶品反馈", source_record_id=r_a.record_id, created_by="rep-a"
        )
        confirm_matter(s, m_a, confirmed_by="rep-a")
    with as_role(t, "rep-b", "sales") as s:
        r_b = add_record(
            s,
            t,
            "rep-b",
            source="wecom_note",
            content="B线茶品反馈",
            recorded_at="2026-11-25T10:00:00+08:00",
            idempotency_key="fb-1",
        )
        m_b = create_matter(
            s, t, c_b, matter_text="B线茶品反馈", source_record_id=r_b.record_id, created_by="rep-b"
        )
        confirm_matter(s, m_b, confirmed_by="rep-b")

    with seed.session() as s, s.begin():
        facts = s.execute(
            text("SELECT fact_id FROM kb_company_customer_facts WHERE tenant_id = :t"), {"t": t}
        ).scalars().all()
        for fid in facts:
            s.execute(
                text(
                    "INSERT INTO kb_fact_product_tags (tenant_id, fact_id, canonical_sku)"
                    " VALUES (:t, :f, 'TEA-01')"
                ),
                {"t": t, "f": fid},
            )

    with as_role(t, "rep-a", "sales") as s:
        assert s.scalar(text("SELECT count(*) FROM kb_fact_product_tags")) == 1
    with as_role(t, "boss-1", "boss") as s:
        assert s.scalar(text("SELECT count(*) FROM kb_fact_product_tags")) == 2
