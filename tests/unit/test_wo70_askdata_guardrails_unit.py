"""WO-70 智能问数交叉抗性审计极简闭环回归测试（Z01-Z06）。"""

from __future__ import annotations

import contextlib
import dataclasses
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from shangmao.api import advisor_evidence_pack as EP
from shangmao.api import advisor_harness as H
from shangmao.api.advisor_router import _normalize_dialect, preprocess_advisor_turn
from shangmao.api.cockpit_queries import CockpitFilters
from shangmao.mcp_server import tools as mcp_tools
from tests.unit.test_wo60_advisor_harness_unit import make_viewer
from tests.unit.test_wo69_stage2_evidence_pack_unit import _make_sample_registry_and_pack
from tests.unit.test_wo69_stage2_harness_e2e_unit import _run_harness_mock


def _make_two_store_pack() -> EP.EvidencePack:
    _, pack = _make_sample_registry_and_pack()
    store_recs = [
        r
        for r in pack.records
        if any(kv.entity_label in ("城东超市", "城西便利") for kv in r.key_values)
    ]
    store_pack = EP.EvidencePack()
    for r in store_recs:
        store_pack.add_record(dataclasses.replace(r, evidence_id=store_pack.next_id("L")))
    return store_pack


def test_z01_e01_to_e10_metric_period_and_entity_binding() -> None:
    store_pack = _make_two_store_pack()

    # E01 / E02: 正向精确核实保留
    e01 = EP.bind_and_mask_text("城东超市9月净销售额123456元 [L1]。", store_pack)
    assert "123456元" in e01.text
    assert e01.masked_count == 0
    assert e01.spans[0].status == "verified"
    assert e01.spans[0].evidence_id == "L1"

    e02 = EP.bind_and_mask_text("城西便利9月净销售额85000元 [L2]。", store_pack)
    assert "85000元" in e02.text
    assert e02.masked_count == 0
    assert e02.spans[0].status == "verified"
    assert e02.spans[0].evidence_id == "L2"

    # E03 / E04 / E09: 错数、跨月借数继续原位遮蔽
    for raw in (
        "城东超市9月净销售额95422元 [L1]。",
        "城东超市8月净销售额123456元 [L1]。",
        "城东超市9月净销售额85000元 [L1]。",
    ):
        res = EP.bind_and_mask_text(raw, store_pack)
        assert "〔待核〕" in res.text
        assert res.masked_count == 1
        assert all(s.status == "masked" for s in res.spans)

    # E05 / E06: 净销证据严禁给毛利、退货背书
    for wrong_metric in (
        "城东超市9月毛利123456元 [L1]。",
        "城东超市9月退货123456元 [L1]。",
    ):
        res = EP.bind_and_mask_text(wrong_metric, store_pack)
        assert "〔待核〕" in res.text
        assert res.masked_count == 1
        assert all(s.status == "masked" for s in res.spans)

    # E07: 整月证据严禁冒充单日或子区间实绩，但允许“截至9月30日”与完整月区间
    for sub_period in (
        "城东超市9月1日净销售额123456元 [L1]。",
        "城东超市9月1-5日净销售额123456元 [L1]。",
        "城东超市今天净销售额123456元 [L1]。",
    ):
        res = EP.bind_and_mask_text(sub_period, store_pack)
        assert "〔待核〕" in res.text
        assert res.masked_count == 1

    ok_as_of = EP.bind_and_mask_text("截至9月30日城东超市9月净销售额123456元 [L1]。", store_pack)
    assert ok_as_of.masked_count == 0
    assert ok_as_of.spans[0].status == "verified"

    ok_full_range = EP.bind_and_mask_text(
        "城东超市9月1日至9月30日净销售额123456元 [L1]。", store_pack
    )
    assert ok_full_range.masked_count == 0
    assert ok_full_range.spans[0].status == "verified"

    # E08: 同句双店金额对调严禁交叉借证据标绿
    e08 = EP.bind_and_mask_text(
        "城东超市9月净销售额85000元 [L1]，城西便利9月净销售额123456元 [L2]。",
        store_pack,
    )
    assert e08.masked_count == 2
    assert "85000" not in e08.text
    assert "123456" not in e08.text

    # E10: 点名错店引用他店证据不得仅标 value_only_match 保留错误正文
    e10 = EP.bind_and_mask_text("城东超市9月净销售额85000元 [L2]。", store_pack)
    assert "〔待核〕" in e10.text
    assert e10.masked_count == 1
    assert all(s.status == "masked" for s in e10.spans)


def test_z01_z03_company_wide_record_cannot_verify_single_warehouse_claim() -> None:
    _, pack = _make_sample_registry_and_pack()
    res = EP.bind_and_mask_text("东仓9月净销售额37万元 [L1]。", pack)
    assert "〔待核〕" in res.text
    assert res.masked_count == 1


def test_z02_ungrounded_company_verdict_without_tool_call_is_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(H, "read_tenant_byok_secret", lambda *_a, **_k: "sk-test")

    def _txt(content: str) -> dict[str, Any]:
        return {"choices": [{"message": {"role": "assistant", "content": content}}]}

    captured: list[dict[str, Any]] = []
    drop_res = _run_harness_mock(
        [
            _txt("本月净销售额明显下滑，主要由核心门店流失导致。"),
            _txt("本月净销售额明显下滑，主要由核心门店流失导致。"),
        ],
        tmp_path=tmp_path,
        message="本月净销售比上月跌了吗？",
        captured_requests=captured,
    )
    # 触发了首轮追问补查，且最终无账本证据时不得保留未核断言
    assert len(captured) == 2
    assert "明显下滑" not in drop_res.reply
    assert "待核" in drop_res.reply

    pos_res = _run_harness_mock(
        [_txt("本月毛利为正。"), _txt("本月毛利为正。")],
        tmp_path=tmp_path,
        message="本月毛利是否为正？",
    )
    assert "毛利为正" not in pos_res.reply
    assert "待核" in pos_res.reply

    # 纯方法问题不强制查账、不误杀
    method_reqs: list[dict[str, Any]] = []
    method_res = _run_harness_mock(
        [_txt("可以先检查客户补货频率与近期配送履约情况。")],
        tmp_path=tmp_path,
        message="如何看待客户流失问题？",
        captured_requests=method_reqs,
    )
    assert len(method_reqs) == 1
    assert "补货频率" in method_res.reply


def test_z03_warehouse_filter_fails_closed_across_harness_and_mcp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1) 未声明 warehouse 的库存工具收到 warehouse 入参时报错，禁止静默丢弃
    inv_spec = H.ALL_TOOL_SPECS["get_inventory_and_expiry_alerts"]
    args, err = H._sanitize_tool_args(inv_spec, {"warehouse": "东仓"}, {})
    assert args == {}
    assert err == "unsupported_argument:warehouse"
    assert "不支持按仓库" in H._invalid_args_message(err)

    # 2) 销售类工具传入 warehouse 时在 Harness 预检与 MCP 工具入口双重硬拦截
    for tool_name in (
        "get_company_overview",
        "get_weekly_trend",
        "get_top_products_and_customers",
    ):
        spec = H.ALL_TOOL_SPECS[tool_name]
        s_args, s_err = H._sanitize_tool_args(spec, {"warehouse": "甲仓"}, {})
        assert s_args == {}
        assert s_err == "unsupported_argument:warehouse"

    ts = object.__new__(mcp_tools.ShangmaoMcpToolset)
    viewer = make_viewer("boss")
    monkeypatch.setattr(ts, "_resolve_viewer", lambda: viewer)
    monkeypatch.setattr(ts, "_assert_zero_egress_allowed", lambda _v: None)
    for method_name in (
        "get_company_overview",
        "get_weekly_trend",
        "get_top_products_and_customers",
    ):
        with pytest.raises(ValueError, match="不支持按仓库"):
            getattr(ts, method_name)(warehouse="甲仓")


def test_z04_and_z05_compare_periods_and_pure_return_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ts = object.__new__(mcp_tools.ShangmaoMcpToolset)
    viewer = make_viewer("boss")
    monkeypatch.setattr(ts, "_resolve_viewer", lambda: viewer)
    monkeypatch.setattr(ts, "_eng", lambda: None)
    monkeypatch.setattr(ts, "_statement_timeout_ms", lambda: 5000)

    class _DummySession:
        def execute(self, sql: Any, params: dict[str, Any]) -> Any:
            sql_s = str(sql)
            k = params.get("k")

            class _Res:
                def __init__(self, vals: list[str]) -> None:
                    self._vals = vals

                def scalars(self) -> _Res:
                    return self

                def all(self) -> list[str]:
                    return self._vals

            if "canonical_key = :k" in sql_s:
                return _Res([k] if k in ("CK_RET", "CK_OK") else [])
            if "name = :k" in sql_s:
                if k == "纯退货甲店":
                    return _Res(["CK_RET"])
                if k == "正常乙店":
                    return _Res(["CK_OK"])
                if k == "重名便利店":
                    return _Res(["CK_A", "CK_B"])
            return _Res([])

    @contextlib.contextmanager
    def _fake_rls(*_args: Any, **_kwargs: Any) -> Iterator[_DummySession]:
        yield _DummySession()

    monkeypatch.setattr(mcp_tools, "rls_session", _fake_rls)
    monkeypatch.setattr(
        mcp_tools,
        "_resolve_cockpit_filters",
        lambda _s, _v, period_start="", period_end="", as_of_date="", **_kw: CockpitFilters(
            period_start=period_start,
            period_end=period_end,
            as_of_date=as_of_date or "2026-12-14",
        ),
    )

    def _fake_compare_metrics(
        _session: Any,
        _viewer: Any,
        flt: CockpitFilters,
        *,
        brand_keyword: str = "",
        route_name: str = "",
    ) -> dict[str, Any]:
        del brand_keyword, route_name
        if flt.store_key == "CK_RET":
            return {
                "period_start": flt.period_start,
                "period_end": flt.period_end,
                "gross_sales_cents": 0,
                "returns_cents": 700,
                "net_sales_cents": -700,
                "return_rate_pct": None,
                "order_count": 0,
                "active_stores": 0,
                "active_skus": 0,
                "_tx_line_count": 1,
                "gross_profit_one_cents": -200,
                "gross_margin_one_pct": None,
            }
        if flt.store_key in ("NO-SUCH", "__AMBIGUOUS_STORE__"):
            return {
                "period_start": flt.period_start,
                "period_end": flt.period_end,
                "gross_sales_cents": 0,
                "returns_cents": 0,
                "net_sales_cents": 0,
                "return_rate_pct": None,
                "order_count": 0,
                "active_stores": 0,
                "active_skus": 0,
                "_tx_line_count": 0,
                "gross_profit_one_cents": 0,
                "gross_margin_one_pct": None,
            }
        ps = mcp_tools.date.fromisoformat(flt.period_start)
        pe = mcp_tools.date.fromisoformat(flt.period_end)
        days = (pe - ps).days
        cents = days * 10_000  # 每日恒定 100 元
        return {
            "period_start": flt.period_start,
            "period_end": flt.period_end,
            "gross_sales_cents": cents,
            "returns_cents": 0,
            "net_sales_cents": cents,
            "return_rate_pct": 0.0,
            "order_count": days,
            "active_stores": 1,
            "active_skus": 1,
            "_tx_line_count": days,
            "gross_profit_one_cents": days * 2_000,
            "gross_margin_one_pct": 20.0,
        }

    monkeypatch.setattr(ts, "_compare_metrics", _fake_compare_metrics)

    # Z04-1: 月初 12月1-7日 -> MTD 对 11月1-7日 = 0%
    r1 = ts.compare_periods_or_entities(
        mode="period_mom", period_start="2026-12-01", period_end="2026-12-08"
    )["data"]
    assert r1["deltas"]["net_sales_pct"] == 0.0

    # Z04-2: 月中 12月8-14日 -> 不得出 -76.67% 虚假环比
    r2 = ts.compare_periods_or_entities(
        mode="period_mom", period_start="2026-12-08", period_end="2026-12-15"
    )["data"]
    assert r2["deltas"]["net_sales_pct"] is None
    assert r2["deltas"]["net_sales_diff_cents"] is None
    assert r2["deltas"]["gross_profit_one_diff_cents"] is None

    # Z04-3: 3月1-30日（非整月且超过2月28天） -> 不得出 +7.14% 虚假增长
    r3 = ts.compare_periods_or_entities(
        mode="period_mom", period_start="2026-03-01", period_end="2026-03-31"
    )["data"]
    assert r3["deltas"]["net_sales_pct"] is None
    assert r3["deltas"]["net_sales_diff_cents"] is None

    # Z04-3b: 完整3月 vs 完整2月 -> 保留自然月合计对比并提示天数差
    r3_full = ts.compare_periods_or_entities(
        mode="period_mom", period_start="2026-03-01", period_end="2026-04-01"
    )["data"]
    assert r3_full["deltas"]["net_sales_pct"] is not None
    assert any("天数不同" in n for n in r3_full["notes"])

    # Z04-4: 自定义 12月8-14日 vs 11月8-14日 -> 0%
    r4 = ts.compare_periods_or_entities(
        mode="period_custom",
        period_start="2026-12-08",
        period_end="2026-12-15",
        baseline_start="2026-11-08",
        baseline_end="2026-11-15",
    )["data"]
    assert r4["deltas"]["net_sales_pct"] == 0.0

    # Z05a + Z05b: 门店名称自动解析为 canonical_key，且纯退货门店保留 -7 元净销
    st = ts.compare_periods_or_entities(
        mode="store",
        left="纯退货甲店",
        right="正常乙店",
        period_start="2026-12-01",
        period_end="2026-12-08",
    )["data"]
    assert st["left_metrics"]["matched"] is True
    assert st["left_metrics"]["returns_cents"] == 700
    assert st["left_metrics"]["net_sales_cents"] == -700
    assert st["left_metrics"]["order_count"] == 0

    # 同名多店不盲猜，无记录门店保持 None 不报假 0
    amb = ts.compare_periods_or_entities(
        mode="store",
        left="重名便利店",
        right="NO-SUCH",
        period_start="2026-12-01",
        period_end="2026-12-08",
    )["data"]
    assert amb["left_metrics"]["matched"] is False
    assert amb["left_metrics"]["net_sales_cents"] is None
    assert amb["right_metrics"]["matched"] is False
    assert amb["right_metrics"]["net_sales_cents"] is None
    assert any("多个同名候选" in n for n in amb["notes"])


def test_z06_one_pass_dialect_normalization() -> None:
    assert _normalize_dialect("最近哪些店没拿货了？") == "最近哪些店客户流失了？"
    assert "采购采购" not in _normalize_dialect("最近哪些店没拿货了？")
    assert "库存库存" not in _normalize_dialect("仓库压货严重")
    assert preprocess_advisor_turn("最近哪些店没拿货了？").effective_intent == (
        preprocess_advisor_turn("最近哪些店不拿货了？").effective_intent
    )
