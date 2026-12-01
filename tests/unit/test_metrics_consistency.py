from datetime import date

from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.reconcile.metrics import net_sales_cents
from shangmao.sales.briefing import build_evening_summary, build_morning_briefing
from shangmao.semantic.registry import run_query


def test_gifts_returns_roles_and_all_entry_points(seed, as_role):
    customer = {"external_code": "C", "name": "茶店", "customer_role": "terminal"}
    order = {"doc_no": "S", "business_date": "2026-01-02", "customer_name": "茶店"}
    line = {
        "doc_no": "S",
        "sku": "1",
        "trade_unit": "箱",
        "trade_qty": "3",
        "trade_unit_price": "10",
        "base_unit": "瓶",
        "base_qty": "36",
    }
    tables = {
        "customers": [customer, {**customer, "name": "二批", "customer_role": "sub_distributor"}],
        "products": [{"sku": "1", "name": "茶", "base_category": "饮品"}],
        "sales_orders": [order, {**order, "doc_no": "W", "customer_name": "二批"}],
        "sales_order_lines": [line, {**line, "doc_no": "W"}, {**line, "is_free_gift": True}],
        "returns": [{**order, "doc_no": "R"}],
        "return_lines": [
            {**line, "doc_no": "R", "trade_qty": "1"},
            {**line, "doc_no": "R", "is_free_gift": True},
        ],
    }
    t = seed.tenant_id
    with seed.session() as session, session.begin():
        import_package(session, StandardPackage(t, "gifts", "2026-01-02T18:00Z", "test", tables))
    with as_role(t, "boss", "boss") as s:
        for roles, expected in [(None, 5000), (("terminal",), 2000)]:
            assert (
                net_sales_cents(s, t, "2026-01-02", "2026-01-03", customer_roles=roles) == expected
            )
            assert run_query(
                s,
                "period_net_sales",
                {"period_start": "2026-01-02", "period_end": "2026-01-03", "customer_roles": roles},
            ) == [{"net_sales_cents": expected}]
            brief = build_morning_briefing(
                s, t, date(2026, 1, 2), [], customer_roles=roles, cutoff_at="now"
            )
            assert sum(r.current_cents for r in brief.trends) == expected
        assert (
            build_evening_summary(s, t, date(2026, 1, 2), cutoff_at="now").net_sales_cents == 5000
        )
