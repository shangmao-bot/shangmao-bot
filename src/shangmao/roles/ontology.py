"""角色本体（Role Ontology）运行时加载、严格校验与单向视角切换引擎。

核心设计原则（对齐商贸Bot工程红线）：
1. 单一事实底座 + 多角色视角本体：每个角色 YAML 定义清晰的权责边界、敏感度上限、
   允许意图、绑定诊断技能、关注的价值判断域与行业洞见信号，绝不复制分裂业务事实表；
2. 严禁 YAML 自提权：编译期强校验 `sensitivity_clearance` 不得超过 `modules/sensitivity.py`
   的硬编码岗位上限 `ROLE_CLEARANCE`，且 `sales` 严禁声明任何成本/财务意图或诊断技能；
3. Fail-Closed 校验：拒绝未知键、YAML 重复键、超大文件与越权配置；
4. 单向向下切换视角（Role Lens）：仅 `boss`/`admin` 可在不改变底层认证的前提下，向下切换至
   `finance` / `sales` / `ops` / `scm` 角色视角对照研判；其他岗位一律锁定本岗，严禁向上提权。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from shangmao.modules.sensitivity import ROLE_CLEARANCE, Sensitivity

MAX_ROLE_YAML_BYTES = 262_144  # 256 KiB

VALID_ROLE_IDS: frozenset[str] = frozenset({"boss", "finance", "sales", "ops", "scm"})
PRIMARY_ROLE_IDS: tuple[str, ...] = ("boss", "finance", "sales")
VALID_TIERS: frozenset[str] = frozenset({"primary", "standard"})

VALID_ADVISOR_INTENTS: frozenset[str] = frozenset(
    {
        "overview",
        "alerts",
        "margin_waterfall",
        "attribution",
        "today_actions",
        "top_products_customers",
        "inventory_expiry",
        "expenses",
        "safety_floor",
        "efficiency",
        "fulfillment",
        "weekly",
        "growth_meta_diagnosis",
        "business_health_diagnosis",
        "help",
    }
)

VALID_JUDGMENT_DOMAINS: frozenset[str] = frozenset(
    {
        "strategic_posture",
        "product_role",
        "customer_tier_credit",
        "boss_redline",
        "seasonal_rhythm",
    }
)

VALID_MEMORY_SOURCES: frozenset[str] = frozenset(
    {
        "company_judgment_kb",
        "company_customer_facts",
        "alert_dispositions",
        "diagnosis_feedbacks",
        "flywheel_proposals",
    }
)

_SENSITIVITY_RANK: dict[Sensitivity, int] = {
    Sensitivity.PUBLIC: 0,
    Sensitivity.STAFF: 1,
    Sensitivity.SCM_COST: 2,
    Sensitivity.FIN_COST: 3,
}

_SALES_FORBIDDEN_INTENTS: frozenset[str] = frozenset(
    {
        "margin_waterfall",
        "expenses",
        "inventory_expiry",
        "safety_floor",
        "efficiency",
        "fulfillment",
    }
)
_SALES_FORBIDDEN_SKILLS: frozenset[str] = frozenset(
    {"credit_fueled_growth_or_stuffing", "sales_org_incentive_supply_diag"}
)
_OPS_FORBIDDEN_INTENTS: frozenset[str] = frozenset({"margin_waterfall", "expenses", "safety_floor"})
_SCM_FORBIDDEN_INTENTS: frozenset[str] = frozenset({"margin_waterfall", "expenses", "safety_floor"})

# 统一角色禁词单一真相源（供 YAML 编译、跨岗交接脱敏与参谋输出校验门共用）
# - "(?<![跟推促改])进价" 避免误杀“跟进价格”“推进价盘”等正常业务词
# - 匹配前先剥离空白与零宽字符，防止插空格/零宽字符绕过
_ZERO_WIDTH_AND_SPACE_RE = re.compile(r"[\s\u200b\u200c\u200d\ufeff]+")

ROLE_FORBIDDEN_TEXT_PATTERNS: dict[str, re.Pattern[str]] = {
    "sales": re.compile(
        r"已核毛利|毛利一|毛利二|前台毛利率|毛利率|(?<![跟推促改])进价|拿货价|成本价|单位成本"
        r"|账面成本|库存估值|库存账面估值|在库账面估值|采购金额|价格倒挂|倒挂亏损额|累计亏损|应收欠款|应收余额|费销比"
        r"|期间总费用|单品费用投产"
    ),
    "ops": re.compile(
        r"已核毛利|毛利一|毛利二|前台毛利率|毛利率|(?<![跟推促改])进价|拿货价|成本价|单位成本"
        r"|账面成本|库存估值|库存账面估值|在库账面估值|采购金额|价格倒挂|倒挂亏损额|累计亏损|应收欠款|应收余额|费销比"
        r"|期间总费用|单品费用投产"
    ),
    "scm": re.compile(
        r"已核毛利|毛利一|毛利二|前台毛利率|毛利率|应收欠款|应收余额|费销比|期间总费用|单品费用投产"
    ),
}
_ROLE_FORBIDDEN_TEXT_PATTERNS = ROLE_FORBIDDEN_TEXT_PATTERNS

_OPS_FORBIDDEN_HANDOFF_FIELDS: frozenset[str] = frozenset(
    {
        "unit_cost_cents",
        "purchase_price_cents",
        "gross_margin_pct",
        "gp1_cents",
        "gp2_cents",
        "ar_balance_cents",
        "inventory_valuation_cents",
    }
)
_SCM_FORBIDDEN_HANDOFF_FIELDS: frozenset[str] = frozenset(
    {
        "gross_margin_pct",
        "gp1_cents",
        "gp2_cents",
        "ar_balance_cents",
    }
)


def normalize_for_forbidden_scan(text_value: str) -> str:
    """去除空白与零宽字符，防止“毛 利 率”或零宽注入绕过禁词检测。"""
    return _ZERO_WIDTH_AND_SPACE_RE.sub("", text_value or "")

_KNOWN_TOP_KEYS: frozenset[str] = frozenset(
    {
        "schema_version",
        "role_id",
        "title",
        "tier",
        "stance",
        "sensitivity_clearance",
        "mandate",
        "allowed_intents",
        "denied_intents",
        "diagnosis_skills",
        "judgment_domains",
        "insight_signal_codes",
        "memory_sources",
        "starter_focus_prompts",
    }
)
_KNOWN_MANDATE_KEYS: frozenset[str] = frozenset(
    {"owns_decisions", "forbidden_actions", "escalation_triggers"}
)


class RoleOntologyError(ValueError):
    """角色本体 YAML 缺失、结构非法或触发权限越界红线。"""


class _StrictUniqueKeyLoader(yaml.SafeLoader):
    """拒绝 YAML 重复键的安全解析器，防字段覆盖绕过。"""


def _construct_unique_mapping(
    loader: yaml.SafeLoader, node: yaml.nodes.MappingNode, deep: bool = False
) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise RoleOntologyError(f"角色本体 YAML 存在重复键: {key!r}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_StrictUniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)


@dataclass(frozen=True)
class RoleMandate:
    owns_decisions: tuple[str, ...]
    forbidden_actions: tuple[str, ...]
    escalation_triggers: tuple[str, ...]

    def to_dict(self) -> dict[str, list[str]]:
        return {
            "owns_decisions": list(self.owns_decisions),
            "forbidden_actions": list(self.forbidden_actions),
            "escalation_triggers": list(self.escalation_triggers),
        }


@dataclass(frozen=True)
class RoleOntology:
    schema_version: str
    role_id: str
    title: str
    tier: str
    stance: str
    sensitivity_clearance: Sensitivity
    mandate: RoleMandate
    allowed_intents: tuple[str, ...]
    denied_intents: tuple[str, ...]
    diagnosis_skills: tuple[str, ...]
    judgment_domains: tuple[str, ...]
    insight_signal_codes: tuple[str, ...]
    memory_sources: tuple[str, ...]
    starter_focus_prompts: tuple[str, ...]
    source_path: str

    def allowed_sensitivity_tiers(self) -> frozenset[str]:
        max_rank = _SENSITIVITY_RANK[self.sensitivity_clearance]
        return frozenset(
            s.value for s, rank in _SENSITIVITY_RANK.items() if rank <= max_rank
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "role_id": self.role_id,
            "title": self.title,
            "tier": self.tier,
            "stance": self.stance,
            "sensitivity_clearance": self.sensitivity_clearance.value,
            "mandate": self.mandate.to_dict(),
            "allowed_intents": list(self.allowed_intents),
            "denied_intents": list(self.denied_intents),
            "diagnosis_skills": list(self.diagnosis_skills),
            "judgment_domains": list(self.judgment_domains),
            "insight_signal_codes": list(self.insight_signal_codes),
            "memory_sources": list(self.memory_sources),
            "starter_focus_prompts": list(self.starter_focus_prompts),
            "source_path": self.source_path,
        }


def default_roles_dir() -> Path:
    """定位内置 `configs_v2/roles`（兼容 wheel 与源码仓，严禁改 V1.2 `configs/assistants/`）。"""
    from shangmao.paths import v2_roles_dir

    return v2_roles_dir()


def _require_str(val: Any, name: str, *, max_len: int = 300) -> str:
    if not isinstance(val, str) or not val.strip():
        raise RoleOntologyError(f"{name} 必须为非空字符串")
    cleaned = val.strip()
    if len(cleaned) > max_len:
        raise RoleOntologyError(f"{name} 长度超过上限 {max_len}")
    return cleaned


def _require_str_list(
    val: Any,
    name: str,
    *,
    allow_empty: bool = False,
    allowed_values: frozenset[str] | None = None,
    max_len: int = 240,
) -> tuple[str, ...]:
    if not isinstance(val, list):
        raise RoleOntologyError(f"{name} 必须为列表")
    if not allow_empty and not val:
        raise RoleOntologyError(f"{name} 不能为空列表")
    out: list[str] = []
    seen: set[str] = set()
    for idx, item in enumerate(val):
        s = _require_str(item, f"{name}[{idx}]", max_len=max_len)
        if allowed_values is not None and s not in allowed_values:
            raise RoleOntologyError(f"{name} 包含未登记枚举值: {s!r}")
        if s not in seen:
            seen.add(s)
            out.append(s)
    return tuple(out)


def _max_role_sensitivity(role_id: str) -> Sensitivity:
    cleared = ROLE_CLEARANCE.get(role_id)
    if not cleared:
        raise RoleOntologyError(f"未在 ROLE_CLEARANCE 登记岗位: {role_id!r}")
    return max(cleared, key=lambda s: _SENSITIVITY_RANK[s])


def load_role_ontology_file(path: Path) -> RoleOntology:
    """从单个 YAML 文件编译并强校验一个角色本体契约。"""
    if not path.is_file():
        raise RoleOntologyError(f"角色本体文件不存在: {path}")
    raw_bytes = path.read_bytes()
    if len(raw_bytes) > MAX_ROLE_YAML_BYTES:
        raise RoleOntologyError(f"角色本体文件超出体积上限: {path}")
    try:
        parsed = yaml.load(raw_bytes.decode("utf-8"), Loader=_StrictUniqueKeyLoader)
    except RoleOntologyError:
        raise
    except Exception as exc:
        raise RoleOntologyError(f"角色本体 YAML 解析失败 ({path.name}): {exc}") from exc
    if not isinstance(parsed, dict):
        raise RoleOntologyError(f"角色本体 YAML 根节点必须为字典: {path.name}")

    unknown_top = set(parsed.keys()) - _KNOWN_TOP_KEYS
    if unknown_top:
        raise RoleOntologyError(f"角色本体包含未声明字段: {sorted(unknown_top)}")
    missing_top = _KNOWN_TOP_KEYS - set(parsed.keys())
    if missing_top:
        raise RoleOntologyError(f"角色本体缺少必填字段: {sorted(missing_top)}")

    schema_version = _require_str(parsed["schema_version"], "schema_version", max_len=32)
    role_id = _require_str(parsed["role_id"], "role_id", max_len=32)
    if role_id not in VALID_ROLE_IDS:
        raise RoleOntologyError(f"未知 role_id: {role_id!r}")

    title = _require_str(parsed["title"], "title", max_len=60)
    tier = _require_str(parsed["tier"], "tier", max_len=32)
    if tier not in VALID_TIERS:
        raise RoleOntologyError(f"非法 tier: {tier!r}")
    stance = _require_str(parsed["stance"], "stance", max_len=240)

    clearance_raw = _require_str(
        parsed["sensitivity_clearance"], "sensitivity_clearance", max_len=32
    )
    try:
        clearance = Sensitivity(clearance_raw)
    except ValueError as exc:
        raise RoleOntologyError(f"非法 sensitivity_clearance: {clearance_raw!r}") from exc

    # 硬红线：YAML 声明的敏感度绝不得突破系统硬编码的 ROLE_CLEARANCE 上限
    max_allowed = _max_role_sensitivity(role_id)
    if _SENSITIVITY_RANK[clearance] > _SENSITIVITY_RANK[max_allowed]:
        raise RoleOntologyError(
            f"角色 {role_id} YAML 试图越权声明敏感度 {clearance.value} "
            f"(上限 {max_allowed.value})"
        )

    mandate_raw = parsed["mandate"]
    if not isinstance(mandate_raw, dict):
        raise RoleOntologyError("mandate 必须为字典")
    unknown_mandate = set(mandate_raw.keys()) - _KNOWN_MANDATE_KEYS
    if unknown_mandate:
        raise RoleOntologyError(f"mandate 包含未知键: {sorted(unknown_mandate)}")
    missing_mandate = _KNOWN_MANDATE_KEYS - set(mandate_raw.keys())
    if missing_mandate:
        raise RoleOntologyError(f"mandate 缺少必填键: {sorted(missing_mandate)}")

    mandate = RoleMandate(
        owns_decisions=_require_str_list(mandate_raw["owns_decisions"], "mandate.owns_decisions"),
        forbidden_actions=_require_str_list(
            mandate_raw["forbidden_actions"], "mandate.forbidden_actions"
        ),
        escalation_triggers=_require_str_list(
            mandate_raw["escalation_triggers"], "mandate.escalation_triggers"
        ),
    )

    allowed_intents = _require_str_list(
        parsed["allowed_intents"],
        "allowed_intents",
        allowed_values=VALID_ADVISOR_INTENTS,
    )
    denied_intents = _require_str_list(
        parsed["denied_intents"],
        "denied_intents",
        allow_empty=True,
        allowed_values=VALID_ADVISOR_INTENTS,
    )
    overlap = set(allowed_intents) & set(denied_intents)
    if overlap:
        raise RoleOntologyError(f"allowed_intents 与 denied_intents 存在冲突: {sorted(overlap)}")

    diagnosis_skills = _require_str_list(
        parsed["diagnosis_skills"], "diagnosis_skills", allow_empty=True, max_len=80
    )
    judgment_domains = _require_str_list(
        parsed["judgment_domains"],
        "judgment_domains",
        allowed_values=VALID_JUDGMENT_DOMAINS,
    )
    insight_signal_codes = _require_str_list(
        parsed["insight_signal_codes"], "insight_signal_codes", allow_empty=True, max_len=80
    )
    memory_sources = _require_str_list(
        parsed["memory_sources"],
        "memory_sources",
        allowed_values=VALID_MEMORY_SOURCES,
    )
    starter_focus_prompts = _require_str_list(
        parsed["starter_focus_prompts"], "starter_focus_prompts", max_len=240
    )

    # 岗位意图与技能越权硬防线
    if role_id == "sales":
        bad_intents = set(allowed_intents) & _SALES_FORBIDDEN_INTENTS
        if bad_intents:
            raise RoleOntologyError(f"sales 角色禁止声明敏感意图: {sorted(bad_intents)}")
        bad_skills = set(diagnosis_skills) & _SALES_FORBIDDEN_SKILLS
        if bad_skills:
            raise RoleOntologyError(f"sales 角色禁止声明财务/人效诊断技能: {sorted(bad_skills)}")
        if "flywheel_proposals" in memory_sources:
            raise RoleOntologyError("sales 角色禁止访问老板进化签认提案记忆源")
    elif role_id == "ops":
        bad_intents = set(allowed_intents) & _OPS_FORBIDDEN_INTENTS
        if bad_intents:
            raise RoleOntologyError(f"ops 角色禁止声明财务意图: {sorted(bad_intents)}")
    elif role_id == "scm":
        bad_intents = set(allowed_intents) & _SCM_FORBIDDEN_INTENTS
        if bad_intents:
            raise RoleOntologyError(f"scm 角色禁止声明财务意图: {sorted(bad_intents)}")

    # 编译期文本防泄露扫描（防止低权限角色自身文案夹带敏感词）
    leak_pat = _ROLE_FORBIDDEN_TEXT_PATTERNS.get(role_id)
    if leak_pat is not None:
        all_texts = [
            title,
            stance,
            *mandate.owns_decisions,
            *mandate.forbidden_actions,
            *mandate.escalation_triggers,
            *starter_focus_prompts,
        ]
        for txt in all_texts:
            if leak_pat.search(txt):
                raise RoleOntologyError(
                    f"角色 {role_id} YAML 文案命中岗位敏感词隔离防线，请改用岗位内表述"
                )

    return RoleOntology(
        schema_version=schema_version,
        role_id=role_id,
        title=title,
        tier=tier,
        stance=stance,
        sensitivity_clearance=clearance,
        mandate=mandate,
        allowed_intents=allowed_intents,
        denied_intents=denied_intents,
        diagnosis_skills=diagnosis_skills,
        judgment_domains=judgment_domains,
        insight_signal_codes=insight_signal_codes,
        memory_sources=memory_sources,
        starter_focus_prompts=starter_focus_prompts,
        source_path=f"configs_v2/roles/{path.name}",
    )


@lru_cache(maxsize=8)
def _load_registry_cached(roles_dir_str: str) -> dict[str, RoleOntology]:
    roles_dir = Path(roles_dir_str)
    if not roles_dir.is_dir():
        raise RoleOntologyError(f"角色本体目录不存在: {roles_dir}")
    registry: dict[str, RoleOntology] = {}
    for yaml_path in sorted(roles_dir.glob("*.yaml")):
        if yaml_path.name == "interactions.yaml":
            continue
        ont = load_role_ontology_file(yaml_path)
        if ont.role_id in registry:
            raise RoleOntologyError(f"重复声明角色本体: {ont.role_id}")
        registry[ont.role_id] = ont
    for required in PRIMARY_ROLE_IDS:
        if required not in registry:
            raise RoleOntologyError(f"缺少核心角色本体 YAML: {required}.yaml")
    return registry


def clear_role_ontology_cache() -> None:
    _load_registry_cached.cache_clear()


def load_all_role_ontologies(roles_dir: Path | None = None) -> dict[str, RoleOntology]:
    target = (roles_dir or default_roles_dir()).resolve()
    return dict(_load_registry_cached(str(target)))


def normalize_role_id(role: str) -> str:
    """将认证角色映射至对应角色本体 ID（admin 映射至 boss 本体）。"""
    r = (role or "").strip().lower()
    if r == "admin":
        return "boss"
    if r not in VALID_ROLE_IDS:
        raise RoleOntologyError(f"不支持的岗位角色: {role!r}")
    return r


def get_role_ontology(role: str, *, roles_dir: Path | None = None) -> RoleOntology:
    """获取指定岗位对应的已校验角色本体契约。"""
    rid = normalize_role_id(role)
    reg = load_all_role_ontologies(roles_dir)
    if rid not in reg:
        raise RoleOntologyError(f"未找到角色本体定义: {rid}")
    return reg[rid]


def list_visible_role_ontologies(
    viewer_role: str,
    *,
    primary_only: bool = False,
    roles_dir: Path | None = None,
) -> list[RoleOntology]:
    """按调用者权限列出可见的角色本体（仅 boss/admin 可查看全部角色；其他岗位只看本岗）。"""
    reg = load_all_role_ontologies(roles_dir)
    vr = (viewer_role or "").strip().lower()
    if vr in {"boss", "admin"}:
        order = ("boss", "finance", "sales", "ops", "scm")
        items = [reg[r] for r in order if r in reg]
        if primary_only:
            items = [it for it in items if it.tier == "primary"]
        return items
    own = get_role_ontology(vr, roles_dir=roles_dir)
    return [own]


def resolve_effective_role_lens(
    viewer_role: str,
    requested_lens: str | None,
) -> tuple[str, bool]:
    """校验并返回本次研判生效的角色视角（严格单向向下，绝不提权）。

    返回 `(effective_role_id, is_switched_lens)`。
    - `boss`/`admin` 可在不越权前提下切换至任意已注册角色本体视角（如切到财务或销售视角对照）；
    - 非老板岗位请求切换到其他角色视角一律抛 PermissionError。
    """
    own_id = normalize_role_id(viewer_role)
    if not requested_lens:
        return own_id, False
    req = requested_lens.strip().lower()
    if req == "admin":
        req = "boss"
    if req not in VALID_ROLE_IDS:
        raise ValueError(f"未知的角色视角: {requested_lens!r}")
    if req == own_id:
        return own_id, False
    if viewer_role not in {"boss", "admin"}:
        raise PermissionError(
            f"当前岗位（{viewer_role}）仅可使用本岗位角色视角，不可切换至 {req}"
        )
    return req, True


# ── 角色间交互本体（Interaction Ontology · Wave 3.5）────────────────────────

_INTERACTION_KNOWN_KEYS: frozenset[str] = frozenset(
    {
        "handoff_code",
        "from_role",
        "to_role",
        "purpose",
        "allowed_fields",
        "redacted_fields",
        "escalate_to",
        "sla_hours",
    }
)
_SALES_FORBIDDEN_HANDOFF_FIELDS: frozenset[str] = frozenset(
    {
        "unit_cost_cents",
        "cost_price",
        "gross_margin_pct",
        "margin_gap_cents",
        "ar_balance_cents",
        "purchase_cost_cents",
        "fee_ratio_pct",
        "peer_rep_stats",
        "process_exception_details",
    }
)


@dataclass(frozen=True)
class RoleInteractionRule:
    handoff_code: str
    from_role: str
    to_role: str
    purpose: str
    allowed_fields: tuple[str, ...]
    redacted_fields: tuple[str, ...]
    escalate_to: str
    sla_hours: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "handoff_code": self.handoff_code,
            "from_role": self.from_role,
            "to_role": self.to_role,
            "purpose": self.purpose,
            "allowed_fields": list(self.allowed_fields),
            "redacted_fields": list(self.redacted_fields),
            "escalate_to": self.escalate_to,
            "sla_hours": self.sla_hours,
        }


@lru_cache(maxsize=8)
def _load_interactions_cached(path_str: str) -> dict[str, RoleInteractionRule]:
    p = Path(path_str)
    if not p.is_file():
        raise RoleOntologyError(f"角色交互本体文件不存在: {p}")
    raw_bytes = p.read_bytes()
    if len(raw_bytes) > MAX_ROLE_YAML_BYTES:
        raise RoleOntologyError(f"角色交互本体 YAML 超大: {p}")
    parsed = yaml.load(raw_bytes.decode("utf-8"), Loader=_StrictUniqueKeyLoader)
    if not isinstance(parsed, dict):
        raise RoleOntologyError("角色交互本体 YAML 根节点必须为映射")
    unknown_top = set(parsed.keys()) - {"schema_version", "handoffs"}
    if unknown_top:
        raise RoleOntologyError(f"角色交互本体存在未知顶层键: {sorted(unknown_top)}")
    handoffs_raw = parsed.get("handoffs")
    if not isinstance(handoffs_raw, list) or not handoffs_raw:
        raise RoleOntologyError("角色交互本体 handoffs 必须为非空列表")

    rules: dict[str, RoleInteractionRule] = {}
    for item in handoffs_raw:
        if not isinstance(item, dict):
            raise RoleOntologyError("handoffs 条目必须为映射")
        unknown_k = set(item.keys()) - _INTERACTION_KNOWN_KEYS
        if unknown_k:
            raise RoleOntologyError(f"handoff 条目存在未知键: {sorted(unknown_k)}")
        code = str(item.get("handoff_code") or "").strip()
        f_role = str(item.get("from_role") or "").strip().lower()
        t_role = str(item.get("to_role") or "").strip().lower()
        esc_role = str(item.get("escalate_to") or "").strip().lower()
        purpose = str(item.get("purpose") or "").strip()
        sla = int(item.get("sla_hours") or 0)
        if not code or code in rules:
            raise RoleOntologyError(f"handoff_code 为空或重复: {code!r}")
        for rname in (f_role, t_role, esc_role):
            if rname not in VALID_ROLE_IDS:
                raise RoleOntologyError(f"handoff {code} 包含非法角色: {rname!r}")
        if sla < 1 or sla > 720:
            raise RoleOntologyError(f"handoff {code} sla_hours 必须在 1~720 之间")

        allowed = tuple(
            str(x).strip() for x in (item.get("allowed_fields") or []) if str(x).strip()
        )
        redacted = tuple(
            str(x).strip() for x in (item.get("redacted_fields") or []) if str(x).strip()
        )
        if not allowed:
            raise RoleOntologyError(f"handoff {code} 缺少 allowed_fields")

        # 权限防线：禁止任何发往低敏岗位的交接单白名单夹带越权字段；禁止 sales 直连 finance
        if f_role == "sales" and t_role == "finance":
            raise RoleOntologyError(f"安全红线：禁止声明 sales -> finance 直连交接路径 ({code})")
        role_forbidden_fields = {
            "sales": _SALES_FORBIDDEN_HANDOFF_FIELDS,
            "ops": _OPS_FORBIDDEN_HANDOFF_FIELDS,
            "scm": _SCM_FORBIDDEN_HANDOFF_FIELDS,
        }.get(t_role)
        if role_forbidden_fields:
            bad_f = set(allowed) & role_forbidden_fields
            if bad_f:
                raise RoleOntologyError(
                    f"发往 {t_role} 的交接单 {code} 禁止包含敏感字段: {sorted(bad_f)}"
                )

        rules[code] = RoleInteractionRule(
            handoff_code=code,
            from_role=f_role,
            to_role=t_role,
            purpose=purpose,
            allowed_fields=allowed,
            redacted_fields=redacted,
            escalate_to=esc_role,
            sla_hours=sla,
        )
    return rules


def load_role_interactions(roles_dir: Path | None = None) -> dict[str, RoleInteractionRule]:
    """加载并校验 configs_v2/roles/interactions.yaml 角色交互本体契约。"""
    target = ((roles_dir or default_roles_dir()) / "interactions.yaml").resolve()
    return dict(_load_interactions_cached(str(target)))


def sanitize_handoff_payload(
    from_role: str,
    to_role: str,
    handoff_code: str,
    payload: dict[str, Any],
    *,
    roles_dir: Path | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """按角色交互本体强校验跨岗交接单：拒止未授权流转、白名单裁切字段并扫除越权敏感文本。

    返回 `(sanitized_payload, stripped_fields)`。
    """
    fr = normalize_role_id(from_role)
    tr = normalize_role_id(to_role)
    rules = load_role_interactions(roles_dir)
    rule = rules.get(handoff_code)
    if rule is None:
        raise PermissionError(f"未登记的角色交接单类型: {handoff_code}")
    if rule.from_role != fr or rule.to_role != tr:
        raise PermissionError(
            f"交接单 {handoff_code} 仅允许 {rule.from_role} -> {rule.to_role}，"
            f"拒绝 {fr} -> {tr}"
        )

    allowed_set = set(rule.allowed_fields)
    redacted_set = set(rule.redacted_fields)
    leak_pat = _ROLE_FORBIDDEN_TEXT_PATTERNS.get(tr)

    clean: dict[str, Any] = {}
    stripped: list[str] = []

    def _sanitize_scalar(field_key: str, val: Any) -> Any:
        if val is None or isinstance(val, (bool, int, float)):
            return val
        if isinstance(val, str):
            if leak_pat is not None and (
                leak_pat.search(val) or leak_pat.search(normalize_for_forbidden_scan(val))
            ):
                stripped.append(f"{field_key}:text_redacted")
                if leak_pat.search(val):
                    return leak_pat.sub("[按岗位红线已脱敏]", val)
                return "[按岗位红线已脱敏]"
            return val
        raise PermissionError(
            f"交接单 {handoff_code} 字段 {field_key} 严禁传入嵌套对象（防夹带敏感子键）"
        )

    for k, v in payload.items():
        if k in redacted_set or k not in allowed_set:
            stripped.append(k)
            continue
        if isinstance(v, list):
            clean[k] = [_sanitize_scalar(f"{k}[{i}]", elem) for i, elem in enumerate(v)]
        else:
            clean[k] = _sanitize_scalar(k, v)
    return clean, stripped
