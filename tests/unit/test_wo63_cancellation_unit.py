"""WO-63 Task 2：统一请求 deadline、真实 HTTP 中断与工具取消单元测试。"""

from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from shangmao.api import advisor_harness as H
from shangmao.api import cloud_advisor as CA
from shangmao.api import cockpit_routes
from shangmao.api import expert_membership_mcp as expert_mcp
from tests.unit.test_wo60_advisor_harness_unit import (
    FAKE_KEY,
    SCOPE,
    FakeToolset,
    _tool_call,
    final_of,
    make_cfg,
    make_draft,
    make_hcfg,
    make_viewer,
    text_round,
    tool_round,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _fake_byok_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(H, "read_tenant_byok_secret", lambda tid, config_dir=None: FAKE_KEY)
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)


def _context(seconds: float = 0.2) -> Any:
    return H._AdvisorRequestContext(timeout_seconds=seconds)


def _run_with_context(
    client: httpx.Client,
    context: Any,
    *,
    toolset: Any = None,
    message: str = "你好",
    cfg: Any = None,
) -> list[dict[str, Any]]:
    viewer = make_viewer()
    return list(
        H.iter_advisor_harness_events(
            viewer=viewer,
            authenticated_role=viewer.role,
            lens_switched=False,
            cfg=cfg or make_cfg(),
            harness_cfg=make_hcfg(),
            local_draft=make_draft(),
            message=message,
            config_dir=Path("/nonexistent-wo63-task2-config"),
            http_client=client,
            toolset=toolset or FakeToolset(),
            scope_defaults=SCOPE,
            request_context=context,
        )
    )


def _query_plan_response(
    request: httpx.Request, replies: list[Any]
) -> httpx.Response | None:
    body = json.loads(request.content or b"{}")
    if body.get("response_format") != {"type": "json_object"}:
        return None
    names: list[str] = []
    for reply in replies:
        if not isinstance(reply, dict):
            continue
        choices = reply.get("choices")
        message = choices[0].get("message", {}) if isinstance(choices, list) and choices else {}
        for call in message.get("tool_calls") or []:
            name = str(call.get("function", {}).get("name") or "")
            if name and name not in names:
                names.append(name)
    plan = {
        "metric": "net_sales",
        "entity_dim": "company",
        "period": dict(SCOPE),
        "scope": {},
        "evidence_required": ["ledger_fact"],
        "relevant_tools": names,
        "clarification_question": "",
    }
    return httpx.Response(200, json=text_round(json.dumps(plan)), request=request)


class _BlockingTransport(httpx.BaseTransport):
    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.closed = threading.Event()
        self.requests: list[httpx.Request] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.entered.set()
        self.release.wait(2.0)
        if self.closed.is_set():
            raise httpx.ReadError("synthetic transport interrupted", request=request)
        return httpx.Response(200, json=text_round("不应到达"), request=request)

    def close(self) -> None:
        self.closed.set()
        self.release.set()


def test_absolute_deadline_interrupts_real_blocking_http_socket() -> None:
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    accepted = threading.Event()
    release_server = threading.Event()

    def serve() -> None:
        try:
            conn, _addr = server.accept()
            with conn:
                accepted.set()
                conn.recv(65536)
                release_server.wait(2.0)
        finally:
            server.close()

    threading.Thread(target=serve, daemon=True).start()
    client = httpx.Client(timeout=5.0, trust_env=False)
    context = _context(0.15)
    started = time.monotonic()
    try:
        with pytest.raises(H._HarnessDeadline):
            H._request_json_bounded(
                client,
                "POST",
                f"http://127.0.0.1:{port}/chat/completions",
                json={},
                timeout=5.0,
                request_context=context,
            )
        assert accepted.is_set()
        assert time.monotonic() - started < 1.0, "仅 close client 无法证明阻塞 socket 已被打断"
    finally:
        release_server.set()
        client.close()


class _SlowDripStream(httpx.SyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    def __iter__(self) -> Any:
        for chunk in self._chunks:
            time.sleep(0.04)
            yield chunk


def test_slow_drip_cannot_extend_absolute_deadline() -> None:
    raw = json.dumps(text_round("慢滴不应成功")).encode("utf-8")
    chunks = [raw[idx : idx + 2] for idx in range(0, len(raw), 2)]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_SlowDripStream(chunks), request=request)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    started = time.monotonic()
    with pytest.raises(H._HarnessDeadline):
        H._request_json_bounded(
            client,
            "POST",
            "https://synthetic.invalid/chat/completions",
            timeout=5.0,
            request_context=_context(0.12),
        )
    assert time.monotonic() - started < 0.8
    client.close()


@pytest.mark.parametrize("stage", ["preflight", "secret", "client_init"])
def test_deadline_covers_preflight_secret_and_client_initialization(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    entered = threading.Event()
    release = threading.Event()

    def blocked(*_args: Any, **_kwargs: Any) -> Any:
        entered.set()
        release.wait(2.0)
        if stage == "preflight":
            return True, ""
        if stage == "secret":
            return FAKE_KEY
        raise AssertionError("超时后不得返回客户端")

    if stage == "preflight":
        monkeypatch.setattr(H, "evaluate_harness_preflight", blocked)
    elif stage == "secret":
        monkeypatch.setattr(H, "read_tenant_byok_secret", blocked)
    else:
        monkeypatch.setattr(H, "_make_pinned_client", blocked)
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(500)))
    started = time.monotonic()
    try:
        events = _run_with_context(client, _context(0.15))
        assert entered.is_set()
        assert time.monotonic() - started < 1.0
        assert "超时" in final_of(events)["disclosure"]
    finally:
        release.set()
        client.close()


def test_ollama_tags_consumes_same_deadline_and_stops_before_post(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _BlockingTransport()
    client = httpx.Client(transport=transport)
    monkeypatch.setattr(
        H,
        "_make_pinned_client",
        lambda *_args, **_kwargs: (client, "http://127.0.0.1:11434", True, False),
    )
    cfg = make_cfg(
        byok_provider="ollama_local",
        byok_base_url="http://127.0.0.1:11434",
        byok_allow_local_ollama=True,
    )
    started = time.monotonic()
    try:
        events = _run_with_context(client, _context(0.15), cfg=cfg)
        assert transport.entered.is_set()
        assert time.monotonic() - started < 1.0
        assert len(transport.requests) == 1
        assert transport.requests[0].url.path == "/api/tags"
        assert "超时" in final_of(events)["disclosure"]
    finally:
        transport.close()
        client.close()


def test_blocked_local_tool_times_out_without_starting_next_model_round() -> None:
    replies = [tool_round(_tool_call("blocked_tool", "get_company_overview"))]
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        planned = _query_plan_response(request, replies)
        if planned is not None:
            return planned
        return httpx.Response(200, json=replies.pop(0), request=request)

    tool_entered = threading.Event()
    release_tool = threading.Event()
    toolset = FakeToolset()

    def blocked_tool(**_kwargs: Any) -> dict[str, Any]:
        tool_entered.set()
        release_tool.wait(2.0)
        return {}

    toolset.get_company_overview = blocked_tool  # type: ignore[method-assign]
    client = httpx.Client(transport=httpx.MockTransport(handler))
    started = time.monotonic()
    try:
        events = _run_with_context(client, _context(0.15), toolset=toolset)
        assert tool_entered.is_set()
        assert time.monotonic() - started < 1.0
        assert len(seen) == 2, "deadline 后不得再发模型请求"
        assert "超时" in final_of(events)["disclosure"]
    finally:
        release_tool.set()
        client.close()


def _active_membership() -> Any:
    return expert_mcp.ExpertMembershipView(
        status="active",
        enabled=True,
        mcp_mounted=True,
        plan_label="合成专家会员",
        subscription_id="sub_wo63_task2",
        code_masked="XJX-****TEST",
        mcp_base_url="https://expert.invalid",
        activated_at="2026-12-19T10:00:00+08:00",
        expires_at="2027-12-19T23:59:59+08:00",
        expires_date="2027-12-19",
        days_remaining=365,
        consent_accepted=True,
        zero_egress_locked=False,
        tools=[],
    )


def test_blocked_remote_expert_tool_times_out_without_fallback_or_next_round(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    replies = [
        tool_round(
            _tool_call(
                "blocked_expert",
                "expert_mcp_channel_diagnosis",
                {"issue_scenario": "general_health_check"},
            )
        )
    ]
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        planned = _query_plan_response(request, replies)
        if planned is not None:
            return planned
        return httpx.Response(200, json=replies.pop(0), request=request)

    monkeypatch.setattr(H, "resolve_expert_membership_view", lambda **_kwargs: _active_membership())
    expert_entered = threading.Event()
    release_expert = threading.Event()

    def blocked_expert(**kwargs: Any) -> dict[str, Any]:
        assert kwargs["request_context"].remaining() > 0
        expert_entered.set()
        release_expert.wait(2.0)
        return {"result": {"content": "不应回退本地专家"}}

    monkeypatch.setattr(H, "execute_expert_membership_mcp_tool", blocked_expert)
    client = httpx.Client(transport=httpx.MockTransport(handler))
    started = time.monotonic()
    try:
        events = _run_with_context(client, _context(0.15))
        assert expert_entered.is_set()
        assert time.monotonic() - started < 1.0
        assert len(seen) == 2
        assert "超时" in final_of(events)["disclosure"]
    finally:
        release_expert.set()
        client.close()


def test_corrective_rewrite_uses_original_deadline() -> None:
    replies: list[Any] = [
        tool_round(_tool_call("ground", "get_company_overview")),
        text_round("本期净销售额 ¥999.00，共 37 单。"),
    ]
    rewrite_entered = threading.Event()
    release_rewrite = threading.Event()
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        planned = _query_plan_response(request, replies)
        if planned is not None:
            return planned
        if replies:
            return httpx.Response(200, json=replies.pop(0), request=request)
        rewrite_entered.set()
        release_rewrite.wait(2.0)
        return httpx.Response(200, json=text_round("不应完成"), request=request)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    started = time.monotonic()
    try:
        events = _run_with_context(client, _context(0.2))
        assert rewrite_entered.is_set()
        assert time.monotonic() - started < 1.0
        assert len(seen) == 4
        assert "超时" in final_of(events)["disclosure"]
    finally:
        release_rewrite.set()
        client.close()


def test_remote_expert_http_honors_context_and_is_interrupted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    viewer = make_viewer()
    CA.ensure_local_ed25519_keypair(CA._ed25519_key_path(viewer.tenant_id, tmp_path))
    cloud_cfg = CA.CloudAdvisorConfigRow(
        tenant_id=viewer.tenant_id,
        cloud_enabled=True,
        cloud_base_url="https://expert.invalid",
        instance_id="inst_wo63_cancel",
    )
    transport = _BlockingTransport()
    client = httpx.Client(transport=transport)
    monkeypatch.setattr(
        expert_mcp,
        "_make_pinned_client",
        lambda *_args, **_kwargs: (client, "https://expert.invalid", False, False),
    )
    started = time.monotonic()
    try:
        with pytest.raises(H._HarnessDeadline):
            expert_mcp.execute_expert_membership_mcp_tool(
                viewer=viewer,
                membership=_active_membership(),
                tool_name="expert_mcp_channel_diagnosis",
                raw_args={"issue_scenario": "general_health_check"},
                cloud_cfg=cloud_cfg,
                config_dir=tmp_path,
                request_context=_context(0.15),
            )
        assert transport.entered.is_set()
        assert time.monotonic() - started < 1.0
        assert transport.closed.is_set()
    finally:
        transport.close()
        client.close()


def test_toolset_statement_timeout_is_clamped_to_request_remaining(tmp_path: Path) -> None:
    context = _context(5.0)
    toolset = H.build_harness_toolset(
        lambda: make_viewer(), config_dir=tmp_path, engine=None, request_context=context
    )
    assert 0 < toolset._statement_timeout_ms() <= 5000

    expired = _context(0.01)
    expired_toolset = H.build_harness_toolset(
        lambda: make_viewer(), config_dir=tmp_path, engine=None, request_context=expired
    )
    time.sleep(0.02)
    with pytest.raises(H._HarnessDeadline):
        expired_toolset._statement_timeout_ms()


def test_every_final_validation_block_uses_static_timeout_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=text_round("你好。"), request=request)
        )
    )
    real_verify = H.verify_advisor_output
    calls = 0

    def blocked_every_verify(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        time.sleep(0.6)
        return real_verify(*args, **kwargs)

    monkeypatch.setattr(H, "verify_advisor_output", blocked_every_verify)
    started = time.monotonic()
    events = _run_with_context(client, _context(0.15))
    assert time.monotonic() - started < 0.5
    final = final_of(events)
    assert calls == 1, "到期后不得再次启动无预算校验"
    assert final["reply"] == "本轮未能完成对话：连接自有大模型超时，请稍后重试或缩小问题范围。"
    assert final["disclosure"] == "智能工具查账未生效（自配模型响应超时），已按安全策略终止本轮处理"
    assert final["tool_trace"] == []
    client.close()


def test_abort_discards_buffered_events_and_preserves_queue_bound() -> None:
    buffer = cockpit_routes._SseEventBuffer(maxsize=3, intermediate_limit=4)
    for index in range(3):
        buffer.put({"type": "status", "message": str(index)})
    buffer.abort()
    assert len(buffer._events) <= 3
    assert list(buffer._events) == [None], "abort 后只保留 sentinel，不发布中间事件或 final"


def test_late_client_initialization_result_is_closed_after_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(500)))
    closed = threading.Event()
    real_close = client.close

    def close_spy() -> None:
        closed.set()
        real_close()

    monkeypatch.setattr(client, "close", close_spy)

    def slow_open(*_args: Any, **_kwargs: Any) -> tuple[Any, str, bool, bool]:
        time.sleep(0.25)
        return client, "https://synthetic.invalid/v1", False, True

    monkeypatch.setattr(H, "_make_pinned_client", slow_open)
    unused_client = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(500))
    )
    events = _run_with_context(unused_client, _context(0.1))
    assert "超时" in final_of(events)["disclosure"]
    time.sleep(0.25)
    assert closed.is_set(), "detached 初始化晚返回的 owned client 必须关闭"
    unused_client.close()


def test_sync_wrapper_missing_final_bounds_fallback_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_final(**_kwargs: Any) -> Any:
        yield {"type": "status", "message": "synthetic no final"}

    monkeypatch.setattr(H, "_iter_harness_events_internal", no_final)
    real_verify = H.verify_advisor_output
    calls = 0

    def blocked_every_verify(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        time.sleep(0.6)
        return real_verify(*args, **kwargs)

    monkeypatch.setattr(H, "verify_advisor_output", blocked_every_verify)
    viewer = make_viewer()
    started = time.monotonic()
    result = H.run_advisor_harness(
        viewer=viewer,
        authenticated_role=viewer.role,
        lens_switched=False,
        cfg=make_cfg(),
        harness_cfg=make_hcfg(),
        local_draft=make_draft(),
        message="你好",
        request_context=_context(0.15),
    )
    assert time.monotonic() - started < 0.5
    assert calls == 1
    assert result.reply == "本轮未能完成对话：连接自有大模型超时，请稍后重试或缩小问题范围。"
    assert result.disclosure == "智能工具查账未生效（自配模型响应超时），已按安全策略终止本轮处理"
