"""按机制找连接经营诊断核心数据模型与固定五段输出契约。

硬约束：
1. 全链路严格只读（read_only=True, auto_writeback_allowed=False），
   严禁写回 ERP、停发、调价或联系客户；
2. 每条同案证据必须能定位到 source_table、record_id、business_date 与 raw_material_ref；
3. 跨表无法通过可靠标识对应的记录必须单列至 unmapped_records，
   绝不凭店名/品名或时间相近强行合并；
4. 历史相似案例仅提供待核解释（usage='hypothesis_only', is_fact_override=False），
   绝不覆写本案事实；
5. 固定五段输出：当前判断 / 同案证据及来源 / 最强另一种解释 /
   唯一优先动作（含先不处理） / 下一步验证和改判条件。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Literal

DataAuthenticity = Literal[
    "simulated",
    "erp_only_partial",
    "erp_plus_terminal_live",
    "desensitized_historical_case",
]
ChainStageState = Literal["pass", "fail", "weak", "unknown_pending"]
JudgmentStatus = Literal["supported", "provisional_insufficient_data", "hold_no_action"]
CheckCostLevel = Literal["low", "medium", "high"]
BusinessPosture = Literal["unspecified", "balanced", "defensive", "offensive"]

FORBIDDEN_AUTOMATED_ACTIONS: tuple[str, ...] = (
    "write_back_erp",
    "stop_shipment",
    "adjust_price",
    "contact_customer",
)


def _dec_str(val: Decimal | None) -> str | None:
    if val is None:
        return None
    norm = val.normalize()
    s = format(norm, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


@dataclass(frozen=True)
class CaseGrain:
    """诊断四维粒度：门店 × 商品规格 × 渠道 × 时间窗口 [window_start, window_end)。"""

    store_canonical_key: str
    store_display_name: str
    canonical_sku: str
    pack_key: str
    sku_display_name: str
    category: str
    channel: str
    channel_pattern: str
    window_start: date
    window_end: date

    def __post_init__(self) -> None:
        for fname in (
            "store_canonical_key",
            "store_display_name",
            "canonical_sku",
            "pack_key",
            "sku_display_name",
            "category",
            "channel",
            "channel_pattern",
        ):
            val = getattr(self, fname)
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"CaseGrain.{fname} 不能为空")
        if self.window_start >= self.window_end:
            raise ValueError("CaseGrain.window_start 必须早于 window_end")

    def to_dict(self) -> dict[str, Any]:
        return {
            "store_canonical_key": self.store_canonical_key,
            "store_display_name": self.store_display_name,
            "canonical_sku": self.canonical_sku,
            "pack_key": self.pack_key,
            "sku_display_name": self.sku_display_name,
            "category": self.category,
            "channel": self.channel,
            "channel_pattern": self.channel_pattern,
            "window_start": self.window_start.isoformat(),
            "window_end": self.window_end.isoformat(),
        }


@dataclass(frozen=True)
class BusinessChainStage:
    """最短业务链中的单环状态。"""

    stage_id: str
    label: str
    state: ChainStageState
    summary: str
    evidence_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage_id": self.stage_id,
            "label": self.label,
            "state": self.state,
            "summary": self.summary,
            "evidence_ids": list(self.evidence_ids),
        }


@dataclass(frozen=True)
class EvidenceItem:
    """可回查到表、单号/记录号、日期与原始材料的单条同案证据。"""

    evidence_id: str
    chain_stage: str
    source_table: str
    record_id: str
    business_date: date
    raw_material_ref: str
    summary: str
    metrics: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for fname in (
            "evidence_id",
            "chain_stage",
            "source_table",
            "record_id",
            "raw_material_ref",
            "summary",
        ):
            val = getattr(self, fname)
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"EvidenceItem.{fname} 不能为空（证据必须可回查）")

    def to_dict(self) -> dict[str, Any]:
        return {
            "evidence_id": self.evidence_id,
            "chain_stage": self.chain_stage,
            "source_table": self.source_table,
            "record_id": self.record_id,
            "business_date": self.business_date.isoformat(),
            "raw_material_ref": self.raw_material_ref,
            "summary": self.summary,
            "metrics": dict(self.metrics),
        }


@dataclass(frozen=True)
class UnmappedRecord:
    """无法通过可靠标识跨表对应的隔离记录（严禁凭名称或时间相近强行合并）。"""

    source_table: str
    record_id: str
    business_date: date | None
    raw_store_ref: str
    raw_sku_ref: str
    reason: str
    raw_material_ref: str
    not_merged_note: str = "缺少可靠门店或商品规格标识映射，未按名称或时间相近强行合并，已单列待核"

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_table": self.source_table,
            "record_id": self.record_id,
            "business_date": self.business_date.isoformat() if self.business_date else None,
            "raw_store_ref": self.raw_store_ref,
            "raw_sku_ref": self.raw_sku_ref,
            "reason": self.reason,
            "raw_material_ref": self.raw_material_ref,
            "not_merged_note": self.not_merged_note,
        }


@dataclass(frozen=True)
class MechanismSignature:
    """业务机制结构签名（用于按机制召回相似案例，不含任何品牌/商品名关键词）。"""

    skill_id: str
    broken_stage: str
    stage_vector: dict[str, str]
    channel_pattern: str
    has_unmapped_gap: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "broken_stage": self.broken_stage,
            "stage_vector": dict(self.stage_vector),
            "channel_pattern": self.channel_pattern,
            "has_unmapped_gap": self.has_unmapped_gap,
        }


@dataclass(frozen=True)
class RetrievedMechanismCase:
    """按业务机制召回的参考案例（硬限制：仅提供待核解释，不可覆写本案事实）。"""

    case_id: str
    title: str
    broken_stage: str
    match_score: float
    match_reason: str
    candidate_explanation: str
    expected_if_true: str
    falsified_by: str
    recommended_low_cost_check: str
    source_ref: str
    data_authenticity: str
    usage: Literal["hypothesis_only"] = "hypothesis_only"
    is_fact_override: Literal[False] = False

    def __post_init__(self) -> None:
        if self.usage != "hypothesis_only" or self.is_fact_override is not False:
            raise ValueError("历史案例仅可作为 hypothesis_only 待核解释，严禁覆写事实")

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "title": self.title,
            "broken_stage": self.broken_stage,
            "match_score": self.match_score,
            "match_reason": self.match_reason,
            "candidate_explanation": self.candidate_explanation,
            "expected_if_true": self.expected_if_true,
            "falsified_by": self.falsified_by,
            "recommended_low_cost_check": self.recommended_low_cost_check,
            "source_ref": self.source_ref,
            "data_authenticity": self.data_authenticity,
            "usage": self.usage,
            "is_fact_override": self.is_fact_override,
        }


@dataclass(frozen=True)
class CompetingHypothesis:
    """导向不同经营动作的竞争解释（必填证实期待、证伪条件与最低成本区分检查）。"""

    hypothesis_id: str
    label: str
    fault_stage: str
    leads_to_action_kind: str
    rationale: str
    expected_if_true: str
    falsified_by: str
    distinguishing_check: str
    check_cost_level: CheckCostLevel
    is_primary: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "hypothesis_id": self.hypothesis_id,
            "label": self.label,
            "fault_stage": self.fault_stage,
            "leads_to_action_kind": self.leads_to_action_kind,
            "rationale": self.rationale,
            "expected_if_true": self.expected_if_true,
            "falsified_by": self.falsified_by,
            "distinguishing_check": self.distinguishing_check,
            "check_cost_level": self.check_cost_level,
            "is_primary": self.is_primary,
        }


@dataclass(frozen=True)
class PriorityAction:
    """每案只给老板的一个优先动作（无证据改变决策时允许输出「先不处理」）。"""

    action_kind: str
    label: str
    owner_role: str
    cost_level: CheckCostLevel
    is_hold_no_action: bool
    instruction: str
    why_this_first: str
    read_only_notice: str = (
        "只读诊断建议：系统不会自动写回 ERP、停发、调价或联系客户，须由责任人人工确认后执行。"
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_kind": self.action_kind,
            "label": self.label,
            "owner_role": self.owner_role,
            "cost_level": self.cost_level,
            "is_hold_no_action": self.is_hold_no_action,
            "instruction": self.instruction,
            "why_this_first": self.why_this_first,
            "read_only_notice": self.read_only_notice,
        }


@dataclass(frozen=True)
class FlipCondition:
    """改判条件：看到什么验证结果时，改判为哪一解释与动作。"""

    observed_result: str
    flip_to_judgment: str
    flip_to_action: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "observed_result": self.observed_result,
            "flip_to_judgment": self.flip_to_judgment,
            "flip_to_action": self.flip_to_action,
        }


@dataclass(frozen=True)
class NextVerificationPlan:
    """下一步最低成本区分验证与改判条件。"""

    lowest_cost_check: str
    owner_role: str
    cost_level: CheckCostLevel
    pending_verifications: tuple[str, ...]
    flip_conditions: tuple[FlipCondition, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "lowest_cost_check": self.lowest_cost_check,
            "owner_role": self.owner_role,
            "cost_level": self.cost_level,
            "pending_verifications": list(self.pending_verifications),
            "flip_conditions": [fc.to_dict() for fc in self.flip_conditions],
        }


@dataclass(frozen=True)
class CurrentJudgment:
    """固定输出段 1：当前判断。"""

    status: JudgmentStatus
    fault_stage: str
    headline: str
    summary: str
    is_provisional: bool
    provisional_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "fault_stage": self.fault_stage,
            "headline": self.headline,
            "summary": self.summary,
            "is_provisional": self.is_provisional,
            "provisional_reason": self.provisional_reason,
        }


@dataclass(frozen=True)
class AlignedMetrics:
    """跨表可靠标识对齐后的确定性指标（严守 NULL != 0 三态，全整数分或 Decimal）。"""

    erp_delivered_qty: Decimal | None = None
    erp_signed_qty: Decimal | None = None
    warehouse_available_qty: Decimal | None = None
    store_on_hand_qty: Decimal | None = None
    display_visible: str | None = None
    menu_is_listed: bool | None = None
    menu_orderable: bool | None = None
    menu_status_code: str | None = None
    terminal_price_cents: int | None = None
    peer_price_cents: int | None = None
    price_premium_pct: Decimal | None = None
    pos_sold_qty: Decimal | None = None
    pos_sales_cents: int | None = None
    peer_baseline_qty: Decimal | None = None
    sell_through_vs_baseline_ratio: Decimal | None = None
    confirmed_field_fact_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "erp_delivered_qty": _dec_str(self.erp_delivered_qty),
            "erp_signed_qty": _dec_str(self.erp_signed_qty),
            "warehouse_available_qty": _dec_str(self.warehouse_available_qty),
            "store_on_hand_qty": _dec_str(self.store_on_hand_qty),
            "display_visible": self.display_visible,
            "menu_is_listed": self.menu_is_listed,
            "menu_orderable": self.menu_orderable,
            "menu_status_code": self.menu_status_code,
            "terminal_price_cents": self.terminal_price_cents,
            "peer_price_cents": self.peer_price_cents,
            "price_premium_pct": _dec_str(self.price_premium_pct),
            "pos_sold_qty": _dec_str(self.pos_sold_qty),
            "pos_sales_cents": self.pos_sales_cents,
            "peer_baseline_qty": _dec_str(self.peer_baseline_qty),
            "sell_through_vs_baseline_ratio": _dec_str(self.sell_through_vs_baseline_ratio),
            "confirmed_field_fact_count": self.confirmed_field_fact_count,
        }


@dataclass(frozen=True)
class AlignedCaseEvidence:
    """沿业务链按需取证并经可靠标识对齐后的同案事实包。"""

    case_id: str
    grain: CaseGrain
    data_authenticity: DataAuthenticity
    metrics: AlignedMetrics
    evidence_items: tuple[EvidenceItem, ...]
    unmapped_records: tuple[UnmappedRecord, ...]
    disclosures: tuple[str, ...]
    data_gaps: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "grain": self.grain.to_dict(),
            "data_authenticity": self.data_authenticity,
            "metrics": self.metrics.to_dict(),
            "evidence_items": [e.to_dict() for e in self.evidence_items],
            "unmapped_records": [u.to_dict() for u in self.unmapped_records],
            "disclosures": list(self.disclosures),
            "data_gaps": list(self.data_gaps),
        }


@dataclass(frozen=True)
class NoiseFilterResult:
    """第二层前置排噪结果：区分偶发噪声（大单尖峰/全盘淡季/断档）与稳定复合因果。"""

    checked: bool
    noise_detected: bool
    noise_tags: tuple[str, ...] = ()
    adjusted_baseline_note: str = ""
    requires_restraint_hold: bool = False
    evidence_refs: tuple[str, ...] = ()
    external_context_missing: tuple[str, ...] = ()
    peer_baseline_checked: bool = False
    peer_store_count: int = 0
    peer_trend_summary: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "checked": self.checked,
            "noise_detected": self.noise_detected,
            "noise_tags": list(self.noise_tags),
            "adjusted_baseline_note": self.adjusted_baseline_note,
            "requires_restraint_hold": self.requires_restraint_hold,
            "evidence_refs": list(self.evidence_refs),
            "external_context_missing": list(self.external_context_missing),
            "peer_baseline_checked": self.peer_baseline_checked,
            "peer_store_count": self.peer_store_count,
            "peer_trend_summary": self.peer_trend_summary,
        }


@dataclass(frozen=True)
class DecisionPathOption:
    """重大风险 vs 增长权衡中的单条备选路径（收益、代价、前提与底线全透明）。"""

    label: str
    action_summary: str
    expected_benefit: str
    cost_or_risk: str
    prerequisites: tuple[str, ...]
    stop_loss_redline: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "action_summary": self.action_summary,
            "expected_benefit": self.expected_benefit,
            "cost_or_risk": self.cost_or_risk,
            "prerequisites": list(self.prerequisites),
            "stop_loss_redline": self.stop_loss_redline,
        }


@dataclass(frozen=True)
class RiskGrowthDualPath:
    """第一层分级授权：遇「保现金控风险 vs 放货抢增长」重大冲突时并列双路径交老板拍板。"""

    triggered: bool
    conflict_type: str
    business_posture: BusinessPosture = "unspecified"
    defense_path: DecisionPathOption | None = None
    offense_path: DecisionPathOption | None = None
    boss_weight_prompt: str = ""
    posture_reference_note: str = ""

    def __post_init__(self) -> None:
        if self.triggered and (self.defense_path is None or self.offense_path is None):
            raise ValueError("触发重大风险与增长冲突时，必须同时给出防守路径与进攻路径")

    def to_dict(self) -> dict[str, Any]:
        return {
            "triggered": self.triggered,
            "conflict_type": self.conflict_type,
            "business_posture": self.business_posture,
            "defense_path": self.defense_path.to_dict() if self.defense_path else None,
            "offense_path": self.offense_path.to_dict() if self.offense_path else None,
            "boss_weight_prompt": self.boss_weight_prompt,
            "posture_reference_note": self.posture_reference_note,
        }


_POSTURE_REFERENCE_NOTES: dict[BusinessPosture, str] = {
    "unspecified": (
        "未预设当季经营姿态，防守与进攻双路径等权重呈现，请老板结合现金水位与市场目标拍板。"
    ),
    "balanced": ("当前经营姿态为「均衡（balanced）」：参考在封顶敞口内兼顾回款安全与旺季保位。"),
    "defensive": (
        "当前经营姿态为「防守保现金（defensive）」：参考偏向防守路径，仍保留进攻路径供例外拍板。"
    ),
    "offensive": (
        "当前经营姿态为「进攻抢增长（offensive）」：参考偏向受控进攻路径，仍须死守止损红线。"
    ),
}


def build_risk_growth_dual_path(
    *,
    conflict_type: str,
    business_posture: BusinessPosture = "unspecified",
) -> RiskGrowthDualPath:
    """构建精炼版「保现金 vs 抢增长」双路径拍板卡（无裸数字，严守老板主权与 Verifier 2.0）。"""
    note = _POSTURE_REFERENCE_NOTES.get(business_posture, _POSTURE_REFERENCE_NOTES["unspecified"])
    if conflict_type == "rep_suppression_vs_bad_debt_risk":
        return RiskGrowthDualPath(
            triggered=True,
            conflict_type=conflict_type,
            business_posture=business_posture,
            defense_path=DecisionPathOption(
                label="防守 / 保现金",
                action_summary="先对账定分期回款，回款到账再放货，不硬催业务员补货",
                expected_benefit="锁死坏账敞口，保住现金流",
                cost_or_risk="短期可能丢排面，竞品趁机切货",
                prerequisites=("核清应收账龄", "店主确认回款节点"),
                stop_loss_redline="首期回款未落袋前不放新增赊销",
            ),
            offense_path=DecisionPathOption(
                label="进攻 / 受控复供",
                action_summary="老板书面定封顶额度或现结，免除按规供货单边追责，立刻复访补货",
                expected_benefit="解除业务员畏难控供，稳住老客旺季动销",
                cost_or_risk="若客户经营恶化，临时敞口会拉长回款",
                prerequisites=("老板书面核定封顶额度", "明确新旧账分离考核"),
                stop_loss_redline="新单出现逾期即刻停赊转防守",
            ),
            boss_weight_prompt="涉及「保现金 vs 解除控供保增长」，请老板定权重后执行。",
            posture_reference_note=note,
        )
    if conflict_type == "stuffing_vs_rebate_tier":
        return RiskGrowthDualPath(
            triggered=True,
            conflict_type=conflict_type,
            business_posture=business_posture,
            defense_path=DecisionPathOption(
                label="防守 / 保现金",
                action_summary="停掉月末压货与超额赊销，先追回款清退货，宁弃低质冲量",
                expected_benefit="守住回款率与库龄，防次月退货反噬净利",
                cost_or_risk="当期可能摸不到高阶返利坎级，开单增速回落",
                prerequisites=("核清真实回款率与账龄", "算清放弃返利的净利差"),
                stop_loss_redline="回款掉队且退货抬头时严禁继续放账冲量",
            ),
            offense_path=DecisionPathOption(
                label="进攻 / 受控冲量",
                action_summary="只向准时回款的优质老店小额补组合货，严禁碰高欠款户",
                expected_benefit="敞口封顶内争取厂家返利与旺季排面",
                cost_or_risk="终端动销不及预期仍会压资金与效期",
                prerequisites=("划定新增赊销封顶总额", "仅投准时回款的标杆店"),
                stop_loss_redline="新增退货抬头或首期逾期即刻停冲",
            ),
            boss_weight_prompt="涉及「挤水分保现金 vs 冲返利抢增长」，请老板定当季权重。",
            posture_reference_note=note,
        )
    if conflict_type == "credit_upsell_vs_cash_safety":
        return RiskGrowthDualPath(
            triggered=True,
            conflict_type=conflict_type,
            business_posture=business_posture,
            defense_path=DecisionPathOption(
                label="防守 / 暂缓赊销扩品",
                action_summary="先由财务核清银行回单与旧欠，回到授信安全线后再推新品",
                expected_benefit="杜绝旧账未清又扩新品放大呆账敞口",
                cost_or_risk="旺季空白排面可能被竞品先抢占",
                prerequisites=("财务核对银行回单", "确认旧欠回款节点"),
                stop_loss_redline="旧欠未核清前严禁新增赊销铺货",
            ),
            offense_path=DecisionPathOption(
                label="进攻 / 现款试铺空白",
                action_summary="锁定旧账不涨额度，核心空白规格改为现款现货小批量试铺",
                expected_benefit="不新增赊销风险前提下抢占同业态标杆空白",
                cost_or_risk="店主可能因资金紧拒绝现结，增加谈判成本",
                prerequisites=("老板批准现结试铺口径", "旧欠与新品账款严格分账"),
                stop_loss_redline="要求挂账赊销即刻退回防守暂缓",
            ),
            boss_weight_prompt="涉及「控授信防坏账 vs 抢空白扩品」，请老板拍板权重。",
            posture_reference_note=note,
        )
    return RiskGrowthDualPath(
        triggered=True,
        conflict_type=conflict_type,
        business_posture=business_posture,
        defense_path=DecisionPathOption(
            label="防守 / 保现金",
            action_summary="财务先对账落实首期回款或降额，到账前暂缓新增赊销",
            expected_benefit="守住授信红线与现金安全，防坏账扩大",
            cost_or_risk="短期损失部分出货与排面，竞品可能切货",
            prerequisites=("财务出账龄对账单", "落实书面分期回款日"),
            stop_loss_redline="未落实书面回款节点前严禁破授信上限",
        ),
        offense_path=DecisionPathOption(
            label="进攻 / 受控保位",
            action_summary="老板批封顶周转额度或现结挂钩旧欠回款，立刻恢复供货保排面",
            expected_benefit="保住老客旺季动销与货架位置，防份额永久流失",
            cost_or_risk="若客户现金流已恶化，临时放货会放大催收代价",
            prerequisites=("确认门店客流正常非恶意拖欠", "老板书面定封顶敞口"),
            stop_loss_redline="新单出现逾期未结立刻切回防守停赊",
        ),
        boss_weight_prompt="涉及「保现金控风险 vs 旺季放货保增长」，请老板定权重后执行。",
        posture_reference_note=note,
    )


@dataclass(frozen=True)
class DiagnosisReport:
    """固定五段输出报告（严格只读，零自动写回）。"""

    skill_id: str
    skill_version: str
    case_id: str
    target_decision: str
    grain: CaseGrain
    business_chain: tuple[BusinessChainStage, ...]
    mechanism_signature: MechanismSignature
    data_authenticity: DataAuthenticity
    is_business_acceptance: bool
    model_binding: str
    # 固定五段核心输出
    current_judgment: CurrentJudgment
    case_evidence: tuple[EvidenceItem, ...]
    unmapped_records: tuple[UnmappedRecord, ...]
    retrieved_mechanism_cases: tuple[RetrievedMechanismCase, ...]
    strongest_alternative: CompetingHypothesis
    competing_hypotheses: tuple[CompetingHypothesis, ...]
    priority_action: PriorityAction
    next_verification_and_flip_conditions: NextVerificationPlan
    # 确定性数值与合规审计字段
    aligned_metrics: AlignedMetrics
    disclosures: tuple[str, ...]
    extra_verifier_facts: dict[str, Any] = field(default_factory=dict)
    noise_filter: NoiseFilterResult | None = None
    risk_growth_dual_path: RiskGrowthDualPath | None = None
    six_dimensions_covered: tuple[str, ...] = ()
    missing_data_blindspots: tuple[str, ...] = ()
    local_model_diagnosis: dict[str, Any] | None = None
    llm_narrative: str | None = None
    llm_narrative_fallback_reason: str | None = None
    read_only: Literal[True] = True
    auto_writeback_allowed: Literal[False] = False
    forbidden_automated_actions: tuple[str, ...] = FORBIDDEN_AUTOMATED_ACTIONS

    def __post_init__(self) -> None:
        if self.read_only is not True or self.auto_writeback_allowed is not False:
            raise ValueError("经营诊断必须严格只读，禁止开启自动写回")
        if self.data_authenticity == "simulated" and self.is_business_acceptance:
            raise ValueError("模拟数据严禁标为真实业务验收")

    def to_verifier_facts(self) -> dict[str, Any]:
        """构造供 Verifier 2.0 / check_entity_id_bindings 使用的结构化核验事实包。"""
        m = self.aligned_metrics
        doc_nos = [e.record_id for e in self.case_evidence]
        dates = [
            self.grain.window_start.isoformat(),
            self.grain.window_end.isoformat(),
            *(
                [(self.grain.window_end - timedelta(days=1)).isoformat()]
                if self.grain.window_end > self.grain.window_start
                else []
            ),
            *(e.business_date.isoformat() for e in self.case_evidence),
            *(u.business_date.isoformat() for u in self.unmapped_records if u.business_date),
        ]
        ratio_pct = (
            (m.sell_through_vs_baseline_ratio * Decimal("100")).quantize(Decimal("0.01"))
            if m.sell_through_vs_baseline_ratio is not None
            else None
        )
        facts: dict[str, Any] = {
            "case_id": self.case_id,
            "store_ref": self.grain.store_canonical_key,
            "store_name": self.grain.store_display_name,
            "canonical_sku": self.grain.canonical_sku,
            "sku": self.grain.canonical_sku,
            "product_name": self.grain.sku_display_name,
            "doc_nos": doc_nos,
            "evidence_docs": doc_nos,
            "dates": dates,
            "evidence_count": len(self.case_evidence),
            "unmapped_count": len(self.unmapped_records),
            "is_simulation": self.data_authenticity == "simulated",
        }
        if m.store_on_hand_qty is not None:
            facts["stock_qty"] = m.store_on_hand_qty
        if m.erp_delivered_qty is not None:
            facts["delivered_qty"] = m.erp_delivered_qty
        if m.erp_signed_qty is not None:
            facts["signed_qty"] = m.erp_signed_qty
        if m.warehouse_available_qty is not None:
            facts["warehouse_available_qty"] = m.warehouse_available_qty
        if m.pos_sold_qty is not None:
            facts["sales_qty"] = m.pos_sold_qty
        if m.peer_baseline_qty is not None:
            facts["baseline_sales_qty"] = m.peer_baseline_qty
        if m.pos_sales_cents is not None:
            facts["pos_sales_cents"] = m.pos_sales_cents
        if m.terminal_price_cents is not None:
            facts["terminal_price_cents"] = m.terminal_price_cents
        if m.peer_price_cents is not None:
            facts["peer_price_cents"] = m.peer_price_cents
        if m.price_premium_pct is not None:
            facts["premium_pct"] = m.price_premium_pct
        if ratio_pct is not None:
            facts["sell_through_ratio_pct"] = ratio_pct
        for ek, ev in self.extra_verifier_facts.items():
            if ev is not None:
                facts[ek] = ev
        return facts

    def render_verified_summary_text(self) -> str:
        """渲染可通过 Verifier 2.0 与 lint_media_fluff 核验的固定五段纯文本摘要。"""
        sim_prefix = "【模拟数据流程验证】" if self.data_authenticity == "simulated" else ""
        chain_arrow = " → ".join(f"{s.label}({s.state})" for s in self.business_chain)
        ev_refs = "；".join(
            f"{e.source_table}#{e.record_id}({e.business_date.isoformat()})"
            for e in self.case_evidence
        )
        unmapped_txt = (
            f"未对应隔离记录 {len(self.unmapped_records)} 条（已单列待核，未强行合并）。"
            if self.unmapped_records
            else "跨表可靠标识已对齐，无未对应记录。"
        )
        fc_txt = "；".join(
            f"若观察到{fc.observed_result}，则改判为{fc.flip_to_judgment}并转向{fc.flip_to_action}"
            for fc in self.next_verification_and_flip_conditions.flip_conditions
        )
        lines = [
            f"{sim_prefix}【当前判断】{self.current_judgment.headline}。{self.current_judgment.summary}",
            f"【业务链】{chain_arrow}",
            f"【同案证据及来源】{ev_refs or '暂无已对齐证据'}。{unmapped_txt}",
            (
                f"【最强另一种解释】{self.strongest_alternative.label}："
                f"{self.strongest_alternative.rationale}"
                f" 证实期待：{self.strongest_alternative.expected_if_true}"
                f" 证伪条件：{self.strongest_alternative.falsified_by}"
            ),
            (
                f"【老板唯一优先动作】{self.priority_action.label}："
                f"{self.priority_action.instruction}"
            ),
            (
                f"【下一步验证和改判条件】优先核查：{self.next_verification_and_flip_conditions.lowest_cost_check}"
                f" 改判条件：{fc_txt}。"
            ),
        ]
        if (
            self.risk_growth_dual_path is not None
            and self.risk_growth_dual_path.triggered
            and self.risk_growth_dual_path.defense_path is not None
            and self.risk_growth_dual_path.offense_path is not None
        ):
            dp = self.risk_growth_dual_path.defense_path
            op = self.risk_growth_dual_path.offense_path
            lines.append(
                f"【双路径拍板】{self.risk_growth_dual_path.boss_weight_prompt}\n"
                f"  - {dp.label}：{dp.action_summary}｜利：{dp.expected_benefit}"
                f"｜代：{dp.cost_or_risk}｜红线：{dp.stop_loss_redline}\n"
                f"  - {op.label}：{op.action_summary}｜利：{op.expected_benefit}"
                f"｜代：{op.cost_or_risk}｜红线：{op.stop_loss_redline}"
            )
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "skill_version": self.skill_version,
            "case_id": self.case_id,
            "target_decision": self.target_decision,
            "grain": self.grain.to_dict(),
            "business_chain": [s.to_dict() for s in self.business_chain],
            "mechanism_signature": self.mechanism_signature.to_dict(),
            "data_authenticity": self.data_authenticity,
            "is_business_acceptance": self.is_business_acceptance,
            "model_binding": self.model_binding,
            "read_only": self.read_only,
            "auto_writeback_allowed": self.auto_writeback_allowed,
            "forbidden_automated_actions": list(self.forbidden_automated_actions),
            # 固定五段输出
            "current_judgment": self.current_judgment.to_dict(),
            "case_evidence": {
                "items": [e.to_dict() for e in self.case_evidence],
                "unmapped_records": [u.to_dict() for u in self.unmapped_records],
                "retrieved_mechanism_cases": [c.to_dict() for c in self.retrieved_mechanism_cases],
            },
            "strongest_alternative": self.strongest_alternative.to_dict(),
            "competing_hypotheses": [h.to_dict() for h in self.competing_hypotheses],
            "priority_action": self.priority_action.to_dict(),
            "next_verification_and_flip_conditions": (
                self.next_verification_and_flip_conditions.to_dict()
            ),
            "aligned_metrics": self.aligned_metrics.to_dict(),
            "disclosures": list(self.disclosures),
            "noise_filter": self.noise_filter.to_dict() if self.noise_filter else None,
            "risk_growth_dual_path": (
                self.risk_growth_dual_path.to_dict() if self.risk_growth_dual_path else None
            ),
            "six_dimensions_covered": list(self.six_dimensions_covered),
            "missing_data_blindspots": list(self.missing_data_blindspots),
            "local_model_diagnosis": (
                dict(self.local_model_diagnosis) if self.local_model_diagnosis else None
            ),
            "verified_summary_text": self.render_verified_summary_text(),
            "llm_narrative": self.llm_narrative,
            "llm_narrative_fallback_reason": self.llm_narrative_fallback_reason,
        }
