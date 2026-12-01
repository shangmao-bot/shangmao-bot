"""V2-WO-04.6 真实 5 万行级查询性能索引补齐（红冲局部索引 + 退货/明细复合索引）。

Revision ID: 0015
Revises: v2_0014
Create Date: 2026-11-29
"""

from __future__ import annotations

from alembic import op

revision = "0015"
down_revision = "v2_0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_std_sales_orders_rev_orig "
        "ON std_sales_orders (tenant_id, business_date, original_doc_id) "
        "WHERE is_reversal = TRUE"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_std_returns_rev_orig "
        "ON std_returns (tenant_id, business_date, original_doc_id) "
        "WHERE is_reversal = TRUE"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_std_returns_tenant_date "
        "ON std_returns (tenant_id, business_date)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_std_return_lines_return "
        "ON std_return_lines (tenant_id, return_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_std_sales_order_lines_tenant_prod "
        "ON std_sales_order_lines (tenant_id, product_id)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_std_sales_order_lines_tenant_prod")
    op.execute("DROP INDEX IF EXISTS ix_std_return_lines_return")
    op.execute("DROP INDEX IF EXISTS ix_std_returns_tenant_date")
    op.execute("DROP INDEX IF EXISTS ix_std_returns_rev_orig")
    op.execute("DROP INDEX IF EXISTS ix_std_sales_orders_rev_orig")
