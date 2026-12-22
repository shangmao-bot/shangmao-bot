"""WO-61 契约测试：寒暄直入 DeepSeek Harness、零旧卡污染与新经销专家会员 MCP 订阅接口。"""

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

from shangmao.api import advisor_harness, ai_advisor
from shangmao.api.app import create_app
from shangmao.api.cockpit_assets import COCKPIT_BUILD_HEADER, get_cockpit_build_hash
from shangmao.updater import trust as updater_trust
from tests.contract.test_wo60_advisor_harness_contract import (
    CHAT_PATH,
    QPARAMS,
    STATUS_PATH,
    STREAM_PATH,
    _enable_harness,
    _install_harness_driver,
    _login,
    _parse_sse,
    _text_round,
    _tool_call,
    _tool_round,
)
from tests.contract.test_zk1_channel import _seed_channel_tenant

pytestmark = pytest.mark.contract


def _headers() -> dict[str, str]:
    return {"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: get_cockpit_build_hash()}


def _signed_sub_code(
    priv: Ed25519PrivateKey, key_id: str, expires_at: str, tenant_id: str
) -> str:
    payload = json.dumps(
        {
            "plan_label": "新经销快消专家智囊年度订阅会员",
            "subscription_id": "sub_contract_wo61",
            "product_scope": "expert_membership_mcp",
            "not_before": "2026-01-01T00:00:00+08:00",
            "expires_at": expires_at,
            "tenant_id": tenant_id,
            "instance_id": "inst_zk1_01",
            "ticket_type": "legacy_migration",
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    sig = priv.sign(payload)
    p_b64 = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    s_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
    return f"zkm1.{key_id}.{p_b64}.{s_b64}"


def test_greeting_routes_to_pure_harness_and_membership_mcp_endpoints(
    admin_engine: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    monkeypatch.setenv("SMB_LINK_SECRET", "wo61-contract-link-secret-0000000000")

    priv = Ed25519PrivateKey.generate()
    pub_b64 = base64.b64encode(
        priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    ).decode("ascii")
    monkeypatch.setitem(
        updater_trust.OFFICIAL_TRUSTED_PUBKEYS,
        updater_trust.OFFICIAL_MEMBERSHIP_KEY_ID,
        pub_b64,
    )

    tid = f"t_wo61_{uuid.uuid4().hex[:8]}"
    info = _seed_channel_tenant(admin_engine, tid, cloud_enabled=False, byok_enabled=True)
    _enable_harness(tmp_path, tid, info["boss_user_id"])

    _ts, seen_requests = _install_harness_driver(
        monkeypatch,
        [
            # 第 1 轮：「你好」不再落入旧版「使用指南与 ERP 接入」老卡，直接进入 DeepSeek Harness
            _text_round("你好！我是你的快消经营参谋，请问今天想看哪块生意？"),
            # 第 2 轮：流式 SSE 打招呼「在吗」同样进入 DeepSeek Harness
            _text_round("在的，随时可以查销售、退货、毛利或做渠道诊断。"),
            # 第 3 轮：激活专家会员后，自动挂载并调用 expert_mcp_channel_diagnosis
            _tool_round(_tool_call("c1", "get_returns_analysis", {"group_by": "customer"})),
            _tool_round(
                _tool_call(
                    "c2",
                    "expert_mcp_channel_diagnosis",
                    {
                        "issue_scenario": "high_return_rate",
                        "category_type": "beverage",
                        "return_rate_pct": 12.5,
                    },
                )
            ),
            _text_round(
                "当前退货率 12.5%，高于快消健康水位 3.0%~6.0%。\n"
                "- 建议立即核查头部退货客户属于压货冲退还是临期换货。"
            ),
        ],
        keep_real_toolset=True,
    )

    app = create_app(config_dir=tmp_path)
    hdrs = _headers()
    with TestClient(app) as cli:
        # 1) 非管理员（finance）无权激活专家订阅会员
        _login(cli, hdrs, info["finance_username"], info["password"])
        ticket = _signed_sub_code(
            priv,
            updater_trust.OFFICIAL_MEMBERSHIP_KEY_ID,
            "2028-12-31T23:59:59+08:00",
            tid,
        )
        fin_act = cli.post(
            "/api/workbench/advisor/membership/activate",
            headers=hdrs,
            json={"subscription_code": ticket, "consent_accepted": True},
        )
        assert fin_act.status_code == 403

        # 2) 老板登录：先测寒暄直入 Harness，再显式激活专家会员订阅码
        _login(cli, hdrs, info["boss_username"], info["password"])

        # 测试「你好」直接进入 DeepSeek Harness，绝不返回旧版使用指南老卡
        ai_advisor.reset_advisor_rate_limits()
        r_greet = cli.post(CHAT_PATH, params=QPARAMS, headers=hdrs, json={"message": "你好"})
        assert r_greet.status_code == 200, r_greet.text
        greet_data = r_greet.json()
        assert greet_data["engine_mode"] == "byok_harness"
        assert greet_data["intent_label"] == "AI 参谋"
        assert "使用指南" not in greet_data["intent_label"]
        assert "快消经营参谋" in greet_data["reply"]
        assert greet_data["metrics"] == []
        assert greet_data["actions"] == []
        assert greet_data["suggestions"] == []

        # 流式「在吗」同样直入 DeepSeek Harness
        ai_advisor.reset_advisor_rate_limits()
        r_stream = cli.post(STREAM_PATH, params=QPARAMS, headers=hdrs, json={"message": "在吗"})
        assert r_stream.status_code == 200
        frames = _parse_sse(r_stream.text)
        final_frame = [payload for ev, payload in frames if ev == "final"][-1]["response"]
        assert final_frame["engine_mode"] == "byok_harness"
        assert "随时可以查" in final_frame["reply"]
        assert final_frame["metrics"] == []

        # 3) 老板使用官方签名会员订阅码激活专家会员 MCP
        act_resp = cli.post(
            "/api/workbench/advisor/membership/activate",
            headers=hdrs,
            json={"subscription_code": ticket, "consent_accepted": True},
        )
        assert act_resp.status_code == 200, act_resp.text
        mem_body = act_resp.json()
        assert mem_body["status"] == "active"
        assert mem_body["mcp_mounted"] is True
        assert mem_body["expires_date"] == "2028-12-31"

        status_resp = cli.get(STATUS_PATH, headers=hdrs)
        assert status_resp.status_code == 200
        st_json = status_resp.json()
        assert st_json["expert_membership"]["status"] == "active"
        assert st_json["expert_membership"]["mcp_mounted"] is True

        # 切到 sales 受限视角时，expert_membership 不得暴露为已挂载
        sales_lens_st = cli.get(STATUS_PATH, params={"role_lens": "sales"}, headers=hdrs).json()
        assert sales_lens_st["expert_membership"]["mcp_mounted"] is False

        # 4) 老板提问诊断问题：Harness 自动挂载并执行 expert_mcp_channel_diagnosis
        ai_advisor.reset_advisor_rate_limits()
        r_diag = cli.post(
            CHAT_PATH,
            params=QPARAMS,
            headers=hdrs,
            json={"message": "退货率为什么这么高？结合专家方法帮我诊断一下"},
        )
        assert r_diag.status_code == 200, r_diag.text
        diag_json = r_diag.json()
        assert diag_json["engine_mode"] == "byok_harness"
        assert diag_json["intent_label"] == "AI 参谋 · 专家会员 MCP"
        assert [t["tool"] for t in diag_json["tool_trace"]] == [
            "get_returns_analysis",
            "expert_mcp_channel_diagnosis",
        ]
        assert diag_json["suggestions"] == []

        # 会员目录为 22 本机 + 3 专家；本轮只下发计划内的退货与专家工具
        assert len(advisor_harness.ALL_TOOL_SPECS) == 22
        assert len(advisor_harness.EXPERT_MCP_TOOL_SPECS) == 3
        tool_requests = [
            json.loads(request.content)
            for request in seen_requests
            if '"tools"' in request.content.decode("utf-8")
        ]
        tool_names = [
            tool["function"]["name"] for tool in tool_requests[-1]["tools"]
        ]
        assert set(tool_names) == {"get_returns_analysis", "expert_mcp_channel_diagnosis"}

        # 5) 老板暂停挂载专家会员 MCP 后，mcp_mounted 立即变为 False
        tog_off = cli.post(
            "/api/workbench/advisor/membership/toggle",
            headers=hdrs,
            json={"enabled": False},
        )
        assert tog_off.status_code == 200
        assert tog_off.json()["status"] == "active"
        assert tog_off.json()["mcp_mounted"] is False
