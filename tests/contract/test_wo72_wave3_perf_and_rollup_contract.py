"""WO-72 Wave 3 契约测试：退货成本类型化列、RLS 普通日汇总表、防脏读触发器与复购周期优化。"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_queries_core import CockpitFilters
from shangmao.api.cockpit_queries_l23 import query_finance
from shangmao.api.cockpit_queries_merch import query_products
from shangmao.api.cockpit_queries_ops import query_operations, query_weekly
from shangmao.api.cockpit_queries_overview import query_overview
from shangmao.connectors.adapters.dealer_bundle import build_standard_package_from_dealer_bundle
from shangmao.db.session import owner_session, rls_session
from shangmao.ingest.tabular_importer import import_package
from shangmao.ontology.concepts import reorder_cycle_alerts, store_lifecycle
from shangmao.reconcile.daily_rollup import (
    can_use_daily_product_rollup,
    can_use_daily_rollup,
    refresh_daily_sales_rollup,
)
from shangmao.reconcile.metrics import net_sales_by_customer

pytestmark = pytest.mark.contract


def _seed_wave3_bundle(tmp_path: Path, tid: str) -> None:
    bdir = tmp_path / f"w3_{tid}"
    bdir.mkdir(parents=True, exist_ok=True)
    (bdir / "stores.csv").write_text(
        "store_id,store_name,area,store_type,tier,salesperson,monthly_target\n"
        "S01,波三甲店,东区,超市,A,rep-a,\n"
        "S02,波三乙店,西区,便利店,B,rep-b,\n",
        encoding="utf-8",
    )
    (bdir / "sales.csv").write_text(
        "order_id,order_doc_no,order_date,store_id,store_name,sku_id,sku_name,category,brand,"
        "quantity,unit,unit_price,amount,cost_price,cost_amount,gross_profit,discount,"
        "is_return,return_amount,return_quantity,salesperson,return_source,data_confidence\n"
        # 甲店 4 单正常销售（覆盖复购周期 >=4 样本 + 有成本 + 赠品 + 缺成本 + 独立退货）
        "O1,,2026-10-01,S01,波三甲店,SKU1,测试饮料,饮品,牌A,"
        "10,箱,50.00,500.00,40.00,400.00,100.00,,false,,,rep-a,erp_sales_flow_report,erp_verified\n"
        "O1,,2026-10-01,S01,波三甲店,SKU1,测试饮料,饮品,牌A,"
        "1,箱,0.00,0.00,0.00,0.00,0.00,,false,,,rep-a,erp_sales_flow_report,erp_verified\n"
        "O2,,2026-10-11,S01,波三甲店,SKU1,测试饮料,饮品,牌A,"
        "5,箱,50.00,250.00,40.00,200.00,50.00,,false,,,rep-a,erp_sales_flow_report,erp_verified\n"
        "O3,,2026-10-21,S01,波三甲店,SKU1,测试饮料,饮品,牌A,"
        "4,箱,50.00,200.00,40.00,160.00,40.00,,false,,,rep-a,erp_sales_flow_report,erp_verified\n"
        "O4,,2026-10-31,S01,波三甲店,SKU1,测试饮料,饮品,牌A,"
        "2,箱,50.00,100.00,40.00,80.00,20.00,,false,,,rep-a,erp_sales_flow_report,erp_verified\n"
        # 独立退货（走 erp_cost_amount_cents = 8000 分）
        "R1,HIST_001,2026-11-05,S01,波三甲店,SKU1,测试饮料,饮品,牌A,"
        "-2,箱,50.00,-100.00,,,-20.00,,true,100.00,2,rep-a,erp_sales_flow_report,erp_verified\n"
        # 乙店 2 单（其中 1 行缺成本 -> partial 毛利；复购样本不足 <4）
        "O5,,2026-10-15,S02,波三乙店,SKU1,测试饮料,饮品,牌A,"
        "3,箱,50.00,150.00,40.00,120.00,30.00,,false,,,rep-b,erp_sales_flow_report,erp_verified\n"
        "O6,,2026-11-01,S02,波三乙店,SKU2,测试无进价品,零食,牌B,"
        "1,箱,60.00,60.00,0.00,0.00,60.00,,false,,,rep-b,erp_sales_flow_report,erp_verified\n",
        encoding="utf-8",
    )
    conv = build_standard_package_from_dealer_bundle(
        bdir,
        tenant_id=tid,
        source_system="haobangni",
        snapshot_date_fallback="2026-11-10",
        export_date_range=("2026-10-01", "2026-11-10"),
    )
    with owner_session() as db:
        rep = import_package(db, conv.package)
        assert rep.batch_id is not None
        # 为业务员 rep-a / rep-b 写入客户归属（测 smb_sales 行级+列级隔离）
        c_rows = dict(
            db.execute(
                text(
                    "SELECT external_code, customer_id FROM std_customers WHERE tenant_id=:t"
                ),
                {"t": tid},
            ).all()
        )
        for code, rep_uid in (("S01", "rep-a"), ("S02", "rep-b")):
            db.execute(
                text(
                    "INSERT INTO std_assignments"
                    " (tenant_id, customer_id, rep_user_id, valid_from,"
                    "  assignment_source, import_batch_id)"
                    " VALUES (:t, :cid, :rep, '2026-01-01', 'erp_master', :bid)"
                ),
                {"t": tid, "cid": int(c_rows[code]), "rep": rep_uid, "bid": rep.batch_id},
            )


def test_wave3_typed_return_cost_without_raw_documents_scan(tmp_path: Path) -> None:
    """退货成本直落 std_return_lines.erp_cost_amount_cents，删掉 raw_documents 仍精确算毛利。"""
    tid = f"t_w3_rc_{uuid.uuid4().hex[:8]}"
    _seed_wave3_bundle(tmp_path, tid)

    with owner_session() as db:
        ec = db.scalar(
            text(
                "SELECT erp_cost_amount_cents FROM std_return_lines WHERE tenant_id=:t"
            ),
            {"t": tid},
        )
        assert ec == 8000
        # 故意删除 raw_documents 中 erp_return_cost 证明查询路径已彻底摆脱 raw_documents 扫描
        deleted = db.execute(
            text(
                "DELETE FROM raw_documents"
                " WHERE tenant_id=:t AND doc_type='erp_return_cost'"
            ),
            {"t": tid},
        ).rowcount
        assert deleted >= 1
        refresh_daily_sales_rollup(db, tid)

    viewer = ViewerContext(tenant_id=tid, user_id="boss", role="boss", is_demo=False)
    flt = CockpitFilters(
        period_start="2026-10-01", period_end="2026-11-11", as_of_date="2026-11-10"
    )
    with rls_session(tid, "boss", "boss", read_only=True) as s:
        assert can_use_daily_rollup(s, tid, include_cost=True, has_product_filter=False)
        ov = query_overview(s, viewer, flt).data["kpi"]
        fin = query_finance(s, viewer, flt).data["kpi"]
        # 有成本销额 1200-退货 100 = 已核销额 1100 元；成本 960-80 = 880 元 -> 毛利一 220 元
        assert ov["covered_sales_cents"] == 110_000
        assert ov["gross_profit_one_cents"] == 22_000
        assert fin["gross_profit_one_cents"] == 22_000
        assert fin["unreversed_return_rows"] == 0


def test_wave3_rollup_parity_with_live_sql_and_dirty_trigger(tmp_path: Path) -> None:
    """日汇总快路径与实时 SQL 全指标分厘一致，且底层 SQL 改动瞬间触发脏标记防陈旧读取。"""
    tid = f"t_w3_par_{uuid.uuid4().hex[:8]}"
    _seed_wave3_bundle(tmp_path, tid)

    viewer = ViewerContext(tenant_id=tid, user_id="boss", role="boss", is_demo=False)
    flt = CockpitFilters(
        period_start="2026-10-01", period_end="2026-11-11", as_of_date="2026-11-10"
    )

    # 1) 日汇总快路径（is_dirty = FALSE）
    with rls_session(tid, "boss", "boss", read_only=True) as s:
        assert can_use_daily_rollup(s, tid, include_cost=True, has_product_filter=False) is True
        ov_ru = query_overview(s, viewer, flt).data
        op_ru = query_operations(s, viewer, flt).data
        wk_ru = query_weekly(s, viewer, flt).data
        cust_ru = net_sales_by_customer(s, tid, flt.period_start, flt.period_end)

    # 2) 手工标脏，走实时 SQL 回退路径
    with owner_session() as db:
        db.execute(
            text("UPDATE rpt_rollup_state SET is_dirty = TRUE WHERE tenant_id = :t"),
            {"t": tid},
        )
    with rls_session(tid, "boss", "boss", read_only=True) as s:
        assert can_use_daily_rollup(s, tid, include_cost=True, has_product_filter=False) is False
        ov_live = query_overview(s, viewer, flt).data
        op_live = query_operations(s, viewer, flt).data
        wk_live = query_weekly(s, viewer, flt).data
        cust_live = net_sales_by_customer(s, tid, flt.period_start, flt.period_end)

    # 全指标分厘等价断言
    assert ov_ru["kpi"] == ov_live["kpi"]
    assert ov_ru["route_distribution"] == ov_live["route_distribution"]
    assert op_ru["kpi"] == op_live["kpi"]
    assert op_ru["daily_series"] == op_live["daily_series"]
    assert op_ru["daily_heatmap"] == op_live["daily_heatmap"]
    assert op_ru["region_performance"] == op_live["region_performance"]
    assert op_ru["store_performance"] == op_live["store_performance"]
    assert wk_ru["weeks"] == wk_live["weeks"]
    assert cust_ru == cust_live

    # 3) 刷新后模拟底层直接 SQL 改价，验证语句级触发器瞬时标脏、绝不读到旧数
    with owner_session() as db:
        refresh_daily_sales_rollup(db, tid)
        assert (
            db.scalar(text("SELECT is_dirty FROM rpt_rollup_state WHERE tenant_id=:t"), {"t": tid})
            is False
        )
        db.execute(
            text(
                "UPDATE std_sales_order_lines"
                " SET trade_unit_price_cents = trade_unit_price_cents + 100"
                " WHERE line_id = ("
                "   SELECT l.line_id FROM std_sales_order_lines l"
                "   JOIN std_sales_orders o ON o.order_id = l.order_id"
                "   WHERE l.tenant_id = :t AND o.doc_no = 'O4' LIMIT 1"
                " )"
            ),
            {"t": tid},
        )
        assert (
            db.scalar(
                text("SELECT COUNT(*) FROM rpt_rollup_dirty_marks WHERE tenant_id=:t"),
                {"t": tid},
            )
            == 1
        )

    with rls_session(tid, "boss", "boss", read_only=True) as s:
        assert can_use_daily_rollup(s, tid, include_cost=True, has_product_filter=False) is False
        ov_after = query_overview(s, viewer, flt).data["kpi"]
        # O4 qty=2, unit_price +100分 -> net_sales +200分（立刻反映，无脏读！）
        assert ov_after["net_sales_cents"] == ov_ru["kpi"]["net_sales_cents"] + 200


def test_wave3_rollup_rls_tenant_and_sales_column_isolation(tmp_path: Path) -> None:
    """日汇总表强制多租户隔离、业务员仅见归属店且列级隔离成本字段。"""
    tid_a = f"t_w3_rls_a_{uuid.uuid4().hex[:8]}"
    tid_b = f"t_w3_rls_b_{uuid.uuid4().hex[:8]}"
    _seed_wave3_bundle(tmp_path, tid_a)
    _seed_wave3_bundle(tmp_path, tid_b)

    # 1) 跨租户不可见
    with rls_session(tid_a, "boss", "boss", read_only=True) as s:
        tenants = set(s.scalars(text("SELECT DISTINCT tenant_id FROM rpt_daily_store_sales")).all())
        assert tenants == {tid_a}

    # 2) 业务员 rep-a 只能看到甲店行，且直查成本列与退货成本列全部被 PG 权限拒绝
    with rls_session(tid_a, "rep-a", "sales", read_only=True) as s:
        names = set(
            s.scalars(
                text(
                    "SELECT DISTINCT c.name"
                    " FROM rpt_daily_store_sales r"
                    " JOIN std_customers c ON c.customer_id = r.customer_id"
                )
            ).all()
        )
        assert names == {"波三甲店"}
        with pytest.raises(ProgrammingError):
            s.execute(text("SELECT gp1_dec FROM rpt_daily_store_sales LIMIT 1"))
    with rls_session(tid_a, "rep-a", "sales", read_only=True) as s, pytest.raises(ProgrammingError):
        s.execute(text("SELECT erp_cost_amount_cents FROM std_return_lines LIMIT 1"))

    # 3) 业务员调用总览与运营看板走日汇总快路径，只见甲店业绩且零成本字段泄漏
    rep_viewer = ViewerContext(tenant_id=tid_a, user_id="rep-a", role="sales", is_demo=False)
    flt = CockpitFilters(
        period_start="2026-10-01", period_end="2026-11-11", as_of_date="2026-11-10"
    )
    with rls_session(tid_a, "rep-a", "sales", read_only=True) as s:
        ov = query_overview(s, rep_viewer, flt).data["kpi"]
        op = query_operations(s, rep_viewer, flt).data
        # 甲店毛销=1050元(105000分)，退货=100元(10000分)，净销=950元(95000分)
        assert ov["gross_sales_cents"] == 105_000
        assert ov["net_sales_cents"] == 95_000
        assert "gross_profit_one_cents" not in ov
        assert [x["store_name"] for x in op["store_performance"]["items"]] == ["波三甲店"]


def test_wave3_reorder_cycle_and_lifecycle_fast_path_parity(tmp_path: Path) -> None:
    """reorder_cycle_alerts 精简模式与全量模式计数完全一致，且 store_lifecycle 无红冲快路径一致。"""
    tid = f"t_w3_rcyc_{uuid.uuid4().hex[:8]}"
    _seed_wave3_bundle(tmp_path, tid)

    with rls_session(tid, "boss", "boss", read_only=True) as s:
        full_rc = reorder_cycle_alerts(s, tid, "2026-11-25")
        summary_only_rc = reorder_cycle_alerts(s, tid, "2026-11-25", summary_only=True)
        capped_rc = reorder_cycle_alerts(s, tid, "2026-11-25", max_alert_items=2)
        assert full_rc.summary == {"overdue": 1, "normal": 0, "insufficient_sample": 2}
        assert summary_only_rc.summary == full_rc.summary
        assert summary_only_rc.items == []
        assert capped_rc.summary == full_rc.summary
        assert len(capped_rc.items) == 2
        assert capped_rc.items[0]["status"] == "overdue"
        assert [x for x in capped_rc.items if x["status"] == "overdue"] == [
            x for x in full_rc.items if x["status"] == "overdue"
        ]

        lc = store_lifecycle(s, tid, "2026-11-25")
        assert lc.summary["total_terminals"] == 2
        by_name = {x["customer_name"]: x for x in lc.items}
        assert by_name["波三甲店"]["order_count"] == 4
        assert by_name["波三甲店"]["last_doc_no"] == "O4"
        assert by_name["波三乙店"]["order_count"] == 2
        assert by_name["波三乙店"]["last_doc_no"] == "O6"


def test_wave3_product_rollup_parity_pure_gift_and_sales_isolation(tmp_path: Path) -> None:
    """商品日汇总表与实时 SQL 在老板/运营（含纯赠品 SKU）分厘等价，且业务员零直读权限。"""
    tid = f"t_w3_prod_{uuid.uuid4().hex[:8]}"
    _seed_wave3_bundle(tmp_path, tid)
    # 额外插入一个“纯赠品行”专属 SKU（无任何收费销售与退货），检验 boss 与 ops 非成本角色口径一致性
    with owner_session() as db:
        oid = db.scalar(
            text("SELECT order_id FROM std_sales_orders WHERE tenant_id=:t AND doc_no='O2'"),
            {"t": tid},
        )
        pid_gift = db.scalar(
            text(
                "INSERT INTO std_products (tenant_id, sku, name, base_category, unit_cost_cents)"
                " VALUES (:t, 'SKU_GIFT_ONLY', '纯赠品试饮装', '赠品试饮', 500)"
                " RETURNING product_id"
            ),
            {"t": tid},
        )
        db.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, is_free_gift,"
                "  unit_cost_cents, cost_amount_cents)"
                " VALUES (:t, :oid, :pid, '箱', 2, 0, '箱', 2, TRUE, 500, 1000)"
            ),
            {"t": tid, "oid": int(oid), "pid": int(pid_gift)},
        )
        refresh_daily_sales_rollup(db, tid)

    flt = CockpitFilters(
        period_start="2026-10-01", period_end="2026-11-11", as_of_date="2026-11-10"
    )
    boss_viewer = ViewerContext(tenant_id=tid, user_id="boss", role="boss", is_demo=False)
    ops_viewer = ViewerContext(tenant_id=tid, user_id="ops-1", role="ops", is_demo=False)
    rep_viewer = ViewerContext(tenant_id=tid, user_id="rep-a", role="sales", is_demo=False)

    # 1) 快路径（is_dirty=FALSE）：boss（含成本，可见纯赠品 SKU）与 ops（无成本，屏蔽纯赠品 SKU）
    with rls_session(tid, "boss", "boss", read_only=True) as s:
        assert (
            can_use_daily_product_rollup(
                s, tid, is_staff=True, include_cost=True, has_customer_scope_filter=False
            )
            is True
        )
        prod_boss_ru = query_products(s, boss_viewer, flt).data
        wk_boss_ru = query_weekly(s, boss_viewer, flt).data
    with rls_session(tid, "ops-1", "ops", read_only=True) as s:
        prod_ops_ru = query_products(s, ops_viewer, flt).data
        wk_ops_ru = query_weekly(s, ops_viewer, flt).data

    # 2) 手工标脏，切回实时 SQL
    with owner_session() as db:
        db.execute(
            text("UPDATE rpt_rollup_state SET is_dirty = TRUE WHERE tenant_id = :t"),
            {"t": tid},
        )
    with rls_session(tid, "boss", "boss", read_only=True) as s:
        prod_boss_live = query_products(s, boss_viewer, flt).data
        wk_boss_live = query_weekly(s, boss_viewer, flt).data
    with rls_session(tid, "ops-1", "ops", read_only=True) as s:
        prod_ops_live = query_products(s, ops_viewer, flt).data
        wk_ops_live = query_weekly(s, ops_viewer, flt).data

    assert prod_boss_ru == prod_boss_live
    assert prod_ops_ru == prod_ops_live
    assert wk_boss_ru == wk_boss_live
    assert wk_ops_ru == wk_ops_live
    assert "SKU_GIFT_ONLY" in {x["sku"] for x in prod_boss_ru["sku_items"]}
    assert "SKU_GIFT_ONLY" not in {x["sku"] for x in prod_ops_ru["sku_items"]}

    # 3) 恢复干净状态，验证 smb_sales 无权直读商品日表，且商品页无缝回退实时隔离口径
    with owner_session() as db:
        refresh_daily_sales_rollup(db, tid)
    with rls_session(tid, "rep-a", "sales", read_only=True) as s:
        assert (
            can_use_daily_product_rollup(
                s, tid, is_staff=False, include_cost=False, has_customer_scope_filter=False
            )
            is False
        )
        with pytest.raises(ProgrammingError):
            s.execute(text("SELECT 1 FROM rpt_daily_product_sales LIMIT 1"))
    with rls_session(tid, "rep-a", "sales", read_only=True) as s:
        prod_rep = query_products(s, rep_viewer, flt).data
        # rep-a 仅归属甲店（只买了 SKU1，没买乙店的 SKU2）
        assert [x["sku"] for x in prod_rep["sku_items"]] == ["SKU1"]
        assert "gross_profit_one_cents" not in prod_rep["sku_items"][0]


def test_wave3_p0_concurrent_dirty_marks_cross_tenant_and_trigger_owner(
    tmp_path: Path, admin_engine
) -> None:
    """Opus 5.6 P0-1/P1-1 回归锁：三种初始态下双连接并发写+刷新绝不丢脏，且跨租户零污染。"""
    tid_a = f"t_w3_cc_a_{uuid.uuid4().hex[:8]}"
    tid_b = f"t_w3_cc_b_{uuid.uuid4().hex[:8]}"
    _seed_wave3_bundle(tmp_path, tid_a)
    _seed_wave3_bundle(tmp_path, tid_b)

    # 1) 验证 4 个标脏触发器函数属主均具备 SUPERUSER 或 BYPASSRLS，确保 FORCE RLS 下必能落痕
    with owner_session() as db:
        owners = db.execute(
            text(
                "SELECT p.proname, r.rolsuper OR r.rolbypassrls"
                " FROM pg_proc p"
                " JOIN pg_namespace n ON n.oid = p.pronamespace"
                " JOIN pg_roles r ON r.oid = p.proowner"
                " WHERE n.nspname = 'public'"
                "   AND p.proname LIKE 'fn_mark_daily_rollup_dirty_%'"
            )
        ).all()
        assert len(owners) == 4
        assert all(bool(ok) for _fn, ok in owners)

    # 2) 三种初始态（TRUE / FALSE / 无状态行）：T1 未提交写入 -> T2 刷新提交 -> T1 提交后必为脏
    for init_mode in ("dirty_true", "dirty_false", "no_state_row"):
        with owner_session() as setup_db:
            refresh_daily_sales_rollup(setup_db, tid_a)
            refresh_daily_sales_rollup(setup_db, tid_b)
            if init_mode == "dirty_true":
                setup_db.execute(
                    text("UPDATE rpt_rollup_state SET is_dirty = TRUE WHERE tenant_id = :t"),
                    {"t": tid_a},
                )
            elif init_mode == "no_state_row":
                setup_db.execute(
                    text("DELETE FROM rpt_rollup_state WHERE tenant_id = :t"),
                    {"t": tid_a},
                )

        # 双连接模拟 T1（普通写入未提交）与 T2（刷新提交）交错
        c1 = admin_engine.connect()
        c2 = admin_engine.connect()
        try:
            t1 = c1.begin()
            # T1 写入一笔修改但暂不提交
            c1.execute(
                text(
                    "UPDATE std_sales_order_lines"
                    " SET trade_unit_price_cents = trade_unit_price_cents + 1"
                    " WHERE line_id = ("
                    "   SELECT l.line_id FROM std_sales_order_lines l"
                    "   JOIN std_sales_orders o ON o.order_id = l.order_id"
                    "   WHERE l.tenant_id = :t AND o.doc_no = 'O4' LIMIT 1"
                    " )"
                ),
                {"t": tid_a},
            )
            # T2 并发刷新 tid_a 并先提交（看不到 T1 未提交行和脏标记）
            from sqlalchemy.orm import Session

            with Session(bind=c2) as s2, s2.begin():
                refresh_daily_sales_rollup(s2, tid_a)
            # T1 随后提交
            t1.commit()
        finally:
            c1.close()
            c2.close()

        # T1 提交后 tid_a 必须被判脏（绝不可读到缺 T1 的旧汇总）；tid_b 保持干净（零跨租户污染）
        with rls_session(tid_a, "boss", "boss", read_only=True) as sa:
            assert (
                can_use_daily_rollup(sa, tid_a, include_cost=True, has_product_filter=False)
                is False
            ), f"init_mode={init_mode} 发生丢脏！"
        with rls_session(tid_b, "boss", "boss", read_only=True) as sb:
            assert (
                can_use_daily_rollup(sb, tid_b, include_cost=True, has_product_filter=False)
                is True
            ), f"init_mode={init_mode} 跨租户误脏了 tid_b！"

    # 3) 同租户双连接并发刷新：咨询锁串行化，绝不撞主键回滚
    from concurrent.futures import ThreadPoolExecutor

    from sqlalchemy.orm import Session as _SaSession

    def _run_refresh() -> dict[str, Any]:
        with _SaSession(bind=admin_engine) as sx, sx.begin():
            return refresh_daily_sales_rollup(sx, tid_a)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_run_refresh)
        f2 = pool.submit(_run_refresh)
        r1 = f1.result()
        r2 = f2.result()
    assert r1["rollup_rows"] > 0
    assert r2["rollup_rows"] == r1["rollup_rows"]
    with rls_session(tid_a, "boss", "boss", read_only=True) as sa:
        assert can_use_daily_rollup(sa, tid_a, include_cost=True, has_product_filter=False) is True


def test_wave3_opus56_p1_parity_edge_cases_and_guardrails(tmp_path: Path, monkeypatch) -> None:
    """Opus 5.6 P1-2..P1-9 回归锁：101/6 退 3 零分差、红冲等价、超期排序与库外密钥。"""
    from shangmao.api.cockpit_queries_l23 import query_procurement
    from shangmao.ingest.redaction import load_or_create_redaction_secret, redact_structured_key
    from shangmao.ingest.standard_package import StandardPackage
    from shangmao.reconcile.metrics import gross_profit_one_cents

    # P1-9: 库外随机密钥文件权限 0600，且同输入同实例稳定、换密钥后摘要变化
    key_home = tmp_path / "sec_home"
    monkeypatch.setenv("SHANGMAO_HOME", str(key_home))
    monkeypatch.delenv("SMB_PII_REDACTION_SECRET", raising=False)
    sec1 = load_or_create_redaction_secret()
    assert len(sec1) == 64
    key_file = key_home / "pii_redaction_secret.key"
    assert key_file.is_file()
    assert (key_file.stat().st_mode & 0o777) == 0o600
    h1 = redact_structured_key("ORD-13800138000-01")
    h2 = redact_structured_key("ORD-13800138000-01")
    assert h1 == h2
    assert "13800138000" not in h1
    # N2: 空密钥文件必须明确报错，绝不静默生成临时密钥
    empty_home = tmp_path / "empty_sec_home"
    empty_home.mkdir()
    (empty_home / "pii_redaction_secret.key").write_text("", encoding="utf-8")
    monkeypatch.setenv("SHANGMAO_HOME", str(empty_home))
    with pytest.raises(RuntimeError, match="脱敏密钥文件为空"):
        load_or_create_redaction_secret()
    monkeypatch.setenv("SHANGMAO_HOME", str(key_home))

    # P1-4 + P1-2 + P1-3 + P1-5 + P1-6 + P1-7 综合实盘数据库校验
    tid = f"t_w3_p1_{uuid.uuid4().hex[:8]}"
    pkg = StandardPackage(
        tenant_id=tid,
        batch_hash=f"p1-{tid}",
        data_cutoff_at="2026-11-30T23:59:59+08:00",
        exporter_name="p1-test",
        source_system="lakala",
        tables={
            "customers": [
                {"external_code": "A01", "name": "甲A测试店", "customer_role": "terminal"},
                {"external_code": "Z99", "name": "乙Z超期店", "customer_role": "terminal"},
            ],
            "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
            "products": [
                {"sku": "SKU-101", "name": "分厘精度品", "base_category": "饮品"},
            ],
            "assignments": [
                {
                    "customer_name": "甲A测试店",
                    "rep_user_id": "rep-1",
                    "valid_from": "2026-01-01",
                    "assignment_source": "erp_master",
                }
            ],
            "sales_orders": [
                # P1-4: 6 件总成本 101 分，退 3 件 -> (3*101)/6 = 50.5 -> 两侧统一 51 分
                {
                    "doc_no": "SO-101",
                    "business_date": "2026-11-01",
                    "customer_name": "甲A测试店",
                    "route_name": "东线",
                },
                # P1-2/P1-3: 无原单红冲单 + 有原单红冲单
                {
                    "doc_no": "SO-REV-ORPHAN",
                    "business_date": "2026-11-02",
                    "customer_name": "甲A测试店",
                    "route_name": "东线",
                    "is_reversal": True,
                },
                # P1-6: Z99 店 4 单形成稳定 5 天复购周期并超期（键序晚于 A01 的 1 单样本不足）
                {
                    "doc_no": "SO-Z1",
                    "business_date": "2026-10-01",
                    "customer_name": "乙Z超期店",
                },
                {
                    "doc_no": "SO-Z2",
                    "business_date": "2026-10-06",
                    "customer_name": "乙Z超期店",
                },
                {
                    "doc_no": "SO-Z3",
                    "business_date": "2026-10-11",
                    "customer_name": "乙Z超期店",
                },
                {
                    "doc_no": "SO-Z4",
                    "business_date": "2026-10-16",
                    "customer_name": "乙Z超期店",
                },
            ],
            "sales_order_lines": [
                {
                    "doc_no": "SO-101",
                    "line_no": "1",
                    "sku": "SKU-101",
                    "trade_unit": "瓶",
                    "trade_qty": "6",
                    "trade_unit_price": "1.00",
                    "base_unit": "瓶",
                    "base_qty": "6",
                    "cost_amount": "1.01",
                },
                {
                    "doc_no": "SO-REV-ORPHAN",
                    "line_no": "1",
                    "sku": "SKU-101",
                    "trade_unit": "瓶",
                    "trade_qty": "1",
                    "trade_unit_price": "1.00",
                    "base_unit": "瓶",
                    "base_qty": "1",
                    "cost_amount": "0.50",
                },
                *[
                    {
                        "doc_no": dn,
                        "line_no": "1",
                        "sku": "SKU-101",
                        "trade_unit": "瓶",
                        "trade_qty": "1",
                        "trade_unit_price": "1.00",
                        "base_unit": "瓶",
                        "base_qty": "1",
                        "cost_amount": "0.50",
                    }
                    for dn in ("SO-Z1", "SO-Z2", "SO-Z3", "SO-Z4")
                ],
            ],
            "returns": [
                {
                    "doc_no": "RT-101",
                    "business_date": "2026-11-05",
                    "customer_name": "甲A测试店",
                }
            ],
            "return_lines": [
                {
                    "doc_no": "RT-101",
                    "line_no": "1",
                    "sku": "SKU-101",
                    "trade_unit": "瓶",
                    "trade_qty": "3",
                    "trade_unit_price": "1.00",
                    "base_unit": "瓶",
                    "base_qty": "3",
                    "order_doc_no": "SO-101",
                    "order_line_no": "1",
                }
            ],
            "inventory_snapshots": [
                # P1-5: partial_lots_sum 100 件中仅 10 件有价 1000 元，绝不能算出 10 元稀释单价
                {
                    "snapshot_date": "2026-11-20",
                    "snapshot_scope": "full",
                    "warehouse_name": "主仓",
                    "sku": "SKU-101",
                    "on_hand": "100",
                    "available": "100",
                    "book_value": "1000.00",
                    "cost_source": "partial_lots_sum",
                }
            ],
        },
        coverage=[
            {"business_date": d, "domain": dom, "status": "complete"}
            for d in ("2026-11-01", "2026-11-02", "2026-11-05")
            for dom in ("sales_lines", "returns", "cost")
        ],
    )
    with owner_session() as db:
        import_package(db, pkg)
        # P1-7: 验证全部五态矛盾 (cost_state, cost_amount) 组合均被导入器明确拒收
        contradictions = [
            ("confirmed_zero", "5.00", "confirmed_zero"),
            ("known_sub_cent", "5.00", "known_sub_cent"),
            ("known_positive", "0.00", "known_positive"),
            ("suspicious_placeholder", "5.00", "suspicious_placeholder"),
            ("missing", "5.00", "missing"),
        ]
        for idx_c, (bad_state, bad_cost, match_pat) in enumerate(contradictions):
            bad_pkg = StandardPackage(
                tenant_id=tid,
                batch_hash=f"p1-bad-{idx_c}-{tid}",
                data_cutoff_at="2026-11-30T23:59:59+08:00",
                exporter_name="p1-test",
                source_system="lakala",
                tables={
                    "customers": [
                        {"external_code": "A01", "name": "甲A测试店", "customer_role": "terminal"}
                    ],
                    "products": [
                        {"sku": "SKU-101", "name": "分厘精度品", "base_category": "饮品"}
                    ],
                    "sales_orders": [
                        {
                            "doc_no": f"SO-BAD-CSTATE-{idx_c}",
                            "business_date": "2026-11-08",
                            "customer_name": "甲A测试店",
                        }
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": f"SO-BAD-CSTATE-{idx_c}",
                            "line_no": "1",
                            "sku": "SKU-101",
                            "trade_unit": "瓶",
                            "trade_qty": "1",
                            "trade_unit_price": "10.00",
                            "base_unit": "瓶",
                            "base_qty": "1",
                            "cost_amount": bad_cost,
                            "cost_state": bad_state,
                        }
                    ],
                },
            )
            with pytest.raises(ValueError, match=match_pat), db.begin_nested():
                import_package(db, bad_pkg)

    flt = CockpitFilters(
        period_start="2026-11-01", period_end="2026-11-10", as_of_date="2026-11-09"
    )
    boss_v = ViewerContext(tenant_id=tid, user_id="boss", role="boss", is_demo=False)
    ops_v = ViewerContext(tenant_id=tid, user_id="ops-1", role="ops", is_demo=False)
    rep_v = ViewerContext(tenant_id=tid, user_id="rep-1", role="sales", is_demo=False)

    # 1) 快路径（含 P1-2/P1-3/P1-4）
    fast_snap: dict[str, Any] = {}
    for label, v in (("boss", boss_v), ("ops", ops_v), ("sales", rep_v)):
        with rls_session(tid, v.user_id, v.role, read_only=True) as s:
            fast_snap[label] = {
                "ov": query_overview(s, v, flt).data,
                "wk": query_weekly(s, v, flt).data,
                "pr": query_products(s, v, flt).data,
            }
            if label == "boss":
                # P1-5: partial_lots_sum 保留已知货值，但绝不稀释 unit_cost_cents
                proc_flt = CockpitFilters(
                    period_start="2026-11-01", period_end="2026-11-21", as_of_date="2026-11-20"
                )
                proc = query_procurement(s, v, proc_flt).data
                sku_inv = next(x for x in proc["stock_items"] if x["sku"] == "SKU-101")
                assert sku_inv["stock_value_cents"] == 100_000
                chart_item = next(x for x in proc["sku_chart"] if x["label"] == "SKU-101")
                assert chart_item["barValue"] is None
                # P1-6: 慢路径（带红冲）max_alert_items=1 必须返回超期的 Z99，绝不能被 A01 挤掉
                rc = reorder_cycle_alerts(
                    s, tid, "2026-11-20", dim_key=None, max_alert_items=1
                )
                assert rc.summary["overdue"] == 1
                assert len(rc.items) == 1
                assert rc.items[0]["status"] == "overdue"
                assert rc.items[0]["customer_name"] == "乙Z超期店"
                # P1-4: gross_profit_one_cents 也与驾驶舱一致
                gp1_m, miss_m, _ = gross_profit_one_cents(
                    s, tid, flt.period_start, flt.period_end
                )
                assert miss_m == 0
                assert gp1_m == fast_snap["boss"]["ov"]["kpi"]["gross_profit_one_cents"]

    # 2) 标脏回退实时 SQL，验证 boss/ops/sales 三角色零分差等价
    with owner_session() as db:
        db.execute(
            text("UPDATE rpt_rollup_state SET is_dirty = TRUE WHERE tenant_id = :t"),
            {"t": tid},
        )
    for label, v in (("boss", boss_v), ("ops", ops_v), ("sales", rep_v)):
        with rls_session(tid, v.user_id, v.role, read_only=True) as s:
            live_ov = query_overview(s, v, flt).data
            live_wk = query_weekly(s, v, flt).data
            live_pr = query_products(s, v, flt).data
            assert fast_snap[label]["ov"] == live_ov, f"{label} overview mismatch"
            assert fast_snap[label]["wk"] == live_wk, f"{label} weekly mismatch"
            assert fast_snap[label]["pr"] == live_pr, f"{label} products mismatch"
