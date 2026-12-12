"""WO-49：门店、SKU、账期、规则与诊断证据须绑定本地缓存。"""

from __future__ import annotations

from decimal import Decimal

import pytest

from shangmao.api.cloud_advisor import compute_canonical_signal_hash
from shangmao.api.cockpit_schemas import (
    AdvisorChatResponse,
    AdvisorDocRef,
    AdvisorKnowledgeItem,
    AdvisorMetric,
    AdvisorScope,
    AdvisorSignal,
)

pytestmark = pytest.mark.unit


def _scope(**overrides: str | None) -> AdvisorScope:
    values: dict[str, object] = {
        "period_start": "2026-11-01",
        "period_end": "2026-12-01",
        "as_of_date": "2026-11-30",
        "category": "乳制品",
        "sku": "SKU-A",
        "store_key": "STORE-001",
    }
    values.update(overrides)
    return AdvisorScope.model_validate(values)


def _rule(summary: str = "动销率连续两期低于60%的门店触发补货评审。") -> AdvisorKnowledgeItem:
    return AdvisorKnowledgeItem(
        kind="company_rule",
        title="补货评审规则",
        summary=summary,
        authority_label="公司规则",
        source_ref="rule://replenish-review",
    )


def _metric(entity_key: str = "SKU-A", delta: str = "-6.5") -> AdvisorMetric:
    return AdvisorMetric(
        label="动销率",
        value="48.2%",
        sub="环比 -6.5pp",
        tone="warn",
        signal=AdvisorSignal(
            code="sku_distribution_rate",
            delta=Decimal(delta),
            entity=("SKU", entity_key),
            denominator="stores",
        ),
    )


def _draft(**overrides: object) -> AdvisorChatResponse:
    values: dict[str, object] = {
        "intent": "replenish_review",
        "intent_label": "补货评审",
        "engine_mode": "deterministic",
        "role": "boss",
        "role_label": "老板",
        "reply": "本期 3 家门店触发补货评审线。",
        "bullets": ["STORE-001 动销率 48.2%，低于 60% 评审线。"],
        "doc_refs": [AdvisorDocRef(label="销售订单", doc_ref="table:sales_order")],
        "metrics": [_metric()],
        "judgment_context": [_rule()],
        "query_scope": _scope(),
    }
    values.update(overrides)
    return AdvisorChatResponse.model_validate(values)


def _hash(
    draft: AdvisorChatResponse | None = None,
    *,
    period_start: str = "2026-11-01",
    period_end: str = "2026-11-30",
    as_of_date: str = "2026-11-30",
    filters_sig: str = "category=乳制品|sku=SKU-A|store=STORE-001",
    prev_intent: str = "sku_distribution",
    followup_focus: str = "sku_drilldown",
    question_focus: str = "为什么动销率掉",
) -> str:
    return compute_canonical_signal_hash(
        local_draft=draft if draft is not None else _draft(),
        period_start=period_start,
        period_end=period_end,
        as_of_date=as_of_date,
        filters_sig=filters_sig,
        prev_intent=prev_intent,
        followup_focus=followup_focus,
        question_focus=question_focus,
    )


def test_repeated_same_question_returns_identical_hash() -> None:
    """同问题重复查询：入参完全一致时摘要必须稳定可复现。"""
    h1 = _hash(_draft())
    h2 = _hash(_draft())
    assert h1 == h2
    assert len(h1) == 64
    int(h1, 16)  # 必须是十六进制摘要


def test_store_difference_changes_hash() -> None:
    """不同门店（query_scope.store_key）必须产出不同摘要。"""
    base = _hash()
    other = _hash(_draft(query_scope=_scope(store_key="STORE-002")))
    assert other != base


def test_sku_difference_changes_hash() -> None:
    """不同 SKU（query_scope.sku 与指标信号实体）必须产出不同摘要。"""
    base = _hash()
    assert _hash(_draft(query_scope=_scope(sku="SKU-B"))) != base
    assert _hash(_draft(metrics=[_metric(entity_key="SKU-B")])) != base


def test_period_difference_changes_hash() -> None:
    """不同账期（函数入参或 query_scope 日期）必须产出不同摘要。"""
    base = _hash()
    assert (
        _hash(period_start="2026-12-01", period_end="2026-12-31", as_of_date="2026-12-31")
        != base
    )
    assert _hash(_draft(query_scope=_scope(
        period_start="2026-10-01",
        period_end="2026-10-31",
        as_of_date="2026-10-31",
    ))) != base


def test_rule_body_change_changes_hash() -> None:
    """同一条规则（同 title/source_ref）改正文 summary 必须产出不同摘要。"""
    base = _hash()
    revised = _draft(judgment_context=[_rule(summary="动销率连续两期低于55%的门店触发补货评审。")])
    assert _hash(revised) != base


def test_diagnosis_evidence_change_changes_hash() -> None:
    """诊断依据变化（bullets/doc_refs/指标信号值）必须产出不同摘要。"""
    base = _hash()
    assert _hash(_draft(bullets=["STORE-001 动销率 47.1%，低于 60% 评审线。"])) != base
    assert _hash(_draft(doc_refs=[AdvisorDocRef(
        label="销售订单", doc_ref="table:sales_order:2026-11",
    )])) != base
    assert _hash(_draft(metrics=[_metric(delta="-5.8")])) != base
