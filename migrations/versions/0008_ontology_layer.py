"""0008 ontology_layer：自然键实体身份、待归属挂起区与单轨本体投影表。

严格遵循 V0.2 规划安全红线：
- 所有新增表均开启 ENABLE + FORCE ROW LEVEL SECURITY；
- 严禁物化视图与绕权 SECURITY DEFINER 函数；
- 视图 v_canonical_customers 显式声明 WITH (security_invoker = true)；
- 成本敏感表 std_sales_order_lines / std_return_lines 对 smb_sales 仅做新增非成本列授权；
- ingest_quarantine_rows 对 smb_sales 零授权。

Revision ID: 0007 -> 0008
"""

from __future__ import annotations

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

_STAFF = "('boss','finance','ops','scm','admin')"

_CUST_NK = (
    "(CASE WHEN c.key_quality = 'external_code' "
    "AND c.external_code IS NOT NULL AND c.external_code <> '' "
    "THEN 'cust:' || c.source_system || ':' || c.external_code "
    "ELSE 'cust:' || c.source_system || ':name:' || c.name END)"
)

_CUSTOMER_ASSIGNED_EXISTS = f"""
EXISTS (
    SELECT 1 FROM std_customers c
    JOIN std_assignments a
      ON a.tenant_id = c.tenant_id
     AND a.customer_id = c.customer_id
     AND a.rep_user_id = current_setting('app.user_id', true)
     AND a.valid_to IS NULL
    WHERE c.tenant_id = {{table}}.tenant_id
      AND (
          {_CUST_NK} = {{key_col}}
          OR EXISTS (
              SELECT 1 FROM ont_canonical_merges cm
              WHERE cm.tenant_id = c.tenant_id
                AND cm.entity_type = 'customer'
                AND cm.status = 'confirmed'
                AND cm.member_key = {_CUST_NK}
                AND cm.canonical_key = {{key_col}}
          )
      )
)
"""

_SOURCE_SYSTEM_TABLES = (
    "std_warehouses",
    "std_policies",
    "std_sales_orders",
    "std_deliveries",
    "std_returns",
    "std_purchase_orders",
    "std_payments",
    "std_inventory_moves",
    "std_stock_counts",
    "std_stock_count_lines",
    "std_settlements",
    "std_settlement_lines",
    "std_fee_items",
    "std_bank_receipts",
)

_LINE_NO_TABLES = (
    "std_sales_order_lines",
    "std_delivery_lines",
    "std_return_lines",
    "std_purchase_order_lines",
)

_DDL = f"""
-- ── 1. 既有表兼容增量：source_system / external_code 局部唯一 / source_line_no ──
ALTER TABLE std_customers
    ADD COLUMN IF NOT EXISTS source_system TEXT NOT NULL DEFAULT 'default',
    ADD COLUMN IF NOT EXISTS key_quality TEXT NOT NULL DEFAULT 'external_code'
        CHECK (key_quality IN ('external_code', 'name_fallback'));

CREATE UNIQUE INDEX IF NOT EXISTS uq_std_customers_source_code
    ON std_customers (tenant_id, source_system, external_code)
    WHERE external_code IS NOT NULL AND external_code <> '' AND key_quality = 'external_code';
"""

_ONTOLOGY_TABLES_DDL = f"""
-- ── 2. 商品事实按商品检索标签表 ──
CREATE TABLE kb_fact_product_tags (
    tenant_id     TEXT NOT NULL,
    fact_id       BIGINT NOT NULL REFERENCES kb_company_customer_facts(fact_id) ON DELETE CASCADE,
    canonical_sku TEXT NOT NULL,
    PRIMARY KEY (tenant_id, fact_id, canonical_sku)
);
CREATE INDEX ix_kb_fact_product_tags_sku ON kb_fact_product_tags (tenant_id, canonical_sku);
ALTER TABLE kb_fact_product_tags ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_fact_product_tags FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_kb_fact_product_tags_scope ON kb_fact_product_tags
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND (
            current_setting('app.role', true) IN {_STAFF}
            OR EXISTS (
                SELECT 1 FROM kb_company_customer_facts f
                JOIN std_assignments a
                  ON a.tenant_id = f.tenant_id
                 AND a.customer_id = f.customer_id
                 AND a.rep_user_id = current_setting('app.user_id', true)
                 AND a.valid_to IS NULL
                WHERE f.fact_id = kb_fact_product_tags.fact_id
            )
        )
    )
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
GRANT SELECT, INSERT, UPDATE, DELETE ON kb_fact_product_tags TO smb_staff;
GRANT SELECT ON kb_fact_product_tags TO smb_sales;

-- ── 3. 待归属挂起区（smb_sales 零权限）──
CREATE TABLE ingest_quarantine_rows (
    quarantine_id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id             TEXT NOT NULL,
    batch_id              BIGINT NOT NULL REFERENCES sync_batches(batch_id),
    source_system         TEXT NOT NULL,
    table_name            TEXT NOT NULL,
    natural_doc_key       TEXT NOT NULL,
    row_index             INTEGER NOT NULL,
    reason_code           TEXT NOT NULL CHECK (
        reason_code IN ('UNCONFIRMED_SKU', 'PACK_CONFLICT', 'UNKNOWN_CUSTOMER', 'AMBIGUOUS_SOURCE_LINE')
    ),
    reason_detail         TEXT NOT NULL,
    raw_payload           JSONB NOT NULL,
    affected_amount_cents BIGINT,
    status                TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'resolved', 'ignored')),
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at           TIMESTAMPTZ,
    UNIQUE (tenant_id, batch_id, table_name, row_index)
);
CREATE INDEX ix_quarantine_status ON ingest_quarantine_rows (tenant_id, status, reason_code);
ALTER TABLE ingest_quarantine_rows ENABLE ROW LEVEL SECURITY;
ALTER TABLE ingest_quarantine_rows FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_quarantine_tenant ON ingest_quarantine_rows
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
GRANT SELECT, INSERT, UPDATE, DELETE ON ingest_quarantine_rows TO smb_staff;
GRANT USAGE, SELECT ON SEQUENCE ingest_quarantine_rows_quarantine_id_seq TO smb_staff;

-- ── 4. 本体投影表（全自然键，无代理主键外键依赖，可随时 rebuild）──
CREATE TABLE ont_parties (
    tenant_id    TEXT NOT NULL,
    party_key    TEXT NOT NULL,
    party_code   TEXT NOT NULL,
    name         TEXT NOT NULL,
    party_kind   TEXT NOT NULL CHECK (party_kind IN ('manufacturer', 'supplier', 'platform', 'logistics')),
    status       TEXT NOT NULL DEFAULT 'confirmed' CHECK (status IN ('confirmed', 'retired')),
    evidence_ref TEXT NOT NULL DEFAULT '',
    confirmed_by TEXT NOT NULL DEFAULT '',
    confirmed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, party_key),
    UNIQUE (tenant_id, party_kind, name)
);
ALTER TABLE ont_parties ENABLE ROW LEVEL SECURITY;
ALTER TABLE ont_parties FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_ont_parties_scope ON ont_parties
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND (current_setting('app.role', true) IN {_STAFF} OR status = 'confirmed')
    )
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
GRANT SELECT, INSERT, UPDATE, DELETE ON ont_parties TO smb_staff;
GRANT SELECT ON ont_parties TO smb_sales;

CREATE TABLE ont_canonical_merges (
    tenant_id     TEXT NOT NULL,
    entity_type   TEXT NOT NULL CHECK (entity_type IN ('customer', 'product', 'party')),
    member_key    TEXT NOT NULL,
    canonical_key TEXT NOT NULL,
    is_survivor   BOOLEAN NOT NULL DEFAULT FALSE,
    status        TEXT NOT NULL DEFAULT 'confirmed' CHECK (status IN ('confirmed', 'revoked')),
    evidence_ref  TEXT NOT NULL DEFAULT '',
    confirmed_by  TEXT NOT NULL DEFAULT '',
    confirmed_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, entity_type, member_key)
);
CREATE INDEX ix_ont_merges_canonical ON ont_canonical_merges (tenant_id, entity_type, canonical_key);
ALTER TABLE ont_canonical_merges ENABLE ROW LEVEL SECURITY;
ALTER TABLE ont_canonical_merges FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_ont_merges_scope ON ont_canonical_merges
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND (
            current_setting('app.role', true) IN {_STAFF}
            OR (
                status = 'confirmed'
                AND (
                    entity_type <> 'customer'
                    OR EXISTS (
                        SELECT 1 FROM std_customers c
                        JOIN std_assignments a
                          ON a.tenant_id = c.tenant_id
                         AND a.customer_id = c.customer_id
                         AND a.rep_user_id = current_setting('app.user_id', true)
                         AND a.valid_to IS NULL
                        WHERE c.tenant_id = ont_canonical_merges.tenant_id
                          AND {_CUST_NK} = ont_canonical_merges.member_key
                    )
                )
            )
        )
    )
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
GRANT SELECT, INSERT, UPDATE, DELETE ON ont_canonical_merges TO smb_staff;
GRANT SELECT ON ont_canonical_merges TO smb_sales;

CREATE TABLE ont_product_packs (
    tenant_id       TEXT NOT NULL,
    pack_key        TEXT NOT NULL,
    canonical_sku   TEXT NOT NULL,
    unit_name       TEXT NOT NULL,
    base_unit       TEXT NOT NULL,
    units_per_trade NUMERIC(14,3) NOT NULL CHECK (units_per_trade > 0),
    gtin            TEXT,
    valid_from      DATE NOT NULL DEFAULT '-infinity',
    valid_to        DATE,
    status          TEXT NOT NULL DEFAULT 'confirmed' CHECK (status IN ('candidate', 'confirmed', 'retired')),
    evidence_ref    TEXT NOT NULL DEFAULT '',
    confirmed_by    TEXT NOT NULL DEFAULT '',
    confirmed_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, pack_key),
    CHECK (valid_to IS NULL OR valid_from <= valid_to)
);
CREATE UNIQUE INDEX uq_ont_packs_gtin_active
    ON ont_product_packs (tenant_id, gtin, valid_from)
    WHERE gtin IS NOT NULL AND gtin <> '' AND status = 'confirmed';
ALTER TABLE ont_product_packs ENABLE ROW LEVEL SECURITY;
ALTER TABLE ont_product_packs FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_ont_packs_scope ON ont_product_packs
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND (current_setting('app.role', true) IN {_STAFF} OR status = 'confirmed')
    )
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
GRANT SELECT, INSERT, UPDATE, DELETE ON ont_product_packs TO smb_staff;
GRANT SELECT ON ont_product_packs TO smb_sales;

CREATE TABLE ont_product_source_maps (
    tenant_id     TEXT NOT NULL,
    map_key       TEXT NOT NULL,
    source_system TEXT NOT NULL,
    source_sku    TEXT NOT NULL,
    source_unit   TEXT NOT NULL DEFAULT '',
    canonical_sku TEXT NOT NULL,
    pack_key      TEXT NOT NULL,
    valid_from    DATE NOT NULL DEFAULT '-infinity',
    valid_to      DATE,
    status        TEXT NOT NULL DEFAULT 'confirmed' CHECK (status IN ('candidate', 'confirmed', 'retired')),
    evidence_ref  TEXT NOT NULL DEFAULT '',
    confirmed_by  TEXT NOT NULL DEFAULT '',
    confirmed_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, map_key),
    CHECK (valid_to IS NULL OR valid_from <= valid_to)
);
CREATE INDEX ix_ont_source_maps_lookup
    ON ont_product_source_maps (tenant_id, source_system, source_sku, source_unit, valid_from);
ALTER TABLE ont_product_source_maps ENABLE ROW LEVEL SECURITY;
ALTER TABLE ont_product_source_maps FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_ont_source_maps_scope ON ont_product_source_maps
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND (current_setting('app.role', true) IN {_STAFF} OR status = 'confirmed')
    )
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
GRANT SELECT, INSERT, UPDATE, DELETE ON ont_product_source_maps TO smb_staff;
GRANT SELECT ON ont_product_source_maps TO smb_sales;

CREATE TABLE ont_entity_aliases (
    tenant_id     TEXT NOT NULL,
    alias_key     TEXT NOT NULL,
    entity_type   TEXT NOT NULL CHECK (
        entity_type IN ('customer', 'product', 'pack', 'warehouse', 'party', 'dimension_node')
    ),
    entity_key    TEXT NOT NULL,
    alias_text    TEXT NOT NULL,
    scope         TEXT NOT NULL DEFAULT 'company' CHECK (scope IN ('company', 'personal')),
    owner_user_id TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'confirmed' CHECK (status IN ('candidate', 'confirmed', 'rejected')),
    evidence_ref  TEXT NOT NULL DEFAULT '',
    confirmed_by  TEXT NOT NULL DEFAULT '',
    confirmed_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, alias_key)
);
CREATE INDEX ix_ont_aliases_trgm ON ont_entity_aliases USING gin (alias_text gin_trgm_ops);
CREATE INDEX ix_ont_aliases_entity ON ont_entity_aliases (tenant_id, entity_type, entity_key);
ALTER TABLE ont_entity_aliases ENABLE ROW LEVEL SECURITY;
ALTER TABLE ont_entity_aliases FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_ont_aliases_scope ON ont_entity_aliases
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND (
            (scope = 'personal' AND owner_user_id = current_setting('app.user_id', true))
            OR (
                scope = 'company'
                AND (
                    current_setting('app.role', true) IN {_STAFF}
                    OR (
                        status = 'confirmed'
                        AND (
                            entity_type <> 'customer'
                            OR {_CUSTOMER_ASSIGNED_EXISTS.format(table='ont_entity_aliases', key_col='ont_entity_aliases.entity_key')}
                        )
                    )
                )
            )
        )
    )
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
GRANT SELECT, INSERT, UPDATE, DELETE ON ont_entity_aliases TO smb_staff;
GRANT SELECT ON ont_entity_aliases TO smb_sales;

CREATE TABLE ont_dimensions (
    tenant_id          TEXT NOT NULL,
    dim_key            TEXT NOT NULL,
    name               TEXT NOT NULL,
    target_entity_type TEXT NOT NULL CHECK (target_entity_type IN ('customer', 'product', 'warehouse', 'party')),
    allow_multi_bind   BOOLEAN NOT NULL DEFAULT FALSE,
    PRIMARY KEY (tenant_id, dim_key)
);
ALTER TABLE ont_dimensions ENABLE ROW LEVEL SECURITY;
ALTER TABLE ont_dimensions FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_ont_dimensions_tenant ON ont_dimensions
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
GRANT SELECT, INSERT, UPDATE, DELETE ON ont_dimensions TO smb_staff;
GRANT SELECT ON ont_dimensions TO smb_sales;

CREATE TABLE ont_dimension_nodes (
    tenant_id       TEXT NOT NULL,
    node_key        TEXT NOT NULL,
    dim_key         TEXT NOT NULL,
    code            TEXT NOT NULL,
    name            TEXT NOT NULL,
    parent_node_key TEXT,
    depth           INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, node_key),
    UNIQUE (tenant_id, dim_key, code),
    FOREIGN KEY (tenant_id, dim_key) REFERENCES ont_dimensions(tenant_id, dim_key) ON DELETE CASCADE
);
ALTER TABLE ont_dimension_nodes ENABLE ROW LEVEL SECURITY;
ALTER TABLE ont_dimension_nodes FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_ont_dim_nodes_tenant ON ont_dimension_nodes
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
GRANT SELECT, INSERT, UPDATE, DELETE ON ont_dimension_nodes TO smb_staff;
GRANT SELECT ON ont_dimension_nodes TO smb_sales;

CREATE TABLE ont_entity_dimension_bindings (
    tenant_id    TEXT NOT NULL,
    binding_key  TEXT NOT NULL,
    entity_type  TEXT NOT NULL CHECK (entity_type IN ('customer', 'product', 'warehouse', 'party')),
    entity_key   TEXT NOT NULL,
    dim_key      TEXT NOT NULL,
    node_key     TEXT NOT NULL,
    valid_from   DATE NOT NULL DEFAULT '-infinity',
    valid_to     DATE,
    source       TEXT NOT NULL DEFAULT 'manual',
    evidence_ref TEXT NOT NULL DEFAULT '',
    confirmed_by TEXT NOT NULL DEFAULT '',
    confirmed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, binding_key),
    CHECK (valid_to IS NULL OR valid_from <= valid_to),
    FOREIGN KEY (tenant_id, node_key) REFERENCES ont_dimension_nodes(tenant_id, node_key) ON DELETE CASCADE
);
CREATE INDEX ix_ont_dim_bindings_lookup
    ON ont_entity_dimension_bindings (tenant_id, dim_key, entity_type, entity_key, valid_from);
ALTER TABLE ont_entity_dimension_bindings ENABLE ROW LEVEL SECURITY;
ALTER TABLE ont_entity_dimension_bindings FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_ont_dim_bindings_scope ON ont_entity_dimension_bindings
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND (
            current_setting('app.role', true) IN {_STAFF}
            OR entity_type <> 'customer'
            OR {_CUSTOMER_ASSIGNED_EXISTS.format(table='ont_entity_dimension_bindings', key_col='ont_entity_dimension_bindings.entity_key')}
        )
    )
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
GRANT SELECT, INSERT, UPDATE, DELETE ON ont_entity_dimension_bindings TO smb_staff;
GRANT SELECT ON ont_entity_dimension_bindings TO smb_sales;

CREATE TABLE ont_entity_attributes (
    tenant_id       TEXT NOT NULL,
    attr_record_key TEXT NOT NULL,
    entity_type     TEXT NOT NULL CHECK (entity_type IN ('customer', 'product', 'pack', 'warehouse', 'party')),
    entity_key      TEXT NOT NULL,
    attr_key        TEXT NOT NULL,
    value_type      TEXT NOT NULL CHECK (value_type IN ('text', 'number', 'bool', 'date')),
    value_text      TEXT,
    value_num       NUMERIC(18,4),
    value_bool      BOOLEAN,
    value_date      DATE,
    valid_from      DATE NOT NULL DEFAULT '-infinity',
    valid_to        DATE,
    evidence_ref    TEXT NOT NULL DEFAULT '',
    confirmed_by    TEXT NOT NULL DEFAULT '',
    confirmed_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, attr_record_key),
    CHECK (valid_to IS NULL OR valid_from <= valid_to)
);
CREATE INDEX ix_ont_attrs_lookup
    ON ont_entity_attributes (tenant_id, entity_type, entity_key, attr_key);
ALTER TABLE ont_entity_attributes ENABLE ROW LEVEL SECURITY;
ALTER TABLE ont_entity_attributes FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_ont_attrs_scope ON ont_entity_attributes
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND (
            current_setting('app.role', true) IN {_STAFF}
            OR entity_type <> 'customer'
            OR {_CUSTOMER_ASSIGNED_EXISTS.format(table='ont_entity_attributes', key_col='ont_entity_attributes.entity_key')}
        )
    )
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
GRANT SELECT, INSERT, UPDATE, DELETE ON ont_entity_attributes TO smb_staff;
GRANT SELECT ON ont_entity_attributes TO smb_sales;

CREATE TABLE ont_concept_params (
    tenant_id    TEXT NOT NULL,
    concept_key  TEXT NOT NULL,
    param_key    TEXT NOT NULL,
    param_value  JSONB NOT NULL,
    scope_filter TEXT NOT NULL DEFAULT 'ALL',
    evidence_ref TEXT NOT NULL DEFAULT '',
    confirmed_by TEXT NOT NULL DEFAULT '',
    confirmed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, concept_key, param_key, scope_filter)
);
ALTER TABLE ont_concept_params ENABLE ROW LEVEL SECURITY;
ALTER TABLE ont_concept_params FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_ont_concept_params_tenant ON ont_concept_params
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
GRANT SELECT, INSERT, UPDATE, DELETE ON ont_concept_params TO smb_staff;
GRANT SELECT ON ont_concept_params TO smb_sales;

CREATE TABLE ont_enabled_scenarios (
    tenant_id    TEXT NOT NULL,
    template_id  TEXT NOT NULL,
    title        TEXT NOT NULL,
    params       JSONB NOT NULL DEFAULT '{{}}'::jsonb,
    enabled      BOOLEAN NOT NULL DEFAULT TRUE,
    confirmed_by TEXT NOT NULL DEFAULT '',
    confirmed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, template_id)
);
ALTER TABLE ont_enabled_scenarios ENABLE ROW LEVEL SECURITY;
ALTER TABLE ont_enabled_scenarios FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_ont_scenarios_tenant ON ont_enabled_scenarios
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
GRANT SELECT, INSERT, UPDATE, DELETE ON ont_enabled_scenarios TO smb_staff;
GRANT SELECT ON ont_enabled_scenarios TO smb_sales;

-- ── 5. 安全视图：v_canonical_customers（必须开启 security_invoker）──
CREATE VIEW v_canonical_customers WITH (security_invoker = true) AS
SELECT
    c.customer_id,
    c.tenant_id,
    c.source_system,
    c.external_code,
    c.name,
    c.customer_role,
    c.billing_customer_id,
    c.parent_hq_id,
    c.platform_store_id,
    c.aliases,
    c.has_cooler,
    c.has_freezer,
    c.payment_term_days,
    c.key_quality,
    {_CUST_NK} AS natural_key,
    COALESCE(m.canonical_key, {_CUST_NK}) AS canonical_key
FROM std_customers c
LEFT JOIN ont_canonical_merges m
  ON m.tenant_id = c.tenant_id
 AND m.entity_type = 'customer'
 AND m.status = 'confirmed'
 AND m.member_key = {_CUST_NK};

GRANT SELECT ON v_canonical_customers TO smb_staff, smb_sales;
"""


def upgrade() -> None:
    op.execute(_DDL)
    for table in _SOURCE_SYSTEM_TABLES:
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS source_system TEXT NOT NULL DEFAULT 'default'")
    for table in _LINE_NO_TABLES:
        op.execute(
            f"ALTER TABLE {table} "
            "ADD COLUMN IF NOT EXISTS source_line_no TEXT, "
            "ADD COLUMN IF NOT EXISTS line_key_kind TEXT NOT NULL DEFAULT 'explicit' "
            "CHECK (line_key_kind IN ('explicit', 'file_ordinal'))"
        )
    op.execute("GRANT SELECT (source_line_no, line_key_kind) ON std_sales_order_lines TO smb_sales")
    op.execute("GRANT SELECT (source_line_no, line_key_kind) ON std_return_lines TO smb_sales")
    op.execute("GRANT SELECT (source_system, key_quality) ON std_customers TO smb_sales")
    op.execute(_ONTOLOGY_TABLES_DDL)


def downgrade() -> None:
    op.execute("DROP VIEW IF EXISTS v_canonical_customers")
    for table in (
        "ont_enabled_scenarios",
        "ont_concept_params",
        "ont_entity_attributes",
        "ont_entity_dimension_bindings",
        "ont_dimension_nodes",
        "ont_dimensions",
        "ont_entity_aliases",
        "ont_product_source_maps",
        "ont_product_packs",
        "ont_canonical_merges",
        "ont_parties",
        "ingest_quarantine_rows",
        "kb_fact_product_tags",
    ):
        op.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
    for table in reversed(_LINE_NO_TABLES):
        op.execute(
            f"ALTER TABLE {table} "
            "DROP COLUMN IF EXISTS line_key_kind, "
            "DROP COLUMN IF EXISTS source_line_no"
        )
    for table in reversed(_SOURCE_SYSTEM_TABLES):
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS source_system")
    op.execute("DROP INDEX IF EXISTS uq_std_customers_source_code")
    op.execute(
        "ALTER TABLE std_customers "
        "DROP COLUMN IF EXISTS key_quality, "
        "DROP COLUMN IF EXISTS source_system"
    )
