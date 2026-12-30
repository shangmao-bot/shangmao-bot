"""驾驶舱 Tab 1 总览查询（含标准模式、仅单头模式、部分口径降级模式与无明细模式）。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.cockpit_auth import (
    COST_VISIBLE_ROLES,
    FINANCE_ROLES,
    STAFF_ROLE_SET,
    ViewerContext,
)
from shangmao.api.cockpit_queries_core import (
    _STORE_LATEST_ROUTE_CTE,
    CockpitFilters,
    _compute_delivery_timeliness,
    _compute_period_summary,
    _date_in_period,
    _dim_filter_join_and_where,
    _disclosure_out,
    _filtered_sales_base_sql,
    _has_header_only_orders,
    _has_order_route_names,
    _has_orders_without_lines,
    _has_partial_scope_data,
    _has_raw_order_salesperson,
    _l1_ready,
    _meta,
    _month_in_period,
    _pending_order_totals,
    _pick_num_or_none,
    _sales_cust_scope_sql,
    compute_period_gp2_components,
    has_scope_filters,
    is_whole_calendar_months,
    make_detail_issuer_url,
    safe_ratio_pct,
    table_has_rows,
)
from shangmao.api.cockpit_schemas import AvailabilityBlock, TabEnvelope
from shangmao.money import round_cents_decimal
from shangmao.ontology.concepts import (
    Disclosure,
    _same_session_disclosure,
    dead_lot_applies_as_of,
    distribution_and_active_skus,
    reorder_cycle_alerts,
    stock_health_alerts,
    store_lifecycle,
)
from shangmao.ontology.primitives import ambiguous_sales_line_count, run_primitive
from shangmao.reconcile.daily_rollup import can_use_daily_rollup
from shangmao.reconcile.metrics import fee_fetch_failed_for_period
from shangmao.reconcile.snapshots import balance_snapshot, inventory_rows_sql
from shangmao.targets.models import classify_target_period, month_bounds_for_date
from shangmao.targets.service import query_overview_target_banner

# ─────────────────────────────────────────────────────────────────────────────
# Tab 1: Overview (总览)
# ─────────────────────────────────────────────────────────────────────────────


def _query_header_only_overview(
    session: Session,
    viewer: ViewerContext,
    filters: CockpitFilters,
    disc: Disclosure,
) -> TabEnvelope:
    """单头模式总览（全量 SQL 聚合全部符合条件的单头，明细列表分页最多 100 条）。"""
    scope_sql = _sales_cust_scope_sql(
        viewer, "COALESCE(o.delivery_store_id, o.billing_customer_id)"
    )
    agg = (
        session.execute(
            text(
                "SELECT COUNT(*) AS total_count,"
                "       COUNT(*) FILTER ("
                "         WHERE o.order_status IN ('confirmed', 'header_only')"
                "       ) AS confirmed_count,"
                "       COALESCE("
                "         SUM(o.header_order_amount_cents)"
                "           FILTER (WHERE o.order_status IN ('confirmed', 'header_only')),"
                "         0"
                "       ) AS total_amount_cents,"
                "       COUNT(o.header_order_amount_cents)"
                "         FILTER (WHERE o.order_status IN ('confirmed', 'header_only'))"
                "         AS priced_count,"
                "       COUNT(*) FILTER ("
                "         WHERE o.order_status IN ('confirmed', 'header_only')"
                "           AND o.header_order_amount_cents IS NULL"
                "       ) AS missing_amount_count,"
                "       COUNT(*) FILTER (WHERE o.order_status = 'pending_confirmation')"
                "         AS pending_count,"
                "       COUNT(o.header_order_amount_cents)"
                "         FILTER (WHERE o.order_status = 'pending_confirmation')"
                "         AS pending_priced_count,"
                "       COALESCE("
                "         SUM(o.header_order_amount_cents)"
                "           FILTER (WHERE o.order_status = 'pending_confirmation'),"
                "         0"
                "       ) AS pending_amount_cents,"
                "       COUNT(DISTINCT o.billing_customer_id)"
                "         FILTER (WHERE o.order_status IN ('confirmed', 'header_only'))"
                "         AS active_store_count"
                " FROM std_sales_orders o"
                " WHERE o.tenant_id = :t"
                "   AND o.business_date >= :ps AND o.business_date < :pe"
                + scope_sql
            ),
            {"t": viewer.tenant_id, "ps": filters.period_start, "pe": filters.period_end},
        )
        .mappings()
        .one()
    )
    total_count = int(agg["total_count"] or 0)
    confirmed_count = int(agg["confirmed_count"] or 0)
    priced_count = int(agg["priced_count"] or 0)
    miss_amt_cnt = int(agg["missing_amount_count"] or 0)
    pending_count = int(agg["pending_count"] or 0)
    pending_priced_count = int(agg["pending_priced_count"] or 0)
    pending_amt_cents: int | None = (
        int(agg["pending_amount_cents"] or 0)
        if (pending_count > 0 and pending_priced_count > 0)
        else None
    )
    active_store_count = int(agg["active_store_count"] or 0)
    hdr_amt_total: int | None = (
        int(agg["total_amount_cents"] or 0) if priced_count > 0 else None
    )

    hdr_rows = (
        session.execute(
            text(
                "SELECT o.doc_no, o.business_date::text AS bdate, c.customer_id,"
                "       c.name AS customer_name, o.header_order_amount_cents,"
                "       o.header_amount_source, o.order_status"
                " FROM std_sales_orders o"
                " JOIN std_customers c ON c.customer_id = o.billing_customer_id"
                " WHERE o.tenant_id = :t"
                "   AND o.business_date >= :ps AND o.business_date < :pe"
                + scope_sql
                + " ORDER BY o.business_date DESC, o.doc_no LIMIT 100"
            ),
            {"t": viewer.tenant_id, "ps": filters.period_start, "pe": filters.period_end},
        )
        .mappings()
        .all()
    )
    header_orders = [
        {
            "doc_no": str(r["doc_no"]),
            "detail_url": make_detail_issuer_url(
                f"sales_order:{r['doc_no']}", is_demo=viewer.is_demo
            ),
            "business_date": str(r["bdate"]),
            "customer_name": str(r["customer_name"]),
            "header_order_amount_cents": (
                int(r["header_order_amount_cents"])
                if r["header_order_amount_cents"] is not None
                else None
            ),
            "header_amount_source": r["header_amount_source"],
            "order_status": str(r["order_status"] or "header_only"),
        }
        for r in hdr_rows
    ]

    exec_records: list[dict[str, Any]] = []
    if viewer.role in STAFF_ROLE_SET:
        extra_raw = (
            session.execute(
                text(
                    "SELECT doc_type, COUNT(*) AS cnt"
                    " FROM raw_documents"
                    " WHERE tenant_id = :t"
                    "   AND doc_type IN ("
                    "     'qince_visit', 'qince_daily', 'qince_delivery_header',"
                    "     'qince_monthly_report'"
                    "   )"
                    " GROUP BY doc_type ORDER BY doc_type"
                ),
                {"t": viewer.tenant_id},
            )
            .mappings()
            .all()
        )
        type_labels = {
            "qince_visit": ("团队拜访记录", "执行记录，不代表成交或净销售"),
            "qince_daily": ("团队工作日报", "提交人数与出勤核对，不代表成交"),
            "qince_delivery_header": (
                "发货单单头快照",
                "含发货单号、订单号与发货金额，当前表头缺 SKU",
            ),
            "qince_monthly_report": (
                "期间月报快照",
                "保留原始月报/员工×客户×商品粒度，不可拆作单笔原单",
            ),
        }
        for er in extra_raw:
            dt = str(er["doc_type"])
            title, note = type_labels.get(dt, (dt, "辅助来源记录"))
            exec_records.append(
                {
                    "doc_type": dt,
                    "title": title,
                    "row_count": int(er["cnt"] or 0),
                    "note": note,
                }
            )

    capability_notes = [
        (
            "可回答：期间直营订单单头数、逐单订货金额（可点开 /d 原单）"
            "及拜访/日报/发货单头/月报等执行覆盖。"
        ),
        (
            "待核项：因缺少销售商品明细行（std_sales_order_lines）及退货凭据，"
            "期间净销售额、销退金额、实发基础量、签收与毛利均标为待核。"
        ),
    ]
    if hdr_amt_total is not None and miss_amt_cnt == 0:
        amt_desc = f"单头订货总额 {hdr_amt_total / 100:.2f} 元"
    elif hdr_amt_total is not None:
        amt_desc = (
            f"已填单头订货额 {hdr_amt_total / 100:.2f} 元（另有 {miss_amt_cnt} 单金额待核）"
        )
    else:
        amt_desc = "单头订货金额待核"

    if pending_count > 0:
        pend_amt_txt = (
            f"{pending_amt_cents / 100:.2f} 元"
            if pending_amt_cents is not None
            else "金额待核"
        )
        pending_suffix = f"，另含 {pending_count} 单待审批（{pend_amt_txt}，未计入订货总额）"
    else:
        pending_suffix = ""
    verdict = (
        f"期间 {filters.period_label}："
        f"已接入 {confirmed_count} 张已确认直营订单单头（{amt_desc}{pending_suffix}）；"
        "缺商品明细行与退货凭据，净销售额、实发与毛利均待核。"
    )
    term_base = int(
        session.scalar(
            text(
                "SELECT COUNT(*) FROM std_customers"
                " WHERE tenant_id = :t AND customer_role = 'terminal'"
            ),
            {"t": viewer.tenant_id},
        )
        or 0
    )
    return TabEnvelope(
        tab="overview",
        meta=_meta(viewer, filters),
        availability=AvailabilityBlock(
            status="partial",
            missing_tables=["std_sales_order_lines"],
            unlock_hint="当前仅接入订单单头（可查订货额与执行记录）；补导销售商品明细行后可解锁净销售与周度/商品分析",
        ),
        data={
            "mode": "header_only",
            "verdict": verdict,
            "kpi": {
                "gross_sales_cents": None,
                "returns_cents": None,
                "net_sales_cents": None,
                "return_rate_pct": None,
                "valid_order_count": confirmed_count,
                "header_order_count": total_count,
                "header_order_amount_cents": hdr_amt_total,
                "missing_header_amount_count": miss_amt_cnt,
                "pending_header_order_count": pending_count,
                "pending_header_order_amount_cents": pending_amt_cents,
                "active_store_count": active_store_count,
                "active_sku_count": 0,
            },
            "header_orders": header_orders,
            "header_orders_truncated": total_count > len(header_orders),
            "header_orders_display_limit": 100,
            "execution_records": exec_records,
            "capability_notes": capability_notes,
            "distribution_summary": {
                "terminal_base_count": term_base,
                "ordered_terminal_count": active_store_count,
                "distribution_rate": 0.0,
                "active_sku_count": 0,
            },
            "modules": [
                {
                    "id": "l1_header_orders",
                    "title": "L1 单头订货证据",
                    "stage": "L1",
                    "status": "ready",
                },
                {
                    "id": "l1_sales_lines",
                    "title": "L1 商品明细与净销售",
                    "stage": "L1",
                    "status": "locked",
                },
            ],
            "route_distribution": [],
            "distribution_mode": "header_only",
            "effective_dim_key": None,
            "alerts": [
                {
                    "level": "warn",
                    "title": "当前账套仅有订单单头，缺少商品明细行",
                    "detail": "点击下方单号可核对单头「订货金额」，净销售与商品分析均已设为待核",
                    "tab": "overview",
                }
            ],
        },
        disclosure=_disclosure_out(disc, viewer),
    )



def _query_partial_scope_overview(
    session: Session,
    viewer: ViewerContext,
    filters: CockpitFilters,
    disc: Disclosure,
) -> TabEnvelope:
    """最小单表起步模式总览（纯库存 / 发货单 / 月报 / 云收银），按所选期间过滤带日期表。"""
    inventory = inventory_rows_sql(session, date.fromisoformat(filters.as_of_date))
    snap_rows = (
        session.execute(
            text(
                f"WITH latest AS ({inventory}) "
                "SELECT s.snapshot_date::text AS snapshot_date, w.name AS warehouse_name,"
                " p.sku, p.name AS product_name, s.on_hand, s.allocated, s.available"
                " FROM latest s"
                " JOIN std_warehouses w ON w.warehouse_id = s.warehouse_id"
                " JOIN std_products p ON p.product_id = s.product_id"
                " ORDER BY warehouse_name, sku LIMIT 100"
            ),
            {"t": viewer.tenant_id, "as_of": filters.as_of_date},
        )
        .mappings()
        .all()
    )
    stock_items = [
        {
            "snapshot_date": str(r["snapshot_date"]),
            "warehouse_name": str(r["warehouse_name"]),
            "sku": str(r["sku"]),
            "product_name": str(r["product_name"]),
            "on_hand": float(Decimal(str(r["on_hand"]))),
            "allocated": float(Decimal(str(r["allocated"]))),
            "available": (
                float(Decimal(str(r["available"]))) if r["available"] is not None else None
            ),
        }
        for r in snap_rows
    ]

    delivery_headers: list[dict[str, Any]] = []
    monthly_reports: list[dict[str, Any]] = []
    pos_stock_items: list[dict[str, Any]] = []
    pos_outbounds: list[dict[str, Any]] = []
    sales_summaries: list[dict[str, Any]] = []
    unfiltered_period_counts = {
        "qince_delivery_header": 0,
        "qince_monthly_report": 0,
        "lakala_pos_outbound": 0,
        "lakala_sales_summary": 0,
    }
    if viewer.role in STAFF_ROLE_SET:
        raw_docs = (
            session.execute(
                text(
                    "SELECT doc_type, payload"
                    " FROM raw_documents"
                    " WHERE tenant_id = :t"
                    "   AND doc_type IN ("
                    "     'qince_delivery_header', 'qince_monthly_report',"
                    "     'lakala_pos_product_stock', 'lakala_pos_outbound',"
                    "     'lakala_sales_summary', 'zhoupu_inventory_raw'"
                    "   )"
                    " ORDER BY id LIMIT 500"
                ),
                {"t": viewer.tenant_id},
            )
            .mappings()
            .all()
        )
        ps = filters.period_start
        pe = filters.period_end
        for rd in raw_docs:
            dt = str(rd["doc_type"])
            pl = dict(rd["payload"] or {})
            if dt == "qince_delivery_header":
                unfiltered_period_counts["qince_delivery_header"] += 1
                d_val = (
                    pl.get("发货日期") or pl.get("发货时间") or pl.get("business_date") or ""
                )
                if _date_in_period(d_val, ps, pe):
                    delivery_headers.append(pl)
            elif dt == "qince_monthly_report":
                unfiltered_period_counts["qince_monthly_report"] += 1
                m_val = pl.get("月份") or pl.get("统计月份") or pl.get("month") or ""
                if _month_in_period(m_val, ps, pe):
                    monthly_reports.append(pl)
            elif dt == "lakala_pos_product_stock":
                pos_stock_items.append(pl)
            elif dt == "lakala_pos_outbound":
                unfiltered_period_counts["lakala_pos_outbound"] += 1
                o_val = (
                    pl.get("创建时间")
                    or pl.get("出库时间")
                    or pl.get("出库日期")
                    or pl.get("business_date")
                    or ""
                )
                if _date_in_period(o_val, ps, pe):
                    pos_outbounds.append(pl)
            elif dt == "lakala_sales_summary":
                unfiltered_period_counts["lakala_sales_summary"] += 1
                s_val = (
                    pl.get("日期")
                    or pl.get("业务日期")
                    or pl.get("统计日期")
                    or pl.get("date")
                    or ""
                )
                if _date_in_period(s_val, ps, pe):
                    sales_summaries.append(pl)
            elif dt == "zhoupu_inventory_raw":
                oh_v = _pick_num_or_none(pl, ("实物库存", "现存量", "physicalQuantity"))
                al_v = _pick_num_or_none(pl, ("占用库存", "锁定库存", "allocated"))
                av_v = _pick_num_or_none(pl, ("可售库存", "可用库存", "availableQuantity"))
                stock_items.append(
                    {
                        "snapshot_date": str(pl.get("快照日期") or pl.get("查询日期") or "—"),
                        "warehouse_name": str(pl.get("仓库") or pl.get("仓库名称") or "仓库待核"),
                        "sku": str(
                            pl.get("商品编码") or pl.get("条码") or pl.get("goodsId") or ""
                        ),
                        "product_name": str(pl.get("商品名称") or pl.get("goodsName") or ""),
                        "on_hand": oh_v,
                        "allocated": al_v,
                        "available": av_v,
                    }
                )

    scope_parts: list[str] = []
    capability_notes: list[str] = []
    stock_dates = sorted({str(x["snapshot_date"]) for x in stock_items if x.get("snapshot_date")})
    if stock_items:
        sdate_desc = "、".join(stock_dates) if stock_dates else "未知"
        scope_parts.append(f"库存快照 {len(stock_items)} 条（快照日 {sdate_desc}）")
        capability_notes.append(
            f"当前已接入库存查询（时点快照，快照日 {sdate_desc}，非期间累加）："
            "可核对实物库存、占用库存与可售库存（0 保留为 0，缺列标待核）。"
        )
    if delivery_headers or unfiltered_period_counts["qince_delivery_header"] > 0:
        other_d = unfiltered_period_counts["qince_delivery_header"] - len(delivery_headers)
        tail_d = (
            f"（当前期间 0 条，另有其他期间 {other_d} 条）"
            if (not delivery_headers and other_d > 0)
            else ""
        )
        scope_parts.append(f"发货单头 {len(delivery_headers)} 条{tail_d}")
        capability_notes.append(
            "当前已接入勤策发货单单头（已按所选期间过滤发货日期，"
            "保留订单号与发货金额，缺 SKU 不拆商品行）。"
        )
    if monthly_reports or unfiltered_period_counts["qince_monthly_report"] > 0:
        other_m = unfiltered_period_counts["qince_monthly_report"] - len(monthly_reports)
        tail_m = (
            f"（当前期间 0 条，另有其他期间 {other_m} 条）"
            if (not monthly_reports and other_m > 0)
            else ""
        )
        scope_parts.append(f"月报汇总 {len(monthly_reports)} 条{tail_m}")
        capability_notes.append(
            "当前已接入勤策月报汇总（已按所选期间月份过滤，严格保留月报粒度，不拆作逐笔交易）。"
        )
    if (
        pos_stock_items
        or pos_outbounds
        or sales_summaries
        or unfiltered_period_counts["lakala_pos_outbound"] > 0
        or unfiltered_period_counts["lakala_sales_summary"] > 0
    ):
        scope_parts.append(
            f"云收银库存 {len(pos_stock_items)}（时点快照）/ 期内出库 {len(pos_outbounds)}"
            f" / 期内汇总 {len(sales_summaries)}"
        )
        capability_notes.append(
            "当前已接入拉卡拉云收银商品库存（时点快照）、仓储出库（按创建时间过滤期间）"
            "及官方销售汇总（按日期过滤期间）；未接云掌柜 B2B 订单与交接单，不虚构仓库或原单。"
        )
    capability_notes.append(
        "待核项：因尚未导入带商品明细的销售单与售后退单，"
        "期间退前/净销售额、退货率与毛利保持待核。"
    )

    verdict = (
        f"最小单表模式（{'；'.join(scope_parts) or '局部原始快照'}）："
        f"期间 {filters.period_label} 已在当前已有报表范围内开放核查，"
        "未导出的销售明细、销退与毛利严格标待核。"
    )
    return TabEnvelope(
        tab="overview",
        meta=_meta(viewer, filters),
        availability=AvailabilityBlock(
            status="partial",
            missing_tables=["std_sales_orders", "std_sales_order_lines"],
            unlock_hint="当前按已有报表粒度展示；补充导出销售明细与退货凭据后，自动解锁总览净销售、周度、商品与毛利分析",
        ),
        data={
            "mode": "partial_scope",
            "verdict": verdict,
            "kpi": {
                "gross_sales_cents": None,
                "returns_cents": None,
                "net_sales_cents": None,
                "return_rate_pct": None,
                "stock_row_count": len(stock_items),
                "stock_snapshot_dates": stock_dates,
                "delivery_header_count": len(delivery_headers),
                "monthly_report_count": len(monthly_reports),
                "pos_stock_count": len(pos_stock_items),
                "pos_outbound_count": len(pos_outbounds),
                "sales_summary_count": len(sales_summaries),
                "unfiltered_counts": unfiltered_period_counts,
            },
            "stock_items": stock_items[:50],
            "delivery_headers": delivery_headers[:50],
            "monthly_reports": monthly_reports[:50],
            "pos_stock_items": pos_stock_items[:50],
            "pos_outbounds": pos_outbounds[:50],
            "sales_summaries": sales_summaries[:50],
            "capability_notes": capability_notes,
            "modules": [
                {
                    "id": "partial_scope",
                    "title": "已有报表范围",
                    "stage": "L1",
                    "status": "ready",
                },
                {
                    "id": "l1_sales_lines",
                    "title": "销售明细与净销",
                    "stage": "L1",
                    "status": "locked",
                },
            ],
            "alerts": [
                {
                    "level": "info",
                    "title": "当前为最小单表起步模式",
                    "detail": "；".join(capability_notes),
                    "tab": "overview",
                }
            ],
        },
        disclosure=_disclosure_out(disc, viewer),
    )


def _query_orders_without_lines_overview(
    session: Session,
    viewer: ViewerContext,
    filters: CockpitFilters,
    disc: Disclosure,
) -> TabEnvelope:
    """全行待核/待财务确认/挂起隔离导致无正式销售行时的三态经营总览（严禁报 0.00 / 成本齐全）。"""
    is_staff = viewer.role in STAFF_ROLE_SET
    can_cost = viewer.role in COST_VISIBLE_ROLES
    pend_cnt, pend_amt = _pending_order_totals(session, viewer, filters)

    kpi: dict[str, Any] = {
        "gross_sales_cents": None,
        "returns_cents": None,
        "net_sales_cents": None,
        "return_rate_pct": None,
        "return_coverage_status": "pending",
        "return_coverage_missing_dates": [],
        "return_coverage_note": (
            "当前期间尚无已确认销售明细行（订单均处于待确认、歧义待核或挂起隔离状态），"
            "退前毛销售、销退与净销售额均保持待核"
        ),
        "pending_confirmation_order_count": pend_cnt,
        "pending_confirmation_amount_cents": pend_amt,
        "valid_order_count": 0,
        "active_store_count": 0,
        "active_sku_count": 0,
    }
    if can_cost:
        kpi.update(
            {
                "gross_profit_one_cents": None,
                "gross_margin_one_pct": None,
                "covered_cost_rows": 0,
                "total_cost_rows": 0,
                "cost_coverage_status": "none",
                "missing_cost_rows": 0,
                "missing_cost_revenue_cents": 0,
                "covered_sales_cents": 0,
                "confirmed_cost_cents": 0,
                "gp1_rounding_diff_cents": 0,
            }
        )

    alerts: list[dict[str, Any]] = [
        {
            "level": "warn",
            "title": "尚无已确认销售明细行，销售与毛利指标待核",
            "detail": (
                "当前订单全部处于待财务确认、同单同品歧义挂起或未解挂隔离状态，"
                "绝不按 ¥0.00 或成本齐全展示"
            ),
            "tab": "overview",
        }
    ]
    if pend_cnt > 0:
        alerts.append(
            {
                "level": "info",
                "title": f"待财务确认或歧义待核订单 {pend_cnt} 单",
                "detail": (
                    f"涉及计划金额 {pend_amt / 100:.2f} 元已单列，未计入已确认销售"
                    if pend_amt is not None else "金额待核，未计入已确认销售"
                ),
                "tab": "overview",
            }
        )
    if is_staff and disc.quarantine_pending_rows and disc.quarantine_pending_rows > 0:
        q_amt_txt = (
            f"涉及金额 {disc.quarantine_pending_amount_cents / 100:.2f} 元"
            if disc.quarantine_pending_amount_cents is not None
            else "涉及金额待核"
        )
        alerts.append(
            {
                "level": "danger",
                "title": f"待归属挂起区 {disc.quarantine_pending_rows} 行待解挂",
                "detail": f"{q_amt_txt}未计入指标",
                "tab": "data-ontology",
            }
        )
    if is_staff:
        amb_cnt = ambiguous_sales_line_count(
            session, viewer.tenant_id, filters.period_start, filters.period_end,
            sku=filters.sku, category=filters.category, dim_key=filters.dim_key,
            node=filters.dim_node,
            as_of=filters.as_of_date if filters.dimension_as_of == "current" else None,
        )
        if amb_cnt > 0:
            alerts.append(
                {
                    "level": "warn",
                    "title": f"待核同单同品无行号记录 {amb_cnt} 条",
                    "detail": "原表同单同 SKU 缺行号或结算单号，已整组待核未计入已确认销售",
                    "tab": "data-ontology",
                }
            )

    verdict = (
        f"期间 {filters.period_label}："
        "尚无已确认销售明细行（当前订单处于待财务确认、歧义待核或挂起状态），"
        "退前毛销售、销退、净销售额与毛利一均保持待核。"
    )
    return TabEnvelope(
        tab="overview",
        meta=_meta(viewer, filters),
        availability=AvailabilityBlock(
            status="partial",
            missing_tables=["std_sales_order_lines"],
            unlock_hint=(
                "当前订单均处于待财务确认、同单同品歧义待核或挂起状态，无已确认销售明细行；"
                "请完成解挂或核实后查看正式销售与毛利"
            ),
        ),
        data={
            "verdict": verdict,
            "kpi": kpi,
            "distribution_summary": {"distribution_rate": None, "terminal_base_count": 0},
            "lifecycle_summary": {},
            "stock_summary": None,
            "modules": [
                {"id": "l1_sales", "title": "L1 销存店基线", "stage": "L1", "status": "partial"},
            ],
            "route_distribution": [],
            "distribution_mode": "top_stores",
            "effective_dim_key": filters.dim_key,
            "alerts": alerts,
        },
        disclosure=_disclosure_out(disc, viewer),
    )



def query_overview(
    session: Session, viewer: ViewerContext, filters: CockpitFilters
) -> TabEnvelope:
    l1_ok, missing = _l1_ready(session, viewer)
    disc = _same_session_disclosure(
        session,
        viewer.tenant_id,
        caliber_note=(
            f"经营总览（期间 {filters.period_label}；单事实域净销售口径）"
            + (
                f"；{filters.default_period_fallback_note}"
                if filters.default_period_fallback_note
                else ""
            )
        ),
        dim_key=filters.dim_key,
    )
    if not l1_ok:
        if _has_header_only_orders(session, viewer):
            return _query_header_only_overview(session, viewer, filters, disc)
        if _has_orders_without_lines(session, viewer):
            return _query_orders_without_lines_overview(session, viewer, filters, disc)
        if _has_partial_scope_data(session, viewer):
            return _query_partial_scope_overview(session, viewer, filters, disc)
        return TabEnvelope(
            tab="overview",
            meta=_meta(viewer, filters),
            availability=AvailabilityBlock(
                status="locked",
                missing_tables=missing,
                unlock_hint=(
                    "请先导入客户、销售单与销售行三张基础表："
                    "smb import <目录> --tenant <租户>"
                ),
            ),
            data={},
            disclosure=_disclosure_out(disc, viewer),
        )

    kpi = _compute_period_summary(session, viewer, filters)
    is_staff = viewer.role in STAFF_ROLE_SET
    can_cost = viewer.role in COST_VISIBLE_ROLES

    # 条件叠加 L3（仅 boss/finance/admin；范围筛选或非整月期间禁止混入公司级按月台账）
    scope_filtered = has_scope_filters(filters)
    whole_months = is_whole_calendar_months(
        filters.period_start, filters.period_end, filters.as_of_date
    )
    gp2_applicable = (not scope_filtered) and whole_months
    has_ledger = can_cost and table_has_rows(session, viewer, "fin_fee_ledger")
    has_ar = can_cost and table_has_rows(session, viewer, "std_ar_snapshots")
    gp1_val = kpi.get("gross_profit_one_cents")
    if has_ledger:
        kpi["gp2_applicable"] = gp2_applicable and (gp1_val is not None)
    if has_ledger and gp2_applicable and gp1_val is not None:
        _, _, gp2, offset = compute_period_gp2_components(
            session,
            viewer.tenant_id,
            filters.period_start,
            filters.as_of_date,
            int(gp1_val),
        )
        kpi["gross_profit_two_cents"] = gp2
        kpi["cost_offset_cents"] = offset
    if has_ar:

        edition = balance_snapshot(session, viewer.tenant_id, filters.as_of_date)
        kpi.update(edition.fields())
        kpi["ar_balance_cents"] = edition.current
        kpi["ar_snapshot_date"] = kpi["ar_latest_date"]

    # 维度/线路分布，缺维度时降级为 TOP 终端门店分布
    eff_dim = filters.dim_key
    if not eff_dim:
        has_route = session.scalar(
            text(
                "SELECT 1 FROM ont_entity_dimension_bindings"
                " WHERE tenant_id = :t AND dim_key = 'route' LIMIT 1"
            ),
            {"t": viewer.tenant_id},
        )
        if has_route:
            eff_dim = "route"

    route_dist: list[dict[str, Any]] = []
    dist_mode = "dimension"
    ret_cov_ok = kpi.get("return_coverage_status") == "complete"
    if not ret_cov_ok:
        route_dist = []
        if not eff_dim:
            dist_mode = "top_stores"
    elif eff_dim:
        prim = run_primitive(
            session,
            viewer.tenant_id,
            "net_sales_cents",
            period=(filters.period_start, filters.period_end),
            group_by_dim=eff_dim,
            filter_dim_node=filters.dim_node,
            entity_filter=filters.sku,
            product_category=filters.category,
            dimension_as_of=filters.dimension_as_of,
            as_of_date=filters.as_of_date,
        )
        route_dist = [
            {
                "code": r["node_code"],
                "name": r["node_name"],
                "net_sales_cents": int(r["value"]),
                "row_count": int(r["row_count"]),
            }
            for r in sorted(
                (x for x in prim.rows if x["value"] is not None),
                key=lambda x: int(x["value"]),
                reverse=True,
            )
        ]
        if prim.disclosure:
            disc = prim.disclosure
    else:
        use_ru_dist = can_use_daily_rollup(
            session,
            viewer.tenant_id,
            include_cost=False,
            has_product_filter=bool(filters.sku or filters.category),
        )
        if _has_order_route_names(session, viewer):
            dist_mode = "order_route"
            if use_ru_dist:
                dim_join_ru, dim_where_ru = _dim_filter_join_and_where(
                    filters, "ru.customer_id", "ru.business_date"
                )
                ru_params = {
                    "t": viewer.tenant_id,
                    "ps": filters.period_start,
                    "pe": filters.period_end,
                    "as_of": filters.as_of_date,
                    "dk": filters.dim_key,
                    "dnode": filters.dim_node,
                    "skey": filters.store_key,
                }
                rrows = session.execute(
                    text(
                        f"""
                        WITH {_STORE_LATEST_ROUTE_CTE},
                        fl_store_agg AS MATERIALIZED (
                            SELECT ru.customer_id AS store_id,
                                   NULLIF(ru.route_name_key, '') AS route_name,
                                   SUM(ru.sale_order_count) AS order_cnt,
                                   SUM(ru.net_sales_dec) AS net_dec
                            FROM rpt_daily_store_sales ru
                            {dim_join_ru}
                            WHERE ru.tenant_id = :t
                              AND ru.business_date >= CAST(:ps AS date)
                              AND ru.business_date < CAST(:pe AS date)
                              AND ru.has_non_gift_line
                              {dim_where_ru}
                              {_sales_cust_scope_sql(viewer, "ru.customer_id")}
                            GROUP BY ru.customer_id, NULLIF(ru.route_name_key, '')
                        )
                        SELECT COALESCE(
                                   a.route_name,
                                   sr.route_name,
                                   '未填区域'
                               ) AS route_label,
                               SUM(a.order_cnt) AS order_cnt,
                               SUM(a.net_dec) AS net_dec
                        FROM fl_store_agg a
                        LEFT JOIN store_latest_route sr
                          ON a.route_name IS NULL AND sr.store_id = a.store_id
                        GROUP BY route_label
                        ORDER BY net_dec DESC
                        LIMIT 12
                        """
                    ),
                    ru_params,
                ).mappings().all()
            else:
                cte, params = _filtered_sales_base_sql(
                    viewer, filters, include_cost=False, session=session
                )
                rrows = session.execute(
                    text(
                        f"""
                        {cte},
                        {_STORE_LATEST_ROUTE_CTE},
                        fl_store_agg AS MATERIALIZED (
                            SELECT fl.store_id,
                                   fl.route_name,
                                   COUNT(DISTINCT CASE WHEN fl.kind = 'sale' AND NOT fl.is_reversal
                                                       THEN fl.doc_no END)
                                     AS order_cnt,
                                   SUM(fl.net_amount) AS net_dec
                            FROM filtered_lines fl
                            GROUP BY fl.store_id, fl.route_name
                        )
                        SELECT COALESCE(
                                   a.route_name,
                                   sr.route_name,
                                   '未填区域'
                               ) AS route_label,
                               SUM(a.order_cnt) AS order_cnt,
                               SUM(a.net_dec) AS net_dec
                        FROM fl_store_agg a
                        LEFT JOIN store_latest_route sr
                          ON a.route_name IS NULL AND sr.store_id = a.store_id
                        GROUP BY route_label
                        ORDER BY net_dec DESC
                        LIMIT 12
                        """
                    ),
                    params,
                ).mappings().all()
            route_dist = [
                {
                    "code": str(r["route_label"]),
                    "name": str(r["route_label"]),
                    "net_sales_cents": round_cents_decimal(Decimal(str(r["net_dec"] or 0))),
                    "row_count": int(r["order_cnt"] or 0),
                }
                for r in rrows
            ]
        else:
            dist_mode = "top_stores"
            if use_ru_dist:
                dim_join_ru, dim_where_ru = _dim_filter_join_and_where(
                    filters, "ru.customer_id", "ru.business_date"
                )
                ru_params = {
                    "t": viewer.tenant_id,
                    "ps": filters.period_start,
                    "pe": filters.period_end,
                    "as_of": filters.as_of_date,
                    "dk": filters.dim_key,
                    "dnode": filters.dim_node,
                    "skey": filters.store_key,
                }
                srows = session.execute(
                    text(
                        f"""
                        SELECT c.name AS store_name,
                               SUM(ru.sale_order_count) AS order_cnt,
                               SUM(ru.net_sales_dec) AS net_dec
                        FROM rpt_daily_store_sales ru
                        JOIN std_customers c ON c.customer_id = ru.customer_id
                        {dim_join_ru}
                        WHERE ru.tenant_id = :t
                          AND ru.business_date >= CAST(:ps AS date)
                          AND ru.business_date < CAST(:pe AS date)
                          AND ru.has_non_gift_line
                          {dim_where_ru}
                          {_sales_cust_scope_sql(viewer, "ru.customer_id")}
                        GROUP BY c.customer_id, c.name
                        ORDER BY net_dec DESC
                        LIMIT 12
                        """
                    ),
                    ru_params,
                ).mappings().all()
            else:
                cte, params = _filtered_sales_base_sql(
                    viewer, filters, include_cost=False, session=session
                )
                srows = session.execute(
                    text(
                        f"""
                        {cte}
                        SELECT c.name AS store_name,
                               COUNT(DISTINCT CASE WHEN kind = 'sale' AND NOT is_reversal
                                                   THEN doc_no END) AS order_cnt,
                               SUM(net_amount) AS net_dec
                        FROM filtered_lines fl
                        JOIN std_customers c ON c.customer_id = fl.store_id
                        GROUP BY c.customer_id, c.name
                        ORDER BY net_dec DESC
                        LIMIT 12
                        """
                    ),
                    params,
                ).mappings().all()
            route_dist = [
                {
                    "code": str(r["store_name"]),
                    "name": str(r["store_name"]),
                    "net_sales_cents": round_cents_decimal(Decimal(str(r["net_dec"] or 0))),
                    "row_count": int(r["order_cnt"] or 0),
                }
                for r in srows
            ]

    # 概念预警聚合
    lc = store_lifecycle(
        session,
        viewer.tenant_id,
        filters.as_of_date,
        dim_key=eff_dim,
        dim_node_code=filters.dim_node,
    )
    rc = reorder_cycle_alerts(
        session,
        viewer.tenant_id,
        filters.as_of_date,
        dim_key=eff_dim,
        dim_node_code=filters.dim_node,
        summary_only=True,
    )
    dist_sku = distribution_and_active_skus(
        session,
        viewer.tenant_id,
        filters.as_of_date,
        dim_key=eff_dim,
        dim_node_code=filters.dim_node,
        product_category=filters.category,
        product_sku=filters.sku,
    )

    alerts: list[dict[str, Any]] = []
    no_sales_data = (
        kpi.get("gross_sales_cents") is None or kpi.get("return_coverage_status") == "no_data"
    )
    silent_n = int(lc.summary.get("silent", 0)) + int(lc.summary.get("churn_risk", 0))
    if not no_sales_data and silent_n > 0:
        alerts.append(
            {
                "level": "warn",
                "title": f"沉默/流失预警终端 {silent_n} 家",
                "detail": (
                    f"沉默 {lc.summary.get('silent', 0)} 家 · "
                    f"流失预警 {lc.summary.get('churn_risk', 0)} 家"
                ),
                "tab": "operations",
            }
        )
    overdue_n = int(rc.summary.get("overdue", 0))
    if not no_sales_data and overdue_n > 0:
        alerts.append(
            {
                "level": "warn",
                "title": f"复购超期未订 {overdue_n} 组（店×品）",
                "detail": f"样本不足降级 {rc.summary.get('insufficient_sample', 0)} 组未盲猜",
                "tab": "operations",
            }
        )

    has_snap = table_has_rows(session, viewer, "std_inventory_snapshots")
    stock_summary: dict[str, Any] | None = None
    if has_snap and is_staff:
        sh = stock_health_alerts(session, viewer.tenant_id, filters.as_of_date)
        stock_summary = dict(sh.summary)
        has_snap_as_of = bool(
            session.scalar(
                text(
                    "SELECT 1 FROM std_inventory_snapshots"
                    " WHERE tenant_id = :t AND snapshot_date <= CAST(:as_of AS date)"
                    " LIMIT 1"
                ),
                {"t": viewer.tenant_id, "as_of": filters.as_of_date},
            )
        )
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
        dead_lots_cnt = sum(
            1
            for pl, cutoff_d in raw_dead_rows
            if dead_lot_applies_as_of(
                pl, cutoff_d, filters.as_of_date, has_snap_as_of=has_snap_as_of
            )
        )
        stock_summary["expired_dead_stock_lots"] = max(
            int(stock_summary.get("expired_dead_stock", 0) or 0),
            dead_lots_cnt,
        )
        so_n = int(sh.summary.get("stockout_risk", 0))
        os_n = int(sh.summary.get("overstock_risk", 0))
        ne_n = int(sh.summary.get("near_expiry", 0))
        if not no_sales_data and (so_n or os_n or ne_n):
            alerts.append(
                {
                    "level": "danger" if (so_n + ne_n) > 0 else "warn",
                    "title": f"库存预警：缺货 {so_n} · 积压 {os_n} · 临期 {ne_n}",
                    "detail": "点击查看仓品周转与效期明细",
                    "tab": "procurement",
                }
            )

    if kpi.get("return_coverage_status") != "complete":
        alerts.append(
            {
                "level": "warn",
                "title": (
                    "本期尚未同步" if no_sales_data else "部分或全部期间缺少售后/退货覆盖"
                ),
                "detail": kpi.get("return_coverage_note") or "销退金额、净销售额与销退率已标待核",
                "tab": "overview",
            }
        )
    if int(kpi.get("pending_confirmation_order_count") or 0) > 0:
        pend_yuan = int(kpi.get("pending_confirmation_amount_cents") or 0) / 100
        alerts.append(
            {
                "level": "info",
                "title": f"待财务确认订单 {kpi['pending_confirmation_order_count']} 单",
                "detail": (
                    f"涉及计划要货金额 {pend_yuan:.2f} 元已单列披露，未计入已确认销售"
                    if kpi["pending_confirmation_amount_cents"] is not None
                    else "金额待核，未计入已确认销售"
                ),
                "tab": "overview",
            }
        )
    if can_cost and int(kpi.get("missing_cost_rows", 0)) > 0:
        miss_rev_yuan = kpi["missing_cost_revenue_cents"] / 100
        alerts.append(
            {
                "level": "info",
                "title": f"缺成本销售行 {kpi['missing_cost_rows']} 行",
                "detail": f"对应收入 {miss_rev_yuan:.2f} 元已单列剔除，未按 0 估算",
                "tab": "finance",
            }
        )
    if is_staff and disc.quarantine_pending_rows and disc.quarantine_pending_rows > 0:
        q_amt_detail = (
            f"涉及金额 {disc.quarantine_pending_amount_cents / 100:.2f} 元未计入指标"
            if disc.quarantine_pending_amount_cents is not None
            else "涉及金额待核，未计入指标"
        )
        alerts.append(
            {
                "level": "danger",
                "title": f"待归属挂起区 {disc.quarantine_pending_rows} 行待解挂",
                "detail": q_amt_detail,
                "tab": "data-ontology",
            }
        )
    if is_staff:
        amb_cnt = ambiguous_sales_line_count(
            session, viewer.tenant_id, filters.period_start, filters.period_end,
            sku=filters.sku, category=filters.category, dim_key=filters.dim_key,
            node=filters.dim_node,
            as_of=filters.as_of_date if filters.dimension_as_of == "current" else None,
        )
        if amb_cnt > 0:
            alerts.append(
                {
                    "level": "warn",
                    "title": f"待核同单同品无行号记录 {amb_cnt} 条",
                    "detail": "原表同单同 SKU 缺行号或结算单号，已在来源待核列表披露，未静默覆盖",
                    "tab": "data-ontology",
                }
            )

    has_assign = table_has_rows(session, viewer, "std_assignments")
    has_raw_sp = (not has_assign) and _has_raw_order_salesperson(session, viewer)
    has_deliv = table_has_rows(session, viewer, "std_deliveries")
    has_settle = table_has_rows(session, viewer, "std_settlements")
    modules = [
        {"id": "l1_sales", "title": "销售与门店经营", "stage": "L1", "status": "ready"},
        {
            "id": "l1_efficiency",
            "title": "业务员与开单人效",
            "stage": "L1",
            "status": "ready" if has_assign else ("partial" if has_raw_sp else "locked"),
        },
        {
            "id": "l1_stock",
            "title": "库存健康监控",
            "stage": "L1",
            "status": "ready" if has_snap else "locked",
        },
    ]
    if is_staff:
        modules.append(
            {
                "id": "l2_fulfill",
                "title": "仓配发货与盘点",
                "stage": "L2",
                "status": "ready" if has_deliv else "locked",
            }
        )
    if can_cost:
        modules.append(
            {
                "id": "l3_finance",
                "title": "财务毛利与回款",
                "stage": "L3",
                "status": "ready" if (has_ledger or has_settle or has_ar) else "locked",
            }
        )

    dist_pct_str = round(float(dist_sku.summary["distribution_rate"]) * 100, 1)
    ns_c = kpi.get("net_sales_cents")
    gs_c = int(kpi.get("gross_sales_cents") or 0)
    if no_sales_data:
        verdict = (
            f"{filters.period_label}：本期销售与退货未到数，暂不计算变动。"
        )
    elif ns_c is None:
        if kpi.get("return_coverage_status") == "unallocated_header_returns":
            ret_reason_str = "存在未拆分单头退单"
        else:
            miss_list = list(kpi.get("return_coverage_missing_dates") or [])
            if len(miss_list) > 3:
                miss_dates_str = f"{miss_list[0]}~{miss_list[-1]} 共 {len(miss_list)} 天"
            elif miss_list:
                miss_dates_str = "、".join(miss_list)
            else:
                miss_dates_str = "当前期间"
            ret_reason_str = f"未接售后表 {miss_dates_str}"
        verdict = (
            f"{filters.period_label}："
            f"退前销售 {gs_c / 100:,.2f} 元（净销待核：{ret_reason_str}），"
            f"{kpi['valid_order_count']} 单 · {kpi['active_store_count']} 店 · "
            f"铺货率 {dist_pct_str}%（{kpi['active_sku_count']} 品动销）。"
        )
    else:
        ret_c = int(kpi.get("returns_cents") or 0)
        ret_rate = kpi.get("return_rate_pct")
        ret_bit = (
            f"（销退 {ret_c / 100:,.2f} 元 / {ret_rate:.1f}%）"
            if (ret_c > 0 and ret_rate is not None)
            else ""
        )
        verdict = (
            f"{filters.period_label}："
            f"净销售 {int(ns_c) / 100:,.2f} 元{ret_bit}，"
            f"{kpi['valid_order_count']} 单 · {kpi['active_store_count']} 店 · "
            f"铺货率 {dist_pct_str}%（{kpi['active_sku_count']} 品动销）。"
        )
    if int(kpi.get("pending_confirmation_order_count") or 0) > 0:
        pend_y = int(kpi.get("pending_confirmation_amount_cents") or 0) / 100
        if kpi["pending_confirmation_amount_cents"] is None:
            verdict += f" 待确认要货 {kpi['pending_confirmation_order_count']} 单，金额待核。"
        else:
            verdict += f" 另待确认要货 {pend_y:,.2f} 元。"
    if can_cost and "gross_profit_one_cents" in kpi:
        gp1_out = kpi["gross_profit_one_cents"]
        cov_status = kpi.get("cost_coverage_status")
        if gp1_out is None:
            if cov_status == "unverified_returns":
                verdict += " 毛利待核（请核对退单金额及覆盖）。"
            elif not no_sales_data:
                verdict += " 毛利待核（请核对原单交易成本）。"
        elif cov_status == "partial":
            verdict += (
                f" 已核部分毛利一 {gp1_out / 100:,.2f} 元"
                f"（覆盖 {kpi.get('covered_cost_rows', 0)}/{kpi.get('total_cost_rows', 0)} 行）。"
            )
        else:
            verdict += f" 已核毛利一 {gp1_out / 100:,.2f} 元。"

    fulfillment_summary: dict[str, Any] | None = (
        _compute_delivery_timeliness(session, viewer, filters)
        if (has_deliv and is_staff)
        else None
    )
    fee_summary: dict[str, Any] | None = None
    if (
        can_cost and table_has_rows(session, viewer, "std_fee_items")
        and not fee_fetch_failed_for_period(
            session, viewer.tenant_id, filters.period_start, filters.period_end
        )
    ):
        fee_tot = int(
            session.scalar(
                text(
                    "SELECT COALESCE(SUM(amount_cents), 0) FROM std_fee_items"
                    " WHERE tenant_id = :t"
                    "   AND business_date >= CAST(:ps AS date)"
                    "   AND business_date < CAST(:pe AS date)"
                ),
                {"t": viewer.tenant_id, "ps": filters.period_start, "pe": filters.period_end},
            )
            or 0
        )
        ns_for_fee = kpi.get("net_sales_cents")
        fee_rate = (
            safe_ratio_pct(fee_tot, int(ns_for_fee))
            if not scope_filtered and ns_for_fee is not None and int(ns_for_fee) > 0
            else None
        )
        fee_summary = {
            "total_fee_cents": fee_tot,
            "fee_rate_pct": fee_rate,
            "fee_rate_applicable": not scope_filtered,
            "ar_balance_cents": kpi.get("ar_balance_cents"),
        }

    overview_target_banner: dict[str, int | str | None] | None = None
    if viewer.role in FINANCE_ROLES:
        as_of_d = date.fromisoformat(filters.as_of_date)
        m_start, m_end = month_bounds_for_date(as_of_d)
        banner_period = classify_target_period(
            period_start=m_start.isoformat(),
            period_end=m_end.isoformat(),
            as_of_date=filters.as_of_date,
        )
        overview_target_banner = query_overview_target_banner(session, viewer, banner_period)

    payload_data: dict[str, Any] = {
        "verdict": verdict,
        "kpi": kpi,
        "distribution_summary": {"distribution_rate": None} if no_sales_data else dist_sku.summary,
        "lifecycle_summary": {} if no_sales_data else lc.summary,
        "stock_summary": stock_summary,
        "fulfillment_summary": fulfillment_summary,
        "fee_summary": fee_summary,
        "modules": modules,
        "route_distribution": route_dist,
        "distribution_mode": dist_mode,
        "effective_dim_key": eff_dim,
        "alerts": alerts,
    }
    if overview_target_banner is not None:
        payload_data["overview_target_banner"] = overview_target_banner

    if (
        filters.default_period_fallback_note
        and filters.default_period_fallback_note not in (disc.caliber_note or "")
    ):
        from dataclasses import replace as _dc_replace

        disc = _dc_replace(
            disc,
            caliber_note=f"{disc.caliber_note}；{filters.default_period_fallback_note}".strip("；"),
        )

    return TabEnvelope(
        tab="overview",
        meta=_meta(viewer, filters),
        availability=AvailabilityBlock(status="ready"),
        data=payload_data,
        disclosure=_disclosure_out(disc, viewer),
    )


