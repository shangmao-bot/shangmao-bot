"""目标与毛利协同模块（target-profit）纯领域模型与四级隔离响应契约（TP-WO-02）。

严格禁止反向依赖 `shangmao.api.*`，所有响应模型开启 `ConfigDict(extra="forbid")`，
按角色物理隔离字段，杜绝 ops/scm/sales 侧信道泄密。
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
_MAX_MONEY_CENTS = 10**14
_MAX_COUNT = 10**7

WindowMode = Literal["mtd", "7d", "3d", "1d"]
PaceHint = Literal["normal", "need_speedup", "missed", "unavailable"]
RebateStatus = Literal[
    "ready", "none", "offset_target_unverified", "unallocated_counterparty", "cross_month"
]
WindowType = Literal["short_window", "cross_month", "full_month", "partial_month"]
TargetBasis = Literal["net_sales", "confirmed_purchase"]
StdSource = Literal["boss_confirmed", "written_contract"]
DecisionKind = Literal["push", "hold", "drop"]
BrandSource = Literal["ontology", "product_tag", "category_fallback"]

BreakEvenStatus = Literal[
    "cross_month_unsupported",
    "margin_unavailable",
    "offset_target_unverified",
    "unallocated_counterparty",
    "advance_exceeds_receivable",
    "front_sufficient",
    "no_rebate",
    "deficit_even_full",
    "rebate_dependent",
    "rebate_dependent_partial_month_provisional",
]


@dataclass(frozen=True)
class TargetPeriodSpec:
    """路由层解析后的纯期间值对象（targets 子包不依赖 api 层 resolve_filters）。"""

    period_start: str  # YYYY-MM-DD (inclusive)
    period_end: str  # YYYY-MM-DD (exclusive)
    as_of_date: str  # YYYY-MM-DD (inclusive)
    anchor_period: str  # YYYY-MM
    window_type: WindowType
    is_current_shanghai_month: bool
    remaining_days: int
    today_shanghai: str  # YYYY-MM-DD
    window_mode: WindowMode | None = None

    @property
    def target_start(self) -> str:
        # 近七天用于速度，月任务、成本和厂投仍按同月累计。
        return self.anchor_period + "-01" if self.window_mode == "7d" else self.period_start

    @property
    def effective_fact_end(self) -> str:
        """事实查询右开上界：收敛至 min(period_end, as_of_date + 1 day)。"""
        as_of_next = (date.fromisoformat(self.as_of_date) + timedelta(days=1)).isoformat()
        return min(self.period_end, as_of_next)


def shanghai_today(now_dt: datetime | None = None) -> date:
    """返回上海业务日当前日期。"""
    if now_dt is None:
        return datetime.now(SHANGHAI_TZ).date()
    return now_dt.astimezone(SHANGHAI_TZ).date()


def month_bounds_for_date(d: date) -> tuple[date, date]:
    """返回 d 所在自然月的右开区间 [月初, 下月1日)。"""
    first = date(d.year, d.month, 1)
    nxt = date(d.year + 1, 1, 1) if d.month == 12 else date(d.year, d.month + 1, 1)
    return first, nxt


def classify_target_period(
    *,
    period_start: str,
    period_end: str,
    as_of_date: str,
    window_mode: WindowMode | None = None,
    today_sh: date | None = None,
) -> TargetPeriodSpec:
    """完全确定性、互斥、无盲区的四类窗口判定（含未结束当月守卫与 min(as_of, today) 基准）。"""
    today = today_sh or shanghai_today()
    ps = date.fromisoformat(period_start)
    pe = date.fromisoformat(period_end)
    as_of = date.fromisoformat(as_of_date)

    # 若显式传 window_mode，以 min(as_of_date, today_shanghai) 为基准推算起止日期（R5 P2-1）
    if window_mode is not None:
        base_d = min(as_of, today)
        if window_mode == "1d":
            ps = base_d
            pe = base_d + timedelta(days=1)
            as_of = base_d
        elif window_mode == "3d":
            ps = base_d - timedelta(days=2)
            pe = base_d + timedelta(days=1)
            as_of = base_d
        elif window_mode == "7d":
            ps = max(date(base_d.year, base_d.month, 1), base_d - timedelta(days=6))
            pe = base_d + timedelta(days=1)
            as_of = base_d
        elif window_mode == "mtd":
            ps = date(base_d.year, base_d.month, 1)
            pe = base_d + timedelta(days=1)
            as_of = base_d

    if pe <= ps:
        pe = ps + timedelta(days=1)

    last_inclusive = pe - timedelta(days=1)
    span_days = (pe - ps).days
    anchor_period = f"{ps.year:04d}-{ps.month:02d}"
    today_ym = f"{today.year:04d}-{today.month:02d}"
    is_cur_month = anchor_period == today_ym

    # 严格按序判定四类窗口：
    # 1. short_window（显式 7d 在月初 1~3 日仍按 partial_month 保留月度目标与毛利判断）
    if window_mode in ("3d", "1d") or (window_mode is None and span_days <= 3):
        return TargetPeriodSpec(
            period_start=ps.isoformat(),
            period_end=pe.isoformat(),
            as_of_date=as_of.isoformat(),
            anchor_period=anchor_period,
            window_type="short_window",
            is_current_shanghai_month=is_cur_month,
            remaining_days=0,
            today_shanghai=today.isoformat(),
            window_mode=window_mode,
        )

    # 2. cross_month
    if (ps.year, ps.month) != (last_inclusive.year, last_inclusive.month):
        return TargetPeriodSpec(
            period_start=ps.isoformat(),
            period_end=pe.isoformat(),
            as_of_date=as_of.isoformat(),
            anchor_period=anchor_period,
            window_type="cross_month",
            is_current_shanghai_month=False,
            remaining_days=0,
            today_shanghai=today.isoformat(),
            window_mode=window_mode,
        )

    # 3. full_month（必须恰好单完整自然月 且 pe <= today_shanghai 该月已结束！）
    m_start, m_end = month_bounds_for_date(ps)
    if ps == m_start and pe == m_end and pe <= today:
        return TargetPeriodSpec(
            period_start=ps.isoformat(),
            period_end=pe.isoformat(),
            as_of_date=last_inclusive.isoformat(),
            anchor_period=anchor_period,
            window_type="full_month",
            is_current_shanghai_month=False,
            remaining_days=0,
            today_shanghai=today.isoformat(),
            window_mode=window_mode,
        )

    # 4. partial_month（含未结束上海当月默认区间、当月 MTD、及非当月历史/未来片段）
    rem_days = 0
    if is_cur_month:
        days_in_m = calendar.monthrange(today.year, today.month)[1]
        rem_days = max(0, days_in_m - today.day)
        # 若为未结束当月且原截数落在未来月末，展示截数收敛至 today
        eff_as_of = min(as_of, today)
    else:
        eff_as_of = min(as_of, last_inclusive)

    return TargetPeriodSpec(
        period_start=ps.isoformat(),
        period_end=pe.isoformat(),
        as_of_date=eff_as_of.isoformat(),
        anchor_period=anchor_period,
        window_type="partial_month",
        is_current_shanghai_month=is_cur_month,
        remaining_days=rem_days,
        today_shanghai=today.isoformat(),
        window_mode=window_mode,
    )


# ─────────────────────────────────────────────────────────────────────────────
# 写请求 Schema（全部 extra="forbid"）
# ─────────────────────────────────────────────────────────────────────────────


class BrandPlanUpsertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    period: str = Field(pattern=r"^(20\d{2})-(0[1-9]|1[0-2])$")
    brand_key: str = Field(max_length=120, pattern=r"^(ont|tag|cat):[^\s](?:.*[^\s])?$")
    brand_display: str = Field(min_length=1, max_length=120)
    expected_version_no: int = Field(default=0, ge=0, le=_MAX_COUNT)
    target_basis: TargetBasis | None = None
    target_amount_cents: int | None = Field(default=None, gt=0, le=_MAX_MONEY_CENTS)
    std_front_gm_bps: int | None = Field(default=None, ge=-5000, le=9500)
    std_source: StdSource = "boss_confirmed"
    owner_name: str = Field(default="", max_length=80)
    fee_counterparty: str | None = Field(default=None, max_length=120)
    note: str = Field(default="", max_length=500)

    @field_validator("brand_display")
    @classmethod
    def _validate_brand_display_nonempty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("品牌显示名称不能为空或纯空格")
        return v

    @model_validator(mode="after")
    def _validate_pair(self) -> BrandPlanUpsertRequest:
        if self.target_amount_cents is None and self.std_front_gm_bps is None:
            raise ValueError("目标金额与毛利标准下限至少填写一项")
        if (self.target_amount_cents is None) != (self.target_basis is None):
            raise ValueError("填写目标金额时必须同时指定考核口径 target_basis")
        return self


class FeeClaimUpsertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    period: str = Field(pattern=r"^(20\d{2})-(0[1-9]|1[0-2])$")
    counterparty: str = Field(min_length=1, max_length=120)
    item_name: str = Field(min_length=1, max_length=160)
    campaign_id: str | None = Field(default=None, min_length=1, max_length=120)
    create_only: bool = False
    brand_key: str | None = Field(
        default=None, max_length=120, pattern=r"^(ont|tag|cat):[^\s](?:.*[^\s])?$"
    )
    receivable_cents: int = Field(default=0, ge=0, le=_MAX_MONEY_CENTS)
    claimed_cents: int | None = Field(default=None, ge=0, le=_MAX_MONEY_CENTS)
    claim_submitted_at: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    received_cents: int = Field(default=0, ge=0, le=_MAX_MONEY_CENTS)
    confirmed_comp_cents: int = Field(default=0, ge=0, le=_MAX_MONEY_CENTS)
    advanced_cents: int = Field(default=0, ge=0, le=_MAX_MONEY_CENTS)
    cost_offset_cents: int = Field(default=0, ge=0, le=_MAX_MONEY_CENTS)
    due_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    owner_dept: str | None = Field(default=None, max_length=80)
    evidence_status: Literal["pending", "complete", "expired"] = "pending"
    voucher_no: str | None = Field(default=None, max_length=120)
    voucher_amount_cents: int | None = Field(default=None, gt=0, le=_MAX_MONEY_CENTS)
    unique_offset_target: Literal[
        "purchase_cost",
        "platform_or_promo_expense",
        "split_by_voucher_evidence",
        "mixed_by_policy",
    ] | None = None
    subsidy_already_in_book_cost: bool = False

    @field_validator("counterparty", "item_name")
    @classmethod
    def _validate_nonempty_text(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("往来方与费用项目名称不能为空或纯空格")
        return v

    @field_validator("claim_submitted_at", "due_date")
    @classmethod
    def _validate_calendar_date(cls, v: str | None) -> str | None:
        if v is not None:
            date.fromisoformat(v)
        return v


class BrandDecisionCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    period: str = Field(pattern=r"^(20\d{2})-(0[1-9]|1[0-2])$")
    brand_key: str = Field(max_length=120, pattern=r"^(ont|tag|cat):[^\s](?:.*[^\s])?$")
    decision: DecisionKind
    reason: str = Field(default="", max_length=500)


class RepGoalUpsertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    period: str = Field(pattern=r"^(20\d{2})-(0[1-9]|1[0-2])$")
    rep_user_id: str = Field(min_length=1, max_length=120)
    brand_key: str = Field(
        default="__ALL__",
        max_length=120,
        pattern=r"^(__ALL__|(ont|tag|cat):[^\s](?:.*[^\s])?)$",
    )
    expected_version_no: int = Field(default=0, ge=0, le=_MAX_COUNT)
    net_sales_target_cents: int | None = Field(default=None, gt=0, le=_MAX_MONEY_CENTS)
    target_dist_stores: int | None = Field(default=None, gt=0, le=_MAX_COUNT)

    @field_validator("rep_user_id")
    @classmethod
    def _validate_rep_nonempty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("业务员标识不能为空或纯空格")
        return v

    @model_validator(mode="after")
    def _validate_at_least_one(self) -> RepGoalUpsertRequest:
        if self.net_sales_target_cents is None and self.target_dist_stores is None:
            raise ValueError("个人净销目标与铺货家数目标至少填写一项")
        return self


# ─────────────────────────────────────────────────────────────────────────────
# 四级隔离响应 Schema（全部 extra="forbid"，严防字段漂移与侧信道泄密）
# ─────────────────────────────────────────────────────────────────────────────


class OrphanBrandKeyOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_table: Literal["tgt_brand_plans", "fin_fee_ledger", "tgt_rep_goals"]
    brand_key: str
    label: str


class ShortWindowBehaviorOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ordered_store_count: int
    confirmed_return_count: int
    confirmed_return_cents: int
    new_dist_store_count: int
    negative_margin_line_count: int | None = None  # 仅 FINANCE_ROLES 赋值


class NonFinanceShortWindowBehaviorOut(BaseModel):
    """非财务岗（ops / scm）短窗口行为模型：物理剔除负毛利计数敏感键。"""

    model_config = ConfigDict(extra="forbid")

    ordered_store_count: int
    confirmed_return_count: int
    confirmed_return_cents: int
    new_dist_store_count: int


class DecisionSummaryOut(BaseModel):
    """非财务岗及列表通用的脱敏拍板摘要（绝不含 snapshot_json 与自由文本 reason）。"""

    model_config = ConfigDict(extra="forbid")

    decision: DecisionKind
    decided_by: str
    decided_at: str


class DecisionFullOut(BaseModel):
    """仅限 FINANCE_ROLES 的完整拍板记录。"""

    model_config = ConfigDict(extra="forbid")

    decision_id: int
    decision: DecisionKind
    reason: str
    decided_by: str
    decided_at: str
    snapshot_json: dict[str, object]


class TeamRepProgressOut(BaseModel):
    """团队拆解行（仅净销与铺货，不含毛利/厂投/采购额）。"""

    model_config = ConfigDict(extra="forbid")

    rep_user_id: str
    brand_key: str
    version_no: int
    net_sales_target_cents: int | None
    actual_net_sales_cents: int | None
    completion_pct: int | None
    remaining_cents: int | None
    required_daily_cents: int | None
    pace_hint: PaceHint
    achieved: bool = False
    target_dist_stores: int | None
    actual_dist_stores: int


class UnallocatedBrandGapOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    brand_key: str
    brand_display: str
    brand_target_cents: int
    allocated_sum_cents: int
    unallocated_cents: int


class FinanceBrandRowOut(BaseModel):
    """仅限 boss/finance/admin 的品牌完整目标、毛利与厂投行。"""

    model_config = ConfigDict(extra="forbid")

    brand_key: str
    brand_display: str
    brand_source: BrandSource
    category_label: str
    owner_name: str
    plan_version_no: int | None
    std_source: StdSource | None
    target_basis: TargetBasis | None
    target_amount_cents: int | None
    actual_basis_cents: int | None
    completion_pct: int | None
    remaining_cents: int | None
    required_daily_cents: int | None
    pace_hint: PaceHint
    achieved: bool = False
    net_sales_cents: int | None
    covered_net_sales_cents: int | None
    missing_cost_sales_cents: int
    cost_coverage_status: Literal["full", "partial", "missing", "locked"]
    margin_lock_reason: str | None
    gift_cost_cents: int
    front_gp1_cents: int | None
    front_gm_bps: int | None
    std_front_gm_bps: int | None
    ref_90d_gm_bps: int | None
    margin_gap_cents: int | None
    front_surplus_cents: int | None
    rebate_status: Literal[
        "ready", "none", "offset_target_unverified", "unallocated_counterparty", "cross_month"
    ]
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
    inventory_days: int | None
    risk_code: str
    risk_label: str
    latest_decision: DecisionSummaryOut | None
    fee_counterparty: str | None = None
    note: str = ""


class FinanceTargetProfitData(BaseModel):
    model_config = ConfigDict(extra="forbid")

    view_mode: Literal["finance"] = "finance"
    anchor_period: str
    window_type: WindowType
    remaining_days: int
    short_window_behavior_only: bool
    short_window_behavior: ShortWindowBehaviorOut | None
    target_period_status: Literal["ready", "partial", "cross_month_unsupported"]
    rebate_period_status: Literal[
        "full_month", "partial_month_provisional", "cross_month_unsupported"
    ]
    unattributed_header_only_cents: int
    unattributed_return_cents: int | None
    unattributed_return_count: int
    kpi: dict[str, int | float | str | bool | None]
    category_cards: list[dict[str, int | str | None]]
    brands: list[FinanceBrandRowOut]
    team_goals: list[TeamRepProgressOut]
    unallocated_by_brand: list[UnallocatedBrandGapOut]
    orphaned_brand_keys: list[OrphanBrandKeyOut]
    preview_rep_options: list[str]
    bestseller_risks: list[str] = Field(default_factory=list)
    caliber_notes: dict[str, str]


class ScmBrandRowOut(BaseModel):
    """scm 角色独立白名单行：含采购进货额与净销、库存可销天数；零毛利/厂投/成本。"""

    model_config = ConfigDict(extra="forbid")

    brand_key: str
    brand_display: str
    brand_source: BrandSource
    category_label: str
    owner_name: str
    target_basis: TargetBasis | None
    target_amount_cents: int | None
    actual_basis_cents: int | None
    completion_pct: int | None
    remaining_cents: int | None
    required_daily_cents: int | None
    pace_hint: PaceHint
    achieved: bool = False
    net_sales_cents: int | None
    inventory_days: int | None
    non_finance_risk_code: str
    non_finance_risk_label: str
    latest_decision: DecisionSummaryOut | None


class ScmTargetProfitData(BaseModel):
    model_config = ConfigDict(extra="forbid")

    view_mode: Literal["scm"] = "scm"
    anchor_period: str
    window_type: WindowType
    remaining_days: int
    short_window_behavior_only: bool
    short_window_behavior: NonFinanceShortWindowBehaviorOut | None
    target_period_status: Literal["ready", "partial", "cross_month_unsupported"]
    unattributed_header_only_cents: int
    unattributed_return_cents: int | None
    unattributed_return_count: int
    brands: list[ScmBrandRowOut]
    team_goals: list[TeamRepProgressOut]
    unallocated_by_brand: list[UnallocatedBrandGapOut]
    orphaned_brand_keys: list[OrphanBrandKeyOut]


class OpsBrandRowOut(BaseModel):
    """ops 角色独立白名单行：confirmed_purchase 品牌零进货金额，仅整数完成率与 pace_hint。"""

    model_config = ConfigDict(extra="forbid")

    brand_key: str
    brand_display: str
    brand_source: BrandSource
    category_label: str
    owner_name: str
    target_basis: TargetBasis | None
    # 仅在 target_basis == "net_sales" 时赋值；confirmed_purchase 恒为 None
    net_sales_target_amount_cents: int | None
    net_sales_actual_cents: int | None
    net_sales_remaining_cents: int | None
    net_sales_required_daily_cents: int | None
    completion_pct: int | None
    pace_hint: PaceHint
    achieved: bool = False
    inventory_days: int | None
    non_finance_risk_code: str
    non_finance_risk_label: str
    latest_decision: DecisionSummaryOut | None


class OpsTargetProfitData(BaseModel):
    model_config = ConfigDict(extra="forbid")

    view_mode: Literal["ops"] = "ops"
    anchor_period: str
    window_type: WindowType
    remaining_days: int
    short_window_behavior_only: bool
    short_window_behavior: NonFinanceShortWindowBehaviorOut | None
    target_period_status: Literal["ready", "partial", "cross_month_unsupported"]
    unattributed_header_only_cents: int
    unattributed_return_cents: int | None
    unattributed_return_count: int
    brands: list[OpsBrandRowOut]
    team_goals: list[TeamRepProgressOut]
    unallocated_by_brand: list[UnallocatedBrandGapOut]
    orphaned_brand_keys: list[OrphanBrandKeyOut]


class SalesGapStoreOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    canonical_key: str
    customer_name: str
    dim_node_name: str
    period_sales_cents: int
    missing_a_count: int
    missing_a_names: list[str]


class SalesMyGoalRowOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    brand_key: str
    brand_display: str
    net_sales_target_cents: int | None
    actual_net_sales_cents: int | None
    completion_pct: int | None
    remaining_cents: int | None
    required_daily_cents: int | None
    pace_hint: PaceHint
    achieved: bool = False
    target_dist_stores: int | None
    actual_dist_stores: int


class SalesMyTargetsData(BaseModel):
    """业务员本人及财务岗只读预览共用严格白名单（零成本、零毛利、零厂投、零采购、零同事）。"""

    model_config = ConfigDict(extra="forbid")

    view_mode: Literal["sales_self", "sales_preview"] = "sales_self"
    rep_user_id: str
    anchor_period: str
    window_type: WindowType
    remaining_days: int
    goals: list[SalesMyGoalRowOut]
    gap_stores: list[SalesGapStoreOut]


class FinanceBrandDetailData(BaseModel):
    model_config = ConfigDict(extra="forbid")

    view_mode: Literal["finance"] = "finance"
    anchor_period: str
    brand: FinanceBrandRowOut
    fee_entries: list[dict[str, int | str | bool | None]]
    decisions: list[DecisionFullOut]
    team_breakdown: list[TeamRepProgressOut]
    waterfall_caliber_note: str


class NonFinanceBrandDetailData(BaseModel):
    model_config = ConfigDict(extra="forbid")

    view_mode: Literal["ops", "scm"]
    anchor_period: str
    brand: OpsBrandRowOut | ScmBrandRowOut
    decisions: list[DecisionSummaryOut]
    team_breakdown: list[TeamRepProgressOut]
