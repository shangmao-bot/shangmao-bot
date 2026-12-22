"""单据红冲后的有效范围。调用方负责限定原单、主体和业务日。"""


def active_document_sql(*, returns: bool, first: str, last: str, sku: str) -> str:
    """只拼接固定列名或参数占位符。无明细冲销作整单撤销，部分冲销保留剩余商品。"""
    # 明细没有开放 tenant_id，使用单头的租户条件和全局唯一单头主键关联。
    if returns:
        head, lines, key, state, a = "returns", "return_lines", "return_id", "return_status", "r"
    else:
        head, lines, key, state, a = (
            "sales_orders",
            "sales_order_lines",
            "order_id",
            "order_status",
            "o",
        )
    return f"""
    AND NOT EXISTS (
        SELECT 1 FROM public.std_{head} rv
        WHERE rv.tenant_id = {a}.tenant_id AND rv.original_doc_id = {a}.{key}
          AND rv.{state} = 'confirmed' AND rv.is_reversal
          AND rv.business_date BETWEEN {first} AND {last}
          AND (
            NOT EXISTS (SELECT 1 FROM public.std_{lines} any_l WHERE any_l.{key} = rv.{key})
            OR NOT EXISTS (
                SELECT item.product_id FROM public.std_{lines} item
                JOIN public.std_products prod ON prod.product_id = item.product_id
                    AND prod.tenant_id = {a}.tenant_id
                WHERE item.{key} = {a}.{key} AND NOT item.is_free_gift
                  AND (CAST({sku} AS text) IS NULL OR prod.sku = {sku})
                GROUP BY item.product_id
                HAVING SUM(item.base_qty) > COALESCE((
                    SELECT SUM(part.base_qty) FROM public.std_{head} rev
                    JOIN public.std_{lines} part ON part.{key} = rev.{key}
                    WHERE rev.tenant_id = {a}.tenant_id AND rev.original_doc_id = {a}.{key}
                      AND rev.{state} = 'confirmed' AND rev.is_reversal
                      AND rev.business_date BETWEEN {first} AND {last}
                      AND part.product_id = item.product_id AND NOT part.is_free_gift
                ), 0)
            )
          )
    )
    """
