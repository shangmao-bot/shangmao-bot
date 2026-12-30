"""WO-63 Task 3：结构化 claims 与 evidence_refs 解引用契约。"""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest

from shangmao.api import advisor_harness as H
from tests.unit.test_wo60_advisor_harness_unit import (
    FAKE_KEY,
    SCOPE,
    _tool_call,
    final_of,
    run_events,
    text_round,
    tool_round,
)
from tests.unit.test_wo63_evidence_unit import _overview_payload, _PayloadToolset

pytestmark = pytest.mark.contract


@pytest.fixture(autouse=True)
def _fake_byok_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(H, "read_tenant_byok_secret", lambda tid, config_dir=None: FAKE_KEY)
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)


def _ref(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "tool": "get_company_overview",
        "json_path": "$.data.kpi.return_rate_pct",
        "metric_key": "return_rate_pct",
        "entity_dim": "company",
        "entity_key": "company",
        "period_start": SCOPE["period_start"],
        "period_end": SCOPE["period_end"],
        "as_of": SCOPE["as_of_date"],
        "unit": "percent",
        "evidence_domain": "ledger_fact",
    }
    base.update(overrides)
    return base


def _structured(
    text: str, ref: dict[str, Any] | list[dict[str, Any]], kind: str = "fact"
) -> dict[str, Any]:
    refs = ref if isinstance(ref, list) else [ref]
    return text_round(
        json.dumps(
            {
                "claims": [
                    {"text": text, "claim_kind": kind, "evidence_refs": refs}
                ]
            },
            ensure_ascii=False,
        )
    )


def _run_structured(
    payload: dict[str, Any],
    structured: dict[str, Any],
    *,
    tool: str = "get_company_overview",
    args: dict[str, Any] | None = None,
) -> dict[str, Any]:
    events, _ = run_events(
        [tool_round(_tool_call("claim-call", tool, args or {})), structured, structured],
        toolset=_PayloadToolset(tool, payload),
    )
    return final_of(events)


def test_valid_structured_claim_round_trips_with_field_level_evidence_ref() -> None:
    final = _run_structured(
        _overview_payload(return_rate_pct=0.6),
        _structured("本期退货率 0.6%。", _ref()),
    )
    assert final["reply"] == "本期退货率 0.6%。"
    assert len(final["claims"]) == 1
    claim = final["claims"][0]
    assert claim["text"] == "本期退货率 0.6%。"
    assert claim["claim_kind"] == "fact"
    for key, value in _ref().items():
        assert claim["evidence_refs"][0][key] == value


def test_minimal_tool_path_ref_is_accepted_and_normalized() -> None:
    structured = _structured(
        "本期退货率 0.6%。",
        {"tool": "get_company_overview", "json_path": "$.data.kpi.return_rate_pct"},
    )
    final = _run_structured(_overview_payload(return_rate_pct=0.6), structured)
    assert final["claims"][0]["evidence_refs"][0]["json_path"] == "$.data.kpi.return_rate_pct"
    assert final["claims"][0]["evidence_refs"][0]["tool"] == "get_company_overview"


@pytest.mark.parametrize(
    ("case", "ref_override"),
    [
        ("invalid_path", {"json_path": "$.data.kpi.not_projected"}),
        (
            "cross_metric",
            {"json_path": "$.data.kpi.order_count", "metric_key": "order_count", "unit": "count"},
        ),
        ("cross_period", {"period_start": "2026-11-01", "period_end": "2026-12-01"}),
        ("cross_unit", {"unit": "yuan"}),
        ("cross_tenant", {"tenant_id": "t_other"}),
    ],
)
def test_invalid_structured_evidence_ref_is_retried_then_rejected(
    case: str, ref_override: dict[str, Any]
) -> None:
    payload = _overview_payload(return_rate_pct=0.6, order_count=37)
    final = _run_structured(payload, _structured("本期退货率 0.6%。", _ref(**ref_override)))
    # WO-69：无效/跨字段/跨期/跨单位/跨租户证据引用一律不得背书 0.6%，原位遮蔽为 〔待核〕
    assert "0.6" not in final["reply"], case
    assert "〔待核〕" in final["reply"], case
    if case != "cross_metric":
        assert final["claims"][0]["evidence_refs"] == [], case


def test_cross_entity_ref_cannot_use_same_value_from_other_store() -> None:
    payload = {
        "tool": "get_profit_and_loss_ranking",
        "data": {
            "items": [
                {"store_name": "门店A", "returns_cents": 154300},
                {"store_name": "门店B", "returns_cents": 154300},
            ]
        },
    }
    ref = _ref(
        tool="get_profit_and_loss_ranking",
        json_path="$.data.items[1].returns_yuan",
        metric_key="returns_yuan",
        entity_dim="store",
        entity_key="门店A",
        unit="yuan",
    )
    final = _run_structured(
        payload,
        _structured("门店A退货金额 1543.00 元。", ref),
        tool="get_profit_and_loss_ranking",
        args={"entity_dim": "store"},
    )
    assert "1543" not in final["reply"]
    assert "〔待核〕" in final["reply"]
    assert final["claims"][0]["evidence_refs"] == []


def test_derived_scenario_domain_cannot_support_ledger_fact_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expert_tool = "expert_mcp_store_breakeven_and_sku_btkq"
    monkeypatch.setattr(
        H,
        "_allowed_expert_mcp_tools_for_role",
        lambda role, membership: frozenset({expert_tool}),
    )
    scenario = {
        "frequency_code": "biweekly",
        "monthly_visits": 2,
        "monthly_fulfillment_cost_yuan": "90.00",
        "target_gross_margin_pct": "12.0",
        "breakeven_monthly_sales_yuan": "750.00",
    }
    monkeypatch.setattr(H, "resolve_expert_mcp_arguments", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(
        H,
        "execute_expert_membership_mcp_tool",
        lambda **_kwargs: {"breakeven_adjustment_scenarios": [scenario]},
    )
    ref = _ref(
        tool=expert_tool,
        json_path="$.breakeven_adjustment_scenarios[0].breakeven_monthly_sales_yuan",
        metric_key="breakeven_monthly_sales_yuan",
        entity_dim="scenario",
        entity_key="biweekly",
        period_start="",
        period_end="",
        as_of="",
        unit="yuan",
        evidence_domain="derived_scenario",
    )
    target_ref = _ref(
        tool=expert_tool,
        json_path="$.breakeven_adjustment_scenarios[0].target_gross_margin_pct",
        metric_key="target_gross_margin_pct",
        entity_dim="scenario",
        entity_key="biweekly",
        period_start="",
        period_end="",
        as_of="",
        unit="percent",
        evidence_domain="derived_scenario",
    )
    valid = _structured(
        "保本情景：双周配目标毛利率 12.0% 时月保本销售额 750.00 元。",
        [target_ref, ref],
        "derived_scenario",
    )
    scenario_args = {"scenario_input": {"visit_delivery_cost_yuan": 45, "monthly_visits": 4}}
    events, _ = run_events(
        [
            tool_round(_tool_call("scenario", expert_tool, scenario_args)),
            valid,
        ],
        toolset=_PayloadToolset(expert_tool, {}),
    )
    assert final_of(events)["claims"][0]["claim_kind"] == "derived_scenario"
    assert "750.00" in final_of(events)["reply"]

    invalid = _structured("本公司实际销售额 750.00 元。", ref, "fact")
    events, _ = run_events(
        [
            tool_round(_tool_call("scenario", expert_tool, scenario_args)),
            invalid,
        ],
        toolset=_PayloadToolset(expert_tool, {}),
    )
    final = final_of(events)
    assert "750.00" not in final["reply"]
    assert "〔待核〕" in final["reply"]
    assert final["claims"][0]["evidence_refs"] == []


def test_json_path_string_ref_is_normalized_to_actual_tool_binding() -> None:
    structured = text_round(
        json.dumps(
            {
                "claims": [
                    {
                        "text": "本期退货率 0.6%。",
                        "claim_kind": "fact",
                        "evidence_refs": ["$.data.kpi.return_rate_pct"],
                    }
                ]
            },
            ensure_ascii=False,
        )
    )
    final = _run_structured(_overview_payload(return_rate_pct=0.6), structured)
    ref = final["claims"][0]["evidence_refs"][0]
    assert ref["tool"] == "get_company_overview"
    assert ref["json_path"] == "$.data.kpi.return_rate_pct"
    assert ref["metric_key"] == "return_rate_pct"
    assert ref["unit"] == "percent"


def test_duplicate_evidence_ref_is_explicitly_rejected() -> None:
    ref = _ref()
    final = _run_structured(
        _overview_payload(return_rate_pct=0.6),
        _structured("本期退货率 0.6%。", [ref, dict(ref)]),
    )
    assert "0.6" not in final["reply"]
    assert "〔待核〕" in final["reply"]
    assert any(
        n["code"] == "invalid_citation_masked"
        for n in final["answer_provenance"]["advisory_notes"]
    )


def test_claim_validation_keeps_resolved_entry_across_same_path_periods() -> None:
    registry = H.EvidenceRegistry("t", "boss", "u")
    tool = "expert_mcp_store_breakeven_and_sku_btkq"
    path = "$.derived_scenario.net_sales_yuan"
    for start, end, value in (
        ("2026-11-01", "2026-12-01", "0.60"),
        ("2026-10-01", "2026-11-01", "0.70"),
    ):
        registry.register_projection(
            tool,
            json.dumps({"derived_scenario": {"net_sales_yuan": value}}),
            {"period_start": start, "period_end": end, "as_of_date": "2026-12-18"},
        )
    ref = _ref(
        tool=tool,
        json_path=path,
        metric_key="net_sales_yuan",
        period_start="2026-11-01",
        period_end="2026-12-01",
        unit="yuan",
        evidence_domain="derived_scenario",
    )
    entry, _rej = registry.resolve_reference(ref)
    assert entry is not None
    assert entry.period_start == "2026-11-01"
    pack = H.EvidencePack()
    H.register_tool_entries_into_pack(pack, tool_name=tool, new_entries=[entry], payload={})
    res = H.bind_and_mask_text("保本情景销售额 0.70 元。", pack)
    assert res.masked_count == 1
    assert "0.70" not in res.text


def test_claim_validation_keeps_scoped_entry_across_same_path_objects() -> None:
    registry = H.EvidenceRegistry("t", "boss", "u")
    tool = "expert_mcp_store_breakeven_and_sku_btkq"
    path = "$.derived_scenario.net_sales_yuan"
    for entity, value in (("门店A", "0.60"), ("门店B", "0.70")):
        registry.register_projection(
            tool,
            json.dumps({"derived_scenario": {"net_sales_yuan": value}}),
            {
                "period_start": "2026-11-01",
                "period_end": "2026-12-01",
                "as_of_date": "2026-12-18",
                "dim_key": "store",
                "dim_node": entity,
            },
        )
    ref = _ref(
        tool=tool,
        json_path=path,
        metric_key="net_sales_yuan",
        entity_dim="store",
        entity_key="门店A",
        period_start="2026-11-01",
        period_end="2026-12-01",
        unit="yuan",
        evidence_domain="derived_scenario",
    )
    entry, _rej = registry.resolve_reference(ref)
    assert entry is not None
    assert entry.entity_key == "门店A"
    pack = H.EvidencePack()
    H.register_tool_entries_into_pack(pack, tool_name=tool, new_entries=[entry], payload={})
    assert H.bind_and_mask_text("保本情景销售额 0.60 元。", pack).masked_count == 0
    bad = H.bind_and_mask_text("保本情景销售额 0.70 元。", pack)
    assert bad.masked_count == 1
    assert "0.70" not in bad.text


def test_structured_claim_privacy_tokens_are_redacted_in_all_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="shangmao.advisor_harness"):
        final = _run_structured(
            _overview_payload(return_rate_pct=0.6),
            _structured("客户手机号 13800001111，地址 合成路1号。", _ref()),
        )
    assert "13800001111" not in final["reply"]
    assert "〔待核〕" in final["reply"]
    prov_dump = json.dumps(final["answer_provenance"], ensure_ascii=False)
    assert "13800001111" not in prov_dump
    logs = "\n".join(record.getMessage() for record in caplog.records)
    assert "13800001111" not in logs
    assert "手机号" not in logs
    assert "合成路" not in logs
