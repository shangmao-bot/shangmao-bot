"""手机端「一店三卡」+ 进店开口话术 + 28 天实单兜底 + 防瞎点消音锁。

对外导出：
- `query_store_visit_three_cards(...)`：整店多品同步断单归并为 1 张整店停购排查卡，
  每家门店首屏最多 3 张卡（`store_churn` / `peer_gap` / `routine_replenish`），
  每卡配大白话 `basis_text` 与一句进店 `opening_pitch` 与 5 个分级核验选项；
- `submit_visit_card_feedback(...)`：落 `distill_visit_card_feedbacks` 独立反馈表；
- `compute_rep_anti_gaming_summary(...)`：管理端防「秒点余货还多」消音反作弊摘要。

本模块自包含、只读 `smb_sales` 可访问的销售/客户/归属表（不触碰退货行与成本列），
业务员载荷物理零成本、零毛利、零返利、零账龄明细，返回前强制
`assert not contains_sensitive_sales_keys(payload)`。
"""

from __future__ import annotations

import statistics
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.auth.viewer import (
    COST_VISIBLE_ROLES,
    ViewerContext,
    contains_sensitive_sales_keys,
)
from shangmao.distill.calendar_noise import evaluate_store_noise_grace
from shangmao.distill.contracts import FEEDBACK_CODES
from shangmao.distill.quadrant_and_gaps import compute_recommendation_exclusions

CARD_KINDS = ("store_churn", "peer_gap", "routine_replenish")

_FEEDBACK_OPTIONS: tuple[dict[str, str], ...] = (
    {"code": "restock_now", "label": "当场要补"},
    {"code": "stock_plenty", "label": "余货还多"},
    {"code": "bought_elsewhere", "label": "从别处进"},
    {"code": "switched_sku", "label": "换品了"},
    {"code": "skip_today", "label": "先跳过"},
)

_RECENT_WINDOW_DAYS = 90
_IMPLICIT_VERIFY_DAYS = 28
_ANTI_GAMING_LOOKBACK_DAYS = 14
_ANTI_GAMING_MIN_COUNT = 3
_ANTI_GAMING_SUPPRESS_RATIO = Decimal("0.6")
_FALSIFY_WINDOW_DAYS = 7
_PEER_COVERAGE_FLOOR_PCT = 60.0
_PEER_REPURCHASE_FLOOR_PCT = 40.0
_ROUTINE_MIN_PURCHASE_DAYS = 2
_PEER_MIN_SAMPLE = 2
_PURCHASE_HISTORY_DAYS = 366

_SUPPRESS_CODES = ("stock_plenty", "skip_today")


def _feedback_options() -> list[dict[str, str]]:
    return [dict(o) for o in _FEEDBACK_OPTIONS]


def _table_exists(session: Session, table_name: str) -> bool:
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


def _median_interval(dates: list[date]) -> int | None:
    if len(dates) < 2:
        return None
    gaps = [(dates[i + 1] - dates[i]).days for i in range(len(dates) - 1)]
    return max(round(statistics.median(gaps)), 1)


def _scoped_stores(
    session: Session,
    tenant_id: str,
    as_of_date: date,
    customer_id: int | None,
    rep_filter: str | None,
) -> dict[int, str]:
    sql = (
        "SELECT c.customer_id, c.name FROM std_customers c"
        " WHERE c.tenant_id = :t AND c.customer_role = 'terminal'"
    )
    params: dict[str, Any] = {"t": tenant_id}
    if customer_id is not None:
        sql += " AND c.customer_id = :cid"
        params["cid"] = customer_id
    elif rep_filter:
        sql += (
            " AND EXISTS ("
            "   SELECT 1 FROM std_assignments a"
            "   WHERE a.tenant_id = :t AND a.customer_id = c.customer_id"
            "     AND a.rep_user_id = :rep"
            "     AND a.assignment_source IN ('erp_master', 'admin_grant')"
            "     AND a.valid_from <= :asof"
            "     AND (a.valid_to IS NULL OR a.valid_to >= :asof)"
            " )"
        )
        params["rep"] = rep_filter
        params["asof"] = as_of_date
    rows = session.execute(text(sql), params).mappings().all()
    return {int(r["customer_id"]): r["name"] for r in rows}


def _store_route_and_group(
    session: Session, tenant_id: str, has_erp_category: bool
) -> dict[int, dict[str, str | None]]:
    if has_erp_category:
        cat = (
            "CASE WHEN c.erp_category_raw ILIKE '%烟%' THEN '烟酒店'"
            " WHEN btrim(COALESCE(c.erp_category_raw, '')) <> ''"
            " THEN btrim(c.erp_category_raw)"
            " ELSE '综合终端' END"
        )
    else:
        cat = "'综合终端'"
    rows = (
        session.execute(
            text(
                "SELECT c.customer_id,"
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
    return {
        int(r["customer_id"]): {
            "route_name": r["route_name"],
            "category_group": r["category_group"],
        }
        for r in rows
    }


def _store_recent(
    session: Session, tenant_id: str, as_of_date: date
) -> dict[int, dict[int, tuple[date, int]]]:
    since = as_of_date - timedelta(days=_RECENT_WINDOW_DAYS)
    rows = (
        session.execute(
            text(
                "SELECT o.billing_customer_id AS customer_id, l.product_id,"
                " MAX(o.business_date) AS last_date,"
                " COUNT(DISTINCT o.business_date) AS purchase_days"
                " FROM std_sales_orders o"
                " JOIN std_sales_order_lines l ON l.order_id = o.order_id"
                " JOIN std_customers c ON c.customer_id = o.billing_customer_id"
                " WHERE o.tenant_id = :t AND o.order_status = 'confirmed'"
                "   AND NOT o.is_reversal"
                "   AND c.customer_role = 'terminal' AND NOT l.is_free_gift"
                "   AND o.business_date >= :since AND o.business_date <= :asof"
                " GROUP BY o.billing_customer_id, l.product_id"
            ),
            {"t": tenant_id, "since": since, "asof": as_of_date},
        )
        .mappings()
        .all()
    )
    out: dict[int, dict[int, tuple[date, int]]] = {}
    for r in rows:
        out.setdefault(int(r["customer_id"]), {})[int(r["product_id"])] = (
            r["last_date"],
            int(r["purchase_days"]),
        )
    return out


def _store_purchase_dates(
    session: Session, tenant_id: str, as_of_date: date
) -> dict[int, list[date]]:
    since = as_of_date - timedelta(days=_PURCHASE_HISTORY_DAYS)
    rows = (
        session.execute(
            text(
                "SELECT o.billing_customer_id AS customer_id, o.business_date"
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
    out: dict[int, list[date]] = {}
    for r in rows:
        out.setdefault(int(r["customer_id"]), []).append(r["business_date"])
    return out


def _product_names(session: Session, tenant_id: str) -> dict[int, str]:
    rows = (
        session.execute(
            text("SELECT product_id, name FROM std_products WHERE tenant_id = :t"),
            {"t": tenant_id},
        )
        .mappings()
        .all()
    )
    return {int(r["product_id"]): r["name"] for r in rows}


def query_store_visit_three_cards(
    session: Session,
    viewer: ViewerContext,
    *,
    as_of_date: date,
    customer_id: int | None = None,
    rep_filter: str | None = None,
    excluded_product_ids: frozenset[int] | None = None,
    blocked_customer_ids: frozenset[int] | None = None,
) -> dict[str, Any]:
    """生成一店三卡（整店停购/同商圈缺口/常购顺手核实），每店最多 3 张。

    当未显式传入禁推锁集且当前岗位为成本可见岗（boss/finance/admin）时，自动在同一
    会话内计算 `compute_recommendation_exclusions` 打通亏损/缺成本/高退货/逾期硬锁；
    当岗位非成本可见（如 sales）且未传入锁集时 fail-closed，不生成 `peer_gap` 卡。
    """
    tenant_id = viewer.tenant_id
    stores = _scoped_stores(session, tenant_id, as_of_date, customer_id, rep_filter)
    recent = _store_recent(session, tenant_id, as_of_date)
    route_group = _store_route_and_group(
        session, tenant_id, _has_column(session, "std_customers", "erp_category_raw")
    )
    purchase_dates = _store_purchase_dates(session, tenant_id, as_of_date)
    pid_name = _product_names(session, tenant_id)

    _excluded: frozenset[int] | None = excluded_product_ids
    _blocked: frozenset[int] = blocked_customer_ids or frozenset()
    if _excluded is None and viewer.role in COST_VISIBLE_ROLES:
        _excluded, _blocked = compute_recommendation_exclusions(
            session,
            tenant_id,
            period_start=as_of_date - timedelta(days=_RECENT_WINDOW_DAYS),
            period_end=as_of_date,
            as_of_date=as_of_date,
        )
    peer_gap_allowed = _excluded is not None
    excluded_set: frozenset[int] = _excluded if _excluded is not None else frozenset()

    verify_cutoff = as_of_date - timedelta(days=_IMPLICIT_VERIFY_DAYS)

    cards: list[dict[str, Any]] = []
    for cid, cname in stores.items():
        store_cards: list[dict[str, Any]] = []
        store_recent = recent.get(cid, {})
        implicit_verified = any(
            last_date >= verify_cutoff for last_date, _ in store_recent.values()
        )

        # 1) 整店停购排查卡（多品同步断单归并为 1 张）
        dates = purchase_dates.get(cid, [])
        median = _median_interval(dates)
        if median is not None:
            days_since = (as_of_date - dates[-1]).days
            if days_since > median:
                grace, _reason = evaluate_store_noise_grace(
                    session,
                    tenant_id,
                    as_of_date=as_of_date,
                    area_key=route_group.get(cid, {}).get("route_name"),
                    median_interval_days=median,
                )
                true_churn = not (grace > 0 and days_since <= median + grace)
                if true_churn and not implicit_verified:
                    store_cards.append(
                        {
                            "card_kind": "store_churn",
                            "customer_id": cid,
                            "customer_name": cname,
                            "store_name": cname,
                            "product_id": None,
                            "product_ids": None,
                            "title": "这家店好久没进货了，去问问原因",
                            "tier_label": "高优先级",
                            "basis_text": (
                                f"按您家平时每 {median} 天进一次货算，"
                                f"这次已经 {days_since} 天没下单了。"
                            ),
                            "opening_pitch": (
                                "老板，最近忙啥呢？看您好一阵没下单了，是遇到啥难处吗？"
                            ),
                            "feedback_options": _feedback_options(),
                            "implicit_verified_28d": implicit_verified,
                        }
                    )

        # 2) 同商圈缺口卡（同片区 × 同业态 Leave-One-Out 覆盖）
        if peer_gap_allowed and cid not in _blocked:
            info = route_group.get(cid, {})
            route = info.get("route_name")
            group = info.get("category_group")
            own_products = set(store_recent.keys())
            if route:
                peers = [
                    p
                    for p, gi in route_group.items()
                    if p != cid
                    and gi.get("route_name") == route
                    and gi.get("category_group") == group
                ]
                if len(peers) >= _PEER_MIN_SAMPLE:
                    candidates: list[dict[str, Any]] = []
                    for pid, pname in pid_name.items():
                        if pid in own_products or pid in excluded_set:
                            continue
                        bought = sum(1 for p in peers if pid in recent.get(p, {}))
                        if bought == 0:
                            continue
                        repurchased = sum(
                            1
                            for p in peers
                            if recent.get(p, {}).get(pid, (date.min, 0))[1] >= 2
                        )
                        coverage = bought * 100.0 / len(peers)
                        if coverage < _PEER_COVERAGE_FLOOR_PCT:
                            continue
                        candidates.append(
                            {
                                "product_id": pid,
                                "name": pname,
                                "peer_coverage_pct": round(coverage, 1),
                                "peer_repurchase_pct": round(
                                    repurchased * 100.0 / bought, 1
                                ),
                            }
                        )
                    candidates.sort(
                        key=lambda g: (-g["peer_coverage_pct"], -g["peer_repurchase_pct"])
                    )
                    if candidates:
                        top = candidates[0]
                        if top["peer_repurchase_pct"] >= _PEER_REPURCHASE_FLOOR_PCT:
                            basis = (
                                f"同片区同类型店里有 {top['peer_coverage_pct']:.0f}% 都在进"
                                f" {top['name']}，回头客也多。"
                            )
                        else:
                            basis = (
                                f"同片区同类型 {len(peers)} 家店里有"
                                f" {top['peer_coverage_pct']:.0f}% 都在进 {top['name']}。"
                            )
                        store_cards.append(
                            {
                                "card_kind": "peer_gap",
                                "customer_id": cid,
                                "customer_name": cname,
                                "store_name": cname,
                                "product_ids": [c["product_id"] for c in candidates[:3]],
                                "product_id": candidates[0]["product_id"],
                                "title": f"同片区的店都在卖 {top['name']}，您家近90天没进",
                                "tier_label": "中优先级",
                                "basis_text": basis,
                                "opening_pitch": (
                                    f"老板，旁边几家店最近 {top['name']} 卖得挺好，"
                                    "要不要给您也放两箱试试？"
                                ),
                                "feedback_options": _feedback_options(),
                                "implicit_verified_28d": implicit_verified,
                            }
                        )

        # 3) 常购顺手核实卡
        if peer_gap_allowed and len(store_cards) < 3:
            routine_candidates = [
                (pid, last_date, days)
                for pid, (last_date, days) in store_recent.items()
                if days >= _ROUTINE_MIN_PURCHASE_DAYS
                and last_date < verify_cutoff
                and pid not in excluded_set
            ]
            routine_candidates.sort(key=lambda x: (-x[2], x[1]))
            if routine_candidates:
                pid = routine_candidates[0][0]
                pname = pid_name.get(pid, "常购老品")
                store_cards.append(
                    {
                        "card_kind": "routine_replenish",
                        "customer_id": cid,
                        "customer_name": cname,
                        "store_name": cname,
                        "product_ids": [pid],
                        "product_id": pid,
                        "title": f"常买的老品 {pname}，顺手补个货",
                        "tier_label": "常规",
                        "basis_text": (
                            f"您家之前常进 {pname}，最近 {_IMPLICIT_VERIFY_DAYS} 天没补了。"
                        ),
                        "opening_pitch": (
                            f"老板，您常拿的 {pname} 是不是快见底了？今天顺路给您带上？"
                        ),
                        "feedback_options": _feedback_options(),
                        "implicit_verified_28d": implicit_verified,
                    }
                )

        cards.extend(store_cards[:3])

    payload: dict[str, Any] = {
        "as_of_date": as_of_date.isoformat(),
        "cards": cards,
    }
    leaks = contains_sensitive_sales_keys(payload)
    assert not leaks, f"业务员载荷含敏感键: {leaks}"
    return payload


def submit_visit_card_feedback(
    session: Session,
    viewer: ViewerContext,
    *,
    customer_id: int,
    product_id: int | None,
    card_kind: str,
    feedback_code: str,
    as_of_date: date,
    note: str = "",
) -> dict[str, Any]:
    """落一张业务员核验反馈到独立反馈表，供防瞎点反作弊与 28 天闭环使用。"""
    if card_kind not in CARD_KINDS:
        raise ValueError(f"未知卡类型: {card_kind!r}")
    if feedback_code not in FEEDBACK_CODES:
        raise ValueError(f"未知核验选项: {feedback_code!r}")

    tid = viewer.tenant_id
    # 跨租户 ID 注入校验（同一 session 内，统一 403/404，零存在性探测泄露）
    if viewer.role == "sales":
        owns = session.scalar(
            text(
                "SELECT 1 FROM std_assignments a"
                " WHERE a.tenant_id = :t AND a.customer_id = :cid"
                "   AND a.rep_user_id = :rep"
                "   AND a.assignment_source IN ('erp_master', 'admin_grant')"
                "   AND a.valid_from <= :asof"
                "   AND (a.valid_to IS NULL OR a.valid_to >= :asof)"
                " LIMIT 1"
            ),
            {"t": tid, "cid": customer_id, "rep": viewer.user_id, "asof": as_of_date},
        )
        if not owns:
            raise PermissionError("该门店不在你的管辖范围内")
    else:
        cust_exists = session.scalar(
            text(
                "SELECT 1 FROM std_customers"
                " WHERE tenant_id = :t AND customer_id = :cid LIMIT 1"
            ),
            {"t": tid, "cid": customer_id},
        )
        if not cust_exists:
            raise LookupError("未找到对应门店")
    if product_id is not None:
        prod_exists = session.scalar(
            text(
                "SELECT 1 FROM std_products"
                " WHERE tenant_id = :t AND product_id = :pid LIMIT 1"
            ),
            {"t": tid, "pid": product_id},
        )
        if not prod_exists:
            raise LookupError("未找到对应商品")

    expires_at = datetime.combine(as_of_date, time(0, 0)) + timedelta(
        days=_IMPLICIT_VERIFY_DAYS
    )
    feedback_id = session.scalar(
        text(
            "INSERT INTO distill_visit_card_feedbacks"
            " (tenant_id, customer_id, product_id, card_kind, rep_user_id,"
            "  feedback_code, note, business_date, expires_at)"
            " VALUES (:t, :cid, :pid, :kind, :rep, :code, :note, :bd, :exp)"
            " RETURNING feedback_id"
        ),
        {
            "t": tid,
            "cid": customer_id,
            "pid": product_id,
            "kind": card_kind,
            "rep": viewer.user_id,
            "code": feedback_code,
            "note": note[:200],
            "bd": as_of_date,
            "exp": expires_at,
        },
    )
    return {
        "status": "accepted",
        "feedback_id": int(feedback_id),
        "customer_id": customer_id,
        "card_kind": card_kind,
        "feedback_code": feedback_code,
        "business_date": as_of_date.isoformat(),
    }


def compute_rep_anti_gaming_summary(
    session: Session, tenant_id: str, *, as_of_date: date
) -> list[dict[str, Any]]:
    """管理端防瞎点消音摘要：当日 `>=3` 次且消音占比 `>=60%`，或近 14 天点完
    `stock_plenty` 后 7 天内该门店出现已确认付费销售单（证伪消音）→ 标记降权。"""
    if not _table_exists(session, "distill_visit_card_feedbacks"):
        return []

    since = as_of_date - timedelta(days=_ANTI_GAMING_LOOKBACK_DAYS)
    feedback_rows = (
        session.execute(
            text(
                "SELECT feedback_id, rep_user_id, customer_id, card_kind,"
                "       feedback_code, business_date"
                " FROM distill_visit_card_feedbacks"
                " WHERE tenant_id = :t AND business_date >= :since AND business_date <= :asof"
            ),
            {"t": tenant_id, "since": since, "asof": as_of_date},
        )
        .mappings()
        .all()
    )

    falsified_reps = {
        r["rep_user_id"]
        for r in session.execute(
            text(
                "SELECT DISTINCT f.rep_user_id FROM distill_visit_card_feedbacks f"
                " WHERE f.tenant_id = :t AND f.feedback_code = 'stock_plenty'"
                "   AND f.business_date >= :since AND f.business_date <= :asof"
                "   AND EXISTS ("
                "       SELECT 1 FROM std_sales_orders o"
                "       WHERE o.tenant_id = f.tenant_id"
                "         AND o.billing_customer_id = f.customer_id"
                "         AND o.order_status = 'confirmed'"
                "         AND NOT o.is_reversal"
                "         AND o.business_date > f.business_date"
                f"         AND o.business_date <= f.business_date + {_FALSIFY_WINDOW_DAYS}"
                "         AND EXISTS ("
                "           SELECT 1 FROM std_sales_order_lines l"
                "           WHERE l.tenant_id = o.tenant_id AND l.order_id = o.order_id"
                "             AND NOT l.is_free_gift"
                "             AND l.trade_qty * l.trade_unit_price_cents > 0"
                "         )"
                "   )"
            ),
            {"t": tenant_id, "since": since, "asof": as_of_date},
        )
        .mappings()
        .all()
    }

    # 幂等去重：按 (rep_user_id, customer_id, card_kind, business_date) 取最新一条反馈
    latest: dict[tuple[Any, ...], dict[str, Any]] = {}
    for r in feedback_rows:
        key = (r["rep_user_id"], r["customer_id"], r["card_kind"], r["business_date"])
        if key not in latest or r["feedback_id"] > latest[key]["feedback_id"]:
            latest[key] = dict(r)

    by_rep: dict[str, dict[str, Any]] = {}
    for row in latest.values():
        rep = row["rep_user_id"]
        bucket = by_rep.setdefault(
            rep,
            {
                "rep_user_id": rep,
                "day_count": 0,
                "suppress_count": 0,
                "falsified": rep in falsified_reps,
            },
        )
        if row["business_date"] == as_of_date:
            bucket["day_count"] += 1
            if row["feedback_code"] in _SUPPRESS_CODES:
                bucket["suppress_count"] += 1

    summary: list[dict[str, Any]] = []
    for bucket in by_rep.values():
        day_count = bucket["day_count"]
        suppress_count = bucket["suppress_count"]
        ratio = (
            (Decimal(suppress_count) / Decimal(day_count)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            if day_count > 0
            else Decimal("0")
        )
        falsified = bool(bucket["falsified"])
        downgraded = falsified or (
            day_count >= _ANTI_GAMING_MIN_COUNT and ratio >= _ANTI_GAMING_SUPPRESS_RATIO
        )
        summary.append(
            {
                "rep_user_id": bucket["rep_user_id"],
                "business_date": as_of_date.isoformat(),
                # 契约键（对齐 shangmao.distill.contracts.RepAntiGamingSummary）
                "total_feedback_count": day_count,
                "muted_feedback_count": suppress_count,
                "muted_feedback_ratio": float(ratio),
                "contradicted_stock_plenty_count": int(falsified),
                "anti_gaming_downgraded": downgraded,
                # 既有键（保持全部既有单测兼容）
                "day_count": day_count,
                "suppress_count": suppress_count,
                "suppress_ratio": float(ratio),
                "falsified": falsified,
            }
        )
    summary.sort(key=lambda s: (-int(s["anti_gaming_downgraded"]), s["rep_user_id"]))
    return summary
