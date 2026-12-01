"""0013 inventory_available_nullable：允许 std_inventory_snapshots.available 为 NULL。

- 明确区分显式可售为 0（如 实物=8 / 占用=8 / 可售=0）与来源缺可售列（NULL 待核）；
- 严禁用实物库存替代缺失可售，也不把显式 0 当作假值替换。

Revision ID: 0012 -> 0013
"""

from __future__ import annotations

from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE std_inventory_snapshots
            ALTER COLUMN available DROP DEFAULT,
            ALTER COLUMN available DROP NOT NULL;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        UPDATE std_inventory_snapshots SET available = 0 WHERE available IS NULL;
        ALTER TABLE std_inventory_snapshots
            ALTER COLUMN available SET DEFAULT 0,
            ALTER COLUMN available SET NOT NULL;
        """
    )
