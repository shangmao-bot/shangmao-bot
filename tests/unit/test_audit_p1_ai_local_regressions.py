"""Phase 1 对抗审计回归单测：覆盖标识正则、SOCKS 网关降级、路由前置、Verifier 与前端。"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from shangmao.api import advisor_router, ai_advisor
from shangmao.api.cockpit_schemas import AdvisorChatResponse
from shangmao.auth.service import AuthError, normalize_sales_rep_id
from shangmao.db.session import _check_identifier
from shangmao.llm.gateway import GatewayError, LLMGateway, _is_loopback_url
from shangmao.llm.verifier import verify_text

pytestmark = pytest.mark.unit
REPO_ROOT = Path(__file__).resolve().parents[2]
COCKPIT_JS_DIR = REPO_ROOT / "src" / "shangmao" / "api" / "static" / "cockpit"


def _dummy_resp(reply: str, *, intent: str = "overview") -> AdvisorChatResponse:
    return AdvisorChatResponse(
        intent=intent,
        intent_label="经营概况",
        engine_mode="deterministic",
        role="boss",
        role_label="老板全局",
        reply=reply,
        metrics=[],
        bullets=[],
        doc_refs=[],
        actions=[],
        suggestions=[],
        disclosure="本机确定性结果",
    )


def test_sales_rep_identifier_allows_cn_brackets_and_blocks_injection() -> None:
    for ok_rep in (
        "林青（城东一线）",
        "周远(城东二线)",
        "张三 李四",
        "王/李-01",
        "rep_demo_east",
    ):
        assert normalize_sales_rep_id(ok_rep) == ok_rep
        assert _check_identifier(ok_rep, "user_id") == ok_rep

    for bad_rep in (
        "张三; DROP TABLE",
        "张三' OR '1'='1",
        "张三\n李四",
        "张三\t李四",
        "张三  李四",
        "a\\b",
        "../../x",
        "/etc/passwd",
        "a/../b",
    ):
        with pytest.raises(AuthError):
            normalize_sales_rep_id(bad_rep)
        with pytest.raises(ValueError, match="非法字符"):
            _check_identifier(bad_rep, "user_id")

    with pytest.raises(ValueError, match="非法字符"):
        _check_identifier("demo（坏租户）", "tenant_id")


def test_llm_gateway_socks_importerror_and_loopback_trust_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _is_loopback_url("http://127.0.0.1:11434/v1") is True
    assert _is_loopback_url("http://localhost:8000/v1") is True
    assert _is_loopback_url("https://api.example.com/v1") is False

    seen_trust_env: list[bool] = []

    class _FakeLoopbackClient:
        def __init__(self, *, trust_env: bool = True, timeout: Any = None) -> None:
            seen_trust_env.append(trust_env)

        def __enter__(self) -> _FakeLoopbackClient:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def stream(self, *args: object, **kwargs: object) -> Any:
            raise AssertionError("should not reach stream in fake")

    def _fake_socks_stream(*args: object, **kwargs: object) -> Any:
        raise ImportError("Using SOCKS proxy, but the 'socksio' package is not installed.")

    monkeypatch.setattr("shangmao.llm.gateway.httpx.Client", _FakeLoopbackClient)
    monkeypatch.setattr("shangmao.llm.gateway.httpx.stream", _fake_socks_stream)

    # 非回环走系统代理遇到 ImportError(socksio) 必须转为 GatewayError，而不是崩溃 500
    gw_ext = LLMGateway(
        base_url="https://llm.example.com/v1",
        model="m1",
        api_key="k1",
    )
    with pytest.raises(GatewayError, match="ImportError"):
        gw_ext.chat([{"role": "user", "content": "hi"}])

    # 回环地址必须走 httpx.Client(trust_env=False) 免疫 ALL_PROXY=socks5
    gw_local = LLMGateway(
        base_url="http://127.0.0.1:11434/v1",
        model="m1",
        api_key="k1",
    )
    with pytest.raises(AssertionError):
        gw_local.chat([{"role": "user", "content": "hi"}])
    assert seen_trust_env == [False]


def test_preprocess_advisor_turn_chitchat_dialect_followup_and_8000() -> None:
    # 1) 空白 / 表情 / 纯数字 / 打招呼 / 闲聊全部拦截为 help 引导，不走重查询或外发
    for msg in ("   ", "🙂🙂🔥", "12345", "你好", "测试", "今天天气怎么样", "写首诗"):
        pre = advisor_router.preprocess_advisor_turn(msg)
        assert pre.is_chitchat_or_empty is True, msg
        assert pre.effective_intent == "help"

    # 2) 方言/语音错字在全通道正确重分类
    assert (
        advisor_router.preprocess_advisor_turn("本月毛里多少").effective_intent
        == "margin_waterfall"
    )
    assert advisor_router.preprocess_advisor_turn("客户挂账多少").effective_intent == "expenses"
    assert (
        advisor_router.preprocess_advisor_turn("有哪些快过保的货").effective_intent
        == "inventory_expiry"
    )

    # 3) 10 分钟内短追问（含时间追问“那上个月呢”与纯数字澄清“8000”）继承上轮意图
    fu = advisor_router.preprocess_advisor_turn(
        "那上个月呢", prev_intent="margin_waterfall", prev_turn_age_seconds=30.0
    )
    assert fu.is_chitchat_or_empty is False
    assert fu.inherited_context is True
    assert fu.effective_intent == "margin_waterfall"

    # P1-2: 无上下文纯数字/全角数字判闲聊；有新鲜 prev_intent 时保留为数值追问并继承意图
    for bare_num in ("12345", "８０００"):
        pre_num = advisor_router.preprocess_advisor_turn(bare_num)
        assert pre_num.is_chitchat_or_empty is True
        assert pre_num.effective_intent == "help"
    # P2-1-2: prev_turn_age_seconds 缺失或负值（未来时间）不视为新鲜上下文
    assert (
        advisor_router.preprocess_advisor_turn(
            "8000", prev_intent="overview", prev_turn_age_seconds=None
        ).is_chitchat_or_empty
        is True
    )
    assert (
        advisor_router.preprocess_advisor_turn(
            "8000", prev_intent="overview", prev_turn_age_seconds=-10.0
        ).is_chitchat_or_empty
        is True
    )
    fu_num = advisor_router.preprocess_advisor_turn(
        "８０００", prev_intent="overview", prev_turn_age_seconds=15.0
    )
    assert fu_num.is_chitchat_or_empty is False
    assert fu_num.inherited_context is True
    assert fu_num.effective_intent == "overview"

    # P1-4: explicit_intent 不可绕过空白/表情/纯闲聊拦截；合法“请查数”仍允许
    for bad_msg in ("🙂", "   ", "你好"):
        pre_ov = advisor_router.preprocess_advisor_turn(bad_msg, explicit_intent="overview")
        assert pre_ov.is_chitchat_or_empty is True, bad_msg
        assert pre_ov.effective_intent == "help"
    pre_ok = advisor_router.preprocess_advisor_turn("请查数", explicit_intent="alerts")
    assert pre_ok.is_chitchat_or_empty is False
    assert pre_ok.effective_intent == "alerts"

    # 4) 含 8000 金额的正常业务提问不被软件售后正则误杀；含连接问题上下文的 8000 仍进软件售后
    r_8000 = advisor_router.route_advisor_message(
        "欠款8000元的老店为什么突然停购了，怎么挽回？",
        intent="growth_meta_diagnosis",
        cloud_sensitive_signal_waiver=True,
    )
    assert r_8000.reason != "software_support_or_help"
    assert r_8000.decision == "confirm_expert"

    r_8000_tech = advisor_router.route_advisor_message(
        "我这边 8000 打不开",
        intent="overview",
    )
    assert r_8000_tech.reason == "software_support_or_help"
    assert r_8000_tech.decision == "local_free"

    for biz_8000 in ("8000块服务费为什么这么高", "8000箱送到新地址的发货怎么样"):
        r_b8000 = advisor_router.route_advisor_message(biz_8000, intent="overview")
        assert r_b8000.reason != "software_support_or_help", biz_8000


def test_verifier_and_polish_guard_fixes() -> None:
    # 1) 零宽字符 + Cf 不可见格式符中文金额绕过必拦截
    for hidden_ch in ("\u200b", "\u00ad", "\u2061"):
        zw_res = verify_text(
            f"本月净销售 三{hidden_ch}千{hidden_ch}二{hidden_ch}百{hidden_ch}万 元。",
            [{"net_sales_cents": 48_914_826}],
            strict_bare_numbers=True,
        )
        assert not zw_res.ok, repr(hidden_ch)

    # 1.5) P1-C: 货币前缀 ¥ + 万/亿 不得被回溯拆分；¥48.91万/¥3200万放行，¥100万在[10,0]下必拦
    assert verify_text("净销售 ¥48.91万。", [{"net_sales_cents": 48_914_826}]).ok
    assert verify_text("环比变动 -¥48.91万。", [{"delta_cents": -489_148_26}]).ok
    assert verify_text("年度销售 ¥3200万。", [{"net_sales_cents": 3_200_000_000}]).ok
    assert not verify_text(
        "净销售 ¥100万。",
        [{"net_sales_cents": 1000, "zero_cnt": 0}],
        strict_bare_numbers=True,
    ).ok

    # 2) 负号在货币符号前 -¥11,857.52 与 0.49->0.5 天时长舍入及 week_count 均正常放行
    assert verify_text("同比差额 -¥11,857.52。", [{"delta_cents": -1_185_752}]).ok
    assert not verify_text("同比差额 -¥11,857.52。", [{"delta_cents": 1_185_752}]).ok
    assert verify_text("平均耗时 0.5 天。", [{"avg_lead_days": 0.49}]).ok
    assert verify_text("共 5 个自然周，最近一周净销 ¥100.00。", [
        {"week_count": 5, "recent_week_span_weeks": 1, "net_sales_cents": 10_000}
    ]).ok
    # P1-5: 严防 week_count / sla_hours 污染 qty 桶而放行“5 家店 / 48 单”
    assert not verify_text(
        "共 5 个自然周，其中 5 家店贡献主要销量。",
        [{"week_count": 5, "recent_week_span_weeks": 1}],
        strict_bare_numbers=True,
    ).ok
    assert verify_text(
        "48 小时内发货率 92.5%。",
        [{"sla_hours": 48, "within_48h_rate_pct": 92.5}],
        strict_bare_numbers=True,
    ).ok
    assert not verify_text(
        "共有 48 家店下单，发货 48 单。",
        [{"sla_hours": 48}],
        strict_bare_numbers=True,
    ).ok

    # 3) _verify_advisor_polish：拦 HTML/计数互换/反转涨跌/伪造年份，放行 48.91万元
    ov_base = (
        "2026-09-01 ~ 2026-10-01：净销售 ¥489,148.26，143 单 · 28 家店 · "
        "铺货率 78.6%（24 品动销）。 另外查到 11 项待处理风险（其中高危 7 项），建议先看。"
    )
    ov_ctx = ai_advisor.AdvisorPolishContext(
        eligible=True,
        intent="overview",
        redacted_question="生意怎么样",
        polish_base_reply=ov_base,
        local_reply_suffix="",
        safe_tool_rows=[
            {
                "period_start": "2026-09-01",
                "period_end": "2026-10-01",
                "net_sales_cents": 48_914_826,
                "valid_order_count": 143,
                "active_store_count": 28,
                "distribution_rate_pct": 78.6,
                "active_sku_count": 24,
                "active_alert_count": 11,
                "critical_alert_count": 7,
            }
        ],
        pure_on_premise=False,
    )
    # 计数互换（11项风险高危7项 -> 7项风险高危11项 / 11项被判定为高危）必拦，合法子集/常规表述不误杀
    assert not ai_advisor._verify_advisor_polish(
        "2026-09-01 ~ 2026-10-01：净销售 ¥489,148.26，143 单 · 28 家店 · "
        "铺货率 78.6%（24 品动销）。查到 7 项待处理风险（其中高危 11 项）。",
        ov_ctx,
    )
    assert not ai_advisor._verify_advisor_polish(
        "2026-09-01 ~ 2026-10-01：净销售 ¥489,148.26，143 单 · 28 家店 · "
        "铺货率 78.6%（24 品动销）。其中 11 项被系统判定为高危，共 7 项待处理风险。",
        ov_ctx,
    )
    assert not ai_advisor._verify_advisor_polish(
        "2026-09-01 ~ 2026-10-01：净销售 ¥489,148.26，143 单 · 28 家店 · "
        "铺货率 78.6%（24 品动销）。7 项需处理风险，其中高危 11 项。",
        ov_ctx,
    )
    assert ai_advisor._verify_advisor_polish(
        "2026-09-01 ~ 2026-10-01：净销售 ¥489,148.26，143 单 · 28 家店 · "
        "铺货率 78.6%（24 品动销）。11 项风险中高危 7 项。",
        ov_ctx,
    )
    assert ai_advisor._verify_advisor_polish(
        "2026-09-01 ~ 2026-10-01：净销售 ¥489,148.26，143 单 · 28 家店 · "
        "铺货率 78.6%（24 品动销）。共查到 11 项待处理风险，"
        "其中高危 7 项（高危中有 3 项已超期，建议先看）。",
        ai_advisor.AdvisorPolishContext(
            **{
                **ov_ctx.__dict__,
                "safe_tool_rows": [
                    {**ov_ctx.safe_tool_rows[0], "overdue_critical_count": 3},
                ],
            }
        ),
    )
    # 无数字/夹带 HTML 标签必拦
    assert not ai_advisor._verify_advisor_polish(
        ov_base + "<script>alert(1)</script>",
        ov_ctx,
    )
    # 伪造年份与中文概数必拦；基文已有 ISO 年份的中文写法（2026年）不再误杀
    assert not ai_advisor._verify_advisor_polish(
        ov_base + " 同比2025年，一半以上客户已回访。",
        ov_ctx,
    )
    assert ai_advisor._verify_advisor_polish(
        "2026年2026-09-01 ~ 2026-10-01：净销售 ¥489,148.26，143 单 · 28 家店 · "
        "铺货率 78.6%（24 品动销）。待处理风险 11 项（高危 7 项）。",
        ov_ctx,
    )
    # P2-8: 局部正常 + 明确高危不误杀，全局报喜（整体没有问题）仍必拦
    assert ai_advisor._verify_advisor_polish(
        "2026-09-01 ~ 2026-10-01：净销售 ¥489,148.26，143 单 · 28 家店 · "
        "铺货率 78.6%（24 品动销）。A店没有问题，待处理风险 11 项（高危 7 项）。",
        ov_ctx,
    )
    assert not ai_advisor._verify_advisor_polish(
        ov_base + " 整体没有问题。",
        ov_ctx,
    )
    # R4 P2-1: Cf 不可见格式符拆词（一切正\u200b常 / <scr\u200bipt>）不可绕过词面规则
    assert not ai_advisor._verify_advisor_polish(
        ov_base + " 整体没\u200b有问题，可放\u00ad心忽略。",
        ov_ctx,
    )
    # 忠实 48.91万元 改写放行
    assert ai_advisor._verify_advisor_polish(
        "2026-09-01 到 2026-10-01 实现净销售 48.91万元，成交 143 单覆盖 28 家店，"
        "铺货率 78.6%（24 品动销）；待处理风险 11 项（高危 7 项）。",
        ov_ctx,
    )

    # 同义词反转涨跌必拦（+71.9% 写成暴跌/惨淡）
    attr_base = (
        "这段时间（2026-09-01 ~ 2026-10-01）实际卖了 ¥489,148.26，比上期（¥284,502.00）"
        "多卖了 ¥204,646.26（环比增长 71.9%）。"
    )
    attr_ctx = ai_advisor.AdvisorPolishContext(
        eligible=True,
        intent="attribution",
        redacted_question="为什么涨跌",
        polish_base_reply=attr_base,
        local_reply_suffix="",
        safe_tool_rows=[
            {
                "period_start": "2026-09-01",
                "period_end": "2026-10-01",
                "current_cents": 48_914_826,
                "baseline_cents": 28_450_200,
                "delta_cents": 20_464_626,
                "change_pct": 71.9,
            }
        ],
        pure_on_premise=False,
    )
    assert not ai_advisor._verify_advisor_polish(
        "2026-09-01 ~ 2026-10-01 惨淡收场，实际卖了 ¥489,148.26，比上期 ¥284,502.00 "
        "暴跌差额 ¥204,646.26（71.9%）。",
        attr_ctx,
    )


def test_humanize_cents_text_and_time_phrase_guard() -> None:
    out = ai_advisor._humanize_cents_text(
        "应收累计 1,120,000 cents，超过授信线 500000.5 cents。"
    )
    assert "cents" not in out
    assert "¥11,200.00" in out
    assert "¥5,000.01" in out
    # P2-1-3: “和上个月比”等比较问法不触发【区间提示】
    span = "2026-09-01 ~ 2026-10-01"
    assert ai_advisor._cross_period_prefix("和上个月比毛利怎么样", span) == ""
    assert ai_advisor._cross_period_prefix("与上月相比销量如何", span) == ""
    assert ai_advisor._cross_period_prefix("上个月的业绩怎么样", span).startswith("【区间提示】")
    # P1-1 + R4 P1-1: 时间/对象短语不可被误判为业务员人名（含 昨天/今天/前天/当天）
    for phrase in (
        "上个月", "这个月", "本周", "近三月", "老店", "厂家",
        "昨天", "今天", "前天", "当天", "今早", "近期",
    ):
        assert ai_advisor._NON_PERSON_SUBSTR_RE.search(phrase) is not None, phrase
        assert ai_advisor._TIME_WORD_RE.search(phrase) is not None or phrase in ("老店", "厂家")
    for w_time in ("昨天", "今天", "前天", "当天", "今日", "昨日"):
        assert ai_advisor._EXPLICIT_REP_STOP_RE.search(w_time) is not None, w_time
    assert ai_advisor._NON_PERSON_SUBSTR_RE.search("张三") is None
    assert ai_advisor._NON_PERSON_SUBSTR_RE.search("林青") is None


def test_frontend_js_ime_seq_timeout_and_markdown_clean() -> None:
    adv_js = (COCKPIT_JS_DIR / "ai_advisor.js").read_text(encoding="utf-8")
    api_js = (COCKPIT_JS_DIR / "api.js").read_text(encoding="utf-8")
    assert "ev.isComposing" in adv_js
    assert "activeReqSeq" in adv_js
    assert "waivCb.checked = !nextChecked" in adv_js
    assert "cloudModalEl.isConnected" in adv_js
    assert "AbortController" in api_js
    assert "180000" in api_js
    assert "60000" in api_js
    assert "/export" in api_js
    assert "/download" in api_js
    for js_txt in (adv_js, api_js):
        assert not re.search(
            r"\.(?:innerHTML|outerHTML)\b|insertAdjacentHTML|document\.write",
            js_txt,
            re.IGNORECASE,
        )

    m = re.search(r"function cleanPlainLine\(rawLine\)\s*\{[^}]+\}", adv_js)
    assert m is not None
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node binary unavailable in current environment")
    res = subprocess.run(
        [
            node_bin,
            "-e",
            f"{m.group(0)}\n"
            "if (cleanPlainLine('**经营结论**') !== '经营结论') process.exit(2);\n"
            "if (cleanPlainLine('- 建议先催款') !== '建议先催款') process.exit(3);\n"
            "if (cleanPlainLine('• **重点**：先停供') !== '重点：先停供') process.exit(4);\n"
            "if (cleanPlainLine('- 100 元') !== '- 100 元') process.exit(5);\n"
            "if (cleanPlainLine('- ¥100.00') !== '- ¥100.00') process.exit(6);\n",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
