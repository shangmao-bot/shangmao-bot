"""FastAPI 应用：企微回调、鉴权明细页、健康检查。

回调链：验签 -> 身份绑定（im_user_bindings）-> 幂等 -> 留言管道 -> 1 行回执。
明细页：签名链接 + 认证中间件提供的企微身份 -> 绑定身份 -> RLS 会话按权限读取 -> 单次使用留痕。
"""

from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
from html import escape
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, OperationalError, SQLAlchemyError
from starlette.exceptions import HTTPException as StarletteHTTPException

from shangmao.api.auth_routes import build_auth_router, is_mobile_user_agent
from shangmao.api.cockpit_auth import (
    BOSS_ADMIN_ROLES,
    build_login_redirect,
    needs_login_redirect,
    require_not_demo,
    require_roles,
    require_same_origin,
    resolve_viewer,
    try_resolve_viewer,
)
from shangmao.api.cockpit_queries import round_cents_decimal
from shangmao.api.cockpit_routes import build_cockpit_router
from shangmao.api.legal import render_agpl_footer_html
from shangmao.api.outlet_radar_routes import build_outlet_radar_router
from shangmao.api.security_headers import SecurityHeadersAndBodyLimitMiddleware
from shangmao.api.updater_routes import build_updater_router
from shangmao.api.v2_routes import build_v2_router
from shangmao.api.webhook_routes import build_webhook_router
from shangmao.api.workbench import load_pages, render_page
from shangmao.auth.host_guard import HostGuardMiddleware
from shangmao.auth.service import has_any_admin
from shangmao.config import config_directory
from shangmao.db.engine import app_engine
from shangmao.db.session import rls_session, system_session
from shangmao.demo import DEMO_IDENTITY
from shangmao.im.gateway import IMGateway, InboundMessage, dedup_check
from shangmao.im.notes import IdentityUnknown, handle_note_message, resolve_identity
from shangmao.im.v2_commands import handle_v2_command
from shangmao.im.wecom_app import WeComAppAdapter
from shangmao.ontology.scenarios import (
    list_enabled_scenarios,
    render_ontology_coverage_page,
    render_scenario_page,
)
from shangmao.scheduler.runtime import SchedulerRuntime
from shangmao.security.signed_link import (
    LinkSecretNotConfiguredError,
    sign_detail_link,
    verify_detail_link,
)
from shangmao.telemetry.pilot_metrics import log_event

LocalCredentials = Annotated[HTTPBasicCredentials | None, Depends(HTTPBasic(auto_error=False))]


class CallbackMessage(BaseModel):
    msg_id: str
    from_user: str
    text: str
    corp_id: str = ""


class CallbackBody(BaseModel):
    encrypt_msg: str


_PREFETCH_BOT_TOKENS: tuple[str, ...] = (
    "slackbot",
    "twitterbot",
    "facebookexternalhit",
    "telegrambot",
    "whatsapp",
    "discordbot",
    "linkedinbot",
    "wechatshareextension",
    "larkurlpreview",
    "feishu-preview",
    "dingtalk-preview",
    "googlebot",
    "bingbot",
    "baiduspider",
)


def _is_prefetch_or_preview_request(request: Request) -> bool:
    """识别浏览器预取或 IM 链接卡片预览爬虫，避免误触发消费一次性 /d 短链。"""
    purpose = (
        (
            request.headers.get("Purpose")
            or request.headers.get("X-Purpose")
            or request.headers.get("X-Moz")
            or ""
        )
        .strip()
        .lower()
    )
    if purpose in {"prefetch", "preview", "prerender"}:
        return True
    sec_purpose = request.headers.get("Sec-Purpose", "").strip().lower()
    if any(tok in sec_purpose for tok in ("prefetch", "prerender", "preview")):
        return True
    if request.headers.get("X-Link-Preview", "").strip() == "1":
        return True
    ua = request.headers.get("User-Agent", "").strip().lower()
    return bool(ua and any(bot in ua for bot in _PREFETCH_BOT_TOKENS))


def _wants_html_response(request: Request) -> bool:
    """仅当浏览器常规 GET 导航明确接受 text/html 且非 XHR/CSRF 异步拉取时返回 HTML。"""
    if request.method != "GET":
        return False
    if request.headers.get("X-SMB-CSRF") == "1":
        return False
    if request.headers.get("X-Requested-With", "").strip().lower() == "xmlhttprequest":
        return False
    accept = (request.headers.get("Accept") or "").lower()
    return "text/html" in accept


def _fmt_rmb_cents(value: Any) -> str:
    if value is None:
        return "待核"
    try:
        cents = int(value)
    except (TypeError, ValueError):
        return "待核"
    return f"¥{cents / 100:,.2f}"


def _render_detail_error_html(
    status_code: int,
    raw_detail: str,
    *,
    show_login: bool = False,
    demo: bool = False,
    next_url: str = "",
) -> HTMLResponse:
    """为浏览器直接点开的 /d 异常提供中文可读说明页（零内联脚本、零外链、禁缓存）。"""
    auth_needed = show_login or (
        status_code == 403 and any(tok in raw_detail for tok in ("需要已认证", "尚未登录", "会话"))
    )
    friendly_map = {
        410: (
            "一次性电子回单链接已使用或已失效",
            "该一次性电子回单链接已被打开或刷新过。为防止单据链接泄露，"
            "每条回单链接仅可访问一次，请返回工作台重新点击对应单号查看。",
        ),
        403: (
            "需要登录企业账号后查看电子回单"
            if auth_needed
            else "电子回单链接无效、已过期或被预加载拦截",
            "请先登录有权限的员工账号，再继续查看该电子回单。"
            if auth_needed
            else (
                "该签名链接已过期、签名无效，或被浏览器/社交应用预加载保护拦截。"
                "请返回工作台重新点击对应单号生成新链接。"
            ),
        ),
        404: (
            "未找到该单据或当前岗位无权查看",
            "单据可能不存在、尚未接入当前账套，或当前登录岗位无权查看该类原始凭据。",
        ),
        401: (
            "登录会话已失效，请重新登录",
            "请先重新登录企业员工账号，再返回工作台点击对应单号查看电子回单。",
        ),
    }
    title, msg = friendly_map.get(
        status_code,
        (
            f"无法打开电子回单（HTTP {status_code}）",
            raw_detail or "请求处理失败，请返回工作台重试。",
        ),
    )
    login_href = (
        f"/login?next={quote(next_url, safe='/')}" if next_url.startswith("/") else "/login"
    )
    login_btn = (
        f'<a href="{escape(login_href, quote=True)}" '
        'style="padding:8px 14px;border-radius:6px;'
        'background:#2563eb;color:#fff;text-decoration:none">前往登录</a>'
        if auth_needed
        else ""
    )
    cockpit_href = "/cockpit?demo=1" if demo else "/cockpit"
    classic_href = "/?classic=1&demo=1" if demo else "/?classic=1"
    body = (
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{escape(title)} · 啄客AI</title>"
        "<link rel='icon' type='image/svg+xml' href='/static/brand/logo-favicon.svg'>"
        "<link rel='stylesheet' href='/static/workbench.css'></head>"
        "<body><main style='max-width:720px;margin:40px auto;padding:20px'>"
        f"<h1>{escape(title)}</h1>"
        f"<p style='line-height:1.7;margin:12px 0'>{escape(msg)}</p>"
        "<div style='display:flex;gap:10px;flex-wrap:wrap;margin-top:16px'>"
        f"{login_btn}"
        f"<a href='{cockpit_href}' style='padding:8px 14px;border-radius:6px;"
        "background:#0f172a;color:#fff;text-decoration:none'>返回经营驾驶舱</a>"
        f"<a href='{classic_href}' style='padding:8px 14px;border-radius:6px;"
        "border:1px solid #cbd5e1;text-decoration:none'>返回原单工作台</a>"
        "</div>"
        f"<footer class='agpl-footer'>{render_agpl_footer_html()}</footer>"
        "</main></body></html>"
    )
    return HTMLResponse(
        content=body,
        status_code=status_code,
        headers={"Cache-Control": "no-store, private", "X-Robots-Tag": "noindex, nofollow"},
    )


def _render_detail_receipt_html(
    doc: str,
    detail_out: dict[str, Any],
    source_label: str,
    *,
    demo: bool = False,
) -> str:
    """将 /d 电子回单渲染为零外链、零内联脚本的中文核对页。"""
    kind, _, _ = doc.partition(":")
    if kind == "evidence":
        rows_html: list[str] = []
        for rec in detail_out.get("records") or []:
            tbl = escape(str(rec.get("table") or ""))
            batch = escape(str(rec.get("batch") or ""))
            row_txt = escape(str(rec.get("row") or ""))
            rows_html.append(
                f"<tr><td>{tbl}</td><td>{batch}</td><td><code>{row_txt}</code></td></tr>"
            )
        table_block = (
            "<table><caption>原始单据凭据记录</caption>"
            "<thead><tr><th>来源表</th><th>批次</th><th>原始字段</th></tr></thead>"
            f"<tbody>{''.join(rows_html) or '<tr><td colspan=3>无明细</td></tr>'}</tbody></table>"
        )
        summary_block = (
            f"<p>凭据参考号：<strong>{escape(doc)}</strong> · 口径来源：{escape(source_label)}</p>"
        )
    else:
        doc_no = escape(str(detail_out.get("doc_no") or doc))
        bdate = escape(str(detail_out.get("business_date") or "—"))
        cust = escape(str(detail_out.get("customer_name") or "—"))
        route = escape(str(detail_out.get("route_name") or "—"))
        amt_label = escape(str(detail_out.get("amount_label") or "金额"))
        amt_val = _fmt_rmb_cents(detail_out.get("amount_cents"))
        amt_src = escape(str(detail_out.get("amount_source") or "—"))
        net_val = (
            _fmt_rmb_cents(detail_out.get("net_amount_cents"))
            if "net_amount_cents" in detail_out
            else ""
        )
        ret_val = (
            _fmt_rmb_cents(detail_out.get("returns_cents")) if "returns_cents" in detail_out else ""
        )
        extra_net = (
            f"<li>关联销退：{escape(ret_val)} · 净销售参考：{escape(net_val)}"
            f"（{escape(str(detail_out.get('net_sales_status') or ''))}）</li>"
            if kind == "sales_order"
            else ""
        )
        reversal_notice = str(detail_out.get("reversal_notice") or "")
        extra_rev = (
            f"<li><strong>红冲状态提示</strong>：{escape(reversal_notice)}</li>"
            if reversal_notice
            else ""
        )
        summary_block = (
            f"<ul>"
            f"<li><strong>单据号</strong>：{doc_no}（{escape(source_label)}）</li>"
            f"<li><strong>业务日期</strong>：{bdate} · <strong>开票客户</strong>：{cust}"
            f" · <strong>线路</strong>：{route}</li>"
            f"<li><strong>{amt_label}</strong>：{escape(amt_val)}（来源：{amt_src}）</li>"
            f"{extra_rev}"
            f"{extra_net}"
            f"</ul>"
        )
        line_rows: list[str] = []
        for line in detail_out.get("lines") or []:
            gift = " [赠品]" if line.get("is_free_gift") else ""
            qty_unit = (
                f"{escape(str(line.get('trade_qty') or 0))} "
                f"{escape(str(line.get('trade_unit') or ''))}"
            )
            line_rows.append(
                "<tr>"
                f"<td>{escape(str(line.get('line_no') or ''))}</td>"
                f"<td>{escape(str(line.get('sku') or ''))}</td>"
                f"<td>{escape(str(line.get('product_name') or ''))}{gift}</td>"
                f"<td>{qty_unit}</td>"
                f"<td>{escape(_fmt_rmb_cents(line.get('trade_unit_price_cents')))}</td>"
                f"<td>{escape(_fmt_rmb_cents(line.get('line_amount_cents')))}</td>"
                "</tr>"
            )
        trunc_note = (
            "<p>注：单据明细超过 100 行，仅展示前 100 行。</p>"
            if detail_out.get("lines_truncated")
            else ""
        )
        table_block = (
            "<table><caption>商品明细行</caption>"
            "<thead><tr><th>行号</th><th>商品编码</th><th>商品名称</th>"
            "<th>数量单位</th><th>单价</th><th>行金额</th></tr></thead>"
            f"<tbody>{''.join(line_rows) or '<tr><td colspan=6>无商品明细行</td></tr>'}</tbody>"
            f"</table>{trunc_note}"
        )

    cockpit_href = "/cockpit?demo=1" if demo else "/cockpit"
    classic_href = "/?classic=1&demo=1" if demo else "/?classic=1"
    return (
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>中文电子回单 · 啄客AI</title>"
        "<link rel='icon' type='image/svg+xml' href='/static/brand/logo-favicon.svg'>"
        "<link rel='stylesheet' href='/static/workbench.css'></head>"
        "<body><main style='max-width:960px;margin:24px auto;padding:16px'>"
        "<header style='display:flex;justify-content:space-between;"
        "align-items:center;flex-wrap:wrap;gap:10px'>"
        "<h1>中文电子回单（单次核对凭据）</h1>"
        "<div style='display:flex;gap:8px'>"
        f"<a href='{cockpit_href}'>返回经营驾驶舱</a> · "
        f"<a href='{classic_href}'>返回原单工作台</a>"
        "</div></header>"
        "<p style='color:#92400e;background:#fef3c7;padding:8px 12px;border-radius:6px'>"
        "提示：本页为单次签名电子回单，关闭或刷新后原链接立即失效，如需复看请从工作台重新点开单号。</p>"
        f"{summary_block}{table_block}"
        f"<footer class='agpl-footer'>{render_agpl_footer_html()}</footer>"
        "</main></body></html>"
    )


def create_app(
    *,
    im: IMGateway | None = None,
    config_dir: Path | None = None,
    local_identity: tuple[str, str, str] | None = None,
    decode_callback: Callable[[str], CallbackMessage] | None = None,
    max_body_bytes: int | None = None,
    allowed_hosts: Iterable[str] | None = None,
    updater_http_client_factory: Callable[[], Any] | None = None,
    webhook_http_client_factory: Callable[[], Any] | None = None,
    brain_http_client_factory: Callable[[], Any] | None = None,
    enable_scheduler: bool = False,
    bound_host: str = "127.0.0.1",
    bound_port: int | None = None,
) -> FastAPI:
    env_mode = (os.getenv("SMB_ENVIRONMENT") or "local").strip().lower()
    enable_openapi = os.getenv("SMB_ENABLE_OPENAPI") == "1" and env_mode != "prod"
    scheduler_runtime = SchedulerRuntime(
        enabled=enable_scheduler,
        http_client_factory=webhook_http_client_factory,
        config_dir=config_dir,
    )

    @asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if enable_scheduler:
            scheduler_runtime.start()
        try:
            yield
        finally:
            scheduler_runtime.shutdown()

    app = FastAPI(
        title="啄客AI",
        docs_url=None,
        redoc_url=None,
        openapi_url="/openapi.json" if enable_openapi else None,
        lifespan=_lifespan,
    )
    app.state.scheduler_runtime = scheduler_runtime
    app.state.bound_host = bound_host
    app.state.bound_port = bound_port

    @app.exception_handler(DBAPIError)
    async def _handle_db_statement_timeout(request: Request, exc: DBAPIError) -> Response:
        orig = getattr(exc, "orig", None)
        sqlstate = str(getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None) or "")
        if sqlstate in ("57014", "25P03"):
            logging.getLogger(__name__).warning(
                "PG query/tx timeout (%s) on %s %s", sqlstate, request.method, request.url.path
            )
            return JSONResponse(
                status_code=504,
                content={
                    "error_code": "query_timeout",
                    "detail": (
                        "当前查询数据量较大已触发保护超时，请缩短日期范围或筛选单个片区/品牌后重试。"
                    ),
                },
            )
        orig_text = str(orig or exc).lower()
        if sqlstate == "42P01" or (sqlstate == "42883" and "fn_" in orig_text):
            logging.getLogger(__name__).warning(
                "PG schema/function missing (%s) on %s %s",
                sqlstate,
                request.method,
                request.url.path,
                exc_info=exc,
            )
            return JSONResponse(
                status_code=503,
                content={
                    "error_code": "db_not_migrated",
                    "detail": (
                        "数据库尚未完成表结构迁移，请先在终端运行 `uv run smb db upgrade`"
                        " 后刷新页面。"
                    ),
                },
            )
        if (
            (isinstance(exc, OperationalError) and not sqlstate)
            or sqlstate.startswith("08")
            or sqlstate in ("57P01", "57P02", "57P03")
        ):
            logging.getLogger(__name__).warning(
                "PG unavailable (%s) on %s %s",
                sqlstate or exc.__class__.__name__,
                request.method,
                request.url.path,
                exc_info=exc,
            )
            return JSONResponse(
                status_code=503,
                content={
                    "error_code": "db_unavailable",
                    "detail": (
                        "无法连接本地 PostgreSQL 数据库，请先运行 `uv run smb db start`"
                        "（或检查 `uv run smb doctor`）后重试。"
                    ),
                },
            )
        raise exc

    @app.exception_handler(StarletteHTTPException)
    async def _handle_http_exception(request: Request, exc: StarletteHTTPException) -> Response:
        if (
            exc.status_code == 404
            and not request.url.path.startswith("/api/")
            and _wants_html_response(request)
        ):
            raw_detail = str(exc.detail or "").strip()
            msg = (
                raw_detail
                if raw_detail and any("\u4e00" <= ch <= "\u9fff" for ch in raw_detail)
                else "您访问的页面不存在，或当前岗位无权查看该内容。"
            )
            is_demo_req = (
                request.query_params.get("demo") == "1" and os.getenv("SMB_DEMO_MODE") == "1"
            )
            cockpit_href = "/cockpit?demo=1" if is_demo_req else "/cockpit"
            classic_href = "/?classic=1&demo=1" if is_demo_req else "/?classic=1"
            html = (
                "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
                "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                "<title>页面不存在（404）· 啄客AI</title>"
                "<link rel='icon' type='image/svg+xml' href='/static/brand/logo-favicon.svg'>"
                "<link rel='stylesheet' href='/static/workbench.css'></head>"
                "<body><main style='max-width:680px;margin:48px auto;padding:20px'>"
                "<h1>页面不存在或无法访问（404）</h1>"
                f"<p style='line-height:1.7;margin:12px 0'>{escape(msg)}</p>"
                "<div style='display:flex;gap:10px;flex-wrap:wrap;margin-top:16px'>"
                f"<a href='{cockpit_href}' style='padding:8px 14px;border-radius:6px;"
                "background:#0f172a;color:#fff;text-decoration:none'>返回经营驾驶舱</a>"
                f"<a href='{classic_href}' style='padding:8px 14px;border-radius:6px;"
                "border:1px solid #cbd5e1;text-decoration:none'>返回原单工作台</a>"
                "</div>"
                f"<footer class='agpl-footer'>{render_agpl_footer_html()}</footer>"
                "</main></body></html>"
            )
            return HTMLResponse(
                content=html,
                status_code=404,
                headers={"Cache-Control": "no-store, private"},
            )
        return await http_exception_handler(request, exc)

    app.add_middleware(SecurityHeadersAndBodyLimitMiddleware, max_body_bytes=max_body_bytes)
    app.add_middleware(HostGuardMiddleware, allowed_hosts=allowed_hosts, config_dir=config_dir)
    from shangmao.auth.rate_limit import TrustedProxyMiddleware

    app.add_middleware(TrustedProxyMiddleware)
    verifier = WeComAppAdapter()
    outbox = im  # 依赖注入：测试用内存适配器，生产接真实企微

    class _RevalidatingStaticFiles(StaticFiles):
        """驾驶舱/V2/雷达/移动端 JS/CSS 附带 Cache-Control: no-cache，保留 ETag 防旧缓存滞留。"""

        async def get_response(self, path: str, scope: Any) -> Response:
            resp = await super().get_response(path, scope)
            norm_path = path.replace("\\", "/").lstrip("/").lower()
            if norm_path.startswith(
                ("cockpit/", "v2/", "radar/", "auth/", "mobile/")
            ) and norm_path.endswith((".js", ".css")):
                resp.headers.setdefault("Cache-Control", "no-cache")
            return resp

    static = Path(__file__).parent / "static"
    app.mount("/static", _RevalidatingStaticFiles(directory=static), name="static")
    app.include_router(
        build_auth_router(
            local_identity=local_identity,
            config_dir=config_dir,
            bound_host=bound_host,
            bound_port=bound_port,
        )
    )
    app.include_router(
        build_updater_router(
            local_identity=local_identity,
            http_client_factory=updater_http_client_factory,
            config_dir=config_dir,
        )
    )
    app.include_router(
        build_webhook_router(
            config_dir=config_dir,
            local_identity=local_identity,
            http_client_factory=webhook_http_client_factory,
        )
    )
    app.include_router(build_cockpit_router(config_dir=config_dir, local_identity=local_identity))
    app.include_router(build_v2_router(config_dir=config_dir, local_identity=local_identity))
    app.include_router(
        build_outlet_radar_router(
            config_dir=config_dir,
            local_identity=local_identity,
            brain_http_client_factory=brain_http_client_factory,
        )
    )

    @app.get("/", response_class=HTMLResponse, response_model=None)
    def home(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
        doc_no: str = "",
        page: str = "",
        selector: str = "",
        route: str = "",
        local: int = 0,
        classic: int = 0,
    ) -> Response | str:
        if (
            not page
            and not doc_no
            and not selector
            and not route
            and not local
            and not classic
            and is_mobile_user_agent(request.headers.get("User-Agent", ""))
        ):
            target = "/m?demo=1" if demo else "/m"
            return RedirectResponse(
                url=target,
                status_code=302,
                headers={"Cache-Control": "no-store"},
            )
        status = "尚未接入数据"
        rows = []
        facts = ""
        hidden = ""
        if local and local_identity and not credentials:
            raise HTTPException(
                401, "输入本机工作台账号与口令", headers={"WWW-Authenticate": "Basic"}
            )
        ctx = try_resolve_viewer(request, demo, credentials, local_identity)
        if (
            ctx is None
            and page
            and needs_login_redirect(request, credentials, local_identity, demo=demo)
        ):
            return build_login_redirect(request, fallback_path="/")
        if ctx is not None:
            identity = (ctx.tenant_id, ctx.user_id, ctx.role)
            is_demo = ctx.is_demo
            status = "演示数据" if is_demo else "企业数据"
            if is_demo:
                hidden = '<input type="hidden" name="demo" value="1">'
            with rls_session(*identity, engine=app_engine()) as session:
                pages = load_pages(config_directory(config_dir))
                scenarios = {
                    s["template_id"]: s
                    for s in list_enabled_scenarios(session, identity[0], role=identity[2])
                }
                suffix = "&amp;demo=1" if is_demo else ""
                nav_items: list[str] = []
                if identity[2] != "sales":
                    nav_items.append(f"<a href='/?page=_ontology{suffix}'>本体覆盖度地图</a>")
                    nav_items.extend(
                        f"<a href='/?page={escape(key, quote=True)}{suffix}'>{escape(p.title)}</a>"
                        for key, p in pages.items()
                    )
                nav_items.extend(
                    f"<a href='/?page={escape(tid, quote=True)}{suffix}'>{escape(sc['title'])}</a>"
                    for tid, sc in scenarios.items()
                )
                if nav_items:
                    facts = "<nav>" + " · ".join(nav_items) + "</nav>"
                if page:
                    if page == "_ontology" and identity[2] != "sales":
                        hidden += "<input type='hidden' name='page' value='_ontology'>"
                        facts += render_ontology_coverage_page(
                            session, identity[0], role=identity[2], demo=is_demo
                        )
                    elif identity[2] != "sales" and page in pages:
                        hidden += f"<input type='hidden' name='page' value='{escape(page)}'>"
                        facts += render_page(session, pages[page], selector, is_demo)
                    elif page in scenarios:
                        hidden += f"<input type='hidden' name='page' value='{escape(page)}'>"
                        facts += render_scenario_page(
                            session,
                            identity[0],
                            page,
                            scenarios[page]["params"],
                            selector=selector,
                            demo=is_demo,
                        )
                    else:
                        raise HTTPException(404, "实例中没有这个页面")
                orders = session.execute(
                    text(
                        "SELECT o.business_date, o.doc_no, c.name, o.route_name,"
                        "       o.order_status, o.header_order_amount_cents,"
                        "       o.header_amount_source,"
                        "       (SELECT COUNT(*) FROM std_sales_order_lines l"
                        "        WHERE l.order_id = o.order_id) AS line_count,"
                        "       (SELECT SUM(l.trade_qty * l.trade_unit_price_cents)"
                        "        FROM std_sales_order_lines l WHERE l.order_id = o.order_id)"
                        "         AS lines_amount_cents"
                        " FROM std_sales_orders o"
                        " JOIN std_customers c ON c.customer_id = o.billing_customer_id"
                        " WHERE (:doc='' OR o.doc_no=:doc) AND (:route='' OR o.route_name=:route)"
                        " ORDER BY o.business_date DESC, o.doc_no"
                        " LIMIT 100"
                    ),
                    {"doc": doc_no, "route": route},
                )
                link_secret_missing = False
                for (
                    day,
                    number,
                    customer,
                    route_name,
                    order_status,
                    hdr_amt,
                    hdr_src,
                    line_cnt,
                    lines_amt,
                ) in orders:
                    link: str | None
                    try:
                        link = sign_detail_link("/d", f"sales_order:{number}")
                    except LinkSecretNotConfiguredError:
                        link = None
                        link_secret_missing = True
                    else:
                        if is_demo:
                            link += "&demo=1"
                    if order_status == "cancelled":
                        amt_text = "已作废，不计入成交"
                    elif order_status == "pending_confirmation":
                        if hdr_amt is not None:
                            amt_text = f"{int(hdr_amt) / 100:.2f} 元（待财务确认）"
                        else:
                            amt_text = "待财务确认"
                    elif int(line_cnt or 0) > 0 and lines_amt is not None:
                        lines_cents = round_cents_decimal(Decimal(str(lines_amt)))
                        amt_text = f"{lines_cents / 100:.2f} 元（明细）"
                    elif hdr_amt is not None:
                        src_tag = hdr_src or "单头订货金额"
                        amt_text = f"{int(hdr_amt) / 100:.2f} 元（{escape(str(src_tag))}）"
                    else:
                        amt_text = "金额待核"
                    doc_cell = (
                        f"<a href='{escape(link)}'>{escape(number)}</a>"
                        if link is not None
                        else escape(number)
                    )
                    rows.append(
                        f"<tr><td>{day}</td><td>{doc_cell}</td>"
                        f"<td>{escape(customer)}</td>"
                        f"<td>{escape(route_name or '待核')}</td>"
                        f"<td>{amt_text}</td></tr>"
                    )
                if link_secret_missing:
                    facts = (
                        "<p role='status' style='background:#fef3c7;color:#92400e;"
                        "padding:8px 12px;border-radius:6px'>"
                        "提示：当前未配置电子回单签名密钥（SMB_LINK_SECRET），"
                        "原单回单下钻已暂停。"
                        "请在本机终端运行 <code>uv run smb setup-security</code> "
                        "后重启服务启用。</p>" + facts
                    )
        elif local_identity:
            status = '<a href="/?local=1">登录本机工作台</a> · <a href="/login">多账号登录</a>'
        else:
            auth_parts: list[str] = ['<a href="/login">员工账号登录</a>']
            try:
                if not has_any_admin():
                    auth_parts.append('<a href="/setup">首次初始化</a>')
            except Exception:
                pass
            if os.getenv("SMB_DEMO_MODE") == "1":
                auth_parts.append('<a href="/?demo=1">打开演示数据</a>')
            status = " · ".join(auth_parts)
        from string import Template

        template = Template((static / "home.html").read_text(encoding="utf-8"))
        is_demo_q = demo and os.getenv("SMB_DEMO_MODE") == "1"
        cockpit_href = "/cockpit?demo=1" if is_demo_q else "/cockpit"
        v2_href = "/v2?demo=1" if is_demo_q else "/v2"
        mobile_href = "/m?demo=1" if is_demo_q else "/m"
        if ctx is not None:
            hero_sub = (
                "查看本人辖区业绩看板、门店动销与今日跟进；下方可按单号/线路核查原始单据。"
                if ctx.role == "sales"
                else (
                    "3 秒看清公司全盘经营全貌、毛利趋势、核心指标与热更新看板；"
                    "下方用于查原始单据与商贸本体。"
                )
            )
            hero_banner = (
                '<section class="smb-home-hero" aria-label="经营全貌直达">'
                "<div><strong>📊 一键直达经营全貌驾驶舱</strong>"
                f"<p>{hero_sub}</p></div>"
                f'<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">'
                f'<a class="smb-home-cta" href="{cockpit_href}">进入经营全貌驾驶舱 →</a>'
                f'<a href="{v2_href}">今日要办与核验</a>'
                f'<a href="{mobile_href}">📱 手机版</a>'
                "</div></section>"
            )
        else:
            hero_banner = (
                '<section class="smb-home-hero" aria-label="工作台快速入口">'
                "<div><strong>啄客AI · 经销商生意洞察管家</strong>"
                "<p>登录后默认直达经营全貌驾驶舱，手机访问自动切换单手竖屏手机版。</p></div>"
                '<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">'
                '<a class="smb-home-cta" href="/login">登录进入经营全貌 →</a>'
                "</div></section>"
            )
        return template.substitute(
            status=status,
            cockpit_link=(
                f'<a href="{cockpit_href}">经营驾驶舱</a> <a href="{v2_href}">V2.0 行动闭环</a>'
            ),
            hero_banner=hero_banner,
            hidden=hidden,
            filter=escape(doc_no),
            rows="".join(rows) or '<tr><td colspan="5">暂无单据</td></tr>',
            facts=facts,
            selector=escape(selector),
            route=escape(route),
            agpl_footer=render_agpl_footer_html(),
        )

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz() -> JSONResponse:
        try:
            with app_engine().connect() as conn:
                has_fn = bool(
                    conn.execute(
                        text("SELECT to_regprocedure('public.fn_auth_has_admin(text)') IS NOT NULL")
                    ).scalar()
                )
        except SQLAlchemyError:
            return JSONResponse(
                status_code=503,
                content={
                    "status": "not_ready",
                    "database": "unavailable",
                    "detail": (
                        "无法连接本地 PostgreSQL 数据库，请先运行 `uv run smb db start`"
                        "（或检查 `uv run smb doctor`）后重试。"
                    ),
                },
                headers={"Cache-Control": "no-store, private"},
            )
        if not has_fn:
            return JSONResponse(
                status_code=503,
                content={
                    "status": "not_ready",
                    "database": "ok",
                    "migrations": "missing",
                    "detail": (
                        "数据库尚未完成表结构迁移，请先在终端运行 `uv run smb db upgrade` 后重试。"
                    ),
                },
                headers={"Cache-Control": "no-store, private"},
            )
        return JSONResponse(
            status_code=200,
            content={"status": "ready", "database": "ok", "migrations": "ok"},
            headers={"Cache-Control": "no-store, private"},
        )

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> Response:
        logo_path = static / "brand" / "logo-favicon.svg"
        svg = logo_path.read_text(encoding="utf-8")
        return Response(content=svg, media_type="image/svg+xml")

    @app.post("/im/wecom/callback")
    def wecom_callback(
        body: CallbackBody,
        msg_signature: str = "",
        timestamp: str = "",
        nonce: str = "",
    ) -> dict[str, str]:
        if not verifier.verify_callback(msg_signature, timestamp, nonce, body.encrypt_msg):
            raise HTTPException(status_code=401, detail="signature invalid")
        if decode_callback is not None:
            message = decode_callback(body.encrypt_msg)
        else:
            try:
                decoded = verifier.decode_from_env(body.encrypt_msg)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
            if decoded is None:
                raise HTTPException(
                    status_code=503,
                    detail="callback decoder not configured",
                )
            message = CallbackMessage(**decoded)
        engine = app_engine()
        with system_session(engine=engine) as s:
            try:
                tenant, user, role = resolve_identity(
                    s, "wecom_app", message.from_user, corp_id=message.corp_id
                )
            except IdentityUnknown:
                raise HTTPException(status_code=403, detail="user not bound") from None
        with rls_session(tenant, user, role, engine=engine) as s:
            msg = InboundMessage(
                tenant_id=tenant,
                channel="wecom_app",
                msg_id=message.msg_id,
                from_user=message.from_user,
                text=message.text,
                timestamp=datetime.now(timezone.utc).isoformat(),
            )
            cmd_res = handle_v2_command(s, msg, user_id=user, role=role)
            if cmd_res is None:
                result = handle_note_message(s, msg, user_id=user)
                log_event(
                    s,
                    tenant,
                    "wecom_note",
                    actor=user,
                    payload={"msg_id": message.msg_id, "duplicated": result.duplicated},
                )
                receipt_text = result.receipt_text
                duplicated = result.duplicated
            else:
                log_event(
                    s,
                    tenant,
                    "wecom_v2_command",
                    actor=user,
                    payload={
                        "msg_id": message.msg_id,
                        "command": cmd_res.command,
                        "duplicated": cmd_res.duplicated,
                    },
                )
                receipt_text = cmd_res.receipt_text
                duplicated = cmd_res.duplicated
        if outbox is not None and not duplicated:
            outbox.send_text(tenant, message.from_user, receipt_text)
        return {"status": "accepted", "reply": receipt_text}

    @app.get("/d", response_model=None)
    @app.post("/d", response_model=None)
    def detail_page(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        doc: str = "",
        exp: int = 0,
        sig: str = "",
        demo: int = 0,
    ) -> dict[str, Any] | Response:
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        wants_html = _wants_html_response(request)
        try:
            if request.method == "GET" and _is_prefetch_or_preview_request(request):
                raise HTTPException(
                    status_code=403,
                    detail="prefetch or link preview blocked without consuming link",
                )
            if request.method == "POST":
                require_same_origin(request, require_csrf_header=False)
            ctx = resolve_viewer(request, demo, credentials, local_identity)
            tenant, user, role = ctx.tenant_id, ctx.user_id, ctx.role
            if not verify_detail_link(doc, exp, sig):
                raise HTTPException(status_code=403, detail="link invalid or expired")
            engine = app_engine()
            # doc 形如 sales_order:S-217；按当前登录人 RLS 读取，越权即空
            kind, _, ref = doc.partition(":")
            if kind not in ("sales_order", "return", "evidence") or not ref:
                raise HTTPException(status_code=400, detail="unsupported doc kind")
            with rls_session(tenant, user, role, engine=engine) as s:
                detail_out: dict[str, Any] | None = None
                if kind == "evidence":
                    if role == "sales":
                        raise HTTPException(404, "该岗位不可读原始凭据")
                    ev_row = (
                        s.execute(
                            text(
                                "SELECT jsonb_agg(jsonb_build_object("
                                "'table',doc_type,'batch',batch_id,'row',payload) "
                                "ORDER BY batch_id,id) AS records "
                                "FROM raw_documents WHERE tenant_id=:tenant "
                                "AND payload->>'doc_no'=:ref HAVING COUNT(*)>0"
                            ),
                            {"tenant": tenant, "ref": ref},
                        )
                        .mappings()
                        .first()
                    )
                    detail_out = dict(ev_row) if ev_row is not None else None
                elif kind == "return":
                    ret_row = (
                        s.execute(
                            text(
                                "SELECT r.return_id, r.doc_no, r.business_date,"
                                "       c.name AS customer_name,"
                                "       r.header_return_amount_cents, r.header_amount_source,"
                                "       r.return_status, r.is_reversal,"
                                "       (SELECT COUNT(*) FROM std_return_lines l"
                                "        WHERE l.return_id = r.return_id) AS line_count,"
                                "       (SELECT SUM(l.trade_qty * l.trade_unit_price_cents)"
                                "        FROM std_return_lines l WHERE l.return_id = r.return_id)"
                                "         AS lines_amount_cents"
                                " FROM std_returns r"
                                " JOIN std_customers c ON c.customer_id = r.customer_id"
                                " WHERE r.doc_no = :ref"
                            ),
                            {"ref": ref},
                        )
                        .mappings()
                        .first()
                    )
                    if ret_row is not None:
                        r_cnt = int(ret_row["line_count"] or 0)
                        r_lines_amt = ret_row["lines_amount_cents"]
                        r_hdr_amt = ret_row["header_return_amount_cents"]
                        r_hdr_src = ret_row["header_amount_source"]
                        r_st = str(ret_row["return_status"] or "confirmed")
                        r_is_rev = bool(ret_row["is_reversal"])
                        r_direction = "反向退货（红冲）" if r_is_rev else ""
                        if r_st != "confirmed":
                            r_amt_cents = None
                            r_amt_label = f"{r_direction}金额待核" if r_is_rev else "退货金额待核"
                            r_amt_src = str(r_hdr_src or "退货状态或归属待核")
                            r_amt_status = "pending"
                        elif r_cnt > 0 and r_lines_amt is not None:
                            r_amt_cents = round_cents_decimal(Decimal(str(r_lines_amt)))
                            r_amt_label = (
                                "已确认反向退货（红冲）金额" if r_is_rev else "已确认销退金额"
                            )
                            r_amt_src = "退货商品明细行"
                            r_amt_status = "reversal_from_lines" if r_is_rev else "from_lines"
                        elif r_hdr_amt is not None:
                            r_amt_cents = int(r_hdr_amt)
                            r_amt_label = (
                                "已确认反向退货（红冲）金额" if r_is_rev else "已确认销退金额"
                            )
                            r_amt_src = str(r_hdr_src or "退货单头已结款金额")
                            r_amt_status = "reversal_header_only" if r_is_rev else "header_only"
                        else:
                            r_amt_cents = None
                            r_amt_label = f"{r_direction}金额待核" if r_is_rev else "退货金额待核"
                            r_amt_src = str(r_hdr_src or "退货单缺金额与明细行")
                            r_amt_status = "pending"
                        ret_lines_raw = (
                            s.execute(
                                text(
                                    "SELECT l.source_line_no, p.sku, p.name AS product_name,"
                                    "       l.trade_unit, l.trade_qty, l.trade_unit_price_cents,"
                                    "       l.is_free_gift"
                                    " FROM std_return_lines l"
                                    " JOIN std_products p ON p.product_id = l.product_id"
                                    " WHERE l.return_id = :rid"
                                    " ORDER BY l.line_id"
                                    " LIMIT 100"
                                ),
                                {"rid": ret_row["return_id"]},
                            )
                            .mappings()
                            .all()
                        )
                        ret_lines_out = [
                            {
                                "line_no": str(rl["source_line_no"] or idx),
                                "sku": str(rl["sku"]),
                                "product_name": str(rl["product_name"] or rl["sku"]),
                                "trade_unit": str(rl["trade_unit"] or ""),
                                "trade_qty": float(Decimal(str(rl["trade_qty"] or 0))),
                                "trade_unit_price_cents": int(rl["trade_unit_price_cents"] or 0),
                                "line_amount_cents": round_cents_decimal(
                                    Decimal(str(rl["trade_qty"] or 0))
                                    * Decimal(str(rl["trade_unit_price_cents"] or 0))
                                ),
                                "is_free_gift": bool(rl["is_free_gift"]),
                            }
                            for idx, rl in enumerate(ret_lines_raw, 1)
                        ]
                        rev_ret_docs = (
                            [
                                str(x)
                                for x in s.scalars(
                                    text(
                                        "SELECT rr.doc_no FROM std_returns rr"
                                        " WHERE rr.original_doc_id = :rid"
                                        "   AND COALESCE(rr.is_reversal, FALSE) = TRUE"
                                        "   AND rr.return_status = 'confirmed'"
                                        " ORDER BY rr.business_date ASC, rr.return_id ASC"
                                    ),
                                    {"rid": ret_row["return_id"]},
                                ).all()
                                if x
                            ]
                            if not r_is_rev
                            else []
                        )
                        r_is_reversed = bool(rev_ret_docs)
                        r_rev_notice = (
                            f"原退货单已被红冲单 {', '.join(rev_ret_docs)} 冲销"
                            if r_is_reversed
                            else ""
                        )
                        if r_is_reversed:
                            r_amt_src = f"{r_amt_src} · {r_rev_notice}"
                        detail_out = {
                            "doc_no": ret_row["doc_no"],
                            "business_date": ret_row["business_date"],
                            "customer_name": ret_row["customer_name"],
                            "amount_cents": r_amt_cents,
                            "amount_label": r_amt_label,
                            "amount_source": r_amt_src,
                            "amount_status": r_amt_status,
                            "return_status": r_st,
                            "is_reversal": r_is_rev,
                            "is_reversed": r_is_reversed,
                            "reversed_by_doc_nos": rev_ret_docs,
                            "reversal_notice": r_rev_notice,
                            "direction_label": (
                                "反向退货（红冲）"
                                if r_is_rev
                                else ("正向退货（原单已被冲销）" if r_is_reversed else "正向退货")
                            ),
                            "line_count": r_cnt,
                            "lines": ret_lines_out,
                            "lines_truncated": r_cnt > len(ret_lines_out),
                        }
                else:
                    raw_row = (
                        s.execute(
                            text(
                                "SELECT o.order_id, o.doc_no, o.business_date,"
                                "       c.name AS customer_name, o.route_name,"
                                "       o.header_order_amount_cents, o.header_amount_source,"
                                "       o.order_status,"
                                "       (SELECT COUNT(*) FROM std_sales_order_lines l"
                                "        WHERE l.order_id = o.order_id) AS line_count,"
                                "       (SELECT SUM(l.trade_qty * l.trade_unit_price_cents)"
                                "        FROM std_sales_order_lines l "
                                "        WHERE l.order_id = o.order_id)"
                                "         AS lines_amount_cents"
                                " FROM std_sales_orders o"
                                " JOIN std_customers c ON c.customer_id = o.billing_customer_id"
                                " WHERE o.doc_no = :ref"
                            ),
                            {"ref": ref},
                        )
                        .mappings()
                        .first()
                    )
                    if raw_row is not None:
                        line_cnt = int(raw_row["line_count"] or 0)
                        lines_amt = raw_row["lines_amount_cents"]
                        hdr_amt = raw_row["header_order_amount_cents"]
                        hdr_src = raw_row["header_amount_source"]
                        o_status = str(raw_row["order_status"] or "confirmed")
                        if o_status == "cancelled":
                            amt_cents = None
                            amt_label = "已作废"
                            amt_source = "来源系统已取消"
                            amt_status = "cancelled"
                            net_status = "已作废，不计入成交"
                        elif o_status == "pending_confirmation":
                            amt_cents = (
                                int(hdr_amt)
                                if hdr_amt is not None
                                else (
                                    round_cents_decimal(Decimal(str(lines_amt)))
                                    if lines_amt is not None
                                    else None
                                )
                            )
                            amt_label = (
                                "待审批订货金额"
                                if (hdr_src and "待审批" in str(hdr_src))
                                else "待财务确认计划金额"
                            )
                            amt_source = str(hdr_src or "待确认单据（不计入退前销售）")
                            amt_status = "pending_confirmation"
                            net_status = "待财务确认/未审批，不计入正式退前销售与净销售"
                        elif line_cnt > 0 and lines_amt is not None:
                            amt_cents = round_cents_decimal(Decimal(str(lines_amt)))
                            amt_label = "退前销售金额"
                            amt_source = "商品明细行"
                            amt_status = "from_lines"
                            net_status = "以退前明细行及关联销退核算"
                        elif hdr_amt is not None:
                            amt_cents = int(hdr_amt)
                            amt_label = "订货金额"
                            amt_source = str(hdr_src or "订单单头快照（无商品明细行）")
                            amt_status = "header_only"
                            net_status = "净销售待核（缺商品明细行与退货凭据）"
                        else:
                            amt_cents = None
                            amt_label = "金额待核"
                            amt_source = str(hdr_src or "订单单头缺少金额且无商品明细行")
                            amt_status = "pending"
                            net_status = "净销售待核（缺金额与商品明细行）"
                        amb_rows = []
                        if role != "sales" and line_cnt == 0 and o_status == "pending_confirmation":
                            amb_raw = (
                                s.execute(
                                    text(
                                        "SELECT payload FROM raw_documents"
                                        " WHERE tenant_id = :t"
                                        "   AND doc_type = 'zhoupu_ambiguous_sales_line'"
                                        "   AND payload->>'doc_no' = :dn"
                                        " ORDER BY id"
                                    ),
                                    {"t": tenant, "dn": ref},
                                )
                                .scalars()
                                .all()
                            )
                            amb_rows = [dict(r) for r in amb_raw if r]
                            if amb_rows:
                                amt_status = "ambiguous_pending"
                                amt_label = "待核金额（同单同品多行无行号/结算号）"
                                net_status = (
                                    "同单同 SKU 多行缺少行号与结算单号，整组待核不计入已确认销售"
                                )
                        # 严守列级授权：仅查 smb_sales 允许列（绝对不查 unit_cost_cents）
                        order_lines_raw = (
                            s.execute(
                                text(
                                    "SELECT l.source_line_no, p.sku, p.name AS product_name,"
                                    "       l.trade_unit, l.trade_qty, l.trade_unit_price_cents,"
                                    "       l.is_free_gift"
                                    " FROM std_sales_order_lines l"
                                    " JOIN std_products p ON p.product_id = l.product_id"
                                    " WHERE l.order_id = :oid"
                                    " ORDER BY l.line_id"
                                    " LIMIT 100"
                                ),
                                {"oid": raw_row["order_id"]},
                            )
                            .mappings()
                            .all()
                        )
                        order_lines_out = [
                            {
                                "line_no": str(ol["source_line_no"] or idx),
                                "sku": str(ol["sku"]),
                                "product_name": str(ol["product_name"] or ol["sku"]),
                                "trade_unit": str(ol["trade_unit"] or ""),
                                "trade_qty": float(Decimal(str(ol["trade_qty"] or 0))),
                                "trade_unit_price_cents": int(ol["trade_unit_price_cents"] or 0),
                                "line_amount_cents": round_cents_decimal(
                                    Decimal(str(ol["trade_qty"] or 0))
                                    * Decimal(str(ol["trade_unit_price_cents"] or 0))
                                ),
                                "is_free_gift": bool(ol["is_free_gift"]),
                            }
                            for idx, ol in enumerate(order_lines_raw, 1)
                        ]
                        linked_ret_dec = s.scalar(
                            text(
                                "SELECT COALESCE(SUM(CASE WHEN COALESCE(r.is_reversal, FALSE)"
                                " THEN -1 ELSE 1 END"
                                " * rl.trade_qty * rl.trade_unit_price_cents), 0)"
                                " FROM std_return_lines rl"
                                " JOIN std_returns r ON r.return_id = rl.return_id"
                                " WHERE r.return_status = 'confirmed'"
                                "   AND (COALESCE(r.is_reversal, FALSE) = TRUE OR NOT EXISTS ("
                                "       SELECT 1 FROM std_returns rrv0"
                                "       WHERE rrv0.tenant_id = r.tenant_id"
                                "         AND COALESCE(rrv0.is_reversal, FALSE) = TRUE"
                                "         AND rrv0.return_status = 'confirmed'"
                                "         AND rrv0.original_doc_id = r.return_id"
                                "         AND NOT EXISTS ("
                                "             SELECT 1 FROM std_return_lines rrl0"
                                "             WHERE rrl0.return_id = rrv0.return_id"
                                "         )"
                                "   ))"
                                "   AND (rl.source_order_id = :oid"
                                "        OR rl.source_line_id IN ("
                                "            SELECT l2.line_id FROM std_sales_order_lines l2"
                                "            WHERE l2.order_id = :oid"
                                "        ))"
                            ),
                            {"oid": raw_row["order_id"]},
                        )
                        linked_ret_cents = round_cents_decimal(Decimal(str(linked_ret_dec or 0)))
                        orphan_rev_return = linked_ret_cents < 0
                        net_amt_cents = (
                            amt_cents - linked_ret_cents
                            if (
                                amt_cents is not None
                                and amt_status == "from_lines"
                                and not orphan_rev_return
                            )
                            else None
                        )
                        if orphan_rev_return:
                            net_status = "关联反向退货金额大于正向退货（待核，不向上虚增净销售）"
                        detail_out = {
                            "doc_no": raw_row["doc_no"],
                            "business_date": raw_row["business_date"],
                            "customer_name": raw_row["customer_name"],
                            "route_name": raw_row["route_name"],
                            "amount_cents": amt_cents,
                            "amount_label": amt_label,
                            "amount_source": amt_source,
                            "amount_status": amt_status,
                            "returns_cents": linked_ret_cents if not orphan_rev_return else None,
                            "net_amount_cents": net_amt_cents,
                            "order_status": o_status,
                            "line_count": line_cnt,
                            "lines": order_lines_out,
                            "lines_truncated": line_cnt > len(order_lines_out),
                            "net_sales_status": net_status,
                        }
                        if amb_rows:
                            detail_out["ambiguous_rows"] = amb_rows
                if detail_out is None:
                    raise HTTPException(status_code=404, detail="not found or not permitted")
                if not dedup_check(s, tenant, "detail_link", sig):
                    raise HTTPException(status_code=410, detail="link already used")
                log_event(s, tenant, "detail_link_open", actor=user, payload={"doc": doc})
        except HTTPException as exc:
            if wants_html:
                q_str = request.url.query
                cur_url = f"{request.url.path}?{q_str}" if q_str else request.url.path
                is_demo_req = demo == 1 and os.getenv("SMB_DEMO_MODE") == "1"
                return _render_detail_error_html(
                    exc.status_code,
                    str(exc.detail or ""),
                    show_login=(exc.status_code == 401),
                    demo=is_demo_req,
                    next_url=cur_url,
                )
            raise

        is_demo_src = (tenant, user, role) == DEMO_IDENTITY
        source_label = "演示数据" if is_demo_src else "企业数据"
        if wants_html:
            return HTMLResponse(
                content=_render_detail_receipt_html(
                    doc, detail_out, source_label, demo=is_demo_src
                ),
                headers={"Cache-Control": "no-store, private", "X-Robots-Tag": "noindex, nofollow"},
            )
        return {
            "doc": doc,
            "detail": detail_out,
            "source": source_label,
        }

    @app.get("/api/admin/scheduler/status")
    def api_admin_scheduler_status(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> Response:
        from fastapi.responses import JSONResponse

        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_not_demo(viewer, label="定时调度器状态查看")
        require_roles(viewer, BOSS_ADMIN_ROLES, label="定时调度器状态查看")
        return JSONResponse(
            content=scheduler_runtime.status_snapshot(tenant_id=viewer.tenant_id),
            headers={"Cache-Control": "no-store, private", "Pragma": "no-cache"},
        )

    return app
