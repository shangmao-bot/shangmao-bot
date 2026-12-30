"""驾驶舱查询引擎共享底座：筛选解析、RLS 安全 SQL 构造、周期汇总、时效与矩阵底座。"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Literal
from urllib.parse import quote
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.cockpit_auth import (
    COST_VISIBLE_ROLES,
    STAFF_ROLE_SET,
    ViewerContext,
)
from shangmao.api.cockpit_schemas import (
    CockpitMeta,
    DisclosureOut,
)
from shangmao.money import round_cents_decimal as round_cents_decimal
from shangmao.ontology.concepts import (
    Disclosure,
    period_label,
)
from shangmao.ontology.primitives import customer_dim_join_sql
from shangmao.reconcile.cost_evidence import (
    COSTED_SALES_LINES_SQL,
    over_returned_source_lines_sql,
)
from shangmao.reconcile.daily_rollup import (
    can_use_daily_product_rollup,
    can_use_daily_rollup,
    tenant_has_legacy_zhoupu_batches,
    tenant_has_linked_return_lines,
)
from shangmao.reconcile.metrics import net_sales_cents, return_coverage_for_period
from shangmao.reconcile.return_headers import unallocated_header_returns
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
        "tgt_rep_goals",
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
    rows = (
        session.execute(
            text(
                "SELECT entity_key FROM ont_entity_attributes"
                " WHERE tenant_id = :t"
                "   AND entity_type = 'customer'"
                "   AND attr_key = 'alert_exclude'"
                "   AND COALESCE(value_bool, FALSE) = TRUE"
                "   AND valid_to IS NULL"
            ),
            {"t": tenant_id},
        )
        .scalars()
        .all()
    )
    return {str(k) for k in rows if k is not None}


_TAB_META: tuple[tuple[str, str, Literal["L1", "L2", "L3"]], ...] = (
    ("overview", "总览", "L1"),
    ("target-profit", "目标与毛利", "L1"),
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
    "std_ap_snapshots": ("L3", ["财务"]),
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
    store_key: str | None = None
    latest_sales_date: date | None = None
    default_period_fallback_note: str | None = None
    compare_targets: tuple[Literal["sku", "category", "store"], tuple[str, str]] | None = None

    @property
    def period_label(self) -> str:
        return period_label(self.period_start, self.period_end)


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
    valid = [item for item in items if item.get(x_key) is not None and item.get(y_key) is not None]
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
    WHERE tenant_id = :t AND order_status = 'confirmed'
      AND NULLIF(TRIM(route_name), '') IS NOT NULL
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
                f" WHERE o.tenant_id = :t AND o.order_status = 'confirmed'"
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
    ro_key = session.info.get("_smb_ro_cache_key")
    thr_cache: dict[Any, bool] | None = None
    thr_k: Any = None
    if ro_key is not None:
        thr_cache = session.info.setdefault("_smb_ro_table_has_rows", {})
        thr_k = (ro_key, viewer.tenant_id, viewer.role, viewer.user_id, table_name)
        if thr_k in thr_cache:
            return thr_cache[thr_k]

    def _memo(val: bool) -> bool:
        if thr_cache is not None and thr_k is not None:
            thr_cache[thr_k] = val
        return val

    if viewer.role not in STAFF_ROLE_SET:
        if table_name not in _SALES_READABLE_TABLES:
            return _memo(False)
        if table_name == "std_assignments":
            hit = session.scalar(
                text(
                    "SELECT 1 FROM std_assignments"
                    " WHERE tenant_id = :t AND rep_user_id = current_setting('app.user_id', true)"
                    "   AND valid_to IS NULL LIMIT 1"
                ),
                {"t": viewer.tenant_id},
            )
            return _memo(bool(hit))
        if table_name == "std_sales_order_lines":
            hit = session.scalar(
                text(
                    "SELECT 1 FROM std_sales_order_lines l"
                    " JOIN std_sales_orders o ON o.order_id = l.order_id"
                    " WHERE o.tenant_id = :t LIMIT 1"
                ),
                {"t": viewer.tenant_id},
            )
            return _memo(bool(hit))
        if table_name == "std_return_lines":
            hit = session.scalar(
                text(
                    "SELECT 1 FROM std_return_lines l"
                    " JOIN std_returns r ON r.return_id = l.return_id"
                    " WHERE r.tenant_id = :t LIMIT 1"
                ),
                {"t": viewer.tenant_id},
            )
            return _memo(bool(hit))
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
            return _memo(bool(hit))

    if table_name not in _TABLE_AFFECTED_TABS and table_name not in _SALES_READABLE_TABLES:
        raise ValueError(f"未登记的表名: {table_name}")
    hit = session.scalar(
        text(f"SELECT 1 FROM {table_name} WHERE tenant_id = :t LIMIT 1"),
        {"t": viewer.tenant_id},
    )
    return _memo(bool(hit))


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
    """解析默认期间与筛选条件（默认取最新有数自然月；进行中自然月按上海今天与可证覆盖截断，绝不越至未来月末）。"""
    today_sh = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    max_bdate_row = session.execute(
        text(
            "SELECT MAX(business_date) FILTER (WHERE order_status IN ('confirmed', 'header_only')),"
            "       MAX(business_date)"
            " FROM std_sales_orders WHERE tenant_id = :t"
        ),
        {"t": viewer.tenant_id},
    ).one()
    max_bdate = (
        max_bdate_row[0]
        if isinstance(max_bdate_row[0], date)
        else (max_bdate_row[1] if isinstance(max_bdate_row[1], date) else None)
    )
    ref_d: date | None = max_bdate if isinstance(max_bdate, date) else None
    snap_max = session.scalar(
        text(
            "SELECT MAX(snapshot_date) FROM std_inventory_snapshots"
            " WHERE tenant_id = :t AND snapshot_date <= :today_sh"
        ),
        {"t": viewer.tenant_id, "today_sh": today_sh},
    )
    if ref_d is None:
        raw_dates: list[date] = []
        if isinstance(snap_max, date):
            raw_dates.append(snap_max)
        else:
            snap_any = session.scalar(
                text("SELECT MAX(snapshot_date) FROM std_inventory_snapshots WHERE tenant_id = :t"),
                {"t": viewer.tenant_id},
            )
            if isinstance(snap_any, date):
                raw_dates.append(snap_any)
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
                    ym_raw = str(pl.get("月份") or pl.get("统计月份") or pl.get("month") or "")
                    ym = ym_raw.replace("/", "-")[:7]
                    if len(ym) == 7 and ym[4] == "-":
                        cand = f"{ym}-01"
                elif rdt == "lakala_pos_outbound":
                    cand = str(
                        pl.get("创建时间") or pl.get("出库时间") or pl.get("出库日期") or ""
                    )[:10]
                elif rdt == "lakala_sales_summary":
                    cand = str(pl.get("日期") or pl.get("业务日期") or pl.get("统计日期") or "")[
                        :10
                    ]
                if cand:
                    with contextlib.suppress(ValueError):
                        raw_dates.append(date.fromisoformat(cand))
        ref_d = max(raw_dates) if raw_dates else today_sh

    fallback_note: str | None = None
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
        month_start_d = date.fromisoformat(ps)
        month_end_d = date.fromisoformat(default_as_of)
        # 仅对“当前进行中的自然月”按上海业务今天与可证覆盖收束右界；
        # 历史完整月（month_end_d <= today_sh）与显式未来测试夹具（ref_d > today_sh）绝不误截短。
        if month_start_d <= today_sh < month_end_d and ref_d <= today_sh:
            cov_max = session.scalar(
                text(
                    "SELECT MAX(business_date) FROM sync_batch_coverage"
                    " WHERE tenant_id = :t AND status = 'complete'"
                    "   AND business_date >= :ms AND business_date <= :today_sh"
                ),
                {"t": viewer.tenant_id, "ms": month_start_d, "today_sh": today_sh},
            )
            provable = [
                d
                for d in (ref_d, cov_max, snap_max)
                if isinstance(d, date) and month_start_d <= d <= today_sh
            ]
            eff_as_of_d = max(provable) if provable else today_sh
            pe = (eff_as_of_d + timedelta(days=1)).isoformat()
            default_as_of = eff_as_of_d.isoformat()
        elif (today_sh.year, today_sh.month) > (ref_d.year, ref_d.month) and not viewer.is_demo:
            fallback_note = (
                f"当前自然月（{today_sh.strftime('%Y-%m')}）尚无已确认销售记录，"
                f"已默认定位至最近有数月（{ref_d.strftime('%Y-%m')}）"
            )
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
        latest_sales_date=max_bdate,
        default_period_fallback_note=fallback_note,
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
    # 仅在选定了具体维度节点或单店条件时才下推过滤；未选时不做多余三表连接
    join_sql = ""
    where_sql = ""
    if filters.dim_key and filters.dim_node:
        dim_date = date_expr if filters.dimension_as_of == "event_date" else "CAST(:as_of AS date)"
        join_sql = customer_dim_join_sql(
            dim_date,
            store_expr,
            alias="fdn",
            dim_param=":dk",
            join_kind="JOIN",
            node_code_param=":dnode",
        )
    if filters.store_key:
        where_sql = (
            f" AND {store_expr} IN ("
            "SELECT vc.customer_id FROM v_canonical_customers vc"
            " WHERE vc.tenant_id = :t AND vc.canonical_key = CAST(:skey AS text))"
        )
    return join_sql, where_sql


_GP1_COST_KINDS = "('sale', 'return', 'gift_sale', 'gift_return')"
_GP1_ALL_KINDS = "('sale', 'return', 'return_header', 'gift_sale', 'gift_return')"


def gp1_agg_select_sql(alias: str = "", *, round_int: bool = False) -> str:
    """统一生成毛利一 / 已核净销 / 缺成本行数 SQL 聚合列（含退货、赠品成本与主档兜底）。"""
    p = f"{alias}." if alias else ""
    gp1_expr = (
        f"COALESCE(SUM(CASE WHEN {p}kind IN {_GP1_COST_KINDS} AND {p}missing_cost_flag = 0"
        f" THEN {p}net_amount - {p}cost_amount ELSE 0 END), 0)"
    )
    cov_sales_expr = (
        f"COALESCE(SUM(CASE WHEN {p}kind IN {_GP1_COST_KINDS} AND {p}missing_cost_flag = 0"
        f" THEN {p}net_amount ELSE 0 END), 0)"
    )
    miss_rev_expr = (
        f"COALESCE(SUM(CASE WHEN {p}kind IN {_GP1_ALL_KINDS} AND {p}missing_cost_flag = 1"
        f" THEN {p}net_amount ELSE 0 END), 0)"
    )
    if round_int:
        return (
            f", CAST(ROUND({gp1_expr}) AS BIGINT) AS gp1_cents"
            f", CAST(ROUND({cov_sales_expr}) AS BIGINT) AS cov_cents"
            f", COALESCE(SUM(CASE WHEN {p}kind IN {_GP1_COST_KINDS} AND {p}missing_cost_flag = 0"
            f" THEN 1 ELSE 0 END), 0) AS cov_cost_rows"
            f", COALESCE(SUM(CASE WHEN {p}kind IN {_GP1_ALL_KINDS}"
            f" THEN {p}missing_cost_flag ELSE 0 END), 0) AS miss_cost_rows"
        )
    return (
        f"{gp1_expr} AS gp1_dec, "
        f"COALESCE(SUM(CASE WHEN {p}kind IN {_GP1_COST_KINDS} AND {p}missing_cost_flag = 0 "
        f"THEN 1 ELSE 0 END), 0) AS covered_cost_rows, "
        f"COALESCE(SUM(CASE WHEN {p}kind IN {_GP1_ALL_KINDS} "
        f"THEN {p}missing_cost_flag ELSE 0 END), 0) AS missing_cost_rows, "
        f"{miss_rev_expr} AS missing_cost_rev_dec, "
        f"{cov_sales_expr} AS covered_sales_dec, "
        f"COALESCE(SUM(CASE WHEN {p}kind IN {_GP1_COST_KINDS} AND {p}missing_cost_flag = 0 "
        f"THEN {p}cost_amount ELSE 0 END), 0) AS confirmed_cost_dec, "
        f"COALESCE(SUM(CASE WHEN {p}kind IN ('return', 'gift_return') "
        f"AND {p}missing_cost_flag = 0 THEN 1 ELSE 0 END), 0) AS covered_return_rows, "
        f"COALESCE(SUM(CASE WHEN {p}kind IN ('return', 'return_header', 'gift_return') "
        f"AND {p}missing_cost_flag = 1 THEN 1 ELSE 0 END), 0) AS unreversed_return_rows, "
        f"COALESCE(SUM(CASE WHEN {p}kind IN ('return', 'return_header', 'gift_return') "
        f"AND {p}missing_cost_flag = 1 THEN {p}return_amount ELSE 0 END), 0) "
        f"AS unreversed_return_dec, "
        f"COALESCE(SUM(CASE WHEN {p}kind IN ('sale', 'gift_sale') "
        f"AND {p}missing_cost_flag = 1 THEN 1 ELSE 0 END), 0) AS missing_sale_cost_rows"
    )


def _filtered_sales_base_sql(
    viewer: ViewerContext,
    filters: CockpitFilters,
    *,
    include_cost: bool = False,
    session: Session | None = None,
) -> tuple[str, dict[str, Any]]:
    """构造单事实域（销售订单 + 销退单含已确认单头退单，含赠品成本，红冲反向）过滤 CTE。"""
    dim_join_o, dim_where_o = _dim_filter_join_and_where(
        filters, "COALESCE(o.delivery_store_id, o.billing_customer_id)", "o.business_date"
    )
    dim_join_r, dim_where_r = _dim_filter_join_and_where(
        filters, "r.customer_id", "r.business_date"
    )
    has_legacy_zp = (
        tenant_has_legacy_zhoupu_batches(session, viewer.tenant_id)
        if (include_cost and session is not None)
        else True
    )
    has_linked_ret = (
        tenant_has_linked_return_lines(session, viewer.tenant_id)
        if (include_cost and session is not None)
        else True
    )
    sales_lines = (
        COSTED_SALES_LINES_SQL if (include_cost and has_legacy_zp) else "std_sales_order_lines"
    )
    over_ret_guard_o = (
        " WHEN l.line_id IN (SELECT source_line_id FROM over_ret_lines) THEN NULL"
        if has_linked_ret
        else ""
    )
    over_ret_guard_r = (
        " WHEN l.source_line_id IN (SELECT source_line_id FROM over_ret_lines) THEN NULL"
        if has_linked_ret
        else ""
    )
    eff_o_cost = (
        f"(CASE{over_ret_guard_o}"
        " WHEN NULLIF(l.cost_amount_cents, 0) IS NOT NULL AND l.base_qty > 0"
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
        if include_cost
        else "CAST(NULL AS numeric)"
    )
    # 先乘后除再 ROUND(..., 6)，与日汇总表 NUMERIC(24,6) 严格分厘同源（消除 101/6*3 差 1 分）
    eff_r_line_cost = (
        f"(CASE{over_ret_guard_r}"
        " WHEN NULLIF(sol.cost_amount_cents, 0) IS NOT NULL AND sol.base_qty > 0"
        " THEN ROUND((l.base_qty * sol.cost_amount_cents::numeric) / sol.base_qty, 6)"
        " WHEN NULLIF(sol.unit_cost_cents, 0) > 0"
        " THEN ROUND(l.base_qty * sol.unit_cost_cents::numeric, 6)"
        " ELSE NULL END)"
    )
    # WO-72 Wave 3: 直接读取类型化列 l.erp_cost_amount_cents，彻底消除查询路径扫描 raw_documents
    cost_expr_r = (
        "(CASE WHEN l.base_qty = 0 AND (l.trade_qty = 0 OR l.received_base_qty = 0) THEN 0"
        + (
            f" WHEN {eff_r_line_cost} > 0"
            f" THEN (CASE WHEN r.is_reversal THEN 1 ELSE -1 END) * {eff_r_line_cost}"
            if has_linked_ret
            else ""
        )
        + " WHEN l.erp_cost_amount_cents IS NOT NULL"
        " THEN (CASE WHEN r.is_reversal THEN 1 ELSE -1 END) * l.erp_cost_amount_cents::numeric"
        " ELSE NULL END)"
        if include_cost
        else "CAST(NULL AS numeric)"
    )
    miss_expr_o = f"(CASE WHEN {cost_expr_o} IS NULL THEN 1 ELSE 0 END)" if include_cost else "0"
    miss_expr_r = f"(CASE WHEN {cost_expr_r} IS NULL THEN 1 ELSE 0 END)" if include_cost else "0"
    # PG16 在行级权限下可能为每条销退反复扫描整段销售行。用原行主键回查，
    # OFFSET 0 防止子查询被拉平，保留无来源的行供 ERP 成本兜底。
    sol_join = (
        "\n        LEFT JOIN LATERAL ("
        "\n            SELECT src.base_qty, src.cost_amount_cents, src.unit_cost_cents"
        f"\n            FROM {sales_lines} src"
        "\n            WHERE src.line_id = l.source_line_id AND src.tenant_id = r.tenant_id"
        "\n            OFFSET 0"
        "\n        ) sol ON TRUE"
        if (include_cost and has_linked_ret)
        else ""
    )

    hdr_ret_union = ""
    if not filters.sku and not filters.category:
        hdr_ret_union = f"""
        UNION ALL
        SELECT 'return_header'::text AS kind,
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
               1 AS missing_cost_flag,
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

    gift_cost_union = ""
    if include_cost:
        gift_cost_union = f"""
        UNION ALL
        SELECT 'gift_sale'::text AS kind,
               o.order_id AS doc_id,
               o.doc_no,
               o.business_date AS bdate,
               COALESCE(o.delivery_store_id, o.billing_customer_id) AS store_id,
               o.is_reversal,
               p.product_id,
               p.sku,
               p.name AS product_name,
               p.base_category,
               CAST(0 AS numeric) AS signed_base_qty,
               CAST(0 AS numeric) AS net_amount,
               CAST(0 AS numeric) AS gross_sale_amount,
               CAST(0 AS numeric) AS return_amount,
               {cost_expr_o} AS cost_amount,
               {miss_expr_o} AS missing_cost_flag,
               NULLIF(TRIM(o.route_name), '') AS route_name
        FROM std_sales_orders o
        JOIN {sales_lines} l ON l.order_id = o.order_id
        JOIN std_products p ON p.product_id = l.product_id
        {dim_join_o}
        WHERE o.tenant_id = :t
          AND o.business_date >= :ps AND o.business_date < :pe
          AND o.order_status IN ('confirmed', 'header_only')
          AND l.is_free_gift
          AND (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))
          AND (CAST(:cat AS text) IS NULL OR p.base_category = CAST(:cat AS text))
          {dim_where_o}
          {_sales_cust_scope_sql(viewer, "COALESCE(o.delivery_store_id, o.billing_customer_id)")}
        UNION ALL
        SELECT 'gift_return'::text AS kind,
               r.return_id AS doc_id,
               r.doc_no,
               r.business_date AS bdate,
               r.customer_id AS store_id,
               r.is_reversal,
               p.product_id,
               p.sku,
               p.name AS product_name,
               p.base_category,
               CAST(0 AS numeric) AS signed_base_qty,
               CAST(0 AS numeric) AS net_amount,
               CAST(0 AS numeric) AS gross_sale_amount,
               CAST(0 AS numeric) AS return_amount,
               {cost_expr_r} AS cost_amount,
               {miss_expr_r} AS missing_cost_flag,
               CAST(NULL AS TEXT) AS route_name
        FROM std_returns r
        JOIN std_return_lines l ON l.return_id = r.return_id{sol_join}
        JOIN std_products p ON p.product_id = l.product_id
        {dim_join_r}
        WHERE r.tenant_id = :t
          AND r.business_date >= :ps AND r.business_date < :pe
          AND r.return_status = 'confirmed'
          AND l.is_free_gift
          AND (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))
          AND (CAST(:cat AS text) IS NULL OR p.base_category = CAST(:cat AS text))
          {dim_where_r}
          {_sales_cust_scope_sql(viewer, "r.customer_id")}"""

    over_cte = (
        f"over_ret_lines AS MATERIALIZED {over_returned_source_lines_sql(pe_param=':pe')},\n    "
        if (include_cost and has_linked_ret)
        else ""
    )
    sql = f"""
    WITH {over_cte}filtered_lines AS (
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
               {miss_expr_o} AS missing_cost_flag,
               NULLIF(TRIM(o.route_name), '') AS route_name
        FROM std_sales_orders o
        JOIN {sales_lines} l ON l.order_id = o.order_id
        JOIN std_products p ON p.product_id = l.product_id
        {dim_join_o}
        WHERE o.tenant_id = :t
          AND o.business_date >= :ps AND o.business_date < :pe
          AND o.order_status IN ('confirmed', 'header_only')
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
               {miss_expr_r} AS missing_cost_flag,
               CAST(NULL AS TEXT) AS route_name
        FROM std_returns r
        JOIN std_return_lines l ON l.return_id = r.return_id{sol_join}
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
        {gift_cost_union}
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
        "skey": filters.store_key,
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
    """判断是否存在会缩窄营业范围的筛选（节点/SKU/品类/仓库/门店）；仅选分组 dim_key 不算缩窄。"""
    return bool(
        filters.dim_node
        or filters.sku
        or filters.category
        or filters.warehouse
        or filters.store_key
    )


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
    """跨单月/多月统一安全口径核算毛利二分量：(确认补偿, 实际垫付, 毛利二, 已冲减成本披露)。"""
    from shangmao.finance.fee_ledger import gp2_components_for_period_range

    return gp2_components_for_period_range(
        session, tenant_id, period_start[:7], as_of_date[:7], gp1_cents
    )


def _has_any_active_filters(filters: CockpitFilters) -> bool:
    return bool(
        filters.dim_key or filters.dim_node or filters.sku or filters.category or filters.store_key
    )


def _unallocated_header_return_scope(
    session: Session, viewer: ViewerContext, filters: CockpitFilters
) -> tuple[bool, set[str], set[str]]:
    """检查期间内是否存在已确认但缺商品明细行的单头退单（按日/自然周返回受影响集合）。"""
    dim_join_r, dim_where_r = _dim_filter_join_and_where(
        filters, "r.customer_id", "r.business_date"
    )
    rows = unallocated_header_returns(
        session, viewer.tenant_id, filters.period_start, filters.period_end, filters.as_of_date,
        join_sql=dim_join_r,
        filter_sql=dim_where_r + _sales_cust_scope_sql(viewer, "r.customer_id"),
        filters={"dk": filters.dim_key, "dnode": filters.dim_node, "skey": filters.store_key},
    )
    return bool(rows), {r.day for r in rows}, {r.week for r in rows}


def _pending_order_totals(
    session: Session, viewer: ViewerContext, filters: CockpitFilters
) -> tuple[int, int | None]:
    store = "COALESCE(o.delivery_store_id, o.billing_customer_id)"
    dim_join, dim_where = _dim_filter_join_and_where(filters, store, "o.business_date")
    row = (
        session.execute(
            text(
                f"""
            WITH pending AS (
                SELECT o.order_id,
                    (CASE WHEN o.is_reversal THEN -1 ELSE 1 END) *
                    CASE WHEN BOOL_OR(l.trade_unit_price_cents = 0) THEN NULL
                         ELSE COALESCE(SUM(l.trade_qty * l.trade_unit_price_cents),
                                       o.header_order_amount_cents) END AS amt
                FROM std_sales_orders o
                LEFT JOIN std_sales_order_lines l
                  ON l.order_id = o.order_id AND NOT l.is_free_gift
                LEFT JOIN std_products p ON p.product_id = l.product_id
                {dim_join}
                WHERE o.tenant_id = :t AND o.order_status = 'pending_confirmation'
                  AND o.business_date >= :ps AND o.business_date < :pe
                  AND (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))
                  AND (CAST(:cat AS text) IS NULL OR p.base_category = CAST(:cat AS text))
                  {dim_where}
                  {_sales_cust_scope_sql(viewer, store)}
                GROUP BY o.order_id
            )
            SELECT COUNT(*) AS cnt, COUNT(amt) AS priced, SUM(amt) AS total FROM pending
            """
            ),
            {
                "t": viewer.tenant_id,
                "ps": filters.period_start,
                "pe": filters.period_end,
                "sku": filters.sku,
                "cat": filters.category,
                "as_of": filters.as_of_date,
                "dk": filters.dim_key,
                "dnode": filters.dim_node,
                "skey": filters.store_key,
            },
        )
        .mappings()
        .one()
    )
    count = int(row["cnt"])
    if row["priced"] != count:
        return count, None
    return count, round_cents_decimal(Decimal(str(row["total"] or 0)))


def _compute_period_summary(
    session: Session, viewer: ViewerContext, filters: CockpitFilters
) -> dict[str, Any]:
    include_cost = viewer.role in COST_VISIBLE_ROLES
    ro_key = session.info.get("_smb_ro_cache_key")
    sum_cache: dict[Any, dict[str, Any]] | None = None
    sum_k: Any = None
    if ro_key is not None:
        sum_cache = session.info.setdefault("_smb_ro_period_summary", {})
        sum_k = (
            ro_key,
            viewer.tenant_id,
            viewer.role,
            viewer.user_id,
            include_cost,
            filters.period_start,
            filters.period_end,
            filters.as_of_date,
            filters.dim_key,
            filters.dim_node,
            filters.dimension_as_of,
            filters.warehouse,
            filters.sku,
            filters.category,
            filters.store_key,
        )
        if sum_k in sum_cache:
            cached = dict(sum_cache[sum_k])
            if isinstance(cached.get("return_coverage_missing_dates"), list):
                cached["return_coverage_missing_dates"] = list(
                    cached["return_coverage_missing_dates"]
                )
            return cached

    use_rollup = can_use_daily_rollup(
        session,
        viewer.tenant_id,
        include_cost=include_cost,
        has_product_filter=bool(filters.sku or filters.category),
    )
    if use_rollup:
        dim_join_ru, dim_where_ru = _dim_filter_join_and_where(
            filters, "ru.customer_id", "ru.business_date"
        )
        ru_cost_cols = (
            ", COALESCE(SUM(ru.gp1_dec), 0) AS gp1_dec"
            ", COALESCE(SUM(ru.covered_cost_rows), 0) AS covered_cost_rows"
            ", COALESCE(SUM(ru.missing_cost_rows), 0) AS missing_cost_rows"
            ", COALESCE(SUM(ru.missing_cost_rev_dec), 0) AS missing_cost_rev_dec"
            ", COALESCE(SUM(ru.covered_sales_dec), 0) AS covered_sales_dec"
            ", COALESCE(SUM(ru.confirmed_cost_dec), 0) AS confirmed_cost_dec"
            ", COALESCE(SUM(ru.covered_return_rows), 0) AS covered_return_rows"
            ", COALESCE(SUM(ru.unreversed_return_rows), 0) AS unreversed_return_rows"
            ", COALESCE(SUM(ru.unreversed_return_dec), 0) AS unreversed_return_dec"
            ", COALESCE(SUM(ru.missing_sale_cost_rows), 0) AS missing_sale_cost_rows"
            if include_cost
            else ""
        )
        ru_params: dict[str, Any] = {
            "t": viewer.tenant_id,
            "ps": filters.period_start,
            "pe": filters.period_end,
            "as_of": filters.as_of_date,
            "dk": filters.dim_key,
            "dnode": filters.dim_node,
            "skey": filters.store_key,
        }
        ru_row = (
            session.execute(
                text(
                    f"""
                    SELECT
                        COALESCE(SUM(ru.gross_sales_dec), 0) AS gross_sales_dec,
                        COALESCE(SUM(ru.return_amount_dec), 0) AS return_dec,
                        COALESCE(SUM(ru.net_sales_dec), 0) AS net_dec,
                        COALESCE(SUM(ru.sale_order_count), 0) AS valid_order_count,
                        COUNT(DISTINCT CASE WHEN ru.sale_order_count > 0
                                            THEN ru.customer_id END) AS active_store_count
                        {ru_cost_cols}
                    FROM rpt_daily_store_sales ru
                    {dim_join_ru}
                    WHERE ru.tenant_id = :t
                      AND ru.business_date >= CAST(:ps AS date)
                      AND ru.business_date < CAST(:pe AS date)
                      {dim_where_ru}
                      {_sales_cust_scope_sql(viewer, "ru.customer_id")}
                    """
                ),
                ru_params,
            )
            .mappings()
            .one()
        )
        # 去重类指标（动销 SKU 数）绝不跨日相加；无客户/节点过滤的员工查询可直查商品日表
        if can_use_daily_product_rollup(
            session,
            viewer.tenant_id,
            is_staff=viewer.role in STAFF_ROLE_SET,
            include_cost=False,
            has_customer_scope_filter=bool(filters.dim_node or filters.store_key),
        ):
            active_sku_cnt = int(
                session.scalar(
                    text(
                        "SELECT COUNT(DISTINCT product_id)"
                        " FROM rpt_daily_product_sales"
                        " WHERE tenant_id = :t"
                        "   AND business_date >= CAST(:ps AS date)"
                        "   AND business_date < CAST(:pe AS date)"
                        "   AND has_valid_sale"
                    ),
                    {"t": viewer.tenant_id, "ps": filters.period_start, "pe": filters.period_end},
                )
                or 0
            )
        else:
            dim_join_o, dim_where_o = _dim_filter_join_and_where(
                filters, "COALESCE(o.delivery_store_id, o.billing_customer_id)", "o.business_date"
            )
            active_sku_cnt = int(
                session.scalar(
                    text(
                        f"""
                        SELECT COUNT(DISTINCT l.product_id)
                        FROM std_sales_orders o
                        JOIN std_sales_order_lines l ON l.order_id = o.order_id
                        {dim_join_o}
                        WHERE o.tenant_id = :t
                          AND o.business_date >= CAST(:ps AS date)
                          AND o.business_date < CAST(:pe AS date)
                          AND o.order_status IN ('confirmed', 'header_only')
                          AND NOT o.is_reversal
                          AND NOT l.is_free_gift
                          {dim_where_o}
                          {_sales_cust_scope_sql(
                              viewer, "COALESCE(o.delivery_store_id, o.billing_customer_id)"
                          )}
                        """
                    ),
                    ru_params,
                )
                or 0
            )
        row: Any = {**dict(ru_row), "active_sku_count": active_sku_cnt}
    else:
        cte, params = _filtered_sales_base_sql(
            viewer, filters, include_cost=include_cost, session=session
        )
        gp_cols_sql = f", {gp1_agg_select_sql()}" if include_cost else ""
        row = (
            session.execute(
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
                    {gp_cols_sql}
                FROM filtered_lines
                """
                ),
                params,
            )
            .mappings()
            .one()
        )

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

    pending_count, pending_amount = _pending_order_totals(session, viewer, filters)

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
        # 待审单已到时显示已入账毛销，与待审金额分列。无销售记录时不能从退货推断零销售。
        "gross_sales_cents": (
            None if ret_cov.get("sales_missing") and not pending_count else gross_sales
        ),
        "returns_cents": returns_out,
        "net_sales_cents": net_sales_out,
        "return_rate_pct": ret_rate_out,
        "return_coverage_status": ret_cov_status,
        "return_coverage_missing_dates": ret_missing_dates,
        "return_coverage_note": ret_cov_note,
        "pending_confirmation_order_count": pending_count,
        "pending_confirmation_amount_cents": pending_amount,
        "valid_order_count": int(row["valid_order_count"] or 0),
        "active_store_count": int(row["active_store_count"] or 0),
        "active_sku_count": int(row["active_sku_count"] or 0),
    }

    if include_cost:
        gp1_raw = round_cents_decimal(Decimal(str(row["gp1_dec"] or 0)))
        cov_rows = int(row["covered_cost_rows"] or 0)
        miss_rows = int(row["missing_cost_rows"] or 0)
        tot_cost_rows = cov_rows + miss_rows
        cov_sales = round_cents_decimal(Decimal(str(row["covered_sales_dec"] or 0)))
        conf_cost = round_cents_decimal(Decimal(str(row["confirmed_cost_dec"] or 0)))
        cov_ret_rows = int(row["covered_return_rows"] or 0)
        unrev_ret_rows = int(row["unreversed_return_rows"] or 0)
        unrev_ret_cents = round_cents_decimal(Decimal(str(row["unreversed_return_dec"] or 0)))
        miss_sale_rows = int(row["missing_sale_cost_rows"] or 0)
        gp1_rounding_diff = (cov_sales - conf_cost) - gp1_raw
        if not ret_ok:
            rev_status = "unverified_returns"
        elif (returns_out or 0) == 0 and cov_ret_rows == 0 and unrev_ret_rows == 0:
            rev_status = "no_returns"
        elif unrev_ret_rows == 0:
            rev_status = "complete"
        elif cov_ret_rows > 0:
            rev_status = "partial"
        else:
            rev_status = "unreversed_missing_source"
        if not ret_ok or tot_cost_rows == 0 or (miss_rows > 0 and cov_rows == 0):
            cov_status = (
                "unverified_returns"
                if (not ret_ok and tot_cost_rows > 0 and cov_rows > 0)
                else "none"
            )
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
        summary["missing_sale_cost_rows"] = miss_sale_rows
        summary["missing_cost_revenue_cents"] = round_cents_decimal(
            Decimal(str(row["missing_cost_rev_dec"] or 0))
        )
        summary["covered_sales_cents"] = cov_sales
        summary["confirmed_cost_cents"] = conf_cost
        summary["gp1_rounding_diff_cents"] = gp1_rounding_diff
        summary["return_reversal_status"] = rev_status
        summary["covered_return_rows"] = cov_ret_rows
        summary["unreversed_return_rows"] = unrev_ret_rows
        summary["unreversed_return_cents"] = unrev_ret_cents
    if sum_cache is not None and sum_k is not None:
        saved = dict(summary)
        if isinstance(saved.get("return_coverage_missing_dates"), list):
            saved["return_coverage_missing_dates"] = list(saved["return_coverage_missing_dates"])
        sum_cache[sum_k] = saved
    return summary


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
        safe_ratio_pct(signed_dec, shipped_dec) if (signed_complete and shipped_dec > 0) else None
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
    # 订单归属于客户而非仓库：选定单仓时，分仓出库单总数 / 全司订单总数口径不对等，置空不误导
    order_deliv_rate = None if filters.warehouse else safe_ratio_pct(covered_orders, total_orders)
    same_day_rate = safe_ratio_pct(same_day, covered_orders)
    within_48h_rate = safe_ratio_pct(same_day + next_day, covered_orders)
    msg = (
        f"期间共出库 {delivery_cnt} 单，"
        + (
            "单仓视角暂不核算全司订单出库覆盖率，"
            if filters.warehouse
            else (
                "订单出库覆盖率 "
                f"{f'{order_deliv_rate:.1f}%' if order_deliv_rate is not None else '待核'}，"
            )
        )
        + f"当日发货率 {f'{same_day_rate:.1f}%' if same_day_rate is not None else '待核'}。"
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
