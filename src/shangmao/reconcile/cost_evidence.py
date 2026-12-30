"""舟谱标准包的历史行成本隔离。只在有成本权限的查询中引用。"""

from __future__ import annotations

import re

_ALIAS_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

ZHOUPU_BATCHES_SQL = """
    SELECT b.batch_id FROM sync_batches b
    WHERE b.exporter_name = 'auto_fetch:zhoupu'
       OR starts_with(b.exporter_name, 'auto_fetch:zhoupu:')
"""

# batch_id 是全库主键。规则证据必须和批次同租户，未知版本和导出器变体均不解锁。
LEGACY_ZHOUPU_BATCHES_SQL = f"""
    {ZHOUPU_BATCHES_SQL}
    EXCEPT
    SELECT b.batch_id FROM sync_batches b
    JOIN raw_documents d USING (tenant_id, batch_id)
    WHERE b.exporter_name = 'auto_fetch:zhoupu'
      AND d.doc_type = 'zhoupu_sales_evidence' AND d.payload->'version' = '1'::jsonb
"""

# 销售、赠品与关联退货统一依原销售单所属批次判断。保留数量和收入，不改存量行。
# order_id 是全库主键。按旧单主键集合判定，避免在 RLS 下逐行反复关联订单。
COSTED_SALES_LINES_SQL = f"""(
    SELECT l.tenant_id, l.order_id, l.line_id, l.product_id, l.is_free_gift,
           l.trade_qty, l.trade_unit_price_cents, l.base_qty,
           CASE WHEN l.order_id NOT IN (
               SELECT order_id FROM std_sales_orders
               WHERE batch_id IN ({LEGACY_ZHOUPU_BATCHES_SQL})
           ) THEN l.cost_state END AS cost_state,
           CASE WHEN l.order_id NOT IN (
               SELECT order_id FROM std_sales_orders
               WHERE batch_id IN ({LEGACY_ZHOUPU_BATCHES_SQL})
           ) THEN l.unit_cost_cents END AS unit_cost_cents,
           CASE WHEN l.order_id NOT IN (
               SELECT order_id FROM std_sales_orders
               WHERE batch_id IN ({LEGACY_ZHOUPU_BATCHES_SQL})
           ) THEN l.cost_amount_cents END AS cost_amount_cents
    FROM std_sales_order_lines l
)"""


def terminal_goods_returns_sql(*, has_return_kind: bool = True) -> str:
    """终端商品实退（闭区间），洞察与手机兜底共用同一份原行成本与红冲符号。"""
    kind = "AND r.return_kind = 'goods_return'" if has_return_kind else ""
    return f"""
        WITH over_ret AS MATERIALIZED {over_returned_source_lines_sql(inclusive_end=True)},
        detail AS (
            SELECT rl.product_id, rl.trade_qty, rl.base_qty,
                   CASE WHEN r.is_reversal THEN -1 ELSE 1 END AS sign,
                   CASE WHEN rl.is_free_gift OR sol.is_free_gift THEN 0
                        ELSE rl.trade_qty * rl.trade_unit_price_cents END AS amount,
                   CASE
                     WHEN rl.base_qty = 0 AND rl.trade_qty = 0 THEN 0
                     WHEN orig.order_status = 'confirmed' AND sol.base_qty > 0
                          AND rl.source_line_id NOT IN (SELECT source_line_id FROM over_ret)
                          AND {EFF_RET_UNIT_COST_SQL} > 0
                     THEN {EFF_RET_LINE_COST_SQL}
                   END AS return_cost
            FROM std_returns r
            JOIN std_return_lines rl ON rl.return_id=r.return_id AND rl.tenant_id=r.tenant_id
            JOIN std_customers c ON c.tenant_id=r.tenant_id AND c.customer_id=r.customer_id
            LEFT JOIN {COSTED_SALES_LINES_SQL} sol
              ON sol.line_id=rl.source_line_id AND sol.tenant_id=r.tenant_id
             AND sol.product_id=rl.product_id
            LEFT JOIN std_sales_orders orig
              ON orig.tenant_id=r.tenant_id AND orig.order_id=sol.order_id
            WHERE r.tenant_id=:t AND r.return_status = 'confirmed'
              AND c.customer_role = 'terminal' {kind}
              AND r.business_date BETWEEN :ps AND :pe
        )
        SELECT product_id, SUM(sign * amount) AS return_cents,
               SUM(sign * trade_qty) AS return_trade_qty,
               SUM(sign * base_qty) AS return_base_qty,
               SUM(sign * return_cost) AS return_cost_cents,
               COUNT(*) FILTER (WHERE return_cost IS NULL) AS missing_return_cost_rows
        FROM detail GROUP BY product_id
    """

EFF_SALES_UNIT_COST_SQL = (
    "(CASE WHEN NULLIF(l.cost_amount_cents, 0) IS NOT NULL AND l.base_qty > 0"
    " THEN l.cost_amount_cents::numeric / l.base_qty"
    " ELSE NULLIF(l.unit_cost_cents, 0) END)"
)
EFF_SALES_LINE_COST_SQL = (
    "COALESCE(NULLIF(l.cost_amount_cents, 0), l.base_qty * NULLIF(l.unit_cost_cents, 0))"
)
EFF_RET_UNIT_COST_SQL = (
    "(CASE WHEN NULLIF(sol.cost_amount_cents, 0) IS NOT NULL AND sol.base_qty > 0"
    " THEN sol.cost_amount_cents::numeric / sol.base_qty"
    " ELSE NULLIF(sol.unit_cost_cents, 0) END)"
)
EFF_RET_LINE_COST_SQL = (
    "(CASE WHEN NULLIF(sol.cost_amount_cents, 0) IS NOT NULL AND sol.base_qty > 0"
    " THEN rl.base_qty * sol.cost_amount_cents::numeric / sol.base_qty"
    " ELSE rl.base_qty * NULLIF(sol.unit_cost_cents, 0) END)"
)
SNAPSHOT_INV_VAL_SQL = (
    "(CASE"
    " WHEN l.cost_source IN ('missing', 'conflict') THEN NULL"
    " WHEN l.book_value_cents IS NOT NULL"
    "  AND (l.book_value_cents > 0 OR l.on_hand = 0"
    "       OR (l.on_hand < 0 AND l.book_value_cents < 0))"
    " THEN l.book_value_cents::numeric"
    " WHEN NULLIF(l.unit_cost_cents, 0) > 0 THEN l.on_hand * l.unit_cost_cents"
    " WHEN l.cost_source IS NULL AND NULLIF(p.unit_cost_cents, 0) > 0"
    " THEN l.on_hand * p.unit_cost_cents"
    " ELSE NULL END)"
)
SNAPSHOT_COST_MISSING_SQL = (
    "(l.on_hand <> 0 AND ("
    " l.cost_source IN ('missing', 'conflict', 'partial_lots_sum')"
    " OR ((l.book_value_cents IS NULL"
    "      OR (l.book_value_cents <= 0 AND NOT (l.on_hand < 0 AND l.book_value_cents < 0)))"
    "     AND NULLIF(l.unit_cost_cents, 0) IS NULL"
    "     AND (l.cost_source IS NOT NULL OR NULLIF(p.unit_cost_cents, 0) IS NULL))"
    "))"
)


def _assert_sql_alias(alias: str, *, name: str) -> str:
    if not isinstance(alias, str) or not _ALIAS_IDENT_RE.fullmatch(alias):
        raise ValueError(f"{name} 必须是合法 SQL 别名标识符: {alias!r}")
    return alias


def snapshot_effective_unit_cost_sql(
    snap_alias: str = "s",
    prod_alias: str = "p",
    lot_alias: str | None = None,
) -> str:
    """返回库存快照有效单位成本 SQL 表达式（供临期清库与雷达评估共用）。

    严格证据口径：
    - 快照 cost_source 为 missing/conflict 时一律返回 NULL（绝不伪造成本）；
    - 无批次时优先级：book_value_cents / on_hand（on_hand > 0）→ s.unit_cost_cents
      → 仅当 cost_source IS NULL 才允许回退 p.unit_cost_cents；
    - 有批次时优先 lot_alias.unit_cost_cents；缺失时仅对非 missing/conflict 快照按
      快照级单价回退，严禁给 missing/conflict 快照回退 p.unit_cost_cents。
    """
    s = _assert_sql_alias(snap_alias, name="snap_alias")
    p = _assert_sql_alias(prod_alias, name="prod_alias")
    snap_fallback = (
        "(CASE"
        f" WHEN {s}.cost_source = 'partial_lots_sum' THEN NULL"
        f" WHEN {s}.book_value_cents IS NOT NULL AND {s}.book_value_cents > 0"
        f" AND {s}.on_hand > 0"
        f" THEN {s}.book_value_cents::numeric / {s}.on_hand"
        f" WHEN NULLIF({s}.unit_cost_cents, 0) > 0 THEN {s}.unit_cost_cents::numeric"
        f" WHEN {s}.cost_source IS NULL AND NULLIF({p}.unit_cost_cents, 0) > 0"
        f" THEN {p}.unit_cost_cents::numeric"
        " ELSE NULL END)"
    )
    if lot_alias is not None:
        lot = _assert_sql_alias(lot_alias, name="lot_alias")
        return (
            f"(CASE WHEN {s}.cost_source IN ('missing', 'conflict') THEN NULL"
            f" WHEN NULLIF({lot}.unit_cost_cents, 0) > 0"
            f" THEN {lot}.unit_cost_cents::numeric"
            f" ELSE {snap_fallback} END)"
        )
    return (
        f"(CASE WHEN {s}.cost_source IN ('missing', 'conflict') THEN NULL"
        f" ELSE {snap_fallback} END)"
    )


def over_returned_source_lines_sql(
    *,
    pe_param: str | None = ":pe",
    inclusive_end: bool = False,
    cutoff_param: str | None = None,
) -> str:
    """累计净确认退货基础数量严格超过原销售行 base_qty 的 source_line_id 集合。

    按截至期末的累计非红冲退货减去已确认退货红冲计算：
    - 仅在超过原行可退基础数量时把关联成本/毛利置待核，退货退款额本身保持实收/实退口径；
    - 后续退货红冲将累计退货拉回 <= 原行 base_qty 时自动恢复可核算性；
    - pe_param 截断未来期间退货，保持历史月结口径不可篡改。
    """
    op = "<=" if inclusive_end else "<"
    pe_cond = (
        f" AND (CAST({pe_param} AS date) IS NULL"
        f" OR r2.business_date {op} CAST({pe_param} AS date))"
        if pe_param
        else ""
    )
    cutoff_cond = (
        f" AND (CAST({cutoff_param} AS timestamptz) IS NULL"
        f" OR r2.posted_at <= CAST({cutoff_param} AS timestamptz))"
        if cutoff_param
        else ""
    )
    rev_pe_cond = (
        f" AND (CAST({pe_param} AS date) IS NULL"
        f" OR rev_o.business_date {op} CAST({pe_param} AS date))"
        if pe_param
        else ""
    )
    rev_cutoff_cond = (
        f" AND (CAST({cutoff_param} AS timestamptz) IS NULL"
        f" OR rev_o.posted_at <= CAST({cutoff_param} AS timestamptz))"
        if cutoff_param
        else ""
    )
    hr_pe_cond = (
        f" AND (CAST({pe_param} AS date) IS NULL"
        f" OR hr.business_date {op} CAST({pe_param} AS date))"
        if pe_param
        else ""
    )
    hr_cutoff_cond = (
        f" AND (CAST({cutoff_param} AS timestamptz) IS NULL"
        f" OR hr.posted_at <= CAST({cutoff_param} AS timestamptz))"
        if cutoff_param
        else ""
    )
    return f"""(
        SELECT rl2.source_line_id
        FROM std_return_lines rl2
        JOIN std_returns r2
          ON r2.return_id = rl2.return_id AND r2.tenant_id = rl2.tenant_id
        JOIN std_sales_order_lines sol2
          ON sol2.line_id = rl2.source_line_id AND sol2.tenant_id = rl2.tenant_id
        JOIN std_sales_orders so2
          ON so2.order_id = sol2.order_id AND so2.tenant_id = sol2.tenant_id
        WHERE rl2.tenant_id = :t
          AND rl2.source_line_id IS NOT NULL
          AND r2.return_status = 'confirmed'
          AND so2.order_status = 'confirmed'
          AND sol2.base_qty > 0
          {pe_cond}
          {cutoff_cond}
        GROUP BY rl2.source_line_id, sol2.base_qty, so2.order_id, sol2.product_id
        HAVING SUM(
            CASE WHEN COALESCE(r2.is_reversal, FALSE) THEN -rl2.base_qty
                 ELSE rl2.base_qty END
        ) > GREATEST(
            sol2.base_qty - COALESCE((
                SELECT CASE
                    WHEN EXISTS (
                        SELECT 1 FROM std_sales_orders hr
                        WHERE hr.tenant_id = :t AND hr.is_reversal = TRUE
                          AND hr.order_status = 'confirmed'
                          AND hr.original_doc_id = so2.order_id
                          {hr_pe_cond}
                          {hr_cutoff_cond}
                          AND NOT EXISTS (
                              SELECT 1 FROM std_sales_order_lines hrx
                              WHERE hrx.order_id = hr.order_id AND hrx.tenant_id = :t
                          )
                    ) THEN sol2.base_qty
                    ELSE COALESCE(SUM(rev_l.base_qty), 0)
                END
                FROM std_sales_orders rev_o
                JOIN std_sales_order_lines rev_l
                  ON rev_l.order_id = rev_o.order_id AND rev_l.tenant_id = :t
                WHERE rev_o.tenant_id = :t AND rev_o.is_reversal = TRUE
                  AND rev_o.order_status = 'confirmed'
                  AND rev_o.original_doc_id = so2.order_id
                  AND rev_l.product_id = sol2.product_id
                  {rev_pe_cond}
                  {rev_cutoff_cond}
            ), 0),
            0
        )
    )"""
