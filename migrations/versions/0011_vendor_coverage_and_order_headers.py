"""0011 vendor_coverage_and_order_headers：订单单头口径与金额、无仓交接凭据与批次完整性覆盖。

- std_sales_orders 新增 header_order_amount_cents / header_amount_source / order_status
  （支持单头订货额留痕与“待财务确认”单据隔离，不污染已确认销售净额）；
- std_deliveries.warehouse_id 允许为 NULL（支持仅凭出库单/交接单存在但尚未核实仓库的交接证据，
  严禁为过契约虚构仓库）；
- 新增 sync_batch_coverage 记录每个批次在各事实域（returns / deliveries / cost / sales_lines）
  按业务日的完整度覆盖状态（complete / missing / unknown），使缺售后资料期间严格披露待核。

Revision ID: 0010 -> 0011
"""

from __future__ import annotations

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE std_sales_orders
            ADD COLUMN IF NOT EXISTS header_order_amount_cents BIGINT,
            ADD COLUMN IF NOT EXISTS header_amount_source TEXT,
            ADD COLUMN IF NOT EXISTS order_status TEXT NOT NULL DEFAULT 'confirmed';
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'ck_std_sales_orders_order_status'
            ) THEN
                ALTER TABLE std_sales_orders
                    ADD CONSTRAINT ck_std_sales_orders_order_status
                    CHECK (order_status IN ('confirmed', 'header_only', 'pending_confirmation'));
            END IF;
        END $$;

        ALTER TABLE std_deliveries
            ALTER COLUMN warehouse_id DROP NOT NULL;

        CREATE TABLE IF NOT EXISTS sync_batch_coverage (
            coverage_id    BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            tenant_id      TEXT NOT NULL,
            batch_id       BIGINT NOT NULL REFERENCES sync_batches(batch_id) ON DELETE CASCADE,
            domain         TEXT NOT NULL
                CHECK (domain IN ('returns', 'deliveries', 'cost', 'sales_lines')),
            business_date  DATE NOT NULL,
            status         TEXT NOT NULL
                CHECK (status IN ('complete', 'missing', 'unknown')),
            reason         TEXT NOT NULL DEFAULT '',
            created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        CREATE INDEX IF NOT EXISTS ix_sync_batch_coverage_lookup
            ON sync_batch_coverage (tenant_id, domain, business_date, coverage_id DESC);

        ALTER TABLE sync_batch_coverage ENABLE ROW LEVEL SECURITY;
        ALTER TABLE sync_batch_coverage FORCE ROW LEVEL SECURITY;
        DROP POLICY IF EXISTS rls_sync_batch_coverage_tenant ON sync_batch_coverage;
        CREATE POLICY rls_sync_batch_coverage_tenant ON sync_batch_coverage
            USING (tenant_id = current_setting('app.tenant_id', true))
            WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

        GRANT SELECT, INSERT, UPDATE, DELETE ON sync_batch_coverage TO smb_staff;
        GRANT SELECT ON sync_batch_coverage TO smb_sales;
        GRANT USAGE, SELECT ON SEQUENCE sync_batch_coverage_coverage_id_seq TO smb_staff;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP POLICY IF EXISTS rls_sync_batch_coverage_tenant ON sync_batch_coverage;
        DROP TABLE IF EXISTS sync_batch_coverage;

        DELETE FROM std_deliveries WHERE warehouse_id IS NULL;
        ALTER TABLE std_deliveries ALTER COLUMN warehouse_id SET NOT NULL;

        ALTER TABLE std_sales_orders DROP CONSTRAINT IF EXISTS ck_std_sales_orders_order_status;
        ALTER TABLE std_sales_orders
            DROP COLUMN IF EXISTS order_status,
            DROP COLUMN IF EXISTS header_amount_source,
            DROP COLUMN IF EXISTS header_order_amount_cents;
        """
    )
