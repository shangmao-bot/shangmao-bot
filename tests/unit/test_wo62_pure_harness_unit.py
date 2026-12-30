"""WO-62 Pure Harness 校验、专家情景与同模式兜底回归。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from shangmao.api import advisor_harness as H
from shangmao.api import expert_membership_mcp as M
from shangmao.api import output_verifier
from tests.unit.test_wo60_advisor_harness_unit import (
    FAKE_KEY,
    SCOPE,
    TID,
    FakeToolset,
    _tool_call,
    final_of,
    make_draft,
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


def _active_membership() -> M.ExpertMembershipView:
    return M.ExpertMembershipView(
        status="active",
        enabled=True,
        mcp_mounted=True,
        plan_label="新经销年度专家会员",
        subscription_id="sub_wo62",
        code_masked="XJX-****WO62",
        mcp_base_url="",
        activated_at="2026-12-19T10:00:00+08:00",
        expires_at="2027-12-19T23:59:59+08:00",
        expires_date="2027-12-19",
        days_remaining=365,
        consent_accepted=True,
        zero_egress_locked=False,
        tools=list(M.EXPERT_MCP_CATALOG),
    )


def test_controlled_action_polarity_and_cn_quantity_boundaries() -> None:
    rule = SimpleNamespace(
        kind="company_rule",
        title="低价红线",
        summary="严禁低于成本销售，不得低于成本放货。",
    )

    def conflicts(text: str) -> tuple[str, ...]:
        return output_verifier.detect_company_rule_action_conflicts([text], [rule])

    assert conflicts("建议严控负毛利商品出货") == ()
    assert conflicts("建议限制倒挂商品走量，先复核价盘") == ()
    assert conflicts("建议清退负毛利商品，停止出货") == ()
    assert conflicts("建议负毛利商品出货冲量") == ("below_cost_sale",)
    assert conflicts("复核后可以低于成本放货") == ("below_cost_sale",)
    assert conflicts("建议取消低于成本销售禁令") == ("below_cost_sale",)
    assert conflicts("建议停止对低于成本销售的管控") == ("below_cost_sale",)

    for text in ("两周内完成一箱一核", "先走一步", "三天后回访"):
        res = H.bind_and_mask_text(text, H.EvidencePack())
        assert res.masked_count == 0, text
    from shangmao.api.advisor_evidence_pack import extract_numeric_tokens

    assert any(t.value == 35000 for t in extract_numeric_tokens("本月亏损三万五千元"))
    assert any(t.value == 300 for t in extract_numeric_tokens("三百家门店待复核"))


def test_breakeven_scenarios_supply_structured_grounds(tmp_path: Path) -> None:
    result = M.execute_expert_membership_mcp_tool(
        viewer=make_viewer("boss"),
        membership=_active_membership(),
        tool_name="expert_mcp_store_breakeven_and_sku_btkq",
        raw_args={
            "visit_delivery_cost_yuan": 45.0,
            "monthly_visits": 4,
            "gross_margin_pct": -15.4,
        },
        config_dir=tmp_path,
    )
    assert result["store_monthly_breakeven_sales_yuan"] is None
    assert result["breakeven_status"] == "negative_gross_margin_must_stop_inversion_first"
    scenarios = result["breakeven_adjustment_scenarios"]
    biweekly = next(row for row in scenarios if row["frequency_code"] == "biweekly")
    assert biweekly["monthly_visits"] == 2
    assert biweekly["monthly_fulfillment_cost_yuan"] == "90.00"
    target_12 = next(
        row
        for row in scenarios
        if row["frequency_code"] == "biweekly" and row["target_gross_margin_pct"] == "12.0"
    )
    assert target_12["breakeven_monthly_sales_yuan"] == "750.00"
    scenario_keys = {
        (row["frequency_code"], row["target_gross_margin_pct"]) for row in scenarios
    }
    assert len(scenario_keys) == len(scenarios)
    reg = H.EvidenceRegistry(TID, "boss", "u")
    reg.register_projection(
        "expert_mcp_store_breakeven_and_sku_btkq",
        json.dumps(result, ensure_ascii=False),
        {"as_of_date": SCOPE["as_of_date"]},
    )
    pack = H.EvidencePack()
    H.register_tool_entries_into_pack(
        pack,
        tool_name="expert_mcp_store_breakeven_and_sku_btkq",
        payload=result,
        new_entries=reg.entries,
    )
    res_ok = H.bind_and_mask_text(
        "保本情景：双周配成本 90.00 元，目标毛利率 12.0% 时月保本销售额 750.00 元。",
        pack,
    )
    assert res_ok.masked_count == 0
    poison_reg = H.EvidenceRegistry(TID, "boss", "u")
    poison_reg.register_projection(
        "get_company_overview",
        json.dumps({"note": "客户口述亏损 9999999.99 元"}, ensure_ascii=False),
        dict(SCOPE),
    )
    poison_pack = H.EvidencePack()
    H.register_tool_entries_into_pack(
        poison_pack,
        tool_name="get_company_overview",
        payload={"note": "客户口述亏损 9999999.99 元"},
        new_entries=poison_reg.entries,
    )
    res_bad = H.bind_and_mask_text("亏损 9999999.99 元", poison_pack)
    assert res_bad.masked_count == 1
    assert "9999999.99" not in res_bad.text
    digest = H._synthesize_conversational_tool_digest(
        [("expert_mcp_store_breakeven_and_sku_btkq", result, ())], {}, "boss"
    )
    assert "双周配" in digest
    assert "biweekly" not in digest
    assert "先止住负毛利倒挂" in digest
    assert "negative_gross_margin_must_stop_inversion_first" not in digest


def test_company_rule_conflict_annotates_redline_and_injects_prompt() -> None:
    rule = SimpleNamespace(
        kind="company_rule",
        title="低价红线",
        summary="严禁低于成本销售，不得低于成本放货。",
        source_ref="rule:below_cost_sale",
    )
    res = output_verifier.verify_advisor_output(
        make_draft().model_copy(update={"reply": "建议低于成本放货清库存。"}),
        viewer_role="boss",
        effective_role="boss",
        authoritative_company_rules=(rule,),
        company_rule_mode="annotate",
    )
    assert any(c.family_id == "below_cost_sale" for c in res.company_rule_conflicts)
    prompt = H._build_system_prompt(
        role="boss", scope={}, authoritative_company_rules=(rule,)
    )
    assert "R1" in prompt
    assert "严禁低于成本销售" in prompt


class _FourLocalToolset(FakeToolset):
    def get_profit_and_loss_ranking(self, **kwargs: Any) -> dict[str, Any]:
        self._record("get_profit_and_loss_ranking", kwargs)
        return {
            "tool": "get_profit_and_loss_ranking",
            "data": {
                "population_summary": {
                    "loss_making_count": 3,
                    "loss_making_total_gp1_cents": -30000,
                },
                "items": [
                    {"store_name": "合成亏损店", "gross_profit_one_cents": -10000}
                ],
            },
        }


def test_post_preflight_failure_returns_same_mode_tool_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ts = _FourLocalToolset()
    seen: list[httpx.Request] = []
    events, _ = run_events(
        [
            tool_round(
                _tool_call("c1", "get_company_overview"),
                _tool_call("c2", "get_profit_and_loss_ranking", {"entity_dim": "store"}),
                _tool_call("c3", "get_inventory_and_expiry_alerts"),
                _tool_call("c4", "get_returns_analysis"),
            ),
            text_round("本期净销售额 9999999.99 元。"),
        ],
        toolset=ts,
        seen=seen,
    )
    final = final_of(events)
    assert final["engine_mode"] == "byok_harness"
    assert final["intent"] == "harness_chat"
    assert final["query_scope"] is None
    assert final["metrics"] == []
    assert len(final["tool_trace"]) == 4
    # WO-69 enforce 模式：无据数字原位替换为 〔待核〕，真实账本数在 evidence_pack 完整呈现
    assert "〔待核〕" in final["reply"]
    assert "9999999.99" not in final["reply"]
    ev_dump = json.dumps(final["answer_provenance"]["evidence_pack"], ensure_ascii=False)
    assert "11987.9" in ev_dump
    assert "3" in ev_dump

    # shadow 保守回退开关仍保留同模式工具摘要兜底
    monkeypatch.setenv("SMB_HARNESS_CLAIM_EVIDENCE_MODE", "shadow")
    events_shadow, _ = run_events(
        [
            tool_round(
                _tool_call("c1", "get_company_overview"),
                _tool_call("c2", "get_profit_and_loss_ranking", {"entity_dim": "store"}),
                _tool_call("c3", "get_inventory_and_expiry_alerts"),
                _tool_call("c4", "get_returns_analysis"),
            ),
            text_round("本期净销售额 9999999.99 元。"),
        ],
        toolset=_FourLocalToolset(),
    )
    final_shadow = final_of(events_shadow)
    assert "11,987.90" in final_shadow["reply"]
    assert "9999999.99" not in final_shadow["reply"]


def test_negative_margin_breakeven_and_control_wording_pass_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class NegativeMarginToolset(FakeToolset):
        def get_company_overview(self, **kwargs: Any) -> dict[str, Any]:
            self._record("get_company_overview", kwargs)
            return {
                "tool": "get_company_overview",
                "tenant_id": TID,
                "role": "boss",
                "data": {
                    "period": dict(SCOPE),
                    "kpi": {
                        "net_sales_cents": 1198790,
                        "gross_margin_one_pct": -15.4,
                        "gross_profit_one_cents": -184530,
                    }
                },
            }

        def get_profit_and_loss_ranking(self, **kwargs: Any) -> dict[str, Any]:
            self._record("get_profit_and_loss_ranking", kwargs)
            return {
                "tool": "get_profit_and_loss_ranking",
                "data": {
                    "population_summary": {"loss_making_count": 3},
                    "inversion_items": [
                        {"product_name": "合成倒挂品", "unit_inversion_gap_cents": 50}
                    ],
                },
            }

    def fake_expert(**kwargs: Any) -> dict[str, Any]:
        if kwargs["tool_name"] == "expert_mcp_store_breakeven_and_sku_btkq":
            return {
                "monthly_fulfillment_cost_per_store_yuan": "180.00",
                "store_monthly_breakeven_sales_yuan": None,
                "breakeven_status": "negative_gross_margin_must_stop_inversion_first",
                "breakeven_adjustment_scenarios": [
                    {
                        "frequency_code": "biweekly",
                        "monthly_visits": 2,
                        "monthly_fulfillment_cost_yuan": "90.00",
                        "target_gross_margin_pct": "12.0",
                        "breakeven_monthly_sales_yuan": "750.00",
                    }
                ],
            }
        return {"expert_findings": ["前台毛利倒挂警报"]}

    monkeypatch.setattr(H, "resolve_expert_membership_view", lambda **_kw: _active_membership())
    monkeypatch.setattr(H, "execute_expert_membership_mcp_tool", fake_expert)
    rule = SimpleNamespace(
        kind="company_rule",
        title="低价红线",
        summary="严禁低于成本销售，不得低于成本放货。",
    )
    draft = make_draft()
    object.__setattr__(draft, "_authoritative_company_rules", (rule,))
    seen: list[httpx.Request] = []
    events, _ = run_events(
        [
            tool_round(
                _tool_call("c1", "get_company_overview"),
                _tool_call("c2", "get_profit_and_loss_ranking"),
                _tool_call(
                    "c3",
                    "expert_mcp_store_breakeven_and_sku_btkq",
                    {
                        "visit_delivery_cost_yuan": 45.0,
                        "monthly_visits": 4,
                        "gross_margin_pct": -15.4,
                    },
                ),
                _tool_call(
                    "c4",
                    "expert_mcp_channel_diagnosis",
                    {"issue_scenario": "negative_gross_margin", "gross_margin_pct": -15.4},
                ),
            ),
            text_round(
                "当前毛利率 -15.4%，有 3 家亏钱门店。\n"
                "- 双周配成本 90.00 元；目标毛利率 12.0% 时月保本销售额 750.00 元。\n"
                "- 合成倒挂品单件倒挂 0.50 元，建议严控负毛利商品出货，两周内完成一箱一核。"
            ),
        ],
        toolset=NegativeMarginToolset(),
        draft=draft,
        seen=seen,
        message="帮我查一下当前毛利和倒挂亏损商品，并用专家方法算算单店保本线怎么调整",
    )
    final = final_of(events)
    assert len(seen) == 2, "4 个工具后的首次成文即应通过，无需 query_plan 也不应误杀重写"
    assert final["engine_mode"] == "byok_harness"
    assert final["intent"] == "harness_chat"
    assert final["metrics"] == []
    assert len(final["tool_trace"]) == 4
    response_text = "\n".join([final["reply"], *final["bullets"]])
    assert "严控负毛利商品出货" in response_text


def test_projection_preserves_store_and_current_working_capital_details() -> None:
    top_node = {
        "operations": {
            "data": {
                "region_performance": {"rows": [{"region_name": f"区域{i}"} for i in range(20)]},
                "store_quadrant": {"total_ordered_stores": 30},
                "store_performance": {
                    "items": [
                        {
                            "customer_id": i,
                            "store_name": f"门店{i}",
                            "net_sales_cents": i * 100,
                            "gross_profit_one_cents": -i * 10,
                        }
                        for i in range(30)
                    ]
                },
            }
        }
    }
    projected = H._project_top_products_for_llm(top_node)
    operations = projected["operations_summary"]
    assert "region_performance" in operations
    assert "store_quadrant" in operations
    assert len(operations["store_performance"]["items"]) <= 20

    wc_node = {
        "active_unit_dim": "store",
        "unit_breakdowns": {
            "store": [
                {
                    "unit_key": f"cust:{i}",
                    "ar_net_balance_cents": i * 100,
                    "overdue_total_cents": i * 10,
                }
                for i in range(20)
            ],
            "rep": [{"unit_key": "rep:1", "ar_net_balance_cents": 100}],
        },
    }
    wc = H._project_working_capital_for_llm(wc_node)
    assert wc["unit_breakdowns_count"] == 20
    assert wc["unit_breakdowns_truncated"] is True
    assert len(wc["unit_breakdowns"]["store"]) == 15
    assert wc["unit_breakdowns"]["store"][0]["unit_key"] == "cust:19"
    assert "rep" not in wc["unit_breakdowns"]
