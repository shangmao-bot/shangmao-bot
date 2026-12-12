"""WO-49：单独记录源明确作废的订单，保留仓品快照内的批次效期、数量和成本。"""

from alembic import op

revision = "0036_ingest_facts"
down_revision = "0035_audit_tz_setup_guards"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE std_sales_orders DROP CONSTRAINT ck_std_sales_orders_order_status,
            ADD CONSTRAINT ck_std_sales_orders_order_status
            CHECK (order_status IN ('confirmed','header_only','pending_confirmation','cancelled'));
        ALTER TABLE std_inventory_snapshots ADD COLUMN expiry_lots JSONB;
        REVOKE SELECT ON std_inventory_snapshots FROM smb_sales;
        GRANT SELECT (snapshot_id, tenant_id, snapshot_date, warehouse_id, product_id,
                      on_hand, allocated, available, expiry_date, synced_at)
            ON std_inventory_snapshots TO smb_sales;
    """)


def downgrade() -> None:
    # 旧版本没有作废状态。存在作废单时由检查约束阻止回退，不能把它们恢复成成交。
    op.execute("""
        ALTER TABLE std_sales_orders DROP CONSTRAINT ck_std_sales_orders_order_status,
            ADD CONSTRAINT ck_std_sales_orders_order_status
            CHECK (order_status IN ('confirmed','header_only','pending_confirmation'));
        ALTER TABLE std_inventory_snapshots DROP COLUMN expiry_lots;
        GRANT SELECT ON std_inventory_snapshots TO smb_sales;
    """)
