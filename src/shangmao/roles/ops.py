"""运营确定性规则：政策日期/旧品号冲突检测。"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.orm import Session


@dataclass(frozen=True)
class PolicyConflict:
    kind: str      # overlap_period / duplicate_name
    detail: str


def detect_policy_conflicts(session: Session, tenant: str) -> list[PolicyConflict]:
    """同名政策有效期重叠 -> 冲突（执行时不知道按哪条）。"""
    rows = session.execute(
        text(
            """
SELECT a.name, a.policy_id, a.valid_from, a.valid_to, b.policy_id, b.valid_from, b.valid_to
FROM std_policies a
JOIN std_policies b ON a.tenant_id = b.tenant_id AND a.name = b.name
  AND a.policy_id < b.policy_id
  AND a.valid_from <= b.valid_to AND b.valid_from <= a.valid_to
WHERE a.tenant_id = :t
"""
        ),
        {"t": tenant},
    ).all()
    return [
        PolicyConflict(
            "overlap_period",
            f"政策「{name}」有效期重叠：#{aid}({af}~{at}) 与 #{bid}({bf}~{bt})",
        )
        for name, aid, af, at, bid, bf, bt in rows
    ]
