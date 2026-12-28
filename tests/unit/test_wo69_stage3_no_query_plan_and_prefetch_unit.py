"""WO-69 阶段 3 单元测试：移除强制 query_plan、精简提示词、工具描述迁移与确定性预取。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from shangmao.api import advisor_harness as H
from shangmao.api.cockpit_schemas import AdvisorKnowledgeItem
from tests.unit.test_wo60_advisor_harness_unit import (
    FakeToolset,
    make_cfg,
    make_draft,
    make_hcfg,
    make_viewer,
)


def _tool_msg(*calls: tuple[str, str, dict[str, Any]]) -> dict[str, Any]:
    return {
        "choices": [
            {
                "message": {
                    "content": None,
                    "tool_calls": [
                        {
                            "id": cid,
                            "type": "function",
                            "function": {
                                "name": name,
                                "arguments": json.dumps(args, ensure_ascii=False),
                            },
                        }
                        for cid, name, args in calls
                    ],
                }
            }
        ]
    }


def _text_msg(text: str) -> dict[str, Any]:
    return {"choices": [{"message": {"content": text}}]}


class _PrefetchToolset(FakeToolset):
    def __init__(self) -> None:
        super().__init__()
        self.audit_called = False

    def get_company_overview(self, **kwargs: Any) -> dict[str, Any]:
        self._record("get_company_overview", kwargs)
        return {
            "tool": "get_company_overview",
            "data": {
                "period": {"period_start": "2026-09-01", "period_end": "2026-10-01"},
                "kpi": {
                    "net_sales_cents": 50_000_000,
                    "return_rate_pct": 18.5,  # 高退货触发活跃风险
                },
                "expiry_coverage": {"missing_expiry_rows": 12},
            },
        }

    def get_data_completeness_audit(self, **kwargs: Any) -> dict[str, Any]:
        self.audit_called = True
        self._record("get_data_completeness_audit", kwargs)
        return {
            "tool": "get_data_completeness_audit",
            "data": {
                "period": {"period_start": "2026-09-01", "period_end": "2026-10-01"},
                "missing_expiry_rows": 12,
                "status": "partial",
            },
        }


def test_stage3_no_query_plan_saves_llm_roundtrip_and_skips_sse_frame(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(H, "read_tenant_byok_secret", lambda *_a, **_k: "sk-test")
    captured: list[dict[str, Any]] = []
    replies = [
        # 无需 query_plan！第 1 次 HTTP 即直接进入工具调用
        _tool_msg(("c1", "get_company_overview", {})),
        _text_msg("本期净销售额 50 万元 [L1]，退货率 18.5% [L1]，效期状态待核。"),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content or b"{}"))
        nxt = replies.pop(0) if replies else _text_msg("完成")
        return httpx.Response(200, json=nxt, request=request)

    ts = _PrefetchToolset()
    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        events = list(
            H.iter_advisor_harness_events(
                viewer=make_viewer("boss"),
                authenticated_role="boss",
                lens_switched=False,
                cfg=make_cfg(),
                harness_cfg=make_hcfg(),
                local_draft=make_draft("boss"),
                message="本月赊销和退货风险怎么样？",
                config_dir=tmp_path,
                http_client=client,
                toolset=ts,
                scope_defaults={
                    "period_start": "2026-09-01",
                    "period_end": "2026-10-01",
                    "as_of_date": "2026-09-30",
                },
            )
        )
    finally:
        client.close()

    # 1. 仅 2 次 LLM HTTP 往返（零前置 query_plan 轮次），且 SSE 不再发 query_plan 帧
    assert len(captured) == 2
    assert not any(ev.get("type") == "query_plan" for ev in events)
    final_ev = next(ev for ev in events if ev.get("type") == "final")
    resp = final_ev["response"]
    assert resp["query_plan"] is None
    assert "50 万元" in resp["reply"]
    assert "18.5%" in resp["reply"]

    # 2. 服务端确定性预取：自动补齐 K* 知识卡与 get_data_completeness_audit 披露
    assert ts.audit_called is True
    prov = resp["answer_provenance"]
    assert any(r["evidence_id"].startswith("K") for r in prov["evidence_pack"])
    assert any(n["code"] == "active_risk_banner" for n in prov["advisory_notes"])
    # 第 2 次 HTTP（终答前）模型上下文中已收到服务端预取的 K* 提示
    second_req_str = json.dumps(captured[1]["messages"], ensure_ascii=False)
    assert "[K1]" in second_req_str


def test_stage3_slim_prompt_and_migrated_tool_descriptions() -> None:
    rule = AdvisorKnowledgeItem(
        kind="company_rule",
        title="禁止延长账期",
        summary="严禁延长客户赊销账期。",
        authority_label="公司硬规矩 · v1",
        source_ref="judgment_rule:NO_EXTEND_AR",
        conflict_flag=False,
    )
    prompt = H._build_system_prompt(
        role="boss",
        scope={"period_start": "2026-09-01", "period_end": "2026-10-01"},
        expert_mcp_mounted=True,
        authoritative_company_rules=[rule],
    )
    # 精简后在 35 行以内，不再有 200 行禁止词墙与五项豁免 JSON 强制填报
    assert len(prompt.splitlines()) <= 35
    assert "[R1]" in prompt
    assert "compute_ledger_arithmetic" in prompt
    assert "exemption_checks" not in prompt
    assert "因为/由于/导致" not in prompt

    # 原提示词 #3 / #7 / #11 规则已迁入 ToolSpec.description
    assert "*_yuan" in H.ALL_TOOL_SPECS["get_company_overview"].description
    assert "dim_key='brand'" in H.ALL_TOOL_SPECS["search_entities"].description
    assert "customer_all" in H.ALL_TOOL_SPECS["get_profit_and_loss_ranking"].description
    assert "真掉单" in H.ALL_TOOL_SPECS["get_distill_insights"].description
    assert "厂投" in H.ALL_TOOL_SPECS["get_target_and_rebate_progress"].description


def test_stage3_direct_model_clarification_still_masks_and_blocks_role_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(H, "read_tenant_byok_secret", lambda *_a, **_k: "sk-test")

    def handler(request: httpx.Request) -> httpx.Response:
        # 主回合直接反问澄清，但夹带无据数字（应被原位遮蔽）
        return httpx.Response(
            200,
            json=_text_msg("请问您是要核查本月 999999 元订单还是按单店查看？"),
            request=request,
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        resp = H.run_advisor_harness(
            viewer=make_viewer("boss"),
            authenticated_role="boss",
            lens_switched=False,
            cfg=make_cfg(),
            harness_cfg=make_hcfg(),
            local_draft=make_draft("boss"),
            message="帮我查一下订单",
            config_dir=tmp_path,
            http_client=client,
            toolset=FakeToolset(),
        )
    finally:
        client.close()

    assert "999999" not in resp.reply
    assert "〔待核〕" in resp.reply
    assert "按单店查看" in resp.reply
