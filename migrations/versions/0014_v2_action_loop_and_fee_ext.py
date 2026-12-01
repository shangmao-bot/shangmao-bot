"""0014 v2_action_loop_and_fee_ext：V2 费用扩展列 + 信号/行动闭环表（FORCE RLS + 双向守卫）。

安全与审计铁律（响应 Claude Opus 红队两轮审计）：
- fin_fee_ledger 仅追加可空或带保守默认值的新列，V1.2 fee_ledger.py / leak_detector.py 零破坏；
- sig_signal_events / act_action_records 全表 FORCE RLS + REVOKE DELETE；
- RLS 策略把 PG 库内角色 current_user（smb_staff / smb_sales）与 app.role 强绑定，阻断角色提权；
- sig_signal_events 设安全带不可抑制 DB CHECK + ENABLE ALWAYS BEFORE UPDATE 守卫触发器；
- act_action_records 设 ENABLE ALWAYS BEFORE INSERT（禁插预关闭行）+ BEFORE UPDATE 守卫触发器；
- DB CHECK 强制按 A/B/C 三级核验校验 verification_evidence JSON 形状；
- smb_sales 对行动表无直接写权限，须经 SECURITY DEFINER 受控函数操作本人名下行动；
- 信号自动关闭走 SECURITY DEFINER 跨角色计数函数并校验调用方信号码权限。

Revision ID: m45_cockpit_modules -> v2_0014
"""

from __future__ import annotations

from alembic import op

revision = "v2_0014"
down_revision = "m45_cockpit_modules"
branch_labels = None
depends_on = None

_UPGRADE_SQL = r"""
-- 1) fin_fee_ledger 增量扩展（100% 兼容 V1.2）
ALTER TABLE fin_fee_ledger
    ADD COLUMN IF NOT EXISTS voucher_no TEXT,
    ADD COLUMN IF NOT EXISTS voucher_amount_cents BIGINT
        CHECK (voucher_amount_cents IS NULL OR voucher_amount_cents >= 0),
    ADD COLUMN IF NOT EXISTS unique_offset_target TEXT
        CHECK (
            unique_offset_target IS NULL
            OR unique_offset_target IN (
                'platform_or_promo_expense',
                'purchase_cost',
                'split_by_voucher_evidence'
            )
        ),
    ADD COLUMN IF NOT EXISTS lifecycle_state TEXT NOT NULL DEFAULT 'declared'
        CHECK (lifecycle_state IN ('declared', 'accrued', 'reconciled', 'settled')),
    ADD COLUMN IF NOT EXISTS campaign_id TEXT,
    ADD COLUMN IF NOT EXISTS invoice_discount_type TEXT NOT NULL DEFAULT 'source_unverified'
        CHECK (
            invoice_discount_type IN (
                'prior_discount_pool_redemption',
                'current_order_price_support',
                'mixed_by_policy',
                'source_unverified'
            )
        ),
    ADD COLUMN IF NOT EXISTS is_shared_ka_fee BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS subsidy_already_in_book_cost BOOLEAN NOT NULL DEFAULT FALSE;

CREATE INDEX IF NOT EXISTS ix_fin_ledger_voucher
    ON fin_fee_ledger (tenant_id, voucher_no)
    WHERE voucher_no IS NOT NULL;

CREATE INDEX IF NOT EXISTS ix_fin_ledger_campaign
    ON fin_fee_ledger (tenant_id, campaign_id)
    WHERE campaign_id IS NOT NULL;

-- 2) 经营异常信号事件表 sig_signal_events
CREATE TABLE sig_signal_events (
    signal_id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id           TEXT NOT NULL,
    dedup_key           TEXT NOT NULL,
    signal_code         TEXT NOT NULL
        CHECK (
            signal_code IN (
                'S1', 'S2', 'S3', 'S4', 'S5', 'S6',
                'sf_01', 'sf_02', 'sf_03', 'sf_04', 'sf_05', 'sf_06',
                'leak_detector'
            )
        ),
    entity_type         TEXT NOT NULL
        CHECK (
            entity_type IN (
                'customer', 'product', 'warehouse', 'order',
                'policy', 'campaign', 'ledger', 'tenant'
            )
        ),
    entity_id           TEXT NOT NULL,
    billing_customer_id BIGINT,
    rep_user_id         TEXT,
    severity            TEXT NOT NULL
        CHECK (severity IN ('critical', 'high', 'medium', 'info')),
    title               TEXT NOT NULL,
    detail              TEXT NOT NULL,
    amount_cents        BIGINT,
    evidence_docs       JSONB NOT NULL DEFAULT '[]'::jsonb
        CHECK (jsonb_typeof(evidence_docs) = 'array'),
    status              TEXT NOT NULL DEFAULT 'open'
        CHECK (status IN ('open', 'acknowledged', 'closed', 'suppressed')),
    suppressed_until    TIMESTAMPTZ,
    closed_at           TIMESTAMPTZ,
    closed_by           TEXT,
    detected_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, dedup_key),
    UNIQUE (tenant_id, signal_id),
    CHECK (status <> 'suppressed' OR suppressed_until IS NOT NULL),
    -- 6 项资金安全带信号在数据库层永不允许被抑制（Opus R4）
    CHECK (
        NOT (
            signal_code IN ('sf_01', 'sf_02', 'sf_03', 'sf_04', 'sf_05', 'sf_06')
            AND status = 'suppressed'
        )
    )
);

CREATE INDEX ix_sig_events_open
    ON sig_signal_events (tenant_id, status, severity, detected_at DESC);

ALTER TABLE sig_signal_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE sig_signal_events FORCE ROW LEVEL SECURITY;

CREATE POLICY rls_sig_signal_events_tenant ON sig_signal_events
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

-- 强绑定 current_user 与 app.role，阻断业务员通过 SET app.role 提权（Opus R2）
CREATE POLICY rls_sig_signal_events_role_scope ON sig_signal_events
    AS RESTRICTIVE
    USING (
        (
            current_user = 'smb_staff'
            AND (
                current_setting('app.role', true) IN ('boss', 'finance', 'admin')
                OR (
                    current_setting('app.role', true) = 'ops'
                    AND signal_code IN (
                        'S1', 'S2', 'S3', 'S4', 'S5', 'S6',
                        'sf_05', 'sf_06', 'leak_detector'
                    )
                )
                OR (
                    current_setting('app.role', true) = 'scm'
                    AND signal_code IN ('S1', 'S2', 'sf_03')
                )
            )
        )
        OR (
            current_user = 'smb_sales'
            AND current_setting('app.role', true) = 'sales'
            AND signal_code IN ('S1', 'S2', 'S3', 'S5', 'S6', 'sf_01')
            AND (
                rep_user_id = current_setting('app.user_id', true)
                OR (
                    billing_customer_id IS NOT NULL
                    AND EXISTS (
                        SELECT 1
                        FROM public.std_assignments a
                        WHERE a.tenant_id = sig_signal_events.tenant_id
                          AND a.rep_user_id = current_setting('app.user_id', true)
                          AND (a.valid_from IS NULL OR a.valid_from <= CURRENT_DATE)
                          AND a.valid_to IS NULL
                          AND (
                              a.customer_id = sig_signal_events.billing_customer_id
                              OR EXISTS (
                                  SELECT 1
                                  FROM public.std_customers c
                                  WHERE c.tenant_id = sig_signal_events.tenant_id
                                    AND c.customer_id = a.customer_id
                                    AND c.billing_customer_id
                                        = sig_signal_events.billing_customer_id
                              )
                          )
                    )
                )
            )
        )
    )
    WITH CHECK (
        current_user = 'smb_staff'
        AND (
            current_setting('app.role', true) IN ('boss', 'finance', 'admin')
            OR (
                current_setting('app.role', true) = 'ops'
                AND signal_code IN (
                    'S1', 'S2', 'S3', 'S4', 'S5', 'S6',
                    'sf_05', 'sf_06', 'leak_detector'
                )
            )
            OR (
                current_setting('app.role', true) = 'scm'
                AND signal_code IN ('S1', 'S2', 'sf_03')
            )
        )
    );

-- 3) 行动闭环记录表 act_action_records
CREATE TABLE act_action_records (
    action_id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id             TEXT NOT NULL,
    signal_id             BIGINT NOT NULL,
    card_id               TEXT NOT NULL,
    selected_option       TEXT NOT NULL,
    owner_role            TEXT NOT NULL
        CHECK (owner_role IN ('boss', 'finance', 'ops', 'scm', 'sales')),
    owner_user_id         TEXT NOT NULL,
    billing_customer_id   BIGINT,
    status                TEXT NOT NULL DEFAULT 'open'
        CHECK (status IN ('open', 'in_progress', 'verified_closed', 'rejected', 'expired')),
    verification_level    TEXT NOT NULL
        CHECK (
            verification_level IN (
                'A_direct_erp_doc',
                'B_indirect_observation',
                'C_owner_report'
            )
        ),
    verification_evidence JSONB NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(verification_evidence) = 'object'),
    due_date              DATE NOT NULL,
    closed_at             TIMESTAMPTZ,
    closed_by             TEXT,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (tenant_id, signal_id)
        REFERENCES sig_signal_events (tenant_id, signal_id)
        ON DELETE RESTRICT,
    CHECK (
        status <> 'verified_closed'
        OR (
            closed_at IS NOT NULL
            AND closed_by IS NOT NULL
            AND (
                (
                    verification_level = 'A_direct_erp_doc'
                    AND COALESCE(jsonb_typeof(verification_evidence->'erp_doc_nos'), '') = 'array'
                    AND jsonb_array_length(verification_evidence->'erp_doc_nos') > 0
                    AND length(trim(COALESCE(verification_evidence->>'doc_type', ''))) > 0
                    AND length(trim(COALESCE(verification_evidence->>'verified_at', ''))) >= 10
                    AND COALESCE(verification_evidence->>'confidence_tier', '')
                        = 'level_a_erp_verified'
                )
                OR (
                    verification_level = 'B_indirect_observation'
                    AND length(trim(COALESCE(verification_evidence->>'metric_key', ''))) > 0
                    AND COALESCE(jsonb_typeof(verification_evidence->'baseline_value'), '')
                        = 'number'
                    AND COALESCE(jsonb_typeof(verification_evidence->'observed_value'), '')
                        = 'number'
                    AND COALESCE(jsonb_typeof(verification_evidence->'observation_window_days'), '')
                        = 'number'
                    AND (verification_evidence->>'observation_window_days')::numeric >= 1
                    AND COALESCE(verification_evidence->>'confidence_tier', '')
                        = 'level_b_indirect_observation'
                )
                OR (
                    verification_level = 'C_owner_report'
                    AND length(trim(COALESCE(verification_evidence->>'report_summary', ''))) >= 4
                    AND length(trim(COALESCE(verification_evidence->>'reported_by', ''))) > 0
                    AND COALESCE(verification_evidence->>'confidence_tier', '')
                        = 'level_c_self_reported_unverified_by_erp'
                )
            )
        )
    ),
    CHECK (
        status <> 'expired'
        OR (
            closed_at IS NOT NULL
            AND closed_by IS NOT NULL
            AND closed_at::date >= due_date
        )
    ),
    CHECK (
        status <> 'rejected'
        OR (
            closed_at IS NOT NULL
            AND closed_by IS NOT NULL
            AND length(trim(COALESCE(verification_evidence->>'transition_reason', ''))) >= 4
        )
    )
);

CREATE INDEX ix_act_records_owner
    ON act_action_records (tenant_id, owner_role, owner_user_id, status, due_date);

CREATE INDEX ix_act_records_signal
    ON act_action_records (tenant_id, signal_id);

-- sig_signal_events BEFORE INSERT 守卫：严禁直插预关闭/预抑制信号（Fable C P1-2）
CREATE OR REPLACE FUNCTION fn_sig_signal_events_insert_guard()
RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF NEW.status <> 'open'
       OR NEW.closed_at IS NOT NULL
       OR NEW.closed_by IS NOT NULL
       OR NEW.suppressed_until IS NOT NULL THEN
        RAISE EXCEPTION
            'new signal events must start in open status without closure or suppression';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_sig_signal_events_insert_guard
    BEFORE INSERT ON sig_signal_events
    FOR EACH ROW
    EXECUTE FUNCTION fn_sig_signal_events_insert_guard();
ALTER TABLE sig_signal_events ENABLE ALWAYS TRIGGER trg_sig_signal_events_insert_guard;

-- sig_signal_events 守卫：锁不可变列、禁抑安全带、按角色限抑制、有未关/零核验行动禁关、绑 closed_by
CREATE OR REPLACE FUNCTION fn_sig_signal_events_guard()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
SET row_security = off
AS $$
DECLARE
    v_role         TEXT := COALESCE(current_setting('app.role', true), '');
    v_user         TEXT := COALESCE(current_setting('app.user_id', true), '');
    v_open_cnt     BIGINT := 0;
    v_total_cnt    BIGINT := 0;
    v_verified_cnt BIGINT := 0;
BEGIN
    IF NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
       OR NEW.dedup_key IS DISTINCT FROM OLD.dedup_key
       OR NEW.signal_code IS DISTINCT FROM OLD.signal_code
       OR NEW.entity_type IS DISTINCT FROM OLD.entity_type
       OR NEW.entity_id IS DISTINCT FROM OLD.entity_id
       OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
        RAISE EXCEPTION 'sig_signal_events immutable columns cannot be modified';
    END IF;

    IF (NEW.billing_customer_id IS DISTINCT FROM OLD.billing_customer_id
        OR NEW.rep_user_id IS DISTINCT FROM OLD.rep_user_id)
       AND v_role <> ''
       AND v_role NOT IN ('boss', 'finance', 'admin') THEN
        RAISE EXCEPTION 'role % cannot reassign signal visibility scope', v_role;
    END IF;

    IF NEW.status = 'suppressed' THEN
        IF NEW.signal_code IN ('sf_01', 'sf_02', 'sf_03', 'sf_04', 'sf_05', 'sf_06') THEN
            RAISE EXCEPTION 'safety floor signal % cannot be suppressed', NEW.signal_code;
        END IF;
        IF v_role <> '' AND v_role NOT IN ('boss', 'finance', 'ops', 'admin') THEN
            RAISE EXCEPTION 'role % is not permitted to suppress signals', v_role;
        END IF;
    END IF;

    IF NEW.status = 'closed' AND OLD.status IS DISTINCT FROM 'closed' THEN
        IF v_user <> '' AND NEW.closed_by IS DISTINCT FROM v_user THEN
            RAISE EXCEPTION 'signal closed_by must match session app.user_id';
        END IF;
        SELECT COUNT(*) FILTER (WHERE status IN ('open', 'in_progress')),
               COUNT(*),
               COUNT(*) FILTER (WHERE status = 'verified_closed')
          INTO v_open_cnt, v_total_cnt, v_verified_cnt
          FROM public.act_action_records
         WHERE tenant_id = NEW.tenant_id
           AND signal_id = NEW.signal_id;
        IF v_open_cnt > 0 THEN
            RAISE EXCEPTION 'cannot close signal % while % open actions remain',
                NEW.signal_id, v_open_cnt;
        END IF;
        IF v_total_cnt > 0 AND v_verified_cnt = 0 THEN
            RAISE EXCEPTION 'cannot close signal % without at least one verified_closed action',
                NEW.signal_id;
        END IF;
    END IF;

    IF OLD.status = 'closed' AND NEW.status <> 'closed' THEN
        IF NEW.signal_code NOT IN ('sf_01', 'sf_02', 'sf_03', 'sf_04', 'sf_05', 'sf_06')
           AND v_role NOT IN ('boss', 'finance', 'admin') THEN
            RAISE EXCEPTION 'role % cannot reopen closed signal %', v_role, NEW.signal_id;
        END IF;
    END IF;

    NEW.updated_at := now();
    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_sig_signal_events_guard
    BEFORE UPDATE ON sig_signal_events
    FOR EACH ROW
    EXECUTE FUNCTION fn_sig_signal_events_guard();
ALTER TABLE sig_signal_events ENABLE ALWAYS TRIGGER trg_sig_signal_events_guard;

-- act_action_records BEFORE INSERT 守卫：禁插预关闭行 + 官方 12 卡与安全带契约（Codex P1-1）
CREATE OR REPLACE FUNCTION fn_act_action_records_insert_guard()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
SET row_security = off
AS $$
DECLARE
    v_role     TEXT := COALESCE(current_setting('app.role', true), '');
    v_sig_code TEXT;
    v_official BOOLEAN := FALSE;
BEGIN
    IF NEW.status <> 'open'
       OR NEW.closed_at IS NOT NULL
       OR NEW.closed_by IS NOT NULL
       OR NEW.verification_evidence <> '{}'::jsonb THEN
        RAISE EXCEPTION 'new action records must start in open status with empty evidence';
    END IF;

    SELECT s.signal_code
      INTO v_sig_code
      FROM public.sig_signal_events s
     WHERE s.tenant_id = NEW.tenant_id
       AND s.signal_id = NEW.signal_id;

    IF v_sig_code IS NULL THEN
        RAISE EXCEPTION 'referenced signal % not found for tenant', NEW.signal_id;
    END IF;

    v_official := (
        (NEW.card_id = 'SC-01' AND v_sig_code = 'S1'
            AND NEW.verification_level = 'A_direct_erp_doc')
        OR (NEW.card_id = 'SC-02' AND v_sig_code = 'S2'
            AND NEW.verification_level = 'A_direct_erp_doc')
        OR (NEW.card_id = 'SC-03' AND v_sig_code = 'S3'
            AND NEW.verification_level = 'B_indirect_observation')
        OR (NEW.card_id = 'SC-04' AND v_sig_code = 'S4'
            AND NEW.verification_level = 'A_direct_erp_doc')
        OR (NEW.card_id = 'SC-05' AND v_sig_code = 'S5'
            AND NEW.verification_level = 'B_indirect_observation')
        OR (NEW.card_id = 'SC-06' AND v_sig_code = 'S6'
            AND NEW.verification_level = 'B_indirect_observation')
        OR (NEW.card_id = 'SC-07' AND v_sig_code = 'sf_01'
            AND NEW.verification_level = 'A_direct_erp_doc')
        OR (NEW.card_id = 'SC-08' AND v_sig_code = 'sf_02'
            AND NEW.verification_level = 'A_direct_erp_doc')
        OR (NEW.card_id = 'SC-09' AND v_sig_code = 'sf_03'
            AND NEW.verification_level = 'A_direct_erp_doc')
        OR (NEW.card_id = 'SC-10' AND v_sig_code = 'sf_04'
            AND NEW.verification_level = 'A_direct_erp_doc')
        OR (NEW.card_id = 'SC-11' AND v_sig_code = 'sf_05'
            AND NEW.verification_level = 'A_direct_erp_doc')
        OR (NEW.card_id = 'SC-12' AND v_sig_code = 'sf_06'
            AND NEW.verification_level = 'A_direct_erp_doc')
    );

    IF v_sig_code IN ('sf_01', 'sf_02', 'sf_03', 'sf_04', 'sf_05', 'sf_06') THEN
        IF NOT v_official THEN
            RAISE EXCEPTION
                'safety floor signal % requires matching official Level A card contract',
                v_sig_code;
        END IF;
    ELSIF NEW.card_id IN (
        'SC-01', 'SC-02', 'SC-03', 'SC-04', 'SC-05', 'SC-06',
        'SC-07', 'SC-08', 'SC-09', 'SC-10', 'SC-11', 'SC-12'
    ) THEN
        IF NOT v_official THEN
            RAISE EXCEPTION
                'official card % / signal % / verification_level % violates strategy card contract',
                NEW.card_id, v_sig_code, NEW.verification_level;
        END IF;
    ELSIF v_role <> '' AND v_role NOT IN ('boss', 'finance', 'admin') THEN
        RAISE EXCEPTION 'role % cannot create custom non-official card %', v_role, NEW.card_id;
    END IF;

    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_act_action_records_insert_guard
    BEFORE INSERT ON act_action_records
    FOR EACH ROW
    EXECUTE FUNCTION fn_act_action_records_insert_guard();
ALTER TABLE act_action_records ENABLE ALWAYS TRIGGER trg_act_action_records_insert_guard;

-- act_action_records A/B/C 三级真实库内核验共享函数（仅内部触发器调用，严禁业务角色直调）
-- 同时保护 smb_staff 直写 SQL 与 smb_sales 受控更新（Codex P1-1 / Fable C P1-1）
CREATE OR REPLACE FUNCTION fn_verify_action_evidence_in_db(
    p_tenant_id TEXT,
    p_signal_id BIGINT,
    p_vlevel TEXT,
    p_bc BIGINT,
    p_evidence JSONB,
    p_actor TEXT
)
RETURNS VOID
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
SET row_security = off
AS $$
DECLARE
    v_sig_etype TEXT;
    v_sig_eid   TEXT;
    v_sig_bc    BIGINT;
    v_eff_bc    BIGINT;
    v_sku       TEXT;
    v_doc_type  TEXT;
    v_docs      TEXT[];
    v_ver_str   TEXT;
    v_ver_dt    DATE;
    v_min_dt    DATE;
    v_expected  BIGINT := 0;
    v_found     BIGINT := 0;
    v_mkey      TEXT;
    v_win_num   NUMERIC;
    v_win       INT;
    v_as_of     DATE;
    v_obs_s     DATE;
    v_base_e    DATE;
    v_base_s    DATE;
    v_base_v    NUMERIC := 0;
    v_obs_v     NUMERIC := 0;
BEGIN
    IF p_evidence IS NULL OR jsonb_typeof(p_evidence) <> 'object' THEN
        RAISE EXCEPTION 'verification_evidence must be a JSON object'
            USING ERRCODE = 'check_violation';
    END IF;

    SELECT s.entity_type, s.entity_id, s.billing_customer_id
      INTO v_sig_etype, v_sig_eid, v_sig_bc
      FROM public.sig_signal_events s
     WHERE s.tenant_id = p_tenant_id
       AND s.signal_id = p_signal_id;

    v_eff_bc := COALESCE(
        p_bc,
        v_sig_bc,
        CASE
            WHEN v_sig_etype = 'customer' AND COALESCE(v_sig_eid, '') ~ '^\d+$'
            THEN v_sig_eid::BIGINT
            ELSE NULL
        END
    );
    v_sku := CASE
        WHEN v_eff_bc IS NULL AND v_sig_etype = 'product' AND COALESCE(v_sig_eid, '') <> ''
        THEN v_sig_eid
        ELSE NULL
    END;

    IF p_vlevel = 'C_owner_report' THEN
        IF COALESCE(p_evidence->>'confidence_tier', '') <> 'level_c_self_reported_unverified_by_erp'
           OR length(trim(COALESCE(p_evidence->>'report_summary', ''))) < 4
           OR COALESCE(p_evidence->>'reported_by', '') = ''
           OR (COALESCE(p_actor, '') <> '' AND COALESCE(p_evidence->>'reported_by', '') <> p_actor)
        THEN
            RAISE EXCEPTION 'Level C reported_by must match actor and summary >= 4 chars'
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN;
    END IF;

    IF p_vlevel = 'A_direct_erp_doc' THEN
        IF COALESCE(p_evidence->>'confidence_tier', '') <> 'level_a_erp_verified'
           OR COALESCE(jsonb_typeof(p_evidence->'erp_doc_nos'), '') <> 'array'
           OR jsonb_array_length(p_evidence->'erp_doc_nos') = 0
        THEN
            RAISE EXCEPTION 'Level A requires non-empty erp_doc_nos and level_a_erp_verified'
                USING ERRCODE = 'check_violation';
        END IF;

        -- 严拒 erp_doc_nos 含 null / 非字符串 / 空白元素（Codex P1-1 [null] 绕过封堵）
        IF EXISTS (
            SELECT 1
              FROM jsonb_array_elements(p_evidence->'erp_doc_nos') AS elem
             WHERE jsonb_typeof(elem) <> 'string'
                OR length(trim(elem #>> '{}')) = 0
        ) THEN
            RAISE EXCEPTION 'Level A erp_doc_nos must contain only non-empty strings'
                USING ERRCODE = 'check_violation';
        END IF;

        v_ver_str := substring(
            COALESCE(p_evidence->>'verified_at', '') from '^(\d{4}-\d{2}-\d{2})'
        );
        IF v_ver_str IS NULL THEN
            RAISE EXCEPTION 'Level A requires valid ISO verified_at date'
                USING ERRCODE = 'check_violation';
        END IF;
        BEGIN
            v_ver_dt := v_ver_str::DATE;
        EXCEPTION WHEN OTHERS THEN
            RAISE EXCEPTION 'Level A verified_at is not a valid calendar date'
                USING ERRCODE = 'check_violation';
        END;
        -- 锚定服务端 CURRENT_DATE：严禁回拨陈旧日期或使用未来日期伪造核验（Fable C P1-1）
        IF v_ver_dt > CURRENT_DATE OR v_ver_dt < CURRENT_DATE - 30 THEN
            RAISE EXCEPTION
                'Level A verified_at % out of server window [CURRENT_DATE-30, CURRENT_DATE]',
                v_ver_dt
                USING ERRCODE = 'check_violation';
        END IF;
        v_min_dt := v_ver_dt - 30;

        v_doc_type := COALESCE(p_evidence->>'doc_type', '');
        SELECT ARRAY(
            SELECT DISTINCT trim(elem #>> '{}')
              FROM jsonb_array_elements(p_evidence->'erp_doc_nos') AS elem
        ) INTO v_docs;
        v_expected := COALESCE(cardinality(v_docs), 0);
        IF v_expected = 0 THEN
            RAISE EXCEPTION 'Level A requires non-empty erp_doc_nos'
                USING ERRCODE = 'check_violation';
        END IF;

        IF v_doc_type = 'sales_order' THEN
            SELECT COUNT(DISTINCT o.doc_no) INTO v_found
              FROM public.std_sales_orders o
             WHERE o.tenant_id = p_tenant_id
               AND o.doc_no = ANY(v_docs)
               AND o.order_status = 'confirmed'
               AND COALESCE(o.is_reversal, FALSE) = FALSE
               AND o.business_date BETWEEN v_min_dt AND v_ver_dt
               AND NOT EXISTS (
                   SELECT 1 FROM public.std_sales_orders rv
                    WHERE rv.tenant_id = o.tenant_id
                      AND rv.is_reversal = TRUE
                      AND rv.original_doc_id = o.order_id
               )
               AND (
                   v_eff_bc IS NULL
                   OR o.billing_customer_id = v_eff_bc
                   OR o.delivery_store_id = v_eff_bc
                   OR EXISTS (
                       SELECT 1 FROM public.std_customers c
                        WHERE c.tenant_id = p_tenant_id
                          AND c.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
                          AND COALESCE(c.billing_customer_id, c.customer_id) = v_eff_bc
                   )
               );
        ELSIF v_doc_type = 'payment' THEN
            SELECT COUNT(DISTINCT p.doc_no) INTO v_found
              FROM public.std_payments p
              LEFT JOIN public.std_customers c
                ON c.tenant_id = p.tenant_id AND c.customer_id = p.customer_id
             WHERE p.tenant_id = p_tenant_id
               AND p.doc_no = ANY(v_docs)
               AND p.business_date BETWEEN v_min_dt AND v_ver_dt
               AND (
                   v_eff_bc IS NULL
                   OR p.customer_id = v_eff_bc
                   OR COALESCE(c.billing_customer_id, p.customer_id) = v_eff_bc
               );
        ELSIF v_doc_type = 'return_order' THEN
            SELECT COUNT(DISTINCT r.doc_no) INTO v_found
              FROM public.std_returns r
              LEFT JOIN public.std_customers c
                ON c.tenant_id = r.tenant_id AND c.customer_id = r.customer_id
             WHERE r.tenant_id = p_tenant_id
               AND r.doc_no = ANY(v_docs)
               AND COALESCE(r.is_reversal, FALSE) = FALSE
               AND r.business_date BETWEEN v_min_dt AND v_ver_dt
               AND NOT EXISTS (
                   SELECT 1 FROM public.std_returns rrv
                    WHERE rrv.tenant_id = r.tenant_id
                      AND rrv.is_reversal = TRUE
                      AND rrv.original_doc_id = r.return_id
               )
               AND (
                   v_eff_bc IS NULL
                   OR r.customer_id = v_eff_bc
                   OR COALESCE(c.billing_customer_id, r.customer_id) = v_eff_bc
               );
        ELSIF v_doc_type = 'delivery' THEN
            SELECT COUNT(DISTINCT d.doc_no) INTO v_found
              FROM public.std_deliveries d
              LEFT JOIN public.std_sales_orders o
                ON o.tenant_id = d.tenant_id AND o.order_id = d.sales_order_id
             WHERE d.tenant_id = p_tenant_id
               AND d.doc_no = ANY(v_docs)
               AND COALESCE(d.is_reversal, FALSE) = FALSE
               AND d.business_date BETWEEN v_min_dt AND v_ver_dt
               AND NOT EXISTS (
                   SELECT 1 FROM public.std_deliveries drv
                    WHERE drv.tenant_id = d.tenant_id
                      AND drv.is_reversal = TRUE
                      AND drv.original_doc_id = d.delivery_id
               )
               AND (
                   v_eff_bc IS NULL
                   OR o.billing_customer_id = v_eff_bc
                   OR o.delivery_store_id = v_eff_bc
                   OR EXISTS (
                       SELECT 1 FROM public.std_customers c
                        WHERE c.tenant_id = p_tenant_id
                          AND c.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
                          AND COALESCE(c.billing_customer_id, c.customer_id) = v_eff_bc
                   )
               );
        ELSIF v_doc_type = 'purchase_order' THEN
            SELECT COUNT(DISTINCT po.doc_no) INTO v_found
              FROM public.std_purchase_orders po
             WHERE po.tenant_id = p_tenant_id
               AND po.doc_no = ANY(v_docs)
               AND COALESCE(po.is_reversal, FALSE) = FALSE
               AND po.business_date BETWEEN v_min_dt AND v_ver_dt
               AND NOT EXISTS (
                   SELECT 1 FROM public.std_purchase_orders prv
                    WHERE prv.tenant_id = po.tenant_id
                      AND prv.is_reversal = TRUE
                      AND prv.original_doc_id = po.po_id
               );
        ELSIF v_doc_type = 'policy' THEN
            SELECT COUNT(DISTINCT pl.name) INTO v_found
              FROM public.std_policies pl
             WHERE pl.tenant_id = p_tenant_id
               AND pl.name = ANY(v_docs)
               AND (pl.valid_from IS NULL OR pl.valid_from <= v_ver_dt)
               AND (pl.valid_to IS NULL OR pl.valid_to >= v_min_dt);
        ELSE
            RAISE EXCEPTION 'unsupported Level A doc_type: %', v_doc_type
                USING ERRCODE = 'check_violation';
        END IF;

        IF v_found < v_expected THEN
            RAISE EXCEPTION 'Level A ERP document verification failed in DB'
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN;
    END IF;

    IF p_vlevel = 'B_indirect_observation' THEN
        -- 防 SQL 三值逻辑 NULL 绕过：缺失键时 COALESCE 置空串强拒（Codex P1-1）
        IF COALESCE(p_evidence->>'confidence_tier', '') <> 'level_b_indirect_observation'
           OR COALESCE(p_evidence->>'computed_by_server', 'false') <> 'true'
           OR COALESCE(p_evidence->>'as_of_date', '') !~ '^\d{4}-\d{2}-\d{2}$'
           OR COALESCE(jsonb_typeof(p_evidence->'observation_window_days'), '') <> 'number'
           OR COALESCE(jsonb_typeof(p_evidence->'baseline_value'), '') <> 'number'
           OR COALESCE(jsonb_typeof(p_evidence->'observed_value'), '') <> 'number'
        THEN
            RAISE EXCEPTION 'Level B requires server-computed observation with as_of_date'
                USING ERRCODE = 'check_violation';
        END IF;

        v_win_num := (p_evidence->>'observation_window_days')::NUMERIC;
        v_win := trunc(v_win_num)::INT;
        IF v_win_num <> v_win OR v_win < 1 OR v_win > 90 THEN
            RAISE EXCEPTION 'Level B observation_window_days must be integer 1..90'
                USING ERRCODE = 'check_violation';
        END IF;
        BEGIN
            v_as_of := (p_evidence->>'as_of_date')::DATE;
        EXCEPTION WHEN OTHERS THEN
            RAISE EXCEPTION 'Level B as_of_date is not a valid calendar date'
                USING ERRCODE = 'check_violation';
        END;
        IF v_as_of > CURRENT_DATE OR v_as_of < CURRENT_DATE - 30 THEN
            RAISE EXCEPTION
                'Level B as_of_date % out of server window [CURRENT_DATE-30, CURRENT_DATE]',
                v_as_of
                USING ERRCODE = 'check_violation';
        END IF;

        IF v_eff_bc IS NULL AND v_sku IS NULL AND v_sig_etype IN ('customer', 'product') THEN
            RAISE EXCEPTION 'Level B refuses tenant-wide fallback for unbound entity_type %',
                v_sig_etype
                USING ERRCODE = 'check_violation';
        END IF;

        v_mkey := COALESCE(p_evidence->>'metric_key', '');
        v_obs_s := v_as_of - (v_win - 1);
        v_base_e := v_obs_s - 1;
        v_base_s := v_base_e - (v_win - 1);

        IF v_mkey = 'order_count' THEN
            SELECT COUNT(*) INTO v_base_v
              FROM public.std_sales_orders o
             WHERE o.tenant_id = p_tenant_id AND o.order_status = 'confirmed'
               AND COALESCE(o.is_reversal, FALSE) = FALSE
               AND o.business_date BETWEEN v_base_s AND v_base_e
               AND NOT EXISTS (
                   SELECT 1 FROM public.std_sales_orders rv
                    WHERE rv.tenant_id = o.tenant_id AND rv.is_reversal = TRUE
                      AND rv.original_doc_id = o.order_id
                      AND rv.business_date BETWEEN v_base_s AND v_base_e
               )
               AND (
                   v_eff_bc IS NULL
                   OR o.billing_customer_id = v_eff_bc
                   OR o.delivery_store_id = v_eff_bc
                   OR EXISTS (
                       SELECT 1 FROM public.std_customers c
                        WHERE c.tenant_id = p_tenant_id
                          AND c.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
                          AND COALESCE(c.billing_customer_id, c.customer_id) = v_eff_bc
                   )
               )
               AND (
                   v_sku IS NULL
                   OR EXISTS (
                       SELECT 1 FROM public.std_sales_order_lines sl
                       JOIN public.std_products sp ON sp.product_id = sl.product_id
                      WHERE sl.order_id = o.order_id AND sp.tenant_id = p_tenant_id
                        AND sp.sku = v_sku
                   )
               );
            SELECT COUNT(*) INTO v_obs_v
              FROM public.std_sales_orders o
             WHERE o.tenant_id = p_tenant_id AND o.order_status = 'confirmed'
               AND COALESCE(o.is_reversal, FALSE) = FALSE
               AND o.business_date BETWEEN v_obs_s AND v_as_of
               AND NOT EXISTS (
                   SELECT 1 FROM public.std_sales_orders rv
                    WHERE rv.tenant_id = o.tenant_id AND rv.is_reversal = TRUE
                      AND rv.original_doc_id = o.order_id
                      AND rv.business_date BETWEEN v_obs_s AND v_as_of
               )
               AND (
                   v_eff_bc IS NULL
                   OR o.billing_customer_id = v_eff_bc
                   OR o.delivery_store_id = v_eff_bc
                   OR EXISTS (
                       SELECT 1 FROM public.std_customers c
                        WHERE c.tenant_id = p_tenant_id
                          AND c.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
                          AND COALESCE(c.billing_customer_id, c.customer_id) = v_eff_bc
                   )
               )
               AND (
                   v_sku IS NULL
                   OR EXISTS (
                       SELECT 1 FROM public.std_sales_order_lines sl
                       JOIN public.std_products sp ON sp.product_id = sl.product_id
                      WHERE sl.order_id = o.order_id AND sp.tenant_id = p_tenant_id
                        AND sp.sku = v_sku
                   )
               );
        ELSIF v_mkey = 'active_store_count' THEN
            SELECT COUNT(DISTINCT COALESCE(o.delivery_store_id, o.billing_customer_id))
              INTO v_base_v
              FROM public.std_sales_orders o
             WHERE o.tenant_id = p_tenant_id AND o.order_status = 'confirmed'
               AND COALESCE(o.is_reversal, FALSE) = FALSE
               AND o.business_date BETWEEN v_base_s AND v_base_e
               AND NOT EXISTS (
                   SELECT 1 FROM public.std_sales_orders rv
                    WHERE rv.tenant_id = o.tenant_id AND rv.is_reversal = TRUE
                      AND rv.original_doc_id = o.order_id
                      AND rv.business_date BETWEEN v_base_s AND v_base_e
               )
               AND (
                   v_eff_bc IS NULL
                   OR o.billing_customer_id = v_eff_bc
                   OR o.delivery_store_id = v_eff_bc
                   OR EXISTS (
                       SELECT 1 FROM public.std_customers c
                        WHERE c.tenant_id = p_tenant_id
                          AND c.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
                          AND COALESCE(c.billing_customer_id, c.customer_id) = v_eff_bc
                   )
               )
               AND (
                   v_sku IS NULL
                   OR EXISTS (
                       SELECT 1 FROM public.std_sales_order_lines sl
                       JOIN public.std_products sp ON sp.product_id = sl.product_id
                      WHERE sl.order_id = o.order_id AND sp.tenant_id = p_tenant_id
                        AND sp.sku = v_sku
                   )
               );
            SELECT COUNT(DISTINCT COALESCE(o.delivery_store_id, o.billing_customer_id))
              INTO v_obs_v
              FROM public.std_sales_orders o
             WHERE o.tenant_id = p_tenant_id AND o.order_status = 'confirmed'
               AND COALESCE(o.is_reversal, FALSE) = FALSE
               AND o.business_date BETWEEN v_obs_s AND v_as_of
               AND NOT EXISTS (
                   SELECT 1 FROM public.std_sales_orders rv
                    WHERE rv.tenant_id = o.tenant_id AND rv.is_reversal = TRUE
                      AND rv.original_doc_id = o.order_id
                      AND rv.business_date BETWEEN v_obs_s AND v_as_of
               )
               AND (
                   v_eff_bc IS NULL
                   OR o.billing_customer_id = v_eff_bc
                   OR o.delivery_store_id = v_eff_bc
                   OR EXISTS (
                       SELECT 1 FROM public.std_customers c
                        WHERE c.tenant_id = p_tenant_id
                          AND c.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
                          AND COALESCE(c.billing_customer_id, c.customer_id) = v_eff_bc
                   )
               )
               AND (
                   v_sku IS NULL
                   OR EXISTS (
                       SELECT 1 FROM public.std_sales_order_lines sl
                       JOIN public.std_products sp ON sp.product_id = sl.product_id
                      WHERE sl.order_id = o.order_id AND sp.tenant_id = p_tenant_id
                        AND sp.sku = v_sku
                   )
               );
        ELSIF v_mkey = 'return_count' THEN
            SELECT COUNT(*) INTO v_base_v
              FROM public.std_returns r
             WHERE r.tenant_id = p_tenant_id AND COALESCE(r.is_reversal, FALSE) = FALSE
               AND r.business_date BETWEEN v_base_s AND v_base_e
               AND NOT EXISTS (
                   SELECT 1 FROM public.std_returns rrv
                    WHERE rrv.tenant_id = r.tenant_id AND rrv.is_reversal = TRUE
                      AND rrv.original_doc_id = r.return_id
                      AND rrv.business_date BETWEEN v_base_s AND v_base_e
               )
               AND (
                   v_eff_bc IS NULL
                   OR r.customer_id = v_eff_bc
                   OR EXISTS (
                       SELECT 1 FROM public.std_customers c
                        WHERE c.tenant_id = p_tenant_id AND c.customer_id = r.customer_id
                          AND COALESCE(c.billing_customer_id, c.customer_id) = v_eff_bc
                   )
               )
               AND (
                   v_sku IS NULL
                   OR EXISTS (
                       SELECT 1 FROM public.std_return_lines rl
                       JOIN public.std_products sp ON sp.product_id = rl.product_id
                      WHERE rl.return_id = r.return_id AND sp.tenant_id = p_tenant_id
                        AND sp.sku = v_sku
                   )
               );
            SELECT COUNT(*) INTO v_obs_v
              FROM public.std_returns r
             WHERE r.tenant_id = p_tenant_id AND COALESCE(r.is_reversal, FALSE) = FALSE
               AND r.business_date BETWEEN v_obs_s AND v_as_of
               AND NOT EXISTS (
                   SELECT 1 FROM public.std_returns rrv
                    WHERE rrv.tenant_id = r.tenant_id AND rrv.is_reversal = TRUE
                      AND rrv.original_doc_id = r.return_id
                      AND rrv.business_date BETWEEN v_obs_s AND v_as_of
               )
               AND (
                   v_eff_bc IS NULL
                   OR r.customer_id = v_eff_bc
                   OR EXISTS (
                       SELECT 1 FROM public.std_customers c
                        WHERE c.tenant_id = p_tenant_id AND c.customer_id = r.customer_id
                          AND COALESCE(c.billing_customer_id, c.customer_id) = v_eff_bc
                   )
               )
               AND (
                   v_sku IS NULL
                   OR EXISTS (
                       SELECT 1 FROM public.std_return_lines rl
                       JOIN public.std_products sp ON sp.product_id = rl.product_id
                      WHERE rl.return_id = r.return_id AND sp.tenant_id = p_tenant_id
                        AND sp.sku = v_sku
                   )
               );
        ELSIF v_mkey = 'net_sales_cents' THEN
            IF v_sku IS NOT NULL THEN
                SELECT COALESCE(
                    (SELECT SUM(ROUND(l.trade_qty * l.trade_unit_price_cents))
                       FROM public.std_sales_order_lines l
                       JOIN public.std_sales_orders o
                         ON o.order_id = l.order_id AND o.tenant_id = l.tenant_id
                       JOIN public.std_products sp
                         ON sp.product_id = l.product_id AND sp.tenant_id = p_tenant_id
                      WHERE o.tenant_id = p_tenant_id AND o.order_status = 'confirmed'
                        AND COALESCE(o.is_reversal, FALSE) = FALSE
                        AND o.business_date BETWEEN v_base_s AND v_base_e
                        AND sp.sku = v_sku
                        AND NOT EXISTS (
                            SELECT 1 FROM public.std_sales_orders rv
                             WHERE rv.tenant_id = o.tenant_id AND rv.is_reversal = TRUE
                               AND rv.original_doc_id = o.order_id
                               AND rv.business_date BETWEEN v_base_s AND v_base_e
                        )), 0
                ) - COALESCE(
                    (SELECT SUM(ROUND(rl.trade_qty * rl.trade_unit_price_cents))
                       FROM public.std_return_lines rl
                       JOIN public.std_returns r
                         ON r.return_id = rl.return_id AND r.tenant_id = rl.tenant_id
                       JOIN public.std_products sp
                         ON sp.product_id = rl.product_id AND sp.tenant_id = p_tenant_id
                      WHERE r.tenant_id = p_tenant_id
                        AND COALESCE(r.is_reversal, FALSE) = FALSE
                        AND r.business_date BETWEEN v_base_s AND v_base_e
                        AND sp.sku = v_sku
                        AND NOT EXISTS (
                            SELECT 1 FROM public.std_returns rrv
                             WHERE rrv.tenant_id = r.tenant_id AND rrv.is_reversal = TRUE
                               AND rrv.original_doc_id = r.return_id
                               AND rrv.business_date BETWEEN v_base_s AND v_base_e
                        )), 0
                ) INTO v_base_v;
                SELECT COALESCE(
                    (SELECT SUM(ROUND(l.trade_qty * l.trade_unit_price_cents))
                       FROM public.std_sales_order_lines l
                       JOIN public.std_sales_orders o
                         ON o.order_id = l.order_id AND o.tenant_id = l.tenant_id
                       JOIN public.std_products sp
                         ON sp.product_id = l.product_id AND sp.tenant_id = p_tenant_id
                      WHERE o.tenant_id = p_tenant_id AND o.order_status = 'confirmed'
                        AND COALESCE(o.is_reversal, FALSE) = FALSE
                        AND o.business_date BETWEEN v_obs_s AND v_as_of
                        AND sp.sku = v_sku
                        AND NOT EXISTS (
                            SELECT 1 FROM public.std_sales_orders rv
                             WHERE rv.tenant_id = o.tenant_id AND rv.is_reversal = TRUE
                               AND rv.original_doc_id = o.order_id
                               AND rv.business_date BETWEEN v_obs_s AND v_as_of
                        )), 0
                ) - COALESCE(
                    (SELECT SUM(ROUND(rl.trade_qty * rl.trade_unit_price_cents))
                       FROM public.std_return_lines rl
                       JOIN public.std_returns r
                         ON r.return_id = rl.return_id AND r.tenant_id = rl.tenant_id
                       JOIN public.std_products sp
                         ON sp.product_id = rl.product_id AND sp.tenant_id = p_tenant_id
                      WHERE r.tenant_id = p_tenant_id
                        AND COALESCE(r.is_reversal, FALSE) = FALSE
                        AND r.business_date BETWEEN v_obs_s AND v_as_of
                        AND sp.sku = v_sku
                        AND NOT EXISTS (
                            SELECT 1 FROM public.std_returns rrv
                             WHERE rrv.tenant_id = r.tenant_id AND rrv.is_reversal = TRUE
                               AND rrv.original_doc_id = r.return_id
                               AND rrv.business_date BETWEEN v_obs_s AND v_as_of
                        )), 0
                ) INTO v_obs_v;
            ELSE
                SELECT COALESCE(
                    (SELECT SUM(ROUND(l.trade_qty * l.trade_unit_price_cents))
                       FROM public.std_sales_order_lines l
                       JOIN public.std_sales_orders o
                         ON o.order_id = l.order_id AND o.tenant_id = l.tenant_id
                      WHERE o.tenant_id = p_tenant_id AND o.order_status = 'confirmed'
                        AND COALESCE(o.is_reversal, FALSE) = FALSE
                        AND o.business_date BETWEEN v_base_s AND v_base_e
                        AND NOT EXISTS (
                            SELECT 1 FROM public.std_sales_orders rv
                             WHERE rv.tenant_id = o.tenant_id AND rv.is_reversal = TRUE
                               AND rv.original_doc_id = o.order_id
                               AND rv.business_date BETWEEN v_base_s AND v_base_e
                        )
                        AND (
                            v_eff_bc IS NULL
                            OR o.billing_customer_id = v_eff_bc
                            OR o.delivery_store_id = v_eff_bc
                            OR EXISTS (
                                SELECT 1 FROM public.std_customers c
                                 WHERE c.tenant_id = p_tenant_id
                                   AND c.customer_id = COALESCE(
                                       o.delivery_store_id, o.billing_customer_id
                                   )
                                   AND COALESCE(c.billing_customer_id, c.customer_id) = v_eff_bc
                            )
                        )), 0
                ) - COALESCE(
                    (SELECT SUM(COALESCE(
                        r.header_return_amount_cents,
                        (SELECT SUM(ROUND(rl.trade_qty * rl.trade_unit_price_cents))
                           FROM public.std_return_lines rl
                          WHERE rl.return_id = r.return_id AND rl.tenant_id = r.tenant_id),
                        0))
                       FROM public.std_returns r
                      WHERE r.tenant_id = p_tenant_id
                        AND COALESCE(r.is_reversal, FALSE) = FALSE
                        AND r.business_date BETWEEN v_base_s AND v_base_e
                        AND NOT EXISTS (
                            SELECT 1 FROM public.std_returns rrv
                             WHERE rrv.tenant_id = r.tenant_id AND rrv.is_reversal = TRUE
                               AND rrv.original_doc_id = r.return_id
                               AND rrv.business_date BETWEEN v_base_s AND v_base_e
                        )
                        AND (
                            v_eff_bc IS NULL
                            OR r.customer_id = v_eff_bc
                            OR EXISTS (
                                SELECT 1 FROM public.std_customers c
                                 WHERE c.tenant_id = p_tenant_id AND c.customer_id = r.customer_id
                                   AND COALESCE(c.billing_customer_id, c.customer_id) = v_eff_bc
                            )
                        )), 0
                ) INTO v_base_v;
                SELECT COALESCE(
                    (SELECT SUM(ROUND(l.trade_qty * l.trade_unit_price_cents))
                       FROM public.std_sales_order_lines l
                       JOIN public.std_sales_orders o
                         ON o.order_id = l.order_id AND o.tenant_id = l.tenant_id
                      WHERE o.tenant_id = p_tenant_id AND o.order_status = 'confirmed'
                        AND COALESCE(o.is_reversal, FALSE) = FALSE
                        AND o.business_date BETWEEN v_obs_s AND v_as_of
                        AND NOT EXISTS (
                            SELECT 1 FROM public.std_sales_orders rv
                             WHERE rv.tenant_id = o.tenant_id AND rv.is_reversal = TRUE
                               AND rv.original_doc_id = o.order_id
                               AND rv.business_date BETWEEN v_obs_s AND v_as_of
                        )
                        AND (
                            v_eff_bc IS NULL
                            OR o.billing_customer_id = v_eff_bc
                            OR o.delivery_store_id = v_eff_bc
                            OR EXISTS (
                                SELECT 1 FROM public.std_customers c
                                 WHERE c.tenant_id = p_tenant_id
                                   AND c.customer_id = COALESCE(
                                       o.delivery_store_id, o.billing_customer_id
                                   )
                                   AND COALESCE(c.billing_customer_id, c.customer_id) = v_eff_bc
                            )
                        )), 0
                ) - COALESCE(
                    (SELECT SUM(COALESCE(
                        r.header_return_amount_cents,
                        (SELECT SUM(ROUND(rl.trade_qty * rl.trade_unit_price_cents))
                           FROM public.std_return_lines rl
                          WHERE rl.return_id = r.return_id AND rl.tenant_id = r.tenant_id),
                        0))
                       FROM public.std_returns r
                      WHERE r.tenant_id = p_tenant_id
                        AND COALESCE(r.is_reversal, FALSE) = FALSE
                        AND r.business_date BETWEEN v_obs_s AND v_as_of
                        AND NOT EXISTS (
                            SELECT 1 FROM public.std_returns rrv
                             WHERE rrv.tenant_id = r.tenant_id AND rrv.is_reversal = TRUE
                               AND rrv.original_doc_id = r.return_id
                               AND rrv.business_date BETWEEN v_obs_s AND v_as_of
                        )
                        AND (
                            v_eff_bc IS NULL
                            OR r.customer_id = v_eff_bc
                            OR EXISTS (
                                SELECT 1 FROM public.std_customers c
                                 WHERE c.tenant_id = p_tenant_id AND c.customer_id = r.customer_id
                                   AND COALESCE(c.billing_customer_id, c.customer_id) = v_eff_bc
                            )
                        )), 0
                ) INTO v_obs_v;
            END IF;
        ELSE
            RAISE EXCEPTION 'Level B direct DB recompute requires verified metric_key'
                USING ERRCODE = 'check_violation';
        END IF;

        IF (p_evidence->>'baseline_value') IS NULL
           OR (p_evidence->>'observed_value') IS NULL
           OR ABS((p_evidence->>'baseline_value')::NUMERIC - COALESCE(v_base_v, 0)) > 0.000001
           OR ABS((p_evidence->>'observed_value')::NUMERIC - COALESCE(v_obs_v, 0)) > 0.000001
        THEN
            RAISE EXCEPTION 'Level B observation values do not match DB recomputation'
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN;
    END IF;

    RAISE EXCEPTION 'unknown verification_level: %', p_vlevel
        USING ERRCODE = 'check_violation';
END;
$$;

-- act_action_records BEFORE UPDATE 守卫：锁不可变列、禁终态回退、绑 closed_by 与 A/B/C 库内核验
CREATE OR REPLACE FUNCTION fn_act_action_records_guard()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
SET row_security = off
AS $$
DECLARE
    v_role TEXT := COALESCE(current_setting('app.role', true), '');
    v_user TEXT := COALESCE(current_setting('app.user_id', true), '');
BEGIN
    IF NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
       OR NEW.signal_id IS DISTINCT FROM OLD.signal_id
       OR NEW.card_id IS DISTINCT FROM OLD.card_id
       OR NEW.selected_option IS DISTINCT FROM OLD.selected_option
       OR NEW.owner_role IS DISTINCT FROM OLD.owner_role
       OR NEW.owner_user_id IS DISTINCT FROM OLD.owner_user_id
       OR NEW.billing_customer_id IS DISTINCT FROM OLD.billing_customer_id
       OR NEW.verification_level IS DISTINCT FROM OLD.verification_level
       OR NEW.due_date IS DISTINCT FROM OLD.due_date
       OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
        RAISE EXCEPTION 'act_action_records immutable columns cannot be modified';
    END IF;

    IF OLD.status IN ('verified_closed', 'rejected', 'expired') THEN
        RAISE EXCEPTION 'terminal action status % cannot be modified', OLD.status;
    END IF;

    IF NEW.status IN ('verified_closed', 'rejected', 'expired') THEN
        IF v_user <> '' AND NEW.closed_by IS DISTINCT FROM v_user THEN
            RAISE EXCEPTION 'closed_by must match session app.user_id';
        END IF;
        IF NEW.status = 'verified_closed' THEN
            PERFORM public.fn_verify_action_evidence_in_db(
                NEW.tenant_id,
                NEW.signal_id,
                NEW.verification_level,
                NEW.billing_customer_id,
                NEW.verification_evidence,
                COALESCE(NEW.closed_by, v_user)
            );
        END IF;
        IF NEW.status = 'expired' THEN
            IF v_role NOT IN ('boss', 'finance', 'admin') THEN
                RAISE EXCEPTION 'role % is not permitted to expire actions', v_role;
            END IF;
            IF NEW.closed_at IS NULL OR NEW.closed_at::date < OLD.due_date THEN
                RAISE EXCEPTION 'action cannot be expired before due_date';
            END IF;
        END IF;
        IF NEW.status = 'rejected' THEN
            IF v_role NOT IN ('boss', 'finance', 'ops', 'scm', 'admin') THEN
                RAISE EXCEPTION 'role % is not permitted to reject actions', v_role;
            END IF;
        END IF;
    END IF;

    NEW.updated_at := now();
    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_act_action_records_guard
    BEFORE UPDATE ON act_action_records
    FOR EACH ROW
    EXECUTE FUNCTION fn_act_action_records_guard();
ALTER TABLE act_action_records ENABLE ALWAYS TRIGGER trg_act_action_records_guard;

ALTER TABLE act_action_records ENABLE ROW LEVEL SECURITY;
ALTER TABLE act_action_records FORCE ROW LEVEL SECURITY;

CREATE POLICY rls_act_action_records_tenant ON act_action_records
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

CREATE POLICY rls_act_action_records_role_scope ON act_action_records
    AS RESTRICTIVE
    USING (
        (
            current_user = 'smb_staff'
            AND (
                current_setting('app.role', true) IN ('boss', 'finance', 'admin')
                OR (current_setting('app.role', true) = 'ops' AND owner_role = 'ops')
                OR (current_setting('app.role', true) = 'scm' AND owner_role = 'scm')
            )
        )
        OR (
            current_user = 'smb_sales'
            AND current_setting('app.role', true) = 'sales'
            AND owner_role = 'sales'
            AND owner_user_id = current_setting('app.user_id', true)
        )
    )
    WITH CHECK (
        current_user = 'smb_staff'
        AND (
            current_setting('app.role', true) IN ('boss', 'finance', 'admin')
            OR (current_setting('app.role', true) = 'ops' AND owner_role = 'ops')
            OR (current_setting('app.role', true) = 'scm' AND owner_role = 'scm')
        )
    );

-- 4) SECURITY DEFINER 受控函数（pg_catalog 优先 + 全表 schema 限定防 pg_temp 劫持）
-- 4a) 职员专用跨角色信号关闭函数（仅授权 smb_staff，从 ACL 根除 smb_sales 提权）
CREATE OR REPLACE FUNCTION fn_sync_signal_closure_if_no_open_actions(
    p_tenant_id TEXT,
    p_signal_id BIGINT
)
RETURNS TABLE(remaining_open BIGINT, signal_closed BOOLEAN)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
SET row_security = off
AS $$
DECLARE
    v_tenant       TEXT := COALESCE(current_setting('app.tenant_id', true), '');
    v_role         TEXT := COALESCE(current_setting('app.role', true), '');
    v_user         TEXT := COALESCE(current_setting('app.user_id', true), '');
    v_sig_code     TEXT;
    v_rem          BIGINT := 0;
    v_verified_cnt BIGINT := 0;
    v_closed       BOOLEAN := FALSE;
    v_allowed      BOOLEAN := FALSE;
BEGIN
    IF v_tenant = '' OR v_tenant <> p_tenant_id THEN
        RAISE EXCEPTION 'tenant context mismatch';
    END IF;

    SELECT signal_code
      INTO v_sig_code
      FROM public.sig_signal_events
     WHERE tenant_id = p_tenant_id
       AND signal_id = p_signal_id;

    SELECT COUNT(*) FILTER (WHERE status IN ('open', 'in_progress')),
           COUNT(*) FILTER (WHERE status = 'verified_closed')
      INTO v_rem, v_verified_cnt
      FROM public.act_action_records
     WHERE tenant_id = p_tenant_id
       AND signal_id = p_signal_id;

    v_allowed := (
        v_role IN ('boss', 'finance', 'admin')
        OR (
            v_role = 'ops'
            AND v_sig_code IN (
                'S1', 'S2', 'S3', 'S4', 'S5', 'S6',
                'sf_05', 'sf_06', 'leak_detector'
            )
        )
        OR (v_role = 'scm' AND v_sig_code IN ('S1', 'S2', 'sf_03'))
    );

    -- Fable P1-5：必须至少 1 条 verified_closed 才允许自动关闭信号，全 rejected/expired 绝不自动关
    IF v_rem = 0 AND v_verified_cnt >= 1 AND v_allowed AND v_sig_code IS NOT NULL THEN
        UPDATE public.sig_signal_events
           SET status = 'closed',
               closed_at = now(),
               closed_by = NULLIF(v_user, ''),
               updated_at = now()
         WHERE tenant_id = p_tenant_id
           AND signal_id = p_signal_id
           AND status IN ('open', 'acknowledged');
        v_closed := FOUND;
    END IF;

    RETURN QUERY SELECT v_rem, v_closed;
END;
$$;

-- 4b) 职员专用只读未闭环行动计数函数（仅授权 smb_staff，按角色校验信号可见性）
CREATE OR REPLACE FUNCTION fn_count_open_actions_for_signal(
    p_tenant_id TEXT,
    p_signal_id BIGINT
)
RETURNS BIGINT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
SET row_security = off
AS $$
DECLARE
    v_tenant   TEXT := COALESCE(current_setting('app.tenant_id', true), '');
    v_role     TEXT := COALESCE(current_setting('app.role', true), '');
    v_user     TEXT := COALESCE(current_setting('app.user_id', true), '');
    v_sig_code TEXT;
    v_allowed  BOOLEAN := FALSE;
    v_rem      BIGINT := 0;
BEGIN
    IF v_tenant = '' OR v_tenant <> p_tenant_id OR v_user = '' THEN
        RAISE EXCEPTION 'tenant/user context mismatch';
    END IF;
    IF v_role NOT IN ('boss', 'finance', 'admin', 'ops', 'scm') THEN
        RAISE EXCEPTION 'staff role context required for fn_count_open_actions_for_signal';
    END IF;

    SELECT s.signal_code
      INTO v_sig_code
      FROM public.sig_signal_events s
     WHERE s.tenant_id = p_tenant_id
       AND s.signal_id = p_signal_id;

    v_allowed := (
        v_sig_code IS NOT NULL
        AND (
            v_role IN ('boss', 'finance', 'admin')
            OR (
                v_role = 'ops'
                AND v_sig_code IN (
                    'S1', 'S2', 'S3', 'S4', 'S5', 'S6',
                    'sf_05', 'sf_06', 'leak_detector'
                )
            )
            OR (v_role = 'scm' AND v_sig_code IN ('S1', 'S2', 'sf_03'))
        )
    );
    IF NOT v_allowed THEN
        RAISE EXCEPTION 'signal % not visible to staff role %', p_signal_id, v_role;
    END IF;

    SELECT COUNT(*)
      INTO v_rem
      FROM public.act_action_records
     WHERE tenant_id = p_tenant_id
       AND signal_id = p_signal_id
       AND status IN ('open', 'in_progress');
    RETURN v_rem;
END;
$$;

-- 4b-2) 业务员专用只读计数函数（仅授权 smb_sales，恒强制校验 sales 上下文与本人可见性）
CREATE OR REPLACE FUNCTION fn_sales_count_open_actions_for_signal(
    p_tenant_id TEXT,
    p_signal_id BIGINT
)
RETURNS BIGINT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
SET row_security = off
AS $$
DECLARE
    v_tenant TEXT := COALESCE(current_setting('app.tenant_id', true), '');
    v_role   TEXT := COALESCE(current_setting('app.role', true), '');
    v_user   TEXT := COALESCE(current_setting('app.user_id', true), '');
    v_vis    BOOLEAN := FALSE;
    v_rem    BIGINT := 0;
BEGIN
    IF v_tenant = '' OR v_tenant <> p_tenant_id OR v_role <> 'sales' OR v_user = '' THEN
        RAISE EXCEPTION 'sales context required for fn_sales_count_open_actions_for_signal';
    END IF;

    SELECT TRUE
      INTO v_vis
      FROM public.sig_signal_events s
     WHERE s.tenant_id = p_tenant_id
       AND s.signal_id = p_signal_id
       AND s.signal_code IN ('S1', 'S2', 'S3', 'S5', 'S6', 'sf_01')
       AND (
           s.rep_user_id = v_user
           OR EXISTS (
               SELECT 1
                 FROM public.act_action_records a
                WHERE a.tenant_id = s.tenant_id
                  AND a.signal_id = s.signal_id
                  AND a.owner_role = 'sales'
                  AND a.owner_user_id = v_user
           )
           OR (
               s.billing_customer_id IS NOT NULL
               AND EXISTS (
                   SELECT 1
                     FROM public.std_assignments asn
                    WHERE asn.tenant_id = s.tenant_id
                      AND asn.rep_user_id = v_user
                      AND (asn.valid_from IS NULL OR asn.valid_from <= CURRENT_DATE)
                      AND asn.valid_to IS NULL
                      AND (
                          asn.customer_id = s.billing_customer_id
                          OR EXISTS (
                              SELECT 1
                                FROM public.std_customers c
                               WHERE c.tenant_id = s.tenant_id
                                 AND c.customer_id = asn.customer_id
                                 AND c.billing_customer_id = s.billing_customer_id
                          )
                      )
               )
           )
       );
    IF NOT COALESCE(v_vis, FALSE) THEN
        RAISE EXCEPTION 'signal % not visible to sales user %', p_signal_id, v_user;
    END IF;

    SELECT COUNT(*)
      INTO v_rem
      FROM public.act_action_records
     WHERE tenant_id = p_tenant_id
       AND signal_id = p_signal_id
       AND status IN ('open', 'in_progress');
    RETURN v_rem;
END;
$$;

-- 4c) 业务员受控自建行动（强校验片区客户与官方 12 卡核验等级契约，Fable P0-3 / C P1-2）
CREATE OR REPLACE FUNCTION fn_sales_create_own_action(
    p_tenant_id TEXT,
    p_signal_id BIGINT,
    p_card_id TEXT,
    p_selected_option TEXT,
    p_verification_level TEXT,
    p_due_date DATE,
    p_billing_customer_id BIGINT
)
RETURNS BIGINT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
SET row_security = off
AS $$
DECLARE
    v_tenant   TEXT := COALESCE(current_setting('app.tenant_id', true), '');
    v_role     TEXT := COALESCE(current_setting('app.role', true), '');
    v_user     TEXT := COALESCE(current_setting('app.user_id', true), '');
    v_ok       BOOLEAN := FALSE;
    v_sig_code TEXT;
    v_sig_bc   BIGINT;
    v_bc_ok    BOOLEAN := FALSE;
    v_final_bc BIGINT;
    v_act_id   BIGINT;
BEGIN
    IF v_tenant = '' OR v_tenant <> p_tenant_id OR v_role <> 'sales' OR v_user = '' THEN
        RAISE EXCEPTION 'sales context required for fn_sales_create_own_action';
    END IF;

    SELECT TRUE, s.signal_code, s.billing_customer_id
      INTO v_ok, v_sig_code, v_sig_bc
      FROM public.sig_signal_events s
     WHERE s.tenant_id = p_tenant_id
       AND s.signal_id = p_signal_id
       AND s.status = 'open'
       AND s.signal_code IN ('S1', 'S2', 'S3', 'S5', 'S6', 'sf_01')
       AND (
           s.rep_user_id = v_user
           OR (
               s.billing_customer_id IS NOT NULL
               AND EXISTS (
                   SELECT 1
                     FROM public.std_assignments a
                    WHERE a.tenant_id = s.tenant_id
                      AND a.rep_user_id = v_user
                      AND (a.valid_from IS NULL OR a.valid_from <= CURRENT_DATE)
                      AND a.valid_to IS NULL
                      AND (
                          a.customer_id = s.billing_customer_id
                          OR EXISTS (
                              SELECT 1
                                FROM public.std_customers c
                               WHERE c.tenant_id = s.tenant_id
                                 AND c.customer_id = a.customer_id
                                 AND c.billing_customer_id = s.billing_customer_id
                          )
                      )
               )
           )
       );

    IF NOT COALESCE(v_ok, FALSE) THEN
        RAISE EXCEPTION 'signal % is not accessible or not open for sales user %',
            p_signal_id, v_user;
    END IF;

    IF NOT (
        (p_card_id = 'SC-01' AND v_sig_code = 'S1'
            AND p_verification_level = 'A_direct_erp_doc')
        OR (p_card_id = 'SC-02' AND v_sig_code = 'S2'
            AND p_verification_level = 'A_direct_erp_doc')
        OR (p_card_id = 'SC-03' AND v_sig_code = 'S3'
            AND p_verification_level = 'B_indirect_observation')
        OR (p_card_id = 'SC-04' AND v_sig_code = 'S4'
            AND p_verification_level = 'A_direct_erp_doc')
        OR (p_card_id = 'SC-05' AND v_sig_code = 'S5'
            AND p_verification_level = 'B_indirect_observation')
        OR (p_card_id = 'SC-06' AND v_sig_code = 'S6'
            AND p_verification_level = 'B_indirect_observation')
        OR (p_card_id = 'SC-07' AND v_sig_code = 'sf_01'
            AND p_verification_level = 'A_direct_erp_doc')
        OR (p_card_id = 'SC-08' AND v_sig_code = 'sf_02'
            AND p_verification_level = 'A_direct_erp_doc')
        OR (p_card_id = 'SC-09' AND v_sig_code = 'sf_03'
            AND p_verification_level = 'A_direct_erp_doc')
        OR (p_card_id = 'SC-10' AND v_sig_code = 'sf_04'
            AND p_verification_level = 'A_direct_erp_doc')
        OR (p_card_id = 'SC-11' AND v_sig_code = 'sf_05'
            AND p_verification_level = 'A_direct_erp_doc')
        OR (p_card_id = 'SC-12' AND v_sig_code = 'sf_06'
            AND p_verification_level = 'A_direct_erp_doc')
    ) THEN
        RAISE EXCEPTION
            'card_id % / signal % / verification_level % violates strategy card contract',
            p_card_id, v_sig_code, p_verification_level;
    END IF;

    IF v_sig_bc IS NOT NULL THEN
        IF p_billing_customer_id IS NOT NULL AND p_billing_customer_id <> v_sig_bc THEN
            RAISE EXCEPTION 'billing_customer_id % does not match signal customer %',
                p_billing_customer_id, v_sig_bc;
        END IF;
        v_final_bc := v_sig_bc;
    ELSIF p_billing_customer_id IS NOT NULL THEN
        SELECT EXISTS (
            SELECT 1
              FROM public.std_assignments a
             WHERE a.tenant_id = p_tenant_id
               AND a.rep_user_id = v_user
               AND (a.valid_from IS NULL OR a.valid_from <= CURRENT_DATE)
               AND a.valid_to IS NULL
               AND (
                   a.customer_id = p_billing_customer_id
                   OR EXISTS (
                       SELECT 1
                         FROM public.std_customers c
                        WHERE c.tenant_id = p_tenant_id
                          AND c.customer_id = a.customer_id
                          AND c.billing_customer_id = p_billing_customer_id
                   )
               )
        ) INTO v_bc_ok;
        IF NOT v_bc_ok THEN
            RAISE EXCEPTION 'billing_customer_id % is not assigned to sales user %',
                p_billing_customer_id, v_user;
        END IF;
        v_final_bc := p_billing_customer_id;
    ELSE
        v_final_bc := NULL;
    END IF;

    INSERT INTO public.act_action_records (
        tenant_id, signal_id, card_id, selected_option,
        owner_role, owner_user_id, billing_customer_id,
        status, verification_level, due_date
    ) VALUES (
        p_tenant_id, p_signal_id, p_card_id, p_selected_option,
        'sales', v_user, v_final_bc,
        'open', p_verification_level, p_due_date
    )
    RETURNING action_id INTO v_act_id;

    RETURN v_act_id;
END;
$$;

-- 4d) 业务员受控更新行动（UPDATE 自动触发 BEFORE UPDATE 守卫执行 A/B/C 三级真实库内核验）
CREATE OR REPLACE FUNCTION fn_sales_update_own_action(
    p_tenant_id TEXT,
    p_action_id BIGINT,
    p_new_status TEXT,
    p_evidence JSONB
)
RETURNS BIGINT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
SET row_security = off
AS $$
DECLARE
    v_tenant TEXT := COALESCE(current_setting('app.tenant_id', true), '');
    v_role   TEXT := COALESCE(current_setting('app.role', true), '');
    v_user   TEXT := COALESCE(current_setting('app.user_id', true), '');
    v_cur_st TEXT;
    v_id     BIGINT;
BEGIN
    IF v_tenant = '' OR v_tenant <> p_tenant_id OR v_role <> 'sales' OR v_user = '' THEN
        RAISE EXCEPTION 'sales context required for fn_sales_update_own_action';
    END IF;
    IF p_new_status NOT IN ('in_progress', 'verified_closed') THEN
        RAISE EXCEPTION 'sales role may only set in_progress or verified_closed';
    END IF;

    SELECT a.status
      INTO v_cur_st
      FROM public.act_action_records a
     WHERE a.tenant_id = p_tenant_id
       AND a.action_id = p_action_id
       AND a.owner_role = 'sales'
       AND a.owner_user_id = v_user
       FOR UPDATE;

    IF v_cur_st IS NULL THEN
        RAISE EXCEPTION 'action % not found or not owned by sales user %', p_action_id, v_user;
    END IF;
    IF v_cur_st IN ('verified_closed', 'rejected', 'expired') THEN
        RAISE EXCEPTION 'terminal action status % cannot be modified', v_cur_st;
    END IF;

    UPDATE public.act_action_records
       SET status = p_new_status,
           verification_evidence = p_evidence,
           closed_at = CASE WHEN p_new_status = 'verified_closed' THEN now() ELSE closed_at END,
           closed_by = CASE WHEN p_new_status = 'verified_closed' THEN v_user ELSE closed_by END,
           updated_at = now()
     WHERE tenant_id = p_tenant_id
       AND action_id = p_action_id
       AND owner_role = 'sales'
       AND owner_user_id = v_user
    RETURNING action_id INTO v_id;

    RETURN v_id;
END;
$$;

-- 5) 严格最小权限：撤销物理 DELETE；业务员无直接表写权且仅能调 sales 专用受控函数
REVOKE ALL ON sig_signal_events, act_action_records FROM PUBLIC, smb_staff, smb_sales;
GRANT SELECT, INSERT, UPDATE ON sig_signal_events TO smb_staff;
GRANT SELECT, INSERT, UPDATE ON act_action_records TO smb_staff;
GRANT USAGE, SELECT ON SEQUENCE sig_signal_events_signal_id_seq TO smb_staff;
GRANT USAGE, SELECT ON SEQUENCE act_action_records_action_id_seq TO smb_staff;

GRANT SELECT ON sig_signal_events TO smb_sales;
GRANT SELECT ON act_action_records TO smb_sales;

REVOKE ALL ON FUNCTION fn_verify_action_evidence_in_db(
    TEXT, BIGINT, TEXT, BIGINT, JSONB, TEXT
) FROM PUBLIC, smb_staff, smb_sales;

REVOKE ALL ON FUNCTION fn_sync_signal_closure_if_no_open_actions(TEXT, BIGINT)
    FROM PUBLIC, smb_sales;
GRANT EXECUTE ON FUNCTION fn_sync_signal_closure_if_no_open_actions(TEXT, BIGINT)
    TO smb_staff;

REVOKE ALL ON FUNCTION fn_count_open_actions_for_signal(TEXT, BIGINT)
    FROM PUBLIC, smb_sales;
GRANT EXECUTE ON FUNCTION fn_count_open_actions_for_signal(TEXT, BIGINT)
    TO smb_staff;

REVOKE ALL ON FUNCTION fn_sales_count_open_actions_for_signal(TEXT, BIGINT)
    FROM PUBLIC, smb_staff;
GRANT EXECUTE ON FUNCTION fn_sales_count_open_actions_for_signal(TEXT, BIGINT)
    TO smb_sales;

REVOKE ALL ON FUNCTION fn_sales_create_own_action(
    TEXT, BIGINT, TEXT, TEXT, TEXT, DATE, BIGINT
) FROM PUBLIC, smb_staff;
GRANT EXECUTE ON FUNCTION fn_sales_create_own_action(
    TEXT, BIGINT, TEXT, TEXT, TEXT, DATE, BIGINT
) TO smb_sales;

REVOKE ALL ON FUNCTION fn_sales_update_own_action(TEXT, BIGINT, TEXT, JSONB)
    FROM PUBLIC, smb_staff;
GRANT EXECUTE ON FUNCTION fn_sales_update_own_action(TEXT, BIGINT, TEXT, JSONB) TO smb_sales;
"""

_DOWNGRADE_SQL = """
DROP FUNCTION IF EXISTS fn_sales_update_own_action(TEXT, BIGINT, TEXT, JSONB);
DROP FUNCTION IF EXISTS fn_sales_create_own_action(TEXT, BIGINT, TEXT, TEXT, TEXT, DATE, BIGINT);
DROP FUNCTION IF EXISTS fn_sales_count_open_actions_for_signal(TEXT, BIGINT);
DROP FUNCTION IF EXISTS fn_count_open_actions_for_signal(TEXT, BIGINT);
DROP FUNCTION IF EXISTS fn_sync_signal_closure_if_no_open_actions(TEXT, BIGINT);
DROP TABLE IF EXISTS act_action_records CASCADE;
DROP FUNCTION IF EXISTS fn_act_action_records_guard();
DROP FUNCTION IF EXISTS fn_verify_action_evidence_in_db(TEXT, BIGINT, TEXT, BIGINT, JSONB, TEXT);
DROP FUNCTION IF EXISTS fn_act_action_records_insert_guard();
DROP TABLE IF EXISTS sig_signal_events CASCADE;
DROP FUNCTION IF EXISTS fn_sig_signal_events_guard();
DROP FUNCTION IF EXISTS fn_sig_signal_events_insert_guard();
DROP INDEX IF EXISTS ix_fin_ledger_campaign;
DROP INDEX IF EXISTS ix_fin_ledger_voucher;
ALTER TABLE fin_fee_ledger
    DROP COLUMN IF EXISTS subsidy_already_in_book_cost,
    DROP COLUMN IF EXISTS is_shared_ka_fee,
    DROP COLUMN IF EXISTS invoice_discount_type,
    DROP COLUMN IF EXISTS campaign_id,
    DROP COLUMN IF EXISTS lifecycle_state,
    DROP COLUMN IF EXISTS unique_offset_target,
    DROP COLUMN IF EXISTS voucher_amount_cents,
    DROP COLUMN IF EXISTS voucher_no;
"""


def upgrade() -> None:
    op.execute(_UPGRADE_SQL)


def downgrade() -> None:
    op.execute(_DOWNGRADE_SQL)
