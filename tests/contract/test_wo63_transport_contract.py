"""WO-63 Task 1：SSE 有界发布、终态顺序与跨入口幂等契约测试。"""

from __future__ import annotations

import contextlib
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from shangmao.api import advisor_harness, ai_advisor, cockpit_routes
from shangmao.api.app import create_app
from tests.contract.test_wo60_advisor_harness_contract import (
    CHAT_PATH,
    QPARAMS,
    STREAM_PATH,
    _enable_harness,
    _headers,
    _install_harness_driver,
    _login,
    _parse_sse,
    _spy_harness,
    _text_round,
    _tool_call,
    _tool_round,
)
from tests.contract.test_zk1_channel import _seed_channel_tenant

pytestmark = pytest.mark.contract


def _enabled_tenant(
    admin_engine: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prefix: str
) -> tuple[str, dict[str, Any]]:
    tid = f"t_wo63_{prefix}_{uuid.uuid4().hex[:8]}"
    info = _seed_channel_tenant(admin_engine, tid, cloud_enabled=False, byok_enabled=True)
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    _enable_harness(tmp_path, tid, info["boss_user_id"])
    return tid, info


def _wait_slot_released(tid: str, user_id: str) -> None:
    deadline = time.monotonic() + 3.0
    while (tid, user_id) in ai_advisor._ACTIVE_USERS and time.monotonic() < deadline:
        time.sleep(0.01)
    assert (tid, user_id) not in ai_advisor._ACTIVE_USERS


def test_sse_without_consumer_is_bounded_and_releases_worker_slot(
    admin_engine: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tid, info = _enabled_tenant(admin_engine, tmp_path, monkeypatch, "bounded")
    _install_harness_driver(monkeypatch, [])

    def many_events(**kwargs: Any) -> Any:
        yield {"type": "status", "message": " synthetic progress "}
        for idx in range(80):
            yield {"type": "tool_start", "tool": "synthetic", "label": str(idx)}
            yield {"type": "tool_done", "tool": "synthetic", "ok": True}
        response = kwargs["local_draft"].model_copy(
            update={"engine_mode": "byok_harness", "route_decision": "local_free"}
        )
        yield {"type": "final", "response": response.model_dump(mode="json")}

    monkeypatch.setattr(advisor_harness, "iter_advisor_harness_events", many_events)
    app = create_app(config_dir=tmp_path)
    hdrs = _headers()
    with TestClient(app) as cli:
        _login(cli, hdrs, info["boss_username"], info["password"])
        ai_advisor.reset_advisor_rate_limits()
        with cli.stream(
            "POST",
            STREAM_PATH,
            params=QPARAMS,
            headers=hdrs,
            json={"message": "你好", "advisor_channel": "byok"},
        ) as response:
            assert response.status_code == 200
            _wait_slot_released(tid, info["boss_user_id"])
            body = "".join(response.iter_text())

    frames = _parse_sse(body)
    kinds = [name for name, _payload in frames]
    assert len([kind for kind in kinds if kind not in {"final", "error"}]) <= 32
    assert kinds.count("final") == 1
    assert kinds[-1] == "final"
    assert ai_advisor._ACTIVE_TOTAL == 0


@pytest.mark.parametrize("terminal", ["final", "error"])
def test_terminal_is_published_after_slot_release_without_trailing_heartbeat(
    admin_engine: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    terminal: str,
) -> None:
    _tid, info = _enabled_tenant(admin_engine, tmp_path, monkeypatch, f"order_{terminal}")
    _install_harness_driver(monkeypatch, [])

    def delayed_events(**kwargs: Any) -> Any:
        yield {"type": "status", "message": "synthetic progress"}
        time.sleep(0.08)
        if terminal == "error":
            return
        response = kwargs["local_draft"].model_copy(
            update={"engine_mode": "byok_harness", "route_decision": "local_free"}
        )
        yield {"type": "final", "response": response.model_dump(mode="json")}

    monkeypatch.setattr(advisor_harness, "iter_advisor_harness_events", delayed_events)
    if terminal == "error":
        def fail_safe_response(*_args: Any, **_kwargs: Any) -> Any:
            raise HTTPException(503, "synthetic ordinary failure")

        monkeypatch.setattr(
            advisor_harness, "_build_same_mode_safe_harness_response", fail_safe_response
        )

    real_slot = cockpit_routes.advisor_request_slot
    exit_started = threading.Event()
    allow_exit = threading.Event()

    def gated_slot(*args: Any, **kwargs: Any) -> Any:
        delegate = real_slot(*args, **kwargs)

        class _GatedSlot:
            def __enter__(self) -> Any:
                return delegate.__enter__()

            def __exit__(self, *exc: Any) -> Any:
                exit_started.set()
                assert allow_exit.wait(2.0)
                return delegate.__exit__(*exc)

        return _GatedSlot()

    monkeypatch.setattr(cockpit_routes, "advisor_request_slot", gated_slot)
    monkeypatch.setattr(cockpit_routes, "_SSE_HEARTBEAT_SECONDS", 0.02)
    app = create_app(config_dir=tmp_path)
    hdrs = _headers()
    chunks: list[str] = []
    active_at_terminal: list[set[tuple[str, str]]] = []
    terminal_seen = threading.Event()

    with TestClient(app) as cli:
        _login(cli, hdrs, info["boss_username"], info["password"])
        ai_advisor.reset_advisor_rate_limits()
        with cli.stream(
            "POST",
            STREAM_PATH,
            params=QPARAMS,
            headers=hdrs,
            json={"message": "你好", "advisor_channel": "byok"},
        ) as response:
            assert response.status_code == 200
            assert exit_started.wait(2.0)

            def consume() -> None:
                for chunk in response.iter_text():
                    chunks.append(chunk)
                    if f"event: {terminal}" in chunk and not terminal_seen.is_set():
                        active_at_terminal.append(set(ai_advisor._ACTIVE_USERS))
                        terminal_seen.set()

            reader = threading.Thread(target=consume, daemon=True)
            reader.start()
            time.sleep(0.1)
            terminal_before_slot_exit = terminal_seen.is_set()
            allow_exit.set()
            reader.join(2.0)
            assert not reader.is_alive()

    assert not terminal_before_slot_exit, "槽位收尾前 final/error 不得对客户端可见"
    assert terminal_seen.is_set()
    assert active_at_terminal == [set()]
    terminal_indexes = [idx for idx, chunk in enumerate(chunks) if f"event: {terminal}" in chunk]
    assert len(terminal_indexes) == 1
    assert any(": keep-alive" in chunk for chunk in chunks[: terminal_indexes[0]])
    assert all(": keep-alive" not in chunk for chunk in chunks[terminal_indexes[0] + 1 :])
    assert ai_advisor._ACTIVE_TOTAL == 0


def test_same_request_id_sync_then_stream_executes_harness_once(
    admin_engine: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tid, info = _enabled_tenant(admin_engine, tmp_path, monkeypatch, "idempotent")
    reply = "本期净销售额 ¥11,987.90，共 37 单。\n- 建议复核"
    _ts, seen = _install_harness_driver(
        monkeypatch,
        [_tool_round(_tool_call("once", "get_company_overview")), _text_round(reply)],
    )
    calls = _spy_harness(monkeypatch)
    app = create_app(config_dir=tmp_path)
    hdrs = _headers()
    request_id = f"turn_{uuid.uuid4().hex}"
    payload = {"message": "本期卖了多少？", "advisor_channel": "byok", "request_id": request_id}

    with TestClient(app) as cli:
        _login(cli, hdrs, info["boss_username"], info["password"])
        ai_advisor.reset_advisor_rate_limits()
        synced = cli.post(CHAT_PATH, params=QPARAMS, headers=hdrs, json=payload)
        assert synced.status_code == 200, synced.text
        streamed = cli.post(STREAM_PATH, params=QPARAMS, headers=hdrs, json=payload)
        assert streamed.status_code == 200, streamed.text

    frames = _parse_sse(streamed.text)
    assert [name for name, _payload in frames] == ["final"]
    assert frames[0][1]["response"] == synced.json()
    assert calls == {"run": 1, "iter": 0}
    assert len(seen) == 3


@pytest.mark.parametrize("conflict_kind", ["message", "filters"])
def test_same_request_id_with_different_payload_or_filters_returns_409(
    admin_engine: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    conflict_kind: str,
) -> None:
    _tid, info = _enabled_tenant(admin_engine, tmp_path, monkeypatch, f"conflict_{conflict_kind}")
    reply = "本期净销售额 ¥11,987.90，共 37 单。\n- 建议复核"
    _ts, seen = _install_harness_driver(
        monkeypatch,
        [_tool_round(_tool_call("once", "get_company_overview")), _text_round(reply)],
    )
    calls = _spy_harness(monkeypatch)
    app = create_app(config_dir=tmp_path)
    hdrs = _headers()
    request_id = f"turn_{uuid.uuid4().hex}"
    payload = {"message": "本期卖了多少？", "advisor_channel": "byok", "request_id": request_id}

    with TestClient(app) as cli:
        _login(cli, hdrs, info["boss_username"], info["password"])
        ai_advisor.reset_advisor_rate_limits()
        first = cli.post(CHAT_PATH, params=QPARAMS, headers=hdrs, json=payload)
        assert first.status_code == 200, first.text
        conflict_payload = dict(payload)
        conflict_params = dict(QPARAMS)
        if conflict_kind == "message":
            conflict_payload["message"] = "请查另一件完全不同的事情"
        else:
            conflict_params["sku"] = "SYNTHETIC-DIFFERENT-SKU"
        conflict = cli.post(
            STREAM_PATH, params=conflict_params, headers=hdrs, json=conflict_payload
        )

    assert conflict.status_code == 409, conflict.text
    assert "request ID" in conflict.json()["detail"]
    assert calls == {"run": 1, "iter": 0}
    assert len(seen) == 3


def test_same_request_id_stream_inflight_then_sync_waits_for_same_result(
    admin_engine: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tid, info = _enabled_tenant(admin_engine, tmp_path, monkeypatch, "inflight")
    reply = "本期净销售额 ¥11,987.90，共 37 单。\n- 建议复核"
    ts, seen = _install_harness_driver(
        monkeypatch,
        [_tool_round(_tool_call("once", "get_company_overview")), _text_round(reply)],
    )
    calls = _spy_harness(monkeypatch)
    tool_entered = threading.Event()
    release_tool = threading.Event()
    original_tool = ts.get_company_overview

    def blocked_tool(**kwargs: Any) -> Any:
        tool_entered.set()
        assert release_tool.wait(3.0)
        return original_tool(**kwargs)

    monkeypatch.setattr(ts, "get_company_overview", blocked_tool)
    app = create_app(config_dir=tmp_path)
    hdrs = _headers()
    payload = {
        "message": "本期卖了多少？",
        "advisor_channel": "byok",
        "request_id": f"turn_{uuid.uuid4().hex}",
    }
    results: dict[str, Any] = {}

    with TestClient(app) as cli:
        _login(cli, hdrs, info["boss_username"], info["password"])
        ai_advisor.reset_advisor_rate_limits()

        def request(path: str, key: str) -> None:
            try:
                results[key] = cli.post(path, params=QPARAMS, headers=hdrs, json=payload)
            except BaseException as exc:
                results[key] = exc

        stream_thread = threading.Thread(target=request, args=(STREAM_PATH, "stream"))
        sync_thread = threading.Thread(target=request, args=(CHAT_PATH, "sync"))
        stream_thread.start()
        try:
            assert tool_entered.wait(2.0)
            sync_thread.start()
            time.sleep(0.15)
            assert sync_thread.is_alive(), "重复请求应等待在执行结果，而不是重新执行"
        finally:
            release_tool.set()
            stream_thread.join(5.0)
            if sync_thread.is_alive() or sync_thread.ident is not None:
                sync_thread.join(5.0)

    assert not stream_thread.is_alive() and not sync_thread.is_alive()
    assert not isinstance(results["stream"], BaseException), results["stream"]
    assert not isinstance(results["sync"], BaseException), results["sync"]
    assert results["stream"].status_code == 200, results["stream"].text
    assert results["sync"].status_code == 200, results["sync"].text
    frames = _parse_sse(results["stream"].text)
    assert [name for name, _payload in frames] == [
        "status",
        "query_plan",
        "tool_start",
        "tool_done",
        "final",
    ]
    assert frames[-1][1]["response"] == results["sync"].json()
    assert calls == {"run": 0, "iter": 1}
    assert len(seen) == 3
    assert ts.names == ["get_company_overview"]


def test_duplicate_inflight_streams_have_one_worker_and_bounded_waiters(
    admin_engine: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tid, info = _enabled_tenant(admin_engine, tmp_path, monkeypatch, "waiters")
    reply = "本期净销售额 ¥11,987.90，共 37 单。\n- 建议复核"
    ts, seen = _install_harness_driver(
        monkeypatch,
        [_tool_round(_tool_call("once", "get_company_overview")), _text_round(reply)],
    )
    calls = _spy_harness(monkeypatch)
    tool_entered = threading.Event()
    release_tool = threading.Event()
    original_tool = ts.get_company_overview

    def blocked_tool(**kwargs: Any) -> Any:
        tool_entered.set()
        assert release_tool.wait(15.0)
        return original_tool(**kwargs)

    monkeypatch.setattr(ts, "get_company_overview", blocked_tool)
    real_thread = threading.Thread
    execution_workers: list[threading.Thread] = []

    def spy_thread(*args: Any, **kwargs: Any) -> threading.Thread:
        worker = real_thread(*args, **kwargs)
        if kwargs.get("name") == "advisor-chat-stream":
            execution_workers.append(worker)
        return worker

    monkeypatch.setattr(cockpit_routes.threading, "Thread", spy_thread)
    app = create_app(config_dir=tmp_path)
    hdrs = _headers()
    payload = {
        "message": "本期卖了多少？",
        "advisor_channel": "byok",
        "request_id": f"turn_{uuid.uuid4().hex}",
    }
    duplicate_responses: list[Any] = []
    streamed_bodies: list[str] = []

    with TestClient(app) as cli:
        _login(cli, hdrs, info["boss_username"], info["password"])
        ai_advisor.reset_advisor_rate_limits()
        with contextlib.ExitStack() as stack:
            owner = stack.enter_context(
                cli.stream("POST", STREAM_PATH, params=QPARAMS, headers=hdrs, json=payload)
            )
            assert owner.status_code == 200
            assert tool_entered.wait(2.0)
            try:
                for _ in range(6):
                    duplicate_responses.append(
                        stack.enter_context(
                            cli.stream(
                                "POST", STREAM_PATH, params=QPARAMS, headers=hdrs, json=payload
                            )
                        )
                    )
            finally:
                release_tool.set()
            streamed_bodies.append("".join(owner.iter_text()))
            for response in duplicate_responses:
                if response.status_code == 200:
                    streamed_bodies.append("".join(response.iter_text()))
            replayed = cli.post(STREAM_PATH, params=QPARAMS, headers=hdrs, json=payload)
            assert replayed.status_code == 200, replayed.text
            streamed_bodies.append(replayed.text)

    assert [response.status_code for response in duplicate_responses] == [
        200,
        200,
        200,
        200,
        429,
        429,
    ]
    assert all(response.headers.get("retry-after") for response in duplicate_responses[-2:])
    assert len(execution_workers) == 1, "重复 SSE 不得创建等待 worker；完成后重放也应零 worker"
    assert calls == {"run": 0, "iter": 1}
    assert len(seen) == 3
    assert ts.names == ["get_company_overview"]
    assert len(streamed_bodies) == 6
    for body in streamed_bodies:
        frames = _parse_sse(body)
        assert [name for name, _payload in frames][-1] == "final"
        assert sum(name == "final" for name, _payload in frames) == 1


@pytest.mark.parametrize("failure_stage", ["factory", "enter"])
def test_slot_acquisition_failures_settle_claimed_turn(
    admin_engine: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_stage: str,
) -> None:
    tid, info = _enabled_tenant(admin_engine, tmp_path, monkeypatch, f"slot_{failure_stage}")
    _ts, seen = _install_harness_driver(monkeypatch, [])
    failure_calls: list[tuple[Any, int]] = []
    real_fail = cockpit_routes._fail_advisor_turn

    def fail_spy(record: Any, status: int, *args: Any, **kwargs: Any) -> Any:
        failure_calls.append((record, status))
        return real_fail(record, status, *args, **kwargs)

    def broken_slot(*_args: Any, **_kwargs: Any) -> Any:
        if failure_stage == "factory":
            raise RuntimeError("synthetic slot factory failure")

        class _BrokenSlot:
            def __enter__(self) -> Any:
                raise RuntimeError("synthetic slot enter failure")

            def __exit__(self, *_exc: Any) -> None:
                return None

        return _BrokenSlot()

    monkeypatch.setattr(cockpit_routes, "advisor_request_slot", broken_slot)
    monkeypatch.setattr(cockpit_routes, "_fail_advisor_turn", fail_spy)
    app = create_app(config_dir=tmp_path)
    hdrs = _headers()
    request_id = f"turn_{uuid.uuid4().hex}"
    payload = {"message": "你好", "advisor_channel": "byok", "request_id": request_id}

    with TestClient(app) as cli:
        _login(cli, hdrs, info["boss_username"], info["password"])
        ai_advisor.reset_advisor_rate_limits()
        with pytest.raises(RuntimeError, match=f"synthetic slot {failure_stage} failure"):
            cli.post(STREAM_PATH, params=QPARAMS, headers=hdrs, json=payload)

    record = cockpit_routes._ADVISOR_TURN_RECORDS[(tid, info["boss_user_id"], request_id)]
    assert failure_calls == [(record, 500)]
    assert record.done.is_set()
    assert record.error_status == 500
    assert record.error_message == "参谋查询失败，请稍后重试"
    assert seen == []
    assert ai_advisor._ACTIVE_TOTAL == 0
