"""0033 新增协同模块「目标与毛利（target-profit）」数据表、版本守卫触发器与 FORCE RLS。

严格遵循 Claude 红队终审 PASS v2.3 规范：
1. 兼容扩展 `fin_fee_ledger`（brand_key / claimed_cents / claim_submitted_at），保持单一费用真源；
2. 新增 3 张业务表：`tgt_brand_plans`、`tgt_rep_goals`、`tgt_brand_decisions`；
3. 全表先 `REVOKE ALL` 清除 `10_roles.sql` 默认授权，再按最小权限显式 `GRANT`（版本表仅列级
   `UPDATE (is_active, superseded_at)`，拍板表零 `UPDATE`/零 `DELETE`，`smb_sales` 仅可见本人
   `tgt_rep_goals`，其余两表零权限）；
4. 全表 `ENABLE + FORCE ROW LEVEL SECURITY`，策略按角色与命令拆开并显式绑定 `current_user`；
5. 全表挂载 `ENABLE ALWAYS` `BEFORE INSERT` / `BEFORE UPDATE` 不可变与防回填守卫触发器
   （`SET search_path = pg_catalog, public, pg_temp`，表名带 `public.` 前缀）。
"""

from __future__ import annotations

from alembic import op

revision = "0033_target_profit_module"
down_revision = "0032_cloud_advisor_and_byok"
branch_labels = None
depends_on = None

_UPGRADE_SQL = """
-- 1. 兼容扩展既有费用台账 fin_fee_ledger（仅新增可空列与局部索引）
ALTER TABLE public.fin_fee_ledger
    ADD COLUMN IF NOT EXISTS brand_key TEXT NULL,
    ADD COLUMN IF NOT EXISTS claimed_cents BIGINT NULL,
    ADD COLUMN IF NOT EXISTS claim_submitted_at DATE NULL;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'ck_fin_fee_ledger_brand_key_fmt'
          AND conrelid = 'public.fin_fee_ledger'::regclass
    ) THEN
        ALTER TABLE public.fin_fee_ledger
            ADD CONSTRAINT ck_fin_fee_ledger_brand_key_fmt
            CHECK (brand_key IS NULL OR brand_key ~ '^(ont|tag|cat):[^[:space:]].*$');
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'ck_fin_fee_ledger_claimed_nonneg'
          AND conrelid = 'public.fin_fee_ledger'::regclass
    ) THEN
        ALTER TABLE public.fin_fee_ledger
            ADD CONSTRAINT ck_fin_fee_ledger_claimed_nonneg
            CHECK (claimed_cents IS NULL OR claimed_cents >= 0);
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS ix_fin_fee_ledger_tenant_brand_period
    ON public.fin_fee_ledger (tenant_id, period, brand_key)
    WHERE brand_key IS NOT NULL;

-- 2. 重点品牌目标与毛利标准版本表 tgt_brand_plans
CREATE TABLE public.tgt_brand_plans (
    plan_id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id           TEXT NOT NULL,
    period              TEXT NOT NULL,
    brand_key           TEXT NOT NULL,
    brand_display       TEXT NOT NULL,
    version_no          INTEGER NOT NULL DEFAULT 1,
    is_active           BOOLEAN NOT NULL DEFAULT TRUE,
    target_basis        TEXT NULL,
    target_amount_cents BIGINT NULL,
    std_front_gm_bps    INTEGER NULL,
    std_source          TEXT NOT NULL,
    owner_name          TEXT NOT NULL DEFAULT '',
    fee_counterparty    TEXT NULL,
    note                TEXT NOT NULL DEFAULT '',
    confirmed_by        TEXT NOT NULL,
    confirmed_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    superseded_at       TIMESTAMPTZ NULL,
    CONSTRAINT ck_tgt_bp_period_fmt CHECK (period ~ '^\\d{4}-(0[1-9]|1[0-2])$'),
    CONSTRAINT ck_tgt_bp_brand_key_fmt CHECK (brand_key ~ '^(ont|tag|cat):[^[:space:]].*$'),
    CONSTRAINT ck_tgt_bp_brand_display_nonempty CHECK (btrim(brand_display) <> ''),
    CONSTRAINT ck_tgt_bp_version_pos CHECK (version_no >= 1),
    CONSTRAINT ck_tgt_bp_target_basis CHECK (
        target_basis IS NULL OR target_basis IN ('net_sales', 'confirmed_purchase')
    ),
    CONSTRAINT ck_tgt_bp_target_amount_pos CHECK (
        target_amount_cents IS NULL OR target_amount_cents > 0
    ),
    CONSTRAINT ck_tgt_bp_std_gm_range CHECK (
        std_front_gm_bps IS NULL OR (std_front_gm_bps >= -5000 AND std_front_gm_bps <= 9500)
    ),
    CONSTRAINT ck_tgt_bp_std_source CHECK (
        std_source IN ('boss_confirmed', 'written_contract')
    ),
    CONSTRAINT ck_tgt_bp_at_least_one_metric CHECK (
        target_amount_cents IS NOT NULL OR std_front_gm_bps IS NOT NULL
    ),
    CONSTRAINT ck_tgt_bp_basis_matches_amount CHECK (
        (target_amount_cents IS NULL) = (target_basis IS NULL)
    ),
    CONSTRAINT ck_tgt_bp_active_superseded_pair CHECK (
        (is_active = TRUE AND superseded_at IS NULL)
        OR (is_active = FALSE AND superseded_at IS NOT NULL)
    ),
    CONSTRAINT uq_tgt_brand_plans_ver UNIQUE (tenant_id, period, brand_key, version_no)
);

CREATE UNIQUE INDEX uq_tgt_brand_plans_active
    ON public.tgt_brand_plans (tenant_id, period, brand_key)
    WHERE is_active = TRUE;

CREATE INDEX ix_tgt_brand_plans_tenant_period
    ON public.tgt_brand_plans (tenant_id, period, is_active);

CREATE OR REPLACE FUNCTION public.fn_tgt_brand_plans_before_insert()
RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_next_ver INTEGER;
BEGIN
    IF NEW.is_active IS DISTINCT FROM TRUE OR NEW.superseded_at IS NOT NULL THEN
        RAISE EXCEPTION 'tgt_brand_plans new row must start active without superseded_at';
    END IF;

    SELECT COALESCE(MAX(p.version_no), 0) + 1
      INTO v_next_ver
      FROM public.tgt_brand_plans p
     WHERE p.tenant_id = NEW.tenant_id
       AND p.period = NEW.period
       AND p.brand_key = NEW.brand_key;

    IF NEW.version_no IS DISTINCT FROM v_next_ver THEN
        RAISE EXCEPTION 'tgt_brand_plans version_no must be %, got %', v_next_ver, NEW.version_no;
    END IF;

    NEW.confirmed_at := now();
    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_tgt_brand_plans_before_insert
    BEFORE INSERT ON public.tgt_brand_plans
    FOR EACH ROW
    EXECUTE FUNCTION public.fn_tgt_brand_plans_before_insert();
ALTER TABLE public.tgt_brand_plans ENABLE ALWAYS TRIGGER trg_tgt_brand_plans_before_insert;

CREATE OR REPLACE FUNCTION public.fn_tgt_brand_plans_before_update()
RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF OLD.is_active IS DISTINCT FROM TRUE OR NEW.is_active IS DISTINCT FROM FALSE THEN
        RAISE EXCEPTION
            'tgt_brand_plans only allows retiring an active row (is_active TRUE -> FALSE)';
    END IF;

    IF NEW.plan_id IS DISTINCT FROM OLD.plan_id
       OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
       OR NEW.period IS DISTINCT FROM OLD.period
       OR NEW.brand_key IS DISTINCT FROM OLD.brand_key
       OR NEW.brand_display IS DISTINCT FROM OLD.brand_display
       OR NEW.version_no IS DISTINCT FROM OLD.version_no
       OR NEW.target_basis IS DISTINCT FROM OLD.target_basis
       OR NEW.target_amount_cents IS DISTINCT FROM OLD.target_amount_cents
       OR NEW.std_front_gm_bps IS DISTINCT FROM OLD.std_front_gm_bps
       OR NEW.std_source IS DISTINCT FROM OLD.std_source
       OR NEW.owner_name IS DISTINCT FROM OLD.owner_name
       OR NEW.fee_counterparty IS DISTINCT FROM OLD.fee_counterparty
       OR NEW.note IS DISTINCT FROM OLD.note
       OR NEW.confirmed_by IS DISTINCT FROM OLD.confirmed_by
       OR NEW.confirmed_at IS DISTINCT FROM OLD.confirmed_at THEN
        RAISE EXCEPTION
            'tgt_brand_plans business columns are immutable; insert a new version instead';
    END IF;

    NEW.superseded_at := now();
    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_tgt_brand_plans_before_update
    BEFORE UPDATE ON public.tgt_brand_plans
    FOR EACH ROW
    EXECUTE FUNCTION public.fn_tgt_brand_plans_before_update();
ALTER TABLE public.tgt_brand_plans ENABLE ALWAYS TRIGGER trg_tgt_brand_plans_before_update;

-- 3. 个人净销与铺货目标版本表 tgt_rep_goals（严禁采购与毛利列，未拆余额实时算不落行）
CREATE TABLE public.tgt_rep_goals (
    goal_id                BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id              TEXT NOT NULL,
    period                 TEXT NOT NULL,
    rep_user_id            TEXT NOT NULL,
    brand_key              TEXT NOT NULL DEFAULT '__ALL__',
    version_no             INTEGER NOT NULL DEFAULT 1,
    is_active              BOOLEAN NOT NULL DEFAULT TRUE,
    net_sales_target_cents BIGINT NULL,
    target_dist_stores     INTEGER NULL,
    confirmed_by           TEXT NOT NULL,
    confirmed_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    superseded_at          TIMESTAMPTZ NULL,
    CONSTRAINT ck_tgt_rg_period_fmt CHECK (period ~ '^\\d{4}-(0[1-9]|1[0-2])$'),
    CONSTRAINT ck_tgt_rg_rep_nonempty CHECK (btrim(rep_user_id) <> ''),
    CONSTRAINT ck_tgt_rg_brand_key_fmt CHECK (
        brand_key = '__ALL__' OR brand_key ~ '^(ont|tag|cat):[^[:space:]].*$'
    ),
    CONSTRAINT ck_tgt_rg_version_pos CHECK (version_no >= 1),
    CONSTRAINT ck_tgt_rg_net_sales_pos CHECK (
        net_sales_target_cents IS NULL OR net_sales_target_cents > 0
    ),
    CONSTRAINT ck_tgt_rg_dist_stores_pos CHECK (
        target_dist_stores IS NULL OR target_dist_stores > 0
    ),
    CONSTRAINT ck_tgt_rg_at_least_one CHECK (
        net_sales_target_cents IS NOT NULL OR target_dist_stores IS NOT NULL
    ),
    CONSTRAINT ck_tgt_rg_active_superseded_pair CHECK (
        (is_active = TRUE AND superseded_at IS NULL)
        OR (is_active = FALSE AND superseded_at IS NOT NULL)
    ),
    CONSTRAINT uq_tgt_rep_goals_ver UNIQUE (tenant_id, period, rep_user_id, brand_key, version_no)
);

CREATE UNIQUE INDEX uq_tgt_rep_goals_active
    ON public.tgt_rep_goals (tenant_id, period, rep_user_id, brand_key)
    WHERE is_active = TRUE;

CREATE INDEX ix_tgt_rep_goals_tenant_period_rep
    ON public.tgt_rep_goals (tenant_id, period, rep_user_id, is_active);

CREATE OR REPLACE FUNCTION public.fn_tgt_rep_goals_before_insert()
RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_next_ver INTEGER;
BEGIN
    IF NEW.is_active IS DISTINCT FROM TRUE OR NEW.superseded_at IS NOT NULL THEN
        RAISE EXCEPTION 'tgt_rep_goals new row must start active without superseded_at';
    END IF;

    SELECT COALESCE(MAX(g.version_no), 0) + 1
      INTO v_next_ver
      FROM public.tgt_rep_goals g
     WHERE g.tenant_id = NEW.tenant_id
       AND g.period = NEW.period
       AND g.rep_user_id = NEW.rep_user_id
       AND g.brand_key = NEW.brand_key;

    IF NEW.version_no IS DISTINCT FROM v_next_ver THEN
        RAISE EXCEPTION 'tgt_rep_goals version_no must be %, got %', v_next_ver, NEW.version_no;
    END IF;

    NEW.confirmed_at := now();
    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_tgt_rep_goals_before_insert
    BEFORE INSERT ON public.tgt_rep_goals
    FOR EACH ROW
    EXECUTE FUNCTION public.fn_tgt_rep_goals_before_insert();
ALTER TABLE public.tgt_rep_goals ENABLE ALWAYS TRIGGER trg_tgt_rep_goals_before_insert;

CREATE OR REPLACE FUNCTION public.fn_tgt_rep_goals_before_update()
RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF OLD.is_active IS DISTINCT FROM TRUE OR NEW.is_active IS DISTINCT FROM FALSE THEN
        RAISE EXCEPTION
            'tgt_rep_goals only allows retiring an active row (is_active TRUE -> FALSE)';
    END IF;

    IF NEW.goal_id IS DISTINCT FROM OLD.goal_id
       OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
       OR NEW.period IS DISTINCT FROM OLD.period
       OR NEW.rep_user_id IS DISTINCT FROM OLD.rep_user_id
       OR NEW.brand_key IS DISTINCT FROM OLD.brand_key
       OR NEW.version_no IS DISTINCT FROM OLD.version_no
       OR NEW.net_sales_target_cents IS DISTINCT FROM OLD.net_sales_target_cents
       OR NEW.target_dist_stores IS DISTINCT FROM OLD.target_dist_stores
       OR NEW.confirmed_by IS DISTINCT FROM OLD.confirmed_by
       OR NEW.confirmed_at IS DISTINCT FROM OLD.confirmed_at THEN
        RAISE EXCEPTION
            'tgt_rep_goals business columns are immutable; insert a new version instead';
    END IF;

    NEW.superseded_at := now();
    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_tgt_rep_goals_before_update
    BEFORE UPDATE ON public.tgt_rep_goals
    FOR EACH ROW
    EXECUTE FUNCTION public.fn_tgt_rep_goals_before_update();
ALTER TABLE public.tgt_rep_goals ENABLE ALWAYS TRIGGER trg_tgt_rep_goals_before_update;

-- 4. 老板拍板只追加审计表 tgt_brand_decisions（严禁 UPDATE / DELETE）
CREATE TABLE public.tgt_brand_decisions (
    decision_id   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id     TEXT NOT NULL,
    period        TEXT NOT NULL,
    brand_key     TEXT NOT NULL,
    decision      TEXT NOT NULL,
    reason        TEXT NOT NULL DEFAULT '',
    snapshot_json JSONB NOT NULL,
    decided_by    TEXT NOT NULL,
    decided_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_tgt_bd_period_fmt CHECK (period ~ '^\\d{4}-(0[1-9]|1[0-2])$'),
    CONSTRAINT ck_tgt_bd_brand_key_fmt CHECK (brand_key ~ '^(ont|tag|cat):[^[:space:]].*$'),
    CONSTRAINT ck_tgt_bd_decision_val CHECK (decision IN ('push', 'hold', 'drop'))
);

CREATE INDEX ix_tgt_brand_decisions_lookup
    ON public.tgt_brand_decisions (tenant_id, period, brand_key, decided_at DESC, decision_id DESC);

CREATE OR REPLACE FUNCTION public.fn_tgt_brand_decisions_before_insert()
RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    NEW.decided_at := now();
    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_tgt_brand_decisions_before_insert
    BEFORE INSERT ON public.tgt_brand_decisions
    FOR EACH ROW
    EXECUTE FUNCTION public.fn_tgt_brand_decisions_before_insert();
ALTER TABLE public.tgt_brand_decisions ENABLE ALWAYS TRIGGER trg_tgt_brand_decisions_before_insert;

-- 5. 全表 ENABLE + FORCE ROW LEVEL SECURITY 与角色分拆策略
ALTER TABLE public.tgt_brand_plans ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.tgt_brand_plans FORCE ROW LEVEL SECURITY;

CREATE POLICY rls_tgt_brand_plans_staff_select ON public.tgt_brand_plans
    FOR SELECT TO smb_staff
    USING (
        current_user = 'smb_staff'
        AND tenant_id = current_setting('app.tenant_id', true)
    );

CREATE POLICY rls_tgt_brand_plans_fin_insert ON public.tgt_brand_plans
    FOR INSERT TO smb_staff
    WITH CHECK (
        current_user = 'smb_staff'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin', 'finance')
        AND confirmed_by = current_setting('app.user_id', true)
    );

CREATE POLICY rls_tgt_brand_plans_fin_update ON public.tgt_brand_plans
    FOR UPDATE TO smb_staff
    USING (
        current_user = 'smb_staff'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin', 'finance')
    )
    WITH CHECK (
        current_user = 'smb_staff'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin', 'finance')
    );

ALTER TABLE public.tgt_rep_goals ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.tgt_rep_goals FORCE ROW LEVEL SECURITY;

CREATE POLICY rls_tgt_rep_goals_staff_select ON public.tgt_rep_goals
    FOR SELECT TO smb_staff
    USING (
        current_user = 'smb_staff'
        AND tenant_id = current_setting('app.tenant_id', true)
    );

CREATE POLICY rls_tgt_rep_goals_staff_insert ON public.tgt_rep_goals
    FOR INSERT TO smb_staff
    WITH CHECK (
        current_user = 'smb_staff'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin', 'ops')
        AND confirmed_by = current_setting('app.user_id', true)
    );

CREATE POLICY rls_tgt_rep_goals_staff_update ON public.tgt_rep_goals
    FOR UPDATE TO smb_staff
    USING (
        current_user = 'smb_staff'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin', 'ops')
    )
    WITH CHECK (
        current_user = 'smb_staff'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin', 'ops')
    );

CREATE POLICY rls_tgt_rep_goals_sales_select ON public.tgt_rep_goals
    FOR SELECT TO smb_sales
    USING (
        current_user = 'smb_sales'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND rep_user_id = current_setting('app.user_id', true)
    );

ALTER TABLE public.tgt_brand_decisions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.tgt_brand_decisions FORCE ROW LEVEL SECURITY;

CREATE POLICY rls_tgt_brand_decisions_staff_select ON public.tgt_brand_decisions
    FOR SELECT TO smb_staff
    USING (
        current_user = 'smb_staff'
        AND tenant_id = current_setting('app.tenant_id', true)
    );

CREATE POLICY rls_tgt_brand_decisions_boss_insert ON public.tgt_brand_decisions
    FOR INSERT TO smb_staff
    WITH CHECK (
        current_user = 'smb_staff'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
        AND decided_by = current_setting('app.user_id', true)
    );

-- 6. 严格先 REVOKE ALL（清除 10_roles.sql 默认授权）再按表/列最小化 GRANT
REVOKE ALL ON TABLE public.tgt_brand_plans FROM PUBLIC, smb_app, smb_staff, smb_sales;
REVOKE ALL ON TABLE public.tgt_rep_goals FROM PUBLIC, smb_app, smb_staff, smb_sales;
REVOKE ALL ON TABLE public.tgt_brand_decisions FROM PUBLIC, smb_app, smb_staff, smb_sales;

GRANT SELECT, INSERT, UPDATE (is_active, superseded_at)
    ON TABLE public.tgt_brand_plans TO smb_staff;
GRANT SELECT, INSERT, UPDATE (is_active, superseded_at)
    ON TABLE public.tgt_rep_goals TO smb_staff;
GRANT SELECT ON TABLE public.tgt_rep_goals TO smb_sales;
GRANT SELECT, INSERT ON TABLE public.tgt_brand_decisions TO smb_staff;

DO $$
DECLARE
    v_seq TEXT;
BEGIN
    FOR v_seq IN
        SELECT unnest(ARRAY[
            pg_get_serial_sequence('public.tgt_brand_plans', 'plan_id'),
            pg_get_serial_sequence('public.tgt_rep_goals', 'goal_id'),
            pg_get_serial_sequence('public.tgt_brand_decisions', 'decision_id')
        ])
    LOOP
        IF v_seq IS NOT NULL THEN
            EXECUTE format(
                'REVOKE ALL ON SEQUENCE %s FROM PUBLIC, smb_app, smb_staff, smb_sales',
                v_seq
            );
            EXECUTE format('GRANT USAGE, SELECT ON SEQUENCE %s TO smb_staff', v_seq);
        END IF;
    END LOOP;
END $$;
"""

_DOWNGRADE_SQL = """
DROP TRIGGER IF EXISTS trg_tgt_brand_decisions_before_insert ON public.tgt_brand_decisions;
DROP FUNCTION IF EXISTS public.fn_tgt_brand_decisions_before_insert();
DROP TABLE IF EXISTS public.tgt_brand_decisions;

DROP TRIGGER IF EXISTS trg_tgt_rep_goals_before_update ON public.tgt_rep_goals;
DROP TRIGGER IF EXISTS trg_tgt_rep_goals_before_insert ON public.tgt_rep_goals;
DROP FUNCTION IF EXISTS public.fn_tgt_rep_goals_before_update();
DROP FUNCTION IF EXISTS public.fn_tgt_rep_goals_before_insert();
DROP TABLE IF EXISTS public.tgt_rep_goals;

DROP TRIGGER IF EXISTS trg_tgt_brand_plans_before_update ON public.tgt_brand_plans;
DROP TRIGGER IF EXISTS trg_tgt_brand_plans_before_insert ON public.tgt_brand_plans;
DROP FUNCTION IF EXISTS public.fn_tgt_brand_plans_before_update();
DROP FUNCTION IF EXISTS public.fn_tgt_brand_plans_before_insert();
DROP TABLE IF EXISTS public.tgt_brand_plans;

DROP INDEX IF EXISTS public.ix_fin_fee_ledger_tenant_brand_period;
ALTER TABLE public.fin_fee_ledger
    DROP CONSTRAINT IF EXISTS ck_fin_fee_ledger_brand_key_fmt,
    DROP CONSTRAINT IF EXISTS ck_fin_fee_ledger_claimed_nonneg,
    DROP COLUMN IF EXISTS claim_submitted_at,
    DROP COLUMN IF EXISTS claimed_cents,
    DROP COLUMN IF EXISTS brand_key;
"""


def upgrade() -> None:
    op.execute(_UPGRADE_SQL)


def downgrade() -> None:
    op.execute(_DOWNGRADE_SQL)
