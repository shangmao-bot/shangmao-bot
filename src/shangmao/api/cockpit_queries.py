"""驾驶舱工作台确定性白名单查询引擎（WO-28A / 28B / 28C）。

硬规则：
1. 全部查询必须在调用者 rls_session 内执行，严禁切到 owner_session；
2. 禁止任何自由 SQL 拼接用户输入；所有筛选参数一律走 SQL 绑定变量；
3. 金额统一以整数分（*_cents）输出，元格式化仅在前端展示层完成；
4. sales 角色路径绝不引用成本列（unit_cost_cents）及财务/结算/挂起表，
   并在查询 std_customers / std_assignments 时显式加本人有效归属过滤；
5. 与 metrics.py / business_facts.py / fee_ledger.py / ontology/* 口径分毫不差。
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.cockpit_auth import (
    BOSS_ADMIN_ROLES,
    COST_VISIBLE_ROLES,
    FINANCE_ROLES,
    STAFF_ROLE_SET,
    TAB_ROLES,
    ViewerContext,
)
from shangmao.api.cockpit_schemas import (
    AvailabilityBlock,
    BootstrapResponse,
    CockpitMeta,
    DimensionNodeOption,
    DimensionOption,
    DisclosureOut,
    FilterOptions,
    ModuleCapabilities,
    ModuleDescriptor,
    SkuOption,
    TabDescriptor,
    TabEnvelope,
)
from shangmao.money import round_cents_decimal as round_cents_decimal
from shangmao.ontology.concepts import (
    Disclosure,
    _same_session_disclosure,
    distribution_and_active_skus,
    reorder_cycle_alerts,
    stock_health_alerts,
    store_lifecycle,
)
from shangmao.ontology.inspect import inspect_ontology
from shangmao.ontology.lint import lint_ontology
from shangmao.ontology.primitives import customer_dim_join_sql, run_primitive
from shangmao.ontology.scenarios import list_enabled_scenarios
from shangmao.reconcile.metrics import net_sales_cents, return_coverage_for_period
from shangmao.security.signed_link import sign_detail_link

# smb_sales 允许 SELECT 的表集合；其余表在 sales 路径直接视为不可见，严禁触碰
_SALES_READABLE_TABLES: frozenset[str] = frozenset(
    {
        "std_customers",
        "std_products",
        "std_warehouses",
        "std_assignments",
        "std_policies",
        "std_sales_orders",
        "std_sales_order_lines",
        "std_returns",
        "std_return_lines",
        "std_deliveries",
        "std_delivery_lines",
        "std_payments",
        "std_payment_allocations",
        "std_inventory_snapshots",
        "std_ar_snapshots",
        "kb_customer_matters",
        "kb_company_customer_facts",
        "kb_fact_product_tags",
        "ont_dimensions",
        "ont_dimension_nodes",
        "ont_entity_dimension_bindings",
        "ont_entity_attributes",
        "ont_concept_params",
    }
)

# 自动识别 ERP 客户档中的内部/业务员/测试/样品虚拟账号，避免污染客户流失与经营预警
_INTERNAL_ACCOUNT_RE = re.compile(
    r"(?:^业务员[-—_\s]|^员工[-—_\s]|^内部[-—_\s]|测试账号|测试门店|测试客户|^测试[-—_\s]?"
    r"|内部自用|公司自用|公司自购|样品领用|免费样品|试吃样品|赠品户|报损户|盘亏户|虚拟客户)",
    re.IGNORECASE,
)


def is_likely_internal_account(name: str | None) -> bool:
    """判断客户名是否为内部业务员/测试/样品等非外部终端账号。"""
    s = str(name or "").strip()
    if not s:
        return False
    return bool(_INTERNAL_ACCOUNT_RE.search(s))


def load_alert_excluded_customer_keys(session: Session, tenant_id: str) -> set[str]:
    """读取租户内老板已加入白名单（永久免预警）的客户标识集合（受 FORCE RLS 保护）。"""
    rows = session.execute(
        text(
            "SELECT entity_key FROM ont_entity_attributes"
            " WHERE tenant_id = :t"
            "   AND entity_type = 'customer'"
            "   AND attr_key = 'alert_exclude'"
            "   AND COALESCE(value_bool, FALSE) = TRUE"
            "   AND valid_to IS NULL"
        ),
        {"t": tenant_id},
    ).scalars().all()
    return {str(k) for k in rows if k is not None}

_TAB_META: tuple[tuple[str, str, Literal["L1", "L2", "L3"]], ...] = (
    ("overview", "总览", "L1"),
    ("weekly", "周度看板", "L1"),
    ("operations", "运营(门店&线路)", "L1"),
    ("products", "商品(铺货&动销)", "L1"),
    ("efficiency", "人效", "L1"),
    ("data-ontology", "数据接入与本体", "L1"),
    ("finance", "财务(毛利与应收)", "L3"),
    ("procurement", "采购与库存健康", "L2"),
    ("fulfillment", "仓配履约与盘点", "L2"),
    ("expenses-roi", "费用与投产", "L3"),
)

_TABLE_AFFECTED_TABS: dict[str, tuple[str, list[str]]] = {
    "std_customers": ("L1", ["总览", "运营", "商品", "人效"]),
    "std_products": ("L1", ["总览", "商品", "采购与库存健康"]),
    "std_warehouses": ("L1", ["采购与库存健康", "仓配履约与盘点"]),
    "std_assignments": ("L1", ["人效", "业务员片区RLS"]),
    "std_sales_orders": ("L1", ["总览", "周度看板", "运营", "商品", "人效", "财务"]),
    "std_sales_order_lines": ("L1", ["总览", "周度看板", "运营", "商品", "人效", "财务"]),
    "std_returns": ("L1", ["总览", "周度看板", "仓配履约"]),
    "std_return_lines": ("L1", ["总览", "周度看板", "仓配履约"]),
    "std_inventory_snapshots": ("L1", ["总览", "采购与库存健康"]),
    "std_deliveries": ("L2", ["运营", "仓配履约与盘点"]),
    "std_delivery_lines": ("L2", ["运营", "仓配履约与盘点"]),
    "std_purchase_orders": ("L2", ["采购与库存健康"]),
    "std_purchase_order_lines": ("L2", ["采购与库存健康"]),
    "std_inventory_moves": ("L2", ["仓配履约与盘点"]),
    "std_stock_counts": ("L2", ["仓配履约与盘点"]),
    "std_stock_count_lines": ("L2", ["仓配履约与盘点"]),
    "std_ar_snapshots": ("L3", ["总览", "财务"]),
    "std_payments": ("L3", ["财务"]),
    "std_settlements": ("L3", ["财务", "费用与投产"]),
    "std_settlement_lines": ("L3", ["财务", "费用与投产"]),
    "std_fee_items": ("L3", ["费用与投产"]),
    "std_bank_receipts": ("L3", ["财务", "费用与投产"]),
    "fin_fee_ledger": ("L3", ["总览", "财务", "费用与投产"]),
    "kb_company_customer_facts": ("L1", ["人效", "商品波动归因"]),
}


@dataclass(frozen=True)
class CockpitFilters:
    period_start: str
    period_end: str
    as_of_date: str
    dim_key: str | None = None
    dim_node: str | None = None
    dimension_as_of: Literal["event_date", "current"] = "event_date"
    warehouse: str | None = None
    sku: str | None = None
    category: str | None = None


def safe_ratio_pct(numerator: int | Decimal, denominator: int | Decimal) -> float | None:
    """确定性百分比计算（Decimal ROUND_HALF_UP 保留两位小数），分母<=0返回 None。"""
    den = Decimal(str(denominator))
    if den <= 0:
        return None
    num = Decimal(str(numerator))
    pct = (num * Decimal(100) / den).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return float(pct)


def round_decimal_buckets(buckets: list[tuple[str, Decimal]]) -> dict[str, int]:
    """按确定顺序累计取整，保证各分桶整数分之和严格等于总额取整值。"""
    out: dict[str, int] = {}
    running = Decimal(0)
    prev = 0
    for key, val in buckets:
        running += val
        cur = round_cents_decimal(running)
        out[key] = cur - prev
        prev = cur
    return out


def make_detail_url(doc_ref: str, *, is_demo: bool) -> str:
    url = sign_detail_link("/d", doc_ref)
    if is_demo:
        url += "&demo=1"
    return url


def make_detail_issuer_url(doc_ref: str, *, is_demo: bool) -> str:
    """返回不含 sig= 的按需签发入口；一次性 /d 签名仅在点击或调用 detail-link 时签发。"""
    url = f"/api/workbench/detail-link?doc_ref={quote(doc_ref, safe=':')}"
    if is_demo:
        url += "&demo=1"
    return url


def median_quadrant(
    items: list[dict[str, Any]],
    x_key: str,
    y_key: str,
    labels: tuple[str, str, str, str] = ("明星核心", "高潜培育", "走量低效", "待核收缩"),
) -> tuple[list[dict[str, Any]], float | None, float | None]:
    """按中位数划分四象限：(高x高y, 低x高y, 高x低y, 低x低y)；缺失坐标不按 0 补齐，标待核。"""
    if not items:
        return [], None, None
    valid = [
        item for item in items if item.get(x_key) is not None and item.get(y_key) is not None
    ]
    if not valid:
        return [{**item, "quadrant": "待核"} for item in items], None, None
    xs = sorted(float(item[x_key]) for item in valid)
    ys = sorted(float(item[y_key]) for item in valid)
    mid = len(valid) // 2
    x_med = xs[mid] if len(xs) % 2 == 1 else (xs[mid - 1] + xs[mid]) / 2.0
    y_med = ys[mid] if len(ys) % 2 == 1 else (ys[mid - 1] + ys[mid]) / 2.0
    enriched: list[dict[str, Any]] = []
    for item in items:
        if item.get(x_key) is None or item.get(y_key) is None:
            enriched.append({**item, "quadrant": "待核"})
            continue
        xv = float(item[x_key])
        yv = float(item[y_key])
        # 中位数退化为 0 时对 0 轴改用严格大于，避免 0 >= 0 把全量 0 值/长尾品误标为绿色核心象限
        hi_x = (xv > x_med) if x_med == 0 else (xv >= x_med)
        hi_y = (yv > y_med) if y_med == 0 else (yv >= y_med)
        if hi_x and hi_y:
            quad = labels[0]
        elif (not hi_x) and hi_y:
            quad = labels[1]
        elif hi_x and (not hi_y):
            quad = labels[2]
        else:
            quad = labels[3]
        enriched.append({**item, "quadrant": quad})
    return enriched, round(x_med, 2), round(y_med, 2)


_STORE_LATEST_ROUTE_CTE = """
store_latest_route AS MATERIALIZED (
    SELECT DISTINCT ON (COALESCE(delivery_store_id, billing_customer_id))
           COALESCE(delivery_store_id, billing_customer_id) AS store_id,
           NULLIF(TRIM(route_name), '') AS route_name
    FROM std_sales_orders
    WHERE tenant_id = :t AND NULLIF(TRIM(route_name), '') IS NOT NULL
    ORDER BY COALESCE(delivery_store_id, billing_customer_id),
             business_date DESC, order_id DESC
)
"""


def _has_order_route_names(session: Session, viewer: ViewerContext) -> bool:
    """只读探测订单表是否自带客户区域/线路字段（不写 ont_dimension_nodes）。"""
    cust_expr = "COALESCE(o.delivery_store_id, o.billing_customer_id)"
    return bool(
        session.scalar(
            text(
                f"SELECT 1 FROM std_sales_orders o"
                f" WHERE o.tenant_id = :t"
                f"   AND NULLIF(TRIM(o.route_name), '') IS NOT NULL"
                f"   {_sales_cust_scope_sql(viewer, cust_expr)}"
                f" LIMIT 1"
            ),
            {"t": viewer.tenant_id},
        )
    )


def _has_raw_order_salesperson(session: Session, viewer: ViewerContext) -> bool:
    """只读探测原始销售单是否含业务员/开单人字段（仅管理岗，绝不写 std_assignments）。"""
    if viewer.role not in STAFF_ROLE_SET:
        return False
    return bool(
        session.scalar(
            text(
                "SELECT 1 FROM raw_documents"
                " WHERE tenant_id = :t AND doc_type = 'sales_orders'"
                "   AND COALESCE("
                "         NULLIF(TRIM(payload->>'业务员'), ''),"
                "         NULLIF(TRIM(payload->>'salesperson'), ''),"
                "         NULLIF(TRIM(payload->>'经手人'), '')"
                "       ) IS NOT NULL"
                " LIMIT 1"
            ),
            {"t": viewer.tenant_id},
        )
    )


def _month_bounds(ym: str) -> tuple[str, str, str]:
    year_s, month_s = ym.split("-", 1)
    y, m = int(year_s), int(month_s)
    start = date(y, m, 1)
    end = date(y + 1, 1, 1) if m == 12 else date(y, m + 1, 1)
    as_of = end - timedelta(days=1)
    return start.isoformat(), end.isoformat(), as_of.isoformat()


def _disclosure_out(disc: Disclosure, viewer: ViewerContext) -> DisclosureOut:
    """销售岗隐藏全局挂起金额与行数；管理岗保留完整三态（包括 None 表示金额待核）。"""
    if viewer.role not in STAFF_ROLE_SET:
        out = DisclosureOut(
            cutoff_at=disc.cutoff_at,
            caliber_note=disc.caliber_note,
            quarantine_pending_rows=None,
            quarantine_pending_amount_cents=None,
            unbound_dimension_rows=disc.unbound_dimension_rows,
            missing_expiry_rows=disc.missing_expiry_rows,
            note=disc.note,
        )
        out._hide_quarantine = True
        return out
    return DisclosureOut(
        cutoff_at=disc.cutoff_at,
        caliber_note=disc.caliber_note,
        quarantine_pending_rows=disc.quarantine_pending_rows,
        quarantine_pending_amount_cents=disc.quarantine_pending_amount_cents,
        unbound_dimension_rows=disc.unbound_dimension_rows,
        missing_expiry_rows=disc.missing_expiry_rows,
        note=disc.note,
    )


def _meta(viewer: ViewerContext, filters: CockpitFilters) -> CockpitMeta:
    return CockpitMeta(
        tenant_source="演示数据" if viewer.is_demo else "企业数据",
        role=viewer.role,
        user_id=viewer.user_id,
        period_start=filters.period_start,
        period_end=filters.period_end,
        as_of_date=filters.as_of_date,
        dim_key=filters.dim_key,
        dim_node=filters.dim_node,
        dimension_as_of=filters.dimension_as_of,
        warehouse=filters.warehouse,
        sku=filters.sku,
        category=filters.category,
    )


def table_has_rows(session: Session, viewer: ViewerContext, table_name: str) -> bool:
    """在 rls_session 内检查某表对当前岗位是否有可见行（严禁越权触碰无权表）。"""
    if viewer.role not in STAFF_ROLE_SET:
        if table_name not in _SALES_READABLE_TABLES:
            return False
        if table_name == "std_assignments":
            hit = session.scalar(
                text(
                    "SELECT 1 FROM std_assignments"
                    " WHERE tenant_id = :t AND rep_user_id = current_setting('app.user_id', true)"
                    "   AND valid_to IS NULL LIMIT 1"
                ),
                {"t": viewer.tenant_id},
            )
            return bool(hit)
        if table_name == "std_sales_order_lines":
            hit = session.scalar(
                text(
                    "SELECT 1 FROM std_sales_order_lines l"
                    " JOIN std_sales_orders o ON o.order_id = l.order_id"
                    " WHERE o.tenant_id = :t LIMIT 1"
                ),
                {"t": viewer.tenant_id},
            )
            return bool(hit)
        if table_name == "std_return_lines":
            hit = session.scalar(
                text(
                    "SELECT 1 FROM std_return_lines l"
                    " JOIN std_returns r ON r.return_id = l.return_id"
                    " WHERE r.tenant_id = :t LIMIT 1"
                ),
                {"t": viewer.tenant_id},
            )
            return bool(hit)
        if table_name == "std_customers":
            hit = session.scalar(
                text(
                    "SELECT 1 FROM std_customers c"
                    " JOIN std_assignments a ON a.tenant_id = c.tenant_id"
                    "  AND a.customer_id = c.customer_id"
                    "  AND a.rep_user_id = current_setting('app.user_id', true)"
                    "  AND a.valid_to IS NULL"
                    " WHERE c.tenant_id = :t LIMIT 1"
                ),
                {"t": viewer.tenant_id},
            )
            return bool(hit)

    if table_name not in _TABLE_AFFECTED_TABS and table_name not in _SALES_READABLE_TABLES:
        raise ValueError(f"未登记的表名: {table_name}")
    hit = session.scalar(
        text(f"SELECT 1 FROM {table_name} WHERE tenant_id = :t LIMIT 1"),
        {"t": viewer.tenant_id},
    )
    return bool(hit)


def resolve_filters(
    session: Session,
    viewer: ViewerContext,
    *,
    period_start: str | None = None,
    period_end: str | None = None,
    preset: str | None = None,
    as_of_date: str | None = None,
    dim_key: str | None = None,
    dim_node: str | None = None,
    dimension_as_of: Literal["event_date", "current"] = "event_date",
    warehouse: str | None = None,
    sku: str | None = None,
    category: str | None = None,
) -> CockpitFilters:
    """解析默认期间与筛选条件（默认取最新有数自然月）。"""
    max_bdate = session.scalar(
        text("SELECT MAX(business_date) FROM std_sales_orders WHERE tenant_id = :t"),
        {"t": viewer.tenant_id},
    )
    ref_d: date | None = max_bdate if isinstance(max_bdate, date) else None
    if ref_d is None:
        raw_dates: list[date] = []
        snap_max = session.scalar(
            text("SELECT MAX(snapshot_date) FROM std_inventory_snapshots WHERE tenant_id = :t"),
            {"t": viewer.tenant_id},
        )
        if isinstance(snap_max, date):
            raw_dates.append(snap_max)
        if viewer.role in STAFF_ROLE_SET:
            rd_rows = session.execute(
                text(
                    "SELECT doc_type, payload FROM raw_documents"
                    " WHERE tenant_id = :t"
                    "   AND doc_type IN ("
                    "     'qince_delivery_header', 'qince_monthly_report',"
                    "     'lakala_pos_outbound', 'lakala_sales_summary'"
                    "   )"
                    " ORDER BY id DESC LIMIT 200"
                ),
                {"t": viewer.tenant_id},
            ).all()
            for rdt, rpl in rd_rows:
                pl = dict(rpl or {})
                cand = ""
                if rdt == "qince_delivery_header":
                    cand = str(
                        pl.get("发货日期") or pl.get("发货时间") or pl.get("business_date") or ""
                    )[:10]
                elif rdt == "qince_monthly_report":
                    ym_raw = str(
                        pl.get("月份") or pl.get("统计月份") or pl.get("month") or ""
                    )
                    ym = ym_raw.replace("/", "-")[:7]
                    if len(ym) == 7 and ym[4] == "-":
                        cand = f"{ym}-01"
                elif rdt == "lakala_pos_outbound":
                    cand = str(
                        pl.get("创建时间") or pl.get("出库时间") or pl.get("出库日期") or ""
                    )[:10]
                elif rdt == "lakala_sales_summary":
                    cand = str(
                        pl.get("日期") or pl.get("业务日期") or pl.get("统计日期") or ""
                    )[:10]
                if cand:
                    with contextlib.suppress(ValueError):
                        raw_dates.append(date.fromisoformat(cand))
        ref_d = max(raw_dates) if raw_dates else date.today()

    if period_start and period_end:
        ps = period_start
        pe = period_end
        as_of = as_of_date or (date.fromisoformat(pe) - timedelta(days=1)).isoformat()
    elif preset == "7d":
        end_d = ref_d + timedelta(days=1)
        start_d = ref_d - timedelta(days=6)
        ps, pe, as_of = start_d.isoformat(), end_d.isoformat(), (as_of_date or ref_d.isoformat())
    elif preset == "30d":
        end_d = ref_d + timedelta(days=1)
        start_d = ref_d - timedelta(days=29)
        ps, pe, as_of = start_d.isoformat(), end_d.isoformat(), (as_of_date or ref_d.isoformat())
    else:
        ps, pe, default_as_of = _month_bounds(ref_d.strftime("%Y-%m"))
        as_of = as_of_date or default_as_of

    clean_dim_key = (dim_key or "").strip() or None
    clean_dim_node = (dim_node or "").strip() or None
    if clean_dim_key is None:
        clean_dim_node = None

    return CockpitFilters(
        period_start=ps,
        period_end=pe,
        as_of_date=as_of,
        dim_key=clean_dim_key,
        dim_node=clean_dim_node,
        dimension_as_of=dimension_as_of,
        warehouse=(warehouse or "").strip() or None,
        sku=(sku or "").strip() or None,
        category=(category or "").strip() or None,
    )


def _sales_cust_scope_sql(viewer: ViewerContext, cust_id_expr: str) -> str:
    if viewer.role in STAFF_ROLE_SET:
        return ""
    return (
        f" AND EXISTS (SELECT 1 FROM std_assignments sa"
        f" WHERE sa.tenant_id = :t AND sa.customer_id = {cust_id_expr}"
        f"   AND sa.rep_user_id = current_setting('app.user_id', true)"
        f"   AND sa.valid_to IS NULL)"
    )


def _dim_filter_join_and_where(
    filters: CockpitFilters, store_expr: str, date_expr: str
) -> tuple[str, str]:
    # 仅在选定了具体维度节点时才需下推过滤；未选节点时不做多余三表连接
    if not filters.dim_key or not filters.dim_node:
        return "", ""
    dim_date = date_expr if filters.dimension_as_of == "event_date" else "CAST(:as_of AS date)"
    join_sql = customer_dim_join_sql(
        dim_date,
        store_expr,
        alias="fdn",
        dim_param=":dk",
        join_kind="JOIN",
        node_code_param=":dnode",
    )
    return join_sql, ""


def _filtered_sales_base_sql(
    viewer: ViewerContext,
    filters: CockpitFilters,
    *,
    include_cost: bool = False,
) -> tuple[str, dict[str, Any]]:
    """构造单事实域（销售订单 + 销退单含已确认单头退单，剔除赠品，红冲反向）过滤 CTE。"""
    dim_join_o, dim_where_o = _dim_filter_join_and_where(
        filters, "COALESCE(o.delivery_store_id, o.billing_customer_id)", "o.business_date"
    )
    dim_join_r, dim_where_r = _dim_filter_join_and_where(
        filters, "r.customer_id", "r.business_date"
    )
    cost_expr_o = (
        "(CASE WHEN l.unit_cost_cents IS NULL THEN NULL"
        " ELSE (CASE WHEN o.is_reversal THEN -1 ELSE 1 END) * l.base_qty * l.unit_cost_cents END)"
        if include_cost
        else "CAST(NULL AS numeric)"
    )
    # 退货行目前无成本列，仅销售行核算成本覆盖，与 metrics.gross_profit_one_cents 口径一致
    cost_expr_r = "CAST(NULL AS numeric)"
    hdr_ret_union = ""
    if not filters.sku and not filters.category:
        hdr_ret_union = f"""
        UNION ALL
        SELECT 'return'::text AS kind,
               r.return_id AS doc_id,
               r.doc_no,
               r.business_date AS bdate,
               r.customer_id AS store_id,
               r.is_reversal,
               CAST(NULL AS BIGINT) AS product_id,
               CAST(NULL AS TEXT) AS sku,
               CAST(NULL AS TEXT) AS product_name,
               CAST(NULL AS TEXT) AS base_category,
               CAST(0 AS numeric) AS signed_base_qty,
               (CASE WHEN r.is_reversal THEN 1 ELSE -1 END)
                 * r.header_return_amount_cents AS net_amount,
               CAST(0 AS numeric) AS gross_sale_amount,
               (CASE WHEN r.is_reversal THEN -1 ELSE 1 END)
                 * r.header_return_amount_cents AS return_amount,
               CAST(NULL AS numeric) AS cost_amount,
               0 AS missing_cost_flag,
               CAST(NULL AS TEXT) AS route_name
        FROM std_returns r
        {dim_join_r}
        WHERE r.tenant_id = :t
          AND r.business_date >= :ps AND r.business_date < :pe
          AND r.return_status = 'confirmed'
          AND r.header_return_amount_cents IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM std_return_lines rl WHERE rl.return_id = r.return_id
          )
          {dim_where_r}
          {_sales_cust_scope_sql(viewer, "r.customer_id")}"""
    sql = f"""
    WITH filtered_lines AS (
        SELECT 'sale'::text AS kind,
               o.order_id AS doc_id,
               o.doc_no,
               o.business_date AS bdate,
               COALESCE(o.delivery_store_id, o.billing_customer_id) AS store_id,
               o.is_reversal,
               p.product_id,
               p.sku,
               p.name AS product_name,
               p.base_category,
               (CASE WHEN o.is_reversal THEN -1 ELSE 1 END) * l.base_qty AS signed_base_qty,
               (CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
                 * l.trade_qty * l.trade_unit_price_cents AS net_amount,
               (CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
                 * l.trade_qty * l.trade_unit_price_cents AS gross_sale_amount,
               CAST(0 AS numeric) AS return_amount,
               {cost_expr_o} AS cost_amount,
               (CASE WHEN {cost_expr_o} IS NULL THEN 1 ELSE 0 END) AS missing_cost_flag,
               NULLIF(TRIM(o.route_name), '') AS route_name
        FROM std_sales_orders o
        JOIN std_sales_order_lines l ON l.order_id = o.order_id
        JOIN std_products p ON p.product_id = l.product_id
        {dim_join_o}
        WHERE o.tenant_id = :t
          AND o.business_date >= :ps AND o.business_date < :pe
          AND o.order_status <> 'pending_confirmation'
          AND NOT l.is_free_gift
          AND (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))
          AND (CAST(:cat AS text) IS NULL OR p.base_category = CAST(:cat AS text))
          {dim_where_o}
          {_sales_cust_scope_sql(viewer, "COALESCE(o.delivery_store_id, o.billing_customer_id)")}
        UNION ALL
        SELECT 'return'::text AS kind,
               r.return_id AS doc_id,
               r.doc_no,
               r.business_date AS bdate,
               r.customer_id AS store_id,
               r.is_reversal,
               p.product_id,
               p.sku,
               p.name AS product_name,
               p.base_category,
               (CASE WHEN r.is_reversal THEN 1 ELSE -1 END) * l.base_qty AS signed_base_qty,
               (CASE WHEN r.is_reversal THEN 1 ELSE -1 END)
                 * l.trade_qty * l.trade_unit_price_cents AS net_amount,
               CAST(0 AS numeric) AS gross_sale_amount,
               (CASE WHEN r.is_reversal THEN -1 ELSE 1 END)
                 * l.trade_qty * l.trade_unit_price_cents AS return_amount,
               {cost_expr_r} AS cost_amount,
               0 AS missing_cost_flag,
               CAST(NULL AS TEXT) AS route_name
        FROM std_returns r
        JOIN std_return_lines l ON l.return_id = r.return_id
        JOIN std_products p ON p.product_id = l.product_id
        {dim_join_r}
        WHERE r.tenant_id = :t
          AND r.business_date >= :ps AND r.business_date < :pe
          AND r.return_status = 'confirmed'
          AND NOT l.is_free_gift
          AND (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))
          AND (CAST(:cat AS text) IS NULL OR p.base_category = CAST(:cat AS text))
          {dim_where_r}
          {_sales_cust_scope_sql(viewer, "r.customer_id")}
        {hdr_ret_union}
    )
    """
    params: dict[str, Any] = {
        "t": viewer.tenant_id,
        "ps": filters.period_start,
        "pe": filters.period_end,
        "as_of": filters.as_of_date,
        "dk": filters.dim_key,
        "dnode": filters.dim_node,
        "sku": filters.sku,
        "cat": filters.category,
    }
    return sql, params


def _l1_ready(session: Session, viewer: ViewerContext) -> tuple[bool, list[str]]:
    req = ("std_customers", "std_sales_orders", "std_sales_order_lines")
    missing = [t for t in req if not table_has_rows(session, viewer, t)]
    return len(missing) == 0, missing


def _has_header_only_orders(session: Session, viewer: ViewerContext) -> bool:
    if not (
        table_has_rows(session, viewer, "std_customers")
        and table_has_rows(session, viewer, "std_sales_orders")
        and not table_has_rows(session, viewer, "std_sales_order_lines")
    ):
        return False
    return bool(
        session.scalar(
            text(
                "SELECT 1 FROM std_sales_orders"
                " WHERE tenant_id = :t AND order_status = 'header_only' LIMIT 1"
            ),
            {"t": viewer.tenant_id},
        )
    )


def _has_orders_without_lines(session: Session, viewer: ViewerContext) -> bool:
    """检查是否存在非 header_only 的订单（如全被待财务确认、歧义挂起或隔离，0 确认行）。"""
    return (
        table_has_rows(session, viewer, "std_customers")
        and table_has_rows(session, viewer, "std_sales_orders")
        and not table_has_rows(session, viewer, "std_sales_order_lines")
        and not _has_header_only_orders(session, viewer)
    )


def _has_partial_scope_data(session: Session, viewer: ViewerContext) -> bool:
    """检查是否存在无需 L1 销售三表即可单独展示的最小单表数据（纯库存/纯发货/月报/云收银）。"""
    if table_has_rows(session, viewer, "std_inventory_snapshots"):
        return True
    if viewer.role in STAFF_ROLE_SET:
        hit = session.scalar(
            text(
                "SELECT 1 FROM raw_documents"
                " WHERE tenant_id = :t"
                "   AND doc_type IN ("
                "     'zhoupu_inventory_raw', 'zhoupu_ambiguous_sales_line',"
                "     'zhoupu_pending_return', 'qince_delivery_header',"
                "     'qince_monthly_report', 'qince_visit', 'qince_daily',"
                "     'lakala_pos_product_stock', 'lakala_pos_outbound',"
                "     'lakala_sales_summary'"
                "   )"
                " LIMIT 1"
            ),
            {"t": viewer.tenant_id},
        )
        return bool(hit)
    return False


def has_scope_filters(filters: CockpitFilters) -> bool:
    """判断是否存在会缩窄营业范围的筛选（节点/SKU/品类）；仅选分组 dim_key 不算缩窄。"""
    return bool(filters.dim_node or filters.sku or filters.category)


def is_whole_calendar_months(
    period_start: str, period_end: str, as_of_date: str | None = None
) -> bool:
    """判断期间是否为完整自然月（起止均为每月1日，且截止日为期末前一日）。"""
    ps = date.fromisoformat(period_start)
    pe = date.fromisoformat(period_end)
    if ps >= pe or ps.day != 1 or pe.day != 1:
        return False
    return as_of_date is None or date.fromisoformat(as_of_date) == pe - timedelta(days=1)


def compute_period_gp2_components(
    session: Session,
    tenant_id: str,
    period_start: str,
    as_of_date: str,
    gp1_cents: int,
) -> tuple[int, int, int, int]:
    """跨单月/多月统一核算毛利二分量：(确认补偿, 实际垫付, 毛利二, 已冲减成本披露)。"""
    from shangmao.finance.fee_ledger import gross_profit_two_cents

    p_start_ym = period_start[:7]
    p_end_ym = as_of_date[:7]
    l_row = session.execute(
        text(
            "SELECT COALESCE(SUM(confirmed_comp_cents), 0),"
            "       COALESCE(SUM(advanced_cents), 0),"
            "       COALESCE(SUM(cost_offset_cents), 0)"
            " FROM fin_fee_ledger"
            " WHERE tenant_id = :t AND period >= :pstart AND period <= :pend"
        ),
        {"t": tenant_id, "pstart": p_start_ym, "pend": p_end_ym},
    ).one()
    comp_cents = int(l_row[0] or 0)
    adv_cents = int(l_row[1] or 0)
    offset_cents = int(l_row[2] or 0)
    if p_start_ym == p_end_ym:
        gp2_cents, offset_cents = gross_profit_two_cents(
            session, tenant_id, p_start_ym, gp1_cents
        )
    else:
        gp2_cents = gp1_cents + comp_cents - adv_cents
    return comp_cents, adv_cents, gp2_cents, offset_cents


def _has_any_active_filters(filters: CockpitFilters) -> bool:
    return bool(filters.dim_key or filters.dim_node or filters.sku or filters.category)


def _unallocated_header_return_scope(
    session: Session, viewer: ViewerContext, filters: CockpitFilters
) -> tuple[bool, set[str], set[str]]:
    """检查期间内是否存在已确认但缺商品明细行的单头退单（按日/自然周返回受影响集合）。"""
    dim_join_r, dim_where_r = _dim_filter_join_and_where(
        filters, "r.customer_id", "r.business_date"
    )
    rows = session.execute(
        text(
            f"""
            SELECT DISTINCT
                   r.business_date::text AS bdate,
                   to_char(date_trunc('week', r.business_date)::date, 'IYYY-"W"IW') AS wlabel
            FROM std_returns r
            {dim_join_r}
            WHERE r.tenant_id = :t
              AND r.business_date >= CAST(:ps AS date)
              AND r.business_date < CAST(:pe AS date)
              AND r.return_status = 'confirmed'
              AND r.header_return_amount_cents IS NOT NULL
              AND r.header_return_amount_cents <> 0
              AND NOT EXISTS (
                  SELECT 1 FROM std_return_lines rl WHERE rl.return_id = r.return_id
              )
              {dim_where_r}
              {_sales_cust_scope_sql(viewer, "r.customer_id")}
            """
        ),
        {
            "t": viewer.tenant_id,
            "ps": filters.period_start,
            "pe": filters.period_end,
            "as_of": filters.as_of_date,
            "dk": filters.dim_key,
            "dnode": filters.dim_node,
        },
    ).mappings().all()
    dates_s = {str(r["bdate"]) for r in rows}
    weeks_s = {str(r["wlabel"]) for r in rows}
    return bool(rows), dates_s, weeks_s


def _compute_period_summary(
    session: Session, viewer: ViewerContext, filters: CockpitFilters
) -> dict[str, Any]:
    include_cost = viewer.role in COST_VISIBLE_ROLES
    cte, params = _filtered_sales_base_sql(viewer, filters, include_cost=include_cost)
    row = session.execute(
        text(
            f"""
            {cte}
            SELECT
                COALESCE(SUM(gross_sale_amount), 0) AS gross_sales_dec,
                COALESCE(SUM(return_amount), 0) AS return_dec,
                COALESCE(SUM(net_amount), 0) AS net_dec,
                COUNT(DISTINCT CASE WHEN kind = 'sale' AND NOT is_reversal THEN doc_no END)
                  AS valid_order_count,
                COUNT(DISTINCT CASE WHEN kind = 'sale' AND NOT is_reversal THEN store_id END)
                  AS active_store_count,
                COUNT(DISTINCT CASE WHEN kind = 'sale' AND NOT is_reversal THEN sku END)
                  AS active_sku_count
            FROM filtered_lines
            """
        ),
        params,
    ).mappings().one()

    ret_cov = return_coverage_for_period(
        session, viewer.tenant_id, filters.period_start, filters.period_end
    )
    sku_or_cat_filtered = bool(filters.sku or filters.category)
    has_unalloc_hdr, unalloc_dates, _ = (
        _unallocated_header_return_scope(session, viewer, filters)
        if sku_or_cat_filtered
        else (False, set(), set())
    )

    gross_sales = round_cents_decimal(Decimal(str(row["gross_sales_dec"] or 0)))
    returns = round_cents_decimal(Decimal(str(row["return_dec"] or 0)))
    if not _has_any_active_filters(filters):
        net_sales = net_sales_cents(
            session, viewer.tenant_id, filters.period_start, filters.period_end
        )
    else:
        net_sales = round_cents_decimal(Decimal(str(row["net_dec"] or 0)))

    pend_row = session.execute(
        text(
            "SELECT COUNT(*) AS cnt,"
            "       COALESCE(SUM(COALESCE(("
            "           SELECT SUM(l.trade_qty * l.trade_unit_price_cents)"
            "           FROM std_sales_order_lines l"
            "           WHERE l.order_id = o.order_id AND NOT l.is_free_gift"
            "       ), o.header_order_amount_cents, 0)), 0) AS amt_dec"
            " FROM std_sales_orders o"
            " WHERE o.tenant_id = :t"
            "   AND o.order_status = 'pending_confirmation'"
            "   AND o.business_date >= :ps AND o.business_date < :pe"
            + _sales_cust_scope_sql(
                viewer, "COALESCE(o.delivery_store_id, o.billing_customer_id)"
            )
        ),
        {"t": viewer.tenant_id, "ps": filters.period_start, "pe": filters.period_end},
    ).mappings().one()

    ret_ok = bool(ret_cov["complete"]) and not has_unalloc_hdr
    ret_cov_status = (
        ret_cov["status"]
        if not ret_cov["complete"]
        else ("unallocated_header_returns" if has_unalloc_hdr else "complete")
    )
    ret_missing_dates = sorted(set(ret_cov["missing_dates"]) | unalloc_dates)
    ret_cov_note = (
        ret_cov["note"]
        if not ret_cov["complete"]
        else (
            "存在已确认无 SKU 单头退单，按商品或品类筛选时销退金额、净销售额与销退率待核"
            if has_unalloc_hdr
            else ""
        )
    )
    returns_out: int | None = returns if ret_ok else None
    net_sales_out: int | None = net_sales if ret_ok else None
    ret_rate_out: float | None = safe_ratio_pct(returns, gross_sales) if ret_ok else None

    summary: dict[str, Any] = {
        "gross_sales_cents": gross_sales,
        "returns_cents": returns_out,
        "net_sales_cents": net_sales_out,
        "return_rate_pct": ret_rate_out,
        "return_coverage_status": ret_cov_status,
        "return_coverage_missing_dates": ret_missing_dates,
        "return_coverage_note": ret_cov_note,
        "pending_confirmation_order_count": int(pend_row["cnt"] or 0),
        "pending_confirmation_amount_cents": round_cents_decimal(
            Decimal(str(pend_row["amt_dec"] or 0))
        ),
        "valid_order_count": int(row["valid_order_count"] or 0),
        "active_store_count": int(row["active_store_count"] or 0),
        "active_sku_count": int(row["active_sku_count"] or 0),
    }

    if include_cost:
        gp_row = session.execute(
            text(
                f"""
                {cte}
                SELECT
                    COALESCE(SUM(
                        CASE WHEN kind = 'sale' AND missing_cost_flag = 0
                             THEN net_amount - cost_amount ELSE 0 END
                    ), 0) AS gp1_dec,
                    COALESCE(
                        SUM(CASE WHEN kind = 'sale' AND missing_cost_flag = 0 THEN 1 ELSE 0 END),
                        0
                    ) AS covered_cost_rows,
                    COALESCE(SUM(CASE WHEN kind = 'sale' THEN missing_cost_flag ELSE 0 END), 0)
                      AS missing_cost_rows,
                    COALESCE(SUM(
                        CASE WHEN kind = 'sale' AND missing_cost_flag = 1
                             THEN net_amount ELSE 0 END
                    ), 0) AS missing_cost_rev_dec,
                    COALESCE(SUM(
                        CASE WHEN kind = 'sale' AND missing_cost_flag = 0
                             THEN net_amount ELSE 0 END
                    ), 0) AS covered_sales_dec,
                    COALESCE(SUM(
                        CASE WHEN kind = 'sale' AND missing_cost_flag = 0
                             THEN cost_amount ELSE 0 END
                    ), 0) AS confirmed_cost_dec
                FROM filtered_lines
                """
            ),
            params,
        ).mappings().one()
        gp1_raw = round_cents_decimal(Decimal(str(gp_row["gp1_dec"] or 0)))
        cov_rows = int(gp_row["covered_cost_rows"] or 0)
        miss_rows = int(gp_row["missing_cost_rows"] or 0)
        tot_cost_rows = cov_rows + miss_rows
        cov_sales = round_cents_decimal(Decimal(str(gp_row["covered_sales_dec"] or 0)))
        conf_cost = round_cents_decimal(Decimal(str(gp_row["confirmed_cost_dec"] or 0)))
        gp1_rounding_diff = (cov_sales - conf_cost) - gp1_raw
        if tot_cost_rows == 0 or (miss_rows > 0 and cov_rows == 0):
            cov_status = "none"
            gp1_out: int | None = None
            gm1_out: float | None = None
        elif miss_rows > 0:
            cov_status = "partial"
            gp1_out = gp1_raw
            gm1_out = safe_ratio_pct(gp1_raw, cov_sales)
        else:
            cov_status = "complete"
            gp1_out = gp1_raw
            gm1_out = safe_ratio_pct(gp1_raw, cov_sales)
        summary["gross_profit_one_cents"] = gp1_out
        summary["gross_margin_one_pct"] = gm1_out
        summary["covered_cost_rows"] = cov_rows
        summary["total_cost_rows"] = tot_cost_rows
        summary["cost_coverage_status"] = cov_status
        summary["missing_cost_rows"] = miss_rows
        summary["missing_cost_revenue_cents"] = round_cents_decimal(
            Decimal(str(gp_row["missing_cost_rev_dec"] or 0))
        )
        summary["covered_sales_cents"] = cov_sales
        summary["confirmed_cost_cents"] = conf_cost
        summary["gp1_rounding_diff_cents"] = gp1_rounding_diff
    return summary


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
                "         WHERE o.order_status IS DISTINCT FROM 'pending_confirmation'"
                "       ) AS confirmed_count,"
                "       COALESCE("
                "         SUM(o.header_order_amount_cents)"
                "           FILTER (WHERE o.order_status IS DISTINCT FROM 'pending_confirmation'),"
                "         0"
                "       ) AS total_amount_cents,"
                "       COUNT(o.header_order_amount_cents)"
                "         FILTER (WHERE o.order_status IS DISTINCT FROM 'pending_confirmation')"
                "         AS priced_count,"
                "       COUNT(*) FILTER ("
                "         WHERE o.order_status IS DISTINCT FROM 'pending_confirmation'"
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
                "         FILTER (WHERE o.order_status IS DISTINCT FROM 'pending_confirmation')"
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
        f"期间 {filters.period_start} 至 {filters.period_end}："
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


def _pick_num_or_none(payload: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    for k in keys:
        if k not in payload:
            continue
        raw = payload[k]
        if raw is None:
            continue
        s = str(raw).strip().replace(",", "")
        if s == "":
            continue
        try:
            dec = Decimal(s)
        except (InvalidOperation, ValueError):
            continue
        if not dec.is_finite():
            continue
        return float(dec)
    return None


def _date_in_period(raw_val: Any, ps: str, pe: str) -> bool:
    s = str(raw_val or "").strip()
    if len(s) < 10:
        return False
    d_str = s[:10]
    try:
        d = date.fromisoformat(d_str)
    except ValueError:
        return False
    return ps <= d.isoformat() < pe


def _month_in_period(raw_val: Any, ps: str, pe: str) -> bool:
    s = str(raw_val or "").strip().replace("/", "-")
    if len(s) < 7:
        return False
    ym = s[:7]
    if not (len(ym) == 7 and ym[4] == "-" and ym[:4].isdigit() and ym[5:7].isdigit()):
        return False
    ps_d = date.fromisoformat(ps)
    pe_last = date.fromisoformat(pe) - timedelta(days=1)
    if pe_last < ps_d:
        return ym == ps_d.strftime("%Y-%m")
    return ps_d.strftime("%Y-%m") <= ym <= pe_last.strftime("%Y-%m")


def _query_partial_scope_overview(
    session: Session,
    viewer: ViewerContext,
    filters: CockpitFilters,
    disc: Disclosure,
) -> TabEnvelope:
    """最小单表起步模式总览（纯库存 / 发货单 / 月报 / 云收银），按所选期间过滤带日期表。"""
    snap_rows = (
        session.execute(
            text(
                "WITH latest AS ("
                "  SELECT DISTINCT ON (s.warehouse_id, s.product_id)"
                "         s.snapshot_date::text AS snapshot_date,"
                "         w.name AS warehouse_name,"
                "         p.sku, p.name AS product_name,"
                "         s.on_hand, s.allocated, s.available"
                "  FROM std_inventory_snapshots s"
                "  JOIN std_warehouses w ON w.warehouse_id = s.warehouse_id"
                "  JOIN std_products p ON p.product_id = s.product_id"
                "  WHERE s.tenant_id = :t"
                "  ORDER BY s.warehouse_id, s.product_id, s.snapshot_date DESC"
                ") SELECT * FROM latest ORDER BY warehouse_name, sku LIMIT 100"
            ),
            {"t": viewer.tenant_id},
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
        f"期间 {filters.period_start}~{filters.period_end} 已在当前已有报表范围内开放核查，"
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
    pend_row = session.execute(
        text(
            "SELECT COUNT(*) AS cnt,"
            "       COALESCE(SUM(COALESCE(o.header_order_amount_cents, 0)), 0) AS amt_dec"
            " FROM std_sales_orders o"
            " WHERE o.tenant_id = :t"
            "   AND o.order_status = 'pending_confirmation'"
            "   AND o.business_date >= :ps AND o.business_date < :pe"
            + _sales_cust_scope_sql(
                viewer, "COALESCE(o.delivery_store_id, o.billing_customer_id)"
            )
        ),
        {"t": viewer.tenant_id, "ps": filters.period_start, "pe": filters.period_end},
    ).mappings().one()
    pend_cnt = int(pend_row["cnt"] or 0)
    pend_amt = round_cents_decimal(Decimal(str(pend_row["amt_dec"] or 0)))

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
                "detail": f"涉及计划金额 {pend_amt / 100:.2f} 元已单列，未计入已确认销售",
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
        amb_cnt = int(
            session.scalar(
                text(
                    "SELECT COUNT(*) FROM raw_documents"
                    " WHERE tenant_id = :t AND doc_type = 'zhoupu_ambiguous_sales_line'"
                ),
                {"t": viewer.tenant_id},
            )
            or 0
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
        f"期间 {filters.period_start} 至 {filters.period_end}："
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


def _compute_delivery_timeliness(
    session: Session, viewer: ViewerContext, filters: CockpitFilters
) -> dict[str, Any]:
    """按销售单与关联出库单核算确定性仓配发货时效与分仓签收达成。"""
    params: dict[str, Any] = {
        "t": viewer.tenant_id,
        "ps": filters.period_start,
        "pe": filters.period_end,
        "wh": filters.warehouse,
    }
    order_stats = (
        session.execute(
            text(
                """
                WITH period_orders AS (
                    SELECT o.order_id, o.business_date AS order_date
                    FROM std_sales_orders o
                    WHERE o.tenant_id = :t
                      AND o.business_date >= CAST(:ps AS date)
                      AND o.business_date < CAST(:pe AS date)
                      AND NOT o.is_reversal
                      AND COALESCE(o.order_status, 'confirmed') = 'confirmed'
                ),
                first_deliv AS (
                    SELECT d.sales_order_id,
                           MIN(d.business_date) AS first_ship_date
                    FROM std_deliveries d
                    JOIN std_warehouses w ON w.warehouse_id = d.warehouse_id
                    WHERE d.tenant_id = :t
                      AND NOT d.is_reversal
                      AND d.sales_order_id IS NOT NULL
                      AND (CAST(:wh AS text) IS NULL OR w.name = CAST(:wh AS text))
                    GROUP BY d.sales_order_id
                )
                SELECT COUNT(*) AS total_orders,
                       COUNT(fd.first_ship_date) AS covered_orders,
                       COUNT(*) FILTER (
                           WHERE fd.first_ship_date IS NOT NULL
                             AND (fd.first_ship_date - po.order_date) <= 0
                       ) AS same_day_cnt,
                       COUNT(*) FILTER (
                           WHERE fd.first_ship_date IS NOT NULL
                             AND (fd.first_ship_date - po.order_date) = 1
                       ) AS next_day_cnt,
                       COUNT(*) FILTER (
                           WHERE fd.first_ship_date IS NOT NULL
                             AND (fd.first_ship_date - po.order_date) = 2
                       ) AS two_day_cnt,
                       COUNT(*) FILTER (
                           WHERE fd.first_ship_date IS NOT NULL
                             AND (fd.first_ship_date - po.order_date) >= 3
                       ) AS slow_cnt,
                       AVG(
                           GREATEST(0, (fd.first_ship_date - po.order_date))
                       ) FILTER (WHERE fd.first_ship_date IS NOT NULL) AS avg_lead_days
                FROM period_orders po
                LEFT JOIN first_deliv fd ON fd.sales_order_id = po.order_id
                """
            ),
            params,
        )
        .mappings()
        .one()
    )
    deliv_wh_rows = (
        session.execute(
            text(
                """
                SELECT w.name AS warehouse_name,
                       COUNT(DISTINCT d.delivery_id) AS delivery_cnt,
                       COALESCE(SUM(dl.base_qty), 0) AS shipped_qty,
                       COALESCE(SUM(dl.signed_base_qty), 0) AS signed_qty,
                       COUNT(*) FILTER (WHERE dl.signed_base_qty IS NOT NULL) AS signed_lines,
                       COUNT(*) AS total_lines
                FROM std_deliveries d
                JOIN std_warehouses w ON w.warehouse_id = d.warehouse_id
                LEFT JOIN std_delivery_lines dl
                  ON dl.tenant_id = d.tenant_id AND dl.delivery_id = d.delivery_id
                WHERE d.tenant_id = :t
                  AND d.business_date >= CAST(:ps AS date)
                  AND d.business_date < CAST(:pe AS date)
                  AND NOT d.is_reversal
                  AND (CAST(:wh AS text) IS NULL OR w.name = CAST(:wh AS text))
                GROUP BY w.name
                ORDER BY shipped_qty DESC, w.name
                """
            ),
            params,
        )
        .mappings()
        .all()
    )
    total_orders = int(order_stats["total_orders"] or 0)
    covered_orders = int(order_stats["covered_orders"] or 0)
    same_day = int(order_stats["same_day_cnt"] or 0)
    next_day = int(order_stats["next_day_cnt"] or 0)
    two_day = int(order_stats["two_day_cnt"] or 0)
    slow_cnt = int(order_stats["slow_cnt"] or 0)
    avg_lead = (
        round(float(order_stats["avg_lead_days"]), 2)
        if order_stats["avg_lead_days"] is not None
        else None
    )

    delivery_cnt = sum(int(r["delivery_cnt"] or 0) for r in deliv_wh_rows)
    shipped_dec = sum((Decimal(str(r["shipped_qty"] or 0)) for r in deliv_wh_rows), Decimal(0))
    signed_dec = sum((Decimal(str(r["signed_qty"] or 0)) for r in deliv_wh_rows), Decimal(0))
    total_dlines = sum(int(r["total_lines"] or 0) for r in deliv_wh_rows)
    signed_dlines = sum(int(r["signed_lines"] or 0) for r in deliv_wh_rows)
    signed_complete = total_dlines > 0 and signed_dlines == total_dlines
    shortage_qty = (
        round(float(max(Decimal(0), shipped_dec - signed_dec)), 2) if signed_complete else None
    )
    signed_rate_pct = (
        safe_ratio_pct(signed_dec, shipped_dec)
        if (signed_complete and shipped_dec > 0)
        else None
    )
    wh_breakdown = [
        {
            "warehouse": str(r["warehouse_name"]),
            "deliveries": int(r["delivery_cnt"] or 0),
            "shipped_qty": round(float(Decimal(str(r["shipped_qty"] or 0))), 2),
            "signed_rate_pct": (
                safe_ratio_pct(
                    Decimal(str(r["signed_qty"] or 0)),
                    Decimal(str(r["shipped_qty"] or 0)),
                )
                if (
                    int(r["total_lines"] or 0) > 0
                    and int(r["signed_lines"] or 0) == int(r["total_lines"] or 0)
                    and Decimal(str(r["shipped_qty"] or 0)) > 0
                )
                else None
            ),
        }
        for r in deliv_wh_rows
    ]
    delay_buckets = [
        {"label": "当日发货", "value": same_day, "color": "#1f9d55"},
        {"label": "次日发货", "value": next_day, "color": "#2f6fde"},
        {"label": "2日发货", "value": two_day, "color": "#e8780c"},
        {"label": "3日及以上", "value": slow_cnt, "color": "#d9363e"},
    ]
    order_deliv_rate = safe_ratio_pct(covered_orders, total_orders)
    same_day_rate = safe_ratio_pct(same_day, covered_orders)
    within_48h_rate = safe_ratio_pct(same_day + next_day, covered_orders)
    msg = (
        f"期间共出库 {delivery_cnt} 单，订单出库覆盖率 "
        f"{f'{order_deliv_rate:.1f}%' if order_deliv_rate is not None else '待核'}，"
        f"当日发货率 {f'{same_day_rate:.1f}%' if same_day_rate is not None else '待核'}。"
    )
    return {
        "available": True,
        "delivery_count": delivery_cnt,
        "total_order_count": total_orders,
        "covered_order_count": covered_orders,
        "order_delivery_rate_pct": order_deliv_rate,
        "same_day_count": same_day,
        "next_day_count": next_day,
        "two_day_count": two_day,
        "slow_count": slow_cnt,
        "same_day_rate_pct": same_day_rate,
        "within_48h_rate_pct": within_48h_rate,
        "avg_lead_days": avg_lead,
        "shipped_qty": round(float(shipped_dec), 2),
        "signed_qty": round(float(signed_dec), 2) if signed_complete else None,
        "shortage_qty": shortage_qty,
        "signed_rate_pct": signed_rate_pct,
        "delay_buckets": delay_buckets,
        "warehouse_breakdown": wh_breakdown,
        "message": msg,
    }


def query_overview(
    session: Session, viewer: ViewerContext, filters: CockpitFilters
) -> TabEnvelope:
    l1_ok, missing = _l1_ready(session, viewer)
    disc = _same_session_disclosure(
        session,
        viewer.tenant_id,
        caliber_note=(
            f"经营总览（期间 {filters.period_start}~{filters.period_end}；单事实域净销售口径）"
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
        from shangmao.reconcile.metrics import ar_balance_cents

        ar_cents, ar_date = ar_balance_cents(session, viewer.tenant_id, filters.as_of_date)
        if ar_date is None:
            ar_cents, ar_date = ar_balance_cents(session, viewer.tenant_id, None)
        kpi["ar_balance_cents"] = ar_cents if ar_date is not None else None
        kpi["ar_snapshot_date"] = ar_date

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
            for r in sorted(prim.rows, key=lambda x: int(x["value"]), reverse=True)
            if r["value"] is not None
        ]
        if prim.disclosure:
            disc = prim.disclosure
    else:
        cte, params = _filtered_sales_base_sql(viewer, filters, include_cost=False)
        if _has_order_route_names(session, viewer):
            dist_mode = "order_route"
            rrows = session.execute(
                text(
                    f"""
                    {cte},
                    {_STORE_LATEST_ROUTE_CTE},
                    fl_store_agg AS MATERIALIZED (
                        SELECT fl.store_id,
                               fl.route_name,
                               COUNT(DISTINCT CASE WHEN fl.kind = 'sale' THEN fl.doc_no END)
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
            srows = session.execute(
                text(
                    f"""
                    {cte}
                    SELECT c.name AS store_name,
                           COUNT(DISTINCT CASE WHEN kind = 'sale' THEN doc_no END) AS order_cnt,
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
    )
    dist_sku = distribution_and_active_skus(
        session,
        viewer.tenant_id,
        filters.as_of_date,
        dim_key=eff_dim,
        dim_node_code=filters.dim_node,
        product_category=filters.category,
    )

    alerts: list[dict[str, Any]] = []
    silent_n = int(lc.summary.get("silent", 0)) + int(lc.summary.get("churn_risk", 0))
    if silent_n > 0:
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
    if overdue_n > 0:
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
        dead_lots_cnt = int(
            session.scalar(
                text(
                    """
                    WITH latest_b AS (
                        SELECT MAX(batch_id) AS bid
                        FROM raw_documents
                        WHERE tenant_id = :t
                          AND doc_type = 'lakala_expired_inventory_lot'
                    )
                    SELECT COUNT(*)
                    FROM raw_documents r
                    JOIN latest_b b ON b.bid = r.batch_id
                    WHERE r.tenant_id = :t
                      AND r.doc_type = 'lakala_expired_inventory_lot'
                    """
                ),
                {"t": viewer.tenant_id},
            )
            or 0
        )
        stock_summary["expired_dead_stock_lots"] = max(
            int(stock_summary.get("expired_dead_stock", 0) or 0),
            dead_lots_cnt,
        )
        so_n = int(sh.summary.get("stockout_risk", 0))
        os_n = int(sh.summary.get("overstock_risk", 0))
        ne_n = int(sh.summary.get("near_expiry", 0))
        if so_n or os_n or ne_n:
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
                "title": "部分或全部期间缺少售后/退货覆盖",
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
                "detail": f"涉及计划要货金额 {pend_yuan:.2f} 元已单列披露，未计入已确认销售",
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
        amb_cnt = int(
            session.scalar(
                text(
                    "SELECT COUNT(*) FROM raw_documents"
                    " WHERE tenant_id = :t AND doc_type = 'zhoupu_ambiguous_sales_line'"
                ),
                {"t": viewer.tenant_id},
            )
            or 0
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
    if ns_c is None:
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
            f"{filters.period_start}~{filters.period_end}："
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
            f"{filters.period_start}~{filters.period_end}："
            f"净销售 {int(ns_c) / 100:,.2f} 元{ret_bit}，"
            f"{kpi['valid_order_count']} 单 · {kpi['active_store_count']} 店 · "
            f"铺货率 {dist_pct_str}%（{kpi['active_sku_count']} 品动销）。"
        )
    if int(kpi.get("pending_confirmation_order_count") or 0) > 0:
        pend_y = int(kpi.get("pending_confirmation_amount_cents") or 0) / 100
        verdict += f" 另待确认要货 {pend_y:,.2f} 元。"
    if can_cost and "gross_profit_one_cents" in kpi:
        gp1_out = kpi["gross_profit_one_cents"]
        cov_status = kpi.get("cost_coverage_status")
        if gp1_out is None:
            verdict += " 毛利待核（未接商品进价）。"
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
    if can_cost and table_has_rows(session, viewer, "std_fee_items"):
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
            if (ns_for_fee is not None and int(ns_for_fee) > 0)
            else None
        )
        fee_summary = {
            "total_fee_cents": fee_tot,
            "fee_rate_pct": fee_rate,
            "ar_balance_cents": kpi.get("ar_balance_cents"),
        }

    return TabEnvelope(
        tab="overview",
        meta=_meta(viewer, filters),
        availability=AvailabilityBlock(status="ready"),
        data={
            "verdict": verdict,
            "kpi": kpi,
            "distribution_summary": dist_sku.summary,
            "lifecycle_summary": lc.summary,
            "stock_summary": stock_summary,
            "fulfillment_summary": fulfillment_summary,
            "fee_summary": fee_summary,
            "modules": modules,
            "route_distribution": route_dist,
            "distribution_mode": dist_mode,
            "effective_dim_key": eff_dim,
            "alerts": alerts,
        },
        disclosure=_disclosure_out(disc, viewer),
    )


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
            f"周度经营看板（按 ISO 自然周聚合，期间 {filters.period_start}~{filters.period_end}）"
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
                     AS sku_count,
                   CAST(COALESCE(SUM(
                       CASE WHEN kind = 'sale' AND missing_cost_flag = 0
                            THEN net_amount - cost_amount ELSE 0 END
                   ), 0) AS BIGINT) AS gp1_cents,
                   CAST(COALESCE(SUM(
                       CASE WHEN kind = 'sale' AND missing_cost_flag = 0
                            THEN net_amount ELSE 0 END
                   ), 0) AS BIGINT) AS cov_sales_cents,
                   COALESCE(SUM(
                       CASE WHEN kind = 'sale' AND missing_cost_flag = 0 THEN 1 ELSE 0 END
                   ), 0) AS cov_cost_rows,
                   COALESCE(SUM(
                       CASE WHEN kind = 'sale' THEN missing_cost_flag ELSE 0 END
                   ), 0) AS miss_cost_rows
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
            cov_s = int(r["cov_sales_cents"] or 0)
            cov_r = int(r["cov_cost_rows"] or 0)
            miss_r = int(r["miss_cost_rows"] or 0)
            if miss_r > 0 and cov_r == 0:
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


def _build_week_matrix(
    raw_rows: Sequence[Any],
    week_labels: list[str],
    *,
    limit: int = 15,
    week_days: dict[str, int] | None = None,
    missing_weeks: set[str] | None = None,
) -> list[dict[str, Any]]:
    by_name: dict[str, dict[str, int]] = {}
    totals: dict[str, int] = {}
    for rname, wlabel, ndec in raw_rows:
        rn = str(rname)
        wl = str(wlabel)
        val = round_cents_decimal(Decimal(str(ndec or 0)))
        by_name.setdefault(rn, {})[wl] = val
        totals[rn] = totals.get(rn, 0) + val

    top_names = sorted(totals, key=lambda k: totals[k], reverse=True)[:limit]
    miss_set = missing_weeks or set()
    matrix: list[dict[str, Any]] = []
    for name in top_names:
        vals: list[int | None] = [
            None if wl in miss_set else by_name[name].get(wl, 0) for wl in week_labels
        ]
        drop_streak = 0
        for idx in range(len(vals) - 1, 0, -1):
            v_cur = vals[idx]
            v_prev = vals[idx - 1]
            if v_cur is None or v_prev is None:
                break
            cur_d = Decimal(max(1, (week_days or {}).get(week_labels[idx], 7)))
            prev_d = Decimal(max(1, (week_days or {}).get(week_labels[idx - 1], 7)))
            if (Decimal(v_cur) / cur_d) < (Decimal(v_prev) / prev_d):
                drop_streak += 1
            else:
                break
        matrix.append(
            {
                "name": name,
                "total_cents": None if miss_set else totals[name],
                "values_cents": vals,
                "consecutive_drop_weeks": drop_streak,
            }
        )
    return matrix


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
            f"期间 {filters.period_start}~{filters.period_end}）"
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
    # 门店四象限明细（仅终端门店）
    gp_sql = (
        ", CAST(COALESCE(SUM(CASE WHEN fl.kind='sale' AND fl.missing_cost_flag=0"
        " THEN fl.net_amount - fl.cost_amount ELSE 0 END),0) AS BIGINT) AS gp1_cents"
        ", CAST(COALESCE(SUM(CASE WHEN fl.kind='sale' AND fl.missing_cost_flag=0"
        " THEN fl.net_amount ELSE 0 END),0) AS BIGINT) AS cov_cents"
        ", COALESCE(SUM(CASE WHEN fl.kind='sale' AND fl.missing_cost_flag=0"
        " THEN 1 ELSE 0 END),0) AS cov_cost_rows"
        ", COALESCE(SUM(CASE WHEN fl.kind='sale'"
        " THEN fl.missing_cost_flag ELSE 0 END),0) AS miss_cost_rows"
        if can_cost
        else ""
    )
    store_rows = session.execute(
        text(
            f"""
            {cte}
            SELECT c.customer_id,
                   c.name AS store_name,
                   SUM(fl.net_amount) AS net_dec,
                   COUNT(DISTINCT CASE WHEN fl.kind = 'sale' AND NOT fl.is_reversal
                                       THEN fl.doc_no END) AS order_count,
                   COUNT(DISTINCT CASE WHEN fl.kind = 'sale' AND NOT fl.is_reversal
                                       THEN fl.sku END) AS active_skus
                   {gp_sql}
            FROM filtered_lines fl
            JOIN std_customers c ON c.customer_id = fl.store_id
            WHERE c.customer_role = 'terminal'
            GROUP BY c.customer_id, c.name
            ORDER BY net_dec DESC
            """
        ),
        params,
    ).mappings().all()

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
            if miss_r > 0 and cov_r == 0:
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
        eff_hdim = filters.dim_key or "route"
        has_hdim = bool(
            session.scalar(
                text(
                    "SELECT 1 FROM ont_entity_dimension_bindings"
                    " WHERE tenant_id = :t AND dim_key = :dk LIMIT 1"
                ),
                {"t": viewer.tenant_id, "dk": eff_hdim},
            )
        )
        if has_hdim:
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
            h_rows = session.execute(text(h_sql), {**params, "hdk": eff_hdim}).all()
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

    return TabEnvelope(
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
            "kpi": {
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
            },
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


# ─────────────────────────────────────────────────────────────────────────────
# Tab 4: Products (商品：铺货 & 动销)
# ─────────────────────────────────────────────────────────────────────────────


def query_products(
    session: Session, viewer: ViewerContext, filters: CockpitFilters
) -> TabEnvelope:
    _l1_ok, missing = _l1_ready(session, viewer)
    if not table_has_rows(session, viewer, "std_products") and "std_products" not in missing:
        missing.append("std_products")
    disc = _same_session_disclosure(
        session,
        viewer.tenant_id,
        caliber_note=(
            f"商品铺货与动销（期间 {filters.period_start}~{filters.period_end}；剔除赠品行）"
        ),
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
    )
    term_base = int(dist_res.summary.get("terminal_base_count", 0))

    cte, params = _filtered_sales_base_sql(viewer, filters, include_cost=can_cost)
    as_of_d = date.fromisoformat(filters.as_of_date)
    w7_start = (as_of_d - timedelta(days=6)).isoformat()
    gp_cols = (
        ", CAST(COALESCE(SUM(CASE WHEN fl.kind='sale' AND fl.missing_cost_flag=0"
        " THEN fl.net_amount - fl.cost_amount ELSE 0 END),0) AS BIGINT) AS gp1_cents"
        ", CAST(COALESCE(SUM(CASE WHEN fl.kind='sale' AND fl.missing_cost_flag=0"
        " THEN fl.net_amount ELSE 0 END),0) AS BIGINT) AS cov_cents"
        ", COALESCE(SUM(CASE WHEN fl.kind='sale' AND fl.missing_cost_flag=0"
        " THEN 1 ELSE 0 END),0) AS cov_cost_rows"
        ", COALESCE(SUM(CASE WHEN fl.kind='sale'"
        " THEN fl.missing_cost_flag ELSE 0 END),0) AS miss_cost_rows"
        if can_cost
        else ""
    )
    sku_rows = session.execute(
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
                     AS ordered_terminals,
                   SUM(CASE WHEN fl.bdate >= CAST(:w7 AS date) AND fl.bdate <= CAST(:as_of AS date)
                            THEN fl.net_amount ELSE 0 END) AS net_7d_dec
                   {gp_cols}
            FROM filtered_lines fl
            JOIN std_customers c ON c.customer_id = fl.store_id
            WHERE fl.sku IS NOT NULL
            GROUP BY fl.sku, fl.product_name, fl.base_category
            ORDER BY gross_dec DESC, net_dec DESC
            """
        ),
        {**params, "w7": w7_start},
    ).mappings().all()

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
            net_7d = round_cents_decimal(Decimal(str(r["net_7d_dec"] or 0)))
            period_daily: int | None = round_cents_decimal(Decimal(net_c) / Decimal(period_days))
            recent_7d_daily: int | None = round_cents_decimal(Decimal(net_7d) / Decimal(7))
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
    cat_agg_rows = session.execute(
        text(
            f"""
            {cte}
            SELECT fl.base_category AS category,
                   COUNT(DISTINCT fl.sku) AS sku_count,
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
            ORDER BY net_dec DESC, gross_dec DESC
            LIMIT 20
            """
        ),
        params,
    ).mappings().all()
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
            st_map.setdefault(str(sk), {})[str(dt_s)] = round_cents_decimal(
                Decimal(str(ndec or 0))
            )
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
        heat_rows_raw = session.execute(
            text(
                f"""
                {cte}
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
            {**params, "pdk": eff_pdim},
        ).all()
    else:
        heatmap_mode = "category"
        heat_rows_raw = []

    cat_heat_rows = session.execute(
        text(
            f"""
            {cte}
            SELECT fl.base_category AS row_name,
                   fl.sku AS col_name,
                   SUM(fl.net_amount) AS net_dec
            FROM filtered_lines fl
            WHERE fl.sku IS NOT NULL
            GROUP BY fl.base_category, fl.sku
            ORDER BY fl.base_category, net_dec DESC
            """
        ),
        params,
    ).all()
    cat_map: dict[str, dict[str, int]] = {}
    for cname, sk, ndec in cat_heat_rows:
        cat_map.setdefault(str(cname), {})[str(sk)] = round_cents_decimal(Decimal(str(ndec or 0)))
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
        opp_hist = session.execute(
            text(
                """
                SELECT v.canonical_key,
                       MAX(o.business_date)::text AS last_order_date,
                       COALESCE(SUM(l.trade_qty * l.trade_unit_price_cents), 0) AS hist_sales_dec
                FROM std_sales_orders o
                JOIN std_sales_order_lines l ON l.order_id = o.order_id
                JOIN v_canonical_customers v
                  ON v.tenant_id = o.tenant_id
                 AND v.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
                WHERE o.tenant_id = :t
                  AND NOT o.is_reversal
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
        store_sku_rows = session.execute(
            text(
                f"""
                {cte},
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
            {**params, "top_a_codes": top_a_codes},
        ).mappings().all()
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
            f"业务员人效分析（期间 {filters.period_start}~{filters.period_end}；"
            "共管门店在团队总额中严格去重）"
        ),
        dim_key=filters.dim_key,
    )
    if not l1_ok or not has_assign:
        if l1_ok and not has_assign and _has_raw_order_salesperson(session, viewer):
            can_cost = viewer.role in COST_VISIBLE_ROLES
            cte, params = _filtered_sales_base_sql(viewer, filters, include_cost=can_cost)
            gp_sql = (
                ", CAST(COALESCE(SUM(CASE WHEN fl.kind='sale' AND fl.missing_cost_flag=0"
                " THEN fl.net_amount - fl.cost_amount ELSE 0 END),0) AS BIGINT) AS gp1_cents"
                ", CAST(COALESCE(SUM(CASE WHEN fl.kind='sale' AND fl.missing_cost_flag=0"
                " THEN fl.net_amount ELSE 0 END),0) AS BIGINT) AS cov_cents"
                ", COALESCE(SUM(CASE WHEN fl.kind='sale' AND fl.missing_cost_flag=0"
                " THEN 1 ELSE 0 END),0) AS cov_cost_rows"
                ", COALESCE(SUM(CASE WHEN fl.kind='sale'"
                " THEN fl.missing_cost_flag ELSE 0 END),0) AS miss_cost_rows"
                if can_cost
                else ""
            )
            ot_rows = session.execute(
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
            ).mappings().all()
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
                    f"开单人业绩只读视图（期间 {filters.period_start}~{filters.period_end}；"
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
    rep_filter_sql = (
        " AND a.rep_user_id = current_setting('app.user_id', true)" if is_sales else ""
    )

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

    cte, params = _filtered_sales_base_sql(viewer, filters, include_cost=can_cost)
    gp_sql = (
        ", CAST(COALESCE(SUM(CASE WHEN fl.kind='sale' AND fl.missing_cost_flag=0"
        " THEN fl.net_amount - fl.cost_amount ELSE 0 END),0) AS BIGINT) AS gp1_cents"
        ", CAST(COALESCE(SUM(CASE WHEN fl.kind='sale' AND fl.missing_cost_flag=0"
        " THEN fl.net_amount ELSE 0 END),0) AS BIGINT) AS cov_cents"
        ", COALESCE(SUM(CASE WHEN fl.kind='sale' AND fl.missing_cost_flag=0"
        " THEN 1 ELSE 0 END),0) AS cov_cost_rows"
        ", COALESCE(SUM(CASE WHEN fl.kind='sale'"
        " THEN fl.missing_cost_flag ELSE 0 END),0) AS miss_cost_rows"
        if can_cost
        else ""
    )
    rep_sales_rows = session.execute(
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
    ).mappings().all()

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
    rep_rows: list[dict[str, Any]] = []
    for r in rep_sales_rows:
        rid = str(r["rep_user_id"])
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

    return TabEnvelope(
        tab="efficiency",
        meta=_meta(viewer, filters),
        availability=AvailabilityBlock(status="ready"),
        data={
            "scope": "team",
            "team_kpi": team_kpi,
            "quadrant": {"items": quad_items, "x_median": x_med, "y_median": y_med},
            "ranking": (
                [
                    {"rep_user_id": r["rep_user_id"], "net_sales_cents": r["net_sales_cents"]}
                    for r in rep_rows
                ]
                if ret_eff_ok
                else []
            ),
            "week_labels": week_labels,
            "weekly_matrix": rep_weekly_matrix,
            "rep_rows": rep_rows,
        },
        disclosure=_disclosure_out(disc, viewer),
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
