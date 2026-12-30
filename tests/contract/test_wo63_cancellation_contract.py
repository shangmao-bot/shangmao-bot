"""WO-63 Task 2：Pure 入口统一 deadline 与真实 ASGI/SSE 取消契约。"""

from __future__ import annotations

import contextlib
import json
import threading
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import anyio
import httpx
import pytest
from fastapi.testclient import TestClient

from shangmao.api import advisor_harness, advisor_request_context, ai_advisor, cockpit_routes
from shangmao.api.app import create_app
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


@pytest.fixture(autouse=True)
def _drain_request_steps_after_test() -> Any:
    yield
    advisor_request_context._join_request_steps(2.0)


@pytest.mark.parametrize("stage", ["pure_preflight", "knowledge_hydration"])
def test_pure_entry_stages_share_request_absolute_deadline(
    admin_engine: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
) -> None:
    _tid, info = _enabled_tenant(admin_engine, tmp_path, monkeypatch, f"deadline_{stage}")
    _ts, seen = _install_harness_driver(monkeypatch, [])
    monkeypatch.setattr(advisor_harness, "HARNESS_TOTAL_DEADLINE_SECONDS", 0.30)
    stage_entered = threading.Event()
    stage_completed = threading.Event()
    release_stage = threading.Event()
    if stage == "pure_preflight":
        real_stage = advisor_harness.evaluate_harness_preflight
        target = advisor_harness
        target_name = "evaluate_harness_preflight"
    else:
        real_stage = cockpit_routes.hydrate_advisor_knowledge
        target = cockpit_routes
        target_name = "hydrate_advisor_knowledge"

    def slow_stage(*args: Any, **kwargs: Any) -> Any:
        stage_entered.set()
        release_stage.wait(5.0)
        stage_completed.set()
        return real_stage(*args, **kwargs)

    monkeypatch.setattr(target, target_name, slow_stage)
    app = create_app(config_dir=tmp_path)
    hdrs = _headers()
    try:
        with TestClient(app) as cli:
            _login(cli, hdrs, info["boss_username"], info["password"])
            started = time.monotonic()
            response = cli.post(
                CHAT_PATH,
                params=QPARAMS,
                headers=hdrs,
                json={"message": "你好", "advisor_channel": "byok"},
            )
            elapsed = time.monotonic() - started

        assert response.status_code == 200, response.text
        assert stage_entered.is_set()
        assert not stage_completed.is_set()
        assert elapsed < 2.5
        assert "超时" in response.json()["disclosure"]
        assert seen == []
    finally:
        release_stage.set()


def _disconnect_asgi_during_stage(
    app: Any,
    *,
    headers: dict[str, str],
    cookies: dict[str, str],
    payload: dict[str, Any],
    stage_entered: threading.Event,
) -> list[dict[str, Any]]:
    body = json.dumps(payload).encode("utf-8")
    raw_headers = [
        (key.lower().encode("ascii"), value.encode("utf-8")) for key, value in headers.items()
    ]
    raw_headers.extend(
        [
            (b"host", b"testserver"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode("ascii")),
            (
                b"cookie",
                "; ".join(f"{key}={value}" for key, value in cookies.items()).encode("utf-8"),
            ),
        ]
    )
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": STREAM_PATH,
        "raw_path": STREAM_PATH.encode("ascii"),
        "query_string": urlencode(QPARAMS).encode("ascii"),
        "headers": raw_headers,
        "client": ("127.0.0.1", 50123),
        "server": ("testserver", 80),
    }
    sent: list[dict[str, Any]] = []
    request_pending = True

    async def receive() -> dict[str, Any]:
        nonlocal request_pending
        if request_pending:
            request_pending = False
            return {"type": "http.request", "body": body, "more_body": False}
        delivered = await anyio.to_thread.run_sync(stage_entered.wait, 2.0)
        assert delivered
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    async def invoke() -> None:
        await app(scope, receive, send)

    anyio.run(invoke)
    return sent


class _ScriptedBlockingTransport(httpx.BaseTransport):
    def __init__(self, replies: list[Any], *, block_at: int) -> None:
        self._replies = list(replies)
        self._block_at = block_at
        self.requests: list[httpx.Request] = []
        self.entered = threading.Event()
        self.release = threading.Event()
        self.closed = threading.Event()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        index = len(self.requests)
        self.requests.append(request)
        if index == self._block_at:
            self.entered.set()
            self.release.wait(2.0)
            if self.closed.is_set():
                raise httpx.ReadError("synthetic disconnect", request=request)
        body = json.loads(request.content or b"{}")
        if body.get("response_format") == {"type": "json_object"}:
            plan = {
                "metric": "net_sales",
                "entity_dim": "company",
                "period": dict(QPARAMS),
                "scope": {},
                "evidence_required": ["ledger_fact"],
                "relevant_tools": ["get_company_overview"],
                "clarification_question": "",
            }
            return httpx.Response(200, json=_text_round(json.dumps(plan)), request=request)
        reply = self._replies[min(index, len(self._replies) - 1)]
        return httpx.Response(200, json=reply, request=request)

    def close(self) -> None:
        self.closed.set()
        self.release.set()


@pytest.mark.parametrize("stage", ["model_post", "local_tool", "between_rounds"])
def test_sse_disconnect_cancels_owner_and_settles_without_final(
    admin_engine: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
) -> None:
    tid, info = _enabled_tenant(admin_engine, tmp_path, monkeypatch, f"disconnect_{stage}")
    replies = [
        _tool_round(_tool_call("disconnect", "get_company_overview")),
        _text_round("不应发布"),
    ]
    ts, _unused_seen = _install_harness_driver(monkeypatch, replies)
    block_at = {"model_post": 0, "local_tool": -1, "between_rounds": -1}[stage]
    transport = _ScriptedBlockingTransport(replies, block_at=block_at)
    client = httpx.Client(transport=transport)
    monkeypatch.setattr(
        advisor_harness,
        "_make_pinned_client",
        lambda *_args, **_kwargs: (client, "https://synthetic.invalid/v1", False, False),
    )
    stage_entered = threading.Event()
    release_tool = threading.Event()
    release_between_rounds = threading.Event()
    cancel_observed = threading.Event()
    if stage == "local_tool":
        original_tool = ts.get_company_overview

        def blocked_tool(**kwargs: Any) -> Any:
            stage_entered.set()
            release_tool.wait(2.0)
            return original_tool(**kwargs)

        monkeypatch.setattr(ts, "get_company_overview", blocked_tool)
    elif stage == "between_rounds":
        real_execute_tool = advisor_harness._execute_tool

        def first_tool_complete_barrier(*args: Any, **kwargs: Any) -> Any:
            result = real_execute_tool(*args, **kwargs)
            stage_entered.set()
            assert release_between_rounds.wait(2.0)
            return result

        real_cancel = advisor_harness._AdvisorRequestContext.cancel

        def cancel_and_open_barrier(context: Any) -> None:
            cancel_observed.set()
            real_cancel(context)
            release_between_rounds.set()

        monkeypatch.setattr(advisor_harness, "_execute_tool", first_tool_complete_barrier)
        monkeypatch.setattr(
            advisor_harness._AdvisorRequestContext, "cancel", cancel_and_open_barrier
        )
    else:
        stage_entered = transport.entered

    workers: list[threading.Thread] = []
    real_thread = threading.Thread

    def spy_thread(*args: Any, **kwargs: Any) -> threading.Thread:
        worker = real_thread(*args, **kwargs)
        if kwargs.get("name") == "advisor-chat-stream":
            workers.append(worker)
        return worker

    monkeypatch.setattr(cockpit_routes.threading, "Thread", spy_thread)
    terminal_events: list[dict[str, Any]] = []
    real_finish = cockpit_routes._SseEventBuffer.finish

    def finish_spy(buffer: Any, terminal: dict[str, Any]) -> None:
        terminal_events.append(terminal)
        real_finish(buffer, terminal)

    monkeypatch.setattr(cockpit_routes._SseEventBuffer, "finish", finish_spy)
    app = create_app(config_dir=tmp_path)
    hdrs = _headers()
    request_id = f"turn_{uuid.uuid4().hex}"
    payload = {
        "message": "本期卖了多少？",
        "advisor_channel": "byok",
        "request_id": request_id,
    }
    ai_advisor.reset_advisor_rate_limits()
    with TestClient(app) as cli:
        _login(cli, hdrs, info["boss_username"], info["password"])
        cookies = dict(cli.cookies)
    try:
        sent = _disconnect_asgi_during_stage(
            app,
            headers=hdrs,
            cookies=cookies,
            payload=payload,
            stage_entered=stage_entered,
        )
        assert any(message["type"] == "http.response.start" for message in sent)
        deadline = time.monotonic() + 0.75
        while any(worker.is_alive() for worker in workers) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(workers) == 1
        assert not workers[0].is_alive(), "ASGI 断连后 owner worker 必须退出"
        record = cockpit_routes._ADVISOR_TURN_RECORDS[(tid, info["boss_user_id"], request_id)]
        assert record.done.is_set()
        assert record.error_status == 499
        assert terminal_events == []
        assert ai_advisor._ACTIVE_TOTAL == 0
        if stage == "model_post":
            assert transport.closed.is_set(), "断连必须关闭上游模型传输"
        if stage == "between_rounds":
            assert cancel_observed.is_set(), "轮次间断连必须取消请求上下文"
        if stage in {"local_tool", "between_rounds"}:
            assert len(transport.requests) == 1, "首轮后，断连不得开始第二轮执行 POST"
    finally:
        transport.close()
        release_tool.set()
        release_between_rounds.set()
        for worker in workers:
            worker.join(2.0)


def test_sse_waiter_early_disconnect_releases_permit_for_another_waiter(
    admin_engine: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tid, info = _enabled_tenant(admin_engine, tmp_path, monkeypatch, "waiter_disconnect")
    replies = [
        _tool_round(_tool_call("waiter", "get_company_overview")),
        _text_round("本期净销售额 ¥11,987.90，共 37 单。"),
    ]
    ts, _seen = _install_harness_driver(monkeypatch, replies)
    tool_entered = threading.Event()
    release_tool = threading.Event()
    original_tool = ts.get_company_overview

    def blocked_tool(**kwargs: Any) -> Any:
        tool_entered.set()
        release_tool.wait(15.0)
        return original_tool(**kwargs)

    monkeypatch.setattr(ts, "get_company_overview", blocked_tool)
    app = create_app(config_dir=tmp_path)
    hdrs = _headers()
    payload = {
        "message": "本期卖了多少？",
        "advisor_channel": "byok",
        "request_id": f"turn_{uuid.uuid4().hex}",
    }
    monkeypatch.setattr(cockpit_routes, "_ADVISOR_TURN_WAIT_SECONDS", 5.0)
    responses: list[Any] = []
    extra: Any = None
    ai_advisor.reset_advisor_rate_limits()
    with TestClient(app) as cli:
        _login(cli, hdrs, info["boss_username"], info["password"])
        try:
            owner = cli.stream("POST", STREAM_PATH, params=QPARAMS, headers=hdrs, json=payload)
            responses.append(owner.__enter__())
            assert tool_entered.wait(2.0)
            record = cockpit_routes._ADVISOR_TURN_RECORDS[
                (tid, info["boss_user_id"], payload["request_id"])
            ]
            original_done = record.done
            fourth_waiter_blocked = threading.Event()

            class _SignalingDone:
                def is_set(self) -> bool:
                    return original_done.is_set()

                def set(self) -> None:
                    original_done.set()

                def wait(self, timeout: float | None = None) -> bool:
                    fourth_waiter_blocked.set()
                    return original_done.wait(timeout)

            record.done = _SignalingDone()  # type: ignore[assignment]
            for _ in range(3):
                waiting = cli.stream(
                    "POST", STREAM_PATH, params=QPARAMS, headers=hdrs, json=payload
                )
                response = waiting.__enter__()
                responses.append(response)
                assert response.status_code == 200

            disconnect_started = time.monotonic()
            sent = _disconnect_asgi_during_stage(
                app,
                headers=hdrs,
                cookies=dict(cli.cookies),
                payload=payload,
                stage_entered=fourth_waiter_blocked,
            )
            starts = [message for message in sent if message["type"] == "http.response.start"]
            assert starts[0]["status"] == 200
            assert time.monotonic() - disconnect_started < 2.0
            assert not original_done.is_set(), "必须仍在等待 owner，不能误用完成后的重放"
            time.sleep(0.25)
            waiting = cli.stream("POST", STREAM_PATH, params=QPARAMS, headers=hdrs, json=payload)
            extra = waiting.__enter__()
            assert extra.status_code == 200, "提前关闭的 SSE 等待者必须释放全局等待许可"
        finally:
            release_tool.set()
            for response in [extra, *responses]:
                if response is not None:
                    with contextlib.suppress(Exception):
                        "".join(response.iter_text())
                    response.close()


def test_fifth_sync_duplicate_waiter_returns_real_429(
    admin_engine: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tid, info = _enabled_tenant(admin_engine, tmp_path, monkeypatch, "sync_waiters")
    replies = [
        _tool_round(_tool_call("sync_wait", "get_company_overview")),
        _text_round("本期净销售额 ¥11,987.90，共 37 单。"),
    ]
    ts, _seen = _install_harness_driver(monkeypatch, replies)
    tool_entered = threading.Event()
    release_tool = threading.Event()
    original_tool = ts.get_company_overview

    def blocked_tool(**kwargs: Any) -> Any:
        tool_entered.set()
        release_tool.wait(15.0)
        return original_tool(**kwargs)

    monkeypatch.setattr(ts, "get_company_overview", blocked_tool)
    app = create_app(config_dir=tmp_path)
    hdrs = _headers()
    payload = {
        "message": "本期卖了多少？",
        "advisor_channel": "byok",
        "request_id": f"turn_{uuid.uuid4().hex}",
    }
    waiters: list[threading.Thread] = []
    results: list[Any] = []
    ai_advisor.reset_advisor_rate_limits()
    with TestClient(app) as cli:
        _login(cli, hdrs, info["boss_username"], info["password"])
        owner_response = cli.stream("POST", STREAM_PATH, params=QPARAMS, headers=hdrs, json=payload)
        owner = owner_response.__enter__()
        try:
            assert owner.status_code == 200
            assert tool_entered.wait(2.0)

            def wait_for_result() -> None:
                results.append(cli.post(CHAT_PATH, params=QPARAMS, headers=hdrs, json=payload))

            for _ in range(4):
                waiter = threading.Thread(target=wait_for_result, daemon=True)
                waiter.start()
                waiters.append(waiter)
            time.sleep(0.25)
            assert len(results) == 0
            fifth = cli.post(CHAT_PATH, params=QPARAMS, headers=hdrs, json=payload)
            assert fifth.status_code == 429, fifth.text
            assert fifth.headers.get("retry-after") == "1"
        finally:
            release_tool.set()
            for waiter in waiters:
                waiter.join(3.0)
            with contextlib.suppress(Exception):
                "".join(owner.iter_text())
            owner.close()

    assert all(not waiter.is_alive() for waiter in waiters)
    assert [response.status_code for response in results] == [200, 200, 200, 200]


class _ContractSlowStream(httpx.SyncByteStream):
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def __iter__(self) -> Any:
        for index in range(0, len(self._payload), 2):
            time.sleep(0.04)
            yield self._payload[index : index + 2]


@pytest.mark.parametrize("mode", ["normal", "slow_drip_timeout"])
def test_sync_and_sse_have_identical_terminal_response(
    admin_engine: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    _tid, info = _enabled_tenant(admin_engine, tmp_path, monkeypatch, f"parity_{mode}")
    reply = "本期净销售额 ¥11,987.90，共 37 单。\n- 建议复核"
    replies = [_tool_round(_tool_call("parity", "get_company_overview")), _text_round(reply)]
    _ts, _unused_seen = _install_harness_driver(monkeypatch, replies)
    if mode == "slow_drip_timeout":
        monkeypatch.setattr(advisor_harness, "HARNESS_TOTAL_DEADLINE_SECONDS", 0.30)

    def pinned_factory(*_args: Any, **_kwargs: Any) -> tuple[Any, str, bool, bool]:
        round_replies = list(replies)

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content or b"{}")
            planning = body.get("response_format") == {"type": "json_object"}
            if planning:
                plan = {
                    "metric": "net_sales",
                    "entity_dim": "company",
                    "period": dict(QPARAMS),
                    "scope": {},
                    "evidence_required": ["ledger_fact"],
                    "relevant_tools": ["get_company_overview"],
                    "clarification_question": "",
                }
                if mode != "slow_drip_timeout":
                    return httpx.Response(200, json=_text_round(json.dumps(plan)), request=request)
                raw = json.dumps(_text_round(json.dumps(plan))).encode("utf-8")
                return httpx.Response(200, stream=_ContractSlowStream(raw), request=request)
            if mode == "slow_drip_timeout":
                raw = json.dumps(round_replies[0]).encode("utf-8")
                return httpx.Response(200, stream=_ContractSlowStream(raw), request=request)
            payload = round_replies.pop(0) if round_replies else _text_round(reply)
            return httpx.Response(200, json=payload, request=request)

        client = httpx.Client(transport=httpx.MockTransport(handler))
        return client, "https://synthetic.invalid/v1", False, True

    monkeypatch.setattr(advisor_harness, "_make_pinned_client", pinned_factory)
    app = create_app(config_dir=tmp_path)
    hdrs = _headers()
    payload = {"message": "本期卖了多少？", "advisor_channel": "byok"}
    ai_advisor.reset_advisor_rate_limits()
    with TestClient(app) as cli:
        _login(cli, hdrs, info["boss_username"], info["password"])
        synced = cli.post(CHAT_PATH, params=QPARAMS, headers=hdrs, json=payload)
        streamed = cli.post(STREAM_PATH, params=QPARAMS, headers=hdrs, json=payload)

    assert synced.status_code == 200, synced.text
    assert streamed.status_code == 200, streamed.text
    frames = _parse_sse(streamed.text)
    assert frames[-1][0] == "final"
    streamed_response = frames[-1][1]["response"]
    assert streamed_response == synced.json()
    if mode == "slow_drip_timeout":
        assert "超时" in synced.json()["disclosure"]
    else:
        assert synced.json()["reply"] == reply.splitlines()[0]
        expected_bullets = [line.removeprefix("- ") for line in reply.splitlines()[1:]]
        assert synced.json()["bullets"] == expected_bullets


@pytest.mark.parametrize("entry", ["sync", "sse"])
@pytest.mark.parametrize("stage", ["main_validation", "pure_preflight"])
def test_every_verify_block_deadline_uses_static_response_without_reentry(
    admin_engine: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    entry: str,
    stage: str,
) -> None:
    tid, info = _enabled_tenant(admin_engine, tmp_path, monkeypatch, f"verify_{entry}_{stage}")
    _ts, _seen = _install_harness_driver(monkeypatch, [_text_round("你好。")])
    monkeypatch.setattr(advisor_harness, "HARNESS_TOTAL_DEADLINE_SECONDS", 0.75)
    block_entered = threading.Event()
    block_completed = threading.Event()
    release_block = threading.Event()
    if stage == "pure_preflight":
        real_preflight = advisor_harness.evaluate_harness_preflight

        def slow_preflight(*args: Any, **kwargs: Any) -> Any:
            block_entered.set()
            release_block.wait(5.0)
            block_completed.set()
            return real_preflight(*args, **kwargs)

        monkeypatch.setattr(advisor_harness, "evaluate_harness_preflight", slow_preflight)
    real_verify = advisor_harness.verify_advisor_output
    verify_calls = 0

    def blocked_every_verify(*args: Any, **kwargs: Any) -> Any:
        nonlocal verify_calls
        verify_calls += 1
        block_entered.set()
        release_block.wait(5.0)
        block_completed.set()
        return real_verify(*args, **kwargs)

    monkeypatch.setattr(advisor_harness, "verify_advisor_output", blocked_every_verify)
    workers: list[threading.Thread] = []
    real_thread = threading.Thread

    def spy_thread(*args: Any, **kwargs: Any) -> threading.Thread:
        worker = real_thread(*args, **kwargs)
        if kwargs.get("name") == "advisor-chat-stream":
            workers.append(worker)
        return worker

    monkeypatch.setattr(cockpit_routes.threading, "Thread", spy_thread)
    app = create_app(config_dir=tmp_path)
    hdrs = _headers()
    request_id = f"turn_{uuid.uuid4().hex}"
    payload = {"message": "你好", "advisor_channel": "byok", "request_id": request_id}
    ai_advisor.reset_advisor_rate_limits()
    try:
        with TestClient(app) as cli:
            _login(cli, hdrs, info["boss_username"], info["password"])
            started = time.monotonic()
            if entry == "sync":
                response = cli.post(CHAT_PATH, params=QPARAMS, headers=hdrs, json=payload)
                elapsed = time.monotonic() - started
                assert response.status_code == 200, response.text
                body = response.json()
            else:
                response = cli.post(STREAM_PATH, params=QPARAMS, headers=hdrs, json=payload)
                elapsed = time.monotonic() - started
                assert response.status_code == 200, response.text
                frames = _parse_sse(response.text)
                assert frames[-1][0] == "final"
                body = frames[-1][1]["response"]

        assert block_entered.is_set()
        assert not block_completed.is_set()
        assert elapsed < 2.5
        assert verify_calls == (1 if stage == "main_validation" else 0)
        assert body["reply"] == "本轮未能完成对话：连接自有大模型超时，请稍后重试或缩小问题范围。"
        assert (
            body["disclosure"] == "智能工具查账未生效（自配模型响应超时），已按安全策略终止本轮处理"
        )
        assert body["tool_trace"] == []
        record = cockpit_routes._ADVISOR_TURN_RECORDS[(tid, info["boss_user_id"], request_id)]
        assert record.done.is_set()
        assert record.error_status is None
        assert record.response is not None
        assert record.response.model_dump(mode="json") == body
        assert all(not worker.is_alive() for worker in workers)
        assert ai_advisor._ACTIVE_TOTAL == 0
    finally:
        release_block.set()


@pytest.mark.parametrize("entry", ["sync", "sse"])
def test_advisor_deadline_clock_starts_before_resolve_viewer(
    admin_engine: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    entry: str,
) -> None:
    """总时限从路由入口即开始计时，resolve_viewer 耗时计入总预算而不叠加上限。"""
    _tid, info = _enabled_tenant(admin_engine, tmp_path, monkeypatch, f"auth_budget_{entry}")
    _ts, seen = _install_harness_driver(monkeypatch, [_text_round("不应调用模型")])
    monkeypatch.setattr(advisor_harness, "HARNESS_TOTAL_DEADLINE_SECONDS", 0.12)
    real_resolve = cockpit_routes.resolve_viewer
    slow_next_auth = False

    def delayed_resolve(*args: Any, **kwargs: Any) -> Any:
        if slow_next_auth:
            time.sleep(0.18)
        return real_resolve(*args, **kwargs)

    monkeypatch.setattr(cockpit_routes, "resolve_viewer", delayed_resolve)
    app = create_app(config_dir=tmp_path)
    hdrs = _headers()
    payload = {
        "message": "你好",
        "advisor_channel": "byok",
        "request_id": f"turn_{uuid.uuid4().hex}",
    }
    ai_advisor.reset_advisor_rate_limits()
    with TestClient(app) as cli:
        _login(cli, hdrs, info["boss_username"], info["password"])
        slow_next_auth = True
        if entry == "sync":
            response = cli.post(CHAT_PATH, params=QPARAMS, headers=hdrs, json=payload)
            assert response.status_code == 504, response.text
        else:
            response = cli.post(STREAM_PATH, params=QPARAMS, headers=hdrs, json=payload)
            assert response.status_code == 200, response.text
            frames = _parse_sse(response.text)
            assert frames[-1][0] == "error"
            assert frames[-1][1]["status"] == 504
    assert seen == []
    assert ai_advisor._ACTIVE_TOTAL == 0


def test_sse_disconnect_during_every_blocked_verify_settles_499(
    admin_engine: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tid, info = _enabled_tenant(admin_engine, tmp_path, monkeypatch, "verify_disconnect")
    _ts, _seen = _install_harness_driver(monkeypatch, [_text_round("你好。")])
    real_verify = advisor_harness.verify_advisor_output
    verify_entered = threading.Event()
    release_verify = threading.Event()
    verify_calls = 0

    def blocked_every_verify(*args: Any, **kwargs: Any) -> Any:
        nonlocal verify_calls
        verify_calls += 1
        verify_entered.set()
        release_verify.wait(2.0)
        return real_verify(*args, **kwargs)

    monkeypatch.setattr(advisor_harness, "verify_advisor_output", blocked_every_verify)
    workers: list[threading.Thread] = []
    real_thread = threading.Thread

    def spy_thread(*args: Any, **kwargs: Any) -> threading.Thread:
        worker = real_thread(*args, **kwargs)
        if kwargs.get("name") == "advisor-chat-stream":
            workers.append(worker)
        return worker

    monkeypatch.setattr(cockpit_routes.threading, "Thread", spy_thread)
    terminal_events: list[dict[str, Any]] = []
    real_finish = cockpit_routes._SseEventBuffer.finish

    def finish_spy(buffer: Any, terminal: dict[str, Any]) -> None:
        terminal_events.append(terminal)
        real_finish(buffer, terminal)

    monkeypatch.setattr(cockpit_routes._SseEventBuffer, "finish", finish_spy)
    app = create_app(config_dir=tmp_path)
    hdrs = _headers()
    request_id = f"turn_{uuid.uuid4().hex}"
    payload = {"message": "你好", "advisor_channel": "byok", "request_id": request_id}
    ai_advisor.reset_advisor_rate_limits()
    with TestClient(app) as cli:
        _login(cli, hdrs, info["boss_username"], info["password"])
        cookies = dict(cli.cookies)
    try:
        _disconnect_asgi_during_stage(
            app,
            headers=hdrs,
            cookies=cookies,
            payload=payload,
            stage_entered=verify_entered,
        )
        deadline = time.monotonic() + 0.75
        while any(worker.is_alive() for worker in workers) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(workers) == 1
        assert not workers[0].is_alive()
        assert verify_calls == 1
        record = cockpit_routes._ADVISOR_TURN_RECORDS[(tid, info["boss_user_id"], request_id)]
        assert record.done.is_set()
        assert record.error_status == 499
        assert terminal_events == []
        assert ai_advisor._ACTIVE_TOTAL == 0
    finally:
        release_verify.set()
        for worker in workers:
            worker.join(2.0)
