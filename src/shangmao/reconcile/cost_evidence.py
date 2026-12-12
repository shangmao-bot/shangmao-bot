"""舟谱标准包的历史行成本隔离。只在有成本权限的查询中引用。"""

ZHOUPU_BATCHES_SQL = """
    SELECT b.batch_id FROM sync_batches b
    WHERE b.exporter_name = 'auto_fetch:zhoupu'
       OR starts_with(b.exporter_name, 'auto_fetch:zhoupu:')
"""

# batch_id 是全库主键。规则证据必须和批次同租户，未知版本和导出器变体均不解锁。
LEGACY_ZHOUPU_BATCHES_SQL = f"""
    {ZHOUPU_BATCHES_SQL}
    EXCEPT
    SELECT b.batch_id FROM sync_batches b
    JOIN raw_documents d USING (tenant_id, batch_id)
    WHERE b.exporter_name = 'auto_fetch:zhoupu'
      AND d.doc_type = 'zhoupu_sales_evidence' AND d.payload->'version' = '1'::jsonb
"""

# 销售、赠品与关联退货统一依原销售单所属批次判断。保留数量和收入，不改存量行。
# order_id 是全库主键。按旧单主键集合判定，避免在 RLS 下逐行反复关联订单。
COSTED_SALES_LINES_SQL = f"""(
    SELECT l.tenant_id, l.order_id, l.line_id, l.product_id, l.is_free_gift,
           l.trade_qty, l.trade_unit_price_cents, l.base_qty,
           CASE WHEN l.order_id NOT IN (
               SELECT order_id FROM std_sales_orders
               WHERE batch_id IN ({LEGACY_ZHOUPU_BATCHES_SQL})
           ) THEN l.unit_cost_cents END AS unit_cost_cents
    FROM std_sales_order_lines l
)"""
