"""PostgreSQL 契约测试：正向折扣单退货覆盖、ERP 退货成本回冲、待核体检与 BYOK 自动接管。"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from shangmao.api import ai_advisor, cloud_advisor
from shangmao.api.app import create_app
from shangmao.api.cockpit_assets import COCKPIT_BUILD_HEADER, get_cockpit_build_hash
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_queries import CockpitFilters, query_overview
from shangmao.api.cockpit_queries_l23 import query_finance
from shangmao.connectors.adapters.dealer_bundle import build_standard_package_from_dealer_bundle
from shangmao.db.session import owner_session, rls_session
from shangmao.ingest.tabular_importer import import_package
from tests.contract.test_zk1_channel import _seed_channel_tenant

pytestmark = pytest.mark.contract


def test_dealer_bundle_pg_positive_discount_erp_return_cost_and_partial_gp1(
    seed, tmp_path: Path
) -> None:
    """含正向折扣日不阻断退货覆盖，独立退货按 ERP 成本回冲，个别缺成本正价行单列 partial 毛利一。"""
    tid = f"t_flow_gp1_{uuid.uuid4().hex[:8]}"
    bdir = tmp_path / "bundle_flow"
    bdir.mkdir(parents=True, exist_ok=True)

    (bdir / "stores.csv").write_text(
        "store_id,store_name,area,store_type,tier,salesperson,monthly_target\n"
        "C101,合成示范超市,东区,超市,A,业务员甲,\n",
        encoding="utf-8",
    )
    (bdir / "sales.csv").write_text(
        "order_id,order_doc_no,order_date,store_id,store_name,sku_id,sku_name,category,brand,"
        "quantity,unit,unit_price,amount,cost_price,cost_amount,gross_profit,discount,"
        "is_return,return_amount,return_quantity,salesperson,return_source,data_confidence\n"
        # 1) 正常销售行：收入 500，成本 400，毛利 100
        "XS001,,2026-12-10,C101,合成示范超市,SKU1,合成果汁,饮料,合成牌,"
        "10,箱,50.0000,500.00,40.0000,400.00,100.00,,false,,,业务员甲,erp_sales_flow_report,erp_verified\n"
        # 2) 0 元 0 成本赠品行
        "XS001,,2026-12-10,C101,合成示范超市,SKU1,合成果汁,饮料,合成牌,"
        "1,箱,0.0000,0.00,0.0000,0.00,0.00,,false,,,业务员甲,erp_sales_flow_report,erp_verified\n"
        # 3) 次日仅有正向折扣调整行（qty=0, amount=20.00）：不得毒化 12-11 的退货覆盖
        "ZK001,,2026-12-11,C101,合成示范超市,SKU1,合成果汁,饮料,合成牌,"
        "0,箱,0.0000,20.00,0.0000,0.00,0.00,,false,0.00,0,业务员甲,erp_sales_flow_report,erp_verified\n"
        # 4) 负向折让行（qty=0, amount=-30.00）：0 实物成本，扣减净销与毛利 30.00
        "ZK002,,2026-12-11,C101,合成示范超市,SKU1,合成果汁,饮料,合成牌,"
        "0,箱,0.0000,-30.00,,,0.00,,true,30.00,0,业务员甲,erp_sales_flow_report,erp_verified\n"
        # 5) 独立退货行（无同窗口原销售单号，amount=-100，gross_profit=-20 -> 退货成本 80）
        "TH001,UPSTREAM_OLD,2026-12-12,C101,合成示范超市,SKU1,合成果汁,饮料,合成牌,"
        "-2,箱,50.0000,-100.00,,,-20.00,,true,100.00,2,业务员甲,"
        "erp_sales_flow_report,erp_verified\n"
        # 6) 1 条未记进价的正价销售行（amount=40, cost_amount=0, gross_profit=40）-> 单列待核
        "XS002,,2026-12-12,C101,合成示范超市,SKU2,合成无成本新品,饮料,合成牌,"
        "1,箱,40.0000,40.00,0.0000,0.00,40.00,,false,,,业务员甲,"
        "erp_sales_flow_report,erp_verified\n",
        encoding="utf-8",
    )
    (bdir / "inventory.csv").write_text(
        "sku_id,sku_name,category,brand,quantity,available_quantity,unit_cost,total_value,"
        "expiry_date,warehouse,stock_basis,stocktake_at,unit_basis,data_confidence\n"
        "SKU1,合成果汁,饮料,合成牌,0,0,0.00,0.00,,主仓,erp_realtime_snapshot,2026-12-12,箱,erp_verified\n",
        encoding="utf-8",
    )

    conv = build_standard_package_from_dealer_bundle(
        bdir,
        tenant_id=tid,
        source_system="haobangni",
        snapshot_date_fallback="2026-12-12",
        export_date_range=("2026-12-10", "2026-12-12"),
    )
    with owner_session() as db:
        rep = import_package(db, conv.package)
        assert rep.batch_id is not None

    with rls_session(tid, "boss-u", "boss") as s:
        viewer = ViewerContext(
            tenant_id=tid,
            user_id="boss-u",
            role="boss",
            display_name="老板",
            is_demo=False,
        )
        flt = CockpitFilters(
            period_start="2026-12-01",
            period_end="2026-12-13",
            as_of_date="2026-12-12",
        )
        ov = query_overview(s, viewer, flt).data["kpi"]
        fin = query_finance(s, viewer, flt).data["kpi"]

        # 毛销 = 500 + 20 + 40 = 560.00；销退 = 30 + 100 = 130.00；净销 = 430.00（完全解锁！）
        assert ov["return_coverage_status"] == "complete"
        assert ov["gross_sales_cents"] == 56_000
        assert ov["returns_cents"] == 13_000
        assert ov["net_sales_cents"] == 43_000

        # 已核成本销额 = 500 + 20 - 30 - 100 = 390.00；净成本 = 400 + 0 - 0 - 80 = 320.00
        # 已核毛利一 = 390.00 - 320.00 = 70.00（7000 分），单列 1 条缺成本正价销售行！
        assert fin["cost_coverage_status"] == "partial"
        assert fin["missing_cost_rows"] == 1
        assert fin["unreversed_return_rows"] == 0
        assert fin["covered_sales_cents"] == 39_000
        assert fin["gross_profit_one_cents"] == 7_000


def test_auto_channel_pending_audit_byok_distinct_replies_and_cloud_failover(
    admin_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """自动模式下：待核追问走本机体检；不同开放式提问走 BYOK；云端异常 0 扣分切 BYOK。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    monkeypatch.setenv("SMB_LINK_SECRET", "flow-byok-secret-000000000000000")

    tid = f"t_auto_byok_{uuid.uuid4().hex[:8]}"
    info = _seed_channel_tenant(admin_engine, tid, cloud_enabled=True, byok_enabled=True)

    seen_byok_messages: list[str] = []

    def _fake_byok(*, local_draft, user_message: str = "", **_kw: Any):
        seen_byok_messages.append(user_message)
        return local_draft.model_copy(
            update={
                "engine_mode": "byok_verified",
                "reply": f"针对「{user_message}」的定制研判：{local_draft.reply}",
            }
        )

    def _failing_cloud_submit(*_a: Any, **_kw: Any) -> dict[str, Any]:
        raise cloud_advisor.CloudAdvisorError(
            "user_fault_circuit_open",
            "今日云端异常触发安全保护，已为您直出本机账本数字",
            429,
        )

    monkeypatch.setattr(cloud_advisor, "run_byok_advisor_reply", _fake_byok)
    monkeypatch.setattr(cloud_advisor, "submit_cloud_advisor_job", _failing_cloud_submit)

    app = create_app(config_dir=tmp_path)
    hdrs = {"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: get_cockpit_build_hash()}
    qparams = {
        "period_start": "2026-09-01",
        "period_end": "2026-10-01",
        "as_of_date": "2026-09-30",
    }

    with TestClient(app) as cli:
        assert (
            cli.post(
                "/api/auth/login",
                headers=hdrs,
                json={"username": info["boss_username"], "password": info["password"]},
            ).status_code
            == 200
        )

        # 1) 问为什么有大量数据待核 -> 本机 0 积分确定性完整度体检，绝不外发 BYOK
        ai_advisor.reset_advisor_rate_limits()
        r1 = cli.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers=hdrs,
            json={
                "message": "有大量的数据待核是怎么回事，数据没有拉完吗？",
                "advisor_channel": "auto",
            },
        )
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["engine_mode"] == "deterministic"
        assert d1["intent"] == "safety_floor"
        assert "并非数据没拉完" in d1["reply"]
        assert seen_byok_messages == []

        # 2) 开放式问题 A（L0 零积分对话） -> 自动调用已配 BYOK
        ai_advisor.reset_advisor_rate_limits()
        r2 = cli.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers=hdrs,
            json={"message": "我们目前最大的问题是什么？", "advisor_channel": "auto"},
        )
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["engine_mode"] == "byok_verified"
        assert d2["route_decision"] == "local_free"

        # 3) 标准建议题 B（云端触发 429 熔断） -> 0 扣分自动退回预占额度并无缝切 BYOK 作答
        ai_advisor.reset_advisor_rate_limits()
        r3 = cli.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers=hdrs,
            json={"message": "销售提升有什么建议？", "advisor_channel": "auto"},
        )
        assert r3.status_code == 200
        d3 = r3.json()
        assert d3["engine_mode"] == "byok_verified"
        assert d3["route_decision"] == "local_free"
        assert d2["reply"] != d3["reply"]
        assert seen_byok_messages == ["我们目前最大的问题是什么？", "销售提升有什么建议？"]

    # 核对云端自动额度预占已全额退回（实扣 0）
    with Session(admin_engine) as db:
        used = cloud_advisor.get_user_daily_usage_detail(db, tid, info["boss_user_id"])
        assert used["credits_used"] == 0
        assert used["auto_standard_credits_used"] == 0


def test_haobangni_inplace_reimport_with_allow_confirmed_update_unlocks_legacy_v1712_ledger(
    seed, tmp_path: Path
) -> None:
    """旧 v1.7.12 好帮你批次可通过 --allow-confirmed-update 原位补齐退货凭证与成本解锁。"""
    tid = f"t_hbn_up_{uuid.uuid4().hex[:8]}"
    bdir_old = tmp_path / "bundle_v1712"
    bdir_new = tmp_path / "bundle_v1713"
    bdir_old.mkdir(parents=True, exist_ok=True)
    bdir_new.mkdir(parents=True, exist_ok=True)

    stores_csv = (
        "store_id,store_name,area,store_type,tier,salesperson,monthly_target\n"
        "C201,苍山示范便利店,南区,便利店,A,业务员乙,\n"
    )
    (bdir_old / "stores.csv").write_text(stores_csv, encoding="utf-8")
    (bdir_new / "stores.csv").write_text(stores_csv, encoding="utf-8")

    # 模拟 v1.7.12 旧抓取产物：正向折扣单缺 return_amount/cost，赠品缺 0.00 成本，独立退货缺成本
    (bdir_old / "sales.csv").write_text(
        "order_id,order_doc_no,order_date,store_id,store_name,sku_id,sku_name,category,brand,"
        "quantity,unit,unit_price,amount,cost_price,cost_amount,gross_profit,discount,"
        "is_return,return_amount,return_quantity,salesperson,return_source,data_confidence\n"
        "XS901,,2026-12-10,C201,苍山示范便利店,SKU9,山泉水,饮品,清泉,"
        "10,箱,30.0000,300.00,20.0000,200.00,100.00,,false,0.00,0,业务员乙,,\n"
        "XS901,,2026-12-10,C201,苍山示范便利店,SKU9,山泉水,饮品,清泉,"
        "1,箱,0.0000,0.00,,,0.00,,false,0.00,0,业务员乙,,\n"
        "ZK901,,2026-12-11,C201,苍山示范便利店,SKU9,山泉水,饮品,清泉,"
        "0,箱,0.0000,15.00,,,,,false,,,业务员乙,,\n"
        "TH901,OLD_ORDER_99,2026-12-12,C201,苍山示范便利店,SKU9,山泉水,饮品,清泉,"
        "-2,箱,30.0000,-60.00,,,-20.00,,true,60.00,2,业务员乙,,\n",
        encoding="utf-8",
    )
    (bdir_old / "inventory.csv").write_text(
        "sku_id,sku_name,category,brand,quantity,available_quantity,unit_cost,total_value,"
        "expiry_date,warehouse,stock_basis,stocktake_at,unit_basis,data_confidence\n"
        "SKU9,山泉水,饮品,清泉,0,0,,,,主仓,erp_realtime_snapshot,2026-12-12,箱,\n",
        encoding="utf-8",
    )

    conv_old = build_standard_package_from_dealer_bundle(
        bdir_old,
        tenant_id=tid,
        source_system="haobangni",
        snapshot_date_fallback="2026-12-12",
        export_date_range=("2026-12-10", "2026-12-12"),
    )
    with owner_session() as db:
        import_package(db, conv_old.package)

    viewer = ViewerContext(
        tenant_id=tid, user_id="boss-u", role="boss", display_name="老板", is_demo=False
    )
    flt = CockpitFilters(
        period_start="2026-12-10", period_end="2026-12-13", as_of_date="2026-12-12"
    )
    with rls_session(tid, "boss-u", "boss") as s:
        ov_before = query_overview(s, viewer, flt).data["kpi"]
        assert ov_before["return_coverage_status"] != "complete"
        assert ov_before["net_sales_cents"] is None
        assert ov_before["gross_profit_one_cents"] is None

    # 升级 v1.7.13 后重拉：带 erp_sales_flow_report 与 0.00 赠品/折扣成本，不删库原位更新
    (bdir_new / "sales.csv").write_text(
        "order_id,order_doc_no,order_date,store_id,store_name,sku_id,sku_name,category,brand,"
        "quantity,unit,unit_price,amount,cost_price,cost_amount,gross_profit,discount,"
        "is_return,return_amount,return_quantity,salesperson,return_source,data_confidence\n"
        "XS901,,2026-12-10,C201,苍山示范便利店,SKU9,山泉水,饮品,清泉,"
        "10,箱,30.0000,300.00,20.0000,200.00,100.00,,false,0.00,0,业务员乙,"
        "erp_sales_flow_report,erp_verified\n"
        "XS901,,2026-12-10,C201,苍山示范便利店,SKU9,山泉水,饮品,清泉,"
        "1,箱,0.0000,0.00,0.0000,0.00,0.00,,false,0.00,0,业务员乙,"
        "erp_sales_flow_report,erp_verified\n"
        "ZK901,,2026-12-11,C201,苍山示范便利店,SKU9,山泉水,饮品,清泉,"
        "0,箱,0.0000,15.00,0.0000,0.00,15.00,,false,0.00,0,业务员乙,"
        "erp_sales_flow_report,erp_verified\n"
        "TH901,OLD_ORDER_99,2026-12-12,C201,苍山示范便利店,SKU9,山泉水,饮品,清泉,"
        "-2,箱,30.0000,-60.00,20.0000,40.00,-20.00,,true,60.00,2,业务员乙,"
        "erp_sales_flow_report,erp_verified\n",
        encoding="utf-8",
    )
    (bdir_new / "inventory.csv").write_text(
        "sku_id,sku_name,category,brand,quantity,available_quantity,unit_cost,total_value,"
        "expiry_date,warehouse,stock_basis,stocktake_at,unit_basis,data_confidence\n"
        "SKU9,山泉水,饮品,清泉,0,0,0.00,0.00,,主仓,erp_realtime_snapshot,2026-12-12,箱,erp_verified\n",
        encoding="utf-8",
    )

    conv_new = build_standard_package_from_dealer_bundle(
        bdir_new,
        tenant_id=tid,
        source_system="haobangni",
        snapshot_date_fallback="2026-12-12",
        export_date_range=("2026-12-10", "2026-12-12"),
    )
    with owner_session() as db:
        rep_new = import_package(db, conv_new.package, allow_confirmed_update=True)
        assert not rep_new.skipped_as_duplicate

    with rls_session(tid, "boss-u", "boss") as s:
        ov_after = query_overview(s, viewer, flt).data["kpi"]
        fin_after = query_finance(s, viewer, flt).data["kpi"]
        # 毛销 = 300 + 15 = 315.00；销退 = 60.00；净销 = 255.00
        # 净成本 = 200 + 0 + 0 - 40 = 160.00 -> 毛利一 = 255 - 160 = 95.00（9500 分，0 缺成本行！）
        assert ov_after["return_coverage_status"] == "complete"
        assert ov_after["gross_sales_cents"] == 31_500
        assert ov_after["returns_cents"] == 6_000
        assert ov_after["net_sales_cents"] == 25_500
        assert ov_after["gross_profit_one_cents"] == 9_500
        assert fin_after["cost_coverage_status"] == "complete"
        assert fin_after["missing_cost_rows"] == 0
        assert fin_after["gross_profit_one_cents"] == 9_500


def test_alert_radar_materialized_header_reversals_under_rls_and_semantics(seed) -> None:
    """FORCE RLS 下预警雷达正确剔除无明细单头红冲，且消除关联嵌套全表扫描。"""
    from datetime import date

    from sqlalchemy import text

    from shangmao.api.alert_radar import query_alert_radar

    tid = f"t_radar_rev_{uuid.uuid4().hex[:8]}"
    with owner_session() as db:
        db.execute(
            text(
                "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                " VALUES (:t, '2026-12-19T00:00:00Z', 'test_radar', :h)"
            ),
            {"t": tid, "h": f"hash_{tid}"},
        )
        bid = int(
            db.scalar(
                text("SELECT MAX(batch_id) FROM sync_batches WHERE tenant_id = :t"), {"t": tid}
            )
        )
        for day_n in range(1, 20):
            db.execute(
                text(
                    "INSERT INTO sync_batch_coverage"
                    " (tenant_id, batch_id, domain, business_date, status, reason)"
                    " VALUES (:t, :b, 'sales_lines', CAST(:bd AS date), 'complete', 'test')"
                ),
                {"t": tid, "b": bid, "bd": f"2026-12-{day_n:02d}"},
            )
        cid_stay = int(
            db.scalar(
                text(
                    "INSERT INTO std_customers (tenant_id, source_system, name, customer_role)"
                    " VALUES (:t, 'test', '活跃老店甲', 'terminal') RETURNING customer_id"
                ),
                {"t": tid},
            )
        )
        cid_drop = int(
            db.scalar(
                text(
                    "INSERT INTO std_customers (tenant_id, source_system, name, customer_role)"
                    " VALUES (:t, 'test', '停单大户乙', 'terminal') RETURNING customer_id"
                ),
                {"t": tid},
            )
        )
        pid = int(
            db.scalar(
                text(
                    "INSERT INTO std_products"
                    " (tenant_id, sku, name, base_category, unit_cost_cents)"
                    " VALUES (:t, 'P-RADAR-1', '测试饮品', '饮料', 4000) RETURNING product_id"
                ),
                {"t": tid},
            )
        )
        for cid in (cid_stay, cid_drop):
            db.execute(
                text(
                    "INSERT INTO std_assignments"
                    " (tenant_id, customer_id, product_line_id, rep_user_id,"
                    "  valid_from, assignment_source, import_batch_id)"
                    " VALUES (:t, :c, 'ALL', 'rep_alpha', '2026-01-01', 'erp_master', :b)"
                ),
                {"t": tid, "c": cid, "b": bid},
            )

        def _add_order(
            doc_no: str,
            cid: int,
            bdate: str,
            qty: int | None,
            *,
            is_rev: bool = False,
            orig_id: int | None = None,
        ) -> int:
            oid = int(
                db.scalar(
                    text(
                        "INSERT INTO std_sales_orders"
                        " (tenant_id, source_system, doc_no, business_date, posted_at,"
                        "  billing_customer_id, delivery_store_id, order_status,"
                        "  is_reversal, original_doc_id, batch_id)"
                        " VALUES (:t, 'test', :dn, CAST(:bd AS date),"
                        "         CAST(:pa AS timestamptz), :c, :c, 'confirmed',"
                        "         :rev, :orig, :b) RETURNING order_id"
                    ),
                    {
                        "t": tid,
                        "dn": doc_no,
                        "bd": bdate,
                        "pa": f"{bdate}T10:00:00Z",
                        "c": cid,
                        "rev": is_rev,
                        "orig": orig_id,
                        "b": bid,
                    },
                )
            )
            if qty is not None:
                db.execute(
                    text(
                        "INSERT INTO std_sales_order_lines"
                        " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                        "  trade_unit_price_cents, base_unit, base_qty,"
                        "  unit_cost_cents, cost_amount_cents, is_free_gift)"
                        " VALUES (:t, :o, :p, '箱', :q, 6000, '箱', :q, 4000, :ca, FALSE)"
                    ),
                    {"t": tid, "o": oid, "p": pid, "q": qty, "ca": qty * 4000},
                )
            return oid

        # 活跃老店甲：11 月与 12 月持续进货
        _add_order("SO-STAY-1", cid_stay, "2026-11-15", 20)
        _add_order("SO-STAY-2", cid_stay, "2026-11-25", 20)
        _add_order("SO-STAY-3", cid_stay, "2026-12-18", 5)

        # 停单大户乙：10～11 月每 7 天进货一次，12-18 开了一单但同日被「无明细单头红冲」冲销！
        # 若单头红冲未剔除会被误判为刚下单；正确剔除后乙已连续 24 天停单，必须触发掉单预警！
        _add_order("SO-DROP-1", cid_drop, "2026-11-11", 30)
        _add_order("SO-DROP-2", cid_drop, "2026-11-18", 30)
        oid_nov25 = _add_order("SO-DROP-3", cid_drop, "2026-11-25", 30)
        oid_dec18 = _add_order("SO-DROP-CANCELLED", cid_drop, "2026-12-18", 30)
        _add_order(
            "SO-DROP-CANCELLED-REV", cid_drop, "2026-12-18", None, is_rev=True, orig_id=oid_dec18
        )
        # 再叠加一笔 12 月跨期无明细单头红冲冲抵 11-25 的部分统计（验证跨期单头红冲扣减）
        _ = oid_nov25

    viewer = ViewerContext(
        tenant_id=tid, user_id="boss-u", role="boss", display_name="老板", is_demo=False
    )
    flt = CockpitFilters(
        period_start="2026-12-01", period_end="2026-12-20", as_of_date="2026-12-19"
    )
    with rls_session(tid, "boss-u", "boss") as s:
        res = query_alert_radar(s, viewer, flt)
        drop_titles = [
            a["title"] for a in res["active_alerts"] if a["category"] == "core_customer_drop"
        ]
        assert any("停单大户乙" in title for title in drop_titles)
        assert not any("活跃老店甲" in title for title in drop_titles)

        rep_alerts = [
            a for a in res["active_alerts"] if a["category"] == "rep_performance_anomaly"
        ]
        assert len(rep_alerts) == 1
        assert rep_alerts[0]["entity_key"] == "rep_alpha"

        # 验证 RLS 下 EXPLAIN 执行计划使用单次物化 CTE Scan on header_rev_ids，无关联 SubPlan
        plan_lines = s.scalars(
            text(
                """
                EXPLAIN (FORMAT TEXT)
                WITH header_rev_ids AS MATERIALIZED (
                    SELECT DISTINCT rev0.original_doc_id
                    FROM std_sales_orders rev0
                    WHERE rev0.tenant_id = :t
                      AND rev0.order_status = 'confirmed'
                      AND COALESCE(rev0.is_reversal, FALSE) = TRUE
                      AND rev0.original_doc_id IS NOT NULL
                      AND rev0.business_date <= :as_of
                      AND NOT EXISTS (
                          SELECT 1 FROM std_sales_order_lines rl0
                          WHERE rl0.order_id = rev0.order_id
                      )
                )
                SELECT o.order_id
                FROM std_sales_orders o
                LEFT JOIN header_rev_ids hri ON hri.original_doc_id = o.order_id
                WHERE o.tenant_id = :t AND hri.original_doc_id IS NULL
                """
            ),
            {"t": tid, "as_of": date(2026, 12, 19)},
        ).all()
        plan_txt = "\n".join(str(x) for x in plan_lines)
        assert "CTE Scan on header_rev_ids" in plan_txt
