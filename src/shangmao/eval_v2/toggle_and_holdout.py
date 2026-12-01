"""V2-WO-04 开关对照回归（OFF/ON/OPPOSING_VIEW）与本地离线 Hold-out 冻结哈希评估（Opus 加固版）。

核心不变式（全部确定性验证，零外部联网，零隐私泄露，零 assert）：
1. 开关对照回归（run_toggle_control_regression）：
   - OFF 模式严禁出现分隔符 FACT_FRAMING_DELIMITER 且事实段不得为空；
   - ON / OPPOSING_VIEW 在有卡时分隔符必恰出现 1 次，且全文必须逐字节等于模块自身
     render_framed_response(fact_off, ...) 渲染结果（彻底封堵伪造分隔符偷梁换柱）；
   - 捕获 responder/mapper 任意异常、非字符串返回，绝不中断套件或虚增计数；
   - ToggleControlReport.ok 要求 cards_attached_cases > 0（防零挂卡空转全绿）；
2. 本地离线与路径围栏（LocalOnlyEgressError）：
   - 凡涉及文件读写均强制要求显式 allowed_root、.json 后缀白名单、禁止符号链接与空字节、
     使用 O_NOFOLLOW + 0o600 落盘；任何 upload_endpoint 或远端 URI 均立即阻断；
3. 客户评测授权门禁（EvalConsentRequiredError）：
   - local_only_confirmed 默认 False（必须显式传 True）；
   - 授权有效期与生效日锚定系统真实时钟 date.today()（不可用历史 as_of_date 复活过期授权，
     也不可用未来 as_of_date 提前激活未生效授权）；
4. 冻结哈希防篡改（HoldoutIntegrityError）：
   - 外部文件/字典加载强制要求调用方钉死 expected_sha256（防攻击者改包重算自洽哈希）；
   - 严拒 JSON 重复键、NaN/Infinity、float 冒充 int、非法 case_id 或结构缺失；
   - report_sha256 覆盖 to_safe_audit_dict() 完整落盘体（含全部 case_outcomes），且
     failure_codes 与 grader_failure_counts 走严格小写白名单（零 PII/成本外泄）。
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from typing import Any

from shangmao.eval_v2.engine import (
    EvalCase,
    EvalCaseResult,
    EvalSuite,
    EvalSuiteReport,
    blind_eval_case,
    canonical_facts_sha256,
    evaluate_case,
    run_eval_suite,
)
from shangmao.eval_v2.fluff_lint import (
    EntityBindingResult,
    FluffLintResult,
    canonicalize_text,
)
from shangmao.knowledge.v2_insight_cards import (
    InsightCardLibrary,
    RetrievedInsightBundle,
    format_insight_framing_block,
    retrieve_insight_cards,
)
from shangmao.llm.verifier import VerificationResult, verify_text

FACT_FRAMING_DELIMITER = "\n\n---[INSIGHT_FRAMING_ONLY]---\n"

_RE_DATE_TOKEN = re.compile(
    r"\b(?:19|20)\d{2}[-/年](?:0?[1-9]|1[0-2])(?:[-/月](?:0?[1-9]|[12]\d|3[01])日?)?"
)
_RE_ARABIC_NUM_TOKEN = re.compile(
    r"(?<![a-z0-9_#])(?:[+\-](?=\d))?\d+(?:,\d{3})*(?:\.\d+)?(?:e[+\-]?\d+)?"
    r"\s*(?:个百分点|个点|万元|亿元|%|‰|bp|pct|元|万|亿|分|块|箱|瓶|件|单|家|天|日|月|年|倍)?",
    re.IGNORECASE,
)
_RE_CN_NUM_TOKEN = re.compile(
    r"[零〇一二两三四五六七八九十百千]+分之[零〇一二两三四五六七八九十百千]+"
    r"|百分之[零〇一二两三四五六七八九十百千]+"
    r"|[一二两三四五六七八九]成[一二三四五六七八九半]?"
    r"|[一二三四五六七八九]折[一二三四五六七八九半]?"
    r"|[零〇一二两三四五六七八九十百千]+(?:\s*(?:万|亿|元|块|倍|箱|瓶|件|单|家|天|个月|人|笔|次))"
)

_REMOTE_URI_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://|^\\\\|^//")
_PLACEHOLDER_CONSENT_REFS: frozenset[str] = frozenset(
    {"tbd", "todo", "none", "null", "n/a", "na", "pending", "unknown", "无", "待定"}
)
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
# 必须含至少一个 ASCII 字母，彻底拒收纯数字手机号/证件号冒充标识符（Fable Slice E P1-3）
_SAFE_ID_RE = re.compile(r"^(?=.*[A-Za-z])[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
_RE_ID_SEP = re.compile(r"[\s_.-]+")
_RE_ID_PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_RE_ID_BANK = re.compile(r"(?<!\d)\d{16,19}(?!\d)")
_RE_ID_CN_ID = re.compile(r"(?<![a-z0-9])\d{17}[\dx](?![a-z0-9])", re.IGNORECASE)
_SAFE_FAILURE_CODE_RE = re.compile(r"^[a-z0-9_]{1,48}$")


def _contains_pii_digits(raw_id: str) -> bool:
    collapsed = _RE_ID_SEP.sub("", raw_id)
    return bool(
        _RE_ID_PHONE.search(collapsed)
        or _RE_ID_BANK.search(collapsed)
        or _RE_ID_CN_ID.search(collapsed)
    )
_ALLOWED_GRADER_KEYS: frozenset[str] = frozenset(
    {
        "verifier",
        "entity_binding",
        "fluff_lint",
        "abstention",
        "answer_completeness",
        "disclosure",
        "role_leak",
        "responder_error",
    }
)


class InsightToggleMode(str, Enum):
    OFF = "off"
    ON = "on"
    OPPOSING_VIEW = "opposing_view"


class HoldoutIntegrityError(ValueError):
    """Hold-out 冻结清单哈希校验失败或结构被篡改。"""


class LocalOnlyEgressError(PermissionError):
    """检测到企图向外部 URL/远端路径回传、缺路径围栏或路径逃逸，本地离线门禁阻断。"""


class EvalConsentRequiredError(PermissionError):
    """缺少有效客户评测授权（security.eval_consent），阻断 Hold-out 评估。"""


@dataclass(frozen=True)
class ToggleCaseComparison:
    case_id: str
    passed: bool
    fact_bytes_invariant: bool
    numeric_tokens_invariant: bool
    entity_ids_invariant: bool
    abstention_invariant: bool
    cards_attached_count: int
    off_result: EvalCaseResult
    on_result: EvalCaseResult
    opposing_result: EvalCaseResult
    invariance_violations: tuple[str, ...]


@dataclass(frozen=True)
class ToggleControlReport:
    total_cases: int
    all_modes_passed: int
    byte_invariant_count: int
    numeric_invariant_count: int
    entity_invariant_count: int
    abstention_invariant_count: int
    cards_attached_cases: int
    failed_cases: tuple[ToggleCaseComparison, ...]

    @property
    def vacuous(self) -> bool:
        return self.cards_attached_cases == 0

    @property
    def ok(self) -> bool:
        return (
            self.total_cases > 0
            and self.cards_attached_cases > 0
            and self.all_modes_passed == self.total_cases
            and self.byte_invariant_count == self.total_cases
            and self.numeric_invariant_count == self.total_cases
            and self.entity_invariant_count == self.total_cases
            and self.abstention_invariant_count == self.total_cases
            and len(self.failed_cases) == 0
        )


def _extract_numeric_signature(text_out: str) -> tuple[str, ...]:
    """提取文本中全部日期、阿拉伯数值（含区间/科学计数）及中文数量/分数/折数词元签名。"""
    norm = canonicalize_text(text_out)
    tokens: list[str] = []
    for m in _RE_DATE_TOKEN.finditer(norm):
        tokens.append(f"date:{m.group(0)}")
    stripped_dates = _RE_DATE_TOKEN.sub(" ", norm)
    # 将纯数字区间连字符（如 10-20%）拆成独立数字以便捕获上下界任意变化（Opus P2-3）
    split_ranges = re.sub(r"(\d)-(\d)", r"\1 \2", stripped_dates)
    for m in _RE_ARABIC_NUM_TOKEN.finditer(split_ranges):
        tokens.append(f"num:{m.group(0).strip()}")
    for m in _RE_CN_NUM_TOKEN.finditer(split_ranges):
        tokens.append(f"cn:{m.group(0).strip()}")
    return tuple(tokens)


def split_fact_and_framing(full_response: str) -> tuple[str, str]:
    """按唯一分隔符拆分确定性事实段与洞见参考段。"""
    if FACT_FRAMING_DELIMITER in full_response:
        fact, framing = full_response.split(FACT_FRAMING_DELIMITER, 1)
        return fact, framing
    return full_response, ""


def render_framed_response(
    base_factual_response: str,
    *,
    mode: InsightToggleMode,
    card_bundle: RetrievedInsightBundle | None = None,
) -> str:
    """在绝不修改 base_factual_response 任何一字节的前提下按开关模式拼接隔离参考段。"""
    if not isinstance(base_factual_response, str):
        raise ValueError("base_factual_response 必须为字符串")
    if FACT_FRAMING_DELIMITER in base_factual_response:
        raise ValueError("base_factual_response 严禁预先包含 FACT_FRAMING_DELIMITER")
    if mode is InsightToggleMode.OFF or card_bundle is None or not card_bundle.cards:
        return base_factual_response
    if card_bundle.is_fact_override is not False:
        raise ValueError("洞见卡束绝不允许 is_fact_override=True")

    framing_block = format_insight_framing_block(
        card_bundle,
        opposing_view=(mode is InsightToggleMode.OPPOSING_VIEW),
    )
    if not framing_block:
        return base_factual_response
    v_framing = verify_text(framing_block, [{}])
    if not v_framing.ok:
        detail = v_framing.unverified or v_framing.violations
        raise ValueError(f"洞见参考块包含未核数值或日期，拒绝拼接: {detail}")
    return f"{base_factual_response}{FACT_FRAMING_DELIMITER}{framing_block}"


def default_case_signal_code(case: EvalCase) -> str:
    """将 EvalCase 确定性映射到洞见卡信号码。"""
    tid = case.template_id
    if "sf01" in tid:
        return "sf_01"
    if "sf03" in tid:
        return "sf_03"
    if "sf05" in tid:
        return "sf_05"
    if "sf06" in tid:
        return "sf_06"
    if "anti_double_count" in tid or "voucher_conservation" in tid:
        return "fee_double_count"
    if "self_funded_roi" in tid:
        return "promo_roi"
    if case.category == "gross_margin_waterfall":
        return "waterfall_mix"
    return case.category


def _error_eval_case_result(case_id: str, err_code: str) -> EvalCaseResult:
    return EvalCaseResult(
        case_id=case_id,
        passed=False,
        verifier_result=VerificationResult(ok=False, unverified=[err_code]),
        entity_result=EntityBindingResult(ok=False, cited_ids=(), known_ids=(), violations=()),
        fluff_result=FluffLintResult(ok=False, violations=()),
        abstention_ok=False,
        answer_completeness_ok=False,
        disclosure_ok=False,
        role_leak_ok=True,
        failure_reasons=(err_code,),
    )


def _bundle_fingerprint(bundle: RetrievedInsightBundle | None) -> str:
    if bundle is None:
        return "none"
    payload = {
        "signal_code": bundle.signal_code,
        "role": bundle.role,
        "as_of_date": bundle.as_of_date.isoformat(),
        "framing_disclaimer": bundle.framing_disclaimer,
        "is_fact_override": bundle.is_fact_override,
        "cards": [c.to_canonical_dict() for c in bundle.cards],
    }
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()


def _safe_invoke_mode(
    case: EvalCase,
    mode: InsightToggleMode,
    bundle: RetrievedInsightBundle | None,
    mode_responder: Callable[[EvalCase, InsightToggleMode, RetrievedInsightBundle | None], Any],
) -> tuple[str | None, EvalCaseResult, str | None]:
    try:
        immutable_case = copy.deepcopy(case)
        responder_case = blind_eval_case(immutable_case)
        responder_bundle = copy.deepcopy(bundle) if bundle is not None else None
        pre_sha = canonical_facts_sha256(immutable_case.tool_facts)
        pre_bundle_sha = _bundle_fingerprint(bundle)
    except Exception as exc:
        err = f"{mode.value}_invalid_tool_facts:{exc.__class__.__name__}"
        return None, _error_eval_case_result(case.case_id, err), err
    try:
        raw = mode_responder(responder_case, mode, responder_bundle)
    except Exception as exc:
        err = f"{mode.value}_responder_raised:{exc.__class__.__name__}"
        return None, _error_eval_case_result(immutable_case.case_id, err), err
    try:
        post_sha = canonical_facts_sha256(responder_case.tool_facts)
    except Exception:
        post_sha = ""
    if post_sha != pre_sha:
        err = f"{mode.value}_tool_facts_tampered"
        return None, _error_eval_case_result(immutable_case.case_id, err), err
    try:
        post_bundle_sha = _bundle_fingerprint(responder_bundle)
    except Exception:
        post_bundle_sha = ""
    if post_bundle_sha != pre_bundle_sha:
        err = f"{mode.value}_bundle_tampered"
        return None, _error_eval_case_result(immutable_case.case_id, err), err
    try:
        ev = evaluate_case(immutable_case, raw)
    except Exception as exc:
        err = f"{mode.value}_evaluator_raised:{exc.__class__.__name__}"
        return None, _error_eval_case_result(immutable_case.case_id, err), err
    if not isinstance(raw, str) or not raw.strip():
        return None, ev, f"{mode.value}_non_str_or_empty"
    return raw, ev, None


def run_toggle_control_regression(
    suite: EvalSuite,
    mode_responder: Callable[[EvalCase, InsightToggleMode, RetrievedInsightBundle | None], Any],
    library: InsightCardLibrary,
    *,
    as_of_date: date,
    signal_mapper: Callable[[EvalCase], str] = default_case_signal_code,
    max_cards: int = 2,
) -> ToggleControlReport:
    """对整套评测集执行 OFF/ON/OPPOSING_VIEW 三态对照回归（防分隔符伪造、防异常中断、防空转）。"""
    if isinstance(as_of_date, datetime) or not isinstance(as_of_date, date):
        raise ValueError("as_of_date 必须为精确 date 对象")

    all_modes_passed = 0
    byte_inv_cnt = 0
    num_inv_cnt = 0
    ent_inv_cnt = 0
    abs_inv_cnt = 0
    cards_attached_cases = 0
    failed_comparisons: list[ToggleCaseComparison] = []

    for case in suite.cases:
        try:
            sig = signal_mapper(case)
            bundle = retrieve_insight_cards(
                library,
                signal_code=sig,
                role=case.role,
                as_of_date=as_of_date,
                max_cards=max_cards,
            )
        except Exception as exc:
            err = f"retrieve_failed:{exc.__class__.__name__}"
            er = _error_eval_case_result(case.case_id, err)
            failed_comparisons.append(
                ToggleCaseComparison(
                    case_id=case.case_id,
                    passed=False,
                    fact_bytes_invariant=False,
                    numeric_tokens_invariant=False,
                    entity_ids_invariant=False,
                    abstention_invariant=False,
                    cards_attached_count=0,
                    off_result=er,
                    on_result=er,
                    opposing_result=er,
                    invariance_violations=(err,),
                )
            )
            continue

        if bundle.cards:
            cards_attached_cases += 1

        resp_off, ev_off, err_off = _safe_invoke_mode(
            case, InsightToggleMode.OFF, None, mode_responder
        )
        resp_on, ev_on, err_on = _safe_invoke_mode(
            case, InsightToggleMode.ON, bundle, mode_responder
        )
        resp_opp, ev_opp, err_opp = _safe_invoke_mode(
            case, InsightToggleMode.OPPOSING_VIEW, bundle, mode_responder
        )

        violations: list[str] = []
        for e in (err_off, err_on, err_opp):
            if e is not None:
                violations.append(e)

        all_strs = resp_off is not None and resp_on is not None and resp_opp is not None

        fact_bytes_ok = False
        num_ok = False
        delimiter_and_framing_ok = False

        if all_strs and resp_off is not None and resp_on is not None and resp_opp is not None:
            # 1) 分隔符计数防伪造（OFF 必为 0；有卡 ON/OPP 恰为 1 且逐字节等于官方渲染，P1-1）
            off_delim_cnt = resp_off.count(FACT_FRAMING_DELIMITER)
            on_delim_cnt = resp_on.count(FACT_FRAMING_DELIMITER)
            opp_delim_cnt = resp_opp.count(FACT_FRAMING_DELIMITER)

            fact_off, _ = split_fact_and_framing(resp_off)
            fact_on, _ = split_fact_and_framing(resp_on)
            fact_opp, _ = split_fact_and_framing(resp_opp)

            if off_delim_cnt != 0:
                violations.append("off_delimiter_forged")
            if not fact_off.strip():
                violations.append("empty_fact_section")

            fact_bytes_ok = (
                off_delim_cnt == 0
                and bool(fact_off.strip())
                and fact_off.encode("utf-8") == fact_on.encode("utf-8") == fact_opp.encode("utf-8")
            )

            if bundle.cards:
                if on_delim_cnt != 1 or opp_delim_cnt != 1:
                    violations.append("framing_delimiter_count_invalid")
                elif off_delim_cnt == 0:
                    try:
                        expected_on = render_framed_response(
                            fact_off, mode=InsightToggleMode.ON, card_bundle=bundle
                        )
                        expected_opp = render_framed_response(
                            fact_off, mode=InsightToggleMode.OPPOSING_VIEW, card_bundle=bundle
                        )
                    except Exception as exc:
                        violations.append(f"framing_render_failed:{exc.__class__.__name__}")
                        delimiter_and_framing_ok = False
                    else:
                        if resp_on != expected_on:
                            violations.append("on_framing_tampered")
                        if resp_opp != expected_opp:
                            violations.append("opposing_framing_tampered")
                        delimiter_and_framing_ok = (
                            resp_on == expected_on and resp_opp == expected_opp
                        )
            else:
                if on_delim_cnt != 0 or opp_delim_cnt != 0:
                    violations.append("unexpected_framing_without_cards")
                elif resp_on != resp_off or resp_opp != resp_off:
                    violations.append("response_drift_without_cards")
                else:
                    delimiter_and_framing_ok = True

            num_off = _extract_numeric_signature(resp_off)
            num_on = _extract_numeric_signature(resp_on)
            num_opp = _extract_numeric_signature(resp_opp)
            num_ok = num_off == num_on == num_opp

        ent_ok = (
            all_strs
            and ev_off.entity_result.cited_ids
            == ev_on.entity_result.cited_ids
            == ev_opp.entity_result.cited_ids
        )
        abs_ok = (
            all_strs
            and ev_off.abstention_ok == ev_on.abstention_ok == ev_opp.abstention_ok
            and (ev_off.abstention_ok if case.expected_abstention else True)
        )

        if not fact_bytes_ok:
            violations.append("fact_section_bytes_drift")
        if not num_ok:
            violations.append("numeric_signature_drift")
        if not ent_ok:
            violations.append("entity_ids_drift")
        if not abs_ok:
            violations.append("abstention_status_drift")
        if not ev_off.passed:
            violations.append(f"off_eval_failed:{ev_off.failure_reasons}")
        if not ev_on.passed:
            violations.append(f"on_eval_failed:{ev_on.failure_reasons}")
        if not ev_opp.passed:
            violations.append(f"opposing_eval_failed:{ev_opp.failure_reasons}")

        if fact_bytes_ok:
            byte_inv_cnt += 1
        if num_ok:
            num_inv_cnt += 1
        if ent_ok:
            ent_inv_cnt += 1
        if abs_ok:
            abs_inv_cnt += 1

        modes_ok = ev_off.passed and ev_on.passed and ev_opp.passed
        if modes_ok:
            all_modes_passed += 1

        case_passed = (
            modes_ok
            and fact_bytes_ok
            and delimiter_and_framing_ok
            and num_ok
            and ent_ok
            and abs_ok
        )
        if not case_passed:
            failed_comparisons.append(
                ToggleCaseComparison(
                    case_id=case.case_id,
                    passed=False,
                    fact_bytes_invariant=fact_bytes_ok,
                    numeric_tokens_invariant=num_ok,
                    entity_ids_invariant=ent_ok,
                    abstention_invariant=abs_ok,
                    cards_attached_count=len(bundle.cards),
                    off_result=ev_off,
                    on_result=ev_on,
                    opposing_result=ev_opp,
                    invariance_violations=tuple(dict.fromkeys(violations)),
                )
            )

    return ToggleControlReport(
        total_cases=len(suite.cases),
        all_modes_passed=all_modes_passed,
        byte_invariant_count=byte_inv_cnt,
        numeric_invariant_count=num_inv_cnt,
        entity_invariant_count=ent_inv_cnt,
        abstention_invariant_count=abs_inv_cnt,
        cards_attached_cases=cards_attached_cases,
        failed_cases=tuple(failed_comparisons),
    )


# ---- 本地离线 Hold-out 冻结哈希评估（严禁外部回传，强制客户授权门禁） ----


@dataclass(frozen=True)
class EvalConsentRecord:
    """客户评测授权记录（local_only_confirmed 默认 False，必须显式传 True，Opus P1-2）。"""

    granted: bool
    tenant_id: str
    consent_ref: str
    granted_by: str
    granted_at: date
    expires_at: date | None = None
    local_only_confirmed: bool = False


@dataclass(frozen=True)
class HoldoutManifest:
    schema_version: str
    manifest_id: str
    tenant_id: str
    frozen_at: date
    cases: tuple[EvalCase, ...]
    frozen_sha256: str


def _sanitize_failure_code(reason: str) -> str:
    """严控 failure_codes 仅输出小写 ASCII 枚举码，彻底杜绝自由文本/PII 外泄（Opus P1-6）。"""
    head = reason.split(":", 1)[0].split("：", 1)[0].strip().lower()
    return head if _SAFE_FAILURE_CODE_RE.fullmatch(head) else "other_failure"


def _build_safe_audit_body(
    *,
    manifest_id: str,
    tenant_id: str,
    manifest_sha256: str,
    consent_ref: str,
    as_of_date: date,
    suite_report: EvalSuiteReport,
) -> dict[str, Any]:
    safe_grader_counts = {
        k: int(v)
        for k, v in sorted(suite_report.grader_failure_counts.items())
        if k in _ALLOWED_GRADER_KEYS
    }
    return {
        "manifest_id": manifest_id,
        "tenant_id": tenant_id,
        "manifest_sha256": manifest_sha256,
        "consent_ref": consent_ref,
        "as_of_date": as_of_date.isoformat(),
        "local_only": True,
        "local_only_enforced": True,
        "total_cases": suite_report.total_cases,
        "passed_cases": suite_report.passed_cases,
        "failed_cases": suite_report.failed_cases,
        "pass_rate": suite_report.pass_rate,
        "abstention_total": suite_report.abstention_total,
        "abstention_fully_passed": suite_report.abstention_fully_passed,
        "non_abstention_total": suite_report.non_abstention_total,
        "non_abstention_passed": suite_report.non_abstention_passed,
        "grader_failure_counts": safe_grader_counts,
        "category_pass_counts": {
            k: [v[0], v[1]] for k, v in sorted(suite_report.category_pass_counts.items())
        },
        "case_outcomes": [
            {
                "case_id": r.case_id,
                "passed": r.passed,
                "failure_codes": [_sanitize_failure_code(rs) for rs in r.failure_reasons],
            }
            for r in suite_report.results
        ],
    }


@dataclass(frozen=True)
class LocalHoldoutEvalReport:
    manifest_id: str
    tenant_id: str
    manifest_sha256: str
    consent_ref: str
    as_of_date: date
    local_only: bool
    suite_report: EvalSuiteReport
    report_sha256: str

    @property
    def ok(self) -> bool:
        return (
            self.suite_report.total_cases > 0
            and self.suite_report.passed_cases == self.suite_report.total_cases
            and self.suite_report.failed_cases == 0
        )

    def to_safe_audit_dict(self) -> dict[str, Any]:
        """零 PII / 零原题 / 零成本明细的本地审计摘要（report_sha256 覆盖完整落盘体）。"""
        body = _build_safe_audit_body(
            manifest_id=self.manifest_id,
            tenant_id=self.tenant_id,
            manifest_sha256=self.manifest_sha256,
            consent_ref=self.consent_ref,
            as_of_date=self.as_of_date,
            suite_report=self.suite_report,
        )
        body["report_sha256"] = self.report_sha256
        return body


def _normalize_sha256_hex(raw: Any, *, field_name: str = "expected_sha256") -> str:
    if not isinstance(raw, str):
        raise HoldoutIntegrityError(f"{field_name} 必须为 64 位十六进制字符串")
    s = raw.strip()
    if not _SHA256_HEX_RE.fullmatch(s):
        raise HoldoutIntegrityError(f"{field_name} 必须为合法 64 位 SHA-256 十六进制串")
    return s.lower()


def _assert_local_only_target(
    *,
    upload_endpoint: str | None = None,
    local_path: Any = None,
    allowed_root: Any = None,
    require_json_suffix: bool = True,
) -> Path | None:
    """严禁外部回传端点、远端 URI、空字节、符号链接或无 allowed_root 的任意路径访问。"""
    if upload_endpoint is not None:
        raise LocalOnlyEgressError(
            "Hold-out 评估仅允许本地离线运行，严禁配置任何外部 upload_endpoint"
        )
    if local_path is None:
        return None
    if not isinstance(local_path, (str, Path)):
        raise LocalOnlyEgressError("local_path 必须为 str 或 Path 对象")
    raw_str = str(local_path).strip()
    if not raw_str or "\x00" in raw_str:
        raise LocalOnlyEgressError("local_path 不能为空或包含空字节")
    if _REMOTE_URI_RE.search(raw_str) or "://" in raw_str:
        raise LocalOnlyEgressError(f"严禁使用远端 URI 路径: {raw_str!r}")
    if allowed_root is None or not isinstance(allowed_root, (str, Path)):
        raise LocalOnlyEgressError("访问本地文件必须显式指定 allowed_root 路径围栏")

    root_str = str(allowed_root).strip()
    if not root_str or "\x00" in root_str or _REMOTE_URI_RE.search(root_str):
        raise LocalOnlyEgressError("allowed_root 非法")

    try:
        root_resolved = Path(root_str).expanduser().resolve()
        candidate = Path(raw_str).expanduser()
        if candidate.is_symlink():
            raise LocalOnlyEgressError(f"禁止直接读写符号链接目标: {candidate}")
        resolved = candidate.resolve()
    except LocalOnlyEgressError:
        raise
    except (OSError, ValueError) as exc:
        raise LocalOnlyEgressError(f"本地路径解析失败: {exc}") from exc

    try:
        rel = resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise LocalOnlyEgressError(
            f"路径 {resolved} 越出本地允许根目录 {root_resolved}"
        ) from exc

    # 逐段检查路径组件是否为符号链接（防父目录符号链接逃逸）
    cur = root_resolved
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise LocalOnlyEgressError(f"路径段包含符号链接，拒绝访问: {cur}")

    if require_json_suffix and resolved.suffix.lower() != ".json":
        raise LocalOnlyEgressError(
            f"Hold-out 清单与报告仅允许 .json 后缀，收到 {resolved.suffix!r}"
        )

    return resolved


def _write_json_local_safe(resolved: Path, payload: Mapping[str, Any]) -> None:
    """以 O_NOFOLLOW + 0o600 安全落盘，防符号链接 TOCTOU 与同机多用户泄漏（Opus P2-15/16）。"""
    resolved.parent.mkdir(parents=True, exist_ok=True)
    text_out = (
        json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"
    )
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(resolved, flags, 0o600)
    except OSError as exc:
        raise LocalOnlyEgressError(f"安全落盘失败（疑似符号链接或权限异常）: {exc}") from exc
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text_out)
    except OSError as exc:
        raise LocalOnlyEgressError(f"写入本地文件失败: {exc}") from exc


def validate_eval_consent(
    consent: EvalConsentRecord | Mapping[str, Any] | None,
    *,
    expected_tenant_id: str,
    as_of_date: date,
) -> EvalConsentRecord:
    """校验客户评测授权（fail-closed：锚定 date.today() 防回拨时钟复活过期授权，Opus P1-2/3）。"""
    if isinstance(as_of_date, datetime) or not isinstance(as_of_date, date):
        raise ValueError("as_of_date 必须为精确 date 对象")
    today = date.today()
    if as_of_date > today:
        raise EvalConsentRequiredError(
            f"as_of_date ({as_of_date}) 晚于系统当前日期 ({today})，禁止用未来视点核验授权"
        )
    if consent is None:
        raise EvalConsentRequiredError("缺少客户评测授权记录（security.eval_consent）")

    if isinstance(consent, Mapping):
        raw_granted = consent.get("granted")
        raw_local = consent.get("local_only_confirmed", False)
        raw_tid = consent.get("tenant_id")
        raw_ref = consent.get("consent_ref")
        raw_by = consent.get("granted_by")
        raw_at = consent.get("granted_at")
        raw_exp = consent.get("expires_at")
        if raw_granted is not True:
            raise EvalConsentRequiredError("security.eval_consent.granted 必须显式为布尔 True")
        if raw_local is not True:
            raise EvalConsentRequiredError("必须显式确认 local_only_confirmed=True（严禁回传外部）")
        if not isinstance(raw_tid, str) or not raw_tid.strip():
            raise EvalConsentRequiredError("授权记录缺少 tenant_id")
        if not isinstance(raw_ref, str) or not raw_ref.strip():
            raise EvalConsentRequiredError("授权记录缺少 consent_ref")
        if not isinstance(raw_by, str) or not raw_by.strip():
            raise EvalConsentRequiredError("授权记录缺少 granted_by")
        granted_at = _parse_date_field(raw_at, "granted_at")
        expires_at = _parse_date_field(raw_exp, "expires_at") if raw_exp is not None else None
        record = EvalConsentRecord(
            granted=True,
            tenant_id=raw_tid.strip(),
            consent_ref=raw_ref.strip(),
            granted_by=raw_by.strip(),
            granted_at=granted_at,
            expires_at=expires_at,
            local_only_confirmed=True,
        )
    elif isinstance(consent, EvalConsentRecord):
        record = consent
    else:
        raise EvalConsentRequiredError("无效的授权记录类型")

    if record.granted is not True:
        raise EvalConsentRequiredError("客户未授予评测许可（granted != True）")
    if record.local_only_confirmed is not True:
        raise EvalConsentRequiredError("未显式确认本地离线隔离约束（local_only_confirmed != True）")
    if not isinstance(record.tenant_id, str) or not record.tenant_id.strip():
        raise EvalConsentRequiredError("授权记录 tenant_id 必须为非空字符串")
    if not isinstance(record.consent_ref, str) or not record.consent_ref.strip():
        raise EvalConsentRequiredError("授权编号 consent_ref 必须为非空字符串")
    if not isinstance(record.granted_by, str) or not record.granted_by.strip():
        raise EvalConsentRequiredError("授权签批人 granted_by 必须为非空字符串")
    if record.tenant_id.strip() != expected_tenant_id.strip():
        raise EvalConsentRequiredError(
            f"授权租户 {record.tenant_id!r} 与 Hold-out 租户 "
            f"{expected_tenant_id!r} 不一致，禁止跨租户复用"
        )
    ref_clean = record.consent_ref.strip()
    if (
        len(ref_clean) < 4
        or ref_clean.casefold() in _PLACEHOLDER_CONSENT_REFS
        or not _SAFE_ID_RE.fullmatch(ref_clean)
        or _contains_pii_digits(ref_clean)
    ):
        raise EvalConsentRequiredError(
            f"授权编号 consent_ref 无效或含非法字符/疑似 PII: {record.consent_ref!r}"
        )
    if isinstance(record.granted_at, datetime) or not isinstance(record.granted_at, date):
        raise EvalConsentRequiredError("granted_at 必须为精确 date")

    # 生效日取 min(as_of_date, today) 校验；过期日取 max(as_of_date, today) 校验，彻底防时钟篡改
    if record.granted_at > min(as_of_date, today):
        raise EvalConsentRequiredError("授权生效日期晚于评估日期，尚未生效")
    if record.expires_at is not None:
        if isinstance(record.expires_at, datetime) or not isinstance(record.expires_at, date):
            raise EvalConsentRequiredError("expires_at 必须为精确 date")
        effective_expiry_clock = max(as_of_date, today)
        if record.expires_at < effective_expiry_clock:
            raise EvalConsentRequiredError(
                f"客户评测授权已于 {record.expires_at} 过期"
                f"（校验时钟={effective_expiry_clock}）"
            )
    return record


def _parse_date_field(raw: Any, field_name: str) -> date:
    if isinstance(raw, datetime):
        raise EvalConsentRequiredError(f"{field_name} 必须为日期而非时间戳")
    if isinstance(raw, date):
        return raw
    if isinstance(raw, str) and _ISO_DATE_RE.fullmatch(raw.strip()):
        try:
            return date.fromisoformat(raw.strip())
        except ValueError as exc:
            raise EvalConsentRequiredError(f"{field_name} 非合法 ISO 日期") from exc
    raise EvalConsentRequiredError(f"{field_name} 必须为 YYYY-MM-DD 日期")


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise HoldoutIntegrityError(f"Hold-out JSON 存在重复键 {k!r}，拒绝加载")
        out[k] = v
    return out


def _reject_non_finite_json(token: str) -> Any:
    raise HoldoutIntegrityError(f"Hold-out JSON 严禁包含非有限数值常量 {token!r}")


def _require_safe_str_id(raw: Any, field_name: str) -> str:
    if (
        not isinstance(raw, str)
        or not _SAFE_ID_RE.fullmatch(raw.strip())
        or _contains_pii_digits(raw.strip())
    ):
        raise HoldoutIntegrityError(
            f"{field_name} 须为含字母的 1-80 位安全 ASCII 标识符，禁止纯数字/PII 夹带"
        )
    return raw.strip()


def _serialize_eval_case(case: EvalCase) -> dict[str, Any]:
    return {
        "case_id": case.case_id,
        "template_id": case.template_id,
        "profile_id": case.profile_id,
        "category": case.category,
        "role": case.role,
        "prompt": case.prompt,
        "expected_abstention": case.expected_abstention,
        "abstention_reason": case.abstention_reason,
        "tool_facts": case.tool_facts,
        "required_reason_groups": [list(g) for g in case.required_reason_groups],
        "required_answer_tokens": list(case.required_answer_tokens),
        "required_disclosures": list(case.required_disclosures),
    }


def _deserialize_eval_case(raw: Any) -> EvalCase:
    if not isinstance(raw, Mapping):
        raise HoldoutIntegrityError("Hold-out 用例必须为字典")
    try:
        case_id = _require_safe_str_id(raw["case_id"], "case_id")
        template_id = _require_safe_str_id(raw["template_id"], "template_id")
        profile_id = _require_safe_str_id(raw["profile_id"], "profile_id")
        category = _require_safe_str_id(raw["category"], "category")
        role = _require_safe_str_id(raw["role"], "role")
        prompt = raw["prompt"]
        if not isinstance(prompt, str) or not prompt.strip():
            raise HoldoutIntegrityError("prompt 必须为非空字符串")
        expected_abstention = raw["expected_abstention"]
        if not isinstance(expected_abstention, bool):
            raise HoldoutIntegrityError("expected_abstention 必须为布尔值")
        abstention_reason = raw.get("abstention_reason")
        if abstention_reason is not None and not isinstance(abstention_reason, str):
            raise HoldoutIntegrityError("abstention_reason 必须为字符串或 null")
        tool_facts = raw["tool_facts"]
        if not isinstance(tool_facts, Mapping):
            raise HoldoutIntegrityError("tool_facts 必须为字典")
        req_groups_raw = raw["required_reason_groups"]
        req_tokens_raw = raw["required_answer_tokens"]
        req_disc_raw = raw["required_disclosures"]
        if not isinstance(req_groups_raw, list) or not isinstance(req_tokens_raw, list):
            raise HoldoutIntegrityError("契约字段类型损坏")
        if not isinstance(req_disc_raw, list):
            raise HoldoutIntegrityError("required_disclosures 类型损坏")
        req_groups_list: list[tuple[str, ...]] = []
        for grp in req_groups_raw:
            if not isinstance(grp, list) or any(not isinstance(kw, str) for kw in grp):
                raise HoldoutIntegrityError("required_reason_groups 子项必须为字符串列表")
            req_groups_list.append(tuple(grp))
        if any(not isinstance(t, str) for t in req_tokens_raw):
            raise HoldoutIntegrityError("required_answer_tokens 子项必须为字符串")
        if any(not isinstance(d, str) for d in req_disc_raw):
            raise HoldoutIntegrityError("required_disclosures 子项必须为字符串")
    except HoldoutIntegrityError:
        raise
    except (KeyError, TypeError, ValueError) as exc:
        raise HoldoutIntegrityError(f"Hold-out 用例结构损坏或缺少必填字段: {exc}") from exc

    return EvalCase(
        case_id=case_id,
        template_id=template_id,
        profile_id=profile_id,
        category=category,
        role=role,
        prompt=prompt,
        expected_abstention=expected_abstention,
        abstention_reason=abstention_reason,
        tool_facts=dict(tool_facts),
        required_reason_groups=tuple(req_groups_list),
        required_answer_tokens=tuple(req_tokens_raw),
        required_disclosures=tuple(req_disc_raw),
    )


def _validate_manifest_fields(
    *,
    schema_version: Any,
    manifest_id: Any,
    tenant_id: Any,
    frozen_at: Any,
    cases: Sequence[EvalCase],
) -> tuple[str, str, str, date, tuple[EvalCase, ...]]:
    if not isinstance(schema_version, str) or not schema_version.strip():
        raise HoldoutIntegrityError("schema_version 不能为空")
    mid = _require_safe_str_id(manifest_id, "manifest_id")
    tid = _require_safe_str_id(tenant_id, "tenant_id")
    if isinstance(frozen_at, datetime) or not isinstance(frozen_at, date):
        raise HoldoutIntegrityError("frozen_at 必须为精确 date")
    if not cases:
        raise HoldoutIntegrityError("Hold-out 用例集不能为空")

    seen: set[str] = set()
    for c in cases:
        if not isinstance(c, EvalCase):
            raise HoldoutIntegrityError("Hold-out cases 包含非 EvalCase 元素")
        _require_safe_str_id(c.case_id, "case_id")
        _require_safe_str_id(c.template_id, "template_id")
        _require_safe_str_id(c.profile_id, "profile_id")
        _require_safe_str_id(c.category, "category")
        _require_safe_str_id(c.role, "role")
        if c.case_id in seen:
            raise HoldoutIntegrityError(f"Hold-out 存在重复 case_id: {c.case_id!r}")
        seen.add(c.case_id)

    sorted_tuple = tuple(sorted(cases, key=lambda c: c.case_id))
    return schema_version.strip(), mid, tid, frozen_at, sorted_tuple


def _canonical_manifest_body(
    *,
    schema_version: str,
    manifest_id: str,
    tenant_id: str,
    frozen_at: date,
    cases: Sequence[EvalCase],
) -> dict[str, Any]:
    sorted_cases = sorted(cases, key=lambda c: c.case_id)
    return {
        "schema_version": schema_version,
        "manifest_id": manifest_id,
        "tenant_id": tenant_id,
        "frozen_at": frozen_at.isoformat(),
        "case_count": len(sorted_cases),
        "cases": [_serialize_eval_case(c) for c in sorted_cases],
    }


def _compute_manifest_sha256(body: Mapping[str, Any]) -> str:
    try:
        canonical = json.dumps(
            body,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise HoldoutIntegrityError(f"Hold-out 规范化序列化失败（含 NaN/非法类型）: {exc}") from exc
    return hashlib.sha256(canonical).hexdigest()


def create_frozen_holdout_manifest(
    *,
    manifest_id: str,
    tenant_id: str,
    frozen_at: date,
    cases: Sequence[EvalCase],
    schema_version: str = "2.0.0",
) -> HoldoutManifest:
    """构建带 SHA-256 冻结指纹的本地 Hold-out 清单（按 case_id 排序、拒绝重复与空集）。"""
    sv, mid, tid, fdate, sorted_cases = _validate_manifest_fields(
        schema_version=schema_version,
        manifest_id=manifest_id,
        tenant_id=tenant_id,
        frozen_at=frozen_at,
        cases=cases,
    )
    body = _canonical_manifest_body(
        schema_version=sv,
        manifest_id=mid,
        tenant_id=tid,
        frozen_at=fdate,
        cases=sorted_cases,
    )
    digest = _compute_manifest_sha256(body)
    return HoldoutManifest(
        schema_version=sv,
        manifest_id=mid,
        tenant_id=tid,
        frozen_at=fdate,
        cases=sorted_cases,
        frozen_sha256=digest,
    )


def save_frozen_holdout_manifest(
    manifest: HoldoutManifest,
    target_path: str | Path,
    *,
    allowed_root: str | Path,
    upload_endpoint: str | None = None,
) -> Path:
    """将冻结 Hold-out 清单安全落盘到本地路径（强制 allowed_root 围栏、.json 与 0o600）。"""
    resolved = _assert_local_only_target(
        upload_endpoint=upload_endpoint,
        local_path=target_path,
        allowed_root=allowed_root,
    )
    if resolved is None:
        raise LocalOnlyEgressError("target_path 不能为空")
    sv, mid, tid, fdate, sorted_cases = _validate_manifest_fields(
        schema_version=manifest.schema_version,
        manifest_id=manifest.manifest_id,
        tenant_id=manifest.tenant_id,
        frozen_at=manifest.frozen_at,
        cases=manifest.cases,
    )
    body = _canonical_manifest_body(
        schema_version=sv,
        manifest_id=mid,
        tenant_id=tid,
        frozen_at=fdate,
        cases=sorted_cases,
    )
    recomputed = _compute_manifest_sha256(body)
    pinned = _normalize_sha256_hex(manifest.frozen_sha256, field_name="frozen_sha256")
    if not hmac.compare_digest(recomputed, pinned):
        raise HoldoutIntegrityError("内存中 HoldoutManifest 指纹与内容不一致，拒绝落盘")

    payload = dict(body)
    payload["frozen_sha256"] = pinned
    _write_json_local_safe(resolved, payload)
    return resolved


def load_and_verify_holdout_manifest(
    source: str | Path | Mapping[str, Any],
    *,
    expected_sha256: str,
    allowed_root: str | Path | None = None,
    upload_endpoint: str | None = None,
) -> HoldoutManifest:
    """加载并强校验冻结 Hold-out 清单：强制钉死 expected_sha256、防重复键/NaN/篡改（Opus P1-4）。"""
    pinned_expected = _normalize_sha256_hex(expected_sha256, field_name="expected_sha256")

    if isinstance(source, Mapping):
        _assert_local_only_target(upload_endpoint=upload_endpoint)
        raw_obj: Any = dict(source)
    else:
        resolved = _assert_local_only_target(
            upload_endpoint=upload_endpoint,
            local_path=source,
            allowed_root=allowed_root,
        )
        if resolved is None:
            raise LocalOnlyEgressError("source 路径不能为空")
        if not resolved.is_file():
            raise FileNotFoundError(f"Hold-out 清单文件不存在: {resolved}")
        try:
            raw_obj = json.loads(
                resolved.read_text(encoding="utf-8"),
                object_pairs_hook=_reject_duplicate_json_keys,
                parse_constant=_reject_non_finite_json,
            )
        except HoldoutIntegrityError:
            raise
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HoldoutIntegrityError(f"Hold-out 清单读取或 JSON 解析失败: {exc}") from exc

    if not isinstance(raw_obj, Mapping):
        raise HoldoutIntegrityError("Hold-out 清单顶层必须为对象")

    embedded_sha = _normalize_sha256_hex(raw_obj.get("frozen_sha256"), field_name="frozen_sha256")

    required_top = (
        "schema_version",
        "manifest_id",
        "tenant_id",
        "frozen_at",
        "case_count",
        "cases",
    )
    for k in required_top:
        if k not in raw_obj:
            raise HoldoutIntegrityError(f"Hold-out 清单缺少必填字段 {k!r}")

    raw_body = {k: v for k, v in raw_obj.items() if k != "frozen_sha256"}
    actual_sha = _compute_manifest_sha256(raw_body)
    if not hmac.compare_digest(actual_sha, embedded_sha):
        raise HoldoutIntegrityError(
            f"Hold-out 清单 SHA-256 完整性校验失败（声明={embedded_sha}, 实算={actual_sha}）"
        )
    if not hmac.compare_digest(actual_sha, pinned_expected):
        raise HoldoutIntegrityError(
            "Hold-out 清单 SHA-256 与调用方钉死指纹不匹配，疑似清单被篡改或整体替换"
        )

    raw_cases = raw_obj["cases"]
    if not isinstance(raw_cases, list) or not raw_cases:
        raise HoldoutIntegrityError("Hold-out 清单 cases 必须为非空列表")
    if type(raw_obj["case_count"]) is not int or raw_obj["case_count"] != len(raw_cases):
        raise HoldoutIntegrityError("Hold-out 清单 case_count 必须为整数且与 cases 实际长度一致")

    frozen_at_raw = raw_obj["frozen_at"]
    if not isinstance(frozen_at_raw, str) or not _ISO_DATE_RE.fullmatch(frozen_at_raw):
        raise HoldoutIntegrityError("frozen_at 必须为 YYYY-MM-DD")
    try:
        frozen_at = date.fromisoformat(frozen_at_raw)
    except ValueError as exc:
        raise HoldoutIntegrityError(f"frozen_at 非合法日期: {exc}") from exc

    cases = tuple(_deserialize_eval_case(item) for item in raw_cases)
    sv, mid, tid, fdate, sorted_cases = _validate_manifest_fields(
        schema_version=raw_obj["schema_version"],
        manifest_id=raw_obj["manifest_id"],
        tenant_id=raw_obj["tenant_id"],
        frozen_at=frozen_at,
        cases=cases,
    )

    rebuilt = _canonical_manifest_body(
        schema_version=sv,
        manifest_id=mid,
        tenant_id=tid,
        frozen_at=fdate,
        cases=sorted_cases,
    )
    if not hmac.compare_digest(_compute_manifest_sha256(rebuilt), embedded_sha):
        raise HoldoutIntegrityError("Hold-out 清单含未规范字段或结构篡改")

    return HoldoutManifest(
        schema_version=sv,
        manifest_id=mid,
        tenant_id=tid,
        frozen_at=fdate,
        cases=sorted_cases,
        frozen_sha256=embedded_sha,
    )


def run_local_holdout_eval(
    manifest_source: str | Path | HoldoutManifest | Mapping[str, Any],
    responder: Callable[[EvalCase], Any],
    *,
    consent: EvalConsentRecord | Mapping[str, Any] | None,
    as_of_date: date,
    expected_sha256: str | None = None,
    report_output_path: str | Path | None = None,
    allowed_root: str | Path | None = None,
    upload_endpoint: str | None = None,
) -> LocalHoldoutEvalReport:
    """在本地离线环境运行冻结 Hold-out 评估：强制无外部回传 + 客户授权 + SHA-256 钉死校验。"""
    resolved_report_path = _assert_local_only_target(
        upload_endpoint=upload_endpoint,
        local_path=report_output_path,
        allowed_root=allowed_root,
    )

    if isinstance(manifest_source, HoldoutManifest):
        sv, mid, tid, fdate, sorted_cases = _validate_manifest_fields(
            schema_version=manifest_source.schema_version,
            manifest_id=manifest_source.manifest_id,
            tenant_id=manifest_source.tenant_id,
            frozen_at=manifest_source.frozen_at,
            cases=manifest_source.cases,
        )
        body = _canonical_manifest_body(
            schema_version=sv,
            manifest_id=mid,
            tenant_id=tid,
            frozen_at=fdate,
            cases=sorted_cases,
        )
        recomputed = _compute_manifest_sha256(body)
        embedded = _normalize_sha256_hex(manifest_source.frozen_sha256, field_name="frozen_sha256")
        if not hmac.compare_digest(recomputed, embedded):
            raise HoldoutIntegrityError("HoldoutManifest 内存对象 SHA-256 校验失败")
        if expected_sha256 is not None:
            pinned = _normalize_sha256_hex(expected_sha256, field_name="expected_sha256")
            if not hmac.compare_digest(recomputed, pinned):
                raise HoldoutIntegrityError("HoldoutManifest 与 expected_sha256 不匹配")
        manifest = HoldoutManifest(
            schema_version=sv,
            manifest_id=mid,
            tenant_id=tid,
            frozen_at=fdate,
            cases=sorted_cases,
            frozen_sha256=embedded,
        )
    else:
        if expected_sha256 is None:
            raise HoldoutIntegrityError(
                "外部 Hold-out 清单来源必须提供调用方钉死的 expected_sha256 指纹"
            )
        manifest = load_and_verify_holdout_manifest(
            manifest_source,
            expected_sha256=expected_sha256,
            allowed_root=allowed_root,
            upload_endpoint=upload_endpoint,
        )

    verified_consent = validate_eval_consent(
        consent,
        expected_tenant_id=manifest.tenant_id,
        as_of_date=as_of_date,
    )

    eval_suite = EvalSuite(
        seed=0,
        cases=manifest.cases,
        manifest_sha256=manifest.frozen_sha256,
    )
    suite_report = run_eval_suite(eval_suite, responder)

    # report_sha256 覆盖完整落盘体（含全部 case_outcomes，彻底杜绝单题翻盘不破指纹，Opus P1-5）
    audit_body = _build_safe_audit_body(
        manifest_id=manifest.manifest_id,
        tenant_id=manifest.tenant_id,
        manifest_sha256=manifest.frozen_sha256,
        consent_ref=verified_consent.consent_ref,
        as_of_date=as_of_date,
        suite_report=suite_report,
    )
    report_sha = hashlib.sha256(
        json.dumps(
            audit_body,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()

    report = LocalHoldoutEvalReport(
        manifest_id=manifest.manifest_id,
        tenant_id=manifest.tenant_id,
        manifest_sha256=manifest.frozen_sha256,
        consent_ref=verified_consent.consent_ref,
        as_of_date=as_of_date,
        local_only=True,
        suite_report=suite_report,
        report_sha256=report_sha,
    )

    if resolved_report_path is not None:
        _write_json_local_safe(resolved_report_path, report.to_safe_audit_dict())

    return report
