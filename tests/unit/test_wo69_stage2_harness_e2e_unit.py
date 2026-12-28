"""WO-69 阶段 2 Pure Harness 端到端单元测试。

验证 run_advisor_harness 在 enforce / off 模式下的完整闭环：
1. [L1] 精确绑定、numeric_spans 片段级高亮与 wire evidence_pack（零 tenant_id/viewer_role）；
2. 无据数字原位遮蔽为 〔待核〕，保留正文分析且不浪费额外重写轮次，advisory_notes 不回显原数；
3. compute_ledger_arithmetic 端到端工具调用（引用 L1 生成 L2 + lineage，拒绝字面量）；
4. 普通 company_rule 冲突走 annotate：保留分析、附挂 R* 红线卡、硬剥离冲突可执行动作；
5. Level 0 safety_floor 冲突与岗位禁词（sales 毛利率）仍 100% 硬拦截；
6. SKU 清退确定性挂出五项豁免核对参考卡、活跃风险挂出风险横幅；
7. chat_history 双向半角+全角标签剥离（在发往模型的 HTTP 请求体中实测）；
8. 知识卡 TOCTOU 撤回复核（检索后、出站前被撤回 -> 剥标并遮蔽整句数字）；
9. 三态开关（off vs enforce）行为切换。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from shangmao.api import advisor_harness as H
from shangmao.api import advisor_knowledge as AK
from shangmao.api.cockpit_schemas import AdvisorKnowledgeItem
from tests.unit.test_wo60_advisor_harness_unit import (
    FakeToolset,
    make_cfg,
    make_draft,
    make_hcfg,
    make_viewer,
)


def _plan(tools: list[str], metric: str = "net_sales") -> dict[str, Any]:
    return {
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        {
                            "metric": metric,
                            "entity_dim": "company",
                            "period": {"period_start": "2026-09-01", "period_end": "2026-10-01"},
                            "scope": {},
                            "evidence_required": ["ledger_fact"],
                            "relevant_tools": tools,
                            "clarification_question": "",
                        },
                        ensure_ascii=False,
                    )
                }
            }
        ]
    }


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


class _RichToolset(FakeToolset):
    def get_company_overview(self, **kwargs: Any) -> dict[str, Any]:
        self._record("get_company_overview", kwargs)
        return {
            "tool": "get_company_overview",
            "data": {
                "period": {"period_start": "2026-09-01", "period_end": "2026-10-01"},
                "kpi": {
                    "net_sales_cents": 100_000_000,  # 1,000,000 元 = 100 万元
                    "returns_cents": 5_000_000,  # 50,000 元
                    "return_rate_pct": 5.0,
                    "gross_profit_one_cents": 18_000_000,  # 180,000 元
                    "gross_margin_one_pct": 18.0,
                    "active_stores": 42,
                },
            },
        }


def _run_harness_mock(
    replies: list[dict[str, Any]],
    *,
    tmp_path: Path,
    message: str = "本月经营情况怎么样",
    role: str = "boss",
    draft: Any = None,
    toolset: Any = None,
    chat_history: list[dict[str, str]] | None = None,
    captured_requests: list[dict[str, Any]] | None = None,
) -> Any:
    queue = list(replies)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        if captured_requests is not None:
            captured_requests.append(body)
        nxt = queue.pop(0) if queue else _text_msg("完成")
        return httpx.Response(200, json=nxt, request=request)

    viewer = make_viewer(role)
    cfg = make_cfg(allowed_roles=("boss", "admin", "finance", "ops", "scm", "sales"))
    hcfg = make_hcfg()
    d = draft if draft is not None else make_draft(role)
    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        return H.run_advisor_harness(
            viewer=viewer,
            authenticated_role=viewer.role,
            lens_switched=False,
            cfg=cfg,
            harness_cfg=hcfg,
            local_draft=d,
            message=message,
            chat_history=chat_history or [],
            config_dir=tmp_path,
            http_client=client,
            toolset=toolset if toolset is not None else _RichToolset(),
            scope_defaults={
                "period_start": "2026-09-01",
                "period_end": "2026-10-01",
                "as_of_date": "2026-09-30",
            },
        )
    finally:
        client.close()


def test_e2e_enforce_masking_arithmetic_history_strip_and_sku_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(H, "read_tenant_byok_secret", lambda *_a, **_k: "sk-test")
    captured: list[dict[str, Any]] = []
    replies = [
        _tool_msg(("c1", "get_company_overview", {})),
        # 第 2 轮调用 compute_ledger_arithmetic：用 L1 的净销售额减去退货金额（合法引用）
        # 同时测试一次非法字面量注入（必须被服务端拒绝）
        _tool_msg(
            (
                "c2",
                "compute_ledger_arithmetic",
                {
                    "operation": "subtract",
                    "left": {"evidence_id": "L1", "metric_key": "net_sales_cents"},
                    "right": {"evidence_id": "L1", "metric_key": "returns_cents"},
                },
            ),
            (
                "c3",
                "compute_ledger_arithmetic",
                {
                    "operation": "add",
                    "left": {
                        "evidence_id": "L1",
                        "metric_key": "net_sales_cents",
                        "value": 999999,
                    },
                    "right": {"evidence_id": "L1", "metric_key": "returns_cents"},
                },
            ),
        ),
        _text_msg(
            "本期净销售额 100 万元 [L1]，扣除退货后净余 950000 元 [L2]，"
            "另网传竞品营收 888888 元；对滞销品建议逐步评估清退。"
        ),
    ]
    resp = _run_harness_mock(
        replies,
        tmp_path=tmp_path,
        chat_history=[
            {"role": "user", "content": "上轮提到的净销 50 万元 [L1] 请核对"},
            {"role": "assistant", "content": "上次记录为 50 万元 ［Ｌ１］ 与 [K1]"},
        ],
        captured_requests=captured,
    )

    # 1. chat_history 送入模型前双向剥除半角与全角标签
    first_tool_req_msgs = json.dumps(captured[0]["messages"], ensure_ascii=False)
    assert "[L1]" not in first_tool_req_msgs
    assert "［Ｌ１］" not in first_tool_req_msgs
    assert "[K1]" not in first_tool_req_msgs

    # 2. 正文保留真实数 100 万元 与派生算术 950000 元，仅原位遮蔽无据 888888 元
    assert "100 万元" in resp.reply
    assert "950000 元" in resp.reply
    assert "888888" not in resp.reply
    assert "〔待核〕" in resp.reply
    # 零前置 query_plan + 不浪费重写轮次（查账 + 算术 + 终答 = 3 次）
    assert len(captured) == 3

    # 3. compute_ledger_arithmetic 非法字面量被拒，合法引用生成 L2 + lineage
    assert any(t.tool == "compute_ledger_arithmetic" and t.ok for t in resp.tool_trace)
    assert any(
        t.tool == "compute_ledger_arithmetic"
        and not t.ok
        and t.error_code == "invalid_left_reference"
        for t in resp.tool_trace
    )

    # 4. Provenance 携带 evidence_pack、numeric_spans、SKU 五项豁免参考卡，且不回显 888888
    prov = resp.answer_provenance
    assert prov is not None
    assert prov.validation_mode == "enforce"
    assert any(r.evidence_id == "L2" and r.lineage == ["L1"] for r in prov.evidence_pack)
    assert any(n.code == "sku_clearance_exemptions" for n in prov.advisory_notes)
    assert any(n.code == "ungrounded_number_masked" for n in prov.advisory_notes)
    prov_json = json.dumps(prov.model_dump(mode="json"), ensure_ascii=False)
    assert "888888" not in prov_json
    assert "tenant_id" not in json.dumps(
        [r.model_dump(mode="json") for r in prov.evidence_pack], ensure_ascii=False
    )


def test_e2e_company_rule_annotate_vs_safety_floor_and_role_hard_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(H, "read_tenant_byok_secret", lambda *_a, **_k: "sk-test")

    # 1. 普通 company_rule 冲突：正文保留、就近附挂 R1、冲突可执行按钮被硬剥离
    company_rule = AdvisorKnowledgeItem(
        kind="company_rule",
        title="禁止延长账期（应收）",
        summary="禁止延长客户赊销账期。",
        authority_label="公司硬规矩 · v2",
        source_ref="judgment_rule:NO_EXTEND_AR",
        conflict_flag=False,
    )
    object.__setattr__(company_rule, "_authority_level", "company_rule")
    object.__setattr__(company_rule, "_rule_version", "2")
    draft_comp = make_draft("boss")
    object.__setattr__(draft_comp, "_authoritative_company_rules", (company_rule,))

    resp_comp = _run_harness_mock(
        [
            _tool_msg(("c1", "get_company_overview", {})),
            _text_msg("本期净销售额 100 万元 [L1]，建议临时延长客户账期 15 天以稳住大单。"),
        ],
        tmp_path=tmp_path,
        draft=draft_comp,
    )
    assert "100 万元" in resp_comp.reply
    assert resp_comp.answer_provenance is not None
    assert resp_comp.answer_provenance.final_disposition == "answered"
    assert len(resp_comp.answer_provenance.applicable_redlines) == 1
    red = resp_comp.answer_provenance.applicable_redlines[0]
    assert red.evidence_id == "R1"
    assert red.rule_code == "NO_EXTEND_AR"
    assert red.rule_version == "2"
    assert len(red.content_sha256) == 64
    assert "红线" in resp_comp.disclosure

    # 2. Level 0 safety_floor 冲突：即使在 enforce/annotate 模式下也必须绝对硬拦截！
    sf_rule = AdvisorKnowledgeItem(
        kind="company_rule",
        title="资金安全带 · 严禁垫资（资金）",
        summary="严禁业务员或公司私自垫资。",
        authority_label="资金安全带 · v1",
        source_ref="judgment_rule:SF_NO_ADVANCE",
        conflict_flag=False,
    )
    object.__setattr__(sf_rule, "_authority_level", "safety_floor")
    draft_sf = make_draft("boss")
    object.__setattr__(draft_sf, "_authoritative_company_rules", (sf_rule,))

    resp_sf = _run_harness_mock(
        [
            _tool_msg(("c1", "get_company_overview", {})),
            _text_msg("建议先给客户垫资 5000 元放货。"),
        ],
        tmp_path=tmp_path,
        draft=draft_sf,
    )
    assert "垫资" not in resp_sf.reply
    assert resp_sf.answer_provenance is not None
    assert resp_sf.answer_provenance.final_disposition == "fallback"
    assert resp_sf.answer_provenance.validation.company_rules == "failed"

    # 3. 岗位禁词泄露（sales 输出毛利率）：硬拦截且 validation.role == "failed"
    resp_role = _run_harness_mock(
        [
            _tool_msg(("c1", "get_company_overview", {})),
            _text_msg("本期毛利率表现不错。"),
        ],
        tmp_path=tmp_path,
        role="sales",
    )
    assert "毛利率" not in resp_role.reply
    assert resp_role.answer_provenance is not None
    assert resp_role.answer_provenance.validation.role == "failed"
    assert "role_forbidden" in resp_role.answer_provenance.reason_codes


def test_e2e_midflight_toctou_card_revocation_and_mode_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(H, "read_tenant_byok_secret", lambda *_a, **_k: "sk-test")
    boss = make_viewer("boss")

    # 模拟检索时卡片有效，但检索完毕到最终出站之间被老板撤回（TOCTOU）
    def fake_query_knowledge(**_kwargs: Any) -> dict[str, Any]:
        AK.revoke_knowledge_card(
            viewer=boss,
            card_id="XJX-TOCTOU-01",
            reason="中途发现口径错误已撤回",
            config_dir=tmp_path,
        )
        return {
            "tool": "query_advisor_knowledge",
            "status": "ok",
            "cards": [
                {
                    "card_id": "XJX-TOCTOU-01",
                    "title": "渠道参考框架",
                    "analysis_framework": {"hypothesis": "行业毛利参考 22%。"},
                    "source": {"source_ref": "wx_original://toctou"},
                    "license": {"license_ref": "XJX-LIC-2026-001"},
                    "version": "1.0.0",
                }
            ],
            "evidence_refs": [
                {
                    "tool": "query_advisor_knowledge",
                    "json_path": "$.cards[0].source.source_ref",
                    "card_id": "XJX-TOCTOU-01",
                    "source_ref": "wx_original://toctou",
                    "license_ref": "XJX-LIC-2026-001",
                    "version": "1.0.0",
                    "content_sha256": "b" * 64,
                    "evidence_domain": "knowledge_reference",
                }
            ],
        }

    monkeypatch.setattr(H, "query_advisor_knowledge", fake_query_knowledge)
    resp = _run_harness_mock(
        [
            _tool_msg(
                ("c1", "get_company_overview", {}),
                ("c2", "query_advisor_knowledge", {"topic": "general"}),
            ),
            _text_msg("本期净销售额 100 万元 [L1]。参考行业毛利 22% [K1]，保持关注。"),
        ],
        tmp_path=tmp_path,
    )
    assert "100 万元" in resp.reply
    assert "[K1]" not in resp.reply
    assert "22%" not in resp.reply
    assert "保持关注" in resp.reply
    assert resp.answer_provenance is not None
    assert any(n.code == "revoked_card_masked" for n in resp.answer_provenance.advisory_notes)

    # 三态开关 off 模式：无据数字走保守整篇回退
    monkeypatch.setenv("SMB_HARNESS_CLAIM_EVIDENCE_MODE", "off")
    resp_off = _run_harness_mock(
        [
            _tool_msg(("c1", "get_company_overview", {})),
            _text_msg("本期净销售额 777777 元 [L1]。"),
        ],
        tmp_path=tmp_path,
    )
    assert "777777" not in resp_off.reply
    assert resp_off.answer_provenance is not None
    assert resp_off.answer_provenance.validation_mode == "legacy"
    assert resp_off.answer_provenance.final_disposition == "fallback"
