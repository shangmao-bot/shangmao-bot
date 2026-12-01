"""V21-WO-07 签名看板包（Board Pack）热更新底座：更新源、已装包、只追加修订快照与模块来源字段。"""

from __future__ import annotations

from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None

_UPGRADE_SQL = """
-- 1) 为 cockpit_custom_modules 增加看板包来源字段，支持包级原位升级与回滚
ALTER TABLE cockpit_custom_modules
    ADD COLUMN source_pack_id      TEXT,
    ADD COLUMN source_pack_version TEXT,
    ADD COLUMN source_module_key   TEXT;

CREATE UNIQUE INDEX uq_cockpit_modules_pack_key
    ON cockpit_custom_modules (tenant_id, source_pack_id, source_module_key)
    WHERE source_pack_id IS NOT NULL;

GRANT SELECT (source_pack_id, source_pack_version, source_module_key)
    ON cockpit_custom_modules TO smb_sales;

-- 2) 看板热更新源配置表（默认官方源 + 可选国内加速镜像 / 企业私有签名源）
CREATE TABLE hotfix_update_sources (
    tenant_id         TEXT NOT NULL,
    source_id         TEXT NOT NULL
        CHECK (source_id ~ '^[a-z][a-z0-9_-]{1,31}$'),
    name              TEXT NOT NULL CHECK (char_length(btrim(name)) BETWEEN 1 AND 80),
    manifest_url      TEXT NOT NULL CHECK (manifest_url LIKE 'https://%'),
    mirror_url        TEXT CHECK (mirror_url IS NULL OR mirror_url = '' OR mirror_url LIKE 'https://%'),
    public_key_b64    TEXT,
    is_official       BOOLEAN NOT NULL DEFAULT FALSE,
    is_enabled        BOOLEAN NOT NULL DEFAULT TRUE,
    last_checked_at   TIMESTAMPTZ,
    last_check_status TEXT NOT NULL DEFAULT '',
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, source_id)
);

-- 3) 已安装看板包主表
CREATE TABLE hotfix_installed_packs (
    tenant_id            TEXT NOT NULL,
    pack_id              TEXT NOT NULL
        CHECK (pack_id ~ '^[a-z][a-z0-9-]{2,47}$'),
    source_id            TEXT NOT NULL DEFAULT 'official',
    title                TEXT NOT NULL CHECK (char_length(btrim(title)) BETWEEN 1 AND 80),
    summary              TEXT NOT NULL DEFAULT '',
    current_version      TEXT NOT NULL CHECK (char_length(btrim(current_version)) BETWEEN 1 AND 32),
    manifest_sha256      TEXT NOT NULL CHECK (char_length(manifest_sha256) = 64),
    signer_key_id        TEXT NOT NULL CHECK (char_length(btrim(signer_key_id)) BETWEEN 1 AND 64),
    status               TEXT NOT NULL DEFAULT 'installed'
        CHECK (status IN ('installed', 'uninstalled')),
    installed_module_ids TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
    installed_cards_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    installed_by         TEXT NOT NULL,
    installed_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, pack_id)
);
CREATE INDEX ix_hotfix_installed_packs_status
    ON hotfix_installed_packs (tenant_id, status, updated_at DESC);

-- 4) 看板包只追加修订快照表（支撑一键原子回滚至任意历史版本）
CREATE TABLE hotfix_pack_revisions (
    revision_id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id             TEXT NOT NULL,
    pack_id               TEXT NOT NULL,
    pack_version          TEXT NOT NULL,
    action                TEXT NOT NULL
        CHECK (action IN ('install', 'upgrade', 'rollback', 'uninstall')),
    manifest_json         JSONB NOT NULL,
    manifest_sig          TEXT NOT NULL DEFAULT '',
    manifest_sha256       TEXT NOT NULL CHECK (char_length(manifest_sha256) = 64),
    signer_key_id         TEXT NOT NULL,
    modules_snapshot_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    cards_snapshot_json   JSONB NOT NULL DEFAULT '{}'::jsonb,
    actor_user_id         TEXT NOT NULL,
    change_note           TEXT NOT NULL DEFAULT '',
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (tenant_id, pack_id)
        REFERENCES hotfix_installed_packs (tenant_id, pack_id)
);
CREATE INDEX ix_hotfix_pack_revisions_lookup
    ON hotfix_pack_revisions (tenant_id, pack_id, created_at DESC, revision_id DESC);

-- ============ 全表 ENABLE + FORCE ROW LEVEL SECURITY（仅本租户 boss/admin 可操作） ============
ALTER TABLE hotfix_update_sources ENABLE ROW LEVEL SECURITY;
ALTER TABLE hotfix_update_sources FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_hotfix_sources_admin ON hotfix_update_sources
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    )
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    );

ALTER TABLE hotfix_installed_packs ENABLE ROW LEVEL SECURITY;
ALTER TABLE hotfix_installed_packs FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_hotfix_packs_admin ON hotfix_installed_packs
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    )
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    );

ALTER TABLE hotfix_pack_revisions ENABLE ROW LEVEL SECURITY;
ALTER TABLE hotfix_pack_revisions FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_hotfix_revisions_admin ON hotfix_pack_revisions
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    )
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    );

-- 最小权限：撤销 PUBLIC / smb_app / smb_sales 权限；修订表严格只追加
REVOKE ALL ON TABLE hotfix_update_sources, hotfix_installed_packs, hotfix_pack_revisions
    FROM PUBLIC, smb_app, smb_sales, smb_staff;
REVOKE ALL ON SEQUENCE hotfix_pack_revisions_revision_id_seq
    FROM PUBLIC, smb_app, smb_sales, smb_staff;

GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE hotfix_update_sources TO smb_staff;
GRANT SELECT, INSERT, UPDATE ON TABLE hotfix_installed_packs TO smb_staff;
GRANT SELECT, INSERT ON TABLE hotfix_pack_revisions TO smb_staff;
GRANT USAGE, SELECT ON SEQUENCE hotfix_pack_revisions_revision_id_seq TO smb_staff;
"""

_DOWNGRADE_SQL = """
DROP TABLE IF EXISTS hotfix_pack_revisions;
DROP TABLE IF EXISTS hotfix_installed_packs;
DROP TABLE IF EXISTS hotfix_update_sources;

DROP INDEX IF EXISTS uq_cockpit_modules_pack_key;
ALTER TABLE cockpit_custom_modules
    DROP COLUMN IF EXISTS source_module_key,
    DROP COLUMN IF EXISTS source_pack_version,
    DROP COLUMN IF EXISTS source_pack_id;
"""


def upgrade() -> None:
    op.execute(_UPGRADE_SQL)


def downgrade() -> None:
    op.execute(_DOWNGRADE_SQL)
