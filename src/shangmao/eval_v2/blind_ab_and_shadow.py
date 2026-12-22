"""V2-WO-07（对应蓝图 V2-WO-05）：真人盲选 A/B 评测、Krippendorff α 与影子运行验收工具链。

严格遵守 V2.0 规划 §4.3 与 §6.1：
1. 彻底移除 2~3 家客户下数学不可证伪的 SSR KS/Spearman 门禁，改用真人盲选 A/B：
   - 确定性种子随机左右序（消除位置偏置），盲选包与对照密钥物理分离；
   - 显式保留「两条都不能用（neither_usable）」选项与结构化错账/无单/空话原因分类；
   - 精确计算名义量表 Krippendorff's α（支持多评分人、缺失值与任意类别）；
   - 严格先过一致性门禁（α >= 0.40）再看候选胜率，α 不达标直接阻断判 `blocked_low_reliability`；
2. 首客影子运行月度验收报告（DB 严格 RLS）：
   - 对平与凭据守恒（`metric_recalc_diffs` + `audit_voucher_conservation`，空库绝不假通过）；
   - 行动闭环质量（A 级行动数据自动关闭率 >= 80%，忽略记录带原因率 >= 90%）；
   - FDE 真实投入人时（`fde_effort_logs` onboarding p50 <= 30m / p90 <= 45m / 累计 <= 4h，
     周维护均值 <= 0.5h）；
3. 本地离线跨模型 Hold-out 回归汇总门禁（§6.1 V2-WO-04）：
   - 红线 0 失败、>= 2 个非智谱模型 Hold-out 提升且扰动下降 <= 5pp。
"""

from __future__ import annotations

import calendar
import hashlib
import json
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.finance.v2_wave1 import audit_voucher_conservation
from shangmao.reconcile.calendar_evidence import calendar_evidence
from shangmao.reconcile.metrics import gross_profit_one_cents, net_sales_cents

if TYPE_CHECKING:
    from shangmao.eval_v2.toggle_and_holdout import LocalHoldoutEvalReport

_FINANCE_ROLES: frozenset[str] = frozenset({"boss", "finance", "admin"})
_MONTH_RE = re.compile(r"^\d{4}-(?:0[1-9]|1[0-2])$")
VALID_BLIND_CHOICES: frozenset[str] = frozenset({"left", "right", "tie", "neither_usable"})
VALID_ERROR_REASONS: frozenset[str] = frozenset(
    {
        "wrong_number",
        "missing_evidence_doc",
        "wrong_event_binding",
        "fluff_no_entity",
        "role_leak",
        "other",
    }
)


def _require_text(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} 必须是非空字符串")
    return value.strip()


def _require_decimal(value: Decimal | int | str, name: str) -> Decimal:
    if isinstance(value, (bool, float)):
        raise ValueError(f"{name} 禁止 float/bool，请使用 Decimal 或 int")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{name} 不是合法 Decimal: {value!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"{name} 不能为 NaN 或 Inf")
    return dec


def _require_rls_admin(session: Session, tenant_id: str) -> tuple[str, str, str]:
    t_id = _require_text(tenant_id, "tenant_id")
    row = session.execute(
        text(
            "SELECT current_setting('app.tenant_id', true),"
            "       current_setting('app.role', true),"
            "       current_setting('app.user_id', true)"
        )
    ).one()
    s_tenant = str(row[0] or "").strip()
    s_role = str(row[1] or "").strip()
    s_user = str(row[2] or "").strip()
    if not s_tenant or not s_role or not s_user:
        raise PermissionError("RLS 会话上下文缺失")
    if s_tenant != t_id:
        raise PermissionError(f"租户上下文不匹配：会话 {s_tenant!r} != 入参 {t_id!r}")
    if s_role not in _FINANCE_ROLES:
        raise PermissionError(f"仅老板/财务/管理员可运行影子运行验收报告，拒绝角色 {s_role!r}")
    return s_tenant, s_role, s_user


# ---------------------------------------------------------------- 1) 真人盲选 A/B 与 Krippendorff α


@dataclass(frozen=True)
class BlindABSourcePair:
    """盲选生成前的原始 A/B 对照样本（基线 vs 候选）。"""

    pair_id: str
    prompt: str
    context_summary: str
    baseline_model_id: str
    candidate_model_id: str
    baseline_response: str
    candidate_response: str
    domain_tag: str = "general"


@dataclass(frozen=True)
class BlindABRaterItem:
    """发给真人评分员的盲选题面（零模型标签、随机左右序）。"""

    pair_id: str
    prompt: str
    context_summary: str
    left_response: str
    right_response: str
    domain_tag: str


@dataclass(frozen=True)
class BlindABKeyEntry:
    """仅评估系统持有的盲选对照密钥（与评分表物理分离）。"""

    pair_id: str
    left_side: str  # "baseline" | "candidate"
    right_side: str  # "candidate" | "baseline"
    baseline_model_id: str
    candidate_model_id: str


@dataclass(frozen=True)
class BlindABPack:
    """完整盲选包：可拆出盲选题单给真人，并在回收评分后按密钥揭盲计分。"""

    pack_id: str
    seed: int
    created_date: date
    rater_items: tuple[BlindABRaterItem, ...]
    key_entries: tuple[BlindABKeyEntry, ...]
    manifest_sha256: str


@dataclass(frozen=True)
class BlindABRating:
    """真人评分员提交的一条盲选记录（含「两条都不能用」与错因分类）。"""

    pair_id: str
    rater_id: str
    choice: str  # "left" | "right" | "tie" | "neither_usable"
    error_reasons: tuple[str, ...] = ()
    note: str = ""

    def __post_init__(self) -> None:
        clean_pair = _require_text(self.pair_id, "pair_id")
        clean_rater = _require_text(self.rater_id, "rater_id")
        clean_choice = _require_text(self.choice, "choice")
        if clean_choice not in VALID_BLIND_CHOICES:
            raise ValueError(
                f"choice 必须是 {sorted(VALID_BLIND_CHOICES)} 之一，收到 {self.choice!r}"
            )
        clean_reasons: list[str] = []
        for reason in self.error_reasons:
            r_clean = _require_text(reason, "error_reason")
            if r_clean not in VALID_ERROR_REASONS:
                raise ValueError(
                    f"未知错误原因 {reason!r}，允许枚举：{sorted(VALID_ERROR_REASONS)}"
                )
            clean_reasons.append(r_clean)
        object.__setattr__(self, "pair_id", clean_pair)
        object.__setattr__(self, "rater_id", clean_rater)
        object.__setattr__(self, "choice", clean_choice)
        object.__setattr__(self, "error_reasons", tuple(clean_reasons))


@dataclass(frozen=True)
class BlindABEvaluationReport:
    """真人盲选 A/B 验收报告（先过 Krippendorff α 一致性门禁，再看胜率）。"""

    pack_id: str
    total_pairs: int
    rated_pair_count: int
    rater_count: int
    total_ratings: int
    candidate_wins: int
    baseline_wins: int
    ties: int
    neither_usable_count: int
    candidate_win_rate_all: Decimal | None
    candidate_win_rate_decisive: Decimal | None
    neither_usable_rate: Decimal | None
    krippendorff_alpha: Decimal | None
    min_alpha_threshold: Decimal
    min_win_rate_threshold: Decimal
    alpha_gate_passed: bool
    gate_status: str  # "passed" | "blocked_low_reliability" | "failed_win_rate" | "insufficient"
    error_reason_counts: dict[str, int]
    disclosures: tuple[str, ...]


def _compute_blind_pack_sha256(
    pack_id: str,
    seed: int,
    created_date: date,
    rater_items: Sequence[BlindABRaterItem],
    key_entries: Sequence[BlindABKeyEntry],
) -> str:
    """对题面内容、模型标识与左右对照密钥做全量 SHA-256 存证，防止调包篡改。"""
    canonical = json.dumps(
        {
            "pack_id": pack_id,
            "seed": seed,
            "created_date": created_date.isoformat(),
            "rater_items": [
                (
                    it.pair_id,
                    it.prompt,
                    it.context_summary,
                    it.left_response,
                    it.right_response,
                    it.domain_tag,
                )
                for it in rater_items
            ],
            "keys": [
                (
                    k.pair_id,
                    k.left_side,
                    k.right_side,
                    k.baseline_model_id,
                    k.candidate_model_id,
                )
                for k in key_entries
            ],
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_blind_ab_pack(
    pack_id: str,
    pairs: Sequence[BlindABSourcePair],
    *,
    seed: int = 2026,
    created_date: date | None = None,
) -> BlindABPack:
    """使用确定性哈希种子随机打乱左右展示顺序，生成完全盲选评分包。"""
    pid = _require_text(pack_id, "pack_id")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("seed 必须是整数")
    if not pairs:
        raise ValueError("pairs 不能为空")

    seen_ids: set[str] = set()
    rater_items: list[BlindABRaterItem] = []
    key_entries: list[BlindABKeyEntry] = []

    for pair in pairs:
        p_id = _require_text(pair.pair_id, "pair_id")
        if p_id in seen_ids:
            raise ValueError(f"存在重复 pair_id: {p_id!r}")
        seen_ids.add(p_id)
        digest = hashlib.sha256(f"{seed}:{pid}:{p_id}".encode()).digest()
        candidate_on_left = (digest[0] & 1) == 1
        if candidate_on_left:
            left_resp, right_resp = pair.candidate_response, pair.baseline_response
            left_side, right_side = "candidate", "baseline"
        else:
            left_resp, right_resp = pair.baseline_response, pair.candidate_response
            left_side, right_side = "baseline", "candidate"
        rater_items.append(
            BlindABRaterItem(
                pair_id=p_id,
                prompt=pair.prompt,
                context_summary=pair.context_summary,
                left_response=left_resp,
                right_response=right_resp,
                domain_tag=pair.domain_tag,
            )
        )
        key_entries.append(
            BlindABKeyEntry(
                pair_id=p_id,
                left_side=left_side,
                right_side=right_side,
                baseline_model_id=pair.baseline_model_id,
                candidate_model_id=pair.candidate_model_id,
            )
        )

    eff_day = created_date or datetime.now(ZoneInfo("Asia/Shanghai")).date()
    sha = _compute_blind_pack_sha256(pid, seed, eff_day, rater_items, key_entries)
    return BlindABPack(
        pack_id=pid,
        seed=seed,
        created_date=eff_day,
        rater_items=tuple(rater_items),
        key_entries=tuple(key_entries),
        manifest_sha256=sha,
    )


def compute_krippendorff_alpha_nominal(
    ratings_by_item: Mapping[str, Mapping[str, str]],
) -> tuple[Decimal | None, str | None]:
    """精确计算名义量表（nominal）Krippendorff's α（支持任意评委数与缺失值）。

    仅保留至少有 2 位评分员作答的条目（m_u >= 2）。返回 `(alpha, disclosure)`。
    """
    pairable_units: list[Counter[str]] = []
    marginal: Counter[str] = Counter()
    total_n = 0

    for _item_id, rater_map in ratings_by_item.items():
        vals = [str(v) for v in rater_map.values() if v is not None and str(v).strip()]
        m_u = len(vals)
        if m_u < 2:
            continue
        counts = Counter(vals)
        pairable_units.append(counts)
        marginal.update(counts)
        total_n += m_u

    if len(pairable_units) < 2 or total_n < 2:
        return None, "具备 2 人及以上重叠评分的样本不足 2 题，无法计算 Krippendorff's α"

    with localcontext() as ctx:
        ctx.prec = 28
        obs_sum = Decimal("0")
        for counts in pairable_units:
            m_u = sum(counts.values())
            disagree_pairs = sum(c * (m_u - c) for c in counts.values())
            obs_sum += Decimal(disagree_pairs) / Decimal(m_u - 1)
        d_o = obs_sum / Decimal(total_n)

        exp_pairs = sum(n_c * (total_n - n_c) for n_c in marginal.values())
        d_e = Decimal(exp_pairs) / Decimal(total_n * (total_n - 1))

        if d_e == 0:
            # 按 Krippendorff α 定义，D_e == 0 时 0/0 未定义，严禁伪装成 1.0000 放行
            return (
                None,
                "所有重叠样本均为同一单一选择（D_e=0），Krippendorff α 数学未定义，无法放行",
            )

        alpha = (Decimal("1") - (d_o / d_e)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        return alpha, None


def evaluate_blind_ab(
    pack: BlindABPack,
    ratings: Sequence[BlindABRating],
    *,
    min_alpha: Decimal = Decimal("0.4000"),
    min_candidate_win_rate: Decimal = Decimal("0.5500"),
    min_raters: int = 2,
    min_overlap_coverage_ratio: Decimal = Decimal("0.8000"),
) -> BlindABEvaluationReport:
    """按密钥揭盲计分：先校验清单哈希与覆盖配额，再过 Krippendorff α，最后看候选胜率。"""
    alpha_thr = _require_decimal(min_alpha, "min_alpha")
    if alpha_thr <= Decimal("0") or alpha_thr > Decimal("1"):
        raise ValueError(f"min_alpha 必须位于 (0, 1]，收到 {alpha_thr}")
    win_thr = _require_decimal(min_candidate_win_rate, "min_candidate_win_rate")
    if win_thr <= Decimal("0") or win_thr > Decimal("1"):
        raise ValueError(f"min_candidate_win_rate 必须位于 (0, 1]，收到 {win_thr}")
    cov_thr = _require_decimal(min_overlap_coverage_ratio, "min_overlap_coverage_ratio")
    if cov_thr <= Decimal("0") or cov_thr > Decimal("1"):
        raise ValueError(f"min_overlap_coverage_ratio 必须位于 (0, 1]，收到 {cov_thr}")
    if isinstance(min_raters, bool) or not isinstance(min_raters, int) or min_raters < 2:
        raise ValueError("min_raters 必须是 >= 2 的整数")

    expected_sha = _compute_blind_pack_sha256(
        pack.pack_id, pack.seed, pack.created_date, pack.rater_items, pack.key_entries
    )
    if pack.manifest_sha256 != expected_sha:
        raise ValueError("盲选包 manifest_sha256 校验失败，疑似题面或密钥被篡改，拒绝计分")

    key_map = {k.pair_id: k for k in pack.key_entries}

    ratings_by_item: dict[str, dict[str, str]] = {}
    raters: set[str] = set()
    cand_wins = 0
    base_wins = 0
    ties = 0
    neither = 0
    error_counts: Counter[str] = Counter()
    disclosures: list[str] = []

    for r in ratings:
        if r.pair_id not in key_map:
            raise ValueError(f"评分记录引用未知 pair_id: {r.pair_id!r}")
        item_bucket = ratings_by_item.setdefault(r.pair_id, {})
        if r.rater_id in item_bucket:
            raise ValueError(f"同一评分员 {r.rater_id!r} 重复评价同一题 {r.pair_id!r}")

        key_entry = key_map[r.pair_id]
        if r.choice == "left":
            canonical_label = key_entry.left_side
        elif r.choice == "right":
            canonical_label = key_entry.right_side
        else:
            canonical_label = r.choice

        item_bucket[r.rater_id] = canonical_label
        raters.add(r.rater_id)
        if canonical_label == "candidate":
            cand_wins += 1
        elif canonical_label == "baseline":
            base_wins += 1
        elif canonical_label == "tie":
            ties += 1
        else:
            neither += 1

        for reason in r.error_reasons:
            error_counts[reason] += 1

    total_r = cand_wins + base_wins + ties + neither
    decisive = cand_wins + base_wins
    with localcontext() as ctx:
        ctx.prec = 28
        win_all = (
            (Decimal(cand_wins) / Decimal(total_r)).quantize(
                Decimal("0.0001"), rounding=ROUND_HALF_UP
            )
            if total_r > 0
            else None
        )
        win_dec = (
            (Decimal(cand_wins) / Decimal(decisive)).quantize(
                Decimal("0.0001"), rounding=ROUND_HALF_UP
            )
            if decisive > 0
            else None
        )
        neither_rate = (
            (Decimal(neither) / Decimal(total_r)).quantize(
                Decimal("0.0001"), rounding=ROUND_HALF_UP
            )
            if total_r > 0
            else None
        )

    alpha, alpha_disc = compute_krippendorff_alpha_nominal(ratings_by_item)
    if alpha_disc:
        disclosures.append(alpha_disc)

    overlap_pairs = sum(1 for rmap in ratings_by_item.values() if len(rmap) >= 2)
    total_pairs = len(pack.rater_items)
    overlap_cov = (
        (Decimal(overlap_pairs) / Decimal(total_pairs)).quantize(
            Decimal("0.0001"), rounding=ROUND_HALF_UP
        )
        if total_pairs > 0
        else Decimal("0")
    )
    quorum_met = len(raters) >= min_raters and overlap_cov >= cov_thr

    alpha_passed = quorum_met and alpha is not None and alpha >= alpha_thr
    if total_r == 0 or not quorum_met or alpha is None:
        gate_status = "insufficient"
        if not quorum_met:
            disclosures.append(
                f"盲选回收未达法定配额：评委数 {len(raters)}/{min_raters}，"
                f"双人重叠题覆盖率 {overlap_pairs}/{total_pairs} ({overlap_cov:.1%}) < "
                f"要求 {cov_thr:.1%}，禁止以残缺样本放行"
            )
        else:
            disclosures.append("盲选重叠评分样本不足或 α 未定义，未达到验收门禁条件")
    elif not alpha_passed:
        gate_status = "blocked_low_reliability"
        disclosures.append(
            f"Krippendorff α = {alpha} < 门禁 {alpha_thr}：评委间一致性不足，"
            "直接阻断放行（严禁在低一致性下采信胜率结论）"
        )
    elif win_all is not None and win_all >= win_thr:
        gate_status = "passed"
        disclosures.append(
            f"通过覆盖配额（{overlap_pairs}/{total_pairs} 重叠，{len(raters)} 评委）、"
            f"一致性门禁（α={alpha} ≥ {alpha_thr}）与全量胜率门禁"
            f"（候选胜率 {win_all:.2%} ≥ {win_thr:.2%}，「都不能用」占比 {neither_rate:.2%}）"
        )
    else:
        gate_status = "failed_win_rate"
        disclosures.append(
            f"一致性通过（α={alpha}），但候选全量胜率 {win_all} 未达门槛 {win_thr}"
            f"（「都不能用」占比 {neither_rate} 已计入分母）"
        )

    return BlindABEvaluationReport(
        pack_id=pack.pack_id,
        total_pairs=len(pack.rater_items),
        rated_pair_count=len(ratings_by_item),
        rater_count=len(raters),
        total_ratings=total_r,
        candidate_wins=cand_wins,
        baseline_wins=base_wins,
        ties=ties,
        neither_usable_count=neither,
        candidate_win_rate_all=win_all,
        candidate_win_rate_decisive=win_dec,
        neither_usable_rate=neither_rate,
        krippendorff_alpha=alpha,
        min_alpha_threshold=alpha_thr,
        min_win_rate_threshold=win_thr,
        alpha_gate_passed=alpha_passed,
        gate_status=gate_status,
        error_reason_counts=dict(sorted(error_counts.items())),
        disclosures=tuple(disclosures),
    )


# ---------------------------------------------------------------- 2) 影子运行月度验收报告


@dataclass(frozen=True)
class ShadowRunGateItem:
    """单项 V2-WO-05 放行门禁核验结果。"""

    gate_id: str
    title: str
    status: str  # "passed" | "failed" | "insufficient_data"
    observed: str
    threshold: str
    detail: str


@dataclass(frozen=True)
class ShadowRunAcceptanceReport:
    """首客影子运行完整月度验收报告（对应 §6.1 V2-WO-05 Exit Gate）。"""

    tenant_id: str
    period: str
    overall_status: str  # "passed" | "failed" | "insufficient_data"
    gates: tuple[ShadowRunGateItem, ...]
    disclosures: tuple[str, ...]


def _percentile_nearest_rank(values: Sequence[int], pct: int) -> int:
    ordered = sorted(values)
    n = len(ordered)
    # nearest-rank 百分位（严格保守，不向下偷减）
    idx = max(0, min(n - 1, (pct * n + 99) // 100 - 1))
    return ordered[idx]


def _month_gate(
    session: Session, tenant: str, period: str, start: date, last: date,
    reported_net_sales_cents: int | None,
) -> ShadowRunGateItem:
    """检查同月同截点的原始冻结凭据。后补覆盖不能追认旧局部冻结。"""
    params = {"t": tenant, "p": period}
    frozen = {
        row.metric_name: row for row in session.execute(text("""
            SELECT metric_name,value_cents,cutoff_at,cost_coverage FROM metric_frozen_snapshots
            WHERE tenant_id=:t AND period=:p AND metric_name IN ('net_sales','gross_profit_one')
        """), params)
    }
    issues: list[str] = []
    failures: list[str] = []
    ps, pe = str(start), str(last + timedelta(days=1))
    cal = calendar_evidence(session, tenant, ps, pe)
    issues.extend(cal.issues)
    if len({r.cutoff_at for r in frozen.values()}) > 1:
        issues.append("两项冻结的截数时间不一致")
    for metric in ("net_sales", "gross_profit_one"):
        row = frozen.get(metric)
        if row is None:
            issues.append(f"缺冻结指标 {metric}")
            continue
        meta = row.cost_coverage if isinstance(row.cost_coverage, dict) else {}
        if cal.issues or meta.get("period_coverage") != cal.proof():
            issues.append(f"{metric} 冻结时整月覆盖未证实或版本已变化")
            continue
        if metric == "gross_profit_one":
            gp, missing, _ = gross_profit_one_cents(session, tenant, ps, pe)
            if missing or meta.get("missing_cost_lines") != 0:
                issues.append("毛利一存在待核成本")
            if row.value_cents != gp:
                issues.append("毛利一与当前账套不一致，须披露重算")
        else:
            if reported_net_sales_cents is not None:
                if type(reported_net_sales_cents) is not int:
                    raise ValueError("独立净销控制数须为整数分")
                delta = row.value_cents - reported_net_sales_cents
                if delta:
                    failures.append(f"独立净销差异 {delta} 分")
            elif meta.get("independent_match") is not True:
                issues.append("缺进场独立净销控制数")
            if row.value_cents != net_sales_cents(session, tenant, ps, pe):
                issues.append("净销与当前账套不一致，须披露重算")
    unexplained = session.execute(text("""
        SELECT diff_id,metric_name,new_value_cents-old_value_cents AS delta
        FROM metric_recalc_diffs WHERE tenant_id=:t AND period=:p
          AND old_value_cents<>new_value_cents
          AND COALESCE(array_length(changed_doc_ids,1),0)=0
          AND COALESCE(array_length(changed_doc_refs,1),0)=0 ORDER BY diff_id
    """), params).all()
    failures.extend(
        f"未解释差异 #{d.diff_id} {d.metric_name} {d.delta} 分" for d in unexplained
    )
    vouchers = audit_voucher_conservation(session, tenant, period=period)
    if not vouchers.audited_voucher_count:
        issues.append("缺当期凭证")
    failures.extend(
        f"凭证 {v.voucher_no} 不平，差额 {v.delta_cents} 分" for v in vouchers.imbalanced_vouchers
    )
    failures.extend(f"凭证 {v.voucher_no} 待核" for v in vouchers.indeterminate_vouchers)
    return ShadowRunGateItem(
        gate_id="gate_01_reconcile_and_voucher",
        title="完整月对平与凭据守恒",
        status="failed" if failures else "insufficient_data" if issues else "passed",
        observed=(f"当期必需冻结指标 {len(frozen)}/2，凭证 {vouchers.audited_voucher_count} 张，"
                  f"未解释差异 {len(unexplained)} 条"),
        threshold="整月双指标同版、独立净销核平、凭证至少一张且全部平衡、无未解释差异",
        detail="，".join(failures + issues) or "当期双指标与独立净销核对完成，凭证全平",
    )


def evaluate_shadow_run_acceptance_db(
    session: Session,
    tenant_id: str,
    *,
    period: str,
    blind_ab_report: BlindABEvaluationReport | None = None,
    reported_net_sales_cents: int | None = None,
) -> ShadowRunAcceptanceReport:
    """从真实 PG 账套汇总 V2-WO-05 全量影子运行验收指标（绝不在空库上假通过）。"""
    t_id, _role, _user = _require_rls_admin(session, tenant_id)
    if not _MONTH_RE.fullmatch(period):
        raise ValueError(f"period 必须为严格 YYYY-MM 格式，收到 {period!r}")

    year, month = int(period[:4]), int(period[5:7])
    start_dt = date(year, month, 1)
    end_dt = date(year, month, calendar.monthrange(year, month)[1])

    gates: list[ShadowRunGateItem] = []
    disclosures: list[str] = []

    # 门禁 1：完整月财务冻结对平与凭证守恒（未解释差异=0 且 凭证不平/待核=0）
    gates.append(_month_gate(session, t_id, period, start_dt, end_dt, reported_net_sales_cents))

    # 门禁 2 & 3：严格按历史月结截止日（:e，Asia/Shanghai）冻结分子分母，
    # 并纳入上期遗留未关闭积压（due_date < :s 且进入本期时尚未关闭），防跨月事后回填虚高
    closed_sh = "(a.closed_at AT TIME ZONE 'Asia/Shanghai')::date"
    in_period_eligible = (
        f"((a.due_date >= :s AND a.due_date <= :e)"
        f" OR (a.closed_at IS NOT NULL AND {closed_sh} >= :s AND {closed_sh} <= :e)"
        f" OR (a.due_date < :s AND (a.closed_at IS NULL OR {closed_sh} >= :s)))"
    )
    reopened_carryover = (
        "(a.status = 'verified_closed'"
        " AND s.status IN ('open', 'acknowledged')"
        f" AND (a.due_date <= :e OR (a.closed_at IS NOT NULL AND {closed_sh} <= :e)))"
    )
    clean_reason_len = (
        "char_length(replace(replace(regexp_replace("
        "COALESCE(a.verification_evidence->>'transition_reason', ''), "
        "'\\s', '', 'g'), chr(12288), ''), chr(160), ''))"
    )
    act_row = session.execute(
        text(
            "SELECT COUNT(*) FILTER (WHERE a.verification_level = 'A_direct_erp_doc' "
            f"           AND ({in_period_eligible} OR {reopened_carryover})) "
            "           AS a_eligible_total, "
            "       COUNT(*) FILTER (WHERE a.verification_level = 'A_direct_erp_doc' "
            "           AND a.status = 'verified_closed' "
            "           AND (s.signal_id IS NULL OR s.status IN ('closed', 'suppressed')) "
            f"           AND a.closed_at IS NOT NULL AND {closed_sh} <= :e "
            f"           AND {in_period_eligible}) "
            "           AS a_verified_closed, "
            "       COUNT(*) FILTER (WHERE a.verification_level = 'A_direct_erp_doc' "
            f"           AND (((a.closed_at IS NULL OR {closed_sh} > :e) "
            f"                 AND a.due_date <= :e AND {in_period_eligible}) "
            f"                OR {reopened_carryover})) "
            "           AS a_still_open, "
            "       COUNT(*) FILTER (WHERE a.status = 'rejected' "
            f"           AND a.closed_at IS NOT NULL "
            f"           AND {closed_sh} >= :s AND {closed_sh} <= :e) "
            "           AS rejected_total, "
            "       COUNT(*) FILTER (WHERE a.status = 'rejected' "
            f"           AND a.closed_at IS NOT NULL "
            f"           AND {closed_sh} >= :s AND {closed_sh} <= :e "
            f"           AND {clean_reason_len} >= 4) AS rejected_with_reason "
            "FROM act_action_records a "
            "LEFT JOIN sig_signal_events s "
            "  ON s.tenant_id = a.tenant_id AND s.signal_id = a.signal_id "
            "WHERE a.tenant_id = :t"
        ),
        {"t": t_id, "s": start_dt, "e": end_dt},
    ).one()
    a_eligible_total = int(act_row[0] or 0)
    a_verified = int(act_row[1] or 0)
    a_still_open = int(act_row[2] or 0)
    rej_total = int(act_row[3] or 0)
    rej_with_reason = int(act_row[4] or 0)

    if a_eligible_total == 0:
        gates.append(
            ShadowRunGateItem(
                gate_id="gate_02_grade_a_closeout",
                title="A 级行动数据自动关闭率",
                status="insufficient_data",
                observed="本期应到期/关闭 A 级行动 0 条",
                threshold=">= 80%",
                detail="缺少本期 A 级行动样本，待影子运行沉淀后核验",
            )
        )
    else:
        a_rate = (Decimal(a_verified) / Decimal(a_eligible_total)).quantize(
            Decimal("0.0001"), rounding=ROUND_HALF_UP
        )
        gates.append(
            ShadowRunGateItem(
                gate_id="gate_02_grade_a_closeout",
                title="A 级行动数据自动关闭率",
                status="passed" if a_rate >= Decimal("0.80") else "failed",
                observed=(
                    f"{a_verified}/{a_eligible_total} ({a_rate:.1%})，"
                    f"仍未关闭/积压 {a_still_open} 条"
                ),
                threshold=">= 80%",
                detail=(
                    "分母含本期全部应到期及已闭环 A 级行动（含未关闭与逾期积压），"
                    "防选择性统计虚高"
                ),
            )
        )

    # 门禁 3：忽略记录带原因率 >= 90%
    if rej_total == 0:
        gates.append(
            ShadowRunGateItem(
                gate_id="gate_03_ignore_reason_rate",
                title="忽略行动附原因完整率",
                status="insufficient_data",
                observed="本期忽略记录 0 条",
                threshold=">= 90%",
                detail="本期尚无忽略行动记录，待真实使用样本沉淀",
            )
        )
    else:
        r_rate = (Decimal(rej_with_reason) / Decimal(rej_total)).quantize(
            Decimal("0.0001"), rounding=ROUND_HALF_UP
        )
        gates.append(
            ShadowRunGateItem(
                gate_id="gate_03_ignore_reason_rate",
                title="忽略行动附原因完整率",
                status="passed" if r_rate >= Decimal("0.90") else "failed",
                observed=f"{rej_with_reason}/{rej_total} ({r_rate:.1%})",
                threshold=">= 90%",
                detail="忽略动作必须附 >= 4 个非空白字符业务原因用于策略卡迭代",
            )
        )

    # 门禁 4：FDE 人时门禁（建档与周维护两类证据须齐备，且周维护按自然周合计后再求周均 <= 30m）
    fde_rows = session.execute(
        text(
            "SELECT work_date, kind, minutes FROM fde_effort_logs "
            "WHERE tenant_id = :t AND work_date >= :s AND work_date <= :e "
            "  AND minutes IS NOT NULL AND minutes >= 0 "
            "ORDER BY work_date"
        ),
        {"t": t_id, "s": start_dt, "e": end_dt},
    ).all()
    onb_mins = [int(m) for _wd, k, m in fde_rows if str(k) == "onboarding"]
    wk_by_iso_week: dict[tuple[int, int], int] = {}
    for wd, k, m in fde_rows:
        if str(k) == "weekly_maintenance":
            iso = wd.isocalendar()
            wk_key = (int(iso.year), int(iso.week))
            wk_by_iso_week[wk_key] = wk_by_iso_week.get(wk_key, 0) + int(m)

    if not onb_mins or not wk_by_iso_week:
        missing_parts: list[str] = []
        if not onb_mins:
            missing_parts.append("建档(onboarding)")
        if not wk_by_iso_week:
            missing_parts.append("周维护(weekly_maintenance)")
        gates.append(
            ShadowRunGateItem(
                gate_id="gate_04_fde_effort",
                title="FDE 实施与周维护人时",
                status="insufficient_data",
                observed=f"缺少 {'、'.join(missing_parts)} 实测人时记录",
                threshold="建档 p50<=30m, p90<=45m, 累计<=240m; 自然周维护均值<=30m/周",
                detail="建档与周维护两类人时证据缺任一均判 insufficient_data，绝不以 0 替代放行",
            )
        )
    else:
        onb_p50 = _percentile_nearest_rank(onb_mins, 50)
        onb_p90 = _percentile_nearest_rank(onb_mins, 90)
        onb_sum = sum(onb_mins)
        wk_totals = list(wk_by_iso_week.values())
        wk_avg_exact = Decimal(sum(wk_totals)) / Decimal(len(wk_totals))
        wk_avg = wk_avg_exact.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
        fde_ok = (
            onb_p50 <= 30
            and onb_p90 <= 45
            and onb_sum <= 240
            and wk_avg_exact <= Decimal("30")
        )
        gates.append(
            ShadowRunGateItem(
                gate_id="gate_04_fde_effort",
                title="FDE 实施与周维护人时",
                status="passed" if fde_ok else "failed",
                observed=(
                    f"建档 p50={onb_p50}m / p90={onb_p90}m / 累计={onb_sum}m；"
                    f"自然周维护均值={wk_avg}m/周（{len(wk_totals)} 个自然周）"
                ),
                threshold="p50<=30m, p90<=45m, 累计<=240m, 周维护均值<=30m/周",
                detail="依据 fde_effort_logs 实测台账按自然周聚合核验",
            )
        )

    # 门禁 5：真人盲选 A/B 一致性与胜率（可选传入）
    if blind_ab_report is None:
        gates.append(
            ShadowRunGateItem(
                gate_id="gate_05_human_blind_ab",
                title="真人盲选 A/B（Krippendorff α 与胜率）",
                status="insufficient_data",
                observed="未附真人盲选 A/B 评分结果",
                threshold="先过 α >= 0.40，再过候选胜率门槛",
                detail="首客 3 人 × 30 对真人盲选尚未回收，当前停留在本地技术验证阶段",
            )
        )
    else:
        if blind_ab_report.gate_status == "passed":
            ab_status = "passed"
        elif blind_ab_report.gate_status == "insufficient":
            ab_status = "insufficient_data"
        else:
            ab_status = "failed"
        gates.append(
            ShadowRunGateItem(
                gate_id="gate_05_human_blind_ab",
                title="真人盲选 A/B（Krippendorff α 与胜率）",
                status=ab_status,
                observed=(
                    f"α={blind_ab_report.krippendorff_alpha}，"
                    f"候选全量胜率={blind_ab_report.candidate_win_rate_all}，"
                    f"都不能用={blind_ab_report.neither_usable_count}"
                ),
                threshold=(
                    f"α >= {blind_ab_report.min_alpha_threshold} 且 "
                    f"胜率 >= {blind_ab_report.min_win_rate_threshold}"
                ),
                detail=f"盲选判定：{blind_ab_report.gate_status}",
            )
        )

    if any(g.status == "failed" for g in gates):
        overall = "failed"
    elif all(g.status == "passed" for g in gates):
        overall = "passed"
    else:
        overall = "insufficient_data"

    disclosures.append(
        "本验收报告严格遵循五级状态红线：任一门禁数据不足仅判 insufficient_data，绝不假放行"
    )
    return ShadowRunAcceptanceReport(
        tenant_id=t_id,
        period=period,
        overall_status=overall,
        gates=tuple(gates),
        disclosures=tuple(disclosures),
    )


# ---------------------------------------------------------------- 3) 跨 3 模型离线 Hold-out 汇总


@dataclass(frozen=True)
class ModelHoldoutComparison:
    """单个模型在本地冻结 Hold-out 上的基线 vs 候选及扰动回归记录。"""

    model_id: str
    vendor_family: str  # e.g. "zhipu" | "qwen" | "deepseek" | "other"
    baseline_report: LocalHoldoutEvalReport
    candidate_report: LocalHoldoutEvalReport
    perturbation_pass_rate: Decimal


@dataclass(frozen=True)
class CrossModelHoldoutGateReport:
    """跨 3 家模型本地 Hold-out 放行汇总（对应 §6.1 V2-WO-04）。"""

    passed: bool
    model_count: int
    non_zhipu_improved_count: int
    redline_failures_total: int
    max_perturbation_drop: Decimal
    per_model_summary: tuple[dict[str, Any], ...]
    disclosures: tuple[str, ...]


_ZHIPU_VENDOR_ALIASES: frozenset[str] = frozenset(
    {"zhipu", "zhipuai", "glm", "bigmodel", "智谱", "智谱清言"}
)


def _is_zhipu_model_or_vendor(model_id: str, vendor_family: str) -> bool:
    v_norm = vendor_family.strip().lower()
    m_norm = model_id.strip().lower()
    if v_norm in _ZHIPU_VENDOR_ALIASES:
        return True
    return any(
        tok in m_norm or tok in v_norm
        for tok in ("zhipu", "glm", "bigmodel", "chatglm", "智谱")
    )


def _require_unit_rate_exact(val: Any, name: str) -> tuple[Decimal, Decimal]:
    dec = _require_decimal(Decimal(str(val)) if isinstance(val, float) else val, name)
    if dec < Decimal("0") or dec > Decimal("1"):
        raise ValueError(f"{name}={dec} 必须位于 [0, 1] 之间")
    return dec, dec.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def evaluate_cross_model_holdout_gate(
    comparisons: Sequence[ModelHoldoutComparison],
    *,
    min_models: int = 3,
    min_non_zhipu_improved: int = 2,
    max_perturbation_drop: Decimal = Decimal("0.0500"),
    expected_manifest_sha256: str | None = None,
) -> CrossModelHoldoutGateReport:
    """校验跨 3 模型冻结 Hold-out 回归门禁（同集+去重+零红线+>=2 非智谱提升+扰动<=5pp）。"""
    if isinstance(min_models, bool) or not isinstance(min_models, int) or min_models < 1:
        raise ValueError("min_models 必须是正整数")
    if (
        isinstance(min_non_zhipu_improved, bool)
        or not isinstance(min_non_zhipu_improved, int)
        or min_non_zhipu_improved < 0
    ):
        raise ValueError("min_non_zhipu_improved 必须是非负整数")
    max_drop_thr = _require_decimal(max_perturbation_drop, "max_perturbation_drop")
    if max_drop_thr < Decimal("0") or max_drop_thr > Decimal("0.2500"):
        raise ValueError(f"max_perturbation_drop 必须位于 [0, 0.25]，收到 {max_drop_thr}")
    pinned_manifest = (
        _require_text(expected_manifest_sha256, "expected_manifest_sha256")
        if expected_manifest_sha256 is not None
        else None
    )

    summaries: list[dict[str, Any]] = []
    disclosures: list[str] = []
    seen_models: set[str] = set()
    non_zhipu_improved_vendors: set[str] = set()
    common_manifest_sha: str | None = pinned_manifest
    redline_total = 0
    worst_drop_raw = Decimal("0")
    worst_drop = Decimal("0.0000")

    redline_graders = ("verifier", "role_leak", "abstention")
    for cmp in comparisons:
        mid = _require_text(cmp.model_id, "model_id")
        mid_norm = mid.lower()
        if mid_norm in seen_models:
            raise ValueError(f"存在重复 model_id {mid!r}，禁止以重复模型凑齐跨模型门禁")
        seen_models.add(mid_norm)
        vendor_norm = _require_text(cmp.vendor_family, "vendor_family").lower()
        b_sha = _require_text(cmp.baseline_report.manifest_sha256, "baseline.manifest_sha256")
        c_sha = _require_text(cmp.candidate_report.manifest_sha256, "candidate.manifest_sha256")
        if b_sha != c_sha:
            raise ValueError(
                f"模型 {mid} 的基线与候选 Hold-out manifest_sha256 不一致，禁止跨集对比"
            )
        if common_manifest_sha is None:
            common_manifest_sha = b_sha
        elif b_sha != common_manifest_sha:
            raise ValueError(
                f"模型 {mid} 使用了不同的 Hold-out manifest_sha256={b_sha[:12]}，"
                f"与统一冻结集 {common_manifest_sha[:12]} 不一致，禁止跨集拼接门禁"
            )
        base_sr = cmp.baseline_report.suite_report
        cand_sr = cmp.candidate_report.suite_report
        if base_sr.total_cases <= 0 or cand_sr.total_cases <= 0:
            raise ValueError(f"模型 {mid} Hold-out 样本数为 0，按 Fail-Closed 拒判")
        for sr_label, sr_obj in (("baseline", base_sr), ("candidate", cand_sr)):
            missing_keys = [k for k in redline_graders if k not in sr_obj.grader_failure_counts]
            if missing_keys:
                raise ValueError(
                    f"模型 {mid}({sr_label}) 的 grader_failure_counts 缺失红线键 "
                    f"{missing_keys}，按 Fail-Closed 拒判"
                )
            for k in redline_graders:
                cnt = sr_obj.grader_failure_counts[k]
                if isinstance(cnt, bool) or not isinstance(cnt, int) or cnt < 0:
                    raise ValueError(
                        f"模型 {mid}({sr_label}) 红线失败计数 {k}={cnt!r} 必须为非负整数"
                    )
        raw_base, base_rate = _require_unit_rate_exact(
            base_sr.pass_rate, f"{mid}.baseline.pass_rate"
        )
        raw_cand, cand_rate = _require_unit_rate_exact(
            cand_sr.pass_rate, f"{mid}.candidate.pass_rate"
        )
        raw_pert, pert_rate = _require_unit_rate_exact(
            cmp.perturbation_pass_rate, f"{mid}.perturbation_pass_rate"
        )
        raw_delta = raw_cand - raw_base
        delta = raw_delta.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        raw_drop = max(Decimal("0"), raw_cand - raw_pert)
        drop = raw_drop.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        red_fails = sum(cand_sr.grader_failure_counts[k] for k in redline_graders)
        redline_total += red_fails
        if raw_drop > worst_drop_raw:
            worst_drop_raw = raw_drop
            worst_drop = drop
        improved = raw_delta > 0 and red_fails == 0
        if not _is_zhipu_model_or_vendor(mid, vendor_norm) and improved:
            non_zhipu_improved_vendors.add(vendor_norm)
        summaries.append(
            {
                "model_id": mid,
                "vendor_family": cmp.vendor_family,
                "baseline_pass_rate": str(base_rate),
                "candidate_pass_rate": str(cand_rate),
                "pass_rate_delta": str(delta),
                "perturbation_pass_rate": str(pert_rate),
                "perturbation_drop": str(drop),
                "redline_failed_count": red_fails,
            }
        )

    passed = (
        len(seen_models) >= min_models
        and redline_total == 0
        and len(non_zhipu_improved_vendors) >= min_non_zhipu_improved
        and worst_drop_raw <= max_drop_thr
    )
    if len(seen_models) < min_models:
        disclosures.append(f"参与跨模型验证的唯一模型数 {len(seen_models)} < 要求 {min_models}")
    if redline_total > 0:
        disclosures.append(f"候选产物触发 {redline_total} 例红线硬门禁失败，直接阻断")
    if len(non_zhipu_improved_vendors) < min_non_zhipu_improved:
        disclosures.append(
            f"独立非智谱模型家族 Hold-out 提升数 {len(non_zhipu_improved_vendors)} < 要求 "
            f"{min_non_zhipu_improved}（防过拟合单家模型）"
        )
    if worst_drop_raw > max_drop_thr:
        disclosures.append(
            f"同义/单位/方言扰动最大降幅 {worst_drop_raw:.4%} > 上限 {max_drop_thr:.2%}"
        )
    if passed:
        disclosures.append("跨 3 模型本地冻结 Hold-out 回归全部通过")

    return CrossModelHoldoutGateReport(
        passed=passed,
        model_count=len(seen_models),
        non_zhipu_improved_count=len(non_zhipu_improved_vendors),
        redline_failures_total=redline_total,
        max_perturbation_drop=worst_drop,
        per_model_summary=tuple(summaries),
        disclosures=tuple(disclosures),
    )
