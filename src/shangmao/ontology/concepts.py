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
                       ARRAY_AGG(v.customer_id ORDER BY v.customer_id) AS customer_ids,
                       ARRAY_AGG(DISTINCT v.natural_key ORDER BY v.natural_key)
                           AS natural_keys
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
        natural_keys = [str(x) for x in (item.pop("natural_keys", None) or [])]
        hit = by_ckey.get(ck)
        if hit is None:
            for nk in natural_keys:
                hit = by_ckey.get(nk)
                if hit is not None:
                    break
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

    order_stats = (
        session.execute(
            text(
                """
            WITH rev_order AS (
                SELECT rv.original_doc_id AS order_id,
                       BOOL_OR(rl.line_id IS NULL) AS has_header_rev,
                       COALESCE(
                           SUM(CASE WHEN rl.line_id IS NOT NULL AND NOT rl.is_free_gift
                                    THEN rl.base_qty ELSE 0 END),
                           0
                       ) AS rev_qty
                FROM std_sales_orders rv
                LEFT JOIN std_sales_order_lines rl ON rl.order_id = rv.order_id
                WHERE rv.tenant_id = :t AND rv.is_reversal = TRUE
                  AND rv.order_status = 'confirmed'
                  AND rv.original_doc_id IS NOT NULL
                  AND rv.business_date <= :d
                GROUP BY rv.original_doc_id
            ),
            orig_order AS (
                SELECT o.order_id, v.canonical_key, o.business_date, o.doc_no, o.route_name,
                       SUM(CASE WHEN NOT l.is_free_gift THEN l.base_qty ELSE 0 END) AS orig_qty
                FROM std_sales_orders o
                JOIN std_sales_order_lines l ON l.order_id = o.order_id
                JOIN v_canonical_customers v
                  ON v.tenant_id = o.tenant_id
                 AND v.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
                WHERE o.tenant_id = :t
                  AND o.business_date <= :d
                  AND o.order_status = 'confirmed'
                  AND NOT o.is_reversal
                  AND v.customer_role = 'terminal'
                  AND NOT l.is_free_gift
                GROUP BY o.order_id, v.canonical_key, o.business_date, o.doc_no, o.route_name
            )
            SELECT oo.canonical_key,
                   MIN(oo.business_date) AS first_date,
                   MAX(oo.business_date) AS last_date,
                   (ARRAY_AGG(oo.doc_no ORDER BY oo.business_date DESC, oo.order_id DESC))[1]
                     AS last_doc_no,
                   (ARRAY_AGG(oo.route_name ORDER BY oo.business_date DESC, oo.order_id DESC)
                    FILTER (WHERE NULLIF(TRIM(COALESCE(oo.route_name, '')), '') IS NOT NULL))[1]
                     AS latest_route_name,
                   COUNT(DISTINCT oo.doc_no) AS order_cnt
            FROM orig_order oo
            LEFT JOIN rev_order ro ON ro.order_id = oo.order_id
            WHERE oo.orig_qty > 0
              AND NOT COALESCE(ro.has_header_rev, FALSE)
              AND COALESCE(ro.rev_qty, 0) < oo.orig_qty
            GROUP BY oo.canonical_key
            """
            ),
            {"t": tenant_id, "d": as_of},
        )
        .mappings()
        .all()
    )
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
            WITH orig_orders AS (
                SELECT o.order_id, v.canonical_key
                FROM std_sales_orders o
                JOIN v_canonical_customers v
                  ON v.tenant_id = o.tenant_id
                 AND v.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
                WHERE o.tenant_id = :t
                  AND o.business_date BETWEEN :ws AND :we
                  AND o.order_status = 'confirmed'
                  AND NOT o.is_reversal
                  AND v.customer_role = 'terminal'
            ),
            rev_hdr AS (
                SELECT rv.original_doc_id AS order_id,
                       BOOL_OR(rl.line_id IS NULL) AS has_header_rev
                FROM std_sales_orders rv
                JOIN orig_orders oo ON oo.order_id = rv.original_doc_id
                LEFT JOIN std_sales_order_lines rl ON rl.order_id = rv.order_id
                WHERE rv.tenant_id = :t AND rv.is_reversal = TRUE
                  AND rv.order_status = 'confirmed'
                  AND rv.business_date <= :we
                GROUP BY rv.original_doc_id
            ),
            rev_sku AS (
                SELECT rv.original_doc_id AS order_id, rl.product_id,
                       SUM(rl.base_qty) AS rev_qty
                FROM std_sales_orders rv
                JOIN orig_orders oo ON oo.order_id = rv.original_doc_id
                JOIN std_sales_order_lines rl ON rl.order_id = rv.order_id
                WHERE rv.tenant_id = :t AND rv.is_reversal = TRUE
                  AND rv.order_status = 'confirmed'
                  AND rv.business_date <= :we
                  AND NOT rl.is_free_gift
                GROUP BY rv.original_doc_id, rl.product_id
            ),
            per_order_sku AS (
                SELECT oo.canonical_key, oo.order_id, p.sku,
                       SUM(l.base_qty) - COALESCE(rs.rev_qty, 0) AS net_qty
                FROM orig_orders oo
                JOIN std_sales_order_lines l ON l.order_id = oo.order_id
                JOIN std_products p ON p.product_id = l.product_id
                LEFT JOIN rev_hdr rh ON rh.order_id = oo.order_id
                LEFT JOIN rev_sku rs
                  ON rs.order_id = oo.order_id AND rs.product_id = l.product_id
                WHERE NOT l.is_free_gift
                  AND NOT COALESCE(rh.has_header_rev, FALSE)
                  AND (CAST(:cat AS text) IS NULL OR p.base_category = CAST(:cat AS text))
                  AND (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))
                GROUP BY oo.canonical_key, oo.order_id, p.sku, rs.rev_qty
            )
            SELECT canonical_key, sku
            FROM per_order_sku
            GROUP BY canonical_key, sku
            HAVING SUM(GREATEST(net_qty, 0)) > 0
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
            WITH rev_order AS (
                SELECT rv.original_doc_id AS order_id,
                       BOOL_OR(rl.line_id IS NULL) AS has_header_rev,
                       COALESCE(
                           SUM(CASE WHEN rl.line_id IS NOT NULL AND NOT rl.is_free_gift
                                    THEN rl.base_qty ELSE 0 END),
                           0
                       ) AS rev_qty
                FROM std_sales_orders rv
                LEFT JOIN std_sales_order_lines rl ON rl.order_id = rv.order_id
                WHERE rv.tenant_id = :t AND rv.is_reversal = TRUE
                  AND rv.order_status = 'confirmed'
                  AND rv.original_doc_id IS NOT NULL
                  AND rv.business_date <= :d
                GROUP BY rv.original_doc_id
            ),
            orig_qty AS (
                SELECT o.order_id,
                       SUM(CASE WHEN NOT l0.is_free_gift THEN l0.base_qty ELSE 0 END) AS orig_qty
                FROM std_sales_orders o
                JOIN std_sales_order_lines l0 ON l0.order_id = o.order_id
                WHERE o.tenant_id = :t
                  AND o.business_date <= :d
                  AND o.order_status = 'confirmed'
                  AND NOT o.is_reversal
                GROUP BY o.order_id
            ),
            valid_orders AS (
                SELECT oq.order_id
                FROM orig_qty oq
                LEFT JOIN rev_order ro ON ro.order_id = oq.order_id
                WHERE oq.orig_qty > 0
                  AND NOT COALESCE(ro.has_header_rev, FALSE)
                  AND COALESCE(ro.rev_qty, 0) < oq.orig_qty
            ),
            pair_dates AS (
                SELECT COALESCE(o.delivery_store_id, o.billing_customer_id) AS cid,
                       l.product_id,
                       array_agg(DISTINCT o.business_date ORDER BY o.business_date) AS bdates
                FROM std_sales_orders o
                JOIN valid_orders vo ON vo.order_id = o.order_id
                JOIN std_sales_order_lines l ON l.order_id = o.order_id
                WHERE o.tenant_id = :t
                  AND o.business_date <= :d
                  AND o.order_status = 'confirmed'
                  AND NOT o.is_reversal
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


def _fmt_lot_qty(q: Decimal) -> str:
    s = format(q.normalize(), "f")
    return s.rstrip("0").rstrip(".") if "." in s else s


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

    has_lots_col = bool(
        session.scalar(
            text(
                "SELECT has_column_privilege("
                "  current_user, 'std_inventory_snapshots', 'expiry_lots', 'SELECT'"
                ")"
            )
        )
    )
    lots_expr = "s.expiry_lots" if has_lots_col else "NULL::jsonb AS expiry_lots"
    snaps = (
        session.execute(
            text(
                f"""
                WITH latest AS (
                    SELECT DISTINCT ON (s.warehouse_id, s.product_id)
                           s.warehouse_id, s.product_id, s.snapshot_date,
                           s.on_hand, s.available, s.expiry_date,
                           {lots_expr}
                    FROM std_inventory_snapshots s
                    WHERE s.tenant_id = :t AND s.snapshot_date <= :d
                    ORDER BY s.warehouse_id, s.product_id,
                             s.snapshot_date DESC, s.snapshot_id DESC
                )
                SELECT w.name AS warehouse_name, p.sku, p.name AS product_name,
                       p.base_category,
                       l.snapshot_date, l.on_hand, l.available, l.expiry_date,
                       l.expiry_lots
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
              AND o.order_status = 'confirmed'
              AND o.business_date BETWEEN :ws AND :we
              AND NOT l.is_free_gift
              AND (o.is_reversal OR NOT EXISTS (
                  SELECT 1 FROM std_sales_orders rv0
                  WHERE rv0.tenant_id = o.tenant_id AND rv0.is_reversal = TRUE
                    AND rv0.order_status = 'confirmed'
                    AND rv0.original_doc_id = o.order_id
                    AND rv0.business_date <= :we
                    AND NOT EXISTS (
                        SELECT 1 FROM std_sales_order_lines rl0 WHERE rl0.order_id = rv0.order_id
                    )
              ))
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
        raw_oh_row = snap.get("on_hand")
        source_on_hand: Decimal | None = (
            Decimal(str(raw_oh_row)) if raw_oh_row is not None else None
        )
        raw_avail = snap["available"]
        source_avail: Decimal | None = Decimal(str(raw_avail)) if raw_avail is not None else None
        daily = daily_map.get(sku, Decimal(0))
        exp = snap["expiry_date"]
        raw_lots = snap.get("expiry_lots")
        lots_list = raw_lots if isinstance(raw_lots, list) else []
        expired_lot_qty_d = Decimal(0)
        sellable_lot_qty_d = Decimal(0)
        near_lot_qty_d = Decimal(0)
        total_declared_lot_qty_d = Decimal(0)
        total_lower_bound_lot_qty_d = Decimal(0)
        max_single_lot_qty_d = Decimal(0)
        earliest_sellable_exp: date | None = None
        earliest_expired_exp: date | None = None
        lot_missing_exp = 0
        expired_lot_details: list[dict[str, Any]] = []
        near_lot_details_for_conflict: list[dict[str, Any]] = []
        unquantified_expired_lots: list[dict[str, Any]] = []
        unquantified_near_lots: list[dict[str, Any]] = []
        unquantified_other_lots = 0
        has_declared_lots = False
        has_valid_lots = False
        lot_any_field_conflict = bool(
            (source_on_hand is not None and source_on_hand < 0)
            or (source_avail is not None and source_avail < 0)
            or (
                source_on_hand is not None
                and source_avail is not None
                and source_avail > source_on_hand
            )
        )
        for lot in lots_list:
            if not isinstance(lot, dict):
                continue
            has_declared_lots = True
            raw_lexp = lot.get("expiry_date")
            lexp: date | None = None
            if raw_lexp is not None and str(raw_lexp).strip() != "":
                try:
                    lexp = (
                        raw_lexp
                        if isinstance(raw_lexp, date)
                        else date.fromisoformat(str(raw_lexp).strip()[:10])
                    )
                except Exception:
                    lexp = None
            raw_oh = lot.get("on_hand")
            raw_qa = lot.get("qty")
            raw_la = lot.get("available")
            oh_d: Decimal | None = None
            qa_d: Decimal | None = None
            la_d: Decimal | None = None
            lot_this_conflict = False
            if raw_oh is not None and str(raw_oh).strip() != "":
                try:
                    oh_d = Decimal(str(raw_oh).strip())
                except Exception:
                    lot_this_conflict = True
            if raw_qa is not None and str(raw_qa).strip() != "":
                try:
                    qa_d = Decimal(str(raw_qa).strip())
                except Exception:
                    lot_this_conflict = True
            if raw_la is not None and str(raw_la).strip() != "":
                try:
                    la_d = Decimal(str(raw_la).strip())
                except Exception:
                    lot_this_conflict = True
            used_qty_alias = False
            lq: Decimal | None = None
            if oh_d is not None and qa_d is not None and oh_d != qa_d:
                lot_this_conflict = True
            elif oh_d is not None:
                lq = oh_d
            elif qa_d is not None:
                lq = qa_d
                used_qty_alias = True
            if la_d is not None and la_d < 0:
                lot_this_conflict = True
                lq = None
            if lq is not None and lq < 0:
                lot_this_conflict = True
                lq = None
            if lq is not None and la_d is not None and la_d > lq:
                lot_this_conflict = True
                lq = None
            if lq is not None and lq > 0:
                total_lower_bound_lot_qty_d += lq
            elif lq is None and la_d is not None and la_d > 0:
                total_lower_bound_lot_qty_d += la_d
            if lot_this_conflict:
                lot_any_field_conflict = True
            if lq is None:
                if lexp is not None:
                    lrem_u = (lexp - as_of).days
                    if lrem_u < 0:
                        if earliest_expired_exp is None or lexp < earliest_expired_exp:
                            earliest_expired_exp = lexp
                        unquantified_expired_lots.append(
                            {
                                "expiry_date": lexp.isoformat(),
                                "days_expired": abs(lrem_u),
                                "batch_no": str(lot.get("batch_no") or ""),
                                "reconcile_conflict": lot_this_conflict,
                            }
                        )
                    elif 0 <= lrem_u <= near_exp_days:
                        if earliest_sellable_exp is None or lexp < earliest_sellable_exp:
                            earliest_sellable_exp = lexp
                        unquantified_near_lots.append(
                            {
                                "expiry_date": lexp.isoformat(),
                                "days_remaining": lrem_u,
                                "batch_no": str(lot.get("batch_no") or ""),
                                "reconcile_conflict": lot_this_conflict,
                            }
                        )
                    else:
                        if earliest_sellable_exp is None or lexp < earliest_sellable_exp:
                            earliest_sellable_exp = lexp
                        unquantified_other_lots += 1
                else:
                    lot_missing_exp += 1
                    unquantified_other_lots += 1
                continue
            if lq <= 0:
                continue
            has_valid_lots = True
            total_declared_lot_qty_d += lq
            if lq > max_single_lot_qty_d:
                max_single_lot_qty_d = lq
            if lexp is None:
                lot_missing_exp += 1
                sellable_lot_qty_d += max(Decimal(0), lq)
                continue
            lrem = (lexp - as_of).days
            if lrem < 0 and lq > 0:
                expired_lot_qty_d += lq
                if earliest_expired_exp is None or lexp < earliest_expired_exp:
                    earliest_expired_exp = lexp
                expired_lot_details.append(
                    {
                        "expiry_date": lexp.isoformat(),
                        "expired_qty": str(lq),
                        "days_expired": abs(lrem),
                        "batch_no": str(lot.get("batch_no") or ""),
                        "unit_cost": lot.get("unit_cost"),
                        "unit_cost_cents": lot.get("unit_cost_cents"),
                        "qty_from_alias": used_qty_alias,
                    }
                )
            else:
                sellable_lot_qty_d += max(Decimal(0), lq)
                if 0 <= lrem <= near_exp_days and lq > 0:
                    near_lot_qty_d += lq
                    near_lot_details_for_conflict.append(
                        {
                            "expiry_date": lexp.isoformat(),
                            "days_remaining": lrem,
                            "batch_no": str(lot.get("batch_no") or ""),
                            "declared_qty": str(lq),
                        }
                    )
                if earliest_sellable_exp is None or lexp < earliest_sellable_exp:
                    earliest_sellable_exp = lexp

        eff_lower_total = max(total_declared_lot_qty_d, total_lower_bound_lot_qty_d)
        lot_reconcile_conflict = bool(
            lot_any_field_conflict
            or (
                has_declared_lots
                and source_on_hand is not None
                and (
                    total_declared_lot_qty_d > source_on_hand
                    or total_lower_bound_lot_qty_d > source_on_hand
                    or max_single_lot_qty_d > source_on_hand
                )
            )
        )
        if lot_reconcile_conflict:
            row_oh_str = _fmt_lot_qty(source_on_hand) if source_on_hand is not None else ""
            decl_tot_str = _fmt_lot_qty(eff_lower_total)
            for u_existing in unquantified_expired_lots:
                u_existing["reconcile_conflict"] = True
                u_existing.setdefault("declared_total_qty", decl_tot_str)
                u_existing.setdefault("row_on_hand", row_oh_str)
            for u_near_ex in unquantified_near_lots:
                u_near_ex["reconcile_conflict"] = True
                u_near_ex.setdefault("declared_total_qty", decl_tot_str)
                u_near_ex.setdefault("row_on_hand", row_oh_str)
            for ld_c in expired_lot_details:
                unquantified_expired_lots.append(
                    {
                        "expiry_date": ld_c.get("expiry_date"),
                        "days_expired": int(ld_c.get("days_expired") or 0),
                        "batch_no": str(ld_c.get("batch_no") or ""),
                        "reconcile_conflict": True,
                        "declared_qty": str(ld_c.get("expired_qty") or ""),
                        "declared_total_qty": decl_tot_str,
                        "row_on_hand": row_oh_str,
                    }
                )
            for nd_c in near_lot_details_for_conflict:
                unquantified_near_lots.append(
                    {
                        "expiry_date": nd_c.get("expiry_date"),
                        "days_remaining": int(nd_c.get("days_remaining") or 0),
                        "batch_no": str(nd_c.get("batch_no") or ""),
                        "reconcile_conflict": True,
                        "declared_qty": str(nd_c.get("declared_qty") or ""),
                        "declared_total_qty": decl_tot_str,
                        "row_on_hand": row_oh_str,
                    }
                )
            expired_lot_details = []
            expired_lot_qty_d = Decimal(0)
            sellable_lot_qty_d = Decimal(0)
            near_lot_qty_d = Decimal(0)
            has_valid_lots = False

        eff_avail: Decimal | None
        if lot_reconcile_conflict or unquantified_expired_lots:
            # 存在批总对账冲突或已过期缺批级数量的批次：无法证明剩余可售量，严禁当 0 或整行报损
            eff_avail = None
        elif has_valid_lots and expired_lot_qty_d > 0:
            if source_avail is None:
                eff_avail = None
            else:
                eff_avail = max(
                    Decimal(0),
                    min(
                        source_avail,
                        max(sellable_lot_qty_d, source_avail - expired_lot_qty_d),
                    ),
                )
        else:
            eff_avail = source_avail
        dos: float | None = (
            float(eff_avail / daily) if (eff_avail is not None and daily > 0) else None
        )

        is_expired = False
        has_partial_expiry = False
        is_near_expiry = False
        days_to_expiry: int | None = None
        display_exp: date | None = exp
        if has_declared_lots:
            has_unquant_any = bool(
                unquantified_expired_lots or unquantified_near_lots or unquantified_other_lots > 0
            )
            if lot_reconcile_conflict:
                missing_expiry += 1
                display_exp = earliest_sellable_exp or earliest_expired_exp or exp
                if display_exp is not None:
                    days_to_expiry = (display_exp - as_of).days
                row_oh_txt = _fmt_lot_qty(source_on_hand) if source_on_hand is not None else "—"
                expiry_status = (
                    f"待核（批级数量合计 {_fmt_lot_qty(total_declared_lot_qty_d)} "
                    f"与整行在手 {row_oh_txt} 冲突，需先盘点对账）"
                )
            else:
                has_partial_expiry = bool(unquantified_expired_lots) or (
                    expired_lot_qty_d > 0
                    and (
                        sellable_lot_qty_d > 0
                        or lot_missing_exp > 0
                        or has_unquant_any
                        or (eff_avail is not None and eff_avail > Decimal(0))
                    )
                )
                if has_partial_expiry:
                    display_exp = earliest_sellable_exp
                    if unquantified_expired_lots:
                        expiry_status = "部分批次已过期（缺批级在手数量，待核）"
                    else:
                        sellable_disp = eff_avail if eff_avail is not None else sellable_lot_qty_d
                        expiry_status = (
                            f"部分批次已过期（{_fmt_lot_qty(expired_lot_qty_d)}过期/"
                            f"{_fmt_lot_qty(sellable_disp)}可售）"
                        )
                    is_near_expiry = near_lot_qty_d > 0
                    if earliest_sellable_exp is not None:
                        days_to_expiry = (earliest_sellable_exp - as_of).days
                    elif lot_missing_exp > 0:
                        missing_expiry += 1
                elif expired_lot_qty_d > 0 and not has_unquant_any:
                    is_expired = True
                    display_exp = earliest_expired_exp or exp
                    if display_exp is not None:
                        rem = (display_exp - as_of).days
                        days_to_expiry = rem
                        expiry_status = f"已过期 {abs(rem)} 天（待核销）"
                    else:
                        expiry_status = "已过期（待核销）"
                elif has_valid_lots:
                    display_exp = earliest_sellable_exp or exp
                    if display_exp is None:
                        missing_expiry += 1
                        expiry_status = "待核（缺效期依据）"
                    else:
                        rem = (display_exp - as_of).days
                        days_to_expiry = rem
                        if near_lot_qty_d > 0:
                            is_near_expiry = True
                            expiry_status = f"临期（剩余 {rem} 天）"
                        elif unquantified_near_lots:
                            missing_expiry += 1
                            expiry_status = f"待核（临期批次缺在手数量，最早剩余 {rem} 天）"
                        else:
                            expiry_status = f"正常（剩余 {rem} 天）"
                else:
                    missing_expiry += 1
                    display_exp = earliest_sellable_exp or exp
                    if unquantified_near_lots and display_exp is not None:
                        days_to_expiry = (display_exp - as_of).days
                        expiry_status = "待核（临期批次缺在手数量）"
                    else:
                        expiry_status = "待核（缺批级在手数量）"
        elif exp is None:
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
        elif eff_avail is None:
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
                "available": str(eff_avail) if eff_avail is not None else None,
                "source_available": str(source_avail) if source_avail is not None else None,
                "daily_avg_base_qty": f"{daily:.2f}",
                "days_of_supply": round(dos, 1) if dos is not None else None,
                "stock_status": risk,
                "expiry_status": expiry_status,
                "expiry_date": display_exp.isoformat() if display_exp is not None else None,
                "days_to_expiry": days_to_expiry,
                "is_expired": is_expired,
                "is_near_expiry": is_near_expiry,
                "has_declared_lots": has_declared_lots,
                "has_partial_expiry": has_partial_expiry,
                "expired_lot_qty": str(expired_lot_qty_d) if expired_lot_qty_d > 0 else None,
                "sellable_lot_qty": str(sellable_lot_qty_d) if has_valid_lots else None,
                "expired_lots_detail": expired_lot_details,
                "unquantified_expired_lots_detail": unquantified_expired_lots,
                "unquantified_near_lots_detail": unquantified_near_lots,
                "lot_reconcile_conflict": lot_reconcile_conflict,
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
            cutoff_date.isoformat() if hasattr(cutoff_date, "isoformat") else str(cutoff_date)[:10]
        )
        return cutoff_iso <= as_of_str
    return False
