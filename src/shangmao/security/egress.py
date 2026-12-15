"""DataEgressGuard：任何数据发往 LLM 或企微前的字段剥离/掩码。

策略来自 configs/customers/<tenant>/data_egress_policy.yaml，三类出口：
- llm：发往大模型的工具结果；
- wecom_group：群聊（强制只出全员可见摘要，明细走鉴权短链）；
- wecom_private：私信（按接收人角色仍要做字段级限制）。

fail-closed：策略文件缺失或字段未声明时，按最严处理（剥离）。

V2-WO-00 守门加固（只增不改，既有接口与行为保持不变）：
- normalize_key：统一 NFKC/去空白/camelCase->snake_case/小写键名归一化；
- PLATFORM_IMMUTABLE_LLM_DENY：平台不可削减的 LLM 禁出网集合，策略只能并集；
- ToolOutputSchema.effective_class：按 derived_from 链做污染传播，防环，未声明即不可出网；
- DataEgressGuard.filter_llm_allowlist：LLM 出口白名单，反推进价组合一律拦在受污染一侧；
- StorePseudonymizer：全 payload 预扫登记门店真名，结构字段与自由文本同步脱敏，本地边界还原。
"""

from __future__ import annotations

import os
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

import yaml

_TRUTHY_FLAGS: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_TENANT_CONFIG_PARENT_DIRS: tuple[str, ...] = ("customers", "tenants")


def is_global_zero_egress_enabled() -> bool:
    """检查全局环境变量 SMB_ZERO_EGRESS 是否开启。"""
    return os.environ.get("SMB_ZERO_EGRESS", "").strip().lower() in _TRUTHY_FLAGS


_TENANT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
_LOCK_FILENAME = "effective_config.lock.yaml"
INVISIBLE_AND_CTRL_RE = re.compile(
    r"[\x00-\x1f\x7f\u00ad\u061c\u180e\u200b-\u200f\u202a-\u202e"
    r"\u2060-\u2064\u2066-\u206f\ufeff]"
)


def strip_invisible_and_ctrl(text: str, *, preserve_whitespace: bool = True) -> str:
    """移除全部不可见格式字符（Unicode Cf）与 ASCII 控制字符，默认保留 \\n/\\r/\\t 供脱敏器复用。"""
    if not text:
        return text
    keep = "\n\r\t" if preserve_whitespace else ""

    def _is_stripped(ch: str) -> bool:
        code = ord(ch)
        if code < 32 and ch not in keep:
            return True
        if code == 127:
            return True
        return ch in "\u00ad\u2060" or unicodedata.category(ch) == "Cf"

    if not any(_is_stripped(ch) for ch in text):
        return text
    return "".join(ch for ch in text if not _is_stripped(ch))


@dataclass(frozen=True)
class EgressLockStatus:
    """结构化零外传锁定状态（区分全局 SMB_ZERO_EGRESS 与租户 V2 策略锁）。"""

    locked: bool
    reason: str
    global_env_locked: bool
    tenant_v2_locked: bool


def check_zero_egress_status(
    tenant_id: str | None = None, config_dir: Path | None = None
) -> EgressLockStatus:
    """全仓统一的 Fail-Closed 零外传门禁（返回结构化锁来源，供本地 Ollama 豁免等策略精确判断）。

    命中任一条即判定锁定：
    1. 环境变量 SMB_ZERO_EGRESS=1/true/yes/on（标记 global_env_locked=True）；
    2. 当传入 tenant_id 时，同时核查租户策略锁：
       - <config_dir>/customers/<tenant_id> 或 <config_dir>/tenants/<tenant_id> 任一存在但策略锁
         缺失、损坏、篡改或锁定为 pure_on_premise_template_only；
       - <config_dir>/<tenant_id>/effective_config.lock.yaml 直挂锁文件存在且损坏/篡改/纯本地；
       - <config_dir>/effective_config.lock.yaml 根目录锁文件存在且损坏/篡改/租户不匹配/纯本地
         （与 v2_runtime.resolve_tenant_v2_runtime 保持一致）。
    当全局与租户锁同时命中时，两个布尔标记均为 True，杜绝全局开关弱化租户纯本地锁。
    """
    global_locked = is_global_zero_egress_enabled()
    global_reason = (
        "全局零外传开关 SMB_ZERO_EGRESS 已开启，禁止任何经营数据外传"
        if global_locked
        else ""
    )
    tenant_locked = False
    tenant_reason = ""

    if tenant_id:
        if (
            not isinstance(tenant_id, str)
            or not _TENANT_ID_RE.fullmatch(tenant_id)
            or ".." in tenant_id
        ):
            tenant_locked = True
            tenant_reason = "租户标识非法（疑似路径穿越），已按 Fail-Closed 判定为零外传锁定"
        else:
            try:
                from shangmao.v2_runtime import (
                    iter_tenant_v2_lock_candidates,
                    load_v2_runtime_context,
                )

                root, candidates = iter_tenant_v2_lock_candidates(config_dir, tenant_id)
                for label, tenant_path, fail_when_dir_without_lock in candidates:
                    if not (tenant_path.exists() or tenant_path.is_symlink()):
                        continue
                    lock_file = tenant_path / _LOCK_FILENAME
                    # 直挂目录及配置根目录仅在明确存在锁文件（含断链符号链接）时生效，
                    # 避免误锁普通配置目录。
                    if (
                        not fail_when_dir_without_lock
                        and not (lock_file.exists() or lock_file.is_symlink())
                    ):
                        continue
                    try:
                        v2_rt = load_v2_runtime_context(
                            tenant_path, allowed_root=root, expected_tenant_id=tenant_id
                        )
                    except Exception as exc:
                        tenant_locked = True
                        tenant_reason = (
                            f"租户 V2 策略锁文件校验异常（{type(exc).__name__}），"
                            "已按 Fail-Closed 判定为零外传锁定"
                        )
                        break
                    if v2_rt is None:
                        tenant_locked = True
                        tenant_reason = (
                            f"租户目录 {label} 已存在但 V2 策略锁文件缺失、损坏或被篡改，"
                            "已按 Fail-Closed 判定为零外传锁定"
                        )
                        break
                    if v2_rt.is_pure_on_premise:
                        tenant_locked = True
                        tenant_reason = (
                            f"租户 V2 策略锁（{label}）锁定为 pure_on_premise_template_only，"
                            "禁止任何经营数据外传"
                        )
                        break
            except Exception as exc:
                tenant_locked = True
                tenant_reason = (
                    f"零外传门禁核查异常（{type(exc).__name__}），已按 Fail-Closed 判定为锁定"
                )

    locked = global_locked or tenant_locked
    reason = tenant_reason or global_reason
    return EgressLockStatus(
        locked=locked,
        reason=reason,
        global_env_locked=global_locked,
        tenant_v2_locked=tenant_locked,
    )


def is_zero_egress_locked(
    tenant_id: str | None = None, config_dir: Path | None = None
) -> tuple[bool, str]:
    """全仓统一的 Fail-Closed 零外传门禁，供云端大脑、群推送、高德采集与 MCP 等一切出网出口复用。"""
    status = check_zero_egress_status(tenant_id, config_dir)
    return status.locked, status.reason


class EgressContext(str, Enum):
    LLM = "llm"
    WECOM_GROUP = "wecom_group"
    WECOM_PRIVATE = "wecom_private"
    REMOTE_BRAIN = "remote_brain"


_CAMEL_1 = re.compile(r"([A-Z]+)([A-Z][a-z])")
_CAMEL_2 = re.compile(r"([a-z0-9])([A-Z])")
_ZERO_WIDTH_OR_CTRL_RE = re.compile(r"[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060\ufeff]")
_SEP_RE = re.compile(r"[.\-\s]+")
_STRIPPED = object()

# 自由文本零售门店候选抽取（Fable WO-00 P0-2 / A P1-2：含常见零售/批发业态后缀）
_STORE_SUFFIX_ALT = (
    r"超市|便利店|商贸有限公司|商贸公司|商贸行|商行|贸易有限公司|贸易公司|副食店|烟酒店"
    r"|百货店|门市部|门市|批发部|批发中心|小卖部|粮油店|生鲜店|水果店|食品店|饮料店|杂货店"
    r"|生活馆|菜场|酒行|茶行|经销部"
)
_RE_FREE_TEXT_STORE = re.compile(
    rf"[\u4e00-\u9fffA-Za-z0-9]{{2,14}}(?:{_STORE_SUFFIX_ALT})"
)
_RE_STORE_LEADING_NOISE = re.compile(
    r"^(?:本周|本月|今天|昨日|近期|此前|后续|先|已|拟|正在|准备|安排|前往|去了|去|在|到|与|给|向|对|把|将"
    r"|拜访|走访|巡店|回访|核查|联系|合作|客户|门店|的)+"
)
_GENERIC_STORE_STEMS: frozenset[str] = frozenset(
    {
        "大型", "小型", "中型", "社区", "连锁", "本地", "周边", "重点", "普通", "常规",
        "综合", "传统", "现代", "终端", "目标", "全部", "所有", "部分", "其他", "其它",
        "该", "某", "各", "各家", "多家", "一家", "两家", "新开", "老", "合作", "下游",
        "上游", "核心", "标杆", "头部", "腰部", "尾部", "线上", "线下", "品牌", "区域",
    }
)


def normalize_key(key: str) -> str:
    """将任意键名归一化为 NFKC + 去零宽 + 点/短横/空白转下划线 + snake_case 小写。"""
    s = unicodedata.normalize("NFKC", key)
    s = _ZERO_WIDTH_OR_CTRL_RE.sub("", s).strip()
    s = _CAMEL_1.sub(r"\1_\2", s)
    s = _CAMEL_2.sub(r"\1_\2", s)
    s = _SEP_RE.sub("_", s)
    return s.lower()


def _extract_free_text_store_candidates(text: str) -> list[str]:
    """从自由文本抽取疑似真实零售门店名（先去零宽/控制符防拆分绕过，过滤泛称词）。"""
    if not text:
        return []
    cleaned = _ZERO_WIDTH_OR_CTRL_RE.sub("", text)
    found: list[str] = []
    for m in _RE_FREE_TEXT_STORE.finditer(cleaned):
        cand = _RE_STORE_LEADING_NOISE.sub("", m.group(0)).strip()
        if not cand:
            continue
        # 分离主体词干与后缀
        sm = re.search(rf"({_STORE_SUFFIX_ALT})$", cand)
        if not sm:
            continue
        stem = cand[: sm.start()]
        if len(stem) < 2 or stem in _GENERIC_STORE_STEMS:
            continue
        found.append(cand)
    return found


# 平台不可削减默认禁出网集合：任何租户策略、任何工具 schema 都不得把这些字段发往 LLM。
# 只能经 merge_egress_policy_union 并入更多禁列；assert_egress_monotonic 阻断任何削减。
PLATFORM_IMMUTABLE_LLM_DENY: frozenset[str] = frozenset(
    {
        "unit_cost_cents",
        "cost_amount_cents",
        "book_value_cents",
        "bank_account",
        "id_number",
        "cost",
        "purchase_price_cents",
        "rebate_rate",
        "breakeven_rebate_rate",
        "accrued_net_cost_cents",
        "discount_pool_balance_cents",
        "bottom_price_cents",
        "gross_profit_one_cents",
        "gross_profit_two_cents",
        "gross_margin_rate",
    }
)

# 平台已知由进价派生的键（值为其上游根键）。即使 schema 把它声明成 PUBLIC_SAFE，
# 也按 RESTRICTED_COST 污染处理：库存金额 / 数量、毛利 / 销售额都能反推进价。
PLATFORM_DERIVED_COST_KEYS: dict[str, tuple[str, ...]] = {
    "cost": ("unit_cost_cents",),
    "unit_cost": ("unit_cost_cents",),
    "purchase_price": ("unit_cost_cents",),
    "purchase_price_cents": ("unit_cost_cents",),
    "inventory_cost_cents": ("unit_cost_cents",),
    "book_value_cents": ("unit_cost_cents",),
    "cost_amount_cents": ("unit_cost_cents",),
    "accrued_net_cost_cents": ("unit_cost_cents", "rebate_rate"),
    "breakeven_rebate_rate": ("unit_cost_cents", "accrued_net_cost_cents"),
    "bottom_price": ("unit_cost_cents",),
    "bottom_price_cents": ("unit_cost_cents",),
    "gross_profit_one_cents": ("unit_cost_cents",),
    "gross_profit_two_cents": ("unit_cost_cents",),
    "gross_margin_rate": ("unit_cost_cents", "gross_profit_one_cents"),
    "inventory_value_cents": ("unit_cost_cents",),
}

# 纯隐私类平台键：底线级别取最严的 PII_SECRET。
PLATFORM_PII_KEYS: frozenset[str] = frozenset({"bank_account", "id_number"})

# 门店真名字段名约定：给了 pseudonymizer 且 schema 允许（非租户禁列）时换成会话代号。
_STORE_NAME_FIELDS: frozenset[str] = frozenset({"store_real_name", "customer_name", "store_name"})

# LLM 通用联系人/隐私字段硬禁表（filter(LLM) 默认剥离；phone 保留给 V1.2 掩码脱敏，V2 白名单仍剥离）
_LLM_EXTRA_PII_FIELDS: frozenset[str] = frozenset(
    {
        "contact_person",
        "owner_wechat",
        "wechat",
        "wechat_id",
        "email",
        "id_card",
        "address",
    }
)

# 远端云端大脑出口额外硬禁集合（坐标/原始 POI/实名/单号/手机/金额分一律绝不出网）
REMOTE_BRAIN_EXTRA_DENY: frozenset[str] = frozenset(
    {
        "lat",
        "lng",
        "lon",
        "latitude",
        "longitude",
        "location",
        "gcj02",
        "wgs84",
        "poi_id",
        "poi_name",
        "amap_poi_id",
        "amap_key",
        "province",
        "city",
        "district",
        "street",
        "township",
        "adcode",
        "phone",
        "mobile",
        "telephone",
        "product_name",
        "sku_name",
        "brand_name",
        "salesman_name",
        "rep_name",
        "sales_rep_name",
        "order_no",
        "doc_no",
        "invoice_no",
        "voucher_no",
        "net_sales_cents",
        "sales_amount_cents",
        "ar_balance_cents",
    }
)

# 平台不可出网的完整归一集合（用于 LLM 与群聊兜底）
_PLATFORM_FORBIDDEN_NORM: frozenset[str] = frozenset(
    normalize_key(k)
    for k in (PLATFORM_IMMUTABLE_LLM_DENY | set(PLATFORM_DERIVED_COST_KEYS) | PLATFORM_PII_KEYS)
)
_REMOTE_BRAIN_FORBIDDEN_NORM: frozenset[str] = frozenset(
    normalize_key(k)
    for k in (
        PLATFORM_IMMUTABLE_LLM_DENY
        | set(PLATFORM_DERIVED_COST_KEYS)
        | PLATFORM_PII_KEYS
        | _STORE_NAME_FIELDS
        | _LLM_EXTRA_PII_FIELDS
        | REMOTE_BRAIN_EXTRA_DENY
    )
)

_PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_BANK = re.compile(r"(?<!\d)\d{16,19}(?!\d)")
_FW_DIGIT = r"[0-9０-９]"
# 占有量词 *+/++：分隔符与数字字符类完全不相交，单遍严格线性 O(n) 覆盖任意空格/连字符/零宽字符
_DIGIT_SEP = r"[\s\-–—·•\u200b-\u200f\ufeff\u2060]*+"
_DIGIT_RUN_RE = re.compile(
    rf"(?:\+[8８]{_DIGIT_SEP}[6６]{_DIGIT_SEP})?"
    rf"{_FW_DIGIT}(?:{_DIGIT_SEP}{_FW_DIGIT})*+"
    rf"(?:{_DIGIT_SEP}[XxＸｘ](?![0-9０-９A-Za-z]))?"
)
_ISO_DATE_CORE = r"(?:19|20)\d{2}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])"
_PURE_ISO_DATES_RE = re.compile(rf"^{_ISO_DATE_CORE}(?:[\s\-–—]++{_ISO_DATE_CORE})*+$")
_LEADING_ISO_DATES_RE = re.compile(rf"^((?:{_ISO_DATE_CORE}[\s\-–—]++)++)(.+)$", re.DOTALL)


def _classify_and_mask_digits(nfkc: str) -> str | None:
    """判定单段数字序列是否为手机号/银行卡/证件号/超长账号；命中返回脱敏串。"""
    has_trailing_x = nfkc.endswith(("X", "x"))
    digits = "".join(ch for ch in nfkc if ch.isdigit())
    n = len(digits)
    if has_trailing_x and n == 17:
        return digits[:3] + "****"
    if n >= 16:
        return digits[:3] + "****"
    if n == 11 and digits[0] == "1" and digits[1] in "3456789":
        return digits[:3] + "****"
    if n == 13 and digits.startswith("861") and digits[3] in "3456789":
        return digits[2:5] + "****"
    if n == 12 and digits.startswith("01") and digits[2] in "3456789":
        return digits[1:4] + "****"
    return None


def _mask_digit_run(m: re.Match[str]) -> str:
    raw = m.group(0)
    nfkc = unicodedata.normalize("NFKC", raw)
    # 1. 纯 ISO 日期（单个或区间/列表，无任何非日期数字）完整保留
    if _PURE_ISO_DATES_RE.fullmatch(nfkc):
        return raw
    # 2. 以 ISO 日期前缀开头且余段本身为完整敏感号码时，保留日期前缀并脱敏余段；
    #    其余含日期形状子串的号码（如 138 2000-01-01 / 6222 2026-11-29 1234）整体落入下方脱敏
    lead = _LEADING_ISO_DATES_RE.match(nfkc)
    if lead is not None:
        prefix, rest = lead.group(1), lead.group(2)
        masked_rest = _classify_and_mask_digits(rest)
        if masked_rest is not None:
            return prefix + masked_rest
    # 3. 整体判定（覆盖多空格/逐位分隔/零宽/全角/+86/17位+X/20+位长串）
    masked = _classify_and_mask_digits(nfkc)
    if masked is not None:
        return masked
    return raw
_WECHAT_RE = re.compile(
    r"(?:(?:微信(?:号)?|wechat)[：:\s]*+[A-Za-z0-9_-]{4,}|\bwxid_[A-Za-z0-9_-]{4,}\b)",
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]++@(?:[A-Za-z0-9-]++\.)++[A-Za-z]{2,}"
)
_CONTACT_NAME_RE = re.compile(
    r"(联系人|店主|负责人)[：:\s]*+(?:[\u4e00-\u9fff]{2,6}|[A-Za-z][A-Za-z .]{1,20})"
)
_MAX_RECURSION_DEPTH = 32


def _norm_set(keys: frozenset[str] | set[str] | list[str]) -> frozenset[str]:
    return frozenset(normalize_key(k) for k in keys if isinstance(k, str))


@dataclass(frozen=True)
class EgressPolicy:
    deny_fields: dict[EgressContext, frozenset[str]]
    mask_patterns: tuple[re.Pattern[str], ...] = (_PHONE, _BANK)
    group_allow_metrics: frozenset[str] = frozenset()

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> EgressPolicy:
        deny = {
            EgressContext(ctx): _validate_field_collection(fields, EgressContext(ctx))
            for ctx, fields in (raw.get("deny_fields") or {}).items()
        }
        group_deny_norm = _norm_set(deny.get(EgressContext.WECOM_GROUP, frozenset()))
        raw_allow_in = raw.get("group_allow_metrics") or ()
        if isinstance(raw_allow_in, (str, bytes)):
            raise TypeError(f"group_allow_metrics 不能为裸字符串: {raw_allow_in!r}")
        raw_allow = frozenset(raw_allow_in)
        safe_allow = frozenset(
            m
            for m in raw_allow
            if isinstance(m, str)
            and normalize_key(m) not in group_deny_norm
            and normalize_key(m) not in _PLATFORM_FORBIDDEN_NORM
        )
        return cls(
            deny_fields=deny,
            group_allow_metrics=safe_allow,
        )

    @classmethod
    def load(cls, path: Path) -> EgressPolicy:
        if not path.exists():
            # 缺策略文件 = 最严：三个出口全剥平台禁列、成本派生、门店名与手机号/账号类字段
            strict = frozenset(
                PLATFORM_IMMUTABLE_LLM_DENY
                | set(PLATFORM_DERIVED_COST_KEYS)
                | PLATFORM_PII_KEYS
                | _STORE_NAME_FIELDS
                | {"phone", "毛利一"}
            )
            return cls(deny_fields=dict.fromkeys(EgressContext, strict))
        return cls.from_dict(yaml.safe_load(path.read_text(encoding="utf-8")))


@dataclass
class EgressResult:
    payload: dict[str, Any]
    stripped_fields: list[str] = field(default_factory=list)
    masked_text_fields: list[str] = field(default_factory=list)


class EgressSecurityRegressionError(ValueError):
    """新策略相对旧策略或平台底线发生了削弱（禁列被削减、群白名单扩张或掩码被削弱）。"""


class EgressClass(str, Enum):
    """字段出网分级。顺序即严格程度，effective_class 取链路上最严密的一级。"""

    # 允许出网
    PUBLIC_SAFE = "public_safe"
    # 仅允许枚举档位字符串出网，拒绝原始数值
    ENUM_ONLY = "enum_only"
    # 禁止出网；任何由其派生的字段自动污染
    RESTRICTED_COST = "restricted_cost"
    # 禁止出网
    PII_SECRET = "pii_secret"


_CLASS_RANK: dict[EgressClass, int] = {
    EgressClass.PUBLIC_SAFE: 0,
    EgressClass.ENUM_ONLY: 1,
    EgressClass.RESTRICTED_COST: 2,
    EgressClass.PII_SECRET: 3,
}
_FORBIDDEN_CLASSES: frozenset[EgressClass] = frozenset(
    {EgressClass.RESTRICTED_COST, EgressClass.PII_SECRET}
)


def _platform_class_floor(name: str) -> EgressClass:
    """平台底线（归一化查表）：schema 声明只能比它更严，不能更松。"""
    nk = normalize_key(name)
    if nk in PLATFORM_PII_KEYS or nk in _LLM_EXTRA_PII_FIELDS:
        return EgressClass.PII_SECRET
    if nk in PLATFORM_DERIVED_COST_KEYS or nk in PLATFORM_IMMUTABLE_LLM_DENY:
        return EgressClass.RESTRICTED_COST
    return EgressClass.PUBLIC_SAFE


@dataclass(frozen=True)
class FieldSpec:
    name: str
    egress_class: EgressClass
    derived_from: tuple[str, ...] = ()
    allowed_enum_values: frozenset[str] | None = None
    pseudonymize_store: bool = False


@dataclass(frozen=True)
class ToolOutputSchema:
    """工具输出白名单：fields 按字段名平铺，嵌套 dict/list/tuple 里的键也按同一张表查。"""

    tool_name: str
    fields: dict[str, FieldSpec]

    def effective_class(self, field_name: str) -> EgressClass:
        """解析字段最终出网级别：自身、平台底线、derived_from 链上最严密者。

        - 未在 schema 声明的字段：PII_SECRET（fail-closed，视为不可出网）；
        - 脏键（归一化后与原名不同，如含大小写/空白绕过）：PII_SECRET（剥离）；
        - 上游或自身为 RESTRICTED_COST / PII_SECRET：传播为两者中更严的一级；
        - 环引用：回到已在解析路径上的节点时只取其自身级别，不再向上递归。
        """
        return self._resolve(field_name, frozenset())

    def _resolve(self, name: str, visiting: frozenset[str]) -> EgressClass:
        spec = self.fields.get(name)
        if spec is None:
            return EgressClass.PII_SECRET
        if normalize_key(name) != name:
            return EgressClass.PII_SECRET
        cls = _platform_class_floor(name)
        if _CLASS_RANK[spec.egress_class] > _CLASS_RANK[cls]:
            cls = spec.egress_class
        if name in visiting:
            return cls
        for upstream in spec.derived_from:
            up_cls = self._resolve(upstream, visiting | {name})
            if up_cls in _FORBIDDEN_CLASSES and _CLASS_RANK[up_cls] > _CLASS_RANK[cls]:
                cls = up_cls
        return cls


def _validate_field_collection(items: Any, ctx: EgressContext) -> frozenset[str]:
    if isinstance(items, (str, bytes)):
        raise TypeError(
            f"additional_deny[{ctx.value}] 必须是字段名集合/列表，不能传入裸字符串: {items!r}"
        )
    out: set[str] = set()
    for item in items:
        if not isinstance(item, str):
            raise TypeError(f"additional_deny[{ctx.value}] 仅允许 str 字段名，收到: {item!r}")
        out.add(item)
    return frozenset(out)


def merge_egress_policy_union(
    base: EgressPolicy,
    additional_deny: dict[EgressContext, set[str] | frozenset[str] | list[str]],
) -> EgressPolicy:
    """策略并集：三个出口的禁列只增不减，LLM 出口始终并入平台不可削减集合。

    群出口额外禁掉的指标与平台禁列同时从 group_allow_metrics 剔除。
    base 本身不被修改。
    """
    merged: dict[EgressContext, frozenset[str]] = {}
    for ctx in EgressContext:
        extra = additional_deny.get(ctx)
        extra_set = _validate_field_collection(extra, ctx) if extra is not None else frozenset()
        merged[ctx] = frozenset(base.deny_fields.get(ctx, frozenset())) | extra_set
    merged[EgressContext.LLM] |= PLATFORM_IMMUTABLE_LLM_DENY
    merged[EgressContext.REMOTE_BRAIN] |= PLATFORM_IMMUTABLE_LLM_DENY | REMOTE_BRAIN_EXTRA_DENY
    group_deny_norm = _norm_set(merged[EgressContext.WECOM_GROUP]) | _PLATFORM_FORBIDDEN_NORM
    safe_group_allow = frozenset(
        m for m in base.group_allow_metrics if normalize_key(m) not in group_deny_norm
    )
    return EgressPolicy(
        deny_fields=merged,
        mask_patterns=base.mask_patterns,
        group_allow_metrics=safe_group_allow,
    )


def _pattern_sigs(patterns: tuple[re.Pattern[str], ...]) -> set[tuple[str, int]]:
    return {(p.pattern, p.flags) for p in patterns}


def assert_egress_monotonic(old_policy: EgressPolicy, new_policy: EgressPolicy) -> None:
    """新策略相对旧策略只允许更严；LLM 出口还必须含平台不可削减集合。

    检查项（任一违背均抛 EgressSecurityRegressionError）：
    1. 三出口禁列单调不减（归一化比对）；
    2. LLM 出口必须包含 PLATFORM_IMMUTABLE_LLM_DENY；
    3. group_allow_metrics 不得相对旧策略扩张，且不得包含群禁列或平台禁列/成本派生键；
    4. mask_patterns 不得相对旧策略削减。
    """
    regressions: list[str] = []
    for ctx in EgressContext:
        old_deny = old_policy.deny_fields.get(ctx, frozenset())
        new_deny = new_policy.deny_fields.get(ctx, frozenset())
        new_deny_norm = _norm_set(new_deny)
        lost = sorted(k for k in old_deny if normalize_key(k) not in new_deny_norm)
        if lost:
            regressions.append(f"{ctx.value} 出口禁列被削减: {lost}")
        if ctx is EgressContext.LLM:
            missing_platform = sorted(
                k for k in PLATFORM_IMMUTABLE_LLM_DENY if normalize_key(k) not in new_deny_norm
            )
            if missing_platform:
                regressions.append(f"llm 出口缺失平台不可削减禁列: {missing_platform}")
        elif ctx is EgressContext.REMOTE_BRAIN:
            required_rb = PLATFORM_IMMUTABLE_LLM_DENY | REMOTE_BRAIN_EXTRA_DENY
            missing_rb = sorted(k for k in required_rb if normalize_key(k) not in new_deny_norm)
            if missing_rb:
                regressions.append(f"remote_brain 出口缺失不可削减禁列: {missing_rb}")

    old_allow_norm = _norm_set(old_policy.group_allow_metrics)
    new_allow = new_policy.group_allow_metrics
    expanded = sorted(m for m in new_allow if normalize_key(m) not in old_allow_norm)
    if expanded:
        regressions.append(f"group_allow_metrics 发生扩张: {expanded}")

    new_group_deny_norm = _norm_set(
        new_policy.deny_fields.get(EgressContext.WECOM_GROUP, frozenset())
    )
    forbidden_in_allow = sorted(
        m
        for m in new_allow
        if normalize_key(m) in new_group_deny_norm or normalize_key(m) in _PLATFORM_FORBIDDEN_NORM
    )
    if forbidden_in_allow:
        regressions.append(f"group_allow_metrics 包含禁出网指标: {forbidden_in_allow}")

    lost_patterns = _pattern_sigs(old_policy.mask_patterns) - _pattern_sigs(
        new_policy.mask_patterns
    )
    if lost_patterns:
        regressions.append(f"mask_patterns 被削减: {sorted(p for p, _ in lost_patterns)}")

    if regressions:
        raise EgressSecurityRegressionError("; ".join(regressions))


class StorePseudonymizer:
    """门店真名 <-> 会话级代号（STORE-001、STORE-002 ...）。

    每个会话/请求新建一个实例：编号只在本实例内确定（同名同号），跨会话不复用，
    因此代号本身不携带可跨会话关联的标识。真名只留在本地内存，不要落日志。
    注意：restore_text() 仅限最终呈现给已鉴权终端用户前调用，严禁对还原后文本再持久化或二次出网。
    """

    _PREFIX = "STORE-"

    def __init__(self) -> None:
        self._to_code: dict[str, str] = {}
        self._to_name: dict[str, str] = {}

    def pseudonymize(self, real_name: str) -> str:
        """真名 -> 代号。同名返回同一代号；空串原样返回。"""
        if not real_name:
            return ""
        code = self._to_code.get(real_name)
        if code is None:
            code = f"{self._PREFIX}{len(self._to_code) + 1:03d}"
            self._to_code[real_name] = code
            self._to_name[code] = real_name
        return code

    def scrub_text(self, text: str) -> tuple[str, bool]:
        """把自由文本中已登记的门店真名（含插空格/零宽变体）按长名优先替换为会话代号。"""
        if not self._to_code or not text:
            return text, False
        names = sorted(self._to_code, key=len, reverse=True)
        scrubbed = text
        for n in names:
            code = self._to_code[n]
            fuzzy_pat = re.compile(
                r"[\s\u200b-\u200f\u2060\ufeff]*".join(re.escape(ch) for ch in n)
            )
            scrubbed = fuzzy_pat.sub(code, scrubbed)
        return scrubbed, scrubbed != text

    def restore(self, code: str) -> str:
        """代号 -> 真名。未知代号原样返回，绝不编造。"""
        return self._to_name.get(code, code)

    def restore_text(self, text: str) -> str:
        """把 LLM 回复里的代号还原为本地真名。

        长代号优先匹配，且两侧均要求非字母数字边界，避免 XSTORE-001 或 STORE-0012 误替换。
        严禁对本方法返回值做日志落盘或再次出网。
        """
        if not self._to_name:
            return text
        codes = sorted(self._to_name, key=len, reverse=True)
        pattern = re.compile(
            r"(?<![A-Za-z0-9])(?:"
            + "|".join(re.escape(c) for c in codes)
            + r")(?![A-Za-z0-9])"
        )
        return pattern.sub(lambda m: self._to_name[m.group(0)], text)


def _pseudonymize_value(value: Any, pseudonymizer: StorePseudonymizer) -> str | list[str] | None:
    """真名或真名列表换成代号；其他类型无法安全假名化，返回 None 由调用方剥离。"""
    if isinstance(value, str):
        return pseudonymizer.pseudonymize(value)
    if isinstance(value, (list, tuple)):
        coded: list[str] = []
        for item in value:
            if not isinstance(item, str):
                return None
            coded.append(pseudonymizer.pseudonymize(item))
        return coded
    return None


def _is_allowed_enum(value: Any, allowed: frozenset[str] | None) -> bool:
    """ENUM_ONLY 放行条件：必须是字符串，且与 allowed_enum_values 中某项完全相等。"""
    return allowed is not None and isinstance(value, str) and value in allowed


class DataEgressGuard:
    """出网守门员。实例化后按出口上下文逐个 payload 过滤。"""

    def __init__(self, policy: EgressPolicy) -> None:
        self._policy = policy

    @property
    def policy(self) -> EgressPolicy:
        return self._policy

    def _mask_text(self, value: str) -> tuple[str, bool]:
        masked = value
        for pat in self._policy.mask_patterns:
            masked = pat.sub(lambda m: m.group(0)[:3] + "****", masked)
        masked = _DIGIT_RUN_RE.sub(_mask_digit_run, masked)
        masked = _WECHAT_RE.sub("微信[已脱敏]", masked)
        masked = _EMAIL_RE.sub("[邮箱已脱敏]", masked)
        masked = _CONTACT_NAME_RE.sub(r"\1[已脱敏]", masked)
        return masked, masked != value

    def _scrub_key(self, key: str, store_scrubber: StorePseudonymizer | None) -> str:
        out_k, _ = self._mask_text(key)
        if store_scrubber is not None:
            out_k, _ = store_scrubber.scrub_text(out_k)
        return out_k

    def _filter_value(
        self,
        key: str,
        value: Any,
        deny_norm: frozenset[str],
        result: EgressResult,
        depth: int = 0,
        store_scrubber: StorePseudonymizer | None = None,
    ) -> Any:
        """递归过滤：嵌套 Mapping/Sequence（含 tuple）同样剥字段、掩文本与脱敏键名。"""
        if depth > _MAX_RECURSION_DEPTH:
            result.stripped_fields.append(key)
            return _STRIPPED
        if isinstance(value, Mapping):
            out: dict[Any, Any] = {}
            for k, v in value.items():
                if not isinstance(k, str):
                    result.stripped_fields.append(str(k))
                    continue
                if self._is_denied(k, deny_norm, result):
                    continue
                out_k = self._scrub_key(k, store_scrubber)
                filtered = self._filter_value(
                    out_k, v, deny_norm, result, depth + 1, store_scrubber=store_scrubber
                )
                if filtered is not _STRIPPED:
                    out[out_k] = filtered
            return out
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            items = [
                fv
                for v in value
                if (
                    fv := self._filter_value(
                        key, v, deny_norm, result, depth + 1, store_scrubber=store_scrubber
                    )
                )
                is not _STRIPPED
            ]
            return tuple(items) if isinstance(value, tuple) else items
        if isinstance(value, str):
            masked, changed = self._mask_text(value)
            if store_scrubber is not None:
                masked, store_changed = store_scrubber.scrub_text(masked)
                changed = changed or store_changed
            if changed:
                result.masked_text_fields.append(key)
            return masked
        return value

    def _prescan_free_text_stores(
        self,
        obj: Any,
        scrubber: StorePseudonymizer,
        depth: int = 0,
    ) -> None:
        if depth > _MAX_RECURSION_DEPTH:
            return
        if isinstance(obj, Mapping):
            for k, v in obj.items():
                if isinstance(k, str):
                    if normalize_key(k) in _STORE_NAME_FIELDS:
                        _pseudonymize_value(v, scrubber)
                    for cand in _extract_free_text_store_candidates(k):
                        scrubber.pseudonymize(cand)
                self._prescan_free_text_stores(v, scrubber, depth + 1)
        elif isinstance(obj, Sequence) and not isinstance(obj, (str, bytes, bytearray)):
            for item in obj:
                self._prescan_free_text_stores(item, scrubber, depth + 1)
        elif isinstance(obj, str):
            for cand in _extract_free_text_store_candidates(obj):
                scrubber.pseudonymize(cand)

    def _is_denied(self, key: str, deny_norm: frozenset[str], result: EgressResult) -> bool:
        if _ZERO_WIDTH_OR_CTRL_RE.search(key) or normalize_key(key) in deny_norm:
            result.stripped_fields.append(key)
            return True
        return False

    def filter(
        self,
        payload: dict[str, Any],
        context: EgressContext,
        *,
        pseudonymizer: StorePseudonymizer | None = None,
    ) -> EgressResult:
        deny = self._policy.deny_fields.get(context, frozenset())
        deny_norm = _norm_set(deny)
        store_scrubber: StorePseudonymizer | None = None
        if context in (EgressContext.LLM, EgressContext.REMOTE_BRAIN):
            deny_norm = (
                deny_norm
                | _PLATFORM_FORBIDDEN_NORM
                | _norm_set(_STORE_NAME_FIELDS)
                | _norm_set(_LLM_EXTRA_PII_FIELDS)
            )
            if context is EgressContext.REMOTE_BRAIN:
                deny_norm = deny_norm | _REMOTE_BRAIN_FORBIDDEN_NORM
            store_scrubber = pseudonymizer if pseudonymizer is not None else StorePseudonymizer()
            self._prescan_free_text_stores(payload, store_scrubber)
        result = EgressResult(payload={})
        for key, value in payload.items():
            if not isinstance(key, str):
                result.stripped_fields.append(str(key))
                continue
            if self._is_denied(key, deny_norm, result):
                continue
            out_k = self._scrub_key(key, store_scrubber)
            filtered = self._filter_value(
                out_k, value, deny_norm, result, depth=1, store_scrubber=store_scrubber
            )
            if filtered is not _STRIPPED:
                result.payload[out_k] = filtered
        return result

    def group_digest(self, payload: dict[str, Any]) -> dict[str, Any]:
        """群聊出口：只放行安全白名单聚合指标，剔除群禁列与平台禁列，并掩码字符串与敏感整数值。"""
        group_deny_norm = (
            _norm_set(self._policy.deny_fields.get(EgressContext.WECOM_GROUP, frozenset()))
            | _PLATFORM_FORBIDDEN_NORM
        )
        effective_allow = {
            normalize_key(m)
            for m in self._policy.group_allow_metrics
            if normalize_key(m) not in group_deny_norm
        }
        out: dict[str, Any] = {}
        for k, v in payload.items():
            if not isinstance(k, str):
                continue
            nk = normalize_key(k)
            if nk != k or nk not in effective_allow or nk in group_deny_norm:
                continue
            if isinstance(v, str):
                masked, _ = self._mask_text(v)
                out[k] = masked
            elif isinstance(v, int) and not isinstance(v, bool):
                s_val = str(abs(v))
                if _PHONE.fullmatch(s_val) or _BANK.fullmatch(s_val):
                    continue
                out[k] = v
            elif isinstance(v, (float, bool)) or v is None:
                out[k] = v
            # 非标量（嵌套 dict/list）禁止在群聊摘要直出
        return out

    def _llm_allowlist_deny_norm(self) -> frozenset[str]:
        return (
            _norm_set(self._policy.deny_fields.get(EgressContext.LLM, frozenset()))
            | _PLATFORM_FORBIDDEN_NORM
            | _norm_set(_LLM_EXTRA_PII_FIELDS)
        )

    def _prescan_store_names(
        self,
        obj: Any,
        schema: ToolOutputSchema,
        pseudonymizer: StorePseudonymizer,
        depth: int = 0,
    ) -> None:
        """全 payload 预扫登记门店真名（结构化门店键 + 自由文本零售门店候选抽取）。"""
        if depth > _MAX_RECURSION_DEPTH:
            return
        if isinstance(obj, Mapping):
            for key, value in obj.items():
                if isinstance(key, str):
                    nk = normalize_key(key)
                    spec = schema.fields.get(key)
                    is_store_key = nk in _STORE_NAME_FIELDS or (
                        spec is not None and spec.pseudonymize_store
                    )
                    if is_store_key:
                        _pseudonymize_value(value, pseudonymizer)
                self._prescan_store_names(value, schema, pseudonymizer, depth + 1)
        elif isinstance(obj, Sequence) and not isinstance(obj, (str, bytes, bytearray)):
            for item in obj:
                self._prescan_store_names(item, schema, pseudonymizer, depth + 1)
        elif isinstance(obj, str):
            for cand in _extract_free_text_store_candidates(obj):
                pseudonymizer.pseudonymize(cand)

    @staticmethod
    def _can_pseudonymize(key: str, spec: FieldSpec, schema: ToolOutputSchema) -> bool:
        cls = schema.effective_class(key)
        if cls in (EgressClass.RESTRICTED_COST, EgressClass.ENUM_ONLY):
            return False
        if normalize_key(key) in _norm_set(PLATFORM_PII_KEYS):
            return False
        if spec.pseudonymize_store:
            return True
        return key in _STORE_NAME_FIELDS and cls is EgressClass.PUBLIC_SAFE

    def filter_llm_allowlist(
        self,
        payload: dict[str, Any],
        schema: ToolOutputSchema,
        *,
        pseudonymizer: StorePseudonymizer | None = None,
    ) -> EgressResult:
        """LLM 出口白名单过滤：fail-closed 剥离未声明字段、成本污染链与无伪名化器时的门店真名。"""
        deny_norm = self._llm_allowlist_deny_norm()
        free_text_scrubber = pseudonymizer if pseudonymizer is not None else StorePseudonymizer()
        self._prescan_store_names(payload, schema, free_text_scrubber)
        result = EgressResult(payload={})
        result.payload = self._allowlist_dict(
            payload,
            schema,
            deny_norm,
            result,
            pseudonymizer,
            free_text_scrubber,
            "",
            depth=0,
        )
        return result

    def _allowlist_dict(
        self,
        obj: Mapping[Any, Any],
        schema: ToolOutputSchema,
        deny_norm: frozenset[str],
        result: EgressResult,
        pseudonymizer: StorePseudonymizer | None,
        free_text_scrubber: StorePseudonymizer,
        path: str,
        depth: int,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, value in obj.items():
            key_text = key if isinstance(key, str) else str(key)
            key_path = f"{path}.{key_text}" if path else key_text
            if not isinstance(key, str) or depth > _MAX_RECURSION_DEPTH:
                result.stripped_fields.append(key_path)
                continue
            nk = normalize_key(key)
            if _ZERO_WIDTH_OR_CTRL_RE.search(key) or nk != key or nk in deny_norm:
                result.stripped_fields.append(key_path)
                continue
            spec = schema.fields.get(key)
            if spec is None:
                result.stripped_fields.append(key_path)
                continue
            cls = schema.effective_class(key)
            # Fable P0-1：门店名字段无 pseudonymizer 时 fail-closed 剥离
            if nk in _STORE_NAME_FIELDS or spec.pseudonymize_store:
                if pseudonymizer is None or not self._can_pseudonymize(key, spec, schema):
                    result.stripped_fields.append(key_path)
                    continue
                coded = _pseudonymize_value(value, pseudonymizer)
                if coded is None:
                    result.stripped_fields.append(key_path)
                else:
                    out[key] = coded
                    result.masked_text_fields.append(key_path)
                continue
            if cls in _FORBIDDEN_CLASSES:
                result.stripped_fields.append(key_path)
                continue
            if cls is EgressClass.ENUM_ONLY:
                if _is_allowed_enum(value, spec.allowed_enum_values):
                    out[key] = value
                else:
                    result.stripped_fields.append(key_path)
                continue
            if (
                isinstance(value, (Mapping, Sequence))
                and not isinstance(value, (str, bytes, bytearray))
                and depth + 1 > _MAX_RECURSION_DEPTH
            ):
                result.stripped_fields.append(key_path)
                continue
            filtered = self._allowlist_value(
                value,
                schema,
                deny_norm,
                result,
                pseudonymizer,
                free_text_scrubber,
                key_path,
                depth + 1,
            )
            if filtered is not _STRIPPED:
                out[key] = filtered
        return out

    def _allowlist_value(
        self,
        value: Any,
        schema: ToolOutputSchema,
        deny_norm: frozenset[str],
        result: EgressResult,
        pseudonymizer: StorePseudonymizer | None,
        free_text_scrubber: StorePseudonymizer,
        path: str,
        depth: int,
    ) -> Any:
        if depth > _MAX_RECURSION_DEPTH:
            result.stripped_fields.append(path)
            return _STRIPPED
        if isinstance(value, Mapping):
            return self._allowlist_dict(
                value,
                schema,
                deny_norm,
                result,
                pseudonymizer,
                free_text_scrubber,
                path,
                depth,
            )
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            return [
                fv
                for i, v in enumerate(value)
                if (
                    fv := self._allowlist_value(
                        v,
                        schema,
                        deny_norm,
                        result,
                        pseudonymizer,
                        free_text_scrubber,
                        f"{path}[{i}]",
                        depth + 1,
                    )
                )
                is not _STRIPPED
            ]
        if isinstance(value, str):
            masked, changed = self._mask_text(value)
            masked, scrubbed = free_text_scrubber.scrub_text(masked)
            changed = changed or scrubbed
            if changed:
                result.masked_text_fields.append(path)
            return masked
        return value
