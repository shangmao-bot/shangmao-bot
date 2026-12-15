"""FB-WO-02 统一只读时间切分滚动回测内核（与 diagnosis.flywheel 共用时间切分与门禁不变量）。

设计铁律：
1. 物理只读 + FORCE RLS：仅允许 boss / finance / ops 角色在 rls_session(..., read_only=True)
   且 PG 内核 transaction_read_only='on' 下执行，缺锁或越权立即 Fail-Closed 抛 PermissionError；
2. 零未来信息泄露：所有观测点与预测策略严格满足 observation_date <= cutoff_date < outcome_date，
   支持 embargo_days 与 min_horizon_days，滚动折默认不重叠（step_days >= horizon + embargo）；
3. 严禁量纲错位与假通过：训练期与评估期全部统一折算为日均量（Decimal）或精确评估窗合计；
   样本/折数不足或检出结构断点（regime_break）一律返回 gate_status='insufficient_data'；
4. 严格三态成本门禁：unit_cost_cents 缺省留 None（NULL != 0）；缺成本行占比超过阈值时，
   毛利指标置空并标记 cost_coverage_ok=False，严禁填 0 伪造高毛利；保留负毛利不截断；
5. 诚实口径：只输出跨店方向一致率（如 k/N 店降误差）与误差差值，绝不对单季小样本宣称“统计显著”，
   绝不自动修改生产参数（read_only=True, auto_writeback_allowed=False）。
"""

from __future__ import annotations

import itertools
import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from statistics import median
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.reconcile.cost_evidence import COSTED_SALES_LINES_SQL, ZHOUPU_BATCHES_SQL

BacktestGateStatus = Literal["passed", "failed", "insufficient_data"]
MetricScope = Literal["item", "portfolio"]
StrategyRole = Literal["baseline", "shadow_candidate"]
DataAuthenticity = Literal["erp_live_readonly", "erp_sanitized_snapshot", "simulated"]

BACKTEST_ALLOWED_ROLES: frozenset[str] = frozenset({"boss", "finance", "ops"})
ROLLING_BACKTEST_BANNER = "[历史滚动回测｜只读验证｜未改生产参数]"

_Q4 = Decimal("0.0001")
_Q2 = Decimal("0.01")
_ZERO = Decimal("0")
_ONE = Decimal("1")
_EWMA_HALF_LIFE_DAYS = 7.0
_EWMA_DECAY = Decimal(str(round(math.pow(0.5, 1.0 / _EWMA_HALF_LIFE_DAYS), 8)))


def _q4(val: Decimal) -> Decimal:
    return val.quantize(_Q4, rounding=ROUND_HALF_UP)


def _q_int(val: Decimal) -> int:
    return int(val.quantize(_ONE, rounding=ROUND_HALF_UP))


def _ratio_dec(num: int, den: int) -> Decimal | None:
    if den <= 0:
        return None
    return (Decimal(num) / Decimal(den)).quantize(_Q4, rounding=ROUND_HALF_UP)


def validate_time_split_boundary(
    observation_date: date,
    cutoff_date: date,
    outcome_date: date,
    *,
    embargo_days: int = 0,
    min_horizon_days: int = 1,
    item_id: str = "",
) -> None:
    """统一时间切分防未来泄露校验器（eval_v2 与 diagnosis.flywheel 唯一真源）。"""
    if embargo_days < 0:
        raise ValueError("embargo_days 不可为负")
    if min_horizon_days < 1:
        raise ValueError("min_horizon_days 至少为 1 天")
    label = f"样本 {item_id} " if item_id else ""
    if observation_date > cutoff_date:
        raise ValueError(
            f"时间泄露拦截：{label}观测日 {observation_date} 晚于切分日 {cutoff_date}"
        )
    if outcome_date <= cutoff_date:
        raise ValueError(
            f"时间泄露拦截：{label}结果日 {outcome_date} 未严格晚于切分日 {cutoff_date}"
        )
    gap_days = (outcome_date - cutoff_date).days
    required_gap = embargo_days + min_horizon_days
    if gap_days < required_gap:
        raise ValueError(
            f"时间泄露拦截：{label}结果日 {outcome_date} 距切分日 {cutoff_date} 仅 {gap_days} 天，"
            f"低于隔离期与最小评估窗要求 {required_gap} 天（embargo={embargo_days}, "
            f"min_horizon={min_horizon_days}）"
        )


@dataclass(frozen=True)
class RollingFoldWindow:
    """单个不重叠时间切分滚动折窗口（全部日期闭区间）。"""

    fold_index: int
    train_start: date
    cutoff_date: date
    embargo_days: int
    eval_start: date
    eval_end: date
    horizon_days: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "fold_index": self.fold_index,
            "train_start": self.train_start.isoformat(),
            "cutoff_date": self.cutoff_date.isoformat(),
            "embargo_days": self.embargo_days,
            "eval_start": self.eval_start.isoformat(),
            "eval_end": self.eval_end.isoformat(),
            "horizon_days": self.horizon_days,
        }


def build_non_overlapping_folds(
    history_start: date,
    history_end: date,
    *,
    train_window_days: int = 28,
    horizon_days: int = 7,
    embargo_days: int = 0,
    step_days: int | None = None,
) -> tuple[RollingFoldWindow, ...]:
    """生成严格不重叠评估窗的滚动折序列（杜绝重叠窗口虚增有效样本量）。"""
    if train_window_days < 7:
        raise ValueError("train_window_days 至少为 7 天")
    if horizon_days < 1:
        raise ValueError("horizon_days 至少为 1 天")
    if embargo_days < 0:
        raise ValueError("embargo_days 不可为负")
    min_step = horizon_days + embargo_days
    eff_step = min_step if step_days is None else int(step_days)
    if eff_step < min_step:
        raise ValueError(
            f"为防止评估窗重叠虚增样本量，step_days({eff_step}) 必须 >= "
            f"horizon_days + embargo_days ({min_step})"
        )
    if history_end < history_start:
        return ()

    folds: list[RollingFoldWindow] = []
    cutoff = history_start + timedelta(days=train_window_days - 1)
    idx = 1
    while True:
        eval_start = cutoff + timedelta(days=embargo_days + 1)
        eval_end = eval_start + timedelta(days=horizon_days - 1)
        if eval_end > history_end:
            break
        train_start = cutoff - timedelta(days=train_window_days - 1)
        validate_time_split_boundary(
            train_start,
            cutoff,
            eval_end,
            embargo_days=embargo_days,
            min_horizon_days=horizon_days,
            item_id=f"fold-{idx}",
        )
        folds.append(
            RollingFoldWindow(
                fold_index=idx,
                train_start=train_start,
                cutoff_date=cutoff,
                embargo_days=embargo_days,
                eval_start=eval_start,
                eval_end=eval_end,
                horizon_days=horizon_days,
            )
        )
        idx += 1
        cutoff = cutoff + timedelta(days=eff_step)
    return tuple(folds)


@dataclass(frozen=True)
class DailyOrderObservation:
    """标准化日度门店×单品净销售观察记录（供纯内存评测与 PG 查询复用）。"""

    business_date: date
    store_key: str
    customer_role: str
    sku: str
    category: str
    net_base_qty: Decimal
    net_revenue_cents: int
    net_cost_cents: int | None = None
    cost_missing: bool = False
    order_count: int = 1
    reversed_on: date | None = None
    effective_from: date | None = None


@dataclass(frozen=True)
class StrategyBacktestSummary:
    """单个候选/基线策略在全部不重叠留出折上的确定性评测指标。"""

    strategy_id: str
    label: str
    role: StrategyRole
    fold_count: int
    evaluated_pairs: int
    wmape: Decimal | None
    mae: Decimal | None
    topk_hit_rate: Decimal | None
    topk_coverage_rate: Decimal | None
    estimated_gross_profit_cents: int | None
    store_win_count: int
    store_total_count: int
    store_win_ratio: str
    vs_baseline_wmape_delta: Decimal | None
    per_store_wmape: dict[str, str | None]

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "label": self.label,
            "role": self.role,
            "fold_count": self.fold_count,
            "evaluated_pairs": self.evaluated_pairs,
            "wmape": str(self.wmape) if self.wmape is not None else None,
            "mae": str(self.mae) if self.mae is not None else None,
            "topk_hit_rate": (
                str(self.topk_hit_rate) if self.topk_hit_rate is not None else None
            ),
            "topk_coverage_rate": (
                str(self.topk_coverage_rate) if self.topk_coverage_rate is not None else None
            ),
            "estimated_gross_profit_cents": self.estimated_gross_profit_cents,
            "store_win_count": self.store_win_count,
            "store_total_count": self.store_total_count,
            "store_win_ratio": self.store_win_ratio,
            "vs_baseline_wmape_delta": (
                str(self.vs_baseline_wmape_delta)
                if self.vs_baseline_wmape_delta is not None
                else None
            ),
            "per_store_wmape": dict(self.per_store_wmape),
        }


@dataclass(frozen=True)
class ERPBacktestReport:
    """FB-WO-02 统一历史时间切分滚动回测报告（严格只读、可直连飞轮四门禁）。"""

    tenant_id: str
    metric_scope: MetricScope
    history_start: date | None
    history_end: date | None
    train_window_days: int
    horizon_days: int
    embargo_days: int
    top_k: int
    folds: tuple[RollingFoldWindow, ...]
    active_store_count: int
    active_pair_observations: int
    gate_status: BacktestGateStatus
    regime_break_detected: bool
    regime_break_flags: tuple[str, ...]
    cost_coverage_ok: bool
    cost_missing_ratio: Decimal | None
    return_rows_observed: int
    baseline_strategy_id: str
    recommended_shadow_strategy_id: str | None
    strategies: tuple[StrategyBacktestSummary, ...]
    reasons: tuple[str, ...]
    disclosures: tuple[str, ...]
    data_authenticity: DataAuthenticity
    return_coverage_ok: bool | None = None
    return_coverage_reasons: tuple[str, ...] = ()
    unallocated_header_returns: int = 0
    is_business_acceptance: bool = False
    read_only: Literal[True] = True
    auto_writeback_allowed: Literal[False] = False
    banner: str = ROLLING_BACKTEST_BANNER

    def strategy_by_id(self, strategy_id: str) -> StrategyBacktestSummary | None:
        for s in self.strategies:
            if s.strategy_id == strategy_id:
                return s
        return None

    def to_verifier_facts(self) -> dict[str, Any]:
        facts: dict[str, Any] = {
            "tenant_id": self.tenant_id,
            "metric_scope": self.metric_scope,
            "train_window_days": self.train_window_days,
            "horizon_days": self.horizon_days,
            "embargo_days": self.embargo_days,
            "top_k": self.top_k,
            "fold_count": len(self.folds),
            "active_store_count": self.active_store_count,
            "active_pair_observations": self.active_pair_observations,
            "active_pair_count": self.active_pair_observations,
            "gate_status": self.gate_status,
            "regime_break_detected": self.regime_break_detected,
            "cost_coverage_ok": self.cost_coverage_ok,
            "return_rows_observed": self.return_rows_observed,
            "unallocated_header_returns": self.unallocated_header_returns,
            "baseline_strategy_id": self.baseline_strategy_id,
            "recommended_shadow_strategy_id": self.recommended_shadow_strategy_id,
        }
        if self.cost_missing_ratio is not None:
            facts["cost_missing_ratio"] = str(self.cost_missing_ratio)
        if self.return_coverage_ok is not None:
            facts["return_coverage_ok"] = self.return_coverage_ok
        for s in self.strategies:
            prefix = f"strategy_{s.strategy_id}"
            facts[f"{prefix}_store_win_count"] = s.store_win_count
            facts[f"{prefix}_store_total_count"] = s.store_total_count
            if s.wmape is not None:
                facts[f"{prefix}_wmape"] = str(s.wmape)
            if s.topk_hit_rate is not None:
                facts[f"{prefix}_topk_hit_rate"] = str(s.topk_hit_rate)
            if s.estimated_gross_profit_cents is not None:
                facts[f"{prefix}_gross_profit_cents"] = s.estimated_gross_profit_cents
        return facts

    def render_summary_text(self) -> str:
        parts = [
            f"{self.banner} 租户 {self.tenant_id}（口径={self.metric_scope}）"
            f"完成 {len(self.folds)} 个不重叠滚动折回测（训练 {self.train_window_days} 天、"
            f"隔离 {self.embargo_days} 天、评估 {self.horizon_days} 天，"
            f"覆盖 {self.active_store_count} 家门店、"
            f"{self.active_pair_observations} 条门店单品样本），门禁判定={self.gate_status}。"
        ]
        base = self.strategy_by_id(self.baseline_strategy_id)
        if base is not None and base.wmape is not None:
            parts.append(f"基线 {base.strategy_id} 误差 WMAPE={base.wmape}。")
        if self.recommended_shadow_strategy_id:
            cand = self.strategy_by_id(self.recommended_shadow_strategy_id)
            if cand is not None and cand.wmape is not None:
                parts.append(
                    f"候选 {cand.strategy_id} 误差 WMAPE={cand.wmape}，"
                    f"跨店降误差方向一致 {cand.store_win_count}/{cand.store_total_count} 家门店"
                    "（仅作候选灰度对照，不自动改线上默认值）。"
                )
        if self.regime_break_detected:
            parts.append("检测到结构断点（regime_break），已阻断自动晋级，须人工复核。")
        if not self.cost_coverage_ok:
            parts.append("缺成本行占比越线，毛利口径已置空不估。")
        if self.unallocated_header_returns > 0:
            parts.append(
                f"另有 {self.unallocated_header_returns} 笔已确认单头未分配退货"
                "未计入净额，已披露待核。"
            )
        if self.return_coverage_ok is False:
            parts.append("退货逐日覆盖不完整，已阻断自动晋级。")
        return " ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "banner": self.banner,
            "read_only": self.read_only,
            "auto_writeback_allowed": self.auto_writeback_allowed,
            "tenant_id": self.tenant_id,
            "metric_scope": self.metric_scope,
            "history_start": self.history_start.isoformat() if self.history_start else None,
            "history_end": self.history_end.isoformat() if self.history_end else None,
            "train_window_days": self.train_window_days,
            "horizon_days": self.horizon_days,
            "embargo_days": self.embargo_days,
            "top_k": self.top_k,
            "folds": [f.to_dict() for f in self.folds],
            "active_store_count": self.active_store_count,
            "active_pair_observations": self.active_pair_observations,
            "gate_status": self.gate_status,
            "regime_break_detected": self.regime_break_detected,
            "regime_break_flags": list(self.regime_break_flags),
            "cost_coverage_ok": self.cost_coverage_ok,
            "cost_missing_ratio": (
                str(self.cost_missing_ratio) if self.cost_missing_ratio is not None else None
            ),
            "return_rows_observed": self.return_rows_observed,
            "unallocated_header_returns": self.unallocated_header_returns,
            "return_coverage_ok": self.return_coverage_ok,
            "return_coverage_reasons": list(self.return_coverage_reasons),
            "baseline_strategy_id": self.baseline_strategy_id,
            "recommended_shadow_strategy_id": self.recommended_shadow_strategy_id,
            "strategies": [s.to_dict() for s in self.strategies],
            "reasons": list(self.reasons),
            "disclosures": list(self.disclosures),
            "data_authenticity": self.data_authenticity,
            "is_business_acceptance": self.is_business_acceptance,
            "verified_summary_text": self.render_summary_text(),
        }


def _detect_regime_breaks(
    daily_totals: dict[date, Decimal],
    history_start: date,
    history_end: date,
    *,
    spike_ratio: Decimal = Decimal("5.0"),
    max_gap_days: int = 7,
) -> tuple[str, ...]:
    """定量结构断点扫描：识别异常单日清库尖峰（如 >=5x 中位日销）或中段长期停摆断档。"""
    flags: list[str] = []
    positive_vals = sorted(v for v in daily_totals.values() if v > _ZERO)
    if len(positive_vals) >= 7:
        med_val = Decimal(str(median(positive_vals)))
        if med_val > _ZERO:
            threshold = med_val * spike_ratio
            for d in sorted(daily_totals):
                if daily_totals[d] >= threshold:
                    ratio_txt = (daily_totals[d] / med_val).quantize(_Q2, rounding=ROUND_HALF_UP)
                    flags.append(
                        f"spike:{d.isoformat()}:单日净量达中位活跃日的{ratio_txt}倍"
                    )

    active_dates = sorted(d for d, v in daily_totals.items() if v > _ZERO)
    total_span = (history_end - history_start).days + 1
    if len(active_dates) >= 10 and total_span > 0:
        active_density = Decimal(len(active_dates)) / Decimal(total_span)
        # 仅对常态连续出单的账套检查中段断档，避免把低频批发的自然间隔误判为停摆
        if active_density >= Decimal("0.50"):
            for prev_d, next_d in itertools.pairwise(active_dates):
                missing_span = (next_d - prev_d).days - 1
                if missing_span >= max_gap_days:
                    flags.append(
                        f"gap:{prev_d.isoformat()}..{next_d.isoformat()}:"
                        f"连续{missing_span}天全盘零有效单"
                    )
    return tuple(flags)


def _winsorized_mean_p95(values: Sequence[Decimal]) -> Decimal:
    """无硬编码常数截尾：按样本 95 分位线性插值截尾后取日均（适配任意包装单位）。"""
    n = len(values)
    if n == 0:
        return _ZERO
    ordered = sorted(values)
    idx_f = 0.95 * (n - 1)
    lo = math.floor(idx_f)
    hi = min(n - 1, lo + 1)
    frac = Decimal(str(idx_f - lo))
    p95 = ordered[lo] + (ordered[hi] - ordered[lo]) * frac
    capped_sum = sum((v if v <= p95 else p95 for v in values), _ZERO)
    return capped_sum / Decimal(n)


def _ewma_daily_rate(daily_series: Sequence[Decimal]) -> Decimal:
    """半衰期 7 天指数加权日均（严格因果：索引越大距 cutoff 越近）。"""
    if not daily_series:
        return _ZERO
    weighted_sum = _ZERO
    weight_total = _ZERO
    n = len(daily_series)
    for age_idx, val in enumerate(daily_series):
        age = (n - 1) - age_idx
        w = _EWMA_DECAY**age
        weighted_sum += val * w
        weight_total += w
    if weight_total <= _ZERO:
        return _ZERO
    return weighted_sum / weight_total


def _estimate_store_weekend_multipliers(
    store_daily_totals: dict[str, dict[date, Decimal]],
    store_roles: dict[str, str],
    train_dates: Sequence[date],
) -> dict[str, Decimal]:
    """按门店（小样本时回退同类型门店，再向 1.0 收缩）估计周末/工作日倍数，严禁全局常数。"""
    role_wknd: dict[str, list[Decimal]] = defaultdict(list)
    role_wkdy: dict[str, list[Decimal]] = defaultdict(list)
    store_wknd: dict[str, list[Decimal]] = defaultdict(list)
    store_wkdy: dict[str, list[Decimal]] = defaultdict(list)

    for store_key, day_map in store_daily_totals.items():
        role = store_roles.get(store_key, "terminal")
        for d in train_dates:
            val = day_map.get(d, _ZERO)
            if d.weekday() >= 5:
                store_wknd[store_key].append(val)
                role_wknd[role].append(val)
            else:
                store_wkdy[store_key].append(val)
                role_wkdy[role].append(val)

    def _safe_ratio(wknd: list[Decimal], wkdy: list[Decimal]) -> tuple[Decimal | None, int]:
        if len(wknd) < 4 or len(wkdy) < 6:
            return None, len(wknd)
        avg_w = sum(wknd, _ZERO) / Decimal(len(wknd))
        avg_d = sum(wkdy, _ZERO) / Decimal(len(wkdy))
        if avg_d <= _ZERO:
            return None, len(wknd)
        raw = avg_w / avg_d
        clamped = max(Decimal("0.40"), min(Decimal("2.20"), raw))
        return clamped, len(wknd)

    role_ratio: dict[str, Decimal] = {}
    for role in role_wkdy:
        r_val, _ = _safe_ratio(role_wknd[role], role_wkdy[role])
        if r_val is not None:
            role_ratio[role] = r_val

    multipliers: dict[str, Decimal] = {}
    for store_key in store_daily_totals:
        role = store_roles.get(store_key, "terminal")
        prior = role_ratio.get(role, _ONE)
        s_val, n_wknd = _safe_ratio(store_wknd[store_key], store_wkdy[store_key])
        if s_val is None:
            multipliers[store_key] = prior
        else:
            # 经验贝叶斯平滑收缩（n_wknd 越多越贴近本店实测，否则贴近同类型先验）
            weight = Decimal(n_wknd) / Decimal(n_wknd + 6)
            multipliers[store_key] = weight * s_val + (_ONE - weight) * prior
    return multipliers


def _weekend_horizon_factor(
    eval_dates: Sequence[date],
    train_dates: Sequence[date],
    weekend_mult: Decimal,
) -> Decimal:
    """计算评估窗相对训练窗的周末结构调整因子（当两窗周末占比相同时自然为 1.0）。"""
    if not eval_dates or not train_dates:
        return _ONE
    eval_avg = sum(
        (weekend_mult if d.weekday() >= 5 else _ONE for d in eval_dates), _ZERO
    ) / Decimal(len(eval_dates))
    train_avg = sum(
        (weekend_mult if d.weekday() >= 5 else _ONE for d in train_dates), _ZERO
    ) / Decimal(len(train_dates))
    if train_avg <= _ZERO:
        return _ONE
    return eval_avg / train_avg


def run_erp_rolling_backtest(
    tenant_id: str,
    observations: Sequence[DailyOrderObservation],
    *,
    train_window_days: int = 28,
    horizon_days: int = 7,
    embargo_days: int = 0,
    top_k: int = 20,
    min_folds: int = 2,
    min_samples: int = 5,
    metric_scope: MetricScope = "item",
    max_missing_cost_ratio: Decimal = Decimal("0.10"),
    regime_break_spike_ratio: Decimal = Decimal("5.0"),
    regime_break_max_gap_days: int = 7,
    return_rows_observed: int = 0,
    require_return_coverage: bool = False,
    return_coverage_ok: bool | None = None,
    return_coverage_reasons: Sequence[str] = (),
    unallocated_header_returns: int = 0,
    data_authenticity: DataAuthenticity = "simulated",
    history_start: date | None = None,
    history_end: date | None = None,
) -> ERPBacktestReport:
    """在标准化的日度净销售观察序列上运行无未来泄露的滚动时间切分对照回测。"""
    if not tenant_id.strip():
        raise ValueError("tenant_id 不能为空")
    if top_k < 1:
        raise ValueError("top_k 至少为 1")

    disclosures: list[str] = [
        "训练窗与评估窗统一按日均基础量对齐后还原评估窗预测，杜绝窗口量纲错位。",
        "所有指标均为离线历史回测对照，未改动任何线上生产参数；小样本/单季结果不宣称统计显著。",
    ]
    if return_rows_observed == 0:
        disclosures.append("本区间未观察到独立退货单记录，已按已确认销售订单净量口径评测。")
    if unallocated_header_returns > 0:
        disclosures.append(
            f"本区间存在 {unallocated_header_returns} 笔已确认单头未分配退货"
            "（header_return_amount_cents 非空但缺 std_return_lines），净退货额待核。"
        )
    if require_return_coverage and return_coverage_ok is False:
        disclosures.append(
            "退货逐日覆盖不完整："
            + "；".join(return_coverage_reasons or ("sync_batch_coverage 覆盖缺失",))
        )

    if not observations:
        return ERPBacktestReport(
            tenant_id=tenant_id,
            metric_scope=metric_scope,
            history_start=history_start,
            history_end=history_end,
            train_window_days=train_window_days,
            horizon_days=horizon_days,
            embargo_days=embargo_days,
            top_k=top_k,
            folds=(),
            active_store_count=0,
            active_pair_observations=0,
            gate_status="insufficient_data",
            regime_break_detected=False,
            regime_break_flags=(),
            cost_coverage_ok=False,
            cost_missing_ratio=None,
            return_rows_observed=return_rows_observed,
            return_coverage_ok=return_coverage_ok,
            return_coverage_reasons=tuple(return_coverage_reasons),
            unallocated_header_returns=unallocated_header_returns,
            baseline_strategy_id="ma28_baseline",
            recommended_shadow_strategy_id=None,
            strategies=(),
            reasons=("历史区间无有效销售订单观测，返回 insufficient_data 拒绝假通过",),
            disclosures=tuple(disclosures),
            data_authenticity=data_authenticity,
        )

    obs_dates = [o.business_date for o in observations]
    h_start = history_start if history_start is not None else min(obs_dates)
    h_end = history_end if history_end is not None else max(obs_dates)

    # 聚合到 (store_key, sku, date)，并严格保留成本三态（任何缺失行即标记该聚合单元格成本缺失）
    pair_day_qty: dict[tuple[str, str], dict[date, Decimal]] = defaultdict(
        lambda: defaultdict(Decimal)
    )
    pair_day_rev: dict[tuple[str, str], dict[date, int]] = defaultdict(lambda: defaultdict(int))
    pair_day_cost: dict[tuple[str, str], dict[date, int | None]] = defaultdict(dict)
    store_day_qty: dict[str, dict[date, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    tenant_day_qty: dict[date, Decimal] = defaultdict(Decimal)
    store_roles: dict[str, str] = {}

    total_obs_rows = 0
    missing_cost_rows = 0
    obs_in_range = [o for o in observations if h_start <= o.business_date <= h_end]
    for o in observations:
        if o.business_date < h_start or o.business_date > h_end:
            continue
        if o.reversed_on is not None and o.reversed_on <= h_end:
            continue
        total_obs_rows += 1
        if o.cost_missing or o.net_cost_cents is None:
            missing_cost_rows += 1
        key = (o.store_key, o.sku)
        store_roles[o.store_key] = o.customer_role or "terminal"
        pair_day_qty[key][o.business_date] += o.net_base_qty
        pair_day_rev[key][o.business_date] += o.net_revenue_cents
        store_day_qty[o.store_key][o.business_date] += o.net_base_qty
        tenant_day_qty[o.business_date] += o.net_base_qty

        existing_c = pair_day_cost[key].get(o.business_date, 0)
        if existing_c is None or o.cost_missing or o.net_cost_cents is None:
            pair_day_cost[key][o.business_date] = None
        else:
            pair_day_cost[key][o.business_date] = existing_c + o.net_cost_cents

    cost_missing_ratio = _ratio_dec(missing_cost_rows, total_obs_rows)
    cost_coverage_ok = (
        cost_missing_ratio is not None and cost_missing_ratio <= max_missing_cost_ratio
    )
    if not cost_coverage_ok:
        disclosures.append(
            f"缺成本观测占比 {cost_missing_ratio} 超过门禁阈值 {max_missing_cost_ratio}，"
            "按三态红线置空全部估算毛利额，严禁填 0 伪造高毛利。"
        )

    regime_flags = _detect_regime_breaks(
        tenant_day_qty,
        h_start,
        h_end,
        spike_ratio=regime_break_spike_ratio,
        max_gap_days=regime_break_max_gap_days,
    )
    regime_break_detected = bool(regime_flags)

    folds = build_non_overlapping_folds(
        h_start,
        h_end,
        train_window_days=train_window_days,
        horizon_days=horizon_days,
        embargo_days=embargo_days,
    )

    all_stores = sorted(store_roles)
    if len(folds) < min_folds:
        return ERPBacktestReport(
            tenant_id=tenant_id,
            metric_scope=metric_scope,
            history_start=h_start,
            history_end=h_end,
            train_window_days=train_window_days,
            horizon_days=horizon_days,
            embargo_days=embargo_days,
            top_k=top_k,
            folds=folds,
            active_store_count=len(all_stores),
            active_pair_observations=0,
            gate_status="insufficient_data",
            regime_break_detected=regime_break_detected,
            regime_break_flags=regime_flags,
            cost_coverage_ok=cost_coverage_ok,
            cost_missing_ratio=cost_missing_ratio,
            return_rows_observed=return_rows_observed,
            return_coverage_ok=return_coverage_ok,
            return_coverage_reasons=tuple(return_coverage_reasons),
            unallocated_header_returns=unallocated_header_returns,
            baseline_strategy_id="ma28_baseline",
            recommended_shadow_strategy_id=None,
            strategies=(),
            reasons=(
                f"历史跨度 {h_start}～{h_end} 仅能构造 {len(folds)} 个不重叠滚动折，"
                f"低于最小折数门槛 {min_folds}，返回 insufficient_data",
            ),
            disclosures=tuple(disclosures),
            data_authenticity=data_authenticity,
        )

    strategy_specs: tuple[tuple[str, str, StrategyRole], ...] = (
        ("ma28_baseline", "28天日均基线（对照组）", "baseline"),
        ("ma14_baseline", "14天近因均值（候选保守基线）", "shadow_candidate"),
        ("ewma_hl7_shadow", "近因加权 EWMA（半衰期7天｜灰度开关）", "shadow_candidate"),
        (
            "ewma_winsor_ensemble_shadow",
            "无参数集成 0.5·EWMA + 0.5·WinsorP95（灰度）",
            "shadow_candidate",
        ),
        (
            "weekend_archetype_adjusted_shadow",
            "分门店/同类型周末系数修正（候选灰度）",
            "shadow_candidate",
        ),
        (
            "channel_hot_rank_baseline",
            "同类型全同行均值（未卖记0｜渠道参照基线）",
            "baseline",
        ),
    )

    # 统计累加器
    abs_err_sum: dict[str, Decimal] = defaultdict(Decimal)
    actual_sum: dict[str, Decimal] = defaultdict(Decimal)
    eval_count: dict[str, int] = defaultdict(int)
    store_abs_err: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    store_actual: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    topk_hits_num: dict[str, int] = defaultdict(int)
    topk_hits_den: dict[str, int] = defaultdict(int)
    topk_cov_num: dict[str, int] = defaultdict(int)
    topk_cov_den: dict[str, int] = defaultdict(int)
    topk_gp_cents: dict[str, int] = defaultdict(int)

    total_pair_obs = 0
    short_window = min(14, train_window_days)

    has_fold_reversals = any(
        o.reversed_on is not None or o.effective_from is not None for o in observations
    )
    fold_seen_stores: set[str] = set()

    for fold in folds:
        train_dates = [
            fold.train_start + timedelta(days=i) for i in range(train_window_days)
        ]
        short_dates = train_dates[-short_window:]
        eval_dates = [
            fold.eval_start + timedelta(days=i) for i in range(horizon_days)
        ]

        if has_fold_reversals:
            fold_train_pair_qty: dict[tuple[str, str], dict[date, Decimal]] = defaultdict(
                lambda: defaultdict(Decimal)
            )
            fold_train_store_qty: dict[str, dict[date, Decimal]] = defaultdict(
                lambda: defaultdict(Decimal)
            )
            fold_eval_pair_qty: dict[tuple[str, str], dict[date, Decimal]] = defaultdict(
                lambda: defaultdict(Decimal)
            )
            fold_eval_pair_rev: dict[tuple[str, str], dict[date, int]] = defaultdict(
                lambda: defaultdict(int)
            )
            fold_eval_pair_cost: dict[tuple[str, str], dict[date, int | None]] = defaultdict(dict)
            fold_store_roles: dict[str, str] = {}
            for o in obs_in_range:
                k = (o.store_key, o.sku)
                if (
                    fold.train_start <= o.business_date <= fold.cutoff_date
                    and (o.reversed_on is None or o.reversed_on > fold.cutoff_date)
                    and (o.effective_from is None or o.effective_from <= fold.cutoff_date)
                ):
                    fold_store_roles[o.store_key] = o.customer_role or "terminal"
                    fold_train_pair_qty[k][o.business_date] += o.net_base_qty
                    fold_train_store_qty[o.store_key][o.business_date] += o.net_base_qty
                if (
                    fold.eval_start <= o.business_date <= fold.eval_end
                    and (o.reversed_on is None or o.reversed_on > fold.eval_end)
                    and (o.effective_from is None or o.effective_from <= fold.eval_end)
                ):
                    fold_eval_pair_qty[k][o.business_date] += o.net_base_qty
                    fold_eval_pair_rev[k][o.business_date] += o.net_revenue_cents
                    ex_c = fold_eval_pair_cost[k].get(o.business_date, 0)
                    if ex_c is None or o.cost_missing or o.net_cost_cents is None:
                        fold_eval_pair_cost[k][o.business_date] = None
                    else:
                        fold_eval_pair_cost[k][o.business_date] = ex_c + o.net_cost_cents
        else:
            fold_train_pair_qty = pair_day_qty
            fold_train_store_qty = store_day_qty
            fold_eval_pair_qty = pair_day_qty
            fold_eval_pair_rev = pair_day_rev
            fold_eval_pair_cost = pair_day_cost
            fold_store_roles = store_roles

        # 本折固定评估池：仅纳入在 train_start..cutoff_date 内有过正净销的 (store, sku)
        active_pairs: list[tuple[str, str]] = []
        active_stores_by_role: dict[str, set[str]] = defaultdict(set)
        train_pair_total: dict[tuple[str, str], Decimal] = {}

        for (st, sku), dmap in fold_train_pair_qty.items():
            tr_tot = sum((dmap.get(d, _ZERO) for d in train_dates), _ZERO)
            if tr_tot > _ZERO:
                active_pairs.append((st, sku))
                train_pair_total[(st, sku)] = tr_tot
                active_stores_by_role[fold_store_roles.get(st, "terminal")].add(st)
                fold_seen_stores.add(st)

        if not active_pairs:
            continue

        # 按同类型门店计算「全同行均值（未卖同行记 0）」供 channel_hot_rank_baseline 使用
        role_sku_sum: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
        for (st, sku), tr_tot in train_pair_total.items():
            r_name = fold_store_roles.get(st, "terminal")
            role_sku_sum[(r_name, sku)] += tr_tot

        wknd_mults = _estimate_store_weekend_multipliers(
            fold_train_store_qty, fold_store_roles, train_dates
        )

        # 逐策略生成本折预测与实际值（严格零未来泄露）
        fold_preds: dict[str, dict[tuple[str, str], Decimal]] = defaultdict(dict)
        fold_actuals: dict[tuple[str, str], Decimal] = {}
        fold_gp_map: dict[tuple[str, str], int | None] = {}

        for st, sku in active_pairs:
            dmap = fold_train_pair_qty[(st, sku)]
            eval_dmap = fold_eval_pair_qty.get((st, sku), {})
            series_full = [max(_ZERO, dmap.get(d, _ZERO)) for d in train_dates]
            series_short = [max(_ZERO, dmap.get(d, _ZERO)) for d in short_dates]

            rate_ma28 = sum(series_full, _ZERO) / Decimal(len(series_full))
            rate_ma14 = sum(series_short, _ZERO) / Decimal(len(series_short))
            rate_ewma = _ewma_daily_rate(series_full)
            rate_winsor = _winsorized_mean_p95(series_full)
            rate_ens = (rate_ewma + rate_winsor) / Decimal("2")

            wk_factor = _weekend_horizon_factor(
                eval_dates, train_dates, wknd_mults.get(st, _ONE)
            )
            rate_wknd = rate_ma14 * wk_factor

            # 同类型全同行均值（扣除本店、未卖同行记 0，严格对齐 V0.2 2x2 消融结论）
            r_name = fold_store_roles.get(st, "terminal")
            peer_set = active_stores_by_role[r_name]
            peer_cnt = len(peer_set) - (1 if st in peer_set else 0)
            if peer_cnt > 0:
                peer_total = role_sku_sum[(r_name, sku)] - train_pair_total.get((st, sku), _ZERO)
                rate_channel_hot = (peer_total / Decimal(peer_cnt)) / Decimal(train_window_days)
            else:
                rate_channel_hot = rate_ma28

            h_dec = Decimal(horizon_days)
            fold_preds["ma28_baseline"][(st, sku)] = rate_ma28 * h_dec
            fold_preds["ma14_baseline"][(st, sku)] = rate_ma14 * h_dec
            fold_preds["ewma_hl7_shadow"][(st, sku)] = rate_ewma * h_dec
            fold_preds["ewma_winsor_ensemble_shadow"][(st, sku)] = rate_ens * h_dec
            fold_preds["weekend_archetype_adjusted_shadow"][(st, sku)] = rate_wknd * h_dec
            fold_preds["channel_hot_rank_baseline"][(st, sku)] = rate_channel_hot * h_dec

            act_qty = max(_ZERO, sum((eval_dmap.get(d, _ZERO) for d in eval_dates), _ZERO))
            fold_actuals[(st, sku)] = act_qty

            # 精确估算该评估窗有符号毛利（仅当全域 cost_coverage_ok 且本单元格无缺失成本时）
            if cost_coverage_ok:
                eval_rev_map = fold_eval_pair_rev.get((st, sku), {})
                eval_cost_map = fold_eval_pair_cost.get((st, sku), {})
                rev_sum = sum(eval_rev_map.get(d, 0) for d in eval_dates)
                cost_vals = [eval_cost_map[d] for d in eval_dates if d in eval_cost_map]
                if any(c is None for c in cost_vals):
                    fold_gp_map[(st, sku)] = None
                else:
                    c_sum = sum(int(c) for c in cost_vals if c is not None)
                    fold_gp_map[(st, sku)] = rev_sum - c_sum
            else:
                fold_gp_map[(st, sku)] = None

        total_pair_obs += len(active_pairs)

        # 按 metric_scope 汇总误差指标，同时计算每店 Top-K 命中率/覆盖率与毛利贡献
        pairs_by_store: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for pair in active_pairs:
            pairs_by_store[pair[0]].append(pair)

        for sid, _, _ in strategy_specs:
            preds = fold_preds[sid]
            if metric_scope == "item":
                for pair in active_pairs:
                    st = pair[0]
                    act = fold_actuals[pair]
                    err = abs(preds[pair] - act)
                    abs_err_sum[sid] += err
                    actual_sum[sid] += act
                    eval_count[sid] += 1
                    store_abs_err[sid][st] += err
                    store_actual[sid][st] += act
            else:
                # portfolio 维度：按门店合计预测 vs 门店合计实销
                for st, st_pairs in pairs_by_store.items():
                    pred_st = sum((preds[p] for p in st_pairs), _ZERO)
                    act_st = sum((fold_actuals[p] for p in st_pairs), _ZERO)
                    err = abs(pred_st - act_st)
                    abs_err_sum[sid] += err
                    actual_sum[sid] += act_st
                    eval_count[sid] += 1
                    store_abs_err[sid][st] += err
                    store_actual[sid][st] += act_st

            # Top-K 复购命中率、覆盖率与估算毛利（逐门店取前 K，再聚合）
            for _st, st_pairs in pairs_by_store.items():
                k_eff = min(top_k, len(st_pairs))
                ranked_pred = sorted(
                    st_pairs,
                    key=lambda p: (-preds[p], p[1]),
                )[:k_eff]
                pos_actual_sorted = sorted(
                    [p for p in st_pairs if fold_actuals[p] > _ZERO],
                    key=lambda p: (-fold_actuals[p], p[1]),
                )
                actual_topk_set = set(pos_actual_sorted[:k_eff])
                hits = sum(1 for p in ranked_pred if fold_actuals[p] > _ZERO)
                cov_hits = sum(1 for p in ranked_pred if p in actual_topk_set)
                topk_hits_num[sid] += hits
                topk_hits_den[sid] += k_eff
                topk_cov_num[sid] += cov_hits
                topk_cov_den[sid] += len(actual_topk_set)
                if cost_coverage_ok:
                    for p in ranked_pred:
                        gp = fold_gp_map.get(p)
                        if gp is not None:
                            topk_gp_cents[sid] += gp

    # 汇总基线门店级 WMAPE 供跨店方向一致率对照
    base_sid = "ma28_baseline"
    base_store_wmape: dict[str, Decimal | None] = {}
    for st in all_stores:
        act_st = store_actual[base_sid].get(st, _ZERO)
        if act_st > _ZERO:
            base_store_wmape[st] = _q4(store_abs_err[base_sid][st] / act_st)
        else:
            base_store_wmape[st] = None

    base_total_wmape = (
        _q4(abs_err_sum[base_sid] / actual_sum[base_sid])
        if actual_sum[base_sid] > _ZERO
        else None
    )

    summaries: list[StrategyBacktestSummary] = []
    for sid, label, role in strategy_specs:
        w_val = _q4(abs_err_sum[sid] / actual_sum[sid]) if actual_sum[sid] > _ZERO else None
        mae_val = _q4(abs_err_sum[sid] / Decimal(eval_count[sid])) if eval_count[sid] > 0 else None
        delta_vs_base = (
            _q4(w_val - base_total_wmape)
            if (w_val is not None and base_total_wmape is not None)
            else None
        )
        per_store_str: dict[str, str | None] = {}
        wins = 0
        comparable_stores = 0
        for st in all_stores:
            act_st = store_actual[sid].get(st, _ZERO)
            if act_st > _ZERO:
                st_w = _q4(store_abs_err[sid][st] / act_st)
                per_store_str[st] = str(st_w)
                bw = base_store_wmape.get(st)
                if bw is not None:
                    comparable_stores += 1
                    if sid != base_sid and st_w < bw:
                        wins += 1
            else:
                per_store_str[st] = None

        summaries.append(
            StrategyBacktestSummary(
                strategy_id=sid,
                label=label,
                role=role,
                fold_count=len(folds),
                evaluated_pairs=eval_count[sid],
                wmape=w_val,
                mae=mae_val,
                topk_hit_rate=_ratio_dec(topk_hits_num[sid], topk_hits_den[sid]),
                topk_coverage_rate=_ratio_dec(topk_cov_num[sid], topk_cov_den[sid]),
                estimated_gross_profit_cents=(topk_gp_cents[sid] if cost_coverage_ok else None),
                store_win_count=wins,
                store_total_count=comparable_stores,
                store_win_ratio=f"{wins}/{comparable_stores}",
                vs_baseline_wmape_delta=delta_vs_base,
                per_store_wmape=per_store_str,
            )
        )

    # 选取表现最优的 shadow 候选策略（误差不高于基线且至少优于基线）
    shadow_candidates = [
        s for s in summaries if s.role == "shadow_candidate" and s.wmape is not None
    ]
    best_shadow = (
        min(shadow_candidates, key=lambda s: (s.wmape if s.wmape is not None else Decimal("999")))
        if shadow_candidates
        else None
    )
    recommended_shadow = (
        best_shadow.strategy_id
        if (
            best_shadow is not None
            and best_shadow.vs_baseline_wmape_delta is not None
            and best_shadow.vs_baseline_wmape_delta <= _ZERO
        )
        else None
    )

    reasons: list[str] = []
    gate_status: BacktestGateStatus
    if total_pair_obs < min_samples or base_total_wmape is None:
        gate_status = "insufficient_data"
        reasons.append(
            f"有效门店×单品评估观测仅 {total_pair_obs} 条（或评估窗总实销为 0），"
            f"低于最小样本门槛 {min_samples}，返回 insufficient_data"
        )
    elif require_return_coverage and unallocated_header_returns > 0:
        gate_status = "insufficient_data"
        reasons.append(
            f"已开启退货覆盖强门禁，但本区间存在 {unallocated_header_returns} 笔"
            "已确认单头未分配退货（缺 std_return_lines），无法证明净退货完整，"
            "返回 insufficient_data"
        )
    elif require_return_coverage and return_coverage_ok is False:
        gate_status = "insufficient_data"
        reasons.append(
            "已开启退货覆盖强门禁，但 sync_batch_coverage(domain='returns') 逐日覆盖不完整："
            + "；".join(return_coverage_reasons or ("覆盖缺失",))
            + "，返回 insufficient_data"
        )
    elif require_return_coverage and return_coverage_ok is None and return_rows_observed == 0:
        gate_status = "insufficient_data"
        reasons.append("已开启退货覆盖强门禁，但本区间缺退货单据覆盖，返回 insufficient_data")
    elif regime_break_detected:
        gate_status = "insufficient_data"
        reasons.append(
            f"检测到 {len(regime_flags)} 处结构断点（regime_break），"
            "阻断自动晋级以避免异常单据污染回测结论"
        )
    elif best_shadow is not None and best_shadow.vs_baseline_wmape_delta is not None:
        if best_shadow.vs_baseline_wmape_delta <= _ZERO:
            gate_status = "passed"
            reasons.append(
                f"最佳灰度候选 {best_shadow.strategy_id} 在 {len(folds)} 个不重叠折上"
                f"相对 {base_sid} 误差变化 {best_shadow.vs_baseline_wmape_delta}，"
                f"跨店方向一致 {best_shadow.store_win_ratio}（待人工签认后方可晋级）"
            )
        else:
            gate_status = "failed"
            reasons.append("全部候选策略在留出不重叠折上均未能跑赢 28 天均值基线（退化拦截）")
    else:
        gate_status = "insufficient_data"
        reasons.append("候选策略缺少可计算误差，返回 insufficient_data")

    return ERPBacktestReport(
        tenant_id=tenant_id,
        metric_scope=metric_scope,
        history_start=h_start,
        history_end=h_end,
        train_window_days=train_window_days,
        horizon_days=horizon_days,
        embargo_days=embargo_days,
        top_k=top_k,
        folds=folds,
        active_store_count=len(fold_seen_stores) if fold_seen_stores else len(all_stores),
        active_pair_observations=total_pair_obs,
        gate_status=gate_status,
        regime_break_detected=regime_break_detected,
        regime_break_flags=regime_flags,
        cost_coverage_ok=cost_coverage_ok,
        cost_missing_ratio=cost_missing_ratio,
        return_rows_observed=return_rows_observed,
        return_coverage_ok=return_coverage_ok,
        return_coverage_reasons=tuple(return_coverage_reasons),
        unallocated_header_returns=unallocated_header_returns,
        baseline_strategy_id=base_sid,
        recommended_shadow_strategy_id=recommended_shadow,
        strategies=tuple(summaries),
        reasons=tuple(reasons),
        disclosures=tuple(disclosures),
        data_authenticity=data_authenticity,
    )


def _require_backtest_rls_readonly(session: Session, tenant_id: str) -> tuple[str, str, str]:
    """Fail-Closed 核验：RLS 上下文 + 角色白名单(boss/finance/ops) + PG 内核只读事务锁。"""
    t_id = tenant_id.strip() if isinstance(tenant_id, str) else ""
    if not t_id:
        raise ValueError("tenant_id 必须为非空字符串")
    row = session.execute(
        text(
            "SELECT current_setting('app.tenant_id', true),"
            "       current_setting('app.role', true),"
            "       current_setting('app.user_id', true),"
            "       current_setting('transaction_read_only', true)"
        )
    ).one()
    s_tenant = str(row[0] or "").strip()
    s_role = str(row[1] or "").strip()
    s_user = str(row[2] or "").strip()
    ro_state = str(row[3] or "").strip().lower()
    if not s_tenant or not s_role or not s_user:
        raise PermissionError(
            "历史滚动回测必须在有效 rls_session 上下文内执行（缺少 app.tenant_id/role/user_id）"
        )
    if s_tenant != t_id:
        raise PermissionError(f"租户上下文不匹配：会话 {s_tenant!r} != 入参 {t_id!r}")
    if s_role not in BACKTEST_ALLOWED_ROLES:
        raise PermissionError(
            f"历史滚动回测仅限 boss / finance / ops 角色执行，拒绝角色 {s_role!r}"
        )
    if ro_state != "on":
        raise PermissionError(
            f"历史滚动回测强制要求只读事务锁（transaction_read_only=on），当前为 {ro_state!r}"
        )
    return s_tenant, s_role, s_user


_DB_SALES_OBSERVATIONS_SQL = text(
    f"""
    WITH hdr_rev_order AS MATERIALIZED (
        SELECT rev.original_doc_id,
               MIN(rev.business_date) AS header_rev_on
        FROM std_sales_orders rev
        LEFT JOIN std_sales_order_lines rl
          ON rl.order_id = rev.order_id AND rl.tenant_id = rev.tenant_id
        WHERE rev.tenant_id = :t
          AND rev.order_status = 'confirmed'
          AND rev.is_reversal = TRUE
          AND rev.original_doc_id IS NOT NULL
          AND (CAST(:d1 AS date) IS NULL OR rev.business_date >= CAST(:d1 AS date))
          AND (CAST(:d2 AS date) IS NULL OR rev.business_date <= CAST(:d2 AS date))
        GROUP BY rev.original_doc_id
        HAVING BOOL_OR(rl.line_id IS NULL)
    )
    SELECT
        o.business_date,
        hro.header_rev_on AS reversed_on,
        CAST(NULL AS date) AS effective_from,
        COALESCE(v.canonical_key, 'cust:id:' || c.customer_id::TEXT) AS store_key,
        COALESCE(c.customer_role, 'terminal') AS customer_role,
        p.sku,
        COALESCE(p.base_category, '未分类') AS base_category,
        l.trade_qty,
        l.base_qty,
        l.trade_unit_price_cents,
        COALESCE(l.is_free_gift, FALSE) AS is_free_gift,
        CASE WHEN NULLIF(l.cost_amount_cents, 0) IS NOT NULL AND l.base_qty > 0
             THEN l.cost_amount_cents::numeric / l.base_qty
             ELSE l.unit_cost_cents END AS line_cost_cents,
        CASE WHEN o.batch_id NOT IN ({ZHOUPU_BATCHES_SQL})
             THEN p.unit_cost_cents END AS prod_cost_cents,
        1 AS obs_sign
    FROM std_sales_orders o
    JOIN {COSTED_SALES_LINES_SQL} l
      ON l.order_id = o.order_id AND l.tenant_id = o.tenant_id
    JOIN std_customers c
      ON c.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
     AND c.tenant_id = o.tenant_id
    LEFT JOIN v_canonical_customers v
      ON v.customer_id = c.customer_id AND v.tenant_id = o.tenant_id
    JOIN std_products p
      ON p.product_id = l.product_id AND p.tenant_id = o.tenant_id
    LEFT JOIN hdr_rev_order hro ON hro.original_doc_id = o.order_id
    WHERE o.tenant_id = :t
      AND o.order_status = 'confirmed'
      AND COALESCE(o.is_reversal, FALSE) = FALSE
      AND c.customer_role <> 'walk_in_pool'
      AND (CAST(:d1 AS date) IS NULL OR o.business_date >= CAST(:d1 AS date))
      AND (CAST(:d2 AS date) IS NULL OR o.business_date <= CAST(:d2 AS date))
    UNION ALL
    SELECT
        orig.business_date AS business_date,
        hro.header_rev_on AS reversed_on,
        rev.business_date AS effective_from,
        COALESCE(v.canonical_key, 'cust:id:' || c.customer_id::TEXT) AS store_key,
        COALESCE(c.customer_role, 'terminal') AS customer_role,
        p.sku,
        COALESCE(p.base_category, '未分类') AS base_category,
        l.trade_qty,
        l.base_qty,
        l.trade_unit_price_cents,
        COALESCE(l.is_free_gift, FALSE) AS is_free_gift,
        CASE WHEN NULLIF(l.cost_amount_cents, 0) IS NOT NULL AND l.base_qty > 0
             THEN l.cost_amount_cents::numeric / l.base_qty
             ELSE l.unit_cost_cents END AS line_cost_cents,
        CASE WHEN rev.batch_id NOT IN ({ZHOUPU_BATCHES_SQL})
             THEN p.unit_cost_cents END AS prod_cost_cents,
        -1 AS obs_sign
    FROM std_sales_orders rev
    JOIN std_sales_orders orig
      ON orig.order_id = rev.original_doc_id
     AND orig.tenant_id = rev.tenant_id
     AND orig.order_status = 'confirmed'
     AND COALESCE(orig.is_reversal, FALSE) = FALSE
    JOIN {COSTED_SALES_LINES_SQL} l
      ON l.order_id = rev.order_id AND l.tenant_id = rev.tenant_id
    JOIN std_customers c
      ON c.customer_id = COALESCE(orig.delivery_store_id, orig.billing_customer_id)
     AND c.tenant_id = orig.tenant_id
    LEFT JOIN v_canonical_customers v
      ON v.customer_id = c.customer_id AND v.tenant_id = orig.tenant_id
    JOIN std_products p
      ON p.product_id = l.product_id AND p.tenant_id = rev.tenant_id
    LEFT JOIN hdr_rev_order hro ON hro.original_doc_id = orig.order_id
    WHERE rev.tenant_id = :t
      AND rev.order_status = 'confirmed'
      AND rev.is_reversal = TRUE
      AND rev.original_doc_id IS NOT NULL
      AND c.customer_role <> 'walk_in_pool'
      AND (CAST(:d1 AS date) IS NULL OR orig.business_date >= CAST(:d1 AS date))
      AND (CAST(:d2 AS date) IS NULL OR orig.business_date <= CAST(:d2 AS date))
      AND (CAST(:d2 AS date) IS NULL OR rev.business_date <= CAST(:d2 AS date))
    ORDER BY business_date ASC
    """
)


_DB_RETURN_OBSERVATIONS_SQL = text(
    f"""
    WITH reversed_returns AS MATERIALIZED (
        SELECT rrev.original_doc_id, MIN(rrev.business_date) AS reversed_on
        FROM std_returns rrev
        WHERE rrev.tenant_id = :t
          AND rrev.is_reversal = TRUE
          AND rrev.return_status = 'confirmed'
          AND rrev.original_doc_id IS NOT NULL
          AND (CAST(:d1 AS date) IS NULL OR rrev.business_date >= CAST(:d1 AS date))
          AND (CAST(:d2 AS date) IS NULL OR rrev.business_date <= CAST(:d2 AS date))
        GROUP BY rrev.original_doc_id
    )
    SELECT
        r.business_date,
        rr.reversed_on,
        COALESCE(v.canonical_key, 'cust:id:' || c.customer_id::TEXT) AS store_key,
        COALESCE(c.customer_role, 'terminal') AS customer_role,
        p.sku,
        COALESCE(p.base_category, '未分类') AS base_category,
        rl.trade_qty,
        rl.base_qty,
        rl.trade_unit_price_cents,
        COALESCE(rl.is_free_gift, FALSE) AS is_free_gift,
        CASE WHEN NULLIF(sol.cost_amount_cents, 0) IS NOT NULL AND sol.base_qty > 0
             THEN sol.cost_amount_cents::numeric / sol.base_qty
             ELSE sol.unit_cost_cents END AS line_cost_cents,
        CASE WHEN COALESCE(src.batch_id, r.batch_id) NOT IN ({ZHOUPU_BATCHES_SQL})
             THEN p.unit_cost_cents END AS prod_cost_cents
    FROM std_returns r
    JOIN std_return_lines rl
      ON rl.return_id = r.return_id AND rl.tenant_id = r.tenant_id
    JOIN std_customers c
      ON c.customer_id = r.customer_id AND c.tenant_id = r.tenant_id
    LEFT JOIN v_canonical_customers v
      ON v.customer_id = c.customer_id AND v.tenant_id = r.tenant_id
    JOIN std_products p
      ON p.product_id = rl.product_id AND p.tenant_id = r.tenant_id
    LEFT JOIN {COSTED_SALES_LINES_SQL} sol
      ON sol.line_id = rl.source_line_id AND sol.tenant_id = r.tenant_id
    LEFT JOIN std_sales_orders src
      ON src.order_id = sol.order_id AND src.tenant_id = r.tenant_id
    LEFT JOIN reversed_returns rr
      ON rr.original_doc_id = r.return_id
    WHERE r.tenant_id = :t
      AND r.return_status = 'confirmed'
      AND COALESCE(r.is_reversal, FALSE) = FALSE
      AND c.customer_role <> 'walk_in_pool'
      AND (CAST(:d1 AS date) IS NULL OR r.business_date >= CAST(:d1 AS date))
      AND (CAST(:d2 AS date) IS NULL OR r.business_date <= CAST(:d2 AS date))
    ORDER BY r.business_date ASC
    """
)


def _row_to_observation(row: Any, *, sign: int) -> DailyOrderObservation | None:
    if bool(row["is_free_gift"]):
        return None
    trade_qty = Decimal(str(row["trade_qty"]))
    base_qty = Decimal(str(row["base_qty"]))
    price_cents = Decimal(str(row["trade_unit_price_cents"]))
    if base_qty <= _ZERO:
        return None

    line_cost = Decimal(str(row["line_cost_cents"])) if row["line_cost_cents"] is not None else None
    prod_cost = Decimal(str(row["prod_cost_cents"])) if row["prod_cost_cents"] is not None else None
    eff_cost: Decimal | None = None
    if line_cost is not None and line_cost > _ZERO:
        eff_cost = line_cost
    elif prod_cost is not None and prod_cost > _ZERO:
        eff_cost = prod_cost

    sign_d = Decimal(sign)
    net_qty = base_qty * sign_d
    rev_on = row.get("reversed_on") if isinstance(row, Mapping) else None
    eff_from = row.get("effective_from") if isinstance(row, Mapping) else None
    net_rev = _q_int(trade_qty * price_cents * sign_d)
    if eff_cost is None:
        return DailyOrderObservation(
            business_date=row["business_date"],
            store_key=str(row["store_key"]),
            customer_role=str(row["customer_role"]),
            sku=str(row["sku"]),
            category=str(row["base_category"]),
            net_base_qty=net_qty,
            net_revenue_cents=net_rev,
            net_cost_cents=None,
            cost_missing=True,
            order_count=1 if sign > 0 else 0,
            reversed_on=rev_on,
            effective_from=eff_from,
        )
    net_cost = _q_int(base_qty * eff_cost * sign_d)
    return DailyOrderObservation(
        business_date=row["business_date"],
        store_key=str(row["store_key"]),
        customer_role=str(row["customer_role"]),
        sku=str(row["sku"]),
        category=str(row["base_category"]),
        net_base_qty=net_qty,
        net_revenue_cents=net_rev,
        net_cost_cents=net_cost,
        cost_missing=False,
        order_count=1 if sign > 0 else 0,
        reversed_on=rev_on,
        effective_from=eff_from,
    )


def run_erp_rolling_backtest_db(
    session: Session,
    tenant_id: str,
    *,
    history_start: date | None = None,
    history_end: date | None = None,
    train_window_days: int = 28,
    horizon_days: int = 7,
    embargo_days: int = 0,
    top_k: int = 20,
    min_folds: int = 2,
    min_samples: int = 5,
    metric_scope: MetricScope = "item",
    max_missing_cost_ratio: Decimal = Decimal("0.10"),
    require_return_coverage: bool = False,
    data_authenticity: DataAuthenticity = "erp_live_readonly",
) -> ERPBacktestReport:
    """直接消费本仓 PostgreSQL FORCE RLS 表执行只读滚动时间切分回测（FB-WO-02 主入口）。"""
    _require_backtest_rls_readonly(session, tenant_id)

    params = {"t": tenant_id, "d1": history_start, "d2": history_end}
    sales_rows = session.execute(_DB_SALES_OBSERVATIONS_SQL, params).mappings().all()
    return_rows = session.execute(_DB_RETURN_OBSERVATIONS_SQL, params).mappings().all()

    observations: list[DailyOrderObservation] = []
    for r in sales_rows:
        obs = _row_to_observation(r, sign=int(r["obs_sign"]))
        if obs is not None:
            observations.append(obs)
    ret_valid = 0
    for r in return_rows:
        obs = _row_to_observation(r, sign=-1)
        if obs is not None:
            ret_valid += 1
            observations.append(obs)

    unallocated_header_returns = int(
        session.scalar(
            text(
                """
                SELECT COUNT(*)
                FROM std_returns r
                WHERE r.tenant_id = :t
                  AND r.return_status = 'confirmed'
                  AND COALESCE(r.is_reversal, FALSE) = FALSE
                  AND r.header_return_amount_cents IS NOT NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM std_return_lines rl WHERE rl.return_id = r.return_id
                  )
                  AND (CAST(:d1 AS date) IS NULL OR r.business_date >= CAST(:d1 AS date))
                  AND (CAST(:d2 AS date) IS NULL OR r.business_date <= CAST(:d2 AS date))
                """
            ),
            params,
        )
        or 0
    )

    return_coverage_ok: bool | None = None
    return_coverage_reasons: list[str] = []
    if require_return_coverage:
        from shangmao.reconcile.metrics import return_coverage_for_period

        date_candidates = [
            r["business_date"]
            for r in [*sales_rows, *return_rows]
            if isinstance(r.get("business_date"), date)
        ]
        cov_start = history_start or (min(date_candidates) if date_candidates else None)
        cov_last = history_end or (max(date_candidates) if date_candidates else None)
        if cov_start is not None and cov_last is not None:
            cov = return_coverage_for_period(
                session,
                tenant_id,
                cov_start.isoformat(),
                (cov_last + timedelta(days=1)).isoformat(),
            )
            return_coverage_ok = bool(cov.get("complete"))
            return_coverage_reasons = [str(x) for x in (cov.get("reasons") or [])]
            if not return_coverage_ok and not return_coverage_reasons:
                return_coverage_reasons = [str(cov.get("note") or "退货覆盖不完整")]
        else:
            return_coverage_ok = False
            return_coverage_reasons = ["无法确定回测期间，退货逐日覆盖待核"]

    return run_erp_rolling_backtest(
        tenant_id=tenant_id,
        observations=observations,
        train_window_days=train_window_days,
        horizon_days=horizon_days,
        embargo_days=embargo_days,
        top_k=top_k,
        min_folds=min_folds,
        min_samples=min_samples,
        metric_scope=metric_scope,
        max_missing_cost_ratio=max_missing_cost_ratio,
        return_rows_observed=ret_valid,
        require_return_coverage=require_return_coverage,
        return_coverage_ok=return_coverage_ok,
        return_coverage_reasons=tuple(return_coverage_reasons),
        unallocated_header_returns=unallocated_header_returns,
        data_authenticity=data_authenticity,
        history_start=history_start,
        history_end=history_end,
    )
