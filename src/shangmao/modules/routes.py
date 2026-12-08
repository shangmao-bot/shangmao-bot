"""自定义经营模块 FastAPI 路由注册（WO-46）。

安全与契约红线（闭环 09 号方案 V0.2）：
1. 全部响应加 Cache-Control: no-store；
2. /preview 与 /data 在 caller rls_session 内开启只读快照与 10s statement_timeout；
3. 写接口与 /preview 强制走 require_module_action（Demo/跨站/缺 CSRF/sales/ops 发布全 403）；
4. PUT/publish/archive/rollback 强制乐观锁 expected_version（支持 If-Match 请求头），冲突回 409；
5. 不存在或无权查看的模块统一回 404，绝不泄露私有模块存在性。
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import OperationalError

from shangmao.api.cockpit_auth import (
    ALL_ROLES,
    BOSS_ADMIN_ROLES,
    STAFF_ROLE_SET,
    ViewerContext,
    require_module_action,
    require_roles,
    resolve_viewer,
)
from shangmao.api.cockpit_queries import CockpitFilters
from shangmao.api.cockpit_schemas import ModuleCapabilities, ModuleDescriptor
from shangmao.db.engine import app_engine
from shangmao.db.session import rls_session
from shangmao.modules.compiler import (
    ModuleCompileError,
    catalog_metadata_for_role,
    compile_module_spec,
    execute_module_spec,
)
from shangmao.modules.composer import (
    finalize_compose_preview,
    prepare_compose_context,
    run_compose_llm_no_db,
)
from shangmao.modules.sanitizer import SanitizerLoadError, sanitize_single_prompt
from shangmao.modules.spec import (
    MAX_MODULES_PER_TENANT,
    MAX_PINNED_MODULES,
    ModuleEnvelope,
    ModuleRevisionOut,
    ModuleSpec,
    VisibilityScope,
)
from shangmao.modules.store import (
    ModuleNotFoundError,
    QuotaExceededError,
    VersionConflictError,
    archive_module,
    create_draft_module,
    get_module_by_slug,
    list_module_revisions,
    list_visible_modules,
    publish_module,
    reorder_modules,
    rollback_module,
    update_module_spec,
)

LocalCredentials = Annotated[HTTPBasicCredentials | None, Depends(HTTPBasic(auto_error=False))]
_STATEMENT_TIMEOUT_MS = 10_000


def _module_filters(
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


ModuleFilterDep = Annotated[dict[str, str | None], Depends(_module_filters)]


class PreviewModuleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    spec: dict[str, Any]
    visibility_scope: VisibilityScope = "private_owner"
    allowed_roles: list[str] | None = None


class ComposeModuleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prompt: str = Field(min_length=2, max_length=600)
    clarifications: dict[str, str] = Field(default_factory=dict)
    base_slug: str | None = Field(default=None, max_length=48)
    prefer_offline: bool = False


class CreateModuleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    spec: dict[str, Any]
    slug_hint: str | None = Field(default=None, max_length=40)
    source_prompt: str = Field(default="", max_length=1000)
    change_note: str = Field(default="新建自定义模块草稿", max_length=300)


class UpdateModuleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    spec: dict[str, Any]
    expected_version: int | None = Field(default=None, ge=1)
    source_prompt: str = Field(default="", max_length=1000)
    change_note: str = Field(default="更新模块配置", max_length=300)


class PublishModuleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int | None = Field(default=None, ge=1)
    visibility_scope: VisibilityScope = "role_shared"
    allowed_roles: list[str] | None = None
    pinned: bool = False
    spec: dict[str, Any] | None = None
    source_prompt: str = Field(default="", max_length=1000)
    change_note: str = Field(default="确认上架到菜单栏", max_length=300)


class ArchiveModuleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int | None = Field(default=None, ge=1)
    reason: str = Field(default="从菜单下架", max_length=300)


class RollbackModuleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int | None = Field(default=None, ge=1)
    target_version: int = Field(ge=1)
    reason: str = Field(default="回滚至历史版本", max_length=300)


class ReorderItemRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slug: str = Field(min_length=3, max_length=48)
    sort_order: int = Field(ge=0, le=9999)
    pinned: bool = False


class ReorderModulesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[ReorderItemRequest] = Field(min_length=1, max_length=MAX_MODULES_PER_TENANT)


_IF_MATCH_INT_RE = re.compile(r"^[1-9][0-9]{0,8}$")
_CLARIFY_KEY_RE = re.compile(r"^[a-zA-Z0-9_-]{1,32}$")

# /compose 并发防池耗尽守卫：单用户最多 1 个在途请求，全局最多 6 个并发
_COMPOSE_GLOBAL_LIMIT = 6
_COMPOSE_LOCK = threading.Lock()
_COMPOSE_ACTIVE_USERS: set[tuple[str, str]] = set()
_COMPOSE_ACTIVE_TOTAL = 0


@contextmanager
def _compose_concurrency_slot(tenant_id: str, user_id: str) -> Iterator[None]:
    global _COMPOSE_ACTIVE_TOTAL
    user_key = (tenant_id, user_id)
    with _COMPOSE_LOCK:
        if user_key in _COMPOSE_ACTIVE_USERS:
            raise HTTPException(429, "你已有一条 AI 定制请求正在生成，请稍候片刻再试")
        if _COMPOSE_ACTIVE_TOTAL >= _COMPOSE_GLOBAL_LIMIT:
            raise HTTPException(429, "当前 AI 定制请求较多，请稍后几秒重试")
        _COMPOSE_ACTIVE_USERS.add(user_key)
        _COMPOSE_ACTIVE_TOTAL += 1
    try:
        yield
    finally:
        with _COMPOSE_LOCK:
            _COMPOSE_ACTIVE_USERS.discard(user_key)
            _COMPOSE_ACTIVE_TOTAL = max(0, _COMPOSE_ACTIVE_TOTAL - 1)


def _safe_redact_for_storage(
    session: Any,
    viewer: ViewerContext,
    raw_text: str,
    *,
    max_len: int,
    fallback: str = "",
) -> str:
    """持久化前强制二次本地脱敏并截断；脱敏失败 Fail-Closed 落空或安全默认值。"""
    cleaned = (raw_text or "").strip()
    if not cleaned or cleaned == fallback:
        return fallback
    try:
        return sanitize_single_prompt(session, viewer, cleaned).redacted_text[:max_len]
    except SanitizerLoadError:
        return fallback


def _resolve_expected_version(request: Request, body_version: int | None) -> int:
    """解析 If-Match 乐观锁版本号（严格 ASCII 正整数，防 Unicode 数字触发 500）。"""
    raw_hdr = request.headers.get("If-Match", "").strip()
    hdr_ver: int | None = None
    if raw_hdr:
        cleaned = raw_hdr.removeprefix("W/").strip().strip('"').strip("'")
        if not _IF_MATCH_INT_RE.fullmatch(cleaned):
            raise HTTPException(400, f"非法的 If-Match 版本号：{raw_hdr}")
        hdr_ver = int(cleaned)
    if hdr_ver is not None and body_version is not None and hdr_ver != body_version:
        raise HTTPException(400, "If-Match 请求头与请求体 expected_version 不一致")
    resolved = hdr_ver if hdr_ver is not None else body_version
    if resolved is None:
        raise HTTPException(428, "缺少乐观锁版本号（请传 If-Match 请求头或 expected_version）")
    return resolved


def _is_pg_timeout(exc: OperationalError) -> bool:
    msg = str(exc).lower()
    return "statement timeout" in msg or "canceling statement" in msg or "querycanceled" in msg


def _caps_for_viewer(viewer: ViewerContext) -> ModuleCapabilities:
    return ModuleCapabilities(
        can_create=(viewer.role in STAFF_ROLE_SET and not viewer.is_demo),
        can_publish=(viewer.role in BOSS_ADMIN_ROLES and not viewer.is_demo),
        can_reorder=(viewer.role in BOSS_ADMIN_ROLES and not viewer.is_demo),
        max_modules_per_tenant=MAX_MODULES_PER_TENANT,
        max_pinned=MAX_PINNED_MODULES,
    )


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


def register_module_routes(
    router: APIRouter,
    *,
    local_identity: tuple[str, str, str] | None,
    resolve_filters_fn: Callable[[object, object, dict[str, str | None]], CockpitFilters],
    config_dir: Path | None = None,
) -> None:
    """向现有驾驶舱路由器挂载 /api/workbench/modules/* 接口族。"""

    @router.get("/api/workbench/modules/catalog")
    def api_modules_catalog(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> dict[str, Any]:
        _no_store(response)
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, STAFF_ROLE_SET, label="自定义模块数据集目录")
        with rls_session(
            viewer.tenant_id,
            viewer.user_id,
            viewer.role,
            engine=app_engine(),
            read_only=True,
            statement_timeout_ms=_STATEMENT_TIMEOUT_MS,
        ) as session:
            datasets = catalog_metadata_for_role(viewer.role, session=session, viewer=viewer)
        return {
            "role": viewer.role,
            "capabilities": _caps_for_viewer(viewer).model_dump(),
            "datasets": datasets,
        }

    @router.get("/api/workbench/modules")
    def api_modules_list(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        include_archived: int = 0,
        demo: int = 0,
    ) -> dict[str, Any]:
        _no_store(response)
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, ALL_ROLES, label="自定义模块列表")
        allow_arch = bool(include_archived) and viewer.role in BOSS_ADMIN_ROLES
        with rls_session(
            viewer.tenant_id,
            viewer.user_id,
            viewer.role,
            engine=app_engine(),
            read_only=True,
            statement_timeout_ms=_STATEMENT_TIMEOUT_MS,
        ) as session:
            mods = list_visible_modules(session, viewer, include_archived=allow_arch)
        return {
            "modules": [m.model_dump() for m in mods],
            "capabilities": _caps_for_viewer(viewer).model_dump(),
        }

    @router.post("/api/workbench/modules/preview")
    def api_modules_preview(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: PreviewModuleRequest,
        f: ModuleFilterDep,
        demo: int = 0,
    ) -> dict[str, Any]:
        _no_store(response)
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_module_action(request, viewer, "preview")
        with rls_session(
            viewer.tenant_id,
            viewer.user_id,
            viewer.role,
            engine=app_engine(),
            read_only=True,
            statement_timeout_ms=_STATEMENT_TIMEOUT_MS,
        ) as session:
            try:
                plan = compile_module_spec(
                    body.spec,
                    actor_role=viewer.role,
                    visibility_scope=body.visibility_scope,
                    requested_roles=body.allowed_roles,
                    session=session,
                    viewer=viewer,
                )
            except ModuleCompileError as exc:
                raise HTTPException(
                    422,
                    {
                        "message": str(exc),
                        "issues": [
                            {
                                "gate": i.gate,
                                "code": i.code,
                                "message": i.message,
                                "widget_id": i.widget_id,
                            }
                            for i in exc.issues
                        ],
                    },
                ) from None

            filters = resolve_filters_fn(session, viewer, f)
            preview_desc = ModuleDescriptor(
                module_id="preview",
                slug="preview-temp",
                title=plan.spec.title,
                subtitle=plan.spec.subtitle,
                icon=plan.spec.icon,
                menu_group=plan.spec.menu_group,
                pinned=plan.spec.pinned,
                sort_order=0,
                visibility_scope=body.visibility_scope,
                allowed_roles=list(plan.resolved_allowed_roles),
                compiled_effective_roles=list(plan.compiled_effective_roles),
                status="draft",
                spec_version=1,
                created_by=viewer.user_id,
            )
            try:
                envelope = execute_module_spec(
                    session,
                    viewer,
                    filters,
                    preview_desc,
                    plan.spec,
                    role_diff_notes=plan.role_diff_notes,
                )
            except TimeoutError as exc:
                raise HTTPException(504, str(exc)) from None
            except OperationalError as exc:
                if _is_pg_timeout(exc):
                    raise HTTPException(504, "查询超过单次耗时上限，已自动中止") from None
                raise
            except PermissionError as exc:
                raise HTTPException(403, str(exc)) from None

        return {
            "envelope": envelope.model_dump(),
            "compiled_effective_roles": list(plan.compiled_effective_roles),
            "resolved_allowed_roles": list(plan.resolved_allowed_roles),
            "role_diff_notes": plan.role_diff_notes,
            "missing_tables": plan.missing_tables,
            "readiness_warnings": plan.readiness_warnings,
        }

    @router.post("/api/workbench/modules/compose")
    def api_modules_compose(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: ComposeModuleRequest,
        f: ModuleFilterDep,
        demo: int = 0,
    ) -> dict[str, Any]:
        _no_store(response)
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_module_action(request, viewer, "preview")
        if len(body.clarifications) > 4:
            raise HTTPException(422, "clarifications 最多包含 4 项澄清回答")
        for ck, cv in body.clarifications.items():
            if not _CLARIFY_KEY_RE.fullmatch(ck) or len(cv) > 200:
                raise HTTPException(422, "clarifications 键值格式或长度超出限制")

        with _compose_concurrency_slot(viewer.tenant_id, viewer.user_id):
            # Phase 1（短只读事务）：读 base_spec、脱敏并抽取抽象目录，随后立即释放 DB 连接
            with rls_session(
                viewer.tenant_id,
                viewer.user_id,
                viewer.role,
                engine=app_engine(),
                read_only=True,
                statement_timeout_ms=_STATEMENT_TIMEOUT_MS,
            ) as session:
                base_spec: ModuleSpec | None = None
                if body.base_slug:
                    try:
                        _bdesc, base_spec = get_module_by_slug(session, viewer, body.base_slug)
                    except ModuleNotFoundError as exc:
                        raise HTTPException(404, str(exc)) from None
                ctx = prepare_compose_context(
                    session,
                    viewer,
                    prompt=body.prompt,
                    clarifications=body.clarifications,
                    base_spec=base_spec,
                    prefer_offline=body.prefer_offline,
                    config_dir=config_dir,
                )

            # Phase 2（零 DB 连接）：在总时长预算内调大模型并做内存版 G1–G4/G6 门禁自愈
            draft = run_compose_llm_no_db(ctx, viewer)

            # Phase 3（新开短只读事务）：补全 G5 数据就绪度校验与实时沙盒预览
            with rls_session(
                viewer.tenant_id,
                viewer.user_id,
                viewer.role,
                engine=app_engine(),
                read_only=True,
                statement_timeout_ms=_STATEMENT_TIMEOUT_MS,
            ) as session:
                filters = resolve_filters_fn(session, viewer, f)
                try:
                    outcome = finalize_compose_preview(session, viewer, filters, ctx, draft)
                except ModuleCompileError as exc:
                    raise HTTPException(422, str(exc)) from None
                except TimeoutError as exc:
                    raise HTTPException(504, str(exc)) from None
                except OperationalError as exc:
                    if _is_pg_timeout(exc):
                        raise HTTPException(504, "对话组页预览超时，已自动中止") from None
                    raise
                except PermissionError as exc:
                    raise HTTPException(403, str(exc)) from None

        res: dict[str, Any] = {
            "mode": outcome.mode,
            "engine": outcome.engine,
            "explanation": outcome.explanation,
            "fallback_notice": outcome.fallback_notice,
            "sanitization_summary": {
                "entities_masked": outcome.sanitization.entities_masked,
                "patterns_masked": outcome.sanitization.patterns_masked,
                "redacted_prompt": outcome.sanitization.redacted_text,
            },
        }
        if outcome.mode == "clarify":
            res["questions"] = [q.model_dump() for q in outcome.questions]
        elif outcome.mode == "unsupported":
            res["suggested_datasets"] = outcome.suggested_datasets
        elif outcome.mode == "compose" and outcome.spec and outcome.envelope and outcome.plan:
            res["spec"] = outcome.spec.model_dump()
            res["envelope"] = outcome.envelope.model_dump()
            res["compiled_effective_roles"] = list(outcome.plan.compiled_effective_roles)
            res["resolved_allowed_roles"] = list(outcome.plan.resolved_allowed_roles)
            res["suggested_visibility_scope"] = outcome.suggested_visibility_scope
            res["suggested_roles"] = outcome.suggested_roles
            res["role_diff_notes"] = outcome.plan.role_diff_notes
            res["missing_tables"] = outcome.plan.missing_tables
            res["readiness_warnings"] = outcome.plan.readiness_warnings
        return res

    @router.post("/api/workbench/modules")
    def api_modules_create(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: CreateModuleRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        _no_store(response)
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_module_action(request, viewer, "draft_write")
        with rls_session(
            viewer.tenant_id,
            viewer.user_id,
            viewer.role,
            engine=app_engine(),
            statement_timeout_ms=_STATEMENT_TIMEOUT_MS,
        ) as session:
            safe_prompt = _safe_redact_for_storage(
                session, viewer, body.source_prompt, max_len=500
            )
            safe_note = _safe_redact_for_storage(
                session,
                viewer,
                body.change_note,
                max_len=300,
                fallback="新建自定义模块草稿",
            )
            try:
                desc, plan = create_draft_module(
                    session,
                    viewer,
                    body.spec,
                    slug_hint=body.slug_hint,
                    source_prompt=safe_prompt,
                    change_note=safe_note,
                )
            except ModuleCompileError as exc:
                raise HTTPException(422, str(exc)) from None
            except QuotaExceededError as exc:
                raise HTTPException(400, str(exc)) from None
            except PermissionError as exc:
                raise HTTPException(403, str(exc)) from None
        return {
            "module": desc.model_dump(),
            "spec": plan.spec.model_dump(),
            "compiled_effective_roles": list(plan.compiled_effective_roles),
            "role_diff_notes": plan.role_diff_notes,
            "readiness_warnings": plan.readiness_warnings,
        }

    @router.post("/api/workbench/modules/reorder")
    def api_modules_reorder(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: ReorderModulesRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        _no_store(response)
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_module_action(request, viewer, "reorder")
        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            try:
                mods = reorder_modules(
                    session,
                    viewer,
                    [(it.slug, it.sort_order, it.pinned) for it in body.items],
                )
            except ModuleNotFoundError as exc:
                raise HTTPException(404, str(exc)) from None
            except VersionConflictError as exc:
                raise HTTPException(409, str(exc)) from None
            except (QuotaExceededError, ValueError) as exc:
                raise HTTPException(400, str(exc)) from None
            except PermissionError as exc:
                raise HTTPException(403, str(exc)) from None
        return {"modules": [m.model_dump() for m in mods]}

    @router.get("/api/workbench/modules/{slug}")
    def api_modules_get(
        slug: str,
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> dict[str, Any]:
        _no_store(response)
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, ALL_ROLES, label="自定义模块详情")
        with rls_session(
            viewer.tenant_id,
            viewer.user_id,
            viewer.role,
            engine=app_engine(),
            read_only=True,
            statement_timeout_ms=_STATEMENT_TIMEOUT_MS,
        ) as session:
            try:
                desc, spec = get_module_by_slug(session, viewer, slug)
            except ModuleNotFoundError as exc:
                raise HTTPException(404, str(exc)) from None
            revs: list[ModuleRevisionOut] = []
            if viewer.role in STAFF_ROLE_SET:
                revs = list_module_revisions(session, viewer, slug)
        return {
            "module": desc.model_dump(),
            "spec": spec.model_dump(),
            "revisions": [r.model_dump() for r in revs],
        }

    @router.put("/api/workbench/modules/{slug}")
    def api_modules_update(
        slug: str,
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: UpdateModuleRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        _no_store(response)
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_module_action(request, viewer, "draft_write")
        expected_ver = _resolve_expected_version(request, body.expected_version)
        with rls_session(
            viewer.tenant_id,
            viewer.user_id,
            viewer.role,
            engine=app_engine(),
            statement_timeout_ms=_STATEMENT_TIMEOUT_MS,
        ) as session:
            safe_prompt = _safe_redact_for_storage(
                session, viewer, body.source_prompt, max_len=500
            )
            safe_note = _safe_redact_for_storage(
                session, viewer, body.change_note, max_len=300, fallback="更新模块配置"
            )
            try:
                desc, plan = update_module_spec(
                    session,
                    viewer,
                    slug,
                    body.spec,
                    expected_version=expected_ver,
                    source_prompt=safe_prompt,
                    change_note=safe_note,
                )
            except ModuleNotFoundError as exc:
                raise HTTPException(404, str(exc)) from None
            except VersionConflictError as exc:
                raise HTTPException(409, str(exc)) from None
            except ModuleCompileError as exc:
                raise HTTPException(422, str(exc)) from None
            except QuotaExceededError as exc:
                raise HTTPException(400, str(exc)) from None
            except PermissionError as exc:
                raise HTTPException(403, str(exc)) from None
        return {
            "module": desc.model_dump(),
            "spec": plan.spec.model_dump(),
            "compiled_effective_roles": list(plan.compiled_effective_roles),
            "role_diff_notes": plan.role_diff_notes,
            "readiness_warnings": plan.readiness_warnings,
        }

    @router.get("/api/workbench/modules/{slug}/data", response_model=ModuleEnvelope)
    def api_modules_data(
        slug: str,
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        f: ModuleFilterDep,
        demo: int = 0,
    ) -> ModuleEnvelope:
        _no_store(response)
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, ALL_ROLES, label="自定义模块数据")
        with rls_session(
            viewer.tenant_id,
            viewer.user_id,
            viewer.role,
            engine=app_engine(),
            read_only=True,
            statement_timeout_ms=_STATEMENT_TIMEOUT_MS,
        ) as session:
            try:
                desc, spec = get_module_by_slug(session, viewer, slug)
            except ModuleNotFoundError as exc:
                raise HTTPException(404, str(exc)) from None
            filters = resolve_filters_fn(session, viewer, f)
            try:
                return execute_module_spec(session, viewer, filters, desc, spec)
            except TimeoutError as exc:
                raise HTTPException(504, str(exc)) from None
            except OperationalError as exc:
                if _is_pg_timeout(exc):
                    raise HTTPException(504, "查询超过单次耗时上限，已自动中止") from None
                raise
            except PermissionError as exc:
                raise HTTPException(403, str(exc)) from None

    @router.post("/api/workbench/modules/{slug}/publish")
    def api_modules_publish(
        slug: str,
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: PublishModuleRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        _no_store(response)
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_module_action(request, viewer, "publish")
        expected_ver = _resolve_expected_version(request, body.expected_version)
        with rls_session(
            viewer.tenant_id,
            viewer.user_id,
            viewer.role,
            engine=app_engine(),
            statement_timeout_ms=_STATEMENT_TIMEOUT_MS,
        ) as session:
            safe_prompt = (
                _safe_redact_for_storage(session, viewer, body.source_prompt, max_len=500)
                if body.source_prompt
                else ""
            )
            default_note = "更新内容并上架" if body.spec is not None else "确认上架到菜单栏"
            raw_note = (
                default_note
                if body.spec is not None and body.change_note == "确认上架到菜单栏"
                else body.change_note
            )
            safe_note = _safe_redact_for_storage(
                session, viewer, raw_note, max_len=300, fallback=default_note
            )
            try:
                desc, plan = publish_module(
                    session,
                    viewer,
                    slug,
                    expected_version=expected_ver,
                    visibility_scope=body.visibility_scope,
                    allowed_roles=body.allowed_roles,
                    pinned=body.pinned,
                    raw_spec=body.spec,
                    source_prompt=safe_prompt,
                    change_note=safe_note,
                )
            except ModuleNotFoundError as exc:
                raise HTTPException(404, str(exc)) from None
            except VersionConflictError as exc:
                raise HTTPException(409, str(exc)) from None
            except ModuleCompileError as exc:
                raise HTTPException(422, str(exc)) from None
            except QuotaExceededError as exc:
                raise HTTPException(400, str(exc)) from None
            except PermissionError as exc:
                raise HTTPException(403, str(exc)) from None
        return {
            "module": desc.model_dump(),
            "compiled_effective_roles": list(plan.compiled_effective_roles),
            "role_diff_notes": plan.role_diff_notes,
        }

    @router.post("/api/workbench/modules/{slug}/archive")
    def api_modules_archive(
        slug: str,
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: ArchiveModuleRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        _no_store(response)
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_module_action(request, viewer, "archive")
        expected_ver = _resolve_expected_version(request, body.expected_version)
        with rls_session(
            viewer.tenant_id,
            viewer.user_id,
            viewer.role,
            engine=app_engine(),
            statement_timeout_ms=_STATEMENT_TIMEOUT_MS,
        ) as session:
            safe_reason = _safe_redact_for_storage(
                session, viewer, body.reason, max_len=300, fallback="下架归档"
            )
            try:
                desc = archive_module(
                    session,
                    viewer,
                    slug,
                    expected_version=expected_ver,
                    reason=safe_reason,
                )
            except ModuleNotFoundError as exc:
                raise HTTPException(404, str(exc)) from None
            except VersionConflictError as exc:
                raise HTTPException(409, str(exc)) from None
            except PermissionError as exc:
                raise HTTPException(403, str(exc)) from None
        return {"module": desc.model_dump()}

    @router.post("/api/workbench/modules/{slug}/rollback")
    def api_modules_rollback(
        slug: str,
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: RollbackModuleRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        _no_store(response)
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_module_action(request, viewer, "rollback")
        expected_ver = _resolve_expected_version(request, body.expected_version)
        with rls_session(
            viewer.tenant_id,
            viewer.user_id,
            viewer.role,
            engine=app_engine(),
            statement_timeout_ms=_STATEMENT_TIMEOUT_MS,
        ) as session:
            safe_reason = _safe_redact_for_storage(
                session, viewer, body.reason, max_len=300, fallback="人工回滚"
            )
            try:
                desc, plan = rollback_module(
                    session,
                    viewer,
                    slug,
                    target_version=body.target_version,
                    expected_version=expected_ver,
                    reason=safe_reason,
                )
            except ModuleNotFoundError as exc:
                raise HTTPException(404, str(exc)) from None
            except QuotaExceededError as exc:
                raise HTTPException(400, str(exc)) from None
            except VersionConflictError as exc:
                raise HTTPException(409, str(exc)) from None
            except ModuleCompileError as exc:
                raise HTTPException(422, str(exc)) from None
            except PermissionError as exc:
                raise HTTPException(403, str(exc)) from None
        return {
            "module": desc.model_dump(),
            "spec": plan.spec.model_dump(),
            "compiled_effective_roles": list(plan.compiled_effective_roles),
            "role_diff_notes": plan.role_diff_notes,
        }


__all__ = ["ModuleSpec", "register_module_routes"]
