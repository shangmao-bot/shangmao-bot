"""驾驶舱工作台 L2/L3 四大进阶视角确定性查询（WO-28B）。

包含：
- finance：损益瀑布桥、毛利一/二、冻结差异披露、应收核销与结算到账（仅 boss/finance/admin）
- procurement：L1 库存健康 + L2 采购单据（ops 剥离单价与估值金额，sales 403）
- fulfillment：订/发/签/净发四段漏斗、唯一载体链路、盘点应存差异与库存移动（staff 403 sales）
- expenses-roi：费用结构、厂家返利台账、未分配公司级费用与三单对账（仅 boss/finance/admin）
"""

from __future__ import annotations

import copy
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.cockpit_auth import SCM_COST_ROLES, STAFF_ROLE_SET, ViewerContext
from shangmao.api.cockpit_queries import (
    _STORE_LATEST_ROUTE_CTE,
    CockpitFilters,
    _compute_period_summary,
    _dim_filter_join_and_where,
    _disclosure_out,
    _filtered_sales_base_sql,
    _l1_ready,
    _meta,
    compute_period_gp2_components,
    has_scope_filters,
    is_whole_calendar_months,
    make_detail_issuer_url,
    round_cents_decimal,
    safe_ratio_pct,
    table_has_rows,
)
from shangmao.api.cockpit_schemas import AvailabilityBlock, TabEnvelope
from shangmao.auth.viewer import (
    ROLE_FORBIDDEN_KEY_FRAGMENTS,
    SENSITIVE_SALES_KEY_FRAGMENTS,
    contains_sensitive_keys,
)
from shangmao.finance.working_capital import query_working_capital_report
from shangmao.ontology.concepts import (
    _same_session_disclosure,
    dead_lot_applies_as_of,
    stock_health_alerts,
)
from shangmao.ontology.primitives import (
    _dim_target_type,
    customer_dim_join_sql,
    run_primitive,
)
from shangmao.reconcile.business_facts import (
    count_differences,
    return_receipt_summary,
    settlement_evidence,
)
from shangmao.reconcile.metrics import (
    fee_fetch_failed_for_period,
    return_coverage_for_period,
)
from shangmao.reconcile.snapshots import inventory_rows_sql


def _settlement_rows_with_links(
    session: Session, viewer: ViewerContext, filters: CockpitFilters
) -> list[dict[str, Any]]:
    records = settlement_evidence(session, "", period=(filters.period_start, filters.period_end))
    out: list[dict[str, Any]] = []
    for r in records:
        doc_no = str(r["doc_no"])
        sources = [str(x) for x in (r.get("sources") or []) if x]
        fee_docs = [str(x) for x in (r.get("fee_docs") or []) if x]
        bank_docs = [str(x) for x in (r.get("bank_docs") or []) if x]
        out.append(
            {
                "doc_no": doc_no,
                "detail_url": make_detail_issuer_url(f"evidence:{doc_no}", is_demo=viewer.is_demo),
                "counterparty": str(r["counterparty"]),
                "settled_cents": int(r["settled"] or 0),
                "fees_cents": int(r["fees"] or 0),
                "bank_cents": int(r["bank"]) if r.get("bank") is not None else None,
                "bank_status": "已到账" if r.get("bank") is not None else "到账待核",
                "sources": [
                    {
                        "doc_no": sdoc,
                        "detail_url": make_detail_issuer_url(
                            f"evidence:{sdoc}", is_demo=viewer.is_demo
                        ),
                    }
                    for sdoc in sources
                ],
                "fee_docs": [
                    {
                        "doc_no": fdoc,
                        "detail_url": make_detail_issuer_url(
                            f"evidence:{fdoc}", is_demo=viewer.is_demo
                        ),
                    }
                    for fdoc in fee_docs
                ],
                "bank_docs": [
                    {
                        "doc_no": bdoc,
                        "detail_url": make_detail_issuer_url(
                            f"evidence:{bdoc}", is_demo=viewer.is_demo
                        ),
                    }
                    for bdoc in bank_docs
                ],
            }
        )
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Tab 6: Finance (财务：毛利与应收)
# ─────────────────────────────────────────────────────────────────────────────


def query_finance(session: Session, viewer: ViewerContext, filters: CockpitFilters) -> TabEnvelope:
    from shangmao.api.cockpit_queries import _has_orders_without_lines

    l1_ok, missing = _l1_ready(session, viewer)
    disc = _same_session_disclosure(
        session,
        viewer.tenant_id,
        caliber_note=(
            f"财务损益与应收台账（期间 {filters.period_label}；"
            "毛利二 = 毛利一 + 确认补偿 − 实际垫付，已冲减成本返利只披露防重计）"
        ),
        dim_key=filters.dim_key,
    )
    orders_without_lines = (not l1_ok) and _has_orders_without_lines(session, viewer)
    has_ar_pre = table_has_rows(session, viewer, "std_ar_snapshots")
    has_ap_pre = table_has_rows(session, viewer, "std_ap_snapshots")
    financial_only = (not l1_ok) and (not orders_without_lines) and (has_ar_pre or has_ap_pre)
    if not l1_ok and not orders_without_lines and not financial_only:
        return TabEnvelope(
            tab="finance",
            meta=_meta(viewer, filters),
            availability=AvailabilityBlock(
                status="locked",
                missing_tables=missing,
                unlock_hint="请先导入 L1 基础销售与客户表，或先导入应收/应付账款快照表解锁财务视角",
            ),
            data={},
            disclosure=_disclosure_out(disc, viewer),
        )

    if orders_without_lines or financial_only:
        summary: dict[str, Any] = {
            "gross_sales_cents": None,
            "returns_cents": None,
            "net_sales_cents": None,
            "return_rate_pct": None,
            "return_coverage_status": "pending",
            "return_coverage_missing_dates": [],
            "gross_profit_one_cents": None,
            "gross_margin_one_pct": None,
            "covered_cost_rows": 0,
            "total_cost_rows": 0,
            "cost_coverage_status": "none",
            "missing_cost_rows": 0,
            "missing_sale_cost_rows": 0,
            "missing_cost_revenue_cents": 0,
            "covered_sales_cents": 0,
            "confirmed_cost_cents": 0,
            "gp1_rounding_diff_cents": 0,
            "return_reversal_status": "unverified_returns",
            "covered_return_rows": 0,
            "unreversed_return_rows": 0,
            "unreversed_return_cents": 0,
        }
        gross_sales_opt: int | None = None
    else:
        summary = _compute_period_summary(session, viewer, filters)
        gross_sales_opt = summary["gross_sales_cents"]
    returns_opt: int | None = summary["returns_cents"]
    net_sales_opt: int | None = summary["net_sales_cents"]
    gp1_opt: int | None = summary.get("gross_profit_one_cents")
    cov_cost_rows = int(summary.get("covered_cost_rows", 0))
    tot_cost_rows = int(summary.get("total_cost_rows", 0))
    cost_cov_status = str(summary.get("cost_coverage_status") or "none")
    miss_cost_rows = int(summary.get("missing_cost_rows", 0))
    miss_sale_rows = int(summary.get("missing_sale_cost_rows", 0))
    miss_cost_rev = int(summary.get("missing_cost_revenue_cents", 0))
    covered_sales = int(summary.get("covered_sales_cents", 0))
    confirmed_cost = int(summary.get("confirmed_cost_cents", 0))
    gp1_rounding_diff = int(summary.get("gp1_rounding_diff_cents", 0))
    ret_rev_status = str(summary.get("return_reversal_status") or "no_returns")
    cov_ret_rows = int(summary.get("covered_return_rows", 0))
    unrev_ret_rows = int(summary.get("unreversed_return_rows", 0))
    unrev_ret_cents = int(summary.get("unreversed_return_cents", 0))

    has_ledger = table_has_rows(session, viewer, "fin_fee_ledger")
    has_ar = has_ar_pre
    has_ap = has_ap_pre
    has_payments = table_has_rows(session, viewer, "std_payments")
    has_settle = table_has_rows(session, viewer, "std_settlements")
    has_fee = table_has_rows(session, viewer, "std_fee_items")
    gp2_applicable = (
        (not orders_without_lines)
        and (not financial_only)
        and (not has_scope_filters(filters))
        and is_whole_calendar_months(filters.period_start, filters.period_end, filters.as_of_date)
        and (gp1_opt is not None)
    )

    comp_cents = 0
    adv_cents = 0
    gp2: int | None = gp1_opt
    offset_cents = 0
    if has_ledger and gp2_applicable and gp1_opt is not None:
        comp_cents, adv_cents, gp2, offset_cents = compute_period_gp2_components(
            session, viewer.tenant_id, filters.period_start, filters.as_of_date, gp1_opt
        )

    wc_report = query_working_capital_report(
        session, viewer.tenant_id, filters.as_of_date, role=viewer.role
    )
    wc_scope_note = ""
    if has_scope_filters(filters):
        wc_scope_note = (
            "当前存在局部筛选条件；经营资金占用、应收账龄与应付到期为公司级全盘台账，"
            "未按当前商品/品类/仓库/门店/片区筛选拆分。"
        )
        wc_report = {
            **wc_report,
            "scope_applied": False,
            "scope_note": wc_scope_note,
            "disclosures": [wc_scope_note, *list(wc_report.get("disclosures") or [])],
        }
    else:
        wc_report = {**wc_report, "scope_applied": True, "scope_note": ""}
    ar_edition = wc_report["ar_aging"]
    ar_cents: int | None = ar_edition["ar_current_cents"]
    ar_date: str | None = ar_edition["snapshot_date"]

    # 损益瀑布桥（严格按实算 SQL 汇总拆桶，并保持累计桥连贯；全缺成本或退货缺覆盖时不画假 0.00 柱）
    waterfall: list[dict[str, Any]] = [
        (
            {"label": "毛销售额", "value": gross_sales_opt, "total": True}
            if gross_sales_opt is not None
            else {"label": "毛销售额(待核)", "value": None, "total": True, "pending": True}
        ),
        (
            {"label": "销退扣减", "value": -returns_opt, "total": False}
            if returns_opt is not None
            else {"label": "销退扣减(待核)", "value": None, "total": False, "pending": True}
        ),
        (
            {"label": "净销售额", "value": net_sales_opt, "total": True}
            if net_sales_opt is not None
            else {"label": "净销售额(待核)", "value": None, "total": True, "pending": True}
        ),
    ]
    if gp1_opt is None:
        waterfall.append({"label": "毛利一(待核)", "value": None, "total": True, "pending": True})
    else:
        waterfall.extend(
            [
                {"label": "缺成本销售收入剔除", "value": -miss_cost_rev, "total": False},
                {"label": "已核成本销售收入", "value": covered_sales, "total": True},
                {"label": "已核销售成本", "value": -confirmed_cost, "total": False},
                *(
                    [{"label": "四舍五入尾差披露", "value": -gp1_rounding_diff, "total": False}]
                    if gp1_rounding_diff != 0
                    else []
                ),
                {"label": "毛利一(已核)", "value": gp1_opt, "total": True},
            ]
        )
        if has_ledger and gp2_applicable:
            waterfall.extend(
                [
                    {"label": "确认补偿", "value": comp_cents, "total": False},
                    {"label": "实际垫付", "value": -adv_cents, "total": False},
                    {"label": "净额毛利二", "value": gp2, "total": True},
                ]
            )

    fee_mix: list[dict[str, Any]] = []
    fee_mix_scope_note = ""
    if has_fee and fee_fetch_failed_for_period(
        session, viewer.tenant_id, filters.period_start, filters.period_end
    ):
        fee_mix_scope_note = "期间费用抓取失败，费用结构待核"
    elif has_fee and gp2_applicable:
        fm_raw = (
            session.execute(
                text(
                    "SELECT charge_type, CAST(COALESCE(SUM(amount_cents), 0) AS BIGINT) AS amt"
                    " FROM v_link_fee_attribution"
                    " WHERE tenant_id = :t AND business_date >= :ps AND business_date < :pe"
                    " GROUP BY charge_type ORDER BY amt DESC"
                ),
                {"t": viewer.tenant_id, "ps": filters.period_start, "pe": filters.period_end},
            )
            .mappings()
            .all()
        )
        fee_mix = [{"label": str(mr["charge_type"]), "value": int(mr["amt"] or 0)} for mr in fm_raw]
    elif has_fee and not gp2_applicable:
        fee_mix_scope_note = (
            "当前尚无已确认销售明细，费用台账暂不拆算"
            if orders_without_lines
            else "当前为非整月或局部筛选，全公司费用台账不拆算至局部"
        )

    # 维度/线路毛利表（优先本体维度绑定，缺绑定且视角为线路时只读降级为销售单自带区域/线路）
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
    dim_gp_rows: list[dict[str, Any]] = []
    dim_margin_mode = "none"
    if has_dim:
        dim_margin_mode = "dimension"
        gp_prim = run_primitive(
            session,
            viewer.tenant_id,
            "gross_profit_one_cents",
            period=(filters.period_start, filters.period_end),
            group_by_dim=eff_dim,
            filter_dim_node=filters.dim_node,
            entity_filter=filters.sku,
            dimension_as_of=filters.dimension_as_of,
            as_of_date=filters.as_of_date,
        )
        ns_prim = run_primitive(
            session,
            viewer.tenant_id,
            "net_sales_cents",
            period=(filters.period_start, filters.period_end),
            group_by_dim=eff_dim,
            filter_dim_node=filters.dim_node,
            entity_filter=filters.sku,
            dimension_as_of=filters.dimension_as_of,
            as_of_date=filters.as_of_date,
        )
        ns_map: dict[str, int | None] = {
            str(r["node_code"]): (int(r["value"]) if r["value"] is not None else None)
            for r in ns_prim.rows
        }
        for r in gp_prim.rows:
            nc = str(r["node_code"])
            ns_v = ns_map.get(nc)
            m_rev = int(r["missing_cost_revenue_cents"])
            cov_rev = int(r.get("covered_cost_revenue_cents") or 0)
            gp_val = int(r["value"]) if r["value"] is not None else None
            dim_gp_rows.append(
                {
                    "node_code": nc,
                    "node_name": str(r["node_name"]),
                    "net_sales_cents": ns_v,
                    "gross_profit_one_cents": gp_val,
                    "gross_margin_one_pct": (
                        safe_ratio_pct(gp_val, cov_rev)
                        if (gp_val is not None and cov_rev > 0)
                        else None
                    ),
                    "covered_cost_rows": int(r.get("covered_cost_rows") or 0),
                    "missing_cost_rows": int(r["missing_cost_rows"]),
                    "missing_cost_revenue_cents": m_rev,
                }
            )
    elif eff_dim == "route" and not orders_without_lines:
        ret_complete = summary.get("return_coverage_status") == "complete"
        cte_f, params_f = _filtered_sales_base_sql(
            viewer, filters, include_cost=True, session=session
        )
        ord_route_rows = (
            session.execute(
                text(
                    f"""
                {cte_f},
                {_STORE_LATEST_ROUTE_CTE},
                fl_fin_agg AS MATERIALIZED (
                    SELECT fl.store_id,
                           fl.route_name,
                           SUM(fl.net_amount) AS net_dec,
                           CAST(COALESCE(ROUND(SUM(
                               CASE WHEN fl.kind IN ('sale', 'return', 'gift_sale', 'gift_return')
                                     AND fl.missing_cost_flag = 0
                                    THEN fl.net_amount - fl.cost_amount ELSE 0 END
                           )), 0) AS BIGINT) AS gp1_cents,
                           CAST(COALESCE(ROUND(SUM(
                               CASE WHEN fl.kind IN ('sale', 'return', 'gift_sale', 'gift_return')
                                     AND fl.missing_cost_flag = 0
                                    THEN fl.net_amount ELSE 0 END
                           )), 0) AS BIGINT) AS cov_rev_cents,
                           COALESCE(SUM(
                               CASE WHEN fl.kind IN ('sale', 'return', 'gift_sale', 'gift_return')
                                     AND fl.missing_cost_flag = 0
                                    THEN 1 ELSE 0 END
                           ), 0) AS cov_rows,
                           COALESCE(SUM(
                               CASE WHEN fl.kind IN ('sale', 'return', 'return_header',
                                                     'gift_sale', 'gift_return')
                                    THEN fl.missing_cost_flag ELSE 0 END
                           ), 0) AS miss_rows,
                           CAST(COALESCE(ROUND(SUM(
                               CASE WHEN fl.kind IN ('sale', 'return', 'return_header',
                                                     'gift_sale', 'gift_return')
                                     AND fl.missing_cost_flag = 1
                                    THEN fl.net_amount ELSE 0 END
                           )), 0) AS BIGINT) AS miss_rev_cents
                    FROM filtered_lines fl
                    GROUP BY fl.store_id, fl.route_name
                )
                SELECT COALESCE(
                           a.route_name,
                           sr.route_name,
                           '未填区域'
                       ) AS route_label,
                       SUM(a.net_dec) AS net_dec,
                       CAST(SUM(a.gp1_cents) AS BIGINT) AS gp1_cents,
                       CAST(SUM(a.cov_rev_cents) AS BIGINT) AS cov_rev_cents,
                       SUM(a.cov_rows) AS cov_rows,
                       SUM(a.miss_rows) AS miss_rows,
                       CAST(SUM(a.miss_rev_cents) AS BIGINT) AS miss_rev_cents
                FROM fl_fin_agg a
                LEFT JOIN store_latest_route sr
                  ON a.route_name IS NULL AND sr.store_id = a.store_id
                GROUP BY route_label
                ORDER BY net_dec DESC
                """
                ),
                params_f,
            )
            .mappings()
            .all()
        )
        if any(str(rr["route_label"]) != "未填区域" for rr in ord_route_rows):
            dim_margin_mode = "order_route"
            for rr in ord_route_rows:
                ns_v = (
                    round_cents_decimal(Decimal(str(rr["net_dec"] or 0))) if ret_complete else None
                )
                cov_r = int(rr["cov_rows"] or 0)
                miss_r = int(rr["miss_rows"] or 0)
                gp_val = (
                    None
                    if (not ret_complete or (miss_r > 0 and cov_r == 0))
                    else int(rr["gp1_cents"] or 0)
                )
                cov_rev = int(rr["cov_rev_cents"] or 0)
                dim_gp_rows.append(
                    {
                        "node_code": str(rr["route_label"]),
                        "node_name": str(rr["route_label"]),
                        "net_sales_cents": ns_v,
                        "gross_profit_one_cents": gp_val,
                        "gross_margin_one_pct": (
                            safe_ratio_pct(gp_val, cov_rev)
                            if (gp_val is not None and cov_rev > 0)
                            else None
                        ),
                        "covered_cost_rows": cov_r,
                        "missing_cost_rows": miss_r,
                        "missing_cost_revenue_cents": int(rr["miss_rev_cents"] or 0),
                    }
                )

    # 冻结快照与跨月反过账差异披露（全量缺成本时展示待核，绝不把 0 渲染成真实毛利 0）
    frozen_rows = []
    for fr in (
        session.execute(
            text(
                "SELECT metric_name, period, value_cents, cost_coverage,"
                "       cutoff_at::text, frozen_at::text"
                " FROM metric_frozen_snapshots WHERE tenant_id = :t"
                " ORDER BY period DESC, metric_name LIMIT 20"
            ),
            {"t": viewer.tenant_id},
        )
        .mappings()
        .all()
    ):
        cov = fr["cost_coverage"] if isinstance(fr["cost_coverage"], dict) else {}
        miss_l = int(cov.get("missing_cost_lines") or 0)
        cov_l = cov.get("covered_cost_lines")
        all_missing = bool(cov.get("all_cost_missing")) or (
            str(fr["metric_name"]) == "gross_profit_one"
            and int(fr["value_cents"]) == 0
            and miss_l > 0
            and (cov_l is not None and int(cov_l) == 0)
        )
        frozen_rows.append(
            {
                "metric_name": str(fr["metric_name"]),
                "period": str(fr["period"]),
                "value_cents": None if all_missing else int(fr["value_cents"]),
                "status_note": "待核（全量缺成本）" if all_missing else None,
                "cutoff_at": str(fr["cutoff_at"]),
                "frozen_at": str(fr["frozen_at"]),
            }
        )
    diff_raw = (
        session.execute(
            text(
                "SELECT metric_name, period, old_value_cents, new_value_cents,"
                "       changed_doc_refs, disclosed_at::text"
                " FROM metric_recalc_diffs WHERE tenant_id = :t"
                " ORDER BY disclosed_at DESC LIMIT 20"
            ),
            {"t": viewer.tenant_id},
        )
        .mappings()
        .all()
    )
    diff_rows = []
    for dr in diff_raw:
        refs = [str(x) for x in (dr["changed_doc_refs"] or []) if x]
        diff_rows.append(
            {
                "metric_name": str(dr["metric_name"]),
                "period": str(dr["period"]),
                "old_value_cents": int(dr["old_value_cents"]),
                "new_value_cents": int(dr["new_value_cents"]),
                "delta_cents": int(dr["new_value_cents"]) - int(dr["old_value_cents"]),
                "disclosed_at": str(dr["disclosed_at"]),
                "changed_docs": [
                    {
                        "ref": ref,
                        "doc_no": ref.split(":", 1)[-1],
                        "detail_url": make_detail_issuer_url(
                            ref if ":" in ref else f"evidence:{ref}", is_demo=viewer.is_demo
                        ),
                    }
                    for ref in refs
                ],
            }
        )

    # 应收与收款核销
    ar_top: list[dict[str, Any]] = []
    if has_ar and ar_date is not None:
        ar_top = [
            {
                "customer_name": str(r["name"]),
                "snapshot_date": str(r["snapshot_date"]),
                "balance_cents": int(r["balance_cents"]),
            }
            for r in session.execute(
                text(
                    "SELECT c.name, a.snapshot_date::text, a.balance_cents"
                    " FROM std_ar_snapshots a"
                    " JOIN std_customers c ON c.customer_id = a.customer_id"
                    " WHERE a.tenant_id = :t"
                    "   AND a.snapshot_date = CAST(:ar_date AS date)"
                    "   AND (a.retired_on IS NULL OR a.retired_on > CAST(:ar_date AS date))"
                    " ORDER BY a.balance_cents DESC LIMIT 20"
                ),
                {"t": viewer.tenant_id, "ar_date": ar_date},
            )
            .mappings()
            .all()
        ]

    payment_total_cents = 0
    allocated_total_cents: int | None = None
    missing_allocations = 0
    if has_payments:
        pay_row, alloc_row, missing_allocations = session.execute(
            text(
                "SELECT SUM(p.amount_cents), SUM(a.allocated),"
                " COUNT(*) FILTER (WHERE a.allocated IS NULL)"
                " FROM std_payments p LEFT JOIN ("
                " SELECT payment_id, SUM(amount_cents) AS allocated"
                " FROM std_payment_allocations WHERE tenant_id=:t GROUP BY payment_id"
                " ) a ON a.payment_id = p.payment_id"
                " WHERE p.tenant_id = :t AND p.business_date >= :ps AND p.business_date < :pe"
            ),
            {"t": viewer.tenant_id, "ps": filters.period_start, "pe": filters.period_end},
        ).one()
        payment_total_cents = int(pay_row or 0)
        if not missing_allocations and alloc_row is not None:
            allocated_total_cents = int(alloc_row)

    settlements = _settlement_rows_with_links(session, viewer, filters) if has_settle else []
    missing_blocks = []
    if financial_only:
        for m_tbl in missing:
            if m_tbl not in missing_blocks:
                missing_blocks.append(m_tbl)
    if orders_without_lines:
        missing_blocks.append("std_sales_order_lines")
    if not has_ledger:
        missing_blocks.append("fin_fee_ledger")
    if not has_ar:
        missing_blocks.append("std_ar_snapshots")
    if not has_ap:
        missing_blocks.append("std_ap_snapshots")
    if missing_allocations:
        missing_blocks.append("std_payment_allocations")
    if not has_settle:
        missing_blocks.append("std_settlements")

    wc_kpi = wc_report["working_capital"]
    ar_aging_nat = wc_report["ar_aging"].get("natural_aging") or {}
    ap_mat = wc_report["ap_maturity"].get("maturity") or {}

    return TabEnvelope(
        tab="finance",
        meta=_meta(viewer, filters),
        availability=AvailabilityBlock(
            status="ready" if not missing_blocks else "partial",
            missing_tables=missing_blocks,
            unlock_hint=(
                "当前仅导入应收/应付等财务快照表，已开放已核资金与账龄分析，补齐销售表后自动解锁损益毛利"
                if financial_only
                else (
                    "当前订单均处于待核/待财务确认或挂起状态，无已确认销售明细行，销售额与毛利一均保持待核"
                    if orders_without_lines
                    else (
                        f"期间有 {missing_allocations} 张收款单缺少核销明细，核销总额待核"
                        if missing_allocations
                        else ""
                        if not missing_blocks
                        else "部分财务模块尚未接入，已按实际有数区块展示，缺数模块呈待接入状态"
                    )
                )
            ),
        ),
        data={
            "kpi": {
                "gross_sales_cents": gross_sales_opt,
                "returns_cents": returns_opt,
                "net_sales_cents": net_sales_opt,
                "return_rate_pct": summary.get("return_rate_pct"),
                "return_coverage_status": summary.get("return_coverage_status"),
                "return_coverage_missing_dates": summary.get("return_coverage_missing_dates"),
                "gross_profit_one_cents": gp1_opt,
                "gross_margin_one_pct": summary.get("gross_margin_one_pct"),
                "covered_cost_rows": cov_cost_rows,
                "total_cost_rows": tot_cost_rows,
                "cost_coverage_status": cost_cov_status,
                "missing_cost_rows": miss_cost_rows,
                "missing_sale_cost_rows": miss_sale_rows,
                "missing_cost_revenue_cents": miss_cost_rev,
                "covered_sales_cents": covered_sales if gp1_opt is not None else None,
                "confirmed_cost_cents": confirmed_cost if gp1_opt is not None else None,
                "gp1_rounding_diff_cents": gp1_rounding_diff,
                "return_reversal_status": ret_rev_status,
                "covered_return_rows": cov_ret_rows,
                "unreversed_return_rows": unrev_ret_rows,
                "unreversed_return_cents": unrev_ret_cents,
                "gp2_applicable": gp2_applicable,
                "confirmed_comp_cents": comp_cents if (has_ledger and gp2_applicable) else None,
                "advanced_cents": adv_cents if (has_ledger and gp2_applicable) else None,
                "gross_profit_two_cents": gp2 if (has_ledger and gp2_applicable) else None,
                "cost_offset_cents": offset_cents if (has_ledger and gp2_applicable) else None,
                **{k: v for k, v in ar_edition.items() if k.startswith("ar_")},
                "ar_balance_cents": ar_cents,
                "ar_snapshot_date": ar_date,
                "payment_total_cents": payment_total_cents if has_payments else None,
                "allocated_total_cents": allocated_total_cents,
                "working_capital_cents": wc_kpi["working_capital_cents"],
                "working_capital_status": wc_kpi["status"],
                "working_capital_basis": wc_kpi["basis"],
                "payable_total_cents": wc_kpi["payable_total_cents"],
                "prepayment_total_cents": wc_kpi["prepayment_total_cents"],
                "ap_net_balance_cents": wc_kpi["ap_net_balance_cents"],
                "known_inv_plus_ar_subtotal_cents": wc_kpi["known_inv_plus_ar_subtotal_cents"],
                "ar_91_plus_cents": ar_aging_nat.get("bucket_91_plus_cents"),
                "ap_overdue_cents": ap_mat.get("overdue_cents"),
                "ap_due_7d_cents": ap_mat.get("due_7d_cents"),
            },
            "blocks": {
                "fee_ledger_ready": has_ledger,
                "ar_ready": has_ar,
                "ap_ready": has_ap,
                "payments_ready": has_payments,
                "settlements_ready": has_settle,
            },
            "waterfall": waterfall,
            "fee_mix": fee_mix,
            "fee_mix_scope_note": fee_mix_scope_note,
            "dimension_margins": dim_gp_rows,
            "dimension_margin_mode": dim_margin_mode,
            "frozen_snapshots": frozen_rows,
            "recalc_diffs": diff_rows,
            "ar_customers": ar_top,
            "settlements": settlements,
            "working_capital_report": wc_report,
            "working_capital_scope_note": wc_scope_note,
        },
        disclosure=_disclosure_out(disc, viewer),
    )


def _strip_role_forbidden_keys(payload: Any, role: str) -> Any:
    """递归剥离当前岗位禁止出现的敏感键（含 expired_lots_detail 嵌套成本字段）。"""
    fragments = ROLE_FORBIDDEN_KEY_FRAGMENTS.get(role, SENSITIVE_SALES_KEY_FRAGMENTS)
    if not fragments:
        return copy.deepcopy(payload)
    if isinstance(payload, dict):
        return {
            k: _strip_role_forbidden_keys(v, role)
            for k, v in payload.items()
            if not isinstance(k, str) or not any(frag in k.lower() for frag in fragments)
        }
    if isinstance(payload, list):
        return [_strip_role_forbidden_keys(v, role) for v in payload]
    return copy.deepcopy(payload)


# ─────────────────────────────────────────────────────────────────────────────
# Tab 7: Procurement & Stock Health (采购与库存健康)
# ─────────────────────────────────────────────────────────────────────────────


def query_procurement(
    session: Session, viewer: ViewerContext, filters: CockpitFilters
) -> TabEnvelope:
    has_snap = table_has_rows(session, viewer, "std_inventory_snapshots")
    has_po = table_has_rows(session, viewer, "std_purchase_orders")
    can_cost = viewer.role in SCM_COST_ROLES

    disc = _same_session_disclosure(
        session,
        viewer.tenant_id,
        caliber_note=(
            f"采购与库存健康（快照截至 {filters.as_of_date}；"
            "缺货<7天，积压>60天；缺效期依据明确标注待核）"
        ),
        dim_key=filters.dim_key,
    )
    if not has_snap and not has_po:
        return TabEnvelope(
            tab="procurement",
            meta=_meta(viewer, filters),
            availability=AvailabilityBlock(
                status="locked",
                missing_tables=["std_inventory_snapshots", "std_purchase_orders"],
                unlock_hint="请先导入仓品库存快照（std_inventory_snapshots）或采购订单解锁",
            ),
            data={},
            disclosure=_disclosure_out(disc, viewer),
        )

    stock_summary: dict[str, Any] = {}
    stock_items: list[dict[str, Any]] = []
    filtered_items: list[dict[str, Any]] = []
    warehouse_dist: list[dict[str, Any]] = []
    sku_chart_rows: list[dict[str, Any]] = []
    inv_val: int | None = None
    miss_cost_skus: int | None = None
    stock_chart_uses_qty = not can_cost
    has_snap_as_of = False
    latest_snap_date: str | None = None
    scope_snapshot_rows = 0
    win_start_30 = (date.fromisoformat(filters.as_of_date) - timedelta(days=29)).isoformat()
    sales_velocity_available = bool(
        session.scalar(
            text(
                "SELECT 1 FROM sync_batch_coverage"
                " WHERE tenant_id = :t AND domain = 'sales_lines'"
                "   AND status = 'complete'"
                "   AND business_date BETWEEN CAST(:ws AS date) AND CAST(:we AS date)"
                " LIMIT 1"
            ),
            {"t": viewer.tenant_id, "ws": win_start_30, "we": filters.as_of_date},
        )
        or session.scalar(
            text(
                "SELECT 1 FROM std_sales_orders"
                " WHERE tenant_id = :t AND order_status = 'confirmed'"
                "   AND business_date BETWEEN CAST(:ws AS date) AND CAST(:we AS date)"
                " LIMIT 1"
            ),
            {"t": viewer.tenant_id, "ws": win_start_30, "we": filters.as_of_date},
        )
    )

    if has_snap:
        inventory = inventory_rows_sql(
            session, date.fromisoformat(filters.as_of_date), include_cost=can_cost
        )
        raw_latest_snap = session.scalar(
            text(
                "SELECT MAX(snapshot_date)::text FROM std_inventory_snapshots"
                " WHERE tenant_id = :t AND snapshot_date <= CAST(:as_of AS date)"
            ),
            {"t": viewer.tenant_id, "as_of": filters.as_of_date},
        )
        latest_snap_date = str(raw_latest_snap) if raw_latest_snap else None
        has_snap_as_of = latest_snap_date is not None
        if has_snap_as_of:
            scope_snapshot_rows = int(
                session.scalar(
                    text(
                        f"""
                        WITH latest AS ({inventory})
                        SELECT COUNT(*)
                        FROM latest l
                        JOIN std_warehouses w ON w.warehouse_id = l.warehouse_id
                        JOIN std_products p ON p.product_id = l.product_id
                        WHERE (CAST(:wh AS text) IS NULL OR w.name = CAST(:wh AS text))
                          AND (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))
                          AND (CAST(:cat AS text) IS NULL OR p.base_category = CAST(:cat AS text))
                        """
                    ),
                    {
                        "t": viewer.tenant_id,
                        "as_of": filters.as_of_date,
                        "wh": filters.warehouse,
                        "sku": filters.sku,
                        "cat": filters.category,
                    },
                )
                or 0
            )
        sh = stock_health_alerts(session, viewer.tenant_id, filters.as_of_date)
        disc = sh.disclosure
        filtered_items = [
            dict(it)
            for it in sh.items
            if (not filters.warehouse or it["warehouse_name"] == filters.warehouse)
            and (not filters.sku or it["sku"] == filters.sku)
            and (not filters.category or it.get("base_category") == filters.category)
        ]
        if not can_cost:
            filtered_items = [
                _strip_role_forbidden_keys(copy.deepcopy(it), viewer.role) for it in filtered_items
            ]
        # P0-9: 仓库/商品/品类筛选生效时，顶部 KPI 计数严格与下方明细表同口径重算
        if filters.warehouse or filters.sku or filters.category:
            stock_summary = {
                "stockout_risk": sum(
                    1 for x in filtered_items if x.get("stock_status") == "stockout_risk"
                ),
                "overstock_risk": sum(
                    1 for x in filtered_items if x.get("stock_status") == "overstock_risk"
                ),
                "near_expiry": sum(
                    1
                    for x in filtered_items
                    if (
                        x.get("is_near_expiry")
                        if "is_near_expiry" in x
                        else str(x.get("expiry_status") or "").startswith("临期")
                    )
                ),
                "expired_dead_stock": sum(
                    1 for x in filtered_items if x.get("stock_status") == "expired_dead_stock"
                ),
                "healthy": sum(1 for x in filtered_items if x.get("stock_status") == "healthy"),
                "no_sales": sum(1 for x in filtered_items if x.get("stock_status") == "no_sales"),
                "pending_available": sum(
                    1 for x in filtered_items if x.get("stock_status") == "pending_available"
                ),
                "scope_filtered": True,
            }
        else:
            stock_summary = dict(sh.summary)

        for it in filtered_items:
            if not it.get("product_name"):
                it["product_name"] = str(it["sku"])
        # 正常可售周转明细表严格隔离 100% 已过期死货，防止过期账面货污染日常库存阅览
        sellable_items = [
            it for it in filtered_items if it.get("stock_status") != "expired_dead_stock"
        ]
        expired_snapshot_items = [
            it
            for it in filtered_items
            if (
                it.get("stock_status") == "expired_dead_stock"
                or it.get("has_partial_expiry")
                or bool(it.get("unquantified_expired_lots_detail"))
            )
        ]
        if not can_cost:
            sellable_items = [
                _strip_role_forbidden_keys(copy.deepcopy(it), viewer.role) for it in sellable_items
            ]
            expired_snapshot_items = [
                _strip_role_forbidden_keys(copy.deepcopy(it), viewer.role)
                for it in expired_snapshot_items
            ]
        stock_items = sellable_items

        wh_qty: dict[str, float] = {}
        for it in sellable_items:
            if it["available"] is None:
                continue
            wn = str(it["warehouse_name"])
            wh_qty[wn] = wh_qty.get(wn, 0.0) + float(Decimal(str(it["available"])))
        warehouse_dist = [
            {"label": k, "value": round(v, 2)}
            for k, v in sorted(wh_qty.items(), key=lambda kv: kv[1], reverse=True)
        ]

        if can_cost:
            snap_cost_rows = (
                session.execute(
                    text(
                        f"""
                        WITH latest AS ({inventory})
                        SELECT w.name AS warehouse_name,
                               p.sku,
                               l.on_hand,
                               CASE
                                   WHEN l.cost_source IN ('missing', 'conflict') THEN NULL
                                   WHEN l.book_value_cents IS NOT NULL
                                        AND (
                                            l.book_value_cents > 0
                                            OR l.on_hand = 0
                                            OR (l.on_hand < 0 AND l.book_value_cents < 0)
                                        )
                                   THEN l.book_value_cents::numeric
                                   WHEN NULLIF(l.unit_cost_cents, 0) > 0
                                   THEN l.on_hand * l.unit_cost_cents
                                   WHEN l.cost_source IS NULL AND NULLIF(p.unit_cost_cents, 0) > 0
                                   THEN l.on_hand * p.unit_cost_cents
                                   ELSE NULL
                               END AS resolved_val_cents,
                               CASE
                                   WHEN l.cost_source IN ('missing', 'conflict', 'partial_lots_sum')
                                   THEN NULL
                                   WHEN NULLIF(l.unit_cost_cents, 0) > 0
                                   THEN l.unit_cost_cents::numeric
                                   WHEN l.book_value_cents IS NOT NULL
                                        AND (
                                            (l.book_value_cents > 0 AND l.on_hand > 0)
                                            OR (l.book_value_cents < 0 AND l.on_hand < 0)
                                        )
                                   THEN l.book_value_cents::numeric / l.on_hand
                                   WHEN l.cost_source IS NULL AND NULLIF(p.unit_cost_cents, 0) > 0
                                   THEN p.unit_cost_cents::numeric
                                   ELSE NULL
                               END AS resolved_unit_cost_cents,
                               CASE
                                   WHEN l.on_hand <> 0 AND (
                                       l.cost_source IN ('missing', 'conflict', 'partial_lots_sum')
                                       OR ((l.book_value_cents IS NULL
                                            OR (l.book_value_cents <= 0
                                                AND NOT (l.on_hand < 0
                                                         AND l.book_value_cents < 0)))
                                           AND NULLIF(l.unit_cost_cents, 0) IS NULL
                                           AND (l.cost_source IS NOT NULL
                                                OR NULLIF(p.unit_cost_cents, 0) IS NULL))
                                   ) THEN 1 ELSE 0
                               END AS is_missing_cost
                        FROM latest l
                        JOIN std_warehouses w ON w.warehouse_id = l.warehouse_id
                        JOIN std_products p ON p.product_id = l.product_id
                        WHERE w.is_sellable AND w.warehouse_type <> 'damaged'
                          AND (CAST(:wh AS text) IS NULL OR w.name = CAST(:wh AS text))
                          AND (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))
                          AND (CAST(:cat AS text) IS NULL
                               OR p.base_category = CAST(:cat AS text))
                        """
                    ),
                    {
                        "t": viewer.tenant_id,
                        "as_of": filters.as_of_date,
                        "wh": filters.warehouse,
                        "sku": filters.sku,
                        "cat": filters.category,
                    },
                )
                .mappings()
                .all()
            )
            total_snap_rows = len(snap_cost_rows)
            miss_cost_skus = sum(int(r["is_missing_cost"] or 0) for r in snap_cost_rows)
            # WO-71: partial_lots_sum 既计入 miss_cost_skus 披露缺价批次，又保留已核批次货值，
            # 因此 inv_val 门禁判断是否存在任意非零库存行已解析出货值（而非要求全部批次齐全）。
            valued_cost_skus = sum(
                1
                for r in snap_cost_rows
                if Decimal(str(r["on_hand"] or 0)) != 0
                and r["resolved_val_cents"] is not None
            )
            raw_val_dec = sum(
                (
                    Decimal(str(r["resolved_val_cents"]))
                    for r in snap_cost_rows
                    if r["resolved_val_cents"] is not None
                ),
                Decimal(0),
            )
            inv_val = (
                None
                if (total_snap_rows == 0 or (valued_cost_skus == 0 and miss_cost_skus > 0))
                else round_cents_decimal(raw_val_dec)
            )
            snap_cost_by_pair: dict[tuple[str, str], tuple[Decimal, Decimal | None]] = {
                (str(r["warehouse_name"]), str(r["sku"])): (
                    Decimal(str(r["on_hand"] or 0)),
                    Decimal(str(r["resolved_val_cents"]))
                    if r["resolved_val_cents"] is not None
                    else None,
                )
                for r in snap_cost_rows
            }
            snap_val_map: dict[tuple[str, str], tuple[int | None, Decimal | None]] = {
                (str(r["warehouse_name"]), str(r["sku"])): (
                    round_cents_decimal(Decimal(str(r["resolved_val_cents"])))
                    if r["resolved_val_cents"] is not None
                    else None,
                    Decimal(str(r["resolved_unit_cost_cents"]))
                    if r["resolved_unit_cost_cents"] is not None
                    else None,
                )
                for r in snap_cost_rows
            }
            stock_chart_uses_qty = inv_val is None
            for it in sellable_items:
                wh_key = (str(it["warehouse_name"]), str(it["sku"]))
                val_c, uc_dec = snap_val_map.get(wh_key, (None, None))
                if val_c is not None:
                    it["stock_value_cents"] = val_c
                else:
                    q_val = (
                        it.get("on_hand") if it.get("on_hand") is not None else it.get("available")
                    )
                    it["stock_value_cents"] = (
                        round_cents_decimal(Decimal(str(q_val)) * uc_dec)
                        if (uc_dec is not None and q_val is not None)
                        else None
                    )
            for it in sellable_items[:20]:
                wh_key = (str(it["warehouse_name"]), str(it["sku"]))
                _, uc_dec = snap_val_map.get(wh_key, (None, None))
                avail_val_c = (
                    round_cents_decimal(Decimal(str(it["available"])) * uc_dec)
                    if (uc_dec is not None and it.get("available") is not None)
                    else None
                )
                bar_val: Any = (
                    (float(Decimal(str(it["available"]))) if it["available"] is not None else None)
                    if stock_chart_uses_qty
                    else avail_val_c
                )
                sku_chart_rows.append(
                    {
                        "label": str(it["sku"]),
                        "display_label": str(it["product_name"]),
                        "barValue": bar_val,
                        "lineValue": it["days_of_supply"],
                    }
                )
        else:
            stock_chart_uses_qty = True
            for it in sellable_items[:20]:
                sku_chart_rows.append(
                    {
                        "label": str(it["sku"]),
                        "display_label": str(it["product_name"]),
                        "barValue": (
                            float(Decimal(str(it["available"])))
                            if it["available"] is not None
                            else None
                        ),
                        "lineValue": it["days_of_supply"],
                    }
                )

    # 账面已过期未核销死货隔离明细（来自最新批次 lakala_expired_inventory_lot + 整品已过期快照）
    expired_lots_out: list[dict[str, Any]] = []
    expired_total_qty = Decimal(0)
    expired_total_val_dec = Decimal(0)
    expired_row_sum_cents = 0
    expired_total_val_cents = 0
    expired_val_known = False
    expired_has_missing_val = False
    expired_val_conflict = False
    expired_sku_set: set[tuple[str, str]] = set()
    if has_snap and viewer.role in STAFF_ROLE_SET:
        raw_dead_rows = session.execute(
            text(
                """
                WITH latest_b AS (
                    SELECT MAX(batch_id) AS bid
                    FROM raw_documents
                    WHERE tenant_id = :t
                      AND doc_type = 'lakala_expired_inventory_lot'
                )
                SELECT r.payload, sb.data_cutoff_at::date AS cutoff_date
                FROM raw_documents r
                JOIN latest_b b ON b.bid = r.batch_id
                LEFT JOIN sync_batches sb ON sb.tenant_id = r.tenant_id AND sb.batch_id = r.batch_id
                WHERE r.tenant_id = :t
                  AND r.doc_type = 'lakala_expired_inventory_lot'
                """
            ),
            {"t": viewer.tenant_id},
        ).all()
        prod_info_rows = session.execute(
            text("SELECT sku, name, base_category FROM std_products WHERE tenant_id = :t"),
            {"t": viewer.tenant_id},
        ).all()
        prod_name_map = {str(r[0]): str(r[1]) for r in prod_info_rows if r[0] and r[1]}
        prod_cat_map = {str(r[0]): str(r[2]) for r in prod_info_rows if r[0] and r[2]}
        for pl, cutoff_d in raw_dead_rows:
            if not dead_lot_applies_as_of(
                pl, cutoff_d, filters.as_of_date, has_snap_as_of=has_snap_as_of
            ):
                continue
            wh_n = str(pl.get("warehouse_name") or "")
            sku_c = str(pl.get("sku") or "")
            cat_c = prod_cat_map.get(sku_c) or (
                str(pl.get("category")) if pl.get("category") else None
            )
            if filters.warehouse and wh_n != filters.warehouse:
                continue
            if filters.sku and sku_c != filters.sku:
                continue
            if filters.category and cat_c != filters.category:
                continue
            qty_d = Decimal(str(pl.get("expired_qty") or "0"))
            expired_total_qty += qty_d
            expired_sku_set.add((wh_n, sku_c))
            lot_item: dict[str, Any] = {
                "warehouse_name": wh_n,
                "sku": sku_c,
                "product_name": str(
                    pl.get("sku_name")
                    or pl.get("product_name")
                    or prod_name_map.get(sku_c)
                    or sku_c
                ),
                "category": str(pl.get("category") or "未分类"),
                "batch_no": str(pl.get("batch_no") or ""),
                "production_date": pl.get("production_date"),
                "expiry_date": pl.get("expiry_date"),
                "days_expired": int(pl.get("days_expired") or 0),
                "expired_qty": str(pl.get("expired_qty") or "0"),
            }
            if can_cost:
                val_y = pl.get("expired_value_yuan")
                if val_y not in (None, ""):
                    vc_dec = Decimal(str(val_y)) * Decimal(100)
                    row_c = round_cents_decimal(vc_dec)
                    lot_item["expired_value_cents"] = row_c
                    expired_total_val_dec += vc_dec
                    expired_row_sum_cents += row_c
                    expired_val_known = True
                else:
                    lot_item["expired_value_cents"] = None
                    expired_has_missing_val = True
            expired_lots_out.append(lot_item)

        # 补充非拉卡拉来源（或其他适配器）中已过期的批次/整品库存快照，避免漏报与数量张冠李戴
        if has_snap:
            for it in expired_snapshot_items:
                pair = (str(it["warehouse_name"]), str(it["sku"]))
                if pair in expired_sku_set:
                    continue
                expired_sku_set.add(pair)
                lot_details = it.get("expired_lots_detail") or []
                unquant_exp_details = it.get("unquantified_expired_lots_detail") or []
                snap_oh_d, snap_val_d = (
                    snap_cost_by_pair.get(pair, (Decimal(0), None))
                    if can_cost
                    else (Decimal(0), None)
                )
                sku_exp_val_dec = Decimal(0)
                sku_lot_missing = False
                sku_lot_items: list[dict[str, Any]] = []

                def _resolve_lot_val_dec(
                    ld_item: dict[str, Any] | None,
                    q_dec: Decimal,
                    oh_d: Decimal = snap_oh_d,
                    val_d: Decimal | None = snap_val_d,
                ) -> Decimal | None:
                    if ld_item is not None:
                        luc_yuan = ld_item.get("unit_cost")
                        if luc_yuan not in (None, "") and Decimal(str(luc_yuan)) > 0:
                            return q_dec * Decimal(str(luc_yuan)) * Decimal(100)
                        luc_c = ld_item.get("unit_cost_cents")
                        if luc_c not in (None, "") and Decimal(str(luc_c)) > 0:
                            return q_dec * Decimal(str(luc_c))
                    if oh_d > 0 and val_d is not None:
                        return q_dec * val_d / oh_d
                    return None

                if lot_details or unquant_exp_details:
                    for ld in lot_details:
                        eq_str = str(ld.get("expired_qty") or "0")
                        eq_dec = Decimal(eq_str)
                        expired_total_qty += eq_dec
                        lot_item = {
                            "warehouse_name": pair[0],
                            "sku": pair[1],
                            "product_name": str(it.get("product_name") or pair[1]),
                            "category": str(it.get("base_category") or "未分类"),
                            "batch_no": str(ld.get("batch_no") or ""),
                            "production_date": None,
                            "expiry_date": ld.get("expiry_date"),
                            "days_expired": int(ld.get("days_expired") or 0),
                            "expired_qty": eq_str,
                            "qty_unknown": False,
                            "qty_from_alias": bool(ld.get("qty_from_alias")),
                        }
                        if can_cost:
                            lv_dec = _resolve_lot_val_dec(ld, eq_dec)
                            if lv_dec is not None:
                                lot_item["expired_value_cents"] = round_cents_decimal(lv_dec)
                                sku_exp_val_dec += lv_dec
                            else:
                                lot_item["expired_value_cents"] = None
                                sku_lot_missing = True
                        sku_lot_items.append(lot_item)
                    for uld in unquant_exp_details:
                        sku_lot_missing = True
                        lot_item = {
                            "warehouse_name": pair[0],
                            "sku": pair[1],
                            "product_name": str(it.get("product_name") or pair[1]),
                            "category": str(it.get("base_category") or "未分类"),
                            "batch_no": str(uld.get("batch_no") or ""),
                            "production_date": None,
                            "expiry_date": uld.get("expiry_date"),
                            "days_expired": int(uld.get("days_expired") or 0),
                            "expired_qty": None,
                            "qty_unknown": True,
                            "reconcile_conflict": bool(uld.get("reconcile_conflict")),
                            "declared_qty": uld.get("declared_qty"),
                            "declared_total_qty": uld.get("declared_total_qty"),
                            "row_on_hand": uld.get("row_on_hand"),
                        }
                        if can_cost:
                            lot_item["expired_value_cents"] = None
                        sku_lot_items.append(lot_item)
                elif (
                    not it.get("has_declared_lots")
                    and it.get("stock_status") == "expired_dead_stock"
                ):
                    d_exp = abs(int(it.get("days_to_expiry") or 0))
                    eq_str = str(it.get("expired_lot_qty") or it.get("on_hand") or "0")
                    eq_dec = Decimal(eq_str)
                    expired_total_qty += eq_dec
                    lot_item = {
                        "warehouse_name": pair[0],
                        "sku": pair[1],
                        "product_name": str(it.get("product_name") or pair[1]),
                        "category": str(it.get("base_category") or "未分类"),
                        "batch_no": "",
                        "production_date": None,
                        "expiry_date": it.get("expiry_date"),
                        "days_expired": d_exp,
                        "expired_qty": eq_str,
                        "qty_unknown": False,
                    }
                    if can_cost:
                        lv_dec = _resolve_lot_val_dec(None, eq_dec)
                        if lv_dec is not None:
                            lot_item["expired_value_cents"] = round_cents_decimal(lv_dec)
                            sku_exp_val_dec += lv_dec
                        else:
                            lot_item["expired_value_cents"] = None
                            sku_lot_missing = True
                    sku_lot_items.append(lot_item)

                if can_cost and sku_lot_items:
                    if sku_lot_missing:
                        expired_has_missing_val = True
                    else:
                        sku_book_cents = (
                            round_cents_decimal(snap_val_d) if snap_val_d is not None else None
                        )
                        sku_exp_cents = round_cents_decimal(sku_exp_val_dec)
                        if (
                            sku_book_cents is not None
                            and sku_book_cents >= 0
                            and sku_exp_cents > sku_book_cents
                        ):
                            expired_val_conflict = True
                            for li in sku_lot_items:
                                li["expired_value_cents"] = None
                        else:
                            expired_total_val_dec += sku_exp_val_dec
                            expired_row_sum_cents += sum(
                                int(li["expired_value_cents"] or 0) for li in sku_lot_items
                            )
                            expired_val_known = True
                expired_lots_out.extend(sku_lot_items)

        expired_total_val_cents = round_cents_decimal(expired_total_val_dec)

        expired_lots_out.sort(
            key=lambda x: (
                -(int(x.get("expired_value_cents") or 0) if can_cost else 0),
                -int(x.get("days_expired") or 0),
                str(x.get("sku") or ""),
            )
        )

    po_rows: list[dict[str, Any]] = []
    po_total_cents: int | None = 0 if can_cost else None
    total_po_count = 0
    total_supplier_count = 0
    if has_po:
        po_agg = (
            session.execute(
                text(
                    """
                    SELECT COUNT(DISTINCT po.po_id) AS po_count,
                           COUNT(DISTINCT po.supplier_name) AS supplier_count,
                           CAST(COALESCE(SUM(
                               (CASE WHEN po.is_reversal THEN -1 ELSE 1 END)
                               * pol.trade_qty * pol.trade_unit_price_cents
                           ), 0) AS BIGINT) AS total_amount_cents
                    FROM std_purchase_orders po
                    JOIN std_purchase_order_lines pol ON pol.po_id = po.po_id
                    JOIN std_products p ON p.product_id = pol.product_id
                    WHERE po.tenant_id = :t
                      AND COALESCE(po.po_status, 'confirmed') = 'confirmed'
                      AND po.business_date >= :ps AND po.business_date < :pe
                      AND (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))
                      AND (CAST(:cat AS text) IS NULL OR p.base_category = CAST(:cat AS text))
                    """
                ),
                {
                    "t": viewer.tenant_id,
                    "ps": filters.period_start,
                    "pe": filters.period_end,
                    "sku": filters.sku,
                    "cat": filters.category,
                },
            )
            .mappings()
            .one()
        )
        total_po_count = int(po_agg["po_count"] or 0)
        total_supplier_count = int(po_agg["supplier_count"] or 0)
        if can_cost:
            po_total_cents = int(po_agg["total_amount_cents"] or 0)

        amt_sql = (
            ", CAST(COALESCE(SUM((CASE WHEN po.is_reversal THEN -1 ELSE 1 END)"
            " * pol.trade_qty * pol.trade_unit_price_cents), 0) AS BIGINT) AS amount_cents"
            ", MIN(pol.trade_unit_price_cents) AS min_unit_price_cents"
            ", MAX(pol.trade_unit_price_cents) AS max_unit_price_cents"
            if can_cost
            else ""
        )
        raw_pos = (
            session.execute(
                text(
                    f"""
                    SELECT po.doc_no, po.business_date::text AS bdate, po.supplier_name,
                           po.is_reversal,
                           SUM((CASE WHEN po.is_reversal THEN -1 ELSE 1 END) * pol.base_qty)
                             AS total_base_qty,
                           COUNT(*) AS line_count
                           {amt_sql}
                    FROM std_purchase_orders po
                    JOIN std_purchase_order_lines pol ON pol.po_id = po.po_id
                    JOIN std_products p ON p.product_id = pol.product_id
                    WHERE po.tenant_id = :t
                      AND COALESCE(po.po_status, 'confirmed') = 'confirmed'
                      AND po.business_date >= :ps AND po.business_date < :pe
                      AND (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))
                      AND (CAST(:cat AS text) IS NULL OR p.base_category = CAST(:cat AS text))
                    GROUP BY po.po_id, po.doc_no, po.business_date, po.supplier_name, po.is_reversal
                    ORDER BY po.business_date DESC, po.doc_no
                    LIMIT 100
                    """
                ),
                {
                    "t": viewer.tenant_id,
                    "ps": filters.period_start,
                    "pe": filters.period_end,
                    "sku": filters.sku,
                    "cat": filters.category,
                },
            )
            .mappings()
            .all()
        )
        for rp in raw_pos:
            doc_no = str(rp["doc_no"])
            item_po: dict[str, Any] = {
                "doc_no": doc_no,
                "detail_url": make_detail_issuer_url(f"evidence:{doc_no}", is_demo=viewer.is_demo),
                "business_date": str(rp["bdate"]),
                "supplier_name": str(rp["supplier_name"]),
                "is_reversal": bool(rp["is_reversal"]),
                "line_count": int(rp["line_count"] or 0),
                "total_base_qty": float(Decimal(str(rp["total_base_qty"] or 0))),
            }
            if can_cost:
                item_po["amount_cents"] = int(rp["amount_cents"] or 0)
                item_po["min_unit_price_cents"] = int(rp["min_unit_price_cents"] or 0)
                item_po["max_unit_price_cents"] = int(rp["max_unit_price_cents"] or 0)
            po_rows.append(item_po)

    missing_tables = []
    if not has_snap:
        missing_tables.append("std_inventory_snapshots")
    if not has_po:
        missing_tables.append("std_purchase_orders")

    pending_available_cnt: int | None = (
        sum(1 for it in filtered_items if it["available"] is None) if has_snap_as_of else None
    )

    kpi: dict[str, Any] = {
        "snapshot_available": has_snap_as_of,
        "latest_snapshot_date": latest_snap_date,
        "scope_snapshot_rows": scope_snapshot_rows,
        "po_available": has_po,
        "sales_velocity_available": sales_velocity_available,
        "stockout_risk": (
            int(stock_summary.get("stockout_risk", 0))
            if (has_snap_as_of and sales_velocity_available)
            else None
        ),
        "overstock_risk": (
            int(stock_summary.get("overstock_risk", 0))
            if (has_snap_as_of and sales_velocity_available)
            else None
        ),
        "near_expiry": int(stock_summary.get("near_expiry", 0)) if has_snap_as_of else None,
        "expired_dead_stock_lots": len(expired_lots_out) if has_snap else 0,
        "expired_dead_stock_skus": len(expired_sku_set) if has_snap else 0,
        "healthy": int(stock_summary.get("healthy", 0)) if has_snap_as_of else None,
        "pending_available": pending_available_cnt,
        "po_count": total_po_count,
        "supplier_count": total_supplier_count,
        "cost_visible": can_cost,
        "stock_chart_uses_qty": stock_chart_uses_qty,
    }
    dead_value_out: int | None = None
    expired_value_status = "none"
    expired_value_rounding_diff_cents: int | None = None
    if can_cost:
        kpi["inventory_value_cents"] = inv_val
        kpi["missing_cost_skus"] = miss_cost_skus
        kpi["total_po_amount_cents"] = po_total_cents if has_po else None
        if expired_lots_out:
            dead_valid = (
                expired_val_known
                and not expired_has_missing_val
                and not expired_val_conflict
                and (inv_val is None or expired_total_val_cents <= inv_val)
            )
            if dead_valid and inv_val is not None:
                dead_value_out = expired_total_val_cents
                kpi["expired_dead_stock_value_cents"] = dead_value_out
                kpi["sellable_inventory_value_cents"] = inv_val - dead_value_out
                expired_value_status = "complete"
                expired_value_rounding_diff_cents = dead_value_out - expired_row_sum_cents
            else:
                dead_value_out = expired_total_val_cents if dead_valid else None
                kpi["expired_dead_stock_value_cents"] = dead_value_out
                kpi["sellable_inventory_value_cents"] = None
                exceeds_book = (
                    expired_val_known
                    and not expired_has_missing_val
                    and inv_val is not None
                    and expired_total_val_cents > inv_val
                )
                expired_value_status = (
                    "conflict"
                    if (expired_val_conflict or exceeds_book)
                    else ("complete" if dead_valid else "missing")
                )
                if dead_value_out is not None:
                    expired_value_rounding_diff_cents = dead_value_out - expired_row_sum_cents
                if expired_value_status == "conflict":
                    disc = _same_session_disclosure(
                        session,
                        viewer.tenant_id,
                        caliber_note=(
                            f"{disc.caliber_note}；过期批次货值与库存账面总值存在冲突，"
                            "已将过期死货货值与可售库存货值标「待核」（NULL ≠ 0）"
                        ),
                        dim_key=filters.dim_key,
                    )
        else:
            kpi["expired_dead_stock_value_cents"] = None
            kpi["sellable_inventory_value_cents"] = inv_val
        kpi["expired_value_status"] = expired_value_status

    unquant_dead_cnt = sum(1 for it in expired_lots_out if it.get("qty_unknown"))
    dead_stock_payload: dict[str, Any] = {
        "lot_count": len(expired_lots_out),
        "quantified_lot_count": len(expired_lots_out) - unquant_dead_cnt,
        "unquantified_lot_count": unquant_dead_cnt,
        "sku_count": len(expired_sku_set),
        "total_qty": None if unquant_dead_cnt > 0 else float(expired_total_qty),
        "items": expired_lots_out[:100],
        "truncated": len(expired_lots_out) > 100,
    }
    if can_cost:
        dead_stock_payload["total_value_cents"] = dead_value_out
        dead_stock_payload["value_status"] = expired_value_status
        dead_stock_payload["rounding_diff_cents"] = expired_value_rounding_diff_cents

    proc_data: dict[str, Any] = {
        "kpi": kpi,
        "blocks": {
            "stock_ready": has_snap_as_of,
            "stock_table_present": has_snap,
            "po_ready": has_po,
        },
        "warehouse_distribution": warehouse_dist,
        "sku_chart": sku_chart_rows,
        "stock_items": stock_items[:100],
        "stock_items_total_count": len(stock_items),
        "expired_dead_stock": dead_stock_payload,
        "purchase_orders": po_rows,
    }
    if not can_cost:
        hits = contains_sensitive_keys(proc_data, viewer.role)
        if hits:
            raise RuntimeError(f"采购视图权限守卫拦截敏感字段（{viewer.role}）：{hits}")
    stock_hint = (
        "⚪ 当前截数日尚无库存快照（库内仅有更晚日期快照）"
        if (has_snap and not has_snap_as_of)
        else ""
    )
    po_hint = "" if has_po else "⚪ 等待采购单据接入（std_purchase_orders）"
    combined_hint = "；".join(h for h in (stock_hint, po_hint) if h)
    return TabEnvelope(
        tab="procurement",
        meta=_meta(viewer, filters),
        availability=AvailabilityBlock(
            status="ready" if (not missing_tables and has_snap_as_of) else "partial",
            missing_tables=missing_tables,
            unlock_hint=combined_hint,
        ),
        data=proc_data,
        disclosure=_disclosure_out(disc, viewer),
    )


# ─────────────────────────────────────────────────────────────────────────────
# Tab 8: Fulfillment & Audit (仓配履约与盘点)
# ─────────────────────────────────────────────────────────────────────────────


def query_fulfillment(
    session: Session, viewer: ViewerContext, filters: CockpitFilters
) -> TabEnvelope:
    has_deliv = table_has_rows(session, viewer, "std_deliveries")
    has_counts = table_has_rows(session, viewer, "std_stock_counts")
    has_moves = table_has_rows(session, viewer, "std_inventory_moves")

    disc = _same_session_disclosure(
        session,
        viewer.tenant_id,
        caliber_note=(
            f"仓配履约与盘点核对（期间 {filters.period_label}；"
            "任一出库行缺签收时签收量标待核，唯一载体视图防止 FK/Link 重复计数）"
        ),
        dim_key=filters.dim_key,
    )
    if not (has_deliv or has_counts or has_moves):
        return TabEnvelope(
            tab="fulfillment",
            meta=_meta(viewer, filters),
            availability=AvailabilityBlock(
                status="locked",
                missing_tables=["std_deliveries", "std_stock_counts", "std_inventory_moves"],
                unlock_hint="请先导入 L2 出库单、库存移动流水或仓库盘点单解锁",
            ),
            data={},
            disclosure=_disclosure_out(disc, viewer),
        )

    period = (filters.period_start, filters.period_end)
    eff_dim = filters.dim_key
    ordered_res = run_primitive(
        session,
        viewer.tenant_id,
        "ordered_base_qty",
        period=period,
        group_by_dim=eff_dim,
        filter_dim_node=filters.dim_node,
        entity_filter=filters.sku,
        dimension_as_of=filters.dimension_as_of,
        as_of_date=filters.as_of_date,
    )

    ordered_qty: float | None = float(ordered_res.total) if ordered_res.total is not None else None
    shipped_qty: float | None = None
    evidenced_shipped_qty: float | None = None
    signed_qty: float | None = None
    net_shipped_qty: float | None = None
    shortage_qty: float | None = None
    total_ol = 0
    covered_ol = 0
    uncov_docs: list[str] = []
    after_ret_qty: float | None = None
    ver_ret_qty: float | None = None
    unver_ret_lines = 0
    dim_join_ol, dim_where_ol = _dim_filter_join_and_where(
        filters, "COALESCE(o.delivery_store_id, o.billing_customer_id)", "o.business_date"
    )
    if has_deliv:
        if filters.warehouse:
            wh_dim_join, wh_dim_where = _dim_filter_join_and_where(
                filters,
                "COALESCE(o.delivery_store_id, o.billing_customer_id)",
                "COALESCE(o.business_date, d.business_date)",
            )
            wh_del = (
                session.execute(
                    text(
                        f"""
                        SELECT COUNT(dl.line_id) AS line_cnt,
                               SUM((CASE WHEN d.is_reversal THEN -1 ELSE 1 END) * dl.base_qty)
                                 AS shipped_qty,
                               CASE WHEN COUNT(dl.signed_base_qty) = COUNT(dl.line_id)
                                     AND COUNT(dl.line_id) > 0
                                    THEN SUM((CASE WHEN d.is_reversal THEN -1 ELSE 1 END)
                                             * dl.signed_base_qty)
                               END AS signed_qty
                        FROM std_delivery_lines dl
                        JOIN std_deliveries d ON d.delivery_id = dl.delivery_id
                        JOIN std_warehouses w ON w.warehouse_id = d.warehouse_id
                        JOIN std_products p ON p.product_id = dl.product_id
                        LEFT JOIN std_sales_orders o ON o.order_id = d.sales_order_id
                        {wh_dim_join}
                        WHERE d.tenant_id = :t
                          AND d.business_date >= CAST(:ps AS date)
                          AND d.business_date < CAST(:pe AS date)
                          AND w.name = CAST(:wh AS text)
                          AND (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))
                          {wh_dim_where}
                        """
                    ),
                    {
                        "t": viewer.tenant_id,
                        "ps": filters.period_start,
                        "pe": filters.period_end,
                        "wh": filters.warehouse,
                        "sku": filters.sku,
                        "as_of": filters.as_of_date,
                        "dk": filters.dim_key,
                        "dnode": filters.dim_node,
                        "skey": filters.store_key,
                    },
                )
                .mappings()
                .one()
            )
            wh_line_cnt = int(wh_del["line_cnt"] or 0)
            shipped_qty = (
                float(Decimal(str(wh_del["shipped_qty"])))
                if (wh_line_cnt > 0 and wh_del["shipped_qty"] is not None)
                else 0.0
            )
            evidenced_shipped_qty = shipped_qty
            signed_qty = (
                float(Decimal(str(wh_del["signed_qty"])))
                if wh_del["signed_qty"] is not None
                else None
            )
            if signed_qty is not None:
                shortage_qty = round(shipped_qty - signed_qty, 3)
            net_shipped_qty = None
            ret_info_wh = return_receipt_summary(session, filters.sku or "", period=period)
            after_ret_qty = float(ret_info_wh["after_sales_return_base_qty"])
            ver_raw_wh = ret_info_wh["verified_return_received_base_qty"]
            ver_ret_qty = float(ver_raw_wh) if ver_raw_wh is not None else None
            unver_ret_lines = int(ret_info_wh["unverified_return_lines"])
        else:
            shipped_res = run_primitive(
                session,
                viewer.tenant_id,
                "shipped_base_qty",
                period=period,
                group_by_dim=eff_dim,
                filter_dim_node=filters.dim_node,
                entity_filter=filters.sku,
                dimension_as_of=filters.dimension_as_of,
                as_of_date=filters.as_of_date,
            )
            signed_res = run_primitive(
                session,
                viewer.tenant_id,
                "signed_base_qty",
                period=period,
                group_by_dim=eff_dim,
                filter_dim_node=filters.dim_node,
                entity_filter=filters.sku,
                dimension_as_of=filters.dimension_as_of,
                as_of_date=filters.as_of_date,
            )
            net_res = run_primitive(
                session,
                viewer.tenant_id,
                "net_shipped_base_qty",
                period=period,
                group_by_dim=eff_dim,
                filter_dim_node=filters.dim_node,
                entity_filter=filters.sku,
                dimension_as_of=filters.dimension_as_of,
                as_of_date=filters.as_of_date,
            )
            shipped_qty = float(shipped_res.total) if shipped_res.total is not None else None
            ev_ship = shipped_res.extra_metrics.get("evidenced_shipped_base_qty")
            evidenced_shipped_qty = float(ev_ship) if ev_ship is not None else None
            total_ol = int(shipped_res.extra_metrics.get("total_order_lines") or 0)
            covered_ol = int(shipped_res.extra_metrics.get("covered_order_lines") or 0)
            uncov_docs = list(shipped_res.extra_metrics.get("uncovered_order_docs") or [])
            signed_qty = float(signed_res.total) if signed_res.total is not None else None
            net_shipped_qty = float(net_res.total) if net_res.total is not None else None
            if shipped_qty is not None and signed_qty is not None:
                shortage_qty = round(shipped_qty - signed_qty, 3)
            after_raw = net_res.extra_metrics.get("after_sales_return_base_qty")
            ver_raw = net_res.extra_metrics.get("verified_return_received_base_qty")
            after_ret_qty = float(after_raw) if after_raw is not None else None
            ver_ret_qty = float(ver_raw) if ver_raw is not None else None
            unver_ret_lines = int(net_res.extra_metrics.get("unverified_return_lines") or 0)
    else:
        ret_info = return_receipt_summary(session, filters.sku or "", period=period)
        after_ret_qty = float(ret_info["after_sales_return_base_qty"])
        ver_raw = ret_info["verified_return_received_base_qty"]
        ver_ret_qty = float(ver_raw) if ver_raw is not None else None
        unver_ret_lines = int(ret_info["unverified_return_lines"])

    funnel = [
        {"label": "订货基础量", "value": ordered_qty, "pending": ordered_qty is None},
        {
            "label": (
                "实发基础量"
                if shipped_qty is not None
                else (
                    f"全量实发待核（已证 {evidenced_shipped_qty:g}）"
                    if evidenced_shipped_qty is not None
                    else "实发基础量"
                )
            ),
            "value": shipped_qty,
            "pending": shipped_qty is None,
        },
        {
            "label": "签收基础量",
            "value": signed_qty,
            "pending": signed_qty is None,
        },
        {
            "label": "净发货基础量",
            "value": net_shipped_qty,
            "pending": net_shipped_qty is None,
        },
    ]

    uncovered_orders: list[dict[str, Any]] = []
    if uncov_docs:
        u_raw = (
            session.execute(
                text(
                    """
                    WITH vf_del AS MATERIALIZED (
                        SELECT source_line_id_pk, resolved_order_line_id
                        FROM v_link_fulfillment
                        WHERE tenant_id = :t
                          AND source_kind = 'delivery_line'
                          AND business_date >= :ps AND business_date < :pe
                    ),
                    del_in_period AS MATERIALIZED (
                        SELECT d.sales_order_id,
                               dl.product_id,
                               dl.source_line_id,
                               vf.resolved_order_line_id
                        FROM std_delivery_lines dl
                        JOIN std_deliveries d ON d.delivery_id = dl.delivery_id
                        LEFT JOIN std_warehouses w ON w.warehouse_id = d.warehouse_id
                        LEFT JOIN vf_del vf ON vf.source_line_id_pk = dl.line_id
                        WHERE d.tenant_id = :t
                          AND d.business_date >= :ps AND d.business_date < :pe
                          AND (CAST(:wh AS text) IS NULL OR w.name = CAST(:wh AS text))
                    ),
                    covered_exact AS (
                        SELECT DISTINCT COALESCE(source_line_id, resolved_order_line_id) AS line_id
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
                    )
                    SELECT o.doc_no,
                           o.business_date::text AS bdate,
                           c.name AS customer_name,
                           COUNT(*) AS line_cnt,
                           SUM(COALESCE(l.ordered_base_qty, l.base_qty)) AS ordered_qty
                    FROM std_sales_orders o
                    JOIN std_customers c ON c.customer_id = o.billing_customer_id
                    JOIN std_sales_order_lines l ON l.order_id = o.order_id
                    LEFT JOIN covered_all ca ON ca.line_id = l.line_id
                    WHERE o.tenant_id = :t
                      AND o.doc_no = ANY(:docs)
                      AND o.order_status IN ('confirmed', 'header_only')
                      AND ca.line_id IS NULL
                    GROUP BY o.order_id, o.doc_no, o.business_date, c.name
                    ORDER BY o.business_date DESC, o.doc_no
                    LIMIT 200
                    """
                ),
                {
                    "t": viewer.tenant_id,
                    "docs": uncov_docs,
                    "ps": filters.period_start,
                    "pe": filters.period_end,
                    "wh": filters.warehouse,
                },
            )
            .mappings()
            .all()
        )
        uncovered_orders = [
            {
                "doc_no": str(ur["doc_no"]),
                "detail_url": make_detail_issuer_url(
                    f"sales_order:{ur['doc_no']}", is_demo=viewer.is_demo
                ),
                "business_date": str(ur["bdate"]),
                "customer_name": str(ur["customer_name"]),
                "ordered_base_qty": float(Decimal(str(ur["ordered_qty"] or 0))),
                "uncovered_lines": int(ur["line_cnt"] or 0),
            }
            for ur in u_raw
        ]

    ol_raw = (
        session.execute(
            text(
                f"""
                WITH vf_del AS MATERIALIZED (
                    SELECT source_line_id_pk, resolved_order_line_id
                    FROM v_link_fulfillment
                    WHERE tenant_id = :t
                      AND source_kind = 'delivery_line'
                      AND business_date >= :ps AND business_date < :pe
                ),
                del_rows AS MATERIALIZED (
                    SELECT d.tenant_id,
                           d.sales_order_id,
                           d.is_reversal,
                           dl.product_id,
                           dl.source_line_id,
                           dl.base_qty,
                           dl.signed_base_qty,
                           vf.resolved_order_line_id
                    FROM std_delivery_lines dl
                    JOIN std_deliveries d ON d.delivery_id = dl.delivery_id
                    LEFT JOIN std_warehouses w ON w.warehouse_id = d.warehouse_id
                    LEFT JOIN vf_del vf ON vf.source_line_id_pk = dl.line_id
                    WHERE d.tenant_id = :t
                      AND d.business_date >= :ps AND d.business_date < :pe
                      AND (CAST(:wh AS text) IS NULL OR w.name = CAST(:wh AS text))
                ),
                top_lines AS (
                    SELECT o.tenant_id,
                           o.order_id,
                           o.doc_no,
                           o.business_date,
                           l.line_id,
                           l.product_id,
                           p.sku,
                           p.name AS product_name,
                           COALESCE(l.ordered_base_qty, l.base_qty) AS ordered_base_qty,
                           l.base_qty AS billed_base_qty
                    FROM std_sales_order_lines l
                    JOIN std_sales_orders o ON o.order_id = l.order_id
                    JOIN std_products p ON p.product_id = l.product_id
                    {dim_join_ol}
                    WHERE o.tenant_id = :t
                      AND NOT o.is_reversal
                      AND o.order_status IN ('confirmed', 'header_only')
                      AND o.business_date >= :ps AND o.business_date < :pe
                      AND (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))
                      {dim_where_ol}
                    ORDER BY o.business_date DESC, o.doc_no, l.line_id
                    LIMIT 100
                )
                SELECT tl.doc_no,
                       tl.business_date::text AS bdate,
                       tl.sku,
                       tl.product_name,
                       tl.ordered_base_qty,
                       tl.billed_base_qty,
                       COALESCE(dl_agg.shipped_qty, 0) AS evidenced_shipped_base_qty,
                       dl_agg.signed_qty AS signed_base_qty,
                       CASE WHEN dl_agg.signed_qty IS NOT NULL
                            THEN COALESCE(dl_agg.shipped_qty, 0) - dl_agg.signed_qty
                       END AS shortage_base_qty,
                       (dl_agg.line_cnt > 0) AS delivery_covered
                FROM top_lines tl
                LEFT JOIN LATERAL (
                    SELECT COUNT(*) AS line_cnt,
                           SUM((CASE WHEN dr.is_reversal THEN -1 ELSE 1 END) * dr.base_qty)
                             AS shipped_qty,
                           CASE WHEN COUNT(dr.signed_base_qty) = COUNT(*) AND COUNT(*) > 0
                                THEN SUM((CASE WHEN dr.is_reversal THEN -1 ELSE 1 END)
                                         * dr.signed_base_qty)
                           END AS signed_qty
                    FROM del_rows dr
                    WHERE dr.tenant_id = tl.tenant_id
                      AND (
                          dr.source_line_id = tl.line_id
                          OR dr.resolved_order_line_id = tl.line_id
                          OR (
                              dr.source_line_id IS NULL
                              AND dr.resolved_order_line_id IS NULL
                              AND dr.sales_order_id = tl.order_id
                              AND dr.product_id = tl.product_id
                              AND (
                                  SELECT COUNT(*)
                                  FROM std_sales_order_lines l2
                                  WHERE l2.order_id = tl.order_id
                                    AND l2.product_id = tl.product_id
                              ) = 1
                          )
                      )
                ) dl_agg ON TRUE
                ORDER BY tl.business_date DESC, tl.doc_no, tl.line_id
                """
            ),
            {
                "t": viewer.tenant_id,
                "ps": filters.period_start,
                "pe": filters.period_end,
                "as_of": filters.as_of_date,
                "dk": filters.dim_key,
                "dnode": filters.dim_node,
                "sku": filters.sku,
                "wh": filters.warehouse,
            },
        )
        .mappings()
        .all()
    )
    order_line_fulfillment = [
        {
            "doc_no": str(ol["doc_no"]),
            "detail_url": make_detail_issuer_url(
                f"sales_order:{ol['doc_no']}", is_demo=viewer.is_demo
            ),
            "business_date": str(ol["bdate"]),
            "sku": str(ol["sku"]),
            "product_name": str(ol["product_name"]),
            "ordered_base_qty": float(Decimal(str(ol["ordered_base_qty"] or 0))),
            "billed_base_qty": float(Decimal(str(ol["billed_base_qty"] or 0))),
            "evidenced_shipped_base_qty": float(
                Decimal(str(ol["evidenced_shipped_base_qty"] or 0))
            ),
            "signed_base_qty": (
                float(Decimal(str(ol["signed_base_qty"])))
                if ol["signed_base_qty"] is not None
                else None
            ),
            "shortage_base_qty": (
                float(Decimal(str(ol["shortage_base_qty"])))
                if ol["shortage_base_qty"] is not None
                else None
            ),
            "delivery_covered": bool(ol["delivery_covered"]),
        }
        for ol in ol_raw
    ]

    # 唯一载体履约明细
    vlink_rows: list[dict[str, Any]] = []
    conflict_count = 0
    if has_deliv:
        v_raw = (
            session.execute(
                text(
                    """
                    SELECT v.source_kind, v.source_doc_no, v.business_date::text AS bdate,
                           p.sku, p.name AS product_name, v.base_qty, v.carrier_used,
                           v.effective_order_line_key, v.has_conflict
                    FROM v_link_fulfillment v
                    JOIN std_products p ON p.product_id = v.product_id
                    LEFT JOIN std_delivery_lines dl
                      ON dl.tenant_id = v.tenant_id
                     AND dl.line_id = v.source_line_id_pk
                     AND v.source_kind = 'delivery_line'
                    LEFT JOIN std_deliveries d ON d.delivery_id = dl.delivery_id
                    LEFT JOIN std_warehouses w ON w.warehouse_id = d.warehouse_id
                    WHERE v.tenant_id = :t
                      AND v.business_date >= :ps AND v.business_date < :pe
                      AND (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))
                      AND (CAST(:wh AS text) IS NULL OR w.name = CAST(:wh AS text))
                    ORDER BY v.business_date DESC, v.source_doc_no
                    LIMIT 100
                    """
                ),
                {
                    "t": viewer.tenant_id,
                    "ps": filters.period_start,
                    "pe": filters.period_end,
                    "sku": filters.sku,
                    "wh": filters.warehouse,
                },
            )
            .mappings()
            .all()
        )
        for vr in v_raw:
            if vr["has_conflict"]:
                conflict_count += 1
            sdoc = str(vr["source_doc_no"])
            vlink_rows.append(
                {
                    "source_kind": str(vr["source_kind"]),
                    "source_doc_no": sdoc,
                    "detail_url": make_detail_issuer_url(
                        f"evidence:{sdoc}", is_demo=viewer.is_demo
                    ),
                    "business_date": str(vr["bdate"]),
                    "sku": str(vr["sku"]),
                    "product_name": str(vr["product_name"]),
                    "base_qty": float(Decimal(str(vr["base_qty"]))),
                    "carrier_used": str(vr["carrier_used"]),
                    "effective_order_line_key": vr["effective_order_line_key"],
                    "has_conflict": bool(vr["has_conflict"]),
                }
            )

    # 盘点差异（count_differences）
    count_diffs: list[dict[str, Any]] = []
    if has_counts:
        cd_prod_rows = session.execute(
            text("SELECT sku, name FROM std_products WHERE tenant_id = :t"),
            {"t": viewer.tenant_id},
        ).all()
        cd_prod_map = {str(r[0]): str(r[1]) for r in cd_prod_rows if r[0] and r[1]}
        for cd in count_differences(session, filters.sku or "", period=period):
            if filters.warehouse and cd["warehouse_name"] != filters.warehouse:
                continue
            doc_no = str(cd["doc_no"])
            sku_code = str(cd["sku"])
            count_diffs.append(
                {
                    "doc_no": doc_no,
                    "detail_url": make_detail_issuer_url(
                        f"evidence:{doc_no}", is_demo=viewer.is_demo
                    ),
                    "business_date": str(cd["business_date"]),
                    "warehouse_name": str(cd["warehouse_name"]),
                    "sku": sku_code,
                    "product_name": cd_prod_map.get(sku_code) or sku_code,
                    "expected": float(cd["expected"]) if cd["expected"] is not None else None,
                    "counted_qty": float(cd["counted_qty"]),
                    "difference": float(cd["difference"]) if cd["difference"] is not None else None,
                }
            )

    # 库存移动凭据
    moves: list[dict[str, Any]] = []
    moves_total_count = 0
    adjust_gain_count = 0
    adjust_loss_count = 0
    if has_moves:
        move_params = {
            "t": viewer.tenant_id,
            "sku": filters.sku,
            "wh": filters.warehouse,
            "ps": filters.period_start,
            "pe": filters.period_end,
        }
        mc_row = (
            session.execute(
                text(
                    """
                    SELECT COUNT(*) AS total_cnt,
                           COUNT(*) FILTER (
                               WHERE move_kind = 'adjust' AND to_warehouse IS NOT NULL
                           ) AS gain_cnt,
                           COUNT(*) FILTER (
                               WHERE move_kind = 'adjust' AND from_warehouse IS NOT NULL
                           ) AS loss_cnt
                    FROM std_inventory_moves
                    WHERE tenant_id = :t
                      AND business_date >= CAST(:ps AS date)
                      AND business_date < CAST(:pe AS date)
                      AND (CAST(:sku AS text) IS NULL OR sku = CAST(:sku AS text))
                      AND (CAST(:wh AS text) IS NULL OR from_warehouse = CAST(:wh AS text)
                           OR to_warehouse = CAST(:wh AS text))
                    """
                ),
                move_params,
            )
            .mappings()
            .one()
        )
        moves_total_count = int(mc_row["total_cnt"] or 0)
        adjust_gain_count = int(mc_row["gain_cnt"] or 0)
        adjust_loss_count = int(mc_row["loss_cnt"] or 0)
        m_raw = (
            session.execute(
                text(
                    """
                    SELECT m.doc_no, m.source_doc_no, m.business_date::text AS bdate, m.move_kind,
                           m.sku, p.name AS product_name, m.from_warehouse, m.to_warehouse,
                           m.base_qty
                    FROM std_inventory_moves m
                    LEFT JOIN std_products p
                      ON p.tenant_id = m.tenant_id AND p.sku = m.sku
                    WHERE m.tenant_id = :t
                      AND m.business_date >= CAST(:ps AS date)
                      AND m.business_date < CAST(:pe AS date)
                      AND (CAST(:sku AS text) IS NULL OR m.sku = CAST(:sku AS text))
                      AND (CAST(:wh AS text) IS NULL OR m.from_warehouse = CAST(:wh AS text)
                           OR m.to_warehouse = CAST(:wh AS text))
                    ORDER BY m.business_date DESC, m.doc_no, m.line_no
                    LIMIT 100
                    """
                ),
                move_params,
            )
            .mappings()
            .all()
        )
        for mr in m_raw:
            mdoc = str(mr["doc_no"])
            moves.append(
                {
                    "doc_no": mdoc,
                    "detail_url": make_detail_issuer_url(
                        f"evidence:{mdoc}", is_demo=viewer.is_demo
                    ),
                    "source_doc_no": str(mr["source_doc_no"]),
                    "business_date": str(mr["bdate"]),
                    "move_kind": str(mr["move_kind"]),
                    "sku": str(mr["sku"]),
                    "product_name": str(mr["product_name"]) if mr["product_name"] else None,
                    "from_warehouse": mr["from_warehouse"],
                    "to_warehouse": mr["to_warehouse"],
                    "base_qty": float(Decimal(str(mr["base_qty"]))),
                }
            )

    missing_tables = []
    if not has_deliv:
        missing_tables.append("std_deliveries")
    if not has_counts:
        missing_tables.append("std_stock_counts")
    if not has_moves:
        missing_tables.append("std_inventory_moves")

    if filters.warehouse:
        fulfill_rate = None
    elif has_deliv and shipped_qty is not None and ordered_qty is not None and ordered_qty > 0:
        if filters.dim_key:
            dim_target = _dim_target_type(session, viewer.tenant_id, filters.dim_key)
            c_dim_date = (
                "o.business_date"
                if filters.dimension_as_of == "event_date"
                else "CAST(:as_of AS date)"
            )
            if dim_target == "product":
                node_clause = " AND dn.code = :dnode" if filters.dim_node else ""
                cohort_dim_join = (
                    " JOIN ont_entity_dimension_bindings b"
                    "   ON b.tenant_id = :t AND b.entity_type = 'product'"
                    "  AND b.dim_key = :dk AND b.entity_key = ('sku:' || p.sku)"
                    f"  AND b.valid_from <= {c_dim_date}"
                    f"  AND (b.valid_to IS NULL OR {c_dim_date} <= b.valid_to)"
                    " JOIN ont_dimension_nodes dn"
                    "   ON dn.tenant_id = b.tenant_id"
                    f"  AND dn.node_key = b.node_key{node_clause}"
                )
            else:
                cohort_dim_join = customer_dim_join_sql(
                    c_dim_date,
                    "COALESCE(o.delivery_store_id, o.billing_customer_id)",
                    alias="fdn",
                    dim_param=":dk",
                    join_kind="JOIN",
                    node_code_param=":dnode" if filters.dim_node else None,
                )
        else:
            cohort_dim_join = ""
        cohort_row = (
            session.execute(
                text(
                    f"""
                    WITH vf_del AS MATERIALIZED (
                        SELECT source_line_id_pk, resolved_order_line_id
                        FROM v_link_fulfillment
                        WHERE tenant_id = :t
                          AND source_kind = 'delivery_line'
                          AND business_date >= :ps AND business_date < :pe
                    ),
                    cohort_orders AS MATERIALIZED (
                        SELECT DISTINCT o.tenant_id, o.order_id, o.is_reversal,
                               l.line_id, l.product_id,
                               (CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
                                 * COALESCE(l.ordered_base_qty, l.base_qty) AS ord_qty
                        FROM std_sales_order_lines l
                        JOIN std_sales_orders o ON o.order_id = l.order_id
                        JOIN std_products p ON p.product_id = l.product_id
                        {cohort_dim_join}
                        WHERE o.tenant_id = :t
                          AND o.order_status IN ('confirmed', 'header_only')
                          AND o.business_date >= :ps AND o.business_date < :pe
                          AND (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))
                    ),
                    del_lines AS (
                        SELECT d.tenant_id, d.sales_order_id, d.is_reversal,
                               dl.product_id, dl.source_line_id, dl.base_qty,
                               vf.resolved_order_line_id
                        FROM std_delivery_lines dl
                        JOIN std_deliveries d ON d.delivery_id = dl.delivery_id
                        JOIN std_products p ON p.product_id = dl.product_id
                        LEFT JOIN vf_del vf ON vf.source_line_id_pk = dl.line_id
                        WHERE d.tenant_id = :t
                          AND d.business_date >= :ps AND d.business_date < :pe
                          AND (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))
                    )
                    SELECT (SELECT COALESCE(SUM(ord_qty), 0) FROM cohort_orders)
                             AS cohort_ordered_qty,
                           COALESCE(SUM(
                               (CASE WHEN dl.is_reversal THEN -1 ELSE 1 END) * dl.base_qty
                           ), 0) AS cohort_shipped_qty
                    FROM del_lines dl
                    WHERE EXISTS (
                        SELECT 1
                        FROM cohort_orders co
                        WHERE co.tenant_id = dl.tenant_id
                          AND NOT co.is_reversal
                          AND (
                              dl.source_line_id = co.line_id
                              OR dl.resolved_order_line_id = co.line_id
                              OR (
                                  dl.source_line_id IS NULL
                                  AND dl.resolved_order_line_id IS NULL
                                  AND dl.sales_order_id = co.order_id
                                  AND dl.product_id = co.product_id
                                  AND (
                                      SELECT COUNT(*)
                                      FROM std_sales_order_lines l2
                                      WHERE l2.order_id = co.order_id
                                        AND l2.product_id = co.product_id
                                  ) = 1
                              )
                          )
                    )
                    """
                ),
                {
                    "t": viewer.tenant_id,
                    "ps": filters.period_start,
                    "pe": filters.period_end,
                    "as_of": filters.as_of_date,
                    "dk": filters.dim_key,
                    "dnode": filters.dim_node,
                    "sku": filters.sku,
                },
            )
            .mappings()
            .one()
        )
        cohort_ord = Decimal(str(cohort_row["cohort_ordered_qty"] or 0))
        cohort_shp = Decimal(str(cohort_row["cohort_shipped_qty"] or 0))
        fulfill_rate = safe_ratio_pct(cohort_shp, cohort_ord) if cohort_ord > 0 else None
    else:
        fulfill_rate = None

    # 退货率排行（按线路维度，缺绑定时降级为客户；缺售后覆盖时置空不伪报 0%）
    ret_cov_ful = return_coverage_for_period(
        session, viewer.tenant_id, filters.period_start, filters.period_end
    )
    return_rate_ranking: list[dict[str, Any]] = []
    if ret_cov_ful["complete"]:
        ret_cte, ret_params = _filtered_sales_base_sql(
            viewer, filters, include_cost=False, session=session
        )
        has_rdim = bool(
            session.scalar(
                text(
                    "SELECT 1 FROM ont_entity_dimension_bindings"
                    " WHERE tenant_id = :t AND dim_key = :dk LIMIT 1"
                ),
                {"t": viewer.tenant_id, "dk": eff_dim or "route"},
            )
        )
        if has_rdim:
            ful_dim_date = (
                "fl.bdate" if filters.dimension_as_of == "event_date" else "CAST(:as_of AS date)"
            )
            ful_dim_join = customer_dim_join_sql(
                ful_dim_date, "fl.store_id", alias="mn", dim_param=":rdk"
            )
            rr_raw = (
                session.execute(
                    text(
                        f"""
                    {ret_cte}
                    SELECT COALESCE(mn.name, '未绑定线路') AS gname,
                           COALESCE(SUM(fl.gross_sale_amount), 0) AS gross_dec,
                           COALESCE(SUM(fl.return_amount), 0) AS ret_dec
                    FROM filtered_lines fl
                    {ful_dim_join}
                    GROUP BY gname
                    """
                    ),
                    {**ret_params, "rdk": eff_dim or "route"},
                )
                .mappings()
                .all()
            )
        else:
            rr_raw = (
                session.execute(
                    text(
                        f"""
                    {ret_cte}
                    SELECT c.name AS gname,
                           COALESCE(SUM(fl.gross_sale_amount), 0) AS gross_dec,
                           COALESCE(SUM(fl.return_amount), 0) AS ret_dec
                    FROM filtered_lines fl
                    JOIN std_customers c ON c.customer_id = fl.store_id
                    GROUP BY c.name
                    """
                    ),
                    ret_params,
                )
                .mappings()
                .all()
            )

        for rr in rr_raw:
            gv = round_cents_decimal(Decimal(str(rr["gross_dec"] or 0)))
            rv = round_cents_decimal(Decimal(str(rr["ret_dec"] or 0)))
            if gv <= 0 and rv <= 0:
                continue
            return_rate_ranking.append(
                {
                    "name": str(rr["gname"]),
                    "gross_sales_cents": gv,
                    "returns_cents": rv,
                    "return_rate_pct": safe_ratio_pct(rv, gv),
                }
            )
        return_rate_ranking.sort(
            key=lambda x: (float(x["return_rate_pct"] or 0.0), int(x["returns_cents"])),
            reverse=True,
        )

    deliveries_missing_warehouse_count = (
        0
        if filters.warehouse
        else int(
            session.scalar(
                text(
                    "SELECT COUNT(*) FROM std_deliveries"
                    " WHERE tenant_id = :t AND warehouse_id IS NULL"
                    "   AND business_date >= :ps AND business_date < :pe"
                ),
                {"t": viewer.tenant_id, "ps": filters.period_start, "pe": filters.period_end},
            )
            or 0
        )
    )
    if filters.warehouse:
        disc = _same_session_disclosure(
            session,
            viewer.tenant_id,
            caliber_note=(
                f"{disc.caliber_note}；已按仓库（{filters.warehouse}）筛选出库/盘点/移动明细"
                "（销售订单跨仓不切分，单仓视角下履约率与净发货置空）"
            ),
            dim_key=filters.dim_key,
        )
    if deliveries_missing_warehouse_count > 0:
        disc = _same_session_disclosure(
            session,
            viewer.tenant_id,
            caliber_note=(
                f"{disc.caliber_note}；含 {deliveries_missing_warehouse_count} 张"
                "「仓库未知」交接单据（已保留原单行关联，未虚构仓库）"
            ),
            dim_key=filters.dim_key,
        )

    return TabEnvelope(
        tab="fulfillment",
        meta=_meta(viewer, filters),
        availability=AvailabilityBlock(
            status="ready" if not missing_tables else "partial",
            missing_tables=missing_tables,
            unlock_hint="" if not missing_tables else "部分 L2 仓配或盘点表尚未接入，已按区块展示",
        ),
        data={
            "kpi": {
                "ordered_base_qty": ordered_qty,
                "shipped_base_qty": shipped_qty,
                "evidenced_shipped_base_qty": evidenced_shipped_qty,
                "signed_base_qty": signed_qty,
                "shortage_base_qty": shortage_qty,
                "net_shipped_base_qty": net_shipped_qty,
                "fulfill_rate_pct": fulfill_rate,
                "delivery_coverage_complete": len(uncov_docs) == 0 and has_deliv,
                "covered_order_lines": covered_ol,
                "total_order_lines": total_ol,
                "uncovered_order_count": len(uncov_docs),
                "after_sales_return_base_qty": after_ret_qty,
                "verified_return_received_base_qty": ver_ret_qty,
                "unverified_return_lines": unver_ret_lines,
                "count_diff_items": len(
                    [c for c in count_diffs if c["difference"] not in (None, 0)]
                ),
                "carrier_conflict_count": conflict_count,
                "deliveries_missing_warehouse_count": deliveries_missing_warehouse_count,
                "inventory_moves_count": moves_total_count,
                "adjust_gain_count": adjust_gain_count,
                "adjust_loss_count": adjust_loss_count,
            },
            "blocks": {
                "deliveries_ready": has_deliv,
                "counts_ready": has_counts,
                "moves_ready": has_moves,
            },
            "funnel": funnel,
            "uncovered_orders": uncovered_orders,
            "order_line_fulfillment": order_line_fulfillment,
            "return_rate_ranking": return_rate_ranking[:12],
            "fulfillment_links": vlink_rows,
            "count_differences": count_diffs,
            "inventory_moves": moves,
        },
        disclosure=_disclosure_out(disc, viewer),
    )


# ─────────────────────────────────────────────────────────────────────────────
# Tab 9: Expenses & ROI (费用与投产)
# ─────────────────────────────────────────────────────────────────────────────


def query_expenses_roi(
    session: Session, viewer: ViewerContext, filters: CockpitFilters
) -> TabEnvelope:
    failed = fee_fetch_failed_for_period(
        session, viewer.tenant_id, filters.period_start, filters.period_end
    )
    fee_issue = "期间费用抓取失败，经营费用与费销比待核，请补充费用明细"
    has_fee = not failed and table_has_rows(session, viewer, "std_fee_items")
    has_ledger = table_has_rows(session, viewer, "fin_fee_ledger")
    has_settle = table_has_rows(session, viewer, "std_settlements")
    has_receipts = table_has_rows(session, viewer, "std_bank_receipts")

    disc = _same_session_disclosure(
        session,
        viewer.tenant_id,
        caliber_note=(
            f"费用与投产对账（期间 {filters.period_label}；"
            "未分配到商品的费用严格单列披露，绝不强行均摊；缺回单时标到账待核）"
        ),
        dim_key=filters.dim_key,
    )
    if not (has_fee or has_ledger or has_settle):
        return TabEnvelope(
            tab="expenses-roi",
            meta=_meta(viewer, filters),
            availability=AvailabilityBlock(
                status="locked",
                missing_tables=["std_fee_items", "fin_fee_ledger", "std_settlements"],
                unlock_hint=(
                    fee_issue if failed else "请先导入 L3 费用明细、净额费用台账或渠道结算单解锁"
                ),
            ),
            data={},
            disclosure=_disclosure_out(disc, viewer),
        )

    summary = _compute_period_summary(session, viewer, filters)
    net_sales_opt: int | None = summary["net_sales_cents"]
    fee_rate_applicable = (
        has_fee and (not has_scope_filters(filters)) and (net_sales_opt is not None)
    )

    fee_mix: list[dict[str, Any]] = []
    sku_roi_rows: list[dict[str, Any]] = []
    unallocated_fees: list[dict[str, Any]] = []
    daily_fee_series: list[dict[str, Any]] = []
    total_fee_cents: int | None = 0 if has_fee else None
    unallocated_cents: int | None = 0 if has_fee else None

    if has_fee:
        assert total_fee_cents is not None
        mix_raw = (
            session.execute(
                text(
                    "SELECT charge_type, CAST(COALESCE(SUM(amount_cents), 0) AS BIGINT) AS amt"
                    " FROM v_link_fee_attribution"
                    " WHERE tenant_id = :t AND business_date >= :ps AND business_date < :pe"
                    " GROUP BY charge_type ORDER BY amt DESC"
                ),
                {"t": viewer.tenant_id, "ps": filters.period_start, "pe": filters.period_end},
            )
            .mappings()
            .all()
        )
        for mr in mix_raw:
            amt = int(mr["amt"] or 0)
            total_fee_cents += amt
            fee_mix.append({"label": str(mr["charge_type"]), "value": amt})

        # 按 SKU 汇总净销售额，用于计算单品费销比
        sales_cte, sales_params = _filtered_sales_base_sql(
            viewer, filters, include_cost=False, session=session
        )
        sku_sales_raw = (
            session.execute(
                text(
                    f"""
                {sales_cte}
                SELECT fl.sku, MAX(fl.product_name) AS product_name,
                       COALESCE(SUM(fl.net_amount), 0) AS net_dec
                FROM filtered_lines fl
                WHERE fl.sku IS NOT NULL
                GROUP BY fl.sku
                """
                ),
                sales_params,
            )
            .mappings()
            .all()
        )
        sku_sales_map = {
            str(r["sku"]): (
                str(r["product_name"]),
                round_cents_decimal(Decimal(str(r["net_dec"] or 0))),
            )
            for r in sku_sales_raw
        }

        sku_raw = (
            session.execute(
                text(
                    "SELECT COALESCE(effective_sku, '__UNALLOCATED__') AS sku_key,"
                    "       COUNT(*) AS line_cnt,"
                    "       CAST(COALESCE(SUM(amount_cents), 0) AS BIGINT) AS amt"
                    " FROM v_link_fee_attribution"
                    " WHERE tenant_id = :t AND business_date >= :ps AND business_date < :pe"
                    "   AND (CAST(:sku AS text) IS NULL OR effective_sku IS NULL"
                    "        OR effective_sku = CAST(:sku AS text))"
                    " GROUP BY sku_key ORDER BY amt DESC"
                ),
                {
                    "t": viewer.tenant_id,
                    "ps": filters.period_start,
                    "pe": filters.period_end,
                    "sku": filters.sku,
                },
            )
            .mappings()
            .all()
        )
        sku_scope_ok = not bool(filters.dim_node)
        for sr in sku_raw:
            sk = str(sr["sku_key"])
            amt = int(sr["amt"] or 0)
            if sk == "__UNALLOCATED__":
                unallocated_cents = amt
            else:
                if sk not in sku_sales_map and has_scope_filters(filters):
                    continue
                pname, s_net = sku_sales_map.get(sk, ("", 0))
                sku_roi_rows.append(
                    {
                        "sku": sk,
                        "product_name": pname,
                        "line_count": int(sr["line_cnt"] or 0),
                        "fee_cents": amt,
                        "net_sales_cents": s_net if sku_scope_ok else None,
                        "fee_rate_pct": safe_ratio_pct(amt, s_net) if sku_scope_ok else None,
                    }
                )

        daily_raw = (
            session.execute(
                text(
                    "SELECT business_date::text AS bdate,"
                    "       CAST(COALESCE(SUM(amount_cents), 0) AS BIGINT) AS amt"
                    " FROM v_link_fee_attribution"
                    " WHERE tenant_id = :t AND business_date >= :ps AND business_date < :pe"
                    " GROUP BY business_date ORDER BY business_date"
                ),
                {"t": viewer.tenant_id, "ps": filters.period_start, "pe": filters.period_end},
            )
            .mappings()
            .all()
        )
        daily_fee_series = [
            {"date": str(dr["bdate"]), "amount_cents": int(dr["amt"] or 0)} for dr in daily_raw
        ]

        unalloc_raw = (
            session.execute(
                text(
                    "SELECT doc_no, line_no, charge_type, amount_cents,"
                    "       business_date::text AS bdate"
                    " FROM v_link_fee_attribution"
                    " WHERE tenant_id = :t AND effective_sku IS NULL"
                    "   AND business_date >= :ps AND business_date < :pe"
                    " ORDER BY business_date DESC, doc_no, line_no LIMIT 100"
                ),
                {"t": viewer.tenant_id, "ps": filters.period_start, "pe": filters.period_end},
            )
            .mappings()
            .all()
        )
        for ur in unalloc_raw:
            fdoc = str(ur["doc_no"])
            unallocated_fees.append(
                {
                    "doc_no": fdoc,
                    "detail_url": make_detail_issuer_url(
                        f"evidence:{fdoc}", is_demo=viewer.is_demo
                    ),
                    "line_no": str(ur["line_no"]),
                    "charge_type": str(ur["charge_type"]),
                    "amount_cents": int(ur["amount_cents"]),
                    "business_date": str(ur["bdate"]),
                }
            )

    is_whole_months = is_whole_calendar_months(filters.period_start, filters.period_end)
    ledger_period_applicable = is_whole_months
    ledger_period_note = (
        ""
        if is_whole_months
        else "厂家返利台账按自然月建账；半月或非整月筛选下应收/已收/实冲汇总置空，避免跨半月失真"
    )
    ledger_rows: list[dict[str, Any]] = []
    ledger_totals: dict[str, int | None] = {
        "receivable_cents": 0 if (has_ledger and is_whole_months) else None,
        "received_cents": 0 if (has_ledger and is_whole_months) else None,
        "confirmed_comp_cents": 0 if (has_ledger and is_whole_months) else None,
        "advanced_cents": 0 if (has_ledger and is_whole_months) else None,
        "cost_offset_cents": 0 if (has_ledger and is_whole_months) else None,
    }
    if has_ledger:
        p_start_ym = filters.period_start[:7]
        p_end_ym = filters.as_of_date[:7]
        l_raw = (
            session.execute(
                text(
                    "SELECT period, counterparty, item_name, receivable_cents, received_cents,"
                    "       confirmed_comp_cents, advanced_cents, cost_offset_cents,"
                    "       evidence_status"
                    " FROM fin_fee_ledger"
                    " WHERE tenant_id = :t AND period >= :pstart AND period <= :pend"
                    " ORDER BY period DESC, counterparty, item_name"
                ),
                {"t": viewer.tenant_id, "pstart": p_start_ym, "pend": p_end_ym},
            )
            .mappings()
            .all()
        )
        for lr in l_raw:
            row_d: dict[str, Any] = {
                "period": str(lr["period"]),
                "counterparty": str(lr["counterparty"]),
                "item_name": str(lr["item_name"]),
                "receivable_cents": int(lr["receivable_cents"]),
                "received_cents": int(lr["received_cents"]),
                "confirmed_comp_cents": int(lr["confirmed_comp_cents"]),
                "advanced_cents": int(lr["advanced_cents"]),
                "cost_offset_cents": int(lr["cost_offset_cents"]),
                "evidence_status": str(lr["evidence_status"]),
            }
            if is_whole_months:
                for k in ledger_totals:
                    cur_val = ledger_totals[k]
                    ledger_totals[k] = (cur_val or 0) + int(lr[k])
            ledger_rows.append(row_d)

    settlements = _settlement_rows_with_links(session, viewer, filters) if has_settle else []
    bank_receipts_count: int | None = None
    bank_receipts_total_cents: int | None = None
    if has_receipts:
        br_row = (
            session.execute(
                text(
                    "SELECT COUNT(*) AS cnt,"
                    "       CAST(COALESCE(SUM(amount_cents), 0) AS BIGINT) AS total_cents"
                    " FROM std_bank_receipts"
                    " WHERE tenant_id = :t"
                    "   AND business_date >= :ps AND business_date < :pe"
                ),
                {"t": viewer.tenant_id, "ps": filters.period_start, "pe": filters.period_end},
            )
            .mappings()
            .one()
        )
        bank_receipts_count = int(br_row["cnt"] or 0)
        bank_receipts_total_cents = int(br_row["total_cents"] or 0)
    missing_tables = []
    if not has_fee:
        missing_tables.append("std_fee_items")
    if not has_ledger:
        missing_tables.append("fin_fee_ledger")
    if not has_settle:
        missing_tables.append("std_settlements")
    if not has_receipts:
        missing_tables.append("std_bank_receipts")

    sku_roi_scope_note = (
        ""
        if not bool(filters.dim_node)
        else "费用无门店/线路维度，按节点筛选时仅列全司单品费用，不拼接局部净销"
    )
    return TabEnvelope(
        tab="expenses-roi",
        meta=_meta(viewer, filters),
        availability=AvailabilityBlock(
            status="ready" if not missing_tables else "partial",
            missing_tables=missing_tables,
            unlock_hint=fee_issue
            if failed
            else ""
            if not missing_tables
            else "缺银行回单时仅到账显示「到账待核」，不影响结算与费用明细展示",
        ),
        data={
            "kpi": {
                "total_fee_cents": total_fee_cents,
                "fee_total_scope": "company",
                "fee_rate_applicable": fee_rate_applicable,
                "fee_rate_pct": (
                    safe_ratio_pct(total_fee_cents, net_sales_opt)
                    if (
                        fee_rate_applicable
                        and total_fee_cents is not None
                        and net_sales_opt is not None
                    )
                    else None
                ),
                "unallocated_fee_cents": unallocated_cents,
                "net_sales_cents": net_sales_opt,
                "bank_receipts_count": bank_receipts_count,
                "bank_receipts_total_cents": bank_receipts_total_cents,
                "ledger_period_applicable": ledger_period_applicable,
                **ledger_totals,
            },
            "blocks": {
                "fees_ready": has_fee,
                "ledger_ready": has_ledger,
                "settlements_ready": has_settle,
                "receipts_ready": has_receipts,
            },
            "fee_mix": fee_mix,
            "daily_fee_series": daily_fee_series,
            "sku_roi": sku_roi_rows,
            "sku_roi_scope_note": sku_roi_scope_note,
            "ledger_period_note": ledger_period_note,
            "unallocated_fees": unallocated_fees,
            "ledger_entries": ledger_rows,
            "settlements": settlements,
        },
        disclosure=_disclosure_out(disc, viewer),
    )
