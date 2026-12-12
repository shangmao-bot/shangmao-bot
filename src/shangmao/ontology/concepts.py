"""L1 四组业务概念引擎（门店生命周期 / 铺货率与动销 SKU / 复购周期 / 库存健康）。

硬规则：
1. 全部查询在调用者传入的 rls_session 内执行；
2. disclosure 块必须在同一 rls_session 内计算，严禁切到 owner_session；
3. 门店生命周期与铺货率严格只统计 customer_role = 'terminal'（排除二批/总部/散客池）；
4. 复购周期历史有效单 < min_orders 时降级输出 insufficient_sample，绝不瞎猜；
5. 库存健康缺效期依据时标明「待核（缺效期依据）」。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from statistics import median
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.db.session import STAFF_ROLES
from shangmao.ontology.registry import load_core_ontology


def period_label(start: str, end: str) -> str:
    """取数不含止日，面向用户展示实际计入的首日和末日。"""
    last_day = (date.fromisoformat(end) - timedelta(days=1)).isoformat()
    if start == last_day:
        return last_day
    return f"{start} ~ {last_day}"


@dataclass(frozen=True)
class Disclosure:
    cutoff_at: str
    caliber_note: str
    quarantine_pending_rows: int | None = None
    quarantine_pending_amount_cents: int | None = None
    unbound_dimension_rows: int = 0
    missing_expiry_rows: int = 0
    note: str = ""


@dataclass
class ConceptResult:
    concept_key: str
    as_of_date: str
    params: dict[str, Any]
    summary: dict[str, Any]
    items: list[dict[str, Any]]
    disclosure: Disclosure


def _current_role(session: Session) -> str:
    return str(session.scalar(text("SELECT current_setting('app.role', true)")) or "")


def _get_concept_params(
    session: Session, tenant_id: str, concept_key: str, *, scope_filter: str = "ALL"
) -> dict[str, Any]:
    core = load_core_ontology()
    defaults = dict(core.concepts[concept_key].defaults)
    rows = session.execute(
        text(
            "SELECT param_key, param_value FROM ont_concept_params"
            " WHERE tenant_id = :t AND concept_key = :ck"
            "   AND scope_filter IN ('ALL', :sc)"
            " ORDER BY (CASE WHEN scope_filter = :sc THEN 1 ELSE 0 END)"
        ),
        {"t": tenant_id, "ck": concept_key, "sc": scope_filter},
    ).all()
    for k, v in rows:
        defaults[str(k)] = v
    return defaults


def _has_neg_inf_binding(session: Session, tenant_id: str, dim_key: str | None) -> bool:
    if not dim_key:
        return False
    hit = session.scalar(
        text(
            "SELECT 1 FROM ont_entity_dimension_bindings"
            " WHERE tenant_id = :t AND dim_key = :dk AND valid_from = '-infinity'::date"
            " LIMIT 1"
        ),
        {"t": tenant_id, "dk": dim_key},
    )
    return bool(hit)


def _same_session_disclosure(
    session: Session,
    tenant_id: str,
    *,
    caliber_note: str,
    dim_key: str | None = None,
    unbound_rows: int = 0,
    missing_expiry: int = 0,
) -> Disclosure:
    cutoff = session.scalar(
        text("SELECT MAX(data_cutoff_at)::text FROM sync_batches WHERE tenant_id = :t"),
        {"t": tenant_id},
    )
    role = _current_role(session)
    q_rows: int | None = None
    q_cents: int | None = None
    note_parts: list[str] = []
    if _has_neg_inf_binding(session, tenant_id, dim_key):
        caliber_note = f"{caliber_note} [维度归属：首次配置溯及历史]"
    if role in STAFF_ROLES or not role:
        row = session.execute(
            text(
                "SELECT COUNT(*), SUM(affected_amount_cents)"
                " FROM ingest_quarantine_rows WHERE tenant_id = :t AND status = 'pending'"
            ),
            {"t": tenant_id},
        ).one()
        q_rows = int(row[0] or 0)
        q_cents = 0 if q_rows == 0 else (int(row[1]) if row[1] is not None else None)
        if q_rows > 0:
            amt_txt = f"{q_cents / 100:.2f} 元" if q_cents is not None else "金额待核"
            note_parts.append(f"挂起区 {q_rows} 行（{amt_txt}）未计入")
    else:
        note_parts.append("全局挂起金额仅管理岗可见")
    if unbound_rows > 0:
        note_parts.append(f"未绑定维度记录 {unbound_rows} 条")
    if missing_expiry > 0:
        note_parts.append(f"缺效期依据快照 {missing_expiry} 条")
    return Disclosure(
        cutoff_at=str(cutoff or "暂无导入批次"),
        caliber_note=caliber_note,
        quarantine_pending_rows=q_rows,
        quarantine_pending_amount_cents=q_cents,
        unbound_dimension_rows=unbound_rows,
        missing_expiry_rows=missing_expiry,
        note="；".join(note_parts),
    )


def _visible_terminals(
    session: Session,
    tenant_id: str,
    as_of: date,
    *,
    dim_key: str | None = None,
    dim_node_code: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """返回可见的规范终端门店及未绑定该维度的门店数。"""
    rows = (
        session.execute(
            text(
                """
                SELECT v.canonical_key,
                       MIN(v.name) AS display_name,
                       ARRAY_AGG(v.customer_id ORDER BY v.customer_id) AS customer_ids
                FROM v_canonical_customers v
                WHERE v.tenant_id = :t
                  AND v.customer_role = 'terminal'
                  AND (
                      current_setting('app.role', true) IN ('boss','finance','ops','scm','admin')
                      OR COALESCE(current_setting('app.role', true), '') = ''
                      OR EXISTS (
                          SELECT 1 FROM std_assignments a
                          WHERE a.tenant_id = v.tenant_id
                            AND a.customer_id = v.customer_id
                            AND a.rep_user_id = current_setting('app.user_id', true)
                            AND a.valid_to IS NULL
                      )
                  )
                GROUP BY v.canonical_key
                ORDER BY v.canonical_key
                """
            ),
            {"t": tenant_id},
        )
        .mappings()
        .all()
    )
    terminals = [dict(r) for r in rows]
    if not dim_key:
        return terminals, 0

    bindings = session.execute(
        text(
            "SELECT b.entity_key, n.code, n.name"
            " FROM ont_entity_dimension_bindings b"
            " JOIN ont_dimension_nodes n ON n.tenant_id = b.tenant_id AND n.node_key = b.node_key"
            " WHERE b.tenant_id = :t AND b.entity_type = 'customer' AND b.dim_key = :dk"
            "   AND b.valid_from <= :d AND (b.valid_to IS NULL OR :d <= b.valid_to)"
        ),
        {"t": tenant_id, "dk": dim_key, "d": as_of},
    ).all()
    by_ckey: dict[str, tuple[str, str]] = {str(r[0]): (str(r[1]), str(r[2])) for r in bindings}
    filtered: list[dict[str, Any]] = []
    unbound = 0
    for item in terminals:
        ck = str(item["canonical_key"])
        hit = by_ckey.get(ck)
        if hit is None:
            unbound += 1
            continue
        item["dim_node_code"] = hit[0]
        item["dim_node_name"] = hit[1]
        if dim_node_code and hit[0] != dim_node_code:
            continue
        filtered.append(item)
    return filtered, unbound


def store_lifecycle(
    session: Session,
    tenant_id: str,
    as_of_date: str | date,
    *,
    dim_key: str | None = None,
    dim_node_code: str | None = None,
) -> ConceptResult:
    as_of = as_of_date if isinstance(as_of_date, date) else date.fromisoformat(str(as_of_date)[:10])
    params = _get_concept_params(session, tenant_id, "store_lifecycle")
    d_new = int(params.get("d_new", 30))
    d_active = int(params.get("d_active", 30))
    d_churn = int(params.get("d_churn", 90))

    terminals, unbound = _visible_terminals(
        session, tenant_id, as_of, dim_key=dim_key, dim_node_code=dim_node_code
    )

    order_stats = session.execute(
        text(
            """
            SELECT v.canonical_key,
                   MIN(o.business_date) AS first_date,
                   MAX(o.business_date) AS last_date,
                   (ARRAY_AGG(o.doc_no ORDER BY o.business_date DESC, o.order_id DESC))[1]
                     AS last_doc_no,
                   (ARRAY_AGG(o.route_name ORDER BY o.business_date DESC, o.order_id DESC)
                    FILTER (WHERE NULLIF(TRIM(COALESCE(o.route_name, '')), '') IS NOT NULL))[1]
                     AS latest_route_name,
                   COUNT(DISTINCT o.doc_no) AS order_cnt
            FROM std_sales_orders o
            JOIN v_canonical_customers v
              ON v.tenant_id = o.tenant_id
             AND v.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
            WHERE o.tenant_id = :t
              AND o.business_date <= :d
              AND o.order_status = 'confirmed'
              AND NOT o.is_reversal
              AND NOT EXISTS (
                  SELECT 1 FROM std_sales_orders rv
                   WHERE rv.tenant_id = o.tenant_id AND rv.is_reversal = TRUE
                     AND rv.order_status = 'confirmed'
                     AND rv.original_doc_id = o.order_id
                     AND rv.business_date <= :d
              )
              AND v.customer_role = 'terminal'
              AND EXISTS (
                  SELECT 1 FROM std_sales_order_lines l
                  WHERE l.order_id = o.order_id
                    AND NOT l.is_free_gift
              )
            GROUP BY v.canonical_key
            """
        ),
        {"t": tenant_id, "d": as_of},
    ).mappings().all()
    stat_map = {str(r["canonical_key"]): dict(r) for r in order_stats}

    counts = {"new": 0, "active": 0, "silent": 0, "churn_risk": 0, "never_ordered": 0}
    items: list[dict[str, Any]] = []
    for t_info in terminals:
        ck = str(t_info["canonical_key"])
        st = stat_map.get(ck)
        if st is None:
            status = "never_ordered"
            last_date = None
            last_doc = None
            days_since = None
            latest_route = None
            hist_order_cnt = 0
        else:
            first_d: date = st["first_date"]
            last_d: date = st["last_date"]
            last_date = last_d.isoformat()
            last_doc = str(st["last_doc_no"])
            days_since = (as_of - last_d).days
            raw_route = st.get("latest_route_name")
            latest_route = str(raw_route).strip() if raw_route else None
            hist_order_cnt = int(st.get("order_cnt") or 0)
            if (as_of - first_d).days <= d_new:
                status = "new"
            elif days_since <= d_active:
                status = "active"
            elif days_since <= d_churn:
                status = "silent"
            else:
                status = "churn_risk"
        counts[status] += 1
        items.append(
            {
                "canonical_key": ck,
                "customer_name": t_info["display_name"],
                "dim_node_name": t_info.get("dim_node_name") or latest_route,
                "status": status,
                "order_count": hist_order_cnt,
                "last_order_date": last_date,
                "last_doc_no": last_doc,
                "days_since_last": days_since,
            }
        )

    disc = _same_session_disclosure(
        session,
        tenant_id,
        caliber_note=(
            f"终端门店生命周期（新开≤{d_new}天 / 活跃≤{d_active}天 / 沉默≤{d_churn}天 / "
            f"流失>{d_churn}天；剔除二批/总部/散客/赠品）"
        ),
        dim_key=dim_key,
        unbound_rows=unbound,
    )
    return ConceptResult(
        concept_key="store_lifecycle",
        as_of_date=as_of.isoformat(),
        params={"d_new": d_new, "d_active": d_active, "d_churn": d_churn},
        summary={"total_terminals": len(terminals), **counts},
        items=items,
        disclosure=disc,
    )


def distribution_and_active_skus(
    session: Session,
    tenant_id: str,
    as_of_date: str | date,
    *,
    dim_key: str | None = None,
    dim_node_code: str | None = None,
    product_category: str | None = None,
    product_sku: str | None = None,
) -> ConceptResult:
    as_of = as_of_date if isinstance(as_of_date, date) else date.fromisoformat(str(as_of_date)[:10])
    params = _get_concept_params(session, tenant_id, "distribution_and_active_skus")
    win_days = int(params.get("window_days", 30))
    win_start = as_of - timedelta(days=win_days - 1)

    terminals, unbound = _visible_terminals(
        session, tenant_id, as_of, dim_key=dim_key, dim_node_code=dim_node_code
    )
    visible_keys = {str(t["canonical_key"]) for t in terminals}

    rows = session.execute(
        text(
            """
            SELECT v.canonical_key, p.sku
            FROM std_sales_orders o
            JOIN std_sales_order_lines l ON l.order_id = o.order_id
            JOIN std_products p ON p.product_id = l.product_id
            JOIN v_canonical_customers v
              ON v.tenant_id = o.tenant_id
             AND v.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
            WHERE o.tenant_id = :t
              AND o.business_date BETWEEN :ws AND :we
              AND o.order_status = 'confirmed'
              AND NOT o.is_reversal
              AND NOT EXISTS (
                  SELECT 1 FROM std_sales_orders rv
                   WHERE rv.tenant_id = o.tenant_id AND rv.is_reversal = TRUE
                     AND rv.order_status = 'confirmed'
                     AND rv.original_doc_id = o.order_id
                     AND rv.business_date <= :we
              )
              AND NOT l.is_free_gift
              AND v.customer_role = 'terminal'
              AND (CAST(:cat AS text) IS NULL OR p.base_category = CAST(:cat AS text))
              AND (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))
            """
        ),
        {"t": tenant_id, "ws": win_start, "we": as_of, "cat": product_category, "sku": product_sku},
    ).all()

    ordered_stores: set[str] = set()
    active_skus: set[str] = set()
    for ckey, sku in rows:
        if str(ckey) in visible_keys:
            ordered_stores.add(str(ckey))
            active_skus.add(str(sku))

    total_base = len(terminals)
    covered = len(ordered_stores)
    rate = round(covered / total_base, 4) if total_base > 0 else 0.0

    # 未按特定维度过滤时，为未铺货机会门店补齐线路/片区名称（优先本体维度绑定，次选历史订单线路）
    fallback_node_map: dict[str, str] = {}
    missing_node_keys = [
        str(t["canonical_key"])
        for t in terminals
        if str(t["canonical_key"]) not in ordered_stores and not t.get("dim_node_name")
    ]
    if missing_node_keys:
        dim_rows = session.execute(
            text(
                """
                SELECT DISTINCT ON (b.entity_key)
                       b.entity_key,
                       n.name
                FROM ont_entity_dimension_bindings b
                JOIN ont_dimension_nodes n
                  ON n.tenant_id = b.tenant_id AND n.node_key = b.node_key
                WHERE b.tenant_id = :t
                  AND b.entity_type = 'customer'
                  AND b.entity_key = ANY(CAST(:keys AS text[]))
                  AND b.valid_from <= :d
                  AND (b.valid_to IS NULL OR :d <= b.valid_to)
                ORDER BY b.entity_key,
                         CASE b.dim_key
                           WHEN 'route' THEN 0
                           WHEN 'sales_region' THEN 1
                           ELSE 2
                         END,
                         b.valid_from DESC
                """
            ),
            {"t": tenant_id, "keys": missing_node_keys, "d": as_of},
        ).all()
        for ek, nm in dim_rows:
            if nm:
                fallback_node_map[str(ek)] = str(nm)

        still_missing = [k for k in missing_node_keys if k not in fallback_node_map]
        if still_missing:
            route_rows = session.execute(
                text(
                    """
                    SELECT v.canonical_key,
                           (ARRAY_AGG(o.route_name ORDER BY o.business_date DESC, o.order_id DESC)
                            FILTER (
                              WHERE NULLIF(TRIM(COALESCE(o.route_name, '')), '') IS NOT NULL
                            ))[1] AS latest_route
                    FROM std_sales_orders o
                    JOIN v_canonical_customers v
                      ON v.tenant_id = o.tenant_id
                     AND v.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
                    WHERE o.tenant_id = :t
                      AND o.order_status = 'confirmed'
                      AND NOT o.is_reversal
                      AND o.business_date <= :d
                      AND v.canonical_key = ANY(CAST(:keys AS text[]))
                    GROUP BY v.canonical_key
                    """
                ),
                {"t": tenant_id, "keys": still_missing, "d": as_of},
            ).all()
            for ck, rt in route_rows:
                if rt:
                    fallback_node_map[str(ck)] = str(rt)

    uncovered_items = [
        {
            "canonical_key": t["canonical_key"],
            "customer_name": t["display_name"],
            "dim_node_name": t.get("dim_node_name")
            or fallback_node_map.get(str(t["canonical_key"])),
            "status": "uncovered_in_window",
        }
        for t in terminals
        if str(t["canonical_key"]) not in ordered_stores
    ]

    disc = _same_session_disclosure(
        session,
        tenant_id,
        caliber_note=f"近 {win_days} 天终端铺货率与动销 SKU（分子分母均只计终端门店）",
        dim_key=dim_key,
        unbound_rows=unbound,
    )
    return ConceptResult(
        concept_key="distribution_and_active_skus",
        as_of_date=as_of.isoformat(),
        params={
            "window_days": win_days,
            "product_category": product_category,
            "product_sku": product_sku,
        },
        summary={
            "terminal_base_count": total_base,
            "ordered_terminal_count": covered,
            "distribution_rate": rate,
            "active_sku_count": len(active_skus),
        },
        items=uncovered_items,
        disclosure=disc,
    )


def reorder_cycle_alerts(
    session: Session,
    tenant_id: str,
    as_of_date: str | date,
    *,
    dim_key: str | None = None,
    dim_node_code: str | None = None,
) -> ConceptResult:
    as_of = as_of_date if isinstance(as_of_date, date) else date.fromisoformat(str(as_of_date)[:10])
    params = _get_concept_params(session, tenant_id, "reorder_cycle_alerts")
    min_orders = int(params.get("min_orders", 4))
    mult = float(params.get("overdue_multiplier", 1.5))

    terminals, unbound = _visible_terminals(
        session, tenant_id, as_of, dim_key=dim_key, dim_node_code=dim_node_code
    )
    terminal_names = {str(t["canonical_key"]): str(t["display_name"]) for t in terminals}

    rows = session.execute(
        text(
            """
            WITH pair_dates AS (
                SELECT COALESCE(o.delivery_store_id, o.billing_customer_id) AS cid,
                       l.product_id,
                       array_agg(DISTINCT o.business_date ORDER BY o.business_date) AS bdates
                FROM std_sales_orders o
                JOIN std_sales_order_lines l
                  ON l.order_id = o.order_id
                WHERE o.tenant_id = :t
                  AND o.business_date <= :d
                  AND o.order_status = 'confirmed'
                  AND NOT o.is_reversal
                  AND NOT EXISTS (
                      SELECT 1 FROM std_sales_orders rv
                       WHERE rv.tenant_id = o.tenant_id AND rv.is_reversal = TRUE
                         AND rv.order_status = 'confirmed'
                         AND rv.original_doc_id = o.order_id
                         AND rv.business_date <= :d
                  )
                  AND NOT l.is_free_gift
                GROUP BY 1, 2
            )
            SELECT v.canonical_key, p.sku, p.name AS product_name, pd.bdates
            FROM pair_dates pd
            JOIN v_canonical_customers v
              ON v.tenant_id = :t AND v.customer_id = pd.cid
            JOIN std_products p
              ON p.product_id = pd.product_id
            WHERE v.customer_role = 'terminal'
            """
        ),
        {"t": tenant_id, "d": as_of},
    ).all()

    grouped: dict[tuple[str, str, str], set[date]] = {}
    for ckey, sku, pname, bdates in rows:
        ck_s = str(ckey)
        if ck_s not in terminal_names:
            continue
        grouped.setdefault((ck_s, str(sku), str(pname)), set()).update(bdates or ())

    items: list[dict[str, Any]] = []
    counts = {"overdue": 0, "normal": 0, "insufficient_sample": 0}
    for (ckey, sku, pname), date_set in sorted(grouped.items()):
        dates = sorted(date_set)
        if len(dates) < min_orders:
            counts["insufficient_sample"] += 1
            items.append(
                {
                    "canonical_key": ckey,
                    "customer_name": terminal_names[ckey],
                    "sku": sku,
                    "product_name": pname,
                    "order_count": len(dates),
                    "status": "insufficient_sample",
                    "median_cycle_days": None,
                    "days_since_last": (as_of - dates[-1]).days,
                }
            )
            continue
        gaps = [(dates[i] - dates[i - 1]).days for i in range(1, len(dates))]
        med = float(median(gaps))
        days_since = (as_of - dates[-1]).days
        status = "overdue" if med > 0 and days_since > med * mult else "normal"
        counts[status] += 1
        items.append(
            {
                "canonical_key": ckey,
                "customer_name": terminal_names[ckey],
                "sku": sku,
                "product_name": pname,
                "order_count": len(dates),
                "status": status,
                "median_cycle_days": med,
                "days_since_last": days_since,
            }
        )

    disc = _same_session_disclosure(
        session,
        tenant_id,
        caliber_note=(
            f"复购周期监测（最小样本 {min_orders} 单，超 {mult} 倍中位间隔标超期；"
            "样本不足强制降级不猜周期）"
        ),
        dim_key=dim_key,
        unbound_rows=unbound,
    )
    return ConceptResult(
        concept_key="reorder_cycle_alerts",
        as_of_date=as_of.isoformat(),
        params={"min_orders": min_orders, "overdue_multiplier": mult},
        summary=counts,
        items=items,
        disclosure=disc,
    )


def stock_health_alerts(
    session: Session,
    tenant_id: str,
    as_of_date: str | date,
    *,
    dim_key: str | None = None,
    dim_node_code: str | None = None,
) -> ConceptResult:
    as_of = as_of_date if isinstance(as_of_date, date) else date.fromisoformat(str(as_of_date)[:10])
    params = _get_concept_params(session, tenant_id, "stock_health_alerts")
    avg_win = int(params.get("avg_window_days", 30))
    stockout_days = float(params.get("stockout_days", 7))
    overstock_days = float(params.get("overstock_days", 60))
    near_exp_days = int(params.get("near_expiry_days", 30))
    win_start = as_of - timedelta(days=avg_win - 1)

    snaps = (
        session.execute(
            text(
                """
                WITH latest AS (
                    SELECT DISTINCT ON (s.warehouse_id, s.product_id)
                           s.warehouse_id, s.product_id, s.snapshot_date,
                           s.on_hand, s.available, s.expiry_date
                    FROM std_inventory_snapshots s
                    WHERE s.tenant_id = :t AND s.snapshot_date <= :d
                    ORDER BY s.warehouse_id, s.product_id, s.snapshot_date DESC
                )
                SELECT w.name AS warehouse_name, p.sku, p.name AS product_name,
                       p.base_category,
                       l.snapshot_date, l.on_hand, l.available, l.expiry_date
                FROM latest l
                JOIN std_warehouses w ON w.warehouse_id = l.warehouse_id
                JOIN std_products p ON p.product_id = l.product_id
                WHERE w.is_sellable
                ORDER BY p.sku, w.name
                """
            ),
            {"t": tenant_id, "d": as_of},
        )
        .mappings()
        .all()
    )

    sales_rows = session.execute(
        text(
            """
            SELECT p.sku,
                   COALESCE(
                       SUM((CASE WHEN o.is_reversal THEN -1 ELSE 1 END) * l.base_qty), 0
                   ) AS net_qty
            FROM std_sales_orders o
            JOIN std_sales_order_lines l ON l.order_id = o.order_id
            JOIN std_products p ON p.product_id = l.product_id
            WHERE o.tenant_id = :t
              AND o.business_date BETWEEN :ws AND :we
              AND NOT l.is_free_gift
            GROUP BY p.sku
            """
        ),
        {"t": tenant_id, "ws": win_start, "we": as_of},
    ).all()
    daily_map: dict[str, Decimal] = {
        str(r[0]): max(Decimal(0), Decimal(str(r[1])) / Decimal(avg_win)) for r in sales_rows
    }

    items: list[dict[str, Any]] = []
    counts = {
        "stockout_risk": 0,
        "overstock_risk": 0,
        "near_expiry": 0,
        "expired_dead_stock": 0,
        "healthy": 0,
        "no_sales": 0,
        "pending_available": 0,
    }
    missing_expiry = 0
    for snap in snaps:
        sku = str(snap["sku"])
        raw_avail = snap["available"]
        avail: Decimal | None = Decimal(str(raw_avail)) if raw_avail is not None else None
        daily = daily_map.get(sku, Decimal(0))
        dos: float | None = (
            float(avail / daily) if (avail is not None and daily > 0) else None
        )
        exp = snap["expiry_date"]
        is_expired = False
        is_near_expiry = False
        days_to_expiry: int | None = None
        if exp is None:
            missing_expiry += 1
            expiry_status = "待核（缺效期依据）"
        else:
            rem = (exp - as_of).days
            days_to_expiry = rem
            if rem < 0:
                is_expired = True
                expiry_status = f"已过期 {abs(rem)} 天（待核销）"
            elif rem <= near_exp_days:
                is_near_expiry = True
                expiry_status = f"临期（剩余 {rem} 天）"
            else:
                expiry_status = f"正常（剩余 {rem} 天）"

        if is_expired:
            risk = "expired_dead_stock"
        elif avail is None:
            risk = "pending_available"
        elif dos is None:
            risk = "no_sales"
        elif dos < stockout_days:
            risk = "stockout_risk"
        elif dos > overstock_days:
            risk = "overstock_risk"
        else:
            risk = "healthy"
        counts[risk] += 1
        if is_near_expiry:
            counts["near_expiry"] += 1

        items.append(
            {
                "warehouse_name": str(snap["warehouse_name"]),
                "sku": sku,
                "product_name": str(snap["product_name"]),
                "base_category": (
                    str(snap["base_category"]) if snap["base_category"] is not None else None
                ),
                "on_hand": str(snap["on_hand"]) if snap["on_hand"] is not None else None,
                "available": str(avail) if avail is not None else None,
                "daily_avg_base_qty": f"{daily:.2f}",
                "days_of_supply": round(dos, 1) if dos is not None else None,
                "stock_status": risk,
                "expiry_status": expiry_status,
                "expiry_date": exp.isoformat() if exp is not None else None,
                "days_to_expiry": days_to_expiry,
                "is_expired": is_expired,
            }
        )

    _ = (dim_key, dim_node_code)
    disc = _same_session_disclosure(
        session,
        tenant_id,
        caliber_note=(
            f"库存健康（最新快照可售量 ÷ 近 {avg_win} 天日均销量；"
            f"缺货<{stockout_days}天，积压>{overstock_days}天）"
        ),
        missing_expiry=missing_expiry,
    )
    return ConceptResult(
        concept_key="stock_health_alerts",
        as_of_date=as_of.isoformat(),
        params={
            "avg_window_days": avg_win,
            "stockout_days": stockout_days,
            "overstock_days": overstock_days,
            "near_expiry_days": near_exp_days,
        },
        summary=counts,
        items=items,
        disclosure=disc,
    )


def dead_lot_applies_as_of(
    payload: Any,
    cutoff_date: Any,
    as_of_str: str | None,
    *,
    has_snap_as_of: bool,
) -> bool:
    """判断拉卡拉死货批次条目在指定截止日 as_of_str 下是否已成立，隔离历史空期串扰。"""
    if not isinstance(payload, dict):
        return False
    if not as_of_str:
        return True
    exp_raw = str(payload.get("expiry_date") or "").strip()[:10]
    if len(exp_raw) == 10 and exp_raw[:4].isdigit() and exp_raw[4] == "-":
        return exp_raw < as_of_str
    if has_snap_as_of:
        return True
    if cutoff_date is not None:
        cutoff_iso = (
            cutoff_date.isoformat()
            if hasattr(cutoff_date, "isoformat")
            else str(cutoff_date)[:10]
        )
        return cutoff_iso <= as_of_str
    return False
