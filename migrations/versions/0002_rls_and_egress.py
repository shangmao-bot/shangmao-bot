"""0002 rls_and_egress：PostgreSQL FORCE RLS 与角色列级授权。

权限模型（基线 §四 骨架1）：
- 全部业务表 ENABLE + FORCE ROW LEVEL SECURITY（表所有者同样受约束）；
- 职员组 smb_staff：tenant 内全量可见；
- 业务员组 smb_sales：仅可见 std_assignments 有效归属的客户相关单据；
- 业务员列级降权：看不到成本/价金敏感列（与 DataEgressGuard 双保险）；
- current_setting(..., true) 缺失语境时策略结果为假：fail-closed。

Revision ID: 0001 -> 0002
"""

from __future__ import annotations

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

# 参与"业务员按归属可见"的单据表：customer 列名可能不同，逐表声明。
_SCOPE_TABLES = {
    "std_sales_orders": "COALESCE(delivery_store_id, billing_customer_id)",
    "std_returns": "customer_id",
    "std_payments": "customer_id",
    "std_ar_snapshots": "customer_id",
}

# 所有租户业务表（含主数据与明细）：至少要求 tenant 匹配。
_TENANT_TABLES = [
    "sync_batches", "raw_documents", "std_customers", "std_products", "std_warehouses",
    "std_assignments", "std_policies", "std_sales_orders", "std_sales_order_lines",
    "std_purchase_orders", "std_purchase_order_lines", "std_deliveries",
    "std_delivery_lines", "std_returns", "std_return_lines", "std_payments",
    "std_payment_allocations", "std_inventory_snapshots", "std_ar_snapshots",
    "metric_frozen_snapshots", "metric_recalc_diffs",
]


def _tenant_guard(table: str) -> str:
    return f"""
ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_{table}_tenant ON {table}
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
"""


def upgrade() -> None:
    # 1) 全表租户隔离 + FORCE RLS
    for table in _TENANT_TABLES:
        op.execute(_tenant_guard(table))

    # 2) 业务员归属范围策略（叠加在租户策略之上，AND 语义）
    for table, cust_expr in _SCOPE_TABLES.items():
        op.execute(f"""
CREATE POLICY rls_{table}_rep_scope ON {table}
    AS RESTRICTIVE
    USING (
        current_setting('app.role', true) IN ('boss','finance','ops','scm','admin')
        OR EXISTS (
            SELECT 1 FROM std_assignments a
            WHERE a.tenant_id = {table}.tenant_id
              AND a.customer_id = {cust_expr}
              AND a.rep_user_id = current_setting('app.user_id', true)
              AND a.valid_to IS NULL
        )
    );
""")

    # 3) 明细表跟随父单据：业务员对销售单明细同样按归属收缩
    op.execute("""
CREATE POLICY rls_sol_rep_scope ON std_sales_order_lines
    AS RESTRICTIVE
    USING (
        current_setting('app.role', true) IN ('boss','finance','ops','scm','admin')
        OR EXISTS (
            SELECT 1 FROM std_sales_orders o
            JOIN std_assignments a
              ON a.tenant_id = o.tenant_id
             AND a.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
             AND a.rep_user_id = current_setting('app.user_id', true)
             AND a.valid_to IS NULL
            WHERE o.order_id = std_sales_order_lines.order_id
        )
    );
""")

    # 4) 组角色授权：职员全列；业务员按列（成本与价金敏感列不下放）
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO smb_staff")
    op.execute("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO smb_staff")

    sales_tables_plain = [
        "std_customers", "std_warehouses", "std_assignments",
        "std_policies", "std_sales_orders", "std_returns", "std_payments",
        "std_payment_allocations", "std_deliveries", "std_delivery_lines",
        "std_inventory_snapshots", "std_ar_snapshots", "sync_batches",
    ]
    for t in sales_tables_plain:
        op.execute(f"GRANT SELECT ON {t} TO smb_sales")
    # 成本敏感表一律按列授权（表级 GRANT 会让列级 REVOKE 失效）：
    # 业务员可见数量与成交价，看不到任何成本列。
    op.execute("""
GRANT SELECT (product_id, tenant_id, sku, name, base_category, channel_scope,
              attr_tags, synced_at)
    ON std_products TO smb_sales;
""")
    op.execute("""
GRANT SELECT (line_id, order_id, product_id, trade_unit, trade_qty,
              trade_unit_price_cents, base_unit, base_qty, is_free_gift,
              gift_promo_id, batch_expiry_date, source_order_id, source_line_id)
    ON std_sales_order_lines TO smb_sales;
""")


def downgrade() -> None:
    for table in _TENANT_TABLES:
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
        op.execute(f"DROP POLICY IF EXISTS rls_{table}_tenant ON {table}")
    for table in _SCOPE_TABLES:
        op.execute(f"DROP POLICY IF EXISTS rls_{table}_rep_scope ON {table}")
    op.execute("DROP POLICY IF EXISTS rls_sol_rep_scope ON std_sales_order_lines")
