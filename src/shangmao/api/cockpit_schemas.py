"""驾驶舱工作台强类型响应与请求模型（WO-28）。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)


class DisclosureOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cutoff_at: str
    caliber_note: str
    quarantine_pending_rows: int | None = None
    quarantine_pending_amount_cents: int | None = None
    unbound_dimension_rows: int = 0
    missing_expiry_rows: int = 0
    note: str = ""
    _hide_quarantine: bool = PrivateAttr(default=False)

    @model_serializer(mode="wrap")
    def _omit_null_quarantine(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if self._hide_quarantine:
            data.pop("quarantine_pending_rows", None)
            data.pop("quarantine_pending_amount_cents", None)
        return data


class AvailabilityBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["ready", "partial", "locked"]
    missing_tables: list[str] = Field(default_factory=list)
    missing_dimensions: list[str] = Field(default_factory=list)
    unlock_hint: str = ""


class CockpitMeta(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tenant_source: Literal["演示数据", "企业数据"]
    role: str
    user_id: str
    period_start: str
    period_end: str
    as_of_date: str
    dim_key: str | None = None
    dim_node: str | None = None
    dimension_as_of: Literal["event_date", "current"] = "event_date"
    warehouse: str | None = None
    sku: str | None = None
    category: str | None = None


class TabDescriptor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    title: str
    stage: Literal["L1", "L2", "L3"]
    status: Literal["ready", "partial", "locked"]
    badge_count: int = 0
    badge_level: Literal["none", "info", "warn", "danger"] = "none"


class DimensionNodeOption(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    name: str


class DimensionOption(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dim_key: str
    name: str
    target_entity_type: str
    nodes: list[DimensionNodeOption] = Field(default_factory=list)


class SkuOption(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sku: str
    name: str
    base_category: str


class FilterOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default_period_start: str
    default_period_end: str
    default_as_of_date: str
    months: list[str] = Field(default_factory=list)
    dimensions: list[DimensionOption] = Field(default_factory=list)
    warehouses: list[str] = Field(default_factory=list)
    categories: list[str] = Field(default_factory=list)
    skus: list[SkuOption] = Field(default_factory=list)
    skus_total_count: int = 0


class ModuleDescriptor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    module_id: str
    slug: str
    title: str
    subtitle: str = ""
    icon: str = "layers"
    menu_group: Literal["custom", "boss_topic", "ops_board", "finance_board"] = "custom"
    pinned: bool = False
    sort_order: int = 100
    visibility_scope: Literal["private_owner", "role_shared"] = "private_owner"
    allowed_roles: list[str] = Field(default_factory=list)
    compiled_effective_roles: list[str] = Field(default_factory=list)
    status: Literal["draft", "published", "archived"] = "draft"
    spec_version: int = 1
    created_by: str = ""
    updated_at: str = ""
    published_at: str | None = None


class ModuleCapabilities(BaseModel):
    model_config = ConfigDict(extra="forbid")

    can_create: bool = False
    can_publish: bool = False
    can_reorder: bool = False
    max_modules_per_tenant: int = 30
    max_pinned: int = 2


class BootstrapResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tenant_source: Literal["演示数据", "企业数据"]
    role: str
    user_id: str
    is_demo: bool
    can_write_ontology: bool
    # 当前访问身份是否为只读 API 令牌：前端据此禁用一切写按钮并给出中文提示
    read_only_token: bool = False
    tabs: list[TabDescriptor]
    filters: FilterOptions
    coverage_summary: dict[str, Any] | None = None
    custom_modules: list[ModuleDescriptor] = Field(default_factory=list)
    module_caps: ModuleCapabilities | None = None


class TabEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tab: str
    meta: CockpitMeta
    availability: AvailabilityBlock
    data: dict[str, Any]
    disclosure: DisclosureOut


class DetailLinkResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    doc_ref: str
    detail_url: str


class PreviewRuleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rule_spec: dict[str, Any]
    sample_size: int = Field(default=10, ge=1, le=50)


class ConfirmRuleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rule_id: str | None = None
    rule_spec: dict[str, Any]
    evidence: str = Field(min_length=1, max_length=500)


class RevokeRuleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rule_id: str = Field(min_length=1, max_length=120)
    rule_version: int | None = Field(default=None, ge=1)
    reason: str = Field(min_length=1, max_length=500)


class ReplayQuarantineRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AlertActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    alert_key: str = Field(min_length=1, max_length=180)
    action: Literal["follow_up", "resolved", "dismissed", "whitelist_customer", "reopen"]
    entity_type: str = Field(default="", max_length=40)
    entity_key: str = Field(default="", max_length=160)
    assignee: str = Field(default="", max_length=80)
    note: str = Field(default="", max_length=300)
    suppress_days: int = Field(default=30, ge=1, le=365)
    as_of_date: date | None = None
    reclassify_stage: str = Field(default="", max_length=80)


class AdvisorSignal(BaseModel):
    """仅供本地组装。销售变化是相对上期净销的百分比，比率变化是百分点。"""

    code: Literal[
        "revenue_mom",
        "revenue_yoy",
        "gross_margin_rate",
        "return_rate",
        "sku_distribution_rate",
        "store_churn_rate",
        "ar_overdue_ratio",
        "store_active_rate",
    ]
    delta: Decimal | None = None
    high_risk: bool = False
    entity: tuple[Literal["STORE", "SKU", "CAT"], str] | None = None
    denominator: Literal[
        "baseline_net_sales", "covered_sales", "gross_sales", "stores", "receivables"
    ]


class AdvisorMetric(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str
    value: str
    sub: str = ""
    tone: Literal["neutral", "good", "warn", "bad"] = "neutral"
    signal: AdvisorSignal | None = None


class AdvisorDocRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str
    doc_ref: str
    doc_type: str = "sales_order"


class AdvisorAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str
    kind: Literal[
        "tab",
        "drawer_attribution",
        "drawer_mcp",
        "drawer_demo_guide",
        "link",
        "ask",
    ]
    target: str


class AdvisorSuggestion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str
    prompt: str
    intent: str = ""
    followup_focus: str = ""


class AdvisorKnowledgeItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal[
        "company_rule",
        "process_exception",
        "process_baseline",
        "company_fact",
        "industry_framing",
        "working_memory",
    ]
    title: str
    summary: str
    authority_label: str = ""
    source_ref: str = ""
    conflict_flag: bool = False


class AdvisorScope(BaseModel):
    """上轮查账范围，只用于恢复筛选；门店必须在新一轮重新按权限解析。"""

    model_config = ConfigDict(extra="forbid")

    period_start: date
    period_end: date
    as_of_date: date
    category: str | None = Field(default=None, max_length=160)
    sku: str | None = Field(default=None, max_length=160)
    store_key: str | None = Field(default=None, max_length=256)
    forbid_remote: bool = False
    forbid_paid: bool = False
    forbid_polish: bool = False


class AdvisorChatHistoryItem(BaseModel):
    """WO-60 Harness 多轮上下文：仅承载当前角色视角的纯文本历史（切角色/清屏即清空）。"""

    model_config = ConfigDict(extra="forbid")

    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=1500)


class AdvisorToolTraceItem(BaseModel):
    """WO-60 Harness 本轮工具调用轨迹：只含工具名、展示标签、耗时与确定性摘要，不回传原始明细。"""

    model_config = ConfigDict(extra="forbid")

    tool: str = Field(min_length=1, max_length=80)
    label: str = Field(default="", max_length=40)
    ok: bool = True
    duration_ms: int = Field(default=0, ge=0)
    args: dict[str, Any] = Field(default_factory=dict)
    summary: str = Field(default="", max_length=120)
    error_code: str = Field(default="", max_length=80)


class AdvisorChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str = Field(min_length=1, max_length=600)
    request_id: str | None = Field(
        default=None, min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$"
    )
    chat_history: list[AdvisorChatHistoryItem] = Field(default_factory=list, max_length=12)
    intent: str | None = Field(default=None, max_length=40)
    demo_role_focus: Literal["boss", "ops", "finance", "scm", "sales"] | None = None
    role_lens: Literal["boss", "finance", "sales", "ops", "scm"] | None = None
    allow_llm_polish: bool = True
    advisor_channel: Literal["auto", "local", "cloud_standard", "cloud_expert", "byok"] = "auto"
    # v1.7.0 智能分流与防伪造确认凭证（前端仅允许传空/user_confirmed/auto_standard_rule）
    prev_scope: AdvisorScope | None = None
    prev_intent: str | None = Field(default=None, max_length=40)
    prev_turn_ts: int | float | None = Field(default=None, ge=0)
    origin_source: Literal["", "manual", "card"] = ""
    followup_focus: Literal[
        "",
        "store_drilldown",
        "sku_drilldown",
        "rep_drilldown",
        "action_steps",
        "risk_boundary",
        "industry_benchmark",
    ] = ""
    trigger_source: Literal["", "user_confirmed", "auto_standard_rule"] = ""
    confirm_token: str | None = Field(default=None, max_length=512)
    confirm_message_id: str | None = Field(default=None, max_length=64)
    chosen_tier: Literal["standard", "expert"] | None = None
    credit_limit_cents: int | None = Field(default=None, ge=0)
    expected_config_version: int | None = Field(default=None, ge=1)
    forbid_remote: bool = False
    forbid_paid: bool = False
    forbid_polish: bool = False


class AdvisorEvidenceRef(BaseModel):
    """结构化 claim 的证据引用；空元数据表示由文本语境与唯一投影共同约束。"""

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def _from_json_path(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value
        tool, separator, path = value.partition(":")
        if separator and path.startswith("$"):
            return {"tool": tool, "json_path": path}
        return {"tool": "", "json_path": value}

    tool: str = Field(default="", max_length=80)
    json_path: str = Field(min_length=1, max_length=512)
    metric_key: str = Field(default="", max_length=160)
    tenant_id: str = Field(default="", max_length=64)
    role: str = Field(default="", max_length=32)
    user_id: str = Field(default="", max_length=120)
    entity_dim: str = Field(default="", max_length=40)
    entity_key: str = Field(default="", max_length=256)
    period_start: str = Field(default="", max_length=40)
    period_end: str = Field(default="", max_length=40)
    as_of: str = Field(default="", max_length=40)
    data_epoch: str = Field(default="", max_length=128)
    unit: str = Field(default="", max_length=32)
    evidence_domain: Literal[
        "", "ledger_fact", "knowledge_reference", "derived_scenario", "hypothesis"
    ] = ""


class AdvisorExemptionCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["verified", "pending", "not_applicable", "rejected"]
    evidence_refs: list[AdvisorEvidenceRef] = Field(default_factory=list, max_length=4)


class AdvisorClaim(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=800)
    evidence_refs: list[AdvisorEvidenceRef] = Field(default_factory=list, max_length=12)
    claim_kind: Literal["fact", "derived_scenario", "hypothesis", "recommendation"]
    preconditions: list[str] = Field(default_factory=list, max_length=12)
    exemption_checks: dict[str, AdvisorExemptionCheck] = Field(
        default_factory=dict, max_length=5
    )


class AdvisorProvenanceEvidenceRef(BaseModel):
    """可公开展示的证据定位，不包含身份、参数值或原始工具载荷。"""

    model_config = ConfigDict(extra="forbid")

    tool: str = Field(default="", max_length=80)
    json_path: str = Field(min_length=1, max_length=512)
    metric_key: str = Field(default="", max_length=160)
    evidence_domain: Literal[
        "", "ledger_fact", "knowledge_reference", "derived_scenario", "hypothesis"
    ] = ""
    card_id: str = Field(default="", max_length=160)
    source_ref: str = Field(default="", max_length=256)
    license_ref: str = Field(default="", max_length=160)


class AdvisorProvenanceExemptionCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["verified", "pending", "not_applicable", "rejected"]
    evidence_refs: list[AdvisorProvenanceEvidenceRef] = Field(default_factory=list, max_length=4)


class AdvisorClaimProvenance(BaseModel):
    model_config = ConfigDict(extra="forbid")

    claim_index: int = Field(ge=0)
    text: str = Field(default="", max_length=32 * 1024)
    content_class: Literal[
        "ledger_fact", "knowledge_reference", "derived_scenario", "hypothesis", "optional_action"
    ]
    evidence_refs: list[AdvisorProvenanceEvidenceRef] = Field(default_factory=list, max_length=24)
    preconditions: list[str] = Field(default_factory=list, max_length=12)
    exemption_checks: dict[str, AdvisorProvenanceExemptionCheck] = Field(
        default_factory=dict, max_length=5
    )


class AdvisorToolProvenance(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool: str = Field(min_length=1, max_length=80)
    execution_status: Literal["succeeded", "failed"]
    execution_count: int = Field(default=0, ge=0)
    source: str = Field(default="local_deterministic_tool", max_length=80)
    knowledge_source: str = Field(default="", max_length=160)
    knowledge_version: str = Field(default="", max_length=160)
    fallback_reason: str = Field(default="", max_length=80)
    error_code: str = Field(default="", max_length=80)
    evidence_refs: list[AdvisorProvenanceEvidenceRef] = Field(default_factory=list, max_length=24)
    used_in_final_answer: bool | Literal["unknown"] = "unknown"
    adoption_basis: Literal[
        "final_claim_refs",
        "natural_text_evidence_match",
        "natural_text_card_match",
        "not_adopted",
        "adoption_unconfirmed",
        "not_executed",
    ] = "adoption_unconfirmed"
    unused_reason: str = Field(default="", max_length=80)


class AdvisorKnowledgeCardProvenance(BaseModel):
    model_config = ConfigDict(extra="forbid")

    card_id: str = Field(min_length=1, max_length=160)
    tool: str = Field(default="query_advisor_knowledge", max_length=80)
    source: str = Field(default="", max_length=80)
    knowledge_source: str = Field(default="", max_length=256)
    knowledge_version: str = Field(default="", max_length=160)
    updated_at: str = Field(default="", max_length=40)
    valid_until: str = Field(default="", max_length=40)
    fallback_reason: str = Field(default="", max_length=80)
    evidence_refs: list[AdvisorProvenanceEvidenceRef] = Field(default_factory=list, max_length=8)
    used_in_final_answer: bool | Literal["unknown"] = "unknown"
    adoption_basis: Literal[
        "final_claim_refs",
        "natural_text_evidence_match",
        "natural_text_card_match",
        "not_adopted",
        "adoption_unconfirmed",
        "not_executed",
    ] = "adoption_unconfirmed"
    unused_reason: str = Field(default="", max_length=80)


class AdvisorExpertProvenance(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mounted: bool = False
    executed: bool = False
    used_in_final_answer: bool | Literal["unknown"] = False
    validation_status: Literal["passed", "failed", "not_run"] = "not_run"
    source: str = Field(default="not_executed", max_length=80)
    fallback_reasons: list[str] = Field(default_factory=list, max_length=8)


class AdvisorKnowledgeStatusProvenance(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mounted: bool = False
    executed: bool = False
    used_in_final_answer: bool | Literal["unknown"] = False
    validation_status: Literal["passed", "failed", "not_run"] = "not_run"


class AdvisorValidationProvenance(BaseModel):
    model_config = ConfigDict(extra="forbid")

    numbers: Literal["passed", "failed", "not_run"] = "not_run"
    role: Literal["passed", "failed", "not_run"] = "not_run"
    company_rules: Literal["passed", "failed", "not_run"] = "not_run"
    sources: Literal["passed", "failed", "not_run"] = "not_run"


class AdvisorEvidenceValue(BaseModel):
    model_config = ConfigDict(extra="forbid")

    metric_key: str = Field(min_length=1, max_length=100)
    metric_label: str = Field(default="", max_length=120)
    entity_key: str = Field(default="", max_length=160)
    entity_label: str = Field(default="", max_length=160)
    unit: str = Field(default="", max_length=32)
    value: str | None = Field(default=None, max_length=80)
    display_forms: list[str] = Field(default_factory=list, max_length=8)
    completeness: Literal["verified", "partial", "pending", "unavailable"] = "verified"
    pending_reason: str = Field(default="", max_length=160)
    domain: Literal[
        "ledger_fact",
        "knowledge_reference",
        "derived_scenario",
        "company_rule",
        "expert_benchmark",
    ] = "ledger_fact"


class AdvisorEvidenceRecord(BaseModel):
    """WO-69 确定性证据包条目（出站脱敏：严禁含 tenant_id 或 viewer_role）。"""

    model_config = ConfigDict(extra="forbid")

    evidence_id: str = Field(min_length=2, max_length=24)
    kind: Literal[
        "ledger_fact",
        "company_rule",
        "knowledge_card",
        "expert_benchmark",
        "derived_scenario",
    ]
    source_tool: str = Field(min_length=1, max_length=80)
    source_ref: str = Field(default="", max_length=256)
    period: str = Field(default="", max_length=80)
    version: str = Field(default="", max_length=80)
    content_sha256: str = Field(default="", max_length=64)
    status: Literal["active", "archived", "revoked", "superseded"] = "active"
    completeness: Literal["verified", "partial", "pending", "unavailable"] = "verified"
    pending_reason: str = Field(default="", max_length=160)
    citation_restricted: bool = False
    lineage: list[str] = Field(default_factory=list, max_length=12)
    summary: str = Field(default="", max_length=320)
    key_values: list[AdvisorEvidenceValue] = Field(default_factory=list, max_length=30)


class AdvisorNumericSpan(BaseModel):
    """前端数字片段级核验标注（仅高亮具体数字，不把整句标为已核验）。"""

    model_config = ConfigDict(extra="forbid")

    start: int = Field(ge=0)
    end: int = Field(ge=0)
    status: Literal[
        "verified",
        "value_only_match",
        "unbound_value",
        "masked",
        "knowledge_ref",
        "expert_ref",
        "rule_ref",
    ]
    evidence_id: str = Field(default="", max_length=24)
    note: str = Field(default="", max_length=200)


class AdvisorRedlineNotice(BaseModel):
    """普通公司规矩冲突时就近附挂的 R* 红线提醒卡（Level 0 资金安全带仍硬拦截）。"""

    model_config = ConfigDict(extra="forbid")

    evidence_id: str = Field(min_length=2, max_length=24)
    rule_code: str = Field(default="", max_length=80)
    rule_version: str = Field(default="", max_length=40)
    content_sha256: str = Field(default="", max_length=64)
    title: str = Field(min_length=1, max_length=160)
    summary: str = Field(default="", max_length=360)
    authority_level: Literal["safety_floor", "company_rule"] = "company_rule"
    conflict_family: str = Field(default="", max_length=64)
    stripped_actions_count: int = Field(default=0, ge=0)


class AdvisorAdvisoryNote(BaseModel):
    """非破坏性核查提示（严禁回显被原位遮蔽的原始未核数字）。"""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1, max_length=64)
    severity: Literal["info", "warning"] = "warning"
    message: str = Field(min_length=1, max_length=320)
    evidence_id: str = Field(default="", max_length=24)


class AdvisorAnswerProvenance(BaseModel):
    model_config = ConfigDict(extra="forbid")

    execution_status: Literal[
        "no_tools_executed", "tools_executed", "tools_failed", "blocked"
    ]
    final_disposition: Literal["answered", "fallback", "clarification_required", "blocked"]
    reason_codes: list[str] = Field(default_factory=list, max_length=12)
    validation: AdvisorValidationProvenance = Field(
        default_factory=AdvisorValidationProvenance
    )
    expert: AdvisorExpertProvenance = Field(default_factory=AdvisorExpertProvenance)
    knowledge: AdvisorKnowledgeStatusProvenance = Field(
        default_factory=AdvisorKnowledgeStatusProvenance
    )
    tools: list[AdvisorToolProvenance] = Field(default_factory=list, max_length=32)
    knowledge_cards: list[AdvisorKnowledgeCardProvenance] = Field(
        default_factory=list, max_length=16
    )
    claims: list[AdvisorClaimProvenance] = Field(default_factory=list, max_length=64)
    evidence_pack: list[AdvisorEvidenceRecord] = Field(default_factory=list, max_length=40)
    applicable_redlines: list[AdvisorRedlineNotice] = Field(default_factory=list, max_length=12)
    advisory_notes: list[AdvisorAdvisoryNote] = Field(default_factory=list, max_length=20)
    numeric_spans: list[AdvisorNumericSpan] = Field(default_factory=list, max_length=80)
    validation_mode: Literal["legacy", "shadow", "enforce"] = "legacy"


class AdvisorQueryPlan(BaseModel):
    """模型规划、服务端白名单复核后的本轮轻量查询计划。"""

    model_config = ConfigDict(extra="forbid")

    metric: str = Field(min_length=1, max_length=60, pattern=r"^[a-z][a-z0-9_]*$")
    entity_dim: Literal[
        "company",
        "store",
        "customer",
        "product",
        "sales_rep",
        "region",
        "mixed",
        "unknown",
    ]
    period: dict[str, str] = Field(default_factory=dict)
    scope: dict[str, Any] = Field(default_factory=dict)
    evidence_required: list[str] = Field(default_factory=list, max_length=8)
    relevant_tools: list[str] = Field(default_factory=list, max_length=8)
    clarification_question: str = Field(default="", max_length=240)


class AdvisorChatResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: str
    intent_label: str
    engine_mode: Literal[
        "deterministic",
        "llm_verified",
        "permission_denied",
        "offline_demo",
        "cloud_expert_pending",
        "cloud_expert_verified",
        "byok_verified",
        "byok_harness",
    ]
    role: str
    role_label: str
    reply: str
    metrics: list[AdvisorMetric] = Field(default_factory=list)
    bullets: list[str] = Field(default_factory=list)
    claims: list[AdvisorClaim] = Field(default_factory=list, max_length=24)
    doc_refs: list[AdvisorDocRef] = Field(default_factory=list)
    actions: list[AdvisorAction] = Field(default_factory=list)
    tool_trace: list[AdvisorToolTraceItem] = Field(default_factory=list)
    query_plan: AdvisorQueryPlan | None = None
    answer_provenance: AdvisorAnswerProvenance | None = None
    suggestions: list[AdvisorSuggestion] = Field(default_factory=list)
    disclosure: str = ""
    diagnosis_snapshot_id: str | None = None
    diagnosis_skill_id: str | None = None
    diagnosis_as_of_date: str | None = None
    role_ontology_id: str | None = None
    role_title: str = ""
    role_stance: str = ""
    role_boundaries: list[str] = Field(default_factory=list)
    judgment_context: list[AdvisorKnowledgeItem] = Field(default_factory=list)
    query_scope: AdvisorScope | None = None
    cloud_job_id: str | None = None
    cloud_job_token: str | None = None
    cloud_poll_after_ms: int | None = None
    cloud_credits_charged: int | None = None
    cloud_balance_credits: int | None = None
    cloud_model_tier: str = ""
    cloud_citations: dict[str, Any] = Field(default_factory=dict)
    cloud_cta: dict[str, Any] | None = None
    cloud_cache_hit: bool = False
    cloud_actual_tier: str = ""
    cloud_trigger_source: str = ""
    route_decision: str = ""


class CloudAdvisorActivateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    activation_code: str = Field(min_length=8, max_length=128)
    cloud_base_url: str = Field(default="", max_length=256)
    consent_accepted: bool = False
    display_label: str = Field(default="啄客AI 企业客户端", max_length=64)


class CloudAdvisorRedeemRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    topup_code: str = Field(min_length=8, max_length=128)


class CloudAdvisorSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cloud_enabled: bool | None = None
    cloud_sensitive_signal_waiver: bool | None = None
    allowed_roles: list[Literal["boss", "admin", "finance", "ops", "scm"]] | None = None
    per_user_daily_credit_cap: int | None = Field(default=None, ge=0, le=50_000)
    admin_auto_expert_enabled: bool | None = None
    admin_auto_expert_daily_cap: int | None = Field(default=None, ge=0, le=10_000)
    role_lens: Literal["boss", "finance", "sales", "ops", "scm"] | None = None


class CloudAdvisorByokRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    provider: Literal["deepseek", "qwen", "zhipu", "doubao", "ollama_local", "openai_compatible"]
    base_url: str = Field(default="", max_length=256)
    model: str = Field(default="", max_length=100)
    api_key: str | None = Field(default=None, max_length=512)
    allow_local_ollama: bool = False
    allow_freeform_ollama: bool = False
    allow_loopback_under_zero_egress: bool = False
    # WO-60：智能工具查账（Harness）默认关闭；开启必须同时勾选明文查账结果外发知情同意
    harness_enabled: bool = False
    harness_plaintext_consent: bool = False


class CloudAdvisorByokTestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: Literal[
        "deepseek", "qwen", "zhipu", "doubao", "ollama_local", "openai_compatible"
    ] = "deepseek"
    base_url: str = Field(default="", max_length=256)
    model: str = Field(default="", max_length=100)
    api_key: str | None = Field(default=None, max_length=512)
    allow_local_ollama: bool = False
    allow_loopback_under_zero_egress: bool = False


class ExpertMembershipActivateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subscription_code: str = Field(min_length=8, max_length=2048)
    mcp_base_url: str = Field(default="", max_length=256)
    consent_accepted: bool = False


class ExpertMembershipToggleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool


class KnowledgeCardRevokeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    card_id: str = Field(min_length=3, max_length=64)
    reason: str = Field(min_length=1, max_length=200)
