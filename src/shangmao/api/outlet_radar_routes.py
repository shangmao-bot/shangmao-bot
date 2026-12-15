"""老板专属「售点雷达与五大清单」及云端专家诊断 API 路由（V22-WO-04）。

权限与业务红线：
- 严禁给业务员提供按钮、弹窗、屏蔽、激活或成本/毛利诊断入口；
- 业务员主动查询清单接口时仅受 PostgreSQL FORCE RLS 约束看到本人片区的 sales_safe 非成本摘要；
- 老板与管理岗可刷新清单、轻量屏蔽（“以后不看”）、调用四账归因/资金止血并一键转入 /v2 闭环。
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from shangmao.actions.loop import create_or_reuse_action_from_signal, upsert_signal_event
from shangmao.api.cockpit_auth import (
    BOSS_ADMIN_ROLES,
    ViewerContext,
    build_login_redirect,
    needs_login_redirect,
    require_not_demo,
    require_roles,
    require_same_origin,
    resolve_viewer,
)
from shangmao.api.legal import render_agpl_footer_html
from shangmao.config import config_directory
from shangmao.db.engine import app_engine
from shangmao.db.session import rls_session
from shangmao.geo import doctor_check_amap
from shangmao.remote_brain import (
    RemoteBrainClient,
    RemoteBrainEgressError,
    RemoteBrainOfflineError,
    RemoteBrainResponseError,
    RemoteBrainUrlError,
    invoke_bleed_stop_diagnosis,
    invoke_churn_diagnosis,
    is_zero_egress_locked,
    load_remote_brain_config,
    refresh_opportunities_with_brain,
    save_remote_brain_config,
    validate_cloud_base_url,
)
from shangmao.sales.local_fallback_lists import (
    DismissReason,
    ListType,
    dismiss_opportunity,
    query_latest_opportunity_list,
)

LocalCredentials = Annotated[HTTPBasicCredentials | None, Depends(HTTPBasic(auto_error=False))]
_NO_STORE_HEADERS = {"Cache-Control": "no-store, private", "Pragma": "no-cache"}
_MGMT_RADAR_ROLES: frozenset[str] = frozenset({"boss", "admin", "ops", "finance"})
_FIN_RADAR_ROLES: frozenset[str] = frozenset({"boss", "admin", "finance"})
_BOSS_OPS_ROLES: frozenset[str] = frozenset({"boss", "admin", "ops"})
_STATIC_RADAR_HTML = Path(__file__).parent / "static" / "radar" / "index.html"


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DismissOpportunityRequest(_StrictModel):
    list_type: ListType
    entity_key: str = Field(min_length=2, max_length=128)
    reason_code: DismissReason
    note: str = Field(default="", max_length=200)
    pause_days: int | None = Field(default=None, ge=1, le=365)


class ActivateBrainRequest(_StrictModel):
    cloud_base_url: str = Field(min_length=8, max_length=256)
    activation_code: str = Field(min_length=8, max_length=128)
    instance_label: str = Field(default="dealer", pattern=r"^[A-Za-z0-9_-]{2,40}$")


class RefreshRadarRequest(_StrictModel):
    as_of_date: date | None = None


class ChurnDiagnoseRequest(_StrictModel):
    customer_id: int = Field(ge=1)
    as_of_date: date | None = None


class BleedStopDiagnoseRequest(_StrictModel):
    as_of_date: date | None = None


class AdoptToV2Request(_StrictModel):
    kind: Literal["churn", "gap_sell", "bleed_stop"]
    title: str = Field(min_length=2, max_length=120)
    detail: str = Field(min_length=2, max_length=400)
    customer_id: int | None = Field(default=None, ge=1)
    due_days: int = Field(default=14, ge=1, le=60)


def _today_shanghai() -> date:
    return datetime.now(ZoneInfo("Asia/Shanghai")).date()


def build_outlet_radar_router(
    *,
    config_dir: Path | None = None,
    local_identity: tuple[str, str, str] | None = None,
    brain_http_client_factory: Callable[[], Any] | None = None,
) -> APIRouter:
    router = APIRouter()

    def _resolve(
        request: Request,
        credentials: LocalCredentials,
        *,
        demo: int,
        allowed_roles: frozenset[str] | None = None,
        is_write: bool = False,
    ) -> ViewerContext:
        ctx = resolve_viewer(
            request,
            demo=demo,
            credentials=credentials,
            local_identity=local_identity,
        )
        if allowed_roles is not None:
            require_roles(ctx, allowed_roles)
        if is_write:
            require_not_demo(ctx)
            require_same_origin(request)
        return ctx

    def _default_radar_as_of(session: Any, tenant_id: str) -> date:
        """默认截至日优先取企业最新确认销售单日，避免账期远落后于系统日期时抓空。"""
        max_bd = session.scalar(
            text(
                "SELECT MAX(business_date) FROM std_sales_orders"
                " WHERE tenant_id = :tid"
                "   AND NOT is_reversal"
                "   AND COALESCE(order_status, 'confirmed') = 'confirmed'"
            ),
            {"tid": tenant_id},
        )
        if isinstance(max_bd, date):
            return max_bd
        if isinstance(max_bd, str) and max_bd:
            return date.fromisoformat(max_bd[:10])
        return _today_shanghai()

    @router.get("/radar", response_class=HTMLResponse)
    def radar_page(
        request: Request,
        credentials: LocalCredentials,
        demo: int = Query(default=0),
    ) -> Response:
        if needs_login_redirect(request, credentials, local_identity, demo=demo):
            return build_login_redirect(request, fallback_path="/radar")
        from shangmao.api.cockpit_assets import inject_cockpit_asset_versions

        html = _STATIC_RADAR_HTML.read_text(encoding="utf-8")
        html = html.replace("<!--AGPL_FOOTER-->", render_agpl_footer_html())
        html = inject_cockpit_asset_versions(html)
        return HTMLResponse(content=html, headers=_NO_STORE_HEADERS)

    @router.get("/api/workbench/radar/summary")
    def radar_summary(
        request: Request,
        credentials: LocalCredentials,
        demo: int = Query(default=0),
    ) -> JSONResponse:
        ctx = _resolve(request, credentials, demo=demo)
        folder = config_directory(config_dir)
        locked, lock_reason = is_zero_egress_locked(ctx.tenant_id, folder)
        amap_info = doctor_check_amap()
        is_mgmt = ctx.role in _MGMT_RADAR_ROLES
        is_sales = ctx.role == "sales"
        sh_today = "(CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Shanghai')::date"

        with rls_session(ctx.tenant_id, ctx.user_id, ctx.role, engine=app_engine()) as session:
            brain_cfg = (
                load_remote_brain_config(session, ctx.tenant_id)
                if ctx.role in BOSS_ADMIN_ROLES
                else None
            )
            dismiss_clause = (
                """
                      AND NOT EXISTS (
                          SELECT 1 FROM opportunity_dismissals d
                          WHERE d.tenant_id = s.tenant_id
                            AND d.list_type = s.list_type
                            AND d.entity_key = s.entity_key
                            AND (d.expires_at IS NULL OR d.expires_at > now())
                      )
                """
                if not is_sales
                else ""
            )
            sales_scope_clause = (
                f"""
                      AND s.sensitivity_tier = 'sales_safe'
                      AND (
                          s.assigned_sales_rep_id = current_setting('app.user_id', true)
                          OR (
                              s.customer_id IS NOT NULL
                              AND EXISTS (
                                  SELECT 1 FROM std_assignments a
                                  WHERE a.tenant_id = s.tenant_id
                                    AND a.customer_id = s.customer_id
                                    AND a.rep_user_id = current_setting('app.user_id', true)
                                    AND a.assignment_source IN ('erp_master', 'admin_grant')
                                    AND a.valid_from <= {sh_today}
                                    AND (a.valid_to IS NULL OR a.valid_to >= {sh_today})
                              )
                          )
                      )
                """
                if is_sales
                else ""
            )
            sales_list_filter = (
                " AND s.list_type IN ('gap_sell', 'brand_dist', 'restock_due', 'churn_alert')"
                if is_sales
                else ""
            )
            sales_batch_filter = (
                " AND b.list_type IN ('gap_sell', 'brand_dist', 'restock_due', 'churn_alert')"
                if is_sales
                else ""
            )
            counts_rows = session.execute(
                text(
                    f"""
                    WITH legacy_untracked AS (
                        SELECT DISTINCT ON (s.list_type, s.batch_id)
                               s.list_type, s.batch_id, s.as_of_date, s.created_at,
                               s.run_mode, s.engine_version, 1 AS src_priority
                        FROM sales_opportunity_snapshots s
                        WHERE s.tenant_id = :tid
                          {sales_list_filter}
                          AND NOT EXISTS (
                              SELECT 1 FROM sales_opportunity_batches bx
                              WHERE bx.tenant_id = s.tenant_id
                                AND bx.list_type = s.list_type
                                AND bx.batch_id = s.batch_id
                          )
                        ORDER BY s.list_type, s.batch_id, s.created_at DESC
                    ),
                    combined_sources AS (
                        SELECT b.list_type, b.batch_id, b.as_of_date, b.created_at,
                               b.run_mode, b.engine_version, 0 AS src_priority
                        FROM sales_opportunity_batches b
                        WHERE b.tenant_id = :tid
                          AND b.status = 'succeeded'
                          {sales_batch_filter}
                        UNION ALL
                        SELECT list_type, batch_id, as_of_date, created_at,
                               run_mode, engine_version, src_priority
                        FROM legacy_untracked
                    ),
                    latest_per_type AS (
                        SELECT DISTINCT ON (list_type)
                               list_type, batch_id, as_of_date, run_mode, engine_version
                        FROM combined_sources
                        ORDER BY list_type, as_of_date DESC, created_at DESC, src_priority ASC
                    )
                    SELECT l.list_type, l.as_of_date, l.run_mode, l.engine_version,
                           COUNT(s.snapshot_id) AS cnt
                    FROM latest_per_type l
                    LEFT JOIN sales_opportunity_snapshots s
                      ON s.tenant_id = :tid
                     AND s.list_type = l.list_type
                     AND s.batch_id = l.batch_id
                     {dismiss_clause}
                     {sales_scope_clause}
                    GROUP BY l.list_type, l.as_of_date, l.run_mode, l.engine_version
                    """
                ),
                {"tid": ctx.tenant_id},
            ).all()

            if is_sales:
                store_total = int(
                    session.execute(
                        text(
                            "SELECT COUNT(*) FROM std_customers c"
                            " WHERE c.tenant_id = :tid"
                            " AND c.customer_role IN ('terminal', 'sub_distributor')"
                            " AND c.customer_id IN (SELECT fn_sales_visible_customer_ids())"
                        ),
                        {"tid": ctx.tenant_id},
                    ).scalar_one()
                )
            else:
                store_total = int(
                    session.execute(
                        text(
                            "SELECT COUNT(*) FROM std_customers"
                            " WHERE tenant_id = :tid"
                            " AND customer_role IN ('terminal', 'sub_distributor')"
                        ),
                        {"tid": ctx.tenant_id},
                    ).scalar_one()
                )
            prospect_sales_clause = (
                " AND assigned_sales_rep_id = current_setting('app.user_id', true)"
                if is_sales
                else ""
            )
            prospect_total = int(
                session.execute(
                    text(
                        "SELECT COUNT(*) FROM mkt_prospect_outlets"
                        " WHERE tenant_id = :tid AND boss_status = 'active'"
                        f"{prospect_sales_clause}"
                    ),
                    {"tid": ctx.tenant_id},
                ).scalar_one()
            )
            cutoff = session.execute(
                text(
                    "SELECT MAX(data_cutoff_at) FROM sync_batches WHERE tenant_id = :tid"
                ),
                {"tid": ctx.tenant_id},
            ).scalar_one()

        list_counts: dict[str, int] = {
            "high_pot_prospect": 0,
            "high_pot_existing": 0,
            "gap_sell": 0,
            "brand_dist": 0,
            "restock_due": 0,
            "churn_alert": 0,
        }
        run_mode = "local_fallback"
        as_of_str: str | None = None
        engine_ver: str | None = None
        for ltype, as_of_d, rmode, ever, cnt in counts_rows:
            list_counts[str(ltype)] = int(cnt or 0)
            if rmode == "full_cloud" or (rmode == "erp_cloud" and run_mode == "local_fallback"):
                run_mode = str(rmode)
            if as_of_d is not None and (as_of_str is None or as_of_d.isoformat() > as_of_str):
                as_of_str = as_of_d.isoformat()
            if ever:
                engine_ver = str(ever)

        return JSONResponse(
            headers=_NO_STORE_HEADERS,
            content={
                "role": ctx.role,
                "is_demo": ctx.is_demo,
                "data_scope_note": (
                    "业务员仅返回本人片区可见统计，不暴露全公司或他区门店/机会数据"
                    if is_sales
                    else "管理岗可见全公司统计"
                ),
                "run_mode": run_mode,
                "as_of_date": as_of_str,
                "engine_version": engine_ver,
                "data_cutoff_at": cutoff.isoformat() if cutoff is not None else None,
                "amap_configured": bool(amap_info["amap_configured"]),
                "zero_egress_locked": locked,
                "zero_egress_reason": lock_reason,
                "cloud_enabled": bool(brain_cfg and brain_cfg.get("is_enabled")),
                "cloud_instance_id": (brain_cfg or {}).get("instance_id", ""),
                "funnel": {
                    "existing_stores": store_total,
                    "blank_prospects": prospect_total,
                    "scope": "own_territory" if is_sales else "company",
                },
                "list_counts": list_counts,
                "capabilities": {
                    "can_manage_radar": is_mgmt,
                    "can_refresh": ctx.role in _BOSS_OPS_ROLES and not ctx.is_demo,
                    "can_dismiss": ctx.role in _BOSS_OPS_ROLES and not ctx.is_demo,
                    "can_activate_cloud": ctx.role in BOSS_ADMIN_ROLES and not ctx.is_demo,
                    "can_diagnose_churn": is_mgmt,
                    "can_diagnose_bleed_stop": ctx.role in _FIN_RADAR_ROLES,
                    "can_adopt_to_v2": ctx.role in BOSS_ADMIN_ROLES and not ctx.is_demo,
                    "can_adopt_gap_sell_to_v2": ctx.role in _BOSS_OPS_ROLES and not ctx.is_demo,
                },
            },
        )

    @router.get("/api/workbench/radar/lists/{list_type}")
    def radar_list(
        list_type: ListType,
        request: Request,
        credentials: LocalCredentials,
        demo: int = Query(default=0),
        region: str | None = Query(default=None),
        sales_rep_id: str | None = Query(default=None),
        product_id: int | None = Query(default=None),
        limit: int = Query(default=200, ge=1, le=500),
    ) -> JSONResponse:
        ctx = _resolve(request, credentials, demo=demo)
        with rls_session(ctx.tenant_id, ctx.user_id, ctx.role, engine=app_engine()) as session:
            data = query_latest_opportunity_list(
                session,
                ctx.tenant_id,
                list_type=list_type,
                region=region,
                sales_rep_id=sales_rep_id,
                product_id=product_id,
                limit=limit,
            )
        return JSONResponse(headers=_NO_STORE_HEADERS, content=data)

    @router.post("/api/workbench/radar/refresh")
    def radar_refresh(
        body: RefreshRadarRequest,
        request: Request,
        credentials: LocalCredentials,
        demo: int = Query(default=0),
    ) -> JSONResponse:
        ctx = _resolve(
            request, credentials, demo=demo, allowed_roles=_BOSS_OPS_ROLES, is_write=True
        )
        folder = config_directory(config_dir)
        http_cli = brain_http_client_factory() if brain_http_client_factory is not None else None
        with rls_session(ctx.tenant_id, ctx.user_id, ctx.role, engine=app_engine()) as session:
            as_of = body.as_of_date or _default_radar_as_of(session, ctx.tenant_id)
            res = refresh_opportunities_with_brain(
                session,
                ctx.tenant_id,
                as_of,
                config_dir=folder,
                http_client=http_cli,
            )
        return JSONResponse(headers=_NO_STORE_HEADERS, content=res)

    @router.post("/api/workbench/radar/dismiss")
    def radar_dismiss(
        body: DismissOpportunityRequest,
        request: Request,
        credentials: LocalCredentials,
        demo: int = Query(default=0),
    ) -> JSONResponse:
        ctx = _resolve(
            request, credentials, demo=demo, allowed_roles=_BOSS_OPS_ROLES, is_write=True
        )
        with rls_session(ctx.tenant_id, ctx.user_id, ctx.role, engine=app_engine()) as session:
            did = dismiss_opportunity(
                session,
                ctx.tenant_id,
                list_type=body.list_type,
                entity_key=body.entity_key,
                reason_code=body.reason_code,
                dismissed_by=ctx.user_id,
                note=body.note,
                pause_days=body.pause_days,
            )
        return JSONResponse(headers=_NO_STORE_HEADERS, content={"ok": True, "dismissal_id": did})

    @router.post("/api/workbench/radar/activate")
    def radar_activate_cloud(
        body: ActivateBrainRequest,
        request: Request,
        credentials: LocalCredentials,
        demo: int = Query(default=0),
    ) -> JSONResponse:
        ctx = _resolve(
            request, credentials, demo=demo, allowed_roles=BOSS_ADMIN_ROLES, is_write=True
        )
        try:
            cloud_base_url = validate_cloud_base_url(body.cloud_base_url)
        except RemoteBrainUrlError as exc:
            raise HTTPException(422, str(exc)) from None
        folder = config_directory(config_dir)
        key_path = folder / "keys" / f"{ctx.tenant_id}_remote_brain_ed25519.key"
        http_cli = brain_http_client_factory() if brain_http_client_factory is not None else None
        client = RemoteBrainClient(
            tenant_id=ctx.tenant_id, config_dir=folder, http_client=http_cli
        )
        try:
            act = client.activate(
                base_url=cloud_base_url,
                activation_code=body.activation_code,
                key_path=key_path,
                instance_label=body.instance_label,
            )
        except RemoteBrainResponseError:
            raise HTTPException(502, "云端返回激活响应格式异常") from None
        except (RemoteBrainOfflineError, RemoteBrainEgressError) as exc:
            raise HTTPException(400, str(exc)) from None

        with rls_session(ctx.tenant_id, ctx.user_id, ctx.role, engine=app_engine()) as session:
            save_remote_brain_config(
                session,
                ctx.tenant_id,
                cloud_base_url=cloud_base_url,
                instance_id=str(act["instance_id"]),
                pubkey_fingerprint=str(act["pubkey_fingerprint"]),
                key_file_ref=str(key_path),
                is_enabled=True,
                updated_by=ctx.user_id,
                last_engine_version=str(act.get("engine_version", "")),
            )
        return JSONResponse(
            headers=_NO_STORE_HEADERS,
            content={
                "ok": True,
                "instance_id": act["instance_id"],
                "engine_version": act.get("engine_version", ""),
            },
        )

    @router.post("/api/workbench/radar/diagnose/churn")
    def radar_diagnose_churn(
        body: ChurnDiagnoseRequest,
        request: Request,
        credentials: LocalCredentials,
        demo: int = Query(default=0),
    ) -> JSONResponse:
        ctx = _resolve(
            request, credentials, demo=demo, allowed_roles=_MGMT_RADAR_ROLES, is_write=False
        )
        require_same_origin(request)
        folder = config_directory(config_dir)
        http_cli = brain_http_client_factory() if brain_http_client_factory is not None else None
        with rls_session(ctx.tenant_id, ctx.user_id, ctx.role, engine=app_engine()) as session:
            as_of = body.as_of_date or _default_radar_as_of(session, ctx.tenant_id)
            try:
                res = invoke_churn_diagnosis(
                    session,
                    ctx.tenant_id,
                    customer_id=body.customer_id,
                    caller_role=ctx.role,
                    as_of=as_of,
                    config_dir=folder,
                    http_client=http_cli,
                )
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from None
        return JSONResponse(headers=_NO_STORE_HEADERS, content=res)

    @router.post("/api/workbench/radar/diagnose/bleed-stop")
    def radar_diagnose_bleed_stop(
        body: BleedStopDiagnoseRequest,
        request: Request,
        credentials: LocalCredentials,
        demo: int = Query(default=0),
    ) -> JSONResponse:
        ctx = _resolve(
            request, credentials, demo=demo, allowed_roles=_FIN_RADAR_ROLES, is_write=False
        )
        require_same_origin(request)
        folder = config_directory(config_dir)
        http_cli = brain_http_client_factory() if brain_http_client_factory is not None else None
        with rls_session(ctx.tenant_id, ctx.user_id, ctx.role, engine=app_engine()) as session:
            as_of = body.as_of_date or _default_radar_as_of(session, ctx.tenant_id)
            res = invoke_bleed_stop_diagnosis(
                session,
                ctx.tenant_id,
                caller_role=ctx.role,
                as_of=as_of,
                config_dir=folder,
                http_client=http_cli,
            )
        return JSONResponse(headers=_NO_STORE_HEADERS, content=res)

    @router.post("/api/workbench/radar/adopt-to-v2")
    def radar_adopt_to_v2(
        body: AdoptToV2Request,
        request: Request,
        credentials: LocalCredentials,
        demo: int = Query(default=0),
    ) -> JSONResponse:
        allowed_adopt_roles = (
            _BOSS_OPS_ROLES if body.kind == "gap_sell" else BOSS_ADMIN_ROLES
        )
        ctx = _resolve(
            request, credentials, demo=demo, allowed_roles=allowed_adopt_roles, is_write=True
        )
        as_of = _today_shanghai()
        due = as_of + timedelta(days=body.due_days)
        if body.kind == "churn":
            sig_code, card_id, opt_id = "S5", "SC-05", "opt_order_and_ar_check"
            ent_type = "customer"
            ent_id = str(body.customer_id or "tenant")
            owner_role: str | None = "boss"
        elif body.kind == "gap_sell":
            sig_code, card_id, opt_id = "S6", "SC-06", "opt_focus_seed_stores"
            ent_type = "customer" if body.customer_id else "tenant"
            ent_id = str(body.customer_id or ctx.tenant_id)
            owner_role = "ops"
        else:
            sig_code, card_id, opt_id = "sf_06", "SC-12", "opt_check_discount_source"
            ent_type = "tenant"
            ent_id = ctx.tenant_id
            owner_role = "boss"

        dedup = f"radar:{body.kind}:{ent_id}"
        idem_key = f"radar:{body.kind}:{ent_id}:{body.customer_id or ''}"
        try:
            with rls_session(ctx.tenant_id, ctx.user_id, ctx.role, engine=app_engine()) as session:
                sig = upsert_signal_event(
                    session,
                    ctx.tenant_id,
                    dedup_key=dedup,
                    signal_code=sig_code,
                    entity_type=ent_type,
                    entity_id=ent_id,
                    severity="high",
                    title=body.title,
                    detail=body.detail,
                    billing_customer_id=body.customer_id,
                    reopen_if_closed=True,
                    preserve_existing_text=True,
                )
                action, reused = create_or_reuse_action_from_signal(
                    session,
                    ctx.tenant_id,
                    signal_id=sig.signal_id,
                    card_id=card_id,
                    selected_option=opt_id,
                    owner_user_id=ctx.user_id,
                    due_date=due,
                    as_of_date=as_of,
                    unlocked_capability_bits=("net_sales_ready", "customer_assignment_ready"),
                    owner_role_override=owner_role,
                    billing_customer_id=body.customer_id,
                    decision_title=body.title,
                    decision_detail=body.detail,
                    source_ref=dedup,
                    idempotency_key=idem_key,
                )
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from None
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        return JSONResponse(
            headers=_NO_STORE_HEADERS,
            content={
                "ok": True,
                "signal_id": sig.signal_id,
                "action_id": action.action_id,
                "reused": reused,
                "v2_url": "/v2",
            },
        )

    return router
