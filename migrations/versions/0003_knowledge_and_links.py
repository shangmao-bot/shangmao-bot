"""0003 knowledge_and_links：个人/公司双库、录音归档、事项-订单关联、培训储备表。

权限铁律：
- kb_personal_records：RLS 锁死 owner_user_id（连老板也只看自己的）；
- 公司档事实：必须经 5 秒确认卡从个人库晋级，RLS 按片区授权；
- kb_matter_order_links：UNIQUE(matter_id, erp_order_line_id) 防重复计数；
- 个人原文绝不出现在公司档，公司档只存晋级后的事实文本。

Revision ID: 0002 -> 0003
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

_DDL = """
CREATE TABLE kb_personal_records (
    record_id        BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id        TEXT NOT NULL,
    owner_user_id    TEXT NOT NULL,
    source           TEXT NOT NULL CHECK (source IN ('badge_mcp','voice_memo','wecom_note')),
    content_text     TEXT NOT NULL,
    recorded_at      TIMESTAMPTZ NOT NULL,
    speaker_label    TEXT,
    consent_status   TEXT NOT NULL DEFAULT 'unknown'
        CHECK (consent_status IN ('unknown','consented','declined')),
    retention_days   INTEGER NOT NULL DEFAULT 90,
    external_ref     TEXT,
    idempotency_key  TEXT NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, owner_user_id, idempotency_key)
);
CREATE INDEX ix_kb_personal_owner ON kb_personal_records(tenant_id, owner_user_id);

CREATE TABLE kb_customer_matters (
    matter_id        BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id        TEXT NOT NULL,
    customer_id      BIGINT NOT NULL REFERENCES std_customers(customer_id),
    matter_text      TEXT NOT NULL,
    speaker_role     TEXT,
    status           TEXT NOT NULL DEFAULT 'pending_confirm'
        CHECK (status IN ('pending_confirm','confirmed','rejected')),
    source_record_id BIGINT NOT NULL REFERENCES kb_personal_records(record_id),
    created_by       TEXT NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    confirmed_at     TIMESTAMPTZ
);
CREATE INDEX ix_kb_matters_customer ON kb_customer_matters(tenant_id, customer_id);

CREATE TABLE kb_company_customer_facts (
    fact_id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id         TEXT NOT NULL,
    customer_id       BIGINT NOT NULL REFERENCES std_customers(customer_id),
    fact_text         TEXT NOT NULL,
    fact_kind         TEXT NOT NULL DEFAULT 'progress',
    speaker_role      TEXT,
    supersedes_fact_id BIGINT REFERENCES kb_company_customer_facts(fact_id),
    source_matter_id  BIGINT NOT NULL REFERENCES kb_customer_matters(matter_id),
    created_by        TEXT NOT NULL,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    embedding         __EMBEDDING_COLUMN_TYPE__
);
CREATE INDEX ix_kb_facts_customer ON kb_company_customer_facts(tenant_id, customer_id);

CREATE TABLE kb_matter_order_links (
    link_id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id         TEXT NOT NULL,
    matter_id         BIGINT NOT NULL REFERENCES kb_customer_matters(matter_id),
    erp_order_line_id BIGINT NOT NULL REFERENCES std_sales_order_lines(line_id),
    link_status       TEXT NOT NULL
        CHECK (link_status IN ('confirmed_by_ref','candidate_unconfirmed')),
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (matter_id, erp_order_line_id)   -- 防重复计数
);

CREATE TABLE kb_training_materials (
    material_id      BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id        TEXT NOT NULL,
    title            TEXT NOT NULL,
    content          TEXT NOT NULL,
    authorized_scope TEXT NOT NULL DEFAULT 'internal',
    source_fact_id   BIGINT REFERENCES kb_company_customer_facts(fact_id),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ============ RLS ============
ALTER TABLE kb_personal_records ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_personal_records FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_personal_kb_strict_owner ON kb_personal_records
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND owner_user_id = current_setting('app.user_id', true)
    )
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND owner_user_id = current_setting('app.user_id', true)
    );

ALTER TABLE kb_customer_matters ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_customer_matters FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_matters_scope ON kb_customer_matters
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND (
            current_setting('app.role', true) IN ('boss','finance','ops','scm','admin')
            OR EXISTS (
                SELECT 1 FROM std_assignments a
                WHERE a.tenant_id = kb_customer_matters.tenant_id
                  AND a.customer_id = kb_customer_matters.customer_id
                  AND a.rep_user_id = current_setting('app.user_id', true)
                  AND a.valid_to IS NULL
            )
        )
    )
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

ALTER TABLE kb_company_customer_facts ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_company_customer_facts FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_facts_scope ON kb_company_customer_facts
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND (
            current_setting('app.role', true) IN ('boss','finance','ops','scm','admin')
            OR EXISTS (
                SELECT 1 FROM std_assignments a
                WHERE a.tenant_id = kb_company_customer_facts.tenant_id
                  AND a.customer_id = kb_company_customer_facts.customer_id
                  AND a.rep_user_id = current_setting('app.user_id', true)
                  AND a.valid_to IS NULL
            )
        )
    )
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

ALTER TABLE kb_matter_order_links ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_matter_order_links FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_links_tenant ON kb_matter_order_links
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

ALTER TABLE kb_training_materials ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_training_materials FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_training_tenant ON kb_training_materials
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

-- 组角色授权：职员全量；业务员看不到任何个人库原文
GRANT SELECT, INSERT, UPDATE, DELETE ON kb_personal_records TO smb_staff;
GRANT SELECT, INSERT, UPDATE, DELETE ON kb_customer_matters TO smb_staff;
GRANT SELECT, INSERT, UPDATE, DELETE ON kb_company_customer_facts TO smb_staff;
GRANT SELECT, INSERT, UPDATE, DELETE ON kb_matter_order_links TO smb_staff;
GRANT SELECT, INSERT, UPDATE, DELETE ON kb_training_materials TO smb_staff;
GRANT USAGE, SELECT ON SEQUENCE kb_personal_records_record_id_seq TO smb_staff;
GRANT USAGE, SELECT ON SEQUENCE kb_customer_matters_matter_id_seq TO smb_staff;
GRANT USAGE, SELECT ON SEQUENCE kb_company_customer_facts_fact_id_seq TO smb_staff;
GRANT USAGE, SELECT ON SEQUENCE kb_matter_order_links_link_id_seq TO smb_staff;
GRANT USAGE, SELECT ON SEQUENCE kb_training_materials_material_id_seq TO smb_staff;

GRANT SELECT ON kb_customer_matters TO smb_sales;
GRANT SELECT ON kb_company_customer_facts TO smb_sales;
GRANT SELECT ON kb_matter_order_links TO smb_sales;
"""


def upgrade() -> None:
    bind = op.get_bind()
    has_vector = bool(
        bind.execute(sa.text("SELECT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'vector')")).scalar()
    )
    if not has_vector:
        has_ext = bool(
            bind.execute(
                sa.text("SELECT EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'vector')")
            ).scalar()
        )
        if has_ext:
            op.execute("CREATE EXTENSION IF NOT EXISTS vector")
            has_vector = True
    embedding_type = "vector(1536)" if has_vector else "TEXT"
    op.execute(_DDL.replace("__EMBEDDING_COLUMN_TYPE__", embedding_type))


def downgrade() -> None:
    for t in [
        "kb_training_materials", "kb_matter_order_links",
        "kb_company_customer_facts", "kb_customer_matters", "kb_personal_records",
    ]:
        op.execute(f"DROP TABLE IF EXISTS {t} CASCADE")
