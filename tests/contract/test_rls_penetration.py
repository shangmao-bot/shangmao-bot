"""5 角色 RLS 渗透测试（WO-03 放行门禁）。

场景：一个租户、两条线路（A 线客户 / B 线客户）、一张成本敏感商品表。
- boss / finance / ops / scm / admin：可见全部行与全部列；
- sales（A 线业务员）：只见归属客户单据，看不见 B 线，看不见成本列；
- 跨租户：同角色也穿不透租户边界；
- 无身份上下文：一行都看不到（fail-closed）。
"""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

pytestmark = pytest.mark.contract


def _seed_two_lines(session, tenant: str) -> dict[str, int]:
    """造数：两客户（A/B 线）、一商品、两张订单、A 线归属给业务员 rep-a。"""
    session.execute(
        text("INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
             " VALUES (:t, now(), 'seed', :h)"),
        {"t": tenant, "h": f"seed-{tenant}"},
    )
    batch = session.scalar(text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t"),
                           {"t": tenant})
    for name in ("A线便利店", "B线超市"):
        session.execute(
            text("INSERT INTO std_customers (tenant_id, name, customer_role)"
                 " VALUES (:t, :n, 'terminal')"),
            {"t": tenant, "n": name},
        )
    custs = dict(
        session.execute(
            text("SELECT name, customer_id FROM std_customers WHERE tenant_id = :t"),
            {"t": tenant},
        ).all()
    )
    session.execute(
        text("INSERT INTO std_products (tenant_id, sku, name, base_category, unit_cost_cents)"
             " VALUES (:t, 'P1', '测试商品', '乳品', 500)"),
        {"t": tenant},
    )
    pid = session.scalar(text("SELECT product_id FROM std_products WHERE tenant_id = :t"),
                         {"t": tenant})
    for name in ("A线便利店", "B线超市"):
        session.execute(
            text("""INSERT INTO std_sales_orders
                    (tenant_id, doc_no, business_date, posted_at, billing_customer_id, batch_id)
                    VALUES (:t, :dn, '2026-11-01', now(), :c, :b)"""),
            {"t": tenant, "dn": f"SO-{name}", "c": custs[name], "b": batch},
        )
    session.execute(
        text("""INSERT INTO std_sales_order_lines
                (tenant_id, order_id, product_id, trade_unit, trade_qty,
                 trade_unit_price_cents, base_unit, base_qty, unit_cost_cents)
                SELECT :t, order_id, :p, '箱', 1, 1000, '瓶', 12, 500
                FROM std_sales_orders WHERE tenant_id = :t"""),
        {"t": tenant, "p": pid},
    )
    session.execute(
        text('WITH _ins AS (INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name,'
             " batch_hash) SELECT CAST(:t AS text), now(), 'test-fixture', 'test-assign-' || "
             'CAST(:t AS text) WHERE NOT EXISTS (SELECT 1 FROM sync_batches WHERE tenant_id = '
             'CAST(:t AS text)) ON CONFLICT (tenant_id, batch_hash) DO NOTHING RETURNING '
             'batch_id), _b AS (SELECT batch_id FROM _ins UNION ALL SELECT batch_id FROM '
             'sync_batches WHERE tenant_id = CAST(:t AS text)) INSERT INTO std_assignments '
             '(tenant_id, customer_id, rep_user_id, valid_from, assignment_source, '
             "import_batch_id)\n                VALUES (:t, :c, 'rep-a', '2026-01-01', "
             "'erp_master', (SELECT batch_id FROM _b LIMIT 1))"),
        {"t": tenant, "c": custs["A线便利店"]},
    )
    return {"batch": batch, **custs}


@pytest.fixture()
def seeded_tenant(seed):
    with seed.session() as s:
        ids = _seed_two_lines(s, seed.tenant_id)
        s.commit()
    return seed.tenant_id, ids


class TestStaffFullVisibility:
    @pytest.mark.parametrize("role", ["boss", "finance", "ops", "scm", "admin"])
    def test_staff_sees_all_rows_and_columns(self, as_role, seeded_tenant, role):
        tenant, _ = seeded_tenant
        with as_role(tenant, f"{role}-1", role) as s:
            rows = s.execute(
                text("SELECT doc_no FROM std_sales_orders ORDER BY doc_no")
            ).all()
            assert [r[0] for r in rows] == ["SO-A线便利店", "SO-B线超市"]
            cost = s.execute(
                text("SELECT unit_cost_cents FROM std_sales_order_lines LIMIT 1")
            ).scalar()
            assert cost == 500


class TestSalesScopeRestriction:
    def test_sales_sees_only_assigned_customers(self, as_role, seeded_tenant):
        tenant, _ = seeded_tenant
        with as_role(tenant, "rep-a", "sales") as s:
            rows = s.execute(text("SELECT doc_no FROM std_sales_orders")).all()
            assert [r[0] for r in rows] == ["SO-A线便利店"]

    def test_sales_lines_follow_parent_scope(self, as_role, seeded_tenant):
        tenant, _ = seeded_tenant
        with as_role(tenant, "rep-a", "sales") as s:
            cnt = s.execute(text("SELECT count(*) FROM std_sales_order_lines")).scalar()
            assert cnt == 1

    def test_sales_cannot_read_cost_column_on_lines(self, as_role, seeded_tenant):
        tenant, _ = seeded_tenant
        with as_role(tenant, "rep-a", "sales") as s, pytest.raises(ProgrammingError):
            s.execute(text("SELECT unit_cost_cents FROM std_sales_order_lines")).all()

    def test_sales_cannot_read_cost_column_on_products(self, as_role, seeded_tenant):
        tenant, _ = seeded_tenant
        with as_role(tenant, "rep-a", "sales") as s, pytest.raises(ProgrammingError):
            s.execute(text("SELECT unit_cost_cents FROM std_products")).all()

    def test_sales_can_read_price_columns(self, as_role, seeded_tenant):
        tenant, _ = seeded_tenant
        with as_role(tenant, "rep-a", "sales") as s:
            price = s.execute(
                text("SELECT trade_unit_price_cents FROM std_sales_order_lines")
            ).scalar()
            assert price == 1000

    def test_unassigned_sales_sees_nothing(self, as_role, seeded_tenant):
        tenant, _ = seeded_tenant
        with as_role(tenant, "rep-nobody", "sales") as s:
            cnt = s.execute(text("SELECT count(*) FROM std_sales_orders")).scalar()
            assert cnt == 0


class TestTenantIsolation:
    def test_same_role_cannot_cross_tenant(self, as_role, seeded_tenant, seed):
        tenant, _ = seeded_tenant
        other_tenant = f"{tenant}-other"
        with as_role(other_tenant, "boss-9", "boss") as s:
            cnt = s.execute(text("SELECT count(*) FROM std_sales_orders")).scalar()
            assert cnt == 0

    def test_sales_cannot_cross_tenant(self, as_role, seeded_tenant):
        tenant, _ = seeded_tenant
        with as_role(f"{tenant}-x", "rep-a", "sales") as s:
            cnt = s.execute(text("SELECT count(*) FROM std_sales_orders")).scalar()
            assert cnt == 0
