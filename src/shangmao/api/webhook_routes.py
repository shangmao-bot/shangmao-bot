"""企微 / 飞书 / 钉钉群机器人早晚报订阅与测试推送路由（V21-WO-11，仅限 boss/admin）。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, ConfigDict, Field

from shangmao.api.cockpit_auth import (
    BOSS_ADMIN_ROLES,
    ViewerContext,
    require_not_demo,
    require_roles,
    require_same_origin,
    resolve_viewer,
)
from shangmao.auth.network_info import load_remote_access_config
from shangmao.db.engine import app_engine
from shangmao.db.session import rls_session
from shangmao.im.webhooks import (
    ALLOWED_WEBHOOK_HOSTS_BY_CHANNEL,
    AUDIENCE_LABELS_ZH,
    CHANNEL_LABELS_ZH,
    AudienceLevel,
    WebhookChannel,
    WebhookSsrfError,
    WebhookValidationError,
    build_group_brief,
    create_webhook_subscription,
    delete_webhook_subscription,
    deliver_webhook_brief,
    get_webhook_subscription,
    list_webhook_delivery_logs,
    list_webhook_subscriptions,
    update_webhook_subscription,
)
from shangmao.security.egress import is_zero_egress_locked

LocalCredentials = Annotated[HTTPBasicCredentials | None, Depends(HTTPBasic(auto_error=False))]
_NO_STORE_HEADERS = {"Cache-Control": "no-store, private", "Pragma": "no-cache"}


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreateWebhookRequest(_StrictModel):
    name: str = Field(min_length=1, max_length=80)
    channel: WebhookChannel
    webhook_url: str = Field(min_length=12, max_length=512)
    sign_secret: str = Field(default="", max_length=256)
    audience_level: AudienceLevel = "executive"
    schedule_kind: Literal["morning", "evening", "both", "manual"] = "both"
    morning_time: str = Field(default="08:30", pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
    evening_time: str = Field(default="20:30", pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
    cockpit_base_url: str = Field(default="", max_length=256)


class UpdateWebhookRequest(_StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    webhook_url: str | None = Field(default=None, min_length=12, max_length=512)
    sign_secret: str | None = Field(default=None, max_length=256)
    audience_level: AudienceLevel | None = None
    schedule_kind: Literal["morning", "evening", "both", "manual"] | None = None
    morning_time: str | None = Field(default=None, pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
    evening_time: str | None = Field(default=None, pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
    cockpit_base_url: str | None = Field(default=None, max_length=256)
    is_enabled: bool | None = None


class TestWebhookRequest(_StrictModel):
    report_date: date | None = None


def _today_shanghai() -> date:
    return datetime.now(ZoneInfo("Asia/Shanghai")).date()


def build_webhook_router(
    *,
    config_dir: Path | None = None,
    local_identity: tuple[str, str, str] | None = None,
    http_client_factory: Callable[[], Any] | None = None,
) -> APIRouter:
    """构建群机器人早晚报订阅与测试推送路由（仅非 Demo 老板/管理员）。"""
    router = APIRouter()

    def _require_admin(
        request: Request,
        credentials: LocalCredentials,
        *,
        demo: int,
        is_write: bool,
    ) -> ViewerContext:
        if is_write:
            require_same_origin(request, require_csrf_header=True)
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_not_demo(viewer, label="群机器人早晚报推送配置")
        require_roles(viewer, BOSS_ADMIN_ROLES, label="群机器人早晚报推送配置")
        return viewer

    @router.get("/api/admin/webhooks")
    def api_list_webhooks(
        request: Request,
        credentials: LocalCredentials,
        log_limit: int = Query(default=30, ge=1, le=200),
        demo: int = 0,
    ) -> JSONResponse:
        viewer = _require_admin(request, credentials, demo=demo, is_write=False)
        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine(), read_only=True
        ) as session:
            subs = list_webhook_subscriptions(session, tenant_id=viewer.tenant_id)
            logs = list_webhook_delivery_logs(
                session, tenant_id=viewer.tenant_id, limit=log_limit
            )
        remote_cfg = load_remote_access_config(config_dir)
        return JSONResponse(
            content={
                "tenant_id": viewer.tenant_id,
                "subscriptions": [s.to_public_dict() for s in subs],
                "logs": logs,
                "channels": [
                    {
                        "id": cid,
                        "label": CHANNEL_LABELS_ZH[cid],
                        "allowed_hosts": sorted(ALLOWED_WEBHOOK_HOSTS_BY_CHANNEL[cid]),
                    }
                    for cid in ("wecom_webhook", "feishu_webhook", "dingtalk_webhook")
                ],
                "audiences": [
                    {"id": aid, "label": AUDIENCE_LABELS_ZH[aid]}
                    for aid in ("executive", "sales_team")
                ],
                "default_cockpit_base_url": remote_cfg.public_base_url or "http://127.0.0.1:8000",
            },
            headers=_NO_STORE_HEADERS,
        )

    @router.post("/api/admin/webhooks", status_code=201)
    def api_create_webhook(
        request: Request,
        body: CreateWebhookRequest,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> JSONResponse:
        viewer = _require_admin(request, credentials, demo=demo, is_write=True)
        actor = viewer.username or viewer.user_id
        try:
            with rls_session(
                viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
            ) as session:
                sub = create_webhook_subscription(
                    session,
                    tenant_id=viewer.tenant_id,
                    name=body.name,
                    channel=body.channel,
                    webhook_url=body.webhook_url,
                    sign_secret=body.sign_secret,
                    audience_level=body.audience_level,
                    schedule_kind=body.schedule_kind,
                    morning_time=body.morning_time,
                    evening_time=body.evening_time,
                    cockpit_base_url=body.cockpit_base_url,
                    created_by=actor,
                )
        except (WebhookSsrfError, WebhookValidationError) as exc:
            raise HTTPException(422, str(exc)) from None
        return JSONResponse(
            status_code=201,
            content={"ok": True, "subscription": sub.to_public_dict()},
            headers=_NO_STORE_HEADERS,
        )

    @router.patch("/api/admin/webhooks/{subscription_id}")
    def api_update_webhook(
        subscription_id: int,
        request: Request,
        body: UpdateWebhookRequest,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> JSONResponse:
        viewer = _require_admin(request, credentials, demo=demo, is_write=True)
        try:
            with rls_session(
                viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
            ) as session:
                sub = update_webhook_subscription(
                    session,
                    tenant_id=viewer.tenant_id,
                    subscription_id=subscription_id,
                    name=body.name,
                    webhook_url=body.webhook_url,
                    sign_secret=body.sign_secret,
                    audience_level=body.audience_level,
                    schedule_kind=body.schedule_kind,
                    morning_time=body.morning_time,
                    evening_time=body.evening_time,
                    cockpit_base_url=body.cockpit_base_url,
                    is_enabled=body.is_enabled,
                )
        except (WebhookSsrfError, WebhookValidationError) as exc:
            raise HTTPException(422, str(exc)) from None
        if sub is None:
            raise HTTPException(404, "未找到指定的群机器人订阅")
        return JSONResponse(
            content={"ok": True, "subscription": sub.to_public_dict()},
            headers=_NO_STORE_HEADERS,
        )

    @router.delete("/api/admin/webhooks/{subscription_id}")
    def api_delete_webhook(
        subscription_id: int,
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> JSONResponse:
        viewer = _require_admin(request, credentials, demo=demo, is_write=True)
        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            deleted = delete_webhook_subscription(
                session, tenant_id=viewer.tenant_id, subscription_id=subscription_id
            )
        if not deleted:
            raise HTTPException(404, "未找到指定的群机器人订阅")
        return JSONResponse(
            content={"ok": True, "subscription_id": subscription_id},
            headers=_NO_STORE_HEADERS,
        )

    @router.post("/api/admin/webhooks/{subscription_id}/test")
    def api_test_webhook(
        subscription_id: int,
        request: Request,
        credentials: LocalCredentials,
        body: TestWebhookRequest | None = None,
        demo: int = 0,
    ) -> JSONResponse:
        viewer = _require_admin(request, credentials, demo=demo, is_write=True)
        actor = viewer.username or viewer.user_id
        r_date = (body.report_date if body is not None else None) or _today_shanghai()
        remote_cfg = load_remote_access_config(config_dir)
        fallback_base = remote_cfg.public_base_url or "http://127.0.0.1:8000"

        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine(), read_only=True
        ) as ro_session:
            sub = get_webhook_subscription(
                ro_session, tenant_id=viewer.tenant_id, subscription_id=subscription_id
            )
            if sub is None:
                raise HTTPException(404, "未找到指定的群机器人订阅")
            brief = build_group_brief(
                ro_session,
                tenant_id=viewer.tenant_id,
                actor_user_id=actor,
                report_kind="test",
                report_date=r_date,
                audience_level=sub.audience_level,
                cockpit_base_url=sub.cockpit_base_url or fallback_base,
            )

        locked, _ = is_zero_egress_locked(viewer.tenant_id, config_dir)
        client = (
            http_client_factory()
            if (http_client_factory is not None and not locked)
            else None
        )
        try:
            with rls_session(
                viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
            ) as wr_session:
                outcome = deliver_webhook_brief(
                    wr_session,
                    sub,
                    brief,
                    triggered_by=f"manual_test:{actor}",
                    http_client=client,
                    backoff_seconds=0.0 if client is not None else 0.5,
                    config_dir=config_dir,
                )
        finally:
            if client is not None and hasattr(client, "close"):
                client.close()

        return JSONResponse(
            content={
                "ok": outcome.status == "sent",
                "outcome": outcome.to_dict(),
                "brief_preview": {
                    "title": brief.title,
                    "highlights": list(brief.highlights),
                    "footnote": brief.footnote,
                },
            },
            headers=_NO_STORE_HEADERS,
        )

    return router


__all__ = ["build_webhook_router"]
