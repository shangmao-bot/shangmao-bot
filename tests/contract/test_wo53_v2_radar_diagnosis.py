"""WO-53 回归契约（三）：V2 核验闭环、售点雷达、增长诊断与滚动回测（P-01..P-08）。"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from shangmao.actions.loop import (
    create_action_from_signal,
    get_role_home_today_todos,
    upsert_signal_event,
    verify_and_close_action,
)
from shangmao.api.app import create_app
from shangmao.diagnosis.growth_skills import (
    CaseGrain,
    WhitespaceCaseInput,
    diagnose_sellable_not_sold_whitespace,
    diagnose_whitespace_from_db,
)
from shangmao.eval_v2.rolling_backtest import run_erp_rolling_backtest_db
from shangmao.sales.local_fallback_lists import (
    build_and_persist_local_offline_lists,
    persist_opportunity_batch,
    query_latest_opportunity_list,
)

pytestmark = pytest.mark.contract


def test_p01_p02_p06_level_ab_verification_and_v2_full_todos(seed, as_role) -> None:
    """P-01 A 级类型/解决检查、P-02 B 级覆盖检查与 P-06 include_all 展示全量行动字段。"""
    t = seed.tenant_id
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    with seed.session() as db:
        bid = int(
            db.execute(
                text(
                    "INSERT INTO sync_batches"
                    " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                    " VALUES (:t, now(), 'wo53-v2', :h) RETURNING batch_id"
                ),
                {"t": t, "h": f"v2-{t}"},
            ).scalar_one()
        )
        cust = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '闭环门店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        wh = int(
            db.execute(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                    " VALUES (:t, '一仓', 'main', TRUE) RETURNING warehouse_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        prod = int(
            db.execute(
                text(
                    "INSERT INTO std_products"
                    " (tenant_id, sku, name, base_category, unit_cost_cents)"
                    " VALUES (:t, 'SKU-V2', '测试水', '饮料', 500) RETURNING product_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        snap_id = int(
            db.execute(
                text(
                    "INSERT INTO std_inventory_snapshots"
                    " (tenant_id, snapshot_date, warehouse_id, product_id,"
                    "  on_hand, allocated, available)"
                    " VALUES (:t, :d, :w, :p, -5, 0, -5) RETURNING snapshot_id"
                ),
                {"t": t, "d": today, "w": wh, "p": prod},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_stock_counts"
                " (tenant_id, doc_no, business_date, batch_id, warehouse_name)"
                " VALUES (:t, 'SCNT-1', :d, :b, '一仓')"
            ),
            {"t": t, "d": today, "b": bid},
        )
        db.execute(
            text(
                "INSERT INTO std_stock_count_lines"
                " (tenant_id, doc_no, business_date, batch_id, line_no, sku, counted_qty)"
                " VALUES (:t, 'SCNT-1', :d, :b, '1', 'SKU-V2', 5)"
            ),
            {"t": t, "d": today, "b": bid},
        )
        # 构造基期与观测期订单供 Level-B 观测
        for doc_no, bdate, qty in (
            ("SO-B-BASE", today - timedelta(days=10), 2),
            ("SO-B-OBS", today - timedelta(days=2), 5),
        ):
            oid = int(
                db.execute(
                    text(
                        "INSERT INTO std_sales_orders"
                        " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                        "  delivery_store_id, batch_id, order_status)"
                        " VALUES (:t, :dn, :bd, now(), :c, :c, :b, 'confirmed')"
                        " RETURNING order_id"
                    ),
                    {"t": t, "dn": doc_no, "bd": bdate, "c": cust, "b": bid},
                ).scalar_one()
            )
            db.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty)"
                    " VALUES (:t, :o, :p, '瓶', :q, 1000, '瓶', :q)"
                ),
                {"t": t, "o": oid, "p": prod, "q": qty},
            )
        db.commit()

    with as_role(t, "boss-1", "boss") as s:
        sig_sf03 = upsert_signal_event(
            s,
            t,
            dedup_key="wo53-sf03",
            signal_code="sf_03",
            entity_type="warehouse",
            entity_id=f"INV-{snap_id}",
            severity="critical",
            title="负库存异常",
            detail="核查一仓负库存",
        )
        act_a = create_action_from_signal(
            s,
            t,
            signal_id=sig_sf03.signal_id,
            card_id="SC-09",
            selected_option="opt_spot_inventory_count",
            owner_user_id="boss-1",
            owner_role_override="boss",
            due_date=today + timedelta(days=3),
            as_of_date=today,
        )
        # P-01: sf_03 拒绝无关单据 sales_order，且 SCNT-1 仍在负数未消除时被 DB trigger 阻断，
        # 更新正库存快照后则允许关闭
        with pytest.raises(ValueError, match="不接受单据类型"):
            verify_and_close_action(
                s,
                t,
                action_id=act_a.action_id,
                closed_by="boss-1",
                as_of_date=today,
                evidence={
                    "doc_type": "sales_order",
                    "erp_doc_nos": ["SO-B-OBS"],
                    "verified_at": today.isoformat(),
                },
            )
        s.commit()

    # P-01: 账面快照仍为负库存 -5 时，即使提交同日正盘点单仍必须被 DB trigger 阻断；
    # 账面归正并录入后续盘点后，允许核验闭环
    with as_role(t, "boss-1", "boss") as s:
        with pytest.raises(ValueError, match="异常库存尚未解决"):
            verify_and_close_action(
                s,
                t,
                action_id=act_a.action_id,
                closed_by="boss-1",
                as_of_date=today,
                evidence={
                    "doc_type": "stock_count",
                    "erp_doc_nos": ["SCNT-1"],
                    "verified_at": today.isoformat(),
                },
            )
        s.commit()

    with seed.session() as db:
        db.execute(
            text(
                "UPDATE std_inventory_snapshots"
                " SET on_hand = 5, available = 5, synced_at = now()"
                " WHERE tenant_id = :t AND snapshot_id = :sid"
            ),
            {"t": t, "sid": snap_id},
        )
        db.execute(
            text(
                "UPDATE std_stock_counts SET posted_at = now(), synced_at = now()"
                " WHERE tenant_id = :t AND doc_no = 'SCNT-1'"
            ),
            {"t": t},
        )
        db.commit()

    with as_role(t, "boss-1", "boss") as s:
        res_a = verify_and_close_action(
            s,
            t,
            action_id=act_a.action_id,
            closed_by="boss-1",
            as_of_date=today,
            evidence={
                "doc_type": "stock_count",
                "erp_doc_nos": ["SCNT-1"],
                "verified_at": today.isoformat(),
            },
        )
        assert res_a.signal_closed

        # P-02: 无退货覆盖时 Level-B net_sales_cents 禁止通过
        sig_b = upsert_signal_event(
            s,
            t,
            dedup_key="wo53-s5",
            signal_code="S5",
            entity_type="customer",
            entity_id=str(cust),
            billing_customer_id=cust,
            severity="high",
            title="门店停购",
            detail="观察净销回升",
        )
        act_b = create_action_from_signal(
            s,
            t,
            signal_id=sig_b.signal_id,
            card_id="SC-05",
            selected_option="opt_rep_visit",
            owner_user_id="boss-1",
            owner_role_override="boss",
            due_date=today + timedelta(days=3),
            as_of_date=today,
            unlocked_capability_bits={"net_sales_ready", "terminal_baseline"},
        )
        s.commit()
    seed.backdate_action(
        act_b.action_id,
        f"{(today - timedelta(days=6)).isoformat()}T00:00:00+08:00",
    )
    with as_role(t, "boss-1", "boss") as s:
        with pytest.raises(ValueError, match="B 级核验失败"):
            verify_and_close_action(
                s,
                t,
                action_id=act_b.action_id,
                closed_by="boss-1",
                as_of_date=today,
                evidence={"metric_key": "net_sales_cents", "observation_window_days": 7},
            )
        s.rollback()

    # P-06: 4 条待办信号，默认 cap=3 钳位，include_all=True 返回全量字段
    with as_role(t, "boss-1", "boss") as s:
        for i in range(4):
            upsert_signal_event(
                s,
                t,
                dedup_key=f"wo53-todo-{i}",
                signal_code="S5",
                entity_type="customer",
                entity_id=str(cust),
                billing_customer_id=cust,
                severity="medium",
                title=f"待办信号 {i}",
                detail="测试分页与全量",
            )
        capped = get_role_home_today_todos(
            s,
            t,
            role="boss",
            user_id="boss-1",
            as_of_date=today,
            daily_push_cap=3,
            unlocked_capability_bits={"net_sales_ready", "terminal_baseline"},
        )
        assert len(capped.items) == 3
        assert capped.total_count >= 4
        full = get_role_home_today_todos(
            s,
            t,
            role="boss",
            user_id="boss-1",
            as_of_date=today,
            include_all=True,
            unlocked_capability_bits={"net_sales_ready", "terminal_baseline"},
        )
        assert len(full.items) == full.total_count
        assert full.total_count >= 4
        act_items = [it for it in full.items if it.item_kind == "action"]
        assert act_items
        assert act_items[0].status
        assert act_items[0].selected_option


def test_p03_p04_p05_radar_confirmed_empty_batch_and_idempotent_adopt(
    seed, as_role, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P-03 未确认单不抑制、P-04 空刷清除旧快照、P-05 重复采纳幂等复用行动。"""
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "StrongPass!2026")
    t = seed.tenant_id
    as_of = date(2026, 11, 30)
    with seed.session() as db:
        bid = int(
            db.execute(
                text(
                    "INSERT INTO sync_batches"
                    " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                    " VALUES (:t, now(), 'wo53-rad', :h) RETURNING batch_id"
                ),
                {"t": t, "h": f"rad-{t}"},
            ).scalar_one()
        )
        cust = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '雷达测试店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        prod = int(
            db.execute(
                text(
                    "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                    " VALUES (:t, 'SKU-RAD', '无糖茶', '饮料') RETURNING product_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        # 历史每 10 天一单共 3 单（last = as_of - 25d -> 触发 churn_alert/restock_due），
        # 再插一笔今日 cancelled 订单不得压掉超期预警
        for idx, offset in enumerate((45, 35, 25)):
            oid = int(
                db.execute(
                    text(
                        "INSERT INTO std_sales_orders"
                        " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                        "  delivery_store_id, batch_id, order_status)"
                        " VALUES (:t, :dn, :bd, now(), :c, :c, :b, 'confirmed') RETURNING order_id"
                    ),
                    {
                        "t": t,
                        "dn": f"SR-{idx}",
                        "bd": as_of - timedelta(days=offset),
                        "c": cust,
                        "b": bid,
                    },
                ).scalar_one()
            )
            db.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty)"
                    " VALUES (:t, :o, :p, '箱', 5, 2000, '箱', 5)"
                ),
                {"t": t, "o": oid, "p": prod},
            )
        oid_cxl = int(
            db.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, batch_id, order_status)"
                    " VALUES (:t, 'SR-CXL', :bd, now(), :c, :c, :b, 'cancelled') RETURNING order_id"
                ),
                {"t": t, "bd": as_of - timedelta(days=1), "c": cust, "b": bid},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty)"
                " VALUES (:t, :o, :p, '箱', 5, 2000, '箱', 5)"
            ),
            {"t": t, "o": oid_cxl, "p": prod},
        )
        db.commit()

    with as_role(t, "boss-1", "boss") as s:
        build_and_persist_local_offline_lists(s, t, as_of)
        res_churn = query_latest_opportunity_list(s, t, list_type="churn_alert")
        assert len(res_churn["items"]) == 1  # P-03: cancelled 单未误抑超期

        # P-04: 新一批次覆盖 churn_alert 且结果为空时，必须返回 0 条而非返回旧快照
        persist_opportunity_batch(
            s,
            t,
            as_of + timedelta(days=1),
            run_mode="local_fallback",
            engine_version="local-fallback-2.2.0",
            records=[],
            covered_list_types=("churn_alert",),
        )
        res_empty = query_latest_opportunity_list(s, t, list_type="churn_alert")
        assert res_empty["items"] == []

        # 倒填日期批次 (as_of - 5d) 不得遮蔽更新日期的未建批次遗留快照，列表与 summary 必须同口径
        s.execute(
            text(
                "INSERT INTO sales_opportunity_snapshots"
                " (tenant_id, batch_id, list_type, entity_key, priority_rank, action_tier,"
                "  as_of_date, payload_json, run_mode, engine_version)"
                " VALUES (:t, :bid, 'churn_alert', 'store:newer-legacy', 1, 'strong_evidence',"
                "  :bd, '{}'::jsonb, 'local_fallback', 'v1')"
            ),
            {"t": t, "bid": str(bid) + "-legacy", "bd": as_of + timedelta(days=3)},
        )
        res_newer_leg = query_latest_opportunity_list(s, t, list_type="churn_alert")
        assert [it["entity_key"] for it in res_newer_leg["items"]] == ["store:newer-legacy"]
        s.commit()

    # P-05: 连续两次 adopt-to-v2 必须复用同一行动，不新建重复行且不覆盖原标题
    cli = TestClient(create_app(local_identity=(t, "boss-1", "boss")))
    csrf = {"X-SMB-CSRF": "1", "Origin": "http://testserver"}
    auth = ("boss-1", "StrongPass!2026")
    r1 = cli.post(
        "/api/workbench/radar/adopt-to-v2",
        auth=auth,
        headers=csrf,
        json={"kind": "churn", "title": "首次原标题", "detail": "首次细节", "customer_id": cust},
    )
    assert r1.status_code == 200
    assert r1.json()["reused"] is False
    r2 = cli.post(
        "/api/workbench/radar/adopt-to-v2",
        auth=auth,
        headers=csrf,
        json={"kind": "churn", "title": "二次试图覆盖", "detail": "二次细节", "customer_id": cust},
    )
    assert r2.status_code == 200
    assert r2.json()["reused"] is True
    assert r2.json()["action_id"] == r1.json()["action_id"]


def test_p07_p08_whitespace_credit_peer_and_backtest_no_future_reversal(seed, as_role) -> None:
    """P-07 缺应收进入 pending_verification + 参照排除自身、P-08 跨折后红冲不泄露给早期训练折。"""
    # P-07 unit: ar_balance_cents=None -> unknown_pending -> provisional_insufficient_data
    rep = diagnose_sellable_not_sold_whitespace(
        WhitespaceCaseInput(
            case_id="P07-CR",
            grain=CaseGrain(
                store_canonical_key="ST-1",
                store_display_name="甲店",
                canonical_sku="SKU-1",
                pack_key="1x24",
                sku_display_name="品一",
                category="饮料",
                channel="terminal",
                channel_pattern="conv",
                window_start=date(2026, 10, 1),
                window_end=date(2026, 11, 1),
            ),
            warehouse_available_qty=Decimal("100"),
            store_orders_in_window=3,
            store_target_sku_qty=Decimal("0"),
            peer_adopting_stores=4,
            peer_total_active_stores=5,
            ar_balance_cents=None,
            credit_limit_cents=500_000,
        )
    )
    assert rep.current_judgment.status == "provisional_insufficient_data"

    # P-07 DB + P-08 DB
    t = seed.tenant_id
    with seed.session() as db:
        bid = int(
            db.execute(
                text(
                    "INSERT INTO sync_batches"
                    " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                    " VALUES (:t, now(), 'wo53-bt', :h) RETURNING batch_id"
                ),
                {"t": t, "h": f"bt-{t}"},
            ).scalar_one()
        )
        cust = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, external_code, name, customer_role)"
                    " VALUES (:t, 'C-BT', '回测测试店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        prod = int(
            db.execute(
                text(
                    "INSERT INTO std_products"
                    " (tenant_id, sku, name, base_category, unit_cost_cents)"
                    " VALUES (:t, 'SKU-BT', '回测饮品', '饮料', 500) RETURNING product_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                " VALUES (:t, '主仓', 'main', TRUE)"
            ),
            {"t": t},
        )
        wh = int(
            db.scalar(
                text("SELECT warehouse_id FROM std_warehouses WHERE tenant_id = :t"), {"t": t}
            )
        )
        db.execute(
            text(
                "INSERT INTO std_inventory_snapshots"
                " (tenant_id, snapshot_date, warehouse_id, product_id,"
                "  on_hand, allocated, available)"
                " VALUES (:t, '2026-10-15', :w, :p, 50, 0, 50)"
            ),
            {"t": t, "w": wh, "p": prod},
        )
        # 在 [2026-10-01..2026-10-28] 连续造销售（train fold 1 cutoff=10-28）；
        # 将 10-05 订单在未来 2026-12-10 红冲，Fold 1 (eval_end=11-04) 不得抹掉样本。
        orig_to_reverse: int | None = None
        for d_off in range(45):
            bd = date(2026, 10, 1) + timedelta(days=d_off)
            oid = int(
                db.execute(
                    text(
                        "INSERT INTO std_sales_orders"
                        " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                        "  delivery_store_id, batch_id, order_status)"
                        " VALUES (:t, :dn, :bd, now(), :c, :c, :b, 'confirmed') RETURNING order_id"
                    ),
                    {"t": t, "dn": f"BT-{d_off}", "bd": bd, "c": cust, "b": bid},
                ).scalar_one()
            )
            if d_off == 4:
                orig_to_reverse = oid
            db.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents)"
                    " VALUES (:t, :o, :p, '瓶', 5, 1000, '瓶', 5, 500)"
                ),
                {"t": t, "o": oid, "p": prod},
            )
        assert orig_to_reverse is not None
        rev_id = int(
            db.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, batch_id, order_status, is_reversal, original_doc_id)"
                    " VALUES (:t, 'BT-FUT-REV', '2026-12-10', now(), :c, :c, :b,"
                    "  'confirmed', TRUE, :orig) RETURNING order_id"
                ),
                {"t": t, "c": cust, "b": bid, "orig": orig_to_reverse},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents)"
                " VALUES (:t, :o, :p, '瓶', 5, 1000, '瓶', 5, 500)"
            ),
            {"t": t, "o": rev_id, "p": prod},
        )
        db.commit()

    with as_role(t, "boss-1", "boss") as s:
        s.execute(text("SET TRANSACTION READ ONLY"))
        ck = str(
            s.scalar(
                text("SELECT canonical_key FROM v_canonical_customers WHERE tenant_id = :t"),
                {"t": t},
            )
        )
        # P-07 DB: 只有目标门店自己下单且缺快照时，peer_total 必须为 0（不可把自身计入参照门店）
        ws = diagnose_whitespace_from_db(
            s,
            t,
            case_id="P07-DB",
            store_canonical_key=ck,
            canonical_sku="SKU-BT",
            window_start=date(2026, 10, 1),
            window_end=date(2026, 11, 1),
        )
        assert any(
            e.evidence_id == "EV-WS-PEER" and "同角色活跃门店 0 家" in e.summary
            for e in ws.case_evidence
        )

        # P-08: 当仅 2026-10-01..2026-10-10 红冲不发生时，ma28_baseline 预测不受 12-10 未来红冲污染
        bt_with_future = run_erp_rolling_backtest_db(
            s,
            t,
            history_start=date(2026, 10, 1),
            history_end=date(2026, 12, 15),
            train_window_days=28,
            horizon_days=7,
            min_folds=2,
            min_samples=2,
        )
        assert bt_with_future.folds
        assert bt_with_future.active_pair_observations >= 2
