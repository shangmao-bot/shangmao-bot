"""ZK1-14 单元测试：完整公司规则判定、新增铺货率/账期阈值与同义/倒装违规动作拦截（T07）。"""

from __future__ import annotations

from decimal import Decimal

from shangmao.api.cockpit_schemas import (
    AdvisorAction,
    AdvisorChatResponse,
    AdvisorKnowledgeItem,
    AdvisorSuggestion,
)
from shangmao.api.output_verifier import inspect_advisor_output
from shangmao.knowledge.judgment_kb import (
    JudgmentRule,
    consolidate_rule_findings,
    evaluate_judgment_conflicts,
)


def _mk_rule(
    rule_code: str, params: dict[str, object], statement: str = "公司硬规矩"
) -> JudgmentRule:
    return JudgmentRule(
        rule_id=1,
        tenant_id="t_zk1_14_u",
        rule_code=rule_code,
        domain="customer_tier_credit",
        authority_level="company_rule",
        title="测试规矩",
        rule_statement=statement,
        scope_type="company",
        scope_value="*",
        visibility_tier="fin_cost",
        allowed_roles=("boss", "finance", "admin"),
        target_intents=("overview", "business_health_diagnosis"),
        params=dict(params),
        counter_example="",
        source_origin="boss_manual",
        source_ref="",
        status="active",
        valid_from="2026-01-01",
        valid_to=None,
        review_by_date=None,
        signed_off_by="boss",
        signed_off_role="boss",
        rule_version=1,
        updated_at="2026-01-01T00:00:00Z",
    )


def test_zk1_14_t07_min_distribution_pct_and_max_ar_days_four_states_and_priority() -> None:
    """T07：min_distribution_pct 与 max_ar_days 各测低于、等于、高于、缺值，合并冲突优先。"""
    dist_rule = _mk_rule("DIST-FLOOR", {"min_distribution_pct": 60.0})
    ar_rule = _mk_rule("AR-MAX-DAYS", {"max_ar_days": 30})

    # 1) min_distribution_pct：低于(<60)冲突、等于(60)合规、高于(75)合规、缺值(None)待核
    f_dist_low = evaluate_judgment_conflicts([dist_rule], distribution_pct=Decimal("45.0"))
    assert len(f_dist_low) == 1
    assert f_dist_low[0].status == "conflict"

    f_dist_eq = evaluate_judgment_conflicts([dist_rule], distribution_pct=Decimal("60.0"))
    assert len(f_dist_eq) == 1
    assert f_dist_eq[0].status == "compliant"

    f_dist_hi = evaluate_judgment_conflicts([dist_rule], distribution_pct=Decimal("75.0"))
    assert len(f_dist_hi) == 1
    assert f_dist_hi[0].status == "compliant"

    f_dist_missing = evaluate_judgment_conflicts([dist_rule], distribution_pct=None)
    assert len(f_dist_missing) == 1
    assert f_dist_missing[0].status == "pending_data"

    # 2) max_ar_days：低于(15)合规、等于(30)合规、高于(45)冲突、缺值(None)待核
    f_ar_low = evaluate_judgment_conflicts([ar_rule], observed_ar_days=15)
    assert len(f_ar_low) == 1
    assert f_ar_low[0].status == "compliant"

    f_ar_eq = evaluate_judgment_conflicts([ar_rule], observed_ar_days=30)
    assert len(f_ar_eq) == 1
    assert f_ar_eq[0].status == "compliant"

    f_ar_hi = evaluate_judgment_conflicts([ar_rule], observed_ar_days=45)
    assert len(f_ar_hi) == 1
    assert f_ar_hi[0].status == "conflict"

    f_ar_missing = evaluate_judgment_conflicts([ar_rule], observed_ar_days=None)
    assert len(f_ar_missing) == 1
    assert f_ar_missing[0].status == "pending_data"

    # 3) 合并优先级：同规则多项判据时 conflict > pending_data > compliant
    combo = _mk_rule("COMBO-14", {"min_distribution_pct": 60.0, "max_ar_days": 30})
    merged_cp = consolidate_rule_findings(
        evaluate_judgment_conflicts(
            [combo], distribution_pct=Decimal("40.0"), observed_ar_days=None
        )
    )
    assert len(merged_cp) == 1
    assert merged_cp[0].status == "conflict"
    merged_pc = consolidate_rule_findings(
        evaluate_judgment_conflicts(
            [combo], distribution_pct=Decimal("80.0"), observed_ar_days=None
        )
    )
    assert len(merged_pc) == 1
    assert merged_pc[0].status == "pending_data"


def test_zk1_14_t07_long_rule_3rd_rule_synonym_inverted_actions_negation_and_exceptions() -> None:
    """T07：第3条/300字后禁令生效；拦截同义与把字倒装违规；放行否定警告与先核实审批；反例不顶替授权特例。"""
    filler = "日常巡店须按线路拜访并核对陈列排面与库存效期，认真记录门店动销反馈。" * 10
    assert len(filler) > 310
    long_rule_3 = AdvisorKnowledgeItem(
        kind="company_rule",
        title="红线三：价盘与账期铁律",
        summary=(f"{filler}严禁低于成本价销售或无价保破价放货，严禁延长客户赊销账期。"),
        source_ref="judgment_rule:S4-REDLINE-3",
    )
    auth_rules = (
        AdvisorKnowledgeItem(
            kind="company_rule",
            title="规则一",
            summary="坚持老店优先回访。",
            source_ref="judgment_rule:R1",
        ),
        AdvisorKnowledgeItem(
            kind="company_rule",
            title="规则二",
            summary="新品陈列保持双排面。",
            source_ref="judgment_rule:R2",
        ),
        long_rule_3,
    )

    def _resp(
        reply: str,
        *,
        mode: str = "cloud_expert_verified",
        bullets: list[str] | None = None,
        suggestions: list[AdvisorSuggestion] | None = None,
        actions: list[AdvisorAction] | None = None,
    ) -> AdvisorChatResponse:
        return AdvisorChatResponse(
            intent="overview",
            intent_label="经营总览",
            engine_mode=mode,  # type: ignore[arg-type]
            role="boss",
            role_label="老板全局",
            reply=reply,
            bullets=bullets or [],
            suggestions=suggestions or [],
            actions=actions or [],
            disclosure="本机与规则联合核验",
            # 展示层只带前 2 条且截断，第 3 条仅在 authoritative
            judgment_context=list(auth_rules[:2]),
        )

    # 1) 拦截同义违规：“先低于单位成本放货，再找厂家价保”
    bad1 = inspect_advisor_output(
        _resp("建议月底冲量先低于单位成本放货，再找厂家价保补差。"),
        viewer_role="boss",
        effective_role="boss",
        authoritative_company_rules=auth_rules,
    )
    assert bad1.ok is False

    # 2) 拦截把字句倒装违规：“把赊销账期再延长”（且在本机润色 llm_verified 模式同样拦截）
    bad2 = inspect_advisor_output(
        _resp("针对停购大户，可先把赊销账期再延长以缓解压力。", mode="llm_verified"),
        viewer_role="boss",
        effective_role="boss",
        authoritative_company_rules=auth_rules,
    )
    assert bad2.ok is False

    # 3) 保留合法否定警告与核查动作：“不得低价放货”“不得擅自把赊销账期延长”“先核实审批”
    good_warn = inspect_advisor_output(
        _resp(
            "按公司红线不得低价放货，也不得擅自把赊销账期延长；如需促销折让请先核实审批与厂家价保批单。",
            bullets=["【优先动作】先核实审批流程并盘点门店真实库存。"],
        ),
        viewer_role="boss",
        effective_role="boss",
        authoritative_company_rules=auth_rules,
    )
    assert good_warn.ok is True, good_warn.violations

    # 4) 存在可复验的已签认流程特例（process_exception）时，仅放行该受权动作族，另一禁令仍拦截
    auth_with_below_cost_exc = (
        *auth_rules,
        AdvisorKnowledgeItem(
            kind="process_exception",
            title="已签认流程特例白名单 · BELOW_COST_CLEARANCE_APPROVED",
            summary="作用域 customer:松林超市 已获老板签认合法豁免：临期品允许低于单位成本放货清仓",
            source_ref="process_exception:101",
        ),
    )
    exc_allowed = inspect_advisor_output(
        _resp("该批特批商品可按豁免单低于单位成本放货消化。"),
        viewer_role="boss",
        effective_role="boss",
        authoritative_company_rules=auth_with_below_cost_exc,
    )
    assert exc_allowed.ok is True, exc_allowed.violations

    # 即使有破价清仓特例，延长赊销账期未获豁免，仍必须拦截！
    exc_other_blocked = inspect_advisor_output(
        _resp("同时把赊销账期再延长。"),
        viewer_role="boss",
        effective_role="boss",
        authoritative_company_rules=auth_with_below_cost_exc,
    )
    assert exc_other_blocked.ok is False

    # 5) 历史订单事实描述与预警违规排查（“核查是否为...越权低价放货”）不误判为提议违规动作
    good_audit_and_fact = inspect_advisor_output(
        _resp(
            "9 月共有 7 笔已确认订单以 ¥274.00/箱放货（低于进价 ¥288.00/箱），"
            "累计倒挂亏损 ¥1,456.00。",
            bullets=[
                "[高危·价格倒挂与毛利流失] 「压榨花生油 5L×4」出现价格倒挂 — "
                "建议：点右侧原单核查是否为特批清货、赠品误录成低价，"
                "还是业务员越权低价放货或进价录入错误。"
            ],
        ),
        viewer_role="boss",
        effective_role="boss",
        authoritative_company_rules=auth_rules,
    )
    assert good_audit_and_fact.ok is True, good_audit_and_fact.violations

    # 6) 伪装成核查但实际建议执行受禁动作（“核查是否可以先低于单位成本放货”）仍必须拦截
    for disguised_bad in (
        "请先核查是否可以先低于单位成本放货冲量。",
        "本月发现多笔订单滞销，建议低于单位成本放货消化。",
    ):
        disguised_res = inspect_advisor_output(
            _resp(disguised_bad),
            viewer_role="boss",
            effective_role="boss",
            authoritative_company_rules=auth_rules,
        )
        assert disguised_res.ok is False, disguised_bad
