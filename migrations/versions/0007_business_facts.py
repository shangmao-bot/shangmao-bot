"""0007 进销存、结算、费用与银行凭据。"""

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

# 单据号属于本租户。行表保留行号，跨批导入相同来源行不会重复累计。
TABLES = {
    "inventory_moves": """
        line_no TEXT NOT NULL, sku TEXT NOT NULL,
        move_kind TEXT NOT NULL CHECK (move_kind IN
            ('opening','purchase_in','purchase_return','shipment','sale_return','transfer','adjust')),
        source_doc_no TEXT NOT NULL, base_qty NUMERIC(14,3) NOT NULL CHECK (base_qty >= 0),
        from_warehouse TEXT, to_warehouse TEXT,
        CHECK (CASE
          WHEN move_kind IN ('opening','purchase_in','sale_return')
            THEN from_warehouse IS NULL AND to_warehouse IS NOT NULL
          WHEN move_kind IN ('shipment','purchase_return')
            THEN from_warehouse IS NOT NULL AND to_warehouse IS NULL
          WHEN move_kind = 'transfer' THEN from_warehouse IS NOT NULL AND to_warehouse IS NOT NULL
            AND from_warehouse <> to_warehouse
          ELSE (from_warehouse IS NULL) <> (to_warehouse IS NULL) END),
        FOREIGN KEY (tenant_id,sku) REFERENCES std_products(tenant_id,sku),
        FOREIGN KEY (tenant_id,from_warehouse) REFERENCES std_warehouses(tenant_id,name),
        FOREIGN KEY (tenant_id,to_warehouse) REFERENCES std_warehouses(tenant_id,name),
        UNIQUE(tenant_id,doc_no,line_no)""",
    "stock_counts": """warehouse_name TEXT NOT NULL,
        FOREIGN KEY (tenant_id,warehouse_name) REFERENCES std_warehouses(tenant_id,name),
        UNIQUE(tenant_id,doc_no)""",
    "stock_count_lines": """line_no TEXT NOT NULL, sku TEXT NOT NULL,
        counted_qty NUMERIC(14,3) NOT NULL CHECK (counted_qty >= 0),
        FOREIGN KEY (tenant_id,doc_no) REFERENCES std_stock_counts(tenant_id,doc_no),
        FOREIGN KEY (tenant_id,sku) REFERENCES std_products(tenant_id,sku),
        UNIQUE(tenant_id,doc_no,line_no), UNIQUE(tenant_id,doc_no,sku)""",
    "settlements": "counterparty TEXT NOT NULL, UNIQUE(tenant_id,doc_no)",
    "settlement_lines": """line_no TEXT NOT NULL, source_doc_no TEXT NOT NULL, amount_cents BIGINT NOT NULL,
        FOREIGN KEY (tenant_id,doc_no) REFERENCES std_settlements(tenant_id,doc_no),
        UNIQUE(tenant_id,doc_no,line_no)""",
    "fee_items": """line_no TEXT NOT NULL, charge_type TEXT NOT NULL, amount_cents BIGINT NOT NULL,
        sku TEXT, settlement_doc_no TEXT, benefit_ref TEXT,
        UNIQUE(tenant_id,benefit_ref),
        FOREIGN KEY (tenant_id,sku) REFERENCES std_products(tenant_id,sku),
        FOREIGN KEY (tenant_id,settlement_doc_no) REFERENCES std_settlements(tenant_id,doc_no),
        UNIQUE(tenant_id,doc_no,line_no)""",
    "bank_receipts": """amount_cents BIGINT NOT NULL, settlement_doc_no TEXT,
        FOREIGN KEY (tenant_id,settlement_doc_no) REFERENCES std_settlements(tenant_id,doc_no),
        UNIQUE(tenant_id,doc_no)""",
}


def upgrade() -> None:
    for name, definition in TABLES.items():
        table = f"std_{name}"
        op.execute(f"""
            CREATE TABLE {table} (
                tenant_id TEXT NOT NULL, doc_no TEXT NOT NULL, business_date DATE NOT NULL,
                batch_id BIGINT NOT NULL REFERENCES sync_batches(batch_id),
                posted_at TIMESTAMPTZ, synced_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                corrected_at TIMESTAMPTZ, {definition}
            );
            ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
            ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
            CREATE POLICY tenant_scope ON {table} TO smb_staff
                USING (tenant_id=current_setting('app.tenant_id', true))
                WITH CHECK (tenant_id=current_setting('app.tenant_id', true));
            GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO smb_staff;
        """)
    op.execute("""
        ALTER TABLE std_sales_orders ADD COLUMN route_name TEXT;
        ALTER TABLE std_delivery_lines ADD COLUMN signed_base_qty NUMERIC(14,3);
        ALTER TABLE std_return_lines ADD COLUMN is_free_gift BOOLEAN NOT NULL DEFAULT FALSE;
        UPDATE std_return_lines r SET is_free_gift=TRUE FROM std_sales_order_lines l
          WHERE l.line_id=r.source_line_id AND l.tenant_id=r.tenant_id AND l.is_free_gift;
        GRANT SELECT (is_free_gift) ON std_return_lines TO smb_sales;
    """)


def downgrade() -> None:
    op.execute("ALTER TABLE std_sales_orders DROP COLUMN route_name")
    op.execute("ALTER TABLE std_return_lines DROP COLUMN is_free_gift")
    op.execute("ALTER TABLE std_delivery_lines DROP COLUMN signed_base_qty")
    for name in reversed(TABLES):
        op.execute(f"DROP TABLE std_{name}")
