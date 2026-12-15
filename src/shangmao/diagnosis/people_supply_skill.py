"""人/组织行为维度只读诊断技能（sales_org_incentive_supply_diag）。

复用现有 PostgreSQL FORCE RLS 表（std_assignments / std_sales_orders /
std_sales_order_lines / std_ar_snapshots / v_canonical_customers），零新增迁移，
识别三类纯财务账表极易漏掉的组织供给阻断：
1. 业务员换人/交接断档（assignment_continuity）；
2. 客户高应收诱发的业务员主动降低销售供给（ar_pressure_suppression），
   并强制输出「防守/控风险 vs 进攻/抢增长」双路径请老板拍板权重；
3. 同业务员名下全盘开单/拜访停摆（rep_portfolio_contrast）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.auth.viewer import STAFF_ROLE_SET
from shangmao.diagnosis.chain_evidence import _assert_pg_readonly_transaction
from shangmao.diagnosis.growth_skills import _resolve_visible_store_db
from shangmao.diagnosis.models import (
    AlignedMetrics,
    BusinessChainStage,
    BusinessPosture,
    CaseGrain,
    ChainStageState,
    CompetingHypothesis,
    CurrentJudgment,
    DataAuthenticity,
    DiagnosisReport,
    EvidenceItem,
    FlipCondition,
    MechanismSignature,
    NextVerificationPlan,
    PriorityAction,
    RiskGrowthDualPath,
    UnmappedRecord,
    build_risk_growth_dual_path,
)
from shangmao.diagnosis.skill_spec import (
    DEFAULT_DIAGNOSIS_SKILLS_DIR,
    load_skill_spec,
)

_SPEC_PATH = DEFAULT_DIAGNOSIS_SKILLS_DIR / "sales_org_incentive_supply_diag_v1.yaml"


def _fmt_yuan(cents: int | None) -> str:
    if cents is None:
        return "待核"
    return f"{Decimal(cents) / Decimal(100):.2f}元"


def _safe_rec_id(prefix: str, raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", raw).strip("-")
    if not cleaned:
        cleaned = "NA"
    return f"{prefix}-{cleaned[-20:]}"


def build_people_supply_dual_path(
    *,
    business_posture: BusinessPosture = "unspecified",
    conflict_type: str = "rep_suppression_vs_bad_debt_risk",
) -> RiskGrowthDualPath:
    """构建高应收诱发业务员主动控供时的防守/进攻双路径拍板卡（绝不替老板暗中定偏好）。"""
    return build_risk_growth_dual_path(
        conflict_type=conflict_type,
        business_posture=business_posture,
    )


@dataclass(frozen=True)
class PeopleSupplyCaseInput:
    """人/组织行为与主动控供诊断输入（全整型分或 Decimal，严守 NULL != 0）。"""

    case_id: str
    grain: CaseGrain
    current_rep_user_id: str | None
    assignment_changed_within_days: int | None
    prior_rep_user_id: str | None
    store_baseline_orders: int
    store_current_orders: int
    days_since_last_store_order: int | None
    rep_other_active_stores_baseline: int
    rep_other_active_stores_current: int
    ar_balance_cents: int | None = None
    credit_limit_cents: int | None = None
    baseline_monthly_sales_cents: int | None = None
    visit_records_available: bool = False
    business_posture: BusinessPosture = "unspecified"
    evidence_items: tuple[EvidenceItem, ...] = ()
    unmapped_records: tuple[UnmappedRecord, ...] = ()
    data_authenticity: DataAuthenticity = "erp_plus_terminal_live"
    baseline_window_days: int | None = None
    current_window_days: int | None = None
    extra_disclosures: tuple[str, ...] = ()


def diagnose_sales_org_incentive_supply(
    inp: PeopleSupplyCaseInput,
    *,
    role: str = "boss",
    order_drop_ratio: Decimal = Decimal("0.50"),
    ar_pressure_credit_ratio: Decimal = Decimal("0.80"),
    skill_version_override: str | None = None,
) -> DiagnosisReport:
    """诊断业务员换人断档、高应收主动降低销售供给与片区停摆（严格只读、Verifier 2.0 溯源）。"""
    spec = load_skill_spec(_SPEC_PATH)
    g = inp.grain
    hide_fin_amounts = role not in {"boss", "finance", "admin"}

    # 确定性计算指标（全 Decimal/整型，严守 NULL != 0）
    if inp.store_baseline_orders > 0:
        if (
            inp.baseline_window_days is not None
            and inp.current_window_days is not None
            and inp.baseline_window_days > 0
            and inp.current_window_days > 0
        ):
            base_rate = Decimal(inp.store_baseline_orders) / Decimal(inp.baseline_window_days)
            cur_rate = Decimal(inp.store_current_orders) / Decimal(inp.current_window_days)
            order_retention: Decimal | None = (
                (cur_rate / base_rate).quantize(Decimal("0.0001"))
                if base_rate > Decimal("0")
                else None
            )
        else:
            order_retention = (
                Decimal(inp.store_current_orders) / Decimal(inp.store_baseline_orders)
            ).quantize(Decimal("0.0001"))
    else:
        order_retention = None
    rep_other_retention: Decimal | None = (
        (
            Decimal(inp.rep_other_active_stores_current)
            / Decimal(inp.rep_other_active_stores_baseline)
        ).quantize(Decimal("0.0001"))
        if inp.rep_other_active_stores_baseline > 0
        else None
    )
    ar_to_credit_ratio: Decimal | None = (
        (Decimal(inp.ar_balance_cents) / Decimal(inp.credit_limit_cents)).quantize(
            Decimal("0.0001")
        )
        if (
            inp.ar_balance_cents is not None
            and inp.credit_limit_cents is not None
            and inp.credit_limit_cents > 0
        )
        else None
    )
    ar_to_monthly_sales: Decimal | None = (
        (Decimal(inp.ar_balance_cents) / Decimal(inp.baseline_monthly_sales_cents)).quantize(
            Decimal("0.01")
        )
        if (
            inp.ar_balance_cents is not None
            and inp.baseline_monthly_sales_cents is not None
            and inp.baseline_monthly_sales_cents > 0
        )
        else None
    )

    eff_drop_ratio = max(Decimal("0.30"), min(Decimal("0.70"), order_drop_ratio))
    eff_ar_ratio = max(Decimal("0.65"), min(Decimal("0.95"), ar_pressure_credit_ratio))
    store_order_dropped = (
        order_retention is not None and order_retention <= eff_drop_ratio
    )
    handover_recent = (
        inp.assignment_changed_within_days is not None
        and inp.assignment_changed_within_days <= 30
        and (inp.prior_rep_user_id is not None or inp.store_baseline_orders >= 2)
    )
    ar_high_pressure = bool(
        (ar_to_credit_ratio is not None and ar_to_credit_ratio >= eff_ar_ratio)
        or (ar_to_monthly_sales is not None and ar_to_monthly_sales >= Decimal("1.50"))
    )
    rep_others_healthy = (
        rep_other_retention is not None and rep_other_retention > Decimal("0.50")
    )
    rep_others_stalled = (
        inp.rep_other_active_stores_baseline >= 2
        and rep_other_retention is not None
        and rep_other_retention <= Decimal("0.50")
    )

    # 业务链四环状态
    assign_state: ChainStageState
    if inp.current_rep_user_id is None:
        assign_state = "unknown_pending"
        assign_sum = "缺少当前有效业务员归属记录（std_assignments 待核）"
    elif handover_recent:
        assign_state = "fail"
        prior_txt = f"（原业务员 {inp.prior_rep_user_id}）" if inp.prior_rep_user_id else ""
        assign_sum = (
            f"当前归属 {inp.current_rep_user_id}{prior_txt}，近期完成归属变更，"
            f"处于 {inp.assignment_changed_within_days} 天交接敏感窗内"
        )
    else:
        assign_state = "pass"
        assign_sum = f"当前归属业务员 {inp.current_rep_user_id} 稳定，近期未见换人变动"

    cadence_state: ChainStageState
    if inp.store_baseline_orders < 2:
        cadence_state = "unknown_pending"
        cadence_sum = f"基期有效确认单仅 {inp.store_baseline_orders} 笔，历史节奏基线不足（待核）"
    elif store_order_dropped:
        cadence_state = "fail"
        cadence_sum = (
            f"基期有效单 {inp.store_baseline_orders} 笔，近期降至 {inp.store_current_orders} 笔"
            + (
                f"（距最近下单 {inp.days_since_last_store_order} 天）"
                if inp.days_since_last_store_order is not None
                else ""
            )
        )
    else:
        cadence_state = "pass"
        cadence_sum = (
            f"基期 {inp.store_baseline_orders} 笔、近期 {inp.store_current_orders} 笔，"
            "开单供给节奏平稳"
        )

    ar_state: ChainStageState
    if inp.ar_balance_cents is None:
        ar_state = "unknown_pending"
        ar_sum = "未接入最新应收快照（无法核实是否受高应收压力影响）"
    elif ar_high_pressure:
        ar_state = "fail"
        ar_sum = (
            "门店存在待财务核对的高应收压力提示"
            if hide_fin_amounts
            else (
                f"最新应收余额 {_fmt_yuan(inp.ar_balance_cents)} 处于高压力区"
                + (
                    f"（授信上限 {_fmt_yuan(inp.credit_limit_cents)}）"
                    if inp.credit_limit_cents is not None
                    else ""
                )
            )
        )
    else:
        ar_state = "pass"
        ar_sum = (
            "未见明显高应收压力提示"
            if hide_fin_amounts
            else f"最新应收余额 {_fmt_yuan(inp.ar_balance_cents)}，未达高应收压迫线"
        )

    contrast_state: ChainStageState
    if inp.rep_other_active_stores_baseline <= 0:
        contrast_state = "unknown_pending"
        contrast_sum = "该业务员名下缺少其他活跃参照门店（横向对照待核）"
    elif rep_others_stalled:
        contrast_state = "fail"
        contrast_sum = (
            f"同业务员名下其他活跃店从 {inp.rep_other_active_stores_baseline} 家"
            f"降至 {inp.rep_other_active_stores_current} 家（整条路线供给同步收缩）"
        )
    else:
        contrast_state = "pass"
        contrast_sum = (
            f"同业务员名下其他活跃店保持 {inp.rep_other_active_stores_current}/"
            f"{inp.rep_other_active_stores_baseline} 家正常开单（具备选择性对照特征）"
        )

    chain = (
        BusinessChainStage("assignment_continuity", "归属与换人交接核查", assign_state, assign_sum),
        BusinessChainStage("order_cadence_gap", "目标门店开单节奏核查", cadence_state, cadence_sum),
        BusinessChainStage("ar_pressure_suppression", "高应收与主动控供核查", ar_state, ar_sum),
        BusinessChainStage(
            "rep_portfolio_contrast", "同业务员其他客户对照", contrast_state, contrast_sum
        ),
    )

    blindspots: list[str] = []
    if not inp.visit_records_available:
        blindspots.append("ERP 未接入外勤 GPS 拜访打卡与沟通日志，无法直接区分未上门与上门未成交")
    if inp.ar_balance_cents is None:
        blindspots.append("缺失最新应收账龄快照，暂无法确认业务员是否受坏账追责顾虑影响")
    if inp.credit_limit_cents is None:
        blindspots.append("缺失单店授信额度配置，高应收判定依赖基期月均销售倍比参考")
    if inp.rep_other_active_stores_baseline <= 0:
        blindspots.append("同业务员其他在服务门店样本不足，无法完成跨店选择性控供对照")

    dual_path: RiskGrowthDualPath | None = None
    hypotheses: tuple[CompetingHypothesis, ...]

    # 分流判断
    if assign_state == "unknown_pending" or cadence_state == "unknown_pending":
        fault_stage = "pending_verification"
        judgment = CurrentJudgment(
            status="provisional_insufficient_data",
            fault_stage=fault_stage,
            headline="业务员归属或基期开单样本不足，暂标待核（不妄断人员失职）",
            summary=(
                f"{g.store_display_name}当前缺少有效归属记录或基期有效订单不足"
                f"（基期 {inp.store_baseline_orders} 笔），暂不足以判定换人断档或主动控供。"
            ),
            is_provisional=True,
            provisional_reason="缺少 std_assignments 归属或足够基期订单样本",
        )
        hypotheses = (
            CompetingHypothesis(
                "H-PS-INSUFF",
                "台账归属或历史基数不足（先补齐再定责）",
                "pending_verification",
                "verify_assignment_master",
                "没有可靠业务员归属或历史节奏基线时，任何人员问责都容易误伤一线。",
                "补齐 std_assignments 归属关系与完整订单流水后即可明确责任链。",
                "补齐后显示业务员稳定且下单正常，则无需组织干预。",
                "先由运营核对门店归属业务员台账与近期开单状态。",
                "low",
                is_primary=True,
            ),
            CompetingHypothesis(
                "H-PS-FIELD",
                "线下非系统交接或口头代管（需主管电话核实）",
                "assignment_continuity",
                "supervisor_verify_handover",
                "部分商贸公司人员变动未及时录入系统，导致系统看似无归属。",
                "主管核实后发现门店确实在交接空窗期无人跟进。",
                "门店表示当前业务员按期拜访且仅因季节淡季暂未补货。",
                "主管电话抽查门店老板确认近期业务员对接人。",
                "low",
            ),
        )
        priority_action = PriorityAction(
            "verify_assignment_master",
            "先补齐门店业务员归属台账（暂不下达人员问责）",
            "ops",
            "low",
            False,
            "请运营先核对并补齐该门店的专属业务员归属与交接日期，核清后再跑组织供给排查。",
            "避免在归属台账缺失时误判业务员漏访或主动控供。",
        )
        next_plan = NextVerificationPlan(
            "核对 std_assignments 归属记录与近期有效拜访人员。",
            "ops",
            "low",
            ("补齐业务员归属表", "核实近期是否发生口头换区"),
            (
                FlipCondition(
                    "归属补齐后证实近期换人或高应收下选择性断供",
                    "组织供给阻断",
                    "转入交接补位或老板风险/增长双路径拍板",
                ),
            ),
        )
    elif not store_order_dropped:
        fault_stage = "none_detected"
        judgment = CurrentJudgment(
            status="hold_no_action",
            fault_stage=fault_stage,
            headline="开单供给节奏正常，未见业务员断档或主动控供，建议先不处理",
            summary=(
                f"{g.store_display_name}由 {inp.current_rep_user_id} 负责，"
                f"基期 {inp.store_baseline_orders} 笔、近期 {inp.store_current_orders} 笔，"
                "未见组织供给收缩，暂无需管理干预。"
            ),
            is_provisional=False,
        )
        hypotheses = (
            CompetingHypothesis(
                "H-PS-NORMAL",
                "供给节奏健康（先不处理）",
                "none_detected",
                "hold_no_action",
                "目标门店订单频次保持在基线水平，未呈现人员阻断特征。",
                "继续按既有路线正常跟进并保持回款同步。",
                "后续单店出现连续断单或高应收未回款则重新触发排查。",
                "按常规周报观察即可，无需额外派查。",
                "low",
                is_primary=True,
            ),
            CompetingHypothesis(
                "H-PS-FUTURE-AR",
                "高应收潜伏风险（暂未影响开单但需财务关注）",
                "ar_pressure_suppression",
                "monitor_ar_exposure",
                "即便当下仍在正常开单，若应收已处高位仍可能在下周期诱发锁单或控供。",
                "财务对账发现账龄拉长、回款滞后。",
                "财务确认近期回款同步且无超期欠款。",
                "财务按常规账期表复核回款节点。",
                "low",
            ),
        )
        priority_action = PriorityAction(
            "hold_no_action",
            "先不处理（维持常规跟进，避免过度干预）",
            "boss",
            "low",
            True,
            "当前未发现换人断档或业务员主动减供证据，建议先不处理，保持正常业务节奏。",
            "对健康门店强行介入只会增加一线沟通成本与形式主义汇报。",
        )
        next_plan = NextVerificationPlan(
            "无需额外动作，按常规周期监测开单与回款同步度。",
            "ops",
            "low",
            (),
            (
                FlipCondition(
                    "下周期开单频次腰斩且同业务员其他客户正常",
                    "高应收主动控供或交接断档",
                    "立即触发主管介入核查",
                ),
            ),
        )
    elif handover_recent:
        fault_stage = "assignment_continuity"
        judgment = CurrentJudgment(
            status="supported",
            fault_stage=fault_stage,
            headline="疑似业务员换人交接断档导致开单骤降（优先补交接而非降价）",
            summary=(
                f"{g.store_display_name}在归属变更后 {inp.assignment_changed_within_days} 天内，"
                f"开单从基期 {inp.store_baseline_orders} 笔降至 {inp.store_current_orders} 笔，"
                "高度指向新老业务员交接空窗或客情未衔接。"
            ),
            is_provisional=not inp.visit_records_available,
            provisional_reason=(
                "缺外勤拜访日志，需主管核实新业务员是否已完成首次上门交接"
                if not inp.visit_records_available
                else None
            ),
        )
        hypotheses = (
            CompetingHypothesis(
                "H-PS-HANDOVER",
                "业务员换人交接断档（优先安排联合交接回访）",
                "assignment_continuity",
                "supervisor_handover_revisit",
                "归属变更时间与门店开单骤降窗口高度重合，常见于新人未认熟门店或漏排拜访路线。",
                "核查发现新业务员尚未完成首访或未交接门店历史订货组合。",
                "新业务员已多次按期上门且店主明确转向竞品或关店。",
                "由业务主管向新业务员与店主双向核实近期对接记录。",
                "low",
                is_primary=True,
            ),
            CompetingHypothesis(
                "H-PS-AR-OR-COMP",
                "旧账纠纷或竞品趁换人切货（需核实真实拒单原因）",
                "ar_pressure_suppression",
                "verify_ar_and_competitor",
                "老业务员离职前可能遗留退货/对账纠纷，或竞品趁人员变动低价抢位。",
                "店主反馈存在未结旧账或竞品已给出搭赠政策。",
                "店主反馈仅因无人联系补货且货架确有空缺。",
                "主管随新业务员联合回访时同步核对旧账单与货架竞品。",
                "low",
            ),
        )
        priority_action = PriorityAction(
            "supervisor_handover_revisit",
            "安排主管带新业务员完成交接核实与首访补位",
            "ops",
            "low",
            False,
            (
                f"请主管核对 {inp.current_rep_user_id} 对 {g.store_display_name} 的交接台账与"
                "拜访路线，安排联合回访衔接客情，暂不盲目给特价。"
            ),
            "换人断档只需补足对接即可低成本恢复，乱降价会永久破坏价盘。",
        )
        next_plan = NextVerificationPlan(
            "主管尽快电话核实新业务员是否完成交接首访及门店缺货情况。",
            "ops",
            "low",
            ("核实新业务员拜访记录", "核对是否存在老业务遗留退货/对账争议"),
            (
                FlipCondition(
                    "新业务员已按期拜访但门店明确因旧欠不敢要货或竞品买断",
                    "高应收控供或竞品切货",
                    "转入财务对账/老板双路径决策或针对性反击",
                ),
            ),
        )
    elif ar_high_pressure and (rep_others_healthy or contrast_state == "unknown_pending"):
        fault_stage = "ar_pressure_suppression"
        dual_path = build_people_supply_dual_path(business_posture=inp.business_posture)
        ar_desc = (
            "高应收压力区"
            if hide_fin_amounts
            else f"应收余额 {_fmt_yuan(inp.ar_balance_cents)} 处于高压力区"
        )
        judgment = CurrentJudgment(
            status="supported" if rep_others_healthy else "provisional_insufficient_data",
            fault_stage=fault_stage,
            headline="高应收压力下疑似业务员主动降低销售供给（请老板拍板防守/进攻权重）",
            summary=(
                f"{g.store_display_name}（归属 {inp.current_rep_user_id}）在{ar_desc}，"
                f"开单从基期 {inp.store_baseline_orders} 笔降至 {inp.store_current_orders} 笔；"
                + (
                    f"但同一业务员名下其他活跃门店仍保持 {inp.rep_other_active_stores_current}/"
                    f"{inp.rep_other_active_stores_baseline} 家正常开单，"
                    "呈现明显的选择性减供/畏难控供信号。"
                    if rep_others_healthy
                    else (
                        "因同业务员其他客户对照样本不足，需主管向业务员核实"
                        "是否因坏账追责主动减供。"
                    )
                )
            ),
            is_provisional=not (rep_others_healthy and inp.visit_records_available),
            provisional_reason=(
                "缺外勤拜访日志，需向业务员与财务核实属主动畏难减供还是财务已口头停供"
                if not inp.visit_records_available
                else None
            ),
        )
        hypotheses = (
            CompetingHypothesis(
                "H-PS-REP-SUPPRESS",
                "因高应收与坏账追责顾虑，业务员主动降低销售供给",
                "ar_pressure_suppression",
                "boss_dual_path_credit_supply",
                "业务员名下其他客户活跃正常，唯独高应收老客开单骤降，高度符合怕担坏账责或回款提成拿不到而主动漏访/控供的行为激励机制。",
                "与业务员访谈证实因旧欠未清不敢推货或不敢主动拜访。",
                "财务证实系统早已硬锁单且业务员多次申请放货被拒，或客户自身停业。",
                "主管先向业务员核实最近是否因应收顾虑主动减少了该店推货与拜访。",
                "low",
                is_primary=True,
            ),
            CompetingHypothesis(
                "H-PS-CLIENT-DISTRESS",
                "客户自身经营恶化无力回款（主动控供实为合理避险）",
                "order_cadence_gap",
                "finance_credit_freeze_review",
                "若该门店现金流已枯竭或准备关店，业务员不敢继续放货反而是正确避险，强逼冲量会酿成死账。",
                "财务对账发现该客户对多家供应商同步拖欠或门店客流明显萎缩。",
                "门店经营客流健康、仅因单笔对账/返利未核清暂压尾款。",
                "财务核查近期回款履约率并由主管实地核实门店经营水位。",
                "low",
            ),
        )
        priority_action = PriorityAction(
            "boss_dual_path_credit_supply",
            "先核实减供真因并由老板拍板防守/进攻双路径权重（严禁直接强压或自动锁单）",
            "boss",
            "low",
            False,
            "先由主管与财务快速对齐该店应收账龄和业务员未供原因，再由老板在防守控风险与设封顶敞口恢复供货之间拍板权重。",
            "此案本质是保现金与抢增长的价值权衡叠加激励机制错位，必须先明权责再执行。",
        )
        next_plan = NextVerificationPlan(
            "主管向业务员核实未开单原因，并由财务核对账龄与回款意愿。",
            "boss",
            "low",
            (
                "核实业务员是否因坏账追责或提成机制主动减供",
                "核实门店现金流与对账争议实情",
            ),
            (
                FlipCondition(
                    "门店经营健康且确系业务员因旧欠顾虑主动不敢供",
                    "激励错位导致主动控供",
                    "由老板核定封顶额度与新旧账分离考核后恢复供货",
                ),
                FlipCondition(
                    "门店经营恶化且多家拖欠无回款能力",
                    "高危坏账风险客户",
                    "执行防守路径，暂停赊销先追回款",
                ),
            ),
        )
    elif rep_others_stalled:
        fault_stage = "rep_portfolio_contrast"
        judgment = CurrentJudgment(
            status="supported",
            fault_stage=fault_stage,
            headline="同业务员名下多家门店同步掉单，指向片区拜访/开单整体停摆",
            summary=(
                f"{g.store_display_name}开单从 {inp.store_baseline_orders} 笔降至 "
                f"{inp.store_current_orders} 笔，且责任业务员 {inp.current_rep_user_id} 名下"
                f"其他活跃店同步从 {inp.rep_other_active_stores_baseline} 家降至 "
                f"{inp.rep_other_active_stores_current} 家，"
                "非单店孤立问题，需排查该业务员出勤、路线执行或片区激励卡点。"
            ),
            is_provisional=not inp.visit_records_available,
            provisional_reason=(
                "缺外勤打卡日志，需主管核查实际出勤与片区共性外部冲击"
                if not inp.visit_records_available
                else None
            ),
        )
        hypotheses = (
            CompetingHypothesis(
                "H-PS-REP-STALL",
                "业务员整体拜访/开单执行停摆或意欲离职",
                "rep_portfolio_contrast",
                "supervisor_rep_route_audit",
                "同一业务员名下多店同步萎缩，典型源于人员懈怠、准备离职、形式主义摆拍或考核指标失真。",
                "核查发现该业务员近期拜访量与开单覆盖率同步断崖，而相邻片区正常。",
                "相邻片区其他业务员在同期也出现同等幅度下滑（属区域共性外部冲击）。",
                "对比相邻片区同业态业务员同期活跃店数，并与该业务员面谈复盘路线。",
                "low",
                is_primary=True,
            ),
            CompetingHypothesis(
                "H-PS-AREA-EXTERNAL",
                "该片区出现共性外部冲击（修路/天气/竞品区域大促）",
                "order_cadence_gap",
                "check_regional_external_shock",
                "若整个片区集中遭遇极端天气、市政封路或竞品倾销，也会表现为单业务员全片区掉单。",
                "抽查多家门店均反馈同期客流骤降或竞品低价冲击。",
                "抽查门店反馈货架缺货但近期未见业务员上门。",
                "电话抽查该片区多家平时稳定的活跃老店。",
                "low",
            ),
        )
        priority_action = PriorityAction(
            "supervisor_rep_route_audit",
            "由主管抽查该片区多家老店并与业务员核对拜访路线",
            "ops",
            "low",
            False,
            (
                f"请业务主管先抽查 {inp.current_rep_user_id} 片区多家稳健老店核实近期上门与"
                "缺货情况，再与相邻片区对照排查人员或激励问题。"
            ),
            "先通过电话抽查区分个人停摆与片区外部冲击，成本最低且不误伤员工。",
        )
        next_plan = NextVerificationPlan(
            "抽查该业务员片区多家老店并与相邻片区业务员同期活跃度对照。",
            "ops",
            "low",
            ("抽查多家老店确认实际拜访频次", "对照相邻片区同期开单趋势"),
            (
                FlipCondition(
                    "相邻片区同步大跌且门店证实外部大促/天气影响",
                    "区域外部环境冲击",
                    "转入区域渠道与排噪基线分析而非个人问责",
                ),
            ),
        )
    else:
        fault_stage = "order_cadence_gap"
        judgment = CurrentJudgment(
            status="provisional_insufficient_data",
            fault_stage=fault_stage,
            headline="单店开单下滑但未见换人或高应收控供证据，建议转查终端动销或竞品",
            summary=(
                f"{g.store_display_name}开单从基期 {inp.store_baseline_orders} 笔降至 "
                f"{inp.store_current_orders} 笔，"
                f"归属业务员 {inp.current_rep_user_id} 稳定且未见高应收压迫与全片区停摆，"
                "组织供给侧暂未发现主因，需转查假流失其他环节或终端动销。"
            ),
            is_provisional=True,
            provisional_reason="人/组织维度未命中强阻断，需补查退货、压货消化或终端竞品证据",
        )
        hypotheses = (
            CompetingHypothesis(
                "H-PS-NON-ORG",
                "非人员供给阻断（系压货消化、退货未闭环或终端动销/竞品原因）",
                "order_cadence_gap",
                "cross_check_churn_and_terminal",
                "业务员归属稳定、客户应收不高且同业务员其他店正常，主因大概率不在组织控供。",
                "联动核查发现存在上单压货、退货纠纷或终端陈列/竞品切货。",
                "抽查门店证实业务员挑肥拣瘦已长期漏访该店。",
                "联动查看门店假流失（退货/压货）或让主管抽查门店确认最近上门时间。",
                "low",
                is_primary=True,
            ),
            CompetingHypothesis(
                "H-PS-CHERRY-PICK",
                "业务员挑肥拣瘦隐性漏访小店（系统无打卡时易潜伏）",
                "assignment_continuity",
                "supervisor_spot_check_visit",
                "纯按销售额提成时，业务员可能优先服务大店而隐性放弃小额老店。",
                "门店老板反馈已超过常规周期未见业务员联系。",
                "门店确认业务员有正常联系，只是店内存货未卖完。",
                "电话抽查门店老板确认最近联系时间与库存消化进度。",
                "low",
            ),
        )
        priority_action = PriorityAction(
            "cross_check_churn_and_terminal",
            "联动排查退货/压货与抽查门店近期联系记录（暂不问责）",
            "ops",
            "low",
            False,
            "组织与应收侧未见强异常，建议联动核查近期退货/上单压货，并电话确认门店最近是否收到业务员跟进。",
            "先排除非人员因素与隐性漏访，避免错位追责。",
        )
        next_plan = NextVerificationPlan(
            "核查该店近期退货/上单压货记录，并向门店确认最近联系时间。",
            "ops",
            "low",
            ("核实门店近期是否收到业务员跟进", "联动排查退货与压货消化"),
            (
                FlipCondition(
                    "门店证实长期无人跟进且货架缺货",
                    "业务员挑肥拣瘦隐性漏访",
                    "纳入公域池流转或主管调整拜访路线",
                ),
            ),
        )

    extra_facts: dict[str, Any] = {
        "store_baseline_orders": inp.store_baseline_orders,
        "store_current_orders": inp.store_current_orders,
        "rep_other_active_stores_baseline": inp.rep_other_active_stores_baseline,
        "rep_other_active_stores_current": inp.rep_other_active_stores_current,
    }
    if inp.current_rep_user_id:
        extra_facts["current_rep_user_id"] = inp.current_rep_user_id
    if inp.prior_rep_user_id:
        extra_facts["prior_rep_user_id"] = inp.prior_rep_user_id
    if inp.assignment_changed_within_days is not None:
        extra_facts["assignment_changed_within_days"] = inp.assignment_changed_within_days
    if inp.days_since_last_store_order is not None:
        extra_facts["days_since_last_store_order"] = inp.days_since_last_store_order
    if not hide_fin_amounts and inp.ar_balance_cents is not None:
        extra_facts["ar_balance_cents"] = inp.ar_balance_cents
        extra_facts["ar_balance_yuan"] = (
            Decimal(inp.ar_balance_cents) / Decimal(100)
        ).quantize(Decimal("0.01"))
    if not hide_fin_amounts and inp.credit_limit_cents is not None:
        extra_facts["credit_limit_cents"] = inp.credit_limit_cents
        extra_facts["credit_limit_yuan"] = (
            Decimal(inp.credit_limit_cents) / Decimal(100)
        ).quantize(Decimal("0.01"))

    sig = MechanismSignature(
        skill_id=spec.skill_id,
        broken_stage=fault_stage,
        stage_vector={s.stage_id: s.state for s in chain},
        channel_pattern=g.channel_pattern,
        has_unmapped_gap=bool(inp.unmapped_records),
    )
    disclosures = [
        "本诊断聚焦人/组织行为与高应收供给交叉取证，严格只读，绝不自动停发、改激励或问责人员。"
    ]
    if not inp.visit_records_available:
        disclosures.append(
            "当前 ERP 未接入外勤 GPS 拜访日志，关于业务员是否实际到店须由主管低成本抽查确认。"
        )
    if inp.data_authenticity == "simulated":
        disclosures.append("当前为模拟数据流程验证，不可替代真实账本业务验收。")
    disclosures.extend(inp.extra_disclosures)

    return DiagnosisReport(
        skill_id=spec.skill_id,
        skill_version=skill_version_override or spec.version,
        case_id=inp.case_id,
        target_decision=spec.target_decision,
        grain=g,
        business_chain=chain,
        mechanism_signature=sig,
        data_authenticity=inp.data_authenticity,
        is_business_acceptance=False,
        model_binding="deterministic_only",
        current_judgment=judgment,
        case_evidence=inp.evidence_items,
        unmapped_records=inp.unmapped_records,
        retrieved_mechanism_cases=(),
        strongest_alternative=hypotheses[1],
        competing_hypotheses=hypotheses,
        priority_action=priority_action,
        next_verification_and_flip_conditions=next_plan,
        aligned_metrics=AlignedMetrics(),
        disclosures=tuple(disclosures),
        extra_verifier_facts=extra_facts,
        risk_growth_dual_path=dual_path,
        six_dimensions_covered=("人", "客", "财"),
        missing_data_blindspots=tuple(blindspots),
    )


def diagnose_people_supply_from_db(
    session: Session,
    tenant_id: str,
    *,
    case_id: str,
    store_canonical_key: str,
    as_of_date: date,
    role: str = "boss",
    recent_days: int = 30,
    baseline_days: int = 60,
    credit_limit_cents: int | None = None,
    business_posture: BusinessPosture = "unspecified",
    as_known_at: datetime | None = None,
) -> DiagnosisReport:
    """复用现有 PostgreSQL FORCE RLS 表执行「人/组织行为与主动控供」只读诊断。"""
    if role not in STAFF_ROLE_SET:
        raise PermissionError(
            f"403: 当前岗位（{role}）无权执行业务员供给与应收压力交叉诊断"
            "（仅限管理/财务/运营/供应链）"
        )
    _assert_pg_readonly_transaction(session)

    # 1) 复用统一门店解析（支持 canonical_key / external_code + FORCE RLS 隔离）
    ck, store_name, cids, _cooler = _resolve_visible_store_db(
        session, tenant_id, store_canonical_key
    )

    rec_days = max(7, min(int(recent_days), 90))
    base_days = max(14, min(int(baseline_days), 180))
    cur_start = as_of_date - timedelta(days=rec_days - 1)
    base_end = cur_start
    base_start = base_end - timedelta(days=base_days)

    ev_list: list[EvidenceItem] = []

    # 2) 查询 std_assignments 归属历史（支持双时间轴 as_known_at 防历史回测穿越）
    if as_known_at is not None:
        from shangmao.ontology.event_store import query_assignments_bitemporal

        assign_rows: list[Any] = query_assignments_bitemporal(
            session,
            tenant_id,
            customer_ids=cids,
            business_date=as_of_date,
            as_known_at=as_known_at,
            include_history=True,
        )[:5]
    else:
        assign_rows = list(
            session.execute(
                text(
                    """
                    SELECT assignment_id, rep_user_id, valid_from, valid_to
                    FROM std_assignments
                    WHERE tenant_id = :t
                      AND customer_id = ANY(:cids)
                      AND valid_from <= :aod
                    ORDER BY valid_from DESC, assignment_id DESC
                    LIMIT 5
                    """
                ),
                {"t": tenant_id, "cids": cids, "aod": as_of_date},
            )
            .mappings()
            .all()
        )
    current_rep: str | None = None
    prior_rep: str | None = None
    changed_within_days: int | None = None
    if assign_rows:
        # 找当前有效归属（valid_to IS NULL 或 valid_to >= as_of_date）
        active_row = next(
            (r for r in assign_rows if r["valid_to"] is None or r["valid_to"] >= as_of_date),
            None,
        )
        if active_row is not None:
            current_rep = str(active_row["rep_user_id"])
            vf: date = active_row["valid_from"]
            ev_list.append(
                EvidenceItem(
                    "EV-PS-ASSIGN",
                    "assignment_continuity",
                    "std_assignments",
                    f"ASG-{int(active_row['assignment_id'])}",
                    vf,
                    f"erp://std_assignments/{int(active_row['assignment_id'])}",
                    f"当前归属业务员 {current_rep}（生效日 {vf.isoformat()}）",
                )
            )
            for prev in assign_rows:
                if str(prev["rep_user_id"]) != current_rep:
                    prior_rep = str(prev["rep_user_id"])
                    break
            days_since_vf = (as_of_date - vf).days
            if prior_rep is not None or days_since_vf <= 30:
                changed_within_days = days_since_vf

    # 2b) 与 L1 卡 3 共用唯一归属漂移探针（豁免内勤集中录单，排除 name_fallback 与未归一员工；
    # 双时间轴回测 as_known_at 模式下跳过实时主档别名漂移探针，严防未来信息穿越）
    if as_known_at is None:
        from shangmao.ontology.discovery_probes import probe_ownership_alignment

        drift_probe = probe_ownership_alignment(
            session,
            tenant_id,
            as_of_date=as_of_date,
            window_days=base_days + rec_days,
            limit=5,
            customer_ids=cids,
        )
        if drift_probe["items"]:
            top_drift = drift_probe["items"][0]
            ev_list.append(
                EvidenceItem(
                    "EV-PS-ACTOR-DRIFT",
                    "assignment_continuity",
                    "std_sales_order_actors",
                    _safe_rec_id("DRIFT", ck),
                    as_of_date,
                    f"erp://std_sales_order_actors/{ck}",
                    (
                        f"名义归属 {', '.join(top_drift['nominal_reps'])}，"
                        f"但近窗实际主要开单人为 {top_drift['actual_rep']}"
                        f"（{int(top_drift['drift_order_count'])} 笔）"
                    ),
                )
            )

    # 3) 目标门店基期与近期确认订单节奏 + 基期月均销售额
    def _store_order_stats(
        d0: date, d1_excl: date
    ) -> tuple[int, int, str | None, date | None, int]:
        row = (
            session.execute(
                text(
                    """
                    WITH rev_order AS (
                        SELECT rv.original_doc_id,
                               COALESCE(
                                   SUM(CASE WHEN rl.line_id IS NOT NULL AND NOT rl.is_free_gift
                                            THEN rl.base_qty ELSE 0 END),
                                   0
                               ) AS rev_qty,
                               COALESCE(
                                   SUM(CASE WHEN rl.line_id IS NOT NULL AND NOT rl.is_free_gift
                                            THEN rl.trade_qty * rl.trade_unit_price_cents
                                            ELSE 0 END),
                                   0
                               ) AS rev_amt,
                               BOOL_OR(rl.line_id IS NULL) AS has_header_rev
                        FROM std_sales_orders rv
                        LEFT JOIN std_sales_order_lines rl ON rl.order_id = rv.order_id
                        WHERE rv.tenant_id = :t AND rv.is_reversal
                          AND rv.order_status = 'confirmed'
                          AND rv.original_doc_id IS NOT NULL
                          AND rv.business_date < :d1
                        GROUP BY rv.original_doc_id
                    ),
                    orig AS (
                        SELECT o.order_id, o.doc_no, o.business_date,
                               SUM(CASE WHEN NOT l.is_free_gift THEN l.base_qty ELSE 0 END)
                                   AS orig_qty,
                               SUM(CASE WHEN NOT l.is_free_gift
                                        THEN l.trade_qty * l.trade_unit_price_cents
                                        ELSE 0 END) AS orig_amt
                        FROM std_sales_orders o
                        JOIN std_sales_order_lines l ON l.order_id = o.order_id
                        WHERE o.tenant_id = :t
                          AND o.order_status = 'confirmed'
                          AND NOT o.is_reversal
                          AND COALESCE(o.delivery_store_id, o.billing_customer_id) = ANY(:cids)
                          AND o.business_date >= :d0 AND o.business_date < :d1
                        GROUP BY o.order_id, o.doc_no, o.business_date
                    ),
                    eff AS (
                        SELECT o.order_id, o.doc_no, o.business_date,
                               GREATEST(o.orig_amt - COALESCE(rv.rev_amt, 0), 0) AS amt_cents,
                               (o.orig_amt < COALESCE(rv.rev_amt, 0)) AS amt_over_rev
                        FROM orig o
                        LEFT JOIN rev_order rv ON rv.original_doc_id = o.order_id
                        WHERE o.orig_qty > 0
                          AND NOT COALESCE(rv.has_header_rev, FALSE)
                          AND COALESCE(rv.rev_qty, 0) < o.orig_qty
                    )
                    SELECT COUNT(*) AS cnt,
                           COALESCE(SUM(amt_cents), 0) AS amt_cents,
                           (ARRAY_AGG(doc_no ORDER BY business_date DESC, order_id DESC))[1]
                               AS last_doc,
                           MAX(business_date) AS last_date,
                           COUNT(*) FILTER (WHERE amt_over_rev) AS over_rev_cnt
                    FROM eff
                    """
                ),
                {"t": tenant_id, "cids": cids, "d0": d0, "d1": d1_excl},
            )
            .mappings()
            .one()
        )
        return (
            int(row["cnt"] or 0),
            int(Decimal(str(row["amt_cents"] or 0))),
            str(row["last_doc"]) if row["last_doc"] else None,
            row["last_date"],
            int(row["over_rev_cnt"] or 0),
        )

    base_ord_cnt, base_sales_cents, base_doc, base_last_dt, base_over_rev = _store_order_stats(
        base_start, base_end
    )
    cur_ord_cnt, _cur_sales_cents, cur_doc, cur_last_dt, cur_over_rev = _store_order_stats(
        cur_start, as_of_date + timedelta(days=1)
    )
    ps_extra_discs: list[str] = []
    if base_over_rev + cur_over_rev > 0:
        ps_extra_discs.append(
            f"存在 {base_over_rev + cur_over_rev} 笔部分红冲订单的冲销金额高于原单金额，"
            "已按 0 下限截断并单列待核，请财务核对原单与红冲价差。"
        )
    last_dt = cur_last_dt or base_last_dt
    days_since_last = (as_of_date - last_dt).days if last_dt is not None else None
    monthly_sales_cents: int | None = (
        int((Decimal(base_sales_cents) * Decimal(30) / Decimal(base_days)).quantize(Decimal("1")))
        if base_sales_cents > 0
        else None
    )
    if base_doc and base_last_dt:
        ev_list.append(
            EvidenceItem(
                "EV-PS-BASEORD",
                "order_cadence_gap",
                "std_sales_orders",
                base_doc,
                base_last_dt,
                f"erp://std_sales_orders/{base_doc}",
                f"基期有效单 {base_ord_cnt} 笔",
            )
        )
    if cur_doc and cur_last_dt:
        ev_list.append(
            EvidenceItem(
                "EV-PS-CURORD",
                "order_cadence_gap",
                "std_sales_orders",
                cur_doc,
                cur_last_dt,
                f"erp://std_sales_orders/{cur_doc}",
                f"近期有效单 {cur_ord_cnt} 笔",
            )
        )

    # 4) 最新应收快照（仅在结算总部实际挂有应收时按同结算组对齐月均销售与应收口径）
    hq_ids = [
        int(x)
        for x in session.scalars(
            text(
                "SELECT DISTINCT c.billing_customer_id"
                " FROM std_customers c"
                " WHERE c.tenant_id = :t AND c.customer_id = ANY(:cids)"
                "   AND c.billing_customer_id IS NOT NULL"
                "   AND NOT (c.billing_customer_id = ANY(:cids))"
            ),
            {"t": tenant_id, "cids": cids},
        ).all()
    ]
    ar_on_hq = bool(
        hq_ids
        and session.execute(
            text(
                "SELECT EXISTS(SELECT 1 FROM std_ar_snapshots"
                " WHERE tenant_id = :t AND customer_id = ANY(:hqs) AND snapshot_date <= :aod)"
            ),
            {"t": tenant_id, "hqs": hq_ids, "aod": as_of_date},
        ).scalar()
    )
    if ar_on_hq:
        group_ids = [
            int(x)
            for x in session.scalars(
                text(
                    "SELECT DISTINCT customer_id FROM std_customers"
                    " WHERE tenant_id = :t"
                    "   AND (customer_id = ANY(:cids)"
                    "        OR customer_id = ANY(:hqs)"
                    "        OR billing_customer_id = ANY(:hqs))"
                ),
                {"t": tenant_id, "cids": cids, "hqs": hq_ids},
            ).all()
        ]
        ar_scope_ids = list(dict.fromkeys([*cids, *hq_ids, *group_ids]))
        grp_sales_val = session.execute(
            text(
                """
                SELECT COALESCE(SUM(
                           (CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
                           * l.trade_qty * l.trade_unit_price_cents
                       ), 0)
                FROM std_sales_orders o
                JOIN std_sales_order_lines l ON l.order_id = o.order_id
                WHERE o.tenant_id = :t
                  AND o.order_status = 'confirmed'
                  AND NOT l.is_free_gift
                  AND (o.is_reversal OR NOT EXISTS (
                      SELECT 1 FROM std_sales_orders rv0
                      WHERE rv0.tenant_id = o.tenant_id AND rv0.is_reversal = TRUE
                        AND rv0.order_status = 'confirmed'
                        AND rv0.original_doc_id = o.order_id
                        AND rv0.business_date < :d1
                        AND NOT EXISTS (
                            SELECT 1 FROM std_sales_order_lines rl0
                            WHERE rl0.order_id = rv0.order_id
                        )
                  ))
                  AND COALESCE(o.delivery_store_id, o.billing_customer_id) = ANY(:gids)
                  AND o.business_date >= :d0 AND o.business_date < :d1
                """
            ),
            {"t": tenant_id, "gids": ar_scope_ids, "d0": base_start, "d1": base_end},
        ).scalar()
        grp_base_sales = int(Decimal(str(grp_sales_val or 0)))
        monthly_sales_cents = (
            int((Decimal(grp_base_sales) * Decimal(30) / Decimal(base_days)).quantize(Decimal("1")))
            if grp_base_sales > 0
            else None
        )
    else:
        ar_scope_ids = list(cids)
    ar_row = (
        session.execute(
            text(
                """
                SELECT snapshot_date, SUM(balance_cents) AS bal
                FROM std_ar_snapshots
                WHERE tenant_id = :t
                  AND customer_id = ANY(:acids)
                  AND snapshot_date <= :aod
                GROUP BY snapshot_date
                ORDER BY snapshot_date DESC LIMIT 1
                """
            ),
            {"t": tenant_id, "acids": ar_scope_ids, "aod": as_of_date},
        )
        .mappings()
        .first()
    )
    ar_bal: int | None = int(ar_row["bal"]) if ar_row is not None else None
    if ar_row is not None:
        ar_hint = "（按结算总部合并口径，月均销售已同步按同结算组核算）" if ar_on_hq else ""
        ev_list.append(
            EvidenceItem(
                "EV-PS-AR",
                "ar_pressure_suppression",
                "std_ar_snapshots",
                _safe_rec_id("AR", ck),
                ar_row["snapshot_date"],
                f"erp://std_ar_snapshots/{ck}",
                (
                    "已核查门店最新应收快照"
                    if role not in {"boss", "finance", "admin"}
                    else f"最新应收余额 {_fmt_yuan(ar_bal)}{ar_hint}"
                ),
            )
        )

    # 5) 同一业务员管辖的其他门店同期活跃对照（排除本门店 cids）
    rep_other_base = 0
    rep_other_cur = 0
    if current_rep is not None:
        target_role_row = session.scalar(
            text(
                "SELECT customer_role FROM v_canonical_customers"
                " WHERE tenant_id = :t AND canonical_key = :ck LIMIT 1"
            ),
            {"t": tenant_id, "ck": ck},
        )
        target_role = str(target_role_row) if target_role_row else "terminal"

        def _rep_other_active_cnt(d0: date, d1_excl: date) -> int:
            val = session.execute(
                text(
                    """
                    WITH rep_stores AS MATERIALIZED (
                        SELECT a.customer_id, a.valid_from, a.valid_to, v.canonical_key
                        FROM std_assignments a
                        JOIN v_canonical_customers v
                          ON v.tenant_id = a.tenant_id
                         AND v.customer_id = a.customer_id
                        WHERE a.tenant_id = :t
                          AND a.rep_user_id = :rep
                          AND a.assignment_source IN ('erp_master', 'admin_grant')
                          AND v.customer_role = :target_role
                          AND v.canonical_key != :ck
                    ),
                    rev_order AS (
                        SELECT rv.original_doc_id,
                               COALESCE(
                                   SUM(CASE WHEN rl.line_id IS NOT NULL AND NOT rl.is_free_gift
                                            THEN rl.base_qty ELSE 0 END),
                                   0
                               ) AS rev_qty,
                               BOOL_OR(rl.line_id IS NULL) AS has_header_rev
                        FROM std_sales_orders rv
                        LEFT JOIN std_sales_order_lines rl ON rl.order_id = rv.order_id
                        WHERE rv.tenant_id = :t
                          AND rv.is_reversal = TRUE
                          AND rv.order_status = 'confirmed'
                          AND rv.original_doc_id IS NOT NULL
                          AND rv.business_date < :d1
                        GROUP BY rv.original_doc_id
                    ),
                    orig_order AS (
                        SELECT o.order_id,
                               COALESCE(o.delivery_store_id, o.billing_customer_id) AS store_id,
                               o.business_date,
                               SUM(CASE WHEN NOT l.is_free_gift THEN l.base_qty ELSE 0 END)
                                   AS orig_qty
                        FROM std_sales_orders o
                        JOIN std_sales_order_lines l ON l.order_id = o.order_id
                        WHERE o.tenant_id = :t
                          AND o.order_status = 'confirmed'
                          AND NOT o.is_reversal
                          AND o.business_date >= :d0 AND o.business_date < :d1
                        GROUP BY o.order_id,
                                 COALESCE(o.delivery_store_id, o.billing_customer_id),
                                 o.business_date
                    ),
                    period_orders AS MATERIALIZED (
                        SELECT oo.store_id, oo.business_date
                        FROM orig_order oo
                        LEFT JOIN rev_order ro ON ro.original_doc_id = oo.order_id
                        WHERE oo.orig_qty > 0
                          AND NOT COALESCE(ro.has_header_rev, FALSE)
                          AND COALESCE(ro.rev_qty, 0) < oo.orig_qty
                    )
                    SELECT COUNT(DISTINCT rs.canonical_key)
                    FROM period_orders po
                    JOIN rep_stores rs
                      ON rs.customer_id = po.store_id
                     AND rs.valid_from <= po.business_date
                     AND (rs.valid_to IS NULL OR rs.valid_to >= po.business_date)
                    """
                ),
                {
                    "t": tenant_id,
                    "rep": current_rep,
                    "ck": ck,
                    "d0": d0,
                    "d1": d1_excl,
                    "target_role": target_role,
                },
            ).scalar()
            return int(val or 0)

        # 同业务员其他门店活跃对照须采用与近期等长的基期对比窗，避免长窗去重天生虚高
        rep_base_start = base_end - timedelta(days=rec_days)
        rep_other_base = _rep_other_active_cnt(rep_base_start, base_end)
        rep_other_cur = _rep_other_active_cnt(cur_start, as_of_date + timedelta(days=1))
        ev_list.append(
            EvidenceItem(
                "EV-PS-CONTRAST",
                "rep_portfolio_contrast",
                "std_assignments",
                _safe_rec_id("REP", current_rep),
                as_of_date,
                f"erp://rep_portfolio/{current_rep}",
                (
                    f"同业务员 {current_rep} 名下其他活跃门店："
                    f"基期 {rep_other_base} 家，近期 {rep_other_cur} 家"
                ),
            )
        )

    grain = CaseGrain(
        store_canonical_key=ck,
        store_display_name=store_name,
        canonical_sku="PORTFOLIO-ALL",
        pack_key="pack:PORTFOLIO-ALL:store",
        sku_display_name="门店全品组合",
        category="全品类",
        channel="erp_b2b_terminal",
        channel_pattern="b2b_wholesale_supply",
        window_start=base_start,
        window_end=as_of_date + timedelta(days=1),
    )
    from shangmao.diagnosis.flywheel_store import _clamp_decimal, load_active_skill_policy_db

    active_pol = load_active_skill_policy_db(
        session, tenant_id, "sales_org_incentive_supply_diag"
    )
    eff_drop = _clamp_decimal(
        active_pol.params.get("order_drop_ratio"),
        default=Decimal("0.50"),
        lo=Decimal("0.30"),
        hi=Decimal("0.70"),
    )
    eff_ar = _clamp_decimal(
        active_pol.params.get("ar_pressure_credit_ratio"),
        default=Decimal("0.80"),
        lo=Decimal("0.65"),
        hi=Decimal("0.95"),
    )
    return diagnose_sales_org_incentive_supply(
        PeopleSupplyCaseInput(
            case_id=case_id,
            grain=grain,
            current_rep_user_id=current_rep,
            assignment_changed_within_days=changed_within_days,
            prior_rep_user_id=prior_rep,
            store_baseline_orders=base_ord_cnt,
            store_current_orders=cur_ord_cnt,
            days_since_last_store_order=days_since_last,
            rep_other_active_stores_baseline=rep_other_base,
            rep_other_active_stores_current=rep_other_cur,
            ar_balance_cents=ar_bal,
            credit_limit_cents=credit_limit_cents,
            baseline_monthly_sales_cents=monthly_sales_cents,
            visit_records_available=False,
            business_posture=business_posture,
            evidence_items=tuple(ev_list),
            data_authenticity="erp_plus_terminal_live",
            baseline_window_days=base_days,
            current_window_days=rec_days,
            extra_disclosures=tuple(ps_extra_discs),
        ),
        role=role,
        order_drop_ratio=eff_drop,
        ar_pressure_credit_ratio=eff_ar,
        skill_version_override=active_pol.version,
    )
