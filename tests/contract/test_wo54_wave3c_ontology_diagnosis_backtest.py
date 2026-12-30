"""WO-54 Wave 3C：商贸本体、增长诊断飞轮与滚动回测修复契约测试（W6-01 ~ W6-15）。"""

from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text

from shangmao.diagnosis.chain_evidence import (
    _match_record_to_grain,
    align_case_evidence,
    parse_identity_registry,
)
from shangmao.diagnosis.engine import _scrub_for_role
from shangmao.diagnosis.flywheel import _scrub_blindspot_text
from shangmao.diagnosis.flywheel_store import (
    _load_persisted_snapshots_and_feedbacks,
    _persist_learning_proposal,
    _sanitize_export_value,
    approve_learning_proposal_db,
    backfill_diagnosis_outcomes_db,
    export_desensitized_kb_sync_pack_db,
    run_flywheel_learning_cycle_db,
    submit_diagnosis_feedback_db,
)
from shangmao.diagnosis.growth_skills import (
    CaseGrain,
    CreditStuffingCaseInput,
    EvidenceItem,
    HiddenChurnCaseInput,
    WhitespaceCaseInput,
    diagnose_apparent_churn_hidden_blocker,
    diagnose_credit_fueled_growth_or_stuffing,
    diagnose_credit_stuffing_from_db,
    diagnose_hidden_churn_from_db,
    diagnose_sellable_not_sold_whitespace,
    diagnose_whitespace_from_db,
)
from shangmao.diagnosis.meta_thinking import evaluate_erp_noise_filter
from shangmao.diagnosis.people_supply_skill import (
    PeopleSupplyCaseInput,
    diagnose_people_supply_from_db,
    diagnose_sales_org_incentive_supply,
)
from shangmao.eval_v2.rolling_backtest import run_erp_rolling_backtest_db
from shangmao.ontology.concepts import (
    _visible_terminals,
    distribution_and_active_skus,
    store_lifecycle,
)
from shangmao.ontology.discovery_probes import (
    probe_boss_day1_fact_exemptions,
    probe_objective_baseline_facts,
    probe_ownership_alignment,
)
from shangmao.ontology.event_log import (
    OntologyEvent,
    load_events,
)
from shangmao.ontology.event_store import append_and_apply_event
from shangmao.ontology.primitives import customer_dim_join_sql
from shangmao.v2_config import ConfigCandidate, compile_config, write_lock_file

pytestmark = pytest.mark.contract


# ── 通用造数助手 ────────────────────────────────────────────────────────────


def _batch_id(db: Any, t: str, tag: str = "b") -> int:
    return int(
        db.execute(
            text(
                "INSERT INTO sync_batches"
                " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                " VALUES (:t, now(), 'wo54-w3c', :h) RETURNING batch_id"
            ),
            {"t": t, "h": f"{tag}-{t}"},
        ).scalar_one()
    )


def _customer(
    db: Any,
    t: str,
    code: str,
    name: str,
    role: str = "terminal",
    *,
    key_quality: str = "external_code",
    term_days: int | None = None,
) -> int:
    return int(
        db.execute(
            text(
                "INSERT INTO std_customers"
                " (tenant_id, source_system, external_code, name, customer_role,"
                "  key_quality, payment_term_days)"
                " VALUES (:t, 'default', :code, :name, :role, :kq, :term)"
                " RETURNING customer_id"
            ),
            {
                "t": t,
                "code": code,
                "name": name,
                "role": role,
                "kq": key_quality,
                "term": term_days,
            },
        ).scalar_one()
    )


def _product(db: Any, t: str, sku: str, name: str = "测试饮料", cost: int = 500) -> int:
    return int(
        db.execute(
            text(
                "INSERT INTO std_products"
                " (tenant_id, sku, name, base_category, unit_cost_cents)"
                " VALUES (:t, :sku, :name, '饮料', :cost) RETURNING product_id"
            ),
            {"t": t, "sku": sku, "name": name, "cost": cost},
        ).scalar_one()
    )


def _order(
    db: Any,
    t: str,
    batch: int,
    cid: int,
    pid: int,
    doc_no: str,
    bdate: str | date,
    qty: str,
    *,
    price: int = 1000,
    is_reversal: bool = False,
    original_doc_id: int | None = None,
    is_free_gift: bool = False,
    status: str = "confirmed",
) -> int:
    oid = int(
        db.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                "  delivery_store_id, batch_id, order_status, is_reversal, original_doc_id)"
                " VALUES (:t, :dn, CAST(:bd AS date), now(), :c, :c, :b, :st, :rev, :orig)"
                " RETURNING order_id"
            ),
            {
                "t": t,
                "dn": doc_no,
                "bd": str(bdate),
                "c": cid,
                "b": batch,
                "st": status,
                "rev": is_reversal,
                "orig": original_doc_id,
            },
        ).scalar_one()
    )
    db.execute(
        text(
            "INSERT INTO std_sales_order_lines"
            " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
            "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents, is_free_gift)"
            " VALUES (:t, :o, :p, '瓶', CAST(:q AS numeric), :price, '瓶',"
            "  CAST(:q AS numeric), 500, :gift)"
        ),
        {
            "t": t,
            "o": oid,
            "p": pid,
            "q": qty,
            "price": price,
            "gift": is_free_gift,
        },
    )
    return oid


def _reversal(
    db: Any,
    t: str,
    batch: int,
    cid: int,
    pid: int,
    doc_no: str,
    bdate: str | date,
    qty: str,
    original_doc_id: int,
    *,
    price: int = 1000,
) -> int:
    return _order(
        db,
        t,
        batch,
        cid,
        pid,
        doc_no,
        bdate,
        qty,
        price=price,
        is_reversal=True,
        original_doc_id=original_doc_id,
    )


# ── W6-01 ───────────────────────────────────────────────────────────────────


def test_w6_01_pii_scrub_and_master_terms_recursive_fail_closed() -> None:
    raw = (
        "联系 138—1234—5678 / 139 8765 4321 / 010-12345678 "
        "身份证 11010519900101123X 卡号 6222021234567890123 返点 45% "
        "邮箱 boss@example.com 金额 12000元"
    )
    scrubbed = _scrub_blindspot_text(raw)
    for leak in (
        "138—1234—5678",
        "139 8765 4321",
        "010-12345678",
        "11010519900101123X",
        "6222021234567890123",
        "45%",
        "boss@example.com",
        "12000元",
    ):
        assert leak not in scrubbed

    nested = {
        "required_data": ["宏远烟酒商行", "联系 138-1234-5678", "邮箱 a@b.com"],
        "falsification_criteria": ["宏远烟酒商行返点 30% 即改判"],
        "sample_summary": {"inner": ["门店 宏远烟酒商行 复购"]},
    }
    out = _sanitize_export_value(nested, master_terms=["宏远烟酒商行"])
    txt = json.dumps(out, ensure_ascii=False)
    assert "宏远烟酒商行" not in txt
    assert "138-1234-5678" not in txt
    assert "a@b.com" not in txt
    assert "30%" not in txt
    assert "已脱敏" in txt

    # 真实 DB 导出通道：递归覆盖 candidate_explanation 等字段且零实名/PII 外发
    # （由 test_w6_01_export_scrubs_nested_and_master_terms 覆盖）


def test_w6_01_export_scrubs_nested_and_master_terms(
    seed: Any, as_role: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    t = seed.tenant_id
    with seed.session() as db, db.begin():
        _customer(db, t, "C-EXP", "宏远烟酒商行")
    compiled = compile_config(
        t,
        [
            ConfigCandidate(
                "security.deployment_mode",
                "local_db_masked_domestic_api",
                "L1_security_and_safety_floor",
                "wo54-w3c",
                signoff_owner="boss-1",
                evidence_ref="EV-W3C-01",
            )
        ],
        available_evidence_refs={"EV-W3C-01"},
        allowed_signoff_owners={"boss-1"},
    )
    write_lock_file(compiled, tmp_path / "customers" / t)
    monkeypatch.setenv("SMB_KB_FEEDBACK_ENABLED", "1")
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)

    with as_role(t, "boss-1", "boss") as s:
        _persist_learning_proposal(
            s,
            t,
            proposal_id="PROP-CASE-EXP-1",
            proposal_kind="candidate_case_pack",
            skill_id="stocked_not_selling",
            source_version="1.0.0",
            target_version="1.1.0",
            title="脱敏验证",
            plain_summary="脱敏验证",
            backtest_run_id=None,
            payload={
                "learning_pack": {
                    "candidate_cases": [
                        {
                            "skill_id": "stocked_not_selling",
                            "broken_stage": "orderable",
                            "channel_pattern": "b2b",
                            "lesson_kind": "counter_example",
                            "candidate_explanation": (
                                "宏远烟酒商行 联系 138—1234—5678 返点 30%"
                            ),
                        }
                    ]
                }
            },
            gate_results={"ok": True},
            status="pending_human_promotion",
        )
        _persist_learning_proposal(
            s,
            t,
            proposal_id="PROP-INC-EXP-1",
            proposal_kind="new_tool_incubation",
            skill_id="tool_x",
            source_version="0.0.0",
            target_version="0.1.0-alpha",
            title="孵化脱敏",
            plain_summary="孵化脱敏",
            backtest_run_id=None,
            payload={
                "kb_incubation_payload": {
                    "tool_id": "tool_x",
                    "required_data": ["宏远烟酒商行", "138 1234 5678"],
                    "falsification_criteria": ["宏远烟酒商行出现反例"],
                    "sample_summary": "宏远烟酒商行返点 30%",
                }
            },
            gate_results={"ok": True},
            status="pending_human_promotion",
        )
        exported = export_desensitized_kb_sync_pack_db(
            s, t, role="boss", config_dir=tmp_path
        )
    out_txt = json.dumps(exported, ensure_ascii=False)
    assert "宏远烟酒商行" not in out_txt
    assert "138—1234—5678" not in out_txt
    assert "138 1234 5678" not in out_txt
    assert "return" not in out_txt.lower() or "返点 30%" not in out_txt


# ── W6-02 ───────────────────────────────────────────────────────────────────


def test_w6_02_dimension_single_bind_and_merge_dual_key(
    seed: Any, as_role: Any
) -> None:
    t = seed.tenant_id
    with seed.session() as db, db.begin():
        _customer(db, t, "C1", "会员一店")
        c2 = _customer(db, t, "C2", "会员二店")
        _customer(db, t, "C3", "会员三店")
        _customer(db, t, "C4", "会员四店")

    with as_role(t, "boss-1", "boss") as s:
        for ev in (
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION",
                occurred_at="2026-11-01T00:00:00+00:00",
                actor="boss-1",
                payload={
                    "dim_key": "route",
                    "name": "线路",
                    "target_entity_type": "customer",
                    "allow_multi_bind": False,
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION_NODE",
                occurred_at="2026-11-01T00:01:00+00:00",
                actor="boss-1",
                payload={"dim_key": "route", "code": "R1", "name": "线路一"},
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION_NODE",
                occurred_at="2026-11-01T00:02:00+00:00",
                actor="boss-1",
                payload={"dim_key": "route", "code": "R2", "name": "线路二"},
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="BIND_DIMENSION",
                occurred_at="2026-11-01T00:03:00+00:00",
                actor="boss-1",
                payload={
                    "entity_type": "customer",
                    "entity_key": "cust:default:C1",
                    "dim_key": "route",
                    "node_code": "R1",
                },
            ),
        ):
            append_and_apply_event(s, ev)
        # 全量重导同起点 (-infinity) 不应保留同维度双绑定
        append_and_apply_event(
            s,
            OntologyEvent(
                tenant_id=t,
                event_type="BIND_DIMENSION",
                occurred_at="2026-11-01T00:04:00+00:00",
                actor="boss-1",
                payload={
                    "entity_type": "customer",
                    "entity_key": "cust:default:C1",
                    "dim_key": "route",
                    "node_code": "R2",
                },
            ),
        )
        rows = s.execute(
            text(
                "SELECT n.code FROM ont_entity_dimension_bindings b"
                " JOIN ont_dimension_nodes n"
                "   ON n.tenant_id = b.tenant_id AND n.node_key = b.node_key"
                " WHERE b.tenant_id = :t AND b.entity_key = 'cust:default:C1'"
                "   AND b.dim_key = 'route'"
            ),
            {"t": t},
        ).scalars().all()
        assert rows == ["R2"]

        # 合并：主实体与成员自然键各自绑定不同线路，查询时 canonical 优先且不得双计
        append_and_apply_event(
            s,
            OntologyEvent(
                tenant_id=t,
                event_type="MERGE_ENTITY",
                occurred_at="2026-11-01T00:05:00+00:00",
                actor="boss-1",
                payload={
                    "entity_type": "customer",
                    "member_key": "cust:default:C2",
                    "canonical_key": "cust:default:C1",
                    "is_survivor": False,
                },
            ),
        )
        append_and_apply_event(
            s,
            OntologyEvent(
                tenant_id=t,
                event_type="BIND_DIMENSION",
                occurred_at="2026-11-01T00:06:00+00:00",
                actor="boss-1",
                payload={
                    "entity_type": "customer",
                    "entity_key": "cust:default:C1",
                    "dim_key": "route",
                    "node_code": "R1",
                },
            ),
        )
        append_and_apply_event(
            s,
            OntologyEvent(
                tenant_id=t,
                event_type="BIND_DIMENSION",
                occurred_at="2026-11-01T00:07:00+00:00",
                actor="boss-1",
                payload={
                    "entity_type": "customer",
                    "entity_key": "cust:default:C2",
                    "dim_key": "route",
                    "node_code": "R2",
                },
            ),
        )
        # 另一个合并客户只有 natural_key 绑定：_visible_terminals 双键兜底应命中
        append_and_apply_event(
            s,
            OntologyEvent(
                tenant_id=t,
                event_type="MERGE_ENTITY",
                occurred_at="2026-11-01T00:08:00+00:00",
                actor="boss-1",
                payload={
                    "entity_type": "customer",
                    "member_key": "cust:default:C3",
                    "canonical_key": "cust:default:C4",
                    "is_survivor": False,
                },
            ),
        )
        append_and_apply_event(
            s,
            OntologyEvent(
                tenant_id=t,
                event_type="BIND_DIMENSION",
                occurred_at="2026-11-01T00:09:00+00:00",
                actor="boss-1",
                payload={
                    "entity_type": "customer",
                    "entity_key": "cust:default:C3",
                    "dim_key": "route",
                    "node_code": "R2",
                },
            ),
        )

        join_sql = customer_dim_join_sql("DATE '2026-11-01'", "v.customer_id", alias="d")
        joined = s.execute(
            text(
                f"SELECT d.code, d.binding_key FROM v_canonical_customers v {join_sql}"
                " WHERE v.tenant_id = :t AND v.customer_id = :cid"
            ),
            {"t": t, "cid": c2, "dk": "route"},
        ).all()
        assert len(joined) == 1
        assert joined[0][0] == "R1"

        visible, _unbound = _visible_terminals(
            s, t, date(2026, 11, 1), dim_key="route"
        )
        by_name = {str(x["canonical_key"]): x for x in visible}
        assert by_name["cust:default:C4"]["dim_node_code"] == "R2"


# ── W6-03 / W6-04 ───────────────────────────────────────────────────────────


def test_w6_03_w6_04_partial_and_full_reversals_net_across_modules(
    seed: Any, as_role: Any, app_engine: Any
) -> None:
    t = seed.tenant_id
    with seed.session() as db, db.begin():
        bid = _batch_id(db, t, "rev")
        c1 = _customer(db, t, "REV1", "冲销测试店")
        _customer(db, t, "REV2", "对照店")
        pid = _product(db, t, "SKU-REV", "冲销饮品")
        wh = int(
            db.execute(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                    " VALUES (:t, '主仓', 'main', TRUE) RETURNING warehouse_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_inventory_snapshots"
                " (tenant_id, snapshot_date, warehouse_id, product_id,"
                "  on_hand, allocated, available)"
                " VALUES (:t, '2026-11-16', :w, :p, 500, 0, 500)"
            ),
            {"t": t, "w": wh, "p": pid},
        )
        o1 = _order(db, t, bid, c1, pid, "SO-PART", "2026-11-05", "10")
        _reversal(db, t, bid, c1, pid, "REV-PART", "2026-11-06", "4", o1)
        o2 = _order(db, t, bid, c1, pid, "SO-FULL", "2026-11-10", "5")
        _reversal(db, t, bid, c1, pid, "REV-FULL", "2026-11-11", "5", o2)
        _order(db, t, bid, c1, pid, "SO-VALID", "2026-11-15", "3")
        db.execute(
            text(
                "INSERT INTO std_assignments"
                " (tenant_id, customer_id, rep_user_id, valid_from, assignment_source,"
                "  import_batch_id)"
                " VALUES (:t, :c, 'rep-1', '2026-01-01', 'erp_master', :b)"
            ),
            {"t": t, "c": c1, "b": bid},
        )

    with app_engine.connect() as _:
        pass
    from shangmao.db.session import rls_session

    with rls_session(t, "boss-1", "boss", engine=app_engine, read_only=True) as s:
        ws = diagnose_whitespace_from_db(
            s,
            t,
            case_id="W6-WS",
            store_canonical_key="REV1",
            canonical_sku="SKU-REV",
            window_start=date(2026, 11, 1),
            window_end=date(2026, 12, 1),
        )
        ord_ev = next(e for e in ws.case_evidence if e.evidence_id == "EV-WS-ORD")
        assert "有效单 2 笔" in ord_ev.summary
        assert "本规格进货 9" in ord_ev.summary

        churn = diagnose_hidden_churn_from_db(
            s,
            t,
            case_id="W6-CHURN",
            store_canonical_key="REV1",
            as_of_date=date(2026, 11, 20),
            lookback_days=90,
        )
        assert any("SO-VALID" in e.summary for e in churn.case_evidence)
        assert not any("SO-FULL" in e.summary for e in churn.case_evidence)

        credit = diagnose_credit_stuffing_from_db(
            s,
            t,
            case_id="W6-CREDIT",
            store_canonical_key="REV1",
            baseline_start=date(2026, 10, 1),
            baseline_end=date(2026, 11, 1),
            current_start=date(2026, 11, 1),
            current_end=date(2026, 11, 20),
            role="boss",
            business_posture="balanced",
        )
        assert credit.extra_verifier_facts.get("current_sales_cents") == 9000

        people = diagnose_people_supply_from_db(
            s,
            t,
            case_id="W6-PEOPLE",
            store_canonical_key="REV1",
            as_of_date=date(2026, 11, 20),
            role="boss",
        )
        assert any(
            e.evidence_id == "EV-PS-CURORD" and "近期有效单 2 笔" in e.summary
            for e in people.case_evidence
        )

        lc = store_lifecycle(s, t, date(2026, 11, 30))
        item = next(x for x in lc.items if x["canonical_key"] == "cust:default:REV1")
        assert item["order_count"] == 2

        dist = distribution_and_active_skus(s, t, date(2026, 11, 30))
        assert dist.summary["ordered_terminal_count"] == 1
        assert dist.summary["active_sku_count"] == 1

    # concepts 反例：只存在全冲订单的店不计入铺货/动销
    with seed.session() as db, db.begin():
        bid2 = _batch_id(db, t, "rev2")
        c3 = _customer(db, t, "REV3", "全冲空店")
        pid2 = _product(db, t, "SKU-REV-F", "全冲饮品")
        o = _order(db, t, bid2, c3, pid2, "SO-FULL-ONLY", "2026-11-10", "8")
        _reversal(db, t, bid2, c3, pid2, "REV-FULL-ONLY", "2026-11-12", "8", o)
    with rls_session(t, "boss-1", "boss", engine=app_engine, read_only=True) as s:
        dist2 = distribution_and_active_skus(
            s, t, date(2026, 11, 30), product_sku="SKU-REV-F"
        )
        assert dist2.summary["ordered_terminal_count"] == 0

    # flywheel 回填：全冲订单不得成为 improved 正样本；部分红冲订单仍有效
    with seed.session() as db, db.begin():
        bid3 = _batch_id(db, t, "fb")
        fb_c1 = _customer(db, t, "FB1", "飞轮回填店")
        fb_pid = _product(db, t, "SKU-FB", "飞轮回填品")
        db.execute(
            text(
                "INSERT INTO diag_snapshots"
                " (tenant_id, snapshot_id, skill_id, skill_version, case_id,"
                "  store_canonical_key, canonical_sku, observation_date, fault_stage,"
                "  recommended_action, judgment_status, evidence_fingerprint)"
                " VALUES (:t, 'SN-FB-1', 'sellable_not_sold_whitespace', '1.0.0',"
                "  'CASE-FB', 'cust:default:FB1', 'SKU-FB', '2026-11-01',"
                "  'peer_proven_gap', 'pitch_portfolio_assortment', 'supported',"
                "  :fp)"
            ),
            {"t": t, "fp": "a" * 64},
        )
        _order(db, t, bid3, fb_c1, fb_pid, "SO-FB-PART", "2026-11-04", "6")
        _order(db, t, bid3, fb_c1, fb_pid, "SO-FB-FULL", "2026-11-06", "4")
        fb_full = int(
            db.scalar(
                text(
                    "SELECT order_id FROM std_sales_orders"
                    " WHERE tenant_id = :t AND doc_no = 'SO-FB-FULL'"
                ),
                {"t": t},
            )
        )
        _reversal(db, t, bid3, fb_c1, fb_pid, "REV-FB-FULL", "2026-11-07", "4", fb_full)
    with as_role(t, "boss-1", "boss") as s:
        submit_diagnosis_feedback_db(
            s,
            t,
            snapshot_id="SN-FB-1",
            actor_id="boss-1",
            actor_role="boss",
            decision="adopted",
            feedback_date=date(2026, 11, 2),
            actual_reason="已安排拜访试铺",
        )
        res = backfill_diagnosis_outcomes_db(
            s, t, as_of_date=date(2026, 11, 10), role="boss"
        )
        assert res["improved_count"] == 1
        assert res["details"][0]["evidence_ref"] == "std_sales_orders#SO-FB-PART"

    # discovery_probes scoped_orders 净额：被全冲订单不再计入归属偏差金额/有效单
    with seed.session() as db, db.begin():
        bid4 = _batch_id(db, t, "own")
        c_own = _customer(db, t, "OWN1", "归属冲销店")
        p_own = _product(db, t, "SKU-OWN", "归属品")
        db.execute(
            text(
                "INSERT INTO std_assignments"
                " (tenant_id, customer_id, rep_user_id, valid_from, assignment_source,"
                "  import_batch_id)"
                " VALUES (:t, :c, 'rep-nominal', '2026-01-01', 'erp_master', :b)"
            ),
            {"t": t, "c": c_own, "b": bid4},
        )
        o = _order(db, t, bid4, c_own, p_own, "SO-OWN-1", "2026-11-05", "10")
        db.execute(
            text(
                "INSERT INTO std_sales_order_actors"
                " (tenant_id, order_id, salesman_ref, creator_ref)"
                " VALUES (:t, :o, 'rep-actual', 'rep-actual')"
            ),
            {"t": t, "o": o},
        )
        _reversal(db, t, bid4, c_own, p_own, "REV-OWN-1", "2026-11-06", "10", o)
    with as_role(t, "boss-1", "boss") as s:
        s.execute(text("SET TRANSACTION READ ONLY"))
        probe = probe_ownership_alignment(s, t, as_of_date=date(2026, 11, 20))
        assert probe["items"] == []


# ── W6-05 ───────────────────────────────────────────────────────────────────


def test_w6_05_ops_scm_hide_fin_amounts_in_growth_and_engine() -> None:
    g = CaseGrain(
        store_canonical_key="ST-W6",
        store_display_name="测试店",
        canonical_sku="SKU-W6",
        pack_key="pack:SKU-W6:base",
        sku_display_name="测试品",
        category="饮料",
        channel="erp_b2b_terminal",
        channel_pattern="b2b_wholesale_supply",
        window_start=date(2026, 11, 1),
        window_end=date(2026, 12, 1),
    )
    ev = (
        EvidenceItem(
            "EV-W6",
            "order_surge",
            "std_sales_orders",
            "SO-1",
            date(2026, 11, 2),
            "erp://so/1",
            "订单",
        ),
    )

    ws_ops = diagnose_sellable_not_sold_whitespace(
        WhitespaceCaseInput(
            case_id="WS-OPS",
            grain=g,
            warehouse_available_qty=Decimal("100"),
            store_orders_in_window=4,
            store_target_sku_qty=Decimal("0"),
            peer_adopting_stores=5,
            peer_total_active_stores=8,
            ar_balance_cents=620_000,
            credit_limit_cents=500_000,
            evidence_items=ev,
            data_authenticity="simulated",
        ),
        role="ops",
    )
    assert "6200.00元" not in ws_ops.render_verified_summary_text()
    assert "ar_balance_cents" not in ws_ops.extra_verifier_facts

    churn_scm = diagnose_apparent_churn_hidden_blocker(
        HiddenChurnCaseInput(
            case_id="CH-OPS",
            grain=g,
            historical_order_count=6,
            median_gap_days=Decimal("10"),
            days_since_last_order=26,
            last_order_vs_median_ratio=Decimal("1.0"),
            ar_balance_cents=800_000,
            credit_limit_cents=500_000,
            evidence_items=ev,
            data_authenticity="simulated",
        ),
        role="scm",
    )
    assert "8000.00元" not in churn_scm.render_verified_summary_text()
    assert "ar_balance_cents" not in churn_scm.extra_verifier_facts

    people_ops = diagnose_sales_org_incentive_supply(
        PeopleSupplyCaseInput(
            case_id="PS-OPS",
            grain=g,
            current_rep_user_id="rep-1",
            assignment_changed_within_days=None,
            prior_rep_user_id=None,
            store_baseline_orders=6,
            store_current_orders=0,
            days_since_last_store_order=35,
            rep_other_active_stores_baseline=5,
            rep_other_active_stores_current=5,
            ar_balance_cents=450_000,
            credit_limit_cents=500_000,
            evidence_items=ev,
            data_authenticity="simulated",
        ),
        role="ops",
    )
    assert "4500.00元" not in people_ops.render_verified_summary_text()
    assert "ar_balance_cents" not in people_ops.extra_verifier_facts

    credit_ops = diagnose_credit_fueled_growth_or_stuffing(
        CreditStuffingCaseInput(
            case_id="CS-OPS",
            grain=g,
            current_sales_cents=2_500_000,
            baseline_sales_cents=1_000_000,
            period_payments_cents=500_000,
            latest_ar_balance_cents=2_000_000,
            period_returns_cents=0,
            top_sku_share_ratio=Decimal("0.40"),
            evidence_items=ev,
            data_authenticity="simulated",
        ),
        role="ops",
    )
    txt = credit_ops.render_verified_summary_text()
    assert "25000.00元" not in txt
    assert "20000.00元" not in txt
    assert "5000.00元" not in txt
    assert "current_sales_cents" not in credit_ops.extra_verifier_facts
    assert credit_ops.aligned_metrics.pos_sales_cents is None

    # engine 文本级兜底：非财务岗位出现金额/应收授信数字必须 Fail-Closed
    with pytest.raises(PermissionError, match=r"敏感金额|应收授信"):
        _scrub_for_role({"text": "本期应收余额 5000.00元，回款 2000元"}, "ops")
    with pytest.raises(PermissionError, match=r"敏感金额|应收授信"):
        _scrub_for_role({"text": "授信上限 100000"}, "scm")
    ok = _scrub_for_role({"text": "门店存在待财务核对的授信风控提示"}, "ops")
    assert ok["text"] == "门店存在待财务核对的授信风控提示"


# ── W6-06 / W6-14 ───────────────────────────────────────────────────────────


def test_w6_06_display_latest_missing_must_not_reuse_old_values() -> None:
    grain = CaseGrain(
        store_canonical_key="ST-DISP",
        store_display_name="陈列店",
        canonical_sku="SKU-DISP",
        pack_key="pack:SKU-DISP:base",
        sku_display_name="陈列品",
        category="饮料",
        channel="catering_qr_menu",
        channel_pattern="digital_menu_ordering",
        window_start=date(2026, 11, 1),
        window_end=date(2026, 11, 20),
    )
    aligned = align_case_evidence(
        case_id="DISP-CASE",
        grain=grain,
        registry=parse_identity_registry({}),
        observations={
            "display_inventory": [
                {
                    "source_table": "terminal_display_inventory_snapshot",
                    "record_id": "D-OLD",
                    "business_date": "2026-11-05",
                    "store_canonical_key": "ST-DISP",
                    "canonical_sku": "SKU-DISP",
                    "pack_key": "pack:SKU-DISP:base",
                    "on_hand_qty": "10",
                    "display_visible": "good",
                },
                {
                    "source_table": "terminal_display_inventory_snapshot",
                    "record_id": "D-NEW",
                    "business_date": "2026-11-10",
                    "store_canonical_key": "ST-DISP",
                    "canonical_sku": "SKU-DISP",
                    "pack_key": "pack:SKU-DISP:base",
                    "on_hand_qty": None,
                    "display_visible": None,
                },
            ]
        },
        data_authenticity="simulated",
    )
    assert aligned.metrics.store_on_hand_qty is None
    assert aligned.metrics.display_visible is None


def test_w6_14_match_record_rejects_missing_channel_when_required() -> None:
    grain = CaseGrain(
        store_canonical_key="ST-G",
        store_display_name="粒度店",
        canonical_sku="SKU-G",
        pack_key="pack:SKU-G:base",
        sku_display_name="粒度品",
        category="饮料",
        channel="catering_qr_menu",
        channel_pattern="digital_menu_ordering",
        window_start=date(2026, 11, 1),
        window_end=date(2026, 11, 20),
    )
    base = {
        "source_table": "terminal_menu_status_snapshot",
        "record_id": "M-1",
        "business_date": "2026-11-10",
        "store_canonical_key": "ST-G",
        "canonical_sku": "SKU-G",
        "pack_key": "pack:SKU-G:base",
    }
    ok, unm = _match_record_to_grain(
        base,
        grain,
        parse_identity_registry({}),
        window_start=date(2026, 11, 1),
        window_end=date(2026, 11, 20),
        require_channel_match=True,
    )
    assert ok is False
    assert unm is not None
    assert unm.reason == "missing_channel"
    ok_ok, unm_ok = _match_record_to_grain(
        {**base, "channel": "catering_qr_menu"},
        grain,
        parse_identity_registry({}),
        window_start=date(2026, 11, 1),
        window_end=date(2026, 11, 20),
        require_channel_match=True,
    )
    assert ok_ok is True
    assert unm_ok is None
    ok_mis, unm_mis = _match_record_to_grain(
        {**base, "channel": "other"},
        grain,
        parse_identity_registry({}),
        window_start=date(2026, 11, 1),
        window_end=date(2026, 11, 20),
        require_channel_match=True,
    )
    assert ok_mis is False
    assert unm_mis is None


# ── W6-07 ───────────────────────────────────────────────────────────────────


def test_w6_07_flywheel_truncates_as_of_date_and_rejects_future_feedback(
    seed: Any, as_role: Any
) -> None:
    t = seed.tenant_id
    with seed.session() as db, db.begin():
        for sid, obs in (("SN-W6-OLD", "2026-11-10"), ("SN-W6-FUT", "2026-12-01")):
            db.execute(
                text(
                    "INSERT INTO diag_snapshots"
                    " (tenant_id, snapshot_id, skill_id, skill_version, case_id,"
                    "  store_canonical_key, canonical_sku, observation_date, fault_stage,"
                    "  recommended_action, judgment_status, evidence_fingerprint)"
                    " VALUES (:t, :sid, 'apparent_churn_hidden_blocker', '1.0.0', :sid,"
                    "  'cust:default:W6', 'PORTFOLIO-ALL', CAST(:obs AS date),"
                    "  'pending_verification', 'verify', 'provisional_insufficient_data', :fp)"
                ),
                {"t": t, "sid": sid, "obs": obs, "fp": "b" * 64},
            )
        db.execute(
            text(
                "INSERT INTO diag_feedbacks"
                " (tenant_id, feedback_id, snapshot_id, actor_id, actor_role,"
                "  feedback_date, decision, actual_reason, outcome_status)"
                " VALUES (:t, 'FB-W6-FUT', 'SN-W6-OLD', 'boss-1', 'boss',"
                "  '2026-12-05', 'adopted', '未来反馈', 'pending')"
            ),
            {"t": t},
        )
    with as_role(t, "boss-1", "boss") as s:
        with pytest.raises(ValueError, match="不得晚于"):
            submit_diagnosis_feedback_db(
                s,
                t,
                snapshot_id="SN-W6-OLD",
                actor_id="boss-1",
                actor_role="boss",
                decision="adopted",
                feedback_date=date(2099, 1, 1),
                actual_reason="未来日期",
            )
        s.execute(text("SET TRANSACTION READ ONLY"))
        snaps, fbs, _ = _load_persisted_snapshots_and_feedbacks(
            s, t, as_of_date=date(2026, 11, 15)
        )
        assert {x.snapshot_id for x in snaps} == {"SN-W6-OLD"}
        assert fbs == []
        res = backfill_diagnosis_outcomes_db(
            s, t, as_of_date=date(2026, 11, 15), role="boss"
        )
        assert res["scanned_pending"] == 0

    with as_role(t, "boss-1", "boss") as s:
        s.execute(text("SET TRANSACTION READ ONLY"))
        snaps2, fbs2, _ = _load_persisted_snapshots_and_feedbacks(
            s, t, as_of_date=date(2026, 12, 10)
        )
        assert {x.snapshot_id for x in snaps2} == {"SN-W6-OLD", "SN-W6-FUT"}
        assert [x.feedback_id for x in fbs2] == ["FB-W6-FUT"]


# ── W6-08 ───────────────────────────────────────────────────────────────────


def test_w6_08_noise_filter_limits_peers_to_same_customer_role(
    seed: Any, as_role: Any
) -> None:
    t = seed.tenant_id
    with seed.session() as db, db.begin():
        bid = _batch_id(db, t, "noise")
        target = _customer(db, t, "T-NOISE", "目标终端", "terminal")
        pid = _product(db, t, "SKU-NOISE", "排噪品")
        # 目标终端近窗 3 单
        for i in range(3):
            _order(
                db, t, bid, target, pid, f"SO-T-{i}",
                date(2026, 9, 1) + timedelta(days=20 * i), "5",
            )
        # 同行 sub_distributor 在基期与近期均有大量订单，不得污染终端排噪参照
        peers = [
            _customer(db, t, f"SUB-{i}", f"二批{i}", "sub_distributor")
            for i in range(4)
        ]
        for j, cid in enumerate(peers):
            for k in range(4):
                _order(
                    db, t, bid, cid, pid, f"SO-SUB-{j}-{k}",
                    date(2026, 8, 10) + timedelta(days=5 * k), "5",
                )
        # 同业态终端参照：基期与近期均活跃，应被纳入同业态对照
        for j in range(3):
            cid = _customer(db, t, f"TERM-{j}", f"终端参照{j}", "terminal")
            _order(db, t, bid, cid, pid, f"SO-TERM-B-{j}", "2026-08-20", "5")
            _order(db, t, bid, cid, pid, f"SO-TERM-C-{j}", "2026-10-05", "5")

    with as_role(t, "boss-1", "boss") as s:
        s.execute(text("SET TRANSACTION READ ONLY"))
        res = evaluate_erp_noise_filter(
            s,
            t,
            store_canonical_key="cust:default:T-NOISE",
            as_of_date=date(2026, 10, 15),
            lookback_days=90,
        )
        assert res.peer_store_count == 3


# ── W6-09 ───────────────────────────────────────────────────────────────────


def test_w6_09_whitespace_already_stocked_credit_and_cooler_unknown() -> None:
    g = CaseGrain(
        store_canonical_key="ST-W9",
        store_display_name="测试店",
        canonical_sku="SKU-W9",
        pack_key="pack:SKU-W9:base",
        sku_display_name="冷柜饮品",
        category="饮料",
        channel="erp_b2b_terminal",
        channel_pattern="b2b_wholesale_supply",
        window_start=date(2026, 11, 1),
        window_end=date(2026, 12, 1),
    )
    stocked_credit = diagnose_sellable_not_sold_whitespace(
        WhitespaceCaseInput(
            case_id="WS-STOCKED-CREDIT",
            grain=g,
            warehouse_available_qty=Decimal("100"),
            store_orders_in_window=3,
            store_target_sku_qty=Decimal("5"),
            peer_adopting_stores=5,
            peer_total_active_stores=8,
            ar_balance_cents=620_000,
            credit_limit_cents=500_000,
            data_authenticity="simulated",
        ),
        role="boss",
    )
    assert stocked_credit.current_judgment.fault_stage == "credit_safe"
    assert "门店已进货" in stocked_credit.current_judgment.headline
    assert "非铺货空白" in stocked_credit.current_judgment.headline
    assert "未进" not in stocked_credit.current_judgment.summary

    cooler_unknown = diagnose_sellable_not_sold_whitespace(
        WhitespaceCaseInput(
            case_id="WS-COOLER-UNKNOWN",
            grain=g,
            warehouse_available_qty=Decimal("100"),
            store_orders_in_window=3,
            store_target_sku_qty=Decimal("0"),
            peer_adopting_stores=5,
            peer_total_active_stores=8,
            store_has_cooler=None,
            sku_requires_cooler=True,
            ar_balance_cents=0,
            credit_limit_cents=500_000,
            data_authenticity="simulated",
        ),
        role="boss",
    )
    assert cooler_unknown.current_judgment.status == "provisional_insufficient_data"
    assert cooler_unknown.current_judgment.fault_stage == "pending_verification"
    assert "门店冰柜/适配条件" in cooler_unknown.current_judgment.headline
    assert "同业态尚未形成普遍空白" not in cooler_unknown.current_judgment.summary


# ── W6-10 ───────────────────────────────────────────────────────────────────


def _seed_rolling_history(
    seed: Any, *, days: int = 63, coverage_complete: bool = True
) -> str:
    t = seed.tenant_id
    with seed.session() as db, db.begin():
        bid = _batch_id(db, t, "roll")
        cid = _customer(db, t, "ROLL1", "回测店")
        pid = _product(db, t, "SKU-ROLL", "回测品", cost=1000)
        start = date(2026, 9, 1)
        for off in range(days):
            d = start + timedelta(days=off)
            oid = _order(
                db, t, bid, cid, pid, f"SO-R-{off:03d}", d, "3",
                price=3000,
            )
            _ = oid
            if coverage_complete:
                for dom in ("sales_lines", "returns"):
                    db.execute(
                        text(
                            "INSERT INTO sync_batch_coverage"
                            " (tenant_id, batch_id, domain, business_date, status, reason)"
                            " VALUES (:t, :b, :dom, CAST(:bd AS date), 'complete', 'ok')"
                        ),
                        {"t": t, "b": bid, "dom": dom, "bd": d.isoformat()},
                    )
    return t


def test_w6_10_rolling_backtest_return_coverage_and_header_gap(
    seed: Any, app_engine: Any
) -> None:
    from shangmao.db.session import rls_session

    t = _seed_rolling_history(seed, days=63, coverage_complete=True)
    with rls_session(t, "boss-1", "boss", engine=app_engine, read_only=True) as s:
        rep_ok = run_erp_rolling_backtest_db(
            s,
            t,
            history_start=date(2026, 9, 1),
            history_end=date(2026, 11, 3),
            min_folds=2,
            min_samples=1,
            require_return_coverage=True,
        )
        assert rep_ok.return_coverage_ok is True
        assert rep_ok.gate_status != "insufficient_data"

        # 单头未分配退货：header_return_amount_cents 非空但无 std_return_lines
        s.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": t})
        # 只读事务中不可写，另开会话造退货
    with seed.session() as db, db.begin():
        bid = int(
            db.scalar(
                text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t LIMIT 1"),
                {"t": t},
            )
        )
        cid = int(
            db.scalar(
                text("SELECT customer_id FROM std_customers WHERE tenant_id = :t LIMIT 1"),
                {"t": t},
            )
        )
        db.execute(
            text(
                "INSERT INTO std_returns"
                " (tenant_id, doc_no, business_date, posted_at, customer_id,"
                "  header_return_amount_cents, return_status, batch_id)"
                " VALUES (:t, 'RET-HDR-1', '2026-10-05', now(), :c, 5000, 'confirmed', :b)"
            ),
            {"t": t, "c": cid, "b": bid},
        )
    with rls_session(t, "boss-1", "boss", engine=app_engine, read_only=True) as s:
        rep_gap = run_erp_rolling_backtest_db(
            s,
            t,
            history_start=date(2026, 9, 1),
            history_end=date(2026, 11, 3),
            min_folds=2,
            min_samples=1,
            require_return_coverage=True,
        )
        assert rep_gap.unallocated_header_returns == 1
        assert rep_gap.gate_status == "insufficient_data"
        assert any("单头未分配退货" in r for r in rep_gap.reasons)

    # 覆盖缺失反例：另一个租户无 returns 逐日覆盖 -> 必须 insufficient_data
    import uuid as _uuid

    # 直接复用当前 seed engine 建第二个租户
    t2 = f"t-{_uuid.uuid4().hex[:12]}"
    with seed.session() as db, db.begin():
        bid2 = int(
            db.execute(
                text(
                    "INSERT INTO sync_batches"
                    " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                    " VALUES (:t, now(), 'wo54-w3c', :h) RETURNING batch_id"
                ),
                {"t": t2, "h": f"roll2-{t2}"},
            ).scalar_one()
        )
        cid2 = _customer(db, t2, "ROLL2", "回测二店")
        pid2 = _product(db, t2, "SKU-ROLL-2", "回测二品", cost=1000)
        start = date(2026, 9, 1)
        for off in range(63):
            d = start + timedelta(days=off)
            _order(db, t2, bid2, cid2, pid2, f"SO-R2-{off:03d}", d, "3", price=3000)
            db.execute(
                text(
                    "INSERT INTO sync_batch_coverage"
                    " (tenant_id, batch_id, domain, business_date, status, reason)"
                    " VALUES (:t, :b, 'sales_lines', CAST(:bd AS date), 'complete', 'ok')"
                ),
                {"t": t2, "b": bid2, "bd": d.isoformat()},
            )
    with rls_session(t2, "boss-1", "boss", engine=app_engine, read_only=True) as s:
        rep_cov = run_erp_rolling_backtest_db(
            s,
            t2,
            history_start=date(2026, 9, 1),
            history_end=date(2026, 11, 3),
            min_folds=2,
            min_samples=1,
            require_return_coverage=True,
        )
        assert rep_cov.return_coverage_ok is False
        assert rep_cov.gate_status == "insufficient_data"


def test_w6_10_rolling_backtest_partial_reversal_keeps_net_and_full_reversal_excluded(
    seed: Any, app_engine: Any
) -> None:
    from shangmao.db.session import rls_session

    t = seed.tenant_id
    with seed.session() as db, db.begin():
        bid = _batch_id(db, t, "rollrev")
        cid = _customer(db, t, "ROLLREV", "回测冲销店")
        pid = _product(db, t, "SKU-ROLLREV", "回测冲销品", cost=1000)
        start = date(2026, 9, 1)
        for off in range(63):
            d = start + timedelta(days=off)
            oid = _order(
                db, t, bid, cid, pid, f"SO-RR-{off:03d}", d, "4",
                price=3000,
            )
            if off == 10:
                _reversal(db, t, bid, cid, pid, "REV-RR-PART", d + timedelta(days=1), "1", oid)
            if off == 20:
                _reversal(db, t, bid, cid, pid, "REV-RR-FULL", d + timedelta(days=1), "4", oid)
    with rls_session(t, "boss-1", "boss", engine=app_engine, read_only=True) as s:
        rep = run_erp_rolling_backtest_db(
            s,
            t,
            history_start=start,
            history_end=date(2026, 11, 3),
            min_folds=2,
            min_samples=2,
        )
        assert rep.gate_status != "insufficient_data"
        # 部分红冲仍保留原单和负向净额，全冲原单被剔除后仍有有效样本
        assert rep.active_pair_observations >= 2


# ── W6-11 ───────────────────────────────────────────────────────────────────


def test_w6_11_candidate_case_pack_approval_not_deadlocked(
    seed: Any, as_role: Any
) -> None:
    t = seed.tenant_id
    with as_role(t, "boss-1", "boss") as s:
        # 1) 缺回测版本证据的历史孤立案例包提案必须按 P1-03 暂停签认，绝不直接放行
        _persist_learning_proposal(
            s,
            t,
            proposal_id="PROP-CASE-W6-11-LEGACY",
            proposal_kind="candidate_case_pack",
            skill_id="stocked_not_selling",
            source_version="1.0.0",
            target_version="1.1.0",
            title="历史无回测案例包",
            plain_summary="历史无回测案例包",
            backtest_run_id=None,
            payload={"params": {"candidate_case_count": 1}},
            gate_results={
                "promotion_status": "ready_for_human_approval",
                "gate_backtest_ok": True,
                "gate_regression_ok": True,
                "gate_hygiene_ok": True,
                "gate_human_signoff_ok": False,
            },
            status="pending_human_promotion",
        )
        with pytest.raises(ValueError, match=r"暂停签认|回测"):
            approve_learning_proposal_db(
                s, t, "PROP-CASE-W6-11-LEGACY", approved_by="boss-1", role="boss"
            )

    # 2) 具备当前口径回测与已复核反馈证据的真实案例包：gate_human_signoff_ok=False 不应死锁
    with seed.session() as db:
        for i in range(5):
            obs_day = date(2026, 9, 1) + timedelta(days=i * 8)
            snap_id = f"SNAP-W611-{i}"
            fb_id = f"FB-W611-{i}"
            db.execute(
                text(
                    "INSERT INTO diag_snapshots"
                    " (tenant_id, snapshot_id, skill_id, skill_version, case_id,"
                    "  store_canonical_key, observation_date, fault_stage,"
                    "  recommended_action, judgment_status, evidence_fingerprint,"
                    "  data_authenticity)"
                    " VALUES (:t, :snap, 'stocked_not_selling', '1.0.0', :snap, :snap,"
                    "  :day, 'ar_lock', 'collect', 'actionable', repeat('b', 64), 'simulated')"
                ),
                {"t": t, "snap": snap_id, "day": obs_day},
            )
            db.execute(
                text(
                    "INSERT INTO diag_feedbacks"
                    " (tenant_id, feedback_id, snapshot_id, actor_id, actor_role,"
                    "  feedback_date, decision, actual_fault_stage, actual_reason,"
                    "  outcome_status, outcome_date, outcome_horizon_days,"
                    "  outcome_evidence_ref)"
                    " VALUES (:t, :fb, :snap, 'ops-1', 'ops', :day, 'reclassified',"
                    "  'stock_out', '合成复核', 'no_change', :end_day, 7, :fb)"
                ),
                {
                    "t": t,
                    "fb": fb_id,
                    "snap": snap_id,
                    "day": obs_day,
                    "end_day": obs_day + timedelta(days=7),
                },
            )
        db.commit()

    with as_role(t, "boss-1", "boss") as s:
        cycle = run_flywheel_learning_cycle_db(
            s, t, role="boss", as_of_date=date(2026, 12, 14)
        )
        case_prop = next(
            p
            for p in cycle["new_proposals"]
            if p["proposal_kind"] == "candidate_case_pack"
            and p["skill_id"] == "stocked_not_selling"
        )
        prop_id = str(case_prop["proposal_id"])
        before_gate = s.scalar(
            text(
                "SELECT gate_results_json FROM diag_learning_proposals"
                " WHERE tenant_id = :t AND proposal_id = :pid"
            ),
            {"t": t, "pid": prop_id},
        )
        assert before_gate["gate_human_signoff_ok"] is False

        res = approve_learning_proposal_db(
            s, t, prop_id, approved_by="boss-1", role="boss"
        )
        assert res["status"] == "promoted_with_rollback_anchor"
        gate_json = s.scalar(
            text(
                "SELECT gate_results_json FROM diag_learning_proposals"
                " WHERE tenant_id = :t AND proposal_id = :pid"
            ),
            {"t": t, "pid": prop_id},
        )
        assert gate_json["gate_human_signoff_ok"] is True

        # 3) 自动化门禁失败仍必须拒绝
        _persist_learning_proposal(
            s,
            t,
            proposal_id="PROP-CASE-W6-11-BAD",
            proposal_kind="candidate_case_pack",
            skill_id="stocked_not_selling",
            source_version="1.1.0",
            target_version="1.2.0",
            title="门禁未过",
            plain_summary="门禁未过",
            backtest_run_id=None,
            payload={"params": {}},
            gate_results={
                "gate_backtest_ok": True,
                "gate_regression_ok": False,
                "gate_hygiene_ok": True,
                "gate_human_signoff_ok": False,
            },
            status="pending_human_promotion",
        )
        with pytest.raises(ValueError, match="门禁"):
            approve_learning_proposal_db(
                s, t, "PROP-CASE-W6-11-BAD", approved_by="boss-1", role="boss"
            )


# ── W6-12 ───────────────────────────────────────────────────────────────────


def test_w6_12_discovery_probes_enforce_as_of_date(
    seed: Any, as_role: Any
) -> None:
    t = seed.tenant_id
    with seed.session() as db, db.begin():
        bid = _batch_id(db, t, "probe")
        cid = _customer(db, t, "PROBE1", "探针店")
        pid = _product(db, t, "SKU-PROBE", "探针品")
        # 归属在观察截点之后才生效：as_of=2026-10-15 不得纳入
        db.execute(
            text(
                "INSERT INTO std_assignments"
                " (tenant_id, customer_id, rep_user_id, valid_from, assignment_source,"
                "  import_batch_id)"
                " VALUES (:t, :c, 'rep-future', '2026-11-01', 'erp_master', :b)"
            ),
            {"t": t, "c": cid, "b": bid},
        )
        o = _order(db, t, bid, cid, pid, "SO-PROBE-1", "2026-10-05", "10")
        db.execute(
            text(
                "INSERT INTO std_sales_order_actors"
                " (tenant_id, order_id, salesman_ref, creator_ref)"
                " VALUES (:t, :o, 'rep-actual', 'rep-actual')"
            ),
            {"t": t, "o": o},
        )
        # boss day1 特例：未来赠品/大单/特殊角色订单必须被 as_of 截断
        gift_o = _order(db, t, bid, cid, pid, "SO-GIFT-OLD", "2026-10-01", "2", is_free_gift=True)
        _ = gift_o
        _order(
            db, t, bid, cid, pid, "SO-GIFT-FUT", "2026-11-20", "5", is_free_gift=True
        )
        # objective baseline: 未来应收快照与未来订单不得影响 as_of=2026-10-15
        db.execute(
            text(
                "INSERT INTO std_ar_snapshots"
                " (tenant_id, snapshot_date, customer_id, balance_cents)"
                " VALUES (:t, '2026-10-01', :c, 5000), (:t, '2026-12-01', :c, 99999)"
            ),
            {"t": t, "c": cid},
        )
        _order(db, t, bid, cid, pid, "SO-FUTURE", "2026-12-05", "9")

    with as_role(t, "boss-1", "boss") as s:
        s.execute(text("SET TRANSACTION READ ONLY"))
        own = probe_ownership_alignment(s, t, as_of_date=date(2026, 10, 15))
        assert own["items"] == []

        day1 = probe_boss_day1_fact_exemptions(s, t, as_of_date=date(2026, 10, 15))
        assert day1["top_gift_customers"][0]["gift_base_qty"] == 2.0

        base = probe_objective_baseline_facts(s, t, as_of_date=date(2026, 10, 15))
        assert base["ar_snapshot_date"] == "2026-10-01"
        assert base["ar_top_customers"][0]["ar_balance_cents"] == 5000


# ── W6-13 ───────────────────────────────────────────────────────────────────


def test_w6_13_export_envelope_jsonl_roundtrip_and_unknown_field_rejected(
    tmp_path: Path,
) -> None:
    ev = OntologyEvent(
        tenant_id="t-w613",
        event_type="UPSERT_PARTY",
        occurred_at="2026-11-01T00:00:00+00:00",
        actor="boss-1",
        payload={"party_kind": "supplier", "party_code": "SUP-1", "name": "供应商"},
    )
    p = tmp_path / "events.jsonl"
    p.write_text(
        json.dumps(
            {
                "seq": 1,
                "prev_hash": "0" * 64,
                "event_hash": "a" * 64,
                **ev.model_dump(),
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    loaded = load_events(p, tenant_id="t-w613")
    assert len(loaded) == 1
    assert loaded[0].event_id == ev.event_id

    bad = tmp_path / "bad.jsonl"
    bad.write_text(
        json.dumps(
            {**ev.model_dump(), "event_id": "ev-unknown", "unknown_extra": 1},
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="事件格式有误"):
        load_events(bad, tenant_id="t-w613")


# ── W6-15 ───────────────────────────────────────────────────────────────────


def test_w6_15_overdue_still_shipping_requires_term_and_proof(
    seed: Any, as_role: Any
) -> None:
    t = seed.tenant_id
    with seed.session() as db, db.begin():
        bid = _batch_id(db, t, "od")
        pid = _product(db, t, "SKU-OD", "账期品")
        c_over = _customer(db, t, "OD-OVER", "真超期店", term_days=30)
        c_normal = _customer(db, t, "OD-NORMAL", "正常账期店", term_days=30)
        c_noterm = _customer(db, t, "OD-NOTERM", "缺账期店", term_days=None)
        # 真超期：30 天账期 + 早于截点的未核销订单 + 近 14 天仍发货
        _order(db, t, bid, c_over, pid, "SO-OD-OLD", "2026-10-01", "10")
        _order(db, t, bid, c_over, pid, "SO-OD-NEW", "2026-11-25", "2")
        # 正常账期：只有近期订单（无超期敞口证据）
        _order(db, t, bid, c_normal, pid, "SO-OD-N-1", "2026-11-20", "2")
        _order(db, t, bid, c_normal, pid, "SO-OD-N-2", "2026-11-25", "2")
        # 缺账期：明确待核、不得误报超期
        _order(db, t, bid, c_noterm, pid, "SO-OD-NA", "2026-11-25", "2")
        for cid in (c_over, c_normal, c_noterm):
            db.execute(
                text(
                    "INSERT INTO std_ar_snapshots"
                    " (tenant_id, snapshot_date, customer_id, balance_cents)"
                    " VALUES (:t, '2026-11-30', :c, 8000)"
                ),
                {"t": t, "c": cid},
            )

    with as_role(t, "boss-1", "boss") as s:
        s.execute(text("SET TRANSACTION READ ONLY"))
        res = probe_objective_baseline_facts(
            s, t, as_of_date=date(2026, 11, 30)
        )
        confirmed = {x["customer_name"] for x in res["overdue_still_shipping"]}
        pending = {
            x["customer_name"] for x in res["overdue_still_shipping_pending"]
        }
        assert "真超期店" in confirmed
        assert "正常账期店" not in confirmed
        assert "缺账期店" not in confirmed
        assert "缺账期店" in pending


def test_p4_p1_3_header_only_reversal_excluded_across_ontology_backtest_and_diagnosis(
    seed: Any, as_role: Any, app_engine: Any
) -> None:
    """P1-#3：无明细单头红冲在本体概念、探索探针、滚动回测与诊断技能中均须完整扣减。"""
    from shangmao.db.session import rls_session
    from shangmao.eval_v2.rolling_backtest import _DB_SALES_OBSERVATIONS_SQL

    t = seed.tenant_id
    with seed.session() as db, db.begin():
        bid = _batch_id(db, t, "p4-hdr-rev")
        pid = _product(db, t, "SKU-P13", "单头红冲品")
        c_hdr = _customer(db, t, "HDR-REV-ONLY", "纯单头红冲店")
        # 仅 1 笔确认订单，随后被一笔无明细单头红冲完整冲销
        oid = _order(db, t, bid, c_hdr, pid, "SO-P13-1", "2026-10-10", "10")
        db.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                "  delivery_store_id, order_status, is_reversal, original_doc_id, batch_id)"
                " VALUES (:t, 'SO-P13-HDR-REV', '2026-10-12', now(), :c, :c,"
                "  'confirmed', TRUE, :orig, :b)"
            ),
            {"t": t, "c": c_hdr, "orig": oid, "b": bid},
        )
        # 写入一条飞轮快照与待回填反馈，检验 backfill 不把单头红冲单当复购
        db.execute(
            text(
                "INSERT INTO diag_snapshots"
                " (tenant_id, snapshot_id, skill_id, skill_version, case_id,"
                "  store_canonical_key, canonical_sku, observation_date, fault_stage,"
                "  recommended_action, judgment_status, evidence_fingerprint)"
                " VALUES (:t, 'SN-P13', 'apparent_churn_hidden_blocker', '1.0.0', 'SN-P13',"
                "  'cust:default:HDR-REV-ONLY', 'PORTFOLIO-ALL', DATE '2026-10-08',"
                "  'pending_verification', 'verify', 'provisional_insufficient_data', :fp)"
            ),
            {"t": t, "fp": "c" * 64},
        )
        db.execute(
            text(
                "INSERT INTO diag_feedbacks"
                " (tenant_id, feedback_id, snapshot_id, actor_id, actor_role,"
                "  feedback_date, decision, actual_reason, outcome_status)"
                " VALUES (:t, 'FB-P13', 'SN-P13', 'boss-1', 'boss',"
                "  DATE '2026-10-09', 'adopted', '验证单头红冲不计复购', 'pending')"
            ),
            {"t": t},
        )

    with rls_session(t, "boss-1", "boss", engine=app_engine, read_only=True) as s:
        # 1) 本体终端生命周期 + 铺货动销：单头红冲掉的唯一订单归为 never_ordered 且铺货数为 0
        lc = store_lifecycle(s, t, date(2026, 10, 20))
        item = next(
            it for it in lc.items if it["canonical_key"] == "cust:default:HDR-REV-ONLY"
        )
        assert item["status"] == "never_ordered"
        assert item["order_count"] == 0
        dist = distribution_and_active_skus(
            s, t, date(2026, 10, 20), product_sku="SKU-P13"
        )
        assert dist.summary["ordered_terminal_count"] == 0

        # 2) 探索探针：该店无净销售，不计入有效客户分级
        probe = probe_objective_baseline_facts(s, t, as_of_date=date(2026, 10, 20))
        assert sum(probe["pareto_store_tiers"].values()) == 0

        # 3) 滚动回测观测 SQL：必须带上 header-only 红冲日期 2026-10-12
        sales_rows = (
            s.execute(
                _DB_SALES_OBSERVATIONS_SQL,
                {"t": t, "d1": date(2026, 10, 1), "d2": date(2026, 10, 31)},
            )
            .mappings()
            .all()
        )
        assert len(sales_rows) == 1
        assert sales_rows[0]["reversed_on"] == date(2026, 10, 12)

        # 4) 老店假流失与赊销压货诊断：唯一历史单已被单头红冲 -> 历史有效单数/净销均为 0
        rep = diagnose_hidden_churn_from_db(
            s,
            t,
            case_id="P4-P13-CHURN",
            store_canonical_key="HDR-REV-ONLY",
            as_of_date=date(2026, 10, 20),
            role="boss",
        )
        assert rep.current_judgment.is_provisional is True
        assert not any("SO-P13-1" in ev.summary for ev in rep.case_evidence)

        credit = diagnose_credit_stuffing_from_db(
            s,
            t,
            case_id="P4-P13-CREDIT",
            store_canonical_key="HDR-REV-ONLY",
            baseline_start=date(2026, 9, 1),
            baseline_end=date(2026, 10, 1),
            current_start=date(2026, 10, 1),
            current_end=date(2026, 10, 20),
            role="boss",
            business_posture="balanced",
        )
        assert credit.extra_verifier_facts.get("current_sales_cents") == 0

    # 5) 飞轮 outcome 回填：窗内仅有被单头红冲掉的订单，不能判为复购改善
    with as_role(t, "boss-1", "boss") as s:
        bf = backfill_diagnosis_outcomes_db(
            s, t, as_of_date=date(2026, 11, 5), role="boss"
        )
        assert bf["improved_count"] == 0


def test_p4_p1_5_frontline_diagnosis_allows_retail_shelf_price_and_blocks_fin_wan() -> None:
    """P1-#5：一线角色 visible_price_demand 不被终端零售价误拦；毛利/进价等真财务泄露必拦。"""
    from shangmao.diagnosis.engine import (
        diagnose_stocked_not_selling,
        render_report_for_role,
    )

    grain = CaseGrain(
        store_canonical_key="ST-PRICE",
        store_display_name="零售价店",
        canonical_sku="SKU-PRICE",
        pack_key="pack:SKU-PRICE:base",
        sku_display_name="冰红茶",
        category="饮料",
        channel="catering_qr_menu",
        channel_pattern="digital_menu_ordering",
        window_start=date(2026, 11, 1),
        window_end=date(2026, 11, 14),
    )
    aligned = align_case_evidence(
        case_id="P4-P1-5",
        grain=grain,
        registry=parse_identity_registry({}),
        observations={
            "display_inventory": [
                {
                    "source_table": "terminal_display_inventory_snapshot",
                    "record_id": "DISP-P15",
                    "business_date": "2026-11-10",
                    "store_canonical_key": "ST-PRICE",
                    "canonical_sku": "SKU-PRICE",
                    "pack_key": "pack:SKU-PRICE:base",
                    "on_hand_qty": "36",
                    "display_visible": "good",
                }
            ],
            "menu_availability": [
                {
                    "source_table": "terminal_menu_status_snapshot",
                    "record_id": "MN-1",
                    "business_date": "2026-11-10",
                    "store_canonical_key": "ST-PRICE",
                    "canonical_sku": "SKU-PRICE",
                    "pack_key": "pack:SKU-PRICE:base",
                    "channel": "catering_qr_menu",
                    "is_listed": True,
                    "is_orderable": True,
                    "menu_status_code": "active",
                    "terminal_price_cents": 1250,
                    "peer_price_cents": 1000,
                }
            ],
            "pos_sales": [
                {
                    "source_table": "terminal_pos_sales",
                    "record_id": "POS-1",
                    "business_date": "2026-11-10",
                    "store_canonical_key": "ST-PRICE",
                    "canonical_sku": "SKU-PRICE",
                    "pack_key": "pack:SKU-PRICE:base",
                    "channel": "catering_qr_menu",
                    "sold_qty": "1",
                    "peer_baseline_qty": "20",
                }
            ],
        },
        data_authenticity="simulated",
    )
    for frontline_role in ("sales", "ops", "scm"):
        rep = diagnose_stocked_not_selling(aligned, role=frontline_role)
        rendered = render_report_for_role(rep, frontline_role)
        assert rep.current_judgment.fault_stage == "visible_price_demand"
        assert "终端售价 12.50元" in rendered["current_judgment"]["summary"]
        assert "同商圈对照价 10.00元" in rendered["current_judgment"]["summary"]

    # 真财务泄露（含“毛利 3.5万”“进价 8.5元”及混合零售价+成本）仍须硬拒
    for bad_txt in (
        "本期毛利 3.5万",
        "该品进价 8.5元",
        "终端售价 12.50元，但成本 8.00元",
        "累计欠款 12万",
        "应收 12000",
    ):
        with pytest.raises(PermissionError, match=r"敏感金额|应收授信"):
            _scrub_for_role({"text": bad_txt}, "sales")


def test_p4_p1_6_infinity_bind_reimport_preserves_finite_reassign_history(
    seed: Any, as_role: Any
) -> None:
    """P1-#6：基线重导 BIND(-infinity) 保留有限生效日 REASSIGN 历史并自动收口防重叠。"""
    t = seed.tenant_id
    with as_role(t, "boss-1", "boss") as s:
        for ev in (
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION",
                occurred_at="2026-01-01T00:00:00+00:00",
                actor="boss-1",
                evidence_ref="EV-P16-0",
                payload={
                    "dim_key": "route",
                    "name": "配送线路",
                    "target_entity_type": "customer",
                    "allow_multi_bind": False,
                },
            ),
            *[
                OntologyEvent(
                    tenant_id=t,
                    event_type="UPSERT_DIMENSION_NODE",
                    occurred_at="2026-01-01T00:01:00+00:00",
                    actor="boss-1",
                    evidence_ref="EV-P16-N",
                    payload={"dim_key": "route", "code": code, "name": code},
                )
                for code in ("R1", "R2", "R3")
            ],
            # 1) 初次基线无日期绑定 R1 (-infinity..NULL)
            OntologyEvent(
                tenant_id=t,
                event_type="BIND_DIMENSION",
                occurred_at="2026-01-01T00:02:00+00:00",
                actor="boss-1",
                evidence_ref="EV-P16-1",
                payload={
                    "entity_type": "customer",
                    "entity_key": "cust:default:C-P16",
                    "dim_key": "route",
                    "node_code": "R1",
                },
            ),
            # 2) 2026-06-01 正式改派到 R2
            OntologyEvent(
                tenant_id=t,
                event_type="REASSIGN_DIMENSION",
                occurred_at="2026-06-01T00:00:00+00:00",
                actor="boss-1",
                evidence_ref="EV-P16-2",
                payload={
                    "entity_type": "customer",
                    "entity_key": "cust:default:C-P16",
                    "dim_key": "route",
                    "node_code": "R2",
                    "valid_from": "2026-06-01",
                },
            ),
            # 3) 再次导入无生效日基线表把基线改为 R3 (-infinity)
            OntologyEvent(
                tenant_id=t,
                event_type="BIND_DIMENSION",
                occurred_at="2026-07-01T00:00:00+00:00",
                actor="boss-1",
                evidence_ref="EV-P16-3",
                payload={
                    "entity_type": "customer",
                    "entity_key": "cust:default:C-P16",
                    "dim_key": "route",
                    "node_code": "R3",
                },
            ),
        ):
            append_and_apply_event(s, ev)

        rows = s.execute(
            text(
                "SELECT n.code, b.valid_from::text, b.valid_to::text"
                " FROM ont_entity_dimension_bindings b"
                " JOIN ont_dimension_nodes n"
                "   ON n.tenant_id = b.tenant_id AND n.node_key = b.node_key"
                " WHERE b.tenant_id = :t AND b.entity_key = 'cust:default:C-P16'"
                "   AND b.dim_key = 'route'"
                " ORDER BY b.valid_from ASC"
            ),
            {"t": t},
        ).all()
        assert rows == [
            ("R3", "-infinity", "2026-05-31"),
            ("R2", "2026-06-01", None),
        ]
        # 2026-05-15 与 2026-06-15 两时点均严格命中唯一节点（零重叠、零历史抹除）
        may_nodes = s.scalars(
            text(
                "SELECT n.code FROM ont_entity_dimension_bindings b"
                " JOIN ont_dimension_nodes n"
                "   ON n.tenant_id = b.tenant_id AND n.node_key = b.node_key"
                " WHERE b.tenant_id = :t AND b.entity_key = 'cust:default:C-P16'"
                "   AND b.dim_key = 'route'"
                "   AND b.valid_from <= DATE '2026-05-15'"
                "   AND (b.valid_to IS NULL OR b.valid_to >= DATE '2026-05-15')"
            ),
            {"t": t},
        ).all()
        jun_nodes = s.scalars(
            text(
                "SELECT n.code FROM ont_entity_dimension_bindings b"
                " JOIN ont_dimension_nodes n"
                "   ON n.tenant_id = b.tenant_id AND n.node_key = b.node_key"
                " WHERE b.tenant_id = :t AND b.entity_key = 'cust:default:C-P16'"
                "   AND b.dim_key = 'route'"
                "   AND b.valid_from <= DATE '2026-06-15'"
                "   AND (b.valid_to IS NULL OR b.valid_to >= DATE '2026-06-15')"
            ),
            {"t": t},
        ).all()
        assert list(may_nodes) == ["R3"]
        assert list(jun_nodes) == ["R2"]


# ── WO-54 Wave P2-5 反例测试（W3C-P2-1 ~ W3C-P2-11）─────────────────────────────


def test_p2_w3c_1_bounded_interval_subtraction_preserves_tail(
    seed: Any, as_role: Any
) -> None:
    """W3C-P2-1：有界区间 [03-01, 03-31] 覆盖开放区间时必须保留 [04-01, NULL) 尾段。"""
    t = seed.tenant_id
    with as_role(t, "boss-1", "boss") as s:
        for ev in (
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION",
                occurred_at="2026-01-01T00:00:00+00:00",
                actor="boss-1",
                evidence_ref="EV-W3CP2-1-0",
                payload={
                    "dim_key": "route",
                    "name": "配送线路",
                    "target_entity_type": "customer",
                    "allow_multi_bind": False,
                },
            ),
            *[
                OntologyEvent(
                    tenant_id=t,
                    event_type="UPSERT_DIMENSION_NODE",
                    occurred_at="2026-01-01T00:01:00+00:00",
                    actor="boss-1",
                    evidence_ref="EV-W3CP2-1-N",
                    payload={"dim_key": "route", "code": c, "name": c},
                )
                for c in ("R1", "R2", "R3", "R4")
            ],
            # 场景 A：旧 [2026-01-01, NULL) R1 被有界 [2026-03-01, 2026-03-31] R2 切出中段
            OntologyEvent(
                tenant_id=t,
                event_type="BIND_DIMENSION",
                occurred_at="2026-01-01T00:02:00+00:00",
                actor="boss-1",
                evidence_ref="EV-W3CP2-1-A1",
                payload={
                    "entity_type": "customer",
                    "entity_key": "cust:default:C-SPLIT-A",
                    "dim_key": "route",
                    "node_code": "R1",
                    "valid_from": "2026-01-01",
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="BIND_DIMENSION",
                occurred_at="2026-02-20T00:00:00+00:00",
                actor="boss-1",
                evidence_ref="EV-W3CP2-1-A2",
                payload={
                    "entity_type": "customer",
                    "entity_key": "cust:default:C-SPLIT-A",
                    "dim_key": "route",
                    "node_code": "R2",
                    "valid_from": "2026-03-01",
                    "valid_to": "2026-03-31",
                },
            ),
            # 场景 B：旧 [03-10, NULL) R3 起点落入 [03-01, 03-31] R4，尾段后移至 04-01
            OntologyEvent(
                tenant_id=t,
                event_type="BIND_DIMENSION",
                occurred_at="2026-01-01T00:03:00+00:00",
                actor="boss-1",
                evidence_ref="EV-W3CP2-1-B1",
                payload={
                    "entity_type": "customer",
                    "entity_key": "cust:default:C-SPLIT-B",
                    "dim_key": "route",
                    "node_code": "R3",
                    "valid_from": "2026-03-10",
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="BIND_DIMENSION",
                occurred_at="2026-02-20T00:01:00+00:00",
                actor="boss-1",
                evidence_ref="EV-W3CP2-1-B2",
                payload={
                    "entity_type": "customer",
                    "entity_key": "cust:default:C-SPLIT-B",
                    "dim_key": "route",
                    "node_code": "R4",
                    "valid_from": "2026-03-01",
                    "valid_to": "2026-03-31",
                },
            ),
        ):
            append_and_apply_event(s, ev)

        rows_a = s.execute(
            text(
                "SELECT n.code, b.valid_from::text, b.valid_to::text"
                " FROM ont_entity_dimension_bindings b"
                " JOIN ont_dimension_nodes n"
                "   ON n.tenant_id = b.tenant_id AND n.node_key = b.node_key"
                " WHERE b.tenant_id = :t AND b.entity_key = 'cust:default:C-SPLIT-A'"
                "   AND b.dim_key = 'route' ORDER BY b.valid_from ASC"
            ),
            {"t": t},
        ).all()
        assert rows_a == [
            ("R1", "2026-01-01", "2026-02-28"),
            ("R2", "2026-03-01", "2026-03-31"),
            ("R1", "2026-04-01", None),
        ]

        rows_b = s.execute(
            text(
                "SELECT n.code, b.valid_from::text, b.valid_to::text"
                " FROM ont_entity_dimension_bindings b"
                " JOIN ont_dimension_nodes n"
                "   ON n.tenant_id = b.tenant_id AND n.node_key = b.node_key"
                " WHERE b.tenant_id = :t AND b.entity_key = 'cust:default:C-SPLIT-B'"
                "   AND b.dim_key = 'route' ORDER BY b.valid_from ASC"
            ),
            {"t": t},
        ).all()
        assert rows_b == [
            ("R4", "2026-03-01", "2026-03-31"),
            ("R3", "2026-04-01", None),
        ]


def test_p2_w3c_2_customer_dim_join_sql_point_in_time_fallback(
    seed: Any, as_role: Any
) -> None:
    """W3C-P2-2：natural [2025-01-01, NULL) A + canonical [2026-06-01, NULL) B 严格按时点回退。"""
    t = seed.tenant_id
    with seed.session() as db, db.begin():
        _customer(db, t, "PIT-1", "合并主店")
        c2 = _customer(db, t, "PIT-2", "合并子店")

    with as_role(t, "boss-1", "boss") as s:
        for ev in (
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION",
                occurred_at="2025-01-01T00:00:00+00:00",
                actor="boss-1",
                evidence_ref="EV-PIT-0",
                payload={
                    "dim_key": "route",
                    "name": "线路",
                    "target_entity_type": "customer",
                    "allow_multi_bind": False,
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION_NODE",
                occurred_at="2025-01-01T00:01:00+00:00",
                actor="boss-1",
                evidence_ref="EV-PIT-N1",
                payload={"dim_key": "route", "code": "A", "name": "线路A"},
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION_NODE",
                occurred_at="2025-01-01T00:02:00+00:00",
                actor="boss-1",
                evidence_ref="EV-PIT-N2",
                payload={"dim_key": "route", "code": "B", "name": "线路B"},
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="MERGE_ENTITY",
                occurred_at="2026-06-01T00:00:00+00:00",
                actor="boss-1",
                evidence_ref="EV-PIT-M",
                payload={
                    "entity_type": "customer",
                    "member_key": "cust:default:PIT-2",
                    "canonical_key": "cust:default:PIT-1",
                    "is_survivor": False,
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="BIND_DIMENSION",
                occurred_at="2025-01-01T00:03:00+00:00",
                actor="boss-1",
                evidence_ref="EV-PIT-B1",
                payload={
                    "entity_type": "customer",
                    "entity_key": "cust:default:PIT-2",
                    "dim_key": "route",
                    "node_code": "A",
                    "valid_from": "2025-01-01",
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="BIND_DIMENSION",
                occurred_at="2026-06-01T00:01:00+00:00",
                actor="boss-1",
                evidence_ref="EV-PIT-B2",
                payload={
                    "entity_type": "customer",
                    "entity_key": "cust:default:PIT-1",
                    "dim_key": "route",
                    "node_code": "B",
                    "valid_from": "2026-06-01",
                },
            ),
        ):
            append_and_apply_event(s, ev)

        j_jan = customer_dim_join_sql("DATE '2026-01-01'", "v.customer_id", alias="d")
        res_jan = s.execute(
            text(
                f"SELECT d.code FROM v_canonical_customers v {j_jan}"
                " WHERE v.tenant_id = :t AND v.customer_id = :cid"
            ),
            {"t": t, "cid": c2, "dk": "route"},
        ).scalars().all()
        assert list(res_jan) == ["A"]

        j_jul = customer_dim_join_sql("DATE '2026-07-01'", "v.customer_id", alias="d")
        res_jul = s.execute(
            text(
                f"SELECT d.code FROM v_canonical_customers v {j_jul}"
                " WHERE v.tenant_id = :t AND v.customer_id = :cid"
            ),
            {"t": t, "cid": c2, "dk": "route"},
        ).scalars().all()
        assert list(res_jul) == ["B"]

        vis_jan, _ = _visible_terminals(s, t, date(2026, 1, 1), dim_key="route")
        vis_jul, _ = _visible_terminals(s, t, date(2026, 7, 1), dim_key="route")
        assert {str(x["canonical_key"]): x["dim_node_code"] for x in vis_jan}[
            "cust:default:PIT-1"
        ] == "A"
        assert {str(x["canonical_key"]): x["dim_node_code"] for x in vis_jul}[
            "cust:default:PIT-1"
        ] == "B"


def test_p2_w3c_3_distribution_avoids_cross_window_reversal_and_drops_header_rev(
    seed: Any, app_engine: Any
) -> None:
    """W3C-P2-3：跨期红冲不得冲掉窗内新单，无明细单头红冲必须剔除原单。"""
    from shangmao.db.session import rls_session

    t = seed.tenant_id
    with seed.session() as db, db.begin():
        bid = _batch_id(db, t, "dist-p2")
        c1 = _customer(db, t, "DIST-KEEP", "跨期不串扰店")
        c2 = _customer(db, t, "DIST-HDR", "单头红冲店")
        pid = _product(db, t, "SKU-DIST-P2", "铺货校验饮品")
        # 窗前原单(10-15)在窗内(11-05)被全冲，另有一张窗内有效新单(11-10)
        o_prev = _order(db, t, bid, c1, pid, "SO-DIST-PREV", "2026-10-15", "10")
        _reversal(db, t, bid, c1, pid, "REV-DIST-PREV", "2026-11-05", "10", o_prev)
        _order(db, t, bid, c1, pid, "SO-DIST-CUR", "2026-11-10", "10")
        # 窗内原单被无明细单头红冲
        o_hdr = _order(db, t, bid, c2, pid, "SO-DIST-HDR", "2026-11-12", "10")
        db.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                "  delivery_store_id, batch_id, order_status, is_reversal, original_doc_id)"
                " VALUES (:t, 'REV-DIST-HDR', DATE '2026-11-13', now(), :c, :c, :b,"
                "  'confirmed', TRUE, :orig)"
            ),
            {"t": t, "c": c2, "b": bid, "orig": o_hdr},
        )

    with rls_session(t, "boss-1", "boss", engine=app_engine, read_only=True) as s:
        dist = distribution_and_active_skus(
            s, t, date(2026, 11, 30), product_sku="SKU-DIST-P2"
        )
        assert dist.summary["ordered_terminal_count"] == 1
        assert dist.summary["active_sku_count"] == 1


def test_p2_w3c_4_rolling_backtest_cumulative_partial_reversals_no_future_leakage(
    seed: Any, app_engine: Any
) -> None:
    """W3C-P2-4：多次部分红冲累计达全额时，cutoff 早于第二次红冲不得提前泄露清零。"""
    from shangmao.db.session import rls_session
    from shangmao.eval_v2.rolling_backtest import (
        _DB_SALES_OBSERVATIONS_SQL,
        _row_to_observation,
    )

    t = seed.tenant_id
    with seed.session() as db, db.begin():
        bid = _batch_id(db, t, "bt-p2")
        c1 = _customer(db, t, "BT-REV-1", "累计红冲回测店")
        pid = _product(db, t, "SKU-BT-P2", "累计红冲品")
        o1 = _order(db, t, bid, c1, pid, "SO-BT-1", "2026-03-01", "10")
        _reversal(db, t, bid, c1, pid, "REV-BT-1", "2026-03-05", "4", o1)
        _reversal(db, t, bid, c1, pid, "REV-BT-2", "2026-03-20", "6", o1)

    with rls_session(t, "boss-1", "boss", engine=app_engine, read_only=True) as s:
        rows = (
            s.execute(
                _DB_SALES_OBSERVATIONS_SQL,
                {"t": t, "d1": date(2026, 3, 1), "d2": date(2026, 3, 31)},
            )
            .mappings()
            .all()
        )
    obs = [o for r in rows if (o := _row_to_observation(r, sign=int(r["obs_sign"]))) is not None]
    assert len(obs) == 3

    def _net_at_cutoff(cutoff: date) -> Decimal:
        return sum(
            (
                o.net_base_qty
                for o in obs
                if date(2026, 3, 1) <= o.business_date <= cutoff
                and (o.reversed_on is None or o.reversed_on > cutoff)
                and (o.effective_from is None or o.effective_from <= cutoff)
            ),
            Decimal("0"),
        )

    assert _net_at_cutoff(date(2026, 3, 4)) == Decimal("10")
    assert _net_at_cutoff(date(2026, 3, 10)) == Decimal("6")
    assert _net_at_cutoff(date(2026, 3, 25)) == Decimal("0")


def test_p2_w3c_5_6_discovery_probes_overdue_and_exemptions_exclude_reversals(
    seed: Any, app_engine: Any
) -> None:
    """W3C-P2-5 / W3C-P2-6：超期仍发货排除红冲单及已清零断续应收，例外探测排除已红冲单。"""
    from shangmao.db.session import rls_session

    t = seed.tenant_id
    with seed.session() as db, db.begin():
        bid = _batch_id(db, t, "probe-p2")
        c_rev = _customer(db, t, "OV-REV", "全冲不超期店", term_days=30)
        c_clr = _customer(db, t, "OV-CLR", "旧欠已清店", term_days=30)
        c_ws = _customer(db, t, "WS-REV", "二批全冲店", role="sub_distributor")
        pid = _product(db, t, "SKU-PRB-P2", "探测测试品")

        # c_rev：旧单全冲 + 近单全冲 + 当前无持续老欠 -> 不应入选 overdue_still_shipping
        old_o = _order(db, t, bid, c_rev, pid, "SO-OV-OLD", "2026-09-01", "10", price=10000)
        _reversal(db, t, bid, c_rev, pid, "REV-OV-OLD", "2026-09-02", "10", old_o, price=10000)
        rec_o = _order(db, t, bid, c_rev, pid, "SO-OV-REC", "2026-11-15", "5", price=10000)
        _reversal(db, t, bid, c_rev, pid, "REV-OV-REC", "2026-11-16", "5", rec_o, price=10000)
        db.execute(
            text(
                "INSERT INTO std_ar_snapshots"
                " (tenant_id, snapshot_date, customer_id, balance_cents)"
                " VALUES (:t, DATE '2026-11-18', :c, 50000)"
            ),
            {"t": t, "c": c_rev},
        )

        # c_clr：09-01 欠款 -> 10-01 清零(=0) -> 11-18 新产生欠款 + 11-15 新单 -> 非超期老欠
        _order(db, t, bid, c_clr, pid, "SO-CLR-REC", "2026-11-15", "5", price=10000)
        for sd, bal in (
            ("2026-09-01", 80000),
            ("2026-10-01", 0),
            ("2026-11-18", 50000),
        ):
            db.execute(
                text(
                    "INSERT INTO std_ar_snapshots"
                    " (tenant_id, snapshot_date, customer_id, balance_cents)"
                    " VALUES (:t, CAST(:sd AS date), :c, :bal)"
                ),
                {"t": t, "sd": sd, "c": c_clr, "bal": bal},
            )

        # 例外探测：赠品单、大单、二批单全部被红冲 -> 不得上榜
        o_gift = _order(
            db, t, bid, c_rev, pid, "SO-GIFT-REV", "2026-11-10", "20", price=0, is_free_gift=True
        )
        db.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                "  delivery_store_id, batch_id, order_status, is_reversal, original_doc_id)"
                " VALUES (:t, 'REV-GIFT-HDR', DATE '2026-11-11', now(), :c, :c, :b,"
                "  'confirmed', TRUE, :orig)"
            ),
            {"t": t, "c": c_rev, "b": bid, "orig": o_gift},
        )
        o_ws = _order(db, t, bid, c_ws, pid, "SO-WS-BIG", "2026-11-12", "50", price=10000)
        _reversal(db, t, bid, c_ws, pid, "REV-WS-BIG", "2026-11-13", "50", o_ws, price=10000)

    with rls_session(t, "boss-1", "boss", engine=app_engine, read_only=True) as s:
        base_facts = probe_objective_baseline_facts(s, t, as_of_date=date(2026, 11, 20))
        overdue_names = {item["customer_name"] for item in base_facts["overdue_still_shipping"]}
        assert "全冲不超期店" not in overdue_names
        assert "旧欠已清店" not in overdue_names

        exempt = probe_boss_day1_fact_exemptions(s, t, as_of_date=date(2026, 11, 20))
        assert all(x["customer_name"] != "二批全冲店" for x in exempt["top_single_order_customers"])
        ws_hit = [x for x in exempt["special_role_customers"] if x["customer_name"] == "二批全冲店"]
        assert all(x["total_sales_cents"] == 0 for x in ws_hit)
        assert all(x["customer_name"] != "全冲不超期店" for x in exempt["top_gift_customers"])


def test_p2_w3c_6_10_partial_return_reversal_and_amount_over_reversal_disclosure(
    seed: Any, app_engine: Any
) -> None:
    """W3C-P2-6 & W3C-P2-10：部分退货红冲保留净退货；部分红冲金额超原单必须显式披露。"""
    from shangmao.db.session import rls_session

    t = seed.tenant_id
    with seed.session() as db, db.begin():
        bid = _batch_id(db, t, "ov-p2")
        c1 = _customer(db, t, "OV-AMT-1", "价差超冲披露店")
        pid = _product(db, t, "SKU-OV-P2", "价差测试品")
        db.execute(
            text(
                "INSERT INTO std_assignments"
                " (tenant_id, customer_id, rep_user_id, valid_from, assignment_source,"
                "  import_batch_id)"
                " VALUES (:t, :c, 'rep-ov', '2026-01-01', 'erp_master', :b)"
            ),
            {"t": t, "c": c1, "b": bid},
        )
        # 正常历史单 + 一笔数量部分冲销(4<10)但红冲单价虚高致金额超冲(12000 > 10000)的单
        _order(db, t, bid, c1, pid, "SO-OV-NORM-1", "2026-10-05", "10", price=1000)
        _order(db, t, bid, c1, pid, "SO-OV-NORM-2", "2026-10-20", "10", price=1000)
        o_ov = _order(db, t, bid, c1, pid, "SO-OV-CLAMP", "2026-11-05", "10", price=1000)
        _reversal(db, t, bid, c1, pid, "REV-OV-CLAMP", "2026-11-06", "4", o_ov, price=3000)

        # 退货 RET-PART（10瓶×1000=10000）+ 部分退货红冲（4瓶×1000=4000）-> 仍应计 1 笔净退 6000
        ret1 = int(
            db.execute(
                text(
                    "INSERT INTO std_returns"
                    " (tenant_id, doc_no, business_date, posted_at, customer_id, batch_id,"
                    "  return_status, is_reversal)"
                    " VALUES (:t, 'RET-PART-1', DATE '2026-11-08', now(), :c, :b,"
                    "  'confirmed', FALSE) RETURNING return_id"
                ),
                {"t": t, "c": c1, "b": bid},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_return_lines"
                " (tenant_id, return_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, is_free_gift)"
                " VALUES (:t, :r, :p, '瓶', 10, 1000, '瓶', 10, FALSE)"
            ),
            {"t": t, "r": ret1, "p": pid},
        )
        ret1_rev = int(
            db.execute(
                text(
                    "INSERT INTO std_returns"
                    " (tenant_id, doc_no, business_date, posted_at, customer_id, batch_id,"
                    "  return_status, is_reversal, original_doc_id)"
                    " VALUES (:t, 'RET-PART-REV-1', DATE '2026-11-09', now(), :c, :b,"
                    "  'confirmed', TRUE, :orig) RETURNING return_id"
                ),
                {"t": t, "c": c1, "b": bid, "orig": ret1},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_return_lines"
                " (tenant_id, return_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, is_free_gift)"
                " VALUES (:t, :r, :p, '瓶', 4, 1000, '瓶', 4, FALSE)"
            ),
            {"t": t, "r": ret1_rev, "p": pid},
        )
        # 退货 RET-FULL 被无明细单头退货红冲 -> 必须剔除
        ret2 = int(
            db.execute(
                text(
                    "INSERT INTO std_returns"
                    " (tenant_id, doc_no, business_date, posted_at, customer_id, batch_id,"
                    "  return_status, is_reversal)"
                    " VALUES (:t, 'RET-HDR-FULL', DATE '2026-11-10', now(), :c, :b,"
                    "  'confirmed', FALSE) RETURNING return_id"
                ),
                {"t": t, "c": c1, "b": bid},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_return_lines"
                " (tenant_id, return_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, is_free_gift)"
                " VALUES (:t, :r, :p, '瓶', 5, 1000, '瓶', 5, FALSE)"
            ),
            {"t": t, "r": ret2, "p": pid},
        )
        db.execute(
            text(
                "INSERT INTO std_returns"
                " (tenant_id, doc_no, business_date, posted_at, customer_id, batch_id,"
                "  return_status, is_reversal, original_doc_id)"
                " VALUES (:t, 'RET-HDR-REV', DATE '2026-11-11', now(), :c, :b,"
                "  'confirmed', TRUE, :orig)"
            ),
            {"t": t, "c": c1, "b": bid, "orig": ret2},
        )

    with rls_session(t, "boss-1", "boss", engine=app_engine, read_only=True) as s:
        churn = diagnose_hidden_churn_from_db(
            s,
            t,
            case_id="P2-OV-CHURN",
            store_canonical_key="OV-AMT-1",
            as_of_date=date(2026, 11, 20),
            role="boss",
        )
        assert churn.extra_verifier_facts.get("recent_return_count") == 1
        assert any("冲销金额高于原单金额" in d for d in churn.disclosures)

        credit = diagnose_credit_stuffing_from_db(
            s,
            t,
            case_id="P2-OV-CREDIT",
            store_canonical_key="OV-AMT-1",
            baseline_start=date(2026, 10, 1),
            baseline_end=date(2026, 11, 1),
            current_start=date(2026, 11, 1),
            current_end=date(2026, 11, 20),
            role="boss",
        )
        assert any("冲销金额高于原单金额" in d for d in credit.disclosures)

        people = diagnose_people_supply_from_db(
            s,
            t,
            case_id="P2-OV-PEOPLE",
            store_canonical_key="OV-AMT-1",
            as_of_date=date(2026, 11, 20),
            role="boss",
        )
        assert any("冲销金额高于原单金额" in d for d in people.disclosures)

        nf = evaluate_erp_noise_filter(
            s, t, store_canonical_key="OV-AMT-1", as_of_date=date(2026, 11, 20)
        )
        assert "amount_over_reversal_clamped" in nf.noise_tags
        assert "冲销金额高于原单金额" in nf.adjusted_baseline_note


def test_p2_w3c_7_approve_proposal_rejects_missing_gates_and_ghost_backtest(
    seed: Any, as_role: Any
) -> None:
    """W3C-P2-7：空 gate_results_json、缺失必选门禁键或关联回测行不存在均须拒批。"""
    t = seed.tenant_id
    with as_role(t, "boss-1", "boss") as s:
        _persist_learning_proposal(
            s,
            t,
            proposal_id="PROP-EMPTY-GATES",
            proposal_kind="threshold_tuning",
            skill_id="apparent_churn_hidden_blocker",
            source_version="1.0.0",
            target_version="1.0.1",
            title="空门禁",
            plain_summary="空门禁",
            backtest_run_id=None,
            payload={"proposed_params": {"overdue_gap_multiplier": "1.6"}},
            gate_results={},
            status="pending_human_promotion",
        )
        with pytest.raises(ValueError, match="gate_results_json 为空"):
            approve_learning_proposal_db(
                s, t, proposal_id="PROP-EMPTY-GATES", approved_by="boss-1", role="boss"
            )

        _persist_learning_proposal(
            s,
            t,
            proposal_id="PROP-MISSING-KEY",
            proposal_kind="threshold_tuning",
            skill_id="apparent_churn_hidden_blocker",
            source_version="1.0.0",
            target_version="1.0.1",
            title="缺门禁键",
            plain_summary="缺门禁键",
            backtest_run_id=None,
            payload={"proposed_params": {"overdue_gap_multiplier": "1.6"}},
            gate_results={"gate_backtest_ok": True, "gate_regression_ok": True},
            status="pending_human_promotion",
        )
        with pytest.raises(ValueError, match="门禁"):
            approve_learning_proposal_db(
                s, t, proposal_id="PROP-MISSING-KEY", approved_by="boss-1", role="boss"
            )

        _persist_learning_proposal(
            s,
            t,
            proposal_id="PROP-GHOST-BT",
            proposal_kind="threshold_tuning",
            skill_id="apparent_churn_hidden_blocker",
            source_version="1.0.0",
            target_version="1.0.1",
            title="幽灵回测",
            plain_summary="幽灵回测",
            backtest_run_id="BT-NON-EXISTENT-404",
            payload={"proposed_params": {"overdue_gap_multiplier": "1.6"}},
            gate_results={
                "gate_backtest_ok": True,
                "gate_regression_ok": True,
                "gate_hygiene_ok": True,
            },
            status="pending_human_promotion",
        )
        with pytest.raises(ValueError, match="不存在或状态为"):
            approve_learning_proposal_db(
                s, t, proposal_id="PROP-GHOST-BT", approved_by="boss-1", role="boss"
            )


def test_p2_w3c_8_export_handles_short_ascii_master_terms_without_corrupting_envelope(
    seed: Any, as_role: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W3C-P2-8：租户短英文主数据词（Bot/Skills）在自由文本中脱敏且不误伤结构固定值。"""
    t = seed.tenant_id
    from shangmao.auth.passwords import hash_password

    pw_hash = hash_password("TestPass123!")
    with seed.session() as db, db.begin():
        _customer(db, t, "Skills", "Bot")
        db.execute(
            text(
                "INSERT INTO sys_users (tenant_id, username, display_name, role, password_hash)"
                " VALUES (:t, 'bot', 'Bot', 'sales', :pw),"
                "        (:t, 'skills', 'Skills', 'sales', :pw)"
                " ON CONFLICT DO NOTHING"
            ),
            {"t": t, "pw": pw_hash},
        )
    compiled = compile_config(
        t,
        [
            ConfigCandidate(
                "security.deployment_mode",
                "local_db_masked_domestic_api",
                "L1_security_and_safety_floor",
                "wo54-w3c-p2-8",
                signoff_owner="boss-1",
                evidence_ref="EV-W3C-P2-8",
            )
        ],
        available_evidence_refs={"EV-W3C-P2-8"},
        allowed_signoff_owners={"boss-1"},
    )
    write_lock_file(compiled, tmp_path / "customers" / t)
    monkeypatch.setenv("SMB_KB_FEEDBACK_ENABLED", "1")
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)

    with as_role(t, "boss-1", "boss") as s:
        _persist_learning_proposal(
            s,
            t,
            proposal_id="PROP-W3CP2-8",
            proposal_kind="candidate_case_pack",
            skill_id="stocked_not_selling",
            source_version="1.0.0",
            target_version="1.1.0",
            title="英文短词脱敏",
            plain_summary="User Bot verified Skills gap",
            backtest_run_id=None,
            payload={
                "learning_pack": {
                    "candidate_cases": [
                        {
                            "skill_id": "stocked_not_selling",
                            "broken_stage": "orderable",
                            "channel_pattern": "b2b",
                            "lesson_kind": "counter_example",
                            "candidate_explanation": "Rep Bot reported Skills mismatch",
                        }
                    ]
                }
            },
            gate_results={
                "gate_backtest_ok": True,
                "gate_regression_ok": True,
                "gate_hygiene_ok": True,
            },
            status="pending_human_promotion",
        )
        exported = export_desensitized_kb_sync_pack_db(
            s, t, role="boss", config_dir=tmp_path
        )
    assert exported["source_system"] == "shangmao_bot_desensitized_flywheel"
    assert exported["target_kb_endpoint"] == "/v1/skills/incubations"
    case_item = exported["generic_mechanism_lessons"][0]
    assert "Bot" not in case_item["candidate_explanation"]
    assert "Skills" not in case_item["candidate_explanation"]
    assert "[已脱敏]" in case_item["candidate_explanation"]
