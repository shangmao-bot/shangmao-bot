"""0004 finance_and_telemetry：净额台账、口径变更通知、无感观测、FDE工时、IM幂等。

- fin_fee_ledger：五金额字段净额台账（应收/实收/确认补偿/实际垫付/已冲减成本），
  毛利二 = 毛利一 + 确认补偿 − 实际垫付，已冲减成本的返利不得重复计入；
- fin_caliber_notifications：口径变更双向确认流（财务发起 -> 运营确认）；
- telemetry_events：后台静默观测（4 周留存），绝不骚扰用户；
- fde_effort_logs：建档工时 + 周维护工时；
- im_message_dedup：企微回调幂等防重。

Revision ID: 0003 -> 0004
"""

from __future__ import annotations

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

_DDL = """
CREATE TABLE fin_fee_ledger (
    entry_id            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id           TEXT NOT NULL,
    period              TEXT NOT NULL,               -- 如 2026-11
    counterparty        TEXT NOT NULL,               -- 厂家/客户/平台
    item_name           TEXT NOT NULL,               -- 费用事项
    receivable_cents    BIGINT NOT NULL DEFAULT 0,   -- 应收（政策口径）
    received_cents      BIGINT NOT NULL DEFAULT 0,   -- 实收
    confirmed_comp_cents BIGINT NOT NULL DEFAULT 0,  -- 确认补偿（双方已确认）
    advanced_cents      BIGINT NOT NULL DEFAULT 0,   -- 实际垫付
    cost_offset_cents   BIGINT NOT NULL DEFAULT 0,   -- 已冲减成本（防重复计入毛利二）
    due_date            DATE,
    owner_dept          TEXT,
    evidence_status     TEXT NOT NULL DEFAULT 'pending'
        CHECK (evidence_status IN ('pending','complete','expired')),
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, period, counterparty, item_name)
);
CREATE INDEX ix_fin_ledger_due ON fin_fee_ledger(tenant_id, due_date);

CREATE TABLE fin_caliber_notifications (
    notification_id  BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id        TEXT NOT NULL,
    caliber_key      TEXT NOT NULL,
    old_definition   TEXT NOT NULL,
    new_definition   TEXT NOT NULL,
    proposed_by      TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'pending_confirm'
        CHECK (status IN ('pending_confirm','confirmed','rejected')),
    confirmed_by     TEXT,
    confirmed_at     TIMESTAMPTZ,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE telemetry_events (
    event_id     BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id    TEXT NOT NULL,
    event_type   TEXT NOT NULL,
    actor_user_id TEXT,
    payload      JSONB NOT NULL DEFAULT '{}'::jsonb,
    occurred_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_telemetry_retention ON telemetry_events(tenant_id, occurred_at);

CREATE TABLE fde_effort_logs (
    log_id       BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id    TEXT NOT NULL,
    work_date    DATE NOT NULL,
    kind         TEXT NOT NULL CHECK (kind IN ('onboarding','weekly_maintenance','incident')),
    minutes      INTEGER NOT NULL CHECK (minutes >= 0),
    note         TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, work_date, kind)
);

CREATE TABLE im_message_dedup (
    dedup_id     BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id    TEXT NOT NULL,
    channel      TEXT NOT NULL,
    msg_id       TEXT NOT NULL,
    received_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, channel, msg_id)
);

-- ============ RLS ============
ALTER TABLE fin_fee_ledger ENABLE ROW LEVEL SECURITY;
ALTER TABLE fin_fee_ledger FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_fin_ledger_tenant ON fin_fee_ledger
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

ALTER TABLE fin_caliber_notifications ENABLE ROW LEVEL SECURITY;
ALTER TABLE fin_caliber_notifications FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_caliber_tenant ON fin_caliber_notifications
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

ALTER TABLE telemetry_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE telemetry_events FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_telemetry_tenant ON telemetry_events
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

ALTER TABLE fde_effort_logs ENABLE ROW LEVEL SECURITY;
ALTER TABLE fde_effort_logs FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_fde_tenant ON fde_effort_logs
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

ALTER TABLE im_message_dedup ENABLE ROW LEVEL SECURITY;
ALTER TABLE im_message_dedup FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_im_dedup_tenant ON im_message_dedup
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

-- 台账/口径/观测/工时/幂等只给职员组；业务员不需要
GRANT SELECT, INSERT, UPDATE, DELETE ON fin_fee_ledger TO smb_staff;
GRANT SELECT, INSERT, UPDATE, DELETE ON fin_caliber_notifications TO smb_staff;
GRANT SELECT, INSERT, UPDATE, DELETE ON telemetry_events TO smb_staff;
GRANT SELECT, INSERT, UPDATE, DELETE ON fde_effort_logs TO smb_staff;
GRANT SELECT, INSERT, UPDATE, DELETE ON im_message_dedup TO smb_staff;
GRANT USAGE, SELECT ON SEQUENCE fin_fee_ledger_entry_id_seq TO smb_staff;
GRANT USAGE, SELECT ON SEQUENCE fin_caliber_notifications_notification_id_seq TO smb_staff;
GRANT USAGE, SELECT ON SEQUENCE telemetry_events_event_id_seq TO smb_staff;
GRANT USAGE, SELECT ON SEQUENCE fde_effort_logs_log_id_seq TO smb_staff;
GRANT USAGE, SELECT ON SEQUENCE im_message_dedup_dedup_id_seq TO smb_staff;
"""


def upgrade() -> None:
    op.execute(_DDL)


def downgrade() -> None:
    for t in [
        "im_message_dedup", "fde_effort_logs", "telemetry_events",
        "fin_caliber_notifications", "fin_fee_ledger",
    ]:
        op.execute(f"DROP TABLE IF EXISTS {t} CASCADE")
