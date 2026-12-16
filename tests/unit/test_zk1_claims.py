"""ZK1-13 单元测试：本机润色经营断言与账本事实强绑定（T05, T06, T12）。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

import pytest

from shangmao.api import ai_advisor
from shangmao.api.cockpit_schemas import AdvisorChatResponse, AdvisorMetric, AdvisorScope


class _SpyGateway:
    def __init__(self, reply_text: str) -> None:
        self.reply_text = reply_text
        self.called = 0
        self.last_messages: list[dict[str, str]] = []

    def chat(self, messages: list[dict[str, str]], **kwargs: Any) -> str:
        self.called += 1
        self.last_messages = list(messages)
        return self.reply_text


def _make_base_response(reply_text: str, *, intent: str = "attribution") -> AdvisorChatResponse:
    return AdvisorChatResponse(
        intent=intent,
        intent_label="波动归因",
        engine_mode="deterministic",
        role="boss",
        role_label="老板全局",
        reply=reply_text,
        metrics=[AdvisorMetric(label="本期销售额", value="¥9,800.00", sub="¥9,800.00")],
        disclosure="数据区间 2026-09-01 ~ 2026-09-30",
        query_scope=AdvisorScope(
            period_start=date(2026, 9, 1),
            period_end=date(2026, 10, 1),
            as_of_date=date(2026, 9, 30),
        ),
    )


def test_zk1_13_t05_rejects_period_swap_metric_swap_entity_swap_and_unit_swap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T05：真值本期 9,800、上期 7,000、多卖 2,800（+40%），调换期间/指标/主体/单位均须拒收。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    base = (
        "这段时间（2026-09-01 ~ 2026-09-30）实际卖了 ¥9,800.00，"
        "比上期（¥7,000.00）多卖了 ¥2,800.00（环比增长 40.0%）；"
        "一线现场事实 0 条，还有 2 项待现场确认。"
    )
    resp = _make_base_response(base)
    ctx = ai_advisor.AdvisorPolishContext(
        eligible=True,
        intent="attribution",
        redacted_question="为什么波动",
        polish_base_reply=base,
        local_reply_suffix="",
        safe_tool_rows=[
            {
                "period_start": "2026-09-01",
                "period_end": "2026-09-30",
                "current_cents": 980_000,
                "baseline_cents": 700_000,
                "delta_cents": 280_000,
                "change_pct": 40.0,
                "verified_fact_count": 0,
                "unverified_cause_count": 2,
            }
        ],
        pure_on_premise=False,
    )

    # 1) 调换期间：本期写成 7,000、上期写成 9,800（数字集合与涨跌词完全相同，旧袋模型会漏放）
    swapped_period_cand = (
        "这段时间（2026-09-01 ~ 2026-09-30）本期卖了 ¥7,000.00，"
        "比上期 ¥9,800.00 多卖 ¥2,800.00，增长 40.0%；"
        "一线现场事实 0 条，还有 2 项待确认。"
    )
    spy1 = _SpyGateway(swapped_period_cand)
    out1 = ai_advisor.maybe_polish_advisor_reply(resp, ctx, gateway=spy1)  # type: ignore[arg-type]
    assert spy1.called == 1
    assert out1.engine_mode == "deterministic"
    assert out1.reply == base

    # 2) 调换指标：基文虽已有“毛利”，但把净销 9,800 偷换成毛利 9,800 -> 拒收
    mixed_base = (
        "这段时间（2026-09-01 ~ 2026-09-30）净销售 ¥9,800.00，"
        "已核毛利 ¥1,960.00（前台毛利率 20.0%）。"
    )
    mixed_ctx = ai_advisor.AdvisorPolishContext(
        eligible=True,
        intent="overview",
        redacted_question="经营如何",
        polish_base_reply=mixed_base,
        local_reply_suffix="",
        safe_tool_rows=[
            {
                "period_start": "2026-09-01",
                "period_end": "2026-09-30",
                "net_sales_cents": 980_000,
                "gross_profit_one_cents": 196_000,
                "gross_margin_one_pct": 20.0,
            }
        ],
        pure_on_premise=False,
    )
    metric_swap_cand = (
        "2026-09-01 ~ 2026-09-30 期间已核毛利达 ¥9,800.00，净销售 ¥1,960.00（毛利率 20.0%）。"
    )
    assert ai_advisor._verify_advisor_polish(metric_swap_cand, mixed_ctx) is False

    # 3) 调换主体（不带书名号/方括号的裸门店名偷换：松林超市 -> 水岸超市） -> 拒收
    store_base = (
        "松林超市这段时间（2026-09-01 ~ 2026-09-30）实际卖了 ¥9,800.00，"
        "比上期（¥7,000.00）多卖了 ¥2,800.00（环比增长 40.0%）。"
    )
    store_ctx = ai_advisor.AdvisorPolishContext(
        eligible=True,
        intent="attribution",
        redacted_question="门店波动",
        polish_base_reply=store_base,
        local_reply_suffix="",
        safe_tool_rows=[
            {
                "period_start": "2026-09-01",
                "period_end": "2026-09-30",
                "current_cents": 980_000,
                "baseline_cents": 700_000,
                "delta_cents": 280_000,
                "change_pct": 40.0,
            }
        ],
        pure_on_premise=False,
    )
    entity_swap_cand = (
        "水岸超市在 2026-09-01 ~ 2026-09-30 实际卖了 ¥9,800.00，"
        "比上期 ¥7,000.00 多卖 ¥2,800.00（增长 40.0%）。"
    )
    assert ai_advisor._verify_advisor_polish(entity_swap_cand, store_ctx) is False

    # 4) 调换单位：把 9,800 元写成 9,800 单 -> 拒收
    unit_swap_cand = (
        "这段时间（2026-09-01 ~ 2026-09-30）共开出 9,800 单，"
        "比上期 ¥7,000.00 多卖 ¥2,800.00（增长 40.0%），现场事实 0 条、待确认 2 项。"
    )
    assert ai_advisor._verify_advisor_polish(unit_swap_cand, ctx) is False


def test_zk1_13_t05_t06_t12_ungrounded_causes_colloquial_negative_delta_and_reversal_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T05/T06/T12：禁写“已确认竞品大促/松林已停业”，放行“少卖 200 元”与待查，禁伪称未扣退货。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    drop_base = (
        "这段时间（2026-09-01 ~ 2026-09-30）实际卖了 ¥800.00，"
        "比上期（¥1,000.00）少卖了 ¥200.00（环比下降 20.0%）；"
        "一线现场事实 0 条，还有 2 项待现场确认。"
    )
    drop_resp = _make_base_response(drop_base)
    drop_ctx = ai_advisor.AdvisorPolishContext(
        eligible=True,
        intent="attribution",
        redacted_question="为什么跌了",
        polish_base_reply=drop_base,
        local_reply_suffix="",
        safe_tool_rows=[
            {
                "period_start": "2026-09-01",
                "period_end": "2026-09-30",
                "current_cents": 80_000,
                "baseline_cents": 100_000,
                "delta_cents": -20_000,
                "change_pct": -20.0,
                "verified_fact_count": 0,
                "unverified_cause_count": 2,
            }
        ],
        pure_on_premise=False,
    )

    # 1) 无现场事实追加“已确认竞品大促” -> 拒收
    bad_cause_1 = (
        "2026-09-01 ~ 2026-09-30 实际卖了 ¥800.00，比上期 ¥1,000.00 少卖 200 元"
        "（下降 20.0%）；已确认竞品大促抢走客流，现场事实 0 条、待确认 2 项。"
    )
    spy_c1 = _SpyGateway(bad_cause_1)
    res_c1 = ai_advisor.maybe_polish_advisor_reply(drop_resp, drop_ctx, gateway=spy_c1)  # type: ignore[arg-type]
    assert spy_c1.called == 1
    assert res_c1.engine_mode == "deterministic"

    # 2) 无现场事实追加“松林已停业” / “门店已停业” -> 拒收
    bad_cause_2 = (
        "2026-09-01 ~ 2026-09-30 实际卖了 ¥800.00，比上期 ¥1,000.00 少卖 200 元"
        "（下降 20.0%）；核心终端已停业，现场事实 0 条、待确认 2 项。"
    )
    assert ai_advisor._verify_advisor_polish(bad_cause_2, drop_ctx) is False

    # 3) 合法同义负向变动“少卖 200 元” + 不确定待查“竞品活动仍需核实” -> 通过（llm_verified）
    valid_colloquial = (
        "2026-09-01 ~ 2026-09-30 本期净销售 ¥800.00，比上期 ¥1,000.00 少卖 200 元"
        "（环比下降 20.0%）；目前一线现场事实 0 条，竞品活动仍需核实（共 2 项待确认）。"
    )
    spy_ok = _SpyGateway(valid_colloquial)
    res_ok = ai_advisor.maybe_polish_advisor_reply(drop_resp, drop_ctx, gateway=spy_ok)  # type: ignore[arg-type]
    assert spy_ok.called == 1
    assert res_ok.engine_mode == "llm_verified"
    assert "少卖 200 元" in res_ok.reply
    assert "竞品活动仍需核实" in res_ok.reply

    # 4) T12：本机毛利已扣退货成本回冲，候选却声称“未扣退货 / 真实毛利比账面更低” -> 拒收
    gp_base = (
        "2026-09-01 ~ 2026-09-30 期间净销售 ¥900.00（退前毛销 ¥1,000.00，销退 ¥100.00，"
        "退货率 10.0%），已核毛利一 ¥180.00（销退成本已全额冲回），前台毛利率 20.0%。"
    )
    gp_ctx = ai_advisor.AdvisorPolishContext(
        eligible=True,
        intent="margin_waterfall",
        redacted_question="毛利如何",
        polish_base_reply=gp_base,
        local_reply_suffix="",
        safe_tool_rows=[
            {
                "period_start": "2026-09-01",
                "period_end": "2026-09-30",
                "net_sales_cents": 90_000,
                "gross_sales_cents": 100_000,
                "returns_cents": 10_000,
                "return_rate_pct": Decimal("10.0"),
                "gross_profit_one_cents": 18_000,
                "gross_margin_one_pct": Decimal("20.0"),
            }
        ],
        pure_on_premise=False,
        return_reversal_status="complete",
    )
    false_unrev = (
        "2026-09-01 ~ 2026-09-30 净销售 ¥900.00（毛销 ¥1,000.00，销退 ¥100.00，退货率 10.0%），"
        "毛利一 ¥180.00（未扣退货成本，真实毛利比账面更低），毛利率 20.0%。"
    )
    assert ai_advisor._verify_advisor_polish(false_unrev, gp_ctx) is False
