"""阶段 2 单元测试：人/组织主动控供排查、四层元思考路由、双路径拍板与外环盲区新工具孵化。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from shangmao.api.ai_advisor import classify_advisor_intent
from shangmao.api.cockpit_auth import contains_sensitive_sales_keys
from shangmao.diagnosis import (
    CaseGrain,
    CreditStuffingCaseInput,
    DiagnosisSnapshot,
    EvidenceItem,
    FeedbackRecord,
    HiddenChurnCaseInput,
    PeopleSupplyCaseInput,
    WhitespaceCaseInput,
    classify_query_and_select_skills,
    diagnose_apparent_churn_hidden_blocker,
    diagnose_credit_fueled_growth_or_stuffing,
    diagnose_sales_org_incentive_supply,
    diagnose_sellable_not_sold_whitespace,
    list_registered_skills,
    render_report_for_role,
    run_flywheel_demo,
    synthesize_tool_incubation_proposals,
)
from shangmao.eval_v2.fluff_lint import lint_media_fluff
from shangmao.llm.verifier import verify_text


def _sample_grain(store_key: str = "cust:erp:ST-P01") -> CaseGrain:
    return CaseGrain(
        store_canonical_key=store_key,
        store_display_name="华东测试门店",
        canonical_sku="PORTFOLIO-ALL",
        pack_key="pack:PORTFOLIO-ALL:store",
        sku_display_name="门店全品组合",
        category="全品类",
        channel="erp_b2b_terminal",
        channel_pattern="b2b_wholesale_supply",
        window_start=date(2026, 9, 1),
        window_end=date(2026, 12, 1),
    )


def _assert_verifier_and_fluff(report) -> None:  # type: ignore[no-untyped-def]
    summary = report.render_verified_summary_text()
    facts = report.to_verifier_facts()
    v_res = verify_text(summary, [facts])
    assert v_res.ok, f"Verifier 2.0 失败: {v_res.unverified} | summary={summary}"
    fluff = lint_media_fluff(summary, tool_facts=facts)
    assert fluff.ok, f"Fluff 失败: {fluff.hits}"


def test_five_growth_skills_registered_including_people_supply() -> None:
    specs = list_registered_skills()
    by_id = {s.skill_id: s for s in specs}
    assert {
        "stocked_not_selling",
        "sellable_not_sold_whitespace",
        "apparent_churn_hidden_blocker",
        "sales_org_incentive_supply_diag",
        "credit_fueled_growth_or_stuffing",
    }.issubset(by_id)
    ps = by_id["sales_org_incentive_supply_diag"]
    assert ps.read_only is True
    assert ps.auto_writeback_allowed is False
    assert len(ps.shortest_business_chain) == 4


def test_people_supply_all_branches_dual_path_and_verifier() -> None:
    g = _sample_grain()
    ev = (
        EvidenceItem(
            "EV-PS-1",
            "assignment_continuity",
            "std_assignments",
            "ASG-101",
            date(2026, 11, 20),
            "erp://std_assignments/101",
            "归属记录",
        ),
    )

    # 1) 缺归属/样本不足 -> 待核
    r_insuff = diagnose_sales_org_incentive_supply(
        PeopleSupplyCaseInput(
            case_id="PS-INSUFF",
            grain=g,
            current_rep_user_id=None,
            assignment_changed_within_days=None,
            prior_rep_user_id=None,
            store_baseline_orders=1,
            store_current_orders=0,
            days_since_last_store_order=40,
            rep_other_active_stores_baseline=0,
            rep_other_active_stores_current=0,
            evidence_items=ev,
            data_authenticity="simulated",
        )
    )
    assert r_insuff.current_judgment.status == "provisional_insufficient_data"
    assert r_insuff.risk_growth_dual_path is None
    _assert_verifier_and_fluff(r_insuff)

    # 2) 节奏正常 -> 先不处理
    r_ok = diagnose_sales_org_incentive_supply(
        PeopleSupplyCaseInput(
            case_id="PS-OK",
            grain=g,
            current_rep_user_id="rep-1",
            assignment_changed_within_days=None,
            prior_rep_user_id=None,
            store_baseline_orders=4,
            store_current_orders=4,
            days_since_last_store_order=5,
            rep_other_active_stores_baseline=5,
            rep_other_active_stores_current=5,
            ar_balance_cents=100_000,
            credit_limit_cents=500_000,
            evidence_items=ev,
            data_authenticity="simulated",
        )
    )
    assert r_ok.current_judgment.status == "hold_no_action"
    assert r_ok.priority_action.is_hold_no_action is True
    _assert_verifier_and_fluff(r_ok)

    # 3) 业务员换人交接断档
    r_handover = diagnose_sales_org_incentive_supply(
        PeopleSupplyCaseInput(
            case_id="PS-HANDOVER",
            grain=g,
            current_rep_user_id="rep-new",
            assignment_changed_within_days=12,
            prior_rep_user_id="rep-old",
            store_baseline_orders=5,
            store_current_orders=1,
            days_since_last_store_order=22,
            rep_other_active_stores_baseline=4,
            rep_other_active_stores_current=4,
            ar_balance_cents=80_000,
            credit_limit_cents=500_000,
            evidence_items=ev,
            data_authenticity="simulated",
        )
    )
    assert r_handover.current_judgment.fault_stage == "assignment_continuity"
    _assert_verifier_and_fluff(r_handover)

    # 4) 高应收压力下业务员主动降低销售供给 -> 触发双路径拍板
    r_sup = diagnose_sales_org_incentive_supply(
        PeopleSupplyCaseInput(
            case_id="PS-SUPPRESS",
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
            business_posture="balanced",
            evidence_items=ev,
            data_authenticity="simulated",
        )
    )
    assert r_sup.current_judgment.fault_stage == "ar_pressure_suppression"
    assert r_sup.risk_growth_dual_path is not None
    assert r_sup.risk_growth_dual_path.triggered is True
    assert r_sup.risk_growth_dual_path.business_posture == "balanced"
    assert r_sup.risk_growth_dual_path.defense_path is not None
    assert r_sup.risk_growth_dual_path.offense_path is not None
    assert "人" in r_sup.six_dimensions_covered
    assert len(r_sup.missing_data_blindspots) >= 1
    _assert_verifier_and_fluff(r_sup)

    # sales 角色渲染零敏感键
    sales_payload = render_report_for_role(
        diagnose_sales_org_incentive_supply(
            PeopleSupplyCaseInput(
                case_id="PS-SALES-SCRUB",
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
            role="sales",
        ),
        "sales",
    )
    assert contains_sensitive_sales_keys(sales_payload) == []

    # 5) 同业务员名下全片区停摆
    r_stall = diagnose_sales_org_incentive_supply(
        PeopleSupplyCaseInput(
            case_id="PS-STALL",
            grain=g,
            current_rep_user_id="rep-1",
            assignment_changed_within_days=None,
            prior_rep_user_id=None,
            store_baseline_orders=5,
            store_current_orders=0,
            days_since_last_store_order=28,
            rep_other_active_stores_baseline=6,
            rep_other_active_stores_current=1,
            ar_balance_cents=50_000,
            credit_limit_cents=500_000,
            evidence_items=ev,
            data_authenticity="simulated",
        )
    )
    assert r_stall.current_judgment.fault_stage == "rep_portfolio_contrast"
    _assert_verifier_and_fluff(r_stall)


def test_dual_path_on_credit_stuffing_and_ar_locked_churn_and_verifier() -> None:
    g = _sample_grain()
    cs_rep = diagnose_credit_fueled_growth_or_stuffing(
        CreditStuffingCaseInput(
            case_id="CS-DUAL",
            grain=g,
            current_sales_cents=300_000,
            baseline_sales_cents=150_000,
            period_payments_cents=60_000,
            latest_ar_balance_cents=240_000,
            period_returns_cents=5_000,
            data_authenticity="simulated",
        ),
        role="boss",
        business_posture="defensive",
    )
    assert cs_rep.risk_growth_dual_path is not None
    assert cs_rep.risk_growth_dual_path.triggered is True
    assert cs_rep.risk_growth_dual_path.business_posture == "defensive"
    _assert_verifier_and_fluff(cs_rep)

    churn_rep = diagnose_apparent_churn_hidden_blocker(
        HiddenChurnCaseInput(
            case_id="CHURN-DUAL",
            grain=g,
            historical_order_count=6,
            median_gap_days=Decimal("10"),
            days_since_last_order=25,
            last_order_vs_median_ratio=Decimal("1.0"),
            ar_balance_cents=520_000,
            credit_limit_cents=500_000,
            data_authenticity="simulated",
        ),
        role="boss",
        business_posture="offensive",
    )
    assert churn_rep.current_judgment.fault_stage == "ar_lock_check"
    assert churn_rep.risk_growth_dual_path is not None
    assert churn_rep.risk_growth_dual_path.triggered is True
    assert churn_rep.risk_growth_dual_path.business_posture == "offensive"
    _assert_verifier_and_fluff(churn_rep)

    # sales 角色渲染假流失报告不得泄露应收/额度字段，也不输出老板专属应收双路径
    churn_sales = diagnose_apparent_churn_hidden_blocker(
        HiddenChurnCaseInput(
            case_id="CHURN-DUAL-SALES",
            grain=g,
            historical_order_count=6,
            median_gap_days=Decimal("10"),
            days_since_last_order=25,
            last_order_vs_median_ratio=Decimal("1.0"),
            ar_balance_cents=520_000,
            credit_limit_cents=500_000,
            data_authenticity="simulated",
        ),
        role="sales",
        business_posture="offensive",
    )
    assert churn_sales.risk_growth_dual_path is None
    assert contains_sensitive_sales_keys(render_report_for_role(churn_sales, "sales")) == []
    _assert_verifier_and_fluff(churn_sales)


def test_meta_thinking_routing_and_role_isolation() -> None:
    # 管理岗问高应收+老店停购+主动控供 -> 选中假流失与人/组织主动控供，并识别冲突
    p_boss = classify_query_and_select_skills(
        "老店超期未下单停购，怀疑业务员高应收不敢拜访主动控供，旺季该保现金还是放货冲量？",
        role="boss",
        business_posture="balanced",
    )
    assert 1 <= len(p_boss.selected_skill_ids) <= 3
    assert "sales_org_incentive_supply_diag" in p_boss.selected_skill_ids
    assert "apparent_churn_hidden_blocker" in p_boss.selected_skill_ids
    assert p_boss.conflict_hint_detected is True
    assert p_boss.blocked_by_role_skills == ()

    # 业务员问同题 -> 严格屏蔽管理岗专属技能，不越权调度
    p_sales = classify_query_and_select_skills(
        "片区赊销虚假繁荣且业务员高应收主动控供怎么查？",
        role="sales",
    )
    assert "credit_fueled_growth_or_stuffing" not in p_sales.selected_skill_ids
    assert "sales_org_incentive_supply_diag" not in p_sales.selected_skill_ids
    assert len(p_sales.blocked_by_role_skills) >= 1


def test_outer_loop_tool_incubation_proposal_generation_and_hygiene() -> None:
    snap = DiagnosisSnapshot(
        "SNAP-1",
        "apparent_churn_hidden_blocker",
        "1.0.0",
        "CASE-1",
        date(2026, 11, 1),
        "reorder_gap_signal",
        "rep_follow_up_churn",
        "supported",
        {"reorder_gap_signal": "fail"},
        "b2b_wholesale_supply",
        "sha-01",
        "simulated",
    )
    # 少于门槛（2 条 < 3） -> 不假生成
    too_few = (
        FeedbackRecord(
            "FB-1",
            "SNAP-1",
            "rep-1",
            "sales",
            date(2026, 11, 5),
            "reclassified",
            "false_positive",
            actual_fault_stage="municipal_road_closure",
            actual_reason="门店门前市政修路封闭导致临时停摆",
        ),
        FeedbackRecord(
            "FB-2",
            "SNAP-1",
            "rep-2",
            "sales",
            date(2026, 11, 6),
            "reclassified",
            "false_positive",
            actual_fault_stage="municipal_road_closure",
            actual_reason="片区道路围挡施工影响货车配送",
        ),
    )
    assert synthesize_tool_incubation_proposals((snap,), too_few, min_cluster_feedbacks=3) == ()

    # 达到 3 条且含 1 条 PII 与金额 -> 强制脱敏清洗并产出锁审提案（对齐知识库母库载荷）
    three_fbs = (
        *too_few,
        FeedbackRecord(
            "FB-3",
            "SNAP-1",
            "ops-1",
            "ops",
            date(2026, 11, 7),
            "reclassified",
            "false_positive",
            actual_fault_stage="municipal_road_closure",
            actual_reason="核实路段市政修路临时歇业，联系人13812345678，上月进货50000元",
        ),
    )
    props = synthesize_tool_incubation_proposals((snap,), three_fbs, min_cluster_feedbacks=3)
    assert len(props) == 1
    p = props[0]
    assert p.status == "pending_human_promotion"
    assert p.auto_applied is False
    assert p.supporting_feedback_count == 3
    kb_payload = p.to_kb_payload()
    assert "13812345678" not in kb_payload["trigger_blindspot_summary"]
    assert "50000元" not in kb_payload["trigger_blindspot_summary"]
    assert "外" in kb_payload["six_dimensions"]
    assert p.hygiene_ok is False  # 原始样本夹带 PII 须显式记录卫生告警

    # 飞轮演示同步输出外环孵化提案，且仍标明非真实业务验收
    demo = run_flywheel_demo()
    assert demo["is_business_acceptance"] is False
    assert len(demo["tool_incubation_proposals"]) == 1
    assert demo["tool_incubation_proposals"][0]["auto_applied"] is False


def test_whitespace_credit_blocked_dual_path_and_gray_zone_cleanup() -> None:
    g = _sample_grain()
    ws_boss = diagnose_sellable_not_sold_whitespace(
        WhitespaceCaseInput(
            case_id="WS-CREDIT-DUAL",
            grain=g,
            warehouse_available_qty=Decimal("100"),
            store_orders_in_window=4,
            store_target_sku_qty=Decimal("0"),
            peer_adopting_stores=5,
            peer_total_active_stores=8,
            ar_balance_cents=620_000,
            credit_limit_cents=500_000,
            data_authenticity="simulated",
        ),
        role="boss",
        business_posture="balanced",
    )
    assert ws_boss.current_judgment.fault_stage == "credit_safe"
    assert ws_boss.risk_growth_dual_path is not None
    assert ws_boss.risk_growth_dual_path.triggered is True
    assert ws_boss.risk_growth_dual_path.conflict_type == "credit_upsell_vs_cash_safety"
    assert "【双路径拍板】" in ws_boss.render_verified_summary_text()
    _assert_verifier_and_fluff(ws_boss)

    ws_sales = diagnose_sellable_not_sold_whitespace(
        WhitespaceCaseInput(
            case_id="WS-CREDIT-SALES",
            grain=g,
            warehouse_available_qty=Decimal("100"),
            store_orders_in_window=4,
            store_target_sku_qty=Decimal("0"),
            peer_adopting_stores=5,
            peer_total_active_stores=8,
            ar_balance_cents=620_000,
            credit_limit_cents=500_000,
            data_authenticity="simulated",
        ),
        role="sales",
        business_posture="balanced",
    )
    assert ws_sales.risk_growth_dual_path is None
    assert contains_sensitive_sales_keys(render_report_for_role(ws_sales, "sales")) == []
    _assert_verifier_and_fluff(ws_sales)

    # 50%~60% 灰区消除：同业务员其他店 4/7 (57.1% > 50%) 仍正确判为高应收选择性控供
    r_mid = diagnose_sales_org_incentive_supply(
        PeopleSupplyCaseInput(
            case_id="PS-GRAY-ZONE",
            grain=g,
            current_rep_user_id="rep-1",
            assignment_changed_within_days=None,
            prior_rep_user_id=None,
            store_baseline_orders=6,
            store_current_orders=0,
            days_since_last_store_order=32,
            rep_other_active_stores_baseline=7,
            rep_other_active_stores_current=4,
            ar_balance_cents=460_000,
            credit_limit_cents=500_000,
            data_authenticity="simulated",
        )
    )
    assert r_mid.current_judgment.fault_stage == "ar_pressure_suppression"
    assert r_mid.risk_growth_dual_path is not None
    _assert_verifier_and_fluff(r_mid)


def test_chinese_blindspot_incubation_and_advisor_intent_routing() -> None:
    snap = DiagnosisSnapshot(
        "SNAP-ZH",
        "apparent_churn_hidden_blocker",
        "1.0.0",
        "CASE-ZH",
        date(2026, 11, 1),
        "reorder_gap_signal",
        "rep_follow_up_churn",
        "supported",
        {"reorder_gap_signal": "fail"},
        "b2b_wholesale_supply",
        "sha-zh",
        "simulated",
    )
    zh_fbs = (
        FeedbackRecord(
            "FB-ZH-1",
            "SNAP-ZH",
            "rep-1",
            "sales",
            date(2026, 11, 5),
            "reclassified",
            "false_positive",
            actual_fault_stage="市政修路封门",
            actual_reason="门口市政修路围挡导致客流腰斩",
        ),
        FeedbackRecord(
            "FB-ZH-2",
            "SNAP-ZH",
            "rep-2",
            "sales",
            date(2026, 11, 6),
            "reclassified",
            "false_positive",
            actual_fault_stage="市政修路，封门！",
            actual_reason="道路封堵货车进不去门店暂停要货",
        ),
        FeedbackRecord(
            "FB-ZH-3",
            "SNAP-ZH",
            "ops-1",
            "ops",
            date(2026, 11, 8),
            "reclassified",
            "false_positive",
            actual_fault_stage="市政修路 封门",
            actual_reason="核实路段施工封闭，店主电话13900001111反馈暂不补货",
        ),
    )
    zh_props = synthesize_tool_incubation_proposals((snap,), zh_fbs, min_cluster_feedbacks=3)
    assert len(zh_props) == 1
    zp = zh_props[0]
    assert zp.tool_id.startswith("inc_zh_")
    assert "市政修路封门" in zp.name
    assert "13900001111" not in zp.trigger_blindspot_summary
    assert zp.status == "pending_human_promotion"
    assert zp.auto_applied is False

    # 啄客AI 参谋意图分类：精准命中四层增长诊断，且不误伤既有意图
    assert (
        classify_advisor_intent("华东老店超期未下单停购，是不是业务员高应收主动控供？")
        == "growth_meta_diagnosis"
    )
    assert classify_advisor_intent("旺季保现金还是放货冲量？给我双路径拍板") == (
        "growth_meta_diagnosis"
    )
    assert classify_advisor_intent("本期经营全貌怎么样？卖了多少钱？") == "overview"
    assert classify_advisor_intent("毛利三因子瀑布怎么拆解？") == "margin_waterfall"
    assert classify_advisor_intent("业务员团队人效排行怎么样？") == "efficiency"
