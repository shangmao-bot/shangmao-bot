"""单维度确定性查询原语与 L1 预置场景渲染器。

硬约束：
- 只支持单个事实域 × 单一维度（禁止跨多事实域任意 JOIN）；
- 默认按业务日（event_date）匹配维度归属，支持首次配置 -infinity 溯及历史并在口径注脚显式标注；
- disclosure 必须在调用者同一 rls_session 内计算，严禁绕权查询；
- 场景页面直接复用 /d 短时签名鉴权链接。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from html import escape
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.finance.fee_ledger import gross_profit_two_cents
from shangmao.ontology.concepts import (
    Disclosure,
    _same_session_disclosure,
    distribution_and_active_skus,
    period_label,
    reorder_cycle_alerts,
    stock_health_alerts,
    store_lifecycle,
)
from shangmao.ontology.inspect import inspect_ontology
from shangmao.ontology.primitives import customer_dim_join_sql, run_primitive
from shangmao.ontology.registry import load_core_ontology
from shangmao.reconcile.business_facts import count_differences, settlement_evidence
from shangmao.security.signed_link import LinkSecretNotConfiguredError, sign_detail_link


def _html_table(
    title: str,
    headers: tuple[str, ...],
    rows: list[list[Any]],
    documents: tuple[int, ...] = (),
    demo: bool = False,
    doc_prefix: str = "evidence",
) -> str:
    columns = "".join(f"<th>{escape(h)}</th>" for h in headers)
    body = ""
    for row in rows:
        cells = []
        for index, value in enumerate(row):
            if index in documents and value not in (None, "", "-"):
                links = []
                for number in value if isinstance(value, list) else [value]:
                    if number in (None, "", "-"):
                        continue
                    try:
                        url = sign_detail_link("/d", f"{doc_prefix}:{number}")
                    except LinkSecretNotConfiguredError:
                        links.append(escape(str(number)))
                    else:
                        url += "&demo=1" if demo else ""
                        links.append(f"<a href='{escape(url)}'>{escape(str(number))}</a>")
                display = "、".join(links) if links else "-"
            else:
                display = escape(str(value)) if value is not None else "待核"
            cells.append(f"<td>{display}</td>")
        body += "<tr>" + "".join(cells) + "</tr>"
    return (
        f"<table><caption>{escape(title)}</caption><thead><tr>{columns}</tr></thead>"
        f"<tbody>{body}</tbody></table>"
    )


@dataclass
class DimensionSalesResult:
    dim_key: str
    period_start: str
    period_end: str
    dimension_as_of: str
    rows: list[dict[str, Any]]
    total_cents: int
    disclosure: Disclosure


def net_sales_by_dimension(
    session: Session,
    tenant_id: str,
    period_start: str,
    period_end: str,
    dim_key: str,
    *,
    dim_node_code: str | None = None,
    dimension_as_of: Literal["event_date", "current"] = "event_date",
    as_of_date: str | None = None,
) -> DimensionSalesResult:
    """按单个客户维度节点统计期间净销售额（严格遵循同一销售-退货口径与 RLS）。"""
    ref_day = as_of_date or date.today().isoformat()
    if dimension_as_of == "event_date":
        date_expr = "m.bdate"
        caliber_mode = "按业务发生日归属"
    else:
        date_expr = "CAST(:ref_day AS date)"
        caliber_mode = f"按当前({ref_day})现行归属重分类"

    rows = (
        session.execute(
            text(
                f"""
                WITH movements AS (
                    SELECT COALESCE(o.delivery_store_id, o.billing_customer_id) AS store_id,
                           o.business_date AS bdate,
                           (CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
                             * l.trade_qty * l.trade_unit_price_cents AS amount
                    FROM std_sales_orders o
                    JOIN std_sales_order_lines l ON l.order_id = o.order_id
                    WHERE o.tenant_id = :t
                      AND o.order_status = 'confirmed'
                      AND o.business_date >= :ps AND o.business_date < :pe
                      AND NOT l.is_free_gift
                    UNION ALL
                    SELECT r.customer_id AS store_id,
                           r.business_date AS bdate,
                           (CASE WHEN r.is_reversal THEN 1 ELSE -1 END)
                             * l.trade_qty * l.trade_unit_price_cents AS amount
                    FROM std_returns r
                    JOIN std_return_lines l ON l.return_id = r.return_id
                    WHERE r.tenant_id = :t
                      AND r.return_status = 'confirmed'
                      AND r.business_date >= :ps AND r.business_date < :pe
                      AND NOT l.is_free_gift
                ),
                bound AS (
                    SELECT m.amount,
                           n.code AS node_code,
                           n.name AS node_name
                    FROM movements m
                    {customer_dim_join_sql(date_expr, "m.store_id", alias="n", dim_param=":dk")}
                )
                SELECT COALESCE(node_code, '__UNBOUND__') AS node_code,
                       COALESCE(node_name, '未绑定维度') AS node_name,
                       COUNT(*) AS row_count,
                       SUM(amount) AS raw_amount
                FROM bound
                WHERE CAST(:ncode AS text) IS NULL OR node_code = CAST(:ncode AS text)
                GROUP BY COALESCE(node_code, '__UNBOUND__'), COALESCE(node_name, '未绑定维度')
                ORDER BY node_code
                """
            ),
            {
                "t": tenant_id,
                "ps": period_start,
                "pe": period_end,
                "dk": dim_key,
                "ncode": dim_node_code,
                "ref_day": ref_day,
            },
        )
        .mappings()
        .all()
    )

    out_rows: list[dict[str, Any]] = []
    unbound_rows = 0
    total_dec = Decimal(0)
    prev_cents = 0
    for r in rows:
        amt = Decimal(str(r["raw_amount"] or 0))
        total_dec += amt
        cur_cents = int(total_dec.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        row_cents = cur_cents - prev_cents
        prev_cents = cur_cents
        if r["node_code"] == "__UNBOUND__":
            unbound_rows += int(r["row_count"])
        else:
            out_rows.append(
                {
                    "node_code": str(r["node_code"]),
                    "node_name": str(r["node_name"]),
                    "row_count": int(r["row_count"]),
                    "net_sales_cents": row_cents,
                }
            )

    disc = _same_session_disclosure(
        session,
        tenant_id,
        caliber_note=(
            f"净销售额按维度[{dim_key}]分组（{caliber_mode}；"
            f"期间 {period_label(period_start, period_end)}）"
        ),
        dim_key=dim_key,
        unbound_rows=unbound_rows,
    )
    return DimensionSalesResult(
        dim_key=dim_key,
        period_start=period_start,
        period_end=period_end,
        dimension_as_of=dimension_as_of,
        rows=out_rows,
        total_cents=sum(x["net_sales_cents"] for x in out_rows),
        disclosure=disc,
    )


def list_enabled_scenarios(
    session: Session, tenant_id: str, *, role: str
) -> list[dict[str, Any]]:
    core = load_core_ontology()
    rows = (
        session.execute(
            text(
                "SELECT template_id, title, params FROM ont_enabled_scenarios"
                " WHERE tenant_id = :t AND enabled ORDER BY template_id"
            ),
            {"t": tenant_id},
        )
        .mappings()
        .all()
    )
    visible: list[dict[str, Any]] = []
    for r in rows:
        tid = str(r["template_id"])
        spec = core.scenarios.get(tid)
        if spec is None:
            continue
        if role and role not in spec.allowed_roles:
            continue
        visible.append(
            {
                "template_id": tid,
                "title": str(r["title"]),
                "params": dict(r["params"] or {}),
            }
        )
    return visible


def _disclosure_html(disc: Disclosure) -> str:
    return (
        "<div class='disclosure'>"
        f"<p><strong>口径：</strong>{escape(disc.caliber_note)}</p>"
        f"<p><strong>截数时点：</strong>{escape(disc.cutoff_at)}"
        + (f" ｜ <strong>披露：</strong>{escape(disc.note)}" if disc.note else "")
        + "</p></div>"
    )


def render_scenario_page(
    session: Session,
    tenant_id: str,
    template_id: str,
    params: dict[str, Any],
    *,
    selector: str = "",
    demo: bool = False,
) -> str:
    """渲染预置场景（并排多卡片，每卡单一事实域 + 同会话 disclosure）。"""
    as_of = str(
        params.get("as_of_date")
        or session.scalar(
            text("SELECT MAX(business_date)::text FROM std_sales_orders WHERE tenant_id = :t"),
            {"t": tenant_id},
        )
        or date.today().isoformat()
    )
    dim_key = str(params.get("dim_key") or "route")
    node_filter = selector or params.get("dim_node_code")

    if template_id == "route_weekly":
        end_d = date.fromisoformat(as_of) + timedelta(days=1)
        start_d = date.fromisoformat(as_of) - timedelta(days=6)
        dim_res = net_sales_by_dimension(
            session,
            tenant_id,
            start_d.isoformat(),
            end_d.isoformat(),
            dim_key,
            dim_node_code=node_filter or None,
        )
        lc = store_lifecycle(
            session,
            tenant_id,
            as_of,
            dim_key=dim_key,
            dim_node_code=node_filter or None,
        )
        card1 = _html_table(
            "线路净销售额（近7天）",
            ("维度节点", "编码", "单据行", "净销售额（元）"),
            [
                [
                    r["node_name"],
                    r["node_code"],
                    r["row_count"],
                    f"{r['net_sales_cents'] / 100:.2f}",
                ]
                for r in dim_res.rows
            ],
            (),
            demo,
        )
        card2 = _html_table(
            "终端门店状态与末单下钻",
            ("门店", "线路", "状态", "末单日", "末单号"),
            [
                [
                    it["customer_name"],
                    it.get("dim_node_name") or "-",
                    it["status"],
                    it["last_order_date"] or "-",
                    it["last_doc_no"] or "-",
                ]
                for it in lc.items
            ],
            (4,),
            demo,
            doc_prefix="sales_order",
        )
        return (
            card1 + _disclosure_html(dim_res.disclosure) + card2 + _disclosure_html(lc.disclosure)
        )

    if template_id == "brand_distribution":
        dist = distribution_and_active_skus(
            session,
            tenant_id,
            as_of,
            dim_key=dim_key if node_filter else None,
            dim_node_code=node_filter or None,
        )
        card1 = _html_table(
            "铺货率与动销 SKU 汇总",
            ("有效终端基数", "有单终端数", "铺货率", "动销 SKU 数"),
            [
                [
                    dist.summary["terminal_base_count"],
                    dist.summary["ordered_terminal_count"],
                    f"{dist.summary['distribution_rate'] * 100:.1f}%",
                    dist.summary["active_sku_count"],
                ]
            ],
            (),
            demo,
        )
        card2 = _html_table(
            "窗口期未下单终端（机会店）",
            ("门店", "维度节点", "状态"),
            [
                [it["customer_name"], it.get("dim_node_name") or "-", it["status"]]
                for it in dist.items
            ],
            (),
            demo,
        )
        return card1 + card2 + _disclosure_html(dist.disclosure)

    if template_id == "silent_stores":
        lc = store_lifecycle(
            session,
            tenant_id,
            as_of,
            dim_key=dim_key if node_filter else None,
            dim_node_code=node_filter or None,
        )
        rc = reorder_cycle_alerts(
            session,
            tenant_id,
            as_of,
            dim_key=dim_key if node_filter else None,
            dim_node_code=node_filter or None,
        )
        card1 = _html_table(
            "沉默与流失预警门店",
            ("门店", "状态", "末单日", "距今天数", "末单号"),
            [
                [
                    it["customer_name"],
                    it["status"],
                    it["last_order_date"] or "-",
                    it["days_since_last"],
                    it["last_doc_no"] or "-",
                ]
                for it in lc.items
                if it["status"] in ("silent", "churn_risk")
            ],
            (4,),
            demo,
            doc_prefix="sales_order",
        )
        card2 = _html_table(
            "复购周期检测（小样本自动降级）",
            ("门店", "商品", "历史单数", "中位周期(天)", "距今(天)", "状态"),
            [
                [
                    it["customer_name"],
                    it["product_name"],
                    it["order_count"],
                    it["median_cycle_days"],
                    it["days_since_last"],
                    it["status"],
                ]
                for it in rc.items
            ],
            (),
            demo,
        )
        return card1 + _disclosure_html(lc.disclosure) + card2 + _disclosure_html(rc.disclosure)

    if template_id == "stock_health":
        sh = stock_health_alerts(session, tenant_id, as_of)
        card = _html_table(
            "库存周转与效期健康",
            ("仓库", "SKU", "商品", "可售", "日均净销", "可售天数", "库存状态", "效期状态"),
            [
                [
                    it["warehouse_name"],
                    it["sku"],
                    it["product_name"],
                    it["available"],
                    it["daily_avg_base_qty"],
                    it["days_of_supply"],
                    it["stock_status"],
                    it["expiry_status"],
                ]
                for it in sh.items
                if not selector or it["sku"] == selector
            ],
            (),
            demo,
        )
        return card + _disclosure_html(sh.disclosure)

    if template_id == "fulfillment_gap":
        sku_filter = selector or params.get("sku") or None
        dim_use = params.get("dim_key")
        node_use = params.get("dim_node_code") if dim_use else None
        p_ord = run_primitive(
            session,
            tenant_id,
            "ordered_base_qty",
            group_by_dim=dim_use,
            filter_dim_node=node_use,
            entity_filter=sku_filter,
        )
        p_ship = run_primitive(
            session,
            tenant_id,
            "shipped_base_qty",
            group_by_dim=dim_use,
            filter_dim_node=node_use,
            entity_filter=sku_filter,
        )
        p_sign = run_primitive(
            session,
            tenant_id,
            "signed_base_qty",
            group_by_dim=dim_use,
            filter_dim_node=node_use,
            entity_filter=sku_filter,
        )
        p_net = run_primitive(
            session,
            tenant_id,
            "net_shipped_base_qty",
            group_by_dim=dim_use,
            filter_dim_node=node_use,
            entity_filter=sku_filter,
        )
        ev_ship = p_ship.extra_metrics.get("evidenced_shipped_base_qty")
        uncov_docs = p_ship.extra_metrics.get("uncovered_order_docs") or []
        summary_card = _html_table(
            "订/发/签/净发履约对照（基础单位）",
            ("商品/范围", "订货", "交接已证实发", "全量实发", "签收", "净发货", "缺交接单据"),
            [
                [
                    sku_filter or "全量",
                    p_ord.total,
                    ev_ship,
                    p_ship.total,
                    p_sign.total,
                    p_net.total,
                    "、".join(uncov_docs) if uncov_docs else "无",
                ]
            ],
            (),
            demo,
        )
        traces = (
            session.execute(
                text(
                    "SELECT vf.source_kind, vf.source_doc_no, p.sku, vf.base_qty,"
                    "       vf.carrier_used, vf.effective_order_line_key, vf.has_conflict"
                    " FROM v_link_fulfillment vf"
                    " JOIN std_products p ON p.product_id = vf.product_id"
                    " WHERE vf.tenant_id = :t"
                    "   AND (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))"
                    " ORDER BY vf.business_date DESC, vf.source_doc_no LIMIT 50"
                ),
                {"t": tenant_id, "sku": sku_filter},
            )
            .mappings()
            .all()
        )
        conflict_cnt = sum(1 for tr in traces if tr["has_conflict"])
        trace_card = _html_table(
            "唯一载体履约明细链（不重复计数）",
            ("来源类型", "凭据单号", "SKU", "数量", "载体", "目标订单行", "冲突"),
            [
                [
                    tr["source_kind"],
                    tr["source_doc_no"],
                    tr["sku"],
                    tr["base_qty"],
                    tr["carrier_used"],
                    tr["effective_order_line_key"] or "待核",
                    "是" if tr["has_conflict"] else "否",
                ]
                for tr in traces
            ],
            (1,),
            demo,
        )
        disc = _same_session_disclosure(
            session,
            tenant_id,
            caliber_note=(
                f"履约对照（订/发/签/净发，载体视图唯一归因；载体冲突 {conflict_cnt} 条）"
            ),
            dim_key=dim_use,
        )
        return summary_card + trace_card + _disclosure_html(disc)

    if template_id == "inventory_audit":
        sku_filter = selector or ""
        counts = count_differences(session, sku_filter)
        card1 = _html_table(
            "单仓盘点与应存差异",
            ("盘点单", "仓库", "商品", "应存", "实盘", "差异"),
            [
                [
                    r["doc_no"],
                    r["warehouse_name"],
                    r["sku"],
                    r["expected"],
                    r["counted_qty"],
                    r["difference"],
                ]
                for r in counts
            ],
            (0,),
            demo,
        )
        moves = session.execute(
            text(
                "SELECT doc_no, source_doc_no, move_kind, sku,"
                "       from_warehouse, to_warehouse, base_qty"
                " FROM std_inventory_moves"
                " WHERE tenant_id = :t AND (:sku = '' OR sku = :sku)"
                " ORDER BY business_date, doc_no, line_no LIMIT 100"
            ),
            {"t": tenant_id, "sku": sku_filter},
        ).all()
        card2 = _html_table(
            "库存移动凭据",
            ("流水单", "来源单", "类型", "商品", "出仓", "入仓", "数量"),
            [list(row) for row in moves],
            (0,),
            demo,
        )
        disc = _same_session_disclosure(
            session, tenant_id, caliber_note="单仓应存=最近期初+仓内流入-流出；实盘对照"
        )
        return card1 + card2 + _disclosure_html(disc)

    if template_id == "settlement_trace":
        doc_filter = selector or ""
        records = settlement_evidence(session, doc_filter)
        card1 = _html_table(
            "平台结算、扣费与回单到账（唯一载体）",
            ("结算单", "结算方", "结算(分)", "费用(分)", "到账(分)", "业务凭据", "费用单", "回单"),
            [
                [
                    r["doc_no"],
                    r["counterparty"],
                    r["settled"],
                    r["fees"],
                    r["bank"],
                    r["sources"],
                    r["fee_docs"],
                    r["bank_docs"],
                ]
                for r in records
            ],
            (0, 5, 6, 7),
            demo,
        )
        unalloc = session.execute(
            text(
                "SELECT doc_no, line_no, charge_type, amount_cents"
                " FROM v_link_fee_attribution"
                " WHERE tenant_id = :t AND effective_sku IS NULL"
                " ORDER BY doc_no, line_no"
            ),
            {"t": tenant_id},
        ).all()
        card2 = _html_table(
            "未分配到具体商品的费用行",
            ("费用单", "行号", "费种", "金额(分)"),
            [list(r) for r in unalloc],
            (0,),
            demo,
        )
        disc = _same_session_disclosure(
            session,
            tenant_id,
            caliber_note="结算-费用-回单唯一载体追踪（分摊与扣费不重复计数）",
        )
        return card1 + card2 + _disclosure_html(disc)

    if template_id == "brand_margin_ledger":
        month_str = str(params.get("period") or as_of[:7])
        y_s, m_s = month_str.split("-")
        y_i, m_i = int(y_s), int(m_s)
        ps = f"{y_i:04d}-{m_i:02d}-01"
        pe = f"{y_i + 1:04d}-01-01" if m_i == 12 else f"{y_i:04d}-{m_i + 1:02d}-01"
        dim_use = params.get("dim_key")
        if not dim_use:
            has_brand = session.scalar(
                text("SELECT 1 FROM ont_dimensions WHERE tenant_id = :t AND dim_key = 'brand'"),
                {"t": tenant_id},
            )
            dim_use = "brand" if has_brand else None
        gp1_res = run_primitive(
            session,
            tenant_id,
            "gross_profit_one_cents",
            period=(ps, pe),
            group_by_dim=dim_use,
            filter_dim_node=node_filter or None,
        )
        ledger_rows = (
            session.execute(
                text(
                    "SELECT counterparty, item_name, receivable_cents, received_cents,"
                    "       confirmed_comp_cents, advanced_cents,"
                    "       cost_offset_cents, evidence_status"
                    " FROM fin_fee_ledger"
                    " WHERE tenant_id = :t AND period = :p"
                    " ORDER BY counterparty, item_name"
                ),
                {"t": tenant_id, "p": month_str},
            )
            .mappings()
            .all()
        )
        gp1_cents = int(gp1_res.total) if gp1_res.total is not None else None
        if gp1_cents is not None:
            gp2_cents: int | None
            gp2_cents, cost_offset_cents = gross_profit_two_cents(
                session, tenant_id, month_str, gp1_cents
            )
        else:
            gp2_cents = None
            cost_offset_cents = sum(int(r["cost_offset_cents"] or 0) for r in ledger_rows)
        card1 = _html_table(
            f"毛利一汇总与缺成本披露（{month_str}）",
            ("维度节点", "单据行", "毛利一(分)", "缺成本行数", "缺成本收入(分)"),
            [
                [
                    r["node_name"],
                    r["row_count"],
                    r["value"] if r["value"] is not None else "毛利待核",
                    r["missing_cost_rows"],
                    r["missing_cost_revenue_cents"],
                ]
                for r in gp1_res.rows
            ],
            (),
            demo,
        )
        gp2_label = f"{gp2_cents}分" if gp2_cents is not None else "待核"
        card2 = _html_table(
            f"厂家费用与返利净额台账（毛利二={gp2_label}，已冲减成本={cost_offset_cents}分不重复计入）",
            (
                "厂家/方",
                "事项",
                "应收(分)",
                "实收(分)",
                "确认补偿(分)",
                "实际垫付(分)",
                "冲减成本(分)",
                "凭据",
            ),
            [
                [
                    lr["counterparty"],
                    lr["item_name"],
                    lr["receivable_cents"],
                    lr["received_cents"],
                    lr["confirmed_comp_cents"],
                    lr["advanced_cents"],
                    lr["cost_offset_cents"],
                    lr["evidence_status"],
                ]
                for lr in ledger_rows
            ],
            (),
            demo,
        )
        disc = gp1_res.disclosure or _same_session_disclosure(
            session, tenant_id, caliber_note=f"品牌毛利台账（{month_str}）", dim_key=dim_use
        )
        return card1 + card2 + _disclosure_html(disc)

    return f"<p>场景模板 {escape(template_id)} 未注册</p>"


def render_ontology_coverage_page(
    session: Session,
    tenant_id: str,
    *,
    role: str,
    demo: bool = False,
) -> str:
    """渲染管理岗本体覆盖度地图页（动态推导，仅限 STAFF_ROLES 在 rls_session 内调用）。"""
    rep = inspect_ontology(session, tenant_id, role=role)
    core = load_core_ontology()
    enabled_ids = {s["template_id"] for s in list_enabled_scenarios(session, tenant_id, role=role)}
    suffix = "&amp;demo=1" if demo else ""

    date_span = f"{rep.date_range[0] or '-'} ~ {rep.date_range[1] or '-'}"
    dims_display = "、".join(rep.dimensions) if rep.dimensions else "未绑定"
    card_summary = _html_table(
        "本体覆盖度与数据摘要",
        (
            "历史天数",
            "日期范围",
            "待解挂(行/分)",
            "缺成本SKU",
            "缺效期快照",
            "已绑定维度",
            "已确认规则",
            "结算关联",
            "回单拆核",
        ),
        [
            [
                rep.history_days,
                date_span,
                f"{rep.quarantine_pending_rows} 行 / "
                + (
                    f"{rep.quarantine_pending_amount_cents} 分"
                    if rep.quarantine_pending_amount_cents is not None
                    else "金额待核"
                ),
                rep.missing_cost_skus,
                rep.missing_expiry_snapshots,
                dims_display,
                rep.ontology_counts.get("ont_link_rules", 0),
                rep.ontology_counts.get("ont_settlement_links", 0),
                rep.ontology_counts.get("ont_receipt_links", 0),
            ]
        ],
        (),
        demo,
    )

    card_quarantine = ""
    if rep.quarantine_samples:
        card_quarantine = _html_table(
            "待解挂样本明细（前 5 条）",
            ("表名", "自然单据键", "单号", "来源货号", "挂起原因", "涉及金额(分)"),
            [
                [
                    qs["table_name"],
                    qs["natural_doc_key"],
                    qs.get("doc_no") or "-",
                    qs.get("source_sku") or "-",
                    qs["reason_code"],
                    qs.get("affected_amount_cents"),
                ]
                for qs in rep.quarantine_samples
            ],
            (),
            demo,
        )

    sc_rows_html = []
    for sc in rep.scenarios:
        spec = core.scenarios.get(sc.key)
        stage = spec.stage if spec is not None else "-"
        gaps: list[str] = []
        if sc.missing_tables:
            gaps.append("缺表: " + ", ".join(sc.missing_tables))
        if sc.missing_dimensions:
            gaps.append("缺维度: " + ", ".join(sc.missing_dimensions))
        gaps.extend(sc.notes)
        gap_text = "；".join(gaps) if gaps else "-"
        if sc.key in enabled_ids:
            entry_html = (
                f"<a href='/?page={escape(sc.key, quote=True)}{suffix}'>已启用 · 打开场景</a>"
            )
        else:
            entry_html = "未启用"
        sc_rows_html.append(
            "<tr>"
            f"<td>{escape(sc.key)}</td>"
            f"<td>{escape(stage)}</td>"
            f"<td>{escape(sc.title)}</td>"
            f"<td>{escape(sc.status)}</td>"
            f"<td>{entry_html}</td>"
            f"<td>{escape(gap_text)}</td>"
            "</tr>"
        )
    card_scenarios = (
        "<table><caption>预置经营场景就绪矩阵（8 场景）</caption>"
        "<thead><tr><th>模板ID</th><th>阶段</th><th>场景</th><th>就绪度</th>"
        "<th>工作台入口</th><th>缺口与说明</th></tr></thead>"
        f"<tbody>{''.join(sc_rows_html)}</tbody></table>"
    )

    card_actions = _html_table(
        "下一步建议动作",
        ("序号", "建议动作"),
        [[idx, act] for idx, act in enumerate(rep.next_actions, 1)]
        or [[1, "已就绪，可直接在场景页或 CLI 开展分析"]],
        (),
        demo,
    )
    disc = _same_session_disclosure(
        session,
        tenant_id,
        caliber_note="管理岗本体覆盖度地图（基于 core_v1.yaml requires 动态推导）",
    )
    return card_summary + card_quarantine + card_scenarios + card_actions + _disclosure_html(disc)
