"""WO-58 商圈洞察精益底座：原始业态、促销行、退货性质与情境反馈表。"""

from __future__ import annotations

from alembic import op

revision = "0042_wo58_distill_lean_foundation"
down_revision = "0041_wo56_rls_and_ar_guards"
branch_labels = None
depends_on = None

_UPGRADE_SQL = """
-- 冻结 revision 为 33 字符；扩展 Alembic 版本列以支持升级与后续重升。
ALTER TABLE public.alembic_version ALTER COLUMN version_num TYPE VARCHAR(64);

ALTER TABLE public.std_customers
    ADD COLUMN IF NOT EXISTS erp_category_raw VARCHAR(64);
ALTER TABLE public.std_sales_order_lines
    ADD COLUMN IF NOT EXISTS is_promo_line BOOLEAN NOT NULL DEFAULT FALSE;
GRANT SELECT (is_promo_line) ON public.std_sales_order_lines TO smb_sales;
ALTER TABLE public.std_returns
    ADD COLUMN IF NOT EXISTS return_kind VARCHAR(32) NOT NULL DEFAULT 'goods_return';
ALTER TABLE public.std_returns
    DROP CONSTRAINT IF EXISTS ck_std_returns_return_kind,
    ADD CONSTRAINT ck_std_returns_return_kind
        CHECK (return_kind IN ('goods_return', 'rebate_discount', 'price_adjust'));

CREATE TABLE IF NOT EXISTS public.distill_area_context_configs (
    config_id BIGSERIAL PRIMARY KEY,
    tenant_id VARCHAR(64) NOT NULL,
    area_key VARCHAR(128) NOT NULL,
    zone_type VARCHAR(32) NOT NULL DEFAULT 'community',
    county_adcode VARCHAR(6),
    festival_pack_code VARCHAR(48) NOT NULL DEFAULT 'east_central_monsoon',
    enabled_festivals JSONB NOT NULL DEFAULT '[]'::jsonb,
    rain_grace_enabled BOOLEAN NOT NULL DEFAULT TRUE,
    weather_temp_weight_locked BOOLEAN NOT NULL DEFAULT TRUE,
    updated_by VARCHAR(128),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (tenant_id, area_key)
);

CREATE TABLE IF NOT EXISTS public.distill_visit_card_feedbacks (
    feedback_id BIGSERIAL PRIMARY KEY,
    tenant_id VARCHAR(64) NOT NULL,
    customer_id BIGINT NOT NULL
        REFERENCES public.std_customers(customer_id) ON DELETE CASCADE,
    product_id BIGINT REFERENCES public.std_products(product_id) ON DELETE SET NULL,
    card_kind VARCHAR(32) NOT NULL
        CHECK (card_kind IN ('store_churn', 'peer_gap', 'routine_replenish')),
    rep_user_id VARCHAR(128) NOT NULL,
    feedback_code VARCHAR(32) NOT NULL
        CHECK (feedback_code IN (
            'restock_now', 'stock_plenty', 'bought_elsewhere', 'switched_sku', 'skip_today'
        )),
    note VARCHAR(200) NOT NULL DEFAULT '',
    business_date DATE NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_distill_feedback_tenant_rep_date
    ON public.distill_visit_card_feedbacks (tenant_id, rep_user_id, business_date);
CREATE INDEX IF NOT EXISTS ix_distill_feedback_tenant_cust
    ON public.distill_visit_card_feedbacks (tenant_id, customer_id, created_at DESC);

CREATE TABLE IF NOT EXISTS public.distill_rain_shock_events (
    event_id BIGSERIAL PRIMARY KEY,
    tenant_id VARCHAR(64) NOT NULL,
    county_adcode VARCHAR(6) NOT NULL,
    start_date DATE NOT NULL,
    end_date DATE NOT NULL,
    rain_mm_sum INTEGER NOT NULL DEFAULT 30,
    grace_days INTEGER NOT NULL DEFAULT 5 CHECK (grace_days BETWEEN 1 AND 15),
    label VARCHAR(96) NOT NULL DEFAULT '连续大雨物流顺延',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (end_date >= start_date)
);

ALTER TABLE public.distill_area_context_configs ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.distill_area_context_configs FORCE ROW LEVEL SECURITY;
ALTER TABLE public.distill_visit_card_feedbacks ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.distill_visit_card_feedbacks FORCE ROW LEVEL SECURITY;
ALTER TABLE public.distill_rain_shock_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.distill_rain_shock_events FORCE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.distill_area_context_configs FROM PUBLIC;
REVOKE ALL ON TABLE public.distill_visit_card_feedbacks FROM PUBLIC;
REVOKE ALL ON TABLE public.distill_rain_shock_events FROM PUBLIC;
REVOKE ALL ON SEQUENCE public.distill_area_context_configs_config_id_seq FROM PUBLIC;
REVOKE ALL ON SEQUENCE public.distill_visit_card_feedbacks_feedback_id_seq FROM PUBLIC;
REVOKE ALL ON SEQUENCE public.distill_rain_shock_events_event_id_seq FROM PUBLIC;

GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.distill_area_context_configs TO smb_staff;
GRANT SELECT ON TABLE public.distill_area_context_configs TO smb_sales;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.distill_visit_card_feedbacks TO smb_staff;
GRANT SELECT, INSERT ON TABLE public.distill_visit_card_feedbacks TO smb_sales;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.distill_rain_shock_events TO smb_staff;
GRANT SELECT ON TABLE public.distill_rain_shock_events TO smb_sales;
GRANT USAGE, SELECT ON SEQUENCE public.distill_area_context_configs_config_id_seq
    TO smb_staff, smb_sales;
GRANT USAGE, SELECT ON SEQUENCE public.distill_visit_card_feedbacks_feedback_id_seq
    TO smb_staff, smb_sales;
GRANT USAGE, SELECT ON SEQUENCE public.distill_rain_shock_events_event_id_seq
    TO smb_staff, smb_sales;
"""

_RLS_SQL = """
DROP POLICY IF EXISTS rls_distill_area_staff_select ON public.distill_area_context_configs;
CREATE POLICY rls_distill_area_staff_select ON public.distill_area_context_configs
    FOR SELECT TO smb_staff
    USING (tenant_id = current_setting('app.tenant_id', true));
DROP POLICY IF EXISTS rls_distill_area_staff_insert ON public.distill_area_context_configs;
CREATE POLICY rls_distill_area_staff_insert ON public.distill_area_context_configs
    FOR INSERT TO smb_staff
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin', 'ops')
    );
DROP POLICY IF EXISTS rls_distill_area_staff_update ON public.distill_area_context_configs;
CREATE POLICY rls_distill_area_staff_update ON public.distill_area_context_configs
    FOR UPDATE TO smb_staff
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin', 'ops')
    )
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin', 'ops')
    );
DROP POLICY IF EXISTS rls_distill_area_staff_delete ON public.distill_area_context_configs;
CREATE POLICY rls_distill_area_staff_delete ON public.distill_area_context_configs
    FOR DELETE TO smb_staff
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin', 'ops')
    );
DROP POLICY IF EXISTS rls_distill_area_sales_select ON public.distill_area_context_configs;
CREATE POLICY rls_distill_area_sales_select ON public.distill_area_context_configs
    FOR SELECT TO smb_sales
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) = 'sales'
    );

DROP POLICY IF EXISTS rls_distill_feedback_staff ON public.distill_visit_card_feedbacks;
CREATE POLICY rls_distill_feedback_staff ON public.distill_visit_card_feedbacks
    FOR ALL TO smb_staff
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND EXISTS (
            SELECT 1 FROM public.std_customers c
            WHERE c.tenant_id = distill_visit_card_feedbacks.tenant_id
              AND c.customer_id = distill_visit_card_feedbacks.customer_id
        )
        AND (
            distill_visit_card_feedbacks.product_id IS NULL
            OR EXISTS (
                SELECT 1 FROM public.std_products p
                WHERE p.tenant_id = distill_visit_card_feedbacks.tenant_id
                  AND p.product_id = distill_visit_card_feedbacks.product_id
            )
        )
    );
DROP POLICY IF EXISTS rls_distill_feedback_sales ON public.distill_visit_card_feedbacks;
CREATE POLICY rls_distill_feedback_sales ON public.distill_visit_card_feedbacks
    FOR ALL TO smb_sales
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND rep_user_id = current_setting('app.user_id', true)
        AND EXISTS (
            SELECT 1 FROM public.std_assignments a
            WHERE a.tenant_id = distill_visit_card_feedbacks.tenant_id
              AND a.customer_id = distill_visit_card_feedbacks.customer_id
              AND a.rep_user_id = current_setting('app.user_id', true)
              AND a.assignment_source IN ('erp_master', 'admin_grant')
              AND a.valid_from <= distill_visit_card_feedbacks.business_date
              AND (
                  a.valid_to IS NULL
                  OR a.valid_to >= distill_visit_card_feedbacks.business_date
              )
        )
    )
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND rep_user_id = current_setting('app.user_id', true)
        AND EXISTS (
            SELECT 1 FROM public.std_assignments a
            WHERE a.tenant_id = distill_visit_card_feedbacks.tenant_id
              AND a.customer_id = distill_visit_card_feedbacks.customer_id
              AND a.rep_user_id = current_setting('app.user_id', true)
              AND a.assignment_source IN ('erp_master', 'admin_grant')
              AND a.valid_from <= distill_visit_card_feedbacks.business_date
              AND (
                  a.valid_to IS NULL
                  OR a.valid_to >= distill_visit_card_feedbacks.business_date
              )
        )
        AND EXISTS (
            SELECT 1 FROM public.std_customers c
            WHERE c.tenant_id = distill_visit_card_feedbacks.tenant_id
              AND c.customer_id = distill_visit_card_feedbacks.customer_id
        )
        AND (
            distill_visit_card_feedbacks.product_id IS NULL
            OR EXISTS (
                SELECT 1 FROM public.std_products p
                WHERE p.tenant_id = distill_visit_card_feedbacks.tenant_id
                  AND p.product_id = distill_visit_card_feedbacks.product_id
            )
        )
    );
"""

_RAIN_RLS_SQL = """
DROP POLICY IF EXISTS rls_distill_rain_staff_select ON public.distill_rain_shock_events;
CREATE POLICY rls_distill_rain_staff_select ON public.distill_rain_shock_events
    FOR SELECT TO smb_staff
    USING (tenant_id = current_setting('app.tenant_id', true));
DROP POLICY IF EXISTS rls_distill_rain_staff_insert ON public.distill_rain_shock_events;
CREATE POLICY rls_distill_rain_staff_insert ON public.distill_rain_shock_events
    FOR INSERT TO smb_staff
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin', 'ops')
    );
DROP POLICY IF EXISTS rls_distill_rain_staff_update ON public.distill_rain_shock_events;
CREATE POLICY rls_distill_rain_staff_update ON public.distill_rain_shock_events
    FOR UPDATE TO smb_staff
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin', 'ops')
    )
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin', 'ops')
    );
DROP POLICY IF EXISTS rls_distill_rain_staff_delete ON public.distill_rain_shock_events;
CREATE POLICY rls_distill_rain_staff_delete ON public.distill_rain_shock_events
    FOR DELETE TO smb_staff
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin', 'ops')
    );
DROP POLICY IF EXISTS rls_distill_rain_sales_select ON public.distill_rain_shock_events;
CREATE POLICY rls_distill_rain_sales_select ON public.distill_rain_shock_events
    FOR SELECT TO smb_sales
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) = 'sales'
    );
"""

_DOWNGRADE_SQL = """
DROP TABLE IF EXISTS public.distill_visit_card_feedbacks CASCADE;
DROP TABLE IF EXISTS public.distill_rain_shock_events CASCADE;
DROP TABLE IF EXISTS public.distill_area_context_configs CASCADE;
ALTER TABLE public.std_returns
    DROP CONSTRAINT IF EXISTS ck_std_returns_return_kind,
    DROP COLUMN IF EXISTS return_kind;
REVOKE SELECT (is_promo_line) ON public.std_sales_order_lines FROM smb_sales;
ALTER TABLE public.std_sales_order_lines
    DROP COLUMN IF EXISTS is_promo_line;
ALTER TABLE public.std_customers
    DROP COLUMN IF EXISTS erp_category_raw;

-- 版本列保留 64 字符容量，以支持冻结的 33 字符 revision 再次升级。
"""


def upgrade() -> None:
    op.execute(_UPGRADE_SQL)
    op.execute(_RLS_SQL)
    op.execute(_RAIN_RLS_SQL)


def downgrade() -> None:
    op.execute(_DOWNGRADE_SQL)
