"""m45_cockpit_modules：自定义经营模块主表与只追加版本快照表（WO-45）。

设计要点（闭环 09 号方案 V0.2 红队 P0-3 / P0-4 / P1-7）：
- revision = "m45_cockpit_modules"，down_revision = "0014"，保持 main 严格单 head
  且与并行分支的 0014/0015/0016 编号零碰撞；
- cockpit_custom_modules：AS RESTRICTIVE 租户锁 + 分离 SELECT/INSERT/UPDATE 策略，
  取消 tenant_all（仅 private_owner / role_shared），CHECK 锁死
  allowed_roles <@ compiled_effective_roles，REVOKE DELETE，GRANT SELECT 给 smb_sales，
  BEFORE UPDATE 触发器锁死不可变列并强制 spec_version 严格 +1；
- cockpit_module_revisions：只追加快照，显式 REVOKE UPDATE, DELETE FROM smb_staff
  抵消 10_roles.sql 的 ALTER DEFAULT PRIVILEGES，严禁授予 smb_sales；
- fn_count_tenant_custom_modules：SECURITY DEFINER 租户计数函数，仅返回整数，防 RLS 盲区绕过配额。

Revision ID: 0014 -> m45_cockpit_modules
"""

from __future__ import annotations

from alembic import op

revision = "m45_cockpit_modules"
down_revision = "0014"
branch_labels = None
depends_on = None

_UPGRADE_DDL = """
CREATE TABLE cockpit_custom_modules (
    module_id                 TEXT NOT NULL,
    tenant_id                 TEXT NOT NULL,
    slug                      TEXT NOT NULL
        CHECK (slug ~ '^[a-z][a-z0-9-]{2,47}$'),
    title                     TEXT NOT NULL
        CHECK (char_length(title) BETWEEN 1 AND 60),
    subtitle                  TEXT NOT NULL DEFAULT ''
        CHECK (char_length(subtitle) <= 140),
    icon                      TEXT NOT NULL DEFAULT 'layers',
    menu_group                TEXT NOT NULL DEFAULT 'custom'
        CHECK (menu_group IN ('custom', 'boss_topic', 'ops_board', 'finance_board')),
    pinned                    BOOLEAN NOT NULL DEFAULT FALSE,
    sort_order                INTEGER NOT NULL DEFAULT 100,
    visibility_scope          TEXT NOT NULL DEFAULT 'private_owner'
        CHECK (visibility_scope IN ('private_owner', 'role_shared')),
    allowed_roles             TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
    compiled_effective_roles  TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
    spec_version              INTEGER NOT NULL DEFAULT 1
        CHECK (spec_version >= 1),
    spec_json                 JSONB NOT NULL,
    status                    TEXT NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft', 'published', 'archived')),
    created_by                TEXT NOT NULL,
    updated_by                TEXT NOT NULL,
    published_by              TEXT,
    source_prompt             TEXT NOT NULL DEFAULT '',
    created_at                TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at                TIMESTAMPTZ NOT NULL DEFAULT now(),
    published_at              TIMESTAMPTZ,
    PRIMARY KEY (tenant_id, module_id),
    UNIQUE (tenant_id, slug),
    CONSTRAINT ck_modules_roles_subset
        CHECK (allowed_roles <@ compiled_effective_roles),
    CONSTRAINT ck_modules_role_shared_nonempty
        CHECK (visibility_scope = 'private_owner' OR cardinality(allowed_roles) >= 1)
);

CREATE INDEX ix_cockpit_modules_tenant_status
    ON cockpit_custom_modules (tenant_id, status, sort_order, slug);

CREATE OR REPLACE FUNCTION trg_cockpit_custom_modules_guard()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    IF NEW.tenant_id IS DISTINCT FROM OLD.tenant_id THEN
        RAISE EXCEPTION 'cockpit_custom_modules.tenant_id 不可修改';
    END IF;
    IF NEW.module_id IS DISTINCT FROM OLD.module_id THEN
        RAISE EXCEPTION 'cockpit_custom_modules.module_id 不可修改';
    END IF;
    IF NEW.created_by IS DISTINCT FROM OLD.created_by THEN
        RAISE EXCEPTION 'cockpit_custom_modules.created_by 不可修改';
    END IF;
    IF NEW.slug IS DISTINCT FROM OLD.slug THEN
        RAISE EXCEPTION 'cockpit_custom_modules.slug 不可修改';
    END IF;
    IF NEW.spec_version IS DISTINCT FROM (OLD.spec_version + 1) THEN
        RAISE EXCEPTION 'cockpit_custom_modules.spec_version 必须严格递增 +1（当前 %，提交 %）',
            OLD.spec_version, NEW.spec_version;
    END IF;
    NEW.updated_at := now();
    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_cockpit_custom_modules_before_update
    BEFORE UPDATE ON cockpit_custom_modules
    FOR EACH ROW
    EXECUTE FUNCTION trg_cockpit_custom_modules_guard();

ALTER TABLE cockpit_custom_modules ENABLE ROW LEVEL SECURITY;
ALTER TABLE cockpit_custom_modules FORCE ROW LEVEL SECURITY;

CREATE POLICY m_tenant ON cockpit_custom_modules
    AS RESTRICTIVE
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

CREATE POLICY m_select ON cockpit_custom_modules
    FOR SELECT
    USING (
        current_setting('app.role', true) IN ('boss', 'admin')
        OR created_by = current_setting('app.user_id', true)
        OR (
            status = 'published'
            AND visibility_scope = 'role_shared'
            AND current_setting('app.role', true) = ANY(allowed_roles)
        )
    );

CREATE POLICY m_insert ON cockpit_custom_modules
    FOR INSERT
    WITH CHECK (
        current_setting('app.role', true) IN ('boss', 'finance', 'ops', 'scm', 'admin')
        AND created_by = current_setting('app.user_id', true)
        AND updated_by = current_setting('app.user_id', true)
        AND status = 'draft'
        AND visibility_scope = 'private_owner'
    );

CREATE POLICY m_update ON cockpit_custom_modules
    FOR UPDATE
    USING (
        current_setting('app.role', true) IN ('boss', 'admin')
        OR (
            current_setting('app.role', true) IN ('finance', 'ops', 'scm')
            AND created_by = current_setting('app.user_id', true)
            AND visibility_scope = 'private_owner'
            AND status <> 'published'
        )
    )
    WITH CHECK (
        current_setting('app.role', true) IN ('boss', 'admin')
        OR (
            current_setting('app.role', true) IN ('finance', 'ops', 'scm')
            AND created_by = current_setting('app.user_id', true)
            AND updated_by = current_setting('app.user_id', true)
            AND visibility_scope = 'private_owner'
            AND status IN ('draft', 'archived')
        )
    );

REVOKE ALL ON cockpit_custom_modules FROM smb_staff, smb_sales;
GRANT SELECT, INSERT, UPDATE ON cockpit_custom_modules TO smb_staff;
GRANT SELECT (
    module_id, tenant_id, slug, title, subtitle, icon, menu_group,
    pinned, sort_order, visibility_scope, allowed_roles,
    compiled_effective_roles, spec_version, spec_json, status,
    created_by, updated_by, published_by, created_at, updated_at, published_at
) ON cockpit_custom_modules TO smb_sales;

CREATE TABLE cockpit_module_revisions (
    revision_id               BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id                 TEXT NOT NULL,
    module_id                 TEXT NOT NULL,
    spec_version              INTEGER NOT NULL CHECK (spec_version >= 1),
    action                    TEXT NOT NULL
        CHECK (action IN ('create', 'update', 'publish', 'archive', 'rollback', 'reorder')),
    status                    TEXT NOT NULL
        CHECK (status IN ('draft', 'published', 'archived')),
    visibility_scope          TEXT NOT NULL
        CHECK (visibility_scope IN ('private_owner', 'role_shared')),
    allowed_roles             TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
    compiled_effective_roles  TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
    spec_json                 JSONB NOT NULL,
    actor_user_id             TEXT NOT NULL,
    actor_role                TEXT NOT NULL,
    source_prompt             TEXT NOT NULL DEFAULT '',
    change_note               TEXT NOT NULL DEFAULT '',
    created_at                TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (tenant_id, module_id)
        REFERENCES cockpit_custom_modules (tenant_id, module_id),
    UNIQUE (tenant_id, module_id, spec_version)
);

CREATE INDEX ix_cockpit_module_revisions_lookup
    ON cockpit_module_revisions (tenant_id, module_id, spec_version DESC);

ALTER TABLE cockpit_module_revisions ENABLE ROW LEVEL SECURITY;
ALTER TABLE cockpit_module_revisions FORCE ROW LEVEL SECURITY;

CREATE POLICY mr_tenant ON cockpit_module_revisions
    AS RESTRICTIVE
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

CREATE POLICY mr_select ON cockpit_module_revisions
    FOR SELECT
    USING (
        current_setting('app.role', true) IN ('boss', 'admin')
        OR EXISTS (
            SELECT 1 FROM cockpit_custom_modules m
            WHERE m.tenant_id = cockpit_module_revisions.tenant_id
              AND m.module_id = cockpit_module_revisions.module_id
              AND m.created_by = current_setting('app.user_id', true)
        )
    );

CREATE POLICY mr_insert ON cockpit_module_revisions
    FOR INSERT
    WITH CHECK (
        current_setting('app.role', true) IN ('boss', 'finance', 'ops', 'scm', 'admin')
        AND actor_user_id = current_setting('app.user_id', true)
        AND actor_role = current_setting('app.role', true)
        AND (
            current_setting('app.role', true) IN ('boss', 'admin')
            OR EXISTS (
                SELECT 1 FROM cockpit_custom_modules m
                WHERE m.tenant_id = cockpit_module_revisions.tenant_id
                  AND m.module_id = cockpit_module_revisions.module_id
                  AND m.created_by = current_setting('app.user_id', true)
            )
        )
    );

REVOKE ALL ON cockpit_module_revisions FROM smb_staff, smb_sales;
GRANT SELECT, INSERT ON cockpit_module_revisions TO smb_staff;
GRANT USAGE, SELECT ON SEQUENCE cockpit_module_revisions_revision_id_seq TO smb_staff;

CREATE OR REPLACE FUNCTION fn_count_tenant_custom_modules(p_tenant_id TEXT)
RETURNS INTEGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_cnt INTEGER;
BEGIN
    IF p_tenant_id IS DISTINCT FROM current_setting('app.tenant_id', true) THEN
        RAISE EXCEPTION '跨租户配额查询已被拒绝';
    END IF;
    SELECT COUNT(*)::INTEGER INTO v_cnt
    FROM cockpit_custom_modules
    WHERE tenant_id = p_tenant_id
      AND status <> 'archived';
    RETURN COALESCE(v_cnt, 0);
END;
$$;

REVOKE ALL ON FUNCTION fn_count_tenant_custom_modules(TEXT) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION fn_count_tenant_custom_modules(TEXT) TO smb_staff;
"""

_DOWNGRADE_DDL = """
DROP FUNCTION IF EXISTS fn_count_tenant_custom_modules(TEXT);
DROP TABLE IF EXISTS cockpit_module_revisions;
DROP TRIGGER IF EXISTS trg_cockpit_custom_modules_before_update ON cockpit_custom_modules;
DROP FUNCTION IF EXISTS trg_cockpit_custom_modules_guard();
DROP TABLE IF EXISTS cockpit_custom_modules;
"""


def upgrade() -> None:
    op.execute(_UPGRADE_DDL)


def downgrade() -> None:
    op.execute(_DOWNGRADE_DDL)
