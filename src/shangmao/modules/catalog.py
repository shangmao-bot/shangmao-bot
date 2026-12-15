"""写死的白名单投影数据集目录与强类型 WidgetPayload 适配器（WO-45）。

硬红线（闭环 09 号方案 V0.2 P0-1 / P0-2 / P1-1 / P1-2 / P1-5）：
1. 所有数据集执行器只允许通过 EnvelopeCache 包装现有已审计的 query_* 返回结构，
   严禁直接调用不感知岗位与筛选条件的 concepts.py / primitives.py；
2. 参数仅限纯投影型（条数 limit、状态过滤等），严禁改变底层聚合口径；
3. 每个数据集逐字段标注四档 Sensitivity（PUBLIC / STAFF / SCM_COST / FIN_COST）
   与口径语义（TENANT_GLOBAL / VIEWER_SCOPED）；
4. 投影器同时输出「带原始语义键的投影字典」与「强类型 WidgetPayload」，
   执行引擎在返回前端前对投影字典按访问者岗位执行 contains_sensitive_keys 纵深扫雷，
   任何命中立即 fail-closed 拦截；
5. 不做隐式降级（如库存估值严禁对 ops 悄悄替换成件数）；
6. 完整承接 WO-43 规则：品名优先（空回退 SKU）、过滤 0 动销噪音、透传开单人 partial 披露、
   原样保留 DisclosureOut（防止丢失 _hide_quarantine）。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from shangmao.api.cockpit_auth import ViewerContext, contains_sensitive_keys
from shangmao.api.cockpit_schemas import AvailabilityBlock, TabEnvelope
from shangmao.modules.envelope_cache import EnvelopeCache, SourceTab
from shangmao.modules.sensitivity import (
    ScopeSemantics,
    Sensitivity,
    role_can_access,
    roles_satisfying,
)
from shangmao.modules.spec import (
    MAX_ROWS_PER_WIDGET,
    BarLinePayload,
    BarLinePointOut,
    DataTablePayload,
    DonutPayload,
    DonutSliceOut,
    FunnelComparePayload,
    FunnelStageOut,
    HBarPayload,
    HBarRowOut,
    HeatmapPayload,
    HeatmapRowOut,
    KpiItemOut,
    KpiStripPayload,
    LockedWidgetPayload,
    ParetoPayload,
    ParetoRowOut,
    PayloadUnit,
    QuadrantPointOut,
    ScatterQuadrantPayload,
    TableColumnOut,
    WaterfallPayload,
    WaterfallStepOut,
    WidgetPayload,
    WidgetType,
)

# ── 纯投影型白名单参数模型（全部 extra="forbid"，不改变聚合口径）──


class EmptyParams(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LimitParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    limit: int = Field(default=15, ge=1, le=MAX_ROWS_PER_WIDGET)


class TopStoreLimitParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    limit: int = Field(default=20, ge=1, le=50)


class ParetoLimitParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    limit: int = Field(default=15, ge=1, le=50)


class StockFilterParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    limit: int = Field(default=30, ge=1, le=100)
    status_filter: Literal[
        "all", "alerts_only", "stockout_risk", "overstock_risk", "near_expiry"
    ] = "alerts_only"


@dataclass(frozen=True)
class FieldSpec:
    """数据集单个输出字段的元信息与敏感度标注。"""

    key: str
    label: str
    sensitivity: Sensitivity
    unit: PayloadUnit = "text"
    is_drill_ref: bool = False


ProjectorFn = Callable[
    [TabEnvelope, ViewerContext, WidgetType, BaseModel],
    tuple[dict[str, Any], WidgetPayload, AvailabilityBlock],
]


@dataclass(frozen=True)
class DatasetSpec:
    """一条受控白名单数据集规范。"""

    dataset_id: str
    title: str
    description: str
    category_group: str
    source_tab: SourceTab
    fact_domain: str
    stage: Literal["L1", "L2", "L3"]
    required_tables: tuple[str, ...]
    scope_semantics: ScopeSemantics
    fields: tuple[FieldSpec, ...]
    param_schema: type[BaseModel]
    supported_widgets: frozenset[WidgetType]
    default_widget: WidgetType
    projector: ProjectorFn

    @property
    def required_sensitivities(self) -> frozenset[Sensitivity]:
        return frozenset(f.sensitivity for f in self.fields)

    @property
    def allowed_roles(self) -> frozenset[str]:
        return roles_satisfying(
            self.required_sensitivities,
            scope_semantics=self.scope_semantics,
        )

    def role_permitted(self, role: str) -> bool:
        if self.scope_semantics == ScopeSemantics.TENANT_GLOBAL and role == "sales":
            return False
        return role_can_access(role, self.required_sensitivities)


# ── 工具函数：品名优先、状态汉化、空表判断 ──


def _display_product(row: dict[str, Any]) -> str:
    name = str(row.get("product_name") or "").strip()
    sku = str(row.get("sku") or "").strip()
    return name if name else sku


_STORE_STATUS_ZH: dict[str, str] = {
    "new": "新开门店",
    "active": "活跃门店",
    "silent": "沉默预警",
    "churn_risk": "流失预警",
}

_STOCK_STATUS_ZH: dict[str, str] = {
    "stockout_risk": "缺货风险",
    "overstock_risk": "积压预警",
    "healthy": "健康",
    "no_sales": "无动销",
    "pending_available": "可售待核",
}

_EXPIRY_STATUS_ZH: dict[str, str] = {
    "near_expiry": "临期预警",
    "expired": "已过效期",
    "normal": "效期正常",
    "missing": "缺效期",
    "unknown": "缺效期",
}


def _locked_empty_availability(env: TabEnvelope) -> AvailabilityBlock:
    return AvailabilityBlock(
        status=env.availability.status,
        missing_tables=list(env.availability.missing_tables),
        missing_dimensions=list(env.availability.missing_dimensions),
        unlock_hint=env.availability.unlock_hint,
    )


# ── 17 个确定性投影适配器（全部只读消费既有 query_* 返回结构）──


def _proj_sales_kpi_summary(
    env: TabEnvelope,
    _viewer: ViewerContext,
    _wtype: WidgetType,
    _params: BaseModel,
) -> tuple[dict[str, Any], WidgetPayload, AvailabilityBlock]:
    kpi = env.data.get("kpi") or {}
    dist = env.data.get("distribution_summary") or {}
    ns = kpi.get("net_sales_cents")
    gs = kpi.get("gross_sales_cents")
    ret = kpi.get("returns_cents")
    raw_orders = kpi.get("valid_order_count")
    raw_stores = kpi.get("active_store_count")
    raw_skus = kpi.get("active_sku_count")
    valid_orders = None if raw_orders is None else int(raw_orders)
    active_stores = None if raw_stores is None else int(raw_stores)
    active_skus = None if raw_skus is None else int(raw_skus)
    raw_dist = dist.get("distribution_rate")
    dist_rate_pct = None if raw_dist is None else round(float(raw_dist) * 100.0, 1)

    raw_proj = {
        "net_sales_cents": ns,
        "gross_sales_cents": gs,
        "returns_cents": ret,
        "valid_order_count": valid_orders,
        "active_store_count": active_stores,
        "active_sku_count": active_skus,
        "distribution_rate_pct": dist_rate_pct,
    }
    ns_sub = (
        kpi.get("return_coverage_note") or "缺售后/退货覆盖，净销待核"
        if ns is None
        else (f"退前毛销售 {(int(gs or 0) / 100):,.2f} 元" if gs is not None else "")
    )
    items = [
        KpiItemOut(
            key="net_sales_cents",
            label="期间净销售额",
            value=ns,
            unit="cents",
            sub=ns_sub,
            tone="warn" if ns is None else "pos",
            pending=ns is None,
        ),
        KpiItemOut(
            key="valid_order_count",
            label="有效订单数",
            value=valid_orders,
            unit="count",
            sub="已剔除作废与待确认" if valid_orders is not None else "有效订单数待核",
            tone="warn" if valid_orders is None else "neutral",
            pending=valid_orders is None,
        ),
        KpiItemOut(
            key="active_store_count",
            label="活跃下单门店",
            value=active_stores,
            unit="count",
            sub="期间有非赠品有效单" if active_stores is not None else "活跃门店数待核",
            tone="warn" if active_stores is None else "neutral",
            pending=active_stores is None,
        ),
        KpiItemOut(
            key="distribution_rate_pct",
            label="终端铺货率",
            value=dist_rate_pct,
            unit="pct",
            sub=(
                f"动销商品 {active_skus} 品"
                if active_skus is not None
                else "铺货率待核"
            ),
            tone="warn" if dist_rate_pct is None else "neutral",
            pending=dist_rate_pct is None,
        ),
        KpiItemOut(
            key="active_sku_count",
            label="动销商品数",
            value=active_skus,
            unit="count",
            sub="期间有成交 SKU" if active_skus is not None else "动销商品数待核",
            tone="warn" if active_skus is None else "neutral",
            pending=active_skus is None,
        ),
    ]
    return raw_proj, KpiStripPayload(items=items), _locked_empty_availability(env)


def _proj_sales_route_distribution(
    env: TabEnvelope,
    _viewer: ViewerContext,
    wtype: WidgetType,
    params: BaseModel,
) -> tuple[dict[str, Any], WidgetPayload, AvailabilityBlock]:
    assert isinstance(params, LimitParams)
    src = list(env.data.get("route_distribution") or [])[: params.limit]
    mode = str(env.data.get("distribution_mode") or "order_route")
    rows_raw = [
        {
            "name": str(r.get("name") or r.get("code") or "未填区域"),
            "net_sales_cents": r.get("net_sales_cents"),
            "order_count": int(r.get("row_count") or 0),
        }
        for r in src
    ]
    raw_proj = {"distribution_mode": mode, "rows": rows_raw}
    if wtype == "donut":
        slices = [
            DonutSliceOut(label=r["name"], value=max(0, int(r["net_sales_cents"] or 0)))
            for r in rows_raw
            if (r["net_sales_cents"] or 0) > 0
        ]
        return (
            raw_proj,
            DonutPayload(unit="cents", center_label="净销占比", slices=slices),
            _locked_empty_availability(env),
        )
    if wtype == "data_table":
        cols = [
            TableColumnOut(key="name", label="区域/门店", unit="text"),
            TableColumnOut(key="net_sales_cents", label="净销售额", unit="cents", align="right"),
            TableColumnOut(key="order_count", label="订单数", unit="count", align="right"),
        ]
        return (
            raw_proj,
            DataTablePayload(columns=cols, rows=rows_raw, total_count=len(rows_raw)),
            _locked_empty_availability(env),
        )
    hbar_rows = [
        HBarRowOut(
            label=r["name"],
            value=r["net_sales_cents"],
            sub_label=f"{r['order_count']}单",
            pending=r["net_sales_cents"] is None,
        )
        for r in rows_raw
    ]
    return raw_proj, HBarPayload(unit="cents", rows=hbar_rows), _locked_empty_availability(env)


def _proj_sales_daily_trend(
    env: TabEnvelope,
    _viewer: ViewerContext,
    wtype: WidgetType,
    params: BaseModel,
) -> tuple[dict[str, Any], WidgetPayload, AvailabilityBlock]:
    assert isinstance(params, LimitParams)
    series = list(env.data.get("daily_series") or [])[-params.limit :]
    rows_raw = [
        {
            "date": str(d.get("date") or ""),
            "net_sales_cents": d.get("net_sales_cents"),
            "gross_sales_cents": d.get("gross_sales_cents"),
            "order_count": int(d.get("order_count") or 0),
            "store_count": int(d.get("store_count") or 0),
        }
        for d in series
    ]
    raw_proj = {"rows": rows_raw}
    if wtype == "data_table":
        cols = [
            TableColumnOut(key="date", label="业务日期", unit="text"),
            TableColumnOut(key="net_sales_cents", label="净销售额", unit="cents", align="right"),
            TableColumnOut(
                key="gross_sales_cents", label="退前销售额", unit="cents", align="right"
            ),
            TableColumnOut(key="order_count", label="订单数", unit="count", align="right"),
            TableColumnOut(key="store_count", label="下单门店", unit="count", align="right"),
        ]
        return (
            raw_proj,
            DataTablePayload(columns=cols, rows=rows_raw, total_count=len(rows_raw)),
            _locked_empty_availability(env),
        )
    has_any_net = any(r["net_sales_cents"] is not None for r in rows_raw)
    bar_key = "net_sales_cents" if has_any_net else "gross_sales_cents"
    bar_label = "日净销售额" if has_any_net else "日退前销售额（退货待核）"
    points = [
        BarLinePointOut(
            label=r["date"][5:] if len(r["date"]) >= 10 else r["date"],
            bar_value=r[bar_key],
            line_value=r["order_count"],
        )
        for r in rows_raw
    ]
    return (
        raw_proj,
        BarLinePayload(
            bar_label=bar_label,
            line_label="有效单数",
            bar_unit="cents",
            line_unit="count",
            points=points,
        ),
        _locked_empty_availability(env),
    )


def _proj_stores_lifecycle(
    env: TabEnvelope,
    _viewer: ViewerContext,
    wtype: WidgetType,
    _params: BaseModel,
) -> tuple[dict[str, Any], WidgetPayload, AvailabilityBlock]:
    lc = env.data.get("lifecycle_summary") or {}
    total = int(lc.get("total_terminals") or 0)
    new_n = int(lc.get("new") or 0)
    active_n = int(lc.get("active") or 0)
    silent_n = int(lc.get("silent") or 0)
    churn_n = int(lc.get("churn_risk") or 0)
    raw_proj = {
        "total_terminals": total,
        "new": new_n,
        "active": active_n,
        "silent": silent_n,
        "churn_risk": churn_n,
    }
    if wtype == "donut":
        slices = [
            DonutSliceOut(label="活跃门店", value=active_n, color="#16a34a"),
            DonutSliceOut(label="新开门店", value=new_n, color="#2563eb"),
            DonutSliceOut(label="沉默预警", value=silent_n, color="#d97706"),
            DonutSliceOut(label="流失预警", value=churn_n, color="#dc2626"),
        ]
        return (
            raw_proj,
            DonutPayload(unit="count", center_label=f"终端 {total} 家", slices=slices),
            _locked_empty_availability(env),
        )
    items = [
        KpiItemOut(key="total_terminals", label="终端门店总数", value=total, unit="count"),
        KpiItemOut(key="active", label="活跃门店", value=active_n, unit="count", tone="pos"),
        KpiItemOut(key="new", label="新开门店", value=new_n, unit="count", tone="pos"),
        KpiItemOut(key="silent", label="沉默预警店", value=silent_n, unit="count", tone="warn"),
        KpiItemOut(key="churn_risk", label="流失预警店", value=churn_n, unit="count", tone="neg"),
    ]
    return raw_proj, KpiStripPayload(items=items), _locked_empty_availability(env)


def _proj_stores_quadrant(
    env: TabEnvelope,
    _viewer: ViewerContext,
    wtype: WidgetType,
    params: BaseModel,
) -> tuple[dict[str, Any], WidgetPayload, AvailabilityBlock]:
    assert isinstance(params, LimitParams)
    sq = env.data.get("store_quadrant") or {}
    items_src = list(sq.get("items") or [])[: params.limit]
    rows_raw = [
        {
            "store_name": str(it.get("store_name") or ""),
            "net_sales_cents": it.get("net_sales_cents"),
            "order_count": int(it.get("order_count") or 0),
            "active_skus": int(it.get("active_skus") or 0),
            "quadrant": str(it.get("quadrant") or ""),
        }
        for it in items_src
    ]
    raw_proj = {
        "rows": rows_raw,
        "x_median": sq.get("x_median"),
        "y_median": sq.get("y_median"),
        "total_ordered_stores": int(sq.get("total_ordered_stores") or len(rows_raw)),
    }
    if wtype == "data_table":
        cols = [
            TableColumnOut(key="store_name", label="终端门店", unit="text"),
            TableColumnOut(key="quadrant", label="象限分层", unit="text"),
            TableColumnOut(key="net_sales_cents", label="净销售额", unit="cents", align="right"),
            TableColumnOut(key="order_count", label="下单次数", unit="count", align="right"),
            TableColumnOut(key="active_skus", label="动销品数", unit="count", align="right"),
        ]
        return (
            raw_proj,
            DataTablePayload(
                columns=cols,
                rows=rows_raw,
                total_count=int(sq.get("total_ordered_stores") or len(rows_raw)),
            ),
            _locked_empty_availability(env),
        )
    pts = [
        QuadrantPointOut(
            name=r["store_name"],
            sub_label=f"动销 {r['active_skus']} 品",
            x=float(r["net_sales_cents"] or 0),
            y=float(r["order_count"]),
            size=float(max(1, r["active_skus"])),
            quadrant=r["quadrant"],
        )
        for r in rows_raw
        if r["net_sales_cents"] is not None
    ]
    med_pop = sq.get("median_population_count", len(rows_raw))
    note = f"按全量 {med_pop} 家有单终端计算中位线，展示前 {len(pts)} 家"
    return (
        raw_proj,
        ScatterQuadrantPayload(
            x_label="期间净销售额",
            y_label="有效下单次数",
            x_unit="cents",
            y_unit="count",
            x_median=float(sq["x_median"]) if sq.get("x_median") is not None else None,
            y_median=float(sq["y_median"]) if sq.get("y_median") is not None else None,
            quadrant_labels=["核心高频店", "高潜培育店", "低频大单店", "待激活店"],
            items=pts,
            summary_note=note,
        ),
        _locked_empty_availability(env),
    )


def _proj_stores_warning_list(
    env: TabEnvelope,
    _viewer: ViewerContext,
    _wtype: WidgetType,
    params: BaseModel,
) -> tuple[dict[str, Any], WidgetPayload, AvailabilityBlock]:
    assert isinstance(params, TopStoreLimitParams)
    src = list(env.data.get("warning_stores") or [])
    rows_raw = [
        {
            "customer_name": str(r.get("customer_name") or ""),
            "dim_node_name": str(r.get("dim_node_name") or "-"),
            "status_label": _STORE_STATUS_ZH.get(
                str(r.get("status") or ""), str(r.get("status") or "")
            ),
            "last_order_date": str(r.get("last_order_date") or "-"),
            "days_since_last": r.get("days_since_last"),
            "last_doc_no": r.get("last_doc_no"),
            "detail_url": r.get("detail_url"),
        }
        for r in src[: params.limit]
    ]
    raw_proj = {"rows": rows_raw, "total_count": len(src)}
    cols = [
        TableColumnOut(key="customer_name", label="门店名称", unit="text"),
        TableColumnOut(key="dim_node_name", label="片区/线路", unit="text"),
        TableColumnOut(key="status_label", label="预警状态", unit="text", align="center"),
        TableColumnOut(key="last_order_date", label="最近下单日", unit="text", align="center"),
        TableColumnOut(key="days_since_last", label="未订天数", unit="days", align="right"),
        TableColumnOut(
            key="last_doc_no", label="最近原单", unit="text", align="center", is_drill_ref=True
        ),
    ]
    return (
        raw_proj,
        DataTablePayload(
            columns=cols,
            rows=rows_raw,
            total_count=len(src),
            empty_text="当前无沉默或流失预警门店",
        ),
        _locked_empty_availability(env),
    )


def _proj_stores_daily_heatmap(
    env: TabEnvelope,
    _viewer: ViewerContext,
    _wtype: WidgetType,
    params: BaseModel,
) -> tuple[dict[str, Any], WidgetPayload, AvailabilityBlock]:
    assert isinstance(params, LimitParams)
    hm = env.data.get("daily_heatmap") or {}
    cols = [str(c) for c in (hm.get("cols") or [])]
    rows_src = list(hm.get("rows") or [])[: params.limit]
    rows_out = [
        HeatmapRowOut(
            name=str(r.get("name") or ""),
            values=list((r.get("values_cents") or [])),
        )
        for r in rows_src
    ]
    raw_proj = {
        "cols": cols,
        "rows": [{"name": r.name, "values_cents": r.values} for r in rows_out],
    }
    return (
        raw_proj,
        HeatmapPayload(unit="cents", cols=cols, col_labels=cols, rows=rows_out),
        _locked_empty_availability(env),
    )


def _proj_stores_reorder_overdue(
    env: TabEnvelope,
    _viewer: ViewerContext,
    _wtype: WidgetType,
    params: BaseModel,
) -> tuple[dict[str, Any], WidgetPayload, AvailabilityBlock]:
    assert isinstance(params, TopStoreLimitParams)
    src = list(env.data.get("reorder_alerts") or [])
    rows_raw = [
        {
            "customer_name": str(r.get("customer_name") or ""),
            "product_display": _display_product(r),
            "sku": str(r.get("sku") or ""),
            "status_label": "超期未订" if r.get("status") == "overdue" else "样本不足待观察",
            "order_count": int(r.get("order_count") or 0),
            "median_cycle_days": r.get("median_cycle_days"),
            "days_since_last": r.get("days_since_last"),
        }
        for r in src[: params.limit]
    ]
    raw_proj = {"rows": rows_raw, "total_count": len(src)}
    cols = [
        TableColumnOut(key="customer_name", label="终端门店", unit="text"),
        TableColumnOut(key="product_display", label="商品名称", unit="text"),
        TableColumnOut(key="status_label", label="复购状态", unit="text", align="center"),
        TableColumnOut(key="order_count", label="历史单数", unit="count", align="right"),
        TableColumnOut(key="median_cycle_days", label="中位周期", unit="days", align="right"),
        TableColumnOut(key="days_since_last", label="距上次下单", unit="days", align="right"),
    ]
    return (
        raw_proj,
        DataTablePayload(
            columns=cols,
            rows=rows_raw,
            total_count=len(src),
            empty_text="当前无超期未复购记录",
        ),
        _locked_empty_availability(env),
    )


def _proj_products_pareto_abc(
    env: TabEnvelope,
    _viewer: ViewerContext,
    wtype: WidgetType,
    params: BaseModel,
) -> tuple[dict[str, Any], WidgetPayload, AvailabilityBlock]:
    assert isinstance(params, ParetoLimitParams)
    src = list(env.data.get("pareto") or env.data.get("sku_items") or [])[: params.limit]
    rows_raw = [
        {
            "product_display": _display_product(r),
            "sku": str(r.get("sku") or ""),
            "base_category": str(r.get("base_category") or ""),
            "abc_class": str(r.get("abc_class") or ""),
            "net_sales_cents": r.get("net_sales_cents"),
            "share_pct": r.get("share_pct"),
            "cum_share_pct": r.get("cum_share_pct"),
            "ordered_terminals": int(r.get("ordered_terminals") or 0),
        }
        for r in src
    ]
    raw_proj = {"rows": rows_raw}
    if wtype == "hbar":
        return (
            raw_proj,
            HBarPayload(
                unit="cents",
                rows=[
                    HBarRowOut(
                        label=r["product_display"],
                        value=r["net_sales_cents"],
                        sub_label=f"{r['abc_class']}类 · {r['ordered_terminals']}店",
                        pending=r["net_sales_cents"] is None,
                    )
                    for r in rows_raw
                ],
            ),
            _locked_empty_availability(env),
        )
    if wtype == "data_table":
        cols = [
            TableColumnOut(key="product_display", label="商品名称", unit="text"),
            TableColumnOut(key="base_category", label="品类", unit="text"),
            TableColumnOut(key="abc_class", label="ABC分级", unit="text", align="center"),
            TableColumnOut(key="net_sales_cents", label="净销售额", unit="cents", align="right"),
            TableColumnOut(key="share_pct", label="销售占比", unit="pct", align="right"),
            TableColumnOut(key="ordered_terminals", label="有单门店", unit="count", align="right"),
        ]
        return (
            raw_proj,
            DataTablePayload(columns=cols, rows=rows_raw, total_count=len(rows_raw)),
            _locked_empty_availability(env),
        )
    return (
        raw_proj,
        ParetoPayload(
            unit="cents",
            rows=[
                ParetoRowOut(
                    label=r["product_display"],
                    sub_label=r["sku"],
                    value=r["net_sales_cents"],
                    cum_pct=float(r["cum_share_pct"]) if r["cum_share_pct"] is not None else None,
                    abc_class=r["abc_class"],
                )
                for r in rows_raw
            ],
        ),
        _locked_empty_availability(env),
    )


def _proj_products_quadrant_matrix(
    env: TabEnvelope,
    _viewer: ViewerContext,
    wtype: WidgetType,
    params: BaseModel,
) -> tuple[dict[str, Any], WidgetPayload, AvailabilityBlock]:
    assert isinstance(params, LimitParams)
    pq = env.data.get("product_quadrant") or {}
    items_src = [
        it
        for it in (pq.get("items") or [])
        if (it.get("net_sales_cents") or 0) > 0 or it.get("net_sales_cents") is None
    ][: params.limit]
    rows_raw = [
        {
            "product_display": _display_product(it),
            "sku": str(it.get("sku") or ""),
            "quadrant": str(it.get("quadrant") or ""),
            "share_pct": it.get("share_pct"),
            "distribution_pct": it.get("distribution_pct"),
            "ordered_terminals": int(it.get("ordered_terminals") or 0),
            "net_sales_cents": it.get("net_sales_cents"),
        }
        for it in items_src
    ]
    raw_proj = {
        "rows": rows_raw,
        "x_median": pq.get("x_median"),
        "y_median": pq.get("y_median"),
    }
    if wtype == "data_table":
        cols = [
            TableColumnOut(key="product_display", label="商品名称", unit="text"),
            TableColumnOut(key="quadrant", label="商品分层", unit="text"),
            TableColumnOut(key="share_pct", label="销售占比", unit="pct", align="right"),
            TableColumnOut(key="distribution_pct", label="终端铺货率", unit="pct", align="right"),
            TableColumnOut(key="ordered_terminals", label="有单门店", unit="count", align="right"),
        ]
        return (
            raw_proj,
            DataTablePayload(columns=cols, rows=rows_raw, total_count=len(rows_raw)),
            _locked_empty_availability(env),
        )
    pts = [
        QuadrantPointOut(
            name=r["product_display"],
            sub_label=r["sku"],
            x=float(r["share_pct"] or 0.0),
            y=float(r["distribution_pct"] or 0.0),
            size=float(max(1, r["ordered_terminals"])),
            quadrant=r["quadrant"],
        )
        for r in rows_raw
        if r["share_pct"] is not None
    ]
    return (
        raw_proj,
        ScatterQuadrantPayload(
            x_label="销售占比(%)",
            y_label="终端铺货率(%)",
            x_unit="pct",
            y_unit="pct",
            x_median=float(pq["x_median"]) if pq.get("x_median") is not None else None,
            y_median=float(pq["y_median"]) if pq.get("y_median") is not None else None,
            quadrant_labels=["核心主力品", "高铺低占品", "集中高单品", "长尾待核品"],
            items=pts,
            summary_note=f"仅纳入有正动销商品，展示 {len(pts)} 个 SKU",
        ),
        _locked_empty_availability(env),
    )


def _proj_products_sku_heatmap(
    env: TabEnvelope,
    _viewer: ViewerContext,
    _wtype: WidgetType,
    params: BaseModel,
) -> tuple[dict[str, Any], WidgetPayload, AvailabilityBlock]:
    assert isinstance(params, LimitParams)
    # 优先使用 WO-43 热销商品×近期日动销热力图，避免稀疏全零
    trend_hm = env.data.get("sku_trend_heatmap") or {}
    if trend_hm.get("rows"):
        cols = [str(c) for c in (trend_hm.get("cols") or [])]
        rows_out = [
            HeatmapRowOut(
                name=str(r.get("name") or r.get("sku") or ""),
                values=list((r.get("values_cents") or [])),
            )
            for r in list(trend_hm.get("rows") or [])[: params.limit]
        ]
        raw_proj = {
            "cols": cols,
            "rows": [{"name": r.name, "values_cents": r.values} for r in rows_out],
        }
        return (
            raw_proj,
            HeatmapPayload(unit="cents", cols=cols, col_labels=cols, rows=rows_out),
            _locked_empty_availability(env),
        )
    cols = [str(c) for c in (env.data.get("heatmap_cols") or [])]
    col_labels = [str(c) for c in (env.data.get("heatmap_col_labels") or cols)]
    rows_out = [
        HeatmapRowOut(
            name=str(r.get("name") or ""),
            values=list((r.get("values_cents") or [])),
        )
        for r in list(env.data.get("heatmap_rows") or [])[: params.limit]
    ]
    raw_proj = {
        "cols": cols,
        "rows": [{"name": r.name, "values_cents": r.values} for r in rows_out],
    }
    return (
        raw_proj,
        HeatmapPayload(unit="cents", cols=cols, col_labels=col_labels, rows=rows_out),
        _locked_empty_availability(env),
    )


def _proj_team_order_taker_ranking(
    env: TabEnvelope,
    _viewer: ViewerContext,
    wtype: WidgetType,
    params: BaseModel,
) -> tuple[dict[str, Any], WidgetPayload, AvailabilityBlock]:
    assert isinstance(params, LimitParams)
    scope = str(env.data.get("scope") or "locked")
    src = list(env.data.get("rep_rows") or [])[: params.limit]
    # 严格不投影 gross_profit_one_cents / gross_margin_one_pct，保证 STAFF 级无成本泄露
    rows_raw = [
        {
            "rep_user_id": str(r.get("rep_user_id") or ""),
            "sales_cents": (
                r.get("gross_sales_cents")
                if scope == "order_taker_derived"
                else r.get("net_sales_cents")
            ),
            "order_count": int(r.get("order_count") or 0),
            "ordered_terminals": int(r.get("ordered_terminals") or 0),
        }
        for r in src
    ]
    raw_proj = {"scope": scope, "rows": rows_raw}
    if wtype == "data_table":
        amt_label = "开单退前额" if scope == "order_taker_derived" else "净销售额"
        cols = [
            TableColumnOut(key="rep_user_id", label="业务员/开单人", unit="text"),
            TableColumnOut(key="sales_cents", label=amt_label, unit="cents", align="right"),
            TableColumnOut(key="order_count", label="有效单数", unit="count", align="right"),
            TableColumnOut(
                key="ordered_terminals", label="成交终端数", unit="count", align="right"
            ),
        ]
        return (
            raw_proj,
            DataTablePayload(
                columns=cols,
                rows=rows_raw,
                total_count=len(rows_raw),
                empty_text="暂无业务员/开单人业绩数据",
            ),
            _locked_empty_availability(env),
        )
    return (
        raw_proj,
        HBarPayload(
            unit="cents",
            rows=[
                HBarRowOut(
                    label=r["rep_user_id"],
                    value=r["sales_cents"],
                    sub_label=f"{r['order_count']}单 · {r['ordered_terminals']}店",
                    pending=r["sales_cents"] is None,
                )
                for r in rows_raw
            ],
            empty_text="暂无业务员/开单人排行数据",
        ),
        _locked_empty_availability(env),
    )


def _proj_stock_health_alerts(
    env: TabEnvelope,
    _viewer: ViewerContext,
    wtype: WidgetType,
    params: BaseModel,
) -> tuple[dict[str, Any], WidgetPayload, AvailabilityBlock]:
    assert isinstance(params, StockFilterParams)
    kpi = env.data.get("kpi") or {}
    blocks = env.data.get("blocks") or {}
    if not blocks.get("stock_ready"):
        avail = AvailabilityBlock(
            status="locked",
            missing_tables=["std_inventory_snapshots"],
            unlock_hint="导入当前仓库库存查询表后解锁库存健康预警",
        )
        return {"stock_ready": False}, KpiStripPayload(items=[]), avail

    # 严格零成本字段（不含 inventory_value_cents / stock_value_cents / total_po_amount_cents）
    if wtype == "kpi_strip":
        raw_proj = {
            "stockout_risk": kpi.get("stockout_risk"),
            "overstock_risk": kpi.get("overstock_risk"),
            "near_expiry": kpi.get("near_expiry"),
            "healthy": kpi.get("healthy"),
            "pending_available": kpi.get("pending_available"),
        }
        items = [
            KpiItemOut(
                key="stockout_risk",
                label="缺货风险品",
                value=kpi.get("stockout_risk"),
                unit="count",
                tone="neg",
            ),
            KpiItemOut(
                key="near_expiry",
                label="临期效期品",
                value=kpi.get("near_expiry"),
                unit="count",
                tone="neg",
            ),
            KpiItemOut(
                key="overstock_risk",
                label="积压占资品",
                value=kpi.get("overstock_risk"),
                unit="count",
                tone="warn",
            ),
            KpiItemOut(
                key="healthy",
                label="库存健康品",
                value=kpi.get("healthy"),
                unit="count",
                tone="pos",
            ),
            KpiItemOut(
                key="pending_available",
                label="可售待核品",
                value=kpi.get("pending_available"),
                unit="count",
                tone="warn" if (kpi.get("pending_available") or 0) > 0 else "neutral",
            ),
        ]
        return raw_proj, KpiStripPayload(items=items), _locked_empty_availability(env)

    if wtype == "hbar":
        wh_dist = list(env.data.get("warehouse_distribution") or [])[: params.limit]
        rows_raw = [
            {"warehouse_name": str(w.get("label") or ""), "available_qty": w.get("value")}
            for w in wh_dist
        ]
        return (
            {"rows": rows_raw},
            HBarPayload(
                unit="qty",
                rows=[
                    HBarRowOut(label=r["warehouse_name"], value=r["available_qty"])
                    for r in rows_raw
                ],
                empty_text="暂无各仓可售库存分布",
            ),
            _locked_empty_availability(env),
        )

    src_items = list(env.data.get("stock_items") or [])
    sf = params.status_filter
    filtered: list[dict[str, Any]] = []
    for it in src_items:
        st = str(it.get("stock_status") or "")
        ex = str(it.get("expiry_status") or "")
        if (
            sf == "alerts_only"
            and st not in {"stockout_risk", "overstock_risk"}
            and ex not in {"near_expiry", "expired"}
        ):
            continue
        if sf == "stockout_risk" and st != "stockout_risk":
            continue
        if sf == "overstock_risk" and st != "overstock_risk":
            continue
        if sf == "near_expiry" and ex not in {"near_expiry", "expired"}:
            continue
        filtered.append(
            {
                "warehouse_name": str(it.get("warehouse_name") or ""),
                "product_display": _display_product(it),
                "sku": str(it.get("sku") or ""),
                "on_hand": it.get("on_hand"),
                "available": it.get("available"),
                "days_of_supply": it.get("days_of_supply"),
                "stock_status_label": _STOCK_STATUS_ZH.get(st, st),
                "expiry_status_label": _EXPIRY_STATUS_ZH.get(ex, ex),
            }
        )
    rows_out = filtered[: params.limit]
    cols = [
        TableColumnOut(key="warehouse_name", label="仓库", unit="text"),
        TableColumnOut(key="product_display", label="商品名称", unit="text"),
        TableColumnOut(key="available", label="可售量", unit="qty", align="right"),
        TableColumnOut(key="days_of_supply", label="可售天数", unit="days", align="right"),
        TableColumnOut(key="stock_status_label", label="周转状态", unit="text", align="center"),
        TableColumnOut(key="expiry_status_label", label="效期状态", unit="text", align="center"),
    ]
    return (
        {"rows": rows_out, "total_count": len(filtered)},
        DataTablePayload(
            columns=cols,
            rows=rows_out,
            total_count=len(filtered),
            empty_text="当前筛选下无库存预警明细",
        ),
        _locked_empty_availability(env),
    )


def _proj_stock_valuation_summary(
    env: TabEnvelope,
    _viewer: ViewerContext,
    wtype: WidgetType,
    params: BaseModel,
) -> tuple[dict[str, Any], WidgetPayload, AvailabilityBlock]:
    assert isinstance(params, LimitParams)
    kpi = env.data.get("kpi") or {}
    blocks = env.data.get("blocks") or {}
    if not blocks.get("stock_ready"):
        avail = AvailabilityBlock(
            status="locked",
            missing_tables=["std_inventory_snapshots"],
            unlock_hint="导入库存快照与商品进价后解锁库存估值视角",
        )
        return {"stock_ready": False}, KpiStripPayload(items=[]), avail

    if wtype == "hbar":
        # 严格从 stock_items 读取明确语义键 stock_value_cents，不做隐式数量降级
        src = list(env.data.get("stock_items") or [])
        rows_raw = [
            {
                "product_display": _display_product(it),
                "sku": str(it.get("sku") or ""),
                "stock_value_cents": it.get("stock_value_cents"),
                "days_of_supply": it.get("days_of_supply"),
            }
            for it in src
            if it.get("stock_value_cents") is not None
        ][: params.limit]
        return (
            {"rows": rows_raw},
            HBarPayload(
                unit="cents",
                rows=[
                    HBarRowOut(
                        label=r["product_display"],
                        value=r["stock_value_cents"],
                        sub_label=(
                            f"可售 {r['days_of_supply']} 天"
                            if r["days_of_supply"] is not None
                            else ""
                        ),
                    )
                    for r in rows_raw
                ],
                empty_text="商品缺少进价成本，库存估值明细待核",
            ),
            _locked_empty_availability(env),
        )

    inv_val = kpi.get("inventory_value_cents")
    miss_skus = int(kpi.get("missing_cost_skus") or 0)
    po_amt = kpi.get("total_po_amount_cents")
    po_cnt = int(kpi.get("po_count") or 0)
    raw_proj = {
        "inventory_value_cents": inv_val,
        "missing_cost_skus": miss_skus,
        "total_po_amount_cents": po_amt,
        "po_count": po_cnt,
    }
    items = [
        KpiItemOut(
            key="inventory_value_cents",
            label="可售仓存估值",
            value=inv_val,
            unit="cents",
            sub=f"另有 {miss_skus} 品缺进价待核" if miss_skus > 0 else "按已核商品进价估算",
            pending=inv_val is None,
        ),
        KpiItemOut(
            key="missing_cost_skus",
            label="缺进价在库品数",
            value=miss_skus,
            unit="count",
            tone="warn" if miss_skus > 0 else "pos",
        ),
        KpiItemOut(
            key="total_po_amount_cents",
            label="期间采购总额",
            value=po_amt,
            unit="cents",
            sub=f"采购单 {po_cnt} 张" if po_amt is not None else "待导入采购订单表",
            pending=po_amt is None,
        ),
    ]
    return raw_proj, KpiStripPayload(items=items), _locked_empty_availability(env)


def _proj_finance_margin_waterfall(
    env: TabEnvelope,
    _viewer: ViewerContext,
    wtype: WidgetType,
    _params: BaseModel,
) -> tuple[dict[str, Any], WidgetPayload, AvailabilityBlock]:
    kpi = env.data.get("kpi") or {}
    blocks = env.data.get("blocks") or {}
    gp1 = kpi.get("gross_profit_one_cents")
    gp1_pct = kpi.get("gross_margin_one_pct")
    gp2 = kpi.get("gross_profit_two_cents")
    ar_c = kpi.get("ar_balance_cents")
    pay_c = kpi.get("payment_total_cents")
    ledger_ready = bool(blocks.get("fee_ledger_ready"))
    pay_ready = bool(blocks.get("payments_ready"))
    fin_avail = (
        AvailabilityBlock(status="ready")
        if (gp1 is not None and env.availability.status != "locked")
        else _locked_empty_availability(env)
    )
    if wtype == "kpi_strip":
        raw_proj = {
            "net_sales_cents": kpi.get("net_sales_cents"),
            "gross_profit_one_cents": gp1,
            "gross_margin_one_pct": gp1_pct,
            "gross_profit_two_cents": gp2,
            "ar_balance_cents": ar_c,
            "missing_cost_rows": kpi.get("missing_cost_rows"),
        }
        miss_r = int(kpi.get("missing_cost_rows") or 0)
        if gp1 is None:
            gp1_sub = "毛利一待核（缺已确认销售明细或成本凭据）"
        elif miss_r > 0:
            gp1_sub = f"缺成本 {miss_r} 行已单列"
        else:
            gp1_sub = "全量销售行已核成本"
        items = [
            KpiItemOut(
                key="net_sales_cents",
                label="财务净销售额",
                value=kpi.get("net_sales_cents"),
                unit="cents",
                pending=kpi.get("net_sales_cents") is None,
            ),
            KpiItemOut(
                key="gross_profit_one_cents",
                label="毛利一（已核成本）",
                value=gp1,
                unit="cents",
                sub=gp1_sub,
                tone="warn" if gp1 is None else "pos",
                pending=gp1 is None,
            ),
            KpiItemOut(
                key="gross_margin_one_pct",
                label="毛利率一",
                value=gp1_pct,
                unit="pct",
                pending=gp1_pct is None,
            ),
        ]
        if ledger_ready or gp2 is not None:
            items.append(
                KpiItemOut(
                    key="gross_profit_two_cents",
                    label="净额毛利二",
                    value=gp2,
                    unit="cents",
                    sub="含确认返利与实垫费用" if gp2 is not None else "仅整月全盘口径可算",
                    pending=gp2 is None,
                )
            )
        if ar_c is not None:
            ar_sub = f"快照 {kpi.get('ar_snapshot_date')}"
            if pay_ready and pay_c is not None:
                ar_sub = f"{ar_sub} · 实收 {pay_c / 100:,.2f} 元"
            items.append(
                KpiItemOut(
                    key="ar_balance_cents",
                    label="客户应收余额",
                    value=ar_c,
                    unit="cents",
                    sub=ar_sub,
                    pending=False,
                )
            )
        elif not ledger_ready:
            items.append(
                KpiItemOut(
                    key="ar_balance_cents",
                    label="客户应收余额",
                    value=None,
                    unit="cents",
                    sub="待导入应收余额表",
                    pending=True,
                )
            )
        return raw_proj, KpiStripPayload(items=items), fin_avail

    wf_src = list(env.data.get("waterfall") or [])
    steps: list[WaterfallStepOut] = []
    for s in wf_src:
        is_pend = bool(s.get("pending") or s.get("value") is None)
        if is_pend and not ledger_ready and gp1 is not None:
            continue
        steps.append(
            WaterfallStepOut(
                label=str(s.get("label") or ""),
                value=s.get("value"),
                kind=(
                    "pending"
                    if is_pend
                    else ("total" if s.get("total") else "delta")
                ),
            )
        )
    raw_proj = {
        "gross_profit_one_cents": gp1,
        "gross_profit_two_cents": gp2,
        "steps": [{"label": s.label, "value": s.value, "kind": s.kind} for s in steps],
    }
    return raw_proj, WaterfallPayload(unit="cents", steps=steps), fin_avail


def _proj_finance_ar_top_balances(
    env: TabEnvelope,
    _viewer: ViewerContext,
    wtype: WidgetType,
    params: BaseModel,
) -> tuple[dict[str, Any], WidgetPayload, AvailabilityBlock]:
    assert isinstance(params, LimitParams)
    blocks = env.data.get("blocks") or {}
    if not blocks.get("ar_ready"):
        avail = AvailabilityBlock(
            status="locked",
            missing_tables=["std_ar_snapshots"],
            unlock_hint="导入客户应收账款余额表后解锁应收余额排行",
        )
        return (
            {"ar_ready": False, "balance_cents": None},
            DataTablePayload(columns=[], rows=[], empty_text="待导入客户应收账款余额表")
            if wtype == "data_table"
            else HBarPayload(unit="cents", rows=[], empty_text="待导入客户应收账款余额表"),
            avail,
        )

    src = list(env.data.get("ar_customers") or [])[: params.limit]
    rows_raw = [
        {
            "customer_name": str(r.get("customer_name") or ""),
            "snapshot_date": str(r.get("snapshot_date") or ""),
            "balance_cents": int(r.get("balance_cents") or 0),
        }
        for r in src
    ]
    raw_proj = {"rows": rows_raw}
    ar_avail = AvailabilityBlock(status="ready")
    if wtype == "data_table":
        cols = [
            TableColumnOut(key="customer_name", label="客户名称", unit="text"),
            TableColumnOut(key="snapshot_date", label="快照日期", unit="text", align="center"),
            TableColumnOut(key="balance_cents", label="应收余额", unit="cents", align="right"),
        ]
        return (
            raw_proj,
            DataTablePayload(columns=cols, rows=rows_raw, total_count=len(rows_raw)),
            ar_avail,
        )
    return (
        raw_proj,
        HBarPayload(
            unit="cents",
            rows=[
                HBarRowOut(
                    label=r["customer_name"],
                    value=r["balance_cents"],
                    sub_label=r["snapshot_date"],
                )
                for r in rows_raw
            ],
        ),
        ar_avail,
    )


def _proj_fulfillment_gap_funnel(
    env: TabEnvelope,
    _viewer: ViewerContext,
    wtype: WidgetType,
    _params: BaseModel,
) -> tuple[dict[str, Any], WidgetPayload, AvailabilityBlock]:
    blocks = env.data.get("blocks") or {}
    if env.availability.status == "locked" or not blocks.get("deliveries_ready"):
        avail = AvailabilityBlock(
            status="locked",
            missing_tables=["std_deliveries"],
            unlock_hint=(
                "需导入商品级出库/签收明细解锁订发签漏斗；"
                "盘盈盘亏请改选「库存盈亏与移动流水」积木"
            ),
        )
        return (
            {"locked": True},
            LockedWidgetPayload(
                reason="暂未接入商品级出库/签收明细",
                unlock_hint=avail.unlock_hint,
            ),
            avail,
        )
    kpi = env.data.get("kpi") or {}
    if wtype == "kpi_strip":
        raw_proj = {
            "ordered_base_qty": kpi.get("ordered_base_qty"),
            "shipped_base_qty": kpi.get("shipped_base_qty"),
            "signed_base_qty": kpi.get("signed_base_qty"),
            "shortage_base_qty": kpi.get("shortage_base_qty"),
            "fulfill_rate_pct": kpi.get("fulfill_rate_pct"),
        }
        items = [
            KpiItemOut(
                key="ordered_base_qty",
                label="订货基础量",
                value=kpi.get("ordered_base_qty"),
                unit="qty",
                pending=kpi.get("ordered_base_qty") is None,
            ),
            KpiItemOut(
                key="shipped_base_qty",
                label="实发基础量",
                value=kpi.get("shipped_base_qty"),
                unit="qty",
                pending=kpi.get("shipped_base_qty") is None,
            ),
            KpiItemOut(
                key="signed_base_qty",
                label="签收基础量",
                value=kpi.get("signed_base_qty"),
                unit="qty",
                pending=kpi.get("signed_base_qty") is None,
            ),
            KpiItemOut(
                key="shortage_base_qty",
                label="短缺差异量",
                value=kpi.get("shortage_base_qty"),
                unit="qty",
                tone="warn",
                pending=kpi.get("shortage_base_qty") is None,
            ),
            KpiItemOut(
                key="fulfill_rate_pct",
                label="订单履约率",
                value=kpi.get("fulfill_rate_pct"),
                unit="pct",
                pending=kpi.get("fulfill_rate_pct") is None,
            ),
        ]
        return raw_proj, KpiStripPayload(items=items), _locked_empty_availability(env)

    funnel_src = list(env.data.get("funnel") or [])
    stages = [
        FunnelStageOut(
            label=str(f.get("label") or ""),
            value=f.get("value"),
            pending=bool(f.get("pending") or f.get("value") is None),
        )
        for f in funnel_src
    ]
    return (
        {"stages": [{"label": s.label, "value": s.value} for s in stages]},
        FunnelComparePayload(unit="qty", stages=stages),
        _locked_empty_availability(env),
    )


_MOVE_KIND_LABELS_ZH: dict[str, str] = {
    "delivery": "发货出库",
    "return": "退货入库",
    "sale_out": "销售出库",
    "return_in": "退货入仓",
    "transfer": "仓间调拨",
    "adjust": "盘点调整",
    "purchase_in": "采购入库",
}


def _proj_fulfillment_inventory_moves(
    env: TabEnvelope,
    _viewer: ViewerContext,
    wtype: WidgetType,
    params: BaseModel,
) -> tuple[dict[str, Any], WidgetPayload, AvailabilityBlock]:
    assert isinstance(params, LimitParams)
    blocks = env.data.get("blocks") or {}
    if env.availability.status == "locked" or not blocks.get("moves_ready"):
        avail = AvailabilityBlock(
            status="locked",
            missing_tables=["std_inventory_moves"],
            unlock_hint="导入库存移动表或盈亏汇总表后解锁盘盈盘亏与库存调整明细",
        )
        return (
            {"moves_ready": False},
            LockedWidgetPayload(reason="暂未接入库存盈亏或移动流水", unlock_hint=avail.unlock_hint),
            avail,
        )
    kpi = env.data.get("kpi") or {}
    moves = list(env.data.get("inventory_moves") or [])
    total_cnt = int(kpi.get("inventory_moves_count") or len(moves))
    gain_cnt = int(kpi.get("adjust_gain_count") or 0)
    loss_cnt = int(kpi.get("adjust_loss_count") or 0)
    ready_avail = AvailabilityBlock(status="ready")

    if wtype == "kpi_strip":
        ord_qty = kpi.get("ordered_base_qty")
        raw_proj = {
            "ordered_base_qty": ord_qty,
            "inventory_moves_count": total_cnt,
            "adjust_gain_count": gain_cnt,
            "adjust_loss_count": loss_cnt,
        }
        items = [
            KpiItemOut(
                key="inventory_moves_count",
                label="库存盈亏与移动流水",
                value=total_cnt,
                unit="count",
                sub=f"盘盈 {gain_cnt} 笔 · 盘亏 {loss_cnt} 笔"
                if (gain_cnt or loss_cnt)
                else "库存移动记录笔数",
            ),
            KpiItemOut(
                key="adjust_gain_count",
                label="盘盈入仓笔数",
                value=gain_cnt,
                unit="count",
                tone="pos",
            ),
            KpiItemOut(
                key="adjust_loss_count",
                label="盘亏出仓笔数",
                value=loss_cnt,
                unit="count",
                tone="warn" if loss_cnt > 0 else "neutral",
            ),
        ]
        if ord_qty is not None:
            items.append(
                KpiItemOut(
                    key="ordered_base_qty",
                    label="期间订货基础量",
                    value=ord_qty,
                    unit="qty",
                    sub="销售订单汇总基础量",
                )
            )
        return raw_proj, KpiStripPayload(items=items), ready_avail

    rows_raw = []
    for m in moves[: params.limit]:
        mk = str(m.get("move_kind") or "")
        to_wh = m.get("to_warehouse")
        from_wh = m.get("from_warehouse")
        kind_lbl = (
            ("盘盈入仓" if to_wh else "盘亏出仓")
            if mk == "adjust"
            else _MOVE_KIND_LABELS_ZH.get(mk, mk)
        )
        rows_raw.append(
            {
                "business_date": str(m.get("business_date") or ""),
                "move_label": kind_lbl,
                "product_display": _display_product(m),
                "from_warehouse": str(from_wh or "—"),
                "to_warehouse": str(to_wh or "—"),
                "base_qty": float(m.get("base_qty") or 0),
            }
        )
    cols = [
        TableColumnOut(key="business_date", label="日期", unit="text", align="center"),
        TableColumnOut(key="move_label", label="类型", unit="text", align="center"),
        TableColumnOut(key="product_display", label="商品名称", unit="text"),
        TableColumnOut(key="from_warehouse", label="出仓", unit="text", align="center"),
        TableColumnOut(key="to_warehouse", label="入仓", unit="text", align="center"),
        TableColumnOut(key="base_qty", label="基础量", unit="qty", align="right"),
    ]
    return (
        {"rows": rows_raw, "inventory_moves_count": total_cnt},
        DataTablePayload(columns=cols, rows=rows_raw, total_count=total_cnt),
        ready_avail,
    )


def _proj_expenses_fee_and_bank_summary(
    env: TabEnvelope,
    _viewer: ViewerContext,
    wtype: WidgetType,
    _params: BaseModel,
) -> tuple[dict[str, Any], WidgetPayload, AvailabilityBlock]:
    blocks = env.data.get("blocks") or {}
    if env.availability.status == "locked" or not blocks.get("fees_ready"):
        avail = AvailabilityBlock(
            status="locked",
            missing_tables=["std_fee_items"],
            unlock_hint="导入费用单汇总表或费用明细表后解锁费用与银行入账回单总览",
        )
        return (
            {"fees_ready": False},
            LockedWidgetPayload(reason="暂未接入费用明细单", unlock_hint=avail.unlock_hint),
            avail,
        )
    kpi = env.data.get("kpi") or {}
    ready_avail = AvailabilityBlock(status="ready")
    total_fee = kpi.get("total_fee_cents")
    unalloc_fee = kpi.get("unallocated_fee_cents")
    net_sales = kpi.get("net_sales_cents")
    br_cnt = kpi.get("bank_receipts_count")
    br_total = kpi.get("bank_receipts_total_cents")

    if wtype == "kpi_strip":
        raw_proj = {
            "total_fee_cents": total_fee,
            "unallocated_fee_cents": unalloc_fee,
            "net_sales_cents": net_sales,
            "bank_receipts_total_cents": br_total,
            "bank_receipts_count": br_cnt,
        }
        fee_rate = kpi.get("fee_rate_pct")
        items = [
            KpiItemOut(
                key="total_fee_cents",
                label="已确认费用总额",
                value=total_fee,
                unit="cents",
                sub=f"占净销售 {float(fee_rate):.2f}%"
                if fee_rate is not None
                else "ERP 已登记费用合计",
                pending=total_fee is None,
            ),
            KpiItemOut(
                key="unallocated_fee_cents",
                label="未分配公司级费用",
                value=unalloc_fee,
                unit="cents",
                sub="按原表单列，不强行均摊",
                pending=unalloc_fee is None,
            ),
        ]
        if net_sales is not None:
            items.append(
                KpiItemOut(
                    key="net_sales_cents",
                    label="期间净销售额",
                    value=net_sales,
                    unit="cents",
                    sub="费用占比基准",
                )
            )
        if blocks.get("receipts_ready") and br_total is not None:
            items.append(
                KpiItemOut(
                    key="bank_receipts_total_cents",
                    label="银行账户入账回单",
                    value=br_total,
                    unit="cents",
                    sub=f"期间银行入账 {int(br_cnt or 0)} 笔",
                    tone="pos",
                )
            )
        return raw_proj, KpiStripPayload(items=items), ready_avail

    if wtype == "donut":
        mix = list(env.data.get("fee_mix") or [])
        slices = [
            DonutSliceOut(label=str(m.get("label") or "未分类"), value=int(m.get("value") or 0))
            for m in mix
        ]
        return (
            {"slices": [{"label": s.label, "value": s.value} for s in slices]},
            DonutPayload(unit="cents", center_label="费用合计", slices=slices),
            ready_avail,
        )

    unalloc_rows = [
        {
            "doc_no": str(u.get("doc_no") or ""),
            "business_date": str(u.get("business_date") or ""),
            "charge_type": str(u.get("charge_type") or ""),
            "amount_cents": int(u.get("amount_cents") or 0),
        }
        for u in (env.data.get("unallocated_fees") or [])
    ]
    cols = [
        TableColumnOut(key="doc_no", label="费用单号", unit="text"),
        TableColumnOut(key="business_date", label="日期", unit="text", align="center"),
        TableColumnOut(key="charge_type", label="费用类型", unit="text"),
        TableColumnOut(key="amount_cents", label="金额", unit="cents", align="right"),
    ]
    return (
        {"rows": unalloc_rows},
        DataTablePayload(
            columns=cols,
            rows=unalloc_rows,
            total_count=len(unalloc_rows),
            empty_text="暂无期间公司级费用明细",
        ),
        ready_avail,
    )


# ── 注册表（17 个 100% 现成代码支撑的确定性投影数据集）──

_SPECS: tuple[DatasetSpec, ...] = (
    DatasetSpec(
        dataset_id="sales.kpi_summary",
        title="经营核心指标卡（净销/订单/活跃店/铺货率）",
        description="展示期间净销售额、有效单数、活跃终端数、铺货率与动销商品数（不含成本与毛利）",
        category_group="销售总览",
        source_tab="overview",
        fact_domain="sales_and_returns",
        stage="L1",
        required_tables=("std_customers", "std_sales_orders", "std_sales_order_lines"),
        scope_semantics=ScopeSemantics.VIEWER_SCOPED,
        fields=(
            FieldSpec("net_sales_cents", "期间净销售额", Sensitivity.PUBLIC, "cents"),
            FieldSpec("valid_order_count", "有效订单数", Sensitivity.PUBLIC, "count"),
            FieldSpec("active_store_count", "活跃下单门店", Sensitivity.PUBLIC, "count"),
            FieldSpec("distribution_rate_pct", "终端铺货率", Sensitivity.PUBLIC, "pct"),
            FieldSpec("active_sku_count", "动销商品数", Sensitivity.PUBLIC, "count"),
        ),
        param_schema=EmptyParams,
        supported_widgets=frozenset({"kpi_strip"}),
        default_widget="kpi_strip",
        projector=_proj_sales_kpi_summary,
    ),
    DatasetSpec(
        dataset_id="sales.route_distribution",
        title="区域/片区销售分布（无维度时自动按头部门店）",
        description="按已绑定片区维度或销售单区域字段统计净销售额排行与占比",
        category_group="销售总览",
        source_tab="overview",
        fact_domain="sales_and_returns",
        stage="L1",
        required_tables=("std_customers", "std_sales_orders", "std_sales_order_lines"),
        scope_semantics=ScopeSemantics.VIEWER_SCOPED,
        fields=(
            FieldSpec("name", "区域/门店", Sensitivity.PUBLIC, "text"),
            FieldSpec("net_sales_cents", "净销售额", Sensitivity.PUBLIC, "cents"),
            FieldSpec("order_count", "订单数", Sensitivity.PUBLIC, "count"),
        ),
        param_schema=LimitParams,
        supported_widgets=frozenset({"hbar", "donut", "data_table"}),
        default_widget="hbar",
        projector=_proj_sales_route_distribution,
    ),
    DatasetSpec(
        dataset_id="sales.daily_trend",
        title="每日销售额与有效单数走势",
        description="按业务日展示净销售额（缺退货覆盖时自动标注退前额）与有效订单趋势",
        category_group="销售总览",
        source_tab="operations",
        fact_domain="sales_and_returns",
        stage="L1",
        required_tables=("std_customers", "std_sales_orders", "std_sales_order_lines"),
        scope_semantics=ScopeSemantics.VIEWER_SCOPED,
        fields=(
            FieldSpec("date", "业务日期", Sensitivity.PUBLIC, "text"),
            FieldSpec("net_sales_cents", "净销售额", Sensitivity.PUBLIC, "cents"),
            FieldSpec("order_count", "订单数", Sensitivity.PUBLIC, "count"),
            FieldSpec("store_count", "下单门店", Sensitivity.PUBLIC, "count"),
        ),
        param_schema=LimitParams,
        supported_widgets=frozenset({"bar_line", "data_table"}),
        default_widget="bar_line",
        projector=_proj_sales_daily_trend,
    ),
    DatasetSpec(
        dataset_id="stores.lifecycle_summary",
        title="终端门店生命周期分布（活跃/新开/沉默/流失）",
        description="严格剔除二批/总部/散客池，仅统计终端零售小店活跃与预警构成",
        category_group="门店运营",
        source_tab="operations",
        fact_domain="sales_orders",
        stage="L1",
        required_tables=("std_customers", "std_sales_orders", "std_sales_order_lines"),
        scope_semantics=ScopeSemantics.VIEWER_SCOPED,
        fields=(
            FieldSpec("total_terminals", "终端门店总数", Sensitivity.PUBLIC, "count"),
            FieldSpec("active", "活跃门店", Sensitivity.PUBLIC, "count"),
            FieldSpec("new", "新开门店", Sensitivity.PUBLIC, "count"),
            FieldSpec("silent", "沉默预警店", Sensitivity.PUBLIC, "count"),
            FieldSpec("churn_risk", "流失预警店", Sensitivity.PUBLIC, "count"),
        ),
        param_schema=EmptyParams,
        supported_widgets=frozenset({"kpi_strip", "donut"}),
        default_widget="donut",
        projector=_proj_stores_lifecycle,
    ),
    DatasetSpec(
        dataset_id="stores.quadrant",
        title="终端门店四象限（净销售 × 下单频次）",
        description="按全量有单终端计算中位线，将核心高频、高潜培育、低频大单、待激活门店直观分层",
        category_group="门店运营",
        source_tab="operations",
        fact_domain="sales_and_returns",
        stage="L1",
        required_tables=("std_customers", "std_sales_orders", "std_sales_order_lines"),
        scope_semantics=ScopeSemantics.VIEWER_SCOPED,
        fields=(
            FieldSpec("store_name", "终端门店", Sensitivity.PUBLIC, "text"),
            FieldSpec("net_sales_cents", "净销售额", Sensitivity.PUBLIC, "cents"),
            FieldSpec("order_count", "下单次数", Sensitivity.PUBLIC, "count"),
            FieldSpec("active_skus", "动销品数", Sensitivity.PUBLIC, "count"),
            FieldSpec("quadrant", "象限分层", Sensitivity.PUBLIC, "text"),
        ),
        param_schema=LimitParams,
        supported_widgets=frozenset({"scatter_quadrant", "data_table"}),
        default_widget="scatter_quadrant",
        projector=_proj_stores_quadrant,
    ),
    DatasetSpec(
        dataset_id="stores.warning_list",
        title="沉默与流失预警门店清单（可点原单穿透）",
        description="列出超期未下单的沉默与流失风险门店，支持点击最近原单号穿透核对",
        category_group="门店运营",
        source_tab="operations",
        fact_domain="sales_orders",
        stage="L1",
        required_tables=("std_customers", "std_sales_orders", "std_sales_order_lines"),
        scope_semantics=ScopeSemantics.VIEWER_SCOPED,
        fields=(
            FieldSpec("customer_name", "门店名称", Sensitivity.PUBLIC, "text"),
            FieldSpec("dim_node_name", "片区/线路", Sensitivity.PUBLIC, "text"),
            FieldSpec("status_label", "预警状态", Sensitivity.PUBLIC, "text"),
            FieldSpec("last_order_date", "最近下单日", Sensitivity.PUBLIC, "text"),
            FieldSpec("days_since_last", "未订天数", Sensitivity.PUBLIC, "days"),
            FieldSpec("last_doc_no", "最近原单", Sensitivity.PUBLIC, "text", is_drill_ref=True),
        ),
        param_schema=TopStoreLimitParams,
        supported_widgets=frozenset({"data_table"}),
        default_widget="data_table",
        projector=_proj_stores_warning_list,
    ),
    DatasetSpec(
        dataset_id="stores.daily_heatmap",
        title="近 14 日线路/头部门店日销热力图",
        description="直观定位哪些线路或大店近期出现连续断单波动",
        category_group="门店运营",
        source_tab="operations",
        fact_domain="sales_and_returns",
        stage="L1",
        required_tables=("std_customers", "std_sales_orders", "std_sales_order_lines"),
        scope_semantics=ScopeSemantics.VIEWER_SCOPED,
        fields=(
            FieldSpec("name", "线路/门店", Sensitivity.PUBLIC, "text"),
            FieldSpec("values_cents", "每日净销", Sensitivity.PUBLIC, "cents"),
        ),
        param_schema=LimitParams,
        supported_widgets=frozenset({"heatmap"}),
        default_widget="heatmap",
        projector=_proj_stores_daily_heatmap,
    ),
    DatasetSpec(
        dataset_id="stores.reorder_overdue",
        title="门店 × 商品复购超期未订预警表",
        description="按单店单品历史下单间隔中位数监测超期未订，样本不足强制降级不瞎猜",
        category_group="门店运营",
        source_tab="operations",
        fact_domain="sales_orders",
        stage="L1",
        required_tables=("std_customers", "std_sales_orders", "std_sales_order_lines"),
        scope_semantics=ScopeSemantics.VIEWER_SCOPED,
        fields=(
            FieldSpec("customer_name", "终端门店", Sensitivity.PUBLIC, "text"),
            FieldSpec("product_display", "商品名称", Sensitivity.PUBLIC, "text"),
            FieldSpec("status_label", "复购状态", Sensitivity.PUBLIC, "text"),
            FieldSpec("order_count", "历史单数", Sensitivity.PUBLIC, "count"),
            FieldSpec("median_cycle_days", "中位周期", Sensitivity.PUBLIC, "days"),
            FieldSpec("days_since_last", "距上次下单", Sensitivity.PUBLIC, "days"),
        ),
        param_schema=TopStoreLimitParams,
        supported_widgets=frozenset({"data_table"}),
        default_widget="data_table",
        projector=_proj_stores_reorder_overdue,
    ),
    DatasetSpec(
        dataset_id="products.pareto_abc",
        title="热销商品帕累托 ABC 贡献排行（品名优先）",
        description="按商品中文名称展示热销大单品销售额、累计占比与 ABC 分级",
        category_group="商品动销",
        source_tab="products",
        fact_domain="sales_and_returns",
        stage="L1",
        required_tables=("std_products", "std_sales_orders", "std_sales_order_lines"),
        scope_semantics=ScopeSemantics.VIEWER_SCOPED,
        fields=(
            FieldSpec("product_display", "商品名称", Sensitivity.PUBLIC, "text"),
            FieldSpec("abc_class", "ABC分级", Sensitivity.PUBLIC, "text"),
            FieldSpec("net_sales_cents", "净销售额", Sensitivity.PUBLIC, "cents"),
            FieldSpec("share_pct", "销售占比", Sensitivity.PUBLIC, "pct"),
            FieldSpec("cum_share_pct", "累计占比", Sensitivity.PUBLIC, "pct"),
            FieldSpec("ordered_terminals", "有单门店", Sensitivity.PUBLIC, "count"),
        ),
        param_schema=ParetoLimitParams,
        supported_widgets=frozenset({"pareto", "hbar", "data_table"}),
        default_widget="pareto",
        projector=_proj_products_pareto_abc,
    ),
    DatasetSpec(
        dataset_id="products.quadrant_matrix",
        title="商品矩阵（销售占比 × 终端铺货率）",
        description="剔除 0 动销噪音，区分核心主力品、高铺低占品、集中高单品与长尾品",
        category_group="商品动销",
        source_tab="products",
        fact_domain="sales_and_returns",
        stage="L1",
        required_tables=(
            "std_products",
            "std_customers",
            "std_sales_orders",
            "std_sales_order_lines",
        ),
        scope_semantics=ScopeSemantics.VIEWER_SCOPED,
        fields=(
            FieldSpec("product_display", "商品名称", Sensitivity.PUBLIC, "text"),
            FieldSpec("quadrant", "商品分层", Sensitivity.PUBLIC, "text"),
            FieldSpec("share_pct", "销售占比", Sensitivity.PUBLIC, "pct"),
            FieldSpec("distribution_pct", "终端铺货率", Sensitivity.PUBLIC, "pct"),
            FieldSpec("ordered_terminals", "有单门店", Sensitivity.PUBLIC, "count"),
        ),
        param_schema=LimitParams,
        supported_widgets=frozenset({"scatter_quadrant", "data_table"}),
        default_widget="scatter_quadrant",
        projector=_proj_products_quadrant_matrix,
    ),
    DatasetSpec(
        dataset_id="products.sku_heatmap",
        title="头部热销商品近期日动销热力图",
        description="按品名展示头部热销商品近 14 日动销节奏，快速识别突然断销品",
        category_group="商品动销",
        source_tab="products",
        fact_domain="sales_and_returns",
        stage="L1",
        required_tables=("std_products", "std_sales_orders", "std_sales_order_lines"),
        scope_semantics=ScopeSemantics.VIEWER_SCOPED,
        fields=(
            FieldSpec("name", "商品/线路", Sensitivity.PUBLIC, "text"),
            FieldSpec("values_cents", "动销金额", Sensitivity.PUBLIC, "cents"),
        ),
        param_schema=LimitParams,
        supported_widgets=frozenset({"heatmap"}),
        default_widget="heatmap",
        projector=_proj_products_sku_heatmap,
    ),
    DatasetSpec(
        dataset_id="team.order_taker_ranking",
        title="业务员片区与业绩排行",
        description="企业全团队业绩对比；已接管辖表按片区统计，未接管辖表时只读展示开单人产出",
        category_group="团队人效",
        source_tab="efficiency",
        fact_domain="sales_orders",
        stage="L1",
        required_tables=("std_customers", "std_sales_orders", "std_sales_order_lines"),
        scope_semantics=ScopeSemantics.TENANT_GLOBAL,
        fields=(
            FieldSpec("rep_user_id", "业务员/开单人", Sensitivity.STAFF, "text"),
            FieldSpec("sales_cents", "销售业绩", Sensitivity.STAFF, "cents"),
            FieldSpec("order_count", "有效单数", Sensitivity.STAFF, "count"),
            FieldSpec("ordered_terminals", "成交终端数", Sensitivity.STAFF, "count"),
        ),
        param_schema=LimitParams,
        supported_widgets=frozenset({"hbar", "data_table"}),
        default_widget="hbar",
        projector=_proj_team_order_taker_ranking,
    ),
    DatasetSpec(
        dataset_id="stock.health_alerts",
        title="库存周转、缺货与临期风险预警（纯数量无金额）",
        description="全公司仓品周转天数、缺货/积压/临期预警与各仓可售量，严禁对业务员展示以防周转失真",
        category_group="库存健康",
        source_tab="procurement",
        fact_domain="inventory_snapshots",
        stage="L1",
        required_tables=("std_products", "std_warehouses", "std_inventory_snapshots"),
        scope_semantics=ScopeSemantics.TENANT_GLOBAL,
        fields=(
            FieldSpec("warehouse_name", "仓库", Sensitivity.STAFF, "text"),
            FieldSpec("product_display", "商品名称", Sensitivity.STAFF, "text"),
            FieldSpec("available", "可售量", Sensitivity.STAFF, "qty"),
            FieldSpec("days_of_supply", "可售天数", Sensitivity.STAFF, "days"),
            FieldSpec("stock_status_label", "周转状态", Sensitivity.STAFF, "text"),
            FieldSpec("expiry_status_label", "效期状态", Sensitivity.STAFF, "text"),
        ),
        param_schema=StockFilterParams,
        supported_widgets=frozenset({"kpi_strip", "hbar", "data_table"}),
        default_widget="data_table",
        projector=_proj_stock_health_alerts,
    ),
    DatasetSpec(
        dataset_id="stock.valuation_summary",
        title="可售仓存估值与采购额（供应链/财务成本视角）",
        description="基于商品进价的仓存估值、缺进价品数与期间采购总额；仅限供应链、财务、老板可见",
        category_group="库存健康",
        source_tab="procurement",
        fact_domain="inventory_snapshots",
        stage="L2",
        required_tables=("std_products", "std_warehouses", "std_inventory_snapshots"),
        scope_semantics=ScopeSemantics.TENANT_GLOBAL,
        fields=(
            FieldSpec("inventory_value_cents", "可售仓存估值", Sensitivity.SCM_COST, "cents"),
            FieldSpec("missing_cost_skus", "缺进价在库品数", Sensitivity.SCM_COST, "count"),
            FieldSpec("total_po_amount_cents", "期间采购总额", Sensitivity.SCM_COST, "cents"),
            FieldSpec("stock_value_cents", "单品库存估值", Sensitivity.SCM_COST, "cents"),
        ),
        param_schema=LimitParams,
        supported_widgets=frozenset({"kpi_strip", "hbar"}),
        default_widget="kpi_strip",
        projector=_proj_stock_valuation_summary,
    ),
    DatasetSpec(
        dataset_id="finance.margin_waterfall",
        title="财务损益瀑布桥与毛利核心卡（毛销售→毛利一→毛利二）",
        description="含毛利一、毛利率、净额毛利二与缺成本收入剔除披露；仅限老板、财务、管理员可见",
        category_group="财务毛利与应收",
        source_tab="finance",
        fact_domain="sales_and_ledger",
        stage="L3",
        required_tables=("std_sales_orders", "std_sales_order_lines"),
        scope_semantics=ScopeSemantics.TENANT_GLOBAL,
        fields=(
            FieldSpec("net_sales_cents", "财务净销售额", Sensitivity.FIN_COST, "cents"),
            FieldSpec("gross_profit_one_cents", "毛利一", Sensitivity.FIN_COST, "cents"),
            FieldSpec("gross_margin_one_pct", "毛利率一", Sensitivity.FIN_COST, "pct"),
            FieldSpec("gross_profit_two_cents", "净额毛利二", Sensitivity.FIN_COST, "cents"),
            FieldSpec("ar_balance_cents", "客户应收余额", Sensitivity.FIN_COST, "cents"),
        ),
        param_schema=EmptyParams,
        supported_widgets=frozenset({"waterfall", "kpi_strip"}),
        default_widget="waterfall",
        projector=_proj_finance_margin_waterfall,
    ),
    DatasetSpec(
        dataset_id="finance.ar_top_balances",
        title="客户应收账款余额 Top 20 排行",
        description="按最新应收快照展示高余额客户排行（不虚标账龄分段）；仅限老板、财务、管理员可见",
        category_group="财务毛利与应收",
        source_tab="finance",
        fact_domain="ar_snapshots",
        stage="L3",
        required_tables=("std_ar_snapshots", "std_customers"),
        scope_semantics=ScopeSemantics.TENANT_GLOBAL,
        fields=(
            FieldSpec("customer_name", "客户名称", Sensitivity.FIN_COST, "text"),
            FieldSpec("snapshot_date", "快照日期", Sensitivity.FIN_COST, "text"),
            FieldSpec("balance_cents", "应收余额", Sensitivity.FIN_COST, "cents"),
        ),
        param_schema=LimitParams,
        supported_widgets=frozenset({"hbar", "data_table"}),
        default_widget="hbar",
        projector=_proj_finance_ar_top_balances,
    ),
    DatasetSpec(
        dataset_id="fulfillment.inventory_moves",
        title="库存盈亏与移动流水（盘盈/盘亏明细）",
        description="展示已核对的盘盈入仓、盘亏出仓及库存调整明细，按商品中文品名展示",
        category_group="仓配履约",
        source_tab="fulfillment",
        fact_domain="inventory_moves",
        stage="L2",
        required_tables=("std_inventory_moves",),
        scope_semantics=ScopeSemantics.TENANT_GLOBAL,
        fields=(
            FieldSpec("business_date", "日期", Sensitivity.STAFF, "text"),
            FieldSpec("move_label", "调整类型", Sensitivity.STAFF, "text"),
            FieldSpec("product_display", "商品名称", Sensitivity.STAFF, "text"),
            FieldSpec("from_warehouse", "出仓", Sensitivity.STAFF, "text"),
            FieldSpec("to_warehouse", "入仓", Sensitivity.STAFF, "text"),
            FieldSpec("base_qty", "基础量", Sensitivity.STAFF, "qty"),
        ),
        param_schema=LimitParams,
        supported_widgets=frozenset({"kpi_strip", "data_table"}),
        default_widget="data_table",
        projector=_proj_fulfillment_inventory_moves,
    ),
    DatasetSpec(
        dataset_id="expenses.fee_and_bank_summary",
        title="ERP 费用与银行入账回单总览",
        description=(
            "展示 ERP 已登记费用总额、未分配公司级费用及银行账户入账回单；"
            "仅限老板、财务、管理员可见"
        ),
        category_group="财务毛利与应收",
        source_tab="expenses-roi",
        fact_domain="fee_items",
        stage="L3",
        required_tables=("std_fee_items",),
        scope_semantics=ScopeSemantics.TENANT_GLOBAL,
        fields=(
            FieldSpec("total_fee_cents", "已确认费用总额", Sensitivity.FIN_COST, "cents"),
            FieldSpec("unallocated_fee_cents", "未分配公司级费用", Sensitivity.FIN_COST, "cents"),
            FieldSpec("net_sales_cents", "期间净销售额", Sensitivity.FIN_COST, "cents"),
            FieldSpec("bank_receipts_total_cents", "银行入账回单", Sensitivity.FIN_COST, "cents"),
        ),
        param_schema=EmptyParams,
        supported_widgets=frozenset({"kpi_strip", "donut", "data_table"}),
        default_widget="kpi_strip",
        projector=_proj_expenses_fee_and_bank_summary,
    ),
    DatasetSpec(
        dataset_id="fulfillment.gap_funnel",
        title="订 / 发 / 签 / 净发履约漏斗（L2 仓配）",
        description="按基础单位对比订货、实发、签收与净发货差异，缺出库表时明确标锁",
        category_group="仓配履约",
        source_tab="fulfillment",
        fact_domain="deliveries",
        stage="L2",
        required_tables=("std_deliveries",),
        scope_semantics=ScopeSemantics.TENANT_GLOBAL,
        fields=(
            FieldSpec("ordered_base_qty", "订货基础量", Sensitivity.STAFF, "qty"),
            FieldSpec("shipped_base_qty", "实发基础量", Sensitivity.STAFF, "qty"),
            FieldSpec("signed_base_qty", "签收基础量", Sensitivity.STAFF, "qty"),
            FieldSpec("shortage_base_qty", "短缺差异量", Sensitivity.STAFF, "qty"),
            FieldSpec("fulfill_rate_pct", "订单履约率", Sensitivity.STAFF, "pct"),
        ),
        param_schema=EmptyParams,
        supported_widgets=frozenset({"funnel_compare", "kpi_strip"}),
        default_widget="funnel_compare",
        projector=_proj_fulfillment_gap_funnel,
    ),
)

DATASET_CATALOG: dict[str, DatasetSpec] = {spec.dataset_id: spec for spec in _SPECS}


def get_dataset(dataset_id: str) -> DatasetSpec | None:
    return DATASET_CATALOG.get(dataset_id)


def list_datasets_for_role(role: str) -> list[DatasetSpec]:
    """按访问者岗位过滤允许使用的数据集目录（积木面板与 AI 编排共享此入口）。"""
    return [spec for spec in _SPECS if spec.role_permitted(role)]


def project_dataset(
    cache: EnvelopeCache,
    spec: DatasetSpec,
    widget_type: WidgetType,
    raw_params: dict[str, Any],
) -> tuple[TabEnvelope, dict[str, Any], WidgetPayload, AvailabilityBlock]:
    """执行确定性投影并在返回前对投影前原始结构执行纵深防御扫雷。"""
    viewer = cache.viewer
    if not spec.role_permitted(viewer.role):
        raise PermissionError(f"当前岗位（{viewer.role}）无权读取数据集 {spec.dataset_id}")
    if widget_type not in spec.supported_widgets:
        raise ValueError(f"数据集 {spec.dataset_id} 不支持组件类型 {widget_type}")
    validated_params = spec.param_schema.model_validate(raw_params or {})
    source_env = cache.get(spec.source_tab)
    projected_raw, payload, avail = spec.projector(
        source_env, viewer, widget_type, validated_params
    )

    # 纵深防御：对带语义键的投影中间字典按访问者岗位扫雷，任何命中立即 fail-closed 拦截
    leaked = contains_sensitive_keys(projected_raw, viewer.role)
    if leaked:
        leaked_s = ", ".join(sorted(set(leaked)))
        raise PermissionError(
            f"安全拦截：数据集 {spec.dataset_id} 投影载荷对岗位 {viewer.role}"
            f" 触发敏感键保护 ({leaked_s})"
        )
    return source_env, projected_raw, payload, avail
