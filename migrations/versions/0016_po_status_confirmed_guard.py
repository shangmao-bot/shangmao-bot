"""V2 采购单确认状态守卫（std_purchase_orders.po_status）。

为 `std_purchase_orders` 增量补充 `po_status` 字段（默认 `'confirmed'` 保持历史批次兼容），
防止草稿/待审核/作废采购单混入品牌返利达成口径。
"""

from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE std_purchase_orders
            ADD COLUMN IF NOT EXISTS po_status TEXT NOT NULL DEFAULT 'confirmed';

        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'ck_std_purchase_orders_po_status'
            ) THEN
                ALTER TABLE std_purchase_orders
                    ADD CONSTRAINT ck_std_purchase_orders_po_status
                    CHECK (po_status IN ('confirmed', 'draft', 'pending', 'cancelled'));
            END IF;
        END $$;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE std_purchase_orders
            DROP CONSTRAINT IF EXISTS ck_std_purchase_orders_po_status;
        ALTER TABLE std_purchase_orders
            DROP COLUMN IF EXISTS po_status;
        """
    )
