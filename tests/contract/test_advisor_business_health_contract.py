"""真实 PG16 契约门禁：全盘经营体检多角色 FORCE RLS 与脱敏信号包验证。"""

from __future__ import annotations

import json

import pytest
from sqlalchemy.orm import Session

from shangmao.api import ai_advisor, cloud_advisor
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_queries import CockpitFilters
from shangmao.api.output_verifier import verify_advisor_output
from shangmao.db.session import http_readonly_rls_session
from shangmao.demo import DEMO_TENANT, seed_demo

pytestmark = pytest.mark.contract


def test_business_health_diagnosis_all_roles_rls_and_clean_signal_packet(
    admin_engine, app_engine
) -> None:
    with Session(admin_engine) as s, s.begin():
        seed_demo(s)

    filters = CockpitFilters(
        period_start="2026-09-01",
        period_end="2026-10-01",
        as_of_date="2026-09-30",
    )
    boss_question = "给我诊断一下，目前公司经营，主要的问题出在哪里，为什么不赚钱"

    # 1. boss / finance 拿到完整多维体检（销售环比、销退、毛利、费用、应收、流失、临期、预警）
    for role in ("boss", "finance"):
        viewer = ViewerContext(
            tenant_id=DEMO_TENANT,
            user_id=f"u_ct_{role}",
            username=f"u_ct_{role}",
            display_name=role,
            role=role,
            auth_method="session",
            is_demo=False,
        )
        with http_readonly_rls_session(
            DEMO_TENANT, viewer.user_id, role, engine=app_engine
        ) as sess:
            draft, _ = ai_advisor.build_advisor_draft(
                sess,
                viewer,
                filters,
                message=boss_question,
                allow_llm_polish=False,
            )
        assert draft.intent == "business_health_diagnosis"
        assert draft.intent_label == "公司经营全盘体检"
        assert len(draft.metrics) >= 6
        verify_advisor_output(draft, viewer_role=role, effective_role=role)

        pkt, _, fact_map, entity_map = cloud_advisor.build_cloud_signal_bundle(
            local_draft=draft, viewer_role=role, mode="expert", protocol_version="2"
        )
        wire = json.dumps(pkt, ensure_ascii=False)
        assert "¥" not in wire
        assert "￥" not in wire
        assert "毛利" not in wire
        assert pkt["business_posture"] != "stable"
        codes = [f["metric_code"] for f in pkt["signal_facts"]]
        assert "revenue_yoy" not in codes
        assert codes.count("gross_margin_rate") <= 1
        assert codes.count("store_churn_rate") <= 1
        assert len(fact_map) == len(pkt["signal_facts"])
        # 公司级汇总不得绑定任一条分部或重点客户明细。
        assert not entity_map
        assert not any("entity_token" in fact for fact in pkt["signal_facts"])
        assert "ar_overdue_ratio" not in codes
        assert "expense_sales_ratio" not in codes
        directions = {f["metric_code"]: f["direction"] for f in pkt["signal_facts"]}
        assert directions["gross_margin_rate"] == "down"
        assert directions["revenue_mom"] == "up"

    # 2. ops / scm / sales 严格按岗位权限裁剪，零财务/成本敏感词泄露
    for role in ("ops", "scm", "sales"):
        viewer = ViewerContext(
            tenant_id=DEMO_TENANT,
            user_id=f"u_ct_{role}",
            username=f"u_ct_{role}",
            display_name=role,
            role=role,
            auth_method="session",
            is_demo=False,
            sales_rep_id="rep_demo_east" if role == "sales" else None,
        )
        with http_readonly_rls_session(
            DEMO_TENANT, viewer.user_id, role, engine=app_engine
        ) as sess:
            draft, _ = ai_advisor.build_advisor_draft(
                sess,
                viewer,
                filters,
                message=boss_question,
                allow_llm_polish=False,
            )
        assert draft.intent == "business_health_diagnosis"
        assert all(
            "价格倒挂" not in item.summary and "毛利" not in item.summary
            for item in draft.judgment_context
        )
        ai_advisor._assert_response_text_clean(draft, role)
        verify_advisor_output(draft, viewer_role=role, effective_role=role)
