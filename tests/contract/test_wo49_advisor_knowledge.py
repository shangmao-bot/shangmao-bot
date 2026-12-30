"""WO-49（K04 + K10）回归门禁：公司规则判据合并与门店/截数日取证过滤。

覆盖口径（全部使用合成演示数据，不触碰任何真实客户数据）：
- K04：同一条公司规则同时配置多项判据（如 FIN-MARGIN-FLOOR 的 15% 毛利底线 + 零倒挂）时，
  合并结论必须任一冲突优先、缺数单列，且与判据产出顺序无关（冲突加合规 / 合规加冲突 /
  待核加合规互换后结论一致）；经营全盘体检意图（business_health_diagnosis）必须检验
  已配置的适用经营底线，不再因规则未声明该意图而命中 0 条。
- K10：公司现场事实先匹配当前门店与截数日，再按相关 SKU 收窄；无本店证据留空，
  解析不到关联门店时不检索无关门店；跨店类比（公司级取证）须另列适用条件；
  工作记忆统计同样按截数日过滤。
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.advisor_knowledge import (
    HydratedRoleKnowledge,
    hydrate_advisor_knowledge,
)
from shangmao.api.cockpit_schemas import AdvisorKnowledgeItem
from shangmao.knowledge.judgment_kb import (
    JudgmentRule,
    RuleConflictFinding,
    consolidate_rule_findings,
    evaluate_judgment_conflicts,
    seed_demo_judgment_rules,
)

pytestmark = pytest.mark.contract


def _mk_rule(code: str, params: dict[str, Any]) -> JudgmentRule:
    return JudgmentRule(
        rule_id=1,
        tenant_id="t-wo49",
        rule_code=code,
        domain="boss_redline",
        authority_level="company_rule",
        title="前台毛利率底线 15.0%，严禁无价保击穿进价倒挂",
        rule_statement="公司整体前台毛利率不低于 15.0%；任何单品严禁低于单位成本价放货。",
        scope_type="company",
        scope_value="*",
        visibility_tier="fin_cost",
        allowed_roles=("boss", "finance", "admin"),
        target_intents=("overview", "alerts", "margin_waterfall"),
        params=params,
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


def test_k04_dual_criteria_conflict_wins_and_order_independent() -> None:
    """K04：多项判据合并后冲突优先、缺数单列，判据顺序互换结论不变。"""
    dual = _mk_rule(
        "FIN-MARGIN-FLOOR",
        {"floor_margin_pct": 15.0, "zero_inversion_redline": True},
    )

    # 冲突加合规：毛利率 10% 触线 + 零倒挂合规。原始判据先冲突后合规，
    # 直接按规则编号建字典会只剩合规那条（历史缺陷），合并后必须仍是冲突且保留两条判据。
    raw_bad = evaluate_judgment_conflicts(
        [dual], gross_margin_pct=Decimal("10.00"), active_inversion_count=0
    )
    assert [f.status for f in raw_bad] == ["conflict", "compliant"]
    merged_bad = consolidate_rule_findings(raw_bad)
    assert len(merged_bad) == 1
    assert merged_bad[0].rule_code == "FIN-MARGIN-FLOOR"
    assert merged_bad[0].status == "conflict"
    assert "低于老板设定底线" in merged_bad[0].summary
    assert "符合公司红线" in merged_bad[0].summary

    # 合规加冲突：毛利达标但出现倒挂，合并后仍必须是冲突。
    raw_flip = evaluate_judgment_conflicts(
        [dual], gross_margin_pct=Decimal("18.00"), active_inversion_count=3
    )
    assert [f.status for f in raw_flip] == ["compliant", "conflict"]
    merged_flip = consolidate_rule_findings(raw_flip)
    assert merged_flip[0].status == "conflict"
    assert "符合公司底线" in merged_flip[0].summary
    assert "价格倒挂预警" in merged_flip[0].summary

    # 待核加合规：缺毛利实数（NULL != 0）单列待核，不得判成合规。
    raw_null = evaluate_judgment_conflicts(
        [dual], gross_margin_pct=None, active_inversion_count=0
    )
    merged_null = consolidate_rule_findings(raw_null)
    assert merged_null[0].status == "pending_data"
    assert "待核" in merged_null[0].summary
    assert "符合公司红线" in merged_null[0].summary

    # 顺序互换（端到端）：同 rule_code 拆成两条单判据规则，任意调用顺序合并结论一致。
    rule_inv = _mk_rule("FIN-DUAL", {"zero_inversion_redline": True})
    rule_margin = _mk_rule("FIN-DUAL", {"floor_margin_pct": 15.0})
    a = consolidate_rule_findings(
        evaluate_judgment_conflicts(
            [rule_inv, rule_margin], gross_margin_pct=Decimal("10.00"), active_inversion_count=0
        )
    )
    b = consolidate_rule_findings(
        evaluate_judgment_conflicts(
            [rule_margin, rule_inv], gross_margin_pct=Decimal("10.00"), active_inversion_count=0
        )
    )
    assert [(x.status, x.summary) for x in a] == [(x.status, x.summary) for x in b]
    assert a[0].status == "conflict"

    c = consolidate_rule_findings(
        evaluate_judgment_conflicts(
            [rule_inv, rule_margin], gross_margin_pct=None, active_inversion_count=0
        )
    )
    d = consolidate_rule_findings(
        evaluate_judgment_conflicts(
            [rule_margin, rule_inv], gross_margin_pct=None, active_inversion_count=0
        )
    )
    assert [(x.status, x.summary) for x in c] == [(x.status, x.summary) for x in d]
    assert c[0].status == "pending_data"

    # 手工乱序输入同样与顺序无关。
    f_conflict = RuleConflictFinding("R-X", "标题", "conflict", "冲突判据")
    f_pending = RuleConflictFinding("R-X", "标题", "pending_data", "待核判据")
    f_ok = RuleConflictFinding("R-X", "标题", "compliant", "合规判据")
    base = [(x.status, x.summary) for x in consolidate_rule_findings([f_ok, f_conflict, f_pending])]
    for perm in (
        [f_conflict, f_pending, f_ok],
        [f_pending, f_ok, f_conflict],
        [f_ok, f_pending, f_conflict],
    ):
        merged = consolidate_rule_findings(perm)
        assert len(merged) == 1
        assert merged[0].status == "conflict"
        assert [(x.status, x.summary) for x in merged] == base
        assert base[0][0] == "conflict"


def test_k04_full_checkup_evaluates_configured_boss_floors(as_role, seed) -> None:
    """K04：经营全盘体检必须检验已配置的适用经营底线（不再命中 0 条）。"""
    t = seed.tenant_id
    with as_role(t, "boss-1", "boss") as s:
        assert seed_demo_judgment_rules(s, t) == 4

    aod = date(2026, 12, 10)
    with as_role(t, "boss-1", "boss") as s:

        def _fin_item(hyd: HydratedRoleKnowledge) -> AdvisorKnowledgeItem:
            rule_items = [it for it in hyd.items if it.kind == "company_rule"]
            assert rule_items, "全盘体检必须装配公司经营底线规则"
            return next(
                it for it in rule_items if it.source_ref == "judgment_rule:FIN-MARGIN-FLOOR"
            )

        # 冲突加合规：毛利率 10% 触线 + 零倒挂合规 -> 该规则必须标红，不得只显示合规结论。
        hyd = hydrate_advisor_knowledge(
            s,
            tenant_id=t,
            role="boss",
            intent="business_health_diagnosis",
            as_of_date=aod,
            engine_mode="local_deterministic",
            gross_margin_pct=Decimal("10.00"),
            return_rate_pct=Decimal("2.00"),
            active_inversion_count=0,
            active_ar_alert_count=0,
        )
        fin = _fin_item(hyd)
        assert fin.conflict_flag is True
        assert "低于老板设定底线" in fin.summary
        assert hyd.conflict_count >= 1

        # 合规加冲突：毛利达标但出现倒挂 -> 仍必须标红。
        hyd_flip = hydrate_advisor_knowledge(
            s,
            tenant_id=t,
            role="boss",
            intent="business_health_diagnosis",
            as_of_date=aod,
            engine_mode="local_deterministic",
            gross_margin_pct=Decimal("18.00"),
            return_rate_pct=Decimal("2.00"),
            active_inversion_count=2,
            active_ar_alert_count=0,
        )
        fin_flip = _fin_item(hyd_flip)
        assert fin_flip.conflict_flag is True
        assert "价格倒挂预警" in fin_flip.summary

        # 缺毛利实数：待核单列，历史缺陷口径是只剩「符合公司红线」且零冲突。
        hyd_null = hydrate_advisor_knowledge(
            s,
            tenant_id=t,
            role="boss",
            intent="business_health_diagnosis",
            as_of_date=aod,
            engine_mode="local_deterministic",
            gross_margin_pct=None,
            return_rate_pct=Decimal("2.00"),
            active_inversion_count=0,
            active_ar_alert_count=0,
        )
        fin_null = _fin_item(hyd_null)
        assert fin_null.conflict_flag is False
        assert "待核" in fin_null.summary


def _insert_confirmed_fact(
    s: Session,
    tenant_id: str,
    customer_id: int,
    fact_text: str,
    *,
    confirmed_at: str,
    tag_sku: str | None,
    ik: str,
) -> int:
    """按 个人记录 -> 5 秒确认事项 -> 公司档事实 的完整链路写入合成巡店证据。"""
    rec_id = int(
        s.execute(
            text(
                "INSERT INTO kb_personal_records"
                " (tenant_id, owner_user_id, source, content_text, recorded_at,"
                "  speaker_label, consent_status, idempotency_key)"
                " VALUES (:t, 'boss-1', 'wecom_note', :txt, CAST(:cat AS timestamptz),"
                "  '业务主管巡店记录', 'consented', :ik)"
                " RETURNING record_id"
            ),
            {"t": tenant_id, "txt": fact_text, "cat": confirmed_at, "ik": ik},
        ).scalar_one()
    )
    matter_id = int(
        s.execute(
            text(
                "INSERT INTO kb_customer_matters"
                " (tenant_id, customer_id, matter_text, speaker_role, status,"
                "  source_record_id, created_by, created_at, confirmed_at)"
                " VALUES (:t, :cid, :txt, 'ops', 'confirmed', :rid, 'boss-1',"
                "  CAST(:cat AS timestamptz), CAST(:cat AS timestamptz))"
                " RETURNING matter_id"
            ),
            {
                "t": tenant_id,
                "cid": customer_id,
                "txt": fact_text,
                "rid": rec_id,
                "cat": confirmed_at,
            },
        ).scalar_one()
    )
    fact_id = int(
        s.execute(
            text(
                "INSERT INTO kb_company_customer_facts"
                " (tenant_id, customer_id, fact_text, fact_kind, speaker_role,"
                "  source_matter_id, created_by, created_at)"
                " VALUES (:t, :cid, :txt, 'market_feedback', 'ops', :mid, 'boss-1',"
                "  CAST(:cat AS timestamptz))"
                " RETURNING fact_id"
            ),
            {
                "t": tenant_id,
                "cid": customer_id,
                "txt": fact_text,
                "mid": matter_id,
                "cat": confirmed_at,
            },
        ).scalar_one()
    )
    if tag_sku:
        s.execute(
            text(
                "INSERT INTO kb_fact_product_tags (tenant_id, fact_id, canonical_sku)"
                " VALUES (:t, :fid, :sku)"
            ),
            {"t": tenant_id, "fid": fact_id, "sku": tag_sku},
        )
    return fact_id


def _fact_items(
    s: Session,
    tenant_id: str,
    *,
    as_of: date,
    store_id: str | None = None,
    sku_id: str | None = None,
) -> list[AdvisorKnowledgeItem]:
    hyd = hydrate_advisor_knowledge(
        s,
        tenant_id=tenant_id,
        role="boss",
        intent="overview",
        as_of_date=as_of,
        engine_mode="local_deterministic",
        store_id=store_id,
        sku_id=sku_id,
    )
    return [it for it in hyd.items if it.kind == "company_fact"]


def test_k10_facts_scoped_by_store_as_of_and_sku(admin_engine, as_role, seed) -> None:
    """K10：公司判断依据先匹配当前门店与截数日，再按相关 SKU 收窄。"""
    t = seed.tenant_id
    with Session(admin_engine) as s, s.begin():
        cid_east = int(
            s.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, external_code, name, customer_role)"
                    " VALUES (:t, 'C-WO49-E', '城东一店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        cid_south = int(
            s.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, external_code, name, customer_role)"
                    " VALUES (:t, 'C-WO49-S', '城南一店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        _insert_confirmed_fact(
            s,
            t,
            cid_east,
            "8月巡店：冰柜故障，可乐断货一周，已报修。",
            confirmed_at="2026-08-20T10:00:00+08:00",
            tag_sku="SKU-COLA",
            ik="wo49-aug",
        )
        _insert_confirmed_fact(
            s,
            t,
            cid_east,
            "9月巡店：新品乳酸菌到货，陈列已优化。",
            confirmed_at="2026-09-10T10:00:00+08:00",
            tag_sku="SKU-RSX",
            ik="wo49-sep",
        )

    with as_role(t, "boss-1", "boss") as s:
        # 1) 本店无证据 -> 留空，绝不拿城东店记录顶数（历史缺陷是列出城东两店巡店）。
        south = _fact_items(s, t, as_of=date(2026, 9, 30), store_id=str(cid_south))
        assert south == []

        # 2) 8 月截数 -> 只展示当时已确认记录，9 月巡店内容不得出现。
        aug = _fact_items(s, t, as_of=date(2026, 8, 31), store_id=str(cid_east))
        assert len(aug) == 1
        assert "8月巡店" in aug[0].summary
        assert "9月巡店" not in aug[0].summary

        # 3) 截数放宽到 9 月 -> 两条按确认时间倒序。
        both = _fact_items(s, t, as_of=date(2026, 9, 30), store_id=str(cid_east))
        assert len(both) == 2
        assert "9月巡店" in both[0].summary
        assert "8月巡店" in both[1].summary

        # 4) 相关 SKU 收窄：SKU-COLA 命中 8 月条目，其余 SKU 记录剔除。
        cola = _fact_items(s, t, as_of=date(2026, 9, 30), store_id=str(cid_east), sku_id="SKU-COLA")
        assert len(cola) == 1
        assert "8月巡店" in cola[0].summary

        # 5) 解析不到关联门店 -> 不检索任何门店记录（不检索无关的店）。
        assert _fact_items(s, t, as_of=date(2026, 9, 30), store_id="城北九十九店") == []

        # 6) 公司级取证（未传门店）-> 跨店记录须另列适用条件；门店级取证不附带。
        company = _fact_items(s, t, as_of=date(2026, 9, 30))
        assert len(company) == 2
        assert all("适用条件" in it.summary for it in company)
        assert all("适用条件" not in it.summary for it in both)


def test_k10_working_memory_stats_respect_as_of(as_role, seed) -> None:
    """K10：工作记忆统计必须按截数日过滤，不展示截数日之后的记忆。"""
    t = seed.tenant_id
    fingerprint = "a" * 64
    with as_role(t, "boss-1", "boss") as s:
        for pk, cat in (
            ("disp-jul", "2026-07-02T09:00:00+08:00"),
            ("disp-aug", "2026-08-15T09:00:00+08:00"),
            ("disp-oct", "2026-10-15T09:00:00+08:00"),
        ):
            s.execute(
                text(
                    "INSERT INTO ont_concept_params"
                    " (tenant_id, concept_key, param_key, param_value, scope_filter,"
                    "  evidence_ref, confirmed_by, confirmed_at)"
                    " VALUES (:t, 'alert_radar_disposition', :pk, CAST('{}' AS jsonb), 'ACTIVE',"
                    "  'wo49-test', 'boss-1', CAST(:cat AS timestamptz))"
                ),
                {"t": t, "pk": pk, "cat": cat},
            )
        s.execute(
            text(
                "INSERT INTO diag_snapshots"
                " (tenant_id, snapshot_id, skill_id, skill_version, case_id,"
                "  store_canonical_key, observation_date, fault_stage, recommended_action,"
                "  judgment_status, evidence_fingerprint)"
                " VALUES (:t, 'snap-wo49', 'apparent_churn_hidden_blocker', 'v1', 'case-wo49',"
                "  'ck-wo49', '2026-08-01', 'order_drop', '安排回访核实', 'pending_confirm', :fp)"
            ),
            {"t": t, "fp": fingerprint},
        )
        for fid, fdate in (("fb-wo49-aug", "2026-08-05"), ("fb-wo49-oct", "2026-10-05")):
            s.execute(
                text(
                    "INSERT INTO diag_feedbacks"
                    " (tenant_id, feedback_id, snapshot_id, actor_id, actor_role, feedback_date,"
                    "  decision)"
                    " VALUES (:t, :fid, 'snap-wo49', 'boss-1', 'boss',"
                    " CAST(:fd AS date), 'adopted')"
                ),
                {"t": t, "fid": fid, "fd": fdate},
            )

        hyd_cut = hydrate_advisor_knowledge(
            s,
            tenant_id=t,
            role="boss",
            intent="overview",
            as_of_date=date(2026, 9, 30),
            engine_mode="local_deterministic",
        )
        mem_cut = next(it for it in hyd_cut.items if it.kind == "working_memory")
        assert "截至 2026-09-30" in mem_cut.summary
        assert "已有 2 项" in mem_cut.summary
        assert "已沉淀 1 条" in mem_cut.summary

        hyd_full = hydrate_advisor_knowledge(
            s,
            tenant_id=t,
            role="boss",
            intent="overview",
            as_of_date=date(2026, 10, 31),
            engine_mode="local_deterministic",
        )
        mem_full = next(it for it in hyd_full.items if it.kind == "working_memory")
        assert "已有 3 项" in mem_full.summary
        assert "已沉淀 2 条" in mem_full.summary
