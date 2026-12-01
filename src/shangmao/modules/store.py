"""自定义模块 PostgreSQL 持久化、版本回滚与租户配额仓储（WO-45）。

硬约束（闭环 09 号方案 V0.2 P0-3 / P1-6 / P1-7 / P2-4）：
1. 全部读写严格运行在调用者自己的 rls_session 内，绝不切换 owner_session；
2. 主表与版本快照表严格在同一事务内写入，中途严禁 commit() 以防事务级 RLS 上下文丢失；
3. 服务端生成带随机后缀的 slug（杜绝撞名探测他人私有模块），不可见模块统一按不存在处理；
4. 创建前调用 SECURITY DEFINER 配额函数 fn_count_tenant_custom_modules(:t) 校验单租户上限；
5. 更新/发布/下架/回滚强制校验 expected_version（乐观锁，冲突抛 VersionConflictError -> 409）；
6. 回滚必须重新通过当前最新目录的 compile_module_spec 6 道门禁，不通过直接拒绝。
"""

from __future__ import annotations

import json
import re
import secrets
import uuid
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.cockpit_auth import BOSS_ADMIN_ROLES, STAFF_ROLE_SET, ViewerContext
from shangmao.modules.compiler import CompiledModulePlan, compile_module_spec
from shangmao.modules.spec import (
    MAX_MODULES_PER_TENANT,
    MAX_PINNED_MODULES,
    RESERVED_SLUGS,
    ModuleDescriptor,
    ModuleRevisionOut,
    ModuleSpec,
    VisibilityScope,
    is_valid_slug,
)


class ModuleNotFoundError(LookupError):
    """模块不存在或对当前用户不可见（统一回 404，不泄露存在性）。"""


class VersionConflictError(RuntimeError):
    """乐观锁版本冲突（If-Match 与当前 spec_version 不一致，回 409）。"""


class QuotaExceededError(ValueError):
    """超过单租户自定义模块数或主栏钉选上限（回 400）。"""


def _generate_server_slug(title: str, slug_hint: str | None = None) -> str:
    """服务端生成带 6 位随机后缀的合规 slug，彻底消除重名探测侧信道。"""
    source = (slug_hint or title or "mod").lower()
    ascii_part = re.sub(r"[^a-z0-9]+", "-", source).strip("-")
    if not ascii_part or not ascii_part[0].isalpha():
        ascii_part = f"mod-{ascii_part}" if ascii_part else "mod"
    prefix = ascii_part[:38].rstrip("-")
    if not prefix or not prefix[0].isalpha():
        prefix = "mod"
    for _ in range(10):
        candidate = f"{prefix}-{secrets.token_hex(3)}"
        if is_valid_slug(candidate) and candidate not in RESERVED_SLUGS:
            return candidate
    return f"mod-{secrets.token_hex(6)}"


def _row_to_descriptor(row: Any) -> ModuleDescriptor:
    return ModuleDescriptor(
        module_id=str(row["module_id"]),
        slug=str(row["slug"]),
        title=str(row["title"]),
        subtitle=str(row["subtitle"] or ""),
        icon=row["icon"],
        menu_group=row["menu_group"],
        pinned=bool(row["pinned"]),
        sort_order=int(row["sort_order"]),
        visibility_scope=row["visibility_scope"],
        allowed_roles=[str(r) for r in (row["allowed_roles"] or [])],
        compiled_effective_roles=[str(r) for r in (row["compiled_effective_roles"] or [])],
        status=row["status"],
        spec_version=int(row["spec_version"]),
        created_by=str(row["created_by"]),
        updated_at=row["updated_at"].isoformat() if row["updated_at"] is not None else "",
        published_at=row["published_at"].isoformat() if row["published_at"] is not None else None,
    )


def _insert_revision(
    session: Session,
    *,
    tenant_id: str,
    module_id: str,
    spec_version: int,
    action: str,
    status: str,
    visibility_scope: str,
    allowed_roles: list[str],
    compiled_effective_roles: list[str],
    spec: ModuleSpec,
    viewer: ViewerContext,
    source_prompt: str = "",
    change_note: str = "",
) -> None:
    session.execute(
        text(
            """
            INSERT INTO cockpit_module_revisions (
                tenant_id, module_id, spec_version, action, status,
                visibility_scope, allowed_roles, compiled_effective_roles,
                spec_json, actor_user_id, actor_role, source_prompt, change_note
            )
            VALUES (
                :t, :mid, :ver, :action, :status,
                :vscope, CAST(:aroles AS text[]), CAST(:eroles AS text[]),
                CAST(:sjson AS jsonb), :uid, :role, :sprompt, :cnote
            )
            """
        ),
        {
            "t": tenant_id,
            "mid": module_id,
            "ver": spec_version,
            "action": action,
            "status": status,
            "vscope": visibility_scope,
            "aroles": allowed_roles,
            "eroles": compiled_effective_roles,
            "sjson": json.dumps(spec.model_dump(mode="json"), ensure_ascii=False),
            "uid": viewer.user_id,
            "role": viewer.role,
            "sprompt": source_prompt[:500],
            "cnote": change_note[:300],
        },
    )


def _count_pinned_published(
    session: Session, tenant_id: str, *, exclude_module_id: str | None = None
) -> int:
    sql = (
        "SELECT COUNT(*) FROM cockpit_custom_modules"
        " WHERE tenant_id = :t AND status = 'published' AND pinned = TRUE"
    )
    params: dict[str, Any] = {"t": tenant_id}
    if exclude_module_id:
        sql += " AND module_id <> :mid"
        params["mid"] = exclude_module_id
    return int(session.scalar(text(sql), params) or 0)


def list_visible_modules(
    session: Session,
    viewer: ViewerContext,
    *,
    include_archived: bool = False,
) -> list[ModuleDescriptor]:
    """列出当前访问者在 RLS 策略下可见的自定义模块。"""
    where_arch = "" if include_archived else " AND status <> 'archived'"
    rows = (
        session.execute(
            text(
                f"""
                SELECT module_id, slug, title, subtitle, icon, menu_group, pinned,
                       sort_order, visibility_scope, allowed_roles, compiled_effective_roles,
                       status, spec_version, created_by, updated_at, published_at
                FROM cockpit_custom_modules
                WHERE tenant_id = :t {where_arch}
                ORDER BY pinned DESC, sort_order ASC, updated_at DESC, slug ASC
                """
            ),
            {"t": viewer.tenant_id},
        )
        .mappings()
        .all()
    )
    return [_row_to_descriptor(r) for r in rows]


def get_module_by_slug(
    session: Session,
    viewer: ViewerContext,
    slug: str,
) -> tuple[ModuleDescriptor, ModuleSpec]:
    """按 slug 加载当前访问者可见的自定义模块；不可见或不存在统一抛 ModuleNotFoundError。"""
    row = (
        session.execute(
            text(
                """
                SELECT module_id, slug, title, subtitle, icon, menu_group, pinned,
                       sort_order, visibility_scope, allowed_roles, compiled_effective_roles,
                       status, spec_version, spec_json, created_by, updated_at, published_at
                FROM cockpit_custom_modules
                WHERE tenant_id = :t AND slug = :slug
                """
            ),
            {"t": viewer.tenant_id, "slug": slug},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise ModuleNotFoundError(f"自定义模块不存在或无权访问：{slug}")
    raw_spec = row["spec_json"]
    if isinstance(raw_spec, str):
        raw_spec = json.loads(raw_spec)
    return _row_to_descriptor(row), ModuleSpec.model_validate(raw_spec)


def list_module_revisions(
    session: Session,
    viewer: ViewerContext,
    slug: str,
) -> list[ModuleRevisionOut]:
    """读取模块历史版本快照（仅老板/管理员或创建者可见，sales 被 DB 层拒绝）。"""
    desc, _ = get_module_by_slug(session, viewer, slug)
    rows = (
        session.execute(
            text(
                """
                SELECT revision_id, spec_version, action, status, visibility_scope,
                       allowed_roles, actor_user_id, actor_role, change_note, created_at
                FROM cockpit_module_revisions
                WHERE tenant_id = :t AND module_id = :mid
                ORDER BY spec_version DESC
                LIMIT 50
                """
            ),
            {"t": viewer.tenant_id, "mid": desc.module_id},
        )
        .mappings()
        .all()
    )
    return [
        ModuleRevisionOut(
            revision_id=int(r["revision_id"]),
            spec_version=int(r["spec_version"]),
            action=str(r["action"]),
            status=r["status"],
            visibility_scope=r["visibility_scope"],
            allowed_roles=[str(x) for x in (r["allowed_roles"] or [])],
            actor_user_id=str(r["actor_user_id"]),
            actor_role=str(r["actor_role"]),
            change_note=str(r["change_note"] or ""),
            created_at=r["created_at"].isoformat() if r["created_at"] is not None else "",
        )
        for r in rows
    ]


def create_draft_module(
    session: Session,
    viewer: ViewerContext,
    raw_spec: ModuleSpec | dict[str, Any],
    *,
    slug_hint: str | None = None,
    source_prompt: str = "",
    change_note: str = "新建自定义模块草稿",
) -> tuple[ModuleDescriptor, CompiledModulePlan]:
    """在调用者 rls_session 内新建私有草稿模块（初始必为 draft + private_owner）。"""
    if viewer.role not in STAFF_ROLE_SET:
        raise PermissionError(f"岗位 {viewer.role} 无权创建自定义模块")

    current_count = int(
        session.scalar(
            text("SELECT fn_count_tenant_custom_modules(:t)"),
            {"t": viewer.tenant_id},
        )
        or 0
    )
    if current_count >= MAX_MODULES_PER_TENANT:
        raise QuotaExceededError(
            f"当前企业自定义模块数量已达上限（{MAX_MODULES_PER_TENANT} 个），请先下架不用的模块"
        )

    plan = compile_module_spec(
        raw_spec,
        actor_role=viewer.role,
        visibility_scope="private_owner",
        session=session,
        viewer=viewer,
    )
    spec = plan.spec
    module_id = f"mod_{uuid.uuid4().hex[:16]}"
    slug = _generate_server_slug(spec.title, slug_hint=slug_hint)
    effective_roles = list(plan.compiled_effective_roles)
    allowed_roles = list(plan.resolved_allowed_roles)

    row = (
        session.execute(
            text(
                """
                INSERT INTO cockpit_custom_modules (
                    module_id, tenant_id, slug, title, subtitle, icon, menu_group,
                    pinned, sort_order, visibility_scope, allowed_roles,
                    compiled_effective_roles, spec_version, spec_json, status,
                    created_by, updated_by, source_prompt
                )
                VALUES (
                    :mid, :t, :slug, :title, :subtitle, :icon, :mgroup,
                    FALSE, 100, 'private_owner', CAST(:aroles AS text[]),
                    CAST(:eroles AS text[]), 1, CAST(:sjson AS jsonb), 'draft',
                    :uid, :uid, :sprompt
                )
                RETURNING module_id, slug, title, subtitle, icon, menu_group, pinned,
                          sort_order, visibility_scope, allowed_roles, compiled_effective_roles,
                          status, spec_version, created_by, updated_at, published_at
                """
            ),
            {
                "mid": module_id,
                "t": viewer.tenant_id,
                "slug": slug,
                "title": spec.title,
                "subtitle": spec.subtitle,
                "icon": spec.icon,
                "mgroup": spec.menu_group,
                "aroles": allowed_roles,
                "eroles": effective_roles,
                "sjson": json.dumps(spec.model_dump(mode="json"), ensure_ascii=False),
                "uid": viewer.user_id,
                "sprompt": source_prompt[:500],
            },
        )
        .mappings()
        .one()
    )
    _insert_revision(
        session,
        tenant_id=viewer.tenant_id,
        module_id=module_id,
        spec_version=1,
        action="create",
        status="draft",
        visibility_scope="private_owner",
        allowed_roles=allowed_roles,
        compiled_effective_roles=effective_roles,
        spec=spec,
        viewer=viewer,
        source_prompt=source_prompt,
        change_note=change_note,
    )
    return _row_to_descriptor(row), plan


def update_module_spec(
    session: Session,
    viewer: ViewerContext,
    slug: str,
    raw_spec: ModuleSpec | dict[str, Any],
    *,
    expected_version: int,
    source_prompt: str = "",
    change_note: str = "更新模块配置",
) -> tuple[ModuleDescriptor, CompiledModulePlan]:
    """更新模块规范（带 If-Match 乐观锁；非 boss/admin 仅可改本人私有草稿）。"""
    desc, _old_spec = get_module_by_slug(session, viewer, slug)
    if viewer.role not in BOSS_ADMIN_ROLES:
        if desc.created_by != viewer.user_id or desc.visibility_scope != "private_owner":
            raise PermissionError("当前岗位仅允许修改本人创建的私有草稿模块")
        if desc.status == "published":
            raise PermissionError("已发布模块仅允许老板或管理员修改")
    if desc.spec_version != expected_version:
        raise VersionConflictError(
            f"模块版本已变更（期望 v{expected_version}，当前 v{desc.spec_version}），请刷新后重试"
        )

    plan = compile_module_spec(
        raw_spec,
        actor_role=viewer.role,
        visibility_scope=desc.visibility_scope,
        requested_roles=desc.allowed_roles if desc.visibility_scope == "role_shared" else None,
        session=session,
        viewer=viewer,
    )
    spec = plan.spec
    new_pinned = (
        spec.pinned if (viewer.role in BOSS_ADMIN_ROLES and desc.status == "published") else False
    )
    if (
        new_pinned
        and _count_pinned_published(session, viewer.tenant_id, exclude_module_id=desc.module_id)
        >= MAX_PINNED_MODULES
    ):
        raise QuotaExceededError(f"导航主栏最多钉选 {MAX_PINNED_MODULES} 个自定义模块")

    next_ver = desc.spec_version + 1
    row = (
        session.execute(
            text(
                """
                UPDATE cockpit_custom_modules
                SET title = :title,
                    subtitle = :subtitle,
                    icon = :icon,
                    menu_group = :mgroup,
                    pinned = :pinned,
                    allowed_roles = CAST(:aroles AS text[]),
                    compiled_effective_roles = CAST(:eroles AS text[]),
                    spec_version = :nver,
                    spec_json = CAST(:sjson AS jsonb),
                    updated_by = :uid
                WHERE tenant_id = :t AND module_id = :mid AND spec_version = :ever
                RETURNING module_id, slug, title, subtitle, icon, menu_group, pinned,
                          sort_order, visibility_scope, allowed_roles, compiled_effective_roles,
                          status, spec_version, created_by, updated_at, published_at
                """
            ),
            {
                "t": viewer.tenant_id,
                "mid": desc.module_id,
                "ever": expected_version,
                "nver": next_ver,
                "title": spec.title,
                "subtitle": spec.subtitle,
                "icon": spec.icon,
                "mgroup": spec.menu_group,
                "pinned": new_pinned,
                "aroles": list(plan.resolved_allowed_roles),
                "eroles": list(plan.compiled_effective_roles),
                "sjson": json.dumps(spec.model_dump(mode="json"), ensure_ascii=False),
                "uid": viewer.user_id,
            },
        )
        .mappings()
        .first()
    )
    if row is None:
        raise VersionConflictError("模块已被并发修改，请刷新后重试")

    _insert_revision(
        session,
        tenant_id=viewer.tenant_id,
        module_id=desc.module_id,
        spec_version=next_ver,
        action="update",
        status=desc.status,
        visibility_scope=desc.visibility_scope,
        allowed_roles=list(plan.resolved_allowed_roles),
        compiled_effective_roles=list(plan.compiled_effective_roles),
        spec=spec,
        viewer=viewer,
        source_prompt=source_prompt[:500],
        change_note=change_note,
    )
    return _row_to_descriptor(row), plan


def publish_module(
    session: Session,
    viewer: ViewerContext,
    slug: str,
    *,
    expected_version: int,
    visibility_scope: VisibilityScope,
    allowed_roles: list[str] | None = None,
    pinned: bool = False,
    raw_spec: ModuleSpec | dict[str, Any] | None = None,
    source_prompt: str = "",
    change_note: str = "确认上架到菜单栏",
) -> tuple[ModuleDescriptor, CompiledModulePlan]:
    """发布模块到菜单栏（仅 boss/admin，强制重跑 6 道编译门禁与钉选上限校验）。

    当传入 raw_spec 时，在单次事务内原子更新 spec 与发布状态，杜绝“先改线上再发布失败”的部分写入。
    """
    if viewer.role not in BOSS_ADMIN_ROLES:
        raise PermissionError("仅老板或管理员可发布模块到菜单栏")
    desc, current_spec = get_module_by_slug(session, viewer, slug)
    if desc.spec_version != expected_version:
        raise VersionConflictError(
            f"模块版本已变更（期望 v{expected_version}，当前 v{desc.spec_version}），请刷新后重试"
        )
    if (
        pinned
        and _count_pinned_published(session, viewer.tenant_id, exclude_module_id=desc.module_id)
        >= MAX_PINNED_MODULES
    ):
        raise QuotaExceededError(
            f"导航主栏最多钉选 {MAX_PINNED_MODULES} 个自定义模块，"
            "其余会自动收纳在「★ 我的模块」下拉菜单"
        )

    plan = compile_module_spec(
        raw_spec if raw_spec is not None else current_spec,
        actor_role=viewer.role,
        visibility_scope=visibility_scope,
        requested_roles=allowed_roles,
        session=session,
        viewer=viewer,
    )
    updated_spec = plan.spec.model_copy(update={"pinned": pinned})
    next_ver = desc.spec_version + 1
    row = (
        session.execute(
            text(
                """
                UPDATE cockpit_custom_modules
                SET title = :title,
                    subtitle = :subtitle,
                    icon = :icon,
                    menu_group = :mgroup,
                    status = 'published',
                    pinned = :pinned,
                    visibility_scope = :vscope,
                    allowed_roles = CAST(:aroles AS text[]),
                    compiled_effective_roles = CAST(:eroles AS text[]),
                    spec_version = :nver,
                    spec_json = CAST(:sjson AS jsonb),
                    updated_by = :uid,
                    published_by = :uid,
                    published_at = now()
                WHERE tenant_id = :t AND module_id = :mid AND spec_version = :ever
                RETURNING module_id, slug, title, subtitle, icon, menu_group, pinned,
                          sort_order, visibility_scope, allowed_roles, compiled_effective_roles,
                          status, spec_version, created_by, updated_at, published_at
                """
            ),
            {
                "t": viewer.tenant_id,
                "mid": desc.module_id,
                "ever": expected_version,
                "nver": next_ver,
                "title": updated_spec.title,
                "subtitle": updated_spec.subtitle,
                "icon": updated_spec.icon,
                "mgroup": updated_spec.menu_group,
                "pinned": pinned,
                "vscope": visibility_scope,
                "aroles": list(plan.resolved_allowed_roles),
                "eroles": list(plan.compiled_effective_roles),
                "sjson": json.dumps(updated_spec.model_dump(mode="json"), ensure_ascii=False),
                "uid": viewer.user_id,
            },
        )
        .mappings()
        .first()
    )
    if row is None:
        raise VersionConflictError("模块已被并发修改，请刷新后重试")

    _insert_revision(
        session,
        tenant_id=viewer.tenant_id,
        module_id=desc.module_id,
        spec_version=next_ver,
        action="publish",
        status="published",
        visibility_scope=visibility_scope,
        allowed_roles=list(plan.resolved_allowed_roles),
        compiled_effective_roles=list(plan.compiled_effective_roles),
        spec=updated_spec,
        viewer=viewer,
        source_prompt=source_prompt[:500],
        change_note=change_note,
    )
    return _row_to_descriptor(row), plan


def archive_module(
    session: Session,
    viewer: ViewerContext,
    slug: str,
    *,
    expected_version: int,
    reason: str = "从菜单下架",
) -> ModuleDescriptor:
    """下架模块（只做 archived 软下架，禁止 DELETE，可随时回滚恢复）。"""
    if viewer.role not in BOSS_ADMIN_ROLES:
        raise PermissionError("仅老板或管理员可下架菜单模块")
    desc, spec = get_module_by_slug(session, viewer, slug)
    if desc.spec_version != expected_version:
        raise VersionConflictError(
            f"模块版本已变更（期望 v{expected_version}，当前 v{desc.spec_version}）"
        )
    next_ver = desc.spec_version + 1
    row = (
        session.execute(
            text(
                """
                UPDATE cockpit_custom_modules
                SET status = 'archived',
                    pinned = FALSE,
                    spec_version = :nver,
                    updated_by = :uid
                WHERE tenant_id = :t AND module_id = :mid AND spec_version = :ever
                RETURNING module_id, slug, title, subtitle, icon, menu_group, pinned,
                          sort_order, visibility_scope, allowed_roles, compiled_effective_roles,
                          status, spec_version, created_by, updated_at, published_at
                """
            ),
            {
                "t": viewer.tenant_id,
                "mid": desc.module_id,
                "ever": expected_version,
                "nver": next_ver,
                "uid": viewer.user_id,
            },
        )
        .mappings()
        .first()
    )
    if row is None:
        raise VersionConflictError("模块已被并发修改，请刷新后重试")

    _insert_revision(
        session,
        tenant_id=viewer.tenant_id,
        module_id=desc.module_id,
        spec_version=next_ver,
        action="archive",
        status="archived",
        visibility_scope=desc.visibility_scope,
        allowed_roles=list(desc.allowed_roles),
        compiled_effective_roles=list(desc.compiled_effective_roles),
        spec=spec,
        viewer=viewer,
        change_note=reason,
    )
    return _row_to_descriptor(row)


def rollback_module(
    session: Session,
    viewer: ViewerContext,
    slug: str,
    *,
    target_version: int,
    expected_version: int,
    reason: str = "回滚到历史版本",
) -> tuple[ModuleDescriptor, CompiledModulePlan]:
    """回滚到历史快照版本：强制按当前最新目录重新编译 6 道门禁，不通过直接拒绝！"""
    if viewer.role not in BOSS_ADMIN_ROLES:
        raise PermissionError("仅老板或管理员可执行模块版本回滚")
    desc, _cur_spec = get_module_by_slug(session, viewer, slug)
    if desc.spec_version != expected_version:
        raise VersionConflictError(
            f"模块版本已变更（期望 v{expected_version}，当前 v{desc.spec_version}）"
        )
    if desc.status == "archived":
        current_count = int(
            session.scalar(
                text("SELECT fn_count_tenant_custom_modules(:t)"),
                {"t": viewer.tenant_id},
            )
            or 0
        )
        if current_count >= MAX_MODULES_PER_TENANT:
            raise QuotaExceededError(
                f"当前企业自定义模块数量已达上限（{MAX_MODULES_PER_TENANT} 个），"
                "请先下架其他模块后再回滚恢复"
            )

    rev = (
        session.execute(
            text(
                """
                SELECT spec_version, status, visibility_scope, allowed_roles, spec_json
                FROM cockpit_module_revisions
                WHERE tenant_id = :t AND module_id = :mid AND spec_version = :tver
                """
            ),
            {"t": viewer.tenant_id, "mid": desc.module_id, "tver": target_version},
        )
        .mappings()
        .first()
    )
    if rev is None:
        raise ModuleNotFoundError(f"找不到历史版本 v{target_version}")

    raw_spec = rev["spec_json"]
    if isinstance(raw_spec, str):
        raw_spec = json.loads(raw_spec)
    target_vscope: VisibilityScope = rev["visibility_scope"]
    target_roles = [str(r) for r in (rev["allowed_roles"] or [])]

    # 强制重跑当前最新目录的 6 道门禁，防止回滚复活已被收紧的敏感权限
    plan = compile_module_spec(
        raw_spec,
        actor_role=viewer.role,
        visibility_scope=target_vscope,
        requested_roles=target_roles if target_vscope == "role_shared" else None,
        session=session,
        viewer=viewer,
    )
    # 回滚后统一落为 draft（安全起见由老板确认再发布，避免静默恢复已下架公开链接）
    restored_status = "draft"
    restored_spec = plan.spec.model_copy(update={"pinned": False})
    next_ver = desc.spec_version + 1
    row = (
        session.execute(
            text(
                """
                UPDATE cockpit_custom_modules
                SET title = :title,
                    subtitle = :subtitle,
                    icon = :icon,
                    menu_group = :mgroup,
                    pinned = FALSE,
                    visibility_scope = :vscope,
                    allowed_roles = CAST(:aroles AS text[]),
                    compiled_effective_roles = CAST(:eroles AS text[]),
                    status = :status,
                    spec_version = :nver,
                    spec_json = CAST(:sjson AS jsonb),
                    updated_by = :uid,
                    published_by = NULL,
                    published_at = NULL
                WHERE tenant_id = :t AND module_id = :mid AND spec_version = :ever
                RETURNING module_id, slug, title, subtitle, icon, menu_group, pinned,
                          sort_order, visibility_scope, allowed_roles, compiled_effective_roles,
                          status, spec_version, created_by, updated_at, published_at
                """
            ),
            {
                "t": viewer.tenant_id,
                "mid": desc.module_id,
                "ever": expected_version,
                "nver": next_ver,
                "title": restored_spec.title,
                "subtitle": restored_spec.subtitle,
                "icon": restored_spec.icon,
                "mgroup": restored_spec.menu_group,
                "vscope": target_vscope,
                "aroles": list(plan.resolved_allowed_roles),
                "eroles": list(plan.compiled_effective_roles),
                "status": restored_status,
                "sjson": json.dumps(restored_spec.model_dump(mode="json"), ensure_ascii=False),
                "uid": viewer.user_id,
            },
        )
        .mappings()
        .first()
    )
    if row is None:
        raise VersionConflictError("模块已被并发修改，请刷新后重试")

    _insert_revision(
        session,
        tenant_id=viewer.tenant_id,
        module_id=desc.module_id,
        spec_version=next_ver,
        action="rollback",
        status=restored_status,
        visibility_scope=target_vscope,
        allowed_roles=list(plan.resolved_allowed_roles),
        compiled_effective_roles=list(plan.compiled_effective_roles),
        spec=restored_spec,
        viewer=viewer,
        change_note=f"回滚至 v{target_version}：{reason}",
    )
    return _row_to_descriptor(row), plan


def reorder_modules(
    session: Session,
    viewer: ViewerContext,
    items: list[tuple[str, int, bool]],
) -> list[ModuleDescriptor]:
    """批量调整模块排序与主栏钉选（仅 boss/admin，全租户口径校验钉选 <= MAX_PINNED_MODULES）。"""
    if viewer.role not in BOSS_ADMIN_ROLES:
        raise PermissionError("仅老板或管理员可调整菜单排序与钉选")

    resolved: list[tuple[ModuleDescriptor, ModuleSpec, int, bool]] = []
    updated_ids: set[str] = set()
    new_pinned_count = 0
    for slug, sort_order, pin in items:
        desc, spec = get_module_by_slug(session, viewer, slug)
        if desc.module_id in updated_ids:
            raise ValueError(f"排序列表中包含重复模块：{slug}")
        updated_ids.add(desc.module_id)
        eff_pin = bool(pin) if desc.status == "published" else False
        if eff_pin:
            new_pinned_count += 1
        resolved.append((desc, spec, int(sort_order), eff_pin))

    # 校验全租户（未在本次更新列表中的其余已发布模块 + 本次更新列表）钉选总数不超上限
    other_pinned = int(
        session.scalar(
            text(
                "SELECT COUNT(*) FROM cockpit_custom_modules"
                " WHERE tenant_id = :t AND status = 'published' AND pinned = TRUE"
                "   AND NOT (module_id = ANY(CAST(:ids AS text[])))"
            ),
            {"t": viewer.tenant_id, "ids": list(updated_ids)},
        )
        or 0
    )
    if other_pinned + new_pinned_count > MAX_PINNED_MODULES:
        raise QuotaExceededError(f"导航主栏最多钉选 {MAX_PINNED_MODULES} 个自定义模块")

    for desc, spec, sort_order, eff_pin in resolved:
        next_ver = desc.spec_version + 1
        updated_spec = spec.model_copy(update={"pinned": eff_pin})
        row = (
            session.execute(
                text(
                    """
                    UPDATE cockpit_custom_modules
                    SET sort_order = :ord,
                        pinned = :pinned,
                        spec_version = :nver,
                        spec_json = CAST(:sjson AS jsonb),
                        updated_by = :uid
                    WHERE tenant_id = :t AND module_id = :mid AND spec_version = :ever
                    RETURNING module_id
                    """
                ),
                {
                    "t": viewer.tenant_id,
                    "mid": desc.module_id,
                    "ever": desc.spec_version,
                    "nver": next_ver,
                    "ord": sort_order,
                    "pinned": eff_pin,
                    "sjson": json.dumps(updated_spec.model_dump(mode="json"), ensure_ascii=False),
                    "uid": viewer.user_id,
                },
            )
            .mappings()
            .first()
        )
        if row is None:
            raise VersionConflictError(f"模块 {desc.slug} 已被并发修改，请刷新后重试")
        _insert_revision(
            session,
            tenant_id=viewer.tenant_id,
            module_id=desc.module_id,
            spec_version=next_ver,
            action="reorder",
            status=desc.status,
            visibility_scope=desc.visibility_scope,
            allowed_roles=list(desc.allowed_roles),
            compiled_effective_roles=list(desc.compiled_effective_roles),
            spec=updated_spec,
            viewer=viewer,
            change_note=f"调整排序={sort_order}，钉选={eff_pin}",
        )
    return list_visible_modules(session, viewer)
