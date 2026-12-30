"""WO-24 规则级跨源关系、例外确认、拒绝指纹、唯一载体冲突与旧文本回填测试。"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import text

from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.instance import events_log_path
from shangmao.ontology.event_log import (
    OntologyEvent,
    load_events,
    rebuild_projection,
    record_and_apply,
)
from shangmao.ontology.keys import (
    doc_key,
    doc_line_key,
    party_key,
    settlement_line_key,
)
from shangmao.ontology.links import (
    RuleSpec,
    confirm_instance,
    confirm_rule,
    derive_rule_id,
    discover_candidates,
    preview_rule,
    reject_candidate,
    revoke_rule,
)
from shangmao.ontology.lint import lint_ontology


def _seed_stage2_1000(session, tenant_id: str, log_path: Path) -> None:
    deliveries = []
    delivery_lines = []
    orders = []
    order_lines = []
    settlement_lines = []
    n_docs = 1020
    for i in range(1, n_docs + 1):
        ono = f"SO-{i:04d}"
        dno = f"CK-DEL-{i:04d}"
        orders.append({"doc_no": ono, "business_date": "2026-10-10", "customer_name": "测试终端店"})
        order_lines.append(
            {
                "doc_no": ono,
                "line_no": "1",
                "sku": "SKU-1",
                "trade_unit": "箱",
                "trade_qty": "2",
                "trade_unit_price": "50.00",
                "base_unit": "瓶",
                "base_qty": "24",
            }
        )
        deliveries.append(
            {
                "doc_no": dno,
                "business_date": "2026-10-11",
                "warehouse_name": "主仓",
            }
        )
        delivery_lines.append(
            {
                "doc_no": dno,
                "line_no": "1",
                "sku": "SKU-1",
                "base_qty": "24",
            }
        )
        settlement_lines.append(
            {
                "doc_no": "ST-01" if i <= 600 else "ST-02",
                "line_no": str(i),
                "business_date": "2026-10-15",
                "source_doc_no": f"PF-{dno}",
                "amount": "100.00",
            }
        )

    pkg = StandardPackage(
        tenant_id=tenant_id,
        batch_hash=f"wo24-1000-{tenant_id}",
        data_cutoff_at="2026-10-31T23:59:59+08:00",
        exporter_name="erp-main",
        source_system="erp-main",
        tables={
            "customers": [
                {"external_code": "C1", "name": "测试终端店", "customer_role": "terminal"}
            ],
            "products": [{"sku": "SKU-1", "name": "冰红茶", "base_category": "饮料"}],
            "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
            "sales_orders": orders,
            "sales_order_lines": order_lines,
            "deliveries": deliveries,
            "delivery_lines": delivery_lines,
            "purchase_orders": [
                {"doc_no": "PO-1", "business_date": "2026-10-01", "supplier_name": "青禾饮料厂旧称"}
            ],
            "purchase_order_lines": [
                {
                    "doc_no": "PO-1",
                    "line_no": "1",
                    "sku": "SKU-1",
                    "trade_unit": "箱",
                    "trade_qty": "10",
                    "trade_unit_price": "40.00",
                    "base_unit": "瓶",
                    "base_qty": "120",
                }
            ],
            "settlements": [
                {"doc_no": "ST-01", "business_date": "2026-10-15", "counterparty": "某B2B渠道方"},
                {"doc_no": "ST-02", "business_date": "2026-10-16", "counterparty": "某B2B渠道方"},
            ],
            "settlement_lines": settlement_lines,
            "fee_items": [
                {
                    "doc_no": "FEE-1",
                    "line_no": "1",
                    "business_date": "2026-10-15",
                    "charge_type": "平台佣金",
                    "amount": "200.00",
                    "benefit_ref": "FY-ST-01",
                }
            ],
            "bank_receipts": [
                {"doc_no": "RCP-SPLIT-1", "business_date": "2026-10-20", "amount": "102000.00"}
            ],
        },
    )
    import_package(session, pkg)

    # 预先建一个厂家主体供文本回填匹配
    record_and_apply(
        session,
        log_path,
        OntologyEvent(
            tenant_id=tenant_id,
            event_type="UPSERT_PARTY",
            actor="owner",
            payload={
                "party_key": party_key("manufacturer", "QH"),
                "party_code": "QH",
                "name": "青禾饮料厂",
                "party_kind": "manufacturer",
            },
        ),
    )


def test_rule_level_1000_plus_confirm_revoke_instance_reject_and_rebuild(
    seed, tmp_path: Path
) -> None:
    t = seed.tenant_id
    log = events_log_path(tmp_path)
    with seed.session() as s, s.begin():
        _seed_stage2_1000(s, t, log)

        # 1. discover 聚类发现 PF- 前缀规则（1020 条）、例外回单与未映射供应商文本
        drep = discover_candidates(s, t, role="boss", limit=10)
        pf_cands = [
            c
            for c in drep.rule_candidates
            if c.link_type == "SETTLES_DOCUMENT" and c.rule_spec["strip_prefix"] == "PF-"
        ]
        assert len(pf_cands) == 1
        assert pf_cands[0].matched_count == 1020
        assert len(pf_cands[0].samples) == 10
        assert any(p["raw_text"] == "青禾饮料厂旧称" for p in drep.unmapped_parties)

        # 2. preview-rule 仅看 8 条样本
        spec = RuleSpec.model_validate(pf_cands[0].rule_spec)
        pv = preview_rule(s, t, spec, role="finance", sample_size=8)
        assert pv.matched_count == 1020
        assert len(pv.samples) == 8

        # 3. confirm-rule 批量落库 v1，并保留一条人工确认作为对照
        cres = confirm_rule(
            s,
            log,
            t,
            "rule-settle-pf",
            spec,
            role="finance",
            actor="fin-1",
            evidence="财务对账样本确认",
        )
        assert cres.rule_version == 1
        assert cres.confirmed_count == 1020

        # 添加 1 条手工 FEE_FOR_ENTITY 实例确认（应不受后续 revoke-rule 影响）
        # 同时测试在 ont_settlement_links 里单独插入 1 条 confirmed_by_instance 并校验保留
        inst_lk = confirm_instance(
            s,
            log,
            t,
            "FEE_FOR_ENTITY",
            {
                "fee_doc_no": "FEE-1",
                "fee_line_no": "1",
                "from_fee_key": "doc:fee:erp-main:FEE-1:1",
                "target_type": "settlement",
                "target_key": doc_key("settlement", "erp-main", "ST-01"),
                "target_ref": "ST-01",
            },
            role="finance",
            actor="fin-1",
            evidence="费用单指定结算单",
        )
        assert "ST-01" in inst_lk

        # 4. 银行回单 RCP-SPLIT-1 一笔拆核 ST-01(6000000分) + ST-02(4200000分)
        for st_no, cents in (("ST-01", 6000000), ("ST-02", 4200000)):
            confirm_instance(
                s,
                log,
                t,
                "PAID_BY_RECEIPT",
                {
                    "receipt_doc_no": "RCP-SPLIT-1",
                    "from_receipt_key": "doc:receipt:erp-main:RCP-SPLIT-1",
                    "target_doc_type": "settlement",
                    "target_doc_no": st_no,
                    "target_doc_key": doc_key("settlement", "erp-main", st_no),
                    "allocated_cents": cents,
                },
                role="finance",
                actor="fin-1",
                evidence="银行回单拆核凭证",
            )
        # 唯一载体视图不重复计数：总分摊额正好等于回单总额 10200000 分
        sum_alloc = s.scalar(
            text("SELECT SUM(allocated_cents) FROM v_link_receipt_allocation WHERE tenant_id = :t"),
            {"t": t},
        )
        assert int(sum_alloc or 0) == 10200000

        # 5. revoke-rule 精确撤销 v1，只退回 confirmed_by_rule，确认另增一条人工结算实例不受伤
        revoked = revoke_rule(
            s, log, t, "rule-settle-pf", role="finance", actor="fin-1", reason="测试撤销"
        )
        assert revoked == 1020
        # 人工确认 1 条结算单例外，再重确认 rule-settle-pf v2
        manual_sl = settlement_line_key("erp-main", "ST-01", "1")
        confirm_instance(
            s,
            log,
            t,
            "SETTLES_DOCUMENT",
            {
                "settlement_doc_no": "ST-01",
                "settlement_line_no": "1",
                "from_line_key": manual_sl,
                "to_doc_type": "delivery",
                "to_doc_key": doc_key("delivery", "erp-main", "CK-DEL-0001"),
                "to_doc_no": "CK-DEL-0001",
                "allocated_cents": 10000,
            },
            role="finance",
            actor="fin-1",
            evidence="手工保留例外",
        )
        cres_v2 = confirm_rule(
            s, log, t, "rule-settle-pf", spec, role="finance", actor="fin-1", evidence="v2"
        )
        assert cres_v2.rule_version == 2
        assert cres_v2.confirmed_count == 1019
        # 撤销 v2 后，手工那 1 条仍在 confirmed_by_instance
        revoke_rule(
            s,
            log,
            t,
            "rule-settle-pf",
            role="finance",
            actor="fin-1",
            reason="只撤v2",
            rule_version=2,
        )
        active_cnt = s.scalar(
            text(
                "SELECT COUNT(*) FROM ont_settlement_links"
                " WHERE tenant_id = :t AND status = 'confirmed_by_instance'"
            ),
            {"t": t},
        )
        assert active_cnt == 1

        # 6. reject 写入指纹后，discover 不再复现
        unmapped = discover_candidates(s, t, role="boss", focus="parties").unmapped_parties
        assert any(p["raw_text"] == "青禾饮料厂旧称" for p in unmapped)
        reject_candidate(
            s,
            log,
            t,
            "PARTY_OF",
            "supplier_text:青禾饮料厂旧称",
            "__UNMAPPED__",
            "text_backfill",
            role="boss",
            actor="boss-1",
            reason="无需映射",
        )
        after_rej = discover_candidates(s, t, role="boss", focus="parties").unmapped_parties
        assert all(p["raw_text"] != "青禾饮料厂旧称" for p in after_rej)

        # 7. 回填另一条 counterparty 文本为正式 Party，验证写入 ont_party_links + ont_entity_aliases
        cp_row = next(p for p in after_rej if p["raw_text"] == "某B2B渠道方")
        confirm_instance(
            s,
            log,
            t,
            "PARTY_OF",
            {
                "subject_type": cp_row["subject_type"],
                "subject_key": "某B2B渠道方",
                "party_key": party_key("manufacturer", "QH"),
            },
            role="boss",
            actor="boss-1",
            evidence="渠道别名归并",
        )
        alias_hit = s.scalar(
            text(
                "SELECT COUNT(*) FROM ont_entity_aliases"
                " WHERE tenant_id = :t AND entity_type = 'party' AND alias_text = '某B2B渠道方'"
            ),
            {"t": t},
        )
        assert alias_hit == 1

        # 8. 清库重建 events.jsonl 100% 还原
        evs = load_events(log, tenant_id=t)
        replayed = rebuild_projection(s, t, evs)
        assert replayed == len(evs)
        assert (
            s.scalar(
                text(
                    "SELECT COUNT(*) FROM ont_settlement_links"
                    " WHERE tenant_id = :t AND status = 'confirmed_by_instance'"
                ),
                {"t": t},
            )
            == 1
        )
        assert lint_ontology(s, t, role="boss").ok


def test_coalesce_view_conflict_and_receipt_mismatch_caught_by_lint(seed, tmp_path: Path) -> None:
    t = seed.tenant_id
    log = events_log_path(tmp_path)
    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"conflict-{t}",
                data_cutoff_at="2026-10-31T23:59:59+08:00",
                exporter_name="erp-c",
                source_system="erp-c",
                tables={
                    "customers": [
                        {"external_code": "C1", "name": "店1", "customer_role": "terminal"}
                    ],
                    "products": [{"sku": "SKU-1", "name": "水", "base_category": "饮料"}],
                    "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
                    "sales_orders": [
                        {"doc_no": "SO-1", "business_date": "2026-10-10", "customer_name": "店1"},
                        {"doc_no": "SO-2", "business_date": "2026-10-10", "customer_name": "店1"},
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "SO-1",
                            "line_no": "1",
                            "sku": "SKU-1",
                            "trade_unit": "箱",
                            "trade_qty": "1",
                            "trade_unit_price": "10.00",
                            "base_unit": "瓶",
                            "base_qty": "12",
                        },
                        {
                            "doc_no": "SO-2",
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
                            "doc_no": "DEL-1",
                            "business_date": "2026-10-11",
                            "warehouse_name": "主仓",
                            "sales_order_doc_no": "SO-1",
                        }
                    ],
                    "delivery_lines": [
                        {
                            "doc_no": "DEL-1",
                            "line_no": "1",
                            "sku": "SKU-1",
                            "base_qty": "12",
                            "order_doc_no": "SO-1",
                            "line_trade_qty": "1",
                        }
                    ],
                    "settlements": [
                        {"doc_no": "ST-1", "business_date": "2026-10-15", "counterparty": "A"}
                    ],
                    "settlement_lines": [
                        {
                            "doc_no": "ST-1",
                            "line_no": "1",
                            "business_date": "2026-10-15",
                            "source_doc_no": "DEL-1",
                            "amount": "50.00",
                        }
                    ],
                    "bank_receipts": [
                        {"doc_no": "RCP-1", "business_date": "2026-10-16", "amount": "50.00"}
                    ],
                },
            ),
        )
        # 故意把 DEL-1 补录连接到不同的 SO-2，并给 RCP-1 分摊错误金额 3000 分
        confirm_instance(
            s,
            log,
            t,
            "FULFILLS_ORDER_LINE",
            {
                "source_kind": "delivery_line",
                "from_line_key": doc_line_key("delivery", "erp-c", "DEL-1", "1"),
                "to_order_line_key": doc_line_key("sales_order", "erp-c", "SO-2", "1"),
            },
            role="ops",
            actor="ops-1",
            evidence="制造外键冲突测试",
        )
        confirm_instance(
            s,
            log,
            t,
            "PAID_BY_RECEIPT",
            {
                "receipt_doc_no": "RCP-1",
                "from_receipt_key": "doc:receipt:erp-c:RCP-1",
                "target_doc_type": "settlement",
                "target_doc_no": "ST-1",
                "target_doc_key": doc_key("settlement", "erp-c", "ST-1"),
                "allocated_cents": 3000,
            },
            role="finance",
            actor="fin-1",
            evidence="制造拆核不平测试",
        )
        lrep = lint_ontology(s, t, role="finance")
        assert not lrep.ok
        assert any("v_link_fulfillment" in e for e in lrep.errors)
        assert any("拆核合计" in e for e in lrep.errors)


def test_derive_rule_id_mandatory_evidence_and_quarantine_samples(seed, tmp_path: Path) -> None:
    import pytest

    t = seed.tenant_id
    log = events_log_path(tmp_path)
    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"wo26-q-{t}",
                data_cutoff_at="2026-10-31T23:59:59+08:00",
                exporter_name="erp-q",
                source_system="erp-q",
                tables={
                    "customers": [
                        {"external_code": "C1", "name": "东兴店", "customer_role": "terminal"}
                    ],
                    "products": [{"sku": "SKU-1", "name": "品1", "base_category": "饮料"}],
                    "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
                    "sales_orders": [
                        {
                            "doc_no": "SO-Q1",
                            "business_date": "2026-10-10",
                            "customer_name": "东兴店",
                        }
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "SO-Q1",
                            "line_no": "1",
                            "sku": "NEW-99",
                            "source_sku": "NEW-99",
                            "trade_unit": "箱",
                            "trade_qty": "2",
                            "trade_unit_price": "50.00",
                            "base_unit": "瓶",
                            "base_qty": "24",
                        }
                    ],
                    "deliveries": [
                        {"doc_no": "D-1", "business_date": "2026-10-11", "warehouse_name": "主仓"}
                    ],
                    "delivery_lines": [
                        {"doc_no": "D-1", "line_no": "1", "sku": "SKU-1", "base_qty": "24"}
                    ],
                    "settlements": [
                        {"doc_no": "ST-1", "business_date": "2026-10-12", "counterparty": "平台A"}
                    ],
                    "settlement_lines": [
                        {
                            "doc_no": "ST-1",
                            "line_no": "1",
                            "business_date": "2026-10-12",
                            "source_doc_no": "PF-D-1",
                            "amount": "100.00",
                        }
                    ],
                },
            ),
            quarantine_unresolved=True,
        )

        drep = discover_candidates(s, t, role="boss", limit=5)
        assert len(drep.rule_candidates) == 1
        rc = drep.rule_candidates[0]
        assert rc.suggested_rule_id
        assert rc.suggested_rule_id == derive_rule_id(rc.rule_spec)

        assert len(drep.quarantine_summary) == 1
        q_item = drep.quarantine_summary[0]
        assert q_item["reason_code"] == "UNCONFIRMED_SKU"
        assert len(q_item["rows"]) == 1
        q_row = q_item["rows"][0]
        assert q_row["raw_preview"]["doc_no"] == "SO-Q1"
        assert q_row["raw_preview"]["source_sku"] == "NEW-99"

        with pytest.raises(ValueError, match="业务依据"):
            confirm_rule(
                s, log, t, None, rc.rule_spec, role="finance", actor="fin-1", evidence="  "
            )
        with pytest.raises(ValueError, match="操作人"):
            confirm_rule(
                s, log, t, None, rc.rule_spec, role="finance", actor="", evidence="财务确认"
            )
        cres = confirm_rule(
            s, log, t, None, rc.rule_spec, role="finance", actor="fin-1", evidence="财务确认PF前缀"
        )
        assert cres.rule_id == rc.suggested_rule_id
        assert cres.confirmed_count == 1
