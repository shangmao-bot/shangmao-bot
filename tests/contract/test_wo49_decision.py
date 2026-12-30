"""经营判断回归。所有用例使用合成单据、RLS 会话和独立租户。"""

import json
import shutil
import subprocess
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from shangmao.actions import (
    create_action_from_signal,
    get_role_home_today_todos,
    upsert_signal_event,
    verify_and_close_action,
)
from shangmao.auth.viewer import ViewerContext
from shangmao.db.session import rls_session
from shangmao.diagnosis.growth_skills import (
    diagnose_credit_stuffing_from_db,
    diagnose_hidden_churn_from_db,
)
from shangmao.finance.fee_ledger import safe_fee_totals
from shangmao.finance.rebate_tier_tracker import (
    BrandRebateProtocol,
    RebateTierStep,
    evaluate_brand_rebate_tiers_db,
)
from shangmao.finance.v2_wave1 import evaluate_self_funded_campaign_roi, upsert_v2_fee_entry
from shangmao.instance import init_instance
from shangmao.reconcile.safety_floor import evaluate_safety_floor
from shangmao.scheduler.jobs import _persist_safety_alerts, _run_growth_risk_patrol
from shangmao.targets.models import (
    BrandPlanUpsertRequest,
    FeeClaimUpsertRequest,
    classify_target_period,
)
from shangmao.targets.service import (
    query_target_profit_overview,
    upsert_brand_plan,
    upsert_fee_claim,
)
from tests.contract.test_target_profit_api_contract import _basic, _client_for, _csrf_headers
from tests.contract.test_target_profit_engine_contract import (
    _seed_batch,
    _seed_customer,
    _seed_order,
    _seed_order_line,
    _seed_product,
)


def test_campaign_scope_voucher_and_claim_extensions(seed, as_role, tmp_path, monkeypatch):
    t = seed.tenant_id
    with seed.session() as db:
        batch = _seed_batch(db, t, "campaign")
        customer = _seed_customer(db, t, "甲店")
        pid = _seed_product(db, t, "SKU-A", "A", "测试", 600, ["brand:A"])
        other = _seed_product(db, t, "SKU-B", "B", "其他", 600, ["brand:B"])
        for day, qty in (("2026-10-10", 31), ("2026-11-11", 1), ("2026-12-01", 1)):
            oid = _seed_order(db, t, batch, customer, day, day)
            _seed_order_line(db, t, oid, pid, qty, 1000, 600)
            if qty == 31:
                rev = _seed_order(
                    db,
                    t,
                    batch,
                    customer,
                    "REV",
                    day,
                    status="pending_confirmation",
                    is_reversal=True,
                    original_doc_id=oid,
                )
                _seed_order_line(db, t, rev, pid, qty, 1000, 600)
            if day == "2026-12-01":
                _seed_order_line(db, t, oid, other, 100, 1000, 600)
        db.execute(
            text(
                "UPDATE sync_batches SET data_cutoff_at = '2026-12-01T23:59:59+08:00'"
                " WHERE tenant_id = :t AND batch_id = :b"
            ),
            {"t": t, "b": batch},
        )
        db.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status, reason)"
                " SELECT :t, :b, d, day::date, 'complete', 'campaign test full coverage'"
                " FROM (VALUES ('sales_lines'), ('returns')) AS domains(d)"
                " CROSS JOIN generate_series(DATE '2026-10-01', DATE '2026-12-01', '1 day') AS day"
            ),
            {"t": t, "b": batch},
        )
        db.commit()
    init_instance(tmp_path / "instance")
    with _client_for(t, "fin", "finance", tmp_path / "instance", monkeypatch) as client:
        args = {
            "campaign_id": "WEB",
            "campaign_period": "2026-11",
            "baseline_period": "2026-10",
            "t_plus_days": 1,
            "product_ids": [pid],
            "customer_ids": [customer],
        }
        path = "/api/v2/finance/self-funded-roi"
        missing = client.get(path, headers=_basic("fin"), params=args)
        assert missing.json()["health_status"] == "not_computable_missing_campaign_fees"
        claim = {
            "period": "2026-11",
            "counterparty": "甲厂",
            "item_name": "线上申报",
            "campaign_id": "WEB",
            "create_only": True,
            "advanced_cents": 1000,
        }
        resp = client.post(
            "/api/workbench/target-profit/fee-claims", headers=_csrf_headers("fin"), json=claim
        )
        assert resp.status_code == 200
        assert resp.json()["entry_id"] > 0
        pending = client.get(path, headers=_basic("fin"), params=args)
        assert pending.json()["self_funded_advanced_cents"] == 1000
        assert pending.json()["roi"] is None
        with as_role(t, "fin", "finance") as fin_s:
            upsert_v2_fee_entry(
                fin_s,
                t,
                "2026-11",
                "甲厂",
                "线上申报",
                advanced_cents=1000,
                campaign_id="WEB",
                voucher_no="V-WEB-1",
                voucher_amount_cents=1000,
                evidence_status="complete",
                unique_offset_target="platform_or_promo_expense",
            )
        linked = client.get(path, headers=_basic("fin"), params=args)
        assert linked.json()["self_funded_advanced_cents"] == 1000
        assert Decimal(linked.json()["roi"]) == 0
    with as_role(t, "fin", "finance") as s:
        args = {
            "campaign_id": "CAM",
            "campaign_period": "2026-11",
            "baseline_period": "2026-10",
            "t_plus_days": 1,
        }
        viewer = ViewerContext(t, "fin", "finance", False)
        req = {
            "period": "2026-11",
            "counterparty": "甲厂",
            "item_name": "端架",
            "advanced_cents": 1000,
        }
        claim = FeeClaimUpsertRequest(**req, campaign_id="CAM", create_only=True)
        upsert_fee_claim(s, viewer, claim)
        with pytest.raises(ValueError, match="未覆盖"):
            upsert_fee_claim(s, viewer, claim)
        unverified_scoped = evaluate_self_funded_campaign_roi(s, t, **args, product_ids=[pid])
        assert unverified_scoped.roi is None
        upsert_v2_fee_entry(
            s,
            t,
            "2026-11",
            "甲厂",
            "端架",
            advanced_cents=1000,
            campaign_id="CAM",
            voucher_no="V-CAM-1",
            voucher_amount_cents=1000,
            evidence_status="complete",
            unique_offset_target="platform_or_promo_expense",
        )
        whole = evaluate_self_funded_campaign_roi(s, t, **args)
        scoped = evaluate_self_funded_campaign_roi(s, t, **args, product_ids=[pid])
        assert whole.roi is None
        assert whole.review_uplift_gross_profit_cents == 40000
        assert scoped.self_funded_advanced_cents == 1000
        assert scoped.roi == 0
        assert scoped.baseline.gross_profit_cents == 12400

        upsert_v2_fee_entry(
            s,
            t,
            "2026-11",
            "甲厂",
            "端架",
            advanced_cents=1000,
            campaign_id="CAM",
            is_shared_ka_fee=True,
            lifecycle_state="reconciled",
            invoice_discount_type="current_order_price_support",
        )
        upsert_fee_claim(s, viewer, FeeClaimUpsertRequest(**req, claimed_cents=800))
        assert s.execute(
            text(
                "SELECT campaign_id, lifecycle_state, is_shared_ka_fee,"
                " invoice_discount_type, claimed_cents"
                " FROM fin_fee_ledger WHERE tenant_id=:t AND item_name='端架'"
            ),
            {"t": t},
        ).one() == ("CAM", "reconciled", True, "current_order_price_support", 800)

        for item in ("活动费", "地堆"):
            upsert_v2_fee_entry(
                s,
                t,
                "2026-11",
                "甲厂",
                item,
                campaign_id="CAM",
                advanced_cents=500,
                voucher_no="V",
                voucher_amount_cents=450,
                confirmed_comp_cents=450,
                unique_offset_target="platform_or_promo_expense",
            )
        invalid = evaluate_self_funded_campaign_roi(s, t, **args, product_ids=[pid])
        assert invalid.roi is None
        assert invalid.health_status == "not_computable_unverified_fees"
        assert invalid.self_funded_confirmed_comp_cents == 0
        assert invalid.self_funded_net_investment_cents == 1000


# 与实际业务函数共用同一 PG 触发器。直接提交 JSON，单独验证数据库层重算。
_DIRECT_CLOSE = text(
    "UPDATE act_action_records SET status='verified_closed', closed_at=now(), closed_by='fin',"
    " verification_evidence=CAST(:proof AS jsonb) WHERE tenant_id=:t AND action_id=:aid"
)


def test_payment_action_requires_original_reconciled_payment(seed, as_role):
    t = seed.tenant_id
    with seed.session() as db:
        day = db.scalar(text("SELECT (now() AT TIME ZONE 'Asia/Shanghai')::date"))
        batch = _seed_batch(db, t, "pay")
        customer = _seed_customer(db, t, "甲店")
        order = _seed_order(db, t, batch, customer, "SO", day.isoformat())
        pid = _seed_product(db, t, "SKU-A", "A", "测试", 600, ["brand:A"])
        _seed_order_line(db, t, order, pid, 1000, 1000, 600)
        for doc_no in ("PAY", "OTHER"):
            payment = db.scalar(
                text(
                    "INSERT INTO std_payments"
                    " (tenant_id,doc_no,business_date,posted_at,customer_id,amount_cents,batch_id)"
                    " VALUES (:t,:doc,:d,now(),:c,500000,:b) RETURNING payment_id"
                ),
                {"t": t, "doc": doc_no, "d": day, "c": customer, "b": batch},
            )
            if doc_no == "PAY":
                original = payment
            else:
                db.execute(
                    text(
                        "INSERT INTO std_payment_allocations"
                        " (tenant_id,payment_id,order_id,amount_cents)"
                        " VALUES (:t,:p,:o,500000)"
                    ),
                    {"t": t, "p": payment, "o": order},
                )
        db.commit()
    with as_role(t, "fin", "finance") as s:
        alerts = [
            a
            for a in evaluate_safety_floor(s, t, as_of_date=day).alerts
            if a.invariant_id.startswith("sf_02")
        ]
        ids, failures, *_ = _persist_safety_alerts(s, t, day, alerts)
        assert len(ids) == 1
        assert not failures
        act = create_action_from_signal(
            s,
            t,
            signal_id=ids[0],
            card_id="SC-08",
            selected_option="opt_match_unallocated",
            owner_user_id="fin",
            due_date=day,
            as_of_date=day,
            unlocked_capability_bits=set(),
        )
        proof = {
            "doc_type": "payment",
            "erp_doc_nos": ["PAY"],
            "verified_at": day.isoformat(),
            "confidence_tier": "level_a_erp_verified",
        }
        with (
            pytest.raises(IntegrityError, match="Level A payment evidence not reconciled"),
            s.begin_nested(),
        ):
            s.execute(_DIRECT_CLOSE, {"t": t, "aid": act.action_id, "proof": json.dumps(proof)})
        with pytest.raises(ValueError, match="不接受单据类型"):
            verify_and_close_action(
                s,
                t,
                action_id=act.action_id,
                closed_by="fin",
                as_of_date=day,
                evidence={
                    "erp_doc_nos": ["SO"],
                    "doc_type": "sales_order",
                    "verified_at": day.isoformat(),
                },
            )
        for dtype, doc in (("payment", "OTHER"), ("payment", "PAY")):
            with pytest.raises(ValueError, match="核销"):
                verify_and_close_action(
                    s,
                    t,
                    action_id=act.action_id,
                    closed_by="fin",
                    as_of_date=day,
                    evidence={
                        "erp_doc_nos": [doc],
                        "doc_type": dtype,
                        "verified_at": day.isoformat(),
                    },
                )
    with seed.session() as db:
        db.execute(
            text(
                "INSERT INTO std_payment_allocations"
                " (tenant_id,payment_id,order_id,amount_cents)"
                " VALUES (:t,:p,:o,500000)"
            ),
            {"t": t, "p": original, "o": order},
        )
        db.commit()
    with as_role(t, "fin", "finance") as s:
        result = verify_and_close_action(
            s,
            t,
            action_id=act.action_id,
            closed_by="fin",
            as_of_date=day,
            evidence={
                "erp_doc_nos": ["PAY"],
                "doc_type": "payment",
                "verified_at": day.isoformat(),
            },
        )
        assert result.signal_closed


@pytest.mark.parametrize("uplift", [0, 1])
def test_net_sales_requires_real_improvement_with_price_tagged_gifts(seed, as_role, uplift):
    t = seed.tenant_id
    with seed.session() as db:
        day = db.scalar(text("SELECT (now() AT TIME ZONE 'Asia/Shanghai')::date"))
        batch = _seed_batch(db, t, "gift")
        customer = _seed_customer(db, t, "甲店")
        pid = _seed_product(db, t, "SKU-A", "A", "测试", 600, ["brand:A"])
        for age, qty, gift in ((8, 1, False), (3, 1 + uplift, False), (2, 9, True)):
            order = _seed_order(
                db, t, batch, customer, str(age), (day - timedelta(days=age)).isoformat()
            )
            _seed_order_line(db, t, order, pid, qty, 1000, 600, is_gift=gift)
        db.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status) "
                "SELECT :t, :b, 'returns', d::date, 'complete' "
                "FROM generate_series(:d1, :d2, INTERVAL '1 day') AS d"
            ),
            {"t": t, "b": batch, "d1": day - timedelta(days=14), "d2": day},
        )
        db.commit()
    with as_role(t, "fin", "finance") as s:
        sig = upsert_signal_event(
            s,
            t,
            dedup_key="new",
            signal_code="S6",
            entity_type="product",
            entity_id="SKU-A",
            severity="high",
            title="新品跟踪",
            detail="复购观察",
        )
        act = create_action_from_signal(
            s,
            t,
            signal_id=sig.signal_id,
            card_id="SC-06",
            selected_option="opt_focus_seed_stores",
            owner_user_id="ops",
            due_date=day,
            as_of_date=day,
            unlocked_capability_bits={"net_sales_ready"},
        )
        s.commit()
    seed.backdate_action(
        act.action_id,
        f"{(day - timedelta(days=6)).isoformat()}T00:00:00+08:00",
    )
    with as_role(t, "fin", "finance") as s:
        args = {
            "action_id": act.action_id,
            "closed_by": "fin",
            "as_of_date": day,
            "evidence": {"metric_key": "net_sales_cents", "observation_window_days": 7},
        }
        # 若将赠品按标价计入实销，观测值会虚增 9000 分。
        proof = {
            **args["evidence"],
            "computed_by_server": True,
            "as_of_date": day.isoformat(),
            "confidence_tier": "level_b_indirect_observation",
            "baseline_value": 1000,
            "observed_value": (10 + uplift) * 1000,
        }
        with (
            pytest.raises(IntegrityError, match="Level B observation values do not match"),
            s.begin_nested(),
        ):
            s.execute(_DIRECT_CLOSE, {"t": t, "aid": act.action_id, "proof": json.dumps(proof)})
        if not uplift:
            with pytest.raises(ValueError, match="未达改善"):
                verify_and_close_action(s, t, **args)
        else:
            result = verify_and_close_action(s, t, **args)
            assert result.signal_closed
            assert result.action.verification_evidence["observed_value"] == 2000


def test_rebate_tier_excludes_gift_refund_and_future_reversal(seed, as_role):
    t = seed.tenant_id
    with seed.session() as db:
        batch = _seed_batch(db, t, "rebate")
        customer = _seed_customer(db, t, "甲店")
        pid = _seed_product(db, t, "SKU-A", "A", "测试", 600, ["brand:A"])
        order = _seed_order(db, t, batch, customer, "SO", "2026-11-10")
        _seed_order_line(db, t, order, pid, 10, 1000, 600)
        rev = _seed_order(
            db, t, batch, customer, "REV", "2026-11-28", is_reversal=True, original_doc_id=order
        )
        _seed_order_line(db, t, rev, pid, 10, 1000, 600)
        rid = db.scalar(
            text(
                "INSERT INTO std_returns (tenant_id,doc_no,business_date,posted_at,"
                "customer_id,batch_id,return_status)"
                " VALUES (:t,'RT','2026-11-17',now(),:c,:b,'confirmed') RETURNING return_id"
            ),
            {"t": t, "c": customer, "b": batch},
        )
        db.execute(
            text(
                "INSERT INTO std_return_lines"
                " (tenant_id,return_id,product_id,trade_unit,trade_qty,"
                "trade_unit_price_cents,base_unit,base_qty,is_free_gift)"
                " VALUES (:t,:r,:p,'件',1,1000,'件',1,TRUE)"
            ),
            {"t": t, "r": rid, "p": pid},
        )
        db.execute(
            text(
                "UPDATE sync_batches SET data_cutoff_at = '2026-11-30T23:59:59+08:00'"
                " WHERE tenant_id = :t AND batch_id = :b"
            ),
            {"t": t, "b": batch},
        )
        db.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status, reason)"
                " SELECT :t, :b, d, day::date, 'complete', 'rebate full Nov coverage'"
                " FROM (VALUES ('sales_lines'), ('returns')) AS domains(d)"
                " CROSS JOIN generate_series(DATE '2026-11-01', DATE '2026-11-30', '1 day') AS day"
            ),
            {"t": t, "b": batch},
        )
        db.commit()
    proto = BrandRebateProtocol(
        brand="A",
        period="2026-11",
        written_protocol_ref="TEST",
        valid_from=date(2026, 11, 1),
        valid_to=date(2026, 11, 30),
        protocol_basis="erp_net_sales",
        tiers=(RebateTierStep(10000, Decimal("0.05")),),
    )
    with as_role(t, "fin", "finance") as s:
        for day, amount in ((20, 10000), (29, 0)):
            result = evaluate_brand_rebate_tiers_db(
                s, t, protocols=[proto], as_of_date=date(2026, 11, day)
            )[0]
            assert (
                result.achieved_cents == amount
            )
            assert (
                result.current_accrued_rebate_cents == amount // 20
            )


def test_target_audit_missing_cost_and_unattributed_return(seed, as_role):
    """F07/F16/F17：无行成本标 missing_cost，单头已确认退货令净销不可归因。"""
    t = seed.tenant_id
    with seed.session() as db:
        batch = _seed_batch(db, t, "target")
        customer = _seed_customer(db, t, "甲店")
        pid = _seed_product(db, t, "SKU-A", "A", "测试", 600, ["brand:A"])
        oid = _seed_order(db, t, batch, customer, "SO1", "2026-11-01")
        _seed_order_line(db, t, oid, pid, 90, 1000, None)
        oid2 = _seed_order(db, t, batch, customer, "SO2", "2026-11-19")
        _seed_order_line(db, t, oid2, pid, 10, 1000, 600)
        db.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status)"
                " SELECT :t, :b, 'returns', d::date, 'complete'"
                " FROM generate_series(DATE '2026-11-01', DATE '2026-11-21', INTERVAL '1 day') AS d"
            ),
            {"t": t, "b": batch},
        )
        db.commit()
    viewer = ViewerContext(t, "fin", "finance", False)
    period = classify_target_period(
        period_start="2026-11-01",
        period_end="2026-11-21",
        as_of_date="2026-11-20",
        window_mode="7d",
        today_sh=date(2026, 11, 20),
    )
    with as_role(t, "fin", "finance") as s:
        upsert_brand_plan(
            s,
            viewer,
            BrandPlanUpsertRequest(
                period="2026-11",
                brand_key="tag:A",
                brand_display="A",
                target_basis="net_sales",
                target_amount_cents=100000,
                std_front_gm_bps=2000,
            ),
        )
        data = query_target_profit_overview(s, viewer, period)
        brand = data.brands[0]
        assert brand.completion_pct == 100
        assert brand.remaining_cents == 0
        assert brand.margin_gap_cents is None
        assert brand.cost_coverage_status == "partial"
        assert brand.risk_code == "missing_cost"
        assert data.kpi["incomplete_brand_count"] == 1
    with seed.session() as db:
        db.execute(
            text(
                "INSERT INTO std_returns"
                " (tenant_id,doc_no,business_date,posted_at,customer_id,batch_id,"
                "return_status,header_return_amount_cents)"
                " VALUES (:t,'RT','2026-11-17',now(),:c,:b,'confirmed',9500)"
            ),
            {"t": t, "c": customer, "b": batch},
        )
        db.commit()
    with as_role(t, "fin", "finance") as s:
        data = query_target_profit_overview(s, viewer, period)
        brand = data.brands[0]
        assert brand.completion_pct is None
        assert brand.net_sales_cents is None
        assert data.target_period_status == "partial"
        assert data.unattributed_return_cents == 9500
        assert data.kpi["total_net_sales_cents"] == 90500


def test_credit_stuffing_unrelated_store_payment_not_verifier_fact(seed, app_engine):
    """WO-49：无关门店收款不参与 STORE-A 判定，缺本期收款时判 provisional_insufficient_data。"""
    t = seed.tenant_id
    with seed.session() as db:
        batch = _seed_batch(db, t, "wo49")
        customer = _seed_customer(db, t, "甲店")
        pid = _seed_product(db, t, "SKU-A", "A", "测试", 600, ["brand:A"])
        for doc_no, day in (
            ("ORDER-0", "2026-11-19"),
            ("ORDER-1", "2026-11-11"),
            ("BASE", "2026-10-11"),
        ):
            oid = _seed_order(db, t, batch, customer, doc_no, day)
            _seed_order_line(db, t, oid, pid, 10, 1000, 600)
        db.execute(
            text("UPDATE std_customers SET external_code='STORE-A' WHERE tenant_id=:t"),
            {"t": t},
        )
        other = _seed_customer(db, t, "乙店")
        db.execute(
            text(
                "INSERT INTO std_payments"
                " (tenant_id,doc_no,business_date,posted_at,customer_id,amount_cents,batch_id)"
                " VALUES (:t,'PAY-OTHER','2026-10-10',now(),:c,500000,:b)"
            ),
            {"t": t, "c": other, "b": batch},
        )
        db.commit()
    with rls_session(t, "fin", "finance", engine=app_engine, read_only=True) as ro:
        cr = diagnose_credit_stuffing_from_db(
            ro,
            t,
            case_id="PROBE",
            store_canonical_key="STORE-A",
            baseline_start=date(2026, 9, 22),
            baseline_end=date(2026, 10, 22),
            current_start=date(2026, 10, 22),
            current_end=date(2026, 11, 21),
            role="finance",
        )
    assert cr.current_judgment.status == "provisional_insufficient_data"
    assert "period_payment_cents" not in cr.extra_verifier_facts
    assert "period_return_cents" not in cr.extra_verifier_facts
    ev = next(e for e in cr.case_evidence if e.evidence_id == "EV-CS-CUR")
    assert ev.record_id == "ORDER-0"
    assert ev.business_date == date(2026, 11, 19)


def test_customer_patrol_payment_closes_only_after_allocation(seed, as_role, tmp_path, monkeypatch):
    t = seed.tenant_id
    with seed.session() as db:
        day = db.scalar(text("SELECT (now() AT TIME ZONE 'Asia/Shanghai')::date"))
        batch = _seed_batch(db, t, "patrol")
        cid = _seed_customer(db, t, "甲店")
        db.execute(
            text("UPDATE std_customers SET external_code='STORE-A' WHERE tenant_id=:t"), {"t": t}
        )
        pid = _seed_product(db, t, "SKU-A", "A", "测试", 600, ["brand:A"])
        for age in (45, 10, 2):
            oid = _seed_order(
                db, t, batch, cid, f"SO-{age}", (day - timedelta(days=age)).isoformat()
            )
            _seed_order_line(db, t, oid, pid, 10, 1000, 600)
        replaced = _seed_order(db, t, batch, cid, "VOID", (day - timedelta(days=1)).isoformat())
        _seed_order_line(db, t, replaced, pid, 10, 1000, 600)
        rev = _seed_order(
            db, t, batch, cid, "REV", day.isoformat(), is_reversal=True, original_doc_id=replaced
        )
        _seed_order_line(db, t, rev, pid, 10, 1000, 600)
        payment = db.scalar(
            text(
                "INSERT INTO std_payments"
                " (tenant_id,doc_no,business_date,posted_at,customer_id,amount_cents,batch_id)"
                " VALUES (:t,'PAY',:d,now(),:c,10000,:b) RETURNING payment_id"
            ),
            {"t": t, "d": day, "c": cid, "b": batch},
        )
        db.execute(
            text("""
            INSERT INTO sync_batch_coverage (tenant_id,batch_id,domain,business_date,status,reason)
            SELECT :t,:b,'returns',d::date,'complete','synthetic'
            FROM generate_series(CAST(:day AS date)-29,CAST(:day AS date),'1 day') d
        """),
            {"t": t, "b": batch, "day": day},
        )
        db.commit()
    with as_role(t, "fin", "finance") as s:
        ids, rows, notes = _run_growth_risk_patrol(s, t, day)
        assert rows, notes
        assert rows[0]["signal_code"] == "sf_02", notes
        kwargs = {
            "role": "finance",
            "user_id": "fin",
            "as_of_date": day,
            "unlocked_capability_bits": set(),
        }
        todo = get_role_home_today_todos(s, t, **kwargs).items[0]
        assert todo.card_id == "SC-08"
        assert todo.evidence_docs == ("SO-2",)
        act = create_action_from_signal(
            s,
            t,
            signal_id=ids[0],
            card_id="SC-08",
            selected_option="opt_check_payment_terms",
            owner_user_id="fin",
            due_date=day,
            as_of_date=day,
            unlocked_capability_bits=set(),
        )
        args = {
            "action_id": act.action_id,
            "closed_by": "fin",
            "as_of_date": day,
            "evidence": {
                "doc_type": "payment",
                "erp_doc_nos": ["PAY"],
                "verified_at": day.isoformat(),
            },
        }
        with pytest.raises(ValueError, match="核销"):
            verify_and_close_action(s, t, **args)
    init_instance(tmp_path / "instance")
    with _client_for(t, "fin", "finance", tmp_path / "instance", monkeypatch) as client:
        resp = client.get(
            "/api/v2/today-actions", headers=_basic("fin"), params={"as_of_date": day.isoformat()}
        )
        assert resp.status_code == 200
        item = resp.json()["items"][0]
        assert item["item_kind"] == "action"
        assert item["signal_code"] == "sf_02"
        assert item["verification_level"] == "A_direct_erp_doc"
        if shutil.which("node"):
            source = (Path(__file__).parents[2] / "src/shangmao/api/static/v2/v2_app.js").read_text(
                encoding="utf-8"
            )
            helpers = source[
                source.index("function clearEl(") : source.index("function applyServerDemoMode(")
            ]
            form = source[
                source.index("function verifyCloseFormHtml(") : source.index(
                    "function renderToday("
                )
            ]
            dom_shim = (
                "const escHtml = String;\n"
                "const document = {\n"
                "  createTextNode(t){ return {text: String(t)}; },\n"
                "  createDocumentFragment(){ return {tag:'#f',attrs:{},children:[],"
                "appendChild(c){this.children.push(c);return c;}}; },\n"
                "  createElement(tag){ return {tag,attrs:{},style:{},children:[],"
                "setAttribute(k,v){this.attrs[k]=String(v);},"
                "appendChild(c){this.children.push(c);return c;}}; },\n"
                "};\n"
                "function toHtml(n){\n"
                "  if(!n) return '';\n"
                "  if('text' in n) return n.text;\n"
                "  const a = Object.entries(n.attrs||{})"
                ".map(([k,v])=>` ${k}=\"${v}\"`).join('');\n"
                "  const c = (n.children||[]).map(toHtml).join('');\n"
                "  return `<${n.tag}${a}>${c}</${n.tag}>`;\n"
                "}\n"
            )
            script = (
                dom_shim
                + helpers
                + "\n"
                + form
                + "\nconsole.log(toHtml(verifyCloseFormHtml("
                + json.dumps(item)
                + ",'2026-11-20')));"
            )
            html = subprocess.check_output(["node", "-e", script], text=True)
            assert 'type="hidden"' in html
            assert 'value="payment"' in html
            assert "sales_order" not in html
    with as_role(t, "rep", "sales") as s:
        assert (
            s.scalar(text("SELECT COUNT(*) FROM sig_signal_events WHERE tenant_id=:t"), {"t": t})
            == 0
        )
    with seed.session() as db:
        db.execute(
            text(
                "INSERT INTO std_payment_allocations"
                " (tenant_id,payment_id,order_id,amount_cents)"
                " VALUES (:t,:p,:o,10000)"
            ),
            {"t": t, "p": payment, "o": oid},
        )
        db.commit()
    with as_role(t, "fin", "finance") as s:
        assert verify_and_close_action(s, t, **args).signal_closed


def test_voucher_conflict_stays_inside_tenant(seed, as_role):
    t = seed.tenant_id
    for tenant, amount in ((t, 500), (t + "-other", 300)):
        with as_role(tenant, "fin", "finance") as s:
            upsert_v2_fee_entry(
                s,
                tenant,
                "2026-11",
                "甲厂",
                "端架",
                campaign_id="CAM",
                advanced_cents=500,
                voucher_no="V",
                voucher_amount_cents=amount,
                confirmed_comp_cents=500,
                unique_offset_target="platform_or_promo_expense",
            )
    with as_role(t, "fin", "finance") as s:
        assert safe_fee_totals(s, t, campaign_id="CAM")[:4] == (500, 500, 0, 0)
    with as_role(t + "-other", "fin", "finance") as s:
        assert safe_fee_totals(s, t + "-other", campaign_id="CAM")[:4] == (0, 500, 0, 1)


def test_unknown_sellable_and_reversed_new_distribution(seed, as_role):
    t = seed.tenant_id
    with seed.session() as db:
        b = _seed_batch(db, t, "stock")
        c = _seed_customer(db, t, "甲店")
        p = _seed_product(db, t, "SKU-A", "A", "测试", 600, ["brand:A"])
        for seq, day in enumerate(("2026-11-19", "2026-11-20")):
            oid = _seed_order(db, t, b, c, f"ORDER-{seq}", day)
            _seed_order_line(db, t, oid, p, 100, 1000, 600)
            if not seq:
                rev = _seed_order(db, t, b, c, "VOID", day, is_reversal=True, original_doc_id=oid)
                _seed_order_line(db, t, rev, p, 100, 1000, 600)
        wh = db.scalar(
            text(
                "INSERT INTO std_warehouses (tenant_id,name,warehouse_type,is_sellable)"
                " VALUES (:t,'合成仓','main',TRUE) RETURNING warehouse_id"
            ),
            {"t": t},
        )
        db.execute(
            text(
                "INSERT INTO std_inventory_snapshots"
                " (tenant_id,snapshot_date,warehouse_id,product_id,on_hand,allocated,"
                "available,expiry_date)"
                " VALUES (:t,'2026-11-20',:w,:p,4000,3800,NULL,'2027-08-20')"
            ),
            {"t": t, "w": wh, "p": p},
        )
        db.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status)"
                " SELECT :t, :b, 'returns', d::date, 'complete'"
                " FROM generate_series(DATE '2026-11-01', DATE '2026-11-21', INTERVAL '1 day') AS d"
            ),
            {"t": t, "b": b},
        )
        db.commit()
    with as_role(t, "fin", "finance") as s:
        viewer = ViewerContext(t, "fin", "finance", False)
        for mode, day, count in (("1d", 19, 0), ("1d", 20, 1), ("mtd", 20, 1)):
            period = classify_target_period(
                period_start="2026-11-01",
                period_end="2026-11-21",
                as_of_date=f"2026-11-{day}",
                window_mode=mode,
                today_sh=date(2026, 11, 20),
            )
            data = query_target_profit_overview(s, viewer, period)
            if mode == "1d":
                assert data.short_window_behavior.ordered_store_count == count
                assert data.short_window_behavior.new_dist_store_count == count
            else:
                assert data.brands[0].net_sales_cents == 100000
                assert data.brands[0].inventory_days is None


def test_credit_risk_without_surge_and_reversed_reorder(seed, app_engine):
    t = seed.tenant_id
    with seed.session() as db:
        b = _seed_batch(db, t, "churn")
        c = _seed_customer(db, t, "甲店")
        db.execute(
            text("UPDATE std_customers SET external_code='STORE-A' WHERE tenant_id=:t"), {"t": t}
        )
        p = _seed_product(db, t, "SKU-A", "A", "测试", 600, ["brand:A"])
        for suffix, qty in (("10-11", 10), ("11-01", 3), ("11-03", 3), ("11-05", 4), ("11-19", 3)):
            oid = _seed_order(db, t, b, c, suffix, "2026-" + suffix)
            _seed_order_line(db, t, oid, p, qty, 1000, 600)
        rev = _seed_order(db, t, b, c, "REV", "2026-11-19", is_reversal=True, original_doc_id=oid)
        _seed_order_line(db, t, rev, p, 3, 1000, 600)
        db.execute(
            text(
                "INSERT INTO std_payments"
                " (tenant_id,doc_no,business_date,posted_at,customer_id,amount_cents,batch_id)"
                " VALUES (:t,'PAY','2026-11-18',now(),:c,100,:b)"
            ),
            {"t": t, "c": c, "b": b},
        )
        db.execute(
            text(
                "INSERT INTO std_returns"
                " (tenant_id,doc_no,business_date,posted_at,customer_id,batch_id,"
                "return_status,header_return_amount_cents)"
                " VALUES (:t,'RT','2026-11-17',now(),:c,:b,'confirmed',9500)"
            ),
            {"t": t, "c": c, "b": b},
        )
        db.execute(
            text(
                "INSERT INTO std_ar_snapshots (tenant_id,snapshot_date,customer_id,balance_cents)"
                " VALUES (:t,'2026-11-20',:c,600000)"
            ),
            {"t": t, "c": c},
        )
        db.commit()
    with rls_session(t, "fin", "finance", engine=app_engine, read_only=True) as s:
        args = {"case_id": "STORE-C", "store_canonical_key": "STORE-A", "role": "finance"}
        credit = diagnose_credit_stuffing_from_db(
            s,
            t,
            **args,
            baseline_start=date(2026, 9, 22),
            baseline_end=date(2026, 10, 22),
            current_start=date(2026, 10, 22),
            current_end=date(2026, 11, 21),
        )
        vector = credit.mechanism_signature.stage_vector
        assert vector["order_surge"] == "weak"
        assert vector["cash_collection_match"] == vector["return_quality"] == "fail"
        assert "健康" not in credit.current_judgment.summary
        assert credit.extra_verifier_facts["period_return_cents"] == 9500
        day = date(2026, 11, 20)
        ch = diagnose_hidden_churn_from_db(s, t, **args, as_of_date=day)
        assert ch.case_evidence[0].record_id == "11-05"
        assert ch.business_chain[1].state == "unknown_pending"
        assert "待核" in ch.business_chain[1].summary
        limited = diagnose_hidden_churn_from_db(
            s, t, **args, as_of_date=day, credit_limit_cents=500000
        )
        assert limited.business_chain[1].state == "fail"
        alerts = evaluate_safety_floor(s, t, as_of_date=day).alerts
        assert any("达到应收预警线" in alert.detail for alert in alerts)
