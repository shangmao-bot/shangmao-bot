"""WO-53 回归契约（二）：AI 参谋范围锁定与 IM 简报回归
覆盖 AR-F1、AR-F3..F5、P-09、P-10。
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from shangmao.api import ai_advisor
from shangmao.api.app import create_app
from shangmao.api.cockpit_queries_core import CockpitFilters
from shangmao.auth.viewer import ViewerContext
from shangmao.demo import DEMO_TENANT, seed_demo
from shangmao.im.webhooks import build_group_brief
from shangmao.roles.scm import detect_stock_commit_gaps
from shangmao.sales.briefing import build_evening_summary, format_evening_text

pytestmark = pytest.mark.contract


def test_ar_f1_advisor_scope_sku_store_year_and_anaphoric_followup(
    seed, as_role, monkeypatch
) -> None:
    """AR-F1：参谋提问按商品/门店/历史年份与指代追问准确锁定口径，严禁错报全司数或邻近月份。"""
    monkeypatch.setenv("SMB_DEMO_MODE", "1")
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    monkeypatch.setenv("SMB_LINK_SECRET", "wo53-test-only-0000000000000000")
    with seed.session() as s, s.begin():
        seed_demo(s)
    ai_advisor.reset_advisor_rate_limits()

    with TestClient(create_app()) as client:

        def ask(
            msg: str,
            prev: dict | None = None,
            *,
            channel: str = "local",
            intent: str | None = None,
        ) -> dict:
            body: dict = {"message": msg, "advisor_channel": channel, "allow_llm_polish": False}
            if intent is not None:
                body["intent"] = intent
            if prev:
                body["prev_intent"] = prev["intent"]
                body["prev_scope"] = prev["query_scope"]
                body["prev_turn_ts"] = int(datetime.now(UTC).timestamp())
            resp = client.post(
                "/api/workbench/advisor/chat",
                params={
                    "demo": 1,
                    "period_start": "2026-09-01",
                    "period_end": "2026-10-01",
                    "as_of_date": "2026-09-30",
                },
                headers={"X-SMB-CSRF": "1"},
                json=body,
            )
            assert resp.status_code == 200, resp.text
            return resp.json()

        # 1) 特定 SKU 问毛利必须命中对应商品口径而非全公司 104,727.26
        sku_rep = ask("清润绿茶毛利是多少")
        assert sku_rep["query_scope"].get("sku")
        assert "104,727.26" not in sku_rep["reply"]

        # 2) 多轮指代追问（“那毛利呢”）延续前序范围而不丢失 SKU/门店边界
        ai_advisor.reset_advisor_rate_limits()
        sku_sales = ask("清润绿茶净销售是多少")
        followup = ask("那毛利呢？", prev=sku_sales)
        assert followup["query_scope"].get("sku") == sku_sales["query_scope"].get("sku")
        assert "104,727.26" not in followup["reply"]

        # 3) 具体门店净销售命中门店范围（非全司 489,148.26）
        ai_advisor.reset_advisor_rate_limits()
        store_rep = ask("城东青禾便利店净销多少")
        assert store_rep["query_scope"].get("store_key")
        assert "489,148.26" not in store_rep["reply"]

        # 4) 仅询问未同步年份（2025年）必须拒答缺数而非回落到 2026-09
        ai_advisor.reset_advisor_rate_limits()
        y2025 = ask("2025年净销售是多少")
        assert not y2025.get("metrics")
        assert "489,148.26" not in y2025["reply"]

        # 5) 费用/预警等全盘口径被追问具体门店时，澄清不支持单店筛选，严禁把全司数贴上【门店】标签
        #    覆盖 a) local；b) explicit intent；c) 直调 build_advisor_draft（boss/sales）
        ai_advisor.reset_advisor_rate_limits()
        exp_store = ask("城东青禾便利店费用是多少")
        assert "暂不支持" in exp_store["reply"]
        assert not exp_store.get("metrics")
        assert "【门店" not in exp_store["reply"]
        alert_store = ask("城东青禾便利店有什么预警")
        assert "暂不支持" in alert_store["reply"]
        assert not alert_store.get("metrics")
        assert "【门店" not in alert_store["reply"]

        explicit_exp = ask("城东青禾便利店费用是多少", channel="auto", intent="expenses")
        assert "暂不支持" in explicit_exp["reply"]
        assert not explicit_exp.get("metrics")
        assert "【门店" not in explicit_exp["reply"]
        explicit_alt = ask("城东青禾便利店有什么预警", channel="auto", intent="alerts")
        assert "暂不支持" in explicit_alt["reply"]
        assert not explicit_alt.get("metrics")
        assert "【门店" not in explicit_alt["reply"]

        store_ck = str(store_rep["query_scope"]["store_key"])
        with as_role(DEMO_TENANT, "demo-viewer", "boss") as direct_s:
            direct_filters = CockpitFilters(
                period_start="2026-09-01",
                period_end="2026-10-01",
                as_of_date="2026-09-30",
                store_key=store_ck,
            )
            direct_viewer = ViewerContext(
                tenant_id=DEMO_TENANT,
                user_id="demo-viewer",
                role="boss",
                auth_method="session",
                is_demo=True,
            )
            for blk_intent in ("expenses", "alerts"):
                direct_draft, _ = ai_advisor.build_advisor_draft(
                    direct_s,
                    direct_viewer,
                    direct_filters,
                    message=f"城东青禾便利店{blk_intent}",
                    explicit_intent=blk_intent,
                    period_resolved=True,
                    allow_llm_polish=False,
                )
                assert "暂不支持" in direct_draft.reply
                assert "【门店" not in direct_draft.reply
                assert not direct_draft.metrics
                assert direct_draft.query_scope.store_key is None

        with as_role(DEMO_TENANT, "sales-demo", "sales") as sales_s:
            sales_viewer = ViewerContext(
                tenant_id=DEMO_TENANT,
                user_id="sales-demo",
                role="sales",
                auth_method="session",
                is_demo=True,
            )
            sales_alert_draft, _ = ai_advisor.build_advisor_draft(
                sales_s,
                sales_viewer,
                direct_filters,
                message="城东青禾便利店有什么预警",
                explicit_intent="alerts",
                period_resolved=True,
                allow_llm_polish=False,
            )
            assert "暂不支持" in sales_alert_draft.reply
            assert "【门店" not in sales_alert_draft.reply
            assert "毛利" not in sales_alert_draft.reply
            assert "费用" not in sales_alert_draft.reply
            assert not sales_alert_draft.metrics
            assert sales_alert_draft.query_scope.store_key is None


def test_ar_f3_f4_f5_p09_p10_im_brief_window_keys_safety_header_and_scm(seed, as_role) -> None:
    """校验 7 日窗口、简报毛利键、安全带、单头共存与 SCM 过滤。"""
    t = seed.tenant_id
    with seed.session() as db:
        bid = int(
            db.execute(
                text(
                    "INSERT INTO sync_batches"
                    " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                    " VALUES (:t, now(), 'wo53-im', :h) RETURNING batch_id"
                ),
                {"t": t, "h": f"im-{t}"},
            ).scalar_one()
        )
        wh = int(
            db.execute(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                    " VALUES (:t, '主仓', 'main', TRUE) RETURNING warehouse_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        cust = int(
            db.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '简报门店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        prod = int(
            db.execute(
                text(
                    "INSERT INTO std_products"
                    " (tenant_id, sku, name, base_category, unit_cost_cents)"
                    " VALUES (:t, 'SKU-B1', '测试饮品', '饮料', 600) RETURNING product_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        # 2026-11-20（report_date）当日 1 笔确认订单 + 1 笔仅单头直营订单
        oid_ok = int(
            db.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, batch_id, order_status)"
                    " VALUES (:t, 'SO-CONF', '2026-11-20', now(), :c, :c, :b, 'confirmed')"
                    " RETURNING order_id"
                ),
                {"t": t, "c": cust, "b": bid},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, cost_amount_cents)"
                " VALUES (:t, :o, :p, '瓶', 5, 1000, '瓶', 5, 3000)"
            ),
            {"t": t, "o": oid_ok, "p": prod},
        )
        db.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                "  delivery_store_id, batch_id, order_status, header_order_amount_cents)"
                " VALUES (:t, 'SO-HDR-ONLY', '2026-11-20', now(), :c, :c, :b,"
                "  'header_only', 8800)"
            ),
            {"t": t, "c": cust, "b": bid},
        )
        # 一笔已取消订单，不应触发 SCM 缺货承诺缺口
        oid_cxl = int(
            db.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, batch_id, order_status)"
                    " VALUES (:t, 'SO-CXL', '2026-11-20', now(), :c, :c, :b, 'cancelled')"
                    " RETURNING order_id"
                ),
                {"t": t, "c": cust, "b": bid},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty)"
                " VALUES (:t, :o, :p, '瓶', 999, 1000, '瓶', 999)"
            ),
            {"t": t, "o": oid_cxl, "p": prod},
        )
        # 负库存触发安全带 sf_03，且在效期库存仅有 10 瓶（足够 5 瓶确认单，不足已取消 999 瓶）
        db.execute(
            text(
                "INSERT INTO std_inventory_snapshots"
                " (tenant_id, snapshot_date, warehouse_id, product_id,"
                "  on_hand, allocated, available)"
                " VALUES (:t, '2026-11-20', :w, :p, 10, 0, -2)"
            ),
            {"t": t, "w": wh, "p": prod},
        )
        db.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status)"
                " SELECT :t, :b, 'returns', d::date, 'complete'"
                " FROM generate_series(DATE '2026-11-10', DATE '2026-11-21', INTERVAL '1 day') d"
            ),
            {"t": t, "b": bid},
        )
        db.commit()

    with as_role(t, "boss-1", "boss") as s:
        s.execute(text("SET TRANSACTION READ ONLY"))
        # P-09: 共存确认单与仅单头订单时，晚报明确披露单头订货单及金额
        ev_sum = build_evening_summary(s, t, date(2026, 11, 20), cutoff_at="2026-11-20 20:00")
        ev_txt = format_evening_text(ev_sum)
        assert "1 单直营订货单头" in ev_txt
        assert "88.00" in ev_txt

        # AR-F3/F4/F5: build_group_brief 按 report_date 取 7 天，高管简报带正确毛利与安全带披露
        brief = build_group_brief(
            s,
            tenant_id=t,
            actor_user_id="boss-1",
            report_kind="evening",
            report_date=date(2026, 11, 20),
            audience_level="executive",
        )
        assert brief.report_date == "2026-11-20"
        assert int(brief.structured_metrics.get("gross_profit_one_cents") or 0) == 2000
        assert any("安全带" in line for line in brief.highlights)

        # P-10 / AR-F8: cancelled 999 瓶不触发 SCM 承诺缺口
        gaps = detect_stock_commit_gaps(s, t, "2026-11-20")
        assert gaps == []
