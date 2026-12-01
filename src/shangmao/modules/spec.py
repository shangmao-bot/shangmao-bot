"""声明式自定义模块强类型 Schema 与双端载荷契约（WO-45 / WO-46）。

硬约束：
- 全模型强制 ConfigDict(extra="forbid")，禁止未知字段与自由脚本注入；
- visibility_scope 与 allowed_roles 不存放在 ModuleSpec 内，杜绝双真源，
  一律由数据库主表列 + 编译器计算结果作为唯一真相源；
- WidgetPayload 按 widget_type 强类型区分并显式携带 unit，消除前端猜测。
"""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from shangmao.api.cockpit_schemas import (
    AvailabilityBlock,
    CockpitMeta,
    DisclosureOut,
)
from shangmao.api.cockpit_schemas import (
    ModuleCapabilities as ModuleCapabilities,
)
from shangmao.api.cockpit_schemas import (
    ModuleDescriptor as ModuleDescriptor,
)

WidgetType = Literal[
    "kpi_strip",
    "hbar",
    "bar_line",
    "scatter_quadrant",
    "pareto",
    "heatmap",
    "donut",
    "waterfall",
    "funnel_compare",
    "data_table",
]

ModuleIcon = Literal[
    "layers",
    "activity",
    "trending-up",
    "store",
    "package",
    "users",
    "warehouse",
    "truck",
    "wallet",
    "alert-triangle",
    "bar-chart",
    "pie-chart",
]

MenuGroup = Literal["custom", "boss_topic", "ops_board", "finance_board"]
VisibilityScope = Literal["private_owner", "role_shared"]
ModuleStatus = Literal["draft", "published", "archived"]
FilterKey = Literal["period", "dim", "warehouse", "category", "sku"]
PayloadUnit = Literal["cents", "count", "pct", "days", "qty", "text"]

MAX_SECTIONS_PER_MODULE = 6
MAX_WIDGETS_PER_MODULE = 8
MAX_MODULES_PER_TENANT = 30
MAX_PINNED_MODULES = 2
MAX_ROWS_PER_WIDGET = 200

_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,47}$")
_SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{2,47}$")
_UNSAFE_TEXT_RE = re.compile(r"[<>`\x00]|javascript:|data:text/html|on[a-z]+\s*=", re.IGNORECASE)

RESERVED_SLUGS: frozenset[str] = frozenset(
    {
        "overview",
        "weekly",
        "operations",
        "products",
        "efficiency",
        "data-ontology",
        "finance",
        "procurement",
        "fulfillment",
        "expenses-roi",
        "bootstrap",
        "catalog",
        "preview",
        "reorder",
        "attribution",
        "detail-link",
        "ontology",
        "modules",
        "admin",
        "new",
        "draft",
    }
)


def _check_safe_text(value: str, field_label: str) -> str:
    cleaned = value.strip()
    if _UNSAFE_TEXT_RE.search(cleaned):
        raise ValueError(f"{field_label}包含禁止的脚本或 HTML 字符")
    return cleaned


class WidgetLayout(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pc_cols: Literal[6, 12] = 12
    mobile_priority: int = Field(default=3, ge=1, le=5)
    mobile_default_rows: int = Field(default=8, ge=3, le=50)


class WidgetSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=2, max_length=48)
    widget_type: WidgetType
    title: str = Field(min_length=1, max_length=60)
    dataset_id: str = Field(min_length=3, max_length=80)
    params: dict[str, Any] = Field(default_factory=dict)
    layout: WidgetLayout = Field(default_factory=WidgetLayout)

    @field_validator("id")
    @classmethod
    def _val_id(cls, v: str) -> str:
        if not _ID_RE.fullmatch(v):
            raise ValueError(f"非法组件 ID：{v!r}（仅允许小写字母开头、数字/下划线/短横线）")
        return v

    @field_validator("title")
    @classmethod
    def _val_title(cls, v: str) -> str:
        out = _check_safe_text(v, "组件标题")
        if not out:
            raise ValueError("组件标题不能为空")
        return out


class SectionSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=2, max_length=48)
    title: str = Field(min_length=1, max_length=60)
    widgets: list[WidgetSpec] = Field(min_length=1, max_length=MAX_WIDGETS_PER_MODULE)

    @field_validator("id")
    @classmethod
    def _val_id(cls, v: str) -> str:
        if not _ID_RE.fullmatch(v):
            raise ValueError(f"非法分区 ID：{v!r}")
        return v

    @field_validator("title")
    @classmethod
    def _val_title(cls, v: str) -> str:
        out = _check_safe_text(v, "分区标题")
        if not out:
            raise ValueError("分区标题不能为空")
        return out


def _default_enabled_filters() -> list[FilterKey]:
    return ["period", "dim", "category"]


class FilterConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preset: Literal["default", "7d", "30d"] = "default"
    enabled: list[FilterKey] = Field(default_factory=_default_enabled_filters)

    @field_validator("enabled")
    @classmethod
    def _dedup_enabled(cls, v: list[FilterKey]) -> list[FilterKey]:
        seen: set[str] = set()
        out: list[FilterKey] = []
        for item in v:
            if item not in seen:
                seen.add(item)
                out.append(item)
        return out


class ModuleSpec(BaseModel):
    """声明式自定义模块规范（不含可见性双真源）。"""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0"] = "1.0"
    title: str = Field(min_length=1, max_length=60)
    subtitle: str = Field(default="", max_length=140)
    icon: ModuleIcon = "layers"
    menu_group: MenuGroup = "custom"
    pinned: bool = False
    default_filters: FilterConfig = Field(default_factory=FilterConfig)
    sections: list[SectionSpec] = Field(min_length=1, max_length=MAX_SECTIONS_PER_MODULE)

    @field_validator("title")
    @classmethod
    def _val_title(cls, v: str) -> str:
        out = _check_safe_text(v, "模块标题")
        if not out:
            raise ValueError("模块标题不能为空")
        return out

    @field_validator("subtitle")
    @classmethod
    def _val_subtitle(cls, v: str) -> str:
        return _check_safe_text(v, "模块副标题")

    @model_validator(mode="after")
    def _val_uniqueness_and_budget(self) -> ModuleSpec:
        sec_ids: set[str] = set()
        wid_ids: set[str] = set()
        total_widgets = 0
        for sec in self.sections:
            if sec.id in sec_ids:
                raise ValueError(f"重复的分区 ID：{sec.id}")
            sec_ids.add(sec.id)
            for w in sec.widgets:
                if w.id in wid_ids:
                    raise ValueError(f"重复的组件 ID：{w.id}")
                wid_ids.add(w.id)
                total_widgets += 1
        if total_widgets > MAX_WIDGETS_PER_MODULE:
            raise ValueError(
                f"单模块最多包含 {MAX_WIDGETS_PER_MODULE} 个组件，当前提交了 {total_widgets} 个"
            )
        return self

    def all_widgets(self) -> list[tuple[SectionSpec, WidgetSpec]]:
        out: list[tuple[SectionSpec, WidgetSpec]] = []
        for sec in self.sections:
            for w in sec.widgets:
                out.append((sec, w))
        return out


# ── 强类型服务端 WidgetPayload 联合体（前端按 kind + unit 分发，零猜测）──


class KpiItemOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str
    label: str
    value: int | float | str | None = None
    unit: PayloadUnit = "count"
    sub: str = ""
    tone: Literal["neutral", "pos", "warn", "neg"] = "neutral"
    pending: bool = False


class KpiStripPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["kpi_strip"] = "kpi_strip"
    items: list[KpiItemOut] = Field(default_factory=list)


class HBarRowOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str
    value: int | float | None = None
    sub_label: str = ""
    pending: bool = False


class HBarPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["hbar"] = "hbar"
    unit: PayloadUnit = "cents"
    rows: list[HBarRowOut] = Field(default_factory=list)
    empty_text: str = "当前筛选下暂无数据"


class BarLinePointOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str
    bar_value: int | float | None = None
    line_value: int | float | None = None


class BarLinePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["bar_line"] = "bar_line"
    bar_label: str = "销售额"
    line_label: str = "有效单数"
    bar_unit: PayloadUnit = "cents"
    line_unit: PayloadUnit = "count"
    points: list[BarLinePointOut] = Field(default_factory=list)
    empty_text: str = "当前筛选下暂无趋势数据"


class QuadrantPointOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    sub_label: str = ""
    x: float
    y: float
    size: float = 1.0
    quadrant: str = ""


class ScatterQuadrantPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["scatter_quadrant"] = "scatter_quadrant"
    x_label: str
    y_label: str
    x_unit: PayloadUnit = "cents"
    y_unit: PayloadUnit = "count"
    x_median: float | None = None
    y_median: float | None = None
    quadrant_labels: list[str] = Field(default_factory=list)
    items: list[QuadrantPointOut] = Field(default_factory=list)
    summary_note: str = ""


class ParetoRowOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str
    sub_label: str = ""
    value: int | float | None = None
    cum_pct: float | None = None
    abc_class: str = ""


class ParetoPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["pareto"] = "pareto"
    unit: PayloadUnit = "cents"
    rows: list[ParetoRowOut] = Field(default_factory=list)
    empty_text: str = "当前筛选下暂无帕累托数据"


class HeatmapRowOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    values: list[int | float | None] = Field(default_factory=list)


class HeatmapPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["heatmap"] = "heatmap"
    unit: PayloadUnit = "cents"
    cols: list[str] = Field(default_factory=list)
    col_labels: list[str] = Field(default_factory=list)
    rows: list[HeatmapRowOut] = Field(default_factory=list)
    empty_text: str = "当前筛选下暂无热力图数据"


class DonutSliceOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str
    value: int | float
    color: str = ""


class DonutPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["donut"] = "donut"
    unit: PayloadUnit = "count"
    center_label: str = ""
    slices: list[DonutSliceOut] = Field(default_factory=list)


class WaterfallStepOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str
    value: int | float | None = None
    kind: Literal["total", "delta", "pending"] = "total"


class WaterfallPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["waterfall"] = "waterfall"
    unit: PayloadUnit = "cents"
    steps: list[WaterfallStepOut] = Field(default_factory=list)


class FunnelStageOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str
    value: int | float | None = None
    pending: bool = False


class FunnelComparePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["funnel_compare"] = "funnel_compare"
    unit: PayloadUnit = "qty"
    stages: list[FunnelStageOut] = Field(default_factory=list)


class TableColumnOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str
    label: str
    unit: PayloadUnit = "text"
    align: Literal["left", "right", "center"] = "left"
    is_drill_ref: bool = False


class DataTablePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["data_table"] = "data_table"
    columns: list[TableColumnOut] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    total_count: int = 0
    empty_text: str = "当前筛选下暂无明细数据"


class LockedWidgetPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["locked"] = "locked"
    reason: str
    unlock_hint: str = ""


WidgetPayload = Annotated[
    KpiStripPayload
    | HBarPayload
    | BarLinePayload
    | ScatterQuadrantPayload
    | ParetoPayload
    | HeatmapPayload
    | DonutPayload
    | WaterfallPayload
    | FunnelComparePayload
    | DataTablePayload
    | LockedWidgetPayload,
    Field(discriminator="kind"),
]


class WidgetResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    widget_id: str
    section_id: str
    section_title: str
    widget_type: WidgetType
    dataset_id: str
    title: str
    layout: WidgetLayout
    availability: AvailabilityBlock
    disclosure: DisclosureOut
    scope_note: str = ""
    payload: WidgetPayload


class ModuleEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    module: ModuleDescriptor
    meta: CockpitMeta
    availability: AvailabilityBlock
    spec: ModuleSpec
    widgets: list[WidgetResult]
    role_diff_notes: list[str] = Field(default_factory=list)


class ModuleRevisionOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision_id: int
    spec_version: int
    action: str
    status: ModuleStatus
    visibility_scope: VisibilityScope
    allowed_roles: list[str]
    actor_user_id: str
    actor_role: str
    change_note: str = ""
    created_at: str = ""


def is_valid_slug(slug: str) -> bool:
    return bool(_SLUG_RE.fullmatch(slug)) and slug not in RESERVED_SLUGS
