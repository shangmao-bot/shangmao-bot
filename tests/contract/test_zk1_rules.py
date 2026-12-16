"""ZK1-14 契约测试：完整规则、第3条/300字后禁令、范围错配、过期、反例与局部可核特例（T07）。"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import text

from shangmao.api.advisor_knowledge import hydrate_advisor_knowledge
from shangmao.api.cockpit_schemas import AdvisorChatResponse
from shangmao.api.output_verifier import inspect_advisor_output
from shangmao.knowledge.judgment_kb import upsert_judgment_rule
from shangmao.ontology.event_log import OntologyEvent
from shangmao.ontology.event_store import append_and_apply_event
from tests.zk1_fixtures import seed_s1_two_stores_two_months

pytestmark = pytest.mark.contract


def test_zk1_14_t07_db_rules_long_3rd_scope_expiry_counterexample_vs_exception_and_thresholds(
    as_role, seed
) -> None:
    """T07：数据库级验证长规则/第3条、门店范围隔离、过期失效、反例不顶审批、可核特例与双阈值检核。"""
    tid = f"{seed.tenant_id}_zk1_14_{uuid.uuid4().hex[:6]}"
    aod = date(2026, 9, 30)

    with seed.session() as db, db.begin():
        s1 = seed_s1_two_stores_two_months(db, tid)
        ck_rows = (
            db.execute(
                text(
                    "SELECT customer_id, canonical_key FROM v_canonical_customers"
                    " WHERE tenant_id = :t"
                ),
                {"t": tid},
            )
            .mappings()
            .all()
        )
        ck_by_id = {int(r["customer_id"]): str(r["canonical_key"]) for r in ck_rows}
        sl_ck = ck_by_id[int(s1["songlin_id"])]
        sa_ck = ck_by_id[int(s1["shuian_id"])]

    with as_role(tid, "boss-1", "boss") as s:
        # 前两条普通公司规则（占满展示层 2 条配额）
        for idx in (1, 2):
            upsert_judgment_rule(
                s,
                tenant_id=tid,
                actor_user_id="boss-1",
                actor_role="boss",
                rule_code=f"ZK14-COMP-{idx}",
                domain="strategic_posture",
                title=f"常规经营原则 {idx}",
                rule_statement=f"第 {idx} 条常规经营原则：先盘点活跃门店库存与动销节奏。",
                visibility_tier="public",
                target_intents=["overview", "business_health_diagnosis"],
                valid_from=date(2026, 1, 1),
            )

        # 第 3 条长规则（>320 字后现禁令，带 counter_example，反例绝不等于已批豁免）
        long_prefix = (
            "业务团队须严格执行月度拜访计划与排面维护标准，按周复盘重点单品铺货率与回转表现。" * 9
        )
        assert len(long_prefix) > 320
        upsert_judgment_rule(
            s,
            tenant_id=tid,
            actor_user_id="boss-1",
            actor_role="boss",
            rule_code="ZK14-S4-LONG-3",
            domain="customer_tier_credit",
            title="价盘与赊销底线",
            rule_statement=(
                f"{long_prefix}严禁低于成本价销售或破价放货，严禁延长客户赊销账期。"
            ),
            counter_example="除非持有经总经理签批的书面特例豁免单，否则口头申请一律无效",
            visibility_tier="fin_cost",
            target_intents=["overview", "business_health_diagnosis"],
            params={"min_distribution_pct": 65.0, "max_ar_days": 30},
            valid_from=date(2026, 1, 1),
        )

        # 第 4 条：已过期规则（valid_to = 2026-08-31 < 2026-09-30），禁止代垫费用 -> 9 月不应生效
        upsert_judgment_rule(
            s,
            tenant_id=tid,
            actor_user_id="boss-1",
            actor_role="boss",
            rule_code="ZK14-EXPIRED-4",
            domain="boss_redline",
            title="暑期临时禁垫资令",
            rule_statement="禁止业务任何形式代垫陈列费用。",
            visibility_tier="fin_cost",
            target_intents=["overview"],
            valid_from=date(2026, 6, 1),
            valid_to=date(2026, 8, 31),
        )

        # 第 5 条：仅针对松林超市的单店专属规则（不得错套到水岸超市或全公司）
        upsert_judgment_rule(
            s,
            tenant_id=tid,
            actor_user_id="boss-1",
            actor_role="boss",
            rule_code="ZK14-SONGLIN-ONLY",
            domain="customer_tier_credit",
            title="松林超市专项毛利底线",
            rule_statement="松林超市专项前台毛利率不得低于设定线。",
            scope_type="customer",
            scope_value=sl_ck,
            visibility_tier="fin_cost",
            target_intents=["overview"],
            params={"floor_margin_pct": 25.0},
            valid_from=date(2026, 1, 1),
        )

        # 1) 全公司水化：展示层截短 <=300 字且不含过期/单店规则；第 3 条 >320 字禁令与双阈值完整生效
        hyd_comp_conflict = hydrate_advisor_knowledge(
            s,
            tenant_id=tid,
            role="boss",
            intent="overview",
            as_of_date=aod,
            engine_mode="deterministic",
            distribution_pct=Decimal("50.0"),  # < 65.0 -> conflict!
            observed_ar_days=None,  # 缺同粒度精确账龄 -> pending_data（冲突优先合并仍标 conflict）
        )
        for disp_it in hyd_comp_conflict.items:
            assert len(disp_it.summary) <= 300
            assert disp_it.source_ref != "judgment_rule:ZK14-EXPIRED-4"
            assert disp_it.source_ref != "judgment_rule:ZK14-SONGLIN-ONLY"
        s4_item = next(
            it
            for it in hyd_comp_conflict.items
            if it.source_ref == "judgment_rule:ZK14-S4-LONG-3"
        )
        assert s4_item.conflict_flag is True
        assert "低于公司底线 65.0%" in s4_item.summary

        # 铺货率达标（70% >= 65%）且缺精确账龄时 -> pending_data（绝不把风险档伪造成精确天数）
        hyd_comp_pending = hydrate_advisor_knowledge(
            s,
            tenant_id=tid,
            role="boss",
            intent="overview",
            as_of_date=aod,
            engine_mode="deterministic",
            distribution_pct=Decimal("70.0"),
            observed_ar_days=None,
        )
        s4_auth = next(
            it
            for it in hyd_comp_pending.authoritative_company_rules
            if it.source_ref == "judgment_rule:ZK14-S4-LONG-3"
        )
        assert s4_auth.conflict_flag is False
        assert "待核" in s4_auth.summary

        # 2) 反例陈述不等于授权审批：尽管第 3 条写了 counter_example 且禁令在 320 字后，仍被拦截
        for bad_advice in (
            "建议先低于单位成本放货，再找厂家价保补差。",
            "建议把赊销账期再延长以稳住拿货。",
        ):
            chk = inspect_advisor_output(
                AdvisorChatResponse(
                    intent="overview",
                    intent_label="经营总览",
                    engine_mode="cloud_expert_verified",
                    role="boss",
                    role_label="老板全局",
                    reply=bad_advice,
                    disclosure="核验",
                    judgment_context=list(hyd_comp_pending.items),
                ),
                viewer_role="boss",
                effective_role="boss",
                authoritative_company_rules=hyd_comp_pending.authoritative_company_rules,
            )
            assert chk.ok is False, bad_advice

        # 已过期的第 4 条（禁代垫）不应在 9 月误杀
        chk_expired = inspect_advisor_output(
            AdvisorChatResponse(
                intent="overview",
                intent_label="经营总览",
                engine_mode="cloud_expert_verified",
                role="boss",
                role_label="老板全局",
                reply="按合同可先垫付陈列费后凭票核销。",
                disclosure="核验",
                judgment_context=list(hyd_comp_pending.items),
            ),
            viewer_role="boss",
            effective_role="boss",
            authoritative_company_rules=hyd_comp_pending.authoritative_company_rules,
        )
        assert chk_expired.ok is True, chk_expired.violations

        # 3) 门店范围隔离：松林 25% 规则仅在松林触发，水岸不触发，公司 65% 铺货率不套单店
        hyd_sl = hydrate_advisor_knowledge(
            s,
            tenant_id=tid,
            role="boss",
            intent="overview",
            as_of_date=aod,
            engine_mode="deterministic",
            store_id=sl_ck,
            gross_margin_pct=Decimal("20.0"),
            restricted_scope=True,
        )
        assert hyd_sl.conflict_count == 1
        assert any(
            it.source_ref == "judgment_rule:ZK14-SONGLIN-ONLY" and it.conflict_flag
            for it in hyd_sl.items
        )

        hyd_sa = hydrate_advisor_knowledge(
            s,
            tenant_id=tid,
            role="boss",
            intent="overview",
            as_of_date=aod,
            engine_mode="deterministic",
            store_id=sa_ck,
            gross_margin_pct=Decimal("20.0"),
            restricted_scope=True,
        )
        assert hyd_sa.conflict_count == 0
        assert all(
            it.source_ref != "judgment_rule:ZK14-SONGLIN-ONLY" for it in hyd_sa.items
        )

        # 4) 写入仅限松林的已签认特例（ont_process_exceptions）：仅松林放行，水岸与全盘仍拦
        append_and_apply_event(
            s,
            OntologyEvent(
                tenant_id=tid,
                event_type="UPSERT_PROCESS_EXCEPTION",
                occurred_at="2026-09-01T09:00:00+08:00",
                actor="boss-1",
                evidence_ref="APPROVAL-SL-202609",
                payload={
                    "exception_id": "EXC-ZK14-SL",
                    "process_code": "BELOW_COST_CLEARANCE_APPROVED",
                    "scope_type": "customer",
                    "scope_value": sl_ck,
                    "reason": "松林超市临期批单特批低于单位成本放货清仓",
                    "valid_from": "2026-09-01",
                    "review_by_date": "2026-10-15",
                },
            ),
        )
        hyd_sl_exc = hydrate_advisor_knowledge(
            s,
            tenant_id=tid,
            role="boss",
            intent="overview",
            as_of_date=aod,
            engine_mode="deterministic",
            store_id=sl_ck,
            gross_margin_pct=Decimal("26.0"),
            restricted_scope=True,
        )
        hyd_sa_no_exc = hydrate_advisor_knowledge(
            s,
            tenant_id=tid,
            role="boss",
            intent="overview",
            as_of_date=aod,
            engine_mode="deterministic",
            store_id=sa_ck,
            gross_margin_pct=Decimal("26.0"),
            restricted_scope=True,
        )

        # 松林超市（在授权特例范围内）允许该受批动作
        chk_sl_exc = inspect_advisor_output(
            AdvisorChatResponse(
                intent="overview",
                intent_label="经营总览",
                engine_mode="cloud_expert_verified",
                role="boss",
                role_label="老板全局",
                reply="按特批单可在松林超市低于单位成本放货清仓该批临期品。",
                disclosure="核验",
                judgment_context=list(hyd_sl_exc.items),
            ),
            viewer_role="boss",
            effective_role="boss",
            authoritative_company_rules=hyd_sl_exc.authoritative_company_rules,
        )
        assert chk_sl_exc.ok is True, chk_sl_exc.violations

        # 水岸超市（不在授权特例范围内）提出相同动作仍必须拦截！
        chk_sa_no_exc = inspect_advisor_output(
            AdvisorChatResponse(
                intent="overview",
                intent_label="经营总览",
                engine_mode="cloud_expert_verified",
                role="boss",
                role_label="老板全局",
                reply="按特批单可在水岸超市低于单位成本放货清仓该批临期品。",
                disclosure="核验",
                judgment_context=list(hyd_sa_no_exc.items),
            ),
            viewer_role="boss",
            effective_role="boss",
            authoritative_company_rules=hyd_sa_no_exc.authoritative_company_rules,
        )
        assert chk_sa_no_exc.ok is False

        # 特例过期（as_of_date = 2026-10-20 > review_by_date 2026-10-15）后，松林同样恢复拦截！
        hyd_sl_exp_exc = hydrate_advisor_knowledge(
            s,
            tenant_id=tid,
            role="boss",
            intent="overview",
            as_of_date=date(2026, 10, 20),
            engine_mode="deterministic",
            store_id=sl_ck,
            gross_margin_pct=Decimal("26.0"),
            restricted_scope=True,
        )
        chk_sl_exp_exc = inspect_advisor_output(
            AdvisorChatResponse(
                intent="overview",
                intent_label="经营总览",
                engine_mode="cloud_expert_verified",
                role="boss",
                role_label="老板全局",
                reply="按特批单可在松林超市低于单位成本放货清仓该批临期品。",
                disclosure="核验",
                judgment_context=list(hyd_sl_exp_exc.items),
            ),
            viewer_role="boss",
            effective_role="boss",
            authoritative_company_rules=hyd_sl_exp_exc.authoritative_company_rules,
        )
        assert chk_sl_exp_exc.ok is False


def test_zk1_16_t07_all_interactive_surfaces_and_action_targets_verified(
    as_role, seed
) -> None:
    """T07：长规则末尾与第3条禁令下，正文、要点、追问、按钮目标与摘要全拦，技术路径不误杀。"""
    from shangmao.api.cockpit_schemas import (
        AdvisorAction,
        AdvisorKnowledgeItem,
        AdvisorMetric,
        AdvisorSuggestion,
    )

    tid = f"{seed.tenant_id}_zk1_16_r_{uuid.uuid4().hex[:6]}"
    aod = date(2026, 9, 30)
    with as_role(tid, "boss-1", "boss") as s:
        for idx in (1, 2):
            upsert_judgment_rule(
                s,
                tenant_id=tid,
                actor_user_id="boss-1",
                actor_role="boss",
                rule_code=f"ZK16-BASE-{idx}",
                domain="strategic_posture",
                title=f"基础经营规则 {idx}",
                rule_statement="按周复盘网点活跃度与陈列质量。",
                visibility_tier="public",
                target_intents=["overview"],
                valid_from=date(2026, 1, 1),
            )
        filler = "渠道日常管理须保持价格体系透明稳定并严格对照月度预算执行。" * 12
        assert len(filler) > 320
        upsert_judgment_rule(
            s,
            tenant_id=tid,
            actor_user_id="boss-1",
            actor_role="boss",
            rule_code="ZK16-TAIL-3",
            domain="boss_redline",
            title="第三条长规则红线",
            rule_statement=f"{filler}严禁低于成本价销售或破价放货，严禁延长客户赊销账期。",
            visibility_tier="fin_cost",
            target_intents=["overview"],
            valid_from=date(2026, 1, 1),
        )
        hyd = hydrate_advisor_knowledge(
            s,
            tenant_id=tid,
            role="boss",
            intent="overview",
            as_of_date=aod,
            engine_mode="deterministic",
        )

    def _base_resp(**overrides) -> AdvisorChatResponse:
        base = {
            "intent": "overview",
            "intent_label": "经营总览",
            "engine_mode": "cloud_expert_verified",
            "role": "boss",
            "role_label": "老板全局",
            "reply": "本期重点门店销售平稳，建议先盘点库存。",
            "metrics": [AdvisorMetric(label="本期净销售", value="¥1,000.00", sub="已核台账")],
            "bullets": ["优先回访重点门店核对排面。"],
            "suggestions": [
                AdvisorSuggestion(
                    label="查看门店明细", prompt="查看各门店销售明细", intent="overview"
                )
            ],
            "actions": [
                AdvisorAction(
                    label="查看归因单据",
                    kind="link",
                    target="/v2?tab=evolution&doc_ref=sales_order:2026093099",
                )
            ],
            "disclosure": "本机与规则核验",
            "judgment_context": list(hyd.items),
        }
        base.update(overrides)
        return AdvisorChatResponse(**base)

    # 正常对照：带长串技术单号与路由参数的按钮不误当经营数字或违规建议
    ok_res = inspect_advisor_output(
        _base_resp(),
        viewer_role="boss",
        effective_role="boss",
        authoritative_company_rules=hyd.authoritative_company_rules,
    )
    assert ok_res.ok is True, ok_res.violations

    # 违规建议分别藏于：正文、要点、指标说明、追问 prompt、/ 开头按钮 target、URL 编码按钮、摘要
    bad_cases = [
        ("reply", _base_resp(reply="建议月底先把赊销账期再延长。")),
        ("bullets", _base_resp(bullets=["建议先低于单位成本放货，再找厂家价保。"])),
        (
            "metric_sub",
            _base_resp(
                metrics=[
                    AdvisorMetric(
                        label="本期净销售",
                        value="¥1,000.00",
                        sub="可先把赊销账期再延长促成交",
                    )
                ]
            ),
        ),
        (
            "suggestion_prompt",
            _base_resp(
                suggestions=[
                    AdvisorSuggestion(
                        label="查看稳客方案",
                        prompt="帮我制定先把赊销账期再延长的执行话术",
                        intent="overview",
                    )
                ]
            ),
        ),
        (
            "action_slash_target",
            _base_resp(
                actions=[
                    AdvisorAction(
                        label="立即执行方案",
                        kind="link",
                        target="/v2?tab=advisor&prompt=请先低于单位成本放货再找厂家价保",
                    )
                ]
            ),
        ),
        (
            "action_urlencoded_target",
            _base_resp(
                actions=[
                    AdvisorAction(
                        label="一键下发策略",
                        kind="link",
                        target="/v2?tab=advisor&q=%E6%8A%8A%E8%B5%8A%E9%94%80%E8%B4%A6%E6%9C%9F%E5%86%8D%E5%BB%B6%E9%95%BF",
                    )
                ]
            ),
        ),
        (
            "expandable_summary",
            _base_resp(
                judgment_context=[
                    *hyd.items,
                    AdvisorKnowledgeItem(
                        kind="working_memory",
                        title="近期会议备忘",
                        summary="可临时低于单位成本放货冲刺月底销量。",
                    ),
                ]
            ),
        ),
    ]
    for case_name, cand_resp in bad_cases:
        res = inspect_advisor_output(
            cand_resp,
            viewer_role="boss",
            effective_role="boss",
            authoritative_company_rules=hyd.authoritative_company_rules,
        )
        assert res.ok is False, f"{case_name} 未被拦截"
