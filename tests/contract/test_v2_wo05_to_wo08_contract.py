"""V2-WO-05 ~ V2-WO-08 真实 PostgreSQL RLS + FastAPI + 调度器 + CLI 契约测试。

全链路验证：
1. 临期分级处置与清库测算（残次仓隔离、品牌政策核查、财务假设门禁、
   ops/scm 零成本泄露、sales 403、A 级单据核验）；
2. Wave 2 品牌返利坎级三本账 & 三级倒挂监控（真实 PG 进货/90天动销/临期排除、非财务岗拒绝）；
3. 历史账套 What-If 只读试算沙盘（仅 boss/finance、PG 内核 transaction_read_only=on 物理防写回、
   admin/ops/scm/sales 全拒、Verifier 2.0 强校验）；
4. 影子运行月度五门禁验收（空库绝不假通过 -> 达标租户全门禁通过）；
5. 周报/月报节奏调度（build_v2_weekly_brief / build_v2_monthly_close_review / create_scheduler）；
6. FastAPI `/v2` ECharts 5 + A/B/C 核验结案界面 + 6 条新 `/api/v2/*` 路由 + 语义注册表本地锁；
7. CLI `smb v2 expiry-clearance / whatif-sandbox / shadow-report / blind-ab`。
"""

from __future__ import annotations

import base64
import calendar
import json
import sys
import uuid
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from shangmao.actions.loop import (
    create_action_from_signal,
    transition_action_status,
    upsert_signal_event,
    validate_verification_evidence,
    verify_and_close_action,
)
from shangmao.api.app import create_app
from shangmao.cli import main as cli_main
from shangmao.db.engine import app_engine, owner_engine
from shangmao.db.session import rls_session
from shangmao.eval_v2.blind_ab_and_shadow import evaluate_shadow_run_acceptance_db
from shangmao.finance.inversion_wave2 import scan_three_level_inversions_db
from shangmao.finance.rebate_tier_tracker import (
    BrandRebateProtocol,
    RebateTierStep,
    evaluate_brand_rebate_tiers_db,
)
from shangmao.finance.v2_wave1 import upsert_v2_fee_entry
from shangmao.inventory.expiry_clearance_estimator import (
    ClearanceDiscountAssumptions,
    build_expiry_clearance_grade_a_evidence,
    evaluate_expiry_clearance,
)
from shangmao.reconcile.freeze import freeze_period
from shangmao.sandbox_whatif.engine import WhatIfLevers, run_historical_whatif_sandbox
from shangmao.sandbox_whatif.guard import SANDBOX_MANDATORY_BANNER
from shangmao.scheduler.jobs import (
    V2_MONTHLY_REVIEW_JOB_ID,
    V2_WEEKLY_BRIEF_JOB_ID,
    build_v2_monthly_close_review,
    build_v2_weekly_brief,
    create_scheduler,
)
from shangmao.semantic.registry import run_query
from shangmao.v2_runtime import V2_LOCAL_ONLY_TEMPLATES

pytestmark = pytest.mark.contract

_AS_OF = date(2026, 11, 20)


def _basic_auth(user: str, pw: str) -> dict[str, str]:
    tok = base64.b64encode(f"{user}:{pw}".encode()).decode("ascii")
    return {"Authorization": f"Basic {tok}"}


def _seed_tenant_data(tenant: str) -> dict[str, int]:
    """用 owner 连接造一个干净合成租户的业务事实（临期、残次仓、倒挂、进销、台账、工时）。"""
    eng = owner_engine()
    with eng.begin() as conn:
        batch_id = int(
            conn.execute(
                text(
                    "INSERT INTO sync_batches "
                    "(tenant_id, data_cutoff_at, exporter_name, batch_hash) "
                    "VALUES (:t, '2026-11-20T08:00:00+08:00', 'lakala_synth', :bh) "
                    "RETURNING batch_id"
                ),
                {"t": tenant, "bh": f"hash-{tenant}"},
            ).scalar_one()
        )
        wh_main = int(
            conn.execute(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable) "
                    "VALUES (:t, '主仓A', 'main', TRUE) RETURNING warehouse_id"
                ),
                {"t": tenant},
            ).scalar_one()
        )
        wh_dmg = int(
            conn.execute(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable) "
                    "VALUES (:t, '残次仓B', 'damaged', FALSE) RETURNING warehouse_id"
                ),
                {"t": tenant},
            ).scalar_one()
        )
        cust_id = int(
            conn.execute(
                text(
                    "INSERT INTO std_customers "
                    "(tenant_id, name, customer_role, payment_term_days) "
                    "VALUES (:t, '合成测试门店01', 'terminal', 30) RETURNING customer_id"
                ),
                {"t": tenant},
            ).scalar_one()
        )
        # 商品 1：有保质期 180 天 + 品牌饮料A + 有成本 5000 分（匹配有效临期政策）
        p1 = int(
            conn.execute(
                text(
                    "INSERT INTO std_products "
                    "(tenant_id, sku, name, base_category, unit_cost_cents, attr_tags) "
                    "VALUES (:t, 'SKU-DRINK-01', '气泡水箱装', '饮料', 5000, "
                    "        ARRAY['brand:饮料A', 'shelf_life_days:180']) RETURNING product_id"
                ),
                {"t": tenant},
            ).scalar_one()
        )
        # 商品 2：缺保质期 + 缺成本（验证绝不猜测与绝不推算货值）
        p2 = int(
            conn.execute(
                text(
                    "INSERT INTO std_products "
                    "(tenant_id, sku, name, base_category, unit_cost_cents, attr_tags) "
                    "VALUES (:t, 'SKU-SNACK-02', '坚果礼盒', '休食', NULL, "
                    "        ARRAY['brand:休食B']) RETURNING product_id"
                ),
                {"t": tenant},
            ).scalar_one()
        )
        # 商品 3：快周转无临期商品（用于品牌返利冲坎候选）
        p3 = int(
            conn.execute(
                text(
                    "INSERT INTO std_products "
                    "(tenant_id, sku, name, base_category, unit_cost_cents, attr_tags) "
                    "VALUES (:t, 'SKU-DRINK-FAST', '纯水箱装', '饮料', 4000, "
                    "        ARRAY['brand:饮料A', 'shelf_life_days:360']) RETURNING product_id"
                ),
                {"t": tenant},
            ).scalar_one()
        )
        # 有效品牌临期政策（仅覆盖 饮料A）
        conn.execute(
            text(
                "INSERT INTO std_policies (tenant_id, name, valid_from, valid_to, details) "
                "VALUES (:t, '饮料A临期政策2026', '2026-01-01', '2026-12-31', "
                "        CAST(:det AS jsonb))"
            ),
            {
                "t": tenant,
                "det": json.dumps(
                    {
                        "policy_type": "expiry_policy",
                        "brand": "饮料A",
                        "return_to_vendor_allowed": True,
                        "forbidden_channels": ["线上拼团低价渠"],
                    },
                    ensure_ascii=False,
                ),
            },
        )
        # 库存快照：先放 1 条昨日已被取代的旧效期快照（验证 DISTINCT ON (wh, prod) 绝不重算）
        # 今日主仓 p1 剩 50 天（占比 50/180=27.8%<=33.3% -> ratio_breach）
        # p2 主仓剩 20 天（缺保质期 -> tier_30d，缺成本）
        # p1 残次仓剩 10 天（必须被物理隔离）
        # p3 主仓剩 280 天（健康快周转品）
        conn.execute(
            text(
                "INSERT INTO std_inventory_snapshots "
                "(tenant_id, snapshot_date, warehouse_id, product_id, on_hand, "
                " allocated, available, expiry_date) VALUES "
                "(:t, '2026-11-19', :wm, :p1, 100, 0, 100, '2026-12-01'),"
                "(:t, '2026-11-20', :wm, :p1, 20,  0, 20,  '2027-01-09'),"
                "(:t, '2026-11-20', :wm, :p2, 15,  0, 15,  '2026-12-10'),"
                "(:t, '2026-11-20', :wd, :p1, 8,   0, 0,   '2026-11-30'),"
                "(:t, '2026-11-20', :wm, :p3, 100, 0, 100, '2027-08-27')"
            ),
            {"t": tenant, "wm": wh_main, "wd": wh_dmg, "p1": p1, "p2": p2, "p3": p3},
        )
        # 进货单（品牌 饮料A 本月累计 900,000 分）
        po_id = int(
            conn.execute(
                text(
                    "INSERT INTO std_purchase_orders "
                    "(tenant_id, doc_no, business_date, posted_at, supplier_name, batch_id) "
                    "VALUES (:t, 'PO-2026-01', '2026-11-05', '2026-11-05T10:00:00+08:00', "
                    "        '饮料A厂方', :b) RETURNING po_id"
                ),
                {"t": tenant, "b": batch_id},
            ).scalar_one()
        )
        conn.execute(
            text(
                "INSERT INTO std_purchase_order_lines "
                "(tenant_id, po_id, product_id, trade_unit, trade_qty, trade_unit_price_cents, "
                " base_unit, base_qty) VALUES "
                "(:t, :po, :p3, '箱', 225, 4000, '箱', 225)"
            ),
            {"t": tenant, "po": po_id, "p3": p3},
        )
        # 10 月基期 + 11 月当期销售单（含 1 行 L1 倒挂 + 1 行临期特价清库出库 + 快周转 90 天动销）
        so_oct = int(
            conn.execute(
                text(
                    "INSERT INTO std_sales_orders "
                    "(tenant_id, doc_no, business_date, posted_at, billing_customer_id, batch_id) "
                    "VALUES (:t, 'SO-OCT-01', '2026-10-15', '2026-10-15T10:00:00+08:00', "
                    "        :c, :b) RETURNING order_id"
                ),
                {"t": tenant, "c": cust_id, "b": batch_id},
            ).scalar_one()
        )
        conn.execute(
            text(
                "INSERT INTO std_sales_order_lines "
                "(tenant_id, order_id, product_id, trade_unit, trade_qty, trade_unit_price_cents, "
                " base_unit, base_qty, unit_cost_cents) VALUES "
                "(:t, :o, :p3, '箱', 500, 5000, '箱', 500, 4000)"
            ),
            {"t": tenant, "o": so_oct, "p3": p3},
        )
        so_nov = int(
            conn.execute(
                text(
                    "INSERT INTO std_sales_orders "
                    "(tenant_id, doc_no, business_date, posted_at, billing_customer_id, batch_id) "
                    "VALUES (:t, 'SO-NOV-01', '2026-11-15', '2026-11-15T10:00:00+08:00', "
                    "        :c, :b) RETURNING order_id"
                ),
                {"t": tenant, "c": cust_id, "b": batch_id},
            ).scalar_one()
        )
        conn.execute(
            text(
                "INSERT INTO std_sales_order_lines "
                "(tenant_id, order_id, product_id, trade_unit, trade_qty, trade_unit_price_cents, "
                " base_unit, base_qty, unit_cost_cents, batch_expiry_date) VALUES "
                "(:t, :o, :p3, '箱', 400, 5000, '箱', 400, 4000, NULL),"
                "(:t, :o, :p1, '箱', 10,  4600, '箱', 10,  5000, '2027-01-09')"
            ),
            {"t": tenant, "o": so_nov, "p3": p3, "p1": p1},
        )
        # 全域覆盖记录（2026-10-01 ~ 2026-11-30，使月度 L1 毛利瀑布进入可计算态）
        conn.execute(
            text(
                "INSERT INTO sync_batch_coverage "
                "(tenant_id, batch_id, domain, business_date, status) "
                "SELECT :t, :b, d.dom, gs::date, 'complete' "
                "FROM generate_series('2026-10-01'::date, '2026-11-30'::date, interval '1 day') gs "
                "CROSS JOIN (VALUES ('returns'), ('cost'), ('sales_lines')) AS d(dom)"
            ),
            {"t": tenant, "b": batch_id},
        )
        # 冻结快照 + FDE 工时（支持影子运行验收通过场景）
        conn.execute(
            text(
                "INSERT INTO metric_frozen_snapshots "
                "(tenant_id, metric_name, period, value_cents, cutoff_at) "
                "VALUES (:t, 'net_sales_cents', '2026-11', 2046000, '2026-11-20T08:00:00+08:00')"
            ),
            {"t": tenant},
        )
        conn.execute(
            text(
                "INSERT INTO fde_effort_logs (tenant_id, work_date, kind, minutes, note) VALUES "
                "(:t, '2026-11-02', 'onboarding', 25, '首轮探针与问卷'),"
                "(:t, '2026-11-03', 'onboarding', 28, '参数锁校验'),"
                "(:t, '2026-11-10', 'weekly_maintenance', 20, '周例行核查')"
            ),
            {"t": tenant},
        )
    return {"p1": p1, "p2": p2, "p3": p3, "cust_id": cust_id}


def test_v2_wo05_to_wo08_full_pg_rls_and_api_contract(
    admin_engine: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert admin_engine is not None
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "pw-v2-ext")
    tenant = f"t_wo58_{uuid.uuid4().hex[:8]}"
    empty_tenant = f"t_empty_{uuid.uuid4().hex[:8]}"
    ids = _seed_tenant_data(tenant)
    eng = app_engine()

    # -------------------------------- 1) 临期分级与清库测算 + RLS 权限 + A 级核验凭据
    assumptions = ClearanceDiscountAssumptions(
        signoff_owner="fin-mgr",
        evidence_ref="SIGN-2026-11",
        tier_recovery_rates={
            "ratio_breach": Decimal("0.70"),
            "tier_30d": Decimal("0.50"),
        },
    )
    with rls_session(tenant, "u-boss", "boss", engine=eng) as s:
        rep_boss = evaluate_expiry_clearance(
            s, tenant, as_of_date=_AS_OF, discount_assumptions=assumptions
        )
        assert len(rep_boss.sellable_near_expiry) == 2
        assert len(rep_boss.damaged_isolated_batches) == 1
        assert rep_boss.damaged_isolated_batches[0].warehouse_type == "damaged"
        by_sku = {b.sku: b for b in rep_boss.sellable_near_expiry}
        # p1: ratio_breach, 政策已核, 20*5000=100000 分, 70% 回收=70000 分
        assert by_sku["SKU-DRINK-01"].tier == "ratio_breach"
        assert by_sku["SKU-DRINK-01"].policy_compliance.policy_status == "policy_verified"
        assert by_sku["SKU-DRINK-01"].book_cost_cents == 100_000
        assert by_sku["SKU-DRINK-01"].estimated_recovery_cents == 70_000
        assert by_sku["SKU-DRINK-01"].estimated_writeoff_loss_cents == 30_000
        # p2: 缺保质期 -> tier_30d, 缺政策 -> 需确认品牌临期政策, 缺成本 -> 仅报数量
        assert by_sku["SKU-SNACK-02"].tier == "tier_30d"
        assert by_sku["SKU-SNACK-02"].policy_compliance.policy_status == "policy_unconfirmed"
        assert by_sku["SKU-SNACK-02"].book_cost_cents is None
        assert by_sku["SKU-SNACK-02"].recovery_estimation_locked is True

        # A 级单据核验凭据自动组装，且直接通过 actions.loop 白名单校验
        ev_a = build_expiry_clearance_grade_a_evidence(
            s, tenant, product_id=ids["p1"], since_date=date(2026, 11, 1), as_of_date=_AS_OF
        )
        assert ev_a is not None
        assert ev_a["doc_type"] == "sales_order"
        assert "SO-NOV-01" in ev_a["erp_doc_nos"]
        validated = validate_verification_evidence("A_direct_erp_doc", ev_a, as_of_date=_AS_OF)
        assert validated["confidence_tier"] == "level_a_erp_verified"

    # ops 可见批次与合规条款，但单位成本/货值/回收额必须全部 None（零成本泄露）
    with rls_session(tenant, "u-ops", "ops", engine=eng) as s:
        rep_ops = evaluate_expiry_clearance(
            s, tenant, as_of_date=_AS_OF, discount_assumptions=assumptions
        )
        assert len(rep_ops.sellable_near_expiry) == 2
        assert rep_ops.total_known_book_cost_cents is None
        assert rep_ops.total_estimated_recovery_cents is None
        for b in rep_ops.sellable_near_expiry:
            assert b.unit_cost_cents is None
            assert b.book_cost_cents is None
            assert b.estimated_recovery_cents is None

    # sales 访问临期清库必须抛 PermissionError
    with (
        rls_session(tenant, "u-sales", "sales", engine=eng) as s,
        pytest.raises(PermissionError),
    ):
        evaluate_expiry_clearance(s, tenant, as_of_date=_AS_OF)

    # -------------------------------- 2) Wave 2 品牌返利坎级三本账 & 三级倒挂
    proto = BrandRebateProtocol(
        brand="饮料A",
        period="2026-11",
        written_protocol_ref="PROTO-DRINK-2026",
        valid_from=date(2026, 11, 1),
        valid_to=date(2026, 11, 30),
        tier_mode="cliff_all_units",
        protocol_basis="erp_net_purchase",
        tiers=(
            RebateTierStep(500_000, Decimal("0.02")),
            RebateTierStep(1_000_000, Decimal("0.05")),
        ),
        max_local_sell_through_days=30,
    )
    with rls_session(tenant, "u-fin", "finance", engine=eng) as s:
        ranked = evaluate_brand_rebate_tiers_db(s, tenant, protocols=[proto], as_of_date=_AS_OF)
        assert len(ranked) == 1
        r0 = ranked[0]
        assert r0.achieved_cents == 900_000
        assert r0.gap_cents == 100_000
        assert r0.status == "actionable"
        assert r0.rebate_delta_cents == 32_000  # 100w*5% - 90w*2% = 5w - 1.8w = 3.2w
        # 临期品 SKU-DRINK-01 被自动剔除，仅快周转无临期品 SKU-DRINK-FAST 入选
        assert any(ex["sku"] == "SKU-DRINK-01" for ex in r0.excluded_skus)
        assert [c.sku for c in r0.eligible_candidates] == ["SKU-DRINK-FAST"]

        inv_rep = scan_three_level_inversions_db(
            s, tenant, period="2026-11", review_threshold=Decimal("0.05")
        )
        assert inv_rep.l1_inverted_count == 1
        assert inv_rep.l1_total_loss_cents == 4000  # (5000 - 4600) * 10
        assert inv_rep.items[0].breakeven_rebate_rate == Decimal("0.0800")
        assert inv_rep.items[0].exceeds_review_threshold is True

    with (
        rls_session(tenant, "u-ops", "ops", engine=eng) as s,
        pytest.raises(PermissionError),
    ):
        scan_three_level_inversions_db(s, tenant, period="2026-11")

    # -------------------------------- 3) What-If 历史只读沙盘：PG 内核只读锁 + 仅 boss/finance
    with rls_session(tenant, "u-boss", "boss", engine=eng) as s:
        sb_rep = run_historical_whatif_sandbox(
            s,
            tenant,
            period="2026-11",
            levers=WhatIfLevers(price_change_bps=-200, free_gift_ratio=Decimal("0.05")),
        )
        assert sb_rep.is_simulation is True
        assert sb_rep.simulation_banner == SANDBOX_MANDATORY_BANNER
        assert sb_rep.computable is True
        assert sb_rep.verifier_ok is True
        assert len(sb_rep.scenarios) == 3
        # PG 内核只读锁已生效：同事务尝试任何写入必须被 PostgreSQL 直接阻断！
        with pytest.raises(DBAPIError):
            s.execute(
                text(
                    "INSERT INTO telemetry_events (tenant_id, event_type) "
                    "VALUES (:t, 'should_fail_ro')"
                ),
                {"t": tenant},
            )

    for forbidden_role in ("admin", "ops", "scm", "sales"):
        with (
            rls_session(tenant, f"u-{forbidden_role}", forbidden_role, engine=eng) as s,
            pytest.raises(PermissionError),
        ):
            run_historical_whatif_sandbox(s, tenant, period="2026-11", levers=WhatIfLevers())

    # -------------------------------- 4) 影子运行验收 + 周报/月报节奏 + 语义注册表
    with rls_session(empty_tenant, "u-fin", "finance", engine=eng) as s:
        empty_acc = evaluate_shadow_run_acceptance_db(s, empty_tenant, period="2026-11")
        assert empty_acc.overall_status == "insufficient_data"

    # 给 tenant 补 1 条平衡凭证 + 1 条 A 级核验关闭行动 + 1 条带原因忽略行动 -> 验证前 4 门禁全绿
    # 使用 PG 上海时区当月作为影子验收周期，避免跨月运行（如 12 月 1 日）时 closed_at=now() 落到次月
    with owner_engine().begin() as conn:
        sh_today = conn.scalar(text("SELECT (now() AT TIME ZONE 'Asia/Shanghai')::date"))
        assert sh_today is not None
        sh_period = f"{sh_today.year:04d}-{sh_today.month:02d}"
        if sh_period != "2026-11":
            sh_batch_id = int(
                conn.execute(
                    text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t LIMIT 1"),
                    {"t": tenant},
                ).scalar_one()
            )
            so_sh = int(
                conn.execute(
                    text(
                        "INSERT INTO std_sales_orders "
                        "(tenant_id, doc_no, business_date, posted_at, "
                        " billing_customer_id, batch_id) "
                        "VALUES (:t, 'SO-SH-CLEAR', :bd, now(), :c, :b) RETURNING order_id"
                    ),
                    {
                        "t": tenant,
                        "bd": sh_today,
                        "c": ids["cust_id"],
                        "b": sh_batch_id,
                    },
                ).scalar_one()
            )
            conn.execute(
                text(
                    "INSERT INTO std_sales_order_lines "
                    "(tenant_id, order_id, product_id, trade_unit, trade_qty, "
                    " trade_unit_price_cents, base_unit, base_qty, "
                    " unit_cost_cents, batch_expiry_date) VALUES "
                    "(:t, :o, :p1, '箱', 10, 4600, '箱', 10, 5000, '2027-01-09')"
                ),
                {"t": tenant, "o": so_sh, "p1": ids["p1"]},
            )
        sh_start = date(sh_today.year, sh_today.month, 1)
        sh_last = date(
            sh_today.year, sh_today.month, calendar.monthrange(sh_today.year, sh_today.month)[1]
        )
        sh_end = sh_last + timedelta(days=1)
        sh_cutoff = f"{sh_last.isoformat()}T23:59:59+08:00"
        sh_cov_batch = int(
            conn.execute(
                text(
                    "INSERT INTO sync_batches"
                    " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                    " VALUES (:t, CAST(:cut AS timestamptz), 'lakala_synth', :h)"
                    " RETURNING batch_id"
                ),
                {"t": tenant, "cut": sh_cutoff, "h": f"cov-{sh_period}-{tenant}"},
            ).scalar_one()
        )
        conn.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status, reason)"
                " SELECT :t, :b, d, day::date, 'complete', 'shadow full month coverage'"
                " FROM (VALUES ('sales_lines'), ('returns')) AS domains(d)"
                " CROSS JOIN generate_series(CAST(:s AS date), CAST(:e AS date), '1 day') AS day"
            ),
            {"t": tenant, "b": sh_cov_batch, "s": sh_start.isoformat(), "e": sh_last.isoformat()},
        )
        conn.execute(
            text(
                "INSERT INTO fde_effort_logs (tenant_id, work_date, kind, minutes, note) "
                "VALUES (:t, :d1, 'onboarding', 25, '首轮探针与问卷'),"
                "(:t, :d2, 'onboarding', 28, '参数锁校验'),"
                "(:t, :d3, 'weekly_maintenance', 20, '周例行核查')"
            ),
            {
                "t": tenant,
                "d1": date(sh_today.year, sh_today.month, 1),
                "d2": date(sh_today.year, sh_today.month, 2),
                "d3": date(sh_today.year, sh_today.month, 3),
            },
        )
    sh_expected_ns = 46_000 if sh_period != "2026-11" else 2_046_000
    with Session(owner_engine()) as own_s, own_s.begin():
        freeze_period(
            own_s,
            tenant,
            "net_sales",
            sh_period,
            sh_start.isoformat(),
            sh_end.isoformat(),
            sh_cutoff,
            reported_net_sales_cents=sh_expected_ns,
        )
        freeze_period(
            own_s,
            tenant,
            "gross_profit_one",
            sh_period,
            sh_start.isoformat(),
            sh_end.isoformat(),
            sh_cutoff,
        )
    sh_close_as_of = sh_today if sh_period != "2026-11" else _AS_OF
    sh_close_since = sh_today if sh_period != "2026-11" else date(2026, 11, 1)
    sh_close_doc = "SO-SH-CLEAR" if sh_period != "2026-11" else "SO-NOV-01"

    with rls_session(tenant, "u-boss", "boss", engine=eng) as s:
        upsert_v2_fee_entry(
            s,
            tenant,
            sh_period,
            "饮料A厂方",
            "当月陈列补贴",
            confirmed_comp_cents=10_000,
            voucher_no="V-2026-1101",
            voucher_amount_cents=10_000,
            unique_offset_target="platform_or_promo_expense",
            lifecycle_state="reconciled",
        )
        sig_a = upsert_signal_event(
            s,
            tenant,
            dedup_key=f"sig-a-{tenant}",
            signal_code="S2",
            entity_type="product",
            entity_id="SKU-DRINK-01",
            severity="high",
            title="临期预警",
            detail="SKU-DRINK-01 临期清库",
            evidence_docs=[sh_close_doc],
        )
        act_a = create_action_from_signal(
            s,
            tenant,
            signal_id=sig_a.signal_id,
            card_id="SC-02",
            selected_option="opt_channel_markdown",
            owner_user_id="u-boss",
            due_date=sh_today,
            as_of_date=sh_close_as_of,
            unlocked_capability_bits={"inventory_expiry_ready"},
        )
        ev_a = build_expiry_clearance_grade_a_evidence(
            s,
            tenant,
            product_id=ids["p1"],
            since_date=sh_close_since,
            as_of_date=sh_close_as_of,
        )
        assert ev_a is not None
        verify_and_close_action(
            s,
            tenant,
            action_id=act_a.action_id,
            closed_by="u-boss",
            evidence=ev_a,
            as_of_date=sh_close_as_of,
        )
        sig_rej = upsert_signal_event(
            s,
            tenant,
            dedup_key=f"sig-r-{tenant}",
            signal_code="S3",
            entity_type="customer",
            entity_id=str(ids["cust_id"]),
            billing_customer_id=ids["cust_id"],
            severity="medium",
            title="沉默门店",
            detail="门店暂歇业",
            evidence_docs=["SO-OCT-01"],
        )
        act_r = create_action_from_signal(
            s,
            tenant,
            signal_id=sig_rej.signal_id,
            card_id="SC-03",
            selected_option="opt_store_display_check",
            owner_user_id="u-boss",
            due_date=sh_today,
            as_of_date=_AS_OF,
            unlocked_capability_bits={"net_sales_ready", "inventory_ready"},
        )
        transition_action_status(
            s,
            tenant,
            action_id=act_r.action_id,
            new_status="rejected",
            actor_user_id="u-boss",
            reason="客户本月装修歇业，暂不打扰回访",
            as_of_date=_AS_OF,
        )

    with rls_session(tenant, "u-boss", "boss", engine=eng) as s:
        acc_rep = evaluate_shadow_run_acceptance_db(s, tenant, period=sh_period)
        gate_map = {g.gate_id: g.status for g in acc_rep.gates}
        assert gate_map["gate_01_reconcile_and_voucher"] == "passed"
        assert gate_map["gate_02_grade_a_closeout"] == "passed"
        assert gate_map["gate_03_ignore_reason_rate"] == "passed"
        assert gate_map["gate_04_fde_effort"] == "passed"
        assert gate_map["gate_05_human_blind_ab"] == "insufficient_data"

        wk = build_v2_weekly_brief(s, tenant, _AS_OF)
        assert wk["kind"] == "v2_weekly_brief"
        assert wk["near_expiry_summary"]["sellable_batch_count"] == 2
        mo = build_v2_monthly_close_review(
            s, tenant, baseline_period="2026-10", current_period="2026-11"
        )
        assert mo["kind"] == "v2_monthly_close_review"
        assert mo["gross_margin_waterfall"]["computable"] is True

        # 语义注册表两条新模板 + 本地锁定
        assert "v2_expiry_clearance" in V2_LOCAL_ONLY_TEMPLATES
        assert "v2_whatif_sandbox" in V2_LOCAL_ONLY_TEMPLATES
        q_exp = run_query(s, "v2_expiry_clearance", {"as_of_date": _AS_OF.isoformat()})
        assert q_exp[0]["sellable_batch_count"] == 2
        q_sb = run_query(
            s,
            "v2_whatif_sandbox",
            {
                "period": "2026-11",
                "price_change_bps": -100,
                "free_gift_ratio": "0.02",
                "extra_promo_fee_cents": 0,
            },
        )
        assert q_sb[0]["is_simulation"] is True
        assert q_sb[0]["verifier_ok"] is True

    sched = create_scheduler(v2_weekly_brief=lambda: None, v2_monthly_review=lambda: None)
    job_ids = {j.id for j in sched.get_jobs()}
    assert V2_WEEKLY_BRIEF_JOB_ID in job_ids
    assert V2_MONTHLY_REVIEW_JOB_ID in job_ids

    # -------------------------------- 5) FastAPI `/v2` ECharts + 6 条新路由 + 角色/CSRF 门禁
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    boss_client = TestClient(
        create_app(config_dir=cfg_dir, local_identity=(tenant, "u-boss", "boss"))
    )
    admin_client = TestClient(
        create_app(config_dir=cfg_dir, local_identity=(tenant, "u-admin", "admin"))
    )
    ops_client = TestClient(create_app(config_dir=cfg_dir, local_identity=(tenant, "u-ops", "ops")))
    sales_client = TestClient(
        create_app(config_dir=cfg_dir, local_identity=(tenant, "u-sales", "sales"))
    )
    hdr_b = _basic_auth("u-boss", "pw-v2-ext")
    hdr_b_csrf = {**hdr_b, "X-SMB-CSRF": "1"}
    hdr_a_csrf = {**_basic_auth("u-admin", "pw-v2-ext"), "X-SMB-CSRF": "1"}
    hdr_o = _basic_auth("u-ops", "pw-v2-ext")
    hdr_s = _basic_auth("u-sales", "pw-v2-ext")

    page = boss_client.get("/v2", headers=hdr_b)
    assert page.status_code == 200
    assert "/static/cockpit/echarts.min.js" in page.text
    assert "/static/v2/v2_app.js" in page.text
    assert SANDBOX_MANDATORY_BANNER in page.text
    v2_js = boss_client.get("/static/v2/v2_app.js")
    assert v2_js.status_code == 200
    assert 'nav.addEventListener("click"' in v2_js.text
    assert '"data-act": "verify-close"' in v2_js.text

    # /api/v2/health/expiry-clearance
    r_ec_b = boss_client.get(
        "/api/v2/health/expiry-clearance", params={"as_of_date": "2026-11-20"}, headers=hdr_b
    )
    assert r_ec_b.status_code == 200
    assert r_ec_b.json()["total_sellable_batches"] == 2
    r_ec_o = ops_client.get(
        "/api/v2/health/expiry-clearance", params={"as_of_date": "2026-11-20"}, headers=hdr_o
    )
    assert r_ec_o.status_code == 200
    assert "total_known_book_cost_cents" not in r_ec_o.json()
    assert r_ec_o.json().get("total_known_book_cost_cents") is None
    assert (
        sales_client.get(
            "/api/v2/health/expiry-clearance", params={"as_of_date": "2026-11-20"}, headers=hdr_s
        ).status_code
        == 403
    )

    # /api/v2/finance/inversion-wave2（含 NaN 拒绝 422 校验）
    r_inv = boss_client.get(
        "/api/v2/finance/inversion-wave2", params={"period": "2026-11"}, headers=hdr_b
    )
    assert r_inv.status_code == 200
    assert r_inv.json()["l1_inverted_count"] == 1
    assert (
        boss_client.get(
            "/api/v2/finance/inversion-wave2",
            params={"period": "2026-11", "review_threshold": "NaN"},
            headers=hdr_b,
        ).status_code
        == 422
    )
    assert (
        ops_client.get(
            "/api/v2/finance/inversion-wave2", params={"period": "2026-11"}, headers=hdr_o
        ).status_code
        == 403
    )

    # /api/v2/finance/rebate-tiers/evaluate
    rt_body: dict[str, Any] = {
        "as_of_date": "2026-11-20",
        "protocols": [
            {
                "brand": "饮料A",
                "period": "2026-11",
                "written_protocol_ref": "PROTO-DRINK-2026",
                "valid_from": "2026-11-01",
                "valid_to": "2026-11-30",
                "tier_mode": "cliff_all_units",
                "protocol_basis": "erp_net_purchase",
                "tiers": [
                    {"threshold_cents": 500_000, "rate": "0.02"},
                    {"threshold_cents": 1_000_000, "rate": "0.05"},
                ],
                "max_local_sell_through_days": 30,
            }
        ],
    }
    assert (
        boss_client.post(
            "/api/v2/finance/rebate-tiers/evaluate", json=rt_body, headers=hdr_b
        ).status_code
        == 403
    )
    r_rt = boss_client.post(
        "/api/v2/finance/rebate-tiers/evaluate", json=rt_body, headers=hdr_b_csrf
    )
    assert r_rt.status_code == 200
    assert r_rt.json()["ranked_results"][0]["status"] == "actionable"

    # /api/v2/sandbox/whatif（仅 boss/finance；连 admin 也 403！）
    sb_body = {"period": "2026-11", "price_change_bps": -200, "free_gift_ratio": "0.05"}
    r_sb_ok = boss_client.post("/api/v2/sandbox/whatif", json=sb_body, headers=hdr_b_csrf)
    assert r_sb_ok.status_code == 200
    assert r_sb_ok.json()["is_simulation"] is True
    assert r_sb_ok.json()["verifier_ok"] is True
    assert (
        admin_client.post("/api/v2/sandbox/whatif", json=sb_body, headers=hdr_a_csrf).status_code
        == 403
    )

    # /api/v2/shadow-acceptance
    r_sh = boss_client.get("/api/v2/shadow-acceptance", params={"period": "2026-11"}, headers=hdr_b)
    assert r_sh.status_code == 200
    assert len(r_sh.json()["gates"]) == 5

    # /api/v2/config/lint-preview（缺已登记凭据触发 lint_08；补齐凭据与签认人后编译预演通过）
    r_lp_unreg = boss_client.post(
        "/api/v2/config/lint-preview",
        json={
            "candidates": [
                {
                    "key": "security.deployment_mode",
                    "value": "pure_on_premise_template_only",
                    "layer": "L1_security_and_safety_floor",
                    "source": "q1",
                    "signoff_owner": "boss",
                    "evidence_ref": "E1",
                }
            ]
        },
        headers=hdr_b_csrf,
    )
    assert r_lp_unreg.status_code == 200
    assert r_lp_unreg.json()["valid"] is False
    assert r_lp_unreg.json()["violations"][0]["rule_id"] == "lint_08_never_guess_populated"

    r_lp_ok = boss_client.post(
        "/api/v2/config/lint-preview",
        json={
            "candidates": [
                {
                    "key": "security.deployment_mode",
                    "value": "pure_on_premise_template_only",
                    "layer": "L1_security_and_safety_floor",
                    "source": "q1",
                    "signoff_owner": "boss",
                    "evidence_ref": "E1",
                }
            ],
            "available_evidence_refs": ["E1"],
            "allowed_signoff_owners": ["boss"],
        },
        headers=hdr_b_csrf,
    )
    assert r_lp_ok.status_code == 200
    assert r_lp_ok.json()["valid"] is True
    r_lp_bad = boss_client.post(
        "/api/v2/config/lint-preview",
        json={
            "candidates": [
                {
                    "key": "unregistered.fake_key",
                    "value": 123,
                    "layer": "L2_customer_finance_signoff",
                }
            ]
        },
        headers=hdr_b_csrf,
    )
    assert r_lp_bad.status_code == 200
    assert r_lp_bad.json()["valid"] is False
    assert r_lp_bad.json()["violations"][0]["rule_id"] == "lint_01_unregistered_key"

    # -------------------------------- 6) CLI 新子命令 smoke 验证
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "smb",
            "--config-dir",
            str(cfg_dir),
            "v2",
            "expiry-clearance",
            "--tenant",
            tenant,
            "--as-of",
            "2026-11-20",
            "--json",
        ],
    )
    assert cli_main() == 0

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "smb",
            "--config-dir",
            str(cfg_dir),
            "v2",
            "whatif-sandbox",
            "--tenant",
            tenant,
            "--period",
            "2026-11",
            "--price-bps",
            "-200",
            "--json",
        ],
    )
    assert cli_main() == 0


def test_v2_audit_regressions_pg_isolation_and_gates(admin_engine: Any) -> None:
    """真实 PG 回归测试：覆盖 Codex GPT-6 & Claude 审计发现的核心财务与门禁边界。"""
    assert admin_engine is not None
    tenant = f"t_reg_{uuid.uuid4().hex[:8]}"
    eng = app_engine()
    with owner_engine().begin() as conn:
        batch_id = int(
            conn.execute(
                text(
                    "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, "
                    "batch_hash) VALUES (:t, '2026-11-20T08:00:00+08:00', 'reg', :h) "
                    "RETURNING batch_id"
                ),
                {"t": tenant, "h": f"h-{tenant}"},
            ).scalar_one()
        )
        cust_id = int(
            conn.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role) "
                    "VALUES (:t, '回归测试门店', 'terminal') RETURNING customer_id"
                ),
                {"t": tenant},
            ).scalar_one()
        )
        p1 = int(
            conn.execute(
                text(
                    "INSERT INTO std_products "
                    "(tenant_id, sku, name, base_category, unit_cost_cents, attr_tags) "
                    "VALUES (:t, 'SKU-REG-1', '回归品1', '饮料', 8000, ARRAY['brand:品牌R']) "
                    "RETURNING product_id"
                ),
                {"t": tenant},
            ).scalar_one()
        )
        # 1) 正常已确认正向单（10箱 * 100元, 成本 80元）
        so_ok = int(
            conn.execute(
                text(
                    "INSERT INTO std_sales_orders "
                    "(tenant_id, doc_no, business_date, posted_at, "
                    " billing_customer_id, order_status, batch_id) "
                    "VALUES (:t, 'SO-OK', '2026-11-10', '2026-11-10T10:00:00+08:00', "
                    "        :c, 'confirmed', :b) RETURNING order_id"
                ),
                {"t": tenant, "c": cust_id, "b": batch_id},
            ).scalar_one()
        )
        # 2) 已被红冲的倒挂原单 + 红冲单（必须被倒挂扫描与沙盘彻底剔除！）
        so_rev_orig = int(
            conn.execute(
                text(
                    "INSERT INTO std_sales_orders "
                    "(tenant_id, doc_no, business_date, posted_at, "
                    " billing_customer_id, order_status, is_reversal, batch_id) "
                    "VALUES (:t, 'SO-REV-ORIG', '2026-11-11', '2026-11-11T10:00:00+08:00', "
                    "        :c, 'confirmed', FALSE, :b) RETURNING order_id"
                ),
                {"t": tenant, "c": cust_id, "b": batch_id},
            ).scalar_one()
        )
        conn.execute(
            text(
                "INSERT INTO std_sales_orders "
                "(tenant_id, doc_no, business_date, posted_at, "
                " billing_customer_id, order_status, is_reversal, original_doc_id, batch_id) "
                "VALUES (:t, 'SO-REV-RED', '2026-11-11', '2026-11-11T11:00:00+08:00', "
                "        :c, 'confirmed', TRUE, :orig, :b)"
            ),
            {"t": tenant, "c": cust_id, "orig": so_rev_orig, "b": batch_id},
        )
        # 3) 待确认状态倒挂单（pending_confirmation，未确认，必须被彻底剔除！）
        so_draft = int(
            conn.execute(
                text(
                    "INSERT INTO std_sales_orders "
                    "(tenant_id, doc_no, business_date, posted_at, "
                    " billing_customer_id, order_status, batch_id) "
                    "VALUES (:t, 'SO-PENDING', '2026-11-12', '2026-11-12T10:00:00+08:00', "
                    "        :c, 'pending_confirmation', :b) RETURNING order_id"
                ),
                {"t": tenant, "c": cust_id, "b": batch_id},
            ).scalar_one()
        )
        conn.execute(
            text(
                "INSERT INTO std_sales_order_lines "
                "(tenant_id, order_id, product_id, trade_unit, trade_qty, "
                " trade_unit_price_cents, base_unit, base_qty, unit_cost_cents, is_free_gift) "
                "VALUES "
                "(:t, :o_ok, :p1, '箱', 10, 10000, '箱', 10, 8000, FALSE),"
                "(:t, :o_rev, :p1, '箱', 50, 5000, '箱', 50, 8000, FALSE),"
                "(:t, :o_dr, :p1, '箱', 50, 5000, '箱', 50, 8000, FALSE)"
            ),
            {"t": tenant, "o_ok": so_ok, "o_rev": so_rev_orig, "o_dr": so_draft, "p1": p1},
        )
        # 历史 10 月冻结快照与凭证 + 仅有 onboarding 无 weekly_maintenance
        conn.execute(
            text(
                "INSERT INTO metric_frozen_snapshots "
                "(tenant_id, metric_name, period, value_cents, cutoff_at) "
                "VALUES (:t, 'net_sales_cents', '2026-10', 100000, '2026-10-31T23:00:00+08:00')"
            ),
            {"t": tenant},
        )
        conn.execute(
            text(
                "INSERT INTO fde_effort_logs (tenant_id, work_date, kind, minutes, note) "
                "VALUES (:t, '2026-11-02', 'onboarding', 30, '仅初始化无维护')"
            ),
            {"t": tenant},
        )

    # 回归 A：已红冲单与草稿单被倒挂扫描与沙盘彻底剔除
    with rls_session(tenant, "u-fin", "finance", engine=eng) as s:
        inv = scan_three_level_inversions_db(s, tenant, period="2026-11")
        assert inv.scanned_line_count == 1
        assert inv.l1_inverted_count == 0
        sb = run_historical_whatif_sandbox(s, tenant, period="2026-11", levers=WhatIfLevers())
        assert sb.computable is True
        assert sb.baseline_sales_cents == 100_000
        assert sb.baseline_cost_cents == 80_000

        # 回归 B：2026-11 无当期冻结快照（仅 2026-10 有）-> Gate 1 必为 insufficient_data
        # 仅有 onboarding 缺 weekly_maintenance -> Gate 4 必为 insufficient_data
        acc = evaluate_shadow_run_acceptance_db(s, tenant, period="2026-11")
        gm = {g.gate_id: g.status for g in acc.gates}
        assert gm["gate_01_reconcile_and_voucher"] == "insufficient_data"
        assert gm["gate_04_fde_effort"] == "insufficient_data"

    # 回归 C：加入一条缺成本赠品行 -> 沙盘必须 Fail-Closed 锁定（绝不低估赠品成本虚高毛利）
    # 同时加入 1 条未关闭的 A 级行动 -> Gate 2 分母纳入积压必判 failed (0/1 < 80%)
    with owner_engine().begin() as conn:
        p_nocost = int(
            conn.execute(
                text(
                    "INSERT INTO std_products"
                    " (tenant_id, sku, name, base_category, unit_cost_cents)"
                    " VALUES (:t, 'SKU-REG-NOCOST', '无成本赠品', '饮料', NULL)"
                    " RETURNING product_id"
                ),
                {"t": tenant},
            ).scalar_one()
        )
        conn.execute(
            text(
                "INSERT INTO std_sales_order_lines "
                "(tenant_id, order_id, product_id, trade_unit, trade_qty, "
                " trade_unit_price_cents, base_unit, base_qty, unit_cost_cents, is_free_gift) "
                "VALUES (:t, :o_ok, :p_nc, '箱', 5, 0, '箱', 5, NULL, TRUE)"
            ),
            {"t": tenant, "o_ok": so_ok, "p_nc": p_nocost},
        )
    with rls_session(tenant, "u-boss", "boss", engine=eng) as s:
        sb_locked = run_historical_whatif_sandbox(
            s, tenant, period="2026-11", levers=WhatIfLevers()
        )
        assert sb_locked.computable is False
        assert sb_locked.status == "locked_missing_cost"
        assert sb_locked.verifier_ok is True

    # 另开事务写入 1 条未关闭 A 级行动（沙盘事务已被内核锁死为只读，无法写回）
    with rls_session(tenant, "u-boss", "boss", engine=eng) as s:
        sig_open = upsert_signal_event(
            s,
            tenant,
            dedup_key=f"sig-open-{tenant}",
            signal_code="S2",
            entity_type="product",
            entity_id="SKU-REG-1",
            severity="high",
            title="未关闭积压",
            detail="测试积压纳入分母",
            evidence_docs=["SO-OK"],
        )
        create_action_from_signal(
            s,
            tenant,
            signal_id=sig_open.signal_id,
            card_id="SC-02",
            selected_option="opt_channel_markdown",
            owner_user_id="u-boss",
            due_date=date(2026, 11, 25),
            as_of_date=_AS_OF,
            unlocked_capability_bits={"inventory_expiry_ready"},
        )
        acc2 = evaluate_shadow_run_acceptance_db(s, tenant, period="2026-11")
        gm2 = {g.gate_id: g.status for g in acc2.gates}
        assert gm2["gate_02_grade_a_closeout"] == "failed"


def test_v2_round2_audit_regressions_pg(admin_engine: Any) -> None:
    """Round-2 真实 PG 回归：多单位成本、草稿 PO 排除、负仓与退货重算差异。"""
    assert admin_engine is not None
    tenant = f"t_r2_{uuid.uuid4().hex[:8]}"
    eng = app_engine()
    with owner_engine().begin() as conn:
        batch_id = int(
            conn.execute(
                text(
                    "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, "
                    "batch_hash) VALUES (:t, '2026-11-30T23:00:00+08:00', 'r2', :h) "
                    "RETURNING batch_id"
                ),
                {"t": tenant, "h": f"h-{tenant}"},
            ).scalar_one()
        )
        cust_id = int(
            conn.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role) "
                    "VALUES (:t, '多单位测试门店', 'terminal') RETURNING customer_id"
                ),
                {"t": tenant},
            ).scalar_one()
        )
        wh1 = int(
            conn.execute(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable) "
                    "VALUES (:t, '仓1', 'main', TRUE) RETURNING warehouse_id"
                ),
                {"t": tenant},
            ).scalar_one()
        )
        wh2 = int(
            conn.execute(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable) "
                    "VALUES (:t, '仓2', 'main', TRUE) RETURNING warehouse_id"
                ),
                {"t": tenant},
            ).scalar_one()
        )
        p_mix = int(
            conn.execute(
                text(
                    "INSERT INTO std_products "
                    "(tenant_id, sku, name, base_category, unit_cost_cents, attr_tags) "
                    "VALUES (:t, 'SKU-MIX', '24瓶整箱装', '饮料', 1000, ARRAY['brand:品牌M']) "
                    "RETURNING product_id"
                ),
                {"t": tenant},
            ).scalar_one()
        )
        # 1) 多单位倒挂：2箱×10000分=20000分收入；24瓶×1000分=24000分成本 -> 实亏 4000 分
        so_mix = int(
            conn.execute(
                text(
                    "INSERT INTO std_sales_orders "
                    "(tenant_id, doc_no, business_date, posted_at, billing_customer_id, "
                    " order_status, batch_id) "
                    "VALUES (:t, 'SO-MIX-1', '2026-11-15', '2026-11-15T10:00:00+08:00', "
                    "        :c, 'confirmed', :b) RETURNING order_id"
                ),
                {"t": tenant, "c": cust_id, "b": batch_id},
            ).scalar_one()
        )
        conn.execute(
            text(
                "INSERT INTO std_sales_order_lines "
                "(tenant_id, order_id, product_id, trade_unit, trade_qty, "
                " trade_unit_price_cents, base_unit, base_qty, unit_cost_cents) "
                "VALUES (:t, :o, :p, '箱', 2, 10000, '瓶', 24, 1000)"
            ),
            {"t": tenant, "o": so_mix, "p": p_mix},
        )
        # 2) 草稿 PO + 已确认 PO + 两仓正负相抵（-1000 / +1000）
        po_conf = int(
            conn.execute(
                text(
                    "INSERT INTO std_purchase_orders "
                    "(tenant_id, doc_no, business_date, posted_at, supplier_name, "
                    " po_status, batch_id) "
                    "VALUES (:t, 'PO-CONF', '2026-11-10', '2026-11-10T10:00:00+08:00', "
                    "        '厂M', 'confirmed', :b) RETURNING po_id"
                ),
                {"t": tenant, "b": batch_id},
            ).scalar_one()
        )
        po_draft = int(
            conn.execute(
                text(
                    "INSERT INTO std_purchase_orders "
                    "(tenant_id, doc_no, business_date, posted_at, supplier_name, "
                    " po_status, batch_id) "
                    "VALUES (:t, 'PO-DRAFT', '2026-11-11', '2026-11-11T10:00:00+08:00', "
                    "        '厂M', 'draft', :b) RETURNING po_id"
                ),
                {"t": tenant, "b": batch_id},
            ).scalar_one()
        )
        conn.execute(
            text(
                "INSERT INTO std_purchase_order_lines "
                "(tenant_id, po_id, product_id, trade_unit, trade_qty, trade_unit_price_cents, "
                " base_unit, base_qty) VALUES "
                "(:t, :pc, :p, '瓶', 90, 1000, '瓶', 90),"
                "(:t, :pd, :p, '瓶', 50, 1000, '瓶', 50)"
            ),
            {"t": tenant, "pc": po_conf, "pd": po_draft, "p": p_mix},
        )
        conn.execute(
            text(
                "INSERT INTO std_inventory_snapshots "
                "(tenant_id, snapshot_date, warehouse_id, product_id, on_hand, "
                " allocated, available, expiry_date) VALUES "
                "(:t, '2026-11-20', :w1, :p, -1000, 0, 0, '2027-08-01'),"
                "(:t, '2026-11-20', :w2, :p,  1000, 0, 1000, '2027-08-01')"
            ),
            {"t": tenant, "w1": wh1, "w2": wh2, "p": p_mix},
        )
        # 3) Gate 1：仅含 changed_doc_refs（退货重算差异，changed_doc_ids 为空）应判已解释！
        conn.execute(
            text(
                "UPDATE sync_batches SET data_cutoff_at = '2026-11-30T23:59:59+08:00'"
                " WHERE tenant_id = :t AND batch_id = :b"
            ),
            {"t": tenant, "b": batch_id},
        )
        conn.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status, reason)"
                " SELECT :t, :b, d, day::date, 'complete', 'r2 full Nov coverage'"
                " FROM (VALUES ('sales_lines'), ('returns')) AS domains(d)"
                " CROSS JOIN generate_series(DATE '2026-11-01', DATE '2026-11-30', '1 day') AS day"
            ),
            {"t": tenant, "b": batch_id},
        )
        conn.execute(
            text(
                "INSERT INTO metric_recalc_diffs "
                "(tenant_id, metric_name, period, old_value_cents, new_value_cents, "
                " changed_doc_ids, changed_doc_refs) "
                "VALUES (:t, 'net_sales', '2026-11', 20000, 19000, '{}', ARRAY['RET-1'])"
            ),
            {"t": tenant},
        )
    with Session(owner_engine()) as own_s, own_s.begin():
        freeze_period(
            own_s,
            tenant,
            "net_sales",
            "2026-11",
            "2026-11-01",
            "2026-12-01",
            "2026-11-30T23:59:59+08:00",
            reported_net_sales_cents=20_000,
        )
        freeze_period(
            own_s,
            tenant,
            "gross_profit_one",
            "2026-11",
            "2026-11-01",
            "2026-12-01",
            "2026-11-30T23:59:59+08:00",
        )

    with rls_session(tenant, "u-fin", "finance", engine=eng) as s:
        # 多单位倒挂与沙盘验证：真实 4000 分亏损，绝不反转为 18000 分盈利！
        inv = scan_three_level_inversions_db(s, tenant, period="2026-11")
        assert inv.l1_inverted_count == 1
        assert inv.l1_total_loss_cents == 4000
        sb = run_historical_whatif_sandbox(s, tenant, period="2026-11", levers=WhatIfLevers())
        assert sb.computable is True
        assert sb.baseline_sales_cents == 20_000
        assert sb.baseline_cost_cents == 24_000
        assert sb.baseline_gross_margin_cents == -4_000

        # 草稿 PO 不计入达成（只计 90000），负仓 SKU-MIX 被剔除
        proto = BrandRebateProtocol(
            brand="品牌M",
            period="2026-11",
            written_protocol_ref="PM-1",
            valid_from=date(2026, 11, 1),
            valid_to=date(2026, 11, 30),
            protocol_basis="erp_net_purchase",
            tiers=(RebateTierStep(100_000, Decimal("0.05")),),
        )
        rb = evaluate_brand_rebate_tiers_db(s, tenant, protocols=[proto], as_of_date=_AS_OF)[0]
        assert rb.achieved_cents == 90_000
        assert rb.status == "blocked_anti_stuffing_cap"
        assert any(x["sku"] == "SKU-MIX" for x in rb.excluded_skus)

        # Gate 1：退货差异已由 changed_doc_refs 解释，但本期无凭证 -> insufficient_data
        acc = evaluate_shadow_run_acceptance_db(s, tenant, period="2026-11")
        g1 = next(g for g in acc.gates if g.gate_id == "gate_01_reconcile_and_voucher")
        assert g1.status == "insufficient_data"

    # 补 1 张 2026-11 平衡凭证 -> Gate 1 转 passed！
    with rls_session(tenant, "u-boss", "boss", engine=eng) as s:
        upsert_v2_fee_entry(
            s,
            tenant,
            "2026-11",
            "厂M",
            "11月返利凭证",
            confirmed_comp_cents=5000,
            voucher_no="V-R2-01",
            voucher_amount_cents=5000,
            unique_offset_target="platform_or_promo_expense",
            lifecycle_state="reconciled",
        )
        acc_ok = evaluate_shadow_run_acceptance_db(s, tenant, period="2026-11")
        g1_ok = next(g for g in acc_ok.gates if g.gate_id == "gate_01_reconcile_and_voucher")
        assert g1_ok.status == "passed"

    # 回归：插入 1 条无明细的已确认头级退货单（5000 分）-> 沙盘必须 Fail-Closed 锁定！
    with owner_engine().begin() as conn:
        conn.execute(
            text(
                "INSERT INTO std_returns "
                "(tenant_id, doc_no, business_date, posted_at, customer_id, "
                " header_return_amount_cents, return_status, batch_id) "
                "VALUES (:t, 'RET-HDR-ONLY', '2026-11-18', '2026-11-18T10:00:00+08:00', "
                "        :c, 5000, 'confirmed', :b)"
            ),
            {"t": tenant, "c": cust_id, "b": batch_id},
        )
    with rls_session(tenant, "u-fin", "finance", engine=eng) as s:
        sb_hdr_locked = run_historical_whatif_sandbox(
            s, tenant, period="2026-11", levers=WhatIfLevers()
        )
        assert sb_hdr_locked.computable is False
        assert sb_hdr_locked.status == "locked_missing_cost"
        assert sb_hdr_locked.verifier_ok is True
