"""0029 业务员归属来源白名单 RLS 切换门禁（零盲切 + 非超管硬拦截 + 属主校验 + 上海业务日锁定）。

1. 强校验当前迁移执行账号具备 SUPERUSER 或 BYPASSRLS 权限，并执行 `SET LOCAL row_security = off`，
   彻底杜绝托管 PG 非超管账号因 FORCE RLS 查出 0 行而静默放行盲切（fail-loud，绝不 fail-open）；
2. 按上海业务日 `(CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Shanghai')::date` 统计在效 `legacy_unknown`
   （同时披露 `valid_to IS NULL AND valid_from > 上海当天` 的未来生效存量归属数）；
   若在效 `legacy_unknown > 0` 且未显式声明 `SMB_ALLOW_LEGACY_BLIND_CUTOVER=1`，立即阻断 0029；
   配合 `migrations/env.py` 的 `transaction_per_migration=True`，库安全停留在 0028 过渡态，
   重导门店主档自愈为 `erp_master` 后再运行 `smb db upgrade` 即可完成 0029 切换；
3. 通过门禁后原子替换 `fn_sales_visible_customer_ids()`（其余 4 个 SETOF 函数与 11 条 `smb_sales`
   策略零递归自动继承白名单 + 上海生效区间），同步收紧 `std_assignments`、`ont_entity_aliases`、
   `ont_entity_attributes` 与 `fn_is_process_exception_active`，并断言 7 个属主具备 BYPASSRLS。
"""

from __future__ import annotations

import os

import sqlalchemy as sa
from alembic import op

revision = "0029_sales_rls_source_cutover"
down_revision = "0028_ontology_rls_perf_bridge"
branch_labels = None
depends_on = None

_STAFF = "('boss','finance','ops','scm','admin')"
_SHANGHAI_TODAY = "(CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Shanghai')::date"

_CUST_NK = (
    "(CASE WHEN c.key_quality = 'external_code' "
    "AND c.external_code IS NOT NULL AND c.external_code <> '' "
    "THEN 'cust:' || c.source_system || ':' || c.external_code "
    "ELSE 'cust:' || c.source_system || ':name:' || c.name END)"
)

_ACTIVE_VALID_SRC = (
    "a.assignment_source IN ('erp_master', 'admin_grant')"
    f" AND a.valid_from <= {_SHANGHAI_TODAY}"
    f" AND (a.valid_to IS NULL OR a.valid_to >= {_SHANGHAI_TODAY})"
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


def _assert_secdef_function_owners_bypass_rls() -> None:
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
        raise RuntimeError(f"0029 函数核验失败，缺少 SECURITY DEFINER 函数: {missing}")
    bad = [
        f"{fn}(owner={owner})"
        for fn, (owner, is_sup, is_byp) in sorted(found.items())
        if not (is_sup or is_byp)
    ]
    if bad:
        raise RuntimeError(
            "阻断 0029 迁移：以下 SECURITY DEFINER 函数属主不具备 SUPERUSER 或 BYPASSRLS，"
            f"运行期查询 FORCE RLS 表将静默返回 0 行导致业务员盲切：{bad}"
        )


def _apply_cutover_state(*, tight: bool) -> None:
    cond = _ACTIVE_VALID_SRC if tight else "a.valid_to IS NULL"

    # 1) 原子替换 11 条策略共用的 SETOF 根函数（其余 4 个 SETOF 函数与 11 条策略自动继承）
    op.execute(
        f"""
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
      AND {cond};
$$;
REVOKE ALL ON FUNCTION fn_sales_visible_customer_ids() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION fn_sales_visible_customer_ids() TO smb_sales;
"""
    )

    # 2) std_assignments 业务员白名单策略（钉死上海业务日）
    op.execute("DROP POLICY IF EXISTS rls_std_assignments_sales_source ON std_assignments")
    if tight:
        op.execute(
            f"""
CREATE POLICY rls_std_assignments_sales_source ON std_assignments
    AS RESTRICTIVE
    FOR SELECT
    TO smb_sales
    USING (
        current_user = 'smb_sales'
        AND current_setting('app.role', true) = 'sales'
        AND assignment_source IN ('erp_master', 'admin_grant')
        AND valid_from <= {_SHANGHAI_TODAY}
        AND (valid_to IS NULL OR valid_to >= {_SHANGHAI_TODAY})
    );
"""
        )

    # 3) ont_entity_aliases / ont_entity_attributes 同步切换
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
                                     AND {cond}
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
                     AND {cond}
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

    # 4) 流程白名单布尔函数同步钉死上海业务日与归属白名单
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
                 AND {cond}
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


def upgrade() -> None:
    bind = op.get_bind()
    role_row = bind.execute(
        sa.text(
            "SELECT current_user, rolsuper, rolbypassrls"
            " FROM pg_roles WHERE rolname = current_user"
        )
    ).one()
    if not (bool(role_row[1]) or bool(role_row[2])):
        raise RuntimeError(
            f"阻断 0029 迁移：当前数据库账号 {role_row[0]!r} 不具备 SUPERUSER 或 BYPASSRLS 权限，"
            "在 FORCE ROW LEVEL SECURITY 表 std_assignments 上无法准确统计在效 legacy_unknown。"
            "请使用具备 BYPASSRLS 的迁移账号执行 `smb db upgrade`。"
        )
    bind.execute(sa.text("SET LOCAL row_security = off"))

    counts = bind.execute(
        sa.text(
            "SELECT"
            "  COUNT(*) FILTER ("
            "    WHERE assignment_source = 'legacy_unknown'"
            f"     AND valid_from <= {_SHANGHAI_TODAY}"
            f"     AND (valid_to IS NULL OR valid_to >= {_SHANGHAI_TODAY})"
            "  ) AS active_legacy,"
            "  COUNT(*) FILTER ("
            "    WHERE assignment_source = 'legacy_unknown'"
            f"     AND valid_to IS NULL AND valid_from > {_SHANGHAI_TODAY}"
            "  ) AS future_legacy"
            " FROM std_assignments"
        )
    ).one()
    active_legacy = int(counts[0] or 0)
    future_legacy = int(counts[1] or 0)
    if active_legacy > 0 and os.environ.get("SMB_ALLOW_LEGACY_BLIND_CUTOVER") != "1":
        future_note = (
            f"（另含 {future_legacy} 条未来生效的 legacy_unknown）" if future_legacy else ""
        )
        raise RuntimeError(
            f"阻断 0029 业务员 RLS 白名单切换：当前库中仍有 {active_legacy} 条在效 "
            f"`legacy_unknown` 归属记录{future_note}。数据库已安全提交并停留在 "
            "`0028_ontology_rls_perf_bridge` 高性能过渡态（存量业务员视野不受影响）。"
            "请先重新导入带门店主档的 ERP 数据包（系统将自动原地升级为 `erp_master`）"
            "或运行 `smb ontology preview-assignment-backfill --tenant <TENANT>` 逐员核对后，"
            "再重新执行 `smb db upgrade` 完成 0029 切换；"
            "如确认进入离线演练强切，请显式设置环境变量 SMB_ALLOW_LEGACY_BLIND_CUTOVER=1。"
        )
    _apply_cutover_state(tight=True)
    _assert_secdef_function_owners_bypass_rls()


def downgrade() -> None:
    _apply_cutover_state(tight=False)
