"""0009 ontology_links_and_rules：规则级跨源关系表、拒绝指纹与唯一载体视图。

严格遵循 V0.2 安全红线：
- 全部新增表开启 ENABLE + FORCE ROW LEVEL SECURITY；
- 严禁物化视图与绕权 SECURITY DEFINER 函数；
- 3 张唯一载体视图全部显式声明 WITH (security_invoker = true)；
- ont_link_rules / ont_rejected_candidates / ont_settlement_links / ont_fee_links /
  ont_receipt_links 及 v_link_fee_attribution / v_link_receipt_allocation 对 smb_sales 零授权；
- ont_party_links 对 smb_sales 仅开放已确认商品映射；ont_fulfillment_links 与
  ont_external_id_links 对 smb_sales 按本人有效片区收缩。

Revision ID: 0008 -> 0009
"""

from __future__ import annotations

from alembic import op

revision = "0009"
down_revision = "0008"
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
    WHERE c.tenant_id = ont_external_id_links.tenant_id
      AND (
          {_CUST_NK} = ont_external_id_links.entity_key
          OR EXISTS (
              SELECT 1 FROM ont_canonical_merges cm
              WHERE cm.tenant_id = c.tenant_id
                AND cm.entity_type = 'customer'
                AND cm.status = 'confirmed'
                AND cm.member_key = {_CUST_NK}
                AND cm.canonical_key = ont_external_id_links.entity_key
          )
      )
)
"""

_DDL = f"""
-- ── 1. 规则与拒绝指纹表（smb_sales 零授权） ──
CREATE TABLE ont_link_rules (
    tenant_id      TEXT NOT NULL,
    rule_id        TEXT NOT NULL,
    rule_version   INTEGER NOT NULL DEFAULT 1 CHECK (rule_version >= 1),
    link_type      TEXT NOT NULL CHECK (
        link_type IN (
            'FULFILLS_ORDER_LINE',
            'SETTLES_DOCUMENT',
            'FEE_FOR_ENTITY',
            'PAID_BY_RECEIPT',
            'PARTY_OF',
            'EXTERNAL_ID_OF'
        )
    ),
    matcher_kind   TEXT NOT NULL CHECK (
        matcher_kind IN (
            'prefix_strip',
            'regex_normalize',
            'exact_doc_no',
            'counterparty_party',
            'supplier_party',
            'sku_party',
            'benefit_ref',
            'external_code'
        )
    ),
    rule_spec      JSONB NOT NULL DEFAULT '{{}}'::jsonb,
    status         TEXT NOT NULL DEFAULT 'confirmed' CHECK (status IN ('confirmed', 'revoked')),
    evidence_ref   TEXT NOT NULL DEFAULT '',
    confirmed_by   TEXT NOT NULL DEFAULT '',
    confirmed_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    revoked_by     TEXT,
    revoked_reason TEXT,
    revoked_at     TIMESTAMPTZ,
    PRIMARY KEY (tenant_id, rule_id, rule_version)
);
ALTER TABLE ont_link_rules ENABLE ROW LEVEL SECURITY;
ALTER TABLE ont_link_rules FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_ont_link_rules_tenant ON ont_link_rules
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
GRANT SELECT, INSERT, UPDATE, DELETE ON ont_link_rules TO smb_staff;

CREATE TABLE ont_rejected_candidates (
    tenant_id        TEXT NOT NULL,
    fingerprint      TEXT NOT NULL,
    link_type        TEXT NOT NULL,
    from_natural_key TEXT NOT NULL,
    to_natural_key   TEXT NOT NULL,
    match_basis      TEXT NOT NULL DEFAULT '',
    reason           TEXT NOT NULL DEFAULT '',
    rejected_by      TEXT NOT NULL DEFAULT '',
    rejected_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, fingerprint)
);
ALTER TABLE ont_rejected_candidates ENABLE ROW LEVEL SECURITY;
ALTER TABLE ont_rejected_candidates FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_ont_rejected_tenant ON ont_rejected_candidates
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
GRANT SELECT, INSERT, UPDATE, DELETE ON ont_rejected_candidates TO smb_staff;

-- ── 2. 六张强类型专用关系表 ──
CREATE TABLE ont_fulfillment_links (
    tenant_id          TEXT NOT NULL,
    link_key           TEXT NOT NULL,
    source_kind        TEXT NOT NULL CHECK (source_kind IN ('delivery_line', 'return_line')),
    from_line_key      TEXT NOT NULL,
    to_order_line_key  TEXT NOT NULL,
    status             TEXT NOT NULL DEFAULT 'confirmed_by_instance'
        CHECK (status IN ('candidate', 'confirmed_by_rule', 'confirmed_by_instance', 'revoked')),
    rule_id            TEXT,
    rule_version       INTEGER,
    evidence_ref       TEXT NOT NULL DEFAULT '',
    confirmed_by       TEXT NOT NULL DEFAULT '',
    confirmed_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, link_key)
);
CREATE UNIQUE INDEX uq_ont_fulfillment_from_active
    ON ont_fulfillment_links (tenant_id, from_line_key)
    WHERE status IN ('confirmed_by_rule', 'confirmed_by_instance');
ALTER TABLE ont_fulfillment_links ENABLE ROW LEVEL SECURITY;
ALTER TABLE ont_fulfillment_links FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_ont_fulfillment_scope ON ont_fulfillment_links
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND (
            current_setting('app.role', true) IN {_STAFF}
            OR (
                status IN ('confirmed_by_rule', 'confirmed_by_instance')
                AND EXISTS (
                    SELECT 1 FROM std_sales_orders o
                    JOIN std_sales_order_lines l ON l.order_id = o.order_id
                    JOIN std_assignments a
                      ON a.tenant_id = o.tenant_id
                     AND a.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
                     AND a.rep_user_id = current_setting('app.user_id', true)
                     AND a.valid_to IS NULL
                    WHERE o.tenant_id = ont_fulfillment_links.tenant_id
                      AND (
                          'line:sales_order:' || o.source_system || ':' || o.doc_no || ':'
                          || COALESCE(l.source_line_no, l.line_id::text)
                      ) = ont_fulfillment_links.to_order_line_key
                )
            )
        )
    )
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
GRANT SELECT, INSERT, UPDATE, DELETE ON ont_fulfillment_links TO smb_staff;
GRANT SELECT ON ont_fulfillment_links TO smb_sales;

CREATE TABLE ont_settlement_links (
    tenant_id          TEXT NOT NULL,
    link_key           TEXT NOT NULL,
    settlement_doc_no  TEXT NOT NULL,
    settlement_line_no TEXT NOT NULL,
    from_line_key      TEXT NOT NULL,
    to_doc_type        TEXT NOT NULL CHECK (to_doc_type IN ('delivery', 'sales_order', 'return')),
    to_doc_key         TEXT NOT NULL,
    to_doc_no          TEXT NOT NULL,
    allocated_cents    BIGINT,
    status             TEXT NOT NULL DEFAULT 'confirmed_by_instance'
        CHECK (status IN ('candidate', 'confirmed_by_rule', 'confirmed_by_instance', 'revoked')),
    rule_id            TEXT,
    rule_version       INTEGER,
    evidence_ref       TEXT NOT NULL DEFAULT '',
    confirmed_by       TEXT NOT NULL DEFAULT '',
    confirmed_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, link_key)
);
CREATE UNIQUE INDEX uq_ont_settlement_line_target
    ON ont_settlement_links (tenant_id, from_line_key, to_doc_key)
    WHERE status IN ('confirmed_by_rule', 'confirmed_by_instance');
ALTER TABLE ont_settlement_links ENABLE ROW LEVEL SECURITY;
ALTER TABLE ont_settlement_links FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_ont_settlement_tenant ON ont_settlement_links
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
GRANT SELECT, INSERT, UPDATE, DELETE ON ont_settlement_links TO smb_staff;

CREATE TABLE ont_fee_links (
    tenant_id    TEXT NOT NULL,
    link_key     TEXT NOT NULL,
    fee_doc_no   TEXT NOT NULL,
    fee_line_no  TEXT NOT NULL,
    from_fee_key TEXT NOT NULL,
    target_type  TEXT NOT NULL CHECK (target_type IN ('settlement', 'product', 'customer', 'policy', 'party')),
    target_key   TEXT NOT NULL,
    target_ref   TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'confirmed_by_instance'
        CHECK (status IN ('candidate', 'confirmed_by_rule', 'confirmed_by_instance', 'revoked')),
    rule_id      TEXT,
    rule_version INTEGER,
    evidence_ref TEXT NOT NULL DEFAULT '',
    confirmed_by TEXT NOT NULL DEFAULT '',
    confirmed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, link_key)
);
CREATE UNIQUE INDEX uq_ont_fee_active
    ON ont_fee_links (tenant_id, fee_doc_no, fee_line_no, target_type)
    WHERE status IN ('confirmed_by_rule', 'confirmed_by_instance');
ALTER TABLE ont_fee_links ENABLE ROW LEVEL SECURITY;
ALTER TABLE ont_fee_links FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_ont_fee_tenant ON ont_fee_links
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
GRANT SELECT, INSERT, UPDATE, DELETE ON ont_fee_links TO smb_staff;

CREATE TABLE ont_receipt_links (
    tenant_id        TEXT NOT NULL,
    link_key         TEXT NOT NULL,
    receipt_doc_no   TEXT NOT NULL,
    from_receipt_key TEXT NOT NULL,
    target_doc_type  TEXT NOT NULL CHECK (target_doc_type IN ('settlement', 'fee')),
    target_doc_no    TEXT NOT NULL,
    target_doc_key   TEXT NOT NULL,
    allocated_cents  BIGINT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'confirmed_by_instance'
        CHECK (status IN ('candidate', 'confirmed_by_rule', 'confirmed_by_instance', 'revoked')),
    rule_id          TEXT,
    rule_version     INTEGER,
    evidence_ref     TEXT NOT NULL DEFAULT '',
    confirmed_by     TEXT NOT NULL DEFAULT '',
    confirmed_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, link_key)
);
CREATE UNIQUE INDEX uq_ont_receipt_target_active
    ON ont_receipt_links (tenant_id, receipt_doc_no, target_doc_type, target_doc_no)
    WHERE status IN ('confirmed_by_rule', 'confirmed_by_instance');
ALTER TABLE ont_receipt_links ENABLE ROW LEVEL SECURITY;
ALTER TABLE ont_receipt_links FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_ont_receipt_tenant ON ont_receipt_links
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
GRANT SELECT, INSERT, UPDATE, DELETE ON ont_receipt_links TO smb_staff;

CREATE TABLE ont_party_links (
    tenant_id    TEXT NOT NULL,
    link_key     TEXT NOT NULL,
    subject_type TEXT NOT NULL CHECK (
        subject_type IN ('product', 'purchase_order', 'settlement', 'policy', 'supplier_text', 'counterparty_text')
    ),
    subject_key  TEXT NOT NULL,
    party_key    TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'confirmed_by_instance'
        CHECK (status IN ('candidate', 'confirmed_by_rule', 'confirmed_by_instance', 'revoked')),
    rule_id      TEXT,
    rule_version INTEGER,
    evidence_ref TEXT NOT NULL DEFAULT '',
    confirmed_by TEXT NOT NULL DEFAULT '',
    confirmed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, link_key)
);
CREATE UNIQUE INDEX uq_ont_party_link_active
    ON ont_party_links (tenant_id, subject_type, subject_key)
    WHERE status IN ('confirmed_by_rule', 'confirmed_by_instance');
ALTER TABLE ont_party_links ENABLE ROW LEVEL SECURITY;
ALTER TABLE ont_party_links FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_ont_party_links_scope ON ont_party_links
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND (
            current_setting('app.role', true) IN {_STAFF}
            OR (
                status IN ('confirmed_by_rule', 'confirmed_by_instance')
                AND subject_type = 'product'
            )
        )
    )
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
GRANT SELECT, INSERT, UPDATE, DELETE ON ont_party_links TO smb_staff;
GRANT SELECT ON ont_party_links TO smb_sales;

CREATE TABLE ont_external_id_links (
    tenant_id       TEXT NOT NULL,
    link_key        TEXT NOT NULL,
    entity_type     TEXT NOT NULL CHECK (entity_type IN ('customer', 'product')),
    entity_key      TEXT NOT NULL,
    external_system TEXT NOT NULL,
    external_id     TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'confirmed_by_instance'
        CHECK (status IN ('candidate', 'confirmed_by_rule', 'confirmed_by_instance', 'revoked')),
    rule_id         TEXT,
    rule_version    INTEGER,
    evidence_ref    TEXT NOT NULL DEFAULT '',
    confirmed_by    TEXT NOT NULL DEFAULT '',
    confirmed_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, link_key)
);
CREATE UNIQUE INDEX uq_ont_ext_id_active
    ON ont_external_id_links (tenant_id, entity_type, external_system, external_id)
    WHERE status IN ('confirmed_by_rule', 'confirmed_by_instance');
ALTER TABLE ont_external_id_links ENABLE ROW LEVEL SECURITY;
ALTER TABLE ont_external_id_links FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_ont_ext_id_scope ON ont_external_id_links
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND (
            current_setting('app.role', true) IN {_STAFF}
            OR (
                status IN ('confirmed_by_rule', 'confirmed_by_instance')
                AND (entity_type = 'product' OR {_CUSTOMER_ASSIGNED_EXISTS})
            )
        )
    )
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
GRANT SELECT, INSERT, UPDATE, DELETE ON ont_external_id_links TO smb_staff;
GRANT SELECT ON ont_external_id_links TO smb_sales;

-- ── 3. 三张唯一载体视图（强制 security_invoker = true，绝不重复计数） ──
CREATE VIEW v_link_fulfillment WITH (security_invoker = true) AS
SELECT
    d.tenant_id,
    'delivery_line'::text AS source_kind,
    d.doc_no AS source_doc_no,
    dl.line_id AS source_line_id_pk,
    dl.product_id,
    dl.base_qty,
    d.is_reversal,
    d.business_date,
    ('line:delivery:' || d.source_system || ':' || d.doc_no || ':'
     || COALESCE(dl.source_line_no, dl.line_id::text)) AS from_line_key,
    CASE
        WHEN fk_sol.line_id IS NOT NULL THEN
            'line:sales_order:' || fk_o.source_system || ':' || fk_o.doc_no || ':'
            || COALESCE(fk_sol.source_line_no, fk_sol.line_id::text)
    END AS fk_order_line_key,
    fl.to_order_line_key AS link_order_line_key,
    COALESCE(
        CASE
            WHEN fk_sol.line_id IS NOT NULL THEN
                'line:sales_order:' || fk_o.source_system || ':' || fk_o.doc_no || ':'
                || COALESCE(fk_sol.source_line_no, fk_sol.line_id::text)
        END,
        fl.to_order_line_key
    ) AS effective_order_line_key,
    COALESCE(dl.source_line_id, link_sol.line_id) AS resolved_order_line_id,
    (
        fk_sol.line_id IS NOT NULL
        AND fl.to_order_line_key IS NOT NULL
        AND (
            'line:sales_order:' || fk_o.source_system || ':' || fk_o.doc_no || ':'
            || COALESCE(fk_sol.source_line_no, fk_sol.line_id::text)
        ) <> fl.to_order_line_key
    ) AS has_conflict,
    CASE
        WHEN fk_sol.line_id IS NOT NULL AND fl.to_order_line_key IS NOT NULL AND (
            'line:sales_order:' || fk_o.source_system || ':' || fk_o.doc_no || ':'
            || COALESCE(fk_sol.source_line_no, fk_sol.line_id::text)
        ) <> fl.to_order_line_key THEN 'conflict'
        WHEN fk_sol.line_id IS NOT NULL THEN 'fk'
        WHEN fl.to_order_line_key IS NOT NULL THEN 'link'
        ELSE 'unlinked'
    END AS carrier_used
FROM std_delivery_lines dl
JOIN std_deliveries d ON d.delivery_id = dl.delivery_id
LEFT JOIN std_sales_order_lines fk_sol ON fk_sol.line_id = dl.source_line_id
LEFT JOIN std_sales_orders fk_o ON fk_o.order_id = fk_sol.order_id
LEFT JOIN ont_fulfillment_links fl
  ON fl.tenant_id = d.tenant_id
 AND fl.source_kind = 'delivery_line'
 AND fl.status IN ('confirmed_by_rule', 'confirmed_by_instance')
 AND fl.from_line_key = (
     'line:delivery:' || d.source_system || ':' || d.doc_no || ':'
     || COALESCE(dl.source_line_no, dl.line_id::text)
 )
LEFT JOIN std_sales_orders link_o
  ON link_o.tenant_id = fl.tenant_id
 AND fl.to_order_line_key LIKE 'line:sales_order:' || link_o.source_system || ':' || link_o.doc_no || ':%'
LEFT JOIN std_sales_order_lines link_sol
  ON link_sol.order_id = link_o.order_id
 AND (
     'line:sales_order:' || link_o.source_system || ':' || link_o.doc_no || ':'
     || COALESCE(link_sol.source_line_no, link_sol.line_id::text)
 ) = fl.to_order_line_key
UNION ALL
SELECT
    r.tenant_id,
    'return_line'::text AS source_kind,
    r.doc_no AS source_doc_no,
    rl.line_id AS source_line_id_pk,
    rl.product_id,
    rl.base_qty,
    r.is_reversal,
    r.business_date,
    ('line:return:' || r.source_system || ':' || r.doc_no || ':'
     || COALESCE(rl.source_line_no, rl.line_id::text)) AS from_line_key,
    CASE
        WHEN fk_sol.line_id IS NOT NULL THEN
            'line:sales_order:' || fk_o.source_system || ':' || fk_o.doc_no || ':'
            || COALESCE(fk_sol.source_line_no, fk_sol.line_id::text)
    END AS fk_order_line_key,
    fl.to_order_line_key AS link_order_line_key,
    COALESCE(
        CASE
            WHEN fk_sol.line_id IS NOT NULL THEN
                'line:sales_order:' || fk_o.source_system || ':' || fk_o.doc_no || ':'
                || COALESCE(fk_sol.source_line_no, fk_sol.line_id::text)
        END,
        fl.to_order_line_key
    ) AS effective_order_line_key,
    COALESCE(rl.source_line_id, link_sol.line_id) AS resolved_order_line_id,
    (
        fk_sol.line_id IS NOT NULL
        AND fl.to_order_line_key IS NOT NULL
        AND (
            'line:sales_order:' || fk_o.source_system || ':' || fk_o.doc_no || ':'
            || COALESCE(fk_sol.source_line_no, fk_sol.line_id::text)
        ) <> fl.to_order_line_key
    ) AS has_conflict,
    CASE
        WHEN fk_sol.line_id IS NOT NULL AND fl.to_order_line_key IS NOT NULL AND (
            'line:sales_order:' || fk_o.source_system || ':' || fk_o.doc_no || ':'
            || COALESCE(fk_sol.source_line_no, fk_sol.line_id::text)
        ) <> fl.to_order_line_key THEN 'conflict'
        WHEN fk_sol.line_id IS NOT NULL THEN 'fk'
        WHEN fl.to_order_line_key IS NOT NULL THEN 'link'
        ELSE 'unlinked'
    END AS carrier_used
FROM std_return_lines rl
JOIN std_returns r ON r.return_id = rl.return_id
LEFT JOIN std_sales_order_lines fk_sol ON fk_sol.line_id = rl.source_line_id
LEFT JOIN std_sales_orders fk_o ON fk_o.order_id = fk_sol.order_id
LEFT JOIN ont_fulfillment_links fl
  ON fl.tenant_id = r.tenant_id
 AND fl.source_kind = 'return_line'
 AND fl.status IN ('confirmed_by_rule', 'confirmed_by_instance')
 AND fl.from_line_key = (
     'line:return:' || r.source_system || ':' || r.doc_no || ':'
     || COALESCE(rl.source_line_no, rl.line_id::text)
 )
LEFT JOIN std_sales_orders link_o
  ON link_o.tenant_id = fl.tenant_id
 AND fl.to_order_line_key LIKE 'line:sales_order:' || link_o.source_system || ':' || link_o.doc_no || ':%'
LEFT JOIN std_sales_order_lines link_sol
  ON link_sol.order_id = link_o.order_id
 AND (
     'line:sales_order:' || link_o.source_system || ':' || link_o.doc_no || ':'
     || COALESCE(link_sol.source_line_no, link_sol.line_id::text)
 ) = fl.to_order_line_key;

GRANT SELECT ON v_link_fulfillment TO smb_staff, smb_sales;

CREATE VIEW v_link_fee_attribution WITH (security_invoker = true) AS
SELECT
    f.tenant_id,
    f.doc_no,
    f.line_no,
    f.business_date,
    f.charge_type,
    f.amount_cents,
    f.benefit_ref,
    f.settlement_doc_no AS fk_settlement_doc_no,
    fl_set.target_ref AS link_settlement_doc_no,
    COALESCE(f.settlement_doc_no, fl_set.target_ref) AS effective_settlement_doc_no,
    f.sku AS fk_sku,
    fl_sku.target_ref AS link_sku,
    COALESCE(f.sku, fl_sku.target_ref) AS effective_sku,
    fl_party.target_key AS party_key,
    fl_cust.target_key AS customer_key,
    fl_pol.target_key AS policy_key,
    (
        (
            f.settlement_doc_no IS NOT NULL
            AND fl_set.target_ref IS NOT NULL
            AND f.settlement_doc_no <> fl_set.target_ref
        )
        OR (
            f.sku IS NOT NULL
            AND fl_sku.target_ref IS NOT NULL
            AND f.sku <> fl_sku.target_ref
        )
    ) AS has_conflict
FROM std_fee_items f
LEFT JOIN ont_fee_links fl_set
  ON fl_set.tenant_id = f.tenant_id
 AND fl_set.fee_doc_no = f.doc_no
 AND fl_set.fee_line_no = f.line_no
 AND fl_set.target_type = 'settlement'
 AND fl_set.status IN ('confirmed_by_rule', 'confirmed_by_instance')
LEFT JOIN ont_fee_links fl_sku
  ON fl_sku.tenant_id = f.tenant_id
 AND fl_sku.fee_doc_no = f.doc_no
 AND fl_sku.fee_line_no = f.line_no
 AND fl_sku.target_type = 'product'
 AND fl_sku.status IN ('confirmed_by_rule', 'confirmed_by_instance')
LEFT JOIN ont_fee_links fl_party
  ON fl_party.tenant_id = f.tenant_id
 AND fl_party.fee_doc_no = f.doc_no
 AND fl_party.fee_line_no = f.line_no
 AND fl_party.target_type = 'party'
 AND fl_party.status IN ('confirmed_by_rule', 'confirmed_by_instance')
LEFT JOIN ont_fee_links fl_cust
  ON fl_cust.tenant_id = f.tenant_id
 AND fl_cust.fee_doc_no = f.doc_no
 AND fl_cust.fee_line_no = f.line_no
 AND fl_cust.target_type = 'customer'
 AND fl_cust.status IN ('confirmed_by_rule', 'confirmed_by_instance')
LEFT JOIN ont_fee_links fl_pol
  ON fl_pol.tenant_id = f.tenant_id
 AND fl_pol.fee_doc_no = f.doc_no
 AND fl_pol.fee_line_no = f.line_no
 AND fl_pol.target_type = 'policy'
 AND fl_pol.status IN ('confirmed_by_rule', 'confirmed_by_instance');

GRANT SELECT ON v_link_fee_attribution TO smb_staff;

CREATE VIEW v_link_receipt_allocation WITH (security_invoker = true) AS
SELECT
    b.tenant_id,
    b.doc_no AS receipt_doc_no,
    b.business_date,
    b.amount_cents AS receipt_total_cents,
    rl.target_doc_type,
    rl.target_doc_no,
    rl.allocated_cents,
    'link'::text AS carrier_used,
    (
        b.settlement_doc_no IS NOT NULL
        AND NOT EXISTS (
            SELECT 1 FROM ont_receipt_links rl2
            WHERE rl2.tenant_id = b.tenant_id
              AND rl2.receipt_doc_no = b.doc_no
              AND rl2.status IN ('confirmed_by_rule', 'confirmed_by_instance')
              AND rl2.target_doc_type = 'settlement'
              AND rl2.target_doc_no = b.settlement_doc_no
        )
    ) AS has_conflict
FROM std_bank_receipts b
JOIN ont_receipt_links rl
  ON rl.tenant_id = b.tenant_id
 AND rl.receipt_doc_no = b.doc_no
 AND rl.status IN ('confirmed_by_rule', 'confirmed_by_instance')
UNION ALL
SELECT
    b.tenant_id,
    b.doc_no AS receipt_doc_no,
    b.business_date,
    b.amount_cents AS receipt_total_cents,
    CASE WHEN b.settlement_doc_no IS NOT NULL THEN 'settlement' ELSE NULL END AS target_doc_type,
    b.settlement_doc_no AS target_doc_no,
    b.amount_cents AS allocated_cents,
    CASE WHEN b.settlement_doc_no IS NOT NULL THEN 'fk' ELSE 'unlinked' END AS carrier_used,
    FALSE AS has_conflict
FROM std_bank_receipts b
WHERE NOT EXISTS (
    SELECT 1 FROM ont_receipt_links rl
    WHERE rl.tenant_id = b.tenant_id
      AND rl.receipt_doc_no = b.doc_no
      AND rl.status IN ('confirmed_by_rule', 'confirmed_by_instance')
);

GRANT SELECT ON v_link_receipt_allocation TO smb_staff;
"""


def upgrade() -> None:
    op.execute(_DDL)


def downgrade() -> None:
    for view in ("v_link_receipt_allocation", "v_link_fee_attribution", "v_link_fulfillment"):
        op.execute(f"DROP VIEW IF EXISTS {view}")
    for table in (
        "ont_external_id_links",
        "ont_party_links",
        "ont_receipt_links",
        "ont_fee_links",
        "ont_settlement_links",
        "ont_fulfillment_links",
        "ont_rejected_candidates",
        "ont_link_rules",
    ):
        op.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
