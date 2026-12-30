"""WO-25 原语单维度查询、手算与 metrics/business_facts 对平、商品事实归因闭环测试。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from sqlalchemy import text

from shangmao.finance.fee_ledger import gross_profit_two_cents, upsert_fee_entry
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.instance import events_log_path
from shangmao.knowledge.confirmation import confirm_matter, create_matter
from shangmao.knowledge.order_linker import link_matter_to_orders
from shangmao.knowledge.personal_kb import add_record
from shangmao.llm.verifier import verify_text
from shangmao.ontology.attribution import fact_attribution, tag_fact_products
from shangmao.ontology.event_log import OntologyEvent, record_and_apply
from shangmao.ontology.keys import customer_natural_key, dim_node_key, doc_key, doc_line_key
from shangmao.ontology.links import confirm_instance
from shangmao.ontology.primitives import run_primitive
from shangmao.orchestrator.meeting_fsm import Conclusion
from shangmao.reconcile import business_facts, metrics
from shangmao.security.egress import DataEgressGuard, EgressContext, EgressPolicy


def test_primitives_exact_parity_and_dimension_history(seed, as_role, tmp_path: Path) -> None:
    t = seed.tenant_id
    log = events_log_path(tmp_path)
    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"wo25-prim-{t}",
                data_cutoff_at="2026-10-31T23:59:59+08:00",
                exporter_name="erp-p",
                source_system="erp-p",
                tables={
                    "customers": [
                        {"external_code": "C1", "name": "东区超市", "customer_role": "terminal"},
                        {"external_code": "C2", "name": "西区超市", "customer_role": "terminal"},
                    ],
                    "products": [
                        {
                            "sku": "SKU-1",
                            "name": "绿茶",
                            "base_category": "茶饮",
                            "unit_cost": "2.50",
                        },
                        {
                            "sku": "SKU-2",
                            "name": "矿泉水",
                            "base_category": "饮用水",
                        },
                    ],
                    "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
                    "sales_orders": [
                        {
                            "doc_no": "SO-SEP",
                            "business_date": "2026-09-10",
                            "customer_name": "东区超市",
                        },
                        {
                            "doc_no": "SO-OCT",
                            "business_date": "2026-10-10",
                            "customer_name": "东区超市",
                        },
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "SO-SEP",
                            "line_no": "1",
                            "sku": "SKU-1",
                            "trade_unit": "箱",
                            "trade_qty": "20",
                            "trade_unit_price": "50.00",
                            "base_unit": "瓶",
                            "base_qty": "240",
                        },
                        {
                            "doc_no": "SO-OCT",
                            "line_no": "1",
                            "sku": "SKU-1",
                            "trade_unit": "箱",
                            "trade_qty": "10",
                            "trade_unit_price": "50.00",
                            "base_unit": "瓶",
                            "base_qty": "120",
                            "unit_cost": "2.50",
                        },
                        {
                            "doc_no": "SO-OCT",
                            "line_no": "2",
                            "sku": "SKU-2",
                            "trade_unit": "箱",
                            "trade_qty": "2",
                            "trade_unit_price": "50.00",
                            "base_unit": "瓶",
                            "base_qty": "24",
                        },
                    ],
                    # 1 单多出库 + 多退货
                    "deliveries": [
                        {
                            "doc_no": "D-1",
                            "business_date": "2026-10-11",
                            "warehouse_name": "主仓",
                            "sales_order_doc": "SO-OCT",
                        },
                        {
                            "doc_no": "D-2",
                            "business_date": "2026-10-12",
                            "warehouse_name": "主仓",
                        },
                    ],
                    "delivery_lines": [
                        {
                            "doc_no": "D-1",
                            "line_no": "1",
                            "sku": "SKU-1",
                            "base_qty": "80",
                            "signed_base_qty": "78",
                        },
                        {
                            "doc_no": "D-2",
                            "line_no": "1",
                            "sku": "SKU-1",
                            "base_qty": "40",
                            "signed_base_qty": "40",
                        },
                    ],
                    "returns": [
                        {
                            "doc_no": "R-1",
                            "business_date": "2026-10-13",
                            "customer_name": "东区超市",
                        },
                        {
                            "doc_no": "R-2",
                            "business_date": "2026-10-14",
                            "customer_name": "东区超市",
                        },
                    ],
                    "return_lines": [
                        {
                            "doc_no": "R-1",
                            "line_no": "1",
                            "sku": "SKU-1",
                            "trade_unit": "箱",
                            "trade_qty": "1",
                            "trade_unit_price": "50.00",
                            "base_unit": "瓶",
                            "base_qty": "12",
                            "received_base_qty": "12",
                        },
                        {
                            "doc_no": "R-2",
                            "line_no": "1",
                            "sku": "SKU-1",
                            "trade_unit": "箱",
                            "trade_qty": "1",
                            "trade_unit_price": "50.00",
                            "base_unit": "瓶",
                            "base_qty": "12",
                            "received_base_qty": "12",
                        },
                    ],
                    "inventory_snapshots": [
                        {
                            "snapshot_date": "2026-10-15",
                            "warehouse_name": "主仓",
                            "sku": "SKU-1",
                            "on_hand": "100",
                            "available": "90",
                        },
                        {
                            "snapshot_date": "2026-10-15",
                            "warehouse_name": "主仓",
                            "sku": "SKU-2",
                            "on_hand": "10",
                            "available": "10",
                        },
                    ],
                    "settlements": [
                        {"doc_no": "ST-1", "business_date": "2026-10-15", "counterparty": "平台A"},
                        {"doc_no": "ST-2", "business_date": "2026-10-16", "counterparty": "平台A"},
                    ],
                    "settlement_lines": [
                        {
                            "doc_no": "ST-1",
                            "line_no": "1",
                            "business_date": "2026-10-15",
                            "source_doc_no": "D-1",
                            "amount": "600.00",
                        },
                        {
                            "doc_no": "ST-2",
                            "line_no": "1",
                            "business_date": "2026-10-16",
                            "source_doc_no": "D-2",
                            "amount": "400.00",
                        },
                    ],
                    "fee_items": [
                        {
                            "doc_no": "FEE-1",
                            "line_no": "1",
                            "business_date": "2026-10-15",
                            "charge_type": "促销费",
                            "amount": "10.00",
                            "benefit_ref": "BF-1",
                        },
                        {
                            "doc_no": "FEE-2",
                            "line_no": "1",
                            "business_date": "2026-10-16",
                            "charge_type": "运补",
                            "amount": "5.00",
                            "settlement_doc_no": "ST-2",
                            "sku": "SKU-1",
                        },
                        {
                            "doc_no": "FEE-3",
                            "line_no": "1",
                            "business_date": "2026-10-16",
                            "charge_type": "仓租",
                            "amount": "3.00",
                            "settlement_doc_no": "ST-2",
                        },
                    ],
                    "bank_receipts": [
                        {"doc_no": "RCP-88", "business_date": "2026-10-20", "amount": "1000.00"}
                    ],
                },
            ),
        )
        # D-2 补录履约关联 + FEE-1 关联 ST-1 + RCP-88 一笔拆核两结算单
        confirm_instance(
            s,
            log,
            t,
            "FULFILLS_ORDER_LINE",
            {
                "source_kind": "delivery_line",
                "from_line_key": doc_line_key("delivery", "erp-p", "D-2", "1"),
                "to_order_line_key": doc_line_key("sales_order", "erp-p", "SO-OCT", "1"),
            },
            role="ops",
            actor="ops",
            evidence="补录",
        )
        confirm_instance(
            s,
            log,
            t,
            "FEE_FOR_ENTITY",
            {
                "fee_doc_no": "FEE-1",
                "fee_line_no": "1",
                "from_fee_key": "doc:fee:erp-p:FEE-1:1",
                "target_type": "settlement",
                "target_key": doc_key("settlement", "erp-p", "ST-1"),
                "target_ref": "ST-1",
            },
            role="finance",
            actor="fin",
            evidence="补录",
        )
        for st_no, cents in (("ST-1", 60000), ("ST-2", 40000)):
            confirm_instance(
                s,
                log,
                t,
                "PAID_BY_RECEIPT",
                {
                    "receipt_doc_no": "RCP-88",
                    "from_receipt_key": "doc:receipt:erp-p:RCP-88",
                    "target_doc_type": "settlement",
                    "target_doc_no": st_no,
                    "target_doc_key": doc_key("settlement", "erp-p", st_no),
                    "allocated_cents": cents,
                },
                role="finance",
                actor="fin",
                evidence="一笔拆核两单",
            )

        # 线路首次绑定 -infinity + 2026-10-15 正式调区 + 品牌维度
        nk_c1, _ = customer_natural_key("erp-p", "C1", "东区超市")
        for ev in [
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION",
                actor="ops",
                payload={"dim_key": "route", "name": "线路", "target_entity_type": "customer"},
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION_NODE",
                actor="ops",
                payload={"dim_key": "route", "code": "EAST", "name": "城东线"},
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION_NODE",
                actor="ops",
                payload={"dim_key": "route", "code": "WEST", "name": "城西线"},
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="BIND_DIMENSION",
                actor="ops",
                payload={
                    "entity_type": "customer",
                    "entity_key": nk_c1,
                    "dim_key": "route",
                    "node_key": dim_node_key("route", "EAST"),
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="REASSIGN_DIMENSION",
                actor="ops",
                payload={
                    "entity_type": "customer",
                    "entity_key": nk_c1,
                    "dim_key": "route",
                    "node_key": dim_node_key("route", "WEST"),
                    "valid_from": "2026-10-15",
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION",
                actor="ops",
                payload={"dim_key": "brand", "name": "品牌", "target_entity_type": "product"},
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION_NODE",
                actor="ops",
                payload={"dim_key": "brand", "code": "B1", "name": "青禾系"},
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="BIND_DIMENSION",
                actor="ops",
                payload={
                    "entity_type": "product",
                    "entity_key": "sku:SKU-1",
                    "dim_key": "brand",
                    "node_key": dim_node_key("brand", "B1"),
                },
            ),
        ]:
            record_and_apply(s, log, ev)

        upsert_fee_entry(
            s,
            t,
            "2026-10",
            "青禾厂家",
            "陈列返利",
            confirmed_comp_cents=3000,
            advanced_cents=500,
            evidence_status="complete",
        )
        upsert_fee_entry(
            s,
            t,
            "2026-10",
            "青禾厂家",
            "进货成本冲减",
            cost_offset_cents=800,
            evidence_status="complete",
        )

    # 在真实非超管 rls_session 下验证 7 个原语与 metrics.py / business_facts.py 分毫不差
    with as_role(t, "boss-1", "boss") as rs:
        oct_period = ("2026-10-01", "2026-11-01")
        ns_prim = run_primitive(rs, t, "net_sales_cents", period=oct_period)
        assert ns_prim.total == metrics.net_sales_cents(rs, t, *oct_period) == 50000

        # 维度历史口径 vs 现行口径 + 溯及历史注脚
        ns_hist = run_primitive(
            rs, t, "net_sales_cents", period=oct_period, group_by_dim="route"
        )
        assert [r["node_code"] for r in ns_hist.rows] == ["EAST"]
        assert ns_hist.rows[0]["value"] == 50000
        assert ns_hist.disclosure is not None
        assert "首次配置溯及历史" in ns_hist.disclosure.caliber_note

        ns_cur = run_primitive(
            rs,
            t,
            "net_sales_cents",
            period=oct_period,
            group_by_dim="route",
            dimension_as_of="current",
            as_of_date="2026-10-20",
        )
        assert [r["node_code"] for r in ns_cur.rows] == ["WEST"]
        assert ns_cur.rows[0]["value"] == 50000

        # 毛利一 + 毛利二（无原单成本的退货单列，GP2 = 20000 + 3000 - 500）
        gp1_prim = run_primitive(rs, t, "gross_profit_one_cents", period=oct_period)
        m_gp1, m_miss_cnt, m_miss_rev = metrics.gross_profit_one_cents(rs, t, *oct_period)
        assert gp1_prim.total == m_gp1 == 20000
        assert gp1_prim.extra_metrics["missing_cost_rows"] == m_miss_cnt == 3
        assert gp1_prim.extra_metrics["missing_cost_revenue_cents"] == m_miss_rev == 0

        gp2, offset = gross_profit_two_cents(rs, t, "2026-10", int(gp1_prim.total or 0))
        assert gp2 == 22500
        assert offset == 800

        # 库存金额
        inv_prim = run_primitive(rs, t, "inventory_value_cents")
        m_inv, m_inv_miss = metrics.inventory_value_cents(rs, t)
        assert inv_prim.total == m_inv == 25000
        assert inv_prim.extra_metrics["missing_cost_skus"] == m_inv_miss == 1

        # 订/发/签/净发（含 D-2 通过 ont_fulfillment_links 解析到 城东线 EAST；
        # 10 月范围内 SKU-1 全量订单已被 D-1+D-2 覆盖；跨 9 月未出库订单查询时全量实发待核）
        assert run_primitive(
            rs, t, "ordered_base_qty", period=oct_period, entity_filter="SKU-1"
        ).total == business_facts.ordered_base_qty(rs, "SKU-1", period=oct_period) == Decimal("120")
        ship_east = run_primitive(
            rs,
            t,
            "shipped_base_qty",
            period=oct_period,
            group_by_dim="route",
            filter_dim_node="EAST",
            entity_filter="SKU-1",
        )
        assert ship_east.total == Decimal("120")
        assert (
            run_primitive(
                rs, t, "shipped_base_qty", entity_filter="SKU-1"
            ).total
            is None
        )
        assert run_primitive(
            rs, t, "signed_base_qty", entity_filter="SKU-1"
        ).total == business_facts.signed_base_qty(rs, "SKU-1") == Decimal("118")
        assert run_primitive(
            rs, t, "net_shipped_base_qty", period=oct_period, entity_filter="SKU-1"
        ).total == business_facts.net_shipped_base_qty(
            rs, "SKU-1", period=oct_period
        ) == Decimal("96")

        # settlement_evidence 通过唯一载体视图汇总拆核回单与规则费用，不重复计数
        se = business_facts.settlement_evidence(rs, "")
        by_doc = {r["doc_no"]: r for r in se}
        assert by_doc["ST-1"]["fees"] == 1000
        assert by_doc["ST-1"]["bank"] == 60000
        assert by_doc["ST-2"]["fees"] == 800
        assert by_doc["ST-2"]["bank"] == 40000


def test_product_fact_attribution_rls_and_verifier(seed, as_role) -> None:
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"attr-{t}",
                data_cutoff_at="2026-10-31T23:59:59+08:00",
                exporter_name="erp-a",
                source_system="erp-a",
                tables={
                    "customers": [
                        {"external_code": "A1", "name": "A区小店", "customer_role": "terminal"},
                        {"external_code": "B1", "name": "B区小店", "customer_role": "terminal"},
                    ],
                    "products": [{"sku": "TEA-1", "name": "冰红茶", "base_category": "饮料"}],
                    "sales_orders": [
                        {
                            "doc_no": "S-09",
                            "business_date": "2026-09-10",
                            "customer_name": "A区小店",
                        },
                        {
                            "doc_no": "S-10",
                            "business_date": "2026-10-10",
                            "customer_name": "A区小店",
                        },
                        {
                            "doc_no": "S-B10",
                            "business_date": "2026-10-11",
                            "customer_name": "B区小店",
                        },
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "S-09",
                            "sku": "TEA-1",
                            "trade_unit": "箱",
                            "trade_qty": "10",
                            "trade_unit_price": "50.00",
                            "base_unit": "瓶",
                            "base_qty": "120",
                        },
                        {
                            "doc_no": "S-10",
                            "sku": "TEA-1",
                            "trade_unit": "箱",
                            "trade_qty": "4",
                            "trade_unit_price": "50.00",
                            "base_unit": "瓶",
                            "base_qty": "48",
                        },
                        {
                            "doc_no": "S-B10",
                            "sku": "TEA-1",
                            "trade_unit": "箱",
                            "trade_qty": "6",
                            "trade_unit_price": "50.00",
                            "base_unit": "瓶",
                            "base_qty": "72",
                        },
                    ],
                    "returns": [],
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

    # 1. 无确认事实时严格停判 INSUFFICIENT_EVIDENCE
    with as_role(t, "boss-1", "boss") as s:
        res0 = fact_attribution(
            s, t, ("2026-10-01", "2026-11-01"), ("2026-09-01", "2026-10-01"), sku="TEA-1"
        )
        assert res0.conclusion == Conclusion.INSUFFICIENT_EVIDENCE
        assert res0.verified_facts == []
        assert res0.unverified_causes
        assert verify_text(res0.summary_text, [res0.to_dict()]).ok

    # 2. rep-a 与 rep-b 各自确认现场事实并打上商品 TEA-1 标签
    with as_role(t, "rep-a", "sales") as s:
        rec_a = add_record(
            s,
            t,
            "rep-a",
            source="wecom_note",
            content="A区小店冷柜故障减量S-10",
            recorded_at="2026-10-12T09:00:00+08:00",
            idempotency_key="attr-a",
        )
        matter_txt_a = "A区小店冷柜故障减量 冰红茶 S-10 手机号13800138000"
        m_a = create_matter(
            s,
            t,
            int(c_a),
            matter_text=matter_txt_a,
            source_record_id=rec_a.record_id,
            created_by="rep-a",
        )
        f_a = confirm_matter(s, m_a, confirmed_by="rep-a")

    with as_role(t, "rep-b", "sales") as s:
        rec_b = add_record(
            s,
            t,
            "rep-b",
            source="wecom_note",
            content="B区小店压货待消化",
            recorded_at="2026-10-12T09:30:00+08:00",
            idempotency_key="attr-b",
        )
        m_b = create_matter(
            s,
            t,
            int(c_b),
            matter_text="B区小店压货待消化",
            source_record_id=rec_b.record_id,
            created_by="rep-b",
        )
        f_b = confirm_matter(s, m_b, confirmed_by="rep-b")

    with seed.session() as s, s.begin():
        link_matter_to_orders(
            s,
            t,
            m_a,
            matter_txt_a,
            int(c_a),
            matter_date=date(2026, 10, 12),
        )
        assert tag_fact_products(s, t, f_a, ["TEA-1"]) == 1
        assert tag_fact_products(s, t, f_b, ["TEA-1"]) == 1
        s.execute(text(
            "UPDATE kb_customer_matters SET confirmed_at = '2026-10-12T10:00:00+08:00'"
            " WHERE tenant_id = :t"
        ), {"t": t})
        s.execute(text(
            "INSERT INTO sync_batch_coverage (tenant_id, batch_id, domain, business_date, status)"
            " SELECT :t, (SELECT MIN(batch_id) FROM sync_batches WHERE tenant_id=:t),"
            " 'sales_lines', d, 'complete'"
            " FROM generate_series(date '2026-09-01', date '2026-10-31', '1 day') d"
        ), {"t": t})

    # 3. rep-a 仅可见自己的事实和自己片区净销售；且出网守门剥除手机号
    with as_role(t, "rep-a", "sales") as s:
        rep_res = fact_attribution(
            s, t, ("2026-10-01", "2026-11-01"), ("2026-09-01", "2026-10-01"), sku="TEA-1"
        )
        assert rep_res.conclusion == Conclusion.PENDING_DECISION
        assert rep_res.current_cents == 20000
        assert rep_res.baseline_cents == 50000
        assert len(rep_res.verified_facts) == 1
        assert rep_res.verified_facts[0]["customer_name"] == "A区小店"
        assert rep_res.verified_facts[0]["order_docs"] == ["S-10"]
        assert verify_text(rep_res.summary_text, [rep_res.to_dict()]).ok
        guard = DataEgressGuard(EgressPolicy.load(Path("/nonexistent/egress.yaml")))
        eg = guard.filter(rep_res.to_dict(), EgressContext.LLM)
        assert "13800138000" not in str(eg.payload)
        assert "138****" in str(eg.payload)

        for kwargs in ({"category": "其他"}, {"as_of_date": "2026-10-11"}):
            assert not fact_attribution(
                s, t, ("2026-10-01", "2026-11-01"), ("2026-09-01", "2026-10-01"), **kwargs
            ).verified_facts
