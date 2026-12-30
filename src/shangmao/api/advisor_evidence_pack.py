"""WO-69 确定性证据包（EvidencePack）与按句/按记录/按域精确数字绑定及原位遮蔽引擎。

核心原则：
1. 复用到位：`EvidencePack` 直接从 `EvidenceRegistry` 的结构化投影遍历结果构建，
   按行/主体粒度拆分为 `L*`（账本）、`R*`（公司红线）、`K*`（授权行业知识卡）、`X*`（专家对标）；
2. 零误杀正常分析 + 零放行无据数字：
   - 合法证据数字精确 Decimal 匹配（元/万元/亿元精确换算，零四舍五入容差）；
   - 未命中数字仅**原位替换为 `〔待核〕`**，绝不整篇作废；
   - `K*`/`X*`/`R*` 永不给 `L*` 或无标签账本句背书；
   - 无效/越权/已撤回 `[ID]` 剥标且整句数字原位遮蔽为 `〔待核〕`；
   - `NULL ≠ 0`：`null`/`pending` 永不参与数字匹配，假 0 子句原位改写为 `待核（原因）`；
   - `chat_history` 送入模型前双向剥除半角与全角引用标签；
3. 派生算术工具 `compute_ledger_arithmetic` 仅接受 `EvidencePack` 内的 `ledger_fact` 引用，
   绝不接受任意数字字面量，输入含 null/pending 或分母为 0 恒返 null + pending。
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

from shangmao.api.advisor_evidence import EvidenceEntry, EvidenceRegistry
from shangmao.api.advisor_knowledge import is_knowledge_card_revoked
from shangmao.api.cockpit_schemas import (
    AdvisorAdvisoryNote,
    AdvisorEvidenceRecord,
    AdvisorEvidenceValue,
    AdvisorNumericSpan,
)
from shangmao.roles.ontology import ROLE_FORBIDDEN_TEXT_PATTERNS, normalize_for_forbidden_scan

EvidenceRecordKind = Literal[
    "ledger_fact",
    "company_rule",
    "knowledge_card",
    "expert_benchmark",
    "derived_scenario",
]
CompletenessState = Literal["verified", "partial", "pending", "unavailable"]

MAX_WIRE_EVIDENCE_RECORDS = 40
MAX_WIRE_VALUES_PER_RECORD = 30
MAX_WIRE_NUMERIC_SPANS = 80
MASK_TOKEN = "〔待核〕"

# ---------------------------------------------------------------------------
# 1. 服务端确定性指标中文标签（透明标注用，不做散文猜词）
# ---------------------------------------------------------------------------
_METRIC_LABELS: dict[str, str] = {
    "net_sales_cents": "净销售额",
    "net_sales_yuan": "净销售额",
    "net_sales": "净销售额",
    "gross_sales_cents": "毛销售额",
    "gross_sales_yuan": "毛销售额",
    "returns_cents": "退货金额",
    "returns_yuan": "退货金额",
    "return_rate_pct": "退货率",
    "true_return_rate_pct": "真实退货率",
    "gross_profit_one_cents": "已核毛利一",
    "gross_profit_one_yuan": "已核毛利一",
    "gross_margin_one_pct": "已核毛利率",
    "gross_profit_two_cents": "毛利二",
    "gross_margin_two_pct": "毛利二率",
    "total_fee_cents": "期间总费用",
    "total_expense_cents": "期间总费用",
    "fee_sales_ratio_pct": "费销比",
    "fee_rate_pct": "费用率",
    "ar_balance_cents": "应收余额",
    "ar_overdue_cents": "超期应收",
    "overdue_amount_cents": "超期应收",
    "ar_days": "应收账期天数",
    "inventory_value_cents": "库存账面估值",
    "inventory_qty": "库存数量",
    "near_expiry_qty": "临期数量",
    "near_expiry_value_cents": "临期库存估值",
    "expired_qty": "过期数量",
    "expired_value_cents": "过期库存估值",
    "missing_expiry_rows": "未维护效期行数",
    "covered_rows": "已维护效期行数",
    "total_rows": "库存总行数",
    "active_stores": "活跃门店数",
    "active_store_count": "活跃门店数",
    "active_sku_count": "活跃商品数",
    "order_count": "订单数",
    "valid_order_count": "有效订单数",
    "return_doc_count": "退货单数",
    "distribution_rate_pct": "铺货率",
    "terminal_base_count": "终端基数",
    "ordered_terminal_count": "下单终端数",
    "roi_pct": "活动 ROI",
    "benefit_cents": "增量收益",
    "investment_cents": "自费净投入",
    "inversion_doc_count": "价格倒挂单数",
    "inversion_loss_cents": "倒挂亏损额",
    "total_active_entities": "开单主体数",
    "credit_limit_cents": "授信额度",
    "collection_cents": "回款金额",
    "rebate_cents": "返利金额",
}

_NEGATIVE_DIRECTION_LEXICON: tuple[str, ...] = (
    "亏损",
    "亏",
    "下降",
    "减少",
    "下滑",
    "下跌",
    "倒挂",
    "缺口",
    "负",
    "降幅",
    "缩水",
    "萎缩",
    "净减",
    "回落",
    "少卖",
    "低于",
    "减亏",
    "负毛利",
    "净流出",
)

# ---------------------------------------------------------------------------
# 2. NFKC 原文索引映射 + 引用标签剥离（含全角与中文方头括号【】）
# ---------------------------------------------------------------------------
_CITATION_TAG_RE = re.compile(
    r"(?:\[(?P<id>(?:P-)?[LKRX]\d+)\]|【(?P<id2>(?:P-)?[LKRX]\d+)】)"
)


def _citation_tag_id(match: re.Match[str]) -> str:
    return match.group("id") or match.group("id2") or ""


_UNICODE_MINUS_CHARS: frozenset[str] = frozenset(
    {"\u2010", "\u2011", "\u2012", "\u2013", "\u2212", "\u2043", "\ufe58", "\ufe63", "\uff0d"}
)


def _nfkc_with_orig_map(text: str) -> tuple[str, list[tuple[int, int]]]:
    """将文本逐字符做 NFKC 归一（同时将全部 Unicode 短横线/连字符/减号归一为 '-'）。"""
    norm_chars: list[str] = []
    span_map: list[tuple[int, int]] = []
    for idx, ch in enumerate(text):
        n = "-" if ch in _UNICODE_MINUS_CHARS else unicodedata.normalize("NFKC", ch)
        for nc in n:
            norm_chars.append(nc)
            span_map.append((idx, idx + 1))
    return "".join(norm_chars), span_map


def _orig_span(
    span_map: Sequence[tuple[int, int]],
    norm_start: int,
    norm_end: int,
    orig_len: int,
) -> tuple[int, int]:
    if not span_map or norm_start >= len(span_map):
        return orig_len, orig_len
    s = span_map[max(0, norm_start)][0]
    e_idx = max(norm_start, min(norm_end - 1, len(span_map) - 1))
    e = span_map[e_idx][1]
    return s, max(s, e)


def strip_citation_tags(text: str) -> str:
    """剥离半角与全角引用标签（如 [L1]、［Ｌ１］、[P-L1]），用于入模前清洗 chat_history。"""
    if not text:
        return ""
    norm, span_map = _nfkc_with_orig_map(text)
    removals: list[tuple[int, int]] = []
    for m in _CITATION_TAG_RE.finditer(norm):
        removals.append(_orig_span(span_map, m.start(), m.end(), len(text)))
    if not removals:
        return text
    parts: list[str] = []
    cursor = 0
    for rs, re_ in removals:
        if rs > cursor:
            parts.append(text[cursor:rs])
        cursor = max(cursor, re_)
    if cursor < len(text):
        parts.append(text[cursor:])
    return "".join(parts)


# ---------------------------------------------------------------------------
# 3. 确定性中文数词与阿拉伯数字抽取器（全覆盖金额/比率/计数/成/折/翻倍/一半）
# ---------------------------------------------------------------------------
_CN_DIGITS: dict[str, int] = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "壹": 1,
    "二": 2,
    "两": 2,
    "贰": 2,
    "貳": 2,
    "三": 3,
    "叁": 3,
    "參": 3,
    "四": 4,
    "肆": 4,
    "五": 5,
    "伍": 5,
    "六": 6,
    "陆": 6,
    "陸": 6,
    "七": 7,
    "柒": 7,
    "八": 8,
    "捌": 8,
    "九": 9,
    "玖": 9,
}
_CN_SMALL_UNITS: dict[str, int] = {
    "十": 10,
    "拾": 10,
    "百": 100,
    "佰": 100,
    "千": 1000,
    "仟": 1000,
}
_CN_NON_NUMERIC_IDIOMS: frozenset[str] = frozenset(
    {
        "一般",
        "一定",
        "一旦",
        "一致",
        "一样",
        "一起",
        "一直",
        "万一",
        "千万",
        "十分",
        "百分",
        "统一",
        "唯一",
        "单一",
        "第一",
        "第二",
        "第三",
        "第四",
        "第五",
        "一切",
        "一带",
        "一并",
        "一贯",
        "一味",
        "一方面",
    }
)


def parse_cn_number(raw: str) -> Decimal | None:
    """将标准中文大小写数词（如 '三十七'、'叁拾柒'、'三点五'、'二万五千'）确定性转为 Decimal。"""
    s = str(raw or "").strip().replace("萬", "万").replace("億", "亿")
    if not s or s in _CN_NON_NUMERIC_IDIOMS:
        return None
    if any(ch not in _CN_DIGITS and ch not in _CN_SMALL_UNITS and ch not in "万亿点" for ch in s):
        return None
    int_part, _, frac_part = s.partition("点")

    def _under_10k(seg: str) -> int | None:
        if not seg:
            return 0
        if all(ch in _CN_DIGITS for ch in seg):
            acc = 0
            for ch in seg:
                acc = acc * 10 + _CN_DIGITS[ch]
            return acc
        total = 0
        cur = 0
        has_d = False
        for ch in seg:
            if ch in _CN_DIGITS:
                cur = _CN_DIGITS[ch]
                has_d = True
            elif ch in _CN_SMALL_UNITS:
                unit_v = _CN_SMALL_UNITS[ch]
                total += (cur if has_d else 1) * unit_v
                cur = 0
                has_d = False
            else:
                return None
        return total + cur

    try:
        int_val = 0
        rem = int_part
        if "亿" in rem:
            hi, _, rem = rem.partition("亿")
            hi_v = _under_10k(hi) if hi else 1
            if hi_v is None:
                return None
            int_val += hi_v * 100_000_000
        if "万" in rem:
            hi, _, rem = rem.partition("万")
            hi_v = _under_10k(hi) if hi else 1
            if hi_v is None:
                return None
            int_val += hi_v * 10_000
        lo_v = _under_10k(rem)
        if lo_v is None:
            return None
        int_val += lo_v
        if frac_part:
            if any(ch not in _CN_DIGITS for ch in frac_part):
                return None
            frac_str = "".join(str(_CN_DIGITS[ch]) for ch in frac_part)
            return Decimal(f"{int_val}.{frac_str}")
        return Decimal(int_val)
    except InvalidOperation:
        return None


# 精确豁免模式（绝不豁免代码块或表格；豁免必须完整覆盖数字）
_EXEMPT_PATTERNS: tuple[re.Pattern[str], ...] = (
    # ISO 日期、年月、短日期区间（12-01~12-06）、中文完整日期、连日、时间点与账龄窗口区间
    re.compile(r"\b\d{4}-\d{1,2}(?:-\d{1,2})?\b"),
    re.compile(r"\b\d{4}/\d{1,2}(?:/\d{1,2})?\b"),
    re.compile(r"(?<!\d)\d{1,2}/\d{1,2}(?:[–—-]\d{1,2}/\d{1,2})?(?!\d)"),
    re.compile(
        r"(?<!\d)(?:0?[1-9]|1[0-2])-(?:0?[1-9]|[12]\d|3[01])"
        r"\s*[~～–—-]\s*(?:0?[1-9]|1[0-2])-(?:0?[1-9]|[12]\d|3[01])(?!\d)"
    ),
    re.compile(r"\d{4}年(?:\d{1,2}月(?:\d{1,2}[日号])?)?"),
    re.compile(r"\d{1,2}月\d{1,2}[日号](?:(?:至|到|[–—-])\d{1,2}[日号])?"),
    re.compile(r"(?<=[、，,])\s*\d{1,2}[日号]"),
    re.compile(r"(?<!\d)\d{1,2}\s*月(?:份|初|中旬|底)?"),
    re.compile(r"\b(?:[01]?\d|2[0-3]):[0-5]\d\b"),
    re.compile(r"\bQ[1-4]\b", re.IGNORECASE),
    re.compile(
        r"第\s*[0-9一二三四五六七八九十]+\s*(?:(?:至|到|-)\s*第?\s*[0-9一二三四五六七八九十]+\s*)?"
        r"(?:周|季度|名|位|点|步|条|项|类|档|层|级|块)"
    ),
    # 榜单/排名 Top N（不误豁免「目前 37 家」「调价前 5.8 元」）与 Markdown 表格首列排名序号
    re.compile(r"\b(?:Top|TOP|top)\s*\d+\s*(?:名|位|大|家|款|品|条)?(?![A-Za-z0-9_.])"),
    re.compile(r"(?<![目当此之以价])前\s*\d+\s*(?:名|位|大)(?![.\d])"),
    re.compile(r"^\|\s*\d{1,2}\s*(?=\|)", re.MULTILINE),
    re.compile(r"(?<!\d)\d{1,3}\s*[-–—]\s*\d{1,3}\s*(?:天|日|名)(?![A-Za-z0-9_])"),
    re.compile(r"(?<!\d)(?:0-30|31-60|61-90|91\+)(?!\d)"),
    re.compile(r"(?<!\d)(?:90|91|60|30|180)\s*(?:\+\s*天|天以上|日以上)"),
    # 编号 / 版本 / 规则 ID / 证据引用标签（含中文方头括号）
    re.compile(r"(?:\[(?:P-)?[LKRX]\d+\]|【(?:P-)?[LKRX]\d+】)"),
    re.compile(r"\bv\d+(?:\.\d+){0,2}\b", re.IGNORECASE),
    re.compile(r"\b(?:SO|RT|PO|AR|AP|INV|DOC|SKU|XJX|XSFH|TH)[-_]?[A-Za-z0-9._-]{2,}\b"),
    re.compile(r"/d/[A-Za-z0-9_/-]+"),
    # 行首或句末列表序号（绝不误豁免冒号后的「活跃门店：37、」），冒号后仅允许 (1) 或 1. 空格
    re.compile(r"(?:^|(?<=[\n。；;]))\s*(?:\(\d{1,2}\)|\d{1,2}[.、)）])(?=\s|[\u4e00-\u9fff])"),
    re.compile(
        r"(?<=[:：])\s*(?:\(\d{1,2}\)(?=\s|[\u4e00-\u9fff])|\d{1,2}\.\s+(?=[\u4e00-\u9fff]))"
    ),
    # 业务规则固定词、包装规格与近 N 天时间窗
    re.compile(
        r"(?:毛利[一二12]|Level\s*[0-4]|五项豁免|1对1|一对一|新品\s*[<＜]?\s*90\s*天|上市不满\s*90\s*天)"
    ),
    re.compile(
        r"(?:千万(?:别|不要|不能|不可|注意|小心|莫|切忌)|百分之百(?:确认|确定|肯定|保证)|[这那哪]一块|一成为)"
    ),
    re.compile(
        r"(?<!\d)(?:\d+\s*[*×xX]\s*)?\d+(?:\.\d+)?\s*(?:mL|ml|ML|kg|KG|g|L)(?![a-z0-9_])"
    ),
    re.compile(r"(?:近|过去|未来|最近)\s*\d+\s*(?:天|日|周|个月|月)"),
    re.compile(r"\bT\+\d+\b"),
)

_ARABIC_NUM_RE = re.compile(
    r"(?:(?P<sign>(?:(?<![^\n])-(?!\s)|(?<=[^\n])-|[+]|(?<![正减])负))\s*)?(?P<curr>¥|￥)\s*"
    r"(?P<cnum>\d+(?:,\d{3})*(?:\.\d+)?)(?:\s*(?P<cscale>亿元|万元|千元|百元|亿|万|元))?(?![A-Za-z0-9_])"
    r"|(?:(?P<sign2>(?:(?<![^\n])-(?!\s)|(?<=[^\n])-|[+]|(?<![正减])负))\s*)?(?<![A-Za-z0-9_.])(?P<unum>\d+(?:,\d{3})*(?:\.\d+)?)"
    r"(?:\s*(?P<unit>亿元|万元|千元|百元|个百分点|百分点|个点|%|亿|万|元|块(?:钱)?|倍|"
    r"[wW]|[kK]|家门店|家客户|家终端|家|笔|单|款|批|行|箱|件|瓶|天|日|个|人|次))?(?![A-Za-z0-9_])"
)

_CN_PCT_RE = re.compile(
    r"(?P<neg>负)?百分之(?P<cn>[零〇一二两三四五六七八九十百千万]+(?:点[零〇一二三四五六七八九]+)?)"
)
_CN_CHENG_RE = re.compile(
    r"(?<![一二两三四五六七八九十百千万亿零〇])"
    r"(?P<cn>[一二两三四五六七八九十](?:点[一二三四五六七八九])?)(?P<unit>成半|成|折)"
)
_CN_UNIT_NUM_RE = re.compile(
    r"(?<![一二两三四五六七八九十百千万亿零〇])"
    r"(?P<neg>负)?(?P<cn>[零〇一二两三四五六七八九十百千万亿]+(?:点[零〇一二三四五六七八九]+)?)\s*"
    r"(?P<unit>亿元|万元|千元|百元|十元|元|块(?:钱)?|万|亿|%|倍|家门店|家客户|家终端|个客户|个门店|个终端|家|笔|单|款|批|行|箱|件|瓶)"
)
_CN_IDIOM_RATIO_RE = re.compile(r"(?:翻倍|翻一番|过半|超半数|一半)")
_METRIC_PROXIMITY_RE = re.compile(
    r"(?:净销|毛销|销售|营收|毛利|利润|退货|销退|应收|欠款|回款|费用|费销|返利|库存|临期|"
    r"过期|滞销|倒挂|铺货|客单|单价|成本|进价|底价|账期|周转|门店|客户|终端|订单|商品|单品|SKU|ROI|GMV|"
    r"sales|revenue|profit|margin|亏损|增长|下降|占比|同比|环比)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class NumericToken:
    norm_start: int
    norm_end: int
    orig_start: int
    orig_end: int
    raw_text: str
    value: Decimal | None  # None 表示模糊定量词（如 过半/超半数）永不精确匹配
    unit_kind: Literal["yuan", "pct", "count", "ratio", "unknown"]
    has_explicit_sign: bool
    is_ledger_metric: bool
    is_wan_unit: bool = False


def _is_exempt(start: int, end: int, spans: Sequence[tuple[int, int]]) -> bool:
    """豁免必须完整覆盖数值区间，绝不允许短子串重叠放行大数。"""
    return any(s <= start and end <= e for s, e in spans)


def _is_covered(start: int, end: int, spans: Sequence[tuple[int, int]]) -> bool:
    """已抽取数值跨度的重叠去重判断。"""
    return any(not (end <= s or start >= e) for s, e in spans)


def _is_safe_exempt_ref(raw: str, *, allow_sku_digits: bool = False) -> bool:
    """仅允许真实单号/条码/商品或门店原名作为豁免源，严禁短纯数字（如 '100'）污染豁免表。"""
    s = str(raw or "").strip()
    if len(s) < 3:
        return False
    if s.isdigit():
        if allow_sku_digits and len(s) >= 6:
            return True
        return len(s) >= 10 or (len(s) >= 6 and s.startswith("0"))
    return any(
        ("A" <= ch <= "Z")
        or ("a" <= ch <= "z")
        or ("\u4e00" <= ch <= "\u9fff")
        or ch in ("-", "_", "/")
        for ch in s
    )


def _is_ascii_alnum(ch: str) -> bool:
    return ("0" <= ch <= "9") or ("A" <= ch <= "Z") or ("a" <= ch <= "z") or ch == "_"


def _find_exempt_spans(norm_text: str, known_source_refs: frozenset[str]) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for pat in _EXEMPT_PATTERNS:
        for m in pat.finditer(norm_text):
            spans.append((m.start(), m.end()))
    tlen = len(norm_text)
    for ref in known_source_refs:
        if not _is_safe_exempt_ref(ref, allow_sku_digits=True):
            continue
        ref_n = unicodedata.normalize("NFKC", ref)
        rlen = len(ref_n)
        if rlen < 3:
            continue
        pos = 0
        while True:
            idx = norm_text.find(ref_n, pos)
            if idx < 0:
                break
            end = idx + rlen
            left_ok = idx == 0 or not _is_ascii_alnum(norm_text[idx - 1])
            right_ok = end == tlen or not _is_ascii_alnum(norm_text[end])
            if left_ok and right_ok:
                spans.append((idx, end))
            pos = idx + 1
    return spans


def extract_numeric_tokens(
    sentence: str,
    known_source_refs: frozenset[str] = frozenset(),
) -> list[NumericToken]:
    """从单句中提取需要证据核验的数值片段（阿拉伯数字 + 中文数词 + 翻倍/一半/过半）。"""
    if not sentence:
        return []
    norm, span_map = _nfkc_with_orig_map(sentence)
    exempt = _find_exempt_spans(norm, known_source_refs)
    covered: list[tuple[int, int]] = []
    tokens: list[NumericToken] = []

    def _add(
        ns: int,
        ne: int,
        val: Decimal | None,
        unit_kind: Literal["yuan", "pct", "count", "ratio", "unknown"],
        has_sign: bool,
        is_ledger: bool,
        *,
        is_wan: bool = False,
    ) -> None:
        if _is_exempt(ns, ne, exempt) or _is_covered(ns, ne, covered):
            return
        os_, oe_ = _orig_span(span_map, ns, ne, len(sentence))
        covered.append((ns, ne))
        tokens.append(
            NumericToken(
                norm_start=ns,
                norm_end=ne,
                orig_start=os_,
                orig_end=oe_,
                raw_text=sentence[os_:oe_],
                value=val,
                unit_kind=unit_kind,
                has_explicit_sign=has_sign,
                is_ledger_metric=is_ledger,
                is_wan_unit=is_wan,
            )
        )

    # 1) 阿拉伯数字
    for m in _ARABIC_NUM_RE.finditer(norm):
        ns, ne = m.start(), m.end()
        if _is_exempt(ns, ne, exempt):
            continue
        if m.group("curr"):
            sign = (m.group("sign") or "").strip()
            raw_num = m.group("cnum").replace(",", "")
            scale = m.group("cscale") or ""
            try:
                dec = Decimal(raw_num)
            except InvalidOperation:
                continue
            if sign in {"-", "负"}:
                dec = -dec
            if "亿" in scale:
                dec *= Decimal("100000000")
            elif "万" in scale:
                dec *= Decimal("10000")
            elif "千" in scale:
                dec *= Decimal("1000")
            elif "百" in scale:
                dec *= Decimal("100")
            _add(ns, ne, dec, "yuan", bool(sign), True, is_wan=("万" in scale))
            continue

        sign = (m.group("sign2") or "").strip()
        raw_num = m.group("unum").replace(",", "")
        unit = m.group("unit") or ""
        try:
            dec = Decimal(raw_num)
        except InvalidOperation:
            continue
        if sign in {"-", "负"}:
            dec = -dec
        ul = unit.lower()

        if unit in {"%", "百分点", "个百分点", "个点"}:
            _add(ns, ne, dec, "pct", bool(sign), True)
        elif unit in {"亿元", "万元", "千元", "百元", "亿", "万", "元", "块", "块钱"}:
            if "亿" in unit:
                dec *= Decimal("100000000")
            elif "万" in unit:
                dec *= Decimal("10000")
            elif "千" in unit:
                dec *= Decimal("1000")
            elif "百" in unit:
                dec *= Decimal("100")
            _add(ns, ne, dec, "yuan", bool(sign), True, is_wan=("万" in unit))
        elif ul in {"w", "k"}:
            dec *= Decimal("10000") if ul == "w" else Decimal("1000")
            _add(ns, ne, dec, "unknown", bool(sign), True, is_wan=(ul == "w"))
        elif unit == "倍":
            _add(ns, ne, dec, "ratio", bool(sign), True)
        elif unit in {
            "家门店",
            "家客户",
            "家终端",
            "家",
            "笔",
            "单",
            "款",
            "批",
            "行",
            "箱",
            "件",
            "瓶",
        }:
            _add(ns, ne, dec, "count", bool(sign), True)
        elif unit in {"天", "日", "个", "人", "次"}:
            ctx_window = norm[max(0, ns - 16) : min(len(norm), ne + 12)]
            if _METRIC_PROXIMITY_RE.search(ctx_window):
                _add(ns, ne, dec, "count", bool(sign), True)
        else:
            # 表格单元格（含 | / \t）或紧邻业务指标词时纳管，避免误伤普通序数和步骤编号
            ctx_window = norm[max(0, ns - 20) : min(len(norm), ne + 12)]
            if "|" in norm or "\t" in norm or _METRIC_PROXIMITY_RE.search(ctx_window):
                _add(ns, ne, dec, "unknown", bool(sign), True)

    # 2) 中文百分比（百分之三十五 / 负百分之十二）
    for m in _CN_PCT_RE.finditer(norm):
        cn_dec = parse_cn_number(m.group("cn"))
        if cn_dec is not None:
            has_neg = bool(m.group("neg"))
            if has_neg:
                cn_dec = -cn_dec
            _add(m.start(), m.end(), cn_dec, "pct", has_neg, True)

    # 3) 中文成/折（六成 -> 60%，六成半 -> 65%，八折 -> 80%）
    for m in _CN_CHENG_RE.finditer(norm):
        cn_dec = parse_cn_number(m.group("cn"))
        if cn_dec is None:
            continue
        unit = m.group("unit")
        val = cn_dec * Decimal("10") + Decimal("5") if unit == "成半" else cn_dec * Decimal("10")
        _add(m.start(), m.end(), val, "pct", False, True)

    # 4) 中文带单位数词（三十七万元 / 负三千二百元 / 五百块 / 两百家门店）
    _cn_always_units = {
        "亿元",
        "万元",
        "千元",
        "百元",
        "十元",
        "元",
        "块钱",
        "万",
        "亿",
        "%",
        "倍",
    }
    for m in _CN_UNIT_NUM_RE.finditer(norm):
        cn_txt = m.group("cn")
        unit = m.group("unit")
        has_neg = bool(m.group("neg"))
        if cn_txt in {"一", "两", "几"} and unit not in _cn_always_units:
            continue
        cn_dec = parse_cn_number(cn_txt)
        if cn_dec is None:
            continue
        if has_neg:
            cn_dec = -cn_dec
        if unit == "%":
            _add(m.start(), m.end(), cn_dec, "pct", has_neg, True)
        elif unit in {"亿元", "万元", "千元", "百元", "十元", "元", "块", "块钱", "万", "亿"}:
            if "亿" in unit:
                cn_dec *= Decimal("100000000")
            elif "万" in unit:
                cn_dec *= Decimal("10000")
            elif "千" in unit:
                cn_dec *= Decimal("1000")
            elif "百" in unit:
                cn_dec *= Decimal("100")
            elif "十" in unit:
                cn_dec *= Decimal("10")
            _add(m.start(), m.end(), cn_dec, "yuan", has_neg, True)
        elif unit == "倍":
            _add(m.start(), m.end(), cn_dec, "ratio", has_neg, True)
        else:
            ctx_window = norm[max(0, m.start() - 12) : min(len(norm), m.end() + 10)]
            if _METRIC_PROXIMITY_RE.search(ctx_window) or abs(cn_dec) >= Decimal("10"):
                _add(m.start(), m.end(), cn_dec, "count", has_neg, True)

    # 5) 翻倍 / 一半 / 过半 / 超半数（R2 P1-5）
    for m in _CN_IDIOM_RATIO_RE.finditer(norm):
        word = m.group(0)
        if not _METRIC_PROXIMITY_RE.search(norm):
            continue
        if word in {"翻倍", "翻一番"}:
            _add(m.start(), m.end(), Decimal("2"), "ratio", False, True)
        elif word == "一半":
            _add(m.start(), m.end(), Decimal("50"), "pct", False, True)
        else:
            _add(m.start(), m.end(), None, "pct", False, True)

    tokens.sort(key=lambda t: t.orig_start)
    return tokens


# ---------------------------------------------------------------------------
# 4. EvidencePack 内存模型与构建器（复用 EvidenceRegistry 投影遍历）
# ---------------------------------------------------------------------------
@dataclass
class InternalEvidenceValue:
    metric_key: str
    metric_label: str
    entity_key: str
    entity_label: str
    unit: str
    exact_value: Decimal | None  # 归一单位后的精确 Decimal（元 / % / 计数 / 比率），null 为 None
    unit_kind: Literal["yuan", "pct", "count", "ratio", "unknown"]
    display_forms: tuple[str, ...]
    completeness: CompletenessState = "verified"
    pending_reason: str = ""
    domain: Literal[
        "ledger_fact",
        "knowledge_reference",
        "derived_scenario",
        "company_rule",
        "expert_benchmark",
    ] = "ledger_fact"
    json_path: str = ""

    def to_wire(self) -> AdvisorEvidenceValue:
        val_str: str | None = None
        if self.exact_value is not None and self.completeness == "verified":
            val_str = format(self.exact_value.normalize(), "f")
            if "." in val_str:
                val_str = val_str.rstrip("0").rstrip(".") or "0"
        return AdvisorEvidenceValue(
            metric_key=self.metric_key[:100],
            metric_label=self.metric_label[:120],
            entity_key=self.entity_key[:160],
            entity_label=self.entity_label[:160],
            unit=self.unit[:32],
            value=val_str,
            display_forms=list(self.display_forms[:8]),
            completeness=self.completeness,
            pending_reason=self.pending_reason[:160],
            domain=self.domain,
        )


@dataclass
class InternalEvidenceRecord:
    evidence_id: str
    kind: EvidenceRecordKind
    source_tool: str
    source_ref: str = ""
    period: str = ""
    is_baseline_period: bool = False
    version: str = ""
    content_sha256: str = ""
    status: Literal["active", "archived", "revoked", "superseded"] = "active"
    completeness: CompletenessState = "verified"
    pending_reason: str = ""
    citation_restricted: bool = False
    lineage: tuple[str, ...] = ()
    summary: str = ""
    as_of: str = ""
    card_id: str = ""
    rule_code: str = ""
    authority_level: str = ""
    is_arithmetic_derived: bool = False
    operand_entity_labels: tuple[str, ...] = ()
    key_values: list[InternalEvidenceValue] = field(default_factory=list)

    def to_wire(self, *, max_values: int = MAX_WIRE_VALUES_PER_RECORD) -> AdvisorEvidenceRecord:
        if self.status != "active":
            return AdvisorEvidenceRecord(
                evidence_id=self.evidence_id,
                kind=self.kind,
                source_tool=self.source_tool[:80],
                source_ref=self.source_ref[:256],
                period=self.period[:80],
                version=self.version[:80],
                content_sha256=self.content_sha256[:64],
                status=self.status,
                completeness="unavailable",
                pending_reason=(self.pending_reason or "已撤回或停用")[:160],
                citation_restricted=self.citation_restricted,
                lineage=list(self.lineage[:12]),
                summary="该知识卡已撤回或停用，内容已脱敏",
                key_values=[],
            )
        return AdvisorEvidenceRecord(
            evidence_id=self.evidence_id,
            kind=self.kind,
            source_tool=self.source_tool[:80],
            source_ref=self.source_ref[:256],
            period=self.period[:80],
            version=self.version[:80],
            content_sha256=self.content_sha256[:64],
            status=self.status,
            completeness=self.completeness,
            pending_reason=self.pending_reason[:160],
            citation_restricted=self.citation_restricted,
            lineage=list(self.lineage[:12]),
            summary=self.summary[:320],
            key_values=[v.to_wire() for v in self.key_values[:max_values]],
        )


@dataclass
class EvidencePack:
    records: list[InternalEvidenceRecord] = field(default_factory=list)
    known_source_refs: set[str] = field(default_factory=set)
    pending_reasons: list[str] = field(default_factory=list)
    _counters: dict[str, int] = field(default_factory=lambda: {"L": 0, "R": 0, "K": 0, "X": 0})

    def next_id(self, prefix: Literal["L", "R", "K", "X"]) -> str:
        self._counters[prefix] = self._counters.get(prefix, 0) + 1
        return f"{prefix}{self._counters[prefix]}"

    @property
    def records_by_id(self) -> dict[str, InternalEvidenceRecord]:
        return {r.evidence_id: r for r in self.records}

    @property
    def has_ledger_facts(self) -> bool:
        return any(
            r.kind == "ledger_fact" and r.status == "active" and r.key_values
            for r in self.records
        )

    @property
    def has_pending_gaps(self) -> bool:
        if self.pending_reasons:
            return True
        return any(
            r.completeness in {"pending", "partial", "unavailable"}
            or any(v.completeness != "verified" or v.exact_value is None for v in r.key_values)
            for r in self.records
        )

    def add_record(self, rec: InternalEvidenceRecord) -> InternalEvidenceRecord:
        self.records.append(rec)
        if rec.source_ref and _is_safe_exempt_ref(rec.source_ref):
            self.known_source_refs.add(rec.source_ref)
        if rec.card_id and _is_safe_exempt_ref(rec.card_id):
            self.known_source_refs.add(rec.card_id)
        return rec

    def to_wire_records(
        self,
        *,
        cited_ids: Sequence[str] = (),
        max_records: int = MAX_WIRE_EVIDENCE_RECORDS,
        max_values_per_record: int = MAX_WIRE_VALUES_PER_RECORD,
    ) -> list[AdvisorEvidenceRecord]:
        """出站裁剪：完整包用于校验，下发前端前按「已引用 > R* > L* > K*/X*」裁剪。"""
        cited_set = set(cited_ids)
        ranked = sorted(
            enumerate(self.records),
            key=lambda pair: (
                0 if pair[1].evidence_id in cited_set else 1,
                0
                if pair[1].kind == "company_rule"
                else (1 if pair[1].kind in {"ledger_fact", "derived_scenario"} else 2),
                pair[0],
            ),
        )
        return [
            rec.to_wire(max_values=max_values_per_record)
            for _, rec in ranked[:max_records]
        ]


def _normalize_entry_value(
    entry: EvidenceEntry,
) -> tuple[Decimal, Literal["yuan", "pct", "count", "ratio", "unknown"], tuple[str, ...]]:
    unit = str(entry.unit or "").strip().lower()
    val = entry.value
    forms: list[str] = []

    def _clean_str(d: Decimal) -> str:
        s = format(d, "f")
        if "." in s:
            s = s.rstrip("0").rstrip(".") or "0"
        return s

    if unit == "cents":
        yuan = val / Decimal("100")
        forms.append(f"{_clean_str(yuan)}元")
        wan = yuan / Decimal("10000")
        if wan == wan.quantize(Decimal("0.0001")):
            forms.append(f"{_clean_str(wan)}万元")
        return yuan, "yuan", tuple(dict.fromkeys(forms))
    if unit == "yuan":
        forms.append(f"{_clean_str(val)}元")
        wan = val / Decimal("10000")
        if wan == wan.quantize(Decimal("0.0001")):
            forms.append(f"{_clean_str(wan)}万元")
        return val, "yuan", tuple(dict.fromkeys(forms))
    if unit in {"percent", "pct", "pp"}:
        forms.append(f"{_clean_str(val)}%")
        return val, "pct", tuple(dict.fromkeys(forms))
    if unit in {"ratio", "fraction"}:
        forms.append(_clean_str(val))
        return val, "ratio", tuple(dict.fromkeys(forms))
    if unit in {"count", "days", "row"}:
        forms.append(_clean_str(val))
        return val, "count", tuple(dict.fromkeys(forms))
    forms.append(_clean_str(val))
    return val, "unknown", tuple(dict.fromkeys(forms))


_ROW_PREFIX_RE = re.compile(r"^(.*\[\d+\])(?:\.|$)")


def _row_group_prefix(json_path: str) -> str:
    m = _ROW_PREFIX_RE.match(json_path)
    return m.group(1) if m else "$"


def _format_period(ps: str, pe: str, aod: str) -> str:
    if ps and pe:
        return f"{ps}..{pe}"
    if aod:
        return f"as_of:{aod}"
    return ""


def _metric_label(metric_key: str) -> str:
    if metric_key in _METRIC_LABELS:
        return _METRIC_LABELS[metric_key]
    for suffix in ("_cents", "_yuan", "_pct", "_count"):
        if metric_key.endswith(suffix):
            stem = metric_key[: -len(suffix)]
            for cand in (metric_key, stem):
                if cand in _METRIC_LABELS:
                    return _METRIC_LABELS[cand]
    return metric_key


def _text_safe_for_wire(text_val: str, role: str) -> bool:
    if not text_val:
        return True
    pat = ROLE_FORBIDDEN_TEXT_PATTERNS.get(role)
    return not (
        pat is not None
        and (
            pat.search(text_val) is not None
            or pat.search(normalize_for_forbidden_scan(text_val)) is not None
        )
    )


def _collect_source_refs_from_payload(node: Any, out: set[str], depth: int = 0) -> None:
    if depth > 6:
        return
    if isinstance(node, Mapping):
        for k, v in node.items():
            kl = str(k).lower()
            if isinstance(v, str) and v.strip():
                vs = v.strip()
                if kl in {"sku", "canonical_sku"}:
                    if _is_safe_exempt_ref(vs, allow_sku_digits=True):
                        out.add(vs)
                elif kl in {
                    "doc_no",
                    "doc_ref",
                    "order_no",
                    "return_no",
                    "source_ref",
                    "license_ref",
                    "card_id",
                    "external_code",
                    "href",
                    "product_name",
                    "customer_name",
                    "store_name",
                    "entity_name",
                    "sku_name",
                    "name",
                } and _is_safe_exempt_ref(vs):
                    out.add(vs)
            elif isinstance(v, (Mapping, list)):
                _collect_source_refs_from_payload(v, out, depth + 1)
    elif isinstance(node, list):
        for item in node[:100]:
            _collect_source_refs_from_payload(item, out, depth + 1)


def _collect_pending_values_from_payload(
    tool_name: str,
    payload: Mapping[str, Any],
) -> list[InternalEvidenceValue]:
    """从工具返回载荷显式提取 null/pending 缺口字段，保证 NULL ≠ 0 在证据包中一等公民化。"""
    out: list[InternalEvidenceValue] = []
    data = payload.get("data") if isinstance(payload.get("data"), Mapping) else payload
    if not isinstance(data, Mapping):
        return out
    cov = data.get("expiry_coverage")
    if isinstance(cov, Mapping):
        missing_rows = cov.get("missing_expiry_rows")
        if isinstance(missing_rows, int) and missing_rows > 0:
            out.append(
                InternalEvidenceValue(
                    metric_key="expiry_status",
                    metric_label="效期/临期状态",
                    entity_key="company",
                    entity_label="全公司",
                    unit="status",
                    exact_value=None,
                    unit_kind="unknown",
                    display_forms=(),
                    completeness="pending",
                    pending_reason=f"{missing_rows} 行库存未维护效期，临期/过期状态待核（非 0 批）",
                    domain="ledger_fact",
                )
            )
    if tool_name == "get_roi_analysis":
        roi_status = str(data.get("roi_status") or "")
        if (roi_status and roi_status != "ok") or data.get("roi_pct") is None:
            out.append(
                InternalEvidenceValue(
                    metric_key="roi_pct",
                    metric_label="活动 ROI",
                    entity_key="company",
                    entity_label="活动复盘",
                    unit="pct",
                    exact_value=None,
                    unit_kind="pct",
                    display_forms=(),
                    completeness="pending",
                    pending_reason=f"活动 ROI 状态为 {roi_status or 'missing'}，未补零",
                    domain="ledger_fact",
                )
            )
    kpi = data.get("kpi")
    if isinstance(kpi, Mapping):
        for k, v in kpi.items():
            if v is None and str(k) in _METRIC_LABELS:
                out.append(
                    InternalEvidenceValue(
                        metric_key=str(k),
                        metric_label=_metric_label(str(k)),
                        entity_key="company",
                        entity_label="全公司",
                        unit="pct" if str(k).endswith("_pct") else "yuan",
                        exact_value=None,
                        unit_kind="pct" if str(k).endswith("_pct") else "yuan",
                        display_forms=(),
                        completeness="pending",
                        pending_reason="账本该指标当前缺失/待核（NULL ≠ 0）",
                        domain="ledger_fact",
                    )
                )
    return out


def register_company_rules_into_pack(
    pack: EvidencePack,
    authoritative_company_rules: Sequence[Any],
    *,
    viewer_role: str = "boss",
) -> list[str]:
    """将当前生效且符合岗位可见性的公司红线注册为 R* 记录（固化 rule_code/version/sha256）。"""
    added: list[str] = []
    seen_rules = {r.source_ref for r in pack.records if r.kind == "company_rule" and r.source_ref}
    for rule_item in authoritative_company_rules:
        if getattr(rule_item, "kind", "") != "company_rule":
            continue
        sref = str(getattr(rule_item, "source_ref", "") or "").strip()
        if sref and sref in seen_rules:
            continue
        title = str(getattr(rule_item, "title", "") or "").strip()
        summary = str(getattr(rule_item, "summary", "") or "").strip()
        if not _text_safe_for_wire(f"{title} {summary}", viewer_role):
            continue
        if sref:
            seen_rules.add(sref)
        rule_code = (
            sref.removeprefix("judgment_rule:") if sref.startswith("judgment_rule:") else sref
        )
        auth_level = str(getattr(rule_item, "_authority_level", "") or "").strip().lower()
        if not auth_level:
            lbl = str(getattr(rule_item, "authority_label", "") or "")
            auth_level = (
                "safety_floor"
                if ("资金安全带" in lbl or "安全带" in lbl or "Level 0" in lbl)
                else "company_rule"
            )
        rule_ver = str(getattr(rule_item, "_rule_version", "") or "").strip()
        if not rule_ver:
            m_ver = re.search(
                r"v(\d+(?:\.\d+)*)", str(getattr(rule_item, "authority_label", "") or "")
            )
            rule_ver = m_ver.group(1) if m_ver else "1"
        rule_sha = str(getattr(rule_item, "_rule_sha256", "") or "").strip()
        if not rule_sha:
            rule_sha = hashlib.sha256(
                f"{rule_code}|{rule_ver}|{auth_level}|{summary}".encode()
            ).hexdigest()
        eid = pack.next_id("R")
        pack.add_record(
            InternalEvidenceRecord(
                evidence_id=eid,
                kind="company_rule",
                source_tool="hydrate_advisor_knowledge",
                source_ref=sref or f"judgment_rule:{eid}",
                version=rule_ver,
                content_sha256=rule_sha,
                status="active",
                rule_code=rule_code,
                authority_level=auth_level,
                summary=f"{title}：{summary}"[:320],
            )
        )
        added.append(eid)
    return added


def build_evidence_pack(
    *,
    evidence: EvidenceRegistry,
    executed: Sequence[tuple[str, Mapping[str, Any], Any]] = (),
    authoritative_company_rules: Sequence[Any] = (),
    viewer_role: str = "boss",
    extra_pending_reasons: Sequence[str] = (),
) -> EvidencePack:
    """从本轮 EvidenceRegistry 投影、工具结果与生效公司规矩构建完整 EvidencePack。"""
    pack = EvidencePack()
    for reason in extra_pending_reasons:
        if reason and reason not in pack.pending_reasons:
            pack.pending_reasons.append(reason)

    entries_by_tool: dict[str, list[EvidenceEntry]] = {}
    for entry in evidence.entries:
        entries_by_tool.setdefault(entry.tool, []).append(entry)

    seen_tools: set[str] = set()
    for tool_name, payload, _narrow in executed:
        if not isinstance(payload, Mapping) or payload.get("error"):
            continue
        t_entries = entries_by_tool.get(tool_name, []) if tool_name not in seen_tools else []
        seen_tools.add(tool_name)
        register_tool_entries_into_pack(
            pack,
            tool_name=tool_name,
            new_entries=t_entries,
            payload=payload,
            viewer_role=viewer_role,
            baseline_periods=frozenset(evidence.baseline_periods),
        )
    for tool_name, t_entries in entries_by_tool.items():
        if tool_name not in seen_tools:
            register_tool_entries_into_pack(
                pack,
                tool_name=tool_name,
                new_entries=t_entries,
                payload={},
                viewer_role=viewer_role,
                baseline_periods=frozenset(evidence.baseline_periods),
            )

    register_company_rules_into_pack(
        pack, authoritative_company_rules, viewer_role=viewer_role
    )
    return pack


def refresh_pack_revocations(
    pack: EvidencePack,
    *,
    tenant_id: str,
    config_dir: Path | None = None,
    as_of_date: date | None = None,
) -> list[str]:
    """最终出站前对证据包内所有 K* 知识卡做二次撤回复核（消除 TOCTOU 窗口）。"""
    revoked_eids: list[str] = []
    for rec in pack.records:
        if rec.kind != "knowledge_card" or not rec.card_id:
            continue
        is_rev, reason = is_knowledge_card_revoked(
            rec.card_id,
            tenant_id=tenant_id,
            config_dir=config_dir,
            as_of_date=as_of_date,
        )
        if is_rev:
            rec.status = "revoked"
            rec.pending_reason = reason[:160]
            revoked_eids.append(rec.evidence_id)
    return revoked_eids


# ---------------------------------------------------------------------------
# 5. 参考引用专用确定性派生算术工具 compute_ledger_arithmetic（严格遵循 R2 P0-A）
# ---------------------------------------------------------------------------
_ARITH_OP_SYMBOLS: dict[str, str] = {
    "add": "+",
    "subtract": "-",
    "multiply": "×",
    "divide": "÷",
    "ratio_pct": "占比%",
    "diff_pct": "变化率%",
}
_ALLOWED_REF_KEYS: frozenset[str] = frozenset({"evidence_id", "metric_key", "entity_key"})


def _resolve_arithmetic_operand(
    pack: EvidencePack,
    operand: Any,
) -> tuple[InternalEvidenceRecord | None, InternalEvidenceValue | None, str]:
    """严禁接受任意数字字面量：入参只能是 EvidencePack 内 ledger_fact 的结构化引用。"""
    if not isinstance(operand, Mapping):
        return None, None, "operand_must_be_reference_object"
    unknown_keys = set(operand.keys()) - _ALLOWED_REF_KEYS
    if unknown_keys:
        return None, None, f"forbidden_literal_or_unknown_keys:{','.join(sorted(unknown_keys))}"
    eid = str(operand.get("evidence_id") or "").strip()
    mkey = str(operand.get("metric_key") or "").strip()
    ekey = str(operand.get("entity_key") or "").strip()
    if not eid or not mkey:
        return None, None, "missing_evidence_id_or_metric_key"
    rec = pack.records_by_id.get(eid)
    if rec is None:
        return None, None, f"unknown_evidence_id:{eid}"
    if rec.kind != "ledger_fact" or rec.status != "active":
        return None, None, f"non_ledger_or_inactive_operand:{eid}"
    candidate_keys = [mkey]
    if mkey.endswith("_cents"):
        candidate_keys.append(mkey.removesuffix("_cents") + "_yuan")
    elif mkey.endswith("_yuan"):
        candidate_keys.append(mkey.removesuffix("_yuan") + "_cents")
    for ck in candidate_keys:
        for kv in rec.key_values:
            if kv.metric_key != ck:
                continue
            if ekey and kv.entity_key != ekey:
                continue
            return rec, kv, ""
    return rec, None, f"metric_not_found:{eid}.{mkey}"


def compute_ledger_arithmetic(
    pack: EvidencePack,
    *,
    operation: str,
    left: Mapping[str, Any],
    right: Mapping[str, Any],
) -> dict[str, Any]:
    """确定性引用算术工具（P0-A 六铁律）：
    1. 严禁字面量，仅接受 (evidence_id, metric_key, entity_key) 引用；
    2. 仅从 ledger_fact 记录取值，绝不借假设洗白；
    3. metric_label 由服务端按公式自动生成；
    4. 任一输入为 null/pending 或分母为 0 恒返 null + pending；
    5. 显式写入 lineage；
    6. 已在工具白名单中排除出 ledger_first。
    """
    op = str(operation or "").strip().lower()
    if op not in _ARITH_OP_SYMBOLS:
        return {"error": "invalid_operation", "message": f"不支持的算术操作：{op}"}

    l_rec, l_val, l_err = _resolve_arithmetic_operand(pack, left)
    if l_err or l_rec is None or l_val is None:
        return {"error": "invalid_left_reference", "message": l_err or "左侧引用无效"}

    r_rec, r_val, r_err = _resolve_arithmetic_operand(pack, right)
    if r_err or r_rec is None or r_val is None:
        return {"error": "invalid_right_reference", "message": r_err or "右侧引用无效"}

    lineage = tuple(dict.fromkeys((l_rec.evidence_id, r_rec.evidence_id)))
    op_sym = _ARITH_OP_SYMBOLS[op]
    server_label = (
        f"{l_rec.evidence_id}.{l_val.metric_label} {op_sym} "
        f"{r_rec.evidence_id}.{r_val.metric_label}"
    )
    same_entity = (
        l_val.entity_key == r_val.entity_key and l_val.entity_label == r_val.entity_label
    )
    if same_entity:
        res_entity_key = l_val.entity_key
        res_entity_label = l_val.entity_label
        operand_entities: tuple[str, ...] = (
            (l_val.entity_label,)
            if l_val.entity_label and l_val.entity_label != "全公司"
            else ()
        )
    else:
        res_entity_key = f"derived:{l_val.entity_key}:{op}:{r_val.entity_key}"
        res_entity_label = f"派生运算({l_val.entity_label} {op_sym} {r_val.entity_label})"
        operand_entities = tuple(
            dict.fromkeys(
                lbl
                for lbl in (l_val.entity_label, r_val.entity_label)
                if lbl and lbl != "全公司"
            )
        )
    new_eid = pack.next_id("L")

    # 任一输入 null / pending -> 恒返 null + pending（不变量 #2）
    if (
        l_val.completeness != "verified"
        or l_val.exact_value is None
        or r_val.completeness != "verified"
        or r_val.exact_value is None
    ):
        reason = "输入证据含待核或缺失项，未补零计算"
        kv = InternalEvidenceValue(
            metric_key=f"derived_{op}",
            metric_label=server_label,
            entity_key=res_entity_key,
            entity_label=res_entity_label,
            unit=l_val.unit,
            exact_value=None,
            unit_kind=l_val.unit_kind,
            display_forms=(),
            completeness="pending",
            pending_reason=reason,
            domain="ledger_fact",
        )
        rec = pack.add_record(
            InternalEvidenceRecord(
                evidence_id=new_eid,
                kind="ledger_fact",
                source_tool="compute_ledger_arithmetic",
                source_ref=f"arithmetic:{'+'.join(lineage)}",
                completeness="pending",
                pending_reason=reason,
                lineage=lineage,
                is_arithmetic_derived=True,
                operand_entity_labels=operand_entities,
                summary=f"{server_label} = 待核（{reason}）",
                key_values=[kv],
            )
        )
        return {
            "tool": "compute_ledger_arithmetic",
            "status": "pending",
            "evidence_id": rec.evidence_id,
            "metric_label": server_label,
            "value": None,
            "completeness": "pending",
            "pending_reason": reason,
            "lineage": list(lineage),
        }

    lv = l_val.exact_value
    rv = r_val.exact_value

    if op in {"add", "subtract"}:
        if l_val.unit_kind != r_val.unit_kind:
            return {
                "error": "unit_mismatch",
                "message": f"单位不一致（{l_val.unit_kind} vs {r_val.unit_kind}），无法加减",
            }
        res_dec = lv + rv if op == "add" else lv - rv
        res_unit_kind = l_val.unit_kind
        res_unit = "yuan" if res_unit_kind == "yuan" else l_val.unit
    elif op == "multiply":
        if (l_val.unit_kind == "yuan" and r_val.unit_kind == "yuan") or (
            l_val.unit_kind == "pct" and r_val.unit_kind == "pct"
        ):
            return {
                "error": "unit_mismatch",
                "message": f"不支持相同量纲相乘（{l_val.unit_kind} × {r_val.unit_kind}）",
            }
        if (l_val.unit_kind == "yuan" and r_val.unit_kind == "pct") or (
            l_val.unit_kind == "pct" and r_val.unit_kind == "yuan"
        ):
            res_dec = (lv * rv / Decimal("100")).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            res_unit_kind, res_unit = "yuan", "yuan"
        elif "yuan" in {l_val.unit_kind, r_val.unit_kind} and (
            "count" in {l_val.unit_kind, r_val.unit_kind}
            or "ratio" in {l_val.unit_kind, r_val.unit_kind}
        ):
            res_dec = (lv * rv).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            res_unit_kind, res_unit = "yuan", "yuan"
        else:
            res_dec = (lv * rv).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
            res_unit_kind, res_unit = "ratio", "ratio"
    else:
        if op == "diff_pct" and l_val.unit_kind != r_val.unit_kind:
            return {
                "error": "unit_mismatch",
                "message": f"单位不一致（{l_val.unit_kind} vs {r_val.unit_kind}），无法计算变化率",
            }
        # divide / ratio_pct / diff_pct：分母为 0 恒返 null + pending
        if rv == Decimal("0"):
            reason = "分母为 0，比率无法计算"
            kv = InternalEvidenceValue(
                metric_key=f"derived_{op}",
                metric_label=server_label,
                entity_key=res_entity_key,
                entity_label=res_entity_label,
                unit="pct" if op in {"ratio_pct", "diff_pct"} else "ratio",
                exact_value=None,
                unit_kind="pct" if op in {"ratio_pct", "diff_pct"} else "ratio",
                display_forms=(),
                completeness="pending",
                pending_reason=reason,
                domain="ledger_fact",
            )
            rec = pack.add_record(
                InternalEvidenceRecord(
                    evidence_id=new_eid,
                    kind="ledger_fact",
                    source_tool="compute_ledger_arithmetic",
                    source_ref=f"arithmetic:{'+'.join(lineage)}",
                    completeness="pending",
                    pending_reason=reason,
                    lineage=lineage,
                    is_arithmetic_derived=True,
                    operand_entity_labels=operand_entities,
                    summary=f"{server_label} = 待核（{reason}）",
                    key_values=[kv],
                )
            )
            return {
                "tool": "compute_ledger_arithmetic",
                "status": "pending",
                "evidence_id": rec.evidence_id,
                "metric_label": server_label,
                "value": None,
                "completeness": "pending",
                "pending_reason": reason,
                "lineage": list(lineage),
            }
        if op == "ratio_pct":
            res_dec = ((lv / rv) * Decimal("100")).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            res_unit_kind, res_unit = "pct", "pct"
        elif op == "diff_pct":
            res_dec = (((lv - rv) / abs(rv)) * Decimal("100")).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            res_unit_kind, res_unit = "pct", "pct"
        else:
            res_dec = (lv / rv).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
            res_unit_kind, res_unit = "ratio", "ratio"

    val_clean = format(res_dec, "f")
    if "." in val_clean:
        val_clean = val_clean.rstrip("0").rstrip(".") or "0"
    disp = f"{val_clean}%" if res_unit_kind == "pct" else (
        f"{val_clean}元" if res_unit_kind == "yuan" else val_clean
    )
    kv = InternalEvidenceValue(
        metric_key=f"derived_{op}",
        metric_label=server_label,
        entity_key=res_entity_key,
        entity_label=res_entity_label,
        unit=res_unit,
        exact_value=res_dec,
        unit_kind=res_unit_kind,
        display_forms=(disp,),
        completeness="verified",
        domain="ledger_fact",
    )
    rec = pack.add_record(
        InternalEvidenceRecord(
            evidence_id=new_eid,
            kind="ledger_fact",
            source_tool="compute_ledger_arithmetic",
            source_ref=f"arithmetic:{'+'.join(lineage)}",
            completeness="verified",
            lineage=lineage,
            is_arithmetic_derived=True,
            operand_entity_labels=operand_entities,
            summary=f"{server_label} = {disp}",
            key_values=[kv],
        )
    )
    return {
        "tool": "compute_ledger_arithmetic",
        "status": "ok",
        "evidence_id": rec.evidence_id,
        "metric_label": server_label,
        "value": val_clean,
        "display": disp,
        "unit": res_unit,
        "completeness": "verified",
        "lineage": list(lineage),
    }


# ---------------------------------------------------------------------------
# 6. 按句/按记录/按域精确 Decimal 绑定 + 原位遮蔽 〔待核〕
# ---------------------------------------------------------------------------
_SENTENCE_BOUNDARY_RE = re.compile(r"[^。！？；\n]+[。！？；\n]*")
_CLAUSE_BOUNDARY_RE = re.compile(r"[^，,;；。！？\n]+[，,;；。！？\n]*")


_POSITIVE_LOSS_KEY_RE = re.compile(r"(?:loss|inversion|gap|deficit)", re.IGNORECASE)
_BASIC_NEG_FLIP_RE = re.compile(r"(?<![未无不非零])(?:亏损|净亏|负毛利|下降|下跌|下滑|减少)")


def _decimal_exact_match(
    tok: NumericToken,
    cand: InternalEvidenceValue,
    sentence_text: str,
    *,
    clause_text: str = "",
) -> bool:
    """严格 Decimal 匹配（零容差；负值绝对值仅允许同子句带负向词；正值遇显式亏损/下降词拒绝）。"""
    if tok.value is None or cand.exact_value is None or cand.completeness != "verified":
        return False

    t_val = tok.value
    c_val = cand.exact_value

    if tok.unit_kind == "pct":
        if cand.unit_kind == "pct":
            pass
        elif cand.unit_kind == "ratio":
            c_val = c_val * Decimal("100")
        else:
            return False
    elif tok.unit_kind == "yuan":
        if cand.unit_kind != "yuan":
            return False
    elif (tok.unit_kind == "count" and cand.unit_kind not in {"count", "unknown"}) or (
        tok.unit_kind == "ratio" and cand.unit_kind not in {"ratio", "count", "unknown"}
    ):
        return False

    # 与服务端 _format_cents_human 一致：abs(yuan) >= 10,000 时接受精确 2 位小数万元展示形式
    cand_targets: list[Decimal] = [c_val]
    if tok.is_wan_unit and cand.unit_kind == "yuan" and abs(c_val) >= Decimal("10000"):
        wan_2dp = (c_val / Decimal("10000")).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        ) * Decimal("10000")
        if wan_2dp != c_val:
            cand_targets.append(wan_2dp)

    if any(t_val == ct for ct in cand_targets):
        return not (
            c_val > Decimal("0")
            and not tok.has_explicit_sign
            and tok.unit_kind in {"yuan", "pct", "ratio", "unknown"}
            and clause_text
            and not _POSITIVE_LOSS_KEY_RE.search(cand.metric_key)
            and _BASIC_NEG_FLIP_RE.search(clause_text)
        )

    # 亏损类正值字段（如 loss_yuan = 11600）允许写作 -11,600 元
    if (
        c_val > Decimal("0")
        and tok.has_explicit_sign
        and _POSITIVE_LOSS_KEY_RE.search(cand.metric_key)
        and any(t_val == -ct for ct in cand_targets)
    ):
        return True

    neg_scope = clause_text or sentence_text
    return bool(
        c_val < Decimal("0")
        and not tok.has_explicit_sign
        and any(t_val == abs(ct) for ct in cand_targets)
        and any(w in neg_scope for w in _NEGATIVE_DIRECTION_LEXICON)
    )


_LEDGER_METRIC_CONFLICT_RULES: tuple[tuple[str, re.Pattern[str], re.Pattern[str]], ...] = (
    ("net_sales", re.compile(r"net_sales|净销"), re.compile(r"净销")),
    ("gross_sales", re.compile(r"gross_sales|毛销|含税销售"), re.compile(r"毛销|含税销售")),
    (
        "gross_profit",
        re.compile(r"gross_profit|gross_margin|gp[12]|毛利"),
        re.compile(r"毛利"),
    ),
    ("returns", re.compile(r"return|退货"), re.compile(r"退货")),
    ("ar", re.compile(r"(?:^|_)ar_|overdue|receivable|应收|欠款"), re.compile(r"应收|欠款|账龄")),
    (
        "fee",
        re.compile(r"(?:^|_)fee|expense|期间总费用|费销比|费用率"),
        re.compile(r"总费用|期间费用|费销比|费用率|费用额"),
    ),
    (
        "inventory",
        re.compile(r"inventory|expiry|expired|库存|效期|临期|过期"),
        re.compile(r"库存|效期|临期|过期"),
    ),
)
def _clause_conflicts_with_kv_metric(kv: InternalEvidenceValue, clause_text: str) -> bool:
    if kv.domain != "ledger_fact" or not clause_text or "diff" in kv.metric_key.lower():
        return False
    if kv.metric_label and kv.metric_label in clause_text:
        return False
    hay = f"{kv.metric_key} {kv.metric_label}".lower()
    own_fams = {fam for fam, key_re, _ in _LEDGER_METRIC_CONFLICT_RULES if key_re.search(hay)}
    if not own_fams:
        return False
    mentioned = {
        fam for fam, _, cue_re in _LEDGER_METRIC_CONFLICT_RULES if cue_re.search(clause_text)
    }
    return bool(mentioned and own_fams.isdisjoint(mentioned))


def _clause_names_conflicting_entity(
    entity_label: str,
    clause_text: str,
    known_entities: frozenset[str],
) -> bool:
    if not entity_label or entity_label == "全公司" or not clause_text:
        return False
    if entity_label in clause_text:
        return False
    return any(other != entity_label and other in clause_text for other in known_entities)


def _match_in_records(
    tok: NumericToken,
    records: Sequence[InternalEvidenceRecord],
    sentence_text: str,
    *,
    allowed_domains: frozenset[str],
    clause_text: str = "",
    known_entities: frozenset[str] = frozenset(),
) -> tuple[InternalEvidenceRecord, InternalEvidenceValue, bool] | None:
    """在指定记录集合中寻找严格精确匹配，并返回 (record, value, has_label_anchor)。"""
    best: tuple[InternalEvidenceRecord, InternalEvidenceValue, bool] | None = None
    for rec in records:
        if rec.status != "active":
            continue
        for kv in rec.key_values:
            if kv.domain not in allowed_domains:
                continue
            if not _decimal_exact_match(tok, kv, sentence_text, clause_text=clause_text):
                continue
            if _clause_conflicts_with_kv_metric(kv, clause_text):
                continue
            if (
                not rec.is_arithmetic_derived
                and kv.domain == "ledger_fact"
                and _clause_names_conflicting_entity(
                    kv.entity_label, clause_text, known_entities
                )
            ):
                continue
            if rec.is_arithmetic_derived:
                has_anchor = bool(kv.metric_label and kv.metric_label in sentence_text)
            elif kv.entity_label and kv.entity_label != "全公司" and kv.domain == "ledger_fact":
                anchor_scope = clause_text or sentence_text
                has_anchor = bool(
                    kv.entity_label in anchor_scope
                    or (
                        kv.entity_label in sentence_text
                        and not _clause_names_conflicting_entity(
                            kv.entity_label, clause_text, known_entities
                        )
                    )
                )
            else:
                has_anchor = bool(kv.metric_label and kv.metric_label in sentence_text)
            if has_anchor:
                return rec, kv, True
            if best is None:
                best = (rec, kv, False)
    return best


def _match_in_non_ledger_card_text(
    tok: NumericToken,
    records: Sequence[InternalEvidenceRecord],
    sentence_text: str,
    *,
    clause_text: str = "",
) -> InternalEvidenceRecord | None:
    """K*/R*/X* 参考卡仅在卡片文本原样包含该数字或自身 key_values 精确命中时背书。"""
    if tok.value is None:
        return None
    hit = _match_in_records(
        tok,
        records,
        sentence_text,
        allowed_domains=frozenset(
            {"knowledge_reference", "expert_benchmark", "company_rule", "derived_scenario"}
        ),
        clause_text=clause_text,
    )
    if hit is not None:
        return hit[0]
    for rec in records:
        if rec.status != "active" or not rec.summary:
            continue
        card_tokens = extract_numeric_tokens(rec.summary)
        for ct in card_tokens:
            if ct.value is not None and ct.value == tok.value and ct.unit_kind == tok.unit_kind:
                return rec
    return None


_NON_LEDGER_EXPLICIT_FRAME_RE = re.compile(
    r"(?:行业参考|行业基准|行业对标|行业健康|健康线|基准线|参考上限|参考区间|仅作参考|"
    r"保本情景|保本测算|测算情景|情景测算|假设情景|月保本|保本销售|目标毛利率)"
)
_COMPANY_ACTUAL_CLAIM_RE = re.compile(
    r"(?:本公司|公司实际|本司|我司|我们|咱们|本店|实际退货|实际销售|实际毛利|实际净|本期实际|实绩)"
)
_RULE_NORM_RE = re.compile(r"(?:红线|规定|规矩|不低于|不超过|不得|严禁)")


@dataclass
class MaskingResult:
    text: str
    spans: list[AdvisorNumericSpan]
    cited_evidence_ids: list[str]
    masked_count: int
    invalid_tag_count: int
    revoked_tag_count: int
    false_zero_rewrites: int
    advisory_notes: list[AdvisorAdvisoryNote]
    matched_values: list[tuple[str, str, str]] = field(default_factory=list)


def _zero_conflicts_with_pending_field(
    tok: NumericToken,
    clause_text: str,
    pack: EvidencePack,
) -> bool:
    """防借同记录其他真实 0 蒙混 pending/null 字段（NULL ≠ 0 硬守卫）。"""
    if tok.value != Decimal("0"):
        return False
    for rec in pack.records:
        for kv in rec.key_values:
            if kv.completeness == "verified" and kv.exact_value is not None:
                continue
            label = kv.metric_label
            if not label:
                continue
            cues = [label]
            if "效期" in label or "临期" in label:
                cues.extend(["效期", "临期", "过期"])
            if "ROI" in label:
                cues.extend(["ROI", "roi", "投资回报"])
            if "毛利" in label:
                cues.extend(["毛利", "毛利率"])
            if any(c in clause_text for c in cues):
                return True
    return False


def _clause_with_offset(text: str, pos: int) -> tuple[str, int]:
    for m in _CLAUSE_BOUNDARY_RE.finditer(text):
        if m.start() <= pos < m.end():
            return m.group(0), m.start()
    return text, 0


_BASELINE_CUE_RE = re.compile(r"(?:上期|基期|上月|去年|同期|环比|同比|对比|较前)")
_CURRENT_PERIOD_CUE_RE = re.compile(r"(?:本期|本月|当期|当前|本周|今天|昨天)")
_EXPLICIT_CODE_ENTITY_RE = re.compile(r"(?:门店|客户|商品|单品)[A-Za-z0-9]+")
_EXPLICIT_YM_RE = re.compile(r"(?<!\d)(\d{4})[-/年](\d{1,2})(?:月|[-/]\d{1,2})?(?!\d)")
_EXPLICIT_MONTH_ONLY_RE = re.compile(
    r"(?<![\d近去来最上下本当满足共连超第])(\d{1,2})月(?:份|初|中旬|底)?"
)


def _extract_explicit_months(scope_text: str) -> list[tuple[int | None, int]]:
    """提取子句中显式指明的年月（如 '2026-12'、'2026年12月'、'12月'）。"""
    out: list[tuple[int | None, int]] = []
    consumed: list[tuple[int, int]] = []
    for m in _EXPLICIT_YM_RE.finditer(scope_text):
        yr, mo = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12:
            out.append((yr, mo))
            consumed.append((m.start(), m.end()))
    for m in _EXPLICIT_MONTH_ONLY_RE.finditer(scope_text):
        if any(s <= m.start() and m.end() <= e for s, e in consumed):
            continue
        mo = int(m.group(1))
        if 1 <= mo <= 12:
            out.append((None, mo))
    return out


def _covered_year_months(period_str: str) -> set[tuple[int, int]]:
    """解析记录期间（左闭右开 period_start..period_end 或 as_of）覆盖的 (年, 月) 集合。"""
    p = str(period_str or "").strip()
    if not p:
        return set()
    try:
        if ".." in p:
            ps_s, pe_s = p.split("..", 1)
            d_start = date.fromisoformat(ps_s.strip()[:10])
            d_end = date.fromisoformat(pe_s.strip()[:10])
            d_end_incl = d_end - timedelta(days=1) if d_end > d_start else d_start
            months: set[tuple[int, int]] = set()
            y, m = d_start.year, d_start.month
            while (y, m) <= (d_end_incl.year, d_end_incl.month):
                months.add((y, m))
                if m == 12:
                    y, m = y + 1, 1
                else:
                    m += 1
            return months
        if p.startswith("as_of:"):
            d = date.fromisoformat(p.removeprefix("as_of:").strip()[:10])
            return {(d.year, d.month)}
    except ValueError:
        return set()
    return set()


_EXPLICIT_CN_DAY_RANGE_RE = re.compile(
    r"(?<!\d)(?:(?P<y1>\d{4})年)?(?P<m1>1[0-2]|0?[1-9])月(?P<d1>[12]\d|3[01]|0?[1-9])[日号]?"
    r"\s*(?:至|到|[-~～—–])\s*"
    r"(?:(?:(?P<y2>\d{4})年)?(?P<m2>1[0-2]|0?[1-9])月)?(?P<d2>[12]\d|3[01]|0?[1-9])[日号]"
)
_EXPLICIT_ISO_DAY_RANGE_RE = re.compile(
    r"(?<!\d)(?P<y1>\d{4})-(?P<m1>1[0-2]|0[1-9])-(?P<d1>[12]\d|3[01]|0[1-9])"
    r"\s*(?:至|到|[~～—–])\s*"
    r"(?P<y2>\d{4})-(?P<m2>1[0-2]|0[1-9])-(?P<d2>[12]\d|3[01]|0[1-9])(?!\d)"
)
_EXPLICIT_SINGLE_DAY_RE = re.compile(
    r"(?<!截至)(?<!截止)(?<!至)(?<!到)(?<!\d)(?:(?P<y>\d{4})[-/年])?"
    r"(?P<m>1[0-2]|0?[1-9])月(?P<d>[12]\d|3[01]|0?[1-9])[日号]"
    r"|(?<!截至)(?<!截止)(?<!至)(?<!到)(?<!\d)"
    r"(?P<iso_y>\d{4})-(?P<iso_m>1[0-2]|0[1-9])-(?P<iso_d>[12]\d|3[01]|0[1-9])(?![\d-])"
)
_SINGLE_DAY_WORD_RE = re.compile(r"(?:单日|当日|当天|今天|今日|昨天|昨日)")
_FLOW_METRIC_CUE_RE = re.compile(r"(?:净销|毛销|销售额|营业额|毛利|退货|订单|开单|销量)")
_EXPLICIT_SUB_WAREHOUSE_RE = re.compile(
    r"(?:[东西南北中甲乙丙丁一二三四五六七八九十1-9A-Za-z]|主|副|次|外|冷|干|常温|生鲜|临期)仓(?![库位储])"
)


def _record_period_bounds(period_str: str) -> tuple[date, date] | None:
    p = str(period_str or "").strip()
    if ".." not in p:
        return None
    try:
        ps_s, pe_s = p.split("..", 1)
        d_start = date.fromisoformat(ps_s.strip()[:10])
        d_end = date.fromisoformat(pe_s.strip()[:10])
        d_end_incl = d_end - timedelta(days=1) if d_end > d_start else d_start
        return d_start, d_end_incl
    except ValueError:
        return None


def _parse_iso_day(raw: str) -> date | None:
    s = str(raw or "").strip()[:10]
    if not s:
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def _record_matches_explicit_period(rec: InternalEvidenceRecord, scope_text: str) -> bool:
    """子句显式指明月份、日段/单日或分仓时，必须与记录覆盖期间及范围一致，严禁跨月或以月代日、以全盘代单仓。"""
    if scope_text:
        wh_hits = _EXPLICIT_SUB_WAREHOUSE_RE.findall(scope_text)
        if wh_hits:
            rec_scope_hay = (
                f"{rec.summary} {' '.join(kv.entity_label for kv in rec.key_values)}"
            )
            if not any(wh in rec_scope_hay for wh in wh_hits):
                return False

    bounds = _record_period_bounds(rec.period)
    if bounds is not None and scope_text:
        d_start, d_end_incl = bounds
        as_of_d = _parse_iso_day(rec.as_of)
        valid_ends = {(d_end_incl.month, d_end_incl.day)}
        if as_of_d is not None:
            valid_ends.add((as_of_d.month, as_of_d.day))
        range_spans: list[tuple[int, int]] = []
        for pat in (_EXPLICIT_CN_DAY_RANGE_RE, _EXPLICIT_ISO_DAY_RANGE_RE):
            for rm in pat.finditer(scope_text):
                m1, d1 = int(rm.group("m1")), int(rm.group("d1"))
                m2 = int(rm.group("m2")) if rm.group("m2") else m1
                d2 = int(rm.group("d2"))
                range_spans.append((rm.start(), rm.end()))
                if (m1, d1) != (d_start.month, d_start.day) or (m2, d2) not in valid_ends:
                    return False
        if d_start != d_end_incl and _FLOW_METRIC_CUE_RE.search(scope_text):
            for dm in _EXPLICIT_SINGLE_DAY_RE.finditer(scope_text):
                if any(rs <= dm.start() and dm.end() <= re_ for rs, re_ in range_spans):
                    continue
                prefix = scope_text[max(0, dm.start() - 4) : dm.start()]
                suffix = scope_text[dm.end() : dm.end() + 2]
                if any(k in prefix for k in ("截至", "截止", "至", "到")) or suffix.startswith(
                    "起"
                ):
                    continue
                return False
            if _SINGLE_DAY_WORD_RE.search(scope_text):
                return False

    mentioned_months = _extract_explicit_months(scope_text)
    if not mentioned_months:
        return True
    covered = _covered_year_months(rec.period)
    if not covered:
        return True
    for yr, mo in mentioned_months:
        if yr is not None:
            if (yr, mo) in covered:
                return True
        elif any(c_mo == mo for _c_yr, c_mo in covered):
            return True
    return False


def _scoped_untagged_ledger_records(
    sent: str,
    ledger_records: Sequence[InternalEvidenceRecord],
    *,
    clause_text: str = "",
) -> list[InternalEvidenceRecord]:
    """对无标签句按子句期间/显式月份与已知实体名做确定性收窄，防跨店/跨期借数。"""
    period_scope = clause_text or sent
    has_baseline_cue = bool(_BASELINE_CUE_RE.search(period_scope))
    has_current_cue = bool(_CURRENT_PERIOD_CUE_RE.search(period_scope))
    has_any_baseline = any(r.is_baseline_period for r in ledger_records)

    if has_baseline_cue and has_current_cue:
        return []
    if has_baseline_cue:
        if has_any_baseline:
            period_filtered = [r for r in ledger_records if r.is_baseline_period]
        elif "基期" in period_scope:
            return []
        else:
            period_filtered = list(ledger_records)
    else:
        period_filtered = [r for r in ledger_records if not r.is_baseline_period]

    period_filtered = [
        r for r in period_filtered if _record_matches_explicit_period(r, period_scope)
    ]
    if not period_filtered:
        return []

    known_entities: set[str] = set()
    for r in period_filtered:
        for kv in r.key_values:
            if kv.entity_label and kv.entity_label != "全公司" and len(kv.entity_label) >= 2:
                known_entities.add(kv.entity_label)
    mentioned = {e for e in known_entities if e in sent}
    explicit_named = set(_EXPLICIT_CODE_ENTITY_RE.findall(period_scope))
    if explicit_named and not (explicit_named & known_entities):
        return []
    if not mentioned:
        return period_filtered
    return [
        r
        for r in period_filtered
        if any(
            kv.entity_label in mentioned or kv.entity_label == "全公司"
            for kv in r.key_values
        )
    ]


def bind_and_mask_text(
    text: str,
    pack: EvidencePack,
    *,
    false_zero_clause_reason: Callable[[str], str | None] | None = None,
) -> MaskingResult:
    """对单段文本执行按句/按记录/按域精确绑定与原位 〔待核〕 遮蔽。

    绝不因为个别无据数字整篇作废；绝不在 advisory_notes 中回显被遮蔽的原始数字。
    """
    if not text:
        return MaskingResult(
            text="",
            spans=[],
            cited_evidence_ids=[],
            masked_count=0,
            invalid_tag_count=0,
            revoked_tag_count=0,
            false_zero_rewrites=0,
            advisory_notes=[],
        )

    rec_map = pack.records_by_id
    ledger_records = [
        r
        for r in pack.records
        if r.kind == "ledger_fact" and r.status == "active" and not r.is_arithmetic_derived
    ]
    all_pack_entities = frozenset(
        kv.entity_label
        for r in pack.records
        if r.status == "active"
        for kv in r.key_values
        if kv.entity_label and kv.entity_label != "全公司" and len(kv.entity_label) >= 2
    )
    known_refs = frozenset(pack.known_source_refs)

    out_parts: list[str] = []
    out_spans: list[AdvisorNumericSpan] = []
    cited_ids: list[str] = []
    matched_values: list[tuple[str, str, str]] = []
    masked_count = 0
    invalid_tag_count = 0
    revoked_tag_count = 0
    false_zero_rewrites = 0
    has_unmatched_number = False
    has_invalid_citation = False
    has_revoked_citation = False

    out_offset = 0

    for sent_match in _SENTENCE_BOUNDARY_RE.finditer(text):
        sent = sent_match.group(0)

        # 步骤 0：存在 pending 缺口时，先做子句级假 0 原位改写（不整篇作废）
        if false_zero_clause_reason is not None and pack.has_pending_gaps:
            rewritten_clauses: list[str] = []
            for cl_m in _CLAUSE_BOUNDARY_RE.finditer(sent):
                cl = cl_m.group(0)
                fz_reason = false_zero_clause_reason(cl)
                if fz_reason:
                    tail_punct = cl[-1] if cl and cl[-1] in "，,;；。！？\n" else ""
                    rewritten_clauses.append(f"待核（{fz_reason}）{tail_punct}")
                    false_zero_rewrites += 1
                else:
                    rewritten_clauses.append(cl)
            sent = "".join(rewritten_clauses)

        # 步骤 1：解析本句引用标签（半角+全角+中文方头括号【】）
        norm_sent, span_map = _nfkc_with_orig_map(sent)
        tag_matches = list(_CITATION_TAG_RE.finditer(norm_sent))
        valid_l_recs: list[InternalEvidenceRecord] = []
        valid_ref_recs: list[InternalEvidenceRecord] = []
        tag_orig_records: list[tuple[int, int, InternalEvidenceRecord]] = []
        invalid_tag_spans: list[tuple[int, int]] = []
        sent_has_bad_or_revoked_tag = False

        for tm in tag_matches:
            eid = _citation_tag_id(tm)
            rec = rec_map.get(eid)
            os_, oe_ = _orig_span(span_map, tm.start(), tm.end(), len(sent))
            if rec is None:
                invalid_tag_spans.append((os_, oe_))
                invalid_tag_count += 1
                has_invalid_citation = True
                sent_has_bad_or_revoked_tag = True
                continue
            if rec.status != "active":
                invalid_tag_spans.append((os_, oe_))
                revoked_tag_count += 1
                has_revoked_citation = True
                sent_has_bad_or_revoked_tag = True
                continue
            if eid not in cited_ids:
                cited_ids.append(eid)
            tag_orig_records.append((os_, oe_, rec))
            if rec.kind == "ledger_fact":
                valid_l_recs.append(rec)
            else:
                valid_ref_recs.append(rec)

        # 步骤 2：抽取本句数值片段
        num_tokens = extract_numeric_tokens(sent, known_source_refs=known_refs)

        # 构造本句编辑操作：(orig_start, orig_end, replacement_or_None, span_meta_or_None)
        edits: list[tuple[int, int, str | None, tuple[str, str, str] | None]] = []
        for ts, te in invalid_tag_spans:
            edits.append((ts, te, "", None))

        for tok in num_tokens:
            clause_txt, clause_start = _clause_with_offset(sent, tok.orig_start)
            # 1) 句含无效/越权/已撤回标签 -> 整句数字一律原位遮蔽
            if sent_has_bad_or_revoked_tag:
                edits.append(
                    (
                        tok.orig_start,
                        tok.orig_end,
                        MASK_TOKEN,
                        ("masked", "", "该句引用了无效或已撤回证据标识，数值已遮蔽"),
                    )
                )
                masked_count += 1
                continue

            # 1b) NULL ≠ 0：pending 字段提及处禁止借其他字段的 0 蒙混
            if _zero_conflicts_with_pending_field(tok, clause_txt, pack):
                edits.append(
                    (
                        tok.orig_start,
                        tok.orig_end,
                        MASK_TOKEN,
                        ("masked", "", "对应账本指标当前待核（NULL ≠ 0），不得以 0 替代"),
                    )
                )
                masked_count += 1
                has_unmatched_number = True
                continue

            # 若当前分句自带标签（含同句多处 [L#] 或混排），严格按本分句标签隔离
            tok_l_recs = valid_l_recs
            tok_ref_recs = valid_ref_recs
            if tag_orig_records:
                cl_end = clause_start + len(clause_txt)
                cl_l = [
                    r
                    for ts, te, r in tag_orig_records
                    if clause_start <= ts and te <= cl_end and r.kind == "ledger_fact"
                ]
                cl_ref = [
                    r
                    for ts, te, r in tag_orig_records
                    if clause_start <= ts and te <= cl_end and r.kind != "ledger_fact"
                ]
                if cl_ref and not cl_l:
                    tok_l_recs = []
                    tok_ref_recs = cl_ref
                elif cl_l:
                    tok_l_recs = cl_l
                    if not cl_ref:
                        tok_ref_recs = []

            # 2) 句/子句带 [L#] -> 仅在所引 ledger_fact 记录内精确匹配
            if tok_l_recs:
                period_ok_l_recs = [
                    r for r in tok_l_recs if _record_matches_explicit_period(r, clause_txt)
                ]
                hit = _match_in_records(
                    tok,
                    period_ok_l_recs,
                    sent,
                    allowed_domains=frozenset({"ledger_fact"}),
                    clause_text=clause_txt,
                    known_entities=all_pack_entities,
                )
                if hit is not None:
                    h_rec, h_kv, has_anchor = hit
                    # 跨实体派生算术不得只点名单一主体冒充单店实绩
                    if (
                        h_rec.is_arithmetic_derived
                        and len(h_rec.operand_entity_labels) >= 2
                        and sum(1 for el in h_rec.operand_entity_labels if el in sent) == 1
                    ):
                        hit = None
                if hit is not None:
                    h_rec, h_kv, has_anchor = hit
                    mv = (h_rec.evidence_id, h_kv.json_path, h_kv.metric_key)
                    if mv not in matched_values:
                        matched_values.append(mv)
                    if has_anchor:
                        edits.append(
                            (
                                tok.orig_start,
                                tok.orig_end,
                                None,
                                (
                                    "verified",
                                    h_rec.evidence_id,
                                    f"匹配 {h_rec.evidence_id}：{h_kv.metric_label}",
                                ),
                            )
                        )
                    else:
                        note = (
                            f"该数在 {h_rec.evidence_id} 中对应："
                            f"{h_kv.metric_label} / {h_kv.entity_label}"
                        )
                        edits.append(
                            (
                                tok.orig_start,
                                tok.orig_end,
                                None,
                                ("value_only_match", h_rec.evidence_id, note[:200]),
                            )
                        )
                else:
                    edits.append(
                        (
                            tok.orig_start,
                            tok.orig_end,
                            MASK_TOKEN,
                            ("masked", "", "未命中对应账本证据原值，已原位遮蔽"),
                        )
                    )
                    masked_count += 1
                    has_unmatched_number = True
                continue

            # 3) 句/子句仅带 [K#]/[X#]/[R#] -> 严禁给本公司实绩背书
            if tok_ref_recs:
                company_actual_hit = bool(_COMPANY_ACTUAL_CLAIM_RE.search(clause_txt))
                allow_rule_ref = (
                    company_actual_hit
                    and all(r.kind == "company_rule" for r in tok_ref_recs)
                    and bool(_RULE_NORM_RE.search(clause_txt))
                    and "实际" not in clause_txt
                )
                if company_actual_hit and not allow_rule_ref:
                    edits.append(
                        (
                            tok.orig_start,
                            tok.orig_end,
                            MASK_TOKEN,
                            ("masked", "", "非账本参考卡不得用于背书本公司实绩，数值已原位遮蔽"),
                        )
                    )
                    masked_count += 1
                    has_unmatched_number = True
                    continue
                ref_hit = _match_in_non_ledger_card_text(
                    tok, tok_ref_recs, sent, clause_text=clause_txt
                )
                if ref_hit is not None:
                    st_name = (
                        "knowledge_ref"
                        if ref_hit.kind == "knowledge_card"
                        else ("rule_ref" if ref_hit.kind == "company_rule" else "expert_ref")
                    )
                    note_txt = (
                        "公司红线参考值"
                        if ref_hit.kind == "company_rule"
                        else (
                            "假设/情景测算参考，非本公司实绩"
                            if ref_hit.kind == "derived_scenario"
                            else "行业参考/专家对标，非本公司实绩"
                        )
                    )
                    edits.append(
                        (
                            tok.orig_start,
                            tok.orig_end,
                            None,
                            (st_name, ref_hit.evidence_id, note_txt),
                        )
                    )
                else:
                    edits.append(
                        (
                            tok.orig_start,
                            tok.orig_end,
                            MASK_TOKEN,
                            ("masked", "", "未命中对应参考卡片原值，已原位遮蔽"),
                        )
                    )
                    masked_count += 1
                    has_unmatched_number = True
                continue

            # 4) 无标签句 -> 显式非实绩行业基准/保本情景可命中 X*（同子句严禁本公司/实际表述）
            if (
                _NON_LEDGER_EXPLICIT_FRAME_RE.search(clause_txt)
                and not _COMPANY_ACTUAL_CLAIM_RE.search(clause_txt)
            ):
                x_recs = [
                    r
                    for r in pack.records
                    if r.kind in {"expert_benchmark", "derived_scenario"}
                    and r.status == "active"
                ]
                x_hit = _match_in_records(
                    tok,
                    x_recs,
                    sent,
                    allowed_domains=frozenset({"expert_benchmark", "derived_scenario"}),
                    clause_text=clause_txt,
                )
                if x_hit is not None:
                    hx_rec, hx_kv, _ = x_hit
                    if hx_rec.evidence_id not in cited_ids:
                        cited_ids.append(hx_rec.evidence_id)
                    mv = (hx_rec.evidence_id, hx_kv.json_path, hx_kv.metric_key)
                    if mv not in matched_values:
                        matched_values.append(mv)
                    edits.append(
                        (
                            tok.orig_start,
                            tok.orig_end,
                            None,
                            ("expert_ref", hx_rec.evidence_id, "行业参考/专家对标，非本公司实绩"),
                        )
                    )
                    continue

            # 5) 其余无标签句 -> 仅允许匹配本轮非派生 ledger_fact（无账本工具时一律遮蔽账本数字）
            if not pack.has_ledger_facts:
                if tok.is_ledger_metric:
                    edits.append(
                        (
                            tok.orig_start,
                            tok.orig_end,
                            MASK_TOKEN,
                            ("masked", "", "本轮未查账本，账本类数值已原位遮蔽"),
                        )
                    )
                    masked_count += 1
                    has_unmatched_number = True
                continue

            scoped_ledger = _scoped_untagged_ledger_records(
                sent, ledger_records, clause_text=clause_txt
            )
            hit = _match_in_records(
                tok,
                scoped_ledger,
                sent,
                allowed_domains=frozenset({"ledger_fact"}),
                clause_text=clause_txt,
                known_entities=all_pack_entities,
            )
            if hit is not None:
                h_rec, h_kv, _ = hit
                if h_rec.evidence_id not in cited_ids:
                    cited_ids.append(h_rec.evidence_id)
                mv = (h_rec.evidence_id, h_kv.json_path, h_kv.metric_key)
                if mv not in matched_values:
                    matched_values.append(mv)
                edits.append(
                    (
                        tok.orig_start,
                        tok.orig_end,
                        None,
                        (
                            "unbound_value",
                            h_rec.evidence_id,
                            f"未显式标注引用，数值对应 {h_rec.evidence_id}：{h_kv.metric_label}",
                        ),
                    )
                )
            else:
                edits.append(
                    (
                        tok.orig_start,
                        tok.orig_end,
                        MASK_TOKEN,
                        ("masked", "", "未命中本轮账本实数，已原位遮蔽"),
                    )
                )
                masked_count += 1
                has_unmatched_number = True

        # 步骤 3：按顺序应用编辑并回写精确 span 偏移
        edits.sort(key=lambda e: (e[0], e[1]))
        sent_buf: list[str] = []
        cursor = 0
        for es, ee, repl, span_meta in edits:
            if es < cursor:
                continue
            if es > cursor:
                seg_piece = sent[cursor:es]
                sent_buf.append(seg_piece)
                out_offset += len(seg_piece)
            piece = sent[es:ee] if repl is None else repl
            span_start = out_offset
            sent_buf.append(piece)
            out_offset += len(piece)
            span_end = out_offset
            if (
                span_meta is not None
                and span_end > span_start
                and len(out_spans) < MAX_WIRE_NUMERIC_SPANS
            ):
                status_lit = span_meta[0]
                if status_lit in {
                    "verified",
                    "value_only_match",
                    "unbound_value",
                    "masked",
                    "knowledge_ref",
                    "expert_ref",
                    "rule_ref",
                }:
                    out_spans.append(
                        AdvisorNumericSpan(
                            start=span_start,
                            end=span_end,
                            status=status_lit,
                            evidence_id=span_meta[1],
                            note=span_meta[2][:200],
                        )
                    )
            cursor = ee
        if cursor < len(sent):
            tail_piece = sent[cursor:]
            sent_buf.append(tail_piece)
            out_offset += len(tail_piece)
        out_parts.append("".join(sent_buf))

    notes: list[AdvisorAdvisoryNote] = []
    if has_revoked_citation:
        notes.append(
            AdvisorAdvisoryNote(
                code="revoked_card_masked",
                severity="warning",
                message="检测到已撤回或停用的知识卡引用，已移除该引用并遮蔽对应句内数值。",
            )
        )
    if has_invalid_citation:
        notes.append(
            AdvisorAdvisoryNote(
                code="invalid_citation_masked",
                severity="warning",
                message="检测到无效或越权证据编号，已移除该编号并遮蔽对应句内数值。",
            )
        )
    if has_unmatched_number:
        notes.append(
            AdvisorAdvisoryNote(
                code="ungrounded_number_masked",
                severity="warning",
                message=(
                    f"已将 {masked_count} 处未匹配本轮账本实数的数值原位替换为〔待核〕，"
                    "其余分析已保留。"
                ),
            )
        )
    if false_zero_rewrites > 0:
        notes.append(
            AdvisorAdvisoryNote(
                code="false_zero_clause_pending",
                severity="warning",
                message=(
                    f"存在待核/缺失账本字段，已将 {false_zero_rewrites} 处无据零值表述改写为待核。"
                ),
            )
        )

    return MaskingResult(
        text="".join(out_parts),
        spans=out_spans,
        cited_evidence_ids=cited_ids,
        masked_count=masked_count,
        invalid_tag_count=invalid_tag_count,
        revoked_tag_count=revoked_tag_count,
        false_zero_rewrites=false_zero_rewrites,
        advisory_notes=notes,
        matched_values=matched_values,
    )


# ---------------------------------------------------------------------------
# 7. HarnessClaimV2 轻量化解析、SKU 五项豁免参考卡与活跃风险横幅
# ---------------------------------------------------------------------------
SKU_CLEARANCE_MENTION_RE = re.compile(r"(?:清退|清库|下架|淘汰|停售|停止进货)")


@dataclass(frozen=True)
class HarnessClaimV2:
    """内部轻量陈述结构（不强制五项豁免 JSON 填报，仅绑定证据 ID）。"""

    text: str
    evidence_ids: tuple[str, ...] = ()
    content_class: Literal[
        "ledger_fact", "knowledge_reference", "derived_scenario", "hypothesis", "optional_action"
    ] = "ledger_fact"


def extract_claims_v2(text: str, pack: EvidencePack) -> list[HarnessClaimV2]:
    """从最终遮蔽后的正文按句提取轻量化 HarnessClaimV2 列表。"""
    if not text:
        return []
    rec_map = pack.records_by_id
    out: list[HarnessClaimV2] = []
    for sent_m in _SENTENCE_BOUNDARY_RE.finditer(text):
        sent = sent_m.group(0).strip()
        if not sent:
            continue
        norm_s, _ = _nfkc_with_orig_map(sent)
        eids = tuple(
            dict.fromkeys(
                _citation_tag_id(m)
                for m in _CITATION_TAG_RE.finditer(norm_s)
                if _citation_tag_id(m) in rec_map
            )
        )
        kinds = {rec_map[eid].kind for eid in eids}
        if "ledger_fact" in kinds:
            c_cls: Literal[
                "ledger_fact",
                "knowledge_reference",
                "derived_scenario",
                "hypothesis",
                "optional_action",
            ] = "ledger_fact"
        elif "derived_scenario" in kinds:
            c_cls = "derived_scenario"
        elif "knowledge_card" in kinds or "expert_benchmark" in kinds or "company_rule" in kinds:
            c_cls = "knowledge_reference"
        elif any(w in sent for w in ("建议", "可以", "优先", "先核查", "核对")):
            c_cls = "optional_action"
        else:
            c_cls = "hypothesis"
        out.append(HarnessClaimV2(text=sent[:400], evidence_ids=eids, content_class=c_cls))
    return out


def build_sku_clearance_reference_note(combined_text: str) -> AdvisorAdvisoryNote | None:
    """正文提及 SKU 清退/清库/下架时，服务端确定性挂出五项豁免核对清单参考卡（不阻断正文）。"""
    if not combined_text or not SKU_CLEARANCE_MENTION_RE.search(combined_text):
        return None
    return AdvisorAdvisoryNote(
        code="sku_clearance_exemptions",
        severity="info",
        message=(
            "SKU 清退五项豁免核对清单：①品牌方必配品项 ②重点客户指定品项 "
            "③品类结构完整刚需品 ④上市不满 90 天新品 ⑤无替代品项。请逐项核对并由人工拍板。"
        ),
    )


def build_active_risk_banner_note() -> AdvisorAdvisoryNote:
    """账本存在活跃风险时，服务端确定性附挂风险横幅（替代 false_all_clear 整篇封杀）。"""
    return AdvisorAdvisoryNote(
        code="active_risk_banner",
        severity="warning",
        message="本轮账本存在活跃风险信号（如价格倒挂/临期库存/超期应收/高退货），请优先核查对应明细。",
    )


def register_tool_entries_into_pack(
    pack: EvidencePack,
    *,
    tool_name: str,
    new_entries: Sequence[EvidenceEntry],
    payload: Mapping[str, Any],
    viewer_role: str = "boss",
    baseline_periods: frozenset[tuple[str, str]] = frozenset(),
) -> list[str]:
    """工具执行完毕后增量写入 EvidencePack，返回新增 evidence_id 列表。"""
    if (
        isinstance(payload, Mapping)
        and not payload.get("error")
        and not tool_name.startswith("expert_mcp_")
    ):
        _collect_source_refs_from_payload(payload, pack.known_source_refs)
    added_ids: list[str] = []

    if tool_name == "query_advisor_knowledge":
        if payload.get("status") != "ok":
            return added_ids
        cards = payload.get("cards")
        refs = payload.get("evidence_refs")
        refs_by_id: dict[str, Mapping[str, Any]] = {}
        if isinstance(refs, list):
            for r in refs:
                if isinstance(r, Mapping) and r.get("card_id"):
                    refs_by_id[str(r["card_id"])] = r
        existing_cards = {r.card_id for r in pack.records if r.card_id}
        if isinstance(cards, list):
            for c in cards:
                if not isinstance(c, Mapping):
                    continue
                cid = str(c.get("card_id") or "").strip()
                if not cid or cid in existing_cards:
                    continue
                title = str(c.get("title") or "").strip()
                fw = c.get("analysis_framework")
                hyp = str(fw.get("hypothesis") or "").strip() if isinstance(fw, Mapping) else ""
                if not _text_safe_for_wire(f"{title} {hyp}", viewer_role):
                    continue
                ref_info = refs_by_id.get(cid, {})
                raw_src = c.get("source")
                src: Mapping[str, Any] = raw_src if isinstance(raw_src, Mapping) else {}
                raw_lic = c.get("license")
                lic: Mapping[str, Any] = raw_lic if isinstance(raw_lic, Mapping) else {}
                src_ref = str(src.get("source_ref") or ref_info.get("source_ref") or "").strip()
                lic_ref = str(lic.get("license_ref") or ref_info.get("license_ref") or "").strip()
                eid = pack.next_id("K")
                pack.add_record(
                    InternalEvidenceRecord(
                        evidence_id=eid,
                        kind="knowledge_card",
                        source_tool=tool_name,
                        source_ref=f"{src_ref} ({lic_ref})" if lic_ref else src_ref,
                        version=str(c.get("version") or ref_info.get("version") or "").strip(),
                        content_sha256=str(ref_info.get("content_sha256") or "").strip(),
                        status="active",
                        card_id=cid,
                        summary=f"{title}：{hyp}"[:320],
                    )
                )
                added_ids.append(eid)
        return added_ids

    if tool_name.startswith("expert_mcp_"):
        groups: dict[tuple[str, str], list[EvidenceEntry]] = {}
        for e in new_entries:
            groups.setdefault((_row_group_prefix(e.json_path), e.evidence_domain), []).append(e)
        is_restricted = bool(
            payload.get("citation_restricted")
            or payload.get("client_delivery_locked")
            or str(payload.get("citation") or "").lower() == "restricted"
        )
        ver = str(payload.get("knowledge_version") or payload.get("version") or "").strip()
        if not groups:
            eid = pack.next_id("X")
            pack.add_record(
                InternalEvidenceRecord(
                    evidence_id=eid,
                    kind="expert_benchmark",
                    source_tool=tool_name,
                    source_ref=str(payload.get("source_ref") or tool_name),
                    version=ver,
                    citation_restricted=is_restricted,
                    summary=f"专家订阅方法参考（{tool_name}，非本公司实绩）",
                )
            )
            added_ids.append(eid)
            return added_ids
        for (row_pfx, edom), entries in groups.items():
            is_verified_ledger = edom == "ledger_fact" and any(
                e.period_start or e.period_end or e.as_of for e in entries
            )
            eid = pack.next_id("L" if is_verified_ledger else "X")
            kvs: list[InternalEvidenceValue] = []
            for e in entries:
                norm_val, uk, forms = _normalize_entry_value(e)
                lbl = _metric_label(e.metric_key)
                elbl = (
                    e.entity_names[0]
                    if e.entity_names
                    else ("全公司" if is_verified_ledger else "行业对标")
                )
                if not _text_safe_for_wire(f"{lbl} {elbl}", viewer_role):
                    continue
                x_dom: Literal["ledger_fact", "derived_scenario", "expert_benchmark"] = (
                    "ledger_fact"
                    if is_verified_ledger
                    else ("derived_scenario" if edom == "derived_scenario" else "expert_benchmark")
                )
                kvs.append(
                    InternalEvidenceValue(
                        metric_key=e.metric_key,
                        metric_label=lbl,
                        entity_key=e.entity_key,
                        entity_label=elbl,
                        unit=e.unit,
                        exact_value=norm_val,
                        unit_kind=uk,
                        display_forms=forms,
                        completeness="verified",
                        domain=x_dom,
                        json_path=e.json_path,
                    )
                )
            rec_kind: EvidenceRecordKind = (
                "ledger_fact"
                if is_verified_ledger
                else ("derived_scenario" if edom == "derived_scenario" else "expert_benchmark")
            )
            pack.add_record(
                InternalEvidenceRecord(
                    evidence_id=eid,
                    kind=rec_kind,
                    source_tool=tool_name,
                    source_ref=str(payload.get("source_ref") or f"{tool_name}:{row_pfx}"),
                    period=(
                        _format_period(
                            entries[0].period_start,
                            entries[0].period_end,
                            entries[0].as_of,
                        )
                        if is_verified_ledger and entries
                        else ""
                    ),
                    version=ver,
                    citation_restricted=is_restricted,
                    summary=(
                        f"专家工具实绩入参（{tool_name}）"
                        if is_verified_ledger
                        else f"专家订阅对标参考（{tool_name}，非本公司实绩）"
                    ),
                    key_values=kvs,
                )
            )
            added_ids.append(eid)
        return added_ids

    # 账本只读工具 -> 按行/主体增量生成 L* 记录
    lgroups: dict[tuple[str, str, str, str, str, str], list[EvidenceEntry]] = {}
    for e in new_entries:
        if e.evidence_domain not in {"ledger_fact", "derived_scenario"}:
            continue
        lg_key = (
            _row_group_prefix(e.json_path),
            e.entity_dim,
            e.entity_key,
            e.period_start,
            e.period_end,
            e.evidence_domain,
        )
        lgroups.setdefault(lg_key, []).append(e)

    for (row_pfx, _edim, ekey, ps, pe, edom), entries in lgroups.items():
        if not (ps or pe or entries[0].as_of):
            continue
        is_baseline = bool(baseline_periods and (ps, pe) in baseline_periods)
        is_scenario = edom == "derived_scenario"
        eid = pack.next_id("X" if is_scenario else "L")
        entity_label = entries[0].entity_names[0] if entries[0].entity_names else (
            "全公司" if ekey == "company" else ekey
        )
        l_kind: Literal["ledger_fact", "derived_scenario"] = (
            "derived_scenario" if is_scenario else "ledger_fact"
        )
        kvs = []
        seen_kv: set[tuple[str, str, str]] = set()
        for e in entries:
            norm_val, uk, forms = _normalize_entry_value(e)
            dedupe = (e.metric_key, e.entity_key, str(norm_val))
            if dedupe in seen_kv:
                continue
            seen_kv.add(dedupe)
            lbl = _metric_label(e.metric_key)
            elbl = e.entity_names[0] if e.entity_names else entity_label
            if not _text_safe_for_wire(f"{lbl} {elbl}", viewer_role):
                continue
            kvs.append(
                InternalEvidenceValue(
                    metric_key=e.metric_key,
                    metric_label=lbl,
                    entity_key=e.entity_key,
                    entity_label=elbl,
                    unit=e.unit,
                    exact_value=norm_val,
                    unit_kind=uk,
                    display_forms=forms,
                    completeness="verified",
                    domain=l_kind,
                    json_path=e.json_path,
                )
            )
        summary_parts = [
            f"{kv.metric_label} {kv.display_forms[0] if kv.display_forms else kv.exact_value}"
            for kv in kvs[:4]
        ]
        summary = f"{entity_label}：{'；'.join(summary_parts)}" if summary_parts else entity_label
        if is_scenario:
            summary = f"{summary}（假设/情景测算，非本公司实绩）"
        if not _text_safe_for_wire(summary, viewer_role):
            summary = f"{entity_label}（账本核验记录）"
        pack.add_record(
            InternalEvidenceRecord(
                evidence_id=eid,
                kind=l_kind,
                source_tool=tool_name,
                source_ref=f"{tool_name}:{row_pfx}",
                period=_format_period(ps, pe, entries[0].as_of),
                as_of=str(entries[0].as_of or "")[:10],
                is_baseline_period=is_baseline,
                completeness="verified",
                summary=summary[:320],
                key_values=kvs,
            )
        )
        added_ids.append(eid)

    pending_vals = _collect_pending_values_from_payload(tool_name, payload)
    safe_pending = [
        pv
        for pv in pending_vals
        if _text_safe_for_wire(f"{pv.metric_label} {pv.pending_reason}", viewer_role)
    ]
    if safe_pending:
        for pv in safe_pending:
            if pv.pending_reason and pv.pending_reason not in pack.pending_reasons:
                pack.pending_reasons.append(pv.pending_reason)
        eid = pack.next_id("L")
        pack.add_record(
            InternalEvidenceRecord(
                evidence_id=eid,
                kind="ledger_fact",
                source_tool=tool_name,
                source_ref=f"{tool_name}:pending_gaps",
                completeness="pending",
                pending_reason="；".join(
                    dict.fromkeys(pv.pending_reason for pv in safe_pending if pv.pending_reason)
                )[:160],
                summary="账本待核/缺失口径披露（NULL ≠ 0）",
                key_values=safe_pending,
            )
        )
        added_ids.append(eid)
    return added_ids
