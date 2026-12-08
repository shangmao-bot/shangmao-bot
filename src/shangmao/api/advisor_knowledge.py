"""看板参谋的角色本体装配与多源知识水化模块（零模型算账 + FORCE RLS + 岗位隔离）。

在 `build_advisor_draft` 的只读 RLS 事务内运行，将四大知识来源按权威优先级装配为
结构化的 `AdvisorKnowledgeItem` 列表（纯本地确定性，绝不发往外部大模型）：
1. 角色本体契约（`configs_v2/roles/{role}.yaml`）→ 明确立场、权责与红线；
2. 公司价值判断规则库（`kb_company_judgment_rules`）→ 对照本期实数做确定性 Decimal 冲突检核；
3. 经 5 秒确认的公司客户事实（`kb_company_customer_facts`）→ 仅在调用者 RLS 权限内读取；
4. 正向白名单授权行业洞见卡（`configs_v2/insight_cards/*.yaml`）→ 仅作核查思路与反例参考；
5. 角色工作记忆摘要（预警处置静默与诊断三态纠偏计数）→ 体现连续上下文感知。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.cockpit_schemas import AdvisorKnowledgeItem
from shangmao.knowledge.judgment_kb import (
    AUTHORITY_LABELS,
    DOMAIN_LABELS,
    evaluate_judgment_conflicts,
    list_judgment_rules,
)
from shangmao.knowledge.v2_insight_cards import (
    InsightCardLibrary,
    InsightCardValidationError,
    load_insight_card_library,
    merge_insight_card_libraries,
    retrieve_insight_cards,
)
from shangmao.roles.ontology import RoleOntology, get_role_ontology, normalize_role_id

_INTENT_SIGNAL_CODES: dict[str, tuple[str, ...]] = {
    "overview": ("action_loop", "sf_01", "demand_smoothing_and_reorder"),
    "alerts": ("sf_01", "sf_03", "store_churn_diagnostics", "action_loop"),
    "margin_waterfall": ("fee_double_count", "promo_roi", "wave1_finance"),
    "expenses": ("sf_01", "fee_double_count", "promo_roi"),
    "safety_floor": ("sf_01", "sf_03", "safety_floor", "master_dirty"),
    "attribution": ("store_churn_diagnostics", "demand_smoothing_and_reorder", "action_loop"),
    "today_actions": ("action_loop", "sf_01", "store_churn_diagnostics"),
    "top_products_customers": (
        "demand_smoothing_and_reorder",
        "store_churn_diagnostics",
        "action_loop",
    ),
    "inventory_expiry": ("sf_03", "master_dirty", "action_loop"),
    "growth_meta_diagnosis": (
        "store_churn_diagnostics",
        "demand_smoothing_and_reorder",
        "sf_01",
        "action_loop",
    ),
    "weekly": ("demand_smoothing_and_reorder", "action_loop"),
    "fulfillment": ("sf_03", "master_dirty"),
}

_FACT_RELEVANT_INTENTS: frozenset[str] = frozenset(
    {
        "overview",
        "alerts",
        "attribution",
        "top_products_customers",
        "today_actions",
        "growth_meta_diagnosis",
    }
)

_MEMORY_RELEVANT_INTENTS: frozenset[str] = frozenset(
    {
        "overview",
        "alerts",
        "today_actions",
        "growth_meta_diagnosis",
    }
)

_ROLE_LEAK_RE: dict[str, re.Pattern[str]] = {
    "sales": re.compile(
        r"已核毛利|毛利一|毛利二|前台毛利率|进价|成本价|单位成本|账面成本|库存估值"
        r"|在库账面估值|采购金额|价格倒挂|累计亏损|应收欠款|应收余额|费销比|期间总费用|单品费用投产"
    ),
    "ops": re.compile(
        r"已核毛利|毛利一|毛利二|前台毛利率|进价|成本价|单位成本|账面成本|库存估值"
        r"|在库账面估值|采购金额|价格倒挂|累计亏损|应收欠款|应收余额|费销比|期间总费用|单品费用投产"
    ),
    "scm": re.compile(
        r"已核毛利|毛利一|毛利二|前台毛利率|应收欠款|应收余额|费销比|期间总费用|单品费用投产"
    ),
}


@dataclass(frozen=True)
class HydratedRoleKnowledge:
    ontology: RoleOntology
    items: tuple[AdvisorKnowledgeItem, ...]
    conflict_count: int


def _insight_cards_dir() -> Path:
    from shangmao.paths import v2_insight_cards_dir

    return v2_insight_cards_dir()


@lru_cache(maxsize=8)
def _load_bundled_insight_library_cached(
    cards_dir_str: str,
    as_of_iso: str,
) -> InsightCardLibrary | None:
    cards_dir = Path(cards_dir_str)
    if not cards_dir.is_dir():
        return None
    eff_date = date.fromisoformat(as_of_iso)
    libs: list[InsightCardLibrary] = []
    for path in sorted(cards_dir.glob("*.yaml")):
        try:
            libs.append(load_insight_card_library(path, as_of_date=eff_date))
        except InsightCardValidationError:
            continue
    if not libs:
        return None
    if len(libs) == 1:
        return libs[0]
    try:
        return merge_insight_card_libraries(libs, library_name="advisor_bundled_licensed_insights")
    except InsightCardValidationError:
        return libs[0]


def _text_safe_for_role(text_val: str, role_id: str) -> bool:
    pat = _ROLE_LEAK_RE.get(role_id)
    if pat is None or not text_val:
        return True
    return pat.search(text_val) is None


def _query_recent_company_facts(
    session: Session,
    tenant_id: str,
    role_id: str,
    *,
    limit: int = 2,
) -> list[AdvisorKnowledgeItem]:
    rows = session.execute(
        text(
            "SELECT f.fact_id, f.fact_text, f.speaker_role, f.created_at,"
            "       c.name AS customer_name"
            " FROM kb_company_customer_facts f"
            " JOIN std_customers c ON c.customer_id = f.customer_id"
            " WHERE f.tenant_id = :t"
            " ORDER BY f.created_at DESC, f.fact_id DESC"
            " LIMIT :lim"
        ),
        {"t": tenant_id, "lim": limit * 3},
    ).mappings().all()
    items: list[AdvisorKnowledgeItem] = []
    for r in rows:
        cname = str(r["customer_name"] or "客户").strip()
        ftxt = str(r["fact_text"] or "").strip()
        if not ftxt:
            continue
        speaker = str(r["speaker_role"] or "一线反馈").strip()
        summary = f"【{cname}】{ftxt}（来源：{speaker}）"
        if not _text_safe_for_role(summary, role_id):
            continue
        items.append(
            AdvisorKnowledgeItem(
                kind="company_fact",
                title=f"客户现场已核记录 · {cname}",
                summary=summary[:220],
                authority_label="经确认公司档案",
                source_ref=f"kb_fact:{int(r['fact_id'])}",
                conflict_flag=False,
            )
        )
        if len(items) >= limit:
            break
    return items


def _query_working_memory_summary(
    session: Session,
    tenant_id: str,
    role_id: str,
    *,
    as_of_iso: str,
) -> AdvisorKnowledgeItem | None:
    disp_cnt = int(
        session.execute(
            text(
                "SELECT COUNT(*) FROM ont_concept_params"
                " WHERE tenant_id = :t"
                "   AND concept_key = 'alert_radar_disposition'"
                "   AND scope_filter = 'ACTIVE'"
            ),
            {"t": tenant_id},
        ).scalar()
        or 0
    )
    fb_cnt = int(
        session.execute(
            text(
                "SELECT COUNT(*) FROM diag_feedbacks"
                " WHERE tenant_id = :t"
            ),
            {"t": tenant_id},
        ).scalar()
        or 0
    )
    parts: list[str] = []
    if disp_cnt > 0:
        parts.append(f"已有 {disp_cnt} 项历史预警处置/静默记忆生效中")
    if fb_cnt > 0:
        parts.append(f"已沉淀 {fb_cnt} 条一线三态纠偏记录待回测")
    if not parts:
        return None
    summary = "；".join(parts) + f"（截至 {as_of_iso}，不改动底层账本事实）。"
    if not _text_safe_for_role(summary, role_id):
        return None
    return AdvisorKnowledgeItem(
        kind="working_memory",
        title="岗位连续工作记忆",
        summary=summary,
        authority_label="可审计滚动记忆",
        source_ref="memory:dispositions_and_feedbacks",
        conflict_flag=False,
    )


def _query_active_process_exceptions(
    session: Session,
    tenant_id: str,
    role_id: str,
    *,
    as_of_date: date,
    limit: int = 2,
) -> list[AdvisorKnowledgeItem]:
    """Level 2：只读消费老板签认的合法流程特例白名单（严禁向 sales 暴露、严禁反向双写判断库）。"""
    if role_id == "sales":
        return []
    rows = session.execute(
        text(
            "SELECT exception_id, process_code, scope_type, scope_value, reason, review_by_date"
            " FROM ont_process_exceptions"
            " WHERE tenant_id = :t"
            "   AND status = 'active'"
            "   AND valid_from <= :d"
            "   AND review_by_date >= :d"
            " ORDER BY updated_at DESC, exception_id"
            " LIMIT :lim"
        ),
        {"t": tenant_id, "d": as_of_date, "lim": limit * 2},
    ).all()
    items: list[AdvisorKnowledgeItem] = []
    for eid, pcode, stype, sval, reason, rbd in rows:
        title = f"已签认流程特例白名单 · {pcode}"
        summary = (
            f"作用域 {stype}:{sval} 已获老板签认合法豁免（复核期至 {rbd}）"
            + (f"，原因：{reason}" if str(reason or "").strip() else "。")
        )
        if not (_text_safe_for_role(title, role_id) and _text_safe_for_role(summary, role_id)):
            continue
        items.append(
            AdvisorKnowledgeItem(
                kind="process_exception",
                title=title,
                summary=summary[:260],
                authority_label="Level 2 · 合法流程白名单",
                source_ref=f"process_exception:{eid}",
                conflict_flag=False,
            )
        )
        if len(items) >= limit:
            break
    return items


def _query_company_process_baselines(
    session: Session,
    tenant_id: str,
    role_id: str,
    *,
    limit: int = 1,
) -> list[AdvisorKnowledgeItem]:
    """Level 3：只读消费经确认的本公司流程基线（ont_concept_params: process_baseline:*）。"""
    rows = session.execute(
        text(
            "SELECT concept_key, param_key, param_value, scope_filter"
            " FROM ont_concept_params"
            " WHERE tenant_id = :t"
            "   AND concept_key LIKE 'process_baseline:%'"
            " ORDER BY confirmed_at DESC, concept_key, param_key"
            " LIMIT :lim"
        ),
        {"t": tenant_id, "lim": limit * 3},
    ).all()
    items: list[AdvisorKnowledgeItem] = []
    for ckey, pkey, pval, sfilter in rows:
        proc = str(ckey).split("process_baseline:", 1)[1]
        title = f"本公司流程基线 · {proc}"
        summary = f"参数 {pkey}={pval}（作用域 {sfilter}，已由企业实测确认）。"
        if not (_text_safe_for_role(title, role_id) and _text_safe_for_role(summary, role_id)):
            continue
        items.append(
            AdvisorKnowledgeItem(
                kind="process_baseline",
                title=title,
                summary=summary[:240],
                authority_label="Level 3 · 本公司流程基线",
                source_ref=f"ont_concept_params:{ckey}:{pkey}:{sfilter}",
                conflict_flag=False,
            )
        )
        if len(items) >= limit:
            break
    return items


def hydrate_advisor_knowledge(
    session: Session,
    *,
    tenant_id: str,
    role: str,
    intent: str,
    as_of_date: date,
    engine_mode: str,
    gross_margin_pct: Decimal | None = None,
    return_rate_pct: Decimal | None = None,
    active_inversion_count: int | None = None,
    active_ar_alert_count: int | None = None,
    include_industry_framing: bool = False,
) -> HydratedRoleKnowledge:
    """加载角色本体并装配本次回答对应的公司规则、现场事实、行业框架与工作记忆。"""
    role_id = normalize_role_id(role)
    ont = get_role_ontology(role_id)

    if engine_mode == "permission_denied" or intent == "help":
        return HydratedRoleKnowledge(ontology=ont, items=(), conflict_count=0)

    items: list[AdvisorKnowledgeItem] = []
    conflict_count = 0

    # 1) 公司级价值判断知识库 + 确定性 Decimal 冲突检核
    rules = list_judgment_rules(
        session,
        tenant_id,
        role_id,
        domains=ont.judgment_domains,
        intent=intent,
        include_inactive=False,
        as_of_date=as_of_date,
        limit=8,
    )
    findings = evaluate_judgment_conflicts(
        rules,
        gross_margin_pct=gross_margin_pct if role_id in {"boss", "finance"} else None,
        return_rate_pct=return_rate_pct,
        active_inversion_count=active_inversion_count if role_id in {"boss", "finance"} else None,
        active_ar_alert_count=active_ar_alert_count if role_id in {"boss", "finance"} else None,
    )
    findings_by_code = {f.rule_code: f for f in findings}

    # 权威五级消费排序：
    # Level 0 资金安全带 > Level 1 老板签认公司硬规矩 > Level 2 老板签认流程白名单
    # > Level 3 本公司流程基线 > Level 4 授权行业参考框架（只读联合消费，绝不自动双写）
    auth_rank = {
        "safety_floor": 0,
        "company_rule": 1,
        "verified_pattern": 2,
        "industry_framing": 3,
    }
    ordered_rules = sorted(
        rules,
        key=lambda r: (
            auth_rank.get(r.authority_level, 2),
            0
            if (
                r.rule_code in findings_by_code
                and findings_by_code[r.rule_code].status == "conflict"
            )
            else 1,
            0 if intent in r.target_intents else 1,
        ),
    )
    added_rules = 0
    for rule in ordered_rules:
        if added_rules >= 2:
            break
        finding = findings_by_code.get(rule.rule_code)
        is_conflict = finding is not None and finding.status == "conflict"
        if finding is not None:
            summary = f"{finding.summary} 规矩原文：{rule.rule_statement}"
        else:
            summary = rule.rule_statement
        if rule.counter_example:
            summary = f"{summary}（例外：{rule.counter_example}）"
        if not (_text_safe_for_role(rule.title, role_id) and _text_safe_for_role(summary, role_id)):
            continue
        if is_conflict:
            conflict_count += 1
        dom_lbl = DOMAIN_LABELS.get(rule.domain, rule.domain)
        auth_lbl = AUTHORITY_LABELS.get(rule.authority_level, "公司规矩")
        items.append(
            AdvisorKnowledgeItem(
                kind="company_rule",
                title=f"{rule.title}（{dom_lbl}）",
                summary=summary[:300],
                authority_label=f"{auth_lbl} · v{rule.rule_version}",
                source_ref=f"judgment_rule:{rule.rule_code}",
                conflict_flag=is_conflict,
            )
        )
        added_rules += 1

    # 2) Level 2 合法流程白名单（仅管理岗可读，绝不暴露给 sales）与 Level 3 本公司流程基线
    if intent in _FACT_RELEVANT_INTENTS or intent in ("fulfillment", "safety_floor"):
        items.extend(
            _query_active_process_exceptions(
                session, tenant_id, role_id, as_of_date=as_of_date, limit=1
            )
        )
        items.extend(_query_company_process_baselines(session, tenant_id, role_id, limit=1))

    # 3) 经 5 秒确认的公司客户事实（严格 RLS 隔离，永不读个人私库）
    if intent in _FACT_RELEVANT_INTENTS and "company_customer_facts" in ont.memory_sources:
        items.extend(_query_recent_company_facts(session, tenant_id, role_id, limit=2))

    # 4) Level 4 正向白名单授权行业洞见卡（默认不向对话界面暴露，仅在显式内部调用时水化）
    if include_industry_framing:
        lib = _load_bundled_insight_library_cached(
            str(_insight_cards_dir()), as_of_date.isoformat()
        )
        if lib is not None:
            intent_sigs = _INTENT_SIGNAL_CODES.get(intent, ())
            allowed_sigs = [s for s in intent_sigs if s in ont.insight_signal_codes]
            for sig in allowed_sigs:
                bundle = retrieve_insight_cards(
                    lib,
                    signal_code=sig,
                    role=role_id,
                    as_of_date=as_of_date,
                    max_cards=1,
                )
                if bundle.cards:
                    card = bundle.cards[0]
                    ce_txt = (
                        f" 注意反例：{card.counter_examples[0]}" if card.counter_examples else ""
                    )
                    summary = f"{card.framing_hypothesis}{ce_txt}"
                    if _text_safe_for_role(card.title, role_id) and _text_safe_for_role(
                        summary, role_id
                    ):
                        scope_lbl = card.source_scope or "行业授权参考框架（非本公司实绩）"
                        items.append(
                            AdvisorKnowledgeItem(
                                kind="industry_framing",
                                title=card.title,
                                summary=summary[:280],
                                authority_label=scope_lbl[:40],
                                source_ref=f"{card.item_id} ({card.license_ref})",
                                conflict_flag=False,
                            )
                        )
                        break

    # 4) 岗位连续工作记忆摘要
    if intent in _MEMORY_RELEVANT_INTENTS and (
        "alert_dispositions" in ont.memory_sources or "diagnosis_feedbacks" in ont.memory_sources
    ):
        mem_item = _query_working_memory_summary(
            session,
            tenant_id,
            role_id,
            as_of_iso=as_of_date.isoformat(),
        )
        if mem_item is not None:
            items.append(mem_item)

    return HydratedRoleKnowledge(
        ontology=ont,
        items=tuple(items[:6]),
        conflict_count=conflict_count,
    )
