"""五步可审计自优化飞轮引擎（快照留痕 → 一线反馈 → 时间切分回测 → 候选学习 → 四门禁人审晋级）。

工程安全红线：
1. 严格时间切分防未来泄露：历史回测强校验 observation_date <= cutoff_date < outcome_date；
2. 缺样本不假通过：回测样本不足 min_samples 一律返回 gate_status='insufficient_data'；
3. 零自动写回生产：AI 仅产出 status='pending_human_promotion' 的候选案例与阈值提案，
   回测与学习包检查之外，须披露未执行回归测试，并经人工签认和留存回滚锚点才可晋级；
4. 候选案例强制脱敏、usage='hypothesis_only'、is_fact_override=False，绝不覆盖账本数字。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from shangmao.diagnosis.models import DataAuthenticity, DiagnosisReport
from shangmao.diagnosis.skill_spec import DEFAULT_DIAGNOSIS_SKILLS_DIR, load_strict_yaml
from shangmao.eval_v2.fluff_lint import lint_media_fluff
from shangmao.eval_v2.rolling_backtest import (
    BacktestGateStatus,
    ERPBacktestReport,
    MetricScope,
    validate_time_split_boundary,
)

FeedbackDecision = Literal["adopted", "reclassified", "dismissed"]
OutcomeStatus = Literal["pending", "improved", "no_change", "false_positive"]
PromotionStatus = Literal[
    "rejected",
    "blocked_insufficient_data",
    "ready_for_human_approval",
    "promoted_with_rollback_anchor",
]

DEFAULT_CANDIDATE_PROPOSALS_PATH: Path = (
    DEFAULT_DIAGNOSIS_SKILLS_DIR / "multistore_candidate_proposals_v1.yaml"
)
_OVERCLAIM_RE = re.compile(
    r"(?<!不表述为)(?<!不宣称)(?<!并非)(?<!未达)统计显著|显著跑赢|显著优于"
)

_PII_RE = re.compile(
    r"(?<!\d)1[3-9]\d(?:[\s.\-—–/]?\d){8}(?!\d)"
    r"|(?<!\d)0\d{2,3}[\s\-—–]?\d{7,8}(?!\d)"
    r"|(?<!\d)[1-9]\d{5}(?:18|19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
    r"|(?<!\d)(?:62\d{14,17}|(?:\d{4}[\s\-]){3}\d{4,7})(?!\d)"
    r"|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
)
_MONEY_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:万元|千元|亿元|元|块钱|RMB|CNY)", re.IGNORECASE)
_PCT_RE = re.compile(r"(?<!\d)\d+(?:\.\d+)?\s*[%％]|百分之[零〇一二两三四五六七八九十百千万亿]+")
_KNOWN_BUILTIN_STAGES: frozenset[str] = frozenset(
    {
        "none_detected",
        "pending_verification",
        "reorder_gap_signal",
        "ar_lock_check",
        "return_dispute_check",
        "overstock_digest_check",
        "order_surge",
        "cash_collection_match",
        "return_quality",
        "mix_health",
        "warehouse_ready",
        "store_active_and_fit",
        "credit_safe",
        "peer_proven_gap",
        "assignment_continuity",
        "order_cadence_gap",
        "ar_pressure_suppression",
        "rep_portfolio_contrast",
    }
)


def _scrub_blindspot_text(raw: str) -> str:
    txt = _PII_RE.sub("[已脱敏]", raw)
    txt = _MONEY_RE.sub("[脱敏金额]", txt)
    txt = _PCT_RE.sub("[脱敏百分比]", txt)
    return re.sub(r"\s+", " ", txt).strip()


@dataclass(frozen=True)
class ToolIncubationProposal:
    """外环产出：由高频改判/盲区自动起草的脱敏「新工具孵化提案」（对齐知识库母库契约，绝不自动上架）。"""

    proposal_id: str
    tool_id: str
    name: str
    group: str
    summary: str
    six_dimensions: tuple[str, ...]
    required_data: tuple[str, ...]
    missing_data_degradation: str
    falsification_criteria: tuple[str, ...]
    backtest_protocol: str
    trigger_blindspot_summary: str
    supporting_feedback_ids: tuple[str, ...]
    supporting_feedback_count: int
    hygiene_ok: bool
    hygiene_issues: tuple[str, ...]
    status: Literal["pending_human_promotion"] = "pending_human_promotion"
    auto_applied: Literal[False] = False

    def to_kb_payload(self) -> dict[str, Any]:
        """导出可直接投递至「新经销公司知识库」POST /v1/skills/incubations 的标准脱敏载荷。"""
        return {
            "tool_id": self.tool_id,
            "name": self.name,
            "group": self.group,
            "summary": self.summary,
            "six_dimensions": list(self.six_dimensions),
            "required_data": list(self.required_data),
            "missing_data_degradation": self.missing_data_degradation,
            "falsification_criteria": list(self.falsification_criteria),
            "backtest_protocol": self.backtest_protocol,
            "trigger_blindspot_summary": self.trigger_blindspot_summary,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            **self.to_kb_payload(),
            "supporting_feedback_ids": list(self.supporting_feedback_ids),
            "supporting_feedback_count": self.supporting_feedback_count,
            "hygiene_ok": self.hygiene_ok,
            "hygiene_issues": list(self.hygiene_issues),
            "status": self.status,
            "auto_applied": self.auto_applied,
        }


def _infer_blindspot_dimensions(stage_slug: str, reasons: list[str]) -> tuple[str, ...]:
    joined = f"{stage_slug} {' '.join(reasons)}"
    dims: list[str] = []
    if any(k in joined for k in ("门店", "客", "老店", "业态", "装修", "歇业")):
        dims.append("客")
    if any(k in joined for k in ("商品", "规格", "效期", "临期", "缺货", "SKU")):
        dims.append("货")
    if any(k in joined for k in ("业务员", "换人", "拜访", "提成", "团队", "控供")):
        dims.append("人")
    if any(k in joined for k in ("应收", "账期", "回款", "返利", "毛利", "赊销")):
        dims.append("财")
    if any(k in joined for k in ("冰柜", "陈列", "扫码", "拣货", "履约", "配送", "闪电仓")):
        dims.append("场")
    if any(k in joined for k in ("修路", "天气", "竞品", "硬折扣", "市政", "价格战")):
        dims.append("外")
    return tuple(dims) if dims else ("客", "外")


_STAGE_SEP_RE = re.compile(r"[\s,，。、；;！!？?：:\-/()（）【】\[\]\"'“”‘’]+")
_PURE_ASCII_STAGE_RE = re.compile(r"^[a-z0-9_]+$")


def _normalize_blindspot_stage(raw_stage: str) -> tuple[str, str, str] | None:
    """将英文代号或中文盲区短语归一为 (cluster_key, display_label, canonical_tool_id)。

    - 英文代号（如 road_construction）保留 inc_<slug>；
    - 中文短语（如 市政修路封门 / 竞品买断冰柜）脱敏去标点后直接聚类，并映射为规范 ASCII tool_id
      （inc_zh_<10位sha256>），兼顾一线说人话与知识库工具母库契约。
    """
    scrubbed = _scrub_blindspot_text(raw_stage.strip())
    if not scrubbed or not lint_media_fluff(scrubbed).ok:
        return None
    if "[已脱敏" in scrubbed:
        scrubbed = re.sub(r"\[已脱敏[^\]]*\]", "", scrubbed).strip()
    compact = _STAGE_SEP_RE.sub("_", scrubbed).strip("_")
    if not compact:
        return None
    low = compact.lower()
    if low in _KNOWN_BUILTIN_STAGES:
        return None
    if _PURE_ASCII_STAGE_RE.fullmatch(low):
        if len(low) < 3:
            return None
        return low, low, f"inc_{low}"[:48]
    # 中文或中英混合：去下划线保留语义短语，生成稳定 ASCII tool_id
    zh_label = _STAGE_SEP_RE.sub("", scrubbed).strip()[:32]
    if len(zh_label) < 2:
        return None
    cluster_key = zh_label.lower()
    digest = hashlib.sha256(cluster_key.encode("utf-8")).hexdigest()[:10]
    return cluster_key, zh_label, f"inc_zh_{digest}"


def synthesize_tool_incubation_proposals(
    snapshots: Sequence[DiagnosisSnapshot],
    feedbacks: Sequence[FeedbackRecord],
    *,
    min_cluster_feedbacks: int = 3,
) -> tuple[ToolIncubationProposal, ...]:
    """外环新工具自动孵化：聚合高频未覆盖盲区（兼容英文代号与中文短语），输出脱敏锁审提案。"""
    min_n = max(2, int(min_cluster_feedbacks))
    snap_by_id = {s.snapshot_id: s for s in snapshots}
    clusters: dict[str, tuple[str, str, list[FeedbackRecord]]] = {}

    for fb in feedbacks:
        if fb.decision != "reclassified":
            continue
        raw_stage = (fb.actual_fault_stage or "").strip()
        if not raw_stage:
            continue
        norm = _normalize_blindspot_stage(raw_stage)
        if norm is None:
            continue
        cluster_key, display_label, tool_id = norm
        if cluster_key not in clusters:
            clusters[cluster_key] = (display_label, tool_id, [])
        clusters[cluster_key][2].append(fb)

    proposals: list[ToolIncubationProposal] = []
    for cluster_key in sorted(clusters):
        display_label, tool_id, fbs = clusters[cluster_key]
        if len(fbs) < min_n:
            continue
        hygiene_issues: list[str] = []
        clean_reasons: list[str] = []
        for fb in fbs:
            raw_r = fb.actual_reason.strip()
            if _PII_RE.search(raw_r):
                hygiene_issues.append(
                    f"反馈 {fb.feedback_id} 原始文本含个人联系方式，已强制脱敏拦截"
                )
            fluff = lint_media_fluff(raw_r)
            if not fluff.ok:
                hygiene_issues.append(f"反馈 {fb.feedback_id} 含违禁空话，已从孵化样本剔除")
                continue
            clean_reasons.append(_scrub_blindspot_text(raw_r))
        if len(clean_reasons) < min_n:
            continue

        dims = _infer_blindspot_dimensions(display_label, clean_reasons)
        source_skills = sorted(
            {
                snap_by_id[fb.snapshot_id].skill_id
                for fb in fbs
                if fb.snapshot_id in snap_by_id
            }
        )
        sample_summary = "；".join(clean_reasons[:2])[:260]
        proposals.append(
            ToolIncubationProposal(
                proposal_id=f"INCUB-{tool_id}-{len(fbs)}",
                tool_id=tool_id,
                name=f"高频盲区孵化工具（{display_label}）",
                group="新盲区孵化",
                summary=(
                    f"针对既有技能（{','.join(source_skills) or '多技能'}）连续暴露的未覆盖盲区 "
                    f"「{display_label}」（累计 {len(fbs)} 次一线改判），建立前置核查与分诊机制。"
                ),
                six_dimensions=dims,
                required_data=(
                    "可靠门店/单品规范编码对齐记录",
                    f"与盲区「{display_label}」对应的结构化事件或现场核验字段",
                ),
                missing_data_degradation=(
                    f"缺少「{display_label}」对应字段时严禁武断归因，"
                    "标为待核并提示主管低成本现场核验。"
                ),
                falsification_criteria=(
                    f"若经低成本现场核验排除「{display_label}」诱因，"
                    "则推翻该新工具假设并回退既有主链排查。",
                ),
                backtest_protocol=(
                    "须以严格时间切分（observation_date <= cutoff_date < outcome_date）"
                    "在离线留出样本上验证误报下降且主指标不退化后，再交管理员人工签认上架。"
                ),
                trigger_blindspot_summary=(
                    f"累计 {len(fbs)} 条脱敏一线改判集中指向未覆盖盲区「{display_label}」："
                    f"{sample_summary}"
                ),
                supporting_feedback_ids=tuple(fb.feedback_id for fb in fbs),
                supporting_feedback_count=len(fbs),
                hygiene_ok=not hygiene_issues,
                hygiene_issues=tuple(hygiene_issues),
            )
        )
    return tuple(proposals)


def _ratio(num: int, den: int) -> Decimal | None:
    if den <= 0:
        return None
    return (Decimal(num) / Decimal(den)).quantize(Decimal("0.0001"))


@dataclass(frozen=True)
class DiagnosisSnapshot:
    """步骤 1：不可变诊断快照（锁定当时所见事实指纹与预测动作）。"""

    snapshot_id: str
    skill_id: str
    skill_version: str
    case_id: str
    as_of_date: date
    predicted_fault_stage: str
    predicted_action_kind: str
    predicted_status: str
    stage_vector: dict[str, str]
    channel_pattern: str
    evidence_sha256: str
    data_authenticity: DataAuthenticity

    def to_dict(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id,
            "skill_id": self.skill_id,
            "skill_version": self.skill_version,
            "case_id": self.case_id,
            "as_of_date": self.as_of_date.isoformat(),
            "predicted_fault_stage": self.predicted_fault_stage,
            "predicted_action_kind": self.predicted_action_kind,
            "predicted_status": self.predicted_status,
            "stage_vector": dict(self.stage_vector),
            "channel_pattern": self.channel_pattern,
            "evidence_sha256": self.evidence_sha256,
            "data_authenticity": self.data_authenticity,
        }


def build_snapshot_from_report(
    report: DiagnosisReport,
    *,
    as_of_date: date,
    snapshot_id: str | None = None,
) -> DiagnosisSnapshot:
    raw_ev = json.dumps(
        [e.to_dict() for e in report.case_evidence],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    ev_hash = hashlib.sha256(raw_ev).hexdigest()
    sid = snapshot_id or f"SNAP-{report.skill_id}-{report.case_id}-{ev_hash[:8]}"
    return DiagnosisSnapshot(
        snapshot_id=sid,
        skill_id=report.skill_id,
        skill_version=report.skill_version,
        case_id=report.case_id,
        as_of_date=as_of_date,
        predicted_fault_stage=report.current_judgment.fault_stage,
        predicted_action_kind=report.priority_action.action_kind,
        predicted_status=report.current_judgment.status,
        stage_vector=dict(report.mechanism_signature.stage_vector),
        channel_pattern=report.mechanism_signature.channel_pattern,
        evidence_sha256=ev_hash,
        data_authenticity=report.data_authenticity,
    )


@dataclass(frozen=True)
class FeedbackRecord:
    """步骤 2：一线三态反馈与 T+7/14/30 实绩回填记录。"""

    feedback_id: str
    snapshot_id: str
    actor_user_id: str
    actor_role: str
    recorded_date: date
    decision: FeedbackDecision
    outcome_status: OutcomeStatus = "pending"
    actual_fault_stage: str | None = None
    actual_reason: str = ""
    dismiss_reason: str = ""
    verified_doc_ref: str = ""

    def __post_init__(self) -> None:
        if self.decision == "dismissed" and not self.dismiss_reason.strip():
            raise ValueError("忽略诊断建议（dismissed）必须填写 dismiss_reason")
        if self.decision == "reclassified" and (
            not (self.actual_fault_stage or "").strip() or not self.actual_reason.strip()
        ):
            raise ValueError("改判纠偏（reclassified）必须填写 actual_fault_stage 与 actual_reason")

    def to_dict(self) -> dict[str, Any]:
        return {
            "feedback_id": self.feedback_id,
            "snapshot_id": self.snapshot_id,
            "actor_user_id": self.actor_user_id,
            "actor_role": self.actor_role,
            "recorded_date": self.recorded_date.isoformat(),
            "decision": self.decision,
            "outcome_status": self.outcome_status,
            "actual_fault_stage": self.actual_fault_stage,
            "actual_reason": self.actual_reason,
            "dismiss_reason": self.dismiss_reason,
            "verified_doc_ref": self.verified_doc_ref,
        }


class FlywheelLedger:
    """本地只追加 JSONL 飞轮台账（零数据库迁移、可完整审计与回滚）。"""

    def __init__(self, root_dir: Path) -> None:
        self._root = root_dir
        self._root.mkdir(parents=True, exist_ok=True)
        self._snapshots_path = self._root / "snapshots.jsonl"
        self._feedbacks_path = self._root / "feedbacks.jsonl"
        self._promotions_path = self._root / "promotions.jsonl"

    def append_snapshot(self, snap: DiagnosisSnapshot) -> None:
        with self._snapshots_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(snap.to_dict(), ensure_ascii=False) + "\n")

    def append_feedback(self, fb: FeedbackRecord) -> None:
        with self._feedbacks_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(fb.to_dict(), ensure_ascii=False) + "\n")

    def append_promotion(self, record: dict[str, Any]) -> None:
        with self._promotions_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    def read_jsonl(
        self, kind: Literal["snapshots", "feedbacks", "promotions"]
    ) -> list[dict[str, Any]]:
        path = {
            "snapshots": self._snapshots_path,
            "feedbacks": self._feedbacks_path,
            "promotions": self._promotions_path,
        }[kind]
        if not path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            clean = line.strip()
            if clean:
                rows.append(json.loads(clean))
        return rows


@dataclass(frozen=True)
class TimeSplitBacktestItem:
    """步骤 3：单条严格时间切分历史回测样本。"""

    item_id: str
    observation_date: date
    outcome_date: date
    ground_truth_fault_stage: str | None
    ground_truth_should_act: bool | None
    baseline_fault_stage: str
    baseline_acted: bool
    candidate_fault_stage: str
    candidate_acted: bool
    candidate_outcome_improved: bool | None = None
    baseline_outcome_improved: bool | None = None
    # 原有调用的 acted 指示已经行动。回测影子策略时显式区分建议和实际执行。
    baseline_action_taken: bool | None = None
    candidate_action_taken: bool | None = None


@dataclass(frozen=True)
class PolicyBacktestMetrics:
    total_samples: int
    fault_precision: Decimal | None
    false_positive_rate: Decimal | None
    restraint_accuracy: Decimal | None
    action_effectiveness: Decimal | None
    acted_count: int = 0
    observed_outcome_count: int = 0
    improved_count: int = 0
    effect_denominator: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_samples": self.total_samples,
            "acted_count": self.acted_count,
            "observed_outcome_count": self.observed_outcome_count,
            "improved_count": self.improved_count,
            "effect_denominator": self.effect_denominator,
            "fault_precision": (
                str(self.fault_precision) if self.fault_precision is not None else None
            ),
            "false_positive_rate": (
                str(self.false_positive_rate) if self.false_positive_rate is not None else None
            ),
            "restraint_accuracy": (
                str(self.restraint_accuracy) if self.restraint_accuracy is not None else None
            ),
            "action_effectiveness": (
                str(self.action_effectiveness) if self.action_effectiveness is not None else None
            ),
        }


@dataclass(frozen=True)
class TimeSplitBacktestReport:
    skill_id: str
    cutoff_date: date
    min_samples: int
    sample_count: int
    gate_status: BacktestGateStatus
    baseline_metrics: PolicyBacktestMetrics
    candidate_metrics: PolicyBacktestMetrics
    reasons: tuple[str, ...]
    data_authenticity: DataAuthenticity
    is_business_acceptance: bool = False
    embargo_days: int = 0
    min_horizon_days: int = 1
    metric_scope: MetricScope = "item"
    regime_break_detected: bool = False
    candidate_strategy_id: str | None = None
    baseline_strategy_id: str | None = None
    action_comparison: str = "not_comparable"
    require_action_effectiveness: bool = False
    unknown_truth_count: int = 0
    pending_outcome_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "cutoff_date": self.cutoff_date.isoformat(),
            "min_samples": self.min_samples,
            "sample_count": self.sample_count,
            "action_comparison": self.action_comparison,
            "require_action_effectiveness": self.require_action_effectiveness,
            "unknown_truth_count": self.unknown_truth_count,
            "pending_outcome_count": self.pending_outcome_count,
            "gate_status": self.gate_status,
            "baseline_metrics": self.baseline_metrics.to_dict(),
            "candidate_metrics": self.candidate_metrics.to_dict(),
            "reasons": list(self.reasons),
            "data_authenticity": self.data_authenticity,
            "is_business_acceptance": self.is_business_acceptance,
            "embargo_days": self.embargo_days,
            "min_horizon_days": self.min_horizon_days,
            "metric_scope": self.metric_scope,
            "regime_break_detected": self.regime_break_detected,
            "candidate_strategy_id": self.candidate_strategy_id,
            "baseline_strategy_id": self.baseline_strategy_id,
        }


def run_time_split_backtest(
    skill_id: str,
    items: Sequence[TimeSplitBacktestItem],
    *,
    cutoff_date: date,
    min_samples: int = 5,
    data_authenticity: DataAuthenticity = "simulated",
    embargo_days: int = 0,
    min_horizon_days: int = 1,
    metric_scope: MetricScope = "item",
    regime_break_detected: bool = False,
    rolling_walk_forward: bool = False,
    as_of_date: date | None = None,
    require_action_effectiveness: bool = False,
) -> TimeSplitBacktestReport:
    """严格时间切分历史滚动回测：与 eval_v2.rolling_backtest 共用时间边界与断点熔断内核。"""

    def _eval_it(it: TimeSplitBacktestItem) -> None:
        if rolling_walk_forward:
            if it.observation_date > cutoff_date:
                raise ValueError(
                    f"样本 {it.item_id} 存在未来泄露风险："
                    f"observation_date={it.observation_date} > cutoff_date={cutoff_date}"
                )
            if (it.outcome_date - it.observation_date).days < min_horizon_days:
                raise ValueError(
                    f"样本 {it.item_id} 未满最短观测窗：{it.observation_date} -> {it.outcome_date}"
                )
        else:
            validate_time_split_boundary(
                it.observation_date,
                cutoff_date,
                it.outcome_date,
                embargo_days=embargo_days,
                min_horizon_days=min_horizon_days,
                item_id=it.item_id,
            )

    for it in items:
        _eval_it(it)

    due = [it for it in items if as_of_date is None or it.outcome_date <= as_of_date]
    labelled = [
        it
        for it in due
        if it.ground_truth_fault_stage not in (None, "", "pending_verification")
        and it.ground_truth_should_act is not None
    ]
    n = len(labelled)
    pending = len(items) - len(due)
    unknown = len(due) - n
    # 预测动作、实际执行与结果证据分别计数。两侧须是同一批样本，不能用各自
    # 有记录的子集相除。未行动、未到期和无结果都不能自动算未改善。
    acted = [0, 0]
    known = [0, 0]
    improved = [0, 0]
    paired = 0
    for it in due:
        both = True
        for side, (predicted, taken, result) in enumerate(
            (
                (it.baseline_acted, it.baseline_action_taken, it.baseline_outcome_improved),
                (it.candidate_acted, it.candidate_action_taken, it.candidate_outcome_improved),
            )
        ):
            if not (predicted if taken is None else taken):
                both = False
                continue
            acted[side] += 1
            if not isinstance(result, bool):
                both = False
                continue
            known[side] += 1
            improved[side] += int(result)
        paired += int(both)
    comparable = paired > 0 and paired == acted[0] == acted[1] and pending == 0
    comparison = "comparable" if comparable else "not_comparable"

    def _compute(is_candidate: bool) -> PolicyBacktestMetrics:
        fault_hits = no_act_total = false_pos = restraint_hits = 0
        for it in labelled:
            pred_stage = it.candidate_fault_stage if is_candidate else it.baseline_fault_stage
            pred_act = it.candidate_acted if is_candidate else it.baseline_acted
            if pred_stage == it.ground_truth_fault_stage:
                fault_hits += 1
            if not it.ground_truth_should_act:
                no_act_total += 1
                if pred_act:
                    false_pos += 1
                else:
                    restraint_hits += 1
        side = int(is_candidate)
        return PolicyBacktestMetrics(
            total_samples=n,
            fault_precision=_ratio(fault_hits, n),
            false_positive_rate=_ratio(false_pos, no_act_total),
            restraint_accuracy=_ratio(restraint_hits, no_act_total),
            action_effectiveness=_ratio(improved[side], paired) if comparable else None,
            acted_count=acted[side],
            observed_outcome_count=known[side],
            improved_count=improved[side],
            effect_denominator=paired if comparable else 0,
        )

    base_m = _compute(False)
    cand_m = _compute(True)
    reasons: list[str] = []
    if unknown:
        reasons.append(f"{unknown} 条无独立故障真值，已排除出预测评分")
    if pending:
        reasons.append(f"{pending} 条结果未到期，暂不计分")
    if not comparable:
        reasons.append("缺少同窗、同样本的双侧行动结果，行动效果不可比")
    if n < min_samples or not n:
        reasons.append(f"有效时间切分样本仅 {n} 条，低于最小门槛 {min_samples} 条，拒绝假通过")
    if regime_break_detected:
        reasons.append("评估窗内检测到结构断点（regime_break），阻断晋级并标记 insufficient_data")

    passed = True
    if (
        cand_m.fault_precision is not None
        and base_m.fault_precision is not None
        and cand_m.fault_precision < base_m.fault_precision
    ):
        passed = False
        reasons.append("候选版故障命中率低于基线版（退化拦截）")
    if (
        cand_m.false_positive_rate is not None
        and base_m.false_positive_rate is not None
        and cand_m.false_positive_rate > base_m.false_positive_rate
    ):
        passed = False
        reasons.append("候选版误报率高于基线版（退化拦截）")
    if (
        cand_m.restraint_accuracy is not None
        and base_m.restraint_accuracy is not None
        and cand_m.restraint_accuracy < base_m.restraint_accuracy
    ):
        passed = False
        reasons.append("候选版克制准确率低于基线版（退化拦截）")
    insufficient = n < min_samples or n == 0 or regime_break_detected
    if require_action_effectiveness and not comparable:
        insufficient = True
        reasons.append("本轮要求验证行动效果，证据不足不能晋级")
    if comparable and improved[1] < improved[0]:
        reasons.append("同窗同样本下候选版实际改善数低于基线")
        if require_action_effectiveness:
            passed = False
    if passed and not insufficient:
        reasons.append(
            "预测口径和同窗行动改善率均不退化，尚未验证经营因果关系"
            if require_action_effectiveness
            else "预测口径不退化，经营改善未验证"
        )
    elif not require_action_effectiveness:
        reasons.append("本轮仅评估预测，经营改善未验证")

    return TimeSplitBacktestReport(
        skill_id=skill_id,
        cutoff_date=cutoff_date,
        min_samples=min_samples,
        sample_count=n,
        gate_status="insufficient_data" if insufficient else "passed" if passed else "failed",
        baseline_metrics=base_m,
        candidate_metrics=cand_m,
        reasons=tuple(reasons),
        data_authenticity=data_authenticity,
        embargo_days=embargo_days,
        min_horizon_days=min_horizon_days,
        metric_scope=metric_scope,
        regime_break_detected=regime_break_detected,
        action_comparison=comparison,
        require_action_effectiveness=require_action_effectiveness,
        unknown_truth_count=unknown,
        pending_outcome_count=pending,
    )


@dataclass(frozen=True)
class CandidateMechanismCase:
    """步骤 4：从反馈沉淀出的脱敏候选机制案例（强制仅作 hypothesis_only，待人审晋级）。"""

    candidate_case_id: str
    skill_id: str
    broken_stage: str
    stage_vector: dict[str, str]
    channel_pattern: str
    lesson_kind: Literal["verified_hit", "counter_example_from_reclassify"]
    candidate_explanation: str
    counter_example_note: str
    source_feedback_ids: tuple[str, ...]
    usage: Literal["hypothesis_only"] = "hypothesis_only"
    is_fact_override: Literal[False] = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_case_id": self.candidate_case_id,
            "skill_id": self.skill_id,
            "broken_stage": self.broken_stage,
            "stage_vector": dict(self.stage_vector),
            "channel_pattern": self.channel_pattern,
            "lesson_kind": self.lesson_kind,
            "candidate_explanation": self.candidate_explanation,
            "counter_example_note": self.counter_example_note,
            "source_feedback_ids": list(self.source_feedback_ids),
            "usage": self.usage,
            "is_fact_override": self.is_fact_override,
        }


@dataclass(frozen=True)
class ThresholdProposal:
    param_name: str
    direction: Literal["tighten", "relax", "keep"]
    rationale: str
    supporting_feedback_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "param_name": self.param_name,
            "direction": self.direction,
            "rationale": self.rationale,
            "supporting_feedback_count": self.supporting_feedback_count,
        }


@dataclass(frozen=True)
class CandidateLearningPack:
    """步骤 4 输出：锁定待人审的候选迭代更新包（绝不自动生效）。"""

    pack_id: str
    skill_id: str
    source_version: str
    target_version: str
    candidate_cases: tuple[CandidateMechanismCase, ...]
    threshold_proposals: tuple[ThresholdProposal, ...]
    hygiene_ok: bool
    hygiene_issues: tuple[str, ...]
    status: Literal["pending_human_promotion"] = "pending_human_promotion"
    auto_applied: Literal[False] = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack_id": self.pack_id,
            "skill_id": self.skill_id,
            "source_version": self.source_version,
            "target_version": self.target_version,
            "candidate_cases": [c.to_dict() for c in self.candidate_cases],
            "threshold_proposals": [p.to_dict() for p in self.threshold_proposals],
            "hygiene_ok": self.hygiene_ok,
            "hygiene_issues": list(self.hygiene_issues),
            "status": self.status,
            "auto_applied": self.auto_applied,
        }


def synthesize_candidate_learning(
    snapshots: Sequence[DiagnosisSnapshot],
    feedbacks: Sequence[FeedbackRecord],
    *,
    skill_id: str,
    source_version: str,
    target_version: str,
) -> CandidateLearningPack:
    """从一线改判误判与已证有效真案中自动提炼候选学习包（待人审，零自动改生产）。"""
    snap_by_id = {s.snapshot_id: s for s in snapshots if s.skill_id == skill_id}
    cand_cases: list[CandidateMechanismCase] = []
    hygiene_issues: list[str] = []
    false_pos_count = 0
    reclassify_count = 0

    for idx, fb in enumerate(feedbacks, 1):
        snap = snap_by_id.get(fb.snapshot_id)
        if snap is None:
            continue
        if fb.decision == "reclassified":
            reclassify_count += 1
            if fb.outcome_status == "false_positive":
                false_pos_count += 1
            reason_clean = fb.actual_reason.strip()
            if _PII_RE.search(reason_clean):
                hygiene_issues.append(f"反馈 {fb.feedback_id} 含疑似个人联系方式 PII，拦截入库")
                continue
            fluff = lint_media_fluff(reason_clean)
            if not fluff.ok:
                hygiene_issues.append(f"反馈 {fb.feedback_id} 含违禁媒体废话或无出处收益承诺")
                continue
            cand_cases.append(
                CandidateMechanismCase(
                    candidate_case_id=f"CAND-{skill_id}-{idx:03d}",
                    skill_id=skill_id,
                    broken_stage=str(fb.actual_fault_stage or snap.predicted_fault_stage),
                    stage_vector=dict(snap.stage_vector),
                    channel_pattern=snap.channel_pattern,
                    lesson_kind="counter_example_from_reclassify",
                    candidate_explanation=(
                        f"原判 {snap.predicted_fault_stage} 经一线核实改判为 "
                        f"{fb.actual_fault_stage}：{reason_clean}"
                    ),
                    counter_example_note=f"反例提醒：{reason_clean}",
                    source_feedback_ids=(fb.feedback_id,),
                )
            )
        elif fb.decision == "adopted" and fb.outcome_status == "improved":
            cand_cases.append(
                CandidateMechanismCase(
                    candidate_case_id=f"CAND-{skill_id}-{idx:03d}",
                    skill_id=skill_id,
                    broken_stage=snap.predicted_fault_stage,
                    stage_vector=dict(snap.stage_vector),
                    channel_pattern=snap.channel_pattern,
                    lesson_kind="verified_hit",
                    candidate_explanation=(
                        f"机制 {snap.predicted_fault_stage} 经采纳执行后实绩改善"
                        f"（凭据 {fb.verified_doc_ref or '已核反馈'}）"
                    ),
                    counter_example_note="仅作同机制待核参照，不直接替代新案取证",
                    source_feedback_ids=(fb.feedback_id,),
                )
            )

    proposals: list[ThresholdProposal] = []
    if false_pos_count >= 2 or reclassify_count >= 2:
        proposals.append(
            ThresholdProposal(
                param_name="alert_trigger_threshold",
                direction="tighten",
                rationale=(
                    f"观察期累计 {reclassify_count} 次一线改判（含 {false_pos_count} 次误报），"
                    "建议在离线回测沙盘中收紧触发阈值并新增反例前置核验。"
                ),
                supporting_feedback_count=reclassify_count,
            )
        )
    else:
        proposals.append(
            ThresholdProposal(
                param_name="alert_trigger_threshold",
                direction="keep",
                rationale="当前误报样本未触达调参门槛，保持原确定性阈值不变。",
                supporting_feedback_count=len(cand_cases),
            )
        )

    pack_id = f"PACK-{skill_id}-{source_version}-to-{target_version}"
    return CandidateLearningPack(
        pack_id=pack_id,
        skill_id=skill_id,
        source_version=source_version,
        target_version=target_version,
        candidate_cases=tuple(cand_cases),
        threshold_proposals=tuple(proposals),
        hygiene_ok=not hygiene_issues,
        hygiene_issues=tuple(hygiene_issues),
    )


@dataclass(frozen=True)
class PromotionGateResult:
    """步骤 5：预测回测、学习包检查及人工签认，单列独立回归证据状态。"""

    pack_id: str
    skill_id: str
    promotion_status: PromotionStatus
    gate_backtest_ok: bool
    gate_regression_ok: bool | None
    gate_hygiene_ok: bool
    gate_human_signoff_ok: bool
    approved_by: str | None
    approval_reason: str
    rollback_to_version: str
    active_version: str
    reasons: tuple[str, ...]
    regression_status: str = "not_run"

    def to_dict(self) -> dict[str, Any]:
        return {
            "regression_status": self.regression_status,
            "pack_id": self.pack_id,
            "skill_id": self.skill_id,
            "promotion_status": self.promotion_status,
            "gate_backtest_ok": self.gate_backtest_ok,
            "gate_regression_ok": self.gate_regression_ok,
            "gate_hygiene_ok": self.gate_hygiene_ok,
            "gate_human_signoff_ok": self.gate_human_signoff_ok,
            "approved_by": self.approved_by,
            "approval_reason": self.approval_reason,
            "rollback_to_version": self.rollback_to_version,
            "active_version": self.active_version,
            "reasons": list(self.reasons),
        }


def evaluate_promotion_gate(
    pack: CandidateLearningPack,
    *,
    backtest_report: TimeSplitBacktestReport,
    regression_passed: bool | None = None,
    approved_by: str | None = None,
    approval_reason: str = "",
) -> PromotionGateResult:
    """旧调用方可报告失败。孤立布尔值不构成与候选绑定的回归证据。"""
    g_bt = backtest_report.gate_status == "passed"
    g_reg = False if regression_passed is False else None
    regression_status = (
        "reported_failure"
        if g_reg is False
        else "reported_unverified"
        if regression_passed is True
        else "not_run"
    )
    reasons = [
        "本次未运行自动化回归套件，无独立回归通过证据。"
        if regression_passed is None
        else "外部回归声明未经独立核验。"
    ]
    g_hyg = (
        pack.hygiene_ok
        and pack.auto_applied is False
        and all(
            c.usage == "hypothesis_only" and c.is_fact_override is False
            for c in pack.candidate_cases
        )
    )
    clean_approver = (approved_by or "").strip() or None
    clean_reason = approval_reason.strip()
    g_human = clean_approver is not None and bool(clean_reason)

    if backtest_report.gate_status == "insufficient_data":
        reasons.append("门禁 1 阻断：历史滚动回测样本不足（insufficient_data），禁止晋级")
        return PromotionGateResult(
            pack.pack_id,
            pack.skill_id,
            "blocked_insufficient_data",
            False,
            g_reg,
            g_hyg,
            g_human,
            clean_approver,
            clean_reason,
            pack.source_version,
            pack.source_version,
            tuple(reasons),
            regression_status,
        )
    if not g_bt:
        reasons.append("门禁 1 拒绝：候选版在时间切分回测中出现指标退化")
    if g_reg is False:
        reasons.append("外部回归报告失败，拒绝晋级")
    if not g_hyg:
        reasons.append("门禁 3 拒绝：候选学习包未通过安全/防覆写/脱敏检查")

    if not g_bt or g_reg is False or not g_hyg:
        return PromotionGateResult(
            pack.pack_id,
            pack.skill_id,
            "rejected",
            g_bt,
            g_reg,
            g_hyg,
            g_human,
            clean_approver,
            clean_reason,
            pack.source_version,
            pack.source_version,
            tuple(reasons),
            regression_status,
        )

    if not g_human:
        reasons.append("仅预测回测和学习包检查通过，仍须负责人复核并签认，不自动生效")
        return PromotionGateResult(
            pack.pack_id,
            pack.skill_id,
            "ready_for_human_approval",
            True,
            g_reg,
            True,
            False,
            None,
            "",
            pack.source_version,
            pack.source_version,
            tuple(reasons),
            regression_status,
        )

    reasons.append(
        f"预测回测和学习包检查通过，由 {clean_approver} 显式签认晋级至 {pack.target_version}，"
        f"保留一键回滚锚点 {pack.source_version}"
    )
    return PromotionGateResult(
        pack.pack_id,
        pack.skill_id,
        "promoted_with_rollback_anchor",
        True,
        g_reg,
        True,
        True,
        clean_approver,
        clean_reason,
        pack.source_version,
        pack.target_version,
        tuple(reasons),
        regression_status,
    )


def run_flywheel_demo() -> dict[str, Any]:
    """端到端飞轮流程验证演示（明确标注为模拟数据，非真实业务验收）。"""
    snaps = (
        DiagnosisSnapshot(
            "SNAP-SIM-01",
            "apparent_churn_hidden_blocker",
            "1.0.0",
            "CASE-1",
            date(2026, 10, 15),
            "ar_lock_check",
            "reconcile_ar_and_unlock",
            "supported",
            {"reorder_gap_signal": "fail", "ar_lock_check": "fail"},
            "b2b_wholesale_supply",
            "sha-sim-01",
            "simulated",
        ),
        DiagnosisSnapshot(
            "SNAP-SIM-02",
            "apparent_churn_hidden_blocker",
            "1.0.0",
            "CASE-2",
            date(2026, 10, 18),
            "reorder_gap_signal",
            "rep_follow_up_churn",
            "supported",
            {"reorder_gap_signal": "fail", "ar_lock_check": "pass"},
            "b2b_wholesale_supply",
            "sha-sim-02",
            "simulated",
        ),
    )
    fbs = (
        FeedbackRecord(
            "FB-SIM-01",
            "SNAP-SIM-01",
            "fin-1",
            "finance",
            date(2026, 10, 22),
            "adopted",
            "improved",
            verified_doc_ref="PAY-20261021-01",
        ),
        FeedbackRecord(
            "FB-SIM-02",
            "SNAP-SIM-02",
            "rep-1",
            "sales",
            date(2026, 10, 24),
            "reclassified",
            "false_positive",
            actual_fault_stage="none_detected",
            actual_reason="门店因市政道路施工临时停业两周，非竞品切货流失",
        ),
    )
    pack = synthesize_candidate_learning(
        snaps,
        fbs,
        skill_id="apparent_churn_hidden_blocker",
        source_version="1.0.0",
        target_version="1.1.0",
    )
    bt_items = (
        TimeSplitBacktestItem(
            "BT-1",
            date(2026, 10, 10),
            date(2026, 10, 25),
            "ar_lock_check",
            True,
            "reorder_gap_signal",
            True,
            "ar_lock_check",
            True,
            True,
        ),
        TimeSplitBacktestItem(
            "BT-2",
            date(2026, 10, 12),
            date(2026, 10, 26),
            "overstock_digest_check",
            False,
            "reorder_gap_signal",
            True,
            "overstock_digest_check",
            False,
            False,
        ),
        TimeSplitBacktestItem(
            "BT-3",
            date(2026, 10, 14),
            date(2026, 10, 28),
            "return_dispute_check",
            True,
            "reorder_gap_signal",
            True,
            "return_dispute_check",
            True,
            True,
        ),
        TimeSplitBacktestItem(
            "BT-4",
            date(2026, 10, 16),
            date(2026, 10, 30),
            "reorder_gap_signal",
            True,
            "reorder_gap_signal",
            True,
            "reorder_gap_signal",
            True,
            True,
        ),
        TimeSplitBacktestItem(
            "BT-5",
            date(2026, 10, 18),
            date(2026, 11, 2),
            "none_detected",
            False,
            "none_detected",
            False,
            "none_detected",
            False,
            False,
        ),
    )
    bt = run_time_split_backtest(
        "apparent_churn_hidden_blocker",
        bt_items,
        cutoff_date=date(2026, 10, 20),
        min_samples=5,
        data_authenticity="simulated",
    )
    gate_before_signoff = evaluate_promotion_gate(pack, backtest_report=bt)
    # 演示外环：当连续 3 条脱敏一线改判指向既有技能未覆盖的新盲区时，自动起草锁审孵化提案
    incubation_fbs = (
        *fbs,
        FeedbackRecord(
            "FB-SIM-03",
            "SNAP-SIM-02",
            "rep-2",
            "sales",
            date(2026, 10, 25),
            "reclassified",
            "false_positive",
            actual_fault_stage="municipal_road_closure",
            actual_reason="门店门前市政道路封闭施工导致客流断档，属外部临时停摆",
        ),
        FeedbackRecord(
            "FB-SIM-04",
            "SNAP-SIM-02",
            "rep-3",
            "sales",
            date(2026, 10, 26),
            "reclassified",
            "false_positive",
            actual_fault_stage="municipal_road_closure",
            actual_reason="片区主干道围挡修路影响配送与进店，并非竞品切货",
        ),
        FeedbackRecord(
            "FB-SIM-05",
            "SNAP-SIM-02",
            "ops-1",
            "ops",
            date(2026, 10, 27),
            "reclassified",
            "false_positive",
            actual_fault_stage="municipal_road_closure",
            actual_reason="核实路段市政修路临时歇业两周，建议前置排除道路封控噪声",
        ),
    )
    incub_proposals = synthesize_tool_incubation_proposals(
        snaps, incubation_fbs, min_cluster_feedbacks=3
    )
    return {
        "data_authenticity": "simulated",
        "is_business_acceptance": False,
        "notice": "本演示使用标明模拟数据验证双层自优化飞轮全链路，未签认前绝不自动修改线上版本。",
        "candidate_learning_pack": pack.to_dict(),
        "tool_incubation_proposals": [p.to_dict() for p in incub_proposals],
        "time_split_backtest": bt.to_dict(),
        "promotion_gate": gate_before_signoff.to_dict(),
    }


@dataclass(frozen=True)
class AlgorithmCandidateProposal:
    """经离线多店实证与评审通过的候选算法提案（严格锁审，绝不绕过四门禁改线上默认值）。"""

    proposal_id: str
    title: str
    target_skill_id: str
    target_module: str
    param_name: str
    direction: Literal["tighten", "relax", "keep"]
    current_production_default: str
    proposed_default: str
    shadow_toggle: str
    evidence_scope: str
    evidence_strength: str
    replication_required: bool
    supporting_store_count: int
    evidence_summary: str
    caveats: tuple[str, ...]
    rollout_plan: str
    status: Literal["pending_human_promotion"] = "pending_human_promotion"
    auto_applied: Literal[False] = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "title": self.title,
            "target_skill_id": self.target_skill_id,
            "target_module": self.target_module,
            "param_name": self.param_name,
            "direction": self.direction,
            "current_production_default": self.current_production_default,
            "proposed_default": self.proposed_default,
            "shadow_toggle": self.shadow_toggle,
            "evidence_scope": self.evidence_scope,
            "evidence_strength": self.evidence_strength,
            "replication_required": self.replication_required,
            "supporting_store_count": self.supporting_store_count,
            "evidence_summary": self.evidence_summary,
            "caveats": list(self.caveats),
            "rollout_plan": self.rollout_plan,
            "status": self.status,
            "auto_applied": self.auto_applied,
        }


@dataclass(frozen=True)
class RejectedAlgorithmGuardrail:
    """经实证淘汰或暂缓的算法防呆条目（避免后续迭代重复引入无效或负收益因子）。"""

    guardrail_id: str
    topic: str
    decision: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "guardrail_id": self.guardrail_id,
            "topic": self.topic,
            "decision": self.decision,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class CandidateProposalRegistry:
    """已校验的脱敏候选算法提案注册包（只读、零自动生效、可直连四门禁）。"""

    schema_version: str
    pack_id: str
    source_report_ref: str
    proposals: tuple[AlgorithmCandidateProposal, ...]
    rejected_or_deferred_guardrails: tuple[RejectedAlgorithmGuardrail, ...]
    hygiene_ok: bool
    hygiene_issues: tuple[str, ...]
    status: Literal["pending_human_promotion"] = "pending_human_promotion"
    auto_applied: Literal[False] = False
    production_defaults_modified: Literal[False] = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "pack_id": self.pack_id,
            "source_report_ref": self.source_report_ref,
            "status": self.status,
            "auto_applied": self.auto_applied,
            "production_defaults_modified": self.production_defaults_modified,
            "hygiene_ok": self.hygiene_ok,
            "hygiene_issues": list(self.hygiene_issues),
            "proposals": [p.to_dict() for p in self.proposals],
            "rejected_or_deferred_guardrails": [
                g.to_dict() for g in self.rejected_or_deferred_guardrails
            ],
        }


def load_candidate_algorithm_proposals(
    path: Path | None = None,
) -> CandidateProposalRegistry:
    """加载并强校验脱敏候选算法提案 YAML（严防 PII、媒体废话、越权自动生效与统计夸大）。"""
    target = path if path is not None else DEFAULT_CANDIDATE_PROPOSALS_PATH
    raw = load_strict_yaml(target)

    if raw.get("auto_applied") is not False:
        raise ValueError(f"{target.name}: auto_applied 必须显式为 false，严禁自动生效")
    if raw.get("production_defaults_modified") is not False:
        raise ValueError(
            f"{target.name}: production_defaults_modified 必须显式为 false，严禁直接改生产默认值"
        )
    if str(raw.get("status") or "").strip() != "pending_human_promotion":
        raise ValueError(f"{target.name}: status 必须为 pending_human_promotion")

    raw_props = raw.get("proposals")
    if not isinstance(raw_props, list) or not raw_props:
        raise ValueError(f"{target.name}: proposals 必须为非空列表")

    hygiene_issues: list[str] = []
    proposals: list[AlgorithmCandidateProposal] = []
    for item in raw_props:
        if not isinstance(item, dict):
            raise ValueError(f"{target.name}: proposals 元素必须为对象")
        pid = str(item["proposal_id"]).strip()
        direction = str(item.get("direction") or "tighten").strip()
        if direction not in ("tighten", "relax", "keep"):
            raise ValueError(f"{target.name}: {pid} direction 非法: {direction!r}")
        ev_scope = str(item["evidence_scope"]).strip()
        rep_req = bool(item.get("replication_required", True))
        ev_summary = str(item["evidence_summary"]).strip()
        caveats = tuple(str(c).strip() for c in (item.get("caveats") or []) if str(c).strip())
        rollout = str(item["rollout_plan"]).strip()
        title = str(item["title"]).strip()

        for field_label, text_val in (
            ("title", title),
            ("evidence_summary", ev_summary),
            ("rollout_plan", rollout),
            *((f"caveat_{i}", c) for i, c in enumerate(caveats, 1)),
        ):
            if _PII_RE.search(text_val):
                hygiene_issues.append(f"{pid}.{field_label} 含疑似个人联系方式 PII")
            if _MONEY_RE.search(text_val):
                hygiene_issues.append(f"{pid}.{field_label} 含具体金额字段，须脱敏")
            if not lint_media_fluff(text_val).ok:
                hygiene_issues.append(f"{pid}.{field_label} 含违禁媒体空话或无出处收益承诺")
            if rep_req and ev_scope == "c_end_single_season_prior" and _OVERCLAIM_RE.search(
                text_val
            ):
                hygiene_issues.append(
                    f"{pid}.{field_label} 对单季先验使用了禁止的统计显著夸大措辞"
                )

        proposals.append(
            AlgorithmCandidateProposal(
                proposal_id=pid,
                title=title,
                target_skill_id=str(item["target_skill_id"]).strip(),
                target_module=str(item["target_module"]).strip(),
                param_name=str(item["param_name"]).strip(),
                direction=direction,  # type: ignore[arg-type]
                current_production_default=str(item["current_production_default"]).strip(),
                proposed_default=str(item["proposed_default"]).strip(),
                shadow_toggle=str(item["shadow_toggle"]).strip(),
                evidence_scope=ev_scope,
                evidence_strength=str(item["evidence_strength"]).strip(),
                replication_required=rep_req,
                supporting_store_count=int(item["supporting_store_count"]),
                evidence_summary=ev_summary,
                caveats=caveats,
                rollout_plan=rollout,
            )
        )

    guardrails: list[RejectedAlgorithmGuardrail] = []
    for g in raw.get("rejected_or_deferred_guardrails") or []:
        if not isinstance(g, dict):
            continue
        guardrails.append(
            RejectedAlgorithmGuardrail(
                guardrail_id=str(g["guardrail_id"]).strip(),
                topic=str(g["topic"]).strip(),
                decision=str(g["decision"]).strip(),
                reason=str(g["reason"]).strip(),
            )
        )

    return CandidateProposalRegistry(
        schema_version=str(raw["schema_version"]).strip(),
        pack_id=str(raw["pack_id"]).strip(),
        source_report_ref=str(raw["source_report_ref"]).strip(),
        proposals=tuple(proposals),
        rejected_or_deferred_guardrails=tuple(guardrails),
        hygiene_ok=not hygiene_issues,
        hygiene_issues=tuple(hygiene_issues),
    )


def build_candidate_learning_pack_from_proposals(
    registry: CandidateProposalRegistry,
    *,
    skill_id: str = "demand_smoothing_and_reorder",
    source_version: str = "1.0.0",
    target_version: str = "1.1.0-shadow",
) -> CandidateLearningPack:
    """将脱敏候选算法提案封装为标准 CandidateLearningPack，强制经四门禁人审晋级。"""
    cases: list[CandidateMechanismCase] = []
    t_props: list[ThresholdProposal] = []
    for p in registry.proposals:
        caveat_note = "；".join(p.caveats[:2]) if p.caveats else "待跨季与首客 ERP 复现验证"
        cases.append(
            CandidateMechanismCase(
                candidate_case_id=p.proposal_id,
                skill_id=skill_id,
                broken_stage=p.param_name,
                stage_vector={
                    "evidence_scope": p.evidence_scope,
                    "shadow_toggle": p.shadow_toggle,
                    "replication_required": "true" if p.replication_required else "false",
                },
                channel_pattern="c_end_to_b_end_prior_transfer",
                lesson_kind="verified_hit",
                candidate_explanation=f"{p.title}：{p.evidence_summary}",
                counter_example_note=f"适用边界与待复现声明：{caveat_note}",
                source_feedback_ids=(registry.source_report_ref, p.proposal_id),
            )
        )
        t_props.append(
            ThresholdProposal(
                param_name=p.param_name,
                direction=p.direction,
                rationale=(
                    f"现行默认={p.current_production_default} -> 候选默认={p.proposed_default} "
                    f"（灰度开关={p.shadow_toggle}）；{p.rollout_plan}"
                ),
                supporting_feedback_count=p.supporting_store_count,
            )
        )
    return CandidateLearningPack(
        pack_id=registry.pack_id,
        skill_id=skill_id,
        source_version=source_version,
        target_version=target_version,
        candidate_cases=tuple(cases),
        threshold_proposals=tuple(t_props),
        hygiene_ok=registry.hygiene_ok,
        hygiene_issues=registry.hygiene_issues,
    )


def build_backtest_report_from_erp_rolling(
    erp_report: ERPBacktestReport,
    *,
    skill_id: str = "demand_smoothing_and_reorder",
    candidate_strategy_id: str | None = None,
    baseline_strategy_id: str | None = None,
    min_samples: int = 5,
) -> TimeSplitBacktestReport:
    """桥接器：将 FB-WO-02 ERP 历史滚动回测结果转为标准 TimeSplitBacktestReport 直连四门禁。"""
    base_sid = baseline_strategy_id or erp_report.baseline_strategy_id
    cand_sid = (
        candidate_strategy_id or erp_report.recommended_shadow_strategy_id or "ewma_hl7_shadow"
    )
    base_s = erp_report.strategy_by_id(base_sid)
    cand_s = erp_report.strategy_by_id(cand_sid)

    auth_map: dict[str, DataAuthenticity] = {
        "erp_live_readonly": "erp_only_partial",
        "erp_sanitized_snapshot": "desensitized_historical_case",
        "simulated": "simulated",
    }
    mapped_auth: DataAuthenticity = auth_map.get(erp_report.data_authenticity, "simulated")
    cutoff = (
        erp_report.folds[-1].cutoff_date
        if erp_report.folds
        else (erp_report.history_end or date.today())
    )
    n = erp_report.active_pair_observations

    def _to_policy_metrics(s: Any) -> PolicyBacktestMetrics:
        if s is None:
            return PolicyBacktestMetrics(0, None, None, None, None)
        # fault_precision 复用 Top-K 命中率，false_positive_rate 复用 WMAPE（越小越优）
        return PolicyBacktestMetrics(
            total_samples=s.evaluated_pairs,
            fault_precision=s.topk_hit_rate,
            false_positive_rate=s.wmape,
            restraint_accuracy=s.topk_coverage_rate,
            action_effectiveness=None,
        )

    base_m = _to_policy_metrics(base_s)
    cand_m = _to_policy_metrics(cand_s)
    reasons: list[str] = [*erp_report.reasons, "ERP 滚动回测只比较预测表现，经营改善未验证"]

    gate_status: BacktestGateStatus
    if (
        erp_report.gate_status == "insufficient_data"
        or erp_report.regime_break_detected
        or n < min_samples
        or base_s is None
        or cand_s is None
        or base_s.wmape is None
        or cand_s.wmape is None
    ):
        gate_status = "insufficient_data"
        if n < min_samples:
            reasons.append(f"ERP 滚动回测样本 {n} 条低于最小门槛 {min_samples} 条")
    elif cand_s.wmape <= base_s.wmape:
        gate_status = "passed"
        reasons.append(
            f"策略 {cand_sid} 在 ERP 不重叠滚动折上 WMAPE={cand_s.wmape} "
            f"<= 基线 {base_sid} WMAPE={base_s.wmape}（跨店一致 {cand_s.store_win_ratio}）"
        )
    else:
        gate_status = "failed"
        reasons.append(
            f"策略 {cand_sid} 在 ERP 不重叠滚动折上 WMAPE={cand_s.wmape} "
            f"高于基线 {base_sid} WMAPE={base_s.wmape}（退化拦截）"
        )

    return TimeSplitBacktestReport(
        skill_id=skill_id,
        cutoff_date=cutoff,
        min_samples=min_samples,
        sample_count=n,
        gate_status=gate_status,
        baseline_metrics=base_m,
        candidate_metrics=cand_m,
        reasons=tuple(dict.fromkeys(reasons)),
        data_authenticity=mapped_auth,
        is_business_acceptance=False,
        embargo_days=erp_report.embargo_days,
        min_horizon_days=erp_report.horizon_days,
        metric_scope=erp_report.metric_scope,
        regime_break_detected=erp_report.regime_break_detected,
        candidate_strategy_id=cand_sid,
        baseline_strategy_id=base_sid,
    )
