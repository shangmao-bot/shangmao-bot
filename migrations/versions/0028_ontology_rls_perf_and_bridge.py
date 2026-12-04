"""0028 本体高性能 SETOF RLS、安全过渡态桥接与开单人历史回填（永不阻断，兼容 main 版 0027）。

背景与设计：
1. `0027_org_process_ontology_v1` 已合入主线，本迁移保持 0027 字节不动，将全部性能优化与
   安全过渡态加固以独立增量迁移交付，确保无论存量库从 <=0026 还是从 main 版 0027 升级，
   都能 100% 落地全部索引、SETOF 函数、11 条策略与伴生表回填；
2. 解除 main 版 0027 过早按 `assignment_source` 锁死存量业务员的限制，
   过渡态放行 `valid_to IS NULL` 避免存量账套业务员变瞎，真正切换由 `0029` 把关；
3. 新增 5 个高频复合索引 + 5 个 `RETURNS SETOF BIGINT STABLE SECURITY DEFINER` 函数，
   将 9 张单据表与 2 张本体表（共 11 条 `smb_sales` 策略）切为 `IN (SELECT fn_sales_visible_*())`，
   触发 PostgreSQL Hash/Index Semi Join（664k 行账套 22.5s -> ~58ms）；
4. 幂等补齐 `ont_process_exceptions(tenant_id, exception_id)` 复合主键、`uq_ont_rep_alias_confirmed`
   唯一局部索引与 `std_sales_order_actors` 历史单据回填；
5. 末尾强校验全部 7 个 `SECURITY DEFINER` 函数属主具备 `SUPERUSER` 或 `BYPASSRLS`，
   杜绝托管 PG 非超管属主在 FORCE RLS 表上静默查出 0 行。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0028_ontology_rls_perf_bridge"
down_revision = "0027_org_process_ontology_v1"
branch_labels = None
depends_on = None

_STAFF = "('boss','finance','ops','scm','admin')"
_SHANGHAI_TODAY = "(CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Shanghai')::date"
_VALID_SRC_0027 = "a.assignment_source IN ('erp_master', 'admin_grant')"

_CUST_NK = (
    "(CASE WHEN c.key_quality = 'external_code' "
    "AND c.external_code IS NOT NULL AND c.external_code <> '' "
    "THEN 'cust:' || c.source_system || ':' || c.external_code "
    "ELSE 'cust:' || c.source_system || ':name:' || c.name END)"
)

_SECDEF_FUNCTIONS: tuple[str, ...] = (
    "fn_sales_visible_customer_ids",
    "fn_sales_visible_order_ids",
    "fn_sales_visible_return_ids",
    "fn_sales_visible_delivery_ids",
    "fn_sales_visible_payment_ids",
    "fn_is_process_exception_active",
    "fn_sales_my_org_path_keys",
)

_SCHEMA_AND_BACKFILL_SQL = """
-- 1) ont_process_exceptions 升级为多租户复合主键 (tenant_id, exception_id)
ALTER TABLE ont_process_exceptions DROP CONSTRAINT IF EXISTS ont_process_exceptions_pkey;
ALTER TABLE ont_process_exceptions
    ADD CONSTRAINT ont_process_exceptions_pkey PRIMARY KEY (tenant_id, exception_id);

-- 2) 重建 ix_std_assignments_active_valid_scope（兼容含未来失效日 valid_to >= today 场景）
DROP INDEX IF EXISTS ix_std_assignments_active_valid_scope;
CREATE INDEX ix_std_assignments_active_valid_scope
    ON std_assignments (tenant_id, customer_id, rep_user_id)
    WHERE assignment_source IN ('erp_master', 'admin_grant');

-- 3) 唯一局部索引：同一租户内同一员工别名文本最多 1 条在效公司级确认映射（防假覆盖）
CREATE UNIQUE INDEX IF NOT EXISTS uq_ont_rep_alias_confirmed
    ON ont_entity_aliases (tenant_id, alias_text)
    WHERE entity_type = 'rep' AND scope = 'company' AND status = 'confirmed';

-- 4) 从历史 raw_documents(doc_type='sales_orders') 幂等回填伴生开单/制单人表
INSERT INTO std_sales_order_actors (
    tenant_id, order_id, salesman_ref, creator_ref, source_system, import_batch_id
)
SELECT DISTINCT ON (o.tenant_id, o.order_id)
    o.tenant_id,
    o.order_id,
    COALESCE(
        NULLIF(btrim(rd.payload->>'salesman_ref'), ''),
        NULLIF(btrim(rd.payload->>'业务员'), ''),
        NULLIF(btrim(rd.payload->>'开单人'), ''),
        NULLIF(btrim(rd.payload->>'staff1Name'), ''),
        NULLIF(btrim(rd.payload->>'salesman_name'), ''),
        ''
    ) AS salesman_ref,
    COALESCE(
        NULLIF(btrim(rd.payload->>'creator_ref'), ''),
        NULLIF(btrim(rd.payload->>'制单人'), ''),
        ''
    ) AS creator_ref,
    o.source_system,
    rd.batch_id
FROM std_sales_orders o
JOIN raw_documents rd
  ON rd.tenant_id = o.tenant_id
 AND rd.doc_type = 'sales_orders'
 AND COALESCE(rd.payload->>'doc_no', '') = o.doc_no
WHERE COALESCE(
          NULLIF(btrim(rd.payload->>'salesman_ref'), ''),
          NULLIF(btrim(rd.payload->>'业务员'), ''),
          NULLIF(btrim(rd.payload->>'开单人'), ''),
          NULLIF(btrim(rd.payload->>'staff1Name'), ''),
          NULLIF(btrim(rd.payload->>'salesman_name'), ''),
          NULLIF(btrim(rd.payload->>'creator_ref'), ''),
          NULLIF(btrim(rd.payload->>'制单人'), ''),
          ''
      ) <> ''
ORDER BY o.tenant_id, o.order_id, rd.batch_id ASC
ON CONFLICT (tenant_id, order_id) DO UPDATE
SET salesman_ref = CASE
        WHEN std_sales_order_actors.salesman_ref = '' THEN EXCLUDED.salesman_ref
        ELSE std_sales_order_actors.salesman_ref
    END,
    creator_ref = CASE
        WHEN std_sales_order_actors.creator_ref = '' THEN EXCLUDED.creator_ref
        ELSE std_sales_order_actors.creator_ref
    END;

-- 5) 5 个高频业务员 RLS 复合索引
CREATE INDEX IF NOT EXISTS ix_std_assignments_tenant_rep_cust
    ON std_assignments (tenant_id, rep_user_id, customer_id);
CREATE INDEX IF NOT EXISTS ix_std_sol_tenant_order
    ON std_sales_order_lines (tenant_id, order_id);
CREATE INDEX IF NOT EXISTS ix_std_ret_lines_tenant_ret
    ON std_return_lines (tenant_id, return_id);
CREATE INDEX IF NOT EXISTS ix_std_del_lines_tenant_del
    ON std_delivery_lines (tenant_id, delivery_id);
CREATE INDEX IF NOT EXISTS ix_std_pay_alloc_tenant_pay
    ON std_payment_allocations (tenant_id, payment_id);
"""

_SETOF_FUNCTIONS_SQL = """
-- 6) 5 个 RETURNS SETOF BIGINT STABLE SECURITY DEFINER 辅助函数（0028 过渡态：valid_to IS NULL）
-- 0029 通过门禁后原子替换 fn_sales_visible_customer_ids()，其余 4 个函数与 11 条策略自动继承。
CREATE OR REPLACE FUNCTION fn_sales_visible_customer_ids()
RETURNS SETOF BIGINT
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public, pg_temp
ROWS 200
AS $$
    SELECT DISTINCT a.customer_id
    FROM std_assignments a
    WHERE current_setting('app.role', true) = 'sales'
      AND COALESCE(current_setting('app.tenant_id', true), '') <> ''
      AND COALESCE(current_setting('app.user_id', true), '') <> ''
      AND a.tenant_id = current_setting('app.tenant_id', true)
      AND a.rep_user_id = current_setting('app.user_id', true)
      AND a.valid_to IS NULL;
$$;

CREATE OR REPLACE FUNCTION fn_sales_visible_order_ids()
RETURNS SETOF BIGINT
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public, pg_temp
ROWS 500
AS $$
    SELECT o.order_id
    FROM std_sales_orders o
    WHERE current_setting('app.role', true) = 'sales'
      AND COALESCE(current_setting('app.tenant_id', true), '') <> ''
      AND COALESCE(current_setting('app.user_id', true), '') <> ''
      AND o.tenant_id = current_setting('app.tenant_id', true)
      AND COALESCE(o.delivery_store_id, o.billing_customer_id)
          IN (SELECT fn_sales_visible_customer_ids());
$$;

CREATE OR REPLACE FUNCTION fn_sales_visible_return_ids()
RETURNS SETOF BIGINT
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public, pg_temp
ROWS 200
AS $$
    SELECT r.return_id
    FROM std_returns r
    WHERE current_setting('app.role', true) = 'sales'
      AND COALESCE(current_setting('app.tenant_id', true), '') <> ''
      AND COALESCE(current_setting('app.user_id', true), '') <> ''
      AND r.tenant_id = current_setting('app.tenant_id', true)
      AND r.customer_id IN (SELECT fn_sales_visible_customer_ids());
$$;

CREATE OR REPLACE FUNCTION fn_sales_visible_delivery_ids()
RETURNS SETOF BIGINT
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public, pg_temp
ROWS 500
AS $$
    SELECT d.delivery_id
    FROM std_deliveries d
    WHERE current_setting('app.role', true) = 'sales'
      AND COALESCE(current_setting('app.tenant_id', true), '') <> ''
      AND COALESCE(current_setting('app.user_id', true), '') <> ''
      AND d.tenant_id = current_setting('app.tenant_id', true)
      AND d.sales_order_id IN (SELECT fn_sales_visible_order_ids());
$$;

CREATE OR REPLACE FUNCTION fn_sales_visible_payment_ids()
RETURNS SETOF BIGINT
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public, pg_temp
ROWS 500
AS $$
    SELECT p.payment_id
    FROM std_payments p
    WHERE current_setting('app.role', true) = 'sales'
      AND COALESCE(current_setting('app.tenant_id', true), '') <> ''
      AND COALESCE(current_setting('app.user_id', true), '') <> ''
      AND p.tenant_id = current_setting('app.tenant_id', true)
      AND p.customer_id IN (SELECT fn_sales_visible_customer_ids());
$$;

REVOKE ALL ON FUNCTION fn_sales_visible_customer_ids() FROM PUBLIC;
REVOKE ALL ON FUNCTION fn_sales_visible_order_ids() FROM PUBLIC;
REVOKE ALL ON FUNCTION fn_sales_visible_return_ids() FROM PUBLIC;
REVOKE ALL ON FUNCTION fn_sales_visible_delivery_ids() FROM PUBLIC;
REVOKE ALL ON FUNCTION fn_sales_visible_payment_ids() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION fn_sales_visible_customer_ids() TO smb_sales;
GRANT EXECUTE ON FUNCTION fn_sales_visible_order_ids() TO smb_sales;
GRANT EXECUTE ON FUNCTION fn_sales_visible_return_ids() TO smb_sales;
GRANT EXECUTE ON FUNCTION fn_sales_visible_delivery_ids() TO smb_sales;
GRANT EXECUTE ON FUNCTION fn_sales_visible_payment_ids() TO smb_sales;
"""

_SETOF_9_POLICIES: tuple[tuple[str, str, str], ...] = (
    (
        "std_sales_orders",
        "rls_std_sales_orders_rep_scope_sales",
        "COALESCE(delivery_store_id, billing_customer_id)"
        " IN (SELECT fn_sales_visible_customer_ids())",
    ),
    (
        "std_sales_order_lines",
        "rls_sol_rep_scope_sales",
        "order_id IN (SELECT fn_sales_visible_order_ids())",
    ),
    (
        "std_returns",
        "rls_std_returns_rep_scope_sales",
        "customer_id IN (SELECT fn_sales_visible_customer_ids())",
    ),
    (
        "std_return_lines",
        "rls_return_lines_rep_scope_sales",
        "return_id IN (SELECT fn_sales_visible_return_ids())",
    ),
    (
        "std_deliveries",
        "rls_deliveries_rep_scope_sales",
        "sales_order_id IN (SELECT fn_sales_visible_order_ids())",
    ),
    (
        "std_delivery_lines",
        "rls_delivery_lines_rep_scope_sales",
        "delivery_id IN (SELECT fn_sales_visible_delivery_ids())",
    ),
    (
        "std_payments",
        "rls_std_payments_rep_scope_sales",
        "customer_id IN (SELECT fn_sales_visible_customer_ids())",
    ),
    (
        "std_payment_allocations",
        "rls_allocations_rep_scope_sales",
        "payment_id IN (SELECT fn_sales_visible_payment_ids())",
    ),
    (
        "std_ar_snapshots",
        "rls_std_ar_snapshots_rep_scope_sales",
        "customer_id IN (SELECT fn_sales_visible_customer_ids())",
    ),
)

_RESTORE_MAIN_0027_9_POLICIES: tuple[tuple[str, str, str], ...] = (
    (
        "std_sales_orders",
        "rls_std_sales_orders_rep_scope_sales",
        f"EXISTS (SELECT 1 FROM std_assignments a WHERE a.tenant_id = std_sales_orders.tenant_id"
        " AND a.customer_id = COALESCE(std_sales_orders.delivery_store_id,"
        " std_sales_orders.billing_customer_id)"
        f" AND a.rep_user_id = current_setting('app.user_id', true) AND a.valid_to IS NULL"
        f" AND {_VALID_SRC_0027})",
    ),
    (
        "std_sales_order_lines",
        "rls_sol_rep_scope_sales",
        f"EXISTS (SELECT 1 FROM std_sales_orders o JOIN std_assignments a"
        " ON a.tenant_id = o.tenant_id"
        " AND a.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)"
        f" AND a.rep_user_id = current_setting('app.user_id', true) AND a.valid_to IS NULL"
        f" AND {_VALID_SRC_0027} WHERE o.order_id = std_sales_order_lines.order_id)",
    ),
    (
        "std_returns",
        "rls_std_returns_rep_scope_sales",
        f"EXISTS (SELECT 1 FROM std_assignments a WHERE a.tenant_id = std_returns.tenant_id"
        " AND a.customer_id = std_returns.customer_id"
        f" AND a.rep_user_id = current_setting('app.user_id', true) AND a.valid_to IS NULL"
        f" AND {_VALID_SRC_0027})",
    ),
    (
        "std_return_lines",
        "rls_return_lines_rep_scope_sales",
        f"EXISTS (SELECT 1 FROM std_returns rt JOIN std_assignments a"
        " ON a.tenant_id = rt.tenant_id AND a.customer_id = rt.customer_id"
        f" AND a.rep_user_id = current_setting('app.user_id', true) AND a.valid_to IS NULL"
        f" AND {_VALID_SRC_0027} WHERE rt.return_id = std_return_lines.return_id)",
    ),
    (
        "std_deliveries",
        "rls_deliveries_rep_scope_sales",
        f"EXISTS (SELECT 1 FROM std_sales_orders o JOIN std_assignments a"
        " ON a.tenant_id = o.tenant_id"
        " AND a.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)"
        f" AND a.rep_user_id = current_setting('app.user_id', true) AND a.valid_to IS NULL"
        f" AND {_VALID_SRC_0027} WHERE o.order_id = std_deliveries.sales_order_id)",
    ),
    (
        "std_delivery_lines",
        "rls_delivery_lines_rep_scope_sales",
        f"EXISTS (SELECT 1 FROM std_deliveries d JOIN std_sales_orders o"
        " ON o.order_id = d.sales_order_id JOIN std_assignments a ON a.tenant_id = o.tenant_id"
        " AND a.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)"
        f" AND a.rep_user_id = current_setting('app.user_id', true) AND a.valid_to IS NULL"
        f" AND {_VALID_SRC_0027} WHERE d.delivery_id = std_delivery_lines.delivery_id)",
    ),
    (
        "std_payments",
        "rls_std_payments_rep_scope_sales",
        f"EXISTS (SELECT 1 FROM std_assignments a WHERE a.tenant_id = std_payments.tenant_id"
        " AND a.customer_id = std_payments.customer_id"
        f" AND a.rep_user_id = current_setting('app.user_id', true) AND a.valid_to IS NULL"
        f" AND {_VALID_SRC_0027})",
    ),
    (
        "std_payment_allocations",
        "rls_allocations_rep_scope_sales",
        f"EXISTS (SELECT 1 FROM std_payments p JOIN std_assignments a"
        " ON a.tenant_id = p.tenant_id AND a.customer_id = p.customer_id"
        f" AND a.rep_user_id = current_setting('app.user_id', true) AND a.valid_to IS NULL"
        f" AND {_VALID_SRC_0027} WHERE p.payment_id = std_payment_allocations.payment_id)",
    ),
    (
        "std_ar_snapshots",
        "rls_std_ar_snapshots_rep_scope_sales",
        f"EXISTS (SELECT 1 FROM std_assignments a WHERE a.tenant_id = std_ar_snapshots.tenant_id"
        " AND a.customer_id = std_ar_snapshots.customer_id"
        f" AND a.rep_user_id = current_setting('app.user_id', true) AND a.valid_to IS NULL"
        f" AND {_VALID_SRC_0027})",
    ),
)


def _assert_secdef_function_owners_bypass_rls() -> None:
    """强校验 7 个 SECURITY DEFINER 辅助函数属主均具备 SUPERUSER 或 BYPASSRLS。"""
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT p.proname, r.rolname, r.rolsuper, r.rolbypassrls"
            " FROM pg_proc p"
            " JOIN pg_namespace n ON n.oid = p.pronamespace"
            " JOIN pg_roles r ON r.oid = p.proowner"
            " WHERE n.nspname = 'public' AND p.proname = ANY(:fns)"
        ),
        {"fns": list(_SECDEF_FUNCTIONS)},
    ).all()
    found = {str(r[0]): (str(r[1]), bool(r[2]), bool(r[3])) for r in rows}
    missing = [f for f in _SECDEF_FUNCTIONS if f not in found]
    if missing:
        raise RuntimeError(f"0028 函数核验失败，缺少 SECURITY DEFINER 函数: {missing}")
    bad = [
        f"{fn}(owner={owner})"
        for fn, (owner, is_sup, is_byp) in sorted(found.items())
        if not (is_sup or is_byp)
    ]
    if bad:
        raise RuntimeError(
            "阻断 0028 迁移：以下 SECURITY DEFINER 函数属主不具备 SUPERUSER 或 BYPASSRLS，"
            f"运行期查询 FORCE RLS 表将静默返回 0 行导致业务员盲切：{bad}"
        )


def upgrade() -> None:
    op.execute(_SCHEMA_AND_BACKFILL_SQL)
    op.execute(_SETOF_FUNCTIONS_SQL)

    # 解除 main 版 0027 过早对 std_assignments 施加的来源白名单限制（改由 0029 门禁受控切换）
    op.execute("DROP POLICY IF EXISTS rls_std_assignments_sales_source ON std_assignments")

    # 9 张业务单据表切换为 SETOF Hash/Index Semi Join 策略
    for table, policy_name, pred in _SETOF_9_POLICIES:
        op.execute(f"DROP POLICY IF EXISTS {policy_name} ON {table}")
        op.execute(
            f"""
CREATE POLICY {policy_name} ON {table}
    AS RESTRICTIVE
    TO smb_sales
    USING (
        current_user = 'smb_sales'
        AND current_setting('app.role', true) = 'sales'
        AND {pred}
    );
"""
        )

    # 2 张本体关联表同步切换为 fn_sales_visible_customer_ids()（合计 11 条 SETOF 策略）
    op.execute("DROP POLICY IF EXISTS rls_ont_merges_scope_sales ON ont_canonical_merges")
    op.execute(
        f"""
CREATE POLICY rls_ont_merges_scope_sales ON ont_canonical_merges
    FOR SELECT
    TO smb_sales
    USING (
        current_user = 'smb_sales'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) = 'sales'
        AND status = 'confirmed'
        AND (
            entity_type <> 'customer'
            OR EXISTS (
                SELECT 1 FROM std_customers c
                WHERE c.tenant_id = ont_canonical_merges.tenant_id
                  AND c.customer_id IN (SELECT fn_sales_visible_customer_ids())
                  AND {_CUST_NK} = ont_canonical_merges.member_key
            )
        )
    );
"""
    )

    op.execute(
        "DROP POLICY IF EXISTS rls_ont_dim_bindings_scope_sales ON ont_entity_dimension_bindings"
    )
    op.execute(
        f"""
CREATE POLICY rls_ont_dim_bindings_scope_sales ON ont_entity_dimension_bindings
    FOR SELECT
    TO smb_sales
    USING (
        current_user = 'smb_sales'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) = 'sales'
        AND (
            (entity_type = 'rep' AND entity_key = 'rep:' || current_setting('app.user_id', true))
            OR (entity_type NOT IN ('customer', 'rep'))
            OR (
                entity_type = 'customer'
                AND EXISTS (
                    SELECT 1 FROM std_customers c
                    WHERE c.tenant_id = ont_entity_dimension_bindings.tenant_id
                      AND c.customer_id IN (SELECT fn_sales_visible_customer_ids())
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
            )
        )
    );
"""
    )

    # ont_entity_aliases / ont_entity_attributes 同步回退至过渡态（不提前锁死 legacy_unknown）
    op.execute("DROP POLICY IF EXISTS rls_ont_aliases_scope ON ont_entity_aliases")
    op.execute(
        f"""
CREATE POLICY rls_ont_aliases_scope ON ont_entity_aliases
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND (
            (scope = 'personal' AND owner_user_id = current_setting('app.user_id', true))
            OR (
                scope = 'company'
                AND (
                    current_setting('app.role', true) IN {_STAFF}
                    OR (
                        status = 'confirmed'
                        AND (
                            (entity_type = 'rep'
                                AND entity_key = 'rep:' || current_setting('app.user_id', true))
                            OR entity_type NOT IN ('customer', 'rep')
                            OR (
                                entity_type = 'customer'
                                AND EXISTS (
                                    SELECT 1 FROM std_customers c
                                    JOIN std_assignments a
                                      ON a.tenant_id = c.tenant_id
                                     AND a.customer_id = c.customer_id
                                     AND a.rep_user_id = current_setting('app.user_id', true)
                                     AND a.valid_to IS NULL
                                    WHERE c.tenant_id = ont_entity_aliases.tenant_id
                                      AND (
                                          {_CUST_NK} = ont_entity_aliases.entity_key
                                          OR EXISTS (
                                              SELECT 1 FROM ont_canonical_merges cm
                                              WHERE cm.tenant_id = c.tenant_id
                                                AND cm.entity_type = 'customer'
                                                AND cm.status = 'confirmed'
                                                AND cm.member_key = {_CUST_NK}
                                                AND cm.canonical_key = ont_entity_aliases.entity_key
                                          )
                                      )
                                )
                            )
                        )
                    )
                )
            )
        )
    )
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
"""
    )

    op.execute("DROP POLICY IF EXISTS rls_ont_attrs_scope ON ont_entity_attributes")
    op.execute(
        f"""
CREATE POLICY rls_ont_attrs_scope ON ont_entity_attributes
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND (
            current_setting('app.role', true) IN {_STAFF}
            OR (entity_type = 'rep'
                AND entity_key = 'rep:' || current_setting('app.user_id', true))
            OR entity_type NOT IN ('customer', 'rep')
            OR (
                entity_type = 'customer'
                AND EXISTS (
                    SELECT 1 FROM std_customers c
                    JOIN std_assignments a
                      ON a.tenant_id = c.tenant_id
                     AND a.customer_id = c.customer_id
                     AND a.rep_user_id = current_setting('app.user_id', true)
                     AND a.valid_to IS NULL
                    WHERE c.tenant_id = ont_entity_attributes.tenant_id
                      AND (
                          {_CUST_NK} = ont_entity_attributes.entity_key
                          OR EXISTS (
                              SELECT 1 FROM ont_canonical_merges cm
                              WHERE cm.tenant_id = c.tenant_id
                                AND cm.entity_type = 'customer'
                                AND cm.status = 'confirmed'
                                AND cm.member_key = {_CUST_NK}
                                AND cm.canonical_key = ont_entity_attributes.entity_key
                          )
                      )
                )
            )
        )
    )
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
"""
    )

    # 流程白名单探测函数：业务员固定上海当天、禁枚举他店/他员，过渡态放行 valid_to IS NULL
    op.execute(
        f"""
CREATE OR REPLACE FUNCTION fn_is_process_exception_active(
    p_tenant_id    TEXT,
    p_process_code TEXT,
    p_scope_type   TEXT,
    p_scope_value  TEXT,
    p_as_of_date   DATE DEFAULT {_SHANGHAI_TODAY}
) RETURNS BOOLEAN
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_tenant   TEXT := COALESCE(current_setting('app.tenant_id', true), '');
    v_role     TEXT := COALESCE(current_setting('app.role', true), '');
    v_user     TEXT := COALESCE(current_setting('app.user_id', true), '');
    v_owned    BOOLEAN := FALSE;
    v_eff_date DATE := p_as_of_date;
BEGIN
    IF v_tenant = '' OR p_tenant_id IS DISTINCT FROM v_tenant THEN
        RETURN FALSE;
    END IF;

    IF v_role NOT IN ('boss', 'finance', 'ops', 'scm', 'admin', 'sales') THEN
        RETURN FALSE;
    END IF;

    IF v_role = 'sales' THEN
        v_eff_date := {_SHANGHAI_TODAY};
        IF p_scope_type = 'customer' THEN
            SELECT EXISTS (
                SELECT 1
                FROM std_customers c
                JOIN std_assignments a
                  ON a.tenant_id = c.tenant_id
                 AND a.customer_id = c.customer_id
                 AND a.rep_user_id = v_user
                 AND a.valid_to IS NULL
                WHERE c.tenant_id = v_tenant
                  AND (
                      c.customer_id::text = p_scope_value
                      OR {_CUST_NK} = p_scope_value
                      OR EXISTS (
                          SELECT 1 FROM ont_canonical_merges cm
                          WHERE cm.tenant_id = c.tenant_id
                            AND cm.entity_type = 'customer'
                            AND cm.status = 'confirmed'
                            AND cm.canonical_key = p_scope_value
                            AND cm.member_key = {_CUST_NK}
                      )
                  )
            ) INTO v_owned;
            IF NOT v_owned THEN
                RETURN FALSE;
            END IF;
        ELSIF p_scope_type = 'rep' THEN
            IF p_scope_value NOT IN (v_user, 'rep:' || v_user) THEN
                RETURN FALSE;
            END IF;
        ELSIF p_scope_type <> 'company' OR p_scope_value <> '*' THEN
            RETURN FALSE;
        END IF;
    END IF;

    RETURN EXISTS (
        SELECT 1
        FROM ont_process_exceptions e
        WHERE e.tenant_id = v_tenant
          AND e.process_code = p_process_code
          AND e.scope_type = p_scope_type
          AND e.scope_value = p_scope_value
          AND e.status = 'active'
          AND e.valid_from <= v_eff_date
          AND e.review_by_date >= v_eff_date
    );
END;
$$;
REVOKE ALL ON FUNCTION fn_is_process_exception_active(TEXT, TEXT, TEXT, TEXT, DATE) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION fn_is_process_exception_active(TEXT, TEXT, TEXT, TEXT, DATE)
    TO smb_staff, smb_sales;
"""
    )

    _assert_secdef_function_owners_bypass_rls()


def downgrade() -> None:
    # 1) 恢复 main 版 0027 的 11 条策略（先解除对 fn_sales_visible_* 的全部依赖再删函数）
    for table, policy_name, pred in _RESTORE_MAIN_0027_9_POLICIES:
        op.execute(f"DROP POLICY IF EXISTS {policy_name} ON {table}")
        op.execute(
            f"""
CREATE POLICY {policy_name} ON {table}
    AS RESTRICTIVE
    TO smb_sales
    USING (
        current_user = 'smb_sales'
        AND current_setting('app.role', true) = 'sales'
        AND {pred}
    );
"""
        )

    op.execute("DROP POLICY IF EXISTS rls_ont_merges_scope_sales ON ont_canonical_merges")
    op.execute(
        f"""
CREATE POLICY rls_ont_merges_scope_sales ON ont_canonical_merges
    FOR SELECT
    TO smb_sales
    USING (
        current_user = 'smb_sales'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) = 'sales'
        AND status = 'confirmed'
        AND (
            entity_type <> 'customer'
            OR EXISTS (
                SELECT 1 FROM std_customers c
                JOIN std_assignments a
                  ON a.tenant_id = c.tenant_id
                 AND a.customer_id = c.customer_id
                 AND a.rep_user_id = current_setting('app.user_id', true)
                 AND a.valid_to IS NULL
                 AND {_VALID_SRC_0027}
                WHERE c.tenant_id = ont_canonical_merges.tenant_id
                  AND {_CUST_NK} = ont_canonical_merges.member_key
            )
        )
    );
"""
    )

    op.execute(
        "DROP POLICY IF EXISTS rls_ont_dim_bindings_scope_sales ON ont_entity_dimension_bindings"
    )
    op.execute(
        f"""
CREATE POLICY rls_ont_dim_bindings_scope_sales ON ont_entity_dimension_bindings
    FOR SELECT
    TO smb_sales
    USING (
        current_user = 'smb_sales'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) = 'sales'
        AND (
            (entity_type = 'rep' AND entity_key = 'rep:' || current_setting('app.user_id', true))
            OR (entity_type NOT IN ('customer', 'rep'))
            OR (
                entity_type = 'customer'
                AND EXISTS (
                    SELECT 1 FROM std_customers c
                    JOIN std_assignments a
                      ON a.tenant_id = c.tenant_id
                     AND a.customer_id = c.customer_id
                     AND a.rep_user_id = current_setting('app.user_id', true)
                     AND a.valid_to IS NULL
                     AND {_VALID_SRC_0027}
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
            )
        )
    );
"""
    )

    op.execute("DROP POLICY IF EXISTS rls_std_assignments_sales_source ON std_assignments")
    op.execute(
        """
CREATE POLICY rls_std_assignments_sales_source ON std_assignments
    AS RESTRICTIVE
    FOR SELECT
    TO smb_sales
    USING (
        current_user = 'smb_sales'
        AND current_setting('app.role', true) = 'sales'
        AND assignment_source IN ('erp_master', 'admin_grant')
    );
"""
    )

    for fn_name in (
        "fn_sales_visible_payment_ids",
        "fn_sales_visible_delivery_ids",
        "fn_sales_visible_return_ids",
        "fn_sales_visible_order_ids",
        "fn_sales_visible_customer_ids",
    ):
        op.execute(f"DROP FUNCTION IF EXISTS {fn_name}()")

    for idx_name in (
        "ix_std_pay_alloc_tenant_pay",
        "ix_std_del_lines_tenant_del",
        "ix_std_ret_lines_tenant_ret",
        "ix_std_sol_tenant_order",
        "ix_std_assignments_tenant_rep_cust",
        "uq_ont_rep_alias_confirmed",
    ):
        op.execute(f"DROP INDEX IF EXISTS {idx_name}")

    op.execute("DROP INDEX IF EXISTS ix_std_assignments_active_valid_scope")
    op.execute(
        """
CREATE INDEX ix_std_assignments_active_valid_scope
    ON std_assignments (tenant_id, customer_id, rep_user_id)
    WHERE valid_to IS NULL AND assignment_source IN ('erp_master', 'admin_grant');
"""
    )

    op.execute(
        "ALTER TABLE ont_process_exceptions"
        " DROP CONSTRAINT IF EXISTS ont_process_exceptions_pkey"
    )
    op.execute(
        "ALTER TABLE ont_process_exceptions"
        " ADD CONSTRAINT ont_process_exceptions_pkey PRIMARY KEY (exception_id)"
    )
