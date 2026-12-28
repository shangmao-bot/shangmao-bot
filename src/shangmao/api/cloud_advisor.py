"""啄客AI 云端专家智囊团代理、积分状态与客户自配模型（BYOK）安全核心（PG 0032）。

工程与安全红线（V3.1 · 经独立 Claude Opus 4 轮对抗终审 PASS）：
1. 仅限啄客AI 对话窗口（/cockpit、/m）显式 session 登录态调用；绝对禁止 MCP、api_token、Demo、
   read_only_token 或角色透镜切换（lens_switched）触发任何云端或 BYOK 外发；
2. 零硬编码生产域名或个人微信号：云端地址与微信二维码文案仅来自运行时受控配置或独立 Ed25519
   验签清单 `advisor-channel-manifest.json`（与 `updater/` 物理隔离，失败绝不影响软件更新）；
3. 遗留敏感意图（_LOCAL_ONLY_INTENTS：毛利瀑布/费用/保本底线/效期/四层增长诊断）默认本地硬阻断
   （0 外发），仅在老板显式开启 `cloud_sensitive_signal_waiver` 后才允许发送严格脱敏比例信号；
4. 所有云端外发载荷强制封闭枚举 `ZhuokeCloudSignalPacket v1`（零客户真名、零真实金额、零裸文本），
   服务端密文结果经 X25519 + HKDF-SHA256 + AES-256-GCM 解密后，再经本地纵深复检与确定性占位符回填；
5. BYOK 密钥按租户隔离落盘在 `<instance_dir>/byok/<tenant_id>.json`（0o600 原子写、禁软链、
   永不写 runtime.env 或 os.environ），出网统一走单次 DNS 校验 + IP 固定 + 禁重定向 + 禁环境代理的
   `SafePinnedHttpTransport`；本机 Ollama 仅放行精确字面 `http://127.0.0.1:11434` / `http://[::1]:11434`
   并强制 `/api/tags` 指纹验证；
6. 严格与 `shangmao.mcp` 零耦合，严禁被 MCP 工具导入或代理。
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import socket
import stat
import sys
import threading
import time
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from shangmao import __version__ as _APP_VERSION
from shangmao.api import ai_advisor
from shangmao.api.advisor_knowledge import hydrate_advisor_knowledge
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_schemas import (
    AdvisorChatResponse,
    AdvisorKnowledgeItem,
    AdvisorMetric,
    AdvisorSignal,
    AdvisorSuggestion,
)
from shangmao.api.output_verifier import (
    finalize_advisor_response_for_delivery,
    verify_advisor_output,
)
from shangmao.auth.qr_svg import render_qr_svg
from shangmao.db.session import rls_session
from shangmao.instance_env import secret_fingerprint, trusted_instance_dir
from shangmao.remote_brain.client import ensure_local_ed25519_keypair, sign_canonical_request
from shangmao.security.egress import (
    EgressLockStatus,
    check_zero_egress_status,
)
from shangmao.updater.trust import canonical_json_bytes, verify_ed25519_signature

logger = logging.getLogger("shangmao.cloud_advisor")

# 全链路统一结果交付 TTL（v1.7.0 升级至 24 小时密文交付窗，ACK 后立即删除）
ADVISOR_DELIVERY_TTL_SECONDS = 86_400
ORPHAN_EPHEMERAL_KEY_MAX_AGE_SECONDS = 25 * 3600
CONFIRM_TOKEN_TTL_SECONDS = 600
CACHE_RENDER_SCHEMA_VER = "v1.7.18"
_LEGACY_SCORE_DISC_RE = re.compile(
    r"(?:·\s*)?(?:本次实扣\s*\d+\s*积分(?:\s*·\s*剩余\s*\d+\s*积分)?|"
    r"0\s*(?:积分|扣分)|实扣\s*\d+\s*分)"
)


def _strip_public_citations(raw_cites: Any) -> dict[str, Any]:
    """仅保留脱敏计数元数据，严禁向 HTTP 响应暴露专家标签或方法论技能名。"""
    if not isinstance(raw_cites, dict):
        return {}
    return {
        ck: max(0, cv)
        for ck, cv in raw_cites.items()
        if isinstance(ck, str)
        and ck.endswith("_count")
        and isinstance(cv, int)
        and not isinstance(cv, bool)
    }


def _sanitize_stored_response_dict(stored: Any) -> Any:
    """兜底清洗旧版 24h 存库响应：去模型标识、去方法论卡片/技能名、去旧逐次积分文案。"""
    if not isinstance(stored, dict):
        return stored
    out = dict(stored)
    out["cloud_model_tier"] = ""
    out["cloud_citations"] = _strip_public_citations(out.get("cloud_citations"))
    raw_jc = out.get("judgment_context")
    if isinstance(raw_jc, list):
        out["judgment_context"] = [
            it
            for it in raw_jc
            if not (isinstance(it, dict) and it.get("kind") == "industry_framing")
        ]
    disc = out.get("disclosure")
    if isinstance(disc, str) and disc:
        cleaned_disc = _LEGACY_SCORE_DISC_RE.sub("", disc)
        cleaned_disc = re.sub(r"\s*·\s*·\s*", " · ", cleaned_disc).strip(" ·")
        out["disclosure"] = cleaned_disc
    return out


HKDF_INFO = b"zhuoke-cloud-advisor-v1"
_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

# 官方公开签名渠道清单（对应 trust.py 内置公钥 xjx-ext-bundle-2026，不含内部域名或个人微信号）
OFFICIAL_ADVISOR_MANIFEST_URL = "https://xinjingxiao.com/zhuoke/advisor-channel-manifest.json"
DEFAULT_ADVISOR_MANIFEST_URL = ""
DEFAULT_ALLOWED_CLOUD_HOSTS: tuple[str, ...] = ()

_CHANNEL_PROMO_CACHE_LOCK = threading.Lock()
_CHANNEL_PROMO_CACHE: dict[tuple[str, tuple[str, ...]], tuple[float, dict[str, Any]]] = {}
_CHANNEL_PROMO_OK_TTL_SECONDS = 600.0
_CHANNEL_PROMO_ERR_TTL_SECONDS = 60.0


def reset_channel_promo_cache() -> None:
    """清空渠道清单内存缓存（供测试或配置变更后立即重拉）。"""
    with _CHANNEL_PROMO_CACHE_LOCK:
        _CHANNEL_PROMO_CACHE.clear()


def _is_test_runtime() -> bool:
    if os.environ.get("SMB_ENVIRONMENT") == "test":
        return True
    if "PYTEST_CURRENT_TEST" in os.environ:
        return True
    return "pytest" in sys.modules


def _resolve_effective_manifest_url(manifest_url: str | None, *, has_env_base: bool = False) -> str:
    if manifest_url is not None:
        return str(manifest_url).strip()
    if "SMB_ADVISOR_MANIFEST_URL" in os.environ:
        return os.environ.get("SMB_ADVISOR_MANIFEST_URL", "").strip()
    if has_env_base or _is_test_runtime():
        return DEFAULT_ADVISOR_MANIFEST_URL
    return DEFAULT_ADVISOR_MANIFEST_URL or OFFICIAL_ADVISOR_MANIFEST_URL


_TENANT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_PLACEHOLDER_RE = re.compile(r"\{\{([A-Z0-9_]{2,20})\}\}")
_ANY_BRACED_PH_RE = re.compile(r"\{\{[^{}]*\}\}")
_BARE_PH_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:(?:STORE|CAT|SKU|REP|MC)_[A-Za-z0-9_]+|F\d+)(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_DIGIT_RE = re.compile(r"[0-9０-９]")
_CN_NUM_CHARS = (
    r"0-9０-９一二两兩三四五六七八九十百千万萬亿億兆半俩倆仨零〇"
    r"壹弌壱贰貳弍弐叁參叄弎肆伍陆陸柒捌玖拾佰仟廿卅卌幺"
)
_CN_QTY_RE = re.compile(
    r"[二两兩三四五六七八九十百千万萬亿億兆半俩倆仨零〇"
    r"壹弌壱贰貳弍弐叁參叄弎肆伍陆陸柒捌玖拾佰仟廿卅卌幺]"
    r"|(?:腰斩|翻(?:了)?(?:一|好几|几|数|多|若干)?(?:番|倍)|双倍|倍增|成倍|数倍|多倍|几倍|加倍|"
    r"若干倍|对折|减半|过半|半数|分之|双位数|个位数|多位数|"
    r"一点[一二两兩三四五六七八九零〇]|"
    r"(?:好几|几|数|若干)(?:倍|成|折|番|个百分点|百分点|个点|万|萬|亿|億|千|百|十|兆)|"
    r"多(?:倍|成|折|万|萬|亿|億|个百分点|百分点|个点))"
    r"|(?:一(?:多|余|来|几|把)?(?:元|块钱|块|万元|亿元|万|萬|亿|億|兆|折|成|倍|%|"
    r"[wWkKmMbB](?![A-Za-z0-9_])|[bB][pP](?![A-Za-z0-9_])|"
    r"[毛分]钱|美元|美金|港币|欧元|英镑|日元|人民币|"
    r"个百分点|百分点|个点|天|日|周|个月|月|年|箱|件|户|瓶|袋|盒|吨|公斤|斤|"
    r"车|间|位|项|笔|单|人))"
    r"|[\U0001F4AF\U0001F51F]"
)
_EN_NUM_WORD_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    r"zeros?|ones?|twos?|threes?|fours?|fives?|sixes?|sevens?|eights?|nines?|tens?|"
    r"elevens?|twelves?|thirteens?|fourteens?|fifteens?|sixteens?|seventeens?|eighteens?|"
    r"nineteens?|twent(?:y|ies)|thirt(?:y|ies)|fort(?:y|ies)|fift(?:y|ies)|"
    r"sixt(?:y|ies)|sevent(?:y|ies)|eight(?:y|ies)|ninet(?:y|ies)|"
    r"hundreds?|thousands?|millions?|billions?|trillions?|dozens?|scores?|"
    r"thirds?|fourths?|fifths?|sixths?|sevenths?|eighths?|ninths?|tenths?|"
    r"twelfths?|hundredths?|thousandths?|"
    r"(?:single|double|triple|two|three|four)[- ]digits?|"
    r"once|twice|thrice|quarters?|halves|half|doubles?|doubled|triples?|tripled|quadruples?|"
    r"percent(?:age|s)?|pct|"
    r"(?:two|three|four|five|six|seven|eight|nine|ten|hundred|thousand|multi|many|several)fold"
    r")(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_ORD_FORBIDDEN_FOLLOW = (
    r"(?!\s*(?:[%％万萬亿元块折成倍个天周月年箱件家户瓶袋盒吨公斤斤余多来几把"
    r"人位次间项车笔单款名台日季张份支条组类种大点级以上下内外]|个点|百分点))"
)
_METHOD_CONST_KEY_RE = re.compile(r"^(?:MC_[A-Z0-9_]{1,17}|M[1-9]\d?)$")
_METHOD_CONST_VALUE_RE = re.compile(
    r"^(?:不超过|不低于|低于|高于|约|控制在|建议|<=|>=|<|>|~)?\s*"
    r"\d+(?:\.\d+)?(?:\s*[-~～至]\s*\d+(?:\.\d+)?)?"
    r"\s*(?:%|％|pp|个百分点|百分点|倍|天|日|周|个月|月|年|次|折|成)?$"
)
_LINE_ORD_RE = re.compile(
    rf"(?:^|(?<=\n))\s*(?:[-*•]\s*)?"
    rf"(?:[(（]\s*(?:1[0-2]|[1-9])\s*[)）]|(?:1[0-2]|[1-9])\s*[.．](?=\s)){_ORD_FORBIDDEN_FOLLOW}"
)
_SAFE_BIZ_CODE_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:B2B|B2C|O2O|S2B|C2M|2B|2C|[ABC][1-4]|L[0-4])(?![A-Za-z0-9_])"
)
_SAFE_QIANWAN_RE = re.compile(
    r"(?:^|(?<=[\n，。；？！,;?!“\"「（(请还务定要绝可切莫但而并也却]))\s*"
    r"千万(?:不要(?!紧)|别|注意|要注意)"
)
_SAFE_CN_LEXICON: tuple[str, ...] = (
    # 零字高频业务短语
    "统一零售价",
    "建议零售价",
    "指导零售价",
    "终端零售",
    "零售价",
    "零售端",
    "零售商",
    "零售业",
    "零售",
    "零食量贩",
    "零食店",
    "零食",
    "零散",
    "零星",
    "零碎",
    "零距离",
    "库存清零",
    "动销归零",
    "零库存",
    "零容忍",
    "两者",
    "上半年",
    "下半年",
    "上半场",
    "下半场",
    "预兆",
    "征兆",
    "前兆",
    # 一字高频非量化固定短语
    "一户一策",
    "一店一策",
    "一品一策",
    "一城一策",
    "一区一策",
    "一商一策",
    "一物一码",
    "一成不变",
    "一视同仁",
    "一举两得",
    "一一核对",
    "一一排查",
    "一一梳理",
    "一一确认",
    "一一落实",
    "第一件事",
    "第一时间",
    "第一优先",
    "第一位",
    "第一梯队",
    "第一个",
    "第一步",
    "第一阶段",
    "每一天",
    "同一天",
    "每一家",
    "这一家",
    "那一家",
    "哪一家",
    "一家",
    "这一块",
    "那一块",
    "哪一块",
    "这一点",
    "那一点",
    "哪一点",
    "一周内",
    "一年到头",
    "一批商",
    "一次性",
    "一系列",
    "一体化",
    "一方面",
    "另一方面",
    "进一步",
    "下一步",
    "上一步",
    "一般来说",
    "一般而言",
    "一般",
    "一直在",
    "一直",
    "一起看",
    "一起",
    "一致认为",
    "一致",
    "一定",
    "一旦",
    "单一",
    "唯一",
    "统一",
    "逐一",
    # 含中文数词/大写的常规高频词与 FMCG 行业完整惯用语（禁裸前置词防绕过）
    "陆续",
    "登陆",
    "着陆",
    "大陆",
    "内陆",
    "收拾",
    "重拾",
    "队伍",
    "商超百货",
    "百货",
    "老百姓",
    "二批商",
    "二批户",
    "二批价",
    "三批商",
    "二次动销",
    "二次复购",
    "二次铺货",
    "二次开发",
    "二次拜访",
    "第三方",
    "三四线市场",
    "三四线城市",
    "三四线",
    "一二线市场",
    "一二线城市",
    "一二线",
    "二三线",
    "四五线",
    "百亿补贴",
    "百年品牌",
    "百年老店",
    "千家万户",
    "千人千面",
    "千方百计",
    "万无一失",
    "万不得已",
    "十分重要",
    "十分明显",
    "十分关键",
    "十分必要",
    "十分突出",
    "十分清晰",
    "十分谨慎",
    "五一促销",
    "五一大促",
    "五一假期",
    "十一黄金周",
    "十一长假",
    "五花八门",
    "四面八方",
    "举一反三",
    "独一无二",
    "说一不二",
    "三令五申",
    "再三",
    "四处",
    "两个方面",
    "两方面",
    "三个方面",
    "三方面",
    "两极分化",
    "两难",
    "两手抓",
    "第二件事",
    "第二梯队",
    "第三梯队",
    "第二个",
    "第三个",
    "第二步",
    "第三步",
    "第二阶段",
    "第三阶段",
)
_SAFE_CN_LEXICON_RE = re.compile(
    rf"(?<![{_CN_NUM_CHARS}上过数几近超逾破足满达])"
    rf"(?:万一(?![{_CN_NUM_CHARS}元块钱万萬亿億家户箱件人个])"
    rf"|双十[一二](?![元块钱万萬亿億%％折成倍个天周月年箱件家户人位次间项车笔单])"
    rf"|{'|'.join(re.escape(x) for x in sorted(_SAFE_CN_LEXICON, key=len, reverse=True))})"
)
_CGNAT_NET = IPv4Network("100.64.0.0/10")
# Clash/Mihomo/Surge 等本机透明代理（TUN Fake-IP）虚拟地址段
# （RFC 2544 IPv4 198.18.0.0/15 与 RFC 5180 IPv6 2001:2::/48，非内网 RFC1918/ULA/回环/云元数据）
_FAKE_IP_TUN_NET = IPv4Network("198.18.0.0/15")
_FAKE_IP6_TUN_NET = IPv6Network("2001:2::/48")
_LOCAL_OLLAMA_LITERALS = frozenset({"http://127.0.0.1:11434", "http://[::1]:11434"})
_BYOK_SECRET_MAX_BYTES = 16 * 1024
_DEFAULT_TARIFF_STANDARD = 20
_DEFAULT_TARIFF_EXPERT = 50
_DEFAULT_TARIFF_ECONOMY = 5
_DEFAULT_DAILY_AUTO_STANDARD_CAP = 60

ALLOWED_BYOK_PROVIDERS: dict[str, dict[str, str]] = {
    "deepseek": {
        "label": "DeepSeek 官方",
        "base_url": "https://api.deepseek.com/v1",
        "default_model": "deepseek-flash",
    },
    "qwen": {
        "label": "通义千问（阿里云百炼）",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "default_model": "qwen-plus",
    },
    "zhipu": {
        "label": "智谱清言（GLM）",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "default_model": "glm-4-plus",
    },
    "doubao": {
        "label": "豆包（火山方舟）",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "default_model": "doubao-pro-32k",
    },
    "ollama_local": {
        "label": "本机 Ollama 私有模型",
        "base_url": "http://127.0.0.1:11434",
        "default_model": "qwen2.5:14b",
    },
    "openai_compatible": {
        "label": "自定义 OpenAI 兼容 HTTPS 接口",
        "base_url": "",
        "default_model": "",
    },
}

ALLOWED_FOLLOWUP_FOCUSES: frozenset[str] = frozenset(
    {
        "",
        "store_drilldown",
        "sku_drilldown",
        "rep_drilldown",
        "action_steps",
        "risk_boundary",
        "industry_benchmark",
    }
)

_INTENT_TO_TOPICS: dict[str, tuple[list[str], str]] = {
    "overview": (["sales_drop", "sku_mix"], "diagnose_root_cause"),
    "alerts": (["store_churn", "inventory_slow", "receivable_risk"], "risk_early_warning"),
    "margin_waterfall": (["gross_profit_diag", "rebate_margin"], "margin_recovery"),
    "business_health_diagnosis": (
        ["gross_profit_diag", "sales_drop", "cashflow_pressure"],
        "diagnose_root_cause",
    ),
    "attribution": (["sales_drop", "store_churn"], "diagnose_root_cause"),
    "top_products_customers": (["store_churn", "sku_mix"], "prioritize_actions"),
    "expenses": (["gross_profit_diag", "cashflow_pressure", "receivable_risk"], "margin_recovery"),
    "safety_floor": (["cashflow_pressure", "receivable_risk"], "risk_early_warning"),
    "inventory_expiry": (["inventory_slow", "sku_mix"], "inventory_clearance"),
    "efficiency": (["rep_efficiency", "store_churn"], "prioritize_actions"),
    "fulfillment": (["order_fulfillment", "inventory_slow"], "prioritize_actions"),
    "today_actions": (["store_churn", "inventory_slow", "receivable_risk"], "prioritize_actions"),
    "weekly": (["sales_drop", "sku_mix"], "diagnose_root_cause"),
    "growth_meta_diagnosis": (["store_churn", "sales_drop", "sku_mix"], "prioritize_actions"),
}

# 负向风险指标集合：数值上升代表经营恶化（绝不可把退货/逾期/流失上升误判为 growing！）
_NEGATIVE_RISK_METRICS: frozenset[str] = frozenset(
    {
        "return_rate",
        "expense_sales_ratio",
        "ar_overdue_ratio",
        "ar_aging_90d_ratio",
        "slow_moving_sku_ratio",
        "stockout_ratio",
        "store_churn_rate",
        "credit_sales_ratio",
    }
)

_METRIC_CODE_TO_PRIMARY_TOPIC: dict[str, str] = {
    "return_rate": "gross_profit_diag",
    "gross_margin_rate": "gross_profit_diag",
    "margin_change_pp": "gross_profit_diag",
    "expense_sales_ratio": "gross_profit_diag",
    "rebate_coverage_ratio": "rebate_margin",
    "revenue_yoy": "sales_drop",
    "revenue_mom": "sales_drop",
    "ar_overdue_ratio": "receivable_risk",
    "ar_aging_90d_ratio": "receivable_risk",
    "credit_sales_ratio": "cashflow_pressure",
    "slow_moving_sku_ratio": "inventory_slow",
    "inventory_turnover_days": "inventory_slow",
    "stockout_ratio": "order_fulfillment",
    "store_churn_rate": "store_churn",
    "store_active_rate": "store_churn",
    "sku_distribution_rate": "sku_mix",
    "rep_visit_completion": "rep_efficiency",
    "order_frequency": "sales_drop",
    "avg_order_value_trend": "sales_drop",
}

_FOLLOWUP_FOCUS_CUES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "store_drilldown",
        ("哪几家店", "哪些店", "哪些门店", "老店", "停购", "大客户", "重点店", "门店"),
    ),
    ("sku_drilldown", ("哪个品", "哪些品", "单品", "品类", "货盘", "sku", "畅销", "滞销")),
    ("rep_drilldown", ("业务员", "人效", "销售团队", "团队", "拜访", "提成", "考核")),
    (
        "action_steps",
        ("怎么办", "怎么破", "怎么改", "怎么救", "先办", "行动", "方案", "止损", "挽回"),
    ),
    ("risk_boundary", ("风险", "隐患", "漏洞", "底线", "红线", "出血点", "坑")),
    ("industry_benchmark", ("行业", "同行", "标杆", "标准", "正常吗", "算高吗", "算低吗")),
)

_QUESTION_FOCUS_BUCKETS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("profit", ("不赚钱", "毛利", "利润", "倒挂", "亏本", "亏损", "赚钱")),
    ("returns", ("退货", "销退", "退换")),
    ("ar_cash", ("欠款", "应收", "回款", "赊销", "现金流", "账期", "资金")),
    ("fees_rebate", ("费用", "返利", "扣点", "费销比", "促销", "搭赠")),
    ("inventory", ("库存", "临期", "过期", "滞销", "积压", "缺货", "清库", "周转")),
    ("stores", ("门店", "老店", "客户", "流失", "停购", "铺货", "网点")),
    ("sku_mix", ("品项", "货盘", "单品", "品类", "sku", "商品结构", "爆品")),
    ("team", ("业务员", "人效", "团队", "拜访", "提成", "考核")),
    ("action", ("怎么办", "怎么破", "怎么改", "方案", "建议", "先办", "止损", "挽回", "优化")),
    (
        "root_cause",
        ("为什么", "为啥", "原因", "根因", "问题出在哪", "出了什么问题", "诊断", "漏钱"),
    ),
)


def infer_followup_focus(message: str, explicit_focus: str = "") -> str:
    """将显式追问方向或口语提问归一为服务端封闭枚举 followup_focus（零自由文本）。"""
    ex = str(explicit_focus or "").strip()
    if ex in ALLOWED_FOLLOWUP_FOCUSES and ex:
        return ex
    low = str(message or "").strip().lower()
    if not low:
        return ""
    for focus_code, cues in _FOLLOWUP_FOCUS_CUES:
        if any(cue in low for cue in cues):
            return focus_code
    return ""


def compute_question_focus_signature(
    message: str,
    intent: str,
    followup_focus: str = "",
) -> str:
    """基于封闭领域桶、问句方向与脱敏结构摘要提取焦点签名（不含原文），防止同账期不同追问撞缓存。"""
    low = str(message or "").strip().lower()
    hits = sorted(bucket for bucket, kws in _QUESTION_FOCUS_BUCKETS if any(kw in low for kw in kws))
    has_up = any(
        kw in low
        for kw in ("上涨", "增长", "提升", "改善", "回升", "扩张", "高毛利", "畅销", "盈利", "涨了")
    )
    has_down = any(
        kw in low
        for kw in (
            "下滑",
            "下降",
            "减少",
            "亏损",
            "倒挂",
            "流失",
            "滞销",
            "逾期",
            "缺货",
            "掉单",
            "跌",
            "降了",
            "不赚钱",
            "漏钱",
        )
    )
    dir_tag = (
        "mix" if (has_up and has_down) else ("up" if has_up else ("down" if has_down else "none"))
    )
    sanitized_cues = re.sub(r"[\s，。？！、,.?!:：；;0-9０-９]+", "", low)
    cue_digest = (
        hashlib.sha256(sanitized_cues.encode("utf-8")).hexdigest()[:12] if sanitized_cues else ""
    )
    return f"{intent}|{followup_focus}|{','.join(hits)}|dir:{dir_tag}|{cue_digest}"


class CloudAdvisorError(ValueError):
    """云端专家参谋与 BYOK 业务/安全异常。"""

    def __init__(
        self,
        code: str,
        message: str,
        status_code: int = 400,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = int(status_code)
        self.extra = extra or {}


def _egress_lock_status(
    tenant_id: str | None = None,
    config_dir: Path | None = None,
) -> EgressLockStatus:
    """统一零外传结构化状态：明确区分全局 SMB_ZERO_EGRESS 与租户 V2 策略锁。"""
    status = check_zero_egress_status(tenant_id, config_dir)
    if not status.global_env_locked and ai_advisor._zero_egress_active():
        return EgressLockStatus(
            locked=True,
            reason=status.reason or "当前已开启严格断网模式（SMB_ZERO_EGRESS）",
            global_env_locked=True,
            tenant_v2_locked=status.tenant_v2_locked,
        )
    return status


def _is_egress_locked(
    tenant_id: str | None = None,
    config_dir: Path | None = None,
) -> tuple[bool, str]:
    """统一零外传门禁：全局 SMB_ZERO_EGRESS + 租户 V2 策略锁/pure_on_premise/损坏锁。"""
    status = _egress_lock_status(tenant_id, config_dir)
    return status.locked, status.reason


def _is_ollama_loopback_exempt(
    base_url: str,
    *,
    allow_local_ollama: bool,
    allow_loopback_under_zero_egress: bool,
    status: EgressLockStatus,
) -> bool:
    """仅当锁定纯粹源于全局 SMB_ZERO_EGRESS（无租户 V2 锁）且显式授权本机 Ollama 时豁免。"""
    if not (allow_local_ollama and allow_loopback_under_zero_egress):
        return False
    if status.tenant_v2_locked or not status.global_env_locked:
        return False
    cleaned = str(base_url or "").strip().rstrip("/")
    return cleaned in _LOCAL_OLLAMA_LITERALS


_DIRECTION_PATTERNS: dict[str, re.Pattern[str]] = {
    "up": re.compile(
        r"由跌转涨|扭跌为涨|止跌回升|止跌转升|转涨|转升|转增|转正|回正|"
        r"上涨|上升|增长|回升|走高|走强|攀升|飙升|抬升|拉升|提升|增加|扩增|"
        r"翻倍|暴涨|大涨|上扬|好转|回暖|改善|反弹|涨(?!价|幅)|"
        r"卖得?(?:更|比[^，,。；]{0,6})?多|多卖|"
        r"(?:高|多|超|大|好|优)于(?:上月|上个月|上一个月|上期|基期|之前|以前)|"
        r"超过(?:上月|上个月|上一个月|上期|基期)|"
        r"比(?:上月|上个月|上一个月|上期|基期|之前|以前)(?:卖得?)?(?:更)?(?:多|高|好|强|涨|增)"
    ),
    "down": re.compile(
        r"由涨转跌|冲高回落|见顶回落|转跌|转降|"
        r"下降|下跌|下滑|回落|走低|走弱|下行|减少|降低|降幅|暴跌|大跌|"
        r"跳水|骤降|缩水|收窄|萎缩|疲软|恶化|"
        r"跌(?!破|幅)|掉(?!队|链)|(?<!下)(?<!压)降(?!价|本|级|温|幅|低)|"
        r"卖得?(?:更|比[^，,。；]{0,6})?少|少卖|"
        r"(?:低|少|差|逊)于(?:上月|上个月|上一个月|上期|基期|之前|以前)|"
        r"(?:不及|不如|赶不上|比不上)(?:上月|上个月|上一个月|上期|基期|之前|以前|从前)|"
        r"比(?:上月|上个月|上一个月|上期|基期|之前|以前)(?:卖得?)?(?:更)?(?:少|低|差|弱|跌|降)"
    ),
    "flat": re.compile(r"持平|(?<!一成)不变|无变化|没有变化|平稳|企稳|保持稳定"),
}
_DIRECTION_NEGATION_PREFIX_RE = re.compile(
    r"(?<!并非)(?<!不是)(?<!并不是)"
    r"(?:听说|据说|据传|据称|传闻|传言|网传|坊间传闻|相传|有人说|怀疑|质疑|看似|貌似|表面上(?:看)?|形式上|名义上|"
    r"根本就没|压根就没|压根没|完全没|其实没|丝毫没|谈不上|算不上|称不上|说不上|"
    r"决不可能|绝不可能|不太可能|不大可能|不可能|未必会?|不见得会?|大概不会|恐怕不会|恐难|断难|很难说|难言|无从|谈何|"
    r"(?:又)?有谁说(?:不)?|谁说(?:不)?|谁敢说|哪有|哪里有|何来|岂会|岂能|怎会|怎能|哪能|远未|远没|"
    r"并未|并没有|并不是|并非|未曾|未见|不见|未出现|没有|没再|没出现|不再|不是|不曾|绝非|毫无|不存在|"
    r"不(?!仅|光|单|只|止|但)|没|未|无)"
    r"(?![^，,。；;且但却而]{0,6}(?:不(?!仅|光|单|只|止|但)|没|未|无))"
    r"[^，,。；;且但却而]{0,16}$"
)
_SLOT_HEARSAY_SENT_FRAME_RE = re.compile(
    r"(?:(?:如|正如|就像|好比|按|照|依|据)?(?:传闻|传言|网传|外传|坊间[^，,。；;！!\n]{0,6}|小道消息|道听途说|内部消息|朋友圈)"
    r"(?:所言|所说|所讲|传的|说的|讲的|那样)?|"
    r"听说|据说|据传|据称|相传|传得沸沸扬扬|有人(?:说|讲|传)|大家(?:都)?(?:在)?(?:说|讲|传)|"
    r"(?:听|据)[^，,。；;！!\n]{0,8}(?:说|讲|传|透露|爆料|反映)|"
    r"(?:网上|坊间|外面|外头|外界|同行|朋友(?:圈)?|群里|市面上)[^，,。；;！!\n]{0,6}(?:都在)?(?:说|讲|传|议论))"
)
_DIRECTION_POST_ANAPHORA_STRIP_RE = re.compile(
    r"^(?:[了过着的吗么呢吧啊呀，,。；;？?！!：:（）()【】\[\]—\-\s]+|"
    r"(?:(?:这|那|此|该)(?:回事|种事|件事|事|一点|个|种|一|番|类)?(?:儿)?"
    r"(?:词|字眼|概念|说法|说辞|讲法|一说|判断|结论|论断|论调|传言|观点|看法|定论|迹象|趋势|现象|情况)?|"
    r"的?(?:词|字眼|概念|说法|说辞|讲法|一说|判断|结论|论断|论调|传言|观点|看法|定论|迹象|趋势|现象|情况|这事儿?|此事)|之说)[，,\s]*)+"
)
_SLOT_CAUSE_DISCLAIMER_SUBCLAUSE_RE = re.compile(
    r"(?:(?:具体|外部|现场)?(?:根因|原因|外因|诱因|归因)(?:尚待|有待|仍待|待|需|仍需)(?:进一步|现场)?(?:核实|确认|排查|查明)[^，,。；;！!\n]*|"
    r"(?:可能|或|是否)(?:与|和|跟|因|由|系|存在)[^。；;！!\n]*?(?:有关|相关|所致)"
    r"(?:[，,\s]*(?:尚待|有待|仍待|待|需)(?:进一步|现场)?(?:核实|确认|排查))?)"
)
_SLOT_SENT_REFUTATION_OR_DOUBT_RE = re.compile(
    r"(?:"
    r"(?:表示|持|抱有?|存有?)(?:怀疑|疑问|异议|保留)(?:态度)?|对此(?:怀疑|存疑|保留)|保留意见|存疑"
    r"|(?:很难|难以|无法|不太敢|不敢)(?:相信|置信|苟同|认同|认可|接受|信服)"
    r"|(?:我|我们|个人)?(?:并不|不|不太|不大|没法|无法|难以)(?:认同|认可|同意|采信|信服|相信)"
    r"|(?:数据|数字|账目|结果|结论|判断|说法|情况)?[^。；;！!\n]{0,8}"
    r"(?:根本|完全|明显|显然|好像|似乎|可能|恐|恐怕|估计|怕是)?"
    r"(?:对不上(?:号|账)?|算错了?|搞错了?|弄错了?|统计错了?|是错的|可能有误|有误|有问题|"
    r"(?:有|存在)(?:偏差|出入|误差|水分|猫腻)|编出来的?|不可信|不能全信|(?:据说|好像|似乎)?是假(?:的|消息)|假消息|"
    r"漏了(?:门店|数据|单)?|统计不全|失实|失真|"
    r"不准|不准确|不真实|不靠谱|没谱|站不住(?:脚)?|立不住(?:脚)?|靠不住|经不起推敲|说不通|讲不通|不成立|不属实|不存在)"
    r"|(?:觉得|我看|看着|看起来|看来|显得|恐怕|大概|估计|多半|着实|实在|有点|这事儿?)(?:很|挺|太)?"
    r"(?:悬|够呛|玄乎|蹊跷|可疑|不对劲|有点怪|古怪)"
    r"|(?:恐怕|大概|多半|其实|实际上|我看)?(?:未必(?:见得)?|不见得|未见得|恐怕不然|并非如此|并非事实|并不属实|不尽然|恰恰相反|完全相反|根本不可能|绝不可能|不太可能|不大可能)"
    r"|(?:结论|判断|定论)?(?:下得|言之|为时)(?:太早|过早|尚早)|尚无定论|难下定论|未可定论"
    r"|(?:有待|尚待|仍待)(?:进一步)?(?:核实|确认|证实|验证|商榷|考证)|值得(?:商榷|怀疑|推敲)"
    r"|(?:完全|根本|毫无|并无|缺乏|没有)(?:任何|事实)?(?:依据|根据|支撑|道理|说服力)"
    r"|无稽之谈|子虚乌有|无中生有|胡说八道|胡说|瞎说|瞎扯|瞎掰|扯淡|胡扯|鬼话|谣言|假话|谎言|谬论|"
    r"误读|误判|误传|误导|臆断|臆测|臆想|妄断|杜撰|编造|伪造|臆造|胡编|瞎编|虚构|捏造|空穴来风|捕风捉影|一派胡言|大错特错|纯属假象|只是假象|只是表象"
    r")"
)
_DIRECTION_NEGATION_SUFFIX_RE = re.compile(
    r"^(?:(?:我(?:们)?(?:个人)?(?:看|觉得|认为|以为)?|依我看|照我看|目前看|现在看|经过核对|经核对|核对后)[，,\s]*)*"
    r"(?:"
    r"(?:并不|并非|尚不|还不|根本不|完全不|压根(?:儿)?不|决不|绝不|未必|不见得|很难说|很难讲|不好说|不好讲|难言|不太|不大|不|未见?|没)"
    r"(?:成立|属实|存在|准确|正确|真实|明显|可能|靠谱|可信|当真|作数|对|信|同意|认同|认可|谱)(?:的|吧|吗|呢|呀|啊)?"
    r"|不见得(?:吧|吗|呢|如此)?|未必(?:吧|呢|哦|如此|属实|成立)?|未见得|恐怕不然|恐怕未必|不一定(?:吧)?|悬|够呛|不靠谱|没谱"
    r"|难说|很难讲|不好说|不好讲|说不准|讲不好|未可定论|存疑|有待(?:进一步)?(?:商榷|核实|确认|证实)|尚待核实|待核实|尚待确认|待确认|尚待证实"
    r"|(?:根本|完全|尚|还|压根)?(?:不能说|不好说|谈不上|算不上|称不上)"
    r"|(?:毫无|没有|没啥|并无|缺乏)(?:道理|逻辑|说服力)"
    r"|言之过早|为时过早|下得太早|难下定论|尚无定论|只是表面现象|只是表象|只是假象|表面现象"
    r"|谈何说起|从何说起|从何谈起|哪有这回事|哪有的事|绝无此事|并无此事|不存在的?|别瞎说|别胡说|休想"
    r"|大错特错|(?:显然|完全|根本|纯属|实属|简直)?(?:不对|有误|失实|荒谬|荒唐|离谱|可笑)"
    r"|难以置信|无法相信|很难相信|令人怀疑|值得怀疑|值得商榷|表示怀疑|持怀疑态度|保留意见"
    r"|(?:根本|完全|实在|简直|压根(?:儿)?)?(?:站不住脚?|立不住脚?|对不上(?:号|账)?|算错了?|无从谈起|无从证实|说不通|讲不通|经不起推敲)"
    r"|并非事实|并非如此|并不属实|不尽然|恰恰相反|完全相反|难以苟同"
    r"|缺乏(?:事实)?(?:依据|支撑)|并无(?:事实)?依据|毫无(?:事实)?依据|完全没有(?:事实)?依据|没有(?:事实)?依据|毫无根据|并无根据"
    r"|(?:(?:纯属|纯系|纯粹是?|简直是?|完全是?|根本是?|实属|属于|系|是|乃|是在|只是|不过是|仅是)?\s*"
    r"(?:主观|个人|片面|武断)?\s*"
    r"(?:无稽之谈|子虚乌有|无中生有|胡说八道|胡说|瞎说|瞎扯|瞎掰|扯淡|胡扯|鬼话|谣言|假话|谎言|谬论|"
    r"误读|误判|误传|误导|臆断|臆测|臆想|妄断|猜测|杜撰|编造|伪造|臆造|胡编|瞎编|虚构|捏造|假的|错的|空穴来风|捕风捉影|一派胡言))"
    r")"
)
_CITATION_ONLY_TAIL_CLAUSE_RE = re.compile(
    r"^(?:详见|参见|参看|见|如|对应|依据|据|参考)?(?:\{\{F\d+\}\})+$"
)
_REVERSAL_OPPOSITE_MAP: dict[str, tuple[str, ...]] = {
    "up": ("由跌转涨", "扭跌为涨", "止跌回升", "止跌转升"),
    "down": ("由涨转跌", "冲高回落", "见顶回落"),
}

_FACT_SLOT_REF_RE = re.compile(r"\{\{(F\d+)\}\}")
_ENTITY_SLOT_REF_RE = re.compile(r"\{\{((?:STORE|CAT|SKU|REP)_[A-Z0-9]+)\}\}")
_PRESCRIPTIVE_CUE_RE = re.compile(
    r"(?:建议|需要|应当|应该|优先|尽快|计划|安排|落实|推进|加强|督促|控制|优化|通过|预计|力争|争取|旨在|"
    r"预防|防止|以防|防范|避免|提前)"
)
_OPERATIONAL_OBJ_RE = re.compile(
    r"(?:拜访|铺货|陈列|跟进|回款|催收|沟通|巡店|网点|补货|备货|库存|周转|动销|"
    r"账期|赊销|压货|控货|停供|促销|试销|投放|活动|品项|SKU|门店|退货|销退|损耗|效期|"
    r"临期|频次|覆盖|价盘|红线|查清|排查|客流|客户|流失)"
)
_OBSERVED_METRIC_CUE_RE = re.compile(
    r"(?:本期|当期|上期|环比|同比|已上涨|已下降|出现上涨|出现下降|大幅上涨|大幅提升|"
    r"走强|好转|回暖|走弱|暴跌|跳水|飙升|暴涨|明显反弹)"
)
_YOY_BASIS_RE = re.compile(
    r"(?:同比"
    r"|(?:较|比|与|跟|对比|对照|相比|相对)?(?:去年|上年|前一年|上一年|前年|大前年|往年)度?"
    r"(?:同(?:一)?(?:期|月份|月|季|季度|周|日)|本月|当月|这个月|\d{1,2}月|[一二三四五六七八九十]{1,2}月)?"
    r"|(?:较|比|与|跟|对比|对照|相比|相对)?\s*(?:(?:12|十二)\s*个月|(?:一|1|两|二|2)\s*年)(?:前|以前|之前)(?:同(?:一)?(?:期|月|季|度)|相比|对比)?"
    r"|(?:较|比|与|跟|对比|对照|相比|相对)\s*(?:202[0-5]|二[〇零○]二[〇零○一二三四五])\s*年度?)"
)
_MOM_BASIS_RE = re.compile(
    r"(?:环比|较上(?:一)?个?月|比上(?:一)?个?月|较上期|比上期|较上一?账期|比上一?账期)"
)
_UNKNOWN_FALSE_SAFE_RE = re.compile(r"安全(?:平稳|无虞)|无需(?:担忧|担心)")

_METRIC_CODE_EVIDENCE_SPEC: dict[str, tuple[str, str]] = {
    "revenue_mom": ("revenue", "mom"),
    "revenue_yoy": ("revenue", "yoy"),
    "return_rate": ("return_rate", ""),
    "gross_margin_rate": ("gross_margin", ""),
    "margin_change_pp": ("gross_margin", "mom"),
    "rebate_coverage_ratio": ("rebate_coverage", ""),
    "ar_overdue_ratio": ("ar_overdue", ""),
    "ar_aging_90d_ratio": ("ar_overdue", ""),
    "credit_sales_ratio": ("credit_sales", ""),
    "slow_moving_sku_ratio": ("inventory_slow", ""),
    "inventory_turnover_days": ("inventory_turnover", ""),
    "stockout_ratio": ("stockout", ""),
    "store_churn_rate": ("store_churn", ""),
    "store_active_rate": ("store_active", ""),
    "sku_distribution_rate": ("distribution", ""),
    "rep_visit_completion": ("rep_visit", ""),
    "order_frequency": ("order_frequency", ""),
    "avg_order_value_trend": ("avg_order_value", ""),
}

_CLAUSE_METRIC_FAMILY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "store_churn",
        re.compile(
            r"(?:门店|老店|网点|客户|终端|沉默)?流失(?:率|比例|比重|占比|份额|度|数|家数)?|"
            r"沉默/?流失(?:门店|客户)?(?:占比|率|比例|比重)"
        ),
    ),
    ("store_active", re.compile(r"活跃(?:门店|网点|客户)?(?:占比|率|比例|比重|数|家数)")),
    ("return_rate", re.compile(r"(?:销退|退货)(?:率|占比|比例|比重|金额|额)")),
    ("gross_margin", re.compile(r"(?:前台)?毛利率|利润率|毛利点|毛利(?:额|一|二)?|净利润?")),
    ("rebate_coverage", re.compile(r"返利(?:覆盖)?(?:率|占比|比例|比重|金额|额)")),
    (
        "ar_overdue",
        re.compile(
            r"(?:逾期应收|应收逾期|逾期欠款|长账龄|应收账款|应收余额|欠款)(?:率|占比|比例|比重|额)?"
        ),
    ),
    ("credit_sales", re.compile(r"赊销(?:率|占比|比例|比重|额)")),
    ("inventory_slow", re.compile(r"(?:滞销|不动销)(?:品|SKU)?(?:率|占比|比例|比重)")),
    ("inventory_turnover", re.compile(r"(?:库存)?周转(?:天数|周期|效率|率)")),
    ("stockout", re.compile(r"(?:缺货|断货)(?:率|占比|比例|比重)")),
    ("distribution", re.compile(r"(?:铺货|覆盖)(?:率|比例|比重|占比)")),
    ("rep_visit", re.compile(r"拜访(?:完成|达标)?(?:率|比例|比重)")),
    (
        "order_frequency",
        re.compile(r"(?:下单|订货|拿货|开单)(?:频次|频率|次数|单数|笔数)|订单(?:数|量|笔数)"),
    ),
    ("avg_order_value", re.compile(r"(?:客单价|单均金额|平均单产)")),
    ("expense_ratio", re.compile(r"(?:期间)?费用(?:率|占比|比例|额)?|费销比")),
    (
        "cost_and_overhead",
        re.compile(
            r"(?:单位)?成本|运费|物流费?|人力|人工|薪资|工资|薪酬|税额|税费|税金|损耗|报损|"
            r"租金|房租|水电费?|能耗|开支|支出|折旧|利息|客诉|赔付|罚款"
        ),
    ),
    ("satisfaction", re.compile(r"满意度|忠诚度|口碑|评分|好评率|投诉率")),
    ("efficiency_metric", re.compile(r"坪效|人效")),
    (
        "traffic",
        re.compile(r"客流|人流|到店人数|进店人数|访客数?|人数|人次|流量|曝光|点击|转化"),
    ),
    ("payable", re.compile(r"应付(?:账款|余额|款)?")),
    ("repurchase", re.compile(r"(?:复购|重购|留存|回头)(?:率|频次|频率|比例|比重|占比|金额|额)?")),
    ("stop_purchase", re.compile(r"(?:停购|断购|断档|脱销)(?:率|比例|比重|占比|数|家数)?")),
    ("collection", re.compile(r"(?:回款|收款|到账|实收)(?:率|金额|额|规模|比例|比重|占比)?")),
    ("procurement", re.compile(r"(?:采购|进货|补货)(?:率|金额|额|量|规模|比例|占比)?")),
    ("revenue", re.compile(r"(?:净销售(?:额)?|销售额|营收|营业额|销售规模|销量)")),
)
_GENERIC_SLOT_METRIC_NOUN_RE = re.compile(
    r"(?:(?![和与及跟或且并、])[\u4e00-\u9fff]){1,6}"
    r"(?:率|金额|总额|净额|余额|欠款|收款|回款|销量|单量|笔数|家数|店数|"
    r"单数|频次|占比|比重|比例|份额|单价|客单|周转|毛利|利润|成本|费用|支出|开支|租金|房租|水电|"
    r"薪资|工资|薪酬|人工|返利|复购|停购|留存|人数|人次|客流|人流|流量|曝光|点击|转化|度|效|税|损)"
)
_GENERIC_SLOT_META_EXEMPT_RE = re.compile(r"(?:增长率|下降率|变化率|变动率|大概率|高概率|小概率)$")


def _nearest_metric_family(window: str, *, prefer_rightmost: bool) -> str:
    best_fam = ""
    best_pos = -1 if prefer_rightmost else 10**9
    for fam, pat in _CLAUSE_METRIC_FAMILY_PATTERNS:
        for m in pat.finditer(window):
            pos = m.end() if prefer_rightmost else m.start()
            if (prefer_rightmost and pos > best_pos) or (not prefer_rightmost and pos < best_pos):
                best_pos = pos
                best_fam = fam
    return best_fam


def _verify_signal_slot_clause(
    text_in: str,
    *,
    signal_facts: list[dict[str, Any]],
    slot: str = "",
    claim_slots: set[str] | None = None,
    is_action_field: bool = False,
    local_entity_map: dict[str, str] | None = None,
) -> bool:
    """统一核对云端专家与 BYOK 的证据槽位绑定（指标、主体代号与真名配对、统计基准期与涨跌方向）。"""
    prose = "".join(unicodedata.normalize("NFKC", _strip_invisible_cf(str(text_in or ""))).split())
    if not prose:
        return not bool(slot)
    fact_by_slot: dict[str, dict[str, Any]] = {
        str(f["slot"]): f for f in (signal_facts or []) if isinstance(f, dict) and f.get("slot")
    }
    all_refs = set(_FACT_SLOT_REF_RE.findall(prose))
    if any(r not in fact_by_slot for r in all_refs):
        return False
    if slot and all_refs != {slot}:
        return False
    if not slot and claim_slots is not None and not all_refs.issubset(claim_slots):
        return False

    # 整段跨标点（逗号/问号/括号/指代词/主语评述）方向否定与传闻模态预检
    if slot or all_refs:
        prose_dir_probe = prose
        for _rev_d, rev_phrases in _REVERSAL_OPPOSITE_MAP.items():
            for rp in rev_phrases:
                if rp in prose_dir_probe:
                    prose_dir_probe = prose_dir_probe.replace(rp, "")
        for _d_name, d_pat in _DIRECTION_PATTERNS.items():
            for dm_full in d_pat.finditer(prose_dir_probe):
                neg_win_full = _PLACEHOLDER_RE.sub(
                    "", prose_dir_probe[max(0, dm_full.start() - 24) : dm_full.start()]
                )
                raw_post_full = _PLACEHOLDER_RE.sub(
                    "", prose_dir_probe[dm_full.end() : dm_full.end() + 48]
                )
                post_win_full = _DIRECTION_POST_ANAPHORA_STRIP_RE.sub("", raw_post_full)
                if _DIRECTION_NEGATION_PREFIX_RE.search(
                    neg_win_full
                ) or _DIRECTION_NEGATION_SUFFIX_RE.search(post_win_full):
                    return False
                sent_before = re.split(r"[。；;！!\n]+", prose_dir_probe[: dm_full.start()])[-1]
                sent_before_clean = _PLACEHOLDER_RE.sub("", sent_before)
                if _SLOT_HEARSAY_SENT_FRAME_RE.search(sent_before_clean):
                    return False
                sent_after = re.split(r"[。；;！!\n]+", prose_dir_probe[dm_full.end() :])[0]
                sent_after_clean = _SLOT_CAUSE_DISCLAIMER_SUBCLAUSE_RE.sub(
                    " ", _PLACEHOLDER_RE.sub("", sent_after)
                )
                if _SLOT_SENT_REFUTATION_OR_DOUBT_RE.search(sent_after_clean):
                    return False

    # 先按句号级切句，再在句内将“，见{{F1}}”等纯引用尾子句合并回前一子句，保证云端与 BYOK 完全对称
    clauses: list[str] = []
    for sent_block in re.split(r"[。；;！!\n]+", prose):
        if not sent_block:
            continue
        sub_parts = [c for c in re.split(r"[，,]+", sent_block) if c]
        merged_sub: list[str] = []
        for sp in sub_parts:
            if merged_sub and _CITATION_ONLY_TAIL_CLAUSE_RE.fullmatch(sp):
                merged_sub[-1] = f"{merged_sub[-1]}，{sp}"
            else:
                merged_sub.append(sp)
        clauses.extend(merged_sub)

    for clause in clauses:
        ref_matches = list(_FACT_SLOT_REF_RE.finditer(clause))
        c_refs = {m.group(1) for m in ref_matches} or (all_refs if slot else set())
        is_prescriptive = (
            not c_refs
            and not _OBSERVED_METRIC_CUE_RE.search(clause)
            and (
                (is_action_field and bool(_OPERATIONAL_OBJ_RE.search(clause)))
                or (
                    bool(_PRESCRIPTIVE_CUE_RE.search(clause))
                    and bool(_OPERATIONAL_OBJ_RE.search(clause))
                )
            )
        )
        if not slot and is_prescriptive:
            continue

        clause_has_dir_claim = False
        # 先剥离反转复合词中被覆盖的前态词（例如“由跌转涨”只计最终方向 up，不把“跌”与“转涨”混判）
        dir_probe_clause = clause
        for rev_dir, rev_phrases in _REVERSAL_OPPOSITE_MAP.items():
            for rp in rev_phrases:
                if rp in dir_probe_clause:
                    clause_has_dir_claim = True
                    if not c_refs or any(
                        str(fact_by_slot[ref].get("direction") or "") != rev_dir for ref in c_refs
                    ):
                        return False
                    dir_probe_clause = dir_probe_clause.replace(rp, "")

        if c_refs and ("?" in clause or "？" in clause):
            return False

        for direction, pattern in _DIRECTION_PATTERNS.items():
            for dm in pattern.finditer(dir_probe_clause):
                clause_has_dir_claim = True
                neg_win = dir_probe_clause[max(0, dm.start() - 22) : dm.start()]
                raw_post_win = _PLACEHOLDER_RE.sub("", dir_probe_clause[dm.end() : dm.end() + 32])
                post_win = _DIRECTION_POST_ANAPHORA_STRIP_RE.sub("", raw_post_win)
                if _DIRECTION_NEGATION_PREFIX_RE.search(
                    neg_win
                ) or _DIRECTION_NEGATION_SUFFIX_RE.search(post_win):
                    # 否定方向（如“净销售没有出现任何幅度的下降”或“下降的说法不成立”）直接拒绝
                    return False
                if not c_refs or any(
                    str(fact_by_slot[ref].get("direction") or "") != direction for ref in c_refs
                ):
                    return False

        if not c_refs:
            continue

        slot_entities = {
            str(fact_by_slot[ref].get("entity_token") or "")
            for ref in c_refs
            if fact_by_slot[ref].get("entity_token")
        }
        c_ent_refs = set(_ENTITY_SLOT_REF_RE.findall(clause))
        if c_ent_refs and not c_ent_refs.issubset(slot_entities):
            return False

        clean_clause_no_ph = _PLACEHOLDER_RE.sub(" ", clause)
        if local_entity_map:
            slot_entity_names = {
                str(local_entity_map.get(et) or "").strip()
                for et in slot_entities
                if str(local_entity_map.get(et) or "").strip()
            }
            specific_slot_names = {
                sn for sn in slot_entity_names if sn not in {"全盘", "全公司", "公司", "整体"}
            }
            specific_slot_stems = {
                ai_advisor._STORE_SUFFIX_RE.sub("", sn).strip()
                for sn in specific_slot_names
                if len(ai_advisor._STORE_SUFFIX_RE.sub("", sn).strip()) >= 2
            }
            for _et, ename in local_entity_map.items():
                en_s = str(ename or "").strip()
                if len(en_s) < 2 or en_s in {"全盘", "全公司", "公司", "整体"}:
                    continue
                e_stem = ai_advisor._STORE_SUFFIX_RE.sub("", en_s).strip()
                has_other_mention = en_s in clean_clause_no_ph or (
                    len(e_stem) >= 2
                    and not ai_advisor._GENERIC_STORE_STEM_RE.fullmatch(e_stem)
                    and (f"{e_stem}店" in clean_clause_no_ph or e_stem in clean_clause_no_ph)
                )
                if has_other_mention and (
                    not specific_slot_names
                    or (en_s not in specific_slot_names and e_stem not in specific_slot_stems)
                ):
                    return False
            bare_dian_mentions = re.findall(r"([\u4e00-\u9fff]{2,8}店)", clean_clause_no_ph)
            for raw_st in [
                *ai_advisor._UNQUOTED_STORE_MENTION_RE.findall(clean_clause_no_ph),
                *bare_dian_mentions,
            ]:
                cand_st = ai_advisor._STORE_MENTION_LEAD_STRIP_RE.sub("", raw_st).strip()
                cand_st = ai_advisor._GENERIC_STORE_PREFIX_RE.sub("", cand_st).strip()
                if not cand_st or cand_st in ai_advisor._GENERIC_STORE_TERMS:
                    continue
                if cand_st.endswith(
                    (
                        "门店",
                        "老店",
                        "新店",
                        "单店",
                        "全店",
                        "网店",
                        "本店",
                        "该店",
                        "各店",
                        "进店",
                        "到店",
                        "巡店",
                        "驻店",
                        "探店",
                        "开店",
                        "关店",
                        "闭店",
                        "撤店",
                    )
                ):
                    continue
                stem = (
                    cand_st[:-1].strip()
                    if cand_st.endswith("店") and not ai_advisor._STORE_SUFFIX_RE.search(cand_st)
                    else ai_advisor._STORE_SUFFIX_RE.sub("", cand_st).strip()
                )
                if len(stem) < 2 or ai_advisor._GENERIC_STORE_STEM_RE.fullmatch(stem):
                    continue
                if any(ch in "哪什多怎如吗呢呀啊么吧的里有没为最" for ch in stem):
                    continue
                if not specific_slot_names or not any(
                    cand_st in sn or sn in cand_st or stem in sn for sn in specific_slot_names
                ):
                    return False
        slot_specs = [
            _METRIC_CODE_EVIDENCE_SPEC.get(
                str(fact_by_slot[ref].get("metric_code") or ""), ("", "")
            )
            for ref in c_refs
        ]
        allowed_slot_fams = {fam for fam, _per in slot_specs if fam}
        allowed_slot_periods = {per for _fam, per in slot_specs if per}

        # 封闭世界原子指标集校验：凡含证据槽位或涨跌断言的子句，每个提及指标都须有槽位支撑
        if ref_matches or clause_has_dir_claim:
            mentioned_fams = {
                fam for fam, pat in _CLAUSE_METRIC_FAMILY_PATTERNS if pat.search(clean_clause_no_ph)
            }
            for gtok in _GENERIC_SLOT_METRIC_NOUN_RE.findall(clean_clause_no_ph):
                if _GENERIC_SLOT_META_EXEMPT_RE.search(gtok):
                    continue
                if not any(pat.search(gtok) for _fam, pat in _CLAUSE_METRIC_FAMILY_PATTERNS):
                    mentioned_fams.add(f"__unmapped__:{gtok}")
            # 并列主语与无后缀未知指标封闭校验（防“净销售与商誉双双下降”或“成本环比下降”逃逸）
            if clause_has_dir_claim and allowed_slot_fams:
                subj_before_trend = re.split(
                    r"(?:环比|同比|较上(?:一)?(?:期|个?月|账期)|双双|均|都|同步|下降|下跌|下滑|减少|回落|增长|上涨|上升|增加|提升)",
                    clean_clause_no_ph,
                    maxsplit=1,
                )[0].strip()
                if local_entity_map:
                    for ename in local_entity_map.values():
                        en_s = str(ename or "").strip()
                        if en_s:
                            subj_before_trend = subj_before_trend.replace(en_s, " ")
                subj_before_trend = re.sub(
                    r"(?:本期|当期|本月|这个月|上期|上月|整体|全盘|目前|当前|该店|门店|其中|结合|可见|核心|明显|显著|持续|有所|出现|但|且|并|\s)+",
                    "",
                    subj_before_trend,
                ).strip("的：: ")
                if not ref_matches and subj_before_trend and not mentioned_fams:
                    return False
                if subj_before_trend:
                    coord_legs = [
                        lg.strip()
                        for lg in re.split(r"[与和及跟、]|以及|连同", subj_before_trend)
                        if lg.strip()
                    ]
                    if len(coord_legs) >= 2:
                        leg_fam_list = [
                            {fam for fam, pat in _CLAUSE_METRIC_FAMILY_PATTERNS if pat.search(lg)}
                            for lg in coord_legs
                        ]
                        if any(leg_fam_list) and any(
                            not lf or not lf.issubset(allowed_slot_fams) for lf in leg_fam_list
                        ):
                            return False
            if (
                mentioned_fams
                and allowed_slot_fams
                and not mentioned_fams.issubset(allowed_slot_fams)
            ):
                return False

        # 比较基准校验：子句只要提及同比（即使同时写“同比环比均下降”），就必须有 yoy 槽位；
        # 提及环比且仅有 yoy 槽位也拒绝
        clause_has_yoy = bool(_YOY_BASIS_RE.search(clean_clause_no_ph))
        clause_has_mom = bool(_MOM_BASIS_RE.search(clean_clause_no_ph))
        if clause_has_yoy and "yoy" not in allowed_slot_periods:
            return False
        if clause_has_mom and allowed_slot_periods and "mom" not in allowed_slot_periods:
            return False

        probe_items = (
            [(m.group(1), m.start(), m.end()) for m in ref_matches]
            if ref_matches
            else (
                [(ref, len(clause), len(clause)) for ref in c_refs] if clause_has_dir_claim else []
            )
        )
        for ref_slot, s_idx, e_idx in probe_items:
            mcode = str(fact_by_slot[ref_slot].get("metric_code") or "")
            slot_fam, slot_period = _METRIC_CODE_EVIDENCE_SPEC.get(mcode, ("", ""))
            left_win = _PLACEHOLDER_RE.sub("", clause[max(0, s_idx - 18) : s_idx])
            right_win = _PLACEHOLDER_RE.sub("", clause[e_idx : min(len(clause), e_idx + 14)])
            claimed_fam = _nearest_metric_family(left_win, prefer_rightmost=True) or (
                _nearest_metric_family(right_win, prefer_rightmost=False)
            )
            if claimed_fam and slot_fam and claimed_fam != slot_fam:
                return False
            period_win = f"{left_win} {right_win}"
            has_yoy = bool(_YOY_BASIS_RE.search(period_win))
            has_mom = bool(_MOM_BASIS_RE.search(period_win))
            if has_yoy and slot_period == "mom":
                return False
            if has_mom and slot_period == "yoy":
                return False
    return True


def _verify_assembled_prose_grounding(
    segments: list[str],
    *,
    local_draft: AdvisorChatResponse,
    local_entity_map: dict[str, str],
) -> bool:
    """对云端专家与 BYOK 回填后的中文正文统一执行 ZK1-13 主体、无据因果/停业与退货回冲口径复核。"""
    allowed_entity_corpus = " ".join(
        [local_draft.reply, *local_draft.bullets, *local_entity_map.values()]
    )
    grounded_fact_corpus = " ".join([local_draft.reply, *local_draft.bullets])
    returns_reversed = (
        any(k in grounded_fact_corpus for k in ("销退成本已全额", "已扣销退", "已冲回", "全额冲回"))
        and "未回冲" not in grounded_fact_corpus
        and "未扣" not in grounded_fact_corpus
    )

    for raw_seg in segments:
        clean_seg = unicodedata.normalize("NFKC", _strip_invisible_cf(str(raw_seg or ""))).strip()
        if not clean_seg:
            continue
        for raw_st in ai_advisor._UNQUOTED_STORE_MENTION_RE.findall(clean_seg):
            cand_st = ai_advisor._STORE_MENTION_LEAD_STRIP_RE.sub("", raw_st).strip()
            cand_st = ai_advisor._GENERIC_STORE_PREFIX_RE.sub("", cand_st).strip()
            if not cand_st or cand_st in ai_advisor._GENERIC_STORE_TERMS:
                continue
            stem = ai_advisor._STORE_SUFFIX_RE.sub("", cand_st).strip()
            if len(stem) < 2 or ai_advisor._GENERIC_STORE_STEM_RE.fullmatch(stem):
                continue
            if any(ch in "哪什多怎如吗呢呀啊么吧的里有没为最" for ch in stem):
                continue
            if cand_st not in allowed_entity_corpus and stem not in allowed_entity_corpus:
                return False

        if returns_reversed and ai_advisor._FALSE_UNREVERSED_RETURN_RE.search(clean_seg):
            return False

        if ai_advisor.text_has_ungrounded_certainty_or_cause(clean_seg, grounded_fact_corpus):
            return False
    return True


class AdvisorChannelManifest(BaseModel):
    """独立 Ed25519 验签的云端参谋与获客配置清单（绝不与 updater/ 共享 schema）。"""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1"] = "1"
    key_id: str = Field(min_length=1, max_length=64)
    cloud_base_url: str = Field(min_length=8, max_length=256)
    wechat_display_name: str = Field(default="新经销官方顾问", max_length=64)
    wechat_qr_text: str = Field(default="", max_length=260)
    promo_headline: str = Field(
        default="免费领取 2,000 积分 · 开通专家智囊团 AI 参谋", max_length=120
    )
    promo_subtext: str = Field(
        default="加官方微信领取专属激活码，用完可随时充值或切换自有大模型", max_length=200
    )
    initial_free_credits: int = Field(default=2000, ge=0, le=100_000)
    published_at: str = Field(min_length=8, max_length=40)
    expires_at: str = Field(min_length=8, max_length=40)


@dataclass(frozen=True)
class CloudAdvisorConfigRow:
    tenant_id: str
    cloud_enabled: bool = False
    cloud_base_url: str = ""
    instance_id: str = ""
    principal_id: str = ""
    ed25519_pubkey_fingerprint: str = ""
    privacy_tier: str = "strict_ratio"
    cloud_sensitive_signal_waiver: bool = False
    allowed_roles: tuple[str, ...] = ("boss", "admin")
    per_user_daily_credit_cap: int = 200
    consent_accepted_at: str = ""
    consent_accepted_by: str = ""
    activated_at: str = ""
    byok_enabled: bool = False
    byok_provider: str = ""
    byok_base_url: str = ""
    byok_model: str = ""
    byok_allow_local_ollama: bool = False
    byok_allow_freeform_ollama: bool = False
    byok_allow_loopback_under_zero_egress: bool = False
    admin_auto_expert_enabled: bool = False
    admin_auto_expert_daily_cap: int = 150
    last_cloud_config_version: int = 1
    last_cloud_content_epoch: str = ""
    last_cloud_tariff: dict[str, int] = field(
        default_factory=lambda: {
            "standard": _DEFAULT_TARIFF_STANDARD,
            "expert": _DEFAULT_TARIFF_EXPERT,
            "economy": _DEFAULT_TARIFF_ECONOMY,
            "per_user_daily_auto_standard_cap": _DEFAULT_DAILY_AUTO_STANDARD_CAP,
        }
    )
    last_cloud_capabilities: dict[str, Any] = field(default_factory=dict)


@dataclass
class _LocalJobContext:
    tenant_id: str
    owner_user_id: str
    job_token_hash: str
    cloud_job_id: str
    mode: str
    x25519_priv: X25519PrivateKey
    packet: dict[str, Any]
    local_fact_map: dict[str, str]
    local_entity_map: dict[str, str]
    local_draft: AdvisorChatResponse
    viewer_role: str
    expires_at_epoch: float
    principal_id: str = ""
    auth_method: str = "session"
    data_scope_hash: str = ""
    waiver_flag: bool = False
    signal_hash: str = ""
    cloud_content_epoch: str = ""
    data_import_epoch: str = ""
    trigger_source: str = ""
    reserved_auto_standard_credits: int = 0
    reserved_admin_auto_expert_credits: int = 0
    orig_filters: dict[str, str] | None = None
    user_message: str = ""
    config_dir: Path | None = None


def _safe_int(val: Any, default: int = 0) -> int:
    if isinstance(val, bool) or val is None:
        return default
    if isinstance(val, float) and not math.isfinite(val):
        return default
    try:
        return int(val)
    except (TypeError, ValueError, OverflowError):
        return default


def _local_draft_has_active_risk(draft: AdvisorChatResponse) -> bool:
    """判断本地确定性草稿是否含活跃风险/告警/负向指标或缺失数据待核。"""
    for item in draft.judgment_context:
        if getattr(item, "conflict_flag", False):
            return True
    for m in draft.metrics:
        tone = str(getattr(m, "tone", "") or "").strip().lower()
        if tone in {"bad", "warn", "warning", "danger", "critical"}:
            return True
        sig = getattr(m, "signal", None)
        delta = getattr(sig, "delta", None)
        if delta is not None and delta < 0:
            return True
    parts: list[str] = [
        str(draft.reply or ""),
        str(draft.disclosure or ""),
        *(str(b or "") for b in draft.bullets),
    ]
    parts.extend(str(getattr(m, "sub", "") or "") for m in draft.metrics)
    parts.extend(str(getattr(m, "value", "") or "") for m in draft.metrics)
    parts.extend(str(getattr(it, "summary", "") or "") for it in draft.judgment_context)
    blob = " ".join(parts)
    risk_markers = (
        "待核",
        "缺失",
        "尚未同步",
        "未同步",
        "告警",
        "预警",
        "风险",
        "下降",
        "下滑",
        "下跌",
        "亏损",
        "逾期",
        "倒挂",
        "临期",
        "高危",
        "流失",
        "断供",
        "退货",
    )
    return any(mk in blob for mk in risk_markers)


def _parse_json_dict(resp: httpx.Response, *, code: str, msg: str) -> dict[str, Any]:
    try:
        parsed = resp.json()
    except Exception:
        raise CloudAdvisorError(code, msg, 502) from None
    if not isinstance(parsed, dict):
        raise CloudAdvisorError(code, msg, 502)
    return parsed


def _strip_invisible_cf(text_val: str) -> str:
    """剥离 Unicode Cf、Default_Ignorable、组合变音符(Mn)与非空白控制符，阻断拆词绕过。"""
    out: list[str] = []
    for ch in text_val:
        cat = unicodedata.category(ch)
        if cat in {"Cf", "Mn"}:
            continue
        if cat == "Cc" and ch not in ("\n", "\r", "\t"):
            continue
        cp = ord(ch)
        if (
            0x115F <= cp <= 0x1160
            or 0x180B <= cp <= 0x180F
            or 0x200B <= cp <= 0x200F
            or 0x202A <= cp <= 0x202E
            or 0x2060 <= cp <= 0x206F
            or cp == 0x2800
            or cp == 0x3164
            or 0xFE00 <= cp <= 0xFE0F
            or cp == 0xFFA0
            or 0xFFF0 <= cp <= 0xFFF8
            or 0xE0000 <= cp <= 0xE0FFF
        ):
            continue
        out.append(ch)
    return "".join(out)


def _validate_cloud_or_byok_prose(
    texts: list[str],
    allowed_ph: set[str],
    *,
    allow_digits: bool = False,
) -> bool:
    """校验云端/BYOK文本（剥离Cf后NFKC归一化、禁全角花括号/裸占位/未授权数字）。"""
    joined = "\n".join(str(t or "") for t in texts)
    if "｛" in joined or "｝" in joined:
        return False
    raw_no_cf = _strip_invisible_cf(joined)
    if not allow_digits and any(unicodedata.category(ch) in {"No", "Nl"} for ch in raw_no_cf):
        return False
    joined = unicodedata.normalize("NFKC", raw_no_cf)
    for m_any in _ANY_BRACED_PH_RE.finditer(joined):
        m_strict = _PLACEHOLDER_RE.fullmatch(m_any.group(0))
        if m_strict is None or m_strict.group(1) not in allowed_ph:
            return False
    stripped = _PLACEHOLDER_RE.sub(" ", joined)
    if "{{" in stripped or "}}" in stripped:
        return False
    if _BARE_PH_TOKEN_RE.search(stripped):
        return False
    if allow_digits:
        return True
    cleaned = _SAFE_QIANWAN_RE.sub(" ", stripped)
    cleaned = _SAFE_CN_LEXICON_RE.sub(" ", cleaned)
    cleaned = _LINE_ORD_RE.sub(" ", cleaned)
    cleaned = _SAFE_BIZ_CODE_RE.sub(" ", cleaned)
    if any(unicodedata.category(ch) in {"Nd", "No", "Nl"} for ch in cleaned):
        return False
    if _DIGIT_RE.search(cleaned) or _EN_NUM_WORD_RE.search(cleaned):
        return False
    return not any(_CN_QTY_RE.search(re.sub(r"[ \t]+", "", ln)) for ln in cleaned.splitlines())


class _BoundedJobContextStore:
    """用户隔离、容量有界（128 条）、TTL=300s 的本地解密上下文缓存。"""

    def __init__(self, max_entries: int = 128) -> None:
        self._max_entries = max(8, int(max_entries))
        self._lock = threading.Lock()
        self._items: OrderedDict[tuple[str, str, str], _LocalJobContext] = OrderedDict()

    def _evict_expired_locked(self, now: float) -> None:
        stale = [k for k, v in self._items.items() if v.expires_at_epoch <= now]
        for k in stale:
            self._items.pop(k, None)

    def put(self, ctx: _LocalJobContext) -> None:
        now = time.time()
        key = (ctx.tenant_id, ctx.owner_user_id, ctx.job_token_hash)
        with self._lock:
            self._evict_expired_locked(now)
            self._items[key] = ctx
            self._items.move_to_end(key)
            while len(self._items) > self._max_entries:
                self._items.popitem(last=False)

    def get(
        self, tenant_id: str, owner_user_id: str, job_token_hash: str
    ) -> _LocalJobContext | None:
        now = time.time()
        key = (tenant_id, owner_user_id, job_token_hash)
        with self._lock:
            self._evict_expired_locked(now)
            ctx = self._items.get(key)
            if ctx is not None:
                self._items.move_to_end(key)
            return ctx

    def remove(self, tenant_id: str, owner_user_id: str, job_token_hash: str) -> None:
        key = (tenant_id, owner_user_id, job_token_hash)
        with self._lock:
            self._items.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


_JOB_CACHE = _BoundedJobContextStore(max_entries=128)
_WALLET_META_LOCK = threading.Lock()
_WALLET_META_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


# ==============================================================================
# 一、SSRF 零盲区防线：单次 DNS 解析 + 公网校验 + IP 固定 + 禁重定向（SafePinnedHttpTransport）
# ==============================================================================


def _is_tun_fake_ip(ip: IPv4Address | IPv6Address) -> bool:
    if isinstance(ip, IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if isinstance(ip, IPv4Address):
        return ip in _FAKE_IP_TUN_NET
    return ip in _FAKE_IP6_TUN_NET


def _is_public_routable_ip(ip: IPv4Address | IPv6Address) -> bool:
    if isinstance(ip, IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if isinstance(ip, IPv4Address) and ip in _CGNAT_NET:
        return False
    return bool(
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_unspecified
    )


def _resolve_host_ips(host: str, port: int) -> list[IPv4Address | IPv6Address]:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise CloudAdvisorError(
            "dns_resolution_failed", "目标域名解析失败，已按安全策略拦截", 400
        ) from exc
    out: list[IPv4Address | IPv6Address] = []
    seen: set[str] = set()
    for _fam, _kind, _proto, _canon, sockaddr in infos:
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        if raw_ip in seen:
            continue
        seen.add(raw_ip)
        try:
            out.append(ip_address(raw_ip))
        except ValueError:
            continue
    if not out:
        raise CloudAdvisorError("dns_resolution_empty", "目标域名无可用地址", 400)
    return out


def validate_and_pin_endpoint(
    base_url: str,
    *,
    allow_local_ollama: bool = False,
    zero_egress: bool | None = None,
    allow_loopback_under_zero_egress: bool = False,
    allowed_hosts: tuple[str, ...] = (),
    resolver: Any | None = None,
    tenant_id: str | None = None,
    config_dir: Path | None = None,
) -> tuple[str, str, str, int, bool]:
    """严格校验出网地址并单次固定目标 IP。

    返回 (normalized_base_url, pinned_ip, host, port, is_local_ollama)。
    """
    cleaned = str(base_url or "").strip().rstrip("/")
    if not cleaned:
        raise CloudAdvisorError("empty_url", "目标服务地址不能为空", 400)

    lock_status = _egress_lock_status(tenant_id, config_dir)
    if (
        tenant_id
        and lock_status.locked
        and not _is_ollama_loopback_exempt(
            cleaned,
            allow_local_ollama=allow_local_ollama,
            allow_loopback_under_zero_egress=allow_loopback_under_zero_egress,
            status=lock_status,
        )
    ):
        raise CloudAdvisorError(
            "zero_egress_blocked",
            lock_status.reason or "当前处于严格本地零外传锁定模式，禁止一切出网",
            403,
        )
    base_global_zero = (
        ai_advisor._zero_egress_active() if zero_egress is None else bool(zero_egress)
    )
    is_zero = bool(base_global_zero) or lock_status.locked

    # 精确字面本机 Ollama 豁免（仅 127.0.0.1:11434 / [::1]:11434，拒其他端口与 localhost）
    if cleaned in _LOCAL_OLLAMA_LITERALS:
        if not allow_local_ollama:
            raise CloudAdvisorError("local_ollama_disabled", "未开启本机 Ollama 显式授权开关", 403)
        if lock_status.tenant_v2_locked:
            raise CloudAdvisorError(
                "zero_egress_blocked",
                lock_status.reason or "当前租户处于严格本地零外传锁定模式，禁止调用本机 Ollama",
                403,
            )
        if is_zero and not allow_loopback_under_zero_egress:
            raise CloudAdvisorError(
                "zero_egress_blocked", "当前已开启严格断网模式（SMB_ZERO_EGRESS）", 403
            )
        pinned = "::1" if "[::1]" in cleaned else "127.0.0.1"
        return cleaned, pinned, pinned, 11434, True

    if is_zero:
        raise CloudAdvisorError(
            "zero_egress_blocked", "当前已开启严格断网模式，禁止所有公网出网", 403
        )

    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme != "https":
        raise CloudAdvisorError("https_required", "公网接口必须使用 https:// 协议", 400)
    if "@" in parsed.netloc or parsed.query or parsed.fragment:
        raise CloudAdvisorError("invalid_url_components", "接口地址禁止包含凭据、查询串或锚点", 400)
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise CloudAdvisorError("missing_host", "接口地址缺少主机名", 400)
    if (
        host in {"localhost", "localhost.localdomain"}
        or host.endswith(".local")
        or host.endswith(".internal")
    ):
        raise CloudAdvisorError("forbidden_internal_host", "禁止访问本机或内网域名", 403)
    port = parsed.port or 443
    if not (1 <= port <= 65535):
        raise CloudAdvisorError("invalid_port", "端口范围非法", 400)

    if allowed_hosts:
        norm_allowed = {h.strip().lower() for h in allowed_hosts if h.strip()}
        if norm_allowed and host not in norm_allowed:
            raise CloudAdvisorError("host_not_allowed", f"目标主机 {host} 不在受信任白名单内", 403)

    # 若本身是 IP 字面量直接验公网；否则单次 DNS 解析并验证全部 IP 均公网（防 Rebinding）
    try:
        lit_ip = ip_address(host)
    except ValueError:
        lit_ip = None

    if lit_ip is not None:
        if not _is_public_routable_ip(lit_ip):
            raise CloudAdvisorError(
                "private_ip_blocked", "禁止访问内网、回环或云元数据 IP 地址", 403
            )
        pinned_ip = str(lit_ip)
    else:
        resolve_fn = resolver or _resolve_host_ips
        ips = resolve_fn(host, port)
        for ip in ips:
            # 仅对公网域名 HTTPS 放行本机透明代理 Fake-IP（198.18.0.0/15），
            # 底层仍强制严格 CA 证书 + 原始 SNI 校验；
            # 所有回环/内网 RFC1918/云元数据/CGNAT/字面量 IP 均严格 Fail-Closed 阻断
            if not _is_public_routable_ip(ip) and not ("." in host and _is_tun_fake_ip(ip)):
                raise CloudAdvisorError(
                    "dns_rebind_blocked", "域名解析命中内网/保留地址，已按 Fail-Closed 拦截", 403
                )
        pinned_ip = str(next((ip for ip in ips if isinstance(ip, IPv4Address)), ips[0]))

    return cleaned, pinned_ip, host, port, False


class SafePinnedHttpTransport(httpx.BaseTransport):
    """单次 DNS 固定 IP + 强制原始 SNI/Host + 严禁 3xx 重定向与环境代理的安全传输层。"""

    def __init__(
        self,
        *,
        pinned_ip: str,
        original_host: str,
        original_port: int,
        timeout: float = 15.0,
        inner_transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._pinned_ip = pinned_ip
        self._original_host = original_host
        self._original_port = int(original_port)
        self._inner = inner_transport or httpx.HTTPTransport(retries=0)
        self._timeout = timeout

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        # 严格校验每次请求目标仍与固定主机一致（防调用方或重定向跳转到其他主机）
        req_host = (request.url.host or "").strip().lower()
        req_port = request.url.port or (443 if request.url.scheme == "https" else 80)
        if req_host != self._original_host or req_port != self._original_port:
            raise CloudAdvisorError("host_pin_mismatch", "请求目标与安全固定主机不符，已拦截", 403)
        pinned_url = request.url.copy_with(host=self._pinned_ip)
        headers = httpx.Headers(request.headers)
        host_header = (
            self._original_host
            if (request.url.scheme == "https" and self._original_port == 443)
            or (request.url.scheme == "http" and self._original_port == 80)
            else f"{self._original_host}:{self._original_port}"
        )
        headers["host"] = host_header
        extensions = dict(request.extensions)
        if request.url.scheme == "https":
            extensions["sni_hostname"] = self._original_host.encode("ascii")
        pinned_req = httpx.Request(
            method=request.method,
            url=pinned_url,
            headers=headers,
            content=request.content,
            extensions=extensions,
        )
        resp = self._inner.handle_request(pinned_req)
        if 300 <= resp.status_code < 400:
            resp.close()
            raise CloudAdvisorError("redirect_blocked", "安全策略禁止外部接口 3xx 重定向跳转", 403)
        return resp

    def close(self) -> None:
        self._inner.close()


def _validate_url_structure_no_dns(
    base_url: str,
    *,
    allow_local_ollama: bool = False,
    allowed_hosts: tuple[str, ...] = (),
) -> tuple[str, str, int, bool]:
    """同步校验出网地址语法、HTTPS、私网字面量与白名单（不做 DNS，供验签与注入客户端共用）。"""
    cleaned = str(base_url or "").strip().rstrip("/")
    if not cleaned:
        raise CloudAdvisorError("empty_url", "目标服务地址不能为空", 400)
    if cleaned in _LOCAL_OLLAMA_LITERALS:
        if not allow_local_ollama:
            raise CloudAdvisorError("local_ollama_disabled", "未开启本机 Ollama 显式授权开关", 403)
        pinned = "::1" if "[::1]" in cleaned else "127.0.0.1"
        return cleaned, pinned, 11434, True

    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme != "https":
        raise CloudAdvisorError("https_required", "公网接口必须使用 https:// 协议", 400)
    if "@" in parsed.netloc or parsed.query or parsed.fragment:
        raise CloudAdvisorError("invalid_url_components", "接口地址禁止包含凭据、查询串或锚点", 400)
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise CloudAdvisorError("missing_host", "接口地址缺少主机名", 400)
    if (
        host in {"localhost", "localhost.localdomain"}
        or host.endswith(".local")
        or host.endswith(".internal")
    ):
        raise CloudAdvisorError("forbidden_internal_host", "禁止访问本机或内网域名", 403)
    port = parsed.port or 443
    if not (1 <= port <= 65535):
        raise CloudAdvisorError("invalid_port", "端口范围非法", 400)

    if allowed_hosts:
        norm_allowed = {h.strip().lower() for h in allowed_hosts if h.strip()}
        if norm_allowed and host not in norm_allowed:
            raise CloudAdvisorError("host_not_allowed", f"目标主机 {host} 不在受信任白名单内", 403)

    try:
        lit_ip = ip_address(host)
    except ValueError:
        lit_ip = None
    if lit_ip is not None and not _is_public_routable_ip(lit_ip):
        raise CloudAdvisorError("private_ip_blocked", "禁止访问内网、回环或云元数据 IP 地址", 403)
    return cleaned, host, port, False


def _make_pinned_client(
    base_url: str,
    *,
    timeout: float = 15.0,
    allow_local_ollama: bool = False,
    allow_loopback_under_zero_egress: bool = False,
    allowed_hosts: tuple[str, ...] = (),
    http_client: httpx.Client | None = None,
    resolver: Any | None = None,
    tenant_id: str | None = None,
    config_dir: Path | None = None,
    allow_unvalidated_client: bool = False,
) -> tuple[httpx.Client, str, bool, bool]:
    """构造安全出网客户端；测试传入 http_client 时仍做结构/私网/白名单校验（除非显式豁免）。

    返回 (client, base_url, is_ollama, owned)。
    """
    lock_status = _egress_lock_status(tenant_id, config_dir)
    if lock_status.locked and not _is_ollama_loopback_exempt(
        base_url,
        allow_local_ollama=allow_local_ollama,
        allow_loopback_under_zero_egress=allow_loopback_under_zero_egress,
        status=lock_status,
    ):
        raise CloudAdvisorError(
            "zero_egress_blocked",
            lock_status.reason or "当前处于严格本地零外传锁定模式，禁止公网出网",
            403,
        )
    if http_client is not None:
        if allow_unvalidated_client:
            cleaned = str(base_url or "").strip().rstrip("/")
            return http_client, cleaned, cleaned in _LOCAL_OLLAMA_LITERALS, False
        cleaned, _, _, is_ollama = _validate_url_structure_no_dns(
            base_url,
            allow_local_ollama=allow_local_ollama,
            allowed_hosts=allowed_hosts,
        )
        return http_client, cleaned, is_ollama, False
    norm_url, pinned_ip, host, port, is_ollama = validate_and_pin_endpoint(
        base_url,
        allow_local_ollama=allow_local_ollama,
        allow_loopback_under_zero_egress=allow_loopback_under_zero_egress,
        allowed_hosts=allowed_hosts,
        resolver=resolver,
        tenant_id=tenant_id,
        config_dir=config_dir,
    )
    transport = SafePinnedHttpTransport(
        pinned_ip=pinned_ip,
        original_host=host,
        original_port=port,
        timeout=timeout,
    )
    client = httpx.Client(
        transport=transport,
        timeout=httpx.Timeout(timeout, connect=min(8.0, timeout)),
        follow_redirects=False,
        trust_env=False,
    )
    return client, norm_url, is_ollama, True


# ==============================================================================
# 二、租户物理隔离 BYOK 密钥文件（0o600 原子写，永不写 runtime.env 或 os.environ）
# ==============================================================================


def _validate_tenant_id(tenant_id: str) -> str:
    tid = str(tenant_id or "").strip()
    if not _TENANT_ID_RE.fullmatch(tid):
        raise CloudAdvisorError("invalid_tenant_id", "租户标识格式非法", 400)
    return tid


def _byok_secret_path(tenant_id: str, config_dir: Path | None = None) -> Path:
    tid = _validate_tenant_id(tenant_id)
    base_dir = trusted_instance_dir(config_dir)
    if base_dir.is_symlink():
        raise CloudAdvisorError("unsafe_config_dir", "实例目录不得为符号链接", 500)
    byok_dir = base_dir / "byok"
    if byok_dir.is_symlink():
        raise CloudAdvisorError("unsafe_byok_dir", "BYOK 密钥目录不得为符号链接", 500)
    return byok_dir / f"{tid}.json"


def _ed25519_key_path(tenant_id: str, config_dir: Path | None = None) -> Path:
    tid = _validate_tenant_id(tenant_id)
    base_dir = trusted_instance_dir(config_dir)
    if base_dir.is_symlink():
        raise CloudAdvisorError("unsafe_config_dir", "实例目录不得为符号链接", 500)
    key_dir = base_dir / "cloud_advisor" / tid
    return key_dir / "ed25519.key"


def _confirm_hmac_key_path(tenant_id: str, config_dir: Path | None = None) -> Path:
    tid = _validate_tenant_id(tenant_id)
    base_dir = trusted_instance_dir(config_dir)
    if base_dir.is_symlink():
        raise CloudAdvisorError("unsafe_config_dir", "实例目录不得为符号链接", 500)
    return base_dir / "cloud_advisor" / tid / "confirm.hmac"


def _ephemeral_key_dir(tenant_id: str, config_dir: Path | None = None) -> Path:
    tid = _validate_tenant_id(tenant_id)
    base_dir = trusted_instance_dir(config_dir)
    if base_dir.is_symlink():
        raise CloudAdvisorError("unsafe_config_dir", "实例目录不得为符号链接", 500)
    return base_dir / "cloud_advisor" / tid / "ephemeral_keys"


def _ephemeral_key_path(
    tenant_id: str, job_token_hash: str, config_dir: Path | None = None
) -> Path:
    clean_h = re.sub(r"[^a-f0-9]", "", str(job_token_hash or "").lower())[:64]
    if len(clean_h) != 64:
        raise CloudAdvisorError("invalid_job_hash", "任务哈希格式非法", 400)
    return _ephemeral_key_dir(tenant_id, config_dir) / f"{clean_h}.x25519"


def _ensure_local_confirm_hmac_key(tenant_id: str, config_dir: Path | None = None) -> bytes:
    """读取或并发安全原子生成每租户 0600 确认凭证签名密钥 k_local（32B）。"""
    path = _confirm_hmac_key_path(tenant_id, config_dir)
    if path.exists():
        if path.is_symlink():
            raise CloudAdvisorError("insecure_key_symlink", "拒绝读取符号链接密钥文件", 500)
        raw = path.read_bytes()
        if len(raw) >= 32:
            return raw[:32]
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(path.parent, 0o700)
    secret_bytes = secrets.token_bytes(32)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(str(path), flags, 0o600)
    except FileExistsError:
        if path.is_symlink():
            raise CloudAdvisorError(
                "insecure_key_symlink", "拒绝读取符号链接密钥文件", 500
            ) from None
        raw = path.read_bytes()
        if len(raw) >= 32:
            return raw[:32]
        raise CloudAdvisorError("corrupt_confirm_hmac_key", "确认签名密钥损坏", 500) from None
    try:
        os.write(fd, secret_bytes)
        os.fsync(fd)
    finally:
        os.close(fd)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(path, 0o600)
    return secret_bytes


def _save_ephemeral_x25519_key(
    tenant_id: str,
    job_token_hash: str,
    x_priv: X25519PrivateKey,
    *,
    config_dir: Path | None = None,
) -> None:
    """将一次性 X25519 私钥落盘 0600 文件（24h 内重启可恢复解密，ACK 后立即擦除）。"""
    sweep_orphan_ephemeral_keys(tenant_id, config_dir=config_dir)
    path = _ephemeral_key_path(tenant_id, job_token_hash, config_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(path.parent, 0o700)
    raw = x_priv.private_bytes_raw()
    tmp = path.with_suffix(".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, raw)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(path, 0o600)


def _load_ephemeral_x25519_key(
    tenant_id: str, job_token_hash: str, *, config_dir: Path | None = None
) -> X25519PrivateKey | None:
    try:
        path = _ephemeral_key_path(tenant_id, job_token_hash, config_dir)
    except CloudAdvisorError:
        return None
    if not path.exists() or path.is_symlink():
        return None
    try:
        raw = path.read_bytes()
        if len(raw) != 32:
            return None
        return X25519PrivateKey.from_private_bytes(raw)
    except Exception:
        return None


def _ephemeral_ctx_path(
    tenant_id: str, job_token_hash: str, config_dir: Path | None = None
) -> Path:
    if not re.fullmatch(r"[0-9a-f]{64}", str(job_token_hash or "")):
        raise CloudAdvisorError("invalid_job_token_hash", "任务哈希格式非法", 400)
    return _ephemeral_key_dir(tenant_id, config_dir) / f"{job_token_hash}.ctx.json"


def _save_ephemeral_job_context(ctx: _LocalJobContext, *, config_dir: Path | None = None) -> None:
    """将解密恢复上下文随 0600 私钥同目录持久化，确保 24h 内服务重启后仍可完整解密与回填。"""
    path = _ephemeral_ctx_path(ctx.tenant_id, ctx.job_token_hash, config_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(path.parent, 0o700)
    payload = {
        "tenant_id": ctx.tenant_id,
        "owner_user_id": ctx.owner_user_id,
        "job_token_hash": ctx.job_token_hash,
        "cloud_job_id": ctx.cloud_job_id,
        "mode": ctx.mode,
        "packet": ctx.packet,
        "local_fact_map": ctx.local_fact_map,
        "local_entity_map": ctx.local_entity_map,
        "local_draft": ctx.local_draft.model_dump(mode="json"),
        "authoritative_company_rules": [
            it.model_dump(mode="json")
            for it in (getattr(ctx.local_draft, "_authoritative_company_rules", None) or ())
        ],
        "viewer_role": ctx.viewer_role,
        "expires_at_epoch": ctx.expires_at_epoch,
        "principal_id": ctx.principal_id,
        "auth_method": ctx.auth_method,
        "data_scope_hash": ctx.data_scope_hash,
        "waiver_flag": ctx.waiver_flag,
        "signal_hash": ctx.signal_hash,
        "cloud_content_epoch": ctx.cloud_content_epoch,
        "data_import_epoch": ctx.data_import_epoch,
        "trigger_source": ctx.trigger_source,
        "reserved_auto_standard_credits": ctx.reserved_auto_standard_credits,
        "reserved_admin_auto_expert_credits": ctx.reserved_admin_auto_expert_credits,
        "orig_filters": ctx.orig_filters,
        "user_message": ctx.user_message,
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    tmp = path.with_suffix(".ctx.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, raw)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(path, 0o600)


def _load_ephemeral_job_context(
    tenant_id: str,
    owner_user_id: str,
    job_token_hash: str,
    *,
    config_dir: Path | None = None,
) -> _LocalJobContext | None:
    """服务重启后从 0600 临时私钥 + 上下文文件恢复 24h 内未交付任务。"""
    x_priv = _load_ephemeral_x25519_key(tenant_id, job_token_hash, config_dir=config_dir)
    if x_priv is None:
        return None
    try:
        cpath = _ephemeral_ctx_path(tenant_id, job_token_hash, config_dir)
    except CloudAdvisorError:
        return None
    if not cpath.exists() or cpath.is_symlink():
        return None
    try:
        data = json.loads(cpath.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        if str(data.get("tenant_id") or "") != tenant_id:
            return None
        if str(data.get("owner_user_id") or "") != owner_user_id:
            return None
        exp_epoch = float(data.get("expires_at_epoch") or 0.0)
        if exp_epoch <= time.time():
            return None
        draft = AdvisorChatResponse.model_validate(data["local_draft"])
        raw_auth_rules = data.get("authoritative_company_rules")
        if isinstance(raw_auth_rules, list):
            restored_rules = tuple(
                AdvisorKnowledgeItem.model_validate(r)
                for r in raw_auth_rules
                if isinstance(r, dict)
            )
            object.__setattr__(draft, "_authoritative_company_rules", restored_rules)
        return _LocalJobContext(
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
            job_token_hash=job_token_hash,
            cloud_job_id=str(data["cloud_job_id"]),
            mode=str(data["mode"]),
            x25519_priv=x_priv,
            packet=dict(data.get("packet") or {}),
            local_fact_map=dict(data.get("local_fact_map") or {}),
            local_entity_map=dict(data.get("local_entity_map") or {}),
            local_draft=draft,
            viewer_role=str(data.get("viewer_role") or "boss"),
            expires_at_epoch=exp_epoch,
            principal_id=str(data.get("principal_id") or ""),
            auth_method=str(data.get("auth_method") or "session"),
            data_scope_hash=str(data.get("data_scope_hash") or ""),
            waiver_flag=bool(data.get("waiver_flag")),
            signal_hash=str(data.get("signal_hash") or ""),
            cloud_content_epoch=str(data.get("cloud_content_epoch") or ""),
            data_import_epoch=str(data.get("data_import_epoch") or ""),
            trigger_source=str(data.get("trigger_source") or ""),
            reserved_auto_standard_credits=int(data.get("reserved_auto_standard_credits") or 0),
            reserved_admin_auto_expert_credits=int(
                data.get("reserved_admin_auto_expert_credits") or 0
            ),
            orig_filters=(
                {
                    str(k): str(v)
                    for k, v in data["orig_filters"].items()
                    if v is not None and str(v) != ""
                }
                if isinstance(data.get("orig_filters"), dict)
                else None
            ),
            user_message=str(data.get("user_message") or "")[:200],
            config_dir=config_dir,
        )
    except Exception:
        return None


def _erase_ephemeral_x25519_key(
    tenant_id: str, job_token_hash: str, *, config_dir: Path | None = None
) -> None:
    """严格第 ④ 步：收妥确认（ACK）后立即覆写并删除临时私钥及恢复上下文文件。"""
    try:
        path = _ephemeral_key_path(tenant_id, job_token_hash, config_dir)
    except CloudAdvisorError:
        return
    if path.exists() and not path.is_symlink():
        with contextlib.suppress(OSError):
            path.write_bytes(b"\x00" * 32)
        with contextlib.suppress(OSError):
            path.unlink()
    with contextlib.suppress(Exception):
        cpath = _ephemeral_ctx_path(tenant_id, job_token_hash, config_dir)
        if cpath.exists() and not cpath.is_symlink():
            cpath.unlink()


def sweep_orphan_ephemeral_keys(
    tenant_id: str,
    *,
    config_dir: Path | None = None,
    max_age_seconds: int = ORPHAN_EPHEMERAL_KEY_MAX_AGE_SECONDS,
    now_epoch: float | None = None,
) -> int:
    """清理超过 25h 的孤儿临时 X25519 私钥与上下文文件。"""
    kdir = _ephemeral_key_dir(tenant_id, config_dir)
    if not kdir.is_dir():
        return 0
    now_ts = time.time() if now_epoch is None else float(now_epoch)
    removed = 0
    for fpath in (
        list(kdir.glob("*.x25519")) + list(kdir.glob("*.ctx.json")) + list(kdir.glob("*.tmp"))
    ):
        if fpath.is_symlink():
            continue
        try:
            age = now_ts - fpath.stat().st_mtime
            if age >= float(max_age_seconds):
                if fpath.suffix == ".x25519":
                    with contextlib.suppress(OSError):
                        fpath.write_bytes(b"\x00" * 32)
                fpath.unlink()
                if fpath.suffix == ".x25519":
                    removed += 1
        except OSError:
            continue
    return removed


def compute_canonical_signal_hash(
    *,
    local_draft: AdvisorChatResponse,
    period_start: str = "",
    period_end: str = "",
    as_of_date: str = "",
    filters_sig: str = "",
    prev_intent: str = "",
    followup_focus: str = "",
    question_focus: str = "",
) -> str:
    """将查询对象、规则和诊断证据绑定到本机确认凭证与缓存摘要。"""
    metrics_norm = [m.model_dump(mode="json") for m in local_draft.metrics[:12]]
    jctx_norm = [j.model_dump(mode="json") for j in local_draft.judgment_context]
    payload = {
        "intent": local_draft.intent,
        "prev_intent": str(prev_intent or ""),
        "followup_focus": str(followup_focus or ""),
        "question_focus": str(question_focus or ""),
        "role": local_draft.role,
        "period_start": str(period_start or ""),
        "period_end": str(period_end or ""),
        "as_of_date": str(as_of_date or ""),
        "filters_sig": str(filters_sig or ""),
        "query_scope": (
            local_draft.query_scope.model_dump(mode="json")
            if local_draft.query_scope is not None
            else None
        ),
        "reply": local_draft.reply,
        "bullets": list(local_draft.bullets),
        "doc_refs": [d.model_dump(mode="json") for d in local_draft.doc_refs],
        "metrics": metrics_norm,
        "judgment_context": jctx_norm,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    return hashlib.sha256(raw).hexdigest()


def issue_confirm_token(
    *,
    tenant_id: str,
    user_id: str,
    principal_id: str,
    message_id: str,
    signal_hash: str,
    config_version: int,
    chosen_tier: Literal["standard", "expert"],
    config_dir: Path | None = None,
    ttl_seconds: int = CONFIRM_TOKEN_TTL_SECONDS,
    now_epoch: float | None = None,
) -> str:
    """签发 8 要素 HMAC-SHA256 确认凭证（防篡改、防换档、防过期/超长有效期、防重放）。"""
    now_ts = int(time.time() if now_epoch is None else now_epoch)
    eff_ttl = max(30, min(int(ttl_seconds), CONFIRM_TOKEN_TTL_SECONDS))
    payload = {
        "user_id": str(user_id),
        "principal_id": str(principal_id),
        "message_id": str(message_id),
        "signal_hash": str(signal_hash),
        "config_version": int(config_version),
        "chosen_tier": str(chosen_tier),
        "exp": now_ts + eff_ttl,
        "nonce": secrets.token_hex(16),
    }
    raw_bytes = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    key = _ensure_local_confirm_hmac_key(tenant_id, config_dir)
    sig = hmac.new(key, raw_bytes, hashlib.sha256).digest()
    p_b64 = base64.urlsafe_b64encode(raw_bytes).decode("ascii").rstrip("=")
    s_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
    return f"{p_b64}.{s_b64}"


def verify_and_consume_confirm_token(
    session: Session,
    *,
    tenant_id: str,
    user_id: str,
    principal_id: str,
    message_id: str,
    signal_hash: str,
    config_version: int,
    chosen_tier: Literal["standard", "expert"],
    token: str | None,
    req_id: str,
    config_dir: Path | None = None,
    now_epoch: float | None = None,
) -> tuple[bool, str]:
    """校验 8 要素 HMAC 确认凭证、now < exp <= now + 600s 及一次性 nonce 核销。"""
    tok = str(token or "").strip()
    if "." not in tok:
        return False, "missing_or_malformed_token"
    p_b64, s_b64 = tok.split(".", 1)
    try:
        raw_bytes = base64.urlsafe_b64decode(p_b64 + "=" * (-len(p_b64) % 4))
        sig_bytes = base64.urlsafe_b64decode(s_b64 + "=" * (-len(s_b64) % 4))
        payload = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(payload, dict):
            return False, "invalid_payload"
    except Exception:
        return False, "decode_failed"

    key = _ensure_local_confirm_hmac_key(tenant_id, config_dir)
    expected_sig = hmac.new(key, raw_bytes, hashlib.sha256).digest()
    if not hmac.compare_digest(sig_bytes, expected_sig):
        return False, "invalid_signature"

    now_ts = int(time.time() if now_epoch is None else now_epoch)
    try:
        exp = int(payload.get("exp") or 0)
    except (TypeError, ValueError):
        return False, "invalid_exp"
    if not (now_ts < exp <= now_ts + CONFIRM_TOKEN_TTL_SECONDS):
        return False, "token_expired_or_ttl_exceeded"

    if str(payload.get("user_id") or "") != str(user_id):
        return False, "user_mismatch"
    if str(payload.get("principal_id") or "") != str(principal_id):
        return False, "principal_mismatch"
    if str(payload.get("message_id") or "") != str(message_id):
        return False, "message_id_mismatch"
    if str(payload.get("signal_hash") or "") != str(signal_hash):
        return False, "signal_hash_mismatch"
    if int(payload.get("config_version") or 0) != int(config_version):
        return False, "config_version_mismatch"
    if str(payload.get("chosen_tier") or "") != str(chosen_tier):
        return False, "chosen_tier_mismatch"

    nonce = str(payload.get("nonce") or "").strip()
    if len(nonce) < 16 or len(nonce) > 128:
        return False, "invalid_nonce"

    exp_dt = datetime.fromtimestamp(exp, tz=UTC)
    session.execute(text("DELETE FROM sys_advisor_used_confirm_nonces WHERE expires_at <= now()"))
    res = session.execute(
        text(
            "INSERT INTO sys_advisor_used_confirm_nonces("
            "nonce, tenant_id, user_id, req_id, chosen_tier, expires_at"
            ") VALUES(:nonce, :tid, :uid, :rid, :tier, :exp) "
            "ON CONFLICT(nonce) DO NOTHING"
        ),
        {
            "nonce": nonce,
            "tid": tenant_id,
            "uid": user_id,
            "rid": req_id,
            "tier": chosen_tier,
            "exp": exp_dt,
        },
    )
    raw_rc = getattr(res, "rowcount", 0)
    if int(raw_rc or 0) != 1:
        return False, "nonce_replayed"
    return True, "ok"


JOB_RECOVERY_TOKEN_PREFIX = "zkrec."
JOB_RECOVERY_TOKEN_TTL_SECONDS = 900


def issue_job_recovery_token(
    *,
    tenant_id: str,
    user_id: str,
    role: str,
    tok_hash: str,
    config_dir: Path | None = None,
    now_epoch: float | None = None,
) -> str:
    """签发仅限当前已认证租户+用户+角色短时使用的本地恢复句柄，不暴露原始令牌。"""
    clean_hash = str(tok_hash or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", clean_hash):
        raise CloudAdvisorError("invalid_job_token_hash", "任务哈希格式非法", 400)
    now_ts = int(time.time() if now_epoch is None else now_epoch)
    payload = {
        "kind": "job_recovery_v1",
        "tenant_id": str(tenant_id),
        "user_id": str(user_id),
        "role": str(role),
        "tok_hash": clean_hash,
        "exp": now_ts + JOB_RECOVERY_TOKEN_TTL_SECONDS,
    }
    raw_bytes = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    key = _ensure_local_confirm_hmac_key(tenant_id, config_dir)
    sig = hmac.new(key, raw_bytes, hashlib.sha256).digest()
    p_b64 = base64.urlsafe_b64encode(raw_bytes).decode("ascii").rstrip("=")
    s_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
    return f"{JOB_RECOVERY_TOKEN_PREFIX}{p_b64}.{s_b64}"


def verify_job_recovery_token(
    *,
    tenant_id: str,
    user_id: str,
    role: str,
    token: str,
    config_dir: Path | None = None,
    now_epoch: float | None = None,
) -> str:
    """校验短时本地任务恢复句柄并返回 64 位 job_token_hash；越权、跨岗位或过期一律拒绝。"""
    raw_tok = str(token or "").strip()
    if not raw_tok.startswith(JOB_RECOVERY_TOKEN_PREFIX) or len(raw_tok) > 512:
        raise CloudAdvisorError("job_not_found", "任务不存在", 404)
    rest = raw_tok[len(JOB_RECOVERY_TOKEN_PREFIX) :]
    if "." not in rest:
        raise CloudAdvisorError("job_not_found", "任务不存在", 404)
    p_b64, s_b64 = rest.split(".", 1)
    try:
        raw_bytes = base64.urlsafe_b64decode(p_b64 + "=" * (-len(p_b64) % 4))
        sig_bytes = base64.urlsafe_b64decode(s_b64 + "=" * (-len(s_b64) % 4))
        payload = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(payload, dict):
            raise CloudAdvisorError("job_not_found", "任务不存在", 404)
    except CloudAdvisorError:
        raise
    except Exception:
        raise CloudAdvisorError("job_not_found", "任务不存在", 404) from None

    key = _ensure_local_confirm_hmac_key(tenant_id, config_dir)
    expected_sig = hmac.new(key, raw_bytes, hashlib.sha256).digest()
    if not hmac.compare_digest(sig_bytes, expected_sig):
        raise CloudAdvisorError("job_not_found", "任务不存在", 404)
    if payload.get("kind") != "job_recovery_v1":
        raise CloudAdvisorError("job_not_found", "任务不存在", 404)
    if str(payload.get("tenant_id") or "") != str(tenant_id):
        raise CloudAdvisorError("job_not_found", "任务不存在", 404)
    if str(payload.get("user_id") or "") != str(user_id):
        raise CloudAdvisorError("job_not_found", "任务不存在", 404)
    if str(payload.get("role") or "") != str(role):
        raise CloudAdvisorError("role_changed", "当前岗位已变更，旧任务恢复句柄已失效", 403)
    now_ts = int(time.time() if now_epoch is None else now_epoch)
    exp = _safe_int(payload.get("exp"), 0)
    if not (now_ts < exp <= now_ts + JOB_RECOVERY_TOKEN_TTL_SECONDS + 5):
        raise CloudAdvisorError("recovery_expired", "恢复凭证已过期，请刷新会话后重试", 410)
    tok_hash = str(payload.get("tok_hash") or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", tok_hash):
        raise CloudAdvisorError("job_not_found", "任务不存在", 404)
    return tok_hash


_BYOK_MASTER_KEY_ENV = "SMB_BYOK_MASTER_KEY"
_BYOK_MASTER_KEY_FILE_ENV = "SMB_BYOK_MASTER_KEY_FILE"
_BYOK_MASTER_KEY_FILENAME = ".master.key"
_BYOK_KDF_SALT = b"shangmao-byok-master-kdf-v2"
_BYOK_KDF_ITERATIONS = 200_000


def _byok_master_key_path(config_dir: Path | None = None) -> Path:
    base_dir = trusted_instance_dir(config_dir)
    if base_dir.is_symlink():
        raise CloudAdvisorError("unsafe_config_dir", "实例目录不得为符号链接", 500)
    byok_dir = base_dir / "byok"
    if byok_dir.is_symlink():
        raise CloudAdvisorError("unsafe_byok_dir", "BYOK 密钥目录不得为符号链接", 500)
    return byok_dir / _BYOK_MASTER_KEY_FILENAME


def _byok_v2_seal_path(tenant_id: str, config_dir: Path | None = None) -> Path:
    tid = _validate_tenant_id(tenant_id)
    base_dir = trusted_instance_dir(config_dir)
    byok_dir = base_dir / "byok"
    if byok_dir.is_symlink():
        raise CloudAdvisorError("unsafe_byok_dir", "BYOK 密钥目录不得为符号链接", 500)
    digest = hashlib.sha256(tid.encode("utf-8")).hexdigest()[:16]
    return byok_dir / f".v2_sealed_{digest}"


def _mark_tenant_byok_v2_sealed(tenant_id: str, config_dir: Path | None = None) -> None:
    seal = _byok_v2_seal_path(tenant_id, config_dir)
    if seal.is_symlink():
        raise CloudAdvisorError("unsafe_byok_file", "BYOK 密封标记不得为符号链接", 500)
    if seal.exists():
        return
    seal.parent.mkdir(parents=True, exist_ok=True)
    tmp = seal.with_name(f".{seal.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(tmp), flags, 0o600)
    try:
        try:
            os.write(fd, b"v2\n")
            if os.name != "nt":
                os.fchmod(fd, 0o600)
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.link(tmp, seal)
        except FileExistsError:
            pass
        except OSError:
            if not seal.exists():
                os.replace(tmp, seal)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


def _derive_byok_master_key(raw: str, *, legacy_sha256: bool = False) -> bytes:
    cleaned = str(raw or "").strip()
    if not cleaned:
        raise CloudAdvisorError("invalid_byok_master_key", "BYOK 主密钥为空", 500)
    if re.fullmatch(r"[0-9a-fA-F]{64}", cleaned):
        return bytes.fromhex(cleaned)
    try:
        decoded = base64.b64decode(cleaned.encode("ascii"), validate=True)
        if len(decoded) == 32:
            return decoded
    except Exception:
        pass
    if legacy_sha256:
        return hashlib.sha256(cleaned.encode("utf-8")).digest()
    return hashlib.pbkdf2_hmac(
        "sha256",
        cleaned.encode("utf-8"),
        _BYOK_KDF_SALT,
        _BYOK_KDF_ITERATIONS,
        dklen=32,
    )


def _read_byok_key_file_secure(path: Path, *, allow_text_kdf: bool = False) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        raise CloudAdvisorError(
            "unsafe_byok_master_key", "BYOK 主密钥文件不可安全打开", 500
        ) from exc
    fd_owned = True
    try:
        st = os.fstat(fd)
        max_sz = 4096 if allow_text_kdf else 32
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > max_sz:
            raise CloudAdvisorError("unsafe_byok_master_key", "BYOK 主密钥文件格式异常", 500)
        if not allow_text_kdf and st.st_size != 32:
            raise CloudAdvisorError("unsafe_byok_master_key", "BYOK 主密钥文件格式异常", 500)
        if os.name != "nt" and (st.st_uid != os.getuid() or (st.st_mode & 0o077) != 0):
            raise CloudAdvisorError(
                "unsafe_byok_perm", "BYOK 主密钥文件权限不安全（要求 0o600）", 500
            )
        rfh = os.fdopen(fd, "rb")
        fd_owned = False
        with rfh:
            raw_bytes = rfh.read(max_sz + 1)
    except BaseException:
        if fd_owned:
            with contextlib.suppress(OSError):
                os.close(fd)
        raise
    if not allow_text_kdf:
        if len(raw_bytes) != 32:
            raise CloudAdvisorError("unsafe_byok_master_key", "BYOK 主密钥长度异常", 500)
        return raw_bytes
    if len(raw_bytes) == 32:
        try:
            as_txt = raw_bytes.decode("ascii").strip()
            if not as_txt or not as_txt.isprintable():
                return raw_bytes
        except UnicodeDecodeError:
            return raw_bytes
    return _derive_byok_master_key(raw_bytes.decode("utf-8", errors="strict"))


def _load_byok_master_key(
    config_dir: Path | None = None,
    *,
    create: bool = True,
    legacy_sha256: bool = False,
) -> bytes:
    """加载或原子生成 0o600 BYOK 主密钥；支持 SMB_BYOK_MASTER_KEY(_FILE) 外置覆盖，绝不落日志。"""
    env_key = os.environ.get(_BYOK_MASTER_KEY_ENV)
    if env_key is not None and env_key.strip():
        return _derive_byok_master_key(env_key, legacy_sha256=legacy_sha256)
    env_file = os.environ.get(_BYOK_MASTER_KEY_FILE_ENV)
    if env_file is not None and env_file.strip():
        ext_path = Path(env_file.strip()).expanduser()
        if ext_path.is_symlink() or not ext_path.exists():
            raise CloudAdvisorError(
                "unsafe_byok_master_key", "外置 BYOK 主密钥文件不存在或为符号链接", 500
            )
        return _read_byok_key_file_secure(ext_path, allow_text_kdf=True)
    path = _byok_master_key_path(config_dir)
    if path.is_symlink():
        raise CloudAdvisorError("unsafe_byok_master_key", "BYOK 主密钥文件不得为符号链接", 500)
    if not path.exists():
        if not create:
            raise CloudAdvisorError(
                "byok_master_key_missing", "BYOK 主密钥缺失，无法解密已加密密钥文件", 500
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            with contextlib.suppress(OSError):
                os.chmod(path.parent, 0o700)
        key = secrets.token_bytes(32)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(tmp), flags, 0o600)
        try:
            try:
                os.write(fd, key)
                if os.name != "nt":
                    os.fchmod(fd, 0o600)
                os.fsync(fd)
            finally:
                os.close(fd)
            try:
                os.link(tmp, path)
                return key
            except FileExistsError:
                pass
            except OSError:
                if not path.exists() and not path.is_symlink():
                    os.replace(tmp, path)
                    return key
        finally:
            with contextlib.suppress(OSError):
                tmp.unlink()
    return _read_byok_key_file_secure(path, allow_text_kdf=False)


def _byok_aad(tenant_id: str) -> bytes:
    return f"byok-v2:{tenant_id}".encode("utf-8")


def write_tenant_byok_secret(
    tenant_id: str,
    *,
    api_key: str,
    config_dir: Path | None = None,
) -> str:
    """按租户物理隔离原子落盘 BYOK API Key（AES-256-GCM 密文信封，0o600），返回末4位指纹。"""
    path = _byok_secret_path(tenant_id, config_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(path.parent, 0o700)
    if path.is_symlink():
        raise CloudAdvisorError("unsafe_byok_file", "BYOK 密钥文件不得为符号链接", 500)
    tid = _validate_tenant_id(tenant_id)
    cleaned_key = str(api_key or "").strip()
    master_key = _load_byok_master_key(config_dir, create=True)
    plaintext = json.dumps(
        {"tenant_id": tid, "api_key": cleaned_key},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    if len(plaintext) > _BYOK_SECRET_MAX_BYTES:
        raise CloudAdvisorError("byok_secret_too_large", "BYOK 密钥配置体积超限", 400)
    nonce = os.urandom(12)
    ciphertext = AESGCM(master_key).encrypt(nonce, plaintext, _byok_aad(tid))
    envelope = {
        "version": 2,
        "alg": "AES-256-GCM",
        "tenant_id": tid,
        "nonce_b64": base64.b64encode(nonce).decode("ascii"),
        "ct_b64": base64.b64encode(ciphertext).decode("ascii"),
    }
    payload = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(payload) > _BYOK_SECRET_MAX_BYTES:
        raise CloudAdvisorError("byok_secret_too_large", "BYOK 密钥配置体积超限", 400)

    tmp = path.parent / f".{path.name}.{secrets.token_hex(8)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(tmp), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    _mark_tenant_byok_v2_sealed(tid, config_dir)
    return secret_fingerprint(cleaned_key) if cleaned_key else ""


def read_tenant_byok_secret(tenant_id: str, config_dir: Path | None = None) -> str:
    """使用 O_NOFOLLOW + fstat 读取并认证解密租户 BYOK API Key（缺失返回空串）。"""
    path = _byok_secret_path(tenant_id, config_dir)
    if not path.exists() and not path.is_symlink():
        return ""
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        raise CloudAdvisorError(
            "unsafe_byok_file", "BYOK 密钥文件不可安全打开或为符号链接", 500
        ) from exc
    fd_owned = True
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _BYOK_SECRET_MAX_BYTES:
            raise CloudAdvisorError("unsafe_byok_file", "BYOK 密钥文件异常", 500)
        if os.name != "nt" and (st.st_uid != os.getuid() or (st.st_mode & 0o077) != 0):
            raise CloudAdvisorError(
                "unsafe_byok_perm", "BYOK 密钥文件权限不安全（要求 0o600）", 500
            )
        fd_owned = False
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(_BYOK_SECRET_MAX_BYTES + 1)
    except BaseException:
        if fd_owned:
            with contextlib.suppress(OSError):
                os.close(fd)
        raise
    if len(raw) > _BYOK_SECRET_MAX_BYTES:
        raise CloudAdvisorError("unsafe_byok_file", "BYOK 密钥文件体积超限", 500)
    tid = _validate_tenant_id(tenant_id)
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise CloudAdvisorError("corrupt_byok_file", "BYOK 密钥文件损坏", 500) from exc
    if not isinstance(data, dict) or str(data.get("tenant_id") or "") != tid:
        raise CloudAdvisorError("tenant_byok_mismatch", "BYOK 密钥租户归属校验失败", 500)

    version = data.get("version", 1)
    if version == 2:
        if str(data.get("alg") or "") != "AES-256-GCM":
            raise CloudAdvisorError("corrupt_byok_file", "BYOK 密钥信封算法非法", 500)
        try:
            nonce = base64.b64decode(
                str(data.get("nonce_b64") or "").encode("ascii"), validate=True
            )
            ciphertext = base64.b64decode(
                str(data.get("ct_b64") or "").encode("ascii"), validate=True
            )
        except Exception as exc:
            raise CloudAdvisorError("corrupt_byok_file", "BYOK 密文信封编码损坏", 500) from exc
        if len(nonce) != 12 or not ciphertext:
            raise CloudAdvisorError("corrupt_byok_file", "BYOK 密文信封结构异常", 500)
        master_key = _load_byok_master_key(config_dir, create=False)
        decrypted_via_legacy_kdf = False
        try:
            plaintext = AESGCM(master_key).decrypt(nonce, ciphertext, _byok_aad(tid))
        except Exception as exc:
            env_k = os.environ.get(_BYOK_MASTER_KEY_ENV)
            if env_k is not None and env_k.strip():
                legacy_key = _load_byok_master_key(config_dir, create=False, legacy_sha256=True)
                if legacy_key != master_key:
                    try:
                        plaintext = AESGCM(legacy_key).decrypt(nonce, ciphertext, _byok_aad(tid))
                        decrypted_via_legacy_kdf = True
                    except Exception:
                        raise CloudAdvisorError(
                            "byok_integrity_failed",
                            "BYOK 密钥文件认证标签校验失败（疑似篡改）",
                            500,
                        ) from None
                else:
                    raise CloudAdvisorError(
                        "byok_integrity_failed",
                        "BYOK 密钥文件认证标签校验失败（疑似篡改）",
                        500,
                    ) from exc
            else:
                raise CloudAdvisorError(
                    "byok_integrity_failed", "BYOK 密钥文件认证标签校验失败（疑似篡改）", 500
                ) from exc
        try:
            inner = json.loads(plaintext.decode("utf-8"))
        except Exception as exc:
            raise CloudAdvisorError("corrupt_byok_file", "BYOK 密文明文损坏", 500) from exc
        if (
            not isinstance(inner, dict)
            or str(inner.get("tenant_id") or "") != tid
            or not isinstance(inner.get("api_key"), str)
        ):
            raise CloudAdvisorError("tenant_byok_mismatch", "BYOK 密钥内层租户校验失败", 500)
        res_key = str(inner.get("api_key") or "").strip()
        if decrypted_via_legacy_kdf:
            write_tenant_byok_secret(tenant_id, api_key=res_key, config_dir=config_dir)
        else:
            _mark_tenant_byok_v2_sealed(tid, config_dir)
        return res_key

    if version in (None, 1) and isinstance(data.get("api_key"), str):
        # 已启用 v2 加密密封的租户严禁回退/注入 v1 明文文件；仅首次升级允许一次性迁移
        seal = _byok_v2_seal_path(tid, config_dir)
        if seal.is_symlink() or seal.exists():
            raise CloudAdvisorError(
                "byok_plaintext_downgrade_blocked",
                "该租户已启用加密存储，拒绝回退加载 v1 明文密钥文件",
                500,
            )
        legacy_v1_api_key = str(data.get("api_key") or "").strip()
        write_tenant_byok_secret(tenant_id, api_key=legacy_v1_api_key, config_dir=config_dir)
        return legacy_v1_api_key

    raise CloudAdvisorError("corrupt_byok_file", "BYOK 密钥文件版本不受支持", 500)


def delete_tenant_byok_secret(tenant_id: str, config_dir: Path | None = None) -> None:
    path = _byok_secret_path(tenant_id, config_dir)
    if path.exists() and not path.is_symlink():
        with contextlib.suppress(OSError):
            path.unlink()


# ==============================================================================
# 三、独立 Ed25519 验签渠道清单（advisor-channel-manifest.json + 离线 SVG 二维码）
# ==============================================================================


def get_allowed_cloud_hosts() -> tuple[str, ...]:
    raw = os.environ.get("SMB_ADVISOR_ALLOWED_HOSTS", "").strip()
    if not raw:
        return DEFAULT_ALLOWED_CLOUD_HOSTS
    return tuple(h.strip().lower() for h in raw.split(",") if h.strip())


def parse_and_verify_channel_manifest(
    manifest_payload: dict[str, Any],
    signature_b64: str,
    *,
    extra_pubkeys: dict[str, str] | None = None,
    now_utc: datetime | None = None,
    allowed_hosts: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """严格验签独立 `advisor-channel-manifest.json`、复验云端地址并离线渲染微信 SVG 二维码。"""
    manifest = AdvisorChannelManifest.model_validate(manifest_payload)
    canonical = canonical_json_bytes(manifest_payload)
    verify_ed25519_signature(
        canonical,
        signature_b64,
        key_id=manifest.key_id,
        extra_pubkeys=extra_pubkeys,
        purpose="channel_manifest",
        allow_extra_env=False,
    )
    now = now_utc or datetime.now(UTC)
    exp_dt = datetime.fromisoformat(manifest.expires_at.replace("Z", "+00:00"))
    if exp_dt <= now:
        raise CloudAdvisorError("manifest_expired", "渠道清单已过期", 400)

    eff_allowed = get_allowed_cloud_hosts() if allowed_hosts is None else allowed_hosts
    norm_cloud_base, _, _, _ = _validate_url_structure_no_dns(
        manifest.cloud_base_url,
        allow_local_ollama=False,
        allowed_hosts=eff_allowed,
    )

    qr_data_uri = ""
    if manifest.wechat_qr_text:
        svg_str = render_qr_svg(
            manifest.wechat_qr_text,
            aria_label=f"{manifest.wechat_display_name}官方微信二维码",
        )
        qr_data_uri = "data:image/svg+xml;base64," + base64.b64encode(
            svg_str.encode("utf-8")
        ).decode("ascii")

    return {
        "verified": True,
        "manifest_status": "verified",
        "manifest_error_code": "",
        "manifest_hint": "",
        "cloud_base_url": norm_cloud_base,
        "wechat_display_name": manifest.wechat_display_name,
        "wechat_qr_data_uri": qr_data_uri,
        "promo_headline": manifest.promo_headline,
        "promo_subtext": manifest.promo_subtext,
        "initial_free_credits": manifest.initial_free_credits,
        "expires_at": manifest.expires_at,
    }


def _env_fallback_cloud_base_url() -> str:
    """读取可选运行环境预置地址（SMB_ADVISOR_CLOUD_BASE_URL），严格校验 HTTPS/非私网/白名单。"""
    raw = os.environ.get("SMB_ADVISOR_CLOUD_BASE_URL", "").strip()
    if not raw:
        return ""
    try:
        cleaned, _, _, _ = _validate_url_structure_no_dns(
            raw,
            allow_local_ollama=False,
            allowed_hosts=get_allowed_cloud_hosts(),
        )
    except CloudAdvisorError:
        logger.warning("SMB_ADVISOR_CLOUD_BASE_URL 未通过安全校验，已忽略")
        return ""
    return cleaned


def load_advisor_channel_promo(
    *,
    manifest_url: str | None = None,
    http_client: httpx.Client | None = None,
    extra_pubkeys: dict[str, str] | None = None,
    tenant_id: str | None = None,
    config_dir: Path | None = None,
) -> dict[str, Any]:
    """安全拉取并验签云端获客渠道清单；明确区分未配置/零外传/拉取失败/验签失败/过期，绝不抛异常。"""
    fallback: dict[str, Any] = {
        "verified": False,
        "manifest_status": "unconfigured",
        "manifest_error_code": "unconfigured",
        "manifest_hint": (
            "当前运行环境未预置云端渠道清单（SMB_ADVISOR_MANIFEST_URL）；"
            "请手动填入官方云端服务地址，或联系管理员核对安装包 runtime.env。"
        ),
        "cloud_base_url": "",
        "wechat_display_name": "新经销官方顾问",
        "wechat_qr_data_uri": "",
        "promo_headline": "免费领取 2,000 积分 · 开通专家智囊团 AI 参谋",
        "promo_subtext": (
            "加新经销官方微信领取专属激活码，安装即可免费体验；用完可随时充值或接入自有大模型"
        ),
        "initial_free_credits": 2000,
    }
    locked, lock_reason = _is_egress_locked(tenant_id, config_dir)
    if locked:
        fallback["manifest_status"] = "zero_egress_locked"
        fallback["manifest_error_code"] = "zero_egress_locked"
        fallback["manifest_hint"] = (
            lock_reason or "当前处于严格断网/零外传锁定模式，已禁用云端清单拉取与云端激活。"
        )
        return fallback

    env_base = _env_fallback_cloud_base_url()
    url = _resolve_effective_manifest_url(manifest_url, has_env_base=bool(env_base))
    if not url:
        if env_base:
            fallback["cloud_base_url"] = env_base
            fallback["manifest_status"] = "env_base_configured"
            fallback["manifest_error_code"] = ""
            fallback["manifest_hint"] = "已从运行环境读取预置云端服务地址。"
        return fallback
    use_cache = http_client is None and extra_pubkeys is None
    eff_hosts = get_allowed_cloud_hosts()
    cache_key = (url, eff_hosts)
    if use_cache:
        now_mono = time.monotonic()
        with _CHANNEL_PROMO_CACHE_LOCK:
            cached = _CHANNEL_PROMO_CACHE.get(cache_key)
            if cached is not None and cached[0] > now_mono:
                return dict(cached[1])

    def _finish(result: dict[str, Any]) -> dict[str, Any]:
        if use_cache:
            ttl = (
                _CHANNEL_PROMO_OK_TTL_SECONDS
                if result.get("verified")
                else _CHANNEL_PROMO_ERR_TTL_SECONDS
            )
            with _CHANNEL_PROMO_CACHE_LOCK:
                _CHANNEL_PROMO_CACHE[cache_key] = (time.monotonic() + ttl, dict(result))
        return result

    try:
        parsed = urlsplit(url)
        base = f"{parsed.scheme}://{parsed.netloc}"
        client, _, _, owned = _make_pinned_client(
            base,
            timeout=5.0,
            allowed_hosts=eff_hosts,
            http_client=http_client,
            tenant_id=tenant_id,
            config_dir=config_dir,
        )
        try:
            r_json = client.get(url)
            r_sig = client.get(f"{url}.sig")
            if r_json.status_code != 200 or r_sig.status_code != 200:
                fallback["manifest_status"] = "manifest_fetch_failed"
                fallback["manifest_error_code"] = "manifest_fetch_failed"
                fallback["manifest_hint"] = (
                    f"拉取云端渠道清单失败（HTTP {r_json.status_code}/{r_sig.status_code}），"
                    "请检查网络连接或手动填写云端服务地址。"
                )
                if env_base:
                    fallback["cloud_base_url"] = env_base
                return _finish(fallback)
            return _finish(
                parse_and_verify_channel_manifest(
                    r_json.json(),
                    r_sig.text.strip(),
                    extra_pubkeys=extra_pubkeys,
                    allowed_hosts=eff_hosts,
                )
            )
        finally:
            if owned:
                client.close()
    except CloudAdvisorError as exc:
        logger.warning("拉取或验签 advisor-channel-manifest 被拒绝（%s）", exc.code)
        if exc.code == "manifest_expired":
            st_code = "manifest_expired"
            hint = (
                "云端渠道清单已过期，已按安全策略拒绝自动填入地址，请联系官方更新或手动核验地址。"
            )
        elif exc.code in {"signature_invalid", "unknown_key_id", "invalid_signature_format"}:
            st_code = "manifest_signature_invalid"
            hint = "云端渠道清单数字签名校验未通过，已拒绝自动填入服务地址。"
        elif exc.code in {
            "host_not_allowed",
            "https_required",
            "private_ip_blocked",
            "forbidden_internal_host",
            "dns_rebind_blocked",
        }:
            st_code = "manifest_url_rejected"
            hint = f"云端渠道清单或服务地址未通过安全校验（{exc.message}）。"
        else:
            st_code = "manifest_fetch_failed"
            hint = f"渠道清单处理失败（{exc.message}），请检查网络或手动填写云端服务地址。"
        fallback["manifest_status"] = st_code
        fallback["manifest_error_code"] = exc.code
        fallback["manifest_hint"] = hint
        if env_base and st_code == "manifest_fetch_failed":
            fallback["cloud_base_url"] = env_base
        return _finish(fallback)
    except Exception:
        logger.warning("拉取或验签 advisor-channel-manifest 失败，已静默回退默认文案")
        fallback["manifest_status"] = "manifest_fetch_failed"
        fallback["manifest_error_code"] = "manifest_fetch_failed"
        fallback["manifest_hint"] = (
            "无法连接云端渠道清单服务器，请检查本机网络状态或手动填入官方云端服务地址。"
        )
        if env_base:
            fallback["cloud_base_url"] = env_base
        return _finish(fallback)


# ==============================================================================
# 四、PostgreSQL 配置/配额/任务表读写（全表 FORCE RLS）
# ==============================================================================


def load_cloud_advisor_config(session: Session, tenant_id: str) -> CloudAdvisorConfigRow:
    row = (
        session.execute(
            text(
                "SELECT tenant_id, cloud_enabled, cloud_base_url, instance_id, principal_id, "
                "ed25519_pubkey_fingerprint, privacy_tier, cloud_sensitive_signal_waiver, "
                "allowed_roles_json, per_user_daily_credit_cap, consent_accepted_at, "
                "consent_accepted_by, activated_at, byok_enabled, byok_provider, "
                "byok_base_url, byok_model, byok_allow_local_ollama, "
                "byok_allow_freeform_ollama, byok_allow_loopback_under_zero_egress, "
                "admin_auto_expert_enabled, admin_auto_expert_daily_cap, "
                "last_cloud_config_version, last_cloud_content_epoch, "
                "last_cloud_tariff_json, last_cloud_capabilities_json "
                "FROM sys_cloud_advisor_config WHERE tenant_id = :tid LIMIT 1"
            ),
            {"tid": tenant_id},
        )
        .mappings()
        .first()
    )
    if row is None:
        return CloudAdvisorConfigRow(tenant_id=tenant_id)
    raw_roles = row["allowed_roles_json"]
    if isinstance(raw_roles, str):
        try:
            raw_roles = json.loads(raw_roles)
        except Exception:
            raw_roles = ["boss", "admin"]
    roles = tuple(
        str(r)
        for r in (raw_roles or ["boss", "admin"])
        if str(r) in {"boss", "admin", "finance", "ops", "scm"}
    ) or ("boss", "admin")
    raw_tariff = row["last_cloud_tariff_json"]
    if isinstance(raw_tariff, str):
        try:
            raw_tariff = json.loads(raw_tariff)
        except Exception:
            raw_tariff = {}
    t_dict = raw_tariff if isinstance(raw_tariff, dict) else {}
    raw_eco = t_dict.get("economy")
    raw_cap = t_dict.get("per_user_daily_auto_standard_cap")
    parsed_tariff = {
        "standard": int(t_dict.get("standard") or _DEFAULT_TARIFF_STANDARD),
        "expert": int(t_dict.get("expert") or _DEFAULT_TARIFF_EXPERT),
        "economy": int(_DEFAULT_TARIFF_ECONOMY if raw_eco is None else raw_eco),
        "per_user_daily_auto_standard_cap": int(
            _DEFAULT_DAILY_AUTO_STANDARD_CAP if raw_cap is None else raw_cap
        ),
    }
    raw_caps = row["last_cloud_capabilities_json"]
    if isinstance(raw_caps, str):
        try:
            raw_caps = json.loads(raw_caps)
        except Exception:
            raw_caps = {}
    caps_dict = dict(raw_caps) if isinstance(raw_caps, dict) else {}
    return CloudAdvisorConfigRow(
        tenant_id=str(row["tenant_id"]),
        cloud_enabled=bool(row["cloud_enabled"]),
        cloud_base_url=str(row["cloud_base_url"] or ""),
        instance_id=str(row["instance_id"] or ""),
        principal_id=str(row["principal_id"] or ""),
        ed25519_pubkey_fingerprint=str(row["ed25519_pubkey_fingerprint"] or ""),
        privacy_tier=str(row["privacy_tier"] or "strict_ratio"),
        cloud_sensitive_signal_waiver=bool(row["cloud_sensitive_signal_waiver"]),
        allowed_roles=roles,
        per_user_daily_credit_cap=int(row["per_user_daily_credit_cap"] or 0),
        consent_accepted_at=row["consent_accepted_at"].isoformat()
        if row["consent_accepted_at"]
        else "",
        consent_accepted_by=str(row["consent_accepted_by"] or ""),
        activated_at=row["activated_at"].isoformat() if row["activated_at"] else "",
        byok_enabled=bool(row["byok_enabled"]),
        byok_provider=str(row["byok_provider"] or ""),
        byok_base_url=str(row["byok_base_url"] or ""),
        byok_model=str(row["byok_model"] or ""),
        byok_allow_local_ollama=bool(row["byok_allow_local_ollama"]),
        byok_allow_freeform_ollama=bool(row["byok_allow_freeform_ollama"]),
        byok_allow_loopback_under_zero_egress=bool(row["byok_allow_loopback_under_zero_egress"]),
        admin_auto_expert_enabled=bool(row["admin_auto_expert_enabled"]),
        admin_auto_expert_daily_cap=int(row["admin_auto_expert_daily_cap"] or 150),
        last_cloud_config_version=max(1, int(row["last_cloud_config_version"] or 1)),
        last_cloud_content_epoch=str(row["last_cloud_content_epoch"] or ""),
        last_cloud_tariff=parsed_tariff,
        last_cloud_capabilities=caps_dict,
    )


_SETTLED_VERIFIED_AUTO_STD_SQL = (
    "COALESCE(("
    "  SELECT SUM(j.settled_credits) FROM sys_cloud_advisor_jobs j "
    "  WHERE j.tenant_id = :tid AND j.owner_user_id = :uid "
    "    AND j.status IN ('ready', 'failed') "
    "    AND j.result_payload_json IS NOT NULL "
    "    AND (j.result_payload_json->>'engine_mode') = 'cloud_expert_verified' "
    "    AND j.trigger_source = 'auto_standard_rule' "
    "    AND (j.created_at AT TIME ZONE 'Asia/Shanghai')::date = :d"
    "), 0)"
)
_SETTLED_VERIFIED_ADMIN_EXP_SQL = (
    "COALESCE(("
    "  SELECT SUM(j.settled_credits) FROM sys_cloud_advisor_jobs j "
    "  WHERE j.tenant_id = :tid AND j.owner_user_id = :uid "
    "    AND j.status IN ('ready', 'failed') "
    "    AND j.result_payload_json IS NOT NULL "
    "    AND (j.result_payload_json->>'engine_mode') = 'cloud_expert_verified' "
    "    AND j.trigger_source = 'admin_auto_expert' "
    "    AND (j.created_at AT TIME ZONE 'Asia/Shanghai')::date = :d"
    "), 0)"
)
_UNSETTLED_MANUAL_RUNNING_SQL = (
    "COALESCE(("
    "  SELECT SUM(CASE WHEN j.mode = 'expert' THEN :exp_tariff ELSE :std_tariff END) "
    "  FROM sys_cloud_advisor_jobs j "
    "  WHERE j.tenant_id = :tid AND j.owner_user_id = :uid "
    "    AND j.status = 'running' "
    "    AND j.trigger_source NOT IN ('auto_standard_rule', 'admin_auto_expert') "
    "    AND (j.created_at AT TIME ZONE 'Asia/Shanghai')::date = :d"
    "), 0)"
)
_EFFECTIVE_COMMITTED_USAGE_EXPR_SQL = (
    "(credits_used "
    f"+ GREATEST(0, auto_standard_credits_used - {_SETTLED_VERIFIED_AUTO_STD_SQL}) "
    f"+ GREATEST(0, admin_auto_expert_credits_used - {_SETTLED_VERIFIED_ADMIN_EXP_SQL}) "
    f"+ {_UNSETTLED_MANUAL_RUNNING_SQL})"
)

_AMBIGUOUS_SUBMIT_TTL_SECONDS = 300.0
_AMBIGUOUS_SUBMIT_LOCK = threading.Lock()
_AMBIGUOUS_SUBMIT_RECORDS: dict[tuple[str, str, str, str], tuple[float, str]] = {}


_VALID_CLOUD_JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{1,127}$")


def _is_real_db_session(session: Any) -> bool:
    return isinstance(session, Session) and (
        getattr(session, "bind", None) is not None or bool(getattr(session, "binds", None))
    )


def _extract_session_engine(session: Any) -> Engine | None:
    if not isinstance(session, Session):
        return None
    with contextlib.suppress(Exception):
        bind = session.get_bind()
        if isinstance(bind, Engine):
            return bind
        eng = getattr(bind, "engine", None)
        if isinstance(eng, Engine):
            return eng
    return None


def _ambiguous_submit_sig(signal_hash: str, mode: str) -> str:
    return hashlib.sha256(f"{signal_hash}|{mode}".encode("utf-8")).hexdigest()[:24]


def record_ambiguous_cloud_submit(
    *,
    tenant_id: str,
    user_id: str,
    signal_hash: str,
    mode: str,
    req_id: str,
) -> None:
    if not (tenant_id and user_id and signal_hash and req_id):
        return
    now_m = time.monotonic()
    key = (tenant_id, user_id, signal_hash, mode)
    with _AMBIGUOUS_SUBMIT_LOCK:
        expired_keys = [
            k
            for k, (ts, _) in _AMBIGUOUS_SUBMIT_RECORDS.items()
            if (now_m - ts) > _AMBIGUOUS_SUBMIT_TTL_SECONDS
        ]
        for k in expired_keys:
            _AMBIGUOUS_SUBMIT_RECORDS.pop(k, None)
        _AMBIGUOUS_SUBMIT_RECORDS[key] = (now_m, req_id)


def get_pending_ambiguous_cloud_submit(
    *,
    tenant_id: str,
    user_id: str,
    signal_hash: str,
    mode: str,
    session: Session | None = None,
) -> str | None:
    if not (tenant_id and user_id and signal_hash):
        return None
    now_m = time.monotonic()
    key = (tenant_id, user_id, signal_hash, mode)
    with _AMBIGUOUS_SUBMIT_LOCK:
        hit = _AMBIGUOUS_SUBMIT_RECORDS.get(key)
        if hit is not None:
            ts, req_id = hit
            if (now_m - ts) > _AMBIGUOUS_SUBMIT_TTL_SECONDS:
                _AMBIGUOUS_SUBMIT_RECORDS.pop(key, None)
            else:
                return req_id
    if session is not None and _is_real_db_session(session):
        amb_sig = _ambiguous_submit_sig(signal_hash, mode)
        unk_prefix = f"unknown:{amb_sig}:%"
        sub_prefix = f"submitting:{amb_sig}:%"
        with contextlib.suppress(Exception):
            db_cjid = session.scalar(
                text(
                    "SELECT cloud_job_id FROM sys_cloud_advisor_jobs "
                    "WHERE tenant_id = :tid AND owner_user_id = :uid "
                    "  AND mode = :mode AND status = 'running' "
                    "  AND created_at > now() - interval '300 seconds' "
                    "  AND (cloud_job_id LIKE :unk_prefix OR cloud_job_id LIKE :sub_prefix) "
                    "ORDER BY created_at DESC LIMIT 1"
                ),
                {
                    "tid": tenant_id,
                    "uid": user_id,
                    "mode": mode,
                    "unk_prefix": unk_prefix,
                    "sub_prefix": sub_prefix,
                },
            )
            if isinstance(db_cjid, str) and (
                db_cjid.startswith(f"unknown:{amb_sig}:")
                or db_cjid.startswith(f"submitting:{amb_sig}:")
            ):
                found_req_id = db_cjid.split(":", 2)[2] or "pending"
                record_ambiguous_cloud_submit(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    signal_hash=signal_hash,
                    mode=mode,
                    req_id=found_req_id,
                )
                return found_req_id
    return None


def clear_ambiguous_cloud_submits() -> None:
    with _AMBIGUOUS_SUBMIT_LOCK:
        _AMBIGUOUS_SUBMIT_RECORDS.clear()


def get_user_daily_credits_used(
    session: Session,
    tenant_id: str,
    user_id: str,
    today: date | None = None,
    *,
    std_tariff: int = _DEFAULT_TARIFF_STANDARD,
    exp_tariff: int = _DEFAULT_TARIFF_EXPERT,
) -> int:
    return get_user_effective_daily_credits_used(
        session,
        tenant_id,
        user_id,
        std_tariff=std_tariff,
        exp_tariff=exp_tariff,
        today=today,
    )


def get_user_effective_daily_credits_used(
    session: Session,
    tenant_id: str,
    user_id: str,
    *,
    std_tariff: int = _DEFAULT_TARIFF_STANDARD,
    exp_tariff: int = _DEFAULT_TARIFF_EXPERT,
    today: date | None = None,
) -> int:
    """统一按「当日全部已结总额 + 未结自动标准预占 + 未结免确认专家预占 + 未结手工在途」计算占用。

    已结自动档只计一次，绝不因 `GREATEST` 漏算混合手工+在途占用，也不重复累加。
    """
    d = today or datetime.now(_SHANGHAI_TZ).date()
    usage = get_user_daily_usage_detail(session, tenant_id, user_id, today=d)
    settled_total = int(usage.get("credits_used") or 0)
    auto_std = int(usage.get("auto_standard_credits_used") or 0)
    admin_exp = int(usage.get("admin_auto_expert_credits_used") or 0)
    try:
        row = (
            session.execute(
                text(
                    "SELECT "
                    f"  {_SETTLED_VERIFIED_AUTO_STD_SQL} AS settled_auto_std, "
                    f"  {_SETTLED_VERIFIED_ADMIN_EXP_SQL} AS settled_admin_exp, "
                    f"  {_UNSETTLED_MANUAL_RUNNING_SQL} AS unsettled_manual"
                ),
                {
                    "tid": tenant_id,
                    "uid": user_id,
                    "d": d,
                    "std_tariff": max(1, int(std_tariff or _DEFAULT_TARIFF_STANDARD)),
                    "exp_tariff": max(1, int(exp_tariff or _DEFAULT_TARIFF_EXPERT)),
                },
            )
            .mappings()
            .first()
        )
        settled_auto_std = int((row["settled_auto_std"] if row is not None else 0) or 0)
        settled_admin_exp = int((row["settled_admin_exp"] if row is not None else 0) or 0)
        unsettled_manual = int((row["unsettled_manual"] if row is not None else 0) or 0)
    except Exception:
        settled_auto_std = 0
        settled_admin_exp = 0
        unsettled_manual = 0
    return (
        settled_total
        + max(0, auto_std - settled_auto_std)
        + max(0, admin_exp - settled_admin_exp)
        + max(0, unsettled_manual)
    )


def lock_and_verify_daily_credit_headroom(
    session: Session,
    *,
    tenant_id: str,
    user_id: str,
    need_credits: int,
    total_daily_cap: int,
    std_tariff: int = _DEFAULT_TARIFF_STANDARD,
    exp_tariff: int = _DEFAULT_TARIFF_EXPERT,
    today: date | None = None,
) -> bool:
    """在写事务中行锁当日额度记录并复核已结+未结总占用，防止确认提交并发穿透日上限。"""
    tot_cap = max(0, int(total_daily_cap))
    need = max(0, int(need_credits))
    if tot_cap <= 0:
        return True
    d = today or datetime.now(_SHANGHAI_TZ).date()
    if not isinstance(session, Session) or (
        getattr(session, "bind", None) is None and not getattr(session, "binds", None)
    ):
        used_mock = get_user_daily_credits_used(
            session,
            tenant_id,
            user_id,
            today=d,
            std_tariff=std_tariff,
            exp_tariff=exp_tariff,
        )
        return (used_mock + need) <= tot_cap
    session.execute(
        text(
            "INSERT INTO sys_cloud_advisor_daily_usage("
            "tenant_id, user_id, usage_date, credits_used, call_count, "
            "auto_standard_credits_used, admin_auto_expert_credits_used, updated_at"
            ") VALUES(:tid, :uid, :d, 0, 0, 0, 0, now()) "
            "ON CONFLICT(tenant_id, user_id, usage_date) DO NOTHING"
        ),
        {"tid": tenant_id, "uid": user_id, "d": d},
    )
    session.execute(
        text(
            "SELECT 1 FROM sys_cloud_advisor_daily_usage "
            "WHERE tenant_id = :tid AND user_id = :uid AND usage_date = :d FOR UPDATE"
        ),
        {"tid": tenant_id, "uid": user_id, "d": d},
    ).scalar_one_or_none()
    used_now = get_user_effective_daily_credits_used(
        session,
        tenant_id,
        user_id,
        std_tariff=std_tariff,
        exp_tariff=exp_tariff,
        today=d,
    )
    return (used_now + need) <= tot_cap


def get_user_daily_usage_detail(
    session: Session, tenant_id: str, user_id: str, today: date | None = None
) -> dict[str, int]:
    d = today or datetime.now(_SHANGHAI_TZ).date()
    row = (
        session.execute(
            text(
                "SELECT credits_used, auto_standard_credits_used, admin_auto_expert_credits_used "
                "FROM sys_cloud_advisor_daily_usage "
                "WHERE tenant_id = :tid AND user_id = :uid AND usage_date = :d"
            ),
            {"tid": tenant_id, "uid": user_id, "d": d},
        )
        .mappings()
        .first()
    )
    if row is None:
        return {
            "credits_used": 0,
            "auto_standard_credits_used": 0,
            "admin_auto_expert_credits_used": 0,
        }
    return {
        "credits_used": int(row["credits_used"] or 0),
        "auto_standard_credits_used": int(row["auto_standard_credits_used"] or 0),
        "admin_auto_expert_credits_used": int(row["admin_auto_expert_credits_used"] or 0),
    }


def try_reserve_local_auto_standard_cap(
    session: Session,
    *,
    tenant_id: str,
    user_id: str,
    credits_delta: int,
    daily_auto_cap: int,
    total_daily_cap: int,
    std_tariff: int = _DEFAULT_TARIFF_STANDARD,
    exp_tariff: int = _DEFAULT_TARIFF_EXPERT,
    today: date | None = None,
) -> tuple[bool, int]:
    """单一本地 DB 事务先锁当日用量行、再起新语句刷新 MVCC 快照重算总占用并预占封顶。"""
    delta = max(0, int(credits_delta))
    auto_cap = max(0, int(daily_auto_cap))
    tot_cap = max(0, int(total_daily_cap))
    if auto_cap <= 0 or delta > auto_cap:
        return False, 0
    d = today or datetime.now(_SHANGHAI_TZ).date()
    eff_std = max(1, int(std_tariff or delta or _DEFAULT_TARIFF_STANDARD))
    eff_exp = max(1, int(exp_tariff or _DEFAULT_TARIFF_EXPERT))
    session.execute(
        text(
            "INSERT INTO sys_cloud_advisor_daily_usage("
            "tenant_id, user_id, usage_date, credits_used, call_count, "
            "auto_standard_credits_used, admin_auto_expert_credits_used, updated_at"
            ") VALUES(:tid, :uid, :d, 0, 0, 0, 0, now()) "
            "ON CONFLICT(tenant_id, user_id, usage_date) DO NOTHING"
        ),
        {"tid": tenant_id, "uid": user_id, "d": d},
    )
    locked_auto = session.execute(
        text(
            "SELECT auto_standard_credits_used FROM sys_cloud_advisor_daily_usage "
            "WHERE tenant_id = :tid AND user_id = :uid AND usage_date = :d FOR UPDATE"
        ),
        {"tid": tenant_id, "uid": user_id, "d": d},
    ).scalar_one_or_none()
    if locked_auto is None or (int(locked_auto or 0) + delta) > auto_cap:
        return False, 0
    if tot_cap > 0:
        used_now = get_user_effective_daily_credits_used(
            session,
            tenant_id,
            user_id,
            std_tariff=eff_std,
            exp_tariff=eff_exp,
            today=d,
        )
        if (used_now + delta) > tot_cap:
            return False, 0
    res = session.execute(
        text(
            "UPDATE sys_cloud_advisor_daily_usage "
            "SET auto_standard_credits_used = auto_standard_credits_used + :delta, "
            "    updated_at = now() "
            "WHERE tenant_id = :tid AND user_id = :uid AND usage_date = :d "
            "  AND (auto_standard_credits_used + :delta) <= :auto_cap "
            "RETURNING auto_standard_credits_used"
        ),
        {
            "tid": tenant_id,
            "uid": user_id,
            "d": d,
            "delta": delta,
            "auto_cap": auto_cap,
        },
    ).scalar_one_or_none()
    if res is None:
        return False, 0
    return True, int(res)


def refund_local_auto_standard_cap(
    session: Session,
    *,
    tenant_id: str,
    user_id: str,
    credits_delta: int,
    today: date | None = None,
) -> None:
    delta = max(0, int(credits_delta))
    if delta <= 0:
        return
    d = today or datetime.now(_SHANGHAI_TZ).date()
    session.execute(
        text(
            "UPDATE sys_cloud_advisor_daily_usage "
            "SET auto_standard_credits_used = GREATEST(0, auto_standard_credits_used - :delta), "
            "    updated_at = now() "
            "WHERE tenant_id = :tid AND user_id = :uid AND usage_date = :d"
        ),
        {"tid": tenant_id, "uid": user_id, "d": d, "delta": delta},
    )


def try_reserve_local_admin_auto_expert_cap(
    session: Session,
    *,
    tenant_id: str,
    user_id: str,
    credits_delta: int,
    admin_auto_cap: int,
    total_daily_cap: int,
    std_tariff: int = _DEFAULT_TARIFF_STANDARD,
    exp_tariff: int = _DEFAULT_TARIFF_EXPERT,
    today: date | None = None,
) -> bool:
    """单一本地 DB 事务先锁当日用量行、再起新语句刷新 MVCC 快照校验管理员「专家免确认」上限。"""
    delta = max(0, int(credits_delta))
    cap = max(0, int(admin_auto_cap))
    tot_cap = max(0, int(total_daily_cap))
    if cap <= 0 or delta > cap:
        return False
    d = today or datetime.now(_SHANGHAI_TZ).date()
    eff_std = max(1, int(std_tariff or _DEFAULT_TARIFF_STANDARD))
    eff_exp = max(1, int(exp_tariff or delta or _DEFAULT_TARIFF_EXPERT))
    session.execute(
        text(
            "INSERT INTO sys_cloud_advisor_daily_usage("
            "tenant_id, user_id, usage_date, credits_used, call_count, "
            "auto_standard_credits_used, admin_auto_expert_credits_used, updated_at"
            ") VALUES(:tid, :uid, :d, 0, 0, 0, 0, now()) "
            "ON CONFLICT(tenant_id, user_id, usage_date) DO NOTHING"
        ),
        {"tid": tenant_id, "uid": user_id, "d": d},
    )
    locked_admin = session.execute(
        text(
            "SELECT admin_auto_expert_credits_used FROM sys_cloud_advisor_daily_usage "
            "WHERE tenant_id = :tid AND user_id = :uid AND usage_date = :d FOR UPDATE"
        ),
        {"tid": tenant_id, "uid": user_id, "d": d},
    ).scalar_one_or_none()
    if locked_admin is None or (int(locked_admin or 0) + delta) > cap:
        return False
    if tot_cap > 0:
        used_now = get_user_effective_daily_credits_used(
            session,
            tenant_id,
            user_id,
            std_tariff=eff_std,
            exp_tariff=eff_exp,
            today=d,
        )
        if (used_now + delta) > tot_cap:
            return False
    res = session.execute(
        text(
            "UPDATE sys_cloud_advisor_daily_usage "
            "SET admin_auto_expert_credits_used = admin_auto_expert_credits_used + :delta, "
            "    updated_at = now() "
            "WHERE tenant_id = :tid AND user_id = :uid AND usage_date = :d "
            "  AND (admin_auto_expert_credits_used + :delta) <= :cap "
            "RETURNING admin_auto_expert_credits_used"
        ),
        {
            "tid": tenant_id,
            "uid": user_id,
            "d": d,
            "delta": delta,
            "cap": cap,
        },
    ).scalar_one_or_none()
    return res is not None


def refund_local_admin_auto_expert_cap(
    session: Session,
    *,
    tenant_id: str,
    user_id: str,
    credits_delta: int,
    today: date | None = None,
) -> None:
    delta = max(0, int(credits_delta))
    if delta <= 0:
        return
    d = today or datetime.now(_SHANGHAI_TZ).date()
    session.execute(
        text(
            "UPDATE sys_cloud_advisor_daily_usage "
            "SET admin_auto_expert_credits_used = "
            "GREATEST(0, admin_auto_expert_credits_used - :delta), "
            "    updated_at = now() "
            "WHERE tenant_id = :tid AND user_id = :uid AND usage_date = :d"
        ),
        {"tid": tenant_id, "uid": user_id, "d": d, "delta": delta},
    )


def record_user_daily_credits(
    session: Session,
    tenant_id: str,
    user_id: str,
    credits_delta: int,
    today: date | None = None,
) -> None:
    if credits_delta <= 0:
        return
    d = today or datetime.now(_SHANGHAI_TZ).date()
    session.execute(
        text(
            "INSERT INTO sys_cloud_advisor_daily_usage("
            "tenant_id, user_id, usage_date, credits_used, call_count, updated_at"
            ") VALUES(:tid, :uid, :d, :delta, 1, now()) "
            "ON CONFLICT(tenant_id, user_id, usage_date) DO UPDATE SET "
            "  credits_used = sys_cloud_advisor_daily_usage.credits_used + :delta, "
            "  call_count = sys_cloud_advisor_daily_usage.call_count + 1, "
            "  updated_at = now()"
        ),
        {"tid": tenant_id, "uid": user_id, "d": d, "delta": int(credits_delta)},
    )


# ==============================================================================
# 四点五、鉴权后 9 维本地缓存（严禁存 economy，探查顺序 [standard, expert] / [expert]）
# ==============================================================================


def compute_cloud_cache_key(
    *,
    tenant_id: str,
    user_id: str,
    auth_method: str,
    data_scope_hash: str,
    waiver_flag: bool,
    signal_hash: str,
    actual_tier: Literal["standard", "expert"],
    cloud_content_epoch: str,
    render_schema_ver: str = CACHE_RENDER_SCHEMA_VER,
) -> str:
    """9 维 SHA-256 本地缓存键。"""
    parts = [
        str(tenant_id),
        str(user_id),
        str(auth_method),
        str(data_scope_hash),
        "1" if waiver_flag else "0",
        str(signal_hash),
        str(actual_tier),
        str(cloud_content_epoch),
        str(render_schema_ver),
    ]
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def get_data_import_epoch(session: Session, tenant_id: str) -> str:
    """读取租户最新 ERP 导入及规则/预警处置状态纪元，任意新导入或规则/处置变动立即令旧缓存失效。"""

    def _epoch_scalar(stmt_text: str, default: str) -> str:
        try:
            ctx_mgr = (
                session.begin_nested()
                if hasattr(session, "begin_nested")
                else contextlib.nullcontext()
            )
            with ctx_mgr:
                return (
                    session.execute(text(stmt_text), {"tid": tenant_id}).scalar_one_or_none()
                    or default
                )
        except Exception:
            logger.warning("读取缓存纪元子查询失败，回退默认值", exc_info=True)
            return default

    batch_part = _epoch_scalar(
        "SELECT COALESCE(MAX(batch_id)::text, '0') || ':' || COUNT(*)::text "
        "FROM sync_batches WHERE tenant_id = :tid",
        "0:0",
    )
    kb_part = _epoch_scalar(
        "SELECT COUNT(*)::text || ':' || COALESCE(MAX(rule_version)::text, '0') "
        "|| ':' || COALESCE(EXTRACT(EPOCH FROM MAX(updated_at))::bigint::text, '0') "
        "FROM kb_company_judgment_rules WHERE tenant_id = :tid",
        "0:0:0",
    )
    disp_part = _epoch_scalar(
        "SELECT COUNT(*)::text || ':' || "
        "COALESCE(EXTRACT(EPOCH FROM MAX(confirmed_at))::bigint::text, '0') "
        "FROM ont_concept_params "
        "WHERE tenant_id = :tid AND concept_key = 'alert_radar_disposition'",
        "0:0",
    )
    fact_part = _epoch_scalar(
        "SELECT COUNT(*)::text || ':' || COALESCE(MAX(fact_id)::text, '0') "
        "FROM kb_company_customer_facts WHERE tenant_id = :tid",
        "0:0",
    )
    extra_parts: list[str] = []
    if kb_part != "0:0:0":
        extra_parts.append(f"kb:{kb_part}")
    if disp_part != "0:0":
        extra_parts.append(f"disp:{disp_part}")
    if fact_part != "0:0":
        extra_parts.append(f"fact:{fact_part}")
    if not extra_parts:
        return str(batch_part)
    return f"{batch_part}|" + "|".join(extra_parts)


def _local_day_end_utc(now_utc: datetime | None = None) -> datetime:
    cur_utc = now_utc or datetime.now(UTC)
    cur_cst = cur_utc.astimezone(_SHANGHAI_TZ)
    end_cst = cur_cst.replace(hour=23, minute=59, second=59, microsecond=0)
    return end_cst.astimezone(UTC)


def _current_shanghai_date() -> date:
    return datetime.now(_SHANGHAI_TZ).date()


def _rehydrate_delivery_rules(
    session: Session,
    *,
    tenant_id: str,
    viewer_role: str,
    target_resp: AdvisorChatResponse,
) -> tuple[tuple[AdvisorKnowledgeItem, ...], tuple[AdvisorKnowledgeItem, ...]]:
    """按当前数据库最新生效规则与流程特例重新水化，绝不假设反序列化对象自带最新私有规则。"""
    if not isinstance(session, Session):
        existing_disp = tuple(target_resp.judgment_context)
        existing_auth = tuple(
            getattr(target_resp, "_authoritative_company_rules", None)
            or [
                it
                for it in target_resp.judgment_context
                if it.kind in {"company_rule", "process_exception"}
            ]
        )
        return existing_disp, existing_auth
    scope = target_resp.query_scope
    today = _current_shanghai_date()
    aod = scope.as_of_date if scope is not None else today
    restricted = bool(scope and (scope.store_key or scope.category or scope.sku))
    hyd = hydrate_advisor_knowledge(
        session,
        tenant_id=tenant_id,
        role=viewer_role,
        intent=target_resp.intent,
        as_of_date=aod,
        engine_mode="deterministic",
        store_id=(scope.store_key if scope is not None else None),
        category=(scope.category if scope is not None else None),
        sku_id=(scope.sku if scope is not None else None),
        restricted_scope=restricted,
    )
    disp_items = list(hyd.items)
    auth_rules = list(hyd.authoritative_company_rules)
    if today > aod:
        hyd_today = hydrate_advisor_knowledge(
            session,
            tenant_id=tenant_id,
            role=viewer_role,
            intent=target_resp.intent,
            as_of_date=today,
            engine_mode="deterministic",
            store_id=(scope.store_key if scope is not None else None),
            category=(scope.category if scope is not None else None),
            sku_id=(scope.sku if scope is not None else None),
            restricted_scope=restricted,
        )
        today_active_exc_refs = {
            it.source_ref
            for it in hyd_today.authoritative_company_rules
            if it.kind == "process_exception" and it.source_ref
        }
        # 动作豁免交付时必须在当前真实业务日（today）与账日（aod）同时有效，
        # 已过复核截止日的特例一律剥离
        auth_rules = [
            it
            for it in auth_rules
            if it.kind != "process_exception" or (it.source_ref in today_active_exc_refs)
        ]
        disp_items = [
            it
            for it in disp_items
            if it.kind != "process_exception" or (it.source_ref in today_active_exc_refs)
        ]
        seen_refs = {it.source_ref for it in auth_rules if it.source_ref}
        for it in hyd_today.authoritative_company_rules:
            if it.kind == "company_rule" and (not it.source_ref or it.source_ref not in seen_refs):
                auth_rules.append(it)
                if it.source_ref:
                    seen_refs.add(it.source_ref)
    return tuple(disp_items), tuple(auth_rules)


def lookup_cloud_advisor_cache(
    session: Session,
    *,
    tenant_id: str,
    user_id: str,
    auth_method: str,
    data_scope_hash: str,
    waiver_flag: bool,
    signal_hash: str,
    requested_tier: Literal["standard", "expert"],
    cloud_content_epoch: str,
    data_import_epoch: str,
    viewer_role: str | None = None,
    local_draft: AdvisorChatResponse | None = None,
) -> tuple[AdvisorChatResponse, Literal["standard", "expert"]] | None:
    """严格在 evaluate_cloud_advisor_eligibility() 通过后执行：
    standard 探 [standard, expert]，expert 仅探 [expert]。
    """
    probe_order: tuple[Literal["standard", "expert"], ...] = (
        ("standard", "expert") if requested_tier == "standard" else ("expert",)
    )
    for tier in probe_order:
        ckey = compute_cloud_cache_key(
            tenant_id=tenant_id,
            user_id=user_id,
            auth_method=auth_method,
            data_scope_hash=data_scope_hash,
            waiver_flag=waiver_flag,
            signal_hash=signal_hash,
            actual_tier=tier,
            cloud_content_epoch=cloud_content_epoch,
        )
        row = (
            session.execute(
                text(
                    "SELECT response_json, actual_tier, data_import_epoch, cloud_content_epoch "
                    "FROM sys_cloud_advisor_cache "
                    "WHERE cache_key = :k AND tenant_id = :tid AND user_id = :uid "
                    "  AND expires_at > now() LIMIT 1"
                ),
                {"k": ckey, "tid": tenant_id, "uid": user_id},
            )
            .mappings()
            .first()
        )
        if row is None:
            continue
        if str(row["data_import_epoch"] or "") != str(data_import_epoch or ""):
            continue
        if str(row["cloud_content_epoch"] or "") != str(cloud_content_epoch or ""):
            continue
        raw_resp = row["response_json"]
        if isinstance(raw_resp, str):
            raw_resp = json.loads(raw_resp)
        if not isinstance(raw_resp, dict):
            continue
        try:
            cached = AdvisorChatResponse.model_validate(raw_resp)
        except Exception:
            continue
        src_lbl = "专家团" if tier == "expert" else "资深专家"
        reused = cached.model_copy(
            update={
                "cloud_credits_charged": 0,
                "cloud_cache_hit": True,
                "cloud_actual_tier": tier,
                "cloud_model_tier": "",
                "cloud_citations": _strip_public_citations(cached.cloud_citations),
                "route_decision": "cache_hit",
                "cloud_cta": None,
                "judgment_context": [
                    it for it in cached.judgment_context if it.kind != "industry_framing"
                ],
                "disclosure": (f"同账期秒回（{src_lbl}）· 所有数值均由本机台账确定性核算"),
            }
        )
        eff_role = str(viewer_role or reused.role or "boss")
        disp_items, auth_rules = _rehydrate_delivery_rules(
            session,
            tenant_id=tenant_id,
            viewer_role=eff_role,
            target_resp=(local_draft if local_draft is not None else reused),
        )
        final_cached = finalize_advisor_response_for_delivery(
            reused,
            viewer_role=eff_role,
            effective_role=str(reused.role or eff_role),
            authoritative_company_rules=auth_rules,
            refreshed_display_items=disp_items,
            fallback_draft=local_draft,
            require_verified_evidence=True,
            is_cache_hit=True,
        )
        return final_cached, tier
    return None


def store_cloud_advisor_cache(
    session: Session,
    *,
    tenant_id: str,
    user_id: str,
    auth_method: str,
    data_scope_hash: str,
    waiver_flag: bool,
    signal_hash: str,
    actual_tier: str,
    cloud_content_epoch: str,
    data_import_epoch: str,
    response_obj: AdvisorChatResponse,
) -> bool:
    """仅写 standard / expert 缓存（严禁写 economy 容灾结果！）；失效时间取本地自然日 23:59:59。"""
    if actual_tier not in ("standard", "expert"):
        return False
    tier_lit: Literal["standard", "expert"] = "expert" if actual_tier == "expert" else "standard"
    ckey = compute_cloud_cache_key(
        tenant_id=tenant_id,
        user_id=user_id,
        auth_method=auth_method,
        data_scope_hash=data_scope_hash,
        waiver_flag=waiver_flag,
        signal_hash=signal_hash,
        actual_tier=tier_lit,
        cloud_content_epoch=cloud_content_epoch,
    )
    exp_dt = _local_day_end_utc()
    payload_str = json.dumps(response_obj.model_dump(mode="json"), ensure_ascii=False)
    session.execute(
        text(
            "INSERT INTO sys_cloud_advisor_cache("
            "cache_key, tenant_id, user_id, auth_method, data_scope_hash, waiver_flag, "
            "signal_hash, actual_tier, cloud_content_epoch, render_schema_ver, "
            "data_import_epoch, response_json, expires_at"
            ") VALUES(:k, :tid, :uid, :am, :dsh, :wf, :sh, :tier, :cce, :rsv, "
            ":die, CAST(:rj AS jsonb), :exp) "
            "ON CONFLICT(cache_key) DO UPDATE SET "
            "  data_import_epoch = EXCLUDED.data_import_epoch, "
            "  response_json = EXCLUDED.response_json, "
            "  expires_at = EXCLUDED.expires_at, "
            "  created_at = now()"
        ),
        {
            "k": ckey,
            "tid": tenant_id,
            "uid": user_id,
            "am": auth_method,
            "dsh": data_scope_hash,
            "wf": bool(waiver_flag),
            "sh": signal_hash,
            "tier": tier_lit,
            "cce": cloud_content_epoch,
            "rsv": CACHE_RENDER_SCHEMA_VER,
            "die": data_import_epoch,
            "rj": payload_str,
            "exp": exp_dt,
        },
    )
    return True


def invalidate_cloud_advisor_cache(
    session: Session,
    *,
    tenant_id: str,
    user_id: str | None = None,
) -> int:
    """授权撤回 / 改角色 / 停用用户 / 隐私授权变更时同事务清缓存（受限 SECURITY DEFINER）。"""
    val = session.execute(
        text("SELECT public.fn_invalidate_advisor_cache(CAST(:tid AS text), CAST(:uid AS text))"),
        {"tid": tenant_id, "uid": user_id},
    ).scalar_one_or_none()
    return int(val or 0)


# ==============================================================================
# 五、6 条件硬门禁 + 遗留敏感意图本地拦截 + 封闭枚举信号包构造
# ==============================================================================


def resolve_live_tariffs(
    wallet: dict[str, Any] | None, cfg: CloudAdvisorConfigRow | None = None
) -> dict[str, int]:
    """从北京服务端返回的钱包费率解析可按阶段热调节的单价（缺省时安全回退已同步或默认单价）。"""
    if cfg is not None:
        pol = resolve_live_billing_policy(wallet, cfg)
        return {"standard": int(pol["standard"]), "expert": int(pol["expert"])}
    std = _DEFAULT_TARIFF_STANDARD
    exp = _DEFAULT_TARIFF_EXPERT
    if isinstance(wallet, dict):
        raw_t = wallet.get("tariff")
        if isinstance(raw_t, dict):
            raw_std = raw_t.get("standard")
            raw_exp = raw_t.get("expert")
            if isinstance(raw_std, int) and not isinstance(raw_std, bool) and raw_std > 0:
                std = raw_std
            if isinstance(raw_exp, int) and not isinstance(raw_exp, bool) and raw_exp > 0:
                exp = raw_exp
    return {"standard": std, "expert": exp}


def resolve_live_billing_policy(
    wallet: dict[str, Any] | None, cfg: CloudAdvisorConfigRow | None = None
) -> dict[str, Any]:
    """解析完整动态资费、阶段封顶、版本号、内容纪元与服务端能力协商（零前端硬编码）。"""
    base_t = (cfg.last_cloud_tariff if cfg is not None else {}) or {}
    std = int(base_t.get("standard") or _DEFAULT_TARIFF_STANDARD)
    exp = int(base_t.get("expert") or _DEFAULT_TARIFF_EXPERT)
    base_eco = base_t.get("economy")
    base_cap = base_t.get("per_user_daily_auto_standard_cap")
    eco = int(_DEFAULT_TARIFF_ECONOMY if base_eco is None else base_eco)
    auto_cap = int(_DEFAULT_DAILY_AUTO_STANDARD_CAP if base_cap is None else base_cap)
    cfg_ver = max(1, int(cfg.last_cloud_config_version if cfg is not None else 1))
    content_epoch = str(cfg.last_cloud_content_epoch if cfg is not None else "")
    caps: dict[str, Any] = dict(cfg.last_cloud_capabilities) if cfg is not None else {}

    if isinstance(wallet, dict):
        raw_t = wallet.get("tariff")
        if isinstance(raw_t, dict):
            raw_std = raw_t.get("standard")
            raw_exp = raw_t.get("expert")
            raw_eco = raw_t.get("economy")
            raw_cap = raw_t.get("per_user_daily_auto_standard_cap")
            if isinstance(raw_std, int) and not isinstance(raw_std, bool) and raw_std > 0:
                std = int(raw_std)
            if isinstance(raw_exp, int) and not isinstance(raw_exp, bool) and raw_exp > 0:
                exp = int(raw_exp)
            if isinstance(raw_eco, int) and not isinstance(raw_eco, bool) and raw_eco >= 0:
                eco = int(raw_eco)
            if isinstance(raw_cap, int) and not isinstance(raw_cap, bool) and raw_cap >= 0:
                auto_cap = int(raw_cap)
        raw_pol = wallet.get("policy")
        if isinstance(raw_pol, dict):
            raw_pol_cap = raw_pol.get("per_user_daily_auto_standard_cap")
            if (
                isinstance(raw_pol_cap, int)
                and not isinstance(raw_pol_cap, bool)
                and raw_pol_cap >= 0
            ):
                auto_cap = int(raw_pol_cap)
        raw_cv = wallet.get("config_version")
        if isinstance(raw_cv, int) and not isinstance(raw_cv, bool) and raw_cv >= 1:
            cfg_ver = int(raw_cv)
        raw_ce = wallet.get("cloud_content_epoch")
        if isinstance(raw_ce, str) and raw_ce.strip():
            content_epoch = raw_ce.strip()
        raw_caps = wallet.get("capabilities")
        if isinstance(raw_caps, dict):
            caps = dict(raw_caps)

    return {
        "standard": std,
        "expert": exp,
        "economy": eco,
        "per_user_daily_auto_standard_cap": auto_cap,
        "config_version": cfg_ver,
        "cloud_content_epoch": content_epoch or f"v0:c{cfg_ver}",
        "capabilities": caps,
    }


def cache_wallet_metadata_in_memory(tenant_id: str, wallet: dict[str, Any] | None) -> None:
    if not isinstance(wallet, dict):
        return
    with _WALLET_META_LOCK:
        _WALLET_META_CACHE[tenant_id] = (time.monotonic(), dict(wallet))


def invalidate_wallet_metadata_cache(tenant_id: str) -> None:
    """激活、充值或作业结账后立即清理进程内钱包缓存，防止 /status 返回过期余额。"""
    with _WALLET_META_LOCK:
        _WALLET_META_CACHE.pop(tenant_id, None)


def get_cached_wallet_metadata(
    tenant_id: str, *, max_age_seconds: float = 30.0
) -> dict[str, Any] | None:
    with _WALLET_META_LOCK:
        entry = _WALLET_META_CACHE.get(tenant_id)
        if entry is None:
            return None
        ts, data = entry
        if (time.monotonic() - ts) > max_age_seconds:
            return None
        return dict(data)


def sync_cloud_wallet_metadata(
    session: Session,
    *,
    tenant_id: str,
    wallet: dict[str, Any] | None,
) -> None:
    """将服务端最新价目表/版本号/内容纪元持久化至本地配置表（仅老板/管理员写事务生效，失败静默忽略）。"""
    if not isinstance(wallet, dict):
        return
    cache_wallet_metadata_in_memory(tenant_id, wallet)
    pol = resolve_live_billing_policy(wallet)
    tariff_json = json.dumps(
        {
            "standard": pol["standard"],
            "expert": pol["expert"],
            "economy": pol["economy"],
            "per_user_daily_auto_standard_cap": pol["per_user_daily_auto_standard_cap"],
        },
        ensure_ascii=False,
    )
    caps_json = json.dumps(pol["capabilities"], ensure_ascii=False)
    with contextlib.suppress(Exception):
        session.execute(
            text(
                "UPDATE sys_cloud_advisor_config "
                "SET last_cloud_config_version = :cv, "
                "    last_cloud_content_epoch = :ce, "
                "    last_cloud_tariff_json = CAST(:tj AS jsonb), "
                "    last_cloud_capabilities_json = CAST(:cj AS jsonb) "
                "WHERE tenant_id = :tid"
            ),
            {
                "tid": tenant_id,
                "cv": int(pol["config_version"]),
                "ce": str(pol["cloud_content_epoch"]),
                "tj": tariff_json,
                "cj": caps_json,
            },
        )


def evaluate_cloud_advisor_eligibility(
    *,
    viewer: ViewerContext,
    authenticated_role: str,
    lens_switched: bool,
    cfg: CloudAdvisorConfigRow,
    mode: Literal["standard", "expert"],
    daily_used: int,
    intent: str,
    tariff_standard: int | None = None,
    tariff_expert: int | None = None,
    config_dir: Path | None = None,
) -> tuple[bool, str, str]:
    """6 条件云端门禁 + 租户 V2 零出网锁 + _LOCAL_ONLY_INTENTS 预检。"""
    if viewer.is_demo:
        return False, "demo_forbidden", "演示模式下严禁调用云端专家智囊团，仅执行本机演示推理"
    if viewer.read_only_token or viewer.auth_method != "session":
        return (
            False,
            "session_required",
            "云端专家智囊团仅限啄客AI 对话窗口登录会话使用，不开放给外部 API/WorkBuddy",
        )
    if lens_switched:
        return (
            False,
            "lens_switched_forbidden",
            "切换角色视角体验时已自动关闭云端外发，仅显示本机台账结果",
        )
    zero_locked, _zero_reason = _is_egress_locked(viewer.tenant_id, config_dir)
    cfg_tid = str(getattr(cfg, "tenant_id", "") or "")
    if not zero_locked and cfg_tid and cfg_tid != viewer.tenant_id:
        zero_locked, _zero_reason = _is_egress_locked(cfg_tid, config_dir)
    if zero_locked:
        return (
            False,
            "zero_egress",
            "当前处于严格本地断网/纯本地零外传锁定模式，仅使用本机确定性台账分析",
        )
    if not cfg.cloud_enabled or not cfg.instance_id or not cfg.cloud_base_url:
        return False, "not_activated", "尚未激活专家智囊团 AI 参谋"
    if authenticated_role not in cfg.allowed_roles or viewer.role not in cfg.allowed_roles:
        return (
            False,
            "role_not_allowed",
            "当前岗位未被授权调用云端专家智囊团（默认仅老板/管理员可用）",
        )
    if intent in ai_advisor._LOCAL_ONLY_INTENTS and not cfg.cloud_sensitive_signal_waiver:
        return (
            False,
            "local_only_intent_blocked",
            "该问题涉及毛利/成本/效期或核心底线指标，按默认隐私规则仅在本机台账直查（0 外发）；"
            "如需云端专家结合脱敏趋势给建议，请由老板在设置中显式开启敏感信号脱敏外发授权。",
        )
    eff_std = (
        tariff_standard
        if isinstance(tariff_standard, int) and tariff_standard > 0
        else _DEFAULT_TARIFF_STANDARD
    )
    eff_exp = (
        tariff_expert
        if isinstance(tariff_expert, int) and tariff_expert > 0
        else _DEFAULT_TARIFF_EXPERT
    )
    need_credits = eff_exp if mode == "expert" else eff_std
    if (
        cfg.per_user_daily_credit_cap > 0
        and (daily_used + need_credits) > cfg.per_user_daily_credit_cap
    ):
        return (
            False,
            "daily_cap_exceeded",
            "今日个人云端分析已达每日上限，已自动切换本机台账直查",
        )
    return True, "ok", ""


def _infer_direction_and_band(text_val: str) -> tuple[str, str]:
    s = str(text_val or "")
    # 1) 优先解析带显式正负号的变化幅度（如 -12.5%、-1.8pct），避免把无符号绝对比率误判为上涨
    m_signed = re.search(r"([+-]\d+(?:\.\d+)?)\s*(%|pct|pp|个点|百分点)", s, flags=re.IGNORECASE)
    if m_signed:
        num = float(m_signed.group(1))
        unit = m_signed.group(2).lower()
        flat_eps = 0.2 if unit in {"pct", "pp", "个点", "百分点"} else 1.0
        if num > flat_eps:
            direction = "up"
        elif num < -flat_eps:
            direction = "down"
        else:
            direction = "flat"
        a = abs(num)
        if unit in {"pct", "pp", "个点", "百分点"}:
            band = (
                "extreme"
                if a >= 8
                else ("sharp" if a >= 4 else ("moderate" if a >= 1.5 else "mild"))
            )
        else:
            band = (
                "extreme"
                if a >= 30
                else ("sharp" if a >= 15 else ("moderate" if a >= 5 else "mild"))
            )
        return direction, band
    # 2) 无显式符号时，依据明确趋势动词判定方向（并可选提取幅度）
    m_unsigned_pct = re.search(r"(\d+(?:\.\d+)?)\s*%", s)
    down_words = (
        "下滑",
        "下降",
        "减少",
        "亏损",
        "跌",
        "流失",
        "滞销",
        "逾期",
        "缺货",
        "承压",
        "走弱",
    )
    if any(w in s for w in down_words):
        a = float(m_unsigned_pct.group(1)) if m_unsigned_pct else 8.0
        band = (
            "extreme" if a >= 30 else ("sharp" if a >= 15 else ("moderate" if a >= 5 else "mild"))
        )
        return "down", band
    if any(w in s for w in ("上涨", "增长", "提升", "增加", "改善", "攀升", "回升")):
        a = float(m_unsigned_pct.group(1)) if m_unsigned_pct else 8.0
        band = (
            "extreme" if a >= 30 else ("sharp" if a >= 15 else ("moderate" if a >= 5 else "mild"))
        )
        return "up", band
    return "neutral", "normal"


def _metric_label_to_code(label: str, *, value: str = "", sub: str = "") -> str:
    """历史草稿的有限兼容。新草稿一律使用 SQL 产生的 signal。"""
    if not value or "待核" in value:
        return ""
    if "净销售" in label or label == "销售额同比":
        if "同比" in label or "同比" in sub:
            return "revenue_yoy"
        if "环比" in label or "环比" in sub:
            return "revenue_mom"
    if label == "期间费用" and "费销比" in sub:
        return "expense_sales_ratio"
    if "%" not in value:
        return ""
    return {
        "销退率": "return_rate",
        "前台毛利率": "gross_margin_rate",
        "逾期应收占比": "ar_overdue_ratio",
        "沉默/流失门店占比": "store_churn_rate",
        "活跃门店占比": "store_active_rate",
        "返利覆盖率": "rebate_coverage_ratio",
    }.get(label, "")


def _infer_metric_signal(metric: AdvisorMetric, mcode: str) -> tuple[str, str]:
    """绝对水平不是趋势；颜色、标题、金额变动一律不得参与比率方向投票。"""
    signal = metric.signal
    if signal is None:
        if mcode in {"revenue_mom", "revenue_yoy"}:
            return _infer_direction_and_band(metric.sub)
        return "neutral", "normal"
    if signal.delta is None:
        return "neutral", "normal"
    change = signal.delta
    if change == 0:
        return "flat", "normal"
    thresholds = (30, 15, 5) if signal.denominator == "baseline_net_sales" else (8, 4, 1.5)
    size = abs(change)
    band = (
        "extreme"
        if size >= thresholds[0]
        else "sharp"
        if size >= thresholds[1]
        else "moderate"
        if size >= thresholds[2]
        else "mild"
    )
    return ("up" if change > 0 else "down"), band


def _format_clean_local_fact(metric: AdvisorMetric) -> str:
    """生成精炼无重复金额的本机回填事实短语（彻底消除 52.18万，¥521,817.16 双份冗余）。"""
    lbl = str(metric.label or "").strip()
    val = str(metric.value or "").strip()
    sub = str(metric.sub or "").strip()
    if not sub:
        return f"{lbl} {val}".strip()
    # 若 sub 只是同一金额的元单位精确展开（如 value='52.18万' 且 sub='¥521,817.16'），不再重复拼两份
    sub_pure_money = bool(re.fullmatch(r"-?[¥￥]\d[\d,]*(?:\.\d+)?", sub))
    if sub_pure_money and ("万" in val or "亿" in val or "¥" in val or "￥" in val):
        return f"{lbl} {val}".strip()
    return f"{lbl} {val}（{sub}）".strip()


def _opaque_owner_user_id(tenant_id: str, user_id: str) -> str:
    """将公司内部 user_id 单向哈希为不含 PII 的租户内用户标识，用于云端跨用户隔离。"""
    digest = hashlib.sha256(f"{tenant_id}\x1f{user_id}".encode("utf-8")).hexdigest()[:24]
    return f"u_{digest}"


def cloud_signal_metrics(draft: AdvisorChatResponse) -> list[tuple[AdvisorMetric, str]]:
    """路由与报文共用同一组可用指标。无指标时本地回答，不发送空诊断。"""
    accepted: list[tuple[AdvisorMetric, str]] = []
    for m in draft.metrics[:12]:
        if m.signal is not None:
            mcode: str = m.signal.code
        elif draft.query_scope is None:
            mcode = _metric_label_to_code(m.label, value=m.value, sub=m.sub)
        else:
            continue
        # 协议暂不接收费销比，也不为未知指标伪造营收环比。
        if not mcode or mcode == "expense_sales_ratio":
            continue
        accepted.append((m, mcode))
    return accepted


def build_cloud_signal_bundle(
    *,
    local_draft: AdvisorChatResponse,
    viewer_role: str,
    mode: Literal["standard", "expert"],
    req_id: str | None = None,
    protocol_version: str = "1",
    expected_config_version: int | None = None,
    owner_user_id: str = "",
    trigger_source: str = "",
    client_js_build: str = "",
    followup_focus: str = "",
) -> tuple[dict[str, Any], X25519PrivateKey, dict[str, str], dict[str, str]]:
    """将本机确定性草稿压榨为封闭枚举 ZhuokeCloudSignalPacket v1/v2（零金额、零真名）。"""
    x_priv = X25519PrivateKey.generate()
    x_pub_b64 = base64.b64encode(x_priv.public_key().public_bytes_raw()).decode("ascii")
    base_topics, goal = _INTENT_TO_TOPICS.get(
        local_draft.intent, (["sales_drop", "sku_mix"], "diagnose_root_cause")
    )
    topics = list(base_topics)
    role_bucket = (
        "boss" if viewer_role == "boss" else ("admin" if viewer_role == "admin" else "manager")
    )
    clean_followup = (
        str(followup_focus or "").strip()
        if str(followup_focus or "").strip() in ALLOWED_FOLLOWUP_FOCUSES
        else ""
    )

    signal_facts: list[dict[str, str]] = []
    local_fact_map: dict[str, str] = {}
    local_entity_map: dict[str, str] = {}

    # 随机洗牌匿名实体槽位（防止位置推断客户/品类/商品排名）
    rng = secrets.SystemRandom()
    token_pools: dict[str, list[str]] = {
        "STORE": [f"STORE_{ch}" for ch in "ABCDEFGHJKLMNPQRST"],
        "CAT": [f"CAT_{ch}" for ch in "ABCDEFGHJKLMNPQRST"],
        "SKU": [f"SKU_{i}" for i in range(1, 21)],
        "REP": [f"REP_{ch}" for ch in "ABCDEFGHJKLMNPQRST"],
    }
    for pool in token_pools.values():
        rng.shuffle(pool)
    pool_idx: dict[str, int] = dict.fromkeys(token_pools, 0)

    entity_key_to_tok: dict[tuple[str, str], str] = {}

    def _alloc_entity(kind: str, real_name: str) -> str:
        norm_name = real_name[:40]
        dedup_key = (kind, norm_name)
        if dedup_key in entity_key_to_tok:
            return entity_key_to_tok[dedup_key]
        pool = token_pools.get(kind) or token_pools["STORE"]
        idx = pool_idx.get(kind, 0)
        if idx >= len(pool):
            return ""
        tok = pool[idx]
        pool_idx[kind] = idx + 1
        local_entity_map[tok] = norm_name
        entity_key_to_tok[dedup_key] = tok
        return tok

    deteriorate_votes = 0
    improve_votes = 0
    abnormal_topics: list[tuple[int, str]] = []
    band_weight = {"extreme": 4, "sharp": 3, "moderate": 2, "mild": 1, "high": 3, "low": 2}

    for m, mcode in cloud_signal_metrics(local_draft):
        slot = f"F{len(signal_facts) + 1}"
        direction, band = _infer_metric_signal(m, mcode)

        # 绝对水平触线可调整关注主题，不得据此把风险水平渲染为趋势变化。
        if m.signal and m.signal.high_risk and (topic := _METRIC_CODE_TO_PRIMARY_TOPIC.get(mcode)):
            abnormal_topics.append((3, topic))
        # 按指标正负属性统计经营恶化 vs 改善（退货/逾期/流失上升 = 恶化！）
        if mcode in _NEGATIVE_RISK_METRICS:
            if direction == "up":
                deteriorate_votes += 1
                tp = _METRIC_CODE_TO_PRIMARY_TOPIC.get(mcode)
                if tp:
                    abnormal_topics.append((band_weight.get(band, 1), tp))
            elif direction == "down":
                improve_votes += 1
        else:
            if direction == "down":
                deteriorate_votes += 1
                tp = _METRIC_CODE_TO_PRIMARY_TOPIC.get(mcode)
                if tp:
                    abnormal_topics.append((band_weight.get(band, 1), tp))
            elif direction == "up":
                improve_votes += 1

        fact: dict[str, str] = {
            "slot": slot,
            "metric_code": mcode,
            "direction": direction,
            "magnitude_band": band,
        }
        # 只有筛选后的实际实体才能约束相应指标，禁止从无关的要点中借用名称。
        scope = local_draft.query_scope
        entity = m.signal.entity if m.signal else None
        if not entity and scope and (scope.sku or scope.category):
            entity = ("SKU", scope.sku) if scope.sku else ("CAT", scope.category or "")
        if entity and (etok := _alloc_entity(*entity)):
            fact["entity_token"] = etok
        signal_facts.append(fact)
        local_fact_map[slot] = _format_clean_local_fact(m)

    # 对全盘体检与综合预警，依据真实检出的最严重病灶动态置顶 topic_codes（最多 3 个）
    if (
        local_draft.intent in {"business_health_diagnosis", "overview", "alerts"}
        and abnormal_topics
    ):
        abnormal_topics.sort(key=lambda x: -x[0])
        dyn_topics: list[str] = []
        for _, tp in abnormal_topics:
            if tp not in dyn_topics:
                dyn_topics.append(tp)
        for tp in topics:
            if tp not in dyn_topics:
                dyn_topics.append(tp)
        topics = dyn_topics[:3]

    if deteriorate_votes > improve_votes:
        posture = "declining"
    elif improve_votes > deteriorate_votes:
        posture = "growing"
    elif improve_votes > 0 and deteriorate_votes > 0:
        posture = "volatile"
    else:
        posture = "stable" if any(f["direction"] == "flat" for f in signal_facts) else "unknown"

    proto = "2" if str(protocol_version) == "2" else "1"
    packet: dict[str, Any] = {
        "schema_version": proto,
        # 至少 128 位密码学随机数 req_id（防跨用户碰撞）
        "req_id": req_id or f"zkreq_{secrets.token_hex(16)}",
        "mode": mode,
        "client_x25519_pubkey_b64": x_pub_b64,
        "caller_role_bucket": role_bucket,
        "topic_codes": topics[:3],
        "decision_goal": goal,
        "followup_focus": clean_followup,
        "business_posture": posture,
        "industry_profile": "fmcg_comprehensive",
        "signal_facts": signal_facts,
    }
    if proto == "2":
        packet["expected_config_version"] = max(1, int(expected_config_version or 1))
        if owner_user_id:
            packet["owner_user_id"] = owner_user_id
        packet["trigger_source"] = trigger_source or "user_confirmed"
        packet["client_app_version"] = str(_APP_VERSION)
        # 严格透传前端 JS 填写的 client_js_build，本地后端绝不代填
        packet["client_js_build"] = str(client_js_build or "").strip()

    # 外发前硬校验：序列化报文绝不含任何敏感财务词或货币符号
    wire_str = json.dumps(packet, ensure_ascii=False)
    if (
        ai_advisor._OUTBOUND_FORBIDDEN_WORDS_RE.search(wire_str)
        or "¥" in wire_str
        or "￥" in wire_str
    ):
        raise CloudAdvisorError("outbound_packet_tainted", "脱敏信号包复检异常，已中止外发", 500)

    return packet, x_priv, local_fact_map, local_entity_map


# ==============================================================================
# 六、云端 Ed25519 签名通信客户端（激活 / 提交 / 轮询 / 钱包 / 充值码核销）
# ==============================================================================


def _signed_headers(
    tenant_id: str,
    *,
    instance_id: str,
    method: str,
    path: str,
    raw_body: bytes,
    config_dir: Path | None = None,
) -> dict[str, str]:
    priv, _, _ = ensure_local_ed25519_keypair(_ed25519_key_path(tenant_id, config_dir))
    ts = int(time.time())
    nonce = secrets.token_hex(16)
    sig_b64 = sign_canonical_request(
        priv,
        method=method,
        path=path,
        raw_body=raw_body,
        timestamp=ts,
        nonce=nonce,
    )
    return {
        "X-SMB-Instance-Id": instance_id,
        "X-SMB-Timestamp": str(ts),
        "X-SMB-Nonce": nonce,
        "X-SMB-Signature": sig_b64,
    }


def activate_cloud_advisor(
    session: Session,
    *,
    tenant_id: str,
    actor_user_id: str,
    activation_code: str,
    cloud_base_url: str,
    consent_accepted: bool,
    display_label: str = "啄客AI 企业客户端",
    config_dir: Path | None = None,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """用激活码 + 本机 Ed25519 私钥持有证明向云端激活并持久化配置。"""
    if not consent_accepted:
        raise CloudAdvisorError("consent_required", "请先阅读并勾选脱敏信号外发透明知情确认", 400)
    norm_code = re.sub(r"[\s-]+", "", str(activation_code or "").strip()).upper()
    if len(norm_code) < 16 or not re.fullmatch(r"[A-Z0-9]{16,64}", norm_code):
        raise CloudAdvisorError("invalid_activation_code", "激活码格式不正确，请核对后重试", 400)
    locked, reason = _is_egress_locked(tenant_id, config_dir)
    if locked:
        raise CloudAdvisorError(
            "zero_egress_blocked",
            reason or "当前处于严格本地零外传锁定模式，禁止云端激活",
            403,
        )

    priv, pub_b64, fp = ensure_local_ed25519_keypair(_ed25519_key_path(tenant_id, config_dir))
    c_hash = hashlib.sha256(norm_code.encode("utf-8")).hexdigest()
    ts = str(int(time.time()))
    proof_msg = f"{ts}\nACTIVATE\n{c_hash}\n{pub_b64}".encode("utf-8")
    proof_sig_b64 = base64.b64encode(priv.sign(proof_msg)).decode("ascii")

    client, norm_base, _, owned = _make_pinned_client(
        cloud_base_url,
        timeout=12.0,
        allowed_hosts=get_allowed_cloud_hosts(),
        http_client=http_client,
        tenant_id=tenant_id,
        config_dir=config_dir,
    )
    try:
        resp = client.post(
            f"{norm_base}/v1/ext/zhuoke/activate",
            json={
                "activation_code": norm_code,
                "client_ed25519_pubkey_b64": pub_b64,
                "proof_timestamp": ts,
                "proof_signature_b64": proof_sig_b64,
                "display_label": display_label[:64],
            },
        )
    except CloudAdvisorError:
        raise
    except Exception as exc:
        raise CloudAdvisorError(
            "cloud_unreachable", f"连接云端专家服务失败：{type(exc).__name__}", 502
        ) from None
    finally:
        if owned:
            client.close()

    if resp.status_code >= 500:
        raise CloudAdvisorError(
            "cloud_unavailable", f"云端激活服务暂不可用（HTTP {resp.status_code}）", 502
        )
    if resp.status_code != 200:
        raise CloudAdvisorError(
            "activation_rejected", "激活码无效、已使用或已过期，请核对后重试", 400
        )
    data = _parse_json_dict(resp, code="activation_invalid_response", msg="云端激活响应格式异常")
    inst_id = str(data.get("instance_id") or "").strip()
    pid = str(data.get("principal_id") or "").strip()
    if not inst_id or not pid:
        raise CloudAdvisorError("activation_invalid_response", "云端返回激活凭据不完整", 502)

    session.execute(
        text(
            "INSERT INTO sys_cloud_advisor_config("
            "tenant_id, cloud_enabled, cloud_base_url, instance_id, principal_id, "
            "ed25519_pubkey_fingerprint, privacy_tier, consent_accepted_at, consent_accepted_by, "
            "activated_at, updated_by, updated_at"
            ") VALUES("
            ":tid, TRUE, :base, :inst, :pid, :fp, 'strict_ratio', "
            "now(), :actor, now(), :actor, now()"
            ") ON CONFLICT(tenant_id) DO UPDATE SET "
            "  cloud_enabled = TRUE, "
            "  cloud_base_url = EXCLUDED.cloud_base_url, "
            "  instance_id = EXCLUDED.instance_id, "
            "  principal_id = EXCLUDED.principal_id, "
            "  ed25519_pubkey_fingerprint = EXCLUDED.ed25519_pubkey_fingerprint, "
            "  consent_accepted_at = now(), "
            "  consent_accepted_by = EXCLUDED.consent_accepted_by, "
            "  activated_at = now(), "
            "  updated_by = EXCLUDED.updated_by, "
            "  updated_at = now()"
        ),
        {
            "tid": tenant_id,
            "base": norm_base,
            "inst": inst_id,
            "pid": pid,
            "fp": fp,
            "actor": actor_user_id,
        },
    )
    invalidate_wallet_metadata_cache(tenant_id)
    return {
        "activated": True,
        "instance_id": inst_id,
        "balance_credits": max(0, _safe_int(data.get("balance_credits"), 0)),
        "delivery_ttl_seconds": max(
            60, _safe_int(data.get("delivery_ttl_seconds"), ADVISOR_DELIVERY_TTL_SECONDS)
        ),
    }


def fetch_cloud_wallet(
    cfg: CloudAdvisorConfigRow,
    *,
    config_dir: Path | None = None,
    http_client: httpx.Client | None = None,
    timeout: float = 6.0,
) -> dict[str, Any] | None:
    if not (cfg.cloud_enabled and cfg.cloud_base_url and cfg.instance_id):
        return None
    if _is_egress_locked(cfg.tenant_id, config_dir)[0]:
        return None
    path = "/v1/ext/zhuoke/wallet"
    hdrs = _signed_headers(
        cfg.tenant_id,
        instance_id=cfg.instance_id,
        method="GET",
        path=path,
        raw_body=b"",
        config_dir=config_dir,
    )
    try:
        client, norm_base, _, owned = _make_pinned_client(
            cfg.cloud_base_url,
            timeout=float(timeout),
            allowed_hosts=get_allowed_cloud_hosts(),
            http_client=http_client,
            tenant_id=cfg.tenant_id,
            config_dir=config_dir,
        )
        try:
            r = client.get(f"{norm_base}{path}", headers=hdrs)
            if r.status_code == 200:
                parsed = r.json()
                if isinstance(parsed, dict):
                    data = dict(parsed)
                    cache_wallet_metadata_in_memory(cfg.tenant_id, data)
                    return data
        finally:
            if owned:
                client.close()
    except Exception:
        logger.warning("查询云端积分钱包失败（不影响本机功能）")
    return None


def redeem_cloud_topup(
    cfg: CloudAdvisorConfigRow,
    *,
    topup_code: str,
    config_dir: Path | None = None,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    if not (cfg.cloud_enabled and cfg.cloud_base_url and cfg.instance_id):
        raise CloudAdvisorError("not_activated", "请先激活专家智囊团后再充值", 400)
    locked, reason = _is_egress_locked(cfg.tenant_id, config_dir)
    if locked:
        raise CloudAdvisorError(
            "zero_egress_blocked",
            reason or "当前处于严格本地零外传锁定模式，禁止云端充值",
            403,
        )
    raw = json.dumps({"topup_code": str(topup_code or "").strip()}, ensure_ascii=False).encode(
        "utf-8"
    )
    path = "/v1/ext/zhuoke/redeem"
    hdrs = _signed_headers(
        cfg.tenant_id,
        instance_id=cfg.instance_id,
        method="POST",
        path=path,
        raw_body=raw,
        config_dir=config_dir,
    )
    client, norm_base, _, owned = _make_pinned_client(
        cfg.cloud_base_url,
        timeout=10.0,
        allowed_hosts=get_allowed_cloud_hosts(),
        http_client=http_client,
        tenant_id=cfg.tenant_id,
        config_dir=config_dir,
    )
    try:
        r = client.post(
            f"{norm_base}{path}",
            content=raw,
            headers={**hdrs, "Content-Type": "application/json"},
        )
    except CloudAdvisorError:
        raise
    except Exception as exc:
        raise CloudAdvisorError(
            "cloud_unreachable", f"连接充值服务失败：{type(exc).__name__}", 502
        ) from None
    finally:
        if owned:
            client.close()
    if r.status_code >= 500:
        raise CloudAdvisorError(
            "cloud_unavailable", f"云端充值服务暂不可用（HTTP {r.status_code}）", 502
        )
    if r.status_code != 200:
        raise CloudAdvisorError("redeem_failed", "充值码无效、已使用或已过期", 400)
    res_data = _parse_json_dict(r, code="redeem_invalid_response", msg="云端充值响应格式异常")
    invalidate_wallet_metadata_cache(cfg.tenant_id)
    return res_data


def submit_cloud_advisor_job(
    session: Session,
    *,
    viewer: ViewerContext,
    cfg: CloudAdvisorConfigRow,
    local_draft: AdvisorChatResponse,
    mode: Literal["standard", "expert"],
    config_dir: Path | None = None,
    http_client: httpx.Client | None = None,
    req_id: str | None = None,
    protocol_version: str = "1",
    expected_config_version: int | None = None,
    trigger_source: str = "",
    client_js_build: str = "",
    data_scope_hash: str = "",
    signal_hash: str = "",
    cloud_content_epoch: str = "",
    data_import_epoch: str = "",
    reserved_auto_standard_credits: int = 0,
    reserved_admin_auto_expert_credits: int = 0,
    followup_focus: str = "",
    orig_filters: dict[str, str] | None = None,
    user_message: str = "",
) -> dict[str, Any]:
    """构造封闭信号包（v1/v2）→ 提交云端异步任务 → 落用户绑定 job_token 与 0600 X25519 解密私钥。"""
    locked, reason = _is_egress_locked(viewer.tenant_id, config_dir)
    cfg_tid = str(getattr(cfg, "tenant_id", "") or "")
    if not locked and cfg_tid and cfg_tid != viewer.tenant_id:
        locked, reason = _is_egress_locked(cfg_tid, config_dir)
    if locked:
        raise CloudAdvisorError(
            "zero_egress_blocked",
            reason or "当前处于严格本地零外传锁定模式，禁止提交云端任务",
            403,
        )
    opaque_uid = _opaque_owner_user_id(viewer.tenant_id, viewer.user_id)
    packet, x_priv, local_fact_map, local_entity_map = build_cloud_signal_bundle(
        local_draft=local_draft,
        viewer_role=viewer.role,
        mode=mode,
        req_id=req_id,
        protocol_version=protocol_version,
        expected_config_version=expected_config_version,
        owner_user_id=opaque_uid,
        trigger_source=trigger_source,
        client_js_build=client_js_build,
        followup_focus=followup_focus,
    )
    raw = json.dumps(packet, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    path = "/v1/ext/zhuoke/advisor-chat/jobs"
    hdrs = _signed_headers(
        cfg.tenant_id,
        instance_id=cfg.instance_id,
        method="POST",
        path=path,
        raw_body=raw,
        config_dir=config_dir,
    )
    client, norm_base, _, owned = _make_pinned_client(
        cfg.cloud_base_url,
        timeout=12.0,
        allowed_hosts=get_allowed_cloud_hosts(),
        http_client=http_client,
        tenant_id=cfg.tenant_id,
        config_dir=config_dir,
    )

    amb_req_id = str(packet.get("req_id") or "") or f"zkreq_{secrets.token_hex(8)}"
    eff_sig_seed = signal_hash or hashlib.sha256(raw).hexdigest()[:32]
    amb_sig = _ambiguous_submit_sig(eff_sig_seed, mode)
    eng = _extract_session_engine(session)
    rls_role = (
        "sales"
        if viewer.role == "sales"
        else (viewer.role if viewer.role in {"boss", "finance", "ops", "scm", "admin"} else "boss")
    )
    pre_tok_hash: str | None = None
    if eng is not None:
        with rls_session(viewer.tenant_id, viewer.user_id, rls_role, engine=eng) as claim_sess:
            claim_sess.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:lk))"),
                {"lk": f"zk1_sub:{viewer.tenant_id}:{viewer.user_id}:{amb_sig}"},
            )
            dup_cjid = claim_sess.scalar(
                text(
                    "SELECT cloud_job_id FROM sys_cloud_advisor_jobs "
                    "WHERE tenant_id = :tid AND owner_user_id = :uid "
                    "  AND mode = :mode AND status = 'running' "
                    "  AND created_at > now() - interval '300 seconds' "
                    "  AND (cloud_job_id LIKE :unk_pfx OR cloud_job_id LIKE :sub_pfx) "
                    "ORDER BY created_at DESC LIMIT 1"
                ),
                {
                    "tid": viewer.tenant_id,
                    "uid": viewer.user_id,
                    "mode": mode,
                    "unk_pfx": f"unknown:{amb_sig}:%",
                    "sub_pfx": f"submitting:{amb_sig}:%",
                },
            )
            if isinstance(dup_cjid, str) and ":" in dup_cjid:
                if owned:
                    client.close()
                dup_req = dup_cjid.split(":", 2)[2] if dup_cjid.count(":") >= 2 else "pending"
                raise CloudAdvisorError(
                    "cloud_submit_duplicate_inflight",
                    "上一笔同范围云端请求正在提交或受理待核，未重复提交",
                    504,
                    {"req_id": dup_req},
                )
            pre_tok_hash = hashlib.sha256(
                (
                    f"submitting:{viewer.tenant_id}:{viewer.user_id}:"
                    f"{amb_sig}:{secrets.token_hex(16)}"
                ).encode()
            ).hexdigest()
            pre_exp = datetime.now(UTC) + timedelta(seconds=_AMBIGUOUS_SUBMIT_TTL_SECONDS)
            claim_sess.execute(
                text(
                    "INSERT INTO sys_cloud_advisor_jobs("
                    "job_token_hash, tenant_id, owner_user_id, cloud_job_id, mode, status, "
                    "trigger_source, expires_at"
                    ") VALUES(:h, :tid, :uid, :cjid, :mode, 'running', :trig, :exp)"
                ),
                {
                    "h": pre_tok_hash,
                    "tid": viewer.tenant_id,
                    "uid": viewer.user_id,
                    "cjid": f"submitting:{amb_sig}:{amb_req_id}",
                    "mode": mode,
                    "trig": str(trigger_source or "")[:32],
                    "exp": pre_exp,
                },
            )

    def _cleanup_preclaimed_submit() -> None:
        nonlocal pre_tok_hash
        if eng is not None and pre_tok_hash:
            with (
                contextlib.suppress(Exception),
                rls_session(viewer.tenant_id, viewer.user_id, rls_role, engine=eng) as clean_sess,
            ):
                clean_sess.execute(
                    text(
                        "DELETE FROM sys_cloud_advisor_jobs "
                        "WHERE tenant_id = :tid AND owner_user_id = :uid AND job_token_hash = :h"
                    ),
                    {"tid": viewer.tenant_id, "uid": viewer.user_id, "h": pre_tok_hash},
                )
        pre_tok_hash = None

    def _persist_and_raise_unknown_submit(reason_label: str) -> None:
        nonlocal pre_tok_hash
        record_ambiguous_cloud_submit(
            tenant_id=viewer.tenant_id,
            user_id=viewer.user_id,
            signal_hash=eff_sig_seed,
            mode=mode,
            req_id=amb_req_id,
        )
        unk_exp = datetime.now(UTC) + timedelta(seconds=_AMBIGUOUS_SUBMIT_TTL_SECONDS)
        unk_cjid = f"unknown:{amb_sig}:{amb_req_id}"
        if eng is not None:
            with (
                contextlib.suppress(Exception),
                rls_session(viewer.tenant_id, viewer.user_id, rls_role, engine=eng) as unk_sess,
            ):
                updated_rows = 0
                if pre_tok_hash:
                    upd_res = unk_sess.execute(
                        text(
                            "UPDATE sys_cloud_advisor_jobs "
                            "SET cloud_job_id = :cjid, expires_at = :exp "
                            "WHERE tenant_id = :tid AND owner_user_id = :uid "
                            "  AND job_token_hash = :h "
                            "RETURNING 1"
                        ),
                        {
                            "cjid": unk_cjid,
                            "exp": unk_exp,
                            "tid": viewer.tenant_id,
                            "uid": viewer.user_id,
                            "h": pre_tok_hash,
                        },
                    )
                    updated_rows = 1 if upd_res.first() is not None else 0
                if updated_rows == 0:
                    unk_hash = hashlib.sha256(
                        (
                            f"unknown:{viewer.tenant_id}:{viewer.user_id}:"
                            f"{amb_sig}:{secrets.token_hex(16)}"
                        ).encode()
                    ).hexdigest()
                    unk_sess.execute(
                        text(
                            "INSERT INTO sys_cloud_advisor_jobs("
                            "job_token_hash, tenant_id, owner_user_id, cloud_job_id, mode, "
                            "status, trigger_source, expires_at"
                            ") VALUES(:h, :tid, :uid, :cjid, :mode, 'running', :trig, :exp)"
                        ),
                        {
                            "h": unk_hash,
                            "tid": viewer.tenant_id,
                            "uid": viewer.user_id,
                            "cjid": unk_cjid,
                            "mode": mode,
                            "trig": str(trigger_source or "")[:32],
                            "exp": unk_exp,
                        },
                    )
            pre_tok_hash = None
        elif _is_real_db_session(session):
            unk_hash = hashlib.sha256(
                f"unknown:{viewer.tenant_id}:{viewer.user_id}:{amb_sig}:{secrets.token_hex(16)}".encode()
            ).hexdigest()
            with contextlib.suppress(Exception):
                session.execute(
                    text(
                        "INSERT INTO sys_cloud_advisor_jobs("
                        "job_token_hash, tenant_id, owner_user_id, cloud_job_id, mode, status, "
                        "trigger_source, expires_at"
                        ") VALUES(:h, :tid, :uid, :cjid, :mode, 'running', :trig, :exp)"
                    ),
                    {
                        "h": unk_hash,
                        "tid": viewer.tenant_id,
                        "uid": viewer.user_id,
                        "cjid": unk_cjid,
                        "mode": mode,
                        "trig": str(trigger_source or "")[:32],
                        "exp": unk_exp,
                    },
                )
                session.commit()
        raise CloudAdvisorError(
            "cloud_submit_timeout_unknown",
            f"云端提交后连接中断或响应待核（{reason_label}），受理与费用状态待核"
            "（未重复提交，请以账户明细为准）",
            504,
            {"req_id": amb_req_id, "error_type": reason_label},
        )

    try:
        r = client.post(
            f"{norm_base}{path}",
            content=raw,
            headers={**hdrs, "Content-Type": "application/json"},
        )
    except CloudAdvisorError:
        _cleanup_preclaimed_submit()
        raise
    except (
        httpx.ConnectError,
        httpx.ConnectTimeout,
        httpx.PoolTimeout,
        httpx.UnsupportedProtocol,
        httpx.InvalidURL,
    ) as exc:
        _cleanup_preclaimed_submit()
        raise CloudAdvisorError(
            "cloud_unreachable", f"云端专家服务暂不可达：{type(exc).__name__}", 502
        ) from None
    except (
        httpx.TimeoutException,
        httpx.ReadError,
        httpx.WriteError,
        httpx.RemoteProtocolError,
        httpx.CloseError,
        httpx.DecodingError,
        httpx.TransportError,
    ) as exc:
        _persist_and_raise_unknown_submit(type(exc).__name__)
    except Exception as exc:
        _cleanup_preclaimed_submit()
        raise CloudAdvisorError(
            "cloud_unreachable", f"云端专家服务暂不可达：{type(exc).__name__}", 502
        ) from None
    finally:
        if owned:
            client.close()

    detail: dict[str, Any] = {}
    if r.headers.get("content-type", "").startswith("application/json"):
        with contextlib.suppress(Exception):
            parsed = r.json()
            if isinstance(parsed, dict):
                detail = parsed
    err_code = str(detail.get("code") or "")
    err_extra = detail.get("extra") if isinstance(detail.get("extra"), dict) else {}

    if r.status_code == 402:
        _cleanup_preclaimed_submit()
        raise CloudAdvisorError(
            "credits_exhausted",
            "专家智囊团积分已用完，您可以输入充值码继续使用，或免费切换接入自己的大模型。",
            402,
            detail,
        )
    if r.status_code == 409:
        _cleanup_preclaimed_submit()
        if err_code == "tariff_changed":
            raise CloudAdvisorError(
                "tariff_changed",
                "云端服务配置已更新，请重新确认专家档位后重试",
                409,
                err_extra or detail,
            )
        if err_code == "client_assets_stale":
            raise CloudAdvisorError(
                "client_assets_stale",
                "检测到旧版页面缓存，请刷新页面后重试",
                409,
                err_extra or detail,
            )
        raise CloudAdvisorError(
            err_code or "cloud_conflict",
            "请求状态已变更，请重新发起",
            409,
            err_extra or detail,
        )
    if r.status_code == 429:
        _cleanup_preclaimed_submit()
        if err_code == "team_expert_busy":
            raise CloudAdvisorError(
                "team_expert_busy",
                "公司当前已有同事在使用专家团会诊，可改请资深专家分析或先看本机数字",
                429,
                {},
            )
        if err_code == "expert_job_in_progress":
            raise CloudAdvisorError(
                "expert_job_in_progress",
                "你有一笔专家团会诊正在进行中，请等待该笔完成",
                429,
                err_extra,
            )
        if err_code == "user_fault_circuit_open":
            raise CloudAdvisorError(
                "user_fault_circuit_open",
                "今日云端异常触发安全保护，已为您直出本机账本数字",
                429,
                err_extra,
            )
        raise CloudAdvisorError(
            err_code or "cloud_busy",
            "云端专家通道繁忙或已达限频上限，请稍后再试",
            429,
            err_extra,
        )
    if r.status_code >= 500:
        _persist_and_raise_unknown_submit(f"HTTP_{r.status_code}")
    if r.status_code not in (200, 202):
        _cleanup_preclaimed_submit()
        raise CloudAdvisorError(
            "cloud_submit_failed", f"云端推理任务提交失败（HTTP {r.status_code}）", 502
        )

    try:
        resp_data = detail or _parse_json_dict(
            r, code="cloud_submit_invalid", msg="云端提交响应格式异常"
        )
    except CloudAdvisorError:
        _persist_and_raise_unknown_submit(f"HTTP_{r.status_code}_invalid_json")
    raw_job_id = resp_data.get("job_id")
    if (
        not isinstance(raw_job_id, str)
        or not _VALID_CLOUD_JOB_ID_RE.fullmatch(raw_job_id.strip())
        or raw_job_id.strip().startswith(("unknown:", "submitting:"))
    ):
        _persist_and_raise_unknown_submit(f"HTTP_{r.status_code}_invalid_job_id")
    assert isinstance(raw_job_id, str)
    cloud_job_id = raw_job_id.strip()

    job_token = secrets.token_urlsafe(32)
    tok_hash = hashlib.sha256(job_token.encode("utf-8")).hexdigest()
    exp_dt = datetime.now(UTC) + timedelta(seconds=ADVISOR_DELIVERY_TTL_SECONDS)

    updated_claim = 0
    if pre_tok_hash:
        upd_claim = session.execute(
            text(
                "UPDATE sys_cloud_advisor_jobs "
                "SET job_token_hash = :h, cloud_job_id = :cjid, expires_at = :exp "
                "WHERE tenant_id = :tid AND owner_user_id = :uid AND job_token_hash = :pre_h "
                "RETURNING 1"
            ),
            {
                "h": tok_hash,
                "cjid": cloud_job_id,
                "exp": exp_dt,
                "tid": viewer.tenant_id,
                "uid": viewer.user_id,
                "pre_h": pre_tok_hash,
            },
        )
        updated_claim = 1 if upd_claim.first() is not None else 0
    if updated_claim == 0:
        session.execute(
            text(
                "INSERT INTO sys_cloud_advisor_jobs("
                "job_token_hash, tenant_id, owner_user_id, cloud_job_id, mode, status, "
                "trigger_source, expires_at"
                ") VALUES(:h, :tid, :uid, :cjid, :mode, 'running', :trig, :exp)"
            ),
            {
                "h": tok_hash,
                "tid": viewer.tenant_id,
                "uid": viewer.user_id,
                "cjid": cloud_job_id,
                "mode": mode,
                "trig": str(trigger_source or "")[:32],
                "exp": exp_dt,
            },
        )
    local_ctx = _LocalJobContext(
        tenant_id=viewer.tenant_id,
        owner_user_id=viewer.user_id,
        job_token_hash=tok_hash,
        cloud_job_id=cloud_job_id,
        mode=mode,
        x25519_priv=x_priv,
        packet=packet,
        local_fact_map=local_fact_map,
        local_entity_map=local_entity_map,
        local_draft=local_draft,
        viewer_role=viewer.role,
        expires_at_epoch=exp_dt.timestamp(),
        principal_id=cfg.principal_id,
        auth_method=viewer.auth_method,
        data_scope_hash=data_scope_hash,
        waiver_flag=bool(cfg.cloud_sensitive_signal_waiver),
        signal_hash=signal_hash,
        cloud_content_epoch=cloud_content_epoch,
        data_import_epoch=data_import_epoch,
        trigger_source=trigger_source,
        reserved_auto_standard_credits=reserved_auto_standard_credits,
        reserved_admin_auto_expert_credits=reserved_admin_auto_expert_credits,
        orig_filters=(
            {
                str(k): str(v)
                for k, v in orig_filters.items()
                if k in {"period_start", "period_end", "as_of_date"}
                and v is not None
                and str(v) != ""
            }
            if isinstance(orig_filters, dict)
            else None
        ),
        user_message=str(user_message or "")[:200],
        config_dir=config_dir,
    )
    try:
        _save_ephemeral_x25519_key(viewer.tenant_id, tok_hash, x_priv, config_dir=config_dir)
        _save_ephemeral_job_context(local_ctx, config_dir=config_dir)
    except Exception:
        logger.warning(
            "持久化一次性 X25519 私钥失败（不影响内存态轮询，但重启后无法恢复）", exc_info=True
        )
    _JOB_CACHE.put(local_ctx)
    return {
        "job_token": job_token,
        "cloud_job_id": cloud_job_id,
        "status": str(resp_data.get("status") or "running"),
        "effective_mode": str(resp_data.get("effective_mode") or mode),
        "poll_after_ms": min(10_000, max(500, _safe_int(resp_data.get("poll_after_ms"), 1500))),
    }


def ack_cloud_advisor_job(
    cfg: CloudAdvisorConfigRow,
    *,
    cloud_job_id: str,
    config_dir: Path | None = None,
    http_client: httpx.Client | None = None,
) -> bool:
    """第 ③ 步：本地解密复检并完成明文持久化后向云端发 ACK，触发云端立即物理删除密文。"""
    if not (cfg.cloud_enabled and cfg.cloud_base_url and cfg.instance_id and cloud_job_id):
        return False
    if _is_egress_locked(cfg.tenant_id, config_dir)[0]:
        return False
    path = f"/v1/ext/zhuoke/advisor-chat/jobs/{cloud_job_id}/ack"
    raw = b"{}"
    hdrs = _signed_headers(
        cfg.tenant_id,
        instance_id=cfg.instance_id,
        method="POST",
        path=path,
        raw_body=raw,
        config_dir=config_dir,
    )
    try:
        client, norm_base, _, owned = _make_pinned_client(
            cfg.cloud_base_url,
            timeout=6.0,
            allowed_hosts=get_allowed_cloud_hosts(),
            http_client=http_client,
            tenant_id=cfg.tenant_id,
            config_dir=config_dir,
        )
        try:
            r = client.post(
                f"{norm_base}{path}",
                content=raw,
                headers={**hdrs, "Content-Type": "application/json"},
            )
            return r.status_code == 200
        finally:
            if owned:
                client.close()
    except Exception:
        logger.warning("发送云端结果收妥确认 ACK 失败（不影响已落库明文） job=%s", cloud_job_id)
        return False


_CLOUD_FAILED_MSG = "云端专家分析未能完成，已保留本机确定性台账结论（费用以账户明细为准）"


def _sanitize_job_ref(raw_id: Any) -> str:
    """过滤云端任务单号中的非字母数字字符并截断，防日志/提示文本注入。"""
    return re.sub(r"[^A-Za-z0-9_-]", "", str(raw_id or ""))[:48] or "N/A"


def _build_charge_fallback_hint(ctx: _LocalJobContext, auth_credits_charged: int) -> str:
    """生成客观准确的回退提示，脱敏任务单号且不在对话区暴露逐次积分数字。"""
    if auth_credits_charged <= 0:
        return "本次未产生费用"
    safe_job = _sanitize_job_ref(ctx.cloud_job_id)
    has_reserved = (
        ctx.reserved_auto_standard_credits > 0 or ctx.reserved_admin_auto_expert_credits > 0
    )
    refund_note = "已退还本机自动封顶占用，" if has_reserved else ""
    return f"已按账户明细结算（任务单号 {safe_job}，{refund_note}如有疑问可凭单号联系客服核对）"


def _decrypt_and_assemble_reply(
    *,
    ctx: _LocalJobContext,
    envelope: dict[str, Any],
    credits_charged: int,
    balance_credits: int,
) -> AdvisorChatResponse:
    """X25519 解密（支持 AAD v1/v2 强绑定）→ 本地纵深复检 → 确定性占位符回填 → 岗位与输出校验。"""
    try:
        server_pub = X25519PublicKey.from_public_bytes(
            base64.b64decode(
                str(envelope["ephemeral_server_pubkey_b64"]).encode("ascii"), validate=True
            )
        )
        shared = ctx.x25519_priv.exchange(server_pub)
        if hmac.compare_digest(shared, b"\x00" * 32):
            raise CloudAdvisorError("invalid_x25519_shared", "云端临时公钥非法", 502)
        aes_key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=HKDF_INFO).derive(
            shared
        )
        nonce = base64.b64decode(str(envelope["nonce_b64"]).encode("ascii"), validate=True)
        ct = base64.b64decode(str(envelope["ciphertext_b64"]).encode("ascii"), validate=True)
        aad_ver = "v2" if str(envelope.get("aad_version") or "v1") == "v2" else "v1"
        if str(ctx.packet.get("schema_version") or "1") == "2" and aad_ver != "v2":
            raise CloudAdvisorError("aad_downgrade_rejected", "v2 协议拒绝降级为 v1 AAD 解密", 502)
        if aad_ver == "v2":
            env_tier = str(envelope.get("actual_tier") or ctx.mode)
            raw_sc = (
                credits_charged
                if envelope.get("settled_credits") is None
                else envelope["settled_credits"]
            )
            if isinstance(raw_sc, bool):
                raise CloudAdvisorError("invalid_envelope_credits", "云端信封积分字段异常", 502)
            env_credits = int(raw_sc)
            aad = (
                f"zhuoke-v2:{ctx.cloud_job_id}:{ctx.principal_id}:{env_tier}:{env_credits}".encode(
                    "utf-8"
                )
            )
        else:
            aad = f"zhuoke-v1:{ctx.cloud_job_id}".encode("utf-8")
        clear = json.loads(AESGCM(aes_key).decrypt(nonce, ct, aad).decode("utf-8"))
    except (CloudAdvisorError, InvalidTag):
        raise
    except Exception as exc:
        raise CloudAdvisorError(
            "decrypt_failed", f"云端加密回包解密或解析失败：{type(exc).__name__}", 502
        ) from None
    if not isinstance(clear, dict) or not isinstance(clear.get("reply"), dict):
        raise CloudAdvisorError("decrypt_schema_invalid", "云端回包结构异常", 502)

    # Z-P1-12：v2 AAD 解密后强制校验明文 actual_tier / settled_credits 与外层认证信封完全一致
    if aad_ver == "v2":
        raw_clear_tier_check = (
            clear.get("actual_tier")
            if clear.get("actual_tier") is not None
            else clear.get("mode_executed")
        )
        if raw_clear_tier_check is not None and str(raw_clear_tier_check) != env_tier:
            raise CloudAdvisorError(
                "aad_plaintext_mismatch",
                "云端回包明文档位与信封认证档位不一致",
                502,
            )
        if "settled_credits" in clear and clear["settled_credits"] is not None:
            if isinstance(clear["settled_credits"], bool) or not isinstance(
                clear["settled_credits"], int
            ):
                raise CloudAdvisorError(
                    "aad_plaintext_mismatch",
                    "云端回包明文实扣分类型异常",
                    502,
                )
            if int(clear["settled_credits"]) != env_credits:
                raise CloudAdvisorError(
                    "aad_plaintext_mismatch",
                    "云端回包明文实扣分与信封认证实扣分不一致",
                    502,
                )

    # 前端展示档位与实扣分严格取自经 AAD 认证的明文载荷（白名单校验）
    raw_auth_tier = str(clear.get("actual_tier") or clear.get("mode_executed") or ctx.mode)
    auth_actual_tier = (
        raw_auth_tier if raw_auth_tier in {"standard", "expert", "economy"} else ctx.mode
    )
    raw_auth_credits = (
        clear["settled_credits"]
        if isinstance(clear.get("settled_credits"), int)
        and not isinstance(clear.get("settled_credits"), bool)
        else _safe_int(credits_charged, 0)
    )
    auth_credits_charged = max(0, raw_auth_credits)
    safe_balance_credits = max(0, _safe_int(balance_credits, 0))
    raw_trig = str(clear.get("trigger_source") or ctx.trigger_source or "")
    auth_trigger_source = re.sub(r"[^A-Za-z0-9_-]", "", raw_trig)[:32]

    reply_obj = clear["reply"]
    raw_consts = clear.get("signed_method_constants")
    method_consts_valid = True
    method_consts: dict[str, dict[str, str]] = {}
    if raw_consts is not None:
        if not isinstance(raw_consts, dict):
            method_consts_valid = False
        else:
            for mc_k, mc_v in raw_consts.items():
                if (
                    not isinstance(mc_k, str)
                    or not _METHOD_CONST_KEY_RE.fullmatch(mc_k)
                    or not isinstance(mc_v, dict)
                ):
                    method_consts_valid = False
                    break
                raw_lbl = mc_v.get("label")
                raw_val = mc_v.get("value")
                if not isinstance(raw_lbl, str):
                    method_consts_valid = False
                    break
                clean_lbl = unicodedata.normalize("NFKC", _strip_invisible_cf(raw_lbl)).strip()
                if (
                    not clean_lbl
                    or len(clean_lbl) > 32
                    or not _validate_cloud_or_byok_prose([clean_lbl], set(), allow_digits=False)
                ):
                    method_consts_valid = False
                    break
                if isinstance(raw_val, bool) or not isinstance(raw_val, (str, int, float)):
                    method_consts_valid = False
                    break
                if isinstance(raw_val, float) and not math.isfinite(raw_val):
                    method_consts_valid = False
                    break
                clean_val = unicodedata.normalize("NFKC", _strip_invisible_cf(str(raw_val))).strip()
                if (
                    not clean_val
                    or len(clean_val) > 32
                    or not _METHOD_CONST_VALUE_RE.fullmatch(clean_val)
                ):
                    method_consts_valid = False
                    break
                method_consts[mc_k] = {"label": clean_lbl, "value": clean_val}
        if not method_consts_valid:
            method_consts = {}
    signal_facts_list: list[dict[str, Any]] = list(ctx.packet.get("signal_facts") or [])
    fact_dir_map = {f["slot"]: f["direction"] for f in signal_facts_list}
    unknown_posture = str(ctx.packet.get("business_posture") or "") == "unknown"
    allowed_ph = (
        set(ctx.local_fact_map.keys())
        | set(ctx.local_entity_map.keys())
        | set(method_consts.keys())
    )

    conflict_rules = any(it.conflict_flag for it in ctx.local_draft.judgment_context)
    fact_refs = _FACT_SLOT_REF_RE
    claim_slots: set[str] = set()
    _redundant_fact_prefix_re = re.compile(
        r"(?:营收同比|营收环比|销售额同比|毛利率口径|前台毛利率|毛利率|销退率|退货率|"
        r"返利覆盖率|返利率|费销比|费用率|期间费用|"
        r"应收逾期占比|逾期应收占比|逾期率|赊销占比|沉默流失率|门店流失率|门店活跃率|铺货率|库存周转|滞销占比)"
        r"[\s：:]*(\{\{F\d+\}\})"
    )

    def _strip_redundant_fact_prefix(raw_in: str) -> str:
        norm_in = unicodedata.normalize("NFKC", _strip_invisible_cf(str(raw_in or "")))
        return _redundant_fact_prefix_re.sub(
            lambda mm: (
                mm.group(1)
                if (
                    mm.group(1)[2:-2] in ctx.local_fact_map
                    and re.match(
                        r"^[\u4e00-\u9fff]{2,}",
                        str(ctx.local_fact_map.get(mm.group(1)[2:-2]) or ""),
                    )
                )
                else mm.group(0)
            ),
            norm_in,
        )

    def _facts_match(text: str, slot: str = "", *, is_action_field: bool = False) -> bool:
        return _verify_signal_slot_clause(
            _strip_redundant_fact_prefix(text),
            signal_facts=signal_facts_list,
            slot=slot,
            claim_slots=(None if slot else claim_slots),
            is_action_field=is_action_field,
            local_entity_map=ctx.local_entity_map,
        )

    # 本地纵深复检（R4 P2-B + R8 P1-1）：禁裸数字/代号/Cf，占位符、followups、常量与引用摘要全校验
    def _local_defense_ok() -> bool:
        if not method_consts_valid:
            return False
        raw_hl = reply_obj.get("headline")
        if raw_hl is not None and not isinstance(raw_hl, str):
            return False
        prose_parts: list[str] = [raw_hl or ""]
        raw_claims = reply_obj.get("diagnosis_claims")
        if raw_claims is not None and not isinstance(raw_claims, list):
            return False
        for cl in raw_claims or []:
            if not isinstance(cl, dict):
                return False
            sl = str(cl.get("fact_slot") or "")
            sd = str(cl.get("stated_direction") or "")
            if sl not in fact_dir_map or sd != fact_dir_map[sl]:
                return False
            stmt = cl.get("statement")
            # WO-49 K07：实数诊断存在时论断必须可追溯——陈述不得为空且必须引用自身槽位，
            # 阻断「声明 F1 下降、正文却渲染 F2 事实」的错绑
            if not isinstance(stmt, str) or not _facts_match(stmt, sl):
                return False
            claim_slots.add(sl)
            prose_parts.append(stmt)
        raw_roots = reply_obj.get("root_causes")
        if raw_roots is not None and (
            not isinstance(raw_roots, list) or any(not isinstance(x, str) for x in raw_roots)
        ):
            return False
        prose_parts.extend(raw_roots or [])
        raw_actions = reply_obj.get("action_plan")
        if raw_actions is not None and not isinstance(raw_actions, list):
            return False
        for act in raw_actions or []:
            if not isinstance(act, dict):
                return False
            a_txt = act.get("action")
            e_txt = act.get("expected_effect")
            if (a_txt is not None and not isinstance(a_txt, str)) or (
                e_txt is not None and not isinstance(e_txt, str)
            ):
                return False
            prose_parts.append(a_txt or "")
            prose_parts.append(e_txt or "")
        raw_warns = reply_obj.get("risk_warnings")
        if raw_warns is not None and (
            not isinstance(raw_warns, list) or any(not isinstance(x, str) for x in raw_warns)
        ):
            return False
        prose_parts.extend(raw_warns or [])
        raw_followups = reply_obj.get("followups")
        if raw_followups is not None and not isinstance(raw_followups, list):
            return False
        for fu in raw_followups or []:
            if not isinstance(fu, dict):
                return False
            fu_lbl = fu.get("label")
            if fu_lbl is not None and not isinstance(fu_lbl, str):
                return False
            prose_parts.append(fu_lbl or "")
        if not _facts_match(raw_hl or "") or any(
            not _facts_match(root) for root in raw_roots or []
        ):
            return False
        for act in raw_actions or []:
            if not isinstance(act, dict):
                return False
            if not _facts_match(
                str(act.get("action") or ""), is_action_field=True
            ) or not _facts_match(str(act.get("expected_effect") or ""), is_action_field=True):
                return False
        if any(not _facts_match(str(warn or "")) for warn in raw_warns or []):
            return False
        if (_local_draft_has_active_risk(ctx.local_draft) or unknown_posture) and any(
            isinstance(part, str)
            and part
            and (
                ai_advisor._FALSE_ALL_CLEAR_RE.search(
                    unicodedata.normalize("NFKC", _strip_invisible_cf(part))
                )
                or (
                    unknown_posture
                    and _UNKNOWN_FALSE_SAFE_RE.search(
                        unicodedata.normalize("NFKC", _strip_invisible_cf(part))
                    )
                )
            )
            for part in prose_parts
        ):
            return False
        # 建议可描述期望目标，引用的事实仍必须来自诊断论断。
        for part in prose_parts:
            normalized = unicodedata.normalize("NFKC", _strip_invisible_cf(part))
            if not claim_slots.issuperset(fact_refs.findall(normalized)):
                return False
        if not _validate_cloud_or_byok_prose(prose_parts, allowed_ph, allow_digits=False):
            return False

        raw_cites = clear.get("citations_summary")
        if raw_cites is not None:
            if not isinstance(raw_cites, dict):
                return False
            cite_texts: list[str] = []
            raw_exps = raw_cites.get("expert_labels")
            if raw_exps is not None:
                if not isinstance(raw_exps, list) or any(not isinstance(x, str) for x in raw_exps):
                    return False
                cite_texts.extend(raw_exps)
            raw_skill_name = raw_cites.get("skill_display_name")
            if raw_skill_name is not None:
                if not isinstance(raw_skill_name, str):
                    return False
                cite_texts.append(raw_skill_name)
            if cite_texts and not _validate_cloud_or_byok_prose(
                cite_texts, set(), allow_digits=False
            ):
                return False
        return True

    if not _local_defense_ok():
        logger.warning(
            "云端参谋本地纵深复检未通过，安全回退至本机确定性草稿 job=%s", ctx.cloud_job_id
        )
        charge_hint = _build_charge_fallback_hint(ctx, auth_credits_charged)
        return ctx.local_draft.model_copy(
            update={
                "cloud_credits_charged": auth_credits_charged,
                "cloud_balance_credits": safe_balance_credits,
                "cloud_actual_tier": auth_actual_tier,
                "cloud_trigger_source": auth_trigger_source,
                "disclosure": (
                    f"{ctx.local_draft.disclosure} · 云端复检未通过，"
                    f"已自动回退本机确定性结论（{charge_hint}）"
                ).strip(" ·"),
            }
        )

    def _fill(s: str) -> str:
        # P0-4 防病句：当云端在 {{Fx}} 前面自写指标类型前缀且本地 fact 已自带指标名时，剥离重复前缀
        raw_s = _strip_redundant_fact_prefix(str(s or ""))

        def _repl(match: re.Match[str]) -> str:
            tok = match.group(1)
            if tok in ctx.local_fact_map:
                return ctx.local_fact_map[tok]
            if tok in ctx.local_entity_map:
                return ctx.local_entity_map[tok]
            if tok in method_consts and isinstance(method_consts[tok], dict):
                mc = method_consts[tok]
                return f"{mc.get('label', tok)}（参考值：{mc.get('value', '')}）"
            return ""

        return _PLACEHOLDER_RE.sub(_repl, raw_s).strip()

    headline = _fill(str(reply_obj.get("headline") or ""))
    claim_lines = [
        _fill(str(c.get("statement") or ""))
        for c in (reply_obj.get("diagnosis_claims") or [])
        if isinstance(c, dict)
    ]
    root_lines = [
        f"【根因分析】{_fill(str(x))}"
        for x in (reply_obj.get("root_causes") or [])
        if str(x).strip()
    ]
    action_lines = [
        (
            f"【优先动作】{_fill(str(a.get('action') or ''))}"
            f"（预期：{_fill(str(a.get('expected_effect') or ''))}）"
        )
        for a in (reply_obj.get("action_plan") or [])
        if isinstance(a, dict)
    ]
    warn_lines = [
        f"【边界提示】{_fill(str(w))}"
        for w in (reply_obj.get("risk_warnings") or [])
        if str(w).strip()
    ]
    # P1-2：保留本机账本证据（三因子毛利拆解、口径提醒、分部/客户明细），不被云端覆盖丢弃
    local_evidence_lines = [
        (b if b.startswith(("【", "[")) else f"【本机核验】{b}")
        for b in list(ctx.local_draft.bullets)[:4]
        if str(b or "").strip()
    ]
    cloud_bullets = [*root_lines, *action_lines, *warn_lines]
    merged_bullets = (
        [*cloud_bullets[:8], *local_evidence_lines[:4]]
        if cloud_bullets
        else list(ctx.local_draft.bullets)
    )

    # P1-1 修复：接通云端 followups → 前端可点击多轮聚焦追问芯片
    cloud_suggestions: list[AdvisorSuggestion] = []
    for fu in (reply_obj.get("followups") or [])[:3]:
        if not isinstance(fu, dict):
            continue
        fu_lbl = _fill(str(fu.get("label") or "")).strip()[:40]
        fu_foc = str(fu.get("followup_focus") or "").strip()
        if fu_lbl and fu_foc in (ALLOWED_FOLLOWUP_FOCUSES - {""}):
            cloud_suggestions.append(
                AdvisorSuggestion(
                    label=fu_lbl,
                    prompt=fu_lbl,
                    intent=ctx.local_draft.intent,
                    followup_focus=fu_foc,
                )
            )
    merged_suggestions = (
        [*cloud_suggestions, *list(ctx.local_draft.suggestions)][:4]
        if cloud_suggestions
        else list(ctx.local_draft.suggestions)
    )

    # 有效交付门：空回包（reply={}）或纯空白正文/无行动要点严禁标为 cloud_expert_verified
    if not (headline or claim_lines or cloud_bullets):
        logger.warning(
            "云端回包缺少有效分析正文与行动建议（空回包），安全回退至本机确定性草稿 job=%s",
            ctx.cloud_job_id,
        )
        charge_hint = _build_charge_fallback_hint(ctx, auth_credits_charged)
        return ctx.local_draft.model_copy(
            update={
                "engine_mode": "deterministic",
                "cloud_credits_charged": auth_credits_charged,
                "cloud_balance_credits": safe_balance_credits,
                "cloud_actual_tier": auth_actual_tier,
                "cloud_trigger_source": auth_trigger_source,
                "disclosure": (
                    f"{ctx.local_draft.disclosure} · 云端未返回有效分析内容，"
                    f"已自动回退本机确定性结论（{charge_hint}）"
                ).strip(" ·"),
            }
        )

    reply_text = "\n".join([x for x in [headline, *claim_lines] if x]) or ctx.local_draft.reply

    if not _verify_assembled_prose_grounding(
        [
            headline,
            *claim_lines,
            *root_lines,
            *action_lines,
            *warn_lines,
            *(s.label for s in cloud_suggestions),
        ],
        local_draft=ctx.local_draft,
        local_entity_map=ctx.local_entity_map,
    ):
        logger.warning(
            "云端参谋主体/因果/回冲事实复核未通过，安全回退至本机确定性草稿 job=%s",
            ctx.cloud_job_id,
        )
        charge_hint = _build_charge_fallback_hint(ctx, auth_credits_charged)
        return ctx.local_draft.model_copy(
            update={
                "engine_mode": "deterministic",
                "cloud_credits_charged": auth_credits_charged,
                "cloud_balance_credits": safe_balance_credits,
                "cloud_actual_tier": auth_actual_tier,
                "cloud_trigger_source": auth_trigger_source,
                "disclosure": (
                    f"{ctx.local_draft.disclosure} · 云端复检未通过，"
                    f"已自动回退本机确定性结论（{charge_hint}）"
                ).strip(" ·"),
            }
        )

    raw_cites = clear.get("citations_summary")
    cites: dict[str, Any] = raw_cites if isinstance(raw_cites, dict) else {}
    # 正式版界面仅保留公司自有判断依据，绝不把行业方法论框架/专家技能卡片暴露到对话底部
    kb_items = [it for it in ctx.local_draft.judgment_context if it.kind != "industry_framing"]

    # P0-2：公网/前端 HTTP 响应不暴露底层模型标识、专家标签或闭源技能名，仅保留脱敏计数
    degraded = str(clear.get("degraded_mode") or "")
    safe_cites = _strip_public_citations(cites)
    tier_lbl = (
        "专家团"
        if auth_actual_tier == "expert"
        else ("专家" if auth_actual_tier == "economy" else "资深专家")
    )
    disc_parts = [
        f"新经销{tier_lbl}结合本机脱敏信号分析",
        "所有业务数值均由本机账本确定性回填，脱敏过程零原单外传",
    ]
    # WO-49 K08：本机存在红线冲突规矩时，云端结论必须在披露层显式提醒（出口门复核依据）
    if conflict_rules:
        disc_parts.append("注意：本机发现公司规则冲突，请先核对下方规则依据")
    if degraded:
        disc_parts.append("提示：已自动切换专家档位完成分析")

    anchored_metrics: list[AdvisorMetric] = []
    for m_it in ctx.local_draft.metrics:
        if m_it.signal is None and m_it.sub:
            m_pct = re.search(
                r"(?:环比|同比|较上期|比上期|较上月)\s*([+-]?\d+(?:\.\d+)?)%",
                str(m_it.sub),
            )
            if m_pct:
                anchored_metrics.append(
                    m_it.model_copy(
                        update={
                            "signal": AdvisorSignal(
                                code="revenue_mom",
                                denominator="baseline_net_sales",
                                delta=Decimal(m_pct.group(1)),
                            )
                        }
                    )
                )
                continue
        anchored_metrics.append(m_it)

    assembled = ctx.local_draft.model_copy(
        update={
            "engine_mode": "cloud_expert_verified",
            "reply": reply_text,
            "metrics": anchored_metrics,
            "bullets": merged_bullets[:12],
            "suggestions": merged_suggestions,
            "judgment_context": kb_items,
            "disclosure": " · ".join(disc_parts),
            "cloud_credits_charged": auth_credits_charged,
            "cloud_balance_credits": safe_balance_credits,
            "cloud_model_tier": "",
            "cloud_citations": safe_cites,
            "cloud_actual_tier": auth_actual_tier,
            "cloud_trigger_source": auth_trigger_source,
            "cloud_cache_hit": False,
        }
    )

    # 岗位敏感词与统一输出复检（若违反岗位隔离则安全退回本地草稿并诚实披露）
    try:
        ai_advisor._assert_response_text_clean(assembled, ctx.viewer_role)
        verify_advisor_output(
            assembled,
            viewer_role=ctx.viewer_role,
            effective_role=ctx.viewer_role,
            authoritative_company_rules=getattr(
                ctx.local_draft, "_authoritative_company_rules", None
            ),
        )
    except Exception:
        logger.warning("云端组装响应未通过岗位/输出复检，自动回退本地确定性草稿")
        charge_hint = _build_charge_fallback_hint(ctx, auth_credits_charged)
        return ctx.local_draft.model_copy(
            update={
                "cloud_credits_charged": auth_credits_charged,
                "cloud_balance_credits": safe_balance_credits,
                "cloud_actual_tier": auth_actual_tier,
                "cloud_trigger_source": auth_trigger_source,
                "disclosure": (
                    ctx.local_draft.disclosure
                    + " · 云端响应未通过岗位/输出安全复检，"
                    + f"已自动回退本机确定性结论（{charge_hint}）"
                ).strip(" ·"),
            }
        )
    return assembled


def finalize_cloud_advisor_job_delivery(
    cfg: CloudAdvisorConfigRow,
    *,
    tenant_id: str,
    owner_user_id: str,
    tok_hash: str,
    cloud_job_id: str,
    config_dir: Path | None = None,
    http_client: httpx.Client | None = None,
) -> bool:
    """事务提交后的第 ③ 步（发 ACK）与第 ④ 步（擦除临时私钥与恢复上下文）。"""
    acked = ack_cloud_advisor_job(
        cfg, cloud_job_id=cloud_job_id, config_dir=config_dir, http_client=http_client
    )
    _erase_ephemeral_x25519_key(tenant_id, tok_hash, config_dir=config_dir)
    _JOB_CACHE.remove(tenant_id, owner_user_id, tok_hash)
    return acked


def _verify_job_role_and_scope(
    session: Session,
    *,
    viewer: ViewerContext,
    cfg: CloudAdvisorConfigRow,
    expected_role: str | None,
    query_scope_obj: Any,
) -> None:
    """核验取回/恢复请求与原任务在岗位授权、当前角色与门店可见范围上完全一致。"""
    if viewer.is_demo or viewer.read_only_token or viewer.auth_method != "session":
        raise CloudAdvisorError("job_not_found", "任务不存在", 404)
    if viewer.role == "sales" or viewer.role not in cfg.allowed_roles:
        raise CloudAdvisorError("role_not_allowed", "当前岗位无权取回云端专家任务", 403)
    if expected_role and str(expected_role).strip() != str(viewer.role).strip():
        raise CloudAdvisorError("role_changed", "当前岗位已变更，原任务结果不可跨岗位取回", 403)
    store_key = ""
    as_of_val: date | None = None
    if isinstance(query_scope_obj, dict):
        store_key = str(query_scope_obj.get("store_key") or "").strip()
        raw_aod = query_scope_obj.get("as_of_date")
        if isinstance(raw_aod, date):
            as_of_val = raw_aod
        elif isinstance(raw_aod, str) and raw_aod:
            with contextlib.suppress(ValueError):
                as_of_val = date.fromisoformat(raw_aod[:10])
    elif query_scope_obj is not None:
        store_key = str(getattr(query_scope_obj, "store_key", None) or "").strip()
        raw_aod2 = getattr(query_scope_obj, "as_of_date", None)
        if isinstance(raw_aod2, date):
            as_of_val = raw_aod2
    if store_key:
        eff_aod = as_of_val or date.today()
        vis = session.execute(
            text(
                """
                SELECT 1
                FROM v_canonical_customers v
                WHERE v.tenant_id = :t
                  AND v.canonical_key = :sk
                  AND (
                      current_setting('app.role', true)
                          IN ('boss','finance','ops','scm','admin')
                      OR EXISTS (
                          SELECT 1 FROM std_assignments a
                          WHERE a.tenant_id = v.tenant_id
                            AND a.customer_id = v.customer_id
                            AND TRIM(a.rep_user_id)
                                = TRIM(current_setting('app.user_id', true))
                            AND (a.valid_from IS NULL OR a.valid_from <= CAST(:aod AS date))
                            AND (a.valid_to IS NULL OR a.valid_to >= CAST(:aod AS date))
                      )
                  )
                LIMIT 1
                """
            ),
            {"t": viewer.tenant_id, "sk": store_key, "aod": eff_aod},
        ).scalar()
        if vis is None:
            raise CloudAdvisorError(
                "scope_revoked",
                "当前账号对原查询门店的可见范围已变更，拒绝取回旧任务",
                403,
            )


def list_recoverable_cloud_advisor_jobs(
    session: Session,
    *,
    viewer: ViewerContext,
    cfg: CloudAdvisorConfigRow,
    config_dir: Path | None = None,
    cursor: str | None = None,
    limit: int = 5,
) -> dict[str, Any]:
    """按认证会话 `(tenant_id, user_id, role)` 枚举当前用户可恢复任务（支持 keyset 续页游标）。"""
    if (
        viewer.is_demo
        or viewer.read_only_token
        or viewer.auth_method != "session"
        or viewer.role == "sales"
        or viewer.role not in cfg.allowed_roles
    ):
        return {"items": [], "has_more": False, "next_cursor": None}

    eff_limit = max(1, min(int(limit or 5), 20))
    cur_dt: datetime | None = None
    cur_hash = ""
    raw_cur = str(cursor or "").strip()
    if raw_cur and "|" in raw_cur:
        c_ts_part, c_hash_part = raw_cur.split("|", 1)
        with contextlib.suppress(Exception):
            parsed_dt = datetime.fromisoformat(c_ts_part)
            cur_dt = parsed_dt if parsed_dt.tzinfo is not None else parsed_dt.replace(tzinfo=UTC)
            cur_hash = c_hash_part.strip()

    batch_size = max(200, eff_limit * 20)
    items: list[dict[str, Any]] = []
    item_cursors: list[str] = []
    has_more = False
    max_batches = 200
    hit_batch_cap_with_full_page = False

    for _batch_idx in range(max_batches):
        if cur_dt is not None and cur_hash:
            rows = (
                session.execute(
                    text(
                        "SELECT job_token_hash, cloud_job_id, mode, status, actual_tier, "
                        "settled_credits, result_payload_json, acked_at, expires_at, created_at "
                        "FROM sys_cloud_advisor_jobs "
                        "WHERE tenant_id = :tid AND owner_user_id = :uid "
                        "  AND expires_at > now() AND status <> 'expired' "
                        "  AND cloud_job_id NOT LIKE 'unknown:%' "
                        "  AND cloud_job_id NOT LIKE 'submitting:%' "
                        "  AND (status = 'running' OR result_payload_json IS NULL "
                        "       OR COALESCE(result_payload_json->>'role', :vrole) = :vrole) "
                        "  AND (created_at < :cur_dt "
                        "       OR (created_at = :cur_dt AND job_token_hash < :cur_h)) "
                        "ORDER BY created_at DESC, job_token_hash DESC LIMIT :fcap"
                    ),
                    {
                        "tid": viewer.tenant_id,
                        "uid": viewer.user_id,
                        "vrole": viewer.role,
                        "cur_dt": cur_dt,
                        "cur_h": cur_hash,
                        "fcap": batch_size,
                    },
                )
                .mappings()
                .all()
            )
        else:
            rows = (
                session.execute(
                    text(
                        "SELECT job_token_hash, cloud_job_id, mode, status, actual_tier, "
                        "settled_credits, result_payload_json, acked_at, expires_at, created_at "
                        "FROM sys_cloud_advisor_jobs "
                        "WHERE tenant_id = :tid AND owner_user_id = :uid "
                        "  AND expires_at > now() AND status <> 'expired' "
                        "  AND cloud_job_id NOT LIKE 'unknown:%' "
                        "  AND cloud_job_id NOT LIKE 'submitting:%' "
                        "  AND (status = 'running' OR result_payload_json IS NULL "
                        "       OR COALESCE(result_payload_json->>'role', :vrole) = :vrole) "
                        "ORDER BY created_at DESC, job_token_hash DESC LIMIT :fcap"
                    ),
                    {
                        "tid": viewer.tenant_id,
                        "uid": viewer.user_id,
                        "vrole": viewer.role,
                        "fcap": batch_size,
                    },
                )
                .mappings()
                .all()
            )
        if not rows:
            break
        if _batch_idx == max_batches - 1 and len(rows) == batch_size:
            hit_batch_cap_with_full_page = True

        for row in rows:
            if len(items) >= eff_limit:
                # 确认至少还有一条同权限合法任务后才置 has_more=True
                tok_h_probe = str(row["job_token_hash"])
                st_probe = str(row["status"])
                if st_probe == "expired":
                    continue
                ctx_p = _JOB_CACHE.get(viewer.tenant_id, viewer.user_id, tok_h_probe)
                if ctx_p is None and st_probe == "running":
                    ctx_p = _load_ephemeral_job_context(
                        viewer.tenant_id, viewer.user_id, tok_h_probe, config_dir=config_dir
                    )
                stored_p: dict[str, Any] | None = None
                if row["result_payload_json"] is not None:
                    raw_p = row["result_payload_json"]
                    if isinstance(raw_p, str):
                        with contextlib.suppress(Exception):
                            raw_p = json.loads(raw_p)
                    if isinstance(raw_p, dict):
                        clean_raw_p = {k: v for k, v in raw_p.items() if k != "_orig_filters"}
                        stored_p = _sanitize_stored_response_dict(clean_raw_p)
                exp_role_p: str | None = (
                    ctx_p.viewer_role
                    if ctx_p is not None
                    else (str(stored_p.get("role")) if stored_p and stored_p.get("role") else None)
                )
                q_scope_p: Any = (
                    ctx_p.local_draft.query_scope
                    if ctx_p is not None
                    else (stored_p.get("query_scope") if stored_p else None)
                )
                try:
                    _verify_job_role_and_scope(
                        session,
                        viewer=viewer,
                        cfg=cfg,
                        expected_role=exp_role_p,
                        query_scope_obj=q_scope_p,
                    )
                except CloudAdvisorError:
                    continue
                if st_probe == "running" or (
                    st_probe in ("ready", "failed") and stored_p is not None
                ):
                    has_more = True
                    break
                continue

            tok_hash = str(row["job_token_hash"])
            st = str(row["status"])
            if st == "expired":
                continue
            ctx = _JOB_CACHE.get(viewer.tenant_id, viewer.user_id, tok_hash)
            if ctx is None and st == "running":
                ctx = _load_ephemeral_job_context(
                    viewer.tenant_id, viewer.user_id, tok_hash, config_dir=config_dir
                )
                if ctx is not None:
                    _JOB_CACHE.put(ctx)
            stored_obj: dict[str, Any] | None = None
            stored_orig_filters: dict[str, str] | None = (
                dict(ctx.orig_filters) if (ctx is not None and ctx.orig_filters) else None
            )
            if row["result_payload_json"] is not None:
                raw_rp = row["result_payload_json"]
                if isinstance(raw_rp, str):
                    with contextlib.suppress(Exception):
                        raw_rp = json.loads(raw_rp)
                if isinstance(raw_rp, dict):
                    raw_of = raw_rp.get("_orig_filters")
                    if isinstance(raw_of, dict):
                        stored_orig_filters = {
                            str(k): str(v)
                            for k, v in raw_of.items()
                            if k in {"period_start", "period_end", "as_of_date"}
                            and v is not None
                            and str(v) != ""
                        } or stored_orig_filters
                    clean_raw_rp = {k: v for k, v in raw_rp.items() if k != "_orig_filters"}
                    stored_obj = _sanitize_stored_response_dict(clean_raw_rp)

            exp_role: str | None = (
                ctx.viewer_role
                if ctx is not None
                else (
                    str(stored_obj.get("role")) if stored_obj and stored_obj.get("role") else None
                )
            )
            q_scope: Any = (
                ctx.local_draft.query_scope
                if ctx is not None
                else (stored_obj.get("query_scope") if stored_obj else None)
            )
            try:
                _verify_job_role_and_scope(
                    session,
                    viewer=viewer,
                    cfg=cfg,
                    expected_role=exp_role,
                    query_scope_obj=q_scope,
                )
            except CloudAdvisorError:
                continue

            rec_tok = issue_job_recovery_token(
                tenant_id=viewer.tenant_id,
                user_id=viewer.user_id,
                role=viewer.role,
                tok_hash=tok_hash,
                config_dir=config_dir,
            )
            cjid = str(row["cloud_job_id"])
            safe_job = _sanitize_job_ref(cjid)
            created_dt = row.get("created_at")
            created_ts = int(created_dt.timestamp()) if isinstance(created_dt, datetime) else None
            row_cur_token = ""
            if isinstance(created_dt, datetime):
                norm_dt = (
                    created_dt if created_dt.tzinfo is not None else created_dt.replace(tzinfo=UTC)
                ).astimezone(UTC)
                row_cur_token = f"{norm_dt.isoformat()}|{tok_hash}"
            added_this = False
            if st == "running":
                if ctx is None:
                    items.append(
                        {
                            "cloud_job_id": cjid,
                            "status": "expired",
                            "mode": str(row["mode"]),
                            "recovery_token": rec_tok,
                            "context_missing": True,
                            "created_at_ts": created_ts,
                            "message": (
                                f"检测到近期已受理任务（单号 {safe_job}），本机临时解密密钥已失效，"
                                "无法恢复云端回包；未自动重新购买，费用状态待核（请以账户明细为准）。"
                            ),
                        }
                    )
                    added_this = True
                else:
                    draft_dump = ctx.local_draft.model_copy(
                        update={
                            "engine_mode": "cloud_expert_pending",
                            "cloud_actual_tier": ctx.mode,
                            "cloud_job_id": cjid,
                        }
                    ).model_dump(mode="json")
                    items.append(
                        {
                            "cloud_job_id": cjid,
                            "status": "running",
                            "mode": str(row["mode"]),
                            "recovery_token": rec_tok,
                            "context_missing": False,
                            "created_at_ts": created_ts,
                            "local_draft": draft_dump,
                            **(
                                {"orig_filters": stored_orig_filters} if stored_orig_filters else {}
                            ),
                        }
                    )
                    added_this = True
            elif st in ("ready", "failed") and stored_obj is not None:
                settled_rec_sc = max(0, _safe_int(row.get("settled_credits"), 0))
                if st == "ready":
                    try:
                        parsed_rec = AdvisorChatResponse.model_validate(stored_obj)
                        disp_rec, auth_rec = _rehydrate_delivery_rules(
                            session,
                            tenant_id=viewer.tenant_id,
                            viewer_role=viewer.role,
                            target_resp=parsed_rec,
                        )
                        rec_hint = (
                            f"已按账户明细结算（任务单号 {safe_job}，如有疑问可凭单号联系客服核对）"
                            if settled_rec_sc > 0
                            else ""
                        )
                        final_rec = finalize_advisor_response_for_delivery(
                            parsed_rec,
                            viewer_role=viewer.role,
                            effective_role=str(parsed_rec.role or viewer.role),
                            authoritative_company_rules=auth_rec,
                            refreshed_display_items=disp_rec,
                            require_verified_evidence=True,
                            settled_credits=settled_rec_sc,
                            balance_credits=parsed_rec.cloud_balance_credits,
                            charge_disclosure_hint=rec_hint,
                        )
                        stored_obj = final_rec.model_dump(mode="json")
                    except Exception:
                        continue
                items.append(
                    {
                        "cloud_job_id": cjid,
                        "status": st,
                        "mode": str(row["mode"]),
                        "recovery_token": rec_tok,
                        "context_missing": False,
                        "created_at_ts": created_ts,
                        "acked": row.get("acked_at") is not None,
                        "response": stored_obj,
                        **({"orig_filters": stored_orig_filters} if stored_orig_filters else {}),
                    }
                )
                added_this = True
            if added_this and row_cur_token:
                item_cursors.append(row_cur_token)

        if has_more or len(rows) < batch_size:
            break
        last_row = rows[-1]
        last_dt = last_row.get("created_at")
        if not isinstance(last_dt, datetime):
            break
        cur_dt = (
            last_dt if last_dt.tzinfo is not None else last_dt.replace(tzinfo=UTC)
        ).astimezone(UTC)
        cur_hash = str(last_row["job_token_hash"])

    fallback_scan_cursor = (
        f"{cur_dt.isoformat()}|{cur_hash}" if (cur_dt is not None and cur_hash) else None
    )
    if hit_batch_cap_with_full_page and not has_more:
        has_more = True
    next_cursor = (
        item_cursors[-1]
        if (has_more and item_cursors)
        else (fallback_scan_cursor if has_more else None)
    )
    return {"items": items, "has_more": has_more, "next_cursor": next_cursor}


def poll_cloud_advisor_job(
    session: Session,
    *,
    viewer: ViewerContext,
    cfg: CloudAdvisorConfigRow,
    job_token: str,
    config_dir: Path | None = None,
    http_client: httpx.Client | None = None,
    defer_post_commit_ack: bool = False,
) -> dict[str, Any]:
    """按用户绑定 job_token（或短时恢复句柄 zkrec.*）轮询云端加密任务结果；
    严格顺序：①解密复检→②明文落库+缓存→③发ACK→④擦除私钥。
    """
    tok = str(job_token or "").strip()
    if tok.startswith(JOB_RECOVERY_TOKEN_PREFIX):
        tok_hash = verify_job_recovery_token(
            tenant_id=viewer.tenant_id,
            user_id=viewer.user_id,
            role=viewer.role,
            token=tok,
            config_dir=config_dir,
        )
    else:
        if len(tok) < 16 or len(tok) > 128:
            raise CloudAdvisorError("job_not_found", "任务不存在", 404)
        tok_hash = hashlib.sha256(tok.encode("utf-8")).hexdigest()

    locked, reason = _is_egress_locked(viewer.tenant_id, config_dir)
    cfg_tid = str(getattr(cfg, "tenant_id", "") or "")
    if not locked and cfg_tid and cfg_tid != viewer.tenant_id:
        locked, reason = _is_egress_locked(cfg_tid, config_dir)
    if locked:
        raise CloudAdvisorError(
            "zero_egress_blocked",
            reason or "当前处于严格本地零外传锁定模式，禁止轮询云端任务",
            403,
        )

    row = (
        session.execute(
            text(
                "SELECT cloud_job_id, mode, status, actual_tier, settled_credits, "
                "result_payload_json, expires_at, (expires_at <= now()) AS is_expired "
                "FROM sys_cloud_advisor_jobs "
                "WHERE job_token_hash = :h AND tenant_id = :tid AND owner_user_id = :uid LIMIT 1"
            ),
            {"h": tok_hash, "tid": viewer.tenant_id, "uid": viewer.user_id},
        )
        .mappings()
        .first()
    )
    if row is None or str(row["cloud_job_id"] or "").startswith(("unknown:", "submitting:")):
        raise CloudAdvisorError("job_not_found", "任务不存在", 404)
    if viewer.role == "sales" or viewer.role not in cfg.allowed_roles:
        raise CloudAdvisorError("role_not_allowed", "当前岗位无权取回云端专家任务", 403)

    row_status = str(row["status"])
    exp_dt_val = row.get("expires_at")
    row_is_expired = bool(row.get("is_expired"))
    if not row_is_expired and isinstance(exp_dt_val, datetime):
        exp_aware = exp_dt_val if exp_dt_val.tzinfo is not None else exp_dt_val.replace(tzinfo=UTC)
        row_is_expired = exp_aware <= datetime.now(UTC)
    if row_status == "expired" or row_is_expired:
        return {"status": "expired", "message": "云端分析结果已过 24 小时交付期，请重新发起提问"}

    # 已完成或已终态且仍在 24 小时交付期内的任务直接幂等返回
    # （即使云端密文已被 ACK 清理或私钥已擦除！）
    if row_status == "ready" and row["result_payload_json"] is not None:
        stored = row["result_payload_json"]
        if isinstance(stored, str):
            stored = json.loads(stored)
        if isinstance(stored, dict) and "_orig_filters" in stored:
            stored = {k: v for k, v in stored.items() if k != "_orig_filters"}
        clean_stored = _sanitize_stored_response_dict(stored)
        exp_stored_role = (
            (clean_stored or {}).get("role") if isinstance(clean_stored, dict) else None
        )
        _verify_job_role_and_scope(
            session,
            viewer=viewer,
            cfg=cfg,
            expected_role=exp_stored_role,
            query_scope_obj=(clean_stored or {}).get("query_scope")
            if isinstance(clean_stored, dict)
            else None,
        )
        settled_sc = max(0, _safe_int(row["settled_credits"], 0))
        bal_sc = max(0, _safe_int((clean_stored or {}).get("cloud_balance_credits"), 0))
        if isinstance(clean_stored, dict):
            parsed_stored = AdvisorChatResponse.model_validate(clean_stored)
            disp_items, auth_rules = _rehydrate_delivery_rules(
                session,
                tenant_id=viewer.tenant_id,
                viewer_role=viewer.role,
                target_resp=parsed_stored,
            )
            safe_ready_job = _sanitize_job_ref(row["cloud_job_id"])
            ready_charge_hint = (
                f"已按账户明细结算（任务单号 {safe_ready_job}，如有疑问可凭单号联系客服核对）"
                if settled_sc > 0
                else ""
            )
            final_stored = finalize_advisor_response_for_delivery(
                parsed_stored,
                viewer_role=viewer.role,
                effective_role=str(parsed_stored.role or viewer.role),
                authoritative_company_rules=auth_rules,
                refreshed_display_items=disp_items,
                require_verified_evidence=True,
                settled_credits=settled_sc,
                balance_credits=bal_sc,
                charge_disclosure_hint=ready_charge_hint,
            )
            clean_stored = final_stored.model_dump(mode="json")
        return {
            "status": "ready",
            "credits_charged": settled_sc,
            "actual_tier": str(row["actual_tier"] or row["mode"]),
            "balance_credits": bal_sc,
            "response": clean_stored,
        }
    if row_status == "expired":
        return {"status": "expired", "message": "云端分析结果已过 24 小时交付期，请重新发起提问"}
    if row_status == "failed":
        stored_fail = row["result_payload_json"]
        if isinstance(stored_fail, str):
            stored_fail = json.loads(stored_fail)
        if isinstance(stored_fail, dict) and "_orig_filters" in stored_fail:
            stored_fail = {k: v for k, v in stored_fail.items() if k != "_orig_filters"}
        if isinstance(stored_fail, dict):
            _verify_job_role_and_scope(
                session,
                viewer=viewer,
                cfg=cfg,
                expected_role=stored_fail.get("role"),
                query_scope_obj=stored_fail.get("query_scope"),
            )
        return {
            "status": "failed",
            "message": _CLOUD_FAILED_MSG,
            **({"response": stored_fail} if isinstance(stored_fail, dict) else {}),
        }

    ctx = _JOB_CACHE.get(viewer.tenant_id, viewer.user_id, tok_hash)
    if ctx is None:
        ctx = _load_ephemeral_job_context(
            viewer.tenant_id, viewer.user_id, tok_hash, config_dir=config_dir
        )
        if ctx is not None:
            _JOB_CACHE.put(ctx)
    if ctx is None:
        return {
            "status": "expired",
            "message": (
                "本地会话临时解密密钥已过期或任务超过 24 小时交付期，"
                "未自动重新购买，费用状态待核（请以账户明细为准）"
            ),
        }
    _verify_job_role_and_scope(
        session,
        viewer=viewer,
        cfg=cfg,
        expected_role=ctx.viewer_role,
        query_scope_obj=ctx.local_draft.query_scope,
    )

    cloud_job_id = str(row["cloud_job_id"])
    path = f"/v1/ext/zhuoke/advisor-chat/jobs/{cloud_job_id}"
    hdrs = _signed_headers(
        cfg.tenant_id,
        instance_id=cfg.instance_id,
        method="GET",
        path=path,
        raw_body=b"",
        config_dir=config_dir,
    )
    client, norm_base, _, owned = _make_pinned_client(
        cfg.cloud_base_url,
        timeout=10.0,
        allowed_hosts=get_allowed_cloud_hosts(),
        http_client=http_client,
        tenant_id=cfg.tenant_id,
        config_dir=config_dir,
    )
    try:
        r = client.get(f"{norm_base}{path}", headers=hdrs)
    except CloudAdvisorError:
        raise
    except Exception as exc:
        raise CloudAdvisorError(
            "cloud_unreachable", f"轮询云端结果失败：{type(exc).__name__}", 502
        ) from None
    finally:
        if owned:
            client.close()

    def _refund_all_reserved() -> None:
        if ctx.reserved_auto_standard_credits > 0:
            refund_local_auto_standard_cap(
                session,
                tenant_id=viewer.tenant_id,
                user_id=viewer.user_id,
                credits_delta=ctx.reserved_auto_standard_credits,
            )
            ctx.reserved_auto_standard_credits = 0
        if ctx.reserved_admin_auto_expert_credits > 0:
            refund_local_admin_auto_expert_cap(
                session,
                tenant_id=viewer.tenant_id,
                user_id=viewer.user_id,
                credits_delta=ctx.reserved_admin_auto_expert_credits,
            )
            ctx.reserved_admin_auto_expert_credits = 0

    def _mark_terminal_and_refund(
        target_status: str, *, payload_obj: dict[str, Any] | None = None
    ) -> bool:
        to_persist = (
            {**payload_obj, "_orig_filters": dict(ctx.orig_filters)}
            if (payload_obj is not None and ctx.orig_filters)
            else payload_obj
        )
        rp_json = json.dumps(to_persist, ensure_ascii=False) if to_persist is not None else None
        upd = session.execute(
            text(
                "UPDATE sys_cloud_advisor_jobs "
                "SET status = :st, "
                "    result_payload_json = COALESCE(CAST(:rp AS jsonb), result_payload_json) "
                "WHERE job_token_hash = :h AND tenant_id = :tid "
                "  AND owner_user_id = :uid AND status = 'running'"
            ),
            {
                "st": target_status,
                "rp": rp_json,
                "h": tok_hash,
                "tid": viewer.tenant_id,
                "uid": viewer.user_id,
            },
        )
        transitioned = int(getattr(upd, "rowcount", 0) or 0) == 1
        if transitioned:
            _refund_all_reserved()
            invalidate_wallet_metadata_cache(viewer.tenant_id)
        _erase_ephemeral_x25519_key(viewer.tenant_id, tok_hash, config_dir=config_dir)
        _JOB_CACHE.remove(viewer.tenant_id, viewer.user_id, tok_hash)
        session.flush()
        return transitioned

    if r.status_code == 410:
        _mark_terminal_and_refund("expired")
        return {"status": "expired", "message": "云端分析结果已过 24 小时交付期，请重新发起提问"}
    if r.status_code != 200:
        raise CloudAdvisorError("cloud_poll_failed", f"轮询任务失败（HTTP {r.status_code}）", 502)

    body = _parse_json_dict(r, code="cloud_poll_invalid", msg="云端轮询响应格式异常")
    st = str(body.get("status") or "")
    if st == "running":
        return {
            "status": "running",
            "poll_after_ms": min(10_000, max(500, _safe_int(body.get("poll_after_ms"), 1500))),
        }
    if st == "failed":
        had_reserved = (
            ctx.reserved_auto_standard_credits > 0 or ctx.reserved_admin_auto_expert_credits > 0
        )
        fail_resp_obj = ctx.local_draft
        msg = (
            "云端专家分析未能完成，已退还本机自动额度并保留本机确定性台账结论（费用以账户明细为准）"
            if had_reserved
            else _CLOUD_FAILED_MSG
        )
        if cfg.byok_enabled and ctx.trigger_source == "auto_standard_rule":
            with contextlib.suppress(Exception):
                byok_failover = run_byok_advisor_reply(
                    viewer=viewer,
                    authenticated_role=viewer.role,
                    lens_switched=False,
                    cfg=cfg,
                    local_draft=ctx.local_draft,
                    intent=ctx.local_draft.intent,
                    user_message=ctx.user_message,
                    config_dir=config_dir,
                )
                if byok_failover.engine_mode == "byok_verified":
                    fail_resp_obj = byok_failover.model_copy(
                        update={"route_decision": "local_free"}
                    )
                    msg = (
                        "云端专家通道本次复检未过（已退还预占额度、实扣 0 积分），"
                        "已自动切换自有大模型为您针对性作答"
                    )
        local_fail = fail_resp_obj.model_dump(mode="json")
        _mark_terminal_and_refund("failed", payload_obj=local_fail)
        return {
            "status": "failed",
            "message": msg,
            "response": local_fail,
        }
    if st != "ready" or not isinstance(body.get("envelope"), dict):
        raise CloudAdvisorError("cloud_poll_invalid", "云端返回未知任务状态，等待重试", 502)

    credits_charged = max(0, _safe_int(body.get("credits_charged"), 0))
    balance_credits = max(0, _safe_int(body.get("balance_credits"), 0))
    safe_job = _sanitize_job_ref(cloud_job_id)

    def _record_capped_fail_charge() -> None:
        if credits_charged <= 0:
            return
        max_cap_charge = max(
            200,
            ctx.reserved_auto_standard_credits,
            ctx.reserved_admin_auto_expert_credits,
        )
        record_user_daily_credits(
            session,
            viewer.tenant_id,
            viewer.user_id,
            min(credits_charged, max_cap_charge),
        )

    # 步骤 ①：按当前数据库最新生效规则刷新任务上下文后解密并完成本地纵深复检
    live_disp_items, live_auth_rules = _rehydrate_delivery_rules(
        session,
        tenant_id=viewer.tenant_id,
        viewer_role=viewer.role,
        target_resp=ctx.local_draft,
    )
    if live_disp_items and not ctx.local_draft.judgment_context:
        ctx.local_draft = ctx.local_draft.model_copy(
            update={"judgment_context": list(live_disp_items)}
        )
    merged_auth_rules = list(live_auth_rules)
    seen_live_refs = {it.source_ref for it in merged_auth_rules if it.source_ref}
    for old_it in getattr(ctx.local_draft, "_authoritative_company_rules", None) or ():
        if not getattr(old_it, "source_ref", "") and old_it not in merged_auth_rules:
            merged_auth_rules.append(old_it)
        elif (
            getattr(old_it, "source_ref", "")
            and old_it.source_ref not in seen_live_refs
            and not str(old_it.source_ref).startswith(("judgment_rule:", "process_exception:"))
        ):
            # 仅补充同事务内存注入的测试规则；数据库过期/归档规则已由 _rehydrate_delivery_rules 过滤
            merged_auth_rules.append(old_it)
            seen_live_refs.add(old_it.source_ref)
    object.__setattr__(ctx.local_draft, "_authoritative_company_rules", tuple(merged_auth_rules))

    try:
        assembled = _decrypt_and_assemble_reply(
            ctx=ctx,
            envelope=body["envelope"],
            credits_charged=credits_charged,
            balance_credits=balance_credits,
        )
        assembled = finalize_advisor_response_for_delivery(
            assembled,
            viewer_role=viewer.role,
            effective_role=ctx.viewer_role,
            authoritative_company_rules=tuple(merged_auth_rules),
            refreshed_display_items=live_disp_items or None,
            fallback_draft=ctx.local_draft,
            require_verified_evidence=True,
            settled_credits=max(0, _safe_int(assembled.cloud_credits_charged, credits_charged)),
            balance_credits=balance_credits,
            charge_disclosure_hint=_build_charge_fallback_hint(
                ctx, max(0, _safe_int(assembled.cloud_credits_charged, credits_charged))
            ),
        )
    except InvalidTag:
        had_reserved = (
            ctx.reserved_auto_standard_credits > 0 or ctx.reserved_admin_auto_expert_credits > 0
        )
        local_fail = ctx.local_draft.model_dump(mode="json")
        if _mark_terminal_and_refund("failed", payload_obj=local_fail):
            _record_capped_fail_charge()
        refund_part = "已退回自动额度并" if had_reserved else ""
        return {
            "status": "failed",
            "error_code": "decrypt_failed",
            "message": (
                f"云端加密回包验签失败，{refund_part}保留本机确定性结论"
                f"（费用以账户明细为准，任务单号 {safe_job}）"
            ),
            "response": local_fail,
        }
    except CloudAdvisorError as dec_exc:
        if dec_exc.code in {
            "decrypt_failed",
            "decrypt_schema_invalid",
            "aad_downgrade_rejected",
            "invalid_x25519_shared",
            "invalid_envelope_credits",
        }:
            had_reserved = (
                ctx.reserved_auto_standard_credits > 0 or ctx.reserved_admin_auto_expert_credits > 0
            )
            local_fail = ctx.local_draft.model_dump(mode="json")
            if _mark_terminal_and_refund("failed", payload_obj=local_fail):
                _record_capped_fail_charge()
            refund_part = "已退回自动额度并" if had_reserved else ""
            return {
                "status": "failed",
                "error_code": dec_exc.code,
                "message": (
                    f"{dec_exc.message}，{refund_part}保留本机确定性结论"
                    f"（费用以账户明细为准，任务单号 {safe_job}）"
                ),
                "response": local_fail,
            }
        raise
    except Exception as dec_unexp:
        logger.warning(
            "云端回包解密或组装发生非预期异常，安全封单回退本地草稿 job=%s err=%s",
            safe_job,
            type(dec_unexp).__name__,
            exc_info=True,
        )
        had_reserved = (
            ctx.reserved_auto_standard_credits > 0 or ctx.reserved_admin_auto_expert_credits > 0
        )
        local_fail = ctx.local_draft.model_dump(mode="json")
        if _mark_terminal_and_refund("failed", payload_obj=local_fail):
            _record_capped_fail_charge()
        refund_part = "已退回自动额度并" if had_reserved else ""
        return {
            "status": "failed",
            "error_code": "decrypt_assemble_failed",
            "message": (
                f"云端回包解析异常，{refund_part}保留本机确定性结论"
                f"（费用以账户明细为准，任务单号 {safe_job}）"
            ),
            "response": local_fail,
        }
    eff_charged = max(0, _safe_int(assembled.cloud_credits_charged, 0))
    eff_tier = str(assembled.cloud_actual_tier or body.get("actual_tier") or ctx.mode)

    # 步骤 ②：条件原子更新 sys_cloud_advisor_jobs；复检驳回亦锁定 settled_credits 与日账防刷
    if row_status != "ready":
        persisted_dict = assembled.model_dump(mode="json")
        if ctx.orig_filters:
            persisted_dict["_orig_filters"] = dict(ctx.orig_filters)
        persisted_json = json.dumps(persisted_dict, ensure_ascii=False)
        upd_res = session.execute(
            text(
                "UPDATE sys_cloud_advisor_jobs "
                "SET status = 'ready', actual_tier = :tier, settled_credits = :sc, "
                "    result_payload_json = CAST(:rp AS jsonb) "
                "WHERE job_token_hash = :h AND tenant_id = :tid "
                "  AND owner_user_id = :uid AND status <> 'ready'"
            ),
            {
                "tier": eff_tier,
                "sc": eff_charged,
                "rp": persisted_json,
                "h": tok_hash,
                "tid": viewer.tenant_id,
                "uid": viewer.user_id,
            },
        )
        if int(getattr(upd_res, "rowcount", 0) or 0) == 1:
            invalidate_wallet_metadata_cache(viewer.tenant_id)
            if eff_charged > 0 and assembled.engine_mode != "cloud_expert_verified":
                record_user_daily_credits(session, viewer.tenant_id, viewer.user_id, eff_charged)
            if assembled.engine_mode == "cloud_expert_verified":
                record_user_daily_credits(session, viewer.tenant_id, viewer.user_id, eff_charged)
                if ctx.reserved_auto_standard_credits > eff_charged:
                    refund_local_auto_standard_cap(
                        session,
                        tenant_id=viewer.tenant_id,
                        user_id=viewer.user_id,
                        credits_delta=ctx.reserved_auto_standard_credits - eff_charged,
                    )
                    ctx.reserved_auto_standard_credits = eff_charged
                if ctx.reserved_admin_auto_expert_credits > eff_charged:
                    refund_local_admin_auto_expert_cap(
                        session,
                        tenant_id=viewer.tenant_id,
                        user_id=viewer.user_id,
                        credits_delta=ctx.reserved_admin_auto_expert_credits - eff_charged,
                    )
                    ctx.reserved_admin_auto_expert_credits = eff_charged
            else:
                _refund_all_reserved()
            if (
                assembled.engine_mode == "cloud_expert_verified"
                and ctx.signal_hash
                and eff_tier in ("standard", "expert")
            ):
                try:
                    store_cloud_advisor_cache(
                        session,
                        tenant_id=viewer.tenant_id,
                        user_id=viewer.user_id,
                        auth_method=ctx.auth_method,
                        data_scope_hash=ctx.data_scope_hash,
                        waiver_flag=ctx.waiver_flag,
                        signal_hash=ctx.signal_hash,
                        actual_tier=eff_tier,
                        cloud_content_epoch=ctx.cloud_content_epoch,
                        data_import_epoch=ctx.data_import_epoch,
                        response_obj=assembled,
                    )
                except Exception:
                    logger.warning(
                        "写入本地 9 维参谋缓存失败（不影响本次结果交付） job=%s",
                        cloud_job_id,
                        exc_info=True,
                    )
        session.flush()

    if defer_post_commit_ack:
        return {
            "status": "ready",
            "credits_charged": eff_charged,
            "actual_tier": eff_tier,
            "balance_credits": balance_credits,
            "acked": False,
            "response": assembled.model_dump(),
            "_post_commit_ack": {
                "tok_hash": tok_hash,
                "cloud_job_id": cloud_job_id,
            },
        }

    # 步骤 ③：向北京服务端发送收妥确认（ACK），服务端立即物理清理密文
    acked = ack_cloud_advisor_job(
        cfg, cloud_job_id=cloud_job_id, config_dir=config_dir, http_client=http_client
    )
    if acked:
        session.execute(
            text("UPDATE sys_cloud_advisor_jobs SET acked_at = now() WHERE job_token_hash = :h"),
            {"h": tok_hash},
        )

    # 步骤 ④：擦除本地临时 X25519 私钥（内存 + 0600 文件）
    _erase_ephemeral_x25519_key(viewer.tenant_id, tok_hash, config_dir=config_dir)
    _JOB_CACHE.remove(viewer.tenant_id, viewer.user_id, tok_hash)

    return {
        "status": "ready",
        "credits_charged": eff_charged,
        "actual_tier": eff_tier,
        "balance_credits": balance_credits,
        "acked": acked,
        "response": assembled.model_dump(),
    }


# ==============================================================================
# 七、客户自配模型（BYOK）：纯客户自有账本分析（0 积分、零访问新经销知识库/专家卡/技能）
# ==============================================================================


def save_byok_config(
    session: Session,
    *,
    tenant_id: str,
    actor_user_id: str,
    enabled: bool,
    provider: str,
    base_url: str,
    model: str,
    api_key: str | None = None,
    allow_local_ollama: bool = False,
    allow_freeform_ollama: bool = False,
    allow_loopback_under_zero_egress: bool = False,
    config_dir: Path | None = None,
    resolver: Any | None = None,
) -> dict[str, Any]:
    """保存租户级 BYOK 配置：URL 经 SSRF 严格校验，密钥独占 0o600 文件不入库不进环境变量。"""
    prov = str(provider or "").strip().lower()
    if prov not in ALLOWED_BYOK_PROVIDERS:
        raise CloudAdvisorError("invalid_byok_provider", f"不支持的自配模型供应商：{prov}", 400)
    eff_url = str(base_url or ALLOWED_BYOK_PROVIDERS[prov]["base_url"]).strip().rstrip("/")
    eff_model = str(model or ALLOWED_BYOK_PROVIDERS[prov]["default_model"]).strip()
    if enabled:
        if not eff_model or len(eff_model) > 100:
            raise CloudAdvisorError("invalid_byok_model", "请填写有效的模型名称", 400)
        eff_url, _, _, _, is_ollama = validate_and_pin_endpoint(
            eff_url,
            allow_local_ollama=allow_local_ollama,
            allow_loopback_under_zero_egress=allow_loopback_under_zero_egress,
            resolver=resolver,
            tenant_id=tenant_id,
            config_dir=config_dir,
        )
        if allow_freeform_ollama and not is_ollama:
            raise CloudAdvisorError(
                "freeform_ollama_only", "仅本机 Ollama 私有部署允许开启自由文本模式", 400
            )

    fp = ""
    if api_key is not None:
        if api_key.strip():
            fp = write_tenant_byok_secret(tenant_id, api_key=api_key, config_dir=config_dir)
        else:
            delete_tenant_byok_secret(tenant_id, config_dir=config_dir)
    else:
        existing_key = ""
        if enabled:
            existing_key = read_tenant_byok_secret(tenant_id, config_dir=config_dir)
        else:
            with contextlib.suppress(CloudAdvisorError):
                existing_key = read_tenant_byok_secret(tenant_id, config_dir=config_dir)
        fp = secret_fingerprint(existing_key) if existing_key else ""

    session.execute(
        text(
            "INSERT INTO sys_cloud_advisor_config("
            "tenant_id, byok_enabled, byok_provider, byok_base_url, byok_model, "
            "byok_allow_local_ollama, byok_allow_freeform_ollama, "
            "byok_allow_loopback_under_zero_egress, updated_by, updated_at"
            ") VALUES("
            ":tid, :en, :prov, :url, :mdl, :oll, :free, :loop, :actor, now()"
            ") ON CONFLICT(tenant_id) DO UPDATE SET "
            "  byok_enabled = EXCLUDED.byok_enabled, "
            "  byok_provider = EXCLUDED.byok_provider, "
            "  byok_base_url = EXCLUDED.byok_base_url, "
            "  byok_model = EXCLUDED.byok_model, "
            "  byok_allow_local_ollama = EXCLUDED.byok_allow_local_ollama, "
            "  byok_allow_freeform_ollama = EXCLUDED.byok_allow_freeform_ollama, "
            "  byok_allow_loopback_under_zero_egress = "
            "    EXCLUDED.byok_allow_loopback_under_zero_egress, "
            "  updated_by = EXCLUDED.updated_by, "
            "  updated_at = now()"
        ),
        {
            "tid": tenant_id,
            "en": bool(enabled),
            "prov": prov,
            "url": eff_url,
            "mdl": eff_model,
            "oll": bool(allow_local_ollama),
            "free": bool(allow_freeform_ollama),
            "loop": bool(allow_loopback_under_zero_egress),
            "actor": actor_user_id,
        },
    )
    return {
        "byok_enabled": bool(enabled),
        "byok_provider": prov,
        "byok_base_url": eff_url,
        "byok_model": eff_model,
        "has_api_key": bool(fp),
        "api_key_fingerprint": fp,
    }


def test_byok_connection(
    *,
    tenant_id: str,
    base_url: str,
    model: str,
    api_key: str | None = None,
    allow_local_ollama: bool = False,
    allow_loopback_under_zero_egress: bool = False,
    config_dir: Path | None = None,
    http_client: httpx.Client | None = None,
    resolver: Any | None = None,
) -> dict[str, Any]:
    """BYOK 连通性探测：严格 SSRF + Ollama /api/tags 指纹 + 仅返通用 ok/fail。"""
    lock_status = _egress_lock_status(tenant_id, config_dir)
    if lock_status.locked and not _is_ollama_loopback_exempt(
        base_url,
        allow_local_ollama=allow_local_ollama,
        allow_loopback_under_zero_egress=allow_loopback_under_zero_egress,
        status=lock_status,
    ):
        return {
            "ok": False,
            "message": lock_status.reason or "当前处于严格本地零外传锁定模式，禁止测试外部模型",
        }
    try:
        client, norm_base, is_ollama, owned = _make_pinned_client(
            base_url,
            timeout=8.0,
            allow_local_ollama=allow_local_ollama,
            allow_loopback_under_zero_egress=allow_loopback_under_zero_egress,
            http_client=http_client,
            resolver=resolver,
            tenant_id=tenant_id,
            config_dir=config_dir,
        )
    except CloudAdvisorError as exc:
        return {"ok": False, "message": exc.message}
    except Exception:
        return {"ok": False, "message": "自配大模型地址校验或初始化失败"}

    try:
        eff_key = (api_key or "").strip() or read_tenant_byok_secret(
            tenant_id, config_dir=config_dir
        )
        if is_ollama:
            r_tags = client.get(f"{norm_base}/api/tags")
            if r_tags.status_code != 200:
                return {"ok": False, "message": "本机端口未通过 Ollama /api/tags 指纹校验"}
            data = r_tags.json()
            if not isinstance(data, dict) or not isinstance(data.get("models"), list):
                return {"ok": False, "message": "本机端口未通过 Ollama /api/tags 指纹校验"}
            return {"ok": True, "message": "本机 Ollama 服务连接正常"}
        if not eff_key:
            return {"ok": False, "message": "请先填写 API Key"}
        r = client.post(
            f"{norm_base}/chat/completions",
            headers={"Authorization": f"Bearer {eff_key}", "Content-Type": "application/json"},
            json={
                "model": str(model or "").strip(),
                "messages": [{"role": "user", "content": "请回复ok"}],
                "max_tokens": 8,
                "temperature": 0,
            },
        )
        if r.status_code == 200:
            return {"ok": True, "message": "自配大模型接口连接测试通过"}
        return {
            "ok": False,
            "message": "自配大模型接口鉴权或参数校验未通过，请核对地址、模型名与 API Key",
        }
    except CloudAdvisorError as exc:
        return {"ok": False, "message": exc.message}
    except Exception:
        return {"ok": False, "message": "连接自配大模型失败，请检查网络或配置"}
    finally:
        if owned:
            client.close()


_BYOK_REDUNDANT_FACT_PREFIX_RE = re.compile(
    r"(?:营收同比|营收环比|销售额同比|毛利率口径|前台毛利率|毛利率|销退率|退货率|"
    r"返利覆盖率|返利率|费销比|费用率|期间费用|"
    r"应收逾期占比|逾期应收占比|逾期率|赊销占比|沉默流失率|门店流失率|门店活跃率|终端铺货率|铺货率|库存周转|滞销占比)"
    r"[\s：:]*(\{\{F\d+\}\})"
)


def _sanitize_question_for_byok(
    user_message: str,
    local_entity_map: dict[str, str],
    *,
    allow_sensitive_terms: bool = False,
) -> str:
    """对发往客户自配 BYOK 模型的用户提问做严格脱敏（剥离实体真名、引号专名、金额与全部数字）。"""
    raw = unicodedata.normalize("NFKC", _strip_invisible_cf(str(user_message or ""))).strip()
    if not raw:
        return ""
    s = re.sub(r"\s+", " ", raw)
    # 1) 优先将已知门店/客户/单品/业务员真名替换为对应占位符（最长优先）
    ent_pairs: list[tuple[str, str]] = []
    for tok, real_name in (local_entity_map or {}).items():
        nm = str(real_name or "").strip()
        if len(nm) >= 2 and nm not in {"全盘", "全公司", "公司", "整体"}:
            ent_pairs.append((nm, f"{{{{{tok}}}}}"))
            no_dot = nm.replace("·", "")
            if len(no_dot) >= 2 and no_dot != nm:
                ent_pairs.append((no_dot, f"{{{{{tok}}}}}"))
            if "·" in nm:
                tail = nm.split("·", 1)[1].strip()
                if len(tail) >= 2:
                    ent_pairs.append((tail, f"{{{{{tok}}}}}"))
    ent_pairs.sort(key=lambda it: len(it[0]), reverse=True)
    for surface, ph in ent_pairs:
        s = s.replace(surface, ph)
    # 2) 遮蔽用户手输引号内可能残留的未命中专名（保留合法 {{...}} 占位符）
    s = re.sub(
        r"[「『【“\"']([^」』】”\"'{}]{2,24})[」』】”\"']",
        "「该对象」",
        s,
    )
    # 3) 剥离一切货币符号、阿拉伯数字、日期与百分比字面值（占位符 {{F1}} 内部数字先临时保护再还原）
    saved_phs: list[str] = []

    def _save_ph(m: re.Match[str]) -> str:
        idx = len(saved_phs)
        saved_phs.append(m.group(0))
        tag = "".join(chr(ord("A") + ((idx >> (4 * k)) & 0xF)) for k in range(3))
        return f"__ZKPH_{tag}__"

    s = _PLACEHOLDER_RE.sub(_save_ph, s)
    s = re.sub(r"[¥￥$€£]\s*\d+(?:[.,]\d+)*\s*[万亿元块%]*", "该金额", s)
    s = re.sub(r"\d+(?:[.,:/-]\d+)*\s*%?", "该数值", s)
    if not allow_sensitive_terms:
        s = ai_advisor._OUTBOUND_FORBIDDEN_WORDS_RE.sub("核心经营指标", s)
    for idx_ph, orig_ph in enumerate(saved_phs):
        tag = "".join(chr(ord("A") + ((idx_ph >> (4 * k)) & 0xF)) for k in range(3))
        s = s.replace(f"__ZKPH_{tag}__", orig_ph)
    return s[:120].strip()


def run_byok_advisor_reply(
    *,
    viewer: ViewerContext,
    authenticated_role: str,
    lens_switched: bool,
    cfg: CloudAdvisorConfigRow,
    local_draft: AdvisorChatResponse,
    intent: str,
    user_message: str = "",
    config_dir: Path | None = None,
    http_client: httpx.Client | None = None,
    resolver: Any | None = None,
) -> AdvisorChatResponse:
    """客户自有模型分析自有脱敏信号（0 积分，零访问新经销知识库/专家卡/闭源技能）。"""

    def _fallback_byok(reason: str) -> AdvisorChatResponse:
        return local_draft.model_copy(
            update={
                "route_decision": "local_free",
                "disclosure": (
                    f"{local_draft.disclosure} · 自配大模型未生效（{reason}），"
                    "已自动直出本机确定性结论"
                ).strip(" ·"),
            }
        )

    lock_status = _egress_lock_status(viewer.tenant_id, config_dir)
    cfg_tid = str(getattr(cfg, "tenant_id", "") or "")
    if cfg_tid and cfg_tid != viewer.tenant_id:
        cfg_status = _egress_lock_status(cfg_tid, config_dir)
        lock_status = EgressLockStatus(
            locked=lock_status.locked or cfg_status.locked,
            reason=lock_status.reason or cfg_status.reason,
            global_env_locked=lock_status.global_env_locked or cfg_status.global_env_locked,
            tenant_v2_locked=lock_status.tenant_v2_locked or cfg_status.tenant_v2_locked,
        )
    if lock_status.locked and not _is_ollama_loopback_exempt(
        cfg.byok_base_url,
        allow_local_ollama=cfg.byok_allow_local_ollama,
        allow_loopback_under_zero_egress=cfg.byok_allow_loopback_under_zero_egress,
        status=lock_status,
    ):
        return _fallback_byok(
            lock_status.reason or "当前处于严格本地零外传锁定模式，禁止调用自配大模型"
        )

    if (
        viewer.is_demo
        or viewer.read_only_token
        or viewer.auth_method != "session"
        or lens_switched
        or authenticated_role not in cfg.allowed_roles
        or viewer.role not in cfg.allowed_roles
        or not cfg.byok_enabled
        or not cfg.byok_base_url
        or not cfg.byok_model
    ):
        return local_draft
    if intent in ai_advisor._LOCAL_ONLY_INTENTS and not cfg.cloud_sensitive_signal_waiver:
        return _fallback_byok("当前问题涉及财务/成本/敏感口径且未开启敏感信号脱敏外发授权")

    packet, _, local_fact_map, local_entity_map = build_cloud_signal_bundle(
        local_draft=local_draft,
        viewer_role=viewer.role,
        mode="standard",
    )
    # 移除云端专用的 X25519 公钥字段，仅传脱敏比例信号与脱敏提问焦点给客户自有模型
    byok_packet = {k: v for k, v in packet.items() if k not in {"client_x25519_pubkey_b64", "mode"}}
    sanitized_focus = _sanitize_question_for_byok(
        user_message,
        local_entity_map,
        allow_sensitive_terms=bool(
            cfg.cloud_sensitive_signal_waiver and viewer.role in {"boss", "finance", "admin"}
        ),
    )
    if sanitized_focus:
        byok_packet["user_focus_prompt"] = sanitized_focus
        low_q = str(user_message or "").strip().lower()
        focus_domains = [
            bucket for bucket, kws in _QUESTION_FOCUS_BUCKETS if any(kw in low_q for kw in kws)
        ]
        if focus_domains:
            byok_packet["question_focus_domains"] = focus_domains

    client: httpx.Client | None = None
    is_ollama = False
    owned = False
    try:
        api_key = read_tenant_byok_secret(viewer.tenant_id, config_dir=config_dir)
        client, norm_base, is_ollama, owned = _make_pinned_client(
            cfg.byok_base_url,
            timeout=20.0,
            allow_local_ollama=cfg.byok_allow_local_ollama,
            allow_loopback_under_zero_egress=cfg.byok_allow_loopback_under_zero_egress,
            http_client=http_client,
            resolver=resolver,
            tenant_id=viewer.tenant_id,
            config_dir=config_dir,
        )
    except CloudAdvisorError as exc:
        logger.warning("BYOK 客户端初始化或密钥读取失败，安全回退本地草稿: %s", exc.code)
        return _fallback_byok(exc.message)
    except Exception:
        logger.warning("BYOK 客户端初始化异常，安全回退本地草稿", exc_info=True)
        return _fallback_byok("接口地址或密钥配置异常")

    def _verify_byok_raw_text(raw_txt: str) -> tuple[AdvisorChatResponse | None, str]:
        """ByokReplyGuard：支持受控 Ollama 自由文本、严禁裸数字/裸占位符/岗位敏感词泄漏。"""
        try:
            s = re.sub(
                r"<think(?:ing)?(?:\s[^>]*)?>[\s\S]*?(?:</think(?:ing)?\s*>|\Z)",
                "",
                raw_txt,
                flags=re.IGNORECASE,
            ).strip()
            s = re.sub(r"\A```(?:json)?\s*|\s*```\Z", "", s, flags=re.IGNORECASE).strip()
            raw_obj: dict[str, Any] | None = None
            lbrace, rbrace = s.find("{"), s.rfind("}")
            if lbrace != -1 and rbrace > lbrace:
                with contextlib.suppress(Exception):
                    parsed_obj = json.loads(s[lbrace : rbrace + 1])
                    if isinstance(parsed_obj, dict):
                        raw_obj = parsed_obj

            if raw_obj is not None:
                raw_hl = raw_obj.get("headline")
                if not isinstance(raw_hl, str) or not raw_hl.strip():
                    return None, "返回结论标题异常"
                hl = raw_hl.strip()
                raw_bls = raw_obj.get("bullets") or []
                if not isinstance(raw_bls, list) or any(not isinstance(x, str) for x in raw_bls):
                    return None, "返回 bullets 结构异常"
                bls = [x.strip() for x in raw_bls if x.strip()][:6]
            elif is_ollama and cfg.byok_allow_freeform_ollama:
                free_lines = [
                    re.sub(r"^\s*[-*•]+\s*", "", ln).strip() for ln in s.splitlines() if ln.strip()
                ]
                if not free_lines:
                    return None, "本机模型返回内容为空"
                hl = free_lines[0][:200]
                bls = free_lines[1:7]
            else:
                return None, "未返回有效结构化结论"

            if not hl:
                return None, "返回结论标题为空"

            _byok_slot_clause_sep_re = re.compile(
                r"((?:结合|围绕|针对|依据)\s*\{\{F\d+\}\}\s*"
                r"(?:当前表现|当前现状|当前水平|表现|现状))"
                r"(?![，,。；;！!？?\s]*(?:[，,。；;！!？?]|与|和|及|\Z))\s*"
            )

            def _strip_byok_redundant_prefix(raw_in: str) -> str:
                norm_in = unicodedata.normalize("NFKC", _strip_invisible_cf(str(raw_in or "")))
                cleaned_in = _BYOK_REDUNDANT_FACT_PREFIX_RE.sub(
                    lambda mm: (
                        mm.group(1)
                        if (
                            mm.group(1)[2:-2] in local_fact_map
                            and re.match(
                                r"^[\u4e00-\u9fff]{2,}",
                                str(local_fact_map.get(mm.group(1)[2:-2]) or ""),
                            )
                        )
                        else mm.group(0)
                    ),
                    norm_in,
                )
                return _byok_slot_clause_sep_re.sub(
                    lambda mm: f"{mm.group(1)}，",
                    cleaned_in,
                )

            hl = _strip_byok_redundant_prefix(hl)
            bls = [_strip_byok_redundant_prefix(b) for b in bls]

            conflict_rules = any(it.conflict_flag for it in local_draft.judgment_context)
            allowed_ph = set(local_fact_map.keys()) | set(local_entity_map.keys())
            if not _validate_cloud_or_byok_prose([hl, *bls], allowed_ph, allow_digits=False):
                return None, "模型输出含未授权数字、内部代号或格式异常"
            byok_signals: list[dict[str, Any]] = list(packet.get("signal_facts") or [])
            byok_unknown_posture = str(packet.get("business_posture") or "") == "unknown"
            if (_local_draft_has_active_risk(local_draft) or byok_unknown_posture) and any(
                ai_advisor._FALSE_ALL_CLEAR_RE.search(
                    unicodedata.normalize("NFKC", _strip_invisible_cf(str(t or "")))
                )
                or (
                    byok_unknown_posture
                    and _UNKNOWN_FALSE_SAFE_RE.search(
                        unicodedata.normalize("NFKC", _strip_invisible_cf(str(t or "")))
                    )
                )
                for t in [hl, *bls]
            ):
                return None, "模型输出虚假一切正常/无风险，与本机风险或未知变化矛盾"

            if not _verify_signal_slot_clause(
                hl, signal_facts=byok_signals, local_entity_map=local_entity_map
            ) or any(
                not _verify_signal_slot_clause(
                    b, signal_facts=byok_signals, local_entity_map=local_entity_map
                )
                for b in bls
            ):
                return None, "模型输出指标、主体、期间或涨跌方向与本机证据槽位不一致"

            def _sub(t: str) -> str:
                norm_t = unicodedata.normalize("NFKC", _strip_invisible_cf(str(t or "")))
                return _PLACEHOLDER_RE.sub(
                    lambda mm: (
                        local_fact_map.get(mm.group(1)) or local_entity_map.get(mm.group(1)) or ""
                    ),
                    norm_t,
                )

            byok_reply_text = _sub(hl)
            byok_bullets = [_sub(b) for b in bls]
            if not _verify_assembled_prose_grounding(
                [byok_reply_text, *byok_bullets],
                local_draft=local_draft,
                local_entity_map=local_entity_map,
            ):
                return None, "模型输出含无账本依据的主体、因果或停业断言"

            byok_local_ev = [
                (b if b.startswith(("【", "[")) else f"【本机核验】{b}")
                for b in list(local_draft.bullets)[:3]
                if str(b or "").strip()
            ]
            out = local_draft.model_copy(
                update={
                    "engine_mode": "byok_verified",
                    "reply": byok_reply_text,
                    "bullets": (
                        [*byok_bullets, *byok_local_ev][:10]
                        if byok_bullets
                        else list(local_draft.bullets)
                    ),
                    "disclosure": (
                        f"自有大模型分析（{cfg.byok_model} · 不消耗专家额度 · "
                        "仅分析您的自有账本，不含新经销行业知识库与专家智囊库）"
                        + (
                            " · 注意：本机发现公司规则冲突，请先核对下方规则依据"
                            if conflict_rules
                            else ""
                        )
                    ),
                }
            )
            ai_advisor._assert_response_text_clean(out, viewer.role)
            verify_advisor_output(
                out,
                viewer_role=viewer.role,
                effective_role=viewer.role,
                authoritative_company_rules=getattr(
                    local_draft, "_authoritative_company_rules", None
                ),
            )
            return out, ""
        except Exception:
            return None, "未通过岗位隔离或输出安全复检"

    try:
        if is_ollama:
            # 每次调用本机 Ollama 均做指纹校验，防止端口被非 Ollama 内网服务占用
            rt = client.get(f"{norm_base}/api/tags")
            tags_data = rt.json() if rt.status_code == 200 else None
            if not isinstance(tags_data, dict) or not isinstance(tags_data.get("models"), list):
                return _fallback_byok("本机 Ollama 服务校验未通过")
            endpoint = f"{norm_base}/v1/chat/completions"
            headers = {"Content-Type": "application/json"}
        else:
            if not api_key:
                return _fallback_byok("未配置 API Key")
            endpoint = f"{norm_base}/chat/completions"
            headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

        allowed_fact_phs = [f"{{{{{k}}}}}" for k in sorted(local_fact_map.keys())]
        allowed_entity_phs = [f"{{{{{k}}}}}" for k in sorted(local_entity_map.keys())]
        allowed_all_phs = [*allowed_fact_phs, *allowed_entity_phs]
        if allowed_all_phs:
            ph_clause = (
                "本次唯一允许引用的占位符为："
                + "、".join(allowed_all_phs)
                + "；严禁使用上述清单之外的任何 {{...}} 占位符"
            )
            if not allowed_entity_phs:
                ph_clause += "（本次输入未提供任何门店或客户占位符，严禁输出任何门店代号）"
        else:
            ph_clause = "本次输入未提供任何占位符，严禁输出任何 {{...}} 占位符"
        slot_dir_rules: list[str] = []
        for sf in list(packet.get("signal_facts") or []):
            if not isinstance(sf, dict) or not sf.get("slot"):
                continue
            sl_tok = f"{{{{{sf['slot']}}}}}"
            s_dir = str(sf.get("direction") or "neutral")
            if s_dir == "up":
                slot_dir_rules.append(
                    f"{sl_tok}: 环比/趋势为上升（同逗句内仅可用增长/上升，禁写下降或持平）"
                )
            elif s_dir == "down":
                slot_dir_rules.append(
                    f"{sl_tok}: 环比/趋势为下降（同逗句内仅可用下降/下滑，禁写上升或持平）"
                )
            elif s_dir == "flat":
                slot_dir_rules.append(f"{sl_tok}: 趋势持平（同逗句内仅可用持平/平稳，禁写涨跌）")
            else:
                slot_dir_rules.append(
                    f"{sl_tok}: 静态截面指标无涨跌方向"
                    "（同逗句内严禁写上涨/下降/增长/下滑/提升/减少/回落/持平/企稳等趋势词，"
                    f"仅可写“结合 {sl_tok} 当前表现”或“围绕 {sl_tok} 现状”）"
                )
        slot_rule_txt = (
            "各槽位方向约束：" + "；".join(slot_dir_rules) + "。\n" if slot_dir_rules else ""
        )
        focus_rule_txt = (
            f"用户本轮具体提问焦点为：「{sanitized_focus}」——"
            "headline 与 bullets 必须紧扣该具体问法作针对性回答，"
            "严禁机械复读泛泛的总结套话。\n"
            if sanitized_focus
            else ""
        )
        has_risk_or_unk = _local_draft_has_active_risk(local_draft) or (
            str(packet.get("business_posture") or "") == "unknown"
        )
        risk_rule_txt = (
            "- 当前本机账本存在活跃风险预警或待核指标，严禁写出“处于正常区间/整体平稳/"
            "表面平稳/运行正常/未见异常/未显示明显异常/无明显异常/无异常/无风险/无需担忧”"
            "等任何弱化风险或报喜词，必须正视当前经营症结。\n"
            if has_risk_or_unk
            else ""
        )
        sys_prompt = (
            "你是快消品经销商老板自配的经营分析参谋。"
            "请依据输入的脱敏经营信号包，直接回应用户本轮关注点，输出纯 JSON 对象：\n"
            '{"headline":"紧扣用户本轮问题的定性核心判断",'
            '"bullets":["针对性排查或落地动作建议",'
            '"针对性经营抓手建议","风险边界或跟进重点建议"]}\n'
            f"{focus_rule_txt}"
            f"{ph_clause}。\n"
            f"{slot_rule_txt}"
            "必须严格遵守以下输出校验铁律（违反任意一条将被本机拦截丢弃）：\n"
            "- 严禁输出任何阿拉伯数字、百分号、英文数词，也严禁输出任何中文数词或量词"
            "（禁止出现一、二、两、三、四、五、六、七、八、九、十、百、千、万、亿、零、半、几；"
            "仅允许固定成语如“进一步”“下一步”“一方面”“另一方面”“一店一策”"
            "“统一”“逐一”“第一时间”）。\n"
            "- 引用 {{F...}} 占位符时必须单独成短逗句，"
            "在“当前表现/现状”后立刻打逗号，后面另起“建议…”分句"
            "（唯一允许句式：“结合 {{F1}} 当前表现，建议…”或“围绕 {{F2}} 现状，优先…”），"
            "严禁在同一逗号内混写其他指标名称。\n"
            f"{risk_rule_txt}"
            "- 严禁使用确定性因果动词（禁止写“导致/造成/引发/引起的/带来的/致使/使得/"
            "主因是/已确认”），也严禁凭空提及账本外的现场事件"
            "（如竞品、大促、降价、窜货、断货、装修、关店、停业、客流下滑）；"
            "凡推测潜在诱因必须写“建议排查是否存在…”。\n"
            "- headline 与 bullets 中每个不含占位符的逗号分句"
            "均须含“建议/优先/需要/加强/推进/优化/控制”"
            "并落到具体经营动作（门店拜访、铺货陈列、动销跟进、销退排查、"
            "库存周转、回款催收、品项梳理）；"
            "严禁写“铺货提升的关键…”等含涨跌趋势词"
            "（提升/增长/上涨/下降/下滑/回落/缩水/走低）的无槽位分句。"
        )
        msgs: list[dict[str, str]] = [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": json.dumps(byok_packet, ensure_ascii=False)},
        ]
        max_attempts = 2 if (http_client is None and not _is_test_runtime()) else 1
        last_guard_reason = "未返回有效结构化结论"
        for attempt_idx in range(max_attempts):
            r = client.post(
                endpoint,
                headers=headers,
                json={
                    "model": cfg.byok_model,
                    "temperature": 0.1 if attempt_idx > 0 else 0.2,
                    "max_tokens": 800,
                    "messages": msgs,
                },
            )
            if r.status_code != 200:
                return _fallback_byok(f"接口返回 HTTP {r.status_code}")
            data = r.json()
            if not isinstance(data, dict):
                return _fallback_byok("接口返回非 JSON 对象")
            choices = data.get("choices")
            first_choice = choices[0] if isinstance(choices, list) and choices else {}
            msg_obj = first_choice.get("message") if isinstance(first_choice, dict) else {}
            raw_txt = str(
                (msg_obj.get("content") if isinstance(msg_obj, dict) else "") or ""
            ).strip()
            verified_out, last_guard_reason = _verify_byok_raw_text(raw_txt)
            if verified_out is not None:
                return verified_out
            if attempt_idx + 1 < max_attempts:
                msgs = [
                    *msgs,
                    {"role": "assistant", "content": raw_txt[:1200]},
                    {
                        "role": "user",
                        "content": (
                            f"上一版草稿未通过本机校验（原因：{last_guard_reason}）。"
                            "请严格按系统铁律重写纯 JSON："
                            "彻底剔除一切数字和中文数词（一至十/百/千/万/零/几），"
                            "占位符必须单独成“结合 {{F1}} 当前表现，”短逗句，"
                            "其余每个逗句均须带“建议/优先/需要/加强/推进/优化/控制”"
                            "且禁写涨跌趋势词或确定性因果。"
                        ),
                    },
                ]
        return _fallback_byok(last_guard_reason)
    except Exception:
        logger.warning("BYOK 自配模型调用失败，已自动回退本地确定性草稿")
        return _fallback_byok("调用自配大模型失败")
    finally:
        if owned and client is not None:
            client.close()


def save_cloud_advisor_settings(
    session: Session,
    *,
    tenant_id: str,
    actor_user_id: str,
    cloud_enabled: bool | None = None,
    cloud_sensitive_signal_waiver: bool | None = None,
    allowed_roles: list[str] | None = None,
    per_user_daily_credit_cap: int | None = None,
    admin_auto_expert_enabled: bool | None = None,
    admin_auto_expert_daily_cap: int | None = None,
) -> CloudAdvisorConfigRow:
    """老板/管理员修改云端参谋开关、脱敏授权、角色日配额与专家免确认设置（权限/授权变更同事务清缓存）。"""
    cur = load_cloud_advisor_config(session, tenant_id)
    eff_enabled = cur.cloud_enabled if cloud_enabled is None else bool(cloud_enabled)
    eff_waiver = (
        cur.cloud_sensitive_signal_waiver
        if cloud_sensitive_signal_waiver is None
        else bool(cloud_sensitive_signal_waiver)
    )
    if allowed_roles is not None:
        valid_set = {"boss", "admin", "finance", "ops", "scm"}
        cleaned = [r for r in allowed_roles if r in valid_set]
        if "boss" not in cleaned:
            cleaned.insert(0, "boss")
        eff_roles = list(dict.fromkeys(cleaned))
    else:
        eff_roles = list(cur.allowed_roles)
    eff_cap = (
        cur.per_user_daily_credit_cap
        if per_user_daily_credit_cap is None
        else max(0, min(int(per_user_daily_credit_cap), 50_000))
    )
    eff_admin_auto = (
        cur.admin_auto_expert_enabled
        if admin_auto_expert_enabled is None
        else bool(admin_auto_expert_enabled)
    )
    eff_admin_cap = (
        cur.admin_auto_expert_daily_cap
        if admin_auto_expert_daily_cap is None
        else max(0, min(int(admin_auto_expert_daily_cap), 10_000))
    )
    session.execute(
        text(
            "INSERT INTO sys_cloud_advisor_config("
            "tenant_id, cloud_enabled, cloud_sensitive_signal_waiver, allowed_roles_json, "
            "per_user_daily_credit_cap, admin_auto_expert_enabled, admin_auto_expert_daily_cap, "
            "updated_by, updated_at"
            ") VALUES(:tid, :en, :waiv, CAST(:roles AS jsonb), :cap, :aae, :aac, :actor, now()) "
            "ON CONFLICT(tenant_id) DO UPDATE SET "
            "  cloud_enabled = EXCLUDED.cloud_enabled, "
            "  cloud_sensitive_signal_waiver = EXCLUDED.cloud_sensitive_signal_waiver, "
            "  allowed_roles_json = EXCLUDED.allowed_roles_json, "
            "  per_user_daily_credit_cap = EXCLUDED.per_user_daily_credit_cap, "
            "  admin_auto_expert_enabled = EXCLUDED.admin_auto_expert_enabled, "
            "  admin_auto_expert_daily_cap = EXCLUDED.admin_auto_expert_daily_cap, "
            "  updated_by = EXCLUDED.updated_by, "
            "  updated_at = now()"
        ),
        {
            "tid": tenant_id,
            "en": eff_enabled,
            "waiv": eff_waiver,
            "roles": json.dumps(eff_roles, ensure_ascii=False),
            "cap": eff_cap,
            "aae": eff_admin_auto,
            "aac": eff_admin_cap,
            "actor": actor_user_id,
        },
    )
    # 权限、开关、限额或隐私授权变更同事务清本地缓存
    if (
        eff_enabled != cur.cloud_enabled
        or eff_waiver != cur.cloud_sensitive_signal_waiver
        or set(eff_roles) != set(cur.allowed_roles)
        or eff_cap != cur.per_user_daily_credit_cap
        or eff_admin_auto != cur.admin_auto_expert_enabled
    ):
        invalidate_cloud_advisor_cache(session, tenant_id=tenant_id)
    return load_cloud_advisor_config(session, tenant_id)
