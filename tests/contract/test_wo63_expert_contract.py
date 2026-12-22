"""WO-63 Task 4：专家服务化入参与远端返回的 Harness 契约。"""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from shangmao.api import advisor_harness as H
from shangmao.api import cloud_advisor as CA
from shangmao.api import expert_membership_mcp as M
from shangmao.auth.viewer import contains_sensitive_keys
from tests.unit.test_wo60_advisor_harness_unit import (
    FAKE_KEY,
    SCOPE,
    FakeToolset,
    _explicit_plan,
    _tool_call,
    final_of,
    run_events,
    text_round,
    tool_round,
)
from tests.unit.test_wo63_expert_unit import _membership, _viewer

pytestmark = pytest.mark.contract

TID = "t_unit_harness"


@pytest.fixture(autouse=True)
def _fake_byok_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(H, "read_tenant_byok_secret", lambda tid, config_dir=None: FAKE_KEY)
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)


def _payload(
    tool: str, data: dict[str, Any], *, scope: dict[str, str] | None = None
) -> dict[str, Any]:
    period = SCOPE if scope is None else scope
    return {
        "tool": tool,
        "tenant_id": TID,
        "role": "boss",
        "data": {"period": {**period, "coverage_status": "complete"}, **data},
    }


class _ExpertEvidenceToolset(FakeToolset):
    def __init__(self, *, include_ar: bool = True, complete_month: bool = False) -> None:
        super().__init__()
        self.include_ar = include_ar
        self.scope = {
            **SCOPE,
            "as_of_date": "2026-12-31" if complete_month else SCOPE["as_of_date"],
        }
        self.growth_kwargs: dict[str, Any] = {}

    def _out(self, tool: str, data: dict[str, Any]) -> dict[str, Any]:
        return _payload(tool, data, scope=self.scope)

    def get_company_overview(self, **kwargs: Any) -> dict[str, Any]:
        self._record("get_company_overview", kwargs)
        return self._out(
            "get_company_overview",
            {
                "kpi": {
                    "net_sales_cents": 100_000,
                    "return_rate_pct": 8.0,
                    "gross_margin_one_pct": 0.0,
                    "active_skus": 37,
                }
            },
        )

    def get_returns_analysis(self, **kwargs: Any) -> dict[str, Any]:
        self._record("get_returns_analysis", kwargs)
        return self._out(
            "get_returns_analysis",
            {
                "summary": {
                    "returns_cents": 8_000,
                    "net_sales_cents": 100_000,
                    "return_rate_pct": 8.0,
                },
                "top_return_customers": [{"return_share_pct": 42.0}],
            },
        )

    def get_ar_and_fee_summary(self, **kwargs: Any) -> dict[str, Any]:
        self._record("get_ar_and_fee_summary", kwargs)
        if not self.include_ar:
            return self._out("get_ar_and_fee_summary", {"ar_summary": {"ar_balance_cents": None}})
        return self._out(
            "get_ar_and_fee_summary", {"ar_summary": {"ar_balance_cents": 605_000}}
        )

    def get_working_capital_and_aging(self, **kwargs: Any) -> dict[str, Any]:
        self._record("get_working_capital_and_aging", kwargs)
        return self._out(
            "get_working_capital_and_aging",
            {
                "unit_breakdowns": {
                    "store": [{"unit_key": "store-a", "credit_limit_cents": 50_000}]
                }
            },
        )

    def run_growth_meta_diagnosis(self, **kwargs: Any) -> dict[str, Any]:
        self._record("run_growth_meta_diagnosis", kwargs)
        self.growth_kwargs = dict(kwargs)
        return self._out("run_growth_meta_diagnosis", {"as_of_date": self.scope["as_of_date"]})


def _enable_expert(monkeypatch: pytest.MonkeyPatch, tool: str) -> None:
    monkeypatch.setattr(
        H,
        "_allowed_expert_mcp_tools_for_role",
        lambda role, membership: frozenset({tool}),
    )


def test_harness_replaces_model_ratio_with_server_truth_before_expert_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = "expert_mcp_channel_diagnosis"
    _enable_expert(monkeypatch, tool)
    captured: list[dict[str, Any]] = []

    def _execute(**kwargs: Any) -> dict[str, Any]:
        captured.append(dict(kwargs["raw_args"]))
        return {
            "source": "local_expert_operator",
            "input_ratios": {
                "ar_to_monthly_sales_ratio": kwargs["raw_args"][
                    "ar_to_monthly_sales_ratio"
                ]
            },
        }

    monkeypatch.setattr(H, "execute_expert_membership_mcp_tool", _execute)
    toolset = _ExpertEvidenceToolset(complete_month=True)
    events, _ = run_events(
        [
            _explicit_plan(
                [
                    "get_company_overview",
                    "get_returns_analysis",
                    "get_ar_and_fee_summary",
                    tool,
                ],
                period=toolset.scope,
            ),
            tool_round(_tool_call("overview", "get_company_overview")),
            tool_round(_tool_call("returns", "get_returns_analysis")),
            tool_round(_tool_call("ar", "get_ar_and_fee_summary")),
            tool_round(
                _tool_call(
                    "expert",
                    tool,
                    {
                        "issue_scenario": "ar_overdue_pressure",
                        "ar_to_monthly_sales_ratio": 0.6,
                    },
                )
            ),
            text_round("已按本轮工具证据完成专家诊断。"),
        ],
        toolset=toolset,
        scope=toolset.scope,
    )
    assert final_of(events)["tool_trace"][-1]["ok"] is True
    assert len(captured) == 1
    assert captured[0]["ar_to_monthly_sales_ratio"] == 6.05
    assert captured[0]["return_rate_pct"] == 8.0
    assert captured[0]["gross_margin_pct"] == 0.0


def test_harness_does_not_execute_expert_when_month_ratio_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = "expert_mcp_channel_diagnosis"
    _enable_expert(monkeypatch, tool)
    called: list[dict[str, Any]] = []
    monkeypatch.setattr(
        H,
        "execute_expert_membership_mcp_tool",
        lambda **kwargs: called.append(kwargs) or {},
    )
    toolset = _ExpertEvidenceToolset(include_ar=False, complete_month=True)
    events, _ = run_events(
        [
            _explicit_plan(
                [
                    "get_company_overview",
                    "get_returns_analysis",
                    "get_ar_and_fee_summary",
                    tool,
                ],
                period=toolset.scope,
            ),
            tool_round(_tool_call("overview", "get_company_overview")),
            tool_round(_tool_call("returns", "get_returns_analysis")),
            tool_round(_tool_call("ar", "get_ar_and_fee_summary")),
            tool_round(
                _tool_call(
                    "expert", tool, {"issue_scenario": "ar_overdue_pressure"}
                )
            ),
            text_round("应收/月销比待核。"),
        ],
        toolset=toolset,
        scope=toolset.scope,
    )
    trace = final_of(events)["tool_trace"][-1]
    assert trace["tool"] == tool
    assert trace["ok"] is False
    assert called == []


def test_growth_model_credit_limit_cannot_override_server_evidence() -> None:
    toolset = _ExpertEvidenceToolset()
    events, _ = run_events(
        [
            _explicit_plan(["get_working_capital_and_aging", "run_growth_meta_diagnosis"]),
            tool_round(_tool_call("capital", "get_working_capital_and_aging")),
            tool_round(
                _tool_call(
                    "growth",
                    "run_growth_meta_diagnosis",
                    {
                        "query": "门店应收风险",
                        "store_key": "store-a",
                        "credit_limit_cents": 999_999,
                        "scenario_credit_limit_yuan": "123.45",
                    },
                )
            ),
            text_round("已区分账本授信与显式情景假设。"),
        ],
        toolset=toolset,
    )
    assert final_of(events)["tool_trace"][-1]["ok"] is True
    assert toolset.growth_kwargs["credit_limit_cents"] == 50_000
    assert str(toolset.growth_kwargs["scenario_credit_limit_yuan"]) == "123.45"
    assert "credit_limit_cents" not in H.ALL_TOOL_SPECS[
        "run_growth_meta_diagnosis"
    ].parameters


def test_growth_credit_evidence_cannot_cross_as_of_period() -> None:
    toolset = _ExpertEvidenceToolset()
    events, _ = run_events(
        [
            _explicit_plan(
                ["get_working_capital_and_aging", "run_growth_meta_diagnosis"], period={}
            ),
            tool_round(_tool_call("capital", "get_working_capital_and_aging")),
            tool_round(
                _tool_call(
                    "growth",
                    "run_growth_meta_diagnosis",
                    {
                        "query": "门店应收风险",
                        "store_key": "store-a",
                        "as_of_date": "2026-12-17",
                    },
                )
            ),
            text_round("跨期授信证据不得复用。"),
        ],
        toolset=toolset,
    )
    assert final_of(events)["tool_trace"][-1]["ok"] is True
    assert toolset.growth_kwargs["credit_limit_cents"] is None


_REMOTE_ARGS = {
    "issue_scenario": "high_return_rate",
    "category_type": "beverage",
    "channel_type": "traditional_gt",
    "return_rate_pct": 8.0,
    "gross_margin_pct": 0.0,
    "top1_return_share_pct": 42.0,
    "ar_to_monthly_sales_ratio": 6.05,
    "derived_from": {
        "return_rate_pct": {
            "tool": "get_company_overview",
            "json_path": "$.data.kpi.return_rate_pct",
        }
    },
}


def _remote_content() -> dict[str, Any]:
    return {
        "knowledge_version": "kb-remote-v3",
        "input_ratios": {"return_rate_pct": 8.0, "top1_return_share_pct": 42.0},
        "reference_thresholds": {"healthy_return_rate_max_pct": 6.0},
        "expert_findings": ["行业参考发现"],
        "action_playbooks": ["复核头部退货"],
    }


def _rpc(content: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": "expert_mcp_1",
        "result": {
            "isError": False,
            "structuredContent": content if content is not None else _remote_content(),
        },
    }


def _remote_cloud_cfg(tmp_path: Path, tenant_id: str) -> tuple[CA.CloudAdvisorConfigRow, str]:
    _priv, pub_b64, _fp = CA.ensure_local_ed25519_keypair(
        CA._ed25519_key_path(tenant_id, tmp_path)
    )
    cfg = CA.CloudAdvisorConfigRow(
        tenant_id=tenant_id,
        cloud_enabled=True,
        cloud_base_url="https://expert-mcp.example.com",
        instance_id="inst_wo63_contract",
    )
    return cfg, pub_b64


def _assert_signed_remote_request(request: httpx.Request, pub_b64: str) -> None:
    instance_id = request.headers.get("X-SMB-Instance-Id")
    timestamp = request.headers.get("X-SMB-Timestamp")
    nonce = request.headers.get("X-SMB-Nonce")
    signature = request.headers.get("X-SMB-Signature")
    assert instance_id == "inst_wo63_contract"
    assert timestamp and nonce and signature
    assert "X-Zhuoke-Subscription-Id" not in request.headers
    assert request.headers.get("X-Zhuoke-Subscription-Id") is None
    body_sha = hashlib.sha256(request.content).hexdigest()
    message = f"{timestamp}\nPOST\n/api/zhuoke/v1/mcp/tools/call\n{body_sha}\n{nonce}".encode()
    Ed25519PublicKey.from_public_bytes(base64.b64decode(pub_b64)).verify(
        base64.b64decode(signature), message
    )


def _execute_remote(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    response: httpx.Response,
    *,
    role: str = "boss",
    raw_args: dict[str, Any] | None = None,
    tool_name: str = "expert_mcp_channel_diagnosis",
) -> dict[str, Any]:
    viewer = _viewer(role)
    cloud_cfg, pub_b64 = _remote_cloud_cfg(tmp_path, viewer.tenant_id)
    seen_requests: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        _assert_signed_remote_request(request, pub_b64)
        seen_requests.append(request)
        return response

    client = httpx.Client(transport=httpx.MockTransport(_handler))
    result = M.execute_expert_membership_mcp_tool(
        viewer=viewer,
        membership=replace(
            _membership(), mcp_base_url="https://expert-mcp.example.com"
        ),
        tool_name=tool_name,
        raw_args=_REMOTE_ARGS if raw_args is None else raw_args,
        cloud_cfg=cloud_cfg,
        config_dir=tmp_path,
        http_client=client,
    )
    assert len(seen_requests) == 1
    return result


def test_remote_structured_content_and_json_text_have_auditable_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    structured = _execute_remote(tmp_path, monkeypatch, httpx.Response(200, json=_rpc()))
    assert structured["source"] == "remote_expert_mcp"
    assert structured["fallback_reason"] == "none"
    assert structured["knowledge_version"] == "kb-remote-v3"
    assert structured["expert_findings"] == ["行业参考发现"]
    assert structured["evidence_refs"] == [
        {
            "metric_key": "return_rate_pct",
            "tool": "get_company_overview",
            "json_path": "$.data.kpi.return_rate_pct",
        }
    ]

    text_rpc = _rpc()
    text_rpc["result"] = {
        "isError": False,
        "content": [{"type": "text", "text": json.dumps(_remote_content())}],
    }
    from_text = _execute_remote(
        tmp_path, monkeypatch, httpx.Response(200, json=text_rpc)
    )
    assert from_text["source"] == "remote_expert_mcp"
    assert from_text["expert_findings"] == ["行业参考发现"]


def _invalid_rpc_cases() -> list[tuple[str, httpx.Response]]:
    wrong_version = _rpc()
    wrong_version["jsonrpc"] = "1.0"
    wrong_id = _rpc()
    wrong_id["id"] = "another-request"
    rpc_error = _rpc()
    rpc_error["error"] = {"code": -32603, "message": "synthetic"}
    tool_error = _rpc()
    tool_error["result"]["isError"] = True
    arbitrary = _rpc()
    arbitrary["result"] = {"expert_findings": ["未校验内容"]}
    empty = _rpc({})
    unknown = _rpc()
    unknown["result"]["structuredContent"]["remote_secret"] = "不得进入模型"
    unknown_nested = _rpc()
    unknown_nested["result"]["structuredContent"]["input_ratios"][
        "gross_profit_cents"
    ] = 999
    no_structured = _rpc()
    no_structured["result"] = {
        "isError": False,
        "content": [{"type": "text", "text": "not-json"}],
    }
    malformed_text = _rpc()
    malformed_text["result"] = {
        "isError": False,
        "content": [{"type": "text", "text": "{broken"}],
    }
    long_string = _rpc()
    long_string["result"]["structuredContent"]["expert_findings"] = ["x" * 5000]
    long_array = _rpc()
    long_array["result"]["structuredContent"]["expert_findings"] = ["x"] * 150
    deep: dict[str, Any] = {}
    cursor = deep
    for _index in range(20):
        cursor["next"] = {}
        cursor = cursor["next"]
    deep_payload = _rpc()
    deep_payload["result"]["structuredContent"]["expert_findings"] = [deep]
    oversized = httpx.Response(
        200,
        content=json.dumps(_rpc(), ensure_ascii=False).encode() + b" " * 70_000,
    )
    return [
        ("wrong_jsonrpc", httpx.Response(200, json=wrong_version)),
        ("wrong_id", httpx.Response(200, json=wrong_id)),
        ("jsonrpc_error", httpx.Response(200, json=rpc_error)),
        ("is_error", httpx.Response(200, json=tool_error)),
        ("arbitrary_result", httpx.Response(200, json=arbitrary)),
        ("empty", httpx.Response(200, json=empty)),
        ("unknown_field", httpx.Response(200, json=unknown)),
        ("unknown_nested_field", httpx.Response(200, json=unknown_nested)),
        ("no_structured_json", httpx.Response(200, json=no_structured)),
        ("malformed_text_json", httpx.Response(200, json=malformed_text)),
        ("long_string", httpx.Response(200, json=long_string)),
        ("long_array", httpx.Response(200, json=long_array)),
        ("deep", httpx.Response(200, json=deep_payload)),
        ("oversized", oversized),
        ("malformed_body", httpx.Response(200, content=b"{")),
    ]


@pytest.mark.parametrize(("case", "response"), _invalid_rpc_cases())
def test_invalid_remote_payload_falls_back_without_entering_model_or_evidence(
    case: str,
    response: httpx.Response,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _execute_remote(tmp_path, monkeypatch, response)
    assert result["source"] == "local_expert_operator", case
    assert result["fallback_reason"] == "invalid_response", case
    serialized = json.dumps(result, ensure_ascii=False)
    assert "未校验内容" not in serialized
    assert "不得进入模型" not in serialized
    assert "remote_secret" not in serialized
    assert "gross_profit_cents" not in serialized
    registry = H.EvidenceRegistry("t", "boss", "u")
    registry.register_projection(
        "expert_mcp_channel_diagnosis",
        H._format_tool_result_for_llm(result),
        {},
    )
    assert all(entry.metric_key != "gross_profit_cents" for entry in registry.entries)


def test_remote_network_failure_has_distinct_fallback_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    viewer = _viewer()
    cloud_cfg, pub_b64 = _remote_cloud_cfg(tmp_path, viewer.tenant_id)
    seen_requests: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        _assert_signed_remote_request(request, pub_b64)
        seen_requests.append(request)
        raise httpx.ConnectError("synthetic offline", request=request)

    client = httpx.Client(transport=httpx.MockTransport(_handler))
    result = M.execute_expert_membership_mcp_tool(
        viewer=viewer,
        membership=replace(
            _membership(), mcp_base_url="https://expert-mcp.example.com"
        ),
        tool_name="expert_mcp_channel_diagnosis",
        raw_args=_REMOTE_ARGS,
        cloud_cfg=cloud_cfg,
        config_dir=tmp_path,
        http_client=client,
    )
    assert result["source"] == "local_expert_operator"
    assert result["fallback_reason"] == "remote_unavailable"
    assert len(seen_requests) == 1


@pytest.mark.parametrize("role", ["ops", "scm"])
def test_expert_payload_is_role_safe_before_model_projection(
    role: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    forbidden = _rpc()
    forbidden["result"]["structuredContent"]["input_ratios"].update(
        {"gross_margin_pct": 12.0, "ar_to_monthly_sales_ratio": 6.05}
    )
    result = _execute_remote(
        tmp_path,
        monkeypatch,
        httpx.Response(200, json=forbidden),
        role=role,
        raw_args=_REMOTE_ARGS,
    )
    assert result["source"] == "local_expert_operator"
    assert result["fallback_reason"] == "invalid_response"
    assert contains_sensitive_keys(result, role) == []

    safe_remote = _execute_remote(
        tmp_path, monkeypatch, httpx.Response(200, json=_rpc()), role=role
    )
    assert safe_remote["source"] == "remote_expert_mcp"
    assert contains_sensitive_keys(safe_remote, role) == []
    assert "gross_margin_pct" not in json.dumps(safe_remote)
    assert "ar_to_monthly_sales_ratio" not in json.dumps(safe_remote)


def test_remote_rejects_unknown_content_fields_even_with_valid_structured_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = _rpc()
    body["result"]["content"] = [
        {"type": "text", "text": "{}", "unexpected": "不得进入模型"}
    ]
    result = _execute_remote(tmp_path, monkeypatch, httpx.Response(200, json=body))
    assert result["source"] == "local_expert_operator"
    assert result["fallback_reason"] == "invalid_response"
    assert "unexpected" not in json.dumps(result)


def test_remote_benchmark_nested_types_are_fail_closed_then_valid_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    invalid = _rpc(
        {
            "knowledge_version": "kb-bench-v1",
            "benchmark": {"category_label": {"unexpected": "不得进入模型"}},
        }
    )
    rejected = _execute_remote(
        tmp_path,
        monkeypatch,
        httpx.Response(200, json=invalid),
        tool_name="expert_mcp_fmcg_benchmark",
        raw_args={"category_type": "beverage"},
    )
    assert rejected["source"] == "local_expert_operator"
    assert rejected["fallback_reason"] == "invalid_response"
    assert "unexpected" not in json.dumps(rejected)

    valid = _rpc(
        {
            "knowledge_version": "kb-bench-v1",
            "benchmark": {
                "category_label": "饮料",
                "healthy_return_rate_pct": "1.5%~4.5%",
                "healthy_return_rate_range": [1.5, 4.5],
                "healthy_inventory_turnover_days": "18~32天",
            },
        }
    )
    accepted = _execute_remote(
        tmp_path,
        monkeypatch,
        httpx.Response(200, json=valid),
        tool_name="expert_mcp_fmcg_benchmark",
        raw_args={"category_type": "beverage"},
    )
    assert accepted["source"] == "remote_expert_mcp"
    assert accepted["benchmark"]["category_label"] == "饮料"


def test_remote_store_framework_schema_is_fail_closed_then_valid_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_store = {
        "gross_margin_pct": 12.0,
        "active_sku_count": 37,
        "loss_making_sku_count": 5,
        "scenario_input": {"visit_delivery_cost_yuan": 45, "monthly_visits": 4},
    }
    invalid_content = {
        "knowledge_version": "zb_alg_002@remote-v1",
        "input_parameters": {"gross_margin_pct": 12.0},
        "sku_btkq_framework": {"unexpected": "不得进入模型"},
    }
    rejected = _execute_remote(
        tmp_path,
        monkeypatch,
        httpx.Response(200, json=_rpc(invalid_content)),
        tool_name="expert_mcp_store_breakeven_and_sku_btkq",
        raw_args=raw_store,
    )
    assert rejected["source"] == "local_expert_operator"
    assert rejected["fallback_reason"] == "invalid_response"
    assert "unexpected" not in json.dumps(rejected)

    valid_content = {
        "knowledge_version": "zb_alg_002@remote-v1",
        "input_parameters": {
            "gross_margin_pct": 12.0,
            "active_sku_count": 37,
            "loss_making_sku_count": 5,
        },
        "scenario_input": {
            "visit_delivery_cost_yuan": 45,
            "monthly_visits": 4,
            "assumption": "user_supplied_scenario",
        },
        "monthly_fulfillment_cost_per_store_yuan": "180.00",
        "store_monthly_breakeven_sales_yuan": "1500.00",
        "breakeven_status": "ready",
        "breakeven_adjustment_scenarios": [
            {
                "frequency_code": "current",
                "monthly_visits": 4,
                "monthly_fulfillment_cost_yuan": "180.00",
                "target_gross_margin_pct": "12.0",
                "breakeven_monthly_sales_yuan": "1500.00",
            }
        ],
        "breakeven_interpretation": "显式情景保本参考",
        "new_sku_breakeven_units": None,
        "new_sku_entry_recovery_units": None,
        "sku_btkq_framework": {
            "保（高频高毛利基本盘）": "锁死终端价盘与不断货",
            "推（低铺市高毛利增长品）": "补齐空白缺口",
            "控（高销量低/负毛利流量品）": "严控裸价放量",
            "清（低动销低毛利长尾/临期品）": "分档折让清仓",
        },
    }
    accepted = _execute_remote(
        tmp_path,
        monkeypatch,
        httpx.Response(200, json=_rpc(valid_content)),
        tool_name="expert_mcp_store_breakeven_and_sku_btkq",
        raw_args=raw_store,
    )
    assert accepted["source"] == "remote_expert_mcp"
    assert accepted["store_monthly_breakeven_sales_yuan"] == "1500.00"


def test_remote_channel_empty_input_ratios_is_invalid_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _execute_remote(
        tmp_path,
        monkeypatch,
        httpx.Response(200, json=_rpc({"input_ratios": {}})),
    )
    assert result["source"] == "local_expert_operator"
    assert result["fallback_reason"] == "invalid_response"


def test_remote_store_boolean_breakeven_status_is_invalid_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _execute_remote(
        tmp_path,
        monkeypatch,
        httpx.Response(200, json=_rpc({"breakeven_status": True})),
        tool_name="expert_mcp_store_breakeven_and_sku_btkq",
        raw_args={
            "gross_margin_pct": 12.0,
            "scenario_input": {"visit_delivery_cost_yuan": 45, "monthly_visits": 4},
        },
    )
    assert result["source"] == "local_expert_operator"
    assert result["fallback_reason"] == "invalid_response"


@pytest.mark.parametrize(
    "case", ["channel_arrays", "channel_bool", "store_scenarios", "benchmark_range"]
)
def test_remote_required_nested_content_and_scalar_types_are_not_vacuously_valid(
    case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = "expert_mcp_channel_diagnosis"
    raw_args = _REMOTE_ARGS
    content: dict[str, Any] = _remote_content()
    if case == "channel_arrays":
        content["expert_findings"] = []
        content["action_playbooks"] = []
    elif case == "channel_bool":
        content["input_ratios"]["return_rate_pct"] = True
    elif case == "store_scenarios":
        tool = "expert_mcp_store_breakeven_and_sku_btkq"
        raw_args = {
            "gross_margin_pct": 12.0,
            "scenario_input": {"visit_delivery_cost_yuan": 45, "monthly_visits": 4},
        }
        content = {
            "input_parameters": {"gross_margin_pct": 12.0},
            "scenario_input": {
                "visit_delivery_cost_yuan": 45,
                "monthly_visits": 4,
                "assumption": "user_supplied_scenario",
            },
            "breakeven_status": "ready",
            "breakeven_adjustment_scenarios": [],
            "sku_btkq_framework": {},
        }
    else:
        tool = "expert_mcp_fmcg_benchmark"
        raw_args = {"category_type": "beverage"}
        content = {
            "benchmark": {
                "category_label": "饮料",
                "healthy_return_rate_pct": "1.5%~4.5%",
                "healthy_return_rate_range": [],
            }
        }
    result = _execute_remote(
        tmp_path,
        monkeypatch,
        httpx.Response(200, json=_rpc(content)),
        tool_name=tool,
        raw_args=raw_args,
    )
    assert result["source"] == "local_expert_operator", case
    assert result["fallback_reason"] == "invalid_response", case


def test_remote_input_ratio_must_match_local_derived_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = _remote_content()
    content["input_ratios"]["return_rate_pct"] = 99.0
    result = _execute_remote(tmp_path, monkeypatch, httpx.Response(200, json=_rpc(content)))
    assert result["source"] == "local_expert_operator"
    assert result["fallback_reason"] == "invalid_response"
    registry = H.EvidenceRegistry("t", "boss", "u")
    registry.register_projection(
        "expert_mcp_channel_diagnosis",
        H._format_tool_result_for_llm(result),
        {},
    )
    assert all(entry.value != 99 for entry in registry.entries)


def _valid_remote_store_payload() -> dict[str, Any]:
    return {
        "knowledge_version": "zb_alg_002@remote-v1",
        "input_parameters": {
            "gross_margin_pct": 12.0,
            "active_sku_count": 37,
            "loss_making_sku_count": 5,
        },
        "scenario_input": {
            "visit_delivery_cost_yuan": 45,
            "monthly_visits": 4,
            "assumption": "user_supplied_scenario",
        },
        "monthly_fulfillment_cost_per_store_yuan": "180.00",
        "store_monthly_breakeven_sales_yuan": "1500.00",
        "breakeven_status": "ready",
        "breakeven_adjustment_scenarios": [
            {
                "frequency_code": "current",
                "monthly_visits": 4,
                "monthly_fulfillment_cost_yuan": "180.00",
                "target_gross_margin_pct": "12.0",
                "breakeven_monthly_sales_yuan": "1500.00",
            }
        ],
        "breakeven_interpretation": "显式情景保本参考",
        "new_sku_breakeven_units": None,
        "new_sku_entry_recovery_units": None,
        "sku_btkq_framework": {
            "保（高频高毛利基本盘）": "锁死终端价盘与不断货",
            "推（低铺市高毛利增长品）": "补齐空白缺口",
            "控（高销量低/负毛利流量品）": "严控裸价放量",
            "清（低动销低毛利长尾/临期品）": "分档折让清仓",
        },
    }


def _remote_store_args() -> dict[str, Any]:
    return {
        "gross_margin_pct": 12.0,
        "active_sku_count": 37,
        "loss_making_sku_count": 5,
        "scenario_input": {"visit_delivery_cost_yuan": 45, "monthly_visits": 4},
    }


@pytest.mark.parametrize(
    "case", ["zero_margin_ready", "negative_with_positive", "ready_with_zero", "matrix_nonpositive"]
)
def test_remote_store_cross_field_contradictions_are_invalid_response(
    case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = _valid_remote_store_payload()
    row = content["breakeven_adjustment_scenarios"][0]
    if case == "zero_margin_ready":
        content["input_parameters"]["gross_margin_pct"] = 0.0
    elif case == "negative_with_positive":
        content["input_parameters"]["gross_margin_pct"] = -2.0
        content["breakeven_status"] = "negative_gross_margin_must_stop_inversion_first"
    elif case == "ready_with_zero":
        content["store_monthly_breakeven_sales_yuan"] = "0.00"
    else:
        content["input_parameters"]["gross_margin_pct"] = 0.0
        content["breakeven_status"] = "negative_gross_margin_must_stop_inversion_first"
        content["store_monthly_breakeven_sales_yuan"] = None
        row["target_gross_margin_pct"] = "0.0"
    result = _execute_remote(
        tmp_path,
        monkeypatch,
        httpx.Response(200, json=_rpc(content)),
        tool_name="expert_mcp_store_breakeven_and_sku_btkq",
        raw_args=_remote_store_args(),
    )
    assert result["source"] == "local_expert_operator", case
    assert result["fallback_reason"] == "invalid_response", case


def test_remote_store_non_positive_margin_and_target_have_valid_null_breakeven(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = _valid_remote_store_payload()
    content["input_parameters"]["gross_margin_pct"] = 0.0
    content["breakeven_status"] = "negative_gross_margin_must_stop_inversion_first"
    content["store_monthly_breakeven_sales_yuan"] = None
    row = content["breakeven_adjustment_scenarios"][0]
    row["target_gross_margin_pct"] = "0.0"
    row["breakeven_monthly_sales_yuan"] = None
    result = _execute_remote(
        tmp_path,
        monkeypatch,
        httpx.Response(200, json=_rpc(content)),
        tool_name="expert_mcp_store_breakeven_and_sku_btkq",
        raw_args=_remote_store_args(),
    )
    assert result["source"] == "remote_expert_mcp"
    assert result["store_monthly_breakeven_sales_yuan"] is None
