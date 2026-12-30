"""批发主品四象限与同商圈缺口引擎（确定性 SQL/Python 核算，零大模型算账）。

只读引擎：从已确认销售/退货/成本凭据出发，按整数分 `cents` + `Decimal ROUND_HALF_UP`
输出：
1. 批发主品四象限（含 `loss_isolated` 负毛利亏损隔离区，物理硬锁禁入推荐池）；
2. Leave-One-Out 同商圈 × 同业态缺口测算（剔除本店自身，剥离零价搭赠分母）；
3. 真假停购分诊（`true_churn` / `muted_noise`，联动离线节庆与连续大雨排噪）。

严格岗位脱敏：`viewer.role` 不在 `COST_VISIBLE_ROLES` 时，返回结构物理不含任何
毛利/成本/应收敏感键，且绝不以毛利决定 `quadrant`（不向 ops/scm 泄露亏损极性）。
"""

from __future__ import annotations

import statistics
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.auth.viewer import (
    COST_VISIBLE_ROLES,
    ViewerContext,
    contains_sensitive_keys,
)
from shangmao.distill.calendar_noise import evaluate_store_noise_grace
from shangmao.distill.contracts import (
    COST_TRUST_TIERS,
    QUADRANT_KINDS,
    TRIAGE_KINDS,
)
from shangmao.distill.health_gate import run_distill_health_gate
from shangmao.money import round_cents_decimal
from shangmao.reconcile.cost_evidence import COSTED_SALES_LINES_SQL, terminal_goods_returns_sql
from shangmao.reconcile.snapshots import overdue_customers

_HIGH_MARGIN_PCT = Decimal("10")
_HIGH_COVERAGE_PCT = Decimal("60")
_TOXIC_RETURN_RATE_PCT = Decimal("25")
_COST_LINE_COVERAGE_FLOOR = Decimal("90")
_COST_AMOUNT_COVERAGE_FLOOR = Decimal("95")
# 非成本可见岗（ops/scm）四象限：仅按箱数铺市与复购活跃度分档，绝不触碰毛利
_NONFIN_COVERAGE_PCT = Decimal("50")
_NONFIN_REPURCHASE_PCT = Decimal("40")

_PURCHASE_HISTORY_DAYS = 366


def _table_exists(session: Session, table_name: str) -> bool:
    """当前会话内轻量查系统目录，零额外连接、零 try/except 吞错。"""
    return bool(
        session.scalar(
            text("SELECT to_regclass(:qualified) IS NOT NULL"),
            {"qualified": f"public.{table_name}"},
        )
    )


def _has_column(session: Session, table_name: str, column_name: str) -> bool:
    return bool(
        session.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM information_schema.columns"
                " WHERE table_schema = 'public' AND table_name = :t AND column_name = :c)"
            ),
            {"t": table_name, "c": column_name},
        )
    )


def _pct(numer: Decimal, denom: Decimal) -> float:
    if denom == 0:
        return 0.0
    return float((numer * 100 / denom).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _category_group_expr(has_erp_category: bool) -> str:
    if not has_erp_category:
        return "'综合终端'"
    return (
        "CASE WHEN c.erp_category_raw ILIKE '%烟%' THEN '烟酒店'"
        " WHEN btrim(COALESCE(c.erp_category_raw, '')) <> ''"
        " THEN btrim(c.erp_category_raw)"
        " ELSE '综合终端' END"
    )


def _validated_trust_tier(tier: str) -> str:
    return tier if tier in COST_TRUST_TIERS else "cost_unreliable_disabled"


def _cost_trust_tier(stats: dict[str, Decimal]) -> str:
    if stats["line_coverage_pct"] < _COST_LINE_COVERAGE_FLOOR or (
        stats["amount_coverage_pct"] < _COST_AMOUNT_COVERAGE_FLOOR
    ):
        return "cost_unreliable_disabled"
    if stats["free_gift_pct"] > Decimal("15"):
        return "book_only_rebate_caveat"
    return "book_verified"


def _cost_coverage(
    session: Session, tenant_id: str, period_start: date, period_end: date
) -> dict[str, Any]:
    """本地成本覆盖回退计算（无 distill 配置表时使用）：付费行与赠品行分开 FILTER。"""
    row = (
        session.execute(
            text(
                "SELECT"
                " COUNT(*) FILTER ("
                "   WHERE NOT l.is_free_gift AND l.trade_qty > 0"
                "     AND ROUND(l.trade_qty * l.trade_unit_price_cents) > 0"
                " ) AS paid_line_cnt,"
                " COUNT(*) FILTER ("
                "   WHERE NOT l.is_free_gift AND l.trade_qty > 0"
                "     AND ROUND(l.trade_qty * l.trade_unit_price_cents) > 0"
                "     AND COALESCE(NULLIF(l.cost_amount_cents, 0),"
                "                  ROUND(l.base_qty * NULLIF(l.unit_cost_cents, 0))) > 0"
                " ) AS costed_paid_line_cnt,"
                " COALESCE(SUM(l.trade_qty * l.trade_unit_price_cents) FILTER ("
                "   WHERE NOT l.is_free_gift AND l.trade_qty > 0"
                "     AND ROUND(l.trade_qty * l.trade_unit_price_cents) > 0"
                " ), 0) AS rev_cents,"
                " COALESCE(SUM(l.trade_qty * l.trade_unit_price_cents) FILTER ("
                "   WHERE NOT l.is_free_gift AND l.trade_qty > 0"
                "     AND ROUND(l.trade_qty * l.trade_unit_price_cents) > 0"
                "     AND COALESCE(NULLIF(l.cost_amount_cents, 0),"
                "                  ROUND(l.base_qty * NULLIF(l.unit_cost_cents, 0))) > 0"
                " ), 0) AS costed_rev_cents,"
                " COALESCE(SUM(l.trade_qty * l.trade_unit_price_cents) FILTER ("
                "   WHERE l.is_free_gift"
                " ), 0) AS free_gift_cents"
                " FROM std_sales_orders o"
                " JOIN std_sales_order_lines l ON l.order_id = o.order_id"
                " JOIN std_customers c ON c.customer_id = o.billing_customer_id"
                " WHERE o.tenant_id = :t AND o.order_status = 'confirmed'"
                "   AND NOT o.is_reversal"
                "   AND o.business_date >= :ps AND o.business_date <= :pe"
                "   AND c.customer_role = 'terminal'"
            ),
            {
                "t": tenant_id,
                "ps": period_start,
                "pe": period_end,
            },
        )
        .mappings()
        .one()
    )
    paid_line_cnt = Decimal(str(row["paid_line_cnt"] or 0))
    costed_paid_line_cnt = Decimal(str(row["costed_paid_line_cnt"] or 0))
    rev_cents = Decimal(str(row["rev_cents"] or 0))
    costed_rev_cents = Decimal(str(row["costed_rev_cents"] or 0))
    free_gift_cents = Decimal(str(row["free_gift_cents"] or 0))
    return {
        "line_coverage_pct": _pct(costed_paid_line_cnt, paid_line_cnt),
        "amount_coverage_pct": _pct(costed_rev_cents, rev_cents),
        "free_gift_pct": _pct(free_gift_cents, rev_cents + free_gift_cents),
    }


def _product_sales(
    session: Session, tenant_id: str, period_start: date, period_end: date
) -> dict[int, dict[str, Any]]:
    rows = (
        session.execute(
            text(
                "SELECT l.product_id,"
                " COUNT(*) FILTER ("
                "   WHERE l.trade_qty > 0 AND l.trade_qty * l.trade_unit_price_cents > 0"
                " ) AS paid_line_cnt,"
                " COUNT(*) FILTER ("
                "   WHERE l.trade_qty > 0 AND l.trade_qty * l.trade_unit_price_cents > 0"
                "     AND COALESCE(NULLIF(l.cost_amount_cents, 0),"
                "                  l.base_qty * NULLIF(l.unit_cost_cents, 0)) > 0"
                " ) AS costed_paid_line_cnt,"
                " COALESCE(SUM((CASE WHEN o.is_reversal THEN -1 ELSE 1 END)"
                "   * l.trade_qty * l.trade_unit_price_cents), 0) AS sales_cents,"
                " COALESCE(SUM((CASE WHEN o.is_reversal THEN -1 ELSE 1 END)"
                "   * l.trade_qty), 0) AS trade_qty,"
                " COALESCE(SUM((CASE WHEN o.is_reversal THEN -1 ELSE 1 END)"
                "   * l.base_qty), 0) AS base_qty,"
                " COALESCE(SUM((CASE WHEN o.is_reversal THEN -1 ELSE 1 END) * ("
                "   COALESCE(NULLIF(l.cost_amount_cents, 0),"
                "            l.base_qty * NULLIF(l.unit_cost_cents, 0))"
                " )), 0) AS cost_cents,"
                " COUNT(DISTINCT o.order_id) AS order_cnt,"
                " COUNT(DISTINCT o.billing_customer_id) AS customer_cnt"
                " FROM std_sales_orders o"
                f" JOIN {COSTED_SALES_LINES_SQL} l"
                "   ON l.order_id = o.order_id AND l.tenant_id = o.tenant_id"
                " JOIN std_customers c ON c.customer_id = o.billing_customer_id"
                " WHERE o.tenant_id = :t AND o.order_status = 'confirmed'"
                "   AND o.business_date >= :ps AND o.business_date <= :pe"
                "   AND c.customer_role = 'terminal' AND NOT l.is_free_gift"
                " GROUP BY l.product_id"
            ),
            {
                "t": tenant_id,
                "ps": period_start,
                "pe": period_end,
            },
        )
        .mappings()
        .all()
    )
    return {int(r["product_id"]): dict(r) for r in rows}


def _goods_returns(
    session: Session,
    tenant_id: str,
    period_start: date,
    period_end: date,
    has_return_kind: bool,
) -> dict[int, dict[str, Any]]:
    rows = (
        session.execute(
            text(terminal_goods_returns_sql(has_return_kind=has_return_kind)),
            {"t": tenant_id, "ps": period_start, "pe": period_end},
        )
        .mappings()
        .all()
    )
    return {int(r["product_id"]): dict(r) for r in rows}


def _product_meta(session: Session, tenant_id: str) -> dict[int, dict[str, Any]]:
    rows = (
        session.execute(
            text(
                "SELECT product_id, sku, name, base_category FROM std_products"
                " WHERE tenant_id = :t"
            ),
            {"t": tenant_id},
        )
        .mappings()
        .all()
    )
    return {int(r["product_id"]): dict(r) for r in rows}


def _store_profiles(
    session: Session, tenant_id: str, has_erp_category: bool
) -> dict[int, dict[str, Any]]:
    cat = _category_group_expr(has_erp_category)
    rows = (
        session.execute(
            text(
                "SELECT c.customer_id, c.name,"
                f" {cat} AS category_group,"
                " (SELECT o.route_name FROM std_sales_orders o"
                "   WHERE o.tenant_id = :t AND o.order_status = 'confirmed'"
                "     AND o.billing_customer_id = c.customer_id AND o.route_name IS NOT NULL"
                "   ORDER BY o.business_date DESC, o.order_id DESC LIMIT 1) AS route_name"
                " FROM std_customers c"
                " WHERE c.tenant_id = :t AND c.customer_role = 'terminal'"
            ),
            {"t": tenant_id},
        )
        .mappings()
        .all()
    )
    return {int(r["customer_id"]): dict(r) for r in rows}


def _store_product_days(
    session: Session, tenant_id: str, period_start: date, period_end: date
) -> dict[int, dict[int, int]]:
    rows = (
        session.execute(
            text(
                "SELECT o.billing_customer_id AS customer_id, l.product_id,"
                " COUNT(DISTINCT o.business_date) AS purchase_days"
                " FROM std_sales_orders o"
                " JOIN std_sales_order_lines l ON l.order_id = o.order_id"
                " JOIN std_customers c ON c.customer_id = o.billing_customer_id"
                " WHERE o.tenant_id = :t AND o.order_status = 'confirmed'"
                "   AND NOT o.is_reversal"
                "   AND o.business_date >= :ps AND o.business_date <= :pe"
                "   AND c.customer_role = 'terminal' AND NOT l.is_free_gift"
                " GROUP BY o.billing_customer_id, l.product_id"
            ),
            {
                "t": tenant_id,
                "ps": period_start,
                "pe": period_end,
            },
        )
        .mappings()
        .all()
    )
    out: dict[int, dict[int, int]] = {}
    for r in rows:
        cid = int(r["customer_id"])
        out.setdefault(cid, {})[int(r["product_id"])] = int(r["purchase_days"])
    return out


def _store_product_qty(
    session: Session, tenant_id: str, period_start: date, period_end: date
) -> dict[int, dict[int, Decimal]]:
    rows = (
        session.execute(
            text(
                "SELECT o.billing_customer_id AS customer_id, l.product_id,"
                " COALESCE(SUM((CASE WHEN o.is_reversal THEN -1 ELSE 1 END)"
                "   * l.trade_qty), 0) AS trade_qty"
                " FROM std_sales_orders o"
                " JOIN std_sales_order_lines l ON l.order_id = o.order_id"
                " JOIN std_customers c ON c.customer_id = o.billing_customer_id"
                " WHERE o.tenant_id = :t AND o.order_status = 'confirmed'"
                "   AND o.business_date >= :ps AND o.business_date <= :pe"
                "   AND c.customer_role = 'terminal' AND NOT l.is_free_gift"
                " GROUP BY o.billing_customer_id, l.product_id"
            ),
            {
                "t": tenant_id,
                "ps": period_start,
                "pe": period_end,
            },
        )
        .mappings()
        .all()
    )
    out: dict[int, dict[int, Decimal]] = {}
    for r in rows:
        out.setdefault(int(r["customer_id"]), {})[int(r["product_id"])] = Decimal(
            str(r["trade_qty"] or 0)
        )
    return out


def _store_purchase_dates(
    session: Session, tenant_id: str, as_of_date: date
) -> dict[int, list[tuple[date, str | None]]]:
    """有效进货日：confirmed 且非红冲、存在付费明细行，按日去重取当日最大 doc_no。"""
    since = as_of_date - timedelta(days=_PURCHASE_HISTORY_DAYS)
    rows = (
        session.execute(
            text(
                "SELECT o.billing_customer_id AS customer_id, o.business_date,"
                " MAX(o.doc_no) AS doc_no"
                " FROM std_sales_orders o"
                " JOIN std_customers c ON c.customer_id = o.billing_customer_id"
                " WHERE o.tenant_id = :t AND o.order_status = 'confirmed'"
                "   AND NOT o.is_reversal"
                "   AND c.customer_role = 'terminal'"
                "   AND o.business_date >= :since AND o.business_date <= :asof"
                "   AND EXISTS ("
                "       SELECT 1 FROM std_sales_order_lines l"
                "       WHERE l.order_id = o.order_id"
                "         AND NOT l.is_free_gift AND l.trade_qty * l.trade_unit_price_cents > 0"
                "   )"
                " GROUP BY o.billing_customer_id, o.business_date"
                " ORDER BY o.billing_customer_id, o.business_date"
            ),
            {"t": tenant_id, "since": since, "asof": as_of_date},
        )
        .mappings()
        .all()
    )
    out: dict[int, list[tuple[date, str | None]]] = {}
    for r in rows:
        out.setdefault(int(r["customer_id"]), []).append((r["business_date"], r["doc_no"]))
    return out


def _overdue_customers(session: Session, tenant_id: str, as_of_date: date) -> set[int]:
    return overdue_customers(session, tenant_id, as_of_date)


def _median_interval(dates: list[date]) -> int | None:
    if len(dates) < 2:
        return None
    gaps = [(dates[i + 1] - dates[i]).days for i in range(len(dates) - 1)]
    return max(round(statistics.median(gaps)), 1)


def _sku_cost_verified(srow: dict[str, Any]) -> bool:
    paid = int(srow["paid_line_cnt"] or 0)
    costed = int(srow["costed_paid_line_cnt"] or 0)
    return paid > 0 and costed == paid


def _net_margin_cents(srow: dict[str, Any], rrow: dict[str, Any]) -> int | None:
    if rrow.get("missing_return_cost_rows") or not _sku_cost_verified(srow):
        return None
    return round_cents_decimal(
        Decimal(srow["sales_cents"])
        - Decimal(rrow.get("return_cents") or 0)
        - Decimal(srow["cost_cents"])
        + Decimal(rrow.get("return_cost_cents") or 0)
    )


def _true_return_rate_pct(srow: dict[str, Any], rrow: dict[str, Any]) -> float:
    trade_qty = Decimal(str(srow["trade_qty"] or 0))
    return_trade_qty = Decimal(str(rrow.get("return_trade_qty", 0) or 0))
    return _pct(return_trade_qty, trade_qty) if trade_qty > 0 else 0.0


def _excluded_product_ids(
    sales: dict[int, dict[str, Any]],
    returns: dict[int, dict[str, Any]],
    cost_enabled: bool,
) -> frozenset[int]:
    excluded = {
        pid
        for pid, row in returns.items()
        if pid not in sales and (row.get("missing_return_cost_rows") or row["return_trade_qty"] > 0)
    }
    for pid, srow in sales.items():
        rrow = returns.get(pid, {})
        # 即使全局毛利轴已停用，也逐品核对，不让全局降级放行亏损品。
        margin = _net_margin_cents(srow, rrow)
        # 禁推与是否向当前岗位显示毛利分开。缺原行、零成本不能默认为盈利。
        if margin is None or margin <= 0:
            excluded.add(pid)
            continue
        qty = Decimal(srow["trade_qty"] or 0)
        returned = Decimal(rrow.get("return_trade_qty") or 0)
        if qty <= 0 or returned * 100 > qty * _TOXIC_RETURN_RATE_PCT:
            excluded.add(pid)
    return frozenset(excluded)


def compute_recommendation_exclusions(
    session: Session,
    tenant_id: str,
    *,
    period_start: date,
    period_end: date,
    as_of_date: date,
) -> tuple[frozenset[int], frozenset[int]]:
    """返回 `(excluded_product_ids, blocked_customer_ids)`（纯整数集合，零金额/毛利数值）。

    - `excluded_product_ids`：① 缺成本/零成本付费行、退货缺原行或净毛利 `<= 0`
      的亏损单品；② 终端口径真实退货率 `> 25%` 的高退货毒药单品（成本禁用也一律锁入）。
    - `blocked_customer_ids`：存在逾期应收的门店 ID（仅当前会话具备应收读取权限时查询，
      否则安全返回空集，绝不触发 0041 AR RESTRICTIVE 报错）。
    """
    if _table_exists(session, "distill_area_context_configs"):
        gate = run_distill_health_gate(
            session,
            tenant_id,
            period_start=period_start,
            period_end=period_end,
        )
        trust_tier = _validated_trust_tier(gate.cost_trust_tier)
    else:
        cost_stats = _cost_coverage(session, tenant_id, period_start, period_end)
        trust_tier = _cost_trust_tier(cost_stats)
    cost_enabled = trust_tier != "cost_unreliable_disabled"

    has_return_kind = _has_column(session, "std_returns", "return_kind")
    sales = _product_sales(session, tenant_id, period_start, period_end)
    returns = _goods_returns(session, tenant_id, period_start, period_end, has_return_kind)
    excluded = _window_exclusions(
        session,
        tenant_id,
        period_start,
        period_end,
        sales,
        returns,
        cost_enabled,
        has_return_kind,
    )
    role = session.scalar(text("SELECT current_setting('app.role', true)"))
    blocked = (
        frozenset(_overdue_customers(session, tenant_id, as_of_date))
        if role in COST_VISIBLE_ROLES
        else frozenset()
    )
    return excluded, blocked


def _window_exclusions(
    session: Session,
    tenant_id: str,
    period_start: date,
    period_end: date,
    sales: dict[int, dict[str, Any]],
    returns: dict[int, dict[str, Any]],
    cost_enabled: bool,
    has_return_kind: bool,
) -> frozenset[int]:
    excluded = set(_excluded_product_ids(sales, returns, cost_enabled))

    # 双窗口并集硬锁：滚动窗口 > 30 天时，再取近 30 天窗口核算单品成本完备性与净
    # 毛利，把「总账仍正毛利、近 30 天已由盈转亏/缺成本/高退货」的单品一并并入
    # 禁推池，防止手机端误推近期转亏品。
    if (period_end - period_start).days > 30:
        recent_start = period_end - timedelta(days=30)
        recent_sales = _product_sales(session, tenant_id, recent_start, period_end)
        recent_returns = _goods_returns(
            session, tenant_id, recent_start, period_end, has_return_kind
        )
        excluded |= set(_excluded_product_ids(recent_sales, recent_returns, cost_enabled))

    return frozenset(excluded)


def _nonfinancial_quadrant(coverage_pct: float, repurchase_pct: float) -> str:
    if coverage_pct >= float(_NONFIN_COVERAGE_PCT) and repurchase_pct >= float(
        _NONFIN_REPURCHASE_PCT
    ):
        return "star_pillar"
    if coverage_pct < float(_NONFIN_COVERAGE_PCT) and repurchase_pct >= float(
        _NONFIN_REPURCHASE_PCT
    ):
        return "high_potential"
    return "volume_traffic"


def compute_distill_insights(
    session: Session,
    viewer: ViewerContext,
    *,
    period_start: date,
    period_end: date,
    as_of_date: date,
) -> dict[str, Any]:
    """冻结签名入口。返回 `dict[str, Any]`，已按岗位剥离敏感键。"""
    tenant_id = viewer.tenant_id
    include_financial = viewer.role in COST_VISIBLE_ROLES
    has_erp_category = _has_column(session, "std_customers", "erp_category_raw")
    has_return_kind = _has_column(session, "std_returns", "return_kind")

    if _table_exists(session, "distill_area_context_configs"):
        gate = run_distill_health_gate(
            session,
            tenant_id,
            period_start=period_start,
            period_end=period_end,
            include_financial=include_financial,
        )
        trust_tier = _validated_trust_tier(gate.cost_trust_tier)
    else:
        cost_stats = _cost_coverage(session, tenant_id, period_start, period_end)
        trust_tier = _cost_trust_tier(cost_stats)
    cost_enabled = trust_tier != "cost_unreliable_disabled"

    meta = _product_meta(session, tenant_id)
    sales = _product_sales(session, tenant_id, period_start, period_end)
    returns = _goods_returns(
        session, tenant_id, period_start, period_end, has_return_kind
    )

    profiles = _store_profiles(session, tenant_id, has_erp_category)
    total_stores = len(profiles)
    store_product_days = _store_product_days(session, tenant_id, period_start, period_end)
    store_product_qty = _store_product_qty(session, tenant_id, period_start, period_end)

    excluded_products = _window_exclusions(
        session, tenant_id, period_start, period_end, sales, returns, cost_enabled, has_return_kind,
    )

    # 预聚合全盘单品复购门店数（O(已购店×品)，避免在单品循环中反复全扫所有门店）
    global_repurchase_cust: dict[int, int] = {}
    for pdict in store_product_days.values():
        for p_id, p_days in pdict.items():
            if p_days >= 2:
                global_repurchase_cust[p_id] = global_repurchase_cust.get(p_id, 0) + 1

    # ---- 四象限：财务岗按净毛利分档，非财务岗纯箱数铺市/复购分档 ----
    quadrants: list[dict[str, Any]] = []
    for pid, srow in sales.items():
        info = meta.get(pid)
        name = info["name"] if info else ""
        sku = info["sku"] if info else ""
        base_category = info["base_category"] if info else ""
        rrow = returns.get(pid, {})
        trade_qty = Decimal(str(srow["trade_qty"] or 0))
        monthly_boxes = float(trade_qty.quantize(Decimal("0.01")))

        cust_cnt = int(srow["customer_cnt"])
        coverage_pct = _pct(Decimal(cust_cnt), Decimal(total_stores))
        repurchase_cust = global_repurchase_cust.get(pid, 0)
        repurchase_pct = _pct(Decimal(repurchase_cust), Decimal(cust_cnt))

        excluded = pid in excluded_products

        common: dict[str, Any] = {
            "product_id": pid,
            "sku": sku,
            "name": name,
            "product_name": name,
            "base_category": base_category,
            "peer_coverage_pct": coverage_pct,
            "peer_coverage": coverage_pct,
            "repurchase_pct": repurchase_pct,
            "repurchase_activity": repurchase_pct,
            "monthly_sales_qty": monthly_boxes,
            "est_boxes": monthly_boxes,
            "recommendation_excluded": bool(excluded),
            "recommendation_locked": bool(excluded),
        }

        if include_financial:
            net_sales_cents = round_cents_decimal(
                Decimal(srow["sales_cents"]) - Decimal(rrow.get("return_cents") or 0)
            )
            net_margin_cents = _net_margin_cents(srow, rrow) if cost_enabled else None
            if net_margin_cents is None:
                quadrant = "unverified_cost"
                net_margin_pct = None
                gross_profit_cents = None
                gross_margin = None
            else:
                net_margin_pct = _pct(
                    Decimal(net_margin_cents), Decimal(net_sales_cents)
                )
                gross_profit_cents = net_margin_cents
                gross_margin = net_margin_pct
                if net_margin_cents <= 0:
                    quadrant = "loss_isolated"
                elif net_margin_pct >= float(_HIGH_MARGIN_PCT):
                    quadrant = (
                        "star_pillar"
                        if coverage_pct >= float(_HIGH_COVERAGE_PCT)
                        else "high_potential"
                    )
                else:
                    quadrant = "volume_traffic"
            quadrants.append(
                {
                    **common,
                    "quadrant": quadrant,
                    "net_sales_cents": net_sales_cents,
                    "net_margin_cents": net_margin_cents,
                    "net_margin_pct": net_margin_pct,
                    "gross_profit_cents": gross_profit_cents,
                    "gross_margin": gross_margin,
                    "true_return_rate_pct": _true_return_rate_pct(srow, rrow),
                }
            )
        else:
            quadrants.append(
                {
                    **common,
                    "quadrant": _nonfinancial_quadrant(coverage_pct, repurchase_pct),
                }
            )

    recommendable = {pid for pid in sales if pid not in excluded_products}

    unit_margin: dict[int, Decimal] = {}
    if include_financial:
        for pid in recommendable:
            nm = _net_margin_cents(sales[pid], returns.get(pid, {}))
            qty = Decimal(str(sales[pid]["trade_qty"] or 0))
            if nm is not None and cost_enabled:
                unit_margin[pid] = Decimal(nm) / qty if qty > 0 else Decimal("0")

    # ---- Leave-One-Out 同商圈 × 同业态缺口测算（按同群预聚合，复杂度 O(店×已购品)） ----
    overdue: set[int] = (
        _overdue_customers(session, tenant_id, as_of_date) if include_financial else set()
    )
    cohorts: dict[tuple[str, str], list[int]] = {}
    for cid, prof in profiles.items():
        route = prof.get("route_name")
        if not route:
            continue
        cohorts.setdefault((prof["category_group"], route), []).append(cid)

    # 预聚合每个同群下每个可推荐商品的购买店数、复购店数与销量和：
    # 对于「本店未购 pid」的 Leave-One-Out 场景，本店对同群该品计数与销量贡献恒为 0，
    # 故 peers 集合上的 bought / repurchased / sum_qty 与全同群预聚合值逐位精确等价！
    cohort_hot_candidates: dict[
        tuple[str, str], list[tuple[int, dict[str, Any], Decimal]]
    ] = {}
    for ckey, cids in cohorts.items():
        n_peers = len(cids) - 1
        if n_peers <= 0:
            continue
        bought_cnt: dict[int, int] = {}
        repurch_cnt: dict[int, int] = {}
        qty_sum: dict[int, Decimal] = {}
        for scid in cids:
            pdays = store_product_days.get(scid)
            if pdays:
                for pid, days in pdays.items():
                    if pid in recommendable and pid in meta:
                        bought_cnt[pid] = bought_cnt.get(pid, 0) + 1
                        if days >= 2:
                            repurch_cnt[pid] = repurch_cnt.get(pid, 0) + 1
            pqtys = store_product_qty.get(scid)
            if pqtys:
                for pid, qty_val in pqtys.items():
                    if pid in recommendable and pid in meta:
                        qty_sum[pid] = qty_sum.get(pid, Decimal("0")) + qty_val
        n_peers_dec = Decimal(n_peers)
        hot_list: list[tuple[int, dict[str, Any], Decimal]] = []
        for pid, bought in bought_cnt.items():
            coverage_pct = _pct(Decimal(bought), n_peers_dec)
            if coverage_pct < float(_HIGH_COVERAGE_PCT):
                continue
            repurchased = repurch_cnt.get(pid, 0)
            repurchase_pct = _pct(Decimal(repurchased), Decimal(bought))
            avg_qty = qty_sum.get(pid, Decimal("0")) / n_peers_dec
            hot_list.append(
                (
                    pid,
                    {
                        "product_id": pid,
                        "name": meta[pid]["name"],
                        "peer_coverage_pct": coverage_pct,
                        "peer_repurchase_pct": repurchase_pct,
                        "tier_label": (
                            "高覆盖高复购" if repurchase_pct >= 40.0 else "同群热销待补"
                        ),
                    },
                    avg_qty,
                )
            )
        hot_list.sort(
            key=lambda x: (-x[1]["peer_coverage_pct"], -x[1]["peer_repurchase_pct"])
        )
        cohort_hot_candidates[ckey] = hot_list

    peer_gaps: list[dict[str, Any]] = []
    gap_by_cid: dict[int, dict[str, Any]] = {}
    for cid, prof in profiles.items():
        group = prof["category_group"]
        route = prof.get("route_name")
        if not route:
            continue
        ckey = (group, route)
        cohort_hot = cohort_hot_candidates.get(ckey)
        if cohort_hot is None:
            continue
        own_products = store_product_days.get(cid, {})
        gap_items: list[dict[str, Any]] = []
        gap_avg_qtys: list[tuple[int, Decimal]] = []
        for pid, item_tmpl, avg_qty in cohort_hot:
            if pid in own_products:
                continue
            gap_items.append(dict(item_tmpl))
            gap_avg_qtys.append((pid, avg_qty))
        blocked = cid in overdue
        names = ", ".join(g["name"] for g in ([] if blocked else gap_items[:3]))
        boxes: float | None = None
        if gap_items and not blocked:
            total_boxes = sum((q for _pid, q in gap_avg_qtys), Decimal("0"))
            boxes = float(total_boxes.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        gp: int | None = None
        if include_financial and cost_enabled and gap_items and not blocked:
            total_gp = sum(
                (q * unit_margin[pid] for pid, q in gap_avg_qtys),
                Decimal("0"),
            )
            gp = round_cents_decimal(total_gp)
        entry: dict[str, Any] = {
            "customer_id": cid,
            "customer_name": prof["name"],
            "category_group": group,
            "route_name": route,
            "area_key": route or "",
            "gap_products": [] if blocked else gap_items,
            "gap_product_names": names,
            "gap_boxes": boxes,
            "overdue_blocked": bool(blocked),
            "credit_guard_label": "有逾期欠款，暂缓强推" if blocked else None,
        }
        if include_financial:
            entry["gap_gp_cents"] = gp
        peer_gaps.append(entry)
        gap_by_cid[cid] = {
            "raw_items": gap_items,
            "blocked": blocked,
            "names": names,
            "boxes": boxes,
            "gp": gp,
        }

    # ---- 真假停购分诊 ----
    purchase_dates = _store_purchase_dates(session, tenant_id, as_of_date)

    def _order_metrics(
        entries: list[tuple[date, str | None]],
    ) -> tuple[int, int | None, str | None] | None:
        if not entries:
            return None
        dates = [e[0] for e in entries]
        median = _median_interval(dates)
        last_date, last_doc = entries[-1]
        days_since = (as_of_date - last_date).days
        return (days_since, median, last_doc)

    store_triage: list[dict[str, Any]] = []
    churn_cids: set[int] = set()
    for cid, entries in purchase_dates.items():
        if cid not in profiles:
            continue
        metrics = _order_metrics(entries)
        if metrics is None:
            continue
        days_since, median, last_doc = metrics
        if median is None or days_since <= median:
            continue
        grace, reason = evaluate_store_noise_grace(
            session,
            tenant_id,
            as_of_date=as_of_date,
            area_key=profiles[cid].get("route_name"),
            median_interval_days=median,
        )
        triage_kind = "muted_noise" if grace > 0 and days_since <= median + grace else "true_churn"
        churn_cids.add(cid)
        if triage_kind == "muted_noise":
            basis = f"平时每 {median} 天进货，已 {days_since} 天未下单（{reason}，宽限顺延）"
            action = "节庆/天气顺延，可暂缓上门"
        else:
            basis = f"平时每 {median} 天进货，已 {days_since} 天未下单"
            action = "建议上门排查断货原因"
        store_triage.append(
            {
                "customer_id": cid,
                "customer_name": profiles[cid]["name"],
                "store_name": profiles[cid]["name"],
                "area_key": profiles[cid].get("route_name") or "",
                "route_name": profiles[cid].get("route_name"),
                "last_order_date": entries[-1][0].isoformat(),
                "days_since_last": days_since,
                "median_interval_days": median,
                "grace_days": grace,
                "triage_kind": triage_kind,
                "noise_reason": reason if triage_kind == "muted_noise" else None,
                "noise_reason_label": reason if triage_kind == "muted_noise" else None,
                "overdue_blocked": cid in overdue,
                "basis_text": basis,
                "suggested_action": action,
                "latest_doc_no": last_doc,
            }
        )

    # ---- 同群缺口门店在分诊中补一条 peer_gap 行（未进入停购分诊的店） ----
    for cid, ginfo in gap_by_cid.items():
        if cid in churn_cids or cid not in profiles:
            continue
        raw_items = ginfo["raw_items"]
        if not raw_items:
            continue
        entries = purchase_dates.get(cid, [])
        metrics = _order_metrics(entries)
        days_since = metrics[0] if metrics else 0
        median = metrics[1] if metrics else None
        last_doc = metrics[2] if metrics else None
        if ginfo["blocked"]:
            basis_text = "存在逾期应收未结清，已暂缓新品强推"
            suggested_action = "先对账催收，逾期结清后再谈补货缺口"
        else:
            basis_text = (
                f"同片区同类型门店有 {len(raw_items)} 个热销品您家未进：{ginfo['names']}"
            )
            suggested_action = "建议上门推荐并当场确认补货意向"
        row: dict[str, Any] = {
            "customer_id": cid,
            "customer_name": profiles[cid]["name"],
            "store_name": profiles[cid]["name"],
            "area_key": profiles[cid].get("route_name") or "",
            "route_name": profiles[cid].get("route_name"),
            "triage_kind": "peer_gap",
            "days_since_last": days_since,
            "median_interval_days": median,
            "grace_days": 0,
            "overdue_blocked": ginfo["blocked"],
            "gap_product_names": ginfo["names"],
            "gap_boxes": ginfo["boxes"],
            "basis_text": basis_text,
            "suggested_action": suggested_action,
            "latest_doc_no": last_doc,
            "noise_reason_label": None,
        }
        if include_financial:
            row["gap_gp_cents"] = ginfo["gp"]
        store_triage.append(row)

    store_triage.sort(key=lambda t: (-(t.get("days_since_last") or 0), t["customer_id"]))

    result: dict[str, Any] = {
        "tenant_id": tenant_id,
        "as_of_date": as_of_date.isoformat(),
        "period": {
            "start": period_start.isoformat(),
            "end": period_end.isoformat(),
        },
        "cost_trust_tier": trust_tier,
        "quadrants": quadrants,
        "peer_gaps": peer_gaps,
        "store_triage": store_triage,
    }

    assert all(q["quadrant"] in QUADRANT_KINDS for q in quadrants)
    assert all(t["triage_kind"] in TRIAGE_KINDS for t in store_triage)

    leaks = contains_sensitive_keys(result, viewer.role)
    if leaks:
        raise RuntimeError(f"岗位敏感键泄露（{viewer.role}）: {leaks}")
    return result
