"""本地多账号开箱初始化、登录/注销、自助改密与管理员分权后台路由（V21-WO-05）。

安全铁律：
1. /api/auth/setup 仅在尚无活跃 boss/admin 时开放，底层由咨询锁原子防抢注；
2. 登录接入 IP+账号双维度防爆破（429 + Retry-After），返回跳转地址严格防开放重定向；
3. 全部写接口强制同源 CSRF 校验（require_same_origin(require_csrf_header=True)）；
4. /api/admin/* 仅限非 Demo、非只读令牌的 boss / admin，全部查询与写入在 rls_session 内执行。
"""

from __future__ import annotations

import contextlib
import os
import secrets
from pathlib import Path
from secrets import compare_digest
from typing import Annotated, Any, Literal
from urllib.parse import quote, urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from shangmao.api.cockpit_auth import (
    BOSS_ADMIN_ROLES,
    ViewerContext,
    require_not_demo,
    require_roles,
    require_same_origin,
    resolve_viewer,
)
from shangmao.api.legal import inject_agpl_footer
from shangmao.auth.api_tokens import (
    build_workbuddy_mcp_snippets,
    create_personal_api_token,
    list_api_tokens,
    revoke_api_token,
)
from shangmao.auth.host_guard import is_direct_loopback_request, parse_allowed_hosts
from shangmao.auth.network_info import (
    check_remote_https_connectivity,
    detect_lan_ipv4_addresses,
    load_remote_access_config,
    save_remote_access_config,
    validate_public_base_url,
)
from shangmao.auth.qr_login import (
    DEFAULT_QR_TTL_SECONDS,
    QrTicketError,
    issue_qr_ticket,
    redeem_qr_ticket,
    revoke_qr_ticket,
)
from shangmao.auth.qr_svg import render_qr_svg
from shangmao.auth.rate_limit import resolve_client_ip
from shangmao.auth.service import (
    ROLE_LABELS_ZH,
    AuthError,
    admin_reset_user_password,
    authenticate_password,
    bootstrap_initial_admin,
    change_own_password,
    create_readonly_api_token,
    create_user_account,
    detect_sole_data_tenant,
    has_any_admin,
    list_auth_audit_logs,
    list_user_accounts,
    record_auth_audit,
    update_user_account,
)
from shangmao.auth.sessions import (
    SESSION_COOKIE_NAME,
    clear_session_cookie,
    is_secure_request,
    revoke_session_by_token,
    set_session_cookie,
    validate_token,
)
from shangmao.config import config_directory, template_dir
from shangmao.db.engine import app_engine
from shangmao.db.session import rls_session
from shangmao.security.egress import is_zero_egress_locked
from shangmao.security.startup_guard import is_loopback_host

LocalCredentials = Annotated[HTTPBasicCredentials | None, Depends(HTTPBasic(auto_error=False))]
_STATIC_AUTH = Path(__file__).parent / "static" / "auth"

_NO_STORE_HEADERS = {
    "Cache-Control": "no-store, private",
    "Pragma": "no-cache",
}


def is_mobile_user_agent(user_agent: str) -> bool:
    """识别手机浏览器 UA（iPhone/Android Mobile/微信移动端），登录后自动优先进手机版 /m。"""
    ua = (user_agent or "").lower()
    if not ua:
        return False
    if "ipad" in ua or "tablet" in ua:
        return False
    return any(
        tok in ua for tok in ("iphone", "ipod", "android", "mobile", "harmonyos", "windows phone")
    )


def sanitize_next_url(raw: str | None, *, default: str = "/cockpit") -> str:
    """严格清洗登录后跳转目标，仅允许站内相对路径，彻底阻断开放重定向（Open Redirect）。"""
    candidate = (raw or "").strip()
    if not candidate:
        return default
    if not candidate.startswith("/") or candidate.startswith("//") or "\\" in candidate:
        return default
    if any(ord(ch) < 32 for ch in candidate):
        return default
    parsed = urlparse(candidate)
    if parsed.scheme or parsed.netloc:
        return default
    if parsed.path in {"/login", "/setup"}:
        return default
    return candidate


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SetupAdminRequest(_StrictModel):
    tenant_id: str = Field(default="default", min_length=1, max_length=64)
    username: str = Field(min_length=2, max_length=64)
    display_name: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=128)
    role: Literal["boss", "admin"] = "boss"
    setup_token: str | None = Field(default=None, max_length=256)


class LoginRequest(_StrictModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)
    tenant_id: str = Field(default="", max_length=64)
    next_url: str = Field(default="", max_length=256)


class ChangePasswordRequest(_StrictModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=1, max_length=128)
    keep_current_session: bool = True


class AdminCreateUserRequest(_StrictModel):
    username: str = Field(min_length=2, max_length=64)
    display_name: str = Field(min_length=1, max_length=80)
    role: Literal["boss", "admin", "finance", "ops", "scm", "sales"]
    password: str = Field(min_length=1, max_length=128)
    sales_rep_id: str | None = Field(default=None, max_length=64)
    must_change_password: bool = True


class AdminUpdateUserRequest(_StrictModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=80)
    role: Literal["boss", "admin", "finance", "ops", "scm", "sales"] | None = None
    sales_rep_id: str | None = Field(default=None, max_length=64)
    is_active: bool | None = None


class AdminResetPasswordRequest(_StrictModel):
    new_password: str = Field(min_length=1, max_length=128)
    must_change_password: bool = True


class AdminCreateApiTokenRequest(_StrictModel):
    label: str = Field(default="readonly_mcp", min_length=1, max_length=80)
    ttl_days: int = Field(default=90, ge=1, le=365)


class IssueQrRequest(_StrictModel):
    mode: Literal["lan", "public", "current"] = "lan"
    lan_ip: str = Field(default="", max_length=64)
    target_user_pk: int | None = Field(default=None, gt=0)
    ttl_seconds: int = Field(default=DEFAULT_QR_TTL_SECONDS, ge=15, le=120)


class RedeemQrRequest(_StrictModel):
    token: str = Field(min_length=20, max_length=256)


class RemoteAccessUpdateRequest(_StrictModel):
    public_base_url: str = Field(default="", max_length=256)


class RemoteAccessCheckRequest(_StrictModel):
    public_base_url: str | None = Field(default=None, max_length=256)


def _auth_error_response(exc: AuthError) -> HTTPException:
    headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after > 0 else None
    return HTTPException(status_code=exc.status_code, detail=str(exc), headers=headers)


def _require_admin_viewer(
    request: Request,
    credentials: LocalCredentials,
    local_identity: tuple[str, str, str] | None,
    *,
    demo: int = 0,
    is_write: bool = False,
) -> ViewerContext:
    viewer = resolve_viewer(request, demo, credentials, local_identity)
    require_not_demo(viewer, label="权限与账号管理")
    require_roles(viewer, BOSS_ADMIN_ROLES, label="权限与账号管理")
    if is_write:
        require_same_origin(request, require_csrf_header=True)
    return viewer


def _request_origin(request: Request) -> str:
    scheme = "https" if is_secure_request(request) else request.url.scheme
    host = request.headers.get("Host") or request.url.netloc or "127.0.0.1:8000"
    return f"{scheme}://{host}".rstrip("/")


def _request_port_suffix(request: Request) -> str:
    host_hdr = (request.headers.get("Host") or "").strip()
    if host_hdr and not host_hdr.startswith("[") and ":" in host_hdr:
        port = host_hdr.rsplit(":", 1)[1]
        if port.isdigit() and port not in {"80", "443"}:
            return f":{port}"
        return ""
    port_num = request.url.port
    if port_num and port_num not in {80, 443}:
        return f":{port_num}"
    return ""


def build_auth_router(
    *,
    local_identity: tuple[str, str, str] | None = None,
    config_dir: Path | None = None,
    bound_host: str = "127.0.0.1",
    bound_port: int | None = None,
) -> APIRouter:
    """构建认证页面、会话接口、扫码授权与管理员分权后台路由。"""
    lan_enabled = not is_loopback_host(bound_host)
    router = APIRouter()

    @router.get("/setup", response_class=HTMLResponse)
    def setup_page() -> HTMLResponse:
        html = inject_agpl_footer((_STATIC_AUTH / "setup.html").read_text(encoding="utf-8"))
        return HTMLResponse(content=html, headers=_NO_STORE_HEADERS)

    @router.get("/login", response_class=HTMLResponse)
    def login_page() -> HTMLResponse:
        html = inject_agpl_footer((_STATIC_AUTH / "login.html").read_text(encoding="utf-8"))
        return HTMLResponse(content=html, headers=_NO_STORE_HEADERS)

    @router.get("/qr-login", response_class=HTMLResponse)
    def qr_login_page() -> HTMLResponse:
        html = inject_agpl_footer((_STATIC_AUTH / "qr_login.html").read_text(encoding="utf-8"))
        headers = {
            **_NO_STORE_HEADERS,
            "Referrer-Policy": "no-referrer",
            "X-Robots-Tag": "noindex, nofollow",
        }
        return HTMLResponse(content=html, headers=headers)

    @router.get("/api/auth/status")
    def api_auth_status() -> JSONResponse:
        return JSONResponse(
            content={
                "needs_setup": not has_any_admin(),
                "demo_enabled": os.getenv("SMB_DEMO_MODE") == "1",
            },
            headers=_NO_STORE_HEADERS,
        )

    def _is_loopback_setup_peer(request: Request) -> bool:
        """检查是否为纯本机回环直连（拒绝反代头及非回环 Host/Origin/Referer）。"""
        if os.getenv("SMB_ALLOW_REMOTE_SETUP") == "1":
            return True
        return is_direct_loopback_request(request)

    def _is_strict_loopback_peer(request: Request) -> bool:
        """严格检查是否为纯本机回环直连（不认任何远程放行环境变量与转发头）。"""
        return is_direct_loopback_request(request)

    def _resolve_required_setup_token() -> tuple[str | None, Path | None]:
        """当实例显式配置 SMB_SETUP_TOKEN 或处于公网/局域网暴露态时，启用本地一次性初始化口令。"""
        if os.getenv("SMB_ALLOW_REMOTE_SETUP") == "1":
            return None, None
        env_tok = (os.getenv("SMB_SETUP_TOKEN") or "").strip()
        if env_tok:
            return env_tok, None
        pub_env = (os.getenv("SMB_PUBLIC_BASE_URL") or "").strip()
        pub_saved = load_remote_access_config(config_dir).public_base_url.strip()
        if not (lan_enabled or pub_env or pub_saved):
            return None, None
        tok_path = config_directory(config_dir) / ".setup_bootstrap_token"
        if tok_path.is_symlink():
            tok_path.unlink()
        if tok_path.is_file():
            existing = tok_path.read_text(encoding="utf-8").strip()
            if existing:
                return existing, tok_path
        generated = secrets.token_urlsafe(32)
        tok_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(tok_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, (generated + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        return generated, tok_path

    @router.get("/local-enter", response_class=HTMLResponse)
    def local_enter_page(request: Request) -> HTMLResponse:
        if not _is_strict_loopback_peer(request):
            raise HTTPException(403, "本机快捷直达仅限本机回环 127.0.0.1 访问")
        html = inject_agpl_footer((_STATIC_AUTH / "local_enter.html").read_text(encoding="utf-8"))
        headers = {
            **_NO_STORE_HEADERS,
            "Referrer-Policy": "no-referrer",
            "X-Robots-Tag": "noindex, nofollow",
        }
        return HTMLResponse(content=html, headers=headers)

    @router.post("/api/auth/setup")
    def api_auth_setup(request: Request, body: SetupAdminRequest) -> JSONResponse:
        require_same_origin(request, require_csrf_header=True)
        if not _is_loopback_setup_peer(request):
            raise HTTPException(
                403,
                "出于安全保护，首次创建管理员必须在本机浏览器访问 127.0.0.1 完成（已拦截远端抢注）",
            )
        expected_setup_token, token_file_path = _resolve_required_setup_token()
        if expected_setup_token is not None:
            provided = (
                (body.setup_token or "").strip()
                or request.headers.get("X-SMB-Setup-Token", "").strip()
            )
            if not provided or not compare_digest(
                provided.encode("utf-8"), expected_setup_token.encode("utf-8")
            ):
                hint = (
                    f"（请在本机读取 {token_file_path.name} 或环境变量 SMB_SETUP_TOKEN）"
                    if token_file_path is not None
                    else "（请填写本机环境变量 SMB_SETUP_TOKEN）"
                )
                raise HTTPException(
                    403,
                    f"当前实例已开启外网/局域网暴露保护，首次初始化必须核验本机一次性口令{hint}",
                )
        effective_tenant_id = body.tenant_id
        if effective_tenant_id.strip() == "default":
            try:
                cand_count, sole_tid = detect_sole_data_tenant()
            except Exception:
                cand_count, sole_tid = 0, None
            if cand_count == 1 and sole_tid:
                effective_tenant_id = sole_tid
            elif cand_count > 1:
                raise HTTPException(
                    409,
                    "检测到库内存在多个企业账套数据，请手动填写目标企业账套标识后再初始化",
                )
        client_ip = resolve_client_ip(request)
        ua = request.headers.get("User-Agent", "")
        try:
            res = bootstrap_initial_admin(
                tenant_id=effective_tenant_id,
                username=body.username,
                display_name=body.display_name,
                password=body.password,
                role=body.role,
                client_ip=client_ip,
                user_agent=ua,
            )
        except AuthError as exc:
            raise _auth_error_response(exc) from None
        if token_file_path is not None:
            with contextlib.suppress(OSError):
                token_file_path.unlink(missing_ok=True)

        default_home = "/m" if is_mobile_user_agent(ua) else "/cockpit"
        resp = JSONResponse(
            status_code=201,
            content={
                "ok": True,
                "redirect": default_home,
                "user": {
                    "user_pk": res.session.user_pk,
                    "tenant_id": res.session.tenant_id,
                    "username": res.session.username,
                    "display_name": res.session.display_name,
                    "role": res.session.role,
                },
            },
            headers=_NO_STORE_HEADERS,
        )
        set_session_cookie(resp, res.raw_token, secure=is_secure_request(request))
        return resp

    @router.post("/api/auth/login")
    def api_auth_login(request: Request, body: LoginRequest) -> JSONResponse:
        require_same_origin(request, require_csrf_header=True)
        client_ip = resolve_client_ip(request)
        ua = request.headers.get("User-Agent", "")
        try:
            res = authenticate_password(
                username=body.username,
                password=body.password,
                tenant_id=body.tenant_id,
                client_ip=client_ip,
                user_agent=ua,
            )
        except AuthError as exc:
            raise _auth_error_response(exc) from None

        default_home = "/m" if is_mobile_user_agent(ua) else "/cockpit"
        target = sanitize_next_url(body.next_url, default=default_home)
        if is_mobile_user_agent(ua) and target == "/cockpit":
            target = "/m"
        resp = JSONResponse(
            content={
                "ok": True,
                "redirect": target,
                "user": {
                    "user_pk": res.session.user_pk,
                    "tenant_id": res.session.tenant_id,
                    "username": res.session.username,
                    "display_name": res.session.display_name,
                    "role": res.session.role,
                    "sales_rep_id": res.session.sales_rep_id,
                    "must_change_password": res.session.must_change_password,
                },
            },
            headers=_NO_STORE_HEADERS,
        )
        set_session_cookie(resp, res.raw_token, secure=is_secure_request(request))
        return resp

    @router.post("/api/auth/logout")
    def api_auth_logout(request: Request) -> JSONResponse:
        require_same_origin(request, require_csrf_header=True)
        raw_token = request.cookies.get(SESSION_COOKIE_NAME, "").strip()
        if raw_token:
            sess = validate_token(raw_token, kind="web", touch=False)
            revoke_session_by_token(raw_token, reason="logout")
            if sess is not None:
                record_auth_audit(
                    tenant_id=sess.tenant_id,
                    event_type="logout",
                    username=sess.username,
                    actor_user_id=sess.username,
                    client_ip=resolve_client_ip(request),
                    user_agent=request.headers.get("User-Agent", ""),
                    success=True,
                )
        resp = JSONResponse(content={"ok": True, "redirect": "/login"}, headers=_NO_STORE_HEADERS)
        clear_session_cookie(resp, secure=is_secure_request(request))
        return resp

    @router.get("/api/auth/me")
    def api_auth_me(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> JSONResponse:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        can_manage = (
            viewer.role in BOSS_ADMIN_ROLES and not viewer.is_demo and not viewer.read_only_token
        )
        return JSONResponse(
            content={
                "tenant_id": viewer.tenant_id,
                "user_id": viewer.user_id,
                "role": viewer.role,
                "role_label": ROLE_LABELS_ZH.get(viewer.role, viewer.role),
                "is_demo": viewer.is_demo,
                "auth_method": viewer.auth_method,
                "user_pk": viewer.user_pk,
                "username": viewer.username,
                "display_name": viewer.display_name or viewer.user_id,
                "sales_rep_id": viewer.sales_rep_id,
                "read_only_token": viewer.read_only_token,
                "must_change_password": viewer.must_change_password,
                "can_manage_users": can_manage,
            },
            headers=_NO_STORE_HEADERS,
        )

    @router.post("/api/auth/change-password")
    def api_auth_change_password(
        request: Request,
        body: ChangePasswordRequest,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> JSONResponse:
        require_same_origin(request, require_csrf_header=True)
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_not_demo(viewer, label="修改密码")
        if viewer.auth_method != "session" or viewer.user_pk is None or not viewer.username:
            raise HTTPException(400, "仅本地多账号登录用户支持在此修改密码")

        raw_cookie = request.cookies.get(SESSION_COOKIE_NAME, "").strip()
        keep_token = raw_cookie if body.keep_current_session else ""
        try:
            change_own_password(
                tenant_id=viewer.tenant_id,
                user_pk=viewer.user_pk,
                username=viewer.username,
                current_password=body.current_password,
                new_password=body.new_password,
                keep_raw_token=keep_token,
                client_ip=resolve_client_ip(request),
            )
        except AuthError as exc:
            raise _auth_error_response(exc) from None

        resp = JSONResponse(
            content={"ok": True, "relogin_required": not body.keep_current_session},
            headers=_NO_STORE_HEADERS,
        )
        if not body.keep_current_session:
            clear_session_cookie(resp, secure=is_secure_request(request))
        return resp

    # ============ 管理员账号与权限管理接口（仅 boss/admin 非 Demo） ============

    @router.get("/api/admin/users")
    def api_admin_list_users(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> JSONResponse:
        viewer = _require_admin_viewer(
            request, credentials, local_identity, demo=demo, is_write=False
        )
        with rls_session(viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()) as s:
            accounts = list_user_accounts(s, tenant_id=viewer.tenant_id)
            reps = [
                str(r)
                for r in s.scalars(
                    text(
                        "SELECT DISTINCT rep_user_id FROM std_assignments"
                        " WHERE tenant_id = :t AND valid_to IS NULL"
                        " ORDER BY rep_user_id"
                    ),
                    {"t": viewer.tenant_id},
                ).all()
                if r
            ]
        return JSONResponse(
            content={
                "tenant_id": viewer.tenant_id,
                "users": [a.to_public_dict() for a in accounts],
                "roles": [
                    {"id": rid, "label": ROLE_LABELS_ZH[rid]}
                    for rid in ("boss", "admin", "finance", "ops", "scm", "sales")
                ],
                "sales_rep_candidates": reps,
            },
            headers=_NO_STORE_HEADERS,
        )

    @router.post("/api/admin/users", status_code=201)
    def api_admin_create_user(
        request: Request,
        body: AdminCreateUserRequest,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> JSONResponse:
        viewer = _require_admin_viewer(
            request, credentials, local_identity, demo=demo, is_write=True
        )
        actor = viewer.username or viewer.user_id
        try:
            with rls_session(
                viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
            ) as s:
                acct = create_user_account(
                    s,
                    tenant_id=viewer.tenant_id,
                    username=body.username,
                    display_name=body.display_name,
                    role=body.role,
                    password=body.password,
                    sales_rep_id=body.sales_rep_id,
                    must_change_password=body.must_change_password,
                    created_by=actor,
                )
        except AuthError as exc:
            raise _auth_error_response(exc) from None

        record_auth_audit(
            tenant_id=viewer.tenant_id,
            event_type="user_created",
            username=acct.username,
            actor_user_id=actor,
            client_ip=resolve_client_ip(request),
            user_agent=request.headers.get("User-Agent", ""),
            success=True,
            detail={"role": acct.role, "sales_rep_id": acct.sales_rep_id},
        )
        return JSONResponse(
            status_code=201,
            content={"ok": True, "user": acct.to_public_dict()},
            headers=_NO_STORE_HEADERS,
        )

    @router.patch("/api/admin/users/{user_pk}")
    def api_admin_update_user(
        user_pk: int,
        request: Request,
        body: AdminUpdateUserRequest,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> JSONResponse:
        viewer = _require_admin_viewer(
            request, credentials, local_identity, demo=demo, is_write=True
        )
        actor = viewer.username or viewer.user_id
        update_rep = "sales_rep_id" in body.model_fields_set
        try:
            with rls_session(
                viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
            ) as s:
                acct, revoked = update_user_account(
                    s,
                    tenant_id=viewer.tenant_id,
                    user_pk=user_pk,
                    display_name=body.display_name,
                    role=body.role,
                    sales_rep_id=body.sales_rep_id,
                    update_sales_rep=update_rep,
                    is_active=body.is_active,
                )
                if body.role is not None or body.is_active is not None:
                    from shangmao.api import cloud_advisor as _cloud_advisor

                    # 同时清理 username 与 sales_rep_id（覆盖所有可能的 effective_rls_user_id）
                    _cloud_advisor.invalidate_cloud_advisor_cache(
                        s,
                        tenant_id=viewer.tenant_id,
                        user_id=acct.username,
                    )
                    if acct.sales_rep_id and acct.sales_rep_id != acct.username:
                        _cloud_advisor.invalidate_cloud_advisor_cache(
                            s,
                            tenant_id=viewer.tenant_id,
                            user_id=acct.sales_rep_id,
                        )
        except AuthError as exc:
            raise _auth_error_response(exc) from None

        record_auth_audit(
            tenant_id=viewer.tenant_id,
            event_type="user_updated",
            username=acct.username,
            actor_user_id=actor,
            client_ip=resolve_client_ip(request),
            user_agent=request.headers.get("User-Agent", ""),
            success=True,
            detail={
                "user_pk": user_pk,
                "role": acct.role,
                "sales_rep_id": acct.sales_rep_id,
                "is_active": acct.is_active,
                "sessions_revoked": revoked,
            },
        )
        return JSONResponse(
            content={"ok": True, "user": acct.to_public_dict(), "sessions_revoked": revoked},
            headers=_NO_STORE_HEADERS,
        )

    @router.post("/api/admin/users/{user_pk}/reset-password")
    def api_admin_reset_password(
        user_pk: int,
        request: Request,
        body: AdminResetPasswordRequest,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> JSONResponse:
        viewer = _require_admin_viewer(
            request, credentials, local_identity, demo=demo, is_write=True
        )
        actor = viewer.username or viewer.user_id
        try:
            with rls_session(
                viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
            ) as s:
                acct, revoked = admin_reset_user_password(
                    s,
                    tenant_id=viewer.tenant_id,
                    user_pk=user_pk,
                    new_password=body.new_password,
                    must_change_password=body.must_change_password,
                )
        except AuthError as exc:
            raise _auth_error_response(exc) from None

        record_auth_audit(
            tenant_id=viewer.tenant_id,
            event_type="password_reset",
            username=acct.username,
            actor_user_id=actor,
            client_ip=resolve_client_ip(request),
            user_agent=request.headers.get("User-Agent", ""),
            success=True,
            detail={"user_pk": user_pk, "revoked_sessions": revoked},
        )
        return JSONResponse(
            content={"ok": True, "user": acct.to_public_dict(), "revoked_sessions": revoked},
            headers=_NO_STORE_HEADERS,
        )

    @router.post("/api/admin/users/{user_pk}/revoke-sessions")
    def api_admin_revoke_sessions(
        user_pk: int,
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> JSONResponse:
        viewer = _require_admin_viewer(
            request, credentials, local_identity, demo=demo, is_write=True
        )
        actor = viewer.username or viewer.user_id
        with rls_session(viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()) as s:
            target = (
                s.execute(
                    text(
                        "SELECT user_pk, username FROM sys_users"
                        " WHERE tenant_id = :t AND user_pk = :pk"
                    ),
                    {"t": viewer.tenant_id, "pk": user_pk},
                )
                .mappings()
                .first()
            )
            if target is None:
                raise HTTPException(404, "未找到指定员工账号")
            revoked_rows = s.execute(
                text(
                    "UPDATE sys_sessions"
                    " SET revoked_at = now(), revoke_reason = 'admin_force_logout'"
                    " WHERE tenant_id = :t AND user_pk = :pk AND revoked_at IS NULL"
                    " RETURNING session_id"
                ),
                {"t": viewer.tenant_id, "pk": user_pk},
            ).all()
            revoked_tok_rows = s.execute(
                text(
                    "UPDATE sys_api_tokens"
                    " SET revoked_at = now(), revoked_reason = 'admin_force_logout'"
                    " WHERE tenant_id = :t AND user_pk = :pk AND revoked_at IS NULL"
                    " RETURNING token_id"
                ),
                {"t": viewer.tenant_id, "pk": user_pk},
            ).all()
            revoked = len(revoked_rows)
            revoked_tokens = len(revoked_tok_rows)
            target_username = str(target["username"])

        record_auth_audit(
            tenant_id=viewer.tenant_id,
            event_type="sessions_revoked",
            username=target_username,
            actor_user_id=actor,
            client_ip=resolve_client_ip(request),
            user_agent=request.headers.get("User-Agent", ""),
            success=True,
            detail={
                "user_pk": user_pk,
                "revoked_sessions": revoked,
                "revoked_api_tokens": revoked_tokens,
            },
        )
        return JSONResponse(
            content={
                "ok": True,
                "user_pk": user_pk,
                "revoked_sessions": revoked,
                "revoked_api_tokens": revoked_tokens,
            },
            headers=_NO_STORE_HEADERS,
        )

    @router.post("/api/admin/users/{user_pk}/api-tokens", status_code=201)
    def api_admin_create_token(
        user_pk: int,
        request: Request,
        body: AdminCreateApiTokenRequest,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> JSONResponse:
        viewer = _require_admin_viewer(
            request, credentials, local_identity, demo=demo, is_write=True
        )
        actor = viewer.username or viewer.user_id
        with rls_session(viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()) as s:
            target = (
                s.execute(
                    text(
                        "SELECT user_pk, username, is_active FROM sys_users"
                        " WHERE tenant_id = :t AND user_pk = :pk"
                    ),
                    {"t": viewer.tenant_id, "pk": user_pk},
                )
                .mappings()
                .first()
            )
            if target is None:
                raise HTTPException(404, "未找到指定员工账号")
            if not bool(target["is_active"]):
                raise HTTPException(400, "已停用账号不能签发只读令牌")
            target_username = str(target["username"])

        sid, raw_token = create_readonly_api_token(
            tenant_id=viewer.tenant_id,
            user_pk=user_pk,
            label=body.label,
            ttl_days=body.ttl_days,
            client_ip=resolve_client_ip(request),
            created_by=actor,
        )
        record_auth_audit(
            tenant_id=viewer.tenant_id,
            event_type="api_token_created",
            username=target_username,
            actor_user_id=actor,
            client_ip=resolve_client_ip(request),
            user_agent=request.headers.get("User-Agent", ""),
            success=True,
            detail={"token_id": sid, "session_id": sid, "label": body.label, "read_only": True},
        )
        remote_cfg = load_remote_access_config(config_dir)
        mcp_base = remote_cfg.public_base_url or "http://127.0.0.1:8100"
        return JSONResponse(
            status_code=201,
            content={
                "ok": True,
                "token_id": sid,
                "session_id": sid,
                "username": target_username,
                "label": body.label,
                "read_only": True,
                "token": raw_token,
                "snippets": build_workbuddy_mcp_snippets(
                    token_placeholder=raw_token,
                    http_base_url=mcp_base,
                ),
            },
            headers=_NO_STORE_HEADERS,
        )

    @router.get("/api/admin/audit-logs")
    def api_admin_audit_logs(
        request: Request,
        credentials: LocalCredentials,
        limit: int = Query(default=50, ge=1, le=200),
        demo: int = 0,
    ) -> JSONResponse:
        viewer = _require_admin_viewer(
            request, credentials, local_identity, demo=demo, is_write=False
        )
        with rls_session(viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()) as s:
            logs: list[dict[str, Any]] = list_auth_audit_logs(
                s, tenant_id=viewer.tenant_id, limit=limit
            )
        return JSONResponse(
            content={"tenant_id": viewer.tenant_id, "logs": logs},
            headers=_NO_STORE_HEADERS,
        )

    # ============ 手机扫码访问、60 秒一次性扫码授权与外网 HTTPS 配置（V21-WO-06） ============

    @router.get("/api/access/mobile-qr")
    def api_access_mobile_qr(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> JSONResponse:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        port_suffix = _request_port_suffix(request)
        lan_ips = detect_lan_ipv4_addresses()
        lan_entries: list[dict[str, str]] = []
        for ip in lan_ips:
            base = f"http://{ip}{port_suffix}"
            login_url = f"{base}/m?demo=1" if viewer.is_demo else f"{base}/login?next=/m"
            mobile_url = f"{base}/m?demo=1" if viewer.is_demo else f"{base}/m"
            lan_entries.append(
                {
                    "ip": ip,
                    "base_url": base,
                    "login_url": login_url,
                    "mobile_url": mobile_url,
                    "svg": render_qr_svg(login_url, aria_label=f"局域网扫码 {ip}"),
                }
            )
        current_base = _request_origin(request)
        if not lan_entries:
            fallback_url = (
                f"{current_base}/m?demo=1" if viewer.is_demo else f"{current_base}/login?next=/m"
            )
            lan_entries.append(
                {
                    "ip": "current",
                    "base_url": current_base,
                    "login_url": fallback_url,
                    "mobile_url": f"{current_base}/m",
                    "svg": render_qr_svg(fallback_url, aria_label="当前地址扫码"),
                }
            )

        remote_cfg = load_remote_access_config(config_dir)
        public_entry: dict[str, str] | None = None
        if remote_cfg.public_base_url:
            pbase = remote_cfg.public_base_url
            p_login = f"{pbase}/m?demo=1" if viewer.is_demo else f"{pbase}/login?next=/m"
            p_mobile = f"{pbase}/m?demo=1" if viewer.is_demo else f"{pbase}/m"
            public_entry = {
                "base_url": pbase,
                "source": remote_cfg.source,
                "login_url": p_login,
                "mobile_url": p_mobile,
                "svg": render_qr_svg(p_login, aria_label="外网 HTTPS 手机扫码"),
            }

        effective_port = (
            bound_port or request.url.port or (443 if request.url.scheme == "https" else 80)
        )
        return JSONResponse(
            content={
                "is_demo": viewer.is_demo,
                "lan_enabled": lan_enabled,
                "bound_host": bound_host,
                "bound_port": effective_port,
                "lan_ips": lan_ips,
                "lan_entries": lan_entries,
                "public_entry": public_entry,
                "one_click_qr_supported": (
                    viewer.auth_method == "session"
                    and viewer.user_pk is not None
                    and not viewer.is_demo
                    and not viewer.read_only_token
                ),
                "can_manage_remote": (
                    viewer.role in BOSS_ADMIN_ROLES
                    and not viewer.is_demo
                    and not viewer.read_only_token
                ),
            },
            headers=_NO_STORE_HEADERS,
        )

    @router.post("/api/auth/qr/issue", status_code=201)
    def api_auth_qr_issue(
        request: Request,
        body: IssueQrRequest,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> JSONResponse:
        require_same_origin(request, require_csrf_header=True)
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_not_demo(viewer, label="签发手机扫码授权码")
        if viewer.auth_method != "session" or viewer.user_pk is None:
            raise HTTPException(400, "仅本地多账号会话支持签发 60 秒一次性手机扫码授权码")

        port_suffix = _request_port_suffix(request)
        if body.mode == "public":
            remote_cfg = load_remote_access_config(config_dir)
            if not remote_cfg.public_base_url:
                raise HTTPException(400, "尚未配置外网 HTTPS 入口，请先在管理员后台完成外网设置")
            base_url = remote_cfg.public_base_url
        elif body.mode == "lan":
            if not lan_enabled:
                raise HTTPException(
                    400,
                    "当前服务仅监听本机回环地址（127.0.0.1），手机无法连接局域网二维码。"
                    "请先在终端以 `uv run smb serve --lan` 重启服务后再生成局域网扫码授权码。",
                )
            lan_ips = detect_lan_ipv4_addresses()
            chosen_ip = body.lan_ip.strip()
            if chosen_ip:
                if chosen_ip not in lan_ips:
                    raise HTTPException(400, "所选局域网 IP 不属于本机有效网卡地址")
                base_url = f"http://{chosen_ip}{port_suffix}"
            elif lan_ips:
                base_url = f"http://{lan_ips[0]}{port_suffix}"
            else:
                base_url = _request_origin(request)
        else:
            base_url = _request_origin(request)

        try:
            ticket = issue_qr_ticket(
                tenant_id=viewer.tenant_id,
                issuer_user_pk=viewer.user_pk,
                target_user_pk=body.target_user_pk,
                ttl_seconds=body.ttl_seconds,
                client_ip=resolve_client_ip(request),
                actor_username=viewer.username or viewer.user_id,
            )
        except QrTicketError as exc:
            raise HTTPException(403, str(exc)) from None

        login_url = f"{base_url}/qr-login?t={quote(ticket.raw_token, safe='')}"
        svg = render_qr_svg(login_url, aria_label="60秒一次性手机扫码登录授权码")
        return JSONResponse(
            status_code=201,
            content={
                "ok": True,
                "qr_id": ticket.qr_id,
                "mode": body.mode,
                "ttl_seconds": ticket.ttl_seconds,
                "expires_at": ticket.expires_at.isoformat(),
                "login_url": login_url,
                "svg": svg,
            },
            headers=_NO_STORE_HEADERS,
        )

    @router.post("/api/auth/qr/redeem")
    def api_auth_qr_redeem(request: Request, body: RedeemQrRequest) -> JSONResponse:
        require_same_origin(request, require_csrf_header=True)
        try:
            res = redeem_qr_ticket(
                body.token,
                client_ip=resolve_client_ip(request),
                user_agent=request.headers.get("User-Agent", ""),
            )
        except QrTicketError as exc:
            raise HTTPException(401, str(exc)) from None

        resp = JSONResponse(
            content={
                "ok": True,
                "redirect": "/m",
                "user": {
                    "user_pk": res.session.user_pk,
                    "tenant_id": res.session.tenant_id,
                    "username": res.session.username,
                    "display_name": res.session.display_name,
                    "role": res.session.role,
                    "sales_rep_id": res.session.sales_rep_id,
                },
            },
            headers=_NO_STORE_HEADERS,
        )
        set_session_cookie(resp, res.raw_session_token, secure=is_secure_request(request))
        return resp

    @router.post("/api/auth/local-enter")
    def api_auth_local_enter(request: Request, body: RedeemQrRequest) -> JSONResponse:
        require_same_origin(request, require_csrf_header=True)
        if not _is_strict_loopback_peer(request):
            raise HTTPException(403, "本机快捷直达仅限本机回环 127.0.0.1 访问")
        ua = request.headers.get("User-Agent", "")
        try:
            res = redeem_qr_ticket(
                body.token,
                client_ip=resolve_client_ip(request),
                user_agent=ua,
            )
        except QrTicketError as exc:
            raise HTTPException(401, str(exc)) from None

        default_home = "/m" if is_mobile_user_agent(ua) else "/cockpit"
        resp = JSONResponse(
            content={
                "ok": True,
                "redirect": default_home,
                "user": {
                    "user_pk": res.session.user_pk,
                    "tenant_id": res.session.tenant_id,
                    "username": res.session.username,
                    "display_name": res.session.display_name,
                    "role": res.session.role,
                    "sales_rep_id": res.session.sales_rep_id,
                },
            },
            headers=_NO_STORE_HEADERS,
        )
        set_session_cookie(resp, res.raw_session_token, secure=is_secure_request(request))
        return resp

    @router.post("/api/auth/qr/{qr_id}/revoke")
    def api_auth_qr_revoke(
        qr_id: int,
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> JSONResponse:
        require_same_origin(request, require_csrf_header=True)
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_not_demo(viewer, label="撤销扫码授权码")
        if viewer.auth_method != "session" or viewer.user_pk is None:
            raise HTTPException(400, "仅本地多账号会话支持撤销扫码授权码")
        revoked = revoke_qr_ticket(
            tenant_id=viewer.tenant_id,
            qr_id=qr_id,
            actor_user_pk=viewer.user_pk,
            actor_is_admin=viewer.role in BOSS_ADMIN_ROLES,
            actor_username=viewer.username or viewer.user_id,
            client_ip=resolve_client_ip(request),
        )
        return JSONResponse(
            content={"ok": True, "qr_id": qr_id, "revoked": revoked},
            headers=_NO_STORE_HEADERS,
        )

    @router.get("/api/admin/remote-access")
    def api_admin_get_remote_access(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> JSONResponse:
        _require_admin_viewer(request, credentials, local_identity, demo=demo, is_write=False)
        cfg = load_remote_access_config(config_dir)
        port_suffix = _request_port_suffix(request)
        lan_ips = detect_lan_ipv4_addresses()
        effective_port = (
            bound_port or request.url.port or (443 if request.url.scheme == "https" else 80)
        )
        return JSONResponse(
            content={
                "public_base_url": cfg.public_base_url,
                "source": cfg.source,
                "lan_enabled": lan_enabled,
                "bound_host": bound_host,
                "bound_port": effective_port,
                "lan_ips": lan_ips,
                "lan_urls": [f"http://{ip}{port_suffix}/m" for ip in lan_ips],
                "allowed_hosts": sorted(parse_allowed_hosts()),
                "security_tips": [
                    (
                        "你的全部生意数据始终存在自己这台电脑里，绝不上传第三方云端；"
                        "电脑保持开机不断网，手机就能随时看。"
                    ),
                    (
                        "公司 Wi-Fi 扫码需让 AI 助手切到局域网模式（smb serve --lan），"
                        "系统会自动检查数据库高强度口令，防外人乱连。"
                    ),
                    (
                        "出门用 4G/5G 看必须走带 https:// 的免费安全加密通道"
                        "（让 AI 助手代办即可），严禁直接把未加密端口暴露到公网。"
                    ),
                ],
            },
            headers=_NO_STORE_HEADERS,
        )

    @router.put("/api/admin/remote-access")
    def api_admin_save_remote_access(
        request: Request,
        body: RemoteAccessUpdateRequest,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> JSONResponse:
        viewer = _require_admin_viewer(
            request, credentials, local_identity, demo=demo, is_write=True
        )
        try:
            cfg = save_remote_access_config(body.public_base_url, config_dir=config_dir)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

        actor = viewer.username or viewer.user_id
        record_auth_audit(
            tenant_id=viewer.tenant_id,
            event_type="remote_access_updated",
            username=actor,
            actor_user_id=actor,
            client_ip=resolve_client_ip(request),
            user_agent=request.headers.get("User-Agent", ""),
            success=True,
            detail={"public_base_url": cfg.public_base_url},
        )
        return JSONResponse(
            content={
                "ok": True,
                "public_base_url": cfg.public_base_url,
                "source": cfg.source,
            },
            headers=_NO_STORE_HEADERS,
        )

    @router.post("/api/admin/remote-access/check")
    def api_admin_check_remote_access(
        request: Request,
        body: RemoteAccessCheckRequest,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> JSONResponse:
        viewer = _require_admin_viewer(
            request, credentials, local_identity, demo=demo, is_write=True
        )
        locked, lock_reason = is_zero_egress_locked(viewer.tenant_id, config_dir)
        if locked:
            raise HTTPException(
                403, f"零外传模式已锁定，禁止发起外网 HTTPS 连通性探测：{lock_reason}"
            )
        raw_target = (
            body.public_base_url
            if body.public_base_url is not None
            else load_remote_access_config(config_dir).public_base_url
        )
        try:
            normalized = validate_public_base_url(raw_target)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        result = check_remote_https_connectivity(
            normalized, tenant_id=viewer.tenant_id, config_dir=config_dir
        )
        return JSONResponse(content=result, headers=_NO_STORE_HEADERS)

    # ============ 个人与管理员只读 API Token / WorkBuddy MCP 接入（V21-WO-10） ============

    def _require_session_user_for_tokens(
        request: Request,
        credentials: LocalCredentials,
        *,
        demo: int,
        is_write: bool,
    ) -> ViewerContext:
        if is_write:
            require_same_origin(request, require_csrf_header=True)
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_not_demo(viewer, label="AI 工作台只读密钥管理")
        if viewer.auth_method != "session" or viewer.user_pk is None:
            raise HTTPException(400, "请使用企业员工账号登录后再管理个人只读密钥")
        return viewer

    @router.get("/api/auth/api-tokens")
    def api_list_my_tokens(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> JSONResponse:
        viewer = _require_session_user_for_tokens(request, credentials, demo=demo, is_write=False)
        assert viewer.user_pk is not None
        tokens = list_api_tokens(tenant_id=viewer.tenant_id, user_pk=viewer.user_pk)
        remote_cfg = load_remote_access_config(config_dir)
        mcp_base = remote_cfg.public_base_url or "http://127.0.0.1:8100"
        resolved_cfg = config_directory(config_dir)
        eff_inst = resolved_cfg if resolved_cfg != template_dir() else None
        return JSONResponse(
            content={
                "tenant_id": viewer.tenant_id,
                "role": viewer.role,
                "role_label": ROLE_LABELS_ZH.get(viewer.role, viewer.role),
                "tokens": [t.to_public_dict() for t in tokens],
                "snippets": build_workbuddy_mcp_snippets(
                    http_base_url=mcp_base,
                    instance_dir=eff_inst,
                    include_local_paths=(viewer.role in BOSS_ADMIN_ROLES),
                ),
            },
            headers=_NO_STORE_HEADERS,
        )

    @router.post("/api/auth/api-tokens", status_code=201)
    def api_create_my_token(
        request: Request,
        body: AdminCreateApiTokenRequest,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> JSONResponse:
        viewer = _require_session_user_for_tokens(request, credentials, demo=demo, is_write=True)
        assert viewer.user_pk is not None
        actor = viewer.username or viewer.user_id
        token_id, raw_token, prefix = create_personal_api_token(
            tenant_id=viewer.tenant_id,
            user_pk=viewer.user_pk,
            label=body.label,
            ttl_days=body.ttl_days,
            created_by=actor,
        )
        record_auth_audit(
            tenant_id=viewer.tenant_id,
            event_type="api_token_created",
            username=actor,
            actor_user_id=actor,
            client_ip=resolve_client_ip(request),
            user_agent=request.headers.get("User-Agent", ""),
            success=True,
            detail={
                "token_id": token_id,
                "token_prefix": prefix,
                "label": body.label,
                "ttl_days": body.ttl_days,
                "read_only": True,
                "self_service": True,
            },
        )
        remote_cfg = load_remote_access_config(config_dir)
        mcp_base = remote_cfg.public_base_url or "http://127.0.0.1:8100"
        resolved_cfg = config_directory(config_dir)
        eff_inst = resolved_cfg if resolved_cfg != template_dir() else None
        return JSONResponse(
            status_code=201,
            content={
                "ok": True,
                "token_id": token_id,
                "token_prefix": prefix,
                "label": body.label,
                "read_only": True,
                "scopes": ["readonly"],
                "token": raw_token,
                "snippets": build_workbuddy_mcp_snippets(
                    token_placeholder=raw_token,
                    http_base_url=mcp_base,
                    instance_dir=eff_inst,
                    include_local_paths=(viewer.role in BOSS_ADMIN_ROLES),
                ),
            },
            headers=_NO_STORE_HEADERS,
        )

    @router.post("/api/auth/api-tokens/{token_id}/revoke")
    def api_revoke_my_token(
        token_id: int,
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> JSONResponse:
        viewer = _require_session_user_for_tokens(request, credentials, demo=demo, is_write=True)
        assert viewer.user_pk is not None
        cnt = revoke_api_token(
            tenant_id=viewer.tenant_id,
            token_id=token_id,
            user_pk=viewer.user_pk,
            reason="self_revoked",
        )
        if cnt == 0:
            raise HTTPException(404, "未找到该有效密钥或已吊销")
        actor = viewer.username or viewer.user_id
        record_auth_audit(
            tenant_id=viewer.tenant_id,
            event_type="api_token_revoked",
            username=actor,
            actor_user_id=actor,
            client_ip=resolve_client_ip(request),
            user_agent=request.headers.get("User-Agent", ""),
            success=True,
            detail={"token_id": token_id, "self_service": True},
        )
        return JSONResponse(
            content={"ok": True, "token_id": token_id, "revoked": cnt},
            headers=_NO_STORE_HEADERS,
        )

    @router.get("/api/admin/api-tokens")
    def api_admin_list_all_tokens(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> JSONResponse:
        viewer = _require_admin_viewer(
            request, credentials, local_identity, demo=demo, is_write=False
        )
        tokens = list_api_tokens(tenant_id=viewer.tenant_id, user_pk=None)
        return JSONResponse(
            content={
                "tenant_id": viewer.tenant_id,
                "tokens": [t.to_public_dict() for t in tokens],
            },
            headers=_NO_STORE_HEADERS,
        )

    @router.post("/api/admin/api-tokens/{token_id}/revoke")
    def api_admin_revoke_any_token(
        token_id: int,
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> JSONResponse:
        viewer = _require_admin_viewer(
            request, credentials, local_identity, demo=demo, is_write=True
        )
        cnt = revoke_api_token(
            tenant_id=viewer.tenant_id,
            token_id=token_id,
            user_pk=None,
            reason="admin_revoked",
        )
        if cnt == 0:
            raise HTTPException(404, "未找到该有效密钥或已吊销")
        actor = viewer.username or viewer.user_id
        record_auth_audit(
            tenant_id=viewer.tenant_id,
            event_type="api_token_revoked",
            username="",
            actor_user_id=actor,
            client_ip=resolve_client_ip(request),
            user_agent=request.headers.get("User-Agent", ""),
            success=True,
            detail={"token_id": token_id, "admin_revoked": True},
        )
        return JSONResponse(
            content={"ok": True, "token_id": token_id, "revoked": cnt},
            headers=_NO_STORE_HEADERS,
        )

    return router
