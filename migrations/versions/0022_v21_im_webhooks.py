"""V21-WO-11 企微 / 飞书 / 钉钉群机器人早晚报定时推送表与送达审计日志（全表 FORCE RLS）。"""

from __future__ import annotations

from alembic import op

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None

_UPGRADE_SQL = """
-- 1) 群机器人早晚报订阅配置表（零公网门槛：纯出站 HTTPS Webhook）
CREATE TABLE im_webhook_subscriptions (
    subscription_id  BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id        TEXT NOT NULL,
    name             TEXT NOT NULL CHECK (char_length(btrim(name)) BETWEEN 1 AND 80),
    channel          TEXT NOT NULL
        CHECK (channel IN ('wecom_webhook', 'feishu_webhook', 'dingtalk_webhook')),
    webhook_url      TEXT NOT NULL CHECK (webhook_url LIKE 'https://%'),
    sign_secret      TEXT NOT NULL DEFAULT '',
    audience_level   TEXT NOT NULL
        CHECK (audience_level IN ('executive', 'sales_team')),
    schedule_kind    TEXT NOT NULL DEFAULT 'both'
        CHECK (schedule_kind IN ('morning', 'evening', 'both', 'manual')),
    morning_time     TEXT NOT NULL DEFAULT '08:30'
        CHECK (morning_time ~ '^([01][0-9]|2[0-3]):[0-5][0-9]$'),
    evening_time     TEXT NOT NULL DEFAULT '20:30'
        CHECK (evening_time ~ '^([01][0-9]|2[0-3]):[0-5][0-9]$'),
    cockpit_base_url TEXT NOT NULL DEFAULT '',
    is_enabled       BOOLEAN NOT NULL DEFAULT TRUE,
    created_by       TEXT NOT NULL DEFAULT '',
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX ix_im_webhook_subs_tenant_enabled
    ON im_webhook_subscriptions (tenant_id, is_enabled, subscription_id);

-- 2) 群机器人推送送达与拦截审计日志（重试次数、HTTP 状态、敏感字段/SSRF 拦截留痕）
CREATE TABLE im_webhook_delivery_logs (
    delivery_id     BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id       TEXT NOT NULL,
    subscription_id BIGINT NOT NULL
        REFERENCES im_webhook_subscriptions(subscription_id) ON DELETE CASCADE,
    channel         TEXT NOT NULL,
    audience_level  TEXT NOT NULL,
    report_kind     TEXT NOT NULL CHECK (report_kind IN ('morning', 'evening', 'test')),
    report_date     DATE NOT NULL,
    status          TEXT NOT NULL
        CHECK (status IN ('sent', 'failed', 'blocked_sensitive', 'blocked_ssrf')),
    attempts        INTEGER NOT NULL DEFAULT 1 CHECK (attempts >= 0),
    http_status     INTEGER,
    error_message   TEXT NOT NULL DEFAULT '',
    payload_sha256  CHAR(64) NOT NULL DEFAULT '',
    triggered_by    TEXT NOT NULL DEFAULT 'scheduler',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX ix_im_webhook_logs_tenant_created
    ON im_webhook_delivery_logs (tenant_id, created_at DESC, delivery_id DESC);

-- ============ 全表 ENABLE + FORCE ROW LEVEL SECURITY（仅本租户 boss/admin 可管理） ============
ALTER TABLE im_webhook_subscriptions ENABLE ROW LEVEL SECURITY;
ALTER TABLE im_webhook_subscriptions FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_im_webhook_subs_admin ON im_webhook_subscriptions
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    )
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    );

ALTER TABLE im_webhook_delivery_logs ENABLE ROW LEVEL SECURITY;
ALTER TABLE im_webhook_delivery_logs FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_im_webhook_logs_admin ON im_webhook_delivery_logs
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    )
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    );

-- ============ 最小化库级授权（smb_sales 零访问权限） ============
GRANT SELECT, INSERT, UPDATE, DELETE ON im_webhook_subscriptions TO smb_staff;
GRANT SELECT, INSERT ON im_webhook_delivery_logs TO smb_staff;
GRANT USAGE, SELECT ON SEQUENCE im_webhook_subscriptions_subscription_id_seq TO smb_staff;
GRANT USAGE, SELECT ON SEQUENCE im_webhook_delivery_logs_delivery_id_seq TO smb_staff;
"""

_DOWNGRADE_SQL = """
DROP TABLE IF EXISTS im_webhook_delivery_logs;
DROP TABLE IF EXISTS im_webhook_subscriptions;
"""


def upgrade() -> None:
    op.execute(_UPGRADE_SQL)


def downgrade() -> None:
    op.execute(_DOWNGRADE_SQL)
