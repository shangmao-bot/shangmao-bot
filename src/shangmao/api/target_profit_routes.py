"""目标与毛利模块（target-profit）REST API 路由（TP-WO-03）。

严格落实 Claude 红队终审 PASS v2.3 §4 角色矩阵与写保护门禁：
- GET  /api/workbench/target-profit                     ALL_ROLES（preview_rep_id 仅 FINANCE_ROLES）
- GET  /api/workbench/target-profit/brands/{brand_key}  STAFF_ROLE_SET（sales 403）
- POST /api/workbench/target-profit/plans               FINANCE_ROLES + 非 Demo + 非只读 + 同源 CSRF
- POST /api/workbench/target-profit/fee-claims          FINANCE_ROLES + 非 Demo + 非只读 + 同源 CSRF
- POST /api/workbench/target-profit/decisions           boss/admin    + 非 Demo + 非只读 + 同源 CSRF
- POST /api/workbench/target-profit/rep-goals           boss/admin/ops + 非 Demo + 同源 CSRF
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import date, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.cockpit_auth import (
    BOSS_ADMIN_ROLES,
    FINANCE_ROLES,
    STAFF_ROLE_SET,
    TAB_ROLES,
    require_not_demo,
    require_roles,
    require_same_origin,
    resolve_viewer,
)
from shangmao.api.cockpit_queries_core import (
    CockpitFilters,
    _disclosure_out,
    _meta,
)
from shangmao.api.cockpit_schemas import AvailabilityBlock, TabEnvelope
from shangmao.db.engine import app_engine
from shangmao.db.session import http_readonly_rls_session, rls_session
from shangmao.ontology.concepts import _same_session_disclosure
from shangmao.targets.models import (
    BrandDecisionCreateRequest,
    BrandPlanUpsertRequest,
    FeeClaimUpsertRequest,
    RepGoalUpsertRequest,
    WindowMode,
    classify_target_period,
    month_bounds_for_date,
    shanghai_today,
)
from shangmao.targets.security import TargetPayloadLeakError
from shangmao.targets.service import (
    InvalidRepError,
    VersionConflictError,
    create_brand_decision,
    probe_target_profit_tab_status,
    query_brand_detail,
    query_target_profit_overview,
    upsert_brand_plan,
    upsert_fee_claim,
    upsert_rep_goal,
)

LocalCredentials = Annotated[HTTPBasicCredentials | None, Depends(HTTPBasic(auto_error=False))]
_REP_GOAL_WRITE_ROLES: frozenset[str] = frozenset({"boss", "admin", "ops"})


def _target_filters(
    period_start: date | None = None,
    period_end: date | None = None,
    preset: Literal["7d", "30d"] | None = None,
    as_of_date: date | None = None,
    dim_key: str | None = None,
    dim_node: str | None = None,
    dimension_as_of: Literal["event_date", "current"] = "event_date",
    warehouse: str | None = None,
    sku: str | None = None,
    category: str | None = None,
) -> dict[str, str | None]:
    return {
        "period_start": period_start.isoformat() if period_start else None,
        "period_end": period_end.isoformat() if period_end else None,
        "preset": preset,
        "as_of_date": as_of_date.isoformat() if as_of_date else None,
        "dim_key": dim_key,
        "dim_node": dim_node,
        "dimension_as_of": dimension_as_of,
        "warehouse": warehouse,
        "sku": sku,
        "category": category,
    }


TargetFilterDep = Annotated[dict[str, str | None], Depends(_target_filters)]


def _first_active_rep_for_demo(session: Session, tenant_id: str) -> str:
    rep = session.scalar(
        text(
            "SELECT rep_user_id FROM std_assignments"
            " WHERE tenant_id = :t"
            "   AND assignment_source IN ('erp_master', 'admin_grant')"
            "   AND valid_from <= (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Shanghai')::date"
            "   AND ("
            "       valid_to IS NULL"
            "       OR valid_to >= (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Shanghai')::date"
            "   )"
            " ORDER BY rep_user_id LIMIT 1"
        ),
        {"t": tenant_id},
    )
    return str(rep) if rep else "林青（城东一线）"


def register_target_profit_routes(
    router: APIRouter,
    *,
    local_identity: tuple[str, str, str] | None,
    resolve_filters_fn: Callable[[Session, Any, dict[str, str | None]], CockpitFilters],
) -> None:
    """将目标与毛利（target-profit）全部 6 条 REST 路由挂载到驾驶舱路由器。"""

    @router.get("/api/workbench/target-profit", response_model=TabEnvelope)
    def api_target_profit(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        f: TargetFilterDep,
        demo: int = 0,
        window_mode: WindowMode | None = None,
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"] | None = None,
        preview_rep_id: str | None = None,
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, TAB_ROLES["target-profit"], label="目标与毛利")
        response.headers["Cache-Control"] = "no-store"

        eff_role = demo_role_focus if (viewer.is_demo and demo_role_focus) else viewer.role
        # 非演示模式严禁越权预览业务员视角；sales/ops/scm 传入 preview_rep_id 一律 403
        if preview_rep_id is not None and eff_role not in FINANCE_ROLES:
            raise HTTPException(403, "仅老板/财务/管理员可使用业务员视角预览")

        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            filters = resolve_filters_fn(session, viewer, f)
            period = classify_target_period(
                period_start=filters.period_start,
                period_end=filters.period_end,
                as_of_date=filters.as_of_date,
                window_mode=window_mode,
            )
            eff_filters = replace(
                filters,
                period_start=period.period_start,
                period_end=period.period_end,
                as_of_date=period.as_of_date,
                dim_key=None,
                dim_node=None,
                warehouse=None,
                sku=None,
                category=None,
            )
            ignored_scope = any(
                f.get(k) for k in ("dim_key", "dim_node", "warehouse", "sku", "category")
            )
            tab_status = probe_target_profit_tab_status(session, viewer)
            disc = _same_session_disclosure(
                session,
                viewer.tenant_id,
                caliber_note=(
                    f"目标与毛利核算（归属月 {period.anchor_period}，"
                    f"统计区间 {period.period_start}~{period.period_end}；"
                    "毛利一与 /v2 毛利瀑布同源，厂投遵循防双计与垫付优先扣减规则"
                    + (
                        "；本视角按品牌与账期汇总，已忽略全局仓库/品类/SKU/维度筛选"
                        if ignored_scope
                        else ""
                    )
                    + "）"
                ),
            )
            if tab_status == "locked":
                return TabEnvelope(
                    tab="target-profit",
                    meta=_meta(viewer, eff_filters),
                    availability=AvailabilityBlock(
                        status="locked",
                        missing_tables=[
                            "std_sales_orders",
                            "std_sales_order_lines",
                            "std_products",
                        ],
                        unlock_hint="请先导入销售订单、商品明细与商品主档，即可开启「目标与毛利」模块",
                    ),
                    data={},
                    disclosure=_disclosure_out(disc, viewer),
                )

            eff_preview_rep = preview_rep_id
            eff_role_for_svc = eff_role
            if viewer.is_demo and demo_role_focus == "sales":
                eff_role_for_svc = "boss"
                eff_preview_rep = preview_rep_id or _first_active_rep_for_demo(
                    session, viewer.tenant_id
                )

            try:
                result = query_target_profit_overview(
                    session,
                    viewer,
                    period,
                    effective_role=eff_role_for_svc,
                    preview_rep_id=eff_preview_rep,
                )
            except PermissionError as exc:
                raise HTTPException(403, str(exc)) from None
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
            except TargetPayloadLeakError as exc:
                raise HTTPException(500, str(exc)) from None

            return TabEnvelope(
                tab="target-profit",
                meta=_meta(replace(viewer, role=eff_role), eff_filters),
                availability=AvailabilityBlock(status=tab_status),
                data=result.model_dump(),
                disclosure=_disclosure_out(disc, viewer),
            )

    @router.get("/api/workbench/target-profit/brands/{brand_key:path}")
    def api_target_profit_brand_detail(
        brand_key: str,
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        f: TargetFilterDep,
        demo: int = 0,
        window_mode: WindowMode | None = None,
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"] | None = None,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, STAFF_ROLE_SET, label="目标与毛利品牌详情")
        eff_role = demo_role_focus if (viewer.is_demo and demo_role_focus) else viewer.role
        if eff_role == "sales":
            raise HTTPException(403, "业务员角色禁止访问品牌详情")
        response.headers["Cache-Control"] = "no-store"

        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            filters = resolve_filters_fn(session, viewer, f)
            period = classify_target_period(
                period_start=filters.period_start,
                period_end=filters.period_end,
                as_of_date=filters.as_of_date,
                window_mode=window_mode,
            )
            try:
                detail = query_brand_detail(
                    session, viewer, period, brand_key, effective_role=eff_role
                )
            except PermissionError as exc:
                raise HTTPException(403, str(exc)) from None
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from None
            except TargetPayloadLeakError as exc:
                raise HTTPException(500, str(exc)) from None
            return detail.model_dump()

    @router.post("/api/workbench/target-profit/plans")
    def api_upsert_brand_plan(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: BrandPlanUpsertRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_not_demo(viewer, label="登记重点品牌目标与毛利标准")
        require_roles(viewer, FINANCE_ROLES, label="登记重点品牌目标与毛利标准")
        require_same_origin(request, require_csrf_header=True)
        response.headers["Cache-Control"] = "no-store"

        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            try:
                return upsert_brand_plan(session, viewer, body)
            except VersionConflictError as exc:
                raise HTTPException(409, str(exc)) from None
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None

    @router.post("/api/workbench/target-profit/rep-goals")
    def api_upsert_rep_goal(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: RepGoalUpsertRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_not_demo(viewer, label="登记业务员个人目标")
        require_roles(viewer, _REP_GOAL_WRITE_ROLES, label="登记业务员个人目标")
        require_same_origin(request, require_csrf_header=True)
        response.headers["Cache-Control"] = "no-store"

        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            try:
                return upsert_rep_goal(session, viewer, body)
            except VersionConflictError as exc:
                raise HTTPException(409, str(exc)) from None
            except InvalidRepError as exc:
                raise HTTPException(422, str(exc)) from None
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None

    @router.post("/api/workbench/target-profit/fee-claims")
    def api_upsert_fee_claim(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: FeeClaimUpsertRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_not_demo(viewer, label="登记厂投申报与兑现台账")
        require_roles(viewer, FINANCE_ROLES, label="登记厂投申报与兑现台账")
        require_same_origin(request, require_csrf_header=True)
        response.headers["Cache-Control"] = "no-store"

        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            try:
                return upsert_fee_claim(session, viewer, body)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None

    @router.post("/api/workbench/target-profit/decisions")
    def api_create_brand_decision(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: BrandDecisionCreateRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_not_demo(viewer, label="品牌去留拍板")
        require_roles(viewer, BOSS_ADMIN_ROLES, label="品牌去留拍板")
        require_same_origin(request, require_csrf_header=True)
        response.headers["Cache-Control"] = "no-store"

        try:
            y, m = int(body.period[:4]), int(body.period[5:7])
            m_start, m_end = month_bounds_for_date(date(y, m, 1))
            month_last = m_end - timedelta(days=1)
            as_of = min(month_last, shanghai_today())
            if as_of < m_start:
                as_of = m_start
            period = classify_target_period(
                period_start=m_start.isoformat(),
                period_end=m_end.isoformat(),
                as_of_date=as_of.isoformat(),
            )
        except ValueError as exc:
            raise HTTPException(422, f"拍板期间参数非法: {exc}") from None
        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            try:
                return create_brand_decision(session, viewer, period, body)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
