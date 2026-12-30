"""WO-24 新增关系表、唯一载体视图与规则管理命令权限渗透测试。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.instance import events_log_path
from shangmao.ontology.event_log import OntologyEvent, record_and_apply
from shangmao.ontology.keys import customer_natural_key, doc_line_key, party_key
from shangmao.ontology.links import (
    RuleSpec,
    confirm_instance,
    confirm_rule,
    discover_candidates,
    preview_rule,
    reject_candidate,
    revoke_rule,
)

pytestmark = pytest.mark.contract


def test_stage2_security_redlines_and_sales_isolation(seed, as_role, tmp_path: Path) -> None:
    t = seed.tenant_id
    log = events_log_path(tmp_path)
    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"sec-{t}",
                data_cutoff_at="2026-10-31T23:59:59+08:00",
                exporter_name="erp-s",
                source_system="erp-s",
                tables={
                    "customers": [
                        {"external_code": "A1", "name": "A线客户", "customer_role": "terminal"},
                        {"external_code": "B1", "name": "B线客户", "customer_role": "terminal"},
                    ],
                    "products": [{"sku": "SKU-1", "name": "品1", "base_category": "饮料"}],
                    "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
                    "sales_orders": [
                        {
                            "doc_no": "SO-A",
                            "business_date": "2026-10-10",
                            "customer_name": "A线客户",
                        },
                        {
                            "doc_no": "SO-B",
                            "business_date": "2026-10-10",
                            "customer_name": "B线客户",
                        },
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "SO-A",
                            "line_no": "1",
                            "sku": "SKU-1",
                            "trade_unit": "箱",
                            "trade_qty": "1",
                            "trade_unit_price": "10.00",
                            "base_unit": "瓶",
                            "base_qty": "12",
                        },
                        {
                            "doc_no": "SO-B",
                            "line_no": "1",
                            "sku": "SKU-1",
                            "trade_unit": "箱",
                            "trade_qty": "1",
                            "trade_unit_price": "10.00",
                            "base_unit": "瓶",
                            "base_qty": "12",
                        },
                    ],
                    "deliveries": [
                        {
                            "doc_no": "D-A",
                            "business_date": "2026-10-11",
                            "warehouse_name": "主仓",
                            "sales_order_doc": "SO-A",
                        },
                        {
                            "doc_no": "D-B",
                            "business_date": "2026-10-11",
                            "warehouse_name": "主仓",
                            "sales_order_doc": "SO-B",
                        },
                    ],
                    "delivery_lines": [
                        {"doc_no": "D-A", "line_no": "1", "sku": "SKU-1", "base_qty": "12"},
                        {"doc_no": "D-B", "line_no": "1", "sku": "SKU-1", "base_qty": "12"},
                    ],
                    "settlements": [
                        {"doc_no": "ST-1", "business_date": "2026-10-15", "counterparty": "渠道"}
                    ],
                    "settlement_lines": [
                        {
                            "doc_no": "ST-1",
                            "line_no": "1",
                            "business_date": "2026-10-15",
                            "source_doc_no": "D-A",
                            "amount": "120.00",
                        }
                    ],
                },
            ),
        )
        c_a = s.scalar(
            text(
                "SELECT customer_id FROM std_customers"
                " WHERE tenant_id = :t AND external_code = 'A1'"
            ),
            {"t": t},
        )
        c_b = s.scalar(
            text(
                "SELECT customer_id FROM std_customers"
                " WHERE tenant_id = :t AND external_code = 'B1'"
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
        record_and_apply(
            s,
            log,
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_PARTY",
                actor="boss",
                payload={
                    "party_key": party_key("manufacturer", "M1"),
                    "party_code": "M1",
                    "name": "厂1",
                    "party_kind": "manufacturer",
                },
            ),
        )
        # 写入 A 线与 B 线履约补录、商品 vs 结算主体、外部客户映射
        confirm_instance(
            s,
            log,
            t,
            "FULFILLS_ORDER_LINE",
            {
                "source_kind": "delivery_line",
                "from_line_key": doc_line_key("delivery", "erp-s", "D-A", "1"),
                "to_order_line_key": doc_line_key("sales_order", "erp-s", "SO-A", "1"),
            },
            role="ops",
            actor="ops",
            evidence="test",
        )
        confirm_instance(
            s,
            log,
            t,
            "FULFILLS_ORDER_LINE",
            {
                "source_kind": "delivery_line",
                "from_line_key": doc_line_key("delivery", "erp-s", "D-B", "1"),
                "to_order_line_key": doc_line_key("sales_order", "erp-s", "SO-B", "1"),
            },
            role="ops",
            actor="ops",
            evidence="test",
        )
        confirm_instance(
            s,
            log,
            t,
            "PARTY_OF",
            {
                "subject_type": "product",
                "subject_key": "sku:SKU-1",
                "party_key": party_key("manufacturer", "M1"),
            },
            role="ops",
            actor="ops",
            evidence="test",
        )
        confirm_instance(
            s,
            log,
            t,
            "PARTY_OF",
            {
                "subject_type": "counterparty_text",
                "subject_key": "渠道",
                "party_key": party_key("manufacturer", "M1"),
            },
            role="finance",
            actor="fin",
            evidence="test",
        )
        nk_a, _ = customer_natural_key("erp-s", "A1", "A线客户")
        nk_b, _ = customer_natural_key("erp-s", "B1", "B线客户")
        confirm_instance(
            s,
            log,
            t,
            "EXTERNAL_ID_OF",
            {
                "entity_type": "customer",
                "entity_key": nk_a,
                "external_system": "tmall",
                "external_id": "EXT-A",
            },
            role="ops",
            actor="ops",
            evidence="test",
        )
        confirm_instance(
            s,
            log,
            t,
            "EXTERNAL_ID_OF",
            {
                "entity_type": "customer",
                "entity_key": nk_b,
                "external_system": "tmall",
                "external_id": "EXT-B",
            },
            role="ops",
            actor="ops",
            evidence="test",
        )

    # 1. 零物化视图 + 所有 4 张 v_* 视图强制 security_invoker=true
    with seed.session() as s:
        matviews = s.execute(
            text("SELECT matviewname FROM pg_matviews WHERE schemaname = 'public'")
        ).all()
        assert matviews == []
        v_rows = s.execute(
            text(
                "SELECT c.relname, c.reloptions FROM pg_class c"
                " JOIN pg_namespace n ON n.oid = c.relnamespace"
                " WHERE n.nspname = 'public' AND c.relkind = 'v' AND c.relname LIKE 'v_%'"
                " ORDER BY c.relname"
            )
        ).all()
        assert [r[0] for r in v_rows] == [
            "v_canonical_customers",
            "v_link_fee_attribution",
            "v_link_fulfillment",
            "v_link_receipt_allocation",
        ]
        for _vname, opts in v_rows:
            assert opts is not None
            assert "security_invoker=true" in opts

    # 2. smb_sales 拒读敏感规则、拒绝指纹、结算/费用/回单表及视图
    for blocked in (
        "ont_link_rules",
        "ont_rejected_candidates",
        "ont_settlement_links",
        "ont_fee_links",
        "ont_receipt_links",
        "v_link_fee_attribution",
        "v_link_receipt_allocation",
    ):
        with as_role(t, "rep-a", "sales") as s, pytest.raises(ProgrammingError):
            s.execute(text(f"SELECT COUNT(*) FROM {blocked}")).scalar()

    # 3. smb_sales 在 ont_party_links 只见商品->厂家映射；在 fulfillment / external_id 只见 A 线
    with as_role(t, "rep-a", "sales") as s:
        party_subjs = s.scalars(text("SELECT subject_type FROM ont_party_links")).all()
        assert party_subjs == ["product"]
        fulfill_table = s.scalars(
            text("SELECT to_order_line_key FROM ont_fulfillment_links")
        ).all()
        assert fulfill_table == [doc_line_key("sales_order", "erp-s", "SO-A", "1")]
        fulfill_docs = s.scalars(
            text(
                "SELECT DISTINCT source_doc_no FROM v_link_fulfillment"
                " WHERE resolved_order_line_id IS NOT NULL"
            )
        ).all()
        assert fulfill_docs == ["D-A"]
        ext_ids = s.scalars(text("SELECT external_id FROM ont_external_id_links")).all()
        assert ext_ids == ["EXT-A"]

    # 4. sales 角色调用 Python API 与 CLI 建图管理命令一律被拒
    with as_role(t, "rep-a", "sales") as s:
        exact_spec = RuleSpec(link_type="SETTLES_DOCUMENT", matcher_kind="exact_doc_no")
        with pytest.raises(PermissionError):
            discover_candidates(s, t, role="sales")
        with pytest.raises(PermissionError):
            preview_rule(s, t, exact_spec, role="sales")
        with pytest.raises(PermissionError):
            confirm_rule(s, log, t, "r1", exact_spec, role="sales", actor="rep-a", evidence="x")
        with pytest.raises(PermissionError):
            revoke_rule(s, log, t, "r1", role="sales", actor="rep-a", reason="x")
        with pytest.raises(PermissionError):
            confirm_instance(s, log, t, "PARTY_OF", {}, role="sales", actor="rep-a", evidence="x")
        with pytest.raises(PermissionError):
            reject_candidate(
                s, log, t, "PARTY_OF", "a", "b", "c", role="sales", actor="rep-a", reason="x"
            )

    for subcmd in ("discover",):
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "shangmao.cli",
                "--config-dir",
                str(tmp_path),
                "ontology",
                subcmd,
                "--tenant",
                t,
                "--role",
                "sales",
            ],
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 2
        assert "仅限管理岗" in proc.stderr
