"""WO-72 Wave 3: RLS 普通日汇总表刷新与资格判定。

设计红线：
1. 底层为普通表（rpt_daily_store_sales + rpt_rollup_state）启用 FORCE RLS，严禁使用物化视图；
2. 已核成本收入/毛利与缺成本收入严格分列，去重类指标（如 active_skus）不存日表直接相加；
3. 任意底层销售/退货表改动由语句级触发器瞬时标脏（is_dirty=TRUE），查询发现脏或存在超退
   （has_any_over_return=TRUE）时自动无缝回退实时 SQL，保证与实时口径 100% 数值一致。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.reconcile.cost_evidence import (
    COSTED_SALES_LINES_SQL,
    over_returned_source_lines_sql,
)


def tenant_has_legacy_zhoupu_batches(session: Session, tenant_id: str) -> bool:
    """检查租户是否存在未带新证据版本的舟谱历史批次（无舟谱批次时跳过昂贵反连接）。"""
    ro_key = session.info.get("_smb_ro_cache_key")
    cache: dict[Any, bool] | None = None
    ck: Any = None
    if ro_key is not None:
        cache = session.info.setdefault("_smb_ro_has_legacy_zp", {})
        ck = (ro_key, tenant_id)
        if ck in cache:
            return cache[ck]
    has_zp = bool(
        session.scalar(
            text(
                "SELECT 1 FROM sync_batches b"
                " WHERE b.tenant_id = :t"
                "   AND ("
                "       starts_with(b.exporter_name, 'auto_fetch:zhoupu:')"
                "       OR ("
                "           b.exporter_name = 'auto_fetch:zhoupu'"
                "           AND NOT EXISTS ("
                "               SELECT 1 FROM raw_documents d"
                "               WHERE d.tenant_id = b.tenant_id AND d.batch_id = b.batch_id"
                "                 AND d.doc_type = 'zhoupu_sales_evidence'"
                "                 AND d.payload->'version' = '1'::jsonb"
                "           )"
                "       )"
                "   )"
                " LIMIT 1"
            ),
            {"t": tenant_id},
        )
    )
    if cache is not None and ck is not None:
        cache[ck] = has_zp
    return has_zp


def tenant_has_linked_return_lines(session: Session, tenant_id: str) -> bool:
    """检查租户是否存在带 source_line_id 的退货明细行（无则跳过超退 CTE）。"""
    ro_key = session.info.get("_smb_ro_cache_key")
    cache: dict[Any, bool] | None = None
    ck: Any = None
    if ro_key is not None:
        cache = session.info.setdefault("_smb_ro_has_linked_ret", {})
        ck = (ro_key, tenant_id)
        if ck in cache:
            return cache[ck]
    has_lr = bool(
        session.scalar(
            text(
                "SELECT 1 FROM std_return_lines"
                " WHERE tenant_id = :t AND source_line_id IS NOT NULL"
                " LIMIT 1"
            ),
            {"t": tenant_id},
        )
    )
    if cache is not None and ck is not None:
        cache[ck] = has_lr
    return has_lr


def can_use_daily_rollup(
    session: Session,
    tenant_id: str,
    *,
    include_cost: bool,
    has_product_filter: bool,
) -> bool:
    """判定当前查询能否安全走 rpt_daily_store_sales 日汇总快路径。"""
    if has_product_filter:
        return False
    ro_key = session.info.get("_smb_ro_cache_key")
    state_cache: dict[Any, tuple[bool, bool] | None] | None = None
    ck: Any = None
    state: tuple[bool, bool] | None = None
    if ro_key is not None:
        state_cache = session.info.setdefault("_smb_ro_rollup_state", {})
        ck = (ro_key, tenant_id)
        if ck in state_cache:
            state = state_cache[ck]
    if state is None and (state_cache is None or ck not in state_cache):
        row = session.execute(
            text(
                "SELECT s.is_dirty, s.has_any_over_return,"
                "       EXISTS ("
                "           SELECT 1 FROM public.rpt_rollup_dirty_marks m"
                "           WHERE m.tenant_id = s.tenant_id"
                "       ) AS has_dirty_mark"
                " FROM public.rpt_rollup_state s"
                " WHERE s.tenant_id = :t"
            ),
            {"t": tenant_id},
        ).first()
        state = (bool(row[0]) or bool(row[2]), bool(row[1])) if row is not None else None
        if state_cache is not None and ck is not None:
            state_cache[ck] = state
    if state is None:
        return False
    is_dirty, has_any_over_return = state
    if is_dirty:
        return False
    return not (include_cost and has_any_over_return)


def can_use_daily_product_rollup(
    session: Session,
    tenant_id: str,
    *,
    is_staff: bool,
    include_cost: bool,
    has_customer_scope_filter: bool,
) -> bool:
    """判定能否安全走 rpt_daily_product_sales 商品日汇总（仅内部员工且无客户/节点过滤）。"""
    if not is_staff or has_customer_scope_filter:
        return False
    return can_use_daily_rollup(
        session,
        tenant_id,
        include_cost=include_cost,
        has_product_filter=False,
    )


def refresh_daily_sales_rollup(session: Session, tenant_id: str) -> dict[str, Any]:
    """重建指定租户的日汇总表并清理可见脏标记（串行锁防并发主键冲突，未提交并发写入自动保脏）。"""
    # 1. 租户级事务咨询锁：避免同租户双刷新撞主键，同时不阻塞写入方和其他租户
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended('rpt_daily_rollup:' || :t, 0))"),
        {"t": tenant_id},
    )
    # 2. 先清除本事务快照可见的脏标记；并发未提交写入的标记对本 DELETE 不可见，其提交后自然显脏
    session.execute(
        text("DELETE FROM public.rpt_rollup_dirty_marks WHERE tenant_id = :t"),
        {"t": tenant_id},
    )

    has_legacy_zp = tenant_has_legacy_zhoupu_batches(session, tenant_id)
    has_linked_ret = tenant_has_linked_return_lines(session, tenant_id)
    has_any_over_ret = False
    if has_linked_ret:
        over_sql = over_returned_source_lines_sql(pe_param=None)
        # 预聚合红冲数量后单遍 HashJoin 检查"历史累计非红冲退货曾超过净可退量"，杜绝相关子查询退化
        has_any_over_ret = bool(
            session.scalar(text(f"SELECT 1 FROM {over_sql} _ov LIMIT 1"), {"t": tenant_id})
        ) or bool(
            session.scalar(
                text(
                    """
                    WITH ret_gross AS (
                        SELECT rl2.source_line_id,
                               sol2.base_qty,
                               so2.order_id,
                               sol2.product_id,
                               SUM(
                                   CASE WHEN COALESCE(r2.is_reversal, FALSE) THEN 0
                                        ELSE rl2.base_qty END
                               ) AS gross_ret_qty
                        FROM std_return_lines rl2
                        JOIN std_returns r2
                          ON r2.return_id = rl2.return_id AND r2.tenant_id = rl2.tenant_id
                        JOIN std_sales_order_lines sol2
                          ON sol2.line_id = rl2.source_line_id AND sol2.tenant_id = rl2.tenant_id
                        JOIN std_sales_orders so2
                          ON so2.order_id = sol2.order_id AND so2.tenant_id = rl2.tenant_id
                        WHERE rl2.tenant_id = :t
                          AND rl2.source_line_id IS NOT NULL
                          AND r2.return_status = 'confirmed'
                          AND so2.order_status = 'confirmed'
                          AND sol2.base_qty > 0
                        GROUP BY rl2.source_line_id, sol2.base_qty, so2.order_id, sol2.product_id
                    ),
                    rev_hdr AS (
                        SELECT DISTINCT hr.original_doc_id AS order_id
                        FROM std_sales_orders hr
                        WHERE hr.tenant_id = :t
                          AND hr.is_reversal = TRUE
                          AND hr.order_status = 'confirmed'
                          AND hr.original_doc_id IS NOT NULL
                          AND NOT EXISTS (
                              SELECT 1 FROM std_sales_order_lines hrx
                              WHERE hrx.order_id = hr.order_id AND hrx.tenant_id = :t
                          )
                    ),
                    rev_line AS (
                        SELECT rev_o.original_doc_id AS order_id,
                               rev_l.product_id,
                               SUM(rev_l.base_qty) AS rev_qty
                        FROM std_sales_orders rev_o
                        JOIN std_sales_order_lines rev_l
                          ON rev_l.order_id = rev_o.order_id AND rev_l.tenant_id = :t
                        WHERE rev_o.tenant_id = :t
                          AND rev_o.is_reversal = TRUE
                          AND rev_o.order_status = 'confirmed'
                          AND rev_o.original_doc_id IS NOT NULL
                        GROUP BY rev_o.original_doc_id, rev_l.product_id
                    )
                    SELECT 1
                    FROM ret_gross rg
                    LEFT JOIN rev_hdr rh ON rh.order_id = rg.order_id
                    LEFT JOIN rev_line rl
                      ON rl.order_id = rg.order_id AND rl.product_id = rg.product_id
                    WHERE rg.gross_ret_qty > GREATEST(
                        rg.base_qty - CASE
                            WHEN rh.order_id IS NOT NULL THEN rg.base_qty
                            ELSE COALESCE(rl.rev_qty, 0)
                        END,
                        0
                    )
                    LIMIT 1
                    """
                ),
                {"t": tenant_id},
            )
        )

    sales_lines = COSTED_SALES_LINES_SQL if has_legacy_zp else "std_sales_order_lines"
    eff_o_cost = (
        "(CASE WHEN NULLIF(l.cost_amount_cents, 0) IS NOT NULL AND l.base_qty > 0"
        " THEN l.cost_amount_cents::numeric / l.base_qty"
        " ELSE NULLIF(l.unit_cost_cents, 0) END)"
    )
    eff_o_total_cost = (
        "ROUND(COALESCE(NULLIF(l.cost_amount_cents, 0)::numeric,"
        " l.base_qty * NULLIF(l.unit_cost_cents, 0)::numeric), 6)"
    )
    cost_expr_o = (
        "(CASE WHEN l.base_qty = 0 AND NOT l.is_free_gift THEN 0"
        " WHEN l.cost_state IN ('suspicious_placeholder', 'missing') THEN NULL"
        " WHEN l.is_free_gift AND l.cost_amount_cents = 0 THEN 0"
        " WHEN l.cost_state IN ('known_sub_cent', 'confirmed_zero') THEN 0"
        f" WHEN {eff_o_cost} > 0"
        f" THEN (CASE WHEN o.is_reversal THEN -1 ELSE 1 END) * ({eff_o_total_cost})"
        " ELSE NULL END)"
    )
    # 先乘后除再 ROUND(..., 6)，与实时 SQL 保持完全同源精度（消除 101/6*3 差 1 分问题）
    eff_r_line_cost = (
        "(CASE WHEN NULLIF(sol.cost_amount_cents, 0) IS NOT NULL AND sol.base_qty > 0"
        " THEN ROUND((l.base_qty * sol.cost_amount_cents::numeric) / sol.base_qty, 6)"
        " WHEN NULLIF(sol.unit_cost_cents, 0) > 0"
        " THEN ROUND(l.base_qty * sol.unit_cost_cents::numeric, 6)"
        " ELSE NULL END)"
    )
    cost_expr_r = (
        "(CASE WHEN l.base_qty = 0 AND (l.trade_qty = 0 OR l.received_base_qty = 0) THEN 0"
        f" WHEN {eff_r_line_cost} > 0"
        f" THEN (CASE WHEN r.is_reversal THEN 1 ELSE -1 END) * {eff_r_line_cost}"
        " WHEN l.erp_cost_amount_cents IS NOT NULL"
        " THEN (CASE WHEN r.is_reversal THEN 1 ELSE -1 END) * l.erp_cost_amount_cents::numeric"
        " ELSE NULL END)"
    )
    sol_join = (
        "\n            LEFT JOIN LATERAL ("
        "\n                SELECT src.base_qty, src.cost_amount_cents, src.unit_cost_cents"
        f"\n                FROM {sales_lines} src"
        "\n                WHERE src.line_id = l.source_line_id AND src.tenant_id = r.tenant_id"
        "\n                OFFSET 0"
        "\n            ) sol ON TRUE"
        if has_linked_ret
        else "\n            LEFT JOIN (SELECT NULL::numeric AS base_qty,"
        " NULL::bigint AS cost_amount_cents, NULL::bigint AS unit_cost_cents) sol ON FALSE"
    )

    session.execute(
        text("DELETE FROM public.rpt_daily_store_sales WHERE tenant_id = :t"),
        {"t": tenant_id},
    )

    inserted = session.execute(
        text(
            f"""
            WITH all_lines AS (
                SELECT 'sale'::text AS kind,
                       o.order_id AS doc_id,
                       o.doc_no,
                       o.business_date AS bdate,
                       COALESCE(o.delivery_store_id, o.billing_customer_id) AS customer_id,
                       COALESCE(NULLIF(TRIM(o.route_name), ''), '') AS route_name_key,
                       o.is_reversal,
                       (o.order_status = 'confirmed' AND NOT o.is_reversal AND l.base_qty > 0)
                         AS is_pos_qty_sale,
                       (CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
                         * l.trade_qty * l.trade_unit_price_cents AS net_amount,
                       (CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
                         * l.trade_qty * l.trade_unit_price_cents AS gross_sale_amount,
                       CAST(0 AS numeric) AS return_amount,
                       {cost_expr_o} AS cost_amount
                FROM std_sales_orders o
                JOIN {sales_lines} l ON l.order_id = o.order_id
                WHERE o.tenant_id = :t
                  AND o.order_status IN ('confirmed', 'header_only')
                  AND NOT l.is_free_gift

                UNION ALL

                SELECT 'gift_sale'::text AS kind,
                       o.order_id AS doc_id,
                       o.doc_no,
                       o.business_date AS bdate,
                       COALESCE(o.delivery_store_id, o.billing_customer_id) AS customer_id,
                       COALESCE(NULLIF(TRIM(o.route_name), ''), '') AS route_name_key,
                       o.is_reversal,
                       FALSE AS is_pos_qty_sale,
                       CAST(0 AS numeric) AS net_amount,
                       CAST(0 AS numeric) AS gross_sale_amount,
                       CAST(0 AS numeric) AS return_amount,
                       {cost_expr_o} AS cost_amount
                FROM std_sales_orders o
                JOIN {sales_lines} l ON l.order_id = o.order_id
                WHERE o.tenant_id = :t
                  AND o.order_status IN ('confirmed', 'header_only')
                  AND l.is_free_gift

                UNION ALL

                SELECT 'return'::text AS kind,
                       r.return_id AS doc_id,
                       r.doc_no,
                       r.business_date AS bdate,
                       r.customer_id AS customer_id,
                       ''::text AS route_name_key,
                       r.is_reversal,
                       FALSE AS is_pos_qty_sale,
                       (CASE WHEN r.is_reversal THEN 1 ELSE -1 END)
                         * l.trade_qty * l.trade_unit_price_cents AS net_amount,
                       CAST(0 AS numeric) AS gross_sale_amount,
                       (CASE WHEN r.is_reversal THEN -1 ELSE 1 END)
                         * l.trade_qty * l.trade_unit_price_cents AS return_amount,
                       {cost_expr_r} AS cost_amount
                FROM std_returns r
                JOIN std_return_lines l ON l.return_id = r.return_id{sol_join}
                WHERE r.tenant_id = :t
                  AND r.return_status = 'confirmed'
                  AND NOT l.is_free_gift

                UNION ALL

                SELECT 'gift_return'::text AS kind,
                       r.return_id AS doc_id,
                       r.doc_no,
                       r.business_date AS bdate,
                       r.customer_id AS customer_id,
                       ''::text AS route_name_key,
                       r.is_reversal,
                       FALSE AS is_pos_qty_sale,
                       CAST(0 AS numeric) AS net_amount,
                       CAST(0 AS numeric) AS gross_sale_amount,
                       CAST(0 AS numeric) AS return_amount,
                       {cost_expr_r} AS cost_amount
                FROM std_returns r
                JOIN std_return_lines l ON l.return_id = r.return_id{sol_join}
                WHERE r.tenant_id = :t
                  AND r.return_status = 'confirmed'
                  AND l.is_free_gift

                UNION ALL

                SELECT 'return_header'::text AS kind,
                       r.return_id AS doc_id,
                       r.doc_no,
                       r.business_date AS bdate,
                       r.customer_id AS customer_id,
                       ''::text AS route_name_key,
                       r.is_reversal,
                       FALSE AS is_pos_qty_sale,
                       (CASE WHEN r.is_reversal THEN 1 ELSE -1 END)
                         * r.header_return_amount_cents AS net_amount,
                       CAST(0 AS numeric) AS gross_sale_amount,
                       (CASE WHEN r.is_reversal THEN -1 ELSE 1 END)
                         * r.header_return_amount_cents AS return_amount,
                       CAST(NULL AS numeric) AS cost_amount
                FROM std_returns r
                WHERE r.tenant_id = :t
                  AND r.return_status = 'confirmed'
                  AND r.header_return_amount_cents IS NOT NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM std_return_lines rl WHERE rl.return_id = r.return_id
                  )
            ),
            sale_doc_latest AS (
                SELECT DISTINCT ON (bdate, customer_id, route_name_key)
                       bdate,
                       customer_id,
                       route_name_key,
                       doc_id AS last_sale_doc_id,
                       doc_no AS last_sale_doc_no
                FROM all_lines
                WHERE kind = 'sale' AND NOT is_reversal
                ORDER BY bdate, customer_id, route_name_key, doc_id DESC
            ),
            pos_doc_latest AS (
                SELECT DISTINCT ON (bdate, customer_id, route_name_key)
                       bdate,
                       customer_id,
                       route_name_key,
                       doc_id AS last_pos_qty_doc_id,
                       doc_no AS last_pos_qty_doc_no
                FROM all_lines
                WHERE is_pos_qty_sale
                ORDER BY bdate, customer_id, route_name_key, doc_id DESC
            ),
            agg AS (
                SELECT bdate,
                       customer_id,
                       route_name_key,
                       COALESCE(SUM(gross_sale_amount), 0) AS gross_sales_dec,
                       COALESCE(SUM(return_amount), 0) AS return_amount_dec,
                       COALESCE(SUM(net_amount), 0) AS net_sales_dec,
                       COUNT(DISTINCT CASE WHEN kind = 'sale' AND NOT is_reversal
                                           THEN doc_no END) AS sale_order_count,
                       BOOL_OR(kind IN ('sale', 'gift_sale')) AS has_sales_line,
                       COUNT(DISTINCT CASE WHEN is_pos_qty_sale THEN doc_no END)
                         AS positive_qty_order_count,
                       BOOL_OR(kind = 'return_header') AS has_return_header,
                       BOOL_OR(kind IN ('sale', 'return', 'return_header'))
                         AS has_non_gift_line,
                       COALESCE(SUM(
                           CASE WHEN kind IN ('sale', 'return', 'gift_sale', 'gift_return')
                                 AND cost_amount IS NOT NULL
                                THEN net_amount - cost_amount ELSE 0 END
                       ), 0) AS gp1_dec,
                       COALESCE(SUM(
                           CASE WHEN kind IN ('sale', 'return', 'gift_sale', 'gift_return')
                                 AND cost_amount IS NOT NULL
                                THEN net_amount ELSE 0 END
                       ), 0) AS covered_sales_dec,
                       COALESCE(SUM(
                           CASE WHEN kind IN ('sale', 'return', 'gift_sale', 'gift_return')
                                 AND cost_amount IS NOT NULL
                                THEN cost_amount ELSE 0 END
                       ), 0) AS confirmed_cost_dec,
                       COALESCE(SUM(
                           CASE WHEN cost_amount IS NULL
                                THEN net_amount ELSE 0 END
                       ), 0) AS missing_cost_rev_dec,
                       COALESCE(SUM(
                           CASE WHEN kind IN ('sale', 'return', 'gift_sale', 'gift_return')
                                 AND cost_amount IS NOT NULL
                                THEN 1 ELSE 0 END
                       ), 0) AS covered_cost_rows,
                       COALESCE(SUM(
                           CASE WHEN cost_amount IS NULL THEN 1 ELSE 0 END
                       ), 0) AS missing_cost_rows,
                       COALESCE(SUM(
                           CASE WHEN kind IN ('return', 'gift_return')
                                 AND cost_amount IS NOT NULL
                                THEN 1 ELSE 0 END
                       ), 0) AS covered_return_rows,
                       COALESCE(SUM(
                           CASE WHEN kind IN ('return', 'return_header', 'gift_return')
                                 AND cost_amount IS NULL
                                THEN 1 ELSE 0 END
                       ), 0) AS unreversed_return_rows,
                       COALESCE(SUM(
                           CASE WHEN kind IN ('return', 'return_header', 'gift_return')
                                 AND cost_amount IS NULL
                                THEN return_amount ELSE 0 END
                       ), 0) AS unreversed_return_dec,
                       COALESCE(SUM(
                           CASE WHEN kind IN ('sale', 'gift_sale')
                                 AND cost_amount IS NULL
                                THEN 1 ELSE 0 END
                       ), 0) AS missing_sale_cost_rows
                FROM all_lines
                GROUP BY bdate, customer_id, route_name_key
            )
            INSERT INTO public.rpt_daily_store_sales (
                tenant_id,
                business_date,
                customer_id,
                route_name_key,
                gross_sales_dec,
                return_amount_dec,
                net_sales_dec,
                sale_order_count,
                last_sale_doc_id,
                last_sale_doc_no,
                has_sales_line,
                positive_qty_order_count,
                last_pos_qty_doc_id,
                last_pos_qty_doc_no,
                has_return_header,
                has_non_gift_line,
                gp1_dec,
                covered_sales_dec,
                confirmed_cost_dec,
                missing_cost_rev_dec,
                covered_cost_rows,
                missing_cost_rows,
                covered_return_rows,
                unreversed_return_rows,
                unreversed_return_dec,
                missing_sale_cost_rows,
                refreshed_at
            )
            SELECT :t,
                   a.bdate,
                   a.customer_id,
                   a.route_name_key,
                   a.gross_sales_dec,
                   a.return_amount_dec,
                   a.net_sales_dec,
                   a.sale_order_count,
                   sdl.last_sale_doc_id,
                   sdl.last_sale_doc_no,
                   a.has_sales_line,
                   a.positive_qty_order_count,
                   pdl.last_pos_qty_doc_id,
                   pdl.last_pos_qty_doc_no,
                   a.has_return_header,
                   a.has_non_gift_line,
                   a.gp1_dec,
                   a.covered_sales_dec,
                   a.confirmed_cost_dec,
                   a.missing_cost_rev_dec,
                   a.covered_cost_rows,
                   a.missing_cost_rows,
                   a.covered_return_rows,
                   a.unreversed_return_rows,
                   a.unreversed_return_dec,
                   a.missing_sale_cost_rows,
                   now()
            FROM agg a
            LEFT JOIN sale_doc_latest sdl
              ON sdl.bdate = a.bdate
             AND sdl.customer_id = a.customer_id
             AND sdl.route_name_key = a.route_name_key
            LEFT JOIN pos_doc_latest pdl
              ON pdl.bdate = a.bdate
             AND pdl.customer_id = a.customer_id
             AND pdl.route_name_key = a.route_name_key
            """
        ),
        {"t": tenant_id},
    )
    row_count = int(getattr(inserted, "rowcount", 0) or 0)

    # 同步重建普通商品日汇总表 rpt_daily_product_sales（仅 smb_staff 可查，按日×商品压缩）
    session.execute(
        text("DELETE FROM public.rpt_daily_product_sales WHERE tenant_id = :t"),
        {"t": tenant_id},
    )
    prod_inserted = session.execute(
        text(
            f"""
            WITH prod_lines AS (
                SELECT 'sale'::text AS kind,
                       o.business_date AS bdate,
                       l.product_id,
                       o.is_reversal,
                       (CASE WHEN o.is_reversal THEN -1 ELSE 1 END) * l.base_qty
                         AS signed_base_qty,
                       (CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
                         * l.trade_qty * l.trade_unit_price_cents AS net_amount,
                       (CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
                         * l.trade_qty * l.trade_unit_price_cents AS gross_sale_amount,
                       CAST(0 AS numeric) AS return_amount,
                       {cost_expr_o} AS cost_amount
                FROM std_sales_orders o
                JOIN {sales_lines} l ON l.order_id = o.order_id
                WHERE o.tenant_id = :t
                  AND o.order_status IN ('confirmed', 'header_only')
                  AND NOT l.is_free_gift

                UNION ALL

                SELECT 'gift_sale'::text AS kind,
                       o.business_date AS bdate,
                       l.product_id,
                       o.is_reversal,
                       CAST(0 AS numeric) AS signed_base_qty,
                       CAST(0 AS numeric) AS net_amount,
                       CAST(0 AS numeric) AS gross_sale_amount,
                       CAST(0 AS numeric) AS return_amount,
                       {cost_expr_o} AS cost_amount
                FROM std_sales_orders o
                JOIN {sales_lines} l ON l.order_id = o.order_id
                WHERE o.tenant_id = :t
                  AND o.order_status IN ('confirmed', 'header_only')
                  AND l.is_free_gift

                UNION ALL

                SELECT 'return'::text AS kind,
                       r.business_date AS bdate,
                       l.product_id,
                       r.is_reversal,
                       (CASE WHEN r.is_reversal THEN 1 ELSE -1 END) * l.base_qty
                         AS signed_base_qty,
                       (CASE WHEN r.is_reversal THEN 1 ELSE -1 END)
                         * l.trade_qty * l.trade_unit_price_cents AS net_amount,
                       CAST(0 AS numeric) AS gross_sale_amount,
                       (CASE WHEN r.is_reversal THEN -1 ELSE 1 END)
                         * l.trade_qty * l.trade_unit_price_cents AS return_amount,
                       {cost_expr_r} AS cost_amount
                FROM std_returns r
                JOIN std_return_lines l ON l.return_id = r.return_id{sol_join}
                WHERE r.tenant_id = :t
                  AND r.return_status = 'confirmed'
                  AND NOT l.is_free_gift

                UNION ALL

                SELECT 'gift_return'::text AS kind,
                       r.business_date AS bdate,
                       l.product_id,
                       r.is_reversal,
                       CAST(0 AS numeric) AS signed_base_qty,
                       CAST(0 AS numeric) AS net_amount,
                       CAST(0 AS numeric) AS gross_sale_amount,
                       CAST(0 AS numeric) AS return_amount,
                       {cost_expr_r} AS cost_amount
                FROM std_returns r
                JOIN std_return_lines l ON l.return_id = r.return_id{sol_join}
                WHERE r.tenant_id = :t
                  AND r.return_status = 'confirmed'
                  AND l.is_free_gift
            )
            INSERT INTO public.rpt_daily_product_sales (
                tenant_id,
                business_date,
                product_id,
                gross_sales_dec,
                return_amount_dec,
                net_sales_dec,
                signed_base_qty_dec,
                has_sale_line,
                has_valid_sale,
                has_non_gift_line,
                gp1_dec,
                covered_sales_dec,
                confirmed_cost_dec,
                missing_cost_rev_dec,
                covered_cost_rows,
                missing_cost_rows,
                refreshed_at
            )
            SELECT :t,
                   bdate,
                   product_id,
                   COALESCE(SUM(gross_sale_amount), 0),
                   COALESCE(SUM(return_amount), 0),
                   COALESCE(SUM(net_amount), 0),
                   COALESCE(SUM(signed_base_qty), 0),
                   BOOL_OR(kind = 'sale'),
                   BOOL_OR(kind = 'sale' AND NOT is_reversal),
                   BOOL_OR(kind IN ('sale', 'return')),
                   COALESCE(SUM(
                       CASE WHEN cost_amount IS NOT NULL
                            THEN net_amount - cost_amount ELSE 0 END
                   ), 0),
                   COALESCE(SUM(
                       CASE WHEN cost_amount IS NOT NULL
                            THEN net_amount ELSE 0 END
                   ), 0),
                   COALESCE(SUM(
                       CASE WHEN cost_amount IS NOT NULL
                            THEN cost_amount ELSE 0 END
                   ), 0),
                   COALESCE(SUM(
                       CASE WHEN cost_amount IS NULL
                            THEN net_amount ELSE 0 END
                   ), 0),
                   COALESCE(SUM(CASE WHEN cost_amount IS NOT NULL THEN 1 ELSE 0 END), 0),
                   COALESCE(SUM(CASE WHEN cost_amount IS NULL THEN 1 ELSE 0 END), 0),
                   now()
            FROM prod_lines
            GROUP BY bdate, product_id
            """
        ),
        {"t": tenant_id},
    )
    prod_row_count = int(getattr(prod_inserted, "rowcount", 0) or 0)

    session.execute(
        text(
            """
            INSERT INTO public.rpt_rollup_state (
                tenant_id, is_dirty, has_any_over_return, has_legacy_zhoupu, refreshed_at
            )
            VALUES (:t, FALSE, :over_ret, :legacy_zp, now())
            ON CONFLICT (tenant_id) DO UPDATE
            SET is_dirty = FALSE,
                has_any_over_return = EXCLUDED.has_any_over_return,
                has_legacy_zhoupu = EXCLUDED.has_legacy_zhoupu,
                refreshed_at = now()
            """
        ),
        {"t": tenant_id, "over_ret": has_any_over_ret, "legacy_zp": has_legacy_zp},
    )
    return {
        "tenant_id": tenant_id,
        "rollup_rows": row_count,
        "product_rollup_rows": prod_row_count,
        "has_any_over_return": has_any_over_ret,
        "has_legacy_zhoupu": has_legacy_zp,
    }
