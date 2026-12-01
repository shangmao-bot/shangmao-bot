"""0005 audit_fixes：Codex 审计退回补修（迁移只增不改，旧库可升级）。

修复清单：
1. RLS 归属自连接 bug：std_returns/std_payments/std_ar_snapshots 的 RESTRICTIVE
   策略中 customer_id 未限定表名，在子查询里绑定到归属表自身，导致任一有效归属的
   业务员可看全部 -> 重建为表名限定。
2. 明细随父收缩：std_return_lines / std_deliveries / std_delivery_lines /
   std_payment_allocations 补 RESTRICTIVE 策略（跟随父单归属）。
3. kb_customer_matters：业务员只见已确认事项（pending/rejected 摘录不出片区外）。
4. kb_personal_records：业务员可读写自己的记录（RLS 仍锁 owner）。
5. std_payment_allocations 加 UNIQUE(payment_id, order_id) 防跨批重复核销。
6. std_delivery_lines 加 source_line_id（出库行 -> 销售订单行链路）。
7. raw_documents 回补索引、std_return_lines 双单位列：IF NOT EXISTS 补齐
   （旧库升级与新库安装得到相同结构）。

Revision ID: 0004 -> 0005
"""

from __future__ import annotations

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

_STAFF = "('boss','finance','ops','scm','admin')"


def upgrade() -> None:
    # ── 1. 修复三张表的归属自连接 ──
    for table, col in (
        ("std_returns", "customer_id"),
        ("std_payments", "customer_id"),
        ("std_ar_snapshots", "customer_id"),
    ):
        op.execute(f"DROP POLICY IF EXISTS rls_{table}_rep_scope ON {table}")
        op.execute(f"""
CREATE POLICY rls_{table}_rep_scope ON {table}
    AS RESTRICTIVE
    USING (
        current_setting('app.role', true) IN {_STAFF}
        OR EXISTS (
            SELECT 1 FROM std_assignments a
            WHERE a.tenant_id = {table}.tenant_id
              AND a.customer_id = {table}.{col}
              AND a.rep_user_id = current_setting('app.user_id', true)
              AND a.valid_to IS NULL
        )
    );
""")

    # ── 2. 明细随父单收缩 ──
    op.execute(f"""
CREATE POLICY rls_return_lines_rep_scope ON std_return_lines
    AS RESTRICTIVE
    USING (
        current_setting('app.role', true) IN {_STAFF}
        OR EXISTS (
            SELECT 1 FROM std_returns rt
            JOIN std_assignments a
              ON a.tenant_id = rt.tenant_id AND a.customer_id = rt.customer_id
             AND a.rep_user_id = current_setting('app.user_id', true)
             AND a.valid_to IS NULL
            WHERE rt.return_id = std_return_lines.return_id
        )
    );
""")
    op.execute(f"""
CREATE POLICY rls_deliveries_rep_scope ON std_deliveries
    AS RESTRICTIVE
    USING (
        current_setting('app.role', true) IN {_STAFF}
        OR EXISTS (
            SELECT 1 FROM std_sales_orders o
            JOIN std_assignments a
              ON a.tenant_id = o.tenant_id
             AND a.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
             AND a.rep_user_id = current_setting('app.user_id', true)
             AND a.valid_to IS NULL
            WHERE o.order_id = std_deliveries.sales_order_id
        )
    );
""")
    op.execute(f"""
CREATE POLICY rls_delivery_lines_rep_scope ON std_delivery_lines
    AS RESTRICTIVE
    USING (
        current_setting('app.role', true) IN {_STAFF}
        OR EXISTS (
            SELECT 1 FROM std_deliveries d
            JOIN std_sales_orders o ON o.order_id = d.sales_order_id
            JOIN std_assignments a
              ON a.tenant_id = o.tenant_id
             AND a.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
             AND a.rep_user_id = current_setting('app.user_id', true)
             AND a.valid_to IS NULL
            WHERE d.delivery_id = std_delivery_lines.delivery_id
        )
    );
""")
    op.execute(f"""
CREATE POLICY rls_allocations_rep_scope ON std_payment_allocations
    AS RESTRICTIVE
    USING (
        current_setting('app.role', true) IN {_STAFF}
        OR EXISTS (
            SELECT 1 FROM std_payments p
            JOIN std_assignments a
              ON a.tenant_id = p.tenant_id AND a.customer_id = p.customer_id
             AND a.rep_user_id = current_setting('app.user_id', true)
             AND a.valid_to IS NULL
            WHERE p.payment_id = std_payment_allocations.payment_id
        )
    );
""")

    # ── 3. 业务员只见已确认事项 + 本人发起的待确认卡（同事看不到 pending/rejected）──
    op.execute(f"""
CREATE POLICY rls_matters_sales_confirmed_only ON kb_customer_matters
    AS RESTRICTIVE FOR SELECT
    USING (
        current_setting('app.role', true) IN {_STAFF}
        OR status = 'confirmed'
        OR created_by = current_setting('app.user_id', true)
    );
""")

    # ── 4. 业务员可读写自己的个人库记录（RLS 锁 owner）──
    op.execute("GRANT SELECT, INSERT ON kb_personal_records TO smb_sales")
    op.execute(
        "GRANT USAGE, SELECT ON SEQUENCE kb_personal_records_record_id_seq TO smb_sales")
    # 业务员可发起自己事项的确认卡（RLS + 确认函数双重校验归属）
    op.execute("GRANT SELECT, INSERT ON kb_customer_matters TO smb_sales")
    op.execute(
        "GRANT USAGE, SELECT ON SEQUENCE kb_customer_matters_matter_id_seq TO smb_sales")
    # 本人确认只许动状态列（confirm_matter 再校验 confirmed_by == created_by）
    op.execute("GRANT UPDATE (status, confirmed_at) ON kb_customer_matters TO smb_sales")
    op.execute("ALTER TABLE std_return_lines ADD COLUMN IF NOT EXISTS trade_unit TEXT")
    op.execute("ALTER TABLE std_return_lines ADD COLUMN IF NOT EXISTS trade_qty NUMERIC(14,3)")
    op.execute("ALTER TABLE std_return_lines ADD COLUMN IF NOT EXISTS base_unit TEXT")
    # 旧库补上的列允许为空；历史回填由 WO-09 数据治理决定，不静默造数
    # 退货行明细（0002 漏授）
    op.execute("""
GRANT SELECT (line_id, return_id, product_id, trade_unit, trade_qty,
              trade_unit_price_cents, base_unit, base_qty, source_order_id, source_line_id)
    ON std_return_lines TO smb_sales;
""")

    # ── 5. 防跨批重复核销 ──
    op.execute(
        "DELETE FROM std_payment_allocations a USING std_payment_allocations b"
        " WHERE a.payment_id = b.payment_id AND a.order_id = b.order_id"
        " AND a.amount_cents = b.amount_cents AND a.allocation_id > b.allocation_id")
    op.execute(
        "ALTER TABLE std_payment_allocations"
        " ADD CONSTRAINT uq_alloc_payment_order UNIQUE (payment_id, order_id)")

    # ── 6. 出库行 -> 销售订单行链路 ──
    op.execute("ALTER TABLE std_delivery_lines ADD COLUMN IF NOT EXISTS"
               " source_line_id BIGINT REFERENCES std_sales_order_lines(line_id)")

    # ── 7. 旧库补齐（0001 曾就地变更，这里幂等补齐）──
    op.execute("CREATE INDEX IF NOT EXISTS ix_raw_documents_backfill"
               " ON raw_documents(tenant_id, doc_type, ingested_at)")

    # ── 8. IM 身份绑定与留言状态（企微 UserId -> 三元组，只由服务端维护）──
    op.execute("""
CREATE TABLE im_user_bindings (
    binding_id       BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id        TEXT NOT NULL,
    channel          TEXT NOT NULL,
    external_user_id TEXT NOT NULL,
    user_id          TEXT NOT NULL,
    role             TEXT NOT NULL
        CHECK (role IN ('boss','finance','ops','scm','admin','sales')),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, channel, external_user_id)
);
ALTER TABLE im_user_bindings ENABLE ROW LEVEL SECURITY;
ALTER TABLE im_user_bindings FORCE ROW LEVEL SECURITY;
-- 身份解析先于租户上下文：SELECT 全表放行（表内只是 身份映射，不含业务数据）；
-- 写入仍锁租户。
CREATE POLICY rls_im_bindings_read ON im_user_bindings
    FOR SELECT USING (true);
CREATE POLICY rls_im_bindings_write ON im_user_bindings
    FOR ALL
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
GRANT SELECT ON im_user_bindings TO smb_staff;

CREATE TABLE im_note_state (
    record_id    BIGINT PRIMARY KEY REFERENCES kb_personal_records(record_id),
    tenant_id    TEXT NOT NULL,
    customer_id  BIGINT REFERENCES std_customers(customer_id),
    withdrawn    BOOLEAN NOT NULL DEFAULT FALSE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE im_note_state ENABLE ROW LEVEL SECURITY;
ALTER TABLE im_note_state FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_note_state_owner ON im_note_state
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND (
            current_setting('app.role', true) IN ('boss','finance','ops','scm','admin')
            OR EXISTS (
                SELECT 1 FROM kb_personal_records r
                WHERE r.record_id = im_note_state.record_id
                  AND r.owner_user_id = current_setting('app.user_id', true)
            )
        )
    )
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
GRANT SELECT, INSERT, UPDATE ON im_note_state TO smb_staff;
GRANT SELECT, INSERT, UPDATE ON im_note_state TO smb_sales;
-- 留言幂等与无感观测：业务员也需要写入（幂等含 RETURNING，需 SELECT + 序列）
GRANT SELECT, INSERT ON im_message_dedup TO smb_sales;
GRANT USAGE, SELECT ON SEQUENCE im_message_dedup_dedup_id_seq TO smb_sales;
GRANT INSERT ON telemetry_events TO smb_sales;
GRANT USAGE, SELECT ON SEQUENCE telemetry_events_event_id_seq TO smb_sales;
""")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS im_note_state CASCADE")
    op.execute("DROP TABLE IF EXISTS im_user_bindings CASCADE")
    op.execute("ALTER TABLE std_delivery_lines DROP COLUMN IF EXISTS source_line_id")
    op.execute(
        "ALTER TABLE std_payment_allocations DROP CONSTRAINT IF EXISTS uq_alloc_payment_order"
    )
    op.execute("DROP POLICY IF EXISTS rls_allocations_rep_scope ON std_payment_allocations")
    op.execute("DROP POLICY IF EXISTS rls_delivery_lines_rep_scope ON std_delivery_lines")
    op.execute("DROP POLICY IF EXISTS rls_deliveries_rep_scope ON std_deliveries")
    op.execute("DROP POLICY IF EXISTS rls_return_lines_rep_scope ON std_return_lines")
    op.execute("DROP POLICY IF EXISTS rls_matters_sales_confirmed_only ON kb_customer_matters")
