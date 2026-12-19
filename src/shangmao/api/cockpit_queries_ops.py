"""驾驶舱 Tab 2 周度趋势与 Tab 3 运营（门店与线路）查询模块。"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.cockpit_auth import (
    COST_VISIBLE_ROLES,
    STAFF_ROLE_SET,
    ViewerContext,
    contains_sensitive_keys,
)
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
    _sales_cust_scope_sql,
    _unallocated_header_return_scope,
    gp1_agg_select_sql,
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
            f"周度经营看板（按 ISO 自然周聚合，期间 {filters.period_label}）"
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
                     AS sku_count
                   {gp1_agg_select_sql(round_int=True) if can_cost else ""}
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
            cov_s = int(r["cov_cents"] or 0)
            cov_r = int(r["cov_cost_rows"] or 0)
            miss_r = int(r["miss_cost_rows"] or 0)
            if week_missing_ret or (miss_r > 0 and cov_r == 0):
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
            f"期间 {filters.period_label}）"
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

    # 区域模式三级探测（复用于 store_rows、region_performance、daily_heatmap）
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
    has_order_route = (not has_dim) and _has_order_route_names(session, viewer)
    dim_date_expr = (
        "fl.bdate" if filters.dimension_as_of == "event_date" else "CAST(:as_of AS date)"
    )

    # 门店四象限与绩效产出明细（先按终端门店聚合锁死每店 1 行，再关联区域名，
    # 彻底杜绝 allow_multi_bind 共管多节点 JOIN 翻倍）
    gp_sql = gp1_agg_select_sql("fl", round_int=True) if can_cost else ""
    gp_outer_select = (
        ", sa.gp1_cents, sa.cov_cents, sa.cov_cost_rows, sa.miss_cost_rows" if can_cost else ""
    )
    if has_dim:
        store_dim_join = customer_dim_join_sql(
            "CAST(:as_of AS date)", "sa.customer_id", alias="smn", dim_param=":sdk"
        )
        store_cte_sql = cte
        store_region_select = (
            "COALESCE(STRING_AGG(DISTINCT smn.name, ' / ' ORDER BY smn.name), '未绑定线路')"
            " AS region_name,"
            " ARRAY_REMOVE(ARRAY_AGG(DISTINCT smn.name ORDER BY smn.name), NULL) AS region_names"
        )
        store_outer_join = store_dim_join
        store_outer_group = (
            " GROUP BY sa.customer_id, sa.store_name, sa.gross_dec, sa.ret_dec, sa.net_dec,"
            " sa.order_count, sa.active_skus, sa.last_order_date, sa.last_doc_no"
            + (
                ", sa.gp1_cents, sa.cov_cents, sa.cov_cost_rows, sa.miss_cost_rows"
                if can_cost
                else ""
            )
        )
        store_params = {**params, "sdk": eff_dim}
    elif has_order_route:
        store_cte_sql = f"{cte}, {_STORE_LATEST_ROUTE_CTE}"
        store_region_select = (
            "COALESCE(sa.latest_fl_route, sr_rt.route_name, '未填区域') AS region_name,"
            " ARRAY[COALESCE(sa.latest_fl_route, sr_rt.route_name, '未填区域')]::text[]"
            " AS region_names"
        )
        store_outer_join = (
            " LEFT JOIN store_latest_route sr_rt ON sr_rt.store_id = sa.customer_id"
        )
        store_outer_group = ""
        store_params = params
    else:
        store_cte_sql = cte
        store_region_select = "'—'::text AS region_name, ARRAY[]::text[] AS region_names"
        store_outer_join = ""
        store_outer_group = ""
        store_params = params

    store_rows = session.execute(
        text(
            f"""
            {store_cte_sql},
            store_agg AS MATERIALIZED (
                SELECT c.customer_id,
                       c.name AS store_name,
                       COALESCE(SUM(fl.gross_sale_amount), 0) AS gross_dec,
                       COALESCE(SUM(fl.return_amount), 0) AS ret_dec,
                       COALESCE(SUM(fl.net_amount), 0) AS net_dec,
                       COUNT(DISTINCT CASE WHEN fl.kind = 'sale' AND NOT fl.is_reversal
                                           THEN fl.doc_no END) AS order_count,
                       COUNT(DISTINCT CASE WHEN fl.kind = 'sale' AND NOT fl.is_reversal
                                           THEN fl.sku END) AS active_skus,
                       MAX(CASE WHEN fl.kind = 'sale' AND NOT fl.is_reversal
                                THEN fl.bdate END) AS last_order_date,
                       (ARRAY_AGG(fl.doc_no ORDER BY fl.bdate DESC, fl.doc_id DESC)
                        FILTER (WHERE fl.kind = 'sale' AND NOT fl.is_reversal))[1] AS last_doc_no,
                       (ARRAY_AGG(fl.route_name ORDER BY fl.bdate DESC, fl.doc_id DESC)
                        FILTER (WHERE fl.route_name IS NOT NULL))[1] AS latest_fl_route
                       {gp_sql}
                FROM filtered_lines fl
                JOIN std_customers c ON c.customer_id = fl.store_id
                WHERE c.customer_role = 'terminal'
                GROUP BY c.customer_id, c.name
            )
            SELECT sa.customer_id,
                   sa.store_name,
                   {store_region_select},
                   sa.gross_dec,
                   sa.ret_dec,
                   sa.net_dec,
                   sa.order_count,
                   sa.active_skus,
                   sa.last_order_date,
                   sa.last_doc_no
                   {gp_outer_select}
            FROM store_agg sa
            {store_outer_join}
            {store_outer_group}
            ORDER BY sa.net_dec DESC
            """
        ),
        store_params,
    ).mappings().all()

    # 终端口径总体绩效汇总（同源 filtered_lines，与下方区域表/门店表分厘一致）
    term_tot = session.execute(
        text(
            f"""
            {cte}
            SELECT COALESCE(SUM(fl.gross_sale_amount), 0) AS gross_dec,
                   COALESCE(SUM(fl.return_amount), 0) AS ret_dec,
                   COALESCE(SUM(fl.net_amount), 0) AS net_dec,
                   COUNT(DISTINCT CASE WHEN fl.kind = 'sale' AND NOT fl.is_reversal
                                       THEN fl.doc_no END) AS terminal_order_count
                   {gp_sql}
            FROM filtered_lines fl
            JOIN std_customers c ON c.customer_id = fl.store_id
            WHERE c.customer_role = 'terminal'
            """
        ),
        params,
    ).mappings().one()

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
            if not ret_ok or (miss_r > 0 and cov_r == 0):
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
    quad_by_cid = {
        int(store_rows[i]["customer_id"]): str(quad_all[i]["quadrant"])
        for i in range(len(store_rows))
    }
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

    # ── 逾期应收风险集合（仅 COST_VISIBLE_ROLES 分支查询 std_ar_snapshots，规避 0041 RLS）──
    overdue_cids: set[int] | None = None
    if can_cost and table_has_rows(session, viewer, "std_ar_snapshots"):
        ar_rows = (
            session.execute(
                text(
                    """
                    SELECT ar.customer_id
                    FROM std_ar_snapshots ar
                    WHERE ar.tenant_id = :t
                      AND ar.snapshot_date = (
                          SELECT MAX(s2.snapshot_date) FROM std_ar_snapshots s2
                          WHERE s2.tenant_id = :t AND s2.snapshot_date <= CAST(:as_of AS date)
                      )
                      AND (
                          COALESCE(ar.overdue_1_30_cents, 0)
                          + COALESCE(ar.overdue_31_60_cents, 0)
                          + COALESCE(ar.overdue_61_plus_cents, 0)
                      ) > 0
                    """
                ),
                {"t": viewer.tenant_id, "as_of": filters.as_of_date},
            )
            .scalars()
            .all()
        )
        overdue_cids = {int(cid) for cid in ar_rows if cid is not None}

    # ── 区域 / 线路绩效产出对比（终端口径，round_decimal_buckets 守恒取整）──
    region_rows_out: list[dict[str, Any]] = []
    if has_dim:
        reg_mode = "dimension"
        reg_join_sql = customer_dim_join_sql(
            dim_date_expr, "fl.store_id", alias="mn", dim_param=":rdk"
        )
        reg_raw = session.execute(
            text(
                f"""
                {cte}
                SELECT COALESCE(mn.name, '未绑定线路') AS region_name,
                       COALESCE(SUM(fl.gross_sale_amount), 0) AS gross_dec,
                       COALESCE(SUM(fl.return_amount), 0) AS ret_dec,
                       COALESCE(SUM(fl.net_amount), 0) AS net_dec,
                       COUNT(DISTINCT CASE WHEN fl.kind = 'sale' AND NOT fl.is_reversal
                                           THEN fl.store_id END) AS ordered_terminals,
                       COUNT(DISTINCT CASE WHEN fl.kind = 'sale' AND NOT fl.is_reversal
                                           THEN fl.doc_no END) AS order_count,
                       COUNT(DISTINCT CASE WHEN fl.kind = 'sale' AND NOT fl.is_reversal
                                           THEN fl.sku END) AS active_skus
                       {gp_sql}
                FROM filtered_lines fl
                JOIN std_customers c ON c.customer_id = fl.store_id
                {reg_join_sql}
                WHERE c.customer_role = 'terminal'
                GROUP BY region_name
                """
            ),
            {**params, "rdk": eff_dim},
        ).mappings().all()

        tot_dim_join = customer_dim_join_sql(
            "CAST(:as_of AS date)", "c.customer_id", alias="mn", dim_param=":rdk"
        )
        tot_node_where = (
            " AND mn.code = :dnode" if (filters.dim_key and filters.dim_node) else ""
        )
        tot_params: dict[str, Any] = {
            "t": viewer.tenant_id,
            "as_of": filters.as_of_date,
            "rdk": eff_dim,
        }
        if filters.dim_key and filters.dim_node:
            tot_params["dnode"] = filters.dim_node
        tot_dim_rows = session.execute(
            text(
                f"""
                SELECT COALESCE(mn.name, '未绑定线路') AS region_name,
                       COUNT(DISTINCT c.customer_id) AS total_terminals
                FROM std_customers c
                {tot_dim_join}
                WHERE c.tenant_id = :t
                  AND c.customer_role = 'terminal'
                  {_sales_cust_scope_sql(viewer, "c.customer_id")}
                  {tot_node_where}
                GROUP BY region_name
                """
            ),
            tot_params,
        ).all()
        total_terminals_map: dict[str, int] | None = {
            str(rname): int(cnt or 0) for rname, cnt in tot_dim_rows
        }
    elif has_order_route:
        reg_mode = "order_route"
        reg_raw = session.execute(
            text(
                f"""
                {cte},
                {_STORE_LATEST_ROUTE_CTE}
                SELECT COALESCE(fl.route_name, sr.route_name, '未填区域') AS region_name,
                       COALESCE(SUM(fl.gross_sale_amount), 0) AS gross_dec,
                       COALESCE(SUM(fl.return_amount), 0) AS ret_dec,
                       COALESCE(SUM(fl.net_amount), 0) AS net_dec,
                       COUNT(DISTINCT CASE WHEN fl.kind = 'sale' AND NOT fl.is_reversal
                                           THEN fl.store_id END) AS ordered_terminals,
                       COUNT(DISTINCT CASE WHEN fl.kind = 'sale' AND NOT fl.is_reversal
                                           THEN fl.doc_no END) AS order_count,
                       COUNT(DISTINCT CASE WHEN fl.kind = 'sale' AND NOT fl.is_reversal
                                           THEN fl.sku END) AS active_skus
                       {gp_sql}
                FROM filtered_lines fl
                JOIN std_customers c ON c.customer_id = fl.store_id
                LEFT JOIN store_latest_route sr
                  ON fl.route_name IS NULL AND sr.store_id = fl.store_id
                WHERE c.customer_role = 'terminal'
                GROUP BY region_name
                """
            ),
            params,
        ).mappings().all()
        total_terminals_map = None
    else:
        reg_mode = "unassigned"
        reg_raw = []
        total_terminals_map = None

    term_net_for_overlap = round_cents_decimal(Decimal(str(term_tot["net_dec"] or 0)))
    has_multi_bind_overlap = False
    if reg_raw:
        reg_sorted = sorted(
            reg_raw,
            key=lambda r: (
                -(
                    Decimal(str(r["net_dec"] or 0))
                    if ret_ok
                    else Decimal(str(r["gross_dec"] or 0))
                ),
                str(r["region_name"]),
            ),
        )
        reg_gross_b = round_decimal_buckets(
            [(str(r["region_name"]), Decimal(str(r["gross_dec"] or 0))) for r in reg_sorted]
        )
        reg_ret_b = round_decimal_buckets(
            [(str(r["region_name"]), Decimal(str(r["ret_dec"] or 0))) for r in reg_sorted]
        )
        reg_net_b = round_decimal_buckets(
            [(str(r["region_name"]), Decimal(str(r["net_dec"] or 0))) for r in reg_sorted]
        )
        reg_net_total = sum(reg_net_b.values())
        has_multi_bind_overlap = bool(
            has_dim and abs(reg_net_total - term_net_for_overlap) > 1
        )
        reg_share_ok = (
            ret_ok
            and not has_multi_bind_overlap
            and reg_net_total > 0
            and all(v >= 0 for v in reg_net_b.values())
        )
        for r in reg_sorted:
            rname = str(r["region_name"])
            gross_c = reg_gross_b[rname]
            ret_c = reg_ret_b[rname]
            net_c = reg_net_b[rname]
            ordered_t = int(r["ordered_terminals"] or 0)
            total_t = (
                total_terminals_map.get(rname) if total_terminals_map is not None else None
            )
            row_out: dict[str, Any] = {
                "region_name": rname,
                "total_terminals": total_t,
                "ordered_terminals": ordered_t,
                "order_rate_pct": safe_ratio_pct(ordered_t, total_t) if total_t else None,
                "order_count": int(r["order_count"] or 0),
                "active_skus": int(r["active_skus"] or 0),
                "gross_sales_cents": gross_c,
                "returns_cents": ret_c if ret_ok else None,
                "net_sales_cents": net_c if ret_ok else None,
                "share_pct": (
                    safe_ratio_pct(net_c, reg_net_total) if reg_share_ok else None
                ),
                "return_rate_pct": safe_ratio_pct(ret_c, gross_c) if ret_ok else None,
                "avg_store_output_cents": (
                    round_cents_decimal(Decimal(net_c) / Decimal(ordered_t))
                    if (ret_ok and ordered_t > 0)
                    else None
                ),
            }
            if can_cost:
                gp1_c = int(r["gp1_cents"] or 0)
                cov_c = int(r["cov_cents"] or 0)
                cov_r = int(r["cov_cost_rows"] or 0)
                miss_r = int(r["miss_cost_rows"] or 0)
                gp1_val = None if (not ret_ok or (miss_r > 0 and cov_r == 0)) else gp1_c
                row_out["gross_profit_one_cents"] = gp1_val
                row_out["gross_margin_one_pct"] = (
                    safe_ratio_pct(gp1_val, cov_c) if gp1_val is not None else None
                )
                row_out["missing_cost_rows"] = miss_r
            region_rows_out.append(row_out)

    region_performance: dict[str, Any] = {
        "mode": reg_mode,
        "dim_key": eff_dim,
        "dim_label": "区域 / 线路",
        "has_multi_bind_overlap": has_multi_bind_overlap,
        "rows": region_rows_out,
    }

    # ── 门店绩效产出排行明细（前 200 家，全量排序后截取）──
    store_sorted = sorted(
        store_rows,
        key=lambda sr: (
            -(
                Decimal(str(sr["net_dec"] or 0))
                if ret_ok
                else Decimal(str(sr["gross_dec"] or 0))
            ),
            str(sr["store_name"]),
        ),
    )
    store_gross_b = round_decimal_buckets(
        [(str(sr["customer_id"]), Decimal(str(sr["gross_dec"] or 0))) for sr in store_sorted]
    )
    store_ret_b = round_decimal_buckets(
        [(str(sr["customer_id"]), Decimal(str(sr["ret_dec"] or 0))) for sr in store_sorted]
    )
    store_net_b = round_decimal_buckets(
        [(str(sr["customer_id"]), Decimal(str(sr["net_dec"] or 0))) for sr in store_sorted]
    )
    store_perf_all: list[dict[str, Any]] = []
    for sr in store_sorted:
        cid = int(sr["customer_id"])
        cid_key = str(cid)
        gross_c = store_gross_b[cid_key]
        ret_c = store_ret_b[cid_key]
        net_c = store_net_b[cid_key]
        ocnt = int(sr["order_count"] or 0)
        last_dt = sr["last_order_date"]
        last_doc = str(sr["last_doc_no"]) if sr["last_doc_no"] else None
        raw_rnames = sr["region_names"]
        rnames_list = (
            [str(x) for x in raw_rnames if x is not None and str(x).strip()]
            if isinstance(raw_rnames, (list, tuple))
            else []
        )
        s_out: dict[str, Any] = {
            "customer_id": cid,
            "store_name": str(sr["store_name"]),
            "region_name": str(sr["region_name"] or "—"),
            "region_names": rnames_list,
            "quadrant": quad_by_cid.get(cid, "待核"),
            "gross_sales_cents": gross_c,
            "returns_cents": ret_c if ret_ok else None,
            "net_sales_cents": net_c if ret_ok else None,
            "return_rate_pct": safe_ratio_pct(ret_c, gross_c) if ret_ok else None,
            "order_count": ocnt,
            "avg_order_value_cents": (
                round_cents_decimal(Decimal(net_c) / Decimal(ocnt))
                if (ret_ok and ocnt > 0)
                else None
            ),
            "active_skus": int(sr["active_skus"] or 0),
            "last_order_date": last_dt.isoformat() if isinstance(last_dt, date) else None,
            "last_doc_no": last_doc,
            "detail_url": (
                make_detail_issuer_url(f"sales_order:{last_doc}", is_demo=viewer.is_demo)
                if last_doc
                else None
            ),
        }
        if can_cost:
            gp1_c = int(sr["gp1_cents"] or 0)
            cov_c = int(sr["cov_cents"] or 0)
            cov_r = int(sr["cov_cost_rows"] or 0)
            miss_r = int(sr["miss_cost_rows"] or 0)
            gp1_val = None if (not ret_ok or (miss_r > 0 and cov_r == 0)) else gp1_c
            s_out["gross_profit_one_cents"] = gp1_val
            s_out["gross_margin_one_pct"] = (
                safe_ratio_pct(gp1_val, cov_c) if gp1_val is not None else None
            )
            s_out["missing_cost_rows"] = miss_r
            s_out["has_overdue_ar"] = (
                None if overdue_cids is None else (cid in overdue_cids)
            )
        store_perf_all.append(s_out)

    store_performance: dict[str, Any] = {
        "items": store_perf_all[:200],
        "total_count": len(store_perf_all),
        "truncated": len(store_perf_all) > 200,
    }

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
        if has_dim:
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
            h_rows = session.execute(text(h_sql), {**params, "hdk": eff_dim}).all()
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

    # 终端口径 KPI 汇总（与 region_performance / store_performance 严格同源）
    term_gross_raw = round_cents_decimal(Decimal(str(term_tot["gross_dec"] or 0)))
    term_ret_raw = round_cents_decimal(Decimal(str(term_tot["ret_dec"] or 0)))
    term_net_raw = round_cents_decimal(Decimal(str(term_tot["net_dec"] or 0)))
    term_ord_cnt = int(term_tot["terminal_order_count"] or 0)
    term_gross_out: int | None = (
        None
        if (ret_cov.get("sales_missing") and not summary.get("pending_confirmation_order_count"))
        else term_gross_raw
    )
    term_ret_out: int | None = term_ret_raw if ret_ok else None
    term_net_out: int | None = term_net_raw if ret_ok else None
    term_ret_rate_out: float | None = (
        safe_ratio_pct(term_ret_raw, term_gross_raw)
        if (ret_ok and term_gross_out is not None)
        else None
    )
    avg_store_output_cents: int | None = (
        round_cents_decimal(Decimal(term_net_raw) / Decimal(ordered_cnt))
        if (ret_ok and ordered_cnt > 0)
        else None
    )
    avg_order_value_cents: int | None = (
        round_cents_decimal(Decimal(term_net_raw) / Decimal(term_ord_cnt))
        if (ret_ok and term_ord_cnt > 0)
        else None
    )

    kpi_dict: dict[str, Any] = {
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
        # WO-61 终端口径产出汇总
        "terminal_gross_sales_cents": term_gross_out,
        "terminal_returns_cents": term_ret_out,
        "terminal_net_sales_cents": term_net_out,
        "terminal_return_rate_pct": term_ret_rate_out,
        "terminal_order_count": term_ord_cnt,
        "avg_store_output_cents": avg_store_output_cents,
        "avg_order_value_cents": avg_order_value_cents,
    }
    if can_cost:
        tot_gp1_c = int(term_tot["gp1_cents"] or 0)
        tot_cov_c = int(term_tot["cov_cents"] or 0)
        tot_cov_r = int(term_tot["cov_cost_rows"] or 0)
        tot_miss_r = int(term_tot["miss_cost_rows"] or 0)
        term_gp1_out: int | None = (
            None if (not ret_ok or (tot_miss_r > 0 and tot_cov_r == 0)) else tot_gp1_c
        )
        term_gm1_out: float | None = (
            safe_ratio_pct(term_gp1_out, tot_cov_c) if term_gp1_out is not None else None
        )
        overdue_ar_terminal_count: int | None = (
            None
            if overdue_cids is None
            else sum(
                1
                for sr in store_rows
                if int(sr["order_count"] or 0) > 0 and int(sr["customer_id"]) in overdue_cids
            )
        )
        kpi_dict["terminal_gp1_cents"] = term_gp1_out
        kpi_dict["terminal_gm1_pct"] = term_gm1_out
        kpi_dict["terminal_missing_cost_rows"] = tot_miss_r
        kpi_dict["overdue_ar_terminal_count"] = overdue_ar_terminal_count

    envelope = TabEnvelope(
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
            "kpi": kpi_dict,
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
            "region_performance": region_performance,
            "store_performance": store_performance,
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
    leaks = contains_sensitive_keys(envelope.model_dump(), viewer.role)
    if leaks:
        raise RuntimeError(
            f"operations 响应包含岗位 {viewer.role} 禁止的敏感键: {sorted(set(leaks))}"
        )
    return envelope


