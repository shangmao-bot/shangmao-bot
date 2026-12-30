"""取整、盈亏分类、商品建议和目标页用同一组真实行级数据交叉验证。"""

import json
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import text

from shangmao.api.advisor_evidence_pack import (
    EvidencePack,
    bind_and_mask_text,
    register_tool_entries_into_pack,
)
from shangmao.api.advisor_harness import (
    EvidenceRegistry,
    _synthesize_conversational_tool_digest,
)
from shangmao.api.distill_routes import (
    _fallback_recommendation_exclusions,
    normalize_visit_cards_payload,
    resolve_recommendation_locks,
)
from shangmao.auth.viewer import ViewerContext
from shangmao.distill.quadrant_and_gaps import (
    _excluded_product_ids,
    _goods_returns,
    _net_margin_cents,
    _product_sales,
    _true_return_rate_pct,
    compute_distill_insights,
)
from shangmao.distill.visit_cards import query_store_visit_three_cards
from shangmao.reconcile.metrics import gross_profit_one_cents, net_sales_by_customer
from shangmao.targets.service import query_target_profit_overview
from tests.contract.test_credibility import END, NOV, START, _coverage, _return, _sale
from tests.contract.test_v2_wave1_finance import _seed_sales_world
from tests.contract.test_wo54_wave2b_finance_targets import _rep_period
from tests.contract.test_wo60_mcp_tools_rls_contract import _toolset

pytestmark = pytest.mark.contract
FIRST = date(2026, 11, 1)
LAST = date(2026, 11, 30)


def _store(s, t, n):
    return s.scalar(
        text("""
        INSERT INTO std_customers (tenant_id,name,customer_role)
        VALUES (:t,:name,'terminal') RETURNING customer_id
    """),
        {"t": t, "name": f"分店-{n}"},
    )


def _assign(s, t, b, *stores):
    for c in stores:
        s.execute(
            text("""INSERT INTO std_assignments
            (tenant_id,customer_id,rep_user_id,valid_from,assignment_source,import_batch_id)
            VALUES (:t,:c,'rep_a','2026-01-01','erp_master',:b)
            """),
            {"t": t, "b": b, "c": c},
        )


def _amounts(row):
    return row["net_sales_cents"], row["gross_profit_one_cents"]


def test_cumulative_half_cent_matches_whole_ledger(seed, as_role, tmp_path):
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        b, c, p, _ = _seed_sales_world(s, t)
        stores = [c] + [_store(s, t, n) for n in range(1, 20)]
        for i, store in enumerate(stores):
            _sale(s, t, b, store, p, f"half-{i}", qty=Decimal("0.5"), price=101, cost=80)
        _coverage(s, t, b)
    with as_role(t, "boss", "boss") as s:
        ledger = net_sales_by_customer(s, t, START, END)
        assert list(ledger.values()) == [51, 50] * 10
        assert gross_profit_one_cents(s, t, START, END) == (210, 0, 0)
    cli = _toolset(t, "boss", tmp_path)
    assert _amounts(cli.get_company_overview(**NOV)["data"]["kpi"]) == (1010, 210)
    for dim in ("sku", "store", "customer_all", "region"):
        for sort, n in (
            ("highest_profit_cents", 100),
            ("highest_loss_cents", 7),
            ("lowest_margin_pct", 1),
        ):
            d = cli.get_profit_and_loss_ranking(**NOV, entity_dim=dim, top_n=n, sort_by=sort)[
                "data"
            ]
            assert _amounts(d["summary"]) == (1010, 210)
            if dim in ("store", "customer_all"):
                assert d["population_summary"]["total_active_entities"] == 20
                assert len(d["items"]) == min(20, n)
                for i in d["items"]:
                    net = ledger[i["customer_name"]]
                    assert _amounts(i) == (net, net - 40)
            if n == 100 and dim == "store":
                pages = [
                    row
                    for offset in range(0, 20, 6)
                    for row in cli._profit_and_loss_page(
                        **NOV, entity_dim=dim, top_n=6, sort_by=sort, offset=offset
                    )["data"]["items"]
                ]
                assert pages == d["items"]
            if n == 100:
                assert tuple(map(sum, zip(*map(_amounts, d["items"]), strict=True))) == (1010, 210)


@pytest.mark.parametrize("dim", ["store", "customer_all", "region", "sku"])
@pytest.mark.parametrize("returns_known", [True, False])
def test_pending_cost_or_unknown_returns_not_verified(seed, tmp_path, dim, returns_known):
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        b, c, p, _ = _seed_sales_world(s, t)
        _sale(s, t, b, c, p, "loss", price=500)
        _sale(s, t, b, c, p, "incomplete", price=3000, cost=None)
        if returns_known:
            _coverage(s, t, b)
    response = _toolset(t, "boss", tmp_path).get_profit_and_loss_ranking(**NOV, entity_dim=dim)
    d = response["data"]
    pop = d["population_summary"]
    assert (
        pop["cost_verified_entities"],
        pop["loss_making_count"],
        pop["profitable_count"],
        pop["breakeven_zero_count"],
        pop.get("pending_count"),
    ) == (0, 0, 0, 0, 1)
    assert pop["partial_cost_count"] == int(returns_known)
    assert pop["pending_return_coverage_count"] == int(not returns_known)
    (item,) = d["items"]
    for row in (d["summary"], item):
        assert _amounts(row) == (3500 if returns_known else None, None)
        assert row["gross_margin_one_pct"] is None
        assert row["missing_cost_rows"] == 1
        assert row["verified_partial_gp1_cents"] == (-100 if returns_known else None)
        assert row["missing_cost_revenue_cents"] == (3000 if returns_known else None)
    digest = _synthesize_conversational_tool_digest(
        [("get_profit_and_loss_ranking", response, ())], {}, "boss"
    )
    assert ("部分缺成本 1" if returns_known else "售后待核 1") in digest
    assert "亏钱 0" not in digest


@pytest.mark.parametrize("case", ["zero", "rate", "reverse", "missing_source"])
def test_return_threshold_and_fallback(seed, as_role, case):
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        b, c, p, _ = _seed_sales_world(s, t)
        _sale(s, t, b, c, p, "sale", qty=10, cost=0 if case == "zero" else 600)
        if case != "zero":
            rid = _return(
                s, t, b, c, p, "ret", "sale", "2026-11-09", qty=1 if case == "missing_source" else 3
            )
            if case == "reverse":
                r2 = _return(s, t, b, c, p, "red", "sale", "2026-11-10", qty=3)
                s.execute(
                    text(
                        "UPDATE std_returns SET is_reversal=true,original_doc_id=:o "
                        "WHERE return_id=:r"
                    ),
                    {"o": rid, "r": r2},
                )
            if case == "missing_source":
                s.execute(
                    text("UPDATE std_return_lines SET source_line_id=NULL WHERE return_id=:r"),
                    {"r": rid},
                )
        _coverage(s, t, b)
    with as_role(t, "boss", "boss") as s:
        sales = _product_sales(s, t, FIRST, LAST)
        returns = _goods_returns(s, t, FIRST, LAST, True)
        expected_rate = {"zero": 0, "rate": 30, "reverse": 0, "missing_source": 10}[case]
        assert _true_return_rate_pct(sales[p], returns.get(p, {})) == expected_rate
        fallback, _ = _fallback_recommendation_exclusions(
            s, t, period_start=FIRST, period_end=LAST, as_of_date=LAST
        )
        assert (p in fallback) == (case != "reverse")
        assert (p in _excluded_product_ids(sales, returns, True)) == (case != "reverse")


@pytest.mark.parametrize(("cost", "label"), [(600, "负毛利"), (0, "成本待核")])
def test_loss_leader_reference_no_cost_in_sales_preview(seed, as_role, cost, label):
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        b, c, p, q = _seed_sales_world(s, t)
        s.execute(text("UPDATE std_products SET name='常规商品' WHERE product_id=:q"), {"q": q})
        c2 = _store(s, t, 2)
        _assign(s, t, b, c, c2)
        _sale(s, t, b, c, p, "loss-leader", qty=100, price=500, cost=cost)
        _sale(s, t, b, c2, q, "normal", cost=600)
        _coverage(s, t, b)
    period = _rep_period()
    with as_role(t, "rep_a", "sales") as s:
        assert s.scalar(text("SELECT current_user")) == "smb_sales"
        assert (
            s.scalar(
                text("""SELECT count(*) FROM pg_attribute
            WHERE attrelid='std_sales_order_lines'::regclass
            AND attname IN ('cost_amount_cents','unit_cost_cents')
            AND has_column_privilege(current_user,attrelid,attnum,'SELECT')""")
            )
            == 0
        )
        rep = query_target_profit_overview(s, ViewerContext(t, "rep_a", "sales", False), period)
        assert any(
            "标准商品" in row.missing_a_names and row.canonical_key == f"cust:{c2}"
            for row in rep.gap_stores
        )
        assert not any(
            word in rep.model_dump_json()
            for word in ("亏损", "成本", "毛利", "margin", "cost", "profit", "risk", "引流")
        )
    for role in ("boss", "finance", "admin"):
        with as_role(t, "manager", role) as s:
            viewer = ViewerContext(t, "manager", role, False)
            preview = query_target_profit_overview(s, viewer, period, preview_rep_id="rep_a")
            assert preview.model_dump(exclude={"view_mode"}) == rep.model_dump(
                exclude={"view_mode"}
            )
            company = query_target_profit_overview(s, viewer, period)
            warnings = company.model_dump().get("bestseller_risks", [])
            assert any(label in msg and "标准商品" in msg and "引流" in msg for msg in warnings)


@pytest.mark.parametrize(("cost", "expected"), [(1100, -400), (600, 1600)])
def test_actual_card_and_churn_independent(seed, as_role, cost, expected):
    t = seed.tenant_id
    first = date(2026, 9, 1)
    with seed.session() as s, s.begin():
        b, c, p, _ = _seed_sales_world(s, t)
        _assign(s, t, b, c)
        for i in range(5):
            _sale(
                s, t, b, c, p, f"line-{i}", cost=200 if i == 0 else cost, day=f"2026-10-{5 + i:02}"
            )
        _return(s, t, b, c, p, "RT-1", "line-0", "2026-10-15")
        _coverage(s, t, b, "2026-09-01")
    window = {"period_start": first, "period_end": LAST, "as_of_date": LAST}
    for role, user in [("boss", "manager"), ("sales", "rep_a")]:
        v = ViewerContext(t, user, role, False)
        with as_role(t, user, role) as s:
            if role == "boss":
                rows = compute_distill_insights(s, v, **window)["quadrants"]
                assert rows[0]["net_margin_cents"] == expected
                assert rows[0]["recommendation_excluded"] == (expected < 0)
                fallback, _ = _fallback_recommendation_exclusions(s, t, **window)
                assert (p in fallback) == (expected < 0)
            excluded, blocked = resolve_recommendation_locks(s, v, **window)
            assert (p in excluded) == (expected < 0)
            raw = query_store_visit_three_cards(
                s,
                v,
                customer_id=c,
                as_of_date=LAST,
                excluded_product_ids=excluded,
                blocked_customer_ids=blocked,
            )
            payload = normalize_visit_cards_payload(
                raw,
                as_of_date=LAST.isoformat(),
                customer_id=c,
                rep_filter=None,
                viewer_role=role,
                excluded_product_ids=excluded,
                blocked_customer_ids=blocked,
            )
            cards = [card["_ui"] for st in payload["stores"] for card in st["cards"]]
            assert any(card["card_kind"] == "store_churn" for card in cards)
            assert any(
                card["card_kind"] == "routine_replenish" and card["product_id"] == p
                for card in cards
            ) == (expected > 0)


def test_partial_package_return_uses_source_base_cost(seed, as_role):
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        b, c, p, _ = _seed_sales_world(s, t)
        order = _sale(s, t, b, c, p, "box", qty=2, price=1000, cost=None)
        s.execute(
            text("""UPDATE std_sales_order_lines
            SET base_qty=20, cost_amount_cents=1200, trade_unit='箱'
            WHERE order_id=:order"""),
            {"order": order},
        )
        ret = _return(s, t, b, c, p, "two", "box", "2026-11-11", qty=2)
        s.execute(
            text("""UPDATE std_return_lines SET trade_unit_price_cents=100
            WHERE return_id=:ret"""),
            {"ret": ret},
        )
        _coverage(s, t, b)
    with as_role(t, "boss", "boss") as s:
        sales = _product_sales(s, t, FIRST, LAST)
        returns = _goods_returns(s, t, FIRST, LAST, True)
        assert returns[p]["return_cost_cents"] == 120
        assert (
            _net_margin_cents(sales[p], returns[p])
            == gross_profit_one_cents(s, t, START, END)[0]
            == 720
        )


@pytest.mark.parametrize(
    ("qty", "rev", "ret"),
    [("0.4", "0", "0"), ("0.5", "0.5", "0"), ("1.5", "0.5", "0.25"), ("1.5", "0", "0.5")],
)
def test_fractional_returns_and_reversals(seed, as_role, tmp_path, qty, rev, ret):
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        b, c, p, _ = _seed_sales_world(s, t)
        for n, store in enumerate([c, _store(s, t, 1), _store(s, t, 2)]):
            o = _sale(s, t, b, store, p, f"doc{n}", price=1001, cost=600, qty=Decimal(qty))
            if Decimal(rev):
                _sale(s, t, b, store, p, f"rev{n}", price=1001, cost=600, qty=Decimal(rev), rev=o)
            if Decimal(ret):
                _return(s, t, b, store, p, f"ret{n}", f"doc{n}", "2026-11-11", qty=Decimal(ret))
        _coverage(s, t, b)
    with as_role(t, "boss", "boss") as s:
        net = net_sales_by_customer(s, t, START, END)
        profit = gross_profit_one_cents(s, t, START, END)[0]
    cli = _toolset(t, "boss", tmp_path)
    for dim in ("store", "sku", "region"):
        d = cli.get_profit_and_loss_ranking(**NOV, entity_dim=dim)["data"]
        assert _amounts(d["summary"]) == (sum(net.values()), profit)
        if dim == "store":
            assert {i["customer_name"]: i["net_sales_cents"] for i in d["items"]} == net


def test_population_evidence_is_specific():
    registry = EvidenceRegistry("synthetic", "boss", "manager")
    pack = EvidencePack()
    pop = {
        "entity_dim": "store",
        "partial_cost_count": 3,
        "pending_return_coverage_count": 8,
        "pending_cost_only_count": 1,
        "pending_count": 12,
    }
    payload = {"data": {"population_summary": pop}}
    prev_len = len(registry.entries)
    registry.register_projection(
        "get_profit_and_loss_ranking",
        json.dumps(payload),
        {**NOV, "entity_dim": "store"},
    )
    register_tool_entries_into_pack(
        pack,
        tool_name="get_profit_and_loss_ranking",
        payload=payload,
        new_entries=registry.entries[prev_len:],
    )
    for field, phrase in [
        ("partial_cost_count", "部分缺成本 3 家门店"),
        ("pending_return_coverage_count", "售后待核 8 家门店"),
        ("pending_count", "盈亏待核合计 12 家门店"),
    ]:
        res = bind_and_mask_text(phrase, pack)
        assert res.masked_count == 0, phrase
        assert any(path.endswith(field) for _eid, path, _mk in res.matched_values)
    # 明确引用证据包中不存在的数值必须被原位遮蔽（不再依赖脆弱中文别名表猜字段）
    bad_res = bind_and_mask_text("售后待核 99 家门店", pack)
    assert bad_res.masked_count == 1
    assert "99" not in bad_res.text
    assert "〔待核〕" in bad_res.text


def test_mixed_region_and_store_partition(seed, tmp_path):
    from tests.contract.test_wo62_mcp_tools_contract import _PERIOD, _seed_store_loss_population

    t = _seed_store_loss_population(seed)
    cli = _toolset(t, "boss", tmp_path)
    for dim, expected in (("region", (0, 0, 1, 1)), ("store", (5, 3, 0, 1))):
        d = cli.get_profit_and_loss_ranking(**_PERIOD, entity_dim=dim, top_n=10)["data"]
        summary = d["population_summary"]
        assert (
            tuple(
                summary[k]
                for k in (
                    "profitable_count",
                    "loss_making_count",
                    "breakeven_zero_count",
                    "pending_count",
                )
            )
            == expected
        )
        assert sum(expected) == summary["total_active_entities"]
        if dim == "region":
            rows = {r["region_name"]: r for r in d["items"]}
            east = rows["东线"]
            assert east["gross_profit_one_cents"] is None
            assert east["verified_partial_gp1_cents"] == 2000
            assert east["missing_cost_revenue_cents"] == 1000
            assert rows["西线"]["gross_profit_one_cents"] == 0
        else:
            assert summary["isolated_wholesale_count"] == 2


@pytest.mark.parametrize("linked", [True, False])
def test_rebate_excluded_real_return_needs_source_line(seed, as_role, linked):
    from tests.contract import test_wo58_track_b_engine_contract as base

    t = seed.tenant_id
    with seed.session() as s, s.begin():
        bid = base._batch(s, t)
        pid = base._product(s, t, "冰红茶", 500)
        c = base._customer(s, t, "城东便利店", "便利店")
        oid = base._order(s, t, bid, c, "2026-10-05", base._ROUTE, "SO-1")
        base._line(s, t, oid, pid, 10, 1000, 500)
        for n, kind, qty in ((1, "goods_return", 2), (2, "rebate_discount", 50)):
            rid = base._return(s, t, bid, c, f"2026-11-0{n}", kind, f"RT-{n}")
            base._return_line(s, t, rid, pid, qty, 1000)
            if linked and n == 1:
                s.execute(
                    text("""UPDATE std_return_lines SET source_line_id=
                (SELECT line_id FROM std_sales_order_lines WHERE order_id=:order)
                WHERE return_id=:ret"""),
                    {"order": oid, "ret": rid},
                )
    with as_role(t, "manager", "boss") as s:
        window = {
            "period_start": date(2026, 10, 1),
            "period_end": LAST,
            "as_of_date": date(2026, 12, 15),
        }
        q = compute_distill_insights(s, ViewerContext(t, "manager", "boss", False), **window)[
            "quadrants"
        ][0]
        assert q["true_return_rate_pct"] == 20
        assert q["net_margin_cents"] == (4000 if linked else None)
        if not linked:
            assert q["quadrant"] == "unverified_cost"
        # 11 月短窗只退未销，仍须锁定。把短窗起点移到原销售日之前，再单独验证原行。
        assert q["recommendation_excluded"] is True
        window["period_end"] = date(2026, 11, 3)
        q2 = compute_distill_insights(s, ViewerContext(t, "manager", "boss", False), **window)[
            "quadrants"
        ][0]
        assert q2["recommendation_excluded"] is (not linked)


def test_top_five_and_finance_only_risks(seed, as_role, tmp_path):
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        b, c, p, _ = _seed_sales_world(s, t)
        c2 = _store(s, t, 2)
        _assign(s, t, b, c, c2)
        _sale(s, t, b, c, p, "loss", qty=100, price=500, cost=600)
        for idx in range(2, 7):
            pid = s.scalar(
                text("""INSERT INTO std_products(tenant_id,sku,name,base_category)
                VALUES(:t,:sku,:name,'饮品') RETURNING product_id"""),
                {"t": t, "sku": f"ITEM-{idx}", "name": f"商品{idx}"},
            )
            _sale(
                s,
                t,
                b,
                c,
                pid,
                f"next-{idx}",
                qty=10 - idx,
                price=1000,
                cost=0 if idx == 6 else 600,
            )
        _coverage(s, t, b)
    with as_role(t, "rep_a", "sales") as s:
        rep = query_target_profit_overview(
            s, ViewerContext(t, "rep_a", "sales", False), _rep_period()
        )
        row = next(g for g in rep.gap_stores if g.canonical_key == f"cust:{c2}")
        assert row.missing_a_count == 5
        assert row.missing_a_names == ["标准商品", "商品2", "商品3"]
    payload = _toolset(t, "boss", tmp_path).get_target_and_rebate_progress(
        **NOV, as_of_date="2026-11-30"
    )
    warnings = payload["data"]["target_profit"]["bestseller_risks"]
    assert all("商品6" not in msg for msg in warnings)
    for role in ("boss", "sales", "ops", "scm"):
        reply = _synthesize_conversational_tool_digest(
            [("get_target_and_rebate_progress", payload, ())], {}, role
        )
        assert ("标准商品" in reply and "引流" in reply) == (role == "boss")
