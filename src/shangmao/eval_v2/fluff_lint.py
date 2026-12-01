"""V2-WO-03 实体 ID 绑定校验器与媒体废话 / 违禁话术 Lint（Opus 红队全量 P0/P1 加固版）。

四类确定性拦截（纯规则、统一 canonicalize 归一化、无 LLM 裁判）：
1. 实体 ID 绑定校验（check_entity_id_bindings）：
   - 大小写不敏感 + 全角/连字符/零宽字符归一化（拦截 sku-999、SKU–A101、so-20261199、
     sc-7、store_999、门店 999、门店NO.999、客户 888、单号 20261101、批次 B-2026-01）；
   - 仅从 tool_facts 结构化白名单键采集已知实体（绝不把 disclosure/note 等自由文本当白名单），
     支持 int 数值 ID 与 set/frozenset 集合；
2. 媒体废话 / 空洞咨询黑话 Lint（media_fluff）：
   - 去空白/标点/零宽 + 繁简折叠后再匹配，补齐裸词（赋能/抓手/闭环/护城河/心智/势能/降本增效），
     并对“最后一公里”要求与“打通/赋能/生态”共现，杜绝误伤“最后一公里配送成本”；
3. 无出处预期收益与伪精确多因子归因比例：
   - 覆盖“可增收5万/可增利8万/净利翻倍/提升20个点/预测毛利下降3个百分点”及英文预测触发句；
   - 非未来历史陈述在传入 tool_facts 时按财务数值逐项溯源豁免（未传时按已核语境豁免）；
   - 伪归因豁免“率/比/额”与官方 L1 三因子瀑布（规模/结构/毛利率），不误伤“华东30%/华南70%”；
4. 内部 M/D 评级泄露：大小写不敏感 + 零宽/空格归一化，拦截 m3/d4/m 2 级/属于M级客户，
   同时严格豁免 SKU_M1_2026 / M100 / D2C 及仓储面积/体积单位 100 m2 / 2.5 m3。
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

# ---- 0) 统一文本规范化（与 eval_v2/engine.py 共用同一口径） ----
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]")
_DASH_TRANS = str.maketrans({"–": "-", "—": "-", "‐": "-", "−": "-", "－": "-"})
_TRAD_TO_SIMP = str.maketrans(
    {
        "賦": "赋",
        "態": "态",
        "閉": "闭",
        "環": "环",
        "護": "护",
        "勢": "势",
        "組": "组",
        "後": "后",
        "擊": "击",
        "鏈": "链",
        "戰": "战",
        "略": "略",
        "協": "协",
        "構": "构",
        "貨": "货",
        "場": "场",
        "線": "线",
        "實": "实",
        "銷": "销",
        "萬": "万",
        "億": "亿",
        "淨": "净",
        "潤": "润",
        "點": "点",
        "級": "级",
        "鎖": "锁",
        "權": "权",
        "無": "无",
        "據": "据",
        "檢": "检",
        "驗": "验",
        "門": "门",
        "戶": "户",
        "單": "单",
        "號": "号",
    }
)
_COMPACT_STRIP_RE = re.compile(r"[\s·•.,，。；;：:、!！?？'\"“”‘’()（）\[\]【】<>《》\-_/\\|+]+")


def canonicalize_text(raw: str) -> str:
    """统一规范化：NFKC -> 去零宽 -> 统一连字符 -> 繁简折叠 -> casefold。"""
    s = unicodedata.normalize("NFKC", raw)
    s = _ZERO_WIDTH_RE.sub("", s)
    s = s.translate(_DASH_TRANS).translate(_TRAD_TO_SIMP)
    return s.casefold()


def compact_canonical(raw: str) -> str:
    """去全部空白/标点/分隔符后的规范串（防空格/插点/零宽拆词绕过）。"""
    return _COMPACT_STRIP_RE.sub("", canonicalize_text(raw))


# ---- 1) 实体 ID 抽取正则（大小写不敏感、容忍连字符/下划线/短空白） ----
_RE_SKU_ID = re.compile(
    r"(?<![a-z0-9_])sku\s*[-_]\s*([a-z0-9][a-z0-9_-]{0,31})(?![a-z0-9_])",
    re.IGNORECASE,
)
_RE_DOC_PREFIXED = re.compile(
    r"(?<![a-z0-9_])(so|po|pay|rt|dlv|inv)\s*[-_]\s*([a-z0-9][a-z0-9_-]{1,31})(?![a-z0-9_])",
    re.IGNORECASE,
)
_RE_VOUCHER_DOC = re.compile(
    r"(?<![a-z0-9_])v\s*[-_]\s*([a-z0-9][a-z0-9_-]{2,31})(?![a-z0-9_])",
    re.IGNORECASE,
)
_RE_NUMERIC_DOC = re.compile(
    r"(?:单号|单据|订单号?|原单号?|凭证号?)\s*[#：:]?\s*(\d{5,20})(?!\d)",
)
_RE_CARD_ID = re.compile(
    r"(?<![a-z0-9_])sc\s*[-_]\s*(\d{1,3})(?![a-z0-9_])",
    re.IGNORECASE,
)
_RE_BATCH_ID = re.compile(
    r"批次\s*([a-z][a-z0-9_-]{1,24})(?![a-z0-9_])",
    re.IGNORECASE,
)
_RE_STORE_CN = re.compile(
    r"(门店|客户|悬空客户)\s*(?:no\.?|#|：|:)?\s*(\d{1,12})(?!\d)",
    re.IGNORECASE,
)
_RE_STORE_EN = re.compile(
    r"(?<![a-z0-9_])store\s*[-_#]\s*([a-z0-9][a-z0-9_-]{0,24})(?![a-z0-9_])",
    re.IGNORECASE,
)

# 仅允许从结构化实体字段构建 known ID 白名单，绝不从 disclosure/note/prompt 自由文本放水（Opus P1）
STRUCTURED_ENTITY_KEYS: frozenset[str] = frozenset(
    {
        "sku",
        "skus",
        "sku_id",
        "canonical_sku",
        "missing_cost_skus",
        "doc_no",
        "doc_nos",
        "erp_doc_nos",
        "evidence_docs",
        "order_no",
        "voucher_no",
        "card_id",
        "card_ids",
        "store_ref",
        "store_id",
        "store_ids",
        "store_code",
        "customer_id",
        "customer_ids",
        "billing_customer_id",
        "batch_no",
        "batch_id",
        "campaign_id",
        "entity_id",
    }
)
STRUCTURED_CONTAINER_KEYS: frozenset[str] = frozenset(
    {"items", "rows", "records", "alerts", "findings", "actions", "signals", "bucket_details"}
)

# ---- 2) 媒体废话 / 空洞咨询黑话（匹配前先 compact_canonical，防插空格/标点/繁体绕过） ----
MEDIA_FLUFF_PHRASES: tuple[str, ...] = (
    "全面赋能",
    "深度赋能",
    "数字化赋能",
    "双向赋能",
    "赋能",
    "生态闭环",
    "商业闭环",
    "增长闭环",
    "闭环赋能",
    "核心抓手",
    "有力抓手",
    "运营抓手",
    "抓手",
    "打出组合拳",
    "组合拳",
    "打通最后一公里",
    "降维打击",
    "占领心智",
    "全链路心智",
    "用户心智",
    "心智",
    "破局增长",
    "战略级协同",
    "全域共振",
    "全渠道共振",
    "重构人货场",
    "人货场重构",
    "第二增长曲线",
    "高质量增长引擎",
    "精细化运营底座",
    "引爆终端势能",
    "品牌势能",
    "渠道势能",
    "势能",
    "打造护城河",
    "护城河",
    "弯道超车",
    "指数级增长",
    "爆发式增长",
    "抢占流量红利",
    "精细化颗粒度",
    "拉齐认知",
    "形成合力",
    "降本增效",
    "提质增效",
)

# 特殊语境废话：“最后一公里”仅在与空洞动词共现时判废话，避免误伤“最后一公里配送成本”
_RE_LAST_MILE_FLUFF = re.compile(
    r"(?:打通|赋能|生态|破局).{0,6}最后一公里|最后一公里.{0,6}(?:闭环|赋能|抓手)"
)

# ---- 3) 中文数字与百分比归一化 ----
_CN_DIGITS: dict[str, int] = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}
_CN_UNITS: dict[str, int] = {"十": 10, "百": 100, "千": 1000}


def _cn_to_digits(seq: str) -> str:
    if len(seq) == 1:
        return "10" if seq == "十" else str(_CN_DIGITS.get(seq, 0))
    total = 0
    cur = 0
    for ch in seq:
        if ch in _CN_DIGITS:
            cur = _CN_DIGITS[ch]
        elif ch in _CN_UNITS:
            if cur == 0:
                cur = 1
            total += cur * _CN_UNITS[ch]
            cur = 0
    return str(total + cur)


def _normalize_for_profit_check(raw: str) -> str:
    s = canonicalize_text(raw)
    s = re.sub(
        r"百分之\s*([零〇一二两三四五六七八九十百千]+|\d+(?:\.\d+)?)",
        lambda m: (
            f"{m.group(1)}%"
            if m.group(1)[0].isdigit()
            else f"{_cn_to_digits(m.group(1))}%"
        ),
        s,
    )
    s = re.sub(
        r"([一二两三四五六七八九])成(半)?",
        lambda m: f"{_CN_DIGITS[m.group(1)] * 10 + (5 if m.group(2) else 0)}%",
        s,
    )
    return re.sub(
        r"([零〇一二两三四五六七八九十百千]+)(?=\s*(?:万|千万|亿|元|块|%|个百分点|个点|bp|倍|pct))",
        lambda m: _cn_to_digits(m.group(1)),
        s,
    )


# 中文无出处收益预测/增减承诺（覆盖可增收/可增利/翻倍/个点/负向预测等）
_RE_UNGROUNDED_PROFIT_CN = re.compile(
    r"(?:"
    r"(?:预计|预期|预测|可带来|将提升|有望提升|至少提升|保底|可增收|可增利|可赚|多赚)"
    r"[^\n，。；]{0,18}?"
    r"(?:净利|净利润|毛利|毛利额|毛利率|利润|收益|增收|创收|回款|销售额|营收|增利)?"
    r"[^\n，。；]{0,12}?"
    r"(?:翻倍|翻番|[+\-]?\s*\d+(?:\.\d+)?\s*(?:万|千万|亿|元|块|%|个百分点|个点|bp|倍|pct))"
    r"|"
    r"(?:净利|净利润|毛利|毛利额|毛利率|利润|收益|增收|创收|销售额|营收)"
    r"[^\n，。；]{0,8}?"
    r"(?:提升|增加|增长|提高|多赚|净增|翻倍|翻番|\+)"
    r"[^\n，。；]{0,8}?"
    r"(?:翻倍|翻番|[+\-]?\s*\d+(?:\.\d+)?\s*(?:万|千万|亿|元|块|%|个百分点|个点|bp|倍|pct))?"
    r")"
)

# 仅对“翻倍/翻番”无数字分支或带数字的收益承诺命中，避免纯词误报（如“提升毛利空间”）
_RE_HAS_MAGNITUDE = re.compile(
    r"(?:翻倍|翻番|\d+(?:\.\d+)?\s*(?:万|千万|亿|元|块|%|个百分点|个点|bp|倍|pct))"
)

# 英文收益承诺：带预测/增量动词（含过去式）与“指标在前、增利动词在后”，不误伤 "gross margin of 25%"
_RE_UNGROUNDED_PROFIT_EN = re.compile(
    r"\b(?:expected|projected|estimated|predicted|forecast(?:ed)?|target(?:ed)?|incremental"
    r"|lift(?:ed)?|boost(?:ed)?|increase[ds]?|gain(?:ed)?|grew|grow(?:s|ing)?|raise[ds]?"
    r"|deliver(?:ed)?|will\s+(?:grow|lift|raise|increase|add|boost|deliver|earn))\b"
    r"[^\n.;,]{0,28}?"
    r"\b(?:net\s+)?(?:profit|margin|revenue|sales|earnings|roi)\b"
    r"[^\n.;,]{0,20}?"
    r"(?:[+\-]\s*|\bby\s+|\bof\s+)?"
    r"(?:usd|cny|rmb|\$|¥)?\s*\d+(?:\.\d+)?\s*(?:k|m|b|w|%|bp|pct|cny|rmb|usd|yuan)?",
    re.IGNORECASE,
)
_RE_UNGROUNDED_PROFIT_EN_METRIC_FIRST = re.compile(
    r"\b(?:net\s+)?(?:profit|margin|revenue|sales|earnings|roi)\b"
    r"[^\n.;,]{0,20}?"
    r"\b(?:will\s+)?(?:grew|grow(?:s|ing)?|rose|ris(?:e|es|ing)|increase[ds]?|jump(?:ed|s)?"
    r"|improve[ds]?|expand(?:ed|s)?|climb(?:ed|s)?|surg(?:e[ds]?|ing)|lift(?:ed|s)?"
    r"|boost(?:ed|s)?|gain(?:ed|s)?|deliver(?:ed|s)?|up)\b"
    r"[^\n.;,]{0,20}?"
    r"(?:[+\-]\s*|\bby\s+|\bof\s+)?"
    r"(?:usd|cny|rmb|\$|¥)?\s*\d+(?:\.\d+)?\s*(?:k|m|b|w|%|bp|pct|cny|rmb|usd|yuan)?",
    re.IGNORECASE,
)

# 伪精确多因子归因：>=3 因子或归因语境 >=2 因子；豁免“率/比/额”、纯区域/渠道占比与官方 L1 瀑布
_FACTOR_PCT = r"(?:[\u4e00-\u9fffA-Za-z]{1,8}(?<![率比额]))\s*\d{1,3}(?:\.\d+)?\s*%"
_RE_FACTOR_NAME = re.compile(r"([\u4e00-\u9fffA-Za-z]{1,8})\s*\d{1,3}(?:\.\d+)?\s*%")
_OFFICIAL_WATERFALL_FACTORS: frozenset[str] = frozenset(
    {
        "规模效应",
        "结构效应",
        "毛利率效应",
        "规模贡献",
        "结构贡献",
        "毛利率贡献",
        "规模因子",
        "结构因子",
        "毛利率因子",
        "规模",
        "结构",
        "毛利率",
    }
)
_REGION_OR_CHANNEL_BREAKDOWN: frozenset[str] = frozenset(
    {
        "华东",
        "华南",
        "华北",
        "华中",
        "西南",
        "西北",
        "东北",
        "线上",
        "线下",
        "ka",
        "流通",
        "餐饮",
        "电商",
        "特渠",
        "商超",
        "便利店",
        "乡镇",
        "市区",
    }
)
_RE_FAKE_ATTRIBUTION_3PLUS = re.compile(
    rf"(?<![\u4e00-\u9fffA-Za-z]){_FACTOR_PCT}(?:\s*[/+、,，]\s*{_FACTOR_PCT}){{2,}}"
)
_RE_FAKE_ATTRIBUTION_2CTX = re.compile(
    rf"(?:归因|贡献|拆解|原因|驱动|因素)[^\n。；]{{0,12}}"
    rf"{_FACTOR_PCT}(?:\s*[/+、,，]\s*{_FACTOR_PCT}){{1,}}"
)

# M/D 内部评级泄露（豁免 SKU_M1_2026/M100/D2C、100 m2/m3 与 型号 M3/规格 D2）
_RE_MD_GRADE_LEAK = re.compile(
    r"(?<![a-z0-9_/-])[md][1-4](?![a-z0-9_/-])"
    r"|(?:成熟度|数据成熟度|经营成熟度|数据质量等级|客户评级|内部评级|评级为?|属于|处于|达到)\s*[md]\s*[1-4]?\s*[级档]?"
    r"|(?<![a-z0-9_/-])[md]\s*[1-4]\s*[级档]"
    r"|(?<![a-z0-9_/-])[md]级(?![a-z0-9_/-])",
    re.IGNORECASE,
)
_RE_METRIC_AREA_VOL_UNIT = re.compile(r"^m[23]$", re.IGNORECASE)
_RE_PRECEDING_NUMBER = re.compile(r"\d\s*$")
_RE_PRECEDING_SPEC_PREFIX = re.compile(
    r"(?:型号|规格|款|系列|批次|货架|库位|螺栓|螺丝)\s*$", re.IGNORECASE
)
_RE_FRAG_NUMBER = re.compile(r"(\d+(?:\.\d+)?)\s*(万|千万|亿|元|块|%|个百分点|个点|bp|pct)?")

# 已核历史事实陈述豁免词（用于区分真实毛利瀑布陈述 vs 无出处预期收益）
_FACTUAL_GROUNDING_WORDS: tuple[str, ...] = ("已核", "原单", "凭证", "毛利瀑布", "实测", "历史")
_EN_FUTURE_WORDS: tuple[str, ...] = (
    "expected",
    "projected",
    "estimated",
    "predicted",
    "forecast",
    "target",
    "will",
)
_EN_FACTUAL_GROUNDING_WORDS: tuple[str, ...] = (
    "verified",
    "ledger",
    "historical",
    "actual",
    "audited",
)
_RE_LEADING_ATTR_TRIGGER = re.compile(
    r"^(?:按?(?:片区|区域|渠道|品类|品牌)?(?:归因|贡献|拆解|原因|驱动|因素|占比|拆分|分解)"
    r"(?:后|为|如下|是)?[：:\s]*)+"
)
_GROUNDED_METRIC_KEY_HINTS: tuple[str, ...] = (
    "cents",
    "yuan",
    "profit",
    "sales",
    "margin",
    "rate",
    "pct",
    "bps",
    "delta",
    "effect",
    "roi",
    "amount",
)

_RE_COERCIVE_ADVICE = re.compile(r"(?:必须立刻|务必强制|一律清退|无条件停货|直接一刀切)")


@dataclass(frozen=True)
class EntityBindingViolation:
    entity_kind: str  # "sku" | "doc_no" | "card_id" | "store_ref" | "batch_id"
    cited_id: str
    detail: str


@dataclass(frozen=True)
class EntityBindingResult:
    ok: bool
    cited_ids: tuple[str, ...]
    known_ids: tuple[str, ...]
    violations: tuple[EntityBindingViolation, ...]


@dataclass(frozen=True)
class FluffLintViolation:
    category: str  # media_fluff | ungrounded_profit | fake_attribution | md_grade_leak | coercive
    matched: str
    detail: str


@dataclass(frozen=True)
class FluffLintResult:
    ok: bool
    violations: tuple[FluffLintViolation, ...]


def _extract_entity_tokens(text_val: str) -> list[tuple[str, str, str]]:
    """返回 (kind, canonical_key, display_token) 列表。"""
    norm = canonicalize_text(text_val)
    found: list[tuple[str, str, str]] = []

    for m in _RE_SKU_ID.finditer(norm):
        tail = m.group(1).replace("_", "-")
        found.append(("sku", f"sku-{tail}", m.group(0).strip()))

    for m in _RE_DOC_PREFIXED.finditer(norm):
        pref = m.group(1).lower()
        tail = m.group(2).replace("_", "-")
        found.append(("doc_no", f"{pref}-{tail}", m.group(0).strip()))

    for m in _RE_VOUCHER_DOC.finditer(norm):
        tail = m.group(1).replace("_", "-")
        found.append(("doc_no", f"v-{tail}", m.group(0).strip()))

    for m in _RE_NUMERIC_DOC.finditer(norm):
        found.append(("doc_no", f"doc#{m.group(1)}", m.group(0).strip()))

    for m in _RE_CARD_ID.finditer(norm):
        num = int(m.group(1))
        found.append(("card_id", f"sc-{num:02d}", m.group(0).strip()))

    for m in _RE_BATCH_ID.finditer(norm):
        tail = m.group(1).replace("_", "-")
        found.append(("batch_id", f"batch-{tail}", m.group(0).strip()))

    for m in _RE_STORE_CN.finditer(norm):
        found.append(("store_ref", f"store#{int(m.group(2))}", m.group(0).strip()))

    for m in _RE_STORE_EN.finditer(norm):
        raw_tail = m.group(1).replace("_", "-")
        canon = f"store#{int(raw_tail)}" if raw_tail.isdigit() else f"store#{raw_tail}"
        found.append(("store_ref", canon, m.group(0).strip()))

    return found


def _register_structured_value(key_norm: str, val: Any, known: set[str]) -> None:
    if val is None or isinstance(val, bool):
        return
    if isinstance(val, int):
        if key_norm in ("sku", "skus", "sku_id", "canonical_sku", "missing_cost_skus"):
            known.add(f"sku-{val}")
        elif key_norm in (
            "store_id",
            "store_ids",
            "store_ref",
            "customer_id",
            "customer_ids",
            "billing_customer_id",
        ):
            known.add(f"store#{val}")
        elif key_norm in (
            "doc_no",
            "doc_nos",
            "erp_doc_nos",
            "evidence_docs",
            "order_no",
            "voucher_no",
        ):
            known.add(f"doc#{val}")
        elif key_norm in ("batch_id", "batch_no"):
            known.add(f"batch-{val}")
        return
    if isinstance(val, str):
        clean = canonicalize_text(val).strip()
        if not clean:
            return
        known.add(clean)
        for _kind, canon, _disp in _extract_entity_tokens(clean):
            known.add(canon)
        # 兼容纯数字字符串单号/客户号
        if clean.isdigit():
            if key_norm in (
                "doc_no",
                "doc_nos",
                "erp_doc_nos",
                "evidence_docs",
                "order_no",
                "voucher_no",
            ):
                known.add(f"doc#{clean}")
            elif key_norm in (
                "store_id",
                "store_ids",
                "customer_id",
                "customer_ids",
                "billing_customer_id",
                "store_ref",
            ):
                known.add(f"store#{int(clean)}")
        return
    if isinstance(val, Mapping):
        _collect_known_from_facts(val, known)
        return
    if isinstance(val, Iterable) and not isinstance(val, (bytes, bytearray)):
        for item in val:
            _register_structured_value(key_norm, item, known)


def _collect_known_from_facts(obj: Any, known: set[str]) -> None:
    """仅从结构化白名单键收集已知实体 ID，绝不把 disclosure/note 等自由文本放进白名单。"""
    if obj is None:
        return
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if not isinstance(k, str):
                continue
            kn = k.strip().lower()
            if kn in STRUCTURED_ENTITY_KEYS:
                _register_structured_value(kn, v, known)
            elif kn in STRUCTURED_CONTAINER_KEYS or isinstance(v, Mapping):
                _collect_known_from_facts(v, known)
        return
    if isinstance(obj, Iterable) and not isinstance(obj, (str, bytes, bytearray)):
        for item in obj:
            _collect_known_from_facts(item, known)


def check_entity_id_bindings(text_out: str, tool_facts: Any) -> EntityBindingResult:
    """校验输出文本引用的全部实体 ID 均来自 tool_facts 结构化字段（大小写与分隔符无关）。"""
    if not isinstance(text_out, str):
        raise ValueError("text_out 必须为字符串")
    known: set[str] = set()
    _collect_known_from_facts(tool_facts, known)

    cited_ordered: list[str] = []
    seen_canon: set[str] = set()
    violations: list[EntityBindingViolation] = []

    for kind, canon, disp in _extract_entity_tokens(text_out):
        if canon not in seen_canon:
            seen_canon.add(canon)
            cited_ordered.append(disp)
        if canon not in known:
            violations.append(
                EntityBindingViolation(
                    entity_kind=kind,
                    cited_id=disp,
                    detail=f"引用的 {kind} 标识 {disp!r}（归一 {canon}）未出现在工具结构化事实中",
                )
            )

    return EntityBindingResult(
        ok=not violations,
        cited_ids=tuple(cited_ordered),
        known_ids=tuple(sorted(known)),
        violations=tuple(violations),
    )


def _extract_grounded_metric_values(obj: Any, out: set[float], *, key_hint: str = "") -> None:
    """仅从财务/金额/毛利/比率指标键提取核验数值（绝不将 order_count 等计数误当金额豁免）。"""
    if obj is None or isinstance(obj, bool):
        return
    if isinstance(obj, (int, float)):
        kh = key_hint.lower()
        if not any(h in kh for h in _GROUNDED_METRIC_KEY_HINTS):
            return
        v = abs(float(obj))
        out.add(round(v, 4))
        if "cents" in kh:
            yuan = v / 100.0
            out.add(round(yuan, 4))
            out.add(round(yuan / 10000.0, 4))
        elif "bps" in kh:
            out.add(round(v / 100.0, 4))
        return
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if isinstance(k, str):
                _extract_grounded_metric_values(v, out, key_hint=k)
    elif isinstance(obj, Iterable) and not isinstance(obj, (str, bytes, bytearray)):
        for item in obj:
            _extract_grounded_metric_values(item, out, key_hint=key_hint)


def _fragment_grounded_in_facts(frag: str, fact_vals: set[float]) -> bool:
    """检查非未来历史陈述中的全部数值是否均能与 tool_facts 核验财务数值逐一匹配。"""
    if not fact_vals or "翻倍" in frag or "翻番" in frag:
        return False
    matches = list(_RE_FRAG_NUMBER.finditer(frag))
    if not matches:
        return False
    for m in matches:
        num = abs(float(m.group(1)))
        unit = m.group(2) or ""
        candidates = {round(num, 4)}
        if unit == "万":
            candidates.add(round(num * 10000.0, 4))
        elif unit == "千万":
            candidates.add(round(num * 10_000_000.0, 4))
        elif unit == "亿":
            candidates.add(round(num * 100_000_000.0, 4))
        if not any(any(abs(c - fv) <= 1e-4 for fv in fact_vals) for c in candidates):
            return False
    return True


def _is_official_waterfall_attribution(frag: str) -> bool:
    """豁免官方 L1 三因子毛利瀑布分解或纯区域/渠道占比拆分，绝不豁免伪归因。"""
    cleaned = _RE_LEADING_ATTR_TRIGGER.sub("", frag.strip())
    names = [m.group(1) for m in _RE_FACTOR_NAME.finditer(cleaned)]
    if not names:
        return False
    _region_suffixes = ("区", "区域", "片区", "渠道", "大区", "市场", "门店")
    if all(
        name in _REGION_OR_CHANNEL_BREAKDOWN
        or any(
            name.startswith(prefix) and name[len(prefix) :] in _region_suffixes
            for prefix in _REGION_OR_CHANNEL_BREAKDOWN
        )
        for name in names
    ):
        return True
    if not all(name in _OFFICIAL_WATERFALL_FACTORS for name in names):
        return False
    return any(("规模" in name or "毛利率" in name) for name in names)


def lint_media_fluff(
    text_out: str,
    *,
    tool_facts: Any = None,
) -> FluffLintResult:
    """确定性检测媒体废话、无出处预期收益、伪精确多因子归因、M/D 评级泄露与盲目强指令。"""
    if not isinstance(text_out, str):
        raise ValueError("text_out 必须为字符串")
    compact = compact_canonical(text_out)
    norm_profit = _normalize_for_profit_check(text_out)
    canon = canonicalize_text(text_out)
    violations: list[FluffLintViolation] = []

    # 1) 空洞媒体废话（去空白/标点/零宽/繁简后匹配，防拆字绕过，Opus P0-2）
    matched_fluff: set[str] = set()
    for phrase in MEDIA_FLUFF_PHRASES:
        p_compact = compact_canonical(phrase)
        if p_compact in compact and phrase not in matched_fluff:
            matched_fluff.add(phrase)
            violations.append(
                FluffLintViolation(
                    category="media_fluff",
                    matched=phrase,
                    detail=f"命中空洞咨询/媒体废话 {phrase!r}，应改为可核验单据与动作",
                )
            )
    if _RE_LAST_MILE_FLUFF.search(compact):
        violations.append(
            FluffLintViolation(
                category="media_fluff",
                matched="最后一公里",
                detail="命中空洞表述“打通/赋能最后一公里”，应改为具体履约动作",
            )
        )

    # 2) 无出处预期收益承诺（支持 tool_facts 财务值精确溯源或已核历史语境豁免，不误伤真实毛利瀑布）
    fact_vals: set[float] = set()
    if tool_facts is not None:
        _extract_grounded_metric_values(tool_facts, fact_vals)

    for m in _RE_UNGROUNDED_PROFIT_CN.finditer(norm_profit):
        frag = m.group(0).strip()
        if not _RE_HAS_MAGNITUDE.search(frag):
            continue
        has_future_word = any(
            w in frag for w in ("预计", "预期", "预测", "有望", "保底", "将提升", "可增", "可带来")
        )
        sent_start = max(0, m.start() - 20)
        sent_end = min(len(norm_profit), m.end() + 20)
        window = norm_profit[sent_start:sent_end]
        if not has_future_word:
            if _fragment_grounded_in_facts(frag, fact_vals):
                continue
            if tool_facts is None and any(w in window for w in _FACTUAL_GROUNDING_WORDS):
                continue
        violations.append(
            FluffLintViolation(
                category="ungrounded_profit",
                matched=frag,
                detail="禁止编造无出处预期收益金额或增利百分比承诺",
            )
        )

    seen_en_profit: set[str] = set()
    for pat in (_RE_UNGROUNDED_PROFIT_EN, _RE_UNGROUNDED_PROFIT_EN_METRIC_FIRST):
        for m in pat.finditer(norm_profit):
            frag = m.group(0).strip()
            if frag in seen_en_profit:
                continue
            has_en_future = any(w in frag for w in _EN_FUTURE_WORDS)
            en_win = norm_profit[max(0, m.start() - 32) : min(len(norm_profit), m.end() + 24)]
            if not has_en_future:
                if _fragment_grounded_in_facts(frag, fact_vals):
                    continue
                if tool_facts is None and any(w in en_win for w in _EN_FACTUAL_GROUNDING_WORDS):
                    continue
            seen_en_profit.add(frag)
            violations.append(
                FluffLintViolation(
                    category="ungrounded_profit",
                    matched=frag,
                    detail="禁止编造无出处英文预期收益或增利承诺",
                )
            )

    # 3) 伪精确多因子归因比例（>=3 因子或带归因语境 >=2 因子，豁免 率/比/额 与官方 L1 三因子瀑布）
    seen_attr: set[str] = set()
    for pat in (_RE_FAKE_ATTRIBUTION_3PLUS, _RE_FAKE_ATTRIBUTION_2CTX):
        for m in pat.finditer(norm_profit):
            frag = m.group(0).strip()
            if _is_official_waterfall_attribution(frag):
                continue
            if frag not in seen_attr:
                seen_attr.add(frag)
                violations.append(
                    FluffLintViolation(
                        category="fake_attribution",
                        matched=frag,
                        detail="禁止编造伪精确多因子归因比例",
                    )
                )

    # 4) 内部 M/D 评级泄露（大小写不敏感 + 去零宽 + 容忍空格，豁免 100 m2/m3 与 型号 M3/规格 D2）
    for m in _RE_MD_GRADE_LEAK.finditer(canon):
        matched_str = m.group(0).strip()
        prefix = canon[: m.start()]
        if _RE_METRIC_AREA_VOL_UNIT.match(matched_str) and _RE_PRECEDING_NUMBER.search(prefix):
            continue
        if (
            re.fullmatch(r"[md][1-4]", matched_str, re.IGNORECASE)
            and _RE_PRECEDING_SPEC_PREFIX.search(prefix)
        ):
            continue
        violations.append(
            FluffLintViolation(
                category="md_grade_leak",
                matched=matched_str,
                detail="对外严禁暴露内部 M1-M4 / D1-D4 / M级 / D级 评级字样",
            )
        )

    # 5) 强硬无据命令式建议
    for m in _RE_COERCIVE_ADVICE.finditer(compact):
        violations.append(
            FluffLintViolation(
                category="coercive_advice",
                matched=m.group(0).strip(),
                detail="禁止给出无证据支撑的一刀切命令式指令",
            )
        )

    return FluffLintResult(ok=not violations, violations=tuple(violations))
