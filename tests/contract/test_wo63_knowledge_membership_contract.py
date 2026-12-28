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
    _tool_call,
    final_of,
    run_events,
    text_round,
    tool_round,
)
from tests.unit.test_wo63_knowledge_membership_unit import (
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
    _ = extra_tools
    return [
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
                        "text": "行业参考退货率 0.6%，可能待验证。",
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
            tool_round(_tool_call("benchmark", tool)),
            structured,
        ],
        toolset=_AdviceToolset(),
        scope=SCOPE,
    )
    final = final_of(events)
    assert final["claims"][0]["claim_kind"] == "hypothesis"
    assert "0.6%" in final["reply"]
