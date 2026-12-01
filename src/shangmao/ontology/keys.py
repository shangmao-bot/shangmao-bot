"""全域自然键构造与规范化工具。

本体事件日志与所有 ont_* 投影表一律使用确定性自然键，禁止保存数据库代理主键。
"""

from __future__ import annotations

from decimal import Decimal


def _clean(value: str) -> str:
    return value.strip()


def customer_natural_key(
    source_system: str, external_code: str | None, name: str
) -> tuple[str, str]:
    """返回 (natural_key, key_quality)。"""
    src = _clean(source_system) or "default"
    code = _clean(external_code or "")
    if code:
        return f"cust:{src}:{code}", "external_code"
    return f"cust:{src}:name:{_clean(name)}", "name_fallback"


def canonical_customer_key(canonical_code: str) -> str:
    return f"ccust:{_clean(canonical_code)}"


def product_key(canonical_sku: str) -> str:
    return f"sku:{_clean(canonical_sku)}"


def source_sku_key(source_system: str, source_sku: str, source_unit: str = "") -> str:
    src = _clean(source_system) or "default"
    sku = _clean(source_sku)
    unit = _clean(source_unit)
    return f"ssku:{src}:{sku}@{unit}" if unit else f"ssku:{src}:{sku}"


def pack_key(
    canonical_sku: str,
    unit_name: str,
    base_unit: str,
    units_per_trade: Decimal | str | int | float,
) -> str:
    qty = Decimal(str(units_per_trade)).normalize()
    raw_txt = format(qty, "f")
    qty_text = raw_txt.rstrip("0").rstrip(".") if "." in raw_txt else raw_txt
    return f"pack:{_clean(canonical_sku)}:{_clean(unit_name)}:{_clean(base_unit)}:{qty_text}"


def warehouse_key(source_system: str, warehouse_name: str) -> str:
    return f"wh:{_clean(source_system) or 'default'}:{_clean(warehouse_name)}"


def party_key(party_kind: str, party_code: str) -> str:
    return f"party:{_clean(party_kind)}:{_clean(party_code)}"


def doc_key(doc_type: str, source_system: str, doc_no: str) -> str:
    return f"doc:{_clean(doc_type)}:{_clean(source_system) or 'default'}:{_clean(doc_no)}"


def doc_line_key(doc_type: str, source_system: str, doc_no: str, line_no: str) -> str:
    return (
        f"line:{_clean(doc_type)}:{_clean(source_system) or 'default'}:"
        f"{_clean(doc_no)}:{_clean(line_no)}"
    )


def dim_node_key(dim_key: str, code: str) -> str:
    return f"dim:{_clean(dim_key)}:{_clean(code)}"


def fee_line_key(source_system: str, doc_no: str, line_no: str) -> str:
    return f"doc:fee:{_clean(source_system) or 'default'}:{_clean(doc_no)}:{_clean(line_no)}"


def receipt_key(source_system: str, doc_no: str) -> str:
    return f"doc:receipt:{_clean(source_system) or 'default'}:{_clean(doc_no)}"


def settlement_line_key(source_system: str, doc_no: str, line_no: str) -> str:
    src = _clean(source_system) or "default"
    return f"line:settlement:{src}:{_clean(doc_no)}:{_clean(line_no)}"
