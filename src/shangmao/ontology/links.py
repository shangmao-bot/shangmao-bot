"""规则级跨源建图引擎（discover / preview-rule / confirm-rule / revoke-rule / confirm / reject）。

设计目标（V0.2 §六）：
1. 规则级优先：对可归纳模式（前缀/正则归一/精确单号/厂家别名）抽 5–10 条样本预览，
   人确认后批量写入 confirmed_by_rule（带 rule_version，支持按版本精确撤销且不误伤人工确认）；
2. 实例级兜底：1:N、金额不平或无规则覆盖的少数例外落入例外队列，逐条 confirm / reject；
3. 拒绝不复现：reject 写入 sha256(link_type | from_natural_key | to_natural_key | match_basis)，
   后续 discover 与 preview-rule 永不重复推送；
4. 全程锁死 STAFF_ROLES（业务员一律 PermissionError）。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, model_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.db.session import STAFF_ROLES
from shangmao.ontology.event_log import OntologyEvent, record_and_apply
from shangmao.ontology.keys import (
    doc_key,
    doc_line_key,
    fee_line_key,
    receipt_key,
    settlement_line_key,
)

LinkType = Literal[
    "FULFILLS_ORDER_LINE",
    "SETTLES_DOCUMENT",
    "FEE_FOR_ENTITY",
    "PAID_BY_RECEIPT",
    "PARTY_OF",
    "EXTERNAL_ID_OF",
]
MatcherKind = Literal[
    "prefix_strip",
    "regex_normalize",
    "exact_doc_no",
    "counterparty_party",
    "supplier_party",
    "sku_party",
    "benefit_ref",
    "external_code",
]


def candidate_fingerprint(
    link_type: str,
    from_natural_key: str,
    to_natural_key: str,
    match_basis: str = "",
) -> str:
    raw = f"{link_type}|{from_natural_key}|{to_natural_key}|{match_basis}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


MAX_REGEX_PATTERN_LEN = 128
MAX_REGEX_REPLACEMENT_LEN = 64
_MAX_REGEX_NESTING = 3
_MAX_REGEX_QUANTIFIER_UPPER = 50
_MAX_REGEX_TOTAL_QUANTIFIERS = 8

_SETTLEMENT_TARGET_TABLES: dict[str, str] = {
    "delivery": "std_deliveries",
    "sales_order": "std_sales_orders",
    "return": "std_returns",
}

_BACKREF_RE = re.compile(r"(?<!\\)\\[1-9]|(?<!\\)\(\?P=")
_UNSAFE_EXT_GROUP_RE = re.compile(r"(?<!\\)\(\?(?:[=!<(]|P<[^>]*>[^)]*\(\?P=)")
_BRACE_QUANT_RE = re.compile(r"\{(\d+)(?:,(\d*))?\}")


def validate_safe_regex(pattern: str, replacement: str = "") -> re.Pattern[str]:
    """校验用户提交的正则规则：长度上限 + 阻断嵌套量词/回溯爆炸（ReDoS）+ 语法编译。"""
    if len(pattern) > MAX_REGEX_PATTERN_LEN:
        raise ValueError(
            f"正则表达式长度超出上限（当前 {len(pattern)}，最多 {MAX_REGEX_PATTERN_LEN} 字符）"
        )
    if len(replacement) > MAX_REGEX_REPLACEMENT_LEN:
        raise ValueError(
            f"正则替换模板长度超出上限（当前 {len(replacement)}，"
            f"最多 {MAX_REGEX_REPLACEMENT_LEN} 字符）"
        )
    if _BACKREF_RE.search(pattern):
        raise ValueError("正则表达式禁止使用反向引用（防 ReDoS）")
    if _UNSAFE_EXT_GROUP_RE.search(pattern):
        raise ValueError("正则表达式禁止使用前后瞻或条件分组（防 ReDoS）")

    # 词法级扫描：解析转义、字符类 [...]、分组 (...) 与量词，精准拦截嵌套量词与相邻无界通配
    n = len(pattern)
    i = 0
    in_char_class = False
    # 栈元素：[has_quantifier, has_alternation, has_unbounded]
    group_stack: list[list[bool]] = [[False, False, False]]
    last_atom_was_quantified = False
    last_atom_unbounded_wildcard = False
    last_closed_group: list[bool] | None = None
    total_quantifiers = 0

    while i < n:
        ch = pattern[i]
        if in_char_class:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "]":
                in_char_class = False
                last_atom_was_quantified = False
                last_closed_group = None
            i += 1
            continue

        if ch == "\\":
            if i + 1 >= n:
                raise ValueError("正则表达式结尾存在孤立转义符")
            nxt = pattern[i + 1]
            last_atom_was_quantified = False
            last_closed_group = None
            last_atom_unbounded_wildcard = nxt in {"w", "W", "d", "D", "s", "S"}
            i += 2
            continue

        if ch == "[":
            in_char_class = True
            last_atom_unbounded_wildcard = False
            last_closed_group = None
            i += 1
            continue

        if ch == "(":
            if len(group_stack) > _MAX_REGEX_NESTING:
                raise ValueError(f"正则表达式分组嵌套深度超过上限（最多 {_MAX_REGEX_NESTING} 层）")
            group_stack.append([False, False, False])
            last_atom_was_quantified = False
            last_atom_unbounded_wildcard = False
            last_closed_group = None
            i += 1
            continue

        if ch == ")":
            if len(group_stack) <= 1:
                raise ValueError("正则表达式括号不匹配")
            closed = group_stack.pop()
            # 向上传播内部量词/分支标记，以便检测外层嵌套量词
            group_stack[-1][0] = group_stack[-1][0] or closed[0]
            group_stack[-1][2] = group_stack[-1][2] or closed[2]
            last_closed_group = closed
            last_atom_was_quantified = False
            last_atom_unbounded_wildcard = False
            i += 1
            continue

        if ch == "|":
            group_stack[-1][1] = True
            last_atom_was_quantified = False
            last_atom_unbounded_wildcard = False
            last_closed_group = None
            i += 1
            continue

        if ch in "*+?" or ch == "{":
            is_repeat = False
            is_unbounded = False
            step = 1
            if ch == "{":
                m = _BRACE_QUANT_RE.match(pattern, i)
                if not m:
                    last_atom_was_quantified = False
                    last_atom_unbounded_wildcard = False
                    last_closed_group = None
                    i += 1
                    continue
                lo = int(m.group(1))
                hi_raw = m.group(2)
                if hi_raw is None:
                    hi: int | None = lo
                elif hi_raw == "":
                    hi = None
                else:
                    hi = int(hi_raw)
                if lo > _MAX_REGEX_QUANTIFIER_UPPER or (
                    hi is not None and (hi > _MAX_REGEX_QUANTIFIER_UPPER or hi < lo)
                ):
                    raise ValueError(
                        f"正则量词重复次数非法或超过上限（最多 {_MAX_REGEX_QUANTIFIER_UPPER}）"
                    )
                is_repeat = hi is None or hi > 1
                is_unbounded = hi is None
                step = m.end() - i
            else:
                is_repeat = ch in "*+"
                is_unbounded = ch in "*+"

            if last_atom_was_quantified:
                raise ValueError("正则表达式包含连续重复量词（防 ReDoS）")

            total_quantifiers += 1
            if total_quantifiers > _MAX_REGEX_TOTAL_QUANTIFIERS:
                raise ValueError(
                    f"正则表达式量词总数超过上限（最多 {_MAX_REGEX_TOTAL_QUANTIFIERS} 个）"
                )

            if (
                is_repeat
                and last_closed_group is not None
                and (last_closed_group[0] or last_closed_group[1])
            ):
                raise ValueError("正则表达式包含嵌套量词或可重复分支分组（防 ReDoS）")

            if is_unbounded and last_atom_unbounded_wildcard:
                if group_stack[-1][2]:
                    raise ValueError("正则表达式包含多个相邻无界通配量词（防 ReDoS）")
                group_stack[-1][2] = True
            group_stack[-1][0] = True

            # 允许单一惰性后缀（例如 .*? 或 .+?），但不允许再次叠量词
            i += step
            if i < n and pattern[i] == "?":
                i += 1
            last_atom_was_quantified = True
            last_closed_group = None
            continue

        # 固定字面字符打断“相邻无界通配”风险
        if ch not in ".^$":
            group_stack[-1][2] = False
        last_atom_unbounded_wildcard = ch == "."
        last_atom_was_quantified = False
        last_closed_group = None
        i += 1

    try:
        return re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"正则表达式语法错误: {exc}") from None


class RuleSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    link_type: LinkType
    matcher_kind: MatcherKind
    strip_prefix: str = ""
    pattern: str = ""
    replacement: str = ""
    target_doc_type: Literal["delivery", "sales_order", "return", "settlement", "fee"] = "delivery"
    target_type: Literal["settlement", "product", "customer", "policy", "party"] = "settlement"
    tolerance_cents: int = 0
    source_system: str | None = None
    party_key: str | None = None
    subject_type: Literal["supplier_text", "counterparty_text", "product"] | None = None
    match_text: str | None = None

    @model_validator(mode="after")
    def _validate_rule_safety(self) -> RuleSpec:
        if (
            self.link_type == "SETTLES_DOCUMENT"
            and self.target_doc_type not in _SETTLEMENT_TARGET_TABLES
        ):
            raise ValueError(
                f"SETTLES_DOCUMENT 不支持的 target_doc_type={self.target_doc_type!r}，"
                f"仅允许 {sorted(_SETTLEMENT_TARGET_TABLES)}"
            )
        if self.matcher_kind == "regex_normalize" and self.pattern:
            validate_safe_regex(self.pattern, self.replacement)
        return self


@dataclass
class RuleCandidate:
    link_type: str
    title: str
    rule_spec: dict[str, Any]
    matched_count: int
    conflict_count: int
    samples: list[dict[str, Any]] = field(default_factory=list)
    suggested_rule_id: str = ""


def derive_rule_id(rule_spec: RuleSpec | dict[str, Any]) -> str:
    """根据规范化 RuleSpec 生成确定性规则 ID，避免弱模型自行编造标识。"""
    spec = rule_spec if isinstance(rule_spec, RuleSpec) else RuleSpec.model_validate(rule_spec)
    canonical = json.dumps(spec.model_dump(), sort_keys=True, ensure_ascii=False)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:8]
    return f"{spec.link_type.lower()}_{spec.matcher_kind}_{digest}"


@dataclass
class InstanceException:
    link_type: str
    reason: str
    from_natural_key: str
    to_natural_key: str
    match_basis: str
    fingerprint: str
    suggested_payload: dict[str, Any]
    display: dict[str, Any] = field(default_factory=dict)


@dataclass
class DiscoverReport:
    tenant_id: str
    focus: str | None
    rule_candidates: list[RuleCandidate] = field(default_factory=list)
    instance_exceptions: list[InstanceException] = field(default_factory=list)
    unmapped_parties: list[dict[str, Any]] = field(default_factory=list)
    merge_candidates: list[dict[str, Any]] = field(default_factory=list)
    quarantine_summary: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tenant_id": self.tenant_id,
            "focus": self.focus,
            "rule_candidates": [asdict(rc) for rc in self.rule_candidates],
            "instance_exceptions": [asdict(ex) for ex in self.instance_exceptions],
            "unmapped_parties": self.unmapped_parties,
            "merge_candidates": self.merge_candidates,
            "quarantine_summary": self.quarantine_summary,
        }


@dataclass
class RulePreview:
    rule_spec: dict[str, Any]
    matched_count: int
    conflict_count: int
    samples: list[dict[str, Any]] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    matched_links: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_spec": self.rule_spec,
            "matched_count": self.matched_count,
            "conflict_count": self.conflict_count,
            "samples": self.samples,
            "conflicts": self.conflicts,
        }


@dataclass
class RuleConfirmResult:
    rule_id: str
    rule_version: int
    link_type: str
    confirmed_count: int
    conflict_count: int


def _require_staff(role: str, action: str) -> None:
    if role not in STAFF_ROLES:
        raise PermissionError(f"{action} 涉及全公司本体与关系审计，仅限管理岗调用")


def _load_rejected(session: Session, tenant_id: str) -> set[str]:
    rows = session.scalars(
        text("SELECT fingerprint FROM ont_rejected_candidates WHERE tenant_id = :t"),
        {"t": tenant_id},
    ).all()
    return {str(r) for r in rows}


def _apply_transform(raw: str, spec: RuleSpec) -> str:
    val = raw.strip()
    if spec.matcher_kind == "prefix_strip" and spec.strip_prefix:
        if val.startswith(spec.strip_prefix):
            return val[len(spec.strip_prefix) :]
        return ""
    if spec.matcher_kind == "regex_normalize" and spec.pattern:
        compiled = validate_safe_regex(spec.pattern, spec.replacement)
        try:
            return compiled.sub(spec.replacement, val)
        except re.error as exc:
            raise ValueError(f"正则替换模板语法错误: {exc}") from None
    return val


def _extract_prefix(val: str) -> str | None:
    m = re.match(r"^([A-Za-z]+[-_])(.+)$", val.strip())
    return m.group(1) if m else None


def _eval_settlements_rule(
    session: Session, tenant_id: str, spec: RuleSpec, rejected: set[str]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    target_tbl = _SETTLEMENT_TARGET_TABLES.get(spec.target_doc_type)
    if target_tbl is None:
        raise ValueError(
            f"SETTLES_DOCUMENT 不支持的 target_doc_type={spec.target_doc_type!r}，"
            f"仅允许 {sorted(_SETTLEMENT_TARGET_TABLES)}"
        )
    targets = session.execute(
        text(f"SELECT doc_no, source_system FROM {target_tbl} WHERE tenant_id = :t"),
        {"t": tenant_id},
    ).all()
    by_doc: dict[str, list[str]] = defaultdict(list)
    for dno, src in targets:
        by_doc[str(dno)].append(str(src))

    rows = session.execute(
        text(
            "SELECT s.source_system, sl.doc_no, sl.line_no, sl.source_doc_no, sl.amount_cents"
            " FROM std_settlement_lines sl"
            " JOIN std_settlements s ON s.tenant_id = sl.tenant_id AND s.doc_no = sl.doc_no"
            " WHERE sl.tenant_id = :t"
            "   AND NOT EXISTS ("
            "       SELECT 1 FROM ont_settlement_links ol"
            "       WHERE ol.tenant_id = sl.tenant_id"
            "         AND ol.from_line_key = ("
            "             'line:settlement:' || s.source_system || ':' || sl.doc_no"
            "             || ':' || sl.line_no"
            "         )"
            "         AND ol.status IN ('confirmed_by_rule', 'confirmed_by_instance')"
            "   )"
            " ORDER BY sl.doc_no, sl.line_no"
        ),
        {"t": tenant_id},
    ).all()

    matched: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    basis = f"{spec.matcher_kind}:{spec.strip_prefix or spec.pattern or 'exact'}"
    for src, sdoc, lno, ref_doc, amt in rows:
        if spec.source_system and str(src) != spec.source_system:
            continue
        transformed = _apply_transform(str(ref_doc), spec)
        if not transformed:
            continue
        cand_sources = by_doc.get(transformed, [])
        from_key = settlement_line_key(str(src), str(sdoc), str(lno))
        if len(cand_sources) == 1:
            to_key = doc_key(spec.target_doc_type, cand_sources[0], transformed)
            fp = candidate_fingerprint("SETTLES_DOCUMENT", from_key, to_key, basis)
            if fp in rejected:
                continue
            matched.append(
                {
                    "link_key": f"{from_key}->{to_key}",
                    "settlement_doc_no": str(sdoc),
                    "settlement_line_no": str(lno),
                    "from_line_key": from_key,
                    "to_doc_type": spec.target_doc_type,
                    "to_doc_key": to_key,
                    "to_doc_no": transformed,
                    "allocated_cents": int(amt),
                    "sample": {
                        "settlement_doc_no": str(sdoc),
                        "line_no": str(lno),
                        "source_doc_no": str(ref_doc),
                        "matched_doc_no": transformed,
                        "amount_cents": int(amt),
                    },
                }
            )
        elif len(cand_sources) > 1:
            conflicts.append(
                {
                    "settlement_doc_no": str(sdoc),
                    "line_no": str(lno),
                    "source_doc_no": str(ref_doc),
                    "reason": f"归一单号 {transformed} 命中 {len(cand_sources)} 个来源目标",
                }
            )
    return matched, conflicts


def _eval_fulfillment_rule(
    session: Session, tenant_id: str, spec: RuleSpec, rejected: set[str]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    order_lines = session.execute(
        text(
            "SELECT o.doc_no, o.source_system, l.product_id, p.sku,"
            "       COALESCE(l.source_line_no, l.line_id::text) AS ln"
            " FROM std_sales_order_lines l"
            " JOIN std_sales_orders o ON o.order_id = l.order_id"
            " JOIN std_products p ON p.product_id = l.product_id"
            " WHERE o.tenant_id = :t"
        ),
        {"t": tenant_id},
    ).all()
    by_doc_prod: dict[tuple[str, int], list[str]] = defaultdict(list)
    for dno, osrc, pid, _sku, ln in order_lines:
        by_doc_prod[(str(dno), int(pid))].append(
            doc_line_key("sales_order", str(osrc), str(dno), str(ln))
        )

    del_rows = session.execute(
        text(
            "SELECT d.doc_no, d.source_system, dl.product_id, dl.base_qty,"
            "       COALESCE(dl.source_line_no, dl.line_id::text) AS ln"
            " FROM std_delivery_lines dl"
            " JOIN std_deliveries d ON d.delivery_id = dl.delivery_id"
            " WHERE d.tenant_id = :t AND dl.source_line_id IS NULL"
            "   AND NOT EXISTS ("
            "       SELECT 1 FROM ont_fulfillment_links fl"
            "       WHERE fl.tenant_id = d.tenant_id"
            "         AND fl.from_line_key = ("
            "             'line:delivery:' || d.source_system || ':' || d.doc_no || ':'"
            "             || COALESCE(dl.source_line_no, dl.line_id::text)"
            "         )"
            "         AND fl.status IN ('confirmed_by_rule', 'confirmed_by_instance')"
            "   )"
            " ORDER BY d.doc_no, ln"
        ),
        {"t": tenant_id},
    ).all()

    matched: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    basis = f"{spec.matcher_kind}:{spec.strip_prefix or spec.pattern or 'exact'}"
    for dno, src, pid, bqty, ln in del_rows:
        if spec.source_system and str(src) != spec.source_system:
            continue
        transformed = _apply_transform(str(dno), spec)
        if not transformed:
            continue
        cands = by_doc_prod.get((transformed, int(pid)), [])
        from_key = doc_line_key("delivery", str(src), str(dno), str(ln))
        if len(cands) == 1:
            to_key = cands[0]
            fp = candidate_fingerprint("FULFILLS_ORDER_LINE", from_key, to_key, basis)
            if fp in rejected:
                continue
            matched.append(
                {
                    "link_key": f"{from_key}->{to_key}",
                    "source_kind": "delivery_line",
                    "from_line_key": from_key,
                    "to_order_line_key": to_key,
                    "sample": {
                        "delivery_doc_no": str(dno),
                        "line_no": str(ln),
                        "matched_order_line": to_key,
                        "base_qty": str(bqty),
                    },
                }
            )
        elif len(cands) > 1:
            conflicts.append(
                {
                    "delivery_doc_no": str(dno),
                    "line_no": str(ln),
                    "reason": f"订单 {transformed} 同一商品存在 {len(cands)} 行，需人工指定行",
                }
            )
    return matched, conflicts


def _eval_fee_rule(
    session: Session, tenant_id: str, spec: RuleSpec, rejected: set[str]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    settle_docs = {
        str(r[0]): str(r[1])
        for r in session.execute(
            text("SELECT doc_no, source_system FROM std_settlements WHERE tenant_id = :t"),
            {"t": tenant_id},
        ).all()
    }
    rows = session.execute(
        text(
            "SELECT f.source_system, f.doc_no, f.line_no, f.benefit_ref, f.amount_cents"
            " FROM std_fee_items f"
            " WHERE f.tenant_id = :t AND f.settlement_doc_no IS NULL"
            "   AND NOT EXISTS ("
            "       SELECT 1 FROM ont_fee_links fl"
            "       WHERE fl.tenant_id = f.tenant_id"
            "         AND fl.fee_doc_no = f.doc_no AND fl.fee_line_no = f.line_no"
            "         AND fl.target_type = 'settlement'"
            "         AND fl.status IN ('confirmed_by_rule', 'confirmed_by_instance')"
            "   )"
            " ORDER BY f.doc_no, f.line_no"
        ),
        {"t": tenant_id},
    ).all()
    matched: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    basis = f"{spec.matcher_kind}:{spec.strip_prefix or spec.pattern or 'exact'}"
    for src, fdoc, lno, bref, amt in rows:
        raw_ref = str(bref or fdoc)
        transformed = _apply_transform(raw_ref, spec)
        if not transformed or transformed not in settle_docs:
            continue
        from_key = fee_line_key(str(src), str(fdoc), str(lno))
        to_key = doc_key("settlement", settle_docs[transformed], transformed)
        fp = candidate_fingerprint("FEE_FOR_ENTITY", from_key, to_key, basis)
        if fp in rejected:
            continue
        matched.append(
            {
                "link_key": f"{from_key}->settlement:{transformed}",
                "fee_doc_no": str(fdoc),
                "fee_line_no": str(lno),
                "from_fee_key": from_key,
                "target_type": "settlement",
                "target_key": to_key,
                "target_ref": transformed,
                "sample": {
                    "fee_doc_no": str(fdoc),
                    "line_no": str(lno),
                    "ref": raw_ref,
                    "settlement_doc_no": transformed,
                    "amount_cents": int(amt),
                },
            }
        )
    return matched, conflicts


def _eval_receipt_rule(
    session: Session, tenant_id: str, spec: RuleSpec, rejected: set[str]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    settle_rows = session.execute(
        text(
            "SELECT s.doc_no, s.source_system,"
            "       COALESCE(SUM(sl.amount_cents), 0) AS total_cents"
            " FROM std_settlements s"
            " LEFT JOIN std_settlement_lines sl"
            "   ON sl.tenant_id = s.tenant_id AND sl.doc_no = s.doc_no"
            " WHERE s.tenant_id = :t"
            " GROUP BY s.doc_no, s.source_system"
        ),
        {"t": tenant_id},
    ).all()
    settle_map = {str(r[0]): (str(r[1]), int(r[2] or 0)) for r in settle_rows}

    receipts = session.execute(
        text(
            "SELECT source_system, doc_no, amount_cents"
            " FROM std_bank_receipts b"
            " WHERE b.tenant_id = :t AND b.settlement_doc_no IS NULL"
            "   AND NOT EXISTS ("
            "       SELECT 1 FROM ont_receipt_links rl"
            "       WHERE rl.tenant_id = b.tenant_id AND rl.receipt_doc_no = b.doc_no"
            "         AND rl.status IN ('confirmed_by_rule', 'confirmed_by_instance')"
            "   )"
            " ORDER BY b.doc_no"
        ),
        {"t": tenant_id},
    ).all()
    matched: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    basis = f"{spec.matcher_kind}:{spec.strip_prefix or spec.pattern or 'exact'}"
    for src, rdoc, ramt in receipts:
        transformed = _apply_transform(str(rdoc), spec)
        if not transformed or transformed not in settle_map:
            continue
        ssrc, samt = settle_map[transformed]
        from_key = receipt_key(str(src), str(rdoc))
        to_key = doc_key("settlement", ssrc, transformed)
        if abs(int(ramt) - samt) > spec.tolerance_cents:
            conflicts.append(
                {
                    "receipt_doc_no": str(rdoc),
                    "receipt_cents": int(ramt),
                    "settlement_doc_no": transformed,
                    "settlement_cents": samt,
                    "reason": "回单金额与结算金额差额超出容差，可能需一笔拆核多单",
                }
            )
            continue
        fp = candidate_fingerprint("PAID_BY_RECEIPT", from_key, to_key, basis)
        if fp in rejected:
            continue
        matched.append(
            {
                "link_key": f"{from_key}->{to_key}",
                "receipt_doc_no": str(rdoc),
                "from_receipt_key": from_key,
                "target_doc_type": "settlement",
                "target_doc_no": transformed,
                "target_doc_key": to_key,
                "allocated_cents": int(ramt),
                "sample": {
                    "receipt_doc_no": str(rdoc),
                    "settlement_doc_no": transformed,
                    "amount_cents": int(ramt),
                },
            }
        )
    return matched, conflicts


def _eval_party_rule(
    session: Session, tenant_id: str, spec: RuleSpec, rejected: set[str]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if not spec.party_key:
        raise ValueError("PARTY_OF 规则必须指定 party_key")
    subj_type = spec.subject_type or (
        "supplier_text" if spec.matcher_kind == "supplier_party" else "counterparty_text"
    )
    if subj_type == "supplier_text":
        rows = session.scalars(
            text(
                "SELECT DISTINCT supplier_name FROM std_purchase_orders po"
                " WHERE po.tenant_id = :t"
                "   AND NOT EXISTS ("
                "       SELECT 1 FROM ont_party_links pl"
                "       WHERE pl.tenant_id = po.tenant_id"
                "         AND pl.subject_type = 'supplier_text'"
                "         AND pl.subject_key = po.supplier_name"
                "         AND pl.status IN ('confirmed_by_rule', 'confirmed_by_instance')"
                "   )"
            ),
            {"t": tenant_id},
        ).all()
    else:
        rows = session.scalars(
            text(
                "SELECT DISTINCT counterparty FROM std_settlements s"
                " WHERE s.tenant_id = :t"
                "   AND NOT EXISTS ("
                "       SELECT 1 FROM ont_party_links pl"
                "       WHERE pl.tenant_id = s.tenant_id"
                "         AND pl.subject_type = 'counterparty_text'"
                "         AND pl.subject_key = s.counterparty"
                "         AND pl.status IN ('confirmed_by_rule', 'confirmed_by_instance')"
                "   )"
            ),
            {"t": tenant_id},
        ).all()

    matched: list[dict[str, Any]] = []
    if spec.pattern:
        validate_safe_regex(spec.pattern)
    basis = f"{spec.matcher_kind}:{spec.match_text or spec.pattern or ''}"
    for raw_name in rows:
        name = str(raw_name)
        if not (
            (spec.match_text and name == spec.match_text)
            or (spec.pattern and re.search(spec.pattern, name))
        ):
            continue
        fp = candidate_fingerprint("PARTY_OF", f"{subj_type}:{name}", spec.party_key, basis)
        if fp in rejected:
            continue
        matched.append(
            {
                "link_key": f"party:{subj_type}:{name}->{spec.party_key}",
                "subject_type": subj_type,
                "subject_key": name,
                "party_key": spec.party_key,
                "sample": {
                    "subject_type": subj_type,
                    "raw_text": name,
                    "party_key": spec.party_key,
                },
            }
        )
    return matched, []


def preview_rule(
    session: Session,
    tenant_id: str,
    rule_spec: RuleSpec | dict[str, Any],
    *,
    role: str,
    sample_size: int = 10,
) -> RulePreview:
    """只读预览一条规则：返回命中总条数、5-10 条真实样本与冲突/例外样本。"""
    _require_staff(role, "preview-rule")
    spec = rule_spec if isinstance(rule_spec, RuleSpec) else RuleSpec.model_validate(rule_spec)
    rejected = _load_rejected(session, tenant_id)

    if spec.link_type == "SETTLES_DOCUMENT":
        matched, conflicts = _eval_settlements_rule(session, tenant_id, spec, rejected)
    elif spec.link_type == "FULFILLS_ORDER_LINE":
        matched, conflicts = _eval_fulfillment_rule(session, tenant_id, spec, rejected)
    elif spec.link_type == "FEE_FOR_ENTITY":
        matched, conflicts = _eval_fee_rule(session, tenant_id, spec, rejected)
    elif spec.link_type == "PAID_BY_RECEIPT":
        matched, conflicts = _eval_receipt_rule(session, tenant_id, spec, rejected)
    elif spec.link_type == "PARTY_OF":
        matched, conflicts = _eval_party_rule(session, tenant_id, spec, rejected)
    else:
        matched, conflicts = [], []

    samples = [m["sample"] for m in matched[:sample_size]]
    clean_links = [{k: v for k, v in m.items() if k != "sample"} for m in matched]
    return RulePreview(
        rule_spec=spec.model_dump(),
        matched_count=len(matched),
        conflict_count=len(conflicts),
        samples=samples,
        conflicts=conflicts[:sample_size],
        matched_links=clean_links,
    )


def confirm_rule(
    session: Session,
    log_path: Path,
    tenant_id: str,
    rule_id: str | None,
    rule_spec: RuleSpec | dict[str, Any],
    *,
    role: str,
    actor: str,
    evidence: str,
) -> RuleConfirmResult:
    """确认规则并批量生成 confirmed_by_rule 关系（单向追加 events.jsonl 并投影）。"""
    _require_staff(role, "confirm-rule")
    clean_actor = actor.strip()
    clean_evidence = evidence.strip()
    if not clean_actor:
        raise ValueError("确认规则必须提供非空操作人（--by）")
    if not clean_evidence:
        raise ValueError("确认规则必须提供明确业务依据（--evidence）")
    preview = preview_rule(session, tenant_id, rule_spec, role=role)
    if preview.matched_count == 0:
        raise ValueError("规则未命中任何待确认关系，已阻止空确认")
    resolved_rule_id = (rule_id or "").strip() or derive_rule_id(preview.rule_spec)
    max_ver = session.scalar(
        text(
            "SELECT COALESCE(MAX(rule_version), 0) FROM ont_link_rules"
            " WHERE tenant_id = :t AND rule_id = :rid"
        ),
        {"t": tenant_id, "rid": resolved_rule_id},
    )
    next_ver = int(max_ver or 0) + 1
    spec_dict = preview.rule_spec
    ev = OntologyEvent(
        tenant_id=tenant_id,
        event_type="CONFIRM_LINK_RULE",
        actor=clean_actor,
        evidence_ref=clean_evidence,
        payload={
            "rule_id": resolved_rule_id,
            "rule_version": next_ver,
            "link_type": spec_dict["link_type"],
            "matcher_kind": spec_dict["matcher_kind"],
            "rule_spec": spec_dict,
            "links": preview.matched_links,
        },
    )
    record_and_apply(session, log_path, ev)
    return RuleConfirmResult(
        rule_id=resolved_rule_id,
        rule_version=next_ver,
        link_type=spec_dict["link_type"],
        confirmed_count=preview.matched_count,
        conflict_count=preview.conflict_count,
    )


def revoke_rule(
    session: Session,
    log_path: Path,
    tenant_id: str,
    rule_id: str,
    *,
    role: str,
    actor: str,
    reason: str,
    rule_version: int | None = None,
) -> int:
    """按规则版本号精确级联撤销 confirmed_by_rule 关系，绝不伤及人工确认。"""
    _require_staff(role, "revoke-rule")
    link_type = session.scalar(
        text(
            "SELECT link_type FROM ont_link_rules"
            " WHERE tenant_id = :t AND rule_id = :rid"
            "   AND (CAST(:rv AS integer) IS NULL OR rule_version = CAST(:rv AS integer))"
            " ORDER BY rule_version DESC LIMIT 1"
        ),
        {"t": tenant_id, "rid": rule_id, "rv": rule_version},
    )
    if link_type is None:
        raise ValueError(f"未找到规则 {rule_id}")
    table = {
        "FULFILLS_ORDER_LINE": "ont_fulfillment_links",
        "SETTLES_DOCUMENT": "ont_settlement_links",
        "FEE_FOR_ENTITY": "ont_fee_links",
        "PAID_BY_RECEIPT": "ont_receipt_links",
        "PARTY_OF": "ont_party_links",
        "EXTERNAL_ID_OF": "ont_external_id_links",
    }[str(link_type)]
    revoked_cnt = int(
        session.scalar(
            text(
                f"SELECT COUNT(*) FROM {table}"
                " WHERE tenant_id = :t AND rule_id = :rid"
                "   AND (CAST(:rv AS integer) IS NULL OR rule_version = CAST(:rv AS integer))"
                "   AND status = 'confirmed_by_rule'"
            ),
            {"t": tenant_id, "rid": rule_id, "rv": rule_version},
        )
        or 0
    )
    ev = OntologyEvent(
        tenant_id=tenant_id,
        event_type="REVOKE_LINK_RULE",
        actor=actor,
        evidence_ref=reason,
        payload={
            "rule_id": rule_id,
            "rule_version": rule_version,
            "link_type": str(link_type),
            "reason": reason,
        },
    )
    record_and_apply(session, log_path, ev)
    return revoked_cnt


def confirm_instance(
    session: Session,
    log_path: Path,
    tenant_id: str,
    link_type: LinkType,
    payload: dict[str, Any],
    *,
    role: str,
    actor: str,
    evidence: str,
) -> str:
    """人工实例级确认单条例外关系；PARTY_OF 文本回填同步写入主体别名。"""
    _require_staff(role, "confirm")
    row = dict(payload)
    if link_type == "SETTLES_DOCUMENT":
        row.setdefault(
            "link_key",
            f"{row['from_line_key']}->{row['to_doc_key']}",
        )
    elif link_type == "FULFILLS_ORDER_LINE":
        row.setdefault("link_key", f"{row['from_line_key']}->{row['to_order_line_key']}")
    elif link_type == "FEE_FOR_ENTITY":
        row.setdefault(
            "link_key",
            f"{row['from_fee_key']}->{row['target_type']}:{row['target_ref']}",
        )
    elif link_type == "PAID_BY_RECEIPT":
        row.setdefault(
            "link_key",
            f"{row['from_receipt_key']}->{row['target_doc_key']}",
        )
    elif link_type == "PARTY_OF":
        row.setdefault(
            "link_key",
            f"party:{row['subject_type']}:{row['subject_key']}->{row['party_key']}",
        )
    elif link_type == "EXTERNAL_ID_OF":
        row.setdefault(
            "link_key",
            f"ext:{row['entity_type']}:{row['external_system']}:{row['external_id']}",
        )

    ev = OntologyEvent(
        tenant_id=tenant_id,
        event_type="CONFIRM_LINK_INSTANCE",
        actor=actor,
        evidence_ref=evidence,
        payload={"link_type": link_type, **row},
    )
    record_and_apply(session, log_path, ev)

    if link_type == "PARTY_OF" and row.get("subject_type") in (
        "supplier_text",
        "counterparty_text",
    ):
        record_and_apply(
            session,
            log_path,
            OntologyEvent(
                tenant_id=tenant_id,
                event_type="UPSERT_ALIAS",
                actor=actor,
                evidence_ref=evidence,
                payload={
                    "entity_type": "party",
                    "entity_key": str(row["party_key"]),
                    "alias_text": str(row["subject_key"]),
                    "scope": "company",
                },
            ),
        )
    return str(row["link_key"])


def reject_candidate(
    session: Session,
    log_path: Path,
    tenant_id: str,
    link_type: str,
    from_natural_key: str,
    to_natural_key: str,
    match_basis: str,
    *,
    role: str,
    actor: str,
    reason: str,
) -> str:
    """记录拒绝指纹，确保后续重导或 discover 不再重复弹出同一候选。"""
    _require_staff(role, "reject")
    fp = candidate_fingerprint(link_type, from_natural_key, to_natural_key, match_basis)
    record_and_apply(
        session,
        log_path,
        OntologyEvent(
            tenant_id=tenant_id,
            event_type="REJECT_CANDIDATE",
            actor=actor,
            evidence_ref=reason,
            payload={
                "fingerprint": fp,
                "link_type": link_type,
                "from_natural_key": from_natural_key,
                "to_natural_key": to_natural_key,
                "match_basis": match_basis,
                "reason": reason,
            },
        ),
    )
    return fp


def _discover_links(
    session: Session, tenant_id: str, rejected: set[str], limit: int
) -> tuple[list[RuleCandidate], list[InstanceException]]:
    rule_cands: list[RuleCandidate] = []
    exceptions: list[InstanceException] = []

    # 1. 聚类 std_settlement_lines 前缀/精确匹配规则
    deliveries = {
        str(r[0]): str(r[1])
        for r in session.execute(
            text("SELECT doc_no, source_system FROM std_deliveries WHERE tenant_id = :t"),
            {"t": tenant_id},
        ).all()
    }
    orders = {
        str(r[0]): str(r[1])
        for r in session.execute(
            text("SELECT doc_no, source_system FROM std_sales_orders WHERE tenant_id = :t"),
            {"t": tenant_id},
        ).all()
    }
    unlinked_sl = session.execute(
        text(
            "SELECT s.source_system, sl.doc_no, sl.line_no, sl.source_doc_no, sl.amount_cents"
            " FROM std_settlement_lines sl"
            " JOIN std_settlements s ON s.tenant_id = sl.tenant_id AND s.doc_no = sl.doc_no"
            " WHERE sl.tenant_id = :t"
            "   AND NOT EXISTS ("
            "       SELECT 1 FROM ont_settlement_links ol"
            "       WHERE ol.tenant_id = sl.tenant_id"
            "         AND ol.from_line_key = ("
            "             'line:settlement:' || s.source_system || ':' || sl.doc_no"
            "             || ':' || sl.line_no"
            "         )"
            "         AND ol.status IN ('confirmed_by_rule', 'confirmed_by_instance')"
            "   )"
            " ORDER BY sl.doc_no, sl.line_no"
        ),
        {"t": tenant_id},
    ).all()
    prefix_counts: dict[tuple[str, str], int] = defaultdict(int)
    exact_hits = 0
    for _src, _sdoc, _lno, ref_doc, _amt in unlinked_sl:
        rstr = str(ref_doc)
        if rstr in deliveries:
            exact_hits += 1
            continue
        pref = _extract_prefix(rstr)
        if pref:
            stripped = rstr[len(pref) :]
            if stripped in deliveries:
                prefix_counts[(pref, "delivery")] += 1
            elif stripped in orders:
                prefix_counts[(pref, "sales_order")] += 1

    if exact_hits > 0:
        spec = RuleSpec(
            link_type="SETTLES_DOCUMENT",
            matcher_kind="exact_doc_no",
            target_doc_type="delivery",
        )
        pv = preview_rule(session, tenant_id, spec, role="admin", sample_size=10)
        if pv.matched_count > 0:
            rule_cands.append(
                RuleCandidate(
                    link_type="SETTLES_DOCUMENT",
                    title=f"{pv.matched_count} 条结算行单号直接命中出库单",
                    rule_spec=pv.rule_spec,
                    matched_count=pv.matched_count,
                    conflict_count=pv.conflict_count,
                    samples=pv.samples,
                    suggested_rule_id=derive_rule_id(pv.rule_spec),
                )
            )
    for (pref, dtype), _cnt in sorted(prefix_counts.items()):
        target_dtype: Literal["delivery", "sales_order", "return", "settlement", "fee"] = (
            "sales_order" if dtype == "sales_order" else "delivery"
        )
        spec = RuleSpec(
            link_type="SETTLES_DOCUMENT",
            matcher_kind="prefix_strip",
            strip_prefix=pref,
            target_doc_type=target_dtype,
        )
        pv = preview_rule(session, tenant_id, spec, role="admin", sample_size=10)
        if pv.matched_count > 0:
            rule_cands.append(
                RuleCandidate(
                    link_type="SETTLES_DOCUMENT",
                    title=f"{pv.matched_count} 条结算单号去掉 '{pref}' 前缀唯一命中{dtype}",
                    rule_spec=pv.rule_spec,
                    matched_count=pv.matched_count,
                    conflict_count=pv.conflict_count,
                    samples=pv.samples,
                    suggested_rule_id=derive_rule_id(pv.rule_spec),
                )
            )

    # 2. 检查无源出库行与销售订单行映射
    del_prefixes: set[str] = set()
    unlinked_dl = session.execute(
        text(
            "SELECT d.doc_no, d.source_system, COALESCE(dl.source_line_no, dl.line_id::text)"
            " FROM std_delivery_lines dl"
            " JOIN std_deliveries d ON d.delivery_id = dl.delivery_id"
            " WHERE d.tenant_id = :t AND dl.source_line_id IS NULL"
            "   AND NOT EXISTS ("
            "       SELECT 1 FROM ont_fulfillment_links fl"
            "       WHERE fl.tenant_id = d.tenant_id"
            "         AND fl.from_line_key = ("
            "             'line:delivery:' || d.source_system || ':' || d.doc_no || ':'"
            "             || COALESCE(dl.source_line_no, dl.line_id::text)"
            "         )"
            "         AND fl.status IN ('confirmed_by_rule', 'confirmed_by_instance')"
            "   )"
        ),
        {"t": tenant_id},
    ).all()
    if unlinked_dl:
        for dno, _src, _ln in unlinked_dl:
            p = _extract_prefix(str(dno))
            if p and str(dno)[len(p) :] in orders:
                del_prefixes.add(p)
        if any(str(d[0]) in orders for d in unlinked_dl):
            pv = preview_rule(
                session,
                tenant_id,
                RuleSpec(link_type="FULFILLS_ORDER_LINE", matcher_kind="exact_doc_no"),
                role="admin",
                sample_size=10,
            )
            if pv.matched_count > 0:
                rule_cands.append(
                    RuleCandidate(
                        link_type="FULFILLS_ORDER_LINE",
                        title=f"{pv.matched_count} 条出库行按同单号+商品唯一命中销售订单行",
                        rule_spec=pv.rule_spec,
                        matched_count=pv.matched_count,
                        conflict_count=pv.conflict_count,
                        samples=pv.samples,
                        suggested_rule_id=derive_rule_id(pv.rule_spec),
                    )
                )
        for p in sorted(del_prefixes):
            pv = preview_rule(
                session,
                tenant_id,
                RuleSpec(
                    link_type="FULFILLS_ORDER_LINE", matcher_kind="prefix_strip", strip_prefix=p
                ),
                role="admin",
                sample_size=10,
            )
            if pv.matched_count > 0:
                rule_cands.append(
                    RuleCandidate(
                        link_type="FULFILLS_ORDER_LINE",
                        title=f"{pv.matched_count} 条出库行去掉 '{p}' 前缀+商品唯一命中订单行",
                        rule_spec=pv.rule_spec,
                        matched_count=pv.matched_count,
                        conflict_count=pv.conflict_count,
                        samples=pv.samples,
                        suggested_rule_id=derive_rule_id(pv.rule_spec),
                    )
                )

    # 3. 银行回单与未核结算单：金额一致走规则，一笔拆多单或差额进例外
    receipts = session.execute(
        text(
            "SELECT b.source_system, b.doc_no, b.amount_cents"
            " FROM std_bank_receipts b"
            " WHERE b.tenant_id = :t AND b.settlement_doc_no IS NULL"
            "   AND NOT EXISTS ("
            "       SELECT 1 FROM ont_receipt_links rl"
            "       WHERE rl.tenant_id = b.tenant_id AND rl.receipt_doc_no = b.doc_no"
            "         AND rl.status IN ('confirmed_by_rule', 'confirmed_by_instance')"
            "   )"
            " ORDER BY b.doc_no"
        ),
        {"t": tenant_id},
    ).all()
    settle_totals = session.execute(
        text(
            "SELECT s.source_system, s.doc_no, COALESCE(SUM(sl.amount_cents), 0) AS amt"
            " FROM std_settlements s"
            " LEFT JOIN std_settlement_lines sl"
            "   ON sl.tenant_id = s.tenant_id AND sl.doc_no = s.doc_no"
            " WHERE s.tenant_id = :t"
            " GROUP BY s.source_system, s.doc_no"
        ),
        {"t": tenant_id},
    ).all()
    for rsrc, rdoc, ramt in receipts:
        if len(exceptions) >= limit:
            break
        frk = receipt_key(str(rsrc), str(rdoc))
        for ssrc, sdoc, samt in settle_totals:
            if len(exceptions) >= limit:
                break
            if int(samt or 0) <= 0:
                continue
            tok = doc_key("settlement", str(ssrc), str(sdoc))
            basis = "receipt_split_or_diff"
            fp = candidate_fingerprint("PAID_BY_RECEIPT", frk, tok, basis)
            if fp in rejected:
                continue
            exceptions.append(
                InstanceException(
                    link_type="PAID_BY_RECEIPT",
                    reason=(
                        "金额精确一致可单笔确认"
                        if int(ramt) == int(samt)
                        else f"回单 {int(ramt)} 分与结算 {int(samt)} 分不等，需确认分摊拆核"
                    ),
                    from_natural_key=frk,
                    to_natural_key=tok,
                    match_basis=basis,
                    fingerprint=fp,
                    suggested_payload={
                        "receipt_doc_no": str(rdoc),
                        "from_receipt_key": frk,
                        "target_doc_type": "settlement",
                        "target_doc_no": str(sdoc),
                        "target_doc_key": tok,
                        "allocated_cents": min(int(ramt), int(samt)),
                    },
                    display={
                        "receipt_doc_no": str(rdoc),
                        "receipt_cents": int(ramt),
                        "settlement_doc_no": str(sdoc),
                        "settlement_cents": int(samt),
                    },
                )
            )
    return rule_cands, exceptions[:limit]


def _discover_parties(
    session: Session, tenant_id: str, rejected: set[str], limit: int
) -> list[dict[str, Any]]:
    unmapped: list[dict[str, Any]] = []
    known_parties = session.execute(
        text(
            "SELECT party_key, name FROM ont_parties WHERE tenant_id = :t AND status = 'confirmed'"
        ),
        {"t": tenant_id},
    ).all()
    by_name = {str(n): str(pk) for pk, n in known_parties}
    alias_rows = session.execute(
        text(
            "SELECT alias_text, entity_key FROM ont_entity_aliases"
            " WHERE tenant_id = :t AND entity_type = 'party' AND status = 'confirmed'"
        ),
        {"t": tenant_id},
    ).all()
    for al, ek in alias_rows:
        by_name.setdefault(str(al), str(ek))

    for sql, stype in (
        (
            "SELECT DISTINCT supplier_name FROM std_purchase_orders po"
            " WHERE po.tenant_id = :t"
            "   AND NOT EXISTS ("
            "       SELECT 1 FROM ont_party_links pl"
            "       WHERE pl.tenant_id = po.tenant_id AND pl.subject_type = 'supplier_text'"
            "         AND pl.subject_key = po.supplier_name"
            "         AND pl.status IN ('confirmed_by_rule', 'confirmed_by_instance')"
            "   ) ORDER BY supplier_name",
            "supplier_text",
        ),
        (
            "SELECT DISTINCT counterparty FROM std_settlements s"
            " WHERE s.tenant_id = :t"
            "   AND NOT EXISTS ("
            "       SELECT 1 FROM ont_party_links pl"
            "       WHERE pl.tenant_id = s.tenant_id AND pl.subject_type = 'counterparty_text'"
            "         AND pl.subject_key = s.counterparty"
            "         AND pl.status IN ('confirmed_by_rule', 'confirmed_by_instance')"
            "   ) ORDER BY counterparty",
            "counterparty_text",
        ),
    ):
        for raw in session.scalars(text(sql), {"t": tenant_id}).all():
            name = str(raw)
            suggested_pk = by_name.get(name)
            fp = candidate_fingerprint(
                "PARTY_OF", f"{stype}:{name}", suggested_pk or "__UNMAPPED__", "text_backfill"
            )
            if fp in rejected:
                continue
            unmapped.append(
                {
                    "subject_type": stype,
                    "raw_text": name,
                    "suggested_party_key": suggested_pk,
                    "fingerprint": fp,
                }
            )
            if len(unmapped) >= limit:
                return unmapped
    return unmapped


def _discover_merges(
    session: Session, tenant_id: str, rejected: set[str], limit: int
) -> list[dict[str, Any]]:
    rows = session.execute(
        text(
            "SELECT a.natural_key AS nk1, a.name AS n1, b.natural_key AS nk2, b.name AS n2,"
            "       similarity(a.name, b.name) AS sim"
            " FROM v_canonical_customers a"
            " JOIN v_canonical_customers b"
            "   ON a.tenant_id = b.tenant_id AND a.natural_key < b.natural_key"
            " WHERE a.tenant_id = :t"
            "   AND a.canonical_key <> b.canonical_key"
            "   AND (a.name = b.name OR similarity(a.name, b.name) >= 0.5)"
            " ORDER BY sim DESC, a.natural_key LIMIT :lim"
        ),
        {"t": tenant_id, "lim": limit * 2},
    ).mappings().all()
    out: list[dict[str, Any]] = []
    for r in rows:
        fp = candidate_fingerprint("MERGE_ENTITY", str(r["nk1"]), str(r["nk2"]), "name_similarity")
        if fp in rejected:
            continue
        out.append(
            {
                "member_1": str(r["nk1"]),
                "name_1": str(r["n1"]),
                "member_2": str(r["nk2"]),
                "name_2": str(r["n2"]),
                "similarity": float(r["sim"]),
                "fingerprint": fp,
            }
        )
        if len(out) >= limit:
            break
    return out


_QUARANTINE_PREVIEW_KEYS = (
    "doc_no",
    "line_no",
    "sku",
    "source_sku",
    "trade_unit",
    "trade_qty",
    "base_unit",
    "base_qty",
    "business_date",
)


def _discover_quarantine(session: Session, tenant_id: str, limit: int) -> list[dict[str, Any]]:
    rows = session.execute(
        text(
            "SELECT reason_code, COUNT(*) AS row_count,"
            "       COALESCE(SUM(affected_amount_cents), 0) AS amount_cents"
            " FROM ingest_quarantine_rows"
            " WHERE tenant_id = :t AND status = 'pending'"
            " GROUP BY reason_code ORDER BY row_count DESC LIMIT :lim"
        ),
        {"t": tenant_id, "lim": limit},
    ).mappings().all()
    out: list[dict[str, Any]] = []
    for r in rows:
        rcode = str(r["reason_code"])
        detail_rows = session.execute(
            text(
                "SELECT quarantine_id, table_name, natural_doc_key, source_system,"
                "       reason_detail, affected_amount_cents, raw_payload"
                " FROM ingest_quarantine_rows"
                " WHERE tenant_id = :t AND status = 'pending' AND reason_code = :rc"
                " ORDER BY quarantine_id LIMIT :lim"
            ),
            {"t": tenant_id, "rc": rcode, "lim": limit},
        ).mappings().all()
        sample_rows = []
        for dr in detail_rows:
            payload = dict(dr["raw_payload"] or {})
            preview = {
                k: payload[k]
                for k in _QUARANTINE_PREVIEW_KEYS
                if k in payload and payload[k] not in (None, "")
            }
            sample_rows.append(
                {
                    "quarantine_id": int(dr["quarantine_id"]),
                    "table_name": str(dr["table_name"]),
                    "natural_doc_key": str(dr["natural_doc_key"]),
                    "source_system": str(dr["source_system"]),
                    "reason_code": rcode,
                    "reason_detail": str(dr["reason_detail"]),
                    "affected_amount_cents": (
                        int(dr["affected_amount_cents"])
                        if dr["affected_amount_cents"] is not None
                        else None
                    ),
                    "raw_preview": preview,
                }
            )
        out.append(
            {
                "reason_code": rcode,
                "row_count": int(r["row_count"]),
                "amount_cents": int(r["amount_cents"]),
                "rows": sample_rows,
            }
        )
    return out


def discover_candidates(
    session: Session,
    tenant_id: str,
    *,
    role: str,
    focus: Literal["quarantine", "merges", "links", "parties"] | None = None,
    limit: int = 10,
) -> DiscoverReport:
    """扫描断点与可归纳模式，优先输出规则候选，再附少量实例例外（受拒绝指纹过滤）。"""
    _require_staff(role, "discover")
    rejected = _load_rejected(session, tenant_id)
    report = DiscoverReport(tenant_id=tenant_id, focus=focus)
    if focus in (None, "links"):
        rule_cands, inst_ex = _discover_links(session, tenant_id, rejected, limit)
        report.rule_candidates = rule_cands
        report.instance_exceptions = inst_ex
    if focus in (None, "parties"):
        report.unmapped_parties = _discover_parties(session, tenant_id, rejected, limit)
    if focus in (None, "merges"):
        report.merge_candidates = _discover_merges(session, tenant_id, rejected, limit)
    if focus in (None, "quarantine"):
        report.quarantine_summary = _discover_quarantine(session, tenant_id, limit)
    return report
