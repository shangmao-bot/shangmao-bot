"""参数化单事实域 × 单维度确定性原语引擎（WO-25）。

硬约束（V0.2 §七）：
1. 单一事实域：每个原语只查询其绑定的单一事实表（净发货拆成实发与销退两步各自聚合后相减），
   结构上杜绝多事实域 JOIN 翻倍；
2. 最多单一维度：最多按 1 个已确认维度节点分组或筛选；
3. 同会话计算：全部主查询与 disclosure 在同一 caller rls_session 内完成；
4. 与 metrics.py / business_facts.py 口径分毫不差。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.ontology.concepts import Disclosure, _same_session_disclosure, period_label
from shangmao.ontology.registry import load_core_ontology
from shangmao.reconcile.cost_evidence import (
    COSTED_SALES_LINES_SQL,
    over_returned_source_lines_sql,
)
from shangmao.reconcile.metrics import return_coverage_for_period


@dataclass
class PrimitiveResult:
    primitive_name: str
    unit: str
    period: tuple[str, str] | None
    group_by_dim: str | None
    dimension_as_of: str
    rows: list[dict[str, Any]]
    total: int | Decimal | None
    extra_metrics: dict[str, Any] = field(default_factory=dict)
    disclosure: Disclosure | None = None


def _dim_target_type(session: Session, tenant_id: str, dim_key: str) -> str:
    row = session.scalar(
        text(
            "SELECT target_entity_type FROM ont_dimensions"
            " WHERE tenant_id = :t AND dim_key = :dk"
        ),
        {"t": tenant_id, "dk": dim_key},
    )
    return str(row) if row else "customer"


def _round_cents_rows(
    raw_rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int, int]:
    out: list[dict[str, Any]] = []
    unbound = 0
    total_dec = Decimal(0)
    prev = 0
    for r in raw_rows:
        amt = Decimal(str(r["raw_val"] or 0))
        total_dec += amt
        cur = int(total_dec.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        val = cur - prev
        prev = cur
        if r["node_code"] == "__UNBOUND__":
            unbound += int(r["row_count"])
        else:
            out.append(
                {
                    "node_code": str(r["node_code"]),
                    "node_name": str(r["node_name"]),
                    "row_count": int(r["row_count"]),
                    "value": val,
                }
            )
    return out, sum(int(x["value"]) for x in out), unbound


def customer_dim_join_sql(
    date_expr: str,
    cust_id_expr: str,
    *,
    alias: str = "n",
    dim_param: str = ":dk",
    join_kind: str = "LEFT JOIN",
    node_code_param: str | None = None,
) -> str:
    """构造客户维度严格时点回退连接（canonical_key 优先，该时点无绑定时才回退 natural_key）。"""
    code_filter = f" AND _dn_dim.code = {node_code_param}" if node_code_param else ""
    return (
        f" {join_kind} LATERAL ("
        "   SELECT _v_dim.customer_id, _b_dim.binding_key, _b_dim.valid_from, _b_dim.valid_to,"
        "          _dn_dim.code, _dn_dim.name"
        "   FROM v_canonical_customers _v_dim"
        "   JOIN ont_entity_dimension_bindings _b_dim"
        f"     ON _b_dim.tenant_id = :t AND _b_dim.entity_type = 'customer'"
        f"    AND _b_dim.dim_key = {dim_param}"
        "    AND _b_dim.entity_key IN (_v_dim.canonical_key, _v_dim.natural_key)"
        f"    AND _b_dim.valid_from <= {date_expr}"
        f"    AND (_b_dim.valid_to IS NULL OR {date_expr} <= _b_dim.valid_to)"
        "   JOIN ont_dimension_nodes _dn_dim"
        f"     ON _dn_dim.tenant_id = _b_dim.tenant_id"
        f"    AND _dn_dim.node_key = _b_dim.node_key{code_filter}"
        f"   WHERE _v_dim.tenant_id = :t AND _v_dim.customer_id = {cust_id_expr}"
        "     AND ("
        "       _b_dim.entity_key = _v_dim.canonical_key"
        "       OR NOT EXISTS ("
        "         SELECT 1 FROM ont_entity_dimension_bindings _b2_dim"
        "         WHERE _b2_dim.tenant_id = _b_dim.tenant_id"
        "           AND _b2_dim.entity_type = 'customer'"
        f"           AND _b2_dim.dim_key = {dim_param}"
        "           AND _b2_dim.entity_key = _v_dim.canonical_key"
        f"           AND _b2_dim.valid_from <= {date_expr}"
        f"           AND (_b2_dim.valid_to IS NULL OR {date_expr} <= _b2_dim.valid_to)"
        "       )"
        "     )"
        f" ) {alias} ON TRUE"
    )


def ambiguous_sales_line_count(
    session: Session, tenant: str, start: str, end: str, *,
    customer_roles: list[str] | None = None, sku: str | None = None,
    category: str | None = None, dim_key: str | None = None, node: str | None = None,
    as_of: str | None = None,
) -> int:
    """只统计本次范围内、当前单据对应批次仍待核的舟谱原行。"""
    dim_join = customer_dim_join_sql(
        "CAST(:as_of AS date)" if as_of else "o.business_date",
        "COALESCE(o.delivery_store_id, o.billing_customer_id)",
        join_kind="JOIN", node_code_param=":node",
    ) if node and dim_key else ""
    return int(session.scalar(text(f"""
        SELECT COUNT(DISTINCT r.id)
        FROM raw_documents r
        JOIN std_sales_orders o ON o.tenant_id = r.tenant_id AND o.batch_id = r.batch_id
            AND o.doc_no = r.payload->>'doc_no'
        JOIN std_customers bill ON bill.customer_id = o.billing_customer_id
        LEFT JOIN std_products p ON p.tenant_id = :t AND p.sku = r.payload->>'sku'
        {dim_join}
        WHERE r.tenant_id = :t AND r.doc_type = 'zhoupu_ambiguous_sales_line'
          AND o.order_status = 'pending_confirmation'
          AND o.business_date >= CAST(:ps AS date) AND o.business_date < CAST(:pe AS date)
          AND (CAST(:roles AS text[]) IS NULL OR bill.customer_role = ANY(CAST(:roles AS text[])))
          AND (CAST(:sku AS text) IS NULL OR r.payload->>'sku' = :sku)
          AND (CAST(:category AS text) IS NULL OR p.base_category = :category)
    """), {
        "t": tenant, "ps": start, "pe": end, "roles": customer_roles,
        "sku": sku, "category": category, "dk": dim_key, "node": node, "as_of": as_of,
    }) or 0)


def _dim_join_sql(
    target_type: str, date_expr: str, cust_id_expr: str, prod_alias: str = "p"
) -> str:
    if target_type == "product":
        return (
            " LEFT JOIN ont_entity_dimension_bindings b"
            "   ON b.tenant_id = :t AND b.entity_type = 'product'"
            f"  AND b.dim_key = :dk AND b.entity_key = ('sku:' || {prod_alias}.sku)"
            f"  AND b.valid_from <= {date_expr}"
            f"  AND (b.valid_to IS NULL OR {date_expr} <= b.valid_to)"
            " LEFT JOIN ont_dimension_nodes n"
            "   ON n.tenant_id = b.tenant_id AND n.node_key = b.node_key"
        )
    return customer_dim_join_sql(date_expr, cust_id_expr, alias="n", dim_param=":dk")


def run_primitive(
    session: Session,
    tenant_id: str,
    primitive_name: str,
    *,
    period: tuple[str, str] | None = None,
    group_by_dim: str | None = None,
    filter_dim_node: str | None = None,
    entity_filter: str | None = None,
    product_category: str | None = None,
    store_key: str | None = None,
    dimension_as_of: Literal["event_date", "current"] = "event_date",
    as_of_date: str | None = None,
) -> PrimitiveResult:
    """执行注册表内的单事实域 × 单维度原语（全部在 caller rls_session 内执行）。"""
    core = load_core_ontology()
    if primitive_name not in core.primitives:
        raise ValueError(f"未注册的本体原语: {primitive_name}")
    spec = core.primitives[primitive_name]

    ref_day = as_of_date or date.today().isoformat()
    ps = period[0] if period else None
    pe = period[1] if period else None
    dim_target = _dim_target_type(session, tenant_id, group_by_dim) if group_by_dim else "customer"
    date_expr = "f.bdate" if dimension_as_of == "event_date" else "CAST(:ref_day AS date)"
    caliber_mode = "按业务日归属" if dimension_as_of == "event_date" else f"按现行({ref_day})重分类"

    extra: dict[str, Any] = {}
    out_rows: list[dict[str, Any]] = []
    unbound = 0
    total_val: int | Decimal | None = 0

    if primitive_name == "net_sales_cents":
        join_sql = _dim_join_sql(dim_target, date_expr, "f.store_id", "p") if group_by_dim else ""
        sel_node = (
            "COALESCE(n.code, '__UNBOUND__')" if group_by_dim else "'ALL'"
        )
        sel_name = (
            "COALESCE(n.name, '未绑定维度')" if group_by_dim else "'全量'"
        )
        where_sku = "WHERE (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))"
        if group_by_dim and filter_dim_node:
            where_all = (
                f"WHERE ({sel_node} = CAST(:ncode AS text))"
                " AND (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))"
            )
        else:
            where_all = where_sku
        if product_category:
            where_all += " AND p.base_category = :category"
        if store_key:
            where_all += (
                " AND f.store_id IN ("
                "SELECT vc.customer_id FROM v_canonical_customers vc"
                " WHERE vc.tenant_id = :t AND vc.canonical_key = CAST(:skey AS text))"
            )
        group_clause = (
            f"GROUP BY {sel_node}, {sel_name} ORDER BY node_code" if group_by_dim else ""
        )
        rows = (
            session.execute(
                text(
                    f"""
                    WITH f AS (
                        SELECT COALESCE(o.delivery_store_id, o.billing_customer_id) AS store_id,
                               o.business_date AS bdate,
                               l.product_id,
                               (CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
                                 * l.trade_qty * l.trade_unit_price_cents AS amt
                        FROM std_sales_orders o
                        JOIN std_sales_order_lines l ON l.order_id = o.order_id
                        WHERE o.tenant_id = :t AND NOT l.is_free_gift
                          AND o.order_status IN ('confirmed', 'header_only')
                          AND (CAST(:ps AS date) IS NULL OR o.business_date >= CAST(:ps AS date))
                          AND (CAST(:pe AS date) IS NULL OR o.business_date < CAST(:pe AS date))
                        UNION ALL
                        SELECT r.customer_id AS store_id,
                               r.business_date AS bdate,
                               l.product_id,
                               (CASE WHEN r.is_reversal THEN 1 ELSE -1 END)
                                 * l.trade_qty * l.trade_unit_price_cents AS amt
                        FROM std_returns r
                        JOIN std_return_lines l ON l.return_id = r.return_id
                        WHERE r.tenant_id = :t AND NOT l.is_free_gift
                          AND r.return_status = 'confirmed'
                          AND (CAST(:ps AS date) IS NULL OR r.business_date >= CAST(:ps AS date))
                          AND (CAST(:pe AS date) IS NULL OR r.business_date < CAST(:pe AS date))
                        UNION ALL
                        SELECT r.customer_id AS store_id,
                               r.business_date AS bdate,
                               CAST(NULL AS BIGINT) AS product_id,
                               (CASE WHEN r.is_reversal THEN 1 ELSE -1 END)
                                 * r.header_return_amount_cents AS amt
                        FROM std_returns r
                        WHERE r.tenant_id = :t
                          AND r.return_status = 'confirmed'
                          AND r.header_return_amount_cents IS NOT NULL
                          AND NOT EXISTS (
                              SELECT 1 FROM std_return_lines rl WHERE rl.return_id = r.return_id
                          )
                          AND (CAST(:ps AS date) IS NULL OR r.business_date >= CAST(:ps AS date))
                          AND (CAST(:pe AS date) IS NULL OR r.business_date < CAST(:pe AS date))
                    )
                    SELECT {sel_node} AS node_code,
                           {sel_name} AS node_name,
                           COUNT(*) AS row_count,
                           COALESCE(SUM(f.amt), 0) AS raw_val
                    FROM f
                    LEFT JOIN std_products p ON p.product_id = f.product_id
                    {join_sql}
                    {where_all}
                    {group_clause}
                    """
                ),
                {
                    "t": tenant_id,
                    "ps": ps,
                    "pe": pe,
                    "dk": group_by_dim,
                    "ncode": filter_dim_node if group_by_dim else None,
                    "sku": entity_filter,
                    "category": product_category,
                    "skey": store_key,
                    "ref_day": ref_day,
                },
            )
            .mappings()
            .all()
        )
        dict_rows = [dict(r) for r in rows]
        if group_by_dim:
            out_rows, total_cents, unbound = _round_cents_rows(dict_rows)
            if filter_dim_node:
                total_val = total_cents
            else:
                all_sum = int(
                    sum(
                        (Decimal(str(r["raw_val"] or 0)) for r in dict_rows),
                        Decimal(0),
                    ).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
                )
                total_val = all_sum
        else:
            raw_amt = Decimal(str(dict_rows[0]["raw_val"])) if dict_rows else Decimal(0)
            total_val = int(raw_amt.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            out_rows = [
                {
                    "node_code": "ALL",
                    "node_name": "全量",
                    "row_count": int(dict_rows[0]["row_count"]) if dict_rows else 0,
                    "value": total_val,
                }
            ]
        if ps and pe:
            ret_cov = return_coverage_for_period(session, tenant_id, ps, pe)
            extra["return_coverage"] = ret_cov
            has_unalloc_hdr_ret = bool(
                (dim_target == "product" or entity_filter or product_category)
                and session.scalar(
                    text(
                        "SELECT 1 FROM std_returns r"
                        " WHERE r.tenant_id = :t AND r.return_status = 'confirmed'"
                        "   AND r.header_return_amount_cents IS NOT NULL"
                        "   AND r.header_return_amount_cents <> 0"
                        "   AND r.business_date >= CAST(:ps AS date)"
                        "   AND r.business_date < CAST(:pe AS date)"
                        "   AND (CAST(:skey AS text) IS NULL OR r.customer_id IN ("
                        "       SELECT vc.customer_id FROM v_canonical_customers vc"
                        "       WHERE vc.tenant_id = :t"
                        "         AND vc.canonical_key = CAST(:skey AS text)"
                        "   ))"
                        "   AND NOT EXISTS ("
                        "       SELECT 1 FROM std_return_lines rl WHERE rl.return_id = r.return_id"
                        "   ) LIMIT 1"
                    ),
                    {"t": tenant_id, "ps": ps, "pe": pe, "skey": store_key},
                )
            )
            if not ret_cov["complete"] or has_unalloc_hdr_ret:
                if has_unalloc_hdr_ret:
                    extra["unallocated_header_returns"] = True
                total_val = None
                for out_row in out_rows:
                    out_row["value"] = None

    elif primitive_name == "gross_profit_one_cents":
        join_sql = _dim_join_sql(dim_target, date_expr, "f.store_id", "p") if group_by_dim else ""
        sel_node = "COALESCE(n.code, '__UNBOUND__')" if group_by_dim else "'ALL'"
        sel_name = "COALESCE(n.name, '未绑定维度')" if group_by_dim else "'全量'"
        where_sku = "WHERE (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))"
        if group_by_dim and filter_dim_node:
            where_all = (
                f"WHERE ({sel_node} = CAST(:ncode AS text))"
                " AND (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))"
            )
        else:
            where_all = where_sku
        group_clause = (
            f"GROUP BY {sel_node}, {sel_name} ORDER BY node_code" if group_by_dim else ""
        )
        over_ret_cte = over_returned_source_lines_sql(pe_param=":pe")
        sale_ok = (
            "l.line_id NOT IN (SELECT source_line_id FROM over_ret_lines)"
            " AND COALESCE(NULLIF(l.cost_amount_cents, 0),"
            "              l.base_qty * NULLIF(l.unit_cost_cents, 0)) > 0"
        )
        ret_ok = (
            "rl.source_line_id NOT IN (SELECT source_line_id FROM over_ret_lines)"
            " AND COALESCE(NULLIF(sol.cost_amount_cents, 0),"
            "              sol.base_qty * NULLIF(sol.unit_cost_cents, 0)) > 0"
        )
        rows = (
            session.execute(
                text(
                    f"""
                    WITH over_ret_lines AS MATERIALIZED {over_ret_cte},
                    f AS (
                        SELECT COALESCE(o.delivery_store_id, o.billing_customer_id) AS store_id,
                               o.business_date AS bdate,
                               l.product_id,
                               CASE WHEN {sale_ok}
                                    THEN (CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
                                         * ((CASE WHEN COALESCE(l.is_free_gift, FALSE) THEN 0
                                                  ELSE l.trade_qty * l.trade_unit_price_cents END)
                                            - COALESCE(
                                                NULLIF(l.cost_amount_cents, 0),
                                                l.base_qty * NULLIF(l.unit_cost_cents, 0)))
                                    ELSE 0 END AS gp1,
                               CASE WHEN {sale_ok}
                                    THEN (CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
                                         * (CASE WHEN COALESCE(l.is_free_gift, FALSE) THEN 0
                                                 ELSE l.trade_qty * l.trade_unit_price_cents END)
                                    ELSE 0 END AS cov_rev,
                               CASE WHEN {sale_ok}
                                    THEN 0 ELSE 1 END AS miss_cnt,
                               CASE WHEN {sale_ok}
                                    THEN 0
                                    ELSE (CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
                                         * (CASE WHEN COALESCE(l.is_free_gift, FALSE) THEN 0
                                                 ELSE l.trade_qty * l.trade_unit_price_cents END)
                                    END AS miss_rev
                        FROM std_sales_orders o
                        JOIN {COSTED_SALES_LINES_SQL} l ON l.order_id = o.order_id
                        WHERE o.tenant_id = :t
                          AND o.order_status IN ('confirmed', 'header_only')
                          AND (CAST(:ps AS date) IS NULL OR o.business_date >= CAST(:ps AS date))
                          AND (CAST(:pe AS date) IS NULL OR o.business_date < CAST(:pe AS date))
                        UNION ALL
                        SELECT r.customer_id AS store_id,
                               r.business_date AS bdate,
                               rl.product_id,
                               CASE WHEN {ret_ok}
                                    THEN (CASE WHEN r.is_reversal THEN 1 ELSE -1 END)
                                         * ((CASE WHEN COALESCE(rl.is_free_gift, FALSE) THEN 0
                                                  ELSE rl.trade_qty * rl.trade_unit_price_cents END)
                                            - (CASE WHEN NULLIF(sol.cost_amount_cents, 0)
                                                         IS NOT NULL
                                                         AND sol.base_qty > 0
                                                    THEN rl.base_qty
                                                         * sol.cost_amount_cents::numeric
                                                         / sol.base_qty
                                                    ELSE rl.base_qty
                                                         * NULLIF(sol.unit_cost_cents, 0)
                                               END))
                                    ELSE 0 END AS gp1,
                               CASE WHEN {ret_ok}
                                    THEN (CASE WHEN r.is_reversal THEN 1 ELSE -1 END)
                                         * (CASE WHEN COALESCE(rl.is_free_gift, FALSE) THEN 0
                                                 ELSE rl.trade_qty * rl.trade_unit_price_cents END)
                                    ELSE 0 END AS cov_rev,
                               CASE WHEN (rl.base_qty = 0 AND rl.trade_qty = 0)
                                          OR (rl.source_line_id NOT IN (
                                                  SELECT source_line_id FROM over_ret_lines
                                              )
                                              AND (sol.unit_cost_cents > 0
                                                   OR sol.cost_amount_cents > 0))
                                    THEN 0 ELSE 1 END AS miss_cnt,
                               CASE WHEN (rl.base_qty = 0 AND rl.trade_qty = 0) OR ({ret_ok})
                                    THEN 0
                                    ELSE (CASE WHEN r.is_reversal THEN 1 ELSE -1 END)
                                         * (CASE WHEN COALESCE(rl.is_free_gift, FALSE) THEN 0
                                                 ELSE rl.trade_qty * rl.trade_unit_price_cents END)
                                    END AS miss_rev
                        FROM std_returns r
                        JOIN std_return_lines rl ON rl.return_id = r.return_id
                        LEFT JOIN {COSTED_SALES_LINES_SQL} sol
                          ON sol.line_id = rl.source_line_id AND sol.tenant_id = r.tenant_id
                        WHERE r.tenant_id = :t
                          AND r.return_status = 'confirmed'
                          AND (CAST(:ps AS date) IS NULL OR r.business_date >= CAST(:ps AS date))
                          AND (CAST(:pe AS date) IS NULL OR r.business_date < CAST(:pe AS date))
                        UNION ALL
                        SELECT r.customer_id AS store_id,
                               r.business_date AS bdate,
                               CAST(NULL AS BIGINT) AS product_id,
                               0 AS gp1,
                               0 AS cov_rev,
                               1 AS miss_cnt,
                               (CASE WHEN r.is_reversal THEN 1 ELSE -1 END)
                                 * r.header_return_amount_cents AS miss_rev
                        FROM std_returns r
                        WHERE r.tenant_id = :t
                          AND r.return_status = 'confirmed'
                          AND r.header_return_amount_cents IS NOT NULL
                          AND NOT EXISTS (
                              SELECT 1 FROM std_return_lines rl WHERE rl.return_id = r.return_id
                          )
                          AND (CAST(:ps AS date) IS NULL OR r.business_date >= CAST(:ps AS date))
                          AND (CAST(:pe AS date) IS NULL OR r.business_date < CAST(:pe AS date))
                    )
                    SELECT {sel_node} AS node_code,
                           {sel_name} AS node_name,
                           COUNT(*) AS row_count,
                           CAST(COALESCE(ROUND(SUM(f.gp1)), 0) AS BIGINT) AS gp1_cents,
                           COALESCE(SUM(CASE WHEN f.miss_cnt = 0 THEN 1 ELSE 0 END), 0)
                             AS covered_cost_rows,
                           COALESCE(SUM(f.miss_cnt), 0) AS missing_cost_rows,
                           CAST(
                               COALESCE(ROUND(SUM(f.cov_rev)), 0) AS BIGINT
                           ) AS covered_cost_revenue_cents,
                           CAST(
                               COALESCE(ROUND(SUM(f.miss_rev)), 0) AS BIGINT
                           ) AS missing_cost_revenue_cents
                    FROM f
                    LEFT JOIN std_products p ON p.product_id = f.product_id
                    {join_sql}
                    {where_all}
                    {group_clause}
                    """
                ),
                {
                    "t": tenant_id,
                    "ps": ps,
                    "pe": pe,
                    "dk": group_by_dim,
                    "ncode": filter_dim_node if group_by_dim else None,
                    "sku": entity_filter,
                    "ref_day": ref_day,
                },
            )
            .mappings()
            .all()
        )
        miss_rows_tot = 0
        cov_rows_tot = 0
        miss_rev_tot = 0
        gp1_tot = 0
        for r in rows:
            gp1_v = int(r["gp1_cents"] or 0)
            cov_r = int(r["covered_cost_rows"] or 0)
            miss_r = int(r["missing_cost_rows"] or 0)
            miss_rev_r = int(r["missing_cost_revenue_cents"] or 0)
            cov_rev_r = int(r["covered_cost_revenue_cents"] or 0)
            gp1_tot += gp1_v
            cov_rows_tot += cov_r
            miss_rows_tot += miss_r
            miss_rev_tot += miss_rev_r
            if group_by_dim and r["node_code"] == "__UNBOUND__":
                unbound += int(r["row_count"])
                continue
            row_gp1: int | None = None if (miss_r > 0 and cov_r == 0) else gp1_v
            out_rows.append(
                {
                    "node_code": str(r["node_code"]),
                    "node_name": str(r["node_name"]),
                    "row_count": int(r["row_count"]),
                    "value": row_gp1,
                    "covered_cost_rows": cov_r,
                    "covered_cost_revenue_cents": cov_rev_r,
                    "missing_cost_rows": miss_r,
                    "missing_cost_revenue_cents": miss_rev_r,
                }
            )
        total_val = None if (miss_rows_tot > 0 and cov_rows_tot == 0) else gp1_tot
        extra["covered_cost_rows"] = cov_rows_tot
        extra["total_cost_rows"] = cov_rows_tot + miss_rows_tot
        extra["missing_cost_rows"] = miss_rows_tot
        extra["missing_cost_revenue_cents"] = miss_rev_tot
        if ps and pe:
            ret_cov = return_coverage_for_period(session, tenant_id, ps, pe)
            extra["return_coverage"] = ret_cov
            has_unalloc_hdr_ret = bool(
                (dim_target == "product" or entity_filter)
                and session.scalar(
                    text(
                        "SELECT 1 FROM std_returns r"
                        " WHERE r.tenant_id = :t AND r.return_status = 'confirmed'"
                        "   AND r.header_return_amount_cents IS NOT NULL"
                        "   AND r.header_return_amount_cents <> 0"
                        "   AND r.business_date >= CAST(:ps AS date)"
                        "   AND r.business_date < CAST(:pe AS date)"
                        "   AND NOT EXISTS ("
                        "       SELECT 1 FROM std_return_lines rl WHERE rl.return_id = r.return_id"
                        "   ) LIMIT 1"
                    ),
                    {"t": tenant_id, "ps": ps, "pe": pe},
                )
            )
            if not ret_cov["complete"] or has_unalloc_hdr_ret:
                if has_unalloc_hdr_ret:
                    extra["unallocated_header_returns"] = True
                total_val = None
                for out_row in out_rows:
                    out_row["value"] = None

    elif primitive_name == "inventory_value_cents":
        join_sql = (
            " LEFT JOIN ont_entity_dimension_bindings b"
            "   ON b.tenant_id = :t AND b.entity_type = 'product' AND b.dim_key = :dk"
            "  AND b.entity_key = ('sku:' || p.sku)"
            "  AND b.valid_from <= CAST(:ref_day AS date)"
            "  AND (b.valid_to IS NULL OR CAST(:ref_day AS date) <= b.valid_to)"
            " LEFT JOIN ont_dimension_nodes n"
            "   ON n.tenant_id = b.tenant_id AND n.node_key = b.node_key"
            if (group_by_dim and dim_target == "product")
            else ""
        )
        sel_node = "COALESCE(n.code, '__UNBOUND__')" if join_sql else "'ALL'"
        sel_name = "COALESCE(n.name, '未绑定维度')" if join_sql else "'全量'"
        group_clause = f"GROUP BY {sel_node}, {sel_name} ORDER BY node_code" if join_sql else ""
        rows = (
            session.execute(
                text(
                    f"""
                    WITH latest AS (
                        SELECT DISTINCT ON (s.warehouse_id, s.product_id)
                               s.warehouse_id, s.product_id, s.on_hand,
                               s.book_value_cents, s.unit_cost_cents, s.cost_source
                        FROM std_inventory_snapshots s
                        WHERE s.tenant_id = :t
                          AND (
                              CAST(:as_of AS date) IS NULL
                              OR s.snapshot_date <= CAST(:as_of AS date)
                          )
                          AND (s.retired_on IS NULL OR s.retired_on > CAST(:as_of AS date))
                        ORDER BY s.warehouse_id, s.product_id,
                                 s.snapshot_date DESC, s.snapshot_id DESC
                    )
                    SELECT {sel_node} AS node_code,
                           {sel_name} AS node_name,
                           COUNT(*) AS row_count,
                           CAST(
                               ROUND(COALESCE(SUM(
                                   CASE
                                       WHEN l.cost_source IN ('missing', 'conflict') THEN 0
                                       WHEN l.book_value_cents IS NOT NULL
                                            AND (
                                                l.book_value_cents > 0
                                                OR l.on_hand = 0
                                                OR (l.on_hand < 0 AND l.book_value_cents < 0)
                                            )
                                       THEN l.book_value_cents::numeric
                                       WHEN NULLIF(l.unit_cost_cents, 0) > 0
                                       THEN l.on_hand * l.unit_cost_cents
                                       WHEN l.cost_source IS NULL
                                            AND NULLIF(p.unit_cost_cents, 0) > 0
                                       THEN l.on_hand * p.unit_cost_cents
                                       ELSE 0
                                   END
                               ), 0)) AS BIGINT
                           ) AS inv_cents,
                           COALESCE(SUM(CASE WHEN l.on_hand <> 0 AND (
                               l.cost_source IN ('missing', 'conflict', 'partial_lots_sum')
                               OR ((l.book_value_cents IS NULL
                                    OR (l.book_value_cents <= 0
                                        AND NOT (l.on_hand < 0 AND l.book_value_cents < 0)))
                                   AND NULLIF(l.unit_cost_cents, 0) IS NULL
                                   AND (l.cost_source IS NOT NULL
                                        OR NULLIF(p.unit_cost_cents, 0) IS NULL))
                           ) THEN 1 ELSE 0 END), 0) AS missing_cost_skus
                    FROM latest l
                    JOIN std_products p ON p.product_id = l.product_id
                    {join_sql}
                    WHERE (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))
                      AND (CAST(:ncode AS text) IS NULL OR {sel_node} = CAST(:ncode AS text))
                    {group_clause}
                    """
                ),
                {
                    "t": tenant_id,
                    "as_of": as_of_date,
                    "ref_day": ref_day,
                    "dk": group_by_dim,
                    "sku": entity_filter,
                    "ncode": filter_dim_node if join_sql else None,
                },
            )
            .mappings()
            .all()
        )
        miss_skus = 0
        inv_tot = 0
        for r in rows:
            inv_tot += int(r["inv_cents"] or 0)
            miss_skus += int(r["missing_cost_skus"] or 0)
            if join_sql and r["node_code"] == "__UNBOUND__":
                unbound += int(r["row_count"])
                continue
            out_rows.append(
                {
                    "node_code": str(r["node_code"]),
                    "node_name": str(r["node_name"]),
                    "row_count": int(r["row_count"]),
                    "value": int(r["inv_cents"] or 0),
                    "missing_cost_skus": int(r["missing_cost_skus"] or 0),
                }
            )
        total_val = inv_tot
        extra["missing_cost_skus"] = miss_skus

    elif primitive_name in (
        "ordered_base_qty",
        "shipped_base_qty",
        "signed_base_qty",
        "net_shipped_base_qty",
    ):
        def _run_delivery_or_order(mode: str) -> dict[tuple[str, str], tuple[Decimal | None, int]]:
            if mode == "order":
                base_cte = """
                    WITH f AS (
                        SELECT COALESCE(o.delivery_store_id, o.billing_customer_id) AS store_id,
                               o.business_date AS bdate,
                               l.product_id,
                               (CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
                                 * COALESCE(l.ordered_base_qty, l.base_qty) AS qty,
                               1::int AS has_signed
                        FROM std_sales_orders o
                        JOIN std_sales_order_lines l ON l.order_id = o.order_id
                        WHERE o.tenant_id = :t
                          AND o.order_status IN ('confirmed', 'header_only')
                          AND (CAST(:ps AS date) IS NULL OR o.business_date >= CAST(:ps AS date))
                          AND (CAST(:pe AS date) IS NULL OR o.business_date < CAST(:pe AS date))
                    )
                """
            elif mode == "return":
                base_cte = """
                    WITH f AS (
                        SELECT r.customer_id AS store_id,
                               r.business_date AS bdate,
                               l.product_id,
                               (CASE WHEN r.is_reversal THEN -1 ELSE 1 END) * l.base_qty AS qty,
                               1::int AS has_signed
                        FROM std_returns r
                        JOIN std_return_lines l ON l.return_id = r.return_id
                        WHERE r.tenant_id = :t
                          AND r.return_status = 'confirmed'
                          AND (CAST(:ps AS date) IS NULL OR r.business_date >= CAST(:ps AS date))
                          AND (CAST(:pe AS date) IS NULL OR r.business_date < CAST(:pe AS date))
                    )
                """
            else:
                col_expr = "dl.signed_base_qty" if mode == "signed" else "dl.base_qty"
                base_cte = f"""
                    WITH vf_del AS MATERIALIZED (
                        SELECT source_line_id_pk, resolved_order_line_id
                        FROM v_link_fulfillment
                        WHERE tenant_id = :t
                          AND source_kind = 'delivery_line'
                          AND (CAST(:ps AS date) IS NULL OR business_date >= CAST(:ps AS date))
                          AND (CAST(:pe AS date) IS NULL OR business_date < CAST(:pe AS date))
                    ),
                    f AS (
                        SELECT COALESCE(o.delivery_store_id, o.billing_customer_id) AS store_id,
                               d.business_date AS bdate,
                               dl.product_id,
                               (CASE WHEN d.is_reversal THEN -1 ELSE 1 END) * {col_expr} AS qty,
                               (CASE WHEN {col_expr} IS NOT NULL THEN 1 ELSE 0 END) AS has_signed
                        FROM std_delivery_lines dl
                        JOIN std_deliveries d ON d.delivery_id = dl.delivery_id
                        LEFT JOIN vf_del vf ON vf.source_line_id_pk = dl.line_id
                        LEFT JOIN std_sales_order_lines vsol
                          ON vsol.line_id = vf.resolved_order_line_id
                        LEFT JOIN std_sales_orders o
                          ON o.order_id = COALESCE(d.sales_order_id, vsol.order_id)
                        WHERE d.tenant_id = :t
                          AND (CAST(:ps AS date) IS NULL OR d.business_date >= CAST(:ps AS date))
                          AND (CAST(:pe AS date) IS NULL OR d.business_date < CAST(:pe AS date))
                    )
                """
            join_sql = (
                _dim_join_sql(dim_target, date_expr, "f.store_id", "p") if group_by_dim else ""
            )
            sel_node = "COALESCE(n.code, '__UNBOUND__')" if group_by_dim else "'ALL'"
            sel_name = "COALESCE(n.name, '未绑定维度')" if group_by_dim else "'全量'"
            where_node = (
                f" AND {sel_node} = CAST(:ncode AS text)"
                if (group_by_dim and filter_dim_node)
                else ""
            )
            group_clause = (
                f"GROUP BY {sel_node}, {sel_name} ORDER BY node_code" if group_by_dim else ""
            )
            qrows = (
                session.execute(
                    text(
                        f"""
                        {base_cte}
                        SELECT {sel_node} AS node_code,
                               {sel_name} AS node_name,
                               COUNT(*) AS row_count,
                               SUM(f.qty) AS sum_qty,
                               SUM(f.has_signed) AS signed_cnt
                        FROM f
                        JOIN std_products p ON p.product_id = f.product_id
                        {join_sql}
                        WHERE (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))
                        {where_node}
                        {group_clause}
                        """
                    ),
                    {
                        "t": tenant_id,
                        "ps": ps,
                        "pe": pe,
                        "dk": group_by_dim,
                        "ncode": filter_dim_node,
                        "sku": entity_filter,
                        "ref_day": ref_day,
                    },
                )
                .mappings()
                .all()
            )
            res_map: dict[tuple[str, str], tuple[Decimal | None, int]] = {}
            for qr in qrows:
                rcnt = int(qr["row_count"])
                val = (
                    Decimal(str(qr["sum_qty"]))
                    if (int(qr["signed_cnt"] or 0) == rcnt and qr["sum_qty"] is not None)
                    else None
                )
                res_map[(str(qr["node_code"]), str(qr["node_name"]))] = (val, rcnt)
            return res_map

        def _delivery_coverage_by_node() -> tuple[
            dict[tuple[str, str], dict[str, Any]], int, int, list[str]
        ]:
            join_sql = (
                _dim_join_sql(dim_target, date_expr, "f.store_id", "p") if group_by_dim else ""
            )
            sel_node = "COALESCE(n.code, '__UNBOUND__')" if group_by_dim else "'ALL'"
            sel_name = "COALESCE(n.name, '未绑定维度')" if group_by_dim else "'全量'"
            cov_group_cols = f"{sel_node}, {sel_name}, f.doc_no" if group_by_dim else "f.doc_no"
            where_node = (
                f" AND {sel_node} = CAST(:ncode AS text)"
                if (group_by_dim and filter_dim_node)
                else ""
            )
            crows = (
                session.execute(
                    text(
                        f"""
                        WITH vf_del AS MATERIALIZED (
                            SELECT source_line_id_pk, resolved_order_line_id
                            FROM v_link_fulfillment
                            WHERE tenant_id = :t
                              AND source_kind = 'delivery_line'
                              AND (CAST(:ps AS date) IS NULL
                                   OR business_date >= CAST(:ps AS date))
                              AND (CAST(:pe AS date) IS NULL
                                   OR business_date < CAST(:pe AS date))
                        ),
                        del_in_period AS MATERIALIZED (
                            SELECT d.sales_order_id,
                                   dl.product_id,
                                   dl.source_line_id,
                                   vf.resolved_order_line_id
                            FROM std_delivery_lines dl
                            JOIN std_deliveries d ON d.delivery_id = dl.delivery_id
                            LEFT JOIN vf_del vf ON vf.source_line_id_pk = dl.line_id
                            WHERE d.tenant_id = :t
                              AND (CAST(:ps AS date) IS NULL
                                   OR d.business_date >= CAST(:ps AS date))
                              AND (CAST(:pe AS date) IS NULL
                                   OR d.business_date < CAST(:pe AS date))
                        ),
                        covered_exact AS (
                            SELECT DISTINCT
                                COALESCE(source_line_id, resolved_order_line_id) AS line_id
                            FROM del_in_period
                            WHERE source_line_id IS NOT NULL
                               OR resolved_order_line_id IS NOT NULL
                        ),
                        covered_unlinked_pair AS (
                            SELECT DISTINCT sales_order_id AS order_id, product_id
                            FROM del_in_period
                            WHERE source_line_id IS NULL
                              AND resolved_order_line_id IS NULL
                              AND sales_order_id IS NOT NULL
                        ),
                        covered_fallback AS (
                            SELECT MIN(l2.line_id) AS line_id
                            FROM std_sales_order_lines l2
                            JOIN covered_unlinked_pair p
                              ON p.order_id = l2.order_id AND p.product_id = l2.product_id
                            WHERE l2.tenant_id = :t
                            GROUP BY l2.order_id, l2.product_id
                            HAVING COUNT(*) = 1
                        ),
                        covered_all AS (
                            SELECT line_id FROM covered_exact
                            UNION
                            SELECT line_id FROM covered_fallback
                        ),
                        f AS (
                            SELECT COALESCE(o.delivery_store_id, o.billing_customer_id) AS store_id,
                                   o.business_date AS bdate,
                                   o.doc_no,
                                   l.line_id,
                                   l.product_id,
                                   (ca.line_id IS NOT NULL) AS is_covered
                            FROM std_sales_orders o
                            JOIN std_sales_order_lines l ON l.order_id = o.order_id
                            LEFT JOIN covered_all ca ON ca.line_id = l.line_id
                            WHERE o.tenant_id = :t
                              AND NOT o.is_reversal
                              AND o.order_status IN ('confirmed', 'header_only')
                              AND (CAST(:ps AS date) IS NULL
                                   OR o.business_date >= CAST(:ps AS date))
                              AND (CAST(:pe AS date) IS NULL
                                   OR o.business_date < CAST(:pe AS date))
                        )
                        SELECT {sel_node} AS node_code,
                               {sel_name} AS node_name,
                               f.doc_no,
                               MIN(f.bdate) AS min_bdate,
                               COUNT(*) AS line_cnt,
                               SUM(CASE WHEN f.is_covered THEN 1 ELSE 0 END) AS cov_cnt
                        FROM f
                        JOIN std_products p ON p.product_id = f.product_id
                        {join_sql}
                        WHERE (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))
                        {where_node}
                        GROUP BY {cov_group_cols}
                        ORDER BY min_bdate, f.doc_no
                        """
                    ),
                    {
                        "t": tenant_id,
                        "ps": ps,
                        "pe": pe,
                        "dk": group_by_dim,
                        "ncode": filter_dim_node,
                        "sku": entity_filter,
                        "ref_day": ref_day,
                    },
                )
                .mappings()
                .all()
            )
            by_node: dict[tuple[str, str], dict[str, Any]] = {}
            node_uncov_seen: dict[tuple[str, str], set[str]] = {}
            tot_lines = 0
            cov_lines = 0
            uncov_docs: list[str] = []
            uncov_seen: set[str] = set()
            for cr in crows:
                nk = (str(cr["node_code"]), str(cr["node_name"]))
                entry = by_node.setdefault(
                    nk, {"total": 0, "covered": 0, "uncovered": 0, "uncovered_docs": []}
                )
                seen_n = node_uncov_seen.setdefault(nk, set())
                lcnt = int(cr["line_cnt"] or 0)
                ccnt = int(cr["cov_cnt"] or 0)
                ucnt = lcnt - ccnt
                entry["total"] += lcnt
                entry["covered"] += ccnt
                entry["uncovered"] += ucnt
                if not (group_by_dim and nk[0] == "__UNBOUND__"):
                    tot_lines += lcnt
                    cov_lines += ccnt
                if ucnt > 0:
                    dn = str(cr["doc_no"])
                    if dn not in seen_n:
                        seen_n.add(dn)
                        entry["uncovered_docs"].append(dn)
                    if not (group_by_dim and nk[0] == "__UNBOUND__") and dn not in uncov_seen:
                        uncov_seen.add(dn)
                        uncov_docs.append(dn)
            return by_node, tot_lines, cov_lines, uncov_docs

        def _return_receipt_by_node() -> dict[tuple[str, str], dict[str, Any]]:
            join_sql = (
                _dim_join_sql(dim_target, date_expr, "f.store_id", "p") if group_by_dim else ""
            )
            sel_node = "COALESCE(n.code, '__UNBOUND__')" if group_by_dim else "'ALL'"
            sel_name = "COALESCE(n.name, '未绑定维度')" if group_by_dim else "'全量'"
            where_node = (
                f" AND {sel_node} = CAST(:ncode AS text)"
                if (group_by_dim and filter_dim_node)
                else ""
            )
            rrows = (
                session.execute(
                    text(
                        f"""
                        WITH mv AS (
                            SELECT tenant_id, source_doc_no, sku, SUM(base_qty) AS move_qty
                            FROM std_inventory_moves
                            WHERE tenant_id = :t AND move_kind = 'sale_return'
                            GROUP BY tenant_id, source_doc_no, sku
                        ),
                        f AS (
                            SELECT r.customer_id AS store_id,
                                   r.business_date AS bdate,
                                   r.doc_no,
                                   r.is_reversal,
                                   l.line_id,
                                   l.product_id,
                                   l.base_qty,
                                   l.received_base_qty
                            FROM std_returns r
                            JOIN std_return_lines l ON l.return_id = r.return_id
                            WHERE r.tenant_id = :t
                              AND r.return_status = 'confirmed'
                              AND (CAST(:ps AS date) IS NULL
                                   OR r.business_date >= CAST(:ps AS date))
                              AND (CAST(:pe AS date) IS NULL
                                   OR r.business_date < CAST(:pe AS date))
                        )
                        SELECT {sel_node} AS node_code,
                               {sel_name} AS node_name,
                               f.doc_no,
                               p.sku,
                               f.is_reversal,
                               f.base_qty,
                               f.received_base_qty,
                               mv.move_qty
                        FROM f
                        JOIN std_products p ON p.product_id = f.product_id
                        LEFT JOIN mv
                          ON mv.tenant_id = :t AND mv.source_doc_no = f.doc_no AND mv.sku = p.sku
                        {join_sql}
                        WHERE (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))
                        {where_node}
                        ORDER BY f.bdate, f.doc_no, f.line_id
                        """
                    ),
                    {
                        "t": tenant_id,
                        "ps": ps,
                        "pe": pe,
                        "dk": group_by_dim,
                        "ncode": filter_dim_node,
                        "sku": entity_filter,
                        "ref_day": ref_day,
                    },
                )
                .mappings()
                .all()
            )
            res: dict[tuple[str, str], dict[str, Any]] = {}
            seen_mv: dict[tuple[str, str], set[tuple[str, str, bool]]] = {}
            for rr in rrows:
                nk = (str(rr["node_code"]), str(rr["node_name"]))
                entry = res.setdefault(
                    nk,
                    {
                        "row_count": 0,
                        "after_sales": Decimal(0),
                        "verified_received": Decimal(0),
                        "unverified_lines": 0,
                    },
                )
                entry["row_count"] += 1
                sign = Decimal(-1) if rr["is_reversal"] else Decimal(1)
                entry["after_sales"] += sign * Decimal(str(rr["base_qty"]))
                if rr["received_base_qty"] is not None:
                    entry["verified_received"] += sign * Decimal(str(rr["received_base_qty"]))
                elif rr["move_qty"] is not None:
                    s = seen_mv.setdefault(nk, set())
                    mkey = (str(rr["doc_no"]), str(rr["sku"]), bool(rr["is_reversal"]))
                    if mkey not in s:
                        s.add(mkey)
                        entry["verified_received"] += sign * Decimal(str(rr["move_qty"]))
                else:
                    entry["unverified_lines"] += 1
            return res

        if primitive_name == "ordered_base_qty":
            m1 = _run_delivery_or_order("order")
        elif primitive_name == "shipped_base_qty":
            ev_map = _run_delivery_or_order("shipped")
            cov_map, tot_ol, cov_ol, uncov_docs = _delivery_coverage_by_node()
            ev_vals = [
                v
                for (nc, _), (v, _) in ev_map.items()
                if not (group_by_dim and nc == "__UNBOUND__") and v is not None
            ]
            ev_total: Decimal | None = sum(ev_vals, Decimal(0)) if ev_vals else None
            extra["evidenced_shipped_base_qty"] = ev_total
            extra["total_order_lines"] = tot_ol
            extra["covered_order_lines"] = cov_ol
            extra["uncovered_order_docs"] = uncov_docs
            m1 = {}
            for k in sorted(set(ev_map) | set(cov_map)):
                ev_val, ev_cnt = ev_map.get(k, (None, 0))
                uncov_cnt = cov_map.get(k, {}).get("uncovered", 0)
                if uncov_cnt > 0 or ev_val is None:
                    m1[k] = (None, ev_cnt)
                else:
                    m1[k] = (ev_val, ev_cnt)
        elif primitive_name == "signed_base_qty":
            m1 = _run_delivery_or_order("signed")
        else:
            ev_map = _run_delivery_or_order("shipped")
            cov_map, tot_ol, cov_ol, uncov_docs = _delivery_coverage_by_node()
            ret_map = _return_receipt_by_node()
            ev_vals = [
                v
                for (nc, _), (v, _) in ev_map.items()
                if not (group_by_dim and nc == "__UNBOUND__") and v is not None
            ]
            extra["evidenced_shipped_base_qty"] = sum(ev_vals, Decimal(0)) if ev_vals else None
            extra["total_order_lines"] = tot_ol
            extra["covered_order_lines"] = cov_ol
            extra["uncovered_order_docs"] = uncov_docs
            after_tot = Decimal(0)
            ver_ret_tot = Decimal(0)
            unver_ret_tot = 0
            for (nc, _), rinfo in ret_map.items():
                if group_by_dim and nc == "__UNBOUND__":
                    continue
                after_tot += rinfo["after_sales"]
                ver_ret_tot += rinfo["verified_received"]
                unver_ret_tot += rinfo["unverified_lines"]
            extra["after_sales_return_base_qty"] = after_tot
            extra["unverified_return_lines"] = unver_ret_tot
            extra["verified_return_received_base_qty"] = (
                None if unver_ret_tot > 0 else ver_ret_tot
            )
            keys = sorted(set(ev_map) | set(cov_map) | set(ret_map))
            m1 = {}
            for k in keys:
                sv, sc = ev_map.get(k, (None, 0))
                uncov_cnt = cov_map.get(k, {}).get("uncovered", 0)
                rinfo_opt = ret_map.get(k)
                rc = rinfo_opt["row_count"] if rinfo_opt else 0
                unver_r = rinfo_opt["unverified_lines"] if rinfo_opt else 0
                if sv is None or uncov_cnt > 0 or unver_r > 0:
                    m1[k] = (None, sc + rc)
                else:
                    ver_r = rinfo_opt["verified_received"] if rinfo_opt else Decimal(0)
                    m1[k] = (sv - ver_r, sc + rc)

        if not m1:
            total_val = None
        else:
            all_vals: list[Decimal] = []
            has_null_group = False
            for (nc, nn), (qv, rcnt) in m1.items():
                if group_by_dim and nc == "__UNBOUND__":
                    unbound += rcnt
                    continue
                if qv is None:
                    has_null_group = True
                else:
                    all_vals.append(qv)
                out_rows.append(
                    {
                        "node_code": nc,
                        "node_name": nn,
                        "row_count": rcnt,
                        "value": qv,
                    }
                )
            total_val = (
                None if (has_null_group or not all_vals) else sum(all_vals, Decimal(0))
            )

    disc = _same_session_disclosure(
        session,
        tenant_id,
        caliber_note=(
            f"原语 {spec.title}（单事实域 {spec.fact_domain}；{caliber_mode}"
            + (f"；期间 {period_label(ps, pe)}" if ps and pe else "")
            + "）"
        ),
        dim_key=group_by_dim,
        unbound_rows=unbound,
    )
    return PrimitiveResult(
        primitive_name=primitive_name,
        unit=spec.unit,
        period=period,
        group_by_dim=group_by_dim,
        dimension_as_of=dimension_as_of,
        rows=out_rows,
        total=total_val,
        extra_metrics=extra,
        disclosure=disc,
    )
