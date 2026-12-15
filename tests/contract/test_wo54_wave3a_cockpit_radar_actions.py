"""WO-54 Wave 3A 契约测试：驾驶舱 SQL、预警雷达、V2 行动闭环与路由安全（W4-01~W4-07 + 协同项）。"""

from __future__ import annotations

import json
import secrets
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.actions.loop import (
    _compute_level_b_metric_from_db,
    _verify_level_a_docs_in_db,
    create_action_from_signal,
    upsert_signal_event,
    verify_and_close_action,
)
from shangmao.api.alert_radar import query_alert_radar
from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_queries import CockpitFilters
from shangmao.api.cockpit_queries_l23 import query_procurement
from shangmao.api.cockpit_queries_merch import query_products
from shangmao.auth.viewer import ROLE_FORBIDDEN_KEY_FRAGMENTS
from shangmao.demo import seed_demo

pytestmark = pytest.mark.contract


def _today_sh() -> date:
    return datetime.now(ZoneInfo("Asia/Shanghai")).date()


def _new_batch(db: Session, t: str, tag: str) -> int:
    return int(
        db.execute(
            text(
                "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                " VALUES (:t, now(), 'wo54-w3a', :h) RETURNING batch_id"
            ),
            {"t": t, "h": f"w3a-{tag}-{secrets.token_hex(4)}"},
        ).scalar_one()
    )


def _assert_no_forbidden_keys(node: Any, role: str) -> None:
    frags = ROLE_FORBIDDEN_KEY_FRAGMENTS[role]
    if isinstance(node, dict):
        for k, v in node.items():
            kl = str(k).lower()
            assert not any(f in kl for f in frags), f"leaked forbidden key {k!r} for {role}"
            _assert_no_forbidden_keys(v, role)
    elif isinstance(node, list):
        for item in node:
            _assert_no_forbidden_keys(item, role)


def _cover_sales_days(db: Session, t: str, bid: int, start: date, end_incl: date) -> None:
    db.execute(
        text(
            "INSERT INTO sync_batch_coverage"
            " (tenant_id, batch_id, domain, business_date, status)"
            " SELECT :t, :b, 'sales_lines', gs::date, 'complete'"
            " FROM generate_series(CAST(:s AS date), CAST(:e AS date), INTERVAL '1 day') gs"
            " ON CONFLICT DO NOTHING"
        ),
        {"t": t, "b": bid, "s": start.isoformat(), "e": end_incl.isoformat()},
    )


def _cover_returns_days(db: Session, t: str, bid: int, start: date, end_incl: date) -> None:
    db.execute(
        text(
            "INSERT INTO sync_batch_coverage"
            " (tenant_id, batch_id, domain, business_date, status)"
            " SELECT :t, :b, 'returns', gs::date, 'complete'"
            " FROM generate_series(CAST(:s AS date), CAST(:e AS date), INTERVAL '1 day') gs"
        ),
        {"t": t, "b": bid, "s": start.isoformat(), "e": end_incl.isoformat()},
    )


def test_w4_01_procurement_strips_nested_cost_fields_for_ops(seed, as_role, monkeypatch) -> None:
    t = seed.tenant_id
    as_of = "2026-09-30"
    with seed.session() as db:
        _new_batch(db, t, "w401")
        wh = int(
            db.execute(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                    " VALUES (:t, '主仓', 'main', TRUE) RETURNING warehouse_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        pid = int(
            db.execute(
                text(
                    "INSERT INTO std_products"
                    " (tenant_id, sku, name, base_category, unit_cost_cents)"
                    " VALUES (:t, 'SKU-W401', '成本剥离品', '饮料', 500) RETURNING product_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        exp_lots = json.dumps(
            [
                {
                    "expiry_date": "2026-09-20",
                    "on_hand": "2",
                    "available": "2",
                    "unit_cost": "5.00",
                    "unit_cost_cents": "500",
                },
                {"expiry_date": "2026-10-05", "on_hand": "8", "available": "8"},
            ]
        )
        db.execute(
            text(
                "INSERT INTO std_inventory_snapshots"
                " (tenant_id, snapshot_date, warehouse_id, product_id, on_hand, allocated,"
                "  available, expiry_date, expiry_lots)"
                " VALUES (:t, :d, :w, :p, 10, 0, 10, '2026-10-05', CAST(:lots AS jsonb))"
            ),
            {"t": t, "d": as_of, "w": wh, "p": pid, "lots": exp_lots},
        )
        db.commit()

    flt = CockpitFilters(period_start="2026-09-01", period_end="2026-10-01", as_of_date=as_of)
    ops = ViewerContext(t, "ops-1", "ops", False)
    with as_role(t, "ops-1", "ops") as s:
        env = query_procurement(s, ops, flt)
        data = env.data
        _assert_no_forbidden_keys(data, "ops")
        assert data["kpi"]["cost_visible"] is False
        assert all(
            "unit_cost" not in str(det).lower()
            for it in data.get("stock_items", [])
            for det in (it.get("expired_lots_detail") or [])
        )

    pwd = secrets.token_urlsafe(12)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", pwd)
    with TestClient(create_app(local_identity=(t, "ops-1", "ops"))) as cli:
        resp = cli.get(
            "/api/workbench/procurement",
            params={
                "period_start": "2026-09-01",
                "period_end": "2026-10-01",
                "as_of_date": as_of,
            },
            auth=("ops-1", pwd),
        )
        assert resp.status_code == 200, resp.text
        _assert_no_forbidden_keys(resp.json()["data"], "ops")


def test_w4_02_core_drop_excludes_fully_reversed_and_keeps_partial(seed, as_role) -> None:
    t = seed.tenant_id
    with seed.session() as db:
        bid = _new_batch(db, t, "w402")
        c_full = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '全红冲店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        c_part = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '部分红冲店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        pid = int(
            db.execute(
                text(
                    "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                    " VALUES (:t, 'SKU-W402', '掉单品', '饮料') RETURNING product_id"
                ),
                {"t": t},
            ).scalar_one()
        )

        def add_order(
            cid: int,
            doc: str,
            bdate: str,
            *,
            rev: bool = False,
            orig: int | None = None,
        ) -> int:
            oid = int(
                db.execute(
                    text(
                        "INSERT INTO std_sales_orders"
                        " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                        "  delivery_store_id, is_reversal, original_doc_id, order_status, batch_id)"
                        " VALUES (:t, :d, :bd, now(), :c, :c, :rev, :orig, 'confirmed', :b)"
                        " RETURNING order_id"
                    ),
                    {"t": t, "d": doc, "bd": bdate, "c": cid, "rev": rev, "orig": orig, "b": bid},
                ).scalar_one()
            )
            db.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty)"
                    " VALUES (:t, :o, :p, '箱', 100, 5000, '瓶', 100)"
                ),
                {"t": t, "o": oid, "p": pid},
            )
            return oid

        # 全红冲店：两单历史，其中最后一单在同窗被全额红冲 -> 只剩 1 单，不应触发掉单。
        add_order(c_full, "SO-FULL-1", "2026-07-05")
        o_full2 = add_order(c_full, "SO-FULL-2", "2026-07-10")
        add_order(c_full, "SO-REV-FULL", "2026-07-12", rev=True, orig=o_full2)

        # 部分红冲店：最后一单部分红冲 30 件，仍剩 70 件有效 -> 保留并触发。
        add_order(c_part, "SO-PART-1", "2026-07-05")
        o_part2 = add_order(c_part, "SO-PART-2", "2026-07-10")
        db.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                "  delivery_store_id, is_reversal, original_doc_id, order_status, batch_id)"
                " VALUES (:t, 'SO-REV-PART', '2026-07-12', now(), :c, :c, TRUE, :orig,"
                "         'confirmed', :b) RETURNING order_id"
            ),
            {"t": t, "c": c_part, "orig": o_part2, "b": bid},
        )
        rev_oid = int(
            db.execute(
                text(
                    "SELECT order_id FROM std_sales_orders WHERE tenant_id = :t"
                    " AND doc_no = 'SO-REV-PART'"
                ),
                {"t": t},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty)"
                " VALUES (:t, :o, :p, '箱', 30, 5000, '瓶', 30)"
            ),
            {"t": t, "o": rev_oid, "p": pid},
        )
        _cover_sales_days(db, t, bid, date(2026, 9, 1), date(2026, 9, 30))
        db.commit()

    boss = ViewerContext(t, "boss-1", "boss", False)
    flt = CockpitFilters(
        period_start="2026-09-01", period_end="2026-10-01", as_of_date="2026-09-30"
    )
    with as_role(t, "boss-1", "boss") as s:
        radar = query_alert_radar(s, boss, flt, categories=frozenset({"core_customer_drop"}))
        drop_alerts = [a for a in radar["active_alerts"] if a["category"] == "core_customer_drop"]
        names = {a["entity_name"] for a in drop_alerts}
        assert "全红冲店" not in names
        assert "部分红冲店" in names
        part = next(a for a in drop_alerts if a["entity_name"] == "部分红冲店")
        assert part["last_order_date"] == "2026-07-10"
        assert part["doc_no"] == "SO-PART-2"


def test_w4_03_rep_anomaly_dedup_assignments_and_source_whitelist(seed, as_role) -> None:
    t = seed.tenant_id
    with seed.session() as db:
        bid = _new_batch(db, t, "w403")
        pid = int(
            db.execute(
                text(
                    "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                    " VALUES (:t, 'SKU-W403', '人效品', '饮料') RETURNING product_id"
                ),
                {"t": t},
            ).scalar_one()
        )

        def add_cust(name: str) -> int:
            return int(
                db.execute(
                    text(
                        "INSERT INTO std_customers (tenant_id, name, customer_role)"
                        " VALUES (:t, :n, 'terminal') RETURNING customer_id"
                    ),
                    {"t": t, "n": name},
                ).scalar_one()
            )

        c_good = add_cust("去重多品线店")
        c_bad = add_cust("非白名单来源店")
        # 同一 (rep, customer) 多品线重复归属，若不去重会把金额放大两倍。
        for line in ("ALL", "LINE-A"):
            db.execute(
                text(
                    "INSERT INTO std_assignments"
                    " (tenant_id, customer_id, product_line_id, rep_user_id, valid_from,"
                    "  assignment_source, import_batch_id)"
                    " VALUES (:t, :c, :pl, 'rep-good', '2026-01-01', 'erp_master', :b)"
                ),
                {"t": t, "c": c_good, "pl": line, "b": bid},
            )
        db.execute(
            text(
                "INSERT INTO std_assignments"
                " (tenant_id, customer_id, product_line_id, rep_user_id, valid_from,"
                "  assignment_source, import_batch_id)"
                " VALUES (:t, :c, 'ALL', 'rep-legacy', '2026-01-01', 'legacy_unknown', NULL)"
            ),
            {"t": t, "c": c_bad},
        )

        def add_order(cid: int, doc: str, bdate: str, qty: int) -> None:
            oid = int(
                db.execute(
                    text(
                        "INSERT INTO std_sales_orders"
                        " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                        "  delivery_store_id, order_status, batch_id)"
                        " VALUES (:t, :d, :bd, now(), :c, :c, 'confirmed', :b) RETURNING order_id"
                    ),
                    {"t": t, "d": doc, "bd": bdate, "c": cid, "b": bid},
                ).scalar_one()
            )
            db.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty)"
                    " VALUES (:t, :o, :p, '箱', :q, 10000, '瓶', :q)"
                ),
                {"t": t, "o": oid, "p": pid, "q": qty},
            )

        # 上期 1,000,000 分 -> 本期 100,000 分，环比 -90%。
        add_order(c_good, "SO-GOOD-PREV", "2026-08-15", 100)
        add_order(c_good, "SO-GOOD-CUR", "2026-09-15", 10)
        # legacy_unknown 归属即使上期金额巨大也不得进入人效统计。
        add_order(c_bad, "SO-LEGACY-PREV", "2026-08-15", 200)
        _cover_sales_days(db, t, bid, date(2026, 9, 1), date(2026, 9, 30))
        db.commit()

    boss = ViewerContext(t, "boss-1", "boss", False)
    flt = CockpitFilters(
        period_start="2026-09-01", period_end="2026-10-01", as_of_date="2026-09-30"
    )
    with as_role(t, "boss-1", "boss") as s:
        radar = query_alert_radar(s, boss, flt, categories=frozenset({"rep_performance_anomaly"}))
        alerts = [a for a in radar["active_alerts"] if a["category"] == "rep_performance_anomaly"]
        by_rep = {a["entity_key"]: a for a in alerts}
        assert "rep-good" in by_rep
        assert "rep-legacy" not in by_rep
        # 去重后单期下滑差额严格为 1,000,000 - 100,000 = 900,000 分。
        assert by_rep["rep-good"]["impact_cents"] == 900000


def test_w4_04_action_binding_and_owner_role_and_signal_customer_priority(seed, as_role) -> None:
    t = seed.tenant_id
    today = _today_sh()
    with seed.session() as db:
        bid = _new_batch(db, t, "w404")
        c1 = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '信号归属店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        c2 = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '越权他店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_payments"
                " (tenant_id, doc_no, business_date, posted_at, customer_id,"
                "  amount_cents, batch_id)"
                " VALUES (:t, 'PAY-W404-C1', :d, now(), :c, 100000, :b)"
            ),
            {"t": t, "d": today, "c": c1, "b": bid},
        )
        # 为 Level B 客户优先口径造两店订单：c1 仅在今日 1 单；c2 昨日/今日各 1 单。
        for cid, doc, d in (
            (c1, "SO-W404-C1-TODAY", today),
            (c2, "SO-W404-C2-YESTERDAY", today - timedelta(days=1)),
            (c2, "SO-W404-C2-TODAY", today),
        ):
            db.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, order_status, batch_id)"
                    " VALUES (:t, :dn, :d, now(), :c, :c, 'confirmed', :b)"
                ),
                {"t": t, "dn": doc, "d": d, "c": cid, "b": bid},
            )
        db.commit()

    with as_role(t, "boss-1", "boss") as s:
        sig_c = upsert_signal_event(
            s,
            t,
            dedup_key="w404-bind",
            signal_code="S5",
            entity_type="customer",
            entity_id=str(c1),
            billing_customer_id=c1,
            severity="high",
            title="绑定校验",
            detail="绑定校验",
        )
        with pytest.raises(ValueError, match="禁止跨店覆盖"):
            create_action_from_signal(
                s,
                t,
                signal_id=sig_c.signal_id,
                card_id="SC-05",
                selected_option="opt_rep_visit",
                owner_user_id="boss-1",
                due_date=today + timedelta(days=3),
                as_of_date=today,
                billing_customer_id=c2,
                unlocked_capability_bits={"net_sales_ready", "terminal_baseline"},
            )
        sig_p = upsert_signal_event(
            s,
            t,
            dedup_key="w404-product",
            signal_code="S1",
            entity_type="product",
            entity_id="SKU-W404-P",
            severity="high",
            title="产品信号",
            detail="产品级信号禁止劫持",
        )
        with pytest.raises(ValueError, match="产品级信号"):
            create_action_from_signal(
                s,
                t,
                signal_id=sig_p.signal_id,
                card_id="SC-01",
                selected_option="opt_emergency_po",
                owner_user_id="boss-1",
                due_date=today + timedelta(days=3),
                as_of_date=today,
                billing_customer_id=c1,
                unlocked_capability_bits={"net_sales_ready", "inventory_ready"},
            )
        sig_sf06 = upsert_signal_event(
            s,
            t,
            dedup_key="w404-sf06",
            signal_code="sf_06",
            entity_type="tenant",
            entity_id=t,
            severity="critical",
            title="财务倒挂",
            detail="防止越权自派",
        )
        # 直接测信号客户优先于行动字段：Level A 用 c1 的收款单、传入 c2 也应绑定 c1。
        meta_a = _verify_level_a_docs_in_db(
            s,
            t,
            "payment",
            ["PAY-W404-C1"],
            as_of_date=today,
            billing_customer_id=c2,
            entity_type="customer",
            entity_id=str(c2),
            signal_code="sf_01",
            signal_billing_customer_id=c1,
            server_today=today,
        )
        assert meta_a["bound_billing_customer_id"] == c1
        base_v, obs_v, scope = _compute_level_b_metric_from_db(
            s,
            t,
            metric_key="order_count",
            window_days=1,
            as_of_date=today,
            billing_customer_id=c2,
            entity_type="customer",
            entity_id=str(c2),
            signal_billing_customer_id=c1,
        )
        assert scope == {"scope": "billing_customer", "billing_customer_id": c1}
        assert (base_v, obs_v) == (0, 1)
        s.commit()

    # ops 不能把 sf_06 卡的责任角色改写成 ops 给自己派单。
    with as_role(t, "ops-1", "ops") as s, pytest.raises(
        PermissionError, match="不得将策略卡"
    ):
        create_action_from_signal(
            s,
            t,
            signal_id=sig_sf06.signal_id,
            card_id="SC-12",
            selected_option="opt_check_discount_source",
            owner_user_id="ops-1",
            owner_role_override="ops",
            due_date=today + timedelta(days=3),
            as_of_date=today,
        )


def test_w4_05_verify_close_time_anchors(seed, as_role) -> None:
    t = seed.tenant_id
    today = _today_sh()
    with seed.session() as db:
        bid = _new_batch(db, t, "w405")
        c1 = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '时间锚定店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        p1 = int(
            db.execute(
                text(
                    "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                    " VALUES (:t, 'SKU-W405', '时间锚定品', '饮料') RETURNING product_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        po_old = int(
            db.execute(
                text(
                    "INSERT INTO std_purchase_orders"
                    " (tenant_id, doc_no, business_date, posted_at, supplier_name,"
                    "  po_status, batch_id)"
                    " VALUES (:t, 'PO-W405-OLD', :d, now(), '测试厂', 'confirmed', :b)"
                    " RETURNING po_id"
                ),
                {"t": t, "d": today - timedelta(days=45), "b": bid},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_purchase_order_lines"
                " (tenant_id, po_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty)"
                " VALUES (:t, :po, :p, '箱', 1, 1000, '箱', 1)"
            ),
            {"t": t, "po": po_old, "p": p1},
        )
        db.commit()

    with as_role(t, "boss-1", "boss") as s:
        sig_b = upsert_signal_event(
            s,
            t,
            dedup_key="w405-lb",
            signal_code="S5",
            entity_type="customer",
            entity_id=str(c1),
            billing_customer_id=c1,
            severity="high",
            title="时间窗回拨",
            detail="禁止回拨观测窗",
        )
        act_b = create_action_from_signal(
            s,
            t,
            signal_id=sig_b.signal_id,
            card_id="SC-05",
            selected_option="opt_rep_visit",
            owner_user_id="boss-1",
            due_date=today + timedelta(days=3),
            as_of_date=today,
            unlocked_capability_bits={"net_sales_ready", "terminal_baseline"},
        )
        with pytest.raises(ValueError, match="超出服务端有效时间窗"):
            verify_and_close_action(
                s,
                t,
                action_id=act_b.action_id,
                closed_by="boss-1",
                as_of_date=today - timedelta(days=31),
                evidence={"metric_key": "order_count", "observation_window_days": 1},
            )
        with pytest.raises(ValueError, match="早于行动创建日"):
            verify_and_close_action(
                s,
                t,
                action_id=act_b.action_id,
                closed_by="boss-1",
                as_of_date=today - timedelta(days=1),
                evidence={"metric_key": "order_count", "observation_window_days": 1},
            )

        sig_a = upsert_signal_event(
            s,
            t,
            dedup_key="w405-la",
            signal_code="S1",
            entity_type="product",
            entity_id="SKU-W405",
            severity="high",
            title="旧单不能借回拨通过",
            detail="旧采购单",
        )
        act_a = create_action_from_signal(
            s,
            t,
            signal_id=sig_a.signal_id,
            card_id="SC-01",
            selected_option="opt_emergency_po",
            owner_user_id="boss-1",
            due_date=today + timedelta(days=3),
            as_of_date=today,
            unlocked_capability_bits={"net_sales_ready", "inventory_ready"},
        )
        with pytest.raises(ValueError, match="有效业务日期窗"):
            verify_and_close_action(
                s,
                t,
                action_id=act_a.action_id,
                closed_by="boss-1",
                as_of_date=today - timedelta(days=30),
                evidence={
                    "doc_type": "purchase_order",
                    "erp_doc_nos": ["PO-W405-OLD"],
                    "verified_at": (today - timedelta(days=30)).isoformat(),
                },
            )


def test_w4_06_radar_snapshot_cost_source_alignment(seed, as_role) -> None:
    t = seed.tenant_id
    as_of = date(2026, 9, 30)
    with seed.session() as db:
        bid = _new_batch(db, t, "w406")
        _cover_sales_days(db, t, bid, as_of, as_of)
        wh_missing = int(
            db.execute(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                    " VALUES (:t, '缺成本仓', 'main', TRUE) RETURNING warehouse_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        wh_book = int(
            db.execute(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                    " VALUES (:t, '账面仓', 'main', TRUE) RETURNING warehouse_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        p_dead_missing = int(
            db.execute(
                text(
                    "INSERT INTO std_products"
                    " (tenant_id, sku, name, base_category, unit_cost_cents)"
                    " VALUES (:t, 'SKU-W406-DM', '缺失成本死货', '饮料', 500) RETURNING product_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        p_dead_book = int(
            db.execute(
                text(
                    "INSERT INTO std_products"
                    " (tenant_id, sku, name, base_category, unit_cost_cents)"
                    " VALUES (:t, 'SKU-W406-DB', '账面反推死货', '饮料', 999) RETURNING product_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        p_near = int(
            db.execute(
                text(
                    "INSERT INTO std_products"
                    " (tenant_id, sku, name, base_category, unit_cost_cents)"
                    " VALUES (:t, 'SKU-W406-NEAR', '临期成本缺失', '饮料', 999)"
                    " RETURNING product_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_inventory_snapshots"
                " (tenant_id, snapshot_date, warehouse_id, product_id, on_hand, allocated,"
                "  available, expiry_date, cost_source, book_value_cents,"
                "  unit_cost_cents)"
                " VALUES (:t, :d, :w, :p, 4, 0, 4, '2026-09-01', 'missing', 2000, 500)"
            ),
            {"t": t, "d": as_of, "w": wh_missing, "p": p_dead_missing},
        )
        db.execute(
            text(
                "INSERT INTO std_inventory_snapshots"
                " (tenant_id, snapshot_date, warehouse_id, product_id, on_hand, allocated,"
                "  available, expiry_date, cost_source, book_value_cents,"
                "  unit_cost_cents)"
                " VALUES (:t, :d, :w, :p, 4, 0, 4, '2026-09-01', NULL, 1000, NULL)"
            ),
            {"t": t, "d": as_of, "w": wh_book, "p": p_dead_book},
        )
        db.execute(
            text(
                "INSERT INTO std_inventory_snapshots"
                " (tenant_id, snapshot_date, warehouse_id, product_id, on_hand, allocated,"
                "  available, expiry_date, cost_source, book_value_cents,"
                "  unit_cost_cents)"
                " VALUES (:t, :d, :w, :p, 5, 0, 5, '2026-10-20', 'missing', 500, 100)"
            ),
            {"t": t, "d": as_of, "w": wh_book, "p": p_near},
        )
        db.commit()

    boss = ViewerContext(t, "boss-1", "boss", False)
    flt = CockpitFilters(
        period_start="2026-09-30", period_end="2026-10-01", as_of_date="2026-09-30"
    )
    with as_role(t, "boss-1", "boss") as s:
        radar = query_alert_radar(
            s,
            boss,
            flt,
            categories=frozenset({"near_expiry_unsellable", "expired_dead_stock_writeoff"}),
        )
        dead = {
            a["entity_key"]: a
            for a in radar["active_alerts"]
            if a["category"] == "expired_dead_stock_writeoff"
        }
        assert dead["缺成本仓"]["impact_cents"] is None
        assert dead["账面仓"]["impact_cents"] == 1000
        near = {
            a["entity_key"]: a
            for a in radar["active_alerts"]
            if a["category"] == "near_expiry_unsellable"
        }
        assert near["SKU-W406-NEAR"]["impact_cents"] is None
        assert near["SKU-W406-NEAR"]["impact_label"] == "预计到期滞留量"


def test_w4_07_products_recent_7d_independent_of_period_and_coverage(seed, as_role) -> None:
    t = seed.tenant_id
    with seed.session() as db:
        bid = _new_batch(db, t, "w407")
        c1 = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '七日窗口店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        pid = int(
            db.execute(
                text(
                    "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                    " VALUES (:t, 'SKU-W407', '七日动销品', '饮料') RETURNING product_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        for doc, bdate, price in (
            ("SO-W407-0925", "2026-09-25", 2000),
            ("SO-W407-0930", "2026-09-30", 1000),
        ):
            oid = int(
                db.execute(
                    text(
                        "INSERT INTO std_sales_orders"
                        " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                        "  delivery_store_id, order_status, batch_id)"
                        " VALUES (:t, :d, :bd, now(), :c, :c, 'confirmed', :b) RETURNING order_id"
                    ),
                    {"t": t, "d": doc, "bd": bdate, "c": c1, "b": bid},
                ).scalar_one()
            )
            db.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty)"
                    " VALUES (:t, :o, :p, '箱', 7, :pr, '瓶', 7)"
                ),
                {"t": t, "o": oid, "p": pid, "pr": price},
            )
        _cover_returns_days(db, t, bid, date(2026, 9, 24), date(2026, 9, 30))
        db.commit()

    boss = ViewerContext(t, "boss-1", "boss", False)
    flt = CockpitFilters(
        period_start="2026-09-30", period_end="2026-10-01", as_of_date="2026-09-30"
    )
    with as_role(t, "boss-1", "boss") as s:
        env = query_products(s, boss, flt)
        item = next(it for it in env.data["sku_items"] if it["sku"] == "SKU-W407")
        # 期间仅 09-30 一天净销 7000 分；近 7 日含 09-25 的 14000 分 -> 合计 21000/7 = 3000。
        assert item["period_daily_cents"] == 7000
        assert item["recent_7d_daily_cents"] == 3000

    # 去掉 7 日窗口内 09-25 的退货覆盖 -> 7 日窗口不完整，recent_7d_daily 待核(None)。
    with seed.session() as db:
        db.execute(
            text(
                "DELETE FROM sync_batch_coverage WHERE tenant_id = :t"
                " AND domain = 'returns' AND business_date = DATE '2026-09-25'"
            ),
            {"t": t},
        )
        db.commit()
    with as_role(t, "boss-1", "boss") as s:
        env2 = query_products(s, boss, flt)
        item2 = next(it for it in env2.data["sku_items"] if it["sku"] == "SKU-W407")
        assert item2["recent_7d_daily_cents"] is None


def test_w8_02_demo_role_focus_only_demo_and_ops_hides_costs(
    seed, monkeypatch
) -> None:
    monkeypatch.setenv("SMB_DEMO_MODE", "1")
    monkeypatch.setenv("SMB_LINK_SECRET", secrets.token_urlsafe(32))
    with seed.session() as s, s.begin():
        seed_demo(s)
    with TestClient(create_app()) as cli:
        params = {
            "demo": 1,
            "period_start": "2026-09-01",
            "period_end": "2026-10-01",
            "as_of_date": "2026-09-30",
        }
        ops = cli.get(
            "/api/workbench/procurement",
            params={**params, "demo_role_focus": "ops"},
        )
        assert ops.status_code == 200, ops.text
        assert ops.json()["data"]["kpi"]["cost_visible"] is False
        assert ops.json()["meta"]["role"] == "ops"
        scm = cli.get(
            "/api/workbench/procurement",
            params={**params, "demo_role_focus": "scm"},
        )
        assert scm.status_code == 200, scm.text
        assert scm.json()["data"]["kpi"]["cost_visible"] is True
        assert scm.json()["meta"]["role"] == "scm"
        prod_ops = cli.get(
            "/api/workbench/products",
            params={**params, "demo_role_focus": "ops"},
        )
        assert prod_ops.status_code == 200
        assert prod_ops.json()["meta"]["role"] == "ops"

    # 真实企业账号传入 demo_role_focus 不得提权。
    t = seed.tenant_id
    pwd = secrets.token_urlsafe(12)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", pwd)
    with TestClient(create_app(local_identity=(t, "ops-1", "ops"))) as cli:
        resp = cli.get(
            "/api/workbench/products",
            params={
                "period_start": "2026-09-01",
                "period_end": "2026-10-01",
                "as_of_date": "2026-09-30",
                "demo_role_focus": "scm",
            },
            auth=("ops-1", pwd),
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["meta"]["role"] == "ops"


def test_w1_05_radar_summary_sales_scoped_to_own_territory(seed, monkeypatch) -> None:
    t = seed.tenant_id
    pwd = secrets.token_urlsafe(12)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", pwd)
    with seed.session() as db:
        bid = _new_batch(db, t, "w105")
        c1 = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '一片区店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        c2 = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '二片区店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        for rep, cid in (("rep-1", c1), ("rep-2", c2)):
            db.execute(
                text(
                    "INSERT INTO std_assignments"
                    " (tenant_id, customer_id, rep_user_id, valid_from, assignment_source,"
                    "  import_batch_id)"
                    " VALUES (:t, :c, :r, '2026-01-01', 'erp_master', :b)"
                ),
                {"t": t, "c": cid, "r": rep, "b": bid},
            )
        for pid, rep in (("PROSPECT-R1-0001", "rep-1"), ("PROSPECT-R2-0001", "rep-2")):
            db.execute(
                text(
                    "INSERT INTO mkt_prospect_outlets"
                    " (tenant_id, prospect_id, name, assigned_sales_rep_id, boss_status)"
                    " VALUES (:t, :p, :n, :r, 'active')"
                ),
                {"t": t, "p": pid, "n": pid, "r": rep},
            )
        batch_id = "w105-churn-batch"
        db.execute(
            text(
                "INSERT INTO sales_opportunity_batches"
                " (tenant_id, batch_id, list_type, as_of_date, run_mode, status, item_count)"
                " VALUES (:t, :b, 'churn_alert', DATE '2026-11-30', 'local_fallback',"
                "         'succeeded', 2)"
            ),
            {"t": t, "b": batch_id},
        )
        for key, cid, rep in (("customer:1", c1, "rep-1"), ("customer:2", c2, "rep-2")):
            db.execute(
                text(
                    "INSERT INTO sales_opportunity_snapshots"
                    " (tenant_id, batch_id, as_of_date, run_mode, list_type, entity_key,"
                    "  customer_id, assigned_sales_rep_id, sensitivity_tier)"
                    " VALUES (:t, :b, DATE '2026-11-30', 'local_fallback', 'churn_alert',"
                    "         :k, :c, :r, 'sales_safe')"
                ),
                {"t": t, "b": batch_id, "k": key, "c": cid, "r": rep},
            )
        # 老板端高潜清单即使挂了 rep-1 也不应对 sales 暴露。
        db.execute(
            text(
                "INSERT INTO sales_opportunity_batches"
                " (tenant_id, batch_id, list_type, as_of_date, run_mode, status, item_count)"
                " VALUES (:t, 'w105-highpot-batch', 'high_pot_existing', DATE '2026-11-30',"
                "         'local_fallback', 'succeeded', 1)"
            ),
            {"t": t},
        )
        db.execute(
            text(
                "INSERT INTO sales_opportunity_snapshots"
                " (tenant_id, batch_id, as_of_date, run_mode, list_type, entity_key,"
                "  customer_id, assigned_sales_rep_id, sensitivity_tier)"
                " VALUES (:t, 'w105-highpot-batch', DATE '2026-11-30', 'local_fallback',"
                "         'high_pot_existing', 'customer:hp1', :c, 'rep-1', 'sales_safe')"
            ),
            {"t": t, "c": c1},
        )
        db.commit()

    with TestClient(create_app(local_identity=(t, "rep-1", "sales"))) as cli:
        resp = cli.get(
            "/api/workbench/radar/summary",
            auth=("rep-1", pwd),
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["funnel"]["existing_stores"] == 1
        assert body["funnel"]["blank_prospects"] == 1
        assert body["funnel"]["scope"] == "own_territory"
        assert "本人片区" in body["data_scope_note"]
        assert body["list_counts"]["churn_alert"] == 1
        assert body["list_counts"]["high_pot_existing"] == 0


def test_w7_03_today_actions_route_reuses_shared_sanitizer() -> None:
    from shangmao.api import v2_routes
    from shangmao.v2_runtime import (
        sanitize_today_actions_for_non_finance as shared_sanitizer,
    )

    assert (
        v2_routes.sanitize_today_actions_for_non_finance is shared_sanitizer
    )
    assert not hasattr(v2_routes, "_sanitize_today_actions_for_non_finance")


def test_p4_p1_4_finance_cannot_assign_sales_and_adopt_to_v2_no_500(
    seed, as_role, monkeypatch
) -> None:
    """P1-#4：财务不可给业务员派单（Python + PG 触发器），adopt-to-v2 返回 403 而非 500。"""
    t = seed.tenant_id
    today = _today_sh()
    pwd = secrets.token_urlsafe(12)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", pwd)

    with seed.session() as db:
        c1 = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '派单边界店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        db.commit()

    with as_role(t, "boss-1", "boss") as s:
        sig_s5 = upsert_signal_event(
            s,
            t,
            dedup_key="p4-p1-4-s5",
            signal_code="S5",
            entity_type="customer",
            entity_id=str(c1),
            billing_customer_id=c1,
            severity="high",
            title="停购回访",
            detail="财务不可给业务员派单",
        )
        s.commit()

    # 1) 财务直接调 create_action_from_signal 给 SC-05(sales) 派单 -> PermissionError
    with as_role(t, "fin-1", "finance") as s:
        with pytest.raises(PermissionError, match="财务岗位不可向业务员派发行动单"):
            create_action_from_signal(
                s,
                t,
                signal_id=sig_s5.signal_id,
                card_id="SC-05",
                selected_option="opt_rep_visit",
                owner_user_id="rep-1",
                due_date=today + timedelta(days=5),
                as_of_date=today,
                unlocked_capability_bits={"net_sales_ready", "terminal_baseline"},
            )
        # 原生 SQL INSERT 试图由财务插入 owner_role='sales' -> PG 触发器硬拒
        with (
            pytest.raises(Exception, match="finance role cannot assign actions to sales role"),
            s.begin_nested(),
        ):
            s.execute(
                text(
                    "INSERT INTO act_action_records"
                    " (tenant_id, signal_id, card_id, selected_option, owner_role,"
                    "  owner_user_id, billing_customer_id, status, verification_level, due_date)"
                    " VALUES (:t, :sid, 'SC-05', 'opt_rep_visit', 'sales',"
                    "  'rep-1', :c, 'open', 'B_indirect_observation', :due)"
                ),
                {"t": t, "sid": sig_s5.signal_id, "c": c1, "due": today + timedelta(days=5)},
            )

    # 2) radar adopt-to-v2：finance 调全部 kind 返回 403（严禁 500），ops 仅可 gap_sell
    csrf = {"X-SMB-CSRF": "1", "Origin": "http://testserver"}
    with TestClient(create_app(local_identity=(t, "fin-1", "finance"))) as fin_cli:
        fin_sum = fin_cli.get("/api/workbench/radar/summary", auth=("fin-1", pwd))
        assert fin_sum.status_code == 200
        assert fin_sum.json()["capabilities"]["can_adopt_to_v2"] is False
        assert fin_sum.json()["capabilities"]["can_adopt_gap_sell_to_v2"] is False
        for kind in ("churn", "gap_sell", "bleed_stop"):
            r = fin_cli.post(
                "/api/workbench/radar/adopt-to-v2",
                auth=("fin-1", pwd),
                headers=csrf,
                json={"kind": kind, "title": "财务尝试", "detail": "边界测试", "customer_id": c1},
            )
            assert r.status_code == 403, f"finance adopt kind={kind} 应为 403，实际 {r.status_code}"

    with TestClient(create_app(local_identity=(t, "ops-1", "ops"))) as ops_cli:
        ops_sum = ops_cli.get("/api/workbench/radar/summary", auth=("ops-1", pwd))
        assert ops_sum.status_code == 200
        assert ops_sum.json()["capabilities"]["can_adopt_to_v2"] is False
        assert ops_sum.json()["capabilities"]["can_adopt_gap_sell_to_v2"] is True
        for kind in ("churn", "bleed_stop"):
            r = ops_cli.post(
                "/api/workbench/radar/adopt-to-v2",
                auth=("ops-1", pwd),
                headers=csrf,
                json={"kind": kind, "title": "运营越权", "detail": "边界测试", "customer_id": c1},
            )
            assert r.status_code == 403, f"ops adopt kind={kind} 应为 403，实际 {r.status_code}"
        r_gap = ops_cli.post(
            "/api/workbench/radar/adopt-to-v2",
            auth=("ops-1", pwd),
            headers=csrf,
            json={
                "kind": "gap_sell",
                "title": "铺货样板跟进",
                "detail": "推进铺市",
                "customer_id": c1,
            },
        )
        assert r_gap.status_code == 200, r_gap.text


def test_p4_p1_13_level_b_observation_start_and_single_action_anchor(seed, as_role) -> None:
    """P1-#13：Level B 观测起始日须 >= 创建日；新行动不可借同信号老行动 created_at 绕过。"""
    t = seed.tenant_id
    today = _today_sh()
    with seed.session() as db:
        bid = _new_batch(db, t, "p113")
        c1 = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '观测起点店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        # 造行动前 5 天已有 2 单（基期 0 单），诱导“当天建单当天用 14 天窗结案”
        for idx, d in enumerate((today - timedelta(days=5), today - timedelta(days=2))):
            db.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, order_status, batch_id)"
                    " VALUES (:t, :dn, :d, now(), :c, :c, 'confirmed', :b)"
                ),
                {"t": t, "dn": f"SO-P113-{idx}", "d": d, "c": c1, "b": bid},
            )
        _cover_sales_days(db, t, bid, today - timedelta(days=30), today)
        db.commit()

    with as_role(t, "boss-1", "boss") as s:
        sig = upsert_signal_event(
            s,
            t,
            dedup_key="p4-p1-13-s5",
            signal_code="S5",
            entity_type="customer",
            entity_id=str(c1),
            billing_customer_id=c1,
            severity="high",
            title="同日结案拦截",
            detail="禁止用行动前数据提前结案",
        )
        # 先建老行动（回拨到 20 天前），再在同一信号上建今日新行动
        act_old = create_action_from_signal(
            s,
            t,
            signal_id=sig.signal_id,
            card_id="SC-05",
            selected_option="opt_rep_visit",
            owner_user_id="rep-old",
            owner_role_override="sales",
            due_date=today + timedelta(days=5),
            as_of_date=today,
            unlocked_capability_bits={"net_sales_ready", "terminal_baseline"},
        )
        act_new = create_action_from_signal(
            s,
            t,
            signal_id=sig.signal_id,
            card_id="SC-05",
            selected_option="opt_order_and_ar_check",
            owner_user_id="boss-1",
            owner_role_override="boss",
            due_date=today + timedelta(days=5),
            as_of_date=today,
            unlocked_capability_bits={"net_sales_ready", "terminal_baseline"},
        )
        s.commit()

    seed.backdate_action(
        act_old.action_id,
        f"{(today - timedelta(days=20)).isoformat()}T00:00:00+08:00",
    )

    with as_role(t, "boss-1", "boss") as s:
        # 1) Python 层拒绝：今日新建行动不能用 14 天窗（obs_start = today - 13 < today）结案
        with pytest.raises(ValueError, match="早于行动创建日"):
            verify_and_close_action(
                s,
                t,
                action_id=act_new.action_id,
                closed_by="boss-1",
                as_of_date=today,
                evidence={"metric_key": "order_count", "observation_window_days": 14},
            )
        # 2) DB 触发器单行动锚点拒绝：即使同信号有 20 天前的 act_old，直写关闭 act_new 仍被拦截
        ev_14 = json.dumps(
            {
                "confidence_tier": "level_b_indirect_observation",
                "computed_by_server": True,
                "as_of_date": today.isoformat(),
                "observation_window_days": 14,
                "metric_key": "order_count",
                "baseline_value": 0,
                "observed_value": 2,
            }
        )
        with (
            pytest.raises(Exception, match="earlier than action creation date"),
            s.begin_nested(),
        ):
            s.execute(
                text(
                    "UPDATE act_action_records"
                    " SET status = 'verified_closed', closed_at = now(),"
                    "     closed_by = 'boss-1', verification_evidence = CAST(:ev AS jsonb)"
                    " WHERE action_id = :aid"
                ),
                {"aid": act_new.action_id, "ev": ev_14},
            )
        # 3) 应用角色直写倒填 created_at 建单 -> INSERT 触发器拦截
        with (
            pytest.raises(Exception, match="created_at cannot be backdated"),
            s.begin_nested(),
        ):
            s.execute(
                text(
                    "INSERT INTO act_action_records"
                    " (tenant_id, signal_id, card_id, selected_option, owner_role,"
                    "  owner_user_id, billing_customer_id, status, verification_level,"
                    "  due_date, created_at)"
                    " VALUES (:t, :sid, 'SC-05', 'opt_rep_visit', 'boss',"
                    "  'boss-1', :c, 'open', 'B_indirect_observation', :due,"
                    "  now() - INTERVAL '15 days')"
                ),
                {"t": t, "sid": sig.signal_id, "c": c1, "due": today + timedelta(days=5)},
            )
        # 4) 正向对照：20 天前建单满足 obs_start(today-13) >= created_dt(today-20) 可闭环
        closed_old = verify_and_close_action(
            s,
            t,
            action_id=act_old.action_id,
            closed_by="boss-1",
            as_of_date=today,
            evidence={"metric_key": "order_count", "observation_window_days": 14},
        )
        assert closed_old.action.status == "verified_closed"


def test_p2_w3a_3_recent_7d_daily_requires_full_7d_coverage(seed, as_role) -> None:
    """W3A-P2-3：新接入租户仅有 1 天销售与退货覆盖时，近 7 日日均必须标待核(None)而非低报 7 倍。"""
    t = seed.tenant_id
    with seed.session() as db:
        bid = _new_batch(db, t, "p2-w3a3")
        c1 = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '首日接入店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        pid = int(
            db.execute(
                text(
                    "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                    " VALUES (:t, 'SKU-DAY1', '首日品', '饮料') RETURNING product_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        oid = int(
            db.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, order_status, batch_id)"
                    " VALUES (:t, 'SO-DAY1', '2026-09-30', now(), :c, :c, 'confirmed', :b)"
                    " RETURNING order_id"
                ),
                {"t": t, "c": c1, "b": bid},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty)"
                " VALUES (:t, :o, :p, '箱', 7, 1000, '瓶', 7)"
            ),
            {"t": t, "o": oid, "p": pid},
        )
        # 仅覆盖 09-30 单日
        _cover_returns_days(db, t, bid, date(2026, 9, 30), date(2026, 9, 30))
        db.commit()

    boss = ViewerContext(t, "boss-1", "boss", False)
    flt = CockpitFilters(
        period_start="2026-09-30", period_end="2026-10-01", as_of_date="2026-09-30"
    )
    with as_role(t, "boss-1", "boss") as s:
        env = query_products(s, boss, flt)
        item = next(it for it in env.data["sku_items"] if it["sku"] == "SKU-DAY1")
        assert item["period_daily_cents"] == 7000
        assert item["recent_7d_daily_cents"] is None


def test_p2_w3a_4_5_6_radar_rep_dedup_dead_stock_missing_cost_and_partial_gp(
    seed, as_role
) -> None:
    """W3A-P2-4/5/6：人效共管门店去重+全冲剔店+跨期单头红冲；死货缺成本不按0混加；掉单红冲回退原单成本。"""
    from shangmao.api.alert_radar import query_alert_radar

    t = seed.tenant_id
    with seed.session() as db:
        bid = _new_batch(db, t, "p2-w3a-radar")
        wh = int(
            db.execute(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                    " VALUES (:t, '缺成本死货仓', 'main', TRUE) RETURNING warehouse_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        p_cost = int(
            db.execute(
                text(
                    "INSERT INTO std_products"
                    " (tenant_id, sku, name, base_category, unit_cost_cents)"
                    " VALUES (:t, 'SKU-DEAD-OK', '有成本过期品', '饮料', 1000) RETURNING product_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        p_miss = int(
            db.execute(
                text(
                    "INSERT INTO std_products"
                    " (tenant_id, sku, name, base_category, unit_cost_cents)"
                    " VALUES (:t, 'SKU-DEAD-MISS', '缺成本品', '饮料', NULL) RETURNING product_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        # W3A-P2-5: 同仓 1 批有成本 + 1 批 missing -> impact_cents 必须为 None 且披露缺成本
        db.execute(
            text(
                "INSERT INTO std_inventory_snapshots"
                " (tenant_id, snapshot_date, warehouse_id, product_id, on_hand, allocated,"
                "  available, expiry_date, cost_source, unit_cost_cents)"
                " VALUES (:t, '2026-10-30', :w, :p1, 2, 0, 2, '2026-10-01',"
                "         'snapshot_unit', 1000),"
                "        (:t, '2026-10-30', :w, :p2, 5, 0, 5, '2026-10-01', 'missing', NULL)"
            ),
            {"t": t, "w": wh, "p1": p_cost, "p2": p_miss},
        )
        # W3A-P2-4: 两业务员共管大店 c_shared（上期 1 万，本期 1 单带明细全冲 -> 0 店 0 销）
        c_shared = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '共管掉单大店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        for rep_id in ("rep-co-1", "rep-co-2"):
            db.execute(
                text(
                    "INSERT INTO std_assignments"
                    " (tenant_id, customer_id, rep_user_id, valid_from,"
                    "  assignment_source, import_batch_id)"
                    " VALUES (:t, :c, :r, '2026-01-01', 'erp_master', :b)"
                ),
                {"t": t, "c": c_shared, "r": rep_id, "b": bid},
            )
        o_prev = int(
            db.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, order_status, batch_id)"
                    " VALUES (:t, 'SO-PREV-CO', '2026-09-15', now(), :c, :c, 'confirmed', :b)"
                    " RETURNING order_id"
                ),
                {"t": t, "c": c_shared, "b": bid},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents)"
                " VALUES (:t, :o, :p, '箱', 100, 10000, '箱', 100, 6000)"
            ),
            {"t": t, "o": o_prev, "p": p_cost},
        )
        o_cur = int(
            db.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, order_status, batch_id)"
                    " VALUES (:t, 'SO-CUR-CO', '2026-10-15', now(), :c, :c, 'confirmed', :b)"
                    " RETURNING order_id"
                ),
                {"t": t, "c": c_shared, "b": bid},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents)"
                " VALUES (:t, :o, :p, '箱', 20, 10000, '箱', 20, 6000)"
            ),
            {"t": t, "o": o_cur, "p": p_cost},
        )
        o_cur_rev = int(
            db.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, order_status, is_reversal, original_doc_id, batch_id)"
                    " VALUES (:t, 'SO-CUR-CO-REV', '2026-10-16', now(), :c, :c,"
                    "  'confirmed', TRUE, :orig, :b) RETURNING order_id"
                ),
                {"t": t, "c": c_shared, "orig": o_cur, "b": bid},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents)"
                " VALUES (:t, :o, :p, '箱', 20, 10000, '箱', 20, 6000)"
            ),
            {"t": t, "o": o_cur_rev, "p": p_cost},
        )
        db.commit()

    boss = ViewerContext(t, "boss-1", "boss", False)
    flt = CockpitFilters(
        period_start="2026-10-01", period_end="2026-11-01", as_of_date="2026-10-31"
    )
    with as_role(t, "boss-1", "boss") as s:
        res = query_alert_radar(s, boss, flt)
        dead_a = next(
            a for a in res["active_alerts"] if a["category"] == "expired_dead_stock_writeoff"
        )
        assert dead_a["impact_cents"] is None
        assert "缺成本" in dead_a["derivation_note"]

        rep_alerts = [
            a for a in res["active_alerts"] if a["category"] == "rep_performance_anomaly"
        ]
        assert len(rep_alerts) == 2
        # 全额红冲的门店不计入开单店数（开单 0 店）
        assert all("开单 0 店" in a["derivation_note"] for a in rep_alerts)
        # 共管门店在 summary sales_drop_impact_cents 中去重，仅计 1,000,000 分而非 2,000,000 分
        assert res["summary"]["sales_drop_impact_cents"] == 1_000_000
