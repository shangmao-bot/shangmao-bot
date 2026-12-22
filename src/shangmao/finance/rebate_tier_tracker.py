"""V2-WO-05 Wave 2 品牌返利「坎级凑单三本账」引擎。

对接 param_registry_v2 `finance.rebate_tier_alert_gap_ratio`，严格遵守 V2.0 规划 §3.3.2：
1. 缺书面阶梯返利协议或协议已过期 -> 自动停用（绝不猜测坎级和返点）；
2. 考核口径以书面协议为准：按厂家系统考核（vendor_system_reference）时显式标记
   `reference_only=True` 仅作参考；
3. 强制并列三本账，绝不做一键下单：
   - ① 返利增量账：严格区分「全额跳档 cliff_all_units」与「超额阶梯 marginal_excess」，
     且 `accrued_only=True`（到账前只记应计，严禁提前计入毛利二）；
   - ② 周转与临期风险账：候选 SKU 只从近 90 天快周转且无临期库存的品中选取，
     凑单量严格以本区正常可售天数封顶（防窜货/防临期压死）；超上限直接判
     `blocked_anti_stuffing_cap`；
   - ③ 资金占用账与多品牌统筹排序：同月多品牌冲坎时按「每万元占压资金换取返利」
     降序统筹排序，统一呈报老板决策，绝不逐个孤立推送；
4. 角色权限：仅 boss / finance / admin 可运行，严禁对 ops / scm / sales 暴露进价、
   返点与凑单成本。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation, localcontext

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.reconcile.calendar_evidence import calendar_evidence
from shangmao.reconcile.return_headers import unallocated_header_returns
from shangmao.targets.calc import resolve_brand_identity

_FINANCE_ROLES: frozenset[str] = frozenset({"boss", "finance", "admin"})
_VALID_TIER_MODES: tuple[str, ...] = ("cliff_all_units", "marginal_excess")
_VALID_PROTOCOL_BASES: tuple[str, ...] = (
    "erp_net_purchase",
    "erp_net_sales",
    "vendor_system_reference",
)


def _require_text(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} 必须是非空字符串")
    return value.strip()


def _require_money(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} 必须是非负整数分")
    return value


def _require_decimal(value: Decimal | int | str, name: str) -> Decimal:
    if isinstance(value, (bool, float)):
        raise ValueError(f"{name} 禁止 float/bool，请使用 Decimal 或 int")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{name} 不是合法 Decimal: {value!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"{name} 不能为 NaN 或 Inf")
    return dec


def _round_cents(value: Decimal) -> int:
    if not value.is_finite():
        raise ValueError(f"金额 Decimal 非有限值: {value!r}")
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _require_finance_rls(session: Session, tenant_id: str) -> tuple[str, str, str]:
    t_id = _require_text(tenant_id, "tenant_id")
    row = session.execute(
        text(
            "SELECT current_setting('app.tenant_id', true),"
            "       current_setting('app.role', true),"
            "       current_setting('app.user_id', true)"
        )
    ).one()
    s_tenant = str(row[0] or "").strip()
    s_role = str(row[1] or "").strip()
    s_user = str(row[2] or "").strip()
    if not s_tenant or not s_role or not s_user:
        raise PermissionError(
            "RLS 会话上下文缺失（app.tenant_id / app.role / app.user_id 均须非空）"
        )
    if s_tenant != t_id:
        raise PermissionError(f"租户上下文不匹配：会话 {s_tenant!r} != 入参 {t_id!r}")
    if s_role not in _FINANCE_ROLES:
        raise PermissionError(f"仅老板/财务/管理员可查看品牌返利坎级测算，拒绝角色 {s_role!r}")
    return s_tenant, s_role, s_user


@dataclass(frozen=True)
class RebateTierStep:
    """单个阶梯返利档位（门槛整数分 + 返利比例）。"""

    threshold_cents: int
    rate: Decimal

    def __post_init__(self) -> None:
        _require_money(self.threshold_cents, "threshold_cents")
        if self.threshold_cents <= 0:
            raise ValueError("threshold_cents 必须 > 0")
        r = _require_decimal(self.rate, "rate")
        if r <= Decimal("0") or r >= Decimal("1"):
            raise ValueError(f"返利率 rate 必须位于 (0, 1) 之间，收到 {r}")


@dataclass(frozen=True)
class BrandRebateProtocol:
    """品牌书面阶梯返利协议定义（无书面凭据自动停用）。"""

    brand: str
    period: str
    written_protocol_ref: str | None
    valid_from: date | None
    valid_to: date | None
    tier_mode: str = "cliff_all_units"  # "cliff_all_units" | "marginal_excess"
    protocol_basis: str = "erp_net_purchase"
    tiers: tuple[RebateTierStep, ...] = ()
    max_local_sell_through_days: int = 30
    alert_gap_ratio: Decimal | None = None

    def __post_init__(self) -> None:
        _require_text(self.brand, "brand")
        _require_text(self.period, "period")
        if self.tier_mode not in _VALID_TIER_MODES:
            raise ValueError(f"tier_mode 必须是 {_VALID_TIER_MODES} 之一，收到 {self.tier_mode!r}")
        if self.protocol_basis not in _VALID_PROTOCOL_BASES:
            raise ValueError(
                f"protocol_basis 必须是 {_VALID_PROTOCOL_BASES} 之一，收到 {self.protocol_basis!r}"
            )
        if (
            isinstance(self.max_local_sell_through_days, bool)
            or not isinstance(self.max_local_sell_through_days, int)
            or self.max_local_sell_through_days <= 0
            or self.max_local_sell_through_days > 180
        ):
            raise ValueError("max_local_sell_through_days 必须是 1..180 的正整数")
        if self.alert_gap_ratio is not None:
            agr = _require_decimal(self.alert_gap_ratio, "alert_gap_ratio")
            if agr <= Decimal("0") or agr > Decimal("0.50"):
                raise ValueError(f"alert_gap_ratio 必须位于 (0, 0.50]，收到 {agr}")


@dataclass(frozen=True)
class CandidateReplenishSKU:
    """参与周转与防窜货上限测算的候选 SKU 事实。"""

    product_id: int
    sku: str
    product_name: str
    unit_cost_cents: int
    avg_daily_qty_90d: Decimal
    current_on_hand: Decimal
    has_near_expiry_stock: bool = False
    min_remaining_days: int | None = None
    inventory_known: bool = True
    expiry_known: bool = True
    has_negative_warehouse: bool = False


@dataclass(frozen=True)
class SkuReplenishPlan:
    """单个合规快周转 SKU 的防窜货封顶凑单测算。"""

    product_id: int
    sku: str
    product_name: str
    avg_daily_qty_90d: Decimal
    current_on_hand: Decimal
    current_dos_days: Decimal
    max_additional_qty: Decimal
    recommended_qty: Decimal
    recommended_amount_cents: int
    projected_dos_days: Decimal


@dataclass(frozen=True)
class RebateTierThreeLedgerResult:
    """品牌返利坎级凑单「三本账」评估结果。"""

    brand: str
    period: str
    enabled: bool
    status: str
    reference_only: bool
    accrued_only: bool
    tier_mode: str
    protocol_basis: str
    written_protocol_ref: str | None
    # 第一本账：返利增量账
    achieved_cents: int | None
    current_tier_rate: Decimal | None
    next_tier_threshold_cents: int | None
    next_tier_rate: Decimal | None
    gap_cents: int | None
    gap_ratio: Decimal | None
    current_accrued_rebate_cents: int | None
    target_accrued_rebate_cents: int | None
    rebate_delta_cents: int | None
    # 第二本账：周转与临期风险账
    max_local_sell_through_days: int
    eligible_candidates: tuple[SkuReplenishPlan, ...]
    excluded_skus: tuple[dict[str, str], ...]
    local_absorbable_cents: int
    anti_stuffing_cap_breached: bool
    projected_max_dos_days: Decimal | None
    # 第三本账：资金占用账
    working_capital_tied_cents: int
    rebate_per_10k_capital: Decimal | None
    capital_efficiency_rank: int | None
    recommendation: str
    disclosures: tuple[str, ...]
    known_sales_cents: int | None = None
    sales_range_cents: tuple[int | None, int] | None = None
    rebate_range_cents: tuple[int, int] | None = None
    unallocated_return_docs: tuple[str, ...] = ()


def _compute_rebate_for_volume(
    volume_cents: int, sorted_tiers: Sequence[RebateTierStep], tier_mode: str
) -> tuple[int, Decimal]:
    """按全额跳档或超额阶梯精确计算某成交量对应的应计返利（整数分）。"""
    if volume_cents <= 0 or not sorted_tiers:
        return 0, Decimal("0")
    if tier_mode == "cliff_all_units":
        active_rate = Decimal("0")
        for step in sorted_tiers:
            if volume_cents >= step.threshold_cents:
                active_rate = step.rate
            else:
                break
        return _round_cents(Decimal(volume_cents) * active_rate), active_rate

    # marginal_excess（超额阶梯）：每档仅对超过该门槛的部分适用对应档位返率
    # 第 1 档 threshold_1 以上至 threshold_2 适用 rate_1，以此类推
    total_rebate = Decimal("0")
    highest_rate = Decimal("0")
    for i, step in enumerate(sorted_tiers):
        if volume_cents <= step.threshold_cents:
            break
        upper = (
            min(volume_cents, sorted_tiers[i + 1].threshold_cents)
            if i + 1 < len(sorted_tiers)
            else volume_cents
        )
        slice_amt = upper - step.threshold_cents
        if slice_amt > 0:
            total_rebate += Decimal(slice_amt) * step.rate
            highest_rate = step.rate
    return _round_cents(total_rebate), highest_rate


def evaluate_brand_rebate_tier(
    protocol: BrandRebateProtocol,
    *,
    achieved_cents: int,
    as_of_date: date,
    candidates: Sequence[CandidateReplenishSKU] = (),
) -> RebateTierThreeLedgerResult:
    """确定性计算单个品牌的返利坎级凑单三本账（纯函数，可直接用于单测与 DB 引擎）。"""
    if isinstance(achieved_cents, bool) or not isinstance(achieved_cents, int):
        raise ValueError(f"achieved_cents 必须是整数分，收到 {achieved_cents!r}")
    achieved = achieved_cents
    disclosures: list[str] = [
        "返利到账前仅记应计（accrued_only=True），严禁提前计入已实现毛利二；本工具只呈报三本账，严禁一键下单"
    ]
    if achieved < 0:
        disclosures.append(
            f"本期净达成为负（{achieved} 分，退货/红冲大于正向单据），缺口已按真实负基准累计计算"
        )
    ref_only = protocol.protocol_basis in ("vendor_system_reference", "erp_net_sales")
    if protocol.protocol_basis == "vendor_system_reference":
        disclosures.append(
            "书面协议按厂家系统口径考核（vendor_system_reference）：本测算仅作参考，最终达标以厂家对账单为准"
        )

    def _disabled(status: str, reason: str) -> RebateTierThreeLedgerResult:
        return RebateTierThreeLedgerResult(
            brand=protocol.brand,
            period=protocol.period,
            enabled=False,
            status=status,
            reference_only=ref_only,
            accrued_only=True,
            tier_mode=protocol.tier_mode,
            protocol_basis=protocol.protocol_basis,
            written_protocol_ref=protocol.written_protocol_ref,
            achieved_cents=achieved,
            current_tier_rate=Decimal("0"),
            next_tier_threshold_cents=None,
            next_tier_rate=None,
            gap_cents=0,
            gap_ratio=None,
            current_accrued_rebate_cents=0,
            target_accrued_rebate_cents=None,
            rebate_delta_cents=None,
            max_local_sell_through_days=protocol.max_local_sell_through_days,
            eligible_candidates=(),
            excluded_skus=(),
            local_absorbable_cents=0,
            anti_stuffing_cap_breached=False,
            projected_max_dos_days=None,
            working_capital_tied_cents=0,
            rebate_per_10k_capital=None,
            capital_efficiency_rank=None,
            recommendation=reason,
            disclosures=(*disclosures, reason),
        )

    # 门禁 1：缺书面协议或有效日期或无阶梯档位 -> 自动停用
    if (
        not isinstance(protocol.written_protocol_ref, str)
        or not protocol.written_protocol_ref.strip()
        or not protocol.tiers
    ):
        return _disabled(
            "disabled_no_written_protocol",
            "缺少书面阶梯返利协议凭据或阶梯条款，坎级凑单提醒已停用（绝不猜测坎级与返点）",
        )
    if protocol.valid_from is None or protocol.valid_to is None:
        return _disabled(
            "disabled_no_written_protocol",
            "书面阶梯返利协议缺少有效起止日期，拒绝自动生效",
        )
    if as_of_date < protocol.valid_from or as_of_date > protocol.valid_to:
        return _disabled(
            "disabled_protocol_expired",
            f"书面协议 {protocol.written_protocol_ref} 不在有效期"
            f"（{protocol.valid_from}~{protocol.valid_to}，当前 {as_of_date}），已停用",
        )

    if protocol.tier_mode not in ("cliff_all_units", "marginal_excess"):
        return _disabled(
            "disabled_invalid_protocol",
            f"品牌 {protocol.brand} 存在未识别 tier_mode={protocol.tier_mode!r}，协议停用",
        )
    if protocol.protocol_basis not in (
        "erp_net_purchase",
        "erp_net_sales",
        "vendor_system_reference",
    ):
        return _disabled(
            "disabled_invalid_protocol",
            f"品牌 {protocol.brand} 存在未识别 protocol_basis="
            f"{protocol.protocol_basis!r}，协议停用",
        )
    if (
        isinstance(protocol.max_local_sell_through_days, bool)
        or not isinstance(protocol.max_local_sell_through_days, int)
        or protocol.max_local_sell_through_days <= 0
    ):
        return _disabled(
            "disabled_invalid_protocol",
            f"品牌 {protocol.brand} max_local_sell_through_days 必须为正整数，协议停用",
        )

    sorted_tiers = tuple(sorted(protocol.tiers, key=lambda s: s.threshold_cents))
    for st in sorted_tiers:
        if (
            st.threshold_cents <= 0
            or not st.rate.is_finite()
            or st.rate <= Decimal("0")
            or st.rate > Decimal("1")
        ):
            return _disabled(
                "disabled_invalid_protocol",
                f"品牌 {protocol.brand} 阶梯门槛/返率非法"
                f"（{st.threshold_cents}, {st.rate}），协议停用",
            )
    for i in range(1, len(sorted_tiers)):
        if sorted_tiers[i].threshold_cents == sorted_tiers[i - 1].threshold_cents:
            return _disabled(
                "disabled_invalid_protocol",
                f"品牌 {protocol.brand} 存在重复阶梯门槛 "
                f"{sorted_tiers[i].threshold_cents}，协议停用",
            )
        if sorted_tiers[i].rate <= sorted_tiers[i - 1].rate:
            return _disabled(
                "disabled_invalid_protocol",
                f"品牌 {protocol.brand} 阶梯返率非严格递增"
                f"（{sorted_tiers[i - 1].rate} -> {sorted_tiers[i].rate}），协议停用防误导凑单",
            )

    curr_rebate, curr_rate = _compute_rebate_for_volume(achieved, sorted_tiers, protocol.tier_mode)
    next_step = next((s for s in sorted_tiers if achieved < s.threshold_cents), None)
    sales_msg = (
        "本协议按净销售额（erp_net_sales）测算，仅供参考。进货不增加销售额，"
        "须结合下游终端动销评估，禁止以补货凑单冲坎"
    )
    if next_step is None:
        sales_basis = protocol.protocol_basis == "erp_net_sales"
        msg = (
            f"净销参考值达到最高档门槛，实际以对账为准。{sales_msg}"
            if sales_basis else "已达到书面协议最高返利档位，无需额外凑单"
        )
        return RebateTierThreeLedgerResult(
            brand=protocol.brand,
            period=protocol.period,
            enabled=True,
            status="reference_only_sales_basis" if sales_basis else "achieved_top_tier",
            reference_only=ref_only,
            accrued_only=True,
            tier_mode=protocol.tier_mode,
            protocol_basis=protocol.protocol_basis,
            written_protocol_ref=protocol.written_protocol_ref,
            achieved_cents=achieved,
            current_tier_rate=curr_rate,
            next_tier_threshold_cents=None,
            next_tier_rate=None,
            gap_cents=0,
            gap_ratio=Decimal("0"),
            current_accrued_rebate_cents=curr_rebate,
            target_accrued_rebate_cents=curr_rebate,
            rebate_delta_cents=0,
            max_local_sell_through_days=protocol.max_local_sell_through_days,
            eligible_candidates=(),
            excluded_skus=(),
            local_absorbable_cents=0,
            anti_stuffing_cap_breached=False,
            projected_max_dos_days=None,
            working_capital_tied_cents=0,
            rebate_per_10k_capital=None,
            capital_efficiency_rank=None,
            recommendation=msg,
            disclosures=(*disclosures, msg),
        )

    gap_cents = next_step.threshold_cents - achieved
    with localcontext() as ctx:
        ctx.prec = 28
        gap_ratio = (Decimal(gap_cents) / Decimal(next_step.threshold_cents)).quantize(
            Decimal("0.0001"), rounding=ROUND_HALF_UP
        )

    target_rebate, _ = _compute_rebate_for_volume(
        next_step.threshold_cents, sorted_tiers, protocol.tier_mode
    )
    rebate_delta = target_rebate - curr_rebate
    if protocol.tier_mode == "marginal_excess":
        disclosures.append(
            "协议为超额阶梯（marginal_excess）：仅超过各坎级的增量部分适用对应档返率，"
            "本次补足至下一坎级无全额追溯跳档红利，切勿按全额跳档误判凑单收益"
        )

    # 销售口径协议：单纯向厂方补货压库不产生销售额，绝不把采购额误计作达成增量！
    if protocol.protocol_basis == "erp_net_sales":
        disclosures.append(sales_msg)
        return RebateTierThreeLedgerResult(
            brand=protocol.brand,
            period=protocol.period,
            enabled=True,
            status="reference_only_sales_basis",
            reference_only=True,
            accrued_only=True,
            tier_mode=protocol.tier_mode,
            protocol_basis=protocol.protocol_basis,
            written_protocol_ref=protocol.written_protocol_ref,
            achieved_cents=achieved,
            current_tier_rate=curr_rate,
            next_tier_threshold_cents=next_step.threshold_cents,
            next_tier_rate=next_step.rate,
            gap_cents=gap_cents,
            gap_ratio=gap_ratio,
            current_accrued_rebate_cents=curr_rebate,
            target_accrued_rebate_cents=target_rebate,
            rebate_delta_cents=rebate_delta,
            max_local_sell_through_days=protocol.max_local_sell_through_days,
            eligible_candidates=(),
            excluded_skus=(),
            local_absorbable_cents=0,
            anti_stuffing_cap_breached=False,
            projected_max_dos_days=None,
            working_capital_tied_cents=0,
            rebate_per_10k_capital=None,
            capital_efficiency_rank=None,
            recommendation=sales_msg,
            disclosures=tuple(disclosures),
        )

    # 第二本账：周转与临期风险账（只选有库存/效期凭据、各仓均非负库存、无临期的近 90 天快周转 SKU）
    excluded: list[dict[str, str]] = []
    eligible_meta: list[tuple[CandidateReplenishSKU, Decimal, Decimal]] = []
    seen_pids: set[int] = set()
    for c in candidates:
        if c.product_id in seen_pids:
            continue
        seen_pids.add(c.product_id)
        if not c.inventory_known:
            excluded.append({"sku": c.sku, "reason": "缺少最新可售库存快照，无法核验消化上限"})
            continue
        if c.current_on_hand < 0 or c.has_negative_warehouse:
            excluded.append(
                {"sku": c.sku, "reason": "存在仓库负库存，先盘点核准，禁止列入凑单候选"}
            )
            continue
        if not c.expiry_known:
            excluded.append({"sku": c.sku, "reason": "库存缺效期数据，无法排除临期风险，禁止凑单"})
            continue
        if c.has_near_expiry_stock:
            excluded.append({"sku": c.sku, "reason": "存在临期库存，禁止列入凑单候选"})
            continue
        if c.unit_cost_cents <= 0:
            excluded.append({"sku": c.sku, "reason": "缺有效进价成本，禁止测算凑单金额"})
            continue
        if c.avg_daily_qty_90d <= 0:
            excluded.append({"sku": c.sku, "reason": "近 90 天零动销/无日均销量，禁止列入凑单候选"})
            continue
        curr_dos = (c.current_on_hand / c.avg_daily_qty_90d).quantize(
            Decimal("0.1"), rounding=ROUND_HALF_UP
        )
        cap_qty = Decimal(protocol.max_local_sell_through_days) * c.avg_daily_qty_90d
        # 严格向下截断到 0.001，保证凑单后可售天数绝不因四舍五入越过防窜货上限
        max_add_safe = (cap_qty - c.current_on_hand).quantize(
            Decimal("0.001"), rounding=ROUND_DOWN
        )
        if max_add_safe <= 0:
            excluded.append(
                {
                    "sku": c.sku,
                    "reason": f"当前库存可售 {curr_dos} 天已达本区消化上限 "
                    f"{protocol.max_local_sell_through_days} 天（防窜货/防压库）",
                }
            )
            continue
        eligible_meta.append((c, curr_dos, max_add_safe))

    # 按当前可售天数从低到高优先分配凑单额度（优先补最缺货的快周转品）
    eligible_meta.sort(key=lambda item: (item[1], -item[0].avg_daily_qty_90d, item[0].sku))

    remaining_gap = gap_cents
    plans: list[SkuReplenishPlan] = []
    local_absorbable_cents = 0
    planned_total_cents = 0
    max_projected_dos: Decimal | None = None
    step_unit = Decimal("0.001")
    for c, curr_dos, max_add_safe in eligible_meta:
        max_add_cents = _round_cents(max_add_safe * Decimal(c.unit_cost_cents))
        local_absorbable_cents += max_add_cents
        if remaining_gap > 0 and max_add_cents > 0:
            want_cents = min(remaining_gap, max_add_cents)
            # 向上取最小 0.001 步长但不越过 max_add_safe，保证金额与数量严格一致且不超上限
            rec_qty = (Decimal(want_cents) / Decimal(c.unit_cost_cents)).quantize(
                step_unit, rounding=ROUND_DOWN
            )
            take_cents = _round_cents(rec_qty * Decimal(c.unit_cost_cents))
            if take_cents < want_cents and rec_qty + step_unit <= max_add_safe:
                rec_qty = rec_qty + step_unit
                take_cents = _round_cents(rec_qty * Decimal(c.unit_cost_cents))
            if rec_qty > max_add_safe:
                rec_qty = max_add_safe
                take_cents = _round_cents(rec_qty * Decimal(c.unit_cost_cents))
            remaining_gap = max(0, remaining_gap - take_cents)
        else:
            take_cents = 0
            rec_qty = Decimal("0")
        planned_total_cents += take_cents
        proj_dos = ((c.current_on_hand + rec_qty) / c.avg_daily_qty_90d).quantize(
            Decimal("0.1"), rounding=ROUND_HALF_UP
        )
        if take_cents > 0 and (max_projected_dos is None or proj_dos > max_projected_dos):
            max_projected_dos = proj_dos
        plans.append(
            SkuReplenishPlan(
                product_id=c.product_id,
                sku=c.sku,
                product_name=c.product_name,
                avg_daily_qty_90d=c.avg_daily_qty_90d,
                current_on_hand=c.current_on_hand,
                current_dos_days=curr_dos,
                max_additional_qty=max_add_safe,
                recommended_qty=rec_qty,
                recommended_amount_cents=take_cents,
                projected_dos_days=proj_dos,
            )
        )

    anti_stuffing_breached = local_absorbable_cents < gap_cents or planned_total_cents < gap_cents
    eff_target_vol = achieved + planned_total_cents
    eff_target_rebate, _ = _compute_rebate_for_volume(
        eff_target_vol, sorted_tiers, protocol.tier_mode
    )
    eff_rebate_delta = (
        eff_target_rebate - curr_rebate if not anti_stuffing_breached else rebate_delta
    )
    eff_capital = planned_total_cents if not anti_stuffing_breached else gap_cents
    with localcontext() as ctx:
        ctx.prec = 28
        rebate_per_10k = (
            (Decimal(eff_rebate_delta) / Decimal(eff_capital) * Decimal("10000")).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            if eff_capital > 0
            else None
        )
    rebate_delta = eff_rebate_delta
    target_rebate = eff_target_rebate if not anti_stuffing_breached else target_rebate

    if protocol.alert_gap_ratio is not None and gap_ratio > protocol.alert_gap_ratio:
        status = "outside_alert_gap_window"
        rec_text = (
            f"当前距下一坎级缺口比例 {gap_ratio:.2%} 超出财务设定预警窗口 "
            f"{protocol.alert_gap_ratio:.2%}，暂不触发冲坎提醒"
        )
    elif anti_stuffing_breached:
        status = "blocked_anti_stuffing_cap"
        rec_text = (
            f"不建议强行冲坎：缺口 {gap_cents / 100:.2f} 元超过本区近 90 天快周转无临期品"
            f" {protocol.max_local_sell_through_days} 天正常消化上限 "
            f"{local_absorbable_cents / 100:.2f} 元，强行凑单存在窜货与临期报损风险"
        )
        disclosures.append(rec_text)
    elif rebate_delta <= 0:
        status = "outside_alert_gap_window"
        rec_text = "到达门槛无即时跳档增量返利，不建议仅为达标额外占压资金"
    else:
        status = "actionable"
        rec_text = (
            f"满足本区消化上限（可承接 {local_absorbable_cents / 100:.2f} 元 ≥ 缺口 "
            f"{gap_cents / 100:.2f} 元），预计新增应计返利 {rebate_delta / 100:.2f} 元"
            f"（每万元占压资金换取返利 {rebate_per_10k} 元），请结合多品牌资金统筹排序由老板拍板"
        )

    return RebateTierThreeLedgerResult(
        brand=protocol.brand,
        period=protocol.period,
        enabled=True,
        status=status,
        reference_only=ref_only,
        accrued_only=True,
        tier_mode=protocol.tier_mode,
        protocol_basis=protocol.protocol_basis,
        written_protocol_ref=protocol.written_protocol_ref,
        achieved_cents=achieved,
        current_tier_rate=curr_rate,
        next_tier_threshold_cents=next_step.threshold_cents,
        next_tier_rate=next_step.rate,
        gap_cents=gap_cents,
        gap_ratio=gap_ratio,
        current_accrued_rebate_cents=curr_rebate,
        target_accrued_rebate_cents=target_rebate,
        rebate_delta_cents=rebate_delta,
        max_local_sell_through_days=protocol.max_local_sell_through_days,
        eligible_candidates=tuple(plans),
        excluded_skus=tuple(excluded),
        local_absorbable_cents=local_absorbable_cents,
        anti_stuffing_cap_breached=anti_stuffing_breached,
        projected_max_dos_days=max_projected_dos,
        working_capital_tied_cents=eff_capital,
        rebate_per_10k_capital=rebate_per_10k,
        capital_efficiency_rank=None,
        recommendation=rec_text,
        disclosures=tuple(disclosures),
    )


def rank_multi_brand_rebate_tiers(
    results: Sequence[RebateTierThreeLedgerResult],
) -> tuple[RebateTierThreeLedgerResult, ...]:
    """同月多品牌冲坎资金统筹排序：按「每万元占压资金换取返利」降序，合规可行品牌优先。"""
    status_priority = {
        "actionable": 0,
        "blocked_anti_stuffing_cap": 1,
        "outside_alert_gap_window": 2,
        "achieved_top_tier": 3,
        "disabled_protocol_expired": 4,
        "disabled_no_written_protocol": 5,
    }
    ordered = sorted(
        results,
        key=lambda r: (
            status_priority.get(r.status, 9),
            -(r.rebate_per_10k_capital if r.rebate_per_10k_capital is not None else Decimal("-1")),
            r.working_capital_tied_cents,
            r.brand,
        ),
    )
    ranked: list[RebateTierThreeLedgerResult] = []
    eff_rank = 1
    for item in ordered:
        if item.status == "actionable" and item.rebate_per_10k_capital is not None:
            ranked.append(replace(item, capital_efficiency_rank=eff_rank))
            eff_rank += 1
        else:
            ranked.append(replace(item, capital_efficiency_rank=None))
    return tuple(ranked)


def _sales_reference(
    session: Session, tenant: str, protocol: BrandRebateProtocol,
    as_of: date, known: int, result: RebateTierThreeLedgerResult,
) -> RebateTierThreeLedgerResult:
    """在已入账商品销售基础上比较两端，不把单头强摊，更不把未同步当零。"""
    if protocol.valid_from is None or protocol.valid_to is None:
        return result
    start = str(protocol.valid_from)
    end = str(min(protocol.valid_to, as_of) + timedelta(days=1))
    calendar = calendar_evidence(session, tenant, start, end)
    headers = unallocated_header_returns(session, tenant, start, end, str(as_of))
    if not calendar.issues and not headers:
        return replace(result, known_sales_cents=known)
    tiers = sorted(protocol.tiers, key=lambda step: step.threshold_cents)
    low: int | None = None
    high = known
    if not calendar.issues and all(row.cents is not None for row in headers):
        low = known - sum(max(0, row.cents or 0) for row in headers)
        high -= sum(min(0, row.cents or 0) for row in headers)
    # 售后整段未知时，缺乏可证的净销下界。按已入账销售，返利最低为零。
    lower = _compute_rebate_for_volume(low or 0, tiers, protocol.tier_mode)[0]
    upper = _compute_rebate_for_volume(high, tiers, protocol.tier_mode)[0]
    docs = tuple(h.doc_no for h in headers)
    msg = "品牌净销待核。请先核对销售、售后覆盖和退货归属。"
    note = (
        "只按已入账商品交易列示保守至乐观参考区间，"
        "未覆盖日期的交易未知，区间不作结算或采购依据。"
        if low is None else
        "按待分配退货全部归入至全部不归入本品牌列参考区间，不作结算或采购依据。"
    )
    # 即使不再扣任何退货也够不到首档时，旧只读进度字段可保留已记商品金额。
    # 存在单头归属歧义、可能触档或没有正向实绩时，仅列情景区间，绝不报已达值。
    recorded_progress = known if not headers and 0 < known < tiers[0].threshold_cents else None
    if recorded_progress is not None:
        note += "首档以下的进度金额只代表已入账商品交易，售后尚未核平。"
    return replace(
        result, enabled=False, status="pending_verification", reference_only=True,
        achieved_cents=recorded_progress, current_tier_rate=None,
        current_accrued_rebate_cents=None,
        next_tier_rate=None, next_tier_threshold_cents=None, gap_cents=None, gap_ratio=None,
        target_accrued_rebate_cents=None, rebate_delta_cents=None,
        known_sales_cents=known, sales_range_cents=(low, high),
        rebate_range_cents=(lower, upper), unallocated_return_docs=docs,
        recommendation=msg,
        disclosures=(
            msg, note, *calendar.issues, *(f"退货待归属 {h.day} {h.doc_no}" for h in headers)
        ),
    )


def evaluate_brand_rebate_tiers_db(
    session: Session,
    tenant_id: str,
    *,
    protocols: Sequence[BrandRebateProtocol],
    as_of_date: date,
    near_expiry_days: int = 45,
) -> tuple[RebateTierThreeLedgerResult, ...]:
    """从真实 PG 账套（严格 RLS）读取进货/销售达标额、近 90 天动销与效期，并输出统筹排序表。"""
    t_id, _role, _user = _require_finance_rls(session, tenant_id)
    if not protocols:
        return ()

    vel_start = as_of_date - timedelta(days=89)
    exp_cutoff = as_of_date + timedelta(days=near_expiry_days)

    # 读取商品维度与品牌身份（与 targets.calc.resolve_brand_identity 同源，Z-P1-14）
    prod_rows = session.execute(
        text(
            """
            WITH active_brand_bind AS (
                SELECT DISTINCT ON (b.entity_key)
                       b.entity_key,
                       n.code AS node_code,
                       n.name AS node_name
                FROM ont_entity_dimension_bindings b
                JOIN ont_dimension_nodes n
                  ON n.tenant_id = b.tenant_id AND n.node_key = b.node_key
                WHERE b.tenant_id = :t
                  AND b.entity_type = 'product'
                  AND b.dim_key = 'brand'
                  AND b.valid_from <= :as_of
                  AND (b.valid_to IS NULL OR b.valid_to >= :as_of)
                ORDER BY b.entity_key, b.valid_from DESC, b.confirmed_at DESC
            )
            SELECT p.product_id, p.sku, p.name, p.base_category, p.unit_cost_cents,
                   p.attr_tags, ab.node_code, ab.node_name
            FROM std_products p
            LEFT JOIN active_brand_bind ab ON ab.entity_key = ('sku:' || p.sku)
            WHERE p.tenant_id = :t
            """
        ),
        {"t": t_id, "as_of": as_of_date},
    ).all()
    brand_to_prods: dict[str, list[tuple[int, str, str, int]]] = {}
    brand_seen_pids: dict[str, set[int]] = {}
    for pid, sku, pname, bcat, ucost, tags, node_code, node_name in prod_rows:
        prod_entry = (int(pid), str(sku), str(pname), int(ucost) if ucost is not None else 0)
        b_key, b_disp, _b_src = resolve_brand_identity(
            ontology_node_code=node_code,
            ontology_node_name=node_name,
            attr_tags=tags,
            base_category=bcat,
        )
        candidate_keys: set[str] = {b_key, b_disp}
        if node_code and str(node_code).strip():
            candidate_keys.add(str(node_code).strip())
        for alias in candidate_keys:
            clean_alias = alias.strip()
            if not clean_alias:
                continue
            seen = brand_seen_pids.setdefault(clean_alias, set())
            if prod_entry[0] not in seen:
                seen.add(prod_entry[0])
                brand_to_prods.setdefault(clean_alias, []).append(prod_entry)

    # 读取近 90 天各商品有效净动销量（带符号聚合：部分红冲按净额抵减，截止日后红冲不追溯）
    vel_rows = session.execute(
        text(
            "WITH eff_sales AS ("
            "  SELECT l.product_id,"
            "         SUM(CASE WHEN COALESCE(o.is_reversal, FALSE) THEN -1 ELSE 1 END"
            "             * l.base_qty) AS qty"
            "  FROM std_sales_order_lines l"
            "  JOIN std_sales_orders o ON o.order_id = l.order_id AND o.tenant_id = :t"
            "  LEFT JOIN std_sales_orders orig ON orig.order_id = o.original_doc_id"
            "    AND orig.tenant_id = o.tenant_id"
            "  WHERE l.tenant_id = :t AND o.order_status = 'confirmed'"
            "    AND o.business_date <= :cutoff"
            "    AND ("
            "      (COALESCE(o.is_reversal, FALSE) = FALSE"
            "       AND o.business_date >= :s AND o.business_date <= :e"
            "       AND NOT EXISTS ("
            "         SELECT 1 FROM std_sales_orders rev0"
            "         WHERE rev0.tenant_id = o.tenant_id AND rev0.is_reversal = TRUE"
            "           AND rev0.order_status = 'confirmed'"
            "           AND rev0.original_doc_id = o.order_id"
            "           AND rev0.business_date <= :cutoff"
            "           AND NOT EXISTS ("
            "             SELECT 1 FROM std_sales_order_lines rx"
            "             WHERE rx.order_id = rev0.order_id AND rx.tenant_id = o.tenant_id"
            "           )"
            "       ))"
            "      OR (COALESCE(o.is_reversal, FALSE) = TRUE"
            "          AND orig.order_id IS NOT NULL"
            "          AND orig.order_status = 'confirmed'"
            "          AND orig.business_date >= :s AND orig.business_date <= :e)"
            "    )"
            "  GROUP BY l.product_id"
            "), eff_returns AS ("
            "  SELECT rl.product_id,"
            "         SUM(CASE WHEN COALESCE(r.is_reversal, FALSE) THEN -1 ELSE 1 END"
            "             * rl.base_qty) AS qty"
            "  FROM std_return_lines rl"
            "  JOIN std_returns r ON r.return_id = rl.return_id AND r.tenant_id = :t"
            "  LEFT JOIN std_returns orig ON orig.return_id = r.original_doc_id"
            "    AND orig.tenant_id = r.tenant_id"
            "  WHERE rl.tenant_id = :t AND r.return_status = 'confirmed'"
            "    AND r.business_date <= :cutoff"
            "    AND ("
            "      (COALESCE(r.is_reversal, FALSE) = FALSE"
            "       AND r.business_date >= :s AND r.business_date <= :e"
            "       AND NOT EXISTS ("
            "         SELECT 1 FROM std_returns rrev0"
            "         WHERE rrev0.tenant_id = r.tenant_id AND rrev0.is_reversal = TRUE"
            "           AND rrev0.return_status = 'confirmed'"
            "           AND rrev0.original_doc_id = r.return_id"
            "           AND rrev0.business_date <= :cutoff"
            "           AND NOT EXISTS ("
            "             SELECT 1 FROM std_return_lines rrx"
            "             WHERE rrx.return_id = rrev0.return_id AND rrx.tenant_id = r.tenant_id"
            "           )"
            "       ))"
            "      OR (COALESCE(r.is_reversal, FALSE) = TRUE"
            "          AND orig.return_id IS NOT NULL"
            "          AND orig.return_status = 'confirmed'"
            "          AND orig.business_date >= :s AND orig.business_date <= :e)"
            "    )"
            "  GROUP BY rl.product_id"
            ") "
            "SELECT COALESCE(s.product_id, r.product_id) AS product_id, "
            "       COALESCE(s.qty, 0) - COALESCE(r.qty, 0) AS net_qty "
            "FROM eff_sales s FULL OUTER JOIN eff_returns r ON r.product_id = s.product_id"
        ),
        {"t": t_id, "s": vel_start, "e": as_of_date, "cutoff": as_of_date},
    ).all()
    qty_90d_by_pid = {int(pid): Decimal(str(q)) for pid, q in vel_rows}

    # 读取可售仓最新库存（按 warehouse×product 去重防旧快照重算，并单列任意仓负库存标记防正负抵消）
    inv_rows = session.execute(
        text(
            """
SELECT product_id,
       COALESCE(SUM(on_hand), 0) AS total_on_hand,
       BOOL_OR(on_hand < 0) AS has_neg_wh,
       BOOL_OR(expiry_date IS NOT NULL AND expiry_date <= :exp_cut AND on_hand > 0) AS has_near_exp,
       BOOL_OR(expiry_date IS NULL AND on_hand > 0) AS has_unknown_exp,
       MIN(expiry_date) FILTER (WHERE on_hand > 0 AND expiry_date IS NOT NULL) AS min_exp
FROM (
    SELECT DISTINCT ON (s.warehouse_id, s.product_id)
           s.product_id, s.on_hand, s.expiry_date
    FROM std_inventory_snapshots s
    JOIN std_warehouses w ON w.warehouse_id = s.warehouse_id AND w.tenant_id = :t
    WHERE s.tenant_id = :t AND s.snapshot_date <= :as_of
      AND (s.retired_on IS NULL OR s.retired_on > :as_of)
      AND w.is_sellable AND w.warehouse_type <> 'damaged'
    ORDER BY s.warehouse_id, s.product_id, s.snapshot_date DESC, s.snapshot_id DESC
) latest
GROUP BY product_id
"""
        ),
        {"t": t_id, "as_of": as_of_date, "exp_cut": exp_cutoff},
    ).all()
    inv_by_pid: dict[int, tuple[Decimal, bool, bool, bool, int | None]] = {}
    for pid, oh, has_neg, has_ne, has_unk_exp, min_exp in inv_rows:
        rem = (min_exp - as_of_date).days if min_exp is not None else None
        inv_by_pid[int(pid)] = (
            Decimal(str(oh)),
            bool(has_neg),
            bool(has_ne),
            not bool(has_unk_exp),
            rem,
        )

    results: list[RebateTierThreeLedgerResult] = []
    for proto in protocols:
        prods = brand_to_prods.get(proto.brand.strip(), [])
        pids = [p[0] for p in prods]
        achieved = 0
        unlinked_rev_count = 0
        if pids and proto.valid_from is not None and proto.valid_to is not None:
            p_end = min(as_of_date, proto.valid_to)
            if proto.valid_from <= p_end:
                if proto.protocol_basis == "erp_net_sales":
                    val = session.execute(
                        text(
                            "SELECT ("
                            "  COALESCE((SELECT SUM("
                            "    CASE WHEN COALESCE(o.is_reversal, FALSE) THEN -1 ELSE 1 END"
                            "    * l.trade_qty * l.trade_unit_price_cents)"
                            "    FROM std_sales_order_lines l"
                            "    JOIN std_sales_orders o"
                            "      ON o.order_id = l.order_id AND o.tenant_id = :t"
                            "    LEFT JOIN std_sales_orders orig"
                            "      ON orig.order_id = o.original_doc_id"
                            "     AND orig.tenant_id = o.tenant_id"
                            "    WHERE l.tenant_id = :t"
                            "      AND COALESCE(l.is_free_gift, FALSE) = FALSE"
                            "      AND o.order_status = 'confirmed'"
                            "      AND o.business_date <= :cutoff"
                            "      AND ("
                            "        (COALESCE(o.is_reversal, FALSE) = FALSE"
                            "         AND o.business_date >= :s AND o.business_date <= :e"
                            "         AND NOT EXISTS ("
                            "           SELECT 1 FROM std_sales_orders rev0"
                            "           WHERE rev0.tenant_id = o.tenant_id"
                            "             AND rev0.is_reversal = TRUE"
                            "             AND rev0.order_status = 'confirmed'"
                            "             AND rev0.original_doc_id = o.order_id"
                            "             AND rev0.business_date <= :cutoff"
                            "             AND NOT EXISTS ("
                            "               SELECT 1 FROM std_sales_order_lines rx"
                            "               WHERE rx.order_id = rev0.order_id"
                            "                 AND rx.tenant_id = o.tenant_id"
                            "             )"
                            "         ))"
                            "        OR (COALESCE(o.is_reversal, FALSE) = TRUE"
                            "            AND orig.order_id IS NOT NULL"
                            "            AND orig.order_status = 'confirmed'"
                            "            AND orig.business_date >= :s"
                            "            AND orig.business_date <= :e)"
                            "      )"
                            "      AND l.product_id = ANY(:pids)), 0)"
                            "  - COALESCE((SELECT SUM("
                            "    CASE WHEN COALESCE(r.is_reversal, FALSE) THEN -1 ELSE 1 END"
                            "    * rl.trade_qty * rl.trade_unit_price_cents)"
                            "    FROM std_return_lines rl"
                            "    JOIN std_returns r"
                            "      ON r.return_id = rl.return_id AND r.tenant_id = :t"
                            "    LEFT JOIN std_sales_order_lines src"
                            "      ON src.line_id = rl.source_line_id AND src.tenant_id = :t"
                            "    LEFT JOIN std_returns orig"
                            "      ON orig.return_id = r.original_doc_id"
                            "     AND orig.tenant_id = r.tenant_id"
                            "    WHERE rl.tenant_id = :t AND r.return_status = 'confirmed'"
                            "      AND COALESCE(rl.is_free_gift, FALSE) = FALSE"
                            "      AND COALESCE(src.is_free_gift, FALSE) = FALSE"
                            "      AND r.business_date <= :cutoff"
                            "      AND ("
                            "        (COALESCE(r.is_reversal, FALSE) = FALSE"
                            "         AND r.business_date >= :s AND r.business_date <= :e"
                            "         AND NOT EXISTS ("
                            "           SELECT 1 FROM std_returns rrev0"
                            "           WHERE rrev0.tenant_id = r.tenant_id"
                            "             AND rrev0.is_reversal = TRUE"
                            "             AND rrev0.return_status = 'confirmed'"
                            "             AND rrev0.original_doc_id = r.return_id"
                            "             AND rrev0.business_date <= :cutoff"
                            "             AND NOT EXISTS ("
                            "               SELECT 1 FROM std_return_lines rrx"
                            "               WHERE rrx.return_id = rrev0.return_id"
                            "                 AND rrx.tenant_id = r.tenant_id"
                            "             )"
                            "         ))"
                            "        OR (COALESCE(r.is_reversal, FALSE) = TRUE"
                            "            AND orig.return_id IS NOT NULL"
                            "            AND orig.return_status = 'confirmed'"
                            "            AND orig.business_date >= :s"
                            "            AND orig.business_date <= :e)"
                            "      )"
                            "      AND rl.product_id = ANY(:pids)), 0)"
                            ")"
                        ),
                        {
                            "t": t_id,
                            "pids": pids,
                            "s": proto.valid_from,
                            "e": p_end,
                            "cutoff": as_of_date,
                        },
                    ).scalar()
                    achieved = _round_cents(Decimal(str(val or 0)))
                    unlinked_rev_count = int(
                        session.execute(
                            text(
                                "SELECT "
                                "  (SELECT COUNT(DISTINCT o.order_id)"
                                "   FROM std_sales_orders o"
                                "   JOIN std_sales_order_lines l"
                                "     ON l.order_id = o.order_id AND l.tenant_id = o.tenant_id"
                                "   LEFT JOIN std_sales_orders orig"
                                "     ON orig.order_id = o.original_doc_id"
                                "    AND orig.tenant_id = o.tenant_id"
                                "   WHERE o.tenant_id = :t AND o.is_reversal = TRUE"
                                "     AND o.order_status = 'confirmed'"
                                "     AND o.business_date >= :s AND o.business_date <= :cutoff"
                                "     AND l.product_id = ANY(:pids)"
                                "     AND (orig.order_id IS NULL"
                                "          OR orig.order_status <> 'confirmed'))"
                                "  + (SELECT COUNT(DISTINCT r.return_id)"
                                "   FROM std_returns r"
                                "   JOIN std_return_lines rl"
                                "     ON rl.return_id = r.return_id AND rl.tenant_id = r.tenant_id"
                                "   LEFT JOIN std_returns orig"
                                "     ON orig.return_id = r.original_doc_id"
                                "    AND orig.tenant_id = r.tenant_id"
                                "   WHERE r.tenant_id = :t AND r.is_reversal = TRUE"
                                "     AND r.return_status = 'confirmed'"
                                "     AND r.business_date >= :s AND r.business_date <= :cutoff"
                                "     AND rl.product_id = ANY(:pids)"
                                "     AND (orig.return_id IS NULL"
                                "          OR orig.return_status <> 'confirmed'))"
                            ),
                            {
                                "t": t_id,
                                "pids": pids,
                                "s": proto.valid_from,
                                "cutoff": as_of_date,
                            },
                        ).scalar()
                        or 0
                    )
                elif proto.protocol_basis in ("erp_net_purchase", "vendor_system_reference"):
                    val = session.execute(
                        text(
                            "SELECT COALESCE(SUM("
                            "  CASE WHEN COALESCE(po.is_reversal, FALSE) THEN -1 ELSE 1 END"
                            "  * pl.trade_qty * pl.trade_unit_price_cents), 0) "
                            "FROM std_purchase_order_lines pl "
                            "JOIN std_purchase_orders po "
                            "  ON po.po_id = pl.po_id AND po.tenant_id = :t "
                            "LEFT JOIN std_purchase_orders orig "
                            "  ON orig.po_id = po.original_doc_id"
                            " AND orig.tenant_id = po.tenant_id "
                            "WHERE pl.tenant_id = :t "
                            "  AND po.po_status = 'confirmed' "
                            "  AND po.business_date <= :cutoff "
                            "  AND ("
                            "    (COALESCE(po.is_reversal, FALSE) = FALSE"
                            "     AND po.business_date >= :s AND po.business_date <= :e"
                            "     AND NOT EXISTS ("
                            "       SELECT 1 FROM std_purchase_orders prev0"
                            "       WHERE prev0.tenant_id = po.tenant_id"
                            "         AND prev0.is_reversal = TRUE"
                            "         AND prev0.po_status = 'confirmed'"
                            "         AND prev0.original_doc_id = po.po_id"
                            "         AND prev0.business_date <= :cutoff"
                            "         AND NOT EXISTS ("
                            "           SELECT 1 FROM std_purchase_order_lines prx"
                            "           WHERE prx.po_id = prev0.po_id"
                            "             AND prx.tenant_id = po.tenant_id"
                            "         )"
                            "     ))"
                            "    OR (COALESCE(po.is_reversal, FALSE) = TRUE"
                            "        AND orig.po_id IS NOT NULL"
                            "        AND orig.po_status = 'confirmed'"
                            "        AND orig.business_date >= :s"
                            "        AND orig.business_date <= :e)"
                            "  ) "
                            "  AND pl.product_id = ANY(:pids)"
                        ),
                        {
                            "t": t_id,
                            "pids": pids,
                            "s": proto.valid_from,
                            "e": p_end,
                            "cutoff": as_of_date,
                        },
                    ).scalar()
                    achieved = _round_cents(Decimal(str(val or 0)))
                    unlinked_rev_count = int(
                        session.execute(
                            text(
                                "SELECT COUNT(DISTINCT po.po_id)"
                                " FROM std_purchase_orders po"
                                " JOIN std_purchase_order_lines pl"
                                "   ON pl.po_id = po.po_id AND pl.tenant_id = po.tenant_id"
                                " LEFT JOIN std_purchase_orders orig"
                                "   ON orig.po_id = po.original_doc_id"
                                "  AND orig.tenant_id = po.tenant_id"
                                " WHERE po.tenant_id = :t AND po.is_reversal = TRUE"
                                "   AND po.po_status = 'confirmed'"
                                "   AND po.business_date >= :s AND po.business_date <= :cutoff"
                                "   AND pl.product_id = ANY(:pids)"
                                "   AND (orig.po_id IS NULL OR orig.po_status <> 'confirmed')"
                            ),
                            {
                                "t": t_id,
                                "pids": pids,
                                "s": proto.valid_from,
                                "cutoff": as_of_date,
                            },
                        ).scalar()
                        or 0
                    )
                else:
                    # 非法 protocol_basis 不查表，交由 evaluate_brand_rebate_tier 停用
                    achieved = 0

        cands: list[CandidateReplenishSKU] = []
        for pid, sku, pname, ucost in prods:
            q90 = qty_90d_by_pid.get(pid, Decimal("0"))
            avg_daily = (
                (q90 / Decimal("90")).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
                if q90 > 0
                else Decimal("0")
            )
            inv_entry = inv_by_pid.get(pid)
            if inv_entry is None:
                oh, has_neg, has_ne, exp_known, min_rem, inv_known = (
                    Decimal("0"),
                    False,
                    False,
                    False,
                    None,
                    False,
                )
            else:
                oh, has_neg, has_ne, exp_known, min_rem = inv_entry
                inv_known = True
            cands.append(
                CandidateReplenishSKU(
                    product_id=pid,
                    sku=sku,
                    product_name=pname,
                    unit_cost_cents=ucost,
                    avg_daily_qty_90d=avg_daily,
                    current_on_hand=oh,
                    has_near_expiry_stock=has_ne,
                    min_remaining_days=min_rem,
                    inventory_known=inv_known,
                    expiry_known=exp_known,
                    has_negative_warehouse=has_neg,
                )
            )
        res = evaluate_brand_rebate_tier(
            proto,
            achieved_cents=achieved,
            as_of_date=as_of_date,
            candidates=cands,
        )
        extra_disclosures: list[str] = [
            "返利达成按 confirmed 单据业务日期窗口 [协议起始日, min(截止日, 协议截止日)] "
            "带符号净额聚合：窗口内部分红冲按行净额抵减，晚于协议期但截至截止日的"
            "红冲按原单归属抵减，截止日之后红冲不追溯。",
        ]
        if not pids and res.enabled:
            not_found_msg = (
                f"品牌/品类键 {proto.brand!r} 未匹配到任何商品档案"
                "（已按统一品牌解析器兼容 ont:/tag:/cat: 与品牌/品类原名），"
                "已标 brand_not_found 停用测算，严禁将未命中品牌静默显示为达成 0 元。"
            )
            extra_disclosures.append(not_found_msg)
            res = replace(
                res,
                enabled=False,
                status="brand_not_found",
                eligible_candidates=(),
                working_capital_tied_cents=0,
                rebate_per_10k_capital=None,
                capital_efficiency_rank=None,
                recommendation=not_found_msg,
            )
        elif unlinked_rev_count > 0 and res.enabled:
            lock_msg = (
                f"检测到 {unlinked_rev_count} 张未关联有效已确认原单的红冲单据，"
                "无法核实是否归属本返利协议期，已按 Fail-Closed 锁定凑单测算，待财务核对原单关联。"
            )
            extra_disclosures.append(lock_msg)
            res = replace(
                res,
                enabled=False,
                status="locked_unlinked_reversal",
                eligible_candidates=(),
                working_capital_tied_cents=0,
                rebate_per_10k_capital=None,
                capital_efficiency_rank=None,
                recommendation=lock_msg,
            )
        elif res.enabled and proto.protocol_basis == "erp_net_sales":
            res = _sales_reference(session, t_id, proto, as_of_date, achieved, res)
        results.append(
            replace(
                res,
                disclosures=(*res.disclosures, *extra_disclosures),
            )
        )
    return rank_multi_brand_rebate_tiers(results)
