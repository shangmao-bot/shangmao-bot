"""FB-WO-02 统一时间切分滚动回测内核 + 多店 V0.2 候选提案四门禁单元测试。

验证点：
1. 统一时间边界防泄露（observation_date / cutoff_date / outcome_date / embargo / min_horizon）；
2. 不重叠滚动折构造器强制 step_days >= horizon_days + embargo_days；
3. 窗口量纲严格对齐：恒定日销序列在 28天训练→7天评估 下 WMAPE 精确为 0（杜绝旧 5.18x 量纲错误）；
4. 近因加权与分门店/同类型周末系数方向敏感性（住宅周末抬升 vs 办公工作日偏重）；
5. 同类型全同行均值基线（未卖同行记 0，绝不只算卖家）；
6. 严格三态成本门禁：缺成本占比超阈值置空毛利额，有效成本下保留负毛利（不截断为 0）；
7. 结构断点（regime_break：单日清库尖峰 / 中段长断档）自动拦截晋级并返回 insufficient_data；
8. V0.2 两条多店实证候选提案 YAML 严格脱敏、禁止“统计显著”夸大、auto_applied=False，
   且接入飞轮四门禁后：缺样本阻断 / 通过未签认待人审 / 人工签认晋级并留存回滚锚点；
9. 回测摘要 100% 通过 Verifier 2.0 与 lint_media_fluff。
"""

from __future__ import annotations

import itertools
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from shangmao.diagnosis import (
    TimeSplitBacktestItem,
    build_backtest_report_from_erp_rolling,
    build_candidate_learning_pack_from_proposals,
    evaluate_promotion_gate,
    load_candidate_algorithm_proposals,
    run_time_split_backtest,
)
from shangmao.eval_v2.fluff_lint import lint_media_fluff
from shangmao.eval_v2.rolling_backtest import (
    DailyOrderObservation,
    build_non_overlapping_folds,
    run_erp_rolling_backtest,
    validate_time_split_boundary,
)
from shangmao.llm.verifier import verify_text

pytestmark = pytest.mark.unit


def _make_daily_series(
    start: date,
    days: int,
    *,
    stores: list[tuple[str, str]],
    skus: list[str],
    qty_fn: object,
    unit_price_cents: int = 500,
    unit_cost_cents: int | None = 350,
) -> list[DailyOrderObservation]:
    out: list[DailyOrderObservation] = []
    for offset in range(days):
        d = start + timedelta(days=offset)
        for st_key, role in stores:
            for sku in skus:
                qty: Decimal = qty_fn(offset, d, st_key, role, sku)  # type: ignore[operator]
                if qty <= Decimal("0"):
                    continue
                rev = int(qty * Decimal(unit_price_cents))
                cost = int(qty * Decimal(unit_cost_cents)) if unit_cost_cents is not None else None
                out.append(
                    DailyOrderObservation(
                        business_date=d,
                        store_key=st_key,
                        customer_role=role,
                        sku=sku,
                        category="水饮",
                        net_base_qty=qty,
                        net_revenue_cents=rev,
                        net_cost_cents=cost,
                        cost_missing=(cost is None),
                    )
                )
    return out


def test_unified_time_split_boundary_and_embargo_guards() -> None:
    cutoff = date(2026, 10, 20)
    validate_time_split_boundary(date(2026, 10, 20), cutoff, date(2026, 10, 21))
    validate_time_split_boundary(
        date(2026, 10, 10), cutoff, date(2026, 10, 30), embargo_days=3, min_horizon_days=7
    )

    with pytest.raises(ValueError, match="观测日"):
        validate_time_split_boundary(date(2026, 10, 21), cutoff, date(2026, 10, 28))
    with pytest.raises(ValueError, match="结果日"):
        validate_time_split_boundary(date(2026, 10, 10), cutoff, date(2026, 10, 20))
    with pytest.raises(ValueError, match="隔离期"):
        validate_time_split_boundary(
            date(2026, 10, 10), cutoff, date(2026, 10, 25), embargo_days=3, min_horizon_days=7
        )

    # flywheel.run_time_split_backtest 共用同一内核：embargo 与 regime_break 熔断均生效
    items = [
        TimeSplitBacktestItem(
            f"IT-{i}",
            date(2026, 10, 10),
            date(2026, 10, 28),
            "ar_lock_check",
            True,
            "reorder_gap_signal",
            True,
            "ar_lock_check",
            True,
            True,
        )
        for i in range(5)
    ]
    with pytest.raises(ValueError, match="隔离期"):
        run_time_split_backtest(
            "apparent_churn_hidden_blocker",
            items,
            cutoff_date=cutoff,
            embargo_days=5,
            min_horizon_days=7,
        )

    rb_blocked = run_time_split_backtest(
        "apparent_churn_hidden_blocker",
        items,
        cutoff_date=cutoff,
        embargo_days=1,
        min_horizon_days=7,
        metric_scope="portfolio",
        regime_break_detected=True,
    )
    assert rb_blocked.gate_status == "insufficient_data"
    assert rb_blocked.regime_break_detected is True
    assert rb_blocked.metric_scope == "portfolio"


def test_non_overlapping_folds_prevents_overlap() -> None:
    folds = build_non_overlapping_folds(
        date(2026, 9, 1),
        date(2026, 11, 5),
        train_window_days=28,
        horizon_days=7,
        embargo_days=2,
    )
    assert len(folds) >= 3
    for prev_f, next_f in itertools.pairwise(folds):
        assert prev_f.eval_end < next_f.eval_start
        assert prev_f.cutoff_date < prev_f.eval_start

    with pytest.raises(ValueError, match="重叠"):
        build_non_overlapping_folds(
            date(2026, 9, 1),
            date(2026, 11, 5),
            train_window_days=28,
            horizon_days=7,
            embargo_days=2,
            step_days=5,
        )


def test_constant_demand_has_zero_wmape_no_window_scale_bug() -> None:
    obs = _make_daily_series(
        date(2026, 9, 1),
        60,
        stores=[("ST-01", "terminal"), ("ST-02", "terminal")],
        skus=["SKU-A", "SKU-B", "SKU-C"],
        qty_fn=lambda _off, _d, _st, _r, _sku: Decimal("4"),
    )
    rep = run_erp_rolling_backtest(
        "tenant-unit",
        obs,
        train_window_days=28,
        horizon_days=7,
        embargo_days=0,
        min_folds=2,
        min_samples=5,
    )
    assert rep.gate_status == "passed"
    assert rep.regime_break_detected is False
    assert rep.cost_coverage_ok is True
    for sid in ("ma28_baseline", "ma14_baseline", "ewma_hl7_shadow"):
        s = rep.strategy_by_id(sid)
        assert s is not None
        assert s.wmape == Decimal("0.0000")
        assert s.mae == Decimal("0.0000")

    summary = rep.render_summary_text()
    facts = rep.to_verifier_facts()
    assert verify_text(summary, [facts]).ok
    assert lint_media_fluff(summary, tool_facts=facts).ok


def test_recency_smoothing_beats_ma28_on_recent_regime_shift() -> None:
    # 模拟多店平滑需求台阶变化（前 24 天日销 2，后续缓升至 6），近因加权应在全部门店优于 MA28
    def _shift_qty(off: int, _d: date, _st: str, _r: str, _sku: str) -> Decimal:
        if off < 20:
            return Decimal("2")
        if off < 35:
            return Decimal("4")
        return Decimal("6")

    obs = _make_daily_series(
        date(2026, 9, 1),
        63,
        stores=[("ST-1", "terminal"), ("ST-2", "terminal"), ("ST-3", "terminal")],
        skus=["SKU-1", "SKU-2"],
        qty_fn=_shift_qty,
    )
    rep = run_erp_rolling_backtest("tenant-shift", obs, train_window_days=28, horizon_days=7)
    assert rep.gate_status == "passed"
    ma28 = rep.strategy_by_id("ma28_baseline")
    ma14 = rep.strategy_by_id("ma14_baseline")
    ewma = rep.strategy_by_id("ewma_hl7_shadow")
    assert ma28 is not None
    assert ma14 is not None
    assert ewma is not None
    assert ma28.wmape is not None
    assert ma14.wmape is not None
    assert ewma.wmape is not None
    assert ma14.wmape < ma28.wmape
    assert ewma.wmape < ma28.wmape
    assert ma14.store_win_ratio == "3/3"
    assert ewma.store_win_ratio == "3/3"
    assert rep.recommended_shadow_strategy_id in (
        "ma14_baseline",
        "ewma_hl7_shadow",
        "ewma_winsor_ensemble_shadow",
    )


def test_weekend_archetype_multiplier_flips_direction_between_store_types() -> None:
    # 住宅门店周末 1.5x，办公门店周末 0.6x；用非整周评估窗(horizon=5)验证分类型周末系数生效
    def _wknd_qty(_off: int, d: date, _st: str, role: str, _sku: str) -> Decimal:
        is_wknd = d.weekday() >= 5
        if role == "terminal":
            return Decimal("15") if is_wknd else Decimal("10")
        return Decimal("6") if is_wknd else Decimal("10")

    obs = _make_daily_series(
        date(2026, 9, 1),
        60,
        stores=[
            ("ST-RES-1", "terminal"),
            ("ST-RES-2", "terminal"),
            ("ST-OFF-1", "sub_distributor"),
        ],
        skus=["SKU-1", "SKU-2"],
        qty_fn=_wknd_qty,
    )
    rep = run_erp_rolling_backtest(
        "tenant-wknd", obs, train_window_days=28, horizon_days=5, min_folds=3
    )
    assert rep.gate_status == "passed"
    ma14 = rep.strategy_by_id("ma14_baseline")
    wknd = rep.strategy_by_id("weekend_archetype_adjusted_shadow")
    assert ma14 is not None
    assert wknd is not None
    assert ma14.wmape is not None
    assert wknd.wmape is not None
    assert wknd.wmape < ma14.wmape
    assert wknd.store_win_ratio == "3/3"


def test_cost_three_state_gate_and_signed_negative_gross_profit() -> None:
    # 1) 缺成本行超 10% → 毛利强制为 None，绝不填 0 伪造高毛利
    obs_missing = _make_daily_series(
        date(2026, 9, 1),
        56,
        stores=[("ST-1", "terminal"), ("ST-2", "terminal")],
        skus=["SKU-1", "SKU-2", "SKU-3"],
        qty_fn=lambda _off, _d, _st, _r, _sku: Decimal("5"),
        unit_cost_cents=None,
    )
    rep_miss = run_erp_rolling_backtest("tenant-nocost", obs_missing)
    assert rep_miss.cost_coverage_ok is False
    assert rep_miss.cost_missing_ratio == Decimal("1.0000")
    for s in rep_miss.strategies:
        assert s.estimated_gross_profit_cents is None

    # 2) 有效成本但价格倒挂（售价 300 分 < 成本 450 分）→ 保留负毛利，绝不截断为 0
    obs_inv = _make_daily_series(
        date(2026, 9, 1),
        56,
        stores=[("ST-1", "terminal"), ("ST-2", "terminal")],
        skus=["SKU-1", "SKU-2", "SKU-3"],
        qty_fn=lambda _off, _d, _st, _r, _sku: Decimal("4"),
        unit_price_cents=300,
        unit_cost_cents=450,
    )
    rep_inv = run_erp_rolling_backtest("tenant-inv", obs_inv)
    assert rep_inv.cost_coverage_ok is True
    ma28 = rep_inv.strategy_by_id("ma28_baseline")
    assert ma28 is not None
    assert ma28.estimated_gross_profit_cents is not None
    assert ma28.estimated_gross_profit_cents < 0


def test_regime_break_spike_blocks_promotion() -> None:
    def _spike_qty(off: int, _d: date, st: str, _r: str, sku: str) -> Decimal:
        if off == 32 and st == "ST-1" and sku == "SKU-1":
            return Decimal("200")  # 单日清库异常尖峰
        return Decimal("3")

    obs = _make_daily_series(
        date(2026, 9, 1),
        56,
        stores=[("ST-1", "terminal"), ("ST-2", "terminal")],
        skus=["SKU-1", "SKU-2", "SKU-3"],
        qty_fn=_spike_qty,
    )
    rep = run_erp_rolling_backtest("tenant-spike", obs)
    assert rep.regime_break_detected is True
    assert any(flag.startswith("spike:") for flag in rep.regime_break_flags)
    assert rep.gate_status == "insufficient_data"

    # 桥接到飞轮四门禁时必须被门禁 1 拦截，绝不假通过
    reg = load_candidate_algorithm_proposals()
    pack = build_candidate_learning_pack_from_proposals(reg)
    bt_bridge = build_backtest_report_from_erp_rolling(rep)
    gate = evaluate_promotion_gate(
        pack,
        backtest_report=bt_bridge,
        regression_passed=True,
        approved_by="boss-1",
        approval_reason="尝试强推",
    )
    assert gate.promotion_status == "blocked_insufficient_data"
    assert gate.active_version == pack.source_version


def test_insufficient_history_returns_insufficient_data() -> None:
    obs = _make_daily_series(
        date(2026, 9, 1),
        20,
        stores=[("ST-1", "terminal")],
        skus=["SKU-1"],
        qty_fn=lambda _off, _d, _st, _r, _sku: Decimal("3"),
    )
    rep = run_erp_rolling_backtest("tenant-short", obs, train_window_days=28, horizon_days=7)
    assert rep.gate_status == "insufficient_data"
    assert len(rep.folds) == 0


def test_v02_candidate_proposals_yaml_hygiene_and_four_gate_lifecycle(tmp_path: Path) -> None:
    reg = load_candidate_algorithm_proposals()
    assert reg.hygiene_ok is True
    assert reg.hygiene_issues == ()
    assert reg.auto_applied is False
    assert reg.production_defaults_modified is False
    assert reg.status == "pending_human_promotion"
    assert len(reg.proposals) == 2
    assert {p.proposal_id for p in reg.proposals} == {
        "CAND-PROP-RECENCY-SMOOTHING-V02",
        "CAND-PROP-WEEKEND-BY-ARCHETYPE-V02",
    }
    assert len(reg.rejected_or_deferred_guardrails) == 5

    pack = build_candidate_learning_pack_from_proposals(reg)
    assert pack.auto_applied is False
    assert pack.status == "pending_human_promotion"
    assert pack.hygiene_ok is True
    assert all(
        c.usage == "hypothesis_only" and c.is_fact_override is False
        for c in pack.candidate_cases
    )

    # 1) 通过的 ERP 滚动回测走完四门禁：未签认待人审，签认后晋级并留存回滚锚点
    obs = _make_daily_series(
        date(2026, 9, 1),
        63,
        stores=[("ST-1", "terminal"), ("ST-2", "terminal"), ("ST-3", "terminal")],
        skus=["SKU-1", "SKU-2"],
        qty_fn=lambda off, _d, _st, _r, _sku: Decimal("2") if off < 22 else Decimal("5"),
    )
    erp_rep = run_erp_rolling_backtest("tenant-gate", obs, train_window_days=28, horizon_days=7)
    bt_bridge = build_backtest_report_from_erp_rolling(
        erp_rep, candidate_strategy_id="ewma_hl7_shadow"
    )
    assert bt_bridge.gate_status == "passed"

    g_pending = evaluate_promotion_gate(pack, backtest_report=bt_bridge, regression_passed=True)
    assert g_pending.promotion_status == "ready_for_human_approval"
    assert g_pending.active_version == "1.0.0"

    g_promoted = evaluate_promotion_gate(
        pack,
        backtest_report=bt_bridge,
        regression_passed=True,
        approved_by="boss-review",
        approval_reason="跨季复现与首客 ERP 历史滚动回测四门禁全过，批准灰度晋级",
    )
    assert g_promoted.promotion_status == "promoted_with_rollback_anchor"
    assert g_promoted.active_version == "1.1.0-shadow"
    assert g_promoted.rollback_to_version == "1.0.0"

    # 2) 红队测试：篡改提案文本为“统计显著”夸大表述必须触发卫生检查失败，门禁 3 拒绝晋级
    bad_yaml = tmp_path / "bad_overclaim_proposals.yaml"
    bad_yaml.write_text(
        """
schema_version: "1.0.0"
pack_id: "PACK-BAD"
source_report_ref: "TEST"
status: "pending_human_promotion"
auto_applied: false
production_defaults_modified: false
proposals:
  - proposal_id: "BAD-1"
    title: "统计显著跑赢基线"
    target_skill_id: "demand_smoothing_and_reorder"
    target_module: "shangmao.eval_v2.rolling_backtest"
    param_name: "demand_smoothing_policy"
    direction: "tighten"
    current_production_default: "ma28_baseline"
    proposed_default: "ma14_baseline"
    shadow_toggle: "ewma_hl7_shadow"
    evidence_scope: "c_end_single_season_prior"
    evidence_strength: "test"
    replication_required: true
    supporting_store_count: 7
    evidence_summary: "该模型在单季数据上统计显著优于基线。"
    caveats:
      - "测试用"
    rollout_plan: "测试用"
""",
        encoding="utf-8",
    )
    bad_reg = load_candidate_algorithm_proposals(bad_yaml)
    assert bad_reg.hygiene_ok is False
    bad_pack = build_candidate_learning_pack_from_proposals(bad_reg)
    g_rej = evaluate_promotion_gate(
        bad_pack,
        backtest_report=bt_bridge,
        regression_passed=True,
        approved_by="boss-review",
        approval_reason="测试拦截",
    )
    assert g_rej.promotion_status == "rejected"
    assert g_rej.gate_hygiene_ok is False


def test_channel_hot_counts_non_selling_peers_as_zero_and_portfolio_scope() -> None:
    # 3 家同类型终端：ST-2 卖 SKU-RARE（日均 6），ST-1 卖 3，ST-3 不卖 SKU-RARE（只卖 SKU-BASE）
    # 对 ST-1 而言，两位同行的全同行均值（未卖记0）应为 (6+0)/2 = 3/天，而非只算卖家的 6/天
    def _peer_qty(_off: int, _d: date, st: str, _role: str, sku: str) -> Decimal:
        if sku == "SKU-BASE":
            return Decimal("5")
        if st == "ST-1":
            return Decimal("3")
        if st == "ST-2":
            return Decimal("6")
        return Decimal("0")

    obs = _make_daily_series(
        date(2026, 9, 1),
        56,
        stores=[
            ("ST-1", "terminal"),
            ("ST-2", "terminal"),
            ("ST-3", "terminal"),
        ],
        skus=["SKU-BASE", "SKU-RARE"],
        qty_fn=_peer_qty,
    )
    rep_item = run_erp_rolling_backtest("tenant-peer", obs, metric_scope="item")
    ch_hot = rep_item.strategy_by_id("channel_hot_rank_baseline")
    assert ch_hot is not None
    assert ch_hot.wmape is not None
    # 对 ST-1 的 SKU-RARE 预测精确等于真实值 3/天（若错误地只算卖家会预测 6/天，误差翻倍）
    assert ch_hot.per_store_wmape["ST-1"] == "0.0000"

    rep_port = run_erp_rolling_backtest("tenant-peer", obs, metric_scope="portfolio")
    assert rep_port.metric_scope == "portfolio"
    assert rep_port.gate_status == "passed"
    assert rep_port.strategy_by_id("ma28_baseline") is not None


def test_mid_window_gap_triggers_regime_break_block() -> None:
    # 常态每日出单的账套中段出现连续 9 天全盘零单，必须检出 gap 结构断点并阻断晋级
    def _gap_qty(off: int, _d: date, _st: str, _r: str, _sku: str) -> Decimal:
        if 25 <= off <= 33:
            return Decimal("0")
        return Decimal("4")

    obs = _make_daily_series(
        date(2026, 9, 1),
        60,
        stores=[("ST-1", "terminal"), ("ST-2", "terminal")],
        skus=["SKU-1", "SKU-2"],
        qty_fn=_gap_qty,
    )
    rep = run_erp_rolling_backtest("tenant-gap", obs)
    assert rep.regime_break_detected is True
    assert any(flag.startswith("gap:") for flag in rep.regime_break_flags)
    assert rep.gate_status == "insufficient_data"
