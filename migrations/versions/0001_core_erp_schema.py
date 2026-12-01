"""0001 core_erp_schema：raw / std / metric 三层表结构。

契约要点（基线 §四 骨架1）：
- 每张单据表四时间戳：business_date / posted_at / synced_at / corrected_at；
- std_customers 显式区分 customer_role；has_cooler/has_freezer/payment_term_days 缺失留 NULL；
- std_assignments N:M 归属，product_line_id 默认 'ALL'；
- 双单位：trade_unit/trade_qty/trade_unit_price_cents + base_unit/base_qty；
  unit_cost_cents 缺为 NULL；is_free_gift / gift_promo_id / batch_expiry_date /
  source_order_id / source_line_id / is_reversal / original_doc_id；
- 金额一律 cents（整数），严禁浮点。

Revision ID: 0001
Revises: -
Create Date: 2026-11-25
"""

from __future__ import annotations

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

_DDL = """
CREATE TABLE sync_batches (
    batch_id        BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id       TEXT NOT NULL,
    data_cutoff_at  TIMESTAMPTZ NOT NULL,
    exporter_name   TEXT NOT NULL,
    batch_hash      TEXT NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, batch_hash)
);

CREATE TABLE raw_documents (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id   TEXT NOT NULL,
    batch_id    BIGINT NOT NULL REFERENCES sync_batches(batch_id),
    doc_type    TEXT NOT NULL,
    payload     JSONB NOT NULL,
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_raw_documents_tenant ON raw_documents(tenant_id);
CREATE INDEX ix_raw_documents_backfill ON raw_documents(tenant_id, doc_type, ingested_at);

-- ============ 主数据 ============
CREATE TABLE std_customers (
    customer_id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id           TEXT NOT NULL,
    external_code       TEXT,
    name                TEXT NOT NULL,
    customer_role       TEXT NOT NULL
        CHECK (customer_role IN ('terminal','sub_distributor','chain_hq','walk_in_pool')),
    billing_customer_id BIGINT REFERENCES std_customers(customer_id),
    parent_hq_id        BIGINT REFERENCES std_customers(customer_id),
    platform_store_id   TEXT,
    aliases             TEXT[] NOT NULL DEFAULT '{}',
    has_cooler          BOOLEAN,            -- 缺失留 NULL，严禁默认 FALSE
    has_freezer         BOOLEAN,
    payment_term_days   INTEGER,            -- 缺失留 NULL，严禁填默认账期
    synced_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, name)
);
CREATE INDEX ix_std_customers_tenant ON std_customers(tenant_id);
CREATE INDEX ix_std_customers_aliases_trgm ON std_customers USING gin (aliases);

CREATE TABLE std_products (
    product_id       BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id        TEXT NOT NULL,
    sku              TEXT NOT NULL,
    name             TEXT NOT NULL,
    base_category    TEXT NOT NULL,
    channel_scope    TEXT NOT NULL DEFAULT 'ALL',
    attr_tags        TEXT[] NOT NULL DEFAULT '{}',
    unit_cost_cents  BIGINT,                -- 缺成本留 NULL
    synced_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, sku)
);
CREATE INDEX ix_std_products_tenant ON std_products(tenant_id);

CREATE TABLE std_warehouses (
    warehouse_id   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id      TEXT NOT NULL,
    name           TEXT NOT NULL,
    warehouse_type TEXT NOT NULL CHECK (warehouse_type IN ('main','van','damaged','virtual')),
    is_sellable    BOOLEAN NOT NULL DEFAULT TRUE,
    UNIQUE (tenant_id, name)
);

CREATE TABLE std_assignments (
    assignment_id   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id       TEXT NOT NULL,
    customer_id     BIGINT NOT NULL REFERENCES std_customers(customer_id),
    product_line_id TEXT NOT NULL DEFAULT 'ALL',
    rep_user_id     TEXT NOT NULL,
    valid_from      DATE NOT NULL,
    valid_to        DATE
);
CREATE INDEX ix_std_assignments_scope ON std_assignments(tenant_id, customer_id, rep_user_id);

CREATE TABLE std_policies (
    policy_id   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id   TEXT NOT NULL,
    name        TEXT NOT NULL,
    valid_from  DATE NOT NULL,
    valid_to    DATE NOT NULL,
    details     JSONB NOT NULL DEFAULT '{}'::jsonb,
    synced_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (valid_from <= valid_to)
);

-- ============ 单据链（四时间戳） ============
CREATE TABLE std_sales_orders (
    order_id            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id           TEXT NOT NULL,
    doc_no              TEXT NOT NULL,
    business_date       DATE NOT NULL,
    posted_at           TIMESTAMPTZ NOT NULL,
    synced_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    corrected_at        TIMESTAMPTZ,
    billing_customer_id BIGINT NOT NULL REFERENCES std_customers(customer_id),
    delivery_store_id   BIGINT REFERENCES std_customers(customer_id),
    is_reversal         BOOLEAN NOT NULL DEFAULT FALSE,
    original_doc_id     BIGINT REFERENCES std_sales_orders(order_id),
    batch_id            BIGINT NOT NULL REFERENCES sync_batches(batch_id),
    UNIQUE (tenant_id, doc_no)
);
CREATE INDEX ix_std_sales_orders_tenant_date ON std_sales_orders(tenant_id, business_date);

CREATE TABLE std_sales_order_lines (
    line_id                BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
tenant_id  TEXT NOT NULL,
    order_id               BIGINT NOT NULL REFERENCES std_sales_orders(order_id) ON DELETE CASCADE,
    product_id             BIGINT NOT NULL REFERENCES std_products(product_id),
    trade_unit             TEXT NOT NULL,
    trade_qty              NUMERIC(14,3) NOT NULL,
    trade_unit_price_cents BIGINT NOT NULL,
    base_unit              TEXT NOT NULL,
    base_qty               NUMERIC(14,3) NOT NULL,
    unit_cost_cents        BIGINT,          -- 缺成本留 NULL
    is_free_gift           BOOLEAN NOT NULL DEFAULT FALSE,
    gift_promo_id          BIGINT,
    batch_expiry_date      DATE,
    source_order_id        BIGINT,
    source_line_id         BIGINT
);
CREATE INDEX ix_std_sales_order_lines_order ON std_sales_order_lines(order_id);

CREATE TABLE std_purchase_orders (
    po_id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id      TEXT NOT NULL,
    doc_no         TEXT NOT NULL,
    business_date  DATE NOT NULL,
    posted_at      TIMESTAMPTZ NOT NULL,
    synced_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    corrected_at   TIMESTAMPTZ,
    supplier_name  TEXT NOT NULL,
    is_reversal    BOOLEAN NOT NULL DEFAULT FALSE,
    original_doc_id BIGINT REFERENCES std_purchase_orders(po_id),
    batch_id       BIGINT NOT NULL REFERENCES sync_batches(batch_id),
    UNIQUE (tenant_id, doc_no)
);

CREATE TABLE std_purchase_order_lines (
    line_id                BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
tenant_id  TEXT NOT NULL,
    po_id                  BIGINT NOT NULL REFERENCES std_purchase_orders(po_id) ON DELETE CASCADE,
    product_id             BIGINT NOT NULL REFERENCES std_products(product_id),
    trade_unit             TEXT NOT NULL,
    trade_qty              NUMERIC(14,3) NOT NULL,
    trade_unit_price_cents BIGINT NOT NULL,
    base_unit              TEXT NOT NULL,
    base_qty               NUMERIC(14,3) NOT NULL
);

CREATE TABLE std_deliveries (
    delivery_id    BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id      TEXT NOT NULL,
    doc_no         TEXT NOT NULL,
    business_date  DATE NOT NULL,
    posted_at      TIMESTAMPTZ NOT NULL,
    synced_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    corrected_at   TIMESTAMPTZ,
    sales_order_id BIGINT REFERENCES std_sales_orders(order_id),
    warehouse_id   BIGINT NOT NULL REFERENCES std_warehouses(warehouse_id),
    is_reversal    BOOLEAN NOT NULL DEFAULT FALSE,
    original_doc_id BIGINT REFERENCES std_deliveries(delivery_id),
    batch_id       BIGINT NOT NULL REFERENCES sync_batches(batch_id),
    UNIQUE (tenant_id, doc_no)
);

CREATE TABLE std_delivery_lines (
    line_id     BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
tenant_id  TEXT NOT NULL,
    delivery_id BIGINT NOT NULL REFERENCES std_deliveries(delivery_id) ON DELETE CASCADE,
    product_id  BIGINT NOT NULL REFERENCES std_products(product_id),
    base_qty    NUMERIC(14,3) NOT NULL
);

CREATE TABLE std_returns (
    return_id      BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id      TEXT NOT NULL,
    doc_no         TEXT NOT NULL,
    business_date  DATE NOT NULL,
    posted_at      TIMESTAMPTZ NOT NULL,
    synced_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    corrected_at   TIMESTAMPTZ,
    customer_id    BIGINT NOT NULL REFERENCES std_customers(customer_id),
    reason         TEXT,
    is_reversal    BOOLEAN NOT NULL DEFAULT FALSE,
    original_doc_id BIGINT REFERENCES std_returns(return_id),
    batch_id       BIGINT NOT NULL REFERENCES sync_batches(batch_id),
    UNIQUE (tenant_id, doc_no)
);

CREATE TABLE std_return_lines (
    line_id                BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
tenant_id  TEXT NOT NULL,
    return_id              BIGINT NOT NULL REFERENCES std_returns(return_id) ON DELETE CASCADE,
    product_id             BIGINT NOT NULL REFERENCES std_products(product_id),
    trade_unit             TEXT NOT NULL,
    trade_qty              NUMERIC(14,3) NOT NULL,
    trade_unit_price_cents BIGINT NOT NULL,
    base_unit              TEXT NOT NULL,
    base_qty               NUMERIC(14,3) NOT NULL,
    source_order_id        BIGINT REFERENCES std_sales_orders(order_id),
    source_line_id         BIGINT
);

CREATE TABLE std_payments (
    payment_id     BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id      TEXT NOT NULL,
    doc_no         TEXT NOT NULL,
    business_date  DATE NOT NULL,
    posted_at      TIMESTAMPTZ NOT NULL,
    synced_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    corrected_at   TIMESTAMPTZ,
    customer_id    BIGINT NOT NULL REFERENCES std_customers(customer_id),
    amount_cents   BIGINT NOT NULL,
    batch_id       BIGINT NOT NULL REFERENCES sync_batches(batch_id),
    UNIQUE (tenant_id, doc_no)
);

CREATE TABLE std_payment_allocations (      -- 一收多单
    allocation_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
tenant_id  TEXT NOT NULL,
    payment_id    BIGINT NOT NULL REFERENCES std_payments(payment_id) ON DELETE CASCADE,
    order_id      BIGINT NOT NULL REFERENCES std_sales_orders(order_id),
    amount_cents  BIGINT NOT NULL
);

CREATE TABLE std_inventory_snapshots (
    snapshot_id  BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id    TEXT NOT NULL,
    snapshot_date DATE NOT NULL,
    warehouse_id BIGINT NOT NULL REFERENCES std_warehouses(warehouse_id),
    product_id   BIGINT NOT NULL REFERENCES std_products(product_id),
    on_hand      NUMERIC(14,3) NOT NULL,
    allocated    NUMERIC(14,3) NOT NULL DEFAULT 0,
    available    NUMERIC(14,3) NOT NULL DEFAULT 0,
    expiry_date  DATE,
    synced_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, snapshot_date, warehouse_id, product_id)
);

CREATE TABLE std_ar_snapshots (
    snapshot_id   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id     TEXT NOT NULL,
    snapshot_date DATE NOT NULL,
    customer_id   BIGINT NOT NULL REFERENCES std_customers(customer_id),
    balance_cents BIGINT NOT NULL,
    synced_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, snapshot_date, customer_id)
);

-- ============ metric 层 ============
CREATE TABLE metric_frozen_snapshots (
    snapshot_id   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id     TEXT NOT NULL,
    metric_name   TEXT NOT NULL,
    period        TEXT NOT NULL,          -- 如 2026-10
    value_cents   BIGINT NOT NULL,
    cutoff_at     TIMESTAMPTZ NOT NULL,
    frozen_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, metric_name, period)
);

CREATE TABLE metric_recalc_diffs (
    diff_id       BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id     TEXT NOT NULL,
    metric_name   TEXT NOT NULL,
    period        TEXT NOT NULL,
    old_value_cents BIGINT NOT NULL,
    new_value_cents BIGINT NOT NULL,
    changed_doc_ids BIGINT[] NOT NULL DEFAULT '{}',
    disclosed_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


def upgrade() -> None:
    op.execute(_DDL)


def downgrade() -> None:
    tables = [
        "metric_recalc_diffs", "metric_frozen_snapshots", "std_ar_snapshots",
        "std_inventory_snapshots", "std_payment_allocations", "std_payments",
        "std_return_lines", "std_returns", "std_delivery_lines", "std_deliveries",
        "std_purchase_order_lines", "std_purchase_orders",
        "std_sales_order_lines", "std_sales_orders", "std_policies",
        "std_assignments", "std_warehouses", "std_products", "std_customers",
        "raw_documents", "sync_batches",
    ]
    for t in tables:
        op.execute(f"DROP TABLE IF EXISTS {t} CASCADE")
