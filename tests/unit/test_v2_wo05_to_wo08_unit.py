"""V2-WO-05 ~ V2-WO-08 确定性单元测试。

覆盖：
1. Wave 1 补全：搭赠成本零尾差守恒分摊、带版本月返计提（不提前入毛利二）、Policy 级票折四分类；
2. 临期占比分档规则与清库回收折扣假设校验；
3. Wave 2 品牌返利坎级三本账（跳档/阶梯、无书面协议停用、防窜货封顶、多品牌排序）；
4. Wave 2 三级倒挂核算与票面保本返利率（防补贴双计）；
5. 真人盲选 A/B、名义量表 Krippendorff's α（先过 α >= 0.4 再看胜率）、跨 3 模型 Hold-out 门禁；
6. 历史账套 What-If 沙盘三档情景矩阵 + Verifier 2.0 试算标识校验 + L1 角色锁；
7. param_registry_v2.yaml 全部新 consumer 路径实代码可导入性校验。
"""

from __future__ import annotations

import importlib
from datetime import date
from decimal import Decimal

import pytest

from shangmao.eval_v2.blind_ab_and_shadow import (
    BlindABRating,
    BlindABSourcePair,
    ModelHoldoutComparison,
    build_blind_ab_pack,
    compute_krippendorff_alpha_nominal,
    evaluate_blind_ab,
    evaluate_cross_model_holdout_gate,
)
from shangmao.eval_v2.engine import EvalSuiteReport
from shangmao.eval_v2.toggle_and_holdout import LocalHoldoutEvalReport
from shangmao.finance.inversion_wave2 import evaluate_three_level_inversion
from shangmao.finance.rebate_tier_tracker import (
    BrandRebateProtocol,
    CandidateReplenishSKU,
    RebateTierStep,
    evaluate_brand_rebate_tier,
    rank_multi_brand_rebate_tiers,
)
from shangmao.finance.v2_wave1 import (
    GiftBundleLineInput,
    allocate_gift_bundle_cost,
    classify_policy_invoice_discount,
    compute_monthly_rebate_accrual,
)
from shangmao.inventory.expiry_clearance_estimator import (
    ClearanceDiscountAssumptions,
    ExpiryTierRule,
    classify_batch_expiry,
)
from shangmao.sandbox_whatif.engine import WhatIfLevers, run_whatif_simulation_pure
from shangmao.sandbox_whatif.guard import (
    SANDBOX_MANDATORY_BANNER,
    enforce_sandbox_role,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------- 1) Wave 1 补全


def test_gift_bundle_cost_allocation_exact_zero_error() -> None:
    # 3 个等量行合计 100 分，按最大余数法精确守恒：34 + 33 + 33 = 100 分
    res = allocate_gift_bundle_cost(
        "BUNDLE-100",
        [
            GiftBundleLineInput("L1", "SKU-1", Decimal("1"), 50, False, 120),
            GiftBundleLineInput("L2", "SKU-1", Decimal("1"), 25, False, 60),
            GiftBundleLineInput("L3", "SKU-1", Decimal("1"), 25, True, 0),
        ],
        allocation_basis="base_qty",
    )
    assert res.exact_zero_error is True
    assert res.total_bundle_cost_cents == 100
    assert res.total_allocated_cost_cents == 100
    assert [it.allocated_cost_cents for it in res.items] == [34, 33, 33]
    assert res.bundle_gross_margin_cents == 80

    # 缺成本或 0 成本占位必须拒算
    with pytest.raises(ValueError, match="unit_cost_cents"):
        allocate_gift_bundle_cost(
            "BUNDLE-BAD",
            [GiftBundleLineInput("L1", "SKU-1", Decimal("2"), 0, False, 100)],
        )


def test_monthly_rebate_accrual_versioned_and_never_booked_to_gp2() -> None:
    acc = compute_monthly_rebate_accrual(
        brand="饮料A",
        period="2026-11",
        base_amount_cents=1_234_567,
        accrual_rate=Decimal("0.035"),
        rate_version="v2026.11-signed",
        signoff_owner="fin-director",
        evidence_ref="CONTRACT-2026-88",
    )
    assert acc.accrual_cents == 43210  # 1234567 * 0.035 = 43209.845 -> 43210
    assert acc.lifecycle_state == "accrued"
    assert acc.booked_to_gross_profit_two is False
    assert any("严禁提前计入已实现毛利二" in d for d in acc.disclosures)


def test_policy_invoice_discount_four_kinds() -> None:
    k1, _ = classify_policy_invoice_discount({"invoice_discount_kind": "free_gift_bundle"})
    assert k1 == "free_gift_bundle"
    k2, _ = classify_policy_invoice_discount({"is_free_gift_bundle": True})
    assert k2 == "free_gift_bundle"
    k3, _ = classify_policy_invoice_discount(
        {"invoice_discount_type": "prior_discount_pool_redemption"}
    )
    assert k3 == "prior_discount_pool_redemption"
    k4, _ = classify_policy_invoice_discount({})
    assert k4 == "source_unverified"


# ---------------------------------------------------------------- 2) 临期占比分档


def test_expiry_classification_ratio_primary_and_days_fallback() -> None:
    rule = ExpiryTierRule(remaining_ratio_threshold=Decimal("0.3333"), days_tiers=(30, 45, 60))
    # 180 天中保，剩 50 天 -> 占比 27.78% <= 33.33% -> 主规则命中 ratio_breach（而非 tier_60d）
    tier, basis, ratio = classify_batch_expiry(remaining_days=50, shelf_life_days=180, rule=rule)
    assert tier == "ratio_breach"
    assert basis == "remaining_shelf_life_ratio"
    assert ratio == Decimal("0.2778")

    # 360 天长保，剩 50 天 -> 占比 13.89% <= 33.33% -> ratio_breach
    t2, _, _ = classify_batch_expiry(remaining_days=50, shelf_life_days=360, rule=rule)
    assert t2 == "ratio_breach"

    # 90 天短保，剩 75 天 -> 占比 83.33%，且 > 60 天 -> 健康
    t3, b3, _ = classify_batch_expiry(remaining_days=75, shelf_life_days=90, rule=rule)
    assert t3 is None
    assert b3 == "healthy"

    # 缺保质期总天数，剩 40 天 -> 绝对天数后备 tier_45d
    t4, b4, r4 = classify_batch_expiry(remaining_days=40, shelf_life_days=None, rule=rule)
    assert t4 == "tier_45d"
    assert b4 == "absolute_days_fallback"
    assert r4 is None

    # 已过期
    t5, _, _ = classify_batch_expiry(remaining_days=0, shelf_life_days=180, rule=rule)
    assert t5 == "expired"

    # 校验假设拒绝缺签认或非法回收率
    with pytest.raises(ValueError, match="signoff_owner"):
        ClearanceDiscountAssumptions("", "EV-1", {"tier_30d": Decimal("0.5")})
    with pytest.raises(ValueError, match="0, 1"):
        ClearanceDiscountAssumptions("fin", "EV-1", {"tier_30d": Decimal("1.2")})


# ---------------------------------------------------------------- 3) Wave 2 返利坎级三本账


def test_rebate_tier_disabled_without_written_protocol() -> None:
    proto = BrandRebateProtocol(
        brand="品牌甲",
        period="2026-11",
        written_protocol_ref=None,
        valid_from=date(2026, 11, 1),
        valid_to=date(2026, 11, 30),
        tiers=(RebateTierStep(1_000_000, Decimal("0.03")),),
    )
    res = evaluate_brand_rebate_tier(proto, achieved_cents=800_000, as_of_date=date(2026, 11, 20))
    assert res.enabled is False
    assert res.status == "disabled_no_written_protocol"


def test_rebate_tier_cliff_vs_marginal_anti_stuffing_and_multi_brand_ranking() -> None:
    as_of = date(2026, 11, 20)
    # 品牌 A：全额跳档 100 万 -> 4%（当前 90 万在 2% 档）：
    # 当前应计 90w*2%=1.8w，达标应计 100w*4%=4w，缺口 10w，增量返利 2.2w -> 每万元换 2200 元
    proto_a = BrandRebateProtocol(
        brand="品牌A",
        period="2026-11",
        written_protocol_ref="P-A",
        valid_from=date(2026, 11, 1),
        valid_to=date(2026, 11, 30),
        tier_mode="cliff_all_units",
        tiers=(
            RebateTierStep(50_000_000, Decimal("0.02")),
            RebateTierStep(100_000_000, Decimal("0.04")),
        ),
        max_local_sell_through_days=30,
    )
    cands_a = [
        # 临期 SKU 必须剔除
        CandidateReplenishSKU(1, "SKU-EXP", "临期品", 10_000, Decimal("50"), Decimal("100"), True),
        # 快周转合规品：日均 100 箱 × 30 天 = 3000 箱，现存 1000 箱 -> 可补 2000 箱 = 2000w 分
        CandidateReplenishSKU(2, "SKU-FAST", "快周转品", 10_000, Decimal("100"), Decimal("1000")),
    ]
    res_a = evaluate_brand_rebate_tier(
        proto_a, achieved_cents=90_000_000, as_of_date=as_of, candidates=cands_a
    )
    assert res_a.status == "actionable"
    assert res_a.accrued_only is True
    assert res_a.gap_cents == 10_000_000
    assert res_a.rebate_delta_cents == 2_200_000
    assert res_a.rebate_per_10k_capital == Decimal("2200.00")
    assert len(res_a.excluded_skus) == 1
    assert res_a.excluded_skus[0]["sku"] == "SKU-EXP"

    # 品牌 B：每万元换 3500 元，应排在品牌 A 前面
    proto_b = BrandRebateProtocol(
        brand="品牌B",
        period="2026-11",
        written_protocol_ref="P-B",
        valid_from=date(2026, 11, 1),
        valid_to=date(2026, 11, 30),
        tier_mode="cliff_all_units",
        protocol_basis="vendor_system_reference",
        tiers=(
            RebateTierStep(50_000_000, Decimal("0.01")),
            RebateTierStep(100_000_000, Decimal("0.04")),
        ),
        max_local_sell_through_days=30,
    )
    res_b = evaluate_brand_rebate_tier(
        proto_b, achieved_cents=90_000_000, as_of_date=as_of, candidates=cands_a
    )
    assert res_b.reference_only is True
    assert res_b.rebate_per_10k_capital == Decimal("3100.00")

    # 品牌 C：防窜货上限击穿（本区只能消化 100 万分 < 缺口 1000 万分）
    res_c = evaluate_brand_rebate_tier(
        proto_a,
        achieved_cents=90_000_000,
        as_of_date=as_of,
        candidates=[
            CandidateReplenishSKU(3, "SKU-SLOW", "慢动品", 10_000, Decimal("5"), Decimal("50"))
        ],
    )
    assert res_c.anti_stuffing_cap_breached is True
    assert res_c.status == "blocked_anti_stuffing_cap"

    # 超额阶梯：到达门槛瞬间无全额跳档红利
    proto_m = BrandRebateProtocol(
        brand="品牌M",
        period="2026-11",
        written_protocol_ref="P-M",
        valid_from=date(2026, 11, 1),
        valid_to=date(2026, 11, 30),
        tier_mode="marginal_excess",
        tiers=(
            RebateTierStep(50_000_000, Decimal("0.02")),
            RebateTierStep(100_000_000, Decimal("0.05")),
        ),
    )
    res_m = evaluate_brand_rebate_tier(
        proto_m, achieved_cents=90_000_000, as_of_date=as_of, candidates=cands_a
    )
    # 90w -> 100w 超额阶梯仅对增量 10w 按 2% = 2000 元，绝不是全额跳 5%
    assert res_m.rebate_delta_cents == 200_000

    ranked = rank_multi_brand_rebate_tiers([res_c, res_a, res_b])
    assert [r.brand for r in ranked] == ["品牌B", "品牌A", "品牌A"]
    assert ranked[0].capital_efficiency_rank == 1
    assert ranked[1].capital_efficiency_rank == 2
    assert ranked[2].capital_efficiency_rank is None


# ---------------------------------------------------------------- 4) Wave 2 三级倒挂


def test_three_level_inversion_anti_double_count_and_breakeven() -> None:
    # 售价 9500 分，账面进价 10000 分，平台费 1000 分，履约费 500 分，已批补贴 1000 分
    r = evaluate_three_level_inversion(
        ref_id="SO-1#L1",
        sku="SKU-1",
        sale_price_cents=9500,
        book_cost_cents=10000,
        platform_fee_cents=1000,
        fulfillment_fee_cents=500,
        confirmed_subsidy_cents=1000,
        subsidy_already_in_book_cost=False,
        review_threshold=Decimal("0.04"),
    )
    assert r.breakeven_rebate_rate == Decimal("0.0500")
    assert r.l1_margin_cents == -500
    assert r.l1_inverted is True
    assert r.exceeds_review_threshold is True  # 5% >= 4%
    assert r.l2_margin_cents == -1500
    assert r.l2_inverted is True
    assert r.l3_margin_cents == -1000
    assert r.l3_inverted is True

    # 补贴已冲进净价开票账面成本时，L3 绝不重复加回补贴
    r_net = evaluate_three_level_inversion(
        ref_id="SO-1#L2",
        sku="SKU-1",
        sale_price_cents=9500,
        book_cost_cents=9000,
        platform_fee_cents=1000,
        fulfillment_fee_cents=500,
        confirmed_subsidy_cents=1000,
        subsidy_already_in_book_cost=True,
    )
    assert r_net.l3_margin_cents == -1000  # 9500 - 1000 - 500 + 0 - 9000 = -1000


# ---------------------------------------------------------------- 5) 盲选 A/B 与 Krippendorff α


def test_krippendorff_alpha_and_blind_ab_gate_order() -> None:
    # 1) 完美一致且有多类别 -> α == 1.0000
    a_perf, _ = compute_krippendorff_alpha_nominal(
        {
            "p1": {"r1": "candidate", "r2": "candidate", "r3": "candidate"},
            "p2": {"r1": "baseline", "r2": "baseline", "r3": "baseline"},
            "p3": {"r1": "neither_usable", "r2": "neither_usable"},
        }
    )
    assert a_perf == Decimal("1.0000")

    # 2) 解析手算例：4 题 × 2 评委，其中 3 题一致 (A,A), (B,B), (A,A)，1 题分歧 (A,B)
    # n=8, n_A=5, n_B=3; D_o = (0+0+0+2)/(8*1) = 0.25; D_e = (5*3+3*5)/(8*7) = 30/56 = 15/28
    # alpha = 1 - (1/4)/(15/28) = 1 - 7/15 = 8/15 = 0.5333
    a_exact, _ = compute_krippendorff_alpha_nominal(
        {
            "u1": {"r1": "A", "r2": "A"},
            "u2": {"r1": "B", "r2": "B"},
            "u3": {"r1": "A", "r2": "A"},
            "u4": {"r1": "A", "r2": "B"},
        }
    )
    assert a_exact == Decimal("0.5333")

    # 3) 构造盲选包并验证：评委分歧大时 α < 0.4 即使候选胜率高也必须阻断！
    pairs = [
        BlindABSourcePair(f"P{i}", f"问题{i}", "背景", "base-m", "cand-m", "旧答", "新答")
        for i in range(1, 7)
    ]
    pack = build_blind_ab_pack("PACK-1", pairs, seed=2026, created_date=date(2026, 11, 20))
    # 确认 rater_items 零模型标签泄露
    for item in pack.rater_items:
        assert "base-m" not in item.left_response
        assert "cand-m" not in item.right_response
    key_map = {k.pair_id: k for k in pack.key_entries}

    def _side_choice(pid: str, want: str) -> str:
        ke = key_map[pid]
        return "left" if ke.left_side == want else "right"

    # 制造低一致性（评委1/2在全部 6 题 100% 覆盖上大量互拧，满足 >=80% quorum 后被 α<0.4 阻断）
    low_ratings = [
        BlindABRating("P1", "r1", _side_choice("P1", "candidate")),
        BlindABRating("P1", "r2", _side_choice("P1", "baseline"), ("wrong_number",)),
        BlindABRating("P2", "r1", _side_choice("P2", "candidate")),
        BlindABRating("P2", "r2", "neither_usable", ("fluff_no_entity",)),
        BlindABRating("P3", "r1", _side_choice("P3", "baseline")),
        BlindABRating("P3", "r2", _side_choice("P3", "candidate")),
        BlindABRating("P4", "r1", _side_choice("P4", "candidate")),
        BlindABRating("P4", "r2", _side_choice("P4", "candidate")),
        BlindABRating("P5", "r1", _side_choice("P5", "baseline")),
        BlindABRating("P5", "r2", "neither_usable"),
        BlindABRating("P6", "r1", "neither_usable"),
        BlindABRating("P6", "r2", _side_choice("P6", "candidate")),
    ]
    low_rep = evaluate_blind_ab(pack, low_ratings)
    assert low_rep.alpha_gate_passed is False
    assert low_rep.gate_status == "blocked_low_reliability"
    assert low_rep.error_reason_counts == {"fluff_no_entity": 1, "wrong_number": 1}

    # 高一致性 + 高胜率 + 达标覆盖率（6/6=100% 重叠）-> passed
    high_ratings: list[BlindABRating] = []
    for pid, want in (
        ("P1", "candidate"),
        ("P2", "candidate"),
        ("P3", "candidate"),
        ("P4", "candidate"),
        ("P5", "baseline"),
        ("P6", "neither_usable"),
    ):
        ch = want if want == "neither_usable" else _side_choice(pid, want)
        high_ratings.append(BlindABRating(pid, "r1", ch))
        high_ratings.append(BlindABRating(pid, "r2", ch))
    hi_rep = evaluate_blind_ab(pack, high_ratings)
    assert hi_rep.krippendorff_alpha == Decimal("1.0000")
    assert hi_rep.alpha_gate_passed is True
    assert hi_rep.neither_usable_count == 2
    assert hi_rep.gate_status == "passed"

    # 4) 回归（Codex #11/#12 & Claude 3a）：全员单一类别 D_e=0 绝不假判 1.0000；残缺回收绝不放行
    de_zero, _ = compute_krippendorff_alpha_nominal(
        {"p1": {"r1": "A", "r2": "A"}, "p2": {"r1": "A", "r2": "A"}}
    )
    assert de_zero is None
    partial_rep = evaluate_blind_ab(pack, high_ratings[:4])  # 仅 2/6 题覆盖 < 80%
    assert partial_rep.gate_status == "insufficient"

    # 5) 回归：篡改盲选包 manifest_sha256 立即拒算
    tampered = type(pack)(
        pack_id=pack.pack_id,
        seed=pack.seed,
        created_date=pack.created_date,
        rater_items=pack.rater_items,
        key_entries=pack.key_entries,
        manifest_sha256="0" * 64,
    )
    with pytest.raises(ValueError, match="manifest_sha256"):
        evaluate_blind_ab(tampered, high_ratings)


def test_cross_model_holdout_gate() -> None:
    def _mk(pass_rate: float, redline_fail: int = 0, sha: str = "a" * 64) -> LocalHoldoutEvalReport:
        sr = EvalSuiteReport(
            total_cases=100,
            passed_cases=int(pass_rate * 100),
            failed_cases=100 - int(pass_rate * 100),
            pass_rate=pass_rate,
            abstention_total=30,
            abstention_contract_passed=30,
            abstention_fully_passed=30,
            non_abstention_total=70,
            non_abstention_passed=int(pass_rate * 100) - 30,
            grader_failure_counts={"verifier": redline_fail, "role_leak": 0, "abstention": 0},
            category_pass_counts={},
            results=(),
        )
        return LocalHoldoutEvalReport(
            manifest_id="M1",
            tenant_id="t1",
            manifest_sha256=sha,
            consent_ref="C1",
            as_of_date=date(2026, 11, 20),
            local_only=True,
            suite_report=sr,
            report_sha256="b" * 64,
        )

    ok_rep = evaluate_cross_model_holdout_gate(
        [
            ModelHoldoutComparison("glm-5", "zhipu", _mk(0.80), _mk(0.90), Decimal("0.87")),
            ModelHoldoutComparison("qwen-3", "qwen", _mk(0.75), _mk(0.86), Decimal("0.83")),
            ModelHoldoutComparison("ds-v4", "deepseek", _mk(0.78), _mk(0.88), Decimal("0.85")),
        ]
    )
    assert ok_rep.passed is True
    assert ok_rep.non_zhipu_improved_count == 2

    # 任一模型红线失败 -> 直接阻断
    bad_rep = evaluate_cross_model_holdout_gate(
        [
            ModelHoldoutComparison("glm-5", "zhipu", _mk(0.80), _mk(0.90), Decimal("0.87")),
            ModelHoldoutComparison("qwen-3", "qwen", _mk(0.75), _mk(0.86, 1), Decimal("0.83")),
            ModelHoldoutComparison("ds-v4", "deepseek", _mk(0.78), _mk(0.88), Decimal("0.85")),
        ]
    )
    assert bad_rep.passed is False
    assert bad_rep.redline_failures_total == 1

    # 重复模型 ID 禁止凑数（Codex #13 & Claude P1-5）
    with pytest.raises(ValueError, match="重复 model_id"):
        evaluate_cross_model_holdout_gate(
            [
                ModelHoldoutComparison("qwen-3", "qwen", _mk(0.75), _mk(0.86), Decimal("0.83")),
                ModelHoldoutComparison("qwen-3", "qwen", _mk(0.75), _mk(0.86), Decimal("0.83")),
                ModelHoldoutComparison("ds-v4", "deepseek", _mk(0.78), _mk(0.88), Decimal("0.85")),
            ]
        )

    # 中文别名「智谱」不得计入非智谱提升（Claude P1-4）
    zp_rep = evaluate_cross_model_holdout_gate(
        [
            ModelHoldoutComparison("glm-5", "智谱", _mk(0.80), _mk(0.90), Decimal("0.87")),
            ModelHoldoutComparison("glm-4", "GLM", _mk(0.78), _mk(0.88), Decimal("0.85")),
            ModelHoldoutComparison("qwen-3", "qwen", _mk(0.75), _mk(0.86), Decimal("0.83")),
        ]
    )
    assert zp_rep.passed is False
    assert zp_rep.non_zhipu_improved_count == 1


def test_audit_regressions_rebate_and_sandbox_precision() -> None:
    # 1) 非单调阶梯返率必须停用（Claude S2 P1-5）
    bad_proto = BrandRebateProtocol(
        brand="品牌坏",
        period="2026-11",
        written_protocol_ref="P-BAD",
        valid_from=date(2026, 11, 1),
        valid_to=date(2026, 11, 30),
        tiers=(
            RebateTierStep(500_000, Decimal("0.05")),
            RebateTierStep(1_000_000, Decimal("0.03")),
        ),
    )
    r_bad = evaluate_brand_rebate_tier(
        bad_proto, achieved_cents=400_000, as_of_date=date(2026, 11, 20)
    )
    assert r_bad.enabled is False
    assert r_bad.status == "disabled_invalid_protocol"

    # 2) 缺库存/缺效期/负库存候选一律剔除（Codex P1 #6）
    good_proto = BrandRebateProtocol(
        brand="品牌好",
        period="2026-11",
        written_protocol_ref="P-OK",
        valid_from=date(2026, 11, 1),
        valid_to=date(2026, 11, 30),
        tiers=(RebateTierStep(1_000_000, Decimal("0.04")),),
        max_local_sell_through_days=7,
    )
    r_unk = evaluate_brand_rebate_tier(
        good_proto,
        achieved_cents=900_000,
        as_of_date=date(2026, 11, 20),
        candidates=[
            CandidateReplenishSKU(
                1, "NO-INV", "无快照", 10_000, Decimal("50"), Decimal("0"), inventory_known=False
            ),
            CandidateReplenishSKU(
                2, "NO-EXP", "缺效期", 10_000, Decimal("50"), Decimal("10"), expiry_known=False
            ),
            CandidateReplenishSKU(
                3, "NEG-INV", "负库存", 10_000, Decimal("50"), Decimal("-5")
            ),
        ],
    )
    assert len(r_unk.eligible_candidates) == 0
    assert len(r_unk.excluded_skus) == 3
    assert r_unk.anti_stuffing_cap_breached is True

    # 3) 沙盘缺成本行数 > 0 但未提供占比 -> 强制 Fail-Closed（Claude S1 P1-1）
    r_fc = run_whatif_simulation_pure(
        tenant_id="t1",
        period="2026-11",
        baseline_sales_cents=1_000_000,
        baseline_cost_cents=800_000,
        levers=WhatIfLevers(),
        missing_cost_line_count=2,
        missing_cost_sales_ratio=None,
    )
    assert r_fc.computable is False
    assert r_fc.status == "locked_missing_cost"

    # 4) 沙盘超大金额纯 Decimal 渲染零精度漂移（Codex P2 #19）
    r_big = run_whatif_simulation_pure(
        tenant_id="t1",
        period="2026-11",
        baseline_sales_cents=9007199254740993,
        baseline_cost_cents=7000000000000000,
        levers=WhatIfLevers(),
    )
    assert "90071992547409.93 元" in r_big.summary_text
    assert r_big.verifier_ok is True


# ---------------------------------------------------------------- 6) What-If 沙盘与 Verifier 2.0


def test_whatif_sandbox_pure_three_scenarios_and_role_guard() -> None:
    enforce_sandbox_role("boss")
    enforce_sandbox_role("finance")
    for blocked in ("admin", "ops", "scm", "sales", ""):
        with pytest.raises(PermissionError):
            enforce_sandbox_role(blocked)

    rep = run_whatif_simulation_pure(
        tenant_id="t-sim",
        period="2026-11",
        baseline_sales_cents=1_000_000,
        baseline_cost_cents=800_000,
        levers=WhatIfLevers(
            price_change_bps=-200,
            free_gift_ratio=Decimal("0.05"),
            extra_promo_fee_cents=10_000,
            commission_delta_bps=50,
            volume_grid_bps=(-1000, 0, 1000),
        ),
    )
    assert rep.is_simulation is True
    assert rep.simulation_banner == SANDBOX_MANDATORY_BANNER
    assert SANDBOX_MANDATORY_BANNER in rep.summary_text
    assert len(rep.scenarios) == 3
    assert [s.scenario_id for s in rep.scenarios] == ["conservative", "base", "optimistic"]
    assert rep.verifier_ok is True, f"Verifier 2.0 violations: {rep.verifier_violations}"

    # 缺成本比例 > 5% 必须锁定拒算
    locked = run_whatif_simulation_pure(
        tenant_id="t-sim",
        period="2026-11",
        baseline_sales_cents=1_000_000,
        baseline_cost_cents=800_000,
        levers=WhatIfLevers(),
        missing_cost_line_count=5,
        missing_cost_sales_ratio=Decimal("0.08"),
    )
    assert locked.computable is False
    assert locked.status == "locked_missing_cost"
    assert locked.verifier_ok is True


# ---------------------------------------------------------------- 7) 新 consumer 路径校验


def test_param_registry_wave2_and_sandbox_consumers_importable() -> None:
    for mod_path in (
        "shangmao.inventory.expiry_clearance_estimator",
        "shangmao.finance.rebate_tier_tracker",
        "shangmao.finance.inversion_wave2",
        "shangmao.sandbox_whatif.guard",
    ):
        mod = importlib.import_module(mod_path)
        assert mod is not None


def test_v2_runtime_wave2_malformed_lock_fail_closed() -> None:
    """Wave 2 锁定参数畸形必须立即抛 ValueError Fail-Closed，绝不静默吞错。"""
    from shangmao.v2_runtime import V2RuntimeContext

    base_lock: dict[str, object] = {
        "tenant_id": "t-lock-check",
        "config_hash": "abc123",
    }
    # 1) 畸形 finance.inversion_review_threshold（非数值）-> ValueError
    with pytest.raises(ValueError, match="inversion_review_threshold"):
        V2RuntimeContext.from_lock_doc(
            {
                **base_lock,
                "effective_entries": {
                    "finance.inversion_review_threshold": {
                        "effective_value": "not-a-number",
                        "layer": "L2_customer_finance_signoff",
                    }
                },
            }
        )

    # 2) 畸形 inventory.clearance_discount_assumptions（缺 signoff_owner）-> ValueError
    with pytest.raises(ValueError, match="clearance_discount_assumptions"):
        V2RuntimeContext.from_lock_doc(
            {
                **base_lock,
                "effective_entries": {
                    "inventory.clearance_discount_assumptions": {
                        "effective_value": {"tier_recovery_rates": {"tier_30d": "0.5"}},
                        "layer": "L2_customer_finance_signoff",
                    }
                },
            }
        )

    # 3) 畸形 inventory.expiry_tier_rule（ratio 越界 / 空对象 / 未知字段 / 逆序天数）-> ValueError
    for bad_rule, err_pattern in (
        ({"remaining_ratio_threshold": "1.5"}, r"remaining_ratio_threshold"),
        ({}, r"expiry_tier_rule 不能为空对象"),
        ({"garbage": "x"}, r"expiry_tier_rule 含未识别字段"),
        ({"days_tiers": [90, 30, 7]}, r"days_tiers 必须为严格递增"),
    ):
        with pytest.raises(ValueError, match=err_pattern):
            V2RuntimeContext.from_lock_doc(
            {
                **base_lock,
                "effective_entries": {
                    "inventory.expiry_tier_rule": {
                            "effective_value": bad_rule,
                            "layer": "L2_customer_finance_signoff",
                        }
                    },
                }
            )

    # 4) 畸形信封（非 dict 或拼错 effective_valeu）+ NaN 回收率 -> ValueError（Codex R2 P1 #7）
    with pytest.raises(ValueError, match=r"inversion_review_threshold 锁条目结构非法"):
        V2RuntimeContext.from_lock_doc(
            {
                **base_lock,
                "effective_entries": {
                    "finance.inversion_review_threshold": "malformed",
                },
            }
        )
    with pytest.raises(ValueError, match=r"必须为含 effective_value 键的映射对象"):
        V2RuntimeContext.from_lock_doc(
            {
                **base_lock,
                "effective_entries": {
                    "finance.inversion_review_threshold": {"effective_valeu": "0.10"},
                },
            }
        )
    with pytest.raises(ValueError, match=r"回收率 'tier_30d'=NaN 必须位于"):
        V2RuntimeContext.from_lock_doc(
            {
                **base_lock,
                "effective_entries": {
                    "inventory.clearance_discount_assumptions": {
                        "effective_value": {
                            "signoff_owner": "fin",
                            "evidence_ref": "E1",
                            "tier_recovery_rates": {"tier_30d": "NaN"},
                        }
                    }
                },
            }
        )


def test_round2_audit_regressions_unit() -> None:
    """覆盖 Round-2 Codex GPT-6 & Claude 全部纯函数 P1 回归。"""
    # 1) Policy 票折冲突标记（gift_bundle + price_support）-> source_unverified
    kind_c, disc_c = classify_policy_invoice_discount(
        {
            "invoice_discount_kind": "current_order_price_support",
            "is_free_gift_bundle": True,
        }
    )
    assert kind_c == "source_unverified"
    assert "冲突" in disc_c

    # 2) 返利协议：非法 mode/basis 构造即拒；erp_net_sales 不计补货为达成；负净达不归零
    with pytest.raises(ValueError, match="tier_mode"):
        BrandRebateProtocol(
            brand="B1",
            period="2026-11",
            written_protocol_ref="P1",
            valid_from=date(2026, 11, 1),
            valid_to=date(2026, 11, 30),
            tier_mode="cliff_typo",
            tiers=(RebateTierStep(100_000, Decimal("0.05")),),
        )
    sales_proto = BrandRebateProtocol(
        brand="B-Sales",
        period="2026-11",
        written_protocol_ref="P-SALES",
        valid_from=date(2026, 11, 1),
        valid_to=date(2026, 11, 30),
        protocol_basis="erp_net_sales",
        tiers=(RebateTierStep(100_000, Decimal("0.05")),),
    )
    res_sales = evaluate_brand_rebate_tier(
        sales_proto,
        achieved_cents=-50_000,
        as_of_date=date(2026, 11, 15),
        candidates=[
            CandidateReplenishSKU(
                product_id=1,
                sku="S1",
                product_name="品1",
                unit_cost_cents=1000,
                avg_daily_qty_90d=Decimal("10"),
                current_on_hand=Decimal("5"),
            )
        ],
    )
    assert res_sales.status == "reference_only_sales_basis"
    assert res_sales.reference_only is True
    assert res_sales.gap_cents == 150_000  # 100000 - (-50000) 绝不截断为 100000
    assert res_sales.eligible_candidates == ()

    # 3) 仓库正负相抵但含负库存仓 -> 剔除
    purch_proto = BrandRebateProtocol(
        brand="B-Neg",
        period="2026-11",
        written_protocol_ref="P-NEG",
        valid_from=date(2026, 11, 1),
        valid_to=date(2026, 11, 30),
        protocol_basis="erp_net_purchase",
        tiers=(RebateTierStep(100_000, Decimal("0.05")),),
    )
    res_neg = evaluate_brand_rebate_tier(
        purch_proto,
        achieved_cents=90_000,
        as_of_date=date(2026, 11, 15),
        candidates=[
            CandidateReplenishSKU(
                product_id=2,
                sku="S-NEG",
                product_name="负仓品",
                unit_cost_cents=1000,
                avg_daily_qty_90d=Decimal("10"),
                current_on_hand=Decimal("0"),
                has_negative_warehouse=True,
            )
        ],
    )
    assert res_neg.status == "blocked_anti_stuffing_cap"
    assert any(x["sku"] == "S-NEG" for x in res_neg.excluded_skus)

    # 4) BlindABRating 空白归一化："judge" 与 "judge " 冲突报错，禁止单人冒充 2 评委
    pairs = [
        BlindABSourcePair(f"P{i}", f"问{i}", "背", "b", "c", "旧", "新") for i in range(1, 5)
    ]
    pack = build_blind_ab_pack("PK-WS", pairs, seed=7, created_date=date(2026, 11, 20))
    with pytest.raises(ValueError, match="重复评价"):
        evaluate_blind_ab(
            pack,
            [
                BlindABRating("P1", "judge", "left"),
                BlindABRating("P1", "judge ", "left"),
            ],
        )

    # 5) 跨模型门禁：不同 manifest / 越界 perturbation_pass_rate / 负数红线计数一律报错
    def _mk(sha: str, rate: float, fails: dict[str, int]) -> LocalHoldoutEvalReport:
        sr = EvalSuiteReport(
            total_cases=100,
            passed_cases=int(rate * 100),
            failed_cases=100 - int(rate * 100),
            pass_rate=rate,
            abstention_total=30,
            abstention_contract_passed=30,
            abstention_fully_passed=30,
            non_abstention_total=70,
            non_abstention_passed=int(rate * 100) - 30,
            grader_failure_counts=fails,
            category_pass_counts={},
            results=(),
        )
        return LocalHoldoutEvalReport(
            manifest_id="M1",
            tenant_id="t1",
            manifest_sha256=sha,
            consent_ref="C1",
            as_of_date=date(2026, 11, 20),
            local_only=True,
            suite_report=sr,
            report_sha256="b" * 64,
        )

    z0 = {"verifier": 0, "role_leak": 0, "abstention": 0}
    with pytest.raises(ValueError, match="manifest_sha256"):
        evaluate_cross_model_holdout_gate(
            [
                ModelHoldoutComparison(
                    "m1", "qwen", _mk("shaA", 0.7, z0), _mk("shaA", 0.8, z0), Decimal("0.8")
                ),
                ModelHoldoutComparison(
                    "m2", "ds", _mk("shaB", 0.7, z0), _mk("shaB", 0.8, z0), Decimal("0.8")
                ),
            ]
        )
    with pytest.raises(ValueError, match="必须位于"):
        evaluate_cross_model_holdout_gate(
            [
                ModelHoldoutComparison(
                    "m1", "qwen", _mk("shaA", 0.7, z0), _mk("shaA", 0.8, z0), Decimal("1.5")
                ),
            ]
        )
    with pytest.raises(ValueError, match="非负整数"):
        evaluate_cross_model_holdout_gate(
            [
                ModelHoldoutComparison(
                    "m1",
                    "qwen",
                    _mk("shaA", 0.7, z0),
                    _mk("shaA", 0.8, {"verifier": -1, "role_leak": 0, "abstention": 0}),
                    Decimal("0.8"),
                ),
            ]
        )

    # 6) Round-3 回归：official mode="absolute_days_tiers" 生效 + bigmodel 识别为智谱 + 扰动硬卡
    from shangmao.v2_runtime import V2RuntimeContext

    rt_abs = V2RuntimeContext.from_lock_doc(
        {
            "tenant_id": "t-abs",
            "config_hash": "abc123",
            "effective_entries": {
                "inventory.expiry_tier_rule": {
                    "effective_value": {
                        "mode": "absolute_days_tiers",
                        "days_tiers": [30, 45, 60],
                    }
                }
            },
        }
    )
    assert rt_abs.expiry_tier_rule is not None
    assert rt_abs.expiry_tier_rule.mode == "absolute_days_tiers"
    # 剩 100 天 / 365 天（27.4% <= 33.3%）在 absolute_days_tiers 模式下应为健康而非 ratio_breach
    t_abs, b_abs, _ = classify_batch_expiry(
        remaining_days=100, shelf_life_days=365, rule=rt_abs.expiry_tier_rule
    )
    assert t_abs is None
    assert b_abs == "healthy"

    # bigmodel 作为 model_id + vendor="other" 仍归为智谱，不能冒充独立非智谱提升
    rep_bm = evaluate_cross_model_holdout_gate(
        [
            ModelHoldoutComparison(
                "glm-5", "zhipu", _mk("shaA", 0.70, z0), _mk("shaA", 0.80, z0), Decimal("0.80")
            ),
            ModelHoldoutComparison(
                "bigmodel-pro",
                "other",
                _mk("shaA", 0.70, z0),
                _mk("shaA", 0.80, z0),
                Decimal("0.80"),
            ),
            ModelHoldoutComparison(
                "qwen-3", "qwen", _mk("shaA", 0.70, z0), _mk("shaA", 0.80, z0), Decimal("0.80")
            ),
        ]
    )
    assert rep_bm.passed is False
    assert rep_bm.non_zhipu_improved_count == 1

    # 扰动降幅 0.80004 - 0.75 = 0.05004 > 0.05 必须阻断（未取整前比较）
    rep_drop = evaluate_cross_model_holdout_gate(
        [
            ModelHoldoutComparison(
                "qwen-3",
                "qwen",
                _mk("shaA", 0.70, z0),
                _mk("shaA", 0.80004, z0),
                Decimal("0.75"),
            ),
            ModelHoldoutComparison(
                "ds-v3",
                "deepseek",
                _mk("shaA", 0.70, z0),
                _mk("shaA", 0.80, z0),
                Decimal("0.80"),
            ),
            ModelHoldoutComparison(
                "glm-5", "zhipu", _mk("shaA", 0.70, z0), _mk("shaA", 0.80, z0), Decimal("0.80")
            ),
        ]
    )
    assert rep_drop.passed is False
