"""Manifest 契约校验、脱敏与物理隔离守卫单元测试。"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest
import yaml

from shangmao.config import template_dir
from shangmao.connectors.manifest import (
    ConnectorManifest,
    discover_connectors,
    redact_secrets,
    validate_manifest_file,
)


def _base_manifest(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "schema_version": "1.0",
        "connector_id": "demo-readonly-api",
        "system_code": "demo-erp",
        "display_name": "合成只读接口示例",
        "version": "1.0.0",
        "route": "B",
        "mode": "readonly_api",
        "read_only": True,
        "capabilities": ["connector.api.read", "connector.dry_run", "connector.contract_report"],
        "entrypoint": {
            "allowed_hosts": ["api.example.invalid"],
        },
        "outputs": [
            {
                "table": "customers",
                "stage": "L1",
                "grain": "master",
                "required": True,
                "amount_unit": "none",
            }
        ],
    }
    data.update(overrides)
    return data


def test_builtin_connector_manifests_validate() -> None:
    root = template_dir() / "connectors"
    manifests = sorted(root.glob("*/manifest.yaml"))
    assert len(manifests) == 6
    ids = set()
    for path in manifests:
        manifest, warnings = validate_manifest_file(path)
        ids.add(manifest.connector_id)
        if manifest.mode == "file_import":
            assert any("尚未完成金额单位核实" in w for w in warnings)
        else:
            assert warnings == []
    assert ids == {
        "generic-l1-erp",
        "generic-l3-settlement",
        "lakala-yunzhanggui",
        "local-mcp-readonly-demo",
        "qince-sfa",
        "zhoupu-erp",
    }


def test_readonly_api_manifest_accepts_explicit_example_invalid_host() -> None:
    manifest = ConnectorManifest.model_validate(_base_manifest())
    assert manifest.mode == "readonly_api"
    assert manifest.entrypoint.allowed_hosts == ["api.example.invalid"]


@pytest.mark.parametrize(
    ("overrides", "err_pattern"),
    [
        ({"route": "A", "mode": "readonly_api"}, "route=A 必须对应 mode=file_import"),
        ({"read_only": False}, "Input should be True"),
        (
            {
                "entrypoint": {
                    "allowed_hosts": ["api.example.invalid"],
                    "command": ["x", "--password", "1"],
                }
            },
            "明文凭据参数",
        ),
        (
            {"entrypoint": {"allowed_hosts": ["api.example.invalid"], "command": ["x", "{token}"]}},
            "明文凭据参数",
        ),
        (
            {
                "credentials": [
                    {
                        "key": "login_password",
                        "label": "密码",
                        "secret": False,
                        "storage": "memory_only",
                    }
                ]
            },
            "secret=true",
        ),
        (
            {
                "credentials": [
                    {
                        "key": "login_password",
                        "label": "密码",
                        "secret": True,
                        "storage": "instance_token_store",
                    }
                ]
            },
            "storage=memory_only",
        ),
        (
            {
                "credentials": [
                    {
                        "key": "api_token",
                        "label": "令牌",
                        "secret": True,
                        "storage": "instance_token_store",
                    }
                ]
            },
            "ttl_hint_seconds",
        ),
        ({"entrypoint": {"allowed_hosts": ["*.example.invalid"]}}, "allowed_hosts"),
        ({"entrypoint": {"allowed_hosts": ["https://api.example.invalid"]}}, "allowed_hosts"),
        (
            {
                "outputs": [
                    {
                        "table": "sales_order_lines",
                        "stage": "L1",
                        "grain": "line",
                        "amount_unit": "yuan",
                        "amount_unit_verified": True,
                    }
                ]
            },
            "amount_unit_evidence",
        ),
    ],
)
def test_manifest_rejects_unsafe_or_invalid_declarations(
    overrides: dict[str, Any], err_pattern: str
) -> None:
    with pytest.raises(ValueError, match=err_pattern):
        ConnectorManifest.model_validate(_base_manifest(**overrides))


def test_file_import_amount_unit_mismatch_rejected(tmp_path: Path) -> None:
    mapping_path = tmp_path / "mapping.yaml"
    mapping_path.write_text(
        yaml.safe_dump(
            {
                "tables": {
                    "sales_order_lines": {
                        "file": "lines.csv",
                        "amount_unit": "cents",
                        "columns": {
                            "doc_no": {"source": "单号"},
                            "sku": {"source": "编码"},
                            "trade_unit": {"source": "单位"},
                            "trade_qty": {"source": "数量"},
                            "trade_unit_price": {"source": "单价", "convert": "amount"},
                            "base_unit": {"source": "基础单位"},
                            "base_qty": {"source": "基础数量"},
                        },
                    }
                }
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    manifest_path = tmp_path / "manifest.yaml"
    manifest_path.write_text(
        yaml.safe_dump(
            {
                "schema_version": "1.0",
                "connector_id": "unit-mismatch-test",
                "system_code": "demo",
                "display_name": "单位不一致测试",
                "version": "1.0.0",
                "route": "A",
                "mode": "file_import",
                "read_only": True,
                "capabilities": ["connector.file.import"],
                "entrypoint": {"mapping_file": "mapping.yaml"},
                "outputs": [
                    {
                        "table": "sales_order_lines",
                        "stage": "L1",
                        "grain": "line",
                        "amount_unit": "yuan",
                        "amount_unit_verified": False,
                    }
                ],
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="金额单位不一致"):
        validate_manifest_file(manifest_path)


def test_redact_secrets_and_legacy_discovery(tmp_path: Path) -> None:
    manifest = ConnectorManifest.model_validate(
        _base_manifest(
            credentials=[
                {"key": "login_pwd", "label": "密码", "secret": True, "storage": "memory_only"},
                {
                    "key": "session_tok",
                    "label": "令牌",
                    "secret": True,
                    "storage": "instance_token_store",
                    "ttl_hint_seconds": 600,
                },
            ]
        )
    )
    scrubbed = redact_secrets(
        {"account": "owner-1", "login_pwd": "raw-secret", "nested": {"session_tok": "tok-123"}},
        manifest,
    )
    assert scrubbed == {
        "account": "owner-1",
        "login_pwd": "***REDACTED***",
        "nested": {"session_tok": "***REDACTED***"},
    }

    (tmp_path / "connectors").mkdir()
    (tmp_path / "connectors" / "legacy-a.yaml").write_text("tables: {}\n", encoding="utf-8")
    discovered = discover_connectors(tmp_path)
    assert "legacy-a" in discovered
    assert discovered["legacy-a"].kind == "legacy_mapping"


def test_physical_isolation_no_extract_readonly_imports() -> None:
    """AST 守卫：src/shangmao/ 与 tests/ 严禁导入 extract_readonly。"""
    repo_root = Path(__file__).resolve().parents[2]
    targets = list((repo_root / "src" / "shangmao").rglob("*.py")) + list(
        (repo_root / "tests").rglob("*.py")
    )
    violations: list[str] = []
    for file_path in targets:
        tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                violations.extend(
                    f"{file_path}: import {alias.name}"
                    for alias in node.names
                    if alias.name == "extract_readonly"
                    or alias.name.startswith("extract_readonly.")
                )
            elif (
                isinstance(node, ast.ImportFrom)
                and node.module
                and (
                    node.module == "extract_readonly"
                    or node.module.startswith("extract_readonly.")
                )
            ):
                violations.append(f"{file_path}: from {node.module}")
    assert violations == []
