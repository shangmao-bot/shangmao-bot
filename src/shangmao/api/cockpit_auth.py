"""驾驶舱鉴权、岗位权限矩阵与写操作安全门禁（WO-28）。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from secrets import compare_digest
from typing import Any
from urllib.parse import quote, urlparse

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.security import HTTPBasicCredentials
from sqlalchemy.exc import SQLAlchemyError

from shangmao.auth.service import has_any_admin
from shangmao.auth.sessions import SESSION_COOKIE_NAME, validate_token
from shangmao.db.engine import app_engine
from shangmao.db.session import STAFF_ROLES, system_session
from shangmao.demo import DEMO_IDENTITY
from shangmao.im.notes import IdentityUnknown, resolve_identity
from shangmao.security.startup_guard import is_loopback_host

FINANCE_ROLES: frozenset[str] = frozenset({"boss", "finance", "admin"})
BOSS_ADMIN_ROLES: frozenset[str] = frozenset({"boss", "admin"})
COST_VISIBLE_ROLES: frozenset[str] = frozenset({"boss", "finance", "admin"})
SCM_COST_ROLES: frozenset[str] = frozenset({"boss", "finance", "scm", "admin"})
STAFF_ROLE_SET: frozenset[str] = frozenset(STAFF_ROLES)
ALL_ROLES: frozenset[str] = STAFF_ROLE_SET | {"sales"}

# 10 个驾驶舱视角与允许岗位矩阵
TAB_ROLES: dict[str, frozenset[str]] = {
    "overview": ALL_ROLES,
    "weekly": ALL_ROLES,
    "operations": ALL_ROLES,
    "products": ALL_ROLES,
    "efficiency": ALL_ROLES,
    "data-ontology": STAFF_ROLE_SET,
    "finance": FINANCE_ROLES,
    "procurement": STAFF_ROLE_SET,
    "fulfillment": STAFF_ROLE_SET,
    "expenses-roi": FINANCE_ROLES,
}

# 按敏感度分档的键名片段（用于纵深防御扫雷，扫描投影前的原始载荷）
SENSITIVE_FIN_KEY_FRAGMENTS: tuple[str, ...] = (
    "gross_profit",
    "gp1",
    "gp2",
    "gross_margin",
    "fee_ledger",
    "ar_balance",
    "balance_cents",
    "confirmed_comp",
    "advanced_cents",
    "cost_offset",
    "settled_cents",
    "bank_cents",
    "missing_cost_revenue",
)

SENSITIVE_SCM_COST_KEY_FRAGMENTS: tuple[str, ...] = (
    "unit_cost",
    "cost_cents",
    "inventory_value",
    "stock_value",
    "total_po_amount",
    "min_unit_price_cents",
    "max_unit_price_cents",
)

SENSITIVE_STAFF_KEY_FRAGMENTS: tuple[str, ...] = (
    "quarantine_pending",
)

# 禁止在 sales 响应载荷中出现的敏感键片段（兼容既有接口并补齐漏检片段）
SENSITIVE_SALES_KEY_FRAGMENTS: tuple[str, ...] = (
    *SENSITIVE_SCM_COST_KEY_FRAGMENTS,
    *SENSITIVE_FIN_KEY_FRAGMENTS,
    *SENSITIVE_STAFF_KEY_FRAGMENTS,
)

# 按岗位禁现键片段矩阵（未知角色 fail-closed 按最严 sales 口径）
ROLE_FORBIDDEN_KEY_FRAGMENTS: dict[str, tuple[str, ...]] = {
    "sales": SENSITIVE_SALES_KEY_FRAGMENTS,
    "ops": (*SENSITIVE_SCM_COST_KEY_FRAGMENTS, *SENSITIVE_FIN_KEY_FRAGMENTS),
    "scm": SENSITIVE_FIN_KEY_FRAGMENTS,
    "finance": (),
    "boss": (),
    "admin": (),
}


@dataclass(frozen=True)
class ViewerContext:
    """已认证的驾驶舱/工作台访问者上下文（统一认证链输出）。"""

    tenant_id: str
    user_id: str
    role: str
    is_demo: bool
    auth_method: str = "unknown"  # session | api_token | wecom | basic | demo
    user_pk: int | None = None
    username: str | None = None
    display_name: str | None = None
    sales_rep_id: str | None = None
    read_only_token: bool = False
    must_change_password: bool = False


def _extract_bearer_token(request: Request) -> str | None:
    raw = request.headers.get("Authorization", "").strip()
    if not raw:
        return None
    scheme, _, token = raw.partition(" ")
    if scheme.lower() != "bearer":
        return None
    return token.strip()


def _is_local_basic_peer_allowed(request: Request) -> bool:
    if os.getenv("SMB_LOCAL_BASIC_ALLOW_NON_LOOPBACK") == "1":
        return True
    peer = request.client.host if request.client else ""
    if not peer or peer == "testclient":
        return True
    return is_loopback_host(peer)


def resolve_viewer(
    request: Request,
    demo: int,
    credentials: HTTPBasicCredentials | None,
    local_identity: tuple[str, str, str] | None,
) -> ViewerContext:
    """统一认证链（V21-WO-04，cockpit / v2 / classic 工作台与 /d 共用）：

    优先级：
    0. 已认证的企微/外部认证中间件主体（im_user_bindings）；
    1. 企业有效 Session Cookie（smb_session）；
    2. 受控 API Bearer Token（只读接口 / MCP，写操作默认拒绝）；
    3. 兼容保留本机 CLI 单人 Basic Auth（仅回环访问）；
    4. 演示模式（强受控，需显式 demo=1 且 SMB_DEMO_MODE=1）。
    """
    principal = request.scope.get("user")
    if principal is not None and principal.is_authenticated:
        with system_session(engine=app_engine()) as session:
            try:
                tenant, user, role = resolve_identity(session, "wecom_app", principal.identity)
            except IdentityUnknown:
                raise HTTPException(403, "身份尚未绑定企业") from None
        return ViewerContext(
            tenant_id=tenant,
            user_id=user,
            role=role,
            is_demo=(tenant, user, role) == DEMO_IDENTITY,
            auth_method="wecom",
            username=user,
            display_name=user,
        )

    cookie_token = request.cookies.get(SESSION_COOKIE_NAME, "").strip()
    stale_cookie = False
    if cookie_token:
        sess = validate_token(cookie_token, kind="web", touch=True)
        if sess is not None:
            return ViewerContext(
                tenant_id=sess.tenant_id,
                user_id=sess.effective_rls_user_id,
                role=sess.role,
                is_demo=(sess.tenant_id, sess.effective_rls_user_id, sess.role) == DEMO_IDENTITY,
                auth_method="session",
                user_pk=sess.user_pk,
                username=sess.username,
                display_name=sess.display_name,
                sales_rep_id=sess.sales_rep_id,
                read_only_token=False,
                must_change_password=sess.must_change_password,
            )
        stale_cookie = True

    bearer_token = _extract_bearer_token(request)
    if bearer_token is not None:
        api_sess = validate_token(bearer_token, kind="api_token", touch=True)
        if api_sess is None:
            raise HTTPException(401, "API 令牌无效或已过期")
        return ViewerContext(
            tenant_id=api_sess.tenant_id,
            user_id=api_sess.effective_rls_user_id,
            role=api_sess.role,
            is_demo=(
                api_sess.tenant_id,
                api_sess.effective_rls_user_id,
                api_sess.role,
            )
            == DEMO_IDENTITY,
            auth_method="api_token",
            user_pk=api_sess.user_pk,
            username=api_sess.username,
            display_name=api_sess.display_name,
            sales_rep_id=api_sess.sales_rep_id,
            read_only_token=api_sess.read_only,
            must_change_password=api_sess.must_change_password,
        )

    if credentials and local_identity:
        if not _is_local_basic_peer_allowed(request):
            raise HTTPException(403, "本机单人 Basic 口令仅限本机回环访问，请使用账号密码登录")
        secret = os.environ.get("SMB_LOCAL_PASSWORD", "")
        if (
            secret
            and credentials.username == local_identity[1]
            and compare_digest(credentials.password.encode(), secret.encode())
        ):
            tenant, user, role = local_identity
            return ViewerContext(
                tenant_id=tenant,
                user_id=user,
                role=role,
                is_demo=(tenant, user, role) == DEMO_IDENTITY,
                auth_method="basic",
                username=user,
                display_name=user,
            )
        raise HTTPException(403, "本机工作台身份验证失败")

    if demo == 1 and os.getenv("SMB_DEMO_MODE") == "1":
        tenant, user, role = DEMO_IDENTITY
        return ViewerContext(
            tenant_id=tenant,
            user_id=user,
            role=role,
            is_demo=True,
            auth_method="demo",
            username=user,
            display_name="演示访客",
        )

    if stale_cookie:
        raise HTTPException(401, "登录会话已失效，请重新登录")

    raise HTTPException(403, "访问工作台需要已认证的企业身份")


def try_resolve_viewer(
    request: Request,
    demo: int,
    credentials: HTTPBasicCredentials | None,
    local_identity: tuple[str, str, str] | None,
) -> ViewerContext | None:
    """尝试解析访问者；未提供凭据或仅携带过期 Cookie 时返回 None，错误凭据仍抛异常。"""
    principal = request.scope.get("user")
    cookie_token = request.cookies.get(SESSION_COOKIE_NAME, "").strip()
    bearer_token = _extract_bearer_token(request)
    has_auth = bool(
        (demo == 1 and os.getenv("SMB_DEMO_MODE") == "1")
        or credentials is not None
        or (principal is not None and principal.is_authenticated)
        or bool(cookie_token)
        or bearer_token is not None
    )
    if not has_auth:
        return None
    try:
        return resolve_viewer(request, demo, credentials, local_identity)
    except HTTPException as exc:
        if exc.status_code == 401 and cookie_token and bearer_token is None and credentials is None:
            return None
        raise


def needs_login_redirect(
    request: Request,
    credentials: HTTPBasicCredentials | None,
    local_identity: tuple[str, str, str] | None,
    *,
    demo: int,
) -> bool:
    """已初始化本地多账号且当前未认证时，受保护 HTML 入口页返回服务端 302 跳转至 /login。"""
    if local_identity is not None:
        return False
    if demo == 1 and os.getenv("SMB_DEMO_MODE") == "1":
        return False
    viewer = try_resolve_viewer(request, demo, credentials, local_identity)
    if viewer is not None:
        return False
    try:
        return has_any_admin()
    except SQLAlchemyError:
        return False


def build_login_redirect(request: Request, *, fallback_path: str = "/cockpit") -> RedirectResponse:
    """构造安全的站内 302 登录跳转响应（保留原路径与查询参数，禁用缓存）。"""
    path = request.url.path or fallback_path
    if not path.startswith("/") or path.startswith("//") or "\\" in path:
        path = fallback_path
    query = request.url.query
    target = f"{path}?{query}" if query else path
    return RedirectResponse(
        url=f"/login?next={quote(target, safe='/')}",
        status_code=302,
        headers={"Cache-Control": "no-store, private", "Pragma": "no-cache"},
    )


def require_roles(viewer: ViewerContext, allowed: frozenset[str], *, label: str = "该视角") -> None:
    """岗位门禁：不在允许集合内一律抛 HTTP 403。"""
    if viewer.role not in allowed:
        raise HTTPException(403, f"当前岗位（{viewer.role}）无权访问{label}")


def require_not_demo(viewer: ViewerContext, *, label: str = "该操作") -> None:
    """只读门禁：Demo 身份与只读 API 令牌禁止一切写操作与高开销预览。"""
    if viewer.is_demo:
        raise HTTPException(403, f"演示模式只读，禁止执行{label}")
    if viewer.read_only_token:
        raise HTTPException(403, f"只读 API 令牌禁止执行{label}")


def require_same_origin(request: Request, *, require_csrf_header: bool = False) -> None:
    """同源与 CSRF 防护门禁：校验 Sec-Fetch-Site、强制 Host 非空、比对 Origin 与 X-SMB-CSRF。"""
    sec_fetch_site = request.headers.get("Sec-Fetch-Site", "").strip().lower()
    if sec_fetch_site and sec_fetch_site not in {"same-origin", "none"}:
        raise HTTPException(403, "跨站请求已被拒绝")

    csrf_hdr = request.headers.get("X-SMB-CSRF", "")
    origin = request.headers.get("Origin", "").strip()
    host = request.headers.get("Host", "").strip()
    if origin:
        if not host:
            raise HTTPException(403, "缺少 Host 请求头，已拒绝写请求")
        parsed = urlparse(origin)
        if parsed.netloc != host:
            raise HTTPException(403, "跨站写请求已被拒绝")
        if require_csrf_header and csrf_hdr != "1":
            raise HTTPException(403, "缺少同源校验头（X-SMB-CSRF）")
    elif csrf_hdr != "1":
        raise HTTPException(403, "缺少同源校验头（X-SMB-CSRF）")


def require_write_allowed(request: Request, viewer: ViewerContext) -> None:
    """WO-28C 写确认门禁：仅限 boss/finance/admin 且非 Demo 模式，带同源 CSRF 校验。"""
    require_not_demo(viewer, label="规则确认或解挂操作")
    require_roles(viewer, FINANCE_ROLES, label="规则确认与解挂写入")
    require_same_origin(request, require_csrf_header=False)


def require_module_action(
    request: Request,
    viewer: ViewerContext,
    action: str,
) -> None:
    """WO-45/46 动态模块动作门禁（按动作最小授权，不放宽既有规则确认权限）。

    动作分级：
    - preview / draft_write：仅非 Demo 职员（boss/finance/ops/scm/admin）
    - publish / archive / rollback / reorder：仅非 Demo 老板或管理员（boss/admin）
    - 其余动作：fail-closed 拒绝
    """
    require_not_demo(viewer, label="自定义模块管理")
    if action in {"preview", "draft_write"}:
        require_roles(viewer, STAFF_ROLE_SET, label="自定义模块草稿与预览")
    elif action in {"publish", "archive", "rollback", "reorder"}:
        require_roles(viewer, BOSS_ADMIN_ROLES, label="自定义模块发布与菜单管理")
    else:
        raise HTTPException(403, f"未授权的模块动作：{action}")
    require_same_origin(request, require_csrf_header=True)


def contains_sensitive_keys(payload: Any, role: str) -> list[str]:
    """按岗位递归扫描载荷字典/列表中是否误含该岗位禁止出现的敏感键。"""
    fragments = ROLE_FORBIDDEN_KEY_FRAGMENTS.get(role, SENSITIVE_SALES_KEY_FRAGMENTS)
    if not fragments:
        return []
    hits: list[str] = []

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                kl = str(k).lower()
                if any(frag in kl for frag in fragments):
                    hits.append(str(k))
                _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(payload)
    return hits


def contains_sensitive_sales_keys(payload: Any) -> list[str]:
    """递归检查响应字典/列表中是否误含 sales 禁止出现的敏感键。"""
    return contains_sensitive_keys(payload, "sales")
