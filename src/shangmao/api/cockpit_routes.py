"""FastAPI 驾驶舱工作台路由（/cockpit 与 /api/workbench/*）。"""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from sqlalchemy.exc import OperationalError

from shangmao.api import cloud_advisor as _cloud_advisor
from shangmao.api.ai_advisor import (
    ADVISOR_STATEMENT_TIMEOUT_MS,
    ADVISOR_TOTAL_DEADLINE_SECONDS,
    AdvisorRateLimitError,
    advisor_request_slot,
    build_advisor_draft,
    maybe_polish_advisor_reply,
)
from shangmao.api.alert_radar import execute_alert_action, query_alert_radar
from shangmao.api.cockpit_auth import (
    ALL_ROLES,
    STAFF_ROLE_SET,
    TAB_ROLES,
    build_login_redirect,
    needs_login_redirect,
    require_not_demo,
    require_roles,
    require_same_origin,
    require_write_allowed,
    resolve_viewer,
    try_resolve_viewer,
)
from shangmao.api.cockpit_queries import (
    CockpitFilters,
    issue_detail_link,
    query_bootstrap,
    query_data_ontology,
    query_efficiency,
    query_operations,
    query_overview,
    query_products,
    query_weekly,
    resolve_filters,
)
from shangmao.api.cockpit_queries_interactive import (
    execute_confirm_rule,
    execute_replay_quarantine,
    execute_revoke_rule,
    query_attribution,
    query_discover,
    query_preview_rule,
    query_quarantine,
)
from shangmao.api.cockpit_queries_l23 import (
    query_expenses_roi,
    query_finance,
    query_fulfillment,
    query_procurement,
)
from shangmao.api.cockpit_schemas import (
    AdvisorChatRequest,
    AdvisorChatResponse,
    AlertActionRequest,
    BootstrapResponse,
    CloudAdvisorActivateRequest,
    CloudAdvisorByokRequest,
    CloudAdvisorByokTestRequest,
    CloudAdvisorRedeemRequest,
    CloudAdvisorSettingsRequest,
    ConfirmRuleRequest,
    DetailLinkResponse,
    PreviewRuleRequest,
    ReplayQuarantineRequest,
    RevokeRuleRequest,
    TabEnvelope,
)
from shangmao.api.legal import inject_agpl_footer
from shangmao.db.engine import app_engine
from shangmao.db.session import http_readonly_rls_session, rls_session
from shangmao.diagnosis import record_diagnosis_snapshot_db
from shangmao.modules.routes import register_module_routes
from shangmao.roles.ontology import resolve_effective_role_lens
from shangmao.security.signed_link import LinkSecretNotConfiguredError

LocalCredentials = Annotated[HTTPBasicCredentials | None, Depends(HTTPBasic(auto_error=False))]
_STATIC_COCKPIT = Path(__file__).parent / "static" / "cockpit"


def _common_filters(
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


FilterDep = Annotated[dict[str, str | None], Depends(_common_filters)]


def build_cockpit_router(
    *,
    config_dir: Path | None = None,
    local_identity: tuple[str, str, str] | None = None,
) -> APIRouter:
    """构建驾驶舱静态入口与只读/受控交互 JSON API 路由器。"""
    router = APIRouter()

    _BASIC_CHALLENGE = {"WWW-Authenticate": 'Basic realm="ShangmaoBot"'}

    def _needs_basic_challenge(
        request: Request,
        credentials: LocalCredentials,
        *,
        demo: int,
        local: int,
    ) -> bool:
        if local and local_identity and not credentials:
            return True
        try:
            viewer = try_resolve_viewer(request, demo, credentials, local_identity)
        except HTTPException as exc:
            # 浏览器自动填充了同主机其他端口的旧 Basic 口令或输错口令时，
            # HTML 入口页应按 RFC 7617 重新返回 401 Basic 弹窗，避免用户卡死在 403 JSON。
            if (
                exc.status_code == 403
                and exc.detail == "本机工作台身份验证失败"
                and credentials is not None
                and local_identity is not None
            ):
                return True
            raise
        return bool(viewer is None and local_identity and not demo)

    @router.get("/cockpit", response_class=HTMLResponse)
    def cockpit_shell(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
        local: int = 0,
    ) -> Response:
        if _needs_basic_challenge(request, credentials, demo=demo, local=local):
            raise HTTPException(401, "输入本机工作台账号与口令", headers=_BASIC_CHALLENGE)
        if needs_login_redirect(request, credentials, local_identity, demo=demo):
            return build_login_redirect(request, fallback_path="/cockpit")
        html = inject_agpl_footer((_STATIC_COCKPIT / "index.html").read_text(encoding="utf-8"))
        return HTMLResponse(content=html)

    def _serve_mobile_shell(
        request: Request,
        credentials: LocalCredentials,
        *,
        demo: int,
        local: int,
        redirect_to_root: bool,
    ) -> Response:
        # RFC 7617 Basic Auth 保护空间按路径父目录生效：未带凭据访问 /cockpit/m 时
        # 若原地 401，浏览器仅在 /cockpit/ 缓存凭据，随后调用 /api/workbench/* 会 403。
        # 先 302 到根路径层级 /m 完成 401 鉴权，即可覆盖 "/" 下全部 API 与 /d/* 短链。
        if _needs_basic_challenge(request, credentials, demo=demo, local=local):
            if redirect_to_root:
                target = "/m?local=1" if local else "/m"
                return RedirectResponse(
                    url=target,
                    status_code=302,
                    headers={"Cache-Control": "no-store"},
                )
            raise HTTPException(401, "输入本机工作台账号与口令", headers=_BASIC_CHALLENGE)
        if needs_login_redirect(request, credentials, local_identity, demo=demo):
            return build_login_redirect(request, fallback_path="/m")
        html = inject_agpl_footer(
            (_STATIC_COCKPIT / "mobile" / "index.html").read_text(encoding="utf-8")
        )
        return HTMLResponse(content=html, headers={"Cache-Control": "no-store"})

    @router.get("/m", response_class=HTMLResponse)
    def cockpit_mobile_root_shell(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
        local: int = 0,
    ) -> Response:
        return _serve_mobile_shell(
            request, credentials, demo=demo, local=local, redirect_to_root=False
        )

    @router.get("/cockpit/m", response_class=HTMLResponse)
    def cockpit_mobile_shell(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
        local: int = 0,
    ) -> Response:
        return _serve_mobile_shell(
            request, credentials, demo=demo, local=local, redirect_to_root=True
        )

    @router.get("/api/workbench/bootstrap", response_model=BootstrapResponse)
    def api_bootstrap(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> BootstrapResponse:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_bootstrap(session, viewer)

    def _resolve_from_query(
        session: object, viewer: object, raw: dict[str, str | None]
    ) -> CockpitFilters:
        from sqlalchemy.orm import Session

        from shangmao.api.cockpit_auth import ViewerContext

        assert isinstance(session, Session)
        assert isinstance(viewer, ViewerContext)
        ps_raw = raw["period_start"]
        pe_raw = raw["period_end"]
        if bool(ps_raw) != bool(pe_raw):
            raise HTTPException(422, "period_start 与 period_end 必须成对传入")
        if ps_raw and pe_raw and date.fromisoformat(ps_raw) >= date.fromisoformat(pe_raw):
            raise HTTPException(422, "period_start 必须早于 period_end")
        dim_as_of: Literal["event_date", "current"] = (
            "current" if raw["dimension_as_of"] == "current" else "event_date"
        )
        filters = resolve_filters(
            session,
            viewer,
            period_start=ps_raw,
            period_end=pe_raw,
            preset=raw["preset"],
            as_of_date=raw["as_of_date"],
            dim_key=raw["dim_key"],
            dim_node=raw["dim_node"],
            dimension_as_of=dim_as_of,
            warehouse=raw["warehouse"],
            sku=raw["sku"],
            category=raw["category"],
        )
        ps_d = date.fromisoformat(filters.period_start)
        pe_d = date.fromisoformat(filters.period_end)
        as_of_d = date.fromisoformat(filters.as_of_date)
        if ps_d >= pe_d:
            raise HTTPException(422, "period_start 必须早于 period_end")
        if not (ps_d <= as_of_d < pe_d):
            raise HTTPException(422, "as_of_date 必须落在 [period_start, period_end) 期间内")
        return filters

    @router.get("/api/workbench/overview", response_model=TabEnvelope)
    def api_overview(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, TAB_ROLES["overview"], label="经营总览")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_overview(session, viewer, _resolve_from_query(session, viewer, f))

    @router.get("/api/workbench/weekly", response_model=TabEnvelope)
    def api_weekly(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, TAB_ROLES["weekly"], label="周度看板")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_weekly(session, viewer, _resolve_from_query(session, viewer, f))

    @router.get("/api/workbench/operations", response_model=TabEnvelope)
    def api_operations(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, TAB_ROLES["operations"], label="运营视角")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_operations(session, viewer, _resolve_from_query(session, viewer, f))

    @router.get("/api/workbench/products", response_model=TabEnvelope)
    def api_products(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, TAB_ROLES["products"], label="商品视角")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_products(session, viewer, _resolve_from_query(session, viewer, f))

    @router.get("/api/workbench/efficiency", response_model=TabEnvelope)
    def api_efficiency(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, TAB_ROLES["efficiency"], label="人效视角")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_efficiency(session, viewer, _resolve_from_query(session, viewer, f))

    @router.get("/api/workbench/data-ontology", response_model=TabEnvelope)
    def api_data_ontology(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, TAB_ROLES["data-ontology"], label="数据接入与本体")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_data_ontology(
                session,
                viewer,
                _resolve_from_query(session, viewer, f),
                config_dir=config_dir,
            )

    @router.get("/api/workbench/finance", response_model=TabEnvelope)
    def api_finance(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, TAB_ROLES["finance"], label="财务视角")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_finance(session, viewer, _resolve_from_query(session, viewer, f))

    @router.get("/api/workbench/procurement", response_model=TabEnvelope)
    def api_procurement(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, TAB_ROLES["procurement"], label="采购与库存健康")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_procurement(session, viewer, _resolve_from_query(session, viewer, f))

    @router.get("/api/workbench/fulfillment", response_model=TabEnvelope)
    def api_fulfillment(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, TAB_ROLES["fulfillment"], label="仓配履约与盘点")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_fulfillment(session, viewer, _resolve_from_query(session, viewer, f))

    @router.get("/api/workbench/expenses-roi", response_model=TabEnvelope)
    def api_expenses_roi(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, TAB_ROLES["expenses-roi"], label="费用与投产")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_expenses_roi(session, viewer, _resolve_from_query(session, viewer, f))

    @router.get("/api/workbench/alerts")
    def api_alert_radar(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
        demo_role_focus: Literal["boss", "finance", "ops", "scm"] | None = Query(default=None),
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, ALL_ROLES, label="经营预警雷达")
        # 仅演示模式允许切换演示岗位焦点；正式企业模式严格锁死服务端认证角色
        eff_viewer = (
            replace(viewer, role=demo_role_focus)
            if (viewer.is_demo and demo_role_focus)
            else viewer
        )
        with http_readonly_rls_session(
            eff_viewer.tenant_id,
            eff_viewer.user_id,
            eff_viewer.role,
            engine=app_engine(),
        ) as session:
            return query_alert_radar(
                session, eff_viewer, _resolve_from_query(session, eff_viewer, f)
            )

    @router.post("/api/workbench/alerts/action")
    def api_alert_radar_action(
        request: Request,
        credentials: LocalCredentials,
        body: AlertActionRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_not_demo(viewer, label="预警闭环处置")
        require_roles(viewer, STAFF_ROLE_SET, label="预警闭环处置")
        require_same_origin(request, require_csrf_header=True)
        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            try:
                return execute_alert_action(
                    session,
                    viewer,
                    alert_key=body.alert_key,
                    action=body.action,
                    entity_type=body.entity_type,
                    entity_key=body.entity_key,
                    assignee=body.assignee,
                    note=body.note,
                    suppress_days=body.suppress_days,
                    as_of_date=body.as_of_date,
                    reclassify_stage=body.reclassify_stage,
                )
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None

    @router.get("/api/workbench/detail-link", response_model=DetailLinkResponse)
    def api_detail_link(
        request: Request,
        credentials: LocalCredentials,
        doc_ref: str = Query(min_length=3),
        demo: int = 0,
    ) -> DetailLinkResponse:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            try:
                url = issue_detail_link(session, viewer, doc_ref)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
            except PermissionError as exc:
                raise HTTPException(404, str(exc)) from None
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from None
            except LinkSecretNotConfiguredError:
                raise HTTPException(
                    503,
                    "电子回单签名密钥未配置，请管理员在本机运行 smb setup-security 完成初始化",
                ) from None
        return DetailLinkResponse(doc_ref=doc_ref, detail_url=url)

    # ── WO-28C 轻交互本体闭环与波动归因 ──

    @router.get("/api/workbench/ontology/quarantine")
    def api_quarantine(
        request: Request,
        credentials: LocalCredentials,
        status: str = "pending",
        limit: int = Query(default=50, ge=1, le=200),
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, STAFF_ROLE_SET, label="挂起区样本")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_quarantine(session, viewer, status=status, limit=limit)

    @router.get("/api/workbench/ontology/discover")
    def api_discover(
        request: Request,
        credentials: LocalCredentials,
        focus: Literal["quarantine", "merges", "links", "parties"] | None = None,
        limit: int = Query(default=10, ge=1, le=50),
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, STAFF_ROLE_SET, label="本体规则发现")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_discover(session, viewer, focus=focus, limit=limit)

    @router.post("/api/workbench/ontology/preview-rule")
    def api_preview_rule(
        request: Request,
        credentials: LocalCredentials,
        body: PreviewRuleRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_not_demo(viewer, label="规则预演")
        require_roles(viewer, STAFF_ROLE_SET, label="规则预演")
        require_same_origin(request, require_csrf_header=True)
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            try:
                return query_preview_rule(session, viewer, body)
            except (ValueError, PermissionError) as exc:
                raise HTTPException(400, str(exc)) from None

    @router.post("/api/workbench/ontology/confirm-rule")
    def api_confirm_rule(
        request: Request,
        credentials: LocalCredentials,
        body: ConfirmRuleRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_write_allowed(request, viewer)
        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            try:
                return execute_confirm_rule(session, viewer, config_dir, body)
            except (ValueError, PermissionError) as exc:
                raise HTTPException(400, str(exc)) from None

    @router.post("/api/workbench/ontology/revoke-rule")
    def api_revoke_rule(
        request: Request,
        credentials: LocalCredentials,
        body: RevokeRuleRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_write_allowed(request, viewer)
        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            try:
                return execute_revoke_rule(session, viewer, config_dir, body)
            except (ValueError, PermissionError) as exc:
                raise HTTPException(400, str(exc)) from None

    @router.post("/api/workbench/ontology/replay-quarantine")
    def api_replay_quarantine(
        request: Request,
        credentials: LocalCredentials,
        body: ReplayQuarantineRequest | None = None,
        demo: int = 0,
    ) -> dict[str, Any]:
        _ = body
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_write_allowed(request, viewer)
        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            try:
                return execute_replay_quarantine(session, viewer, config_dir=config_dir)
            except (ValueError, PermissionError) as exc:
                raise HTTPException(400, str(exc)) from None

    @router.get("/api/workbench/attribution")
    def api_attribution(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        current_start: date | None = None,
        current_end: date | None = None,
        baseline_start: date | None = None,
        baseline_end: date | None = None,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, ALL_ROLES, label="波动归因")
        if bool(current_start) != bool(current_end):
            raise HTTPException(422, "current_start 与 current_end 必须成对传入")
        if bool(baseline_start) != bool(baseline_end):
            raise HTTPException(422, "baseline_start 与 baseline_end 必须成对传入")
        if current_start and current_end and current_start >= current_end:
            raise HTTPException(422, "current_start 必须早于 current_end")
        if baseline_start and baseline_end and baseline_start >= baseline_end:
            raise HTTPException(422, "baseline_start 必须早于 baseline_end")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_attribution(
                session,
                viewer,
                _resolve_from_query(session, viewer, f),
                current_start=current_start.isoformat() if current_start else None,
                current_end=current_end.isoformat() if current_end else None,
                baseline_start=baseline_start.isoformat() if baseline_start else None,
                baseline_end=baseline_end.isoformat() if baseline_end else None,
            )

    @router.post("/api/workbench/advisor/chat", response_model=AdvisorChatResponse)
    def api_advisor_chat(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        f: FilterDep,
        body: AdvisorChatRequest,
        demo: int = 0,
    ) -> AdvisorChatResponse:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, ALL_ROLES, label="啄客AI 参谋问答")
        require_same_origin(request, require_csrf_header=True)
        # 演示模式下允许通过 role_lens 或 demo_role_focus 切换体验岗位；
        # 正式企业模式下仅 boss/admin 可单向向下切换角色视角，非老板岗位切换一律 403
        if viewer.is_demo:
            req_demo_role = body.role_lens or body.demo_role_focus
            lens_switched = bool(req_demo_role and req_demo_role != viewer.role)
            eff_viewer = replace(viewer, role=req_demo_role) if req_demo_role else viewer
            rls_role = (
                viewer.role if (lens_switched and eff_viewer.role == "sales") else eff_viewer.role
            )
        else:
            try:
                eff_lens, lens_switched = resolve_effective_role_lens(viewer.role, body.role_lens)
            except PermissionError as exc:
                raise HTTPException(403, str(exc)) from None
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
            eff_viewer = replace(viewer, role=eff_lens) if lens_switched else viewer
            rls_role = viewer.role

        # 演示身份、只读 API Token 或向下切换至受限视角时强禁外部模型润色
        eff_allow_polish = (
            body.allow_llm_polish
            and not eff_viewer.is_demo
            and not eff_viewer.read_only_token
            and eff_viewer.auth_method != "api_token"
            and not (lens_switched and eff_viewer.role in {"sales", "ops", "scm"})
        )
        client_ip = request.client.host if request.client else "unknown"
        t0 = time.monotonic()
        try:
            with advisor_request_slot(eff_viewer.tenant_id, eff_viewer.user_id, client_ip):
                with rls_session(
                    eff_viewer.tenant_id,
                    eff_viewer.user_id,
                    rls_role,
                    engine=app_engine(),
                    read_only=True,
                    statement_timeout_ms=ADVISOR_STATEMENT_TIMEOUT_MS,
                ) as session:
                    resolved = _resolve_from_query(session, eff_viewer, f)
                    draft, polish_ctx = build_advisor_draft(
                        session,
                        eff_viewer,
                        resolved,
                        message=body.message,
                        explicit_intent=body.intent,
                        config_dir=config_dir,
                        allow_llm_polish=eff_allow_polish,
                        lens_switched=lens_switched,
                        authenticated_role=viewer.role,
                    )
                # 二段式零占连接：关闭只读事务后按通道分发至云端专家/BYOK/本地润色
                channel = body.advisor_channel
                handled_external = False
                if (
                    channel in {"auto", "cloud_standard", "cloud_expert", "byok"}
                    and not eff_viewer.is_demo
                    and not eff_viewer.read_only_token
                    and eff_viewer.auth_method == "session"
                    and not lens_switched
                    and eff_viewer.role != "sales"
                    and draft.engine_mode != "permission_denied"
                ):
                    with http_readonly_rls_session(
                        eff_viewer.tenant_id, eff_viewer.user_id, rls_role, engine=app_engine()
                    ) as cfg_sess:
                        adv_cfg = _cloud_advisor.load_cloud_advisor_config(
                            cfg_sess, eff_viewer.tenant_id
                        )
                        daily_used = _cloud_advisor.get_user_daily_credits_used(
                            cfg_sess, eff_viewer.tenant_id, eff_viewer.user_id
                        )

                    want_byok = channel == "byok" or (
                        channel == "auto" and not adv_cfg.cloud_enabled and adv_cfg.byok_enabled
                    )
                    want_cloud = channel in {"cloud_standard", "cloud_expert"} or (
                        channel == "auto" and adv_cfg.cloud_enabled
                    )

                    if want_cloud:
                        cloud_mode: Literal["standard", "expert"] = (
                            "standard" if channel == "cloud_standard" else "expert"
                        )
                        ok_elig, elig_code, elig_msg = (
                            _cloud_advisor.evaluate_cloud_advisor_eligibility(
                                viewer=eff_viewer,
                                authenticated_role=viewer.role,
                                lens_switched=lens_switched,
                                cfg=adv_cfg,
                                mode=cloud_mode,
                                daily_used=daily_used,
                                intent=draft.intent,
                            )
                        )
                        if ok_elig:
                            try:
                                with rls_session(
                                    eff_viewer.tenant_id,
                                    eff_viewer.user_id,
                                    rls_role,
                                    engine=app_engine(),
                                ) as job_sess:
                                    sub = _cloud_advisor.submit_cloud_advisor_job(
                                        job_sess,
                                        viewer=eff_viewer,
                                        cfg=adv_cfg,
                                        local_draft=draft,
                                        mode=cloud_mode,
                                        config_dir=config_dir,
                                    )
                                result = draft.model_copy(
                                    update={
                                        "engine_mode": "cloud_expert_pending",
                                        "cloud_job_token": sub["job_token"],
                                        "cloud_poll_after_ms": sub["poll_after_ms"],
                                        "disclosure": (
                                            draft.disclosure
                                            + " · 已发起云端专家智囊深度研判，稍候自动呈现"
                                        ).strip(" ·"),
                                    }
                                )
                                handled_external = True
                            except _cloud_advisor.CloudAdvisorError as c_exc:
                                if c_exc.code == "credits_exhausted":
                                    result = draft.model_copy(
                                        update={
                                            "cloud_balance_credits": int(
                                                c_exc.extra.get("balance_credits") or 0
                                            ),
                                            "cloud_cta": {
                                                "kind": "credits_exhausted",
                                                "message": c_exc.message,
                                                "byok_enabled": adv_cfg.byok_enabled,
                                            },
                                            "disclosure": (
                                                draft.disclosure + " · " + c_exc.message
                                            ).strip(" ·"),
                                        }
                                    )
                                    handled_external = True
                                else:
                                    result = draft.model_copy(
                                        update={
                                            "disclosure": (
                                                draft.disclosure
                                                + f" · 云端暂未就绪（{c_exc.message}），已直出本机"
                                            ).strip(" ·")
                                        }
                                    )
                                    handled_external = True
                        elif channel in {"cloud_standard", "cloud_expert"}:
                            result = draft.model_copy(
                                update={
                                    "cloud_cta": {"kind": elig_code, "message": elig_msg},
                                    "disclosure": (draft.disclosure + " · " + elig_msg).strip(" ·"),
                                }
                            )
                            handled_external = True
                    elif want_byok:
                        result = _cloud_advisor.run_byok_advisor_reply(
                            viewer=eff_viewer,
                            authenticated_role=viewer.role,
                            lens_switched=lens_switched,
                            cfg=adv_cfg,
                            local_draft=draft,
                            intent=draft.intent,
                            config_dir=config_dir,
                        )
                        handled_external = True

                if not handled_external:
                    remaining = ADVISOR_TOTAL_DEADLINE_SECONDS - (time.monotonic() - t0)
                    result = maybe_polish_advisor_reply(
                        draft,
                        polish_ctx,
                        timeout_seconds=remaining,
                        authenticated_role=viewer.role,
                    )
                # 四层增长诊断在正式非只读会话下写入不可变快照，供一线直接在对话框一键三态反馈
                if (
                    polish_ctx.diagnosis_snapshot_candidate is not None
                    and not eff_viewer.is_demo
                    and not eff_viewer.read_only_token
                ):
                    primary_rep, snap_obs_date = polish_ctx.diagnosis_snapshot_candidate
                    with rls_session(
                        eff_viewer.tenant_id,
                        eff_viewer.user_id,
                        rls_role,
                        engine=app_engine(),
                    ) as write_sess:
                        snap_meta = record_diagnosis_snapshot_db(
                            write_sess,
                            eff_viewer.tenant_id,
                            primary_rep,
                            observation_date=snap_obs_date,
                            created_by=eff_viewer.user_id,
                            created_by_role=eff_viewer.role,
                        )
                    result = result.model_copy(
                        update={
                            "diagnosis_snapshot_id": str(snap_meta["snapshot_id"]),
                            "diagnosis_skill_id": str(snap_meta["skill_id"]),
                            "diagnosis_as_of_date": snap_obs_date.isoformat(),
                        }
                    )
        except AdvisorRateLimitError as exc:
            raise HTTPException(
                429,
                str(exc),
                headers={"Retry-After": str(exc.retry_after_seconds)},
            ) from None
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        except OperationalError as exc:
            msg = str(exc).lower()
            if "statement timeout" in msg or "canceling statement" in msg or "querycanceled" in msg:
                raise HTTPException(504, "参谋查询超时，请缩小时间区间后重试") from None
            raise
        response.headers["Cache-Control"] = "no-store"
        return result

    # ==========================================================================
    # 啄客AI 云端专家智囊团与客户自配模型（BYOK）专用接口（仅对话窗口登录态可见）
    # ==========================================================================

    @router.get("/api/workbench/advisor/cloud/status")
    def api_advisor_cloud_status(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, ALL_ROLES, label="云端专家参谋状态")
        response.headers["Cache-Control"] = "no-store"
        promo = _cloud_advisor.load_advisor_channel_promo()
        if viewer.is_demo or viewer.role == "sales" or viewer.auth_method != "session":
            return {
                "eligible_for_cloud": False,
                "can_manage": False,
                "cloud_enabled": False,
                "activated": False,
                "byok_enabled": False,
                "promo": promo,
                "byok_providers": _cloud_advisor.ALLOWED_BYOK_PROVIDERS,
            }
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            cfg = _cloud_advisor.load_cloud_advisor_config(session, viewer.tenant_id)
            daily_used = _cloud_advisor.get_user_daily_credits_used(
                session, viewer.tenant_id, viewer.user_id
            )
        wallet = _cloud_advisor.fetch_cloud_wallet(cfg, config_dir=config_dir)
        byok_key = _cloud_advisor.read_tenant_byok_secret(viewer.tenant_id, config_dir=config_dir)
        can_manage = viewer.role in {"boss", "admin"} and not viewer.read_only_token
        return {
            "eligible_for_cloud": viewer.role in cfg.allowed_roles and not viewer.read_only_token,
            "can_manage": can_manage,
            "cloud_enabled": cfg.cloud_enabled,
            "activated": bool(cfg.instance_id and cfg.activated_at),
            "cloud_base_url": cfg.cloud_base_url or promo.get("cloud_base_url", ""),
            "privacy_tier": cfg.privacy_tier,
            "cloud_sensitive_signal_waiver": cfg.cloud_sensitive_signal_waiver,
            "allowed_roles": list(cfg.allowed_roles),
            "per_user_daily_credit_cap": cfg.per_user_daily_credit_cap,
            "daily_credits_used": daily_used,
            "wallet": wallet,
            "byok_enabled": cfg.byok_enabled,
            "byok_provider": cfg.byok_provider,
            "byok_base_url": cfg.byok_base_url,
            "byok_model": cfg.byok_model,
            "byok_has_api_key": bool(byok_key),
            "byok_allow_local_ollama": cfg.byok_allow_local_ollama,
            "promo": promo,
            "byok_providers": _cloud_advisor.ALLOWED_BYOK_PROVIDERS,
        }

    @router.get("/api/workbench/advisor/cloud/jobs/{job_token}")
    def api_advisor_cloud_poll_job(
        job_token: str,
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_not_demo(viewer)
        if viewer.auth_method != "session" or viewer.read_only_token or viewer.role == "sales":
            raise HTTPException(404, "任务不存在")
        response.headers["Cache-Control"] = "no-store"
        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            cfg = _cloud_advisor.load_cloud_advisor_config(session, viewer.tenant_id)
            try:
                return _cloud_advisor.poll_cloud_advisor_job(
                    session,
                    viewer=viewer,
                    cfg=cfg,
                    job_token=job_token,
                    config_dir=config_dir,
                )
            except _cloud_advisor.CloudAdvisorError as exc:
                raise HTTPException(exc.status_code, exc.message) from None

    @router.post("/api/workbench/advisor/cloud/activate")
    def api_advisor_cloud_activate(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: CloudAdvisorActivateRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_write_allowed(request, viewer)
        require_roles(viewer, frozenset({"boss", "admin"}), label="激活云端专家智囊团")
        if viewer.auth_method != "session":
            raise HTTPException(403, "仅限网页登录会话执行激活操作")
        response.headers["Cache-Control"] = "no-store"
        promo = _cloud_advisor.load_advisor_channel_promo()
        eff_base = body.cloud_base_url.strip() or str(promo.get("cloud_base_url") or "")
        if not eff_base:
            raise HTTPException(400, "尚未配置云端服务地址，请联系新经销官方客服或核对安装包配置")
        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            try:
                return _cloud_advisor.activate_cloud_advisor(
                    session,
                    tenant_id=viewer.tenant_id,
                    actor_user_id=viewer.user_id,
                    activation_code=body.activation_code,
                    cloud_base_url=eff_base,
                    consent_accepted=body.consent_accepted,
                    display_label=body.display_label,
                    config_dir=config_dir,
                )
            except _cloud_advisor.CloudAdvisorError as exc:
                raise HTTPException(exc.status_code, exc.message) from None

    @router.post("/api/workbench/advisor/cloud/redeem")
    def api_advisor_cloud_redeem(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: CloudAdvisorRedeemRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_write_allowed(request, viewer)
        require_roles(viewer, frozenset({"boss", "admin"}), label="兑换云端专家积分充值码")
        if viewer.auth_method != "session":
            raise HTTPException(403, "仅限网页登录会话执行充值操作")
        response.headers["Cache-Control"] = "no-store"
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            cfg = _cloud_advisor.load_cloud_advisor_config(session, viewer.tenant_id)
        try:
            return _cloud_advisor.redeem_cloud_topup(
                cfg, topup_code=body.topup_code, config_dir=config_dir
            )
        except _cloud_advisor.CloudAdvisorError as exc:
            raise HTTPException(exc.status_code, exc.message) from None

    @router.post("/api/workbench/advisor/cloud/settings")
    def api_advisor_cloud_settings(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: CloudAdvisorSettingsRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_write_allowed(request, viewer)
        require_roles(viewer, frozenset({"boss", "admin"}), label="修改云端专家参谋配置")
        if viewer.auth_method != "session":
            raise HTTPException(403, "仅限网页登录会话修改配置")
        response.headers["Cache-Control"] = "no-store"
        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            updated = _cloud_advisor.save_cloud_advisor_settings(
                session,
                tenant_id=viewer.tenant_id,
                actor_user_id=viewer.user_id,
                cloud_enabled=body.cloud_enabled,
                cloud_sensitive_signal_waiver=body.cloud_sensitive_signal_waiver,
                allowed_roles=list(body.allowed_roles) if body.allowed_roles is not None else None,
                per_user_daily_credit_cap=body.per_user_daily_credit_cap,
            )
        return {
            "cloud_enabled": updated.cloud_enabled,
            "cloud_sensitive_signal_waiver": updated.cloud_sensitive_signal_waiver,
            "allowed_roles": list(updated.allowed_roles),
            "per_user_daily_credit_cap": updated.per_user_daily_credit_cap,
        }

    @router.post("/api/workbench/advisor/cloud/byok")
    def api_advisor_cloud_byok(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: CloudAdvisorByokRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_write_allowed(request, viewer)
        require_roles(viewer, frozenset({"boss", "admin"}), label="配置自有大模型（BYOK）")
        if viewer.auth_method != "session":
            raise HTTPException(403, "仅限网页登录会话配置自有大模型")
        response.headers["Cache-Control"] = "no-store"
        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            try:
                return _cloud_advisor.save_byok_config(
                    session,
                    tenant_id=viewer.tenant_id,
                    actor_user_id=viewer.user_id,
                    enabled=body.enabled,
                    provider=body.provider,
                    base_url=body.base_url,
                    model=body.model,
                    api_key=body.api_key,
                    allow_local_ollama=body.allow_local_ollama,
                    allow_freeform_ollama=body.allow_freeform_ollama,
                    allow_loopback_under_zero_egress=body.allow_loopback_under_zero_egress,
                    config_dir=config_dir,
                )
            except _cloud_advisor.CloudAdvisorError as exc:
                raise HTTPException(exc.status_code, exc.message) from None

    @router.post("/api/workbench/advisor/cloud/byok-test")
    def api_advisor_cloud_byok_test(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: CloudAdvisorByokTestRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_write_allowed(request, viewer)
        require_roles(viewer, frozenset({"boss", "admin"}), label="测试自有大模型连通性")
        if viewer.auth_method != "session":
            raise HTTPException(403, "仅限网页登录会话测试自有大模型")
        response.headers["Cache-Control"] = "no-store"
        preset = _cloud_advisor.ALLOWED_BYOK_PROVIDERS.get(body.provider, {})
        eff_url = body.base_url.strip() or preset.get("base_url", "")
        eff_model = body.model.strip() or preset.get("default_model", "")
        return _cloud_advisor.test_byok_connection(
            tenant_id=viewer.tenant_id,
            base_url=eff_url,
            model=eff_model,
            api_key=body.api_key,
            allow_local_ollama=body.allow_local_ollama,
            allow_loopback_under_zero_egress=body.allow_loopback_under_zero_egress,
            config_dir=config_dir,
        )

    register_module_routes(
        router,
        local_identity=local_identity,
        resolve_filters_fn=_resolve_from_query,
        config_dir=config_dir,
    )

    return router
