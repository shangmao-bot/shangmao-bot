"""WO-63 Task 4：专家入参服务化、知识库公式与授信情景边界。"""

from __future__ import annotations

import json
import math
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from shangmao.api import advisor_harness as H
from shangmao.api import expert_membership_mcp as M
from shangmao.auth.viewer import ViewerContext
from shangmao.money import scenario_yuan_to_cents

pytestmark = pytest.mark.unit

TID = "t_wo63_expert_unit"
SCOPE = {
    "period_start": "2026-12-01",
    "period_end": "2027-01-01",
    "as_of_date": "2026-12-31",
}


def _viewer(role: str = "boss") -> ViewerContext:
    return ViewerContext(
        tenant_id=TID,
        user_id=f"u_{role}",
        username=f"user_{role}",
        role=role,
        is_demo=False,
        auth_method="session",
    )


def _membership() -> M.ExpertMembershipView:
    return M.ExpertMembershipView(
        status="active",
        enabled=True,
        mcp_mounted=True,
        plan_label="合成专家会员",
        subscription_id="sub_wo63_unit",
        code_masked="****",
        mcp_base_url="",
        activated_at="2026-12-01T00:00:00+08:00",
        expires_at="2027-12-31T23:59:59+08:00",
        expires_date="2027-12-31",
        days_remaining=365,
        consent_accepted=True,
        zero_egress_locked=False,
        tools=list(M.EXPERT_MCP_CATALOG),
    )


def _call(
    tool: str,
    data: dict[str, Any],
    *,
    args: dict[str, Any] | None = None,
    role: str = "boss",
    tenant_id: str = TID,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    call_args = dict(SCOPE if args is None else args)
    payload = {
        "tool": tool,
        "tenant_id": tenant_id,
        "role": role,
        "data": {"period": {**SCOPE, "coverage_status": "complete"}, **data},
    }
    return tool, payload, call_args


def _channel_evidence() -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    return [
        _call(
            "get_company_overview",
            {
                "kpi": {
                    "net_sales_cents": 100_000,
                    "return_rate_pct": 8.0,
                    "gross_margin_one_pct": 0.0,
                    "active_skus": 37,
                }
            },
        ),
        _call(
            "get_returns_analysis",
            {
                "summary": {
                    "returns_cents": 8_000,
                    "net_sales_cents": 100_000,
                    "return_rate_pct": 8.0,
                },
                "top_return_customers": [{"return_share_pct": 42.0}],
            },
        ),
        _call("get_ar_and_fee_summary", {"ar_summary": {"ar_balance_cents": 605_000}}),
    ]


def _resolve(
    tool: str,
    raw: dict[str, Any],
    calls: list[tuple[str, dict[str, Any], dict[str, Any]]],
    *,
    scope: dict[str, str] | None = None,
) -> dict[str, Any]:
    return M.resolve_expert_mcp_arguments(
        tool,
        raw,
        calls,
        tenant_id=TID,
        role="boss",
        scope=SCOPE if scope is None else scope,
    )


def test_expert_tool_schema_exposes_only_enums_scope_and_scenario_input() -> None:
    channel = H.EXPERT_MCP_TOOL_SPECS["expert_mcp_channel_diagnosis"].parameters
    assert {
        "return_rate_pct",
        "gross_margin_pct",
        "top1_return_share_pct",
        "ar_to_monthly_sales_ratio",
    }.isdisjoint(channel)
    assert {"period_start", "period_end", "as_of_date"}.issubset(channel)

    store = H.EXPERT_MCP_TOOL_SPECS["expert_mcp_store_breakeven_and_sku_btkq"].parameters
    assert {
        "gross_margin_pct",
        "old_sku_monthly_gross_profit",
        "active_sku_count",
        "loss_making_sku_count",
        "visit_delivery_cost_yuan",
        "monthly_visits",
    }.isdisjoint(store)
    scenario = store["scenario_input"]
    assert scenario["type"] == "object"
    assert set(scenario["properties"]) == {
        "old_sku_monthly_gross_profit",
        "visit_delivery_cost_yuan",
        "monthly_visits",
        "new_sku_unit_gross_profit_yuan",
        "new_sku_entry_cost_yuan",
    }
    resolved = _resolve(
        "expert_mcp_store_breakeven_and_sku_btkq",
        {"visit_delivery_cost_yuan": 45, "monthly_visits": 4},
        _store_evidence(),
    )
    assert "visit_delivery_cost_yuan" not in resolved["scenario_input"]
    assert "monthly_visits" not in resolved["scenario_input"]


def test_channel_arguments_ignore_model_numbers_and_derive_natural_month_ratio() -> None:
    raw = {
        "issue_scenario": "ar_overdue_pressure",
        "category_type": "beverage",
        "channel_type": "traditional_gt",
        "return_rate_pct": 0.6,
        "gross_margin_pct": 12.0,
        "top1_return_share_pct": 0.6,
        "ar_to_monthly_sales_ratio": 0.6,
    }
    first = _resolve("expert_mcp_channel_diagnosis", raw, _channel_evidence())
    second = _resolve("expert_mcp_channel_diagnosis", raw, _channel_evidence())
    assert first == second
    assert first["return_rate_pct"] == 8.0
    assert first["gross_margin_pct"] == 0.0
    assert first["top1_return_share_pct"] == 42.0
    assert first["ar_to_monthly_sales_ratio"] == 6.05
    derived = first["derived_from"]["ar_to_monthly_sales_ratio"]
    assert derived["tool"] == "get_ar_and_fee_summary"
    assert derived["json_path"] == "$.data.ar_summary.ar_balance_cents"
    assert derived["denominator"] == {
        "tool": "get_company_overview",
        "json_path": "$.data.kpi.net_sales_cents",
    }
    return_derived = first["derived_from"]["return_rate_pct"]
    assert return_derived["denominator"] == {
        "tool": "get_company_overview",
        "json_path": "$.data.kpi.net_sales_cents",
    }
    refs = M._derived_evidence_refs(first["derived_from"])
    assert {
        "metric_key": "return_rate_pct_denominator",
        "tool": "get_company_overview",
        "json_path": "$.data.kpi.net_sales_cents",
    } in refs


def test_ar_ratio_requires_same_natural_month_and_positive_sales_denominator() -> None:
    assert M.compute_ar_to_monthly_sales_ratio(
        605_000,
        100_000,
        period_start="2026-12-01",
        period_end="2027-01-01",
        as_of_date="2026-12-31",
        coverage_complete=True,
    ) == Decimal("6.05")
    for start, end, denominator in (
        ("2026-12-02", "2027-01-01", 100_000),
        ("2026-12-01", "2026-12-08", 100_000),
        ("2026-12-01", "2027-01-01", 0),
        ("2026-12-01", "2027-01-01", None),
    ):
        with pytest.raises(M.ExpertArgumentResolutionError) as caught:
            M.compute_ar_to_monthly_sales_ratio(
                605_000,
                denominator,
                period_start=start,
                period_end=end,
                as_of_date="2026-12-31",
                coverage_complete=True,
            )
        assert caught.value.code in {"unsupported_period", "insufficient_data"}

    mismatched = _channel_evidence()
    mismatched[2] = _call(
        "get_ar_and_fee_summary",
        {"ar_summary": {"ar_balance_cents": 605_000}},
        args={**SCOPE, "period_start": "2026-11-01", "period_end": "2026-12-01"},
    )
    with pytest.raises(M.ExpertArgumentResolutionError) as caught_scope:
        _resolve(
            "expert_mcp_channel_diagnosis",
            {"issue_scenario": "ar_overdue_pressure"},
            mismatched,
        )
    assert caught_scope.value.code == "insufficient_data"
    assert "ar_to_monthly_sales_ratio" in caught_scope.value.missing_fields


@pytest.mark.parametrize(
    ("as_of", "coverage"),
    [("2026-12-30", "complete"), ("2026-12-31", "partial"), ("2026-12-31", "")],
)
def test_ar_ratio_requires_as_of_and_complete_tool_coverage(
    as_of: str, coverage: str
) -> None:
    scope = {**SCOPE, "as_of_date": as_of}
    calls = _channel_evidence()
    for _tool, payload, args in calls:
        payload["data"]["period"] = {**scope, "coverage_status": coverage}
        args.update(scope)
    with pytest.raises(M.ExpertArgumentResolutionError) as caught:
        _resolve(
            "expert_mcp_channel_diagnosis",
            {"issue_scenario": "ar_overdue_pressure"},
            calls,
            scope=scope,
        )
    assert caught.value.code in {"unsupported_period", "insufficient_data"}


@pytest.mark.parametrize("denominator", [None, 0])
def test_return_rate_requires_positive_net_sales_denominator(denominator: int | None) -> None:
    calls = _channel_evidence()
    calls[0][1]["data"]["kpi"]["net_sales_cents"] = denominator
    calls[1][1]["data"]["summary"]["net_sales_cents"] = denominator
    with pytest.raises(M.ExpertArgumentResolutionError) as caught:
        _resolve(
            "expert_mcp_channel_diagnosis",
            {"issue_scenario": "high_return_rate"},
            calls,
        )
    assert "return_rate_pct" in caught.value.missing_fields


def test_return_rate_denominator_conflict_is_pending() -> None:
    calls = _channel_evidence()
    calls[1][1]["data"]["summary"]["net_sales_cents"] = 200_000
    with pytest.raises(M.ExpertArgumentResolutionError) as caught:
        _resolve(
            "expert_mcp_channel_diagnosis",
            {"issue_scenario": "high_return_rate"},
            calls,
        )
    assert "return_rate_pct" in caught.value.missing_fields


def test_cross_tenant_role_and_entity_evidence_cannot_fill_expert_arguments() -> None:
    wrong_tenant = [
        (tool, {**payload, "tenant_id": "t_other"}, args)
        for tool, payload, args in _channel_evidence()
    ]
    with pytest.raises(M.ExpertArgumentResolutionError):
        _resolve(
            "expert_mcp_channel_diagnosis",
            {"issue_scenario": "ar_overdue_pressure"},
            wrong_tenant,
        )

    narrowed = [
        (
            tool,
            payload,
            {**args, "dim_key": "store", "dim_node": "store-a"},
        )
        for tool, payload, args in _channel_evidence()
    ]
    with pytest.raises(M.ExpertArgumentResolutionError):
        _resolve(
            "expert_mcp_channel_diagnosis",
            {"issue_scenario": "ar_overdue_pressure"},
            narrowed,
        )


def test_payload_period_must_match_the_executed_call_arguments() -> None:
    calls = _channel_evidence()
    for _tool, payload, _args in calls:
        payload["data"]["period"] = {
            **SCOPE,
            "period_start": "2026-11-01",
            "period_end": "2026-12-01",
        }
    with pytest.raises(M.ExpertArgumentResolutionError):
        _resolve(
            "expert_mcp_channel_diagnosis",
            {"issue_scenario": "ar_overdue_pressure"},
            calls,
        )


def _store_evidence() -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    return [
        _call(
            "get_profit_and_loss_ranking",
            {
                "summary": {
                    "gross_margin_one_pct": 0.0,
                    "gross_profit_one_cents": 120_000,
                },
                "population_summary": {
                    "entity_dim": "sku",
                    "total_active_entities": 37,
                    "loss_making_count": 5,
                },
            },
            args={**SCOPE, "entity_dim": "sku"},
        )
    ]


def test_active_sku_count_cannot_bypass_population_summary_dimension() -> None:
    calls = [
        _call(
            "get_company_overview",
            {"kpi": {"active_skus": 99, "gross_margin_one_pct": 0.0}},
        )
    ]
    resolved = _resolve("expert_mcp_store_breakeven_and_sku_btkq", {}, calls)
    assert resolved["active_sku_count"] is None
    assert "active_sku_count" in resolved["insufficient_fields"]


def test_population_summary_counts_require_sku_entity_dimension() -> None:
    calls = _store_evidence()
    calls[0][1]["data"]["population_summary"]["entity_dim"] = "store"
    calls[0][2]["entity_dim"] = "store"
    resolved = _resolve("expert_mcp_store_breakeven_and_sku_btkq", {}, calls)
    assert resolved["active_sku_count"] is None
    assert resolved["loss_making_sku_count"] is None
    assert "active_sku_count" in resolved["insufficient_fields"]
    assert "loss_making_sku_count" in resolved["insufficient_fields"]


@pytest.mark.parametrize("case", ["contains_new_sku", "partial_month"])
def test_generic_profit_summary_cannot_certify_old_sku_hurdle(case: str) -> None:
    scope = dict(SCOPE)
    calls = _store_evidence()
    if case == "contains_new_sku":
        calls[0][1]["data"]["old_sku_scope"] = {"contains_new_sku": True}
    else:
        scope["period_start"] = "2026-12-02"
        calls[0][1]["data"]["period"] = dict(scope)
        calls[0][2].update(scope)
    with pytest.raises(M.ExpertArgumentResolutionError) as caught:
        _resolve(
            "expert_mcp_store_breakeven_and_sku_btkq",
            {"scenario_input": {"new_sku_unit_gross_profit_yuan": "8"}},
            calls,
            scope=scope,
        )
    assert "old_sku_monthly_gross_profit" in caught.value.missing_fields


def test_old_sku_gross_profit_is_explicit_decimal_scenario_input() -> None:
    resolved = _resolve(
        "expert_mcp_store_breakeven_and_sku_btkq",
        {
            "scenario_input": {
                "old_sku_monthly_gross_profit": "1200",
                "new_sku_unit_gross_profit_yuan": "8",
            }
        },
        _store_evidence(),
    )
    assert resolved["scenario_input"]["old_sku_monthly_gross_profit"] == Decimal("1200")
    assert "old_sku_monthly_gross_profit" not in resolved
    assert "old_sku_monthly_gross_profit" not in resolved["derived_from"]
    scenario_properties = H.EXPERT_MCP_TOOL_SPECS[
        "expert_mcp_store_breakeven_and_sku_btkq"
    ].parameters["scenario_input"]["properties"]
    assert "old_sku_monthly_gross_profit" in scenario_properties


def test_store_formula_controls_zero_margin_and_no_default_counts(tmp_path: Path) -> None:
    raw = {
        "gross_margin_pct": 12.0,
        "active_sku_count": 0,
        "loss_making_sku_count": 0,
        "scenario_input": {
            "old_sku_monthly_gross_profit": "1200",
            "visit_delivery_cost_yuan": "45",
            "monthly_visits": 4,
            "new_sku_unit_gross_profit_yuan": "8",
            "new_sku_entry_cost_yuan": "120",
        },
    }
    resolved = _resolve("expert_mcp_store_breakeven_and_sku_btkq", raw, _store_evidence())
    assert resolved["gross_margin_pct"] == 0.0
    assert resolved["active_sku_count"] == 37
    assert resolved["loss_making_sku_count"] == 5
    assert resolved["scenario_input"]["old_sku_monthly_gross_profit"] == Decimal("1200")
    assert "old_sku_monthly_gross_profit" not in resolved
    assert resolved["scenario_input"]["assumption"] == "user_supplied_scenario"

    assert M.calculate_new_sku_hurdle_units("1200", "8") == Decimal("150.0")
    assert M.calculate_store_breakeven_monthly_sales("45", 4, "12") == Decimal("1500.00")
    assert M.calculate_store_breakeven_monthly_sales("45", 4, "0") is None
    assert M.calculate_store_breakeven_monthly_sales("45", 4, "-2") is None

    result = M.execute_expert_membership_mcp_tool(
        viewer=_viewer(),
        membership=_membership(),
        tool_name="expert_mcp_store_breakeven_and_sku_btkq",
        raw_args=resolved,
        config_dir=tmp_path,
    )
    assert result["store_monthly_breakeven_sales_yuan"] is None
    assert result["input_parameters"]["gross_margin_pct"] == 0.0
    assert result["new_sku_breakeven_units"] == "150.0"
    assert result["new_sku_entry_recovery_units"] == "15.0"
    assert result["scenario_input"]["visit_delivery_cost_yuan"] == "45"
    assert result["scenario_input"]["monthly_visits"] == 4
    assert result["scenario_input"]["assumption"] == "user_supplied_scenario"
    assert result["knowledge_version"].startswith("zb_alg_002@")


def test_missing_store_facts_and_old_sku_gross_profit_are_insufficient(tmp_path: Path) -> None:
    cleaned = M.sanitize_expert_mcp_arguments(
        "expert_mcp_store_breakeven_and_sku_btkq",
        {"scenario_input": {"visit_delivery_cost_yuan": 45, "monthly_visits": 4}},
    )
    assert cleaned["gross_margin_pct"] is None
    assert cleaned["active_sku_count"] is None
    assert cleaned["loss_making_sku_count"] is None
    assert "visit_delivery_cost_yuan" not in cleaned
    assert cleaned["scenario_input"]["visit_delivery_cost_yuan"] == 45.0

    result = M.execute_expert_membership_mcp_tool(
        viewer=_viewer(),
        membership=_membership(),
        tool_name="expert_mcp_store_breakeven_and_sku_btkq",
        raw_args=cleaned,
        config_dir=tmp_path,
    )
    assert result["error"] == "insufficient_data"
    assert "gross_margin_pct" in result["missing_fields"]
    assert "active_sku_count" in result["missing_fields"]
    assert "loss_making_sku_count" in result["missing_fields"]

    resolved = _resolve("expert_mcp_store_breakeven_and_sku_btkq", {}, _store_evidence())
    assert "old_sku_monthly_gross_profit" not in resolved
    resolved["scenario_input"] = {
        "visit_delivery_cost_yuan": 45.0,
        "monthly_visits": 4,
        "new_sku_unit_gross_profit_yuan": 8.0,
        "assumption": "user_supplied_scenario",
    }
    missing_old = M.execute_expert_membership_mcp_tool(
        viewer=_viewer(),
        membership=_membership(),
        tool_name="expert_mcp_store_breakeven_and_sku_btkq",
        raw_args=resolved,
        config_dir=tmp_path,
    )
    assert missing_old["error"] == "insufficient_data"
    assert "old_sku_monthly_gross_profit" in missing_old["missing_fields"]


def test_local_benchmark_does_not_fall_back_to_mixed_and_has_version(tmp_path: Path) -> None:
    for category in ("snacks", "grain_oil", "dairy", "alcohol", "unknown_category"):
        result = M.execute_expert_membership_mcp_tool(
            viewer=_viewer("ops"),
            membership=_membership(),
            tool_name="expert_mcp_fmcg_benchmark",
            raw_args={"category_type": category},
            config_dir=tmp_path,
        )
        assert result["error"] == "no_applicable_knowledge"
        assert "benchmark" not in result

    beverage = M.execute_expert_membership_mcp_tool(
        viewer=_viewer("ops"),
        membership=_membership(),
        tool_name="expert_mcp_fmcg_benchmark",
        raw_args={"category_type": "beverage"},
        config_dir=tmp_path,
    )
    assert beverage["source"] == "local_expert_operator"
    assert beverage["fallback_reason"] == "none"
    assert beverage["knowledge_source"]
    assert beverage["knowledge_version"]
    assert beverage["evidence_refs"] == []


def test_growth_credit_limit_uses_server_fact_and_scenario_unit_conversion() -> None:
    spec = H.ALL_TOOL_SPECS["run_growth_meta_diagnosis"]
    assert "credit_limit_cents" not in spec.parameters
    assert "scenario_credit_limit_yuan" in spec.parameters
    assert scenario_yuan_to_cents("123.45") == 12_345

    calls = [
        _call(
            "get_working_capital_and_aging",
            {
                "unit_breakdowns": {
                    "store": [{"unit_key": "store-a", "credit_limit_cents": 50_000}]
                }
            },
        )
    ]
    assert H._resolve_growth_credit_limit_cents(
        calls,
        tenant_id=TID,
        role="boss",
        store_key="store-a",
        period_start=SCOPE["period_start"],
        period_end=SCOPE["period_end"],
        as_of_date=SCOPE["as_of_date"],
    ) == 50_000
    assert H._resolve_growth_credit_limit_cents(
        calls,
        tenant_id=TID,
        role="boss",
        store_key="store-b",
        period_start=SCOPE["period_start"],
        period_end=SCOPE["period_end"],
        as_of_date=SCOPE["as_of_date"],
    ) is None


@pytest.mark.parametrize("identity_field", ["tenant_id", "role"])
def test_credit_evidence_identity_is_required(identity_field: str) -> None:
    calls = [
        _call(
            "get_working_capital_and_aging",
            {
                "unit_breakdowns": {
                    "store": [{"unit_key": "store-a", "credit_limit_cents": 50_000}]
                }
            },
        )
    ]
    calls[0][1].pop(identity_field)
    assert H._resolve_growth_credit_limit_cents(
        calls,
        tenant_id=TID,
        role="boss",
        store_key="store-a",
        period_start=SCOPE["period_start"],
        period_end=SCOPE["period_end"],
        as_of_date=SCOPE["as_of_date"],
    ) is None


def test_credit_evidence_rejects_mismatched_call_arguments() -> None:
    calls = [
        _call(
            "get_working_capital_and_aging",
            {
                "unit_breakdowns": {
                    "store": [{"unit_key": "store-a", "credit_limit_cents": 50_000}]
                }
            },
        )
    ]
    calls[0][2]["as_of_date"] = "2026-12-30"
    assert H._resolve_growth_credit_limit_cents(
        calls,
        tenant_id=TID,
        role="boss",
        store_key="store-a",
        period_start=SCOPE["period_start"],
        period_end=SCOPE["period_end"],
        as_of_date=SCOPE["as_of_date"],
    ) is None


def test_credit_scenario_and_knowledge_thresholds_keep_evidence_domains() -> None:
    registry = H.EvidenceRegistry("t", "boss", "u")
    registry.register_projection(
        "run_growth_meta_diagnosis",
        json.dumps(
            {
                "data": {"credit_limit_cents": 50_000},
                "scenario_input": {"credit_limit_cents": 12_345},
            }
        ),
        {"as_of_date": SCOPE["as_of_date"]},
    )
    registry.register_projection(
        "expert_mcp_fmcg_benchmark",
        '{"reference_thresholds":{"healthy_return_rate_max_pct":4.5}}',
        {},
    )
    by_path = {entry.json_path: entry for entry in registry.entries}
    assert by_path["$.data.credit_limit_cents"].evidence_domain == "ledger_fact"
    assert by_path["$.scenario_input.credit_limit_cents"].evidence_domain == "derived_scenario"
    assert (
        by_path["$.reference_thresholds.healthy_return_rate_max_pct"].evidence_domain
        == "knowledge_reference"
    )
    pack = H.EvidencePack()
    H.register_tool_entries_into_pack(
        pack,
        tool_name="run_growth_meta_diagnosis",
        payload={
            "data": {"credit_limit_cents": 50_000},
            "scenario_input": {"credit_limit_cents": 12_345},
        },
        new_entries=[e for e in registry.entries if e.tool == "run_growth_meta_diagnosis"],
    )
    H.register_tool_entries_into_pack(
        pack,
        tool_name="expert_mcp_fmcg_benchmark",
        payload={"reference_thresholds": {"healthy_return_rate_max_pct": 4.5}},
        new_entries=[e for e in registry.entries if e.tool == "expert_mcp_fmcg_benchmark"],
    )
    scenario_rec = next(r for r in pack.records if r.kind == "derived_scenario")
    assert scenario_rec.evidence_id.startswith("X")
    bench_rec = next(r for r in pack.records if r.source_tool == "expert_mcp_fmcg_benchmark")
    assert bench_rec.evidence_id.startswith("X")
    assert H.bind_and_mask_text("本公司实际授信上限 500.00 元。", pack).masked_count == 0
    assert (
        H.bind_and_mask_text(
            f"行业参考健康退货率上限 4.5% [{bench_rec.evidence_id}]。", pack
        ).masked_count
        == 0
    )
    bad_claim = H.bind_and_mask_text("本公司实际退货率 4.5%。", pack)
    assert bad_claim.masked_count == 1
    assert "4.5" not in bad_claim.text


def _domain_args(derived_from: dict[str, Any]) -> dict[str, Any]:
    return {**SCOPE, "derived_from": derived_from}


def test_expert_ledger_inputs_require_derived_from_and_period() -> None:
    derived = {
        "return_rate_pct": {
            "tool": "get_company_overview",
            "json_path": "$.data.kpi.return_rate_pct",
        }
    }
    registry = H.EvidenceRegistry("t", "boss", "u")
    registry.register_projection(
        "expert_mcp_channel_diagnosis",
        json.dumps({"source": "remote_expert_mcp", "input_ratios": {"return_rate_pct": 8.0}}),
        _domain_args(derived),
    )
    entry = next(item for item in registry.entries if item.metric_key == "return_rate_pct")
    assert entry.evidence_domain == "ledger_fact"
    assert entry.period_start == SCOPE["period_start"]

    unbound = H.EvidenceRegistry("t", "boss", "u")
    unbound.register_projection(
        "expert_mcp_channel_diagnosis",
        '{"source":"remote_expert_mcp","input_ratios":{"return_rate_pct":8.0}}',
        _domain_args({}),
    )
    entry = next(item for item in unbound.entries if item.metric_key == "return_rate_pct")
    assert entry.evidence_domain == "knowledge_reference"


def test_expert_threshold_and_framework_are_knowledge_reference() -> None:
    registry = H.EvidenceRegistry("t", "boss", "u")
    registry.register_projection(
        "expert_mcp_store_breakeven_and_sku_btkq",
        json.dumps(
            {
                "reference_thresholds": {"healthy_return_rate_max_pct": 6.0},
                "sku_btkq_framework": {"保（高频高毛利基本盘）": "12"},
            }
        ),
        _domain_args({}),
    )
    domains = {entry.metric_key: entry.evidence_domain for entry in registry.entries}
    assert domains["healthy_return_rate_max_pct"] == "knowledge_reference"
    framework_entry = next(
        entry for entry in registry.entries if "sku_btkq_framework" in entry.json_path
    )
    assert framework_entry.evidence_domain == "knowledge_reference"


def test_expert_breakeven_and_credit_assumptions_are_derived_scenario() -> None:
    registry = H.EvidenceRegistry("t", "boss", "u")
    registry.register_projection(
        "expert_mcp_store_breakeven_and_sku_btkq",
        json.dumps(
            {
                "scenario_input": {
                    "old_sku_monthly_gross_profit": "1200",
                    "visit_delivery_cost_yuan": "45",
                },
                "store_monthly_breakeven_sales_yuan": "1500.00",
            }
        ),
        _domain_args({}),
    )
    registry.register_projection(
        "run_growth_meta_diagnosis",
        '{"scenario_input":{"credit_limit_cents":12345}}',
        {"as_of_date": SCOPE["as_of_date"]},
    )
    domains = {entry.metric_key: entry.evidence_domain for entry in registry.entries}
    assert domains["old_sku_monthly_gross_profit"] == "derived_scenario"
    assert domains["visit_delivery_cost_yuan"] == "derived_scenario"
    assert domains["store_monthly_breakeven_sales_yuan"] == "derived_scenario"
    assert domains["credit_limit_cents"] == "derived_scenario"


def test_scenario_numbers_are_decimal_and_json_safe(tmp_path: Path) -> None:
    resolved = _resolve(
        "expert_mcp_store_breakeven_and_sku_btkq",
        {
            "scenario_input": {
                "old_sku_monthly_gross_profit": "1200.00",
                "visit_delivery_cost_yuan": "45.10",
                "monthly_visits": 4,
                "new_sku_unit_gross_profit_yuan": "8.00",
                "new_sku_entry_cost_yuan": "120.00",
            }
        },
        _store_evidence(),
    )
    scenario = resolved["scenario_input"]
    for key in (
        "old_sku_monthly_gross_profit",
        "visit_delivery_cost_yuan",
        "new_sku_unit_gross_profit_yuan",
        "new_sku_entry_cost_yuan",
    ):
        assert isinstance(scenario[key], Decimal), key
    assert isinstance(scenario["monthly_visits"], int)

    result = M.execute_expert_membership_mcp_tool(
        viewer=_viewer(),
        membership=_membership(),
        tool_name="expert_mcp_store_breakeven_and_sku_btkq",
        raw_args=resolved,
        config_dir=tmp_path,
    )
    json.dumps(result)
    assert result["scenario_input"]["visit_delivery_cost_yuan"] == "45.10"
    assert result["scenario_input"]["old_sku_monthly_gross_profit"] == "1200.00"
    assert result["scenario_input"]["monthly_visits"] == 4


@pytest.mark.parametrize("visits", ["4.5", 0, 32, "abc", True])
def test_scenario_monthly_visits_must_be_bounded_integer(visits: Any) -> None:
    with pytest.raises(ValueError, match="monthly_visits"):
        M.sanitize_expert_mcp_arguments(
            "expert_mcp_store_breakeven_and_sku_btkq",
            {"scenario_input": {"monthly_visits": visits}},
        )


@pytest.mark.parametrize("cost", ["abc", 0, -1, 5001, True])
def test_scenario_cost_rejects_invalid_or_out_of_range_values(cost: Any) -> None:
    with pytest.raises(ValueError, match="visit_delivery_cost_yuan"):
        M.sanitize_expert_mcp_arguments(
            "expert_mcp_store_breakeven_and_sku_btkq",
            {"scenario_input": {"visit_delivery_cost_yuan": cost}},
        )


ZB_ALG_002_CONTROL_FIXTURE = (
    Path(__file__).resolve().parents[1] / "fixtures" / "wo63_zb_alg_002_controls.json"
)


def test_zb_alg_002_actual_control_output_fixture() -> None:
    assert ZB_ALG_002_CONTROL_FIXTURE.exists(), "缺少主控实际返回的 zb_alg_002 控制夹具"
    controls = json.loads(ZB_ALG_002_CONTROL_FIXTURE.read_text(encoding="utf-8"))
    assert controls["source_card_id"] == "zb_alg_002"

    hurdle_control = controls["new_sku_hurdle"]
    hurdle = M.calculate_new_sku_hurdle_units(
        hurdle_control["input"]["old_sku_monthly_gross_profit"],
        hurdle_control["input"]["new_sku_unit_gross_profit"],
    )
    assert hurdle.quantize(Decimal("0.01")) == Decimal(hurdle_control["hurdle_exact"])
    assert math.ceil(hurdle) == hurdle_control["hurdle_ceil"]

    store_control = controls["store_breakeven"]
    breakeven = M.calculate_store_breakeven_monthly_sales(
        store_control["input"]["monthly_service_cost"],
        1,
        Decimal(store_control["input"]["gross_margin_rate"]) * Decimal(100),
    )
    assert breakeven == Decimal(store_control["breakeven"])


@pytest.mark.parametrize("identity_field", ["tenant_id", "role"])
def test_generic_evidence_identity_fields_are_mandatory(identity_field: str) -> None:
    calls = _channel_evidence()
    for _tool, payload, _args in calls:
        payload.pop(identity_field)
    matched = M._matching_calls(
        calls,
        tenant_id=TID,
        role="boss",
        target_args=SCOPE,
    )
    assert matched == []
    with pytest.raises(M.ExpertArgumentResolutionError):
        _resolve(
            "expert_mcp_channel_diagnosis",
            {"issue_scenario": "high_return_rate"},
            calls,
        )


@pytest.mark.parametrize("missing_period_field", ["period", "as_of_date"])
def test_generic_evidence_payload_period_cannot_be_filled_from_call_args(
    missing_period_field: str,
) -> None:
    calls = _channel_evidence()
    for _tool, payload, _args in calls:
        if missing_period_field == "period":
            payload["data"].pop("period")
        else:
            payload["data"]["period"].pop(missing_period_field)
    matched = M._matching_calls(
        calls,
        tenant_id=TID,
        role="boss",
        target_args=SCOPE,
    )
    assert matched == []
    with pytest.raises(M.ExpertArgumentResolutionError):
        _resolve(
            "expert_mcp_channel_diagnosis",
            {"issue_scenario": "high_return_rate"},
            calls,
        )
