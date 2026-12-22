"""WO-63 Task 5：受控知识与会员权益接口契约。"""

from __future__ import annotations

import base64
import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi.testclient import TestClient

from shangmao.api import advisor_harness as H
from shangmao.api import advisor_knowledge as K
from shangmao.api.app import create_app
from shangmao.api.cockpit_assets import COCKPIT_BUILD_HEADER, get_cockpit_build_hash
from shangmao.updater import trust as updater_trust
from tests.contract.test_wo60_advisor_harness_contract import STATUS_PATH, _login
from tests.contract.test_zk1_channel import _seed_channel_tenant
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
from tests.unit.test_wo63_knowledge_membership_unit import (
    _field_fact,
    _field_ref,
    _synthetic_library,
)

pytestmark = pytest.mark.contract


@pytest.fixture(autouse=True)
def _fake_byok_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(H, "read_tenant_byok_secret", lambda tid, config_dir=None: FAKE_KEY)
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)


def _headers() -> dict[str, str]:
    return {"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: get_cockpit_build_hash()}


def _ticket(
    private_key: Ed25519PrivateKey,
    tenant_id: str,
    *,
    instance_id: str | None,
    ticket_type: str,
) -> str:
    payload = {
        "subscription_id": f"sub_{uuid.uuid4().hex[:12]}",
        "product_scope": "expert_membership_mcp",
        "not_before": "2026-01-01T00:00:00+08:00",
        "expires_at": "2028-12-31T23:59:59+08:00",
        "tenant_id": tenant_id,
        "instance_id": instance_id,
        "ticket_type": ticket_type,
        "plan_label": "合成签名迁移会员",
    }
    payload_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    signature = private_key.sign(payload_bytes)
    payload_b64 = base64.urlsafe_b64encode(payload_bytes).decode().rstrip("=")
    sig_b64 = base64.urlsafe_b64encode(signature).decode().rstrip("=")
    return f"zkm1.{updater_trust.OFFICIAL_MEMBERSHIP_KEY_ID}.{payload_b64}.{sig_b64}"


def test_legacy_migration_uses_server_side_instance_binding(
    admin_engine: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    monkeypatch.setitem(
        updater_trust.OFFICIAL_TRUSTED_PUBKEYS,
        updater_trust.OFFICIAL_MEMBERSHIP_KEY_ID,
        base64.b64encode(public_key).decode(),
    )
    tid = f"t_wo63_task5_{uuid.uuid4().hex[:8]}"
    info = _seed_channel_tenant(admin_engine, tid, cloud_enabled=True, byok_enabled=True)
    app = create_app(config_dir=tmp_path)
    headers = _headers()
    with TestClient(app) as client:
        _login(client, headers, info["boss_username"], info["password"])
        status = client.get(STATUS_PATH, headers=headers)
        assert status.status_code == 200
        assert status.json()["expert_membership"]["status"] == "inactive"
        assert status.json()["expert_membership"]["status_reason"] == (
            "signed_migration_required"
        )

        regular = client.post(
            "/api/workbench/advisor/membership/activate",
            headers=headers,
            json={
                "subscription_code": _ticket(
                    private_key, tid, instance_id=None, ticket_type="subscription"
                ),
                "consent_accepted": True,
            },
        )
        assert regular.status_code == 400
        assert "签名迁移" in regular.json()["detail"]

        migrated = client.post(
            "/api/workbench/advisor/membership/activate",
            headers=headers,
            json={
                "subscription_code": _ticket(
                    private_key,
                    tid,
                    instance_id="inst_zk1_01",
                    ticket_type="legacy_migration",
                ),
                "consent_accepted": True,
            },
        )
        assert migrated.status_code == 200, migrated.text
        assert migrated.json()["status"] == "active"
        assert migrated.json()["activation_source"] == "legacy_migration"


def test_harness_executes_controlled_knowledge_and_records_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        K,
        "_load_bundled_insight_library_cached",
        lambda *_args: _synthetic_library(),
    )
    seen: list[Any] = []
    events, _ = run_events(
        [
            _explicit_plan(["query_advisor_knowledge"]),
            tool_round(
                _tool_call(
                    "knowledge",
                    "query_advisor_knowledge",
                    {
                        "topic": "rebate_and_fees",
                        "industry": "beverage",
                        "signal_codes": ["fee_double_count"],
                        "scope": "company",
                        "role": "sales",
                        "intent": "overview",
                    },
                )
            ),
            text_round("待验证假设：可按授权卡框架核对返利凭证，账本事实不变。"),
        ],
        seen=seen,
    )
    final = final_of(events)
    assert final["tool_trace"][0]["tool"] == "query_advisor_knowledge"
    assert final["tool_trace"][0]["ok"] is True
    assert "待验证假设" in final["reply"]
    tool_messages = [
        message
        for request in seen
        for message in json.loads(request.content)["messages"]
        if message.get("role") == "tool"
    ]
    assert tool_messages
    projected = json.loads(tool_messages[-1]["content"])
    assert projected["evidence_domain"] == "knowledge_reference"
    assert projected["cards"][0]["card_id"] == "XJX-SYNTH-REBATE"
    assert projected["evidence_refs"][0]["source_ref"]
    assert projected["cards"][0]["license"]["license_ref"]
    assert "tenant_id" not in tool_messages[-1]["content"]


class _AdviceToolset(FakeToolset):
    def get_company_overview(self, **kwargs: Any) -> dict[str, Any]:
        self._record("get_company_overview", kwargs)
        return {
            "tool": "get_company_overview",
            "entity_dim": "customer",
            "entity_key": "C-TARGET",
            "data": {"kpi": {"gross_margin_one_pct": 12.0}},
        }

    def get_inventory_and_expiry_alerts(self, **kwargs: Any) -> dict[str, Any]:
        self._record("get_inventory_and_expiry_alerts", kwargs)
        return {
            "tool": "get_inventory_and_expiry_alerts",
            "entity_dim": "customer",
            "entity_key": "C-TARGET",
            "data": {"inventory_summary": {"on_hand_qty": 8}},
        }


def _structured_recommendation(
    text: str, preconditions: list[str], claim_kind: str = "recommendation"
) -> dict[str, Any]:
    return text_round(
        json.dumps(
            {
                "claims": [
                    {
                        "text": text,
                        "claim_kind": claim_kind,
                        "evidence_refs": [
                            {
                                "tool": "get_company_overview",
                                "json_path": "$.data.kpi.gross_margin_one_pct",
                            },
                            {
                                "tool": "get_inventory_and_expiry_alerts",
                                "json_path": "$.data.inventory_summary.on_hand_qty",
                            },
                        ],
                        "preconditions": preconditions,
                    }
                ]
            },
            ensure_ascii=False,
        )
    )


def _advice_tool_rounds(*extra_tools: str) -> list[dict[str, Any]]:
    return [
        _explicit_plan(
            ["get_company_overview", "get_inventory_and_expiry_alerts", *extra_tools]
        ),
        tool_round(_tool_call("margin", "get_company_overview")),
        tool_round(_tool_call("inventory", "get_inventory_and_expiry_alerts")),
    ]


def test_structured_preconditions_round_trip_for_legitimate_action() -> None:
    preconditions = [
        "已核公司红线",
        "已核相关毛利证据",
        "已核相关库存证据",
        "已明确适用范围",
        "须经人工确认",
    ]
    events, _ = run_events(
        [
            *_advice_tool_rounds(),
            _structured_recommendation(
                "可选行动：完成前置核验并经人工确认后停供客户 C-TARGET。", preconditions
            ),
        ],
        toolset=_AdviceToolset(),
        scope=SCOPE,
    )
    final = final_of(events)
    assert final["claims"][0]["preconditions"] == preconditions
    assert final["reply"].startswith("可选行动")


def test_structured_high_impact_action_without_preconditions_is_not_delivered() -> None:
    structured = _structured_recommendation("建议立即停供该客户。", [])
    events, _ = run_events(
        [*_advice_tool_rounds(), structured, structured],
        toolset=_AdviceToolset(),
        scope=SCOPE,
    )
    final = final_of(events)
    assert final["claims"] == []
    assert "立即停供" not in final["reply"]
    assert "高影响建议" in final["disclosure"]


def test_natural_unqualified_causal_is_retried_then_blocked() -> None:
    events, _ = run_events(
        [
            tool_round(_tool_call("margin", "get_company_overview")),
            text_round("折扣政策本身在制造退货。"),
            text_round("折扣政策本身在制造退货。"),
        ],
        toolset=_AdviceToolset(),
        scope=SCOPE,
    )
    final = final_of(events)
    assert "制造退货" not in final["reply"]
    assert "先核查再决定" in final["reply"]


def test_natural_legal_stop_supply_and_five_exemption_clearance_pass() -> None:
    stop = (
        "可选行动：已核公司红线、相关毛利与库存证据并明确适用范围，"
        "经人工确认后停供客户 C-TARGET。"
    )
    events, _ = run_events(
        [*_advice_tool_rounds(), text_round(stop)],
        toolset=_AdviceToolset(),
        scope=SCOPE,
    )
    assert final_of(events)["reply"] == stop

    class _ProductAdviceToolset(_AdviceToolset):
        def get_company_overview(self, **kwargs: Any) -> dict[str, Any]:
            result = super().get_company_overview(**kwargs)
            result.update(entity_dim="product", entity_key="SKU-SYNTH")
            return result

        def get_inventory_and_expiry_alerts(self, **kwargs: Any) -> dict[str, Any]:
            result = super().get_inventory_and_expiry_alerts(**kwargs)
            result.update(entity_dim="product", entity_key="SKU-SYNTH")
            return result

        def run_growth_meta_diagnosis(self, **kwargs: Any) -> dict[str, Any]:
            self._record("run_growth_meta_diagnosis", kwargs)
            keys = (
                "brand_required",
                "key_account_required",
                "category_completeness",
                "new_sku_under_90_days",
                "no_substitute",
            )
            return {
                "tool": "run_growth_meta_diagnosis",
                "data": {f"{key}_check": 1 for key in keys},
            }

    clearance = (
        "可选行动：已核公司红线、相关毛利与库存证据，明确适用范围并经人工确认，"
        "品牌必配已核、重点客户指定已核、品类完整已核、新品<90天已核、无替代已核，"
        "五项均有独立证据后清退 SKU-SYNTH。"
    )
    events, _ = run_events(
        [
            *_advice_tool_rounds("run_growth_meta_diagnosis"),
            tool_round(
                _tool_call(
                    "exemptions",
                    "run_growth_meta_diagnosis",
                    {"query": "清退核查", "canonical_sku": "SKU-SYNTH"},
                )
            ),
            text_round(clearance),
        ],
        toolset=_ProductAdviceToolset(),
        scope=SCOPE,
    )
    assert final_of(events)["reply"] == clearance


@pytest.mark.parametrize(
    "text",
    [
        "不建议盲目停供；建议立即停供该客户。",
        "建议先核查再决定是否停供；同时停供另一客户。",
    ],
)
def test_harness_natural_independent_action_cannot_borrow_clause_exemption(text: str) -> None:
    events, _ = run_events(
        [*_advice_tool_rounds(), text_round(text), text_round(text)],
        toolset=_AdviceToolset(),
        scope=SCOPE,
    )
    final = final_of(events)
    assert final["claims"] == []
    assert "高影响建议" in final["reply"]
    assert "先测算/核查再决定" in final["reply"]


@pytest.mark.parametrize(
    "text",
    [
        "不建议盲目停供；建议立即停供该客户。",
        "建议先核查再决定是否停供；同时停供另一客户。",
    ],
)
def test_harness_structured_independent_action_cannot_borrow_clause_exemption(text: str) -> None:
    structured = _structured_recommendation(text, [])
    events, _ = run_events(
        [*_advice_tool_rounds(), structured, structured],
        toolset=_AdviceToolset(),
        scope=SCOPE,
    )
    final = final_of(events)
    assert final["claims"] == []
    assert "高影响建议" in final["reply"]


def _structured_fact(
    text: str, refs: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    evidence_refs = refs or [
        {"tool": "get_company_overview", "json_path": "$.data.kpi.gross_margin_one_pct"}
    ]
    return text_round(
        json.dumps(
            {
                "claims": [
                    {
                        "text": text,
                        "claim_kind": "fact",
                        "evidence_refs": evidence_refs,
                    }
                ]
            },
            ensure_ascii=False,
        )
    )


def test_harness_structured_configuration_cause_is_checked_even_with_claims() -> None:
    structured = _structured_fact("目标未配置，说明返利应收异常。")
    events, _ = run_events(
        [*_advice_tool_rounds(), structured, structured],
        toolset=_AdviceToolset(),
        scope=SCOPE,
    )
    final = final_of(events)
    assert final["claims"] == []
    assert "返利应收异常" not in final["reply"]


def test_harness_structured_causal_fact_uses_actual_field_evidence() -> None:
    fact = _field_fact()
    fact.update(
        fact_text="合成现场确认折扣政策导致退货",
        subject="折扣政策",
        cause="折扣政策",
        outcome="退货",
        relation_type="causal",
    )

    class _FieldToolset(_AdviceToolset):
        def run_growth_meta_diagnosis(self, **kwargs: Any) -> dict[str, Any]:
            self._record("run_growth_meta_diagnosis", kwargs)
            return {
                "tool": "run_growth_meta_diagnosis",
                "company_customer_facts": [fact],
            }

    structured = _structured_fact(
        "现场记录已核折扣政策本身在制造退货。", refs=[_field_ref()]
    )
    events, _ = run_events(
        [
            _explicit_plan(["run_growth_meta_diagnosis", "get_company_overview"]),
            tool_round(_tool_call("field", "run_growth_meta_diagnosis", {"query": "现场核查"})),
            tool_round(_tool_call("margin", "get_company_overview")),
            structured,
        ],
        toolset=_FieldToolset(),
        scope=SCOPE,
    )
    final = final_of(events)
    assert final["claims"][0]["claim_kind"] == "fact"
    assert "制造退货" in final["reply"]


def test_harness_structured_exemption_checks_round_trip_and_prompt() -> None:
    keys = (
        "brand_required",
        "key_account_required",
        "category_completeness",
        "new_sku_under_90_days",
        "no_substitute",
    )

    class _ExemptionToolset(_AdviceToolset):
        def get_company_overview(self, **kwargs: Any) -> dict[str, Any]:
            result = super().get_company_overview(**kwargs)
            result.update(entity_dim="product", entity_key="SKU-SYNTH")
            return result

        def get_inventory_and_expiry_alerts(self, **kwargs: Any) -> dict[str, Any]:
            result = super().get_inventory_and_expiry_alerts(**kwargs)
            result.update(entity_dim="product", entity_key="SKU-SYNTH")
            return result

        def run_growth_meta_diagnosis(self, **kwargs: Any) -> dict[str, Any]:
            self._record("run_growth_meta_diagnosis", kwargs)
            return {
                "tool": "run_growth_meta_diagnosis",
                "data": {f"{key}_check": 1 for key in keys},
            }

    checks = {
        key: {
            "status": "verified",
            "evidence_refs": [
                {"tool": "run_growth_meta_diagnosis", "json_path": f"$.data.{key}_check"}
            ],
        }
        for key in keys
    }
    structured = text_round(
        json.dumps(
            {
                "claims": [
                    {
                        "text": "可选行动：完成前置核验后经人工确认清退 SKU-SYNTH。",
                        "claim_kind": "recommendation",
                        "evidence_refs": [
                            {
                                "tool": "get_company_overview",
                                "json_path": "$.data.kpi.gross_margin_one_pct",
                            },
                            {
                                "tool": "get_inventory_and_expiry_alerts",
                                "json_path": "$.data.inventory_summary.on_hand_qty",
                            },
                        ],
                        "preconditions": [
                            "已核公司红线",
                            "已核相关毛利证据",
                            "已核相关库存证据",
                            "已明确适用范围",
                            "须经人工确认",
                        ],
                        "exemption_checks": checks,
                    }
                ]
            },
            ensure_ascii=False,
        )
    )
    seen: list[Any] = []
    events, _ = run_events(
        [
            _explicit_plan(
                [
                    "run_growth_meta_diagnosis",
                    "get_company_overview",
                    "get_inventory_and_expiry_alerts",
                ]
            ),
            tool_round(
                _tool_call(
                    "exemptions",
                    "run_growth_meta_diagnosis",
                    {"query": "清退核查", "canonical_sku": "SKU-SYNTH"},
                )
            ),
            tool_round(_tool_call("margin", "get_company_overview")),
            tool_round(_tool_call("inventory", "get_inventory_and_expiry_alerts")),
            structured,
        ],
        toolset=_ExemptionToolset(),
        scope=SCOPE,
        seen=seen,
    )
    final = final_of(events)
    assert set(final["claims"][0]["exemption_checks"]) == set(keys)
    assert all(
        check["evidence_refs"]
        for check in final["claims"][0]["exemption_checks"].values()
    )
    system_prompt = json.loads(seen[1].content)["messages"][0]["content"]
    assert "exemption_checks" in system_prompt
    assert "verified|pending|not_applicable|rejected" in system_prompt


@pytest.mark.parametrize(
    ("kind", "text"),
    [
        ("fact", "建议立即停供该客户。"),
        ("hypothesis", "建议立即清退该 SKU。"),
        ("derived_scenario", "建议立即停供该客户。"),
    ],
)
def test_harness_non_recommendation_high_impact_is_safely_degraded(
    kind: str, text: str
) -> None:
    structured = _structured_recommendation(text, [], claim_kind=kind)
    events, _ = run_events(
        [*_advice_tool_rounds(), structured, structured],
        toolset=_AdviceToolset(),
        scope=SCOPE,
    )
    final = final_of(events)
    assert final["claims"] == []
    assert "高影响建议" in final["reply"]
    assert "先测算/核查再决定" in final["reply"]


def test_harness_causal_fact_rejects_unrelated_evidence_even_with_field_fact() -> None:
    class _FieldToolset(_AdviceToolset):
        def run_growth_meta_diagnosis(self, **kwargs: Any) -> dict[str, Any]:
            self._record("run_growth_meta_diagnosis", kwargs)
            return {
                "tool": "run_growth_meta_diagnosis",
                "company_customer_facts": [_field_fact()],
            }

    structured = _structured_fact("现场记录已核折扣政策本身在制造退货。")
    events, _ = run_events(
        [
            _explicit_plan(["run_growth_meta_diagnosis", "get_company_overview"]),
            tool_round(_tool_call("field", "run_growth_meta_diagnosis", {"query": "现场核查"})),
            tool_round(_tool_call("margin", "get_company_overview")),
            structured,
            structured,
        ],
        toolset=_FieldToolset(),
        scope=SCOPE,
    )
    final = final_of(events)
    assert final["claims"] == []
    assert "制造退货" not in final["reply"]


def test_harness_exemption_evidence_failure_degrades_to_precheck() -> None:
    keys = (
        "brand_required",
        "key_account_required",
        "category_completeness",
        "new_sku_under_90_days",
        "no_substitute",
    )

    class _ExemptionToolset(_AdviceToolset):
        def get_company_overview(self, **kwargs: Any) -> dict[str, Any]:
            result = super().get_company_overview(**kwargs)
            result.update(entity_dim="product", entity_key="SKU-SYNTH")
            return result

        def get_inventory_and_expiry_alerts(self, **kwargs: Any) -> dict[str, Any]:
            result = super().get_inventory_and_expiry_alerts(**kwargs)
            result.update(entity_dim="product", entity_key="SKU-SYNTH")
            return result

        def run_growth_meta_diagnosis(self, **kwargs: Any) -> dict[str, Any]:
            self._record("run_growth_meta_diagnosis", kwargs)
            return {
                "tool": "run_growth_meta_diagnosis",
                "data": {f"{key}_check": 1 for key in keys},
            }

    shared_ref = {
        "tool": "run_growth_meta_diagnosis",
        "json_path": "$.data.brand_required_check",
    }
    checks = {
        key: {"status": "verified", "evidence_refs": [shared_ref]} for key in keys
    }
    structured = text_round(
        json.dumps(
            {
                "claims": [
                    {
                        "text": "可选行动：完成前置核验后经人工确认清退 SKU-SYNTH。",
                        "claim_kind": "recommendation",
                        "evidence_refs": [
                            {
                                "tool": "get_company_overview",
                                "json_path": "$.data.kpi.gross_margin_one_pct",
                            },
                            {
                                "tool": "get_inventory_and_expiry_alerts",
                                "json_path": "$.data.inventory_summary.on_hand_qty",
                            },
                        ],
                        "preconditions": [
                            "已核公司红线",
                            "已核相关毛利证据",
                            "已核相关库存证据",
                            "已明确适用范围",
                            "须经人工确认",
                        ],
                        "exemption_checks": checks,
                    }
                ]
            },
            ensure_ascii=False,
        )
    )
    events, _ = run_events(
        [
            _explicit_plan(
                [
                    "run_growth_meta_diagnosis",
                    "get_company_overview",
                    "get_inventory_and_expiry_alerts",
                ]
            ),
            tool_round(
                _tool_call(
                    "exemptions",
                    "run_growth_meta_diagnosis",
                    {"query": "清退核查", "canonical_sku": "SKU-SYNTH"},
                )
            ),
            tool_round(_tool_call("margin", "get_company_overview")),
            tool_round(_tool_call("inventory", "get_inventory_and_expiry_alerts")),
            structured,
            structured,
        ],
        toolset=_ExemptionToolset(),
        scope=SCOPE,
    )
    final = final_of(events)
    assert final["claims"] == []
    assert "高影响建议" in final["reply"]
    assert "先测算/核查再决定" in final["reply"]


def test_harness_configuration_negation_does_not_disable_later_clause_guard() -> None:
    text = "目标未配置不代表账务异常；返利接口 missing，说明返利应收异常。"
    structured = _structured_fact(text)
    events, _ = run_events(
        [*_advice_tool_rounds(), structured, structured],
        toolset=_AdviceToolset(),
        scope=SCOPE,
    )
    final = final_of(events)
    assert final["claims"] == []
    assert "返利应收异常" not in final["reply"]


def test_harness_hedged_hypothesis_without_refs_is_delivered() -> None:
    structured = text_round(
        json.dumps(
            {
                "claims": [
                    {
                        "text": "折扣政策可能制造退货，待核。",
                        "claim_kind": "hypothesis",
                        "evidence_refs": [],
                    }
                ]
            },
            ensure_ascii=False,
        )
    )
    events, _ = run_events([structured], toolset=_AdviceToolset(), scope=SCOPE)
    final = final_of(events)
    assert final["claims"][0]["claim_kind"] == "hypothesis"
    assert "可能制造退货" in final["reply"]


def test_harness_hedged_hypothesis_with_knowledge_ref_is_delivered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = "expert_mcp_fmcg_benchmark"
    monkeypatch.setattr(
        H,
        "_allowed_expert_mcp_tools_for_role",
        lambda role, membership: frozenset({tool}),
    )
    monkeypatch.setattr(H, "resolve_expert_mcp_arguments", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(
        H,
        "execute_expert_membership_mcp_tool",
        lambda **_kwargs: {"benchmark_return_rate_pct": 0.6},
    )
    structured = text_round(
        json.dumps(
            {
                "claims": [
                    {
                        "text": "行业退货率 0.6%，可能待验证。",
                        "claim_kind": "hypothesis",
                        "evidence_refs": [
                            {
                                "tool": tool,
                                "json_path": "$.benchmark_return_rate_pct",
                                "unit": "percent",
                                "evidence_domain": "knowledge_reference",
                            }
                        ],
                    }
                ]
            },
            ensure_ascii=False,
        )
    )
    events, _ = run_events(
        [
            _explicit_plan([tool]),
            tool_round(_tool_call("benchmark", tool)),
            structured,
        ],
        toolset=_AdviceToolset(),
        scope=SCOPE,
    )
    final = final_of(events)
    assert final["claims"][0]["claim_kind"] == "hypothesis"
    assert "0.6%" in final["reply"]


def test_harness_mixed_hedged_and_certain_causal_hypothesis_is_rejected() -> None:
    structured = text_round(
        json.dumps(
            {
                "claims": [
                    {
                        "text": "折扣政策可能制造退货；折扣政策本身在制造退货。",
                        "claim_kind": "hypothesis",
                        "evidence_refs": [],
                    }
                ]
            },
            ensure_ascii=False,
        )
    )
    events, _ = run_events([structured, structured], toolset=_AdviceToolset(), scope=SCOPE)
    final = final_of(events)
    assert final["claims"] == []
    assert "折扣政策本身在制造退货" not in final["reply"]
