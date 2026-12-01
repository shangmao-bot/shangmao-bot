"""0012 return_headers_and_statuses：退货单头金额留痕与待核状态。

- std_returns 新增 header_return_amount_cents / header_amount_source / return_status：
  支持无明细行但已有明确结款金额的退货单头（如舟谱访销退单）纳入已核销退与净销；
  当金额性质或归属缺证时标 return_status='pending'，绝不将待核退单误计作 0 退货。

Revision ID: 0011 -> 0012
"""

from __future__ import annotations

from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE std_returns
            ADD COLUMN IF NOT EXISTS header_return_amount_cents BIGINT,
            ADD COLUMN IF NOT EXISTS header_amount_source TEXT,
            ADD COLUMN IF NOT EXISTS return_status TEXT NOT NULL DEFAULT 'confirmed';
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'ck_std_returns_return_status'
            ) THEN
                ALTER TABLE std_returns
                    ADD CONSTRAINT ck_std_returns_return_status
                    CHECK (return_status IN ('confirmed', 'pending', 'rejected'));
            END IF;
        END $$;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE std_returns DROP CONSTRAINT IF EXISTS ck_std_returns_return_status;
        ALTER TABLE std_returns
            DROP COLUMN IF EXISTS return_status,
            DROP COLUMN IF EXISTS header_amount_source,
            DROP COLUMN IF EXISTS header_return_amount_cents;
        """
    )
