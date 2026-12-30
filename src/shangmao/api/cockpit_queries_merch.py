"""驾驶舱 Tab 4 商品（铺货与动销）与 Tab 10 人效（业务员）查询模块。"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import replace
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
    _compute_period_summary,
    _disclosure_out,
    _filtered_sales_base_sql,
    _has_raw_order_salesperson,
    _l1_ready,
    _meta,
    _sales_cust_scope_sql,
    _unallocated_header_return_scope,
    gp1_agg_select_sql,
    median_quadrant,
    safe_ratio_pct,
    table_has_rows,
)
from shangmao.api.cockpit_schemas import AvailabilityBlock, TabEnvelope
from shangmao.money import round_cents_decimal
from shangmao.ontology.concepts import (
    Disclosure,
    _same_session_disclosure,
    distribution_and_active_skus,
    store_lifecycle,
)
from shangmao.ontology.primitives import customer_dim_join_sql
from shangmao.reconcile.daily_rollup import can_use_daily_product_rollup, can_use_daily_rollup
from shangmao.reconcile.metrics import return_coverage_for_period

# ─────────────────────────────────────────────────────────────────────────────
# Tab 4: Products (商品：铺货 & 动销)
# ─────────────────────────────────────────────────────────────────────────────


def query_products(session: Session, viewer: ViewerContext, filters: CockpitFilters) -> TabEnvelope:
    _l1_ok, missing = _l1_ready(session, viewer)
    if not table_has_rows(session, viewer, "std_products") and "std_products" not in missing:
        missing.append("std_products")
    disc = _same_session_disclosure(
        session,
        viewer.tenant_id,
        caliber_note=(f"商品铺货与动销（期间 {filters.period_label}；剔除赠品行）"),
        dim_key=filters.dim_key,
    )
    if missing:
        return TabEnvelope(
            tab="products",
            meta=_meta(viewer, filters),
            availability=AvailabilityBlock(
                status="locked",
                missing_tables=missing,
                unlock_hint="请导入商品主档与销售三表解锁商品动销分析",
            ),
            data={},
            disclosure=_disclosure_out(disc, viewer),
        )

    can_cost = viewer.role in COST_VISIBLE_ROLES
    dist_res = distribution_and_active_skus(
        session,
        viewer.tenant_id,
        filters.as_of_date,
        dim_key=filters.dim_key,
        dim_node_code=filters.dim_node,
        product_category=filters.category,
        product_sku=filters.sku,
    )
    term_base = int(dist_res.summary.get("terminal_base_count", 0))

    use_prod_rollup = can_use_daily_product_rollup(
        session,
        viewer.tenant_id,
        is_staff=viewer.role in STAFF_ROLE_SET,
        include_cost=can_cost,
        has_customer_scope_filter=bool(filters.dim_node or filters.store_key),
    )
    cte, params = (
        ("", {})
        if use_prod_rollup
        else _filtered_sales_base_sql(viewer, filters, include_cost=can_cost, session=session)
    )
    as_of_d = date.fromisoformat(filters.as_of_date)
    gp_cols = gp1_agg_select_sql("fl", round_int=True) if can_cost else ""
    rp_params: dict[str, Any] = {
        "t": viewer.tenant_id,
        "ps": filters.period_start,
        "pe": filters.period_end,
        "sku": filters.sku,
        "cat": filters.category,
    }
    cat_ord_terminals: dict[str, int] = {}
    rp_non_gift = "" if can_cost else " AND rp.has_non_gift_line"
    if use_prod_rollup:
        rp_gp_cols = (
            ", CAST(ROUND(COALESCE(SUM(rp.gp1_dec), 0)) AS BIGINT) AS gp1_cents"
            ", CAST(ROUND(COALESCE(SUM(rp.covered_sales_dec), 0)) AS BIGINT) AS cov_cents"
            ", COALESCE(SUM(rp.covered_cost_rows), 0) AS cov_cost_rows"
            ", COALESCE(SUM(rp.missing_cost_rows), 0) AS miss_cost_rows"
            if can_cost
            else ""
        )
        sku_rows_base = (
            session.execute(
                text(
                    f"""
                    SELECT p.product_id,
                           p.sku,
                           p.name AS product_name,
                           p.base_category,
                           COALESCE(SUM(rp.gross_sales_dec), 0) AS gross_dec,
                           COALESCE(SUM(rp.net_sales_dec), 0) AS net_dec,
                           COALESCE(SUM(rp.signed_base_qty_dec), 0) AS net_base_qty
                           {rp_gp_cols}
                    FROM rpt_daily_product_sales rp
                    JOIN std_products p ON p.product_id = rp.product_id
                    WHERE rp.tenant_id = :t
                      AND rp.business_date >= CAST(:ps AS date)
                      AND rp.business_date < CAST(:pe AS date)
                      {rp_non_gift}
                      AND (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))
                      AND (CAST(:cat AS text) IS NULL OR p.base_category = CAST(:cat AS text))
                    GROUP BY p.product_id, p.sku, p.name, p.base_category
                    ORDER BY gross_dec DESC, net_dec DESC, p.sku
                    """
                ),
                rp_params,
            )
            .mappings()
            .all()
        )
        # 先单遍 HashAggregate 去重 (product_id, base_category, terminal_id)，
        # 再分别汇总单品与品类的动销终端数（彻底避免 COUNT(DISTINCT) 对百万行两次 Sort）
        ord_term_rows = session.execute(
            text(
                """
                WITH distinct_prod_term AS MATERIALIZED (
                    SELECT l.product_id,
                           p.base_category,
                           c.customer_id
                    FROM std_sales_orders o
                    JOIN std_customers c
                      ON c.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
                     AND c.customer_role = 'terminal'
                    JOIN std_sales_order_lines l ON l.order_id = o.order_id
                    JOIN std_products p ON p.product_id = l.product_id
                    WHERE o.tenant_id = :t
                      AND o.business_date >= CAST(:ps AS date)
                      AND o.business_date < CAST(:pe AS date)
                      AND o.order_status IN ('confirmed', 'header_only')
                      AND NOT o.is_reversal
                      AND NOT l.is_free_gift
                      AND (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))
                      AND (CAST(:cat AS text) IS NULL OR p.base_category = CAST(:cat AS text))
                    GROUP BY l.product_id, p.base_category, c.customer_id
                )
                SELECT 0 AS grp_kind,
                       product_id,
                       CAST(NULL AS text) AS base_category,
                       COUNT(*) AS ord_cnt
                FROM distinct_prod_term
                GROUP BY product_id
                UNION ALL
                SELECT 1 AS grp_kind,
                       CAST(NULL AS bigint) AS product_id,
                       base_category,
                       COUNT(DISTINCT customer_id) AS ord_cnt
                FROM distinct_prod_term
                GROUP BY base_category
                """
            ),
            rp_params,
        ).all()
        sku_ord_terminals: dict[int, int] = {}
        for grp_kind, pid_v, cat_v, cnt_v in ord_term_rows:
            if int(grp_kind) == 0 and pid_v is not None:
                sku_ord_terminals[int(pid_v)] = int(cnt_v or 0)
            else:
                cat_ord_terminals[str(cat_v or "")] = int(cnt_v or 0)
        sku_rows: Sequence[Any] = [
            {**dict(r), "ordered_terminals": sku_ord_terminals.get(int(r["product_id"]), 0)}
            for r in sku_rows_base
        ]
    else:
        sku_rows = (
            session.execute(
                text(
                    f"""
                {cte}
                SELECT fl.sku,
                       fl.product_name,
                       fl.base_category,
                       SUM(fl.gross_sale_amount) AS gross_dec,
                       SUM(fl.net_amount) AS net_dec,
                       SUM(fl.signed_base_qty) AS net_base_qty,
                       COUNT(DISTINCT CASE WHEN fl.kind='sale' AND NOT fl.is_reversal
                                                AND c.customer_role='terminal'
                                           THEN fl.store_id END)
                         AS ordered_terminals
                       {gp_cols}
                FROM filtered_lines fl
                JOIN std_customers c ON c.customer_id = fl.store_id
                WHERE fl.sku IS NOT NULL
                GROUP BY fl.sku, fl.product_name, fl.base_category
                ORDER BY gross_dec DESC, net_dec DESC, fl.sku
                """
                ),
                params,
            )
            .mappings()
            .all()
        )

    w7_start_d = as_of_d - timedelta(days=6)
    w7_end_excl_d = as_of_d + timedelta(days=1)
    w7_filters = replace(
        filters,
        period_start=w7_start_d.isoformat(),
        period_end=w7_end_excl_d.isoformat(),
    )
    if use_prod_rollup:
        net_7d_rows = (
            session.execute(
                text(
                    """
                    SELECT p.sku, SUM(rp.net_sales_dec) AS net_7d_dec
                    FROM rpt_daily_product_sales rp
                    JOIN std_products p ON p.product_id = rp.product_id
                    WHERE rp.tenant_id = :t
                      AND rp.business_date >= CAST(:ps AS date)
                      AND rp.business_date < CAST(:pe AS date)
                      AND rp.has_non_gift_line
                      AND (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))
                      AND (CAST(:cat AS text) IS NULL OR p.base_category = CAST(:cat AS text))
                    GROUP BY p.sku
                    """
                ),
                {
                    "t": viewer.tenant_id,
                    "ps": w7_start_d.isoformat(),
                    "pe": w7_end_excl_d.isoformat(),
                    "sku": filters.sku,
                    "cat": filters.category,
                },
            )
            .mappings()
            .all()
        )
    else:
        cte7, params7 = _filtered_sales_base_sql(
            viewer, w7_filters, include_cost=False, session=session
        )
        net_7d_rows = (
            session.execute(
                text(
                    f"""
                {cte7}
                SELECT fl.sku, SUM(fl.net_amount) AS net_7d_dec
                FROM filtered_lines fl
                WHERE fl.sku IS NOT NULL
                GROUP BY fl.sku
                """
                ),
                params7,
            )
            .mappings()
            .all()
        )
    net_7d_by_sku = {
        str(r["sku"]): round_cents_decimal(Decimal(str(r["net_7d_dec"] or 0))) for r in net_7d_rows
    }
    ret_cov_w7 = return_coverage_for_period(
        session,
        viewer.tenant_id,
        w7_start_d.isoformat(),
        w7_end_excl_d.isoformat(),
    )
    has_unalloc_hdr_ret_w7, _, _ = _unallocated_header_return_scope(session, viewer, w7_filters)
    tracks_sales_lines_w7 = bool(
        session.scalar(
            text(
                "SELECT 1 FROM sync_batch_coverage"
                " WHERE tenant_id = :t AND domain = 'sales_lines' LIMIT 1"
            ),
            {"t": viewer.tenant_id},
        )
    )
    w7_covered_days = len(ret_cov_w7.get("covered_dates") or [])
    w7_sales_ok = (
        bool(ret_cov_w7.get("comparable")) if tracks_sales_lines_w7 else (w7_covered_days >= 7)
    )
    recent_7d_ok = bool(ret_cov_w7["complete"]) and w7_sales_ok and not has_unalloc_hdr_ret_w7

    ret_cov_prod = return_coverage_for_period(
        session, viewer.tenant_id, filters.period_start, filters.period_end
    )
    has_unalloc_hdr_ret, _, _ = _unallocated_header_return_scope(session, viewer, filters)
    sku_net_ok = bool(ret_cov_prod["complete"]) and not has_unalloc_hdr_ret

    total_net = sum(max(0, round_cents_decimal(Decimal(str(r["net_dec"] or 0)))) for r in sku_rows)
    period_days = max(
        1,
        (date.fromisoformat(filters.period_end) - date.fromisoformat(filters.period_start)).days,
    )

    cum = 0
    abc_counts = {"A": 0, "B": 0, "C": 0}
    sku_items: list[dict[str, Any]] = []
    missing_cost_skus = 0
    for r in sku_rows:
        gross_c = round_cents_decimal(Decimal(str(r["gross_dec"] or 0)))
        net_c = round_cents_decimal(Decimal(str(r["net_dec"] or 0)))
        ord_t = int(r["ordered_terminals"] or 0)
        dist_pct = safe_ratio_pct(ord_t, term_base)

        if sku_net_ok:
            period_daily: int | None = round_cents_decimal(Decimal(net_c) / Decimal(period_days))
            net_out: int | None = net_c
            if total_net > 0:
                cum += max(0, net_c)
                cum_pct_opt = safe_ratio_pct(cum, total_net)
                share_opt = safe_ratio_pct(max(0, net_c), total_net)
                if cum_pct_opt is not None:
                    if cum_pct_opt <= 80.0 or abc_counts["A"] == 0:
                        abc = "A"
                    elif cum_pct_opt <= 95.0:
                        abc = "B"
                    else:
                        abc = "C"
                    abc_counts[abc] += 1
                else:
                    abc = "待核"
                share_out: float | None = share_opt
                cum_out: float | None = cum_pct_opt
            else:
                abc = "待核"
                share_out = None
                cum_out = None
        else:
            abc = "待核"
            net_out = None
            share_out = None
            cum_out = None
            period_daily = None
            recent_7d_daily = None

        if recent_7d_ok:
            net_7d = net_7d_by_sku.get(str(r["sku"]), 0)
            recent_7d_daily = round_cents_decimal(Decimal(net_7d) / Decimal(7))
        else:
            recent_7d_daily = None

        item: dict[str, Any] = {
            "sku": str(r["sku"]),
            "product_name": str(r["product_name"]),
            "base_category": str(r["base_category"]),
            "abc_class": abc,
            "gross_sales_cents": gross_c,
            "net_sales_cents": net_out,
            "share_pct": share_out,
            "cum_share_pct": cum_out,
            "net_base_qty": float(Decimal(str(r["net_base_qty"] or 0))),
            "ordered_terminals": ord_t,
            "distribution_pct": dist_pct or 0.0,
            "period_daily_cents": period_daily,
            "recent_7d_daily_cents": recent_7d_daily,
        }
        if can_cost:
            gp1 = int(r["gp1_cents"] or 0)
            cov = int(r["cov_cents"] or 0)
            cov_r = int(r["cov_cost_rows"] or 0)
            mrows = int(r["miss_cost_rows"] or 0)
            if mrows > 0:
                missing_cost_skus += 1
            if mrows > 0 and cov_r == 0:
                item["gross_profit_one_cents"] = None
                item["gross_margin_one_pct"] = None
            else:
                item["gross_profit_one_cents"] = gp1
                item["gross_margin_one_pct"] = safe_ratio_pct(gp1, cov)
            item["missing_cost_rows"] = mrows
        sku_items.append(item)

    if sku_net_ok and total_net > 0:
        pareto_rows = sku_items[:15]
        top3_share: float | None = round(
            sum(float(x["share_pct"]) for x in sku_items[:3] if x.get("share_pct") is not None), 2
        )
        # 用连续「期间净销售额」替代两位小数 share_pct 作 X 轴，消除大目录“6根竖条”失真
        pos_skus = [x for x in sku_items if (x.get("net_sales_cents") or 0) > 0]
        quad_pop = pos_skus if pos_skus else sku_items
        prod_quad_all, pq_x_med, pq_y_med = median_quadrant(
            quad_pop,
            "net_sales_cents",
            "distribution_pct",
            ("核心主力品", "高铺低占品", "集中高单品", "长尾待核品"),
        )
        pq_x_med_out: float | None = pq_x_med
        pq_x_metric = "net_sales_cents"
        prod_quad_pop_count = len(prod_quad_all)
        # 超过 120 品时展示前 120 核心品（中位线基于全量动销品计算），保证散点图可读
        prod_quad_items = prod_quad_all[:120]
        prod_quad_omitted = prod_quad_all[120:]
        prod_quad_display_net = sum(int(x.get("net_sales_cents") or 0) for x in prod_quad_items)
        prod_quad_omitted_net = sum(int(x.get("net_sales_cents") or 0) for x in prod_quad_omitted)
    else:
        pareto_rows = []
        top3_share = None
        prod_quad_all = [{**item, "quadrant": "待核"} for item in sku_items]
        prod_quad_pop_count = len(prod_quad_all)
        prod_quad_items = prod_quad_all[:120]
        prod_quad_omitted = prod_quad_all[120:]
        prod_quad_display_net = 0
        prod_quad_omitted_net = 0
        pq_x_med_out = None
        pq_x_metric = "net_sales_cents"
        ys_p = sorted(
            float(item["distribution_pct"])
            for item in sku_items
            if item.get("distribution_pct") is not None
        )
        pq_y_med = (
            round(
                ys_p[len(ys_p) // 2]
                if len(ys_p) % 2 == 1
                else (ys_p[len(ys_p) // 2 - 1] + ys_p[len(ys_p) // 2]) / 2.0,
                2,
            )
            if ys_p
            else None
        )

    # 品类级贡献与铺货汇总（应对数千 SKU 目录，先看品类大盘再钻单品）
    if use_prod_rollup:
        cat_agg_base = (
            session.execute(
                text(
                    f"""
                    SELECT p.base_category AS category,
                           COUNT(DISTINCT CASE WHEN rp.has_sale_line THEN p.sku END) AS sku_count,
                           COALESCE(SUM(rp.gross_sales_dec), 0) AS gross_dec,
                           COALESCE(SUM(rp.net_sales_dec), 0) AS net_dec
                           {rp_gp_cols}
                    FROM rpt_daily_product_sales rp
                    JOIN std_products p ON p.product_id = rp.product_id
                    WHERE rp.tenant_id = :t
                      AND rp.business_date >= CAST(:ps AS date)
                      AND rp.business_date < CAST(:pe AS date)
                      {rp_non_gift}
                      AND (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))
                      AND (CAST(:cat AS text) IS NULL OR p.base_category = CAST(:cat AS text))
                    GROUP BY p.base_category
                    ORDER BY net_dec DESC, gross_dec DESC, category
                    LIMIT 20
                    """
                ),
                rp_params,
            )
            .mappings()
            .all()
        )
        cat_agg_rows: Sequence[Any] = [
            {
                **dict(cr),
                "ordered_terminals": cat_ord_terminals.get(str(cr["category"] or ""), 0),
            }
            for cr in cat_agg_base
        ]
    else:
        cat_agg_rows = (
            session.execute(
                text(
                    f"""
                {cte}
                SELECT fl.base_category AS category,
                       COUNT(DISTINCT CASE WHEN fl.kind = 'sale' THEN fl.sku END) AS sku_count,
                       COUNT(DISTINCT CASE WHEN fl.kind='sale' AND NOT fl.is_reversal
                                                AND c.customer_role='terminal'
                                           THEN fl.store_id END) AS ordered_terminals,
                       SUM(fl.gross_sale_amount) AS gross_dec,
                       SUM(fl.net_amount) AS net_dec
                       {gp_cols}
                FROM filtered_lines fl
                JOIN std_customers c ON c.customer_id = fl.store_id
                WHERE fl.sku IS NOT NULL
                GROUP BY fl.base_category
                ORDER BY net_dec DESC, gross_dec DESC, category
                LIMIT 20
                """
                ),
                params,
            )
            .mappings()
            .all()
        )
    category_summary: list[dict[str, Any]] = []
    for cr in cat_agg_rows:
        c_net = round_cents_decimal(Decimal(str(cr["net_dec"] or 0))) if sku_net_ok else None
        c_ord = int(cr["ordered_terminals"] or 0)
        c_item: dict[str, Any] = {
            "category": str(cr["category"] or "未分类"),
            "sku_count": int(cr["sku_count"] or 0),
            "ordered_terminals": c_ord,
            "distribution_pct": safe_ratio_pct(c_ord, term_base) or 0.0,
            "net_sales_cents": c_net,
            "share_pct": (
                safe_ratio_pct(max(0, c_net), total_net)
                if (c_net is not None and total_net > 0)
                else None
            ),
        }
        if can_cost:
            c_gp1 = int(cr["gp1_cents"] or 0)
            c_cov = int(cr["cov_cents"] or 0)
            c_cov_r = int(cr["cov_cost_rows"] or 0)
            c_miss_r = int(cr["miss_cost_rows"] or 0)
            if c_miss_r > 0 and c_cov_r == 0:
                c_item["gross_profit_one_cents"] = None
                c_item["gross_margin_one_pct"] = None
            else:
                c_item["gross_profit_one_cents"] = c_gp1
                c_item["gross_margin_one_pct"] = safe_ratio_pct(c_gp1, c_cov)
        category_summary.append(c_item)

    # 线路(或维度) × 商品热力图 + 头部热销商品 × 近期日动销热力图（避免品类×SKU 95% 全零稀疏）
    top_skus = [x["sku"] for x in sku_items[:10]]
    sku_name_map = {str(x["sku"]): str(x["product_name"] or x["sku"]) for x in sku_items}
    heatmap_col_labels = [sku_name_map.get(sk, sk) for sk in top_skus]
    trend_skus = [x["sku"] for x in sku_items if int(x["gross_sales_cents"] or 0) > 0][:12]
    if not trend_skus:
        trend_skus = [x["sku"] for x in sku_items[:12]]
    if use_prod_rollup:
        trend_dates_raw = [
            str(r[0])
            for r in session.execute(
                text(
                    f"""
                    SELECT DISTINCT rp.business_date::text AS d
                    FROM rpt_daily_product_sales rp
                    JOIN std_products p ON p.product_id = rp.product_id
                    WHERE rp.tenant_id = :t
                      AND rp.business_date >= CAST(:ps AS date)
                      AND rp.business_date < CAST(:pe AS date)
                      {rp_non_gift}
                      AND (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))
                      AND (CAST(:cat AS text) IS NULL OR p.base_category = CAST(:cat AS text))
                    ORDER BY d DESC
                    LIMIT 14
                    """
                ),
                rp_params,
            ).all()
        ]
    else:
        trend_dates_raw = [
            str(r[0])
            for r in session.execute(
                text(
                    f"""
                    {cte}
                    SELECT DISTINCT fl.bdate::text AS d
                    FROM filtered_lines fl
                    WHERE fl.sku IS NOT NULL
                    ORDER BY d DESC
                    LIMIT 14
                    """
                ),
                params,
            ).all()
        ]
    trend_dates = list(reversed(trend_dates_raw))
    sku_trend_rows: list[dict[str, Any]] = []
    if trend_skus and trend_dates:
        if use_prod_rollup:
            st_raw = session.execute(
                text(
                    f"""
                    SELECT p.sku, rp.business_date::text AS d, SUM(rp.net_sales_dec) AS net_dec
                    FROM rpt_daily_product_sales rp
                    JOIN std_products p ON p.product_id = rp.product_id
                    WHERE rp.tenant_id = :t
                      AND rp.business_date >= CAST(:tstart AS date)
                      AND rp.business_date < CAST(:pe AS date)
                      {rp_non_gift}
                      AND p.sku = ANY(:tsk)
                      AND rp.business_date::text = ANY(:tds)
                    GROUP BY p.sku, d
                    """
                ),
                {
                    "t": viewer.tenant_id,
                    "tstart": trend_dates[0],
                    "pe": filters.period_end,
                    "tsk": trend_skus,
                    "tds": trend_dates,
                },
            ).all()
        else:
            st_raw = session.execute(
                text(
                    f"""
                    {cte}
                    SELECT fl.sku, fl.bdate::text AS d, SUM(fl.net_amount) AS net_dec
                    FROM filtered_lines fl
                    WHERE fl.sku = ANY(:tsk) AND fl.bdate::text = ANY(:tds)
                    GROUP BY fl.sku, d
                    """
                ),
                {**params, "tsk": trend_skus, "tds": trend_dates},
            ).all()
        st_map: dict[str, dict[str, int]] = {}
        for sk, dt_s, ndec in st_raw:
            st_map.setdefault(str(sk), {})[str(dt_s)] = round_cents_decimal(Decimal(str(ndec or 0)))
        miss_d_set = set(ret_cov_prod["missing_dates"])
        for sk in trend_skus:
            dvals = [
                (
                    None
                    if (not sku_net_ok or dt_s in miss_d_set)
                    else st_map.get(sk, {}).get(dt_s, 0)
                )
                for dt_s in trend_dates
            ]
            sku_trend_rows.append(
                {
                    "sku": sk,
                    "name": sku_name_map.get(sk, sk),
                    "values_cents": dvals,
                }
            )
    sku_trend_heatmap = {
        "cols": [d[5:] for d in trend_dates],
        "rows": sku_trend_rows,
    }
    eff_pdim = filters.dim_key or "route"
    has_pdim = bool(
        session.scalar(
            text(
                "SELECT 1 FROM ont_entity_dimension_bindings"
                " WHERE tenant_id = :t AND dim_key = :dk LIMIT 1"
            ),
            {"t": viewer.tenant_id, "dk": eff_pdim},
        )
    )
    if has_pdim:
        heatmap_mode = "dimension"
        pr_dim_date = (
            "fl.bdate" if filters.dimension_as_of == "event_date" else "CAST(:as_of AS date)"
        )
        heat_cte, heat_params = (
            _filtered_sales_base_sql(viewer, filters, include_cost=False, session=session)
            if use_prod_rollup
            else (cte, params)
        )
        heat_rows_raw = session.execute(
            text(
                f"""
                {heat_cte}
                SELECT COALESCE(mn.name, '未绑定') AS row_name,
                       fl.sku AS col_name,
                       SUM(fl.net_amount) AS net_dec
                FROM filtered_lines fl
                {customer_dim_join_sql(pr_dim_date, "fl.store_id", alias="mn", dim_param=":pdk")}
                WHERE fl.sku IS NOT NULL
                GROUP BY row_name, fl.sku
                ORDER BY row_name, net_dec DESC
                """
            ),
            {**heat_params, "pdk": eff_pdim},
        ).all()
    else:
        heatmap_mode = "category"
        heat_rows_raw = []

    # WO-72: 品类×SKU 净销热力直接复用全量 sku_rows，免除重复扫描数百万行
    cat_map: dict[str, dict[str, int]] = {}
    for sr_cat in sku_rows:
        cat_map.setdefault(str(sr_cat["base_category"]), {})[str(sr_cat["sku"])] = (
            round_cents_decimal(Decimal(str(sr_cat["net_dec"] or 0)))
        )
    category_sku_heatmap = [
        {
            "name": cname,
            "values_cents": [
                (cat_map[cname].get(sk, 0) if sku_net_ok else None) for sk in top_skus
            ],
        }
        for cname in sorted(cat_map)
    ]

    if heatmap_mode == "dimension":
        dim_hmap: dict[str, dict[str, int]] = {}
        for rname, sk, ndec in heat_rows_raw:
            dim_hmap.setdefault(str(rname), {})[str(sk)] = round_cents_decimal(
                Decimal(str(ndec or 0))
            )
        heatmap_rows = [
            {
                "name": rn,
                "values_cents": [
                    (dim_hmap[rn].get(sk, 0) if sku_net_ok else None) for sk in top_skus
                ],
            }
            for rn in sorted(dim_hmap)
        ]
    else:
        heatmap_rows = category_sku_heatmap

    kpi: dict[str, Any] = {
        "active_sku_count": len(sku_items),
        "a_count": abc_counts["A"],
        "b_count": abc_counts["B"],
        "c_count": abc_counts["C"],
        "pending_abc_count": 0 if sku_net_ok else len(sku_items),
        "top3_concentration_pct": top3_share,
        "overall_distribution_pct": round(float(dist_res.summary["distribution_rate"]) * 100, 2),
        "opportunity_store_count": len(dist_res.items),
        "return_coverage_status": (
            ret_cov_prod["status"]
            if not ret_cov_prod["complete"]
            else ("unallocated_header_returns" if has_unalloc_hdr_ret else "complete")
        ),
        "return_coverage_missing_dates": ret_cov_prod["missing_dates"],
        "return_coverage_note": (
            ret_cov_prod["note"]
            or (
                "存在无 SKU 访销退单单头，单品净销售额、占比与 ABC 分级待核"
                if has_unalloc_hdr_ret
                else ""
            )
        ),
    }
    if can_cost:
        kpi["missing_cost_sku_count"] = missing_cost_skus

    # 补齐未铺货机会门店的历史采购额与末单日期，按历史采购额降序排（大户优先唤回）
    opp_raw = [dict(x) for x in dist_res.items[:50]]
    opp_keys = [str(x.get("canonical_key") or "") for x in opp_raw if x.get("canonical_key")]
    if opp_keys:
        use_opp_ru = can_use_daily_rollup(
            session, viewer.tenant_id, include_cost=False, has_product_filter=False
        ) and not bool(
            session.scalar(
                text(
                    "SELECT 1 FROM std_sales_orders"
                    " WHERE tenant_id = :t"
                    "   AND (is_reversal = TRUE OR order_status = 'header_only')"
                    " LIMIT 1"
                ),
                {"t": viewer.tenant_id},
            )
        )
        if use_opp_ru:
            opp_hist = session.execute(
                text(
                    """
                    SELECT v.canonical_key,
                           MAX(ru.business_date)::text AS last_order_date,
                           COALESCE(SUM(ru.gross_sales_dec), 0) AS hist_sales_dec
                    FROM rpt_daily_store_sales ru
                    JOIN v_canonical_customers v
                      ON v.tenant_id = ru.tenant_id AND v.customer_id = ru.customer_id
                    WHERE ru.tenant_id = :t
                      AND ru.sale_order_count > 0
                      AND v.canonical_key = ANY(CAST(:keys AS text[]))
                    GROUP BY v.canonical_key
                    """
                ),
                {"t": viewer.tenant_id, "keys": opp_keys},
            ).all()
        else:
            opp_hist = session.execute(
                text(
                    """
                    SELECT v.canonical_key,
                           MAX(o.business_date)::text AS last_order_date,
                           COALESCE(SUM(l.trade_qty * l.trade_unit_price_cents), 0)
                             AS hist_sales_dec
                    FROM std_sales_orders o
                    JOIN std_sales_order_lines l ON l.order_id = o.order_id
                    JOIN v_canonical_customers v
                      ON v.tenant_id = o.tenant_id
                     AND v.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
                    WHERE o.tenant_id = :t
                      AND o.order_status = 'confirmed'
                      AND NOT o.is_reversal
                      AND NOT EXISTS (
                          SELECT 1 FROM std_sales_orders rv
                           WHERE rv.tenant_id = o.tenant_id AND rv.is_reversal = TRUE
                             AND rv.order_status = 'confirmed' AND rv.original_doc_id = o.order_id
                      )
                      AND NOT l.is_free_gift
                      AND v.canonical_key = ANY(CAST(:keys AS text[]))
                    GROUP BY v.canonical_key
                    """
                ),
                {"t": viewer.tenant_id, "keys": opp_keys},
            ).all()
        opp_hist_map = {
            str(r[0]): (
                str(r[1]) if r[1] else None,
                round_cents_decimal(Decimal(str(r[2] or 0))),
            )
            for r in opp_hist
        }
        for item in opp_raw:
            ck_o = str(item.get("canonical_key") or "")
            ld, hs = opp_hist_map.get(ck_o, (None, 0))
            item["last_order_date"] = ld
            item["hist_sales_cents"] = hs
        opp_raw.sort(
            key=lambda x: (
                -int(x.get("hist_sales_cents") or 0),
                str(x.get("customer_name") or ""),
            )
        )

    # 主力 A 类爆品铺货缺口机会店（已开单但尚未铺齐头部主力 A 类品的活跃终端，供业务员精准加品）
    top_a_specs = [
        (str(x["sku"]), str(x.get("product_name") or x["sku"]))
        for x in sku_items
        if x.get("abc_class") == "A"
    ][:6]
    if not top_a_specs:
        top_a_specs = [
            (str(x["sku"]), str(x.get("product_name") or x["sku"])) for x in sku_items[:6]
        ]
    sku_gap_stores: list[dict[str, Any]] = []
    if top_a_specs:
        top_a_codes = [s[0] for s in top_a_specs]
        top_a_name_map = dict(top_a_specs)
        # WO-72: 无商品过滤且无红冲单且日汇总干净时，先从 rpt_daily_store_sales 锁定 Top 60 终端店，
        # 再仅对这 60 家店查在售 SKU 集合，避免扫描全部 255 万行！
        use_gap_fast = (
            use_prod_rollup
            and not filters.sku
            and not filters.category
            and not bool(
                session.scalar(
                    text(
                        "SELECT 1 FROM std_sales_orders"
                        " WHERE tenant_id = :t AND is_reversal = TRUE"
                        "   AND order_status IN ('confirmed', 'header_only')"
                        "   AND business_date >= CAST(:ps AS date)"
                        "   AND business_date < CAST(:pe AS date)"
                        " LIMIT 1"
                    ),
                    {"t": viewer.tenant_id, "ps": filters.period_start, "pe": filters.period_end},
                )
            )
        )
        if use_gap_fast:
            top60_rows = (
                session.execute(
                    text(
                        f"""
                        WITH {_STORE_LATEST_ROUTE_CTE},
                        canon_terminals AS MATERIALIZED (
                            SELECT customer_id, canonical_key, name
                            FROM v_canonical_customers
                            WHERE tenant_id = :t AND customer_role = 'terminal'
                        ),
                        ru_store AS (
                            SELECT ru.customer_id AS store_id,
                                   MAX(NULLIF(ru.route_name_key, '')) AS route_name,
                                   SUM(ru.gross_sales_dec) AS gross_dec
                            FROM rpt_daily_store_sales ru
                            WHERE ru.tenant_id = :t
                              AND ru.business_date >= CAST(:ps AS date)
                              AND ru.business_date < CAST(:pe AS date)
                              AND ru.sale_order_count > 0
                            GROUP BY ru.customer_id
                        )
                        SELECT v.canonical_key,
                               MIN(v.name) AS customer_name,
                               COALESCE(
                                   MAX(sr.route_name),
                                   MAX(s.route_name),
                                   '未分配区域'
                               ) AS route_label,
                               SUM(s.gross_dec) AS period_gross_dec,
                               ARRAY_AGG(DISTINCT v.customer_id) AS cids
                        FROM ru_store s
                        JOIN canon_terminals v ON v.customer_id = s.store_id
                        LEFT JOIN store_latest_route sr ON sr.store_id = s.store_id
                        GROUP BY v.canonical_key
                        ORDER BY period_gross_dec DESC
                        LIMIT 60
                        """
                    ),
                    {
                        "t": viewer.tenant_id,
                        "ps": filters.period_start,
                        "pe": filters.period_end,
                        "as_of": filters.as_of_date,
                    },
                )
                .mappings()
                .all()
            )
            top60_cids = [int(cid) for r in top60_rows for cid in (r["cids"] or [])]
            cid_to_ckey = {
                int(cid): str(r["canonical_key"])
                for r in top60_rows
                for cid in (r["cids"] or [])
            }
            sku_by_ckey: dict[str, tuple[int, list[str]]] = {}
            if top60_cids:
                gap_sku_rows = session.execute(
                    text(
                        """
                        SELECT COALESCE(o.delivery_store_id, o.billing_customer_id) AS cid,
                               p.sku
                        FROM std_sales_orders o
                        JOIN std_sales_order_lines l ON l.order_id = o.order_id
                        JOIN std_products p ON p.product_id = l.product_id
                        WHERE o.tenant_id = :t
                          AND o.business_date >= CAST(:ps AS date)
                          AND o.business_date < CAST(:pe AS date)
                          AND o.order_status IN ('confirmed', 'header_only')
                          AND NOT o.is_reversal
                          AND NOT l.is_free_gift
                          AND COALESCE(o.delivery_store_id, o.billing_customer_id)
                              = ANY(CAST(:cids AS bigint[]))
                        GROUP BY 1, 2
                        """
                    ),
                    {
                        "t": viewer.tenant_id,
                        "ps": filters.period_start,
                        "pe": filters.period_end,
                        "cids": top60_cids,
                    },
                ).all()
                top_a_set = set(top_a_codes)
                skus_per_ckey: dict[str, set[str]] = {}
                for cid_v, sk_v in gap_sku_rows:
                    ck_m = cid_to_ckey.get(int(cid_v))
                    if ck_m is not None:
                        skus_per_ckey.setdefault(ck_m, set()).add(str(sk_v))
                for ck_m, sk_set in skus_per_ckey.items():
                    sku_by_ckey[ck_m] = (len(sk_set), sorted(sk_set & top_a_set))
            store_sku_rows: Sequence[Any] = [
                {
                    **dict(r),
                    "active_sku_cnt": sku_by_ckey.get(str(r["canonical_key"]), (0, []))[0],
                    "bought_skus": sku_by_ckey.get(str(r["canonical_key"]), (0, []))[1],
                }
                for r in top60_rows
            ]
        else:
            gap_cte, gap_params = (
                _filtered_sales_base_sql(viewer, filters, include_cost=False, session=session)
                if use_prod_rollup
                else (cte, params)
            )
            store_sku_rows = (
                session.execute(
                    text(
                        f"""
                    {gap_cte},
                    {_STORE_LATEST_ROUTE_CTE},
                    canon_terminals AS MATERIALIZED (
                        SELECT customer_id, canonical_key, name
                        FROM v_canonical_customers
                        WHERE tenant_id = :t AND customer_role = 'terminal'
                    ),
                    fl_store_sku AS MATERIALIZED (
                        SELECT fl.store_id,
                               fl.sku,
                               MAX(fl.route_name) AS route_name,
                               SUM(fl.gross_sale_amount) AS gross_dec
                        FROM filtered_lines fl
                        WHERE fl.kind = 'sale' AND NOT fl.is_reversal
                        GROUP BY fl.store_id, fl.sku
                    )
                    SELECT v.canonical_key,
                           MIN(v.name) AS customer_name,
                           COALESCE(
                               MAX(sr.route_name),
                               MAX(s.route_name),
                               '未分配区域'
                           ) AS route_label,
                           SUM(s.gross_dec) AS period_gross_dec,
                           COUNT(DISTINCT s.sku) AS active_sku_cnt,
                           ARRAY_AGG(DISTINCT s.sku) FILTER (
                               WHERE s.sku = ANY(:top_a_codes)
                           ) AS bought_skus
                    FROM fl_store_sku s
                    JOIN canon_terminals v ON v.customer_id = s.store_id
                    LEFT JOIN store_latest_route sr ON sr.store_id = s.store_id
                    GROUP BY v.canonical_key
                    ORDER BY period_gross_dec DESC
                    LIMIT 60
                    """
                    ),
                    {**gap_params, "top_a_codes": top_a_codes},
                )
                .mappings()
                .all()
            )
        for r in store_sku_rows:
            bought_set = {str(s) for s in (r["bought_skus"] or [])}
            missing_codes = [c for c in top_a_codes if c not in bought_set]
            if not missing_codes:
                continue
            sku_gap_stores.append(
                {
                    "canonical_key": str(r["canonical_key"]),
                    "customer_name": str(r["customer_name"]),
                    "dim_node_name": str(r["route_label"] or "未分配区域"),
                    "period_sales_cents": round_cents_decimal(
                        Decimal(str(r["period_gross_dec"] or 0))
                    ),
                    "active_sku_count": int(r["active_sku_cnt"] or 0),
                    "missing_a_count": len(missing_codes),
                    "missing_a_names": [top_a_name_map[c] for c in missing_codes[:3]],
                }
            )
            if len(sku_gap_stores) >= 15:
                break

    return TabEnvelope(
        tab="products",
        meta=_meta(viewer, filters),
        availability=AvailabilityBlock(status="ready"),
        data={
            "kpi": kpi,
            "pareto": pareto_rows,
            "sku_items": sku_items,
            "product_quadrant": {
                "items": prod_quad_items,
                "x_metric": pq_x_metric,
                "x_median": pq_x_med_out,
                "y_median": pq_y_med,
                "median_population_count": prod_quad_pop_count,
                "display_count": len(prod_quad_items),
                "display_net_cents": prod_quad_display_net,
                "omitted_count": len(prod_quad_omitted),
                "omitted_net_cents": prod_quad_omitted_net,
                "positive_sku_count": sum(
                    1 for x in prod_quad_all if (x.get("net_sales_cents") or 0) > 0
                ),
            },
            "category_summary": category_summary,
            "return_coverage": ret_cov_prod,
            "opportunity_stores": opp_raw,
            "sku_gap_opportunity_stores": sku_gap_stores,
            "heatmap_mode": heatmap_mode,
            "heatmap_cols": top_skus,
            "heatmap_col_labels": heatmap_col_labels,
            "heatmap_rows": heatmap_rows,
            "category_sku_heatmap": category_sku_heatmap,
            "sku_trend_heatmap": sku_trend_heatmap,
        },
        disclosure=_disclosure_out(disc, viewer),
    )


# ─────────────────────────────────────────────────────────────────────────────
# Tab 10 (纳入 WO-28A): Efficiency (👥 人效)
# ─────────────────────────────────────────────────────────────────────────────


def query_efficiency(
    session: Session, viewer: ViewerContext, filters: CockpitFilters
) -> TabEnvelope:
    l1_ok, missing = _l1_ready(session, viewer)
    has_assign = table_has_rows(session, viewer, "std_assignments")
    disc = _same_session_disclosure(
        session,
        viewer.tenant_id,
        caliber_note=(
            f"业务员人效分析（期间 {filters.period_label}；共管门店在团队总额中严格去重）"
        ),
        dim_key=filters.dim_key,
    )
    if not l1_ok or not has_assign:
        if l1_ok and not has_assign and _has_raw_order_salesperson(session, viewer):
            can_cost = viewer.role in COST_VISIBLE_ROLES
            cte, params = _filtered_sales_base_sql(
        viewer, filters, include_cost=can_cost, session=session
    )
            gp_sql = gp1_agg_select_sql("fl", round_int=True) if can_cost else ""
            ot_rows = (
                session.execute(
                    text(
                        f"""
                    {cte},
                    latest_ord_sp AS (
                        SELECT DISTINCT ON (payload->>'doc_no')
                               payload->>'doc_no' AS doc_no,
                               COALESCE(
                                   NULLIF(TRIM(payload->>'业务员'), ''),
                                   NULLIF(TRIM(payload->>'salesperson'), ''),
                                   NULLIF(TRIM(payload->>'经手人'), ''),
                                   '未填开单人'
                               ) AS sp_name
                        FROM raw_documents
                        WHERE tenant_id = :t
                          AND doc_type = 'sales_orders'
                          AND (payload->>'doc_no') IS NOT NULL
                        ORDER BY (payload->>'doc_no'), id DESC
                    )
                    SELECT COALESCE(sp.sp_name, '未填开单人') AS rep_name,
                           SUM(fl.net_amount) AS net_dec,
                           SUM(fl.gross_sale_amount) AS gross_dec,
                           COUNT(DISTINCT CASE WHEN fl.kind='sale' AND NOT fl.is_reversal
                                               THEN fl.doc_no END) AS order_count,
                           COUNT(DISTINCT CASE WHEN fl.kind='sale' AND NOT fl.is_reversal
                                               THEN fl.store_id END) AS ordered_stores,
                           COUNT(DISTINCT CASE WHEN fl.kind='sale' AND NOT fl.is_reversal
                                               THEN fl.sku END) AS active_skus
                           {gp_sql}
                    FROM filtered_lines fl
                    LEFT JOIN latest_ord_sp sp ON sp.doc_no = fl.doc_no
                    WHERE fl.kind = 'sale'
                    GROUP BY rep_name
                    ORDER BY gross_dec DESC
                    """
                    ),
                    params,
                )
                .mappings()
                .all()
            )
            rep_rows_ot: list[dict[str, Any]] = []
            for r in ot_rows:
                gc = round_cents_decimal(Decimal(str(r["gross_dec"] or 0)))
                oc = int(r["order_count"] or 0)
                st_cnt = int(r["ordered_stores"] or 0)
                row_ot: dict[str, Any] = {
                    "rep_user_id": f"order_taker:{r['rep_name']}",
                    "rep_name": str(r["rep_name"]),
                    "gross_sales_cents": gc,
                    "net_sales_cents": None,
                    "order_count": oc,
                    "ordered_terminals": st_cnt,
                    "active_skus": int(r["active_skus"] or 0),
                    "avg_order_cents": round_cents_decimal(Decimal(gc) / Decimal(oc))
                    if oc > 0
                    else None,
                    "avg_store_output_cents": round_cents_decimal(Decimal(gc) / Decimal(st_cnt))
                    if st_cnt > 0
                    else None,
                }
                if can_cost:
                    gp1 = int(r["gp1_cents"] or 0)
                    cov = int(r["cov_cents"] or 0)
                    cov_r = int(r["cov_cost_rows"] or 0)
                    miss_r = int(r["miss_cost_rows"] or 0)
                    if miss_r > 0 and cov_r == 0:
                        row_ot["gross_profit_one_cents"] = None
                        row_ot["gross_margin_one_pct"] = None
                    else:
                        row_ot["gross_profit_one_cents"] = gp1
                        row_ot["gross_margin_one_pct"] = safe_ratio_pct(gp1, cov)
                rep_rows_ot.append(row_ot)
            team_sum = _compute_period_summary(session, viewer, filters)
            ot_quad, qx, qy = median_quadrant(
                rep_rows_ot,
                "ordered_terminals",
                "gross_sales_cents",
                ("高产稳健开单人", "大单集中开单人", "广覆待提开单人", "起步跟进开单人"),
            )
            ot_disc = Disclosure(
                cutoff_at=disc.cutoff_at,
                caliber_note=(
                    f"开单人业绩只读视图（期间 {filters.period_label}；"
                    "按销售单「业务员」字段只读统计开单产出，不代表片区管辖考核，未写入员工权限表）"
                ),
                quarantine_pending_rows=disc.quarantine_pending_rows,
                quarantine_pending_amount_cents=disc.quarantine_pending_amount_cents,
                unbound_dimension_rows=disc.unbound_dimension_rows,
                missing_expiry_rows=disc.missing_expiry_rows,
                note=disc.note,
            )
            return TabEnvelope(
                tab="efficiency",
                meta=_meta(viewer, filters),
                availability=AvailabilityBlock(
                    status="partial",
                    missing_tables=["std_assignments"],
                    unlock_hint="当前按销售单「业务员」字段只读统计开单产出；导入正式片区管辖表后可解锁管辖开单率与个人片区视图",
                ),
                data={
                    "scope": "order_taker_derived",
                    "team_kpi": {
                        "active_rep_count": len(rep_rows_ot),
                        "team_net_sales_cents": team_sum.get("net_sales_cents"),
                        "team_gross_sales_cents": team_sum.get("gross_sales_cents"),
                        "valid_order_count": team_sum.get("valid_order_count", 0),
                        "active_store_count": team_sum.get("active_store_count", 0),
                    },
                    "rep_rows": rep_rows_ot,
                    "quadrant": {"items": ot_quad, "x_median": qx, "y_median": qy},
                },
                disclosure=_disclosure_out(ot_disc, viewer),
            )
        miss = [*missing]
        if not has_assign:
            miss.append("std_assignments")
        return TabEnvelope(
            tab="efficiency",
            meta=_meta(viewer, filters),
            availability=AvailabilityBlock(
                status="locked",
                missing_tables=miss,
                unlock_hint="导入业务员片区归属表及销售明细后解锁业务员人效考核",
            ),
            data={},
            disclosure=_disclosure_out(disc, viewer),
        )

    is_sales = viewer.role == "sales"
    can_cost = viewer.role in COST_VISIBLE_ROLES
    rep_filter_sql = " AND a.rep_user_id = current_setting('app.user_id', true)" if is_sales else ""

    # 先对同一 (rep_user_id, customer_id) 去重，防止多品线归属导致单人内部重复计数
    assign_rows = session.execute(
        text(
            f"""
            SELECT DISTINCT a.rep_user_id, c.customer_id, c.customer_role
            FROM std_assignments a
            JOIN std_customers c ON c.customer_id = a.customer_id
            WHERE a.tenant_id = :t
              AND a.valid_to IS NULL
              {rep_filter_sql}
            """
        ),
        {"t": viewer.tenant_id},
    ).all()

    rep_terminals: dict[str, set[int]] = {}
    terminal_reps: dict[int, set[str]] = {}
    for rep_id, cid, crole in assign_rows:
        rid = str(rep_id)
        cid_i = int(cid)
        rep_terminals.setdefault(rid, set())
        if str(crole) == "terminal":
            rep_terminals[rid].add(cid_i)
            terminal_reps.setdefault(cid_i, set()).add(rid)

    shared_terminal_count = sum(1 for reps in terminal_reps.values() if len(reps) >= 2)
    if shared_terminal_count > 0:
        disc = Disclosure(
            cutoff_at=disc.cutoff_at,
            caliber_note=f"{disc.caliber_note}；其中共管终端门店 {shared_terminal_count} 家",
            quarantine_pending_rows=disc.quarantine_pending_rows,
            quarantine_pending_amount_cents=disc.quarantine_pending_amount_cents,
            unbound_dimension_rows=disc.unbound_dimension_rows,
            missing_expiry_rows=disc.missing_expiry_rows,
            note=disc.note,
        )

    cte, params = _filtered_sales_base_sql(
        viewer, filters, include_cost=can_cost, session=session
    )
    gp_sql = gp1_agg_select_sql("fl", round_int=True) if can_cost else ""
    rep_sales_rows = (
        session.execute(
            text(
                f"""
            {cte},
            active_assign AS (
                SELECT DISTINCT a.rep_user_id, a.customer_id
                FROM std_assignments a
                WHERE a.tenant_id = :t AND a.valid_to IS NULL {rep_filter_sql}
            )
            SELECT aa.rep_user_id,
                   COALESCE(SUM(fl.gross_sale_amount), 0) AS gross_dec,
                   COALESCE(SUM(fl.return_amount), 0) AS ret_dec,
                   COALESCE(SUM(fl.net_amount), 0) AS net_dec,
                   COUNT(DISTINCT CASE WHEN fl.kind='sale' AND NOT fl.is_reversal
                                       THEN fl.doc_no END)
                     AS order_count,
                   COUNT(DISTINCT CASE WHEN fl.kind='sale' AND NOT fl.is_reversal
                                            AND c.customer_role='terminal'
                                       THEN fl.store_id END)
                     AS ordered_terminals,
                   COUNT(DISTINCT CASE WHEN fl.kind='sale' AND NOT fl.is_reversal THEN fl.sku END)
                     AS active_skus
                   {gp_sql}
            FROM active_assign aa
            LEFT JOIN filtered_lines fl ON fl.store_id = aa.customer_id
            LEFT JOIN std_customers c ON c.customer_id = fl.store_id
            GROUP BY aa.rep_user_id
            ORDER BY net_dec DESC, aa.rep_user_id
            """
            ),
            params,
        )
        .mappings()
        .all()
    )

    # 门店生命周期按终端汇总（仅一次查询）
    lc = store_lifecycle(
        session,
        viewer.tenant_id,
        filters.as_of_date,
        dim_key=filters.dim_key,
        dim_node_code=filters.dim_node,
    )
    # customer_id -> lifecycle status（按 canonical_key 关联，防止重名客户串态）
    cid_to_status: dict[int, str] = {}
    lc_by_ckey = {str(it["canonical_key"]): str(it["status"]) for it in lc.items}
    cust_ck_rows = session.execute(
        text(
            "SELECT v.customer_id, v.canonical_key FROM v_canonical_customers v"
            " WHERE v.tenant_id = :t AND v.customer_role = 'terminal'"
            + _sales_cust_scope_sql(viewer, "v.customer_id")
        ),
        {"t": viewer.tenant_id},
    ).all()
    for cid_v, ckey_v in cust_ck_rows:
        st = lc_by_ckey.get(str(ckey_v))
        if st:
            cid_to_status[int(cid_v)] = st

    # 已核公司事实跟进数
    fact_rows = session.execute(
        text(
            f"""
            WITH active_assign AS (
                SELECT DISTINCT a.rep_user_id, a.customer_id
                FROM std_assignments a
                WHERE a.tenant_id = :t AND a.valid_to IS NULL {rep_filter_sql}
            )
            SELECT aa.rep_user_id, COUNT(DISTINCT f.fact_id) AS fact_cnt
            FROM active_assign aa
            JOIN kb_company_customer_facts f
              ON f.tenant_id = :t AND f.customer_id = aa.customer_id
            GROUP BY aa.rep_user_id
            """
        ),
        {"t": viewer.tenant_id},
    ).all()
    facts_by_rep = {str(r[0]): int(r[1] or 0) for r in fact_rows}

    # 按人 × 自然周走势
    rep_week_rows = session.execute(
        text(
            f"""
            {cte},
            active_assign AS (
                SELECT DISTINCT a.rep_user_id, a.customer_id
                FROM std_assignments a
                WHERE a.tenant_id = :t AND a.valid_to IS NULL {rep_filter_sql}
            )
            SELECT aa.rep_user_id,
                   to_char(date_trunc('week', fl.bdate)::date, 'IYYY-"W"IW') AS week_label,
                   SUM(fl.net_amount) AS net_dec
            FROM active_assign aa
            JOIN filtered_lines fl ON fl.store_id = aa.customer_id
            GROUP BY aa.rep_user_id, week_label
            ORDER BY aa.rep_user_id, week_label
            """
        ),
        params,
    ).all()
    week_labels = sorted({str(r[1]) for r in rep_week_rows})
    ps_d = date.fromisoformat(filters.period_start)
    pe_d = date.fromisoformat(filters.period_end)
    eff_week_days: dict[str, int] = {}
    for wl in week_labels:
        yr_s, wk_s = wl.split("-W", 1)
        ws_d = date.fromisoformat(f"{yr_s}-W{wk_s}-1")
        we_d = ws_d + timedelta(days=7)
        eff_week_days[wl] = max(1, (min(we_d, pe_d) - max(ws_d, ps_d)).days)
    rep_weekly_matrix = _build_week_matrix(
        rep_week_rows, week_labels, limit=50, week_days=eff_week_days
    )

    ret_cov_eff = return_coverage_for_period(
        session, viewer.tenant_id, filters.period_start, filters.period_end
    )
    has_unalloc_eff, _, _ = (
        _unallocated_header_return_scope(session, viewer, filters)
        if (filters.sku or filters.category)
        else (False, set(), set())
    )
    ret_eff_ok = bool(ret_cov_eff["complete"]) and not has_unalloc_eff
    display_by_rep: dict[str, str] = {}
    if viewer.role in {"boss", "admin"}:
        user_rows = session.execute(
            text(
                "SELECT username, display_name, sales_rep_id"
                " FROM sys_users WHERE tenant_id = :t AND is_active = TRUE"
            ),
            {"t": viewer.tenant_id},
        ).all()
        for uname, dname, srep in user_rows:
            dn = str(dname or "").strip()
            if not dn:
                continue
            if srep and str(srep).strip():
                display_by_rep[str(srep).strip()] = dn
            if uname and str(uname).strip():
                display_by_rep.setdefault(str(uname).strip(), dn)
    elif is_sales:
        raw_dn = getattr(viewer, "display_name", None)
        dn_self = str(raw_dn or "").strip()
        if dn_self:
            display_by_rep.setdefault(viewer.user_id, dn_self)

    rep_rows: list[dict[str, Any]] = []
    for r in rep_sales_rows:
        rid = str(r["rep_user_id"])
        short_default = re.split(r"[（(]", rid, maxsplit=1)[0].strip() or rid
        rep_disp = display_by_rep.get(rid, short_default)
        managed_terms = rep_terminals.get(rid, set())
        managed_cnt = len(managed_terms)
        ord_terms = int(r["ordered_terminals"] or 0)
        net_c_opt: int | None = (
            round_cents_decimal(Decimal(str(r["net_dec"] or 0))) if ret_eff_ok else None
        )
        gross_c = round_cents_decimal(Decimal(str(r["gross_dec"] or 0)))
        ret_c = round_cents_decimal(Decimal(str(r["ret_dec"] or 0)))
        ocnt = int(r["order_count"] or 0)

        lc_counts = {"new": 0, "active": 0, "silent": 0, "churn_risk": 0}
        for cid_v in managed_terms:
            st = cid_to_status.get(cid_v)
            if st in lc_counts:
                lc_counts[st] += 1

        row_item: dict[str, Any] = {
            "rep_user_id": rid,
            "rep_display_name": rep_disp,
            "managed_terminals": managed_cnt,
            "ordered_terminals": ord_terms,
            "terminal_open_rate_pct": safe_ratio_pct(ord_terms, managed_cnt),
            "new_stores": lc_counts["new"],
            "active_stores": lc_counts["active"],
            "silent_stores": lc_counts["silent"],
            "churn_risk_stores": lc_counts["churn_risk"],
            "net_sales_cents": net_c_opt,
            "order_count": ocnt,
            "avg_order_value_cents": (
                round_cents_decimal(Decimal(net_c_opt) / Decimal(ocnt))
                if (ret_eff_ok and net_c_opt is not None and ocnt > 0)
                else None
            ),
            "avg_store_output_cents": (
                round_cents_decimal(Decimal(net_c_opt) / Decimal(managed_cnt))
                if (ret_eff_ok and net_c_opt is not None and managed_cnt > 0)
                else None
            ),
            "active_skus": int(r["active_skus"] or 0),
            "return_rate_pct": safe_ratio_pct(ret_c, gross_c) if ret_eff_ok else None,
            "verified_fact_count": facts_by_rep.get(rid, 0),
        }
        if can_cost:
            gp1 = int(r["gp1_cents"] or 0)
            cov = int(r["cov_cents"] or 0)
            cov_r = int(r["cov_cost_rows"] or 0)
            mrows = int(r["miss_cost_rows"] or 0)
            if mrows > 0 and cov_r == 0:
                row_item["gross_profit_one_cents"] = None
                row_item["gross_margin_one_pct"] = None
            else:
                row_item["gross_profit_one_cents"] = gp1
                row_item["gross_margin_one_pct"] = safe_ratio_pct(gp1, cov)
            row_item["missing_cost_rows"] = mrows
        rep_rows.append(row_item)

    if is_sales:
        # 严格本人视图：不返回他人、不返回排名、不返回团队均值与总人数
        self_row = rep_rows[0] if rep_rows else {}
        return TabEnvelope(
            tab="efficiency",
            meta=_meta(viewer, filters),
            availability=AvailabilityBlock(status="ready"),
            data={
                "scope": "self",
                "self_kpi": self_row,
                "week_labels": week_labels,
                "weekly_matrix": rep_weekly_matrix,
                "rep_rows": rep_rows,
            },
            disclosure=_disclosure_out(disc, viewer),
        )

    # 团队视图（boss/finance/admin/ops/scm）：顶部总额严格走全公司去重口径
    active_rep_cnt = len(rep_rows)
    team_summary = _compute_period_summary(session, viewer, filters)
    team_net: int | None = (
        int(team_summary["net_sales_cents"])
        if team_summary["net_sales_cents"] is not None
        else None
    )
    total_managed_unique = len(terminal_reps)
    # 团队开单数仅统计有效归属的 terminal 门店，确保与 total_managed_unique 同母体（开单率<=100%）
    total_ordered_unique = int(
        session.scalar(
            text(
                f"""
                {cte}
                SELECT COUNT(DISTINCT CASE
                    WHEN fl.kind = 'sale' AND NOT fl.is_reversal AND c.customer_role = 'terminal'
                     AND EXISTS (
                         SELECT 1 FROM std_assignments a
                         WHERE a.tenant_id = :t AND a.customer_id = fl.store_id
                           AND a.valid_to IS NULL
                     )
                    THEN fl.store_id END)
                FROM filtered_lines fl
                JOIN std_customers c ON c.customer_id = fl.store_id
                """
            ),
            params,
        )
        or 0
    )
    total_orders = int(team_summary["valid_order_count"])
    total_new_unique = int(lc.summary.get("new", 0))

    team_kpi: dict[str, Any] = {
        "active_rep_count": active_rep_cnt,
        "team_net_sales_cents": team_net,
        "avg_net_sales_per_rep_cents": (
            round_cents_decimal(Decimal(team_net) / Decimal(active_rep_cnt))
            if (team_net is not None and active_rep_cnt > 0)
            else None
        ),
        "avg_orders_per_rep": (
            round(total_orders / active_rep_cnt, 1) if active_rep_cnt > 0 else 0.0
        ),
        "avg_terminals_per_rep": round(total_managed_unique / active_rep_cnt, 1)
        if active_rep_cnt > 0
        else 0.0,
        "team_terminal_open_rate_pct": safe_ratio_pct(total_ordered_unique, total_managed_unique),
        "avg_store_output_cents": (
            round_cents_decimal(Decimal(team_net) / Decimal(total_managed_unique))
            if (team_net is not None and total_managed_unique > 0)
            else None
        ),
        "avg_new_stores_per_rep": round(total_new_unique / active_rep_cnt, 1)
        if active_rep_cnt > 0
        else 0.0,
        "shared_terminal_count": shared_terminal_count,
    }
    if can_cost and "gross_profit_one_cents" in team_summary:
        gp1_tot = team_summary["gross_profit_one_cents"]
        team_kpi["team_gross_profit_one_cents"] = gp1_tot
        if gp1_tot is None:
            team_kpi["avg_gross_profit_one_per_rep_cents"] = None
        else:
            team_kpi["avg_gross_profit_one_per_rep_cents"] = (
                round_cents_decimal(Decimal(int(gp1_tot)) / Decimal(active_rep_cnt))
                if active_rep_cnt > 0
                else 0
            )
        team_kpi["missing_cost_rows"] = int(team_summary.get("missing_cost_rows", 0))
        team_kpi["covered_cost_rows"] = int(team_summary.get("covered_cost_rows", 0))
        team_kpi["total_cost_rows"] = int(team_summary.get("total_cost_rows", 0))
        team_kpi["cost_coverage_status"] = team_summary.get("cost_coverage_status")

    quad_items, x_med, y_med = (
        median_quadrant(
            rep_rows,
            "managed_terminals",
            "net_sales_cents",
            ("高产标杆", "深耕挖潜", "广覆低产", "待辅导"),
        )
        if ret_eff_ok
        else ([], None, None)
    )

    ranking_out: list[dict[str, Any]] = []
    if ret_eff_ok:
        rank_source = sorted(
            (r for r in rep_rows if r.get("net_sales_cents") is not None),
            key=lambda x: (-int(x["net_sales_cents"]), str(x["rep_user_id"])),
        )
        net_counts: dict[int, int] = {}
        for sr in rank_source:
            nv = int(sr["net_sales_cents"])
            net_counts[nv] = net_counts.get(nv, 0) + 1
        asc_nets = sorted(
            rank_source, key=lambda x: (int(x["net_sales_cents"]), str(x["rep_user_id"]))
        )
        bottom_rank_by_val: dict[int, int] = {}
        for b_pos, b_sr in enumerate(asc_nets, start=1):
            b_nv = int(b_sr["net_sales_cents"])
            if b_nv not in bottom_rank_by_val:
                bottom_rank_by_val[b_nv] = b_pos
        cur_rank = 0
        prev_net: int | None = None
        for pos_idx, sr in enumerate(rank_source, start=1):
            nv = int(sr["net_sales_cents"])
            if prev_net is None or nv != prev_net:
                cur_rank = pos_idx
                prev_net = nv
            ranking_out.append(
                {
                    "rep_user_id": sr["rep_user_id"],
                    "rep_display_name": sr.get("rep_display_name") or sr["rep_user_id"],
                    "net_sales_cents": nv,
                    "rank": cur_rank,
                    "bottom_rank": bottom_rank_by_val[nv],
                    "tied": net_counts[nv] > 1,
                    "tied_count": net_counts[nv],
                }
            )

    return TabEnvelope(
        tab="efficiency",
        meta=_meta(viewer, filters),
        availability=AvailabilityBlock(status="ready"),
        data={
            "scope": "team",
            "team_kpi": team_kpi,
            "quadrant": {"items": quad_items, "x_median": x_med, "y_median": y_med},
            "ranking_metric": "net_sales_cents" if ret_eff_ok else None,
            "ranking": ranking_out,
            "week_labels": week_labels,
            "weekly_matrix": rep_weekly_matrix,
            "rep_rows": rep_rows,
        },
        disclosure=_disclosure_out(disc, viewer),
    )
