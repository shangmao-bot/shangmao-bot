"""V2.0 最小核参数注册表加载器。

单一真源：`configs_v2/specs/param_registry_v2.yaml`（绝不触碰 V1.2 的 `configs/` 目录）。
定义 6 级优先级、5 种合并算子、6 项不可降级资金安全带、永不猜测字段清单与每行为族 <=5 参数硬红线。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

# 严格 6 级优先级（rank 越小优先级越高）
PRECEDENCE_LAYERS: dict[str, int] = {
    "L1_security_and_safety_floor": 1,
    "L2_customer_finance_signoff": 2,
    "L3_capability_bits": 3,
    "L4_behavior_family_and_mode": 4,
    "L5_role_expression": 5,
    "L6_platform_default": 6,
}

VALID_MERGE_OPS: frozenset[str] = frozenset(
    {
        "union",
        "strictest_bool_true",
        "strictest_threshold",
        "min_budget",
        "explicit_set",
    }
)

VALID_SIMPLE_VALUE_TYPES: frozenset[str] = frozenset(
    {
        "boolean",
        "integer",
        "number",
        "string",
        "list[string]",
        "list[object]",
        "object",
    }
)


def is_valid_value_type(value_type: str) -> bool:
    vt = value_type.strip()
    if vt in VALID_SIMPLE_VALUE_TYPES:
        return True
    if vt.startswith("enum[") and vt.endswith("]"):
        items = [x.strip() for x in vt[5:-1].split(",") if x.strip()]
        return bool(items)
    return False

SAFETY_FLOOR_IDS: tuple[str, ...] = (
    "sf_01_ar_overdue_or_credit_breach",
    "sf_02_payment_vs_ar_gap",
    "sf_03_large_negative_stock",
    "sf_04_large_return_or_reversal",
    "sf_05_expired_policy_in_use",
    "sf_06_verified_cost_inversion_and_near_expiry",
)

NEVER_GUESS_FIELDS: tuple[str, ...] = (
    "unit_cost",
    "credit_term_days",
    "rebate_rate",
    "policy_valid_dates",
    "gross_profit_target",
    "sales_assignment_scope",
    "deployment_topology",
)

# 注册参数中映射自 never_guess_defaults_for 或无书面签认绝不可猜默认的参数键
NEVER_GUESS_PARAM_KEYS: frozenset[str] = frozenset(
    {
        "security.deployment_mode",
        "access.sales_assignment_scope",
        "finance.self_funded_roi_health_line",
        "finance.inversion_review_threshold",
        "finance.rebate_tier_alert_gap_ratio",
        "inventory.clearance_discount_assumptions",
    }
)

# 显式声明 strictest_threshold 参数的严格方向（"max"=下限型取更大更严；"min"=上限型取更小更严）
STRICT_THRESHOLD_DIRECTIONS: dict[str, str] = {
    "finance.self_funded_roi_health_line": "max",
    "finance.inversion_review_threshold": "min",
    "finance.rebate_tier_alert_gap_ratio": "min",
    "inventory.expiry_tier_rule": "max",
    "behavior_snack.stagnant_days": "min",
}

MAX_PARAMS_PER_BEHAVIOR_FAMILY = 5
ALLOWED_SANDBOX_ROLES: frozenset[str] = frozenset({"boss", "finance"})


def default_v2_spec_path(filename: str = "param_registry_v2.yaml") -> Path:
    """定位仓库内置 `configs_v2/specs/<filename>`（只读）。"""
    repo_root = Path(__file__).resolve().parents[3]
    return repo_root / "configs_v2" / "specs" / filename


@dataclass(frozen=True)
class ParamSpec:
    key: str
    activation_wave: str
    source_mode: str
    value_type: str
    writable_by: str
    merge_op: str
    safe_default: Any
    consumer: str
    behavior_family_slot: str | None = None
    value_range: tuple[float, float] | None = None
    strict_direction: str | None = None

    @property
    def behavior_family(self) -> str | None:
        if not self.behavior_family_slot:
            return None
        return self.behavior_family_slot.split(":", 1)[0].strip() or None


@dataclass(frozen=True)
class ParamRegistry:
    schema_version: str
    params: dict[str, ParamSpec]
    safety_floor_ids: tuple[str, ...]
    lint_rule_ids: tuple[str, ...]

    def get(self, key: str) -> ParamSpec | None:
        return self.params.get(key)

    def behavior_family_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for spec in self.params.values():
            fam = spec.behavior_family
            if fam:
                counts[fam] = counts.get(fam, 0) + 1
        return counts


def load_param_registry(path: Path | None = None) -> ParamRegistry:
    """加载并强校验 `param_registry_v2.yaml`（非法算子/层或缺失安全带立即失败）。"""
    spec_path = path or default_v2_spec_path("param_registry_v2.yaml")
    raw = yaml.safe_load(spec_path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict):
        raise ValueError(f"参数注册表格式非法: {spec_path}")

    raw_params = raw.get("parameters") or {}
    if not isinstance(raw_params, dict):
        raise ValueError("parameters 字段必须为映射")

    params: dict[str, ParamSpec] = {}
    for key, body in raw_params.items():
        if not isinstance(body, dict):
            raise ValueError(f"参数 {key!r} 定义非法")
        k = str(key)
        writable_by = str(body.get("writable_by") or "")
        merge_op = str(body.get("merge_op") or "")
        value_type = str(body.get("type") or "")
        if writable_by not in PRECEDENCE_LAYERS:
            raise ValueError(f"参数 {k!r} 声明了未知归口层 writable_by={writable_by!r}")
        if merge_op not in VALID_MERGE_OPS:
            raise ValueError(f"参数 {k!r} 声明了未知合并算子 merge_op={merge_op!r}")
        if not is_valid_value_type(value_type):
            raise ValueError(f"参数 {k!r} 声明了未知类型 type={value_type!r}")
        rng_raw = body.get("range")
        rng: tuple[float, float] | None = None
        if isinstance(rng_raw, list) and len(rng_raw) == 2:
            rng = (float(rng_raw[0]), float(rng_raw[1]))
        direction_raw = body.get("strict_direction") or STRICT_THRESHOLD_DIRECTIONS.get(k)
        direction = str(direction_raw) if direction_raw is not None else None
        if merge_op == "strictest_threshold" and direction not in ("min", "max"):
            raise ValueError(f"参数 {k!r} 使用 strictest_threshold 但缺少合法 strict_direction")
        params[k] = ParamSpec(
            key=k,
            activation_wave=str(body.get("activation_wave") or ""),
            source_mode=str(body.get("source_mode") or ""),
            value_type=str(body.get("type") or ""),
            writable_by=writable_by,
            merge_op=merge_op,
            safe_default=body.get("safe_default"),
            consumer=str(body.get("consumer") or ""),
            behavior_family_slot=(
                str(body["behavior_family_slot"])
                if body.get("behavior_family_slot") is not None
                else None
            ),
            value_range=rng,
            strict_direction=direction,
        )

    sf_raw = raw.get("safety_floor_invariants") or []
    sf_ids = tuple(str(item["id"]) for item in sf_raw if isinstance(item, dict) and "id" in item)
    if sf_ids and not set(SAFETY_FLOOR_IDS).issubset(set(sf_ids)):
        missing = sorted(set(SAFETY_FLOOR_IDS) - set(sf_ids))
        raise ValueError(f"参数注册表缺失不可降级资金安全带: {missing}")

    lint_raw = raw.get("config_lint_rules") or []
    lint_ids = tuple(
        str(item["id"]) for item in lint_raw if isinstance(item, dict) and "id" in item
    )

    return ParamRegistry(
        schema_version=str(raw.get("schema_version") or ""),
        params=params,
        safety_floor_ids=sf_ids or SAFETY_FLOOR_IDS,
        lint_rule_ids=lint_ids,
    )
