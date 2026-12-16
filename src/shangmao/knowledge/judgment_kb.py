"""公司级价值判断知识库（《这家公司的生意逻辑》结构化存储、冲突检核与外部规律卡接入缝）。

核心铁律：
1. 支撑角色本体做价值判断的是「结构化、带有效期、带权威优先级、可审计回滚」的判断契约，
   而非无边界自由向量文本；
2. 权威优先级硬排序：资金安全带(0) > 老板签认公司规矩(1) > 回测验真规律(2) > 行业参考框架(3)；
3. 写入与读取双重敏感词防线：visibility_tier='public' 或包含 sales 的规则严禁出现进价/毛利/
   成本/倒挂/应收/费销比等财务机密词；
4. 所有数值比对均采用 Decimal 确定性核算并严格遵守 NULL != 0（缺数据返回 pending_data）；
5. 预留 `adapt_external_law_card_payload` 接入缝，对接未来经正向白名单投影导出的外部快消行业
   规律母卡，强制经由 `v2_insight_cards` 防伪与权限门禁，绝不覆盖本公司账本实绩。
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.knowledge.v2_insight_cards import (
    InsightCardLibrary,
    build_insight_card_library,
)

JudgmentDomain = Literal[
    "strategic_posture",
    "product_role",
    "customer_tier_credit",
    "boss_redline",
    "seasonal_rhythm",
]
AuthorityLevel = Literal[
    "safety_floor",
    "company_rule",
    "verified_pattern",
    "industry_framing",
]
VisibilityTier = Literal["public", "staff", "scm_cost", "fin_cost"]
ScopeType = Literal["company", "category", "brand", "sku", "customer", "channel", "route"]
SourceOrigin = Literal[
    "boss_manual",
    "onboarding_interview",
    "flywheel_promoted",
    "meeting_decision",
    "licensed_industry_law",
]

DOMAIN_LABELS: dict[str, str] = {
    "strategic_posture": "经营重心与取舍",
    "product_role": "商品定位与组合",
    "customer_tier_credit": "客户分级与账期",
    "boss_redline": "老板硬红线与禁忌",
    "seasonal_rhythm": "区域与季节节奏",
}

AUTHORITY_LABELS: dict[str, str] = {
    "safety_floor": "资金安全带",
    "company_rule": "老板签认规矩",
    "verified_pattern": "回测验真规律",
    "industry_framing": "行业参考框架",
}

AUTHORITY_RANK: dict[str, int] = {
    "safety_floor": 0,
    "company_rule": 1,
    "verified_pattern": 2,
    "industry_framing": 3,
}

VISIBILITY_LABELS: dict[str, str] = {
    "public": "全岗位可见（不含财务与进价）",
    "staff": "管理与运营可见（不含成本与毛利）",
    "scm_cost": "供应链与管理可见（含采购库存口径）",
    "fin_cost": "仅老板与财务可见（含毛利与账期）",
}

TIER_ALLOWED_ROLES: dict[str, frozenset[str]] = {
    "public": frozenset({"boss", "finance", "ops", "scm", "sales", "admin"}),
    "staff": frozenset({"boss", "finance", "ops", "scm", "admin"}),
    "scm_cost": frozenset({"boss", "finance", "scm", "admin"}),
    "fin_cost": frozenset({"boss", "finance", "admin"}),
}

VALID_DOMAINS: frozenset[str] = frozenset(DOMAIN_LABELS.keys())
VALID_AUTHORITY_LEVELS: frozenset[str] = frozenset(AUTHORITY_LABELS.keys())
VALID_VISIBILITY_TIERS: frozenset[str] = frozenset(TIER_ALLOWED_ROLES.keys())
VALID_SCOPE_TYPES: frozenset[str] = frozenset(
    {"company", "category", "brand", "sku", "customer", "channel", "route"}
)
VALID_SOURCE_ORIGINS: frozenset[str] = frozenset(
    {
        "boss_manual",
        "onboarding_interview",
        "flywheel_promoted",
        "meeting_decision",
        "licensed_industry_law",
    }
)
BOSS_WRITE_ROLES: frozenset[str] = frozenset({"boss", "admin"})
REVISION_READ_ROLES: frozenset[str] = frozenset({"boss", "finance", "admin"})

_RULE_CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{1,63}$")
_CTRL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_PII_RE = re.compile(
    r"(?<!\d)1[3-9]\d{9}(?!\d)|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
    r"|(?<!\d)\d{17}[\dXx](?!\d)"
)

_SALES_FORBIDDEN_RE = re.compile(
    r"已核毛利|毛利一|毛利二|前台毛利率|毛利率|毛利|进价|成本价|单位成本|账面成本|库存估值"
    r"|在库账面估值|采购金额|价格倒挂|倒挂|累计亏损|应收欠款|应收余额|费销比|期间总费用"
    r"|单品费用投产|底价|返利"
)
_OPS_FORBIDDEN_RE = re.compile(
    r"已核毛利|毛利一|毛利二|前台毛利率|进价|成本价|单位成本|账面成本|库存估值"
    r"|在库账面估值|采购金额|价格倒挂|累计亏损|应收欠款|应收余额|费销比|期间总费用|单品费用投产"
)
_SCM_FORBIDDEN_RE = re.compile(
    r"已核毛利|毛利一|毛利二|前台毛利率|应收欠款|应收余额|费销比|期间总费用|单品费用投产"
)

_ALLOWED_PARAM_KEYS: frozenset[str] = frozenset(
    {
        "posture",
        "floor_margin_pct",
        "max_return_rate_pct",
        "zero_inversion_redline",
        "block_overdue_credit",
        "min_distribution_pct",
        "max_ar_days",
        "target_category",
    }
)


class JudgmentValidationError(ValueError):
    """价值判断规则字段、敏感度或参数不合法。"""


@dataclass(frozen=True)
class JudgmentRule:
    rule_id: int
    tenant_id: str
    rule_code: str
    domain: str
    authority_level: str
    title: str
    rule_statement: str
    scope_type: str
    scope_value: str
    visibility_tier: str
    allowed_roles: tuple[str, ...]
    target_intents: tuple[str, ...]
    params: dict[str, Any]
    counter_example: str
    source_origin: str
    source_ref: str
    status: str
    valid_from: str
    valid_to: str | None
    review_by_date: str | None
    signed_off_by: str
    signed_off_role: str
    rule_version: int
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "tenant_id": self.tenant_id,
            "rule_code": self.rule_code,
            "domain": self.domain,
            "domain_label": DOMAIN_LABELS.get(self.domain, self.domain),
            "authority_level": self.authority_level,
            "authority_label": AUTHORITY_LABELS.get(self.authority_level, self.authority_level),
            "title": self.title,
            "rule_statement": self.rule_statement,
            "scope_type": self.scope_type,
            "scope_value": self.scope_value,
            "visibility_tier": self.visibility_tier,
            "visibility_label": VISIBILITY_LABELS.get(self.visibility_tier, self.visibility_tier),
            "allowed_roles": list(self.allowed_roles),
            "target_intents": list(self.target_intents),
            "params": dict(self.params),
            "counter_example": self.counter_example,
            "source_origin": self.source_origin,
            "source_ref": self.source_ref,
            "status": self.status,
            "valid_from": self.valid_from,
            "valid_to": self.valid_to,
            "review_by_date": self.review_by_date,
            "signed_off_by": self.signed_off_by,
            "signed_off_role": self.signed_off_role,
            "rule_version": self.rule_version,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class JudgmentRevision:
    revision_id: int
    rule_code: str
    rule_version: int
    action: str
    actor_user_id: str
    actor_role: str
    reason: str
    snapshot: dict[str, Any]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "revision_id": self.revision_id,
            "rule_code": self.rule_code,
            "rule_version": self.rule_version,
            "action": self.action,
            "actor_user_id": self.actor_user_id,
            "actor_role": self.actor_role,
            "reason": self.reason,
            "snapshot": dict(self.snapshot),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class RuleConflictFinding:
    rule_code: str
    rule_title: str
    status: Literal["compliant", "conflict", "pending_data"]
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_code": self.rule_code,
            "rule_title": self.rule_title,
            "status": self.status,
            "summary": self.summary,
        }


def _clean_text(val: str, name: str, *, min_len: int, max_len: int) -> str:
    txt = str(val or "").strip()
    if _CTRL_CHAR_RE.search(txt):
        raise JudgmentValidationError(f"{name} 包含非法控制字符")
    if len(txt) < min_len or len(txt) > max_len:
        raise JudgmentValidationError(f"{name} 长度必须在 {min_len}～{max_len} 字之间")
    if _PII_RE.search(txt):
        raise JudgmentValidationError(f"{name} 禁止包含手机号、身份证号或个人邮箱")
    return txt


def _to_iso_date(val: date | str | None, name: str) -> str | None:
    if val is None or val == "":
        return None
    if isinstance(val, date):
        return val.isoformat()
    try:
        return date.fromisoformat(str(val).strip()).isoformat()
    except ValueError as exc:
        raise JudgmentValidationError(f"{name} 必须为 YYYY-MM-DD 格式日期") from exc


def _validate_params(params: Mapping[str, Any] | None) -> dict[str, Any]:
    if not params:
        return {}
    out: dict[str, Any] = {}
    for k, v in params.items():
        ks = str(k).strip()
        if ks not in _ALLOWED_PARAM_KEYS:
            raise JudgmentValidationError(f"params 包含未登记判据参数: {ks!r}")
        if ks in {"floor_margin_pct", "max_return_rate_pct", "min_distribution_pct"}:
            if isinstance(v, bool):
                raise JudgmentValidationError(f"{ks} 必须为数值")
            try:
                dec = Decimal(str(v))
            except InvalidOperation as exc:
                raise JudgmentValidationError(f"{ks} 必须为有效数值") from exc
            if dec < Decimal("0") or dec > Decimal("100"):
                raise JudgmentValidationError(f"{ks} 必须在 0～100 之间")
            out[ks] = float(dec)
        elif ks in {"zero_inversion_redline", "block_overdue_credit"}:
            if not isinstance(v, bool):
                raise JudgmentValidationError(f"{ks} 必须为布尔值")
            out[ks] = v
        elif ks == "max_ar_days":
            if isinstance(v, bool) or not isinstance(v, int) or v < 0 or v > 365:
                raise JudgmentValidationError("max_ar_days 必须为 0～365 的整数")
            out[ks] = v
        elif ks in {"posture", "target_category"}:
            out[ks] = _clean_text(str(v), ks, min_len=1, max_len=40)
    return out


def _screen_rule_sensitivity(
    *,
    visibility_tier: str,
    allowed_roles: Sequence[str],
    texts: Sequence[str],
    params: Mapping[str, Any],
) -> None:
    role_set = set(allowed_roles)
    if visibility_tier == "public" or "sales" in role_set:
        fin_param_keys = (
            "floor_margin_pct",
            "zero_inversion_redline",
            "block_overdue_credit",
            "max_ar_days",
        )
        if any(k in params for k in fin_param_keys):
            raise JudgmentValidationError(
                "public 级别或对业务员开放的规则禁止携带毛利、倒挂或应收账期参数，"
                "请改设为 fin_cost"
            )
        for seg in texts:
            if seg and _SALES_FORBIDDEN_RE.search(seg):
                raise JudgmentValidationError(
                    "public 级别或对业务员开放的规则正文不得包含毛利/进价/成本/"
                    "倒挂/应收/返利等财务敏感词，请改设为 fin_cost"
                )
    if visibility_tier == "staff" or "ops" in role_set:
        for seg in texts:
            if seg and _OPS_FORBIDDEN_RE.search(seg):
                raise JudgmentValidationError(
                    "staff 级别或对运营开放的规则正文不得包含成本/毛利/倒挂/应收"
                    "等财务敏感词，请改设为 fin_cost"
                )
    if visibility_tier == "scm_cost" or "scm" in role_set:
        for seg in texts:
            if seg and _SCM_FORBIDDEN_RE.search(seg):
                raise JudgmentValidationError(
                    "scm_cost 级别或对供应链开放的规则正文不得包含毛利/应收/费销比"
                    "敏感词，请改设为 fin_cost"
                )


def _row_to_rule(row: Mapping[Any, Any]) -> JudgmentRule:
    raw_params = row["params_json"]
    if isinstance(raw_params, str):
        parsed_params = json.loads(raw_params)
    elif isinstance(raw_params, dict):
        parsed_params = dict(raw_params)
    else:
        parsed_params = {}
    vf = row["valid_from"]
    vt = row["valid_to"]
    rb = row["review_by_date"]
    ua = row["updated_at"]
    return JudgmentRule(
        rule_id=int(row["rule_id"]),
        tenant_id=str(row["tenant_id"]),
        rule_code=str(row["rule_code"]),
        domain=str(row["domain"]),
        authority_level=str(row["authority_level"]),
        title=str(row["title"]),
        rule_statement=str(row["rule_statement"]),
        scope_type=str(row["scope_type"]),
        scope_value=str(row["scope_value"]),
        visibility_tier=str(row["visibility_tier"]),
        allowed_roles=tuple(str(r) for r in (row["allowed_roles"] or ())),
        target_intents=tuple(str(i) for i in (row["target_intents"] or ())),
        params=parsed_params,
        counter_example=str(row["counter_example"] or ""),
        source_origin=str(row["source_origin"]),
        source_ref=str(row["source_ref"] or ""),
        status=str(row["status"]),
        valid_from=vf.isoformat() if isinstance(vf, date) else str(vf),
        valid_to=vt.isoformat() if isinstance(vt, date) else (str(vt) if vt else None),
        review_by_date=rb.isoformat() if isinstance(rb, date) else (str(rb) if rb else None),
        signed_off_by=str(row["signed_off_by"]),
        signed_off_role=str(row["signed_off_role"]),
        rule_version=int(row["rule_version"]),
        updated_at=ua.isoformat() if isinstance(ua, datetime) else str(ua),
    )


def _rule_visible_for_role_read(rule: JudgmentRule, viewer_role: str) -> bool:
    """应用层纵深校验（在数据库 RLS 之外再兜底一次，兼顾老板向下切视角预演）。"""
    vr = (viewer_role or "").strip().lower()
    if vr in {"boss", "admin"}:
        return True
    if rule.status != "active":
        return False
    if vr not in rule.allowed_roles:
        return False
    if vr == "sales" and rule.visibility_tier != "public":
        return False
    if vr == "ops" and rule.visibility_tier not in {"public", "staff"}:
        return False
    return not (vr == "scm" and rule.visibility_tier not in {"public", "staff", "scm_cost"})


def _norm_scope_token(value: Any) -> str:
    return str(value or "").strip().casefold()


def _rule_matches_scope(rule: JudgmentRule, scope_type: str, scope_value: str) -> bool:
    rt = (rule.scope_type or "").strip().lower()
    st = (scope_type or "").strip().lower()
    if rt != st:
        return False
    if st == "company":
        return True
    return _norm_scope_token(rule.scope_value) == _norm_scope_token(scope_value)


def _expand_customer_scope_tokens(
    session: Session, tenant_id: str, raw_store_id: str
) -> set[str]:
    sid = str(raw_store_id or "").strip()
    if not sid:
        return set()
    tokens = {_norm_scope_token(sid)}
    row = session.execute(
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
    ).mappings().first()
    if row is not None:
        for val in (row["customer_id"], row["canonical_key"], row["name"]):
            if val is not None and str(val).strip():
                tokens.add(_norm_scope_token(val))
        for al in row["aliases"] or ():
            if al and str(al).strip():
                tokens.add(_norm_scope_token(al))
    return tokens


def list_judgment_rules(
    session: Session,
    tenant_id: str,
    viewer_role: str,
    *,
    domain: str | None = None,
    domains: Sequence[str] | None = None,
    intent: str | None = None,
    include_inactive: bool = False,
    as_of_date: date | None = None,
    limit: int = 50,
    scope_type: str | None = None,
    scope_value: str | None = None,
    category: str | None = None,
    brand: str | None = None,
    store_id: str | None = None,
    sku_id: str | None = None,
) -> list[JudgmentRule]:
    """按调用者权限、有效期与权威优先级列出公司价值判断规则。

    查询范围对齐：
    - 无品类/门店/SKU 筛选的全盘查询只适用 scope_type='company' 的公司级规则，
      绝不把某一品类或门店的局部阈值错套全公司；
    - 明确筛选某品类/门店/SKU 时只精准匹配对应 scope_type + scope_value 的规则，
      不再把公司整体阈值套到局部切片上。
    """
    vr = (viewer_role or "").strip().lower()
    eff_include_inactive = bool(include_inactive and vr in {"boss", "admin"})
    clauses = ["tenant_id = :t"]
    params: dict[str, Any] = {"t": tenant_id, "lim": max(1, min(int(limit), 100))}

    if not eff_include_inactive:
        clauses.append("status = 'active'")
    if domain:
        if domain not in VALID_DOMAINS:
            raise JudgmentValidationError(f"未知的判断域: {domain!r}")
        clauses.append("domain = :dom")
        params["dom"] = domain
    elif domains:
        clean_doms = [d for d in domains if d in VALID_DOMAINS]
        if clean_doms:
            clauses.append("domain = ANY(:doms)")
            params["doms"] = clean_doms
    if as_of_date is not None:
        clauses.append("valid_from <= :as_of")
        clauses.append("(valid_to IS NULL OR valid_to >= :as_of)")
        params["as_of"] = as_of_date

    sql = (
        "SELECT rule_id, tenant_id, rule_code, domain, authority_level, title,"
        "       rule_statement, scope_type, scope_value, visibility_tier, allowed_roles,"
        "       target_intents, params_json, counter_example, source_origin, source_ref,"
        "       status, valid_from, valid_to, review_by_date, signed_off_by,"
        "       signed_off_role, rule_version, updated_at"
        " FROM kb_company_judgment_rules"
        f" WHERE {' AND '.join(clauses)}"
        " ORDER BY CASE authority_level"
        "   WHEN 'safety_floor' THEN 0"
        "   WHEN 'company_rule' THEN 1"
        "   WHEN 'verified_pattern' THEN 2"
        "   ELSE 3 END,"
        "   rule_version DESC, updated_at DESC, rule_id DESC"
    )
    # 先按岗位可见性过滤再截断 LIMIT，防止高敏规则把老板向下切换低敏视角时的合法条目挤空
    sql_params = {k: v for k, v in params.items() if k != "lim"}
    rows = session.execute(text(sql), sql_params).mappings().all()
    rules = [_row_to_rule(r) for r in rows]
    filtered = [r for r in rules if _rule_visible_for_role_read(r, vr)]

    scope_filters: list[tuple[str, str]] = []
    if scope_type is not None or scope_value is not None:
        st_clean = (scope_type or "").strip().lower()
        sv_clean = str(scope_value if scope_value is not None else "*").strip()
        if st_clean in VALID_SCOPE_TYPES:
            scope_filters.append((st_clean, sv_clean))
    for st_key, val in (
        ("category", category),
        ("brand", brand),
        ("sku", sku_id),
    ):
        if val is not None and str(val).strip():
            scope_filters.append((st_key, str(val).strip()))
    if store_id is not None and str(store_id).strip():
        for st_tok in _expand_customer_scope_tokens(session, tenant_id, str(store_id)):
            scope_filters.append(("customer", st_tok))

    if scope_filters:
        filtered = [
            rule
            for rule in filtered
            if any(_rule_matches_scope(rule, st, sv) for st, sv in scope_filters)
        ]
    elif intent is not None:
        # 全盘查询（overview/sales/finance 等所有 intent）仅适用公司级规则；
        # 不传 intent 的管理列表接口保持返回全部规则供老板维护。
        filtered = [rule for rule in filtered if rule.scope_type == "company"]

    if intent:
        if intent == "business_health_diagnosis":
            # 全盘体检必须核对全部已配置公司底线，不因 target_intents 未列该意图而漏检
            matched_exact = [r for r in filtered if intent in r.target_intents]
            rest = [r for r in filtered if intent not in r.target_intents]
            filtered = matched_exact + rest
        else:
            # 显式命中 intent 的排在最前，target_intents 为空的通用域规则次之
            matched_exact = [r for r in filtered if intent in r.target_intents]
            matched_general = [r for r in filtered if not r.target_intents]
            filtered = matched_exact + matched_general
    return filtered[: int(params["lim"])]


def _write_revision(
    session: Session,
    *,
    tenant_id: str,
    rule: JudgmentRule,
    action: Literal["create", "update", "archive", "rollback"],
    actor_user_id: str,
    actor_role: str,
    reason: str,
) -> None:
    session.execute(
        text(
            "INSERT INTO kb_company_judgment_revisions"
            " (tenant_id, rule_id, rule_code, rule_version, action, snapshot_json,"
            "  actor_user_id, actor_role, reason)"
            " VALUES (:t, :rid, :rc, :rv, :act, CAST(:snap AS jsonb), :uid, :arole, :rsn)"
        ),
        {
            "t": tenant_id,
            "rid": rule.rule_id,
            "rc": rule.rule_code,
            "rv": rule.rule_version,
            "act": action,
            "snap": json.dumps(rule.to_dict(), ensure_ascii=False),
            "uid": actor_user_id,
            "arole": actor_role,
            "rsn": reason[:300],
        },
    )


def upsert_judgment_rule(
    session: Session,
    tenant_id: str,
    *,
    actor_user_id: str,
    actor_role: str,
    rule_code: str,
    domain: str,
    title: str,
    rule_statement: str,
    visibility_tier: str = "staff",
    allowed_roles: Sequence[str] | None = None,
    authority_level: str = "company_rule",
    scope_type: str = "company",
    scope_value: str = "*",
    target_intents: Sequence[str] | None = None,
    params: Mapping[str, Any] | None = None,
    counter_example: str = "",
    source_origin: str = "boss_manual",
    source_ref: str = "",
    status: str = "active",
    valid_from: date | str | None = None,
    valid_to: date | str | None = None,
    review_by_date: date | str | None = None,
    reason: str = "",
    _audit_action: Literal["create", "update", "rollback"] | None = None,
) -> JudgmentRule:
    """创建或更新一条公司价值判断规则，并在同事务写入只追加版本快照（仅 boss/admin）。"""
    ar = (actor_role or "").strip().lower()
    if ar not in BOSS_WRITE_ROLES:
        raise PermissionError("仅老板或系统管理员可维护公司价值判断规则")

    code = str(rule_code or "").strip().upper()
    if not _RULE_CODE_RE.match(code):
        raise JudgmentValidationError(
            "rule_code 必须为 2～64 位大写字母/数字/短横线/下划线（例如 POSTURE-CORE）"
        )
    if domain not in VALID_DOMAINS:
        raise JudgmentValidationError(f"非法 domain: {domain!r}")
    if authority_level not in VALID_AUTHORITY_LEVELS:
        raise JudgmentValidationError(f"非法 authority_level: {authority_level!r}")
    if visibility_tier not in VALID_VISIBILITY_TIERS:
        raise JudgmentValidationError(f"非法 visibility_tier: {visibility_tier!r}")
    if scope_type not in VALID_SCOPE_TYPES:
        raise JudgmentValidationError(f"非法 scope_type: {scope_type!r}")
    if source_origin not in VALID_SOURCE_ORIGINS:
        raise JudgmentValidationError(f"非法 source_origin: {source_origin!r}")
    if status not in {"draft", "active", "archived"}:
        raise JudgmentValidationError(f"非法 status: {status!r}")

    clean_title = _clean_text(title, "规则标题", min_len=2, max_len=120)
    clean_stmt = _clean_text(rule_statement, "规则正文", min_len=6, max_len=800)
    clean_scope = _clean_text(scope_value or "*", "适用范围", min_len=1, max_len=120)
    clean_ce = (
        _clean_text(counter_example, "例外边界", min_len=0, max_len=400)
        if counter_example
        else ""
    )
    clean_sref = _clean_text(source_ref, "来源索引", min_len=0, max_len=200) if source_ref else ""
    clean_reason = _clean_text(reason, "变更说明", min_len=0, max_len=300) if reason else ""

    tier_pool = TIER_ALLOWED_ROLES[visibility_tier]
    if allowed_roles is None:
        eff_roles = sorted(tier_pool)
    else:
        eff_roles = sorted({str(r).strip().lower() for r in allowed_roles if str(r).strip()})
        if not eff_roles:
            raise JudgmentValidationError("allowed_roles 不能为空")
        illegal = set(eff_roles) - tier_pool
        if illegal:
            raise JudgmentValidationError(
                f"visibility_tier={visibility_tier} 不允许授权给岗位: {sorted(illegal)}"
            )

    clean_intents = sorted({str(i).strip() for i in (target_intents or ()) if str(i).strip()})
    clean_params = _validate_params(params)

    _screen_rule_sensitivity(
        visibility_tier=visibility_tier,
        allowed_roles=eff_roles,
        texts=(clean_title, clean_stmt, clean_ce, clean_scope),
        params=clean_params,
    )

    vf_iso = _to_iso_date(valid_from, "valid_from") or date.today().isoformat()
    vt_iso = _to_iso_date(valid_to, "valid_to")
    rb_iso = _to_iso_date(review_by_date, "review_by_date")
    if vt_iso is not None and vt_iso < vf_iso:
        raise JudgmentValidationError("valid_to 不得早于 valid_from")

    existing = session.execute(
        text(
            "SELECT rule_id, rule_version FROM kb_company_judgment_rules"
            " WHERE tenant_id = :t AND rule_code = :rc"
        ),
        {"t": tenant_id, "rc": code},
    ).mappings().first()

    if existing is None:
        row = session.execute(
            text(
                "INSERT INTO kb_company_judgment_rules"
                " (tenant_id, rule_code, domain, authority_level, title, rule_statement,"
                "  scope_type, scope_value, visibility_tier, allowed_roles, target_intents,"
                "  params_json, counter_example, source_origin, source_ref, status,"
                "  valid_from, valid_to, review_by_date, signed_off_by, signed_off_role,"
                "  rule_version)"
                " VALUES (:t, :rc, :dom, :auth, :ttl, :stmt, :st, :sv, :vt, :ar, :ti,"
                "  CAST(:pj AS jsonb), :ce, :so, :sref, :status, CAST(:vf AS date),"
                "  CAST(:vto AS date), CAST(:rb AS date), :sb, :sr, 1)"
                " RETURNING rule_id, tenant_id, rule_code, domain, authority_level, title,"
                "  rule_statement, scope_type, scope_value, visibility_tier, allowed_roles,"
                "  target_intents, params_json, counter_example, source_origin, source_ref,"
                "  status, valid_from, valid_to, review_by_date, signed_off_by,"
                "  signed_off_role, rule_version, updated_at"
            ),
            {
                "t": tenant_id,
                "rc": code,
                "dom": domain,
                "auth": authority_level,
                "ttl": clean_title,
                "stmt": clean_stmt,
                "st": scope_type,
                "sv": clean_scope,
                "vt": visibility_tier,
                "ar": eff_roles,
                "ti": clean_intents,
                "pj": json.dumps(clean_params, ensure_ascii=False),
                "ce": clean_ce,
                "so": source_origin,
                "sref": clean_sref,
                "status": status,
                "vf": vf_iso,
                "vto": vt_iso,
                "rb": rb_iso,
                "sb": actor_user_id,
                "sr": ar,
            },
        ).mappings().one()
        saved = _row_to_rule(row)
        _write_revision(
            session,
            tenant_id=tenant_id,
            rule=saved,
            action="create",
            actor_user_id=actor_user_id,
            actor_role=ar,
            reason=clean_reason or "新建公司价值判断规则",
        )
        return saved

    next_ver = int(existing["rule_version"]) + 1
    row = session.execute(
        text(
            "UPDATE kb_company_judgment_rules"
            " SET domain = :dom, authority_level = :auth, title = :ttl, rule_statement = :stmt,"
            "     scope_type = :st, scope_value = :sv, visibility_tier = :vt,"
            "     allowed_roles = :ar, target_intents = :ti,"
            "     params_json = CAST(:pj AS jsonb), counter_example = :ce,"
            "     source_origin = :so, source_ref = :sref, status = :status,"
            "     valid_from = CAST(:vf AS date), valid_to = CAST(:vto AS date),"
            "     review_by_date = CAST(:rb AS date),"
            "     signed_off_by = :sb, signed_off_role = :sr,"
            "     rule_version = :nv, updated_at = now()"
            " WHERE tenant_id = :t AND rule_code = :rc"
            " RETURNING rule_id, tenant_id, rule_code, domain, authority_level, title,"
            "  rule_statement, scope_type, scope_value, visibility_tier, allowed_roles,"
            "  target_intents, params_json, counter_example, source_origin, source_ref,"
            "  status, valid_from, valid_to, review_by_date, signed_off_by,"
            "  signed_off_role, rule_version, updated_at"
        ),
        {
            "t": tenant_id,
            "rc": code,
            "dom": domain,
            "auth": authority_level,
            "ttl": clean_title,
            "stmt": clean_stmt,
            "st": scope_type,
            "sv": clean_scope,
            "vt": visibility_tier,
            "ar": eff_roles,
            "ti": clean_intents,
            "pj": json.dumps(clean_params, ensure_ascii=False),
            "ce": clean_ce,
            "so": source_origin,
            "sref": clean_sref,
            "status": status,
            "vf": vf_iso,
            "vto": vt_iso,
            "rb": rb_iso,
            "sb": actor_user_id,
            "sr": ar,
            "nv": next_ver,
        },
    ).mappings().one()
    saved = _row_to_rule(row)
    _write_revision(
        session,
        tenant_id=tenant_id,
        rule=saved,
        action=_audit_action or "update",
        actor_user_id=actor_user_id,
        actor_role=ar,
        reason=clean_reason or f"更新至 v{next_ver}",
    )
    return saved


def archive_judgment_rule(
    session: Session,
    tenant_id: str,
    rule_code: str,
    *,
    actor_user_id: str,
    actor_role: str,
    reason: str = "",
) -> JudgmentRule:
    """下架规则（软归档，绝不物理删除，写版本留痕）。"""
    ar = (actor_role or "").strip().lower()
    if ar not in BOSS_WRITE_ROLES:
        raise PermissionError("仅老板或系统管理员可归档公司价值判断规则")
    code = str(rule_code or "").strip().upper()
    row = session.execute(
        text(
            "UPDATE kb_company_judgment_rules"
            " SET status = 'archived', rule_version = rule_version + 1,"
            "     signed_off_by = :sb, signed_off_role = :sr, updated_at = now()"
            " WHERE tenant_id = :t AND rule_code = :rc"
            " RETURNING rule_id, tenant_id, rule_code, domain, authority_level, title,"
            "  rule_statement, scope_type, scope_value, visibility_tier, allowed_roles,"
            "  target_intents, params_json, counter_example, source_origin, source_ref,"
            "  status, valid_from, valid_to, review_by_date, signed_off_by,"
            "  signed_off_role, rule_version, updated_at"
        ),
        {"t": tenant_id, "rc": code, "sb": actor_user_id, "sr": ar},
    ).mappings().first()
    if row is None:
        raise LookupError(f"未找到规则: {code}")
    saved = _row_to_rule(row)
    _write_revision(
        session,
        tenant_id=tenant_id,
        rule=saved,
        action="archive",
        actor_user_id=actor_user_id,
        actor_role=ar,
        reason=(reason or "老板下架归档")[:300],
    )
    return saved


def list_judgment_revisions(
    session: Session,
    tenant_id: str,
    rule_code: str,
    viewer_role: str,
) -> list[JudgmentRevision]:
    """查询指定规则的只追加修订历史（仅 boss/finance/admin 可见）。"""
    vr = (viewer_role or "").strip().lower()
    if vr not in REVISION_READ_ROLES:
        raise PermissionError("当前岗位无权查看公司判断规则修订历史")
    code = str(rule_code or "").strip().upper()
    rows = session.execute(
        text(
            "SELECT revision_id, rule_code, rule_version, action, snapshot_json,"
            "       actor_user_id, actor_role, reason, created_at"
            " FROM kb_company_judgment_revisions"
            " WHERE tenant_id = :t AND rule_code = :rc"
            " ORDER BY rule_version DESC"
        ),
        {"t": tenant_id, "rc": code},
    ).mappings().all()
    out: list[JudgmentRevision] = []
    for r in rows:
        snap = r["snapshot_json"]
        parsed_snap = json.loads(snap) if isinstance(snap, str) else dict(snap or {})
        ca = r["created_at"]
        out.append(
            JudgmentRevision(
                revision_id=int(r["revision_id"]),
                rule_code=str(r["rule_code"]),
                rule_version=int(r["rule_version"]),
                action=str(r["action"]),
                actor_user_id=str(r["actor_user_id"]),
                actor_role=str(r["actor_role"]),
                reason=str(r["reason"] or ""),
                snapshot=parsed_snap,
                created_at=ca.isoformat() if isinstance(ca, datetime) else str(ca),
            )
        )
    return out


def rollback_judgment_rule(
    session: Session,
    tenant_id: str,
    rule_code: str,
    *,
    target_version: int,
    actor_user_id: str,
    actor_role: str,
    reason: str = "",
) -> JudgmentRule:
    """一键回滚至历史版本，生成新递增版本号并留痕。"""
    ar = (actor_role or "").strip().lower()
    if ar not in BOSS_WRITE_ROLES:
        raise PermissionError("仅老板或系统管理员可回滚公司价值判断规则")
    code = str(rule_code or "").strip().upper()
    rev = session.execute(
        text(
            "SELECT snapshot_json FROM kb_company_judgment_revisions"
            " WHERE tenant_id = :t AND rule_code = :rc AND rule_version = :rv"
        ),
        {"t": tenant_id, "rc": code, "rv": int(target_version)},
    ).scalar()
    if rev is None:
        raise LookupError(f"未找到规则 {code} 的历史版本 v{target_version}")
    snap = json.loads(rev) if isinstance(rev, str) else dict(rev)

    # 先按历史快照恢复字段，再把本条版本动作记为 rollback
    restored = upsert_judgment_rule(
        session,
        tenant_id,
        actor_user_id=actor_user_id,
        actor_role=ar,
        rule_code=code,
        domain=str(snap["domain"]),
        title=str(snap["title"]),
        rule_statement=str(snap["rule_statement"]),
        visibility_tier=str(snap["visibility_tier"]),
        allowed_roles=list(snap.get("allowed_roles") or []),
        authority_level=str(snap.get("authority_level") or "company_rule"),
        scope_type=str(snap.get("scope_type") or "company"),
        scope_value=str(snap.get("scope_value") or "*"),
        target_intents=list(snap.get("target_intents") or []),
        params=dict(snap.get("params") or {}),
        counter_example=str(snap.get("counter_example") or ""),
        source_origin=str(snap.get("source_origin") or "boss_manual"),
        source_ref=str(snap.get("source_ref") or ""),
        status=str(snap.get("status") or "active"),
        valid_from=snap.get("valid_from"),
        valid_to=snap.get("valid_to"),
        review_by_date=snap.get("review_by_date"),
        reason=reason or f"回滚至历史版本 v{target_version}",
        _audit_action="rollback",
    )
    return restored


def evaluate_judgment_conflicts(
    rules: Sequence[JudgmentRule],
    *,
    gross_margin_pct: Decimal | None = None,
    return_rate_pct: Decimal | None = None,
    active_inversion_count: int | None = None,
    active_ar_alert_count: int | None = None,
    distribution_pct: Decimal | None = None,
    observed_ar_days: int | Decimal | None = None,
) -> list[RuleConflictFinding]:
    """确定性 Decimal 规则-现实冲突检核（严守 NULL != 0，缺实数标待核）。"""
    findings: list[RuleConflictFinding] = []
    for rule in rules:
        p = rule.params
        if not p:
            continue

        if "floor_margin_pct" in p:
            floor = Decimal(str(p["floor_margin_pct"]))
            if gross_margin_pct is None:
                findings.append(
                    RuleConflictFinding(
                        rule_code=rule.rule_code,
                        rule_title=rule.title,
                        status="pending_data",
                        summary=(
                            f"对照公司底线（前台毛利率 ≥ {floor:.1f}%）："
                            "本期毛利率待核，暂不判定是否触线。"
                        ),
                    )
                )
            elif gross_margin_pct < floor:
                findings.append(
                    RuleConflictFinding(
                        rule_code=rule.rule_code,
                        rule_title=rule.title,
                        status="conflict",
                        summary=(
                            f"已触碰公司红线：本期实际前台毛利率 {gross_margin_pct:.2f}% "
                            f"低于老板设定底线 {floor:.1f}%。"
                        ),
                    )
                )
            else:
                findings.append(
                    RuleConflictFinding(
                        rule_code=rule.rule_code,
                        rule_title=rule.title,
                        status="compliant",
                        summary=(
                            f"符合公司底线：本期前台毛利率 {gross_margin_pct:.2f}% "
                            f"达到设定底线 {floor:.1f}%。"
                        ),
                    )
                )

        if p.get("zero_inversion_redline") is True:
            if active_inversion_count is None:
                findings.append(
                    RuleConflictFinding(
                        rule_code=rule.rule_code,
                        rule_title=rule.title,
                        status="pending_data",
                        summary="价格倒挂情况待核。",
                    )
                )
            elif active_inversion_count > 0:
                findings.append(
                    RuleConflictFinding(
                        rule_code=rule.rule_code,
                        rule_title=rule.title,
                        status="conflict",
                        summary=(
                            f"已触碰公司红线：当前检出 {active_inversion_count} 项价格倒挂预警，"
                            "违背「严禁无价保击穿进价」规矩。"
                        ),
                    )
                )
            else:
                findings.append(
                    RuleConflictFinding(
                        rule_code=rule.rule_code,
                        rule_title=rule.title,
                        status="compliant",
                        summary="符合公司红线：当前未检出击穿进价倒挂单据。",
                    )
                )

        if "max_return_rate_pct" in p:
            ceiling = Decimal(str(p["max_return_rate_pct"]))
            if return_rate_pct is None:
                findings.append(
                    RuleConflictFinding(
                        rule_code=rule.rule_code,
                        rule_title=rule.title,
                        status="pending_data",
                        summary=f"对照公司退货上限（≤ {ceiling:.1f}%）：本期退货率待核。",
                    )
                )
            elif return_rate_pct > ceiling:
                findings.append(
                    RuleConflictFinding(
                        rule_code=rule.rule_code,
                        rule_title=rule.title,
                        status="conflict",
                        summary=(
                            f"已超公司退货红线：本期退货率 {return_rate_pct:.2f}% "
                            f"高于设定上限 {ceiling:.1f}%。"
                        ),
                    )
                )
            else:
                findings.append(
                    RuleConflictFinding(
                        rule_code=rule.rule_code,
                        rule_title=rule.title,
                        status="compliant",
                        summary=(
                            f"退货受控：本期退货率 {return_rate_pct:.2f}% "
                            f"在公司上限 {ceiling:.1f}% 以内。"
                        ),
                    )
                )

        if "min_distribution_pct" in p:
            min_dist = Decimal(str(p["min_distribution_pct"]))
            if distribution_pct is None:
                findings.append(
                    RuleConflictFinding(
                        rule_code=rule.rule_code,
                        rule_title=rule.title,
                        status="pending_data",
                        summary=(
                            f"对照公司最低铺货率底线（≥ {min_dist:.1f}%）："
                            "当前范围铺货率待核，暂不判定是否触线。"
                        ),
                    )
                )
            elif distribution_pct < min_dist:
                findings.append(
                    RuleConflictFinding(
                        rule_code=rule.rule_code,
                        rule_title=rule.title,
                        status="conflict",
                        summary=(
                            f"已触碰铺货红线：当前实际铺货率 {distribution_pct:.2f}% "
                            f"低于公司底线 {min_dist:.1f}%。"
                        ),
                    )
                )
            else:
                findings.append(
                    RuleConflictFinding(
                        rule_code=rule.rule_code,
                        rule_title=rule.title,
                        status="compliant",
                        summary=(
                            f"符合铺货底线：当前铺货率 {distribution_pct:.2f}% "
                            f"达到设定底线 {min_dist:.1f}%。"
                        ),
                    )
                )

        if "max_ar_days" in p:
            max_days = Decimal(str(int(p["max_ar_days"])))
            if observed_ar_days is None:
                findings.append(
                    RuleConflictFinding(
                        rule_code=rule.rule_code,
                        rule_title=rule.title,
                        status="pending_data",
                        summary=(
                            f"对照公司账期上限（≤ {int(max_days)} 天）："
                            "缺少同粒度精确账龄实数，暂标待核。"
                        ),
                    )
                )
            else:
                obs_days_dec = Decimal(str(observed_ar_days))
                if obs_days_dec > max_days:
                    findings.append(
                        RuleConflictFinding(
                            rule_code=rule.rule_code,
                            rule_title=rule.title,
                            status="conflict",
                            summary=(
                                f"已超公司账期红线：当前已核最大账龄 {int(obs_days_dec)} 天 "
                                f"高于设定上限 {int(max_days)} 天。"
                            ),
                        )
                    )
                else:
                    findings.append(
                        RuleConflictFinding(
                            rule_code=rule.rule_code,
                            rule_title=rule.title,
                            status="compliant",
                            summary=(
                                f"账期受控：当前已核最大账龄 {int(obs_days_dec)} 天 "
                                f"在公司上限 {int(max_days)} 天以内。"
                            ),
                        )
                    )

        if (
            p.get("block_overdue_credit") is True
            and active_ar_alert_count is not None
            and active_ar_alert_count > 0
        ):
            findings.append(
                RuleConflictFinding(
                    rule_code=rule.rule_code,
                    rule_title=rule.title,
                    status="conflict",
                    summary=(
                        f"已触碰账期红线：当前存在 {active_ar_alert_count} 项"
                        "超账期/授信安全带告警，按规矩须先核对回款计划。"
                    ),
                )
            )
    return findings


_STATUS_PRIORITY: dict[str, int] = {"conflict": 0, "pending_data": 1, "compliant": 2}


def consolidate_rule_findings(
    findings: Sequence[RuleConflictFinding],
) -> list[RuleConflictFinding]:
    """同条规则的各项判据全部保留，结论按冲突、待核、合规依次取最严项。"""
    grouped: dict[str, list[RuleConflictFinding]] = {}
    for finding in findings:
        grouped.setdefault(finding.rule_code, []).append(finding)
    merged = []
    for group in grouped.values():
        group.sort(key=lambda item: _STATUS_PRIORITY[item.status])
        merged.append(replace(group[0], summary=" ".join(item.summary for item in group)))
    return merged


def demo_judgment_rule_specs() -> tuple[dict[str, Any], ...]:
    """演示租户预置 4 条典型快消经销商《公司生意逻辑》规则（纯合成合规样例）。"""
    return (
        {
            "rule_code": "POSTURE-CORE",
            "domain": "strategic_posture",
            "authority_level": "company_rule",
            "title": "阶段经营重心：先守活跃老店，再抓顺路补品",
            "rule_statement": (
                "当前阶段优先稳住老门店复购与终端铺货，发现活跃老店超期停购先分清是库存消化、"
                "退货客诉还是真实掉单，再决定是否安排回访，避免一刀切降价催单。"
            ),
            "scope_type": "company",
            "scope_value": "*",
            "visibility_tier": "public",
            "allowed_roles": ["boss", "finance", "ops", "scm", "sales", "admin"],
            "target_intents": [
                "overview",
                "alerts",
                "today_actions",
                "attribution",
                "growth_meta_diagnosis",
            ],
            "params": {"posture": "balanced_growth"},
            "counter_example": "门店明确装修停业或季节性歇业时，直接记入静默观察而非强催下单。",
            "source_origin": "onboarding_interview",
            "source_ref": "demo:company_logic_v1#posture",
            "valid_from": "2026-01-01",
            "review_by_date": "2027-06-30",
        },
        {
            "rule_code": "PROD-ROLE-TRAFFIC",
            "domain": "product_role",
            "authority_level": "company_rule",
            "title": "常温畅销水饮为引流通货，优先保铺货；低温品严控退损",
            "rule_statement": (
                "畅销水饮承担门店引流与带货作用，重点盯铺货率与仓内不断货；"
                "低温乳品与短保商品退货率上限为 8.0%，一旦异常抬头须立刻排查冷链签收与效期。"
            ),
            "scope_type": "category",
            "scope_value": "饮料/乳品",
            "visibility_tier": "public",
            "allowed_roles": ["boss", "finance", "ops", "scm", "sales", "admin"],
            "target_intents": [
                "top_products_customers",
                "overview",
                "attribution",
                "inventory_expiry",
                "growth_meta_diagnosis",
            ],
            "params": {"max_return_rate_pct": 8.0, "target_category": "低温乳品"},
            "counter_example": "新品首铺试销期允许按样板门店节奏单独跟踪，不直接按常态滞销下架。",
            "source_origin": "onboarding_interview",
            "source_ref": "demo:company_logic_v1#product_role",
            "valid_from": "2026-01-01",
            "review_by_date": "2027-06-30",
        },
        {
            "rule_code": "FIN-MARGIN-FLOOR",
            "domain": "boss_redline",
            "authority_level": "company_rule",
            "title": "前台毛利率底线 15.0%，严禁无价保击穿进价倒挂",
            "rule_statement": (
                "公司整体前台毛利率不低于 15.0%；除已取得厂家书面价保或搭赠核销确认的专项活动外，"
                "任何单品严禁低于单位成本价放货，检出倒挂须先停特价并由财务核对补偿凭证。"
            ),
            "scope_type": "company",
            "scope_value": "*",
            "visibility_tier": "fin_cost",
            "allowed_roles": ["boss", "finance", "admin"],
            "target_intents": ["margin_waterfall", "alerts", "expenses", "overview"],
            "params": {"floor_margin_pct": 15.0, "zero_inversion_redline": True},
            "counter_example": "经老板签批的临期止损清仓与大牌季度后返核算，按审批单据单列披露。",
            "source_origin": "boss_manual",
            "source_ref": "demo:company_logic_v1#margin_floor",
            "valid_from": "2026-01-01",
            "review_by_date": "2027-06-30",
        },
        {
            "rule_code": "FIN-CREDIT-GATE",
            "domain": "customer_tier_credit",
            "authority_level": "company_rule",
            "title": "新开门店现款现货，老户超账期须先对账再评发货",
            "rule_statement": (
                "新开合作门店原则上不放长账期；老客户应收超账期或触发资金安全带时，"
                "须由财务先发对账单确认回款计划，禁止靠放松授信冲当月开单量。"
            ),
            "scope_type": "company",
            "scope_value": "*",
            "visibility_tier": "fin_cost",
            "allowed_roles": ["boss", "finance", "admin"],
            "target_intents": [
                "expenses",
                "safety_floor",
                "alerts",
                "today_actions",
                "growth_meta_diagnosis",
            ],
            "params": {"block_overdue_credit": True, "max_ar_days": 45},
            "counter_example": "连锁商超总部按合同约定月结对账周期结算的，按结算主体合同账期执行。",
            "source_origin": "boss_manual",
            "source_ref": "demo:company_logic_v1#credit_gate",
            "valid_from": "2026-01-01",
            "review_by_date": "2027-06-30",
        },
    )


def seed_demo_judgment_rules(session: Session, tenant_id: str) -> int:
    """幂等写入演示租户的 4 条《公司生意逻辑》样例规则（仅用于 demo 初始化）。"""
    inserted = 0
    for spec in demo_judgment_rule_specs():
        exists = session.execute(
            text(
                "SELECT 1 FROM kb_company_judgment_rules"
                " WHERE tenant_id = :t AND rule_code = :rc LIMIT 1"
            ),
            {"t": tenant_id, "rc": spec["rule_code"]},
        ).scalar()
        if exists:
            continue
        upsert_judgment_rule(
            session,
            tenant_id,
            actor_user_id="demo-boss",
            actor_role="boss",
            reason="演示租户初始公司生意逻辑预置",
            **spec,
        )
        inserted += 1
    return inserted


def adapt_external_law_card_payload(
    raw_cards: Iterable[Mapping[str, Any]],
    *,
    library_name: str = "external_licensed_law_projection",
    license_registry: Mapping[str, Mapping[str, str]],
    as_of_date: date | None = None,
    skip_falsified: bool = True,
) -> InsightCardLibrary:
    """外部快消行业经验规律母卡（如新经销知识库授权投影包）接入缝。

    硬安全边界：
    - 严禁现场客户端直连外部内网库，只接收经白名单投影脱敏后的授权母卡载荷；
    - 强制通过 `build_insight_card_library` 全套正向白名单、防伪、无 PII、无裸数字、
      `framing_only` 与 `is_fact_override=False` 校验；
    - 任意夹带受限源（如 gn_/fs_/非原创）或试图覆写账本的卡片一律 Fail-Closed 阻断；
    - 外部回测已证伪（`falsified`）的母卡默认自动剔除，绝不污染一线研判框架。
    """
    eff_date = as_of_date or date.today()
    card_dicts: list[dict[str, Any]] = []
    for raw in raw_cards:
        freshness = str(raw.get("freshness_status") or "").strip().lower()
        if skip_falsified and freshness == "falsified":
            continue
        hypothesis = str(
            raw.get("framing_hypothesis") or raw.get("proposition") or ""
        ).strip()
        conditions = [
            str(x).strip()
            for x in (raw.get("applicable_conditions") or raw.get("preconditions") or ())
            if str(x).strip()
        ]
        signals = [
            str(x).strip()
            for x in (raw.get("verifiable_metric_signals") or ("本公司账本对应期间指标核验",))
            if str(x).strip()
        ]
        counter_ex = [
            str(x).strip()
            for x in (raw.get("counter_examples") or raw.get("failure_boundaries") or ())
            if str(x).strip()
        ]
        verify_docs = [
            str(x).strip()
            for x in (raw.get("required_verify_docs") or ("本公司对应期间 ERP 原单与结算凭证",))
            if str(x).strip()
        ]
        failure_conds = [
            str(x).strip()
            for x in (raw.get("failure_conditions") or raw.get("failure_boundaries") or ())
            if str(x).strip()
        ]
        ev_level = (
            "negative_empirical_guardrail"
            if freshness in {"eroding", "falsified"}
            else str(raw.get("evidence_level") or "licensed_editorial_framing").strip()
        )
        card_dict: dict[str, Any] = {
            "item_id": str(raw.get("item_id") or raw.get("law_id") or "").strip(),
            "source_kind": str(raw.get("source_kind") or "").strip(),
            "license_ref": str(raw.get("license_ref") or "").strip(),
            "source_ref": str(raw.get("source_ref") or "").strip(),
            "title": str(raw.get("title") or "").strip(),
            "card_kind": "framing_only",
            "is_fact_override": False,
            "signal_codes": [str(x).strip() for x in (raw.get("signal_codes") or ())],
            "allowed_roles": [str(x).strip() for x in (raw.get("allowed_roles") or ())],
            "framing_hypothesis": hypothesis,
            "applicable_conditions": conditions,
            "verifiable_metric_signals": signals,
            "counter_examples": counter_ex,
            "required_verify_docs": verify_docs,
            "maintainer": str(raw.get("maintainer") or "external_law_governance").strip(),
            "review_by_date": str(raw.get("review_by_date") or "2027-12-31").strip(),
            "source_scope": str(
                raw.get("source_scope") or "快消行业授权规律母卡参考，非本公司实绩"
            ).strip(),
            "applicable_boundary": str(
                raw.get("applicable_boundary")
                or "仅作研判参考框架，须对照本公司 ERP 实数与老板签认规矩复核"
            ).strip(),
            "evidence_level": ev_level,
        }
        if raw.get("effect_size"):
            card_dict["effect_size"] = str(raw["effect_size"]).strip()
        if failure_conds:
            card_dict["failure_conditions"] = failure_conds
        card_dicts.append(card_dict)

    raw_doc: dict[str, Any] = {
        "schema_version": "2.0.0",
        "library_name": library_name,
        "license_registry": {k: dict(v) for k, v in license_registry.items()},
        "cards": card_dicts,
    }
    return build_insight_card_library(raw_doc, as_of_date=eff_date)
