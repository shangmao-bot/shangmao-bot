"""标准数据包契约。

任何来源（离线快照 / 表格导出 / 只读镜像）先映射为标准包，再进导入器。
来源可换，包内结构不变。

结构：
    manifest: tenant_id / batch_hash / data_cutoff_at / exporter_name
    tables:   表名 -> list[dict]（键名按下文 REQUIRED_COLUMNS 约定）
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# 允许进包的表与必需列（其余列原样保留进 raw_documents.payload）
REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "customers": ("external_code", "name", "customer_role"),
    "assignments": ("customer_name", "rep_user_id", "valid_from"),
    "products": ("sku", "name", "base_category"),
    "warehouses": ("name", "warehouse_type"),
    "sales_orders": ("doc_no", "business_date", "customer_name"),
    "sales_order_lines": (
        "doc_no", "sku", "trade_unit", "trade_qty", "trade_unit_price",
        "base_unit", "base_qty",
    ),
    "deliveries": ("doc_no", "business_date"),
    "delivery_lines": ("doc_no", "sku", "base_qty"),
    "returns": ("doc_no", "business_date", "customer_name"),
    "return_lines": ("doc_no", "sku", "trade_unit", "trade_qty", "trade_unit_price",
                     "base_unit", "base_qty"),
    "payments": ("doc_no", "business_date", "customer_name", "amount"),
    "payment_allocations": ("payment_doc_no", "order_doc_no", "amount"),
    "inventory_snapshots": ("snapshot_date", "warehouse_name", "sku", "on_hand"),
    "ar_snapshots": ("snapshot_date", "customer_name", "balance"),
    "ap_snapshots": ("snapshot_date", "supplier_name", "balance"),
    "purchase_orders": ("doc_no", "business_date", "supplier_name"),
    "purchase_order_lines": ("doc_no", "sku", "trade_unit", "trade_qty", "trade_unit_price",
                             "base_unit", "base_qty"),
    "inventory_moves": ("doc_no", "line_no", "business_date", "source_doc_no", "move_kind",
                        "sku", "base_qty"),
    "stock_counts": ("doc_no", "business_date", "warehouse_name"),
    "stock_count_lines": ("doc_no", "line_no", "business_date", "sku", "counted_qty"),
    "settlements": ("doc_no", "business_date", "counterparty"),
    "settlement_lines": ("doc_no", "line_no", "business_date", "source_doc_no", "amount"),
    "fee_items": ("doc_no", "line_no", "business_date", "charge_type", "amount"),
    "bank_receipts": ("doc_no", "business_date", "amount"),
    "policies": ("name", "valid_from", "valid_to"),
}

CUSTOMER_ROLES = ("terminal", "sub_distributor", "chain_hq", "walk_in_pool")
WAREHOUSE_TYPES = ("main", "van", "damaged", "virtual")
PO_STATUSES = ("confirmed", "draft", "pending", "cancelled")
SNAPSHOT_SCOPES = ("full", "partial")


class PackageContractError(ValueError):
    """标准包不合约：Fail-Closed，整包拒收。"""


@dataclass
class StandardPackage:
    tenant_id: str
    batch_hash: str
    data_cutoff_at: str  # ISO8601
    exporter_name: str
    tables: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    source_system: str = "default"
    coverage: list[dict[str, Any]] = field(default_factory=list)
    extra_raw_docs: list[tuple[str, dict[str, Any]]] = field(default_factory=list)


def validate_package(pkg: StandardPackage) -> None:
    """合约校验。任何一项不满足即抛 PackageContractError，整包拒收。"""
    if not pkg.tenant_id or not pkg.batch_hash:
        raise PackageContractError("manifest 缺 tenant_id 或 batch_hash")
    if not pkg.data_cutoff_at:
        raise PackageContractError("manifest 缺 data_cutoff_at")
    for table, rows in pkg.tables.items():
        if table not in REQUIRED_COLUMNS:
            raise PackageContractError(f"未登记的标准包表: {table}")
        required = REQUIRED_COLUMNS[table]
        for i, row in enumerate(rows):
            missing = [c for c in required if c not in row or row[c] in (None, "")]
            if missing:
                raise PackageContractError(f"{table}[{i}] 缺必需列: {missing}")
            if table == "customers" and row["customer_role"] not in CUSTOMER_ROLES:
                raise PackageContractError(f"customers[{i}] 非法 customer_role")
            if table == "warehouses" and row["warehouse_type"] not in WAREHOUSE_TYPES:
                raise PackageContractError(f"warehouses[{i}] 非法 warehouse_type")
            if table == "purchase_orders" and row.get("po_status") not in (None, ""):
                ps = str(row["po_status"]).strip().lower()
                if ps not in PO_STATUSES:
                    raise PackageContractError(
                        f"purchase_orders[{i}] 非法 po_status: {row['po_status']!r}"
                    )
            if table in ("ar_snapshots", "ap_snapshots") and row.get("snapshot_scope") not in (
                None,
                "",
            ):
                sc = str(row["snapshot_scope"]).strip().lower()
                if sc not in SNAPSHOT_SCOPES:
                    raise PackageContractError(
                        f"{table}[{i}] 非法 snapshot_scope: {row['snapshot_scope']!r}"
                    )
