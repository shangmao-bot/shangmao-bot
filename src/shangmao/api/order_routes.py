"""订单分析仅从本机原始批次发起，预览不调用模型，确认仅能消费一次。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, ConfigDict, Field

from shangmao.api import cloud_advisor, order_analysis, order_deepseek
from shangmao.api.cockpit_assets import (
    COCKPIT_BUILD_HEADER,
    build_stale_assets_http_exception,
    is_cockpit_build_current,
)
from shangmao.api.cockpit_auth import (
    BOSS_ADMIN_ROLES,
    ViewerContext,
    require_not_demo,
    require_roles,
    require_same_origin,
    resolve_viewer,
)
from shangmao.auth.sessions import SESSION_COOKIE_NAME
from shangmao.db.session import http_readonly_rls_session, rls_session

Credentials = Annotated[HTTPBasicCredentials | None, Depends(HTTPBasic(auto_error=False))]


class Preview(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    batch_id: int = Field(gt=0, le=2**63 - 1)
    model: Literal["deepseek-flash", "deepseek-v4-pro"]


class Run(Preview):
    confirmation: str = Field(min_length=1, max_length=2048)
    confirm_payment: bool


_DISCLOSURE = (
    "将向 DeepSeek 发送本批逐行序号、业务方向与状态、匿名往来方和商品代号、"
    "收货与结算关系，以及数量与金额的状态（正、零、负、未报）。"
    "不发送具体数值、单号、真实名称、备注或 ERP 凭据。"
    "服务商可能按其隐私政策使用输入和输出改进模型。"
    "由本企业的 DeepSeek 账号付费，本次授权仅限这一批和所选模型。"
)


def register_order_routes(
    router: APIRouter,
    *,
    config_dir: Path | None,
    local_identity: tuple[str, str, str] | None,
) -> None:
    def authorize(
        request: Request,
        response: Response,
        credentials: Credentials,
        demo: int = 0,
        role_lens: str | None = None,
    ) -> ViewerContext:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_not_demo(viewer, label="订单分析")
        require_roles(viewer, BOSS_ADMIN_ROLES, label="订单分析")
        if (
            viewer.auth_method != "session"
            or viewer.read_only_token
            or viewer.must_change_password
            or (role_lens and role_lens != viewer.role)
        ):
            raise HTTPException(403, "仅限老板或管理员本人网页登录并使用原岗位")
        if request.method != "GET":
            require_same_origin(request, require_csrf_header=True)
            if not is_cockpit_build_current(request.headers.get(COCKPIT_BUILD_HEADER)):
                raise build_stale_assets_http_exception()
        response.headers["Cache-Control"] = "no-store"
        return viewer

    authorized = Depends(authorize)

    @router.get("/api/workbench/order-analysis/batches")
    def batches(viewer: ViewerContext = authorized) -> dict[str, Any]:
        with http_readonly_rls_session(viewer.tenant_id, viewer.user_id, viewer.role) as session:
            data = order_analysis.list_batches(session, viewer.tenant_id)
        return {
            "batches": data,
            "cloud_error": order_deepseek.check_cloud(viewer.tenant_id, config_dir, viewer=viewer),
        }

    def process(body: Preview, request: Request, viewer: ViewerContext) -> dict[str, Any]:
        tenant = viewer.tenant_id
        if isinstance(body, Run) and not body.confirm_payment:
            raise HTTPException(400, "请单独确认本批 DeepSeek 费用")
        identity = order_deepseek.cloud_identity(tenant, config_dir, viewer=viewer)
        if not identity:
            raise HTTPException(403, "禁止外传或官方 DeepSeek 账号未就绪，未发送订单")
        with http_readonly_rls_session(tenant, viewer.user_id, viewer.role) as session:
            batch = order_analysis.read_batch(session, tenant, body.batch_id)
        if not batch.items:
            raise HTTPException(404, "找不到有订单的批次")
        tasks = [item.cloud_task for item in batch.items]
        summary = {
            "model": body.model,
            "batch_id": body.batch_id,
            "orders": batch.orders,
            "lines": batch.lines,
            "items": len(tasks),
        }
        quote = order_deepseek.quote(body.model, tasks)
        # 复用现有短时签名和 PG 唯一核销。独立用途域，问答凭证不能替代本批授权。
        signal = hashlib.sha256(
            json.dumps(
                [
                    "orders-v1",
                    tenant,
                    viewer.role,
                    viewer.user_pk,
                    request.cookies[SESSION_COOKIE_NAME],
                    batch.digest,
                    identity,
                    summary,
                    tasks,
                    quote,
                    _DISCLOSURE,
                ],
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        tier: Literal["standard", "expert"] = (
            "expert" if body.model == "deepseek-v4-pro" else "standard"
        )
        binding: dict[str, Any] = {
            "tenant_id": tenant,
            "user_id": viewer.user_id,
            "principal_id": "order-analysis",
            "message_id": f"batch-{body.batch_id}-{body.model}",
            "signal_hash": signal,
            "config_version": 1,
            "chosen_tier": tier,
            "config_dir": config_dir,
        }
        if not isinstance(body, Run):
            token = cloud_advisor.issue_confirm_token(**binding)
            return {**summary, **quote, "disclosure": _DISCLOSURE, "confirmation": token}
        # 先提交核销，再离开事务推理。超时或失败后不得自动重发、补扣或换模型。
        with rls_session(tenant, viewer.user_id, viewer.role) as session:
            ok, _ = cloud_advisor.verify_and_consume_confirm_token(
                session, token=body.confirmation, req_id=binding["message_id"], **binding
            )
            if not ok:
                raise HTTPException(409, "本批确认已使用、超时或内容已变，请核对后重新预览")
        usage: dict[str, int] = {}
        try:
            predictions, usage = order_deepseek.analyze_cloud(
                tenant, config_dir, body.model, tasks, viewer=viewer, expected_identity=identity
            )
        except Exception:
            # 禁止把请求载荷或模型自由文本作为失败消息透出。
            predictions = []
        return {**summary, **order_analysis.summarize(batch, predictions), "usage": usage}

    @router.post("/api/workbench/order-analysis/preview")
    def preview(
        body: Preview, request: Request, viewer: ViewerContext = authorized
    ) -> dict[str, Any]:
        return process(body, request, viewer)

    @router.post("/api/workbench/order-analysis/run")
    def run(body: Run, request: Request, viewer: ViewerContext = authorized) -> dict[str, Any]:
        return process(body, request, viewer)
