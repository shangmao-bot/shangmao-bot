"""品牌返利、业务员核验与进度展示的独立边界。"""

from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import text

from shangmao.api.distill_routes import build_distill_insights
from shangmao.auth.viewer import ViewerContext
from shangmao.distill.visit_cards import compute_rep_anti_gaming_summary, submit_visit_card_feedback
from shangmao.finance.rebate_tier_tracker import (
    BrandRebateProtocol,
    RebateTierStep,
    evaluate_brand_rebate_tiers_db,
)
from shangmao.targets.calc import compute_pace_metrics
from shangmao.targets.models import (
    BrandPlanUpsertRequest,
    RepGoalUpsertRequest,
    classify_target_period,
)
from shangmao.targets.security import scan_target_payload_leaks
from shangmao.targets.service import (
    query_sales_my_targets,
    query_target_profit_overview,
    upsert_brand_plan,
    upsert_rep_goal,
)
from tests.contract.test_credibility import _coverage, _return, _sale, _seed_sales_world
from tests.contract.test_credibility_profit import _assign, _store

pytestmark = pytest.mark.contract


def _rebate(s, t, basis="erp_net_sales"):
    proto = BrandRebateProtocol(
        brand="cat:饮品",
        period="2026-11",
        written_protocol_ref="SYN-1",
        valid_from=date(2026, 11, 1),
        valid_to=date(2026, 11, 30),
        protocol_basis=basis,
        tiers=(RebateTierStep(9000, Decimal("0.05")),),
    )
    return evaluate_brand_rebate_tiers_db(s, t, protocols=[proto], as_of_date=date(2026, 11, 30))[0]


def _header(s, t, b, c):
    return s.scalar(
        text("""INSERT INTO std_returns
        (tenant_id,doc_no,business_date,posted_at,customer_id,batch_id,return_kind,header_return_amount_cents)
        VALUES(:t,'RET','2026-11-09','2026-11-10',:c,:b,'goods_return',4000)
        RETURNING return_id"""),
        {"t": t, "b": b, "c": c},
    )


@pytest.mark.parametrize("has_header", [False, True])
def test_rebate_crossing_unresolved_threshold(seed, as_role, has_header):
    t = seed.tenant_id
    with seed.session() as s:
        b, c, p, _ = _seed_sales_world(s, t)
        _sale(s, t, b, c, p, "A", qty=10)
        if has_header:
            _coverage(s, t, b)
            _header(s, t, b, c)
        s.commit()
    with as_role(t, "boss", "boss") as s:
        r = _rebate(s, t)
        assert r.status == "pending_verification", (
            r.status,
            r.achieved_cents,
            r.current_accrued_rebate_cents,
        )
        assert r.reference_only
        assert r.current_accrued_rebate_cents is None
        assert r.achieved_cents is None
        assert "已达" not in r.recommendation
        if has_header:
            assert r.sales_range_cents == (6000, 10000)
            assert r.rebate_range_cents == (0, 500)


D = date(2026, 11, 5)


def _feedback(s, t, c, p, day=D):
    return submit_visit_card_feedback(
        s,
        ViewerContext(tenant_id=t, user_id="rep_a", role="sales", is_demo=False),
        customer_id=c,
        product_id=p,
        card_kind="routine_replenish",
        feedback_code="stock_plenty",
        as_of_date=day,
    )


def _summary(s, t, day):
    return compute_rep_anti_gaming_summary(s, t, as_of_date=day)[0]


@pytest.mark.parametrize("day", [D, date(2026, 11, 9)])
def test_another_sku_never_falsifies_stock(seed, as_role, day):
    t = seed.tenant_id
    with seed.session() as s:
        b, c, p, q = _seed_sales_world(s, t)
        _assign(s, t, b, c)
        s.commit()
    with as_role(t, "rep_a", "sales") as s:
        _feedback(s, t, c, p)
    with as_role(t, "boss", "boss") as s:
        before = _summary(s, t, D)
        assert not before["anti_gaming_downgraded"]
    with seed.session() as s:
        _sale(s, t, b, c, q, "B")
        s.commit()
    with as_role(t, "boss", "boss") as s:
        row = _summary(s, t, day)
        assert row["contradicted_stock_plenty_count"] == 0, row
        assert not row["anti_gaming_downgraded"]
        assert row["other_product_clue_count"] == int(day > D)
        if day == D:
            assert row == before


def test_99500_is_still_short():
    pace = compute_pace_metrics(
        target_cents=10000000, actual_cents=9950000, remaining_days=0, recent_7d_daily_cents=None
    )
    pct, gap, _, hint = pace
    assert pct == 99, (pct, gap, hint)
    assert gap == 50000
    assert hint == "missed"
    assert not pace.achieved


@pytest.mark.parametrize(
    "case", ["normal", "threshold", "reversed", "detail", "other", "purchase", "later"]
)
def test_rebate_ownership_and_cutoff(seed, as_role, case):
    t = seed.tenant_id
    with seed.session() as s:
        b, c, p, q = _seed_sales_world(s, t)
        s.execute(
            text("UPDATE std_products SET base_category='水果' WHERE product_id=:q"), {"q": q}
        )
        _sale(s, t, b, c, p, "A", qty=9 if case == "threshold" else 10)
        _coverage(s, t, b)
        if case in ("detail", "other", "purchase", "reversed", "later"):
            rid = _header(s, t, b, c)
        if case == "other":
            _sale(s, t, b, c, q, "B", qty=6)
        if case in ("reversed", "later"):
            s.execute(
                text("""INSERT INTO std_returns
                (tenant_id,doc_no,business_date,posted_at,customer_id,batch_id,
                 is_reversal,original_doc_id,header_return_amount_cents)
                VALUES(:t,'RET-R',:day,CAST(:day AS date),:c,:b,true,:r,4000)"""),
                {
                    "t": t,
                    "day": "2026-12-02" if case == "later" else "2026-11-22",
                    "c": c,
                    "b": b,
                    "r": rid,
                },
            )
        s.commit()
    if case in ("detail", "other"):
        with as_role(t, "fin", "finance") as s:
            pending = _rebate(s, t)
            assert pending.unallocated_return_docs == ("RET",)
            assert not pending.enabled
        with seed.session() as s:
            s.execute(
                text("""INSERT INTO std_return_lines
                (tenant_id,return_id,product_id,trade_unit,trade_qty,trade_unit_price_cents,
                 base_unit,base_qty,source_line_id)
                SELECT :t,:r,l.product_id,'件',4,1000,'件',4,l.line_id
                FROM std_sales_order_lines l JOIN std_sales_orders o USING(order_id)
                WHERE o.tenant_id=:t AND o.doc_no=:doc"""),
                {"t": t, "r": rid, "doc": "A" if case == "detail" else "B"},
            )
            s.commit()
    with as_role(t, "fin", "finance") as s:
        if case == "purchase":
            result = _rebate(s, t, "erp_net_purchase")
            assert not result.reference_only
            assert result.achieved_cents == 0
            assert result.sales_range_cents is None
        elif case == "later":
            assert _rebate(s, t).sales_range_cents == (6000, 10000)
        else:
            r = _rebate(s, t)
            assert r.reference_only
            assert r.status == "reference_only_sales_basis"
            assert not r.eligible_candidates
            assert "无需" not in r.recommendation
            expected = {"detail": 6000, "threshold": 9000}.get(case, 10000)
            assert r.achieved_cents == expected
            assert r.current_accrued_rebate_cents == (expected // 20 if expected >= 9000 else 0)
            assert r.gap_cents == max(0, 9000 - expected)


@pytest.mark.parametrize(
    "case",
    [
        "same",
        "partial",
        "repeat",
        "two",
        "no_product",
        "gift",
        "cancel",
        "zero",
        "header_cancel",
        "future_cancel",
        "hq",
        "another_store",
        "returns",
        "week",
        "late",
        "pack",
        "other_unit",
    ],
)
def test_net_purchase_controls(seed, as_role, case):
    t = seed.tenant_id
    with seed.session() as s:
        b, c, p, _ = _seed_sales_world(s, t)
        second = _store(s, t, "乙")
        _assign(s, t, b, c, second)
        _sale(s, t, b, c, p, "HISTORY", day="2026-11-01")
        s.commit()
    with as_role(t, "rep_a", "sales") as s:
        _feedback(s, t, c, None if case == "no_product" else p)
        if case in ("two", "repeat"):
            _feedback(s, t, c, p, day=date(2026, 11, 6) if case == "two" else D)
    with seed.session() as s:
        day = {"late": "2026-11-13", "week": "2026-11-12"}.get(case, "2026-11-07")
        oid = _sale(
            s,
            t,
            b,
            second if case == "hq" else c,
            p,
            "NEW",
            qty=2,
            price=0 if case == "zero" else 1000,
            day=day,
        )
        if case in ("hq", "another_store"):
            s.execute(
                text("UPDATE std_sales_orders SET delivery_store_id=:store WHERE order_id=:o"),
                {"o": oid, "store": c if case == "hq" else second},
            )
        if case in ("gift", "pack", "other_unit"):
            s.execute(
                text("""UPDATE std_sales_order_lines SET is_free_gift=:gift,
                base_unit=:unit,trade_unit='箱',base_qty=24 WHERE order_id=:o"""),
                {
                    "gift": case == "gift",
                    "unit": "公斤" if case == "other_unit" else "件",
                    "o": oid,
                },
            )
        if case in ("cancel", "partial", "future_cancel"):
            _sale(
                s,
                t,
                b,
                c,
                p,
                "REV",
                qty=1 if case == "partial" else 2,
                rev=oid,
                day="2026-11-15" if case == "future_cancel" else "2026-11-10",
            )
        if case == "returns":
            _return(s, t, b, c, p, "RT", "NEW", "2026-11-10", qty=2)
        if case == "header_cancel":
            s.execute(
                text("""INSERT INTO std_sales_orders
                  (tenant_id,doc_no,business_date,posted_at,billing_customer_id,
                   delivery_store_id,is_reversal,original_doc_id,batch_id)
                  VALUES(:t,'HEAD','2026-11-10','2026-11-10',:c,:c,true,:o,:b)"""),
                {"t": t, "c": c, "o": oid, "b": b},
            )
        s.commit()
    with as_role(t, "boss", "boss") as s:
        row = _summary(s, t, date(2026, 11, 14))
        expected = int(
            case in ("same", "partial", "repeat", "future_cancel", "hq", "week", "pack")
        ) + 2 * int(case == "two")
        assert row["contradicted_stock_plenty_count"] == expected, row
        assert row["anti_gaming_downgraded"] == bool(expected)
        assert row["unscoped_stock_plenty_count"] == int(case == "no_product")
        assert row["unknown_pack_count"] == int(case == "other_unit")
        if case == "future_cancel":
            assert _summary(s, t, date(2026, 11, 15))["contradicted_stock_plenty_count"] == 0
        if case == "same":
            payload = build_distill_insights(
                s,
                ViewerContext(tenant_id=t, user_id="boss", role="boss", is_demo=False),
                period_start=date(2026, 11, 1),
                period_end=date(2026, 11, 6),
                as_of_date=D,
            )
            ag = payload["anti_gaming"]
            assert ag["as_of_date"] == str(D)
            assert ag["reps"][0]["_ui"]["contradicted_stock_plenty_count"] == 0


@pytest.mark.parametrize("basis", ["confirmed_purchase", "net_sales"])
@pytest.mark.parametrize("actual", [9949900, 9950000, 9999999, 10000000, 10000001, 0])
def test_progress_in_sales_preview_team_and_overview(seed, as_role, basis, actual):
    t = seed.tenant_id
    target = 10000000
    with seed.session() as s:
        b, c, p, _ = _seed_sales_world(s, t)
        _coverage(s, t, b)
        _assign(s, t, b, c)
        if actual:
            _sale(s, t, b, c, p, "T", price=actual)
            po = s.scalar(
                text("""INSERT INTO std_purchase_orders
                (tenant_id,doc_no,business_date,posted_at,supplier_name,po_status,batch_id)
                VALUES(:t,'PO','2026-11-10','2026-11-10','合成','confirmed',:b)
                RETURNING po_id"""),
                {"t": t, "b": b},
            )
            s.execute(
                text("""INSERT INTO std_purchase_order_lines
                (tenant_id,po_id,product_id,trade_unit,trade_qty,trade_unit_price_cents,
                 base_unit,base_qty) VALUES(:t,:po,:p,'件',1,:price,'件',1)"""),
                {"t": t, "p": p, "po": po, "price": actual},
            )
        s.commit()
    period = classify_target_period(
        period_start="2026-11-01",
        period_end="2026-12-01",
        as_of_date="2026-11-30",
        today_sh=date(2026, 12, 2),
    )
    boss = ViewerContext(t, "boss", "boss", False)
    with as_role(t, "boss", "boss") as s:
        upsert_rep_goal(
            s,
            boss,
            RepGoalUpsertRequest(
                period="2026-11", rep_user_id="rep_a", net_sales_target_cents=target
            ),
        )
        upsert_brand_plan(
            s,
            boss,
            BrandPlanUpsertRequest(
                period="2026-11",
                brand_key="cat:饮品",
                brand_display="饮品",
                target_basis=basis,
                target_amount_cents=target,
                std_front_gm_bps=2000,
            ),
        )
    with as_role(t, "rep_a", "sales") as s:
        own = query_sales_my_targets(s, ViewerContext(t, "rep_a", "sales", False), period)
        assert scan_target_payload_leaks(own.model_dump(), "sales") == []
    with as_role(t, "boss", "boss") as s:
        prev = query_sales_my_targets(s, boss, period, preview_rep_id="rep_a")
        assert own.model_dump(exclude={"view_mode"}) == prev.model_dump(exclude={"view_mode"})
        overview = query_target_profit_overview(s, boss, period)
        prefix = "purchase" if basis == "confirmed_purchase" else "net_sales"
        assert overview.kpi[prefix + "_achieved"] is (actual >= target)
        assert overview.kpi[prefix + "_completion_pct"] == actual * 100 // target
        assert own.goals[0].remaining_cents == max(0, target - actual)
        rows = [own.goals[0], overview.team_goals[0], overview.brands[0]]
    for role in ["scm", "ops"]:
        with as_role(t, role, role) as s:
            data = query_target_profit_overview(s, ViewerContext(t, role, role, False), period)
            assert not scan_target_payload_leaks(data.model_dump(), role)
            rows.append(data.brands[0])
    for row in rows:
        assert row.achieved is (actual >= target)
        assert row.completion_pct == actual * 100 // target
        assert row.pace_hint == ("normal" if actual >= target else "missed")


@pytest.mark.parametrize("amount", [8999, 9000, 9001])
def test_rebate_reference_stays_unconfirmed_below_at_and_over_first_step(seed, as_role, amount):
    t = seed.tenant_id
    with seed.session() as s:
        b, c, p, _ = _seed_sales_world(s, t)
        _sale(s, t, b, c, p, "POINT", price=amount)
        s.commit()
    with as_role(t, "fin", "finance") as s:
        r = _rebate(s, t)
        assert r.status == "pending_verification"
        assert not r.enabled
        assert r.reference_only
        assert r.known_sales_cents == amount
        assert r.current_accrued_rebate_cents is None
        assert r.gap_cents is None
        assert r.sales_range_cents == (None, amount)
        assert r.rebate_range_cents == (0, 0 if amount < 9000 else 450)
        assert "最高档" not in "".join(r.disclosures)
        # 首档以下已记商品实绩仍能供只读进度使用，不能当作最终结算值。
        assert r.achieved_cents == (amount if amount < 9000 else None)


def test_same_store_same_day_same_card_different_products_keep_falsification(seed, as_role):
    """同店同日同卡多商品反馈互不覆盖，同商品重复提交仍幂等。"""
    t = seed.tenant_id
    with seed.session() as s:
        b, c, p, q = _seed_sales_world(s, t)
        _assign(s, t, b, c)
        s.commit()
    with as_role(t, "rep_a", "sales") as s:
        v = ViewerContext(tenant_id=t, user_id="rep_a", role="sales", is_demo=False)
        submit_visit_card_feedback(
            s, v, customer_id=c, product_id=p, card_kind="routine_replenish",
            feedback_code="stock_plenty", as_of_date=D,
        )
        # 同店同日同卡另一商品提交反馈不得抹掉 p 的 stock_plenty
        submit_visit_card_feedback(
            s, v, customer_id=c, product_id=q, card_kind="routine_replenish",
            feedback_code="restock_now", as_of_date=D,
        )
        # 同一商品 q 重复连点仍幂等去重
        submit_visit_card_feedback(
            s, v, customer_id=c, product_id=q, card_kind="routine_replenish",
            feedback_code="restock_now", as_of_date=D,
        )
    with seed.session() as s:
        _sale(s, t, b, c, p, "P-BUY", day="2026-11-07")
        s.commit()
    with as_role(t, "boss", "boss") as s:
        row_day = _summary(s, t, D)
        assert row_day["total_feedback_count"] == 2
        assert row_day["muted_feedback_count"] == 1
        assert row_day["contradicted_stock_plenty_count"] == 0
        row_after = _summary(s, t, date(2026, 11, 9))
        assert row_after["contradicted_stock_plenty_count"] == 1
        assert row_after["anti_gaming_downgraded"] is True
