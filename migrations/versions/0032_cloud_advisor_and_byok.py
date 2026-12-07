"""0032 啄客AI 云端专家智囊团与客户自配模型（BYOK）隔离配置与任务表（FORCE RLS）。"""

from __future__ import annotations

from alembic import op

revision = "0032_cloud_advisor_and_byok"
down_revision = "0031_warehouse_damaged_guard"
branch_labels = None
depends_on = None

_UPGRADE_SQL = """
CREATE TABLE sys_cloud_advisor_config (
    tenant_id                             TEXT PRIMARY KEY,
    cloud_enabled                         BOOLEAN NOT NULL DEFAULT FALSE,
    cloud_base_url                        TEXT NOT NULL DEFAULT '',
    instance_id                           TEXT NOT NULL DEFAULT '',
    principal_id                          TEXT NOT NULL DEFAULT '',
    ed25519_pubkey_fingerprint            TEXT NOT NULL DEFAULT '',
    privacy_tier                          TEXT NOT NULL DEFAULT 'strict_ratio',
    cloud_sensitive_signal_waiver         BOOLEAN NOT NULL DEFAULT FALSE,
    allowed_roles_json                    JSONB NOT NULL DEFAULT '["boss","admin"]'::jsonb,
    per_user_daily_credit_cap             INTEGER NOT NULL DEFAULT 200,
    consent_accepted_at                   TIMESTAMPTZ,
    consent_accepted_by                   TEXT NOT NULL DEFAULT '',
    activated_at                          TIMESTAMPTZ,
    byok_enabled                          BOOLEAN NOT NULL DEFAULT FALSE,
    byok_provider                         TEXT NOT NULL DEFAULT '',
    byok_base_url                         TEXT NOT NULL DEFAULT '',
    byok_model                            TEXT NOT NULL DEFAULT '',
    byok_allow_local_ollama               BOOLEAN NOT NULL DEFAULT FALSE,
    byok_allow_freeform_ollama            BOOLEAN NOT NULL DEFAULT FALSE,
    byok_allow_loopback_under_zero_egress BOOLEAN NOT NULL DEFAULT FALSE,
    updated_by                            TEXT NOT NULL DEFAULT '',
    updated_at                            TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_cloud_adv_privacy_tier CHECK (privacy_tier IN ('strict_ratio')),
    CONSTRAINT ck_cloud_adv_daily_cap CHECK (
        per_user_daily_credit_cap >= 0 AND per_user_daily_credit_cap <= 50000
    )
);

CREATE TABLE sys_cloud_advisor_jobs (
    job_token_hash   TEXT PRIMARY KEY,
    tenant_id        TEXT NOT NULL,
    owner_user_id    TEXT NOT NULL,
    cloud_job_id     TEXT NOT NULL,
    mode             TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'running',
    expires_at       TIMESTAMPTZ NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_cloud_adv_job_hash_len CHECK (char_length(job_token_hash) = 64),
    CONSTRAINT ck_cloud_adv_job_mode CHECK (mode IN ('standard', 'expert')),
    CONSTRAINT ck_cloud_adv_job_status CHECK (status IN ('running', 'ready', 'failed', 'expired'))
);

CREATE INDEX ix_cloud_adv_jobs_owner
    ON sys_cloud_advisor_jobs (tenant_id, owner_user_id, created_at DESC);

CREATE INDEX ix_cloud_adv_jobs_expires
    ON sys_cloud_advisor_jobs (expires_at);

CREATE TABLE sys_cloud_advisor_daily_usage (
    tenant_id      TEXT NOT NULL,
    user_id        TEXT NOT NULL,
    usage_date     DATE NOT NULL,
    credits_used   INTEGER NOT NULL DEFAULT 0,
    call_count     INTEGER NOT NULL DEFAULT 0,
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, user_id, usage_date),
    CONSTRAINT ck_cloud_adv_usage_nonneg CHECK (credits_used >= 0 AND call_count >= 0)
);

-- 强制全表 RLS（数据库层物理防跨租户/跨用户越权，且 smb_sales 零表权限）
ALTER TABLE sys_cloud_advisor_config ENABLE ROW LEVEL SECURITY;
ALTER TABLE sys_cloud_advisor_config FORCE ROW LEVEL SECURITY;

CREATE POLICY rls_cloud_adv_cfg_staff_select ON sys_cloud_advisor_config
    FOR SELECT TO smb_staff
    USING (tenant_id = current_setting('app.tenant_id', true));

CREATE POLICY rls_cloud_adv_cfg_boss_insert ON sys_cloud_advisor_config
    FOR INSERT TO smb_staff
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    );

CREATE POLICY rls_cloud_adv_cfg_boss_update ON sys_cloud_advisor_config
    FOR UPDATE TO smb_staff
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    )
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    );

ALTER TABLE sys_cloud_advisor_jobs ENABLE ROW LEVEL SECURITY;
ALTER TABLE sys_cloud_advisor_jobs FORCE ROW LEVEL SECURITY;

CREATE POLICY rls_cloud_adv_jobs_owner_all ON sys_cloud_advisor_jobs
    FOR ALL TO smb_staff
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND owner_user_id = current_setting('app.user_id', true)
    )
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND owner_user_id = current_setting('app.user_id', true)
    );

ALTER TABLE sys_cloud_advisor_daily_usage ENABLE ROW LEVEL SECURITY;
ALTER TABLE sys_cloud_advisor_daily_usage FORCE ROW LEVEL SECURITY;

CREATE POLICY rls_cloud_adv_usage_select ON sys_cloud_advisor_daily_usage
    FOR SELECT TO smb_staff
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND (
            user_id = current_setting('app.user_id', true)
            OR current_setting('app.role', true) IN ('boss', 'admin')
        )
    );

CREATE POLICY rls_cloud_adv_usage_write ON sys_cloud_advisor_daily_usage
    FOR INSERT TO smb_staff
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND user_id = current_setting('app.user_id', true)
    );

CREATE POLICY rls_cloud_adv_usage_update ON sys_cloud_advisor_daily_usage
    FOR UPDATE TO smb_staff
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND user_id = current_setting('app.user_id', true)
    )
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND user_id = current_setting('app.user_id', true)
    );

REVOKE ALL ON sys_cloud_advisor_config FROM PUBLIC, smb_app, smb_staff, smb_sales;
REVOKE ALL ON sys_cloud_advisor_jobs FROM PUBLIC, smb_app, smb_staff, smb_sales;
REVOKE ALL ON sys_cloud_advisor_daily_usage FROM PUBLIC, smb_app, smb_staff, smb_sales;

GRANT SELECT, INSERT, UPDATE ON sys_cloud_advisor_config TO smb_staff;
GRANT SELECT, INSERT, UPDATE, DELETE ON sys_cloud_advisor_jobs TO smb_staff;
GRANT SELECT, INSERT, UPDATE ON sys_cloud_advisor_daily_usage TO smb_staff;
"""

_DOWNGRADE_SQL = """
DROP TABLE IF EXISTS sys_cloud_advisor_daily_usage;
DROP TABLE IF EXISTS sys_cloud_advisor_jobs;
DROP TABLE IF EXISTS sys_cloud_advisor_config;
"""


def upgrade() -> None:
    op.execute(_UPGRADE_SQL)


def downgrade() -> None:
    op.execute(_DOWNGRADE_SQL)
