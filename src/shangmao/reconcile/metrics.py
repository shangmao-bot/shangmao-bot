"""确定性指标：全部 SQL 聚合，金额一律 cents（整数）。

口径（本仓单一基线）：
- 净销售额 = Σ(销售行 trade_qty × trade_unit_price_cents)
             − Σ(退货行 trade_qty × trade_unit_price_cents)；
  赠品行不计（is_free_gift）；红冲单按负向计入；
  期间按 business_date 归属。
- 毛利一 = 净销售额 − Σ(行 base_qty × unit_cost_cents)（缺成本行记 NULL 并单列披露，
  不得按 0 估算）。
- 应收余额仅使用截至查询日最新的明确全量有效批次。
- 库存金额 = Σ(on_hand × unit_cost_cents)（缺成本品同样单列披露）。
"""

from __future__ import annotations

from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.money import CumulativeCents
from shangmao.reconcile.cost_evidence import (
    COSTED_SALES_LINES_SQL,
    over_returned_source_lines_sql,
)
from shangmao.reconcile.daily_rollup import can_use_daily_rollup


def fee_fetch_failed_for_period(
    session: Session, tenant: str, period_start: str, period_end: str
) -> bool:
    """各营业日以最近一次实际抓取费用的批次为准，银行手续费不补齐经营费用。"""
    return bool(session.scalar(
        text("""
            SELECT bool_or(failed) FROM (
                SELECT DISTINCT ON (c.business_date)
                    strpos(d.payload->>'warnings', 'fees_fetch_failed') > 0 AS failed
                FROM sync_batch_coverage c JOIN raw_documents d USING (tenant_id, batch_id)
                WHERE c.tenant_id=:t AND c.domain='sales_lines'
                  AND c.business_date >= :ps AND c.business_date < :pe
                  AND d.doc_type IN ('fetcher_summary', 'fee_import_check')
                  AND (d.payload->'standard_rows' ? 'fees'
                       OR strpos(d.payload->>'warnings', 'fees_fetch_failed') > 0)
                ORDER BY c.business_date, c.batch_id DESC, (d.doc_type='fee_import_check') DESC
            ) latest
        """),
        {"t": tenant, "ps": period_start, "pe": period_end},
    ))


def return_coverage_for_period(
    session: Session, tenant: str, period_start: str, period_end: str,
    *, require_calendar: bool = False,
) -> dict[str, Any]:
    """complete 表示交易日到齐。月结等场景再要求两域逐自然日都可比。"""
    ro_key = session.info.get("_smb_ro_cache_key")
    cache_bucket: dict[Any, dict[str, Any]] | None = None
    cache_k: Any = None
    if ro_key is not None:
        cache_bucket = session.info.setdefault("_smb_ro_ret_cov", {})
        cache_k = (ro_key, tenant, str(period_start), str(period_end), require_calendar)
        if cache_k in cache_bucket:
            cached = dict(cache_bucket[cache_k])
            for list_k in ("missing_dates", "covered_dates", "reasons"):
                if isinstance(cached.get(list_k), list):
                    cached[list_k] = list(cached[list_k])
            return cached

    def _store_and_return(res: dict[str, Any]) -> dict[str, Any]:
        if cache_bucket is not None and cache_k is not None:
            saved = dict(res)
            for list_k in ("missing_dates", "covered_dates", "reasons"):
                if isinstance(saved.get(list_k), list):
                    saved[list_k] = list(saved[list_k])
            cache_bucket[cache_k] = saved
        return res

    rows = (
        session.execute(
            text(
                """
                SELECT DISTINCT ON (business_date)
                    business_date::text AS bdate,
                    status,
                    reason
                FROM sync_batch_coverage
                WHERE tenant_id = :t
                  AND domain = 'returns'
                  AND business_date >= CAST(:ps AS date)
                  AND business_date < CAST(:pe AS date)
                ORDER BY business_date, coverage_id DESC
                """
            ),
            {"t": tenant, "ps": period_start, "pe": period_end},
        )
        .mappings()
        .all()
    )
    pending_ret_dates = [
        str(d)
        for d in session.scalars(
            text(
                """
                SELECT DISTINCT business_date::text
                FROM std_returns
                WHERE tenant_id = :t
                  AND return_status = 'pending'
                  AND business_date >= CAST(:ps AS date)
                  AND business_date < CAST(:pe AS date)
                ORDER BY 1
                """
            ),
            {"t": tenant, "ps": period_start, "pe": period_end},
        ).all()
    ]
    if can_use_daily_rollup(session, tenant, include_cost=False, has_product_filter=False):
        sales_dates = [
            str(d)
            for d in session.scalars(
                text(
                    """
                    SELECT DISTINCT business_date::text
                    FROM rpt_daily_store_sales
                    WHERE tenant_id = :t
                      AND has_sales_line
                      AND business_date >= CAST(:ps AS date)
                      AND business_date < CAST(:pe AS date)
                    ORDER BY 1
                    """
                ),
                {"t": tenant, "ps": period_start, "pe": period_end},
            ).all()
        ]
    else:
        sales_dates = [
            str(d)
            for d in session.scalars(
                text(
                    """
                    SELECT DISTINCT o.business_date::text
                    FROM std_sales_orders o
                    JOIN std_sales_order_lines l ON l.order_id = o.order_id
                    WHERE o.tenant_id = :t
                      AND o.order_status IN ('confirmed', 'header_only')
                      AND o.business_date >= CAST(:ps AS date)
                      AND o.business_date < CAST(:pe AS date)
                    ORDER BY 1
                    """
                ),
                {"t": tenant, "ps": period_start, "pe": period_end},
            ).all()
        ]
    # 已启用 sales_lines 逐日覆盖的租户按全销售日严格闭环（含整期缺行/部分断日均拦截）；
    # 尚未接入 sales_lines 域的旧单域包或单表连接器保留退货主表校验，避免误伤毛销显示。
    sales_coverage = session.execute(
        text(
            "SELECT DISTINCT ON (business_date) business_date, status"
            " FROM sync_batch_coverage WHERE tenant_id = :t AND domain = 'sales_lines'"
            " AND business_date >= CAST(:ps AS date) AND business_date < CAST(:pe AS date)"
            " ORDER BY business_date, coverage_id DESC"
        ),
        {"t": tenant, "ps": period_start, "pe": period_end},
    ).all()
    tenant_tracks_sales_lines = bool(sales_coverage) or bool(
        session.scalar(
            text(
                "SELECT 1 FROM sync_batch_coverage"
                " WHERE tenant_id = :t AND domain = 'sales_lines' LIMIT 1"
            ),
            {"t": tenant},
        )
    )
    days = (date.fromisoformat(str(period_end)) - date.fromisoformat(str(period_start))).days
    sales_complete = sum(r.status == "complete" for r in sales_coverage) == days
    if not sales_dates and not sales_complete:
        # 仅收到退单无法证明全期零销售，仍保留退单的独立核查线索。
        has_returns = rows or pending_ret_dates or session.scalar(
            text(
                "SELECT 1 FROM std_returns WHERE tenant_id = :t AND return_status = 'confirmed'"
                " AND business_date >= CAST(:ps AS date) AND business_date < CAST(:pe AS date)"
                " LIMIT 1"
            ),
            {"t": tenant, "ps": period_start, "pe": period_end},
        )
        return _store_and_return({
            "complete": False,
            "status": "partial" if has_returns or sales_coverage else "no_data",
            "sales_missing": True,
            "missing_dates": pending_ret_dates,
            "covered_dates": [str(r["bdate"]) for r in rows if r["status"] == "complete"],
            "reasons": ["未证实本期销售已完整同步"],
            "note": "本期缺少完整销售覆盖，毛销、净销与变动待核"
                    + ("，另有待核退单" if pending_ret_dates else ""),
        })
    if not rows and not pending_ret_dates:
        if not sales_dates:
            sales_dates = [str(r.business_date) for r in sales_coverage]
        span_sales = (
            f"{sales_dates[0]}~{sales_dates[-1]}（共 {len(sales_dates)} 天）"
            if len(sales_dates) > 3
            else "、".join(sales_dates)
        )
        note = f"未接入售后/退货表（{span_sales}），销退与净销待核"
        return _store_and_return({
            "complete": False,
            "status": "unverified",
            "missing_dates": sales_dates,
            "covered_dates": [],
            "reasons": [
                "期间存在已确认销售日但 sync_batch_coverage 无退货覆盖证明，不可视为零退货"
            ],
            "note": note,
        })
    if tenant_tracks_sales_lines:
        sales_complete_dates = {
            str(r.business_date) for r in sales_coverage if str(r.status) == "complete"
        }
        sales_incomplete_dates = sorted(
            {str(r.business_date) for r in sales_coverage if str(r.status) != "complete"}
            | {d for d in sales_dates if d not in sales_complete_dates}
        )
    else:
        sales_incomplete_dates = []
    covered_dates_all = {str(r["bdate"]) for r in rows}
    unverified_sales_dates = [d for d in sales_dates if d not in covered_dates_all]
    missing_set = {str(r["bdate"]) for r in rows if str(r["status"]) != "complete"}
    missing_set.update(pending_ret_dates)
    missing_set.update(unverified_sales_dates)
    missing_set.update(sales_incomplete_dates)
    covered_dates = sorted(
        str(r["bdate"])
        for r in rows
        if str(r["status"]) == "complete" and str(r["bdate"]) not in missing_set
    )
    missing_dates = sorted(missing_set)
    reasons = [
        str(r["reason"])
        for r in rows
        if str(r["status"]) != "complete" and str(r["reason"] or "").strip()
    ]
    if sales_incomplete_dates:
        reasons.append("存在销售明细未完整核实入账日（部分/待核或隔离拒收）")
    if unverified_sales_dates:
        reasons.append("部分已确认销售日缺少售后/退货覆盖校验记录")
    if pending_ret_dates and not any("退单" in rs or "待核" in rs for rs in reasons):
        reasons.append("存在状态或金额性质待核的退单记录")
    if missing_dates:
        status = (
            "partial"
            if covered_dates
            else ("unverified" if (not rows and unverified_sales_dates) else "missing")
        )
        span_miss = (
            f"{missing_dates[0]}~{missing_dates[-1]}（共 {len(missing_dates)} 天）"
            if len(missing_dates) > 3
            else ", ".join(missing_dates)
        )
        reason_tail = f"（{reasons[0]}）" if reasons else ""
        note = f"缺少完整销售/售后覆盖（{span_miss}），指标待核{reason_tail}"
        return _store_and_return({
            "complete": False,
            "status": status,
            "sales_missing": bool(sales_incomplete_dates),
            "missing_dates": missing_dates,
            "covered_dates": covered_dates,
            "reasons": reasons,
            "note": note,
        })
    return _store_and_return({
        "complete": True,
        "status": "complete",
        "missing_dates": [],
        "covered_dates": covered_dates,
        # 正式月结的自然日要求独立于既有经营归因的交易日可比口径。
        "comparable": (
            days > 0 and sales_complete and len(covered_dates) == days
            if require_calendar else
            (sales_complete if tenant_tracks_sales_lines else len(sales_dates) == days)
        ),
        "reasons": [],
        "note": "",
    })


def net_sales_by_customer(
    session: Session, tenant: str, start: str, end: str,
    *, customer_roles: tuple[str, ...] | None = None,
    cutoff_at: str | None = None,
) -> dict[str, int]:
    """按履约门店归集，按开票客户角色筛选。所有出口共用同一组期间流水。"""
    ro_key = session.info.get("_smb_ro_cache_key")
    cache_bucket: dict[Any, dict[str, int]] | None = None
    cache_k: Any = None
    if ro_key is not None:
        cache_bucket = session.info.setdefault("_smb_ro_net_sales_cust", {})
        cache_k = (
            ro_key,
            tenant,
            str(start),
            str(end),
            tuple(customer_roles) if customer_roles is not None else None,
            cutoff_at,
        )
        if cache_k in cache_bucket:
            return dict(cache_bucket[cache_k])

    if (
        customer_roles is None
        and cutoff_at is None
        and can_use_daily_rollup(
            session, tenant, include_cost=False, has_product_filter=False
        )
    ):
        rows = session.execute(
            text(
                """
                SELECT area.name, SUM(ru.net_sales_dec)
                FROM rpt_daily_store_sales ru
                JOIN std_customers area ON area.customer_id = ru.customer_id
                WHERE ru.tenant_id = :t
                  AND ru.business_date >= CAST(:start AS date)
                  AND ru.business_date < CAST(:end AS date)
                  AND ru.has_non_gift_line
                GROUP BY area.customer_id, area.name
                ORDER BY area.customer_id
                """
            ),
            {"t": tenant, "start": start, "end": end},
        )
    else:
        rows = session.execute(text("""
        SELECT area.name, SUM(m.amount)
        FROM (
            SELECT COALESCE(o.delivery_store_id,o.billing_customer_id) AS area_id,
                   o.billing_customer_id AS customer_id,
                   (CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
                     * l.trade_qty * l.trade_unit_price_cents AS amount
            FROM std_sales_orders o JOIN std_sales_order_lines l USING(order_id)
            WHERE o.tenant_id=:t AND o.business_date>=:start AND o.business_date<:end
              AND o.order_status IN ('confirmed', 'header_only')
              AND NOT l.is_free_gift
              AND (CAST(:cutoff AS timestamptz) IS NULL
                   OR o.posted_at <= CAST(:cutoff AS timestamptz))
            UNION ALL
            SELECT r.customer_id AS area_id,
                   COALESCE(store_c.billing_customer_id, r.customer_id) AS customer_id,
                   (CASE WHEN r.is_reversal THEN 1 ELSE -1 END)
                     * l.trade_qty * l.trade_unit_price_cents AS amount
            FROM std_returns r
            JOIN std_return_lines l USING(return_id)
            LEFT JOIN std_customers store_c
              ON store_c.customer_id = r.customer_id AND store_c.tenant_id = r.tenant_id
            WHERE r.tenant_id=:t AND r.business_date>=:start AND r.business_date<:end
              AND r.return_status = 'confirmed'
              AND NOT l.is_free_gift
              AND (CAST(:cutoff AS timestamptz) IS NULL
                   OR r.posted_at <= CAST(:cutoff AS timestamptz))
            UNION ALL
            SELECT r.customer_id AS area_id,
                   COALESCE(store_c.billing_customer_id, r.customer_id) AS customer_id,
                   (CASE WHEN r.is_reversal THEN 1 ELSE -1 END)
                     * r.header_return_amount_cents AS amount
            FROM std_returns r
            LEFT JOIN std_customers store_c
              ON store_c.customer_id = r.customer_id AND store_c.tenant_id = r.tenant_id
            WHERE r.tenant_id=:t AND r.business_date>=:start AND r.business_date<:end
              AND r.return_status = 'confirmed'
              AND r.header_return_amount_cents IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM std_return_lines rl WHERE rl.return_id = r.return_id)
              AND (CAST(:cutoff AS timestamptz) IS NULL
                   OR r.posted_at <= CAST(:cutoff AS timestamptz))
        ) m JOIN std_customers area ON area.customer_id=m.area_id
            LEFT JOIN std_customers bill ON bill.customer_id=m.customer_id
        WHERE CAST(:roles AS text[]) IS NULL OR bill.customer_role=ANY(CAST(:roles AS text[]))
        GROUP BY area.customer_id, area.name ORDER BY area.customer_id
    """), {"t": tenant, "start": start, "end": end,
           "roles": list(customer_roles) if customer_roles is not None else None,
           "cutoff": cutoff_at})
    # 拆零销售可能产生不足一分的金额。按稳定顺序累计取整，门店合计等于期间取整额。
    result = {}
    running = CumulativeCents()
    for area, amount in rows:
        result[area] = running.add(amount)
    if cache_bucket is not None and cache_k is not None:
        cache_bucket[cache_k] = dict(result)
    return result


def net_sales_cents(
    session: Session, tenant: str, period_start: str, period_end: str,
    *, customer_roles: tuple[str, ...] | None = None,
    cutoff_at: str | None = None,
) -> int:
    return sum(net_sales_by_customer(session, tenant, period_start, period_end,
                                     customer_roles=customer_roles,
                                     cutoff_at=cutoff_at).values())


def gross_profit_one_cents(
    session: Session, tenant: str, period_start: str, period_end: str,
    *, cutoff_at: str | None = None,
) -> tuple[int, int, int]:
    """返回 (毛利一, 缺成本行数, 缺成本净收入)。

    全站统一口径：
    - 净销 = 销售净额 - 已确认退货净额（赠品收入计 0，红冲反向）；
    - 成本 = 销售净成本 - 退货冲回成本 + 赠品净成本；
    - 销售只取单据行成本，退货只取关联原单行成本，数量非零且无有效成本时单列；
    - 缺成本行（含无明细单头退货与缺成本赠品）不计毛利，单列披露缺成本净收入。
    """
    over_sql = over_returned_source_lines_sql(pe_param=":pe", cutoff_param=":cutoff")
    row = session.execute(
        text(
            f"""
WITH over_ret_lines AS MATERIALIZED {over_sql},
gp_rows AS (
    SELECT
        (CASE WHEN o.is_reversal THEN -1 ELSE 1 END) AS sgn,
        (CASE WHEN COALESCE(l.is_free_gift, FALSE) THEN 0
              ELSE l.trade_qty * l.trade_unit_price_cents END) AS rev_unit,
        CASE
            WHEN l.line_id IN (SELECT source_line_id FROM over_ret_lines) THEN NULL
            WHEN l.cost_state IN ('suspicious_placeholder', 'missing') THEN NULL
            WHEN l.cost_state IN ('known_sub_cent', 'confirmed_zero') THEN 0
            WHEN NULLIF(l.cost_amount_cents, 0) IS NOT NULL AND l.base_qty > 0
            THEN ROUND(l.cost_amount_cents::numeric, 6)
            WHEN NULLIF(l.unit_cost_cents, 0) > 0
            THEN ROUND(l.base_qty * l.unit_cost_cents::numeric, 6)
            ELSE NULL
        END AS eff_line_cost
    FROM {COSTED_SALES_LINES_SQL} l
    JOIN std_sales_orders o ON o.order_id = l.order_id
    WHERE o.tenant_id = :t AND o.business_date >= :ps AND o.business_date < :pe
      AND o.order_status IN ('confirmed', 'header_only')
      AND (CAST(:cutoff AS timestamptz) IS NULL OR o.posted_at <= CAST(:cutoff AS timestamptz))
    UNION ALL
    SELECT
        (CASE WHEN r.is_reversal THEN 1 ELSE -1 END) AS sgn,
        (CASE WHEN COALESCE(rl.is_free_gift, FALSE) THEN 0
              ELSE rl.trade_qty * rl.trade_unit_price_cents END) AS rev_unit,
        CASE
            WHEN rl.base_qty = 0 AND rl.trade_qty = 0 THEN 0
            WHEN rl.source_line_id IN (SELECT source_line_id FROM over_ret_lines) THEN NULL
            WHEN NULLIF(sol.cost_amount_cents, 0) IS NOT NULL AND sol.base_qty > 0
            THEN ROUND((rl.base_qty * sol.cost_amount_cents::numeric) / sol.base_qty, 6)
            WHEN NULLIF(sol.unit_cost_cents, 0) > 0
            THEN ROUND(rl.base_qty * sol.unit_cost_cents::numeric, 6)
            ELSE NULL
        END AS eff_line_cost
    FROM std_return_lines rl
    JOIN std_returns r ON r.return_id = rl.return_id
    LEFT JOIN {COSTED_SALES_LINES_SQL} sol
      ON sol.line_id = rl.source_line_id AND sol.tenant_id = r.tenant_id
    WHERE r.tenant_id = :t AND r.business_date >= :ps AND r.business_date < :pe
      AND r.return_status = 'confirmed'
      AND (CAST(:cutoff AS timestamptz) IS NULL OR r.posted_at <= CAST(:cutoff AS timestamptz))
    UNION ALL
    SELECT
        (CASE WHEN r.is_reversal THEN 1 ELSE -1 END) AS sgn,
        r.header_return_amount_cents AS rev_unit,
        CAST(NULL AS numeric) AS eff_line_cost
    FROM std_returns r
    WHERE r.tenant_id = :t AND r.business_date >= :ps AND r.business_date < :pe
      AND r.return_status = 'confirmed'
      AND r.header_return_amount_cents IS NOT NULL
      AND NOT EXISTS (SELECT 1 FROM std_return_lines rl WHERE rl.return_id = r.return_id)
      AND (CAST(:cutoff AS timestamptz) IS NULL OR r.posted_at <= CAST(:cutoff AS timestamptz))
)
SELECT
  COALESCE(SUM(
    CASE WHEN eff_line_cost IS NULL THEN 0
         ELSE sgn * (rev_unit - eff_line_cost) END
  ), 0) AS gp1_dec,
  COALESCE(SUM(CASE WHEN eff_line_cost IS NULL THEN 1 ELSE 0 END), 0) AS miss_cnt,
  COALESCE(SUM(
    CASE WHEN eff_line_cost IS NULL THEN sgn * rev_unit ELSE 0 END
  ), 0) AS miss_rev_dec
FROM gp_rows
"""
        ),
        {"t": tenant, "ps": period_start, "pe": period_end, "cutoff": cutoff_at},
    ).one()
    gp1 = int(Decimal(str(row[0] or 0)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    miss_cnt = int(row[1] or 0)
    miss_rev = int(Decimal(str(row[2] or 0)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return gp1, miss_cnt, miss_rev


def gross_profit_one_coverage_counts(
    session: Session,
    tenant: str,
    period_start: str,
    period_end: str,
    *,
    cutoff_at: str | None = None,
) -> tuple[int, int]:
    """返回 (已核成本明细行数, 缺成本明细行数)，供结账冻结识别全量缺成本。"""
    over_sql = over_returned_source_lines_sql(pe_param=":pe", cutoff_param=":cutoff")
    row = session.execute(
        text(
            f"""
WITH over_ret_lines AS MATERIALIZED {over_sql},
gp_rows AS (
    SELECT CASE WHEN l.line_id NOT IN (SELECT source_line_id FROM over_ret_lines)
                     AND COALESCE(NULLIF(l.cost_amount_cents, 0),
                                  l.base_qty * NULLIF(l.unit_cost_cents, 0)) > 0
                THEN 1 ELSE NULL END AS eff_cost
    FROM {COSTED_SALES_LINES_SQL} l
    JOIN std_sales_orders o ON o.order_id = l.order_id
    WHERE o.tenant_id = :t AND o.business_date >= :ps AND o.business_date < :pe
      AND o.order_status IN ('confirmed', 'header_only')
      AND (CAST(:cutoff AS timestamptz) IS NULL OR o.posted_at <= CAST(:cutoff AS timestamptz))
    UNION ALL
    SELECT CASE WHEN rl.base_qty = 0 AND rl.trade_qty = 0 THEN 0
                WHEN rl.source_line_id NOT IN (SELECT source_line_id FROM over_ret_lines)
                     AND COALESCE(NULLIF(sol.cost_amount_cents, 0),
                                  sol.base_qty * NULLIF(sol.unit_cost_cents, 0)) > 0 THEN 1
                ELSE NULL END AS eff_cost
    FROM std_return_lines rl
    JOIN std_returns r ON r.return_id = rl.return_id
    LEFT JOIN {COSTED_SALES_LINES_SQL} sol
      ON sol.line_id = rl.source_line_id AND sol.tenant_id = r.tenant_id
    WHERE r.tenant_id = :t AND r.business_date >= :ps AND r.business_date < :pe
      AND r.return_status = 'confirmed'
      AND (CAST(:cutoff AS timestamptz) IS NULL OR r.posted_at <= CAST(:cutoff AS timestamptz))
    UNION ALL
    SELECT NULL::integer AS eff_cost
    FROM std_returns r
    WHERE r.tenant_id = :t AND r.business_date >= :ps AND r.business_date < :pe
      AND r.return_status = 'confirmed'
      AND r.header_return_amount_cents IS NOT NULL
      AND NOT EXISTS (SELECT 1 FROM std_return_lines rl WHERE rl.return_id = r.return_id)
      AND (CAST(:cutoff AS timestamptz) IS NULL OR r.posted_at <= CAST(:cutoff AS timestamptz))
)
SELECT COALESCE(SUM(CASE WHEN eff_cost IS NOT NULL THEN 1 ELSE 0 END), 0) AS cov_cnt,
       COALESCE(SUM(CASE WHEN eff_cost IS NULL THEN 1 ELSE 0 END), 0) AS miss_cnt
FROM gp_rows
"""
        ),
        {"t": tenant, "ps": period_start, "pe": period_end, "cutoff": cutoff_at},
    ).one()
    return int(row[0] or 0), int(row[1] or 0)


def ar_balance_cents(
    session: Session, tenant: str, as_of: str | None = None
) -> tuple[int | None, str | None]:
    """返回可核实的全司余额和最近一次快照日，缺少完整证据时金额留空。"""
    from shangmao.reconcile.snapshots import balance_snapshot

    edition = balance_snapshot(session, tenant, as_of)
    return edition.current, str(edition.day) if edition.day else None


def inventory_value_cents(
    session: Session, tenant: str, as_of: str | None = None
) -> tuple[int, int]:
    """返回 (库存金额, 缺成本品项数)。每仓每品只取截至 as_of 的最新一张快照。"""
    row = session.execute(
        text(
            """
WITH latest AS (
    SELECT DISTINCT ON (warehouse_id, product_id)
        warehouse_id, product_id, on_hand,
        book_value_cents, unit_cost_cents, cost_source
    FROM std_inventory_snapshots
    WHERE tenant_id = :t
      AND (CAST(:as_of AS date) IS NULL OR snapshot_date <= CAST(:as_of AS date))
      AND (retired_on IS NULL OR retired_on > CAST(:as_of AS date))
    ORDER BY warehouse_id, product_id, snapshot_date DESC, snapshot_id DESC
)
SELECT CAST(ROUND(COALESCE(SUM(
           CASE
               WHEN l.cost_source IN ('missing', 'conflict') THEN 0
               WHEN l.book_value_cents IS NOT NULL
                AND (l.book_value_cents > 0 OR l.on_hand = 0
                     OR (l.on_hand < 0 AND l.book_value_cents < 0))
               THEN l.book_value_cents::numeric
               WHEN NULLIF(l.unit_cost_cents, 0) > 0 THEN l.on_hand * l.unit_cost_cents
               WHEN l.cost_source IS NULL AND NULLIF(p.unit_cost_cents, 0) > 0
               THEN l.on_hand * p.unit_cost_cents
               ELSE 0
           END
       ), 0)) AS BIGINT),
       COALESCE(SUM(CASE WHEN l.on_hand <> 0 AND (
           l.cost_source IN ('missing', 'conflict', 'partial_lots_sum')
           OR ((l.book_value_cents IS NULL
                OR (l.book_value_cents <= 0
                    AND NOT (l.on_hand < 0 AND l.book_value_cents < 0)))
               AND NULLIF(l.unit_cost_cents, 0) IS NULL
               AND (l.cost_source IS NOT NULL OR NULLIF(p.unit_cost_cents, 0) IS NULL))
       ) THEN 1 ELSE 0 END), 0)
FROM latest l
JOIN std_products p ON p.product_id = l.product_id
"""
        ),
        {"t": tenant, "as_of": as_of},
    ).one()
    return int(row[0] or 0), int(row[1] or 0)
