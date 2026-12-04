"""0026 公司价值判断知识库（《这家公司的生意逻辑》结构化规则与只追加版本留痕，全表 FORCE RLS）。

安全与审计铁律：
1. 全表 ENABLE + FORCE ROW LEVEL SECURITY，零 USING(true)，按 smb_staff / smb_sales 分离策略；
2. visibility_tier 与 allowed_roles 在数据库 CHECK 层物理绑定，绝不允许 fin_cost/scm_cost/staff
   规则授予 sales；
3. 两张表均显式 REVOKE DELETE（抵消 10_roles.sql 的 ALTER DEFAULT PRIVILEGES），
   历史版本表额外 REVOKE UPDATE 且对 smb_sales 零权限，确保审计链不可篡改；
4. 下架一律走 status = 'archived'，支持按版本号一键回滚。
"""

from __future__ import annotations

from alembic import op

revision = "0026_company_judgment_kb"
down_revision = "0025_diag_flywheel"
branch_labels = None
depends_on = None

_UPGRADE_SQL = """
-- 1) 公司价值判断规则主表（结构化、带有效期、带权威优先级、带角色敏感度硬锁）
CREATE TABLE kb_company_judgment_rules (
    rule_id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id        TEXT NOT NULL CHECK (char_length(btrim(tenant_id)) BETWEEN 1 AND 64),
    rule_code        TEXT NOT NULL
        CHECK (rule_code ~ '^[A-Z0-9][A-Z0-9_-]{1,63}$'),
    domain           TEXT NOT NULL CHECK (
        domain IN (
            'strategic_posture',
            'product_role',
            'customer_tier_credit',
            'boss_redline',
            'seasonal_rhythm'
        )
    ),
    authority_level  TEXT NOT NULL DEFAULT 'company_rule' CHECK (
        authority_level IN (
            'safety_floor',
            'company_rule',
            'verified_pattern',
            'industry_framing'
        )
    ),
    title            TEXT NOT NULL CHECK (char_length(btrim(title)) BETWEEN 2 AND 120),
    rule_statement   TEXT NOT NULL CHECK (char_length(btrim(rule_statement)) BETWEEN 6 AND 800),
    scope_type       TEXT NOT NULL DEFAULT 'company' CHECK (
        scope_type IN ('company', 'category', 'brand', 'sku', 'customer', 'channel', 'route')
    ),
    scope_value      TEXT NOT NULL DEFAULT '*'
        CHECK (char_length(btrim(scope_value)) BETWEEN 1 AND 120),
    visibility_tier  TEXT NOT NULL DEFAULT 'staff' CHECK (
        visibility_tier IN ('public', 'staff', 'scm_cost', 'fin_cost')
    ),
    allowed_roles    TEXT[] NOT NULL CHECK (cardinality(allowed_roles) >= 1),
    target_intents   TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
    params_json      JSONB NOT NULL DEFAULT '{}'::jsonb,
    counter_example  TEXT NOT NULL DEFAULT '' CHECK (char_length(counter_example) <= 400),
    source_origin    TEXT NOT NULL DEFAULT 'boss_manual' CHECK (
        source_origin IN (
            'boss_manual',
            'onboarding_interview',
            'flywheel_promoted',
            'meeting_decision',
            'licensed_industry_law'
        )
    ),
    source_ref       TEXT NOT NULL DEFAULT '' CHECK (char_length(source_ref) <= 200),
    status           TEXT NOT NULL DEFAULT 'active' CHECK (
        status IN ('draft', 'active', 'archived')
    ),
    valid_from       DATE NOT NULL DEFAULT CURRENT_DATE,
    valid_to         DATE,
    review_by_date   DATE,
    signed_off_by    TEXT NOT NULL CHECK (char_length(btrim(signed_off_by)) BETWEEN 1 AND 80),
    signed_off_role  TEXT NOT NULL CHECK (signed_off_role IN ('boss', 'admin', 'finance')),
    rule_version     INTEGER NOT NULL DEFAULT 1 CHECK (rule_version >= 1),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, rule_code),
    CHECK (valid_to IS NULL OR valid_to >= valid_from),
    CHECK (
        (visibility_tier = 'public'
            AND allowed_roles <@ ARRAY['boss', 'finance', 'ops', 'scm', 'sales', 'admin']::TEXT[])
        OR (visibility_tier = 'staff'
            AND allowed_roles <@ ARRAY['boss', 'finance', 'ops', 'scm', 'admin']::TEXT[])
        OR (visibility_tier = 'scm_cost'
            AND allowed_roles <@ ARRAY['boss', 'finance', 'scm', 'admin']::TEXT[])
        OR (visibility_tier = 'fin_cost'
            AND allowed_roles <@ ARRAY['boss', 'finance', 'admin']::TEXT[])
    )
);

CREATE INDEX ix_kb_jrules_tenant_status_domain
    ON kb_company_judgment_rules (tenant_id, status, domain, rule_id DESC);
CREATE INDEX ix_kb_jrules_tenant_validity
    ON kb_company_judgment_rules (tenant_id, valid_from, valid_to);

-- 2) 只追加版本留痕表（支持审计追溯与一键回滚，物理禁止 UPDATE/DELETE）
CREATE TABLE kb_company_judgment_revisions (
    revision_id     BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id       TEXT NOT NULL CHECK (char_length(btrim(tenant_id)) BETWEEN 1 AND 64),
    rule_id         BIGINT NOT NULL REFERENCES kb_company_judgment_rules(rule_id),
    rule_code       TEXT NOT NULL,
    rule_version    INTEGER NOT NULL CHECK (rule_version >= 1),
    action          TEXT NOT NULL CHECK (action IN ('create', 'update', 'archive', 'rollback')),
    snapshot_json   JSONB NOT NULL,
    actor_user_id   TEXT NOT NULL CHECK (char_length(btrim(actor_user_id)) BETWEEN 1 AND 80),
    actor_role      TEXT NOT NULL CHECK (char_length(btrim(actor_role)) BETWEEN 1 AND 32),
    reason          TEXT NOT NULL DEFAULT '' CHECK (char_length(reason) <= 300),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, rule_code, rule_version)
);

CREATE INDEX ix_kb_jrev_tenant_code
    ON kb_company_judgment_revisions (tenant_id, rule_code, rule_version DESC);

-- ============ 全表 ENABLE + FORCE ROW LEVEL SECURITY（零 USING(true)） ============
ALTER TABLE kb_company_judgment_rules ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_company_judgment_rules FORCE ROW LEVEL SECURITY;

CREATE POLICY rls_kb_jrules_select_staff ON kb_company_judgment_rules
    FOR SELECT TO smb_staff
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND (
            current_setting('app.role', true) IN ('boss', 'admin')
            OR (
                status = 'active'
                AND current_setting('app.role', true) = ANY(allowed_roles)
            )
        )
    );

CREATE POLICY rls_kb_jrules_insert_boss ON kb_company_judgment_rules
    FOR INSERT TO smb_staff
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    );

CREATE POLICY rls_kb_jrules_update_boss ON kb_company_judgment_rules
    FOR UPDATE TO smb_staff
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    )
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    );

CREATE POLICY rls_kb_jrules_select_sales ON kb_company_judgment_rules
    FOR SELECT TO smb_sales
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) = 'sales'
        AND status = 'active'
        AND visibility_tier = 'public'
        AND 'sales' = ANY(allowed_roles)
    );

ALTER TABLE kb_company_judgment_revisions ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_company_judgment_revisions FORCE ROW LEVEL SECURITY;

CREATE POLICY rls_kb_jrev_select_staff ON kb_company_judgment_revisions
    FOR SELECT TO smb_staff
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'finance', 'admin')
    );

CREATE POLICY rls_kb_jrev_insert_boss ON kb_company_judgment_revisions
    FOR INSERT TO smb_staff
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    );

-- ============ 最小化权限与物理防删除/防篡改 ============
REVOKE ALL ON kb_company_judgment_rules FROM PUBLIC, smb_staff, smb_sales;
GRANT SELECT, INSERT, UPDATE ON kb_company_judgment_rules TO smb_staff;
GRANT SELECT ON kb_company_judgment_rules TO smb_sales;
GRANT USAGE, SELECT ON SEQUENCE kb_company_judgment_rules_rule_id_seq TO smb_staff;

REVOKE ALL ON kb_company_judgment_revisions FROM PUBLIC, smb_staff, smb_sales;
GRANT SELECT, INSERT ON kb_company_judgment_revisions TO smb_staff;
GRANT USAGE, SELECT ON SEQUENCE kb_company_judgment_revisions_revision_id_seq TO smb_staff;
"""

_DOWNGRADE_SQL = """
DROP TABLE IF EXISTS kb_company_judgment_revisions;
DROP TABLE IF EXISTS kb_company_judgment_rules;
"""


def upgrade() -> None:
    op.execute(_UPGRADE_SQL)


def downgrade() -> None:
    op.execute(_DOWNGRADE_SQL)
