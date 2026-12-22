"""P0-06 同步数据库复核的三个计数指标，净销使用 0043。"""

import re

from alembic import op
from alembic.script import ScriptDirectory

revision = "0043b_action_document_counts"
down_revision = "0043_action_net_sales"
branch_labels = None
depends_on = None


def _original() -> str:
    scripts = ScriptDirectory.from_config(op.get_context().config)
    rev38 = scripts.get_revision("0038_audit_remediation").module
    rev39 = scripts.get_revision("0039_wo54_audit_remediation").module
    original = rev39._build_verify_fn_sql(rev38._VERIFY_FN_0038_SQL)
    # 保持当前函数标识和权限不变，不重复执行 0038 的授权语句。
    return original.split("REVOKE ALL ON FUNCTION fn_verify_action_evidence_in_db", 1)[0]


# 与应用条件同义，迁移冻结版本不能在重放时引用可能改变的运行时代码。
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


def _updated(sql: str) -> str:
    start = sql.index("IF v_mkey = 'order_count' THEN")
    end = sql.index("ELSIF v_mkey = 'net_sales_cents' THEN", start)
    body = sql[start:end]
    for returns, table, alias, expected in (
        (False, "sales_orders", "rv", 2),
        (True, "returns", "rrv", 1),
    ):
        for first, last in (("v_base_s", "v_base_e"), ("v_obs_s", "v_as_of")):
            pattern = (
                rf"AND NOT EXISTS \(\s+SELECT 1 FROM public\.std_{table} {alias}\s+"
                rf"WHERE [^()]+?{alias}\.business_date BETWEEN {first} AND {last}\s+\)"
            )
            body, count = re.subn(
                pattern,
                active_document_sql(returns=returns, first=first, last=last, sku="v_sku"),
                body,
            )
            if count != expected:
                raise RuntimeError(f"0043b: {table} {first} 预期 {expected} 处，实际 {count}")
    return sql[:start] + body + sql[end:]


def upgrade() -> None:
    op.execute(_updated(_original()))


def downgrade() -> None:
    op.execute(_original())
