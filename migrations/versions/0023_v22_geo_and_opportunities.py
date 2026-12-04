"""V22-WO-01 售点网格先验、空白候选、逐行机会快照、老板屏蔽与云端配置表（全表 FORCE RLS）。"""

from __future__ import annotations

from alembic import op

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None

_UPGRADE_SQL = """
-- 1) 500m 网格抽象环境先验表（仅存分档设施与竞品计数，严禁囤积全城原始 POI 库）
CREATE TABLE geo_grid_priors (
    tenant_id             TEXT NOT NULL,
    grid_key              TEXT NOT NULL CHECK (char_length(btrim(grid_key)) BETWEEN 3 AND 64),
    facility_bands_json   JSONB NOT NULL DEFAULT '{}'::jsonb,
    competitor_bands_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    observed_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at            TIMESTAMPTZ NOT NULL,
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, grid_key)
);

CREATE INDEX ix_geo_grid_priors_tenant_expires
    ON geo_grid_priors (tenant_id, expires_at);

-- 2) 区域空白高潜候选店表（与 std_customers 物理隔离，避免污染账套主数据）
CREATE TABLE mkt_prospect_outlets (
    tenant_id             TEXT NOT NULL,
    prospect_id           TEXT NOT NULL CHECK (char_length(btrim(prospect_id)) BETWEEN 4 AND 64),
    name                  TEXT NOT NULL CHECK (char_length(btrim(name)) BETWEEN 1 AND 120),
    format_code           TEXT NOT NULL DEFAULT 'mini_mart',
    grid_key              TEXT,
    nearest_customer_id   BIGINT REFERENCES std_customers(customer_id) ON DELETE SET NULL,
    nearest_distance_band TEXT NOT NULL DEFAULT 'unknown'
        CHECK (nearest_distance_band IN (
            'le_300m', '300_800m', '800_1500m', '1500_3000m', 'gt_3000m', 'unknown'
        )),
    chain_signal          TEXT NOT NULL DEFAULT 'unknown'
        CHECK (chain_signal IN ('known_central_buy', 'suspected_chain', 'independent', 'unknown')),
    assigned_sales_rep_id TEXT,
    region_label          TEXT NOT NULL DEFAULT '',
    boss_status           TEXT NOT NULL DEFAULT 'active'
        CHECK (boss_status IN ('active', 'dismissed', 'converted')),
    linked_customer_id    BIGINT REFERENCES std_customers(customer_id) ON DELETE SET NULL,
    business_proxy_json   JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, prospect_id)
);

CREATE INDEX ix_mkt_prospects_tenant_status
    ON mkt_prospect_outlets (tenant_id, boss_status, assigned_sales_rep_id);

-- 3) 老板五大机会清单逐行快照表（一行一实体，支持 PostgreSQL 行级片区与敏感度隔离）
CREATE TABLE sales_opportunity_snapshots (
    snapshot_id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id             TEXT NOT NULL,
    batch_id              TEXT NOT NULL CHECK (char_length(btrim(batch_id)) BETWEEN 4 AND 64),
    as_of_date            DATE NOT NULL,
    run_mode              TEXT NOT NULL
        CHECK (run_mode IN ('full_cloud', 'erp_cloud', 'local_fallback')),
    list_type             TEXT NOT NULL
        CHECK (list_type IN (
            'high_pot_prospect',
            'high_pot_existing',
            'gap_sell',
            'brand_dist',
            'restock_due',
            'churn_alert'
        )),
    entity_key            TEXT NOT NULL CHECK (char_length(btrim(entity_key)) BETWEEN 2 AND 128),
    customer_id           BIGINT REFERENCES std_customers(customer_id) ON DELETE CASCADE,
    product_id            BIGINT REFERENCES std_products(product_id) ON DELETE CASCADE,
    prospect_id           TEXT,
    assigned_sales_rep_id TEXT,
    region_label          TEXT NOT NULL DEFAULT '',
    sensitivity_tier      TEXT NOT NULL DEFAULT 'sales_safe'
        CHECK (sensitivity_tier IN ('sales_safe', 'mgmt_only')),
    priority_rank         INTEGER NOT NULL DEFAULT 1 CHECK (priority_rank >= 1),
    action_tier           TEXT NOT NULL DEFAULT 'normal_review',
    engine_version        TEXT NOT NULL DEFAULT 'local-v2.2',
    payload_json          JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, batch_id, list_type, entity_key)
);

CREATE INDEX ix_opp_snapshots_tenant_list_rank
    ON sales_opportunity_snapshots (tenant_id, list_type, as_of_date DESC, priority_rank ASC);
CREATE INDEX ix_opp_snapshots_tenant_batch
    ON sales_opportunity_snapshots (tenant_id, batch_id);
CREATE INDEX ix_opp_snapshots_tenant_rep
    ON sales_opportunity_snapshots (tenant_id, assigned_sales_rep_id, sensitivity_tier);

-- 4) 老板轻量屏蔽表（“以后不看”，不给业务员加按钮，仅管理层读写）
CREATE TABLE opportunity_dismissals (
    dismissal_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id    TEXT NOT NULL,
    list_type    TEXT NOT NULL
        CHECK (list_type IN (
            'high_pot_prospect',
            'high_pot_existing',
            'gap_sell',
            'brand_dist',
            'restock_due',
            'churn_alert'
        )),
    entity_key   TEXT NOT NULL CHECK (char_length(btrim(entity_key)) BETWEEN 2 AND 128),
    reason_code  TEXT NOT NULL
        CHECK (reason_code IN (
            'store_closed', 'chain_central_buy', 'sku_discontinued', 'not_target', 'temporary_pause'
        )),
    note         TEXT NOT NULL DEFAULT '',
    dismissed_by TEXT NOT NULL,
    dismissed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at   TIMESTAMPTZ,
    UNIQUE (tenant_id, list_type, entity_key)
);

CREATE INDEX ix_opp_dismissals_tenant_list
    ON opportunity_dismissals (tenant_id, list_type, entity_key);

-- 5) 远端云端智脑激活元数据表（Ed25519 私钥仅存本机 0o600 文件，不落明文库表）
CREATE TABLE sys_remote_brain_config (
    tenant_id           TEXT PRIMARY KEY,
    cloud_base_url      TEXT NOT NULL DEFAULT '',
    instance_id         TEXT NOT NULL DEFAULT '',
    pubkey_fingerprint  TEXT NOT NULL DEFAULT '',
    key_file_ref        TEXT NOT NULL DEFAULT '',
    is_enabled          BOOLEAN NOT NULL DEFAULT FALSE,
    last_sync_at        TIMESTAMPTZ,
    last_engine_version TEXT NOT NULL DEFAULT '',
    updated_by          TEXT NOT NULL DEFAULT '',
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ============ 全表 ENABLE + FORCE ROW LEVEL SECURITY ============
ALTER TABLE geo_grid_priors ENABLE ROW LEVEL SECURITY;
ALTER TABLE geo_grid_priors FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_geo_grid_priors_staff ON geo_grid_priors
    TO smb_staff
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

ALTER TABLE mkt_prospect_outlets ENABLE ROW LEVEL SECURITY;
ALTER TABLE mkt_prospect_outlets FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_mkt_prospects_staff ON mkt_prospect_outlets
    TO smb_staff
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
CREATE POLICY rls_mkt_prospects_sales ON mkt_prospect_outlets
    FOR SELECT
    TO smb_sales
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND boss_status = 'active'
        AND assigned_sales_rep_id = current_setting('app.user_id', true)
    );

ALTER TABLE sales_opportunity_snapshots ENABLE ROW LEVEL SECURITY;
ALTER TABLE sales_opportunity_snapshots FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_opp_snapshots_staff ON sales_opportunity_snapshots
    TO smb_staff
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
CREATE POLICY rls_opp_snapshots_sales ON sales_opportunity_snapshots
    FOR SELECT
    TO smb_sales
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND sensitivity_tier = 'sales_safe'
        AND (
            assigned_sales_rep_id = current_setting('app.user_id', true)
            OR (
                customer_id IS NOT NULL
                AND EXISTS (
                    SELECT 1
                    FROM std_assignments a
                    WHERE a.tenant_id = sales_opportunity_snapshots.tenant_id
                      AND a.customer_id = sales_opportunity_snapshots.customer_id
                      AND a.rep_user_id = current_setting('app.user_id', true)
                      AND (a.valid_to IS NULL OR a.valid_to >= CURRENT_DATE)
                )
            )
        )
    );

ALTER TABLE opportunity_dismissals ENABLE ROW LEVEL SECURITY;
ALTER TABLE opportunity_dismissals FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_opp_dismissals_staff ON opportunity_dismissals
    TO smb_staff
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin', 'ops')
    );

ALTER TABLE sys_remote_brain_config ENABLE ROW LEVEL SECURITY;
ALTER TABLE sys_remote_brain_config FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_remote_brain_cfg_admin ON sys_remote_brain_config
    TO smb_staff
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    )
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    );

-- ============ 最小化库级授权（smb_sales 零写权限、零配置表/屏蔽表/网格表权限） ============
GRANT SELECT, INSERT, UPDATE, DELETE ON geo_grid_priors TO smb_staff;
GRANT SELECT, INSERT, UPDATE, DELETE ON mkt_prospect_outlets TO smb_staff;
GRANT SELECT, INSERT, UPDATE, DELETE ON sales_opportunity_snapshots TO smb_staff;
GRANT SELECT, INSERT, UPDATE, DELETE ON opportunity_dismissals TO smb_staff;
GRANT SELECT, INSERT, UPDATE, DELETE ON sys_remote_brain_config TO smb_staff;
GRANT USAGE, SELECT ON SEQUENCE sales_opportunity_snapshots_snapshot_id_seq TO smb_staff;
GRANT USAGE, SELECT ON SEQUENCE opportunity_dismissals_dismissal_id_seq TO smb_staff;

GRANT SELECT ON mkt_prospect_outlets TO smb_sales;
GRANT SELECT ON sales_opportunity_snapshots TO smb_sales;
"""

_DOWNGRADE_SQL = """
DROP TABLE IF EXISTS sys_remote_brain_config;
DROP TABLE IF EXISTS opportunity_dismissals;
DROP TABLE IF EXISTS sales_opportunity_snapshots;
DROP TABLE IF EXISTS mkt_prospect_outlets;
DROP TABLE IF EXISTS geo_grid_priors;
"""


def upgrade() -> None:
    op.execute(_UPGRADE_SQL)


def downgrade() -> None:
    op.execute(_DOWNGRADE_SQL)
