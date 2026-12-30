"""WO-63 Task 3：字段级数字证据、历史隔离与投影边界单元测试。"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
import pytest

from shangmao.api import advisor_harness as H
from tests.unit.test_wo60_advisor_harness_unit import (
    FAKE_KEY,
    SCOPE,
    FakeToolset,
    _tool_call,
    final_of,
    run_events,
    text_round,
    tool_round,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _fake_byok_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(H, "read_tenant_byok_secret", lambda tid, config_dir=None: FAKE_KEY)
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)


class _PayloadToolset(FakeToolset):
    def __init__(self, tool: str, payload: dict[str, Any]) -> None:
        super().__init__()
        self.tool = tool
        self.payload = payload

    def _record(self, name: str, kwargs: dict[str, Any]) -> None:
        super()._record(name, kwargs)

    def get_company_overview(self, **kwargs: Any) -> dict[str, Any]:
        self._record("get_company_overview", kwargs)
        if self.tool != "get_company_overview":
            return super().get_company_overview(**kwargs)
        return json.loads(json.dumps(self.payload))

    def get_inventory_and_expiry_alerts(self, **kwargs: Any) -> dict[str, Any]:
        self._record("get_inventory_and_expiry_alerts", kwargs)
        if self.tool != "get_inventory_and_expiry_alerts":
            return super().get_inventory_and_expiry_alerts(**kwargs)
        return json.loads(json.dumps(self.payload))

    def compare_periods_or_entities(self, **kwargs: Any) -> dict[str, Any]:
        self._record("compare_periods_or_entities", kwargs)
        return json.loads(json.dumps(self.payload))

    def get_profit_and_loss_ranking(self, **kwargs: Any) -> dict[str, Any]:
        self._record("get_profit_and_loss_ranking", kwargs)
        return json.loads(json.dumps(self.payload))


def _overview_payload(**kpi: Any) -> dict[str, Any]:
    return {"tool": "get_company_overview", "data": {"kpi": kpi}}


def _run_single_tool(
    tool: str,
    payload: dict[str, Any],
    replies: list[dict[str, Any]],
    *,
    args: dict[str, Any] | None = None,
    message: str = "请核对本期经营数字",
    chat_history: Any = (),
) -> tuple[dict[str, Any], list[httpx.Request]]:
    seen: list[httpx.Request] = []
    events, _ = run_events(
        [tool_round(_tool_call("evidence-call", tool, args or {})), *replies],
        toolset=_PayloadToolset(tool, payload),
        message=message,
        chat_history=chat_history,
        seen=seen,
    )
    return final_of(events), seen


def _pack_from_reg(
    reg: H.EvidenceRegistry,
    *,
    baseline_periods: frozenset[tuple[str, str]] = frozenset(),
) -> H.EvidencePack:
    pack = H.EvidencePack()
    by_tool: dict[str, list[Any]] = {}
    for entry in reg.entries:
        by_tool.setdefault(entry.tool, []).append(entry)
    for tname, entries in by_tool.items():
        H.register_tool_entries_into_pack(
            pack,
            tool_name=tname,
            new_entries=entries,
            payload={},
            baseline_periods=baseline_periods,
        )
    return pack


def test_pct_is_already_percent_and_never_multiplied_by_100() -> None:
    payload = _overview_payload(return_rate_pct=0.6, order_count=37)
    bad, _ = _run_single_tool(
        "get_company_overview",
        payload,
        [text_round("本期退货率 60%。")],
    )
    assert "60%" not in bad["reply"]
    assert "〔待核〕" in bad["reply"]

    good, seen = _run_single_tool(
        "get_company_overview",
        payload,
        [text_round("本期退货率 0.6%，订单 37 单。")],
    )
    assert good["reply"] == "本期退货率 0.6%，订单 37 单。"
    assert len(seen) == 2


def test_same_value_in_another_field_cannot_prove_expiry_gap() -> None:
    payload = {
        "tool": "get_inventory_and_expiry_alerts",
        "as_of_date": SCOPE["as_of_date"],
        "expiry_coverage": {
            "missing_expiry_rows": 864,
            "total_rows": 2407,
            "covered_rows": 1543,
            "status": "partial",
        },
        "procurement": {"data": {"stock_items_total_count": 1543}},
    }
    final, _ = _run_single_tool(
        "get_inventory_and_expiry_alerts",
        payload,
        [text_round("864 行未维护效期，效期缺口 1543 行。")],
    )
    assert "864" in final["reply"]
    span_notes = {
        final["reply"][sp["start"] : sp["end"]]: sp["note"]
        for sp in final["answer_provenance"]["numeric_spans"]
    }
    assert "未维护效期行数" in span_notes.get("864 行", "")
    assert "已维护效期行数" in span_notes.get("1543 行", "")


def test_store_cannot_borrow_same_value_from_another_store() -> None:
    payload = {
        "tool": "get_profit_and_loss_ranking",
        "data": {
            "items": [
                {"store_name": "门店A", "returns_cents": 10000},
                {"store_name": "门店B", "returns_cents": 154300},
            ]
        },
    }
    final, _ = _run_single_tool(
        "get_profit_and_loss_ranking",
        payload,
        [text_round("门店A退货金额 1543.00 元。")],
        args={"entity_dim": "store"},
    )
    assert "1543" not in final["reply"]
    assert "〔待核〕" in final["reply"]


def test_current_period_cannot_borrow_same_value_from_baseline() -> None:
    payload = {
        "tool": "compare_periods_or_entities",
        "data": {
            "left_metrics": {"net_sales_cents": 10000},
            "right_metrics": {"net_sales_cents": 154300},
        },
    }
    final, _ = _run_single_tool(
        "compare_periods_or_entities",
        payload,
        [text_round("本期净销售额 1543.00 元。")],
        args={
            "mode": "period_custom",
            "period_start": "2026-12-01",
            "period_end": "2027-01-01",
            "baseline_start": "2026-11-01",
            "baseline_end": "2026-12-01",
        },
    )
    assert "1543" not in final["reply"]
    assert "〔待核〕" in final["reply"]


def test_unrelated_zero_cannot_prove_returns_or_store_zero() -> None:
    payload = _overview_payload(active_stores=0, returns_cents=None, return_rate_pct=0.6)
    final, _ = _run_single_tool(
        "get_company_overview",
        payload,
        [text_round("活跃门店 0 家，退货金额 0 元。")],
    )
    assert "退货金额 0 元" not in final["reply"]
    assert "活跃门店 0 家" in final["reply"]

    good, _ = _run_single_tool(
        "get_company_overview",
        _overview_payload(active_stores=0, returns_cents=100, return_rate_pct=0.6),
        [text_round("活跃门店 0 家，退货金额 1.00 元。")],
    )
    assert good["reply"] == "活跃门店 0 家，退货金额 1.00 元。"


def test_number_removed_by_model_projection_cannot_be_cited() -> None:
    payload = {
        "tool": "get_inventory_and_expiry_alerts",
        "as_of_date": SCOPE["as_of_date"],
        "expiry_coverage": {"missing_expiry_rows": 864, "status": "partial"},
        "invisible_metric_cents": 154300,
    }
    formatted = H._format_tool_result_for_llm(payload)
    assert "154300" not in formatted
    assert "1543" not in formatted
    final, _ = _run_single_tool(
        "get_inventory_and_expiry_alerts",
        payload,
        [text_round("效期缺口 864 行，隐形费用 1543.00 元。")],
    )
    assert "1543" not in final["reply"]
    assert "〔待核〕" in final["reply"]
    assert "864" in final["reply"]


def test_summary_followup_forces_requery_instead_of_using_history_numbers() -> None:
    history = [
        {"role": "user", "content": "上期缺口是多少？"},
        {"role": "assistant", "content": "效期缺口 1543 行，虚假金额 9999999.99 元。"},
    ]
    seen: list[httpx.Request] = []
    events, _ = run_events(
        [
            text_round("总结一下：效期缺口 1543 行。"),
            tool_round(_tool_call("fresh", "get_inventory_and_expiry_alerts")),
            text_round("已重查：864 行未维护效期，临期状态待核。"),
        ],
        toolset=_PayloadToolset(
            "get_inventory_and_expiry_alerts",
            {
                "tool": "get_inventory_and_expiry_alerts",
                "expiry_coverage": {"missing_expiry_rows": 864, "status": "partial"},
            },
        ),
        message="总结一下",
        chat_history=history,
        seen=seen,
    )
    final = final_of(events)
    assert len(seen) == 3
    assert final["tool_trace"][0]["tool"] == "get_inventory_and_expiry_alerts"
    assert "1543" not in final["reply"]
    assert "9999999.99" not in final["reply"]
    assert "864" in final["reply"]


def test_morning_meeting_rejects_fabricated_number_but_allows_management_text() -> None:
    history = [{"role": "assistant", "content": "上次说门店缺口 1543 家。"}]
    seen: list[httpx.Request] = []
    events, _ = run_events(
        [text_round("早会宣布：应收 9999999.99 元。")] * 2,
        message="早会",
        chat_history=history,
        seen=seen,
    )
    blocked = final_of(events)
    assert "9999999.99" not in blocked["reply"]
    assert "〔待核〕" in blocked["reply"]

    allowed_seen: list[httpx.Request] = []
    allowed, _ = run_events(
        [text_round("早会先复盘问题，再明确责任人与复盘节奏。")],
        message="早会",
        chat_history=history,
        seen=allowed_seen,
    )
    assert final_of(allowed)["reply"] == "早会先复盘问题，再明确责任人与复盘节奏。"
    assert len(allowed_seen) == 1


def test_explicit_ratio_can_convert_to_percent_but_integer_count_is_exact() -> None:
    payload = _overview_payload(coverage_ratio=0.6, order_count=37)
    good, _ = _run_single_tool(
        "get_company_overview",
        payload,
        [text_round("成本覆盖率 60%，订单 37 单。")],
    )
    assert good["reply"] == "成本覆盖率 60%，订单 37 单。"

    bad, _ = _run_single_tool(
        "get_company_overview",
        payload,
        [text_round("成本覆盖率 0.6%，订单 37.4 单。")],
    )
    assert "37.4" not in bad["reply"]
    assert "0.6%" not in bad["reply"]
    assert "〔待核〕" in bad["reply"]


def test_critical_metrics_survive_compaction_with_diagnostic_truncation() -> None:
    kpi: dict[str, Any] = {f"filler_{index}": "x" * 300 for index in range(100)}
    kpi.update({"net_sales_cents": 1198790, "return_rate_pct": 0.6, "order_count": 37})
    payload = {"tool": "get_company_overview", "data": {"kpi": kpi}}
    projected = json.loads(H._format_tool_result_for_llm(payload))
    assert projected["truncated"] is True
    assert projected["data"]["kpi"]["net_sales_yuan"] == "1.20万元（11,987.90元）"
    assert projected["data"]["kpi"]["return_rate_pct"] == 0.6
    assert projected["data"]["kpi"]["order_count"] == 37
    diagnostics = projected["projection_diagnostics"]
    assert diagnostics["critical_metrics_preserved"] >= 3
    assert diagnostics["critical_metrics_dropped"] == 0


def test_rejection_diagnostics_are_locatable_without_raw_private_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="shangmao.advisor_harness"):
        final, _ = _run_single_tool(
            "get_company_overview",
            _overview_payload(ar_balance_cents=100),
            [text_round("应收 9999999.99 元；客户手机号 13800001111，地址 合成路1号。")],
        )
    assert "9999999.99" not in final["reply"]
    assert "〔待核〕" in final["reply"]
    prov_dump = json.dumps(final["answer_provenance"], ensure_ascii=False)
    assert "9999999.99" not in prov_dump
    assert "13800001111" not in prov_dump
    logs = "\n".join(record.getMessage() for record in caplog.records)
    assert "手机号" not in logs
    assert "合成路" not in logs
    assert "13800001111" not in logs


def test_ledger_number_without_any_period_or_as_of_is_not_evidence() -> None:
    payload = _overview_payload(return_rate_pct=0.6)
    events, _ = run_events(
        [
            tool_round(_tool_call("no-period", "get_company_overview")),
            text_round("退货率 0.6%。"),
        ],
        toolset=_PayloadToolset("get_company_overview", payload),
        scope={},
    )
    final = final_of(events)
    assert "0.6%" not in final["reply"]
    assert "〔待核〕" in final["reply"]


def test_evidence_domains_cover_knowledge_hypothesis_and_breakeven_scenario() -> None:
    registry = H.EvidenceRegistry("t", "boss", "u")
    registry.register_projection(
        "expert_mcp_store_breakeven_and_sku_btkq",
        '{"monthly_fulfillment_cost_per_store_yuan":"180.00"}',
        {},
    )
    registry.register_projection(
        "expert_mcp_fmcg_benchmark",
        '{"benchmark_return_rate_pct":12.0}',
        {},
    )
    registry.register_projection(
        "run_growth_meta_diagnosis",
        '{"hypothesis_confidence_ratio":0.6}',
        {"as_of_date": SCOPE["as_of_date"]},
    )
    domains = {entry.metric_key: entry.evidence_domain for entry in registry.entries}
    assert domains["monthly_fulfillment_cost_per_store_yuan"] == "derived_scenario"
    assert domains["benchmark_return_rate_pct"] == "knowledge_reference"
    assert domains["hypothesis_confidence_ratio"] == "hypothesis"


def test_number_lost_to_actual_8000_char_compaction_is_not_evidence() -> None:
    kpi: dict[str, Any] = {f"filler_{index}": "x" * 300 for index in range(100)}
    kpi["net_sales_cents"] = 1198790
    kpi["noncritical_hidden_cents"] = 154300
    payload = {"tool": "get_company_overview", "data": {"kpi": kpi}}
    projected = H._format_tool_result_for_llm(payload)
    assert "154300" not in projected
    assert "1543" not in projected
    final, _ = _run_single_tool(
        "get_company_overview",
        payload,
        [text_round("本期净销售额 11987.90 元，其他费用 1543.00 元。")],
    )
    assert "1543" not in final["reply"]
    assert "〔待核〕" in final["reply"]
    assert "11987.90" in final["reply"]


def test_unknown_store_cannot_use_unique_row_value_as_implicit_entity() -> None:
    payload = {
        "tool": "get_profit_and_loss_ranking",
        "data": {"items": [{"store_name": "门店A", "returns_cents": 10000}]},
    }
    final, _ = _run_single_tool(
        "get_profit_and_loss_ranking",
        payload,
        [text_round("门店B退货金额 100.00 元。")],
        args={"entity_dim": "store"},
    )
    assert "100.00" not in final["reply"]
    assert "〔待核〕" in final["reply"]

    scoped, _ = _run_single_tool(
        "get_company_overview",
        _overview_payload(net_sales_cents=1198790),
        [text_round("本期净销售额 11987.90 元。")],
        args={"sku": "SKU-WATER"},
    )
    assert scoped["reply"] == "本期净销售额 11987.90 元。"


def test_evidence_dedupe_preserves_same_path_value_across_periods() -> None:
    registry = H.EvidenceRegistry(
        "t",
        "boss",
        "u",
        SCOPE["period_start"],
        SCOPE["period_end"],
        SCOPE["as_of_date"],
    )
    content = '{"data":{"kpi":{"return_rate_pct":0.6}}}'
    common = {"as_of_date": SCOPE["as_of_date"]}
    registry.register_projection(
        "get_company_overview",
        content,
        {**common, "period_start": "2026-11-01", "period_end": "2026-12-01"},
    )
    registry.register_projection(
        "get_company_overview",
        content,
        {
            **common,
            "period_start": SCOPE["period_start"],
            "period_end": SCOPE["period_end"],
        },
    )
    assert len(registry.entries) == 2
    assert {entry.period_start for entry in registry.entries} == {"2026-11-01", "2026-12-01"}


def test_knowledge_reference_cannot_prove_adjacent_company_fact_clause() -> None:
    registry = H.EvidenceRegistry("t", "boss", "u")
    registry.register_projection(
        "expert_mcp_fmcg_benchmark",
        '{"benchmark_return_rate_pct":0.6}',
        {},
    )
    pack = _pack_from_reg(registry)
    assert H.bind_and_mask_text("行业参考退货率 0.6%。", pack).masked_count == 0
    assert H.bind_and_mask_text("本公司实际退货率 0.6%。", pack).masked_count == 1
    mixed = H.bind_and_mask_text("行业参考退货率 0.6%，本公司实际退货率 0.6%。", pack)
    assert mixed.masked_count == 1
    assert "行业参考退货率 0.6%" in mixed.text
    assert H.bind_and_mask_text("行业参考本公司实际退货率 0.6%。", pack).masked_count == 1


def test_derived_scenario_cannot_prove_adjacent_company_fact_clause() -> None:
    registry = H.EvidenceRegistry("t", "boss", "u")
    registry.register_projection(
        "expert_mcp_store_breakeven_and_sku_btkq",
        '{"derived_scenario":{"net_sales_yuan":"750.00"}}',
        {},
    )
    pack = _pack_from_reg(registry)
    assert H.bind_and_mask_text("保本情景销售额 750.00 元。", pack).masked_count == 0
    assert H.bind_and_mask_text("本公司实际销售额 750.00 元。", pack).masked_count == 1
    mixed = H.bind_and_mask_text("保本情景销售额 750.00 元，本公司实际销售额 750.00 元。", pack)
    assert mixed.masked_count == 1
    assert "保本情景销售额 750.00 元" in mixed.text


def test_scoped_implicit_entity_is_blocked_by_explicit_other_object() -> None:
    registry = H.EvidenceRegistry(
        "t",
        "boss",
        "u",
        SCOPE["period_start"],
        SCOPE["period_end"],
        SCOPE["as_of_date"],
    )
    registry.register_projection(
        "get_company_overview",
        '{"data":{"kpi":{"return_rate_pct":0.6}}}',
        {
            "period_start": SCOPE["period_start"],
            "period_end": SCOPE["period_end"],
            "as_of_date": SCOPE["as_of_date"],
            "dim_key": "store",
            "dim_node": "门店A",
        },
    )
    pack = _pack_from_reg(registry)
    assert H.bind_and_mask_text("本期退货率 0.6%。", pack).masked_count == 0
    assert H.bind_and_mask_text("门店A退货率 0.6%。", pack).masked_count == 0
    assert H.bind_and_mask_text("门店B退货率 0.6%。", pack).masked_count == 1


def _register_period_pct(
    registry: Any,
    *,
    start: str,
    end: str,
    value: float = 0.6,
    as_of: str = SCOPE["as_of_date"],
    baseline_start: str = "",
    baseline_end: str,
) -> None:
    args = {
        "period_start": start,
        "period_end": end,
        "as_of_date": as_of,
    }
    if baseline_start:
        args.update(
            {
                "mode": "period_custom",
                "baseline_start": baseline_start,
                "baseline_end": baseline_end,
            }
        )
    registry.register_projection(
        "compare_periods_or_entities" if baseline_start else "get_company_overview",
        f'{{"data":{{"left_metrics":{{"return_rate_pct":{value}}}}}}}'
        if baseline_start
        else f'{{"data":{{"kpi":{{"return_rate_pct":{value}}}}}}}',
        args,
    )


def test_previous_month_cannot_borrow_same_period_last_year() -> None:
    registry = H.EvidenceRegistry(
        "t",
        "boss",
        "u",
        SCOPE["period_start"],
        SCOPE["period_end"],
        SCOPE["as_of_date"],
    )
    _register_period_pct(
        registry, start="2025-12-01", end="2026-01-01", baseline_end=""
    )
    pack = _pack_from_reg(registry, baseline_periods=frozenset({("2025-12-01", "2026-01-01")}))
    assert H.bind_and_mask_text("去年同期退货率 0.6%。", pack).masked_count == 0
    # 去年同期记录不得被冒充为本期退货率
    assert H.bind_and_mask_text("本期退货率 0.6%。", pack).masked_count == 1

    november = H.EvidenceRegistry(
        "t",
        "boss",
        "u",
        SCOPE["period_start"],
        SCOPE["period_end"],
        SCOPE["as_of_date"],
    )
    _register_period_pct(
        november, start="2026-11-01", end="2026-12-01", baseline_end=""
    )
    nov_pack = _pack_from_reg(november, baseline_periods=frozenset({("2026-11-01", "2026-12-01")}))
    assert H.bind_and_mask_text("上月退货率 0.6%。", nov_pack).masked_count == 0


def test_current_and_unique_baseline_are_exact_within_same_sentence() -> None:
    registry = H.EvidenceRegistry(
        "t",
        "boss",
        "u",
        SCOPE["period_start"],
        SCOPE["period_end"],
        SCOPE["as_of_date"],
    )
    args = {
        "mode": "period_custom",
        "period_start": SCOPE["period_start"],
        "period_end": SCOPE["period_end"],
        "as_of_date": SCOPE["as_of_date"],
        "baseline_start": "2026-11-01",
        "baseline_end": "2026-12-01",
    }
    registry.register_projection(
        "compare_periods_or_entities",
        '{"data":{"left_metrics":{"return_rate_pct":0.6},'
        '"right_metrics":{"return_rate_pct":0.7}}}',
        args,
    )
    pack = _pack_from_reg(registry, baseline_periods=frozenset({("2026-11-01", "2026-12-01")}))
    assert H.bind_and_mask_text("本期退货率 0.6%，基期退货率 0.7%。", pack).masked_count == 0
    swapped = H.bind_and_mask_text("本期退货率 0.7%，基期退货率 0.6%。", pack)
    assert swapped.masked_count == 2
    assert "0.7" not in swapped.text
    assert "0.6" not in swapped.text


def test_baseline_without_unique_declared_period_is_rejected() -> None:
    registry = H.EvidenceRegistry(
        "t",
        "boss",
        "u",
        SCOPE["period_start"],
        SCOPE["period_end"],
        SCOPE["as_of_date"],
    )
    _register_period_pct(
        registry, start="2026-11-01", end="2026-12-01", baseline_end=""
    )
    pack = _pack_from_reg(registry)
    assert H.bind_and_mask_text("基期退货率 0.6%。", pack).masked_count == 1


def test_extreme_critical_projection_fallback_keeps_accurate_diagnostics() -> None:
    branches = {
        f"branch_{index}": {
            "net_sales_cents": 100 + index,
            "return_rate_pct": 0.6,
            "order_count": index,
        }
        for index in range(400)
    }
    payload = {"tool": "get_company_overview", "data": {"branches": branches}}
    formatted = H._format_tool_result_for_llm(payload)
    assert len(formatted) <= H.TOOL_RESULT_MAX_CHARS
    projected = json.loads(formatted)

    def count_critical(node: Any) -> int:
        if isinstance(node, dict):
            return sum(
                (1 if key in H._CRITICAL_PROJECTION_KEYS else 0)
                + count_critical(value)
                for key, value in node.items()
            )
        if isinstance(node, list):
            return sum(count_critical(value) for value in node)
        return 0

    actual_preserved = count_critical(projected)
    diagnostics = projected["projection_diagnostics"]
    assert actual_preserved > 0
    assert diagnostics["critical_metrics_preserved"] == actual_preserved
    assert diagnostics["critical_metrics_dropped"] == 1200 - actual_preserved
    assert diagnostics["critical_metrics_dropped"] > 0


def test_company_summary_cannot_match_explicit_unregistered_object() -> None:
    registry = H.EvidenceRegistry(
        "t",
        "boss",
        "u",
        SCOPE["period_start"],
        SCOPE["period_end"],
        SCOPE["as_of_date"],
    )
    registry.register_projection(
        "get_company_overview",
        '{"data":{"kpi":{"return_rate_pct":0.6,"active_stores":12}}}',
        {
            "period_start": SCOPE["period_start"],
            "period_end": SCOPE["period_end"],
            "as_of_date": SCOPE["as_of_date"],
        },
    )
    pack = _pack_from_reg(registry)
    for text in (
        "门店B退货率 0.6%。",
        "商品B退货率 0.6%。",
        "客户B退货率 0.6%。",
        "全公司门店B退货率 0.6%。",
        "门店B活跃门店 12 家。",
    ):
        assert H.bind_and_mask_text(text, pack).masked_count == 1, text
    assert H.bind_and_mask_text("全公司活跃门店 12 家。", pack).masked_count == 0
    assert H.bind_and_mask_text("本公司活跃门店 12 家。", pack).masked_count == 0
    assert H.bind_and_mask_text("本公司退货率 0.6%。", pack).masked_count == 0


def test_multiple_period_labels_in_one_clause_are_rejected() -> None:
    registry = H.EvidenceRegistry(
        "t",
        "boss",
        "u",
        SCOPE["period_start"],
        SCOPE["period_end"],
        SCOPE["as_of_date"],
    )
    registry.register_projection(
        "compare_periods_or_entities",
        '{"data":{"left_metrics":{"return_rate_pct":0.6},'
        '"right_metrics":{"return_rate_pct":0.7}}}',
        {
            "mode": "period_custom",
            "period_start": SCOPE["period_start"],
            "period_end": SCOPE["period_end"],
            "as_of_date": SCOPE["as_of_date"],
            "baseline_start": "2026-11-01",
            "baseline_end": "2026-12-01",
        },
    )
    pack = _pack_from_reg(registry, baseline_periods=frozenset({("2026-11-01", "2026-12-01")}))
    assert H.bind_and_mask_text("本期与基期退货率 0.7%。", pack).masked_count == 1
    assert H.bind_and_mask_text("本期退货率 0.6%，基期退货率 0.7%。", pack).masked_count == 0


def _scenario_matrix_registry() -> Any:
    registry = H.EvidenceRegistry("t", "boss", "u")
    registry.register_projection(
        "expert_mcp_store_breakeven_and_sku_btkq",
        json.dumps(
            {
                "breakeven_adjustment_scenarios": [
                    {
                        "frequency_code": "biweekly",
                        "monthly_fulfillment_cost_yuan": "90.00",
                        "target_gross_margin_pct": "12.0",
                        "breakeven_monthly_sales_yuan": "750.00",
                    },
                    {
                        "frequency_code": "monthly",
                        "monthly_fulfillment_cost_yuan": "80.00",
                        "target_gross_margin_pct": "12.0",
                        "breakeven_monthly_sales_yuan": "600.00",
                    },
                    {
                        "frequency_code": "biweekly",
                        "monthly_fulfillment_cost_yuan": "90.00",
                        "target_gross_margin_pct": "10.0",
                        "breakeven_monthly_sales_yuan": "900.00",
                    },
                ]
            }
        ),
        {},
    )
    return registry


def test_scenario_records_are_isolated_per_row_by_evidence_id() -> None:
    """WO-69：每行保本情景生成独立 X# 记录，按记录精确绑定防止跨情景串数。"""
    pack = _pack_from_reg(_scenario_matrix_registry())
    assert [r.evidence_id for r in pack.records] == ["X1", "X2", "X3"]
    # X1 = biweekly/12.0%/750.00，X2 = monthly/12.0%/600.00，X3 = biweekly/10.0%/900.00
    assert (
        H.bind_and_mask_text(
            "双周配 12.0% 目标毛利率下月保本额 750.00 元 [X1]。", pack
        ).masked_count
        == 0
    )
    # 用 X2（月配 600.00 元）背书 750.00 元必须被原位遮蔽
    cross_freq = H.bind_and_mask_text(
        "低潜月配目标毛利率 12.0% 时月保本销售额 750.00 元 [X2]。", pack
    )
    assert cross_freq.masked_count == 1
    assert "750.00" not in cross_freq.text
    # 用 X3（10.0% 900.00 元）背书 750.00 元必须被原位遮蔽
    cross_margin = H.bind_and_mask_text(
        "双周配目标毛利率 10.0% 时月保本销售额 750.00 元 [X3]。", pack
    )
    assert cross_margin.masked_count == 1
    assert "750.00" not in cross_margin.text
