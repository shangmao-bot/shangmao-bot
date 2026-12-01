"""0010 fulfillment_evidence_and_ordered_qty：订单行原始订货量与销退行实物回仓量。

- std_sales_order_lines.ordered_base_qty：区分签收计价量 (base_qty) 与原始订货量；
- std_return_lines.received_base_qty：记录销退实际回仓验收量（含显式 0 凭据），缺此列且无
  sale_return 库存移动流水时实物净发货显示待核；
- 对 smb_sales 仅增量授权非成本列。

Revision ID: 0009 -> 0010
"""

from __future__ import annotations

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE std_sales_order_lines
            ADD COLUMN IF NOT EXISTS ordered_base_qty NUMERIC(14,3);
        ALTER TABLE std_return_lines
            ADD COLUMN IF NOT EXISTS received_base_qty NUMERIC(14,3);
        GRANT SELECT (ordered_base_qty) ON std_sales_order_lines TO smb_sales;
        GRANT SELECT (received_base_qty) ON std_return_lines TO smb_sales;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE std_return_lines DROP COLUMN IF EXISTS received_base_qty;
        ALTER TABLE std_sales_order_lines DROP COLUMN IF EXISTS ordered_base_qty;
        """
    )
