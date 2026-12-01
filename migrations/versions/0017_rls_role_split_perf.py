"""0017 rls_role_split_perf：按库内组角色拆分高频业务表 RLS 策略，消除职员端 SubPlan 估算失真。

背景（大规模脱敏快照压测实测发现）：
- 原 0002/0005/0008 的 rep_scope / scope 策略挂在 TO public 上，包含
  `app.role IN (...) OR EXISTS (SELECT 1 FROM std_assignments ...)`；
- PostgreSQL 规划器会为 smb_staff（老板/财务/运营/供应链/管理员）的每条查询挂上永不执行的
  EXISTS SubPlan，将估算成本虚高至 8,300 万+，不仅反复触发 LLVM JIT 编译（单次 0.7~4s），
  还诱发 1,660 万行 Nested Loop 与 61 万次逐行索引扫描；
- 本迁移严格保持全部表 FORCE ROW LEVEL SECURITY 与租户隔离零放松，仅将策略按库内组角色
  拆分至 TO smb_staff（强绑 current_user='smb_staff' 与职员 app.role，无 SubPlan）和
  TO smb_sales（强绑 current_user='smb_sales'、app.role='sales' 与原归属 EXISTS 过滤），
  未切角色的裸 smb_app 仍 100% fail-closed（0 行可见）。

Revision ID: 0016 -> 0017
"""

from __future__ import annotations

from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None

_STAFF = "('boss','finance','ops','scm','admin')"

_CUST_NK = (
    "(CASE WHEN c.key_quality = 'external_code' "
    "AND c.external_code IS NOT NULL AND c.external_code <> '' "
    "THEN 'cust:' || c.source_system || ':' || c.external_code "
    "ELSE 'cust:' || c.source_system || ':name:' || c.name END)"
)

_RESTRICTIVE_SPLITS: tuple[tuple[str, str, str], ...] = (
    (
        "std_sales_orders",
        "rls_std_sales_orders_rep_scope",
        """EXISTS (
            SELECT 1 FROM std_assignments a
            WHERE a.tenant_id = std_sales_orders.tenant_id
              AND a.customer_id = COALESCE(std_sales_orders.delivery_store_id, std_sales_orders.billing_customer_id)
              AND a.rep_user_id = current_setting('app.user_id', true)
              AND a.valid_to IS NULL
        )""",
    ),
    (
        "std_sales_order_lines",
        "rls_sol_rep_scope",
        """EXISTS (
            SELECT 1 FROM std_sales_orders o
            JOIN std_assignments a
              ON a.tenant_id = o.tenant_id
             AND a.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
             AND a.rep_user_id = current_setting('app.user_id', true)
             AND a.valid_to IS NULL
            WHERE o.order_id = std_sales_order_lines.order_id
        )""",
    ),
    (
        "std_returns",
        "rls_std_returns_rep_scope",
        """EXISTS (
            SELECT 1 FROM std_assignments a
            WHERE a.tenant_id = std_returns.tenant_id
              AND a.customer_id = std_returns.customer_id
              AND a.rep_user_id = current_setting('app.user_id', true)
              AND a.valid_to IS NULL
        )""",
    ),
    (
        "std_return_lines",
        "rls_return_lines_rep_scope",
        """EXISTS (
            SELECT 1 FROM std_returns rt
            JOIN std_assignments a
              ON a.tenant_id = rt.tenant_id
             AND a.customer_id = rt.customer_id
             AND a.rep_user_id = current_setting('app.user_id', true)
             AND a.valid_to IS NULL
            WHERE rt.return_id = std_return_lines.return_id
        )""",
    ),
    (
        "std_deliveries",
        "rls_deliveries_rep_scope",
        """EXISTS (
            SELECT 1 FROM std_sales_orders o
            JOIN std_assignments a
              ON a.tenant_id = o.tenant_id
             AND a.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
             AND a.rep_user_id = current_setting('app.user_id', true)
             AND a.valid_to IS NULL
            WHERE o.order_id = std_deliveries.sales_order_id
        )""",
    ),
    (
        "std_delivery_lines",
        "rls_delivery_lines_rep_scope",
        """EXISTS (
            SELECT 1 FROM std_deliveries d
            JOIN std_sales_orders o ON o.order_id = d.sales_order_id
            JOIN std_assignments a
              ON a.tenant_id = o.tenant_id
             AND a.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
             AND a.rep_user_id = current_setting('app.user_id', true)
             AND a.valid_to IS NULL
            WHERE d.delivery_id = std_delivery_lines.delivery_id
        )""",
    ),
    (
        "std_payments",
        "rls_std_payments_rep_scope",
        """EXISTS (
            SELECT 1 FROM std_assignments a
            WHERE a.tenant_id = std_payments.tenant_id
              AND a.customer_id = std_payments.customer_id
              AND a.rep_user_id = current_setting('app.user_id', true)
              AND a.valid_to IS NULL
        )""",
    ),
    (
        "std_payment_allocations",
        "rls_allocations_rep_scope",
        """EXISTS (
            SELECT 1 FROM std_payments p
            JOIN std_assignments a
              ON a.tenant_id = p.tenant_id
             AND a.customer_id = p.customer_id
             AND a.rep_user_id = current_setting('app.user_id', true)
             AND a.valid_to IS NULL
            WHERE p.payment_id = std_payment_allocations.payment_id
        )""",
    ),
    (
        "std_ar_snapshots",
        "rls_std_ar_snapshots_rep_scope",
        """EXISTS (
            SELECT 1 FROM std_assignments a
            WHERE a.tenant_id = std_ar_snapshots.tenant_id
              AND a.customer_id = std_ar_snapshots.customer_id
              AND a.rep_user_id = current_setting('app.user_id', true)
              AND a.valid_to IS NULL
        )""",
    ),
)

_MERGES_SALES_COND = f"""(
    status = 'confirmed'
    AND (
        entity_type <> 'customer'
        OR EXISTS (
            SELECT 1 FROM std_customers c
            JOIN std_assignments a
              ON a.tenant_id = c.tenant_id
             AND a.customer_id = c.customer_id
             AND a.rep_user_id = current_setting('app.user_id', true)
             AND a.valid_to IS NULL
            WHERE c.tenant_id = ont_canonical_merges.tenant_id
              AND {_CUST_NK} = ont_canonical_merges.member_key
        )
    )
)"""

_BINDINGS_SALES_COND = f"""(
    entity_type <> 'customer'
    OR EXISTS (
        SELECT 1 FROM std_customers c
        JOIN std_assignments a
          ON a.tenant_id = c.tenant_id
         AND a.customer_id = c.customer_id
         AND a.rep_user_id = current_setting('app.user_id', true)
         AND a.valid_to IS NULL
        WHERE c.tenant_id = ont_entity_dimension_bindings.tenant_id
          AND (
              {_CUST_NK} = ont_entity_dimension_bindings.entity_key
              OR EXISTS (
                  SELECT 1 FROM ont_canonical_merges cm
                  WHERE cm.tenant_id = c.tenant_id
                    AND cm.entity_type = 'customer'
                    AND cm.status = 'confirmed'
                    AND cm.member_key = {_CUST_NK}
                    AND cm.canonical_key = ont_entity_dimension_bindings.entity_key
              )
          )
    )
)"""


_V_LINK_FULFILLMENT_FAST = """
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
     AND fl.to_order_line_key LIKE 'line:sales_order:' || link_o.source_system || ':' || link_o.doc_no || ':%'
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
     AND fl.to_order_line_key LIKE 'line:sales_order:' || link_o.source_system || ':' || link_o.doc_no || ':%'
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


def upgrade() -> None:
    op.execute(_V_LINK_FULFILLMENT_FAST)
    # 1) 高频单据与明细表：RESTRICTIVE 策略按组角色拆分
    for table, old_policy, sales_exists in _RESTRICTIVE_SPLITS:
        op.execute(f"DROP POLICY IF EXISTS {old_policy} ON {table}")
        op.execute(f"DROP POLICY IF EXISTS {old_policy}_staff ON {table}")
        op.execute(f"DROP POLICY IF EXISTS {old_policy}_sales ON {table}")
        op.execute(
            f"""
CREATE POLICY {old_policy}_staff ON {table}
    AS RESTRICTIVE
    TO smb_staff
    USING (
        current_user = 'smb_staff'
        AND current_setting('app.role', true) IN {_STAFF}
    );
"""
        )
        op.execute(
            f"""
CREATE POLICY {old_policy}_sales ON {table}
    AS RESTRICTIVE
    TO smb_sales
    USING (
        current_user = 'smb_sales'
        AND current_setting('app.role', true) = 'sales'
        AND {sales_exists}
    );
"""
        )

    # 2) 本体高频表（v_canonical_customers 与维度归属表）：PERMISSIVE 策略按组角色拆分
    op.execute("DROP POLICY IF EXISTS rls_ont_merges_scope ON ont_canonical_merges")
    op.execute("DROP POLICY IF EXISTS rls_ont_merges_scope_staff ON ont_canonical_merges")
    op.execute("DROP POLICY IF EXISTS rls_ont_merges_scope_sales ON ont_canonical_merges")
    op.execute(
        f"""
CREATE POLICY rls_ont_merges_scope_staff ON ont_canonical_merges
    TO smb_staff
    USING (
        current_user = 'smb_staff'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN {_STAFF}
    )
    WITH CHECK (
        current_user = 'smb_staff'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN {_STAFF}
    );
CREATE POLICY rls_ont_merges_scope_sales ON ont_canonical_merges
    FOR SELECT
    TO smb_sales
    USING (
        current_user = 'smb_sales'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) = 'sales'
        AND {_MERGES_SALES_COND}
    );
"""
    )

    op.execute("DROP POLICY IF EXISTS rls_ont_dim_bindings_scope ON ont_entity_dimension_bindings")
    op.execute(
        "DROP POLICY IF EXISTS rls_ont_dim_bindings_scope_staff ON ont_entity_dimension_bindings"
    )
    op.execute(
        "DROP POLICY IF EXISTS rls_ont_dim_bindings_scope_sales ON ont_entity_dimension_bindings"
    )
    op.execute(
        f"""
CREATE POLICY rls_ont_dim_bindings_scope_staff ON ont_entity_dimension_bindings
    TO smb_staff
    USING (
        current_user = 'smb_staff'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN {_STAFF}
    )
    WITH CHECK (
        current_user = 'smb_staff'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN {_STAFF}
    );
CREATE POLICY rls_ont_dim_bindings_scope_sales ON ont_entity_dimension_bindings
    FOR SELECT
    TO smb_sales
    USING (
        current_user = 'smb_sales'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) = 'sales'
        AND {_BINDINGS_SALES_COND}
    );
"""
    )


def downgrade() -> None:
    for table, old_policy, sales_exists in _RESTRICTIVE_SPLITS:
        op.execute(f"DROP POLICY IF EXISTS {old_policy}_staff ON {table}")
        op.execute(f"DROP POLICY IF EXISTS {old_policy}_sales ON {table}")
        op.execute(
            f"""
CREATE POLICY {old_policy} ON {table}
    AS RESTRICTIVE
    USING (
        current_setting('app.role', true) IN {_STAFF}
        OR {sales_exists}
    );
"""
        )

    op.execute("DROP POLICY IF EXISTS rls_ont_merges_scope_staff ON ont_canonical_merges")
    op.execute("DROP POLICY IF EXISTS rls_ont_merges_scope_sales ON ont_canonical_merges")
    op.execute(
        f"""
CREATE POLICY rls_ont_merges_scope ON ont_canonical_merges
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND (current_setting('app.role', true) IN {_STAFF} OR {_MERGES_SALES_COND})
    )
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
"""
    )

    op.execute(
        "DROP POLICY IF EXISTS rls_ont_dim_bindings_scope_staff ON ont_entity_dimension_bindings"
    )
    op.execute(
        "DROP POLICY IF EXISTS rls_ont_dim_bindings_scope_sales ON ont_entity_dimension_bindings"
    )
    op.execute(
        f"""
CREATE POLICY rls_ont_dim_bindings_scope ON ont_entity_dimension_bindings
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND (current_setting('app.role', true) IN {_STAFF} OR {_BINDINGS_SALES_COND})
    )
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
"""
    )
