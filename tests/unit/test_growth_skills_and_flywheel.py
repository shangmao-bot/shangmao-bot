"""三大 ERP 原生隐性逻辑增长技能 + 五步自优化飞轮单元测试。

覆盖：
1. 4 个已注册增长机制技能全部通过 YAML 严检、严格只读且零自动写回；
2. 技能 1（可卖未卖组合空白）：真空白/超授信阻断/冷柜不适配/缺样本待核 + 业务员脱敏；
3. 技能 2（门店假流失隐性阻断）：欠款锁单/退货未闭环/压货消化/真流失/正常周期/样本不足；
4. 技能 3（赊销虚假繁荣与压货透支）：赊销/高退货/单品集中/健康增长/缺数据 + RBAC 403；
5. 五步自优化飞轮：快照哈希与 JSONL 台账、三态反馈硬校验、严格时间切分防泄露、缺样本阻断、
   PII/媒体废话拦截、四道门禁人审晋级与一键回滚锚点。
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from shangmao.api.cockpit_auth import contains_sensitive_keys
from shangmao.diagnosis import (
    CaseGrain,
    CreditStuffingCaseInput,
    EvidenceItem,
    FeedbackRecord,
    FlywheelLedger,
    HiddenChurnCaseInput,
    TimeSplitBacktestItem,
    WhitespaceCaseInput,
    build_snapshot_from_report,
    diagnose_apparent_churn_hidden_blocker,
    diagnose_credit_fueled_growth_or_stuffing,
    diagnose_sellable_not_sold_whitespace,
    evaluate_promotion_gate,
    list_registered_skills,
    render_report_for_role,
    run_flywheel_demo,
    run_time_split_backtest,
    synthesize_candidate_learning,
)
from shangmao.eval_v2.fluff_lint import lint_media_fluff
from shangmao.llm.verifier import verify_text

pytestmark = pytest.mark.unit


def _sample_grain(sku: str = "SKU-CORE-500", sku_name: str = "原味乌龙茶 500ml") -> CaseGrain:
    return CaseGrain(
        store_canonical_key="cust:erp:ST-101",
        store_display_name="南门餐饮示范店",
        canonical_sku=sku,
        pack_key=f"pack:{sku}:瓶",
        sku_display_name=sku_name,
        category="即饮茶",
        channel="erp_b2b_terminal",
        channel_pattern="b2b_wholesale_supply",
        window_start=date(2026, 10, 1),
        window_end=date(2026, 11, 1),
    )


def _assert_verified(rep: object) -> None:
    from shangmao.diagnosis.models import DiagnosisReport

    assert isinstance(rep, DiagnosisReport)
    assert rep.read_only is True
    assert rep.auto_writeback_allowed is False
    summary = rep.render_verified_summary_text()
    facts = rep.to_verifier_facts()
    v_res = verify_text(summary, [facts])
    assert v_res.ok, f"Verifier 失败: {v_res.unverified} | summary={summary}"
    fluff = lint_media_fluff(summary, tool_facts=facts)
    assert fluff.ok, f"Fluff 失败: {fluff.hits}"


def test_all_four_growth_mechanism_skills_registered_and_read_only() -> None:
    specs = list_registered_skills()
    by_id = {s.skill_id: s for s in specs}
    assert {
        "stocked_not_selling",
        "sellable_not_sold_whitespace",
        "apparent_churn_hidden_blocker",
        "credit_fueled_growth_or_stuffing",
    }.issubset(by_id)
    for spec in specs:
        assert spec.read_only is True
        assert spec.auto_writeback_allowed is False
        assert len(spec.shortest_business_chain) == 4
        assert set(spec.required_grain_dimensions) >= {
            "store",
            "sku_spec",
            "channel",
            "time_window",
        }


def test_sellable_not_sold_whitespace_all_branches_and_verifier() -> None:
    g = _sample_grain()
    ev = (
        EvidenceItem(
            "EV-1",
            "warehouse_ready",
            "std_inventory_snapshots",
            "INV-CORE-500",
            date(2026, 10, 31),
            "erp://inv/CORE-500",
            "大仓现货 200",
        ),
    )

    # 1) 真实可卖未卖空白
    rep_gap = diagnose_sellable_not_sold_whitespace(
        WhitespaceCaseInput(
            case_id="WS-GAP-1",
            grain=g,
            warehouse_available_qty=Decimal("200"),
            store_orders_in_window=4,
            store_target_sku_qty=Decimal("0"),
            peer_adopting_stores=6,
            peer_total_active_stores=10,
            store_has_cooler=True,
            sku_requires_cooler=True,
            ar_balance_cents=100_000,
            credit_limit_cents=500_000,
            evidence_items=ev,
            data_authenticity="simulated",
        )
    )
    assert rep_gap.current_judgment.status == "supported"
    assert rep_gap.current_judgment.fault_stage == "peer_proven_gap"
    assert rep_gap.priority_action.action_kind == "pitch_portfolio_assortment"
    assert len(rep_gap.competing_hypotheses) == 3
    _assert_verified(rep_gap)

    # 2) 超授信阻断 + sales 岗位不泄漏应收金额
    rep_credit_boss = diagnose_sellable_not_sold_whitespace(
        WhitespaceCaseInput(
            case_id="WS-CR-1",
            grain=g,
            warehouse_available_qty=Decimal("200"),
            store_orders_in_window=4,
            store_target_sku_qty=Decimal("0"),
            peer_adopting_stores=6,
            peer_total_active_stores=10,
            ar_balance_cents=600_000,
            credit_limit_cents=500_000,
            evidence_items=ev,
            data_authenticity="simulated",
        ),
        role="boss",
    )
    assert rep_credit_boss.current_judgment.fault_stage == "credit_safe"
    assert rep_credit_boss.priority_action.action_kind == "resolve_ar_before_upsell"
    _assert_verified(rep_credit_boss)

    rep_credit_sales = diagnose_sellable_not_sold_whitespace(
        WhitespaceCaseInput(
            case_id="WS-CR-SALES",
            grain=g,
            warehouse_available_qty=Decimal("200"),
            store_orders_in_window=4,
            store_target_sku_qty=Decimal("0"),
            peer_adopting_stores=6,
            peer_total_active_stores=10,
            ar_balance_cents=600_000,
            credit_limit_cents=500_000,
            evidence_items=ev,
            data_authenticity="simulated",
        ),
        role="sales",
    )
    assert "6000.00元" not in rep_credit_sales.render_verified_summary_text()
    _assert_verified(rep_credit_sales)
    assert contains_sensitive_keys(render_report_for_role(rep_credit_sales, "sales"), "sales") == []

    # 3) 冷柜硬件不适配 → 克制「先不处理」
    rep_cooler = diagnose_sellable_not_sold_whitespace(
        WhitespaceCaseInput(
            case_id="WS-COOLER",
            grain=g,
            warehouse_available_qty=Decimal("200"),
            store_orders_in_window=4,
            store_target_sku_qty=Decimal("0"),
            peer_adopting_stores=6,
            peer_total_active_stores=10,
            store_has_cooler=False,
            sku_requires_cooler=True,
            ar_balance_cents=0,
            credit_limit_cents=500_000,
            evidence_items=ev,
            data_authenticity="simulated",
        )
    )
    assert rep_cooler.current_judgment.status == "hold_no_action"
    assert rep_cooler.priority_action.is_hold_no_action is True
    _assert_verified(rep_cooler)

    # 4) 缺可售库存或参照门店样本不足 → 标待核
    rep_pending = diagnose_sellable_not_sold_whitespace(
        WhitespaceCaseInput(
            case_id="WS-PEND",
            grain=g,
            warehouse_available_qty=None,
            store_orders_in_window=3,
            store_target_sku_qty=Decimal("0"),
            peer_adopting_stores=1,
            peer_total_active_stores=2,
            evidence_items=ev,
            data_authenticity="simulated",
        )
    )
    assert rep_pending.current_judgment.status == "provisional_insufficient_data"
    assert rep_pending.current_judgment.fault_stage == "pending_verification"
    _assert_verified(rep_pending)


def test_apparent_churn_hidden_blocker_all_branches_and_verifier() -> None:
    g = _sample_grain("PORTFOLIO-ALL", "门店全品组合")
    ev = (
        EvidenceItem(
            "EV-ORD",
            "reorder_gap_signal",
            "std_sales_orders",
            "SO-20261002-01",
            date(2026, 10, 2),
            "erp://so/01",
            "最近订单 SO-20261002-01",
        ),
    )

    # 1) 欠款锁单（假流失）+ sales 脱敏
    rep_ar = diagnose_apparent_churn_hidden_blocker(
        HiddenChurnCaseInput(
            case_id="CHURN-AR",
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
        role="boss",
    )
    assert rep_ar.current_judgment.fault_stage == "ar_lock_check"
    assert rep_ar.priority_action.action_kind == "reconcile_ar_and_unlock"
    _assert_verified(rep_ar)

    rep_ar_sales = diagnose_apparent_churn_hidden_blocker(
        HiddenChurnCaseInput(
            case_id="CHURN-AR-S",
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
        role="sales",
    )
    _assert_verified(rep_ar_sales)
    assert contains_sensitive_keys(render_report_for_role(rep_ar_sales, "sales"), "sales") == []

    # 2) 近期退货未闭环
    rep_ret = diagnose_apparent_churn_hidden_blocker(
        HiddenChurnCaseInput(
            case_id="CHURN-RET",
            grain=g,
            historical_order_count=5,
            median_gap_days=Decimal("10"),
            days_since_last_order=24,
            last_order_vs_median_ratio=Decimal("1.1"),
            ar_balance_cents=0,
            credit_limit_cents=500_000,
            recent_return_count=2,
            recent_return_cents=120_000,
            evidence_items=ev,
            data_authenticity="simulated",
        )
    )
    assert rep_ret.current_judgment.fault_stage == "return_dispute_check"
    assert rep_ret.priority_action.action_kind == "close_return_dispute"
    _assert_verified(rep_ret)

    # 3) 前期压货消化期（假流失 → 先不处理）
    rep_over = diagnose_apparent_churn_hidden_blocker(
        HiddenChurnCaseInput(
            case_id="CHURN-OVER",
            grain=g,
            historical_order_count=5,
            median_gap_days=Decimal("10"),
            days_since_last_order=22,
            last_order_vs_median_ratio=Decimal("2.5"),
            ar_balance_cents=0,
            credit_limit_cents=500_000,
            evidence_items=ev,
            data_authenticity="simulated",
        )
    )
    assert rep_over.current_judgment.fault_stage == "overstock_digest_check"
    assert rep_over.current_judgment.status == "hold_no_action"
    assert rep_over.priority_action.is_hold_no_action is True
    _assert_verified(rep_over)

    # 4) 真流失 / 竞品切货
    rep_true = diagnose_apparent_churn_hidden_blocker(
        HiddenChurnCaseInput(
            case_id="CHURN-TRUE",
            grain=g,
            historical_order_count=6,
            median_gap_days=Decimal("10"),
            days_since_last_order=25,
            last_order_vs_median_ratio=Decimal("1.0"),
            ar_balance_cents=0,
            credit_limit_cents=500_000,
            evidence_items=ev,
            data_authenticity="simulated",
        )
    )
    assert rep_true.current_judgment.fault_stage == "reorder_gap_signal"
    assert rep_true.priority_action.action_kind == "rep_follow_up_churn"
    _assert_verified(rep_true)

    # 5) 正常复购周期内（先不处理）
    rep_ok = diagnose_apparent_churn_hidden_blocker(
        HiddenChurnCaseInput(
            case_id="CHURN-NORM",
            grain=g,
            historical_order_count=6,
            median_gap_days=Decimal("10"),
            days_since_last_order=8,
            last_order_vs_median_ratio=Decimal("1.0"),
            ar_balance_cents=0,
            evidence_items=ev,
            data_authenticity="simulated",
        )
    )
    assert rep_ok.current_judgment.status == "hold_no_action"
    assert rep_ok.current_judgment.fault_stage == "none_detected"
    _assert_verified(rep_ok)

    # 6) 历史样本不足（待核）
    rep_low = diagnose_apparent_churn_hidden_blocker(
        HiddenChurnCaseInput(
            case_id="CHURN-LOW",
            grain=g,
            historical_order_count=2,
            median_gap_days=Decimal("10"),
            days_since_last_order=20,
            last_order_vs_median_ratio=None,
            evidence_items=ev,
            data_authenticity="simulated",
        )
    )
    assert rep_low.current_judgment.status == "provisional_insufficient_data"
    assert rep_low.current_judgment.fault_stage == "pending_verification"
    _assert_verified(rep_low)


def test_credit_fueled_growth_or_stuffing_all_branches_rbac_and_verifier() -> None:
    g = _sample_grain("PORTFOLIO-ALL", "客户全品组合")
    ev = (
        EvidenceItem(
            "EV-CS",
            "order_surge",
            "std_sales_orders",
            "SO-20261028-09",
            date(2026, 10, 28),
            "erp://so/09",
            "本期销售单",
        ),
    )

    # RBAC：业务员严禁执行赊销质量诊断
    with pytest.raises(PermissionError, match="403"):
        diagnose_credit_fueled_growth_or_stuffing(
            CreditStuffingCaseInput(
                case_id="CS-DENY",
                grain=g,
                current_sales_cents=2_000_000,
                baseline_sales_cents=1_000_000,
                period_payments_cents=200_000,
                latest_ar_balance_cents=1_800_000,
                period_returns_cents=0,
                evidence_items=ev,
                data_authenticity="simulated",
            ),
            role="sales",
        )

    # 1) 赊销虚假繁荣
    rep_cr = diagnose_credit_fueled_growth_or_stuffing(
        CreditStuffingCaseInput(
            case_id="CS-CREDIT",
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
        role="boss",
    )
    assert rep_cr.current_judgment.fault_stage == "cash_collection_match"
    assert rep_cr.priority_action.action_kind == "tighten_credit_and_reconcile"
    _assert_verified(rep_cr)

    # 2) 压货透支（高退货抬头）
    rep_ret = diagnose_credit_fueled_growth_or_stuffing(
        CreditStuffingCaseInput(
            case_id="CS-RET",
            grain=g,
            current_sales_cents=2_000_000,
            baseline_sales_cents=1_000_000,
            period_payments_cents=1_800_000,
            latest_ar_balance_cents=200_000,
            period_returns_cents=400_000,
            top_sku_share_ratio=Decimal("0.45"),
            evidence_items=ev,
            data_authenticity="simulated",
        ),
        role="finance",
    )
    assert rep_ret.current_judgment.fault_stage == "return_quality"
    assert rep_ret.priority_action.action_kind == "audit_stuffing_and_freeze_push"
    _assert_verified(rep_ret)

    # 3) 压货透支（单品畸形集中）
    rep_mix = diagnose_credit_fueled_growth_or_stuffing(
        CreditStuffingCaseInput(
            case_id="CS-MIX",
            grain=g,
            current_sales_cents=2_000_000,
            baseline_sales_cents=1_000_000,
            period_payments_cents=1_800_000,
            latest_ar_balance_cents=200_000,
            period_returns_cents=0,
            top_sku_share_ratio=Decimal("0.88"),
            evidence_items=ev,
            data_authenticity="simulated",
        ),
        role="ops",
    )
    assert rep_mix.current_judgment.fault_stage == "mix_health"
    assert rep_mix.priority_action.action_kind == "audit_stuffing_and_freeze_push"
    _assert_verified(rep_mix)

    # 4) 健康真增长（先不处理）
    rep_ok = diagnose_credit_fueled_growth_or_stuffing(
        CreditStuffingCaseInput(
            case_id="CS-OK",
            grain=g,
            current_sales_cents=1_800_000,
            baseline_sales_cents=1_000_000,
            period_payments_cents=1_700_000,
            latest_ar_balance_cents=100_000,
            period_returns_cents=20_000,
            top_sku_share_ratio=Decimal("0.35"),
            evidence_items=ev,
            data_authenticity="simulated",
        ),
        role="boss",
    )
    assert rep_ok.current_judgment.status == "hold_no_action"
    assert rep_ok.priority_action.is_hold_no_action is True
    _assert_verified(rep_ok)

    # 5) 缺收款/退货数据（待核）
    rep_miss = diagnose_credit_fueled_growth_or_stuffing(
        CreditStuffingCaseInput(
            case_id="CS-MISS",
            grain=g,
            current_sales_cents=1_800_000,
            baseline_sales_cents=1_000_000,
            period_payments_cents=None,
            latest_ar_balance_cents=None,
            period_returns_cents=None,
            evidence_items=ev,
            data_authenticity="simulated",
        ),
        role="boss",
    )
    assert rep_miss.current_judgment.status == "provisional_insufficient_data"
    assert rep_miss.current_judgment.fault_stage == "pending_verification"
    _assert_verified(rep_miss)


def test_flywheel_snapshot_ledger_feedback_and_hygiene(tmp_path: Path) -> None:
    g = _sample_grain("PORTFOLIO-ALL", "门店全品组合")
    rep = diagnose_apparent_churn_hidden_blocker(
        HiddenChurnCaseInput(
            case_id="FW-1",
            grain=g,
            historical_order_count=5,
            median_gap_days=Decimal("10"),
            days_since_last_order=24,
            last_order_vs_median_ratio=Decimal("1.0"),
            ar_balance_cents=0,
            credit_limit_cents=500_000,
            data_authenticity="simulated",
        )
    )
    snap1 = build_snapshot_from_report(rep, as_of_date=date(2026, 10, 20), snapshot_id="SNAP-1")
    snap2 = build_snapshot_from_report(rep, as_of_date=date(2026, 10, 21), snapshot_id="SNAP-2")
    assert snap1.evidence_sha256 == snap2.evidence_sha256

    # 反馈契约校验
    with pytest.raises(ValueError, match="dismiss_reason"):
        FeedbackRecord("FB-ERR1", "SNAP-1", "rep-1", "sales", date(2026, 10, 22), "dismissed")
    with pytest.raises(ValueError, match="actual_fault_stage"):
        FeedbackRecord("FB-ERR2", "SNAP-1", "rep-1", "sales", date(2026, 10, 22), "reclassified")

    # 只追加 JSONL 台账读写
    ledger = FlywheelLedger(tmp_path / "flywheel_ledger")
    ledger.append_snapshot(snap1)
    fb_ok = FeedbackRecord(
        "FB-1",
        "SNAP-1",
        "rep-1",
        "sales",
        date(2026, 10, 25),
        "reclassified",
        "false_positive",
        actual_fault_stage="none_detected",
        actual_reason="门店门前道路施工临时闭店",
    )
    fb_ok2 = FeedbackRecord(
        "FB-2",
        "SNAP-2",
        "rep-1",
        "sales",
        date(2026, 10, 26),
        "reclassified",
        "false_positive",
        actual_fault_stage="none_detected",
        actual_reason="店主临时外出旅游歇业",
    )
    ledger.append_feedback(fb_ok)
    ledger.append_promotion({"pack_id": "PACK-1", "status": "ready_for_human_approval"})
    assert len(ledger.read_jsonl("snapshots")) == 1
    assert len(ledger.read_jsonl("feedbacks")) == 1
    assert len(ledger.read_jsonl("promotions")) == 1

    # 正常反馈提炼 → 待人审、零自动生效、收紧阈值提案
    pack = synthesize_candidate_learning(
        (snap1, snap2),
        (fb_ok, fb_ok2),
        skill_id="apparent_churn_hidden_blocker",
        source_version="1.0.0",
        target_version="1.1.0",
    )
    assert pack.status == "pending_human_promotion"
    assert pack.auto_applied is False
    assert pack.hygiene_ok is True
    assert len(pack.candidate_cases) == 2
    assert all(
        c.usage == "hypothesis_only" and c.is_fact_override is False for c in pack.candidate_cases
    )
    assert pack.threshold_proposals[0].direction == "tighten"

    # PII 与媒体废话必须被拦截（hygiene_ok=False）
    fb_pii = FeedbackRecord(
        "FB-PII",
        "SNAP-1",
        "rep-1",
        "sales",
        date(2026, 10, 27),
        "reclassified",
        "false_positive",
        actual_fault_stage="none_detected",
        actual_reason="联系店主手机号 13812345678 确认歇业",
    )
    fb_fluff = FeedbackRecord(
        "FB-FLUFF",
        "SNAP-2",
        "rep-1",
        "sales",
        date(2026, 10, 28),
        "reclassified",
        "false_positive",
        actual_fault_stage="none_detected",
        actual_reason="应该全面赋能门店抓手提升业绩",
    )
    bad_pack = synthesize_candidate_learning(
        (snap1, snap2),
        (fb_pii, fb_fluff),
        skill_id="apparent_churn_hidden_blocker",
        source_version="1.0.0",
        target_version="1.1.0",
    )
    assert bad_pack.hygiene_ok is False
    assert len(bad_pack.hygiene_issues) == 2
    assert len(bad_pack.candidate_cases) == 0


def test_flywheel_time_split_backtest_anti_leakage_and_promotion_gates() -> None:
    # 1) 防未来泄露：观测日晚于切分日或结果日不晚于切分日必须抛 ValueError
    with pytest.raises(ValueError, match="时间泄露拦截"):
        run_time_split_backtest(
            "apparent_churn_hidden_blocker",
            (
                TimeSplitBacktestItem(
                    "L-1",
                    date(2026, 10, 21),
                    date(2026, 10, 30),
                    "ar_lock_check",
                    True,
                    "ar_lock_check",
                    True,
                    "ar_lock_check",
                    True,
                    True,
                ),
            ),
            cutoff_date=date(2026, 10, 20),
            min_samples=1,
        )

    with pytest.raises(ValueError, match="时间泄露拦截"):
        run_time_split_backtest(
            "apparent_churn_hidden_blocker",
            (
                TimeSplitBacktestItem(
                    "L-2",
                    date(2026, 10, 15),
                    date(2026, 10, 20),
                    "ar_lock_check",
                    True,
                    "ar_lock_check",
                    True,
                    "ar_lock_check",
                    True,
                    True,
                ),
            ),
            cutoff_date=date(2026, 10, 20),
            min_samples=1,
        )

    # 2) 样本不足 → insufficient_data → 晋级门禁 blocked_insufficient_data
    demo = run_flywheel_demo()
    assert demo["data_authenticity"] == "simulated"
    assert demo["is_business_acceptance"] is False
    assert demo["promotion_gate"]["promotion_status"] == "ready_for_human_approval"
    assert demo["promotion_gate"]["active_version"] == "1.0.0"

    g = _sample_grain("PORTFOLIO-ALL", "门店全品组合")
    rep = diagnose_apparent_churn_hidden_blocker(
        HiddenChurnCaseInput(
            case_id="FW-G",
            grain=g,
            historical_order_count=5,
            median_gap_days=Decimal("10"),
            days_since_last_order=25,
            last_order_vs_median_ratio=Decimal("1.0"),
            ar_balance_cents=0,
            data_authenticity="simulated",
        )
    )
    snap = build_snapshot_from_report(rep, as_of_date=date(2026, 10, 15), snapshot_id="SNAP-G")
    pack = synthesize_candidate_learning(
        (snap,),
        (
            FeedbackRecord(
                "FB-G",
                "SNAP-G",
                "rep-1",
                "sales",
                date(2026, 10, 25),
                "adopted",
                "improved",
                verified_doc_ref="SO-NEW-1",
            ),
        ),
        skill_id="apparent_churn_hidden_blocker",
        source_version="1.0.0",
        target_version="1.1.0",
    )

    few_items = (
        TimeSplitBacktestItem(
            "S-1",
            date(2026, 10, 10),
            date(2026, 10, 25),
            "ar_lock_check",
            True,
            "ar_lock_check",
            True,
            "ar_lock_check",
            True,
            True,
        ),
    )
    bt_insuff = run_time_split_backtest(
        "apparent_churn_hidden_blocker",
        few_items,
        cutoff_date=date(2026, 10, 20),
        min_samples=5,
    )
    assert bt_insuff.gate_status == "insufficient_data"
    gate_insuff = evaluate_promotion_gate(
        pack,
        backtest_report=bt_insuff,
        regression_passed=True,
        approved_by="boss",
        approval_reason="ok",
    )
    assert gate_insuff.promotion_status == "blocked_insufficient_data"
    assert gate_insuff.active_version == "1.0.0"

    # 3) 候选退化 → failed → rejected
    degraded_items = tuple(
        TimeSplitBacktestItem(
            f"D-{i}",
            date(2026, 10, 10 + i),
            date(2026, 10, 25 + i),
            "ar_lock_check",
            True,
            "ar_lock_check",
            True,
            "reorder_gap_signal",
            True,
            False,
        )
        for i in range(5)
    )
    bt_deg = run_time_split_backtest(
        "apparent_churn_hidden_blocker",
        degraded_items,
        cutoff_date=date(2026, 10, 20),
        min_samples=5,
    )
    assert bt_deg.gate_status == "failed"
    gate_deg = evaluate_promotion_gate(
        pack,
        backtest_report=bt_deg,
        regression_passed=True,
        approved_by="boss",
        approval_reason="ok",
    )
    assert gate_deg.promotion_status == "rejected"

    # 4) 全面通过 + 回归失败 → rejected
    good_items = tuple(
        TimeSplitBacktestItem(
            f"G-{i}",
            date(2026, 10, 10 + i),
            date(2026, 10, 25 + i),
            "ar_lock_check",
            True,
            "reorder_gap_signal",
            True,
            "ar_lock_check",
            True,
            True,
        )
        for i in range(5)
    )
    bt_good = run_time_split_backtest(
        "apparent_churn_hidden_blocker",
        good_items,
        cutoff_date=date(2026, 10, 20),
        min_samples=5,
    )
    assert bt_good.gate_status == "passed"
    gate_reg_fail = evaluate_promotion_gate(
        pack,
        backtest_report=bt_good,
        regression_passed=False,
        approved_by="boss",
        approval_reason="ok",
    )
    assert gate_reg_fail.promotion_status == "rejected"

    # 5) 前三门全绿 + 未签认 → ready_for_human_approval；显式签认 → promoted_with_rollback_anchor
    gate_wait = evaluate_promotion_gate(pack, backtest_report=bt_good, regression_passed=True)
    assert gate_wait.promotion_status == "ready_for_human_approval"
    assert gate_wait.active_version == "1.0.0"

    gate_prom = evaluate_promotion_gate(
        pack,
        backtest_report=bt_good,
        regression_passed=True,
        approved_by="boss-1",
        approval_reason="离线滚动回测通过，确认晋级并保留 1.0.0 回滚锚点",
    )
    assert gate_prom.promotion_status == "promoted_with_rollback_anchor"
    assert gate_prom.active_version == "1.1.0"
    assert gate_prom.rollback_to_version == "1.0.0"
    assert gate_prom.approved_by == "boss-1"
