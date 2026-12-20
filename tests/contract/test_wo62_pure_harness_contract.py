"""WO-62 Pure Harness 入口、旧链路物理旁路与同模式 SSE 契约。"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from shangmao.api import ai_advisor, cockpit_routes
from shangmao.api.app import create_app
from shangmao.api.cockpit_assets import (
    COCKPIT_ASSETS_STALE_HEADER,
    COCKPIT_BUILD_EXPECTED_HEADER,
    COCKPIT_BUILD_HEADER,
    get_cockpit_build_hash,
)
from tests.contract.test_wo60_advisor_harness_contract import (
    CHAT_PATH,
    QPARAMS,
    STREAM_PATH,
    _enable_harness,
    _headers,
    _install_harness_driver,
    _login,
    _parse_sse,
    _text_round,
    _tool_call,
    _tool_round,
)
from tests.contract.test_zk1_channel import _seed_channel_tenant

pytestmark = pytest.mark.contract


def _pure_app(
    admin_engine: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    replies: list[Any],
) -> tuple[TestClient, dict[str, str], dict[str, Any], Any, list[Any]]:
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    tid = f"t_wo62_{uuid.uuid4().hex[:8]}"
    info = _seed_channel_tenant(admin_engine, tid, cloud_enabled=False, byok_enabled=True)
    _enable_harness(tmp_path, tid, info["boss_user_id"])
    ts, seen = _install_harness_driver(monkeypatch, replies)
    app = create_app(config_dir=tmp_path)
    hdrs = _headers()
    return TestClient(app), hdrs, info, ts, seen


def _poison_legacy_scope_and_draft(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Pure Harness 不得调用旧意图路由、范围澄清或老卡 SQL")

    monkeypatch.setattr(cockpit_routes, "build_advisor_draft", _boom)
    monkeypatch.setattr(cockpit_routes, "_advisor_question_scope", _boom)
    monkeypatch.setattr(
        cockpit_routes._advisor_router, "preprocess_advisor_turn", _boom
    )


def test_pure_turn_never_calls_legacy_scope_or_draft(
    admin_engine: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    replies = [
        _tool_round(_tool_call("c1", "get_company_overview")),
        _text_round("本期净销售额 ¥11,987.90，共 37 单。"),
    ]
    cli, hdrs, info, ts, _seen = _pure_app(admin_engine, tmp_path, monkeypatch, replies)
    _poison_legacy_scope_and_draft(monkeypatch)
    with cli:
        _login(cli, hdrs, info["boss_username"], info["password"])
        response = cli.post(
            CHAT_PATH,
            params=QPARAMS,
            headers=hdrs,
            json={"message": "本期卖了多少？", "advisor_channel": "byok"},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["engine_mode"] == "byok_harness"
        assert body["intent"] == "harness_chat"
        assert body["query_scope"] is None
        assert body["metrics"] == []
        assert ts.names == ["get_company_overview"]


def test_freeform_paid_polish_and_store_return_followup_stay_pure(
    admin_engine: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    replies = [
        _tool_round(_tool_call("c1", "get_profit_and_loss_ranking")),
        _text_round("本期已核毛利一 ¥360.00，毛利率 5.2%。"),
        _tool_round(_tool_call("c2", "get_returns_analysis", {"group_by": "customer"})),
        _text_round("退货金额 ¥374,276.60，退货率 12.5%，共 7 张退货单。"),
    ]
    cli, hdrs, info, ts, _seen = _pure_app(admin_engine, tmp_path, monkeypatch, replies)
    _poison_legacy_scope_and_draft(monkeypatch)
    with cli:
        _login(cli, hdrs, info["boss_username"], info["password"])
        questions = (
            "今年促销不要乱花费用，只要名单别给建议，把倒挂亏钱品列出来",
            "按门店对退货金额排序看看",
        )
        for question in questions:
            ai_advisor.reset_advisor_rate_limits()
            response = cli.post(
                CHAT_PATH,
                params=QPARAMS,
                headers=hdrs,
                json={"message": question, "advisor_channel": "auto"},
            )
            assert response.status_code == 200, response.text
            assert response.json()["engine_mode"] == "byok_harness", response.json()
        assert ts.names == ["get_profit_and_loss_ranking", "get_returns_analysis"]


def test_pure_stale_build_returns_same_mode_without_external_call(
    admin_engine: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli, hdrs, info, _ts, seen = _pure_app(admin_engine, tmp_path, monkeypatch, [])
    _poison_legacy_scope_and_draft(monkeypatch)
    stale_hdrs = {**hdrs, COCKPIT_BUILD_HEADER: "stale-wo62"}
    with cli:
        _login(cli, hdrs, info["boss_username"], info["password"])
        response = cli.post(
            CHAT_PATH,
            params=QPARAMS,
            headers=stale_hdrs,
            json={"message": "本期卖了多少？", "advisor_channel": "byok"},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["engine_mode"] == "byok_harness"
        assert body["intent"] == "harness_chat"
        assert "刷新" in body["reply"]
        assert response.headers[COCKPIT_ASSETS_STALE_HEADER] == "1"
        assert response.headers[COCKPIT_BUILD_EXPECTED_HEADER] == get_cockpit_build_hash()
        assert seen == []

        ai_advisor.reset_advisor_rate_limits()
        stream = cli.post(
            STREAM_PATH,
            params=QPARAMS,
            headers=stale_hdrs,
            json={"message": "本期卖了多少？", "advisor_channel": "byok"},
        )
        assert stream.status_code == 200, stream.text
        frames = _parse_sse(stream.text)
        assert [name for name, _data in frames] == ["final"]
        assert frames[0][1]["response"]["engine_mode"] == "byok_harness"
        assert seen == []
