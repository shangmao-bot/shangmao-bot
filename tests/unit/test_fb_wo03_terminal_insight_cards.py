"""FB-WO-03 脱敏终端动销先验洞见卡库、证据边界门禁与 216 题三态开关对照回归单测。

验证点：
1. terminal_retail_prior_cards_v1.yaml 全量 6 张卡通过白名单、授权、脱敏、去数字与零废话校验；
2. 每张卡均显式标注 source_scope="终端零售多店离线先验参考，非本公司实绩"、applicable_boundary、
   effect_size、evidence_level、failure_conditions 与 review_by_date；
3. 独立跑通与合并 sample_licensed_cards.yaml 后的全量 216 题 OFF / ON / OPPOSING_VIEW 开关回归：
   事实段字节 100% 恒等、数字/实体/拒答 100% 不漂移、非空挂载（vacuous=False）；
4. 业务员角色严格隔离：含毛利/授信/成本框架的先验卡绝不对 sales 召回；
5. 红队拦截：缺 source_scope、非法 evidence_level、先验卡出现“统计显著”夸大、
   新字段夹带数字/敏感词均 fail-closed 抛 InsightCardValidationError；
6. CLI `smb v2 validate-cards --insight-file ...` 直接通过校验。
"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from shangmao.cli import main as cli_main
from shangmao.eval_v2 import (
    EvalCase,
    deterministic_reference_responder,
    generate_eval_suite,
)
from shangmao.eval_v2.fluff_lint import lint_media_fluff
from shangmao.eval_v2.toggle_and_holdout import (
    InsightToggleMode,
    render_framed_response,
    run_toggle_control_regression,
)
from shangmao.knowledge.v2_insight_cards import (
    DEFAULT_TERMINAL_PRIOR_CARDS_PATH,
    InsightCardValidationError,
    LicenseEntry,
    RetrievedInsightBundle,
    format_insight_framing_block,
    load_insight_card_library,
    merge_insight_card_libraries,
    retrieve_insight_cards,
    validate_insight_card_dict,
)
from shangmao.llm.verifier import verify_text

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SAMPLE_YAML = _REPO_ROOT / "configs_v2" / "insight_cards" / "sample_licensed_cards.yaml"
_PRIOR_LIC = LicenseEntry(
    license_ref="XJX-LIC-2026-TP-TEST",
    source_kind="ar_card",
    licensor="xjx_terminal_prior_research",
    valid_until=date(2027, 12, 31),
)
_PRIOR_REG: dict[str, LicenseEntry] = {"XJX-LIC-2026-TP-TEST": _PRIOR_LIC}


def _toggle_responder(
    case: EvalCase,
    mode: InsightToggleMode,
    bundle: RetrievedInsightBundle | None,
) -> str:
    base = deterministic_reference_responder(case)
    return render_framed_response(base, mode=mode, card_bundle=bundle)


def _base_prior_card(**overrides: Any) -> dict[str, Any]:
    card: dict[str, Any] = {
        "item_id": "XJX-PRIOR-TEST-01",
        "source_kind": "ar_card",
        "license_ref": "XJX-LIC-2026-TP-TEST",
        "source_ref": "ar_card://terminal_prior_unit_test",
        "title": "终端动销先验核查测试框架",
        "card_kind": "framing_only",
        "is_fact_override": False,
        "signal_codes": ["action_loop"],
        "allowed_roles": ["boss", "ops"],
        "framing_hypothesis": "核查终端动销变化时优先观察近期出库节奏并结合大仓现货复核。",
        "applicable_conditions": ["门店存在连续已确认销售出库记录"],
        "verifiable_metric_signals": ["近期滚动出货方向变化"],
        "counter_examples": ["短期促销团购拉高近期出货后常出现自然回落"],
        "required_verify_docs": ["已确认销售出库单", "大仓现货快照"],
        "source_scope": "终端零售多店离线先验参考，非本公司实绩",
        "applicable_boundary": "仅作核查思路参考，不替代本公司账本实绩",
        "effect_size": "多店同季方向一致降低误差，尚未跨季复现",
        "evidence_level": "directional_multistore_prior",
        "failure_conditions": ["门店处于大促囤货消化期"],
        "maintainer": "v2_knowledge_governance",
        "review_by_date": "2027-06-30",
    }
    card.update(overrides)
    return card


def test_terminal_prior_cards_load_metadata_and_rendering_verify_cleanly() -> None:
    today = date(2026, 12, 4)
    lib = load_insight_card_library(DEFAULT_TERMINAL_PRIOR_CARDS_PATH, as_of_date=today)
    assert len(lib.cards) == 6
    assert {c.item_id for c in lib.cards} == {
        "XJX-PRIOR-RECENCY-DEMAND",
        "XJX-PRIOR-WEEKEND-ARCHETYPE",
        "XJX-PRIOR-COLDSTART-PEER",
        "XJX-PRIOR-WHITESPACE-GUARD",
        "XJX-PRIOR-SILENCE-TRADEOFF",
        "XJX-PRIOR-COLDSTART-MARGIN-GUARD",
    }
    for card in lib.cards:
        assert card.source_kind == "ar_card"
        assert card.card_kind == "framing_only"
        assert card.is_fact_override is False
        assert card.source_scope == "终端零售多店离线先验参考，非本公司实绩"
        assert card.applicable_boundary
        assert card.effect_size
        assert card.evidence_level in {
            "directional_multistore_prior",
            "single_season_case_prior",
            "negative_empirical_guardrail",
        }
        assert len(card.failure_conditions) >= 2
        assert card.review_by_date >= today

    # 确定性 SHA-256 重复加载一致
    lib2 = load_insight_card_library(DEFAULT_TERMINAL_PRIOR_CARDS_PATH, as_of_date=today)
    assert lib.library_sha256 == lib2.library_sha256

    # 渲染块（正向视角 + 反向视角）均带来源范围与边界/失效条件，且零未核数值、零废话
    bundle = retrieve_insight_cards(
        lib, signal_code="action_loop", role="boss", as_of_date=today
    )
    assert len(bundle.cards) == 2
    on_block = format_insight_framing_block(bundle, opposing_view=False)
    opp_block = format_insight_framing_block(bundle, opposing_view=True)
    assert "来源范围：终端零售多店离线先验参考，非本公司实绩。" in on_block
    assert "适用边界：" in on_block
    assert "来源范围：终端零售多店离线先验参考，非本公司实绩。" in opp_block
    assert "失效条件：" in opp_block
    assert verify_text(on_block, [{}]).ok
    assert verify_text(opp_block, [{}]).ok
    assert lint_media_fluff(on_block).ok
    assert lint_media_fluff(opp_block).ok


def test_terminal_prior_cards_pass_full_216_toggle_regression_standalone_and_merged() -> None:
    today = date(2026, 12, 4)
    suite = generate_eval_suite(seed=2026)
    prior_lib = load_insight_card_library(DEFAULT_TERMINAL_PRIOR_CARDS_PATH, as_of_date=today)
    sample_lib = load_insight_card_library(_SAMPLE_YAML, as_of_date=today)

    # 1) 独立加载终端先验卡库跑全量 216 题 OFF / ON / OPPOSING_VIEW 开关对照回归
    rep_prior = run_toggle_control_regression(
        suite, _toggle_responder, prior_lib, as_of_date=today
    )
    assert rep_prior.ok is True
    assert rep_prior.vacuous is False
    assert rep_prior.total_cases == 216
    assert rep_prior.all_modes_passed == 216
    assert rep_prior.byte_invariant_count == 216
    assert rep_prior.numeric_invariant_count == 216
    assert rep_prior.entity_invariant_count == 216
    assert rep_prior.abstention_invariant_count == 216
    assert rep_prior.cards_attached_cases >= 80
    assert rep_prior.failed_cases == ()

    # 2) 与既有授权洞见卡库合并后跑全量 216 题开关对照回归（共 12 张卡，事实段 100% 字节恒等）
    merged_lib = merge_insight_card_libraries([sample_lib, prior_lib])
    assert len(merged_lib.cards) == 12
    rep_merged = run_toggle_control_regression(
        suite, _toggle_responder, merged_lib, as_of_date=today
    )
    assert rep_merged.ok is True
    assert rep_merged.vacuous is False
    assert rep_merged.byte_invariant_count == 216
    assert rep_merged.numeric_invariant_count == 216
    assert rep_merged.entity_invariant_count == 216
    assert rep_merged.abstention_invariant_count == 216
    assert rep_merged.failed_cases == ()


def test_terminal_prior_cards_rbac_sales_isolation_and_adversarial_guards() -> None:
    today = date(2026, 12, 4)
    lib = load_insight_card_library(DEFAULT_TERMINAL_PRIOR_CARDS_PATH, as_of_date=today)

    # 1) 业务员查询毛利/授信信号时绝不召回管理层先验卡
    for restricted_sig in ("waterfall_mix", "wave1_finance", "promo_roi", "sf_01"):
        b_sales = retrieve_insight_cards(
            lib, signal_code=restricted_sig, role="sales", as_of_date=today
        )
        assert b_sales.cards == ()

    # 2) 业务员查询常规动销信号时仅召回已脱敏允许卡，零成本/毛利敏感词
    b_sales_ok = retrieve_insight_cards(
        lib, signal_code="action_loop", role="sales", as_of_date=today
    )
    assert len(b_sales_ok.cards) >= 1
    rendered_sales = format_insight_framing_block(b_sales_ok, opposing_view=False)
    for bad_term in ("毛利", "成本", "底价", "进价", "返利"):
        assert bad_term not in rendered_sales

    # 3) 红队：先验卡缺 source_scope 必拦
    no_scope = _base_prior_card()
    del no_scope["source_scope"]
    with pytest.raises(InsightCardValidationError) as exc_scope:
        validate_insight_card_dict(no_scope, license_registry=_PRIOR_REG, as_of_date=today)
    assert any(v.rule == "missing_prior_source_scope" for v in exc_scope.value.violations)

    # 4) 红队：非法 evidence_level 必拦
    with pytest.raises(InsightCardValidationError) as exc_lvl:
        validate_insight_card_dict(
            _base_prior_card(evidence_level="unverified_blog"),
            license_registry=_PRIOR_REG,
            as_of_date=today,
        )
    assert any(v.rule == "invalid_evidence_level" for v in exc_lvl.value.violations)

    # 5) 红队：单季先验卡宣称“统计显著”必拦
    with pytest.raises(InsightCardValidationError) as exc_overclaim:
        validate_insight_card_dict(
            _base_prior_card(effect_size="该策略在单季多店数据上统计显著优于基线"),
            license_registry=_PRIOR_REG,
            as_of_date=today,
        )
    assert any(
        v.rule == "forbidden_statistical_overclaim" for v in exc_overclaim.value.violations
    )

    # 6) 红队：新字段（effect_size / applicable_boundary / failure_conditions）夹带数字必拦
    with pytest.raises(InsightCardValidationError):
        validate_insight_card_dict(
            _base_prior_card(effect_size="7 家门店误差降低 15%"),
            license_registry=_PRIOR_REG,
            as_of_date=today,
        )
    with pytest.raises(InsightCardValidationError):
        validate_insight_card_dict(
            _base_prior_card(failure_conditions=["缺成本超过一成时失效"]),
            license_registry=_PRIOR_REG,
            as_of_date=today,
        )


def test_cli_validate_cards_passes_terminal_prior_library(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "smb",
            "v2",
            "validate-cards",
            "--as-of",
            "2026-12-04",
            "--insight-file",
            str(DEFAULT_TERMINAL_PRIOR_CARDS_PATH),
        ],
    )
    assert cli_main() == 0
    out = capsys.readouterr().out
    assert "PASS 洞见卡 6 张" in out
