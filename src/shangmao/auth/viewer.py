"""纯领域访问者上下文、岗位权限矩阵与敏感键扫雷工具（零 HTTP / FastAPI 依赖）。

本模块将原置于 `shangmao.api.cockpit_auth` 的纯数据结构与纯权限常量下沉到 `shangmao.auth`，
使 `diagnosis`、`updater`、`modules`、`mcp_server` 等领域/基础设施子包不再反向依赖 `shangmao.api`。
`shangmao.api.cockpit_auth` 保持全量向后兼容 re-export。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from shangmao.db.session import STAFF_ROLES

FINANCE_ROLES: frozenset[str] = frozenset({"boss", "finance", "admin"})
BOSS_ADMIN_ROLES: frozenset[str] = frozenset({"boss", "admin"})
COST_VISIBLE_ROLES: frozenset[str] = frozenset({"boss", "finance", "admin"})
SCM_COST_ROLES: frozenset[str] = frozenset({"boss", "finance", "scm", "admin"})
STAFF_ROLE_SET: frozenset[str] = frozenset(STAFF_ROLES)
ALL_ROLES: frozenset[str] = STAFF_ROLE_SET | {"sales"}

# 12 个驾驶舱视角与允许岗位矩阵
TAB_ROLES: dict[str, frozenset[str]] = {
    "overview": ALL_ROLES,
    "target-profit": ALL_ROLES,
    "weekly": ALL_ROLES,
    "operations": ALL_ROLES,
    "products": ALL_ROLES,
    "efficiency": ALL_ROLES,
    "data-ontology": STAFF_ROLE_SET,
    "finance": FINANCE_ROLES,
    "procurement": STAFF_ROLE_SET,
    "fulfillment": STAFF_ROLE_SET,
    "expenses-roi": FINANCE_ROLES,
    # 商圈洞察含毛利四象限与同商圈缺口，仅管理岗可见（sales 直接 403）
    "distill-insights": STAFF_ROLE_SET,
}

# 按敏感度分档的键名片段（用于纵深防御扫雷，扫描投影前的原始载荷）
SENSITIVE_FIN_KEY_FRAGMENTS: tuple[str, ...] = (
    "gross_profit",
    "gp1",
    "gp2",
    "gross_margin",
    "fee_ledger",
    "ar_balance",
    "balance_cents",
    "confirmed_comp",
    "advanced_cents",
    "cost_offset",
    "settled_cents",
    "bank_cents",
    "missing_cost_revenue",
    "payable",
    "prepayment",
    "ap_net_balance",
    "ap_maturity",
    "working_capital",
    "due_7d",
    "due_30d",
    "due_later",
    "due_unknown",
    "bucket_0_30",
    "bucket_31_60",
    "bucket_61_90",
    "bucket_91_plus",
    "bucket_unknown",
    "credit_balance",
    "overdue_1_30",
    "overdue_31_60",
    "overdue_61_plus",
    "overdue_unknown",
    "ar_aging",
)

SENSITIVE_SCM_COST_KEY_FRAGMENTS: tuple[str, ...] = (
    "unit_cost",
    "cost_cents",
    "inventory_value",
    "stock_value",
    "book_value",
    "total_po_amount",
    "min_unit_price_cents",
    "max_unit_price_cents",
)

SENSITIVE_STAFF_KEY_FRAGMENTS: tuple[str, ...] = (
    "quarantine_pending",
)

# 禁止在 sales 响应载荷中出现的敏感键片段（兼容既有接口并补齐漏检片段）
SENSITIVE_SALES_KEY_FRAGMENTS: tuple[str, ...] = (
    *SENSITIVE_SCM_COST_KEY_FRAGMENTS,
    *SENSITIVE_FIN_KEY_FRAGMENTS,
    *SENSITIVE_STAFF_KEY_FRAGMENTS,
)

# 按岗位禁现键片段矩阵（未知角色 fail-closed 按最严 sales 口径）
ROLE_FORBIDDEN_KEY_FRAGMENTS: dict[str, tuple[str, ...]] = {
    "sales": SENSITIVE_SALES_KEY_FRAGMENTS,
    "ops": (*SENSITIVE_SCM_COST_KEY_FRAGMENTS, *SENSITIVE_FIN_KEY_FRAGMENTS),
    "scm": SENSITIVE_FIN_KEY_FRAGMENTS,
    "finance": (),
    "boss": (),
    "admin": (),
}


@dataclass(frozen=True)
class ViewerContext:
    """已认证的驾驶舱/工作台访问者上下文（统一认证链输出）。"""

    tenant_id: str
    user_id: str
    role: str
    is_demo: bool
    auth_method: str = "unknown"  # session | api_token | wecom | basic | demo
    user_pk: int | None = None
    username: str | None = None
    display_name: str | None = None
    sales_rep_id: str | None = None
    read_only_token: bool = False
    must_change_password: bool = False


def contains_sensitive_keys(payload: Any, role: str) -> list[str]:
    """按岗位递归扫描载荷字典/列表中是否误含该岗位禁止出现的敏感键。"""
    fragments = ROLE_FORBIDDEN_KEY_FRAGMENTS.get(role, SENSITIVE_SALES_KEY_FRAGMENTS)
    if not fragments:
        return []
    hits: list[str] = []

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                kl = str(k).lower()
                if any(frag in kl for frag in fragments):
                    hits.append(str(k))
                _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(payload)
    return hits


def contains_sensitive_sales_keys(payload: Any) -> list[str]:
    """递归检查响应字典/列表中是否误含 sales 禁止出现的敏感键。"""
    return contains_sensitive_keys(payload, "sales")
