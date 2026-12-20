"""WO-63 Task 7：同步、SSE 与序列化往返的 provenance 契约。"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from shangmao.api import ai_advisor
from shangmao.api.app import create_app
from shangmao.api.cockpit_schemas import AdvisorChatResponse
from tests.contract.test_wo60_advisor_harness_contract import (
    CHAT_PATH,
    QPARAMS,
    STREAM_PATH,
    _headers,
    _install_harness_driver,
    _login,
    _parse_sse,
    _text_round,
    _tool_call,
    _tool_round,
)
from tests.contract.test_wo63_transport_contract import _enabled_tenant

pytestmark = pytest.mark.contract


def _structured_answer() -> dict[str, Any]:
    evidence_ref = {
        "tool": "get_company_overview",
        "json_path": "$.data.kpi.net_sales_yuan",
    }
    return _text_round(
        json.dumps(
            {
                "claims": [
                    {
                        "text": "本期净销售额 11987.90 元。",
                        "claim_kind": "fact",
                        "evidence_refs": [evidence_ref],
                    },
                    {
                        "text": "可选行动：复核退货台账。",
                        "claim_kind": "recommendation",
                        "evidence_refs": [evidence_ref],
                        "preconditions": ["先核对本期退货证据"],
                        "exemption_checks": {
                            "brand_required": {
                                "status": "verified",
                                "evidence_refs": [evidence_ref],
                            }
                        },
                    },
                ]
            },
            ensure_ascii=False,
        )
    )


def test_sync_sse_and_json_round_trip_preserve_full_evidence_contract(
    admin_engine: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tid, info = _enabled_tenant(admin_engine, tmp_path, monkeypatch, "provenance")
    _ts, seen = _install_harness_driver(
        monkeypatch,
        [
            _tool_round(_tool_call("overview", "get_company_overview")),
            _structured_answer(),
        ],
    )
    app = create_app(config_dir=tmp_path)
    headers = _headers()
    request_id = f"turn_{uuid.uuid4().hex}"
    payload = {
        "message": "本期净销售额与后续复核安排",
        "advisor_channel": "byok",
        "request_id": request_id,
    }

    with TestClient(app) as client:
        _login(client, headers, info["boss_username"], info["password"])
        ai_advisor.reset_advisor_rate_limits()
        synced = client.post(CHAT_PATH, params=QPARAMS, headers=headers, json=payload)
        assert synced.status_code == 200, synced.text
        streamed = client.post(STREAM_PATH, params=QPARAMS, headers=headers, json=payload)
        assert streamed.status_code == 200, streamed.text

    frames = _parse_sse(streamed.text)
    assert [name for name, _payload in frames] == ["final"]
    sse_response = frames[0][1]["response"]
    sync_response = synced.json()
    assert sse_response == sync_response
    assert len(seen) == 3

    provenance = sync_response["answer_provenance"]
    assert provenance["execution_status"] == "tools_executed"
    assert provenance["tools"][0]["used_in_final_answer"] is True
    assert provenance["tools"][0]["adoption_basis"] == "final_claim_refs"
    assert sync_response["query_plan"]["relevant_tools"] == ["get_company_overview"]
    assert sync_response["claims"][1]["preconditions"] == ["先核对本期退货证据"]
    assert sync_response["claims"][1]["exemption_checks"]["brand_required"][
        "evidence_refs"
    ][0]["json_path"] == "$.data.kpi.net_sales_yuan"
    assert provenance["claims"][1]["preconditions"] == ["先核对本期退货证据"]
    assert provenance["claims"][1]["exemption_checks"]["brand_required"][
        "evidence_refs"
    ][0]["json_path"] == "$.data.kpi.net_sales_yuan"

    restored = AdvisorChatResponse.model_validate_json(
        AdvisorChatResponse.model_validate(sync_response).model_dump_json()
    )
    assert restored.model_dump(mode="json") == sync_response
    assert restored.answer_provenance is not None
    assert restored.answer_provenance.tools[0].used_in_final_answer is True


def test_long_multiline_natural_answer_survives_sync_sse_and_json_round_trip(
    admin_engine: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lines = [
        f"第{label}段：" + "核查流程与证据边界仅作自然语言说明，不含经营数值。" * 20
        for label in ("一", "二", "三")
    ]
    long_reply = "\n".join(lines)
    assert 800 < len(long_reply) <= 3200
    assert all(len(line) <= 800 for line in lines)
    _tid, info = _enabled_tenant(admin_engine, tmp_path, monkeypatch, "long_natural")
    _ts, seen = _install_harness_driver(monkeypatch, [_text_round(long_reply)])
    app = create_app(config_dir=tmp_path)
    headers = _headers()
    payload = {
        "message": "请分段说明复核流程",
        "advisor_channel": "byok",
        "request_id": f"turn_{uuid.uuid4().hex}",
    }

    with TestClient(app) as client:
        _login(client, headers, info["boss_username"], info["password"])
        ai_advisor.reset_advisor_rate_limits()
        synced = client.post(CHAT_PATH, params=QPARAMS, headers=headers, json=payload)
        assert synced.status_code == 200, synced.text
        streamed = client.post(STREAM_PATH, params=QPARAMS, headers=headers, json=payload)
        assert streamed.status_code == 200, streamed.text

    frames = _parse_sse(streamed.text)
    assert [name for name, _payload in frames] == ["final"]
    sync_response = synced.json()
    assert frames[0][1]["response"] == sync_response
    assert sync_response["reply"] == long_reply
    assert sync_response["bullets"] == []
    assert len(seen) == 2
    provenance = sync_response["answer_provenance"]
    assert provenance["final_disposition"] == "answered"
    assert len(provenance["claims"]) == 1
    assert 800 < len(provenance["claims"][0]["text"]) <= 3600
    assert provenance["claims"][0]["text"] == long_reply

    restored = AdvisorChatResponse.model_validate_json(
        AdvisorChatResponse.model_validate(sync_response).model_dump_json()
    )
    assert restored.model_dump(mode="json") == sync_response
    assert restored.reply == long_reply
    assert restored.answer_provenance is not None
    assert "\n".join(item.text for item in restored.answer_provenance.claims) == long_reply
