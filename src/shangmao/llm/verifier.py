"""Verifier 2.0：全量数字溯源、严格单尺度量纲分桶、双向语义域绑定与沙盘试算强制标识。

硬红线：
- 模型永远不许"自己算"出新数字；所有金额/百分比/时长/数量/日期/裸数字/中文数字均须有出处；
- 百分比严格单尺度（绝不同时写入 d 与 d*100 消除 100 倍二义绕过）；
- 语义事件绑定双向扫描（跨逗号与后置事件词均拦截），且 required_bindings 永不接受 generic 顶替；
- 沙盘试算标识覆盖 bool/int/str 大小写与深层嵌套，严防漏标。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

SIMULATION_MARKERS = ("沙盘试算", "试算", "模拟", "未生效", "假设")

EVENT_DOMAINS: dict[str, dict[str, tuple[str, ...]]] = {
    d: {"keys": tuple(k.split()), "words": tuple(w.split())}
    for d, k, w in (
        ("return", "return refund credit_note rma", "退货 退款 退回 退单 冲红 售后"),
        (
            "inventory",
            "stock inventory available on_hand stock_balance",
            "库存 可售 压货 存货 断货 补货 现货 库龄",
        ),
        (
            "ar",
            "ar receivable overdue unpaid debt ar_balance payment_term credit_term",
            "应收 欠款 账期 逾期 挂账 未收",
        ),
        (
            "payment",
            "payment paid collect collection received receipt cash_in",
            "回款 付款 收款 打款 结款 支付 到账 实收 结清",
        ),
        (
            "cost_profit",
            "cost profit margin purchase_price gross_profit gross_margin",
            "成本 毛利 利润 净利 盈亏 进价 毛利率",
        ),
        (
            "sales",
            "sales revenue order gmv net_sales gross_sales order_amount",
            "销售 订货 出货 开单 下单 动销 净销售 营收 卖了 销售额",
        ),
        (
            "rebate_fee",
            "rebate fee discount budget promo subsidy allowance voucher",
            "返利 费用 扣点 补贴 搭赠 折让 核销 台账",
        ),
    )
}

_MONEY_KEYS = (
    "price", "amount", "cost", "cents", "balance", "fee", "sales", "revenue",
    "profit", "rebate", "discount", "budget", "value", "net_sales", "payment",
    "receivable", "return_amount", "ar", "gmv", "unpaid", "debt", "refund",
    "credit_note", "collection", "received", "receipt", "cash_in", "subsidy",
    "allowance", "voucher", "total", "subtotal", "sum", "amt", "money",
    "cny", "rmb", "turnover", "payable",
)
_QTY_KEYS = (
    "qty", "count", "cnt", "num", "available", "on_hand", "stock", "inventory",
    "bottles", "boxes", "cases", "units", "pcs", "pieces", "bags", "tons",
    "kg", "grams", "stores", "customers", "orders", "lines", "rows", "items",
    "skus", "rank", "index", "seq", "batches", "visits", "hits", "missing",
    "zero", "invalid", "unconfirmed", "reversal", "unlinked", "cross", "open",
    "closed", "passed", "failed", "overdue", "returns", "deliveries", "excluded",
)
_ENTITY_LABEL_KEYS = (
    "store_name", "customer_name", "store_real_name", "entity_name",
    "store_ref", "store_code", "sku", "sku_code", "product_name", "brand", "name",
)
_PCT_POINT_KEYS = ("pct", "percent")
_PCT_RATIO_KEYS = ("rate", "ratio", "margin", "share", "proportion", "growth")
_DUR_DAY_KEYS = ("days", "day")
_DUR_WEEK_KEYS = ("weeks", "week")
_DUR_MONTH_KEYS = ("months", "month")
_DUR_HOUR_KEYS = ("hours", "hour")
_DUR_GENERIC_KEYS = ("horizon", "ttl")
_DUR_KEYS = (
    _DUR_DAY_KEYS + _DUR_WEEK_KEYS + _DUR_MONTH_KEYS + _DUR_HOUR_KEYS + _DUR_GENERIC_KEYS
)
_QTY_UNIT = "箱瓶件家单桶袋提盒吨公斤斤克打份户次批笔个"
_REC_UNIT = ("条", "行", "项")
_REAL_UNIT = "箱瓶件吨公斤斤克元块万天周日个月"
_NEG_WORDS = ("下降", "下跌", "降幅", "减少", "下滑", "亏损", "负", "跌", "降")
_CN_D = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
         "六": 6, "七": 7, "八": 8, "九": 9}
_CN_U = {"十": 10, "百": 100, "千": 1000, "万": 10_000, "亿": 100_000_000}
_CN_ORAL = (
    "一次性", "一系列", "一下子", "一起来", "一体化", "一个人", "一方面",
    "进一步", "下一步", "上一步", "千万注", "千万别", "千万不", "千万要",
    "一成不", "一般来", "一直在", "一起看", "一致认",
    # 快消行业固定专有复合词（绝非编造数量；“两批/三批/一批货”等真实数量仍严格拦截）
    "二批商", "二批户", "二批价", "二批渠", "二批代",
    "一批商", "三批商",
    "一户一", "一店一", "一品一", "一物一", "一城一",
)
# 2 字固定快消行业专名（汉语数量“两批”用“两”不用“二”，因此“二批”专指二级批发商）
_CN_FMCG_EXACT_2CHAR = frozenset({"二批"})
_CN_BARE_IDIOM = frozenset({
    "一下", "一些", "一般", "一致", "一定", "一起", "一直", "一边", "一面", "一样",
    "一律", "一切", "一并", "一再", "一贯", "一举", "一味", "一时", "一旦", "万一",
    "十分", "统一", "唯一", "单一", "双向", "再三", "三方", "千万", "百忙", "一线",
    "二线", "三线", "一成", "第一", "第二", "第三", "第四", "第五", "第六", "第七",
    "第八", "第九", "第十", "一二", "二三", "三五",
})
_CN_ABSTRACT = (
    "重要", "原因", "方案", "参考", "问题", "方面", "步骤", "阶段", "方向",
    "角度", "口径", "指标", "维度", "情况", "环节", "案例", "特点",
)
_CN_PUNCT = "。，、；：？！,.;:…—·"
_TOL = Decimal("0.05")
_DUR_TOL = Decimal("0.05")
_MONEY_TOL = Decimal(50)
_YI_TOL = Decimal(500_000)
# 全角数字/小数点/负号/Unicode 减号（− – —）/百分号统一归一化
_FW = str.maketrans("０１２３４５６７８９．－−–—％", "0123456789.----%")
_NUM = r"[-+]?\d[\d,]*(?:\.\d+)?(?:[eE][+-]?\d+)?"
_RE_CURRENCY_PREFIX = re.compile(
    r"(?P<sign>[-+])?\s*[¥￥]\s*(?P<num>\d[\d,]*(?:\.\d+)?)(?!\d|\.\d|,\d)(?!\s*(?:亿|万|千|百|元|块))"
)
_APPROX = r"(?:多|余|左右|以上|以下)?"
_RE_CN_PCT = re.compile(
    rf"(?P<prefix>百分之|千分之|万分之)\s*"
    rf"(?P<val>{_NUM}|[零一二两三四五六七八九十百千万点]+)"
)
# 中文倍数表达（一倍/两倍/三倍/N倍/翻倍/翻一番/增长了两番/两番等）
_RE_CN_MULT = re.compile(
    rf"(?P<fan>翻(?:了)?(?:[一二两兩三四五六七八九十百\d]+)?(?:番|倍))"
    rf"|(?P<fan_bare>(?:增长|增加|涨|扩|大)(?:了)?(?:[一二两兩三四五六七八九十百\d]+)\s*番)"
    rf"|(?P<bare_fan>(?:[二两兩三四五六七八九十百\d]+)\s*番)"
    rf"|(?P<num>{_NUM}|[零一二两兩三四五六七八九十百千万点]+)\s*倍"
)
_RE_NUM_UNIT = re.compile(
    rf"({_NUM}|[零一二两三四五六七八九十百千万亿]+(?:点[零一二两三四五六七八九]+)?)\s*"
    rf"(亿|万|千|百)?{_APPROX}\s*"
    rf"(亿元|亿块|亿(?![{_QTY_UNIT}条行项])"
    rf"|万元|万块|万(?![{_QTY_UNIT}条行项])"
    rf"|元|块|个百分点|百分点|个点|%|成|个月|个自然周|个周|小时|天|日|周"
    rf"|[{_QTY_UNIT}条行项]|SKU)"
)
_RE_BARE_MULT = re.compile(
    rf"({_NUM})\s*(亿|万|千|百){_APPROX}(?![{_QTY_UNIT}条行项元块%个天日周])"
)
_RE_KW_SHORT = re.compile(
    r"(?<![A-Za-z0-9_.])([-+]?\d[\d,]*(?:\.\d+)?)\s*([wWkK])(?![A-Za-z0-9_])"
    r"(?:\s*(元|块|箱|瓶|件|家|单))?"
)
_RE_CN_BARE = re.compile(r"[一二两三四五六七八九十百千万亿零]{2,}(?:点[零一二两三四五六七八九]+)?")
_RE_ISO = re.compile(r"\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?")
_RE_ISO_YM = re.compile(r"(?<!\d)(\d{4})-(0[1-9]|1[0-2])(?!-\d|\d)")
_RE_CN_DATE = re.compile(r"(\d{1,2})月(\d{1,2})日")
_RE_YM = re.compile(r"(\d{4})年(\d{1,2})月(?!\d{1,2}日)")
_RE_HM = re.compile(r"(?<![\d:])([01]?\d|2[0-3]):([0-5]\d)(?!\d)")
# 严格编码豁免：仅豁免已知技术/系统前缀或白名单连接符编码，绝不吞 1.5w/50k/n=12999/k999999/v100000
_RE_CODE = re.compile(
    r"(?<![A-Za-z0-9_.=-])(?:"
    r"(?:SKU|SO|PO|RET|DOC|EV|TEA|STORE|CAT|S)[-_][A-Za-z0-9][A-Za-z0-9\-_]*"
    r"|(?:SKU|SO|PO|RET|DOC|EV|TEA)\d{1,6}(?:\.\d+)?"
    r"|(?:TOP|Top|top)(?:[1-5]|10)"
    r"|[FELVSMPTBOAC]\d{1,2}(?:\.\d+)?"
    r"|[FELVSMPBOAC]\+\d{1,2}"
    r"|T\+(?:1|3|7|14|30)"
    r"|2B|2C"
    r")(?![A-Za-z0-9_-])"
    r"|(?<![A-Za-z0-9])(?:[Bb]2[BbCc]|[Oo]2[Oo]|[Ss]2[Bb]|[Cc]2[Mm])(?![A-Za-z0-9])"
)
_PAYMENT_TERM_CUE_RE = re.compile(r"(?:账期|赊销|授信|压到|延长|缩短|信用期)")
_RE_SCI = re.compile(
    r"(?<![A-Za-z0-9_])[-+]?\d[\d,]*(?:\.\d+)?[eE][+-]?\d+(?![A-Za-z0-9_])"
)
_RE_YEAR = re.compile(r"(?<!\d)20(?:2\d|3[0-5])\s*年")
_RE_CAL = re.compile(r"(?<!\d)(?:1[0-2]|[1-9])月(?!\d)")
# 严格列表序数豁免：必须有左边界且限于 1..99，绝不截断 （5000） 或 12345、
_RE_ORD = re.compile(
    r"(?:(?<=^)|(?<=[\s。；？！\n：:，,]))"
    r"(?:[(（]\s*[1-9]\d?\s*[)）]|[1-9]\d?\s*[、）)](?!\d)|[1-9]\d?[.．](?=\s|$))"
    r"|第\s*[1-9]\d?"
)
_RE_BARE = re.compile(r"[-+]?\d[\d,]*(?:\.\d+)?(?:[eE][+-]?\d+)?")


@dataclass
class VerificationResult:
    ok: bool
    unverified: list[str] = field(default_factory=list)
    violations: list[dict[str, str]] = field(default_factory=list)


def _strip_invisible_chars(s: str) -> str:
    """剥离全部 Unicode 格式控制符（Cf，含零宽/软连字符/双向控制符）及变体选择符。"""
    return "".join(
        ch for ch in s if unicodedata.category(ch) != "Cf" and not ("\ufe00" <= ch <= "\ufe0f")
    )


def _normalize_unicode_digits(s: str) -> str:
    """将全角及非 ASCII Unicode 十进制数字（如阿拉伯-印度数字 ٣٢٠٠）统一折为 ASCII 数字。"""
    out: list[str] = []
    for ch in s:
        if ch.isdigit() and not ch.isascii():
            try:
                out.append(str(unicodedata.digit(ch)))
                continue
            except ValueError:
                pass
        out.append(ch)
    return "".join(out)


def _dec(s: str) -> Decimal | None:
    try:
        return Decimal(re.sub(r"[,\s]", "", _normalize_unicode_digits(s)))
    except InvalidOperation:
        return None


def _hit(key: str, tokens: tuple[str, ...]) -> bool:
    parts = key.split("_")
    for t in tokens:
        if "_" in t:
            if t in key:
                return True
        elif t in (
            "ar", "ttl", "day", "week", "month", "rate", "ratio", "pct",
            "balance", "sum", "amt", "num", "cnt", "kg", "pcs", "hits",
        ):
            if key == t or t in parts:
                return True
        elif t in key:
            return True
    return False


def _is_truthy_sim(val: Any) -> bool:
    if val is True:
        return True
    if isinstance(val, (int, float, Decimal)) and not isinstance(val, bool) and val == 1:
        return True
    return isinstance(val, str) and val.strip().lower() in {
        "true", "yes", "1", "on", "y", "enabled",
    }


def _cn_int(s: str) -> int | None:
    total = sec = num = 0
    for ch in s:
        if ch in _CN_D:
            num = _CN_D[ch]
        elif ch in "万亿":
            total, sec, num = ((total + sec + num) or 1) * _CN_U[ch], 0, 0
        elif ch in _CN_U:
            sec, num = sec + (num or 1) * _CN_U[ch], 0
    return total + sec + num if s else None


def _cn_dec(s: str) -> Decimal | None:
    head, _, frac = s.partition("点")
    base = _cn_int(head) if head else (0 if frac else None)
    if base is None or any(c not in _CN_D for c in frac):
        return None
    frac_sum = sum(
        (Decimal(_CN_D[c]) / Decimal(10 ** (i + 1)) for i, c in enumerate(frac)),
        Decimal("0"),
    )
    return Decimal(base) + frac_sum


def _pct_ok(v: Decimal, bucket: set[Decimal], *, allow_neg_abs: bool = False) -> bool:
    for c in bucket:
        if abs(v - c) <= _TOL:
            return True
        # 仅当工具原值为负且文本出现"下降/降幅/跌"等反向词时，允许绝对值匹配（禁止 +30% 伪造 -30%）
        if allow_neg_abs and c < 0 and v > 0 and abs(v + c) <= _TOL:
            return True
    return False


@dataclass
class _Facts:
    money: set[Decimal] = field(default_factory=set)
    pct: set[Decimal] = field(default_factory=set)
    change_pct: set[Decimal] = field(default_factory=set)
    duration_days: set[Decimal] = field(default_factory=set)
    duration_weeks: set[Decimal] = field(default_factory=set)
    duration_months: set[Decimal] = field(default_factory=set)
    duration_hours: set[Decimal] = field(default_factory=set)
    duration_generic: set[Decimal] = field(default_factory=set)
    qty: set[Decimal] = field(default_factory=set)
    multiple: set[Decimal] = field(default_factory=set)
    unknown: set[Decimal] = field(default_factory=set)
    list_counts: set[Decimal] = field(default_factory=set)
    dates: set[str] = field(default_factory=set)
    raw_strings: set[str] = field(default_factory=set)
    domain_values: dict[str, set[Decimal]] = field(default_factory=dict)
    generic_values: set[Decimal] = field(default_factory=set)
    entity_values: dict[str, set[Decimal]] = field(default_factory=dict)
    simulation: bool = False

    @property
    def duration_all(self) -> set[Decimal]:
        return (
            self.duration_days
            | self.duration_weeks
            | self.duration_months
            | self.duration_hours
            | self.duration_generic
        )


def _extract_dict_entity(obj: dict[str, Any]) -> str | None:
    for ek in _ENTITY_LABEL_KEYS:
        val = obj.get(ek)
        if isinstance(val, str):
            clean = val.strip()
            if 2 <= len(clean) <= 40 and not clean.isdigit():
                return clean
    return None


def _collect(tool_results: list[dict[str, Any]]) -> _Facts:
    f = _Facts()

    def add_date(s: str) -> None:
        m = re.match(r"(\d{4}-\d{2}-\d{2})(?:[ T](\d{2}:\d{2}))?", s)
        if m:
            iso = m.group(1)
            f.dates.update((iso, f"{int(iso[5:7])}月{int(iso[8:10])}日", iso[:7]))
            if m.group(2):
                f.dates.add(m.group(2))
        elif re.fullmatch(r"\d{4}-\d{2}", s):
            f.dates.add(s)

    def add_num(key: str, d: Decimal, active_entity: str | None) -> None:
        k = key.lower()
        no_money = (
            any(
                tok in k
                for tok in (
                    "qty", "count", "cnt", "days", "weeks", "months", "hours",
                    "boxes", "bottles", "cases", "items", "lines", "rows",
                )
            )
            and "cents" not in k
        )
        is_money_explicit = "cents" in k or "price" in k
        if _hit(k, _PCT_POINT_KEYS) and not is_money_explicit:
            val = d
            bucket = f.pct
        elif _hit(k, _PCT_RATIO_KEYS) and not is_money_explicit:
            val = d * 100 if abs(d) <= 1 else d
            bucket = f.pct
        elif _hit(k, _DUR_DAY_KEYS) and not is_money_explicit:
            val = d
            bucket = f.duration_days
        elif _hit(k, _DUR_WEEK_KEYS) and not is_money_explicit:
            val = d
            bucket = f.duration_weeks
        elif _hit(k, _DUR_MONTH_KEYS) and not is_money_explicit:
            val = d
            bucket = f.duration_months
        elif _hit(k, _DUR_HOUR_KEYS) and not is_money_explicit:
            val = d
            bucket = f.duration_hours
        elif _hit(k, _DUR_GENERIC_KEYS) and not is_money_explicit:
            val = d
            bucket = f.duration_generic
        elif _hit(k, _MONEY_KEYS) and not no_money:
            val = d / 100 if "cents" in k else d
            bucket = f.money
        elif _hit(k, _QTY_KEYS):
            val = d
            bucket = f.qty
        else:
            val = d
            bucket = f.unknown
        bucket.add(val)
        if bucket is f.pct and any(
            ctok in k
            for ctok in (
                "change", "growth", "delta", "yoy", "mom", "dod", "wow",
                "increase", "decrease", "drop", "rise", "surge",
                "涨", "降", "增", "变动", "环比", "同比",
            )
        ):
            f.change_pct.add(val)
        if (
            any(
                tok in k
                for tok in ("multiple", "multiplier", "fold", "times_of", "ratio_multiple")
            )
            or "倍" in k
            or (("growth" in k or "change" in k) and "ratio" in k and abs(d) >= 1)
        ):
            f.multiple.add(d)
        if active_entity is not None:
            f.entity_values.setdefault(active_entity, set()).update((val, abs(val)))
        matched_dom = False
        for dom, spec in EVENT_DOMAINS.items():
            if dom == "ar" and any(w in k for w in ("stock", "inventory", "discount_pool")):
                continue
            if _hit(k, spec["keys"]):
                f.domain_values.setdefault(dom, set()).add(val)
                matched_dom = True
                break
        if not matched_dom:
            f.generic_values.add(val)

    def walk(obj: Any, key: str, active_entity: str | None = None) -> None:
        if isinstance(obj, dict):
            mode_val = obj.get("mode")
            if (
                any(
                    _is_truthy_sim(obj.get(sk))
                    for sk in (
                        "is_simulation", "simulation", "simulated",
                        "dry_run", "is_dry_run", "sandbox", "sandbox_mode",
                    )
                )
                or (
                    isinstance(mode_val, str)
                    and mode_val.strip().lower()
                    in {"simulation", "sandbox", "dry_run", "试算", "沙盘"}
                )
            ):
                f.simulation = True
            ent = _extract_dict_entity(obj) or active_entity
            for k, v in obj.items():
                if isinstance(v, (list, tuple)) and (not v or all(isinstance(i, dict) for i in v)):
                    f.list_counts.add(Decimal(len(v)))
                walk(v, str(k), ent)
        elif isinstance(obj, (list, tuple)):
            for v in obj:
                walk(v, key, active_entity)
        elif isinstance(obj, (datetime, date)):
            add_date(obj.isoformat())
        elif isinstance(obj, (int, float, Decimal)) and not isinstance(obj, bool):
            if (d := _dec(str(obj))) is not None:
                add_num(key, d, active_entity)
        elif isinstance(obj, str):
            f.raw_strings.add(obj)
            add_date(obj)

    for item in tool_results:
        walk(item, "", None)
    return f


def _find_event_domain(text: str, pos: int, end_pos: int) -> str:
    """在数值所在子句先向前查找最近事件词；若同子句无词，跨逗号向前 14 字或向后 12 字查找。"""
    # 1. 同子句（逗号/分号/句号切分）向前 14 字取最右
    sub_start = pos - 1
    while sub_start >= 0 and text[sub_start] not in "。；？！\n，,;、":
        sub_start -= 1
    sub_start += 1
    sub_end = end_pos
    while sub_end < len(text) and text[sub_end] not in "。；？！\n，,;":
        sub_end += 1

    def best_rightmost(seg: str) -> str:
        best_i, best_d = -1, ""
        for dm, spec in EVENT_DOMAINS.items():
            for w in spec["words"]:
                i = seg.rfind(w)
                if i > best_i:
                    best_i, best_d = i, dm
        return best_d

    def best_leftmost(seg: str) -> str:
        best_i, best_d = len(seg) + 1, ""
        for dm, spec in EVENT_DOMAINS.items():
            for w in spec["words"]:
                i = seg.find(w)
                if i != -1 and i < best_i:
                    best_i, best_d = i, dm
        return best_d

    # 优先同子句前文
    dom = best_rightmost(text[sub_start:pos][-14:])
    if dom:
        return dom
    # 其次同子句后文（拦截 "5000 元是本季成本"）
    dom = best_leftmost(text[end_pos:sub_end][:12])
    if dom:
        return dom
    # 最后跨逗号在同整句内向前 14 字（拦截 "成本，5000 元"）；
    # 若该前序域词之后在逗号前已有数字（如 "退货率 0.6%，一共 75 单"），不错绑后续子句
    sent_start = pos - 1
    while sent_start >= 0 and text[sent_start] not in "。；？！\n":
        sent_start -= 1
    sent_start += 1
    cross_seg = text[sent_start:pos][-14:]
    best_i, best_d, best_end = -1, "", -1
    for dm, spec in EVENT_DOMAINS.items():
        for w in spec["words"]:
            i = cross_seg.rfind(w)
            if i > best_i:
                best_i, best_d, best_end = i, dm, i + len(w)
    if not best_d:
        return ""
    after_word = cross_seg[best_end:]
    comma_idx = -1
    for sep in ("，", ",", ";", "、"):
        ci = after_word.find(sep)
        if ci != -1 and (comma_idx == -1 or ci < comma_idx):
            comma_idx = ci
    if comma_idx != -1 and re.search(
        r"[\d%％零一二两三四五六七八九十百千万亿]", after_word[:comma_idx]
    ):
        return ""
    return best_d


def verify_text(
    text_out: str,
    tool_results: list[dict[str, Any]],
    *,
    strict_bare_numbers: bool = True,
    required_bindings: dict[str, str] | None = None,
) -> VerificationResult:
    """校验 LLM 输出文本。tool_results 是本次回答用过的全部工具返回。"""
    f = _collect(tool_results)
    cleaned_out = _strip_invisible_chars(text_out)
    text = re.sub(
        r"(?<!\.\d)(?<!\.\d\d)(?<!\.\d\d\d)(?<!\.\d\d\d\d)(?<=\d)，(?=\d{3}(?!\d))",
        ",",
        _normalize_unicode_digits(cleaned_out.translate(_FW)),
    )
    chars = list(text)
    rec = f.qty | f.list_counts | {Decimal(len(tool_results))}
    unv: list[str] = []
    viol: list[dict[str, str]] = []
    hits: list[tuple[int, int, Decimal, str, bool]] = []

    def report(kind: str, token: str = "") -> None:
        unv.append(f"{kind} {token}".rstrip())
        viol.append({"kind": kind, "token": token})

    def consume(a: int, b: int) -> None:
        for i in range(a, min(b, len(chars))):
            chars[i] = " "

    def subclause_bounds(pos: int) -> tuple[int, int]:
        s = pos - 1
        while s >= 0 and text[s] not in "。；？！\n，,;":
            s -= 1
        e = pos
        while e < len(text) and text[e] not in "。；？！\n，,;":
            e += 1
        return s + 1, e

    # 1. 日期/时间校验
    date_rules: list[tuple[re.Pattern[str], Any]] = [
        (_RE_ISO, lambda m: [m.group(0)[:10]] + [m.group(0)[11:16]] * (len(m.group(0)) > 15)),
        (_RE_ISO_YM, lambda m: [f"{m.group(1)}-{m.group(2)}"]),
        (_RE_YM, lambda m: [f"{m.group(1)}-{int(m.group(2)):02d}"]),
        (_RE_CN_DATE, lambda m: [f"{int(m.group(1))}月{int(m.group(2))}日"]),
        (_RE_HM, lambda m: [f"{int(m.group(1)):02d}:{m.group(2)}"]),
    ]
    for pat, fmt in date_rules:
        for m in pat.finditer("".join(chars)):
            if any(v not in f.dates for v in fmt(m)):
                report("日期", m.group(0))
            consume(m.start(), m.end())

    # 1.5 "百分之X/千分之X/万分之X" 中文百分比优先提取
    for m in _RE_CN_PCT.finditer("".join(chars)):
        prefix = m.group("prefix")
        tok = m.group("val")
        v = _dec(tok) if (tok[0].isdigit() or tok[0] in "+-") else _cn_dec(tok)
        if v is not None:
            if prefix == "千分之":
                v = v / Decimal(10)
            elif prefix == "万分之":
                v = v / Decimal(100)
        if v is None:
            report("不可解析数字", m.group(0))
        else:
            prev_ctx = text[max(0, m.start() - 8):m.start()]
            allow_neg = any(w in prev_ctx for w in _NEG_WORDS)
            if prefix in ("千分之", "万分之"):
                tol_small = Decimal("0.005")
                ok_pct = any(abs(v - c) <= tol_small for c in f.pct)
                if not ok_pct and allow_neg:
                    ok_pct = any(
                        c < 0 and v > 0 and abs(v + c) <= tol_small for c in f.pct
                    )
            else:
                ok_pct = _pct_ok(v, f.pct, allow_neg_abs=allow_neg)
            if not ok_pct:
                report("百分比", m.group(0))
            hits.append((m.start(), m.end(), v, m.group(0), False))
        consume(m.start(), m.end())

    # 1.6 中文倍数表达（一倍/两倍/三倍/N倍/翻倍/翻一番/增长了两番）同样必须可溯源，绝不静默放行
    for m in _RE_CN_MULT.finditer("".join(chars)):
        tok = m.group(0)
        factor_candidates: tuple[Decimal, ...] = ()
        is_growth_word = False
        if m.group("fan") is not None:
            fan_txt = m.group("fan")
            tail = fan_txt[1:]
            if tail.startswith("了"):
                tail = tail[1:]
            is_fan_power = tail.endswith("番")
            tail = re.sub(r"(?:番|倍)$", "", tail)
            if not tail or tail in ("一", "1"):
                factor_candidates = (Decimal(2),)
            else:
                cnt = _dec(tail) if (tail[0].isdigit() or tail[0] in "+-") else _cn_dec(tail)
                if cnt is not None:
                    if is_fan_power:
                        # 中文“翻N番”为 2^N（翻一番=2倍，翻两番=4倍，翻三番=8倍）
                        if cnt == int(cnt) and 1 <= int(cnt) <= 20:
                            factor_candidates = (Decimal(2) ** int(cnt),)
                    else:
                        factor_candidates = (cnt + Decimal(1),) if cnt >= 2 else (Decimal(2),)
        elif m.group("fan_bare") is not None or m.group("bare_fan") is not None:
            raw_fb = m.group("fan_bare") or m.group("bare_fan") or ""
            num_part = re.sub(r"^(?:增长|增加|涨|扩|大)(?:了)?", "", raw_fb)
            num_part = re.sub(r"\s*番$", "", num_part)
            cnt = (
                _dec(num_part)
                if (num_part and (num_part[0].isdigit() or num_part[0] in "+-"))
                else _cn_dec(num_part)
            )
            if cnt is not None and cnt == int(cnt) and 1 <= int(cnt) <= 20:
                factor_candidates = (Decimal(2) ** int(cnt),)
            is_growth_word = True
        else:
            num_txt = m.group("num")
            cnt = (
                _dec(num_txt)
                if (num_txt and (num_txt[0].isdigit() or num_txt[0] in "+-"))
                else _cn_dec(num_txt or "")
            )
            prev_mult_ctx = text[max(0, m.start() - 4):m.start()]
            is_growth_word = any(w in prev_mult_ctx for w in ("增长", "增加", "涨", "多", "高"))
            if cnt is not None:
                if cnt == Decimal(1):
                    # “增长一倍”明确为 2x (+100%)，绝不匹配 1x/0%；裸“一倍”仅匹配显式倍数
                    factor_candidates = (
                        (Decimal(2),) if is_growth_word else (Decimal(1), Decimal(2))
                    )
                else:
                    factor_candidates = (cnt,)
        if not factor_candidates:
            report("不可解析数字", tok)
        else:
            ok_mult = any(
                fac in f.multiple
                or (
                    fac != Decimal(1)
                    and (
                        _pct_ok((fac - 1) * Decimal(100), f.change_pct)
                        or (is_growth_word and _pct_ok(fac * Decimal(100), f.change_pct))
                    )
                )
                for fac in factor_candidates
            )
            if not ok_mult:
                report("倍数", tok)
            hits.append((m.start(), m.end(), factor_candidates[0], tok, False))
        consume(m.start(), m.end())

    # 2. 英文数量级简写（1.5w / 50k）优先提取，防被 _RE_CODE 吞掉
    for m in _RE_KW_SHORT.finditer("".join(chars)):
        v = _dec(m.group(1))
        mult = Decimal(10_000) if m.group(2).lower() == "w" else Decimal(1_000)
        unit = m.group(3) or ""
        if v is None:
            report("不可解析数字", m.group(0))
        else:
            val = v * mult
            if unit in ("元", "块"):
                if not any(abs(val - c) <= _MONEY_TOL for c in f.money):
                    report("金额", m.group(0))
            elif unit:
                if val not in f.qty:
                    report("数量", m.group(0))
            elif val not in (f.money | f.qty):
                report("裸数字", m.group(0))
            hits.append((m.start(), m.end(), val, m.group(0), unit in ("元", "块")))
        consume(m.start(), m.end())

    # 2.5 货币前缀金额（含负号在 ¥ 前的情况，如 -¥11,857.52、¥489,148.26）
    for m in _RE_CURRENCY_PREFIX.finditer("".join(chars)):
        raw_num = (m.group("sign") or "") + m.group("num")
        v = _dec(raw_num)
        if v is None:
            report("不可解析数字", m.group(0))
        else:
            if v not in f.money:
                report("金额", m.group(0))
            hits.append((m.start(), m.end(), v, m.group(0), False))
        consume(m.start(), m.end())

    # 3. 阿拉伯数字与中文数字 + 单位校验
    mult_map = {
        "亿": Decimal(100_000_000),
        "万": Decimal(10_000),
        "千": Decimal(1_000),
        "百": Decimal(100),
    }
    unit_mult_map = {
        "亿元": Decimal(100_000_000),
        "亿块": Decimal(100_000_000),
        "亿": Decimal(100_000_000),
        "万元": Decimal(10_000),
        "万块": Decimal(10_000),
        "万": Decimal(10_000),
    }

    def route(
        v: Decimal, unit: str, mult_ch: str | None, pos: int
    ) -> tuple[bool, str, Decimal, Decimal]:
        if unit in unit_mult_map:
            scale = unit_mult_map[unit] * (mult_map[mult_ch] if mult_ch else Decimal(1))
            w = v * scale
            tol = _YI_TOL if scale >= Decimal(100_000_000) else _MONEY_TOL
            return any(abs(w - c) <= tol for c in f.money), "金额", w, tol
        if mult_ch in ("亿", "万") and unit in ("元", "块"):
            scale = mult_map[mult_ch]
            w = v * scale
            tol = _YI_TOL if mult_ch == "亿" else _MONEY_TOL
            return any(abs(w - c) <= tol for c in f.money), "金额", w, tol
        if mult_ch:
            v *= mult_map[mult_ch]
        if unit in ("元", "块"):
            return v in f.money, "金额", v, Decimal(0)
        if unit in ("成", "%", "个点", "百分点", "个百分点"):
            v = v * 10 if unit == "成" else v
            prev_ctx = text[max(0, pos - 8):pos]
            allow_neg = any(w in prev_ctx for w in _NEG_WORDS)
            return _pct_ok(v, f.pct, allow_neg_abs=allow_neg), "百分比", v, Decimal(0)
        if unit in ("天", "日"):
            d_set = f.duration_days | f.duration_generic
            return (
                v in d_set or any(abs(v - c) <= _DUR_TOL for c in d_set),
                "时长",
                v,
                _DUR_TOL,
            )
        if unit in ("周", "个周", "个自然周"):
            w_set = f.duration_weeks | f.duration_generic
            return (
                v in w_set or any(abs(v - c) <= _DUR_TOL for c in w_set),
                "时长",
                v,
                _DUR_TOL,
            )
        if unit == "小时":
            h_set = f.duration_hours | f.duration_generic
            return (
                v in h_set or any(abs(v - c) <= _DUR_TOL for c in h_set),
                "时长",
                v,
                _DUR_TOL,
            )
        if unit == "个月":
            m_set = f.duration_months | f.duration_generic
            return (
                v in m_set or any(abs(v - c) <= _DUR_TOL for c in m_set),
                "时长",
                v,
                _DUR_TOL,
            )
        return (v in rec if unit in _REC_UNIT else v in f.qty), "数量", v, Decimal(0)

    tol_hits: list[tuple[int, int, Decimal, str, Decimal]] = [
        (a, b, val, tok, _MONEY_TOL if is_w else Decimal(0)) for a, b, val, tok, is_w in hits
    ]

    for m in _RE_NUM_UNIT.finditer("".join(chars)):
        tok, mult_ch, unit = m.group(1), m.group(2), m.group(3)
        p = chars[m.start(1) - 1] if m.start(1) else ""
        cn = not (tok[0].isdigit() or tok[0] in "+-")
        if cn and (
            text[m.start():m.end() + 1] in _CN_ORAL
            or text[m.start():m.end()] in _CN_FMCG_EXACT_2CHAR
        ):
            consume(m.start(), m.end())
            continue
        if cn and unit == "个" and not mult_ch:
            tail = text[m.end():m.end() + 2]
            if tail in _CN_ABSTRACT and tok == "一":
                consume(m.start(), m.end())
                continue
        if p == "第" or (
            cn
            and (tok in ("万一", "千万", "十分") or (bool(p) and p in "统唯单再每"))
            and unit not in _REAL_UNIT
        ):
            consume(m.start(), m.end())
            continue
        # 单独的量级字（如"亿"）若无系数不能直接通过（防"3.2亿元"被拆成 3.2 与 亿）
        if cn and tok in ("亿", "万", "千", "百") and not mult_ch:
            report("金额" if unit in ("元", "块") else "裸数字", m.group(0))
            consume(m.start(), m.end())
            continue
        v = _cn_dec(tok) if cn else _dec(tok)
        sign_consume_start = m.start(1)
        if v is not None and not cn and tok[0] not in "+-":
            prefix_win = "".join(chars[max(0, m.start(1) - 6) : m.start(1)])
            pm = re.search(r"([-+])\s*[¥￥]\s*$", prefix_win)
            if pm is not None:
                if pm.group(1) == "-":
                    v = -v
                sign_consume_start = max(0, m.start(1) - 6) + pm.start()
        if v is None:
            report("不可解析数字", m.group(0))
        else:
            ok, kind, val, tol = route(v, unit, mult_ch, m.start(1))
            if not ok:
                report(kind, m.group(0))
            tol_hits.append((sign_consume_start, m.end(), val, m.group(0), tol))
        consume(min(m.start(), sign_consume_start), m.end())

    # 3.5 无单位乘数阿拉伯数字（3亿 / 3千 / 3百）防拆成裸 3 绕过
    for m in _RE_BARE_MULT.finditer("".join(chars)):
        v = _dec(m.group(1))
        mc = m.group(2)
        if v is None:
            report("不可解析数字", m.group(0))
        else:
            val = v * mult_map[mc]
            tol = _YI_TOL if mc == "亿" else (_MONEY_TOL if mc == "万" else Decimal(0))
            ok_money = any(abs(val - c) <= tol for c in f.money)
            ok_qty = val in f.qty
            if not (ok_money or ok_qty):
                report("金额" if mc in ("亿", "万") else "数量", m.group(0))
            tol_hits.append((m.start(), m.end(), val, m.group(0), tol))
        consume(m.start(), m.end())

    # 4. 裸中文数字兜底（防 "三百余万" / "一千六百多" 绕过）
    for m in _RE_CN_BARE.finditer("".join(chars)):
        tok = m.group(0)
        p = text[m.start() - 1] if m.start() else ""
        if p == "第" or tok in _CN_BARE_IDIOM:
            continue
        if text[m.start():m.end() + 1] in _CN_ORAL:
            continue
        v = _cn_dec(tok)
        if v is None:
            report("不可解析数字", tok)
        else:
            if (
                v not in (f.money | f.qty | f.duration_all | f.list_counts)
                and not _pct_ok(v, f.pct)
            ):
                report("裸数字", tok)
            tol_hits.append((m.start(), m.end(), v, tok, Decimal(0)))
        consume(m.start(), m.end())

    # 5. 无单位裸阿拉伯数字与裸科学计数法兜底（先收进 tol_hits，覆盖语义与 required_bindings）
    if strict_bare_numbers:
        def _sci(mm: re.Match[str]) -> str:
            v = _dec(mm.group(0))
            if v is None:
                report("不可解析数字", mm.group(0))
            else:
                if (
                    v not in (f.money | f.duration_all | f.qty | f.list_counts)
                    and not _pct_ok(v, f.pct)
                ):
                    report("裸数字", mm.group(0))
                tol_hits.append((mm.start(), mm.end(), v, mm.group(0), Decimal(0)))
            return " " * (mm.end() - mm.start())

        def _blank(mm: re.Match[str]) -> str:
            return " " * (mm.end() - mm.start())

        def _blank_code(mm: re.Match[str]) -> str:
            tok_c = mm.group(0)
            if tok_c.startswith("T+"):
                prev_c = text[max(0, mm.start() - 8):mm.start()]
                if _PAYMENT_TERM_CUE_RE.search(prev_c):
                    return tok_c
            return " " * (mm.end() - mm.start())

        # 先把工具证据中原文出现的单号/编码整串抹空（带数字边界防 "1.5" 吞掉 "11.5"）
        s = _RE_SCI.sub(_sci, "".join(chars))
        for r in sorted(
            (
                r
                for r in f.raw_strings
                if 1 < len(r) <= 64
                and any(c.isdigit() for c in r)
                and any(not c.isdigit() for c in r)
            ),
            key=len,
            reverse=True,
        ):
            pat_r = re.compile(r"(?<![0-9.])" + re.escape(r) + r"(?![0-9])")
            s = pat_r.sub(_blank, s)
        s = _RE_CODE.sub(_blank_code, s)
        s = _RE_ORD.sub(_blank, _RE_YEAR.sub(_blank, _RE_CAL.sub(_blank, s)))
        for m in _RE_BARE.finditer(s):
            v = _dec(m.group(0))
            if v is None:
                report("不可解析数字", m.group(0))
                continue
            if (
                v not in (f.money | f.duration_all | f.qty | f.list_counts)
                and not _pct_ok(v, f.pct)
            ):
                report("裸数字", m.group(0))
            tol_hits.append((m.start(), m.end(), v, m.group(0), Decimal(0)))

    # 6. 语义事件双向绑定校验（同时覆盖带单位与无单位数字）
    for pos, end_pos, v, tok, tol in tol_hits:
        dom = _find_event_domain(text, pos, end_pos)
        if not dom:
            continue
        if tol > 0:
            owners = [
                dm
                for dm, sv in f.domain_values.items()
                if any(abs(v - c) <= tol for c in sv)
            ]
            in_generic = any(abs(v - c) <= tol for c in f.generic_values)
        else:
            owners = [dm for dm, sv in f.domain_values.items() if v in sv]
            in_generic = v in f.generic_values
        if dom not in owners and not in_generic and owners:
            report("语义错绑", f"{dom} vs 工具{'/'.join(owners)}: {tok}")

    # 6.5 多实体归属校验：先同逗号子句（前优先、倒装后补），子句无实体时回退整句
    _sent_sep = re.compile(r"[。；;\n!?！？]")

    def _sentence_bounds(pos: int) -> tuple[int, int]:
        s_start = 0
        for m in _sent_sep.finditer(text, 0, pos):
            s_start = m.end()
        m_after = _sent_sep.search(text, pos)
        s_end = m_after.start() if m_after else len(text)
        return s_start, s_end

    def _pick_entity_in_span(
        span_start: int, span_end: int, num_pos: int, names: list[str]
    ) -> str | None:
        sub = text[span_start:span_end]
        rel_pos = num_pos - span_start
        before_matches: list[tuple[int, int, str]] = []
        after_matches: list[tuple[int, int, str]] = []
        for ename in names:
            # 1) 数值前最近实体；同结束位优先最长实体名（防“华联超市”盖过“北京华联超市”）
            ridx = sub.rfind(ename, 0, rel_pos)
            if ridx != -1:
                before_matches.append((ridx + len(ename), len(ename), ename))
            # 2) 倒装句（如“销售额为200元的是甲店”）：取数值后最近实体，同起始位优先最长
            fidx = sub.find(ename, rel_pos)
            if fidx != -1:
                after_matches.append((fidx, -len(ename), ename))
        if before_matches:
            before_matches.sort(reverse=True)
            return before_matches[0][2]
        if after_matches:
            after_matches.sort()
            return after_matches[0][2]
        return None

    if len(f.entity_values) >= 2:
        ent_names = sorted(f.entity_values, key=len, reverse=True)
        for pos, _end_pos, v, tok, tol in tol_hits:
            sc_s, sc_e = subclause_bounds(pos)
            chosen_ent = _pick_entity_in_span(sc_s, sc_e, pos, ent_names)
            if chosen_ent is None:
                sn_s, sn_e = _sentence_bounds(pos)
                chosen_ent = _pick_entity_in_span(sn_s, sn_e, pos, ent_names)
            if chosen_ent is None:
                continue
            own_vals = f.entity_values[chosen_ent]
            in_own = (
                any(abs(v - c) <= tol for c in own_vals) if tol > 0 else v in own_vals
            )
            if not in_own:
                other_owners = [
                    en
                    for en, sv in f.entity_values.items()
                    if en != chosen_ent
                    and (any(abs(v - c) <= tol for c in sv) if tol > 0 else v in sv)
                ]
                if other_owners:
                    report("实体错绑", f"{chosen_ent} 不含 {tok}（归属 {'/'.join(other_owners)}）")

    # 7. 显式 required_bindings 严格校验（按子句切分，覆盖无单位数字，永不接受 generic 顶替）
    for phrase, dom in (required_bindings or {}).items():
        if not phrase:
            continue
        idx = text.find(phrase)
        while idx != -1:
            cs, ce = subclause_bounds(idx)
            dom_vals = f.domain_values.get(dom, set())
            for pos, _end_pos, v, tok, tol in tol_hits:
                if cs <= pos < ce:
                    matched = (
                        any(abs(v - c) <= tol for c in dom_vals)
                        if tol > 0
                        else v in dom_vals
                    )
                    if not matched:
                        report("语义错绑", f"需绑定{dom}: {tok}")
            idx = text.find(phrase, idx + len(phrase))

    # 8. 沙盘试算强制标识
    if f.simulation and not any(mk in text for mk in SIMULATION_MARKERS):
        report("缺少沙盘试算标识")

    return VerificationResult(ok=not unv, unverified=unv, violations=viol)
