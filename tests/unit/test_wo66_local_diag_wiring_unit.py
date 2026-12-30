"""WO-66 端侧 V3.1 纯本地诊断引擎接通业务链路单元测试（零云端、零算账、100% 静默回退）。"""

from __future__ import annotations

import hashlib
import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from shangmao.api.alert_radar import _NON_FINANCE_DIAG_LEAK_RE
from shangmao.auth.viewer import ALL_ROLES, contains_sensitive_keys
from shangmao.diagnosis import (
    CaseGrain,
    HiddenChurnCaseInput,
    diagnose_apparent_churn_hidden_blocker,
    load_local_diag_client,
    render_report_for_role,
    verdict_label_zh_for_role,
)
from shangmao.diagnosis.local_diag_model import (
    _TABULAR_RUNNER_CACHE,
    PROMPT_SPEC_SHA256,
    LocalDiagLabelResult,
)
from shangmao.eval_v2.fluff_lint import lint_media_fluff
from shangmao.llm.verifier import verify_text

pytestmark = pytest.mark.unit


def _build_test_v31_bundle(config_root: Path, *, deployment_scope: str = "production") -> Path:
    bdir = config_root / "models" / "zhuoke-diag-v3.1-hybrid"
    bdir.mkdir(parents=True, exist_ok=True)
    feat_names = [
        "t0_order_freq",
        "silence_to_interval_ratio",
        "last_order_to_median_ratio",
        "t0_h2_vs_h1_sales_ratio",
    ]
    head_spec: dict[str, Any] = {
        "feature_names": feat_names,
        "drop_or_stop": {
            "blend_lr_weight": 0.6,
            "logreg": {
                "impute_median": [0.5, 0.5, 0.5, 0.5],
                "scaler_mean": [0.5, 0.5, 0.5, 0.5],
                "scaler_scale": [0.25, 0.25, 0.25, 0.25],
                "coef": [-0.8, 1.2, -0.5, -2.4],
                "intercept": -0.6,
            },
            "gbdt": {
                "baseline_prediction": -0.8,
                "trees": [
                    [
                        {
                            "is_leaf": False,
                            "feature": 3,
                            "num_threshold": 0.35,
                            "missing_go_to_left": False,
                            "left": 1,
                            "right": 2,
                            "value": 0.0,
                        },
                        {
                            "is_leaf": True,
                            "feature": 0,
                            "num_threshold": 0.0,
                            "missing_go_to_left": False,
                            "left": 0,
                            "right": 0,
                            "value": 1.1,
                        },
                        {
                            "is_leaf": True,
                            "feature": 0,
                            "num_threshold": 0.0,
                            "missing_go_to_left": False,
                            "left": 0,
                            "right": 0,
                            "value": -0.6,
                        },
                    ]
                ],
            },
        },
        "silent_stop": {
            "blend_lr_weight": 0.6,
            "logreg": {
                "impute_median": [0.5, 0.5, 0.5, 0.5],
                "scaler_mean": [0.5, 0.5, 0.5, 0.5],
                "scaler_scale": [0.25, 0.25, 0.25, 0.25],
                "coef": [-0.8, 2.2, -0.6, -0.8],
                "intercept": -1.8,
            },
            "gbdt": {
                "baseline_prediction": -2.0,
                "trees": [
                    [
                        {
                            "is_leaf": False,
                            "feature": 1,
                            "num_threshold": 0.80,
                            "missing_go_to_left": True,
                            "left": 1,
                            "right": 2,
                            "value": 0.0,
                        },
                        {
                            "is_leaf": True,
                            "feature": 0,
                            "num_threshold": 0.0,
                            "missing_go_to_left": False,
                            "left": 0,
                            "right": 0,
                            "value": -0.8,
                        },
                        {
                            "is_leaf": True,
                            "feature": 0,
                            "num_threshold": 0.0,
                            "missing_go_to_left": False,
                            "left": 0,
                            "right": 0,
                            "value": 1.9,
                        },
                    ]
                ],
            },
        },
    }
    tab_doc = {
        "schema_version": "zhuoke-tabular-risk.v3.1",
        "model_version": "v3.1.0",
        "thresholds": {
            "tau_drop": 0.30,
            "tau_true_churn": 0.12,
            "tau_false_churn_stop": 0.25,
        },
        "reference_knots": {
            "t0_order_freq": [2.0, 3.0, 4.0, 6.0, 8.0, 12.0],
            "silence_to_interval_ratio": [0.3, 0.7, 1.0, 1.4, 1.8, 3.0],
            "last_order_to_median_ratio": [0.5, 0.8, 1.0, 1.2, 1.6, 2.5],
            "t0_h2_vs_h1_sales_ratio": [0.1, 0.3, 0.6, 1.0, 1.3, 2.0],
        },
        "heads": {
            "legacy6": head_spec,
            "sales9": head_spec,
            "canonical11": head_spec,
            "full22": head_spec,
        },
    }
    raw = json.dumps(tab_doc).encode("utf-8")
    (bdir / "tabular_risk_v3_1.json").write_bytes(raw)
    manifest = {
        "bundle_format": "zhuoke-diag-v3.1-hybrid",
        "deployment_scope": deployment_scope,
        "model_id": "zhuoke-diag-v3.1-hybrid",
        "model_version": "v3.1.0",
        "schema_version": "3.1.0",
        "prompt_spec_sha256": PROMPT_SPEC_SHA256,
        "tabular_artifact": {
            "file": "tabular_risk_v3_1.json",
            "bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
        },
        "eval_summary": {
            "promote_v3": deployment_scope == "production",
            "eval_report_sha256": "e" * 64,
        },
    }
    (bdir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return bdir


def _sample_grain() -> CaseGrain:
    return CaseGrain(
        store_canonical_key="cust:ST-V31",
        store_display_name="南区样板便利店",
        canonical_sku="PORTFOLIO-ALL",
        pack_key="pack:PORTFOLIO-ALL:store",
        sku_display_name="门店全品组合",
        category="全品类",
        channel="erp_b2b_terminal",
        channel_pattern="b2b_wholesale_supply",
        window_start=date(2026, 6, 1),
        window_end=date(2026, 12, 1),
    )


def test_runner_hot_cache_and_env_resolution_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SMB_LOCAL_DIAG_MODEL_DIR", raising=False)
    monkeypatch.delenv("SMB_CONFIG_DIR", raising=False)
    monkeypatch.delenv("SHANGMAO_HOME", raising=False)

    # 1) Pytest isolation when no explicit config_dir / env var is provided
    iso_cli, iso_b, iso_reason = load_local_diag_client(None)
    assert iso_b is None
    assert iso_reason == "pytest_isolated_no_explicit_config_dir"
    assert (
        iso_cli.diagnose_one(
            "store_churn_diag", {"silence_to_interval_ratio": 2.5}, viewer_role="boss"
        ).source
        == "deterministic_fallback"
    )

    # 2) SHANGMAO_HOME (used by `smb --config-dir ... serve`) resolves V3.1 bundle & hits hot cache
    cfg_home = tmp_path / "dali_instance"
    bdir = _build_test_v31_bundle(cfg_home)
    monkeypatch.setenv("SHANGMAO_HOME", str(cfg_home))

    _TABULAR_RUNNER_CACHE.clear()
    c1, b1, r1 = load_local_diag_client(None)
    c2, b2, r2 = load_local_diag_client(None)
    assert r1 is None
    assert r2 is None
    assert b1 is not None
    assert b2 is not None
    assert c1._tabular_runner is not None
    assert c1._tabular_runner is c2._tabular_runner

    # 3) Mutating file on disk invalidates cache & fails closed on size/SHA mismatch
    (bdir / "tabular_risk_v3_1.json").write_bytes(b'{"tampered": true}')
    c3, b3, r3 = load_local_diag_client(None)
    assert b3 is None
    assert r3 == "tabular_size_mismatch"
    assert c3._tabular_runner is None


@pytest.mark.parametrize(
    ("v3_label", "days_since", "last_ratio", "exp_stage", "exp_status"),
    [
        ("EARLY_DRIFT_WARNING", 12, Decimal("0.85"), "reorder_gap_signal", "supported"),
        (
            "FALSE_CHURN_POST_STOCKING",
            17,
            Decimal("1.65"),
            "overstock_digest_check",
            "hold_no_action",
        ),
        ("TRUE_CHURN_HIGH_RISK", 28, Decimal("2.15"), "reorder_gap_signal", "supported"),
        ("ACTIVE_HEALTHY", 16, Decimal("1.05"), "none_detected", "hold_no_action"),
    ],
)
def test_v31_behavioral_branches_verifier_fluff_and_all_roles_clean(
    v3_label: str,
    days_since: int,
    last_ratio: Decimal,
    exp_stage: str,
    exp_status: str,
) -> None:
    grain = _sample_grain()
    action_map = {
        "ACTIVE_HEALTHY": "MAINTAIN_AND_CROSS_SELL",
        "FALSE_CHURN_POST_STOCKING": "HOLD_WAIT_DIGESTION_NO_DISTURB",
        "EARLY_DRIFT_WARNING": "ASSORTMENT_GAP_AND_PRICE_CHECK",
        "TRUE_CHURN_HIGH_RISK": "ONSITE_VISIT_COMPETITOR_CHECK",
    }
    for role in sorted(ALL_ROLES):
        v3_res = LocalDiagLabelResult(
            task_type="store_churn_diag",
            label=v3_label,
            recommended_action=action_map[v3_label],
            reason_codes=("post_stocking_digestion_lag",)
            if v3_label == "FALSE_CHURN_POST_STOCKING"
            else (),
            diagnosis_reason="多城城内分位风险校准判定当前补货节奏处于目标分诊区间。",
            lowest_cost_check="优先电话或顺路轻回访核对主品在架排面与补货安排。",
            source="local_model",
            model_version="v3.1.0",
            fallback_reason=None,
            latency_ms=0.061,
        )
        rep = diagnose_apparent_churn_hidden_blocker(
            HiddenChurnCaseInput(
                case_id=f"CASE-{v3_label}-{role}",
                grain=grain,
                historical_order_count=8,
                median_gap_days=Decimal("10.0"),
                days_since_last_order=days_since,
                last_order_vs_median_ratio=last_ratio,
                ar_balance_cents=0,
                credit_limit_cents=200_000,
                recent_return_count=0,
                recent_return_cents=0,
                local_model_result=v3_res,
            ),
            role=role,
            overdue_gap_multiplier=Decimal("1.5"),
        )
        assert rep.current_judgment.fault_stage == exp_stage
        assert rep.current_judgment.status == exp_status
        assert rep.model_binding == "local_diag_v3_1:v3.1.0"
        assert rep.local_model_diagnosis is not None
        assert rep.local_model_diagnosis["label"] == v3_label
        assert rep.local_model_diagnosis["verdict_label_zh"] == verdict_label_zh_for_role(
            v3_label, viewer_role=role
        )

        # Verifier 2.0 & Fluff Lint strict pass on rendered 5-section summary
        summary_txt = rep.render_verified_summary_text()
        facts = rep.to_verifier_facts()
        ver = verify_text(summary_txt, [facts])
        assert ver.ok, f"Verifier failed on {v3_label}/{role}: {ver.unverified}"
        fluff = lint_media_fluff(summary_txt, tool_facts=facts)
        assert fluff.ok, f"Fluff lint failed on {v3_label}/{role}: {fluff.violations}"

        # Role scrubbing & Alert Radar non-finance regex check
        rendered = render_report_for_role(rep, role)
        assert contains_sensitive_keys(rendered, role) == []
        if role not in {"boss", "finance", "admin"}:
            assert not _NON_FINANCE_DIAG_LEAK_RE.search(rendered["current_judgment"]["headline"])
            assert not _NON_FINANCE_DIAG_LEAK_RE.search(rendered["priority_action"]["label"])
            assert not _NON_FINANCE_DIAG_LEAK_RE.search(
                rendered["local_model_diagnosis"]["verdict_label_zh"]
            )


def test_accounting_precedence_and_shadow_mode_preserved() -> None:
    grain = _sample_grain()
    v3_healthy = LocalDiagLabelResult(
        task_type="store_churn_diag",
        label="FALSE_CHURN_POST_STOCKING",
        recommended_action="HOLD_WAIT_DIGESTION_NO_DISTURB",
        reason_codes=("post_stocking_digestion_lag",),
        diagnosis_reason="末单批量偏大。",
        lowest_cost_check="消化期末确认余量。",
        source="local_model",
        model_version="v3.1.0",
        fallback_reason=None,
        latency_ms=0.05,
    )
    # Hard AR credit lock ALWAYS overrides behavioral stocking prediction
    rep_ar = diagnose_apparent_churn_hidden_blocker(
        HiddenChurnCaseInput(
            case_id="CASE-AR-WINS",
            grain=grain,
            historical_order_count=6,
            median_gap_days=Decimal("10.0"),
            days_since_last_order=22,
            last_order_vs_median_ratio=Decimal("1.80"),
            ar_balance_cents=500_000,
            credit_limit_cents=300_000,
            recent_return_count=0,
            local_model_result=v3_healthy,
        ),
        role="boss",
    )
    assert rep_ar.current_judgment.fault_stage == "ar_lock_check"
    assert rep_ar.local_model_diagnosis is not None

    # Shadow mode records telemetry without changing deterministic primary verdict
    v3_shadow = LocalDiagLabelResult(
        task_type="store_churn_diag",
        label="EARLY_DRIFT_WARNING",
        recommended_action="ASSORTMENT_GAP_AND_PRICE_CHECK",
        reason_codes=(),
        diagnosis_reason="影子模式早期衰减记录。",
        lowest_cost_check="顺访排查。",
        source="local_model_shadow",
        model_version="v3.1.0-rc",
        fallback_reason=None,
        latency_ms=0.05,
    )
    rep_sh = diagnose_apparent_churn_hidden_blocker(
        HiddenChurnCaseInput(
            case_id="CASE-SHADOW",
            grain=grain,
            historical_order_count=6,
            median_gap_days=Decimal("10.0"),
            days_since_last_order=11,
            last_order_vs_median_ratio=Decimal("1.00"),
            local_model_result=v3_shadow,
        ),
        role="boss",
    )
    assert rep_sh.current_judgment.fault_stage == "none_detected"
    assert rep_sh.model_binding == "local_diag_v3_1_shadow:v3.1.0-rc"
    assert rep_sh.local_model_diagnosis is not None
    assert rep_sh.local_model_diagnosis["source"] == "local_model_shadow"
