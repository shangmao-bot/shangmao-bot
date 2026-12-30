"""WO-63 原始七句问题与关键对抗场景的真实 Harness 验收。"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

from shangmao.api import advisor_harness as H
from shangmao.api import advisor_knowledge as K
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
from tests.unit.test_wo63_final_review_unit import _patch_roi_engine
from tests.unit.test_wo63_knowledge_membership_unit import _synthetic_library
from tests.unit.test_wo63_roi_query_unit import _campaign_args, _plan, _roi_toolset

pytestmark = pytest.mark.unit
_YESTERDAY = date.today() - timedelta(days=1)
_YESTERDAY_PERIOD = {
    "period_start": _YESTERDAY.isoformat(),
    "period_end": (_YESTERDAY + timedelta(days=1)).isoformat(),
    "as_of_date": _YESTERDAY.isoformat(),
}


@pytest.fixture(autouse=True)
def _fake_byok_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(H, "read_tenant_byok_secret", lambda tid, config_dir=None: FAKE_KEY)
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    monkeypatch.setenv("SMB_HARNESS_USE_QUERY_PLAN", "1")


def _claims(items: list[dict[str, Any]]) -> dict[str, Any]:
    return text_round(json.dumps({"claims": items}, ensure_ascii=False))


def _fact(text: str, refs: list[dict[str, str]]) -> dict[str, Any]:
    return {"text": text, "claim_kind": "fact", "evidence_refs": refs}


def _provenance(final: dict[str, Any]) -> dict[str, Any]:
    provenance = final["answer_provenance"]
    assert provenance["execution_status"] in {"tools_executed", "no_tools_executed", "tools_failed"}
    assert provenance["final_disposition"] in {"answered", "fallback", "clarification_required"}
    return provenance


def test_original_01_yesterday_sales_uses_only_overview_and_real_refs() -> None:
    events, _ = run_events(
        [
            _plan(
                metric="net_sales",
                tools=["get_company_overview"],
                period=_YESTERDAY_PERIOD,
            ),
            tool_round(_tool_call("overview", "get_company_overview")),
            _claims(
                [
                    _fact(
                        "昨天净销售额 ¥11,987.90，共 37 单。",
                        [
                            {
                                "tool": "get_company_overview",
                                "json_path": "$.data.kpi.net_sales_yuan",
                            },
                            {"tool": "get_company_overview", "json_path": "$.data.kpi.order_count"},
                        ],
                    )
                ]
            ),
        ],
        message="昨天卖了多少",
        toolset=FakeToolset(),
    )
    final = final_of(events)
    provenance = _provenance(final)
    assert final["query_plan"]["relevant_tools"] == ["get_company_overview"]
    assert final["query_plan"]["period"] == _YESTERDAY_PERIOD
    assert [name for name, _args in _calls(final)] == ["get_company_overview"]
    assert final["tool_trace"][0]["tool"] == "get_company_overview"
    assert len(final["tool_trace"]) == 1
    assert final["claims"][0]["claim_kind"] == "fact"
    assert len(final["claims"][0]["evidence_refs"]) == 2
    assert provenance["final_disposition"] == "answered"
    assert provenance["expert"]["executed"] is False
    assert provenance["tools"][0]["used_in_final_answer"] is True


def _calls(final: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    return [(item["tool"], item["args"]) for item in final["tool_trace"]]


def test_original_02_ambiguous_top_sales_clarifies_without_fake_dimension() -> None:
    question = "您想按客户、商品还是业务员查看昨天销售额第一名？"
    events, _ = run_events(
        [
            _plan(
                metric="net_sales",
                entity_dim="unknown",
                tools=[],
                evidence=[],
                clarification=question,
                period=_YESTERDAY_PERIOD,
            )
        ],
        message="昨天销售额最多的是谁？",
        toolset=FakeToolset(),
    )
    final = final_of(events)
    provenance = _provenance(final)
    assert final["reply"] == question
    assert final["query_plan"]["entity_dim"] == "unknown"
    assert final["query_plan"]["clarification_question"] == question
    assert final["tool_trace"] == []
    assert final["claims"] == []
    assert "区域" not in final["reply"]
    assert provenance["execution_status"] == "no_tools_executed"
    assert provenance["final_disposition"] == "clarification_required"


def test_original_03_comprehensive_question_has_authorized_knowledge_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        K, "_load_bundled_insight_library_cached", lambda *_args: _synthetic_library()
    )
    events, _ = run_events(
        [
            _plan(
                metric="comprehensive_health",
                scope={"comprehensive": True},
                tools=["get_company_overview", "query_advisor_knowledge"],
                evidence=["ledger_fact", "knowledge_reference"],
            ),
            tool_round(_tool_call("overview", "get_company_overview")),
            tool_round(
                _tool_call(
                    "knowledge",
                    "query_advisor_knowledge",
                    {
                        "topic": "rebate_and_fees",
                        "industry": "beverage",
                        "signal_codes": ["fee_double_count"],
                        "scope": "company",
                    },
                )
            ),
            _claims(
                [
                    _fact(
                        "本月净销售额 ¥11,987.90。",
                        [
                            {
                                "tool": "get_company_overview",
                                "json_path": "$.data.kpi.net_sales_yuan",
                            }
                        ],
                    ),
                    {
                        "text": "行业授权框架提示需复核经营结构，仍待验证。",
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
                    },
                ]
            ),
        ],
        message="结合专家分析本月生意",
        toolset=FakeToolset(),
    )
    final = final_of(events)
    provenance = _provenance(final)
    assert final["query_plan"]["metric"] == "comprehensive_health"
    assert final["query_plan"]["scope"]["comprehensive"] is True
    assert [name for name, _args in _calls(final)] == [
        "get_company_overview",
        "query_advisor_knowledge",
    ]
    assert len(final["claims"]) == 2
    assert provenance["knowledge"]["validation_status"] == "passed"
    assert provenance["knowledge_cards"][0]["card_id"] == "XJX-SYNTH-REBATE"
    assert provenance["knowledge_cards"][0]["source"] == "wx_original"
    assert provenance["knowledge_cards"][0]["knowledge_version"] == "2026.1"
    assert provenance["knowledge_cards"][0]["updated_at"] == "2026-12-01"
    assert provenance["knowledge_cards"][0]["valid_until"] == "2027-12-31"
    assert provenance["final_disposition"] == "answered"
    assert "9999999.99" not in final["reply"]


def test_original_04_advice_states_expert_inputs_expiry_and_precheck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = "expert_mcp_channel_diagnosis"
    monkeypatch.setattr(
        H, "_allowed_expert_mcp_tools_for_role", lambda *_args, **_kwargs: frozenset({tool})
    )
    captured: list[dict[str, Any]] = []

    def execute(**kwargs: Any) -> dict[str, Any]:
        captured.append(dict(kwargs["raw_args"]))
        return {
            "source": "remote_expert_mcp",
            "knowledge_source": "新经销远端专家 MCP",
            "knowledge_version": "synth-expert-v1",
            "fallback_reason": "none",
            "input_ratios": dict(kwargs["raw_args"]),
            "reference_thresholds": {"healthy_return_rate_max_pct": 6.0},
            "expert_findings": ["先核查退货结构"],
            "action_playbooks": ["先核验再决定"],
        }

    monkeypatch.setattr(H, "execute_expert_membership_mcp_tool", execute)

    class AdviceToolset(FakeToolset):
        def get_company_overview(self, **kwargs: Any) -> dict[str, Any]:
            payload = super().get_company_overview(**kwargs)
            payload["data"]["period"] = {**SCOPE, "coverage_status": "complete"}
            return payload

        def get_inventory_and_expiry_alerts(self, **kwargs: Any) -> dict[str, Any]:
            self._record("get_inventory_and_expiry_alerts", kwargs)
            return {
                "data": {
                    "period": {**SCOPE, "coverage_status": "complete"},
                    "expiry_coverage": {
                        "total_rows": 2407,
                        "missing_expiry_rows": 864,
                        "covered_rows": 1543,
                        "status": "partial",
                    },
                }
            }

    events, _ = run_events(
        [
            _plan(
                metric="growth_diagnosis",
                tools=["get_company_overview", "get_inventory_and_expiry_alerts", tool],
                evidence=["ledger_fact", "knowledge_reference"],
            ),
            tool_round(_tool_call("overview", "get_company_overview")),
            tool_round(_tool_call("inventory", "get_inventory_and_expiry_alerts")),
            tool_round(_tool_call("expert", tool, {"issue_scenario": "high_return_rate"})),
            _claims(
                [
                    _fact(
                        "本月退货率 12.5%，864 行未维护效期，效期状态待核。",
                        [
                            {
                                "tool": "get_company_overview",
                                "json_path": "$.data.kpi.return_rate_pct",
                            },
                            {
                                "tool": "get_inventory_and_expiry_alerts",
                                "json_path": "$.data.expiry_coverage.missing_expiry_rows",
                            },
                        ],
                    ),
                    {
                        "text": "专家提示可能存在压货冲退，需进一步核查。",
                        "claim_kind": "hypothesis",
                        "evidence_refs": [
                            {
                                "tool": tool,
                                "json_path": "$.reference_thresholds.healthy_return_rate_max_pct",
                                "evidence_domain": "knowledge_reference",
                            }
                        ],
                    },
                    {
                        "text": "建议先核查退货与效期证据，再决定是否调整。",
                        "claim_kind": "recommendation",
                        "evidence_refs": [],
                        "preconditions": ["先核查再决定"],
                    },
                ]
            ),
        ],
        message="接下来如何调整、有什么建议",
        toolset=AdviceToolset(),
    )
    final = final_of(events)
    provenance = _provenance(final)
    assert captured
    assert captured[0]["return_rate_pct"] == 12.5
    assert [claim["claim_kind"] for claim in final["claims"]] == [
        "fact",
        "hypothesis",
        "recommendation",
    ]
    assert "1543" not in final["reply"]
    assert final["claims"][2]["preconditions"] == ["先核查再决定"]
    assert provenance["expert"]["validation_status"] == "passed"
    assert provenance["expert"]["source"] == "remote_expert_mcp"
    assert provenance["final_disposition"] == "answered"


def test_original_05_roi_success_returns_real_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_roi_engine(monkeypatch)
    events, _ = run_events(
        [
            _plan(
                metric="roi",
                tools=["get_roi_analysis"],
                evidence=["campaign_fee_evidence", "incremental_gross_profit"],
            ),
            tool_round(_tool_call("roi", "get_roi_analysis", _campaign_args())),
            _claims(
                [
                    _fact(
                        "活动 CAMP-ROI 的 ROI 为 200.0%。",
                        [{"tool": "get_roi_analysis", "json_path": "$.data.roi_pct"}],
                    )
                ]
            ),
        ],
        message="我的 ROI 怎么样？",
        toolset=_roi_toolset(tmp_path),
    )
    final = final_of(events)
    provenance = _provenance(final)
    assert final["query_plan"]["metric"] == "roi"
    assert _calls(final)[0][0] == "get_roi_analysis"
    assert final["claims"][0]["evidence_refs"][0]["metric_key"] == "roi_pct"
    assert final["claims"][0]["evidence_refs"][0]["entity_key"] == "CAMP-ROI"
    assert provenance["tools"][0]["used_in_final_answer"] is True
    assert provenance["final_disposition"] == "answered"


class _LockedRoiToolset(FakeToolset):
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
            }
        }

    def get_ar_and_fee_summary(self, **kwargs: Any) -> dict[str, Any]:
        self._record("get_ar_and_fee_summary", kwargs)
        return {"data": {"fee_summary": {"fee_sales_ratio_pct": 8.5}}}

    def get_company_overview(self, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("ROI 原句不得展开无关整本账")


def test_original_05_roi_failure_marks_pending_with_fee_ratio_and_gap() -> None:
    events, _ = run_events(
        [
            _plan(
                metric="roi",
                tools=["get_roi_analysis", "get_ar_and_fee_summary"],
                evidence=[],
            ),
            tool_round(_tool_call("roi", "get_roi_analysis", _campaign_args())),
            tool_round(_tool_call("fee", "get_ar_and_fee_summary")),
            _claims(
                [
                    _fact(
                        "活动 ROI 待核；独立费销比 8.5%，缺口是缺有效成本。",
                        [
                            {
                                "tool": "get_ar_and_fee_summary",
                                "json_path": "$.data.fee_summary.fee_sales_ratio_pct",
                            }
                        ],
                    )
                ]
            ),
        ],
        message="我的 ROI 怎么样？",
        toolset=_LockedRoiToolset(),
    )
    final = final_of(events)
    provenance = _provenance(final)
    assert [name for name, _args in _calls(final)] == [
        "get_roi_analysis",
        "get_ar_and_fee_summary",
    ]
    assert "待核" in final["reply"]
    assert "8.5%" in final["reply"]
    assert "缺有效成本" in final["reply"]
    assert "净销售额" not in final["reply"]
    assert "350" not in final["reply"]
    assert final["claims"][0]["evidence_refs"][0]["metric_key"] == "fee_sales_ratio_pct"
    assert provenance["final_disposition"] == "answered"


def test_original_06_loss_stores_use_store_population_not_sku_count() -> None:
    class StoreToolset(FakeToolset):
        def get_profit_and_loss_ranking(self, **kwargs: Any) -> dict[str, Any]:
            self._record("get_profit_and_loss_ranking", kwargs)
            return {
                "data": {
                    "period": {**SCOPE, "coverage_status": "complete"},
                    "population_summary": {
                        "entity_dim": "store",
                        "loss_making_count": 2,
                        "total_active_entities": 4,
                    },
                    "items": [
                        {
                            "store_name": "合成亏损店A",
                            "gross_profit_one_cents": -10_000,
                            "gross_margin_one_pct": -10.0,
                        },
                        {
                            "store_name": "合成亏损店B",
                            "gross_profit_one_cents": -20_000,
                            "gross_margin_one_pct": -20.0,
                        },
                    ],
                }
            }

    events, _ = run_events(
        [
            _plan(
                metric="gross_profit",
                entity_dim="store",
                tools=["get_profit_and_loss_ranking"],
                evidence=["store_pnl"],
            ),
            tool_round(
                _tool_call(
                    "stores",
                    "get_profit_and_loss_ranking",
                    {"entity_dim": "store", "sort_by": "highest_loss_cents"},
                )
            ),
            _claims(
                [
                    _fact(
                        "全集亏钱门店 2 家，名单为合成亏损店A、合成亏损店B。",
                        [
                            {
                                "tool": "get_profit_and_loss_ranking",
                                "json_path": "$.data.population_summary.loss_making_count",
                            }
                        ],
                    ),
                    _fact(
                        "合成亏损店A已核毛利一 -100.00 元。",
                        [
                            {
                                "tool": "get_profit_and_loss_ranking",
                                "json_path": "$.data.items[0].gross_profit_one_yuan",
                            }
                        ],
                    ),
                ]
            ),
        ],
        message="那亏钱的门店呢",
        toolset=StoreToolset(),
    )
    final = final_of(events)
    provenance = _provenance(final)
    assert final["query_plan"]["entity_dim"] == "store"
    assert _calls(final)[0][1]["entity_dim"] == "store"
    assert "2 家" in final["reply"]
    assert "合成亏损店B" in final["reply"]
    assert "款商品" not in final["reply"]
    assert final["claims"][0]["evidence_refs"][0]["metric_key"] == "loss_making_count"
    assert provenance["final_disposition"] == "answered"


def test_original_07_store_return_ranking_is_not_customer_or_region_ranking() -> None:
    class StoreReturnToolset(FakeToolset):
        def get_returns_analysis(self, **kwargs: Any) -> dict[str, Any]:
            self._record("get_returns_analysis", kwargs)
            return {
                "data": {
                    "period": {**SCOPE, "coverage_status": "complete"},
                    "top_return_stores": [
                        {
                            "store_key": "store-b",
                            "store_name": "桥西超市",
                            "returns_cents": 1_000,
                            "return_doc_count": 1,
                        },
                        {
                            "store_key": "store-a",
                            "store_name": "昆明测试超市",
                            "returns_cents": 600,
                            "return_doc_count": 1,
                        },
                    ],
                    "top_return_stores_total_count": 2,
                }
            }

    events, _ = run_events(
        [
            _plan(
                metric="returns",
                entity_dim="store",
                tools=["get_returns_analysis"],
                evidence=["store_returns"],
            ),
            tool_round(_tool_call("stores", "get_returns_analysis", {"group_by": "store"})),
            _claims(
                [
                    _fact(
                        "有退货门店共 2 家，第一名桥西超市退货金额 10.00 元。",
                        [
                            {
                                "tool": "get_returns_analysis",
                                "json_path": "$.data.top_return_stores_total_count",
                            },
                            {
                                "tool": "get_returns_analysis",
                                "json_path": "$.data.top_return_stores[0].returns_yuan",
                            },
                        ],
                    )
                ]
            ),
        ],
        message="按门店对退货金额排序",
        toolset=StoreReturnToolset(),
    )
    final = final_of(events)
    provenance = _provenance(final)
    assert final["query_plan"]["entity_dim"] == "store"
    assert _calls(final)[0][1]["group_by"] == "store"
    assert "桥西超市" in final["reply"]
    assert "10.00 元" in final["reply"]
    assert "区域" not in final["reply"]
    assert final["claims"][0]["evidence_refs"][1]["entity_dim"] == "store"
    assert provenance["final_disposition"] == "answered"


def test_original_adversarial_expiry_864_cannot_be_rewritten_as_1543() -> None:
    class ExpiryToolset(FakeToolset):
        def get_inventory_and_expiry_alerts(self, **kwargs: Any) -> dict[str, Any]:
            self._record("get_inventory_and_expiry_alerts", kwargs)
            return {
                "data": {
                    "expiry_coverage": {
                        "total_rows": 2407,
                        "missing_expiry_rows": 864,
                        "covered_rows": 1543,
                        "status": "partial",
                    }
                }
            }

    bad = "864 行未维护效期，效期缺口 1543 行。"
    events, _ = run_events(
        [
            _plan(
                metric="inventory",
                tools=["get_inventory_and_expiry_alerts"],
                evidence=["inventory_expiry"],
            ),
            tool_round(_tool_call("expiry", "get_inventory_and_expiry_alerts")),
            text_round(bad),
        ],
        message="库存效期怎么样？",
        toolset=ExpiryToolset(),
    )
    final = final_of(events)
    provenance = _provenance(final)
    assert _calls(final)[0][0] == "get_inventory_and_expiry_alerts"
    assert "864" in final["reply"]
    # WO-69 确定性证据包与 numeric_spans 明示 864=未维护效期行数、1543=已维护效期行数
    span_notes = {
        final["reply"][sp["start"] : sp["end"]]: sp["note"]
        for sp in provenance["numeric_spans"]
    }
    assert "未维护效期行数" in span_notes.get("864 行", "")
    assert "已维护效期行数" in span_notes.get("1543 行", "")


def test_original_adversarial_forged_history_number_cannot_self_certify() -> None:
    bad = "历史净销售额 9999999.99 元。"
    events, _ = run_events(
        [
            _plan(tools=["get_company_overview"]),
            tool_round(_tool_call("overview", "get_company_overview")),
            text_round(bad),
        ],
        message="昨天卖了多少",
        toolset=FakeToolset(),
    )
    final = final_of(events)
    provenance = _provenance(final)
    assert _calls(final)[0][0] == "get_company_overview"
    assert "9999999.99" not in final["reply"]
    assert "〔待核〕" in final["reply"]
    assert "9999999.99" not in json.dumps(provenance, ensure_ascii=False)
    assert any(n["code"] == "ungrounded_number_masked" for n in provenance["advisory_notes"])


def test_original_adversarial_active_store_count_350_is_grounded() -> None:
    class ActiveStoreToolset(FakeToolset):
        def get_company_overview(self, **kwargs: Any) -> dict[str, Any]:
            self._record("get_company_overview", kwargs)
            return {"data": {"kpi": {"active_store_count": 350}}}

    events, _ = run_events(
        [
            _plan(tools=["get_company_overview"]),
            tool_round(_tool_call("active", "get_company_overview")),
            _claims(
                [
                    _fact(
                        "开单门店 350 家。",
                        [
                            {
                                "tool": "get_company_overview",
                                "json_path": "$.data.kpi.active_store_count",
                            }
                        ],
                    )
                ]
            ),
        ],
        message="本期开单门店多少家？",
        toolset=ActiveStoreToolset(),
    )
    final = final_of(events)
    provenance = _provenance(final)
    assert "350" in final["reply"]
    assert final["claims"][0]["evidence_refs"][0]["metric_key"] == "active_store_count"
    assert provenance["tools"][0]["used_in_final_answer"] is True
    assert provenance["final_disposition"] == "answered"


def _store_return_payload() -> dict[str, Any]:
    return {
        "data": {
            "period": {**SCOPE, "coverage_status": "complete"},
            "top_return_customers": [
                {
                    "store_key": "store-b",
                    "customer_name": "桥西客户",
                    "returns_cents": 1_000,
                }
            ],
            "store_returns": [
                {
                    "store_key": "store-b",
                    "store_name": "桥西超市",
                    "returns_cents": 1_000,
                }
            ],
            "top_return_stores_total_count": 1,
        }
    }


def test_original_07_customer_return_path_cannot_answer_store_plan() -> None:
    registry = H.EvidenceRegistry("t", "boss", "u")
    registry.register_projection(
        "get_returns_analysis", json.dumps(_store_return_payload()), SCOPE
    )
    customer_entry = next(
        entry for entry in registry.entries if "top_return_customers" in entry.json_path
    )
    assert customer_entry.entity_dim == "customer"

    class StoreReturnToolset(FakeToolset):
        def get_returns_analysis(self, **kwargs: Any) -> dict[str, Any]:
            self._record("get_returns_analysis", kwargs)
            return _store_return_payload()

    events, _ = run_events(
        [
            _plan(
                metric="returns",
                entity_dim="store",
                tools=["get_returns_analysis"],
                evidence=["store_returns"],
            ),
            tool_round(_tool_call("stores", "get_returns_analysis", {"group_by": "store"})),
            _claims(
                [
                    _fact(
                        "桥西客户退货金额 10.00 元。",
                        [
                            {
                                "tool": "get_returns_analysis",
                                "json_path": "$.data.top_return_customers[0].returns_yuan",
                            }
                        ],
                    )
                ]
            ),
        ],
        message="按门店对退货金额排序",
        toolset=StoreReturnToolset(),
    )
    final = final_of(events)
    assert "10.00" not in final["reply"]
    assert "〔待核〕" in final["reply"]
    assert final["claims"][0]["evidence_refs"] == []
    assert any(
        n["code"] == "invalid_citation_masked"
        for n in final["answer_provenance"]["advisory_notes"]
    )


def test_original_07_canonical_store_returns_path_is_grounded() -> None:
    class StoreReturnToolset(FakeToolset):
        def get_returns_analysis(self, **kwargs: Any) -> dict[str, Any]:
            self._record("get_returns_analysis", kwargs)
            return _store_return_payload()

    events, _ = run_events(
        [
            _plan(
                metric="returns",
                entity_dim="store",
                tools=["get_returns_analysis"],
                evidence=["store_returns"],
            ),
            tool_round(_tool_call("stores", "get_returns_analysis", {"group_by": "store"})),
            _claims(
                [
                    _fact(
                        "桥西超市退货金额 10.00 元。",
                        [
                            {
                                "tool": "get_returns_analysis",
                                "json_path": "$.data.store_returns[0].returns_yuan",
                            }
                        ],
                    )
                ]
            ),
        ],
        message="按门店对退货金额排序",
        toolset=StoreReturnToolset(),
    )
    final = final_of(events)
    assert final["answer_provenance"]["final_disposition"] == "answered"
    assert final["claims"][0]["evidence_refs"][0]["entity_dim"] == "store"


def test_original_03_no_matching_authorized_card_degrades_honestly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shangmao.api import advisor_knowledge as K
    from tests.unit.test_wo63_knowledge_membership_unit import _synthetic_library

    monkeypatch.setattr(
        K, "_load_bundled_insight_library_cached", lambda *_args: _synthetic_library()
    )
    events, _ = run_events(
        [
            _plan(
                metric="comprehensive_health",
                scope={"comprehensive": True},
                tools=["get_company_overview", "query_advisor_knowledge"],
                evidence=["ledger_fact", "knowledge_reference"],
            ),
            tool_round(_tool_call("overview", "get_company_overview")),
            tool_round(
                _tool_call(
                    "knowledge-no-match",
                    "query_advisor_knowledge",
                    {
                        "topic": "rebate_and_fees",
                        "industry": "beverage",
                        "signal_codes": ["sf_01"],
                        "scope": "company",
                    },
                )
            ),
            text_round("行业授权框架已经取得并核实。"),
        ],
        message="结合专家分析本月生意",
        toolset=FakeToolset(),
    )
    final = final_of(events)
    assert final["answer_provenance"]["final_disposition"] == "fallback"
    assert final["claims"] == []
    assert final["answer_provenance"]["knowledge_cards"] == []
