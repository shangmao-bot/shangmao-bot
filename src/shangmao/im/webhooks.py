"""企微 / 飞书 / 钉钉群机器人早晚报定时推送引擎（V21-WO-11，零公网门槛）。

安全红线：
1. 严格 SSRF 防护：Webhook 目标域名白名单仅放行官方域名
   （qyapi.weixin.qq.com / open.feishu.cn / open.larksuite.com / oapi.dingtalk.com），
   强制 HTTPS、禁止内网/环回解析、禁止 30x 跳转（follow_redirects=False）；
2. `sales_team` 业务群零成本毛利泄露：推送前强制经 `contains_sensitive_keys(..., "sales")`
   与敏感词文本二次扫雷，任一命中直接 Fail-Closed 阻断并写入 `blocked_sensitive` 审计日志；
3. 推送失败自动指数退避重试，全量记录送达状态、重试次数与载荷摘要至 `im_webhook_delivery_logs`；
4. 所有数字严格来自确定性只读查询引擎，维持 `NULL ≠ 0` 与口径披露。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.reconcile.safety_floor import evaluate_safety_floor
from shangmao.sales.briefing import build_evening_summary, format_evening_text
from shangmao.security.egress import is_zero_egress_locked

WebhookChannel = Literal["wecom_webhook", "feishu_webhook", "dingtalk_webhook"]
AudienceLevel = Literal["executive", "sales_team"]
ReportKind = Literal["morning", "evening", "test"]

ALLOWED_WEBHOOK_HOSTS_BY_CHANNEL: dict[str, frozenset[str]] = {
    "wecom_webhook": frozenset({"qyapi.weixin.qq.com"}),
    "feishu_webhook": frozenset({"open.feishu.cn", "open.larksuite.com"}),
    "dingtalk_webhook": frozenset({"oapi.dingtalk.com"}),
}

CHANNEL_LABELS_ZH: dict[str, str] = {
    "wecom_webhook": "企业微信群机器人",
    "feishu_webhook": "飞书群机器人",
    "dingtalk_webhook": "钉钉群机器人",
}

AUDIENCE_LABELS_ZH: dict[str, str] = {
    "executive": "老板与高管群（含毛利与资金安全带）",
    "sales_team": "业务团队群（严禁成本与毛利）",
}

# 业务群二次文本扫雷正则：命中任一成本/毛利/财务账关键词即硬拦截
_SALES_TEXT_SENSITIVE_RE = re.compile(
    r"毛利|毛利率|进价|成本价|采购单价|库存估值|返利|应收余额|费用台账|账面倒挂"
    r"|gross_profit|gross_margin|unit_cost|cost_cents|gp1|gp2|fee_ledger|ar_balance",
    re.IGNORECASE,
)
# 飞书 Webhook 顶层 HMAC-SHA256 签名严格格式（32 字节 Base64 = 43 字符 + "="）
_FEISHU_HMAC_B64_RE = re.compile(r"^[A-Za-z0-9+/]{43}=$")


class WebhookValidationError(ValueError):
    """Webhook 域名白名单、协议或参数校验失败。"""


class WebhookSsrfError(WebhookValidationError):
    """SSRF 防护拦截（非官方域名、非 HTTPS、解析到内网地址等）。"""


class SensitivePayloadBlockedError(PermissionError):
    """业务群推送前二次扫雷拦截到敏感成本/毛利字段。"""


@dataclass(frozen=True)
class WebhookSubscription:
    subscription_id: int
    tenant_id: str
    name: str
    channel: WebhookChannel
    webhook_url: str
    sign_secret: str
    audience_level: AudienceLevel
    schedule_kind: str
    morning_time: str
    evening_time: str
    cockpit_base_url: str
    is_enabled: bool
    created_by: str
    created_at: datetime | None
    updated_at: datetime | None

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "subscription_id": self.subscription_id,
            "tenant_id": self.tenant_id,
            "name": self.name,
            "channel": self.channel,
            "channel_label": CHANNEL_LABELS_ZH.get(self.channel, self.channel),
            "webhook_url_masked": mask_webhook_url(self.webhook_url),
            "has_sign_secret": bool(self.sign_secret),
            "audience_level": self.audience_level,
            "audience_label": AUDIENCE_LABELS_ZH.get(self.audience_level, self.audience_level),
            "schedule_kind": self.schedule_kind,
            "morning_time": self.morning_time,
            "evening_time": self.evening_time,
            "cockpit_base_url": self.cockpit_base_url,
            "is_enabled": self.is_enabled,
            "created_by": self.created_by,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


@dataclass(frozen=True)
class GroupBriefContent:
    """确定性群早晚报结构化内容（渲染前先经岗位脱敏校验）。"""

    title: str
    report_kind: ReportKind
    report_date: str
    audience_level: AudienceLevel
    highlights: tuple[str, ...]
    footnote: str
    pc_url: str
    mobile_url: str
    structured_metrics: dict[str, Any]


@dataclass(frozen=True)
class DeliveryOutcome:
    delivery_id: int | None
    subscription_id: int
    channel: str
    audience_level: str
    report_kind: str
    status: str  # sent | failed | blocked_sensitive | blocked_ssrf
    attempts: int
    http_status: int | None
    error_message: str
    payload_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "delivery_id": self.delivery_id,
            "subscription_id": self.subscription_id,
            "channel": self.channel,
            "audience_level": self.audience_level,
            "report_kind": self.report_kind,
            "status": self.status,
            "attempts": self.attempts,
            "http_status": self.http_status,
            "error_message": self.error_message,
            "payload_sha256": self.payload_sha256,
        }


_URL_IN_TEXT_RE = re.compile(r"https?://[^\s'\"<>)\]}]+", re.IGNORECASE)
_SENSITIVE_KV_RE = re.compile(
    r"((?:key|access_token|token|sign)\s*=\s*)([^\s&'\"<>)\]}]+)",
    re.IGNORECASE,
)


def mask_webhook_url(url: str) -> str:
    """对 Webhook URL 内的敏感 key / access_token / 路径末段做脱敏展示。"""
    parsed = urlparse(url)
    masked_q = []
    for k, v in parse_qsl(parsed.query, keep_blank_values=True):
        if k.lower() in {"key", "access_token", "token", "sign"} and len(v) > 6:
            masked_q.append((k, f"{v[:3]}***{v[-3:]}"))
        else:
            masked_q.append((k, v))
    parts = parsed.path.split("/")
    if len(parts) >= 2 and len(parts[-1]) >= 10:
        parts[-1] = f"{parts[-1][:4]}***{parts[-1][-3:]}"
    return urlunparse(
        (parsed.scheme, parsed.netloc, "/".join(parts), "", urlencode(masked_q), "")
    )


def sanitize_webhook_error_message(message: str, *, webhook_url: str = "") -> str:
    """脱敏投递错误日志中的完整 Webhook URL、路径 token 与查询凭据（Z-P1-13）。"""
    text_val = str(message or "")
    if not text_val:
        return ""
    if webhook_url:
        masked_raw = mask_webhook_url(webhook_url)
        text_val = text_val.replace(webhook_url, masked_raw)
        parsed = urlparse(webhook_url)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True):
            if k.lower() in {"key", "access_token", "token", "sign"} and len(v) >= 6:
                text_val = text_val.replace(v, "***")
        path_tail = parsed.path.rsplit("/", 1)[-1]
        if len(path_tail) >= 10:
            text_val = text_val.replace(path_tail, f"{path_tail[:4]}***{path_tail[-3:]}")

    def _mask_url_match(m: re.Match[str]) -> str:
        raw_u = m.group(0)
        try:
            return mask_webhook_url(raw_u)
        except Exception:
            return "[masked-url]"

    text_val = _URL_IN_TEXT_RE.sub(_mask_url_match, text_val)

    def _mask_kv_match(m: re.Match[str]) -> str:
        val = m.group(2)
        if "***" in val or len(val) <= 4:
            return m.group(0)
        return f"{m.group(1)}***"

    text_val = _SENSITIVE_KV_RE.sub(_mask_kv_match, text_val)
    return text_val[:400]


def validate_webhook_url(
    channel: str,
    url: str,
    *,
    resolve_dns: bool = False,
) -> str:
    """严格校验群机器人 Webhook 地址：仅放行对应平台官方 HTTPS 域名，彻底阻断 SSRF。"""
    allowed_hosts = ALLOWED_WEBHOOK_HOSTS_BY_CHANNEL.get(channel)
    if not allowed_hosts:
        raise WebhookValidationError(f"不支持的群机器人渠道：{channel!r}")
    cleaned = (url or "").strip()
    if not cleaned or len(cleaned) > 512:
        raise WebhookValidationError("Webhook 地址不能为空且长度不得超过 512 字符")
    try:
        parsed = urlparse(cleaned)
        scheme = parsed.scheme.lower()
        username = parsed.username
        password = parsed.password
        port = parsed.port
        raw_hostname = parsed.hostname
    except ValueError:
        raise WebhookValidationError("Webhook 地址格式非法（含非法端口或畸形主机）") from None
    if scheme != "https":
        raise WebhookSsrfError("SSRF 防护拦截：群机器人 Webhook 必须使用 HTTPS 协议")
    if username or password:
        raise WebhookSsrfError("SSRF 防护拦截：Webhook 地址禁止携带账号密码凭据")
    if port is not None and port != 443:
        raise WebhookSsrfError("SSRF 防护拦截：Webhook 地址仅允许标准 443 端口")
    hostname = (raw_hostname or "").strip().lower()
    if hostname not in allowed_hosts:
        raise WebhookSsrfError(
            f"SSRF 防护拦截：渠道 {channel} 仅允许官方域名 {sorted(allowed_hosts)}，"
            f"已拒绝 {hostname or '<空>'}"
        )
    if not parsed.path or parsed.path == "/":
        raise WebhookValidationError("Webhook 地址缺少机器人路径")

    if resolve_dns:
        _assert_public_dns(hostname)
    return cleaned


def _assert_public_dns(hostname: str) -> None:
    """DNS 解析防 SSRF：确认目标域名全部解析结果均为公网全局 IP，阻断内网/回环地址。"""
    try:
        infos = socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise WebhookSsrfError(f"无法解析目标域名 {hostname}：{exc}") from None
    if not infos:
        raise WebhookSsrfError(f"目标域名 {hostname} 无可用解析记录")
    for info in infos:
        raw_ip = str(info[4][0])
        try:
            ip_obj = ipaddress.ip_address(raw_ip)
        except ValueError as exc:
            raise WebhookSsrfError(f"非法解析地址 {raw_ip}") from exc
        from shangmao.auth.network_info import is_strictly_public_ip

        if not is_strictly_public_ip(ip_obj):
            raise WebhookSsrfError(
                f"SSRF 防护拦截：目标域名 {hostname} 解析到非公网地址 {raw_ip}，已拒绝外发"
            )


def validate_cockpit_base_url(raw: str) -> str:
    """校验可选的看板跳转基址（允许空、https:// 外网地址或 http:// 局域网/回环地址）。"""
    cleaned = (raw or "").strip().rstrip("/")
    if not cleaned:
        return ""
    if len(cleaned) > 256:
        raise WebhookValidationError("看板跳转地址长度不得超过 256 字符")
    try:
        parsed = urlparse(cleaned)
        scheme = parsed.scheme.lower()
        hostname = parsed.hostname
        _ = parsed.port
        username = parsed.username
        password = parsed.password
    except ValueError:
        raise WebhookValidationError("Webhook 地址格式非法（含非法端口或畸形主机）") from None
    if scheme not in {"http", "https"} or not hostname:
        raise WebhookValidationError("看板跳转基址必须为有效的 http:// 或 https:// 地址")
    if username or password:
        raise WebhookValidationError("看板跳转基址禁止携带账号凭据")
    return cleaned


def _fmt_yuan(cents: int | None) -> str:
    if cents is None:
        return "待核（未接入或缺失）"
    return f"{cents / 100:,.2f} 元"


def _fmt_pct(val: float | None) -> str:
    if val is None:
        return "待核"
    return f"{val:.2f}%"


def assert_sales_team_safe(
    structured_metrics: Any,
    rendered_payload: dict[str, Any],
) -> None:
    """对业务团队群（sales_team）推送执行二次扫雷：严禁任何成本/毛利/财务账泄露。"""
    from shangmao.api.cockpit_auth import contains_sensitive_keys

    key_hits = sorted(
        set(
            contains_sensitive_keys(structured_metrics, "sales")
            + contains_sensitive_keys(rendered_payload, "sales")
        )
    )
    if key_hits:
        raise SensitivePayloadBlockedError(
            f"业务群敏感字段拦截：检测到禁止字段 {key_hits}，已中止发送"
        )
    # 剥离合法飞书顶层 HMAC-SHA256 Base64 签名字段，避免随机 Base64 字节误碰 gp1/gp2 关键词
    scan_payload = rendered_payload
    raw_sign = rendered_payload.get("sign")
    raw_ts = rendered_payload.get("timestamp")
    if (
        isinstance(raw_sign, str)
        and isinstance(raw_ts, str)
        and raw_ts.isdigit()
        and _FEISHU_HMAC_B64_RE.fullmatch(raw_sign)
    ):
        scan_payload = {k: v for k, v in rendered_payload.items() if k != "sign"}
    serialized = json.dumps(scan_payload, ensure_ascii=False)
    text_hits = sorted(set(_SALES_TEXT_SENSITIVE_RE.findall(serialized)))
    if text_hits:
        raise SensitivePayloadBlockedError(
            f"业务群敏感词拦截：正文命中禁止关键词 {text_hits}，已中止发送"
        )


def build_group_brief(
    session: Session,
    *,
    tenant_id: str,
    actor_user_id: str,
    report_kind: ReportKind,
    report_date: date,
    audience_level: AudienceLevel,
    cockpit_base_url: str = "",
) -> GroupBriefContent:
    """在确定性只读数据库查询上构建高管群（executive）或业务群（sales_team）早晚报。"""
    from shangmao.api.cockpit_auth import ViewerContext
    from shangmao.api.cockpit_queries import query_overview, resolve_filters

    base = (cockpit_base_url or os.getenv("SMB_PUBLIC_BASE_URL") or "").strip().rstrip("/")
    pc_url = f"{base}/cockpit" if base else ""
    mobile_url = f"{base}/m" if base else ""

    kind_label = {"morning": "早报", "evening": "晚报", "test": "测试日报"}[report_kind]
    aud_tag = "经营管理" if audience_level == "executive" else "业务动销"
    title = f"啄客AI {aud_tag}{kind_label}（{report_date.isoformat()}）"

    cutoff_row = session.scalar(
        text(
            "SELECT to_char(max(data_cutoff_at) AT TIME ZONE 'Asia/Shanghai',"
            "               'YYYY-MM-DD HH24:MI')"
            " FROM sync_batches WHERE tenant_id = :t"
        ),
        {"t": tenant_id},
    )
    cutoff_at = str(cutoff_row) if cutoff_row else "尚未同步"

    evening = build_evening_summary(session, tenant_id, report_date, cutoff_at=cutoff_at)
    viewer_role = "boss" if audience_level == "executive" else "ops"
    viewer = ViewerContext(
        tenant_id=tenant_id,
        user_id=actor_user_id,
        role=viewer_role,
        is_demo=False,
        auth_method="session",
    )
    period_end_dt = report_date + timedelta(days=1)
    period_start_dt = report_date - timedelta(days=6)
    filters = resolve_filters(
        session,
        viewer,
        period_start=period_start_dt.isoformat(),
        period_end=period_end_dt.isoformat(),
        as_of_date=report_date.isoformat(),
    )
    ov = query_overview(session, viewer, filters)
    kpi = dict(ov.data.get("kpi") or {})

    highlights: list[str] = []
    structured: dict[str, Any] = {
        "report_date": report_date.isoformat(),
        "order_count": evening.order_count,
        "today_gross_sales_cents": evening.gross_sales_cents,
        "today_net_sales_cents": evening.net_sales_cents,
        "recent_7d_gross_sales_cents": kpi.get("gross_sales_cents"),
        "recent_7d_net_sales_cents": kpi.get("net_sales_cents"),
        "active_stores": kpi.get("active_store_count"),
    }

    if audience_level == "sales_team":
        # 业务群严禁任何成本、毛利、进价、应收账款与财务安全带明细
        active_stores = kpi.get("active_store_count")
        stores_str = str(active_stores) if active_stores is not None else "待核"
        highlights.append(f"当日单据与销售：{format_evening_text(evening)}")
        highlights.append(
            f"近 7 天动销概览：退前销售 {_fmt_yuan(kpi.get('gross_sales_cents'))}，"
            f"净销售 {_fmt_yuan(kpi.get('net_sales_cents'))}，"
            f"活跃门店 {stores_str} 家"
        )
        # 注入数据自适应大户掉单预警（严格过滤为非成本项，杜绝任何毛利/进价字样）
        try:
            from shangmao.api.alert_radar import query_alert_radar

            radar = query_alert_radar(session, viewer, filters)
            drop_top = [
                a
                for a in (radar.get("active_alerts") or [])
                if a.get("category") == "core_customer_drop"
            ][:3]
            if drop_top:
                names = "、".join(
                    f"{a['entity_name']}({a.get('days_since_last', '?')}天未下单)"
                    for a in drop_top
                )
                highlights.append(f"大户掉单提醒（按复购节拍自动识别）：{names}")
                structured["radar_core_drop_count"] = len(drop_top)
        except Exception:
            pass
        highlights.append("说明：本群为业务动销播报，按权限仅展示单量、销售额与门店动销进度。")
    else:
        sf_report = evaluate_safety_floor(session, tenant_id, as_of_date=report_date)
        crit_cnt = sum(1 for a in sf_report.alerts if a.severity == "critical")
        warn_cnt = sum(1 for a in sf_report.alerts if a.severity in {"high", "warning"})
        sf_disclosures = [str(d).strip() for d in (sf_report.disclosures or ()) if str(d).strip()]
        structured["gross_profit_one_cents"] = kpi.get("gross_profit_one_cents")
        structured["gross_margin_pct"] = kpi.get("gross_margin_one_pct")
        structured["safety_critical_count"] = crit_cnt
        structured["safety_warning_count"] = warn_cnt
        if sf_disclosures:
            structured["safety_disclosures"] = sf_disclosures

        highlights.append(f"当日单据与销售：{format_evening_text(evening)}")
        gp1_str = _fmt_yuan(kpi.get("gross_profit_one_cents"))
        gm_str = _fmt_pct(kpi.get("gross_margin_one_pct"))
        highlights.append(
            f"近 7 天经营全貌：退前销售 {_fmt_yuan(kpi.get('gross_sales_cents'))}，"
            f"净销售 {_fmt_yuan(kpi.get('net_sales_cents'))}，"
            f"毛利一 {gp1_str}（毛利率 {gm_str}）"
        )
        highlights.append(
            f"资金安全带体检：严重红线 {crit_cnt} 条，一般预警 {warn_cnt} 条"
            "（详见 V2.0 行动闭环工作台）"
        )
        if sf_disclosures:
            highlights.append("安全带核验披露：" + "；".join(sf_disclosures[:3]))
        try:
            from shangmao.api.alert_radar import query_alert_radar

            radar = query_alert_radar(session, viewer, filters)
            top_alerts = (radar.get("active_alerts") or [])[:3]
            if top_alerts:
                structured["radar_active_count"] = int(
                    (radar.get("summary") or {}).get("active_count") or len(top_alerts)
                )
                top_lines = "；".join(
                    f"[{a['category_label']}] {a['title']}"
                    + (
                        f"（{a['impact_label']} {_fmt_yuan(a['impact_cents'])}）"
                        if a.get("impact_cents") is not None
                        else ""
                    )
                    + (
                        f"｜初判：{a['growth_diagnosis']['primary_conclusion']}"
                        if isinstance(a.get("growth_diagnosis"), dict)
                        and a["growth_diagnosis"].get("primary_conclusion")
                        else ""
                    )
                    for a in top_alerts
                )
                highlights.append(f"经营预警雷达 TOP{len(top_alerts)}：{top_lines}")
        except Exception:
            pass

    footnote = f"截数时点：{cutoff_at} ｜ 缺失数据标示为「待核」（NULL ≠ 0，绝不补零）"
    return GroupBriefContent(
        title=title,
        report_kind=report_kind,
        report_date=report_date.isoformat(),
        audience_level=audience_level,
        highlights=tuple(highlights),
        footnote=footnote,
        pc_url=pc_url,
        mobile_url=mobile_url,
        structured_metrics=structured,
    )


def _feishu_sign(timestamp: int, secret: str) -> str:
    string_to_sign = f"{timestamp}\n{secret}".encode()
    digest = hmac.new(string_to_sign, b"", digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def _dingtalk_sign(timestamp_ms: int, secret: str) -> str:
    string_to_sign = f"{timestamp_ms}\n{secret}".encode()
    digest = hmac.new(secret.encode("utf-8"), string_to_sign, digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def render_webhook_payload(
    channel: WebhookChannel,
    brief: GroupBriefContent,
    *,
    sign_secret: str = "",
    now_ts: float | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """按三平台原生格式渲染早晚报卡片，返回 (json_body, extra_query_params)。"""
    ts_sec = int(time.time() if now_ts is None else now_ts)
    bullets_md = "\n".join(f"- {line}" for line in brief.highlights)

    has_links = bool(brief.pc_url.strip() and brief.mobile_url.strip())

    if channel == "wecom_webhook":
        link_suffix = (
            f"\n[打开电脑驾驶舱]({brief.pc_url}) ｜ [打开手机版看板]({brief.mobile_url})"
            if has_links
            else ""
        )
        md = f"### {brief.title}\n{bullets_md}\n\n> {brief.footnote}{link_suffix}"
        return {"msgtype": "markdown", "markdown": {"content": md}}, {}

    if channel == "feishu_webhook":
        header_tpl = "blue" if brief.audience_level == "executive" else "turquoise"
        elements: list[dict[str, Any]] = [
            {"tag": "markdown", "content": bullets_md},
            {"tag": "hr"},
            {
                "tag": "note",
                "elements": [{"tag": "plain_text", "content": brief.footnote}],
            },
        ]
        if has_links:
            elements.append(
                {
                    "tag": "action",
                    "actions": [
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": "打开手机版看板"},
                            "type": "primary",
                            "url": brief.mobile_url,
                        },
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": "打开电脑驾驶舱"},
                            "type": "default",
                            "url": brief.pc_url,
                        },
                    ],
                }
            )
        body: dict[str, Any] = {
            "msg_type": "interactive",
            "card": {
                "config": {"wide_screen_mode": True},
                "header": {
                    "title": {"tag": "plain_text", "content": brief.title},
                    "template": header_tpl,
                },
                "elements": elements,
            },
        }
        if sign_secret.strip():
            body["timestamp"] = str(ts_sec)
            body["sign"] = _feishu_sign(ts_sec, sign_secret.strip())
        return body, {}

    if channel == "dingtalk_webhook":
        md = f"### {brief.title}\n\n{bullets_md}\n\n> {brief.footnote}"
        if has_links:
            dt_body: dict[str, Any] = {
                "msgtype": "actionCard",
                "actionCard": {
                    "title": brief.title,
                    "text": md,
                    "btnOrientation": "1",
                    "btns": [
                        {"title": "📱 手机版看板", "actionURL": brief.mobile_url},
                        {"title": "🏛 电脑驾驶舱", "actionURL": brief.pc_url},
                    ],
                },
            }
        else:
            dt_body = {
                "msgtype": "markdown",
                "markdown": {"title": brief.title, "text": md},
            }
        q_params: dict[str, str] = {}
        if sign_secret.strip():
            ts_ms = int((time.time() if now_ts is None else now_ts) * 1000)
            q_params["timestamp"] = str(ts_ms)
            q_params["sign"] = _dingtalk_sign(ts_ms, sign_secret.strip())
        return dt_body, q_params

    raise WebhookValidationError(f"不支持的群机器人渠道：{channel!r}")


def _append_query_params(url: str, extra: dict[str, str]) -> str:
    if not extra:
        return url
    parsed = urlparse(url)
    q = list(parse_qsl(parsed.query, keep_blank_values=True))
    q.extend(extra.items())
    return urlunparse(
        (parsed.scheme, parsed.netloc, parsed.path, parsed.params, urlencode(q), parsed.fragment)
    )


def _check_platform_response(channel: WebhookChannel, resp: httpx.Response) -> tuple[bool, str]:
    if resp.status_code < 200 or resp.status_code >= 300:
        return False, f"HTTP {resp.status_code}"
    try:
        data = resp.json()
    except Exception:
        return True, ""
    if not isinstance(data, dict):
        return True, ""
    # 企微与钉钉返回 {"errcode": 0, "errmsg": "ok"}；飞书返回 {"code": 0} 或 {"StatusCode": 0}
    if channel in {"wecom_webhook", "dingtalk_webhook"}:
        errcode = data.get("errcode")
        if errcode not in (None, 0):
            return False, f"平台返回 errcode={errcode}: {str(data.get('errmsg', ''))[:120]}"
    if channel == "feishu_webhook":
        code = data.get("code", data.get("StatusCode"))
        if code not in (None, 0):
            return False, f"飞书返回 code={code}: {str(data.get('msg', ''))[:120]}"
    return True, ""


def _record_delivery_log(
    session: Session,
    *,
    sub: WebhookSubscription,
    report_kind: ReportKind,
    report_date: date,
    status: str,
    attempts: int,
    http_status: int | None,
    error_message: str,
    payload_sha256: str,
    triggered_by: str,
) -> int:
    did = session.execute(
        text(
            "INSERT INTO im_webhook_delivery_logs"
            " (tenant_id, subscription_id, channel, audience_level, report_kind,"
            "  report_date, status, attempts, http_status, error_message,"
            "  payload_sha256, triggered_by)"
            " VALUES (:t, :sid, :ch, :aud, :rk, :rd, :st, :att, :hst, :err, :sha, :trig)"
            " RETURNING delivery_id"
        ),
        {
            "t": sub.tenant_id,
            "sid": sub.subscription_id,
            "ch": sub.channel,
            "aud": sub.audience_level,
            "rk": report_kind,
            "rd": report_date,
            "st": status,
            "att": attempts,
            "hst": http_status,
            "err": sanitize_webhook_error_message(
                error_message or "", webhook_url=sub.webhook_url
            ),
            "sha": (payload_sha256 or "")[:64],
            "trig": (triggered_by or "scheduler")[:80],
        },
    ).scalar_one()
    return int(did)


def deliver_webhook_brief(
    session: Session,
    sub: WebhookSubscription,
    brief: GroupBriefContent,
    *,
    triggered_by: str = "scheduler",
    http_client: httpx.Client | None = None,
    resolve_dns: bool | None = None,
    max_retries: int = 3,
    backoff_seconds: float = 0.5,
    sleep_fn: Callable[[float], None] = time.sleep,
    config_dir: Path | None = None,
    record_zero_egress_log: bool = True,
) -> DeliveryOutcome:
    """执行单条群机器人订阅的安全校验、渲染、重试推送与审计落库。"""
    locked, lock_reason = is_zero_egress_locked(sub.tenant_id, config_dir)
    if locked:
        did: int | None = None
        if record_zero_egress_log:
            did = _record_delivery_log(
                session,
                sub=sub,
                report_kind=brief.report_kind,
                report_date=date.fromisoformat(brief.report_date),
                status="blocked_zero_egress",
                attempts=0,
                http_status=None,
                error_message=lock_reason,
                payload_sha256="",
                triggered_by=triggered_by,
            )
        return DeliveryOutcome(
            delivery_id=did,
            subscription_id=sub.subscription_id,
            channel=sub.channel,
            audience_level=sub.audience_level,
            report_kind=brief.report_kind,
            status="blocked_zero_egress",
            attempts=0,
            http_status=None,
            error_message=lock_reason,
            payload_sha256="",
        )

    should_resolve_dns = (http_client is None) if resolve_dns is None else resolve_dns

    # 1. SSRF 域名白名单 + HTTPS + DNS 公网校验
    try:
        validated_url = validate_webhook_url(
            sub.channel, sub.webhook_url, resolve_dns=should_resolve_dns
        )
    except WebhookValidationError as exc:
        did = _record_delivery_log(
            session,
            sub=sub,
            report_kind=brief.report_kind,
            report_date=date.fromisoformat(brief.report_date),
            status="blocked_ssrf",
            attempts=0,
            http_status=None,
            error_message=str(exc),
            payload_sha256="",
            triggered_by=triggered_by,
        )
        return DeliveryOutcome(
            delivery_id=did,
            subscription_id=sub.subscription_id,
            channel=sub.channel,
            audience_level=sub.audience_level,
            report_kind=brief.report_kind,
            status="blocked_ssrf",
            attempts=0,
            http_status=None,
            error_message=str(exc),
            payload_sha256="",
        )

    # 2. 按平台渲染卡片 + 业务群二次敏感字段/关键词扫雷
    payload_dict, extra_q = render_webhook_payload(
        sub.channel, brief, sign_secret=sub.sign_secret
    )
    payload_bytes = json.dumps(payload_dict, ensure_ascii=False, sort_keys=True).encode("utf-8")
    payload_sha = hashlib.sha256(payload_bytes).hexdigest()

    if sub.audience_level == "sales_team":
        try:
            assert_sales_team_safe(brief.structured_metrics, payload_dict)
        except SensitivePayloadBlockedError as exc:
            did = _record_delivery_log(
                session,
                sub=sub,
                report_kind=brief.report_kind,
                report_date=date.fromisoformat(brief.report_date),
                status="blocked_sensitive",
                attempts=0,
                http_status=None,
                error_message=str(exc),
                payload_sha256=payload_sha,
                triggered_by=triggered_by,
            )
            return DeliveryOutcome(
                delivery_id=did,
                subscription_id=sub.subscription_id,
                channel=sub.channel,
                audience_level=sub.audience_level,
                report_kind=brief.report_kind,
                status="blocked_sensitive",
                attempts=0,
                http_status=None,
                error_message=str(exc),
                payload_sha256=payload_sha,
            )

    # 3. 发送 + 失败指数退避重试（绝不跟随重定向）
    final_url = _append_query_params(validated_url, extra_q)
    total_attempts = max(1, min(5, int(max_retries)))
    last_status: int | None = None
    last_err = ""
    sent_ok = False
    attempts_used = 0

    own_client = http_client is None
    client = (
        httpx.Client(timeout=8.0, follow_redirects=False, trust_env=False)
        if own_client
        else http_client
    )
    assert client is not None
    try:
        for attempt in range(1, total_attempts + 1):
            attempts_used = attempt
            try:
                resp = client.post(
                    final_url,
                    json=payload_dict,
                    headers={"Content-Type": "application/json; charset=utf-8"},
                )
                last_status = int(resp.status_code)
                ok, err_detail = _check_platform_response(sub.channel, resp)
                if ok:
                    sent_ok = True
                    last_err = ""
                    break
                last_err = sanitize_webhook_error_message(err_detail, webhook_url=final_url)
            except Exception as exc:
                last_status = None
                last_err = sanitize_webhook_error_message(
                    f"{exc.__class__.__name__}: {exc}", webhook_url=final_url
                )[:220]
            if attempt < total_attempts and backoff_seconds > 0:
                sleep_fn(backoff_seconds * (2 ** (attempt - 1)))
    finally:
        if own_client:
            client.close()

    status_str = "sent" if sent_ok else "failed"
    did = _record_delivery_log(
        session,
        sub=sub,
        report_kind=brief.report_kind,
        report_date=date.fromisoformat(brief.report_date),
        status=status_str,
        attempts=attempts_used,
        http_status=last_status,
        error_message=last_err,
        payload_sha256=payload_sha,
        triggered_by=triggered_by,
    )
    return DeliveryOutcome(
        delivery_id=did,
        subscription_id=sub.subscription_id,
        channel=sub.channel,
        audience_level=sub.audience_level,
        report_kind=brief.report_kind,
        status=status_str,
        attempts=attempts_used,
        http_status=last_status,
        error_message=last_err,
        payload_sha256=payload_sha,
    )


# ── CRUD 辅助函数（必须在 boss/admin 的 rls_session 内调用）──────────────────────


def _row_to_subscription(row: Any) -> WebhookSubscription:
    return WebhookSubscription(
        subscription_id=int(row["subscription_id"]),
        tenant_id=str(row["tenant_id"]),
        name=str(row["name"]),
        channel=row["channel"],
        webhook_url=str(row["webhook_url"]),
        sign_secret=str(row["sign_secret"] or ""),
        audience_level=row["audience_level"],
        schedule_kind=str(row["schedule_kind"]),
        morning_time=str(row["morning_time"]),
        evening_time=str(row["evening_time"]),
        cockpit_base_url=str(row["cockpit_base_url"] or ""),
        is_enabled=bool(row["is_enabled"]),
        created_by=str(row["created_by"] or ""),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def list_webhook_subscriptions(
    session: Session, *, tenant_id: str, only_enabled: bool = False
) -> list[WebhookSubscription]:
    cond = " AND is_enabled = TRUE" if only_enabled else ""
    rows = (
        session.execute(
            text(
                "SELECT subscription_id, tenant_id, name, channel, webhook_url, sign_secret,"
                "       audience_level, schedule_kind, morning_time, evening_time,"
                "       cockpit_base_url, is_enabled, created_by, created_at, updated_at"
                f" FROM im_webhook_subscriptions WHERE tenant_id = :t{cond}"
                " ORDER BY subscription_id DESC"
            ),
            {"t": tenant_id},
        )
        .mappings()
        .all()
    )
    return [_row_to_subscription(r) for r in rows]


def get_webhook_subscription(
    session: Session, *, tenant_id: str, subscription_id: int
) -> WebhookSubscription | None:
    row = (
        session.execute(
            text(
                "SELECT subscription_id, tenant_id, name, channel, webhook_url, sign_secret,"
                "       audience_level, schedule_kind, morning_time, evening_time,"
                "       cockpit_base_url, is_enabled, created_by, created_at, updated_at"
                " FROM im_webhook_subscriptions"
                " WHERE tenant_id = :t AND subscription_id = :sid"
            ),
            {"t": tenant_id, "sid": int(subscription_id)},
        )
        .mappings()
        .first()
    )
    return _row_to_subscription(row) if row is not None else None


def create_webhook_subscription(
    session: Session,
    *,
    tenant_id: str,
    name: str,
    channel: WebhookChannel,
    webhook_url: str,
    audience_level: AudienceLevel,
    sign_secret: str = "",
    schedule_kind: str = "both",
    morning_time: str = "08:30",
    evening_time: str = "20:30",
    cockpit_base_url: str = "",
    created_by: str = "",
) -> WebhookSubscription:
    clean_name = (name or "").strip()
    if not clean_name or len(clean_name) > 80:
        raise WebhookValidationError("群名称长度需在 1～80 字之间")
    valid_url = validate_webhook_url(channel, webhook_url, resolve_dns=False)
    valid_base = validate_cockpit_base_url(cockpit_base_url)
    row = (
        session.execute(
            text(
                "INSERT INTO im_webhook_subscriptions"
                " (tenant_id, name, channel, webhook_url, sign_secret, audience_level,"
                "  schedule_kind, morning_time, evening_time, cockpit_base_url, created_by)"
                " VALUES (:t, :n, :ch, :url, :sec, :aud, :sk, :mt, :et, :base, :by)"
                " RETURNING subscription_id, tenant_id, name, channel, webhook_url, sign_secret,"
                "           audience_level, schedule_kind, morning_time, evening_time,"
                "           cockpit_base_url, is_enabled, created_by, created_at, updated_at"
            ),
            {
                "t": tenant_id,
                "n": clean_name,
                "ch": channel,
                "url": valid_url,
                "sec": (sign_secret or "").strip()[:256],
                "aud": audience_level,
                "sk": schedule_kind,
                "mt": morning_time,
                "et": evening_time,
                "base": valid_base,
                "by": (created_by or "")[:80],
            },
        )
        .mappings()
        .one()
    )
    return _row_to_subscription(row)


def update_webhook_subscription(
    session: Session,
    *,
    tenant_id: str,
    subscription_id: int,
    name: str | None = None,
    webhook_url: str | None = None,
    sign_secret: str | None = None,
    audience_level: AudienceLevel | None = None,
    schedule_kind: str | None = None,
    morning_time: str | None = None,
    evening_time: str | None = None,
    cockpit_base_url: str | None = None,
    is_enabled: bool | None = None,
) -> WebhookSubscription | None:
    existing = get_webhook_subscription(
        session, tenant_id=tenant_id, subscription_id=subscription_id
    )
    if existing is None:
        return None
    new_name = (name.strip() if name is not None else existing.name)
    if not new_name or len(new_name) > 80:
        raise WebhookValidationError("群名称长度需在 1～80 字之间")
    new_url = (
        validate_webhook_url(existing.channel, webhook_url, resolve_dns=False)
        if webhook_url is not None
        else existing.webhook_url
    )
    new_base = (
        validate_cockpit_base_url(cockpit_base_url)
        if cockpit_base_url is not None
        else existing.cockpit_base_url
    )
    new_sec = sign_secret.strip()[:256] if sign_secret is not None else existing.sign_secret
    row = (
        session.execute(
            text(
                "UPDATE im_webhook_subscriptions"
                " SET name = :n, webhook_url = :url, sign_secret = :sec,"
                "     audience_level = :aud, schedule_kind = :sk,"
                "     morning_time = :mt, evening_time = :et,"
                "     cockpit_base_url = :base, is_enabled = :en, updated_at = now()"
                " WHERE tenant_id = :t AND subscription_id = :sid"
                " RETURNING subscription_id, tenant_id, name, channel, webhook_url, sign_secret,"
                "           audience_level, schedule_kind, morning_time, evening_time,"
                "           cockpit_base_url, is_enabled, created_by, created_at, updated_at"
            ),
            {
                "t": tenant_id,
                "sid": subscription_id,
                "n": new_name,
                "url": new_url,
                "sec": new_sec,
                "aud": audience_level or existing.audience_level,
                "sk": schedule_kind or existing.schedule_kind,
                "mt": morning_time or existing.morning_time,
                "et": evening_time or existing.evening_time,
                "base": new_base,
                "en": existing.is_enabled if is_enabled is None else bool(is_enabled),
            },
        )
        .mappings()
        .one()
    )
    return _row_to_subscription(row)


def delete_webhook_subscription(
    session: Session, *, tenant_id: str, subscription_id: int
) -> bool:
    deleted = session.execute(
        text(
            "DELETE FROM im_webhook_subscriptions"
            " WHERE tenant_id = :t AND subscription_id = :sid"
            " RETURNING subscription_id"
        ),
        {"t": tenant_id, "sid": int(subscription_id)},
    ).scalar_one_or_none()
    return deleted is not None


def list_webhook_delivery_logs(
    session: Session, *, tenant_id: str, limit: int = 30
) -> list[dict[str, Any]]:
    clamped = max(1, min(200, int(limit)))
    rows = (
        session.execute(
            text(
                "SELECT l.delivery_id, l.subscription_id, s.name AS subscription_name,"
                "       l.channel, l.audience_level, l.report_kind, l.report_date,"
                "       l.status, l.attempts, l.http_status, l.error_message,"
                "       l.payload_sha256, l.triggered_by, l.created_at"
                " FROM im_webhook_delivery_logs l"
                " LEFT JOIN im_webhook_subscriptions s ON s.subscription_id = l.subscription_id"
                " WHERE l.tenant_id = :t"
                " ORDER BY l.created_at DESC, l.delivery_id DESC"
                " LIMIT :lim"
            ),
            {"t": tenant_id, "lim": clamped},
        )
        .mappings()
        .all()
    )
    return [
        {
            "delivery_id": int(r["delivery_id"]),
            "subscription_id": int(r["subscription_id"]),
            "subscription_name": str(r["subscription_name"] or ""),
            "channel": str(r["channel"]),
            "audience_level": str(r["audience_level"]),
            "report_kind": str(r["report_kind"]),
            "report_date": r["report_date"].isoformat() if r["report_date"] else None,
            "status": str(r["status"]),
            "attempts": int(r["attempts"]),
            "http_status": int(r["http_status"]) if r["http_status"] is not None else None,
            "error_message": sanitize_webhook_error_message(str(r["error_message"] or "")),
            "payload_sha256": str(r["payload_sha256"] or ""),
            "triggered_by": str(r["triggered_by"] or ""),
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
        }
        for r in rows
    ]


__all__ = [
    "ALLOWED_WEBHOOK_HOSTS_BY_CHANNEL",
    "AUDIENCE_LABELS_ZH",
    "CHANNEL_LABELS_ZH",
    "AudienceLevel",
    "DeliveryOutcome",
    "GroupBriefContent",
    "ReportKind",
    "SensitivePayloadBlockedError",
    "WebhookChannel",
    "WebhookSsrfError",
    "WebhookSubscription",
    "WebhookValidationError",
    "assert_sales_team_safe",
    "build_group_brief",
    "create_webhook_subscription",
    "delete_webhook_subscription",
    "deliver_webhook_brief",
    "get_webhook_subscription",
    "list_webhook_delivery_logs",
    "list_webhook_subscriptions",
    "mask_webhook_url",
    "render_webhook_payload",
    "sanitize_webhook_error_message",
    "update_webhook_subscription",
    "validate_cockpit_base_url",
    "validate_webhook_url",
]
