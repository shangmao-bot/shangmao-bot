"""预测正确不能代替行动结果，演示界面不宣称跑过自动回归。"""

import ast
from datetime import date
from pathlib import Path

import pytest

from shangmao.diagnosis.flywheel import (
    TimeSplitBacktestItem,
    run_flywheel_demo,
    run_time_split_backtest,
)

SKILL = "apparent_churn_hidden_blocker"
CUT = date(2026, 9, 15)


def _items():
    return [
        TimeSplitBacktestItem(
            item_id=str(i),
            observation_date=date(2026, 9, 1),
            outcome_date=date(2026, 10, 1),
            ground_truth_fault_stage="ar_lock",
            ground_truth_should_act=True,
            baseline_fault_stage="ar_lock",
            baseline_acted=True,
            candidate_fault_stage="ar_lock",
            candidate_acted=True,
            candidate_outcome_improved=False,
        )
        for i in range(5)
    ]


def test_hit_is_not_improvement():
    r = run_time_split_backtest(SKILL, _items(), cutoff_date=CUT)
    assert r.baseline_metrics.action_effectiveness is None, (
        r.baseline_metrics.action_effectiveness,
        r.candidate_metrics.action_effectiveness,
        r.reasons,
    )
    assert r.candidate_metrics.action_effectiveness is None
    assert r.to_dict()["action_comparison"] == "not_comparable"
    assert r.gate_status == "passed"
    assert "经营改善未验证" in "".join(r.reasons)


def test_demo_does_not_claim_independent_suite():
    result = run_flywheel_demo()["promotion_gate"]
    assert result["gate_regression_ok"] is None, result["reasons"]
    assert result["regression_status"] == "not_run"


def test_no_hard_coded_passing_result_in_application():
    root = Path(__file__).resolve().parents[2] / "src" / "shangmao"
    constants: list[tuple[str, int]] = []
    for p in sorted(root.rglob("*.py")):
        code = p.read_text(encoding="utf-8")
        if "regression_passed" not in code:
            continue
        constants.extend(
            (p.name, node.lineno)
            for node in ast.walk(ast.parse(code))
            if (
                isinstance(node, ast.keyword)
                and node.arg == "regression_passed"
                and isinstance(node.value, ast.Constant)
                and node.value.value is True
            )
        )
    assert constants == []


@pytest.mark.parametrize(
    ("baseline", "candidate"), [(True, True), (False, False), (True, False), (False, True)]
)
@pytest.mark.parametrize("required", [False, True])
def test_same_denom_and_observed_effects(baseline, candidate, required):
    from dataclasses import replace
    from decimal import Decimal

    items = [
        replace(i, baseline_outcome_improved=baseline, candidate_outcome_improved=candidate)
        for i in _items()
    ]
    r = run_time_split_backtest(
        SKILL, items, cutoff_date=CUT, require_action_effectiveness=required
    )
    assert r.action_comparison == "comparable"
    for metrics, outcome in [(r.baseline_metrics, baseline), (r.candidate_metrics, candidate)]:
        assert (
            metrics.acted_count == metrics.observed_outcome_count == metrics.effect_denominator == 5
        )
        assert metrics.improved_count == 5 * int(outcome)
        assert metrics.fault_precision == Decimal(1)
        assert metrics.action_effectiveness == Decimal(int(outcome))
    assert r.gate_status == ("failed" if required and baseline and not candidate else "passed")
    if not required:
        assert "预测口径不退化，经营改善未验证" in r.reasons
    if baseline and not candidate:
        assert "改善数低于基线" in "".join(r.reasons)


@pytest.mark.parametrize(
    "cause",
    [
        "zero",
        "unknown",
        "only_candidate",
        "only_baseline",
        "one_missing",
        "not_due",
        "partial_future",
        "unpaired_actions",
        "never_executed",
    ],
)
@pytest.mark.parametrize("required", [False, True])
def test_incomplete_pairs_never_create_an_effect_rate(cause, required):
    from dataclasses import replace

    items = [
        replace(i, baseline_outcome_improved=True, candidate_outcome_improved=True)
        for i in _items()
    ]
    as_of = date(2026, 10, 1)
    if cause == "zero":
        items = [replace(i, baseline_acted=False, candidate_acted=False) for i in items]
    if cause in ("unknown", "only_candidate"):
        items = [replace(i, baseline_outcome_improved=None) for i in items]
    if cause in ("unknown", "only_baseline"):
        items = [replace(i, candidate_outcome_improved=None) for i in items]
    if cause == "one_missing":
        items[-1] = replace(items[-1], candidate_outcome_improved=None)
    if cause == "not_due":
        as_of = date(2026, 9, 30)
    if cause == "partial_future":
        items[-1] = replace(items[-1], outcome_date=date(2026, 10, 2))
    if cause == "unpaired_actions":
        items[0] = replace(items[0], baseline_acted=False)
        items[1] = replace(items[1], candidate_acted=False)
    if cause == "never_executed":
        items = [
            replace(i, baseline_action_taken=False, candidate_action_taken=False) for i in items
        ]
    r = run_time_split_backtest(
        SKILL, items, cutoff_date=CUT, as_of_date=as_of, require_action_effectiveness=required
    )
    assert r.action_comparison == "not_comparable"
    pending = {"partial_future": 1, "not_due": 5}.get(cause, 0)
    assert (r.pending_outcome_count, r.sample_count) == (pending, 5 - pending)
    assert r.gate_status == ("insufficient_data" if required or pending else "passed")
    for m in (r.baseline_metrics, r.candidate_metrics):
        assert m.action_effectiveness is None
        assert m.effect_denominator == 0
        assert 0 <= m.improved_count <= m.observed_outcome_count <= m.acted_count <= 5 - pending
    if cause == "one_missing":
        assert r.candidate_metrics.observed_outcome_count == 4
        assert r.baseline_metrics.observed_outcome_count == 5
    if cause == "unpaired_actions":
        assert r.candidate_metrics.acted_count == r.baseline_metrics.acted_count == 4
    if cause in ("never_executed", "zero"):
        assert r.baseline_metrics.acted_count == r.candidate_metrics.acted_count == 0


def test_rolling_strategy_accuracy_never_becomes_action_effectiveness():
    from decimal import Decimal

    from shangmao.diagnosis.flywheel import (
        build_backtest_report_from_erp_rolling,
        build_candidate_learning_pack_from_proposals,
        evaluate_promotion_gate,
        load_candidate_algorithm_proposals,
    )
    from tests.unit.test_rolling_backtest_and_proposals import (
        _make_daily_series,
        run_erp_rolling_backtest,
    )

    obs = _make_daily_series(
        date(2026, 9, 1),
        63,
        stores=[("ST-1", "terminal"), ("ST-2", "terminal"), ("ST-3", "terminal")],
        skus=["A", "B"],
        qty_fn=lambda off, *_: Decimal("2") if off < 22 else Decimal("5"),
    )
    erp = run_erp_rolling_backtest("synthetic", obs, train_window_days=28, horizon_days=7)
    report = build_backtest_report_from_erp_rolling(erp, candidate_strategy_id="ewma_hl7_shadow")
    assert report.gate_status == "passed"
    assert report.action_comparison == "not_comparable"
    assert "经营改善未验证" in "".join(report.reasons)
    for side in (report.baseline_metrics, report.candidate_metrics):
        assert side.fault_precision is not None
        assert side.action_effectiveness is None
        assert not side.acted_count
        assert not side.effect_denominator
    pack = build_candidate_learning_pack_from_proposals(load_candidate_algorithm_proposals())
    for legacy in (None, False, True):
        result = evaluate_promotion_gate(pack, backtest_report=report, regression_passed=legacy)
        assert result.gate_regression_ok is (False if legacy is False else None)
        assert (
            result.regression_status
            == {None: "not_run", False: "reported_failure", True: "reported_unverified"}[legacy]
        )
        assert not result.gate_human_signoff_ok
        assert result.active_version == pack.source_version
        assert result.promotion_status == (
            "rejected" if legacy is False else "ready_for_human_approval"
        )
