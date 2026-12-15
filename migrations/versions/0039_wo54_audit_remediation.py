"""WO-54 Wave 1 审计修复迁移：改密吊销 PAT、业务员客户维度 RLS、行动客户绑定与时间锚点加固。

1. [W1-02] 自助改密函数 fn_auth_change_own_password 同步吊销该员工全部活跃只读 API Token；
2. [W1-05] std_assignments 收紧本人归属映射；新增 fn_sales_visible_customer_dim_ids() 并给
   std_customers 增加 smb_sales 片区分片 RESTRICTIVE 策略（兼容连锁总部开票/父级门店 JOIN）；
3. [W4-04/W4-05] act_action_records INSERT/UPDATE 守卫强绑信号结算主体；核验函数改为信号
   结算主体优先、拒绝 Level B 观测截数日早于行动创建日，并将 Level A 单据下界锚定服务端当日；
4. [W3-04] fin_fee_ledger 增加净价开票防双计 DB CHECK 约束。
"""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa
from alembic import op
from alembic.script import ScriptDirectory

revision = "0039_wo54_audit_remediation"
down_revision = "0038_audit_remediation"
branch_labels = None
depends_on = None

_SHANGHAI_TODAY = "(CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Shanghai')::date"

_PASSWORD_FN_ORIGINAL_SQL = """
CREATE OR REPLACE FUNCTION fn_auth_change_own_password(
    p_user_pk           BIGINT,
    p_new_password_hash TEXT,
    p_keep_token_hash   TEXT DEFAULT ''
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_updated INTEGER := 0;
BEGIN
    UPDATE sys_users
    SET password_hash = p_new_password_hash,
        must_change_password = FALSE,
        updated_at = now()
    WHERE user_pk = p_user_pk
      AND is_active = TRUE;
    GET DIAGNOSTICS v_updated = ROW_COUNT;
    IF v_updated = 0 THEN
        RETURN FALSE;
    END IF;

    UPDATE sys_sessions
    SET revoked_at = now(), revoke_reason = 'password_changed'
    WHERE user_pk = p_user_pk
      AND revoked_at IS NULL
      AND (COALESCE(p_keep_token_hash, '') = '' OR token_hash <> p_keep_token_hash);

    RETURN TRUE;
END;
$$;
REVOKE ALL ON FUNCTION fn_auth_change_own_password(BIGINT, TEXT, TEXT)
    FROM PUBLIC, smb_app, smb_sales;
GRANT EXECUTE ON FUNCTION fn_auth_change_own_password(BIGINT, TEXT, TEXT) TO smb_staff;
"""

_PASSWORD_FN_UPGRADE_SQL = """
CREATE OR REPLACE FUNCTION fn_auth_change_own_password(
    p_user_pk           BIGINT,
    p_new_password_hash TEXT,
    p_keep_token_hash   TEXT DEFAULT ''
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_updated INTEGER := 0;
BEGIN
    UPDATE sys_users
    SET password_hash = p_new_password_hash,
        must_change_password = FALSE,
        updated_at = now()
    WHERE user_pk = p_user_pk
      AND is_active = TRUE;
    GET DIAGNOSTICS v_updated = ROW_COUNT;
    IF v_updated = 0 THEN
        RETURN FALSE;
    END IF;

    UPDATE sys_sessions
    SET revoked_at = now(), revoke_reason = 'password_changed'
    WHERE user_pk = p_user_pk
      AND revoked_at IS NULL
      AND (COALESCE(p_keep_token_hash, '') = '' OR token_hash <> p_keep_token_hash);

    UPDATE sys_api_tokens
    SET revoked_at = now(), revoked_reason = 'password_changed'
    WHERE user_pk = p_user_pk
      AND revoked_at IS NULL;

    RETURN TRUE;
END;
$$;
REVOKE ALL ON FUNCTION fn_auth_change_own_password(BIGINT, TEXT, TEXT)
    FROM PUBLIC, smb_app, smb_sales;
GRANT EXECUTE ON FUNCTION fn_auth_change_own_password(BIGINT, TEXT, TEXT) TO smb_staff;
"""

_CUSTOMER_DIM_FN_SQL = """
CREATE OR REPLACE FUNCTION fn_sales_visible_customer_dim_ids()
RETURNS SETOF BIGINT
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public, pg_temp
ROWS 500
AS $$
    WITH visible_customers AS MATERIALIZED (
        SELECT visible_id AS customer_id
        FROM fn_sales_visible_customer_ids() AS visible_id
    ),
    visible_orders AS MATERIALIZED (
        SELECT o.billing_customer_id, o.delivery_store_id
        FROM std_sales_orders o
        WHERE o.tenant_id = current_setting('app.tenant_id', true)
          AND o.order_id IN (SELECT fn_sales_visible_order_ids())
    )
    SELECT customer_id FROM (
        SELECT vc.customer_id
        FROM visible_customers vc
        UNION
        SELECT c.parent_hq_id
        FROM std_customers c
        JOIN visible_customers vc ON vc.customer_id = c.customer_id
        WHERE c.tenant_id = current_setting('app.tenant_id', true)
          AND c.parent_hq_id IS NOT NULL
        UNION
        SELECT vo.billing_customer_id
        FROM visible_orders vo
        WHERE vo.billing_customer_id IS NOT NULL
        UNION
        SELECT vo.delivery_store_id
        FROM visible_orders vo
        WHERE vo.delivery_store_id IS NOT NULL
    ) dims
    WHERE customer_id IS NOT NULL;
$$;
REVOKE ALL ON FUNCTION fn_sales_visible_customer_dim_ids() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION fn_sales_visible_customer_dim_ids() TO smb_sales;
"""

_ASSIGNMENTS_POLICY_UPGRADE_SQL = f"""
DROP POLICY IF EXISTS rls_std_assignments_sales_source ON std_assignments;
CREATE POLICY rls_std_assignments_sales_source ON std_assignments
    AS RESTRICTIVE
    FOR SELECT
    TO smb_sales
    USING (
        current_user = 'smb_sales'
        AND current_setting('app.role', true) = 'sales'
        AND COALESCE(current_setting('app.user_id', true), '') <> ''
        AND rep_user_id = current_setting('app.user_id', true)
        AND assignment_source IN ('erp_master', 'admin_grant')
        AND valid_from <= {_SHANGHAI_TODAY}
        AND (valid_to IS NULL OR valid_to >= {_SHANGHAI_TODAY})
    );
"""

_ASSIGNMENTS_POLICY_0029_SQL = f"""
DROP POLICY IF EXISTS rls_std_assignments_sales_source ON std_assignments;
CREATE POLICY rls_std_assignments_sales_source ON std_assignments
    AS RESTRICTIVE
    FOR SELECT
    TO smb_sales
    USING (
        current_user = 'smb_sales'
        AND current_setting('app.role', true) = 'sales'
        AND assignment_source IN ('erp_master', 'admin_grant')
        AND valid_from <= {_SHANGHAI_TODAY}
        AND (valid_to IS NULL OR valid_to >= {_SHANGHAI_TODAY})
    );
"""

_CUSTOMERS_POLICY_SQL = """
DROP POLICY IF EXISTS rls_std_customers_sales_dim ON std_customers;
CREATE POLICY rls_std_customers_sales_dim ON std_customers
    AS RESTRICTIVE
    FOR SELECT
    TO smb_sales
    USING (
        current_user = 'smb_sales'
        AND current_setting('app.role', true) = 'sales'
        AND customer_id IN (SELECT fn_sales_visible_customer_dim_ids())
    );
"""

_INSERT_GUARD_UPGRADE_SQL = """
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
    v_sig_etype TEXT;
    v_sig_eid  TEXT;
    v_sig_bc   BIGINT;
    v_official BOOLEAN := FALSE;
BEGIN
    IF NEW.status <> 'open'
       OR NEW.closed_at IS NOT NULL
       OR NEW.closed_by IS NOT NULL
       OR NEW.verification_evidence <> '{}'::jsonb THEN
        RAISE EXCEPTION 'new action records must start in open status with empty evidence';
    END IF;

    IF v_role <> '' AND NEW.created_at < now() - INTERVAL '5 minutes' THEN
        RAISE EXCEPTION 'new action created_at cannot be backdated'
            USING ERRCODE = 'check_violation';
    END IF;

    IF v_role = 'finance' AND NEW.owner_role = 'sales' THEN
        RAISE EXCEPTION 'finance role cannot assign actions to sales role'
            USING ERRCODE = 'check_violation';
    END IF;

    SELECT s.signal_code, s.entity_type, s.entity_id, s.billing_customer_id
      INTO v_sig_code, v_sig_etype, v_sig_eid, v_sig_bc
      FROM public.sig_signal_events s
     WHERE s.tenant_id = NEW.tenant_id
       AND s.signal_id = NEW.signal_id;

    IF v_sig_code IS NULL THEN
        RAISE EXCEPTION 'referenced signal % not found for tenant', NEW.signal_id;
    END IF;

    IF v_sig_bc IS NOT NULL
       AND NEW.billing_customer_id IS NOT NULL
       AND NEW.billing_customer_id <> v_sig_bc THEN
        RAISE EXCEPTION
            'action billing_customer_id % must match signal billing_customer_id % or be NULL',
            NEW.billing_customer_id, v_sig_bc
            USING ERRCODE = 'check_violation';
    END IF;

    IF v_sig_bc IS NULL
       AND COALESCE(v_sig_etype, '') <> 'customer'
       AND NEW.billing_customer_id IS NOT NULL THEN
        RAISE EXCEPTION
            'non-customer signal % (entity_type %) forbids arbitrary action billing_customer_id %',
            NEW.signal_id, COALESCE(v_sig_etype, ''), NEW.billing_customer_id
            USING ERRCODE = 'check_violation';
    END IF;

    IF v_sig_bc IS NULL
       AND v_sig_etype = 'customer'
       AND NEW.billing_customer_id IS NOT NULL THEN
        IF COALESCE(v_sig_eid, '') !~ '^\\d+$' THEN
            RAISE EXCEPTION
                'customer signal % non-numeric entity_id % forbids billing_customer_id %',
                NEW.signal_id, COALESCE(v_sig_eid, ''), NEW.billing_customer_id
                USING ERRCODE = 'check_violation';
        ELSIF NEW.billing_customer_id <> v_sig_eid::BIGINT THEN
            RAISE EXCEPTION
                'action billing_customer_id % must match customer signal entity_id %',
                NEW.billing_customer_id, v_sig_eid
                USING ERRCODE = 'check_violation';
        END IF;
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
"""

_FIN_CONSTRAINT_SQL = """
ALTER TABLE fin_fee_ledger
    DROP CONSTRAINT IF EXISTS ck_fin_fee_ledger_no_subsidy_double_count,
    ADD CONSTRAINT ck_fin_fee_ledger_no_subsidy_double_count
        CHECK (
            NOT (
                COALESCE(subsidy_already_in_book_cost, FALSE)
                AND (
                    COALESCE(confirmed_comp_cents, 0) > 0
                    OR unique_offset_target = 'split_by_voucher_evidence'
                )
            )
        );
"""


def _script_modules() -> tuple[Any, Any]:
    cfg = op.get_context().config
    assert cfg is not None
    scripts = ScriptDirectory.from_config(cfg)
    mod_0014 = scripts.get_revision("v2_0014").module
    mod_0038 = scripts.get_revision("0038_audit_remediation").module
    return mod_0014, mod_0038


def _build_verify_fn_sql(base_sql: str) -> str:
    old_binding = """    v_eff_bc := COALESCE(
        p_bc,
        v_sig_bc,
        CASE
            WHEN v_sig_etype = 'customer' AND COALESCE(v_sig_eid, '') ~ '^\\d+$'
            THEN v_sig_eid::BIGINT
            ELSE NULL
        END
    );
    v_sku := CASE
        WHEN v_eff_bc IS NULL AND v_sig_etype = 'product' AND COALESCE(v_sig_eid, '') <> ''
        THEN v_sig_eid
        ELSE NULL
    END;"""
    new_binding = """    v_eff_bc := CASE
        WHEN v_sig_bc IS NOT NULL THEN v_sig_bc
        WHEN v_sig_etype = 'customer' AND COALESCE(v_sig_eid, '') ~ '^\\d+$'
        THEN v_sig_eid::BIGINT
        ELSE NULL
    END;
    v_sku := CASE
        WHEN v_sig_bc IS NULL AND v_sig_etype = 'product' AND COALESCE(v_sig_eid, '') <> ''
        THEN v_sig_eid
        ELSE NULL
    END;"""
    if old_binding not in base_sql:
        raise RuntimeError("0039 迁移构建失败：未匹配到 0038 的结算主体绑定片段")
    sql = base_sql.replace(old_binding, new_binding, 1)

    old_min_dt = "        v_min_dt := v_ver_dt - 30;"
    new_min_dt = """        v_min_dt := GREATEST(v_ver_dt - 30, v_today - 30);
        IF v_doc_type <> 'policy'
           AND v_created_dt IS NOT NULL
           AND v_created_dt <= v_ver_dt THEN
            v_min_dt := GREATEST(v_min_dt, v_created_dt);
        END IF;"""
    if old_min_dt not in sql:
        raise RuntimeError("0039 迁移构建失败：未匹配到 0038 的 Level A 单据下界片段")
    sql = sql.replace(old_min_dt, new_min_dt, 1)

    level_b_window = """        IF v_as_of > v_today OR v_as_of < v_today - 30 THEN
            RAISE EXCEPTION
                'Level B as_of_date % out of server window '
                '[Asia/Shanghai today-30, Asia/Shanghai today]',
                v_as_of
                USING ERRCODE = 'check_violation';
        END IF;"""
    level_b_window_new = (
        level_b_window
        + """

        v_obs_s := v_as_of - (v_win - 1);
        IF v_created_dt IS NOT NULL AND v_obs_s < v_created_dt THEN
            RAISE EXCEPTION
                'Level B observation start % is earlier than action/signal creation date %',
                v_obs_s, v_created_dt
                USING ERRCODE = 'check_violation';
        END IF;"""
    )
    if level_b_window not in sql:
        raise RuntimeError("0039 迁移构建失败：未匹配到 0038 的 Level B 时间窗片段")
    sql = sql.replace(level_b_window, level_b_window_new, 1)
    return sql


def _build_action_guard_sql(base_sql: str) -> str:
    old_decl = """DECLARE
    v_role TEXT := COALESCE(current_setting('app.role', true), '');
    v_user TEXT := COALESCE(current_setting('app.user_id', true), '');
BEGIN"""
    new_decl = """DECLARE
    v_role      TEXT := COALESCE(current_setting('app.role', true), '');
    v_user      TEXT := COALESCE(current_setting('app.user_id', true), '');
    v_sig_etype TEXT;
    v_sig_eid   TEXT;
    v_sig_bc    BIGINT;
BEGIN
    -- 仅在核销结案或修改绑定客户时校验客户一致性，避免阻断历史遗留错绑行动的驳回/过期/跟进流转
    IF NEW.status = 'verified_closed'
       OR NEW.billing_customer_id IS DISTINCT FROM OLD.billing_customer_id THEN
        SELECT s.entity_type, s.entity_id, s.billing_customer_id
          INTO v_sig_etype, v_sig_eid, v_sig_bc
          FROM public.sig_signal_events s
         WHERE s.tenant_id = NEW.tenant_id
           AND s.signal_id = NEW.signal_id;
        IF v_sig_bc IS NOT NULL
           AND NEW.billing_customer_id IS NOT NULL
           AND NEW.billing_customer_id <> v_sig_bc THEN
            RAISE EXCEPTION
                'action billing_customer_id % must match signal billing_customer_id % or be NULL',
                NEW.billing_customer_id, v_sig_bc
                USING ERRCODE = 'check_violation';
        END IF;
        IF v_sig_bc IS NULL
           AND COALESCE(v_sig_etype, '') <> 'customer'
           AND NEW.billing_customer_id IS NOT NULL THEN
            RAISE EXCEPTION
                'non-customer signal % (%) forbids arbitrary action billing_customer_id %',
                NEW.signal_id, COALESCE(v_sig_etype, ''), NEW.billing_customer_id
                USING ERRCODE = 'check_violation';
        END IF;
        IF v_sig_bc IS NULL
           AND v_sig_etype = 'customer'
           AND NEW.billing_customer_id IS NOT NULL THEN
            IF COALESCE(v_sig_eid, '') !~ '^\\d+$' THEN
                RAISE EXCEPTION
                    'customer signal % non-numeric entity_id % forbids billing_customer_id %',
                    NEW.signal_id, COALESCE(v_sig_eid, ''), NEW.billing_customer_id
                    USING ERRCODE = 'check_violation';
            ELSIF NEW.billing_customer_id <> v_sig_eid::BIGINT THEN
                RAISE EXCEPTION
                    'action billing_customer_id % must match customer signal entity_id %',
                    NEW.billing_customer_id, v_sig_eid
                    USING ERRCODE = 'check_violation';
            END IF;
        END IF;
    END IF;"""
    if old_decl not in base_sql:
        raise RuntimeError("0039 迁移构建失败：未匹配到 0038 的行动更新守卫变量声明片段")
    sql = base_sql.replace(old_decl, new_decl, 1)

    old_verify_call = """        IF NEW.status = 'verified_closed' THEN
            PERFORM public.fn_verify_action_evidence_in_db(
                NEW.tenant_id,
                NEW.signal_id,
                NEW.verification_level,
                NEW.billing_customer_id,
                NEW.verification_evidence,
                COALESCE(NEW.closed_by, v_user)
            );
        END IF;"""
    new_verify_call = """        IF NEW.status = 'verified_closed' THEN
            PERFORM public.fn_verify_action_evidence_in_db(
                NEW.tenant_id,
                NEW.signal_id,
                NEW.verification_level,
                NEW.billing_customer_id,
                NEW.verification_evidence,
                COALESCE(NEW.closed_by, v_user)
            );
            IF NEW.verification_level = 'B_indirect_observation' THEN
                IF (
                    (NEW.verification_evidence->>'as_of_date')::DATE
                    - (
                        trunc(
                            (NEW.verification_evidence->>'observation_window_days')::NUMERIC
                        )::INT - 1
                    )
                ) < (OLD.created_at AT TIME ZONE 'Asia/Shanghai')::DATE THEN
                    RAISE EXCEPTION
                        'Level B observation start is earlier than action creation date %',
                        (OLD.created_at AT TIME ZONE 'Asia/Shanghai')::DATE
                        USING ERRCODE = 'check_violation';
                END IF;
            END IF;
        END IF;"""
    if old_verify_call not in sql:
        raise RuntimeError("0039 迁移构建失败：未匹配到 0038 的核验调用片段")
    return sql.replace(old_verify_call, new_verify_call, 1)


def _assert_customer_dim_fn_owner_bypass_rls() -> None:
    bind = op.get_bind()
    row = bind.execute(
        sa.text(
            "SELECT p.proname, r.rolname, r.rolsuper, r.rolbypassrls"
            " FROM pg_proc p"
            " JOIN pg_namespace n ON n.oid = p.pronamespace"
            " JOIN pg_roles r ON r.oid = p.proowner"
            " WHERE n.nspname = 'public'"
            "   AND p.proname = 'fn_sales_visible_customer_dim_ids'"
        )
    ).first()
    if row is None:
        raise RuntimeError("0039 核验失败：缺少 fn_sales_visible_customer_dim_ids()")
    if not (bool(row[2]) or bool(row[3])):
        raise RuntimeError(
            "阻断 0039 迁移：fn_sales_visible_customer_dim_ids() 属主不具备 SUPERUSER 或 "
            "BYPASSRLS，运行期查询 FORCE RLS 表将静默返回 0 行导致业务员盲切"
        )


def upgrade() -> None:
    _, mod_0038 = _script_modules()
    base_verify = str(mod_0038._VERIFY_FN_0038_SQL)
    base_guard = str(mod_0038._ACTION_GUARD_UPGRADE_SQL)

    op.execute(_PASSWORD_FN_UPGRADE_SQL)

    op.execute(_CUSTOMER_DIM_FN_SQL)
    op.execute(_ASSIGNMENTS_POLICY_UPGRADE_SQL)
    op.execute(_CUSTOMERS_POLICY_SQL)
    _assert_customer_dim_fn_owner_bypass_rls()

    op.execute(_build_action_guard_sql(base_guard))
    op.execute(_INSERT_GUARD_UPGRADE_SQL)
    op.execute(_build_verify_fn_sql(base_verify))

    op.execute(_FIN_CONSTRAINT_SQL)


def downgrade() -> None:
    mod_0014, mod_0038 = _script_modules()
    base_verify = str(mod_0038._VERIFY_FN_0038_SQL)
    base_guard = str(mod_0038._ACTION_GUARD_UPGRADE_SQL)
    sql_0014 = str(mod_0014._UPGRADE_SQL)
    start = sql_0014.index("CREATE OR REPLACE FUNCTION fn_act_action_records_insert_guard()")
    end = sql_0014.index("CREATE TRIGGER trg_act_action_records_insert_guard", start)
    original_insert_guard = sql_0014[start:end]

    op.execute(
        "ALTER TABLE fin_fee_ledger"
        " DROP CONSTRAINT IF EXISTS ck_fin_fee_ledger_no_subsidy_double_count"
    )
    op.execute(base_verify)
    op.execute(base_guard)
    op.execute(original_insert_guard)

    op.execute("DROP POLICY IF EXISTS rls_std_customers_sales_dim ON std_customers")
    op.execute("DROP FUNCTION IF EXISTS public.fn_sales_visible_customer_dim_ids()")
    op.execute(_ASSIGNMENTS_POLICY_0029_SQL)
    op.execute(_PASSWORD_FN_ORIGINAL_SQL)
