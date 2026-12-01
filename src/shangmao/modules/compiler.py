"""6 道确定性编译门禁与运行时逐组件复核执行器（WO-45）。

闭环 09 号方案 V0.2：
- 门禁 1：强类型 Schema 与防注入校验（Pydantic extra="forbid" + 安全文本正则）
- 门禁 2：白名单数据集与纯投影参数校验
- 门禁 3：组件类型与数据集兼容性校验
- 门禁 4：逐字段四档敏感度交集推导 + 发起人权限校验 + 发布岗位子集校验 + 岗位差异静态说明
- 门禁 5：基于已登记表名的数据就绪度推导（缺表透明披露，绝不静默伪造）
- 门禁 6：容量上限与运行时逐 widget 二次复核（目录收紧后自动降为锁定卡片，永不漏数）
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError
from sqlalchemy.orm import Session

from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_queries import CockpitFilters, _disclosure_out, _meta, table_has_rows
from shangmao.api.cockpit_schemas import AvailabilityBlock, DisclosureOut
from shangmao.modules.catalog import DATASET_CATALOG, DatasetSpec, get_dataset, project_dataset
from shangmao.modules.envelope_cache import EnvelopeCache
from shangmao.modules.sensitivity import (
    KNOWN_ROLES,
    SENSITIVITY_LABELS,
    ScopeSemantics,
    Sensitivity,
)
from shangmao.modules.spec import (
    LockedWidgetPayload,
    ModuleDescriptor,
    ModuleEnvelope,
    ModuleSpec,
    VisibilityScope,
    WidgetResult,
    WidgetSpec,
)
from shangmao.ontology.concepts import _same_session_disclosure


@dataclass(frozen=True)
class CompileIssue:
    gate: str
    code: str
    message: str
    widget_id: str | None = None


class ModuleCompileError(ValueError):
    """编译门禁拒绝异常，携带精确门禁编号与可展示原因。"""

    def __init__(self, issues: list[CompileIssue]) -> None:
        self.issues = issues
        summary = "；".join(f"[{i.gate}/{i.code}] {i.message}" for i in issues)
        super().__init__(summary)


@dataclass(frozen=True)
class CompiledModulePlan:
    spec: ModuleSpec
    datasets_by_widget: dict[str, DatasetSpec]
    compiled_effective_roles: tuple[str, ...]
    resolved_allowed_roles: tuple[str, ...]
    required_sensitivities: frozenset[Sensitivity]
    role_diff_notes: list[str] = field(default_factory=list)
    missing_tables: list[str] = field(default_factory=list)
    readiness_warnings: list[str] = field(default_factory=list)


def _worst_status(statuses: list[str]) -> str:
    if any(s == "locked" for s in statuses):
        return "locked"
    if any(s == "partial" for s in statuses):
        return "partial"
    return "ready"


def compile_module_spec(
    raw_spec: ModuleSpec | dict[str, Any],
    *,
    actor_role: str,
    visibility_scope: VisibilityScope = "private_owner",
    requested_roles: list[str] | tuple[str, ...] | None = None,
    session: Session | None = None,
    viewer: ViewerContext | None = None,
) -> CompiledModulePlan:
    """执行全部 6 道确定性编译门禁；任何违规即抛 ModuleCompileError。"""
    issues: list[CompileIssue] = []

    # ── 门禁 1：强类型 Schema、枚举、防脚本注入、分区与组件上限 ──
    if isinstance(raw_spec, ModuleSpec):
        spec = raw_spec
    else:
        try:
            spec = ModuleSpec.model_validate(raw_spec)
        except ValidationError as exc:
            for err in exc.errors():
                loc = ".".join(str(x) for x in err.get("loc", ()))
                issues.append(
                    CompileIssue(
                        gate="G1",
                        code="INVALID_SCHEMA",
                        message=f"{loc or 'spec'} 校验失败：{err.get('msg', '格式非法')}",
                    )
                )
            raise ModuleCompileError(issues) from None

    # ── 门禁 2 + 门禁 3：白名单数据集、纯投影参数、组件兼容性 ──
    datasets_by_widget: dict[str, DatasetSpec] = {}
    all_sensitivities: set[Sensitivity] = set()
    effective_role_set: set[str] | None = None
    has_viewer_scoped = False
    has_tenant_global = False

    for _sec, widget in spec.all_widgets():
        ds = get_dataset(widget.dataset_id)
        if ds is None:
            issues.append(
                CompileIssue(
                    gate="G2",
                    code="UNKNOWN_DATASET",
                    message=f"未注册的数据集：{widget.dataset_id}",
                    widget_id=widget.id,
                )
            )
            continue

        try:
            ds.param_schema.model_validate(widget.params or {})
        except ValidationError as exc:
            for err in exc.errors():
                loc = ".".join(str(x) for x in err.get("loc", ()))
                issues.append(
                    CompileIssue(
                        gate="G2",
                        code="INVALID_PARAMS",
                        message=(
                            f"数据集 {ds.dataset_id} 参数 {loc or 'params'} 非法："
                            f"{err.get('msg', '不支持的参数')}"
                        ),
                        widget_id=widget.id,
                    )
                )
            continue

        if widget.widget_type not in ds.supported_widgets:
            allowed_w = "、".join(sorted(ds.supported_widgets))
            issues.append(
                CompileIssue(
                    gate="G3",
                    code="INCOMPATIBLE_WIDGET",
                    message=(
                        f"数据集 {ds.dataset_id} 不支持组件 {widget.widget_type}"
                        f"（仅支持：{allowed_w}）"
                    ),
                    widget_id=widget.id,
                )
            )
            continue

        datasets_by_widget[widget.id] = ds
        all_sensitivities.update(ds.required_sensitivities)
        ds_roles = set(ds.allowed_roles)
        effective_role_set = (
            ds_roles if effective_role_set is None else (effective_role_set & ds_roles)
        )
        if ds.scope_semantics == ScopeSemantics.VIEWER_SCOPED:
            has_viewer_scoped = True
        else:
            has_tenant_global = True

        # ── 门禁 4a：发起人自身权限必须覆盖所选数据集 ──
        if not ds.role_permitted(actor_role):
            issues.append(
                CompileIssue(
                    gate="G4",
                    code="ACTOR_CLEARANCE_DENIED",
                    message=f"当前岗位（{actor_role}）无权选用数据集 {ds.dataset_id}（{ds.title}）",
                    widget_id=widget.id,
                )
            )

    if issues:
        raise ModuleCompileError(issues)

    eff_ordered = tuple(r for r in KNOWN_ROLES if effective_role_set and r in effective_role_set)
    if not eff_ordered:
        raise ModuleCompileError(
            [
                CompileIssue(
                    gate="G4",
                    code="EMPTY_EFFECTIVE_ROLES",
                    message="所选数据集权限交集为空，无任何岗位可同时访问",
                )
            ]
        )

    # ── 门禁 4b：校验目标发布岗位必须是 compiled_effective_roles 的子集 ──
    resolved_roles: tuple[str, ...]
    if visibility_scope == "private_owner":
        # 私有草稿只允许本人查看，不向其他岗位共享
        resolved_roles = (actor_role,) if actor_role in eff_ordered else ()
    else:
        req = list(requested_roles or [])
        if not req:
            issues.append(
                CompileIssue(
                    gate="G4",
                    code="EMPTY_SHARED_ROLES",
                    message="共享发布模式（role_shared）必须至少指定一个可见岗位",
                )
            )
        else:
            unknown = [r for r in req if r not in KNOWN_ROLES]
            if unknown:
                issues.append(
                    CompileIssue(
                        gate="G4",
                        code="UNKNOWN_ROLE",
                        message=f"包含非法岗位标识：{', '.join(unknown)}",
                    )
                )
            exceeded = [r for r in req if r in KNOWN_ROLES and r not in eff_ordered]
            if exceeded:
                issues.append(
                    CompileIssue(
                        gate="G4",
                        code="ROLE_EXCEEDS_EFFECTIVE",
                        message=(
                            f"以下岗位无权查看本模块包含的敏感或全公司口径数据，已拦截："
                            f"{', '.join(exceeded)}"
                            f"（最高可开放岗位：{', '.join(eff_ordered)}）"
                        ),
                    )
                )
        if issues:
            raise ModuleCompileError(issues)
        resolved_roles = tuple(r for r in KNOWN_ROLES if r in set(req))

    # 静态生成各岗位可见性与口径差异说明（供发布确认卡向老板披露）
    role_diff_notes: list[str] = []
    if Sensitivity.FIN_COST in all_sensitivities:
        role_diff_notes.append(
            f"含「{SENSITIVITY_LABELS[Sensitivity.FIN_COST]}」：仅老板、财务、管理员可见，运营/供应链/业务员自动屏蔽"
        )
    elif Sensitivity.SCM_COST in all_sensitivities:
        role_diff_notes.append(
            f"含「{SENSITIVITY_LABELS[Sensitivity.SCM_COST]}」：仅老板、财务、供应链、管理员可见，运营/业务员自动屏蔽"
        )
    elif has_tenant_global:
        role_diff_notes.append(
            "含全公司运营口径数据（如团队排行/仓库周转/履约）：仅企业职员可见，已禁止对业务员开放以防辖区口径失真"
        )
    if has_viewer_scoped and ("sales" in resolved_roles or "sales" in eff_ordered):
        role_diff_notes.append(
            "业务员视角下的销售额、四象限中位线与商品 ABC 分级"
            "均按本人辖区客户重算，与老板全盘视角范围不同"
        )

    # ── 门禁 5：基于已登记表名推导数据就绪度（透明提示缺表，不伪造数字）──
    missing_tables: list[str] = []
    readiness_warnings: list[str] = []
    if session is not None and viewer is not None:
        checked: dict[str, bool] = {}
        for _sec, widget in spec.all_widgets():
            ds = datasets_by_widget[widget.id]
            w_missing: list[str] = []
            for tname in ds.required_tables:
                if tname not in checked:
                    checked[tname] = table_has_rows(session, viewer, tname)
                if not checked[tname]:
                    w_missing.append(tname)
                    if tname not in missing_tables:
                        missing_tables.append(tname)
            if w_missing:
                readiness_warnings.append(
                    f"组件「{widget.title}」依赖数据尚未导入"
                    f"（缺 {', '.join(w_missing)}），上架后将展示待补表指引"
                )

    return CompiledModulePlan(
        spec=spec,
        datasets_by_widget=datasets_by_widget,
        compiled_effective_roles=eff_ordered,
        resolved_allowed_roles=resolved_roles,
        required_sensitivities=frozenset(all_sensitivities),
        role_diff_notes=role_diff_notes,
        missing_tables=missing_tables,
        readiness_warnings=readiness_warnings,
    )


def _fallback_disclosure(session: Session, viewer: ViewerContext, note: str) -> DisclosureOut:
    disc = _same_session_disclosure(session, viewer.tenant_id, caliber_note=note)
    return _disclosure_out(disc, viewer)


def execute_module_spec(
    session: Session,
    viewer: ViewerContext,
    filters: CockpitFilters,
    descriptor: ModuleDescriptor,
    spec: ModuleSpec,
    *,
    role_diff_notes: list[str] | None = None,
) -> ModuleEnvelope:
    """在调用者 rls_session 内执行模块取数，并对每个 widget 按最新目录与当前岗位实时复核。

    闭环 P1-2 / P1-4 / P1-6：
    - 共享单次请求内 EnvelopeCache，同一源视角最多查一次库；
    - 目录收紧或权限不足时，单个 widget 降级为 LockedWidgetPayload，绝不越权吐数；
    - 原样透传 source_env.disclosure 实例，绝不重建丢失 _hide_quarantine。
    """
    cache = EnvelopeCache(session, viewer, filters)
    widget_results: list[WidgetResult] = []
    statuses: list[str] = []
    agg_missing: list[str] = []
    unlock_hints: list[str] = []

    for sec, widget in spec.all_widgets():
        cache.check_budget()
        ds = get_dataset(widget.dataset_id)
        if ds is None:
            avail = AvailabilityBlock(
                status="locked",
                unlock_hint=f"数据源 {widget.dataset_id} 已下线或未注册，请联系管理员调整模块",
            )
            widget_results.append(
                WidgetResult(
                    widget_id=widget.id,
                    section_id=sec.id,
                    section_title=sec.title,
                    widget_type=widget.widget_type,
                    dataset_id=widget.dataset_id,
                    title=widget.title,
                    layout=widget.layout,
                    availability=avail,
                    disclosure=_fallback_disclosure(session, viewer, "数据源已失效，未输出数据"),
                    payload=LockedWidgetPayload(
                        reason="该组件绑定的数据源已下线",
                        unlock_hint=avail.unlock_hint,
                    ),
                )
            )
            statuses.append("locked")
            continue

        if not ds.role_permitted(viewer.role):
            avail = AvailabilityBlock(
                status="locked",
                unlock_hint="当前岗位无权查看该指标卡片",
            )
            widget_results.append(
                WidgetResult(
                    widget_id=widget.id,
                    section_id=sec.id,
                    section_title=sec.title,
                    widget_type=widget.widget_type,
                    dataset_id=widget.dataset_id,
                    title=widget.title,
                    layout=widget.layout,
                    availability=avail,
                    disclosure=_fallback_disclosure(
                        session, viewer, f"岗位权限受限（{viewer.role}），已拦截敏感指标"
                    ),
                    payload=LockedWidgetPayload(
                        reason="当前岗位权限不足，该指标已自动锁定",
                        unlock_hint="如需查看成本、毛利或全公司指标，请使用对应授权岗位账号登录",
                    ),
                )
            )
            statuses.append("locked")
            continue

        source_env, _projected_raw, payload, w_avail = project_dataset(
            cache, ds, widget.widget_type, widget.params
        )

        scope_note = ""
        if viewer.role == "sales" and ds.scope_semantics == ScopeSemantics.VIEWER_SCOPED:
            scope_note = "按本人辖区客户计算"

        statuses.append(w_avail.status)
        for tbl in w_avail.missing_tables:
            if tbl not in agg_missing:
                agg_missing.append(tbl)
        if w_avail.unlock_hint and w_avail.unlock_hint not in unlock_hints:
            unlock_hints.append(w_avail.unlock_hint)

        # 关键：直接透传 source_env.disclosure 对象实例，绝不重建以免丢失 _hide_quarantine
        widget_results.append(
            WidgetResult(
                widget_id=widget.id,
                section_id=sec.id,
                section_title=sec.title,
                widget_type=widget.widget_type,
                dataset_id=widget.dataset_id,
                title=widget.title,
                layout=widget.layout,
                availability=w_avail,
                disclosure=source_env.disclosure,
                scope_note=scope_note,
                payload=payload,
            )
        )

    overall_status = _worst_status(statuses) if statuses else "ready"
    overall_avail = AvailabilityBlock(
        status="locked"
        if overall_status == "locked"
        else ("partial" if overall_status == "partial" else "ready"),
        missing_tables=agg_missing,
        unlock_hint="；".join(unlock_hints[:3]),
    )
    return ModuleEnvelope(
        module=descriptor,
        meta=_meta(viewer, filters),
        availability=overall_avail,
        spec=spec,
        widgets=widget_results,
        role_diff_notes=list(role_diff_notes or []),
    )


def catalog_metadata_for_role(
    role: str,
    *,
    session: Session | None = None,
    viewer: ViewerContext | None = None,
) -> list[dict[str, Any]]:
    """导出当前岗位合法的数据集目录元数据（积木面板与 WO-47 AI 编排器共享，绝不含真实业务数据）。"""
    checked: dict[str, bool] = {}
    out: list[dict[str, Any]] = []
    for ds in DATASET_CATALOG.values():
        if not ds.role_permitted(role):
            continue
        missing: list[str] = []
        if session is not None and viewer is not None:
            for tname in ds.required_tables:
                if tname not in checked:
                    checked[tname] = table_has_rows(session, viewer, tname)
                if not checked[tname]:
                    missing.append(tname)
        out.append(
            {
                "dataset_id": ds.dataset_id,
                "title": ds.title,
                "description": ds.description,
                "category_group": ds.category_group,
                "stage": ds.stage,
                "scope_semantics": ds.scope_semantics.value,
                "allowed_roles": [r for r in KNOWN_ROLES if r in ds.allowed_roles],
                "supported_widgets": sorted(ds.supported_widgets),
                "default_widget": ds.default_widget,
                "required_tables": list(ds.required_tables),
                "missing_tables": missing,
                "ready": len(missing) == 0,
            }
        )
    return out


def validate_widget_spec_against_catalog(widget: WidgetSpec) -> list[str]:
    """辅助校验单条 WidgetSpec，供单元测试快速调用。"""
    ds = get_dataset(widget.dataset_id)
    if ds is None:
        return [f"未知数据集：{widget.dataset_id}"]
    if widget.widget_type not in ds.supported_widgets:
        return [f"组件 {widget.widget_type} 不兼容数据集 {widget.dataset_id}"]
    try:
        ds.param_schema.model_validate(widget.params or {})
    except ValidationError as exc:
        return [str(exc)]
    return []
