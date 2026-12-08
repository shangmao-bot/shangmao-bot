"""0034 啄客AI v1.7.0 智能路由、防重放确认凭证与 9 维本地后置缓存表（全表 FORCE RLS）。

严格对齐方案 A 终审锁定规格（option_a_spec_v2.1_final.md）：
1. 扩展 `sys_cloud_advisor_config`（管理员专家免确认开关/日上限 + 云端动态价目与内容纪元缓存）；
2. 扩展 `sys_cloud_advisor_daily_usage`（单事务原子校验标准自动扣分日封顶与管理员免确认日封顶）；
3. 扩展 `sys_cloud_advisor_jobs`（解密后明文持久化、实扣档位/积分、触发来源与 ACK 时间戳）；
4. 新增 `sys_advisor_used_confirm_nonces`（8 要素 HMAC 确认凭证一次性核销表，FORCE RLS）；
5. 新增 `sys_cloud_advisor_cache`（鉴权后 9 维本地缓存表，FORCE RLS，`smb_sales` 零权限）。
"""

from __future__ import annotations

from alembic import op

revision = "0034_advisor_smart_routing_cache"
down_revision = "0033_target_profit_module"
branch_labels = None
depends_on = None

_UPGRADE_SQL = """
-- 1. 扩展 sys_cloud_advisor_config（动态费率/能力快照 + 管理员专家免确认开关）
ALTER TABLE public.sys_cloud_advisor_config
    ADD COLUMN IF NOT EXISTS admin_auto_expert_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS admin_auto_expert_daily_cap INTEGER NOT NULL DEFAULT 150,
    ADD COLUMN IF NOT EXISTS last_cloud_config_version INTEGER NOT NULL DEFAULT 1,
    ADD COLUMN IF NOT EXISTS last_cloud_content_epoch TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS last_cloud_tariff_json JSONB NOT NULL DEFAULT (
        '{"standard": 20, "expert": 50, "economy": 5, '
        '"per_user_daily_auto_standard_cap": 60}'
    )::jsonb,
    ADD COLUMN IF NOT EXISTS last_cloud_capabilities_json JSONB NOT NULL DEFAULT '{}'::jsonb;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'ck_cloud_adv_admin_auto_exp_cap'
          AND conrelid = 'public.sys_cloud_advisor_config'::regclass
    ) THEN
        ALTER TABLE public.sys_cloud_advisor_config
            ADD CONSTRAINT ck_cloud_adv_admin_auto_exp_cap
            CHECK (admin_auto_expert_daily_cap >= 0 AND admin_auto_expert_daily_cap <= 10000);
    END IF;
END $$;

-- 2. 扩展 sys_cloud_advisor_daily_usage（单事务原子标准自动扣分封顶 + 管理员免确认封顶）
ALTER TABLE public.sys_cloud_advisor_daily_usage
    ADD COLUMN IF NOT EXISTS auto_standard_credits_used INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS admin_auto_expert_credits_used INTEGER NOT NULL DEFAULT 0;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'ck_cloud_adv_usage_v2_nonneg'
          AND conrelid = 'public.sys_cloud_advisor_daily_usage'::regclass
    ) THEN
        ALTER TABLE public.sys_cloud_advisor_daily_usage
            ADD CONSTRAINT ck_cloud_adv_usage_v2_nonneg
            CHECK (auto_standard_credits_used >= 0 AND admin_auto_expert_credits_used >= 0);
    END IF;
END $$;

-- 3. 扩展 sys_cloud_advisor_jobs（明文落库、实扣档位与 ACK 收妥时间）
ALTER TABLE public.sys_cloud_advisor_jobs
    ADD COLUMN IF NOT EXISTS actual_tier TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS settled_credits INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS trigger_source TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS result_payload_json JSONB NULL,
    ADD COLUMN IF NOT EXISTS acked_at TIMESTAMPTZ NULL;

-- 4. 新增一次性确认凭证防重放核销表（FORCE RLS）
CREATE TABLE public.sys_advisor_used_confirm_nonces (
    nonce       TEXT PRIMARY KEY,
    tenant_id   TEXT NOT NULL,
    user_id     TEXT NOT NULL,
    req_id      TEXT NOT NULL,
    chosen_tier TEXT NOT NULL,
    expires_at  TIMESTAMPTZ NOT NULL,
    used_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_adv_confirm_nonce_len CHECK (
        char_length(nonce) >= 16 AND char_length(nonce) <= 128
    ),
    CONSTRAINT ck_adv_confirm_nonce_tier CHECK (chosen_tier IN ('standard', 'expert'))
);

CREATE INDEX ix_adv_confirm_nonces_exp
    ON public.sys_advisor_used_confirm_nonces (expires_at);

CREATE INDEX ix_adv_confirm_nonces_tenant_user
    ON public.sys_advisor_used_confirm_nonces (tenant_id, user_id, used_at DESC);

ALTER TABLE public.sys_advisor_used_confirm_nonces ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.sys_advisor_used_confirm_nonces FORCE ROW LEVEL SECURITY;

CREATE POLICY rls_adv_confirm_nonces_owner_all ON public.sys_advisor_used_confirm_nonces
    FOR ALL TO smb_staff
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND user_id = current_setting('app.user_id', true)
    )
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND user_id = current_setting('app.user_id', true)
    );

REVOKE ALL ON public.sys_advisor_used_confirm_nonces FROM PUBLIC, smb_app, smb_staff, smb_sales;
GRANT SELECT, INSERT, DELETE ON public.sys_advisor_used_confirm_nonces TO smb_staff;

-- 5. 新增鉴权后 9 维本地缓存表（FORCE RLS，仅存 standard/expert，严禁存 economy）
CREATE TABLE public.sys_cloud_advisor_cache (
    cache_key           TEXT PRIMARY KEY,
    tenant_id           TEXT NOT NULL,
    user_id             TEXT NOT NULL,
    auth_method         TEXT NOT NULL,
    data_scope_hash     TEXT NOT NULL,
    waiver_flag         BOOLEAN NOT NULL DEFAULT FALSE,
    signal_hash         TEXT NOT NULL,
    actual_tier         TEXT NOT NULL,
    cloud_content_epoch TEXT NOT NULL,
    render_schema_ver   TEXT NOT NULL,
    data_import_epoch   TEXT NOT NULL DEFAULT '',
    response_json       JSONB NOT NULL,
    expires_at          TIMESTAMPTZ NOT NULL,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_cloud_adv_cache_key_len CHECK (char_length(cache_key) = 64),
    CONSTRAINT ck_cloud_adv_cache_tier CHECK (actual_tier IN ('standard', 'expert'))
);

CREATE INDEX ix_cloud_adv_cache_owner
    ON public.sys_cloud_advisor_cache (tenant_id, user_id, expires_at);

CREATE INDEX ix_cloud_adv_cache_exp
    ON public.sys_cloud_advisor_cache (expires_at);

ALTER TABLE public.sys_cloud_advisor_cache ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.sys_cloud_advisor_cache FORCE ROW LEVEL SECURITY;

CREATE POLICY rls_cloud_adv_cache_select ON public.sys_cloud_advisor_cache
    FOR SELECT TO smb_staff
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND user_id = current_setting('app.user_id', true)
    );

CREATE POLICY rls_cloud_adv_cache_insert ON public.sys_cloud_advisor_cache
    FOR INSERT TO smb_staff
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND user_id = current_setting('app.user_id', true)
    );

CREATE POLICY rls_cloud_adv_cache_update ON public.sys_cloud_advisor_cache
    FOR UPDATE TO smb_staff
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND user_id = current_setting('app.user_id', true)
    )
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND user_id = current_setting('app.user_id', true)
    );

CREATE POLICY rls_cloud_adv_cache_delete ON public.sys_cloud_advisor_cache
    FOR DELETE TO smb_staff
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND user_id = current_setting('app.user_id', true)
    );

REVOKE ALL ON public.sys_cloud_advisor_cache FROM PUBLIC, smb_app, smb_staff, smb_sales;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.sys_cloud_advisor_cache TO smb_staff;

-- 受限 SECURITY DEFINER 缓存清理函数：仅返回删除条数，严禁跨租户、严禁读明文；
-- 仅 boss/admin 可在改角色/停用用户/改隐私授权同事务内清理本租户指定用户或全租户缓存。
CREATE OR REPLACE FUNCTION public.fn_invalidate_advisor_cache(
    p_tenant_id TEXT,
    p_user_id TEXT DEFAULT NULL
)
RETURNS INTEGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
DECLARE
    v_tenant TEXT := current_setting('app.tenant_id', true);
    v_user   TEXT := current_setting('app.user_id', true);
    v_role   TEXT := current_setting('app.role', true);
    v_cnt    INTEGER := 0;
BEGIN
    IF v_tenant IS NULL OR v_tenant = '' OR p_tenant_id IS DISTINCT FROM v_tenant THEN
        RETURN 0;
    END IF;
    IF v_role IN ('boss', 'admin') THEN
        IF p_user_id IS NOT NULL AND p_user_id <> '' THEN
            DELETE FROM public.sys_cloud_advisor_cache
            WHERE tenant_id = v_tenant AND user_id = p_user_id;
        ELSE
            DELETE FROM public.sys_cloud_advisor_cache
            WHERE tenant_id = v_tenant;
        END IF;
        GET DIAGNOSTICS v_cnt = ROW_COUNT;
        RETURN v_cnt;
    END IF;
    IF p_user_id IS NOT NULL AND p_user_id = v_user THEN
        DELETE FROM public.sys_cloud_advisor_cache
        WHERE tenant_id = v_tenant AND user_id = v_user;
        GET DIAGNOSTICS v_cnt = ROW_COUNT;
        RETURN v_cnt;
    END IF;
    RETURN 0;
END;
$$;

REVOKE ALL ON FUNCTION public.fn_invalidate_advisor_cache(TEXT, TEXT)
    FROM PUBLIC, smb_app, smb_staff, smb_sales;
GRANT EXECUTE ON FUNCTION public.fn_invalidate_advisor_cache(TEXT, TEXT) TO smb_staff;
"""

_DOWNGRADE_SQL = """
DROP FUNCTION IF EXISTS public.fn_invalidate_advisor_cache(TEXT, TEXT);
DROP TABLE IF EXISTS public.sys_cloud_advisor_cache;
DROP TABLE IF EXISTS public.sys_advisor_used_confirm_nonces;

ALTER TABLE public.sys_cloud_advisor_jobs
    DROP COLUMN IF EXISTS acked_at,
    DROP COLUMN IF EXISTS result_payload_json,
    DROP COLUMN IF EXISTS trigger_source,
    DROP COLUMN IF EXISTS settled_credits,
    DROP COLUMN IF EXISTS actual_tier;

ALTER TABLE public.sys_cloud_advisor_daily_usage
    DROP CONSTRAINT IF EXISTS ck_cloud_adv_usage_v2_nonneg,
    DROP COLUMN IF EXISTS admin_auto_expert_credits_used,
    DROP COLUMN IF EXISTS auto_standard_credits_used;

ALTER TABLE public.sys_cloud_advisor_config
    DROP CONSTRAINT IF EXISTS ck_cloud_adv_admin_auto_exp_cap,
    DROP COLUMN IF EXISTS last_cloud_capabilities_json,
    DROP COLUMN IF EXISTS last_cloud_tariff_json,
    DROP COLUMN IF EXISTS last_cloud_content_epoch,
    DROP COLUMN IF EXISTS last_cloud_config_version,
    DROP COLUMN IF EXISTS admin_auto_expert_daily_cap,
    DROP COLUMN IF EXISTS admin_auto_expert_enabled;
"""


def upgrade() -> None:
    op.execute(_UPGRADE_SQL)
    conn = op.get_bind()
    row = conn.exec_driver_sql(
        "SELECT r.rolname, r.rolsuper, r.rolbypassrls "
        "FROM pg_proc p "
        "JOIN pg_namespace n ON n.oid = p.pronamespace "
        "JOIN pg_roles r ON r.oid = p.proowner "
        "WHERE n.nspname = 'public' AND p.proname = 'fn_invalidate_advisor_cache' "
        "LIMIT 1"
    ).first()
    if row is None or not (bool(row[1]) or bool(row[2])):
        owner = row[0] if row is not None else "<missing>"
        raise RuntimeError(
            "阻断 0034 迁移：SECURITY DEFINER 函数 fn_invalidate_advisor_cache "
            f"属主（{owner}）不具备 SUPERUSER 或 BYPASSRLS，FORCE RLS 下清理缓存将静默失效"
        )


def downgrade() -> None:
    op.execute(_DOWNGRADE_SQL)
