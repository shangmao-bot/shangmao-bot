"""P0-06 B 级净销按业务日计入有符号明细，无法归属的跨窗单头冲销待核。"""

from alembic import op

revision = "0043_action_net_sales"
down_revision = "0042_wo58_distill_lean_foundation"
branch_labels = None
depends_on = None

# CREATE OR REPLACE 保留函数标识、所有者和 0037 的执行授权。
_NET = """
CREATE OR REPLACE FUNCTION public.fn_action_net_sales(
    t TEXT, d1 DATE, d2 DATE, bc BIGINT, sku_key TEXT
) RETURNS NUMERIC LANGUAGE sql STABLE SECURITY INVOKER
SET search_path = pg_catalog, public, pg_temp AS $$
WITH sales AS (
    SELECT o.order_id, o.original_doc_id, o.is_reversal, COUNT(l.line_id) AS n,
           SUM(CASE WHEN l.is_free_gift OR (sku_key IS NOT NULL AND p.sku IS DISTINCT FROM sku_key)
                    THEN 0 ELSE l.trade_qty * l.trade_unit_price_cents END) AS amount
    FROM public.std_sales_orders o
    LEFT JOIN public.std_sales_order_lines l ON l.order_id = o.order_id
    LEFT JOIN public.std_products p ON p.tenant_id = t AND p.product_id = l.product_id
    WHERE o.tenant_id = t AND o.order_status = 'confirmed' AND o.business_date BETWEEN d1 AND d2
      AND (bc IS NULL OR o.billing_customer_id = bc OR o.delivery_store_id = bc
           OR EXISTS (SELECT 1 FROM public.std_customers c WHERE c.tenant_id = t
             AND c.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
             AND COALESCE(c.billing_customer_id, c.customer_id) = bc))
    GROUP BY o.order_id
), refunds AS (
    SELECT r.return_id, r.original_doc_id, r.is_reversal, r.header_return_amount_cents,
           COUNT(l.line_id) AS n,
           SUM(CASE WHEN l.is_free_gift OR src.is_free_gift
                         OR (sku_key IS NOT NULL AND p.sku IS DISTINCT FROM sku_key)
                    THEN 0 ELSE l.trade_qty * l.trade_unit_price_cents END) AS amount
    FROM public.std_returns r
    LEFT JOIN public.std_return_lines l ON l.return_id = r.return_id
    LEFT JOIN (
        SELECT sl.line_id, sl.is_free_gift FROM public.std_sales_order_lines sl
        JOIN public.std_sales_orders so ON so.order_id = sl.order_id AND so.tenant_id = t
    ) src ON src.line_id = l.source_line_id
    LEFT JOIN public.std_products p ON p.tenant_id = t AND p.product_id = l.product_id
    WHERE r.tenant_id = t AND r.return_status = 'confirmed' AND r.business_date BETWEEN d1 AND d2
      AND (bc IS NULL OR r.customer_id = bc OR EXISTS (
           SELECT 1 FROM public.std_customers c WHERE c.tenant_id = t
              AND c.customer_id = r.customer_id
              AND COALESCE(c.billing_customer_id, c.customer_id) = bc))
    GROUP BY r.return_id
), cancelled_sales AS (
    SELECT original_doc_id AS id FROM sales WHERE is_reversal AND n = 0
), cancelled_returns AS (
    SELECT original_doc_id AS id FROM refunds WHERE is_reversal AND n = 0
), ledger AS (
    SELECT CASE WHEN s.n = 0 THEN NULL
                WHEN s.is_reversal THEN -s.amount ELSE s.amount END AS delta
    FROM sales s
    WHERE NOT (s.n = 0 AND s.is_reversal)
      AND NOT EXISTS (SELECT 1 FROM cancelled_sales x WHERE x.id = s.order_id)
    UNION ALL
    SELECT CASE WHEN r.n = 0 AND sku_key IS NULL THEN -r.header_return_amount_cents
                WHEN r.n = 0 THEN NULL
                WHEN r.is_reversal THEN r.amount ELSE -r.amount END
    FROM refunds r
    WHERE NOT (r.n = 0 AND r.is_reversal)
      AND NOT EXISTS (SELECT 1 FROM cancelled_returns x WHERE x.id = r.return_id)
)
SELECT CASE
    WHEN EXISTS (SELECT 1 FROM cancelled_sales x WHERE NOT EXISTS (
        SELECT 1 FROM sales orig WHERE orig.order_id = x.id AND NOT orig.is_reversal))
      OR EXISTS (SELECT 1 FROM cancelled_returns x WHERE NOT EXISTS (
        SELECT 1 FROM refunds orig WHERE orig.return_id = x.id AND NOT orig.is_reversal))
      OR COUNT(delta) <> COUNT(*) THEN NULL
    ELSE ROUND(COALESCE(SUM(delta), 0)) END
FROM ledger
$$;
"""

_ORIGINAL = """
CREATE OR REPLACE FUNCTION public.fn_action_net_sales(
    t TEXT, d1 DATE, d2 DATE, bc BIGINT, sku_key TEXT
) RETURNS NUMERIC LANGUAGE sql STABLE SECURITY INVOKER
SET search_path = pg_catalog, public, pg_temp AS $$
WITH sales AS (
    SELECT SUM(ROUND(l.trade_qty * l.trade_unit_price_cents)) AS amount
      FROM public.std_sales_orders o
      JOIN public.std_sales_order_lines l ON l.order_id = o.order_id
      JOIN public.std_products p ON p.tenant_id = t AND p.product_id = l.product_id
     WHERE o.tenant_id = t AND o.order_status = 'confirmed' AND NOT o.is_reversal
       AND NOT COALESCE(l.is_free_gift, FALSE)
       AND o.business_date BETWEEN d1 AND d2
       AND (sku_key IS NULL OR p.sku = sku_key)
       AND (bc IS NULL OR o.billing_customer_id = bc OR o.delivery_store_id = bc
            OR EXISTS (SELECT 1 FROM public.std_customers c WHERE c.tenant_id = t
                 AND c.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
                 AND COALESCE(c.billing_customer_id, c.customer_id) = bc))
       AND NOT EXISTS (
            SELECT 1 FROM public.std_sales_orders rv
             WHERE rv.tenant_id = t AND rv.is_reversal AND rv.original_doc_id = o.order_id
               AND rv.order_status = 'confirmed' AND rv.business_date BETWEEN d1 AND d2)
), refunds AS (
    SELECT r.return_id, r.header_return_amount_cents, COUNT(rl.line_id) AS line_count,
           SUM(CASE WHEN COALESCE(rl.is_free_gift, FALSE) OR COALESCE(src.is_free_gift, FALSE)
                         OR (sku_key IS NOT NULL AND p.sku IS DISTINCT FROM sku_key) THEN 0
                    ELSE ROUND(rl.trade_qty * rl.trade_unit_price_cents) END) AS amount
      FROM public.std_returns r
      LEFT JOIN public.std_return_lines rl ON rl.return_id = r.return_id
      LEFT JOIN (
          SELECT l.line_id, l.is_free_gift FROM public.std_sales_order_lines l
          JOIN public.std_sales_orders o ON o.order_id = l.order_id AND o.tenant_id = t
      ) src ON src.line_id = rl.source_line_id
      LEFT JOIN public.std_products p ON p.tenant_id = t AND p.product_id = rl.product_id
     WHERE r.tenant_id = t AND r.return_status = 'confirmed' AND NOT r.is_reversal
       AND r.business_date BETWEEN d1 AND d2
       AND (bc IS NULL OR r.customer_id = bc OR EXISTS (
            SELECT 1 FROM public.std_customers c WHERE c.tenant_id = t
              AND c.customer_id = r.customer_id
              AND COALESCE(c.billing_customer_id, c.customer_id) = bc))
       AND NOT EXISTS (
            SELECT 1 FROM public.std_returns rv
             WHERE rv.tenant_id = t AND rv.is_reversal AND rv.original_doc_id = r.return_id
               AND rv.return_status = 'confirmed' AND rv.business_date BETWEEN d1 AND d2)
     GROUP BY r.return_id
)
SELECT CASE WHEN BOOL_OR(line_count = 0 AND (sku_key IS NOT NULL
                                     OR header_return_amount_cents IS NULL))
            THEN NULL
            ELSE COALESCE((SELECT amount FROM sales), 0)
                 - COALESCE(SUM(CASE WHEN line_count > 0 THEN amount
                                     ELSE header_return_amount_cents END), 0)
       END
  FROM refunds
$$;
"""


def upgrade() -> None:
    op.execute(_NET)


def downgrade() -> None:
    op.execute(_ORIGINAL)
