"""WO-58 0042 实库结构、FORCE RLS、入库幂等与五连体检契约测试。"""

from __future__ import annotations

from copy import deepcopy
from datetime import date

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.orm import Session

from shangmao.auth.viewer import contains_sensitive_keys
from shangmao.distill.health_gate import run_distill_health_gate
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from tests.fixture_helpers import ensure_test_batch, seed_erp_assignment

pytestmark = pytest.mark.contract

_NEW_TABLES = (
    "distill_area_context_configs",
    "distill_visit_card_feedbacks",
    "distill_rain_shock_events",
)


def _package(tenant_id: str, *, with_cost: bool = True) -> StandardPackage:
    line: dict[str, object] = {
        "doc_no": "SO-1",
        "line_no": "1",
        "sku": "SKU-1",
        "trade_unit": "箱",
        "trade_qty": "2",
        "trade_unit_price": "10.00",
        "base_unit": "箱",
        "base_qty": "2",
        "is_promo_line": True,
    }
    if with_cost:
        line.update(unit_cost="8.00", cost_amount="16.00")
    return StandardPackage(
        tenant_id=tenant_id,
        batch_hash=f"wo58-{tenant_id}-{with_cost}",
        data_cutoff_at="2026-12-31T00:00:00+00:00",
        exporter_name="wo58-contract",
        source_system="neutral_erp",
        tables={
            "customers": [
                {
                    "external_code": "C-1",
                    "name": "古城烟酒铺",
                    "customer_role": "terminal",
                    "erp_category_raw": "烟酒店",
                },
                {
                    "external_code": "C-2",
                    "name": "城东批发商",
                    "customer_role": "sub_distributor",
                    "erp_category_raw": "二批商",
                },
                {
                    "external_code": "C-3",
                    "name": "环海连锁总部",
                    "customer_role": "chain_hq",
                    "erp_category_raw": "连锁统采",
                },
            ],
            "assignments": [
                {
                    "customer_name": "古城烟酒铺",
                    "rep_user_id": "rep-1",
                    "valid_from": "2026-01-01",
                    "assignment_source": "erp_master",
                }
            ],
            "products": [{"sku": "SKU-1", "name": "合成饮品", "base_category": "饮品"}],
            "sales_orders": [
                {
                    "doc_no": "SO-1",
                    "business_date": "2026-12-10",
                    "posted_at": "2026-12-10T10:00:00+08:00",
                    "customer_name": "古城烟酒铺",
                    "order_status": "confirmed",
                    "salesman_ref": "rep-1",
                }
            ],
            "sales_order_lines": [line],
            "returns": [
                {
                    "doc_no": f"RET-{kind}",
                    "business_date": "2026-12-11",
                    "posted_at": "2026-12-11T10:00:00+08:00",
                    "customer_name": "古城烟酒铺",
                    "return_status": "confirmed",
                    "header_return_amount": "1.00",
                    "return_kind": kind,
                }
                for kind in ("goods_return", "rebate_discount", "price_adjust")
            ],
        },
    )


def test_0042_schema_privileges_and_force_rls(admin_engine) -> None:
    with Session(admin_engine) as session:
        columns = {
            (row[0], row[1]): (row[2], row[3])
            for row in session.execute(
                text(
                    "SELECT table_name, column_name, is_nullable, column_default"
                    " FROM information_schema.columns"
                    " WHERE table_schema = 'public'"
                    "   AND (table_name IN"
                    "        ('std_customers', 'std_sales_order_lines', 'std_returns')"
                    "        OR table_name = ANY(:tables))"
                ),
                {"tables": list(_NEW_TABLES)},
            )
        }
        assert columns[("std_customers", "erp_category_raw")][0] == "YES"
        assert columns[("std_sales_order_lines", "is_promo_line")] == ("NO", "false")
        assert columns[("std_returns", "return_kind")][0] == "NO"
        assert session.scalar(
            text(
                "SELECT has_column_privilege("
                "'smb_sales', 'public.std_sales_order_lines', 'is_promo_line', 'SELECT')"
            )
        ) is True
        for table in _NEW_TABLES:
            rls = session.execute(
                text(
                    "SELECT relrowsecurity, relforcerowsecurity FROM pg_class"
                    " WHERE oid = CAST(:table_name AS regclass)"
                ),
                {"table_name": f"public.{table}"},
            ).one()
            assert rls == (True, True)
            assert session.scalar(
                text("SELECT has_table_privilege('smb_staff', :table_name, 'SELECT')"),
                {"table_name": f"public.{table}"},
            )
            assert session.scalar(
                text("SELECT has_table_privilege('smb_sales', :table_name, 'SELECT')"),
                {"table_name": f"public.{table}"},
            )
        assert session.scalar(
            text(
                "SELECT has_table_privilege("
                "'smb_sales', 'public.distill_visit_card_feedbacks', 'INSERT')"
            )
        )
        assert not session.scalar(
            text(
                "SELECT has_table_privilege("
                "'smb_sales', 'public.distill_visit_card_feedbacks', 'DELETE')"
            )
        )
        for sequence in (
            "distill_area_context_configs_config_id_seq",
            "distill_visit_card_feedbacks_feedback_id_seq",
            "distill_rain_shock_events_event_id_seq",
        ):
            assert session.scalar(
                text("SELECT has_sequence_privilege('smb_sales', :seq, 'USAGE')"),
                {"seq": f"public.{sequence}"},
            )


def test_feedback_sales_rls_requires_own_valid_assignment(admin_engine, as_role, seed) -> None:
    tenant = seed.tenant_id
    other_tenant = f"{tenant}-other"
    with Session(admin_engine) as session, session.begin():
        ensure_test_batch(session, tenant)
        first = session.execute(
            text(
                "INSERT INTO std_customers"
                " (tenant_id, source_system, external_code, name, customer_role)"
                " VALUES (:t, 'neutral_erp', 'C-1', '古城烟酒铺', 'terminal')"
                " RETURNING customer_id"
            ),
            {"t": tenant},
        ).scalar_one()
        second = session.execute(
            text(
                "INSERT INTO std_customers"
                " (tenant_id, source_system, external_code, name, customer_role)"
                " VALUES (:t, 'neutral_erp', 'C-2', '环海餐馆', 'terminal')"
                " RETURNING customer_id"
            ),
            {"t": tenant},
        ).scalar_one()
        seed_erp_assignment(session, tenant, int(first), "rep-1", "2026-01-01")

    def _insert(session: Session, customer_id: int, rep_user_id: str = "rep-1") -> None:
        session.execute(
            text(
                "INSERT INTO distill_visit_card_feedbacks"
                " (tenant_id, customer_id, card_kind, rep_user_id, feedback_code,"
                "  business_date, expires_at)"
                " VALUES (:t, :c, 'peer_gap', :r, 'stock_plenty',"
                "         DATE '2026-12-10', TIMESTAMPTZ '2027-01-01 00:00:00+00')"
            ),
            {"t": tenant, "c": customer_id, "r": rep_user_id},
        )

    with as_role(tenant, "rep-1", "sales") as sales:
        _insert(sales, int(first))
        assert sales.scalar(text("SELECT COUNT(*) FROM distill_visit_card_feedbacks")) == 1

    with as_role(tenant, "rep-1", "sales") as sales:
        with pytest.raises((IntegrityError, ProgrammingError)):
            _insert(sales, int(second))
        sales.rollback()

    with as_role(tenant, "rep-2", "sales") as sales:
        with pytest.raises((IntegrityError, ProgrammingError)):
            _insert(sales, int(first), "rep-2")
        sales.rollback()
    with as_role(tenant, "rep-2", "sales") as sales:
        assert sales.scalar(text("SELECT COUNT(*) FROM distill_visit_card_feedbacks")) == 0

    with as_role(other_tenant, "rep-1", "sales") as sales:
        assert sales.scalar(text("SELECT COUNT(*) FROM distill_visit_card_feedbacks")) == 0

    with as_role(tenant, "ops-1", "ops") as staff:
        staff.execute(
            text(
                "INSERT INTO distill_area_context_configs (tenant_id, area_key, county_adcode)"
                " VALUES (:t, '高原古城片区', '530102')"
            ),
            {"t": tenant},
        )
    with as_role(tenant, "finance-1", "finance") as staff:
        with pytest.raises((IntegrityError, ProgrammingError)):
            staff.execute(
                text(
                    "INSERT INTO distill_area_context_configs (tenant_id, area_key, county_adcode)"
                    " VALUES (:t, '环海文旅片区', '530103')"
                ),
                {"t": tenant},
            )
        staff.rollback()
    with as_role(tenant, "finance-1", "finance") as staff:
        assert staff.scalar(text("SELECT COUNT(*) FROM distill_area_context_configs")) == 1


def test_feedback_rls_blocks_cross_tenant_customer_and_product(
    admin_engine, as_role, seed
) -> None:
    tenant = seed.tenant_id
    other_tenant = f"{tenant}-other"
    with Session(admin_engine) as session, session.begin():
        customer_ids: dict[str, int] = {}
        product_ids: dict[str, int] = {}
        for current_tenant in (tenant, other_tenant):
            customer_ids[current_tenant] = int(
                session.execute(
                    text(
                        "INSERT INTO std_customers"
                        " (tenant_id, source_system, external_code, name, customer_role)"
                        " VALUES (:t, 'neutral_erp', 'C-RLS', '跨租户门店', 'terminal')"
                        " RETURNING customer_id"
                    ),
                    {"t": current_tenant},
                ).scalar_one()
            )
            product_ids[current_tenant] = int(
                session.execute(
                    text(
                        "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                        " VALUES (:t, 'SKU-RLS', '跨租户商品', '饮品') RETURNING product_id"
                    ),
                    {"t": current_tenant},
                ).scalar_one()
            )
        seed_erp_assignment(session, tenant, customer_ids[tenant], "rep-1", "2026-01-01")

    def _insert(session: Session, customer_id: int, product_id: int | None = None) -> None:
        session.execute(
            text(
                "INSERT INTO distill_visit_card_feedbacks"
                " (tenant_id, customer_id, product_id, card_kind, rep_user_id, feedback_code,"
                "  business_date, expires_at)"
                " VALUES (:t, :c, :p, 'peer_gap', :r, 'stock_plenty',"
                "         DATE '2026-12-10', TIMESTAMPTZ '2027-01-01 00:00:00+00')"
            ),
            {"t": tenant, "c": customer_id, "p": product_id, "r": "rep-1"},
        )

    with as_role(tenant, "boss-1", "boss") as boss:
        with pytest.raises((IntegrityError, ProgrammingError)):
            _insert(boss, customer_ids[other_tenant])
        boss.rollback()
    with as_role(tenant, "boss-1", "boss") as boss:
        with pytest.raises((IntegrityError, ProgrammingError)):
            _insert(boss, customer_ids[tenant], product_ids[other_tenant])
        boss.rollback()

    with as_role(tenant, "rep-1", "sales") as sales:
        with pytest.raises((IntegrityError, ProgrammingError)):
            _insert(sales, customer_ids[tenant], product_ids[other_tenant])
        sales.rollback()
    with as_role(tenant, "rep-1", "sales") as sales:
        _insert(sales, customer_ids[tenant], product_ids[tenant])
        _insert(sales, customer_ids[tenant])
        assert sales.scalar(text("SELECT COUNT(*) FROM distill_visit_card_feedbacks")) == 2


def test_new_columns_reimport_idempotency_and_five_health_checks(admin_engine, seed) -> None:
    tenant = seed.tenant_id
    package = _package(tenant)
    with Session(admin_engine) as session, session.begin():
        first = import_package(session, package)
        assert first.rows_per_table["customers"] == 3
        assert first.db_rows_per_table["sales_order_lines"] == 1
        stored = session.execute(
            text(
                "SELECT c.erp_category_raw, l.is_promo_line"
                " FROM std_customers c, std_sales_order_lines l"
                " WHERE c.tenant_id = :t AND c.external_code = 'C-1'"
                "   AND l.tenant_id = :t"
            ),
            {"t": tenant},
        ).one()
        assert stored == ("烟酒店", True)
        kinds = set(
            session.scalars(
                text("SELECT return_kind FROM std_returns WHERE tenant_id = :t"),
                {"t": tenant},
            )
        )
        assert kinds == {"goods_return", "rebate_discount", "price_adjust"}
        count_tables = (
            "std_customers",
            "std_sales_orders",
            "std_sales_order_lines",
            "std_returns",
        )
        before_counts = {
            table: session.scalar(
                text(f"SELECT COUNT(*) FROM {table} WHERE tenant_id = :t"), {"t": tenant}
            )
            for table in count_tables
        }

    with Session(admin_engine) as session, session.begin():
        second = import_package(session, package)
        assert second.skipped_as_duplicate
        assert second.batch_id == first.batch_id
        assert sum(second.rows_per_table.values()) == 0
        after_counts = {
            table: session.scalar(
                text(f"SELECT COUNT(*) FROM {table} WHERE tenant_id = :t"), {"t": tenant}
            )
            for table in before_counts
        }
        assert after_counts == before_counts
        session.execute(
            text(
                "INSERT INTO distill_area_context_configs (tenant_id, area_key, county_adcode)"
                " VALUES (:t, '高原古城片区', '530102')"
            ),
            {"t": tenant},
        )

    with Session(admin_engine) as session:
        result = run_distill_health_gate(
            session,
            tenant,
            period_start=date(2026, 12, 1),
            period_end=date(2026, 12, 31),
            include_financial=False,
        )
        checks = {check.check_code: check for check in result.checks}
        assert set(checks) == {
            "cost_coverage",
            "rep_assignment",
            "customer_peer_groups",
            "return_kind_split",
            "area_context_config",
        }
        assert result.cost_trust_tier == "book_only_rebate_caveat"
        assert result.attribution_granularity == "rep"
        assert checks["cost_coverage"].metrics["cost_line_coverage"] == 1.0
        assert checks["cost_coverage"].metrics["amount_coverage"] == 1.0
        assert checks["cost_coverage"].metrics["special_line_ratio"] == 0.25
        assert checks["rep_assignment"].metrics["valid_assignment_rate"] == 1.0
        assert checks["customer_peer_groups"].metrics["nonterminal_customer_count"] == 2
        assert checks["customer_peer_groups"].metrics["tobacco_store_count"] == 1
        assert checks["return_kind_split"].metrics["goods_return_count"] == 1
        assert checks["return_kind_split"].metrics["rebate_discount_count"] == 1
        assert checks["return_kind_split"].metrics["price_adjust_count"] == 1
        assert checks["area_context_config"].status == "pass"
        public_payload = result.to_dict(include_financial=False)
        assert contains_sensitive_keys(public_payload, "ops") == []
        assert contains_sensitive_keys(public_payload, "sales") == []


def test_health_gate_disables_margin_when_cost_coverage_is_low(admin_engine, seed) -> None:
    tenant = f"{seed.tenant_id}-no-cost"
    package = _package(tenant, with_cost=False)
    with Session(admin_engine) as session, session.begin():
        import_package(session, package)
    with Session(admin_engine) as session:
        result = run_distill_health_gate(
            session,
            tenant,
            period_start=date(2026, 12, 1),
            period_end=date(2026, 12, 31),
        )
        assert result.cost_trust_tier == "cost_unreliable_disabled"
        assert result.overall_status == "fail"
        assert result.checks[0].metrics["cost_line_coverage"] == 0.0
        assert result.checks[0].metrics["amount_coverage"] == 0.0


def test_health_gate_excludes_gifts_and_requires_positive_paired_cost(admin_engine, seed) -> None:
    tenant = f"{seed.tenant_id}-cost-formula"
    package = _package(tenant)
    zero_cost, gift, fallback_cost = [
        deepcopy(package.tables["sales_order_lines"][0]) for _ in range(3)
    ]
    zero_cost.update(line_no="1", unit_cost="0.00", cost_amount="0.00")
    gift.update(line_no="2", is_free_gift=True)
    fallback_cost.update(line_no="3", unit_cost="8.00", cost_amount="0.00")
    package.tables["sales_order_lines"] = [zero_cost, gift, fallback_cost]
    with Session(admin_engine) as session, session.begin():
        import_package(session, package)
    with Session(admin_engine) as session:
        result = run_distill_health_gate(
            session,
            tenant,
            period_start=date(2026, 12, 1),
            period_end=date(2026, 12, 31),
        )
        metrics = result.checks[0].metrics
        assert metrics["paid_line_count"] == 2
        assert metrics["costed_paid_line_count"] == 1
        assert metrics["cost_line_coverage"] == 0.5
        assert metrics["amount_coverage"] == 0.5
        assert metrics["gift_line_count"] == 1


def test_optional_fields_keep_legacy_package_defaults(admin_engine, seed) -> None:
    tenant = f"{seed.tenant_id}-legacy"
    package = deepcopy(_package(tenant))
    customer = package.tables["customers"][0]
    customer.pop("erp_category_raw")
    line = package.tables["sales_order_lines"][0]
    line.pop("is_promo_line")
    for return_row in package.tables["returns"]:
        return_row.pop("return_kind")
    with Session(admin_engine) as session, session.begin():
        import_package(session, package)
        assert session.scalar(
            text(
                "SELECT erp_category_raw FROM std_customers"
                " WHERE tenant_id = :t AND external_code = 'C-1'"
            ),
            {"t": tenant},
        ) is None
        assert session.scalar(
            text("SELECT is_promo_line FROM std_sales_order_lines WHERE tenant_id = :t"),
            {"t": tenant},
        ) is False
        assert set(
            session.scalars(
                text("SELECT return_kind FROM std_returns WHERE tenant_id = :t"), {"t": tenant}
            )
        ) == {"goods_return"}
