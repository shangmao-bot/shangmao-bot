"""Phase 3 核心业务逻辑引擎 PG16 契约回归（BL-01~24, CK-03, CK-15, ING-06, E2E-01）。"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import text

from shangmao.actions.loop import (
    create_action_from_signal,
    get_role_home_today_todos,
    transition_action_status,
    upsert_signal_event,
    verify_and_close_action,
)
from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_queries_core import CockpitFilters, _compute_period_summary
from shangmao.api.cockpit_queries_merch import query_products
from shangmao.api.cockpit_queries_ops import query_operations, query_weekly
from shangmao.db.session import rls_session
from shangmao.diagnosis.flywheel import (
    TimeSplitBacktestItem,
    run_time_split_backtest,
)
from shangmao.diagnosis.flywheel_store import (
    record_diagnosis_snapshot_db,
    run_flywheel_learning_cycle_db,
    submit_diagnosis_feedback_db,
)
from shangmao.diagnosis.growth_skills import (
    diagnose_credit_stuffing_from_db,
    diagnose_whitespace_from_db,
)
from shangmao.diagnosis.people_supply_skill import diagnose_people_supply_from_db
from shangmao.eval_v2.rolling_backtest import run_erp_rolling_backtest_db
from shangmao.finance.fee_ledger import gross_profit_two_cents
from shangmao.finance.inversion_wave2 import scan_three_level_inversions_db
from shangmao.finance.v2_wave1 import (
    audit_voucher_conservation,
    evaluate_self_funded_campaign_roi,
    upsert_v2_fee_entry,
)
from shangmao.im.gateway import InboundMessage
from shangmao.im.notes import handle_note_message
from shangmao.im.v2_commands import handle_v2_command
from shangmao.im.webhooks import create_webhook_subscription
from shangmao.inventory.expiry_clearance_estimator import evaluate_expiry_clearance
from shangmao.ontology.attribution import fact_attribution
from shangmao.ontology.concepts import store_lifecycle
from shangmao.ontology.links import RuleSpec, preview_rule
from shangmao.ontology.primitives import run_primitive
from shangmao.reconcile import metrics
from shangmao.reconcile.freeze import freeze_period
from shangmao.reconcile.reconcile import run_reconciliation
from shangmao.reconcile.safety_floor import evaluate_safety_floor
from shangmao.sandbox_whatif.engine import WhatIfLevers, run_historical_whatif_sandbox
from shangmao.scheduler.jobs import (
    IM_EVENING_WEBHOOKS_JOB_ID,
    IM_MORNING_WEBHOOKS_JOB_ID,
    V2_MONTHLY_REVIEW_JOB_ID,
    V2_PATROL_JOB_ID,
    V2_WEEKLY_BRIEF_JOB_ID,
    V2_WEEKLY_FLYWHEEL_JOB_ID,
    run_im_webhook_briefs_cycle,
    run_v2_daily_patrol_cycle,
)
from shangmao.scheduler.runtime import SchedulerRuntime
from shangmao.semantic.gross_margin_waterfall import compute_gross_margin_waterfall_db
from shangmao.semantic.registry import run_query

pytestmark = pytest.mark.contract


def _seed_batch(s, t: str, suffix: str, *, cutoff: str = "2026-10-31T23:59:59+08:00") -> int:
    return int(
        s.execute(
            text(
                "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                " VALUES (:t, :c, 'p3-test', :h) RETURNING batch_id"
            ),
            {"t": t, "c": cutoff, "h": f"h-{t}-{suffix}"},
        ).scalar_one()
    )


def _seed_cov(s, t: str, batch_id: int, domain: str, d_from: str, d_to: str) -> None:
    s.execute(
        text(
            "INSERT INTO sync_batch_coverage"
            " (tenant_id, batch_id, domain, business_date, status, reason)"
            " SELECT :t, :b, :dom, gs::date, 'complete', 'p3-test'"
            " FROM generate_series(CAST(:f AS date), CAST(:to AS date), interval '1 day') AS gs"
        ),
        {"t": t, "b": batch_id, "dom": domain, "f": d_from, "to": d_to},
    )


def test_e2e01_discovery_fns_exclude_demo_and_synthetic_demo(app_engine, admin_engine) -> None:
    """E2E-01：0035 更新的三条租户发现函数均排除 demo 与 smb-synthetic-demo。"""
    pw_hash = "h" * 32
    with admin_engine.begin() as conn:
        for tid in ("demo", "smb-synthetic-demo"):
            conn.execute(
                text(
                    "INSERT INTO sys_users"
                    " (tenant_id, username, display_name, role, password_hash, is_active)"
                    " VALUES (:t, :u, '演示老板', 'boss', :pw, TRUE)"
                    " ON CONFLICT (tenant_id, username) DO NOTHING"
                ),
                {"t": tid, "u": f"boss-{tid}", "pw": pw_hash},
            )
            conn.execute(
                text(
                    "INSERT INTO im_webhook_subscriptions"
                    " (tenant_id, channel, name, webhook_url, sign_secret, audience_level,"
                    "  schedule_kind, is_enabled, created_by)"
                    " VALUES (:t, 'wecom_webhook', 'demo-sub',"
                    "  'https://qyapi.weixin.qq.com/cgi-bin/x',"
                    "  '', 'executive', 'both', TRUE, 'seed')"
                    " ON CONFLICT DO NOTHING"
                ),
                {"t": tid},
            )
    with app_engine.connect() as conn:
        wh_tenants = set(
            conn.execute(text("SELECT tenant_id FROM fn_scheduler_list_active_webhook_tenants()"))
            .scalars()
            .all()
        )
        fw_tenants = set(
            conn.execute(text("SELECT tenant_id FROM fn_scheduler_list_flywheel_tenants()"))
            .scalars()
            .all()
        )
        sole = conn.execute(
            text("SELECT candidate_count, sole_tenant_id FROM fn_setup_detect_sole_data_tenant()")
        ).one()
    assert "demo" not in wh_tenants
    assert "smb-synthetic-demo" not in wh_tenants
    assert "demo" not in fw_tenants
    assert "smb-synthetic-demo" not in fw_tenants
    assert sole[1] not in ("demo", "smb-synthetic-demo")


def test_bl01_bl02_bl03_bl17_bl18_gp_freeze_and_reconcile_calibers(seed, as_role) -> None:
    """BL-01/BL-02/BL-03/BL-17/BL-18/CK-03/CK-15 全链路账本一致性验证。"""
    t = seed.tenant_id
    with seed.session() as s:
        b = _seed_batch(s, t, "gp")
        _seed_cov(s, t, b, "sales_lines", "2026-09-01", "2026-09-30")
        _seed_cov(s, t, b, "returns", "2026-09-01", "2026-09-30")
        _seed_cov(s, t, b, "sales_lines", "2026-10-01", "2026-10-31")

        hq = s.execute(
            text(
                "INSERT INTO std_customers (tenant_id, name, customer_role, payment_term_days)"
                " VALUES (:t, '大润发总部', 'chain_hq', 30) RETURNING customer_id"
            ),
            {"t": t},
        ).scalar_one()
        store = s.execute(
            text(
                "INSERT INTO std_customers (tenant_id, name, customer_role, billing_customer_id)"
                " VALUES (:t, '大润发一店', 'terminal', :hq) RETURNING customer_id"
            ),
            {"t": t, "hq": hq},
        ).scalar_one()
        p_ok = s.execute(
            text(
                "INSERT INTO std_products (tenant_id, sku, name, base_category, unit_cost_cents)"
                " VALUES (:t, 'SKU-G1', '标准品', '饮料', 500) RETURNING product_id"
            ),
            {"t": t},
        ).scalar_one()
        p_fb = s.execute(
            text(
                "INSERT INTO std_products (tenant_id, sku, name, base_category, unit_cost_cents)"
                " VALUES (:t, 'SKU-G2', '主档兜底品', '饮料', 600) RETURNING product_id"
            ),
            {"t": t},
        ).scalar_one()

        # 9 月销售 + 退货 + 赠品 + 主档兜底成本 + 0 成本缺口
        so = s.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                "  delivery_store_id, batch_id)"
                " VALUES (:t, 'SO-901', '2026-09-10', '2026-09-10T10:00:00+08:00',"
                "  :hq, :st, :b) RETURNING order_id"
            ),
            {"t": t, "hq": hq, "st": store, "b": b},
        ).scalar_one()
        s.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents, is_free_gift)"
                " VALUES"
                " (:t, :so, :p1, '箱', 10, 1000, '箱', 10, 500, FALSE),"
                " (:t, :so, :p2, '箱', 10, 1000, '箱', 10, NULL, FALSE),"
                " (:t, :so, :p1, '箱', 2, 0, '箱', 2, 500, TRUE)"
            ),
            {"t": t, "so": so, "p1": p_ok, "p2": p_fb},
        )
        # 大润发一店（terminal, billing_customer=hq）退货 2 箱 p_ok（成本 1000）
        rt = s.execute(
            text(
                "INSERT INTO std_returns"
                " (tenant_id, doc_no, business_date, posted_at, customer_id,"
                "  return_status, batch_id)"
                " VALUES (:t, 'RT-901', '2026-09-12', '2026-09-12T10:00:00+08:00',"
                "  :st, 'confirmed', :b) RETURNING return_id"
            ),
            {"t": t, "st": store, "b": b},
        ).scalar_one()
        s.execute(
            text(
                "INSERT INTO std_return_lines"
                " (tenant_id, return_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, is_free_gift)"
                " VALUES (:t, :rt, :p1, '箱', 2, 1000, '箱', 2, FALSE)"
            ),
            {"t": t, "rt": rt, "p1": p_ok},
        )
        # 历史 9 月 vs 10 月库存 & AR 快照（BL-17）
        wh = s.execute(
            text(
                "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                " VALUES (:t, '主仓', 'main', TRUE) RETURNING warehouse_id"
            ),
            {"t": t},
        ).scalar_one()
        s.execute(
            text(
                "INSERT INTO std_inventory_snapshots"
                " (tenant_id, snapshot_date, warehouse_id, product_id, on_hand)"
                " VALUES (:t, '2026-09-30', :w, :p, 10), (:t, '2026-10-15', :w, :p, 999)"
            ),
            {"t": t, "w": wh, "p": p_ok},
        )
        s.execute(
            text(
                "INSERT INTO std_ar_snapshots"
                " (tenant_id, snapshot_date, customer_id, balance_cents, snapshot_scope)"
                " VALUES (:t, '2026-09-30', :hq, 18000, 'full'),"
                " (:t, '2026-10-15', :hq, 999000, 'full')"
            ),
            {"t": t, "hq": hq},
        )
        # 10 月实销 50000，无退货覆盖 -> 禁止冻结（BL-03）& 归因保留 None（BL-18）
        so_10 = s.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id, batch_id)"
                " VALUES (:t, 'SO-1001', '2026-10-05', '2026-10-05T10:00:00+08:00', :hq, :b)"
                " RETURNING order_id"
            ),
            {"t": t, "hq": hq, "b": b},
        ).scalar_one()
        s.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents, is_free_gift)"
                " VALUES (:t, :so, :p1, '箱', 50, 1000, '箱', 50, 500, FALSE)"
            ),
            {"t": t, "so": so_10, "p1": p_ok},
        )
        s.commit()

    # 9 月已核 GP1 = 10000 - 5000 - 1000 赠品。缺行成本 10000、无源退货 -2000 单列。
    with as_role(t, "boss-1", "boss") as rs:
        upsert_v2_fee_entry(
            rs, t, "2026-09", "品牌甲", "正常返利",
            confirmed_comp_cents=3000, advanced_cents=1000,
            unique_offset_target="platform_or_promo_expense",
        )
        upsert_v2_fee_entry(
            rs, t, "2026-09", "品牌甲", "年度KA公摊",
            confirmed_comp_cents=50000, is_shared_ka_fee=True,
        )
        # 直接在台账写入双计补贴脏行（cost_offset + confirmed_comp）检验读侧防御
        rs.execute(
            text(
                "INSERT INTO fin_fee_ledger"
                " (tenant_id, period, counterparty, item_name,"
                "  confirmed_comp_cents, cost_offset_cents, unique_offset_target)"
                " VALUES (:t, '2026-09', '品牌甲', '已冲减成本补贴',"
                "  10000, 10000, 'purchase_cost')"
            ),
            {"t": t},
        )
        m_gp1, miss_cnt, miss_rev = metrics.gross_profit_one_cents(
            rs, t, "2026-09-01", "2026-10-01"
        )
        prim_gp1 = run_primitive(
            rs, t, "gross_profit_one_cents", period=("2026-09-01", "2026-10-01")
        )
        flt_9 = CockpitFilters(
            period_start="2026-09-01", period_end="2026-10-01", as_of_date="2026-09-30"
        )
        boss_ctx = ViewerContext(tenant_id=t, user_id="boss-1", role="boss", is_demo=False)
        summ = _compute_period_summary(rs, boss_ctx, flt_9)
        assert m_gp1 == prim_gp1.total == summ["gross_profit_one_cents"] == 4000
        assert miss_cnt == 2
        assert miss_rev == 8000

        # P1-1：周度看板与门店运营看板 GP1 与全盘口径（4000）严格一致；品类 SKU 数与业务视角相同
        wk_env = query_weekly(rs, boss_ctx, flt_9)
        ops_env = query_operations(rs, boss_ctx, flt_9)
        prod_boss = query_products(rs, boss_ctx, flt_9)
        assert sum(int(w["gross_profit_one_cents"] or 0) for w in wk_env.data["weeks"]) == 4000
        assert (
            sum(int(it["gross_profit_one_cents"]) for it in ops_env.data["store_quadrant"]["items"])
            == 4000
        )
        with as_role(t, "ops-1", "ops") as ops_rs:
            prod_ops = query_products(
                ops_rs,
                ViewerContext(tenant_id=t, user_id="ops-1", role="ops", is_demo=False),
                flt_9,
            )
            assert [
                (c["category"], c["sku_count"]) for c in prod_boss.data["category_summary"]
            ] == [
                (c["category"], c["sku_count"]) for c in prod_ops.data["category_summary"]
            ]

        # BL-03：按 chain_hq 过滤必须扣减门店 RT-901（18000）
        by_cust = metrics.net_sales_by_customer(
            rs, t, "2026-09-01", "2026-10-01", customer_roles=("chain_hq",)
        )
        assert sum(by_cust.values()) == 18000

        # BL-02：fee_ledger.gross_profit_two_cents 自动排除 shared_ka 与双计补贴
        gp2, off = gross_profit_two_cents(rs, t, "2026-09", 7000)
        assert gp2 == 7000 + 3000 - 1000 == 9000
        assert off == 10000

        # BL-17：9 月对账使用 2026-09-30 快照而非 10-15 快照（净销 18000，库存 5000，应收 18000）
        rec = run_reconciliation(
            rs,
            t,
            "2026-09-01",
            "2026-10-01",
            reported_net_sales_cents=18000,
            reported_inventory_cents=5000,
            reported_ar_cents=18000,
        )
        assert rec.all_matched is True

        # BL-03：10 月无退货覆盖 -> freeze_period Fail-Closed 阻断
        with pytest.raises(ValueError, match="未接入售后/退货表"):
            freeze_period(
                rs, t, "net_sales", "2026-10", "2026-10-01", "2026-11-01",
                "2026-10-31T23:59:59+08:00",
            )

        # BL-18：10 月归因保留 None（禁止返回 0 与 -100%）
        attr = fact_attribution(
            rs,
            t,
            ("2026-10-01", "2026-11-01"),
            ("2026-09-01", "2026-10-01"),
        )
        assert attr.current_cents is None
        assert attr.change_pct is None


def test_bl04_bl06_bl24_action_loop_db_trigger_and_verify_gates(seed, as_role) -> None:
    """BL-04 / BL-06 / BL-24④：0035 触发器时区、PO SKU/时间/状态与未逾期禁过期。"""
    t = seed.tenant_id
    today_sh = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    yesterday_sh = today_sh - timedelta(days=1)
    with seed.session() as admin_s:
        b = _seed_batch(admin_s, t, "act", cutoff=f"{today_sh.isoformat()}T23:59:59+08:00")
        p_ok = admin_s.execute(
            text(
                "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                " VALUES (:t, 'SKU-ACT-TARGET', '目标商品', '饮料') RETURNING product_id"
            ),
            {"t": t},
        ).scalar_one()
        p_other = admin_s.execute(
            text(
                "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                " VALUES (:t, 'SKU-ACT-OTHER', '无关商品', '饮料') RETURNING product_id"
            ),
            {"t": t},
        ).scalar_one()
        # 1) draft PO（非 confirmed）
        po_draft = admin_s.execute(
            text(
                "INSERT INTO std_purchase_orders"
                " (tenant_id, doc_no, business_date, posted_at, supplier_name, po_status, batch_id)"
                " VALUES (:t, 'PO-DRAFT', :d, now(), '甲厂', 'draft', :b) RETURNING po_id"
            ),
            {"t": t, "d": today_sh, "b": b},
        ).scalar_one()
        admin_s.execute(
            text(
                "INSERT INTO std_purchase_order_lines"
                " (tenant_id, po_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty)"
                " VALUES (:t, :po, :p, '箱', 5, 1000, '箱', 5)"
            ),
            {"t": t, "po": po_draft, "p": p_ok},
        )
        # 2) confirmed PO 但无关 SKU
        po_wrong_sku = admin_s.execute(
            text(
                "INSERT INTO std_purchase_orders"
                " (tenant_id, doc_no, business_date, posted_at, supplier_name,"
                "  po_status, batch_id)"
                " VALUES (:t, 'PO-WRONG-SKU', :d, now(), '甲厂', 'confirmed', :b) RETURNING po_id"
            ),
            {"t": t, "d": today_sh, "b": b},
        ).scalar_one()
        admin_s.execute(
            text(
                "INSERT INTO std_purchase_order_lines"
                " (tenant_id, po_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty)"
                " VALUES (:t, :po, :p, '箱', 5, 1000, '箱', 5)"
            ),
            {"t": t, "po": po_wrong_sku, "p": p_other},
        )
        # 3) confirmed PO 但早于行动建单日（昨天）
        po_old = admin_s.execute(
            text(
                "INSERT INTO std_purchase_orders"
                " (tenant_id, doc_no, business_date, posted_at, supplier_name,"
                "  po_status, batch_id)"
                " VALUES (:t, 'PO-OLD-DATE', :d, now(), '甲厂', 'confirmed', :b) RETURNING po_id"
            ),
            {"t": t, "d": yesterday_sh, "b": b},
        ).scalar_one()
        admin_s.execute(
            text(
                "INSERT INTO std_purchase_order_lines"
                " (tenant_id, po_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty)"
                " VALUES (:t, :po, :p, '箱', 5, 1000, '箱', 5)"
            ),
            {"t": t, "po": po_old, "p": p_ok},
        )
        # 4) 合法当天同 SKU confirmed PO
        po_good = admin_s.execute(
            text(
                "INSERT INTO std_purchase_orders"
                " (tenant_id, doc_no, business_date, posted_at, supplier_name,"
                "  po_status, batch_id)"
                " VALUES (:t, 'PO-GOOD', :d, now(), '甲厂', 'confirmed', :b) RETURNING po_id"
            ),
            {"t": t, "d": today_sh, "b": b},
        ).scalar_one()
        admin_s.execute(
            text(
                "INSERT INTO std_purchase_order_lines"
                " (tenant_id, po_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty)"
                " VALUES (:t, :po, :p, '箱', 5, 1000, '箱', 5)"
            ),
            {"t": t, "po": po_good, "p": p_ok},
        )
        admin_s.commit()

    with as_role(t, "boss-1", "boss") as s:
        sig = upsert_signal_event(
            s, t, dedup_key=f"bl04-{t}", signal_code="S1", entity_type="product",
            entity_id="SKU-ACT-TARGET", severity="high", title="缺货补货", detail="补货",
        )
        act = create_action_from_signal(
            s, t, signal_id=sig.signal_id, card_id="SC-01",
            selected_option="opt_temp_allocation_cap", owner_user_id="ops-1",
            owner_role_override="ops", due_date=today_sh, as_of_date=today_sh,
            unlocked_capability_bits={"net_sales_ready", "inventory_ready"},
        )
        # BL-24④：due_date == as_of_date 当天尚未逾期，Python 与 DB 触发器均不得置 expired
        with pytest.raises(ValueError, match="尚未到期"):
            transition_action_status(
                s, t, action_id=act.action_id, new_status="expired",
                actor_user_id="boss-1", as_of_date=today_sh,
            )
        with pytest.raises(Exception, match="before due_date"), s.begin_nested():
            s.execute(
                text(
                    "UPDATE act_action_records SET status='expired', closed_at=now(),"
                    " closed_by='boss-1' WHERE action_id = :aid"
                ),
                {"aid": act.action_id},
            )
        for bad_po in ("PO-DRAFT", "PO-WRONG-SKU", "PO-OLD-DATE"):
            with pytest.raises(ValueError, match="未核实到"), s.begin_nested():
                verify_and_close_action(
                    s, t, action_id=act.action_id, closed_by="boss-1", as_of_date=today_sh,
                    evidence={
                        "erp_doc_nos": [bad_po], "doc_type": "purchase_order",
                        "verified_at": today_sh.isoformat(),
                    },
                )
        res = verify_and_close_action(
            s, t, action_id=act.action_id, closed_by="boss-1", as_of_date=today_sh,
            evidence={
                "erp_doc_nos": ["PO-GOOD"], "doc_type": "purchase_order",
                "verified_at": today_sh.isoformat(),
            },
        )
        assert res.action.status == "verified_closed"

        # BL-06：校验 DB 函数体已替换为 Asia/Shanghai 且 UTC 会话下仍按北京当日通过
        fn_src = s.scalar(
            text(
                "SELECT pg_get_functiondef("
                "'public.fn_verify_action_evidence_in_db(text,bigint,text,bigint,jsonb,text)'::regprocedure)"
            )
        )
        assert fn_src is not None
        assert "Asia/Shanghai" in fn_src
        assert "CURRENT_DATE" not in fn_src

        # BL-04 Level B："必须改善"正反例（1->1 停滞被 Python 与 DB 触发器同时拒；1->2 通过）
        cust_b = s.execute(
            text(
                "INSERT INTO std_customers (tenant_id, name, customer_role)"
                " VALUES (:t, '动销考核店', 'terminal') RETURNING customer_id"
            ),
            {"t": t},
        ).scalar_one()
        for idx_o, od in enumerate((yesterday_sh, today_sh)):
            so_b = s.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id, batch_id)"
                    " VALUES (:t, :dn, :d, now(), :c, :b) RETURNING order_id"
                ),
                {"t": t, "dn": f"SO-LB-{idx_o}", "d": od, "c": cust_b, "b": b},
            ).scalar_one()
            s.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty)"
                    " VALUES (:t, :o, :p, '箱', 3, 1000, '箱', 3)"
                ),
                {"t": t, "o": so_b, "p": p_ok},
            )
        sig_b = upsert_signal_event(
            s, t, dedup_key=f"bl04-lb-{t}", signal_code="S3", entity_type="product",
            entity_id="SKU-ACT-TARGET", severity="high", title="单品动销不足", detail="待验证改善",
        )
        act_b = create_action_from_signal(
            s, t, signal_id=sig_b.signal_id, card_id="SC-03",
            selected_option="opt_store_display_check", owner_user_id="ops-1",
            owner_role_override="ops", due_date=today_sh + timedelta(days=3), as_of_date=today_sh,
            unlocked_capability_bits={"net_sales_ready", "inventory_ready"},
        )
        with pytest.raises(ValueError, match="未达改善要求"):
            verify_and_close_action(
                s, t, action_id=act_b.action_id, closed_by="boss-1", as_of_date=today_sh,
                evidence={"metric_key": "order_count", "observation_window_days": 1},
            )
        ev_stagnant = json.dumps(
            {
                "confidence_tier": "level_b_indirect_observation",
                "metric_key": "order_count",
                "observation_window_days": 1,
                "as_of_date": today_sh.isoformat(),
                "computed_by_server": True,
                "baseline_value": 1,
                "observed_value": 1,
            }
        )
        with pytest.raises(Exception, match="did not improve"), s.begin_nested():
            s.execute(
                text(
                    "UPDATE act_action_records"
                    " SET status = 'verified_closed', closed_by = 'boss-1', closed_at = now(),"
                    "     verification_evidence = CAST(:ev AS jsonb)"
                    " WHERE action_id = :aid"
                ),
                {"aid": act_b.action_id, "ev": ev_stagnant},
            )
        # 在 UTC 会话下补 1 笔今日单 -> 1->2 改善通过
        with s.begin_nested():
            s.execute(text("SET LOCAL TIME ZONE 'UTC'"))
            so_b2 = s.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id, batch_id)"
                    " VALUES (:t, 'SO-LB-2', :d, now(), :c, :b) RETURNING order_id"
                ),
                {"t": t, "d": today_sh, "c": cust_b, "b": b},
            ).scalar_one()
            s.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty)"
                    " VALUES (:t, :o, :p, '箱', 3, 1000, '箱', 3)"
                ),
                {"t": t, "o": so_b2, "p": p_ok},
            )
            res_b = verify_and_close_action(
                s, t, action_id=act_b.action_id, closed_by="boss-1", as_of_date=today_sh,
                evidence={"metric_key": "order_count", "observation_window_days": 1},
            )
            assert res_b.action.status == "verified_closed"


def test_bl08_bl09_bl21_scheduler_patrol_dedup_and_im_accept(
    seed, as_role, app_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BL-08 / BL-09 / BL-21：完整调度注册、自定义时间窗、跨日稳定去重、实体名称与 /accept。"""
    t = seed.tenant_id
    with seed.session() as s:
        s.execute(
            text(
                "INSERT INTO sys_users"
                " (tenant_id, username, display_name, role, password_hash, is_active)"
                " VALUES (:t, 'boss-sched', '调度老板', 'boss', :pw, TRUE)"
                " ON CONFLICT (tenant_id, username) DO NOTHING"
            ),
            {"t": t, "pw": "h" * 32},
        )
        c1 = s.execute(
            text(
                "INSERT INTO std_customers (tenant_id, name, customer_role)"
                " VALUES (:t, '顺发超市', 'terminal') RETURNING customer_id"
            ),
            {"t": t},
        ).scalar_one()
        b_sch = _seed_batch(s, t, "sched", cutoff="2026-11-30T23:59:59+08:00")
        s.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id, batch_id)"
                " VALUES (:t, 'SO-SCH-1', '2026-11-18', '2026-11-18T10:00:00+08:00', :c, :b)"
            ),
            {"t": t, "c": c1, "b": b_sch},
        )
        s.execute(
            text(
                "INSERT INTO std_ar_snapshots"
                " (tenant_id, snapshot_date, customer_id, balance_cents)"
                " VALUES (:t, '2026-11-20', :c, 500000)"
            ),
            {"t": t, "c": c1},
        )
        create_webhook_subscription(
            s,
            tenant_id=t,
            channel="wecom_webhook",
            name="自定义早报",
            webhook_url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k1",
            audience_level="executive",
            schedule_kind="morning",
            morning_time="10:30",
            evening_time="21:00",
            created_by="boss-sched",
        )
        s.commit()

    # BL-09：连跑两天日巡检，同一隐患不重复新建信号
    r1 = run_v2_daily_patrol_cycle(
        t, date(2026, 11, 20), patrol_user_id="boss-sched", patrol_role="boss"
    )
    r2 = run_v2_daily_patrol_cycle(
        t, date(2026, 11, 21), patrol_user_id="boss-sched", patrol_role="boss"
    )
    assert set(r1["upserted_signal_ids"]) == set(r2["upserted_signal_ids"])

    # BL-21：signal title 带出「顺发超市」，且 /accept <信号ID> 可成功认领生成行动
    with as_role(t, "boss-sched", "boss") as s:
        home = get_role_home_today_todos(
            s, t, role="boss", user_id="boss-sched", as_of_date=date(2026, 11, 21)
        )
        sig_items = [x for x in home.items if x.item_kind == "signal"]
        assert sig_items
        assert "顺发超市" in sig_items[0].title
        out = handle_v2_command(
            s,
            InboundMessage(
                tenant_id=t, channel="wecom", msg_id="m-accept-1",
                from_user="boss-sched", text=f"/accept {sig_items[0].ref_id}",
                timestamp="2026-11-21T09:00:00+08:00",
            ),
            user_id="boss-sched",
            role="boss",
            as_of_date=date(2026, 11, 21),
        )
        assert out is not None
        assert "已认领并生成行动 #" in out.receipt_text

    # BL-08：订阅 custom morning_time=10:30 在 08:30 跳过，到 10:35 发送；同日二次触发幂等不重发
    sent_calls: list[str] = []
    transport = httpx.MockTransport(
        lambda req: (sent_calls.append(str(req.url)), httpx.Response(200, json={"errcode": 0}))[1]
    )
    with httpx.Client(transport=transport) as hc:
        early = run_im_webhook_briefs_cycle(
            t, report_kind="morning", report_date=date(2026, 11, 21),
            http_client=hc, now_sh=datetime(2026, 11, 21, 8, 30, tzinfo=ZoneInfo("Asia/Shanghai")),
            respect_subscription_schedule=True,
        )
        assert early["sent_count"] == 0
        assert early["skipped_not_due_count"] == 1
        due = run_im_webhook_briefs_cycle(
            t, report_kind="morning", report_date=date(2026, 11, 21),
            http_client=hc, now_sh=datetime(2026, 11, 21, 10, 35, tzinfo=ZoneInfo("Asia/Shanghai")),
            respect_subscription_schedule=True,
        )
        assert due["sent_count"] == 1
        dup = run_im_webhook_briefs_cycle(
            t, report_kind="morning", report_date=date(2026, 11, 21),
            http_client=hc, now_sh=datetime(2026, 11, 21, 10, 40, tzinfo=ZoneInfo("Asia/Shanghai")),
            respect_subscription_schedule=True,
        )
        assert dup["sent_count"] == 0
        assert dup["skipped_idempotent_count"] == 1
        assert len(sent_calls) == 1

    # BL-08 补充：午后新建早报订阅当日不补发；失败订阅当日只记一次失败不每 5 分钟重试风暴
    with as_role(t, "boss-sched", "boss") as s:
        sub_pm = create_webhook_subscription(
            s,
            tenant_id=t,
            channel="wecom_webhook",
            name="午后新建早报",
            webhook_url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k-pm",
            audience_level="executive",
            schedule_kind="morning",
            morning_time="08:00",
            evening_time="21:00",
            created_by="boss-sched",
        )
        s.execute(
            text(
                "UPDATE im_webhook_subscriptions SET created_at = '2026-11-22T15:00:00+08:00'"
                " WHERE tenant_id = :t AND subscription_id = :sid"
            ),
            {"t": t, "sid": sub_pm.subscription_id},
        )
        s.commit()
    with httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(500))) as fail_hc:
        r_pm = run_im_webhook_briefs_cycle(
            t, report_kind="morning", report_date=date(2026, 11, 22),
            http_client=fail_hc,
            now_sh=datetime(2026, 11, 22, 15, 5, tzinfo=ZoneInfo("Asia/Shanghai")),
            respect_subscription_schedule=True, max_retries=1, backoff_seconds=0.0,
        )
        assert r_pm["skipped_not_due_count"] == 1
        assert r_pm["failed_count"] == 1
        r_pm2 = run_im_webhook_briefs_cycle(
            t, report_kind="morning", report_date=date(2026, 11, 22),
            http_client=fail_hc,
            now_sh=datetime(2026, 11, 22, 15, 10, tzinfo=ZoneInfo("Asia/Shanghai")),
            respect_subscription_schedule=True, max_retries=1, backoff_seconds=0.0,
        )
        assert r_pm2["failed_count"] == 0
        assert r_pm2["skipped_idempotent_count"] == 1

    # P1-4：增长类信号 closed 后复发可重开；处于 suppressed 有效期时尊重抑制窗
    with as_role(t, "boss-sched", "boss") as s:
        g_sig = upsert_signal_event(
            s, t, dedup_key=f"v2_growth:credit_stuffing:{t}", signal_code="S4",
            entity_type="customer", entity_id=f"c:{c1}", severity="high",
            title="赊销复发测试", detail="首次检出",
        )
        s.execute(
            text(
                "UPDATE sig_signal_events"
                " SET status = 'closed', closed_by = 'boss-sched', closed_at = now()"
                " WHERE signal_id = :sid"
            ),
            {"sid": g_sig.signal_id},
        )
        reopened = upsert_signal_event(
            s, t, dedup_key=f"v2_growth:credit_stuffing:{t}", signal_code="S4",
            entity_type="customer", entity_id=f"c:{c1}", severity="high",
            title="赊销复发测试", detail="再次检出", reopen_if_closed=True,
        )
        assert reopened.status == "open"
        s.execute(
            text(
                "UPDATE sig_signal_events"
                " SET status = 'suppressed', suppressed_until = now() + interval '7 days'"
                " WHERE signal_id = :sid"
            ),
            {"sid": g_sig.signal_id},
        )
        kept_suppressed = upsert_signal_event(
            s, t, dedup_key=f"v2_growth:credit_stuffing:{t}", signal_code="S4",
            entity_type="customer", entity_id=f"c:{c1}", severity="high",
            title="赊销复发测试", detail="抑制期内检出", reopen_if_closed=True,
        )
        assert kept_suppressed.status == "suppressed"
        s.commit()

    # BL-08 / P1-2：SchedulerRuntime 注册全部 8 个任务 + 租户隔离摘要留存与 digest_handler 回调
    monkeypatch.delenv("SMB_ENVIRONMENT", raising=False)
    monkeypatch.delenv("SMB_DEMO_MODE", raising=False)
    monkeypatch.delenv("SMB_SCHEDULER", raising=False)
    digests_caught: list[tuple[str, str, dict[str, object]]] = []
    rt = SchedulerRuntime(
        enabled=True,
        engine=app_engine,
        advisory_lock_key=99118877,
        digest_handler=lambda jid, tid, payload: digests_caught.append((jid, tid, payload)),
    )
    try:
        assert rt.start() is True
        rt.run_weekly_brief_job()
        rt.run_monthly_review_job()
        rt.run_evening_fallback_job()
        snap = rt.status_snapshot(tenant_id=t)
        expected_ids = {
            V2_PATROL_JOB_ID,
            V2_WEEKLY_BRIEF_JOB_ID,
            V2_WEEKLY_FLYWHEEL_JOB_ID,
            V2_MONTHLY_REVIEW_JOB_ID,
            IM_MORNING_WEBHOOKS_JOB_ID,
            IM_EVENING_WEBHOOKS_JOB_ID,
            "evening_fallback",
            "im_webhook_schedule_tick",
        }
        assert expected_ids <= set(snap["next_runs"].keys())
        assert "reports" not in snap["last_runs"][V2_WEEKLY_BRIEF_JOB_ID]
        assert V2_WEEKLY_BRIEF_JOB_ID in snap["tenant_digests"]
        assert snap["tenant_digests"][V2_WEEKLY_BRIEF_JOB_ID]["active_actions"] >= 1
        assert V2_MONTHLY_REVIEW_JOB_ID in snap["tenant_digests"]
        assert "evening_fallback" in snap["tenant_digests"]
        assert rt.status_snapshot(tenant_id="other-isolated-tenant")["tenant_digests"] == {}
        assert any(jid == V2_WEEKLY_BRIEF_JOB_ID and tid == t for jid, tid, _ in digests_caught)
    finally:
        rt.shutdown()


def test_bl10_bl11_growth_skills_and_flywheel_walk_forward(seed, as_role) -> None:
    """BL-10 / BL-11：总部回款联动、可售仓隔离、红冲排除与滚动时间切分飞轮。"""
    t = seed.tenant_id
    with seed.session() as s:
        b = _seed_batch(s, t, "gw")
        s.execute(
            text(
                "INSERT INTO sync_batch_coverage (tenant_id,batch_id,domain,business_date,status)"
                " SELECT :t,:b,'returns',d::date,'complete'"
                " FROM generate_series('2026-09-01'::date,'2026-09-30'::date,'1 day') d"
            ),
            {"t": t, "b": b},
        )
        hq = s.execute(
            text(
                "INSERT INTO std_customers (tenant_id, name, customer_role)"
                " VALUES (:t, '联华总部', 'chain_hq') RETURNING customer_id"
            ),
            {"t": t},
        ).scalar_one()
        st = s.execute(
            text(
                "INSERT INTO std_customers"
                " (tenant_id, external_code, name, customer_role, billing_customer_id)"
                " VALUES (:t, 'LH-ST', '联华门店', 'terminal', :hq) RETURNING customer_id"
            ),
            {"t": t, "hq": hq},
        ).scalar_one()
        st2 = s.execute(
            text(
                "INSERT INTO std_customers"
                " (tenant_id, external_code, name, customer_role)"
                " VALUES (:t, 'PEER-ST', '同伴门店', 'terminal') RETURNING customer_id"
            ),
            {"t": t},
        ).scalar_one()
        p_ok = s.execute(
            text(
                "INSERT INTO std_products (tenant_id, sku, name, base_category, unit_cost_cents)"
                " VALUES (:t, 'SKU-WS-1', '热销水', '饮料', 500) RETURNING product_id"
            ),
            {"t": t},
        ).scalar_one()
        w_sell = s.execute(
            text(
                "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                " VALUES (:t, '主仓', 'main', TRUE) RETURNING warehouse_id"
            ),
            {"t": t},
        ).scalar_one()
        w_dmg = s.execute(
            text(
                "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                " VALUES (:t, '残次仓', 'damaged', FALSE) RETURNING warehouse_id"
            ),
            {"t": t},
        ).scalar_one()
        # 主仓较早可售快照被残次仓更新快照时间靠后时，不可被遮蔽
        s.execute(
            text(
                "INSERT INTO std_inventory_snapshots"
                " (tenant_id, snapshot_date, warehouse_id, product_id, on_hand, available)"
                " VALUES (:t, '2026-09-25', :ws, :p, 100, 100),"
                "        (:t, '2026-09-28', :wd, :p, 5, 5)"
            ),
            {"t": t, "ws": w_sell, "wd": w_dmg, "p": p_ok},
        )
        # 联华门店 60000 销售，联华总部同月回款 60000（不应误判赊销虚假繁荣）
        so = s.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                "  delivery_store_id, batch_id)"
                " VALUES (:t, 'SO-LH-1', '2026-09-10', '2026-09-10T10:00:00+08:00',"
                "  :hq, :st, :b) RETURNING order_id"
            ),
            {"t": t, "hq": hq, "st": st, "b": b},
        ).scalar_one()
        s.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty)"
                " VALUES (:t, :so, :p, '箱', 60, 1000, '箱', 60)"
            ),
            {"t": t, "so": so, "p": p_ok},
        )
        # 同伴门店先买后全额红冲，不应计作可卖未卖有效成交客户
        so2 = s.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id, batch_id)"
                " VALUES (:t, 'SO-PEER-1', '2026-09-10', '2026-09-10T10:00:00+08:00', :s2, :b)"
                " RETURNING order_id"
            ),
            {"t": t, "s2": st2, "b": b},
        ).scalar_one()
        so2_rev = s.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                "  is_reversal, original_doc_id, batch_id)"
                " VALUES (:t, 'SO-PEER-REV', '2026-09-11', '2026-09-11T10:00:00+08:00',"
                "  :s2, TRUE, :orig, :b) RETURNING order_id"
            ),
            {"t": t, "s2": st2, "orig": so2, "b": b},
        ).scalar_one()
        s.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty)"
                " VALUES (:t, :s1, :p, '箱', 10, 1000, '箱', 10),"
                "        (:t, :s2, :p, '箱', 10, 1000, '箱', 10)"
            ),
            {"t": t, "s1": so2, "s2": so2_rev, "p": p_ok},
        )
        s.execute(
            text(
                "INSERT INTO std_payments"
                " (tenant_id, doc_no, business_date, posted_at,"
                "  customer_id, amount_cents, batch_id)"
                " VALUES (:t, 'PAY-HQ-1', '2026-09-15',"
                "  '2026-09-15T10:00:00+08:00', :hq, 60000, :b)"
            ),
            {"t": t, "hq": hq, "b": b},
        )
        # 多店连锁集团（总部 HQ2 + 门店A 60000 + 门店B 140000，总部仅回款 60000，回款率仅 30%）
        hq2 = s.execute(
            text(
                "INSERT INTO std_customers (tenant_id, name, customer_role)"
                " VALUES (:t, '华联二集团总部', 'chain_hq') RETURNING customer_id"
            ),
            {"t": t},
        ).scalar_one()
        st2_a = s.execute(
            text(
                "INSERT INTO std_customers"
                " (tenant_id, external_code, name, customer_role, billing_customer_id)"
                " VALUES (:t, 'HL2-A', '华联二A店', 'terminal', :hq2) RETURNING customer_id"
            ),
            {"t": t, "hq2": hq2},
        ).scalar_one()
        st2_b = s.execute(
            text(
                "INSERT INTO std_customers"
                " (tenant_id, external_code, name, customer_role, billing_customer_id)"
                " VALUES (:t, 'HL2-B', '华联二B店', 'terminal', :hq2) RETURNING customer_id"
            ),
            {"t": t, "hq2": hq2},
        ).scalar_one()
        for doc_n, st_id, qty in (("SO-HL2-A", st2_a, 60), ("SO-HL2-B", st2_b, 140)):
            so_m = s.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, batch_id)"
                    " VALUES (:t, :dn, '2026-09-10', '2026-09-10T10:00:00+08:00',"
                    "  :hq2, :st, :b) RETURNING order_id"
                ),
                {"t": t, "dn": doc_n, "hq2": hq2, "st": st_id, "b": b},
            ).scalar_one()
            s.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty)"
                    " VALUES (:t, :so, :p, '箱', :q, 1000, '箱', :q)"
                ),
                {"t": t, "so": so_m, "p": p_ok, "q": qty},
            )
        # 基期 8 月：门店A 40000 + 门店B 80000（共 120000），9 月增至 200000（+67%）仅收 60000
        for doc_n, st_id, qty in (("SO-HL2-A0", st2_a, 40), ("SO-HL2-B0", st2_b, 80)):
            so_m0 = s.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, batch_id)"
                    " VALUES (:t, :dn, '2026-08-15', '2026-08-15T10:00:00+08:00',"
                    "  :hq2, :st, :b) RETURNING order_id"
                ),
                {"t": t, "dn": doc_n, "hq2": hq2, "st": st_id, "b": b},
            ).scalar_one()
            s.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty)"
                    " VALUES (:t, :so, :p, '箱', :q, 1000, '箱', :q)"
                ),
                {"t": t, "so": so_m0, "p": p_ok, "q": qty},
            )
        s.execute(
            text(
                "INSERT INTO std_payments"
                " (tenant_id, doc_no, business_date, posted_at,"
                "  customer_id, amount_cents, batch_id)"
                " VALUES (:t, 'PAY-HL2-HQ', '2026-09-18', '2026-09-18T10:00:00+08:00',"
                "  :hq2, 60000, :b)"
            ),
            {"t": t, "hq2": hq2, "b": b},
        )
        s.execute(
            text(
                "INSERT INTO std_ar_snapshots"
                " (tenant_id, snapshot_date, customer_id, balance_cents)"
                " VALUES (:t, '2026-09-30', :hq2, 80000)"
            ),
            {"t": t, "hq2": hq2},
        )
        s.commit()

    with rls_session(t, "boss-1", "boss", read_only=True) as ro_s:
        cs = diagnose_credit_stuffing_from_db(
            ro_s,
            t,
            case_id="cs-p3",
            store_canonical_key="LH-ST",
            baseline_start=date(2026, 8, 1),
            baseline_end=date(2026, 9, 1),
            current_start=date(2026, 9, 1),
            current_end=date(2026, 10, 1),
        )
        assert cs.current_judgment.status != "supported"
        # P1-5：多店集团仅回款 60000 / 集团总销 200000 = 30%，绝不可用总部整笔回款遮掩单店未回款
        cs_multi = diagnose_credit_stuffing_from_db(
            ro_s,
            t,
            case_id="cs-p3-multi",
            store_canonical_key="HL2-A",
            baseline_start=date(2026, 8, 1),
            baseline_end=date(2026, 9, 1),
            current_start=date(2026, 9, 1),
            current_end=date(2026, 10, 1),
        )
        assert cs_multi.current_judgment.status == "supported"
        assert cs_multi.current_judgment.fault_stage == "cash_collection_match"
        ps_multi = diagnose_people_supply_from_db(
            ro_s,
            t,
            case_id="ps-p3-multi",
            store_canonical_key="HL2-A",
            as_of_date=date(2026, 9, 30),
        )
        # 总部 AR 按同结算组基期销售（120000 * 30 / 60 = 60000）比较：80000/60000 < 1.50
        assert ps_multi.mechanism_signature.stage_vector["ar_pressure_suppression"] == "pass"
        assert any("按结算总部合并口径" in e.summary for e in ps_multi.case_evidence)
        ws = diagnose_whitespace_from_db(
            ro_s,
            t,
            case_id="ws-p3",
            store_canonical_key="PEER-ST",
            canonical_sku="SKU-WS-1",
            window_start=date(2026, 9, 1),
            window_end=date(2026, 10, 1),
        )
        assert float(ws.aligned_metrics.warehouse_available_qty or 0) == 100.0
        assert ws.extra_verifier_facts["store_purchase_count"] == 0

    with as_role(t, "boss-1", "boss") as rs:
        # BL-11：walk-forward 回测支持多月连续迭代；flywheel_store 保留 period_payment_cents
        items = [
            TimeSplitBacktestItem(
                item_id=f"i-{i}",
                observation_date=date(2026, 7, 1) + timedelta(days=i * 10),
                outcome_date=date(2026, 7, 15) + timedelta(days=i * 10),
                ground_truth_fault_stage="apparent_churn_hidden_blocker",
                ground_truth_should_act=True,
                baseline_fault_stage="apparent_churn_hidden_blocker",
                baseline_acted=False,
                candidate_fault_stage="apparent_churn_hidden_blocker",
                candidate_acted=True,
                candidate_outcome_improved=True,
            )
            for i in range(4)
        ]
        bt = run_time_split_backtest(
            "apparent_churn",
            items,
            cutoff_date=date(2026, 9, 1),
            min_samples=4,
            rolling_walk_forward=True,
        )
        assert bt.gate_status == "passed"

        snap_saved = record_diagnosis_snapshot_db(
            rs,
            t,
            cs,
            observation_date=date(2026, 9, 30),
            created_by="boss-1",
            created_by_role="boss",
        )
        bmj = rs.scalar(
            text(
                "SELECT baseline_metrics_json FROM diag_snapshots"
                " WHERE tenant_id = :t AND snapshot_id = :sid"
            ),
            {"t": t, "sid": str(snap_saved["snapshot_id"])},
        )
        assert isinstance(bmj, dict)
        assert "period_payment_cents" in bmj
        assert "period_return_cents" in bmj

        for idx, (obs_d, out_d) in enumerate(
            [
                (date(2026, 7, 1), date(2026, 7, 15)),
                (date(2026, 8, 1), date(2026, 8, 15)),
                (date(2026, 8, 5), date(2026, 8, 20)),
                (date(2026, 8, 10), date(2026, 8, 25)),
            ]
        ):
            diag_i = cs
            snap_d = record_diagnosis_snapshot_db(
                rs,
                t,
                diag_i,
                observation_date=obs_d,
                created_by="boss-1",
                created_by_role="boss",
                snapshot_id=f"snap-p3-{idx}-{t[-6:]}",
            )
            submit_diagnosis_feedback_db(
                rs,
                t,
                snapshot_id=str(snap_d["snapshot_id"]),
                actor_id="boss-1",
                actor_role="boss",
                decision="reclassified",
                feedback_date=obs_d + timedelta(days=1),
                actual_fault_stage="normal_stocking",
                actual_reason="总部已全额打款",
            )
            rs.execute(
                text(
                    "UPDATE diag_feedbacks SET outcome_date = :od, outcome_status = 'no_change',"
                    " outcome_horizon_days = 14 WHERE tenant_id = :t AND snapshot_id = :sid"
                ),
                {"od": out_d, "t": t, "sid": str(snap_d["snapshot_id"])},
            )
        fw = run_flywheel_learning_cycle_db(rs, t, as_of_date=date(2026, 9, 30), role="boss")
        assert fw is not None
        assert fw["backtest_runs_count"] >= 2
        fb_run = next(r for r in fw["backtest_runs"] if "sample_count" in r)
        assert fb_run["sample_count"] == 4
        bt_db_cnt = rs.scalar(
            text("SELECT COUNT(*) FROM diag_backtest_runs WHERE tenant_id = :t"), {"t": t}
        )
        assert int(bt_db_cnt or 0) >= 2


def test_bl12_bl13_bl14_bl15_bl16_bl19_bl22_bl23_bl24_regressions(seed, as_role) -> None:
    """BL-12~16 / BL-19 / BL-22 / BL-23 / BL-24①③ 全量库内回归。"""
    t = seed.tenant_id
    with seed.session() as s:
        b = _seed_batch(s, t, "misc", cutoff="2026-10-31T23:59:59+08:00")
        for dom in ("returns", "cost", "sales_lines"):
            _seed_cov(s, t, b, dom, "2026-08-01", "2026-09-30")
        c = s.execute(
            text(
                "INSERT INTO std_customers (tenant_id, name, customer_role)"
                " VALUES (:t, '顺发超市', 'terminal') RETURNING customer_id"
            ),
            {"t": t},
        ).scalar_one()
        c_pending = s.execute(
            text(
                "INSERT INTO std_customers (tenant_id, name, customer_role)"
                " VALUES (:t, '纯待确认门店', 'terminal') RETURNING customer_id"
            ),
            {"t": t},
        ).scalar_one()
        p = s.execute(
            text(
                "INSERT INTO std_products"
                " (tenant_id, sku, name, base_category, unit_cost_cents, attr_tags)"
                " VALUES (:t, 'SKU-M1', '好茶', '茶饮', 600, ARRAY['品牌:中国好茶'])"
                " RETURNING product_id"
            ),
            {"t": t},
        ).scalar_one()
        w_sell = s.execute(
            text(
                "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                " VALUES (:t, '主仓', 'main', TRUE) RETURNING warehouse_id"
            ),
            {"t": t},
        ).scalar_one()
        w_virt = s.execute(
            text(
                "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                " VALUES (:t, '虚拟隔离仓', 'virtual', FALSE) RETURNING warehouse_id"
            ),
            {"t": t},
        ).scalar_one()
        s.execute(
            text(
                "INSERT INTO std_inventory_snapshots"
                " (tenant_id, snapshot_date, warehouse_id, product_id, on_hand, expiry_date)"
                " VALUES (:t, '2026-09-20', :ws, :p, 100, '2027-06-01'),"
                "        (:t, '2026-09-28', :wv, :p, 80, '2026-10-05')"
            ),
            {"t": t, "ws": w_sell, "wv": w_virt, "p": p},
        )
        # 正常 confirmed 单 + 主档兜底成本倒挂 + 负单价折让 + 赠品 + 待确认单 + 已红冲单
        so_ok = s.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                "  route_name, batch_id)"
                " VALUES (:t, 'SO-M1', '2026-09-10', '2026-09-10T10:00:00+08:00', :c, '城东线', :b)"
                " RETURNING order_id"
            ),
            {"t": t, "c": c, "b": b},
        ).scalar_one()
        s.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents, is_free_gift)"
                " VALUES (:t, :o, :p, '箱', 5, 400, '箱', 5, NULL, FALSE)"
            ),
            {"t": t, "o": so_ok, "p": p},
        )
        so_ok_line = s.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents, is_free_gift)"
                " VALUES (:t, :o, :p, '箱', 5, 400, '箱', 5, 600, FALSE)"
                " RETURNING line_id"
            ),
            {"t": t, "o": so_ok, "p": p},
        ).scalar_one()
        s.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents, is_free_gift)"
                " VALUES"
                " (:t, :o, :p, '箱', 2, 0, '箱', 2, 600, TRUE)"
            ),
            {"t": t, "o": so_ok, "p": p},
        )
        so_neg7 = s.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                "  route_name, batch_id)"
                " VALUES (:t, 'SO-NEG-7', '2026-07-10',"
                "  '2026-07-10T10:00:00+08:00', :c, '城东线', :b)"
                " RETURNING order_id"
            ),
            {"t": t, "c": c, "b": b},
        ).scalar_one()
        s.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents, is_free_gift)"
                " VALUES (:t, :o, :p, '箱', 1, -100, '箱', 1, 600, FALSE)"
            ),
            {"t": t, "o": so_neg7, "p": p},
        )
        # 已驳回退货 + 已确认无源单退货 + 多行同 SKU 对应入库流水（BL-13, BL-22, BL-23）
        rt_rej = s.execute(
            text(
                "INSERT INTO std_returns"
                " (tenant_id, doc_no, business_date, posted_at, customer_id,"
                "  return_status, is_reversal, batch_id)"
                " VALUES (:t, 'RT-REJ-REV', '2026-09-15', '2026-09-15T10:00:00+08:00',"
                "  :c, 'rejected', TRUE, :b) RETURNING return_id"
            ),
            {"t": t, "c": c, "b": b},
        ).scalar_one()
        s.execute(
            text(
                "INSERT INTO std_return_lines"
                " (tenant_id, return_id, source_line_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, is_free_gift)"
                " VALUES (:t, :r, :sl, :p, '箱', 3, 400, '箱', 3, FALSE)"
            ),
            {"t": t, "r": rt_rej, "sl": so_ok_line, "p": p},
        )
        rt_ok = s.execute(
            text(
                "INSERT INTO std_returns"
                " (tenant_id, doc_no, business_date, posted_at, customer_id,"
                "  return_status, batch_id)"
                " VALUES (:t, 'RT-OK', '2026-09-16', '2026-09-16T10:00:00+08:00',"
                "  :c, 'confirmed', :b) RETURNING return_id"
            ),
            {"t": t, "c": c, "b": b},
        ).scalar_one()
        s.execute(
            text(
                "INSERT INTO std_return_lines"
                " (tenant_id, return_id, source_line_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, is_free_gift)"
                " VALUES (:t, :r, :sl, :p, '箱', 1, 400, '箱', 1, FALSE),"
                "        (:t, :r, :sl, :p, '箱', 1, 400, '箱', 1, FALSE),"
                "        (:t, :r, :sl, :p, '箱', 2, 400, '箱', 2, TRUE)"
            ),
            {"t": t, "r": rt_ok, "sl": so_ok_line, "p": p},
        )
        s.execute(
            text(
                "INSERT INTO std_inventory_moves"
                " (tenant_id, doc_no, business_date, batch_id, line_no, sku,"
                "  move_kind, source_doc_no, base_qty, to_warehouse, source_system)"
                " VALUES (:t, 'MV-RET-1', '2026-09-16', :b, '1', 'SKU-M1',"
                "  'sale_return', 'RT-OK', 2, '主仓', 'erp-test')"
            ),
            {"t": t, "b": b},
        )
        # 8 月对比销售供瀑布与 ROI 使用
        so_8 = s.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                "  route_name, batch_id)"
                " VALUES (:t, 'SO-M0', '2026-08-10', '2026-08-10T10:00:00+08:00', :c, '城东线', :b)"
                " RETURNING order_id"
            ),
            {"t": t, "c": c, "b": b},
        ).scalar_one()
        s.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents, is_free_gift)"
                " VALUES (:t, :o, :p, '箱', 10, 1000, '箱', 10, 600, FALSE)"
            ),
            {"t": t, "o": so_8, "p": p},
        )
        # 待确认单据 + 非法采购单（供 BL-14 / BL-24①②）
        so_pend = s.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                "  order_status, is_reversal, original_doc_id, batch_id)"
                " VALUES (:t, 'SO-PEND-REV', '2026-10-05', '2026-10-05T10:00:00+08:00',"
                "  :c, 'pending_confirmation', TRUE, :orig, :b) RETURNING order_id"
            ),
            {"t": t, "c": c, "orig": so_ok, "b": b},
        ).scalar_one()
        s.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents, is_free_gift)"
                " VALUES (:t, :o, :p, '箱', 1, 400, '箱', 1, 600, FALSE)"
            ),
            {"t": t, "o": so_pend, "p": p},
        )
        so_pend_c = s.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                "  order_status, batch_id)"
                " VALUES (:t, 'SO-PEND-ONLY', '2026-10-04', '2026-10-04T10:00:00+08:00',"
                "  :cp, 'pending_confirmation', :b) RETURNING order_id"
            ),
            {"t": t, "cp": c_pending, "b": b},
        ).scalar_one()
        s.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents, is_free_gift)"
                " VALUES (:t, :o, :p, '箱', 1, 400, '箱', 1, 600, FALSE)"
            ),
            {"t": t, "o": so_pend_c, "p": p},
        )
        s.commit()

    with as_role(t, "boss-1", "boss") as rs:
        # 跨月守恒凭证 V-CROSS（9 月 6000 + 10 月 4000 = 10000）
        upsert_v2_fee_entry(
            rs, t, "2026-09", "品牌甲", "跨月费1",
            confirmed_comp_cents=6000, voucher_no="V-CROSS", voucher_amount_cents=10000,
            unique_offset_target="split_by_voucher_evidence",
        )
        upsert_v2_fee_entry(
            rs, t, "2026-10", "品牌甲", "跨月费2",
            cost_offset_cents=4000, voucher_no="V-CROSS", voucher_amount_cents=10000,
            unique_offset_target="split_by_voucher_evidence",
        )
        # BL-12：无单据成本时停算 + 跳过负单价并披露 + 整行亏损一致
        inv = scan_three_level_inversions_db(rs, t, period="2026-09")
        assert inv.l1_inverted_count == 1
        assert inv.missing_cost_line_count == 1
        assert inv.l1_total_loss_cents == 1000
        assert sum(x.l1_margin_cents for x in inv.items) == -1000
        inv_neg = scan_three_level_inversions_db(
            rs, t, period="2026-07", review_threshold=Decimal("0.10")
        )
        assert inv_neg.exceeds_threshold_count == 0
        assert any("负单价折让" in d for d in inv_neg.disclosures)

        # BL-13：中文品牌不塌缩 + 驳回红冲退单不误锁瀑布
        wf = compute_gross_margin_waterfall_db(
            rs, t, baseline_period="2026-08", current_period="2026-09",
            split_dimension="brand_x_channel",
        )
        assert wf.status == "locked_insufficient_cost_coverage"
        assert wf.excluded_missing_cost_disclosure.current_excluded_sales_cents == 2000
        assert wf.cross_period_reversal_count == wf.unlinked_reversal_count == 0
        assert any("中国好茶" in lbl for lbl in wf.bucket_labels)

        # BL-14：跨月凭证带 period='2026-09' 仍判 balanced=1；pending 期后红冲不锁活动 ROI
        vrep = audit_voucher_conservation(rs, t, period="2026-09")
        assert len(vrep.balanced_vouchers) == 1
        assert len(vrep.imbalanced_vouchers) == 0
        roi = evaluate_self_funded_campaign_roi(
            rs, t, campaign_id="C1",
            campaign_period=("2026-09-01", "2026-09-30"),
            baseline_period=("2026-08-01", "2026-08-31"),
        )
        assert roi.cross_period_reversal_count == 0

        # BL-15：主档现价不回填历史成本，缺成本超过阈值暂停沙盘
        with rls_session(t, "boss-1", "boss", read_only=True) as ro_s:
            sb = run_historical_whatif_sandbox(
                ro_s, t, period="2026-09", levers=WhatIfLevers(), brand_or_category="中国好茶"
            )
            assert sb.computable is False
            assert sb.missing_cost_line_count >= 1

        # BL-16：安全带全部金额为元（无 cents）且 virtual 不可售仓不误报临期
        sf = evaluate_safety_floor(rs, t, as_of_date=date(2026, 9, 30))
        assert all("cents" not in a.detail for a in sf.alerts)
        assert not any("虚拟隔离仓" in a.detail for a in sf.alerts)
        assert not any(
            a.invariant_id == "sf_06_verified_cost_inversion_and_near_expiry" and "临期" in a.detail
            for a in sf.alerts
        )

        # BL-22：3 条语义模板准确度
        ws_rows = run_query(rs, "warehouse_stock", {"sku": "SKU-M1"})
        assert any(
            r["warehouse_name"] == "主仓" and float(r["on_hand"]) == 100.0 for r in ws_rows
        )
        ar_rows = run_query(rs, "customer_ar_detail", {"customer_id": c})
        ar_by_doc = {r["doc_no"]: r["order_cents"] for r in ar_rows}
        assert ar_by_doc.get("SO-M1") == 4000
        assert "SO-PEND-REV" not in ar_by_doc
        ful_rows = run_query(rs, "order_line_fulfillment", {"doc_no": "SO-M1"})
        ret_ful = next(r for r in ful_rows if float(r["returned_base_qty"]) > 0)
        assert float(ret_ful["returned_base_qty"]) == 4.0
        assert float(ret_ful["received_return_base_qty"]) == 2.0

        # BL-23：滚动回测忽略 rejected 退单与赠品行（只读会话调用）
        with rls_session(t, "boss-1", "boss", read_only=True) as ro_s:
            bt_rej = run_erp_rolling_backtest_db(
                ro_s, t, history_start=date(2026, 9, 10), history_end=date(2026, 9, 15)
            )
            assert bt_rej.return_rows_observed == 0
            bt_ok = run_erp_rolling_backtest_db(
                ro_s, t, history_start=date(2026, 9, 10), history_end=date(2026, 9, 16)
            )
            assert bt_ok.return_rows_observed == 2

        # BL-24①③：虚拟仓单列披露；pending_confirmation 客户不判 active
        exp = evaluate_expiry_clearance(rs, t, as_of_date=date(2026, 9, 30))
        assert any("虚拟隔离仓" in d for d in exp.disclosures)
        lc = store_lifecycle(rs, t, date(2026, 10, 5))
        p_row = next((r for r in lc.items if r.get("customer_name") == "纯待确认门店"), None)
        assert p_row is None or (p_row.get("order_count") == 0 and p_row.get("status") != "active")

        # BL-24②：supplier_party 非法正则拒绝
        with pytest.raises(ValidationError, match="rule_name"):
            preview_rule(
                rs,
                RuleSpec(
                    link_type="PARTY_OF",
                    rule_name="bad-re",
                    matcher_kind="supplier_party",
                    subject_type="supplier_text",
                    party_key="p1",
                    pattern="[unclosed",
                ),
                t,
            )

    # BL-19："改天去顺发超市送货" 不篡改上一条笔记（在业务员本人 RLS 会话下执行）
    with as_role(t, "rep-1", "sales") as rep_s:
        n1 = handle_note_message(
            rep_s,
            InboundMessage(
                tenant_id=t, channel="wecom", msg_id="n1",
                from_user="rep-1", text="顺发超市今天陈列不错",
                timestamp="2026-09-30T10:00:00+08:00",
            ),
            user_id="rep-1",
        )
        n2 = handle_note_message(
            rep_s,
            InboundMessage(
                tenant_id=t, channel="wecom", msg_id="n2",
                from_user="rep-1", text="改天去顺发超市送货",
                timestamp="2026-09-30T10:01:00+08:00",
            ),
            user_id="rep-1",
        )
        assert n1.record_id != n2.record_id
        assert "已改记到" not in n2.receipt_text
        for idx_np, phrase in enumerate(("改为明天送", "改到下周三", "改善陈列后动销好")):
            n_extra = handle_note_message(
                rep_s,
                InboundMessage(
                    tenant_id=t, channel="wecom", msg_id=f"np-{idx_np}",
                    from_user="rep-1", text=phrase,
                    timestamp=f"2026-09-30T10:0{idx_np + 2}:00+08:00",
                ),
                user_id="rep-1",
            )
            assert n_extra.record_id is not None
            assert n_extra.record_id != n1.record_id
            assert "已改记到" not in n_extra.receipt_text


def test_bl20_app_does_not_regress_readonly_mounts(seed, monkeypatch) -> None:
    """确认 app 健康检查与调度状态路由可正常响应且按当前租户隔离摘要。"""
    monkeypatch.setenv("SMB_ENVIRONMENT", "test")
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "pw-p3-test")
    app = create_app(local_identity=(seed.tenant_id, "boss-1", "boss"))
    client = TestClient(app, client=("127.0.0.1", 50000))
    assert client.get("/healthz").status_code == 200
    st = client.get("/api/admin/scheduler/status", auth=("boss-1", "pw-p3-test"))
    assert st.status_code == 200
    body = st.json()
    assert "tenant_digests" in body
    assert all("reports" not in v for v in (body.get("last_runs") or {}).values())
