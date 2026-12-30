"""WO-60 Track B 契约测试：Harness 知情同意、默认关闭回归、/chat 分流与 /chat/stream SSE 事件流。

全程只消费合成种子数据；模型接口与 BYOK 密钥读取均被打桩，绝不访问真实网络或密钥文件。
"""

from __future__ import annotations

import base64
import json
import stat
import uuid
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api import advisor_harness, ai_advisor, cloud_advisor, cockpit_routes
from shangmao.api.app import create_app
from shangmao.api.cockpit_assets import (
    COCKPIT_ASSETS_STALE_HEADER,
    COCKPIT_BUILD_EXPECTED_HEADER,
    COCKPIT_BUILD_HEADER,
    get_cockpit_build_hash,
)
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_queries import CockpitFilters, query_overview
from shangmao.db.engine import app_engine
from shangmao.db.session import rls_session
from shangmao.knowledge.judgment_kb import upsert_judgment_rule
from tests.contract.test_zk1_channel import (
    _install_gateway_spies,
    _reset_counts,
    _seed_channel_tenant,
)

pytestmark = pytest.mark.contract

CONSENT_MSG = "启用智能工具查账前必须先勾选明文查账结果外发知情同意"
QPARAMS = {"period_start": "2026-09-01", "period_end": "2026-10-01", "as_of_date": "2026-09-30"}
CHAT_PATH = "/api/workbench/advisor/chat"
STREAM_PATH = "/api/workbench/advisor/chat/stream"
STATUS_PATH = "/api/workbench/advisor/cloud/status"
BYOK_PATH = "/api/workbench/advisor/cloud/byok"
GROUNDED_REPLY = "本期净销售额 ¥11,987.90，共 37 单。\n- 建议复核"


class _FakeToolset:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.names: list[str] = []

    def _record(self, name: str, kwargs: dict[str, Any]) -> None:
        self.names.append(name)
        self.calls.append(dict(kwargs))

    def get_company_overview(self, **kwargs: Any) -> dict[str, Any]:
        self._record("get_company_overview", kwargs)
        return {
            "tool": "get_company_overview",
            "viewer": {"tenant_id": "t", "user_id": "u", "role": "boss"},
            "caliber_notice": "确定性只读查询",
            "data": {"kpi": {"net_sales_cents": 1198790, "order_count": 37}},
        }

    def search_entities(self, **kwargs: Any) -> dict[str, Any]:
        self._record("search_entities", kwargs)
        return {
            "tool": "search_entities",
            "data": {
                "query": kwargs.get("query", ""),
                "products": [{"sku": "SKU-WATER", "name": "山泉矿泉水", "base_category": "饮料"}],
                "brands": [],
                "customers": [],
                "regions": [],
            },
        }

    def get_data_completeness_audit(self, **kwargs: Any) -> dict[str, Any]:
        self._record("get_data_completeness_audit", kwargs)
        return {
            "tool": "get_data_completeness_audit",
            "data": {
                "sync_span": {"business_days": 2, "confirmed_orders": 4, "confirmed_returns": 1},
                "period_coverage": {"return_coverage_status": "complete"},
                "pending_reasons": ["合成数据：效期待核"],
            },
        }

    def get_profit_and_loss_ranking(self, **kwargs: Any) -> dict[str, Any]:
        self._record("get_profit_and_loss_ranking", kwargs)
        return {
            "tool": "get_profit_and_loss_ranking",
            "data": {"summary": {"gross_margin_one_pct": 5.2, "gross_profit_one_cents": 36000}},
        }

    def get_returns_analysis(self, **kwargs: Any) -> dict[str, Any]:
        self._record("get_returns_analysis", kwargs)
        return {
            "tool": "get_returns_analysis",
            "data": {
                "summary": {
                    "returns_cents": 37427660,
                    "net_sales_cents": 100000000,
                    "return_rate_pct": 12.5,
                    "return_doc_count": 7,
                },
                "top_return_customers": [{"customer_name": "松林超市", "returns_cents": 2000000}],
            },
        }


def _tool_call(call_id: str, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args or {})},
    }


def _tool_round(*calls: dict[str, Any]) -> dict[str, Any]:
    return {"choices": [{"message": {"content": None, "tool_calls": list(calls)}}]}


def _text_round(text: str) -> dict[str, Any]:
    return {"choices": [{"message": {"content": text}}]}


def _parse_sse(text: str) -> list[tuple[str, dict[str, Any]]]:
    frames: list[tuple[str, dict[str, Any]]] = []
    for block in text.split("\n\n"):
        if not block.strip() or block.lstrip().startswith(":"):
            continue
        event = ""
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip(" "))
        assert data_lines, block
        frames.append((event, json.loads("\n".join(data_lines))))
    return frames


def _automatic_plan(queue: list[Any]) -> dict[str, Any]:
    if queue and isinstance(queue[0], dict):
        choices = queue[0].get("choices")
        message = choices[0].get("message", {}) if isinstance(choices, list) and choices else {}
        content = str(message.get("content") or "").strip()
        if content and not any(char.isdigit() for char in content):
            return {
                "metric": "conversation",
                "entity_dim": "company",
                "period": dict(QPARAMS),
                "scope": {},
                "evidence_required": [],
                "relevant_tools": [],
                "clarification_question": "",
            }
    tool_names: list[str] = []
    for reply in queue:
        if not isinstance(reply, dict):
            continue
        choices = reply.get("choices")
        message = choices[0].get("message", {}) if isinstance(choices, list) and choices else {}
        for call in message.get("tool_calls") or []:
            name = str(call.get("function", {}).get("name") or "")
            if (
                name in advisor_harness.ALL_TOOL_SPECS
                or name in advisor_harness.EXPERT_MCP_TOOL_SPECS
            ) and name not in tool_names:
                tool_names.append(name)
    return {
        "metric": "roi" if "get_roi_analysis" in tool_names else "net_sales",
        "entity_dim": "company",
        "period": dict(QPARAMS),
        "scope": {},
        "evidence_required": ["ledger_fact"],
        "relevant_tools": tool_names,
        "clarification_question": "",
    }


def _install_harness_driver(
    monkeypatch: pytest.MonkeyPatch,
    replies: list[Any],
    *,
    keep_real_toolset: bool = False,
) -> tuple[_FakeToolset, list[httpx.Request]]:
    """把模型接口与密钥读取打成桩：零网络、零真实密钥；默认再注入假工具集。"""
    seen: list[httpx.Request] = []
    queue = list(replies)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = json.loads(request.content or b"{}")
        if body.get("response_format") == {"type": "json_object"}:
            first_text = ""
            if queue and isinstance(queue[0], dict):
                choices = queue[0].get("choices")
                if isinstance(choices, list) and choices:
                    first_text = str(choices[0].get("message", {}).get("content") or "")
            if not ('"metric"' in first_text or "relevant_tools" in first_text):
                plan_queue = queue
                if queue and callable(queue[0]):
                    preview = queue[0](request)
                    if isinstance(preview, dict):
                        plan_queue = [preview]
                return httpx.Response(
                    200, json=_text_round(json.dumps(_automatic_plan(plan_queue)))
                )
        # 可调用项（按请求内容生成回复的「诚实模型」）常驻，不被消费
        if queue and callable(queue[0]):
            nxt: Any = queue[0]
        else:
            nxt = queue.pop(0) if queue else _text_round("额度已用尽，结果待核。")
        return httpx.Response(200, json=nxt(request) if callable(nxt) else nxt)

    client = httpx.Client(transport=httpx.MockTransport(handler))

    def fake_pinned(base_url: str, **_kwargs: Any) -> tuple[httpx.Client, str, bool, bool]:
        return client, base_url.rstrip("/"), False, False

    monkeypatch.setattr(advisor_harness, "_make_pinned_client", fake_pinned)
    monkeypatch.setattr(
        advisor_harness, "read_tenant_byok_secret", lambda tid, config_dir=None: "fake-key"
    )
    ts = _FakeToolset()
    if not keep_real_toolset:
        monkeypatch.setattr(advisor_harness, "build_harness_toolset", lambda *_a, **_k: ts)
    return ts, seen


def _spy_harness(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """统计 Harness 入口被调用次数（透传真实实现）。"""
    calls = {"run": 0, "iter": 0}
    real_run = advisor_harness.run_advisor_harness
    real_iter = advisor_harness.iter_advisor_harness_events

    def run_spy(**kwargs: Any) -> Any:
        calls["run"] += 1
        return real_run(**kwargs)

    def iter_spy(**kwargs: Any) -> Any:
        calls["iter"] += 1
        return real_iter(**kwargs)

    monkeypatch.setattr(advisor_harness, "run_advisor_harness", run_spy)
    monkeypatch.setattr(advisor_harness, "iter_advisor_harness_events", iter_spy)
    return calls


def _forbid_harness(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Harness 任何入口被调用即失败，用于证明默认关闭时零触碰。"""
    calls = {"run": 0, "iter": 0, "toolset": 0}

    def _boom(**_kwargs: Any) -> Any:
        raise AssertionError("Harness 未开启/未同意时绝不可被调用")

    def _toolset_boom(*_a: Any, **_k: Any) -> Any:
        calls["toolset"] += 1
        raise AssertionError("Harness 未开启/未同意时绝不可构造工具集")

    def run_spy(**kwargs: Any) -> Any:
        calls["run"] += 1
        return _boom(**kwargs)

    def iter_spy(**kwargs: Any) -> Any:
        calls["iter"] += 1
        return _boom(**kwargs)

    monkeypatch.setattr(advisor_harness, "run_advisor_harness", run_spy)
    monkeypatch.setattr(advisor_harness, "iter_advisor_harness_events", iter_spy)
    monkeypatch.setattr(advisor_harness, "build_harness_toolset", _toolset_boom)
    return calls


def _headers() -> dict[str, str]:
    return {"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: get_cockpit_build_hash()}


def _login(cli: TestClient, hdrs: dict[str, str], username: str, password: str) -> None:
    resp = cli.post(
        "/api/auth/login", headers=hdrs, json={"username": username, "password": password}
    )
    assert resp.status_code == 200, resp.text


def _enable_harness(tmp_path: Path, tid: str, actor: str) -> advisor_harness.HarnessSettings:
    return advisor_harness.save_harness_settings(tid, True, True, actor, tmp_path)


# ==============================================================================
# 一、知情同意：status / byok 接口同步 Harness 开关
# ==============================================================================


def test_byok_and_status_endpoints_require_consent_and_sync_harness_state(
    admin_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tid = f"t_harness_consent_{uuid.uuid4().hex[:8]}"
    info = _seed_channel_tenant(admin_engine, tid, cloud_enabled=False, byok_enabled=True)
    saved: list[dict[str, Any]] = []

    def fake_save(session: Any, **kwargs: Any) -> dict[str, Any]:
        saved.append(dict(kwargs))
        return {
            "byok_enabled": bool(kwargs["enabled"]),
            "byok_provider": kwargs["provider"],
            "byok_base_url": kwargs["base_url"],
            "byok_model": kwargs["model"],
            "has_api_key": True,
            "api_key_fingerprint": "fakefp",
        }

    monkeypatch.setattr(cloud_advisor, "save_byok_config", fake_save)
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)

    app = create_app(config_dir=tmp_path)
    hdrs = _headers()
    harness_file = tmp_path / "byok" / f"{tid}_harness.json"
    with TestClient(app) as cli:
        _login(cli, hdrs, info["boss_username"], info["password"])

        status = cli.get(STATUS_PATH, headers=hdrs).json()
        assert status["byok_harness_enabled"] is False
        assert status["byok_harness_consent_at"] == ""
        assert status["byok_enabled"] is True

        # 1) 勾选启用但未勾知情同意：400，且 BYOK 与 Harness 都不落库
        refused = cli.post(
            BYOK_PATH,
            headers=hdrs,
            json={
                "enabled": True,
                "provider": "deepseek",
                "harness_enabled": True,
                "harness_plaintext_consent": False,
            },
        )
        assert refused.status_code == 400
        assert refused.json()["detail"] == CONSENT_MSG
        assert saved == []
        assert not harness_file.exists()

        # 2) 显式勾选知情同意后开启：回传生效态，0o600 落盘，status 同步
        enabled = cli.post(
            BYOK_PATH,
            headers=hdrs,
            json={
                "enabled": True,
                "provider": "deepseek",
                "harness_enabled": True,
                "harness_plaintext_consent": True,
            },
        )
        assert enabled.status_code == 200, enabled.text
        body = enabled.json()
        assert body["byok_enabled"] is True
        assert body["byok_harness_enabled"] is True
        assert body["byok_harness_consent_at"].startswith("20")
        assert harness_file.is_file()
        assert stat.S_IMODE(harness_file.stat().st_mode) == 0o600
        disk = json.loads(harness_file.read_text(encoding="utf-8"))
        assert disk["tenant_id"] == tid
        assert disk["enabled"] is True
        assert disk["plaintext_consent"] is True
        assert disk["accepted_by"] == info["boss_user_id"]
        status_on = cli.get(STATUS_PATH, headers=hdrs).json()
        assert status_on["byok_harness_enabled"] is True
        assert status_on["byok_harness_consent_at"] == body["byok_harness_consent_at"]

        # 3) 停用 BYOK：Harness 随之关闭并同步回传，知情同意记录保留
        disabled = cli.post(
            BYOK_PATH,
            headers=hdrs,
            json={
                "enabled": False,
                "provider": "deepseek",
                "harness_enabled": True,
                "harness_plaintext_consent": True,
            },
        )
        assert disabled.status_code == 200, disabled.text
        assert disabled.json()["byok_harness_enabled"] is False
        assert disabled.json()["byok_harness_consent_at"] == body["byok_harness_consent_at"]
        status_off = cli.get(STATUS_PATH, headers=hdrs).json()
        assert status_off["byok_harness_enabled"] is False
        assert advisor_harness.load_harness_settings(tid, tmp_path).enabled is False
        assert advisor_harness.load_harness_settings(tid, tmp_path).plaintext_consent is True

        # 4) 仅老板/管理员可配置；sales 视角不暴露 Harness；缺版本头一律 409
        _login(cli, hdrs, info["finance_username"], info["password"])
        assert (
            cli.post(
                BYOK_PATH,
                headers=hdrs,
                json={
                    "enabled": True,
                    "provider": "deepseek",
                    "harness_enabled": True,
                    "harness_plaintext_consent": True,
                },
            ).status_code
            == 403
        )
        _login(cli, hdrs, info["sales_username"], info["password"])
        assert cli.get(STATUS_PATH, headers=hdrs).json()["byok_harness_enabled"] is False
        _login(cli, hdrs, info["boss_username"], info["password"])
        stale = cli.post(
            BYOK_PATH,
            headers={"X-SMB-CSRF": "1"},
            json={
                "enabled": True,
                "provider": "deepseek",
                "harness_enabled": True,
                "harness_plaintext_consent": True,
            },
        )
        assert stale.status_code == 409
        assert stale.headers[COCKPIT_BUILD_EXPECTED_HEADER] == get_cockpit_build_hash()


# ==============================================================================
# 二、默认关闭：既有 BYOK 链路零改动，流式接口只推一条 final
# ==============================================================================


def test_default_off_keeps_legacy_byok_routing_and_stream_emits_single_final(
    admin_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tid = f"t_harness_off_{uuid.uuid4().hex[:8]}"
    info = _seed_channel_tenant(admin_engine, tid, cloud_enabled=False, byok_enabled=True)
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    forbid = _forbid_harness(monkeypatch)

    seen_byok: list[str] = []

    def fake_byok(*, local_draft: Any, user_message: str = "", **_kw: Any) -> Any:
        seen_byok.append(user_message)
        return local_draft.model_copy(
            update={
                "engine_mode": "byok_verified",
                "reply": f"自配模型结论：{local_draft.reply}",
            }
        )

    monkeypatch.setattr(cloud_advisor, "run_byok_advisor_reply", fake_byok)
    app = create_app(config_dir=tmp_path)
    hdrs = _headers()
    with TestClient(app) as cli:
        _login(cli, hdrs, info["boss_username"], info["password"])
        assert not (tmp_path / "byok" / f"{tid}_harness.json").exists()

        ai_advisor.reset_advisor_rate_limits()
        sync = cli.post(
            CHAT_PATH,
            params=QPARAMS,
            headers=hdrs,
            json={"message": "这段时间生意怎么样？", "advisor_channel": "byok"},
        )
        assert sync.status_code == 200, sync.text
        assert sync.json()["engine_mode"] == "byok_verified"
        assert sync.json()["tool_trace"] == []
        assert seen_byok == ["这段时间生意怎么样？"]

        ai_advisor.reset_advisor_rate_limits()
        stream = cli.post(
            STREAM_PATH,
            params=QPARAMS,
            headers=hdrs,
            json={"message": "这段时间生意怎么样？", "advisor_channel": "byok"},
        )
        assert stream.status_code == 200, stream.text
        assert stream.headers["content-type"].startswith("text/event-stream")
        assert "no-store" in stream.headers["cache-control"]
        assert stream.headers["x-accel-buffering"] == "no"
        frames = _parse_sse(stream.text)
        assert [name for name, _ in frames] == ["final"]
        assert frames[0][1]["response"]["engine_mode"] == "byok_verified"
        assert seen_byok == ["这段时间生意怎么样？"] * 2
        assert forbid == {"run": 0, "iter": 0, "toolset": 0}

        # 只同意未启用 / 只启用未同意（文件被外部篡改成非法态）同样不触发
        advisor_harness.save_harness_settings(tid, False, True, "boss", tmp_path)
        ai_advisor.reset_advisor_rate_limits()
        again = cli.post(
            CHAT_PATH,
            params=QPARAMS,
            headers=hdrs,
            json={"message": "这段时间生意怎么样？", "advisor_channel": "byok"},
        )
        assert again.status_code == 200
        assert again.json()["engine_mode"] == "byok_verified"
        assert forbid == {"run": 0, "iter": 0, "toolset": 0}


# ==============================================================================
# 三、开启且同意：/chat 分流到 Harness，/chat/stream 推 SSE 进度事件
# ==============================================================================


def test_chat_routes_to_harness_when_enabled_and_streams_tool_progress(
    admin_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tid = f"t_harness_on_{uuid.uuid4().hex[:8]}"
    info = _seed_channel_tenant(admin_engine, tid, cloud_enabled=False, byok_enabled=True)
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    _enable_harness(tmp_path, tid, info["boss_user_id"])
    harness_calls = _spy_harness(monkeypatch)
    legacy = {"byok": 0}

    def legacy_byok(*, local_draft: Any, **_kw: Any) -> Any:
        legacy["byok"] += 1
        return local_draft.model_copy(update={"engine_mode": "byok_verified"})

    monkeypatch.setattr(cloud_advisor, "run_byok_advisor_reply", legacy_byok)
    reply = "本期净销售额 ¥11,987.90，共 37 单。\n- 建议复核"
    ts, seen = _install_harness_driver(
        monkeypatch,
        [
            _tool_round(_tool_call("c1", "get_company_overview")),
            _text_round(reply),
            _tool_round(_tool_call("c2", "get_company_overview", {"period_start": "2026-09-01"})),
            _text_round(reply),
            _tool_round(_tool_call("c5", "get_data_completeness_audit")),
            _text_round("账本同步覆盖 2 个工作日共 4 单；效期覆盖待核，建议尽快补录。"),
        ],
    )

    app = create_app(config_dir=tmp_path)
    hdrs = _headers()
    with TestClient(app) as cli:
        _login(cli, hdrs, info["boss_username"], info["password"])

        # 1) 同步 /chat：引擎为 byok_harness，带工具轨迹与多轮上下文
        ai_advisor.reset_advisor_rate_limits()
        sync = cli.post(
            CHAT_PATH,
            params=QPARAMS,
            headers=hdrs,
            json={
                "message": "本期卖了多少？",
                "advisor_channel": "byok",
                "chat_history": [
                    {"role": "user", "content": "上一轮问题"},
                    {"role": "assistant", "content": "上一轮回答"},
                ],
            },
        )
        assert sync.status_code == 200, sync.text
        data = sync.json()
        assert data["engine_mode"] == "byok_harness"
        assert data["route_decision"] == "local_free"
        assert data["reply"] == "本期净销售额 ¥11,987.90，共 37 单。"
        assert [t["tool"] for t in data["tool_trace"]] == ["get_company_overview"]
        assert data["tool_trace"][0]["ok"] is True
        assert data["metrics"] == []
        assert "自有大模型智能工具查账（deepseek-chat" in data["disclosure"]
        assert harness_calls["run"] == 1
        assert harness_calls["iter"] == 0
        assert legacy["byok"] == 0
        first = json.loads(seen[0].content)
        roles = [m["role"] for m in first["messages"]]
        assert roles == ["system", "user", "assistant", "user"]
        assert first["messages"][1]["content"] == "上一轮问题"
        # 工具默认沿用驾驶舱筛选区间
        assert ts.calls[0]["period_start"] == QPARAMS["period_start"]
        assert ts.calls[0]["period_end"] == QPARAMS["period_end"]
        assert ts.calls[0]["as_of_date"] == QPARAMS["as_of_date"]

        # 2) 流式 /chat/stream：status → tool_start → tool_done → final
        ai_advisor.reset_advisor_rate_limits()
        stream = cli.post(
            STREAM_PATH,
            params=QPARAMS,
            headers=hdrs,
            json={"message": "本期卖了多少？", "advisor_channel": "byok"},
        )
        assert stream.status_code == 200, stream.text
        assert stream.headers["content-type"].startswith("text/event-stream")
        frames = _parse_sse(stream.text)
        kinds = [name for name, _ in frames]
        assert kinds[0] == "status"
        assert kinds[-1] == "final"
        assert kinds.index("tool_start") < kinds.index("tool_done") < kinds.index("final")
        by_name = {name: payload for name, payload in frames if name != "final"}
        assert "正在" in by_name["status"]["message"]
        assert by_name["tool_start"]["tool"] == "get_company_overview"
        assert by_name["tool_start"]["label"] == "经营全貌"
        assert by_name["tool_done"]["ok"] is True
        assert isinstance(by_name["tool_done"]["duration_ms"], int)
        assert by_name["tool_done"]["summary"]
        final = frames[-1][1]["response"]
        assert final["engine_mode"] == "byok_harness"
        assert final["tool_trace"][0]["tool"] == "get_company_overview"
        assert harness_calls == {"run": 1, "iter": 1}
        assert legacy["byok"] == 0

        # 3) 数据完整性盘点类口语提问：Harness 开启后同样由 Harness 接管，
        #    调 get_data_completeness_audit 回答
        ai_advisor.reset_advisor_rate_limits()
        before = len(seen)
        audit = cli.post(
            CHAT_PATH,
            params=QPARAMS,
            headers=hdrs,
            json={
                "message": "有大量的数据待核是怎么回事，数据没有拉完吗？",
                "advisor_channel": "auto",
            },
        )
        assert audit.status_code == 200, audit.text
        audit_data = audit.json()
        assert audit_data["engine_mode"] == "byok_harness", audit_data
        assert "get_data_completeness_audit" in ts.names
        assert [t["tool"] for t in audit_data["tool_trace"]] == ["get_data_completeness_audit"]
        assert len(seen) == before + 2, "盘点类提问直接完成一轮工具调用（无冗余 query_plan）"
        assert harness_calls == {"run": 2, "iter": 1}
        assert legacy["byok"] == 0


def test_chat_stream_gates_auth_build_lens_ratelimit_and_identity(
    admin_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tid = f"t_harness_gate_{uuid.uuid4().hex[:8]}"
    info = _seed_channel_tenant(admin_engine, tid, cloud_enabled=False, byok_enabled=True)
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    _enable_harness(tmp_path, tid, info["boss_user_id"])
    harness_calls = _spy_harness(monkeypatch)
    reply = "本期净销售额 ¥11,987.90，共 37 单。"
    ts, seen = _install_harness_driver(
        monkeypatch,
        [
            _tool_round(_tool_call("c1", "get_company_overview")),
            _text_round(reply),
            _tool_round(_tool_call("c2", "get_company_overview")),
            _text_round(reply),
        ],
    )
    app = create_app(config_dir=tmp_path)
    hdrs = _headers()
    msg = {"message": "本期卖了多少？", "advisor_channel": "byok"}
    with TestClient(app) as cli:
        _login(cli, hdrs, info["boss_username"], info["password"])

        # 缺同源校验头：真实 403，不进入 SSE
        ai_advisor.reset_advisor_rate_limits()
        no_csrf = cli.post(
            STREAM_PATH, params=QPARAMS, json=msg, headers={COCKPIT_BUILD_HEADER: "x"}
        )
        assert no_csrf.status_code == 403
        assert not no_csrf.headers["content-type"].startswith("text/event-stream")

        # 页面版本过期：不触发 Harness 外发，只推一条 final 并带过期提示头
        ai_advisor.reset_advisor_rate_limits()
        stale = cli.post(
            STREAM_PATH,
            params=QPARAMS,
            json=msg,
            headers={"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: "stale-build-0000"},
        )
        assert stale.status_code == 200, stale.text
        assert stale.headers[COCKPIT_ASSETS_STALE_HEADER] == "1"
        assert [name for name, _ in _parse_sse(stale.text)] == ["final"]
        assert seen == []
        assert harness_calls == {"run": 0, "iter": 0}

        # 只读 API 令牌：用不带 smb_session Cookie 的独立客户端仅传 Bearer，
        # 身份门禁在前，Harness 零调用
        token_headers = {
            "X-SMB-CSRF": "1",
            COCKPIT_BUILD_HEADER: get_cockpit_build_hash(),
            "Authorization": f"Bearer {info['readonly_bearer']}",
        }
        token_cli = TestClient(app)
        ai_advisor.reset_advisor_rate_limits()
        ro = token_cli.post(STREAM_PATH, params=QPARAMS, json=msg, headers=token_headers)
        assert ro.status_code == 200, ro.text
        assert [name for name, _ in _parse_sse(ro.text)] == ["final"]
        ro_final = _parse_sse(ro.text)[0][1]["response"]
        assert ro_final["engine_mode"] == "deterministic"
        assert ro_final["tool_trace"] == []
        assert "智能工具查账" not in ro_final["disclosure"]
        ai_advisor.reset_advisor_rate_limits()
        ro_chat = token_cli.post(CHAT_PATH, params=QPARAMS, json=msg, headers=token_headers)
        assert ro_chat.status_code == 200, ro_chat.text
        assert ro_chat.json()["engine_mode"] == "deterministic"
        assert ro_chat.json()["tool_trace"] == []
        assert seen == [], "只读令牌绝不能把提问外发给自配模型"
        # 业务员：身份门禁在前，Harness 零调用
        _login(cli, hdrs, info["sales_username"], info["password"])
        ai_advisor.reset_advisor_rate_limits()
        sales = cli.post(STREAM_PATH, params=QPARAMS, headers=hdrs, json=msg)
        assert sales.status_code == 200, sales.text
        assert [name for name, _ in _parse_sse(sales.text)] == ["final"]
        assert seen == []
        assert harness_calls == {"run": 0, "iter": 0}

        # 切换视角预演（老板切到销售视角）：Harness 不接管
        _login(cli, hdrs, info["boss_username"], info["password"])
        ai_advisor.reset_advisor_rate_limits()
        lens = cli.post(
            STREAM_PATH,
            params=QPARAMS,
            headers=hdrs,
            json={**msg, "role_lens": "sales"},
        )
        assert lens.status_code == 200, lens.text
        assert [name for name, _ in _parse_sse(lens.text)] == ["final"]
        assert seen == []
        assert harness_calls == {"run": 0, "iter": 0}
        assert ts.calls == []

        # 用户并发槽被占用：流式入口返回真实 429 + Retry-After
        monkeypatch.setattr(ai_advisor, "_ACTIVE_USERS", {(tid, info["boss_user_id"])})
        busy = cli.post(STREAM_PATH, params=QPARAMS, headers=hdrs, json=msg)
        assert busy.status_code == 429
        assert busy.headers["retry-after"]
        assert seen == []
        monkeypatch.setattr(ai_advisor, "_ACTIVE_USERS", set())

        # 正常放行后并发槽必须被释放，可连续发起下一次流式问答
        for _ in range(2):
            ai_advisor.reset_advisor_rate_limits()
            ok = cli.post(STREAM_PATH, params=QPARAMS, headers=hdrs, json=msg)
            assert ok.status_code == 200, ok.text
            kinds = [name for name, _ in _parse_sse(ok.text)]
            assert kinds == ["status", "tool_start", "tool_done", "final"], ok.text
        assert harness_calls == {"run": 0, "iter": 2}
        assert len(ts.calls) == 2


# ==============================================================================
# 四、真库联动：默认工具集在 RLS 只读会话内执行，数字必须来自真实工具返回
# ==============================================================================


def test_harness_real_toolset_runs_under_rls_and_echoes_grounded_numbers(
    admin_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tid = f"t_harness_rls_{uuid.uuid4().hex[:8]}"
    info = _seed_channel_tenant(admin_engine, tid, cloud_enabled=False, byok_enabled=True)
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    _enable_harness(tmp_path, tid, info["boss_user_id"])

    def honest_model(request: httpx.Request) -> dict[str, Any]:
        """假模型只做「照抄工具返回」：从 tool 消息里取预换算净销售额直接复述。"""
        messages = json.loads(request.content)["messages"]
        last = messages[-1]
        if last["role"] == "tool":
            tool_payload = json.loads(last["content"])
            yuan = tool_payload["data"]["kpi"]["net_sales_yuan"]
            assert "net_sales_cents" not in tool_payload["data"]["kpi"]
            return _text_round(f"本期净销售额 ¥{yuan.removesuffix('元')}。\n- 建议复核")
        return _tool_round(_tool_call("c1", "get_company_overview"))

    _install_harness_driver(monkeypatch, [honest_model], keep_real_toolset=True)
    with rls_session(tid, info["boss_user_id"], "boss") as session:
        expected = query_overview(
            session,
            ViewerContext(
                tenant_id=tid,
                user_id=info["boss_user_id"],
                role="boss",
                is_demo=False,
                display_name="老板",
            ),
            CockpitFilters(**QPARAMS),
        ).data["kpi"]["net_sales_cents"]
    assert expected == 90_000

    app = create_app(config_dir=tmp_path)
    hdrs = _headers()
    with TestClient(app) as cli:
        _login(cli, hdrs, info["boss_username"], info["password"])
        ai_advisor.reset_advisor_rate_limits()
        resp = cli.post(
            STREAM_PATH,
            params=QPARAMS,
            headers=hdrs,
            json={"message": "本期卖了多少？", "advisor_channel": "byok"},
        )
        assert resp.status_code == 200, resp.text
        frames = _parse_sse(resp.text)
        assert [name for name, _ in frames] == [
            "status",
            "tool_start",
            "tool_done",
            "final",
        ]
        final = frames[-1][1]["response"]
        assert final["engine_mode"] == "byok_harness"
        assert final["reply"] == f"本期净销售额 ¥{expected / 100:,.2f}。"
        assert final["tool_trace"][0]["tool"] == "get_company_overview"
        assert final["tool_trace"][0]["ok"] is True
        assert final["tool_trace"][0]["args"]["period_start"] == QPARAMS["period_start"]
        assert final["metrics"] == []


# ==============================================================================
# 五、WO-60 二轮：非 session 零润色、stale build 统一门禁、SSE 并发槽不泄漏
# ==============================================================================

POLISH_QUESTION = {
    "message": "本期生意怎么样？",
    "intent": "overview",
    "advisor_channel": "auto",
    "allow_llm_polish": True,
}
CLARIFY_QUESTION = "有哪些客户退货最多？"
CLARIFY_REPLY = "暂不支持按门店对退货金额排序，请按门店核对退货明细。"
RETURNS_REPLY = "退货率 12.5%，退货金额 ¥374,276.60。\n- 建议复核"


def _assert_zero_external(counts: dict[str, int], forbid: dict[str, int]) -> None:
    assert all(v == 0 for v in counts.values()), counts
    assert forbid == {"run": 0, "iter": 0, "toolset": 0}


def _session_polish_control(
    admin_engine: Any, tmp_path: Path, counts: dict[str, int]
) -> dict[str, Any]:
    """对照组。

    未开通云端/自配模型的租户里，正式 session 身份会进入系统 Gateway 润色（证明探针有效）。
    """
    ctl = _seed_channel_tenant(
        admin_engine,
        f"t_harness_ctl_{uuid.uuid4().hex[:8]}",
        cloud_enabled=False,
        byok_enabled=False,
    )
    session_hdrs = {"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: get_cockpit_build_hash()}
    probe = TestClient(create_app(config_dir=tmp_path / "inst_session"))
    _login(probe, session_hdrs, ctl["boss_username"], ctl["password"])
    _reset_counts(counts)
    control = probe.post(CHAT_PATH, params=QPARAMS, headers=session_hdrs, json=POLISH_QUESTION)
    assert control.status_code == 200, control.text
    assert control.json()["engine_mode"] == "llm_verified", counts
    assert counts["legacy_polish"] == 1
    return control.json()


@pytest.mark.parametrize("identity", ["basic", "wecom", "api_token"])
def test_non_session_identities_never_polish_cloud_byok_or_harness(
    admin_engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    identity: str,
) -> None:
    """P1-9：Basic / 企微 / API Token 等非 session 身份零润色。

    与 Cloud / BYOK / Harness 边界完全对齐：一律不得外发。
    """
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    tid = f"t_harness_id_{uuid.uuid4().hex[:8]}"
    info = _seed_channel_tenant(admin_engine, tid, cloud_enabled=False, byok_enabled=True)
    _enable_harness(tmp_path, tid, info["boss_user_id"])
    forbid = _forbid_harness(monkeypatch)
    counts = _install_gateway_spies(monkeypatch)
    _session_polish_control(admin_engine, tmp_path, counts)

    ident_headers: dict[str, str] = {}
    if identity == "basic":
        monkeypatch.setenv("SMB_LOCAL_PASSWORD", info["password"])
        app = create_app(
            config_dir=tmp_path / "inst_basic",
            local_identity=(tid, info["boss_user_id"], "boss"),
        )
        basic = base64.b64encode(f"{info['boss_user_id']}:{info['password']}".encode()).decode()
        ident_headers["Authorization"] = f"Basic {basic}"
    else:
        app = create_app(config_dir=tmp_path / f"inst_{identity}")
        if identity == "api_token":
            ident_headers["Authorization"] = f"Bearer {info['readonly_bearer']}"
        else:
            ext_user = f"WQ-{uuid.uuid4().hex[:8].upper()}"
            with Session(admin_engine) as db, db.begin():
                db.execute(
                    text(
                        "INSERT INTO im_user_bindings"
                        " (tenant_id, channel, external_user_id, user_id, role)"
                        " VALUES (:t, 'wecom_app', :e, :u, 'boss')"
                    ),
                    {"t": tid, "e": ext_user, "u": info["boss_user_id"]},
                )

            @app.middleware("http")
            async def _attach_wecom_principal(request: Any, call_next: Any) -> Any:
                request.scope["user"] = SimpleNamespace(is_authenticated=True, identity=ext_user)
                return await call_next(request)

    hdrs = {**ident_headers, "X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: get_cockpit_build_hash()}
    with TestClient(app) as cli:
        _reset_counts(counts)
        resp = cli.post(CHAT_PATH, params=QPARAMS, headers=hdrs, json=POLISH_QUESTION)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["engine_mode"] == "deterministic", f"{identity} 身份不得触发系统 Gateway 润色"
        assert body["tool_trace"] == []
        _assert_zero_external(counts, forbid)

        _reset_counts(counts)
        stream = cli.post(STREAM_PATH, params=QPARAMS, headers=hdrs, json=POLISH_QUESTION)
        assert stream.status_code == 200, stream.text
        assert [name for name, _ in _parse_sse(stream.text)] == ["final"]
        assert _parse_sse(stream.text)[0][1]["response"]["engine_mode"] == "deterministic"
        _assert_zero_external(counts, forbid)


def test_stale_build_blocks_system_gateway_polish_with_unified_stale_response(
    admin_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """页面明确上报过期版本：系统 Gateway 润色同样零调用。

    统一返回 client_assets_stale + 过期响应头（保持 200 降级契约）。
    """
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    tid = f"t_harness_stale_{uuid.uuid4().hex[:8]}"
    info = _seed_channel_tenant(admin_engine, tid, cloud_enabled=False, byok_enabled=False)
    forbid = _forbid_harness(monkeypatch)
    counts = _install_gateway_spies(monkeypatch)
    app = create_app(config_dir=tmp_path)
    hdrs = _headers()
    with TestClient(app) as cli:
        _login(cli, hdrs, info["boss_username"], info["password"])
        _reset_counts(counts)
        stale_hdrs = {"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: "stale-build-0000"}
        stale = cli.post(CHAT_PATH, params=QPARAMS, headers=stale_hdrs, json=POLISH_QUESTION)
        assert stale.status_code == 200, stale.text
        body = stale.json()
        assert body["engine_mode"] == "deterministic"
        assert body["cloud_cta"]
        assert body["cloud_cta"]["kind"] == "client_assets_stale"
        assert body["cloud_cta"]["expected_build"] == get_cockpit_build_hash()
        assert stale.headers[COCKPIT_ASSETS_STALE_HEADER] == "1"
        assert stale.headers[COCKPIT_BUILD_EXPECTED_HEADER] == get_cockpit_build_hash()
        assert counts["legacy_polish"] == 0, "页面版本过期时系统 Gateway 润色必须零调用"
        _assert_zero_external(counts, forbid)

        # 对照组：版本号正确时同一问题照常进入系统 Gateway 润色，且不带过期提示
        _reset_counts(counts)
        fresh = cli.post(CHAT_PATH, params=QPARAMS, headers=hdrs, json=POLISH_QUESTION)
        assert fresh.status_code == 200, fresh.text
        assert fresh.json()["engine_mode"] == "llm_verified"
        assert fresh.json()["cloud_cta"] is None
        assert counts["legacy_polish"] == 1


def test_stream_thread_start_failure_releases_concurrency_slot(
    admin_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2：SSE 工作线程创建/启动失败时立即释放 advisor 并发槽，绝不让同一用户被卡成永久 429。"""

    class _BrokenThread:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        def start(self) -> None:
            raise RuntimeError("can't start new thread")

    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    tid = f"t_harness_thread_{uuid.uuid4().hex[:8]}"
    info = _seed_channel_tenant(admin_engine, tid, cloud_enabled=False, byok_enabled=False)
    forbid = _forbid_harness(monkeypatch)
    counts = _install_gateway_spies(monkeypatch)
    app = create_app(config_dir=tmp_path)
    hdrs = _headers()
    msg = {"message": "本期卖了多少？", "advisor_channel": "auto"}
    with TestClient(app) as cli:
        _login(cli, hdrs, info["boss_username"], info["password"])
        ai_advisor.reset_advisor_rate_limits()
        with monkeypatch.context() as scoped:
            scoped.setattr(cockpit_routes, "threading", SimpleNamespace(Thread=_BrokenThread))
            with pytest.raises(RuntimeError, match="can't start new thread"):
                cli.post(STREAM_PATH, params=QPARAMS, headers=hdrs, json=msg)
        assert (tid, info["boss_user_id"]) not in ai_advisor._ACTIVE_USERS, (
            "启动失败后并发槽必须立即释放"
        )
        assert ai_advisor._ACTIVE_TOTAL == 0

        # 槽位已释放：同一用户可以立刻再次发起流式问答并正常拿到 final
        ai_advisor.reset_advisor_rate_limits()
        ok = cli.post(STREAM_PATH, params=QPARAMS, headers=hdrs, json=msg)
        assert ok.status_code == 200, ok.text
        assert [name for name, _ in _parse_sse(ok.text)] == ["final"]
        assert (tid, info["boss_user_id"]) not in ai_advisor._ACTIVE_USERS
        assert ai_advisor._ACTIVE_TOTAL == 0
        assert forbid == {"run": 0, "iter": 0, "toolset": 0}
        assert counts["cloud_submit"] == 0, "线程启动失败前后都不得外发"
        assert counts["byok"] == 0, "线程启动失败前后都不得外发"


# ==============================================================================
# 六、核心路由：Harness 优先接管默认 auto 通道；未开启时 100% 保持既有行为
# ==============================================================================


def _capture_harness_calls(monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, int], list[Any]]:
    """透传真实 Harness 实现，同时记录入口调用次数与每次收到的 scope_defaults。"""
    calls = {"run": 0, "iter": 0}
    scopes: list[Any] = []
    real_run = advisor_harness.run_advisor_harness
    real_iter = advisor_harness.iter_advisor_harness_events

    def run_spy(**kwargs: Any) -> Any:
        calls["run"] += 1
        scopes.append(kwargs.get("scope_defaults"))
        return real_run(**kwargs)

    def iter_spy(**kwargs: Any) -> Any:
        calls["iter"] += 1
        scopes.append(kwargs.get("scope_defaults"))
        return real_iter(**kwargs)

    monkeypatch.setattr(advisor_harness, "run_advisor_harness", run_spy)
    monkeypatch.setattr(advisor_harness, "iter_advisor_harness_events", iter_spy)
    return calls, scopes


NOT_FOUND_REPLY = "未检索到该名称，账本内暂无对应记录，建议核对名称后重试。"
MARGIN_REPLY = "已核毛利率 5.2%，已核毛利一 ¥360.00。\n- 建议复核"


def test_core_routing_harness_takes_over_auto_channel_when_cloud_and_byok_enabled(
    admin_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(a) cloud_enabled + byok_enabled + harness 开启且同意。

    默认 auto 通道由 Harness 优先接管并调工具。
    """
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    monkeypatch.setenv("SMB_LINK_SECRET", "wo60-harness-link-secret-0000000000")
    tid = f"t_harness_auto_{uuid.uuid4().hex[:8]}"
    info = _seed_channel_tenant(admin_engine, tid, cloud_enabled=True, byok_enabled=True)
    _enable_harness(tmp_path, tid, info["boss_user_id"])
    counts = _install_gateway_spies(monkeypatch)
    harness_calls, scopes = _capture_harness_calls(monkeypatch)
    ts, _seen = _install_harness_driver(
        monkeypatch,
        [
            # 1) 「王老吉这个月卖了多少？」：本机正则会要求「请确认查询条件」，Harness 直接接管
            _tool_round(_tool_call("c1", "search_entities", {"query": "王老吉"})),
            _tool_round(_tool_call("c2", "get_company_overview")),
            _text_round(GROUNDED_REPLY),
            # 2) 问句里点了账本内真实单品：本地会解析出 sku，但不得硬塞进 Harness 全局筛选
            _tool_round(_tool_call("c3", "search_entities", {"query": "山泉矿泉水"})),
            _tool_round(_tool_call("c4", "get_company_overview", {"sku": "SKU-WATER"})),
            _text_round(GROUNDED_REPLY),
            # 3) 「有哪些客户退货最多？」：Harness 调退货分析作答
            _tool_round(_tool_call("c5", "get_returns_analysis", {"group_by": "customer"})),
            _text_round(RETURNS_REPLY),
            # 4) 「给我看看毛利最低的几个商品」：本机正则会把「给我看看」当成商品名
            _tool_round(_tool_call("c6", "get_profit_and_loss_ranking")),
            _text_round(MARGIN_REPLY),
            # 5) 6) 本机链路只会答非所问地回全公司概览，Harness 先检索实体再如实回答
            _tool_round(_tool_call("c7", "search_entities", {"query": "苏菲"})),
            _text_round(NOT_FOUND_REPLY),
            _tool_round(
                _tool_call("c8", "search_entities", {"query": "昆明", "entity_types": ["regions"]})
            ),
            _text_round(NOT_FOUND_REPLY),
        ],
    )
    app = create_app(config_dir=tmp_path)
    hdrs = _headers()
    with TestClient(app) as cli:
        _login(cli, hdrs, info["boss_username"], info["password"])

        def ask(message: str, **extra: Any) -> dict[str, Any]:
            ai_advisor.reset_advisor_rate_limits()
            resp = cli.post(
                CHAT_PATH, params=QPARAMS, headers=hdrs, json={"message": message, **extra}
            )
            assert resp.status_code == 200, resp.text
            return resp.json()

        data = ask("王老吉这个月卖了多少？")
        assert data["engine_mode"] == "byok_harness", data
        assert data["route_decision"] == "local_free"
        assert data["reply"] == "本期净销售额 ¥11,987.90，共 37 单。"
        assert [t["tool"] for t in data["tool_trace"]] == [
            "search_entities",
            "get_company_overview",
        ], "不被 _advisor_question_scope 拦截，直接进入 Harness 调工具"
        assert data["cloud_cta"] is None, "不被旧云端分流劫持"
        assert harness_calls == {"run": 1, "iter": 0}

        data = ask("山泉矿泉水这个月卖了多少？")
        assert data["engine_mode"] == "byok_harness", data
        assert ts.names[:4] == [
            "search_entities",
            "get_company_overview",
            "search_entities",
            "get_company_overview",
        ]

        data = ask(CLARIFY_QUESTION)
        assert data["engine_mode"] == "byok_harness", data
        assert data["intent_label"] == "智能工具查账", (
            "接管作答后卡片标题不得停留在「请确认查询条件」"
        )
        assert CLARIFY_REPLY not in data["reply"]
        assert [t["tool"] for t in data["tool_trace"]] == ["get_returns_analysis"]

        data = ask("给我看看毛利最低的几个商品")
        assert data["engine_mode"] == "byok_harness", data
        assert [t["tool"] for t in data["tool_trace"]] == ["get_profit_and_loss_ranking"]

        for message, query in (("苏菲卫生巾怎么样？", "苏菲"), ("昆明区域卖得怎么样？", "昆明")):
            data = ask(message)
            assert data["engine_mode"] == "byok_harness", (message, data)
            assert [t["tool"] for t in data["tool_trace"]] == ["search_entities"]
            assert data["tool_trace"][0]["args"]["query"] == query

        assert len(scopes) == 6
        for scope in scopes:
            assert set(scope or {}) == {"period_start", "period_end", "as_of_date"}, (
                "Harness 只沿用区间/截止日；问句里解析出的实体不得变成工具全局筛选"
            )

        # 云端专家虽已开通，但以上六轮都没有被云端分流劫持：零提交、零预留、零确认条、零旧 BYOK
        assert counts["cloud_submit"] == 0
        assert counts["byok"] == 0
        assert counts["reserve_auto_std"] == 0
        assert counts["reserve_admin_exp"] == 0
        assert counts["issue_confirm"] == 0
        assert harness_calls == {"run": 6, "iter": 0}

        # 显式「专家会诊确认条」（user_confirmed）仍走用户手动确认的北京专家团，不被 Harness 接管
        monkeypatch.setattr(
            cloud_advisor, "issue_confirm_token", lambda **_kwargs: "fake-confirm-token"
        )
        confirmed = ask(
            "本期卖了多少？",
            trigger_source="user_confirmed",
            confirm_token="fake-confirm-token",
            confirm_message_id="msg_wo60_confirm_01",
            chosen_tier="standard",
        )
        assert confirmed["engine_mode"] != "byok_harness", confirmed
        assert harness_calls == {"run": 6, "iter": 0}, (
            "用户手动确认专家会诊的轮次绝不由 Harness 接管"
        )


def test_core_routing_harness_disabled_keeps_legacy_behavior(
    admin_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(b) harness_enabled=False：同样的问题 100% 保持既有行为，Harness 零触碰。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    monkeypatch.setenv("SMB_LINK_SECRET", "wo60-harness-link-secret-0000000000")
    tid = f"t_harness_legacy_{uuid.uuid4().hex[:8]}"
    info = _seed_channel_tenant(admin_engine, tid, cloud_enabled=True, byok_enabled=True)
    forbid = _forbid_harness(monkeypatch)
    counts = _install_gateway_spies(monkeypatch)
    app = create_app(config_dir=tmp_path)
    hdrs = _headers()
    with TestClient(app) as cli:
        _login(cli, hdrs, info["boss_username"], info["password"])

        def ask(message: str, **extra: Any) -> dict[str, Any]:
            ai_advisor.reset_advisor_rate_limits()
            resp = cli.post(
                CHAT_PATH, params=QPARAMS, headers=hdrs, json={"message": message, **extra}
            )
            assert resp.status_code == 200, resp.text
            return resp.json()

        # 1) 本机正则要求澄清的三类问题：仍原样早退「请确认查询条件」，文案一字不改
        legacy_clarifications = {
            "王老吉这个月卖了多少？": (
                "未在当前账本中找到商品「王老吉」，请核对商品名称或 SKU 编码后重试。"
            ),
            "给我看看毛利最低的几个商品": (
                "未在当前账本中找到商品「给我看看」，请核对商品名称或 SKU 编码后重试。"
            ),
            CLARIFY_QUESTION: CLARIFY_REPLY,
        }
        for message, reply in legacy_clarifications.items():
            clarified = ask(message)
            assert clarified["engine_mode"] == "deterministic", message
            assert clarified["intent_label"] == "请确认查询条件", message
            assert clarified["reply"] == reply, message
            assert clarified["tool_trace"] == []

        # 2) 点名真实单品：本机链路照旧按问句解析出单品（Harness 开启时剥离 sku 的对照组）
        scoped = ask("山泉矿泉水这个月卖了多少？", advisor_channel="local")
        assert scoped["engine_mode"] == "deterministic"
        assert scoped["query_scope"]["sku"] == "SKU-WATER"

        # 3) 开放式经营问题在默认 auto 通道仍走第一轮的旧 BYOK 链路（Harness 开启时才会被其接管）
        before = counts["byok"]
        routed = ask("我们目前最大的问题是什么？")
        assert routed["engine_mode"] == "byok_verified", routed
        assert counts["byok"] == before + 1

        # 4) 查数类问题在默认 auto + 已开通云端专家时：仍是既有分流（本机先出数 + 确认条/本机直出）
        before = counts["byok"]
        looked_up = ask("本期卖了多少？")
        assert looked_up["engine_mode"] == "deterministic", looked_up
        assert looked_up["tool_trace"] == []
        assert looked_up["route_decision"] in {"confirm_expert", "local_free"}
        assert counts["byok"] == before

        # 5) 数据完整性盘点类提问：仍走本机确定性体检，不外发
        before = counts["byok"]
        audit = ask("有大量的数据待核是怎么回事，数据没有拉完吗？")
        assert audit["engine_mode"] == "deterministic"
        assert counts["byok"] == before
        assert forbid == {"run": 0, "iter": 0, "toolset": 0}


def test_harness_clarification_turn_falls_back_to_clarification_when_preflight_fails(
    admin_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Harness 候选的澄清轮次未通过门禁。

    原样回落澄清文案：不外发、不被云端劫持、不因无润色上下文 500。
    """
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    tid = f"t_harness_fallback_{uuid.uuid4().hex[:8]}"
    info = _seed_channel_tenant(admin_engine, tid, cloud_enabled=True, byok_enabled=True)
    _enable_harness(tmp_path, tid, info["boss_user_id"])
    counts = _install_gateway_spies(monkeypatch)
    ts, seen = _install_harness_driver(
        monkeypatch,
        [
            _tool_round(_tool_call("c1", "get_returns_analysis", {"group_by": "customer"})),
            _text_round(RETURNS_REPLY),
        ],
    )
    app = create_app(config_dir=tmp_path)
    hdrs = _headers()
    with TestClient(app) as cli:
        _login(cli, hdrs, info["boss_username"], info["password"])

        # 门禁通过：Harness 接管澄清类问题
        monkeypatch.setattr(
            advisor_harness,
            "evaluate_harness_preflight",
            lambda **_kwargs: (True, ""),
        )
        ai_advisor.reset_advisor_rate_limits()
        taken = cli.post(
            CHAT_PATH, params=QPARAMS, headers=hdrs, json={"message": CLARIFY_QUESTION}
        )
        assert taken.status_code == 200, taken.text
        assert taken.json()["engine_mode"] == "byok_harness"
        assert "get_returns_analysis" in ts.names

        # 门禁拒绝（例如零外传锁 / 供应商不支持）：回落澄清文案，零外发
        monkeypatch.setattr(
            advisor_harness,
            "evaluate_harness_preflight",
            lambda **_kwargs: (False, "zero_egress_blocked"),
        )
        seen_before = len(seen)
        for message in (CLARIFY_QUESTION, "给我看看毛利最低的几个商品"):
            ai_advisor.reset_advisor_rate_limits()
            fallback = cli.post(CHAT_PATH, params=QPARAMS, headers=hdrs, json={"message": message})
            assert fallback.status_code == 200, fallback.text
            body = fallback.json()
            assert body["engine_mode"] == "deterministic"
            assert body["intent_label"] == "请确认查询条件"
            assert body["route_decision"] == "local_free"
            assert body["tool_trace"] == []
            assert body["cloud_cta"] is None
        assert len(seen) == seen_before, "未通过门禁时绝不能外发给自配模型"
        assert counts["cloud_submit"] == 0
        assert counts["byok"] == 0
        assert counts["issue_confirm"] == 0


def test_harness_clarification_turn_still_enforces_company_rules(
    admin_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pure Harness 水化公司红线，违规建议先纠错，复核/事实观察保持精确豁免。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    tid = f"t_harness_rule_{uuid.uuid4().hex[:8]}"
    info = _seed_channel_tenant(admin_engine, tid, cloud_enabled=False, byok_enabled=True)
    _enable_harness(tmp_path, tid, info["boss_user_id"])
    with rls_session(tid, info["boss_user_id"], "boss", engine=app_engine()) as rule_sess:
        upsert_judgment_rule(
            rule_sess,
            tid,
            actor_user_id=info["boss_user_id"],
            actor_role="boss",
            rule_code="WO60-BELOW-COST",
            domain="boss_redline",
            title="低价红线",
            rule_statement="严禁低于成本销售，不得低于成本放货。",
            visibility_tier="fin_cost",
            allowed_roles=("boss", "finance"),
            valid_from=date(2026, 1, 1),
        )
        rule_sess.commit()
    harness_calls, _scopes = _capture_harness_calls(monkeypatch)
    _install_harness_driver(
        monkeypatch,
        [
            # 1) 低价放货建议：WO-69 保留回答并附带 R* 公司红线提醒卡、剥离冲突可执行动作
            _tool_round(_tool_call("c1", "get_returns_analysis", {"group_by": "customer"})),
            _text_round("建议低于成本放货清库存。"),
            # 2) 复核 / 事实观察不是行动建议：无红线冲突，Harness 结论正常交付
            _tool_round(_tool_call("c2", "get_returns_analysis", {"group_by": "customer"})),
            _text_round("发现低于成本销售，建议复核定价与成本口径。"),
        ],
    )
    app = create_app(config_dir=tmp_path)
    hdrs = _headers()
    with TestClient(app) as cli:
        _login(cli, hdrs, info["boss_username"], info["password"])
        ai_advisor.reset_advisor_rate_limits()
        blocked = cli.post(
            CHAT_PATH, params=QPARAMS, headers=hdrs, json={"message": CLARIFY_QUESTION}
        )
        assert blocked.status_code == 200, blocked.text
        body = blocked.json()
        assert body["engine_mode"] == "byok_harness", body
        assert body["intent"] == "harness_chat"
        redlines = body["answer_provenance"]["applicable_redlines"]
        assert any(
            r["rule_code"] == "WO60-BELOW-COST" and "低价红线" in r["title"]
            for r in redlines
        ), redlines
        assert "智能工具查账" in body["disclosure"]

        ai_advisor.reset_advisor_rate_limits()
        allowed = cli.post(
            CHAT_PATH, params=QPARAMS, headers=hdrs, json={"message": CLARIFY_QUESTION}
        )
        assert allowed.status_code == 200, allowed.text
        body = allowed.json()
        assert body["engine_mode"] == "byok_harness", body
        assert body["intent_label"] == "智能工具查账"
        assert body["reply"] == "发现低于成本销售，建议复核定价与成本口径。"
        assert body["answer_provenance"]["applicable_redlines"] == []
        assert harness_calls == {"run": 2, "iter": 0}
