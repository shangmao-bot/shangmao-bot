"""按业务机制检索相似案例（对比仅按关键词检索基线）。

设计借鉴 MiniMax-M4 的稀疏结构索引思想（MSA2），并转译为经营诊断工程约定：
- 机制检索完全基于 MechanismSignature（skill_id + broken_stage +
  4 环状态向量 + 渠道模式 + 映射缺口标记），
  **绝不依赖品牌名（如"大窑"）或商品名关键词**，确保跨品类同机制可稳定迁移；
- 召回的历史案例强制标记 usage='hypothesis_only'、is_fact_override=False，仅提供待核解释，
  绝不替代本案证据，也绝不改写本案数字或结论；
- 同时保留 retrieve_cases_by_keyword_baseline()，仅用于回归评测同批样例对照。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from shangmao.diagnosis.models import MechanismSignature, RetrievedMechanismCase
from shangmao.diagnosis.skill_spec import (
    DEFAULT_MECHANISM_CASES_PATH,
    DiagnosisSpecError,
    load_strict_yaml,
)


@dataclass(frozen=True)
class MechanismCaseRecord:
    case_id: str
    skill_id: str
    title: str
    data_authenticity: str
    broken_stage: str
    stage_vector: dict[str, str]
    channel_pattern: str
    has_unmapped_gap: bool
    keywords_for_baseline_only: tuple[str, ...]
    candidate_explanation: str
    expected_if_true: str
    falsified_by: str
    recommended_low_cost_check: str
    source_ref: str
    usage: str = "hypothesis_only"
    is_fact_override: bool = False

    def __post_init__(self) -> None:
        if self.usage != "hypothesis_only" or self.is_fact_override is not False:
            raise DiagnosisSpecError(
                f"案例 {self.case_id} 违反防覆写红线："
                "必须为 hypothesis_only 且 is_fact_override=false"
            )


def load_mechanism_cases(path: Path | None = None) -> tuple[MechanismCaseRecord, ...]:
    target = path if path is not None else DEFAULT_MECHANISM_CASES_PATH
    data = load_strict_yaml(target)
    raw_cases = data.get("cases")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise DiagnosisSpecError(f"{target.name}: cases 必须为非空列表")
    records: list[MechanismCaseRecord] = []
    seen_ids: set[str] = set()
    for item in raw_cases:
        if not isinstance(item, Mapping):
            raise DiagnosisSpecError(f"{target.name}: 案例条目必须为映射对象")
        cid = str(item.get("case_id") or "").strip()
        if not cid or cid in seen_ids:
            raise DiagnosisSpecError(f"{target.name}: case_id 缺失或重复 ({cid!r})")
        seen_ids.add(cid)
        sig = item.get("mechanism_signature")
        domain = item.get("domain_tags") or {}
        if not isinstance(sig, Mapping) or not isinstance(domain, Mapping):
            raise DiagnosisSpecError(f"{target.name}: 案例 {cid} 缺少 mechanism_signature")
        raw_vec = sig.get("stage_vector")
        if not isinstance(raw_vec, Mapping) or not raw_vec:
            raise DiagnosisSpecError(f"{target.name}: 案例 {cid} 缺少 stage_vector")
        records.append(
            MechanismCaseRecord(
                case_id=cid,
                skill_id=str(item.get("skill_id") or "").strip(),
                title=str(item.get("title") or "").strip(),
                data_authenticity=str(
                    item.get("data_authenticity") or data.get("data_authenticity") or "simulated"
                ).strip(),
                broken_stage=str(sig.get("broken_stage") or "").strip(),
                stage_vector={str(k): str(v) for k, v in raw_vec.items()},
                channel_pattern=str(domain.get("channel_pattern") or "any").strip(),
                has_unmapped_gap=bool(sig.get("has_unmapped_gap", False)),
                keywords_for_baseline_only=tuple(
                    str(k).strip() for k in (item.get("keywords_for_baseline_only") or [])
                ),
                candidate_explanation=str(item.get("candidate_explanation") or "").strip(),
                expected_if_true=str(item.get("expected_if_true") or "").strip(),
                falsified_by=str(item.get("falsified_by") or "").strip(),
                recommended_low_cost_check=str(
                    item.get("recommended_low_cost_check") or ""
                ).strip(),
                source_ref=str(item.get("source_ref") or "").strip(),
                usage=str(item.get("usage") or "hypothesis_only").strip(),
                is_fact_override=bool(item.get("is_fact_override", False)),
            )
        )
    return tuple(records)


def _stage_state_compatible(case_state: str, query_state: str) -> float:
    if case_state == "any":
        return 0.7
    if case_state == query_state:
        return 1.0
    if case_state == "unknown" and query_state == "unknown_pending":
        return 1.0
    if case_state == "fail" and query_state == "weak":
        return 0.4
    if case_state == "weak" and query_state == "fail":
        return 0.4
    return 0.0


def _score_mechanism_match(
    sig: MechanismSignature, case: MechanismCaseRecord
) -> tuple[float, list[str]]:
    """纯结构机制打分（零品牌/商品关键词依赖）。"""
    if case.skill_id != sig.skill_id:
        return 0.0, []
    # 无故障（先不处理）场景不强行召回故障案例
    if sig.broken_stage == "none_detected":
        return 0.0, []

    reasons: list[str] = []
    score = 0.0

    # 1) 故障落点环节匹配（最核心权重：0.45）
    if sig.broken_stage == case.broken_stage:
        score += 0.45
        reasons.append(f"同故障环节({sig.broken_stage})")
    elif sig.broken_stage == "visible_price_demand" and case.broken_stage in {"visible", "sold"}:
        score += 0.40
        reasons.append(f"同属菜单可点后的下游分流环节({case.broken_stage})")
    elif sig.broken_stage == "pending_verification" and case.has_unmapped_gap:
        score += 0.45
        reasons.append("同属数据/映射缺失待核机制")
    else:
        # 关键隔离：菜单可点或待核场景，绝不能误召回「菜单不可点」入口故障案例
        if case.broken_stage == "orderable" and sig.stage_vector.get("orderable") != "fail":
            return 0.0, []
        if sig.broken_stage == "orderable" and case.broken_stage != "orderable":
            return 0.0, []

    # 2) 四环业务链状态向量对齐度（权重：0.40）
    vec_keys = tuple(case.stage_vector.keys())
    if vec_keys:
        matched_sum = 0.0
        matched_stages: list[str] = []
        for st in vec_keys:
            c_val = case.stage_vector[st]
            q_val = sig.stage_vector.get(st, "unknown_pending")
            part = _stage_state_compatible(c_val, q_val)
            matched_sum += part
            if part >= 0.7:
                matched_stages.append(f"{st}={q_val}")
        vec_ratio = matched_sum / len(vec_keys)
        score += 0.40 * vec_ratio
        if matched_stages:
            reasons.append("链态吻合:" + ",".join(matched_stages))

    # 3) 渠道模式与映射缺口特征（权重：0.15）
    if case.channel_pattern in ("any", sig.channel_pattern):
        score += 0.10
        reasons.append(f"渠道机制兼容({sig.channel_pattern})")
    if case.has_unmapped_gap == sig.has_unmapped_gap:
        score += 0.05

    return round(score, 4), reasons


def retrieve_cases_by_mechanism(
    signature: MechanismSignature,
    cases: Sequence[MechanismCaseRecord],
    *,
    top_k: int = 2,
    min_score: float = 0.55,
) -> tuple[RetrievedMechanismCase, ...]:
    """按业务机制签名召回最相关的待核参考案例（零品牌/商品关键词绑定）。"""
    scored: list[tuple[float, str, MechanismCaseRecord, list[str]]] = []
    for case in cases:
        score, reasons = _score_mechanism_match(signature, case)
        if score >= min_score:
            scored.append((score, case.case_id, case, reasons))
    scored.sort(key=lambda x: (-x[0], x[1]))

    results: list[RetrievedMechanismCase] = []
    for score, _cid, case, reasons in scored[: max(1, top_k)]:
        results.append(
            RetrievedMechanismCase(
                case_id=case.case_id,
                title=case.title,
                broken_stage=case.broken_stage,
                match_score=score,
                match_reason="；".join(reasons),
                candidate_explanation=case.candidate_explanation,
                expected_if_true=case.expected_if_true,
                falsified_by=case.falsified_by,
                recommended_low_cost_check=case.recommended_low_cost_check,
                source_ref=case.source_ref,
                data_authenticity=case.data_authenticity,
                usage="hypothesis_only",
                is_fact_override=False,
            )
        )
    return tuple(results)


def retrieve_cases_by_keyword_baseline(
    query_text: str,
    cases: Sequence[MechanismCaseRecord],
    *,
    top_k: int = 1,
) -> tuple[dict[str, Any], ...]:
    """普通关键词检索对照基线（仅用于 benchmark 对比，不作为机制诊断主引擎）。"""
    q_low = query_text.lower()
    scored: list[tuple[int, str, MechanismCaseRecord, list[str]]] = []
    for case in cases:
        hits = [kw for kw in case.keywords_for_baseline_only if kw.lower() in q_low]
        if hits:
            scored.append((len(hits), case.case_id, case, hits))
    scored.sort(key=lambda x: (-x[0], x[1]))
    out: list[dict[str, Any]] = []
    for cnt, _cid, case, hits in scored[: max(1, top_k)]:
        out.append(
            {
                "case_id": case.case_id,
                "title": case.title,
                "broken_stage": case.broken_stage,
                "keyword_hits": hits,
                "hit_count": cnt,
                "source_ref": case.source_ref,
            }
        )
    return tuple(out)
