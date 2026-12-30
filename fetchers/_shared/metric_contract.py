"""技能指标关键事实契约与 fail-closed MetricGate。"""

from __future__ import annotations

import math
from collections.abc import Callable
from copy import deepcopy
from datetime import date, datetime, timezone
from typing import Any

SUPPORTED = "supported"
WARNING = "warning"
BLOCKED = "blocked"
UNSUPPORTED = "unsupported"
SUPPORT_STATUSES = (SUPPORTED, WARNING, BLOCKED, UNSUPPORTED)
STATUS_PRIORITY = {SUPPORTED: 0, WARNING: 1, UNSUPPORTED: 2, BLOCKED: 3}
METRIC_GATE_VERSION = "1.1"
KNOWN_METRICS = (
    "sales_amount",
    "net_sales",
    "gross_profit",
    "net_profit",
    "inventory_turnover",
    "gmroi",
    "receivable_alert",
    "collection_rate",
    "cash_conversion_cycle",
    "morning_brief",
    "sign_diff_amount",
    "sign_diff_rate",
    "big_ledger_result",
    "manufacturer_fee_alert",
)
METRIC_MISSING_POLICIES = {
    "sales_amount": "blocked",
    "net_sales": "warning",
    "gross_profit": "unsupported",
    "net_profit": "unsupported",
    "inventory_turnover": "warning",
    "gmroi": "warning",
    "receivable_alert": "unsupported",
    "collection_rate": "unsupported",
    "cash_conversion_cycle": "unsupported",
    "morning_brief": "blocked",
    "sign_diff_amount": "unsupported",
    "sign_diff_rate": "unsupported",
    "big_ledger_result": "blocked",
    "manufacturer_fee_alert": "blocked",
}

# 这两个指标的真相来源是客户本地手工台账，不是 ERP 三表或 ERP
# contract。ERP 契约异常仍会阻断其他经营指标，但不得将已通过本地字段与
# 可用行校验的手工台账降级。
ERP_CONTRACT_INDEPENDENT_METRICS = frozenset({
    "big_ledger_result",
    "manufacturer_fee_alert",
})
MISSING_VALUE_TOKENS = {
    "",
    "unknown",
    "unavailable",
    "null",
    "none",
    "n/a",
    "na",
    "-",
    "--",
}

_STATUS_ALIASES = {
    "pass": SUPPORTED,
    "ok": SUPPORTED,
    "verified": SUPPORTED,
    "supported_with_warning": WARNING,
    "warn": WARNING,
    "warn_limited": WARNING,
    "limited": WARNING,
    "missing": BLOCKED,
}


def normalize_support_status(status: object) -> str:
    value = str(status or "").strip().lower()
    if not value:
        return UNSUPPORTED
    return _STATUS_ALIASES.get(value, value if value in SUPPORT_STATUSES else UNSUPPORTED)


def contract_gate_status(
    contract_status: object = "pass",
    *,
    blocking_errors: object = None,
    llm_allowed_scopes: object = None,
) -> str:
    """Translate the existing ERP contract schema into a restrictive four-state gate."""
    if isinstance(blocking_errors, (list, tuple, set, frozenset)):
        has_blocking_errors = any(str(item).strip() for item in blocking_errors)
    else:
        has_blocking_errors = bool(str(blocking_errors or "").strip())
    if isinstance(llm_allowed_scopes, (list, tuple, set, frozenset)):
        scopes = {str(item).strip() for item in llm_allowed_scopes if str(item).strip()}
    elif str(llm_allowed_scopes or "").strip():
        scopes = {str(llm_allowed_scopes).strip()}
    else:
        scopes = set()
    if has_blocking_errors or scopes == {"data_governance_only"}:
        return BLOCKED
    return normalize_support_status(contract_status)


def value_is_available(value: object) -> bool:
    if value is None:
        return False
    if isinstance(value, (bool, dict, list, tuple, set, frozenset, bytes, bytearray)):
        return False
    if isinstance(value, str):
        return value.strip().lower() not in MISSING_VALUE_TOKENS
    if isinstance(value, float):
        return math.isfinite(value)
    return isinstance(value, int)


def parse_date_value(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time())
    if isinstance(value, (bool, dict, list, tuple, set, frozenset, bytes, bytearray)):
        return None
    if isinstance(value, (int, float)):
        if not math.isfinite(float(value)):
            return None
        timestamp = float(value)
        if timestamp > 10_000_000_000:
            timestamp /= 1000
        try:
            parsed = datetime.fromtimestamp(timestamp, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
        return parsed if 2000 <= parsed.year <= 2100 else None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text.lower() in MISSING_VALUE_TOKENS:
        return None
    if text.isdigit() and len(text) in {10, 13}:
        return parse_date_value(int(text))
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        pass
    for fmt in (
        "%Y/%m/%d",
        "%Y.%m.%d",
        "%Y/%m/%d %H:%M:%S",
        "%Y.%m.%d %H:%M:%S",
        "%Y/%m/%d %H:%M",
        "%Y.%m.%d %H:%M",
    ):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def date_value_is_available(value: object) -> bool:
    return parse_date_value(value) is not None


def finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not value_is_available(value):
        return None
    try:
        if isinstance(value, str):
            parsed = float(value.replace(",", "").replace("¥", "").replace("￥", "").strip())
        elif isinstance(value, (int, float)):
            parsed = float(value)
        else:
            return None
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def numeric_value_is_available(value: object) -> bool:
    return finite_number(value) is not None


class MetricGate:
    """指标输出权限与证据边界；权限始终由四态推导。"""

    def __init__(
        self,
        status: object = UNSUPPORTED,
        *,
        reason_codes: list[str] | None = None,
        boundary: str = "",
        missing_facts: list[str] | None = None,
        missing_fields: list[str] | None = None,
        evidence: dict[str, Any] | None = None,
    ) -> None:
        self.status = normalize_support_status(status)
        self.numeric_allowed = self.status in {SUPPORTED, WARNING}
        self.definitive_allowed = self.status == SUPPORTED
        self.reason_codes = list(reason_codes or [])
        self.boundary = str(boundary or "")
        self.missing_facts = list(missing_facts or [])
        self.missing_fields = list(missing_fields or [])
        self.evidence = deepcopy(evidence) if isinstance(evidence, dict) else {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "numeric_allowed": self.numeric_allowed,
            "definitive_allowed": self.definitive_allowed,
            "reason_codes": list(self.reason_codes),
            "boundary": self.boundary,
            "missing_facts": list(self.missing_facts),
            "missing_fields": list(self.missing_fields),
            "evidence": deepcopy(self.evidence),
        }

    @classmethod
    def from_item(cls, item: object) -> "MetricGate":
        if isinstance(item, MetricGate):
            return cls(
                item.status,
                reason_codes=item.reason_codes,
                boundary=item.boundary,
                missing_facts=item.missing_facts,
                missing_fields=item.missing_fields,
                evidence=item.evidence,
            )
        if not isinstance(item, dict):
            return cls(UNSUPPORTED, reason_codes=["missing_metric_support"])
        return cls(
            item.get("status"),
            reason_codes=_list_or_empty(item.get("reason_codes")),
            boundary=str(item.get("boundary") or ""),
            missing_facts=_list_or_empty(item.get("missing_facts")),
            missing_fields=_list_or_empty(item.get("missing_fields")),
            evidence=item.get("evidence") if isinstance(item.get("evidence"), dict) else {},
        )


def _list_or_empty(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def support_item(
    status: object,
    reason: str,
    *,
    required_facts: list[str] | None = None,
    required_fields: list[str] | None = None,
    source_tables: list[str] | None = None,
    missing_policy: str = "",
    boundary: str = "",
    evidence: dict[str, Any] | None = None,
    reason_codes: list[str] | None = None,
    missing_facts: list[str] | None = None,
    missing_fields: list[str] | None = None,
) -> dict[str, Any]:
    normalized_status = normalize_support_status(status)
    required_fact_list = list(required_facts or [])
    required_field_list = list(required_fields or [])
    effective_missing_facts = (
        list(missing_facts)
        if missing_facts is not None
        else (required_fact_list if normalized_status in {BLOCKED, UNSUPPORTED} else [])
    )
    effective_missing_fields = (
        list(missing_fields)
        if missing_fields is not None
        else (required_field_list if normalized_status in {BLOCKED, UNSUPPORTED} else [])
    )
    gate = MetricGate(
        normalized_status,
        reason_codes=reason_codes,
        boundary=boundary,
        missing_facts=effective_missing_facts,
        missing_fields=effective_missing_fields,
        evidence=evidence,
    )
    item = {
        "status": gate.status,
        "reason": reason,
        "required_facts": required_fact_list,
        "required_fields": required_field_list,
        "source_tables": list(source_tables or []),
        "missing_policy": missing_policy,
        **gate.to_dict(),
    }
    return item


def normalize_fact_support(fact_support: dict[str, Any] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name, item in (fact_support or {}).items():
        if not isinstance(item, dict):
            continue
        cloned = deepcopy(item)
        cloned["status"] = normalize_support_status(cloned.get("status"))
        out[name] = cloned
    return out


def restrictive_status(*statuses: object) -> str:
    if len(statuses) == 1 and isinstance(statuses[0], (list, tuple, set)):
        statuses = tuple(statuses[0])
    normalized = [normalize_support_status(status) for status in statuses]
    if not normalized:
        return UNSUPPORTED
    return max(normalized, key=lambda status: STATUS_PRIORITY[status])


def restrictive_merge_support(
    local_support: dict[str, Any] | None, upstream_support: dict[str, Any] | None
) -> dict[str, Any]:
    """以本地契约元数据为权威，上游状态只能保持或收紧。"""
    local = normalize_fact_support(local_support)
    upstream = normalize_fact_support(upstream_support)
    merged = deepcopy(local)
    for name, upstream_item in upstream.items():
        if name not in local:
            upstream_status = normalize_support_status(upstream_item.get("status"))
            status = restrictive_status(UNSUPPORTED, upstream_status)
            merged[name] = support_item(
                status,
                "上游指标无本地契约，不得直接解锁",
                missing_policy="unsupported",
                reason_codes=["missing_local_contract"],
                evidence={"upstream": deepcopy(upstream_item)},
            )
            continue
        item = deepcopy(local[name])
        local_status = normalize_support_status(item.get("status"))
        upstream_status = normalize_support_status(upstream_item.get("status"))
        item["status"] = restrictive_status(local_status, upstream_status)
        reason_codes = list(item.get("reason_codes") or [])
        if STATUS_PRIORITY[upstream_status] > STATUS_PRIORITY[local_status]:
            reason_codes.extend(["upstream_restriction", f"upstream_{upstream_status}"])
            reason_codes.extend(
                str(code)
                for code in (upstream_item.get("reason_codes") or [])
                if str(code).strip()
            )
            upstream_raw_boundary = upstream_item.get("boundary") or upstream_item.get("reason")
            upstream_boundary = str(upstream_raw_boundary or "").strip()
            if upstream_boundary:
                boundaries = [str(item.get("boundary") or "").strip(), upstream_boundary]
                item["boundary"] = "；".join(dict.fromkeys(value for value in boundaries if value))
        item["reason_codes"] = sorted(set(reason_codes))
        if item["status"] in {BLOCKED, UNSUPPORTED}:
            item["missing_facts"] = _list_or_empty(
                item.get("missing_facts") or item.get("required_facts")
            )
            item["missing_fields"] = _list_or_empty(
                item.get("missing_fields") or item.get("required_fields")
            )
        gate = MetricGate.from_item(item)
        item.update(gate.to_dict())
        evidence = deepcopy(item.get("evidence")) if isinstance(item.get("evidence"), dict) else {}
        evidence["upstream"] = deepcopy(upstream_item)
        item["evidence"] = evidence
        merged[name] = item
    return merged


def restrict_support_by_contract(
    support: dict[str, Any] | None,
    *,
    contract_status: object = "pass",
    blocking_errors: object = None,
    llm_allowed_scopes: object = None,
) -> dict[str, Any]:
    gate_status = contract_gate_status(
        contract_status,
        blocking_errors=blocking_errors,
        llm_allowed_scopes=llm_allowed_scopes,
    )
    current = deepcopy(support or {})
    if gate_status == SUPPORTED or not current:
        return current
    if gate_status == WARNING:
        reason = "ERP 数据契约为 warn_limited，所有经营事实只能带边界使用。"
    elif gate_status == BLOCKED:
        reason = "ERP 数据契约存在阻断错误或仅允许数据治理，不得输出经营结论。"
    else:
        reason = "ERP 数据契约状态异常或不受支持，不得视为已验证。"
    restriction = {
        name: support_item(
            gate_status,
            reason,
            boundary=reason,
            reason_codes=[f"contract_{gate_status}"],
            evidence={
                "contract_status": str(contract_status or ""),
                "blocking_error_count": len(blocking_errors)
                if isinstance(blocking_errors, (list, tuple, set, frozenset))
                else int(bool(blocking_errors)),
            },
        )
        for name in current
    }
    return restrictive_merge_support(current, restriction)


def _as_int(value: object) -> int:
    try:
        if isinstance(value, (int, float)):
            return int(value or 0)
        if isinstance(value, str):
            return int(value or 0)
    except (TypeError, ValueError):
        pass
    return 0


def _table_rows(row_counts: dict[str, Any] | None, table: str) -> int:
    return _as_int((row_counts or {}).get(table))


def _filled(field_coverage: dict[str, Any], table: str, field: str) -> int:
    return _as_int(((field_coverage or {}).get(table) or {}).get(field))


def _has_any(field_coverage: dict[str, Any], table: str, fields: list[str]) -> bool:
    return any(_filled(field_coverage, table, field) > 0 for field in fields)


def _has_required_groups(
    field_coverage: dict[str, Any], table: str, groups: list[list[str]]
) -> bool:
    return all(_has_any(field_coverage, table, group) for group in groups)


def _row_has_group(
    row: dict[str, Any],
    fields: list[str],
    numeric_fields: set[str],
    date_fields: set[str] | None = None,
) -> bool:
    date_fields = date_fields or set()
    for field in fields:
        value = row.get(field)
        if field in date_fields and date_value_is_available(value):
            return True
        if field in numeric_fields and numeric_value_is_available(value):
            return True
        if field not in numeric_fields and field not in date_fields and value_is_available(value):
            return True
    return False


def _rows_have_groups(
    rows: list[dict[str, Any]],
    groups: list[list[str]],
    *,
    numeric_fields: set[str] | None = None,
    date_fields: set[str] | None = None,
) -> bool:
    numeric_fields = numeric_fields or set()
    date_fields = date_fields or set()
    return any(
        all(_row_has_group(row, group, numeric_fields, date_fields) for group in groups)
        for row in rows
    )


def _coverage_evidence(total_rows: int, valid_rows: int, **extra: object) -> dict[str, Any]:
    total = max(int(total_rows), 0)
    valid = min(max(int(valid_rows), 0), total)
    evidence: dict[str, Any] = {
        "total_rows": total,
        "valid_rows": valid,
        "coverage": round(valid / total, 6) if total else 0.0,
    }
    evidence.update(extra)
    return evidence


def _coverage_status(
    total_rows: int,
    valid_rows: int,
    *,
    blocked: bool,
    missing_status: str,
) -> str:
    if blocked:
        return BLOCKED
    if total_rows <= 0 or valid_rows <= 0:
        return normalize_support_status(missing_status)
    if valid_rows >= total_rows:
        return SUPPORTED
    return WARNING


def _partial_coverage_boundary(evidence: dict[str, Any], label: str) -> str:
    if evidence.get("total_rows", 0) > evidence.get("valid_rows", 0) > 0:
        return (
            f"{label}仅 {evidence['valid_rows']}/{evidence['total_rows']} "
            "行通过字段、类型和口径校验；只能输出受限结果，不得作完整确定性结论。"
        )
    return ""


def _group_coverage(
    field_coverage: dict[str, Any],
    row_counts: dict[str, Any] | None,
    table: str,
    groups: list[list[str]],
    *,
    rows_by_table: dict[str, list[dict[str, Any]]] | None,
    numeric_fields: set[str] | None = None,
    date_fields: set[str] | None = None,
) -> tuple[int, int]:
    numeric_fields = numeric_fields or set()
    date_fields = date_fields or set()
    rows = (rows_by_table or {}).get(table)
    if rows is not None:
        return len(rows), sum(
            1
            for row in rows
            if all(_row_has_group(row, group, numeric_fields, date_fields) for group in groups)
        )
    total = _table_rows(row_counts, table)
    if total <= 0:
        return total, 0
    group_counts = [
        max((_filled(field_coverage, table, field) for field in group), default=0)
        for group in groups
    ]
    return total, min(group_counts, default=0)


def _predicate_coverage(
    rows: list[dict[str, Any]] | None,
    total_rows: int,
    predicate: Callable[[dict[str, Any]], bool],
    fallback_valid_rows: int,
) -> tuple[int, int]:
    if rows is not None:
        return len(rows), sum(1 for row in rows if predicate(row))
    return total_rows, min(max(int(fallback_valid_rows), 0), max(total_rows, 0))


def _fact_status(
    field_coverage: dict[str, Any],
    row_counts: dict[str, Any] | None,
    table: str,
    groups: list[list[str]],
    *,
    blocked: bool,
    missing_status: str,
    rows_by_table: dict[str, list[dict[str, Any]]] | None,
    numeric_fields: set[str] | None = None,
) -> str:
    if blocked:
        return BLOCKED
    if _table_rows(row_counts, table) <= 0:
        return missing_status
    rows = (rows_by_table or {}).get(table)
    if rows is not None:
        has_groups = _rows_have_groups(rows, groups, numeric_fields=numeric_fields)
    else:
        has_groups = _has_required_groups(field_coverage, table, groups)
    return SUPPORTED if has_groups else missing_status


def _existing_status(facts: dict[str, Any], fact: str) -> str:
    item = facts.get(fact)
    return normalize_support_status(item.get("status") if isinstance(item, dict) else None)


def _first_existing_boundary(facts: dict[str, Any], *names: str) -> str:
    for name in names:
        item = facts.get(name)
        if isinstance(item, dict) and item.get("boundary"):
            return str(item["boundary"])
    return ""


def _merge_local_facts(local: dict[str, Any], upstream: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {
        name: deepcopy(item) for name, item in upstream.items() if name not in local
    }
    same_name_upstream = {name: item for name, item in upstream.items() if name in local}
    result.update(restrictive_merge_support(local, same_name_upstream))
    return result


def build_core_fact_support(
    field_coverage: dict[str, Any],
    row_counts: dict[str, Any] | None = None,
    *,
    contract_status: str = "pass",
    existing_fact_support: dict[str, Any] | None = None,
    source_system: str = "",
    rows_by_table: dict[str, list[dict[str, Any]]] | None = None,
    return_policy_confirmed: bool = False,
    blocking_errors: object = None,
    llm_allowed_scopes: object = None,
) -> dict[str, Any]:
    upstream = normalize_fact_support(existing_fact_support)
    global_contract_status = contract_gate_status(
        contract_status,
        blocking_errors=blocking_errors,
        llm_allowed_scopes=llm_allowed_scopes,
    )
    contract_blocked = global_contract_status == BLOCKED
    sales_rows = (rows_by_table or {}).get("sales")
    inventory_rows = (rows_by_table or {}).get("inventory")

    sales_detail_total, sales_detail_valid = _group_coverage(
        field_coverage,
        row_counts,
        "sales",
        [["order_date"], ["sku_id", "sku_name"], ["quantity"]],
        rows_by_table=rows_by_table,
        numeric_fields={"quantity"},
        date_fields={"order_date"},
    )
    sales_amount_total, sales_amount_valid = _group_coverage(
        field_coverage,
        row_counts,
        "sales",
        [["amount"]],
        rows_by_table=rows_by_table,
        numeric_fields={"amount"},
    )
    inventory_total, inventory_valid = _group_coverage(
        field_coverage,
        row_counts,
        "inventory",
        [["sku_id", "sku_name"], ["quantity", "total_value"]],
        rows_by_table=rows_by_table,
        numeric_fields={"quantity", "total_value"},
    )
    stores_total, stores_valid = _group_coverage(
        field_coverage,
        row_counts,
        "stores",
        [["store_id"], ["store_name"]],
        rows_by_table=rows_by_table,
    )

    sales_total = _table_rows(row_counts, "sales")
    inventory_row_total = _table_rows(row_counts, "inventory")
    sales_cost_total, sales_cost_valid = _predicate_coverage(
        sales_rows,
        sales_total,
        lambda row: numeric_value_is_available(row.get("cost_amount"))
        or (
            numeric_value_is_available(row.get("amount"))
            and numeric_value_is_available(row.get("gross_profit"))
        ),
        max(
            _filled(field_coverage, "sales", "cost_amount"),
            min(
                _filled(field_coverage, "sales", "amount"),
                _filled(field_coverage, "sales", "gross_profit"),
            ),
        ),
    )
    time_total, time_valid = _predicate_coverage(
        sales_rows,
        sales_total,
        lambda row: date_value_is_available(row.get("order_date")),
        _filled(field_coverage, "sales", "order_date"),
    )
    gross_total, gross_valid = _predicate_coverage(
        sales_rows,
        sales_total,
        lambda row: numeric_value_is_available(row.get("gross_profit"))
        or (
            numeric_value_is_available(row.get("amount"))
            and numeric_value_is_available(row.get("cost_amount"))
        ),
        max(
            _filled(field_coverage, "sales", "gross_profit"),
            min(
                _filled(field_coverage, "sales", "amount"),
                _filled(field_coverage, "sales", "cost_amount"),
            ),
        ),
    )
    return_source_confirmed = any(
        value_is_available(row.get("return_source")) for row in (sales_rows or [])
    )
    return_nonzero_confirmed = any(
        (value := finite_number(row.get(field))) is not None
        and not math.isclose(value, 0.0, abs_tol=1e-12)
        for row in (sales_rows or [])
        for field in ("return_amount", "return_quantity")
    )
    returns_confirmed = bool(
        return_policy_confirmed or return_source_confirmed or return_nonzero_confirmed
    )

    def return_row_valid(row: dict[str, Any]) -> bool:
        if value_is_available(row.get("return_source")):
            return True
        values = [finite_number(row.get(field)) for field in ("return_amount", "return_quantity")]
        numeric_values = [value for value in values if value is not None]
        if any(not math.isclose(value, 0.0, abs_tol=1e-12) for value in numeric_values):
            return True
        return returns_confirmed and bool(numeric_values)

    return_total, return_valid = _predicate_coverage(
        sales_rows,
        sales_total,
        return_row_valid,
        max(
            _filled(field_coverage, "sales", "return_source"),
            max(
                _filled(field_coverage, "sales", "return_amount"),
                _filled(field_coverage, "sales", "return_quantity"),
            )
            if return_policy_confirmed
            else 0,
        ),
    )
    sign_total, sign_valid = _predicate_coverage(
        sales_rows,
        sales_total,
        lambda row: numeric_value_is_available(row.get("sign_diff_amount")),
        _filled(field_coverage, "sales", "sign_diff_amount"),
    )
    stocktake_total, stocktake_valid = _predicate_coverage(
        inventory_rows,
        inventory_row_total,
        lambda row: value_is_available(row.get("stock_basis"))
        or date_value_is_available(row.get("stocktake_at")),
        max(
            _filled(field_coverage, "inventory", "stock_basis"),
            _filled(field_coverage, "inventory", "stocktake_at"),
        ),
    )
    inventory_value_total, inventory_value_valid = _predicate_coverage(
        inventory_rows,
        inventory_row_total,
        lambda row: numeric_value_is_available(row.get("total_value"))
        or (
            numeric_value_is_available(row.get("quantity"))
            and numeric_value_is_available(row.get("unit_cost"))
        ),
        max(
            _filled(field_coverage, "inventory", "total_value"),
            min(
                _filled(field_coverage, "inventory", "quantity"),
                _filled(field_coverage, "inventory", "unit_cost"),
            ),
        ),
    )

    sales_detail_status = _coverage_status(
        sales_detail_total, sales_detail_valid, blocked=contract_blocked, missing_status=BLOCKED
    )
    sales_amount_status = _coverage_status(
        sales_amount_total, sales_amount_valid, blocked=contract_blocked, missing_status=UNSUPPORTED
    )
    sales_cost_status = _coverage_status(
        sales_cost_total, sales_cost_valid, blocked=contract_blocked, missing_status=UNSUPPORTED
    )
    time_status = _coverage_status(
        time_total, time_valid, blocked=contract_blocked, missing_status=BLOCKED
    )
    inventory_status = _coverage_status(
        inventory_total, inventory_valid, blocked=contract_blocked, missing_status=BLOCKED
    )
    inventory_value_status = _coverage_status(
        inventory_value_total,
        inventory_value_valid,
        blocked=contract_blocked,
        missing_status=UNSUPPORTED,
    )
    stores_status = _coverage_status(
        stores_total, stores_valid, blocked=contract_blocked, missing_status=BLOCKED
    )
    return_status = _coverage_status(
        return_total, return_valid, blocked=contract_blocked, missing_status=WARNING
    )
    gross_status = _coverage_status(
        gross_total, gross_valid, blocked=contract_blocked, missing_status=UNSUPPORTED
    )
    stocktake_status = _coverage_status(
        stocktake_total, stocktake_valid, blocked=contract_blocked, missing_status=WARNING
    )
    sign_status = _coverage_status(
        sign_total, sign_valid, blocked=contract_blocked, missing_status=UNSUPPORTED
    )

    coverage = {
        name: _coverage_evidence(total, valid, source_system=source_system)
        for name, (total, valid) in (
            ("sales_detail", (sales_detail_total, sales_detail_valid)),
            ("sales_amount_basis", (sales_amount_total, sales_amount_valid)),
            ("sales_cost_basis", (sales_cost_total, sales_cost_valid)),
            ("time_grain_basis", (time_total, time_valid)),
            ("inventory_snapshot", (inventory_total, inventory_valid)),
            ("inventory_value_basis", (inventory_value_total, inventory_value_valid)),
            ("stores_master", (stores_total, stores_valid)),
            ("returns", (return_total, return_valid)),
            ("gross_profit_basis", (gross_total, gross_valid)),
            ("stocktake", (stocktake_total, stocktake_valid)),
            ("sign_diff_basis", (sign_total, sign_valid)),
        )
    }

    def aggregate_nonzero(
        rows: list[dict[str, Any]] | None, value_getter: Callable[[dict[str, Any]], float | None]
    ) -> bool | None:
        if rows is None:
            return None
        values = [value for row in rows if (value := value_getter(row)) is not None]
        if not values:
            return None
        return not math.isclose(sum(values), 0.0, abs_tol=1e-12)

    def _sales_cost_basis_val(row: dict[str, object]) -> float | None:
        direct = finite_number(row.get("cost_amount"))
        if direct is not None:
            return direct
        amt = finite_number(row.get("amount"))
        gp = finite_number(row.get("gross_profit"))
        if amt is not None and gp is not None:
            return amt - gp
        return None

    def _inventory_value_basis_val(row: dict[str, object]) -> float | None:
        direct = finite_number(row.get("total_value"))
        if direct is not None:
            return direct
        qty = finite_number(row.get("quantity"))
        unit_cost = finite_number(row.get("unit_cost"))
        if qty is not None and unit_cost is not None:
            return qty * unit_cost
        return None

    coverage["sales_amount_basis"]["denominator_nonzero"] = aggregate_nonzero(
        sales_rows, lambda row: finite_number(row.get("amount"))
    )
    coverage["sales_cost_basis"]["denominator_nonzero"] = aggregate_nonzero(
        sales_rows,
        _sales_cost_basis_val,
    )
    coverage["inventory_value_basis"]["denominator_nonzero"] = aggregate_nonzero(
        inventory_rows,
        _inventory_value_basis_val,
    )
    coverage["returns"]["confirmation"] = {
        "explicit_config": bool(return_policy_confirmed),
        "source_present": return_source_confirmed,
        "nonzero_fact_present": return_nonzero_confirmed,
    }
    valid_dates = [
        parsed.date().isoformat()
        for row in (sales_rows or [])
        if (parsed := parse_date_value(row.get("order_date"))) is not None
    ]
    if valid_dates:
        coverage["time_grain_basis"]["analysis_window"] = {
            "start": min(valid_dates),
            "end": max(valid_dates),
        }
    stocktake_dates = [
        parsed.date().isoformat()
        for row in (inventory_rows or [])
        if (parsed := parse_date_value(row.get("stocktake_at"))) is not None
    ]
    stocktake_as_of_valid = bool(stocktake_total > 0 and len(stocktake_dates) == stocktake_total)
    coverage["stocktake"]["as_of_date_valid"] = stocktake_as_of_valid
    if stocktake_dates:
        coverage["stocktake"]["as_of_window"] = {
            "start": min(stocktake_dates),
            "end": max(stocktake_dates),
        }
    if stocktake_status == SUPPORTED and not stocktake_as_of_valid:
        stocktake_status = WARNING
    if (
        _existing_status(upstream, "estimated_margin_current_cost") == WARNING
        and gross_status == SUPPORTED
    ):
        gross_status = WARNING

    def boundary_for(fact: str, label: str, *defaults: str) -> str:
        values = [str(value).strip() for value in defaults if str(value).strip()]
        partial = _partial_coverage_boundary(coverage[fact], label)
        if partial:
            values.append(partial)
        return "；".join(dict.fromkeys(values))

    local: dict[str, Any] = {
        "sales_detail": support_item(
            sales_detail_status,
            "销售明细结构全部可用"
            if sales_detail_status == SUPPORTED
            else "销售日期、SKU 或数量结构不完整",
            required_fields=["sales.order_date", "sales.sku_id|sku_name", "sales.quantity"],
            source_tables=["sales.csv"],
            missing_policy="blocked",
            boundary=boundary_for("sales_detail", "销售明细"),
            evidence=coverage["sales_detail"],
        ),
        "sales_amount_basis": support_item(
            sales_amount_status,
            "销售金额全部有可用数值"
            if sales_amount_status == SUPPORTED
            else "销售金额存在缺失或不可用行",
            required_fields=["sales.amount"],
            source_tables=["sales.csv"],
            missing_policy="blocked",
            boundary=boundary_for("sales_amount_basis", "销售金额"),
            evidence=coverage["sales_amount_basis"],
        ),
        "sales_cost_basis": support_item(
            sales_cost_status,
            "销售成本额可直接使用或可由同行销售额与毛利推导"
            if sales_cost_status in {SUPPORTED, WARNING}
            else "缺少销售成本额，且无法由同行销售额与毛利推导",
            required_fields=["sales.cost_amount|sales.amount+sales.gross_profit"],
            source_tables=["sales.csv"],
            missing_policy="unsupported",
            boundary=boundary_for("sales_cost_basis", "销售成本"),
            evidence=coverage["sales_cost_basis"],
        ),
        "time_grain_basis": support_item(
            time_status,
            "订单日期可形成分析时间窗口"
            if time_status in {SUPPORTED, WARNING}
            else "订单日期无法形成可验证分析窗口",
            required_fields=["sales.order_date"],
            source_tables=["sales.csv"],
            missing_policy="blocked",
            boundary=boundary_for("time_grain_basis", "分析时间粒度"),
            evidence=coverage["time_grain_basis"],
        ),
        "inventory_snapshot": support_item(
            inventory_status,
            "库存快照结构全部可用"
            if inventory_status == SUPPORTED
            else "库存 SKU、数量或金额结构不完整",
            required_fields=["inventory.sku_id|sku_name", "inventory.quantity|total_value"],
            source_tables=["inventory.csv"],
            missing_policy="blocked",
            boundary=boundary_for("inventory_snapshot", "库存快照"),
            evidence=coverage["inventory_snapshot"],
        ),
        "inventory_value_basis": support_item(
            inventory_value_status,
            "库存金额可直接使用或可由同行数量与单位成本推导"
            if inventory_value_status in {SUPPORTED, WARNING}
            else "缺少库存总金额，且无法由同行数量与单位成本推导",
            required_fields=["inventory.total_value|inventory.quantity+inventory.unit_cost"],
            source_tables=["inventory.csv"],
            missing_policy="unsupported",
            boundary=boundary_for("inventory_value_basis", "库存金额"),
            evidence=coverage["inventory_value_basis"],
        ),
        "stores_master": support_item(
            stores_status,
            "门店主数据全部可用" if stores_status == SUPPORTED else "门店编码或名称不完整",
            required_fields=["stores.store_id", "stores.store_name"],
            source_tables=["stores.csv"],
            missing_policy="warning",
            boundary=boundary_for("stores_master", "门店主数据"),
            evidence=coverage["stores_master"],
        ),
        "returns": support_item(
            return_status,
            "退货/红冲事实全部可识别" if return_status == SUPPORTED else "退货/红冲口径未完整确认",
            required_fields=["sales.return_amount|return_quantity|return_source"],
            source_tables=["sales.csv"],
            missing_policy="warning",
            boundary=boundary_for(
                "returns",
                "退货/红冲事实",
                "退货字段缺失时只能展示销售额，不能断言净销。",
            ),
            evidence=coverage["returns"],
        ),
        "gross_profit_basis": support_item(
            gross_status,
            "显式毛利可用，或同行销售额与成本均可用"
            if gross_status in {SUPPORTED, WARNING}
            else "毛利字段缺失，且无同行金额与成本",
            required_fields=["sales.gross_profit|sales.amount+sales.cost_amount"],
            source_tables=["sales.csv"],
            missing_policy="unsupported",
            boundary=boundary_for(
                "gross_profit_basis",
                "毛利事实",
                _first_existing_boundary(upstream, "estimated_margin_current_cost"),
            ),
            evidence=coverage["gross_profit_basis"],
        ),
        "stocktake": support_item(
            stocktake_status,
            "库存盘点口径全部已识别" if stocktake_status == SUPPORTED else "库存盘点口径未全部确认",
            required_fields=["inventory.stock_basis|stocktake_at"],
            source_tables=["inventory.csv"],
            missing_policy="warning",
            boundary=boundary_for(
                "stocktake",
                "库存盘点",
                "" if stocktake_status == SUPPORTED else "未确认有效盘点日期的库存数值只能作参考。",
            ),
            evidence=coverage["stocktake"],
        ),
        "sign_diff_basis": support_item(
            sign_status,
            "签收差异绝对金额全部可用"
            if sign_status == SUPPORTED
            else "签收差异金额存在缺失或不可用行",
            required_fields=["sales.sign_diff_amount"],
            source_tables=["sales.csv"],
            missing_policy="unsupported",
            boundary=boundary_for("sign_diff_basis", "签收差异"),
            evidence=coverage["sign_diff_basis"],
        ),
    }

    debt_status = _existing_status(upstream, "b2b_debt_orders")
    local["receivables_ledger"] = support_item(
        WARNING
        if debt_status == WARNING and not contract_blocked
        else (BLOCKED if contract_blocked else UNSUPPORTED),
        "B2B 欠款只能做有限应收线索" if debt_status == WARNING else "未接入可验证的应收台账",
        required_facts=["receivables"],
        source_tables=["receivables.csv", "receivables.json", "debt_details.csv"],
        missing_policy="unsupported",
        boundary=_first_existing_boundary(upstream, "b2b_debt_orders"),
    )
    local["collection_facts"] = support_item(
        BLOCKED if contract_blocked else UNSUPPORTED,
        "未接入真实回款、核销或到账事实",
        required_facts=["collections"],
        source_tables=["collections.csv", "collections.json"],
        missing_policy="unsupported",
    )
    local["payables_ledger"] = support_item(
        BLOCKED if contract_blocked else UNSUPPORTED,
        "未接入可验证的应付台账",
        required_facts=["payables"],
        source_tables=["payables.csv", "payables.json"],
        missing_policy="unsupported",
    )
    local["fee_rebate_policy"] = support_item(
        BLOCKED if contract_blocked else UNSUPPORTED,
        "费用、返利、扣点、核销闭环未接入",
        required_facts=["fee_rebates"],
        source_tables=["fee_rebates.csv", "fee_rebates.json"],
        missing_policy="unsupported",
    )
    local["big_ledger_snapshot"] = support_item(
        BLOCKED,
        "未导入字段齐全的期初/期末大账快照",
        required_fields=[
            "big_ledger.period",
            "big_ledger.start|end.date",
            "big_ledger.start|end.inventory_stocktake",
            "big_ledger.start|end.accounts_receivable",
            "big_ledger.start|end.accounts_payable",
            "big_ledger.start|end.pre_received_from_customer",
            "big_ledger.start|end.prepaid_to_vendor",
            "big_ledger.owner_injection",
            "big_ledger.owner_withdrawal",
        ],
        source_tables=["big_ledger.json"],
        missing_policy="blocked",
    )
    local["manufacturer_fee_ledger"] = support_item(
        BLOCKED,
        "未导入字段齐全的厂家费用与返利台账",
        required_fields=[
            "manufacturer_fees.manufacturer",
            "manufacturer_fees.policy_name",
            "manufacturer_fees.fee_type",
            "manufacturer_fees.settlement_method",
            "manufacturer_fees.advance_amount",
            "manufacturer_fees.accrued_amount",
            "manufacturer_fees.received_amount",
            "manufacturer_fees.due_date",
            "manufacturer_fees.policy_end_date",
            "manufacturer_fees.evidence_status",
            "manufacturer_fees.achieved",
            "manufacturer_fees.owner",
        ],
        source_tables=["manufacturer_fees.json"],
        missing_policy="blocked",
    )
    price_status = _existing_status(upstream, "b2b_price_policy")
    local["price_policies"] = support_item(
        WARNING
        if price_status == WARNING and not contract_blocked
        else (BLOCKED if contract_blocked else UNSUPPORTED),
        "已有系统价目表线索" if price_status == WARNING else "未接入价盘、审批价或活动价事实",
        required_facts=["price_policies"],
        source_tables=["price_policies.csv"],
        missing_policy="warning",
        boundary=_first_existing_boundary(upstream, "b2b_price_policy"),
    )
    merged = _merge_local_facts(local, upstream)
    return restrict_support_by_contract(
        merged,
        contract_status=contract_status,
        blocking_errors=blocking_errors,
        llm_allowed_scopes=llm_allowed_scopes,
    )


def _status_of(facts: dict[str, Any], fact: str) -> str:
    item = facts.get(fact)
    return normalize_support_status(item.get("status") if isinstance(item, dict) else None)


def _combine(statuses: list[str], *, unsupported_on_missing: bool = True) -> str:
    # compatibility: fail-closed order never promotes unsupported to warning
    del unsupported_on_missing
    return restrictive_status(statuses)


def build_metric_support(
    fact_support: dict[str, Any] | None,
    *,
    contract_status: str = "pass",
    blocking_errors: object = None,
    llm_allowed_scopes: object = None,
) -> dict[str, Any]:
    facts = normalize_fact_support(fact_support)
    global_contract_status = contract_gate_status(
        contract_status,
        blocking_errors=blocking_errors,
        llm_allowed_scopes=llm_allowed_scopes,
    )
    if global_contract_status == BLOCKED:
        for name in (
            "sales_detail",
            "sales_amount_basis",
            "sales_cost_basis",
            "time_grain_basis",
            "inventory_snapshot",
            "inventory_value_basis",
            "returns",
            "gross_profit_basis",
            "stocktake",
            "receivables_ledger",
            "collection_facts",
            "payables_ledger",
            "sign_diff_basis",
        ):
            facts[name] = support_item(BLOCKED, "ERP 数据契约阻断", missing_policy="blocked")

    amount = _status_of(facts, "sales_amount_basis")
    cost = _status_of(facts, "sales_cost_basis")
    time_grain = _status_of(facts, "time_grain_basis")
    inventory = _status_of(facts, "inventory_snapshot")
    inventory_value = _status_of(facts, "inventory_value_basis")
    returns = _status_of(facts, "returns")
    gross = _status_of(facts, "gross_profit_basis")
    stocktake = _status_of(facts, "stocktake")
    fee_rebate = _status_of(facts, "fee_rebate_policy")
    receivables = _status_of(facts, "receivables_ledger")
    collections = _status_of(facts, "collection_facts")
    payables = _status_of(facts, "payables_ledger")
    sign_diff = _status_of(facts, "sign_diff_basis")
    big_ledger = _status_of(facts, "big_ledger_snapshot")
    manufacturer_fee = _status_of(facts, "manufacturer_fee_ledger")

    statuses = {
        "sales_amount": amount,
        "net_sales": restrictive_status(amount, returns),
        "gross_profit": gross,
        "net_profit": restrictive_status(gross, fee_rebate),
        "inventory_turnover": restrictive_status(cost, inventory_value, stocktake, time_grain),
        "gmroi": restrictive_status(gross, inventory_value, stocktake, time_grain),
        "receivable_alert": receivables,
        "collection_rate": restrictive_status(receivables, collections),
        "cash_conversion_cycle": restrictive_status(
            amount,
            cost,
            time_grain,
            inventory_value,
            stocktake,
            receivables,
            collections,
            payables,
        ),
        "morning_brief": restrictive_status(amount, inventory),
        "sign_diff_amount": sign_diff,
        "sign_diff_rate": restrictive_status(sign_diff, amount),
        "big_ledger_result": big_ledger,
        "manufacturer_fee_alert": manufacturer_fee,
    }

    definitions: dict[str, tuple[str | list[str], list[str], list[str], str]] = {
        "sales_amount": (
            "sales_amount_basis",
            ["sales.amount"],
            ["sales.csv"],
            "销售额依赖可用金额事实",
        ),
        "net_sales": (
            ["sales_amount_basis", "returns"],
            ["sales.amount", "sales.return_amount|return_quantity|return_source"],
            ["sales.csv"],
            "净销依赖销售金额和退货/红冲事实",
        ),
        "gross_profit": (
            "gross_profit_basis",
            ["sales.gross_profit|sales.amount+sales.cost_amount"],
            ["sales.csv"],
            "毛利依赖显式毛利或同行金额与成本",
        ),
        "net_profit": (
            ["gross_profit_basis", "fee_rebate_policy"],
            [],
            ["sales.csv", "fee_rebates"],
            "净利依赖毛利及费用返利事实",
        ),
        "inventory_turnover": (
            ["sales_cost_basis", "inventory_value_basis", "stocktake", "time_grain_basis"],
            [],
            ["sales.csv", "inventory.csv"],
            "库存周转依赖销售成本、库存金额、盘点和分析时间窗口",
        ),
        "gmroi": (
            ["gross_profit_basis", "inventory_value_basis", "stocktake", "time_grain_basis"],
            [],
            ["sales.csv", "inventory.csv"],
            "GMROI 依赖毛利、库存金额、盘点和分析时间窗口",
        ),
        "receivable_alert": (
            "receivables_ledger",
            [],
            ["receivables.csv", "receivables.json"],
            "应收预警依赖应收台账",
        ),
        "collection_rate": (
            ["receivables_ledger", "collection_facts"],
            [],
            ["receivables.csv", "collections.csv"],
            "回款率同时依赖应收分母和真实回款",
        ),
        "cash_conversion_cycle": (
            [
                "sales_amount_basis",
                "sales_cost_basis",
                "time_grain_basis",
                "inventory_value_basis",
                "stocktake",
                "receivables_ledger",
                "collection_facts",
                "payables_ledger",
            ],
            [],
            ["sales.csv", "inventory.csv", "receivables.csv", "collections.csv", "payables.csv"],
            "完整现金转换周期依赖销售、成本、时间窗口、库存金额、盘点、应收、回款和应付",
        ),
        "morning_brief": (
            ["sales_amount_basis", "inventory_snapshot"],
            [],
            ["sales.csv", "inventory.csv"],
            "早会简报至少依赖销售金额和库存",
        ),
        "sign_diff_amount": (
            "sign_diff_basis",
            ["sales.sign_diff_amount"],
            ["sales.csv"],
            "签收差异绝对额依赖差异金额事实",
        ),
        "sign_diff_rate": (
            ["sign_diff_basis", "sales_amount_basis"],
            ["sales.sign_diff_amount", "sales.amount"],
            ["sales.csv"],
            "签收差异率还需要销售额分母",
        ),
        "big_ledger_result": (
            "big_ledger_snapshot",
            [],
            ["big_ledger.json"],
            "大账经营结果仅依赖期初/期末手工大账快照及老板投入抽走事实",
        ),
        "manufacturer_fee_alert": (
            "manufacturer_fee_ledger",
            [],
            ["manufacturer_fees.json"],
            "厂家费用预警仅依赖厂家政策、计提、到账、日期、证据和责任人台账",
        ),
    }

    denominator_requirements = {
        "inventory_turnover": ["sales_cost_basis"],
        "gmroi": ["inventory_value_basis"],
        "cash_conversion_cycle": ["sales_amount_basis", "sales_cost_basis"],
        "collection_rate": ["receivables_ledger"],
        "sign_diff_rate": ["sales_amount_basis"],
    }
    evidence_fields = (
        "total_rows",
        "valid_rows",
        "coverage",
        "analysis_window",
        "denominator_nonzero",
        "as_of_date_valid",
        "as_of_window",
    )

    result: dict[str, Any] = {}
    for metric in KNOWN_METRICS:
        required, fields, tables, reason = definitions[metric]
        required_facts = [required] if isinstance(required, str) else list(required)
        status = statuses[metric]
        missing_facts = [
            fact for fact in required_facts if _status_of(facts, fact) in {BLOCKED, UNSUPPORTED}
        ]
        reason_codes = []
        if missing_facts:
            policy_status = normalize_support_status(METRIC_MISSING_POLICIES[metric])
            tightened_status = restrictive_status(status, policy_status)
            if STATUS_PRIORITY[tightened_status] > STATUS_PRIORITY[status]:
                reason_codes.append(f"missing_policy_{policy_status}")
            status = tightened_status

        fact_evidence: dict[str, Any] = {}
        coverage_values = []
        analysis_window: dict[str, Any] | None = None
        for fact in required_facts:
            raw_item = facts.get(fact)
            item = raw_item if isinstance(raw_item, dict) else {}
            raw_ev = item.get("evidence")
            source_evidence = raw_ev if isinstance(raw_ev, dict) else {}
            summary: dict[str, Any] = {
                key: deepcopy(source_evidence[key])
                for key in evidence_fields
                if key in source_evidence
            }
            summary["status"] = _status_of(facts, fact)
            fact_evidence[fact] = summary
            if isinstance(summary.get("coverage"), (int, float)):
                coverage_values.append(float(summary["coverage"]))
            if analysis_window is None and isinstance(summary.get("analysis_window"), dict):
                analysis_window = deepcopy(summary["analysis_window"])

        guard_facts = denominator_requirements.get(metric, [])
        guard_details: dict[str, dict[str, Any]] = {
            fact: {
                "status": _status_of(facts, fact),
                "nonzero": fact_evidence.get(fact, {}).get("denominator_nonzero"),
            }
            for fact in guard_facts
        }
        guard_evaluable = all(
            _status_of(facts, fact) in {SUPPORTED, WARNING} for fact in required_facts
        ) and all(detail["status"] in {SUPPORTED, WARNING} for detail in guard_details.values())
        guard_passed = not guard_facts or (
            guard_evaluable and all(detail["nonzero"] is True for detail in guard_details.values())
        )
        guard_boundary = ""
        if guard_facts and guard_evaluable and not guard_passed:
            if any(detail["nonzero"] is False for detail in guard_details.values()):
                reason_codes.append("zero_denominator")
                guard_boundary = "比率分母汇总为 0，不得输出比率、天数或确定性结论。"
            else:
                reason_codes.append("denominator_unverified")
                guard_boundary = "缺少可验证的非零分母证据，不得输出比率、天数或确定性结论。"
            status = restrictive_status(status, BLOCKED)

        contract_boundary = ""
        if global_contract_status != SUPPORTED and metric not in ERP_CONTRACT_INDEPENDENT_METRICS:
            status = restrictive_status(status, global_contract_status)
            reason_codes.append(f"contract_{global_contract_status}")
            if global_contract_status == WARNING:
                contract_boundary = "ERP 数据契约仅有限通过，所有结果必须带口径边界。"
            elif global_contract_status == BLOCKED:
                contract_boundary = "ERP 数据契约已阻断或仅允许数据治理，不得输出经营结论。"
            else:
                contract_boundary = "ERP 数据契约状态异常或不受支持，不得视为已验证。"

        contract_applicable = metric not in ERP_CONTRACT_INDEPENDENT_METRICS
        metric_evidence: dict[str, Any] = {
            "facts": fact_evidence,
            "coverage": min(coverage_values) if coverage_values else None,
            "analysis_window": analysis_window,
            "denominator_guard": {
                "required_facts": list(guard_facts),
                "evaluable": guard_evaluable,
                "passed": guard_passed,
                "details": guard_details,
            },
            "contract_gate": {
                "applicable": contract_applicable,
                "status": global_contract_status if contract_applicable else "not_applicable",
                "contract_status": str(contract_status or ""),
                "blocking_error_count": len(blocking_errors)
                if isinstance(blocking_errors, (list, tuple, set, frozenset))
                else int(bool(blocking_errors)),
            },
        }
        boundary = ""
        if metric == "net_sales":
            boundary = "退货事实缺失时不能断言完整净销。"
        elif metric == "net_profit":
            boundary = "费用、返利、扣点缺失时不输出净利。"
        elif metric == "gross_profit":
            boundary = _first_existing_boundary(
                facts, "gross_profit_basis", "estimated_margin_current_cost"
            )
        elif metric == "big_ledger_result":
            boundary = "；".join(
                dict.fromkeys(
                    value
                    for value in (
                        "仅是本地手工大账口径，不替代税务或会计利润表。",
                        _first_existing_boundary(facts, "big_ledger_snapshot"),
                    )
                    if value
                )
            )
        elif metric == "manufacturer_fee_alert":
            boundary = "；".join(
                dict.fromkeys(
                    value
                    for value in (
                        "仅是本地厂家费用台账预警，不得推导净利或费用核销已完成。",
                        _first_existing_boundary(facts, "manufacturer_fee_ledger"),
                    )
                    if value
                )
            )
        if status == WARNING:
            warning_contexts = []
            for fact in required_facts:
                fact_item = facts.get(fact)
                if isinstance(fact_item, dict) and _status_of(facts, fact) == WARNING:
                    context = str(
                        fact_item.get("boundary") or fact_item.get("reason") or ""
                    ).strip()
                    if context:
                        warning_contexts.append(context)
            if warning_contexts:
                inherited_context = "；".join(dict.fromkeys(warning_contexts))
                boundary = boundary or inherited_context
                reason = f"{reason}；warning 来源：{inherited_context}"
        if guard_boundary:
            boundary = "；".join(value for value in (boundary, guard_boundary) if value)
            reason = f"{reason}；{guard_boundary}"
        if contract_boundary:
            boundary = "；".join(value for value in (boundary, contract_boundary) if value)
            reason = f"{reason}；{contract_boundary}"
        reason_codes.append(f"metric_{status}")
        result[metric] = support_item(
            status,
            reason,
            required_facts=required_facts,
            required_fields=fields,
            source_tables=tables,
            missing_policy=METRIC_MISSING_POLICIES[metric],
            boundary=boundary,
            evidence=metric_evidence,
            reason_codes=sorted(set(reason_codes)),
            missing_facts=missing_facts,
        )
    return result


def bucket_metric_support(metric_support: dict[str, Any] | None) -> dict[str, list[str]]:
    buckets: dict[str, list[str]] = {
        "metrics_supported": [],
        "metrics_warning": [],
        "metrics_blocked": [],
        "metrics_unsupported": [],
    }
    for name, item in sorted((metric_support or {}).items()):
        if not isinstance(item, dict):
            continue
        key = f"metrics_{normalize_support_status(item.get('status'))}"
        if key in buckets:
            buckets[key].append(name)
    return buckets
