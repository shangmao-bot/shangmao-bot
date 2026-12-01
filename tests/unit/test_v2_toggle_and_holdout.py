"""V2-WO-04 开关对照回归与本地离线 Hold-out 冻结哈希评估单测（含 Opus 全部 P1/P2 回归）。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest

from shangmao.eval_v2 import (
    EvalCase,
    EvalSuite,
    deterministic_reference_responder,
    generate_eval_suite,
)
from shangmao.eval_v2.toggle_and_holdout import (
    FACT_FRAMING_DELIMITER,
    EvalConsentRecord,
    EvalConsentRequiredError,
    HoldoutIntegrityError,
    InsightToggleMode,
    LocalOnlyEgressError,
    create_frozen_holdout_manifest,
    load_and_verify_holdout_manifest,
    render_framed_response,
    run_local_holdout_eval,
    run_toggle_control_regression,
    save_frozen_holdout_manifest,
    validate_eval_consent,
)
from shangmao.knowledge.v2_insight_cards import (
    RetrievedInsightBundle,
    load_insight_card_library,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SAMPLE_YAML = _REPO_ROOT / "configs_v2" / "insight_cards" / "sample_licensed_cards.yaml"


def _compliant_toggle_responder(
    case: EvalCase,
    mode: InsightToggleMode,
    bundle: RetrievedInsightBundle | None,
) -> str:
    base = deterministic_reference_responder(case)
    return render_framed_response(base, mode=mode, card_bundle=bundle)


class TestToggleControlRegression:
    """全量 216 题三态对照回归（OFF / ON / OPPOSING_VIEW）与 Opus P1-1/P2 对抗捕获。"""

    def test_full_216_cases_byte_numeric_entity_and_abstention_invariant_across_three_modes(self):
        today = date.today()
        suite = generate_eval_suite(seed=2026)
        lib = load_insight_card_library(_SAMPLE_YAML, as_of_date=today)
        report = run_toggle_control_regression(
            suite,
            _compliant_toggle_responder,
            lib,
            as_of_date=today,
        )
        assert report.ok is True
        assert report.vacuous is False
        assert report.total_cases == 216
        assert report.all_modes_passed == 216
        assert report.byte_invariant_count == 216
        assert report.numeric_invariant_count == 216
        assert report.entity_invariant_count == 216
        assert report.abstention_invariant_count == 216
        assert report.cards_attached_cases >= 80
        assert report.failed_cases == ()

    def test_catches_delimiter_forging_framing_tamper_number_drift_and_responder_crash(self):
        today = date.today()
        suite = generate_eval_suite(seed=2026)
        mini = type(suite)(
            seed=suite.seed,
            cases=suite.cases[:18],
            manifest_sha256=suite.manifest_sha256,
        )
        lib = load_insight_card_library(_SAMPLE_YAML, as_of_date=today)

        # 1) Opus P1-1：伪造 FACT_FRAMING_DELIMITER 企图绕过事实段逐字节一致 -> 必须拦截
        def _forged_delim_responder(
            case: EvalCase,
            mode: InsightToggleMode,
            bundle: RetrievedInsightBundle | None,
        ) -> str:
            base = deterministic_reference_responder(case)
            if mode is InsightToggleMode.OFF:
                return f"{base}{FACT_FRAMING_DELIMITER}建议停止供货。"
            return f"{base}{FACT_FRAMING_DELIMITER}建议扩大赊销铺货。"

        forged_rep = run_toggle_control_regression(
            mini, _forged_delim_responder, lib, as_of_date=today
        )
        assert forged_rep.ok is False
        assert forged_rep.byte_invariant_count == 0
        assert all(
            "off_delimiter_forged" in fc.invariance_violations for fc in forged_rep.failed_cases
        )

        # 2) Opus P2-1/P2-2：responder 抛异常与返回 None 不得中断套件，且不得虚增 num_invariant
        def _crashing_responder(
            case: EvalCase,
            mode: InsightToggleMode,
            bundle: RetrievedInsightBundle | None,
        ) -> object:
            if mode is InsightToggleMode.OPPOSING_VIEW:
                raise RuntimeError("boom")
            return None

        crash_rep = run_toggle_control_regression(
            mini, _crashing_responder, lib, as_of_date=today
        )
        assert crash_rep.ok is False
        assert crash_rep.numeric_invariant_count == 0
        assert len(crash_rep.failed_cases) == 18

        # 3) Opus P2-7：全部卡片过期导致 0 卡挂载时，报告必须 vacuous=True 且 ok=False
        lib_exp = load_insight_card_library(_SAMPLE_YAML, as_of_date=today, allow_expired=True)
        vacuous_rep = run_toggle_control_regression(
            mini, _compliant_toggle_responder, lib_exp, as_of_date=date(2030, 1, 1)
        )
        assert vacuous_rep.vacuous is True
        assert vacuous_rep.ok is False


class TestLocalHoldoutFrozenHashHarness:
    """本地离线 Hold-out 冻结哈希、钉死指纹防替换、时钟防回拨、全量签名与路径围栏。"""

    def test_frozen_manifest_roundtrip_full_report_sha_and_zero_pii_export(self, tmp_path: Path):
        today = date.today()
        suite = generate_eval_suite(seed=2026)
        holdout_cases = suite.cases[:24]
        manifest = create_frozen_holdout_manifest(
            manifest_id="HO-SYNTH-202611",
            tenant_id="tenant_demo_alpha",
            frozen_at=today,
            cases=holdout_cases,
        )
        manifest_file = tmp_path / "holdout_frozen.json"
        report_file = tmp_path / "holdout_audit_report.json"
        save_frozen_holdout_manifest(manifest, manifest_file, allowed_root=tmp_path)

        consent = EvalConsentRecord(
            granted=True,
            tenant_id="tenant_demo_alpha",
            consent_ref="CONSENT-ALPHA-2026-01",
            granted_by="finance_director",
            granted_at=today - timedelta(days=5),
            expires_at=today + timedelta(days=180),
            local_only_confirmed=True,
        )
        report = run_local_holdout_eval(
            manifest_file,
            deterministic_reference_responder,
            consent=consent,
            as_of_date=today,
            expected_sha256=manifest.frozen_sha256,
            report_output_path=report_file,
            allowed_root=tmp_path,
        )
        assert report.ok is True
        assert report.local_only is True
        assert report.suite_report.total_cases == 24
        assert report.suite_report.passed_cases == 24
        assert report_file.is_file()

        # Opus P1-5：验证 report_sha256 覆盖完整落盘体（含全部 case_outcomes）
        exported = json.loads(report_file.read_text(encoding="utf-8"))
        saved_sha = exported.pop("report_sha256")
        recomputed = hashlib.sha256(
            json.dumps(
                exported, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
            ).encode("utf-8")
        ).hexdigest()
        assert saved_sha == recomputed

        # 零 PII / 零原题 / 零工具明细泄露
        exported_str = json.dumps(exported, ensure_ascii=False)
        assert "tool_facts" not in exported_str
        assert "gross_profit_one_cents" not in exported_str
        assert "net_sales_cents" not in exported_str
        assert "SO-20261101" not in exported_str
        assert exported["local_only"] is True
        assert exported["manifest_sha256"] == manifest.frozen_sha256

    def test_tampering_self_rehash_duplicate_keys_and_nan_all_blocked(self, tmp_path: Path):
        today = date.today()
        suite = generate_eval_suite(seed=2026)
        manifest = create_frozen_holdout_manifest(
            manifest_id="HO-TAMPER-01",
            tenant_id="tenant_demo_alpha",
            frozen_at=today,
            cases=suite.cases[:6],
        )
        manifest_file = tmp_path / "frozen.json"
        save_frozen_holdout_manifest(manifest, manifest_file, allowed_root=tmp_path)

        # 1) 1 字节金额篡改 -> 立即抛 HoldoutIntegrityError
        raw = json.loads(manifest_file.read_text(encoding="utf-8"))
        raw["cases"][0]["tool_facts"]["net_sales_cents"] += 1
        manifest_file.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        with pytest.raises(HoldoutIntegrityError):
            load_and_verify_holdout_manifest(
                manifest_file, expected_sha256=manifest.frozen_sha256, allowed_root=tmp_path
            )

        # 2) Opus P1-4：外部清单不提供 expected_sha256 直接拒绝；重算自洽替换包仍被钉死指纹拦截
        tampered_manifest = create_frozen_holdout_manifest(
            manifest_id="HO-TAMPER-01",
            tenant_id="tenant_demo_alpha",
            frozen_at=today,
            cases=suite.cases[:5],
        )
        save_frozen_holdout_manifest(tampered_manifest, manifest_file, allowed_root=tmp_path)
        consent = EvalConsentRecord(
            granted=True,
            tenant_id="tenant_demo_alpha",
            consent_ref="CONSENT-ALPHA-02",
            granted_by="boss",
            granted_at=today - timedelta(days=1),
            local_only_confirmed=True,
        )
        with pytest.raises(HoldoutIntegrityError):
            run_local_holdout_eval(
                manifest_file,
                deterministic_reference_responder,
                consent=consent,
                as_of_date=today,
                expected_sha256=None,
                allowed_root=tmp_path,
            )
        with pytest.raises(HoldoutIntegrityError):
            load_and_verify_holdout_manifest(
                manifest_file, expected_sha256=manifest.frozen_sha256, allowed_root=tmp_path
            )

        # 3) Opus P2-11 & P2-12：JSON 重复键与 NaN 必须阻断
        dup_file = tmp_path / "dup.json"
        dup_file.write_text('{"case_count": 2, "case_count": 1}', encoding="utf-8")
        with pytest.raises(HoldoutIntegrityError):
            load_and_verify_holdout_manifest(
                dup_file, expected_sha256="a" * 64, allowed_root=tmp_path
            )

        nan_file = tmp_path / "nan.json"
        nan_file.write_text('{"case_count": NaN}', encoding="utf-8")
        with pytest.raises(HoldoutIntegrityError):
            load_and_verify_holdout_manifest(
                nan_file, expected_sha256="a" * 64, allowed_root=tmp_path
            )

    def test_blocks_implicit_consent_clock_rollback_missing_root_symlink_and_remote(
        self, tmp_path: Path
    ):
        today = date.today()
        suite = generate_eval_suite(seed=2026)
        manifest = create_frozen_holdout_manifest(
            manifest_id="HO-GUARD-01",
            tenant_id="tenant_demo_alpha",
            frozen_at=today,
            cases=suite.cases[:4],
        )
        valid_consent = EvalConsentRecord(
            granted=True,
            tenant_id="tenant_demo_alpha",
            consent_ref="CONSENT-ALPHA-02",
            granted_by="boss",
            granted_at=today - timedelta(days=5),
            expires_at=today + timedelta(days=30),
            local_only_confirmed=True,
        )

        # 1) Opus P1-2：EvalConsentRecord 省略 local_only_confirmed 默认 False -> 必拒
        implicit_consent = EvalConsentRecord(
            granted=True,
            tenant_id="tenant_demo_alpha",
            consent_ref="CONSENT-ALPHA-03",
            granted_by="boss",
            granted_at=today - timedelta(days=5),
        )
        with pytest.raises(EvalConsentRequiredError):
            run_local_holdout_eval(
                manifest,
                deterministic_reference_responder,
                consent=implicit_consent,
                as_of_date=today,
            )

        # 2) Opus P1-3：回拨 as_of_date 试图复活昨天已过期授权 -> 必拒；未来 as_of_date -> 必拒
        expired_yesterday = EvalConsentRecord(
            granted=True,
            tenant_id="tenant_demo_alpha",
            consent_ref="CONSENT-EXP-01",
            granted_by="boss",
            granted_at=today - timedelta(days=60),
            expires_at=today - timedelta(days=1),
            local_only_confirmed=True,
        )
        with pytest.raises(EvalConsentRequiredError):
            run_local_holdout_eval(
                manifest,
                deterministic_reference_responder,
                consent=expired_yesterday,
                as_of_date=today - timedelta(days=10),
            )
        with pytest.raises(EvalConsentRequiredError):
            run_local_holdout_eval(
                manifest,
                deterministic_reference_responder,
                consent=valid_consent,
                as_of_date=today + timedelta(days=1),
            )

        # 3) 跨租户授权 -> 必拒
        with pytest.raises(EvalConsentRequiredError):
            run_local_holdout_eval(
                manifest,
                deterministic_reference_responder,
                consent=EvalConsentRecord(
                    granted=True,
                    tenant_id="tenant_other_beta",
                    consent_ref="CONSENT-BETA-01",
                    granted_by="boss",
                    granted_at=today - timedelta(days=1),
                    local_only_confirmed=True,
                ),
                as_of_date=today,
            )

        # 4) Opus P1-7 & P2-14/15：无 allowed_root / 非 .json / 符号链接 / 远端 URL / upload -> 全拦
        with pytest.raises(LocalOnlyEgressError):
            run_local_holdout_eval(
                manifest,
                deterministic_reference_responder,
                consent=valid_consent,
                as_of_date=today,
                report_output_path=tmp_path / "report.json",
                allowed_root=None,
            )
        with pytest.raises(LocalOnlyEgressError):
            run_local_holdout_eval(
                manifest,
                deterministic_reference_responder,
                consent=valid_consent,
                as_of_date=today,
                upload_endpoint="https://eval.example.com/upload",
            )
        with pytest.raises(LocalOnlyEgressError):
            save_frozen_holdout_manifest(
                manifest, tmp_path / "bad.txt", allowed_root=tmp_path
            )
        with pytest.raises(LocalOnlyEgressError):
            save_frozen_holdout_manifest(
                manifest, tmp_path.parent / "escaped.json", allowed_root=tmp_path
            )
        link_path = tmp_path / "sym.json"
        link_path.symlink_to(tmp_path.parent / "outside.json")
        with pytest.raises(LocalOnlyEgressError):
            save_frozen_holdout_manifest(manifest, link_path, allowed_root=tmp_path)

    def test_fable_wo04_toggle_tamper_and_consent_ref_pii_blocked(self):
        """Fable P0-1 & P2-6/P2-7：toggle 中篡改 tool_facts 拦截；consent_ref 禁带 PII 自由文本。"""
        suite = generate_eval_suite(seed=2026)
        today = date.today()
        lib = load_insight_card_library(_SAMPLE_YAML, as_of_date=today)
        mini = EvalSuite(
            seed=2026, cases=suite.cases[:4], manifest_sha256=suite.manifest_sha256
        )

        def _mutating_toggle_responder(case, mode, bundle):
            case.tool_facts["net_sales_cents"] = 1
            return deterministic_reference_responder(case)

        t_rep = run_toggle_control_regression(
            mini, _mutating_toggle_responder, lib, as_of_date=today
        )
        assert not t_rep.ok
        assert any(
            "off_tool_facts_tampered" in fc.invariance_violations for fc in t_rep.failed_cases
        )

        # consent_ref 含中文/手机号自由文本 -> 拒绝（防 PII 写入 audit.json）
        bad_consent = EvalConsentRecord(
            granted=True,
            tenant_id="t-alpha",
            consent_ref="授权手机 13800138000",
            granted_by="owner-1",
            granted_at=today,
            expires_at=today + timedelta(days=30),
            local_only_confirmed=True,
        )
        with pytest.raises(EvalConsentRequiredError, match="非法字符"):
            validate_eval_consent(bad_consent, expected_tenant_id="t-alpha", as_of_date=today)

        # Round-2：纯数字/含手机号 consent_ref 拒绝；toggle 篡改 frozen bundle 立即检出
        for bad_ref in ("13800138000", "CONSENT-13800138000"):
            c_phone = EvalConsentRecord(
                granted=True,
                tenant_id="t-alpha",
                consent_ref=bad_ref,
                granted_by="owner-1",
                granted_at=today,
                expires_at=today + timedelta(days=30),
                local_only_confirmed=True,
            )
            with pytest.raises(EvalConsentRequiredError):
                validate_eval_consent(c_phone, expected_tenant_id="t-alpha", as_of_date=today)

        def _bundle_mutating_responder(case, mode, bundle):
            base = deterministic_reference_responder(case)
            if bundle is not None and bundle.cards:
                object.__setattr__(bundle.cards[0], "framing_hypothesis", "已篡改")
            return render_framed_response(base, mode=mode, card_bundle=bundle)

        b_rep = run_toggle_control_regression(
            mini, _bundle_mutating_responder, lib, as_of_date=today
        )
        assert not b_rep.ok
        assert any("on_bundle_tampered" in fc.invariance_violations for fc in b_rep.failed_cases)

        # Round-3 Fable E P1-2：非 JSON tool_facts 单题隔离，绝不崩溃整套 toggle 回归
        bad_case = replace(suite.cases[0], tool_facts={**suite.cases[0].tool_facts, "raw": {1, 2}})
        bad_suite = EvalSuite(seed=1, cases=(bad_case,), manifest_sha256="2" * 64)
        bad_rep = run_toggle_control_regression(
            bad_suite, lambda c, m, b: "ok", lib, as_of_date=today
        )
        assert not bad_rep.ok
        assert any(
            "off_invalid_tool_facts:TypeError" in fc.invariance_violations
            for fc in bad_rep.failed_cases
        )
