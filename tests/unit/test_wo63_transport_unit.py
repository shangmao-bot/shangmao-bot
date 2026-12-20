"""WO-63 Task 1：模型上游读取与工具调用资源边界单元测试。"""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from shangmao.api import advisor_harness as H
from shangmao.api import cockpit_routes
from shangmao.api.cockpit_schemas import AdvisorChatRequest
from tests.unit.test_wo60_advisor_harness_unit import (
    FAKE_KEY,
    SCOPE,
    FakeToolset,
    _explicit_plan,
    _tool_call,
    final_of,
    make_cfg,
    make_draft,
    make_hcfg,
    make_viewer,
    run_events,
    text_round,
    tool_round,
)

pytestmark = pytest.mark.unit

_MODEL_RESPONSE_LIMIT_BYTES = 256 * 1024
_UPSTREAM_MARKER = "SYNTHETIC-UPSTREAM-SECRET-MARKER"


@pytest.fixture(autouse=True)
def _fake_byok_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(H, "read_tenant_byok_secret", lambda tid, config_dir=None: FAKE_KEY)
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)


class _ChunkedStream(httpx.SyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.yielded_bytes = 0

    def __iter__(self) -> Any:
        for chunk in self._chunks:
            self.yielded_bytes += len(chunk)
            yield chunk


def _run_with_client(client: httpx.Client, *, message: str = "你好") -> list[dict[str, Any]]:
    viewer = make_viewer()
    return list(
        H.iter_advisor_harness_events(
            viewer=viewer,
            authenticated_role=viewer.role,
            lens_switched=False,
            cfg=make_cfg(),
            harness_cfg=make_hcfg(),
            local_draft=make_draft(),
            message=message,
            config_dir=Path("/nonexistent-wo63-unit-config-dir"),
            http_client=client,
            toolset=FakeToolset(),
            scope_defaults=SCOPE,
        )
    )


@pytest.mark.parametrize("content_length", [None, "128"])
def test_oversized_chunked_model_response_is_stopped_and_safely_redacted(
    content_length: str | None,
) -> None:
    raw = json.dumps(
        {
            "choices": [
                {
                    "message": {
                        "content": "你好。" + _UPSTREAM_MARKER + "x" * (512 * 1024),
                    }
                }
            ]
        }
    ).encode("utf-8")
    chunk_size = 64 * 1024
    stream = _ChunkedStream(
        [raw[offset : offset + chunk_size] for offset in range(0, len(raw), chunk_size)]
    )
    headers = {"Content-Type": "application/json"}
    if content_length is not None:
        headers["Content-Length"] = content_length

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers=headers, stream=stream)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        events = _run_with_client(client)

    final = final_of(events)
    serialized = json.dumps(final, ensure_ascii=False)
    assert "响应" in final["disclosure"] and "上限" in final["disclosure"]
    assert _UPSTREAM_MARKER not in serialized
    assert stream.yielded_bytes <= _MODEL_RESPONSE_LIMIT_BYTES + chunk_size
    assert len(events) <= 2


def test_single_response_with_mass_tool_calls_returns_one_aggregate_error() -> None:
    calls = [_tool_call(f"mass_{idx}", "get_company_overview") for idx in range(64)]
    seen: list[httpx.Request] = []
    ts = FakeToolset()

    events, _ = run_events(
        [tool_round(*calls), text_round("异常服务不应获得下一轮请求")],
        toolset=ts,
        seen=seen,
        message="你好",
    )

    assert len(seen) == 2, "规划后单轮调用数超限，不得再向异常服务发送放大的对话体"
    assert ts.calls == [], "单轮调用数超限必须零工具执行"
    assert [event["type"] for event in events] == ["status", "query_plan", "final"]
    final = final_of(events)
    assert "单轮工具调用" in final["disclosure"] and "上限" in final["disclosure"]
    assert final["tool_trace"] == []
    assert "mass_0" not in json.dumps(final, ensure_ascii=False)


def test_legacy_four_round_loop_has_bounded_trace_and_request_bodies() -> None:
    all_calls = [
        _tool_call(
            f"bounded_{idx}",
            "get_company_overview",
            {"as_of_date": f"2026-12-{idx + 1:02d}"},
        )
        for idx in range(17)
    ]
    seen: list[httpx.Request] = []
    ts = FakeToolset()

    events, _ = run_events(
        [
            _explicit_plan(["get_company_overview"], period={}),
            tool_round(*all_calls[:8]),
            tool_round(*all_calls[8:11]),
            tool_round(*all_calls[11:14]),
            tool_round(*all_calls[14:17]),
            text_round("本轮查账完成，工具额度已用完。"),
        ],
        toolset=ts,
        seen=seen,
    )

    assert len(seen) == 6
    assert len(ts.calls) == 8
    final = final_of(events)
    assert len(final["tool_trace"]) == 12
    request_bodies = [json.loads(request.content) for request in seen]
    assert max(
        len(message.get("tool_calls", []))
        for body in request_bodies
        for message in body["messages"]
    ) <= 8
    assert max(len(request.content) for request in seen) < 160_000


def test_inflight_request_record_is_never_expired_by_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records: dict[tuple[str, str, str], cockpit_routes._AdvisorTurnRecord] = {}
    monkeypatch.setattr(cockpit_routes, "_ADVISOR_TURN_RECORDS", records)
    viewer = make_viewer()
    request = SimpleNamespace(url=SimpleNamespace(query="period_start=2026-12-01"))
    body = AdvisorChatRequest(message="你好", request_id="turn_inflight_123")

    first, first_owner = cockpit_routes._claim_advisor_turn(viewer, request, body)
    assert first is not None and first_owner
    first.created_at = time.monotonic() - cockpit_routes._ADVISOR_TURN_TTL_SECONDS - 1.0
    duplicate, duplicate_owner = cockpit_routes._claim_advisor_turn(viewer, request, body)

    assert duplicate is first
    assert not duplicate_owner
    assert len(records) == 1


@pytest.mark.parametrize(
    ("length", "valid"), [(7, False), (8, True), (64, True), (65, False)]
)
def test_request_id_length_boundaries(length: int, valid: bool) -> None:
    request_id = "a" * length
    if valid:
        assert AdvisorChatRequest(message="你好", request_id=request_id).request_id == request_id
    else:
        with pytest.raises(ValueError):
            AdvisorChatRequest(message="你好", request_id=request_id)


@pytest.mark.parametrize(
    "request_id", ["abcd efgh", "abcd/efgh", "abcd.efgh", "abcdefg!", "中文request"]
)
def test_request_id_rejects_illegal_characters(request_id: str) -> None:
    with pytest.raises(ValueError):
        AdvisorChatRequest(message="你好", request_id=request_id)
