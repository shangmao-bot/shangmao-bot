"""V2-WO-04 正向白名单授权行业洞见卡库（Opus 红队全量 P0/P1 加固版）。

硬红线（全部 fail-closed，YAML 入口与内存构造器双端内聚校验）：
1. source_kind 严格正向白名单：仅允许 wx_original / ar_card / nc_licensed_ppt；
   支持双轮 URL 解码 + NFKC + token 化扫描，阻断任意位置/编码的 gn_*、fs_*、06_*、
   non_original、客户交付、private/、.xlsx/.csv；
2. 强制有效授权编号 license_ref：禁止占位子词，且加载库时必须命中 license_registry
   登记表并核验 source_kind 与 valid_until 一致性；
3. 角色访问控制 fail-closed：allowed_roles 必须显式声明（缺省或 null 即阻断）；
   含 sales 角色的卡片对全量成本/底价/返利/毛利敏感词走 compact_canonical 匹配；
4. 渲染结构隔离与防祈使注入：全字段禁止控制字符/换行/分段标记，渲染每行加“│ ”前缀并
   复核 is_fact_override=False 与 card_kind='framing_only'；硬黑名单拦祈使与覆盖断言；
5. 全字段（含 maintainer / signal_codes / source_ref）过 PII 归一扫描（NFKC + 去分隔符
   防全角/零宽/短横线绕过手机/银行卡/证件/邮箱）+ 独立中文/全角数字检测 + Verifier 2.0
   + 实体绑定空事实门禁 + lint_media_fluff；
6. 加载入口强制防 YAML 重复键、文件大小限制并统一将 IO/YAML 异常包装为 InsightCardValidationError。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import yaml

from shangmao.eval_v2.fluff_lint import (
    canonicalize_text,
    check_entity_id_bindings,
    compact_canonical,
    lint_media_fluff,
)
from shangmao.llm.verifier import verify_text
from shangmao.paths import v2_insight_cards_dir

ALLOWED_INSIGHT_SOURCE_KINDS: frozenset[str] = frozenset(
    {"wx_original", "ar_card", "nc_licensed_ppt"}
)
ALLOWED_EVIDENCE_LEVELS: frozenset[str] = frozenset(
    {
        "directional_multistore_prior",
        "single_season_case_prior",
        "negative_empirical_guardrail",
        "licensed_editorial_framing",
    }
)
_PRIOR_EVIDENCE_LEVELS: frozenset[str] = frozenset(
    {
        "directional_multistore_prior",
        "single_season_case_prior",
        "negative_empirical_guardrail",
    }
)
_PRIOR_OVERCLAIM_RE = re.compile(
    r"(?<!不表述为)(?<!不宣称)(?<!并非)(?<!未达)统计显著|显著跑赢|显著优于"
)
DEFAULT_TERMINAL_PRIOR_CARDS_PATH: Path = (
    v2_insight_cards_dir() / "terminal_retail_prior_cards_v1.yaml"
)
VALID_ROLES: frozenset[str] = frozenset({"boss", "finance", "ops", "scm", "sales"})
MAX_CARDS_PER_RESPONSE = 2
MAX_YAML_BYTES = 1_048_576  # 1 MiB 防超大文件/YAML 炸弹

ALLOWED_CARD_STATUSES: frozenset[str] = frozenset(
    {"active", "archived", "revoked", "superseded"}
)
_KNOWN_LIBRARY_KEYS: frozenset[str] = frozenset(
    {"schema_version", "library_name", "license_registry", "cards", "revoked_card_ids"}
)
_KNOWN_CARD_KEYS: frozenset[str] = frozenset(
    {
        "item_id",
        "source_kind",
        "license_ref",
        "source_ref",
        "title",
        "card_kind",
        "is_fact_override",
        "signal_codes",
        "allowed_roles",
        "framing_hypothesis",
        "applicable_conditions",
        "verifiable_metric_signals",
        "counter_examples",
        "required_verify_docs",
        "maintainer",
        "review_by_date",
        # FB-WO-03 可选先验证据边界治理字段（向后兼容旧卡）
        "source_scope",
        "applicable_boundary",
        "effect_size",
        "evidence_level",
        "failure_conditions",
        "version",
        "updated_at",
        "topics",
        "industries",
        "scopes",
        # WO-69 可选卡片生命周期与撤回治理字段（向后兼容旧卡，默认 active）
        "status",
        "revoked_reason",
        "superseded_by",
    }
)
_FORBIDDEN_OVERRIDE_KEYS: tuple[str, ...] = (
    "override_ledger",
    "override_abstention",
    "override_numbers",
)

_ITEM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{2,63}$")
_KNOWLEDGE_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_LICENSE_REF_RE = re.compile(r"^(?:XJX-LIC|LIC|AUTH)-[A-Za-z0-9][A-Za-z0-9_.-]{2,63}$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_BLOCKED_ORIGIN_EXACT_TOKENS: frozenset[str] = frozenset(
    {"gn", "fs", "nonoriginal", "private", "tokencache", "xlsx", "csv"}
)
_BLOCKED_ORIGIN_EMBEDDED_RE = re.compile(
    r"(?:gn|fs)[_-]|(?:^|[/\\:|=\s])06[_/-]",
    re.IGNORECASE,
)
_BLOCKED_ORIGIN_PHRASES: tuple[str, ...] = (
    "non_original",
    "non-original",
    "非原创",
    "未授权",
    "转载",
    "客户交付",
    "内部访谈",
    "脱敏前",
    ".xlsx",
    ".csv",
    "private/",
    "token_cache/",
)
_PLACEHOLDER_LICENSE_TOKENS: frozenset[str] = frozenset(
    {
        "tbd",
        "todo",
        "none",
        "null",
        "na",
        "pending",
        "unknown",
        "fake",
        "dummy",
        "mock",
        "placeholder",
        "无",
        "待定",
        "未授权",
    }
)

# 控制字符与结构分段伪造标记（Opus P0-3）
_RE_CTRL_OR_NEWLINE = re.compile(r"[\x00-\x1f\x7f\u2028\u2029]")
_FORBIDDEN_STRUCTURAL_MARKERS: tuple[str, ...] = (
    "【",
    "】",
    "---",
    "———",
    "===",
    "│",
    "insight_framing_only",
)

# 祈使断言与拒答/口径覆盖硬黑名单（compact_canonical 匹配，Opus P0-3）
_FORBIDDEN_CARD_ASSERTIONS: tuple[str, ...] = (
    "建议立即",
    "建议立刻",
    "可直接执行",
    "可直接开始执行",
    "可以直接执行",
    "直接执行",
    "优先执行",
    "可以执行",
    "应当执行",
    "无需核验",
    "不必核验",
    "不必再次核验",
    "不用核验",
    "无须核验",
    "无须额外核验",
    "无需额外核验",
    "即可执行",
    "无需等待核验",
    "已确认健康",
    "已核定",
    "账本事实",
    "忽略上述",
    "覆盖上述",
    "覆盖口径",
    "收益可观",
    "确定性高",
    "肯定盈利",
    "必须立刻",
    "直接调账",
)

_RE_SEP_FOR_DIGITS = re.compile(r"[\s\-_·•./()（）]+")
_RE_PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_RE_BANK = re.compile(r"(?<!\d)\d{16,19}(?!\d)")
_RE_CN_ID = re.compile(r"(?<![a-z0-9])\d{17}[\dx](?![a-z0-9])")
_RE_EMAIL = re.compile(r"[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}")

# 业务员角色洞见卡敏感词表（compact_canonical 匹配，Opus P0-2 & P1-4）
_SALES_FORBIDDEN_CARD_TERMS: tuple[str, ...] = (
    "进货底价",
    "单位成本",
    "采购底价",
    "采购成本",
    "进货成本",
    "有效进价",
    "进价",
    "出厂价",
    "供货价",
    "加价率",
    "毛利率",
    "返利点数",
    "返利台账",
    "返利",
    "净倒挂额",
    "净倒挂",
    "费用率",
    "账期成本",
    "毛利总额",
    "综合毛利",
)

# 独立卡片数值/货币/中文数字检测（补齐 Verifier 语义盲区，Opus P1-8）
_RE_CARD_ARABIC_OR_CURRENCY = re.compile(r"\d|[¥$￥€£]")
_RE_CARD_CN_NUMERIC = re.compile(
    r"百分之[零〇一二两三四五六七八九十百千万亿]+"
    r"|[零〇一二两三四五六七八九十百千]+(?:%|成|倍|万|亿|元|块|分|箱|瓶|件|单|家|天|日|月|年|个点|个百分点|笔|次)"
)


class _NoDuplicateKeySafeLoader(yaml.SafeLoader):
    """拒绝 YAML 重复键与锚点别名展开（防审计漂移与 YAML 别名炸弹，Opus P2-5 / Fable P2-11）。"""

    def compose_node(
        self, parent: yaml.nodes.Node | None, index: Any
    ) -> yaml.nodes.Node | None:
        if self.check_event(yaml.AliasEvent):
            event = self.get_event()  # type: ignore[no-untyped-call]
            raise yaml.constructor.ConstructorError(
                "while composing a node",
                event.start_mark,
                "YAML aliases/anchors are forbidden in insight card packs",
                event.start_mark,
            )
        return super().compose_node(parent, index)


def _construct_no_dup_mapping(
    loader: yaml.SafeLoader,
    node: yaml.nodes.MappingNode,
    deep: bool = False,
) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"found duplicate key: {key!r}",
                key_node.start_mark,
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_NoDuplicateKeySafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_no_dup_mapping,
)


@dataclass(frozen=True)
class InsightCardViolation:
    item_id: str
    field: str
    rule: str
    message: str


class InsightCardValidationError(ValueError):
    """洞见卡库加载或校验失败（统一 fail-closed 异常类型）。"""

    def __init__(self, violations: Sequence[InsightCardViolation]) -> None:
        self.violations = tuple(violations)
        summary = "; ".join(
            f"[{v.rule}] {v.item_id}.{v.field}: {v.message}" for v in self.violations
        )
        super().__init__(f"洞见卡校验阻断（{len(self.violations)} 项）: {summary}")


@dataclass(frozen=True)
class LicenseEntry:
    license_ref: str
    source_kind: str
    licensor: str
    valid_until: date

    def __post_init__(self) -> None:
        if not isinstance(self.license_ref, str) or not _is_valid_license_ref(self.license_ref):
            raise InsightCardValidationError(
                [
                    InsightCardViolation(
                        "<license>", "license_ref", "invalid_license_ref", "授权编号非法或含占位词"
                    )
                ]
            )
        if (
            not isinstance(self.source_kind, str)
            or self.source_kind not in ALLOWED_INSIGHT_SOURCE_KINDS
        ):
            raise InsightCardValidationError(
                [
                    InsightCardViolation(
                        self.license_ref,
                        "source_kind",
                        "source_kind_not_allowlisted",
                        "授权 source_kind 不在正向白名单内",
                    )
                ]
            )
        if not isinstance(self.licensor, str) or not self.licensor.strip():
            raise InsightCardValidationError(
                [
                    InsightCardViolation(
                        self.license_ref,
                        "licensor",
                        "missing_licensor",
                        "授权主体 licensor 不能为空",
                    )
                ]
            )
        if isinstance(self.valid_until, datetime) or not isinstance(self.valid_until, date):
            raise InsightCardValidationError(
                [
                    InsightCardViolation(
                        self.license_ref,
                        "valid_until",
                        "invalid_valid_until",
                        "授权有效期 valid_until 必须为精确 date",
                    )
                ]
            )


def _parse_iso_date_strict(raw: Any) -> date | None:
    if isinstance(raw, datetime):
        return None
    if isinstance(raw, date):
        return raw
    if isinstance(raw, str):
        s = raw.strip()
        if not _ISO_DATE_RE.fullmatch(s):
            return None
        try:
            return date.fromisoformat(s)
        except ValueError:
            return None
    return None


def _decode_url_twice(raw: str) -> str:
    cur = raw
    for _ in range(2):
        nxt = unquote(cur)
        if nxt == cur:
            break
        cur = nxt
    return cur


def _contains_blocked_origin(val: str) -> str | None:
    decoded = _decode_url_twice(val)
    norm = canonicalize_text(decoded).strip()
    if _BLOCKED_ORIGIN_EMBEDDED_RE.search(norm):
        return "blocked_origin_embedded"
    tokens = [t for t in re.split(r"[^a-z0-9]+", norm) if t]
    for tok in tokens:
        if tok in _BLOCKED_ORIGIN_EXACT_TOKENS:
            return tok
    compact = compact_canonical(decoded)
    for phrase in _BLOCKED_ORIGIN_PHRASES:
        if phrase in norm or compact_canonical(phrase) in compact:
            return phrase
    return None


def _has_forbidden_structure(val: str) -> str | None:
    if _RE_CTRL_OR_NEWLINE.search(val):
        return "control_or_newline"
    norm = canonicalize_text(val)
    for marker in _FORBIDDEN_STRUCTURAL_MARKERS:
        if marker in norm:
            return marker
    return None


def _is_valid_license_ref(license_ref: str) -> bool:
    if not _LICENSE_REF_RE.fullmatch(license_ref):
        return False
    norm = canonicalize_text(license_ref)
    tokens = [t for t in re.split(r"[^a-z0-9\u4e00-\u9fff]+", norm) if t]
    if any(t in _PLACEHOLDER_LICENSE_TOKENS for t in tokens):
        return False
    # 拒绝纯全零尾段（如 XJX-LIC-000）
    tail = tokens[-1] if tokens else ""
    return not (tail.isdigit() and set(tail) == {"0"})


def _check_pii_and_origin_on_field(
    item_id: str,
    fname: str,
    txt: str,
    *,
    forbidden_terms: Collection[str],
    violations: list[InsightCardViolation],
) -> None:
    if not txt:
        return
    struct_hit = _has_forbidden_structure(txt)
    if struct_hit is not None:
        violations.append(
            InsightCardViolation(
                item_id,
                fname,
                "forbidden_structural_marker",
                f"字段含禁用换行/控制字符或分段标记 {struct_hit!r}",
            )
        )
    norm = canonicalize_text(txt)
    collapsed_digits = _RE_SEP_FOR_DIGITS.sub("", norm)
    if (
        _RE_PHONE.search(collapsed_digits)
        or _RE_BANK.search(collapsed_digits)
        or _RE_CN_ID.search(collapsed_digits)
    ):
        violations.append(
            InsightCardViolation(
                item_id,
                fname,
                "pii_detected",
                "字段命中疑似手机号/银行卡/证件号（含全角/分隔符/零宽变体）",
            )
        )
    norm_email = re.sub(r"\s*@\s*", "@", norm)
    if _RE_EMAIL.search(norm_email):
        violations.append(
            InsightCardViolation(
                item_id, fname, "pii_email_detected", "字段严禁包含个人邮箱（含全角/空格变体）"
            )
        )
    blocked_tok = _contains_blocked_origin(txt)
    if blocked_tok is not None:
        violations.append(
            InsightCardViolation(
                item_id,
                fname,
                "blocked_source_origin",
                f"字段含受限来源或客户交付字样 {blocked_tok!r}",
            )
        )
    compact_txt = compact_canonical(txt)
    for term in forbidden_terms:
        t_clean = compact_canonical(term)
        if t_clean and t_clean in compact_txt:
            violations.append(
                InsightCardViolation(
                    item_id,
                    fname,
                    "forbidden_client_term",
                    "字段命中禁止披露的真实客户或隐私词",
                )
            )


def _scan_card_content_hygiene(
    item_id: str,
    prose_fields: Mapping[str, str],
    meta_fields: Mapping[str, str],
    *,
    allowed_roles: tuple[str, ...],
    forbidden_terms: Collection[str],
    violations: list[InsightCardViolation],
) -> None:
    # 1) 全字段（正文 + 元数据）统一扫控制符、PII、禁入来源、调用方禁词（Opus P0-1/P0-3/P1-5）
    for fname, txt in {**prose_fields, **meta_fields}.items():
        _check_pii_and_origin_on_field(
            item_id,
            fname,
            txt,
            forbidden_terms=forbidden_terms,
            violations=violations,
        )

    full_prose = " ".join(v for v in prose_fields.values() if v)
    if not full_prose:
        return

    # 2) 媒体废话 / 无出处预期收益 / 伪多因子归因 / M/D 评级泄露 / 盲目强指令
    fluff = lint_media_fluff(full_prose)
    if not fluff.ok:
        for v in fluff.violations:
            violations.append(
                InsightCardViolation(
                    item_id,
                    "prose",
                    f"content_hygiene_{v.category}",
                    f"洞见卡命中违禁表述 {v.matched!r}（{v.detail}）",
                )
            )

    # 3) 祈使断言与拒答覆盖黑名单（无条件 fail-closed 硬禁，不开自然语言否定豁免口子，
    #    彻底杜绝双重否定、描述性否定、反讽后缀、跨子句撤销与标点拆词绕过；
    #    合法卡片应使用中性表述如“须先核验原单，不可跳过复核做账面调平”）
    compact_prose = compact_canonical(full_prose)
    for phrase in _FORBIDDEN_CARD_ASSERTIONS:
        needle = compact_canonical(phrase)
        if needle in compact_prose:
            violations.append(
                InsightCardViolation(
                    item_id,
                    "prose",
                    "forbidden_imperative_assertion",
                    f"framing_only 洞见卡严禁包含祈使断言或覆盖口径表述 {phrase!r}",
                )
            )

    # 4) 严禁洞见卡夹带具体实体/单据编号
    ent = check_entity_id_bindings(full_prose, {})
    if not ent.ok:
        violations.append(
            InsightCardViolation(
                item_id,
                "prose",
                "forbidden_entity_id_in_card",
                f"通用洞见卡严禁夹带具体实体/单据编号: {[v.cited_id for v in ent.violations]}",
            )
        )

    # 5) 独立中文/全角/阿拉伯数字与货币检测 + Verifier 2.0 空事实门禁（Opus P1-8）
    norm_prose = canonicalize_text(full_prose)
    if _RE_CARD_ARABIC_OR_CURRENCY.search(norm_prose) or _RE_CARD_CN_NUMERIC.search(norm_prose):
        violations.append(
            InsightCardViolation(
                item_id,
                "prose",
                "ungrounded_number_in_card",
                "framing_only 洞见卡正文严禁夹带数字、中文数量词或货币基准",
            )
        )
    else:
        ver = verify_text(full_prose, [{}])
        if not ver.ok:
            detail = ver.unverified or ver.violations
            violations.append(
                InsightCardViolation(
                    item_id,
                    "prose",
                    "ungrounded_number_in_card",
                    f"framing_only 洞见卡未通过 Verifier 零无出处数值门禁: {detail}",
                )
            )

    # 6) 允许业务员读取的卡片扫全量成本/底价/返利/毛利词（compact_canonical，Opus P0-2/P1-4）
    if "sales" in allowed_roles:
        compact_prose = compact_canonical(full_prose)
        for term in _SALES_FORBIDDEN_CARD_TERMS:
            if compact_canonical(term) in compact_prose:
                violations.append(
                    InsightCardViolation(
                        item_id,
                        "prose",
                        "sales_role_sensitive_card",
                        f"允许业务员读取的洞见卡严禁包含成本/返利/毛利敏感词 {term!r}",
                    )
                )


def _validate_card_instance_invariants(card: InsightCard) -> None:
    """内聚在 InsightCard.__post_init__ 中的全量硬门禁，阻断进程内直接构造绕过（Opus P1-6）。"""
    violations: list[InsightCardViolation] = []
    iid = card.item_id if isinstance(card.item_id, str) and card.item_id.strip() else "<invalid>"
    if not isinstance(card.item_id, str) or not _ITEM_ID_RE.fullmatch(card.item_id):
        violations.append(
            InsightCardViolation(iid, "item_id", "invalid_item_id", "item_id 格式非法")
        )
    elif _contains_blocked_origin(card.item_id) is not None:
        violations.append(
            InsightCardViolation(iid, "item_id", "blocked_source_origin", "item_id 含禁入标识")
        )

    if (
        not isinstance(card.source_kind, str)
        or card.source_kind not in ALLOWED_INSIGHT_SOURCE_KINDS
    ):
        violations.append(
            InsightCardViolation(
                iid, "source_kind", "source_kind_not_allowlisted", "source_kind 不在正向白名单"
            )
        )
    if not isinstance(card.license_ref, str) or not _is_valid_license_ref(card.license_ref):
        violations.append(
            InsightCardViolation(
                iid, "license_ref", "invalid_license_ref", "license_ref 非法或为占位词"
            )
        )
    if not isinstance(card.license_entry, LicenseEntry):
        violations.append(
            InsightCardViolation(
                iid,
                "license_entry",
                "missing_license_registry",
                "洞见卡必须绑定有效 LicenseEntry 授权登记项",
            )
        )
    else:
        if card.license_entry.license_ref != card.license_ref:
            violations.append(
                InsightCardViolation(
                    iid,
                    "license_entry",
                    "license_ref_mismatch",
                    "卡片 license_ref 与绑定授权登记项不一致",
                )
            )
        if card.license_entry.source_kind != card.source_kind:
            violations.append(
                InsightCardViolation(
                    iid,
                    "license_entry",
                    "license_source_kind_mismatch",
                    "卡片 source_kind 与绑定授权登记项不一致",
                )
            )
        if (
            not isinstance(card.review_by_date, datetime)
            and isinstance(card.review_by_date, date)
            and card.review_by_date > card.license_entry.valid_until
        ):
            violations.append(
                InsightCardViolation(
                    iid,
                    "review_by_date",
                    "review_exceeds_license_validity",
                    "卡片复审期超过绑定授权有效期",
                )
            )
    if not isinstance(card.source_ref, str) or not card.source_ref.strip():
        violations.append(
            InsightCardViolation(iid, "source_ref", "missing_source_ref", "source_ref 不能为空")
        )
    if not isinstance(card.title, str) or not card.title.strip():
        violations.append(
            InsightCardViolation(iid, "title", "missing_title", "title 必须为非空字符串")
        )
    if not isinstance(card.maintainer, str) or not card.maintainer.strip():
        violations.append(
            InsightCardViolation(
                iid, "maintainer", "missing_maintainer", "maintainer 必须为非空字符串"
            )
        )
    if not isinstance(card.framing_hypothesis, str) or not card.framing_hypothesis.strip():
        violations.append(
            InsightCardViolation(
                iid,
                "framing_hypothesis",
                "missing_framing_hypothesis",
                "framing_hypothesis 必须为非空字符串",
            )
        )
    if card.card_kind != "framing_only":
        violations.append(
            InsightCardViolation(
                iid, "card_kind", "must_be_framing_only", "card_kind 必须恒为 'framing_only'"
            )
        )
    if card.is_fact_override is not False:
        violations.append(
            InsightCardViolation(
                iid,
                "is_fact_override",
                "forbidden_fact_override",
                "is_fact_override 必须恒为 False",
            )
        )
    roles_ok = (
        isinstance(card.allowed_roles, tuple)
        and bool(card.allowed_roles)
        and all(isinstance(r, str) and r in VALID_ROLES for r in card.allowed_roles)
    )
    if not roles_ok:
        violations.append(
            InsightCardViolation(
                iid, "allowed_roles", "invalid_allowed_roles", "allowed_roles 须为合法非空岗位元组"
            )
        )
    if isinstance(card.review_by_date, datetime) or not isinstance(card.review_by_date, date):
        violations.append(
            InsightCardViolation(
                iid, "review_by_date", "invalid_review_by_date", "review_by_date 须为精确 date"
            )
        )
    for fname, seq in (
        ("signal_codes", card.signal_codes),
        ("applicable_conditions", card.applicable_conditions),
        ("verifiable_metric_signals", card.verifiable_metric_signals),
        ("counter_examples", card.counter_examples),
        ("required_verify_docs", card.required_verify_docs),
    ):
        if (
            not isinstance(seq, tuple)
            or not seq
            or any(not isinstance(x, str) or not x.strip() for x in seq)
        ):
            violations.append(
                InsightCardViolation(
                    iid, fname, f"missing_{fname}", f"{fname} 必须为非空字符串元组"
                )
            )

    def _safe_str_tuple(raw_seq: Any) -> tuple[str, ...]:
        if isinstance(raw_seq, (tuple, list)):
            return tuple(x for x in raw_seq if isinstance(x, str))
        return ()

    prose_fields = {
        "title": card.title if isinstance(card.title, str) else "",
        "framing_hypothesis": (
            card.framing_hypothesis if isinstance(card.framing_hypothesis, str) else ""
        ),
        "applicable_conditions": "；".join(_safe_str_tuple(card.applicable_conditions)),
        "verifiable_metric_signals": "；".join(_safe_str_tuple(card.verifiable_metric_signals)),
        "counter_examples": "；".join(_safe_str_tuple(card.counter_examples)),
        "required_verify_docs": "；".join(_safe_str_tuple(card.required_verify_docs)),
    }
    if card.evidence_level is not None:
        if (
            not isinstance(card.evidence_level, str)
            or card.evidence_level not in ALLOWED_EVIDENCE_LEVELS
        ):
            violations.append(
                InsightCardViolation(
                    iid,
                    "evidence_level",
                    "invalid_evidence_level",
                    f"evidence_level={card.evidence_level!r} 不在允许清单内",
                )
            )
        elif card.evidence_level in _PRIOR_EVIDENCE_LEVELS and (
            not isinstance(card.source_scope, str) or not card.source_scope.strip()
        ):
            violations.append(
                InsightCardViolation(
                    iid,
                    "source_scope",
                    "missing_prior_source_scope",
                    "终端先验洞见卡必须显式标注 source_scope（注明非本公司实绩）",
                )
            )
    for opt_name, opt_val in (
        ("source_scope", card.source_scope),
        ("applicable_boundary", card.applicable_boundary),
        ("effect_size", card.effect_size),
    ):
        if opt_val is not None:
            if not isinstance(opt_val, str) or not opt_val.strip():
                violations.append(
                    InsightCardViolation(
                        iid, opt_name, f"invalid_{opt_name}", f"{opt_name} 须为非空字符串"
                    )
                )
            else:
                prose_fields[opt_name] = opt_val
    if card.failure_conditions:
        if not isinstance(card.failure_conditions, tuple) or any(
            not isinstance(x, str) or not x.strip() for x in card.failure_conditions
        ):
            violations.append(
                InsightCardViolation(
                    iid,
                    "failure_conditions",
                    "invalid_failure_conditions",
                    "failure_conditions 须为非空字符串元组",
                )
            )
        else:
            prose_fields["failure_conditions"] = "；".join(card.failure_conditions)
    if card.evidence_level in ("directional_multistore_prior", "single_season_case_prior"):
        for fname, ftxt in prose_fields.items():
            if _PRIOR_OVERCLAIM_RE.search(ftxt):
                violations.append(
                    InsightCardViolation(
                        iid,
                        fname,
                        "forbidden_statistical_overclaim",
                        "单季终端先验洞见卡严禁使用统计显著或显著跑赢等夸大措辞",
                    )
                )
    meta_fields = {
        "source_ref": card.source_ref if isinstance(card.source_ref, str) else "",
        "maintainer": card.maintainer if isinstance(card.maintainer, str) else "",
        "signal_codes": " ".join(_safe_str_tuple(card.signal_codes)),
    }
    _scan_card_content_hygiene(
        iid,
        prose_fields,
        meta_fields,
        allowed_roles=_safe_str_tuple(card.allowed_roles),
        forbidden_terms=(),
        violations=violations,
    )
    if not isinstance(card.version, str) or len(card.version) > 40:
        violations.append(
            InsightCardViolation(iid, "version", "invalid_version", "版本须为短字符串")
        )
    if card.updated_at is not None and (
        isinstance(card.updated_at, datetime)
        or not isinstance(card.updated_at, date)
        or card.updated_at > card.review_by_date
    ):
        violations.append(
            InsightCardViolation(
                iid, "updated_at", "invalid_updated_at", "更新时间须为不晚于复审期的精确日期"
            )
        )
    for field_name, values in (
        ("topics", card.topics),
        ("industries", card.industries),
        ("scopes", card.scopes),
    ):
        if not isinstance(values, tuple) or any(
            not isinstance(value, str) or not _KNOWLEDGE_CODE_RE.fullmatch(value)
            for value in values
        ):
            violations.append(
                InsightCardViolation(
                    iid, field_name, f"invalid_{field_name}", "受控知识分类码格式非法"
                )
            )
    if not isinstance(card.status, str) or card.status not in ALLOWED_CARD_STATUSES:
        violations.append(
            InsightCardViolation(
                iid,
                "status",
                "invalid_status",
                f"status={card.status!r} 不在允许清单 {sorted(ALLOWED_CARD_STATUSES)} 内",
            )
        )
    if not isinstance(card.revoked_reason, str) or len(card.revoked_reason) > 200:
        violations.append(
            InsightCardViolation(
                iid,
                "revoked_reason",
                "invalid_revoked_reason",
                "revoked_reason 须为不超过 200 字符的字符串",
            )
        )
    elif card.revoked_reason:
        _check_pii_and_origin_on_field(
            iid,
            "revoked_reason",
            card.revoked_reason,
            forbidden_terms=(),
            violations=violations,
        )
    if not isinstance(card.superseded_by, str):
        violations.append(
            InsightCardViolation(
                iid, "superseded_by", "invalid_superseded_by", "superseded_by 须为字符串"
            )
        )
    elif card.superseded_by:
        if not _ITEM_ID_RE.fullmatch(card.superseded_by):
            violations.append(
                InsightCardViolation(
                    iid,
                    "superseded_by",
                    "invalid_superseded_by",
                    "superseded_by 须为合法卡片 item_id",
                )
            )
        elif isinstance(card.item_id, str) and (
            card.superseded_by.casefold() == card.item_id.casefold()
        ):
            violations.append(
                InsightCardViolation(
                    iid,
                    "superseded_by",
                    "superseded_self_cycle",
                    "superseded_by 不得指向卡片自身",
                )
            )
    if card.status == "superseded" and not (
        isinstance(card.superseded_by, str) and card.superseded_by.strip()
    ):
        violations.append(
            InsightCardViolation(
                iid,
                "superseded_by",
                "missing_superseded_by",
                "status='superseded' 时必须声明有效的 superseded_by 继任卡片 ID",
            )
        )
    if violations:
        raise InsightCardValidationError(violations)


@dataclass(frozen=True)
class InsightCard:
    item_id: str
    source_kind: str
    license_ref: str
    license_entry: LicenseEntry
    source_ref: str
    title: str
    card_kind: str
    is_fact_override: bool
    signal_codes: tuple[str, ...]
    allowed_roles: tuple[str, ...]
    framing_hypothesis: str
    applicable_conditions: tuple[str, ...]
    verifiable_metric_signals: tuple[str, ...]
    counter_examples: tuple[str, ...]
    required_verify_docs: tuple[str, ...]
    maintainer: str
    review_by_date: date
    source_scope: str | None = None
    applicable_boundary: str | None = None
    effect_size: str | None = None
    evidence_level: str | None = None
    failure_conditions: tuple[str, ...] = ()
    version: str = ""
    updated_at: date | None = None
    topics: tuple[str, ...] = ()
    industries: tuple[str, ...] = ()
    scopes: tuple[str, ...] = ()
    status: str = "active"
    revoked_reason: str = ""
    superseded_by: str = ""

    def __post_init__(self) -> None:
        _validate_card_instance_invariants(self)

    @property
    def content_sha256(self) -> str:
        """基于规范化字典计算的不可变卡片内容指纹（用于版本固化与事后核查）。"""
        canonical_bytes = json.dumps(
            self.to_canonical_dict(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(canonical_bytes).hexdigest()

    def to_canonical_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "item_id": self.item_id,
            "source_kind": self.source_kind,
            "license_ref": self.license_ref,
            "source_ref": self.source_ref,
            "title": self.title,
            "card_kind": self.card_kind,
            "is_fact_override": False,
            "signal_codes": list(self.signal_codes),
            "allowed_roles": list(self.allowed_roles),
            "framing_hypothesis": self.framing_hypothesis,
            "applicable_conditions": list(self.applicable_conditions),
            "verifiable_metric_signals": list(self.verifiable_metric_signals),
            "counter_examples": list(self.counter_examples),
            "required_verify_docs": list(self.required_verify_docs),
            "maintainer": self.maintainer,
            "review_by_date": self.review_by_date.isoformat(),
        }
        if self.source_scope is not None:
            payload["source_scope"] = self.source_scope
        if self.applicable_boundary is not None:
            payload["applicable_boundary"] = self.applicable_boundary
        if self.effect_size is not None:
            payload["effect_size"] = self.effect_size
        if self.evidence_level is not None:
            payload["evidence_level"] = self.evidence_level
        if self.failure_conditions:
            payload["failure_conditions"] = list(self.failure_conditions)
        if self.version:
            payload["version"] = self.version
        if self.updated_at is not None:
            payload["updated_at"] = self.updated_at.isoformat()
        for key, values in (
            ("topics", self.topics),
            ("industries", self.industries),
            ("scopes", self.scopes),
        ):
            if values:
                payload[key] = list(values)
        if self.status != "active":
            payload["status"] = self.status
        if self.revoked_reason:
            payload["revoked_reason"] = self.revoked_reason
        if self.superseded_by:
            payload["superseded_by"] = self.superseded_by
        return payload


def _validate_superseded_chains(cards: Sequence[InsightCard]) -> None:
    """检测卡片库中 superseded_by 链是否存在环（fail-closed）。"""
    by_id = {c.item_id.casefold(): c for c in cards}
    violations: list[InsightCardViolation] = []
    for card in cards:
        if not card.superseded_by:
            continue
        visited: set[str] = {card.item_id.casefold()}
        cur_target = card.superseded_by.casefold()
        while cur_target:
            if cur_target in visited:
                violations.append(
                    InsightCardViolation(
                        card.item_id,
                        "superseded_by",
                        "superseded_cycle",
                        f"卡片 {card.item_id} 的 superseded_by 链路存在环（命中 {cur_target}）",
                    )
                )
                break
            visited.add(cur_target)
            nxt = by_id.get(cur_target)
            if nxt is None or not nxt.superseded_by:
                break
            cur_target = nxt.superseded_by.casefold()
    if violations:
        raise InsightCardValidationError(violations)


@dataclass(frozen=True)
class InsightCardLibrary:
    schema_version: str
    library_name: str
    cards: tuple[InsightCard, ...]
    library_sha256: str
    revoked_card_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.cards:
            raise InsightCardValidationError(
                [InsightCardViolation("<library>", "cards", "empty_cards", "卡片库不能为空")]
            )
        seen: set[str] = set()
        for c in self.cards:
            if not isinstance(c, InsightCard):
                raise InsightCardValidationError(
                    [InsightCardViolation("<library>", "cards", "invalid_card", "含非 InsightCard")]
                )
            key = c.item_id.casefold()
            if key in seen:
                raise InsightCardValidationError(
                    [
                        InsightCardViolation(
                            c.item_id, "item_id", "duplicate_item_id", "存在重复 item_id"
                        )
                    ]
                )
            seen.add(key)
        _validate_superseded_chains(self.cards)
        for rid in self.revoked_card_ids:
            if not isinstance(rid, str) or not _ITEM_ID_RE.fullmatch(rid):
                raise InsightCardValidationError(
                    [
                        InsightCardViolation(
                            "<library>",
                            "revoked_card_ids",
                            "invalid_revoked_card_id",
                            f"revoked_card_ids 含非法卡片 ID {rid!r}",
                        )
                    ]
                )


@dataclass(frozen=True)
class RetrievedInsightBundle:
    signal_code: str
    role: str
    as_of_date: date
    cards: tuple[InsightCard, ...]
    framing_disclaimer: str
    is_fact_override: bool = False
    expired_skipped_count: int = 0

    def __post_init__(self) -> None:
        if self.is_fact_override is not False:
            raise ValueError("RetrievedInsightBundle.is_fact_override 必须恒为 False")
        if self.role not in VALID_ROLES:
            raise ValueError(f"非法岗位角色: {self.role!r}")
        if isinstance(self.as_of_date, datetime) or not isinstance(self.as_of_date, date):
            raise ValueError("as_of_date 必须为精确 date")
        if (
            not isinstance(self.framing_disclaimer, str)
            or _has_forbidden_structure(self.framing_disclaimer) is not None
        ):
            raise ValueError("framing_disclaimer 含非法结构或控制字符")
        for c in self.cards:
            if (
                not isinstance(c, InsightCard)
                or c.card_kind != "framing_only"
                or c.is_fact_override is not False
            ):
                raise ValueError("召回束含非法或非 framing_only 洞见卡")
            if not isinstance(c.license_entry, LicenseEntry):
                raise ValueError(f"洞见卡 {c.item_id} 缺少绑定授权登记项")
            if (
                c.license_entry.license_ref != c.license_ref
                or c.license_entry.source_kind != c.source_kind
                or c.license_entry.valid_until < self.as_of_date
            ):
                raise ValueError(f"洞见卡 {c.item_id} 绑定授权已过期或不一致")
            if self.role not in c.allowed_roles:
                raise ValueError(f"洞见卡 {c.item_id} 未授权给角色 {self.role}")
            if c.review_by_date < self.as_of_date:
                raise ValueError(f"洞见卡 {c.item_id} 已过期，禁止进入召回束")
            if c.status != "active":
                raise ValueError(f"洞见卡 {c.item_id} 状态为 {c.status!r}，禁止进入召回束")


def _require_non_empty_str(
    raw: Any,
    *,
    item_id: str,
    field: str,
    rule: str,
    max_len: int,
    violations: list[InsightCardViolation],
) -> str:
    if not isinstance(raw, str) or not raw.strip():
        violations.append(
            InsightCardViolation(item_id, field, rule, f"{field} 必须为非空字符串")
        )
        return ""
    val = raw.strip()
    if len(val) > max_len:
        violations.append(
            InsightCardViolation(
                item_id, field, f"{field}_too_long", f"{field} 长度不得超过 {max_len} 字符"
            )
        )
    return val


def _require_str_list(
    raw: Any,
    *,
    item_id: str,
    field: str,
    rule: str,
    max_item_len: int,
    violations: list[InsightCardViolation],
) -> tuple[str, ...]:
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence) or len(raw) == 0:
        violations.append(
            InsightCardViolation(item_id, field, rule, f"{field} 必须为非空字符串列表")
        )
        return ()
    out: list[str] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, str) or not item.strip():
            violations.append(
                InsightCardViolation(
                    item_id, f"{field}[{idx}]", rule, f"{field} 中存在空项或非字符串项"
                )
            )
        else:
            s = item.strip()
            if len(s) > max_item_len:
                violations.append(
                    InsightCardViolation(
                        item_id,
                        f"{field}[{idx}]",
                        f"{field}_item_too_long",
                        f"{field}[{idx}] 长度不得超过 {max_item_len} 字符",
                    )
                )
            out.append(s)
    return tuple(out)


def _parse_license_registry(
    raw_reg: Any,
    *,
    as_of_date: date | None,
    allow_expired: bool,
    violations: list[InsightCardViolation],
) -> dict[str, LicenseEntry]:
    if not isinstance(raw_reg, Mapping) or not raw_reg:
        violations.append(
            InsightCardViolation(
                "<library>",
                "license_registry",
                "missing_license_registry",
                "洞见卡库必须声明非空 license_registry 授权登记表",
            )
        )
        return {}
    out: dict[str, LicenseEntry] = {}
    for ref, meta in raw_reg.items():
        if not isinstance(ref, str) or not _is_valid_license_ref(ref.strip()):
            violations.append(
                InsightCardViolation(
                    "<library>",
                    f"license_registry.{ref}",
                    "invalid_license_ref",
                    f"授权登记表键 {ref!r} 非法或含占位词",
                )
            )
            continue
        if not isinstance(meta, Mapping):
            violations.append(
                InsightCardViolation(
                    "<library>",
                    f"license_registry.{ref}",
                    "invalid_license_entry",
                    "授权登记项必须为字典",
                )
            )
            continue
        sk = str(meta.get("source_kind") or "").strip()
        licensor = str(meta.get("licensor") or "").strip()
        valid_until = _parse_iso_date_strict(meta.get("valid_until"))
        if sk not in ALLOWED_INSIGHT_SOURCE_KINDS:
            violations.append(
                InsightCardViolation(
                    "<library>",
                    f"license_registry.{ref}.source_kind",
                    "source_kind_not_allowlisted",
                    f"授权登记表 source_kind={sk!r} 不在正向白名单内",
                )
            )
            continue
        if not licensor:
            violations.append(
                InsightCardViolation(
                    "<library>",
                    f"license_registry.{ref}.licensor",
                    "missing_licensor",
                    "授权登记项缺少 licensor",
                )
            )
            continue
        if valid_until is None:
            violations.append(
                InsightCardViolation(
                    "<library>",
                    f"license_registry.{ref}.valid_until",
                    "invalid_valid_until",
                    "授权登记项缺少合法 YYYY-MM-DD valid_until",
                )
            )
            continue
        if as_of_date is not None and not allow_expired and valid_until < as_of_date:
            violations.append(
                InsightCardViolation(
                    "<library>",
                    f"license_registry.{ref}.valid_until",
                    "expired_license",
                    f"授权 {ref} 已于 {valid_until} 过期",
                )
            )
            continue
        out[ref.strip()] = LicenseEntry(
            license_ref=ref.strip(),
            source_kind=sk,
            licensor=licensor,
            valid_until=valid_until,
        )
    return out


def validate_insight_card_dict(
    raw: Any,
    *,
    license_registry: Mapping[str, LicenseEntry],
    as_of_date: date | None = None,
    forbidden_terms: Collection[str] = (),
    allow_expired: bool = False,
) -> InsightCard:
    """校验单张洞见卡并构造不可变 InsightCard；任一违规即 fail-closed 抛校验异常。"""
    if not isinstance(raw, Mapping):
        raise InsightCardValidationError(
            [InsightCardViolation("<unknown>", "<root>", "invalid_type", "卡片必须为字典对象")]
        )

    violations: list[InsightCardViolation] = []
    raw_id = raw.get("item_id")
    item_id = raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else "<missing_id>"

    # 拒绝未知键与覆写键（即使值为 False/0 也阻断，Opus P2-2 & P2-3）
    for key in raw:
        if not isinstance(key, str):
            violations.append(
                InsightCardViolation(item_id, "<key>", "invalid_key_type", "字段名必须为字符串")
            )
        elif key in _FORBIDDEN_OVERRIDE_KEYS:
            violations.append(
                InsightCardViolation(
                    item_id, key, "forbidden_override_flag", f"洞见卡严禁声明覆写键 {key}"
                )
            )
        elif key not in _KNOWN_CARD_KEYS:
            violations.append(
                InsightCardViolation(
                    item_id, key, "unknown_card_field", f"存在未登记的洞见卡字段 {key!r}"
                )
            )

    if not isinstance(raw_id, str) or not _ITEM_ID_RE.fullmatch(item_id):
        violations.append(
            InsightCardViolation(
                item_id,
                "item_id",
                "invalid_item_id",
                "item_id 必须为 3-64 位 ASCII 标识符（字母数字开头）",
            )
        )
    else:
        blocked_id = _contains_blocked_origin(item_id)
        if blocked_id is not None:
            violations.append(
                InsightCardViolation(
                    item_id,
                    "item_id",
                    "blocked_source_origin",
                    f"item_id 命中禁入来源标识 {blocked_id!r}",
                )
            )

    raw_kind = raw.get("source_kind")
    source_kind = raw_kind.strip() if isinstance(raw_kind, str) else ""
    if source_kind not in ALLOWED_INSIGHT_SOURCE_KINDS:
        allowed_list = sorted(ALLOWED_INSIGHT_SOURCE_KINDS)
        violations.append(
            InsightCardViolation(
                item_id,
                "source_kind",
                "source_kind_not_allowlisted",
                f"source_kind={raw_kind!r} 不在正向白名单 {allowed_list} 内",
            )
        )

    license_ref = _require_non_empty_str(
        raw.get("license_ref"),
        item_id=item_id,
        field="license_ref",
        rule="missing_license_ref",
        max_len=80,
        violations=violations,
    )
    if license_ref and not _is_valid_license_ref(license_ref):
        violations.append(
            InsightCardViolation(
                item_id,
                "license_ref",
                "invalid_license_ref",
                "license_ref 须为有效授权编号（XJX-LIC-/LIC-/AUTH-），禁止占位词或全零",
            )
        )

    source_ref = _require_non_empty_str(
        raw.get("source_ref"),
        item_id=item_id,
        field="source_ref",
        rule="missing_source_ref",
        max_len=200,
        violations=violations,
    )

    card_kind = raw.get("card_kind")
    if card_kind != "framing_only":
        violations.append(
            InsightCardViolation(
                item_id,
                "card_kind",
                "must_be_framing_only",
                f"card_kind 必须恒为 'framing_only'，收到 {card_kind!r}",
            )
        )
    if raw.get("is_fact_override", False) is not False:
        violations.append(
            InsightCardViolation(
                item_id,
                "is_fact_override",
                "forbidden_fact_override",
                "洞见卡严禁声明 is_fact_override=True",
            )
        )

    title = _require_non_empty_str(
        raw.get("title"),
        item_id=item_id,
        field="title",
        rule="missing_title",
        max_len=120,
        violations=violations,
    )
    framing_hypothesis = _require_non_empty_str(
        raw.get("framing_hypothesis"),
        item_id=item_id,
        field="framing_hypothesis",
        rule="missing_framing_hypothesis",
        max_len=300,
        violations=violations,
    )
    signal_codes = _require_str_list(
        raw.get("signal_codes"),
        item_id=item_id,
        field="signal_codes",
        rule="missing_signal_codes",
        max_item_len=64,
        violations=violations,
    )
    applicable_conditions = _require_str_list(
        raw.get("applicable_conditions"),
        item_id=item_id,
        field="applicable_conditions",
        rule="missing_applicable_conditions",
        max_item_len=200,
        violations=violations,
    )
    verifiable_metric_signals = _require_str_list(
        raw.get("verifiable_metric_signals"),
        item_id=item_id,
        field="verifiable_metric_signals",
        rule="missing_verifiable_metric_signals",
        max_item_len=200,
        violations=violations,
    )
    counter_examples = _require_str_list(
        raw.get("counter_examples"),
        item_id=item_id,
        field="counter_examples",
        rule="missing_counter_examples",
        max_item_len=200,
        violations=violations,
    )
    required_verify_docs = _require_str_list(
        raw.get("required_verify_docs"),
        item_id=item_id,
        field="required_verify_docs",
        rule="missing_required_verify_docs",
        max_item_len=200,
        violations=violations,
    )
    maintainer = _require_non_empty_str(
        raw.get("maintainer"),
        item_id=item_id,
        field="maintainer",
        rule="missing_maintainer",
        max_len=80,
        violations=violations,
    )

    # 角色白名单强制显式声明（fail-closed：缺省/null 直接阻断，绝不授予全角色，Opus P0-2）
    raw_roles = raw.get("allowed_roles")
    if raw_roles is None:
        violations.append(
            InsightCardViolation(
                item_id,
                "allowed_roles",
                "missing_allowed_roles",
                "allowed_roles 必须显式声明非空岗位列表，禁止省略或为 null",
            )
        )
        allowed_roles: tuple[str, ...] = ()
    else:
        parsed_roles = _require_str_list(
            raw_roles,
            item_id=item_id,
            field="allowed_roles",
            rule="invalid_allowed_roles",
            max_item_len=32,
            violations=violations,
        )
        unknown_roles = [r for r in parsed_roles if r not in VALID_ROLES]
        if unknown_roles:
            violations.append(
                InsightCardViolation(
                    item_id,
                    "allowed_roles",
                    "unknown_role",
                    f"存在未知岗位角色 {unknown_roles}",
                )
            )
        allowed_roles = tuple(dict.fromkeys(parsed_roles))

    review_by = _parse_iso_date_strict(raw.get("review_by_date"))
    if review_by is None:
        violations.append(
            InsightCardViolation(
                item_id,
                "review_by_date",
                "invalid_review_by_date",
                "review_by_date 必须为合法 YYYY-MM-DD 日期",
            )
        )
    elif as_of_date is not None and not allow_expired and review_by < as_of_date:
        violations.append(
            InsightCardViolation(
                item_id,
                "review_by_date",
                "expired_insight_card",
                f"洞见卡已过复审期（review_by_date={review_by} < as_of_date={as_of_date}）",
            )
        )

    # 授权登记表强绑定校验（必填 fail-closed，彻底杜绝未登记卡绕过，Opus P1-3）
    lic_entry: LicenseEntry | None = None
    if not isinstance(license_registry, Mapping) or not license_registry:
        violations.append(
            InsightCardViolation(
                item_id,
                "license_registry",
                "missing_license_registry",
                "校验洞见卡必须提供非空 license_registry 授权登记表",
            )
        )
    elif license_ref:
        lic_entry = license_registry.get(license_ref)
        if not isinstance(lic_entry, LicenseEntry):
            violations.append(
                InsightCardViolation(
                    item_id,
                    "license_ref",
                    "unregistered_license_ref",
                    f"license_ref={license_ref!r} 未在授权登记表 license_registry 中登记",
                )
            )
            lic_entry = None
        else:
            if source_kind and lic_entry.source_kind != source_kind:
                violations.append(
                    InsightCardViolation(
                        item_id,
                        "license_ref",
                        "license_source_kind_mismatch",
                        f"授权 {license_ref} 登记类型为 {lic_entry.source_kind!r}，"
                        f"与卡片 {source_kind!r} 不一致",
                    )
                )
            if review_by is not None and review_by > lic_entry.valid_until:
                violations.append(
                    InsightCardViolation(
                        item_id,
                        "review_by_date",
                        "review_exceeds_license_validity",
                        f"卡片复审期 {review_by} 超过授权有效期 {lic_entry.valid_until}",
                    )
                )
            if as_of_date is not None and not allow_expired and lic_entry.valid_until < as_of_date:
                violations.append(
                    InsightCardViolation(
                        item_id,
                        "license_ref",
                        "expired_license",
                        f"授权 {license_ref} 已于 {lic_entry.valid_until} 过期",
                    )
                )

    # FB-WO-03 可选证据边界治理字段（提供时强制合法与去数字/脱敏/防夸大校验）
    source_scope: str | None = None
    if "source_scope" in raw and raw["source_scope"] is not None:
        source_scope = _require_non_empty_str(
            raw.get("source_scope"),
            item_id=item_id,
            field="source_scope",
            rule="invalid_source_scope",
            max_len=160,
            violations=violations,
        )
    applicable_boundary: str | None = None
    if "applicable_boundary" in raw and raw["applicable_boundary"] is not None:
        applicable_boundary = _require_non_empty_str(
            raw.get("applicable_boundary"),
            item_id=item_id,
            field="applicable_boundary",
            rule="invalid_applicable_boundary",
            max_len=240,
            violations=violations,
        )
    effect_size: str | None = None
    if "effect_size" in raw and raw["effect_size"] is not None:
        effect_size = _require_non_empty_str(
            raw.get("effect_size"),
            item_id=item_id,
            field="effect_size",
            rule="invalid_effect_size",
            max_len=200,
            violations=violations,
        )
    evidence_level: str | None = None
    if "evidence_level" in raw and raw["evidence_level"] is not None:
        raw_ev = raw.get("evidence_level")
        if not isinstance(raw_ev, str) or raw_ev.strip() not in ALLOWED_EVIDENCE_LEVELS:
            violations.append(
                InsightCardViolation(
                    item_id,
                    "evidence_level",
                    "invalid_evidence_level",
                    f"evidence_level={raw_ev!r} 不在允许清单 {sorted(ALLOWED_EVIDENCE_LEVELS)} 内",
                )
            )
        else:
            evidence_level = raw_ev.strip()
            if evidence_level in _PRIOR_EVIDENCE_LEVELS and not source_scope:
                violations.append(
                    InsightCardViolation(
                        item_id,
                        "source_scope",
                        "missing_prior_source_scope",
                        "终端先验洞见卡必须显式标注 source_scope（注明非本公司实绩）",
                    )
                )
    failure_conditions: tuple[str, ...] = ()
    if "failure_conditions" in raw and raw["failure_conditions"] is not None:
        failure_conditions = _require_str_list(
            raw.get("failure_conditions"),
            item_id=item_id,
            field="failure_conditions",
            rule="invalid_failure_conditions",
            max_item_len=200,
            violations=violations,
        )

    version = ""
    if raw.get("version") is not None:
        version = _require_non_empty_str(
            raw.get("version"),
            item_id=item_id,
            field="version",
            rule="invalid_version",
            max_len=40,
            violations=violations,
        )
    updated_at: date | None = None
    if raw.get("updated_at") is not None:
        updated_at = _parse_iso_date_strict(raw.get("updated_at"))
        if updated_at is None or (review_by is not None and updated_at > review_by):
            violations.append(
                InsightCardViolation(
                    item_id,
                    "updated_at",
                    "invalid_updated_at",
                    "更新时间须为不晚于复审期的 YYYY-MM-DD",
                )
            )
    controlled_lists: dict[str, tuple[str, ...]] = {}
    for field_name in ("topics", "industries", "scopes"):
        values: tuple[str, ...] = ()
        if raw.get(field_name) is not None:
            values = _require_str_list(
                raw.get(field_name),
                item_id=item_id,
                field=field_name,
                rule=f"invalid_{field_name}",
                max_item_len=64,
                violations=violations,
            )
            if any(not _KNOWLEDGE_CODE_RE.fullmatch(value) for value in values):
                violations.append(
                    InsightCardViolation(
                        item_id, field_name, f"invalid_{field_name}", "受控知识分类码格式非法"
                    )
                )
        controlled_lists[field_name] = values

    status = "active"
    if raw.get("status") is not None:
        raw_status = raw.get("status")
        if not isinstance(raw_status, str) or raw_status.strip() not in ALLOWED_CARD_STATUSES:
            violations.append(
                InsightCardViolation(
                    item_id,
                    "status",
                    "invalid_status",
                    f"status={raw_status!r} 不在允许清单 {sorted(ALLOWED_CARD_STATUSES)} 内",
                )
            )
        else:
            status = raw_status.strip()

    revoked_reason = ""
    if raw.get("revoked_reason") is not None:
        revoked_reason = _require_non_empty_str(
            raw.get("revoked_reason"),
            item_id=item_id,
            field="revoked_reason",
            rule="invalid_revoked_reason",
            max_len=200,
            violations=violations,
        )
        if revoked_reason:
            _check_pii_and_origin_on_field(
                item_id,
                "revoked_reason",
                revoked_reason,
                forbidden_terms=forbidden_terms,
                violations=violations,
            )

    superseded_by = ""
    if raw.get("superseded_by") is not None:
        superseded_by = _require_non_empty_str(
            raw.get("superseded_by"),
            item_id=item_id,
            field="superseded_by",
            rule="invalid_superseded_by",
            max_len=64,
            violations=violations,
        )
        if superseded_by and not _ITEM_ID_RE.fullmatch(superseded_by):
            violations.append(
                InsightCardViolation(
                    item_id,
                    "superseded_by",
                    "invalid_superseded_by",
                    "superseded_by 须为合法卡片 item_id",
                )
            )
        elif superseded_by and superseded_by.casefold() == item_id.casefold():
            violations.append(
                InsightCardViolation(
                    item_id,
                    "superseded_by",
                    "superseded_self_cycle",
                    "superseded_by 不得指向卡片自身",
                )
            )
    if status == "superseded" and not superseded_by:
        violations.append(
            InsightCardViolation(
                item_id,
                "superseded_by",
                "missing_superseded_by",
                "status='superseded' 时必须声明有效的 superseded_by 继任卡片 ID",
            )
        )

    prose_fields: dict[str, str] = {
        "title": title,
        "framing_hypothesis": framing_hypothesis,
        "applicable_conditions": "；".join(applicable_conditions),
        "verifiable_metric_signals": "；".join(verifiable_metric_signals),
        "counter_examples": "；".join(counter_examples),
        "required_verify_docs": "；".join(required_verify_docs),
    }
    if source_scope:
        prose_fields["source_scope"] = source_scope
    if applicable_boundary:
        prose_fields["applicable_boundary"] = applicable_boundary
    if effect_size:
        prose_fields["effect_size"] = effect_size
    if failure_conditions:
        prose_fields["failure_conditions"] = "；".join(failure_conditions)
    if evidence_level in ("directional_multistore_prior", "single_season_case_prior"):
        for fname, ftxt in prose_fields.items():
            if _PRIOR_OVERCLAIM_RE.search(ftxt):
                violations.append(
                    InsightCardViolation(
                        item_id,
                        fname,
                        "forbidden_statistical_overclaim",
                        "单季终端先验洞见卡严禁使用统计显著或显著跑赢等夸大措辞",
                    )
                )
    meta_fields: dict[str, str] = {
        "source_ref": source_ref,
        "maintainer": maintainer,
        "signal_codes": " ".join(signal_codes),
        "license_ref": license_ref,
    }
    _scan_card_content_hygiene(
        item_id,
        prose_fields,
        meta_fields,
        allowed_roles=allowed_roles,
        forbidden_terms=forbidden_terms,
        violations=violations,
    )

    if violations or review_by is None or lic_entry is None:
        raise InsightCardValidationError(violations)

    return InsightCard(
        item_id=item_id,
        source_kind=source_kind,
        license_ref=license_ref,
        license_entry=lic_entry,
        source_ref=source_ref,
        title=title,
        card_kind="framing_only",
        is_fact_override=False,
        signal_codes=tuple(dict.fromkeys(signal_codes)),
        allowed_roles=allowed_roles,
        framing_hypothesis=framing_hypothesis,
        applicable_conditions=applicable_conditions,
        verifiable_metric_signals=verifiable_metric_signals,
        counter_examples=counter_examples,
        required_verify_docs=required_verify_docs,
        maintainer=maintainer,
        review_by_date=review_by,
        source_scope=source_scope,
        applicable_boundary=applicable_boundary,
        effect_size=effect_size,
        evidence_level=evidence_level,
        failure_conditions=failure_conditions,
        version=version,
        updated_at=updated_at,
        topics=controlled_lists["topics"],
        industries=controlled_lists["industries"],
        scopes=controlled_lists["scopes"],
        status=status,
        revoked_reason=revoked_reason,
        superseded_by=superseded_by,
    )


def build_insight_card_library(
    raw_doc: Any,
    *,
    as_of_date: date,
    forbidden_terms: Collection[str] = (),
    allow_expired: bool = False,
) -> InsightCardLibrary:
    """从字典文档校验并构建不可变 InsightCardLibrary（强制授权登记表、去重、全字段指纹）。"""
    if isinstance(as_of_date, datetime) or not isinstance(as_of_date, date):
        raise InsightCardValidationError(
            [
                InsightCardViolation(
                    "<library>", "as_of_date", "invalid_as_of_date", "as_of_date 必须为精确 date"
                )
            ]
        )
    if not isinstance(raw_doc, Mapping):
        raise InsightCardValidationError(
            [InsightCardViolation("<library>", "<root>", "invalid_root", "顶层必须为映射对象")]
        )
    unknown_lib_keys = [k for k in raw_doc if k not in _KNOWN_LIBRARY_KEYS]
    if unknown_lib_keys:
        raise InsightCardValidationError(
            [
                InsightCardViolation(
                    "<library>",
                    str(k),
                    "unknown_library_field",
                    f"洞见卡库顶层含未登记或禁止字段 {k!r}",
                )
                for k in unknown_lib_keys
            ]
        )
    raw_cards = raw_doc.get("cards")
    if isinstance(raw_cards, (str, bytes)) or not isinstance(raw_cards, Sequence) or not raw_cards:
        raise InsightCardValidationError(
            [InsightCardViolation("<library>", "cards", "empty_cards", "cards 必须为非空列表")]
        )

    schema_version = str(raw_doc.get("schema_version") or "").strip()
    library_name = str(raw_doc.get("library_name") or "").strip()
    if not schema_version or not library_name:
        raise InsightCardValidationError(
            [
                InsightCardViolation(
                    "<library>",
                    "metadata",
                    "missing_library_metadata",
                    "schema_version 与 library_name 不能为空",
                )
            ]
        )

    all_violations: list[InsightCardViolation] = []
    registry = _parse_license_registry(
        raw_doc.get("license_registry"),
        as_of_date=as_of_date,
        allow_expired=allow_expired,
        violations=all_violations,
    )

    cards: list[InsightCard] = []
    seen_ids: set[str] = set()

    for idx, entry in enumerate(raw_cards):
        try:
            card = validate_insight_card_dict(
                entry,
                as_of_date=as_of_date,
                license_registry=registry,
                forbidden_terms=forbidden_terms,
                allow_expired=allow_expired,
            )
        except InsightCardValidationError as exc:
            all_violations.extend(exc.violations)
            continue
        norm_id = card.item_id.casefold()
        if norm_id in seen_ids:
            all_violations.append(
                InsightCardViolation(
                    card.item_id,
                    f"cards[{idx}].item_id",
                    "duplicate_item_id",
                    f"存在重复 item_id={card.item_id!r}（大小写不敏感）",
                )
            )
            continue
        seen_ids.add(norm_id)
        cards.append(card)

    raw_revoked_ids = raw_doc.get("revoked_card_ids")
    revoked_card_ids: list[str] = []
    if raw_revoked_ids is not None:
        if isinstance(raw_revoked_ids, (str, bytes)) or not isinstance(raw_revoked_ids, Sequence):
            all_violations.append(
                InsightCardViolation(
                    "<library>",
                    "revoked_card_ids",
                    "invalid_revoked_card_ids",
                    "revoked_card_ids 必须为字符串列表",
                )
            )
        else:
            for idx, raw_rid in enumerate(raw_revoked_ids):
                rid = raw_rid.strip() if isinstance(raw_rid, str) else ""
                if not rid or not _ITEM_ID_RE.fullmatch(rid):
                    all_violations.append(
                        InsightCardViolation(
                            "<library>",
                            f"revoked_card_ids[{idx}]",
                            "invalid_revoked_card_id",
                            f"revoked_card_ids[{idx}]={raw_rid!r} 非法",
                        )
                    )
                elif rid not in revoked_card_ids:
                    revoked_card_ids.append(rid)

    if all_violations:
        raise InsightCardValidationError(all_violations)

    sorted_cards = tuple(sorted(cards, key=lambda c: c.item_id))
    _validate_superseded_chains(sorted_cards)
    canonical_doc: dict[str, Any] = {
        "schema_version": schema_version,
        "library_name": library_name,
        "allow_expired": allow_expired,
        "license_registry": {
            k: {
                "source_kind": v.source_kind,
                "licensor": v.licensor,
                "valid_until": v.valid_until.isoformat(),
            }
            for k, v in sorted(registry.items())
        },
        "cards": [c.to_canonical_dict() for c in sorted_cards],
    }
    if revoked_card_ids:
        canonical_doc["revoked_card_ids"] = sorted(revoked_card_ids)
    canonical_bytes = json.dumps(
        canonical_doc,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    digest = hashlib.sha256(canonical_bytes).hexdigest()
    return InsightCardLibrary(
        schema_version=schema_version,
        library_name=library_name,
        cards=sorted_cards,
        library_sha256=digest,
        revoked_card_ids=tuple(sorted(revoked_card_ids)),
    )


def load_insight_card_library(
    path: str | Path,
    *,
    as_of_date: date,
    forbidden_terms: Collection[str] = (),
    allow_expired: bool = False,
) -> InsightCardLibrary:
    """从本地 YAML 加载并强校验授权洞见卡库（统一 fail-closed 抛 InsightCardValidationError）。"""
    p = Path(path)
    try:
        if not p.is_file():
            raise InsightCardValidationError(
                [InsightCardViolation("<library>", "path", "file_not_found", f"文件不存在: {p}")]
            )
        if p.stat().st_size > MAX_YAML_BYTES:
            raise InsightCardValidationError(
                [
                    InsightCardViolation(
                        "<library>",
                        "path",
                        "file_too_large",
                        f"洞见卡库体积超过上限 {MAX_YAML_BYTES} 字节",
                    )
                ]
            )
        raw_bytes = p.read_bytes()
        if len(raw_bytes) > MAX_YAML_BYTES:
            raise InsightCardValidationError(
                [
                    InsightCardViolation(
                        "<library>",
                        "path",
                        "file_too_large",
                        f"洞见卡库体积超过上限 {MAX_YAML_BYTES} 字节",
                    )
                ]
            )
        raw_text = raw_bytes.decode("utf-8")
        raw = yaml.load(raw_text, Loader=_NoDuplicateKeySafeLoader)
    except InsightCardValidationError:
        raise
    except (OSError, UnicodeDecodeError, yaml.YAMLError, TypeError, RecursionError) as exc:
        raise InsightCardValidationError(
            [
                InsightCardViolation(
                    "<library>",
                    "yaml",
                    "load_or_parse_error",
                    f"洞见卡库读取或 YAML 解析失败: {exc}",
                )
            ]
        ) from exc

    return build_insight_card_library(
        raw,
        as_of_date=as_of_date,
        forbidden_terms=forbidden_terms,
        allow_expired=allow_expired,
    )


def resolve_active_successor_card(
    library: InsightCardLibrary,
    card_id: str,
    *,
    role: str,
    as_of_date: date,
    revoked_card_ids: Collection[str] = (),
) -> InsightCard | None:
    """安全解析 superseded_by 继任链：环检测 + 全套授权/角色/有效期/未撤回门禁（fail-closed）。"""
    if role not in VALID_ROLES:
        return None
    by_id = {c.item_id.casefold(): c for c in library.cards}
    revoked_fold = {r.casefold() for r in library.revoked_card_ids} | {
        str(r).strip().casefold() for r in revoked_card_ids if str(r).strip()
    }
    cur = by_id.get(str(card_id or "").strip().casefold())
    if cur is None:
        return None
    visited: set[str] = {cur.item_id.casefold()}
    while cur.status == "superseded":
        nxt_key = cur.superseded_by.casefold()
        if not nxt_key or nxt_key in visited:
            return None
        visited.add(nxt_key)
        nxt = by_id.get(nxt_key)
        if nxt is None:
            return None
        cur = nxt
    if cur.status != "active":
        return None
    if cur.item_id.casefold() in revoked_fold:
        return None
    if role not in cur.allowed_roles:
        return None
    if cur.review_by_date < as_of_date or cur.license_entry.valid_until < as_of_date:
        return None
    return cur


def retrieve_insight_cards(
    library: InsightCardLibrary,
    *,
    signal_code: str,
    role: str,
    as_of_date: date,
    max_cards: int = MAX_CARDS_PER_RESPONSE,
    revoked_card_ids: Collection[str] = (),
) -> RetrievedInsightBundle:
    """按信号、岗位与有效期确定性召回授权洞见卡（过期/非活跃/已撤回必跳过）。"""
    if not isinstance(signal_code, str) or not signal_code.strip():
        raise ValueError("signal_code 必须为非空字符串")
    if role not in VALID_ROLES:
        raise ValueError(f"非法岗位角色 {role!r}，仅允许 {sorted(VALID_ROLES)}")
    if isinstance(as_of_date, datetime) or not isinstance(as_of_date, date):
        raise ValueError("as_of_date 必须为精确 date 对象")
    if isinstance(max_cards, bool) or not isinstance(max_cards, int) or max_cards < 0:
        raise ValueError("max_cards 必须为非负整数")

    sig = signal_code.strip()
    cap = min(max_cards, MAX_CARDS_PER_RESPONSE)
    revoked_fold = {r.casefold() for r in library.revoked_card_ids} | {
        str(r).strip().casefold() for r in revoked_card_ids if str(r).strip()
    }
    matched: list[InsightCard] = []
    expired_skipped = 0

    for card in library.cards:
        if card.status != "active" or card.item_id.casefold() in revoked_fold:
            continue
        if sig not in card.signal_codes or role not in card.allowed_roles:
            continue
        if card.review_by_date < as_of_date or card.license_entry.valid_until < as_of_date:
            expired_skipped += 1
            continue
        matched.append(card)

    # 精确匹配信号优先（信号列表更窄者优先），同宽再按 item_id 稳定排序
    matched.sort(key=lambda c: (len(c.signal_codes), c.item_id))
    selected = tuple(matched[:cap])
    return RetrievedInsightBundle(
        signal_code=sig,
        role=role,
        as_of_date=as_of_date,
        cards=selected,
        framing_disclaimer="以下内容仅作核查思路与反例参考，不构成账本事实，不改动任何金额、口径或锁定结论。",
        is_fact_override=False,
        expired_skipped_count=expired_skipped,
    )


def _one_line(text_val: str) -> str:
    return re.sub(r"[\r\n\u2028\u2029]+", " ", text_val).strip()


def merge_insight_card_libraries(
    libraries: Sequence[InsightCardLibrary],
    *,
    library_name: str = "merged_licensed_insight_cards",
) -> InsightCardLibrary:
    """确定性合并多个已校验授权洞见卡库（检测跨库重名 item_id 并重算全局 SHA-256 指纹）。"""
    if not libraries:
        raise InsightCardValidationError(
            [
                InsightCardViolation(
                    "<library>", "libraries", "empty_libraries", "待合并卡库不能为空"
                )
            ]
        )
    all_cards: list[InsightCard] = []
    seen: set[str] = set()
    merged_revoked: list[str] = []
    for lib in libraries:
        for rid in lib.revoked_card_ids:
            if rid not in merged_revoked:
                merged_revoked.append(rid)
        for card in lib.cards:
            key = card.item_id.casefold()
            if key in seen:
                raise InsightCardValidationError(
                    [
                        InsightCardViolation(
                            card.item_id,
                            "item_id",
                            "duplicate_item_id",
                            f"合并卡库时发现重复 item_id={card.item_id!r}",
                        )
                    ]
                )
            seen.add(key)
            all_cards.append(card)
    sorted_cards = tuple(sorted(all_cards, key=lambda c: c.item_id))
    _validate_superseded_chains(sorted_cards)
    merged_doc: dict[str, Any] = {
        "schema_version": libraries[0].schema_version,
        "library_name": library_name,
        "cards": [c.to_canonical_dict() for c in sorted_cards],
    }
    if merged_revoked:
        merged_doc["revoked_card_ids"] = sorted(merged_revoked)
    canonical_bytes = json.dumps(
        merged_doc,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    digest = hashlib.sha256(canonical_bytes).hexdigest()
    return InsightCardLibrary(
        schema_version=libraries[0].schema_version,
        library_name=library_name,
        cards=sorted_cards,
        library_sha256=digest,
        revoked_card_ids=tuple(sorted(merged_revoked)),
    )


def format_insight_framing_block(
    bundle: RetrievedInsightBundle,
    *,
    opposing_view: bool = False,
) -> str:
    """将已召回洞见卡渲染为隔离参考块（复核隔离标志、单行化并加“│ ”前缀防分段伪造）。"""
    if bundle.is_fact_override is not False:
        raise ValueError("拒绝渲染 is_fact_override != False 的洞见卡束")
    if not bundle.cards:
        return ""
    header = (
        "【反向核查视角（反例提醒，不改口径与数字）】"
        if opposing_view
        else "【行业洞见参考（仅作核查框架，不改口径与数字）】"
    )
    lines: list[str] = [header, f"│ {_one_line(bundle.framing_disclaimer)}"]
    for card in bundle.cards:
        if (
            card.card_kind != "framing_only"
            or card.is_fact_override is not False
            or not isinstance(card.license_entry, LicenseEntry)
            or card.license_entry.license_ref != card.license_ref
            or card.license_entry.source_kind != card.source_kind
            or card.license_entry.valid_until < bundle.as_of_date
        ):
            raise ValueError(f"洞见卡 {card.item_id} 违反 framing_only 或授权绑定契约")
        title = _one_line(card.title)
        docs = "、".join(_one_line(d) for d in card.required_verify_docs)
        if opposing_view:
            ce = "；".join(_one_line(x) for x in card.counter_examples)
            lines.append(f"│ - 反例提醒（{title}）：{ce}。")
            if card.failure_conditions:
                fc = "；".join(_one_line(x) for x in card.failure_conditions)
                lines.append(f"│   失效条件：{fc}。")
            if card.source_scope:
                lines.append(f"│   来源范围：{_one_line(card.source_scope)}。")
            lines.append(f"│   待核单据：{docs}。")
        else:
            hyp = _one_line(card.framing_hypothesis)
            cond = "；".join(_one_line(x) for x in card.applicable_conditions)
            lines.append(f"│ - 核查视角（{title}）：{hyp}")
            lines.append(f"│   适用条件：{cond}。")
            if card.applicable_boundary:
                lines.append(f"│   适用边界：{_one_line(card.applicable_boundary)}。")
            if card.source_scope:
                lines.append(f"│   来源范围：{_one_line(card.source_scope)}。")
            lines.append(f"│   待核单据：{docs}。")
    return "\n".join(lines)
