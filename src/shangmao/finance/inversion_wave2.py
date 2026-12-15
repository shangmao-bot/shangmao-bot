"""V2-WO-05 Wave 2 三级倒挂监控与保本返利率引擎。

对接 param_registry_v2 `finance.inversion_review_threshold`，严格遵守 V2.0 规划 §3.3.2：
1. 三级倒挂分层：
   - L1 账面成本倒挂：`sale_price_cents < book_cost_cents`（缺正进价直接停算）；
   - L2 扣平台/交易费倒挂：`sale_price_cents - platform_fee_cents < book_cost_cents`
     （缺平台费凭据锁定）；
   - L3 扣履约费并加回已书面确认补贴后净倒挂：
     `sale_price - platform_fee - fulfillment_fee + confirmed_subsidy < book_cost`
     （严守防双计铁律：若 `subsidy_already_in_book_cost=True` 绝不再加回补贴；缺凭据锁定）；
2. 票面保本返利率：`1 - (sale_price_cents / book_cost_cents)`（进价 `<= 0` 或缺失停算）；
3. 超过客户财务签认的 `finance.inversion_review_threshold` 自动标红需复核；
4. 仅限 boss / finance / admin 岗位，严禁向 ops / scm / sales 泄露进价与倒挂金额。
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.reconcile.cost_evidence import COSTED_SALES_LINES_SQL

_FINANCE_ROLES: frozenset[str] = frozenset({"boss", "finance", "admin"})
_MONTH_RE = re.compile(r"^\d{4}-(?:0[1-9]|1[0-2])$")


def _require_money(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} 必须是非负整数分")
    return value


def _require_optional_money(value: int | None, name: str) -> int | None:
    if value is None:
        return None
    return _require_money(value, name)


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


def _require_finance_rls(session: Session, tenant_id: str) -> tuple[str, str, str]:
    t_id = tenant_id.strip() if isinstance(tenant_id, str) else ""
    if not t_id:
        raise ValueError("tenant_id 必须为非空字符串")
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
        raise PermissionError(f"仅老板/财务/管理员可查看三级倒挂监控，拒绝角色 {s_role!r}")
    return s_tenant, s_role, s_user


@dataclass(frozen=True)
class ThreeLevelInversionResult:
    """单行商品/订单的三级倒挂核算结果。"""

    ref_id: str
    sku: str
    sale_price_cents: int
    book_cost_cents: int | None
    breakeven_rebate_rate: Decimal | None
    # L1 账面倒挂
    l1_margin_cents: int | None
    l1_inversion_ratio: Decimal | None
    l1_inverted: bool | None
    # L2 扣平台费倒挂
    l2_status: str  # "computed" | "locked_missing_cost" | "locked_missing_platform_fee"
    l2_margin_cents: int | None
    l2_inverted: bool | None
    # L3 扣履约费 + 已书面确认补贴净倒挂（防双计）
    l3_status: str
    l3_margin_cents: int | None
    l3_inverted: bool | None
    exceeds_review_threshold: bool | None
    disclosures: tuple[str, ...]


@dataclass(frozen=True)
class InversionWave2ScanReport:
    """账套月度三级倒挂扫描汇总（仅限 boss/finance/admin）。"""

    tenant_id: str
    period: str
    review_threshold: Decimal | None
    scanned_line_count: int
    missing_cost_line_count: int
    l1_inverted_count: int
    l1_total_loss_cents: int
    exceeds_threshold_count: int
    truncated: bool
    items: tuple[ThreeLevelInversionResult, ...]
    disclosures: tuple[str, ...]


def evaluate_three_level_inversion(
    *,
    ref_id: str,
    sku: str,
    sale_price_cents: int,
    book_cost_cents: int | None,
    platform_fee_cents: int | None = None,
    fulfillment_fee_cents: int | None = None,
    confirmed_subsidy_cents: int | None = None,
    subsidy_already_in_book_cost: bool = False,
    review_threshold: Decimal | None = None,
) -> ThreeLevelInversionResult:
    """确定性评估 L1 / L2 / L3 三级倒挂与票面保本返利率（严防补贴双计）。"""
    _require_money(sale_price_cents, "sale_price_cents")
    _require_optional_money(book_cost_cents, "book_cost_cents")
    _require_optional_money(platform_fee_cents, "platform_fee_cents")
    _require_optional_money(fulfillment_fee_cents, "fulfillment_fee_cents")
    _require_optional_money(confirmed_subsidy_cents, "confirmed_subsidy_cents")
    if not isinstance(subsidy_already_in_book_cost, bool):
        raise ValueError("subsidy_already_in_book_cost 必须是 bool")

    thresh: Decimal | None = None
    if review_threshold is not None:
        thresh = _require_decimal(review_threshold, "review_threshold")
        if thresh <= Decimal("0") or thresh > Decimal("0.50"):
            raise ValueError(f"review_threshold 必须在 (0, 0.50] 之间，收到 {thresh}")

    disclosures: list[str] = []
    if book_cost_cents is None or book_cost_cents <= 0:
        disclosures.append(
            "缺有效正进价成本（book_cost_cents <= 0 或为空），三级倒挂与保本返利率全部停算"
        )
        return ThreeLevelInversionResult(
            ref_id=ref_id,
            sku=sku,
            sale_price_cents=sale_price_cents,
            book_cost_cents=book_cost_cents,
            breakeven_rebate_rate=None,
            l1_margin_cents=None,
            l1_inversion_ratio=None,
            l1_inverted=None,
            l2_status="locked_missing_cost",
            l2_margin_cents=None,
            l2_inverted=None,
            l3_status="locked_missing_cost",
            l3_margin_cents=None,
            l3_inverted=None,
            exceeds_review_threshold=None,
            disclosures=tuple(disclosures),
        )

    l1_margin = sale_price_cents - book_cost_cents
    l1_inverted = l1_margin < 0
    with localcontext() as ctx:
        ctx.prec = 28
        raw_be = Decimal("1") - Decimal(sale_price_cents) / Decimal(book_cost_cents)
        breakeven = max(Decimal("0.0000"), raw_be).quantize(
            Decimal("0.0001"), rounding=ROUND_HALF_UP
        )
        l1_inv_ratio = (
            (Decimal(-l1_margin) / Decimal(book_cost_cents)).quantize(
                Decimal("0.0001"), rounding=ROUND_HALF_UP
            )
            if l1_inverted
            else Decimal("0")
        )

    exceeds_thresh: bool | None = (
        (l1_inv_ratio >= thresh) if thresh is not None else None
    )

    if platform_fee_cents is None:
        l2_status = "locked_missing_platform_fee"
        l2_margin: int | None = None
        l2_inverted: bool | None = None
        disclosures.append("缺平台结算费用凭据，L2/L3 倒挂锁定不推算")
    else:
        l2_status = "computed"
        l2_margin = sale_price_cents - platform_fee_cents - book_cost_cents
        l2_inverted = l2_margin < 0

    if (
        platform_fee_cents is None
        or fulfillment_fee_cents is None
        or confirmed_subsidy_cents is None
    ):
        l3_status = "locked_missing_evidence"
        l3_margin: int | None = None
        l3_inverted: bool | None = None
        if platform_fee_cents is not None:
            disclosures.append("缺履约费或已书面确认补贴凭据，L3 净倒挂锁定不推算")
    else:
        eff_subsidy = 0 if subsidy_already_in_book_cost else confirmed_subsidy_cents
        if subsidy_already_in_book_cost and confirmed_subsidy_cents > 0:
            disclosures.append(
                f"补贴 {confirmed_subsidy_cents} 分已体现在净价开票账面成本中，"
                "L3 净倒挂绝不重复加回（防补贴双计）"
            )
        l3_status = "computed"
        l3_margin = (
            sale_price_cents
            - platform_fee_cents
            - fulfillment_fee_cents
            + eff_subsidy
            - book_cost_cents
        )
        l3_inverted = l3_margin < 0

    return ThreeLevelInversionResult(
        ref_id=ref_id,
        sku=sku,
        sale_price_cents=sale_price_cents,
        book_cost_cents=book_cost_cents,
        breakeven_rebate_rate=breakeven,
        l1_margin_cents=l1_margin,
        l1_inversion_ratio=l1_inv_ratio,
        l1_inverted=l1_inverted,
        l2_status=l2_status,
        l2_margin_cents=l2_margin,
        l2_inverted=l2_inverted,
        l3_status=l3_status,
        l3_margin_cents=l3_margin,
        l3_inverted=l3_inverted,
        exceeds_review_threshold=exceeds_thresh,
        disclosures=tuple(disclosures),
    )


def scan_three_level_inversions_db(
    session: Session,
    tenant_id: str,
    *,
    period: str,
    review_threshold: Decimal | None = None,
    limit: int = 100,
    as_of_date: date | None = None,
) -> InversionWave2ScanReport:
    """扫描指定月度（YYYY-MM）非赠品销售行的 L1 账面倒挂与保本返利率（严格 RLS）。"""
    t_id, _role, _user = _require_finance_rls(session, tenant_id)
    if not _MONTH_RE.fullmatch(period):
        raise ValueError(f"period 必须为严格 YYYY-MM 格式，收到 {period!r}")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > 2000:
        raise ValueError("limit 必须是 1..2000 之间的整数")

    thresh: Decimal | None = None
    if review_threshold is not None:
        thresh = _require_decimal(review_threshold, "review_threshold")
        if thresh <= Decimal("0") or thresh > Decimal("0.50"):
            raise ValueError(f"review_threshold 必须在 (0, 0.50] 之间，收到 {thresh}")

    year, month = int(period[:4]), int(period[5:7])
    start_dt = date(year, month, 1)
    month_end_next_dt = date(year, month, calendar.monthrange(year, month)[1]) + timedelta(days=1)
    if as_of_date is not None:
        as_of_next = as_of_date + timedelta(days=1)
        end_next_dt = min(month_end_next_dt, max(start_dt, as_of_next))
    else:
        end_next_dt = month_end_next_dt

    eff_where = (
        "((e.net_trade_qty > 0 AND e.net_base_qty > 0 AND NOT e.has_neg_price)"
        " OR e.is_over_reversed)"
    )
    header_rev_cond = (
        " AND NOT EXISTS (SELECT 1 FROM std_sales_orders rev0"
        " WHERE rev0.tenant_id = o.tenant_id AND rev0.order_status = 'confirmed'"
        " AND rev0.is_reversal AND rev0.original_doc_id = o.order_id"
        " AND rev0.business_date < :e_next"
        " AND NOT EXISTS (SELECT 1 FROM std_sales_order_lines x"
        " WHERE x.order_id = rev0.order_id AND x.tenant_id = o.tenant_id))"
    )
    inv_cond = (
        "e.net_trade_qty > 0 AND e.net_base_qty > 0 AND NOT e.has_neg_price "
        "AND NOT e.is_over_reversed AND NOT e.is_missing_cost "
        "AND e.net_cost_cents IS NOT NULL AND e.net_cost_cents > 0 "
        "AND e.net_sale_cents < e.net_cost_cents"
    )
    missing_cond = (
        "((e.net_trade_qty > 0 AND e.net_base_qty > 0 AND NOT e.has_neg_price"
        "  AND (e.is_missing_cost OR e.net_cost_cents IS NULL"
        "       OR e.net_cost_cents <= 0)) OR e.is_over_reversed)"
    )

    stats_params: dict[str, Any] = {
        "t": t_id,
        "s": start_dt,
        "e_next": end_next_dt,
    }
    if thresh is not None:
        exceeds_expr = (
            f"COUNT(*) FILTER (WHERE {inv_cond} "
            "AND ROUND((e.net_cost_cents - e.net_sale_cents)::numeric"
            "  / e.net_cost_cents::numeric, 4) >= :thr) AS exceeds_thr_lines "
        )
        stats_params["thr"] = thresh
    else:
        exceeds_expr = "0 AS exceeds_thr_lines "

    # W2B-P2-1/2/10：优先按 (order_id, product_id, trade_unit_price_cents) 逐价位冲减，
    # 防止同单同品盈利行掩盖倒挂行；未命中价位或超额/错品红冲统一按 Fail-Closed 标记超冲；
    # o.order_status = 'confirmed' 与 rev.order_status = 'confirmed' 直接内联在 SQL 字面量中。
    eff_lines_cte_sql = (
        "WITH orig_orders AS ("
        " SELECT o.order_id, o.doc_no"
        " FROM std_sales_orders o"
        " WHERE o.tenant_id = :t AND o.order_status = 'confirmed'"
        "   AND COALESCE(o.is_reversal, FALSE) = FALSE"
        "   AND o.business_date >= :s AND o.business_date < :e_next"
        f"{header_rev_cond}"
        "), orig_lines AS ("
        " SELECT oo.order_id, oo.doc_no, l.line_id, l.product_id,"
        "        l.trade_qty, l.base_qty, l.trade_unit_price_cents,"
        "        l.trade_qty * l.trade_unit_price_cents AS line_sale_cents,"
        "        (CASE WHEN NULLIF(l.cost_amount_cents, 0) IS NOT NULL"
        "                   AND l.base_qty > 0"
        "              THEN l.cost_amount_cents::numeric / l.base_qty"
        "              ELSE NULLIF(l.unit_cost_cents, 0) END) AS eff_unit_cost,"
        "        l.base_qty * (CASE WHEN NULLIF(l.cost_amount_cents, 0) IS NOT NULL"
        "                   AND l.base_qty > 0"
        "              THEN l.cost_amount_cents::numeric / l.base_qty"
        "              ELSE NULLIF(l.unit_cost_cents, 0) END) AS line_cost_cents"
        " FROM orig_orders oo"
        f" JOIN {COSTED_SALES_LINES_SQL} l"
        "   ON l.order_id = oo.order_id AND l.tenant_id = :t"
        " WHERE COALESCE(l.is_free_gift, FALSE) = FALSE"
        "   AND l.trade_qty > 0 AND l.base_qty > 0"
        "), rev_lines AS ("
        " SELECT rev.original_doc_id AS orig_order_id, oo.doc_no, rl.line_id, rl.product_id,"
        "        rl.trade_qty, rl.base_qty, rl.trade_unit_price_cents,"
        "        rl.trade_qty * rl.trade_unit_price_cents AS rev_sale_cents,"
        "        (CASE WHEN ("
        "          (NULLIF(rl.cost_amount_cents, 0) IS NOT NULL AND rl.base_qty > 0)"
        "          OR NULLIF(rl.unit_cost_cents, 0) > 0"
        "        ) THEN rl.base_qty * ("
        "          CASE WHEN NULLIF(rl.cost_amount_cents, 0) IS NOT NULL"
        "                    AND rl.base_qty > 0"
        "               THEN rl.cost_amount_cents::numeric / rl.base_qty"
        "               ELSE NULLIF(rl.unit_cost_cents, 0) END"
        "        ) END) AS rev_cost_cents,"
        "        (NOT ((NULLIF(rl.cost_amount_cents, 0) IS NOT NULL AND rl.base_qty > 0)"
        "              OR NULLIF(rl.unit_cost_cents, 0) > 0)) AS rev_missing"
        " FROM std_sales_orders rev"
        " JOIN orig_orders oo ON oo.order_id = rev.original_doc_id"
        f" JOIN {COSTED_SALES_LINES_SQL} rl"
        "   ON rl.order_id = rev.order_id AND rl.tenant_id = rev.tenant_id"
        " WHERE rev.tenant_id = :t AND rev.is_reversal = TRUE"
        "   AND rev.order_status = 'confirmed'"
        "   AND rev.business_date < :e_next"
        "   AND rev.original_doc_id IS NOT NULL"
        "   AND COALESCE(rl.is_free_gift, FALSE) = FALSE"
        "), orig_price_agg AS ("
        " SELECT order_id, doc_no, product_id, trade_unit_price_cents,"
        "        MIN(line_id) AS line_id,"
        "        SUM(trade_qty) AS trade_qty, SUM(base_qty) AS base_qty,"
        "        SUM(line_sale_cents) AS sale_cents,"
        "        COALESCE(SUM(line_cost_cents), 0) AS cost_cents,"
        "        COUNT(*) FILTER (WHERE eff_unit_cost IS NULL"
        "                          OR eff_unit_cost <= 0) AS missing_cnt,"
        "        BOOL_OR(trade_unit_price_cents < 0) AS has_neg_price"
        " FROM orig_lines"
        " GROUP BY order_id, doc_no, product_id, trade_unit_price_cents"
        "), rev_price_agg AS ("
        " SELECT orig_order_id, product_id, trade_unit_price_cents,"
        "        SUM(trade_qty) AS rev_trade_qty,"
        "        SUM(base_qty) AS rev_base_qty,"
        "        SUM(rev_sale_cents) AS rev_sale_cents,"
        "        SUM(rev_cost_cents) AS rev_cost_cents,"
        "        COUNT(*) FILTER (WHERE rev_missing) AS rev_missing_cnt"
        " FROM rev_lines"
        " GROUP BY orig_order_id, product_id, trade_unit_price_cents"
        "), orig_sku_agg AS ("
        " SELECT order_id, doc_no, product_id, MIN(line_id) AS line_id,"
        "        SUM(trade_qty) AS trade_qty, SUM(base_qty) AS base_qty,"
        "        SUM(line_sale_cents) AS sale_cents,"
        "        COALESCE(SUM(line_cost_cents), 0) AS cost_cents,"
        "        MAX(trade_unit_price_cents) AS max_unit_price_cents,"
        "        COUNT(*) FILTER (WHERE eff_unit_cost IS NULL"
        "                          OR eff_unit_cost <= 0) AS missing_cnt,"
        "        BOOL_OR(trade_unit_price_cents < 0) AS has_neg_price"
        " FROM orig_lines"
        " GROUP BY order_id, doc_no, product_id"
        "), rev_sku_agg AS ("
        " SELECT orig_order_id, MIN(doc_no) AS doc_no, MIN(line_id) AS line_id, product_id,"
        "        SUM(trade_qty) AS rev_trade_qty,"
        "        SUM(base_qty) AS rev_base_qty,"
        "        SUM(rev_sale_cents) AS rev_sale_cents,"
        "        SUM(rev_cost_cents) AS rev_cost_cents,"
        "        COUNT(*) FILTER (WHERE rev_missing) AS rev_missing_cnt"
        " FROM rev_lines"
        " GROUP BY orig_order_id, product_id"
        "), sku_needs_fallback AS ("
        " SELECT DISTINCT r.orig_order_id AS order_id, r.product_id"
        " FROM rev_price_agg r"
        " JOIN orig_sku_agg os"
        "   ON os.order_id = r.orig_order_id AND os.product_id = r.product_id"
        " LEFT JOIN orig_price_agg op"
        "   ON op.order_id = r.orig_order_id AND op.product_id = r.product_id"
        "  AND op.trade_unit_price_cents = r.trade_unit_price_cents"
        " WHERE op.order_id IS NULL"
        "    OR r.rev_trade_qty > op.trade_qty"
        "    OR r.rev_base_qty > op.base_qty"
        "    OR r.rev_sale_cents > op.sale_cents"
        "), eff_lines AS ("
        " SELECT l.order_id, l.doc_no, l.line_id, l.product_id,"
        "        l.trade_qty AS net_trade_qty,"
        "        l.base_qty AS net_base_qty,"
        "        l.line_sale_cents AS net_sale_cents,"
        "        l.line_cost_cents AS net_cost_cents,"
        "        (l.eff_unit_cost IS NULL OR l.eff_unit_cost <= 0) AS is_missing_cost,"
        "        FALSE AS is_over_reversed,"
        "        (l.trade_unit_price_cents < 0) AS has_neg_price"
        " FROM orig_lines l"
        " LEFT JOIN sku_needs_fallback fb"
        "   ON fb.order_id = l.order_id AND fb.product_id = l.product_id"
        " LEFT JOIN rev_price_agg rp"
        "   ON rp.orig_order_id = l.order_id AND rp.product_id = l.product_id"
        "  AND rp.trade_unit_price_cents = l.trade_unit_price_cents"
        " WHERE fb.order_id IS NULL"
        "   AND COALESCE(rp.rev_trade_qty, 0) = 0"
        " UNION ALL"
        " SELECT op.order_id, op.doc_no, op.line_id, op.product_id,"
        "        op.trade_qty - rp.rev_trade_qty,"
        "        op.base_qty - rp.rev_base_qty,"
        "        op.sale_cents - COALESCE(rp.rev_sale_cents, 0),"
        "        op.cost_cents - COALESCE(rp.rev_cost_cents, 0),"
        "        (op.missing_cnt > 0 OR COALESCE(rp.rev_missing_cnt, 0) > 0),"
        "        (rp.rev_trade_qty > op.trade_qty"
        "         OR rp.rev_base_qty > op.base_qty"
        "         OR rp.rev_sale_cents > op.sale_cents"
        "         OR (op.missing_cnt = 0 AND COALESCE(rp.rev_missing_cnt, 0) = 0"
        "             AND COALESCE(rp.rev_cost_cents, 0) > op.cost_cents)),"
        "        op.has_neg_price"
        " FROM orig_price_agg op"
        " JOIN rev_price_agg rp"
        "   ON rp.orig_order_id = op.order_id AND rp.product_id = op.product_id"
        "  AND rp.trade_unit_price_cents = op.trade_unit_price_cents"
        " LEFT JOIN sku_needs_fallback fb"
        "   ON fb.order_id = op.order_id AND fb.product_id = op.product_id"
        " WHERE fb.order_id IS NULL"
        "   AND COALESCE(rp.rev_trade_qty, 0) <> 0"
        " UNION ALL"
        " SELECT a.order_id, a.doc_no, a.line_id, a.product_id,"
        "        a.trade_qty - r.rev_trade_qty,"
        "        a.base_qty - r.rev_base_qty,"
        "        a.sale_cents - COALESCE(r.rev_sale_cents, 0),"
        "        a.cost_cents - COALESCE(r.rev_cost_cents, 0),"
        "        (a.missing_cnt > 0 OR COALESCE(r.rev_missing_cnt, 0) > 0),"
        "        (r.rev_trade_qty > a.trade_qty"
        "         OR r.rev_base_qty > a.base_qty"
        "         OR r.rev_sale_cents > a.sale_cents"
        "         OR (r.rev_trade_qty > 0 AND a.max_unit_price_cents >= 0"
        "             AND r.rev_sale_cents > r.rev_trade_qty * a.max_unit_price_cents)"
        "         OR (a.missing_cnt = 0 AND COALESCE(r.rev_missing_cnt, 0) = 0"
        "             AND COALESCE(r.rev_cost_cents, 0) > a.cost_cents)),"
        "        a.has_neg_price"
        " FROM orig_sku_agg a"
        " JOIN sku_needs_fallback fb"
        "   ON fb.order_id = a.order_id AND fb.product_id = a.product_id"
        " JOIN rev_sku_agg r"
        "   ON r.orig_order_id = a.order_id AND r.product_id = a.product_id"
        " UNION ALL"
        " SELECT r.orig_order_id, r.doc_no, r.line_id, r.product_id,"
        "        -r.rev_trade_qty, -r.rev_base_qty,"
        "        -COALESCE(r.rev_sale_cents, 0), -COALESCE(r.rev_cost_cents, 0),"
        "        TRUE, TRUE, FALSE"
        " FROM rev_sku_agg r"
        " LEFT JOIN orig_sku_agg a"
        "   ON a.order_id = r.orig_order_id AND a.product_id = r.product_id"
        " WHERE a.order_id IS NULL"
        "   AND (COALESCE(r.rev_trade_qty, 0) <> 0 OR COALESCE(r.rev_sale_cents, 0) <> 0)"
        ") "
    )

    stats_row = session.execute(
        text(
            eff_lines_cte_sql
            + "SELECT "
            + f"  COUNT(*) FILTER (WHERE {eff_where}) AS total_lines, "
            + f"  COUNT(*) FILTER (WHERE {missing_cond}) AS missing_cost_lines, "
            + f"  COUNT(*) FILTER (WHERE {inv_cond}) AS inv_lines, "
            + "  COALESCE(SUM(CASE WHEN "
            + f"    {inv_cond} "
            + "    THEN ROUND(e.net_cost_cents - e.net_sale_cents, 0)::bigint "
            + "    ELSE 0 END), 0) AS total_loss, "
            + "  COUNT(*) FILTER (WHERE e.net_trade_qty > 0 AND e.net_base_qty > 0"
            + "                      AND e.has_neg_price) AS neg_price_lines, "
            + "  "
            + exceeds_expr
            + ", "
            + "  COUNT(*) FILTER (WHERE e.is_over_reversed) AS over_reversed_lines "
            + "FROM eff_lines e"
        ),
        stats_params,
    ).one()

    inv_rows = session.execute(
        text(
            eff_lines_cte_sql
            + "SELECT e.line_id, e.doc_no, "
            + "       COALESCE(p.sku, 'product#' || e.product_id::text) AS sku, "
            + "       e.net_trade_qty, e.net_base_qty, e.net_sale_cents, e.net_cost_cents "
            + "FROM eff_lines e "
            + "LEFT JOIN std_products p ON p.product_id = e.product_id AND p.tenant_id = :t "
            + f"WHERE {inv_cond} "
            + "ORDER BY ROUND(e.net_cost_cents - e.net_sale_cents, 0) DESC, e.line_id ASC "
            + "LIMIT :lim"
        ),
        {"t": t_id, "s": start_dt, "e_next": end_next_dt, "lim": limit},
    ).all()

    items: list[ThreeLevelInversionResult] = []
    mixed_unit_rows = 0
    for line_id, doc_no, sku, t_qty, b_qty, net_sale, net_cost in inv_rows:
        t_qty_d = Decimal(str(t_qty))
        b_qty_d = Decimal(str(b_qty))
        if t_qty_d != b_qty_d:
            mixed_unit_rows += 1
        with localcontext() as ctx:
            ctx.prec = 28
            eff_sale_c = int(
                Decimal(str(net_sale)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            )
            eff_cost_c = int(
                Decimal(str(net_cost)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            )
        items.append(
            evaluate_three_level_inversion(
                ref_id=f"{doc_no}#L{int(line_id)}",
                sku=str(sku),
                sale_price_cents=eff_sale_c,
                book_cost_cents=eff_cost_c,
                review_threshold=thresh,
            )
        )

    l1_total_cnt = int(stats_row[2] or 0)
    neg_price_cnt = int(stats_row[4] or 0)
    exceeds_cnt = int(stats_row[5] or 0) if thresh is not None else 0
    over_reversed_cnt = int(stats_row[6] or 0)
    is_truncated = l1_total_cnt > len(items)
    disclosures: list[str] = [
        "仅纳入已确认（confirmed）的非赠品销售行，按原单行扣除关联红冲行后净额评估，"
        "部分红冲保留剩余有效数量、全额红冲自然归零；"
        "明细与汇总统一按整行净收入 vs 整行净成本核算（缺失行成本单列待核）；"
        "标准 ERP 销售明细不含逐行平台结算费与履约费凭据，"
        "本次数据库扫描仅出具已证 L1 账面倒挂与票面保本返利率；"
        "L2/L3 净倒挂需由财务传入平台费/履约费/书面补贴凭据后启用"
    ]
    if is_truncated:
        disclosures.append(
            f"倒挂明细已按单行亏损额降序截断展示前 {len(items)} 条（全月共 {l1_total_cnt} 条）；"
            "上方计数与亏损合计均为全月全量口径"
        )
    if mixed_unit_rows > 0:
        disclosures.append(
            f"其中 {mixed_unit_rows} 条多单位换算行（trade_qty != base_qty），"
            "已与普通行一致按整行收入 vs base_qty × unit_cost_cents 核算"
        )
    if neg_price_cnt > 0:
        disclosures.append(
            f"本期另有 {neg_price_cnt} 条负单价折让/价差抵扣行已跳过单行倒挂公式，"
            "建议财务单独核查折让凭据"
        )
    missing_cnt = int(stats_row[1] or 0)
    if missing_cnt > 0:
        disclosures.append(
            f"本期有 {missing_cnt} 行非赠品缺有效成本、0 成本占位或红冲超冲待核，"
            "已停算倒挂绝不按 0 推算"
        )
    if over_reversed_cnt > 0:
        disclosures.append(
            f"本期有 {over_reversed_cnt} 行红冲数量/金额超过原单或错品红冲（超冲 Fail-Closed），"
            "已排除倒挂计算并计入待核"
        )
    if thresh is None:
        disclosures.append(
            "未签认 finance.inversion_review_threshold 复核阈值，仅按 L1 账面倒挂清单输出"
        )

    return InversionWave2ScanReport(
        tenant_id=t_id,
        period=period,
        review_threshold=thresh,
        scanned_line_count=int(stats_row[0] or 0),
        missing_cost_line_count=missing_cnt,
        l1_inverted_count=l1_total_cnt,
        l1_total_loss_cents=int(stats_row[3] or 0),
        exceeds_threshold_count=exceeds_cnt,
        truncated=is_truncated,
        items=tuple(items),
        disclosures=tuple(disclosures),
    )
