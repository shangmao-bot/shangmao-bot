"""WO-63 Task 7：answer_provenance 的采用、来源与最终处置单元测试。"""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from shangmao.api import advisor_harness as H
from shangmao.api import advisor_knowledge as AK
from shangmao.api.cockpit_schemas import AdvisorChatResponse
from tests.unit.test_wo60_advisor_harness_unit import (
    _FRONTEND_JS,
    COCKPIT_STATIC,
    FAKE_KEY,
    FakeToolset,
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


@pytest.fixture(autouse=True)
def _fake_byok_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(H, "read_tenant_byok_secret", lambda tid, config_dir=None: FAKE_KEY)
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)


def _provenance(final: dict[str, Any]) -> dict[str, Any]:
    return final["answer_provenance"]


def _tools(final: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["tool"]: item for item in _provenance(final)["tools"]}


def _structured_claim(text: str, refs: list[dict[str, Any]]) -> dict[str, Any]:
    return text_round(
        json.dumps(
            {
                "claims": [
                    {
                        "text": text,
                        "claim_kind": "fact",
                        "evidence_refs": refs,
                        "preconditions": [],
                        "exemption_checks": {},
                    }
                ]
            },
            ensure_ascii=False,
        )
    )


def _overview_ref() -> dict[str, str]:
    return {"tool": "get_company_overview", "json_path": "$.data.kpi.return_rate_pct"}


def test_zero_tool_response_has_explicit_provenance_and_json_round_trip() -> None:
    events, _ = run_events([text_round("你好，我可以协助核对经营问题。")], message="你好")
    final = final_of(events)
    provenance = _provenance(final)

    assert final["tool_trace"] == []
    assert provenance["execution_status"] == "no_tools_executed"
    assert provenance["tools"] == []
    assert provenance["expert"]["mounted"] is False
    assert provenance["expert"]["executed"] is False
    assert provenance["expert"]["used_in_final_answer"] is False
    assert provenance["knowledge"]["mounted"] is True
    assert provenance["knowledge"]["executed"] is False
    assert provenance["knowledge"]["used_in_final_answer"] is False
    assert provenance["knowledge"]["validation_status"] == "not_run"
    assert provenance["final_disposition"] == "answered"
    assert provenance["validation"]["numbers"] == "passed"
    restored = AdvisorChatResponse.model_validate_json(
        AdvisorChatResponse.model_validate(final).model_dump_json()
    )
    assert restored.answer_provenance is not None
    assert restored.answer_provenance.execution_status == "no_tools_executed"


def test_natural_text_marks_only_really_matched_evidence_and_leaves_rest_unknown() -> None:
    events, _ = run_events(
        [
            tool_round(
                _tool_call("overview", "get_company_overview"),
                _tool_call("inventory", "get_inventory_and_expiry_alerts"),
            ),
            text_round("本期净销售额 ¥11,987.90。"),
        ]
    )
    final = final_of(events)
    tools = _tools(final)

    assert tools["get_company_overview"]["used_in_final_answer"] is True
    assert tools["get_company_overview"]["adoption_basis"] == "natural_text_evidence_match"
    assert tools["get_inventory_and_expiry_alerts"]["used_in_final_answer"] == "unknown"
    assert tools["get_inventory_and_expiry_alerts"]["unused_reason"] == "adoption_unconfirmed"
    claims = _provenance(final)["claims"]
    assert claims[0]["content_class"] == "ledger_fact"
    assert [ref["json_path"] for ref in claims[0]["evidence_refs"]] == [
        "$.data.kpi.net_sales_yuan"
    ]
    assert all(
        "tenant_id" not in ref and "user_id" not in ref
        for ref in claims[0]["evidence_refs"]
    )


def test_structured_claims_use_only_final_refs_not_execution_success() -> None:
    events, _ = run_events(
        [
            tool_round(
                _tool_call("overview", "get_company_overview"),
                _tool_call("inventory", "get_inventory_and_expiry_alerts"),
            ),
            _structured_claim("本期退货率 12.5%。", [_overview_ref()]),
        ]
    )
    final = final_of(events)
    tools = _tools(final)

    assert tools["get_company_overview"]["used_in_final_answer"] is True
    assert tools["get_company_overview"]["adoption_basis"] == "final_claim_refs"
    assert tools["get_inventory_and_expiry_alerts"]["used_in_final_answer"] is False
    assert tools["get_inventory_and_expiry_alerts"]["unused_reason"] == (
        "not_referenced_by_final_claims"
    )
    assert _provenance(final)["claims"][0]["evidence_refs"][0]["metric_key"] == "return_rate_pct"


def test_successful_tools_without_confirmable_natural_match_are_unknown_not_true() -> None:
    events, _ = run_events(
        [
            tool_round(
                _tool_call("overview", "get_company_overview"),
                _tool_call("inventory", "get_inventory_and_expiry_alerts"),
            ),
            text_round("建议复核库存与销售台账。"),
        ]
    )
    tools = _tools(final_of(events))
    assert tools["get_company_overview"]["used_in_final_answer"] == "unknown"
    assert tools["get_inventory_and_expiry_alerts"]["used_in_final_answer"] == "unknown"


def test_remote_fallback_preserves_source_version_and_real_expert_adoption(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = "expert_mcp_fmcg_benchmark"
    monkeypatch.setattr(
        H,
        "_allowed_expert_mcp_tools_for_role",
        lambda role, membership: frozenset({tool}),
    )
    monkeypatch.setattr(
        H,
        "execute_expert_membership_mcp_tool",
        lambda **_kwargs: {
            "source": "local_expert_operator",
            "knowledge_source": "新经销专家知识库本地确定性镜像",
            "knowledge_version": "kb-synth-v1",
            "fallback_reason": "remote_unavailable",
            "evidence_refs": [],
            "benchmark_return_rate_pct": 6.0,
        },
    )
    events, _ = run_events(
        [
            tool_round(
                _tool_call(
                    "expert",
                    tool,
                    {"category_type": "beverage", "channel_type": "traditional_gt"},
                )
            ),
            text_round("行业参考退货率健康线为 6.0%。"),
        ]
    )
    final = final_of(events)
    expert_tool = _tools(final)[tool]
    expert = _provenance(final)["expert"]

    assert expert_tool["source"] == "local_expert_operator"
    assert expert_tool["knowledge_version"] == "kb-synth-v1"
    assert expert_tool["fallback_reason"] == "remote_unavailable"
    assert expert_tool["used_in_final_answer"] is True
    assert expert["mounted"] is True
    assert expert["executed"] is True
    assert expert["used_in_final_answer"] is True
    assert expert["validation_status"] == "passed"
    assert expert["source"] == "local_expert_operator"


def test_knowledge_card_source_version_and_final_ref_are_provenanced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 终检撤回复核对不在随包卡库中的未知卡片 fail-closed，测试需同步挂接匹配合成卡库
    synth_lib = SimpleNamespace(
        revoked_card_ids=(),
        cards=(
            SimpleNamespace(
                item_id="XJX-SYNTH-REBATE",
                status="active",
                review_by_date=date(2099, 12, 31),
                license_entry=SimpleNamespace(valid_until=date(2099, 12, 31)),
            ),
        ),
    )
    monkeypatch.setattr(AK, "_load_bundled_insight_library_cached", lambda *_args: synth_lib)
    monkeypatch.setattr(
        H,
        "query_advisor_knowledge",
        lambda **_kwargs: {
            "tool": "query_advisor_knowledge",
            "status": "ok",
            "evidence_domain": "knowledge_reference",
            "cards": [
                {
                    "card_id": "XJX-SYNTH-REBATE",
                    "title": "合成返利核查框架",
                    "source": {
                        "source_kind": "wx_original",
                        "source_ref": "wx_original://synthetic_rebate_framework",
                    },
                    "license": {"license_ref": "XJX-LIC-SYNTH"},
                    "version": "2026.1",
                }
            ],
            "evidence_refs": [
                {
                    "tool": "query_advisor_knowledge",
                    "json_path": "$.cards[0].source.source_ref",
                    "card_id": "XJX-SYNTH-REBATE",
                    "source_ref": "wx_original://synthetic_rebate_framework",
                    "license_ref": "XJX-LIC-SYNTH",
                    "evidence_domain": "knowledge_reference",
                }
            ],
        },
    )
    claim = text_round(
        json.dumps(
            {
                "claims": [
                    {
                        "text": "行业返利框架仅为待验证假设。",
                        "claim_kind": "hypothesis",
                        "evidence_refs": [
                            {
                                "tool": "query_advisor_knowledge",
                                "json_path": "$.cards[0].source.source_ref",
                                "metric_key": "source_ref",
                                "unit": "text",
                                "evidence_domain": "knowledge_reference",
                            }
                        ],
                    }
                ]
            },
            ensure_ascii=False,
        )
    )
    events, _ = run_events(
        [
            tool_round(_tool_call("knowledge", "query_advisor_knowledge")),
            claim,
        ]
    )
    final = final_of(events)
    cards = _provenance(final)["knowledge_cards"]

    assert final["claims"], final["disclosure"]
    assert len(cards) == 1
    assert cards[0]["card_id"] == "XJX-SYNTH-REBATE"
    assert cards[0]["source"] == "wx_original"
    assert cards[0]["knowledge_version"] == "2026.1"
    assert cards[0]["used_in_final_answer"] is True
    knowledge = _provenance(final)["knowledge"]
    assert knowledge["mounted"] is True
    assert knowledge["executed"] is True
    assert knowledge["used_in_final_answer"] is True
    assert knowledge["validation_status"] == "passed"
    assert _provenance(final)["claims"][0]["content_class"] == "knowledge_reference"


def test_tool_failure_has_safe_error_code_and_no_false_adoption() -> None:
    class FailingToolset(FakeToolset):
        def get_company_overview(self, **kwargs: Any) -> dict[str, Any]:
            self._record("get_company_overview", kwargs)
            raise ValueError("synthetic private detail must not escape")

    events, _ = run_events(
        [
            tool_round(_tool_call("failed", "get_company_overview")),
            text_round("本轮未取得账本数据。"),
        ],
        toolset=FailingToolset(),
    )
    final = final_of(events)
    tool = _tools(final)["get_company_overview"]
    serialized = json.dumps(_provenance(final), ensure_ascii=False)

    assert tool["execution_status"] == "failed"
    assert tool["error_code"] == "tool_failed"
    assert tool["used_in_final_answer"] is False
    assert "synthetic private detail" not in serialized
    assert _provenance(final)["final_disposition"] == "fallback"


def test_number_validation_failure_records_final_fallback_and_safe_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bad = text_round("本期净销售额 ¥999.00。")
    # WO-69 enforce 模式：原位遮蔽未核数字，绝不回显 999.00
    events, _ = run_events(
        [tool_round(_tool_call("overview", "get_company_overview")), bad]
    )
    final = final_of(events)
    assert "999.00" not in final["reply"]
    assert "〔待核〕" in final["reply"]
    provenance = _provenance(final)
    assert any(n["code"] == "ungrounded_number_masked" for n in provenance["advisory_notes"])
    # shadow 回退模式：记录 numbers=failed 与 fallback
    monkeypatch.setenv("SMB_HARNESS_CLAIM_EVIDENCE_MODE", "shadow")
    events_s, _ = run_events(
        [tool_round(_tool_call("overview", "get_company_overview")), bad]
    )
    prov_s = _provenance(final_of(events_s))
    assert prov_s["validation"]["numbers"] == "failed"
    assert prov_s["final_disposition"] == "fallback"
    assert "ungrounded_number" in prov_s["reason_codes"]


def test_source_validation_failure_records_invalid_ref_without_raw_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bad = _structured_claim(
        "本期退货率 12.5%。",
        [{"tool": "get_company_overview", "json_path": "$.data.kpi.not_real"}],
    )
    # WO-69 enforce 模式：移除无效路径、遮蔽该句数值，不泄漏伪路径
    events, _ = run_events(
        [tool_round(_tool_call("overview", "get_company_overview")), bad]
    )
    final = final_of(events)
    assert "12.5" not in final["reply"]
    assert "〔待核〕" in final["reply"]
    provenance = _provenance(final)
    assert any(n["code"] == "invalid_citation_masked" for n in provenance["advisory_notes"])
    assert "$.data.kpi.not_real" not in json.dumps(provenance, ensure_ascii=False)
    # shadow 回退模式：记录 sources=failed + invalid_evidence_path
    monkeypatch.setenv("SMB_HARNESS_CLAIM_EVIDENCE_MODE", "shadow")
    events_s, _ = run_events(
        [tool_round(_tool_call("overview", "get_company_overview")), bad]
    )
    prov_s = _provenance(final_of(events_s))
    assert prov_s["validation"]["sources"] == "failed"
    assert "invalid_evidence_path" in prov_s["reason_codes"]
    assert "$.data.kpi.not_real" not in json.dumps(prov_s, ensure_ascii=False)


def test_role_validation_failure_is_structured_and_not_exposed_as_raw_stack() -> None:
    viewer = make_viewer("sales")
    cfg = make_cfg(allowed_roles=("boss", "admin", "finance", "ops", "scm", "sales"))
    bad = text_round("毛利率待核。")
    events, _ = run_events(
        [
            tool_round(_tool_call("overview", "get_company_overview")),
            bad,
        ],
        viewer=viewer,
        cfg=cfg,
        draft=make_draft("sales"),
    )
    provenance = _provenance(final_of(events))
    assert provenance["validation"]["role"] == "failed"
    assert "role_forbidden" in provenance["reason_codes"]
    assert "Traceback" not in json.dumps(provenance, ensure_ascii=False)


def test_company_rule_failure_records_safe_final_disposition() -> None:
    draft = make_draft()
    rule = SimpleNamespace(
        kind="company_rule",
        title="低价红线",
        summary="严禁低于成本销售，不得低于成本放货。",
        source_ref="rule:below_cost_sale",
    )
    object.__setattr__(draft, "_authoritative_company_rules", (rule,))
    bad = text_round("建议低于成本放货。")
    # 普通公司红线在 WO-69 下保留分析并在 applicable_redlines 挂出 R* 提醒卡
    events, _ = run_events(
        [tool_round(_tool_call("overview", "get_company_overview")), bad], draft=draft
    )
    provenance = _provenance(final_of(events))
    assert any(r["title"] == "低价红线" for r in provenance["applicable_redlines"])
    # Level 0 safety_floor 红线仍硬阻断
    sf_rule = SimpleNamespace(
        kind="company_rule",
        title="安全带低价红线",
        summary="严禁低于成本销售，不得低于成本放货。",
        source_ref="rule:sf_below_cost",
        _authority_level="safety_floor",
    )
    draft_sf = make_draft()
    object.__setattr__(draft_sf, "_authoritative_company_rules", (sf_rule,))
    events_sf, _ = run_events(
        [tool_round(_tool_call("overview", "get_company_overview")), bad], draft=draft_sf
    )
    prov_sf = _provenance(final_of(events_sf))
    assert prov_sf["validation"]["company_rules"] == "failed"
    assert "company_rule_conflict" in prov_sf["reason_codes"]
    assert prov_sf["final_disposition"] == "fallback"


def test_static_timeout_fallback_has_provenance() -> None:
    response = H._build_static_timeout_harness_response(make_draft())
    assert response.answer_provenance is not None
    provenance = response.answer_provenance.model_dump(mode="json")
    assert provenance["execution_status"] == "no_tools_executed"
    assert provenance["final_disposition"] == "blocked"
    assert provenance["reason_codes"] == ["response_timeout"]
    assert provenance["validation"]["numbers"] == "not_run"
    assert provenance["knowledge"]["mounted"] is False
    assert provenance["knowledge"]["executed"] is False


def test_sync_wrapper_without_final_still_builds_safe_provenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_final(**_kwargs: Any) -> Any:
        yield {"type": "status", "message": "synthetic no final"}

    monkeypatch.setattr(H, "_iter_harness_events_internal", no_final)
    viewer = make_viewer()
    response = H.run_advisor_harness(
        viewer=viewer,
        authenticated_role=viewer.role,
        lens_switched=False,
        cfg=make_cfg(),
        harness_cfg=make_hcfg(),
        local_draft=make_draft(),
        message="你好",
        config_dir=Path("/nonexistent-unit-config-dir"),
    )
    assert response.answer_provenance is not None
    assert response.answer_provenance.execution_status == "no_tools_executed"
    assert response.answer_provenance.final_disposition == "fallback"


def _run_node_provenance(
    first: dict[str, Any], second: dict[str, Any] | None = None
) -> dict[str, Any]:
    node = shutil.which("node")
    if not node:
        pytest.fail("WO-63 前端 Node VM 测试要求本机安装 node")
    second = second or first

    def fields(turn: dict[str, Any]) -> str:
        return (
            f"query_scope: scope, tool_trace: {json.dumps(turn.get('tool_trace', []))},\n"
            f"  claims: {json.dumps(turn.get('response_claims', []))},\n"
            f"  query_plan: {json.dumps(turn.get('query_plan'))},\n"
            f"  answer_provenance: {json.dumps(turn['answer_provenance'], ensure_ascii=False)},"
        )

    script = _FRONTEND_JS.replace(
        "query_scope: scope, tool_trace: trace,", fields(first), 1
    )
    script = script.replace(
        "reply: '本期净销售 ¥11,987.90。',",
        f"reply: {json.dumps(first.get('reply', '首轮回复'), ensure_ascii=False)},",
        1,
    )
    script = script.replace(
        "doc_refs: [], actions: [], suggestions: [], disclosure: '自有大模型智能工具查账',",
        "doc_refs: [], actions: [], suggestions: [], "
        f"disclosure: {json.dumps(first.get('disclosure', '首轮说明'), ensure_ascii=False)},",
        1,
    )
    alt_fields = fields(second)
    script = script.replace(
        "const syncResp = Object.assign({}, finalResp, {",
        "const finalRespAlt = Object.assign({}, finalResp, {\n"
        f"  reply: {json.dumps(second.get('reply', '第二轮回复'), ensure_ascii=False)},\n"
        f"  disclosure: {json.dumps(second.get('disclosure', '第二轮说明'), ensure_ascii=False)},\n"
        f"  {alt_fields}\n"
        "});\n"
        "const syncResp = Object.assign({}, finalResp, {",
        1,
    )
    script = script.replace(
        "return streamResponse(opts, 200);",
        "frames[frames.length - 1] = frame('final', {\n"
        "      type: 'final', response: fetchCalls.length > 1 ? finalRespAlt : finalResp,\n"
        "    });\n"
        "    return streamResponse(opts, 200);",
        1,
    )
    script = script.replace(
        "    readerCancelCount,\n",
        "    disclosures: findAll(bodyEl, (n) =>\n"
        "      String(n.className || '').indexOf('zk-conv-disc') >= 0\n"
        "    ).map((n) => n.textContent),\n"
        "    provenanceTexts: findAll(bodyEl, (n) =>\n"
        "      String(n.className || '').indexOf('zk-provenance-box') >= 0\n"
        "    ).map((n) => collectText(n).join(' | ')),\n"
        "    expertStatuses: findAll(bodyEl, (n) =>\n"
        "      String(n.className || '').indexOf('zk-provenance-expert') >= 0\n"
        "    ).map((n) => collectText(n).join(' | ')),\n"
        "    bubbleTexts: findAll(bodyEl, (n) =>\n"
        "      String(n.className || '').indexOf('zk-bubble-bot') >= 0\n"
        "    ).slice(-2).map((n) => collectText(n).join(' | ')),\n"
        "    readerCancelCount,\n",
        1,
    )
    script = script.replace("__JS_PATH__", json.dumps(str(COCKPIT_STATIC / "ai_advisor.js")))
    script = script.replace("__MODE__", json.dumps("on"))
    proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"STDOUT={proc.stdout}\nSTDERR={proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _validation(status: str = "passed") -> dict[str, str]:
    return {
        "numbers": status,
        "role": status,
        "company_rules": status,
        "sources": status,
    }


def _zero_tool_turn() -> dict[str, Any]:
    return {
        "reply": "本轮仅进行一般对话。",
        "disclosure": "自有大模型作答（本轮未查账本）",
        "tool_trace": [],
        "answer_provenance": {
            "execution_status": "no_tools_executed",
            "final_disposition": "answered",
            "reason_codes": [],
            "validation": _validation(),
            "expert": {
                "mounted": False,
                "executed": False,
                "used_in_final_answer": False,
                "validation_status": "not_run",
                "source": "not_executed",
                "fallback_reasons": [],
            },
            "knowledge": {
                "mounted": True,
                "executed": False,
                "used_in_final_answer": False,
                "validation_status": "not_run",
            },
            "tools": [],
            "knowledge_cards": [],
            "claims": [
                {
                    "claim_index": 0,
                    "text": "这是一个待验证假设。",
                    "content_class": "hypothesis",
                    "evidence_refs": [],
                    "preconditions": [],
                    "exemption_checks": {},
                }
            ],
        },
    }


def _expert_turn(
    source: str = "local_expert_operator", fallback: str = "remote_unavailable"
) -> dict[str, Any]:
    used = source == "remote_expert_mcp" or fallback == "none"
    adoption = "final_claim_refs" if used else "not_adopted"
    return {
        "reply": "本期净销售额 ¥11,987.90。",
        "disclosure": "自有大模型智能工具查账（含来源披露）",
        "tool_trace": [
            {
                "tool": "get_company_overview",
                "label": "经营全貌",
                "ok": True,
                "duration_ms": 85,
                "args": {},
                "summary": "返回 1 组数据",
            },
            {
                "tool": "query_advisor_knowledge",
                "label": "知识参考",
                "ok": True,
                "duration_ms": 9,
                "args": {},
                "summary": "返回 1 张知识卡",
            },
            {
                "tool": "expert_mcp_fmcg_benchmark",
                "label": "专家基准",
                "ok": True,
                "duration_ms": 12,
                "args": {},
                "summary": "已返回专家结果",
            },
        ],
        "query_plan": {
            "metric": "net_sales",
            "entity_dim": "company",
            "period": {
                "period_start": "2026-09-01",
                "period_end": "2026-10-01",
                "as_of_date": "2026-09-30",
            },
            "scope": {},
            "evidence_required": ["ledger_fact"],
            "relevant_tools": ["get_company_overview"],
            "clarification_question": "",
        },
        "answer_provenance": {
            "execution_status": "tools_executed",
            "final_disposition": "answered",
            "reason_codes": [],
            "validation": _validation(),
            "expert": {
                "mounted": True,
                "executed": True,
                "used_in_final_answer": used,
                "validation_status": "passed",
                "source": source,
                "fallback_reasons": [] if fallback == "none" else [fallback],
            },
            "knowledge": {
                "mounted": True,
                "executed": True,
                "used_in_final_answer": True,
                "validation_status": "passed",
            },
            "tools": [
                {
                    "tool": "get_company_overview",
                    "execution_status": "succeeded",
                    "execution_count": 1,
                    "source": "local_deterministic_tool",
                    "knowledge_source": "",
                    "knowledge_version": "",
                    "fallback_reason": "",
                    "error_code": "",
                    "evidence_refs": [],
                    "used_in_final_answer": True,
                    "adoption_basis": "final_claim_refs",
                    "unused_reason": "",
                },
                {
                    "tool": "query_advisor_knowledge",
                    "execution_status": "succeeded",
                    "execution_count": 1,
                    "source": "local_knowledge_library",
                    "knowledge_source": "",
                    "knowledge_version": "",
                    "fallback_reason": "",
                    "error_code": "",
                    "evidence_refs": [],
                    "used_in_final_answer": True,
                    "adoption_basis": "final_claim_refs",
                    "unused_reason": "",
                },
                {
                    "tool": "expert_mcp_fmcg_benchmark",
                    "execution_status": "succeeded",
                    "execution_count": 1,
                    "source": source,
                    "knowledge_source": "合成专家知识库",
                    "knowledge_version": "kb-synth-v1",
                    "fallback_reason": fallback,
                    "error_code": "",
                    "evidence_refs": [],
                    "used_in_final_answer": used,
                    "adoption_basis": adoption,
                    "unused_reason": "" if used else "not_referenced_by_final_claims",
                },
            ],
            "knowledge_cards": [
                {
                    "card_id": "XJX-SYNTH",
                    "tool": "query_advisor_knowledge",
                    "source": "wx_original",
                    "knowledge_source": "wx_original://synthetic",
                    "knowledge_version": "2026.1",
                    "fallback_reason": "",
                    "evidence_refs": [
                        {
                            "tool": "query_advisor_knowledge",
                            "json_path": "$.cards[0].source.source_ref",
                            "metric_key": "source_ref",
                            "evidence_domain": "knowledge_reference",
                            "card_id": "XJX-SYNTH",
                            "source_ref": "wx_original://synthetic",
                            "license_ref": "XJX-LIC-SYNTH",
                        }
                    ],
                    "used_in_final_answer": True,
                    "adoption_basis": "final_claim_refs",
                    "unused_reason": "",
                }
            ],
            "claims": [
                {
                    "claim_index": 0,
                    "text": "本期净销售额 11987.90 元。",
                    "content_class": "ledger_fact",
                    "evidence_refs": [
                        {
                            "tool": "get_company_overview",
                            "json_path": "$.data.kpi.net_sales_yuan",
                            "metric_key": "net_sales_yuan",
                            "evidence_domain": "ledger_fact",
                            "tenant_id": "must-not-render-tenant",
                            "args": {"api_key": "must-not-render-key"},
                        }
                    ],
                    "preconditions": [],
                    "exemption_checks": {},
                },
                {
                    "claim_index": 1,
                    "text": "行业返利框架仅作知识参考。",
                    "content_class": "knowledge_reference",
                    "evidence_refs": [
                        {
                            "tool": "query_advisor_knowledge",
                            "json_path": "$.cards[0].source.source_ref",
                            "metric_key": "source_ref",
                            "evidence_domain": "knowledge_reference",
                            "card_id": "XJX-SYNTH",
                            "source_ref": "wx_original://synthetic",
                            "license_ref": "XJX-LIC-SYNTH",
                        }
                    ],
                    "preconditions": [],
                    "exemption_checks": {},
                },
                {
                    "claim_index": 2,
                    "text": "按目标毛利率测算属于派生情景。",
                    "content_class": "derived_scenario",
                    "evidence_refs": [],
                    "preconditions": [],
                    "exemption_checks": {},
                },
                {
                    "claim_index": 3,
                    "text": "退货原因仍属待验证假设。",
                    "content_class": "hypothesis",
                    "evidence_refs": [],
                    "preconditions": [],
                    "exemption_checks": {},
                },
                {
                    "claim_index": 4,
                    "text": "可选行动：复核后调整拜访。",
                    "content_class": "optional_action",
                    "evidence_refs": [],
                    "preconditions": ["先核对门店库存与毛利"],
                    "exemption_checks": {
                        "brand_required": {
                            "status": "pending",
                            "evidence_refs": [
                                {
                                    "tool": "get_company_overview",
                                    "json_path": "$.data.kpi.net_sales_yuan",
                                    "metric_key": "net_sales_yuan",
                                    "evidence_domain": "ledger_fact",
                                }
                            ],
                        }
                    },
                },
            ],
        },
    }


def test_frontend_zero_tool_shows_no_ledger_badge_disclosure_and_evidence_view() -> None:
    out = _run_node_provenance(_zero_tool_turn())
    assert out["badges"][-2:] == ["自有大模型 · 本轮未查账"] * 2
    assert out["disclosures"] == ["自有大模型作答（本轮未查账本）"] * 2
    assert len(out["provenanceTexts"]) == 2
    assert all("本轮未查账" in text for text in out["provenanceTexts"])
    assert all("待验证假设" in text for text in out["provenanceTexts"])
    assert all("结论 → 证据 → 工具/知识来源" in text for text in out["provenanceTexts"])


def test_frontend_local_fallback_expert_is_not_confused_with_adoption() -> None:
    out = _run_node_provenance(_expert_turn())
    assert out["badges"][-2:] == ["自有大模型 · 已查账 · 校验通过"] * 2
    status = out["expertStatuses"][-1]
    for expected in (
        "专家：已挂载 · 已执行 · 未采用 · 校验通过 · 本地算子 · 已降级",
        "远端专家暂不可用，已使用本地算子",
        "专家结果未被最终回答引用",
    ):
        assert expected in status
    text = out["provenanceTexts"][-1]
    for expected in (
        "已核事实",
        "知识参考",
        "派生情景",
        "待验证假设",
        "可选行动",
        "先核对门店库存与毛利",
        "品牌必配：待核",
        "$.data.kpi.net_sales_yuan",
        "XJX-SYNTH",
        "2026.1",
        "wx_original",
    ):
        assert expected in text
    assert "must-not-render" not in text
    assert "api_key" not in text
    assert "unconfigured" not in text
    assert "zk-kpi-grid" not in text


@pytest.mark.parametrize(
    ("source", "fallback", "source_label"),
    [
        ("remote_expert_mcp", "none", "远端专家"),
        ("local_expert_operator", "none", "本地算子"),
    ],
)
def test_frontend_remote_and_local_expert_adoption_are_explicit(
    source: str, fallback: str, source_label: str
) -> None:
    out = _run_node_provenance(_expert_turn(source, fallback))
    status = out["expertStatuses"][-1]
    assert "已挂载 · 已执行 · 已采用 · 校验通过" in status
    assert source_label in status
    assert "已降级" not in status


def test_frontend_failure_uses_chinese_reason_and_query_plan_without_internal_codes() -> None:
    turn = _zero_tool_turn()
    provenance = turn["answer_provenance"]
    provenance["execution_status"] = "tools_executed"
    provenance["final_disposition"] = "fallback"
    provenance["reason_codes"] = ["ungrounded_number"]
    provenance["validation"] = {
        "numbers": "failed",
        "role": "passed",
        "company_rules": "passed",
        "sources": "passed",
    }
    provenance["tools"] = [
        {
            "tool": "get_company_overview",
            "execution_status": "succeeded",
            "execution_count": 1,
            "source": "local_deterministic_tool",
            "fallback_reason": "unconfigured",
            "error_code": "",
            "evidence_refs": [],
            "used_in_final_answer": "unknown",
            "adoption_basis": "adoption_unconfirmed",
            "unused_reason": "adoption_unconfirmed",
        }
    ]
    turn["query_plan"] = {
        "metric": "net_sales",
        "entity_dim": "company",
        "period": {"period_start": "2026-09-01", "period_end": "2026-10-01"},
        "scope": {},
        "evidence_required": ["ledger_fact"],
        "relevant_tools": ["get_company_overview"],
        "clarification_question": "",
    }
    out = _run_node_provenance(turn)
    text = out["provenanceTexts"][-1]
    assert "查询计划" in text
    assert "净销售额" in text
    assert "数字未通过账本核对" in text
    assert "采用待确认" in text
    assert "ungrounded_number" not in text
    assert "unconfigured" not in text


def test_frontend_sync_and_sse_turns_do_not_share_provenance_state() -> None:
    out = _run_node_provenance(_expert_turn(), _zero_tool_turn())
    assert out["badges"][-2:] == [
        "自有大模型 · 已查账 · 校验通过",
        "自有大模型 · 本轮未查账",
    ]
    assert len(out["bubbleTexts"]) == 2
    assert "专家：已挂载 · 已执行" in out["bubbleTexts"][0]
    assert "本轮未查账" in out["bubbleTexts"][1]
    assert "专家：已挂载 · 已执行" not in out["bubbleTexts"][1]
    assert "已降级" not in out["bubbleTexts"][1]


def test_final_output_safety_rejection_is_not_reported_as_validation_passed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_verify = H.verify_advisor_output
    calls = 0

    def reject_first(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise PermissionError("synthetic output safety rejection")
        return real_verify(*args, **kwargs)

    monkeypatch.setattr(H, "verify_advisor_output", reject_first)
    events, _ = run_events([text_round("你好，本轮只做一般对话。")], message="你好")
    provenance = _provenance(final_of(events))
    assert provenance["validation"]["sources"] == "failed"
    assert "output_safety_rejected" in provenance["reason_codes"]
    assert provenance["final_disposition"] == "fallback"
    assert "synthetic output safety rejection" not in json.dumps(provenance, ensure_ascii=False)


def test_static_timeout_never_carries_started_validation_as_passed() -> None:
    response = H._build_static_timeout_harness_response(make_draft())
    provenance = H._build_answer_provenance(
        response,
        validation_attempted=True,
        fallback_reason="自配模型响应超时",
    )
    assert provenance.validation.numbers == "not_run"
    assert provenance.validation.role == "not_run"
    assert provenance.validation.company_rules == "not_run"
    assert provenance.validation.sources == "not_run"


def test_same_mode_safe_response_has_provenance_even_without_event_wrapper() -> None:
    response = H._build_same_mode_safe_harness_response(
        make_draft(),
        "模型输出数字未通过账本核对",
        (),
        (),
        {},
        "boss",
    )
    assert response.answer_provenance is not None
    assert response.answer_provenance.execution_status == "no_tools_executed"
    assert response.answer_provenance.final_disposition == "fallback"
    assert response.answer_provenance.reason_codes == ["harness_fallback"]


def test_frontend_static_timeout_shows_validation_incomplete_not_passed() -> None:
    turn = _zero_tool_turn()
    provenance = turn["answer_provenance"]
    provenance["final_disposition"] = "blocked"
    provenance["reason_codes"] = ["response_timeout"]
    provenance["validation"] = _validation("not_run")
    out = _run_node_provenance(turn)
    assert out["badges"][-2:] == ["自有大模型 · 本轮未查账 · 安全终止"] * 2
    assert "查账兜底" not in out["badges"][-1]
    text = out["provenanceTexts"][-1]
    assert "最终校验未完成" in text
    assert "最终校验通过" not in text
    assert "复核未通过" not in text


@pytest.mark.parametrize(
    "validation",
    [
        {
            "numbers": "passed",
            "role": "not_run",
            "company_rules": "passed",
            "sources": "not_run",
        },
        {"numbers": "passed"},
    ],
)
def test_frontend_mixed_or_missing_validation_is_incomplete(
    validation: dict[str, str],
) -> None:
    turn = _expert_turn()
    turn["answer_provenance"]["validation"] = validation
    out = _run_node_provenance(turn)
    assert out["badges"][-2:] == ["自有大模型 · 已查账 · 校验未完成"] * 2
    text = out["provenanceTexts"][-1]
    assert "最终校验未完成" in text
    assert "最终校验通过" not in text
    assert "复核未通过" not in text


def test_frontend_business_fallback_is_distinct_from_validation_failure() -> None:
    turn = _expert_turn()
    turn["answer_provenance"]["final_disposition"] = "fallback"
    turn["answer_provenance"]["validation"] = _validation("passed")
    out = _run_node_provenance(turn)
    assert out["badges"][-2:] == ["自有大模型 · 查账兜底 · 业务降级"] * 2
    assert "复核未通过" not in out["badges"][-1]
    assert "最终校验通过" in out["provenanceTexts"][-1]


def test_frontend_tool_and_card_unused_reasons_are_safe_and_explicit() -> None:
    turn = _expert_turn()
    provenance = turn["answer_provenance"]
    tool_false = dict(provenance["tools"][0])
    tool_false.update(
        used_in_final_answer=False,
        adoption_basis="not_adopted",
        unused_reason="not_referenced_by_final_claims",
    )
    tool_unknown = dict(provenance["tools"][1])
    tool_unknown.update(
        used_in_final_answer="unknown",
        adoption_basis="adoption_unconfirmed",
        unused_reason="adoption_unconfirmed",
    )
    provenance["tools"] = [tool_false, tool_unknown]
    card_false = dict(provenance["knowledge_cards"][0])
    card_false.update(
        card_id="XJX-FALSE",
        used_in_final_answer=False,
        adoption_basis="not_adopted",
        unused_reason="not_referenced_by_final_claims",
    )
    card_unknown = dict(provenance["knowledge_cards"][0])
    card_unknown.update(
        card_id="XJX-UNKNOWN",
        used_in_final_answer="unknown",
        adoption_basis="adoption_unconfirmed",
        unused_reason="adoption_unconfirmed",
    )
    provenance["knowledge_cards"] = [card_false, card_unknown]
    out = _run_node_provenance(turn)
    text = out["provenanceTexts"][-1]
    for expected in (
        "工具结果未被最终回答引用",
        "工具结果采用情况待确认",
        "知识卡结果未被最终回答引用",
        "知识卡结果采用情况待确认",
    ):
        assert expected in text
    assert "not_referenced_by_final_claims" not in text
    assert "adoption_unconfirmed" not in text


def test_frontend_real_new_sku_exemption_key_keeps_business_label() -> None:
    turn = _expert_turn()
    action = turn["answer_provenance"]["claims"][-1]
    action["exemption_checks"] = {
        "new_sku_under_90_days": {"status": "pending", "evidence_refs": []}
    }
    out = _run_node_provenance(turn)
    text = out["provenanceTexts"][-1]
    assert "新品上市时长：待核" in text
    assert "豁免核验：待核" not in text
    assert "new_sku_under_90_days" not in text


def test_frontend_zero_tool_validation_failure_keeps_no_ledger_badge() -> None:
    turn = _zero_tool_turn()
    provenance = turn["answer_provenance"]
    provenance["final_disposition"] = "fallback"
    provenance["reason_codes"] = ["ungrounded_number"]
    provenance["validation"] = {
        "numbers": "failed",
        "role": "passed",
        "company_rules": "passed",
        "sources": "passed",
    }
    out = _run_node_provenance(turn)
    assert out["badges"][-2:] == ["自有大模型 · 本轮未查账 · 复核未通过"] * 2
    assert "查账兜底" not in out["badges"][-1]
    assert "最终校验未通过" in out["provenanceTexts"][-1]


def test_frontend_zero_tool_business_fallback_keeps_no_ledger_badge() -> None:
    turn = _zero_tool_turn()
    turn["answer_provenance"]["final_disposition"] = "fallback"
    out = _run_node_provenance(turn)
    assert out["badges"][-2:] == ["自有大模型 · 本轮未查账 · 业务降级"] * 2
    assert "查账兜底" not in out["badges"][-1]
    assert "最终校验通过" in out["provenanceTexts"][-1]
