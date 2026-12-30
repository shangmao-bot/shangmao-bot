"""完整余额、局部快照与异步库存的交叉核对。"""

from datetime import date, timedelta

import pytest
from sqlalchemy import text

from shangmao.api.cockpit_queries_overview import query_overview
from shangmao.api.distill_routes import resolve_recommendation_locks
from shangmao.ontology.concepts import stock_health_alerts
from shangmao.reconcile.metrics import ar_balance_cents
from tests.contract.test_credibility import (
    NOV,
    _balances,
    _coverage,
    _sale,
    _seed_sales_world,
    _toolset,
    _viewer,
    import_package,
)
from tests.contract.test_wo55_ar_aging_ap_working_capital_contract import (
    _make_pkg,
    query_finance,
    query_working_capital_report,
    resolve_filters,
)
from tests.contract.test_wo58_track_c_routes_contract import TARGET_OVERDUE
from tests.contract.test_wo58_track_c_routes_contract import world as world

pytestmark = pytest.mark.contract
AS_OF = date(2026, 11, 30)


def _post(seed, pkg):
    with seed.session() as s:
        result = import_package(s, pkg)
        s.commit()
        return result


def _ar(seed):
    t = seed.tenant_id
    with seed.session() as s:
        b, c, p, _ = _seed_sales_world(s, t)
        _sale(s, t, b, c, p, "销量")
        _coverage(s, t, b)
        s.commit()
    first = _balances(t, 1, "2026-11-28", {"甲": 3000, "乙": 7000})
    first.tables["ar_snapshots"][1].update(
        overdue_1_30="7000",
        overdue_31_60="0",
        overdue_61_plus="0",
        overdue_unknown="0",
        overdue_source="erp_native",
    )
    _post(seed, first)
    _post(seed, _balances(t, 2, "2026-11-29", {"甲": 200}, "partial"))
    with seed.session() as s:
        return s.scalar(
            text("SELECT customer_id FROM std_customers WHERE tenant_id=:t AND name='乙'"), {"t": t}
        )


def _read_ar(s, t, which, tmp_path):
    viewer = _viewer(t, "boss")
    f = resolve_filters(s, viewer, as_of_date="2026-11-30", **NOV)
    if which == "mcp":
        return _toolset(t, "boss", tmp_path).get_ar_and_fee_summary(**NOV)["data"]["ar_summary"]
    if which == "funds":
        return query_working_capital_report(s, t, AS_OF, role="boss")["ar_aging"]
    return (query_overview if which == "overview" else query_finance)(s, viewer, f).data["kpi"]


@pytest.mark.parametrize("which", ["overview", "finance", "funds", "mcp"])
def test_partial_latest_not_company(seed, as_role, tmp_path, which):
    t = seed.tenant_id
    _ar(seed)
    with as_role(t, "boss", "boss") as s:
        data = _read_ar(s, t, which, tmp_path)
        if which == "funds":
            assert data["balance_status"] == "partial_scope"
        else:
            assert data["ar_balance_cents"] is None
        assert data.get("ar_latest_scope") == "partial"
        assert data["ar_latest_date"] == "2026-11-29"
        assert data["ar_partial_cents"] == 20000
        assert data["ar_last_full_cents"] == 1000000
        assert data["ar_last_full_date"] == "2026-11-28"
        assert data["ar_current_cents"] is None
        assert ar_balance_cents(s, t, "2026-11-28") == (1000000, "2026-11-28")
        assert ar_balance_cents(s, t, "2026-11-30") == (None, "2026-11-29")


def test_no_future_or_partial_unlock(seed, as_role):
    t = seed.tenant_id
    cid = _ar(seed)
    _post(seed, _balances(t, 3, "2026-11-30", {"甲": 100}))

    def locked(d):
        with as_role(t, "owner", "boss") as s:
            _, blocked = resolve_recommendation_locks(
                s, _viewer(t, "boss"), period_start=date(2026, 9, 1), period_end=d, as_of_date=d
            )
            return cid in blocked

    assert locked(date(2026, 11, 29))
    assert locked(date(2026, 11, 28))
    assert not locked(date(2026, 11, 27))
    assert not locked(AS_OF)


@pytest.mark.parametrize("scope", ["", "partial"])
def test_missing_or_partial_never_replaces(seed, as_role, scope):
    t = seed.tenant_id
    _post(seed, _balances(t, 1, AS_OF.isoformat(), {"甲": 200, "乙": 7000}))
    _post(seed, _balances(t, 2, AS_OF.isoformat(), {"甲": 100}, scope))
    with as_role(t, "boss", "boss") as s:
        assert ar_balance_cents(s, t, AS_OF.isoformat()) == (None, "2026-11-30")
        ar = query_working_capital_report(s, t, AS_OF, role="boss")["ar_aging"]
        assert ar["ar_last_full_cents"] == 720000
        assert ar["ar_partial_cents"] == 10000
        assert ar["row_count"] == 2


def test_same_day_ap_version(seed, as_role):
    t = seed.tenant_id
    for hour, vals in ((13, {"a": 200, "b": 7000}), (14, {"a": 100})):
        pkg = _make_pkg(
            t,
            f"ap-{t}-{hour}",
            ar_rows=[],
            ap_rows=[
                {
                    "snapshot_date": "2026-11-30",
                    "supplier_name": k,
                    "supplier_code": k,
                    "balance": str(v),
                    "snapshot_scope": "full",
                }
                for k, v in vals.items()
            ],
        )
        pkg.data_cutoff_at = f"2026-11-30T{hour}:00:00+08:00"
        _post(seed, pkg)
    with as_role(t, "boss", "boss") as s:
        ap = query_working_capital_report(s, t, AS_OF, role="boss")["ap_maturity"]
        assert ap["ap_net_balance_cents"] == 10000
        assert ap["row_count"] == 1


def test_inventory_mixed_days(seed, as_role, tmp_path):
    t = seed.tenant_id
    with seed.session() as s:
        _, _, a, b = _seed_sales_world(s, t)
        w = s.scalar(
            text("""INSERT INTO std_warehouses (tenant_id,name,warehouse_type,is_sellable)
             VALUES (:t,'一号仓','main',TRUE) RETURNING warehouse_id"""),
            {"t": t},
        )
        s.execute(
            text("""INSERT INTO std_inventory_snapshots
            (tenant_id,snapshot_date,warehouse_id,product_id,on_hand,available,expiry_date,unit_cost_cents)
            VALUES(:t,'2026-11-28',:w,:a,50,50,NULL,200),
            (:t,'2026-11-29',:w,:b,30,30,'2026-12-02',200)"""),
            {"t": t, "w": w, "a": a, "b": b},
        )
        s.commit()
    with as_role(t, "boss", "boss") as s:
        assert len(stock_health_alerts(s, t, as_of_date=AS_OF).items) == 2
    data = _toolset(t, "boss", tmp_path).get_inventory_and_expiry_alerts(
        as_of_date=AS_OF.isoformat()
    )
    cov = data["expiry_coverage"]
    assert data["expiry_clearance"]["missing_expiry_batch_count"] == 1
    assert (cov["in_stock_rows"], cov["missing_expiry_rows"], cov["status"]) == (2, 1, "partial")
    assert cov["snapshot_dates"] == ["2026-11-28", "2026-11-29"]


def test_same_day_cutoff_history_out_of_order_and_zero(seed, as_role):
    from datetime import datetime

    from shangmao.reconcile.safety_floor import evaluate_safety_floor
    from shangmao.reconcile.snapshots import balance_snapshot, customer_ar

    t = seed.tenant_id
    d = AS_OF.isoformat()
    _post(seed, _balances(t, 1, d, {"甲": 200, "乙": 7000}))
    second = _balances(t, 3, d, {"甲": 100})
    _post(seed, second)
    older = _balances(t, 2, d, {"甲": 99, "乙": 6000})
    _post(seed, older)
    assert _post(seed, second).skipped_as_duplicate
    with as_role(t, "boss", "boss") as s:
        for hour, expected in ((12, None), (13, 720000), (14, 609900), (15, 10000)):
            snap = balance_snapshot(
                s, t, AS_OF, known_at=datetime.fromisoformat(f"{d}T{hour}:30:00+08:00")
            )
            assert snap.current == expected
        cid = s.scalar(
            text("SELECT customer_id FROM std_customers WHERE tenant_id=:t AND name='乙'"), {"t": t}
        )
        assert customer_ar(s, t, [cid], AS_OF) is None
        report = evaluate_safety_floor(s, t, as_of_date=AS_OF)
        assert all(a.billing_customer_id != cid for a in report.alerts)
        assert query_working_capital_report(s, t, AS_OF, role="boss")["ar_aging"]["row_count"] == 1
    _post(seed, _balances(t, 4, d, {"甲": 0}))
    with as_role(t, "boss", "boss") as s:
        assert ar_balance_cents(s, t, d) == (0, d)
        assert (
            query_working_capital_report(s, t, AS_OF, role="boss")["ar_aging"]["ar_current_cents"]
            == 0
        )


@pytest.mark.parametrize(
    "flags", [{"has_more": True}, {"page_count": 3}, {"snapshot_complete": False}]
)
def test_interrupted_cannot_retire_or_release_overdue(seed, as_role, flags):
    from shangmao.api.distill_routes import _fallback_recommendation_exclusions
    from shangmao.reconcile.safety_floor import evaluate_safety_floor
    from shangmao.reconcile.snapshots import overdue_customers

    t = seed.tenant_id
    cid = _ar(seed)
    broken = _balances(t, 3, AS_OF.isoformat(), {"甲": 1})
    broken.tables["ar_snapshots"][0].update(flags)
    _post(seed, broken)
    with as_role(t, "boss", "boss") as s:
        ar = query_working_capital_report(s, t, AS_OF, role="boss")["ar_aging"]
        assert ar["ar_latest_scope"] == "unknown"
        assert ar["ar_partial_cents"] == 100
        assert ar["ar_current_cents"] is None
        assert ar["ar_last_full_cents"] == 1000000
        assert overdue_customers(s, t, AS_OF) == {cid}
        assert _fallback_recommendation_exclusions(
            s, t, period_start=date(2026, 10, 1), period_end=AS_OF, as_of_date=AS_OF
        )[1] == {cid}
        report = evaluate_safety_floor(s, t, as_of_date=AS_OF)
        assert any("sf_01" in x and "待核" in x for x in report.disclosures)
        assert any(a.billing_customer_id == cid for a in report.alerts)


def _inv(t, num, day, rows):
    pkg = _make_pkg(
        t,
        f"inv-edition-{t}-{num}",
        ar_rows=[],
        inv_rows=[
            {
                "snapshot_date": day,
                "warehouse_name": "一号主仓",
                "sku": sku,
                "on_hand": str(qty),
                "available": str(qty),
                "book_value": str(2 * qty),
                "cost_source": "snapshot_total",
                **extra,
            }
            for sku, qty, extra in rows
        ],
    )
    pkg.data_cutoff_at = f"{day}T{10 + num}:00:00+08:00"
    return pkg


def test_inventory_zero_multi_lot_future_damaged_and_replacement(seed, as_role, tmp_path):
    from shangmao.reconcile.metrics import inventory_value_cents

    t = seed.tenant_id
    day = "2026-11-29"
    lots = [
        {"on_hand": 10, "expiry_date": "2026-12-02"},
        {"qty": "20", "expiry_date": "2026-12-04"},
    ]
    first = _inv(
        t,
        1,
        "2026-11-28",
        [
            ("SKU-A", 50, {}),
            ("SKU-B", 30, {"expiry_lots": lots}),
            ("SKU-B", 30, {"warehouse_name": "残次隔离仓"}),
        ],
    )
    _post(seed, first)
    _post(seed, _inv(t, 2, day, [("SKU-A", 0, {})]))
    _post(
        seed,
        _inv(
            t,
            3,
            AS_OF.isoformat(),
            [("SKU-A", 5, {"snapshot_scope": "full", "expiry_date": "2027-02-01"})],
        ),
    )
    _post(seed, _inv(t, 4, "2026-12-01", [("SKU-B", 5, {"snapshot_scope": "full"})]))
    api = _toolset(t, "boss", tmp_path)
    early = api.get_inventory_and_expiry_alerts(as_of_date="2026-11-28")["expiry_coverage"]
    assert early["in_stock_rows"] == 3
    assert early["missing_expiry_rows"] == 2
    assert early["sellable_in_stock_rows"] == 2
    assert early["sellable_in_stock_missing_rows"] == 1
    assert {r["sku"] for r in early["missing_items"] if r["sellable"]} == {"SKU-A"}
    latest = api.get_inventory_and_expiry_alerts(as_of_date=day)["expiry_coverage"]
    assert latest["zero_or_neg_stock_rows"] == 1
    assert latest["sellable_in_stock_missing_rows"] == 0
    assert latest["unsellable_in_stock_missing_rows"] == 1
    assert not latest["scope_complete"]
    full = api.get_inventory_and_expiry_alerts(as_of_date=str(AS_OF))["expiry_coverage"]
    assert (full["total_rows"], full["in_stock_rows"], full["missing_expiry_rows"]) == (1, 1, 0)
    assert full["scope_complete"]
    with as_role(t, "boss", "boss") as s:
        assert [r["sku"] for r in stock_health_alerts(s, t, AS_OF).items] == ["SKU-A"]
        assert inventory_value_cents(s, t, str(AS_OF)) == (1000, 0)
        report = query_working_capital_report(s, t, AS_OF, role="boss")
        assert report["inventory_capital"]["inventory_total_cents"] == 1000
    sales = _toolset(t, "sales", tmp_path).get_inventory_and_expiry_alerts(as_of_date=day)
    assert sales["expiry_clearance"] is None
    assert sales["expiry_coverage"]["sellable_in_stock_missing_rows"] == 1
    assert "missing_cost_rows" not in sales["expiry_coverage"]


def test_distill_rolling_and_historical_cutoff(world):
    endpoint = "/api/workbench/distill-insights"
    current = world.get("boss", endpoint + "?preset=30d").json()
    last_ar = world.today - timedelta(days=1)
    assert current["data"]["period"]["as_of_date"] == str(last_ar)
    assert current["meta"]["as_of_date"] == str(last_ar)
    rows = current["data"]["triage"]["rows"]
    assert any(r["_ui"]["customer_name"] == TARGET_OVERDUE and r["_ui"]["ar_blocked"] for r in rows)
    before = last_ar - timedelta(days=2)
    prior = world.get(
        "boss",
        endpoint
        + f"?period_start={before - timedelta(days=29)}&period_end={before + timedelta(days=1)}",
    ).json()
    assert prior["data"]["period"]["as_of_date"] == str(before)
    assert all(not r["_ui"]["ar_blocked"] for r in prior["data"]["triage"]["rows"])
