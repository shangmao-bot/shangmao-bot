"""阶段 4：自学习飞轮持久化表（快照/反馈/回测赛马/老板签认/一键回滚，全表 FORCE RLS）。"""

from __future__ import annotations

from alembic import op

revision = "0024_diag_flywheel"
down_revision = "0023_v21_sched"
branch_labels = None
depends_on = None

_UPGRADE_SQL = """
-- 1) 不可变诊断快照表（锁定诊断发生当日证据指纹与基线，杜绝未来信息泄露）
CREATE TABLE diag_snapshots (
    id                    BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id             TEXT NOT NULL,
    snapshot_id           TEXT NOT NULL CHECK (char_length(btrim(snapshot_id)) BETWEEN 3 AND 120),
    skill_id              TEXT NOT NULL CHECK (char_length(btrim(skill_id)) BETWEEN 3 AND 80),
    skill_version         TEXT NOT NULL CHECK (char_length(btrim(skill_version)) BETWEEN 1 AND 40),
    case_id               TEXT NOT NULL CHECK (char_length(btrim(case_id)) BETWEEN 1 AND 120),
    store_canonical_key   TEXT NOT NULL
        CHECK (char_length(btrim(store_canonical_key)) BETWEEN 1 AND 160),
    canonical_sku         TEXT NOT NULL DEFAULT 'PORTFOLIO-ALL',
    observation_date      DATE NOT NULL,
    fault_stage           TEXT NOT NULL,
    recommended_action    TEXT NOT NULL,
    judgment_status       TEXT NOT NULL,
    stage_vector_json     JSONB NOT NULL DEFAULT '{}'::jsonb,
    channel_pattern       TEXT NOT NULL DEFAULT 'b2b_wholesale_supply',
    evidence_fingerprint  CHAR(64) NOT NULL,
    data_authenticity     TEXT NOT NULL DEFAULT 'erp_plus_terminal_live',
    baseline_metrics_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_by            TEXT NOT NULL DEFAULT '',
    created_by_role       TEXT NOT NULL DEFAULT 'boss',
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, snapshot_id)
);

CREATE INDEX ix_diag_snapshots_tenant_skill_obs
    ON diag_snapshots (tenant_id, skill_id, observation_date DESC, id DESC);
CREATE INDEX ix_diag_snapshots_tenant_store
    ON diag_snapshots (tenant_id, store_canonical_key, observation_date DESC);

-- 2) 一线三态反馈与 T+7/14/30 客观实绩回填表
CREATE TABLE diag_feedbacks (
    id                   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id            TEXT NOT NULL,
    feedback_id          TEXT NOT NULL CHECK (char_length(btrim(feedback_id)) BETWEEN 3 AND 120),
    snapshot_id          TEXT NOT NULL,
    actor_id             TEXT NOT NULL CHECK (char_length(btrim(actor_id)) BETWEEN 1 AND 80),
    actor_role           TEXT NOT NULL CHECK (char_length(btrim(actor_role)) BETWEEN 1 AND 32),
    feedback_date        DATE NOT NULL,
    decision             TEXT NOT NULL CHECK (decision IN ('adopted', 'reclassified', 'dismissed')),
    actual_fault_stage   TEXT NOT NULL DEFAULT '',
    actual_reason        TEXT NOT NULL DEFAULT '',
    outcome_status       TEXT NOT NULL DEFAULT 'pending'
        CHECK (outcome_status IN ('pending', 'improved', 'no_change', 'false_positive')),
    outcome_date         DATE,
    outcome_horizon_days INTEGER
        CHECK (outcome_horizon_days IS NULL OR outcome_horizon_days IN (7, 14, 30)),
    outcome_evidence_ref TEXT NOT NULL DEFAULT '',
    outcome_auto_filled  BOOLEAN NOT NULL DEFAULT FALSE,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, feedback_id),
    FOREIGN KEY (tenant_id, snapshot_id)
        REFERENCES diag_snapshots(tenant_id, snapshot_id) ON DELETE CASCADE
);

CREATE INDEX ix_diag_feedbacks_tenant_snap
    ON diag_feedbacks (tenant_id, snapshot_id, feedback_date DESC);
CREATE INDEX ix_diag_feedbacks_tenant_outcome
    ON diag_feedbacks (tenant_id, outcome_status, feedback_date DESC);

-- 3) 严格时间切分历史回测赛马运行留痕表（仅管理/财务/运营可见）
CREATE TABLE diag_backtest_runs (
    id                    BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id             TEXT NOT NULL,
    run_id                TEXT NOT NULL CHECK (char_length(btrim(run_id)) BETWEEN 3 AND 120),
    skill_id              TEXT NOT NULL,
    baseline_version      TEXT NOT NULL,
    candidate_version     TEXT NOT NULL,
    cutoff_date           DATE NOT NULL,
    triggered_by          TEXT NOT NULL DEFAULT 'manual'
        CHECK (triggered_by IN ('manual', 'scheduler')),
    gate_status           TEXT NOT NULL
        CHECK (gate_status IN ('passed', 'failed', 'insufficient_data')),
    evaluated_count       INTEGER NOT NULL DEFAULT 0 CHECK (evaluated_count >= 0),
    metrics_json          JSONB NOT NULL DEFAULT '{}'::jsonb,
    candidate_params_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    data_authenticity     TEXT NOT NULL DEFAULT 'erp_plus_terminal_live',
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, run_id)
);

CREATE INDEX ix_diag_backtest_runs_tenant_skill_cutoff
    ON diag_backtest_runs (tenant_id, skill_id, cutoff_date DESC, id DESC);

-- 4) 老板每周进化签认提案表（数据库级 CHECK 锁死 auto_applied = FALSE，仅 boss/admin 可签认）
CREATE TABLE diag_learning_proposals (
    id                  BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id           TEXT NOT NULL,
    proposal_id         TEXT NOT NULL CHECK (char_length(btrim(proposal_id)) BETWEEN 3 AND 120),
    proposal_kind       TEXT NOT NULL
        CHECK (proposal_kind IN ('threshold_tuning', 'candidate_case_pack', 'new_tool_incubation')),
    skill_id            TEXT NOT NULL,
    source_version      TEXT NOT NULL,
    target_version      TEXT NOT NULL,
    title               TEXT NOT NULL CHECK (char_length(btrim(title)) BETWEEN 2 AND 160),
    plain_summary       TEXT NOT NULL,
    backtest_run_id     TEXT,
    payload_json        JSONB NOT NULL DEFAULT '{}'::jsonb,
    gate_results_json   JSONB NOT NULL DEFAULT '{}'::jsonb,
    status              TEXT NOT NULL DEFAULT 'pending_human_promotion'
        CHECK (status IN (
            'pending_human_promotion',
            'blocked_insufficient_data',
            'promoted_with_rollback_anchor',
            'rejected',
            'rolled_back'
        )),
    auto_applied        BOOLEAN NOT NULL DEFAULT FALSE CHECK (auto_applied = FALSE),
    approved_by         TEXT,
    approved_at         TIMESTAMPTZ,
    decision_note       TEXT NOT NULL DEFAULT '',
    rollback_to_version TEXT,
    rolled_back_by      TEXT,
    rolled_back_at      TIMESTAMPTZ,
    kb_exported_at      TIMESTAMPTZ,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, proposal_id)
);

CREATE INDEX ix_diag_learning_proposals_tenant_status
    ON diag_learning_proposals (tenant_id, status, created_at DESC, id DESC);

-- 5) 已签认生效策略版本与一键回滚锚点表（每租户每技能至多 1 个 active 版本）
CREATE TABLE diag_skill_policy_versions (
    id                        BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id                 TEXT NOT NULL,
    skill_id                  TEXT NOT NULL,
    version                   TEXT NOT NULL,
    is_active                 BOOLEAN NOT NULL DEFAULT FALSE,
    params_json               JSONB NOT NULL DEFAULT '{}'::jsonb,
    promoted_from_proposal_id TEXT,
    rollback_to_version       TEXT,
    approved_by               TEXT NOT NULL,
    approved_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    deactivated_at            TIMESTAMPTZ,
    UNIQUE (tenant_id, skill_id, version)
);

CREATE UNIQUE INDEX uq_diag_skill_policy_one_active
    ON diag_skill_policy_versions (tenant_id, skill_id)
    WHERE is_active = TRUE;

-- ============ 全表 ENABLE + FORCE ROW LEVEL SECURITY（零 USING(true)，按角色拆分） ============

-- diag_snapshots
ALTER TABLE diag_snapshots ENABLE ROW LEVEL SECURITY;
ALTER TABLE diag_snapshots FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_diag_snapshots_staff ON diag_snapshots
    FOR ALL TO smb_staff
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'finance', 'ops', 'scm', 'admin')
    )
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'finance', 'ops', 'scm', 'admin')
    );
CREATE POLICY rls_diag_snapshots_sales ON diag_snapshots
    FOR ALL TO smb_sales
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) = 'sales'
        AND created_by = current_setting('app.user_id', true)
        AND skill_id NOT IN ('sales_org_incentive_supply_diag', 'credit_fueled_growth_or_stuffing')
    )
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) = 'sales'
        AND created_by = current_setting('app.user_id', true)
        AND skill_id NOT IN ('sales_org_incentive_supply_diag', 'credit_fueled_growth_or_stuffing')
    );

-- diag_feedbacks
ALTER TABLE diag_feedbacks ENABLE ROW LEVEL SECURITY;
ALTER TABLE diag_feedbacks FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_diag_feedbacks_staff ON diag_feedbacks
    FOR ALL TO smb_staff
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'finance', 'ops', 'scm', 'admin')
    )
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'finance', 'ops', 'scm', 'admin')
    );
CREATE POLICY rls_diag_feedbacks_sales ON diag_feedbacks
    FOR ALL TO smb_sales
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) = 'sales'
        AND actor_id = current_setting('app.user_id', true)
    )
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) = 'sales'
        AND actor_id = current_setting('app.user_id', true)
    );

-- diag_backtest_runs（仅管理/财务/运营可见）
ALTER TABLE diag_backtest_runs ENABLE ROW LEVEL SECURITY;
ALTER TABLE diag_backtest_runs FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_diag_backtest_runs_staff ON diag_backtest_runs
    FOR ALL TO smb_staff
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'finance', 'ops', 'admin')
    )
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'finance', 'ops', 'admin')
    );

-- diag_learning_proposals（读/建限 boss/admin/finance/ops；审批更新仅限 boss/admin）
ALTER TABLE diag_learning_proposals ENABLE ROW LEVEL SECURITY;
ALTER TABLE diag_learning_proposals FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_diag_proposals_select_staff ON diag_learning_proposals
    FOR SELECT TO smb_staff
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'finance', 'ops', 'admin')
    );
CREATE POLICY rls_diag_proposals_insert_staff ON diag_learning_proposals
    FOR INSERT TO smb_staff
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'finance', 'ops', 'admin')
    );
CREATE POLICY rls_diag_proposals_update_boss ON diag_learning_proposals
    FOR UPDATE TO smb_staff
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    )
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    );

-- diag_skill_policy_versions（读对本租户脱敏参数开放；写/回滚仅限 boss/admin）
ALTER TABLE diag_skill_policy_versions ENABLE ROW LEVEL SECURITY;
ALTER TABLE diag_skill_policy_versions FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_diag_policy_select_staff ON diag_skill_policy_versions
    FOR SELECT TO smb_staff
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'finance', 'ops', 'scm', 'admin')
    );
CREATE POLICY rls_diag_policy_write_boss ON diag_skill_policy_versions
    FOR ALL TO smb_staff
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    )
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    );
CREATE POLICY rls_diag_policy_select_sales ON diag_skill_policy_versions
    FOR SELECT TO smb_sales
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) = 'sales'
        AND skill_id NOT IN ('sales_org_incentive_supply_diag', 'credit_fueled_growth_or_stuffing')
    );

-- ============ 最小化库级授权 ============
GRANT SELECT, INSERT ON diag_snapshots TO smb_staff, smb_sales;
GRANT USAGE, SELECT ON SEQUENCE diag_snapshots_id_seq TO smb_staff, smb_sales;

GRANT SELECT, INSERT, UPDATE ON diag_feedbacks TO smb_staff;
GRANT SELECT, INSERT ON diag_feedbacks TO smb_sales;
GRANT USAGE, SELECT ON SEQUENCE diag_feedbacks_id_seq TO smb_staff, smb_sales;

GRANT SELECT, INSERT ON diag_backtest_runs TO smb_staff;
GRANT USAGE, SELECT ON SEQUENCE diag_backtest_runs_id_seq TO smb_staff;

GRANT SELECT, INSERT, UPDATE ON diag_learning_proposals TO smb_staff;
GRANT USAGE, SELECT ON SEQUENCE diag_learning_proposals_id_seq TO smb_staff;

GRANT SELECT, INSERT, UPDATE ON diag_skill_policy_versions TO smb_staff;
GRANT SELECT ON diag_skill_policy_versions TO smb_sales;
GRANT USAGE, SELECT ON SEQUENCE diag_skill_policy_versions_id_seq TO smb_staff;

-- ============ 调度器安全活跃租户发现函数（SECURITY DEFINER + 固定 search_path） ============
CREATE OR REPLACE FUNCTION fn_scheduler_list_flywheel_tenants()
RETURNS TABLE(tenant_id TEXT)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
    SELECT DISTINCT u.tenant_id
    FROM sys_users u
    WHERE u.is_active = TRUE
      AND u.role IN ('boss', 'admin')
      AND u.tenant_id <> 'demo'
      AND (
          EXISTS (SELECT 1 FROM diag_snapshots s WHERE s.tenant_id = u.tenant_id)
          OR EXISTS (SELECT 1 FROM std_sales_orders o WHERE o.tenant_id = u.tenant_id)
      )
    ORDER BY u.tenant_id;
$$;

REVOKE ALL ON FUNCTION fn_scheduler_list_flywheel_tenants() FROM PUBLIC, smb_sales;
GRANT EXECUTE ON FUNCTION fn_scheduler_list_flywheel_tenants() TO smb_app, smb_staff;
"""

_DOWNGRADE_SQL = """
DROP FUNCTION IF EXISTS fn_scheduler_list_flywheel_tenants();
DROP TABLE IF EXISTS diag_skill_policy_versions;
DROP TABLE IF EXISTS diag_learning_proposals;
DROP TABLE IF EXISTS diag_backtest_runs;
DROP TABLE IF EXISTS diag_feedbacks;
DROP TABLE IF EXISTS diag_snapshots;
"""


def upgrade() -> None:
    op.execute(_UPGRADE_SQL)


def downgrade() -> None:
    op.execute(_DOWNGRADE_SQL)
