"""「按机制找连接」可复用经营诊断技能单元测试（首版：有货但没卖动）。

覆盖：
1. 技能规范与模拟机制案例库契约校验（只读边界、防覆写、禁止重复键、二期扩展预留）；
2. 三类核心样例 + 跨品类同机制迁移样例 + 克制「先不处理」样例全量回归；
3. 跨表可靠标识严格对齐与防模糊合并（名称/时间相近绝不强行合并，单列 unmapped_records）；
4. 固定五段输出、每条证据可回查、Verifier 2.0 数值溯源与零媒体废话；
5. 模型中立可选 LLMGateway 挂点（不绑定 MiniMax-M4，幻觉或报错即 Fail-Closed 回落确定性报告）；
6. 同批样例三方对照评测（机制诊断 6/6 全过，显著优于现有滞销规则与普通关键词检索）。
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pytest

from shangmao.diagnosis import (
    CaseGrain,
    DiagnosisSpecError,
    IdentityRegistry,
    ProductSpecMapping,
    StoreIdentityMapping,
    align_case_evidence,
    diagnose_stocked_not_selling,
    list_registered_skills,
    load_mechanism_cases,
    load_regression_cases,
    load_skill_spec,
    retrieve_cases_by_keyword_baseline,
    run_diagnosis_benchmark,
    run_single_regression_case,
)
from shangmao.eval_v2.fluff_lint import lint_media_fluff
from shangmao.llm.gateway import GatewayError, LLMGateway
from shangmao.llm.verifier import verify_text

pytestmark = pytest.mark.unit


class _StubGateway(LLMGateway):
    """测试用 OpenAI 兼容任意模型桩（验证不绑定 MiniMax-M4 与 Fail-Closed 回落）。"""

    def __init__(self, reply: str | None = None, *, raise_error: bool = False) -> None:
        super().__init__(
            base_url="http://127.0.0.1:9999",
            model="generic-openai-compatible-stub",
            api_key="stub-key",
            allow_external_calls=True,
        )
        self._reply = reply or ""
        self._raise_error = raise_error
        self.seen_messages: list[list[dict[str, str]]] = []

    def chat(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float = 0.0,
        max_tokens: int | None = None,
        timeout_seconds: float | None = None,
    ) -> str:
        self.seen_messages.append(messages)
        if self._raise_error:
            raise GatewayError("模拟网关不可用")
        return self._reply


def _get_case(case_id: str):
    _sid, _auth, _notice, cases = load_regression_cases()
    for c in cases:
        if c.case_id == case_id:
            return c
    raise AssertionError(f"未找到样例 {case_id}")


def test_skill_spec_and_mechanism_case_contracts(tmp_path: Path) -> None:
    spec = load_skill_spec()
    assert spec.skill_id == "stocked_not_selling"
    assert spec.read_only is True
    assert spec.auto_writeback_allowed is False
    assert [s.stage_id for s in spec.shortest_business_chain] == [
        "in_stock",
        "visible",
        "orderable",
        "sold",
    ]
    assert set(spec.required_grain_dimensions) >= {"store", "sku_spec", "channel", "time_window"}
    assert {e.skill_id for e in spec.future_extensions} == {
        "channel_stuffing",
        "post_promo_loss",
    }
    assert any(s.skill_id == "stocked_not_selling" for s in list_registered_skills())

    cases = load_mechanism_cases()
    assert len(cases) == 4
    assert all(c.data_authenticity == "simulated" for c in cases)
    assert all(c.usage == "hypothesis_only" and c.is_fact_override is False for c in cases)

    # 非法规范：允许自动写回或重复键必须 Fail-Closed 拦截
    bad_spec = tmp_path / "bad_spec.yaml"
    bad_spec.write_text(
        """
schema_version: "1.0.0"
skill_id: "bad"
version: "1.0.0"
status: "active_v1"
category: "item"
title: "bad"
target_decision: "test"
retrieval_contract: { summary: "x" }
shortest_business_chain:
  - { stage_id: "a", label: "A" }
  - { stage_id: "b", label: "B" }
  - { stage_id: "c", label: "C" }
grain_contract: { required_dimensions: [store, sku_spec, channel, time_window] }
field_contract: { must_have: [] }
read_only_boundary: { read_only: true, auto_writeback_allowed: true }
output_contract:
  required_sections:
    - current_judgment
    - case_evidence
    - strongest_alternative
    - priority_action
    - next_verification_and_flip_conditions
  allow_hold_no_action: true
""",
        encoding="utf-8",
    )
    with pytest.raises(DiagnosisSpecError):
        load_skill_spec(bad_spec)

    dup_yaml = tmp_path / "dup.yaml"
    dup_yaml.write_text("skill_id: a\nskill_id: b\n", encoding="utf-8")
    with pytest.raises(DiagnosisSpecError):
        load_skill_spec(dup_yaml)


def test_menu_not_orderable_prioritizes_ordering_entry_with_traceable_evidence() -> None:
    rep = run_single_regression_case(_get_case("SIM-SNS-01"))
    assert rep.read_only is True
    assert rep.auto_writeback_allowed is False
    assert rep.data_authenticity == "simulated"
    assert rep.is_business_acceptance is False
    assert rep.model_binding == "none_deterministic_default"

    # 故障落点与唯一优先动作
    assert rep.current_judgment.status == "supported"
    assert rep.current_judgment.fault_stage == "orderable"
    assert rep.priority_action.action_kind == "check_ordering_entry"
    assert rep.priority_action.is_hold_no_action is False

    # 四环业务链状态
    chain_states = {s.stage_id: s.state for s in rep.business_chain}
    assert chain_states == {
        "in_stock": "pass",
        "visible": "pass",
        "orderable": "fail",
        "sold": "fail",
    }

    # 2~3 个导向不同动作的竞争解释 + 证实/证伪条件
    assert 2 <= len(rep.competing_hypotheses) <= 3
    action_kinds = {h.leads_to_action_kind for h in rep.competing_hypotheses}
    assert len(action_kinds) >= 2
    assert rep.strongest_alternative.leads_to_action_kind != rep.priority_action.action_kind
    for h in rep.competing_hypotheses:
        assert h.expected_if_true
        assert h.falsified_by
        assert h.distinguishing_check

    # 证据可回查到表、单号、日期、原始材料，且通过 Verifier 2.0 与零媒体废话
    assert len(rep.case_evidence) == 4
    assert len(rep.unmapped_records) == 0
    for ev in rep.case_evidence:
        assert ev.source_table
        assert ev.record_id
        assert ev.business_date
        assert ev.raw_material_ref
    assert [c.case_id for c in rep.retrieved_mechanism_cases] == ["MC-SNS-01"]
    assert all(c.is_fact_override is False for c in rep.retrieved_mechanism_cases)

    summary = rep.render_verified_summary_text()
    facts = rep.to_verifier_facts()
    assert verify_text(summary, [facts]).ok
    assert lint_media_fluff(summary, tool_facts=facts).ok

    # 固定五段输出键齐全
    payload = rep.to_dict()
    for section in (
        "current_judgment",
        "case_evidence",
        "strongest_alternative",
        "priority_action",
        "next_verification_and_flip_conditions",
    ):
        assert section in payload


def test_menu_orderable_low_sales_rules_out_ordering_entry() -> None:
    rep = run_single_regression_case(_get_case("SIM-SNS-02"))
    assert rep.current_judgment.status == "supported"
    assert rep.current_judgment.fault_stage == "visible_price_demand"
    assert rep.priority_action.action_kind == "check_visibility_price_demand"
    assert rep.priority_action.action_kind != "check_ordering_entry"

    # 3 条竞争解释覆盖露出 / 价格 / 需求且导向不同动作
    assert len(rep.competing_hypotheses) == 3
    assert len({h.leads_to_action_kind for h in rep.competing_hypotheses}) == 3
    # 绝不误召回「菜单不可点」入口故障案例 MC-SNS-01
    recalled_ids = [c.case_id for c in rep.retrieved_mechanism_cases]
    assert "MC-SNS-01" not in recalled_ids
    assert set(recalled_ids) == {"MC-SNS-02", "MC-SNS-03"}

    summary = rep.render_verified_summary_text()
    facts = rep.to_verifier_facts()
    assert verify_text(summary, [facts]).ok
    assert lint_media_fluff(summary, tool_facts=facts).ok


def test_missing_menu_and_unmapped_identity_never_fuzzy_merge() -> None:
    # 3A: 菜单状态缺失 → 明确待核与临时判断
    rep_missing = run_single_regression_case(_get_case("SIM-SNS-03A"))
    assert rep_missing.current_judgment.status == "provisional_insufficient_data"
    assert rep_missing.current_judgment.is_provisional is True
    assert rep_missing.current_judgment.fault_stage == "pending_verification"
    assert rep_missing.priority_action.action_kind == "verify_missing_menu_or_mapping"
    assert rep_missing.aligned_metrics.menu_orderable is None
    assert rep_missing.next_verification_and_flip_conditions.pending_verifications

    # 3B: 门店与规格身份映射缺失（存在店名相近「城东烤串店」+ 品名相近「大窑汽水」+ 窗内日期）
    # 严禁强行合并，必须单列到 unmapped_records
    rep_unmapped = run_single_regression_case(_get_case("SIM-SNS-03B"))
    assert rep_unmapped.current_judgment.status == "provisional_insufficient_data"
    assert rep_unmapped.current_judgment.fault_stage == "pending_verification"
    assert rep_unmapped.priority_action.action_kind == "verify_missing_menu_or_mapping"
    assert rep_unmapped.aligned_metrics.menu_orderable is None
    assert len(rep_unmapped.unmapped_records) == 1
    unm = rep_unmapped.unmapped_records[0]
    assert unm.record_id == "MENU-UNMAPPED-20261114-99"
    assert unm.reason == "missing_store_and_sku_spec_mapping"
    assert "未按名称或时间相近强行合并" in unm.not_merged_note

    # 额外测试：日期不在窗口内（时间相近但越界）也必须单列至 unmapped_records(out_of_window)
    grain = CaseGrain(
        store_canonical_key="cust:erp:ST-X",
        store_display_name="示范餐饮店",
        canonical_sku="SKU-X1",
        pack_key="pack:SKU-X1:瓶:瓶:1",
        sku_display_name="清茶饮 500ml",
        category="茶饮",
        channel="catering_qr_menu",
        channel_pattern="digital_menu_ordering",
        window_start=date(2026, 11, 10),
        window_end=date(2026, 11, 17),
    )
    reg = IdentityRegistry(
        store_mappings=(StoreIdentityMapping("cust:erp:ST-X", "qr_menu_saas", "M-ST-X"),),
        product_mappings=(
            ProductSpecMapping("SKU-X1", "pack:SKU-X1:瓶:瓶:1", "qr_menu_saas", "M-X1", "瓶"),
        ),
    )
    aligned = align_case_evidence(
        case_id="SIM-OUT-OF-WINDOW",
        grain=grain,
        registry=reg,
        observations={
            "menu_availability": [
                {
                    "source_table": "terminal_menu_status_snapshot",
                    "record_id": "MENU-OLD-1",
                    "business_date": "2026-11-09",  # 仅早 1 天，绝不按时间相近强行合并
                    "external_system": "qr_menu_saas",
                    "external_store_id": "M-ST-X",
                    "source_sku": "M-X1",
                    "source_unit": "瓶",
                    "channel": "catering_qr_menu",
                    "is_listed": True,
                    "is_orderable": False,
                    "raw_material_ref": "menu://old/1",
                }
            ]
        },
        data_authenticity="simulated",
    )
    assert aligned.metrics.menu_orderable is None
    assert len(aligned.unmapped_records) == 1
    assert aligned.unmapped_records[0].reason == "out_of_window"


def test_cross_category_same_mechanism_transfers_without_brand_name() -> None:
    case_tea = _get_case("SIM-SNS-04")
    # 确认跨品类样例全文不含「大窑」二字
    assert "大窑" not in case_tea.query_text
    assert "大窑" not in case_tea.grain.sku_display_name
    assert case_tea.grain.category == "无糖茶饮"

    rep = run_single_regression_case(case_tea)
    assert rep.current_judgment.status == "supported"
    assert rep.current_judgment.fault_stage == "orderable"
    assert rep.priority_action.action_kind == "check_ordering_entry"
    # 按机制签名依然召回同机制案例 MC-SNS-01（而非靠品牌名关键词）
    assert [c.case_id for c in rep.retrieved_mechanism_cases] == ["MC-SNS-01"]

    # 对照证明：普通关键词检索在换品类后直接失明（0 命中）
    kw_hits = retrieve_cases_by_keyword_baseline(case_tea.query_text, load_mechanism_cases())
    assert kw_hits == ()


def test_hold_no_action_when_evidence_does_not_warrant_change() -> None:
    rep = run_single_regression_case(_get_case("SIM-SNS-05"))
    assert rep.current_judgment.status == "hold_no_action"
    assert rep.current_judgment.fault_stage == "none_detected"
    assert rep.priority_action.action_kind == "hold_no_action"
    assert rep.priority_action.is_hold_no_action is True
    assert rep.priority_action.label == "先不处理"
    assert rep.retrieved_mechanism_cases == ()
    assert verify_text(rep.render_verified_summary_text(), [rep.to_verifier_facts()]).ok


def test_model_agnostic_optional_llm_and_fail_closed_fallback() -> None:
    case = _get_case("SIM-SNS-01")
    from shangmao.diagnosis.chain_evidence import parse_identity_registry

    aligned = align_case_evidence(
        case_id=case.case_id,
        grain=case.grain,
        registry=parse_identity_registry(case.raw_identity_registry),
        observations=case.observations,
        data_authenticity="simulated",
    )

    # 1) 合格的通用 OpenAI 兼容回复：脱敏外发（不含真实店名）+ 通过三重校验
    good_gw = _StubGateway("当前为模拟验证，在库 36 且 POS 实销 0，应优先核查点单入口。")
    rep_ok = diagnose_stocked_not_selling(
        aligned, llm_gateway=good_gw, allow_external_llm=True
    )
    assert rep_ok.model_binding == "provider_agnostic_openai_compatible"
    assert rep_ok.llm_narrative is not None
    assert rep_ok.llm_narrative_fallback_reason is None
    # 外发脱敏校验：真实店名未进入脱敏 JSON 载荷
    outbound_text = good_gw.seen_messages[0][1]["content"]
    assert '"store_name": "城南烧烤总店"' not in outbound_text

    # 2) 模型编造无出处收益或媒体黑话 → 立刻 Fail-Closed 回落确定性模板
    bad_gw = _StubGateway("模拟建议全面赋能门店，预计增利 50 万元。")
    rep_bad = diagnose_stocked_not_selling(
        aligned, llm_gateway=bad_gw, allow_external_llm=True
    )
    assert rep_bad.model_binding == "provider_agnostic_fallback_deterministic"
    assert rep_bad.llm_narrative is None
    assert rep_bad.llm_narrative_fallback_reason is not None
    assert rep_bad.llm_narrative_fallback_reason.startswith("guard_rejected:")

    # 3) 网关故障 → 立刻 Fail-Closed 回落确定性模板，主诊断结论不受影响
    err_gw = _StubGateway(raise_error=True)
    rep_err = diagnose_stocked_not_selling(
        aligned, llm_gateway=err_gw, allow_external_llm=True
    )
    assert rep_err.llm_narrative is None
    assert rep_err.llm_narrative_fallback_reason is not None
    assert rep_err.llm_narrative_fallback_reason.startswith("llm_gateway_error:")
    assert rep_err.priority_action.action_kind == "check_ordering_entry"


def test_benchmark_strictly_outperforms_rule_and_keyword_baselines() -> None:
    report = run_diagnosis_benchmark()
    assert report.data_authenticity == "simulated"
    assert report.is_business_acceptance is False

    by_name: dict[str, Any] = {a.method_name: a for a in report.aggregates}
    mech = by_name["mechanism_diagnosis"]
    rule = by_name["existing_rule_baseline"]
    kw = by_name["keyword_retrieval_baseline"]

    assert mech.total_cases == 6
    assert mech.fault_stage_hits == 6
    assert mech.evidence_traceable_hits == 6
    assert mech.restraint_hits == 6
    assert mech.action_decision_hits == 6
    assert mech.all_four_pass_hits == 6

    assert mech.all_four_pass_hits > rule.all_four_pass_hits
    assert mech.all_four_pass_hits > kw.all_four_pass_hits
    assert mech.fault_stage_hits > rule.fault_stage_hits
    assert mech.fault_stage_hits > kw.fault_stage_hits
    assert mech.restraint_hits > rule.restraint_hits
    assert mech.restraint_hits > kw.restraint_hits
