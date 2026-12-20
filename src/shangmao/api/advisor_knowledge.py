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
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.cockpit_schemas import AdvisorKnowledgeItem
from shangmao.auth.viewer import ViewerContext
from shangmao.knowledge.judgment_kb import (
    AUTHORITY_LABELS,
    DOMAIN_LABELS,
    consolidate_rule_findings,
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
from shangmao.roles.ontology import (
    ROLE_FORBIDDEN_TEXT_PATTERNS,
    RoleOntology,
    get_role_ontology,
    normalize_for_forbidden_scan,
    normalize_role_id,
)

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
    authoritative_company_rules: tuple[AdvisorKnowledgeItem, ...] = ()

    @property
    def all_company_rules(self) -> tuple[AdvisorKnowledgeItem, ...]:
        return self.authoritative_company_rules

    @property
    def company_rule_bans(self) -> tuple[AdvisorKnowledgeItem, ...]:
        return self.authoritative_company_rules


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
            libs.append(
                load_insight_card_library(path, as_of_date=eff_date, allow_expired=True)
            )
        except InsightCardValidationError:
            continue
    if not libs:
        return None
    if len(libs) == 1:
        return libs[0]
    try:
        return merge_insight_card_libraries(libs, library_name="advisor_bundled_licensed_insights")
    except InsightCardValidationError:
        return None


def _text_safe_for_role(text_val: str, role_id: str) -> bool:
    if not text_val:
        return True
    normalized = normalize_for_forbidden_scan(text_val)
    pat = _ROLE_LEAK_RE.get(role_id)
    if pat is not None and (pat.search(text_val) is not None or pat.search(normalized) is not None):
        return False
    role_pat = ROLE_FORBIDDEN_TEXT_PATTERNS.get(role_id)
    return not (
        role_pat is not None
        and (role_pat.search(text_val) is not None or role_pat.search(normalized) is not None)
    )


def _resolve_store_customer_id(
    session: Session,
    tenant_id: str,
    store_id: str,
) -> int | None:
    """把调用方传入的门店标识解析为 customer_id；解析不到返回 None。

    接受：customer_id 数字串、canonical_key、门店名或别名（在当前 RLS 权限内精确匹配）。
    解析失败即无关联目标，调用方必须返回空，严禁检索无关门店顶数。
    """
    sid = str(store_id or "").strip()
    if not sid:
        return None
    row = session.execute(
        text(
            "SELECT v.customer_id FROM v_canonical_customers v"
            " WHERE v.tenant_id = :t"
            "   AND (CAST(v.customer_id AS TEXT) = :sid"
            "        OR v.canonical_key = :sid"
            "        OR v.name = :sid"
            "        OR :sid = ANY(v.aliases))"
            " ORDER BY v.customer_id LIMIT 1"
        ),
        {"t": tenant_id, "sid": sid},
    ).first()
    return int(row[0]) if row is not None else None


def _query_recent_company_facts(
    session: Session,
    tenant_id: str,
    role_id: str,
    *,
    as_of_date: date | None = None,
    store_id: str | None = None,
    sku_id: str | None = None,
    limit: int = 2,
) -> list[AdvisorKnowledgeItem]:
    """经 5 秒确认的公司现场事实：先匹配当前门店与截数日，再按相关 SKU 收窄。

    - store_id 传入但解析不到可见门店时直接返回空（无本店证据即留空，绝不跨店顶数）；
    - as_of_date 为历史复盘截数日时，仅采用该日当日及之前已确认的事实；
    - sku_id 命中商品标签的事实保留，无任何商品标签的中性事实保留，其余 SKU 的事实剔除；
    - store_id 未传（公司级取证）时命中跨店记录，须另列适用条件说明。
    """
    has_store_scope = bool(str(store_id or "").strip())
    clauses = ["f.tenant_id = :t"]
    qparams: dict[str, Any] = {"t": tenant_id, "lim": limit * 3}
    if has_store_scope and store_id is not None:
        cid = _resolve_store_customer_id(session, tenant_id, store_id)
        if cid is None:
            return []
        clauses.append("f.customer_id = :cid")
        qparams["cid"] = cid
    if as_of_date is not None:
        clauses.append("(f.created_at AT TIME ZONE 'Asia/Shanghai')::date <= :as_of")
        qparams["as_of"] = as_of_date
    tag_join = ""
    sku = str(sku_id or "").strip()
    if sku:
        tag_join = (
            " LEFT JOIN kb_fact_product_tags ptag"
            " ON ptag.tenant_id = f.tenant_id AND ptag.fact_id = f.fact_id"
        )
        clauses.append("(ptag.canonical_sku = :sku OR ptag.canonical_sku IS NULL)")
        qparams["sku"] = sku
    rows = (
        session.execute(
            text(
                "SELECT DISTINCT f.fact_id, f.fact_text, f.speaker_role, f.created_at,"
                "       c.name AS customer_name"
                " FROM kb_company_customer_facts f"
                " JOIN std_customers c ON c.customer_id = f.customer_id"
                f"{tag_join}"
                f" WHERE {' AND '.join(clauses)}"
                " ORDER BY f.created_at DESC, f.fact_id DESC"
                " LIMIT :lim"
            ),
            qparams,
        )
        .mappings()
        .all()
    )
    # 跨店类比（公司级多门店取证）必须另列适用条件，防止被当成单一门店专属证据
    scope_note = "" if has_store_scope else "（适用条件：公司级多门店取证，非单一门店专属证据）"
    items: list[AdvisorKnowledgeItem] = []
    for r in rows:
        cname = str(r["customer_name"] or "客户").strip()
        ftxt = str(r["fact_text"] or "").strip()
        if not ftxt:
            continue
        speaker = str(r["speaker_role"] or "一线反馈").strip()
        summary = f"【{cname}】{ftxt}（来源：{speaker}）{scope_note}"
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
    as_of_date: date,
    store_id: str | None,
    sku_id: str | None,
) -> AdvisorKnowledgeItem | None:
    params = {"t": tenant_id, "as_of": as_of_date, "store": store_id, "sku": sku_id}
    disp_cnt = 0
    if not store_id and not sku_id:
        disp_cnt = int(
            session.scalar(
                text(
                    "SELECT COUNT(*) FROM ont_concept_params WHERE tenant_id=:t"
                    " AND concept_key='alert_radar_disposition' AND scope_filter='ACTIVE'"
                    " AND (confirmed_at AT TIME ZONE 'Asia/Shanghai')::date <= :as_of"
                ),
                params,
            )
            or 0
        )
    fb_cnt = int(
        session.scalar(
            text(
                "SELECT COUNT(*) FROM diag_feedbacks f JOIN diag_snapshots s"
                " ON s.tenant_id=f.tenant_id AND s.snapshot_id=f.snapshot_id"
                " WHERE f.tenant_id=:t AND f.feedback_date <= :as_of"
                " AND (CAST(:store AS text) IS NULL OR s.store_canonical_key=:store)"
                " AND (CAST(:sku AS text) IS NULL OR s.canonical_sku=:sku)"
            ),
            params,
        )
        or 0
    )
    parts: list[str] = []
    if disp_cnt > 0:
        parts.append(f"已有 {disp_cnt} 项历史预警处置/静默记忆生效中")
    if fb_cnt > 0:
        parts.append(f"已沉淀 {fb_cnt} 条一线三态纠偏记录待回测")
    if not parts:
        return None
    tail = f"（截至 {as_of_date.isoformat()}，不改动底层账本事实）。"
    summary = "；".join(parts) + tail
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
        summary = f"作用域 {stype}:{sval} 已获老板签认合法豁免（复核期至 {rbd}）" + (
            f"，原因：{reason}" if str(reason or "").strip() else "。"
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
    as_of_date: date,
    limit: int = 1,
) -> list[AdvisorKnowledgeItem]:
    """Level 3：只读消费经确认的本公司流程基线（ont_concept_params: process_baseline:*）。"""
    rows = session.execute(
        text(
            "SELECT concept_key, param_key, param_value, scope_filter"
            " FROM ont_concept_params"
            " WHERE tenant_id = :t"
            "   AND concept_key LIKE 'process_baseline:%'"
            "   AND (confirmed_at AT TIME ZONE 'Asia/Shanghai')::date <= :as_of"
            " ORDER BY confirmed_at DESC, concept_key, param_key"
            " LIMIT :lim"
        ),
        {"t": tenant_id, "as_of": as_of_date, "lim": limit * 3},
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


def _query_scoped_verifiable_exceptions(
    session: Session,
    tenant_id: str,
    role_id: str,
    *,
    as_of_date: date,
    store_id: str | None = None,
    category: str | None = None,
    sku_id: str | None = None,
    scope_type: str | None = None,
    scope_value: str | None = None,
) -> list[AdvisorKnowledgeItem]:
    """查询严格匹配当前主体范围与有效期的已签认流程特例（仅作为可复验授权依据）。"""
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
            " LIMIT 50"
        ),
        {"t": tenant_id, "d": as_of_date},
    ).all()
    if not rows:
        return []

    store_tokens: set[str] = set()
    if store_id and str(store_id).strip():
        sid = str(store_id).strip()
        store_tokens.add(sid.casefold())
        vrow = (
            session.execute(
                text(
                    "SELECT v.customer_id, v.canonical_key, v.name, v.aliases"
                    " FROM v_canonical_customers v"
                    " WHERE v.tenant_id = :t"
                    "   AND (CAST(v.customer_id AS TEXT) = :sid"
                    "        OR v.canonical_key = :sid"
                    "        OR v.name = :sid"
                    "        OR :sid = ANY(v.aliases))"
                    " ORDER BY v.customer_id LIMIT 1"
                ),
                {"t": tenant_id, "sid": sid},
            )
            .mappings()
            .first()
        )
        if vrow is not None:
            for val in (vrow["customer_id"], vrow["canonical_key"], vrow["name"]):
                if val is not None and str(val).strip():
                    store_tokens.add(str(val).strip().casefold())
            for al in vrow["aliases"] or ():
                if al and str(al).strip():
                    store_tokens.add(str(al).strip().casefold())

    cat_tok = str(category or "").strip().casefold()
    sku_tok = str(sku_id or "").strip().casefold()
    explicit_st = str(scope_type or "").strip().lower()
    explicit_sv = str(scope_value or "").strip().casefold()

    from shangmao.ontology.action_registry import ALLOWED_PROCESS_CODES

    out: list[AdvisorKnowledgeItem] = []
    for eid, pcode, stype, sval, reason, rbd in rows:
        pcode_str = str(pcode or "").strip()
        if pcode_str not in ALLOWED_PROCESS_CODES:
            continue
        st = str(stype or "").strip().lower()
        sv = str(sval or "").strip().casefold()
        matched = bool(
            (st == "company" and sv in {"*", "company", "all", ""})
            or (st == "customer" and store_tokens and sv in store_tokens)
            or (st == "category" and cat_tok and sv == cat_tok)
            or (st == "sku" and sku_tok and sv == sku_tok)
            or (explicit_st and st == explicit_st and (explicit_sv == sv or sv == "*"))
        )
        if not matched:
            continue
        title = f"已签认流程特例白名单 · {pcode_str}"
        summary = f"作用域 {stype}:{sval} 已获老板签认合法豁免（复核期至 {rbd}）" + (
            f"，原因：{reason}" if str(reason or "").strip() else "。"
        )
        item_obj = AdvisorKnowledgeItem(
            kind="process_exception",
            title=title,
            summary=summary,
            authority_label="Level 2 · 合法流程白名单",
            source_ref=f"process_exception:{eid}",
            conflict_flag=False,
        )
        object.__setattr__(item_obj, "_process_code", pcode_str)
        object.__setattr__(item_obj, "_scoped_as_of_date", as_of_date)
        out.append(item_obj)
    return out


KNOWLEDGE_TOPICS: frozenset[str] = frozenset(
    {
        "general",
        "credit_and_receivables",
        "inventory_and_expiry",
        "rebate_and_fees",
        "promotion_and_pricing",
        "store_churn",
        "demand_and_reorder",
        "assortment",
    }
)
KNOWLEDGE_INDUSTRIES: frozenset[str] = frozenset(
    {
        "fmcg",
        "beverage",
        "personal_care",
        "snacks",
        "grain_oil",
        "dairy",
        "alcohol",
        "mixed_fmcg",
    }
)
KNOWLEDGE_SCOPES: frozenset[str] = frozenset(
    {"company", "store", "sku", "category", "brand", "channel", "warehouse"}
)
KNOWLEDGE_SIGNAL_CODES: frozenset[str] = frozenset(
    {
        "sf_01",
        "sf_03",
        "sf_05",
        "sf_06",
        "safety_floor",
        "fee_double_count",
        "promo_roi",
        "wave1_finance",
        "waterfall_mix",
        "gross_margin_waterfall",
        "action_loop",
        "master_dirty",
        "demand_smoothing_and_reorder",
        "store_churn_diagnostics",
        "sellable_not_sold_whitespace",
        "apparent_churn_hidden_blocker",
    }
)
_TOPIC_SIGNAL_CODES: dict[str, tuple[str, ...]] = {
    "general": (
        "action_loop",
        "sf_01",
        "sf_03",
        "wave1_finance",
        "demand_smoothing_and_reorder",
        "store_churn_diagnostics",
    ),
    "credit_and_receivables": ("sf_01", "safety_floor"),
    "inventory_and_expiry": ("sf_03", "master_dirty"),
    "rebate_and_fees": ("fee_double_count", "wave1_finance"),
    "promotion_and_pricing": ("promo_roi", "wave1_finance"),
    "store_churn": ("store_churn_diagnostics", "action_loop", "sf_06"),
    "demand_and_reorder": ("demand_smoothing_and_reorder", "action_loop"),
    "assortment": ("demand_smoothing_and_reorder", "action_loop"),
}


def _no_applicable_knowledge(reason: str, as_of_date: date) -> dict[str, Any]:
    return {
        "tool": "query_advisor_knowledge",
        "status": "no_applicable_knowledge",
        "reason": reason,
        "evidence_domain": "knowledge_reference",
        "as_of_date": as_of_date.isoformat(),
        "cards": [],
        "evidence_refs": [],
    }


def query_advisor_knowledge(
    *,
    viewer: ViewerContext,
    topic: str = "general",
    industry: str = "fmcg",
    signal_codes: Sequence[str] = (),
    scope: str = "company",
    as_of_date: date | None = None,
    library: InsightCardLibrary | None = None,
) -> dict[str, Any]:
    """按受控分类检索授权框架；身份只取服务端 viewer，失败不补通用内容。"""
    effective_date = as_of_date or date.today()
    role_id = normalize_role_id(viewer.role)
    clean_topic = str(topic or "general").strip()
    clean_industry = str(industry or "fmcg").strip()
    clean_scope = str(scope or "company").strip()
    if (
        clean_topic not in KNOWLEDGE_TOPICS
        or clean_industry not in KNOWLEDGE_INDUSTRIES
        or clean_scope not in KNOWLEDGE_SCOPES
    ):
        return _no_applicable_knowledge("invalid_controlled_query", effective_date)
    requested_signals = tuple(dict.fromkeys(str(code).strip() for code in signal_codes if code))
    if any(code not in KNOWLEDGE_SIGNAL_CODES for code in requested_signals):
        return _no_applicable_knowledge("invalid_signal_code", effective_date)
    ontology = get_role_ontology(role_id)
    role_signals = frozenset(ontology.insight_signal_codes)
    if any(code not in role_signals for code in requested_signals):
        return _no_applicable_knowledge("unauthorized_signal", effective_date)
    signals = requested_signals or tuple(
        code for code in _TOPIC_SIGNAL_CODES.get(clean_topic, ()) if code in role_signals
    )
    if not signals:
        return _no_applicable_knowledge("no_authorized_signal", effective_date)
    card_library = library or _load_bundled_insight_library_cached(
        str(_insight_cards_dir()), effective_date.isoformat()
    )
    if card_library is None:
        return _no_applicable_knowledge("library_unavailable", effective_date)

    eligible = tuple(
        card
        for card in card_library.cards
        if card.version
        and card.updated_at is not None
        and clean_industry in card.industries
        and clean_scope in card.scopes
        and (clean_topic == "general" or clean_topic in card.topics)
    )
    if not eligible:
        return _no_applicable_knowledge("out_of_scope", effective_date)
    filtered_library = InsightCardLibrary(
        schema_version=card_library.schema_version,
        library_name=card_library.library_name,
        cards=eligible,
        library_sha256=card_library.library_sha256,
    )
    selected: list[Any] = []
    seen_ids: set[str] = set()
    for signal in signals:
        bundle = retrieve_insight_cards(
            filtered_library,
            signal_code=signal,
            role=role_id,
            as_of_date=effective_date,
            max_cards=2,
        )
        for card in bundle.cards:
            if card.item_id in seen_ids:
                continue
            safe_text = " ".join(
                [
                    card.title,
                    card.framing_hypothesis,
                    *card.applicable_conditions,
                    *card.verifiable_metric_signals,
                    *card.counter_examples,
                    card.source_scope or "",
                ]
            )
            if not _text_safe_for_role(safe_text, role_id):
                continue
            seen_ids.add(card.item_id)
            selected.append(card)
            if len(selected) >= 2:
                break
        if len(selected) >= 2:
            break
    if not selected:
        return _no_applicable_knowledge("no_applicable_knowledge", effective_date)

    cards: list[dict[str, Any]] = []
    evidence_refs: list[dict[str, str]] = []
    for index, card in enumerate(selected):
        cards.append(
            {
                "card_id": card.item_id,
                "title": card.title,
                "analysis_framework": {
                    "hypothesis": card.framing_hypothesis,
                    "applicable_conditions": list(card.applicable_conditions),
                    "verifiable_metric_signals": list(card.verifiable_metric_signals),
                },
                "counter_examples": list(card.counter_examples),
                "source": {
                    "source_kind": card.source_kind,
                    "source_ref": card.source_ref,
                    "source_scope": card.source_scope or "授权行业参考框架，非本公司实绩",
                },
                "license": {
                    "license_ref": card.license_ref,
                    "licensor": card.license_entry.licensor,
                },
                "version": card.version,
                "updated_at": card.updated_at.isoformat(),
                "valid_until": min(
                    card.review_by_date, card.license_entry.valid_until
                ).isoformat(),
            }
        )
        evidence_refs.append(
            {
                "tool": "query_advisor_knowledge",
                "json_path": f"$.cards[{index}].source.source_ref",
                "card_id": card.item_id,
                "source_ref": card.source_ref,
                "license_ref": card.license_ref,
                "evidence_domain": "knowledge_reference",
            }
        )
    return {
        "tool": "query_advisor_knowledge",
        "status": "ok",
        "evidence_domain": "knowledge_reference",
        "as_of_date": effective_date.isoformat(),
        "cards": cards,
        "evidence_refs": evidence_refs,
    }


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
    distribution_pct: Decimal | None = None,
    observed_ar_days: int | Decimal | None = None,
    store_id: str | None = None,
    sku_id: str | None = None,
    category: str | None = None,
    brand: str | None = None,
    warehouse: str | None = None,
    dim_key: str | None = None,
    dim_node: str | None = None,
    scope_type: str | None = None,
    scope_value: str | None = None,
    restricted_scope: bool = False,
    include_industry_framing: bool = False,
) -> HydratedRoleKnowledge:
    """加载角色本体并装配本次回答对应的公司规则、现场事实、行业框架与工作记忆。

    可选取证范围参数（不传时保持既有公司级口径）：
    - store_id：当前门店标识（customer_id 数字串 / canonical_key / 门店名或别名）；
      传入但解析不到可见门店时，公司现场事实直接留空，绝不检索无关门店；
    - sku_id：相关 SKU（canonical_sku），用于收窄现场事实；
    - as_of_date 为必传截数日：历史复盘时仅采用当日已确认事实与已生效记忆。
    """
    role_id = normalize_role_id(role)
    ont = get_role_ontology(role_id)

    if engine_mode == "permission_denied" or intent == "help":
        return HydratedRoleKnowledge(ontology=ont, items=(), conflict_count=0)

    def _load_company_redlines(seen_refs: set[str]) -> list[AdvisorKnowledgeItem]:
        out_red: list[AdvisorKnowledgeItem] = []
        company_redlines = list_judgment_rules(
            session,
            tenant_id,
            role_id,
            domains=ont.judgment_domains,
            intent=intent,
            include_inactive=False,
            as_of_date=as_of_date,
            limit=100,
            scope_type="company",
            scope_value="*",
        )
        for comp_rule in company_redlines:
            if comp_rule.authority_level not in {"safety_floor", "company_rule"}:
                continue
            ref = f"judgment_rule:{comp_rule.rule_code}"
            if ref in seen_refs:
                continue
            comp_summary = comp_rule.rule_statement
            if not (
                _text_safe_for_role(comp_rule.title, role_id)
                and _text_safe_for_role(comp_summary, role_id)
            ):
                continue
            dom_lbl = DOMAIN_LABELS.get(comp_rule.domain, comp_rule.domain)
            auth_lbl = AUTHORITY_LABELS.get(comp_rule.authority_level, "公司规矩")
            out_red.append(
                AdvisorKnowledgeItem(
                    kind="company_rule",
                    title=f"{comp_rule.title}（{dom_lbl}）",
                    summary=comp_summary,
                    authority_label=f"{auth_lbl} · v{comp_rule.rule_version}",
                    source_ref=ref,
                    conflict_flag=False,
                )
            )
            seen_refs.add(ref)
        return out_red

    eff_brand = str(brand or "").strip() or None
    if eff_brand is None and str(sku_id or "").strip():
        sku_clean = str(sku_id).strip()
        br_row = session.execute(
            text(
                "SELECT value_text FROM ont_entity_attributes"
                " WHERE tenant_id = :t AND entity_type = 'product'"
                "   AND attr_key = 'brand' AND entity_key = :sk"
                "   AND valid_from <= :as_of"
                "   AND (valid_to IS NULL OR valid_to >= :as_of)"
                " LIMIT 1"
            ),
            {"t": tenant_id, "sk": sku_clean, "as_of": as_of_date},
        ).scalar()
        if br_row and str(br_row).strip():
            eff_brand = str(br_row).strip()
        else:
            tag_row = session.execute(
                text(
                    "SELECT attr_tags FROM std_products"
                    " WHERE tenant_id = :t AND sku = :sk LIMIT 1"
                ),
                {"t": tenant_id, "sk": sku_clean},
            ).scalar()
            for tg in tag_row or ():
                m_br = re.match(r"^(?:brand|品牌)[:=](.+)$", str(tg).strip(), re.IGNORECASE)
                if m_br and m_br.group(1).strip():
                    eff_brand = m_br.group(1).strip()
                    break

    eff_scope_type = scope_type
    eff_scope_value = scope_value
    if (
        not eff_scope_type
        and str(dim_key or "").strip().lower() in {"channel", "route"}
        and str(dim_node or "").strip()
    ):
        eff_scope_type = str(dim_key).strip().lower()
        eff_scope_value = str(dim_node).strip()

    has_rule_matchable_scope = bool(
        str(category or "").strip()
        or str(eff_brand or "").strip()
        or str(store_id or "").strip()
        or str(sku_id or "").strip()
        or eff_scope_type
        or eff_scope_value
    )
    has_query_scope = bool(
        has_rule_matchable_scope
        or str(warehouse or "").strip()
        or str(dim_node or "").strip()
    )
    # Z-P1-06：即便受限或无销售/仅仓库切片不展示公司阈值卡片，也严禁清空公司级权威红线禁令集
    if (restricted_scope and not has_rule_matchable_scope) or (
        has_query_scope and not has_rule_matchable_scope
    ):
        auth_only = _load_company_redlines(set())
        return HydratedRoleKnowledge(
            ontology=ont,
            items=(),
            conflict_count=0,
            authoritative_company_rules=tuple(auth_only),
        )

    items: list[AdvisorKnowledgeItem] = []
    authoritative_items: list[AdvisorKnowledgeItem] = []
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
        limit=100,
        scope_type=eff_scope_type,
        scope_value=eff_scope_value,
        category=category,
        brand=eff_brand,
        store_id=store_id,
        sku_id=sku_id,
    )
    checks = (
        rules
        if role_id in {"boss", "finance"}
        else [
            rule
            for rule in rules
            if not (
                {
                    "floor_margin_pct",
                    "zero_inversion_redline",
                    "block_overdue_credit",
                    "max_ar_days",
                }
                & rule.params.keys()
            )
        ]
    )
    findings = evaluate_judgment_conflicts(
        checks,
        gross_margin_pct=gross_margin_pct if role_id in {"boss", "finance"} else None,
        return_rate_pct=return_rate_pct,
        active_inversion_count=active_inversion_count if role_id in {"boss", "finance"} else None,
        active_ar_alert_count=active_ar_alert_count if role_id in {"boss", "finance"} else None,
        distribution_pct=distribution_pct,
        observed_ar_days=observed_ar_days if role_id in {"boss", "finance"} else None,
    )
    # 同一条规则的多项判据（如毛利底线 + 零倒挂）合并为一条：任一冲突优先，缺数单列，
    # 严禁「前半项冲突被后半项合规覆盖」（WO-49 K04）
    findings_by_code = {f.rule_code: f for f in consolidate_rule_findings(findings)}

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
        finding = findings_by_code.get(rule.rule_code)
        is_conflict = finding is not None and finding.status == "conflict"
        if finding is not None:
            auth_summary = f"{finding.summary} 规矩原文：{rule.rule_statement}"
        else:
            auth_summary = rule.rule_statement
        summary = (
            f"{auth_summary}（例外：{rule.counter_example}）"
            if rule.counter_example
            else auth_summary
        )
        if not (_text_safe_for_role(rule.title, role_id) and _text_safe_for_role(summary, role_id)):
            continue
        dom_lbl = DOMAIN_LABELS.get(rule.domain, rule.domain)
        auth_lbl = AUTHORITY_LABELS.get(rule.authority_level, "公司规矩")
        rule_item = AdvisorKnowledgeItem(
            kind="company_rule",
            title=f"{rule.title}（{dom_lbl}）",
            summary=summary[:300],
            authority_label=f"{auth_lbl} · v{rule.rule_version}",
            source_ref=f"judgment_rule:{rule.rule_code}",
            conflict_flag=is_conflict,
        )
        # 完整未截断权威禁令集：保留全文（不拼 counter_example 反例文字，避免反例顶替审批）
        authoritative_items.append(rule_item.model_copy(update={"summary": auth_summary}))
        if is_conflict:
            conflict_count += 1
        if added_rules >= 2 and not is_conflict:
            continue
        items.append(rule_item)
        added_rules += 1

    # 局部范围查询（按品类/门店/SKU 切片）时：
    # - 数值阈值冲突检核与展示 items 仍严格只用本范围规则，绝不将公司整体数值阈值误套单店/单品；
    # - 但公司级权威红线禁令（safety_floor / company_rule）仍须并入 authoritative_company_rules，
    #   防止云端/BYOK 在门店/品类局部问句下给出违反全公司红线（如禁止延长赊销账期）的建议。
    if has_query_scope:
        seen_auth_refs = {it.source_ref for it in authoritative_items}
        authoritative_items.extend(_load_company_redlines(seen_auth_refs))

    # 将严格匹配当前查询范围与有效期的已签认流程特例（ont_process_exceptions）并入权威判定集
    authoritative_items.extend(
        _query_scoped_verifiable_exceptions(
            session,
            tenant_id,
            role_id,
            as_of_date=as_of_date,
            store_id=store_id,
            category=category,
            sku_id=sku_id,
            scope_type=eff_scope_type,
            scope_value=eff_scope_value,
        )
    )

    # 2) Level 2 合法流程白名单（仅管理岗可读，绝不暴露给 sales）与 Level 3 本公司流程基线
    if not restricted_scope and (
        intent in _FACT_RELEVANT_INTENTS or intent in ("fulfillment", "safety_floor")
    ):
        items.extend(
            _query_active_process_exceptions(
                session, tenant_id, role_id, as_of_date=as_of_date, limit=1
            )
        )
        items.extend(
            _query_company_process_baselines(
                session, tenant_id, role_id, as_of_date=as_of_date, limit=1
            )
        )

    cross_store_unsafe = (
        bool(str(category or "").strip() or str(sku_id or "").strip())
        and not str(store_id or "").strip()
    )

    # 3) 经 5 秒确认的公司客户事实（严格 RLS 隔离，永不读个人私库；按门店/截数日/SKU 过滤）
    if (
        not restricted_scope
        and not cross_store_unsafe
        and intent in _FACT_RELEVANT_INTENTS
        and "company_customer_facts" in ont.memory_sources
        and (intent != "growth_meta_diagnosis" or store_id)
    ):
        items.extend(
            _query_recent_company_facts(
                session,
                tenant_id,
                role_id,
                as_of_date=as_of_date,
                store_id=store_id,
                sku_id=sku_id,
                limit=2,
            )
        )

    # 4) Level 4 正向白名单授权行业洞见卡（默认不向对话界面暴露，仅在显式内部调用时水化）
    if not restricted_scope and include_industry_framing:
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
    if (
        not restricted_scope
        and not cross_store_unsafe
        and intent in _MEMORY_RELEVANT_INTENTS
        and (
            "alert_dispositions" in ont.memory_sources
            or "diagnosis_feedbacks" in ont.memory_sources
        )
    ):
        mem_item = _query_working_memory_summary(
            session,
            tenant_id,
            role_id,
            as_of_date=as_of_date,
            store_id=store_id,
            sku_id=sku_id,
        )
        if mem_item is not None:
            items.append(mem_item)

    return HydratedRoleKnowledge(
        ontology=ont,
        items=tuple(items[:6]),
        conflict_count=conflict_count,
        authoritative_company_rules=tuple(authoritative_items),
    )
