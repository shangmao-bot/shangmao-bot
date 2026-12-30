"""WO-71：数量精度升级 NUMERIC(18,6)、销售行五态 cost_state 与库存 partial_lots_sum 口径。

- 解决 ZK-C-01 / ZK-D-01：4 位小数退货数量触发 NUMERIC(14,3) 上限拒收，升级为 NUMERIC(18,6)
  （12 位整数 + 6 位小数，不缩减整数位宽）。
- 解决 ZK-C/D-CENT：在 std_sales_order_lines 新增 cost_state 五态列，分离真实微额正成本
  (known_sub_cent)、确认为零 (confirmed_zero) 与 ERP 占位异常成本 (suspicious_placeholder)，
  防止 99.98% 假毛利混入已核毛利；该列不授予 smb_sales，保持列级 RLS 隔离。
- 解决 ZK-D/C-INV：扩展 std_inventory_snapshots.cost_source 允许 partial_lots_sum，
  仓品合并遇部分批次缺价时保留已知批次货值并单列缺价提示，不再整组隐藏百万货值。

Revision ID: 0045_wo71_qty_precision_and_cost_state
Revises: 0044_snapshot_editions
"""

from __future__ import annotations

from alembic import op

revision = "0045_wo71_qty_precision_and_cost_state"
down_revision = "0044_snapshot_editions"
branch_labels = None
depends_on = None

_V_LINK_FULFILLMENT_SQL = """
CREATE OR REPLACE VIEW v_link_fulfillment WITH (security_invoker = true) AS
SELECT
    d.tenant_id,
    'delivery_line'::text AS source_kind,
    d.doc_no AS source_doc_no,
    dl.line_id AS source_line_id_pk,
    dl.product_id,
    dl.base_qty,
    d.is_reversal,
    d.business_date,
    ('line:delivery:' || d.source_system || ':' || d.doc_no || ':'
     || COALESCE(dl.source_line_no, dl.line_id::text)) AS from_line_key,
    CASE
        WHEN fk_sol.line_id IS NOT NULL THEN
            'line:sales_order:' || fk_o.source_system || ':' || fk_o.doc_no || ':'
            || COALESCE(fk_sol.source_line_no, fk_sol.line_id::text)
    END AS fk_order_line_key,
    fl_res.to_order_line_key AS link_order_line_key,
    COALESCE(
        CASE
            WHEN fk_sol.line_id IS NOT NULL THEN
                'line:sales_order:' || fk_o.source_system || ':' || fk_o.doc_no || ':'
                || COALESCE(fk_sol.source_line_no, fk_sol.line_id::text)
        END,
        fl_res.to_order_line_key
    ) AS effective_order_line_key,
    COALESCE(dl.source_line_id, fl_res.link_sol_line_id) AS resolved_order_line_id,
    (
        fk_sol.line_id IS NOT NULL
        AND fl_res.to_order_line_key IS NOT NULL
        AND (
            'line:sales_order:' || fk_o.source_system || ':' || fk_o.doc_no || ':'
            || COALESCE(fk_sol.source_line_no, fk_sol.line_id::text)
        ) <> fl_res.to_order_line_key
    ) AS has_conflict,
    CASE
        WHEN fk_sol.line_id IS NOT NULL AND fl_res.to_order_line_key IS NOT NULL AND (
            'line:sales_order:' || fk_o.source_system || ':' || fk_o.doc_no || ':'
            || COALESCE(fk_sol.source_line_no, fk_sol.line_id::text)
        ) <> fl_res.to_order_line_key THEN 'conflict'
        WHEN fk_sol.line_id IS NOT NULL THEN 'fk'
        WHEN fl_res.to_order_line_key IS NOT NULL THEN 'link'
        ELSE 'unlinked'
    END AS carrier_used
FROM std_delivery_lines dl
JOIN std_deliveries d ON d.delivery_id = dl.delivery_id
LEFT JOIN std_sales_order_lines fk_sol ON fk_sol.line_id = dl.source_line_id
LEFT JOIN std_sales_orders fk_o ON fk_o.order_id = fk_sol.order_id
LEFT JOIN (
    SELECT fl.tenant_id,
           fl.from_line_key,
           fl.to_order_line_key,
           link_sol.line_id AS link_sol_line_id
    FROM ont_fulfillment_links fl
    LEFT JOIN std_sales_orders link_o
      ON link_o.tenant_id = fl.tenant_id
     AND fl.to_order_line_key LIKE (
         'line:sales_order:' || link_o.source_system || ':' || link_o.doc_no || ':%'
     )
    LEFT JOIN std_sales_order_lines link_sol
      ON link_sol.order_id = link_o.order_id
     AND (
         'line:sales_order:' || link_o.source_system || ':' || link_o.doc_no || ':'
         || COALESCE(link_sol.source_line_no, link_sol.line_id::text)
     ) = fl.to_order_line_key
    WHERE fl.source_kind = 'delivery_line'
      AND fl.status IN ('confirmed_by_rule', 'confirmed_by_instance')
    OFFSET 0
) fl_res
  ON fl_res.tenant_id = d.tenant_id
 AND fl_res.from_line_key = (
     'line:delivery:' || d.source_system || ':' || d.doc_no || ':'
     || COALESCE(dl.source_line_no, dl.line_id::text)
 )
UNION ALL
SELECT
    r.tenant_id,
    'return_line'::text AS source_kind,
    r.doc_no AS source_doc_no,
    rl.line_id AS source_line_id_pk,
    rl.product_id,
    rl.base_qty,
    r.is_reversal,
    r.business_date,
    ('line:return:' || r.source_system || ':' || r.doc_no || ':'
     || COALESCE(rl.source_line_no, rl.line_id::text)) AS from_line_key,
    CASE
        WHEN fk_sol.line_id IS NOT NULL THEN
            'line:sales_order:' || fk_o.source_system || ':' || fk_o.doc_no || ':'
            || COALESCE(fk_sol.source_line_no, fk_sol.line_id::text)
    END AS fk_order_line_key,
    fl_res.to_order_line_key AS link_order_line_key,
    COALESCE(
        CASE
            WHEN fk_sol.line_id IS NOT NULL THEN
                'line:sales_order:' || fk_o.source_system || ':' || fk_o.doc_no || ':'
                || COALESCE(fk_sol.source_line_no, fk_sol.line_id::text)
        END,
        fl_res.to_order_line_key
    ) AS effective_order_line_key,
    COALESCE(rl.source_line_id, fl_res.link_sol_line_id) AS resolved_order_line_id,
    (
        fk_sol.line_id IS NOT NULL
        AND fl_res.to_order_line_key IS NOT NULL
        AND (
            'line:sales_order:' || fk_o.source_system || ':' || fk_o.doc_no || ':'
            || COALESCE(fk_sol.source_line_no, fk_sol.line_id::text)
        ) <> fl_res.to_order_line_key
    ) AS has_conflict,
    CASE
        WHEN fk_sol.line_id IS NOT NULL AND fl_res.to_order_line_key IS NOT NULL AND (
            'line:sales_order:' || fk_o.source_system || ':' || fk_o.doc_no || ':'
            || COALESCE(fk_sol.source_line_no, fk_sol.line_id::text)
        ) <> fl_res.to_order_line_key THEN 'conflict'
        WHEN fk_sol.line_id IS NOT NULL THEN 'fk'
        WHEN fl_res.to_order_line_key IS NOT NULL THEN 'link'
        ELSE 'unlinked'
    END AS carrier_used
FROM std_return_lines rl
JOIN std_returns r ON r.return_id = rl.return_id
LEFT JOIN std_sales_order_lines fk_sol ON fk_sol.line_id = rl.source_line_id
LEFT JOIN std_sales_orders fk_o ON fk_o.order_id = fk_sol.order_id
LEFT JOIN (
    SELECT fl.tenant_id,
           fl.from_line_key,
           fl.to_order_line_key,
           link_sol.line_id AS link_sol_line_id
    FROM ont_fulfillment_links fl
    LEFT JOIN std_sales_orders link_o
      ON link_o.tenant_id = fl.tenant_id
     AND fl.to_order_line_key LIKE (
         'line:sales_order:' || link_o.source_system || ':' || link_o.doc_no || ':%'
     )
    LEFT JOIN std_sales_order_lines link_sol
      ON link_sol.order_id = link_o.order_id
     AND (
         'line:sales_order:' || link_o.source_system || ':' || link_o.doc_no || ':'
         || COALESCE(link_sol.source_line_no, link_sol.line_id::text)
     ) = fl.to_order_line_key
    WHERE fl.source_kind = 'return_line'
      AND fl.status IN ('confirmed_by_rule', 'confirmed_by_instance')
    OFFSET 0
) fl_res
  ON fl_res.tenant_id = r.tenant_id
 AND fl_res.from_line_key = (
     'line:return:' || r.source_system || ':' || r.doc_no || ':'
     || COALESCE(rl.source_line_no, rl.line_id::text)
 );
"""

_QTY_COLUMNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("std_sales_order_lines", ("trade_qty", "base_qty", "ordered_base_qty")),
    ("std_return_lines", ("trade_qty", "base_qty", "received_base_qty")),
    ("std_delivery_lines", ("base_qty", "signed_base_qty")),
    ("std_purchase_order_lines", ("trade_qty", "base_qty")),
    ("std_inventory_snapshots", ("on_hand", "allocated", "available")),
    ("std_inventory_moves", ("base_qty",)),
    ("std_stock_count_lines", ("counted_qty",)),
)


def upgrade() -> None:
    op.execute("DROP VIEW IF EXISTS v_link_fulfillment")
    for table, cols in _QTY_COLUMNS:
        alters = ", ".join(f"ALTER COLUMN {col} TYPE NUMERIC(18,6)" for col in cols)
        op.execute(f"ALTER TABLE {table} {alters}")
    op.execute("""
        DO $$
        BEGIN
            IF to_regclass('public.ont_uom_conversions') IS NOT NULL THEN
                ALTER TABLE ont_uom_conversions ALTER COLUMN units_per_trade TYPE NUMERIC(18,6);
            END IF;
        END $$;
    """)
    op.execute(_V_LINK_FULFILLMENT_SQL)
    op.execute("GRANT SELECT ON v_link_fulfillment TO smb_staff, smb_sales")

    # 销售行五态 cost_state（不授予 smb_sales，严格维持列级 RLS 隔离）
    op.execute("""
        ALTER TABLE std_sales_order_lines
            ADD COLUMN IF NOT EXISTS cost_state TEXT;
        ALTER TABLE std_sales_order_lines
            DROP CONSTRAINT IF EXISTS ck_std_sales_order_lines_cost_state,
            ADD CONSTRAINT ck_std_sales_order_lines_cost_state
                CHECK (
                    cost_state IS NULL
                    OR cost_state IN (
                        'known_positive',
                        'known_sub_cent',
                        'confirmed_zero',
                        'missing',
                        'suspicious_placeholder'
                    )
                );
    """)

    # 库存快照 cost_source 允许 partial_lots_sum（保留已知批次货值 + 披露缺价批次）
    op.execute("""
        ALTER TABLE std_inventory_snapshots
            DROP CONSTRAINT IF EXISTS ck_std_inventory_snapshots_cost_source,
            ADD CONSTRAINT ck_std_inventory_snapshots_cost_source
                CHECK (
                    cost_source IS NULL
                    OR cost_source IN (
                        'snapshot_total',
                        'snapshot_unit',
                        'lots_sum',
                        'partial_lots_sum',
                        'missing',
                        'conflict'
                    )
                );
    """)


def downgrade() -> None:
    # 降级前检查是否存在超过 3 位小数的数量行，防止 NUMERIC(18,6)->(14,3) 静默舍入损账
    for table, cols in _QTY_COLUMNS:
        cond = " OR ".join(f"({col} IS NOT NULL AND {col} <> ROUND({col}, 3))" for col in cols)
        op.execute(
            f"""
            DO $$
            DECLARE bad_cnt BIGINT;
            BEGIN
                SELECT COUNT(*) INTO bad_cnt FROM public.{table} WHERE {cond};
                IF bad_cnt > 0 THEN
                    RAISE EXCEPTION '拒绝有损降级 0045: 表 % 存在 % 行超过 3 位小数的数量',
                        '{table}', bad_cnt;
                END IF;
            END $$;
            """
        )
    op.execute("""
        UPDATE std_inventory_snapshots
        SET cost_source = 'missing'
        WHERE cost_source = 'partial_lots_sum';
        ALTER TABLE std_inventory_snapshots
            DROP CONSTRAINT IF EXISTS ck_std_inventory_snapshots_cost_source,
            ADD CONSTRAINT ck_std_inventory_snapshots_cost_source
                CHECK (
                    cost_source IS NULL
                    OR cost_source IN (
                        'snapshot_total',
                        'snapshot_unit',
                        'lots_sum',
                        'missing',
                        'conflict'
                    )
                );
        ALTER TABLE std_sales_order_lines
            DROP CONSTRAINT IF EXISTS ck_std_sales_order_lines_cost_state,
            DROP COLUMN IF EXISTS cost_state;
    """)
    op.execute("DROP VIEW IF EXISTS v_link_fulfillment")
    for table, cols in _QTY_COLUMNS:
        alters = ", ".join(f"ALTER COLUMN {col} TYPE NUMERIC(14,3)" for col in cols)
        op.execute(f"ALTER TABLE {table} {alters}")
    op.execute("""
        DO $$
        BEGIN
            IF to_regclass('public.ont_uom_conversions') IS NOT NULL THEN
                ALTER TABLE ont_uom_conversions ALTER COLUMN units_per_trade TYPE NUMERIC(14,3);
            END IF;
        END $$;
    """)
    op.execute(_V_LINK_FULFILLMENT_SQL)
    op.execute("GRANT SELECT ON v_link_fulfillment TO smb_staff, smb_sales")
