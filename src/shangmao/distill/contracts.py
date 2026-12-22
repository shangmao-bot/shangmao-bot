"""商圈洞察跨轨数据契约；非财务载荷在构造字典时物理剔除敏感字段。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from shangmao.auth.viewer import COST_VISIBLE_ROLES, contains_sensitive_keys

COST_TRUST_TIERS = ("book_verified", "book_only_rebate_caveat", "cost_unreliable_disabled")
QUADRANT_KINDS = (
    "star_pillar",
    "high_potential",
    "volume_traffic",
    "loss_isolated",
    "unverified_cost",
)
TRIAGE_KINDS = ("peer_gap", "true_churn", "muted_noise")
FEEDBACK_CODES = ("restock_now", "stock_plenty", "bought_elsewhere", "switched_sku", "skip_today")

_EXTRA_FINANCIAL_FIELDS = frozenset(
    {
        "net_profit_cents",
        "net_margin",
        "monthly_sales_amount_cents",
        "at_risk_amount_cents",
        "expected_amount_cents",
    }
)


def _is_financial_key(key: str) -> bool:
    probe = {key: None}
    return (
        key in _EXTRA_FINANCIAL_FIELDS
        or bool(contains_sensitive_keys(probe, "ops"))
        or bool(contains_sensitive_keys(probe, "sales"))
    )


def _json_value(value: Any, include_financial: bool) -> Any:
    if isinstance(value, dict):
        return {
            str(key): _json_value(item, include_financial)
            for key, item in value.items()
            if include_financial or not _is_financial_key(str(key))
        }
    if isinstance(value, (list, tuple)):
        return [_json_value(item, include_financial) for item in value]
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return value


def _dataclass_dict(instance: Any, include_financial: bool) -> dict[str, Any]:
    result = _json_value(asdict(instance), include_financial)
    if not include_financial:
        assert not contains_sensitive_keys(result, "ops")
        assert not contains_sensitive_keys(result, "sales")
    return dict(result)


class _Serializable:
    def to_dict(self, include_financial: bool = False) -> dict[str, Any]:
        return _dataclass_dict(self, include_financial)


@dataclass
class DistillHealthCheckItem(_Serializable):
    check_code: str
    status: str
    title: str
    detail: str
    metrics: dict[str, Any] = field(default_factory=dict)


@dataclass
class DistillHealthGateResult(_Serializable):
    tenant_id: str
    period_start: date
    period_end: date
    cost_trust_tier: str
    attribution_granularity: str
    checks: list[DistillHealthCheckItem] = field(default_factory=list)
    overall_status: str = "pass"


@dataclass
class ProductQuadrantPoint(_Serializable):
    product_id: int
    sku: str
    product_name: str
    quadrant: str
    area_key: str = ""
    peer_group_key: str = ""
    peer_coverage: float = 0.0
    repurchase_activity: float = 0.0
    monthly_sales_qty: float = 0.0
    monthly_sales_amount_cents: int | None = None
    gross_profit_cents: int | None = None
    gross_margin: float | None = None
    recommendation_locked: bool = False
    latest_doc_no: str | None = None


@dataclass
class StoreTriageRow(_Serializable):
    customer_id: int
    store_name: str
    triage_kind: str
    area_key: str = ""
    days_since_order: int = 0
    median_interval_days: int = 0
    grace_days: int = 0
    noise_reason_label: str | None = None
    overdue_blocked: bool = False
    at_risk_amount_cents: int | None = None
    latest_doc_no: str | None = None


@dataclass
class VisitCardItem(_Serializable):
    customer_id: int
    store_name: str
    card_kind: str
    action_code: str
    basis_text: str
    opening_pitch: str
    product_id: int | None = None
    product_name: str | None = None
    recommended_qty: float | None = None
    feedback_options: tuple[str, ...] = FEEDBACK_CODES
    implicit_verified_28d: bool = False
    anti_gaming_downgraded: bool = False
    expires_at: datetime | None = None


@dataclass
class RepAntiGamingSummary(_Serializable):
    rep_user_id: str
    business_date: date
    total_feedback_count: int = 0
    muted_feedback_count: int = 0
    muted_feedback_ratio: float = 0.0
    contradicted_stock_plenty_count: int = 0
    anti_gaming_downgraded: bool = False
    manual_weight: float = 1.0
    verification_mode: str = "manual_plus_erp"
    other_product_clue_count: int = 0
    unknown_pack_count: int = 0
    unscoped_stock_plenty_count: int = 0


__all__ = [
    "COST_TRUST_TIERS",
    "COST_VISIBLE_ROLES",
    "FEEDBACK_CODES",
    "QUADRANT_KINDS",
    "TRIAGE_KINDS",
    "DistillHealthCheckItem",
    "DistillHealthGateResult",
    "ProductQuadrantPoint",
    "RepAntiGamingSummary",
    "StoreTriageRow",
    "VisitCardItem",
]
