"""WO-49 收款行动绑定原始证据与实际核销，净销改善排除赠品进退。"""

from alembic import op
from alembic.script import ScriptDirectory

revision = "0037_action_evidence"
down_revision = "0036_ingest_facts"
branch_labels = None
depends_on = None

# 调用方与 DB 触发器使用同一口径。普通会话查询仍受所属角色及 RLS 约束。
_METRICS = """
CREATE FUNCTION public.fn_action_net_sales(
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
REVOKE ALL ON FUNCTION public.fn_action_net_sales(TEXT, DATE, DATE, BIGINT, TEXT) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_action_net_sales(TEXT, DATE, DATE, BIGINT, TEXT)
    TO smb_staff, smb_sales;

CREATE FUNCTION public.fn_action_payment_cleared(
    t TEXT, sid BIGINT, docs TEXT[], cutoff DATE
) RETURNS BOOLEAN LANGUAGE sql STABLE SECURITY INVOKER
SET search_path = pg_catalog, public, pg_temp AS $$
WITH sig AS (
    SELECT billing_customer_id AS bc, evidence_docs AS evidence, entity_type
      FROM public.sig_signal_events
     WHERE tenant_id = t AND signal_id = sid AND signal_code = 'sf_02'
), checked AS (
    SELECT p.doc_no, p.amount_cents, SUM(a.amount_cents) AS allocated,
           BOOL_AND(a.amount_cents > 0 AND o.order_id IS NOT NULL) AS valid,
           BOOL_OR(CASE WHEN s.entity_type = 'customer' THEN s.evidence ? o.doc_no
                        ELSE s.evidence ? p.doc_no END) AS related
      FROM sig s
      JOIN public.std_payments p ON p.tenant_id = t AND p.business_date <= cutoff
      JOIN public.std_customers c ON c.tenant_id = t AND c.customer_id = p.customer_id
        AND COALESCE(c.billing_customer_id, c.customer_id) = s.bc
      LEFT JOIN public.std_payment_allocations a ON a.tenant_id = t AND a.payment_id = p.payment_id
      LEFT JOIN public.std_sales_orders o ON o.tenant_id = t AND o.order_id = a.order_id
        AND o.billing_customer_id = s.bc AND o.order_status = 'confirmed' AND NOT o.is_reversal
        AND o.business_date <= cutoff AND NOT EXISTS (
            SELECT 1 FROM public.std_sales_orders rv WHERE rv.tenant_id = t AND rv.is_reversal
               AND rv.order_status = 'confirmed' AND rv.original_doc_id = o.order_id
               AND rv.business_date <= cutoff)
     WHERE p.doc_no = ANY(docs) OR (s.entity_type = 'ledger' AND s.evidence ? p.doc_no)
     GROUP BY p.doc_no, p.amount_cents
)
SELECT COUNT(*) > 0 AND COUNT(*) = (SELECT COUNT(DISTINCT d) FROM unnest(docs) d)
       AND BOOL_AND(doc_no = ANY(docs) AND valid IS TRUE AND related IS TRUE
                    AND amount_cents > 0 AND amount_cents = COALESCE(allocated, 0))
  FROM checked
$$;
REVOKE ALL ON FUNCTION public.fn_action_payment_cleared(TEXT, BIGINT, TEXT[], DATE) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fn_action_payment_cleared(TEXT, BIGINT, TEXT[], DATE) TO smb_staff;
"""


def _previous_guard() -> str:
    # 复用已冻结迁移的函数定义，避免复制与维护两份七百行的守卫代码。
    scripts = ScriptDirectory.from_config(op.get_context().config)
    return scripts.get_revision("0035_audit_tz_setup_guards").module._build_verify_fn_sql(
        patched=True
    )


def upgrade() -> None:
    sql = _previous_guard()
    start = sql.index("        ELSIF v_mkey = 'net_sales_cents' THEN")
    end = sql.index("        ELSE\n            RAISE EXCEPTION 'Level B direct DB", start)
    sql = (
        sql[:start]
        + """
        ELSIF v_mkey = 'net_sales_cents' THEN
            v_base_v := public.fn_action_net_sales(
                p_tenant_id, v_base_s, v_base_e, v_eff_bc, v_sku);
            v_obs_v := public.fn_action_net_sales(p_tenant_id, v_obs_s, v_as_of, v_eff_bc, v_sku);
            IF v_base_v IS NULL OR v_obs_v IS NULL THEN
                RAISE EXCEPTION 'Level B return scope is unverified'
                    USING ERRCODE = 'check_violation';
            END IF;
"""
        + sql[end:]
    )
    insert = sql.index("        RETURN;", sql.index("        IF v_found < v_expected THEN"))
    sql = (
        sql[:insert]
        + """
        IF EXISTS (SELECT 1 FROM public.sig_signal_events WHERE tenant_id = p_tenant_id
                   AND signal_id = p_signal_id AND signal_code = 'sf_02')
           AND (v_doc_type <> 'payment' OR NOT public.fn_action_payment_cleared(
                    p_tenant_id, p_signal_id, v_docs, v_ver_dt)) THEN
            RAISE EXCEPTION 'Level A payment evidence not reconciled'
                USING ERRCODE = 'check_violation';
        END IF;
"""
        + sql[insert:]
    )
    sql = sql.replace(
        "AND rv.original_doc_id = o.order_id",
        "AND rv.order_status = 'confirmed' AND rv.original_doc_id = o.order_id",
    )
    op.execute(_METRICS)
    op.execute(sql)


def downgrade() -> None:
    op.execute(_previous_guard())
    op.execute("DROP FUNCTION public.fn_action_payment_cleared(TEXT, BIGINT, TEXT[], DATE)")
    op.execute("DROP FUNCTION public.fn_action_net_sales(TEXT, DATE, DATE, BIGINT, TEXT)")
