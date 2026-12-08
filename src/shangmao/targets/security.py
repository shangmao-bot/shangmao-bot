"""目标与毛利模块私有敏感键扫雷器（不污染全局 viewer.py，生产禁用 assert）。"""

from __future__ import annotations

from typing import Any

from shangmao.auth.viewer import ROLE_FORBIDDEN_KEY_FRAGMENTS, SENSITIVE_SALES_KEY_FRAGMENTS

# 模块私有新增财务敏感词根（严禁出现在 ops / scm / sales 载荷中）
_TARGET_FIN_EXTRA_FRAGMENTS: tuple[str, ...] = (
    "std_front_gm",
    "front_gm",
    "front_gp1",
    "margin_gap",
    "front_surplus",
    "break_even",
    "rebate",
    "claimed_cents",
    "receivable_cents",
    "ref_90d_gm",
    "cost_offset",
    "advance_overhang",
    "total_advanced",
    "excluded_rows_advanced",
    "excluded_book_cost",
    "over_received",
    "gift_cost",
    "snapshot_json",
    "negative_margin",
    "accrued_cents",
    "fee_entries",
)

# ops 角色额外禁止出现的采购金额词根与精确键名
_OPS_PURCHASE_FORBIDDEN_FRAGMENTS: tuple[str, ...] = (
    "purchase_amount",
    "po_amount",
)
_OPS_PURCHASE_EXACT_FORBIDDEN_KEYS: frozenset[str] = frozenset(
    {
        "target_amount_cents",
        "actual_basis_cents",
    }
)

_SALES_EXTRA_FORBIDDEN_FRAGMENTS: tuple[str, ...] = (
    *_TARGET_FIN_EXTRA_FRAGMENTS,
    *_OPS_PURCHASE_FORBIDDEN_FRAGMENTS,
    "target_amount_cents",
    "actual_basis_cents",
    "purchase_target",
    "confirmed_purchase",
    "inventory_days",
    "team_goals",
    "unallocated",
    "orphaned_brand_keys",
)


class TargetPayloadLeakError(RuntimeError):
    """Fail-Closed 敏感字段泄露拦截异常。"""

    def __init__(self, role: str, leaked_keys: list[str]) -> None:
        self.role = role
        self.leaked_keys = leaked_keys
        super().__init__(f"target-profit 载荷安全门禁拦截（role={role}, hits={leaked_keys[:8]}）")


def _fragments_for_role(role: str) -> tuple[str, ...]:
    base = ROLE_FORBIDDEN_KEY_FRAGMENTS.get(role, SENSITIVE_SALES_KEY_FRAGMENTS)
    if role in ("boss", "finance", "admin"):
        return ()
    if role == "scm":
        return (*base, *_TARGET_FIN_EXTRA_FRAGMENTS)
    if role == "ops":
        return (*base, *_TARGET_FIN_EXTRA_FRAGMENTS, *_OPS_PURCHASE_FORBIDDEN_FRAGMENTS)
    # sales 或任意未知角色按最严口径 fail-closed
    return (*base, *_SALES_EXTRA_FORBIDDEN_FRAGMENTS)


def scan_target_payload_leaks(payload: Any, role: str) -> list[str]:
    """递归扫描目标与毛利响应载荷中是否混入当前岗位禁止出现的键或值侧信道。"""
    fragments = _fragments_for_role(role)
    if not fragments:
        return []
    hits: list[str] = []

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                kl = str(k).lower()
                if any(frag in kl for frag in fragments) or (
                    role == "ops" and kl in _OPS_PURCHASE_EXACT_FORBIDDEN_KEYS
                ):
                    hits.append(str(k))
                _walk(v)
            # ops 在 confirmed_purchase 品牌行中严禁携带任何金额字段
            if role == "ops" and node.get("target_basis") == "confirmed_purchase":
                for money_k in (
                    "net_sales_target_amount_cents",
                    "net_sales_actual_cents",
                    "net_sales_remaining_cents",
                    "net_sales_required_daily_cents",
                ):
                    if node.get(money_k) is not None:
                        hits.append(f"confirmed_purchase:{money_k}")
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(payload)
    return hits


def enforce_target_payload_safe(payload: Any, role: str) -> None:
    """生产级 Fail-Closed 校验（禁用 assert，在 python -O 下恒生效）。"""
    hits = scan_target_payload_leaks(payload, role)
    if hits:
        raise TargetPayloadLeakError(role, hits)
