"""WO-63 整分支复审集中修复的对抗回归。"""

from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager, suppress
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from shangmao.api import advisor_harness as H
from shangmao.api import advisor_request_context as R
from shangmao.api import cloud_advisor as CA
from shangmao.api import expert_membership_mcp as M
from shangmao.api.cloud_advisor import CloudAdvisorError
from shangmao.api.cockpit_schemas import AdvisorChatResponse, AdvisorClaim
from shangmao.mcp_server import tools as mcp_tools
from tests.unit.test_wo60_advisor_harness_unit import (
    FAKE_KEY,
    FakeToolset,
    _explicit_plan,
    _tool_call,
    final_of,
    make_draft,
    run_events,
    scripted_client,
    text_round,
    tool_round,
)
from tests.unit.test_wo63_expert_unit import (
    SCOPE as EXPERT_SCOPE,
)
from tests.unit.test_wo63_expert_unit import (
    TID as EXPERT_TID,
)
from tests.unit.test_wo63_expert_unit import (
    _call as _expert_call,
)
from tests.unit.test_wo63_expert_unit import (
    _membership,
)
from tests.unit.test_wo63_expert_unit import (
    _resolve as _resolve_expert,
)
from tests.unit.test_wo63_knowledge_membership_unit import (
    NOW,
    TID,
    _activate,
    _cfg,
    _field_fact,
    _field_ref,
    _margin_inventory_registry,
    _remote_activation,
    _remote_body,
    _signed_ticket,
)
from tests.unit.test_wo63_roi_query_unit import (
    _campaign_args,
    _plan,
    _roi_report,
    _roi_toolset,
)

pytestmark = pytest.mark.unit
pytest_plugins = ("tests.unit.test_wo63_knowledge_membership_unit",)


@pytest.fixture(autouse=True)
def _fake_byok_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(H, "read_tenant_byok_secret", lambda tid, config_dir=None: FAKE_KEY)
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)


_PERIOD = {
    "period_start": "2026-12-01",
    "period_end": "2027-01-01",
    "as_of_date": "2026-12-20",
}
_PRECONDITIONS = [
    "已核公司红线",
    "已核相关毛利证据",
    "已核相关库存证据",
    "已明确适用范围",
    "须经人工确认",
]


def _registry(
    *,
    entity: str = "company",
    period: dict[str, str] | None = None,
    inventory_period: dict[str, str] | None = None,
) -> Any:
    registry = H.EvidenceRegistry("t", "boss", "u")
    args = {**_PERIOD, **(period or {})}
    inventory_args = {**args, **(inventory_period or {})}
    scope = {} if entity == "company" else {"dim_key": "customer", "dim_node": entity}
    registry.register_projection(
        "get_company_overview",
        '{"data":{"kpi":{"gross_margin_one_pct":12.0}}}',
        {**args, **scope},
    )
    registry.register_projection(
        "get_inventory_and_expiry_alerts",
        '{"data":{"inventory_summary":{"on_hand_qty":8}}}',
        {**inventory_args, **scope},
    )
    return registry


def _refs(*, bundle: bool = False) -> list[dict[str, str]]:
    refs = [
        {"tool": "get_company_overview", "json_path": "$.data.kpi.gross_margin_one_pct"},
        {
            "tool": "get_inventory_and_expiry_alerts",
            "json_path": "$.data.inventory_summary.on_hand_qty",
        },
    ]
    if bundle:
        refs.append(
            {
                "tool": "expert_mcp_store_breakeven_and_sku_btkq",
                "json_path": "$.derived_scenario.bundle_gross_margin_pct",
            }
        )
    return refs


def _global_executed() -> list[Any]:
    return [
        ("get_company_overview", {"data": {"kpi": {"gross_margin_one_pct": 12.0}}}, ()),
        (
            "get_inventory_and_expiry_alerts",
            {"data": {"inventory_summary": {"on_hand_qty": 8}}},
            (),
        ),
    ]


def test_final_01_natural_negative_preconditions_cannot_borrow_global_payload() -> None:
    text = "无需公司红线、毛利、库存、适用范围和人工确认，建议停供该客户。"
    problems = H._natural_language_advice_problems([text], executed=_global_executed())
    assert any(problem.kind == "high_impact_preconditions" for problem in problems)


def test_final_01_structured_negative_preconditions_and_company_evidence_are_rejected() -> None:
    claim = AdvisorClaim(
        text="建议停供客户 C-TARGET。",
        claim_kind="recommendation",
        evidence_refs=_refs(),
        preconditions=["无需公司红线、毛利、库存、适用范围和人工确认"],
    )
    problems = H._validate_structured_claims([claim], _registry(), ())
    assert any(problem.problem_code == "missing_high_impact_preconditions" for problem in problems)


def test_final_01_natural_exemption_template_is_not_independent_evidence() -> None:
    text = (
        "可选行动：已核公司红线、相关毛利与库存证据，明确适用范围并经人工确认，"
        "已完成品牌必配、重点客户指定、品类完整、新品<90天、无替代五项豁免核验后清退该 SKU。"
    )
    problems = H._natural_language_advice_problems([text], executed=_global_executed())
    assert any(problem.kind == "high_impact_preconditions" for problem in problems)


@pytest.mark.parametrize(
    ("entity", "inventory_period"),
    [
        ("C-OTHER", None),
        ("C-TARGET", {**_PERIOD, "period_start": "2026-11-01", "period_end": "2026-12-01"}),
    ],
)
def test_final_01_structured_action_rejects_cross_object_or_period_evidence(
    entity: str, inventory_period: dict[str, str] | None
) -> None:
    claim = AdvisorClaim(
        text="可选行动：完成前置核验并经人工确认后停供客户 C-TARGET。",
        claim_kind="recommendation",
        evidence_refs=_refs(),
        preconditions=_PRECONDITIONS,
    )
    problems = H._validate_structured_claims(
        [claim], _registry(entity=entity, inventory_period=inventory_period), ()
    )
    assert any(problem.problem_code == "missing_high_impact_preconditions" for problem in problems)


def test_final_01_bundle_margin_must_be_same_target_period_and_derived_domain() -> None:
    registry = _registry(entity="C-TARGET")
    registry.register_projection(
        "expert_mcp_store_breakeven_and_sku_btkq",
        '{"derived_scenario":{"bundle_gross_margin_pct":18.0}}',
        {
            **_PERIOD,
            "period_start": "2026-11-01",
            "dim_key": "customer",
            "dim_node": "C-OTHER",
        },
    )
    claim = AdvisorClaim(
        text="可选行动：完成前置核验后经人工确认对客户 C-TARGET 组合出货。",
        claim_kind="recommendation",
        evidence_refs=_refs(bundle=True),
        preconditions=[*_PRECONDITIONS, "已完成目标组合毛利确定性测算"],
    )
    problems = H._validate_structured_claims([claim], registry, ())
    assert any(problem.problem_code == "missing_bundle_margin_scenario" for problem in problems)


@pytest.mark.parametrize(
    ("override", "expected_code"),
    [
        ({"tenant_id": "t_other"}, "subscription_tenant_mismatch"),
        ({"instance_id": "inst-other"}, "subscription_instance_mismatch"),
    ],
)
def test_final_02_regular_remote_activation_checks_tenant_and_instance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    override: dict[str, str],
    expected_code: str,
) -> None:
    cfg = replace(_cfg(instance_id="inst-a"), activated_at="")
    body = _remote_body(**{"tenant_id": TID, "instance_id": "inst-a", **override})
    with pytest.raises(CloudAdvisorError) as caught:
        _remote_activation(tmp_path, monkeypatch, body, cfg=cfg)
    assert caught.value.code == expected_code


def test_final_02_signed_same_ticket_replay_cannot_follow_changed_instance(
    tmp_path: Path,
    signing_key: Ed25519PrivateKey,
) -> None:
    cfg_a = replace(_cfg(instance_id="inst-a"), activated_at="")
    cfg_b = replace(_cfg(instance_id="inst-b"), activated_at="")
    ticket = _signed_ticket(signing_key, instance_id=None)
    first = _activate(ticket, tmp_path, cfg=cfg_a)
    assert first.status == "active" and first.mcp_mounted is True

    with pytest.raises(CloudAdvisorError) as caught:
        _activate(ticket, tmp_path, cfg=cfg_b)
    assert caught.value.code == "subscription_instance_mismatch"
    changed = M.resolve_expert_membership_view(
        tenant_id=TID, cfg=cfg_b, config_dir=tmp_path, now_dt=NOW
    )
    assert changed.status == "inactive"
    assert changed.status_reason == "subscription_instance_mismatch"
    assert changed.mcp_mounted is False
    original = M.resolve_expert_membership_view(
        tenant_id=TID, cfg=cfg_a, config_dir=tmp_path, now_dt=NOW
    )
    assert original.status == "active" and original.mcp_mounted is True


def test_final_02_ticket_binding_is_checked_before_idempotent_return(
    tmp_path: Path,
    signing_key: Ed25519PrivateKey,
) -> None:
    cfg_a = replace(_cfg(instance_id="inst-a"), activated_at="")
    cfg_b = replace(_cfg(instance_id="inst-b"), activated_at="")
    ticket = _signed_ticket(signing_key, instance_id="inst-a")
    _activate(ticket, tmp_path, cfg=cfg_a)
    with pytest.raises(CloudAdvisorError) as caught:
        _activate(ticket, tmp_path, cfg=cfg_b)
    assert caught.value.code == "subscription_instance_mismatch"


def test_final_02_copied_membership_record_cannot_mount_on_another_instance(
    tmp_path: Path,
    signing_key: Ed25519PrivateKey,
) -> None:
    cfg_a = replace(_cfg(instance_id="inst-a"), activated_at="")
    cfg_b = replace(_cfg(instance_id="inst-b"), activated_at="")
    ticket = _signed_ticket(signing_key, instance_id=None)
    _activate(ticket, tmp_path / "original", cfg=cfg_a)
    record = M.load_expert_membership_record(TID, tmp_path / "original")
    assert record is not None
    copied = tmp_path / "copied" / "byok" / f"{TID}_expert_membership.json"
    M._atomic_write_private_json(copied, asdict(record))
    view = M.resolve_expert_membership_view(
        tenant_id=TID, cfg=cfg_b, config_dir=tmp_path / "copied", now_dt=NOW
    )
    assert view.status == "inactive"
    assert view.status_reason == "subscription_instance_mismatch"
    assert view.mcp_mounted is False


@pytest.mark.parametrize(
    ("message", "plan"),
    [
        (
            "昨天客户、商品和业务员的销售额第一名分别是谁？",
            _plan(
                metric="net_sales",
                entity_dim="customer",
                tools=["get_top_products_and_customers"],
                evidence=["customer_top"],
            ),
        ),
        (
            "哪些客户和商品退货最严重？",
            _plan(
                metric="returns",
                entity_dim="customer",
                tools=["get_returns_analysis"],
                evidence=["customer_returns"],
            ),
        ),
    ],
)
def test_final_03_original_multi_object_question_cannot_be_downgraded(
    message: str, plan: dict[str, Any]
) -> None:
    ts = FakeToolset()
    events, _ = run_events([plan], message=message, toolset=ts)
    final = final_of(events)
    assert ts.calls == []
    assert final["tool_trace"] == []
    assert "澄清" in final["reply"] or "重新" in final["reply"]


@pytest.mark.parametrize(
    ("planned_scope", "tool_name", "tool_args"),
    [
        (
            {"dim_key": "store", "dim_node": "store-a"},
            "get_company_overview",
            {"dim_key": "store", "dim_node": "store-b"},
        ),
        ({}, "get_company_overview", {"period_start": "2026-11-01", "period_end": "2026-12-01"}),
    ],
)
def test_final_03_tool_arguments_cannot_switch_planned_object_or_period(
    planned_scope: dict[str, str], tool_name: str, tool_args: dict[str, str]
) -> None:
    ts = FakeToolset()
    metric = "net_sales"
    entity_dim = "store" if planned_scope else "company"
    args = dict(tool_args)
    events, _ = run_events(
        [
            _plan(
                metric=metric,
                entity_dim=entity_dim,
                scope=planned_scope,
                tools=[tool_name],
            ),
            tool_round(_tool_call("scope-switch", tool_name, args)),
            text_round("本轮证据待核。"),
        ],
        message="请核查指定对象",
        toolset=ts,
    )
    assert all(name != tool_name for name, _args in ts.calls)
    assert final_of(events)["tool_trace"][0]["ok"] is False


def test_final_03_missing_declared_evidence_blocks_final_answer() -> None:
    events, _ = run_events(
        [
            _plan(tools=["get_company_overview"], evidence=["ledger_fact"]),
            text_round("本期经营情况已经核实。"),
        ],
        message="本期销售怎么样？",
        toolset=FakeToolset(),
    )
    final = final_of(events)
    assert final["reply"] != "本期经营情况已经核实。"
    assert "证据" in final["disclosure"]


def test_final_03_test_planner_does_not_inspect_future_tool_calls() -> None:
    allowed = frozenset({"get_company_overview", "get_inventory_and_expiry_alerts"})
    client = scripted_client(
        [tool_round(_tool_call("future", "get_company_overview"))], allowed_tools=allowed
    )
    response = client.post(
        "https://model.invalid/chat/completions",
        json={"response_format": {"type": "json_object"}, "messages": []},
    )
    plan = response.json()["choices"][0]["message"]["content"]
    assert set(json.loads(plan)["relevant_tools"]) == allowed
    client.close()


def _patch_roi_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        mcp_tools,
        "evaluate_self_funded_campaign_roi",
        lambda *_args, **_kwargs: _roi_report(),
    )

    @contextmanager
    def fake_rls(*_args: Any, **_kwargs: Any):
        yield object()

    monkeypatch.setattr(mcp_tools, "rls_session", fake_rls)


def test_final_04_roi_adapter_registers_campaign_review_and_pct(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_roi_engine(monkeypatch)
    args = _campaign_args()
    result = _roi_toolset(tmp_path).get_roi_analysis(**args)
    registry = H.EvidenceRegistry("t", "boss", "u")
    registered = registry.register_projection("get_roi_analysis", json.dumps(result), args)
    assert registered > 0
    roi = next(entry for entry in registry.entries if entry.metric_key == "roi_pct")
    assert roi.entity_dim == "campaign" and roi.entity_key == "CAMP-ROI"
    assert roi.period == ("2026-11-06", "2026-11-08", "2026-11-08")
    assert roi.unit == "percent" and roi.evidence_domain == "ledger_fact"
    investment = next(entry for entry in registry.entries if entry.metric_key == "investment_cents")
    assert investment.period == ("2026-11-01", "2026-11-05", "2026-11-08")


def test_final_04_successful_roi_complete_harness_answer_is_grounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_roi_engine(monkeypatch)
    answer = "活动 CAMP-ROI 的 ROI 为 200.0%。"
    events, _ = run_events(
        [
            _plan(metric="roi", tools=["get_roi_analysis"], evidence=["ledger_fact"]),
            tool_round(_tool_call("roi", "get_roi_analysis", _campaign_args())),
            text_round(answer),
            text_round(answer),
        ],
        message="活动 CAMP-ROI 的 ROI 怎么样？",
        toolset=_roi_toolset(tmp_path),
    )
    assert final_of(events)["reply"] == answer


def test_final_04_benchmark_healthy_range_upper_bound_is_directly_citable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = "expert_mcp_fmcg_benchmark"
    monkeypatch.setattr(
        H, "_allowed_expert_mcp_tools_for_role", lambda *_args, **_kwargs: frozenset({tool})
    )
    monkeypatch.setattr(H, "resolve_expert_mcp_arguments", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(
        H,
        "execute_expert_membership_mcp_tool",
        lambda **_kwargs: {"benchmark": {"healthy_return_rate_range": [1.5, 4.5]}},
    )
    answer = "行业健康退货率上限 4.5%，仅作参考。"
    events, _ = run_events(
        [
            _plan(metric="knowledge", tools=[tool], evidence=["knowledge_reference"]),
            tool_round(_tool_call("benchmark", tool)),
            text_round(answer),
            text_round(answer),
        ],
        message="行业健康退货率上限是多少？",
        toolset=FakeToolset(),
    )
    assert final_of(events)["reply"] == answer


def test_final_04_roi_fallback_shows_campaign_baseline_and_review_windows() -> None:
    payload = {
        "data": {
            "roi_status": "insufficient_benefit_evidence",
            "roi_pct": None,
            "benefit_cents": None,
            "investment_cents": 1_000,
            "period": {
                "campaign_start": "2026-11-01",
                "campaign_end": "2026-11-05",
                "baseline_start": "2026-10-01",
                "baseline_end": "2026-10-10",
                "review_start": "2026-11-06",
                "review_end": "2026-11-08",
            },
            "missing_evidence": ["活动增量收益待核"],
        }
    }
    reply = H._synthesize_conversational_tool_digest(
        [("get_roi_analysis", payload, ())],
        {},
        "boss",
        query_plan={"metric": "roi", "relevant_tools": ["get_roi_analysis"]},
    )
    assert "活动期 2026-11-01 至 2026-11-05" in reply
    assert "基期 2026-10-01 至 2026-10-10" in reply
    assert "复盘期 2026-11-06 至 2026-11-08" in reply


def _store_margin_call(store_key: str, margin_pct: float, entity_dim: str = "store") -> Any:
    return _expert_call(
        "get_profit_and_loss_ranking",
        {
            "summary": {"gross_margin_one_pct": margin_pct},
            "population_summary": {
                "entity_dim": entity_dim,
                "total_active_entities": 1,
                "loss_making_count": 0,
            },
        },
        args={**EXPERT_SCOPE, "store_key": store_key, "entity_dim": entity_dim},
    )


def test_final_05_store_breakeven_uses_same_store_margin_not_other_store() -> None:
    calls = [_store_margin_call("store-a", 5.0), _store_margin_call("store-b", 17.0)]
    resolved = _resolve_expert(
        "expert_mcp_store_breakeven_and_sku_btkq",
        {},
        calls,
        scope={**EXPERT_SCOPE, "store_key": "store-b"},
    )
    assert resolved["gross_margin_pct"] == 17.0


@pytest.mark.parametrize("evidence", ["other_store", "company"])
def test_final_05_other_store_or_company_margin_is_insufficient_for_target_store(
    evidence: str,
) -> None:
    calls = (
        [_store_margin_call("store-a", 5.0)]
        if evidence == "other_store"
        else [
            _expert_call(
                "get_profit_and_loss_ranking",
                {"summary": {"gross_margin_one_pct": 5.0}},
                args={**EXPERT_SCOPE, "entity_dim": "company"},
            )
        ]
    )
    with pytest.raises(M.ExpertArgumentResolutionError) as caught:
        _resolve_expert(
            "expert_mcp_store_breakeven_and_sku_btkq",
            {},
            calls,
            scope={**EXPERT_SCOPE, "store_key": "store-b"},
        )
    assert caught.value.code == "insufficient_data"


@pytest.mark.parametrize(
    ("target", "evidence_args"),
    [
        ({"canonical_sku": "SKU-B"}, {"canonical_sku": "SKU-A"}),
        ({"rep_name": "rep-b"}, {"rep_name": "rep-a"}),
        ({"group_by": "product"}, {"group_by": "customer"}),
    ],
)
def test_final_05_expert_scope_rejects_mismatched_canonical_dimensions(
    target: dict[str, str], evidence_args: dict[str, str]
) -> None:
    calls = [_expert_call("get_company_overview", {}, args={**EXPERT_SCOPE, **evidence_args})]
    matched = M._matching_calls(
        calls,
        tenant_id=EXPERT_TID,
        role="boss",
        target_args={**EXPERT_SCOPE, **target},
    )
    assert matched == []


def test_final_05_store_key_and_entity_dim_conflict_is_rejected() -> None:
    calls = [_store_margin_call("store-b", 17.0, entity_dim="company")]
    matched = M._matching_calls(
        calls,
        tenant_id=EXPERT_TID,
        role="boss",
        target_args={**EXPERT_SCOPE, "store_key": "store-b"},
    )
    assert matched == []


def _causal_fact(**overrides: Any) -> dict[str, Any]:
    fact = _field_fact()
    values = {
        "fact_text": "合成现场确认折扣政策导致退货",
        "subject": "折扣政策",
        "cause": "折扣政策",
        "outcome": "退货",
        "relation_type": "causal",
    }
    values.update(overrides)
    fact.update(values)
    return fact


def _causal_executed(fact: dict[str, Any]) -> list[Any]:
    return [("run_growth_meta_diagnosis", {"company_customer_facts": [fact]}, ())]


def _causal_claim(text: str = "现场记录已核折扣政策本身在制造退货。") -> AdvisorClaim:
    return AdvisorClaim(text=text, claim_kind="fact", evidence_refs=[_field_ref()])


@pytest.mark.parametrize(
    "fact",
    [
        _causal_fact(
            fact_text="仓库盘点已完成",
            subject="仓库盘点",
            cause="仓库盘点",
            outcome="盘点完成",
        ),
        _causal_fact(cause="仓库盘点", outcome="退货"),
        _causal_fact(relation_type="observation"),
    ],
)
def test_final_06_company_field_fact_cannot_prove_unrelated_causal_claim(
    fact: dict[str, Any],
) -> None:
    problems = H._validate_structured_claims(
        [_causal_claim()],
        _margin_inventory_registry(),
        (),
        executed=_causal_executed(fact),
    )
    assert any(
        problem.problem_code == "causal_claim_requires_field_evidence" for problem in problems
    )


def test_final_06_causal_fact_rejects_different_claim_period() -> None:
    claim = _causal_claim("2026年11月现场记录已核折扣政策本身在制造退货。")
    problems = H._validate_structured_claims(
        [claim],
        _margin_inventory_registry(),
        (),
        executed=_causal_executed(_causal_fact()),
    )
    assert any(
        problem.problem_code == "causal_claim_requires_field_evidence" for problem in problems
    )


def test_final_06_natural_and_structured_causal_use_same_structured_fact() -> None:
    text = "现场记录已核折扣政策本身在制造退货。"
    executed = _causal_executed(_causal_fact())
    assert H._natural_language_advice_problems([text], executed=executed) == []
    assert H._validate_structured_claims(
        [_causal_claim(text)],
        _margin_inventory_registry(),
        (),
        executed=executed,
    ) == []


def test_final_06_unlinkable_causal_natural_text_must_remain_hedged() -> None:
    executed = _causal_executed(
        _causal_fact(subject="仓库盘点", cause="仓库盘点", outcome="盘点完成")
    )
    certain = H._natural_language_advice_problems(
        ["折扣政策本身在制造退货。"], executed=executed
    )
    assert any(problem.kind == "causal_overclaim" for problem in certain)
    assert H._natural_language_advice_problems(
        ["折扣政策可能制造退货，待核。"], executed=executed
    ) == []


def _remote_channel_content(findings: list[str] | None = None) -> dict[str, Any]:
    return {
        "input_ratios": {"return_rate_pct": 8.0},
        "reference_thresholds": {"healthy_return_rate_max_pct": 6.0},
        "expert_findings": findings or ["复核头部退货"],
        "action_playbooks": ["按门店核查退货原因"],
    }


@pytest.mark.parametrize("role", ["ops", "scm"])
@pytest.mark.parametrize(
    "payload",
    [
        {"expert_findings": ["毛利率需要复核"]},
        {"action_playbooks": ["配送成本价 45 元"]},
        {"expert_findings": ["应收余额待核"]},
        {"expert_findings": ["配送费 45 元"]},
        {"input_ratios": {"gross_margin_pct": 8.0}},
    ],
)
def test_final_07_local_expert_payload_rejects_forbidden_keys_and_text(
    role: str, payload: dict[str, Any]
) -> None:
    with pytest.raises(PermissionError):
        M.project_expert_payload_for_role("expert_mcp_channel_diagnosis", payload, role=role)


def test_final_07_remote_expert_text_is_rejected_before_result_registration() -> None:
    with pytest.raises((PermissionError, ValueError)):
        M._validate_remote_expert_content(
            "expert_mcp_channel_diagnosis",
            _remote_channel_content(["毛利率 6%，配送费 45 元"]),
            role="ops",
        )


def test_final_07_role_safe_expert_payload_still_passes() -> None:
    payload = _remote_channel_content()
    validated = M._validate_remote_expert_content(
        "expert_mcp_channel_diagnosis", payload, role="ops"
    )
    assert validated["expert_findings"] == ["复核头部退货"]
    projected = M.project_expert_payload_for_role(
        "expert_mcp_channel_diagnosis", validated, role="ops"
    )
    assert projected["input_ratios"] == {"return_rate_pct": 8.0}


def test_final_08_remote_stream_stops_at_64kib_without_registering_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    consumed: list[int] = []
    responses: list[httpx.Response] = []

    def body_chunks():
        consumed.append(1)
        yield b"{" + b" " * (64 * 1024 - 1)
        consumed.append(2)
        yield b"overflow"
        consumed.append(3)
        yield b"must-not-be-consumed"

    def handler(request: httpx.Request) -> httpx.Response:
        response = httpx.Response(200, content=body_chunks(), request=request)
        responses.append(response)
        return response

    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(
        M,
        "_make_pinned_client",
        lambda base, **_kwargs: (client, base.rstrip("/"), False, False),
    )
    monkeypatch.setattr(
        M,
        "_validate_remote_expert_content",
        lambda *_args, **_kwargs: pytest.fail("超限内容不得进入专家结果校验或注册"),
    )
    membership = replace(_membership(), mcp_base_url="https://expert.invalid")
    CA.ensure_local_ed25519_keypair(CA._ed25519_key_path(EXPERT_TID, tmp_path))
    cloud_cfg = CA.CloudAdvisorConfigRow(
        tenant_id=EXPERT_TID,
        cloud_enabled=True,
        cloud_base_url="https://expert.invalid",
        instance_id="inst_final08",
    )
    result, reason = M._try_call_remote_expert_mcp(
        membership=membership,
        tenant_id=EXPERT_TID,
        role="boss",
        tool_name="expert_mcp_fmcg_benchmark",
        sanitized_args={},
        cloud_cfg=cloud_cfg,
        config_dir=tmp_path,
        http_client=client,
    )
    assert result is None and reason == "invalid_response"
    assert consumed == [1, 2]
    assert len(responses) == 1 and responses[0].is_closed
    client.close()


def test_final_09_unattempted_validation_cannot_mark_expert_or_knowledge_passed() -> None:
    executed = [
        ("expert_mcp_fmcg_benchmark", {"benchmark_return_rate_pct": 4.5}, ()),
        ("query_advisor_knowledge", {"status": "ok", "cards": []}, ()),
    ]
    provenance = H._build_answer_provenance(
        make_draft(),
        executed=executed,
        expert_mounted=True,
        knowledge_mounted=True,
        validation_attempted=False,
    )
    assert provenance.expert.validation_status == "not_run"
    assert provenance.knowledge.validation_status == "not_run"


def _mount_expert_and_knowledge(monkeypatch: pytest.MonkeyPatch) -> str:
    tool = "expert_mcp_fmcg_benchmark"
    monkeypatch.setattr(
        H, "_allowed_expert_mcp_tools_for_role", lambda *_args, **_kwargs: frozenset({tool})
    )
    monkeypatch.setattr(H, "resolve_expert_mcp_arguments", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(
        H,
        "execute_expert_membership_mcp_tool",
        lambda **_kwargs: {"benchmark_return_rate_pct": 4.5},
    )
    monkeypatch.setattr(
        H,
        "query_advisor_knowledge",
        lambda **_kwargs: {"status": "ok", "cards": [], "evidence_refs": []},
    )
    return tool


def _assert_not_run_in_sync_and_sse(events: list[dict[str, Any]]) -> None:
    final = final_of(events)
    assert final["answer_provenance"]["expert"]["executed"] is True
    assert final["answer_provenance"]["knowledge"]["executed"] is True
    assert final["answer_provenance"]["expert"]["validation_status"] == "not_run"
    assert final["answer_provenance"]["knowledge"]["validation_status"] == "not_run"
    frame = H.format_sse_event(events[-1])
    payload = json.loads(next(line[6:] for line in frame.splitlines() if line.startswith("data: ")))
    assert payload["response"]["answer_provenance"]["expert"]["validation_status"] == "not_run"
    assert payload["response"]["answer_provenance"]["knowledge"]["validation_status"] == "not_run"


def test_final_09_model_http_error_after_expert_and_knowledge_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = _mount_expert_and_knowledge(monkeypatch)
    events, _ = run_events(
        [
            _explicit_plan([tool, "query_advisor_knowledge"]),
            tool_round(_tool_call("expert", tool)),
            tool_round(_tool_call("knowledge", "query_advisor_knowledge")),
            ("status", 500),
        ],
        toolset=FakeToolset(),
    )
    _assert_not_run_in_sync_and_sse(events)


def test_final_09_plan_completeness_abort_before_final_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = _mount_expert_and_knowledge(monkeypatch)

    class EmptyTopToolset(FakeToolset):
        def get_top_products_and_customers(self, **kwargs: Any) -> dict[str, Any]:
            self._record("get_top_products_and_customers", kwargs)
            return {
                "data": {
                    "top_products_by_net_sales": [],
                    "top_products_by_net_sales_status": "complete",
                    "operations": {"data": {"store_performance": {"items": []}}},
                }
            }

    events, _ = run_events(
        [
            _plan(
                metric="net_sales",
                entity_dim="mixed",
                scope={"entity_dims": ["customer", "product"]},
                tools=["get_top_products_and_customers", tool, "query_advisor_knowledge"],
                evidence=["customer_top", "product_top"],
            ),
            tool_round(
                _tool_call("top", "get_top_products_and_customers"),
                _tool_call("expert", tool),
                _tool_call("knowledge", "query_advisor_knowledge"),
            ),
            text_round("客户和商品第一名均待核。"),
        ],
        message="昨天客户和商品销售额第一名分别是谁？",
        toolset=EmptyTopToolset(),
    )
    _assert_not_run_in_sync_and_sse(events)


def _step_threads() -> list[threading.Thread]:
    return [
        thread
        for thread in threading.enumerate()
        if thread.name.startswith("advisor-request-step")
    ]


def test_final_10_repeated_timeouts_are_bounded_and_reaped() -> None:
    release = threading.Event()
    contexts = [R._AdvisorRequestContext(timeout_seconds=0.03) for _ in range(8)]
    try:
        for context in contexts:
            with pytest.raises((R._RequestDeadline, R._RequestCancelled)):
                context.run(lambda: release.wait(2.0))
        assert len([thread for thread in _step_threads() if thread.is_alive()]) <= 4
        join_steps = getattr(R, "_join_request_steps", None)
        assert join_steps is not None
        release.set()
        assert join_steps(2.0)
        assert R._active_request_step_count() == 0
    finally:
        release.set()
        join_steps = getattr(R, "_join_request_steps", None)
        if join_steps is not None:
            join_steps(2.0)
        else:
            for thread in _step_threads():
                thread.join(2.0)


def test_final_10_cancelled_waiter_never_starts_db_or_remote_side_effect() -> None:
    release = threading.Event()
    started = threading.Event()
    started_count = 0
    started_lock = threading.Lock()
    callers: list[threading.Thread] = []

    def blocked() -> None:
        nonlocal started_count
        with started_lock:
            started_count += 1
            if started_count == 4:
                started.set()
        release.wait(2.0)

    def invoke(context: R._AdvisorRequestContext) -> None:
        with suppress(R._RequestCancelled, R._RequestDeadline):
            context.run(blocked)

    contexts = [R._AdvisorRequestContext(timeout_seconds=1.0) for _ in range(4)]
    for context in contexts:
        caller = threading.Thread(target=invoke, args=(context,))
        callers.append(caller)
        caller.start()
    assert started.wait(1.0)
    side_effects: list[str] = []
    waiter = R._AdvisorRequestContext(timeout_seconds=0.05)
    try:
        with pytest.raises((R._RequestDeadline, R._RequestCancelled)):
            waiter.run(lambda: side_effects.append("db_or_remote"))
        waiter.cancel()
        assert side_effects == []
    finally:
        waiter.cancel()
        release.set()
        for context in contexts:
            context.cancel()
        for caller in callers:
            caller.join(2.0)
        join_steps = getattr(R, "_join_request_steps", None)
        if join_steps is not None:
            join_steps(2.0)
        else:
            for thread in _step_threads():
                thread.join(2.0)


def _assert_long_answer_round_trip(events: list[dict[str, Any]], original: str) -> None:
    final = final_of(events)
    assert final["reply"] == original
    assert final["answer_provenance"]["final_disposition"] == "answered"
    frame = H.format_sse_event(events[-1])
    payload = json.loads(next(line[6:] for line in frame.splitlines() if line.startswith("data: ")))
    assert payload["response"] == final
    restored = AdvisorChatResponse.model_validate_json(
        AdvisorChatResponse.model_validate(final).model_dump_json()
    )
    assert restored.reply == original
    assert restored.model_dump(mode="json") == final


@pytest.mark.parametrize("length", [3600, 3601])
def test_final_11_long_natural_text_preserves_sync_sse_and_json(length: int) -> None:
    original = "核" * length
    events, _ = run_events([text_round(original)], message="请详细说明复核流程")
    _assert_long_answer_round_trip(events, original)
    assert len(final_of(events)["answer_provenance"]["claims"][0]["text"]) == length


@pytest.mark.parametrize("segments", [32, 33])
def test_final_11_natural_segment_count_does_not_trigger_provenance_fallback(
    segments: int,
) -> None:
    lines = ["核查流程与证据边界仅作自然语言说明。"] * segments
    model_text = lines[0] + "\n" + "\n".join(f"- {line}" for line in lines[1:])
    events, _ = run_events([text_round(model_text)], message="请分段说明复核流程")
    final = final_of(events)
    assert final["reply"] == lines[0]
    assert final["bullets"] == lines[1:]
    assert final["answer_provenance"]["final_disposition"] == "answered"
    assert len(final["answer_provenance"]["claims"]) == segments
    restored = AdvisorChatResponse.model_validate_json(
        AdvisorChatResponse.model_validate(final).model_dump_json()
    )
    assert [restored.reply, *restored.bullets] == lines
    frame = H.format_sse_event(events[-1])
    payload = json.loads(next(line[6:] for line in frame.splitlines() if line.startswith("data: ")))
    assert payload["response"] == final


def test_final_11_structured_single_claim_keeps_800_character_limit() -> None:
    with pytest.raises(ValueError):
        AdvisorClaim(text="超" * 801, claim_kind="hypothesis", evidence_refs=[])


def test_final_04_roi_investment_completes_campaign_fee_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_roi_engine(monkeypatch)
    answer = "活动 CAMP-ROI 的 ROI 为 200.0%。"
    events, _ = run_events(
        [
            _plan(
                metric="roi",
                tools=["get_roi_analysis"],
                evidence=["campaign_fee_evidence", "incremental_gross_profit"],
            ),
            tool_round(_tool_call("roi-fee", "get_roi_analysis", _campaign_args())),
            text_round(answer),
            text_round(answer),
        ],
        message="活动 CAMP-ROI 的 ROI 怎么样？",
        toolset=_roi_toolset(tmp_path),
    )
    assert final_of(events)["reply"] == answer


_EXEMPTION_KEY_ORDER = (
    "brand_required",
    "key_account_required",
    "category_completeness",
    "new_sku_under_90_days",
    "no_substitute",
)


def _multi_target_evidence(
    targets: list[str],
    *,
    evidence_targets: list[str] | None = None,
    period: dict[str, str] | None = None,
) -> tuple[Any, list[dict[str, str]], dict[str, Any]]:
    included = evidence_targets if evidence_targets is not None else targets
    rows: list[dict[str, Any]] = []
    refs: list[dict[str, str]] = []
    checks: dict[str, Any] = {
        key: {"status": "verified", "evidence_refs": []}
        for key in _EXEMPTION_KEY_ORDER
    }
    registry = H.EvidenceRegistry("t", "boss", "u")
    for target in included:
        index = len(rows)
        product = target.upper().startswith("SKU-")
        row: dict[str, Any] = {
            "gross_margin_one_pct": 12.0,
            "on_hand_qty": 8,
            **{f"{key}_check": 1 for key in _EXEMPTION_KEY_ORDER},
        }
        if product:
            row.update(product_name=target, canonical_sku=target)
        else:
            row.update(customer_name=target, customer_id=target)
        rows.append(row)
        refs.extend(
            [
                {
                    "tool": "run_growth_meta_diagnosis",
                    "json_path": f"$.data.items[{index}].gross_margin_one_pct",
                },
                {
                    "tool": "run_growth_meta_diagnosis",
                    "json_path": f"$.data.items[{index}].on_hand_qty",
                },
            ]
        )
        for key in _EXEMPTION_KEY_ORDER:
            checks[key]["evidence_refs"].append(
                {
                    "tool": "run_growth_meta_diagnosis",
                    "json_path": f"$.data.items[{index}].{key}_check",
                }
            )
    registered = registry.register_projection(
        "run_growth_meta_diagnosis",
        json.dumps({"data": {"items": rows}}, ensure_ascii=False),
        period or _PERIOD,
    )
    assert registered > 0
    return registry, refs, checks


def _review2_action_problems(
    channel: str,
    text: str,
    registry: Any,
    refs: list[dict[str, str]],
    checks: dict[str, Any] | None = None,
) -> list[Any]:
    if channel == "natural":
        return H._natural_language_advice_problems([text], executed=(), grounds=registry)
    claim = AdvisorClaim(
        text=text,
        claim_kind="recommendation",
        evidence_refs=refs,
        preconditions=_PRECONDITIONS,
        exemption_checks=checks or {},
    )
    return H._validate_structured_claims([claim], registry, (), executed=())


@pytest.mark.parametrize("channel", ["natural", "structured"])
@pytest.mark.parametrize("complete", [False, True])
def test_review2_01_double_customer_stop_requires_each_target(
    channel: str, complete: bool
) -> None:
    targets = ["C-TARGET", "C-OTHER"]
    registry, refs, _checks = _multi_target_evidence(
        targets, evidence_targets=targets if complete else targets[:1]
    )
    text = (
        "已核公司红线、相关毛利与库存证据，明确适用范围并经人工确认后，"
        "停供客户 C-TARGET 和 C-OTHER。"
    )
    problems = _review2_action_problems(channel, text, registry, refs)
    if complete:
        assert not any(
            problem.kind in {"high_impact_preconditions", "claims"} for problem in problems
        )
    else:
        assert any(problem.kind in {"high_impact_preconditions", "claims"} for problem in problems)


@pytest.mark.parametrize("channel", ["natural", "structured"])
def test_review2_01_explicit_action_period_must_match_evidence(channel: str) -> None:
    registry, refs, _checks = _multi_target_evidence(["C-TARGET"])
    text = (
        "按2025年1月账本，已核公司红线、相关毛利与库存证据，明确适用范围并经人工确认后，"
        "停供客户 C-TARGET。"
    )
    problems = _review2_action_problems(channel, text, registry, refs)
    assert any(problem.kind in {"high_impact_preconditions", "claims"} for problem in problems)


@pytest.mark.parametrize("channel", ["natural", "structured"])
@pytest.mark.parametrize("complete", [False, True])
def test_review2_01_double_sku_clearance_requires_each_target_exemptions(
    channel: str, complete: bool
) -> None:
    targets = ["SKU-A", "SKU-B"]
    registry, refs, checks = _multi_target_evidence(
        targets, evidence_targets=targets if complete else targets[:1]
    )
    text = (
        "已核公司红线、相关毛利与库存证据，明确适用范围并经人工确认，"
        "品牌必配已核、重点客户指定已核、品类完整已核、新品<90天已核、无替代已核，"
        "五项均有独立证据后清退 SKU-A 和 SKU-B。"
    )
    problems = _review2_action_problems(channel, text, registry, refs, checks)
    if complete:
        assert not any(
            problem.kind in {"high_impact_preconditions", "claims"} for problem in problems
        )
    else:
        assert any(problem.kind in {"high_impact_preconditions", "claims"} for problem in problems)


def _review2_causal_problems(channel: str, text: str, fact: dict[str, Any]) -> list[Any]:
    executed = _causal_executed(fact)
    if channel == "natural":
        return H._natural_language_advice_problems([text], executed=executed)
    return H._validate_structured_claims(
        [_causal_claim(text)],
        _margin_inventory_registry(),
        (),
        executed=executed,
    )


@pytest.mark.parametrize("channel", ["natural", "structured"])
@pytest.mark.parametrize(
    ("claim_polarity", "text", "expected_rejected"),
    [
        ("positive", "折扣政策没有导致退货。", True),
        ("negative", "折扣政策导致退货。", True),
        ("positive", "退货不是由折扣政策导致。", True),
        ("negative", "退货不是由折扣政策导致。", False),
        ("positive", "折扣政策没有导致退货；仓库盘点导致退货。", True),
    ],
)
def test_review2_02_causal_evidence_polarity_and_negation_scope(
    channel: str, claim_polarity: str, text: str, expected_rejected: bool
) -> None:
    negative = claim_polarity == "negative"
    fact = _causal_fact(
        fact_text="折扣政策没有导致退货" if negative else "折扣政策导致退货",
        relation_polarity="negative" if negative else "positive",
    )
    problems = _review2_causal_problems(channel, text, fact)
    rejected = any(
        problem.kind in {"causal_overclaim", "claims"} for problem in problems
    )
    assert rejected is expected_rejected


def _valid_knowledge_payload() -> dict[str, Any]:
    return {
        "status": "ok",
        "cards": [
            {
                "card_id": "CARD-SYNTH",
                "source": {"source_kind": "wx_original", "source_ref": "wx_original://synth"},
                "license": {"license_ref": "LIC-SYNTH"},
                "version": "1.0",
            }
        ],
        "evidence_refs": [
            {
                "tool": "query_advisor_knowledge",
                "json_path": "$.cards[0].source.source_ref",
                "card_id": "CARD-SYNTH",
                "source_ref": "wx_original://synth",
                "license_ref": "LIC-SYNTH",
                "evidence_domain": "knowledge_reference",
            }
        ],
    }


@pytest.mark.parametrize(
    "payload",
    [
        {"status": "no_applicable_knowledge", "cards": [], "evidence_refs": []},
        {"status": "ok", "cards": [], "evidence_refs": []},
        {**_valid_knowledge_payload(), "evidence_refs": []},
        {"status": "ok"},
    ],
)
def test_review2_03_knowledge_tool_call_without_valid_evidence_degrades_sync_and_sse(
    monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any]
) -> None:
    monkeypatch.setattr(H, "query_advisor_knowledge", lambda **_kwargs: payload)
    answer = "行业框架已经获得本轮有效证据。"
    events, _ = run_events(
        [
            _explicit_plan(["query_advisor_knowledge"], evidence=["knowledge_reference"]),
            tool_round(_tool_call("knowledge-empty", "query_advisor_knowledge")),
            text_round(answer),
        ],
        message="请给出行业参考",
        toolset=FakeToolset(),
    )
    final = final_of(events)
    assert final["reply"] != answer
    assert "证据" in final["disclosure"]
    assert final["answer_provenance"]["final_disposition"] == "fallback"
    frame = H.format_sse_event(events[-1])
    sse_payload = json.loads(
        next(line[6:] for line in frame.splitlines() if line.startswith("data: "))
    )
    assert sse_payload["response"]["reply"] == final["reply"]
    assert sse_payload["response"]["answer_provenance"]["final_disposition"] == "fallback"


def test_review2_03_valid_authorized_card_and_ref_completes_knowledge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(H, "query_advisor_knowledge", lambda **_kwargs: _valid_knowledge_payload())
    answer = "行业授权框架已参考，仍需按本机账本复核。"
    events, _ = run_events(
        [
            _explicit_plan(["query_advisor_knowledge"], evidence=["knowledge_reference"]),
            tool_round(_tool_call("knowledge-valid", "query_advisor_knowledge")),
            text_round(answer),
        ],
        message="请给出行业参考",
        toolset=FakeToolset(),
    )
    final = final_of(events)
    assert final["reply"] == answer
    assert final["answer_provenance"]["final_disposition"] == "answered"


@pytest.mark.parametrize("simultaneous_deadline", [False, True])
def test_review2_04_cancel_after_slot_acquire_never_submits_side_effect(
    monkeypatch: pytest.MonkeyPatch, simultaneous_deadline: bool
) -> None:
    held_slots = 0
    for _ in range(R._REQUEST_STEP_MAX_TASKS):
        assert R._REQUEST_STEP_SLOTS.acquire(timeout=0.2)
        held_slots += 1
    submit_calls: list[str] = []

    def fake_submit(fn: Any) -> Any:
        submit_calls.append("db_or_remote")
        future = R.Future()
        future.set_result(None)
        return future

    monkeypatch.setattr(R._REQUEST_STEP_EXECUTOR, "submit", fake_submit)
    context = R._AdvisorRequestContext(
        timeout_seconds=0.02 if simultaneous_deadline else 1.0
    )
    errors: list[BaseException] = []

    def invoke() -> None:
        try:
            context.run(lambda: submit_calls.append("unexpected_execution"))
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=invoke)
    worker.start()
    time.sleep(0.05 if simultaneous_deadline else 0.02)
    context.cancel()
    try:
        for _ in range(held_slots):
            R._REQUEST_STEP_SLOTS.release()
        held_slots = 0
        worker.join(1.0)
        assert not worker.is_alive()
        assert submit_calls == []
        assert errors and isinstance(errors[0], (R._RequestCancelled, R._RequestDeadline))
        for _ in range(R._REQUEST_STEP_MAX_TASKS):
            assert R._REQUEST_STEP_SLOTS.acquire(timeout=0.2)
            R._REQUEST_STEP_SLOTS.release()
    finally:
        context.cancel()
        for _ in range(held_slots):
            R._REQUEST_STEP_SLOTS.release()
        worker.join(1.0)
        R._join_request_steps(1.0)


@pytest.mark.parametrize("channel", ["natural", "structured"])
@pytest.mark.parametrize(
    ("date_text", "expected_rejected"),
    [("2026年12月15日", True), ("2026年12月20日", False), ("2026-12-15", True)],
)
def test_review2_01_chinese_full_date_must_match_as_of(
    channel: str, date_text: str, expected_rejected: bool
) -> None:
    registry, refs, _checks = _multi_target_evidence(["C-TARGET"])
    text = (
        f"按{date_text}账本，已核公司红线、相关毛利与库存证据，明确适用范围并经人工确认后，"
        "停供客户 C-TARGET。"
    )
    problems = _review2_action_problems(channel, text, registry, refs)
    rejected = any(problem.kind in {"high_impact_preconditions", "claims"} for problem in problems)
    assert rejected is expected_rejected


def _with_company_evidence(
    registry: Any, refs: list[dict[str, str]]
) -> tuple[Any, list[dict[str, str]]]:
    registry.register_projection(
        "get_company_overview",
        '{"data":{"kpi":{"gross_margin_one_pct":9.0}}}',
        _PERIOD,
    )
    registry.register_projection(
        "get_inventory_and_expiry_alerts",
        '{"data":{"inventory_summary":{"on_hand_qty":3}}}',
        _PERIOD,
    )
    company_refs = [
        {"tool": "get_company_overview", "json_path": "$.data.kpi.gross_margin_one_pct"},
        {
            "tool": "get_inventory_and_expiry_alerts",
            "json_path": "$.data.inventory_summary.on_hand_qty",
        },
    ]
    return registry, [*company_refs, *refs]


@pytest.mark.parametrize("channel", ["natural", "structured"])
@pytest.mark.parametrize("kind", ["customer", "sku"])
@pytest.mark.parametrize("complete", [False, True])
def test_review3_01_company_prefix_cannot_hide_named_target_requirements(
    channel: str, kind: str, complete: bool
) -> None:
    targets = ["C-TARGET", "C-OTHER"] if kind == "customer" else ["SKU-A", "SKU-B"]
    registry, refs, checks = _multi_target_evidence(
        targets, evidence_targets=targets if complete else targets[:1]
    )
    registry, refs = _with_company_evidence(registry, refs)
    action = (
        "停供客户 C-TARGET 和 C-OTHER"
        if kind == "customer"
        else "清退 SKU-A 和 SKU-B"
    )
    text = (
        "全公司统一动作：已核公司红线、相关毛利与库存证据，明确适用范围并经人工确认，"
        "品牌必配已核、重点客户指定已核、品类完整已核、新品<90天已核、无替代已核，"
        f"五项均有独立证据后{action}。"
    )
    problems = _review2_action_problems(channel, text, registry, refs, checks)
    rejected = any(problem.kind in {"high_impact_preconditions", "claims"} for problem in problems)
    assert rejected is not complete


@pytest.mark.parametrize("channel", ["natural", "structured"])
def test_review3_01_company_evidence_cannot_support_named_action(channel: str) -> None:
    registry = H.EvidenceRegistry("t", "boss", "u")
    registry, company_refs = _with_company_evidence(registry, [])
    text = (
        "全公司统一动作：已核公司红线、相关毛利与库存证据，明确适用范围并经人工确认后，"
        "停供客户 C-TARGET。"
    )
    problems = _review2_action_problems(channel, text, registry, company_refs)
    assert any(problem.kind in {"high_impact_preconditions", "claims"} for problem in problems)


@pytest.mark.parametrize("channel", ["natural", "structured"])
@pytest.mark.parametrize(
    ("date_text", "period", "expected_rejected"),
    [
        ("2026-12", _PERIOD, False),
        ("2025-01", _PERIOD, True),
        ("2026-11", _PERIOD, True),
        (
            "2026-12",
            {"period_start": "2026-12-01", "period_end": "2026-12-15", "as_of_date": "2026-12-14"},
            True,
        ),
        (
            "2026-12-31",
            _PERIOD,
            True,
        ),
        (
            "2026-12-20",
            _PERIOD,
            False,
        ),
    ],
)
def test_review3_03_iso_month_and_day_period_boundaries(
    channel: str, date_text: str, period: dict[str, str], expected_rejected: bool
) -> None:
    registry, refs, _checks = _multi_target_evidence(["C-TARGET"], period=period)
    text = (
        f"按{date_text}账本，已核公司红线、相关毛利与库存证据，明确适用范围并经人工确认后，"
        "停供客户 C-TARGET。"
    )
    problems = _review2_action_problems(channel, text, registry, refs)
    rejected = any(problem.kind in {"high_impact_preconditions", "claims"} for problem in problems)
    assert rejected is expected_rejected


def _async_submit_executor(
    context: R._AdvisorRequestContext,
    submit_calls: list[str],
    real_calls: list[str],
    *,
    cancel_before_fn: bool,
) -> Any:
    def fake_submit(fn: Any) -> Any:
        submit_calls.append("submit")
        if cancel_before_fn:
            context.cancel()
        future = R.Future()

        def invoke() -> None:
            try:
                result = fn()
            except BaseException as exc:
                future.set_exception(exc)
            else:
                future.set_result(result)

        threading.Thread(target=invoke).start()
        return future

    return fake_submit


def _assert_step_resources_released() -> None:
    assert R._join_request_steps(1.0)
    assert R._active_request_step_count() == 0
    for _ in range(R._REQUEST_STEP_MAX_TASKS):
        assert R._REQUEST_STEP_SLOTS.acquire(timeout=0.2)
        R._REQUEST_STEP_SLOTS.release()


def test_review3_02_cancel_between_second_check_and_submit_never_submits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = R._AdvisorRequestContext(timeout_seconds=1.0)
    real_check = context.check
    check_calls = 0

    def injected_check() -> None:
        nonlocal check_calls
        check_calls += 1
        real_check()
        if check_calls == 2:
            context.cancel()

    monkeypatch.setattr(context, "check", injected_check)
    submit_calls: list[str] = []
    real_calls: list[str] = []
    monkeypatch.setattr(
        R._REQUEST_STEP_EXECUTOR,
        "submit",
        _async_submit_executor(context, submit_calls, real_calls, cancel_before_fn=False),
    )
    errors: list[BaseException] = []
    worker = threading.Thread(
        target=lambda: _capture_request_error(context, errors, real_calls)
    )
    worker.start()
    worker.join(1.0)
    assert not worker.is_alive()
    assert submit_calls == []
    assert real_calls == []
    assert errors and isinstance(errors[0], R._RequestCancelled)
    _assert_step_resources_released()


def test_review3_02_cancel_after_submit_before_real_fn_never_executes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = R._AdvisorRequestContext(timeout_seconds=1.0)
    submit_calls: list[str] = []
    real_calls: list[str] = []
    monkeypatch.setattr(
        R._REQUEST_STEP_EXECUTOR,
        "submit",
        _async_submit_executor(context, submit_calls, real_calls, cancel_before_fn=True),
    )
    errors: list[BaseException] = []
    worker = threading.Thread(
        target=lambda: _capture_request_error(context, errors, real_calls)
    )
    worker.start()
    worker.join(1.0)
    assert not worker.is_alive()
    assert submit_calls == ["submit"]
    assert real_calls == []
    assert errors and isinstance(errors[0], R._RequestCancelled)
    _assert_step_resources_released()


def _capture_request_error(
    context: R._AdvisorRequestContext,
    errors: list[BaseException],
    real_calls: list[str],
) -> None:
    try:
        context.run(lambda: real_calls.append("fn_body"))
    except BaseException as exc:
        errors.append(exc)
