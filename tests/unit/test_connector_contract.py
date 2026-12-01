"""标准契约报告与运行器门禁单元测试。"""

from __future__ import annotations

from pathlib import Path

from shangmao.config import template_dir
from shangmao.connectors.contract import evaluate_contract
from shangmao.connectors.manifest import ConnectorManifest, load_manifest
from shangmao.connectors.runner import run_connector
from shangmao.ingest.standard_package import StandardPackage


def _l1_manifest(*, verified: bool = True) -> ConnectorManifest:
    return ConnectorManifest.model_validate(
        {
            "schema_version": "1.0",
            "connector_id": "test-l1",
            "system_code": "test-l1",
            "display_name": "测试 L1",
            "version": "1.0.0",
            "route": "A",
            "mode": "file_import",
            "read_only": True,
            "capabilities": [
                "connector.file.import",
                "connector.dry_run",
                "connector.contract_report",
            ],
            "entrypoint": {"mapping_file": "mapping.yaml"},
            "outputs": [
                {
                    "table": "sales_orders",
                    "stage": "L1",
                    "grain": "header",
                    "required": True,
                    "amount_unit": "none",
                },
                {
                    "table": "sales_order_lines",
                    "stage": "L1",
                    "grain": "line",
                    "required": True,
                    "amount_unit": "yuan",
                    "amount_unit_verified": verified,
                    "amount_unit_evidence": "合成测试依据" if verified else None,
                },
            ],
        }
    )


def _valid_pkg() -> StandardPackage:
    return StandardPackage(
        tenant_id="t-unit",
        batch_hash="hash-1",
        data_cutoff_at="2026-10-16T00:00:00+00:00",
        exporter_name="test-l1",
        tables={
            "sales_orders": [
                {"doc_no": "000101", "business_date": "2026-10-15", "customer_name": "甲门店"}
            ],
            "sales_order_lines": [
                {
                    "doc_no": "000101",
                    "sku": "000088",
                    "trade_unit": "箱",
                    "trade_qty": "2",
                    "trade_unit_price": "10.00",
                    "base_unit": "瓶",
                    "base_qty": "24",
                }
            ],
        },
    )


def test_contract_passed_and_dry_run_leaves_quarantine_null() -> None:
    report = evaluate_contract(
        _valid_pkg(), manifest=_l1_manifest(verified=True), tenant_id="t-unit", dry_run=True
    )
    assert report.contract_status == "passed"
    assert report.allows_business_conclusions() is True
    assert report.quarantine_summary is None
    assert report.no_numeric_coercion_detected is True
    assert report.header_line_relations["sales_order"] == {
        "header_rows": 1,
        "line_rows": 1,
        "distinct_header_docs": 1,
        "orphan_line_docs": 0,
    }
    assert set(report.allowed_downstream_scope) == {"sales_orders", "sales_order_lines"}


def test_contract_blocks_unverified_amount_unit() -> None:
    report = evaluate_contract(
        _valid_pkg(), manifest=_l1_manifest(verified=False), tenant_id="t-unit", dry_run=True
    )
    assert report.contract_status == "blocked"
    assert report.allows_business_conclusions() is False
    assert report.amount_unit_verified is False
    assert report.allowed_downstream_scope == []
    assert any("尚未核实" in err for err in report.blocking_errors)


def test_contract_blocks_zero_row_header_only_and_orphan_lines() -> None:
    pkg = _valid_pkg()
    pkg.tables["sales_order_lines"] = []
    empty_lines = evaluate_contract(pkg, manifest=_l1_manifest(), tenant_id="t-unit", dry_run=True)
    assert empty_lines.contract_status == "blocked"
    assert any("数据行数为 0" in err for err in empty_lines.blocking_errors)

    orphan_pkg = _valid_pkg()
    orphan_pkg.tables["sales_order_lines"][0]["doc_no"] = "000999"
    orphan = evaluate_contract(
        orphan_pkg, manifest=_l1_manifest(), tenant_id="t-unit", dry_run=True
    )
    assert orphan.contract_status == "blocked"
    assert any("孤儿单号" in err for err in orphan.blocking_errors)


def test_contract_detects_numeric_coercion_and_catches_package_errors() -> None:
    pkg = _valid_pkg()
    pkg.tables["sales_order_lines"][0]["sku"] = "88.0"
    pkg.tables["sales_orders"][0]["customer_name"] = ""
    report = evaluate_contract(pkg, manifest=_l1_manifest(), tenant_id="t-unit", dry_run=True)
    assert report.contract_status == "blocked"
    assert report.no_numeric_coercion_detected is False
    assert any("数值化污染" in err for err in report.blocking_errors)
    assert any("标准包契约校验失败" in err for err in report.blocking_errors)


def test_readonly_api_blocked_explicitly_by_runner(tmp_path: Path) -> None:
    manifest = load_manifest(template_dir() / "connectors" / "generic-l1-erp" / "manifest.yaml")
    assert manifest.mode == "file_import"

    api_manifest_path = tmp_path / "manifest.yaml"
    api_manifest_path.write_text(
        """
schema_version: "1.0"
connector_id: api-demo
system_code: api-demo
display_name: 只读接口声明示例
version: "1.0.0"
route: B
mode: readonly_api
read_only: true
capabilities:
  - connector.api.read
  - connector.contract_report
entrypoint:
  allowed_hosts:
    - api.example.invalid
outputs:
  - table: customers
    stage: L1
    grain: master
    required: true
    amount_unit: none
""",
        encoding="utf-8",
    )
    res = run_connector(api_manifest_path, instance_dir=tmp_path, tenant_id="t-unit", dry_run=True)
    assert res.report.contract_status == "blocked"
    assert not res.report.allows_business_conclusions()
    assert any("extract_readonly" in err for err in res.report.blocking_errors)


def test_contract_blocks_duplicate_headers_in_same_batch() -> None:
    manifest = ConnectorManifest.model_validate(
        {
            "schema_version": "1.0",
            "connector_id": "test-dup-hdr",
            "system_code": "test-dup-hdr",
            "display_name": "测试同批重复单头阻断",
            "version": "1.0.0",
            "route": "A",
            "mode": "file_import",
            "read_only": True,
            "capabilities": [
                "connector.file.import",
                "connector.dry_run",
                "connector.contract_report",
            ],
            "entrypoint": {"mapping_file": "mapping.yaml"},
            "outputs": [
                {
                    "table": "deliveries",
                    "stage": "L1",
                    "grain": "header",
                    "required": True,
                    "amount_unit": "none",
                },
                {
                    "table": "delivery_lines",
                    "stage": "L1",
                    "grain": "line",
                    "required": True,
                    "amount_unit": "none",
                },
            ],
        }
    )
    pkg = StandardPackage(
        tenant_id="t-dup",
        batch_hash="dup-hdr-1",
        data_cutoff_at="2026-10-16T00:00:00+00:00",
        exporter_name="test-dup",
        tables={
            "deliveries": [
                {"doc_no": "CK-101", "business_date": "2026-10-05", "warehouse_name": "虚拟仓"},
                {"doc_no": "CK-101", "business_date": "2026-10-05", "warehouse_name": "虚拟仓"},
            ],
            "delivery_lines": [
                {"doc_no": "CK-101", "line_no": "1", "sku": "0008", "base_qty": "8"},
                {"doc_no": "CK-101", "line_no": "2", "sku": "0062", "base_qty": "4"},
            ],
        },
    )
    report = evaluate_contract(pkg, manifest=manifest, tenant_id="t-dup", dry_run=True)
    assert report.contract_status == "blocked"
    assert report.allows_business_conclusions() is False
    assert any("同批重复单据头" in err and "CK-101" in err for err in report.blocking_errors)
