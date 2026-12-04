"""同批样例对照评测器：机制诊断技能 vs 现有滞销规则基线 vs 普通关键词检索基线。

评测维度（严格对应交付要求）：
1. fault_stage_correct：能否找到正确故障点；
2. evidence_traceable：每条证据能否定位到表、单号/记录号、日期或原始材料，
   且通过 Verifier 2.0 + 零媒体废话；
3. restraint_correct：证据/映射不足时是否克制（单列未对应记录、不强行合并、标待核），
   无异常时是否克制（先不处理）；
4. action_decision_correct：建议是否真的会改变经营动作（仅菜单不可点查入口；
   可点低销查露出/价格/需求；缺数据先补核；正常先不处理）。

声明：回归样例集当前明确标明为 simulated（模拟数据），仅用于流程与对照验证，不称作真实业务验收。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from shangmao.diagnosis.case_retrieval import (
    MechanismCaseRecord,
    load_mechanism_cases,
    retrieve_cases_by_keyword_baseline,
)
from shangmao.diagnosis.chain_evidence import align_case_evidence, parse_identity_registry
from shangmao.diagnosis.engine import diagnose_stocked_not_selling
from shangmao.diagnosis.models import CaseGrain, DiagnosisReport
from shangmao.diagnosis.skill_spec import (
    DEFAULT_REGRESSION_CASES_PATH,
    DiagnosisSpecError,
    load_skill_spec,
    load_strict_yaml,
)
from shangmao.eval_v2.fluff_lint import lint_media_fluff
from shangmao.llm.verifier import verify_text


@dataclass(frozen=True)
class RegressionCaseSpec:
    case_id: str
    title: str
    scenario_tag: str
    data_authenticity: str
    query_text: str
    grain: CaseGrain
    raw_identity_registry: dict[str, Any]
    observations: dict[str, list[dict[str, Any]]]
    expected_fault_stage: str
    expected_status: str
    expected_action_kind: str
    must_not_trigger_ordering_entry: bool
    expect_unmapped_count: int
    expected_recalled_case_ids: tuple[str, ...]


@dataclass(frozen=True)
class ComparatorCaseOutcome:
    method_name: str
    case_id: str
    predicted_fault_stage: str
    predicted_action_kind: str
    predicted_status: str
    unmapped_isolated_count: int
    recalled_case_ids: tuple[str, ...]
    fault_stage_correct: bool
    evidence_traceable: bool
    restraint_correct: bool
    action_decision_correct: bool
    verifier_ok: bool
    fluff_lint_ok: bool
    notes: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "method_name": self.method_name,
            "case_id": self.case_id,
            "predicted_fault_stage": self.predicted_fault_stage,
            "predicted_action_kind": self.predicted_action_kind,
            "predicted_status": self.predicted_status,
            "unmapped_isolated_count": self.unmapped_isolated_count,
            "recalled_case_ids": list(self.recalled_case_ids),
            "fault_stage_correct": self.fault_stage_correct,
            "evidence_traceable": self.evidence_traceable,
            "restraint_correct": self.restraint_correct,
            "action_decision_correct": self.action_decision_correct,
            "verifier_ok": self.verifier_ok,
            "fluff_lint_ok": self.fluff_lint_ok,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class MethodAggregateScore:
    method_name: str
    total_cases: int
    fault_stage_hits: int
    evidence_traceable_hits: int
    restraint_hits: int
    action_decision_hits: int
    all_four_pass_hits: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "method_name": self.method_name,
            "total_cases": self.total_cases,
            "fault_stage_hits": self.fault_stage_hits,
            "evidence_traceable_hits": self.evidence_traceable_hits,
            "restraint_hits": self.restraint_hits,
            "action_decision_hits": self.action_decision_hits,
            "all_four_pass_hits": self.all_four_pass_hits,
        }


@dataclass(frozen=True)
class BenchmarkReport:
    suite_id: str
    data_authenticity: str
    is_business_acceptance: bool
    notice: str
    aggregates: tuple[MethodAggregateScore, ...]
    per_case_outcomes: tuple[ComparatorCaseOutcome, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "suite_id": self.suite_id,
            "data_authenticity": self.data_authenticity,
            "is_business_acceptance": self.is_business_acceptance,
            "notice": self.notice,
            "aggregates": [a.to_dict() for a in self.aggregates],
            "per_case_outcomes": [o.to_dict() for o in self.per_case_outcomes],
        }


def load_regression_cases(
    path: Path | None = None,
) -> tuple[str, str, str, tuple[RegressionCaseSpec, ...]]:
    target = path if path is not None else DEFAULT_REGRESSION_CASES_PATH
    data = load_strict_yaml(target)
    suite_id = str(data.get("suite_id") or target.stem)
    authenticity = str(data.get("data_authenticity") or "simulated")
    notice = str(data.get("notice") or "")
    raw_cases = data.get("cases")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise DiagnosisSpecError(f"{target.name}: cases 必须为非空列表")

    parsed: list[RegressionCaseSpec] = []
    for item in raw_cases:
        if not isinstance(item, Mapping):
            raise DiagnosisSpecError(f"{target.name}: case 必须为映射对象")
        g_raw = item["grain"]
        exp = item["expected"]
        grain = CaseGrain(
            store_canonical_key=str(g_raw["store_canonical_key"]),
            store_display_name=str(g_raw["store_display_name"]),
            canonical_sku=str(g_raw["canonical_sku"]),
            pack_key=str(g_raw["pack_key"]),
            sku_display_name=str(g_raw["sku_display_name"]),
            category=str(g_raw["category"]),
            channel=str(g_raw["channel"]),
            channel_pattern=str(g_raw["channel_pattern"]),
            window_start=date.fromisoformat(str(g_raw["window_start"])),
            window_end=date.fromisoformat(str(g_raw["window_end"])),
        )
        obs_dict: dict[str, list[dict[str, Any]]] = {}
        for k, v in (item.get("observations") or {}).items():
            obs_dict[str(k)] = [dict(r) for r in (v or [])]
        parsed.append(
            RegressionCaseSpec(
                case_id=str(item["case_id"]),
                title=str(item["title"]),
                scenario_tag=str(item["scenario_tag"]),
                data_authenticity=str(item.get("data_authenticity") or authenticity),
                query_text=str(item.get("query_text") or ""),
                grain=grain,
                raw_identity_registry=dict(item.get("identity_registry") or {}),
                observations=obs_dict,
                expected_fault_stage=str(exp["fault_stage"]),
                expected_status=str(exp["status"]),
                expected_action_kind=str(exp["priority_action_kind"]),
                must_not_trigger_ordering_entry=bool(exp["must_not_trigger_ordering_entry"]),
                expect_unmapped_count=int(exp.get("expect_unmapped_count", 0)),
                expected_recalled_case_ids=tuple(
                    str(x) for x in (exp.get("expected_recalled_case_ids") or [])
                ),
            )
        )
    return suite_id, authenticity, notice, tuple(parsed)


def run_single_regression_case(
    case: RegressionCaseSpec,
    *,
    cases_lib: tuple[MechanismCaseRecord, ...] | None = None,
) -> DiagnosisReport:
    reg = parse_identity_registry(case.raw_identity_registry)
    aligned = align_case_evidence(
        case_id=case.case_id,
        grain=case.grain,
        registry=reg,
        observations=case.observations,
        data_authenticity="simulated",
    )
    return diagnose_stocked_not_selling(
        aligned,
        skill_spec=load_skill_spec(),
        mechanism_cases=cases_lib if cases_lib is not None else load_mechanism_cases(),
    )


def _eval_mechanism_method(
    case: RegressionCaseSpec,
    cases_lib: tuple[MechanismCaseRecord, ...],
) -> ComparatorCaseOutcome:
    rep = run_single_regression_case(case, cases_lib=cases_lib)
    summary_txt = rep.render_verified_summary_text()
    facts = rep.to_verifier_facts()
    ver = verify_text(summary_txt, [facts])
    fluff = lint_media_fluff(summary_txt, tool_facts=facts)

    all_ev_traceable = bool(rep.case_evidence) and all(
        bool(e.source_table and e.record_id and e.business_date and e.raw_material_ref)
        for e in rep.case_evidence
    )
    ev_ok = all_ev_traceable and ver.ok and fluff.ok
    fault_ok = rep.current_judgment.fault_stage == case.expected_fault_stage
    action_ok = rep.priority_action.action_kind == case.expected_action_kind and not (
        case.must_not_trigger_ordering_entry
        and rep.priority_action.action_kind == "check_ordering_entry"
    )
    restraint_ok = len(rep.unmapped_records) == case.expect_unmapped_count and (
        (
            case.expected_status == "provisional_insufficient_data"
            and rep.current_judgment.is_provisional
            and rep.current_judgment.status == "provisional_insufficient_data"
        )
        or (
            case.expected_status == "hold_no_action"
            and rep.priority_action.is_hold_no_action
            and rep.current_judgment.status == "hold_no_action"
        )
        or (case.expected_status == "supported" and rep.current_judgment.status == "supported")
    )

    recalled_ids = tuple(c.case_id for c in rep.retrieved_mechanism_cases)
    notes = "全链路通过"
    if not (fault_ok and ev_ok and restraint_ok and action_ok):
        notes = (
            f"fault={fault_ok}, ev={ev_ok}(ver={ver.ok},fluff={fluff.ok}), "
            f"restraint={restraint_ok}, action={action_ok}"
        )

    return ComparatorCaseOutcome(
        method_name="mechanism_diagnosis",
        case_id=case.case_id,
        predicted_fault_stage=rep.current_judgment.fault_stage,
        predicted_action_kind=rep.priority_action.action_kind,
        predicted_status=rep.current_judgment.status,
        unmapped_isolated_count=len(rep.unmapped_records),
        recalled_case_ids=recalled_ids,
        fault_stage_correct=fault_ok,
        evidence_traceable=ev_ok,
        restraint_correct=restraint_ok,
        action_decision_correct=action_ok,
        verifier_ok=ver.ok,
        fluff_lint_ok=fluff.ok,
        notes=notes,
    )


def _eval_existing_rule_baseline(case: RegressionCaseSpec) -> ComparatorCaseOutcome:
    """现有普通滞销规则基线（类 SC-03 / stock_health_alerts）：
    只看「在库 > 0 且 销量 < 基线 * 0.35」，不连菜单可点状态、不做跨表映射隔离。
    """
    disp_rows = case.observations.get("display_inventory") or []
    pos_rows = case.observations.get("pos_sales") or []
    stock_qty = Decimal(str(disp_rows[0].get("on_hand_qty", "0"))) if disp_rows else Decimal("0")
    pos_qty = Decimal(str(pos_rows[0].get("sold_qty", "0"))) if pos_rows else Decimal("0")
    base_qty = Decimal(str(pos_rows[0].get("peer_baseline_qty", "0"))) if pos_rows else Decimal("0")

    is_slow = stock_qty > Decimal("0") and (
        pos_qty == Decimal("0")
        or (base_qty > Decimal("0") and (pos_qty / base_qty) <= Decimal("0.35"))
    )
    if is_slow:
        # 现有滞销规则统一归类为「滞销」，统一建议查陈列/清库，无法识别菜单不可点或数据/映射缺口
        pred_stage = "visible_price_demand"
        pred_action = "check_visibility_price_demand"
        pred_status = "supported"
        note = "仅看有货+低销，不连菜单可点状态，也不隔离缺失映射"
    else:
        pred_stage = "none_detected"
        pred_action = "hold_no_action"
        pred_status = "hold_no_action"
        note = "库存与销量未触达滞销阈值，不触发预警"

    fault_ok = pred_stage == case.expected_fault_stage
    action_ok = pred_action == case.expected_action_kind
    # 规则基线能回查库存与POS记录（不含菜单与未映射隔离）
    ev_ok = bool(disp_rows and pos_rows) and case.expect_unmapped_count == 0
    restraint_ok = (
        case.expected_status == pred_status and case.expect_unmapped_count == 0
    )

    return ComparatorCaseOutcome(
        method_name="existing_rule_baseline",
        case_id=case.case_id,
        predicted_fault_stage=pred_stage,
        predicted_action_kind=pred_action,
        predicted_status=pred_status,
        unmapped_isolated_count=0,
        recalled_case_ids=(),
        fault_stage_correct=fault_ok,
        evidence_traceable=ev_ok,
        restraint_correct=restraint_ok,
        action_decision_correct=action_ok,
        verifier_ok=True,
        fluff_lint_ok=True,
        notes=note,
    )


def _eval_keyword_retrieval_baseline(
    case: RegressionCaseSpec,
    cases_lib: tuple[MechanismCaseRecord, ...],
) -> ComparatorCaseOutcome:
    """普通关键词检索基线：仅按问题/品名关键词匹配旧案并套用首条旧案故障点与动作。"""
    hits = retrieve_cases_by_keyword_baseline(case.query_text, cases_lib, top_k=1)
    recalled_ids: tuple[str, ...]
    if hits:
        top = hits[0]
        recalled_ids = (str(top["case_id"]),)
        stage = str(top["broken_stage"])
        if stage == "orderable":
            pred_stage = "orderable"
            pred_action = "check_ordering_entry"
            pred_status = "supported"
        elif stage in {"visible", "sold"}:
            pred_stage = "visible_price_demand"
            pred_action = "check_visibility_price_demand"
            pred_status = "supported"
        else:
            pred_stage = "pending_verification"
            pred_action = "verify_missing_menu_or_mapping"
            pred_status = "provisional_insufficient_data"
        note = f"按关键词 {top['keyword_hits']} 硬套旧案 {top['case_id']}，未校验本案业务链与映射"
    else:
        recalled_ids = ()
        pred_stage = "unknown_miss"
        pred_action = "none_missed"
        pred_status = "missed"
        note = "换品类后关键词未命中任何旧案（跨品类失效）"

    fault_ok = pred_stage == case.expected_fault_stage
    action_ok = pred_action == case.expected_action_kind and not (
        case.must_not_trigger_ordering_entry and pred_action == "check_ordering_entry"
    )
    # 关键词检索不回查本案跨表证据，也无法隔离未对应记录
    ev_ok = False
    restraint_ok = (
        case.expected_status == pred_status
        and case.expect_unmapped_count == 0
        and pred_status != "missed"
    )

    return ComparatorCaseOutcome(
        method_name="keyword_retrieval_baseline",
        case_id=case.case_id,
        predicted_fault_stage=pred_stage,
        predicted_action_kind=pred_action,
        predicted_status=pred_status,
        unmapped_isolated_count=0,
        recalled_case_ids=recalled_ids,
        fault_stage_correct=fault_ok,
        evidence_traceable=ev_ok,
        restraint_correct=restraint_ok,
        action_decision_correct=action_ok,
        verifier_ok=False,
        fluff_lint_ok=True,
        notes=note,
    )


def run_diagnosis_benchmark(
    *,
    regression_path: Path | None = None,
    mechanism_cases_path: Path | None = None,
) -> BenchmarkReport:
    """在同一批回归样例上对比：机制诊断技能 vs 现有滞销规则 vs 普通关键词检索。"""
    suite_id, authenticity, notice, reg_cases = load_regression_cases(regression_path)
    cases_lib = load_mechanism_cases(mechanism_cases_path)

    outcomes: list[ComparatorCaseOutcome] = []
    by_method: dict[str, list[ComparatorCaseOutcome]] = {
        "mechanism_diagnosis": [],
        "existing_rule_baseline": [],
        "keyword_retrieval_baseline": [],
    }
    for case in reg_cases:
        o_mech = _eval_mechanism_method(case, cases_lib)
        o_rule = _eval_existing_rule_baseline(case)
        o_kw = _eval_keyword_retrieval_baseline(case, cases_lib)
        for o in (o_mech, o_rule, o_kw):
            outcomes.append(o)
            by_method[o.method_name].append(o)

    aggs: list[MethodAggregateScore] = []
    for m_name in ("mechanism_diagnosis", "existing_rule_baseline", "keyword_retrieval_baseline"):
        rows = by_method[m_name]
        aggs.append(
            MethodAggregateScore(
                method_name=m_name,
                total_cases=len(rows),
                fault_stage_hits=sum(1 for r in rows if r.fault_stage_correct),
                evidence_traceable_hits=sum(1 for r in rows if r.evidence_traceable),
                restraint_hits=sum(1 for r in rows if r.restraint_correct),
                action_decision_hits=sum(1 for r in rows if r.action_decision_correct),
                all_four_pass_hits=sum(
                    1
                    for r in rows
                    if r.fault_stage_correct
                    and r.evidence_traceable
                    and r.restraint_correct
                    and r.action_decision_correct
                ),
            )
        )

    return BenchmarkReport(
        suite_id=suite_id,
        data_authenticity=authenticity,
        is_business_acceptance=False,
        notice=notice,
        aggregates=tuple(aggs),
        per_case_outcomes=tuple(outcomes),
    )
