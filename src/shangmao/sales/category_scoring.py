"""防单分项退化护栏的品类加权。

信号：availability（可售）/ exclusivity（专供）/ expiry（效期）/ facility（设施）。
- 缺项留 None，绝不填 0 或默认分；
- 有效分项 < 2 -> 单信号降级：不做 8 品类权重放大、不跨组混排，
  只按单信号原样披露（degraded=True）；
- 有效分项 >= 2：按有效权重归一加权。
权重来自 configs/categories/prototypes_v1.yaml。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

MIN_VALID_SIGNALS = 2
SIGNAL_KEYS = ("availability", "exclusivity", "expiry", "facility")

DEFAULT_WEIGHTS: dict[str, float] = {
    "availability": 0.4,
    "exclusivity": 0.2,
    "expiry": 0.2,
    "facility": 0.2,
}


@dataclass(frozen=True)
class ScoringResult:
    degraded: bool
    score: float | None            # 降级/被排除时为 None
    valid_signals: tuple[str, ...]
    single_signal: tuple[str, float] | None = None  # 降级时披露的那一项
    excluded: bool = False         # 闸门排除（不可售/不适用）：不上榜
    exclude_reason: str = ""


def load_weights(path: Path | None = None) -> dict[str, float]:
    if path is None or not path.exists():
        return dict(DEFAULT_WEIGHTS)
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    weights = raw.get("signal_weights") if isinstance(raw, dict) else None
    if not isinstance(weights, dict):
        return dict(DEFAULT_WEIGHTS)
    return {k: float(weights[k]) for k in SIGNAL_KEYS if k in weights}


def score_lead(
    signals: dict[str, float | None], weights: dict[str, float] | None = None
) -> ScoringResult:
    """给一条 (店×品类) 线索打分。signals 缺项必须传 None。"""
    w = weights or DEFAULT_WEIGHTS
    unknown = set(signals) - set(SIGNAL_KEYS)
    if unknown:
        raise ValueError(f"未知信号分项: {sorted(unknown)}")
    # 闸门优先于加权：可售为 0 = 不可售，直接排除，不得打分上榜
    if signals.get("availability") == 0:
        return ScoringResult(degraded=False, score=None,
                             valid_signals=tuple(k for k, v in signals.items()
                                                 if v is not None),
                             excluded=True, exclude_reason="可售为 0（无货/不适用）")
    valid = {k: float(v) for k, v in signals.items() if v is not None}
    if len(valid) < MIN_VALID_SIGNALS:
        key, value = next(iter(valid.items())) if valid else ("", 0.0)
        return ScoringResult(
            degraded=True,
            score=None,
            valid_signals=tuple(valid),
            single_signal=(key, value) if valid else None,
        )
    total_w = sum(w[k] for k in valid)
    if total_w <= 0:
        raise ValueError("有效分项权重和为 0")
    score = sum(valid[k] * w[k] for k in valid) / total_w
    return ScoringResult(degraded=False, score=score, valid_signals=tuple(valid))


def rank_leads(
    leads: list[tuple[str, ScoringResult]],
) -> tuple[list[tuple[str, float]], list[str], list[str]]:
    """排序：只有正常打分的参与排序；降级单列披露，闸门排除的不上榜。"""
    ranked = sorted(
        ((name, r.score) for name, r in leads
         if not r.degraded and not r.excluded and r.score is not None),
        key=lambda x: x[1],
        reverse=True,
    )
    degraded_names = [name for name, r in leads if r.degraded and not r.excluded]
    excluded_names = [name for name, r in leads if r.excluded]
    return ranked, degraded_names, excluded_names
