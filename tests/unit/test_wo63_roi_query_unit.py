"""WO-63 Task 6：ROI、query_plan 与原问题兜底单元契约。"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from shangmao.api import advisor_harness as H
from shangmao.finance.v2_wave1 import CampaignROIReport, WindowStats
from shangmao.mcp_server import tools as mcp_tools
from shangmao.mcp_server.tools import ShangmaoMcpToolset
from tests.unit.test_wo60_advisor_harness_unit import (
    FakeToolset,
    _tool_call,
    final_of,
    make_viewer,
    run_events,
    text_round,
    tool_round,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _fake_byok_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        H,
        "read_tenant_byok_secret",
        lambda _tenant_id, config_dir=None: "wo63-task6-fake-key",
    )
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    monkeypatch.setenv("SMB_HARNESS_USE_QUERY_PLAN", "1")
    monkeypatch.setattr(mcp_tools, "is_zero_egress_locked", lambda *_a: (False, ""))


def _window(label: str, start: str, end: str) -> WindowStats:
    start_date, end_date = date.fromisoformat(start), date.fromisoformat(end)
    return WindowStats(
        label=label,
        start_date=start_date,
        end_date=end_date,
        days=(end_date - start_date).days + 1,
        order_count=1,
        line_count=1,
        missing_cost_line_count=0,
        zero_cost_line_count=0,
        affected_net_sales_cents=0,
        net_sales_cents=10_000,
        gross_profit_cents=4_000,
        daily_avg_net_sales_cents=Decimal("1000"),
        daily_avg_gross_profit_cents=Decimal("400"),
    )


def _roi_report(
    health_status: str = "healthy", *, roi: Decimal | None = Decimal("2")
) -> CampaignROIReport:
    return CampaignROIReport(
        tenant_id="t-wo63-roi",
        campaign_id="CAMP-ROI",
        campaign_period="2026-11-01..2026-11-05",
        baseline_period="2026-10-01..2026-10-10",
        t_plus_days=3,
        seasonal_factor_applied=False,
        campaign=_window("campaign", "2026-11-01", "2026-11-05"),
        baseline=_window("baseline", "2026-10-01", "2026-10-10"),
        review=_window("review", "2026-11-06", "2026-11-08"),
        missing_cost_line_count=0,
        zero_cost_line_count=0,
        cross_period_reversal_count=0,
        cross_period_reversal_cents=0,
        self_funded_advanced_cents=1_500,
        self_funded_confirmed_comp_cents=500,
        self_funded_net_investment_cents=1_000,
        unallocated_shared_ka_fee_cents=0,
        unallocated_shared_ka_comp_cents=0,
        unallocated_shared_ka_offset_cents=0,
        shared_ka_fee_line_count=0,
        null_shared_flag_line_count=0,
        review_uplift_net_sales_cents=5_000,
        review_uplift_gross_profit_cents=2_000,
        roi=roi,
        roi_health_line=Decimal("1.5"),
        health_status=health_status,
        disclosures=("合成引擎披露",),
    )


def _roi_toolset(tmp_path: Path, role: str = "boss") -> ShangmaoMcpToolset:
    return ShangmaoMcpToolset(lambda: make_viewer(role), config_dir=tmp_path)


def _campaign_args() -> dict[str, Any]:
    return {
        "analysis_scope": "self_funded_campaign",
        "campaign_id": "CAMP-ROI",
        "campaign_start": "2026-11-01",
        "campaign_end": "2026-11-05",
        "baseline_start": "2026-10-01",
        "baseline_end": "2026-10-10",
        "t_plus_days": 3,
        "product_ids": [77],
    }


def test_roi_reuses_existing_engine_and_projects_decimal_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    def fake_evaluate(_session: Any, tenant_id: str, **kwargs: Any) -> CampaignROIReport:
        captured.update(tenant_id=tenant_id, **kwargs)
        return _roi_report()

    @contextmanager
    def fake_rls(*_args: Any, **_kwargs: Any):
        yield object()

    monkeypatch.setattr(mcp_tools, "evaluate_self_funded_campaign_roi", fake_evaluate)
    monkeypatch.setattr(mcp_tools, "rls_session", fake_rls)
    monkeypatch.setattr(mcp_tools, "is_zero_egress_locked", lambda *_a: (False, ""))

    result = _roi_toolset(tmp_path).get_roi_analysis(**_campaign_args())
    data = result["data"]
    assert captured["campaign_id"] == "CAMP-ROI"
    assert captured["campaign_period"] == ("2026-11-01", "2026-11-05")
    assert captured["baseline_period"] == ("2026-10-01", "2026-10-10")
    assert captured["product_ids"] == [77]
    assert data["roi_status"] == "ok"
    assert Decimal(str(data["roi_pct"])) == Decimal("200")
    assert data["benefit_cents"] == 2_000
    assert data["investment_cents"] == 1_000
    assert data["formula_id"] == "self_funded_campaign_incremental_gp_roi_v1"
    assert "毛利增量" in data["formula_text"]
    assert "自费净投入" in data["formula_text"]
    assert data["entity_dim"] == "campaign"
    assert data["entity_key"] == "CAMP-ROI"
    assert data["period"]["review_start"] == "2026-11-06"
    assert data["period"]["review_end"] == "2026-11-08"
    assert data["missing_evidence"] == []
    assert "费销比" in data["scope_note"]
    assert "不等于 ROI" in data["scope_note"]
    assert data["disclosures"] == ["合成引擎披露"]


@pytest.mark.parametrize("analysis_scope", ["general_financial", "sku"])
def test_unsupported_roi_scope_fails_closed_without_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, analysis_scope: str
) -> None:
    monkeypatch.setattr(
        mcp_tools,
        "rls_session",
        lambda *_a, **_k: pytest.fail("不支持的 ROI 口径不得打开全公司扫描"),
    )
    monkeypatch.setattr(mcp_tools, "is_zero_egress_locked", lambda *_a: (False, ""))
    data = _roi_toolset(tmp_path).get_roi_analysis(analysis_scope=analysis_scope)["data"]
    assert data["roi_status"] == "scope_mismatch"
    assert data["roi_pct"] is None
    assert data["benefit_cents"] is None
    assert data["investment_cents"] is None
    assert data["missing_evidence"]
    assert "self_funded_campaign" in data["scope_note"]
    assert "费销比" in data["scope_note"]
    assert "不等于 ROI" in data["scope_note"]
    assert "fee_sales_ratio_pct" not in data


@pytest.mark.parametrize(
    ("engine_status", "roi_status", "reason"),
    [
        ("not_computable_missing_baseline", "insufficient_benefit_evidence", "基期"),
        ("not_computable_empty_window", "insufficient_benefit_evidence", "有效订单明细"),
        ("not_computable_missing_cost", "insufficient_benefit_evidence", "成本"),
        ("not_computable_post_review_reversal", "insufficient_benefit_evidence", "跨期"),
        ("not_computable_missing_campaign_fees", "insufficient_cost_evidence", "投入"),
        ("not_computable_nonpositive_net_investment", "insufficient_cost_evidence", "投入"),
        ("not_computable_unverified_fees", "insufficient_cost_evidence", "费用凭证"),
        ("not_computable_missing_scope", "scope_mismatch", "范围"),
        ("not_computable_overlapping_baseline", "scope_mismatch", "重叠"),
    ],
)
def test_roi_engine_locks_map_to_readable_evidence_gaps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    engine_status: str,
    roi_status: str,
    reason: str,
) -> None:
    @contextmanager
    def fake_rls(*_args: Any, **_kwargs: Any):
        yield object()

    monkeypatch.setattr(
        mcp_tools,
        "evaluate_self_funded_campaign_roi",
        lambda *_a, **_k: _roi_report(engine_status, roi=None),
    )
    monkeypatch.setattr(mcp_tools, "rls_session", fake_rls)
    monkeypatch.setattr(mcp_tools, "is_zero_egress_locked", lambda *_a: (False, ""))
    data = _roi_toolset(tmp_path).get_roi_analysis(**_campaign_args())["data"]
    assert data["roi_status"] == roi_status
    assert data["engine_status"] == engine_status
    assert data["roi_pct"] is None
    assert any(reason in item for item in data["missing_evidence"])
    assert all(engine_status not in item for item in data["missing_evidence"])


def test_roi_rejects_t_plus_over_365_days_before_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        mcp_tools,
        "rls_session",
        lambda *_a, **_k: pytest.fail("非法 T+N 不得打开数据库"),
    )
    args = _campaign_args()
    args["t_plus_days"] = 366
    with pytest.raises(ValueError, match="365"):
        _roi_toolset(tmp_path).get_roi_analysis(**args)


def test_roi_is_finance_only_and_registered_at_every_layer(tmp_path: Path) -> None:
    assert "get_roi_analysis" in mcp_tools.ALL_MCP_TOOL_NAMES
    assert len(mcp_tools.ALL_MCP_TOOL_NAMES) == 21
    assert "get_roi_analysis" in H.ALL_TOOL_SPECS
    assert len(H.ALL_TOOL_SPECS) == 22
    assert "get_roi_analysis" in H._allowed_tools_for_role("boss")
    assert "get_roi_analysis" not in H._allowed_tools_for_role("ops")
    with pytest.raises(PermissionError, match="403"):
        _roi_toolset(tmp_path, "ops").get_roi_analysis(**_campaign_args())


def test_same_name_store_returns_candidates_and_canonical_key_executes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        {"canonical_key": "cust:1", "external_code": "DUP-A", "name": "合成同名门店"},
        {"canonical_key": "cust:2", "external_code": "DUP-B", "name": "合成同名门店"},
    ]

    class FakeResult:
        def __init__(self, value: Any) -> None:
            self.value = value

        def scalar(self) -> Any:
            if isinstance(self.value, list):
                return self.value[0]["canonical_key"] if self.value else None
            return self.value

        def mappings(self) -> FakeResult:
            return self

        def all(self) -> Any:
            return self.value

    class FakeSession:
        def execute(self, statement: Any, params: dict[str, Any]) -> FakeResult:
            sql = str(statement)
            if "MAX(business_date)" in sql:
                return FakeResult(date(2026, 12, 18))
            if "v_canonical_customers" in sql:
                if params.get("k") == "合成同名门店":
                    return FakeResult(rows)
                return FakeResult(rows[:1])
            raise AssertionError(sql)

    @contextmanager
    def fake_rls(*_args: Any, **_kwargs: Any):
        yield FakeSession()

    captured: dict[str, Any] = {}

    def fake_diagnosis(_session: Any, _tenant_id: str, **kwargs: Any) -> Any:
        captured.update(kwargs)
        return type("Result", (), {"to_dict": lambda self: {"mode": "complete"}})()

    monkeypatch.setattr(mcp_tools, "rls_session", fake_rls)
    monkeypatch.setattr(mcp_tools, "run_meta_thinking_diagnosis_from_db", fake_diagnosis)
    tools = _roi_toolset(tmp_path)
    ambiguous = tools.run_growth_meta_diagnosis(
        query="合成同名门店为什么掉单？", store_key="合成同名门店", as_of_date="2026-12-18"
    )
    assert ambiguous["mode"] == "clarification_required"
    assert len(ambiguous["candidates"]) == 2
    assert {row["external_code"] for row in ambiguous["candidates"]} == {"DUP-A", "DUP-B"}
    assert "选择" in ambiguous["hint"] or "澄清" in ambiguous["hint"]

    resolved = tools.run_growth_meta_diagnosis(
        query="合成同名门店为什么掉单？", store_key="cust:1", as_of_date="2026-12-18"
    )
    assert captured["store_canonical_key"] == "cust:1"
    assert resolved["mode"] == "complete"


def _plan(
    *,
    metric: str = "net_sales",
    entity_dim: str = "company",
    tools: list[str] | None = None,
    scope: dict[str, Any] | None = None,
    evidence: list[str] | None = None,
    clarification: str = "",
    period: dict[str, str] | None = None,
) -> dict[str, Any]:
    return text_round(
        json.dumps(
            {
                "metric": metric,
                "entity_dim": entity_dim,
                "period": period
                or {
                    "period_start": "2026-12-01",
                    "period_end": "2027-01-01",
                    "as_of_date": "2026-12-18",
                },
                "scope": scope or {},
                "evidence_required": evidence or ["ledger_fact"],
                "relevant_tools": tools or [],
                "clarification_question": clarification,
            },
            ensure_ascii=False,
        )
    )


def test_query_plan_precedes_tools_limits_schema_and_is_audited() -> None:
    ts = FakeToolset()
    seen: list[httpx.Request] = []
    events, _ = run_events(
        [
            _plan(tools=["get_company_overview"]),
            tool_round(_tool_call("c1", "get_company_overview")),
            text_round("本期净销售额 ¥11,987.90，共 37 单。"),
        ],
        message="本期销售额怎么样？",
        toolset=ts,
        seen=seen,
    )
    final = final_of(events)
    planner_request = json.loads(seen[0].content)
    executor_request = json.loads(seen[1].content)
    assert "tools" not in planner_request
    assert planner_request["response_format"] == {"type": "json_object"}
    planned_tools = {
        item["function"]["name"] for item in executor_request["tools"]
    }
    assert planned_tools == {"get_company_overview"}
    assert final["query_plan"]["metric"] == "net_sales"
    assert final["query_plan"]["entity_dim"] == "company"
    assert final["query_plan"]["relevant_tools"] == ["get_company_overview"]
    assert final["tool_trace"][0]["tool"] == "get_company_overview"
    assert any(event["type"] == "query_plan" for event in events)


def test_store_followup_plan_cannot_silently_switch_entity_dimension() -> None:
    class StoreToolset(FakeToolset):
        def get_profit_and_loss_ranking(self, **kwargs: Any) -> dict[str, Any]:
            self._record("get_profit_and_loss_ranking", kwargs)
            return {
                "data": {
                    "population_summary": {"entity_dim": "store", "loss_making_count": 1},
                    "items": [
                        {
                            "store_name": "合成亏损店",
                            "gross_profit_one_cents": -10_000,
                            "gross_margin_one_pct": -10.0,
                        }
                    ],
                }
            }

    ts = StoreToolset()
    events, _ = run_events(
        [
            _plan(
                metric="gross_profit",
                entity_dim="store",
                tools=["get_profit_and_loss_ranking"],
            ),
            tool_round(
                _tool_call(
                    "store",
                    "get_profit_and_loss_ranking",
                    {"entity_dim": "store", "sort_by": "highest_loss_cents"},
                )
            ),
            text_round("合成亏损店已核毛利一 -100.00 元。"),
        ],
        message="那亏钱的门店呢",
        toolset=ts,
    )
    assert final_of(events)["query_plan"]["entity_dim"] == "store"
    assert ts.calls[0][1]["entity_dim"] == "store"


def test_ambiguous_top_sales_question_returns_one_natural_clarification() -> None:
    ts = FakeToolset()
    question = "您想按客户、商品还是业务员查看昨天销售额第一名？"
    events, _ = run_events(
        [_plan(metric="net_sales", entity_dim="unknown", clarification=question)],
        message="昨天销售额最多的是谁？",
        toolset=ts,
    )
    final = final_of(events)
    assert final["reply"] == question
    assert final["query_plan"]["clarification_question"] == question
    assert final["tool_trace"] == []
    assert ts.calls == []


def test_customer_and_product_return_question_requires_both_evidence() -> None:
    class ReturnToolset(FakeToolset):
        def get_returns_analysis(self, **kwargs: Any) -> dict[str, Any]:
            self._record("get_returns_analysis", kwargs)
            if kwargs.get("group_by") == "customer":
                return {"data": {"top_return_customers": [{"customer_name": "合成客户"}]}}
            return {"data": {"top_return_products": [{"product_name": "合成商品"}]}}

    ts = ReturnToolset()
    seen: list[httpx.Request] = []
    events, _ = run_events(
        [
            _plan(
                metric="returns",
                entity_dim="mixed",
                scope={"entity_dims": ["customer", "product"]},
                tools=["get_returns_analysis"],
                evidence=["customer_returns", "product_returns"],
            ),
            tool_round(
                _tool_call("customer", "get_returns_analysis", {"group_by": "customer"}),
                _tool_call("product", "get_returns_analysis", {"group_by": "product"}),
            ),
            text_round("客户维度是合成客户；商品维度是合成商品。"),
        ],
        message="哪些客户和商品退货最严重？",
        toolset=ts,
        seen=seen,
    )
    assert [call[1]["group_by"] for call in ts.calls] == ["customer", "product"]
    executor_request = json.loads(seen[1].content)
    assert {item["function"]["name"] for item in executor_request["tools"]} == {
        "get_returns_analysis"
    }
    assert final_of(events)["query_plan"]["scope"]["entity_dims"] == ["customer", "product"]


@pytest.mark.parametrize(
    "raw_plan",
    [
        "{not-json",
        json.dumps({"metric": "net_sales", "relevant_tools": ["drop_all_tables"]}),
        json.dumps({"metric": "net_sales", "entity_dim": "employee", "relevant_tools": []}),
    ],
)
def test_invalid_plan_never_falls_back_to_company_scan(raw_plan: str) -> None:
    ts = FakeToolset()
    events, _ = run_events([text_round(raw_plan)], message="看看经营情况", toolset=ts)
    final = final_of(events)
    assert final["engine_mode"] == "byok_harness"
    assert final["tool_trace"] == []
    assert ts.calls == []
    assert "澄清" in final["reply"] or "缩小" in final["reply"] or "重新" in final["reply"]


def test_model_cannot_execute_tool_outside_valid_plan() -> None:
    ts = FakeToolset()
    events, _ = run_events(
        [
            _plan(metric="returns", entity_dim="product", tools=["get_returns_analysis"]),
            tool_round(_tool_call("rogue", "get_company_overview")),
            text_round("本轮没有取得计划内退货证据，待核。"),
        ],
        message="哪些商品退货严重？",
        toolset=ts,
    )
    final = final_of(events)
    assert all(name != "get_company_overview" for name, _args in ts.calls)
    assert final["tool_trace"][0]["ok"] is False


def test_failed_roi_fallback_discusses_only_roi_and_missing_evidence() -> None:
    roi_payload = {
        "data": {
            "roi_status": "insufficient_benefit_evidence",
            "roi_pct": None,
            "benefit_cents": 2_000,
            "investment_cents": 1_000,
            "missing_evidence": ["缺有效成本，无法确认活动增量收益"],
            "scope_note": "费销比、净销与毛利率不等于 ROI。",
            "disclosures": ["活动增量 ROI 已锁定"],
        }
    }
    overview = {
        "data": {
            "kpi": {
                "net_sales_cents": 999_999_900,
                "active_store_count": 350,
            }
        }
    }
    plan = {"metric": "roi", "relevant_tools": ["get_roi_analysis"]}
    reply = H._synthesize_conversational_tool_digest(
        [("get_roi_analysis", roi_payload, ()), ("get_company_overview", overview, ())],
        {},
        "boss",
        query_plan=plan,
    )
    assert "成本" in reply
    assert "ROI" in reply
    assert "9,999,999.00" not in reply
    assert "350" not in reply
    assert "经营总览" not in reply
    assert "费销比" in reply
    assert "不等于 ROI" in reply


def test_failed_roi_invalid_model_numbers_stop_after_one_rewrite_without_ledger_spill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class LockedRoiToolset(FakeToolset):
        def get_roi_analysis(self, **kwargs: Any) -> dict[str, Any]:
            self._record("get_roi_analysis", kwargs)
            return {
                "data": {
                    "roi_status": "insufficient_benefit_evidence",
                    "engine_status": "not_computable_missing_cost",
                    "roi_pct": None,
                    "benefit_cents": None,
                    "investment_cents": 1_000,
                    "missing_evidence": ["缺有效成本，活动增量收益待核"],
                    "scope_note": "费销比、净销与毛利率不等于 ROI。",
                    "disclosures": ["ROI 已锁定"],
                }
            }

    # shadow 模式走同模式工具摘要降级，无需额外纠错轮次（len(seen)==3）
    monkeypatch.setenv("SMB_HARNESS_CLAIM_EVIDENCE_MODE", "shadow")
    ts = LockedRoiToolset()
    seen: list[httpx.Request] = []
    events, _ = run_events(
        [
            _plan(metric="roi", tools=["get_roi_analysis"], evidence=["cost_evidence"]),
            tool_round(
                _tool_call(
                    "roi", "get_roi_analysis", {"analysis_scope": "self_funded_campaign"}
                )
            ),
            text_round("活动 ROI 为 9999999.99%，开单门店 350 家。"),
        ],
        message="我的活动 ROI 怎么样？",
        toolset=ts,
        seen=seen,
    )
    final = final_of(events)
    assert len(seen) == 3, "规划、取数与首答核验后直接收口，不再额外重写往返"
    assert [name for name, _args in ts.calls] == ["get_roi_analysis"]
    assert "9999999.99" not in final["reply"]
    assert "350" not in final["reply"]
    assert "缺有效成本" in final["reply"]
    assert "不等于 ROI" in final["reply"]
    assert "not_computable_missing_cost" not in final["reply"]


def test_fallback_maps_real_active_store_count_without_zero_default() -> None:
    payload = {"data": {"kpi": {"active_store_count": 350}}}
    reply = H._synthesize_conversational_tool_digest(
        [("get_company_overview", payload, ())], {}, "boss"
    )
    assert "开单门店 350 家" in reply
    missing = {"data": {"kpi": {"net_sales_cents": 100}}}
    missing_reply = H._synthesize_conversational_tool_digest(
        [("get_company_overview", missing, ())], {}, "boss"
    )
    assert "开单门店 待核" in missing_reply


def test_fallback_deduplicates_inversion_by_tool_key_and_uses_entity_units() -> None:
    payload = {
        "data": {
            "population_summary": {"entity_dim": "store", "loss_making_count": 2},
            "inversion_items": [
                {
                    "inversion_key": "SKU-1|SO-1",
                    "sku": "SKU-1",
                    "doc_no": "SO-1",
                    "product_name": "合成倒挂品",
                    "unit_inversion_gap_cents": 50,
                },
                {
                    "inversion_key": "SKU-1|SO-1",
                    "sku": "SKU-1",
                    "doc_no": "SO-1",
                    "product_name": "合成倒挂品",
                    "unit_inversion_gap_cents": 50,
                },
            ],
        }
    }
    reply = H._synthesize_conversational_tool_digest(
        [("get_profit_and_loss_ranking", payload, ())], {}, "boss"
    )
    assert reply.count("合成倒挂品") == 1
    assert "2 家门店" in reply
    assert "2 家终端" not in reply


@pytest.mark.parametrize(
    ("entity_dim", "unit"),
    [("store", "家门店"), ("customer_all", "家客户"), ("sku", "款商品"), ("region", "个区域")],
)
def test_fallback_population_counts_use_entity_dimension_units(
    entity_dim: str, unit: str
) -> None:
    payload = {
        "data": {
            "population_summary": {
                "entity_dim": entity_dim,
                "total_active_entities": 7,
                "loss_making_count": 2,
                "profitable_count": 4,
                "breakeven_zero_count": 1,
                "pending_cost_only_count": 0,
            }
        }
    }
    reply = H._synthesize_conversational_tool_digest(
        [("get_profit_and_loss_ranking", payload, ())], {}, "boss"
    )
    assert f"开单主体 7 {unit}" in reply
    assert f"亏钱 2 {unit}" in reply
    assert f"盈利 4 {unit}" in reply
    assert f"真实持平 1 {unit}" in reply


def test_fallback_localizes_internal_codes_and_explains_extreme_ratio() -> None:
    target = H._synthesize_conversational_tool_digest(
        [("get_target_and_rebate_progress", {"data": {"status": "unconfigured"}}, ())],
        {},
        "boss",
    )
    assert "未配置" in target
    assert "unconfigured" not in target
    pnl = {
        "data": {
            "items": [
                {
                    "product_name": "极端比率品",
                    "gross_profit_one_cents": -12_000,
                    "gross_margin_one_pct": -1200.0,
                    "covered_sales_cents": 1_000,
                    "cost_coverage_status": "partial",
                }
            ]
        }
    }
    reply = H._synthesize_conversational_tool_digest(
        [("get_profit_and_loss_ranking", pnl, ())], {}, "boss"
    )
    assert "-1200.0%" in reply
    assert "分子" in reply
    assert "分母" in reply
    assert "部分覆盖" in reply
    assert "结合分母核查" in reply


@pytest.mark.parametrize(
    ("metric", "scope"),
    [
        ("comprehensive_health", {"comprehensive": True}),
        ("net_sales", {"comprehensive": True}),
    ],
)
def test_comprehensive_plan_without_current_user_permission_executes_no_tools(
    metric: str, scope: dict[str, Any]
) -> None:
    ts = FakeToolset()
    events, _ = run_events(
        [
            _plan(
                metric=metric,
                scope=scope,
                tools=["get_company_overview", "get_inventory_and_expiry_alerts"],
            ),
            tool_round(_tool_call("rogue-comprehensive", "get_company_overview")),
            text_round("本期净销售额 ¥11,987.90，共 37 单。"),
        ],
        message="看看经营情况",
        chat_history=[{"role": "user", "content": "请做一次全面经营体检"}],
        toolset=ts,
    )
    final = final_of(events)
    assert ts.calls == []
    assert final["tool_trace"] == []
    assert "全面" in final["reply"] or "澄清" in final["reply"]


def test_explicit_comprehensive_health_request_is_allowed() -> None:
    ts = FakeToolset()
    events, _ = run_events(
        [
            _plan(
                metric="comprehensive_health",
                scope={"comprehensive": True},
                tools=["get_company_overview"],
            ),
            tool_round(_tool_call("comprehensive", "get_company_overview")),
            text_round("本期净销售额 ¥11,987.90，共 37 单。"),
        ],
        message="请做一次全面经营体检",
        toolset=ts,
    )
    final = final_of(events)
    assert [name for name, _args in ts.calls] == ["get_company_overview"]
    assert final["query_plan"]["metric"] == "comprehensive_health"
    assert final["tool_trace"][0]["ok"] is True


class _MixedSalesToolset(FakeToolset):
    def __init__(
        self,
        *,
        customer_evidence: bool = True,
        product_evidence: bool = True,
        rep_evidence: bool = True,
    ) -> None:
        super().__init__()
        self.customer_evidence = customer_evidence
        self.product_evidence = product_evidence
        self.rep_evidence = rep_evidence

    def get_top_products_and_customers(self, **kwargs: Any) -> dict[str, Any]:
        self._record("get_top_products_and_customers", kwargs)
        store_rows = (
            [{"store_name": "合成客户", "net_sales_cents": 30_000}]
            if self.customer_evidence
            else []
        )
        product_rows = (
            [{"sku": "SKU-TOP", "product_name": "合成商品", "net_sales_cents": 20_000}]
            if self.product_evidence
            else []
        )
        return {
            "tool": "get_top_products_and_customers",
            "operations": {"data": {"store_performance": {"items": store_rows}}},
            "top_products_by_net_sales": product_rows,
            "top_products_by_net_sales_status": "complete",
        }

    def get_sales_rep_performance(self, **kwargs: Any) -> dict[str, Any]:
        self._record("get_sales_rep_performance", kwargs)
        rep_rows = (
            [{"rep_name": "合成业务员", "net_sales_cents": 10_000, "rank": 1}]
            if self.rep_evidence
            else []
        )
        return {
            "data": {
                "rep_items": rep_rows,
                "ranking_status": "complete" if self.rep_evidence else "待核",
                "ranking_metric": "net_sales_cents" if self.rep_evidence else None,
                "team_ranking_visible": self.rep_evidence,
            }
        }


def _mixed_net_sales_plan(tools: list[str]) -> dict[str, Any]:
    return _plan(
        metric="net_sales",
        entity_dim="mixed",
        scope={"entity_dims": ["customer", "product", "sales_rep"]},
        tools=tools,
        evidence=["customer_top", "product_top", "sales_rep_top"],
    )


@pytest.mark.parametrize(
    "tools",
    [["get_company_overview"], ["get_top_products_and_customers"]],
)
def test_mixed_net_sales_rejects_overview_or_partial_tools_before_execution(
    tools: list[str],
) -> None:
    ts = _MixedSalesToolset()
    events, _ = run_events(
        [
            _mixed_net_sales_plan(tools),
            tool_round(_tool_call("partial", tools[0])),
            text_round("客户、商品和业务员第一都已取得。"),
        ],
        message="昨天客户、商品和业务员的销售额第一名分别是谁？",
        toolset=ts,
    )
    final = final_of(events)
    assert ts.calls == []
    assert final["tool_trace"] == []


def test_mixed_net_sales_missing_actual_top1_evidence_safely_degrades() -> None:
    ts = _MixedSalesToolset(product_evidence=False)
    events, _ = run_events(
        [
            _mixed_net_sales_plan(
                ["get_top_products_and_customers", "get_sales_rep_performance"]
            ),
            tool_round(
                _tool_call("top", "get_top_products_and_customers"),
                _tool_call("rep", "get_sales_rep_performance"),
            ),
            text_round("客户、商品和业务员第一都已取得。"),
        ],
        message="昨天客户、商品和业务员的销售额第一名分别是谁？",
        toolset=ts,
    )
    final = final_of(events)
    assert "Top1" in final["disclosure"] or "证据" in final["disclosure"]
    assert "三类第一都已取得" not in final["reply"]
    assert "客户、商品和业务员第一都已取得" not in final["reply"]


def test_mixed_net_sales_accepts_real_customer_product_and_rep_top1() -> None:
    ts = _MixedSalesToolset()
    events, _ = run_events(
        [
            _mixed_net_sales_plan(
                ["get_top_products_and_customers", "get_sales_rep_performance"]
            ),
            tool_round(
                _tool_call("top", "get_top_products_and_customers"),
                _tool_call("rep", "get_sales_rep_performance"),
            ),
            text_round("客户第一是合成客户；商品第一是合成商品；业务员第一是合成业务员。"),
        ],
        message="昨天客户、商品和业务员的销售额第一名分别是谁？",
        toolset=ts,
    )
    final = final_of(events)
    assert [name for name, _args in ts.calls] == [
        "get_top_products_and_customers",
        "get_sales_rep_performance",
    ]
    assert "合成客户" in final["reply"]
    assert "合成商品" in final["reply"]
    assert "合成业务员" in final["reply"]


def test_failed_retry_fallback_uses_yesterday_plan_and_actual_tool_period(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    yesterday = date.today() - timedelta(days=1)
    start = yesterday.isoformat()
    end = (yesterday + timedelta(days=1)).isoformat()
    period = {"period_start": start, "period_end": end, "as_of_date": start}

    class YesterdayToolset(FakeToolset):
        def get_company_overview(self, **kwargs: Any) -> dict[str, Any]:
            self._record("get_company_overview", kwargs)
            return {
                "tool": "get_company_overview",
                "data": {
                    "period": dict(period),
                    "kpi": {"net_sales_cents": 123_456, "order_count": 1},
                },
            }

    monkeypatch.setenv("SMB_HARNESS_CLAIM_EVIDENCE_MODE", "shadow")
    ts = YesterdayToolset()
    seen: list[httpx.Request] = []
    events, _ = run_events(
        [
            _plan(tools=["get_company_overview"], period=period),
            tool_round(_tool_call("yesterday", "get_company_overview")),
            text_round("昨天净销售额 9999999.99 元。"),
        ],
        message="昨天卖了多少？",
        toolset=ts,
        seen=seen,
    )
    final = final_of(events)
    assert len(seen) == 3
    args = ts.calls[0][1]
    assert args["period_start"] == start
    assert args["period_end"] == end
    assert "昨天" in final["reply"]
    assert start in final["reply"]
    assert "1,234.56" in final["reply"]
    assert "2026-12-01" not in final["reply"]
    assert "2026-12-31" not in final["reply"]
    assert "9999999.99" not in final["reply"]


def _customer_product_net_sales_plan() -> dict[str, Any]:
    return _plan(
        metric="net_sales",
        entity_dim="mixed",
        scope={"entity_dims": ["customer", "product"]},
        tools=["get_top_products_and_customers"],
        evidence=["customer_top", "product_top"],
    )


def test_ambiguous_net_sales_question_cannot_drop_sales_rep_from_plan() -> None:
    ts = _MixedSalesToolset()
    events, _ = run_events(
        [
            _customer_product_net_sales_plan(),
            tool_round(_tool_call("subset", "get_top_products_and_customers")),
            text_round("客户第一是合成客户；商品第一是合成商品。"),
        ],
        message="昨天销售额最多的是谁？",
        toolset=ts,
    )
    final = final_of(events)
    assert ts.calls == []
    assert final["tool_trace"] == []


def test_explicit_customer_and_product_question_allows_exact_double_scope() -> None:
    ts = _MixedSalesToolset()
    events, _ = run_events(
        [
            _customer_product_net_sales_plan(),
            tool_round(_tool_call("double", "get_top_products_and_customers")),
            text_round("客户第一是合成客户；商品第一是合成商品。"),
        ],
        message="昨天客户和商品销售额第一名分别是谁？",
        toolset=ts,
    )
    final = final_of(events)
    assert [name for name, _args in ts.calls] == ["get_top_products_and_customers"]
    assert "合成客户" in final["reply"]
    assert "合成商品" in final["reply"]


def test_yesterday_correct_amount_passes_with_evidence_period_synced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    yesterday = date.today() - timedelta(days=1)
    start = yesterday.isoformat()
    end = (yesterday + timedelta(days=1)).isoformat()
    period = {"period_start": start, "period_end": end, "as_of_date": start}

    class YesterdayToolset(FakeToolset):
        def get_company_overview(self, **kwargs: Any) -> dict[str, Any]:
            self._record("get_company_overview", kwargs)
            return {
                "tool": "get_company_overview",
                "data": {
                    "period": dict(period),
                    "kpi": {"net_sales_cents": 123_456, "order_count": 1},
                },
            }

    registries: list[Any] = []
    real_registry = H.EvidenceRegistry

    class CapturingRegistry(real_registry):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            registries.append(self)

    monkeypatch.setattr(H, "EvidenceRegistry", CapturingRegistry)
    seen: list[httpx.Request] = []
    events, _ = run_events(
        [
            _plan(tools=["get_company_overview"], period=period),
            tool_round(_tool_call("yesterday-correct", "get_company_overview")),
            text_round("昨天净销售额 ¥1,234.56。"),
        ],
        message="昨天卖了多少？",
        toolset=YesterdayToolset(),
        seen=seen,
    )
    final = final_of(events)
    assert final["reply"] == "昨天净销售额 ¥1,234.56。"
    assert len(seen) == 3, "正确金额应在首次成文直接通过，不得触发默认本月误拒重写"
    assert len(registries) == 1
    registry = registries[0]
    assert registry.default_period == (start, end, start)
    assert registry.entries
    assert all(entry.period == (start, end, start) for entry in registry.entries)
