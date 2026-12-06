"""0030 知识库回流导出签认留痕表（FORCE RLS + 仅老板/管理员只追加不可篡改）。"""

from __future__ import annotations

from alembic import op

revision = "0030_kb_feedback_export_audit"
down_revision = "0029_sales_rls_source_cutover"
branch_labels = None
depends_on = None

_UPGRADE_SQL = """
CREATE TABLE diag_kb_export_approvals (
    export_id               TEXT PRIMARY KEY,
    tenant_id               TEXT NOT NULL,
    instance_pseudo_id      TEXT NOT NULL,
    wire_payload_version    TEXT NOT NULL,
    taxonomy_sha256         TEXT NOT NULL,
    pack_sha256             TEXT NOT NULL,
    preview_sha256          TEXT NOT NULL,
    approved_by             TEXT NOT NULL,
    approved_role           TEXT NOT NULL,
    exported_item_count     INTEGER NOT NULL DEFAULT 0,
    marked_proposal_ids_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_kbexp_id_shape CHECK (export_id ~ '^kbexp_[0-9a-f]{20}$'),
    CONSTRAINT ck_kbexp_pack_sha_len CHECK (char_length(pack_sha256) = 64),
    CONSTRAINT ck_kbexp_preview_eq_pack CHECK (preview_sha256 = pack_sha256)
);

CREATE INDEX ix_diag_kb_export_tenant_time
    ON diag_kb_export_approvals (tenant_id, created_at DESC);

CREATE UNIQUE INDEX ux_diag_kb_export_tenant_pack_sha
    ON diag_kb_export_approvals (tenant_id, pack_sha256);

ALTER TABLE diag_kb_export_approvals ENABLE ROW LEVEL SECURITY;
ALTER TABLE diag_kb_export_approvals FORCE ROW LEVEL SECURITY;

CREATE POLICY rls_diag_kb_export_staff_select ON diag_kb_export_approvals
    FOR SELECT TO smb_staff
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    );

CREATE POLICY rls_diag_kb_export_staff_insert ON diag_kb_export_approvals
    FOR INSERT TO smb_staff
    WITH CHECK (
        tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'admin')
    );

REVOKE ALL ON diag_kb_export_approvals FROM PUBLIC, smb_app, smb_staff, smb_sales;
GRANT SELECT, INSERT ON diag_kb_export_approvals TO smb_staff;
"""

_DOWNGRADE_SQL = """
DROP TABLE IF EXISTS diag_kb_export_approvals;
"""


def upgrade() -> None:
    op.execute(_UPGRADE_SQL)


def downgrade() -> None:
    op.execute(_DOWNGRADE_SQL)
