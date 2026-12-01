import pytest

from shangmao.ingest.standard_package import (
    REQUIRED_COLUMNS,
    PackageContractError,
    StandardPackage,
    validate_package,
)
from shangmao.ingest.tabular_importer import FACT_TABLES, PURCHASE_TABLES


@pytest.mark.parametrize("table", [*PURCHASE_TABLES, *FACT_TABLES])
def test_required_business_facts(table):
    values = {
        "doc_no": "D1",
        "sku": "0001",
        "line_no": "1",
        "business_date": "2026-01-02",
        "supplier_name": "茶厂",
        "trade_unit": "箱",
        "trade_qty": "2",
        "base_unit": "件",
        "base_qty": "24",
        "trade_unit_price": "12.34",
        "source_doc_no": "P1",
        "move_kind": "purchase_in",
        "warehouse_name": "主仓",
        "counted_qty": "22",
        "counterparty": "演示平台",
        "charge_type": "service",
        "amount": "12.34",
    }
    row = {key: values[key] for key in REQUIRED_COLUMNS[table]}
    pkg = StandardPackage("sample", "abc", "2026-01-02T00:00:00Z", "test", {table: [row]})
    validate_package(pkg)
    for key in REQUIRED_COLUMNS[table]:
        pkg.tables[table] = [{k: v for k, v in row.items() if k != key}]
        with pytest.raises(PackageContractError, match=key):
            validate_package(pkg)
