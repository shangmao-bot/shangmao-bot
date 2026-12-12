"""TP-WO-02 单元测试：窗口分类、品牌解析、共用瀑布逐行判定、厂投 8 步优先级与私有扫雷。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from shangmao.semantic.gross_margin_waterfall import evaluate_line_revenue_and_cost
from shangmao.targets.calc import (
    FeeLedgerRowInput,
    compute_margin_gap_and_surplus,
    compute_pace_metrics,
    compute_rate_bps,
    compute_rebate_pool_and_break_even,
    resolve_brand_identity,
)
from shangmao.targets.models import classify_target_period
from shangmao.targets.security import (
    TargetPayloadLeakError,
    enforce_target_payload_safe,
    scan_target_payload_leaks,
)

pytestmark = pytest.mark.unit


# ── 1. 期间与四类互斥窗口判定 ───────────────────────────────────────────────


def test_classify_period_full_finished_month() -> None:
    spec = classify_target_period(
        period_start="2026-09-01",
        period_end="2026-10-01",
        as_of_date="2026-09-30",
        today_sh=date(2026, 10, 15),
    )
    assert spec.window_type == "full_month"
    assert spec.anchor_period == "2026-09"
    assert spec.remaining_days == 0


def test_classify_period_unfinished_current_month_is_partial_with_remaining() -> None:
    """当月默认给全月区间 [10-01, 11-01) 但今天是 10-15 -> partial_month 且 remaining > 0。"""
    spec = classify_target_period(
        period_start="2026-10-01",
        period_end="2026-11-01",
        as_of_date="2026-10-31",
        today_sh=date(2026, 10, 15),
    )
    assert spec.window_type == "partial_month"
    assert spec.anchor_period == "2026-10"
    # 10-16..10-31 共 16 天
    assert spec.remaining_days == 16


def test_classify_period_window_mode_uses_min_as_of_and_today() -> None:
    """未结束当月选 3d/7d 时以 min(as_of_date, today_shanghai) 为锚，绝不落到未来空数据。"""
    spec_3d = classify_target_period(
        period_start="2026-10-01",
        period_end="2026-11-01",
        as_of_date="2026-10-31",
        window_mode="3d",
        today_sh=date(2026, 10, 15),
    )
    assert spec_3d.window_type == "short_window"
    assert spec_3d.period_start == "2026-10-13"
    assert spec_3d.period_end == "2026-10-16"
    assert spec_3d.as_of_date == "2026-10-15"
    assert spec_3d.remaining_days == 0

    spec_1d = classify_target_period(
        period_start="2026-10-01",
        period_end="2026-11-01",
        as_of_date="2026-10-31",
        window_mode="1d",
        today_sh=date(2026, 10, 15),
    )
    assert spec_1d.window_type == "short_window"
    assert spec_1d.period_start == "2026-10-15"
    assert spec_1d.period_end == "2026-10-16"

    spec_7d_hist = classify_target_period(
        period_start="2026-09-01",
        period_end="2026-10-01",
        as_of_date="2026-09-30",
        window_mode="7d",
        today_sh=date(2026, 10, 15),
    )
    assert spec_7d_hist.window_type == "partial_month"
    assert spec_7d_hist.anchor_period == "2026-09"
    assert spec_7d_hist.period_start == "2026-09-24"
    assert spec_7d_hist.period_end == "2026-10-01"
    assert spec_7d_hist.remaining_days == 0

    spec_mtd = classify_target_period(
        period_start="2026-10-01",
        period_end="2026-11-01",
        as_of_date="2026-10-31",
        window_mode="mtd",
        today_sh=date(2026, 10, 15),
    )
    assert spec_mtd.window_type == "partial_month"
    assert spec_mtd.period_start == "2026-10-01"
    assert spec_mtd.period_end == "2026-10-16"
    assert spec_mtd.remaining_days == 16


def test_classify_period_cross_month() -> None:
    spec = classify_target_period(
        period_start="2026-09-15",
        period_end="2026-10-15",
        as_of_date="2026-10-14",
        today_sh=date(2026, 10, 20),
    )
    assert spec.window_type == "cross_month"
    assert spec.remaining_days == 0


# ── 2. 品牌键确定性解析链 ─────────────────────────────────────────────────────


def test_resolve_brand_identity_precedence() -> None:
    assert resolve_brand_identity(
        ontology_node_code="ksf_drink",
        ontology_node_name="康师傅饮品",
        attr_tags=["brand:其他"],
        base_category="饮料",
    ) == ("ont:ksf_drink", "康师傅饮品", "ontology")

    assert resolve_brand_identity(
        ontology_node_code=None,
        ontology_node_name=None,
        attr_tags=["promo:hot", "品牌:好丽友"],
        base_category="休闲食品",
    ) == ("tag:好丽友", "好丽友", "product_tag")

    assert resolve_brand_identity(
        ontology_node_code=None,
        ontology_node_name=None,
        attr_tags=["channel:ka"],
        base_category="乳品",
    ) == ("cat:乳品", "乳品", "category_fallback")


# ── 3. 共用瀑布逐行 4 分支判定 ───────────────────────────────────────────────


def test_evaluate_line_revenue_and_cost_four_branches() -> None:
    # 分支 1：line_cost > 0 优先
    ev1 = evaluate_line_revenue_and_cost(
        trade_qty=10,
        base_qty=10,
        trade_unit_price_cents=500,
        is_free_gift=False,
        line_cost_cents=350,
        prod_cost_cents=400,
    )
    assert ev1.status == "valid"
    assert ev1.line_sales == Decimal("5000")
    assert ev1.line_cost == Decimal("3500")

    # 分支 2：prod_cost > 0 兜底
    ev2 = evaluate_line_revenue_and_cost(
        trade_qty=10,
        base_qty=10,
        trade_unit_price_cents=500,
        is_free_gift=False,
        line_cost_cents=0,
        prod_cost_cents=400,
    )
    assert ev2.status == "valid"
    assert ev2.line_cost == Decimal("4000")

    # 分支 3：base_qty == 0 纯金额折让行 -> 0 成本合法
    ev3 = evaluate_line_revenue_and_cost(
        trade_qty=1,
        base_qty=0,
        trade_unit_price_cents=500,
        is_free_gift=False,
        line_cost_cents=None,
        prod_cost_cents=None,
    )
    assert ev3.status == "valid"
    assert ev3.line_cost == Decimal("0")

    # 分支 4：显式 line_cost == 0 且 price == 0 -> 0 成本合法试用品/包材
    ev4 = evaluate_line_revenue_and_cost(
        trade_qty=2,
        base_qty=2,
        trade_unit_price_cents=0,
        is_free_gift=True,
        line_cost_cents=0,
        prod_cost_cents=None,
    )
    assert ev4.status == "valid"
    assert ev4.line_cost == Decimal("0")
    assert ev4.is_gift is True

    # 正价 0 成本占位 -> missing_cost (is_zero_price_missing=False -> partial)
    ev_ph = evaluate_line_revenue_and_cost(
        trade_qty=5,
        base_qty=5,
        trade_unit_price_cents=1000,
        is_free_gift=False,
        line_cost_cents=0,
        prod_cost_cents=0,
    )
    assert ev_ph.status == "missing_cost"
    assert ev_ph.is_zero_price_missing is False
    assert ev_ph.excluded_abs_sales == Decimal("5000")

    # 赠品/0 价缺成本 -> missing_cost (is_zero_price_missing=True -> 锁定该品牌)
    ev_gift_miss = evaluate_line_revenue_and_cost(
        trade_qty=2,
        base_qty=2,
        trade_unit_price_cents=0,
        is_free_gift=True,
        line_cost_cents=None,
        prod_cost_cents=None,
    )
    assert ev_gift_miss.status == "missing_cost"
    assert ev_gift_miss.is_zero_price_missing is True

    # 负成本 -> invalid
    ev_neg = evaluate_line_revenue_and_cost(
        trade_qty=1,
        base_qty=1,
        trade_unit_price_cents=100,
        is_free_gift=False,
        line_cost_cents=-50,
        prod_cost_cents=None,
    )
    assert ev_neg.status == "invalid"


# ── 4. 厂投防双计（含 purchase_cost 带垫付）与 8 步兑现底线优先级 ─────────────


def test_rebate_purchase_cost_preserves_advance_and_triggers_overhang_over_surplus() -> None:
    """核心红队用例：
    1) purchase_cost 排除行上的 advanced_cents 不丢弃且独立披露；
    2) 前台达标（margin_gap == 0, front_surplus == 20_000）但 advance_overhang == 50_000
       -> 第 4 步先于第 5 步触发 advance_exceeds_receivable，deficit = 30_000！
    """
    row = FeeLedgerRowInput(
        entry_id=101,
        receivable_cents=100_000,
        claimed_cents=100_000,
        confirmed_comp_cents=0,
        received_cents=0,
        advanced_cents=50_000,
        cost_offset_cents=100_000,
        unique_offset_target="purchase_cost",
        subsidy_already_in_book_cost=False,
    )
    out = compute_rebate_pool_and_break_even(
        rows=[row],
        window_type="full_month",
        margin_gap_cents=0,
        front_surplus_cents=20_000,
    )
    assert out.rebate_status == "ready"
    assert out.accrued_cents == 0
    assert out.total_advanced_cents == 50_000
    assert out.excluded_rows_advanced_cents == 50_000
    assert out.excluded_book_cost_subsidy_cents == 100_000
    assert out.advance_overhang_cents == 50_000
    assert out.net_policy_rebate_cents == 0
    assert out.break_even_status == "advance_exceeds_receivable"
    assert out.break_even_deficit_cents == 30_000


def test_rebate_front_surplus_covers_overhang_is_front_sufficient() -> None:
    row = FeeLedgerRowInput(
        entry_id=102,
        receivable_cents=0,
        claimed_cents=None,
        confirmed_comp_cents=0,
        received_cents=0,
        advanced_cents=15_000,
        cost_offset_cents=0,
        unique_offset_target=None,
        subsidy_already_in_book_cost=True,
    )
    out = compute_rebate_pool_and_break_even(
        rows=[row],
        window_type="full_month",
        margin_gap_cents=0,
        front_surplus_cents=20_000,
    )
    assert out.advance_overhang_cents == 15_000
    assert out.break_even_status == "front_sufficient"
    assert out.break_even_fulfillment_pct == 0


def test_rebate_offset_target_unverified_and_split_voucher_and_over_received() -> None:
    # 未核定冲抵去向 -> 第 3 步无条件阻断（即使 margin_gap == 0）
    bad_row = FeeLedgerRowInput(
        entry_id=201,
        receivable_cents=80_000,
        claimed_cents=None,
        confirmed_comp_cents=0,
        received_cents=0,
        advanced_cents=0,
        cost_offset_cents=20_000,
        unique_offset_target=None,
        subsidy_already_in_book_cost=False,
    )
    out_bad = compute_rebate_pool_and_break_even(
        rows=[bad_row],
        window_type="full_month",
        margin_gap_cents=0,
        front_surplus_cents=50_000,
    )
    assert out_bad.rebate_status == "offset_target_unverified"
    assert out_bad.break_even_status == "offset_target_unverified"

    # split_by_voucher_evidence 合法扣减 cost_offset 且实收 > 应收 -> over_received_cents > 0
    split_row = FeeLedgerRowInput(
        entry_id=202,
        receivable_cents=100_000,
        claimed_cents=80_000,
        confirmed_comp_cents=70_000,
        received_cents=95_000,
        advanced_cents=10_000,
        cost_offset_cents=20_000,
        unique_offset_target="split_by_voucher_evidence",
        subsidy_already_in_book_cost=False,
    )
    # eligible_gross = 80_000, total_adv = 10_000 -> net_policy = 70_000
    # margin_gap = 35_001 -> ceil((35001 + 10000) * 100 / 80000) = 57%
    out_full = compute_rebate_pool_and_break_even(
        rows=[split_row],
        window_type="full_month",
        margin_gap_cents=35_001,
        front_surplus_cents=0,
    )
    assert out_full.accrued_cents == 80_000
    assert out_full.eligible_cost_offset_disclosed_cents == 20_000
    assert out_full.pending_rebate_cents == 0
    assert out_full.over_received_cents == 15_000
    assert out_full.net_policy_rebate_cents == 70_000
    assert out_full.break_even_status == "rebate_dependent"
    assert out_full.break_even_fulfillment_pct == 57

    # 同组数据在 partial_month 下必须标 provisional
    out_part = compute_rebate_pool_and_break_even(
        rows=[split_row],
        window_type="partial_month",
        margin_gap_cents=35_001,
        front_surplus_cents=0,
    )
    assert out_part.break_even_status == "rebate_dependent_partial_month_provisional"
    assert out_part.break_even_fulfillment_pct == 57


def test_rebate_deficit_even_full_and_margin_gap_math() -> None:
    req, gap, surp = compute_margin_gap_and_surplus(
        covered_net_sales_cents=1_000_000,
        actual_gp1_cents=80_000,
        std_front_gm_bps=1200,
    )
    assert req == 120_000
    assert gap == 40_000
    assert surp == 0
    assert compute_rate_bps(80_000, 1_000_000) == 800

    row = FeeLedgerRowInput(
        entry_id=301,
        receivable_cents=30_000,
        claimed_cents=None,
        confirmed_comp_cents=0,
        received_cents=0,
        advanced_cents=0,
        cost_offset_cents=0,
        unique_offset_target="expense_pool",
        subsidy_already_in_book_cost=False,
    )
    out = compute_rebate_pool_and_break_even(
        rows=[row],
        window_type="full_month",
        margin_gap_cents=gap,
        front_surplus_cents=surp,
    )
    assert out.break_even_status == "deficit_even_full"
    assert out.break_even_deficit_cents == 10_000


def test_pace_metrics_need_speedup_threshold() -> None:
    # 剩 10 天、缺 100_000 -> 日均需 10_000；近 7 天日均 8_000 -> 1.25x -> need_speedup
    pct, rem, req, hint = compute_pace_metrics(
        actual_cents=100_000,
        target_cents=200_000,
        remaining_days=10,
        recent_7d_daily_cents=8_000,
    )
    assert (pct, rem, req, hint) == (50, 100_000, 10_000, "need_speedup")


# ── 5. 模块内私有 Fail-Closed 扫雷 ───────────────────────────────────────────


def test_private_security_scanner_blocks_role_leaks() -> None:
    # ops 绝不可见采购额或毛利/厂投
    assert scan_target_payload_leaks({"target_amount_cents": 100}, "ops")
    assert scan_target_payload_leaks({"po_amount_cents": 100}, "ops")
    assert scan_target_payload_leaks({"brands": [{"front_gp1_cents": 1}]}, "ops")
    with pytest.raises(TargetPayloadLeakError):
        enforce_target_payload_safe({"brands": [{"rebate_status": "ready"}]}, "ops")
    # ops 合法净销字段放行
    enforce_target_payload_safe(
        {
            "brands": [
                {
                    "target_basis": "net_sales",
                    "net_sales_target_amount_cents": 500_000,
                    "completion_pct": 80,
                }
            ]
        },
        "ops",
    )
    # ops confirmed_purchase 行若携带任何金额必须拦截
    with pytest.raises(TargetPayloadLeakError):
        enforce_target_payload_safe(
            {
                "brands": [
                    {
                        "target_basis": "confirmed_purchase",
                        "net_sales_actual_cents": 100,
                    }
                ]
            },
            "ops",
        )

    # scm 允许 target_amount_cents 但严禁毛利/厂投/成本
    enforce_target_payload_safe({"brands": [{"target_amount_cents": 500_000}]}, "scm")
    with pytest.raises(TargetPayloadLeakError):
        enforce_target_payload_safe({"brands": [{"front_gm_bps": 1200}]}, "scm")

    # sales 严禁任何毛利/采购/库存天数
    with pytest.raises(TargetPayloadLeakError):
        enforce_target_payload_safe({"goals": [{"inventory_days": 30}]}, "sales")
    enforce_target_payload_safe(
        {"goals": [{"brand_key": "__ALL__", "actual_net_sales_cents": 120_000}]}, "sales"
    )


def test_rebate_pool_break_even_fulfillment_math_full_month() -> None:
    # receivable=claimed=10_000_000 -> eligible_gross=10_000_000, total_adv=5_000_000
    row = FeeLedgerRowInput(
        entry_id=401,
        receivable_cents=10_000_000,
        claimed_cents=10_000_000,
        confirmed_comp_cents=10_000_000,
        received_cents=10_000_000,
        advanced_cents=5_000_000,
        cost_offset_cents=0,
        unique_offset_target="platform_or_promo_expense",
        subsidy_already_in_book_cost=False,
    )

    def _run(gap: int, surplus: int):
        return compute_rebate_pool_and_break_even(
            rows=[row],
            window_type="full_month",
            margin_gap_cents=gap,
            front_surplus_cents=surplus,
        )

    # gap=2_500_000 且 surplus=0 -> ceil((2.5M + 5M) * 100 / 10M) = 75%
    out_a = _run(2_500_000, 0)
    assert out_a.break_even_fulfillment_pct == 75

    # gap=0 且 surplus=0 -> ceil(5M * 100 / 10M) = 50%
    out_b = _run(0, 0)
    assert out_b.break_even_fulfillment_pct == 50

    # gap=0 且 surplus=5_000_000 -> 前置盈余抵平后 0
    out_c = _run(0, 5_000_000)
    assert out_c.break_even_fulfillment_pct == 0

    # gap=6_000_000 且 surplus=0 -> 需 11M 仅 10M，封顶 100% 仍缺 1_000_000
    out_d = _run(6_000_000, 0)
    assert out_d.break_even_status == "deficit_even_full"
    assert out_d.break_even_fulfillment_pct is None
    assert out_d.break_even_deficit_cents == 1_000_000
