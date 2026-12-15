"""双层早会与晚间小结（确定性，零填表零按钮）。

早会 = ① 片区宏观趋势（确定性 GROUP BY 环比）
      + ② 2–3 家顺路具体线索（品类加权，降级线索单列不混排）；
晚间 = 同步完成事件触发，按实际已有订单或净出库如实播报，带截数时点。
业务员全程零填表、零按钮。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.reconcile.metrics import (
    net_sales_by_customer,
    net_sales_cents,
    return_coverage_for_period,
)
from shangmao.sales.category_scoring import ScoringResult, rank_leads
from shangmao.semantic.footnote import caliber_footnote
from shangmao.semantic.registry import pending_confirmation_totals


@dataclass
class RegionTrend:
    area: str
    current_cents: int
    previous_cents: int

    @property
    def delta_cents(self) -> int:
        return self.current_cents - self.previous_cents


@dataclass
class MorningBriefing:
    trends: list[RegionTrend]
    leads: list[tuple[str, float]]          # 已排序、未降级
    degraded_leads: list[str] = field(default_factory=list)  # 单信号降级，单列披露
    excluded_leads: list[str] = field(default_factory=list)  # 闸门排除（不可售）
    footnote: str = ""


def build_morning_briefing(
    session: Session,
    tenant: str,
    day: date,
    lead_scores: list[tuple[str, ScoringResult]],
    *,
    trend_days: int = 7,
    customer_roles: tuple[str, ...] | None = None,
    max_leads: int = 3,
    cutoff_at: str,
) -> MorningBriefing:
    """早会。lead_scores 由 category_scoring 在调用前逐线索算出（含闸门过滤）。"""
    start = day - timedelta(days=trend_days - 1)
    prev_start = start - timedelta(days=trend_days)
    current = net_sales_by_customer(session, tenant, start.isoformat(),
                                    (day + timedelta(days=1)).isoformat(),
                                    customer_roles=customer_roles)
    previous = net_sales_by_customer(session, tenant, prev_start.isoformat(), start.isoformat(),
                                     customer_roles=customer_roles)
    trends = [RegionTrend(name, current.get(name, 0), previous.get(name, 0))
              for name in sorted(current.keys() | previous.keys())]
    trends.sort(key=lambda trend: -trend.current_cents)

    ranked, degraded, excluded = rank_leads(lead_scores)
    return MorningBriefing(
        trends=trends,
        leads=ranked[:max_leads],
        degraded_leads=degraded,
        excluded_leads=excluded,
        footnote=caliber_footnote(
            "全片区", "净销售额环比", f"{prev_start}~{day}", cutoff_at
        ),
    )


@dataclass
class EveningSummary:
    order_count: int
    net_sales_cents: int | None
    footnote: str
    gross_sales_cents: int | None = 0
    pending_confirmation_order_count: int = 0
    pending_confirmation_amount_cents: int | None = 0
    return_coverage_status: str = "complete"
    missing_return_dates: list[str] = field(default_factory=list)
    header_only_order_count: int = 0
    header_only_amount_cents: int | None = None
    sales_missing: bool = False


def format_evening_text(summary: EveningSummary) -> str:
    """渲染晚间小结文案：区分已确认、仅单头与待确认，缺证时绝不把 0 或退前销售写成净销。"""
    pending = ""
    if summary.pending_confirmation_order_count:
        amount = summary.pending_confirmation_amount_cents
        label = f"计划金额 {amount / 100:.2f} 元" if amount is not None else "计划金额待核"
        pending = f"{summary.pending_confirmation_order_count} 单待确认（{label}）"
    if summary.header_only_order_count > 0 and summary.gross_sales_cents is None:
        hdr_amt_str = (
            f"单头订货额 {summary.header_only_amount_cents / 100:.2f} 元"
            if summary.header_only_amount_cents is not None
            else "单头订货金额待核"
        )
        pend_tail = f"，另有 {pending}" if pending else ""
        return (
            f"今日 {summary.header_only_order_count} 单直营订货单头"
            f"（{hdr_amt_str}，非净销售）{pend_tail}，"
            f"缺商品明细行，退前已确认销售与净销售额均待核。 {summary.footnote}"
        )
    if summary.sales_missing and not pending:
        return f"今日销售同步范围待核，退前已确认销售与净销售额均待核。 {summary.footnote}"
    order_part = (
        f"今日 {summary.order_count} 单已确认、{pending}"
        if pending
        else f"今日 {summary.order_count} 单"
    )
    hdr_suffix = ""
    if summary.header_only_order_count > 0:
        hdr_amt_str = (
            f"单头订货额 {summary.header_only_amount_cents / 100:.2f} 元"
            if summary.header_only_amount_cents is not None
            else "单头订货金额待核"
        )
        hdr_suffix = (
            f"，另有 {summary.header_only_order_count} 单直营订货单头"
            f"（{hdr_amt_str}，缺明细不计入净销售）"
        )
    if summary.net_sales_cents is None:
        miss = "、".join(summary.missing_return_dates) or "当日"
        gross_str = (
            f"退前已确认销售 {summary.gross_sales_cents / 100:.2f} 元"
            if summary.gross_sales_cents is not None
            else "退前已确认销售待核"
        )
        gap = "销售同步范围待核" if summary.sales_missing else f"缺 {miss} 售后资料"
        sales_part = f"{gross_str}，净销售额待核（{gap}）"
    else:
        sales_part = f"净销售额 {summary.net_sales_cents / 100:.2f} 元"
    return f"{order_part}，{sales_part}{hdr_suffix}。 {summary.footnote}"


def build_evening_summary(
    session: Session, tenant: str, day: date, *, cutoff_at: str
) -> EveningSummary:
    """晚间小结：按已确认/仅单头/待确认分列订单数，并按当日售后与明细行覆盖如实播报净销售额或待核。"""
    day_iso = day.isoformat()
    next_day_iso = (day + timedelta(days=1)).isoformat()
    confirmed_cnt = session.scalar(
        text(
            "SELECT COUNT(*) FROM std_sales_orders o"
            " WHERE o.tenant_id=:t AND o.business_date=:d"
            "   AND o.order_status IN ('confirmed', 'header_only')"
            "   AND (o.order_status <> 'header_only'"
            "        OR EXISTS ("
            "            SELECT 1 FROM std_sales_order_lines l WHERE l.order_id = o.order_id"
            "        ))"
        ),
        {"t": tenant, "d": day_iso},
    )
    hdr_row = (
        session.execute(
            text(
                "SELECT COUNT(*) AS cnt,"
                "       COUNT(*) FILTER (WHERE o.header_order_amount_cents IS NULL) AS miss_amt,"
                "       COALESCE(SUM(o.header_order_amount_cents), 0) AS amt_dec"
                " FROM std_sales_orders o"
                " WHERE o.tenant_id=:t AND o.business_date=:d AND o.order_status='header_only'"
                "   AND NOT EXISTS ("
                "       SELECT 1 FROM std_sales_order_lines l WHERE l.order_id = o.order_id"
                "   )"
            ),
            {"t": tenant, "d": day_iso},
        )
        .mappings()
        .one()
    )
    pend_count, pend_amount = pending_confirmation_totals(session, tenant, day_iso, next_day_iso)
    gross_dec = session.scalar(
        text(
            "SELECT COALESCE(SUM("
            "  (CASE WHEN o.is_reversal THEN -1 ELSE 1 END)"
            "  * l.trade_qty * l.trade_unit_price_cents"
            "), 0)"
            " FROM std_sales_orders o JOIN std_sales_order_lines l USING(order_id)"
            " WHERE o.tenant_id=:t AND o.business_date=:d"
            "   AND o.order_status IN ('confirmed', 'header_only') AND NOT l.is_free_gift"
        ),
        {"t": tenant, "d": day_iso},
    )
    hdr_only_cnt = int(hdr_row["cnt"] or 0)
    hdr_miss_amt = int(hdr_row["miss_amt"] or 0)
    hdr_only_amt: int | None = (
        int(Decimal(str(hdr_row["amt_dec"] or 0)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        if hdr_only_cnt > 0 and hdr_miss_amt == 0
        else None
    )
    line_confirmed_cnt = int(confirmed_cnt or 0)
    ret_cov = return_coverage_for_period(session, tenant, day_iso, next_day_iso)
    gross_cents: int | None = (
        None
        if (hdr_only_cnt > 0 and line_confirmed_cnt == 0)
        or (ret_cov.get("sales_missing") and not pend_count)
        else int(Decimal(str(gross_dec or 0)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    )
    net_val: int | None = (
        net_sales_cents(session, tenant, day_iso, next_day_iso)
        if (ret_cov["complete"] and gross_cents is not None)
        else None
    )
    return EveningSummary(
        order_count=line_confirmed_cnt,
        net_sales_cents=net_val,
        footnote=caliber_footnote("全公司", "当日净销售额", str(day), cutoff_at),
        gross_sales_cents=gross_cents,
        pending_confirmation_order_count=pend_count,
        pending_confirmation_amount_cents=pend_amount,
        sales_missing=bool(ret_cov.get("sales_missing")),
        return_coverage_status=str(ret_cov["status"]),
        missing_return_dates=list(ret_cov["missing_dates"]),
        header_only_order_count=hdr_only_cnt,
        header_only_amount_cents=hdr_only_amt,
    )
