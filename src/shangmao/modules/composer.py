"""WO-47 AI 对话组页 Harness 编排器（三段式零占连接 + 6 门禁自愈 + Fail-Closed 离线规则）。

核心铁律（09 号方案 V0.2 + Opus 5.5 R1 审计加固）：
1. 三段式防池耗尽：
   - Phase 1（短只读事务）：读 base_spec、本地脱敏、构建抽象目录与维度键后立即释放 DB 连接；
   - Phase 2（零 DB 连接）：在单次总截止时间（默认 30s）内调用 LLM 并以 in-memory G1–G4/G6
     编译自愈最多 2 轮；
   - Phase 3（新开短只读事务）：补跑 G5 数据就绪度校验与实时沙盒预览（或离线规则兜底）。
2. 出网零明文：仅发调用者合法抽象目录（不含 ready 覆盖度）、仅发 dim_key+target（不发
   ont_dimensions.name 与节点名）、editing_existing_spec 重映射 section/widget ID 为 s1/w1，
   脱敏后全量过 DataEgressGuard(EgressContext.LLM)。
3. 最小权限默认：LLM 建议的 scope/roles 为空或无交集时一律回退 private_owner，严禁自动扩权
   或自动置 pinned=True；离线规则仅从 audience 澄清回答判断受众，绝不把业务主题词误判为受众。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.cockpit_auth import BOSS_ADMIN_ROLES, ViewerContext
from shangmao.api.cockpit_queries import CockpitFilters
from shangmao.api.cockpit_schemas import ModuleDescriptor
from shangmao.config import config_directory
from shangmao.llm.gateway import GatewayError, LLMGateway
from shangmao.modules.catalog import DATASET_CATALOG, list_datasets_for_role
from shangmao.modules.compiler import (
    CompiledModulePlan,
    ModuleCompileError,
    catalog_metadata_for_role,
    compile_module_spec,
    execute_module_spec,
)
from shangmao.modules.sanitizer import (
    _BANK_RE,
    _ID_CARD_RE,
    _LANDLINE_RE,
    _PHONE_RE,
    SanitizationResult,
    SanitizerLoadError,
    sanitize_prompt_texts,
)
from shangmao.modules.spec import (
    _UNSAFE_TEXT_RE,
    MAX_WIDGETS_PER_MODULE,
    ModuleEnvelope,
    ModuleSpec,
    VisibilityScope,
)
from shangmao.remote_brain.client import _env_flag_enabled
from shangmao.security.egress import (
    DataEgressGuard,
    EgressContext,
    EgressPolicy,
    is_zero_egress_locked,
)
from shangmao.v2_runtime import V2RuntimeContext, load_v2_runtime_context

ComposeMode = Literal["compose", "clarify", "unsupported"]
ComposeEngine = Literal["llm_verified", "offline_rule_fallback"]

_MAX_REPAIR_ROUNDS = 2
_DEFAULT_LLM_DEADLINE_SECONDS = 30.0
_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


class ClarifyQuestionOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=32)
    question: str = Field(min_length=2, max_length=120)
    options: list[str] = Field(min_length=2, max_length=5)


class _LLMDecisionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: ComposeMode
    explanation: str = Field(default="", max_length=400)
    spec: dict[str, Any] | None = None
    suggested_visibility_scope: VisibilityScope = "private_owner"
    suggested_roles: list[str] | None = None
    questions: list[ClarifyQuestionOut] = Field(default_factory=list, max_length=2)


@dataclass
class PreparedComposeContext:
    """Phase 1（短只读事务）产出物：携带出网脱敏快照，完全脱离数据库会话。"""

    prompt: str
    clarifications: dict[str, str]
    base_spec: ModuleSpec | None
    prefer_offline: bool
    sanitization: SanitizationResult
    sanitizer_failed: bool = False
    sanitizer_error_notice: str = ""
    egress_blocked: bool = False
    egress_block_notice: str = ""
    catalog_compact: list[dict[str, Any]] = field(default_factory=list)
    dimensions: list[dict[str, str]] = field(default_factory=list)
    redacted_prompt: str = ""
    redacted_clar: dict[str, str] = field(default_factory=dict)
    redacted_base_spec_payload: dict[str, Any] | None = None
    sec_id_restore_map: dict[str, str] = field(default_factory=dict)
    wid_id_restore_map: dict[str, str] = field(default_factory=dict)


@dataclass
class LLMDraftResult:
    """Phase 2（零 DB 连接段）产出物：已过 G1–G4/G6 门禁或明确退回离线规则。"""

    use_offline_fallback: bool
    mode: ComposeMode = "compose"
    explanation: str = ""
    fallback_notice: str = ""
    spec: ModuleSpec | None = None
    suggested_visibility_scope: VisibilityScope = "private_owner"
    suggested_roles: list[str] = field(default_factory=list)
    questions: list[ClarifyQuestionOut] = field(default_factory=list)


@dataclass
class ComposeOutcome:
    mode: ComposeMode
    engine: ComposeEngine
    explanation: str
    sanitization: SanitizationResult
    spec: ModuleSpec | None = None
    envelope: ModuleEnvelope | None = None
    plan: CompiledModulePlan | None = None
    suggested_visibility_scope: VisibilityScope = "private_owner"
    suggested_roles: list[str] = field(default_factory=list)
    questions: list[ClarifyQuestionOut] = field(default_factory=list)
    suggested_datasets: list[dict[str, Any]] = field(default_factory=list)
    fallback_notice: str = ""


_STRICT_DENY_FIELDS: frozenset[str] = frozenset(
    {"unit_cost_cents", "phone", "bank_account", "id_number", "cost", "毛利一"}
)


def _strict_egress_guard() -> DataEgressGuard:
    """纵深防线：除字段剥离外，同时采用支持分隔符的手机号/座机/身份证/银行卡掩码。"""
    return DataEgressGuard(
        EgressPolicy(
            deny_fields=dict.fromkeys(EgressContext, _STRICT_DENY_FIELDS),
            mask_patterns=(_ID_CARD_RE, _BANK_RE, _PHONE_RE, _LANDLINE_RE),
        )
    )


def _load_generic_dimensions(session: Session, viewer: ViewerContext) -> list[dict[str, str]]:
    """只读加载抽象维度键与目标实体类型（严禁发送 ont_dimensions.name 与节点名给外部 LLM）。"""
    rows = session.execute(
        text(
            "SELECT dim_key, target_entity_type FROM ont_dimensions"
            " WHERE tenant_id = :t ORDER BY dim_key"
        ),
        {"t": viewer.tenant_id},
    ).all()
    return [{"dim_key": str(r[0]), "target": str(r[1])} for r in rows]


def _compact_catalog_for_llm(role: str) -> list[dict[str, Any]]:
    """为 LLM 构建纯静态抽象目录（仅含调用者合法数据集，不含 ready 覆盖度与任何事实行）。"""
    compact: list[dict[str, Any]] = []
    for ds in list_datasets_for_role(role):
        compact.append(
            {
                "dataset_id": ds.dataset_id,
                "title": ds.title,
                "group": ds.category_group,
                "desc": ds.description,
                "widgets": sorted(ds.supported_widgets),
                "default_widget": ds.default_widget,
                "params": list(ds.param_schema.model_fields.keys()),
                "allowed_roles": sorted(ds.allowed_roles),
            }
        )
    return compact


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    cleaned = _FENCE_RE.sub("", raw_text.strip()).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("模型未返回合法 JSON 对象")
    parsed = json.loads(cleaned[start : end + 1])
    if not isinstance(parsed, dict):
        raise ValueError("模型返回 JSON 根节点必须是对象")
    return parsed


def _build_system_prompt(
    catalog_compact: list[dict[str, Any]],
    dimensions: list[dict[str, str]],
    actor_role: str,
) -> str:
    return (
        "你是啄客AI经营驾驶舱的声明式模块编排器。你的唯一职责是把用户的经营看数诉求"
        "转换为严格符合 Schema 的 ModuleSpec JSON，绝不编写 SQL、代码或估算任何数字。\n"
        f"当前发起人岗位：{actor_role}。\n"
        "可选白名单数据集目录（只能从中选取 dataset_id、widgets 与 params）：\n"
        f"{json.dumps(catalog_compact, ensure_ascii=False)}\n"
        "可用业务维度键（仅维度键与目标实体类型，不含租户自定义名称或节点值）：\n"
        f"{json.dumps(dimensions, ensure_ascii=False)}\n"
        "硬规则：\n"
        "1. 只能输出一个合法 JSON 对象，禁止额外解释文字，字段仅限：\n"
        '   {"mode":"compose"|"clarify"|"unsupported","explanation":"大白话说明",'
        '"spec":{...}|null,"suggested_visibility_scope":"private_owner"|"role_shared",'
        '"suggested_roles":["boss",...]|null,'
        '"questions":[{"id":"q1","question":"...","options":["...","..."]}]}\n'
        "2. mode=compose 时，spec 必须严格符合：\n"
        '   {"schema_version":"1.0","title":"<=60字","subtitle":"<=140字",'
        '"icon":"layers|activity|trending-up|store|package|users|warehouse|'
        'truck|wallet|alert-triangle|bar-chart|pie-chart",'
        '"menu_group":"custom|boss_topic|ops_board|finance_board","pinned":false,'
        '"default_filters":{"preset":"default|7d|30d","enabled":["period","dim","category"]},'
        '"sections":[{"id":"s1","title":"分区名","widgets":[{"id":"w1","widget_type":"...",'
        '"title":"卡片名","dataset_id":"...","params":{},'
        '"layout":{"pc_cols":6或12,"mobile_priority":1..5,"mobile_default_rows":8}}]}]}\n'
        "3. 严禁在 spec 内出现 slug、visibility、allowed_roles 或任何未声明字段；"
        "单模块最多 8 个 widget；默认 pinned 必须为 false。\n"
        "4. 若用户需求过于笼统（例如只说“做个看板”且未指明关心门店/商品/库存/毛利），"
        "返回 mode=clarify 并给 1~2 个简短选择题（每个选项 <= 40 字）。\n"
        "5. 若用户要求修改生产 ERP、写数据库或目录中不存在的外部数据，返回 mode=unsupported。\n"
        "6. 保留输入中的脱敏占位符（如 ⟦C1⟧）不要臆造具体公司或人名。"
    )


def _restore_spec_ids_and_display(
    spec: ModuleSpec,
    sanitization: SanitizationResult,
    sec_id_map: dict[str, str],
    wid_id_map: dict[str, str],
) -> ModuleSpec:
    """仅在本地安全还原被重映射的原始分节/组件 ID 与非 PII 展示标题。"""
    used_sec: set[str] = set()
    used_wid: set[str] = set()
    new_sections = []
    for sec in spec.sections:
        restored_sid = sec_id_map.get(sec.id, sec.id)
        if restored_sid in used_sec:
            n = 1
            while f"sec_r{n}" in used_sec:
                n += 1
            restored_sid = f"sec_r{n}"
        used_sec.add(restored_sid)

        new_widgets = []
        for w in sec.widgets:
            restored_wid = wid_id_map.get(w.id, w.id)
            if restored_wid in used_wid:
                n = 1
                while f"w_r{n}" in used_wid:
                    n += 1
                restored_wid = f"w_r{n}"
            used_wid.add(restored_wid)
            new_widgets.append(
                w.model_copy(
                    update={
                        "id": restored_wid,
                        "title": sanitization.restore_safe_display(w.title)[:60],
                    }
                )
            )
        new_sections.append(
            sec.model_copy(
                update={
                    "id": restored_sid,
                    "title": sanitization.restore_safe_display(sec.title)[:60],
                    "widgets": new_widgets,
                }
            )
        )
    return spec.model_copy(
        update={
            "title": sanitization.restore_safe_display(spec.title)[:60],
            "subtitle": sanitization.restore_safe_display(spec.subtitle)[:140],
            "pinned": False,
            "sections": new_sections,
        }
    )


def _clamp_visibility_for_actor(
    viewer: ViewerContext,
    plan_roles: tuple[str, ...],
    suggested_scope: VisibilityScope,
    suggested_roles: list[str] | None,
) -> tuple[VisibilityScope, list[str]]:
    """最小权限裁决：非 boss/admin 或建议岗位为空/无交集时一律回退 private_owner。"""
    own_roles = [viewer.role] if viewer.role in plan_roles else []
    if viewer.role not in BOSS_ADMIN_ROLES or suggested_scope != "role_shared":
        return "private_owner", own_roles
    valid = [r for r in (suggested_roles or []) if r in plan_roles]
    if not valid:
        return "private_owner", own_roles
    # 去重保序
    dedup: list[str] = []
    for r in valid:
        if r not in dedup:
            dedup.append(r)
    return "role_shared", dedup


def _collect_base_spec_texts(base_spec: ModuleSpec) -> list[str]:
    texts = [base_spec.title, base_spec.subtitle]
    for sec in base_spec.sections:
        texts.append(sec.title)
        for w in sec.widgets:
            texts.append(w.title)
    return texts


def _build_redacted_base_spec(
    base_spec: ModuleSpec,
    redacted_slice: list[str],
) -> tuple[dict[str, Any], dict[str, str], dict[str, str]]:
    """构造脱敏版 editing_existing_spec，并把 section/widget id 重映射为 s1/w1 防止 ID 信道泄露。"""
    out = base_spec.model_dump(mode="json")
    sec_restore: dict[str, str] = {}
    wid_restore: dict[str, str] = {}
    idx = 0
    out["title"] = redacted_slice[idx]
    idx += 1
    out["subtitle"] = redacted_slice[idx]
    idx += 1
    wid_no = 0
    for sec_no, sec in enumerate(out.get("sections") or [], start=1):
        anon_sid = f"s{sec_no}"
        sec_restore[anon_sid] = str(sec["id"])
        sec["id"] = anon_sid
        sec["title"] = redacted_slice[idx]
        idx += 1
        for w in sec.get("widgets") or []:
            wid_no += 1
            anon_wid = f"w{wid_no}"
            wid_restore[anon_wid] = str(w["id"])
            w["id"] = anon_wid
            w["title"] = redacted_slice[idx]
            idx += 1
    return out, sec_restore, wid_restore


def _execute_preview_envelope(
    session: Session,
    viewer: ViewerContext,
    filters: CockpitFilters,
    plan: CompiledModulePlan,
    vscope: VisibilityScope,
    resolved_roles: list[str],
) -> ModuleEnvelope:
    preview_desc = ModuleDescriptor(
        module_id="preview-compose",
        slug="preview-compose",
        title=plan.spec.title,
        subtitle=plan.spec.subtitle,
        icon=plan.spec.icon,
        menu_group=plan.spec.menu_group,
        pinned=False,
        sort_order=0,
        visibility_scope=vscope,
        allowed_roles=resolved_roles,
        compiled_effective_roles=list(plan.compiled_effective_roles),
        status="draft",
        spec_version=1,
        created_by=viewer.user_id,
    )
    return execute_module_spec(
        session,
        viewer,
        filters,
        preview_desc,
        plan.spec,
        role_diff_notes=plan.role_diff_notes,
    )


# ── 确定性离线规则拼装引擎（无大模型 / 隐私 Fail-Closed 兜底，零网络出网）──

_UNSUPPORTED_HINTS = (
    "改价",
    "修改价格",
    "改erp",
    "写erp",
    "写回erp",
    "写回数据库",
    "修改数据库",
    "删订单",
    "删除订单",
    "发优惠券",
    "自动发货",
    "竞品份额",
    "天气",
)

# 否定/删除意图词 + 对应要移除并禁止重新加入的 widget_type / dataset_id
_NEGATE_VERBS = ("删掉", "删除", "去掉", "移除", "不要", "不需要", "取消")
_NEGATE_TARGETS: tuple[tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]], ...] = (
    (("热力", "热力图"), ("heatmap",), ("stores.daily_heatmap", "products.sku_heatmap")),
    (
        ("散点", "四象限", "象限"),
        ("scatter_quadrant",),
        ("stores.quadrant", "products.quadrant_matrix"),
    ),
    (("帕累托", "abc"), ("pareto",), ("products.pareto_abc",)),
    (("瀑布", "毛利", "利润"), ("waterfall",), ("finance.margin_waterfall",)),
    (("应收", "欠款", "账款"), (), ("finance.ar_top_balances",)),
    (("库存", "缺货", "临期"), (), ("stock.health_alerts", "stock.valuation_summary")),
    (("趋势", "走势", "日销"), ("bar_line",), ("sales.daily_trend",)),
    (("预警门店", "沉默", "流失"), (), ("stores.warning_list",)),
    (("复购", "超期"), (), ("stores.reorder_overdue",)),
    (("履约", "漏斗"), ("funnel_compare",), ("fulfillment.gap_funnel",)),
)

_KEYWORD_RULES: tuple[tuple[tuple[str, ...], str, str, str, dict[str, Any], int], ...] = (
    (
        ("总览", "销售", "净销", "业绩", "大盘", "生意", "经营", "日报", "周报"),
        "sales.kpi_summary",
        "kpi_strip",
        "核心销售与铺货指标",
        {},
        12,
    ),
    (
        ("趋势", "走势", "每日", "日销", "每天", "波动"),
        "sales.daily_trend",
        "bar_line",
        "每日销售与单量走势",
        {"limit": 30},
        6,
    ),
    (
        ("区域", "片区", "线路", "地区", "分布"),
        "sales.route_distribution",
        "hbar",
        "区域/线路净销排行",
        {"limit": 12},
        6,
    ),
    (
        ("沉默", "流失", "断单", "预警店", "预警门店", "客户流失", "重点客户"),
        "stores.warning_list",
        "data_table",
        "沉默与流失预警门店清单",
        {"limit": 20},
        6,
    ),
    (
        ("复购", "超期", "未订", "断货店"),
        "stores.reorder_overdue",
        "data_table",
        "门店×商品复购超期预警",
        {"limit": 20},
        6,
    ),
    (
        ("生命周期", "新开", "活跃店", "活跃门店", "客户结构"),
        "stores.lifecycle_summary",
        "donut",
        "终端门店活跃与预警构成",
        {},
        6,
    ),
    (
        ("四象限", "门店分层", "高低频", "重点门店", "大客户"),
        "stores.quadrant",
        "scatter_quadrant",
        "终端门店四象限分层",
        {"limit": 50},
        6,
    ),
    (
        ("热力", "14日", "日销热力"),
        "stores.daily_heatmap",
        "heatmap",
        "近 14 日线路/门店日销热力",
        {"limit": 12},
        12,
    ),
    (
        ("热销", "帕累托", "abc", "大单品", "爆品", "商品排行", "品名"),
        "products.pareto_abc",
        "pareto",
        "热销商品帕累托 ABC 贡献",
        {"limit": 15},
        6,
    ),
    (
        ("铺货", "动销", "商品矩阵", "滞销", "品效"),
        "products.quadrant_matrix",
        "scatter_quadrant",
        "商品矩阵（占比×铺货率）",
        {"limit": 50},
        6,
    ),
    (
        ("业务员", "开单人", "人效", "团队", "销售排行", "员工业绩"),
        "team.order_taker_ranking",
        "hbar",
        "业务员/开单人业绩排行",
        {"limit": 15},
        6,
    ),
    (
        ("库存", "缺货", "临期", "积压", "周转", "清库", "补货"),
        "stock.health_alerts",
        "data_table",
        "库存缺货/积压/临期预警",
        {"limit": 30, "status_filter": "alerts_only"},
        12,
    ),
    (
        ("估值", "占资", "库存金额", "采购额", "进价"),
        "stock.valuation_summary",
        "kpi_strip",
        "仓存估值与采购金额",
        {},
        12,
    ),
    (
        ("毛利", "利润", "损益", "瀑布", "财务", "成本"),
        "finance.margin_waterfall",
        "waterfall",
        "净销到毛利损益瀑布桥",
        {},
        6,
    ),
    (
        ("应收", "欠款", "账款", "回款", "催款"),
        "finance.ar_top_balances",
        "hbar",
        "客户应收余额 Top 20",
        {"limit": 20},
        6,
    ),
    (
        ("盈亏", "盘盈", "盘亏", "盘点", "库存调整", "移动流水"),
        "fulfillment.inventory_moves",
        "data_table",
        "库存盈亏与移动流水明细",
        {"limit": 20},
        12,
    ),
    (
        ("费用", "费销比", "回单", "银行入账", "报销"),
        "expenses.fee_and_bank_summary",
        "kpi_strip",
        "ERP 费用与银行入账回单总览",
        {},
        12,
    ),
    (
        ("履约", "发货", "签收", "短缺", "出库", "配送", "漏斗"),
        "fulfillment.gap_funnel",
        "funnel_compare",
        "订/发/签/净发履约漏斗",
        {},
        6,
    ),
)


_NEGATE_KEYWORD_MAP: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    kw: (wtypes, ds_ids)
    for targets, wtypes, ds_ids in _NEGATE_TARGETS
    for kw in targets
}
_NEGATE_KW_ALT = "|".join(
    re.escape(kw) for kw in sorted(_NEGATE_KEYWORD_MAP, key=len, reverse=True)
)
_NEGATE_VERB_ALT = "|".join(
    re.escape(v) for v in sorted(_NEGATE_VERBS, key=len, reverse=True)
)
_NEGATE_KW_SINGLE_RE = re.compile(_NEGATE_KW_ALT)
_NEGATE_KW_LIST_PAT = (
    rf"(?:{_NEGATE_KW_ALT})(?:图|表|卡|模块|组件)?"
    rf"(?:\s*(?:[、和与及/]\s*)?(?:{_NEGATE_KW_ALT})(?:图|表|卡|模块|组件)?)*"
)
_DOUBLE_NEGATE_RE = re.compile(
    r"(?:不要|别|不用|无需|不必)\s*(?:去掉|删掉|删除|移除|去除|隐藏|关闭|取消)"
)
_NEGATE_BA_SPAN_RE = re.compile(
    rf"把\s*(?:那个|这个)?\s*({_NEGATE_KW_LIST_PAT})\s*(?:都|也|先)?\s*(?:{_NEGATE_VERB_ALT})(?:了|掉)?"
)
_NEGATE_PREFIX_SPAN_RE = re.compile(
    rf"(?:{_NEGATE_VERB_ALT})(?:掉|了)?(?:[看加放的用]|展示|显示|保留|那个|这个){{0,2}}({_NEGATE_KW_LIST_PAT})"
)
_NEGATE_SUFFIX_SPAN_RE = re.compile(
    rf"({_NEGATE_KW_LIST_PAT})\s*(?:都|也|先)?\s*(?:{_NEGATE_VERB_ALT})(?:了|掉)?"
)


def _split_exclusions_and_positive_text(lower_text: str) -> tuple[set[str], set[str], str]:
    """精准剥离否定短语跨度（先消解双重否定并保留同行正向保留诉求），避免误删共句指标。"""
    excluded_wtypes: set[str] = set()
    excluded_ds: set[str] = set()

    def _consume_span(mm: re.Match[str]) -> str:
        for kw_match in _NEGATE_KW_SINGLE_RE.finditer(mm.group(1)):
            wtypes, ds_ids = _NEGATE_KEYWORD_MAP[kw_match.group(0)]
            excluded_wtypes.update(wtypes)
            excluded_ds.update(ds_ids)
        return " "

    normalized = _DOUBLE_NEGATE_RE.sub("保留", lower_text)
    remaining = _NEGATE_BA_SPAN_RE.sub(_consume_span, normalized)
    remaining = _NEGATE_PREFIX_SPAN_RE.sub(_consume_span, remaining)
    remaining = _NEGATE_SUFFIX_SPAN_RE.sub(_consume_span, remaining)
    return excluded_wtypes, excluded_ds, re.sub(r"\s+", " ", remaining).strip()


def _extract_exclusions(lower_text: str) -> tuple[set[str], set[str]]:
    """解析用户的删除/不要意图，兼容动宾与宾动中文表达。"""
    excluded_wtypes, excluded_ds, _ = _split_exclusions_and_positive_text(lower_text)
    return excluded_wtypes, excluded_ds


def _next_widget_id(used_ids: set[str]) -> str:
    n = 1
    while f"w_ai_{n}" in used_ids:
        n += 1
    wid = f"w_ai_{n}"
    used_ids.add(wid)
    return wid


def _derive_offline_title(prompt: str, matched_ids: list[str]) -> str:
    quoted = re.search(r"[《「\"']([^》」\"']{2,24})[》」\"']", prompt)
    if quoted:
        cand = _UNSAFE_TEXT_RE.sub("", quoted.group(1)).strip()
        if len(cand) >= 2 and not _UNSAFE_TEXT_RE.search(cand):
            return cand[:60]
    if any(i.startswith("finance.") for i in matched_ids) and any(
        i.startswith("stores.") for i in matched_ids
    ):
        return "重点门店流失与毛利预警"
    if any(i.startswith("finance.") for i in matched_ids):
        return "财务毛利与应收盯盘"
    if any(i.startswith("stock.") for i in matched_ids):
        return "库存缺货临期与健康盯盘"
    if any(i.startswith("products.") for i in matched_ids):
        return "热销商品与铺货动销专题"
    if any(i.startswith("stores.") for i in matched_ids):
        return "重点门店预警与活跃巡检"
    if any(i.startswith("team.") for i in matched_ids):
        return "团队开单业绩排行专题"
    if any(i.startswith("fulfillment.") for i in matched_ids):
        return "仓配履约与发货差异盯盘"
    return "经营核心指标自定义专题"


def _compose_offline_fallback(
    session: Session,
    viewer: ViewerContext,
    filters: CockpitFilters,
    prompt: str,
    clarifications: dict[str, str],
    base_spec: ModuleSpec | None,
    sanitization: SanitizationResult,
    fallback_notice: str,
) -> ComposeOutcome:
    combined = " ".join([prompt, *clarifications.values()]).strip()
    lower = combined.lower()

    if any(tok in lower for tok in _UNSUPPORTED_HINTS):
        return ComposeOutcome(
            mode="unsupported",
            engine="offline_rule_fallback",
            explanation=(
                "当前诉求涉及直接修改生产 ERP、外部数据或非白名单写操作，不在安全基座允许范围内。"
                "你可以改用下方已核对的只读经营积木搭建盯盘模块。"
            ),
            sanitization=sanitization,
            suggested_datasets=catalog_metadata_for_role(
                viewer.role, session=session, viewer=viewer
            )[:6],
            fallback_notice=fallback_notice,
        )

    allowed_ids = {ds.dataset_id for ds in list_datasets_for_role(viewer.role)}
    excluded_wtypes, excluded_ds, positive_lower = _split_exclusions_and_positive_text(lower)

    sections_data: list[dict[str, Any]] = []
    seen_ds: set[str] = set()
    used_ids: set[str] = set()
    total_widgets = 0

    # 编辑已有模块时：保留原多分节结构、标题、副标题与筛选配置，仅剔除用户明确要求删掉的组件
    if base_spec is not None:
        for sec in base_spec.sections:
            kept: list[dict[str, Any]] = []
            for w in sec.widgets:
                if w.widget_type in excluded_wtypes or w.dataset_id in excluded_ds:
                    continue
                kept.append(w.model_dump(mode="json"))
                seen_ds.add(w.dataset_id)
                used_ids.add(w.id)
                total_widgets += 1
            if kept:
                sections_data.append({"id": sec.id, "title": sec.title, "widgets": kept})

    denied_mentions: list[str] = []
    added_widgets: list[dict[str, Any]] = []
    cap_hit = False
    for keywords, ds_id, wtype, wtitle, params, pc_cols in _KEYWORD_RULES:
        if ds_id in excluded_ds or wtype in excluded_wtypes:
            continue
        if any(k in positive_lower for k in keywords):
            if ds_id not in allowed_ids:
                denied_mentions.append(DATASET_CATALOG[ds_id].title)
                continue
            if ds_id in seen_ds:
                continue
            if total_widgets >= MAX_WIDGETS_PER_MODULE:
                cap_hit = True
                break
            seen_ds.add(ds_id)
            total_widgets += 1
            added_widgets.append(
                {
                    "id": _next_widget_id(used_ids),
                    "widget_type": wtype,
                    "title": wtitle,
                    "dataset_id": ds_id,
                    "params": params,
                    "layout": {
                        "pc_cols": pc_cols,
                        "mobile_priority": min(5, total_widgets),
                        "mobile_default_rows": 8,
                    },
                }
            )

    if added_widgets:
        if sections_data:
            sections_data[-1]["widgets"].extend(added_widgets)
        else:
            sections_data.append(
                {
                    "id": "sec_main",
                    "title": "自动组合经营视图",
                    "widgets": added_widgets,
                }
            )

    # 若用户请求的全部是当前岗位无权访问的敏感指标 -> 明确告知权限边界
    if total_widgets == 0 and denied_mentions:
        return ComposeOutcome(
            mode="unsupported",
            engine="offline_rule_fallback",
            explanation=(
                f"当前岗位（{viewer.role}）无权选用「{'、'.join(denied_mentions[:3])}」等受限数据。"
                "已按安全红线自动拦截，请选择本岗位权限内的经营模块。"
            ),
            sanitization=sanitization,
            suggested_datasets=catalog_metadata_for_role(
                viewer.role, session=session, viewer=viewer
            )[:6],
            fallback_notice=fallback_notice,
        )

    if total_widgets == 0 and base_spec is not None and (excluded_wtypes or excluded_ds):
        return ComposeOutcome(
            mode="unsupported",
            engine="offline_rule_fallback",
            explanation=(
                "每个模块至少需保留 1 张数据卡片，无法把现有卡片全部移除；"
                "请至少保留 1 张卡片或同时补充新指标。"
            ),
            sanitization=sanitization,
            suggested_datasets=catalog_metadata_for_role(
                viewer.role, session=session, viewer=viewer
            )[:6],
            fallback_notice=fallback_notice,
        )

    # 若没有任何明确经营主题且未提供澄清答案 -> 主动反问 2 个极简选择题，不瞎猜
    if total_widgets == 0:
        focus_opts = ["沉默流失与复购预警门店", "热销商品 ABC 与动销铺货", "库存缺货/临期预警"]
        if viewer.role in {"boss", "finance", "admin"}:
            focus_opts.append("财务毛利瀑布与应收余额")
        return ComposeOutcome(
            mode="clarify",
            engine="offline_rule_fallback",
            explanation="你的描述比较宽泛，为了不瞎猜口径，请先勾 1~2 项确认你最想盯什么：",
            sanitization=sanitization,
            questions=[
                ClarifyQuestionOut(
                    id="focus",
                    question="这个新菜单最核心想盯哪块经营问题？",
                    options=focus_opts,
                ),
                ClarifyQuestionOut(
                    id="audience",
                    question="这个模块准备给谁看？",
                    options=["仅自己看", "老板和财务看", "管理层和运营一起看"],
                ),
            ],
            fallback_notice=fallback_notice,
        )

    # 最小权限：离线受众仅从 clarifications["audience"] 明确选择读取，不再误扫业务主题词
    suggested_scope: VisibilityScope = "private_owner"
    suggested_roles: list[str] = [viewer.role]
    audience_ans = str(clarifications.get("audience") or "").strip()
    if viewer.role in BOSS_ADMIN_ROLES and audience_ans:
        if any(k in audience_ans for k in ("老板和财务", "财务看", "仅财务")):
            suggested_scope = "role_shared"
            suggested_roles = ["boss", "finance"]
        elif any(k in audience_ans for k in ("管理层", "运营")):
            suggested_scope = "role_shared"
            suggested_roles = ["boss", "finance", "ops"]
        elif any(k in audience_ans for k in ("全员", "共享")):
            suggested_scope = "role_shared"
            suggested_roles = ["boss", "finance", "scm", "ops"]

    all_ds_ids = [w["dataset_id"] for sec in sections_data for w in sec["widgets"]]
    has_quoted_title = bool(re.search(r"[《「\"']([^》」\"']{2,24})[》」\"']", prompt))
    title = (
        base_spec.title
        if base_spec is not None and not has_quoted_title
        else _derive_offline_title(prompt, all_ds_ids)
    )
    subtitle = (
        base_spec.subtitle
        if base_spec is not None
        else f"按诉求自动匹配 {total_widgets} 块可信数据积木，数值与主驾驶舱 0.00 一致"
    )
    default_filters = (
        base_spec.default_filters.model_dump(mode="json")
        if base_spec is not None
        else {"preset": "30d", "enabled": ["period", "dim", "category"]}
    )
    menu_group = (
        base_spec.menu_group
        if base_spec is not None
        else (
            "finance_board"
            if any(i.startswith("finance.") for i in all_ds_ids)
            else ("boss_topic" if viewer.role in BOSS_ADMIN_ROLES else "custom")
        )
    )

    raw_spec: dict[str, Any] = {
        "schema_version": "1.0",
        "title": title[:60],
        "subtitle": subtitle[:140],
        "icon": base_spec.icon if base_spec is not None else "activity",
        "menu_group": menu_group,
        "pinned": False,
        "default_filters": default_filters,
        "sections": sections_data,
    }

    base_plan = compile_module_spec(
        raw_spec,
        actor_role=viewer.role,
        visibility_scope="private_owner",
        session=session,
        viewer=viewer,
    )
    vscope, resolved_roles = _clamp_visibility_for_actor(
        viewer, base_plan.compiled_effective_roles, suggested_scope, suggested_roles
    )
    final_plan = compile_module_spec(
        base_plan.spec,
        actor_role=viewer.role,
        visibility_scope=vscope,
        requested_roles=resolved_roles if vscope == "role_shared" else None,
        session=session,
        viewer=viewer,
    )
    envelope = _execute_preview_envelope(
        session, viewer, filters, final_plan, vscope, list(final_plan.resolved_allowed_roles)
    )
    picked_names = "、".join(w.title for _s, w in final_plan.spec.all_widgets())
    notes: list[str] = []
    if denied_mentions:
        notes.append(f"已自动忽略当前岗位无权的指标：{'、'.join(denied_mentions[:2])}")
    if cap_hit:
        notes.append(f"已达单模块最多 {MAX_WIDGETS_PER_MODULE} 张卡片上限，超出部分未再添加")
    extra_note = f"（{'；'.join(notes)}）" if notes else ""
    return ComposeOutcome(
        mode="compose",
        engine="offline_rule_fallback",
        explanation=f"已为你组合「{final_plan.spec.title}」，包含：{picked_names}。{extra_note}",
        sanitization=sanitization,
        spec=final_plan.spec,
        envelope=envelope,
        plan=final_plan,
        suggested_visibility_scope=vscope,
        suggested_roles=list(final_plan.resolved_allowed_roles),
        fallback_notice=fallback_notice,
    )


# ── Phase 1 / Phase 2 / Phase 3 三段式编排（严禁在 LLM 网络往返期间持有 DB 连接）──


_TENANT_DIR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_LOCK_FILENAME = "effective_config.lock.yaml"


def _resolve_zero_egress_policy(
    tenant_id: str,
    *,
    config_dir: Path | None = None,
    v2_runtime: V2RuntimeContext | None = None,
) -> tuple[bool, str]:
    """Fail-Closed 核查零外传策略：中央门禁 + 租户 V2 锁纯本地/校验异常时一律禁出网。"""
    locked, reason = is_zero_egress_locked(tenant_id, config_dir)
    if locked:
        if "SMB_ZERO_EGRESS" in reason:
            return (
                True,
                "已启用全局零外传开关（SMB_ZERO_EGRESS=1），"
                "拒绝调用外部大模型，已自动切换本地零出网规则模式。",
            )
        if "pure_on_premise_template_only" in reason:
            return (
                True,
                "当前租户策略锁定为纯本地零出网模式（pure_on_premise_template_only），"
                "已拒绝外部大模型调用并切换本地规则模式。",
            )
        return (
            True,
            f"租户 V2 参数锁文件校验失败，已按零外传 Fail-Closed 策略拒绝调用外部大模型，"
            f"已切换本地规则模式（原因：{reason}）。",
        )
    if v2_runtime is not None:
        if v2_runtime.is_pure_on_premise:
            return (
                True,
                "当前租户策略锁定为纯本地零出网模式（pure_on_premise_template_only），"
                "已拒绝外部大模型调用并切换本地规则模式。",
            )
        return False, ""

    root = config_directory(config_dir)
    candidates: list[Path] = []
    if _TENANT_DIR_RE.fullmatch(tenant_id):
        candidates.append(root / tenant_id)
        candidates.append(root / "tenants" / tenant_id)
        candidates.append(root / "customers" / tenant_id)
    candidates.append(root)

    lock_dir: Path | None = None
    for cand in candidates:
        lock_file = cand / _LOCK_FILENAME
        if lock_file.exists() or lock_file.is_symlink():
            lock_dir = cand
            break
    if lock_dir is None:
        return False, ""

    try:
        rt = load_v2_runtime_context(
            lock_dir, allowed_root=root, expected_tenant_id=tenant_id
        )
    except (ValueError, TypeError, OSError, yaml.YAMLError):
        return (
            True,
            "租户 V2 参数锁文件校验失败，按零外传 Fail-Closed 策略拒绝调用外部大模型，"
            "已切换本地规则模式。",
        )
    if rt is not None and rt.is_pure_on_premise:
        return (
            True,
            "当前租户策略锁定为纯本地零出网模式（pure_on_premise_template_only），"
            "已拒绝外部大模型调用并切换本地规则模式。",
        )
    return False, ""


def prepare_compose_context(
    session: Session,
    viewer: ViewerContext,
    *,
    prompt: str,
    clarifications: dict[str, str] | None = None,
    base_spec: ModuleSpec | None = None,
    prefer_offline: bool = False,
    config_dir: Path | None = None,
    v2_runtime: V2RuntimeContext | None = None,
) -> PreparedComposeContext:
    """Phase 1（短只读事务）：本地 Fail-Closed 脱敏、零外传核查并提取抽象目录。"""
    egress_blocked, egress_block_notice = _resolve_zero_egress_policy(
        viewer.tenant_id, config_dir=config_dir, v2_runtime=v2_runtime
    )
    if viewer.role == "sales" and not egress_blocked:
        # Z-P2-10：业务员视角因 RLS 无供应商/员工全量词源，强制本地零出网，杜绝未脱敏词外发
        egress_blocked = True
        egress_block_notice = (
            "业务员岗位强制使用本地零出网规则模式，已自动阻断外部大模型调用。"
        )
    clar_map = dict(clarifications or {})
    texts_to_sanitize = [prompt]
    clar_keys = sorted(clar_map.keys())
    for k in clar_keys:
        texts_to_sanitize.append(str(k))
        texts_to_sanitize.append(str(clar_map[k]))
    base_start_idx = len(texts_to_sanitize)
    if base_spec is not None:
        texts_to_sanitize.extend(_collect_base_spec_texts(base_spec))

    try:
        redacted_texts, sanitization = sanitize_prompt_texts(session, viewer, texts_to_sanitize)
    except SanitizerLoadError as exc:
        return PreparedComposeContext(
            prompt=prompt,
            clarifications=clar_map,
            base_spec=base_spec,
            prefer_offline=prefer_offline,
            sanitization=SanitizationResult(redacted_text=""),
            sanitizer_failed=True,
            sanitizer_error_notice=f"{exc}；已自动切换至零出网本地规则拼装模式。",
            egress_blocked=egress_blocked,
            egress_block_notice=egress_block_notice,
        )

    redacted_prompt = redacted_texts[0]
    redacted_clar = {
        redacted_texts[1 + 2 * i]: redacted_texts[2 + 2 * i]
        for i in range(len(clar_keys))
    }
    redacted_base_payload: dict[str, Any] | None = None
    sec_restore: dict[str, str] = {}
    wid_restore: dict[str, str] = {}
    if base_spec is not None:
        redacted_base_payload, sec_restore, wid_restore = _build_redacted_base_spec(
            base_spec, redacted_texts[base_start_idx:]
        )

    guard = _strict_egress_guard()
    catalog_compact = guard.filter(
        {"catalog": _compact_catalog_for_llm(viewer.role)}, EgressContext.LLM
    ).payload["catalog"]
    dimensions = guard.filter(
        {"dimensions": _load_generic_dimensions(session, viewer)}, EgressContext.LLM
    ).payload["dimensions"]

    return PreparedComposeContext(
        prompt=prompt,
        clarifications=clar_map,
        base_spec=base_spec,
        prefer_offline=prefer_offline,
        sanitization=sanitization,
        egress_blocked=egress_blocked,
        egress_block_notice=egress_block_notice,
        catalog_compact=catalog_compact,
        dimensions=dimensions,
        redacted_prompt=redacted_prompt,
        redacted_clar=redacted_clar,
        redacted_base_spec_payload=redacted_base_payload,
        sec_id_restore_map=sec_restore,
        wid_id_restore_map=wid_restore,
    )


def run_compose_llm_no_db(
    ctx: PreparedComposeContext,
    viewer: ViewerContext,
    *,
    gateway: LLMGateway | None = None,
    deadline_seconds: float = _DEFAULT_LLM_DEADLINE_SECONDS,
) -> LLMDraftResult:
    """Phase 2（零 DB 连接）：总截止时间保护下调用 LLM，并以内存版 G1–G4/G6 门禁自愈最多 2 轮。"""
    if viewer.role == "sales":
        return LLMDraftResult(
            use_offline_fallback=True,
            fallback_notice="业务员岗位强制使用本地零出网规则模式，已自动阻断外部大模型调用。",
        )
    if ctx.egress_blocked:
        return LLMDraftResult(
            use_offline_fallback=True,
            fallback_notice=ctx.egress_block_notice
            or "当前租户策略禁止外部大模型出网，已切换本地零出网规则模式。",
        )
    if _env_flag_enabled("SMB_ZERO_EGRESS"):
        return LLMDraftResult(
            use_offline_fallback=True,
            fallback_notice="已启用全局零外传开关（SMB_ZERO_EGRESS=1），已切换本地零出网规则模式。",
        )
    if ctx.sanitizer_failed:
        return LLMDraftResult(
            use_offline_fallback=True,
            fallback_notice=ctx.sanitizer_error_notice,
        )
    if ctx.prefer_offline:
        return LLMDraftResult(
            use_offline_fallback=True,
            fallback_notice="已按你的选择使用本地零出网规则模式生成草案。",
        )

    active_gw = gateway
    if active_gw is None:
        try:
            active_gw = LLMGateway.from_settings()
        except GatewayError:
            return LLMDraftResult(
                use_offline_fallback=True,
                fallback_notice=(
                    "当前未配置大模型网关（SMB_LLM_BASE_URL），"
                    "已自动使用本地零出网规则模式生成预览。"
                ),
            )

    guard = _strict_egress_guard()
    sys_prompt = _build_system_prompt(ctx.catalog_compact, ctx.dimensions, viewer.role)
    user_payload: dict[str, Any] = {"user_request": ctx.redacted_prompt}
    if ctx.redacted_clar:
        user_payload["clarifications"] = ctx.redacted_clar
    if ctx.redacted_base_spec_payload is not None:
        user_payload["editing_existing_spec"] = ctx.redacted_base_spec_payload
    egress_checked = guard.filter(user_payload, EgressContext.LLM).payload

    messages: list[dict[str, str]] = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": json.dumps(egress_checked, ensure_ascii=False)},
    ]

    deadline = time.monotonic() + max(5.0, float(deadline_seconds))
    last_err = ""
    for attempt in range(_MAX_REPAIR_ROUNDS + 1):
        remaining = deadline - time.monotonic()
        if remaining < 2.0:
            last_err = "大模型编排超过总时长预算"
            break
        try:
            raw_reply = active_gw.chat(
                messages,
                temperature=0.0,
                timeout_seconds=min(15.0, remaining),
            )
            parsed = _extract_json_object(raw_reply)
            decision = _LLMDecisionPayload.model_validate(parsed)
        except (GatewayError, ValueError, ValidationError) as exc:
            last_err = str(exc)
            if isinstance(exc, GatewayError) or attempt >= _MAX_REPAIR_ROUNDS:
                break
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"上次输出格式不合法（{last_err}），请只输出符合要求的一个纯 JSON 对象。"
                    ),
                }
            )
            continue

        if decision.mode == "clarify" and decision.questions:
            # 服务端把澄清键强制规范为 q1/q2 并限制选项长度 <= 60，保证往返绝不 422
            restored_qs = [
                ClarifyQuestionOut(
                    id=f"q{idx}",
                    question=ctx.sanitization.restore_safe_display(q.question)[:120],
                    options=[
                        ctx.sanitization.restore_safe_display(opt)[:60] for opt in q.options[:5]
                    ],
                )
                for idx, q in enumerate(decision.questions[:2], start=1)
            ]
            return LLMDraftResult(
                use_offline_fallback=False,
                mode="clarify",
                explanation=ctx.sanitization.restore_safe_display(
                    decision.explanation or "请确认以下口径，确认后立即为你生成预览："
                ),
                questions=restored_qs,
            )

        if decision.mode == "unsupported":
            return LLMDraftResult(
                use_offline_fallback=False,
                mode="unsupported",
                explanation=ctx.sanitization.restore_safe_display(
                    decision.explanation or "当前白名单数据基座暂不支持该需求。"
                ),
            )

        if decision.mode != "compose" or not decision.spec:
            last_err = "mode=compose 时必须提供非空 spec"
            if attempt >= _MAX_REPAIR_ROUNDS:
                break
            messages.append(
                {"role": "user", "content": f"校验失败：{last_err}，请修正后重新输出 JSON。"}
            )
            continue

        # 内存版 G1–G4/G6 门禁校验（零 DB 连接）
        try:
            base_plan = compile_module_spec(
                decision.spec,
                actor_role=viewer.role,
                visibility_scope="private_owner",
                session=None,
                viewer=None,
            )
        except ModuleCompileError as exc:
            last_err = str(exc)
            if attempt >= _MAX_REPAIR_ROUNDS:
                break
            messages.append(
                {
                    "role": "assistant",
                    "content": json.dumps(parsed, ensure_ascii=False),
                }
            )
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "候选 spec 未通过 6 道安全编译门禁，"
                        f"请仅修改违规项并重新输出 JSON：{last_err}"
                    ),
                }
            )
            continue

        restored_spec = _restore_spec_ids_and_display(
            base_plan.spec,
            ctx.sanitization,
            ctx.sec_id_restore_map,
            ctx.wid_id_restore_map,
        )
        vscope, resolved_roles = _clamp_visibility_for_actor(
            viewer,
            base_plan.compiled_effective_roles,
            decision.suggested_visibility_scope,
            decision.suggested_roles,
        )
        # 若还原后的实体名含禁用脚本字符则安全回退到已脱敏标题
        try:
            checked_spec = compile_module_spec(
                restored_spec,
                actor_role=viewer.role,
                visibility_scope=vscope,
                requested_roles=resolved_roles if vscope == "role_shared" else None,
                session=None,
                viewer=None,
            ).spec
            fallback_note = ""
        except ModuleCompileError:
            checked_spec = base_plan.spec.model_copy(update={"pinned": False})
            fallback_note = "部分实体名称含受限字符，标题已安全保留脱敏占位符，可在上架前手工改名。"

        return LLMDraftResult(
            use_offline_fallback=False,
            mode="compose",
            explanation=ctx.sanitization.restore_safe_display(
                decision.explanation or f"已为你生成「{checked_spec.title}」预览。"
            ),
            fallback_notice=fallback_note,
            spec=checked_spec,
            suggested_visibility_scope=vscope,
            suggested_roles=resolved_roles,
        )

    return LLMDraftResult(
        use_offline_fallback=True,
        fallback_notice=(
            f"大模型编排未通过安全校验或网关不可用（{last_err[:80]}），"
            "已自动降级为本地规则草案。"
        ),
    )


def finalize_compose_preview(
    session: Session,
    viewer: ViewerContext,
    filters: CockpitFilters,
    ctx: PreparedComposeContext,
    draft: LLMDraftResult,
) -> ComposeOutcome:
    """Phase 3（新开短只读事务）：补全 G5 数据就绪度校验并执行实时沙盒预览或离线兜底。"""
    if draft.use_offline_fallback:
        return _compose_offline_fallback(
            session,
            viewer,
            filters,
            ctx.prompt,
            ctx.clarifications,
            ctx.base_spec,
            ctx.sanitization,
            fallback_notice=draft.fallback_notice,
        )

    if draft.mode == "clarify":
        return ComposeOutcome(
            mode="clarify",
            engine="llm_verified",
            explanation=draft.explanation,
            sanitization=ctx.sanitization,
            questions=draft.questions,
            fallback_notice=draft.fallback_notice,
        )

    if draft.mode == "unsupported" or draft.spec is None:
        return ComposeOutcome(
            mode="unsupported",
            engine="llm_verified",
            explanation=draft.explanation,
            sanitization=ctx.sanitization,
            suggested_datasets=catalog_metadata_for_role(
                viewer.role, session=session, viewer=viewer
            )[:6],
            fallback_notice=draft.fallback_notice,
        )

    final_plan = compile_module_spec(
        draft.spec,
        actor_role=viewer.role,
        visibility_scope=draft.suggested_visibility_scope,
        requested_roles=(
            draft.suggested_roles if draft.suggested_visibility_scope == "role_shared" else None
        ),
        session=session,
        viewer=viewer,
    )
    envelope = _execute_preview_envelope(
        session,
        viewer,
        filters,
        final_plan,
        draft.suggested_visibility_scope,
        list(final_plan.resolved_allowed_roles),
    )
    return ComposeOutcome(
        mode="compose",
        engine="llm_verified",
        explanation=draft.explanation,
        sanitization=ctx.sanitization,
        spec=final_plan.spec,
        envelope=envelope,
        plan=final_plan,
        suggested_visibility_scope=draft.suggested_visibility_scope,
        suggested_roles=list(final_plan.resolved_allowed_roles),
        fallback_notice=draft.fallback_notice,
    )


def compose_module_from_prompt(
    session: Session,
    viewer: ViewerContext,
    filters: CockpitFilters,
    *,
    prompt: str,
    clarifications: dict[str, str] | None = None,
    base_spec: ModuleSpec | None = None,
    gateway: LLMGateway | None = None,
    prefer_offline: bool = False,
    config_dir: Path | None = None,
    v2_runtime: V2RuntimeContext | None = None,
) -> ComposeOutcome:
    """兼容直调入口（HTTP 路由请优先分三段调用以在 LLM 期间彻底释放 DB 连接）。"""
    ctx = prepare_compose_context(
        session,
        viewer,
        prompt=prompt,
        clarifications=clarifications,
        base_spec=base_spec,
        prefer_offline=prefer_offline,
        config_dir=config_dir,
        v2_runtime=v2_runtime,
    )
    draft = run_compose_llm_no_db(ctx, viewer, gateway=gateway)
    return finalize_compose_preview(session, viewer, filters, ctx, draft)
