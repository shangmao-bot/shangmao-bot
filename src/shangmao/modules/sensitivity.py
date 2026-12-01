"""四档字段敏感度、岗位放行矩阵与视角口径语义（WO-45）。

严格对应 09 号方案 V0.2 P0-1 / P0-2 / P1-3：
- 数据库层强制隔离：sales vs staff（RLS + 列级授权）；
- 应用层强制隔离：ops / scm / finance / boss（字段敏感度投影 + 6 道编译门禁 + 纵深扫雷）。
"""

from __future__ import annotations

from enum import StrEnum


class Sensitivity(StrEnum):
    """字段级四档敏感度。"""

    PUBLIC = "public"
    STAFF = "staff"
    SCM_COST = "scm_cost"
    FIN_COST = "fin_cost"


class ScopeSemantics(StrEnum):
    """数据集在不同视角下的聚合口径语义。"""

    TENANT_GLOBAL = "tenant_global"
    VIEWER_SCOPED = "viewer_scoped"


ALL_SENSITIVITIES: frozenset[Sensitivity] = frozenset(Sensitivity)

ROLE_CLEARANCE: dict[str, frozenset[Sensitivity]] = {
    "sales": frozenset({Sensitivity.PUBLIC}),
    "ops": frozenset({Sensitivity.PUBLIC, Sensitivity.STAFF}),
    "scm": frozenset({Sensitivity.PUBLIC, Sensitivity.STAFF, Sensitivity.SCM_COST}),
    "finance": ALL_SENSITIVITIES,
    "boss": ALL_SENSITIVITIES,
    "admin": ALL_SENSITIVITIES,
}

KNOWN_ROLES: tuple[str, ...] = ("boss", "admin", "finance", "scm", "ops", "sales")

SENSITIVITY_LABELS: dict[Sensitivity, str] = {
    Sensitivity.PUBLIC: "基础经营数据（按岗位辖区）",
    Sensitivity.STAFF: "企业职员运营数据",
    Sensitivity.SCM_COST: "库存估值与采购成本数据",
    Sensitivity.FIN_COST: "财务毛利与客户应收数据",
}


def clearance_for_role(role: str) -> frozenset[Sensitivity]:
    """返回某岗位放行的敏感度集合；未知角色 fail-closed 仅放行空集。"""
    return ROLE_CLEARANCE.get(role, frozenset())


def role_can_access(role: str, required: frozenset[Sensitivity]) -> bool:
    """判断岗位是否满足所需敏感度集合。"""
    return required.issubset(clearance_for_role(role))


def roles_satisfying(
    required: frozenset[Sensitivity],
    *,
    scope_semantics: ScopeSemantics = ScopeSemantics.VIEWER_SCOPED,
) -> frozenset[str]:
    """根据所需敏感度与口径语义推导允许访问的岗位集合。

    规则：
    - TENANT_GLOBAL 数据集严禁 sales 访问（防止 RLS 下按个人辖区计算造成周转/排行失真）；
    - 其余按四档敏感度严格匹配 ROLE_CLEARANCE。
    """
    allowed: set[str] = set()
    for role in KNOWN_ROLES:
        if scope_semantics == ScopeSemantics.TENANT_GLOBAL and role == "sales":
            continue
        if role_can_access(role, required):
            allowed.add(role)
    return frozenset(allowed)
