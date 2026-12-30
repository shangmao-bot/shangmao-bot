"""WO-69 PR0 热修与硬门单元测试。

覆盖：
1. adoption_basis="natural_text_card_match" 通过 AdvisorKnowledgeCardProvenance 校验；
2. 进程内一次性 _PreflightToken 防伪造、防重放、防配置漂移；
3. 专家 MCP 先账后调服务端硬门（显式账本工具白名单 + 单店保本纯假设豁免）。
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from shangmao.api import advisor_harness as H
from shangmao.api.cockpit_schemas import (
    AdvisorChatResponse,
    AdvisorKnowledgeCardProvenance,
    AdvisorToolProvenance,
)
from tests.unit.test_wo60_advisor_harness_unit import (
    make_cfg,
    make_draft,
    make_hcfg,
    make_viewer,
)


def test_natural_text_card_match_passes_schema_validation() -> None:
    resp = AdvisorChatResponse(
        intent="harness_chat",
        intent_label="AI 参谋",
        engine_mode="byok_harness",
        role="boss",
        role_label="老板",
        reply="参考《赊销客户超期挂账的分层核查框架》，建议先核对账期与签收单。",
        disclosure="已查账",
    )
    executed = [
        (
            "query_advisor_knowledge",
            {
                "tool": "query_advisor_knowledge",
                "status": "ok",
                "cards": [
                    {
                        "card_id": "XJX-INS-AR-CREDIT",
                        "title": "赊销客户超期挂账的分层核查框架",
                        "source": {
                            "source_kind": "wx_original",
                            "source_ref": "wx_original://ar_gov",
                        },
                        "license": {"license_ref": "XJX-LIC-2026-WX-001"},
                        "version": "1.0.0",
                        "updated_at": "2026-01-01",
                        "valid_until": "2027-12-31",
                    }
                ],
                "evidence_refs": [
                    {
                        "tool": "query_advisor_knowledge",
                        "json_path": "$.cards[0].source.source_ref",
                        "card_id": "XJX-INS-AR-CREDIT",
                        "source_ref": "wx_original://ar_gov",
                        "license_ref": "XJX-LIC-2026-WX-001",
                        "evidence_domain": "knowledge_reference",
                    }
                ],
            },
            {},
        )
    ]
    prov = H._build_answer_provenance(resp, executed=executed, knowledge_mounted=True)
    assert len(prov.knowledge_cards) == 1
    card = prov.knowledge_cards[0]
    assert isinstance(card, AdvisorKnowledgeCardProvenance)
    assert card.used_in_final_answer is True
    assert card.adoption_basis == "natural_text_card_match"
    tool = next(t for t in prov.tools if t.tool == "query_advisor_knowledge")
    assert isinstance(tool, AdvisorToolProvenance)
    assert tool.adoption_basis == "natural_text_card_match"
    # 模拟 FastAPI response_model 出站二次校验
    validated = AdvisorChatResponse.model_validate(
        resp.model_copy(update={"answer_provenance": prov}).model_dump(mode="json")
    )
    assert validated.answer_provenance is not None
    assert validated.answer_provenance.knowledge_cards[0].adoption_basis == (
        "natural_text_card_match"
    )


def test_preflight_token_is_one_time_and_rejects_forgery_and_drift(tmp_path: Path) -> None:
    viewer = make_viewer()
    cfg = make_cfg()
    hcfg = make_hcfg()
    token = H._issue_preflight_token(
        request_id="req-1",
        viewer=viewer,
        authenticated_role=viewer.role,
        lens_switched=False,
        cfg=cfg,
        harness_cfg=hcfg,
        config_dir=tmp_path,
    )
    # 伪造 MAC 必须拒绝
    forged = H._PreflightToken(nonce=token.nonce, mac="0" * 64)
    assert not H._consume_preflight_token(
        forged,
        viewer=viewer,
        authenticated_role=viewer.role,
        lens_switched=False,
        cfg=cfg,
        harness_cfg=hcfg,
        config_dir=tmp_path,
    )
    # 重新签发后首次消费成功，二次重放失败
    token2 = H._issue_preflight_token(
        request_id="req-2",
        viewer=viewer,
        authenticated_role=viewer.role,
        lens_switched=False,
        cfg=cfg,
        harness_cfg=hcfg,
        config_dir=tmp_path,
    )
    assert H._consume_preflight_token(
        token2,
        viewer=viewer,
        authenticated_role=viewer.role,
        lens_switched=False,
        cfg=cfg,
        harness_cfg=hcfg,
        config_dir=tmp_path,
    )
    assert not H._consume_preflight_token(
        token2,
        viewer=viewer,
        authenticated_role=viewer.role,
        lens_switched=False,
        cfg=cfg,
        harness_cfg=hcfg,
        config_dir=tmp_path,
    )
    # 模型配置漂移必须拒绝
    token3 = H._issue_preflight_token(
        request_id="req-3",
        viewer=viewer,
        authenticated_role=viewer.role,
        lens_switched=False,
        cfg=cfg,
        harness_cfg=hcfg,
        config_dir=tmp_path,
    )
    drifted_cfg = replace(cfg, byok_model="other-model")
    assert not H._consume_preflight_token(
        token3,
        viewer=viewer,
        authenticated_role=viewer.role,
        lens_switched=False,
        cfg=drifted_cfg,
        harness_cfg=hcfg,
        config_dir=tmp_path,
    )


def test_ledger_first_whitelist_and_breakeven_exemption() -> None:
    assert not H._has_successful_ledger_tool([])
    # 知识库、完整度审计、实体搜索、错误/空载荷均不得通过账本白名单
    non_ledger = [
        ("query_advisor_knowledge", {"cards": [{"card_id": "X1"}]}, {}),
        ("get_data_completeness_audit", {"data": {"ok": True}}, {}),
        ("search_entities", {"data": {"products": [{"sku": "A"}]}}, {}),
        ("get_company_overview", {"error": "failed"}, {}),
        ("get_company_overview", {"data": {}}, {}),
    ]
    assert not H._has_successful_ledger_tool(non_ledger)
    # 成功返回真实账本工具放行
    assert H._has_successful_ledger_tool(
        [("get_company_overview", {"data": {"kpi": {"net_sales_cents": 1000}}}, {})]
    )
    # 纯情景豁免仅限 expert_mcp_store_breakeven_and_sku_btkq
    assert H._is_pure_breakeven_scenario_only(
        "expert_mcp_store_breakeven_and_sku_btkq",
        {"scenario_input": {"visit_delivery_cost_yuan": 45, "monthly_visits": 4}},
    )
    assert not H._is_pure_breakeven_scenario_only(
        "expert_mcp_channel_diagnosis",
        {"scenario_input": {"visit_delivery_cost_yuan": 45}},
    )


def test_expert_mcp_blocked_before_ledger_tool_in_harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    viewer = make_viewer()
    cfg = make_cfg()
    hcfg = make_hcfg()
    called_expert = 0

    monkeypatch.setattr(
        H,
        "resolve_expert_membership_view",
        lambda **_kw: type("M", (), {"active": True, "enabled": True})(),
    )
    monkeypatch.setattr(
        H,
        "_allowed_expert_mcp_tools_for_role",
        lambda _role, **_kw: frozenset({"expert_mcp_channel_diagnosis"}),
    )
    monkeypatch.setattr(H, "read_tenant_byok_secret", lambda *_a, **_k: "sk-test")

    def fake_exec_expert(**_kwargs: Any) -> dict[str, Any]:
        nonlocal called_expert
        called_expert += 1
        return {"ok": True}

    monkeypatch.setattr(H, "execute_expert_membership_mcp_tool", fake_exec_expert)

    replies = [
        {
            "choices": [
                {
                    "message": {
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "c1",
                                "type": "function",
                                "function": {
                                    "name": "expert_mcp_channel_diagnosis",
                                    "arguments": "{}",
                                },
                            }
                        ],
                    }
                }
            ]
        },
        {"choices": [{"message": {"content": "需先查账本数据。"}}]},
    ]
    seen_tool_messages: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        seen_tool_messages.extend(
            str(msg.get("content") or "")
            for msg in body.get("messages") or []
            if msg.get("role") == "tool"
        )
        nxt = replies.pop(0) if replies else {"choices": [{"message": {"content": "完成"}}]}
        return httpx.Response(200, json=nxt, request=request)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        resp = H.run_advisor_harness(
            viewer=viewer,
            authenticated_role=viewer.role,
            lens_switched=False,
            cfg=cfg,
            harness_cfg=hcfg,
            local_draft=make_draft(),
            message="请帮我做一次全面经营体检",
            config_dir=tmp_path,
            http_client=client,
            toolset=object(),
        )
    finally:
        client.close()

    assert called_expert == 0
    assert any("ledger_first_required" in m for m in seen_tool_messages)
    assert any(t.error_code == "ledger_first_required" for t in resp.tool_trace)


def test_expired_deadline_guard_never_returns_zero_statement_timeout() -> None:
    import time

    from shangmao.api import advisor_request_context as ctx_mod
    from shangmao.api import cockpit_routes as routes

    # 1. 已到期（remaining == 0）必须在发 SET statement_timeout 前抛 _RequestDeadline
    expired = ctx_mod._AdvisorRequestContext(timeout_seconds=0.0, deadline=0.0)
    with pytest.raises(ctx_mod._RequestDeadline):
        routes._compute_positive_statement_timeout_ms(expired, 10_000)

    # 2. 不足 1ms（int(rem * 1000) == 0）同样不得产出 0ms
    sub_ms = ctx_mod._AdvisorRequestContext(
        timeout_seconds=0.0, deadline=time.monotonic() + 0.0002
    )
    with pytest.raises(ctx_mod._RequestDeadline):
        routes._compute_positive_statement_timeout_ms(sub_ms, 10_000)

    # 3. 充裕预算被正确截断到 cap_ms，严格正值
    healthy = ctx_mod._AdvisorRequestContext(timeout_seconds=30.0)
    timeout_ms = routes._compute_positive_statement_timeout_ms(healthy, 10_000)
    assert 1 <= timeout_ms <= 10_000
