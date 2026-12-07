"""强制残次/隔离仓不可售约束（三步安全迁移：NOT VALID -> 回填 -> VALIDATE）。

防止历史或外部导入将 warehouse_type = 'damaged' 的残次/退货/隔离仓写入 is_sellable = TRUE，
导致临期清库与可售库存查询将其误计入可售库存（不变量 #6）。
"""

from __future__ import annotations

from alembic import op

revision = "0031_warehouse_damaged_guard"
down_revision = "0030_kb_feedback_export_audit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 三步安全加约束：先 NOT VALID 阻断新脏写，再回填存量脏行，最后 VALIDATE 生效
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'ck_std_warehouses_damaged_not_sellable'
            ) THEN
                ALTER TABLE std_warehouses
                ADD CONSTRAINT ck_std_warehouses_damaged_not_sellable
                CHECK (warehouse_type <> 'damaged' OR NOT is_sellable)
                NOT VALID;
            END IF;
        END $$;
        """
    )
    op.execute(
        """
        UPDATE std_warehouses
        SET is_sellable = FALSE
        WHERE warehouse_type = 'damaged' AND is_sellable = TRUE
        """
    )
    op.execute(
        """
        ALTER TABLE std_warehouses
        VALIDATE CONSTRAINT ck_std_warehouses_damaged_not_sellable
        """
    )


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE std_warehouses
        DROP CONSTRAINT IF EXISTS ck_std_warehouses_damaged_not_sellable
        """
    )
