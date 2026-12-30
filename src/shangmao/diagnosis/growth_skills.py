"""三大 ERP 原生可用隐性逻辑增长诊断技能（门店 × 商品 × 业务）。

直接复用现有 PostgreSQL FORCE RLS 表（std_customers / v_canonical_customers / std_products /
std_sales_orders / std_sales_order_lines / std_returns / std_return_lines / std_ar_snapshots /
std_payments / std_inventory_snapshots / std_warehouses / std_assignments），
零新增迁移、零修改生产权限，全部输出统一固定五段 DiagnosisReport 契约。

覆盖三大高价值隐性逻辑矿区：
1. sellable_not_sold_whitespace：同业态可卖未卖与产品组合空白诊断；
2. apparent_churn_hidden_blocker：门店「假流失/超期停购」隐性阻断排查；
3. credit_fueled_growth_or_stuffing：赊销虚假繁荣与压货透支风险诊断。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from statistics import median
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.auth.viewer import STAFF_ROLE_SET
from shangmao.diagnosis.chain_evidence import _assert_pg_readonly_transaction
from shangmao.diagnosis.local_diag_model import (
    LocalDiagLabelResult,
    load_local_diag_client,
    verdict_label_zh_for_role,
)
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
    build_risk_growth_dual_path,
)
from shangmao.diagnosis.skill_spec import (
    DEFAULT_DIAGNOSIS_SKILLS_DIR,
    load_skill_spec,
)
from shangmao.money import round_cents_decimal
from shangmao.reconcile.snapshots import customer_ar, snapshot_filter


def _fmt_dec(val: Decimal | None) -> str:
    if val is None:
        return "待核"
    s = format(val.normalize(), "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def _fmt_yuan(cents: int | None) -> str:
    if cents is None:
        return "待核"
    return f"{Decimal(cents) / Decimal(100):.2f}元"


def _safe_rec_id(prefix: str, raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", raw).strip("-")
    if not cleaned:
        cleaned = "NA"
    return f"{prefix}-{cleaned[-20:]}"


# ─────────────────────────────────────────────────────────────────────────────
# 技能 1：可卖未卖与产品组合空白诊断（sellable_not_sold_whitespace）
# ─────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class WhitespaceCaseInput:
    case_id: str
    grain: CaseGrain
    warehouse_available_qty: Decimal | None
    store_orders_in_window: int
    store_target_sku_qty: Decimal
    peer_adopting_stores: int
    peer_total_active_stores: int
    store_has_cooler: bool | None = None
    sku_requires_cooler: bool = False
    ar_balance_cents: int | None = None
    credit_limit_cents: int | None = None
    evidence_items: tuple[EvidenceItem, ...] = ()
    data_authenticity: DataAuthenticity = "erp_plus_terminal_live"
    extra_disclosures: tuple[str, ...] = ()


def diagnose_sellable_not_sold_whitespace(
    inp: WhitespaceCaseInput,
    *,
    role: str = "boss",
    business_posture: BusinessPosture = "unspecified",
    skill_version_override: str | None = None,
) -> DiagnosisReport:
    """诊断同业态活跃门店对核心规格的「可卖未卖」组合空白（严格只读、五段输出）。"""
    spec = load_skill_spec(DEFAULT_DIAGNOSIS_SKILLS_DIR / "sellable_not_sold_whitespace_v1.yaml")
    g = inp.grain
    is_sales = role == "sales"
    hide_fin_amounts = role not in {"boss", "finance", "admin"}

    peer_ratio: Decimal | None = (
        (Decimal(inp.peer_adopting_stores) / Decimal(inp.peer_total_active_stores)).quantize(
            Decimal("0.0001")
        )
        if inp.peer_total_active_stores > 0
        else None
    )
    credit_blocked = (
        inp.ar_balance_cents is not None
        and inp.credit_limit_cents is not None
        and inp.credit_limit_cents > 0
        and inp.ar_balance_cents >= inp.credit_limit_cents
    )
    cooler_mismatch = inp.sku_requires_cooler and (inp.store_has_cooler is False)

    # 业务链四环状态
    wh_state: ChainStageState
    if inp.warehouse_available_qty is None:
        wh_state = "unknown_pending"
        wh_sum = "缺可售仓最新库存快照（待核）"
    elif inp.warehouse_available_qty >= Decimal("10"):
        wh_state = "pass"
        wh_sum = f"可售仓现货结存 {_fmt_dec(inp.warehouse_available_qty)}（货源充足）"
    else:
        wh_state = "fail"
        wh_sum = f"可售仓现货仅 {_fmt_dec(inp.warehouse_available_qty)}（不足以推扩品）"

    fit_state: ChainStageState
    if inp.store_orders_in_window <= 0:
        fit_state = "fail"
        fit_sum = "窗口内无有效进货单（非活跃合作店）"
    elif cooler_mismatch:
        fit_state = "fail"
        fit_sum = "目标规格需冰柜陈列，门店档案显示无冰柜"
    elif inp.sku_requires_cooler and inp.store_has_cooler is None:
        fit_state = "unknown_pending"
        fit_sum = "目标规格需冷柜，门店冰柜条件缺失（待核）"
    else:
        fit_state = "pass"
        fit_sum = f"窗口内正常进货 {inp.store_orders_in_window} 单（活跃在合作门店）"

    cr_state: ChainStageState
    if credit_blocked:
        cr_state = "fail"
        cr_sum = (
            "门店存在待财务核对的授信风控提示（暂缓赊销扩品）"
            if hide_fin_amounts
            else (
                f"应收余额 {_fmt_yuan(inp.ar_balance_cents)} "
                f"已触及授信上限 {_fmt_yuan(inp.credit_limit_cents)}"
            )
        )
    elif inp.ar_balance_cents is None:
        cr_state = "unknown_pending"
        cr_sum = "未接入应收快照（信用状态待核）"
    elif inp.ar_balance_cents > 0 and (
        inp.credit_limit_cents is None or inp.credit_limit_cents <= 0
    ):
        cr_state = "unknown_pending"
        cr_sum = (
            "缺少门店授信上限配置（无法比对信用风险，待核）"
            if hide_fin_amounts
            else (
                f"最新应收 {_fmt_yuan(inp.ar_balance_cents)}，"
                "缺少授信上限配置（无法比对是否超授信，待核）"
            )
        )
    else:
        cr_state = "pass"
        cr_sum = "信用状态未见超授信阻断"

    gap_state: ChainStageState
    if inp.peer_total_active_stores < 3 or peer_ratio is None:
        gap_state = "unknown_pending"
        gap_sum = "同业态活跃参照门店样本不足（待核）"
    elif inp.store_target_sku_qty > Decimal("0"):
        gap_state = "pass"
        gap_sum = f"本门店窗口内已进货 {_fmt_dec(inp.store_target_sku_qty)}（非空白店）"
    elif peer_ratio >= Decimal("0.40"):
        gap_state = "fail"
        gap_sum = (
            f"同业态 {inp.peer_total_active_stores} 家活跃店中有 "
            f"{inp.peer_adopting_stores} 家已进本规格，本门店进货为 0"
        )
    else:
        gap_state = "pass"
        gap_sum = (
            f"同业态仅 {inp.peer_adopting_stores}/{inp.peer_total_active_stores} "
            "家已进货，未形成普遍标杆空白"
        )

    chain = (
        BusinessChainStage("warehouse_ready", "大仓可售", wh_state, wh_sum),
        BusinessChainStage("store_active_and_fit", "门店活跃且适配", fit_state, fit_sum),
        BusinessChainStage("credit_safe", "应收信用安全", cr_state, cr_sum),
        BusinessChainStage("peer_proven_gap", "同业态标杆空白", gap_state, gap_sum),
    )

    win_end_disp = (
        (g.window_end - timedelta(days=1)).isoformat()
        if g.window_end > g.window_start
        else g.window_end.isoformat()
    )

    # 分流判断
    hypotheses: tuple[CompetingHypothesis, ...]
    ws_dual_path: RiskGrowthDualPath | None = None
    if (
        wh_state == "unknown_pending"
        or fit_state == "unknown_pending"
        or gap_state == "unknown_pending"
        or cr_state == "unknown_pending"
    ):
        fault_stage = "pending_verification"
        wh_miss = wh_state == "unknown_pending"
        fit_miss = fit_state == "unknown_pending"
        cr_ar_miss = cr_state == "unknown_pending" and inp.ar_balance_cents is None
        cr_limit_miss = cr_state == "unknown_pending" and not cr_ar_miss
        gap_miss = gap_state == "unknown_pending"

        missing_parts: list[str] = []
        checklist_items: list[str] = []
        if wh_miss:
            missing_parts.append("可售库存")
            checklist_items.append("补齐可售仓库存快照")
        if fit_miss:
            missing_parts.append("门店冰柜/适配条件")
            checklist_items.append("核实门店冰柜与陈列适配条件")
        if cr_ar_miss:
            missing_parts.append("应收快照")
            checklist_items.append("补齐门店最新应收快照并核实回款")
        if cr_limit_miss:
            missing_parts.append("授信上限")
            checklist_items.append("核定门店授信上限并比对当前应收")
        if gap_miss:
            missing_parts.append("同角色参照样本")
            checklist_items.append("核对同业态活跃门店样本")
        missing_lbl = "、".join(missing_parts)
        only_credit_miss = (
            (cr_ar_miss or cr_limit_miss) and not wh_miss and not gap_miss and not fit_miss
        )
        req_owner = "finance" if (cr_ar_miss or cr_limit_miss) else "ops"
        judgment = CurrentJudgment(
            status="provisional_insufficient_data",
            fault_stage=fault_stage,
            headline=f"可卖未卖依据不足（缺{missing_lbl}），暂标待核",
            summary=(
                f"{g.store_display_name}对{g.sku_display_name}在 "
                f"{g.window_start.isoformat()} 至 {win_end_disp} 期间"
                f"缺少{missing_lbl}，暂不贸然下达扩品指令。"
            ),
            is_provisional=True,
            provisional_reason=f"缺少{missing_lbl}，需补核后再判断是否建议扩品",
        )
        hypotheses = (
            CompetingHypothesis(
                "H-WS-GAP",
                f"数据覆盖不足（先补齐{missing_lbl}再定扩品）",
                "pending_verification",
                "verify_credit_before_upsell"
                if only_credit_miss
                else "verify_whitespace_prerequisites",
                f"缺少{missing_lbl}时无法完成风险与真实机会闭环核验。",
                f"补齐{missing_lbl}后即可确认是否满足安全扩品前提。",
                "补齐后发现信用超限、大仓无货或同业态进货比例极低，则暂缓或无需推单。",
                f"先由{'财务' if req_owner == 'finance' else '运营'}补齐并核清{missing_lbl}。",
                "low",
                is_primary=True,
            ),
            CompetingHypothesis(
                "H-WS-TRUE-OPPORTUNITY",
                "真实可卖未卖空白（待补数验证）",
                "peer_proven_gap",
                "pitch_portfolio_assortment",
                "若补数后确认信用安全、大仓有货且周边同类门店普遍进货，则属直接增量。",
                "同片区同类门店持续进货而本门店尚未导入。",
                "门店已由竞品签排他或客群完全不匹配。",
                "补齐 ERP 基数后由业务员核对门店货架与竞品结构。",
                "low",
            ),
        )
        if only_credit_miss:
            priority_action = PriorityAction(
                "verify_credit_before_upsell",
                f"先核实门店{missing_lbl}（暂不下达扩品任务）",
                "finance",
                "low",
                False,
                f"大仓现货与同业态对照已具备，但缺少{missing_lbl}；请财务先核清应收信用与授信边界，确认安全后再推进扩品。",
                "先守住信用安全带，避免在未知授信或欠款风险下盲目赊销扩品。",
            )
        else:
            priority_action = PriorityAction(
                "verify_whitespace_prerequisites",
                f"先补齐{missing_lbl}（暂不下达扩品任务）",
                req_owner,
                "low",
                False,
                f"请{'财务协同运营' if req_owner == 'finance' else '运营'}先补齐"
                f"{missing_lbl}，核清后再决定是否下达扩品。",
                f"缺少{missing_lbl}时强行派单容易引发赊销风险或无效拜访。",
            )
        next_plan = NextVerificationPlan(
            f"核对并补齐{missing_lbl}。",
            req_owner,
            "low",
            tuple(checklist_items),
            (
                FlipCondition(
                    "大仓现货充足、应收信用在授信安全线内且同业态达标杆铺货比例的活跃店已进本规格",
                    "可卖未卖组合空白机会",
                    "由业务员携带标杆进货参考跟进扩品",
                ),
            ),
        )
    elif credit_blocked:
        fault_stage = "credit_safe"
        if not is_sales:
            ws_dual_path = build_risk_growth_dual_path(
                conflict_type="credit_upsell_vs_cash_safety",
                business_posture=business_posture,
            )
        already_stocked = inp.store_target_sku_qty > Decimal("0")
        judgment = CurrentJudgment(
            status="supported",
            fault_stage=fault_stage,
            headline=(
                "门店已进货本规格（非铺货空白），仅提示应收超授信风险"
                if already_stocked
                else "虽存在可卖未卖空白，但应收触及授信红线，应先控风险再扩品"
            ),
            summary=(
                (
                    f"{g.store_display_name}在 {g.window_start.isoformat()} 至 "
                    f"{win_end_disp} 期间已进货{g.sku_display_name} "
                    f"{_fmt_dec(inp.store_target_sku_qty)}，非铺货空白；"
                    f"但{cr_sum}；建议先核对授信与回款，暂缓扩大赊销风险。"
                )
                if already_stocked
                else (
                    f"{g.store_display_name}在 {g.window_start.isoformat()} 至 "
                    f"{win_end_disp} 期间未进{g.sku_display_name}，"
                    f"但{cr_sum}；严禁先赊销扩品放大坏账敞口。"
                )
            ),
            is_provisional=False,
        )
        hypotheses = (
            CompetingHypothesis(
                "H-WS-CREDIT-BLOCK",
                "应收超授信风险阻断扩品赊销",
                "credit_safe",
                "resolve_ar_before_upsell",
                "在旧账未清前继续铺新品会直接拉高坏账与资金占用。",
                "财务对账确认存在超期未核销余额或授信已满。",
                "客户实际已打款但财务尚未核销入账（核对银行回单即可证伪）。",
                "财务优先核对银行回单与应收对账单，再决定是否放开现款扩品。",
                "low",
                is_primary=True,
            ),
            CompetingHypothesis(
                "H-WS-CASH-UPSELL",
                "可转为现款现货方式试铺核心规格",
                "peer_proven_gap",
                "pitch_portfolio_assortment",
                "若客户回款意愿正常且愿意现结，可在不增加赊销前提下试点扩品。",
                "客户同意结清旧欠或新规格按现款现货结算。",
                "客户拒绝现结且旧账继续逾期。",
                "对账确认回款计划时同步询问新品现结意向。",
                "low",
            ),
        )
        priority_action = PriorityAction(
            "resolve_ar_before_upsell",
            "先核对应收与回款条件，暂缓对该门店赊销扩品",
            "finance",
            "low",
            False,
            "请财务先核实该门店应收与回单入账情况；确认回款安全或改为现款现货前，暂缓赊销铺货。",
            "控现金优先级高于盲目扩品，先守资金安全带再拿增量。",
        )
        next_plan = NextVerificationPlan(
            "财务核对近期银行收款回单与客户应收余额。",
            "finance",
            "low",
            ("核实是否存在已收款未核销回单",),
            (
                FlipCondition(
                    "已核销回款并回到授信安全线内",
                    "可安全推进的可卖未卖扩品机会",
                    "放行归属业务员跟进组合扩品",
                ),
            ),
        )
    elif wh_state == "pass" and fit_state == "pass" and gap_state == "fail":
        fault_stage = "peer_proven_gap"
        judgment = CurrentJudgment(
            status="supported",
            fault_stage=fault_stage,
            headline="确认存在「可卖未卖」高确定性产品组合空白，值得优先定向扩品",
            summary=(
                f"{g.store_display_name}在 {g.window_start.isoformat()} 至 "
                f"{win_end_disp} 期间正常进货 {inp.store_orders_in_window} 单，"
                f"但未进{g.sku_display_name}；同期同业态 "
                f"{inp.peer_total_active_stores} 家活跃店中已有 "
                f"{inp.peer_adopting_stores} 家产生进货记录，且大仓现货结存 "
                f"{_fmt_dec(inp.warehouse_available_qty)}，信用未见阻断。"
            ),
            is_provisional=False,
        )
        hypotheses = (
            CompetingHypothesis(
                "H-WS-EXEC-GAP",
                "业务员未主推或门店尚未导入该核心组合规格（真实可卖未卖）",
                "peer_proven_gap",
                "pitch_portfolio_assortment",
                "门店活跃、信用正常、大仓有货且同业态已有进货标杆，空白极可能源于未触达推品。",
                "拜访核查发现门店货架无同功能强竞品锁死，店主愿意试进小批量。",
                "门店已签竞品排他协议，或通过其他分销渠道自行进货。",
                "归属业务员下次常规拜访时带样品与同业态进货案例做低成本核验推品。",
                "low",
                is_primary=True,
            ),
            CompetingHypothesis(
                "H-WS-COMPETITOR-LOCK",
                "竞品排他或门店从外渠串货（并非真实空白）",
                "store_active_and_fit",
                "record_competitor_lock_fact",
                "门店可能已有同类竞品陈列买断，或私下从外渠分销商进过该规格。",
                "巡店看到货架已摆同类排他品，或已摆本规格但非我司供货。",
                "货架该价位带完全空缺且无排他限制。",
                "巡店拍货架正视图并用快捷确认卡记录竞品或串货事实。",
                "low",
            ),
            CompetingHypothesis(
                "H-WS-PRICE-MISMATCH",
                "门店客群消费带偏低，暂不适配该规格价带",
                "store_active_and_fit",
                "hold_no_action",
                "即便同属大类业态，单店客单价结构也可能偏低。",
                "店主反馈周边客群主买更低价位替代装，拒进本规格。",
                "门店同价带其他主品动销良好。",
                "核对门店历史进货单价带分布即可快速证伪。",
                "low",
            ),
        )
        priority_action = PriorityAction(
            "pitch_portfolio_assortment",
            "安排归属业务员在下次拜访定向推该核心规格试铺（不盲目给特价）",
            "sales",
            "low",
            False,
            f"请归属业务员优先核查{g.store_display_name}货架空白并推{g.sku_display_name}小批量试铺，"
            "同步核实是否存在竞品排他或外渠进货，并把结果回填至反馈台账。",
            "同业态进货标杆已验证且大仓现货充裕，定向扩品获客成本远低于开发新店。",
        )
        next_plan = NextVerificationPlan(
            "业务员常规拜访拍货架图并确认店主试铺意愿与竞品占位情况。",
            "sales",
            "low",
            ("核实门店是否存在竞品排他协议或外渠进货",),
            (
                FlipCondition(
                    "门店已签竞品买断排他或客群价带明显不符",
                    "非真实可卖未卖机会（业态细分不匹配）",
                    "沉淀反例事实，转入先不处理",
                ),
            ),
        )
    else:
        fault_stage = "none_detected"
        reason_txt = (
            "该门店已进货本规格"
            if inp.store_target_sku_qty > Decimal("0")
            else (
                "大仓现货不足"
                if wh_state == "fail"
                else (
                    "门店冰柜/适配条件待核"
                    if str(fit_state) == "unknown_pending"
                    else (
                        "门店条件不适配或非活跃店"
                        if fit_state == "fail"
                        else "同业态尚未形成普遍空白"
                    )
                )
            )
        )
        judgment = CurrentJudgment(
            status="hold_no_action",
            fault_stage=fault_stage,
            headline="当前不构成优先扩品空白，建议「先不处理」",
            summary=(
                f"{g.store_display_name}对{g.sku_display_name}在 "
                f"{g.window_start.isoformat()} 至 {win_end_disp} 期间"
                f"因{reason_txt}，暂不发起扩品推送。"
            ),
            is_provisional=False,
        )
        hypotheses = (
            CompetingHypothesis(
                "H-WS-HOLD",
                f"当前不满足扩品前置条件（{reason_txt}）",
                "none_detected",
                "hold_no_action",
                "缺货、硬件不符或已正常铺货时强推扩品只会造成退货或空跑。",
                "保持常规监控，待前提条件变化再评估。",
                "若大仓补足现货且同业态铺货率越线，应重新触发。",
                "常规周期复核即可，无需额外拜访。",
                "low",
                is_primary=True,
            ),
            CompetingHypothesis(
                "H-WS-FUTURE-FIT",
                "门店新增冷柜或升级业态后可能具备导入条件",
                "peer_proven_gap",
                "pitch_portfolio_assortment",
                "门店经营条件动态变化，后续可能成为有效空白。",
                "回访确认门店新装冷柜或客群升级。",
                "经营条件保持现状。",
                "业务员例行拜访时顺手更新门店档案。",
                "low",
            ),
        )
        priority_action = PriorityAction(
            "hold_no_action",
            "先不处理",
            "ops",
            "low",
            True,
            f"因{reason_txt}，当前无证据支持向该门店主推本规格，先不处理。",
            "克制推单可避免业务员无效拜访与盲目铺货引发退货。",
        )
        next_plan = NextVerificationPlan(
            "保持常规周期观测，条件变化时自动重评。",
            "ops",
            "low",
            (),
            (
                FlipCondition(
                    "大仓补足现货且同业态标杆铺货率超过阈值",
                    "可卖未卖组合空白机会",
                    "派业务员定向推品",
                ),
            ),
        )

    aligned_metrics = AlignedMetrics(
        warehouse_available_qty=inp.warehouse_available_qty,
        pos_sold_qty=inp.store_target_sku_qty,
    )
    extra_facts: dict[str, Any] = {
        "store_purchase_count": inp.store_orders_in_window,
        "peer_total_stores_count": inp.peer_total_active_stores,
        "peer_adopting_stores_count": inp.peer_adopting_stores,
    }
    if not hide_fin_amounts:
        if inp.ar_balance_cents is not None:
            extra_facts["ar_balance_cents"] = inp.ar_balance_cents
        if inp.credit_limit_cents is not None:
            extra_facts["ar_credit_limit_cents"] = inp.credit_limit_cents
    sig = MechanismSignature(
        skill_id=spec.skill_id,
        broken_stage=fault_stage,
        stage_vector={s.stage_id: s.state for s in chain},
        channel_pattern=g.channel_pattern,
        has_unmapped_gap=(fault_stage == "pending_verification"),
    )
    ws_blindspots: list[str] = [
        "ERP 未记录门店是否与竞品签排他协议或从外渠串货，须业务员巡店低成本核实"
    ]
    if inp.ar_balance_cents is None:
        ws_blindspots.append("未接入该门店最新应收快照，信用闸门待核")
    elif inp.ar_balance_cents > 0 and (
        inp.credit_limit_cents is None or inp.credit_limit_cents <= 0
    ):
        ws_blindspots.append("缺少该门店授信上限配置，暂无法比对应收超授信风险")
    if inp.sku_requires_cooler and inp.store_has_cooler is None:
        ws_blindspots.append("目标规格依赖冰柜，门店冷柜台账字段缺失")

    rep = DiagnosisReport(
        skill_id=spec.skill_id,
        skill_version=skill_version_override or spec.version,
        case_id=inp.case_id,
        target_decision=spec.target_decision,
        grain=g,
        business_chain=chain,
        mechanism_signature=sig,
        data_authenticity=inp.data_authenticity,
        is_business_acceptance=False,
        model_binding="none_deterministic_default",
        current_judgment=judgment,
        case_evidence=inp.evidence_items,
        unmapped_records=(),
        retrieved_mechanism_cases=(),
        strongest_alternative=hypotheses[1],
        competing_hypotheses=hypotheses,
        priority_action=priority_action,
        next_verification_and_flip_conditions=next_plan,
        aligned_metrics=aligned_metrics,
        disclosures=(
            "本技能直接复用现有 ERP 订单、库存与应收表执行只读诊断，绝不自动下单、调价或联系客户。",
            *inp.extra_disclosures,
        ),
        extra_verifier_facts=extra_facts,
        risk_growth_dual_path=ws_dual_path,
        six_dimensions_covered=("客", "货", "财"),
        missing_data_blindspots=tuple(ws_blindspots),
    )
    return rep


# ─────────────────────────────────────────────────────────────────────────────
# 技能 2：门店假流失隐性阻断诊断（apparent_churn_hidden_blocker）
# ─────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class HiddenChurnCaseInput:
    case_id: str
    grain: CaseGrain
    historical_order_count: int
    median_gap_days: Decimal | None
    days_since_last_order: int | None
    last_order_vs_median_ratio: Decimal | None
    ar_balance_cents: int | None = None
    credit_limit_cents: int | None = None
    recent_return_count: int | None = None
    recent_return_cents: int | None = None
    evidence_items: tuple[EvidenceItem, ...] = ()
    data_authenticity: DataAuthenticity = "erp_plus_terminal_live"
    extra_disclosures: tuple[str, ...] = ()
    local_model_result: LocalDiagLabelResult | None = None


def diagnose_apparent_churn_hidden_blocker(
    inp: HiddenChurnCaseInput,
    *,
    role: str = "boss",
    business_posture: BusinessPosture = "unspecified",
    overdue_gap_multiplier: Decimal = Decimal("1.5"),
    skill_version_override: str | None = None,
) -> DiagnosisReport:
    """区分活跃老门店超期停购背后的四大隐性机制：欠款锁单 / 退货客诉 / 压货消化 / 真流失。"""
    spec = load_skill_spec(DEFAULT_DIAGNOSIS_SKILLS_DIR / "apparent_churn_hidden_blocker_v1.yaml")
    g = inp.grain
    is_sales = role == "sales"
    hide_fin_amounts = role not in {"boss", "finance", "admin"}

    enough_history = (
        inp.historical_order_count >= 3
        and inp.median_gap_days is not None
        and inp.median_gap_days > Decimal("0")
        and inp.days_since_last_order is not None
    )
    eff_mult = max(Decimal("1.2"), min(Decimal("2.5"), overdue_gap_multiplier))
    is_overdue = bool(
        enough_history
        and inp.median_gap_days is not None
        and inp.days_since_last_order is not None
        and Decimal(inp.days_since_last_order) >= (inp.median_gap_days * eff_mult)
    )
    ar_blocked = (
        inp.ar_balance_cents is not None
        and inp.credit_limit_cents is not None
        and inp.credit_limit_cents > 0
        and inp.ar_balance_cents >= inp.credit_limit_cents
    )
    return_blocked = inp.recent_return_count is not None and inp.recent_return_count > 0
    overstock_digest = (
        inp.last_order_vs_median_ratio is not None
        and inp.last_order_vs_median_ratio >= Decimal("2.0")
    )
    v3 = inp.local_model_result
    v3_active = v3 is not None and v3.source == "local_model"
    v3_shadow = v3 is not None and v3.source == "local_model_shadow"
    v3_post_stocking = bool(
        v3_active and v3 is not None and v3.label == "FALSE_CHURN_POST_STOCKING"
    )
    v3_early_drift_pre_overdue = bool(
        enough_history
        and not is_overdue
        and not ar_blocked
        and not return_blocked
        and v3_active
        and v3 is not None
        and v3.label == "EARLY_DRIFT_WARNING"
    )

    gap_state: ChainStageState = (
        "unknown_pending"
        if not enough_history
        else ("fail" if is_overdue else ("weak" if v3_early_drift_pre_overdue else "pass"))
    )
    ar_state: ChainStageState = (
        "fail"
        if ar_blocked
        else (
            "unknown_pending"
            if inp.ar_balance_cents is None
            or (
                inp.ar_balance_cents > 0
                and (inp.credit_limit_cents is None or inp.credit_limit_cents <= 0)
            )
            else "pass"
        )
    )
    ret_state: ChainStageState = (
        "unknown_pending"
        if inp.recent_return_count is None
        else ("fail" if return_blocked else "pass")
    )
    dig_state: ChainStageState = (
        "fail"
        if overstock_digest
        else ("weak" if (v3_post_stocking and not ar_blocked and not return_blocked) else "pass")
    )

    chain = (
        BusinessChainStage(
            "reorder_gap_signal",
            "复购节奏断档",
            gap_state,
            (
                f"历史有效单不足（仅 {inp.historical_order_count} 单），不猜测复购周期"
                if not enough_history
                else (
                    f"距上次下单已 {inp.days_since_last_order} 天"
                    f"（自身中位间隔 {_fmt_dec(inp.median_gap_days)} 天）"
                )
            ),
        ),
        BusinessChainStage(
            "ar_lock_check",
            "应收授信核查",
            ar_state,
            (
                "存在待财务核查的授信/应收阻断提示"
                if (ar_blocked and hide_fin_amounts)
                else (
                    f"应收余额 {_fmt_yuan(inp.ar_balance_cents)} 触及授信上限"
                    if ar_blocked
                    else (
                        (
                            "缺应收快照，授信待核"
                            if inp.ar_balance_cents is None
                            else "缺合同授信上限，授信待核"
                        )
                        if ar_state == "unknown_pending"
                        else "应收未超授信"
                    )
                )
            ),
        ),
        BusinessChainStage(
            "return_dispute_check",
            "近期退货核查",
            ret_state,
            (
                f"停购前存在 {inp.recent_return_count} 笔退货记录"
                if return_blocked
                else ("售后覆盖待核" if inp.recent_return_count is None else "近期无异常退货记录")
            ),
        ),
        BusinessChainStage(
            "overstock_digest_check",
            "前期压货消化核查",
            dig_state,
            (
                (
                    f"上单规模为平时中位的 {_fmt_dec(inp.last_order_vs_median_ratio)} 倍"
                    "（高库存消化期）"
                )
                if overstock_digest
                else (
                    (
                        f"上单规模为平时中位的 {_fmt_dec(inp.last_order_vs_median_ratio)} 倍"
                        "（本地 V3.1 识别为备货消化期）"
                    )
                    if (
                        v3_post_stocking
                        and inp.last_order_vs_median_ratio is not None
                        and not ar_blocked
                        and not return_blocked
                    )
                    else "上单规模与常规节奏一致"
                )
            ),
        ),
    )

    if not enough_history:
        fault_stage = "pending_verification"
        judgment = CurrentJudgment(
            "provisional_insufficient_data",
            fault_stage,
            "历史有效订单样本不足，不猜复购周期（标为待核）",
            (
                f"{g.store_display_name}历史有效单仅 {inp.historical_order_count} 单，"
                "无法计算可靠复购间隔，暂不判为流失。"
            ),
            True,
            "历史有效单不足最小样本门槛",
        )
        hypotheses = (
            CompetingHypothesis(
                "H-CHURN-LOW-SAMPLE",
                "新店或低频散单客户（缺基线待核）",
                "pending_verification",
                "verify_store_cadence",
                "样本过少时强行按均线催单易误伤低频客户。",
                "随着后续补货单沉淀形成稳定周期后再判定超期。",
                "业务员核实门店实际已停业或明确终止合作。",
                "业务员例行联系确认门店正常营业与进货频率。",
                "low",
                is_primary=True,
            ),
            CompetingHypothesis(
                "H-CHURN-EARLY-DROP",
                "首铺后二次复购受阻",
                "reorder_gap_signal",
                "rep_follow_up_churn",
                "新导入门店首单未动销也可能导致无二单。",
                "巡店发现首单货物仍滞留货架或货不对路。",
                "门店首单已卖完正准备补货。",
                "结合首单送货清单做轻回访。",
                "low",
            ),
        )
        priority_action = PriorityAction(
            "verify_store_cadence",
            "先补核门店常规进货节奏（暂不按流失给特价）",
            "sales",
            "low",
            False,
            f"历史有效单不足，请归属业务员先确认{g.store_display_name}常规采购频率，暂不下流失结论。",
            "严守小样本不瞎猜红线，避免对低频新客误报流失。",
        )
        next_plan = NextVerificationPlan(
            "业务员例行联系确认客户采购周期与在营状态。",
            "sales",
            "low",
            ("补齐足量历史有效订单后重算中位复购间隔",),
            (
                FlipCondition(
                    "确认门店正常营业但明确转向竞品",
                    "新客复购流失",
                    "复核首铺规格与价格带匹配度",
                ),
            ),
        )
    elif not is_overdue:
        if v3_early_drift_pre_overdue:
            fault_stage = "reorder_gap_signal"
            judgment = CurrentJudgment(
                "supported",
                fault_stage,
                "属于「早期复购衰减预警」：本地 V3.1 识别到补货频次或近期斜率走弱，建议优先顺访",
                (
                    f"{g.store_display_name}距上次下单 {inp.days_since_last_order} 天"
                    f"（自身中位间隔 {_fmt_dec(inp.median_gap_days)} 天），"
                    "虽未越硬超期线，但本地 V3.1 多城分位模型识别到早期衰减信号，"
                    "建议顺访核查排面与主品补货。"
                ),
                False,
            )
            hypotheses = (
                CompetingHypothesis(
                    "H-CHURN-V31-EARLY-DRIFT",
                    "核心主品断采或竞品分流前兆（早期衰减）",
                    "reorder_gap_signal",
                    "rep_follow_up_churn",
                    "在彻底停购前往往先出现单量走弱或补货间隔拉长。",
                    "顺访发现部分常购主品缺排面或被竞品试铺挤占。",
                    "店主确认仅为短期自然季节波动，主品排面完好。",
                    "业务员顺访对照近期拿货清单排查断采主品缺口。",
                    "low",
                    is_primary=True,
                ),
                CompetingHypothesis(
                    "H-CHURN-NORMAL",
                    "处于正常补货节奏波动内",
                    "none_detected",
                    "hold_no_action",
                    "短期单量回落可能系终端自然波动。",
                    "下个常规周期内自动恢复正常订单规模。",
                    "跨越复购警戒线后持续停采。",
                    "电话或顺路轻回访即可区分，不盲目给特价。",
                    "low",
                ),
            )
            priority_action = PriorityAction(
                "rep_follow_up_churn",
                "安排归属业务员顺访排查主品排面与补货缺口（不盲目让利）",
                "sales",
                "low",
                False,
                (
                    f"请归属业务员顺访{g.store_display_name}，核对常购主品是否缺货或被竞品分流，"
                    "避免等到彻底停采后再被动挽回。"
                ),
                "本地 V3.1 提前捕获早期衰减信号，顺访纠偏投入远低于事后流失挽回。",
            )
            next_plan = NextVerificationPlan(
                "业务员顺访核对常购主品在架余量与竞品动态。",
                "sales",
                "low",
                ("核实常购主品排面与店主近期补货计划",),
                (
                    FlipCondition(
                        "门店排面正常且下个常规周期如期补货",
                        "正常补货节奏波动",
                        "恢复常规周期监控并转入先不处理",
                    ),
                ),
            )
        elif v3_post_stocking and not ar_blocked and not return_blocked:
            fault_stage = "overstock_digest_check"
            ratio_clause = (
                f"前次有效单规模为平时中位的 {_fmt_dec(inp.last_order_vs_median_ratio)} 倍，"
                if inp.last_order_vs_median_ratio is not None
                else ""
            )
            judgment = CurrentJudgment(
                "hold_no_action",
                fault_stage,
                (
                    "属于「假流失（大单备货消化期）」："
                    "本地 V3.1 判定仍在消化前期库存，建议「先不处理」"
                ),
                (
                    f"{g.store_display_name}距上次下单 {inp.days_since_last_order} 天，"
                    f"{ratio_clause}本地 V3.1 判定属于备货后正常库存消化期，暂不催单或降价。"
                ),
                False,
            )
            hypotheses = (
                CompetingHypothesis(
                    "H-CHURN-OVERSTOCK-DIGEST",
                    "前次备货尚在正常库存消化期",
                    "overstock_digest_check",
                    "hold_no_action",
                    "阶段性大单进货会自然拉长下次补货间隔。",
                    "消化期末自动恢复补货，且期间无退货投诉。",
                    "门店出现积压滞销或临期风险。",
                    "暂不催新单，临近消化期末轻回访核对货架余量。",
                    "low",
                    is_primary=True,
                ),
                CompetingHypothesis(
                    "H-CHURN-EARLY-WARN",
                    "备货后终端动销偏慢",
                    "reorder_gap_signal",
                    "rep_follow_up_churn",
                    "若备货规格终端走货慢，可能拉长消化周期。",
                    "巡店发现货架余货仍较多。",
                    "门店库存已平稳消化过半。",
                    "顺访关注余货效期，帮销而非硬压新单。",
                    "low",
                ),
            )
            priority_action = PriorityAction(
                "hold_no_action",
                "先不处理（暂不催单降价，待备货消化期末复查余货）",
                "ops",
                "low",
                True,
                (
                    f"本地 V3.1 判定{g.store_display_name}处于前期备货消化期，"
                    "先不催单也不给特价；待消化周期尾声再核查余量。"
                ),
                "识别备货消化期能避免误判流失与无效让利。",
            )
            next_plan = NextVerificationPlan(
                "延后至预估消化期尾声轻回访门店库存余量。",
                "sales",
                "low",
                ("核实前次备货余量消化进度与效期安全",),
                (
                    FlipCondition(
                        "超过预估消化期仍未复购且库存积压不动",
                        "压货滞销风险",
                        "转入帮销或陈列排查，停止继续压单",
                    ),
                ),
            )
        else:
            fault_stage = "none_detected"
            judgment = CurrentJudgment(
                "hold_no_action",
                fault_stage,
                "门店仍在自身正常复购周期内，建议「先不处理」",
                (
                    f"{g.store_display_name}距上次下单 {inp.days_since_last_order} 天，"
                    f"未超出自身中位间隔 {_fmt_dec(inp.median_gap_days)} 天的警戒倍数，无需催单。"
                ),
                False,
            )
            hypotheses = (
                CompetingHypothesis(
                    "H-CHURN-NORMAL",
                    "处于正常补货间隔内",
                    "none_detected",
                    "hold_no_action",
                    "尚在门店自身采购节奏内，无断单证据。",
                    "下个常规周期内自动产生新订单。",
                    "超过自身复购周期警戒线仍未下单。",
                    "按常规周期静默观察。",
                    "low",
                    is_primary=True,
                ),
                CompetingHypothesis(
                    "H-CHURN-EARLY-WARN",
                    "早期减速苗头（证据尚不足）",
                    "reorder_gap_signal",
                    "rep_follow_up_churn",
                    "若旺季间隔拉长可能是客流减弱前兆。",
                    "连续多个周期间隔拉长。",
                    "本次如期复购。",
                    "等跨越周期警戒线再触发回访。",
                    "low",
                ),
            )
            priority_action = PriorityAction(
                "hold_no_action",
                "先不处理",
                "ops",
                "low",
                True,
                "门店未超出自身复购节奏，暂不催单或额外让利，按常规周期监控即可。",
                "克制打扰正常节奏老客户，把精力留给真正断档的重点门店。",
            )
            next_plan = NextVerificationPlan(
                "常规周期监控，超复购警戒线再自动触发排查。",
                "ops",
                "low",
                (),
                (
                    FlipCondition(
                        "距上次下单天数超过中位复购间隔警戒倍数",
                        "复购断档待分诊",
                        "自动联动应收、退货与压货核查",
                    ),
                ),
            )
    elif ar_blocked:
        fault_stage = "ar_lock_check"
        judgment = CurrentJudgment(
            "supported",
            fault_stage,
            "属于「假流失」：停购大概率受超授信/欠款挂账阻断，先财务对账回款，勿让业务员降价催单",
            (
                f"{g.store_display_name}虽已 {inp.days_since_last_order} 天未下单，"
                "但已触发应收授信阻断信号；直接给特价催单不仅无效，还会扩大坏账风险。"
            ),
            False,
        )
        hypotheses = (
            CompetingHypothesis(
                "H-CHURN-AR-LOCK",
                "超期欠款或授信锁单导致无法继续下单",
                "ar_lock_check",
                "reconcile_ar_and_unlock",
                "客户因前账未结被系统锁单或碍于欠款不敢再订货。",
                "财务对账确认存在超授信未结余额；约好回款或改现结后立即恢复下单。",
                "核对银行回单发现款已到账仅未核销（属财务挂账延迟）。",
                "财务与客户对账并核对近期银行收款回单（成本最低且最能定性）。",
                "low",
                is_primary=True,
            ),
            CompetingHypothesis(
                "H-CHURN-SWITCH-WITH-DEBT",
                "客户刻意拖欠并转向其他供应商拿货",
                "reorder_gap_signal",
                "escalate_ar_collection",
                "若客户一边欠款一边从别家现结拿货，属于高危坏账风险。",
                "巡店发现货架摆满同行同品新货，同时拒绝约期回款。",
                "客户积极配合对账并给出明确分期回款计划。",
                "对账同步由主管核查门店实际在营与货架供货来源。",
                "medium",
            ),
        )
        priority_action = PriorityAction(
            "reconcile_ar_and_unlock",
            "先由财务发起对账与回款核销（暂不降价催单）",
            "finance",
            "low",
            False,
            f"请财务优先与{g.store_display_name}核对应收与银行回单，明确回款或现款现货条件后再恢复发货。",
            "先解欠款锁单与防坏账，绝不让业务员盲目给特价冲坏账。",
        )
        next_plan = NextVerificationPlan(
            "财务核对银行回单并发出期间对账单。",
            "finance",
            "low",
            ("核对是否存在已收未核销款项", "明确旧欠回款与新单结算方式"),
            (
                FlipCondition(
                    "确认旧欠已结清但客户仍持续不下单",
                    "由欠款阻断改判为竞品切货或需求流失",
                    "安排业务员现场回访核实竞品情况",
                ),
            ),
        )
    elif return_blocked:
        fault_stage = "return_dispute_check"
        judgment = CurrentJudgment(
            "supported",
            fault_stage,
            "疑似「售后未闭环阻断」：停购前刚发生退货，应先闭环客诉再恢复复购",
            (
                f"{g.store_display_name}已 {inp.days_since_last_order} 天未下单，"
                f"且停购前存在 {inp.recent_return_count} 笔退货记录；"
                "先核查退货理赔与破损客诉是否已闭环，避免带着怨气盲目催单。"
            ),
            False,
        )
        hypotheses = (
            CompetingHypothesis(
                "H-CHURN-RETURN-DISPUTE",
                "近期破损/质量退货尚未理赔闭环导致客情受阻",
                "return_dispute_check",
                "close_return_dispute",
                "退货冲账或补货没落地前，老板往往暂停继续进货。",
                "核对退货单发现赔付、换货或冲减货款尚未处理完；处理完毕即恢复下单。",
                "退货早已全额冲平且客户明确表示对售后无异议。",
                "先查涉事退货原单的核销与补发记录，再带解决方案回访门店。",
                "low",
                is_primary=True,
            ),
            CompetingHypothesis(
                "H-CHURN-PRODUCT-QUALITY-LOST",
                "该批次质量问题引发客户转向竞品",
                "reorder_gap_signal",
                "rep_follow_up_churn",
                "若破损或效期瑕疵影响终端动销，门店可能换了主推品牌。",
                "现场看到货架已被竞品替代且店主拒进同品。",
                "店主仅等待退货折让到账即可补货。",
                "回访核实货架占位与店主真实顾虑。",
                "low",
            ),
        )
        priority_action = PriorityAction(
            "close_return_dispute",
            "先核查近期退货单处理进度并闭环售后（带方案回访，不硬催单）",
            "ops",
            "low",
            False,
            f"请运营与业务主管先查清{g.store_display_name}近期退货原单的折让/补发闭环状态，解决售后后再邀约复购。",
            "先修客情断点比盲目降价促销成功率高得多。",
        )
        next_plan = NextVerificationPlan(
            "核查涉事退货单冲账/补发凭据并电话向门店确认满意度。",
            "ops",
            "low",
            ("核对退货单是否已完成退款或换货闭环",),
            (
                FlipCondition(
                    "确认退货已妥善结案但门店依旧拒单",
                    "竞品切货或门店经营收缩",
                    "由归属业务员现场回访盘点原因",
                ),
            ),
        )
    elif v3_post_stocking or (
        overstock_digest
        and not (v3_active and v3 is not None and v3.label == "TRUE_CHURN_HIGH_RISK")
    ):
        fault_stage = "overstock_digest_check"
        digest_headline = (
            "属于「假流失（大单备货消化期）」：本地 V3.1 判定仍在消化前期库存，建议「先不处理」"
            if v3_post_stocking
            else "属于「假流失（前期压货消化期）」：上单进货显著放大，建议「先不处理」勿盲目降价"
        )
        ratio_txt = (
            f"但前次有效单规模为平时中位的 {_fmt_dec(inp.last_order_vs_median_ratio)} 倍，"
            if inp.last_order_vs_median_ratio is not None
            else "但前期进货批量偏大，"
        )
        judgment = CurrentJudgment(
            "hold_no_action",
            fault_stage,
            digest_headline,
            (
                f"{g.store_display_name}虽已 {inp.days_since_last_order} 天未下单，"
                f"{ratio_txt}"
                "门店大概率仍在消化前次大单库存；暂不催单或降价，改为关注动销消化与临期风险。"
            ),
            False,
        )
        hypotheses = (
            CompetingHypothesis(
                "H-CHURN-OVERSTOCK-DIGEST",
                "前次促销或月底冲量压货尚在正常消化期",
                "overstock_digest_check",
                "hold_no_action",
                "上单翻倍进货会自然拉长下次补货间隔。",
                "推迟至消化期结束后自动恢复补货，且期间无退货投诉。",
                "实际门店已将前批大单甩货或出现积压临期风险。",
                "暂不催新单，临近消化尾声时轻回访核对货架余量与效期。",
                "low",
                is_primary=True,
            ),
            CompetingHypothesis(
                "H-CHURN-OVERSTOCK-BACKFIRE",
                "压货后动销不畅导致滞销甚至退货风险",
                "reorder_gap_signal",
                "rep_follow_up_churn",
                "若压货规格本身卖不动，过晚介入可能演变为大额退货。",
                "巡店发现货架与后仓仍有大量未动销余货且逼近效期。",
                "门店库存已稳定消化大半，正按节奏补单。",
                "巡店顺带盘点该店余货效期，帮销而非硬压新单。",
                "medium",
            ),
        )
        priority_action = PriorityAction(
            "hold_no_action",
            "先不处理（暂不催单降价，待压货消化尾声复查余货）",
            "ops",
            "low",
            True,
            (
                f"因{g.store_display_name}前次订单显著大于常规进货量，"
                "先不催单也不给特价；待消化周期尾声再核查余货与效期。"
            ),
            "识别压货消化期能避免误判流失、瞎降价并提前防范退货反弹。",
        )
        next_plan = NextVerificationPlan(
            "延后至预估消化期尾声轻回访门店库存余量。",
            "sales",
            "low",
            ("核实前次大单余货消化进度与效期安全",),
            (
                FlipCondition(
                    "超过预估消化期仍未复购且库存积压不动",
                    "压货滞销风险",
                    "转入帮销/陈列排查或效期处置，停止继续压单",
                ),
            ),
        )
    else:
        if (
            v3_active
            and v3 is not None
            and v3.label == "ACTIVE_HEALTHY"
            and inp.median_gap_days is not None
            and inp.days_since_last_order is not None
            and Decimal(inp.days_since_last_order) < (inp.median_gap_days * Decimal("2.0"))
        ):
            fault_stage = "none_detected"
            judgment = CurrentJudgment(
                "hold_no_action",
                fault_stage,
                "本地 V3.1 判定门店整体补货基线平稳，建议「先不处理」继续观察",
                (
                    f"{g.store_display_name}距上次下单 {inp.days_since_last_order} 天"
                    f"（自身中位间隔 {_fmt_dec(inp.median_gap_days)} 天），"
                    "本地 V3.1 多城分位模型评估停采风险低于警戒线，暂不盲目催单。"
                ),
                False,
            )
            hypotheses = (
                CompetingHypothesis(
                    "H-CHURN-V31-HEALTHY",
                    "补货基线平稳的轻度节拍波动",
                    "none_detected",
                    "hold_no_action",
                    "高频活跃门店偶发轻度间隔波动，无需过度打扰。",
                    "近期内自然恢复常规下单。",
                    "静默时长继续越过硬超期警戒线。",
                    "维持常规拜访节拍观察。",
                    "low",
                    is_primary=True,
                ),
                CompetingHypothesis(
                    "H-CHURN-EARLY-WARN",
                    "潜在竞品试铺分流苗头",
                    "reorder_gap_signal",
                    "rep_follow_up_churn",
                    "若后续继续不补货需排查外部竞品切货。",
                    "跨越硬超期线后仍未复购。",
                    "如期恢复常规订单。",
                    "常规路线顺访观察排面。",
                    "low",
                ),
            )
            priority_action = PriorityAction(
                "hold_no_action",
                "先不处理（维持常规拜访节拍观察）",
                "ops",
                "low",
                True,
                f"本地 V3.1 评估{g.store_display_name}整体复购基线平稳，暂不额外催单或让利。",
                "过滤轻度节拍抖动误报，把一线拜访精力集中在高危真流失门店。",
            )
            next_plan = NextVerificationPlan(
                "按常规路线节拍观察，继续超期则自动升级上门排查。",
                "ops",
                "low",
                (),
                (
                    FlipCondition(
                        "静默间隔继续拉长越过硬超期线",
                        "高危停购待回访",
                        "安排归属业务员上门核查排面与竞品动态",
                    ),
                ),
            )
        else:
            fault_stage = "reorder_gap_signal"
            if v3_active and v3 is not None and v3.label == "TRUE_CHURN_HIGH_RISK":
                ov_headline = (
                    "属于「高危真流失预警」："
                    "本地 V3.1 判定停采流失概率显著偏高，建议尽快上门核查竞品"
                )
                ov_summary = (
                    f"{g.store_display_name}距上次下单已 {inp.days_since_last_order} 天"
                    f"（自身中位间隔 {_fmt_dec(inp.median_gap_days)} 天），"
                    "本地 V3.1 多城分位模型判定停采风险高企，请尽快上门核查排面与竞品切货情况。"
                )
            elif v3_active and v3 is not None and v3.label == "EARLY_DRIFT_WARNING":
                ov_headline = (
                    "属于「复购超期衰减预警」：本地 V3.1 判定存在断采走弱风险，建议顺访核查品项缺口"
                )
                ov_summary = (
                    f"{g.store_display_name}距上次下单已 {inp.days_since_last_order} 天"
                    f"（自身中位间隔 {_fmt_dec(inp.median_gap_days)} 天），"
                    "本地 V3.1 判定处于衰减预警区间，建议优先电话或顺访核查主品断采与在营状态。"
                )
            elif v3_active and v3 is not None and v3.label == "ACTIVE_HEALTHY":
                ov_headline = (
                    "复购已超期（本地 V3.1 评估历史基线较稳），建议轻回访确认在营与补货计划"
                )
                ov_summary = (
                    f"{g.store_display_name}距上次下单已 {inp.days_since_last_order} 天"
                    f"（自身中位间隔 {_fmt_dec(inp.median_gap_days)} 天），"
                    "虽已越过复购警戒线但历史补货基本面较稳，建议电话或顺访确认是否在营与补货安排。"
                )
            else:
                ov_headline = "复购已超期，停购原因待核，建议优先回访"
                ov_summary = (
                    f"{g.store_display_name}距上次下单已 {inp.days_since_last_order} 天"
                    f"（自身中位间隔 {_fmt_dec(inp.median_gap_days)} 天），"
                    "先核对授信、应收和售后记录，再回访确认停购原因。"
                )
            judgment = CurrentJudgment(
                "supported",
                fault_stage,
                ov_headline,
                ov_summary,
                False,
            )
            hypotheses = (
                CompetingHypothesis(
                    "H-CHURN-COMPETITOR-TAKEOVER",
                    "竞品切货或外渠低价分流（真实流失）",
                    "reorder_gap_signal",
                    "rep_follow_up_churn",
                    "复购超期只表明节奏改变，客户是否更换供货商还需现场确认。",
                    "现场回访看到竞品占满原排面，或店主反馈竞品给了搭赠/低价。",
                    "门店因装修歇业、更换采购或季节停业暂未订货。",
                    "归属业务员优先电话或巡店回访并登记停购真实原因。",
                    "low",
                    is_primary=True,
                ),
                CompetingHypothesis(
                    "H-CHURN-STORE-PAUSE",
                    "门店装修歇业或更换采购负责人",
                    "none_detected",
                    "hold_no_action",
                    "外部经营停摆导致自然停购，无需盲目让利。",
                    "核实门店暂停营业或处于交接过渡期。",
                    "门店正常营业且正常从竞品进货。",
                    "电话或路过核实即可低成本区分。",
                    "low",
                ),
            )
            priority_action = PriorityAction(
                "rep_follow_up_churn",
                "安排归属业务员尽快回访核实停购真因（不先承诺特价）",
                "sales",
                "low",
                False,
                f"请归属业务员优先回访{g.store_display_name}，核清是竞品切货、价格不满还是停业装修，"
                "带回现场证据后再决定是否需要政策支持。",
                "先排除内部阻断再派人回访，确保业务员跑店精准且不瞎让利。",
            )
            next_plan = NextVerificationPlan(
                "业务员低成本电话或巡店回访并回填停购真实原因。",
                "sales",
                "low",
                ("核实门店是否在营、货架是否被竞品替代",),
                (
                    FlipCondition(
                        "门店装修停业或自然淡季闭店",
                        "非流失自然停购",
                        "记录状态并转入先不处理",
                    ),
                ),
            )

    extra_facts: dict[str, Any] = {
        "historical_purchase_count": inp.historical_order_count,
    }
    if inp.recent_return_count is not None:
        extra_facts["recent_return_count"] = inp.recent_return_count
    if inp.days_since_last_order is not None:
        extra_facts["days_since_last_purchase"] = inp.days_since_last_order
    if inp.median_gap_days is not None:
        extra_facts["median_gap_days"] = inp.median_gap_days
    if inp.last_order_vs_median_ratio is not None:
        extra_facts["last_purchase_scale_qty"] = inp.last_order_vs_median_ratio
        extra_facts["last_purchase_scale_multiple"] = inp.last_order_vs_median_ratio
    if not hide_fin_amounts and inp.ar_balance_cents is not None:
        extra_facts["ar_balance_cents"] = inp.ar_balance_cents
    if not hide_fin_amounts and inp.credit_limit_cents is not None:
        extra_facts["ar_credit_limit_cents"] = inp.credit_limit_cents

    sig = MechanismSignature(
        skill_id=spec.skill_id,
        broken_stage=fault_stage,
        stage_vector={s.stage_id: s.state for s in chain},
        channel_pattern=g.channel_pattern,
        has_unmapped_gap=(fault_stage == "pending_verification"),
    )
    churn_dual = (
        build_risk_growth_dual_path(
            conflict_type="credit_risk_vs_peak_growth",
            business_posture=business_posture,
        )
        if (fault_stage == "ar_lock_check" and not is_sales)
        else None
    )
    churn_blindspots: list[str] = [
        "ERP 未接入门店装修/市政修路歇业及店主更换等现场线索，须低成本核实"
    ]
    if not inp.credit_limit_cents:
        churn_blindspots.append("缺有效合同授信上限，不能认定未超授信")
    if inp.recent_return_count is None:
        churn_blindspots.append("缺近期待核售后期间的完整覆盖，未能排除退货争议")
    if inp.ar_balance_cents is None:
        churn_blindspots.append("缺最新应收快照，未能核实是否存在超授信锁单")

    local_model_payload: dict[str, Any] | None = None
    eff_model_binding = "none_deterministic_default"
    if (v3_active or v3_shadow) and v3 is not None:
        ver_str = v3.model_version or "v3.1.0"
        eff_model_binding = (
            f"local_diag_v3_1:{ver_str}" if v3_active else f"local_diag_v3_1_shadow:{ver_str}"
        )
        local_model_payload = {
            "engine": "zhuoke-diag-v3.1-hybrid",
            "mode": "in_process_pure_local_zero_cloud",
            "source": v3.source,
            "model_version": ver_str,
            "label": v3.label,
            "verdict_label_zh": verdict_label_zh_for_role(v3.label, viewer_role=role),
            "recommended_action": v3.recommended_action,
            "reason_codes": list(v3.reason_codes),
            "diagnosis_reason": v3.diagnosis_reason,
            "lowest_cost_check": v3.lowest_cost_check,
            "latency_ms": round(float(v3.latency_ms), 3),
        }

    rep = DiagnosisReport(
        skill_id=spec.skill_id,
        skill_version=skill_version_override or spec.version,
        case_id=inp.case_id,
        target_decision=spec.target_decision,
        grain=g,
        business_chain=chain,
        mechanism_signature=sig,
        data_authenticity=inp.data_authenticity,
        is_business_acceptance=False,
        model_binding=eff_model_binding,
        current_judgment=judgment,
        case_evidence=inp.evidence_items,
        unmapped_records=(),
        retrieved_mechanism_cases=(),
        strongest_alternative=hypotheses[1],
        competing_hypotheses=hypotheses,
        priority_action=priority_action,
        next_verification_and_flip_conditions=next_plan,
        aligned_metrics=AlignedMetrics(),
        disclosures=(
            "本技能跨表联动订单、应收、退货与历史单量，严格只读且不自动锁单、调价或联系客户。",
            *(
                ("已启用本机进程内 V3.1 三层轻量诊断引擎（零云端外传，纯本地推理）。",)
                if v3_active
                else ()
            ),
            *inp.extra_disclosures,
        ),
        extra_verifier_facts=extra_facts,
        risk_growth_dual_path=churn_dual,
        six_dimensions_covered=("客", "人", "财"),
        missing_data_blindspots=tuple(churn_blindspots),
        local_model_diagnosis=local_model_payload,
    )
    return rep


# ─────────────────────────────────────────────────────────────────────────────
# 技能 3：赊销虚假繁荣与压货透支诊断（credit_fueled_growth_or_stuffing）
# ─────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class CreditStuffingCaseInput:
    case_id: str
    grain: CaseGrain
    current_sales_cents: int
    baseline_sales_cents: int
    period_payments_cents: int | None
    latest_ar_balance_cents: int | None
    period_returns_cents: int | None
    top_sku_share_ratio: Decimal | None = None
    evidence_items: tuple[EvidenceItem, ...] = ()
    data_authenticity: DataAuthenticity = "erp_plus_terminal_live"
    extra_disclosures: tuple[str, ...] = ()


def diagnose_credit_fueled_growth_or_stuffing(
    inp: CreditStuffingCaseInput,
    *,
    role: str = "boss",
    business_posture: BusinessPosture = "unspecified",
    skill_version_override: str | None = None,
) -> DiagnosisReport:
    """识别高增长背后的赊销虚假繁荣、压货透支与真健康增长（仅管理/财务/运营/供应链可见）。"""
    if role not in STAFF_ROLE_SET:
        raise PermissionError(
            f"403: 当前岗位（{role}）无权执行赊销与回款质量诊断（仅限管理/财务/运营/供应链）"
        )
    spec = load_skill_spec(
        DEFAULT_DIAGNOSIS_SKILLS_DIR / "credit_fueled_growth_or_stuffing_v1.yaml"
    )
    g = inp.grain
    hide_fin_amounts = role not in {"boss", "finance", "admin"}

    growth_ratio: Decimal | None = (
        (Decimal(inp.current_sales_cents) / Decimal(inp.baseline_sales_cents)).quantize(
            Decimal("0.0001")
        )
        if inp.baseline_sales_cents > 0
        else None
    )
    is_surge = bool(growth_ratio is not None and growth_ratio >= Decimal("1.30"))
    collection_ratio: Decimal | None = (
        (Decimal(inp.period_payments_cents) / Decimal(inp.current_sales_cents)).quantize(
            Decimal("0.0001")
        )
        if inp.period_payments_cents is not None and inp.current_sales_cents > 0
        else None
    )
    return_ratio: Decimal | None = (
        (Decimal(inp.period_returns_cents) / Decimal(inp.current_sales_cents)).quantize(
            Decimal("0.0001")
        )
        if inp.period_returns_cents is not None and inp.current_sales_cents > 0
        else None
    )
    low_collection = bool(collection_ratio is not None and collection_ratio <= Decimal("0.50"))
    high_return = bool(return_ratio is not None and return_ratio >= Decimal("0.12"))
    high_single_sku = bool(
        inp.top_sku_share_ratio is not None and inp.top_sku_share_ratio >= Decimal("0.75")
    )

    surge_state: ChainStageState = (
        "unknown_pending" if growth_ratio is None else ("pass" if is_surge else "weak")
    )
    cash_state: ChainStageState = (
        "unknown_pending" if collection_ratio is None else ("fail" if low_collection else "pass")
    )
    ret_state: ChainStageState = (
        "unknown_pending" if return_ratio is None else ("fail" if high_return else "pass")
    )
    mix_state: ChainStageState = (
        "unknown_pending"
        if inp.top_sku_share_ratio is None
        else ("fail" if high_single_sku else "pass")
    )

    chain = (
        BusinessChainStage(
            "order_surge",
            "开单放量",
            surge_state,
            (
                "本期销售金额按岗位隐藏（仅作量级与趋势判断）"
                if hide_fin_amounts
                else (
                    f"本期销售 {_fmt_yuan(inp.current_sales_cents)} vs "
                    f"基期 {_fmt_yuan(inp.baseline_sales_cents)}"
                )
            ),
        ),
        BusinessChainStage(
            "cash_collection_match",
            "回款与应收匹配",
            cash_state,
            (
                "缺少本期收款记录（回款质量待核）"
                if collection_ratio is None
                else (
                    (
                        "本期收款与应收金额按岗位隐藏（回款覆盖"
                        + ("偏低" if low_collection else "基本同步")
                        + "）"
                    )
                    if hide_fin_amounts
                    else (
                        f"本期收款 {_fmt_yuan(inp.period_payments_cents)}，"
                        f"最新应收 {_fmt_yuan(inp.latest_ar_balance_cents)}"
                    )
                )
            ),
        ),
        BusinessChainStage(
            "return_quality",
            "退货质量核查",
            ret_state,
            (
                "缺少本期退货记录（退货风险待核）"
                if return_ratio is None
                else (
                    (
                        "本期退货金额按岗位隐藏（退货率"
                        + ("偏高" if high_return else "处于安全区间")
                        + "）"
                    )
                    if hide_fin_amounts
                    else f"本期退货 {_fmt_yuan(inp.period_returns_cents)}"
                )
            ),
        ),
        BusinessChainStage(
            "mix_health",
            "产品组合健康度",
            mix_state,
            (
                "缺少单品集中度数据（待核）"
                if inp.top_sku_share_ratio is None
                else ("单品占比过高（疑似冲量压货）" if high_single_sku else "多品组合较为均衡")
            ),
        ),
    )

    if (
        growth_ratio is None
        or collection_ratio is None
        or return_ratio is None
        or (inp.top_sku_share_ratio is None and not low_collection and not high_return)
    ):
        fault_stage = "pending_verification"
        judgment = CurrentJudgment(
            "provisional_insufficient_data",
            fault_stage,
            "回款、退货或基期数据缺失，严禁直接报喜（标为待核）",
            (
                (
                    f"{g.store_display_name}本期已发生销售，但缺少完整基期、收款或退货凭据，"
                    "暂无法区分真增长与赊销/压货伪增长。"
                )
                if hide_fin_amounts
                else (
                    f"{g.store_display_name}本期销售 {_fmt_yuan(inp.current_sales_cents)}，"
                    "但缺少完整基期、收款或退货凭据，暂无法区分真增长与赊销/压货伪增长。"
                )
            ),
            True,
            "缺少完整基期、收款或退货数据",
        )
        hypotheses = (
            CompetingHypothesis(
                "H-CS-MISSING-DATA",
                "收款/退货口径未齐（先补齐再评估增长质量）",
                "pending_verification",
                "verify_cash_and_return_records",
                "在没有回款与退货数据前只看销售额增长极易把坏账当功劳。",
                "导入本期收款单、银行回单与退货单后可准确判定现金质量。",
                "补齐后确认回款同步且退货极低，即可确认真增长。",
                "财务核对本期收款与退货是否已完整导入。",
                "low",
                is_primary=True,
            ),
            CompetingHypothesis(
                "H-CS-HIDDEN-CREDIT",
                "待核风险：表面放量可能伴随大额挂账",
                "cash_collection_match",
                "tighten_credit_and_reconcile",
                "若补齐收款后发现实际回款极低，需立刻收紧授信。",
                "收款覆盖明显偏低且应收余额大幅跃升。",
                "收款与销售额基本同步。",
                "核对客户最新应收快照与银行回单。",
                "low",
            ),
        )
        priority_action = PriorityAction(
            "verify_cash_and_return_records",
            "先补齐收款与退货凭据，再评价该增长质量与返利兑现",
            "finance",
            "low",
            False,
            f"请财务先核实{g.store_display_name}本期收款单、应收快照与退货单完整入库，核清前不据此发放冲量激励。",
            "严防在回款口径缺失时把赊销冲量误奖为健康增长。",
        )
        next_plan = NextVerificationPlan(
            "财务核对本期收款单与退货单导入覆盖度。",
            "finance",
            "low",
            ("补齐本期收款凭据", "补齐本期退货单明细"),
            (
                FlipCondition(
                    "补齐后回款覆盖偏低且应收骤增",
                    "赊销冲量型虚假繁荣",
                    "收紧授信并先追回款",
                ),
            ),
        )
    elif low_collection:
        fault_stage = "cash_collection_match"
        judgment = CurrentJudgment(
            "supported",
            fault_stage,
            "放量但回款偏低，先核对账期与核销" if is_surge else "未触发放量条件，回款偏低仍需核查",
            (
                (
                    f"{g.store_display_name}本期放量但回款偏低，应收与回款金额按岗位隐藏；"
                    "请按结算主体核对到期应收与核销明细，确认是否逾期。"
                )
                if hide_fin_amounts
                else (
                    f"{g.store_display_name}本期销售 {_fmt_yuan(inp.current_sales_cents)}"
                    f"（基期 {_fmt_yuan(inp.baseline_sales_cents)}），"
                    f"但同期收款仅 {_fmt_yuan(inp.period_payments_cents)}，"
                    f"应收余额 {_fmt_yuan(inp.latest_ar_balance_cents)}；"
                    f"同期退货 {_fmt_yuan(inp.period_returns_cents)}。"
                    "请按结算主体核对到期应收与核销明细，确认是否逾期。"
                )
            ),
            False,
        )
        hypotheses = (
            CompetingHypothesis(
                "H-CS-CREDIT-SURGE",
                "账期延长或到期款未收回",
                "cash_collection_match",
                "tighten_credit_and_reconcile",
                "同期回款偏低可能反映资金占用增加，需逐单核查。",
                "对账显示大量新单尚未到期或已逾期，客户以拖代进。",
                "属于大型商超正常跨月集中结算账期且历史回款记录全额准时。",
                "财务逐笔核对大额未核销订单的合同账期与历史准时回款率。",
                "low",
                is_primary=True,
            ),
            CompetingHypothesis(
                "H-CS-TERM-TIMING",
                "合同约定正常月结/跨月账期的时间差",
                "none_detected",
                "hold_no_action",
                "若新增订单全部在月末集中开票且符合书面月结协议，则属正常时间差。",
                "合同账期明确为次月集中结算，且往期到期准时全额回款。",
                "超过约定账期仍未见回款或业务员口头私自延长账期。",
                "核对客户有效期内书面账期协议与往期回款准时率。",
                "low",
            ),
        )
        priority_action = PriorityAction(
            "tighten_credit_and_reconcile",
            "请财务核对书面账期、到期应收和收款核销凭据",
            "finance",
            "low",
            False,
            f"请财务优先核查{g.store_display_name}本期大额未核销订单是否符合书面账期协议，"
            "确认回款节点前暂缓继续扩大赊销额度。",
            "先守住现金回款底线，避免业绩虚胖导致资金链失血。",
        )
        next_plan = NextVerificationPlan(
            "核对书面合同账期、银行回单与大额未核销订单明细。",
            "finance",
            "low",
            ("确认是否存在未经审批的口头延账", "核对业务员代收现结是否已交账"),
            (
                FlipCondition(
                    "全部新单符合书面月结协议且历史回款准时无逾期",
                    "正常跨期账期时间差",
                    "转入常规到期跟踪，暂不锁单",
                ),
            ),
        )
    elif high_return or high_single_sku:
        fault_stage = "return_quality" if high_return else "mix_health"
        judgment = CurrentJudgment(
            "supported",
            fault_stage,
            (
                "放量伴随退货或组合异常，先查终端消化"
                if is_surge
                else "未触发放量条件，仍需核对退货或商品集中度"
            ),
            (
                (
                    f"{g.store_display_name}本期销售伴随退货或组合异常，相关金额按岗位隐藏；"
                    "请核对退货原因和单品集中度，确认门店实际消化情况。"
                )
                if hide_fin_amounts
                else (
                    f"{g.store_display_name}本期销售 {_fmt_yuan(inp.current_sales_cents)}"
                    f"（基期 {_fmt_yuan(inp.baseline_sales_cents)}），"
                    f"同期退货 {_fmt_yuan(inp.period_returns_cents)}；"
                    "请核对退货原因和单品集中度，确认门店实际消化情况。"
                )
            ),
            False,
        )
        hypotheses = (
            CompetingHypothesis(
                "H-CS-STUFFING",
                "月末冲任务/冲返利坎级引发的渠道压货透支",
                fault_stage,
                "audit_stuffing_and_freeze_push",
                "单品畸形放量或伴随退货抬头，往往意味着货压在终端未真正卖给消费者。",
                "抽盘重点门店发现高库存积压，且次期补货频率明显断崖。",
                "大单属于团购/宴席真实一次性消耗，终端无库存积压。",
                "随机抽查头部大额放量订单对应的终端门店实存与效期。",
                "low",
                is_primary=True,
            ),
            CompetingHypothesis(
                "H-CS-ONE-OFF-EVENT",
                "真实节庆/团购一次性大单需求",
                "none_detected",
                "hold_no_action",
                "节庆或宴席团购也会造成短期单品放量，不等于恶意压货。",
                "核对原单备注与回访确认确有真实团购消耗且已全额回款。",
                "货仍堆在门店或下游分销仓库等待退换。",
                "核对大额放量原单用途与终端消化照片。",
                "low",
            ),
        )
        priority_action = PriorityAction(
            "audit_stuffing_and_freeze_push",
            "抽查最大放量单据对应的终端实存与退货原单，核清前暂缓继续冲量压货",
            "boss",
            "low",
            False,
            f"请运营抽查{g.store_display_name}本期大额放量单的终端库存消化与退货原因，"
            "确认非压货透支前不叠加新冲量政策。",
            "尽早识别压货透支可堵住次月大额退货与临期报损黑洞。",
        )
        next_plan = NextVerificationPlan(
            "抽查放量原单对应的终端库龄/余货照片及退货验收单。",
            "ops",
            "low",
            ("核实放量单是否属真实团购消耗或月底冲返利压货",),
            (
                FlipCondition(
                    "确认为真实团购消耗且已全额回款、无积压",
                    "健康一次性增量",
                    "正常复盘并转入先不处理",
                ),
            ),
        )
    else:
        fault_stage = "none_detected"
        judgment = CurrentJudgment(
            "hold_no_action",
            fault_stage,
            "未见赊销虚假繁荣或压货透支异常，建议「先不处理」",
            (
                (
                    f"{g.store_display_name}本期销售与回款、退货组合质量未见异常"
                    "（金额按岗位隐藏），无需风控干预。"
                )
                if hide_fin_amounts
                else (
                    f"{g.store_display_name}本期销售 {_fmt_yuan(inp.current_sales_cents)}"
                    f"（基期 {_fmt_yuan(inp.baseline_sales_cents)}），"
                    f"收款 {_fmt_yuan(inp.period_payments_cents)}，"
                    f"退货 {_fmt_yuan(inp.period_returns_cents)}，"
                    "现金回款与组合质量健康，无需风控干预。"
                )
            ),
            False,
        )
        hypotheses = (
            CompetingHypothesis(
                "H-CS-HEALTHY",
                "健康真实经营表现（回款与退货均在安全区间）",
                "none_detected",
                "hold_no_action",
                "销售、回款、退货与组合四环一致健康，可作正向经验沉淀。",
                "下个周期继续保持稳定回款与低退货。",
                "次月突然出现大额跨月红冲或应收跳档。",
                "保持常规月度复核即可。",
                "low",
                is_primary=True,
            ),
            CompetingHypothesis(
                "H-CS-LAGGED-RETURN",
                "跨月延迟退货风险（当前尚未显现）",
                "return_quality",
                "audit_stuffing_and_freeze_push",
                "部分压货退货会滞后到次月才开退货单。",
                "次月初出现针对本期大单的集中退货红冲。",
                "次月正常复购且退货保持低位。",
                "下月初例行扫一次跨月红冲即可验证。",
                "low",
            ),
        )
        priority_action = PriorityAction(
            "hold_no_action",
            "先不处理",
            "boss",
            "low",
            True,
            "当前回款同步、退货低位且无压货迹象，先不处理（可作为正向案例总结推广）。",
            "不干扰健康增长的片区与客户，只在真风险信号出现时精准出手。",
        )
        next_plan = NextVerificationPlan(
            "下月初例行复核跨月红冲与复购连续性。",
            "finance",
            "low",
            (),
            (
                FlipCondition(
                    "次月出现集中跨月退货或应收账龄跳档",
                    "滞后压货或回款恶化风险",
                    "启动压货抽盘与授信复核",
                ),
            ),
        )

    extra_facts_cs: dict[str, Any] = {}
    if not hide_fin_amounts:
        extra_facts_cs["current_sales_cents"] = inp.current_sales_cents
        extra_facts_cs["baseline_sales_cents"] = inp.baseline_sales_cents
        if inp.period_payments_cents is not None:
            extra_facts_cs["period_payment_cents"] = inp.period_payments_cents
        if inp.latest_ar_balance_cents is not None:
            extra_facts_cs["latest_ar_balance_cents"] = inp.latest_ar_balance_cents
        if inp.period_returns_cents is not None:
            extra_facts_cs["period_return_cents"] = inp.period_returns_cents

    sig = MechanismSignature(
        skill_id=spec.skill_id,
        broken_stage=fault_stage,
        stage_vector={s.stage_id: s.state for s in chain},
        channel_pattern=g.channel_pattern,
        has_unmapped_gap=(fault_stage == "pending_verification"),
    )
    cs_dual = (
        build_risk_growth_dual_path(
            conflict_type=(
                "credit_risk_vs_peak_growth"
                if fault_stage == "cash_collection_match"
                else "stuffing_vs_rebate_tier"
            ),
            business_posture=business_posture,
        )
        if fault_stage in ("cash_collection_match", "return_quality", "mix_health")
        else None
    )
    cs_blindspots: list[str] = []
    if inp.period_returns_cents is None:
        cs_blindspots.append("未证实本期退货覆盖，无法确认退货比例")
    if inp.period_payments_cents is None:
        cs_blindspots.append("缺本期银行/ERP收款实数，无法确认回款同步度")
    if inp.latest_ar_balance_cents is None:
        cs_blindspots.append("缺最新应收快照，无法确认应收跳档幅度")
    if inp.top_sku_share_ratio is None:
        cs_blindspots.append("缺单品集中度口径，未能排查单一SKU集中压货")

    rep = DiagnosisReport(
        skill_id=spec.skill_id,
        skill_version=skill_version_override or spec.version,
        case_id=inp.case_id,
        target_decision=spec.target_decision,
        grain=g,
        business_chain=chain,
        mechanism_signature=sig,
        data_authenticity=inp.data_authenticity,
        is_business_acceptance=False,
        model_binding="none_deterministic_default",
        current_judgment=judgment,
        case_evidence=inp.evidence_items,
        unmapped_records=(),
        retrieved_mechanism_cases=(),
        strongest_alternative=hypotheses[1],
        competing_hypotheses=hypotheses,
        priority_action=priority_action,
        next_verification_and_flip_conditions=next_plan,
        aligned_metrics=AlignedMetrics(
            pos_sales_cents=None if hide_fin_amounts else inp.current_sales_cents
        ),
        disclosures=(
            "本技能跨表联动订单、收款、应收与退货（仅管理/财务/运营/供应链可见），严格只读。",
            *inp.extra_disclosures,
        ),
        extra_verifier_facts=extra_facts_cs,
        risk_growth_dual_path=cs_dual,
        six_dimensions_covered=("财", "客", "货"),
        missing_data_blindspots=tuple(cs_blindspots),
    )
    return rep


# ─────────────────────────────────────────────────────────────────────────────
# PostgreSQL 只读数据库直连入口（复用现有表与 FORCE RLS，零新迁移）
# ─────────────────────────────────────────────────────────────────────────────


def _resolve_visible_store_db(
    session: Session, tenant_id: str, store_canonical_key: str
) -> tuple[str, str, list[int], bool | None]:
    rows = (
        session.execute(
            text(
                """
                SELECT v.customer_id, v.canonical_key, v.name, v.has_cooler
                FROM v_canonical_customers v
                WHERE v.tenant_id = :t
                  AND (
                      v.canonical_key = :ck
                      OR v.external_code = :ck
                      OR ('cust:' || v.source_system || ':' || COALESCE(v.external_code, '')) = :ck
                  )
                  AND (
                      current_setting('app.role', true) IN ('boss','finance','ops','scm','admin')
                      OR EXISTS (
                          SELECT 1 FROM std_assignments a
                          WHERE a.tenant_id = v.tenant_id
                            AND a.customer_id = v.customer_id
                            AND a.rep_user_id = current_setting('app.user_id', true)
                            AND a.valid_to IS NULL
                      )
                  )
                ORDER BY v.customer_id
                """
            ),
            {"t": tenant_id, "ck": store_canonical_key},
        )
        .mappings()
        .all()
    )
    if not rows:
        raise LookupError(
            f"当前岗位权限下未找到门店 {store_canonical_key!r}（不存在或不在本人管辖片区）"
        )
    has_cooler_val = rows[0]["has_cooler"]
    return (
        str(rows[0]["canonical_key"]),
        str(rows[0]["name"]),
        [int(r["customer_id"]) for r in rows],
        bool(has_cooler_val) if has_cooler_val is not None else None,
    )


def _resolve_billing_scope_ids_db(
    session: Session, tenant_id: str, cids: list[int], as_of: date
) -> tuple[list[int], list[int], bool]:
    """解析门店所属结算总部与同组门店口径，确保收款/应收与销售/退货在同一主体粒度对比。"""
    if not cids:
        return [], [], False
    rows = (
        session.execute(
            text(
                "SELECT customer_id, billing_customer_id"
                " FROM std_customers"
                " WHERE tenant_id = :t AND customer_id = ANY(:cids)"
            ),
            {"t": tenant_id, "cids": cids},
        )
        .mappings()
        .all()
    )
    hq_ids: list[int] = []
    for r in rows:
        bc = r["billing_customer_id"]
        if bc is not None:
            bc_i = int(bc)
            if bc_i not in cids and bc_i not in hq_ids:
                hq_ids.append(bc_i)
    if not hq_ids:
        return list(cids), list(cids), False
    hq_has_settlement = bool(
        session.execute(
            text(
                "SELECT EXISTS(SELECT 1 FROM std_payments"
                " WHERE tenant_id = :t AND customer_id = ANY(:hqs) AND business_date<=:as_of)"
            ),
            {"t": tenant_id, "hqs": hq_ids, "as_of": as_of},
        ).scalar()
        or customer_ar(session, tenant_id, hq_ids, as_of) is not None
    )
    if not hq_has_settlement:
        return list(cids), list(cids), False
    group_rows = session.scalars(
        text(
            "SELECT DISTINCT customer_id FROM std_customers"
            " WHERE tenant_id = :t"
            "   AND (customer_id = ANY(:cids)"
            "        OR customer_id = ANY(:hqs)"
            "        OR billing_customer_id = ANY(:hqs))"
        ),
        {"t": tenant_id, "cids": cids, "hqs": hq_ids},
    ).all()
    group_ids = list(dict.fromkeys([*cids, *hq_ids, *(int(x) for x in group_rows)]))
    return group_ids, group_ids, True


def diagnose_whitespace_from_db(
    session: Session,
    tenant_id: str,
    *,
    case_id: str,
    store_canonical_key: str,
    canonical_sku: str,
    window_start: date,
    window_end: date,
    role: str = "boss",
    credit_limit_cents: int | None = None,
    business_posture: BusinessPosture = "unspecified",
) -> DiagnosisReport:
    """复用现有 PostgreSQL 表执行「可卖未卖组合空白」只读诊断。"""
    _assert_pg_readonly_transaction(session)
    ck, store_name, cids, has_cooler = _resolve_visible_store_db(
        session, tenant_id, store_canonical_key
    )
    target_role = str(
        session.scalar(
            text(
                "SELECT COALESCE(MIN(customer_role), 'terminal')"
                " FROM std_customers WHERE tenant_id = :t AND customer_id = ANY(:cids)"
            ),
            {"t": tenant_id, "cids": cids},
        )
        or "terminal"
    )
    prod = (
        session.execute(
            text(
                "SELECT product_id, sku, name, base_category, attr_tags"
                " FROM std_products WHERE tenant_id = :t AND sku = :sku LIMIT 1"
            ),
            {"t": tenant_id, "sku": canonical_sku},
        )
        .mappings()
        .first()
    )
    if prod is None:
        raise LookupError(f"未找到商品规格 {canonical_sku!r}")
    pid = int(prod["product_id"])
    tags = [str(x).lower() for x in (prod["attr_tags"] or ())]
    requires_cooler = any(k in tags for k in ("cold", "chilled", "cooler", "冰柜", "冷藏"))

    ev_list: list[EvidenceItem] = []

    # 1) 最新可售仓库存（必须在内层过滤 is_sellable=TRUE 后再按仓库取最新快照，防残次仓遮蔽主仓）
    stock_day = window_end - timedelta(days=1)
    stock_visible = snapshot_filter(session, "inventory", "s", stock_day)
    inv_row = (
        session.execute(
            text(
                f"""
                WITH latest_sellable AS (
                    SELECT DISTINCT ON (s.warehouse_id)
                           s.snapshot_date,
                           s.available
                    FROM std_inventory_snapshots s
                    JOIN std_warehouses w
                      ON w.warehouse_id = s.warehouse_id AND w.tenant_id = s.tenant_id
                    WHERE s.tenant_id = :t
                      AND s.product_id = :pid
                      AND w.is_sellable = TRUE
                      AND s.snapshot_date < :d_end
                      AND {stock_visible}
                    ORDER BY s.warehouse_id, s.snapshot_date DESC, s.snapshot_id DESC
                )
                SELECT MAX(snapshot_date) AS snap_date,
                       SUM(available) AS avail_qty,
                       COUNT(*) AS cnt,
                       COUNT(*) FILTER (WHERE available IS NULL) AS null_cnt
                FROM latest_sellable
                """
            ),
            {"t": tenant_id, "pid": pid, "d_end": window_end, "as_of": stock_day},
        )
        .mappings()
        .first()
    )
    wh_avail: Decimal | None = None
    if (
        inv_row is not None
        and int(inv_row["cnt"] or 0) > 0
        and int(inv_row["null_cnt"] or 0) == 0
        and inv_row["avail_qty"] is not None
    ):
        wh_avail = Decimal(str(inv_row["avail_qty"]))
        ev_list.append(
            EvidenceItem(
                "EV-WS-INV",
                "warehouse_ready",
                "std_inventory_snapshots",
                _safe_rec_id("INV", canonical_sku),
                inv_row["snap_date"],
                f"erp://std_inventory_snapshots/{canonical_sku}",
                f"可售仓最新结存 {_fmt_dec(wh_avail)}",
            )
        )

    # 2) 目标门店窗口内有效订单与本品净进货量（仅整单被累计红冲冲销才剔除，部分红冲保留净额）
    st_ord = (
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
                                         AND rl.product_id = :pid
                                        THEN rl.base_qty ELSE 0 END),
                               0
                           ) AS rev_target_qty,
                           BOOL_OR(rl.line_id IS NULL) AS has_header_rev
                    FROM std_sales_orders rv
                    LEFT JOIN std_sales_order_lines rl ON rl.order_id = rv.order_id
                    WHERE rv.tenant_id = :t AND rv.is_reversal = TRUE
                      AND rv.order_status = 'confirmed'
                      AND rv.original_doc_id IS NOT NULL
                      AND rv.business_date < :d_end
                    GROUP BY rv.original_doc_id
                ),
                orig AS (
                    SELECT o.order_id, o.doc_no, o.business_date,
                           SUM(CASE WHEN NOT l.is_free_gift THEN l.base_qty ELSE 0 END)
                               AS orig_qty,
                           SUM(CASE WHEN NOT l.is_free_gift AND l.product_id = :pid
                                    THEN l.base_qty ELSE 0 END) AS orig_target_qty
                    FROM std_sales_orders o
                    JOIN std_sales_order_lines l ON l.order_id = o.order_id
                    WHERE o.tenant_id = :t
                      AND o.order_status = 'confirmed'
                      AND NOT o.is_reversal
                      AND COALESCE(o.delivery_store_id, o.billing_customer_id) = ANY(:cids)
                      AND o.business_date >= :d_start AND o.business_date < :d_end
                    GROUP BY o.order_id, o.doc_no, o.business_date
                ),
                eff AS (
                    SELECT o.order_id, o.doc_no, o.business_date,
                           GREATEST(
                               o.orig_target_qty - COALESCE(ro.rev_target_qty, 0), 0
                           ) AS net_target_qty,
                           (o.orig_target_qty < COALESCE(ro.rev_target_qty, 0))
                               AS target_qty_over_rev
                    FROM orig o
                    LEFT JOIN rev_order ro ON ro.original_doc_id = o.order_id
                    WHERE o.orig_qty > 0
                      AND NOT COALESCE(ro.has_header_rev, FALSE)
                      AND COALESCE(ro.rev_qty, 0) < o.orig_qty
                )
                SELECT COUNT(*) AS ord_cnt,
                       (ARRAY_AGG(doc_no ORDER BY business_date DESC, order_id DESC))[1]
                           AS sample_doc,
                       MAX(business_date) AS last_date,
                       COALESCE(SUM(net_target_qty), 0) AS target_qty,
                       COUNT(*) FILTER (WHERE target_qty_over_rev) AS over_rev_cnt
                FROM eff
                """
            ),
            {
                "t": tenant_id,
                "pid": pid,
                "cids": cids,
                "d_start": window_start,
                "d_end": window_end,
            },
        )
        .mappings()
        .one()
    )
    store_orders = int(st_ord["ord_cnt"] or 0)
    target_qty = Decimal(str(st_ord["target_qty"] or 0))
    ws_extra_discs: list[str] = []
    if int(st_ord["over_rev_cnt"] or 0) > 0:
        ws_extra_discs.append(
            f"存在 {int(st_ord['over_rev_cnt'])} 笔部分红冲单的目标商品冲销数量高于原单数量，"
            "已按 0 下限截断并单列待核，请核对原单与红冲单明细。"
        )
    if st_ord["sample_doc"] and st_ord["last_date"]:
        ev_list.append(
            EvidenceItem(
                "EV-WS-ORD",
                "store_active_and_fit",
                "std_sales_orders",
                str(st_ord["sample_doc"]),
                st_ord["last_date"],
                f"erp://std_sales_orders/{st_ord['sample_doc']}",
                f"门店窗口内有效单 {store_orders} 笔，本规格进货 {_fmt_dec(target_qty)}",
            )
        )

    # 3) 同角色活跃门店参照基数（严格按目标店 customer_role 过滤并排除目标店自身）
    peer_row = (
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
                                         AND rl.product_id = :pid
                                        THEN rl.base_qty ELSE 0 END),
                               0
                           ) AS rev_target_qty,
                           BOOL_OR(rl.line_id IS NULL) AS has_header_rev
                    FROM std_sales_orders rv
                    LEFT JOIN std_sales_order_lines rl ON rl.order_id = rv.order_id
                    WHERE rv.tenant_id = :t AND rv.is_reversal = TRUE
                      AND rv.order_status = 'confirmed'
                      AND rv.original_doc_id IS NOT NULL
                      AND rv.business_date < :d_end
                    GROUP BY rv.original_doc_id
                ),
                orig AS (
                    SELECT v.canonical_key, o.order_id,
                           SUM(CASE WHEN NOT l.is_free_gift THEN l.base_qty ELSE 0 END)
                               AS orig_qty,
                           SUM(CASE WHEN NOT l.is_free_gift AND l.product_id = :pid
                                    THEN l.base_qty ELSE 0 END) AS orig_target_qty
                    FROM std_sales_orders o
                    JOIN std_sales_order_lines l ON l.order_id = o.order_id
                    JOIN v_canonical_customers v
                      ON v.tenant_id = o.tenant_id
                     AND v.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
                    WHERE o.tenant_id = :t
                      AND o.order_status = 'confirmed'
                      AND NOT o.is_reversal
                      AND v.customer_role = :target_role
                      AND NOT (COALESCE(o.delivery_store_id, o.billing_customer_id)
                               = ANY(:cids))
                      AND o.business_date >= :d_start AND o.business_date < :d_end
                    GROUP BY v.canonical_key, o.order_id
                ),
                eff AS (
                    SELECT o.canonical_key,
                           GREATEST(
                               o.orig_target_qty - COALESCE(ro.rev_target_qty, 0), 0
                           ) AS net_target_qty
                    FROM orig o
                    LEFT JOIN rev_order ro ON ro.original_doc_id = o.order_id
                    WHERE o.orig_qty > 0
                      AND NOT COALESCE(ro.has_header_rev, FALSE)
                      AND COALESCE(ro.rev_qty, 0) < o.orig_qty
                )
                SELECT COUNT(DISTINCT canonical_key) AS total_active,
                       COUNT(DISTINCT CASE WHEN net_target_qty > 0
                                      THEN canonical_key END) AS adopting_stores
                FROM eff
                """
            ),
            {
                "t": tenant_id,
                "pid": pid,
                "cids": cids,
                "target_role": target_role,
                "d_start": window_start,
                "d_end": window_end,
            },
        )
        .mappings()
        .one()
    )
    peer_total = int(peer_row["total_active"] or 0)
    peer_adopting = int(peer_row["adopting_stores"] or 0)
    ev_list.append(
        EvidenceItem(
            "EV-WS-PEER",
            "peer_proven_gap",
            "std_sales_orders",
            _safe_rec_id("PEER", canonical_sku),
            window_end - timedelta(days=1),
            f"erp://peer_adoption/{canonical_sku}",
            f"同角色活跃门店 {peer_total} 家中有 {peer_adopting} 家已进本规格",
        )
    )

    # 4) 最新应收快照
    ar_row = customer_ar(session, tenant_id, cids, window_end - timedelta(days=1))
    ar_bal: int | None = int(ar_row["bal"]) if ar_row is not None else None
    if ar_row is not None:
        ev_list.append(
            EvidenceItem(
                "EV-WS-AR",
                "credit_safe",
                "std_ar_snapshots",
                _safe_rec_id("AR", ck),
                ar_row["snapshot_date"],
                f"erp://std_ar_snapshots/{ck}",
                "已核查门店最新应收快照"
                if role not in {"boss", "finance", "admin"}
                else f"最新应收 {_fmt_yuan(ar_bal)}",
            )
        )

    grain = CaseGrain(
        store_canonical_key=ck,
        store_display_name=store_name,
        canonical_sku=canonical_sku,
        pack_key=f"pack:{canonical_sku}:base",
        sku_display_name=str(prod["name"]),
        category=str(prod["base_category"] or "未分类"),
        channel="erp_b2b_terminal",
        channel_pattern="b2b_wholesale_supply",
        window_start=window_start,
        window_end=window_end,
    )
    return diagnose_sellable_not_sold_whitespace(
        WhitespaceCaseInput(
            case_id=case_id,
            grain=grain,
            warehouse_available_qty=wh_avail,
            store_orders_in_window=store_orders,
            store_target_sku_qty=target_qty,
            peer_adopting_stores=peer_adopting,
            peer_total_active_stores=peer_total,
            store_has_cooler=has_cooler,
            sku_requires_cooler=requires_cooler,
            ar_balance_cents=ar_bal,
            credit_limit_cents=credit_limit_cents,
            evidence_items=tuple(ev_list),
            data_authenticity="erp_plus_terminal_live",
            extra_disclosures=tuple(ws_extra_discs),
        ),
        role=role,
        business_posture=business_posture,
    )


def _returns_covered(session: Session, tenant_id: str, start: date, end: date) -> bool:
    """空集只有在观察期每天最新一批售后数据均完整时才代表零退货。"""
    covered = session.scalar(
        text(
            """
            SELECT COUNT(*) FROM (
                SELECT DISTINCT ON (business_date) status
                  FROM sync_batch_coverage
                 WHERE tenant_id = :t AND domain = 'returns'
                   AND business_date >= :d0 AND business_date < :d1
                 ORDER BY business_date, coverage_id DESC
            ) latest WHERE status = 'complete'
            """
        ),
        {"t": tenant_id, "d0": start, "d1": end},
    )
    return bool(covered == (end - start).days)


def diagnose_hidden_churn_from_db(
    session: Session,
    tenant_id: str,
    *,
    case_id: str,
    store_canonical_key: str,
    as_of_date: date,
    role: str = "boss",
    lookback_days: int = 180,
    credit_limit_cents: int | None = None,
    business_posture: BusinessPosture = "unspecified",
    config_dir: Path | None = None,
) -> DiagnosisReport:
    """复用现有 PostgreSQL 表执行「门店假流失隐性阻断」只读诊断。"""
    _assert_pg_readonly_transaction(session)
    ck, store_name, cids, _cooler = _resolve_visible_store_db(
        session, tenant_id, store_canonical_key
    )
    hist_start = as_of_date - timedelta(days=max(30, lookback_days))
    ev_list: list[EvidenceItem] = []

    ord_rows = (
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
                      AND rv.original_doc_id IS NOT NULL
                      AND rv.order_status = 'confirmed'
                      AND rv.business_date <= :aod
                    GROUP BY rv.original_doc_id
                ),
                orig AS (
                    SELECT o.order_id, o.doc_no, o.business_date,
                           SUM(CASE WHEN NOT l.is_free_gift THEN l.base_qty ELSE 0 END)
                               AS orig_qty,
                           SUM(CASE WHEN NOT l.is_free_gift
                                    THEN l.trade_qty * l.trade_unit_price_cents ELSE 0 END)
                               AS orig_amt
                    FROM std_sales_orders o
                    JOIN std_sales_order_lines l ON l.order_id = o.order_id
                    WHERE o.tenant_id = :t
                      AND o.order_status = 'confirmed'
                      AND NOT o.is_reversal
                      AND COALESCE(o.delivery_store_id, o.billing_customer_id) = ANY(:cids)
                      AND o.business_date >= :hs AND o.business_date <= :aod
                    GROUP BY o.order_id, o.doc_no, o.business_date
                )
                SELECT o.doc_no, o.business_date,
                       GREATEST(o.orig_amt - COALESCE(rv.rev_amt, 0), 0) AS order_cents,
                       (o.orig_amt < COALESCE(rv.rev_amt, 0)) AS amt_over_rev
                FROM orig o
                LEFT JOIN rev_order rv ON rv.original_doc_id = o.order_id
                WHERE o.orig_qty > 0
                  AND NOT COALESCE(rv.has_header_rev, FALSE)
                  AND COALESCE(rv.rev_qty, 0) < o.orig_qty
                ORDER BY o.business_date ASC, o.order_id ASC
                """
            ),
            {"t": tenant_id, "cids": cids, "hs": hist_start, "aod": as_of_date},
        )
        .mappings()
        .all()
    )
    churn_extra_discs: list[str] = []
    amt_over_rev_cnt = sum(1 for r in ord_rows if r["amt_over_rev"])
    if amt_over_rev_cnt > 0:
        churn_extra_discs.append(
            f"存在 {amt_over_rev_cnt} 笔部分红冲订单的冲销金额高于原单金额，"
            "已按 0 下限截断并单列待核，请财务核对原单与红冲价差。"
        )
    order_count = len(ord_rows)
    med_gap: Decimal | None = None
    avg_gap_float: float | None = None
    days_since: int | None = None
    last_ratio: Decimal | None = None
    if ord_rows:
        unique_dates = sorted({r["business_date"] for r in ord_rows})
        if len(unique_dates) >= 2:
            gaps = [
                (unique_dates[i] - unique_dates[i - 1]).days
                for i in range(1, len(unique_dates))
                if (unique_dates[i] - unique_dates[i - 1]).days > 0
            ]
            if gaps:
                med_gap = Decimal(str(median(gaps))).quantize(Decimal("0.1"))
                avg_gap_float = float(sum(gaps)) / float(len(gaps))
        last_row = ord_rows[-1]
        days_since = (as_of_date - last_row["business_date"]).days
        ev_list.append(
            EvidenceItem(
                "EV-CHURN-LASTORD",
                "reorder_gap_signal",
                "std_sales_orders",
                str(last_row["doc_no"]),
                last_row["business_date"],
                f"erp://std_sales_orders/{last_row['doc_no']}",
                f"最近有效订单 {last_row['doc_no']}，距今 {days_since} 天",
            )
        )
        if len(ord_rows) >= 3:
            prior_amts = [Decimal(str(r["order_cents"])) for r in ord_rows[:-1]]
            med_prior = Decimal(str(median(prior_amts)))
            if med_prior > Decimal("0"):
                last_ratio = (Decimal(str(last_row["order_cents"])) / med_prior).quantize(
                    Decimal("0.01")
                )

    ar_row = customer_ar(session, tenant_id, cids, as_of_date)
    ar_bal = int(ar_row["bal"]) if ar_row is not None else None
    if ar_row is not None:
        ev_list.append(
            EvidenceItem(
                "EV-CHURN-AR",
                "ar_lock_check",
                "std_ar_snapshots",
                _safe_rec_id("AR", ck),
                ar_row["snapshot_date"],
                f"erp://std_ar_snapshots/{ck}",
                "已核查门店应收快照"
                if role not in {"boss", "finance", "admin"}
                else f"最新应收余额 {_fmt_yuan(ar_bal)}",
            )
        )

    ret_start = as_of_date - timedelta(days=45)
    ret_rows = (
        session.execute(
            text(
                """
                WITH rev_ret AS (
                    SELECT rv.original_doc_id,
                           COALESCE(
                               SUM(CASE WHEN rvl.line_id IS NOT NULL AND NOT rvl.is_free_gift
                                        THEN rvl.base_qty ELSE 0 END),
                               0
                           ) AS rev_qty,
                           COALESCE(
                               SUM(CASE WHEN rvl.line_id IS NOT NULL AND NOT rvl.is_free_gift
                                        THEN rvl.trade_qty * rvl.trade_unit_price_cents
                                        ELSE 0 END),
                               0
                           ) AS rev_amt,
                           BOOL_OR(rvl.line_id IS NULL) AS has_header_rev
                    FROM std_returns rv
                    LEFT JOIN std_return_lines rvl ON rvl.return_id = rv.return_id
                    WHERE rv.tenant_id = :t
                      AND rv.is_reversal = TRUE
                      AND rv.return_status = 'confirmed'
                      AND rv.original_doc_id IS NOT NULL
                      AND rv.business_date <= :aod
                    GROUP BY rv.original_doc_id
                ),
                orig_ret AS (
                    SELECT r.return_id, r.doc_no, r.business_date,
                           BOOL_OR(rl.line_id IS NOT NULL) AS has_lines,
                           COALESCE(
                               SUM(CASE WHEN rl.line_id IS NOT NULL AND NOT rl.is_free_gift
                                        THEN rl.base_qty ELSE 0 END),
                               0
                           ) AS orig_qty,
                           CASE
                               WHEN BOOL_OR(rl.line_id IS NOT NULL) THEN
                                   SUM(CASE WHEN rl.is_free_gift THEN 0
                                            ELSE rl.trade_qty * rl.trade_unit_price_cents END)
                               ELSE r.header_return_amount_cents
                           END AS orig_amt
                    FROM std_returns r
                    LEFT JOIN std_return_lines rl ON rl.return_id = r.return_id
                    WHERE r.tenant_id = :t
                      AND NOT r.is_reversal
                      AND r.return_status = 'confirmed'
                      AND r.customer_id = ANY(:cids)
                      AND r.business_date >= :rs AND r.business_date <= :aod
                    GROUP BY r.return_id, r.doc_no, r.business_date, r.header_return_amount_cents
                )
                SELECT o.doc_no, o.business_date,
                       CASE
                           WHEN o.orig_amt IS NULL THEN NULL
                           ELSE GREATEST(o.orig_amt - COALESCE(rv.rev_amt, 0), 0)
                       END AS ret_cents,
                       (o.orig_amt IS NOT NULL AND o.orig_amt < COALESCE(rv.rev_amt, 0))
                           AS ret_amt_over_rev
                FROM orig_ret o
                LEFT JOIN rev_ret rv ON rv.original_doc_id = o.return_id
                WHERE NOT COALESCE(rv.has_header_rev, FALSE)
                  AND (
                      (o.has_lines AND o.orig_qty > 0 AND COALESCE(rv.rev_qty, 0) < o.orig_qty)
                      OR (
                          NOT o.has_lines
                          AND (
                              o.orig_amt IS NULL
                              OR o.orig_amt > COALESCE(rv.rev_amt, 0)
                          )
                      )
                  )
                ORDER BY o.business_date DESC
                LIMIT 10
                """
            ),
            {"t": tenant_id, "cids": cids, "rs": ret_start, "aod": as_of_date},
        )
        .mappings()
        .all()
    )
    ret_amt_over_rev_cnt = sum(1 for r in ret_rows if r["ret_amt_over_rev"])
    if ret_amt_over_rev_cnt > 0:
        churn_extra_discs.append(
            f"存在 {ret_amt_over_rev_cnt} 笔部分红冲退货单的冲销金额高于原退货单金额，"
            "已按 0 下限截断并单列待核，请财务核对退货红冲价差。"
        )
    ret_cnt = (
        len(ret_rows)
        if ret_rows
        or _returns_covered(session, tenant_id, ret_start, as_of_date + timedelta(days=1))
        else None
    )
    ret_cents = (
        sum(round_cents_decimal(Decimal(str(r["ret_cents"]))) for r in ret_rows)
        if ret_cnt is not None and all(r["ret_cents"] is not None for r in ret_rows)
        else None
    )
    for idx, rr in enumerate(ret_rows[:3], 1):
        ev_list.append(
            EvidenceItem(
                f"EV-CHURN-RET-{idx:02d}",
                "return_dispute_check",
                "std_returns",
                str(rr["doc_no"]),
                rr["business_date"],
                f"erp://std_returns/{rr['doc_no']}",
                f"近期退货单 {rr['doc_no']}",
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
        window_start=hist_start,
        window_end=as_of_date + timedelta(days=1),
    )
    from shangmao.diagnosis.flywheel_store import _clamp_decimal, load_active_skill_policy_db

    active_pol = load_active_skill_policy_db(session, tenant_id, "apparent_churn_hidden_blocker")
    eff_mult = _clamp_decimal(
        active_pol.params.get("overdue_gap_multiplier"),
        default=Decimal("1.5"),
        lo=Decimal("1.2"),
        hi=Decimal("2.5"),
    )

    v3_result: LocalDiagLabelResult | None = None
    if (
        order_count >= 3
        and med_gap is not None
        and med_gap > Decimal("0")
        and days_since is not None
    ):
        diag_cli, diag_bundle, _ = load_local_diag_client(config_dir)
        if diag_bundle is not None:
            t0_start = as_of_date - timedelta(days=60)
            t0_mid = as_of_date - timedelta(days=30)
            t0_rows = [r for r in ord_rows if r["business_date"] >= t0_start]
            span_days = max(60, (as_of_date - hist_start).days)
            t0_freq = (
                len(t0_rows)
                if len(t0_rows) >= 2
                else max(2, round(float(order_count) * 60.0 / float(span_days)))
            )
            eff_avg_gap = avg_gap_float if avg_gap_float and avg_gap_float > 0 else float(med_gap)
            silence_ratio = float(days_since) / max(1.0, eff_avg_gap)
            if len(t0_rows) >= 2:
                h1_c = sum(int(r["order_cents"]) for r in t0_rows if r["business_date"] < t0_mid)
                h2_c = sum(int(r["order_cents"]) for r in t0_rows if r["business_date"] >= t0_mid)
            else:
                first_d = ord_rows[0]["business_date"]
                mid_d = first_d + timedelta(days=max(1, (as_of_date - first_d).days // 2))
                h1_c = sum(int(r["order_cents"]) for r in ord_rows if r["business_date"] < mid_d)
                h2_c = sum(int(r["order_cents"]) for r in ord_rows if r["business_date"] >= mid_d)
            h2_vs_h1 = min(5.0, float(h2_c) / float(h1_c)) if h1_c > 0 else None
            sales_45d = sum(
                int(r["order_cents"]) for r in ord_rows if r["business_date"] >= ret_start
            )
            sales_win = sales_45d if sales_45d > 0 else sum(int(r["order_cents"]) for r in ord_rows)
            ret_ratio: float | None = None
            if ret_cnt is not None:
                if ret_cnt == 0:
                    ret_ratio = 0.0
                elif ret_cents is not None and sales_win > 0:
                    ret_ratio = min(5.0, float(ret_cents) / float(sales_win))
            v3_features: dict[str, Any] = {
                "t0_order_freq": t0_freq,
                "avg_reorder_interval_days": round(eff_avg_gap, 4),
                "days_since_last_order": days_since,
                "silence_to_interval_ratio": round(silence_ratio, 4),
                "last_order_to_median_ratio": (
                    float(last_ratio) if last_ratio is not None else None
                ),
                "return_to_sales_ratio": (round(ret_ratio, 4) if ret_ratio is not None else None),
                "t0_second_half_vs_first_half_trend": (
                    round(h2_vs_h1, 4) if h2_vs_h1 is not None else None
                ),
            }
            v3_result = diag_cli.diagnose_one(
                "store_churn_diag",
                v3_features,
                viewer_role=role,
            )

    return diagnose_apparent_churn_hidden_blocker(
        HiddenChurnCaseInput(
            case_id=case_id,
            grain=grain,
            historical_order_count=order_count,
            median_gap_days=med_gap,
            days_since_last_order=days_since,
            last_order_vs_median_ratio=last_ratio,
            ar_balance_cents=ar_bal,
            credit_limit_cents=credit_limit_cents,
            recent_return_count=ret_cnt,
            recent_return_cents=ret_cents,
            evidence_items=tuple(ev_list),
            data_authenticity="erp_plus_terminal_live",
            extra_disclosures=tuple(churn_extra_discs),
            local_model_result=v3_result,
        ),
        role=role,
        business_posture=business_posture,
        overdue_gap_multiplier=eff_mult,
        skill_version_override=active_pol.version,
    )


def diagnose_credit_stuffing_from_db(
    session: Session,
    tenant_id: str,
    *,
    case_id: str,
    store_canonical_key: str,
    baseline_start: date,
    baseline_end: date,
    current_start: date,
    current_end: date,
    role: str = "boss",
    business_posture: BusinessPosture = "unspecified",
) -> DiagnosisReport:
    """复用现有 PostgreSQL 表执行「赊销虚假繁荣与压货透支」只读诊断。"""
    if role not in STAFF_ROLE_SET:
        raise PermissionError(
            f"403: 当前岗位（{role}）无权执行赊销与回款质量诊断（仅限管理/财务/运营/供应链）"
        )
    _assert_pg_readonly_transaction(session)
    ck, store_name, cids, _cooler = _resolve_visible_store_db(
        session, tenant_id, store_canonical_key
    )
    ev_list: list[EvidenceItem] = []
    sales_scope_ids, pay_scope_ids, uses_hq_settlement = _resolve_billing_scope_ids_db(
        session, tenant_id, cids, current_end - timedelta(days=1)
    )
    hq_hint = "（按结算总部及关联门店合并口径）" if uses_hq_settlement else ""

    def _sales_sum(d0: date, d1: date) -> tuple[int, str | None, date | None, int, int]:
        # 销售总额、单品集中度和抽样原单共用有效行。红冲单本身不能作核销凭据。
        row = session.execute(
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
                                        THEN ROUND(rl.trade_qty * rl.trade_unit_price_cents)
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
                rev_item AS (
                    SELECT rv.original_doc_id, rl.product_id,
                           SUM(CASE WHEN NOT rl.is_free_gift
                                    THEN ROUND(rl.trade_qty * rl.trade_unit_price_cents)
                                    ELSE 0 END) AS rev_amt
                    FROM std_sales_orders rv
                    JOIN std_sales_order_lines rl ON rl.order_id = rv.order_id
                    WHERE rv.tenant_id = :t AND rv.is_reversal
                      AND rv.order_status = 'confirmed'
                      AND rv.original_doc_id IS NOT NULL
                      AND rv.business_date < :d1
                    GROUP BY rv.original_doc_id, rl.product_id
                ),
                orig AS (
                    SELECT o.order_id, o.doc_no, o.business_date,
                           SUM(CASE WHEN NOT l.is_free_gift THEN l.base_qty ELSE 0 END)
                               AS orig_qty,
                           SUM(CASE WHEN NOT l.is_free_gift
                                    THEN ROUND(l.trade_qty * l.trade_unit_price_cents)
                                    ELSE 0 END) AS orig_amt
                    FROM std_sales_orders o
                    JOIN std_sales_order_lines l ON l.order_id = o.order_id
                    WHERE o.tenant_id = :t AND o.order_status = 'confirmed'
                      AND NOT o.is_reversal
                      AND COALESCE(o.delivery_store_id, o.billing_customer_id) = ANY(:scids)
                      AND o.business_date >= :d0 AND o.business_date < :d1
                    GROUP BY o.order_id, o.doc_no, o.business_date
                ),
                orig_item AS (
                    SELECT o.order_id, l.product_id,
                           SUM(CASE WHEN NOT l.is_free_gift
                                    THEN ROUND(l.trade_qty * l.trade_unit_price_cents)
                                    ELSE 0 END) AS amt
                    FROM std_sales_orders o
                    JOIN std_sales_order_lines l ON l.order_id = o.order_id
                    WHERE o.tenant_id = :t AND o.order_status = 'confirmed'
                      AND NOT o.is_reversal
                      AND COALESCE(o.delivery_store_id, o.billing_customer_id) = ANY(:scids)
                      AND o.business_date >= :d0 AND o.business_date < :d1
                    GROUP BY o.order_id, l.product_id
                ),
                eff AS (
                    SELECT o.order_id, o.doc_no, o.business_date,
                           GREATEST(o.orig_amt - COALESCE(rv.rev_amt, 0), 0) AS net_amt,
                           (o.orig_amt < COALESCE(rv.rev_amt, 0)) AS amt_over_rev
                    FROM orig o
                    LEFT JOIN rev_order rv ON rv.original_doc_id = o.order_id
                    WHERE o.orig_qty > 0
                      AND NOT COALESCE(rv.has_header_rev, FALSE)
                      AND COALESCE(rv.rev_qty, 0) < o.orig_qty
                ),
                eff_item AS (
                    SELECT oi.product_id,
                           GREATEST(oi.amt - COALESCE(ri.rev_amt, 0), 0) AS net_amt,
                           (oi.amt < COALESCE(ri.rev_amt, 0)) AS item_amt_over_rev
                    FROM orig_item oi
                    JOIN eff e ON e.order_id = oi.order_id
                    LEFT JOIN rev_item ri
                      ON ri.original_doc_id = oi.order_id
                     AND ri.product_id = oi.product_id
                )
                SELECT COALESCE((SELECT SUM(net_amt) FROM eff), 0),
                       (SELECT doc_no FROM eff
                        ORDER BY business_date DESC, order_id DESC LIMIT 1),
                       (SELECT MAX(business_date) FROM eff),
                       COALESCE((
                           SELECT SUM(net_amt) FROM eff_item
                           GROUP BY product_id ORDER BY SUM(net_amt) DESC LIMIT 1
                       ), 0),
                       (SELECT COUNT(*) FROM eff WHERE amt_over_rev)
                       + (SELECT COUNT(*) FROM eff_item WHERE item_amt_over_rev)
                """
            ),
            {"t": tenant_id, "scids": sales_scope_ids, "d0": d0, "d1": d1},
        ).one()
        return int(row[0]), row[1], row[2], int(row[3]), int(row[4] or 0)

    base_cents, base_doc, base_dt, _, base_over_rev = _sales_sum(baseline_start, baseline_end)
    cur_cents, cur_doc, cur_dt, top_cents, cur_over_rev = _sales_sum(current_start, current_end)
    cs_extra_discs: list[str] = []
    if base_over_rev + cur_over_rev > 0:
        cs_extra_discs.append(
            f"存在 {base_over_rev + cur_over_rev} 笔部分红冲单/品项的冲销金额高于原单金额，"
            "已按 0 下限截断并单列待核，请财务核对原单与红冲价差。"
        )
    if cur_doc and cur_dt:
        ev_list.append(
            EvidenceItem(
                "EV-CS-CUR",
                "order_surge",
                "std_sales_orders",
                cur_doc,
                cur_dt,
                f"erp://std_sales_orders/{cur_doc}",
                (
                    "本期销售合计（样例单据，金额按岗位隐藏）"
                    if role not in {"boss", "finance", "admin"}
                    else f"本期销售合计（样例单据）{_fmt_yuan(cur_cents)}{hq_hint}"
                ),
            )
        )
    if base_doc and base_dt:
        ev_list.append(
            EvidenceItem(
                "EV-CS-BASE",
                "order_surge",
                "std_sales_orders",
                base_doc,
                base_dt,
                f"erp://std_sales_orders/{base_doc}",
                (
                    "基期销售合计（样例单据，金额按岗位隐藏）"
                    if role not in {"boss", "finance", "admin"}
                    else f"基期销售合计（样例单据）{_fmt_yuan(base_cents)}{hq_hint}"
                ),
            )
        )

    pay_row = (
        session.execute(
            text(
                """
                SELECT COUNT(*) AS cnt,
                        COALESCE(SUM(amount_cents), 0) AS pay_amt,
                       (ARRAY_AGG(doc_no ORDER BY business_date DESC,
                                  payment_id DESC))[1] AS doc_no,
                       MAX(business_date) AS bdate
                FROM std_payments
                WHERE tenant_id = :t AND customer_id = ANY(:pcids)
                  AND business_date >= :d0 AND business_date < :d1
                """
            ),
            {"t": tenant_id, "pcids": pay_scope_ids, "d0": current_start, "d1": current_end},
        )
        .mappings()
        .one()
    )
    # 目前导入协议不含收款逐日覆盖声明。其他主体或期间的回单无法证明本期零收款。
    pay_cents: int | None = int(pay_row["pay_amt"]) if pay_row["cnt"] else None
    if pay_row["doc_no"] and pay_row["bdate"]:
        ev_list.append(
            EvidenceItem(
                "EV-CS-PAY",
                "cash_collection_match",
                "std_payments",
                str(pay_row["doc_no"]),
                pay_row["bdate"],
                f"erp://std_payments/{pay_row['doc_no']}",
                (
                    "本期收款合计（样例单据，金额按岗位隐藏）"
                    if role not in {"boss", "finance", "admin"}
                    else f"本期收款合计（样例单据）{_fmt_yuan(pay_cents)}{hq_hint}"
                ),
            )
        )

    ar_row = customer_ar(session, tenant_id, pay_scope_ids, current_end - timedelta(days=1))
    ar_bal: int | None = int(ar_row["bal"]) if ar_row is not None else None
    if ar_row is not None:
        ev_list.append(
            EvidenceItem(
                "EV-CS-AR",
                "cash_collection_match",
                "std_ar_snapshots",
                _safe_rec_id("AR", ck),
                ar_row["snapshot_date"],
                f"erp://std_ar_snapshots/{ck}",
                (
                    "已核查门店最新应收快照"
                    if role not in {"boss", "finance", "admin"}
                    else f"最新应收余额 {_fmt_yuan(ar_bal)}{hq_hint}"
                ),
            )
        )

    ret_row = (
        session.execute(
            text(
                """
                SELECT COALESCE(SUM(
                           (CASE WHEN r.is_reversal THEN -1 ELSE 1 END)
                           * CASE WHEN rl.line_id IS NULL THEN r.header_return_amount_cents
                                  WHEN rl.is_free_gift OR src.is_free_gift THEN 0
                                  ELSE rl.trade_qty * rl.trade_unit_price_cents END
                       ), 0) AS ret_amt,
                       BOOL_OR(rl.line_id IS NULL) AS has_header,
                       BOOL_OR(rl.line_id IS NULL AND r.header_return_amount_cents IS NULL)
                           AS missing_amount,
                       (ARRAY_AGG(r.doc_no ORDER BY r.business_date DESC,
                                  r.return_id DESC))[1] AS doc_no,
                       MAX(r.business_date) AS bdate
                FROM std_returns r
                LEFT JOIN std_return_lines rl ON rl.return_id = r.return_id
                LEFT JOIN std_sales_order_lines src
                  ON src.line_id = rl.source_line_id AND src.tenant_id = :t
                WHERE r.tenant_id = :t AND r.customer_id = ANY(:scids)
                  AND r.return_status = 'confirmed'
                  AND r.business_date >= :d0 AND r.business_date < :d1
                """
            ),
            {"t": tenant_id, "scids": sales_scope_ids, "d0": current_start, "d1": current_end},
        )
        .mappings()
        .one()
    )
    ret_cents = (
        round_cents_decimal(Decimal(str(ret_row["ret_amt"])))
        if not ret_row["missing_amount"]
        and (ret_row["doc_no"] or _returns_covered(session, tenant_id, current_start, current_end))
        else None
    )
    if ret_row["doc_no"] and ret_row["bdate"]:
        ev_list.append(
            EvidenceItem(
                "EV-CS-RET",
                "return_quality",
                "std_returns",
                str(ret_row["doc_no"]),
                ret_row["bdate"],
                f"erp://std_returns/{ret_row['doc_no']}",
                (
                    "本期退货合计（样例单据，金额按岗位隐藏）"
                    if role not in {"boss", "finance", "admin"}
                    else f"本期退货合计（样例单据）{_fmt_yuan(ret_cents)}{hq_hint}"
                )
                + ("（含未拆明细退货）" if ret_row["has_header"] else ""),
            )
        )

    top_share = (
        (Decimal(top_cents) / Decimal(cur_cents)).quantize(Decimal("0.0001"))
        if cur_cents > 0
        else None
    )

    grain = CaseGrain(
        store_canonical_key=ck,
        store_display_name=store_name,
        canonical_sku="PORTFOLIO-ALL",
        pack_key="pack:PORTFOLIO-ALL:store",
        sku_display_name="客户全品组合",
        category="全品类",
        channel="erp_b2b_terminal",
        channel_pattern="b2b_wholesale_supply",
        window_start=current_start,
        window_end=current_end,
    )
    return diagnose_credit_fueled_growth_or_stuffing(
        CreditStuffingCaseInput(
            case_id=case_id,
            grain=grain,
            current_sales_cents=cur_cents,
            baseline_sales_cents=base_cents,
            period_payments_cents=pay_cents,
            latest_ar_balance_cents=ar_bal,
            period_returns_cents=ret_cents,
            top_sku_share_ratio=top_share,
            evidence_items=tuple(ev_list),
            data_authenticity="erp_plus_terminal_live",
            extra_disclosures=tuple(cs_extra_discs),
        ),
        role=role,
        business_posture=business_posture,
    )
