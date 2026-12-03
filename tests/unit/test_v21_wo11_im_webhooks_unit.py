"""V21-WO-11 单元测试：三平台卡片渲染、加签、SSRF 域名拦截与业务群敏感字段拦截。"""

from __future__ import annotations

import socket

import pytest

from shangmao.im.webhooks import (
    GroupBriefContent,
    SensitivePayloadBlockedError,
    WebhookSsrfError,
    WebhookValidationError,
    assert_sales_team_safe,
    mask_webhook_url,
    render_webhook_payload,
    validate_webhook_url,
)

pytestmark = pytest.mark.unit


def _sample_brief(audience: str = "executive") -> GroupBriefContent:
    if audience == "sales_team":
        return GroupBriefContent(
            title="啄客AI 业务动销晚报（2026-06-15）",
            report_kind="evening",
            report_date="2026-06-15",
            audience_level="sales_team",
            highlights=(
                "当日单据：12 单，退前已确认销售 15,000.00 元",
                "近 7 天活跃门店 28 家",
            ),
            footnote="截数时点：2026-06-15 20:00 ｜ 缺失数据标示为「待核」（NULL ≠ 0）",
            pc_url="https://bot.example.com/cockpit",
            mobile_url="https://bot.example.com/m",
            structured_metrics={"order_count": 12, "today_gross_sales_cents": 1500000},
        )
    return GroupBriefContent(
        title="啄客AI 经营管理早报（2026-06-15）",
        report_kind="morning",
        report_date="2026-06-15",
        audience_level="executive",
        highlights=(
            "近 7 天净销售 98,500.00 元，毛利一 22,100.00 元（毛利率 22.44%）",
            "资金安全带体检：严重红线 1 条，一般预警 2 条",
        ),
        footnote="截数时点：2026-06-15 08:00 ｜ NULL ≠ 0",
        pc_url="https://bot.example.com/cockpit",
        mobile_url="https://bot.example.com/m",
        structured_metrics={"gross_profit_one_cents": 2210000, "gross_margin_pct": 22.44},
    )


def test_ssrf_allowlist_accepts_official_domains_and_blocks_all_abuse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 合法官方 HTTPS 域名放行
    assert (
        validate_webhook_url(
            "wecom_webhook",
            "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc123456789",
            resolve_dns=False,
        )
        == "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc123456789"
    )
    assert validate_webhook_url(
        "feishu_webhook",
        "https://open.feishu.cn/open-apis/bot/v2/hook/abc123456789",
        resolve_dns=False,
    )
    assert validate_webhook_url(
        "feishu_webhook",
        "https://open.larksuite.com/open-apis/bot/v2/hook/abc123456789",
        resolve_dns=False,
    )
    assert validate_webhook_url(
        "dingtalk_webhook",
        "https://oapi.dingtalk.com/robot/send?access_token=abc123456789",
        resolve_dns=False,
    )

    # 非法协议、内网 IP、域名伪造、跨平台混用、非 443 端口、携带凭据一律阻断
    bad_cases = [
        ("wecom_webhook", "http://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=1"),
        ("wecom_webhook", "https://127.0.0.1/cgi-bin/webhook/send?key=1"),
        ("wecom_webhook", "https://169.254.169.254/latest/meta-data/"),
        ("wecom_webhook", "https://10.0.0.8/hook"),
        ("wecom_webhook", "https://qyapi.weixin.qq.com.evil.com/hook"),
        ("wecom_webhook", "https://qyapi.weixin.qq.com:8443/cgi-bin/webhook/send"),
        ("wecom_webhook", "https://user:pass@qyapi.weixin.qq.com/cgi-bin/webhook/send"),
        ("wecom_webhook", "https://open.feishu.cn/open-apis/bot/v2/hook/cross"),
        ("feishu_webhook", "https://oapi.dingtalk.com/robot/send?access_token=cross"),
        ("dingtalk_webhook", "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=cross"),
    ]
    for ch, bad_url in bad_cases:
        with pytest.raises(WebhookSsrfError):
            validate_webhook_url(ch, bad_url, resolve_dns=False)

    with pytest.raises(WebhookValidationError):
        validate_webhook_url("unknown_bot", "https://qyapi.weixin.qq.com/x", resolve_dns=False)

    # DNS 劫持解析到私网/回环 IP 时同样硬阻断
    def _fake_private_dns(_host: str, _port: int, **_kw: object) -> list[tuple[object, ...]]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", _fake_private_dns)
    with pytest.raises(WebhookSsrfError, match="非公网地址"):
        validate_webhook_url(
            "wecom_webhook",
            "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc123456789",
            resolve_dns=True,
        )


def test_three_platform_card_rendering_and_signing() -> None:
    brief = _sample_brief("executive")

    # 1. 企微 Markdown
    wc_body, wc_q = render_webhook_payload("wecom_webhook", brief, now_ts=1700000000.0)
    assert wc_body["msgtype"] == "markdown"
    assert "啄客AI 经营管理早报" in wc_body["markdown"]["content"]
    assert "https://bot.example.com/m" in wc_body["markdown"]["content"]
    assert wc_q == {}

    # 2. 飞书交互卡片 + HMAC-SHA256 签名
    fs_body, fs_q = render_webhook_payload(
        "feishu_webhook", brief, sign_secret="feishu-sec-test", now_ts=1700000000.0
    )
    assert fs_body["msg_type"] == "interactive"
    assert fs_body["card"]["header"]["title"]["content"] == brief.title
    assert fs_body["timestamp"] == "1700000000"
    assert len(fs_body["sign"]) >= 20
    assert fs_q == {}

    # 3. 钉钉 ActionCard + query timestamp/sign 签名
    dt_body, dt_q = render_webhook_payload(
        "dingtalk_webhook", brief, sign_secret="SEC_ding_test", now_ts=1700000000.0
    )
    assert dt_body["msgtype"] == "actionCard"
    assert dt_body["actionCard"]["title"] == brief.title
    assert len(dt_body["actionCard"]["btns"]) == 2
    assert dt_q["timestamp"] == "1700000000000"
    assert len(dt_q["sign"]) >= 20


def test_sales_team_secondary_sensitivity_guard_blocks_keys_and_keywords() -> None:
    safe_brief = _sample_brief("sales_team")
    safe_payload, _ = render_webhook_payload("wecom_webhook", safe_brief)
    assert_sales_team_safe(safe_brief.structured_metrics, safe_payload)

    # 1. 结构化字典混入成本/毛利键名 -> 硬拦截
    with pytest.raises(SensitivePayloadBlockedError, match="敏感字段"):
        assert_sales_team_safe({"unit_cost_cents": 3500}, safe_payload)
    with pytest.raises(SensitivePayloadBlockedError, match="敏感字段"):
        assert_sales_team_safe({"gross_margin_pct": 18.5}, safe_payload)

    # 2. 文本正文混入中文敏感词（毛利率 / 进价 / 应收余额）-> 硬拦截
    leaky_payload = {"msgtype": "markdown", "markdown": {"content": "今日毛利率 22%"}}
    with pytest.raises(SensitivePayloadBlockedError, match="敏感词"):
        assert_sales_team_safe({"order_count": 3}, leaky_payload)

    # 3. 飞书合法 HMAC-SHA256 Base64 签名若碰巧包含 "Gp1" 等片段，不得误杀业务群播报；
    #    但非 Base64 伪造 sign 字段混入敏感词仍须硬拦截
    fs_payload, _ = render_webhook_payload(
        "feishu_webhook",
        safe_brief,
        sign_secret="feishu-sign-secret",
        now_ts=1796290389.0,  # 精确复现 Base64 HMAC 命中 "Gp1" 的时间戳
    )
    assert "gp1" in fs_payload["sign"].lower()
    assert_sales_team_safe(safe_brief.structured_metrics, fs_payload)

    spoofed_sign_payload = {**fs_payload, "sign": "leaked_gp1_secret"}
    with pytest.raises(SensitivePayloadBlockedError, match="敏感词"):
        assert_sales_team_safe(safe_brief.structured_metrics, spoofed_sign_payload)


def test_mask_webhook_url_hides_secrets() -> None:
    masked_wc = mask_webhook_url(
        "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abcdef1234567890"
    )
    assert "abcdef1234567890" not in masked_wc
    assert "qyapi.weixin.qq.com" in masked_wc

    masked_fs = mask_webhook_url(
        "https://open.feishu.cn/open-apis/bot/v2/hook/12345678-aaaa-bbbb-cccc"
    )
    assert "12345678-aaaa-bbbb-cccc" not in masked_fs
    assert "open.feishu.cn" in masked_fs
