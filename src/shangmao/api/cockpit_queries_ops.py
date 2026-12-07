"""驾驶舱 Tab 2 周度趋势与 Tab 3 运营（门店与线路）查询模块。"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.cockpit_auth import COST_VISIBLE_ROLES, STAFF_ROLE_SET, ViewerContext
from shangmao.api.cockpit_queries_core import (
    _STORE_LATEST_ROUTE_CTE,
    CockpitFilters,
    _build_week_matrix,
    _compute_delivery_timeliness,
    _compute_period_summary,
    _disclosure_out,
    _filtered_sales_base_sql,
    _has_order_route_names,
    _l1_ready,
    _meta,
    _unallocated_header_return_scope,
    is_likely_internal_account,
    load_alert_excluded_customer_keys,
    make_detail_issuer_url,
    median_quadrant,
    round_decimal_buckets,
    safe_ratio_pct,
    table_has_rows,
)
from shangmao.api.cockpit_schemas import AvailabilityBlock, TabEnvelope
from shangmao.money import round_cents_decimal
from shangmao.ontology.concepts import (
    _same_session_disclosure,
    reorder_cycle_alerts,
    store_lifecycle,
)
from shangmao.ontology.primitives import customer_dim_join_sql
from shangmao.reconcile.metrics import return_coverage_for_period

# ─────────────────────────────────────────────────────────────────────────────
# Tab 2: Weekly (周度看板)
# ─────────────────────────────────────────────────────────────────────────────


def query_weekly(
    session: Session, viewer: ViewerContext, filters: CockpitFilters
) -> TabEnvelope:
    l1_ok, missing = _l1_ready(session, viewer)
    disc = _same_session_disclosure(
        session,
        viewer.tenant_id,
        caliber_note=(
            f"周度经营看板（按 ISO 自然周聚合，期间 {filters.period_start}~{filters.period_end}）"
        ),
        dim_key=filters.dim_key,
    )
    if not l1_ok:
        return TabEnvelope(
            tab="weekly",
            meta=_meta(viewer, filters),
            availability=AvailabilityBlock(
                status="locked",
                missing_tables=missing,
                unlock_hint="请先导入销售订单、销售行与客户表解锁周度看板",
            ),
            data={},
            disclosure=_disclosure_out(disc, viewer),
        )

    can_cost = viewer.role in COST_VISIBLE_ROLES
    cte, params = _filtered_sales_base_sql(viewer, filters, include_cost=can_cost)
    wrows = session.execute(
        text(
            f"""
            {cte}
            SELECT to_char(date_trunc('week', bdate)::date, 'IYYY-"W"IW') AS week_label,
                   date_trunc('week', bdate)::date AS iso_week_start,
                   MIN(bdate) AS first_date,
                   MAX(bdate) AS last_date,
                   COALESCE(SUM(gross_sale_amount), 0) AS gross_dec,
                   COALESCE(SUM(return_amount), 0) AS ret_dec,
                   COALESCE(SUM(net_amount), 0) AS net_dec,
                   COUNT(DISTINCT CASE WHEN kind = 'sale' AND NOT is_reversal THEN doc_no END)
                     AS order_count,
                   COUNT(DISTINCT CASE WHEN kind = 'sale' AND NOT is_reversal THEN store_id END)
                     AS store_count,
                   COUNT(DISTINCT CASE WHEN kind = 'sale' AND NOT is_reversal THEN sku END)
                     AS sku_count,
                   CAST(COALESCE(SUM(
                       CASE WHEN kind = 'sale' AND missing_cost_flag = 0
                            THEN net_amount - cost_amount ELSE 0 END
                   ), 0) AS BIGINT) AS gp1_cents,
                   CAST(COALESCE(SUM(
                       CASE WHEN kind = 'sale' AND missing_cost_flag = 0
                            THEN net_amount ELSE 0 END
                   ), 0) AS BIGINT) AS cov_sales_cents,
                   COALESCE(SUM(
                       CASE WHEN kind = 'sale' AND missing_cost_flag = 0 THEN 1 ELSE 0 END
                   ), 0) AS cov_cost_rows,
                   COALESCE(SUM(
                       CASE WHEN kind = 'sale' THEN missing_cost_flag ELSE 0 END
                   ), 0) AS miss_cost_rows
            FROM filtered_lines
            GROUP BY week_label, iso_week_start
            ORDER BY iso_week_start
            """
        ),
        params,
    ).mappings().all()

    ps_d = date.fromisoformat(filters.period_start)
    pe_d = date.fromisoformat(filters.period_end)
    ret_cov = return_coverage_for_period(
        session, viewer.tenant_id, filters.period_start, filters.period_end
    )
    has_unalloc_hdr, _, unalloc_hdr_weeks = _unallocated_header_return_scope(
        session, viewer, filters
    )
    sku_or_cat_filtered = bool(filters.sku or filters.category)
    missing_ret_dates = {date.fromisoformat(d) for d in ret_cov["missing_dates"]}
    net_buckets = round_decimal_buckets(
        [(str(r["week_label"]), Decimal(str(r["net_dec"] or 0))) for r in wrows]
    )
    gross_buckets = round_decimal_buckets(
        [(str(r["week_label"]), Decimal(str(r["gross_dec"] or 0))) for r in wrows]
    )
    ret_buckets = round_decimal_buckets(
        [(str(r["week_label"]), Decimal(str(r["ret_dec"] or 0))) for r in wrows]
    )

    weeks: list[dict[str, Any]] = []
    for r in wrows:
        wlabel = str(r["week_label"])
        wstart: date = r["iso_week_start"]
        wend = wstart + timedelta(days=7)
        eff_start = max(wstart, ps_d)
        eff_end = min(wend, pe_d)
        days_in_week = max(1, (eff_end - eff_start).days)
        week_missing_ret = any(eff_start <= md < eff_end for md in missing_ret_dates) or (
            sku_or_cat_filtered and wlabel in unalloc_hdr_weeks
        )
        net_c = net_buckets[wlabel]
        gross_c = gross_buckets[wlabel]
        ret_c = ret_buckets[wlabel]
        daily_avg: int | None = (
            None
            if week_missing_ret
            else round_cents_decimal(Decimal(net_c) / Decimal(days_in_week))
        )
        item: dict[str, Any] = {
            "week_label": wlabel,
            "week_start": eff_start.isoformat(),
            "week_end": (eff_end - timedelta(days=1)).isoformat(),
            "days_in_week": days_in_week,
            "is_partial_week": days_in_week < 7,
            "gross_sales_cents": gross_c,
            "returns_cents": None if week_missing_ret else ret_c,
            "net_sales_cents": None if week_missing_ret else net_c,
            "daily_avg_net_sales_cents": daily_avg,
            "return_rate_pct": None if week_missing_ret else safe_ratio_pct(ret_c, gross_c),
            "order_count": int(r["order_count"] or 0),
            "store_count": int(r["store_count"] or 0),
            "sku_count": int(r["sku_count"] or 0),
        }
        if can_cost:
            gp1 = int(r["gp1_cents"] or 0)
            cov_s = int(r["cov_sales_cents"] or 0)
            cov_r = int(r["cov_cost_rows"] or 0)
            miss_r = int(r["miss_cost_rows"] or 0)
            if miss_r > 0 and cov_r == 0:
                item["gross_profit_one_cents"] = None
                item["gross_margin_one_pct"] = None
            else:
                item["gross_profit_one_cents"] = gp1
                item["gross_margin_one_pct"] = safe_ratio_pct(gp1, cov_s)
        weeks.append(item)

    # 最近周 KPI 与环比
    latest_kpi: dict[str, Any] = {}
    if weeks:
        cur_w = weeks[-1]
        prev_w = weeks[-2] if len(weeks) >= 2 else None
        qoq_pct = (
            safe_ratio_pct(
                cur_w["daily_avg_net_sales_cents"] - prev_w["daily_avg_net_sales_cents"],
                prev_w["daily_avg_net_sales_cents"],
            )
            if (
                prev_w
                and cur_w["daily_avg_net_sales_cents"] is not None
                and prev_w["daily_avg_net_sales_cents"] is not None
            )
            else None
        )
        latest_kpi = {**cur_w, "qoq_daily_avg_pct": qoq_pct}

    # 维度(线路) × 自然周矩阵，缺线路时降级为 TOP 门店 × 自然周
    eff_dim = filters.dim_key or "route"
    has_dim = bool(
        session.scalar(
            text(
                "SELECT 1 FROM ont_entity_dimension_bindings"
                " WHERE tenant_id = :t AND dim_key = :dk LIMIT 1"
            ),
            {"t": viewer.tenant_id, "dk": eff_dim},
        )
    )
    week_labels = [w["week_label"] for w in weeks]
    dim_date_expr = (
        "fl.bdate" if filters.dimension_as_of == "event_date" else "CAST(:as_of AS date)"
    )
    if has_dim:
        matrix_mode = "dimension"
        dim_clause = customer_dim_join_sql(
            dim_date_expr, "fl.store_id", alias="mn", dim_param=":mdk"
        )
        mrows = session.execute(
            text(
                f"""
                {cte}
                SELECT COALESCE(mn.name, '未绑定线路') AS row_name,
                       to_char(date_trunc('week', fl.bdate)::date, 'IYYY-"W"IW') AS week_label,
                       SUM(fl.net_amount) AS net_dec
                FROM filtered_lines fl
                {dim_clause}
                GROUP BY row_name, week_label
                ORDER BY row_name, week_label
                """
            ),
            {**params, "mdk": eff_dim},
        ).all()
    elif _has_order_route_names(session, viewer):
        matrix_mode = "order_route"
        mrows = session.execute(
            text(
                f"""
                {cte},
                {_STORE_LATEST_ROUTE_CTE},
                fl_week_agg AS MATERIALIZED (
                    SELECT fl.store_id,
                           fl.route_name,
                           to_char(date_trunc('week', fl.bdate)::date, 'IYYY-"W"IW') AS week_label,
                           SUM(fl.net_amount) AS net_dec
                    FROM filtered_lines fl
                    GROUP BY fl.store_id, fl.route_name, week_label
                )
                SELECT COALESCE(
                           a.route_name,
                           sr.route_name,
                           '未填区域'
                       ) AS row_name,
                       a.week_label,
                       SUM(a.net_dec) AS net_dec
                FROM fl_week_agg a
                LEFT JOIN store_latest_route sr
                  ON a.route_name IS NULL AND sr.store_id = a.store_id
                GROUP BY row_name, a.week_label
                ORDER BY row_name, a.week_label
                """
            ),
            params,
        ).all()
    else:
        matrix_mode = "top_stores"
        mrows = session.execute(
            text(
                f"""
                {cte}
                SELECT c.name AS row_name,
                       to_char(date_trunc('week', fl.bdate)::date, 'IYYY-"W"IW') AS week_label,
                       SUM(fl.net_amount) AS net_dec
                FROM filtered_lines fl
                JOIN std_customers c ON c.customer_id = fl.store_id
                GROUP BY c.name, week_label
                ORDER BY c.name, week_label
                """
            ),
            params,
        ).all()

    w_days = {w["week_label"]: int(w["days_in_week"]) for w in weeks}
    missing_week_labels = {
        w["week_label"] for w in weeks if w.get("net_sales_cents") is None
    }
    dim_matrix = _build_week_matrix(
        mrows, week_labels, limit=15, week_days=w_days, missing_weeks=missing_week_labels
    )

    # 商品 × 自然周动销矩阵（优先展示商品名称，避免 13 位条码占满行首）
    srows = session.execute(
        text(
            f"""
            {cte}
            SELECT COALESCE(NULLIF(TRIM(fl.product_name), ''), fl.sku) AS row_name,
                   to_char(date_trunc('week', fl.bdate)::date, 'IYYY-"W"IW') AS week_label,
                   SUM(fl.net_amount) AS net_dec
            FROM filtered_lines fl
            WHERE fl.sku IS NOT NULL
            GROUP BY row_name, week_label
            ORDER BY row_name, week_label
            """
        ),
        params,
    ).all()
    sku_missing_weeks = set(missing_week_labels)
    if has_unalloc_hdr:
        sku_missing_weeks |= unalloc_hdr_weeks
    sku_matrix = _build_week_matrix(
        srows, week_labels, limit=15, week_days=w_days, missing_weeks=sku_missing_weeks
    )

    period_total = _compute_period_summary(session, viewer, filters)
    route_ready = has_dim or matrix_mode == "order_route"
    return TabEnvelope(
        tab="weekly",
        meta=_meta(viewer, filters),
        availability=AvailabilityBlock(
            status="ready" if route_ready else "partial",
            missing_dimensions=[] if route_ready else [eff_dim],
            unlock_hint=(
                "" if route_ready else "导入含客户区域/线路的销售单后自动切换为区域×周度矩阵"
            ),
        ),
        data={
            "period_net_sales_cents": period_total["net_sales_cents"],
            "latest_week_kpi": latest_kpi,
            "weeks": weeks,
            "matrix_mode": matrix_mode,
            "dimension_week_matrix": dim_matrix,
            "sku_week_matrix": sku_matrix,
        },
        disclosure=_disclosure_out(disc, viewer),
    )



# ─────────────────────────────────────────────────────────────────────────────
# Tab 3: Operations (运营：门店 & 线路)
# ─────────────────────────────────────────────────────────────────────────────


def query_operations(
    session: Session, viewer: ViewerContext, filters: CockpitFilters
) -> TabEnvelope:
    l1_ok, missing = _l1_ready(session, viewer)
    disc = _same_session_disclosure(
        session,
        viewer.tenant_id,
        caliber_note=(
            "门店与线路运营（严格仅计终端门店 customer_role='terminal'；"
            f"期间 {filters.period_start}~{filters.period_end}）"
        ),
        dim_key=filters.dim_key,
    )
    if not l1_ok:
        return TabEnvelope(
            tab="operations",
            meta=_meta(viewer, filters),
            availability=AvailabilityBlock(
                status="locked",
                missing_tables=missing,
                unlock_hint="请先导入客户、销售单与销售行基础表解锁运营视角",
            ),
            data={},
            disclosure=_disclosure_out(disc, viewer),
        )

    can_cost = viewer.role in COST_VISIBLE_ROLES
    lc = store_lifecycle(
        session,
        viewer.tenant_id,
        filters.as_of_date,
        dim_key=filters.dim_key,
        dim_node_code=filters.dim_node,
    )
    rc = reorder_cycle_alerts(
        session,
        viewer.tenant_id,
        filters.as_of_date,
        dim_key=filters.dim_key,
        dim_node_code=filters.dim_node,
    )

    cte, params = _filtered_sales_base_sql(viewer, filters, include_cost=can_cost)
    # 门店四象限明细（仅终端门店）
    gp_sql = (
        ", CAST(COALESCE(SUM(CASE WHEN fl.kind='sale' AND fl.missing_cost_flag=0"
        " THEN fl.net_amount - fl.cost_amount ELSE 0 END),0) AS BIGINT) AS gp1_cents"
        ", CAST(COALESCE(SUM(CASE WHEN fl.kind='sale' AND fl.missing_cost_flag=0"
        " THEN fl.net_amount ELSE 0 END),0) AS BIGINT) AS cov_cents"
        ", COALESCE(SUM(CASE WHEN fl.kind='sale' AND fl.missing_cost_flag=0"
        " THEN 1 ELSE 0 END),0) AS cov_cost_rows"
        ", COALESCE(SUM(CASE WHEN fl.kind='sale'"
        " THEN fl.missing_cost_flag ELSE 0 END),0) AS miss_cost_rows"
        if can_cost
        else ""
    )
    store_rows = session.execute(
        text(
            f"""
            {cte}
            SELECT c.customer_id,
                   c.name AS store_name,
                   SUM(fl.net_amount) AS net_dec,
                   COUNT(DISTINCT CASE WHEN fl.kind = 'sale' AND NOT fl.is_reversal
                                       THEN fl.doc_no END) AS order_count,
                   COUNT(DISTINCT CASE WHEN fl.kind = 'sale' AND NOT fl.is_reversal
                                       THEN fl.sku END) AS active_skus
                   {gp_sql}
            FROM filtered_lines fl
            JOIN std_customers c ON c.customer_id = fl.store_id
            WHERE c.customer_role = 'terminal'
            GROUP BY c.customer_id, c.name
            ORDER BY net_dec DESC
            """
        ),
        params,
    ).mappings().all()

    # 全量终端开单与单品依赖统计（严禁加 LIMIT，防止 >100 家门店时开单率被截断失真）
    agg_counts = session.execute(
        text(
            f"""
            {cte},
            per_store AS (
                SELECT c.customer_id,
                       COUNT(DISTINCT CASE WHEN fl.kind = 'sale' AND NOT fl.is_reversal
                                           THEN fl.doc_no END) AS order_count,
                       COUNT(DISTINCT CASE WHEN fl.kind = 'sale' AND NOT fl.is_reversal
                                           THEN fl.sku END) AS active_skus
                FROM filtered_lines fl
                JOIN std_customers c ON c.customer_id = fl.store_id
                WHERE c.customer_role = 'terminal'
                GROUP BY c.customer_id
            )
            SELECT COUNT(*) FILTER (WHERE order_count > 0) AS ordered_terminal_count,
                   COUNT(*) FILTER (WHERE order_count > 0 AND active_skus = 1)
                     AS single_sku_store_count
            FROM per_store
            """
        ),
        params,
    ).mappings().one()
    ordered_cnt = int(agg_counts["ordered_terminal_count"] or 0)
    single_sku_stores = int(agg_counts["single_sku_store_count"] or 0)

    ret_cov = return_coverage_for_period(
        session, viewer.tenant_id, filters.period_start, filters.period_end
    )
    sku_or_cat_filtered = bool(filters.sku or filters.category)
    has_unalloc_hdr, unalloc_dates, _ = (
        _unallocated_header_return_scope(session, viewer, filters)
        if sku_or_cat_filtered
        else (False, set(), set())
    )
    ret_ok = bool(ret_cov["complete"]) and not has_unalloc_hdr
    missing_dates_set = set(ret_cov["missing_dates"]) | unalloc_dates
    op_ret_status = (
        ret_cov["status"]
        if not ret_cov["complete"]
        else ("unallocated_header_returns" if has_unalloc_hdr else "complete")
    )
    op_ret_note = (
        ret_cov["note"]
        if not ret_cov["complete"]
        else (
            "存在已确认无 SKU 单头退单，按商品或品类筛选时日净销售与门店净销标待核"
            if has_unalloc_hdr
            else ""
        )
    )

    scatter_raw: list[dict[str, Any]] = []
    for sr in store_rows:
        net_c = round_cents_decimal(Decimal(str(sr["net_dec"] or 0)))
        ocnt = int(sr["order_count"] or 0)
        skus_n = int(sr["active_skus"] or 0)
        row_d: dict[str, Any] = {
            "store_name": str(sr["store_name"]),
            "net_sales_cents": net_c if ret_ok else None,
            "order_count": ocnt,
            "active_skus": skus_n,
        }
        if not ret_ok:
            row_d["gross_sales_cents"] = net_c
        if can_cost:
            gp1 = int(sr["gp1_cents"] or 0)
            cov = int(sr["cov_cents"] or 0)
            cov_r = int(sr["cov_cost_rows"] or 0)
            miss_r = int(sr["miss_cost_rows"] or 0)
            if miss_r > 0 and cov_r == 0:
                row_d["gross_profit_one_cents"] = None
                row_d["gross_margin_one_pct"] = None
            else:
                row_d["gross_profit_one_cents"] = gp1
                row_d["gross_margin_one_pct"] = safe_ratio_pct(gp1, cov)
        scatter_raw.append(row_d)

    # 中位数与四象限分类严格基于全量有单门店计算，返回散点前 100 家并完整披露省略门店合计
    quad_all_count = len(scatter_raw)
    if ret_ok:
        quad_all, x_med, y_med = median_quadrant(
            scatter_raw,
            "net_sales_cents",
            "order_count",
            ("核心高频店", "高潜培育店", "低频大单店", "待激活店"),
        )
    else:
        quad_all = [{**item, "quadrant": "待核"} for item in scatter_raw]
        x_med = None
        ys_q = sorted(
            float(item["order_count"])
            for item in scatter_raw
            if item.get("order_count") is not None
        )
        y_med = (
            round(
                ys_q[len(ys_q) // 2]
                if len(ys_q) % 2 == 1
                else (ys_q[len(ys_q) // 2 - 1] + ys_q[len(ys_q) // 2]) / 2.0,
                2,
            )
            if ys_q
            else None
        )
    quad_items = quad_all[:100]
    omitted_quad = quad_all[100:]
    display_net_cents = (
        sum(int(x["net_sales_cents"]) for x in quad_items if x.get("net_sales_cents") is not None)
        if ret_ok
        else None
    )
    omitted_net_cents = (
        sum(int(x["net_sales_cents"]) for x in omitted_quad if x.get("net_sales_cents") is not None)
        if ret_ok
        else None
    )

    # 每日下单节奏（按日校验售后覆盖：有显式零退货日保留 net_sales_cents，缺售后日严格置 None）
    daily_rows = session.execute(
        text(
            f"""
            {cte}
            SELECT bdate::text AS day,
                   SUM(gross_sale_amount) AS gross_dec,
                   SUM(net_amount) AS net_dec,
                   COUNT(DISTINCT CASE WHEN kind='sale' AND NOT is_reversal
                                       THEN store_id END) AS store_cnt,
                   COUNT(DISTINCT CASE WHEN kind='sale' AND NOT is_reversal
                                       THEN doc_no END) AS order_cnt
            FROM filtered_lines
            GROUP BY bdate
            ORDER BY bdate
            """
        ),
        params,
    ).mappings().all()
    daily_series = []
    for dr in daily_rows:
        day_s = str(dr["day"])
        day_cov_ok = day_s not in missing_dates_set
        daily_series.append(
            {
                "date": day_s,
                "net_sales_cents": (
                    round_cents_decimal(Decimal(str(dr["net_dec"] or 0))) if day_cov_ok else None
                ),
                "gross_sales_cents": round_cents_decimal(Decimal(str(dr["gross_dec"] or 0))),
                "return_coverage_status": "complete" if day_cov_ok else "missing",
                "store_count": int(dr["store_cnt"] or 0),
                "order_count": int(dr["order_cnt"] or 0),
            }
        )

    # 近 14 日 × 线路（降级为 TOP 门店）日销热力图
    recent_days: list[str] = [str(d["date"]) for d in daily_series[-14:]]
    daily_heatmap_rows: list[dict[str, Any]] = []
    heatmap_mode = "top_stores"
    if recent_days:
        eff_hdim = filters.dim_key or "route"
        has_hdim = bool(
            session.scalar(
                text(
                    "SELECT 1 FROM ont_entity_dimension_bindings"
                    " WHERE tenant_id = :t AND dim_key = :dk LIMIT 1"
                ),
                {"t": viewer.tenant_id, "dk": eff_hdim},
            )
        )
        if has_hdim:
            heatmap_mode = "dimension"
            op_dim_date = (
                "fl.bdate" if filters.dimension_as_of == "event_date" else "CAST(:as_of AS date)"
            )
            h_sql = (
                f"{cte}"
                " SELECT COALESCE(mn.name, '未绑定线路') AS row_name,"
                "        fl.bdate::text AS day, SUM(fl.net_amount) AS net_dec"
                " FROM filtered_lines fl"
                " JOIN std_customers c ON c.customer_id = fl.store_id"
                + customer_dim_join_sql(op_dim_date, "fl.store_id", alias="mn", dim_param=":hdk")
                + " WHERE c.customer_role = 'terminal'"
                " GROUP BY row_name, fl.bdate"
            )
            h_rows = session.execute(text(h_sql), {**params, "hdk": eff_hdim}).all()
        else:
            h_sql = (
                f"{cte}"
                " SELECT c.name AS row_name, fl.bdate::text AS day, SUM(fl.net_amount) AS net_dec"
                " FROM filtered_lines fl"
                " JOIN std_customers c ON c.customer_id = fl.store_id"
                " WHERE c.customer_role = 'terminal'"
                " GROUP BY c.name, fl.bdate"
            )
            h_rows = session.execute(text(h_sql), params).all()

        by_row_day: dict[str, dict[str, int]] = {}
        row_totals: dict[str, int] = {}
        recent_set = set(recent_days)
        for rname, d_str, ndec in h_rows:
            if str(d_str) not in recent_set:
                continue
            rn = str(rname)
            val = round_cents_decimal(Decimal(str(ndec or 0)))
            by_row_day.setdefault(rn, {})[str(d_str)] = val
            row_totals[rn] = row_totals.get(rn, 0) + val
        for rn in sorted(row_totals, key=lambda k: row_totals[k], reverse=True)[:12]:
            daily_heatmap_rows.append(
                {
                    "name": rn,
                    "values_cents": [
                        None if dy in missing_dates_set else by_row_day[rn].get(dy, 0)
                        for dy in recent_days
                    ],
                }
            )
    daily_heatmap = {
        "cols": [dy[5:] for dy in recent_days],
        "mode": heatmap_mode,
        "rows": daily_heatmap_rows,
    }

    # 沉默/流失门店清单（带 /d 签名原单链接 + 历史贡献金额排序 + 自动剔除内部/测试/白名单账号）
    raw_warn_items = [item for item in lc.items if item["status"] in ("silent", "churn_risk")]
    excluded_keys = load_alert_excluded_customer_keys(session, viewer.tenant_id)
    warn_ckeys = [
        str(item["canonical_key"]) for item in raw_warn_items if item.get("canonical_key")
    ]
    warn_hist_map: dict[str, tuple[int, int]] = {}
    if warn_ckeys:
        hist_rows = session.execute(
            text(
                """
                SELECT v.canonical_key,
                       COALESCE(SUM(
                           (CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
                           * l.trade_qty * l.trade_unit_price_cents
                       ), 0) AS hist_sales_dec,
                       COUNT(DISTINCT o.order_id) AS hist_orders
                FROM std_sales_orders o
                JOIN std_sales_order_lines l ON l.order_id = o.order_id
                JOIN v_canonical_customers v
                  ON v.tenant_id = o.tenant_id
                 AND v.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
                WHERE o.tenant_id = :t
                  AND o.order_status = 'confirmed'
                  AND o.business_date <= CAST(:as_of AS date)
                  AND NOT l.is_free_gift
                  AND v.canonical_key = ANY(:ckeys)
                GROUP BY v.canonical_key
                """
            ),
            {"t": viewer.tenant_id, "as_of": filters.as_of_date, "ckeys": warn_ckeys},
        ).all()
        for ck_v, s_dec, ocnt in hist_rows:
            warn_hist_map[str(ck_v)] = (
                round_cents_decimal(Decimal(str(s_dec or 0))),
                int(ocnt or 0),
            )

    warning_stores: list[dict[str, Any]] = []
    excluded_internal_warning_count = 0
    for item in raw_warn_items:
        ck = str(item.get("canonical_key") or "")
        cname = str(item.get("customer_name") or "")
        if (
            is_likely_internal_account(cname)
            or ck in excluded_keys
            or cname in excluded_keys
        ):
            excluded_internal_warning_count += 1
            continue
        doc = item.get("last_doc_no")
        hist_sales_c, hist_ord_c = warn_hist_map.get(ck, (0, int(item.get("order_count") or 0)))
        warning_stores.append(
            {
                "canonical_key": ck,
                "customer_name": cname,
                "dim_node_name": item.get("dim_node_name") or "未分配区域",
                "status": item["status"],
                "last_order_date": item.get("last_order_date"),
                "last_doc_no": doc,
                "detail_url": make_detail_issuer_url(
                    f"sales_order:{doc}", is_demo=viewer.is_demo
                )
                if doc
                else None,
                "days_since_last": item.get("days_since_last"),
                "hist_sales_cents": hist_sales_c,
                "hist_order_count": hist_ord_c,
            }
        )
    # 按历史采购额降序排列，高价值大户掉单排在最前（不再按任意建档顺序排到 63 元小单）
    warning_stores.sort(
        key=lambda x: (
            -int(x.get("hist_sales_cents") or 0),
            -int(x.get("days_since_last") or 0),
            str(x.get("customer_name") or ""),
        )
    )

    period_days = max(
        1,
        (date.fromisoformat(filters.period_end) - date.fromisoformat(filters.period_start)).days,
    )
    summary = _compute_period_summary(session, viewer, filters)
    total_terminals = int(lc.summary.get("total_terminals", 0))
    has_deliv = table_has_rows(session, viewer, "std_deliveries")

    return TabEnvelope(
        tab="operations",
        meta=_meta(viewer, filters),
        availability=AvailabilityBlock(
            status="ready",
            missing_tables=[] if has_deliv else ["std_deliveries"],
            unlock_hint=(
                "" if has_deliv else "补充导入 L2 出库表（std_deliveries）可解锁履约时效卡片"
            ),
        ),
        data={
            "kpi": {
                "daily_avg_net_sales_cents": (
                    round_cents_decimal(Decimal(summary["net_sales_cents"]) / Decimal(period_days))
                    if summary["net_sales_cents"] is not None
                    else None
                ),
                "total_terminals": total_terminals,
                "ordered_terminal_count": ordered_cnt,
                "terminal_order_rate_pct": safe_ratio_pct(ordered_cnt, total_terminals),
                "new_terminals": int(lc.summary.get("new", 0)),
                "active_terminals": int(lc.summary.get("active", 0)),
                "silent_terminals": int(lc.summary.get("silent", 0)),
                "churn_risk_terminals": int(lc.summary.get("churn_risk", 0)),
                "overdue_reorder_count": int(rc.summary.get("overdue", 0)),
                "single_sku_store_ratio_pct": safe_ratio_pct(single_sku_stores, ordered_cnt),
                "return_coverage_status": op_ret_status,
                "return_coverage_missing_dates": sorted(missing_dates_set),
                "return_coverage_note": op_ret_note,
            },
            "return_coverage": ret_cov,
            "lifecycle_summary": lc.summary,
            "daily_series": daily_series,
            "daily_heatmap": daily_heatmap,
            "store_quadrant": {
                "items": quad_items,
                "x_median": x_med,
                "y_median": y_med,
                "total_ordered_stores": ordered_cnt,
                "truncated": ordered_cnt > len(quad_items),
                "median_population_count": quad_all_count,
                "display_count": len(quad_items),
                "display_net_cents": display_net_cents,
                "omitted_count": len(omitted_quad),
                "omitted_net_cents": omitted_net_cents,
            },
            "warning_stores": warning_stores[:50],
            "warning_stores_total_count": len(warning_stores),
            "excluded_internal_warning_count": excluded_internal_warning_count,
            "reorder_summary": rc.summary,
            "reorder_alerts": [x for x in rc.items if x["status"] != "normal"][:50],
            "fulfillment_card": (
                _compute_delivery_timeliness(session, viewer, filters)
                if (has_deliv and viewer.role in STAFF_ROLE_SET)
                else {
                    "available": False,
                    "message": "导入发货出库单后自动展示发货时效",
                }
            ),
        },
        disclosure=_disclosure_out(disc, viewer),
    )


