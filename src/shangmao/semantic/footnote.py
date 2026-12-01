"""口径回显：所有数字回复尾部必须带 [对象 | 口径 | 期间 | 截数时点]。"""

from __future__ import annotations


def caliber_footnote(obj: str, caliber: str, period: str, cutoff_at: str) -> str:
    pairs = (("对象", obj), ("口径", caliber), ("期间", period), ("截数时点", cutoff_at))
    for label, value in pairs:
        if not value or not value.strip():
            raise ValueError(f"口径回显缺 {label}")
    return f"[{obj} | {caliber} | {period} | 截数 {cutoff_at}]"
