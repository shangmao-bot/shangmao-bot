"""0018 v21_security_and_perf_hardening：IM 绑定隔离、9 表复合索引与 smb_app NOINHERIT 纵深加固。

变更清单（V21-WO-03）：
1. im_user_bindings 增加 corp_id（默认 ''）与 UNIQUE(channel, corp_id, external_user_id)，
   撤销全表读策略 rls_im_bindings_read（USING(true)），改由最小化 SECURITY DEFINER 函数
   fn_resolve_im_binding 定向查找，彻底堵死跨租户枚举与身份碰撞；
2. 为 9 张高频业务表补齐 tenant_id 复合索引（含 std_sales_orders 客户与配送门店外键）；
3. 收紧 smb_app 角色为 NOINHERIT 并回收直接表权限：未通过 rls_session 显式 SET LOCAL ROLE
   smb_staff / smb_sales 前，裸 smb_app 连接对业务表零权限。

Revision ID: 0017 -> 0018
"""

from __future__ import annotations

from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None

_NEW_INDEXES: tuple[tuple[str, str], ...] = (
    (
        "ix_std_delivery_lines_tenant_deliv",
        "ON std_delivery_lines (tenant_id, delivery_id)",
    ),
    (
        "ix_std_delivery_lines_tenant_prod",
        "ON std_delivery_lines (tenant_id, product_id)",
    ),
    (
        "ix_std_po_lines_tenant_po",
        "ON std_purchase_order_lines (tenant_id, po_id)",
    ),
    (
        "ix_std_po_lines_tenant_prod",
        "ON std_purchase_order_lines (tenant_id, product_id)",
    ),
    (
        "ix_std_inv_moves_tenant_date_sku",
        "ON std_inventory_moves (tenant_id, business_date, sku)",
    ),
    (
        "ix_std_settlements_tenant_date",
        "ON std_settlements (tenant_id, business_date)",
    ),
    (
        "ix_std_settlement_lines_tenant_src",
        "ON std_settlement_lines (tenant_id, source_doc_no)",
    ),
    (
        "ix_std_bank_receipts_tenant_settle",
        "ON std_bank_receipts (tenant_id, settlement_doc_no)",
    ),
    (
        "ix_std_bank_receipts_tenant_date",
        "ON std_bank_receipts (tenant_id, business_date)",
    ),
    (
        "ix_std_stock_counts_tenant_date",
        "ON std_stock_counts (tenant_id, business_date)",
    ),
    (
        "ix_std_policies_tenant_valid",
        "ON std_policies (tenant_id, valid_from, valid_to)",
    ),
    (
        "ix_std_sales_orders_tenant_bill_cust",
        "ON std_sales_orders (tenant_id, billing_customer_id)",
    ),
    (
        "ix_std_sales_orders_tenant_deliv_store",
        "ON std_sales_orders (tenant_id, delivery_store_id)",
    ),
)


def upgrade() -> None:
    # 1) im_user_bindings：增加 corp_id 与全局渠道唯一约束，撤掉 USING(true) 全表读策略
    op.execute("ALTER TABLE im_user_bindings ADD COLUMN IF NOT EXISTS corp_id TEXT NOT NULL DEFAULT ''")
    op.execute(
        "ALTER TABLE im_user_bindings "
        "DROP CONSTRAINT IF EXISTS uq_im_bindings_channel_corp_ext"
    )
    op.execute(
        "ALTER TABLE im_user_bindings "
        "ADD CONSTRAINT uq_im_bindings_channel_corp_ext "
        "UNIQUE (channel, corp_id, external_user_id)"
    )
    op.execute("DROP POLICY IF EXISTS rls_im_bindings_read ON im_user_bindings")
    op.execute("REVOKE ALL ON im_user_bindings FROM smb_sales")

    # 受限 SECURITY DEFINER 定向解析函数（固定 search_path，防全表扫描枚举）
    op.execute(
        """
CREATE OR REPLACE FUNCTION fn_resolve_im_binding(
    p_channel TEXT,
    p_external_user_id TEXT,
    p_corp_id TEXT DEFAULT ''
)
RETURNS TABLE(tenant_id TEXT, user_id TEXT, role TEXT)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
    SELECT b.tenant_id, b.user_id, b.role
    FROM public.im_user_bindings b
    WHERE b.channel = p_channel
      AND b.corp_id = COALESCE(p_corp_id, '')
      AND b.external_user_id = p_external_user_id;
$$;
REVOKE ALL ON FUNCTION fn_resolve_im_binding(TEXT, TEXT, TEXT) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION fn_resolve_im_binding(TEXT, TEXT, TEXT) TO smb_staff;
"""
    )

    # 2) 补齐 9 张高频表 tenant_id 复合索引
    for idx_name, idx_target in _NEW_INDEXES:
        op.execute(f"CREATE INDEX IF NOT EXISTS {idx_name} {idx_target}")

    # 3) 收紧角色继承策略：smb_app 改为 NOINHERIT 且在 PG16 显式关闭成员 inherit_option，
    #    未通过 rls_session 显式 SET LOCAL ROLE 前对业务表零权限
    op.execute(
        """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'smb_app') THEN
        ALTER ROLE smb_app NOINHERIT;
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'smb_staff') THEN
            GRANT smb_staff TO smb_app WITH INHERIT FALSE, SET TRUE;
        END IF;
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'smb_sales') THEN
            GRANT smb_sales TO smb_app WITH INHERIT FALSE, SET TRUE;
        END IF;
        REVOKE ALL ON ALL TABLES IN SCHEMA public FROM smb_app;
        REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM smb_app;
    END IF;
END $$;
"""
    )


def downgrade() -> None:
    op.execute(
        """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'smb_app') THEN
        ALTER ROLE smb_app INHERIT;
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'smb_staff') THEN
            GRANT smb_staff TO smb_app WITH INHERIT TRUE, SET TRUE;
        END IF;
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'smb_sales') THEN
            GRANT smb_sales TO smb_app WITH INHERIT TRUE, SET TRUE;
        END IF;
    END IF;
END $$;
"""
    )

    for idx_name, _ in reversed(_NEW_INDEXES):
        op.execute(f"DROP INDEX IF EXISTS {idx_name}")

    op.execute("DROP FUNCTION IF EXISTS fn_resolve_im_binding(TEXT, TEXT, TEXT)")
    op.execute(
        """
DROP POLICY IF EXISTS rls_im_bindings_read ON im_user_bindings;
CREATE POLICY rls_im_bindings_read ON im_user_bindings
    FOR SELECT USING (true);
"""
    )
    op.execute(
        "ALTER TABLE im_user_bindings "
        "DROP CONSTRAINT IF EXISTS uq_im_bindings_channel_corp_ext"
    )
    op.execute("ALTER TABLE im_user_bindings DROP COLUMN IF EXISTS corp_id")
