"""WO-55 应收账龄分档、应付账款到期节奏与经营资金占用底座迁移。

变更清单（严格可逆，承接 0039_wo54_audit_remediation）：
1. 扩展 std_ar_snapshots：新增快照覆盖范围、自然账龄四档+未知档+贷方预收、合同逾期分档与来源标记，
   加 DB 勾稽 CHECK（erp_native 时四档+未知档-贷方预收 == balance_cents）；
   同时将 smb_sales 对 std_ar_snapshots 的表级 SELECT 收紧为显式基础列白名单，防止新列自动泄露；
2. 新增 std_ap_snapshots：供应商应付/预付独立毛额（payable_cents >= 0, prepayment_cents >= 0,
   balance_cents = payable_cents - prepayment_cents）、滚动五档到期（合计 == payable_cents）、
   ENABLE + FORCE ROW LEVEL SECURITY、smb_sales 零权限、smb_staff 仅 boss/finance/admin 可读写；
3. 为 raw_documents 增设 RESTRICTIVE 策略，防止 ops/scm 通过原始留痕旁路读取 ap_snapshots 载荷。
"""

from __future__ import annotations

from alembic import op

revision = "0040_ar_aging_ap_working_capital"
down_revision = "0039_wo54_audit_remediation"
branch_labels = None
depends_on = None

_UPGRADE_SQL = """
-- 1. 扩展 std_ar_snapshots（向后兼容旧批次，严守三态与勾稽约束）
ALTER TABLE public.std_ar_snapshots
    ADD COLUMN IF NOT EXISTS snapshot_scope TEXT NOT NULL DEFAULT 'full',
    ADD COLUMN IF NOT EXISTS bucket_0_30_cents BIGINT NULL,
    ADD COLUMN IF NOT EXISTS bucket_31_60_cents BIGINT NULL,
    ADD COLUMN IF NOT EXISTS bucket_61_90_cents BIGINT NULL,
    ADD COLUMN IF NOT EXISTS bucket_91_plus_cents BIGINT NULL,
    ADD COLUMN IF NOT EXISTS bucket_unknown_cents BIGINT NULL,
    ADD COLUMN IF NOT EXISTS credit_balance_cents BIGINT NULL,
    ADD COLUMN IF NOT EXISTS overdue_1_30_cents BIGINT NULL,
    ADD COLUMN IF NOT EXISTS overdue_31_60_cents BIGINT NULL,
    ADD COLUMN IF NOT EXISTS overdue_61_plus_cents BIGINT NULL,
    ADD COLUMN IF NOT EXISTS overdue_unknown_cents BIGINT NULL,
    ADD COLUMN IF NOT EXISTS aging_source TEXT NULL,
    ADD COLUMN IF NOT EXISTS overdue_source TEXT NULL;

ALTER TABLE public.std_ar_snapshots
    DROP CONSTRAINT IF EXISTS ck_std_ar_snapshots_scope,
    DROP CONSTRAINT IF EXISTS ck_std_ar_snapshots_aging_source,
    DROP CONSTRAINT IF EXISTS ck_std_ar_snapshots_overdue_source,
    DROP CONSTRAINT IF EXISTS ck_std_ar_snapshots_buckets_nonneg,
    DROP CONSTRAINT IF EXISTS ck_std_ar_snapshots_overdue_nonneg,
    DROP CONSTRAINT IF EXISTS ck_std_ar_snapshots_aging_eq,
    ADD CONSTRAINT ck_std_ar_snapshots_scope
        CHECK (snapshot_scope IN ('full', 'partial')),
    ADD CONSTRAINT ck_std_ar_snapshots_aging_source
        CHECK (
            aging_source IS NULL
            OR aging_source IN ('erp_native', 'missing', 'conflict')
        ),
    ADD CONSTRAINT ck_std_ar_snapshots_overdue_source
        CHECK (
            overdue_source IS NULL
            OR overdue_source IN ('erp_native', 'term_derived', 'missing', 'conflict')
        ),
    ADD CONSTRAINT ck_std_ar_snapshots_buckets_nonneg
        CHECK (
            (bucket_0_30_cents IS NULL OR bucket_0_30_cents >= 0)
            AND (bucket_31_60_cents IS NULL OR bucket_31_60_cents >= 0)
            AND (bucket_61_90_cents IS NULL OR bucket_61_90_cents >= 0)
            AND (bucket_91_plus_cents IS NULL OR bucket_91_plus_cents >= 0)
            AND (bucket_unknown_cents IS NULL OR bucket_unknown_cents >= 0)
            AND (credit_balance_cents IS NULL OR credit_balance_cents >= 0)
        ),
    ADD CONSTRAINT ck_std_ar_snapshots_overdue_nonneg
        CHECK (
            (overdue_1_30_cents IS NULL OR overdue_1_30_cents >= 0)
            AND (overdue_31_60_cents IS NULL OR overdue_31_60_cents >= 0)
            AND (overdue_61_plus_cents IS NULL OR overdue_61_plus_cents >= 0)
            AND (overdue_unknown_cents IS NULL OR overdue_unknown_cents >= 0)
        ),
    ADD CONSTRAINT ck_std_ar_snapshots_aging_eq
        CHECK (
            aging_source IS DISTINCT FROM 'erp_native'
            OR (
                bucket_0_30_cents IS NOT NULL
                AND bucket_31_60_cents IS NOT NULL
                AND bucket_61_90_cents IS NOT NULL
                AND bucket_91_plus_cents IS NOT NULL
                AND bucket_unknown_cents IS NOT NULL
                AND credit_balance_cents IS NOT NULL
                AND (
                    bucket_0_30_cents
                    + bucket_31_60_cents
                    + bucket_61_90_cents
                    + bucket_91_plus_cents
                    + bucket_unknown_cents
                    - credit_balance_cents
                ) = balance_cents
            )
        );

CREATE INDEX IF NOT EXISTS ix_std_ar_snapshots_tenant_cust_date
    ON public.std_ar_snapshots (tenant_id, customer_id, snapshot_date DESC, snapshot_id DESC);
CREATE INDEX IF NOT EXISTS ix_std_ar_snapshots_tenant_date_scope
    ON public.std_ar_snapshots (tenant_id, snapshot_date DESC, snapshot_scope);

-- 收紧 smb_sales 对 std_ar_snapshots 的表级授权，仅保留原基础 6 列白名单
REVOKE SELECT ON public.std_ar_snapshots FROM smb_sales;
GRANT SELECT (snapshot_id, tenant_id, snapshot_date, customer_id, balance_cents, synced_at)
    ON public.std_ar_snapshots TO smb_sales;

-- 2. 新增 std_ap_snapshots（供应商应付/预付独立毛额与滚动五档到期快照）
CREATE TABLE public.std_ap_snapshots (
    snapshot_id       BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id         TEXT NOT NULL,
    snapshot_date     DATE NOT NULL,
    snapshot_scope    TEXT NOT NULL DEFAULT 'full',
    supplier_code     TEXT NOT NULL,
    supplier_name     TEXT NOT NULL,
    party_key         TEXT NULL,
    brand_code        TEXT NULL,
    balance_cents     BIGINT NOT NULL,
    payable_cents     BIGINT NULL,
    prepayment_cents  BIGINT NULL,
    overdue_cents     BIGINT NULL,
    due_7d_cents      BIGINT NULL,
    due_30d_cents     BIGINT NULL,
    due_later_cents   BIGINT NULL,
    due_unknown_cents BIGINT NULL,
    maturity_source   TEXT NOT NULL DEFAULT 'missing',
    batch_id          BIGINT NULL REFERENCES public.sync_batches(batch_id),
    synced_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_std_ap_snapshots_key UNIQUE (tenant_id, snapshot_date, supplier_code),
    CONSTRAINT ck_std_ap_snapshots_scope CHECK (snapshot_scope IN ('full', 'partial')),
    CONSTRAINT ck_std_ap_snapshots_supplier_nonempty CHECK (
        btrim(supplier_code) <> '' AND btrim(supplier_name) <> ''
    ),
    CONSTRAINT ck_std_ap_snapshots_gross_nonneg CHECK (
        (payable_cents IS NULL OR payable_cents >= 0)
        AND (prepayment_cents IS NULL OR prepayment_cents >= 0)
    ),
    CONSTRAINT ck_std_ap_snapshots_gross_pair CHECK (
        (payable_cents IS NULL AND prepayment_cents IS NULL)
        OR (
            payable_cents IS NOT NULL
            AND prepayment_cents IS NOT NULL
            AND balance_cents = payable_cents - prepayment_cents
        )
    ),
    CONSTRAINT ck_std_ap_snapshots_due_nonneg CHECK (
        (overdue_cents IS NULL OR overdue_cents >= 0)
        AND (due_7d_cents IS NULL OR due_7d_cents >= 0)
        AND (due_30d_cents IS NULL OR due_30d_cents >= 0)
        AND (due_later_cents IS NULL OR due_later_cents >= 0)
        AND (due_unknown_cents IS NULL OR due_unknown_cents >= 0)
    ),
    CONSTRAINT ck_std_ap_snapshots_maturity_source CHECK (
        maturity_source IN ('erp_native', 'missing', 'conflict')
    ),
    CONSTRAINT ck_std_ap_snapshots_maturity_eq CHECK (
        maturity_source <> 'erp_native'
        OR (
            payable_cents IS NOT NULL
            AND overdue_cents IS NOT NULL
            AND due_7d_cents IS NOT NULL
            AND due_30d_cents IS NOT NULL
            AND due_later_cents IS NOT NULL
            AND due_unknown_cents IS NOT NULL
            AND (
                overdue_cents
                + due_7d_cents
                + due_30d_cents
                + due_later_cents
                + due_unknown_cents
            ) = payable_cents
        )
    )
);

CREATE INDEX ix_std_ap_snapshots_tenant_date_scope
    ON public.std_ap_snapshots (tenant_id, snapshot_date DESC, snapshot_scope);
CREATE INDEX ix_std_ap_snapshots_tenant_brand
    ON public.std_ap_snapshots (tenant_id, snapshot_date DESC, brand_code)
    WHERE brand_code IS NOT NULL;
CREATE INDEX ix_std_ap_snapshots_tenant_batch
    ON public.std_ap_snapshots (tenant_id, batch_id)
    WHERE batch_id IS NOT NULL;

ALTER TABLE public.std_ap_snapshots ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.std_ap_snapshots FORCE ROW LEVEL SECURITY;

CREATE POLICY rls_std_ap_snapshots_finance ON public.std_ap_snapshots
    FOR ALL
    TO smb_staff
    USING (
        current_user = 'smb_staff'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'finance', 'admin')
    )
    WITH CHECK (
        current_user = 'smb_staff'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN ('boss', 'finance', 'admin')
    );

REVOKE ALL ON TABLE public.std_ap_snapshots FROM PUBLIC, smb_app, smb_staff, smb_sales;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.std_ap_snapshots TO smb_staff;

DO $$
DECLARE
    v_seq TEXT;
BEGIN
    v_seq := pg_get_serial_sequence('public.std_ap_snapshots', 'snapshot_id');
    IF v_seq IS NOT NULL THEN
        EXECUTE format(
            'REVOKE ALL ON SEQUENCE %s FROM PUBLIC, smb_app, smb_staff, smb_sales',
            v_seq
        );
        EXECUTE format('GRANT USAGE, SELECT ON SEQUENCE %s TO smb_staff', v_seq);
    END IF;
END $$;

-- 3. 封堵 raw_documents 旁路：ops/scm 严禁读取 ap_snapshots 原始留痕
DROP POLICY IF EXISTS rls_raw_documents_ap_finance_only ON public.raw_documents;
CREATE POLICY rls_raw_documents_ap_finance_only ON public.raw_documents
    AS RESTRICTIVE
    FOR ALL
    TO smb_staff
    USING (
        doc_type <> 'ap_snapshots'
        OR current_setting('app.role', true) IN ('boss', 'finance', 'admin')
    )
    WITH CHECK (
        doc_type <> 'ap_snapshots'
        OR current_setting('app.role', true) IN ('boss', 'finance', 'admin')
    );
"""

_DOWNGRADE_SQL = """
DROP POLICY IF EXISTS rls_raw_documents_ap_finance_only ON public.raw_documents;

DROP POLICY IF EXISTS rls_std_ap_snapshots_finance ON public.std_ap_snapshots;
DROP TABLE IF EXISTS public.std_ap_snapshots;

DROP INDEX IF EXISTS public.ix_std_ar_snapshots_tenant_date_scope;
DROP INDEX IF EXISTS public.ix_std_ar_snapshots_tenant_cust_date;

ALTER TABLE public.std_ar_snapshots
    DROP CONSTRAINT IF EXISTS ck_std_ar_snapshots_aging_eq,
    DROP CONSTRAINT IF EXISTS ck_std_ar_snapshots_overdue_nonneg,
    DROP CONSTRAINT IF EXISTS ck_std_ar_snapshots_buckets_nonneg,
    DROP CONSTRAINT IF EXISTS ck_std_ar_snapshots_overdue_source,
    DROP CONSTRAINT IF EXISTS ck_std_ar_snapshots_aging_source,
    DROP CONSTRAINT IF EXISTS ck_std_ar_snapshots_scope,
    DROP COLUMN IF EXISTS overdue_source,
    DROP COLUMN IF EXISTS aging_source,
    DROP COLUMN IF EXISTS overdue_unknown_cents,
    DROP COLUMN IF EXISTS overdue_61_plus_cents,
    DROP COLUMN IF EXISTS overdue_31_60_cents,
    DROP COLUMN IF EXISTS overdue_1_30_cents,
    DROP COLUMN IF EXISTS credit_balance_cents,
    DROP COLUMN IF EXISTS bucket_unknown_cents,
    DROP COLUMN IF EXISTS bucket_91_plus_cents,
    DROP COLUMN IF EXISTS bucket_61_90_cents,
    DROP COLUMN IF EXISTS bucket_31_60_cents,
    DROP COLUMN IF EXISTS bucket_0_30_cents,
    DROP COLUMN IF EXISTS snapshot_scope;

GRANT SELECT ON public.std_ar_snapshots TO smb_sales;
"""


def upgrade() -> None:
    op.execute(_UPGRADE_SQL)


def downgrade() -> None:
    op.execute(_DOWNGRADE_SQL)
