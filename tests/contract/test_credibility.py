"""经营可信度反例。固定原始单据和独立控制数，使用实际 PostgreSQL 会话。"""

from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text

from shangmao.actions.loop import _compute_level_b_metric_from_db
from shangmao.api.distill_routes import resolve_recommendation_locks
from shangmao.distill.quadrant_and_gaps import _goods_returns, _net_margin_cents, _product_sales
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.reconcile.metrics import ar_balance_cents, gross_profit_one_cents, net_sales_cents
from tests.contract.test_v2_wave1_finance import _insert_order_with_line, _seed_sales_world
from tests.contract.test_wo55_ar_aging_ap_working_capital_contract import _make_pkg
from tests.contract.test_wo60_mcp_tools_rls_contract import _toolset, _viewer
from tests.contract.test_wo63_roi_query_contract import _roi_args, _seed_roi_world

pytestmark = pytest.mark.contract
START = "2026-11-01"
END = "2026-12-01"
NOV = {"period_start": START, "period_end": END}


def _coverage(s, t, b, start=START, end="2026-11-30"):
    s.execute(
        text("""
        INSERT INTO sync_batch_coverage
            (tenant_id,batch_id,domain,business_date,status,reason)
        SELECT :t, :b, d, day::date, 'complete', 'synthetic'
        FROM (VALUES ('sales_lines'),('returns')) AS domain(d)
        CROSS JOIN generate_series(CAST(:start AS date), CAST(:end AS date),'1 day') day
    """),
        {"t": t, "b": b, "start": start, "end": end},
    )


def _sale(s, t, b, c, p, doc, *, qty=1, price=1000, cost=600, day="2026-11-07", rev=None):
    return _insert_order_with_line(
        s,
        t,
        b,
        c,
        p,
        doc_no=doc,
        biz_date=day,
        qty=qty,
        unit_price_cents=price,
        line_cost_cents=cost,
        is_reversal=rev is not None,
        original_doc_id=rev,
    )


def _customer_package(t, i):
    code = f"C-{i:03}"
    doc = f"BILL-{i}"
    day = f"2026-12-{i:02}"
    who = {"customer_name": "幸福便利店", "customer_code": code}
    return StandardPackage(
        tenant_id=t,
        batch_hash=f"{t}-{i}",
        source_system="neutral_erp",
        data_cutoff_at=day + "T23:59:59+08:00",
        exporter_name="synthetic",
        tables={
            "customers": [
                {"external_code": code, "name": "幸福便利店", "customer_role": "terminal"}
            ],
            "products": [{"sku": "P", "name": "茶饮", "base_category": "饮料"}],
            "sales_orders": [dict(doc_no=doc, business_date=day, **who)],
            "sales_order_lines": [
                {
                    "doc_no": doc,
                    "line_no": "1",
                    "sku": "P",
                    "trade_unit": "瓶",
                    "trade_qty": str(i),
                    "trade_unit_price": "10.00",
                    "base_unit": "瓶",
                    "base_qty": str(i),
                    "unit_cost": "7.00",
                }
            ],
            "payments": [dict(doc_no=f"PAY{i}", business_date=day, amount=str(i * 10), **who)],
            "returns": [],
        },
    )


def test_cross_batch_same_name(seed, as_role):
    t = seed.tenant_id
    for i in [1, 2, 2]:
        with seed.session() as s:
            result = import_package(s, _customer_package(t, i), quarantine_unresolved=True)
            s.commit()
    assert result.skipped_as_duplicate
    with as_role(t, "boss", "boss") as s:
        rows = s.execute(
            text("""
            SELECT o.doc_no,c.external_code,p.amount_cents
            FROM std_sales_orders o JOIN std_customers c ON c.customer_id=o.billing_customer_id
            JOIN std_payments p ON p.customer_id=c.customer_id
            WHERE o.tenant_id=:t ORDER BY 1,3
        """),
            {"t": t},
        ).all()
    assert rows == [("BILL-1", "C-001", 1000), ("BILL-2", "C-002", 2000)]


def _balances(t, i, day, vals, scope="full"):
    pkg = _make_pkg(
        t,
        f"balance-{t}-{i}",
        customers=[
            {"external_code": name, "name": name, "customer_role": "terminal"}
            for name in ["甲", "乙"]
        ]
        if i == 1
        else [],
        ar_rows=[
            dict(
                snapshot_date=day,
                customer_name=k,
                balance=str(v),
                **({"snapshot_scope": scope} if scope else {}),
            )
            for k, v in vals.items()
        ],
    )
    pkg.data_cutoff_at = f"{day}T{12 + i:02}:00:00+08:00"
    return pkg


def test_replacing_full_same_day(seed, as_role):
    t = seed.tenant_id
    for i, vals in enumerate([{"甲": 200, "乙": 7000}, {"甲": 100}], 1):
        with seed.session() as s:
            import_package(s, _balances(t, i, "2026-11-30", vals))
            s.commit()
    with as_role(t, "boss", "boss") as s:
        assert ar_balance_cents(s, t, "2026-11-30") == (10000, "2026-11-30")


def test_roi_unknown_coverage(seed, as_role, tmp_path):
    w = _seed_roi_world(seed, as_role)
    t = w["tenant_id"]
    with seed.session() as s:
        s.execute(text("DELETE FROM sync_batch_coverage WHERE tenant_id=:t"), {"t": t})
        s.commit()
    d = _toolset(t, "boss", tmp_path).get_roi_analysis(**_roi_args(w))["data"]
    assert (d["roi_status"] != "ok", d["roi_pct"]) == (True, None)


def test_partial_margin_is_pending(seed, as_role, tmp_path):
    t = seed.tenant_id
    with seed.session() as s:
        b, c, p, _ = _seed_sales_world(s, t)
        _sale(s, t, b, c, p, "loss", price=500)
        _sale(s, t, b, c, p, "unknown", price=3000, cost=None)
        _coverage(s, t, b)
        s.commit()
    cli = _toolset(t, "boss", tmp_path)
    data = cli.get_profit_and_loss_ranking(entity_dim="store", **NOV)["data"]
    pop = data["population_summary"]
    assert (pop["cost_verified_entities"], pop["loss_making_count"], pop["partial_cost_count"]) == (
        0,
        0,
        1,
    )
    with seed.session() as s:
        s.execute(
            text(
                "UPDATE std_sales_order_lines SET unit_cost_cents=1000 "
                "WHERE tenant_id=:t AND unit_cost_cents IS NULL"
            ),
            {"t": t},
        )
        s.commit()
    data = cli.get_profit_and_loss_ranking(entity_dim="store", **NOV)["data"]
    assert data["summary"]["gross_profit_one_cents"] == 1900
    assert data["population_summary"]["profitable_count"] == 1


def _return(s, t, b, c, p, doc, source, day, qty=1):
    params = {"t": t, "b": b, "c": c, "p": p, "doc": doc, "day": day, "qty": qty, "source": source}
    rid = s.scalar(
        text("""
        INSERT INTO std_returns
            (tenant_id,doc_no,business_date,posted_at,customer_id,batch_id,return_kind)
        VALUES(:t,:doc,:day,CAST(:day AS date),:c,:b,'goods_return') RETURNING return_id
    """),
        params,
    )
    s.execute(
        text("""
        INSERT INTO std_return_lines
            (tenant_id,return_id,product_id,trade_unit,trade_qty,trade_unit_price_cents,
             base_unit,base_qty,source_line_id)
        SELECT :t,:rid,:p,'件',:qty,1000,'件',:qty,l.line_id FROM std_sales_order_lines l
        JOIN std_sales_orders o USING(order_id) WHERE o.tenant_id=:t AND o.doc_no=:source
    """),
        {**params, "rid": rid},
    )
    return rid


def test_cost_of_actual_returned_line(seed, as_role):
    t = seed.tenant_id
    with seed.session() as s:
        b, c, p, _ = _seed_sales_world(s, t)
        for i in range(5):
            _sale(
                s, t, b, c, p, f"order-{i}", cost=200 if i == 0 else 1100, day=f"2026-10-{5 + i:02}"
            )
        _coverage(s, t, b, "2026-09-01")
        _return(s, t, b, c, p, "RT-01", "order-0", "2026-10-15")
        s.commit()
    start, day = date(2026, 9, 1), date(2026, 11, 30)
    with as_role(t, "boss", "boss") as s:
        assert gross_profit_one_cents(s, t, "2026-09-01", END)[0] == -400
        sd = _product_sales(s, t, start, day)[p]
        rd = _goods_returns(s, t, start, day, True)[p]
        assert _net_margin_cents(sd, rd) == -400
        excluded, _ = resolve_recommendation_locks(
            s, _viewer(t, "boss"), period_start=start, period_end=day, as_of_date=day
        )
        assert p in excluded


@pytest.mark.parametrize(("cross", "expected"), [(False, (10000, 5000)), (True, (11000, 3000))])
def test_action_matches_ledger(seed, as_role, cross, expected):
    t = seed.tenant_id
    d = date(2026, 11, 30)

    def day(n):
        return (d - timedelta(days=n)).isoformat()

    with seed.session() as s:
        b, c, p, _ = _seed_sales_world(s, t)
        orig = _sale(s, t, b, c, p, "a", qty=10, day=day(20))
        _sale(s, t, b, c, p, "b", day=day(19))
        _sale(s, t, b, c, p, "c", qty=9 if cross else 1, day=day(8 if cross else 18), rev=orig)
        _sale(s, t, b, c, p, "d", qty=12 if cross else 5, day=day(7))
        _coverage(s, t, b)
        s.commit()
    with as_role(t, "boss", "boss") as s:
        assert (
            net_sales_cents(s, t, day(27), day(13)),
            net_sales_cents(s, t, day(13), day(-1)),
        ) == expected
        got = _compute_level_b_metric_from_db(
            s, t, metric_key="net_sales_cents", window_days=14, as_of_date=d, billing_customer_id=c
        )
        assert got[:2] == expected


@pytest.mark.parametrize(
    "metric", ["order_count", "active_store_count", "return_count", "inversion"]
)
def test_partial_reversal_leaves_active_units(seed, as_role, tmp_path, metric):
    t = seed.tenant_id
    with seed.session() as s:
        b, c, p, _ = _seed_sales_world(s, t)
        oid = _sale(s, t, b, c, p, "partial", qty=10, price=500)
        _sale(s, t, b, c, p, "red", qty=1, price=500, day="2026-11-08", rev=oid)
        rid = _return(s, t, b, c, p, "RT", "partial", "2026-11-09", qty=5)
        rev = _return(s, t, b, c, p, "RT-red", "partial", "2026-11-10", qty=1)
        s.execute(
            text("UPDATE std_returns SET is_reversal=true,original_doc_id=:o WHERE return_id=:r"),
            {"o": rid, "r": rev},
        )
        _coverage(s, t, b)
        s.commit()
    if metric == "inversion":
        rows = _toolset(t, "boss", tmp_path).get_profit_and_loss_ranking(entity_dim="sku", **NOV)[
            "data"
        ]["inversion_items"]
        assert [(x["doc_no"], x["base_qty"], x["loss_cents"]) for x in rows] == [
            ("partial", 9, 900)
        ]
        return
    with as_role(t, "boss", "boss") as s:
        got = _compute_level_b_metric_from_db(
            s,
            t,
            metric_key=metric,
            window_days=14,
            as_of_date=date(2026, 11, 30),
            billing_customer_id=c,
        )
        assert got[:2] == (1, 0)


@pytest.mark.parametrize("case", ["header", "round", "return_header"])
def test_unresolved_header_and_subcent(seed, as_role, case):
    t = seed.tenant_id
    with seed.session() as s:
        b, c, p, _ = _seed_sales_world(s, t)
        oid = _sale(s, t, b, c, p, "A", qty=Decimal("0.5"), price=101)
        if case == "round":
            _sale(s, t, b, c, p, "B", qty=Decimal("0.5"), price=101)
        elif case == "header":
            s.execute(
                text("""INSERT INTO std_sales_orders
                (tenant_id,doc_no,business_date,posted_at,billing_customer_id,
                 delivery_store_id,is_reversal,original_doc_id,batch_id)
                 VALUES(:t,'RV','2026-11-22','2026-11-22',:c,:c,TRUE,:id,:b)"""),
                {"t": t, "c": c, "id": oid, "b": b},
            )
        else:
            rid = _return(s, t, b, c, p, "ret", "A", "2026-11-09")
            s.execute(
                text("""INSERT INTO std_returns
                (tenant_id,doc_no,business_date,posted_at,customer_id,is_reversal,original_doc_id,batch_id)
                 VALUES(:t,'RV','2026-11-22','2026-11-22',:c,TRUE,:id,:b)"""),
                {"t": t, "c": c, "id": rid, "b": b},
            )
        _coverage(s, t, b)
        s.commit()
    with as_role(t, "boss", "boss") as s:
        result = s.scalar(
            text("SELECT public.fn_action_net_sales(:t,:d,'2026-11-30',:c,NULL)"),
            {"t": t, "d": START if case == "round" else "2026-11-17", "c": c},
        )
        assert result == (101 if case == "round" else None)


@pytest.mark.parametrize(
    ("case", "metric", "expected"),
    [
        ("partial", "net_sales_cents", (10000, 5000)),
        ("cross", "net_sales_cents", (11000, 3000)),
        ("improved", "net_sales_cents", (10000, 12000)),
        ("header", "net_sales_cents", None),
        ("orders", "order_count", (0, 1)),
        ("stores", "active_store_count", (0, 1)),
        ("returns", "return_count", (1, 0)),
    ],
)
def test_verified_close_uses_same_numbers_in_database(seed, as_role, case, metric, expected):
    from shangmao.actions import (
        create_action_from_signal,
        upsert_signal_event,
        verify_and_close_action,
    )
    from tests.contract.test_v2_action_loop import _db_today_sh, _seed_customer_and_assignment

    t = seed.tenant_id
    with seed.session() as s:
        b, _, p, _ = _seed_sales_world(s, t)
        c = _seed_customer_and_assignment(s, t, name="观察店", rep_user_id="rep-a")
        now = _db_today_sh(s)

        def day(n):
            return (now - timedelta(days=n)).isoformat()

        if case in {"orders", "stores"}:
            orig = _sale(s, t, b, c, p, "a", qty=10, day=day(7))
            _sale(s, t, b, c, p, "c", qty=1, day=day(5), rev=orig)
        else:
            orig = _sale(s, t, b, c, p, "a", qty=10, day=day(20))
            if case == "returns":
                rid = _return(s, t, b, c, p, "r1", "a", day(18), qty=5)
                red = _return(s, t, b, c, p, "r2", "a", day(17))
                s.execute(
                    text("""UPDATE std_returns SET is_reversal=true,original_doc_id=:orig
                                WHERE return_id=:red"""),
                    {"orig": rid, "red": red},
                )
            elif case == "header":
                s.execute(
                    text("""INSERT INTO std_sales_orders
                    (tenant_id,doc_no,business_date,posted_at,billing_customer_id,
                    delivery_store_id,is_reversal,original_doc_id,batch_id)
                    VALUES(:t,'RV',:day,CAST(:day AS date),:c,:c,true,:orig,:b)"""),
                    {"t": t, "day": day(8), "orig": orig, "c": c, "b": b},
                )
            else:
                _sale(s, t, b, c, p, "b", day=day(19))
                _sale(
                    s,
                    t,
                    b,
                    c,
                    p,
                    "c",
                    qty=9 if case == "cross" else 1,
                    day=day(8 if case == "cross" else 18),
                    rev=orig,
                )
            _sale(s, t, b, c, p, "d", qty=5 if case == "partial" else 12, day=day(7))
        _coverage(s, t, b, day(30), day(0))
        s.commit()
    with as_role(t, "boss-1", "boss") as s:
        event = upsert_signal_event(
            s,
            t,
            dedup_key="s5:lvlb:store",
            signal_code="S5",
            entity_type="customer",
            entity_id=str(c),
            billing_customer_id=c,
            severity="high",
            title="观测店断单",
            detail="核查恢复",
        )
        act = create_action_from_signal(
            s,
            t,
            signal_id=event.signal_id,
            card_id="SC-05",
            selected_option="opt_rep_visit",
            owner_user_id="rep-a",
            owner_role_override="sales",
            due_date=now + timedelta(days=5),
            as_of_date=now,
            unlocked_capability_bits={"net_sales_ready", "terminal_baseline"},
        )
        s.commit()
    seed.backdate_action(act.action_id, day(13) + "T00:00:00+08:00")

    def close(s):
        return verify_and_close_action(
            s,
            t,
            action_id=act.action_id,
            closed_by="fin-1",
            as_of_date=now,
            evidence={"metric_key": metric, "observation_window_days": 14},
        )

    rejected = case in {"partial", "cross", "header"}
    with as_role(t, "fin-1", "finance") as s:
        if rejected:
            with pytest.raises(
                ValueError, match="跨期无明细" if case == "header" else "未达改善"
            ) as exc:
                close(s)
            if expected:
                assert all(str(x) in str(exc.value) for x in expected)
        else:
            result = close(s)
            ev = result.action.verification_evidence
            assert (ev["baseline_value"], ev["observed_value"]) == expected
            assert result.signal_closed
        s.commit()
    with as_role(t, "fin-1", "finance") as s:
        states = s.execute(
            text("""SELECT a.status,s.status FROM act_action_records a
            JOIN sig_signal_events s USING(signal_id) WHERE a.action_id=:id"""),
            {"id": act.action_id},
        ).one()
        assert states == (("open", "open") if rejected else ("verified_closed", "closed"))
        if not rejected:
            with pytest.raises(ValueError, match="不可重复关闭"):
                close(s)


def test_red_lines_across_products_and_refunds(seed, as_role):
    """同单两品，只冲完一品。原退 4 红退 1，销售人员在有效归属内也能核对。"""
    from tests.contract.test_v2_action_loop import _seed_customer_and_assignment

    t = seed.tenant_id
    with seed.session() as s:
        b, _, p, z = _seed_sales_world(s, t)
        c = _seed_customer_and_assignment(s, t, name="甲门店", rep_user_id="rep-a")
        orig = _sale(s, t, b, c, p, "a", qty=5)
        rid = _return(s, t, b, c, p, "r1", "a", "2026-11-09", qty=4)
        red = _return(s, t, b, c, p, "r2", "a", "2026-11-10")
        s.execute(
            text("""UPDATE std_returns SET is_reversal=true,original_doc_id=:orig
                                WHERE return_id=:red"""),
            {"orig": rid, "red": red},
        )
        s.execute(
            text("""INSERT INTO std_sales_order_lines
              (tenant_id,order_id,product_id,trade_unit,trade_qty,trade_unit_price_cents,
               base_unit,base_qty) VALUES (:t,:orig,:z,'瓶',2,800,'瓶',2)"""),
            {"t": t, "orig": orig, "z": z},
        )
        for i in range(2):
            _sale(s, t, b, c, z, f"R{i}", qty=1, price=800, day="2026-11-08", rev=orig)
        _coverage(s, t, b)
        s.commit()
    for user, role in (("boss", "boss"), ("rep-a", "sales")):
        with as_role(t, user, role) as s:
            for sku, n, amt in (("SKU-OK-1", 1, 2000), ("SKU-ZERO-1", 0, 0)):
                for metric, value in (
                    ("order_count", n),
                    ("active_store_count", n),
                    ("net_sales_cents", amt),
                    ("return_count", n),
                ):
                    got = _compute_level_b_metric_from_db(
                        s,
                        t,
                        metric_key=metric,
                        window_days=14,
                        as_of_date=date(2026, 11, 30),
                        entity_type="product",
                        entity_id=sku,
                    )
                    assert got[:2] == (value, 0), (role, sku, metric, got)
