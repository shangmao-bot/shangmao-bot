"""WO-58 Track-B 引擎契约测试：0042 合流后全口径（业态分离、真退货拆分、雨季排噪、
应收拦截、一店三卡、防瞎点反作弊、跨租户反馈注入校验）。

本文件不再补齐/注入任何 DDL 或 RLS 策略（`0042` 已建好库与原生策略），也不再对全库
执行 `TRUNCATE`；每个测试用独立随机 `tenant_id`，主键全部用 `RETURNING` 拿自增 ID，
确保与 Track A 契约测试任意顺序合跑 100% 可重入、零跨文件冲突。
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.auth.viewer import ViewerContext, contains_sensitive_sales_keys
from shangmao.distill.quadrant_and_gaps import (
    compute_distill_insights,
    compute_recommendation_exclusions,
)
from shangmao.distill.visit_cards import (
    compute_rep_anti_gaming_summary,
    query_store_visit_three_cards,
    submit_visit_card_feedback,
)

pytestmark = pytest.mark.contract

_ROUTE = "城东社区片区"


def _tid() -> str:
    return f"t-wo58b-{uuid.uuid4().hex[:8]}"


def _viewer(tid: str, role: str) -> ViewerContext:
    return ViewerContext(tenant_id=tid, user_id=f"{role}-1", role=role, is_demo=False)


def _batch(db: Session, tid: str) -> int:
    return int(
        db.scalar(
            text(
                "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                " VALUES (:t, now(), 'wo58-test', :h) RETURNING batch_id"
            ),
            {"t": tid, "h": f"wo58-{uuid.uuid4().hex}"},
        )
    )


def _product(db: Session, tid: str, name: str, cost: int) -> int:
    return int(
        db.scalar(
            text(
                "INSERT INTO std_products (tenant_id, sku, name, base_category, unit_cost_cents)"
                " VALUES (:t, :sku, :name, '饮料', :cost) RETURNING product_id"
            ),
            {"t": tid, "sku": f"SKU-{uuid.uuid4().hex[:8]}", "name": name, "cost": cost},
        )
    )


def _customer(db: Session, tid: str, name: str, category_raw: str | None) -> int:
    return int(
        db.scalar(
            text(
                "INSERT INTO std_customers"
                " (tenant_id, name, customer_role, erp_category_raw)"
                " VALUES (:t, :name, 'terminal', :cat) RETURNING customer_id"
            ),
            {"t": tid, "name": name, "cat": category_raw},
        )
    )


def _order(
    db: Session, tid: str, bid: int, cid: int, d: str, route: str, doc: str
) -> int:
    return int(
        db.scalar(
            text(
                "INSERT INTO std_sales_orders (tenant_id, doc_no, business_date, posted_at,"
                " batch_id, billing_customer_id, order_status, route_name)"
                " VALUES (:t, :doc, :d, now(), :bid, :cid, 'confirmed', :route)"
                " RETURNING order_id"
            ),
            {"t": tid, "doc": doc, "d": d, "bid": bid, "cid": cid, "route": route},
        )
    )


def _line(
    db: Session, tid: str, oid: int, pid: int, qty: int, price: int, cost: int
) -> int:
    return int(
        db.scalar(
            text(
                "INSERT INTO std_sales_order_lines (tenant_id, order_id, product_id,"
                " trade_unit, trade_qty, trade_unit_price_cents, base_unit, base_qty,"
                " unit_cost_cents, cost_amount_cents, is_free_gift)"
                " VALUES (:t, :oid, :pid, '箱', :qty, :price, '箱', :qty, :cost, :cost_amt, FALSE)"
                " RETURNING line_id"
            ),
            {
                "t": tid,
                "oid": oid,
                "pid": pid,
                "qty": qty,
                "price": price,
                "cost": cost,
                "cost_amt": cost * qty,
            },
        )
    )


def _return(db: Session, tid: str, bid: int, cid: int, d: str, kind: str, doc: str) -> int:
    return int(
        db.scalar(
            text(
                "INSERT INTO std_returns (tenant_id, doc_no, business_date, posted_at,"
                " batch_id, customer_id, return_status, return_kind)"
                " VALUES (:t, :doc, :d, now(), :bid, :cid, 'confirmed', :kind)"
                " RETURNING return_id"
            ),
            {"t": tid, "doc": doc, "d": d, "bid": bid, "cid": cid, "kind": kind},
        )
    )


def _return_line(
    db: Session,
    tid: str,
    rid: int,
    pid: int,
    qty: int,
    price: int,
    *,
    source_line_id: int | None = None,
) -> None:
    db.execute(
        text(
            "INSERT INTO std_return_lines (tenant_id, return_id, product_id, trade_unit,"
            " trade_qty, trade_unit_price_cents, base_unit, base_qty, source_line_id)"
            " VALUES (:t, :rid, :pid, '箱', :qty, :price, '箱', :qty, :src_lid)"
        ),
        {"t": tid, "rid": rid, "pid": pid, "qty": qty, "price": price, "src_lid": source_line_id},
    )


def _assignment(db: Session, tid: str, cid: int, rep: str, bid: int) -> None:
    db.execute(
        text(
            "INSERT INTO std_assignments (tenant_id, customer_id, rep_user_id, valid_from,"
            " valid_to, assignment_source, product_line_id, import_batch_id)"
            " VALUES (:t, :cid, :rep, '2026-01-01', NULL, 'erp_master', 'ALL', :bid)"
        ),
        {"t": tid, "cid": cid, "rep": rep, "bid": bid},
    )


def test_return_kind_rebate_discount_not_counted_as_goods_return(admin_engine, as_role) -> None:
    tid = _tid()
    with Session(admin_engine) as db:
        bid = _batch(db, tid)
        pid = _product(db, tid, "冰红茶", 500)
        cid = _customer(db, tid, "城东便利店", "便利店")
        oid = _order(db, tid, bid, cid, "2026-11-01", _ROUTE, "SO-1")
        sale_lid = _line(db, tid, oid, pid, 10, 1000, 500)
        rid1 = _return(db, tid, bid, cid, "2026-11-05", "goods_return", "RT-1")
        _return_line(db, tid, rid1, pid, 2, 1000, source_line_id=sale_lid)
        rid2 = _return(db, tid, bid, cid, "2026-11-06", "rebate_discount", "RT-2")
        _return_line(db, tid, rid2, pid, 50, 1000)
        db.commit()

    viewer = _viewer(tid, "boss")
    with as_role(tid, "boss-1", "boss") as s:
        result = compute_distill_insights(
            s,
            viewer,
            period_start=date(2026, 10, 1),
            period_end=date(2026, 11, 30),
            as_of_date=date(2026, 12, 15),
        )

    q = result["quadrants"][0]
    # 仅 2 箱真退货计入：2 / (10 + 2) = 16.67% < 25%，不触发毒药隔离
    assert q["true_return_rate_pct"] < 25.0
    assert q["recommendation_excluded"] is False


def test_erp_category_smoke_separation_leave_one_out(admin_engine, as_role) -> None:
    tid = _tid()
    with Session(admin_engine) as db:
        bid = _batch(db, tid)
        pid = _product(db, tid, "冰红茶", 500)
        c1 = _customer(db, tid, "老王家烟酒", "烟酒店")
        c2 = _customer(db, tid, "老李家烟酒", "烟酒店")
        c3 = _customer(db, tid, "城东便利店", "便利店")
        c4 = _customer(db, tid, "城东小卖部", "便利店")
        oid1 = _order(db, tid, bid, c1, "2026-10-05", _ROUTE, "SO-1")
        _line(db, tid, oid1, pid, 5, 1000, 500)
        oid2 = _order(db, tid, bid, c2, "2026-10-06", _ROUTE, "SO-2")
        _line(db, tid, oid2, pid, 5, 1000, 500)
        # 便利店门店补片区归属（空单仅建立 route，不产生进销，避免无片区 None==None 假同群）
        _order(db, tid, bid, c3, "2026-10-07", _ROUTE, "SO-3")
        _order(db, tid, bid, c4, "2026-10-08", _ROUTE, "SO-4")
        db.commit()

    viewer = _viewer(tid, "boss")
    with as_role(tid, "boss-1", "boss") as s:
        result = compute_distill_insights(
            s,
            viewer,
            period_start=date(2026, 10, 1),
            period_end=date(2026, 11, 30),
            as_of_date=date(2026, 12, 15),
        )

    c3_gap = next(g for g in result["peer_gaps"] if g["customer_id"] == c3)
    assert c3_gap["category_group"] == "便利店"
    assert all(p["product_id"] != pid for p in c3_gap["gap_products"])


def test_rain_event_mutes_churn_into_muted_noise(admin_engine, as_role) -> None:
    tid = _tid()
    with Session(admin_engine) as db:
        bid = _batch(db, tid)
        pid = _product(db, tid, "冰红茶", 500)
        cid = _customer(db, tid, "城东便利店", "便利店")
        oid1 = _order(db, tid, bid, cid, "2026-06-01", _ROUTE, "SO-1")
        _line(db, tid, oid1, pid, 2, 1000, 500)
        oid2 = _order(db, tid, bid, cid, "2026-06-13", _ROUTE, "SO-2")
        _line(db, tid, oid2, pid, 2, 1000, 500)
        db.execute(
            text(
                "INSERT INTO distill_area_context_configs"
                " (tenant_id, area_key, county_adcode, festival_pack_code, rain_grace_enabled)"
                " VALUES (:t, :ak, '330100', 'east_central_monsoon', TRUE)"
            ),
            {"t": tid, "ak": _ROUTE},
        )
        db.execute(
            text(
                "INSERT INTO distill_rain_shock_events"
                " (tenant_id, county_adcode, start_date, end_date, rain_mm_sum, grace_days)"
                " VALUES (:t, '330100', '2026-06-20', '2026-06-28', 120, 5)"
            ),
            {"t": tid},
        )
        db.commit()

    viewer = _viewer(tid, "boss")
    with as_role(tid, "boss-1", "boss") as s:
        result = compute_distill_insights(
            s,
            viewer,
            period_start=date(2026, 6, 1),
            period_end=date(2026, 6, 30),
            as_of_date=date(2026, 6, 30),
        )

    c1 = next(t for t in result["store_triage"] if t["customer_id"] == cid)
    assert c1["triage_kind"] == "muted_noise"
    assert c1["noise_reason"] == "连续大雨物流顺延"


def test_ar_overdue_blocks_peer_gap_push(admin_engine, as_role) -> None:
    tid = _tid()
    with Session(admin_engine) as db:
        bid = _batch(db, tid)
        p1 = _product(db, tid, "冰红茶", 500)
        p2 = _product(db, tid, "果汁", 400)
        c1 = _customer(db, tid, "城东便利店", "便利店")
        c2 = _customer(db, tid, "城东小超市", "便利店")
        oid1 = _order(db, tid, bid, c1, "2026-10-05", _ROUTE, "SO-1")
        _line(db, tid, oid1, p1, 5, 1000, 500)
        _line(db, tid, oid1, p2, 3, 800, 400)
        oid2 = _order(db, tid, bid, c2, "2026-10-06", _ROUTE, "SO-2")
        _line(db, tid, oid2, p2, 3, 800, 400)
        db.execute(
            text(
                "INSERT INTO std_ar_snapshots"
                " (tenant_id, snapshot_date, customer_id, balance_cents,"
                " overdue_1_30_cents, overdue_31_60_cents, overdue_61_plus_cents,"
                " overdue_unknown_cents, overdue_source)"
                " VALUES (:t, '2026-12-01', :cid, 50000, 50000, 0, 0, 0, 'erp_native')"
            ),
            {"t": tid, "cid": c2},
        )
        db.commit()

    viewer = _viewer(tid, "boss")
    with as_role(tid, "boss-1", "boss") as s:
        result = compute_distill_insights(
            s,
            viewer,
            period_start=date(2026, 10, 1),
            period_end=date(2026, 11, 30),
            as_of_date=date(2026, 12, 15),
        )

    c2_gap = next(g for g in result["peer_gaps"] if g["customer_id"] == c2)
    assert c2_gap["gap_products"] == []
    assert c2_gap["credit_guard_label"] == "有逾期欠款，暂缓强推"


def test_recent_window_loss_union_locks_recommendation(admin_engine, as_role) -> None:
    """近 30 天由盈转亏单品：90 天总账仍正毛利，也必须并入禁推池且手机端绝不推荐。"""
    tid = _tid()
    as_of = date(2026, 12, 15)
    with Session(admin_engine) as db:
        bid = _batch(db, tid)
        p_loss = _product(db, tid, "冰红茶", 500)
        p_good = _product(db, tid, "果汁", 400)
        c1 = _customer(db, tid, "城东便利店", "便利店")
        c2 = _customer(db, tid, "城东小超市", "便利店")
        c3 = _customer(db, tid, "城东目标店", "便利店")
        # 目标店补片区归属（空单仅建立 route，不产生进销）
        _order(db, tid, bid, c3, "2026-10-01", _ROUTE, "SO-0")
        # 早期盈利（60~80 天前），两店都在进
        o1 = _order(db, tid, bid, c1, "2026-10-01", _ROUTE, "SO-1")
        _line(db, tid, o1, p_loss, 10, 1000, 500)
        o2 = _order(db, tid, bid, c2, "2026-10-05", _ROUTE, "SO-2")
        _line(db, tid, o2, p_loss, 10, 1000, 500)
        # 近 15 天降价仍按原成本出货 → 由盈转亏
        o3 = _order(db, tid, bid, c1, "2026-12-01", _ROUTE, "SO-3")
        _line(db, tid, o3, p_loss, 10, 400, 500)
        # 好品：仅早期盈利，两店都在进 → c3 应被正常推荐
        o4 = _order(db, tid, bid, c1, "2026-10-10", _ROUTE, "SO-4")
        _line(db, tid, o4, p_good, 10, 800, 400)
        o5 = _order(db, tid, bid, c2, "2026-10-12", _ROUTE, "SO-5")
        _line(db, tid, o5, p_good, 10, 800, 400)
        db.commit()

    viewer = _viewer(tid, "boss")
    with as_role(tid, "boss-1", "boss") as s:
        excluded, _blocked = compute_recommendation_exclusions(
            s,
            tid,
            period_start=as_of - timedelta(days=90),
            period_end=as_of,
            as_of_date=as_of,
        )
        assert p_loss in excluded
        assert p_good not in excluded

        cards = query_store_visit_three_cards(s, viewer, as_of_date=as_of)

    all_pids = {pid for c in cards["cards"] for pid in (c.get("product_ids") or [])}
    assert p_loss not in all_pids
    c3_cards = [c for c in cards["cards"] if c["customer_id"] == c3]
    assert c3_cards
    c3_pids = {pid for c in c3_cards for pid in (c.get("product_ids") or [])}
    assert p_good in c3_pids


def test_visit_cards_feedback_and_anti_gaming(admin_engine, as_role) -> None:
    tid = _tid()
    with Session(admin_engine) as db:
        bid = _batch(db, tid)
        p1 = _product(db, tid, "冰红茶", 500)
        p2 = _product(db, tid, "果汁", 400)
        c1 = _customer(db, tid, "城东便利店", "便利店")
        c2 = _customer(db, tid, "城东小超市", "便利店")
        oid1 = _order(db, tid, bid, c1, "2026-08-01", _ROUTE, "SO-1")
        _line(db, tid, oid1, p1, 3, 1000, 500)
        oid2 = _order(db, tid, bid, c1, "2026-08-13", _ROUTE, "SO-2")
        _line(db, tid, oid2, p1, 3, 1000, 500)
        oid3 = _order(db, tid, bid, c2, "2026-10-01", _ROUTE, "SO-3")
        _line(db, tid, oid3, p1, 4, 1000, 500)
        oid4 = _order(db, tid, bid, c2, "2026-10-10", _ROUTE, "SO-4")
        _line(db, tid, oid4, p2, 4, 800, 400)
        db.commit()

    viewer = _viewer(tid, "boss")
    with as_role(tid, "boss-1", "boss") as s:
        cards = query_store_visit_three_cards(s, viewer, as_of_date=date(2026, 12, 15))
        assert contains_sensitive_sales_keys(cards) == []
        c1_cards = [c for c in cards["cards"] if c["customer_id"] == c1]
        assert len(c1_cards) <= 3
        kinds = {c["card_kind"] for c in c1_cards}
        assert "store_churn" in kinds
        for c in c1_cards:
            assert len(c["feedback_options"]) == 5
            assert c["opening_pitch"]
            assert c["basis_text"]

        # 防瞎点：同一员当日 4 个不同 (customer, card_kind) 组合，3 stock_plenty + 1 restock_now
        combos = [(c1, "store_churn"), (c1, "peer_gap"), (c2, "store_churn"), (c2, "peer_gap")]
        for cid, kind in combos[:3]:
            submit_visit_card_feedback(
                s, viewer, customer_id=cid, product_id=p1, card_kind=kind,
                feedback_code="stock_plenty", as_of_date=date(2026, 12, 15),
            )
        submit_visit_card_feedback(
            s, viewer, customer_id=combos[3][0], product_id=p1, card_kind=combos[3][1],
            feedback_code="restock_now", as_of_date=date(2026, 12, 15),
        )
        summary = compute_rep_anti_gaming_summary(s, tid, as_of_date=date(2026, 12, 15))
        row = next(r for r in summary if r["rep_user_id"] == viewer.user_id)
        assert row["total_feedback_count"] == 4
        assert row["day_count"] == 4
        assert row["muted_feedback_count"] == 3
        assert row["suppress_count"] == 3
        assert row["muted_feedback_ratio"] == 0.75
        assert row["suppress_ratio"] == 0.75
        assert row["anti_gaming_downgraded"] is True

        # 同一门店同一卡重复连点 restock_now 不稀释占比（幂等去重）
        for _ in range(5):
            submit_visit_card_feedback(
                s, viewer, customer_id=combos[3][0], product_id=p1, card_kind=combos[3][1],
                feedback_code="restock_now", as_of_date=date(2026, 12, 15),
            )
        summary2 = compute_rep_anti_gaming_summary(s, tid, as_of_date=date(2026, 12, 15))
        row2 = next(r for r in summary2 if r["rep_user_id"] == viewer.user_id)
        assert row2["day_count"] == 4
        assert row2["suppress_count"] == 3
        assert row2["muted_feedback_ratio"] == 0.75


def test_anti_gaming_falsified_by_confirmed_order(admin_engine, as_role) -> None:
    tid = _tid()
    with Session(admin_engine) as db:
        bid = _batch(db, tid)
        pid = _product(db, tid, "冰红茶", 500)
        cid = _customer(db, tid, "城东便利店", "便利店")
        db.commit()

    viewer = _viewer(tid, "boss")
    with as_role(tid, "boss-1", "boss") as s:
        submit_visit_card_feedback(
            s, viewer, customer_id=cid, product_id=pid, card_kind="store_churn",
            feedback_code="stock_plenty", as_of_date=date(2026, 12, 10),
        )

    # 点完 stock_plenty 后 3 天，门店实际产生已确认付费销售单 → 证伪消音
    with Session(admin_engine) as db:
        bid = int(
            db.scalar(
                text(
                    "SELECT batch_id FROM sync_batches WHERE tenant_id = :t"
                    " ORDER BY batch_id DESC LIMIT 1"
                ),
                {"t": tid},
            )
        )
        oid = _order(db, tid, bid, cid, "2026-12-13", _ROUTE, "SO-9")
        _line(db, tid, oid, pid, 3, 1000, 500)
        db.commit()

    with as_role(tid, "boss-1", "boss") as s:
        summary = compute_rep_anti_gaming_summary(s, tid, as_of_date=date(2026, 12, 15))
        row = next(r for r in summary if r["rep_user_id"] == viewer.user_id)
        assert row["falsified"] is True
        assert row["contradicted_stock_plenty_count"] == 1
        assert row["anti_gaming_downgraded"] is True


def test_submit_feedback_cross_tenant_and_ownership(admin_engine, as_role) -> None:
    tid = _tid()
    tid2 = _tid()
    with Session(admin_engine) as db:
        bid = _batch(db, tid)
        p1 = _product(db, tid, "冰红茶", 500)
        c1 = _customer(db, tid, "城东便利店", "便利店")
        c2 = _customer(db, tid, "城东小超市", "便利店")
        p_other = _product(db, tid2, "别人家的商品", 500)
        _assignment(db, tid, c1, "rep-1", bid)
        db.commit()

    boss_viewer = _viewer(tid, "boss")
    with as_role(tid, "boss-1", "boss") as s:
        # 跨租户商品注入 → LookupError（404）
        with pytest.raises(LookupError):
            submit_visit_card_feedback(
                s, boss_viewer, customer_id=c1, product_id=p_other,
                card_kind="store_churn", feedback_code="restock_now",
                as_of_date=date(2026, 12, 15),
            )
        # 不存在的门店 → LookupError（404）
        with pytest.raises(LookupError):
            submit_visit_card_feedback(
                s, boss_viewer, customer_id=99999999, product_id=p1,
                card_kind="store_churn", feedback_code="restock_now",
                as_of_date=date(2026, 12, 15),
            )

    sales_viewer = ViewerContext(tenant_id=tid, user_id="rep-1", role="sales", is_demo=False)
    with as_role(tid, "rep-1", "sales") as s:
        # 非管辖门店 → PermissionError（403）
        with pytest.raises(PermissionError):
            submit_visit_card_feedback(
                s, sales_viewer, customer_id=c2, product_id=p1,
                card_kind="store_churn", feedback_code="restock_now",
                as_of_date=date(2026, 12, 15),
            )
        # 管辖门店 → 成功
        result = submit_visit_card_feedback(
            s, sales_viewer, customer_id=c1, product_id=p1,
            card_kind="store_churn", feedback_code="restock_now",
            as_of_date=date(2026, 12, 15),
        )
        assert result["status"] == "accepted"


def test_visit_cards_sales_viewer_no_sensitive_keys(admin_engine, as_role) -> None:
    tid = _tid()
    with Session(admin_engine) as db:
        bid = _batch(db, tid)
        pid = _product(db, tid, "冰红茶", 500)
        cid = _customer(db, tid, "城东便利店", "便利店")
        oid1 = _order(db, tid, bid, cid, "2026-08-01", _ROUTE, "SO-1")
        _line(db, tid, oid1, pid, 3, 1000, 500)
        oid2 = _order(db, tid, bid, cid, "2026-08-13", _ROUTE, "SO-2")
        _line(db, tid, oid2, pid, 3, 1000, 500)
        _assignment(db, tid, cid, "rep-1", bid)
        db.commit()

    viewer = ViewerContext(tenant_id=tid, user_id="rep-1", role="sales", is_demo=False)
    with as_role(tid, "rep-1", "sales") as s:
        cards = query_store_visit_three_cards(s, viewer, as_of_date=date(2026, 12, 15))
        assert contains_sensitive_sales_keys(cards) == []
        for c in cards["cards"]:
            assert len(c["feedback_options"]) == 5
            assert "gross_profit" not in str(c)
            assert "unit_cost" not in str(c)
