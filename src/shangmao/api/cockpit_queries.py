"""驾驶舱工作台确定性白名单查询引擎（WO-28A / 28B / 28C）。

硬规则：
1. 全部查询必须在调用者 rls_session 内执行，严禁切到 owner_session；
2. 禁止任何自由 SQL 拼接用户输入；所有筛选参数一律走 SQL 绑定变量；
3. 金额统一以整数分（*_cents）输出，元格式化仅在前端展示层完成；
4. sales 角色路径绝不引用成本列（unit_cost_cents）及财务/结算/挂起表，
   并在查询 std_customers / std_assignments 时显式加本人有效归属过滤；
5. 与 metrics.py / business_facts.py / fee_ledger.py / ontology/* 口径分毫不差。

模块职责划分（全量符号在本文件统一重导出，保持 100% 向后兼容）：
- `cockpit_queries_core.py`: 筛选器解析、RLS SQL 底座、周期汇总、时效与周矩阵底座
- `cockpit_queries_overview.py`: Tab 1 总览（标准/仅单头/部分口径/无明细降级模式）
- `cockpit_queries_ops.py`: Tab 2 周度趋势与 Tab 3 运营（门店 & 线路）
- `cockpit_queries_merch.py`: Tab 4 商品（铺货 & 动销）与 Tab 10 人效（业务员）
- `cockpit_queries.py`: Bootstrap 初始化、Tab 5 数据与本体、单次 /d 链接签发与统一门面
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.cockpit_auth import (
    BOSS_ADMIN_ROLES,
    FINANCE_ROLES,
    STAFF_ROLE_SET,
    TAB_ROLES,
    ViewerContext,
)
from shangmao.api.cockpit_queries_core import (
    _SALES_READABLE_TABLES,
    _STORE_LATEST_ROUTE_CTE,
    _TAB_META,
    _TABLE_AFFECTED_TABS,
    CockpitFilters,
    _build_week_matrix,
    _compute_delivery_timeliness,
    _compute_period_summary,
    _date_in_period,
    _dim_filter_join_and_where,
    _disclosure_out,
    _filtered_sales_base_sql,
    _has_any_active_filters,
    _has_header_only_orders,
    _has_order_route_names,
    _has_orders_without_lines,
    _has_partial_scope_data,
    _has_raw_order_salesperson,
    _l1_ready,
    _meta,
    _month_bounds,
    _month_in_period,
    _pick_num_or_none,
    _sales_cust_scope_sql,
    _unallocated_header_return_scope,
    compute_period_gp2_components,
    has_scope_filters,
    is_likely_internal_account,
    is_whole_calendar_months,
    load_alert_excluded_customer_keys,
    make_detail_issuer_url,
    make_detail_url,
    median_quadrant,
    resolve_filters,
    round_cents_decimal,
    round_decimal_buckets,
    safe_ratio_pct,
    table_has_rows,
)
from shangmao.api.cockpit_queries_merch import (
    query_efficiency,
    query_products,
)
from shangmao.api.cockpit_queries_ops import (
    query_operations,
    query_weekly,
)
from shangmao.api.cockpit_queries_overview import (
    _query_header_only_overview,
    _query_orders_without_lines_overview,
    _query_partial_scope_overview,
    query_overview,
)
from shangmao.api.cockpit_schemas import (
    AvailabilityBlock,
    BootstrapResponse,
    DimensionNodeOption,
    DimensionOption,
    FilterOptions,
    ModuleCapabilities,
    ModuleDescriptor,
    SkuOption,
    TabDescriptor,
    TabEnvelope,
)
from shangmao.ontology.concepts import (
    _same_session_disclosure,
    stock_health_alerts,
    store_lifecycle,
)
from shangmao.ontology.inspect import inspect_ontology
from shangmao.ontology.lint import lint_ontology
from shangmao.ontology.scenarios import list_enabled_scenarios
from shangmao.targets.service import probe_target_profit_tab_status

__all__ = [
    "_SALES_READABLE_TABLES",
    "_STORE_LATEST_ROUTE_CTE",
    "_TABLE_AFFECTED_TABS",
    "_TAB_META",
    "CockpitFilters",
    "_build_week_matrix",
    "_collect_cockpit_connectors",
    "_compute_delivery_timeliness",
    "_compute_period_summary",
    "_date_in_period",
    "_dim_filter_join_and_where",
    "_disclosure_out",
    "_filtered_sales_base_sql",
    "_has_any_active_filters",
    "_has_header_only_orders",
    "_has_order_route_names",
    "_has_orders_without_lines",
    "_has_partial_scope_data",
    "_has_raw_order_salesperson",
    "_l1_ready",
    "_meta",
    "_month_bounds",
    "_month_in_period",
    "_pick_num_or_none",
    "_query_header_only_overview",
    "_query_orders_without_lines_overview",
    "_query_partial_scope_overview",
    "_sales_cust_scope_sql",
    "_unallocated_header_return_scope",
    "compute_period_gp2_components",
    "has_scope_filters",
    "is_likely_internal_account",
    "is_whole_calendar_months",
    "issue_detail_link",
    "load_alert_excluded_customer_keys",
    "make_detail_issuer_url",
    "make_detail_url",
    "median_quadrant",
    "query_bootstrap",
    "query_data_ontology",
    "query_efficiency",
    "query_operations",
    "query_overview",
    "query_products",
    "query_weekly",
    "resolve_filters",
    "round_cents_decimal",
    "round_decimal_buckets",
    "safe_ratio_pct",
    "table_has_rows",
]


# ─────────────────────────────────────────────────────────────────────────────
# Bootstrap
# ─────────────────────────────────────────────────────────────────────────────


def query_bootstrap(session: Session, viewer: ViewerContext) -> BootstrapResponse:
    filters = resolve_filters(session, viewer)
    l1_ok, _ = _l1_ready(session, viewer)
    header_only_ok = (not l1_ok) and (
        _has_header_only_orders(session, viewer) or _has_orders_without_lines(session, viewer)
    )
    partial_scope_ok = (not l1_ok) and (header_only_ok or _has_partial_scope_data(session, viewer))
    has_assign = table_has_rows(session, viewer, "std_assignments")
    has_snap = table_has_rows(session, viewer, "std_inventory_snapshots")
    has_deliv = table_has_rows(session, viewer, "std_deliveries")
    has_po = table_has_rows(session, viewer, "std_purchase_orders")
    has_counts = table_has_rows(session, viewer, "std_stock_counts")
    has_moves = table_has_rows(session, viewer, "std_inventory_moves")
    has_settle = table_has_rows(session, viewer, "std_settlements")
    has_fee = table_has_rows(session, viewer, "std_fee_items")
    has_ledger = table_has_rows(session, viewer, "fin_fee_ledger")
    has_ar = table_has_rows(session, viewer, "std_ar_snapshots")
    has_receipts = table_has_rows(session, viewer, "std_bank_receipts")

    # 预警角标计算
    silent_cnt = 0
    if l1_ok:
        lc = store_lifecycle(session, viewer.tenant_id, filters.as_of_date)
        silent_cnt = int(lc.summary.get("silent", 0)) + int(lc.summary.get("churn_risk", 0))

    stock_alert_cnt = 0
    if has_snap and l1_ok and viewer.role in STAFF_ROLE_SET:
        sh = stock_health_alerts(session, viewer.tenant_id, filters.as_of_date)
        stock_alert_cnt = (
            int(sh.summary.get("stockout_risk", 0))
            + int(sh.summary.get("overstock_risk", 0))
            + int(sh.summary.get("near_expiry", 0))
        )

    quarantine_cnt = 0
    coverage_summary: dict[str, Any] | None = None
    if viewer.role in STAFF_ROLE_SET:
        rep = inspect_ontology(session, viewer.tenant_id, role=viewer.role)
        quarantine_cnt = rep.quarantine_pending_rows
        coverage_summary = {
            "history_days": rep.history_days,
            "date_range": list(rep.date_range),
            "quarantine_pending_rows": rep.quarantine_pending_rows,
            "quarantine_pending_amount_cents": rep.quarantine_pending_amount_cents,
            "missing_cost_skus": rep.missing_cost_skus,
            "dimensions": rep.dimensions,
        }

    tabs: list[TabDescriptor] = []
    for tab_id, title, stage in _TAB_META:
        if viewer.role not in TAB_ROLES[tab_id]:
            continue
        status: Literal["ready", "partial", "locked"] = "ready"
        badge_count = 0
        badge_level: Literal["none", "info", "warn", "danger"] = "none"

        if tab_id == "overview":
            status = "ready" if l1_ok else ("partial" if partial_scope_ok else "locked")
        elif tab_id == "target-profit":
            status = probe_target_profit_tab_status(session, viewer)
        elif tab_id in ("weekly", "operations", "products"):
            status = "ready" if l1_ok else "locked"
            if tab_id == "operations" and silent_cnt > 0:
                badge_count = silent_cnt
                badge_level = "warn"
        elif tab_id == "efficiency":
            if l1_ok and has_assign:
                status = "ready"
            elif l1_ok and _has_raw_order_salesperson(session, viewer):
                status = "partial"
            else:
                status = "locked"
        elif tab_id == "data-ontology":
            status = "partial" if quarantine_cnt > 0 else "ready"
            if quarantine_cnt > 0:
                badge_count = quarantine_cnt
                badge_level = "danger"
        elif tab_id == "finance":
            if not l1_ok:
                status = "partial" if _has_orders_without_lines(session, viewer) else "locked"
            elif has_ledger and has_ar and has_settle:
                status = "ready"
            else:
                status = "partial"
        elif tab_id == "procurement":
            if not (has_snap or has_po):
                status = "locked"
            elif not (has_snap and has_po):
                status = "partial"
            if stock_alert_cnt > 0:
                badge_count = stock_alert_cnt
                badge_level = "warn"
        elif tab_id == "fulfillment":
            if not (has_deliv or has_counts or has_moves):
                status = "locked"
            elif not (has_deliv and has_counts and has_moves):
                status = "partial"
        elif tab_id == "expenses-roi":
            if not (has_fee or has_ledger or has_settle):
                status = "locked"
            elif not (has_fee and has_ledger and has_settle and has_receipts):
                status = "partial"

        tabs.append(
            TabDescriptor(
                id=tab_id,
                title=title,
                stage=stage,
                status=status,
                badge_count=badge_count,
                badge_level=badge_level,
            )
        )

    # 下拉选项（均走 RLS）
    months = [
        str(r[0])
        for r in session.execute(
            text(
                "SELECT DISTINCT to_char(business_date, 'YYYY-MM') AS ym"
                " FROM std_sales_orders WHERE tenant_id = :t ORDER BY ym DESC LIMIT 24"
            ),
            {"t": viewer.tenant_id},
        ).all()
    ]
    dim_rows = session.execute(
        text(
            "SELECT dim_key, name, target_entity_type FROM ont_dimensions"
            " WHERE tenant_id = :t ORDER BY dim_key"
        ),
        {"t": viewer.tenant_id},
    ).all()
    node_rows = session.execute(
        text(
            "SELECT dim_key, code, name FROM ont_dimension_nodes"
            " WHERE tenant_id = :t ORDER BY dim_key, code"
        ),
        {"t": viewer.tenant_id},
    ).all()
    nodes_by_dim: dict[str, list[DimensionNodeOption]] = {}
    for dk, ncode, nname in node_rows:
        nodes_by_dim.setdefault(str(dk), []).append(
            DimensionNodeOption(code=str(ncode), name=str(nname))
        )
    dimensions = [
        DimensionOption(
            dim_key=str(dk),
            name=str(dname),
            target_entity_type=str(ttype),
            nodes=nodes_by_dim.get(str(dk), []),
        )
        for dk, dname, ttype in dim_rows
    ]
    warehouses = [
        str(r[0])
        for r in session.execute(
            text("SELECT name FROM std_warehouses WHERE tenant_id = :t ORDER BY name"),
            {"t": viewer.tenant_id},
        ).all()
    ]
    skus_total_count = int(
        session.scalar(
            text("SELECT COUNT(*) FROM std_products WHERE tenant_id = :t"),
            {"t": viewer.tenant_id},
        )
        or 0
    )
    cust_scope_boot = _sales_cust_scope_sql(
        viewer, "COALESCE(o.delivery_store_id, o.billing_customer_id)"
    )
    sku_rows = session.execute(
        text(
            "SELECT p.sku, p.name, p.base_category"
            " FROM std_products p"
            " LEFT JOIN ("
            "   SELECT l.product_id, COUNT(l.product_id) AS cnt"
            "   FROM std_sales_order_lines l"
            "   JOIN std_sales_orders o ON o.order_id = l.order_id"
            f"   WHERE o.tenant_id = :t {cust_scope_boot}"
            "   GROUP BY l.product_id"
            " ) sc ON sc.product_id = p.product_id"
            " WHERE p.tenant_id = :t"
            " ORDER BY COALESCE(sc.cnt, 0) DESC, p.name ASC, p.sku ASC"
            " LIMIT 500"
        ),
        {"t": viewer.tenant_id},
    ).all()
    skus = [SkuOption(sku=str(s), name=str(n), base_category=str(c)) for s, n, c in sku_rows]
    categories = sorted(
        str(r[0])
        for r in session.execute(
            text(
                "SELECT DISTINCT base_category FROM std_products"
                " WHERE tenant_id = :t AND NULLIF(TRIM(base_category), '') IS NOT NULL"
                " ORDER BY base_category"
            ),
            {"t": viewer.tenant_id},
        ).all()
    )

    # 加载当前访问者在 RLS 策略下可见的自定义模块（兼容尚未建表的只读场景；sales 已授 SELECT）
    custom_modules: list[ModuleDescriptor] = []
    has_custom_tbl = bool(
        session.scalar(text("SELECT to_regclass('public.cockpit_custom_modules') IS NOT NULL"))
    )
    if has_custom_tbl:
        mod_rows = (
            session.execute(
                text(
                    """
                    SELECT module_id, slug, title, subtitle, icon, menu_group, pinned,
                           sort_order, visibility_scope, allowed_roles, compiled_effective_roles,
                           status, spec_version, created_by, updated_at, published_at
                    FROM cockpit_custom_modules
                    WHERE tenant_id = :t AND status <> 'archived'
                    ORDER BY pinned DESC, sort_order ASC, updated_at DESC, slug ASC
                    """
                ),
                {"t": viewer.tenant_id},
            )
            .mappings()
            .all()
        )
        for mr in mod_rows:
            custom_modules.append(
                ModuleDescriptor(
                    module_id=str(mr["module_id"]),
                    slug=str(mr["slug"]),
                    title=str(mr["title"]),
                    subtitle=str(mr["subtitle"] or ""),
                    icon=str(mr["icon"] or "layers"),
                    menu_group=mr["menu_group"],
                    pinned=bool(mr["pinned"]),
                    sort_order=int(mr["sort_order"]),
                    visibility_scope=mr["visibility_scope"],
                    allowed_roles=[str(r) for r in (mr["allowed_roles"] or [])],
                    compiled_effective_roles=[
                        str(r) for r in (mr["compiled_effective_roles"] or [])
                    ],
                    status=mr["status"],
                    spec_version=int(mr["spec_version"]),
                    created_by=str(mr["created_by"]),
                    updated_at=mr["updated_at"].isoformat() if mr["updated_at"] is not None else "",
                    published_at=(
                        mr["published_at"].isoformat() if mr["published_at"] is not None else None
                    ),
                )
            )

    module_caps = ModuleCapabilities(
        can_create=(viewer.role in STAFF_ROLE_SET and not viewer.is_demo),
        can_publish=(viewer.role in BOSS_ADMIN_ROLES and not viewer.is_demo),
        can_reorder=(viewer.role in BOSS_ADMIN_ROLES and not viewer.is_demo),
    )

    return BootstrapResponse(
        tenant_source="演示数据" if viewer.is_demo else "企业数据",
        role=viewer.role,
        user_id=viewer.user_id,
        is_demo=viewer.is_demo,
        can_write_ontology=(viewer.role in FINANCE_ROLES and not viewer.is_demo),
        tabs=tabs,
        filters=FilterOptions(
            default_period_start=filters.period_start,
            default_period_end=filters.period_end,
            default_as_of_date=filters.as_of_date,
            months=months,
            dimensions=dimensions,
            warehouses=warehouses,
            categories=categories,
            skus=skus,
            skus_total_count=skus_total_count,
        ),
        coverage_summary=coverage_summary,
        custom_modules=custom_modules,
        module_caps=module_caps,
    )



# ─────────────────────────────────────────────────────────────────────────────
# Tab 5: Data & Ontology (数据接入与本体，仅管理岗)
# ─────────────────────────────────────────────────────────────────────────────


def _collect_cockpit_connectors(config_dir: Path | None) -> list[dict[str, Any]]:
    from shangmao.config import config_directory, template_dir
    from shangmao.connectors.manifest import DiscoveredConnector, discover_connectors
    from shangmao.connectors.token_store import TokenStore

    folder = config_directory(config_dir)
    merged: dict[str, DiscoveredConnector] = {}
    tpl_root = template_dir()
    if tpl_root.is_dir():
        merged.update(discover_connectors(tpl_root))
    if folder.is_dir() and folder.resolve() != tpl_root.resolve():
        merged.update(discover_connectors(folder))

    items: list[dict[str, Any]] = []
    for name in sorted(merged):
        item = merged[name]
        if item.kind == "manifest" and item.manifest is not None:
            m = item.manifest
            amount_outs = [o for o in m.outputs if o.amount_unit != "none"]
            unit_verified = (
                all(o.amount_unit_verified for o in amount_outs) if amount_outs else True
            )
            token_valid: bool | None = None
            if m.mode == "local_mcp":
                try:
                    st = TokenStore(folder, subdir=m.security.token_store_dir).status(
                        m.connector_id
                    )
                    token_valid = bool(st.get("valid"))
                except ValueError:
                    token_valid = False
            cli_hint = (
                f"smb connectors login {m.connector_id}"
                if m.mode == "local_mcp" and not token_valid
                else f"smb connectors validate {m.connector_id}"
            )
            items.append(
                {
                    "name": m.connector_id,
                    "display_name": m.display_name,
                    "kind": item.kind,
                    "route": m.route,
                    "mode": m.mode,
                    "output_tables": [o.table for o in m.outputs],
                    "amount_unit_verified": unit_verified,
                    "token_valid": token_valid,
                    "cli_hint": cli_hint,
                }
            )
        else:
            items.append(
                {
                    "name": item.name,
                    "display_name": item.name,
                    "kind": item.kind,
                    "route": "A",
                    "mode": "file_import",
                    "output_tables": [],
                    "amount_unit_verified": False,
                    "token_valid": None,
                    "cli_hint": f"smb mapping check {item.path}",
                }
            )
    return items


def query_data_ontology(
    session: Session,
    viewer: ViewerContext,
    filters: CockpitFilters,
    *,
    config_dir: Path | None = None,
) -> TabEnvelope:
    rep = inspect_ontology(session, viewer.tenant_id, role=viewer.role)
    lint = lint_ontology(session, viewer.tenant_id, role=viewer.role)
    enabled_ids = {
        s["template_id"]
        for s in list_enabled_scenarios(session, viewer.tenant_id, role=viewer.role)
    }
    connectors_out = _collect_cockpit_connectors(config_dir)
    suffix = "&demo=1" if viewer.is_demo else ""

    contracts: list[dict[str, Any]] = []
    for tname, cnt in sorted(rep.table_counts.items()):
        stage, boards = _TABLE_AFFECTED_TABS.get(tname, ("L1", ["本体工作台"]))
        contracts.append(
            {
                "table_name": tname,
                "stage": stage,
                "row_count": cnt,
                "status": "已接入" if cnt > 0 else "未接入",
                "affected_tabs": boards,
            }
        )

    scenarios_out = []
    for sc in rep.scenarios:
        scenarios_out.append(
            {
                "key": sc.key,
                "title": sc.title,
                "status": sc.status,
                "enabled": sc.key in enabled_ids,
                "legacy_url": f"/?page={sc.key}{suffix}" if sc.key in enabled_ids else None,
                "missing_tables": sc.missing_tables,
                "missing_dimensions": sc.missing_dimensions,
                "notes": sc.notes,
            }
        )

    concepts_out = [
        {
            "key": c.key,
            "title": c.title,
            "status": c.status,
            "missing_tables": c.missing_tables,
            "missing_dimensions": c.missing_dimensions,
            "notes": c.notes,
        }
        for c in rep.concepts
    ]

    disc = _same_session_disclosure(
        session,
        viewer.tenant_id,
        caliber_note="本体覆盖度与数据契约地图（基于 core_v1.yaml 动态推导 + 一致性巡检）",
    )
    return TabEnvelope(
        tab="data-ontology",
        meta=_meta(viewer, filters),
        availability=AvailabilityBlock(status="ready"),
        data={
            "kpi": {
                "history_days": rep.history_days,
                "date_range": list(rep.date_range),
                "quarantine_pending_rows": rep.quarantine_pending_rows,
                "quarantine_pending_amount_cents": rep.quarantine_pending_amount_cents,
                "missing_cost_skus": rep.missing_cost_skus,
                "missing_expiry_snapshots": rep.missing_expiry_snapshots,
                "confirmed_rules_count": rep.ontology_counts.get("ont_link_rules", 0),
                "registered_connectors_count": len(connectors_out),
                "lint_errors_count": len(lint.errors),
                "lint_warnings_count": len(lint.warnings),
            },
            "connectors": connectors_out,
            "table_contracts": contracts,
            "ontology_counts": rep.ontology_counts,
            "dimensions": rep.dimensions,
            "concepts": concepts_out,
            "scenarios": scenarios_out,
            "quarantine_samples": rep.quarantine_samples,
            "next_actions": rep.next_actions,
            "lint": {"ok": lint.ok, "errors": lint.errors, "warnings": lint.warnings},
            "caliber_rules": [
                (
                    "净销售额 = 销售行(trade_qty×trade_unit_price_cents) − 退货行；"
                    "赠品剔除，红冲反向。"
                ),
                "毛利一 = 净销售额 − 已核成本；缺成本行剔除后单列披露，绝不按 0 估算。",
                "毛利二 = 毛利一 + 确认补偿 − 实际垫付；已冲减成本的返利仅披露防重复计入。",
                (
                    "唯一载体：FULFILLS / FEE_ATTRIBUTION / RECEIPT_ALLOCATION"
                    " 在视图层 coalesce 防重复计数。"
                ),
            ],
        },
        disclosure=_disclosure_out(disc, viewer),
    )


# ─────────────────────────────────────────────────────────────────────────────
# 单次签名 /d 链接按需重签校验
# ─────────────────────────────────────────────────────────────────────────────


def issue_detail_link(session: Session, viewer: ViewerContext, doc_ref: str) -> str:
    """在 rls_session 内验证可见性并签发新的单次 /d 链接。"""
    kind, _, ref = doc_ref.partition(":")
    if kind not in ("sales_order", "evidence") or not ref:
        raise ValueError("不支持的单据引用格式")
    if kind == "evidence":
        if viewer.role not in STAFF_ROLE_SET:
            raise PermissionError("当前岗位无权查看原始凭据")
        hit = session.scalar(
            text(
                "SELECT 1 FROM raw_documents"
                " WHERE tenant_id = :t AND payload->>'doc_no' = :ref LIMIT 1"
            ),
            {"t": viewer.tenant_id, "ref": ref},
        )
    else:
        hit = session.scalar(
            text("SELECT 1 FROM std_sales_orders WHERE tenant_id = :t AND doc_no = :ref LIMIT 1"),
            {"t": viewer.tenant_id, "ref": ref},
        )
    if not hit:
        raise LookupError("单据不存在或当前岗位无权访问")
    return make_detail_url(doc_ref, is_demo=viewer.is_demo)
