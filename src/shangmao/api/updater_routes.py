"""管理员看板热更新中心与核心版本检测 API 路由（V21-WO-08）。

全部端点严格限定 boss / admin、非 Demo、非只读令牌；写操作强制同源 X-SMB-CSRF；
全部看板包数据库读写严格运行在调用者自己的 rls_session 内。
"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, ConfigDict, Field

import shangmao
from shangmao.api.cockpit_auth import (
    BOSS_ADMIN_ROLES,
    ViewerContext,
    require_not_demo,
    require_roles,
    require_same_origin,
    resolve_viewer,
)
from shangmao.auth.rate_limit import resolve_client_ip
from shangmao.auth.service import record_auth_audit
from shangmao.db.engine import app_engine
from shangmao.db.session import rls_session
from shangmao.modules.compiler import ModuleCompileError
from shangmao.modules.store import QuotaExceededError
from shangmao.security.egress import is_zero_egress_locked
from shangmao.updater.app_updater import (
    AppUpdateError,
    check_app_update,
    get_cached_app_update,
)
from shangmao.updater.http_fetch import RemoteFetchError, UnsafeSourceUrlError
from shangmao.updater.pack_schema import PackValidationError
from shangmao.updater.trust import SignatureVerificationError

LocalCredentials = Annotated[HTTPBasicCredentials | None, Depends(HTTPBasic(auto_error=False))]
_NO_STORE = {"Cache-Control": "no-store, private"}


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class UpdateSourceRequest(_StrictModel):
    source_id: str = Field(default="official", min_length=2, max_length=32)
    name: str = Field(default="啄客AI 官方看板源", min_length=1, max_length=80)
    manifest_url: str = Field(min_length=12, max_length=512)
    mirror_url: str = Field(default="", max_length=512)
    public_key_b64: str | None = Field(default=None, max_length=256)
    is_enabled: bool = True


class CheckUpdatesRequest(_StrictModel):
    source_id: str = Field(default="official", min_length=2, max_length=32)
    check_app: bool = True
    check_packs: bool = True


class InstallPackRequest(_StrictModel):
    pack_id: str = Field(min_length=3, max_length=48)
    source_id: str = Field(default="official", min_length=2, max_length=32)


class InstallLocalPackRequest(_StrictModel):
    pack_b64: str = Field(min_length=32, max_length=3_000_000)
    source_id: str = Field(default="offline_upload", min_length=2, max_length=32)


class RollbackPackRequest(_StrictModel):
    target_revision_id: int | None = Field(default=None, gt=0)
    target_version: str | None = Field(default=None, min_length=5, max_length=32)


def _require_updater_admin(
    request: Request,
    credentials: LocalCredentials,
    local_identity: tuple[str, str, str] | None,
    *,
    demo: int = 0,
    is_write: bool = False,
) -> ViewerContext:
    viewer = resolve_viewer(request, demo, credentials, local_identity)
    require_not_demo(viewer, label="看板热更新与版本管理")
    require_roles(viewer, BOSS_ADMIN_ROLES, label="看板热更新与版本管理")
    if is_write:
        require_same_origin(request, require_csrf_header=True)
    return viewer


def _translate_updater_error(exc: Exception) -> HTTPException:
    from shangmao.updater.pack_manager import PackInstallError

    if isinstance(exc, SignatureVerificationError):
        return HTTPException(400, f"签名校验失败：{exc}")
    if isinstance(exc, UnsafeSourceUrlError):
        return HTTPException(422, str(exc))
    if isinstance(exc, (PackValidationError, ModuleCompileError, QuotaExceededError)):
        return HTTPException(400, str(exc))
    if isinstance(exc, (PackInstallError, AppUpdateError, RemoteFetchError)):
        return HTTPException(400, str(exc))
    if isinstance(exc, httpx.HTTPError):
        return HTTPException(400, f"连接更新源失败：{exc}")
    raise exc


def build_updater_router(
    *,
    local_identity: tuple[str, str, str] | None = None,
    http_client_factory: Any = None,
    config_dir: Path | None = None,
) -> APIRouter:
    """构建后台看板热更新中心与核心版本检测 API 路由器。"""
    from shangmao.updater.pack_manager import (
        check_available_packs,
        ensure_default_official_source,
        install_or_upgrade_pack,
        install_or_upgrade_pack_bytes,
        list_installed_packs,
        record_update_source_check_error,
        rollback_pack,
        uninstall_pack,
        upsert_update_source,
    )

    router = APIRouter()

    def _get_client() -> Any:
        return http_client_factory() if callable(http_client_factory) else None

    def _require_remote_update_egress(viewer: ViewerContext) -> None:
        locked, reason = is_zero_egress_locked(viewer.tenant_id, config_dir)
        if locked:
            raise HTTPException(
                403, f"零外传模式已锁定，禁止访问远端更新源或执行在线更新：{reason}"
            )

    @router.get("/api/admin/updates/summary")
    def api_updates_summary(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> JSONResponse:
        viewer = _require_updater_admin(
            request, credentials, local_identity, demo=demo, is_write=False
        )
        with rls_session(viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()) as s:
            src = ensure_default_official_source(s, viewer)
            installed = list_installed_packs(s, viewer)
        cached_app = get_cached_app_update()
        return JSONResponse(
            content={
                "current_app_version": shangmao.__version__,
                "source": {
                    "source_id": str(src["source_id"]),
                    "name": str(src["name"]),
                    "manifest_url": str(src["manifest_url"]),
                    "mirror_url": str(src["mirror_url"] or ""),
                    "has_custom_pubkey": bool(src.get("public_key_b64")),
                    "last_checked_at": (
                        src["last_checked_at"].isoformat() if src.get("last_checked_at") else None
                    ),
                    "last_check_status": str(src.get("last_check_status") or ""),
                },
                "installed_packs": installed,
                "app_update": cached_app.to_dict() if cached_app else None,
            },
            headers=_NO_STORE,
        )

    @router.put("/api/admin/updates/source")
    def api_updates_save_source(
        request: Request,
        body: UpdateSourceRequest,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> JSONResponse:
        viewer = _require_updater_admin(
            request, credentials, local_identity, demo=demo, is_write=True
        )
        try:
            with rls_session(
                viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
            ) as s:
                src = upsert_update_source(
                    s,
                    viewer,
                    source_id=body.source_id,
                    name=body.name,
                    manifest_url=body.manifest_url,
                    mirror_url=body.mirror_url,
                    public_key_b64=body.public_key_b64,
                    is_enabled=body.is_enabled,
                )
        except Exception as exc:
            raise _translate_updater_error(exc) from None
        return JSONResponse(
            content={
                "ok": True,
                "source": {
                    "source_id": str(src["source_id"]),
                    "name": str(src["name"]),
                    "manifest_url": str(src["manifest_url"]),
                    "mirror_url": str(src["mirror_url"] or ""),
                    "has_custom_pubkey": bool(src.get("public_key_b64")),
                },
            },
            headers=_NO_STORE,
        )

    @router.post("/api/admin/updates/check")
    def api_updates_check(
        request: Request,
        body: CheckUpdatesRequest,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> JSONResponse:
        viewer = _require_updater_admin(
            request, credentials, local_identity, demo=demo, is_write=True
        )
        _require_remote_update_egress(viewer)
        http_client = _get_client()
        packs_out: list[dict[str, Any]] = []
        packs_err: str | None = None
        if body.check_packs:
            try:
                with rls_session(
                    viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
                ) as s:
                    _, avail = check_available_packs(
                        s, viewer, source_id=body.source_id, http_client=http_client
                    )
                packs_out = [a.to_dict() for a in avail]
            except Exception as exc:
                packs_err = str(exc)
                try:
                    with rls_session(
                        viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
                    ) as err_s:
                        if body.source_id == "official":
                            ensure_default_official_source(err_s, viewer)
                        record_update_source_check_error(
                            err_s, viewer.tenant_id, body.source_id, packs_err
                        )
                except Exception:
                    pass

        app_out: dict[str, Any] | None = None
        app_err: str | None = None
        if body.check_app:
            try:
                app_res = check_app_update(http_client=http_client)
                app_out = app_res.to_dict()
            except Exception as exc:
                app_err = str(exc)

        return JSONResponse(
            content={
                "current_app_version": shangmao.__version__,
                "available_packs": packs_out,
                "packs_error": packs_err,
                "app_update": app_out,
                "app_error": app_err,
            },
            headers=_NO_STORE,
        )

    @router.post("/api/admin/updates/packs/install")
    def api_updates_install_pack(
        request: Request,
        body: InstallPackRequest,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> JSONResponse:
        viewer = _require_updater_admin(
            request, credentials, local_identity, demo=demo, is_write=True
        )
        _require_remote_update_egress(viewer)
        http_client = _get_client()
        try:
            with rls_session(
                viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
            ) as s:
                res = install_or_upgrade_pack(
                    s,
                    viewer,
                    pack_id=body.pack_id,
                    source_id=body.source_id,
                    http_client=http_client,
                )
        except Exception as exc:
            raise _translate_updater_error(exc) from None

        actor = viewer.username or viewer.user_id
        record_auth_audit(
            tenant_id=viewer.tenant_id,
            event_type=f"board_pack_{res.action}",
            username=actor,
            actor_user_id=actor,
            client_ip=resolve_client_ip(request),
            success=True,
            detail={
                "pack_id": res.pack_id,
                "version": res.version,
                "signer_key_id": res.signer_key_id,
                "module_slugs": res.module_slugs,
            },
        )
        return JSONResponse(
            content={"ok": True, "result": res.to_dict()},
            headers=_NO_STORE,
        )

    @router.post("/api/admin/updates/packs/install-local")
    def api_updates_install_local_pack(
        request: Request,
        body: InstallLocalPackRequest,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> JSONResponse:
        """离线/内网模式：上传已签名的 .smbpack.zip（Base64）直接验签并免重启热安装。"""
        viewer = _require_updater_admin(
            request, credentials, local_identity, demo=demo, is_write=True
        )
        try:
            zip_bytes = base64.b64decode(body.pack_b64.encode("ascii"), validate=True)
        except Exception:
            raise HTTPException(400, "离线看板包 Base64 编码格式非法") from None

        try:
            with rls_session(
                viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
            ) as s:
                res = install_or_upgrade_pack_bytes(
                    s, viewer, zip_bytes, source_id=body.source_id
                )
        except Exception as exc:
            raise _translate_updater_error(exc) from None

        actor = viewer.username or viewer.user_id
        record_auth_audit(
            tenant_id=viewer.tenant_id,
            event_type=f"board_pack_{res.action}",
            username=actor,
            actor_user_id=actor,
            client_ip=resolve_client_ip(request),
            success=True,
            detail={
                "pack_id": res.pack_id,
                "version": res.version,
                "signer_key_id": res.signer_key_id,
                "via": "offline_upload",
            },
        )
        return JSONResponse(
            content={"ok": True, "result": res.to_dict()},
            headers=_NO_STORE,
        )

    @router.post("/api/admin/updates/packs/{pack_id}/rollback")
    def api_updates_rollback_pack(
        pack_id: str,
        request: Request,
        body: RollbackPackRequest,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> JSONResponse:
        viewer = _require_updater_admin(
            request, credentials, local_identity, demo=demo, is_write=True
        )
        try:
            with rls_session(
                viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
            ) as s:
                res = rollback_pack(
                    s,
                    viewer,
                    pack_id,
                    target_revision_id=body.target_revision_id,
                    target_version=body.target_version,
                )
        except Exception as exc:
            raise _translate_updater_error(exc) from None

        actor = viewer.username or viewer.user_id
        record_auth_audit(
            tenant_id=viewer.tenant_id,
            event_type="board_pack_rollback",
            username=actor,
            actor_user_id=actor,
            client_ip=resolve_client_ip(request),
            success=True,
            detail={"pack_id": res.pack_id, "version": res.version},
        )
        return JSONResponse(
            content={"ok": True, "result": res.to_dict()},
            headers=_NO_STORE,
        )

    @router.post("/api/admin/updates/packs/{pack_id}/uninstall")
    def api_updates_uninstall_pack(
        pack_id: str,
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> JSONResponse:
        viewer = _require_updater_admin(
            request, credentials, local_identity, demo=demo, is_write=True
        )
        try:
            with rls_session(
                viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
            ) as s:
                res = uninstall_pack(s, viewer, pack_id)
        except Exception as exc:
            raise _translate_updater_error(exc) from None

        actor = viewer.username or viewer.user_id
        record_auth_audit(
            tenant_id=viewer.tenant_id,
            event_type="board_pack_uninstall",
            username=actor,
            actor_user_id=actor,
            client_ip=resolve_client_ip(request),
            success=True,
            detail={"pack_id": res.pack_id, "version": res.version},
        )
        return JSONResponse(
            content={"ok": True, "result": res.to_dict()},
            headers=_NO_STORE,
        )

    return router
