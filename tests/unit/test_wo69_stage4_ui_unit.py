"""WO-69 Stage 4：纯 DOM 前端渲染单元测试（证据包 / 数值内联标注 / 红线 / 无规划兼容）。"""

from __future__ import annotations

import json
import shutil
import subprocess
from typing import Any

import pytest

from tests.unit.test_wo60_advisor_harness_unit import _FRONTEND_JS, COCKPIT_STATIC

pytestmark = pytest.mark.unit


def _run_node_wo69(turn: dict[str, Any]) -> dict[str, Any]:
    node = shutil.which("node")
    if not node:
        pytest.fail("WO-69 前端 Node VM 测试要求本机安装 node")

    fields = (
        f"query_scope: scope, tool_trace: {json.dumps(turn.get('tool_trace', []))},\n"
        f"  claims: {json.dumps(turn.get('response_claims', []))},\n"
        f"  query_plan: {json.dumps(turn.get('query_plan'))},\n"
        f"  answer_provenance: {json.dumps(turn['answer_provenance'], ensure_ascii=False)},"
    )
    script = _FRONTEND_JS.replace("query_scope: scope, tool_trace: trace,", fields, 1)
    script = script.replace(
        "reply: '本期净销售 ¥11,987.90。',",
        f"reply: {json.dumps(turn.get('reply', ''), ensure_ascii=False)},",
        1,
    )
    disc_json = json.dumps(turn.get("disclosure", "自有大模型智能工具查账"), ensure_ascii=False)
    script = script.replace(
        "doc_refs: [], actions: [], suggestions: [], disclosure: '自有大模型智能工具查账',",
        f"doc_refs: [], actions: [], suggestions: [], disclosure: {disc_json},",
        1,
    )
    script = script.replace(
        "    readerCancelCount,\n",
        "    numSpans: findAll(bodyEl, (n) =>\n"
        "      String(n.className || '').indexOf('zk-num-span') >= 0\n"
        "    ).map((n) => ({ cls: n.className, text: n.textContent, title: n.title || '' })),\n"
        "    advisoryTexts: findAll(bodyEl, (n) =>\n"
        "      String(n.className || '').indexOf('zk-advisory-item') >= 0\n"
        "    ).map((n) => collectText(n).join(' | ')),\n"
        "    redlineTexts: findAll(bodyEl, (n) =>\n"
        "      String(n.className || '').indexOf('zk-redline-box') >= 0\n"
        "    ).map((n) => collectText(n).join(' | ')),\n"
        "    evPackTexts: findAll(bodyEl, (n) =>\n"
        "      String(n.className || '').indexOf('zk-ev-pack') >= 0\n"
        "    ).map((n) => collectText(n).join(' | ')),\n"
        "    provenanceTexts: findAll(bodyEl, (n) =>\n"
        "      String(n.className || '').indexOf('zk-provenance-box') >= 0\n"
        "    ).map((n) => collectText(n).join(' | ')),\n"
        "    bubbleTexts: findAll(bodyEl, (n) =>\n"
        "      String(n.className || '').indexOf('zk-bubble-bot') >= 0\n"
        "    ).slice(-1).map((n) => collectText(n).join(' | ')),\n"
        "    readerCancelCount,\n",
        1,
    )
    script = script.replace("__JS_PATH__", json.dumps(str(COCKPIT_STATIC / "ai_advisor.js")))
    script = script.replace("__MODE__", json.dumps("on"))
    proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"STDOUT={proc.stdout}\nSTDERR={proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_wo69_frontend_renders_evidence_pack_spans_redlines_without_query_plan() -> None:
    reply = "本期净销售额 11,987.90 元 [L1]，未核估算约 〔待核〕。"
    v_start = reply.index("11,987.90")
    v_end = v_start + len("11,987.90")
    m_start = reply.index("〔待核〕")
    m_end = m_start + len("〔待核〕")
    turn: dict[str, Any] = {
        "reply": reply,
        "disclosure": "自有大模型智能工具查账",
        "query_plan": None,
        "tool_trace": [
            {
                "tool": "get_company_overview",
                "label": "经营全貌",
                "ok": True,
                "duration_ms": 42,
                "args": {},
                "summary": "返回 1 组数据",
            }
        ],
        "answer_provenance": {
            "execution_status": "tools_executed",
            "final_disposition": "answered",
            "validation_mode": "enforce",
            "reason_codes": [
                "ungrounded_number_masked",
                "ledger_first_required",
                "revoked_card_masked",
            ],
            "validation": {
                "numbers": "passed",
                "role": "passed",
                "company_rules": "passed",
                "sources": "passed",
            },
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
                "executed": True,
                "used_in_final_answer": True,
                "validation_status": "passed",
            },
            "tools": [],
            "knowledge_cards": [],
            "claims": [],
            "numeric_spans": [
                {
                    "text": "11,987.90",
                    "start": v_start,
                    "end": v_end,
                    "status": "verified",
                    "evidence_id": "L1",
                    "note": "账本净销售额",
                },
                {
                    "text": "〔待核〕",
                    "start": m_start,
                    "end": m_end,
                    "status": "masked",
                    "evidence_id": "",
                    "note": "原位替换为待核",
                },
            ],
            "applicable_redlines": [
                {
                    "evidence_id": "R1",
                    "rule_id": "rule-credit-stop",
                    "title": "超期欠款客户不得直接断供",
                    "summary": "须先走分管审批再调整授信",
                    "authority_level": "company_rule",
                    "rule_version": "2",
                    "stripped_actions_count": 1,
                }
            ],
            "advisory_notes": [
                {
                    "kind": "ungrounded_number_masked",
                    "severity": "warning",
                    "message": "回答中有 1 处未核对数值已原位替换为〔待核〕",
                },
                {
                    "kind": "sku_clearance_exemptions",
                    "severity": "info",
                    "message": "执行清品前建议人工复核：品牌必配、90天新品保护等豁免项",
                },
            ],
            "evidence_pack": [
                {
                    "evidence_id": "L1",
                    "kind": "ledger_fact",
                    "source_tool": "get_company_overview",
                    "source_ref": "$.data.kpi",
                    "period": "2026-09-01~2026-09-30",
                    "completeness": "partial",
                    "pending_reason": "临期批次口径待补采",
                    "status": "active",
                    "summary": "全公司经营概览",
                    "lineage": ["L0"],
                    "key_values": [
                        {
                            "metric_key": "net_sales_yuan",
                            "metric_label": "净销售额",
                            "value": "11987.90",
                            "unit": "yuan",
                            "display_forms": ["11,987.90 元"],
                            "completeness": "verified",
                        },
                        {
                            "metric_key": "expiry_loss_yuan",
                            "metric_label": "临期损耗",
                            "value": None,
                            "unit": "yuan",
                            "completeness": "pending",
                            "pending_reason": "批次未采集",
                        },
                    ],
                },
                {
                    "evidence_id": "K1",
                    "kind": "knowledge_card",
                    "source_tool": "query_advisor_knowledge",
                    "source_ref": "wx_original://synth",
                    "version": "2026.2",
                    "completeness": "verified",
                    "status": "active",
                    "citation_restricted": True,
                    "summary": "合成授权知识卡",
                    "key_values": [],
                },
            ],
        },
    }

    out = _run_node_wo69(turn)
    assert out["numSpans"], out
    statuses = {(sp["text"], sp["cls"]) for sp in out["numSpans"]}
    assert ("11,987.90", "zk-num-span is-verified") in statuses
    assert ("〔待核〕", "zk-num-span is-masked") in statuses

    redline_text = " | ".join(out["redlineTexts"])
    assert "R1 · 公司红线提醒" in redline_text
    assert "超期欠款客户不得直接断供（v2）" in redline_text
    assert "已按公司红线自动移除 1 项冲突可执行动作" in redline_text

    adv_text = " | ".join(out["advisoryTexts"])
    assert "核查提示" in adv_text
    assert "参考清单" in adv_text
    assert "已原位替换为〔待核〕" in adv_text

    ev_text = " | ".join(out["evPackTexts"])
    assert "确定性证据包（2 条）" in ev_text
    assert "L1" in ev_text
    assert "账本证据" in ev_text
    assert "净销售额：11,987.90 元" in ev_text
    assert "临期损耗：待核（批次未采集）" in ev_text
    assert "仅内部参考 · 勿外传" in ev_text
    assert "血缘：L0" in ev_text

    prov_text = " | ".join(out["provenanceTexts"])
    assert "查询计划" not in prov_text
    assert "未核对数值已原位替换为待核" in prov_text
    assert "需先查本机账本再调用专家诊断" in prov_text
    assert "已撤回知识卡引用已移除并遮蔽数值" in prov_text
    for raw_code in (
        "ungrounded_number_masked",
        "ledger_first_required",
        "revoked_card_masked",
    ):
        assert raw_code not in prov_text


def test_wo69_frontend_js_has_zero_innerhtml_and_emoji_span_guard() -> None:
    js_src = (COCKPIT_STATIC / "ai_advisor.js").read_text(encoding="utf-8")
    for idx, line in enumerate(js_src.splitlines(), start=1):
        stripped = line.strip()
        if stripped.startswith("//") or stripped.startswith("/*") or stripped.startswith("*"):
            continue
        assert "innerHTML" not in line, f"禁止 innerHTML：ai_advisor.js:{idx}"

    # Verify UTF-16 astral emoji prefix does not cause garbled slice when Python offset differs
    reply = "🚨本期净销售额 11,987.90 元。"
    turn: dict[str, Any] = {
        "reply": reply,
        "query_plan": None,
        "tool_trace": [],
        "answer_provenance": {
            "execution_status": "no_tools_executed",
            "final_disposition": "answered",
            "reason_codes": [],
            "validation": {
                "numbers": "passed",
                "role": "passed",
                "company_rules": "passed",
                "sources": "passed",
            },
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
            "claims": [],
            "numeric_spans": [
                {
                    "text": "11,987.90",
                    "start": reply.index("11,987.90"),
                    "end": reply.index("11,987.90") + len("11,987.90"),
                    "status": "verified",
                    "evidence_id": "L1",
                    "note": "",
                }
            ],
        },
    }
    out = _run_node_wo69(turn)
    assert "11,987.90" in out["bubbleTexts"][-1]
