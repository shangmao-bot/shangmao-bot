"""目标与毛利模块纯确定性算账核心（整数分 + Decimal ROUND_HALF_UP，零 DB 依赖）。

完全实现 Claude 红队终审 PASS v2.3 §3.2 ~ §3.4 的全部公式与 8 步状态优先级。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal

from shangmao.money import round_cents_decimal
from shangmao.targets.models import (
    BrandSource,
    BreakEvenStatus,
    PaceHint,
    RebateStatus,
    WindowType,
)


def resolve_brand_identity(
    *,
    ontology_node_code: str | None,
    ontology_node_name: str | None,
    attr_tags: Sequence[str] | None,
    base_category: str | None,
) -> tuple[str, str, BrandSource]:
    """带来源前缀的品牌键确定性解析链（ont: -> tag: -> cat:）。"""
    node_code = str(ontology_node_code or "").strip()
    if node_code:
        disp = str(ontology_node_name or "").strip() or node_code
        return f"ont:{node_code}", disp, "ontology"

    for raw_tag in attr_tags or ():
        s = str(raw_tag or "").strip()
        low = s.lower()
        for prefix in ("brand:", "brand=", "品牌:", "品牌="):
            if low.startswith(prefix):
                val = s[len(prefix) :].strip()
                if val:
                    return f"tag:{val}", val, "product_tag"

    cat = str(base_category or "").strip() or "未分类"
    return f"cat:{cat}", cat, "category_fallback"


def compute_rate_bps(numerator_cents: int, denominator_cents: int) -> int | None:
    """确定性万分比（如 13.25% -> 1325），分母 <= 0 返回 None。"""
    if denominator_cents <= 0:
        return None
    val = (Decimal(numerator_cents) * Decimal(10000)) / Decimal(denominator_cents)
    return int(val.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def compute_margin_gap_and_surplus(
    *,
    covered_net_sales_cents: int,
    actual_gp1_cents: int,
    std_front_gm_bps: int,
) -> tuple[int, int, int]:
    """返回 (required_gp1_cents, margin_gap_cents, front_surplus_cents)。"""
    required_gp1 = round_cents_decimal(
        Decimal(covered_net_sales_cents) * Decimal(std_front_gm_bps) / Decimal(10000)
    )
    margin_gap = max(0, required_gp1 - actual_gp1_cents)
    front_surplus = max(0, actual_gp1_cents - required_gp1)
    return required_gp1, margin_gap, front_surplus


def compute_pace_metrics(
    *,
    actual_cents: int | None,
    target_cents: int | None,
    remaining_days: int,
    recent_7d_daily_cents: int | None,
) -> tuple[int | None, int | None, int | None, PaceHint]:
    """返回 (completion_pct, remaining_cents, required_daily_cents, pace_hint)。"""
    if actual_cents is None or target_cents is None or target_cents <= 0:
        return None, None, None, "unavailable"
    pct = int(
        (Decimal(actual_cents) * Decimal(100) / Decimal(target_cents)).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        )
    )
    remaining = max(0, target_cents - actual_cents)
    if remaining_days <= 0:
        return pct, remaining, None, "normal"
    req_daily = int(
        (Decimal(remaining) / Decimal(remaining_days)).quantize(
            Decimal("1"), rounding=ROUND_CEILING
        )
    )
    if remaining == 0:
        return pct, 0, 0, "normal"
    if recent_7d_daily_cents is not None and recent_7d_daily_cents > 0:
        ratio = Decimal(req_daily) / Decimal(recent_7d_daily_cents)
        if ratio >= Decimal("1.25"):
            return pct, remaining, req_daily, "need_speedup"
    return pct, remaining, req_daily, "normal"


@dataclass(frozen=True)
class FeeLedgerRowInput:
    """来自 fin_fee_ledger 的单行确定性输入。"""

    entry_id: int
    receivable_cents: int
    claimed_cents: int | None
    confirmed_comp_cents: int
    received_cents: int
    advanced_cents: int
    cost_offset_cents: int
    unique_offset_target: str | None
    subsidy_already_in_book_cost: bool


@dataclass(frozen=True)
class RebatePoolOutcome:
    """厂投四态聚合、防双计披露与保本兑现底线结果。"""

    rebate_status: RebateStatus
    accrued_cents: int | None
    claimed_cents: int | None
    confirmed_comp_cents: int | None
    received_cents: int | None
    pending_rebate_cents: int | None
    over_received_cents: int | None
    total_advanced_cents: int | None
    excluded_rows_advanced_cents: int | None
    advance_overhang_cents: int | None
    eligible_cost_offset_disclosed_cents: int | None
    excluded_book_cost_subsidy_cents: int | None
    net_policy_rebate_cents: int | None
    break_even_status: BreakEvenStatus
    break_even_fulfillment_pct: int | None
    break_even_deficit_cents: int | None


def compute_rebate_pool_and_break_even(
    *,
    rows: Sequence[FeeLedgerRowInput],
    window_type: WindowType,
    margin_gap_cents: int | None,
    front_surplus_cents: int | None,
    unallocated_counterparty: bool = False,
) -> RebatePoolOutcome:
    """严格按 v2.3 §3.4 实现净厂投池（保留排除行垫付）与 8 步兑现底线优先级。"""
    if window_type == "cross_month":
        return RebatePoolOutcome(
            rebate_status="cross_month",
            accrued_cents=None,
            claimed_cents=None,
            confirmed_comp_cents=None,
            received_cents=None,
            pending_rebate_cents=None,
            over_received_cents=None,
            total_advanced_cents=None,
            excluded_rows_advanced_cents=None,
            advance_overhang_cents=None,
            eligible_cost_offset_disclosed_cents=None,
            excluded_book_cost_subsidy_cents=None,
            net_policy_rebate_cents=None,
            break_even_status="cross_month_unsupported",
            break_even_fulfillment_pct=None,
            break_even_deficit_cents=None,
        )

    if unallocated_counterparty:
        return RebatePoolOutcome(
            rebate_status="unallocated_counterparty",
            accrued_cents=None,
            claimed_cents=None,
            confirmed_comp_cents=None,
            received_cents=None,
            pending_rebate_cents=None,
            over_received_cents=None,
            total_advanced_cents=None,
            excluded_rows_advanced_cents=None,
            advance_overhang_cents=None,
            eligible_cost_offset_disclosed_cents=None,
            excluded_book_cost_subsidy_cents=None,
            net_policy_rebate_cents=None,
            break_even_status=(
                "margin_unavailable" if margin_gap_cents is None else "unallocated_counterparty"
            ),
            break_even_fulfillment_pct=None,
            break_even_deficit_cents=None,
        )

    # 任一行 cost_offset_cents > 0 且 unique_offset_target IS NULL -> Fail-Closed
    for r in rows:
        if r.cost_offset_cents > 0 and r.unique_offset_target is None:
            return RebatePoolOutcome(
                rebate_status="offset_target_unverified",
                accrued_cents=None,
                claimed_cents=None,
                confirmed_comp_cents=None,
                received_cents=None,
                pending_rebate_cents=None,
                over_received_cents=None,
                total_advanced_cents=None,
                excluded_rows_advanced_cents=None,
                advance_overhang_cents=None,
                eligible_cost_offset_disclosed_cents=None,
                excluded_book_cost_subsidy_cents=None,
                net_policy_rebate_cents=None,
                break_even_status=(
                    "margin_unavailable" if margin_gap_cents is None else "offset_target_unverified"
                ),
                break_even_fulfillment_pct=None,
                break_even_deficit_cents=None,
            )

    excl_rows = [
        r
        for r in rows
        if r.subsidy_already_in_book_cost or r.unique_offset_target == "purchase_cost"
    ]
    elig_rows = [
        r
        for r in rows
        if not (r.subsidy_already_in_book_cost or r.unique_offset_target == "purchase_cost")
    ]

    rebate_status: RebateStatus
    if not rows:
        rebate_status = "none"
        eligible_gross = 0
        claimed_sum: int | None = None
        confirmed_sum = 0
        received_sum = 0
        total_adv = 0
        excl_adv = 0
        elig_offset_disc = 0
        excl_book_sub_disc = 0
    else:
        rebate_status = "ready"
        eligible_gross = sum(max(0, r.receivable_cents - r.cost_offset_cents) for r in elig_rows)
        claimed_vals = [r.claimed_cents for r in elig_rows if r.claimed_cents is not None]
        claimed_sum = sum(claimed_vals) if claimed_vals else None
        confirmed_sum = sum(r.confirmed_comp_cents for r in elig_rows)
        received_sum = sum(r.received_cents for r in elig_rows)
        total_adv = sum(r.advanced_cents for r in rows)
        excl_adv = sum(r.advanced_cents for r in excl_rows)
        elig_offset_disc = sum(r.cost_offset_cents for r in elig_rows)
        excl_book_sub_disc = sum(r.receivable_cents for r in excl_rows)

    raw_net_pool = eligible_gross - total_adv
    if raw_net_pool < 0:
        advance_overhang = -raw_net_pool
        net_policy_rebate = 0
    else:
        advance_overhang = 0
        net_policy_rebate = raw_net_pool

    raw_pending = eligible_gross - received_sum
    pending_rebate = max(0, raw_pending)
    over_received = max(0, -raw_pending)

    # 8 步保本兑现底线状态优先级（1..3 已在上方处理，此处接 2, 4, 5, 6, 7, 8）
    be_status: BreakEvenStatus
    be_pct: int | None = None
    be_deficit: int | None = None

    if margin_gap_cents is None:
        be_status = "margin_unavailable"
    else:
        surplus = front_surplus_cents or 0
        # 第 4 步：垫付倒挂超过前台盈余，即使 margin_gap == 0 也必须红灯！
        if advance_overhang > surplus:
            be_status = "advance_exceeds_receivable"
            be_deficit = margin_gap_cents + advance_overhang - surplus
        # 第 5 步：前台达标且足以兜住全部垫付
        elif margin_gap_cents == 0:
            be_status = "front_sufficient"
            be_pct = 0
        # 第 6 步：无净厂投池可兜
        elif net_policy_rebate == 0:
            be_status = "no_rebate"
            be_deficit = margin_gap_cents + advance_overhang
        # 第 7 步：全额兑现仍不够补缺口
        elif margin_gap_cents > net_policy_rebate:
            be_status = "deficit_even_full"
            be_deficit = margin_gap_cents - net_policy_rebate
        # 第 8 步：需要兑现 >= X% 才够本
        else:
            be_pct = int(
                (Decimal(margin_gap_cents) * Decimal(100) / Decimal(net_policy_rebate)).quantize(
                    Decimal("1"), rounding=ROUND_CEILING
                )
            )
            be_status = (
                "rebate_dependent"
                if window_type == "full_month"
                else "rebate_dependent_partial_month_provisional"
            )

    return RebatePoolOutcome(
        rebate_status=rebate_status,
        accrued_cents=eligible_gross if rows else None,
        claimed_cents=claimed_sum,
        confirmed_comp_cents=confirmed_sum if rows else None,
        received_cents=received_sum if rows else None,
        pending_rebate_cents=pending_rebate if rows else None,
        over_received_cents=over_received if rows else None,
        total_advanced_cents=total_adv if rows else None,
        excluded_rows_advanced_cents=excl_adv if rows else None,
        advance_overhang_cents=advance_overhang if rows else None,
        eligible_cost_offset_disclosed_cents=elig_offset_disc if rows else None,
        excluded_book_cost_subsidy_cents=excl_book_sub_disc if rows else None,
        net_policy_rebate_cents=net_policy_rebate if rows else None,
        break_even_status=be_status,
        break_even_fulfillment_pct=be_pct,
        break_even_deficit_cents=be_deficit,
    )
