"""WO-58 Track-B 单元测试：离线节庆排噪、批发四象限硬锁、岗位脱敏（合流后全口径）。

覆盖：
- 内置节庆包结构、版本与日期（含三年清明窗口与 2026 春节结束日修正）；
- 法定长假排噪（无 distill 表时优雅回退离线日历）；
- 四象限分类与负毛利亏损隔离区 / 高退货毒药禁入推荐池；
- `compute_recommendation_exclusions` 亏损/毒药/逾期硬锁；
- `viewer.role` 非成本可见岗位时敏感键自检为空。

本文件不再写死主键（`OVERRIDING SYSTEM VALUE`），全部用 `RETURNING` 拿自增 ID，
每个测试用独立随机 `tenant_id`，零跨文件冲突、100% 可重入。
"""

from __future__ import annotations

import uuid
from datetime import date

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.auth.viewer import ViewerContext, contains_sensitive_keys
from shangmao.distill.calendar_noise import (
    evaluate_store_noise_grace,
    load_national_festival_packs,
)
from shangmao.distill.quadrant_and_gaps import (
    compute_distill_insights,
    compute_recommendation_exclusions,
)

pytestmark = pytest.mark.unit

_ROUTE = "城东社区片区"


def _tid() -> str:
    return f"t-wo58b-{uuid.uuid4().hex[:8]}"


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


def _product(db: Session, tid: str, sku: str, name: str, cost: int) -> int:
    return int(
        db.scalar(
            text(
                "INSERT INTO std_products (tenant_id, sku, name, base_category, unit_cost_cents)"
                " VALUES (:t, :sku, :name, '饮料', :cost) RETURNING product_id"
            ),
            {"t": tid, "sku": sku, "name": name, "cost": cost},
        )
    )


def _customer(db: Session, tid: str, name: str) -> int:
    return int(
        db.scalar(
            text(
                "INSERT INTO std_customers (tenant_id, name, customer_role)"
                " VALUES (:t, :name, 'terminal') RETURNING customer_id"
            ),
            {"t": tid, "name": name},
        )
    )


def _order(db: Session, tid: str, bid: int, cid: int, d: str, doc: str) -> int:
    return int(
        db.scalar(
            text(
                "INSERT INTO std_sales_orders (tenant_id, doc_no, business_date, posted_at,"
                " batch_id, billing_customer_id, order_status, route_name)"
                " VALUES (:t, :doc, :d, now(), :bid, :cid, 'confirmed', :route) RETURNING order_id"
            ),
            {"t": tid, "doc": doc, "d": d, "bid": bid, "cid": cid, "route": _ROUTE},
        )
    )


def _line(
    db: Session, tid: str, oid: int, pid: int, qty: int, price: int, cost: int
) -> None:
    db.execute(
        text(
            "INSERT INTO std_sales_order_lines (tenant_id, order_id, product_id, trade_unit,"
            " trade_qty, trade_unit_price_cents, base_unit, base_qty, unit_cost_cents,"
            " cost_amount_cents, is_free_gift)"
            " VALUES (:t, :oid, :pid, '箱', :qty, :price, '箱', :qty, :cost, :cost_amt, FALSE)"
        ),
        {"t": tid, "oid": oid, "pid": pid, "qty": qty, "price": price, "cost": cost,
         "cost_amt": cost * qty},
    )


def _return(db: Session, tid: str, bid: int, cid: int, d: str, doc: str) -> int:
    return int(
        db.scalar(
            text(
                "INSERT INTO std_returns (tenant_id, doc_no, business_date, posted_at,"
                " batch_id, customer_id, return_status)"
                " VALUES (:t, :doc, :d, now(), :bid, :cid, 'confirmed') RETURNING return_id"
            ),
            {"t": tid, "doc": doc, "d": d, "bid": bid, "cid": cid},
        )
    )


def _return_line(
    db: Session, tid: str, rid: int, pid: int, qty: int, price: int
) -> None:
    db.execute(
        text(
            "INSERT INTO std_return_lines (tenant_id, return_id, product_id, trade_unit,"
            " trade_qty, trade_unit_price_cents, base_unit, base_qty)"
            " VALUES (:t, :rid, :pid, '箱', :qty, :price, '箱', :qty)"
        ),
        {"t": tid, "rid": rid, "pid": pid, "qty": qty, "price": price},
    )


def _seed_quadrant_scenario(db: Session, tid: str) -> dict[str, int]:
    bid = _batch(db, tid)
    p1 = _product(db, tid, "P1", "冰红茶", 500)
    p2 = _product(db, tid, "P2", "苏打水", 900)
    p3 = _product(db, tid, "P3", "矿泉水", 300)
    p4 = _product(db, tid, "P4", "果汁", 400)
    c1 = _customer(db, tid, "城东便利店")
    c2 = _customer(db, tid, "城东小超市")
    c3 = _customer(db, tid, "江城便利站")
    c4 = _customer(db, tid, "老街停购店")
    orders = [
        (c1, "2026-10-05", [(p1, 5, 1000, 500), (p2, 2, 800, 900)]),
        (c1, "2026-10-20", [(p1, 3, 1000, 500), (p4, 2, 800, 400)]),
        (c1, "2026-11-05", [(p3, 10, 600, 300)]),
        (c2, "2026-10-08", [(p1, 4, 1000, 500), (p2, 3, 800, 900)]),
        (c2, "2026-10-25", [(p4, 3, 800, 400)]),
        (c3, "2026-10-10", [(p1, 2, 1000, 500)]),
        (c4, "2026-08-20", [(p1, 1, 1000, 500)]),
        (c4, "2026-09-01", [(p1, 1, 1000, 500)]),
    ]
    for idx, (cid, d, lines) in enumerate(orders, start=1):
        oid = _order(db, tid, bid, cid, d, f"SO-{idx:02d}")
        for pid, qty, price, cost in lines:
            _line(db, tid, oid, pid, qty, price, cost)
    rid = _return(db, tid, bid, c1, "2026-11-10", "RT-01")
    _return_line(db, tid, rid, p3, 4, 600)
    return {"p1": p1, "p2": p2, "p3": p3, "p4": p4, "c1": c1, "c2": c2, "c3": c3, "c4": c4}


def _viewer(tid: str, role: str) -> ViewerContext:
    return ViewerContext(
        tenant_id=tid,
        user_id=f"{role}-1",
        role=role,
        is_demo=False,
    )


def test_festival_pack_structure_and_version() -> None:
    packs = load_national_festival_packs()
    assert packs["calendar_data_version"] == "2026.12"
    assert len(packs["national_festivals"]) >= 21
    names = {f["name"] for f in packs["national_festivals"]}
    assert {"春节", "五一", "端午", "中秋", "国庆", "元旦", "清明节"} <= names
    assert set(packs["regional_contexts"]) == {
        "east_central_monsoon",
        "south_coastal_typhoon",
        "north_severe_winter",
        "plateau_dry_wet_tourism",
    }
    # 2026 春节结束日期修正为 2026-02-23
    spring_2026 = next(
        f for f in packs["national_festivals"] if f["key"] == "spring_festival_2026"
    )
    assert spring_2026["end_date"] == "2026-02-23"
    # 三年清明法定窗口补齐
    qingming = [
        f for f in packs["national_festivals"] if str(f["key"]).startswith("qingming_")
    ]
    assert {f["key"] for f in qingming} == {
        "qingming_2025",
        "qingming_2026",
        "qingming_2027",
    }
    for fest in packs["national_festivals"]:
        assert date.fromisoformat(fest["start_date"]) <= date.fromisoformat(fest["end_date"])


def test_evaluate_store_noise_grace_national_festival(as_role) -> None:
    tid = _tid()
    with as_role(tid, "boss-1", "boss") as s:
        grace, label = evaluate_store_noise_grace(
            s, tid, as_of_date=date(2026, 2, 18)
        )
        assert grace == 3
        assert label == "春节休市顺延"

        grace2, label2 = evaluate_store_noise_grace(
            s, tid, as_of_date=date(2026, 3, 10)
        )
        assert grace2 == 0
        assert label2 is None


def test_compute_distill_insights_quadrants_and_hard_lock(admin_engine, as_role) -> None:
    tid = _tid()
    with Session(admin_engine) as db:
        ids = _seed_quadrant_scenario(db, tid)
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

    assert result["cost_trust_tier"] == "book_verified"
    quadrants = {q["product_id"]: q for q in result["quadrants"]}

    assert quadrants[ids["p1"]]["quadrant"] == "star_pillar"
    assert quadrants[ids["p1"]]["recommendation_excluded"] is False
    assert quadrants[ids["p2"]]["quadrant"] == "loss_isolated"
    assert quadrants[ids["p2"]]["recommendation_excluded"] is True
    # P3 净毛利 > 0 但真退货率 > 25%，禁入推荐池
    assert quadrants[ids["p3"]]["quadrant"] != "loss_isolated"
    assert quadrants[ids["p3"]]["recommendation_excluded"] is True

    # Leave-One-Out：C3 缺 P4（高覆盖高复购），P2/P3 被硬锁排除
    c3_gap = next(g for g in result["peer_gaps"] if g["customer_id"] == ids["c3"])
    gap_pids = {p["product_id"] for p in c3_gap["gap_products"]}
    assert gap_pids == {ids["p4"]}

    # 真假停购分诊：C4 中位间隔 12 天，已 105 天未下单 → true_churn
    c4 = next(t for t in result["store_triage"] if t["customer_id"] == ids["c4"])
    assert c4["triage_kind"] == "true_churn"
    assert c4["median_interval_days"] == 12
    assert c4["latest_doc_no"] == "SO-08"


def test_compute_recommendation_exclusions_loss_and_toxic(admin_engine, as_role) -> None:
    tid = _tid()
    with Session(admin_engine) as db:
        ids = _seed_quadrant_scenario(db, tid)
        db.commit()

    with as_role(tid, "boss-1", "boss") as s:
        excluded, blocked = compute_recommendation_exclusions(
            s,
            tid,
            period_start=date(2026, 10, 1),
            period_end=date(2026, 11, 30),
            as_of_date=date(2026, 12, 15),
        )
    assert ids["p2"] in excluded  # loss_isolated
    assert ids["p3"] in excluded  # toxic return
    assert ids["p1"] not in excluded
    assert ids["p4"] not in excluded
    assert blocked == frozenset()


def test_compute_distill_insights_ops_strips_sensitive_keys(admin_engine, as_role) -> None:
    tid = _tid()
    with Session(admin_engine) as db:
        _seed_quadrant_scenario(db, tid)
        db.commit()

    viewer = _viewer(tid, "ops")
    with as_role(tid, "ops-1", "ops") as s:
        result = compute_distill_insights(
            s,
            viewer,
            period_start=date(2026, 10, 1),
            period_end=date(2026, 11, 30),
            as_of_date=date(2026, 12, 15),
        )

    assert contains_sensitive_keys(result, "ops") == []
    # ops 载荷不含任何毛利/成本数值键，且绝不以毛利泄露亏损极性
    for q in result["quadrants"]:
        assert "net_margin_cents" not in q
        assert "net_sales_cents" not in q
        assert "net_margin_pct" not in q
        assert "gross_profit_cents" not in q
        assert "gross_margin" not in q
        assert q["quadrant"] != "loss_isolated"
    assert all("credit_guard_label" in g for g in result["peer_gaps"])
