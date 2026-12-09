"""签名看板包（Board Pack）热更新管理器：拉取、验签、免重启安装/升级与回滚（V21-WO-07）。

安全与确定性红线：
1. 严格运行在 boss/admin 自己的 rls_session 内，绝不切 owner_session，绝不在事务中途 commit()；
2. 远端清单与包下载强制 HTTPS + 防 SSRF 公网 IP 校验（受控重定向每跳复验）+ 体积与超时上限；
3. 每个模块安装/升级/回滚前必须逐条通过 compile_module_spec() 全部 6 道安全门禁，
   业务员绝不可能通过看板包越权看到含成本/毛利组件；
4. 单事务原子写入 cockpit_custom_modules + cockpit_module_revisions + hotfix_installed_packs
   + hotfix_pack_revisions，无需重启进程，刷新驾驶舱立即生效。
"""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass
from datetime import date
from typing import Any

import httpx
import yaml
from sqlalchemy import text
from sqlalchemy.orm import Session

import shangmao
from shangmao.actions.cards import validate_strategy_card_data
from shangmao.auth.viewer import BOSS_ADMIN_ROLES, ViewerContext
from shangmao.knowledge.v2_insight_cards import build_insight_card_library
from shangmao.modules.compiler import CompiledModulePlan, compile_module_spec
from shangmao.modules.spec import MAX_MODULES_PER_TENANT, MAX_PINNED_MODULES, ModuleSpec
from shangmao.modules.store import (
    QuotaExceededError,
    _count_pinned_published,
    _generate_server_slug,
    _insert_revision,
)
from shangmao.updater.http_fetch import (
    DEFAULT_HTTP_TIMEOUT_SECONDS,
    MAX_MANIFEST_BYTES,
    RemoteFetchError,
    UnsafeSourceUrlError,
)
from shangmao.updater.http_fetch import (
    safe_https_fetch_bytes as _base_safe_https_fetch_bytes,
)
from shangmao.updater.http_fetch import (
    validate_https_source_url as _base_validate_https_source_url,
)
from shangmao.updater.pack_schema import (
    MAX_PACK_ZIP_BYTES,
    PackCatalogItem,
    PacksCatalogManifest,
    PackValidationError,
    VerifiedBoardPack,
    extract_verified_pack_zip,
    is_version_compatible,
    parse_semver,
    verify_catalog_manifest,
)

# 官方默认看板更新源：GitHub Releases（并支持通过环境变量或后台配置国内加速镜像 / 静态桶）
DEFAULT_OFFICIAL_MANIFEST_URL = (
    "https://github.com/shangmao-bot/shangmao-bot/releases/latest/download/packs-manifest.json"
)


class PackInstallError(ValueError):
    """看板包拉取、权限、兼容或安装回滚异常。"""


@dataclass(frozen=True)
class AvailablePackStatus:
    pack_id: str
    title: str
    summary: str
    changelog: str
    available_version: str
    installed_version: str | None
    status: str  # "new" | "update_available" | "up_to_date" | "incompatible_app_version"
    min_app_version: str
    download_url: str
    mirror_download_url: str | None
    sha256: str
    size_bytes: int
    roles_preview: list[str]
    published_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack_id": self.pack_id,
            "title": self.title,
            "summary": self.summary,
            "changelog": self.changelog,
            "available_version": self.available_version,
            "installed_version": self.installed_version,
            "status": self.status,
            "min_app_version": self.min_app_version,
            "download_url": self.download_url,
            "mirror_download_url": self.mirror_download_url,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "roles_preview": list(self.roles_preview),
            "published_at": self.published_at,
        }


@dataclass(frozen=True)
class PackInstallResult:
    pack_id: str
    version: str
    action: str  # "install" | "upgrade" | "rollback" | "uninstall"
    title: str
    signer_key_id: str
    module_slugs: list[str]
    module_ids: list[str]
    strategy_card_count: int
    insight_card_count: int
    revision_id: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack_id": self.pack_id,
            "version": self.version,
            "action": self.action,
            "title": self.title,
            "signer_key_id": self.signer_key_id,
            "module_slugs": list(self.module_slugs),
            "module_ids": list(self.module_ids),
            "strategy_card_count": self.strategy_card_count,
            "insight_card_count": self.insight_card_count,
            "revision_id": self.revision_id,
        }


def _assert_boss_or_admin(viewer: ViewerContext) -> None:
    if viewer.is_demo or viewer.read_only_token:
        raise PackInstallError("演示模式与只读令牌禁止安装、升级或回滚看板包")
    if viewer.role not in BOSS_ADMIN_ROLES:
        raise PackInstallError(f"当前岗位（{viewer.role}）无权管理看板热更新，仅限老板或管理员")


def validate_https_source_url(raw_url: str, *, allow_empty: bool = False) -> str:
    """校验更新源 URL：必须为严格 https://，无凭据片段且非内网/回环地址。"""
    try:
        return _base_validate_https_source_url(raw_url, allow_empty=allow_empty)
    except UnsafeSourceUrlError as exc:
        raise PackValidationError(str(exc)) from None


def safe_https_fetch_bytes(
    url: str,
    *,
    max_bytes: int,
    timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    http_client: httpx.Client | None = None,
) -> bytes:
    """安全拉取远端 HTTPS 资源：强制 HTTPS、逐跳 SSRF DNS 检查、严格流式体积上限。"""
    try:
        return _base_safe_https_fetch_bytes(
            url,
            max_bytes=max_bytes,
            timeout_seconds=timeout_seconds,
            http_client=http_client,
        )
    except UnsafeSourceUrlError as exc:
        raise PackValidationError(str(exc)) from None
    except (RemoteFetchError, httpx.HTTPError) as exc:
        raise PackInstallError(str(exc)) from None


def record_update_source_check_error(
    session: Session,
    tenant_id: str,
    source_id: str,
    error_text: str,
) -> None:
    """独立提交一次更新源检查失败状态，避免主事务异常回滚丢失 last_checked_at。"""
    session.execute(
        text(
            "UPDATE hotfix_update_sources"
            " SET last_checked_at = now(), last_check_status = :st, updated_at = now()"
            " WHERE tenant_id = :t AND source_id = :sid"
        ),
        {"t": tenant_id, "sid": source_id, "st": f"error: {error_text}"[:200]},
    )


def ensure_default_official_source(session: Session, viewer: ViewerContext) -> dict[str, Any]:
    """确保租户存在默认官方更新源记录（GitHub Releases + 可选国内镜像环境变量）。"""
    _assert_boss_or_admin(viewer)
    row = (
        session.execute(
            text(
                "SELECT source_id, name, manifest_url, mirror_url, public_key_b64,"
                "       is_official, is_enabled, last_checked_at, last_check_status"
                " FROM hotfix_update_sources"
                " WHERE tenant_id = :t AND source_id = 'official'"
            ),
            {"t": viewer.tenant_id},
        )
        .mappings()
        .first()
    )
    if row is not None:
        return dict(row)

    manifest_url = validate_https_source_url(
        os.getenv("SMB_PACKS_MANIFEST_URL") or DEFAULT_OFFICIAL_MANIFEST_URL
    )
    mirror_raw = (os.getenv("SMB_PACKS_MIRROR_URL") or "").strip()
    mirror_url = validate_https_source_url(mirror_raw, allow_empty=True) or None
    inserted = (
        session.execute(
            text(
                "INSERT INTO hotfix_update_sources ("
                "  tenant_id, source_id, name, manifest_url, mirror_url, is_official, is_enabled"
                ") VALUES ("
                "  :t, 'official', '啄客AI 官方看板源（GitHub Releases）',"
                "  :murl, :mir, TRUE, TRUE"
                ") RETURNING source_id, name, manifest_url, mirror_url, public_key_b64,"
                "            is_official, is_enabled, last_checked_at, last_check_status"
            ),
            {"t": viewer.tenant_id, "murl": manifest_url, "mir": mirror_url},
        )
        .mappings()
        .one()
    )
    return dict(inserted)


def upsert_update_source(
    session: Session,
    viewer: ViewerContext,
    *,
    source_id: str,
    name: str,
    manifest_url: str,
    mirror_url: str = "",
    public_key_b64: str | None = None,
    is_enabled: bool = True,
) -> dict[str, Any]:
    """配置或更新看板热更新源（支持切换官方镜像桶或企业私有签名源）。"""
    _assert_boss_or_admin(viewer)
    valid_manifest = validate_https_source_url(manifest_url)
    valid_mirror = validate_https_source_url(mirror_url, allow_empty=True) or None
    cleaned_key = (public_key_b64 or "").strip() or None
    row = (
        session.execute(
            text(
                "INSERT INTO hotfix_update_sources ("
                "  tenant_id, source_id, name, manifest_url, mirror_url, public_key_b64,"
                "  is_official, is_enabled"
                ") VALUES ("
                "  :t, :sid, :name, :murl, :mir, :pk, :off, :en"
                ") ON CONFLICT (tenant_id, source_id) DO UPDATE SET"
                "  name = EXCLUDED.name,"
                "  manifest_url = EXCLUDED.manifest_url,"
                "  mirror_url = EXCLUDED.mirror_url,"
                "  public_key_b64 = EXCLUDED.public_key_b64,"
                "  is_enabled = EXCLUDED.is_enabled,"
                "  updated_at = now()"
                " RETURNING source_id, name, manifest_url, mirror_url, public_key_b64,"
                "           is_official, is_enabled, last_checked_at, last_check_status"
            ),
            {
                "t": viewer.tenant_id,
                "sid": source_id,
                "name": name.strip(),
                "murl": valid_manifest,
                "mir": valid_mirror,
                "pk": cleaned_key,
                "off": source_id == "official",
                "en": is_enabled,
            },
        )
        .mappings()
        .one()
    )
    return dict(row)


def list_installed_packs(session: Session, viewer: ViewerContext) -> list[dict[str, Any]]:
    """列出当前租户已安装（及已下架留痕）的看板包与历史修订。"""
    _assert_boss_or_admin(viewer)
    rows = (
        session.execute(
            text(
                "SELECT pack_id, source_id, title, summary, current_version,"
                "       manifest_sha256, signer_key_id, status, installed_module_ids,"
                "       installed_cards_json, installed_by, installed_at, updated_at"
                " FROM hotfix_installed_packs"
                " WHERE tenant_id = :t"
                " ORDER BY (status = 'installed') DESC, updated_at DESC, pack_id ASC"
            ),
            {"t": viewer.tenant_id},
        )
        .mappings()
        .all()
    )
    out: list[dict[str, Any]] = []
    for r in rows:
        revs = (
            session.execute(
                text(
                    "SELECT revision_id, pack_version, action, signer_key_id,"
                    "       actor_user_id, change_note, created_at"
                    " FROM hotfix_pack_revisions"
                    " WHERE tenant_id = :t AND pack_id = :pid"
                    " ORDER BY revision_id DESC LIMIT 20"
                ),
                {"t": viewer.tenant_id, "pid": str(r["pack_id"])},
            )
            .mappings()
            .all()
        )
        cards = dict(r["installed_cards_json"] or {})
        out.append(
            {
                "pack_id": str(r["pack_id"]),
                "source_id": str(r["source_id"]),
                "title": str(r["title"]),
                "summary": str(r["summary"] or ""),
                "current_version": str(r["current_version"]),
                "manifest_sha256": str(r["manifest_sha256"]),
                "signer_key_id": str(r["signer_key_id"]),
                "status": str(r["status"]),
                "installed_module_ids": [str(x) for x in (r["installed_module_ids"] or [])],
                "strategy_card_count": len(cards.get("strategy_cards") or []),
                "insight_card_count": len(cards.get("insight_cards") or []),
                "installed_by": str(r["installed_by"]),
                "installed_at": r["installed_at"].isoformat() if r["installed_at"] else None,
                "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None,
                "revisions": [
                    {
                        "revision_id": int(rv["revision_id"]),
                        "pack_version": str(rv["pack_version"]),
                        "action": str(rv["action"]),
                        "signer_key_id": str(rv["signer_key_id"]),
                        "actor_user_id": str(rv["actor_user_id"]),
                        "change_note": str(rv["change_note"] or ""),
                        "created_at": rv["created_at"].isoformat() if rv["created_at"] else None,
                    }
                    for rv in revs
                ],
            }
        )
    return out


def _source_extra_pubkeys(source_row: dict[str, Any]) -> dict[str, str] | None:
    pk = str(source_row.get("public_key_b64") or "").strip()
    if not pk:
        return None
    if ":" in pk:
        kid, _, b64 = pk.partition(":")
        return {kid.strip(): b64.strip()}
    return {str(source_row["source_id"]): pk}


def check_available_packs(
    session: Session,
    viewer: ViewerContext,
    *,
    source_id: str = "official",
    http_client: httpx.Client | None = None,
    extra_pubkeys: dict[str, str] | None = None,
    current_app_version: str | None = None,
) -> tuple[PacksCatalogManifest, list[AvailablePackStatus]]:
    """拉取并验签官方/镜像清单，对比本地已装版本列出可更新与新上线看板包。"""
    _assert_boss_or_admin(viewer)
    if source_id == "official":
        src = ensure_default_official_source(session, viewer)
    else:
        src_row = (
            session.execute(
                text(
                    "SELECT source_id, name, manifest_url, mirror_url, public_key_b64,"
                    "       is_official, is_enabled, last_checked_at, last_check_status"
                    " FROM hotfix_update_sources"
                    " WHERE tenant_id = :t AND source_id = :sid"
                ),
                {"t": viewer.tenant_id, "sid": source_id},
            )
            .mappings()
            .first()
        )
        if src_row is None:
            raise PackInstallError(f"未找到看板更新源：{source_id}")
        src = dict(src_row)

    urls_to_try = [str(src["manifest_url"])]
    if src.get("mirror_url"):
        urls_to_try.append(str(src["mirror_url"]))

    raw_bytes: bytes | None = None
    last_err: Exception | None = None
    for candidate_url in urls_to_try:
        try:
            raw_bytes = safe_https_fetch_bytes(
                candidate_url,
                max_bytes=MAX_MANIFEST_BYTES,
                http_client=http_client,
            )
            break
        except Exception as exc:
            last_err = exc
    if raw_bytes is None:
        record_update_source_check_error(
            session, viewer.tenant_id, source_id, str(last_err or "未知网络错误")
        )
        raise PackInstallError(f"拉取更新清单失败：{last_err}") from None

    merged_keys = dict(_source_extra_pubkeys(src) or {})
    if extra_pubkeys:
        merged_keys.update(extra_pubkeys)
    catalog = verify_catalog_manifest(raw_bytes, extra_pubkeys=merged_keys or None)

    installed_map = {
        str(r["pack_id"]): str(r["current_version"])
        for r in session.execute(
            text(
                "SELECT pack_id, current_version FROM hotfix_installed_packs"
                " WHERE tenant_id = :t AND status = 'installed'"
            ),
            {"t": viewer.tenant_id},
        )
        .mappings()
        .all()
    }

    app_ver = current_app_version or shangmao.__version__
    statuses: list[AvailablePackStatus] = []
    for item in catalog.packs:
        inst_ver = installed_map.get(item.pack_id)
        if not is_version_compatible(app_ver, item.min_app_version):
            st = "incompatible_app_version"
        elif inst_ver is None:
            st = "new"
        elif parse_semver(item.version) > parse_semver(inst_ver):
            st = "update_available"
        else:
            st = "up_to_date"
        statuses.append(
            AvailablePackStatus(
                pack_id=item.pack_id,
                title=item.title,
                summary=item.summary,
                changelog=item.changelog,
                available_version=item.version,
                installed_version=inst_ver,
                status=st,
                min_app_version=item.min_app_version,
                download_url=item.download_url,
                mirror_download_url=item.mirror_download_url,
                sha256=item.sha256,
                size_bytes=item.size_bytes,
                roles_preview=list(item.roles_preview),
                published_at=item.published_at,
            )
        )

    session.execute(
        text(
            "UPDATE hotfix_update_sources"
            " SET last_checked_at = now(), last_check_status = 'ok', updated_at = now()"
            " WHERE tenant_id = :t AND source_id = :sid"
        ),
        {"t": viewer.tenant_id, "sid": source_id},
    )
    return catalog, statuses


def _validate_bundled_cards(pack: VerifiedBoardPack) -> dict[str, list[dict[str, Any]]]:
    """用既有 V2.0 策略卡与洞见卡校验器逐条验证看板包附带的 YAML 卡片。"""
    strategy_cards: list[dict[str, Any]] = []
    insight_cards: list[dict[str, Any]] = []

    for rel in pack.manifest.strategy_cards:
        parsed = yaml.safe_load(pack.files[rel].decode("utf-8"))
        items = (
            parsed.get("cards")
            if isinstance(parsed, dict) and "cards" in parsed
            else ([parsed] if isinstance(parsed, dict) else parsed)
        )
        if not isinstance(items, list) or not items:
            raise PackValidationError(f"策略卡文件 {rel} 必须包含非空卡片列表")
        for idx, card_raw in enumerate(items):
            if not isinstance(card_raw, dict):
                raise PackValidationError(f"策略卡 {rel}[{idx}] 必须为 YAML 映射对象")
            validate_strategy_card_data(card_raw)
            strategy_cards.append(card_raw)

    for rel in pack.manifest.insight_cards:
        parsed = yaml.safe_load(pack.files[rel].decode("utf-8"))
        lib = build_insight_card_library(parsed, as_of_date=date.today())
        for card in lib.cards:
            insight_cards.append(
                {
                    "item_id": card.item_id,
                    "title": card.title,
                    "license_ref": card.license_ref,
                }
            )

    return {"strategy_cards": strategy_cards, "insight_cards": insight_cards}


def _apply_pack_modules_in_tx(
    session: Session,
    viewer: ViewerContext,
    *,
    pack_id: str,
    pack_version: str,
    compiled_entries: list[tuple[str, CompiledModulePlan, str, bool, int]],
    change_note: str,
) -> tuple[list[str], list[str], list[dict[str, Any]]]:
    """单事务原子同步看板包全部模块到 cockpit_custom_modules，严格遵守 m45 RLS 与触发器。"""
    existing_rows = (
        session.execute(
            text(
                "SELECT module_id, slug, source_module_key, spec_version, status, pinned"
                " FROM cockpit_custom_modules"
                " WHERE tenant_id = :t AND source_pack_id = :pid"
                " FOR UPDATE"
            ),
            {"t": viewer.tenant_id, "pid": pack_id},
        )
        .mappings()
        .all()
    )
    existing_by_key = {str(r["source_module_key"]): dict(r) for r in existing_rows}

    # 配额校验：新增模块数不超过单租户上限
    new_count = sum(1 for mk, *_ in compiled_entries if mk not in existing_by_key)
    if new_count > 0:
        cur_active = int(
            session.scalar(
                text("SELECT fn_count_tenant_custom_modules(:t)"),
                {"t": viewer.tenant_id},
            )
            or 0
        )
        if cur_active + new_count > MAX_MODULES_PER_TENANT:
            raise QuotaExceededError(
                f"安装后模块总数（{cur_active + new_count}）超过单租户上限 {MAX_MODULES_PER_TENANT}"
            )

    target_keys = {mk for mk, *_ in compiled_entries}
    module_ids: list[str] = []
    module_slugs: list[str] = []
    modules_snapshot: list[dict[str, Any]] = []

    # 1) 下架已被新版移除的旧模块键
    for old_key, old_row in existing_by_key.items():
        if old_key in target_keys or str(old_row["status"]) == "archived":
            continue
        mid = str(old_row["module_id"])
        next_ver = int(old_row["spec_version"]) + 1
        old_full = (
            session.execute(
                text(
                    "SELECT visibility_scope, allowed_roles, compiled_effective_roles, spec_json"
                    " FROM cockpit_custom_modules"
                    " WHERE tenant_id = :t AND module_id = :mid"
                ),
                {"t": viewer.tenant_id, "mid": mid},
            )
            .mappings()
            .one()
        )
        session.execute(
            text(
                "UPDATE cockpit_custom_modules"
                " SET status = 'archived', pinned = FALSE, spec_version = :ver,"
                "     updated_by = :uid, source_pack_version = :pv"
                " WHERE tenant_id = :t AND module_id = :mid"
            ),
            {
                "ver": next_ver,
                "uid": viewer.user_id,
                "pv": pack_version,
                "t": viewer.tenant_id,
                "mid": mid,
            },
        )
        raw_old_spec = old_full["spec_json"]
        if isinstance(raw_old_spec, str):
            raw_old_spec = json.loads(raw_old_spec)
        _insert_revision(
            session,
            tenant_id=viewer.tenant_id,
            module_id=mid,
            spec_version=next_ver,
            action="archive",
            status="archived",
            visibility_scope=str(old_full["visibility_scope"]),
            allowed_roles=[str(x) for x in (old_full["allowed_roles"] or [])],
            compiled_effective_roles=[str(x) for x in (old_full["compiled_effective_roles"] or [])],
            spec=ModuleSpec.model_validate(raw_old_spec),
            viewer=viewer,
            change_note=f"看板包 {pack_id}@{pack_version} 移除该模块",
        )

    # 2) 新增或原位升级本版本声明的全部模块
    for module_key, plan, menu_group, pinned, sort_order in compiled_entries:
        spec = plan.spec
        spec_json = json.dumps(spec.model_dump(mode="json"), ensure_ascii=False)
        eff_roles = list(plan.compiled_effective_roles)
        allowed_roles = list(plan.resolved_allowed_roles)

        effective_pinned = bool(pinned)
        if effective_pinned:
            excl_id = (
                str(existing_by_key[module_key]["module_id"])
                if module_key in existing_by_key
                else None
            )
            pinned_cnt = _count_pinned_published(
                session, viewer.tenant_id, exclude_module_id=excl_id
            )
            if pinned_cnt >= MAX_PINNED_MODULES:
                effective_pinned = False  # 超过主栏钉选上限时自动降为扩展菜单项，不阻断安装

        if module_key not in existing_by_key:
            mid = f"mod_{uuid.uuid4().hex[:16]}"
            slug = _generate_server_slug(module_key, module_key)
            # 先按 m_insert RLS 策略落 v1 draft，再同事务原子升级为 v2 published
            session.execute(
                text(
                    "INSERT INTO cockpit_custom_modules ("
                    "  module_id, tenant_id, slug, title, subtitle, icon, menu_group,"
                    "  pinned, sort_order, visibility_scope, allowed_roles,"
                    "  compiled_effective_roles, spec_version, spec_json, status,"
                    "  created_by, updated_by, source_prompt,"
                    "  source_pack_id, source_pack_version, source_module_key"
                    ") VALUES ("
                    "  :mid, :t, :slug, :title, :sub, :icon, :mgrp,"
                    "  FALSE, :sord, 'private_owner', ARRAY[]::text[],"
                    "  CAST(:eroles AS text[]), 1, CAST(:sjson AS jsonb), 'draft',"
                    "  :uid, :uid, :sprompt,"
                    "  :pid, :pver, :mkey"
                    ")"
                ),
                {
                    "mid": mid,
                    "t": viewer.tenant_id,
                    "slug": slug,
                    "title": spec.title,
                    "sub": spec.subtitle,
                    "icon": spec.icon,
                    "mgrp": menu_group,
                    "sord": sort_order,
                    "eroles": eff_roles,
                    "sjson": spec_json,
                    "uid": viewer.user_id,
                    "sprompt": f"board_pack:{pack_id}@{pack_version}",
                    "pid": pack_id,
                    "pver": pack_version,
                    "mkey": module_key,
                },
            )
            _insert_revision(
                session,
                tenant_id=viewer.tenant_id,
                module_id=mid,
                spec_version=1,
                action="create",
                status="draft",
                visibility_scope="private_owner",
                allowed_roles=[],
                compiled_effective_roles=eff_roles,
                spec=spec,
                viewer=viewer,
                source_prompt=f"board_pack:{pack_id}@{pack_version}",
                change_note=change_note,
            )
            session.execute(
                text(
                    "UPDATE cockpit_custom_modules"
                    " SET status = 'published', visibility_scope = 'role_shared',"
                    "     allowed_roles = CAST(:aroles AS text[]),"
                    "     compiled_effective_roles = CAST(:eroles AS text[]),"
                    "     pinned = :pin, sort_order = :sord, menu_group = :mgrp,"
                    "     spec_version = 2, updated_by = :uid,"
                    "     published_by = :uid, published_at = now()"
                    " WHERE tenant_id = :t AND module_id = :mid"
                ),
                {
                    "aroles": allowed_roles,
                    "eroles": eff_roles,
                    "pin": effective_pinned,
                    "sord": sort_order,
                    "mgrp": menu_group,
                    "uid": viewer.user_id,
                    "t": viewer.tenant_id,
                    "mid": mid,
                },
            )
            _insert_revision(
                session,
                tenant_id=viewer.tenant_id,
                module_id=mid,
                spec_version=2,
                action="publish",
                status="published",
                visibility_scope="role_shared",
                allowed_roles=allowed_roles,
                compiled_effective_roles=eff_roles,
                spec=spec,
                viewer=viewer,
                source_prompt=f"board_pack:{pack_id}@{pack_version}",
                change_note=change_note,
            )
        else:
            old_row = existing_by_key[module_key]
            mid = str(old_row["module_id"])
            slug = str(old_row["slug"])
            next_ver = int(old_row["spec_version"]) + 1
            session.execute(
                text(
                    "UPDATE cockpit_custom_modules"
                    " SET title = :title, subtitle = :sub, icon = :icon, menu_group = :mgrp,"
                    "     pinned = :pin, sort_order = :sord,"
                    "     visibility_scope = 'role_shared',"
                    "     allowed_roles = CAST(:aroles AS text[]),"
                    "     compiled_effective_roles = CAST(:eroles AS text[]),"
                    "     spec_version = :ver, spec_json = CAST(:sjson AS jsonb),"
                    "     status = 'published', updated_by = :uid,"
                    "     published_by = :uid, published_at = now(),"
                    "     source_pack_version = :pver"
                    " WHERE tenant_id = :t AND module_id = :mid"
                ),
                {
                    "title": spec.title,
                    "sub": spec.subtitle,
                    "icon": spec.icon,
                    "mgrp": menu_group,
                    "pin": effective_pinned,
                    "sord": sort_order,
                    "aroles": allowed_roles,
                    "eroles": eff_roles,
                    "ver": next_ver,
                    "sjson": spec_json,
                    "uid": viewer.user_id,
                    "pver": pack_version,
                    "t": viewer.tenant_id,
                    "mid": mid,
                },
            )
            _insert_revision(
                session,
                tenant_id=viewer.tenant_id,
                module_id=mid,
                spec_version=next_ver,
                action="publish",
                status="published",
                visibility_scope="role_shared",
                allowed_roles=allowed_roles,
                compiled_effective_roles=eff_roles,
                spec=spec,
                viewer=viewer,
                source_prompt=f"board_pack:{pack_id}@{pack_version}",
                change_note=change_note,
            )

        module_ids.append(mid)
        module_slugs.append(slug)
        modules_snapshot.append(
            {
                "module_key": module_key,
                "module_id": mid,
                "slug": slug,
                "requested_roles": allowed_roles,
                "menu_group": menu_group,
                "pinned": effective_pinned,
                "sort_order": sort_order,
                "spec": spec.model_dump(mode="json"),
            }
        )

    return module_ids, module_slugs, modules_snapshot


def install_or_upgrade_pack_bytes(
    session: Session,
    viewer: ViewerContext,
    zip_bytes: bytes,
    *,
    source_id: str = "official",
    expected_zip_sha256: str | None = None,
    extra_pubkeys: dict[str, str] | None = None,
    current_app_version: str | None = None,
) -> PackInstallResult:
    """校验并免重启热安装/热升级 .smbpack.zip 字节流（单事务原子落库）。"""
    _assert_boss_or_admin(viewer)
    verified = extract_verified_pack_zip(
        zip_bytes,
        expected_zip_sha256=expected_zip_sha256,
        extra_pubkeys=extra_pubkeys,
    )
    app_ver = current_app_version or shangmao.__version__
    if not is_version_compatible(app_ver, verified.manifest.min_app_version):
        raise PackInstallError(
            f"看板包 {verified.manifest.pack_id}@{verified.manifest.version} 需要啄客AI "
            f"≥{verified.manifest.min_app_version}（当前本机版本 {app_ver}），请先升级核心程序"
        )

    cards_bundle = _validate_bundled_cards(verified)

    # 全部 ModuleSpec 逐条通过现有 compile_module_spec 6 道安全门禁
    compiled_entries: list[tuple[str, CompiledModulePlan, str, bool, int]] = []
    for entry in verified.manifest.modules:
        try:
            raw_spec = json.loads(verified.files[entry.path].decode("utf-8"))
        except Exception as exc:
            raise PackValidationError(f"模块文件 {entry.path} JSON 解析失败：{exc}") from None
        plan = compile_module_spec(
            raw_spec,
            actor_role=viewer.role,
            visibility_scope="role_shared",
            requested_roles=entry.requested_roles,
            session=session,
            viewer=viewer,
        )
        compiled_entries.append(
            (entry.module_key, plan, entry.menu_group, entry.pinned, entry.sort_order)
        )

    existing_pack = (
        session.execute(
            text(
                "SELECT current_version, status FROM hotfix_installed_packs"
                " WHERE tenant_id = :t AND pack_id = :pid"
            ),
            {"t": viewer.tenant_id, "pid": verified.manifest.pack_id},
        )
        .mappings()
        .first()
    )
    action = (
        "upgrade"
        if existing_pack is not None and str(existing_pack["status"]) == "installed"
        else "install"
    )
    change_note = (
        f"热更新看板包 {verified.manifest.pack_id} -> v{verified.manifest.version}"
        if action == "upgrade"
        else f"热安装看板包 {verified.manifest.pack_id} v{verified.manifest.version}"
    )

    module_ids, module_slugs, modules_snapshot = _apply_pack_modules_in_tx(
        session,
        viewer,
        pack_id=verified.manifest.pack_id,
        pack_version=verified.manifest.version,
        compiled_entries=compiled_entries,
        change_note=change_note,
    )

    cards_json = json.dumps(cards_bundle, ensure_ascii=False)
    session.execute(
        text(
            "INSERT INTO hotfix_installed_packs ("
            "  tenant_id, pack_id, source_id, title, summary, current_version,"
            "  manifest_sha256, signer_key_id, status, installed_module_ids,"
            "  installed_cards_json, installed_by"
            ") VALUES ("
            "  :t, :pid, :sid, :title, :summary, :ver,"
            "  :msha, :kid, 'installed', CAST(:mids AS text[]),"
            "  CAST(:cards AS jsonb), :uid"
            ") ON CONFLICT (tenant_id, pack_id) DO UPDATE SET"
            "  source_id = EXCLUDED.source_id,"
            "  title = EXCLUDED.title,"
            "  summary = EXCLUDED.summary,"
            "  current_version = EXCLUDED.current_version,"
            "  manifest_sha256 = EXCLUDED.manifest_sha256,"
            "  signer_key_id = EXCLUDED.signer_key_id,"
            "  status = 'installed',"
            "  installed_module_ids = EXCLUDED.installed_module_ids,"
            "  installed_cards_json = EXCLUDED.installed_cards_json,"
            "  installed_by = EXCLUDED.installed_by,"
            "  updated_at = now()"
        ),
        {
            "t": viewer.tenant_id,
            "pid": verified.manifest.pack_id,
            "sid": source_id,
            "title": verified.manifest.title,
            "summary": verified.manifest.summary,
            "ver": verified.manifest.version,
            "msha": verified.manifest_sha256,
            "kid": verified.signer_key_id,
            "mids": module_ids,
            "cards": cards_json,
            "uid": viewer.user_id,
        },
    )

    rev_id = session.execute(
        text(
            "INSERT INTO hotfix_pack_revisions ("
            "  tenant_id, pack_id, pack_version, action, manifest_json,"
            "  manifest_sig, manifest_sha256, signer_key_id,"
            "  modules_snapshot_json, cards_snapshot_json, actor_user_id, change_note"
            ") VALUES ("
            "  :t, :pid, :ver, :act, CAST(:mjson AS jsonb),"
            "  :msig, :msha, :kid,"
            "  CAST(:msnap AS jsonb), CAST(:csnap AS jsonb), :uid, :cnote"
            ") RETURNING revision_id"
        ),
        {
            "t": viewer.tenant_id,
            "pid": verified.manifest.pack_id,
            "ver": verified.manifest.version,
            "act": action,
            "mjson": verified.manifest_bytes.decode("utf-8"),
            "msig": verified.manifest_sig,
            "msha": verified.manifest_sha256,
            "kid": verified.signer_key_id,
            "msnap": json.dumps(modules_snapshot, ensure_ascii=False),
            "csnap": cards_json,
            "uid": viewer.user_id,
            "cnote": verified.manifest.changelog or change_note,
        },
    ).scalar_one()

    return PackInstallResult(
        pack_id=verified.manifest.pack_id,
        version=verified.manifest.version,
        action=action,
        title=verified.manifest.title,
        signer_key_id=verified.signer_key_id,
        module_slugs=module_slugs,
        module_ids=module_ids,
        strategy_card_count=len(cards_bundle["strategy_cards"]),
        insight_card_count=len(cards_bundle["insight_cards"]),
        revision_id=int(rev_id),
    )


def install_or_upgrade_pack(
    session: Session,
    viewer: ViewerContext,
    *,
    pack_id: str,
    source_id: str = "official",
    http_client: httpx.Client | None = None,
    extra_pubkeys: dict[str, str] | None = None,
    current_app_version: str | None = None,
) -> PackInstallResult:
    """从配置好的 HTTPS 官方/镜像源拉取、验签并热安装指定 pack_id 看板包。"""
    _assert_boss_or_admin(viewer)
    catalog, _ = check_available_packs(
        session,
        viewer,
        source_id=source_id,
        http_client=http_client,
        extra_pubkeys=extra_pubkeys,
        current_app_version=current_app_version,
    )
    target_item: PackCatalogItem | None = next(
        (item for item in catalog.packs if item.pack_id == pack_id), None
    )
    if target_item is None:
        raise PackInstallError(f"更新源 {source_id} 中未找到看板包：{pack_id}")

    dl_urls = [target_item.download_url]
    if target_item.mirror_download_url:
        dl_urls.append(target_item.mirror_download_url)

    zip_bytes: bytes | None = None
    last_err: Exception | None = None
    for dl in dl_urls:
        try:
            zip_bytes = safe_https_fetch_bytes(
                dl,
                max_bytes=MAX_PACK_ZIP_BYTES,
                http_client=http_client,
            )
            break
        except Exception as exc:
            last_err = exc
    if zip_bytes is None:
        raise PackInstallError(f"下载看板包 {pack_id} 失败：{last_err}") from None

    src_row = (
        session.execute(
            text(
                "SELECT source_id, public_key_b64 FROM hotfix_update_sources"
                " WHERE tenant_id = :t AND source_id = :sid"
            ),
            {"t": viewer.tenant_id, "sid": source_id},
        )
        .mappings()
        .first()
    )
    merged_keys = dict(_source_extra_pubkeys(dict(src_row)) or {}) if src_row else {}
    if extra_pubkeys:
        merged_keys.update(extra_pubkeys)

    return install_or_upgrade_pack_bytes(
        session,
        viewer,
        zip_bytes,
        source_id=source_id,
        expected_zip_sha256=target_item.sha256,
        extra_pubkeys=merged_keys or None,
        current_app_version=current_app_version,
    )


def rollback_pack(
    session: Session,
    viewer: ViewerContext,
    pack_id: str,
    *,
    target_revision_id: int | None = None,
    target_version: str | None = None,
) -> PackInstallResult:
    """按历史修订快照原子回滚看板包到上一版本或指定历史修订（回滚前重新过 6 道安全门禁）。"""
    _assert_boss_or_admin(viewer)
    pack_row = (
        session.execute(
            text(
                "SELECT pack_id, title, summary, current_version, status"
                " FROM hotfix_installed_packs"
                " WHERE tenant_id = :t AND pack_id = :pid"
            ),
            {"t": viewer.tenant_id, "pid": pack_id},
        )
        .mappings()
        .first()
    )
    if pack_row is None:
        raise PackInstallError(f"未安装看板包：{pack_id}")

    revs = (
        session.execute(
            text(
                "SELECT revision_id, pack_version, action, manifest_json, manifest_sig,"
                "       manifest_sha256, signer_key_id, modules_snapshot_json, cards_snapshot_json"
                " FROM hotfix_pack_revisions"
                " WHERE tenant_id = :t AND pack_id = :pid"
                "   AND action IN ('install', 'upgrade', 'rollback')"
                " ORDER BY revision_id DESC"
            ),
            {"t": viewer.tenant_id, "pid": pack_id},
        )
        .mappings()
        .all()
    )
    if not revs:
        raise PackInstallError(f"看板包 {pack_id} 缺少可回滚的历史修订快照")

    target_rev: Any = None
    if target_revision_id is not None:
        target_rev = next((r for r in revs if int(r["revision_id"]) == target_revision_id), None)
    elif target_version is not None:
        target_rev = next((r for r in revs if str(r["pack_version"]) == target_version), None)
    else:
        cur_ver = str(pack_row["current_version"])
        target_rev = next((r for r in revs if str(r["pack_version"]) != cur_ver), None)
        if target_rev is None and len(revs) >= 2:
            target_rev = revs[1]

    if target_rev is None:
        raise PackInstallError(f"看板包 {pack_id} 没有更早的历史版本可供回滚")

    raw_mods = target_rev["modules_snapshot_json"]
    if isinstance(raw_mods, str):
        raw_mods = json.loads(raw_mods)
    if not isinstance(raw_mods, list) or not raw_mods:
        raise PackInstallError("历史修订快照缺少模块定义，无法安全回滚")

    compiled_entries: list[tuple[str, CompiledModulePlan, str, bool, int]] = []
    for item in raw_mods:
        plan = compile_module_spec(
            item["spec"],
            actor_role=viewer.role,
            visibility_scope="role_shared",
            requested_roles=item["requested_roles"],
            session=session,
            viewer=viewer,
        )
        compiled_entries.append(
            (
                str(item["module_key"]),
                plan,
                str(item.get("menu_group") or "custom"),
                bool(item.get("pinned", False)),
                int(item.get("sort_order", 100)),
            )
        )

    target_ver = str(target_rev["pack_version"])
    change_note = f"原子回滚看板包 {pack_id} 至 v{target_ver}（修订 #{target_rev['revision_id']}）"
    module_ids, module_slugs, modules_snapshot = _apply_pack_modules_in_tx(
        session,
        viewer,
        pack_id=pack_id,
        pack_version=target_ver,
        compiled_entries=compiled_entries,
        change_note=change_note,
    )

    cards_obj = target_rev["cards_snapshot_json"]
    if isinstance(cards_obj, str):
        cards_obj = json.loads(cards_obj)
    cards_obj = dict(cards_obj or {})
    cards_json = json.dumps(cards_obj, ensure_ascii=False)
    manifest_obj = target_rev["manifest_json"]
    if isinstance(manifest_obj, str):
        manifest_obj = json.loads(manifest_obj)

    session.execute(
        text(
            "UPDATE hotfix_installed_packs"
            " SET title = :title, summary = :summary, current_version = :ver,"
            "     manifest_sha256 = :msha, signer_key_id = :kid,"
            "     status = 'installed', installed_module_ids = CAST(:mids AS text[]),"
            "     installed_cards_json = CAST(:cards AS jsonb),"
            "     installed_by = :uid, updated_at = now()"
            " WHERE tenant_id = :t AND pack_id = :pid"
        ),
        {
            "title": str(manifest_obj.get("title") or pack_row["title"]),
            "summary": str(manifest_obj.get("summary") or pack_row["summary"]),
            "ver": target_ver,
            "msha": str(target_rev["manifest_sha256"]),
            "kid": str(target_rev["signer_key_id"]),
            "mids": module_ids,
            "cards": cards_json,
            "uid": viewer.user_id,
            "t": viewer.tenant_id,
            "pid": pack_id,
        },
    )

    rev_id = session.execute(
        text(
            "INSERT INTO hotfix_pack_revisions ("
            "  tenant_id, pack_id, pack_version, action, manifest_json,"
            "  manifest_sig, manifest_sha256, signer_key_id,"
            "  modules_snapshot_json, cards_snapshot_json, actor_user_id, change_note"
            ") VALUES ("
            "  :t, :pid, :ver, 'rollback', CAST(:mjson AS jsonb),"
            "  :msig, :msha, :kid,"
            "  CAST(:msnap AS jsonb), CAST(:csnap AS jsonb), :uid, :cnote"
            ") RETURNING revision_id"
        ),
        {
            "t": viewer.tenant_id,
            "pid": pack_id,
            "ver": target_ver,
            "mjson": json.dumps(manifest_obj, ensure_ascii=False),
            "msig": str(target_rev["manifest_sig"]),
            "msha": str(target_rev["manifest_sha256"]),
            "kid": str(target_rev["signer_key_id"]),
            "msnap": json.dumps(modules_snapshot, ensure_ascii=False),
            "csnap": cards_json,
            "uid": viewer.user_id,
            "cnote": change_note,
        },
    ).scalar_one()

    return PackInstallResult(
        pack_id=pack_id,
        version=target_ver,
        action="rollback",
        title=str(manifest_obj.get("title") or pack_row["title"]),
        signer_key_id=str(target_rev["signer_key_id"]),
        module_slugs=module_slugs,
        module_ids=module_ids,
        strategy_card_count=len(cards_obj.get("strategy_cards") or []),
        insight_card_count=len(cards_obj.get("insight_cards") or []),
        revision_id=int(rev_id),
    )


def uninstall_pack(
    session: Session,
    viewer: ViewerContext,
    pack_id: str,
) -> PackInstallResult:
    """一键下架看板包：原子归档该包创建的全部看板模块，并记录 uninstall 审计修订。"""
    _assert_boss_or_admin(viewer)
    pack_row = (
        session.execute(
            text(
                "SELECT pack_id, title, current_version, manifest_sha256, signer_key_id, status"
                " FROM hotfix_installed_packs"
                " WHERE tenant_id = :t AND pack_id = :pid"
            ),
            {"t": viewer.tenant_id, "pid": pack_id},
        )
        .mappings()
        .first()
    )
    if pack_row is None or str(pack_row["status"]) == "uninstalled":
        raise PackInstallError(f"看板包 {pack_id} 未安装或已下架")

    ver = str(pack_row["current_version"])
    _apply_pack_modules_in_tx(
        session,
        viewer,
        pack_id=pack_id,
        pack_version=ver,
        compiled_entries=[],
        change_note=f"一键下架看板包 {pack_id}@{ver}",
    )

    session.execute(
        text(
            "UPDATE hotfix_installed_packs"
            " SET status = 'uninstalled', installed_module_ids = ARRAY[]::text[],"
            "     installed_cards_json = '{}'::jsonb, updated_at = now()"
            " WHERE tenant_id = :t AND pack_id = :pid"
        ),
        {"t": viewer.tenant_id, "pid": pack_id},
    )

    rev_id = session.execute(
        text(
            "INSERT INTO hotfix_pack_revisions ("
            "  tenant_id, pack_id, pack_version, action, manifest_json,"
            "  manifest_sig, manifest_sha256, signer_key_id,"
            "  modules_snapshot_json, cards_snapshot_json, actor_user_id, change_note"
            ") VALUES ("
            "  :t, :pid, :ver, 'uninstall', CAST(:mjson AS jsonb),"
            "  '', :msha, :kid, '[]'::jsonb, '{}'::jsonb, :uid, :cnote"
            ") RETURNING revision_id"
        ),
        {
            "t": viewer.tenant_id,
            "pid": pack_id,
            "ver": ver,
            "mjson": json.dumps({"pack_id": pack_id, "version": ver, "uninstalled": True}),
            "msha": str(pack_row["manifest_sha256"]),
            "kid": str(pack_row["signer_key_id"]),
            "uid": viewer.user_id,
            "cnote": f"下架看板包 {pack_id}@{ver}",
        },
    ).scalar_one()

    return PackInstallResult(
        pack_id=pack_id,
        version=ver,
        action="uninstall",
        title=str(pack_row["title"]),
        signer_key_id=str(pack_row["signer_key_id"]),
        module_slugs=[],
        module_ids=[],
        strategy_card_count=0,
        insight_card_count=0,
        revision_id=int(rev_id),
    )
