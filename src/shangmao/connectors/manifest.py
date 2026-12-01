"""统一连接器 Manifest 契约、安全校验、发现与凭据脱敏。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from shangmao.ingest.source_reader import load_mapping
from shangmao.ingest.standard_package import REQUIRED_COLUMNS

ConnectorRoute = Literal["A", "B", "E"]
ConnectorMode = Literal["file_import", "local_mcp", "readonly_api"]
ConnectorStage = Literal["L1", "L2", "L3"]
ConnectorGrain = Literal["master", "header", "line", "snapshot"]
AmountUnitKind = Literal["yuan", "cents", "none"]
CredentialStorage = Literal["memory_only", "instance_token_store", "env_var", "none"]
ConnectorCapability = Literal[
    "connector.file.import",
    "connector.mcp.local",
    "connector.api.read",
    "connector.dry_run",
    "connector.contract_report",
]

_ROUTE_MODE_MAP: dict[ConnectorRoute, ConnectorMode] = {
    "A": "file_import",
    "B": "readonly_api",
    "E": "local_mcp",
}

_MODE_REQUIRED_CAPABILITY: dict[ConnectorMode, ConnectorCapability] = {
    "file_import": "connector.file.import",
    "local_mcp": "connector.mcp.local",
    "readonly_api": "connector.api.read",
}

_CONNECTOR_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")
_CREDENTIAL_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_PASSWORD_KEY_RE = re.compile(r"(password|passwd|pwd)", re.IGNORECASE)
_CLI_SECRET_ARG_RE = re.compile(
    r"(--password|--passwd|--token|--secret|\{password\}|\{passwd\}|\{token\}|\{secret\})",
    re.IGNORECASE,
)
_GENERIC_SECRET_KEYS = re.compile(
    r"(password|passwd|pwd|secret|token|cookie|authorization|api_key)",
    re.IGNORECASE,
)
_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+$")


def _is_safe_relative_path(raw: str) -> bool:
    p = Path(raw)
    return not p.is_absolute() and ".." not in p.parts and bool(raw.strip())


class ConnectorOutputSpec(BaseModel):
    """连接器产出的一张标准表及其阶段、粒度与金额单位核实状态。"""

    model_config = ConfigDict(extra="forbid")

    table: str
    stage: ConnectorStage
    grain: ConnectorGrain
    required: bool = True
    amount_unit: AmountUnitKind = "none"
    amount_unit_verified: bool = False
    amount_unit_evidence: str | None = None

    @model_validator(mode="after")
    def _validate_output(self) -> ConnectorOutputSpec:
        if self.table not in REQUIRED_COLUMNS:
            raise ValueError(f"未登记的标准表: {self.table}")
        if (
            self.amount_unit != "none"
            and self.amount_unit_verified
            and not (self.amount_unit_evidence or "").strip()
        ):
            raise ValueError(
                f"表 {self.table} 声明 amount_unit_verified=true 时必须填写 amount_unit_evidence"
            )
        return self


class CredentialFieldSpec(BaseModel):
    """连接器凭据字段声明：强约束密码仅驻内存、令牌写入受控实例缓存并设 TTL。"""

    model_config = ConfigDict(extra="forbid")

    key: str
    label: str
    secret: bool = False
    required: bool = True
    storage: CredentialStorage = "none"
    ttl_hint_seconds: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _validate_credential(self) -> CredentialFieldSpec:
        if not _CREDENTIAL_KEY_RE.fullmatch(self.key):
            raise ValueError(f"凭据字段 key 非法: {self.key}")
        if _PASSWORD_KEY_RE.search(self.key) and (
            not self.secret or self.storage != "memory_only"
        ):
            raise ValueError(
                f"密码字段 {self.key} 必须设置 secret=true 且 storage=memory_only"
            )
        if self.storage == "instance_token_store":
            if not self.secret:
                raise ValueError(
                    f"令牌字段 {self.key} 写入 instance_token_store 时必须 secret=true"
                )
            if self.ttl_hint_seconds is None or self.ttl_hint_seconds <= 0:
                raise ValueError(
                    f"令牌字段 {self.key} 写入 instance_token_store "
                    "时必须设置大于 0 的 ttl_hint_seconds"
                )
        return self


class OptionalDependencyTier(BaseModel):
    """连接器可选依赖分档声明。"""

    model_config = ConfigDict(extra="forbid")

    tier: str = Field(min_length=1)
    packages: list[str] = Field(min_length=1)
    purpose: str = Field(min_length=1)


class ConnectorSecurityPolicy(BaseModel):
    """连接器运行安全策略。"""

    model_config = ConfigDict(extra="forbid")

    captcha_policy: Literal["block_and_handoff"] = "block_and_handoff"
    allow_password_in_cli_args: Literal[False] = False
    token_store_dir: str = "token_cache"
    max_pages: int = Field(default=50, ge=1, le=500)
    request_interval_ms: int = Field(default=200, ge=0, le=60000)

    @model_validator(mode="after")
    def _validate_policy(self) -> ConnectorSecurityPolicy:
        if not _is_safe_relative_path(self.token_store_dir):
            raise ValueError("token_store_dir 必须是安全的相对路径")
        first = Path(self.token_store_dir).parts[0]
        if first != "token_cache":
            raise ValueError("token_store_dir 必须位于 token_cache 受控目录下")
        return self


class ConnectorEntrypoint(BaseModel):
    """连接器运行入口与命令行防泄露校验。"""

    model_config = ConfigDict(extra="forbid")

    mapping_file: str | None = None
    adapter: Literal["zhoupu", "qince", "lakala"] | None = None
    module: str | None = None
    command: list[str] = Field(default_factory=list)
    transport: Literal["stdio"] | None = None
    tools: list[str] = Field(default_factory=list)
    allowed_hosts: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_entrypoint(self) -> ConnectorEntrypoint:
        if self.mapping_file is not None and not _is_safe_relative_path(self.mapping_file):
            raise ValueError("mapping_file 必须是相对路径且不能包含 ..")
        for arg in self.command:
            if _CLI_SECRET_ARG_RE.search(arg):
                raise ValueError(f"entrypoint.command 严禁包含明文凭据参数或占位符: {arg}")
        return self


class ConnectorManifest(BaseModel):
    """统一连接器清单契约（覆盖 file_import / local_mcp / readonly_api）。"""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0"] = "1.0"
    connector_id: str
    system_code: str = Field(min_length=1)
    display_name: str = Field(min_length=1)
    version: str = Field(min_length=1)
    route: ConnectorRoute
    mode: ConnectorMode
    read_only: Literal[True] = True
    description: str = ""
    capabilities: list[ConnectorCapability] = Field(min_length=1)
    entrypoint: ConnectorEntrypoint
    outputs: list[ConnectorOutputSpec] = Field(min_length=1)
    credentials: list[CredentialFieldSpec] = Field(default_factory=list)
    optional_dependencies: list[OptionalDependencyTier] = Field(default_factory=list)
    security: ConnectorSecurityPolicy = Field(default_factory=ConnectorSecurityPolicy)

    @model_validator(mode="after")
    def _validate_manifest(self) -> ConnectorManifest:
        if not _CONNECTOR_ID_RE.fullmatch(self.connector_id):
            raise ValueError(f"connector_id 格式不合法: {self.connector_id}")
        expected_mode = _ROUTE_MODE_MAP[self.route]
        if self.mode != expected_mode:
            raise ValueError(
                f"route={self.route} 必须对应 mode={expected_mode}，实际为 {self.mode}"
            )
        req_cap = _MODE_REQUIRED_CAPABILITY[self.mode]
        if req_cap not in self.capabilities:
            raise ValueError(f"mode={self.mode} 必须在 capabilities 中声明 {req_cap}")

        seen_tables: set[str] = set()
        for out in self.outputs:
            if out.table in seen_tables:
                raise ValueError(f"outputs 中存在重复表名: {out.table}")
            seen_tables.add(out.table)

        seen_creds: set[str] = set()
        for cred in self.credentials:
            if cred.key in seen_creds:
                raise ValueError(f"credentials 中存在重复字段: {cred.key}")
            seen_creds.add(cred.key)

        if (
            self.mode == "file_import"
            and not self.entrypoint.mapping_file
            and not self.entrypoint.adapter
        ):
            raise ValueError(
                "file_import 模式必须在 entrypoint.mapping_file 或 entrypoint.adapter 中声明入口"
            )
        if self.mode == "local_mcp":
            if not self.entrypoint.module and not self.entrypoint.command:
                raise ValueError("local_mcp 模式必须声明 entrypoint.module 或 entrypoint.command")
            if self.entrypoint.transport != "stdio":
                raise ValueError("local_mcp 模式必须声明 entrypoint.transport=stdio")
            if not self.entrypoint.tools:
                raise ValueError("local_mcp 模式必须声明非空 entrypoint.tools")
        if self.mode == "readonly_api":
            if not self.entrypoint.allowed_hosts:
                raise ValueError("readonly_api 模式必须声明显式 entrypoint.allowed_hosts")
            for host in self.entrypoint.allowed_hosts:
                if (
                    not host
                    or "*" in host
                    or "://" in host
                    or not _HOST_RE.fullmatch(host.lower())
                ):
                    raise ValueError(
                        f"allowed_hosts 必须为显式纯主机名（禁通配符与协议头）: {host}"
                    )
        return self


@dataclass(frozen=True)
class DiscoveredConnector:
    """发现到的连接器条目（兼容新目录式 Manifest 与旧式平铺 mapping YAML）。"""

    name: str
    kind: Literal["manifest", "legacy_mapping"]
    path: Path
    manifest: ConnectorManifest | None = None


def load_manifest(path: Path) -> ConnectorManifest:
    """读取并校验单个 manifest.yaml 文件。"""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        loc = f" 第 {mark.line + 1} 行" if mark else ""
        raise ValueError(f"{path.name}{loc} YAML 格式有误") from None
    if not isinstance(raw, dict):
        raise ValueError(f"{path.name} 必须是映射对象")
    return ConnectorManifest.model_validate(raw)


def validate_manifest_file(path: Path) -> tuple[ConnectorManifest, list[str]]:
    """深度校验 Manifest 文件；file_import 时联检关联 mapping.yaml。"""
    manifest = load_manifest(path)
    warnings: list[str] = []
    if manifest.mode == "file_import" and manifest.entrypoint.mapping_file is not None:
        mapping_path = (path.parent / manifest.entrypoint.mapping_file).resolve()
        if not mapping_path.is_file():
            raise ValueError(f"找不到关联映射文件: {mapping_path}")
        mapping = load_mapping(mapping_path)
        for out in manifest.outputs:
            if out.table not in mapping:
                if manifest.entrypoint.adapter is not None and not out.required:
                    continue
                raise ValueError(
                    f"Manifest 输出表 {out.table} 未在 {mapping_path.name} 中映射"
                )
            if out.amount_unit != "none" and out.amount_unit != mapping[out.table].amount_unit:
                raise ValueError(
                    f"表 {out.table} 金额单位不一致：manifest 为 {out.amount_unit}，"
                    f"{mapping_path.name} 为 {mapping[out.table].amount_unit}"
                )
    unverified_tables = [
        out.table
        for out in manifest.outputs
        if out.amount_unit != "none" and not out.amount_unit_verified
    ]
    if unverified_tables:
        warnings.append(
            f"以下表尚未完成金额单位核实（实跑将被契约门禁阻断）: {', '.join(unverified_tables)}"
        )
    return manifest, warnings


def redact_secrets(
    payload: dict[str, Any], manifest: ConnectorManifest | None = None
) -> dict[str, Any]:
    """递归脱敏字典中的所有敏感凭据字段。"""
    secret_keys = {c.key.lower() for c in manifest.credentials if c.secret} if manifest else set()

    def _scrub(value: Any, key_name: str | None = None) -> Any:
        if key_name is not None:
            lowered = key_name.lower()
            if lowered in secret_keys or _GENERIC_SECRET_KEYS.search(lowered):
                return "***REDACTED***"
        if isinstance(value, dict):
            return {k: _scrub(v, str(k)) for k, v in value.items()}
        if isinstance(value, list):
            return [_scrub(item) for item in value]
        return value

    scrubbed = _scrub(payload)
    assert isinstance(scrubbed, dict)
    return scrubbed


def discover_connectors(config_dir: Path) -> dict[str, DiscoveredConnector]:
    """发现配置目录下所有连接器（子目录 manifest.yaml 优先，兼容旧式平铺 *.yaml）。"""
    connectors_root = config_dir / "connectors"
    found: dict[str, DiscoveredConnector] = {}
    if not connectors_root.is_dir():
        return found

    for manifest_path in sorted(connectors_root.glob("*/manifest.yaml")):
        manifest = load_manifest(manifest_path)
        found[manifest.connector_id] = DiscoveredConnector(
            name=manifest.connector_id,
            kind="manifest",
            path=manifest_path,
            manifest=manifest,
        )

    for legacy_path in sorted(connectors_root.glob("*.yaml")):
        stem = legacy_path.stem
        if stem not in found:
            found[stem] = DiscoveredConnector(
                name=stem,
                kind="legacy_mapping",
                path=legacy_path,
                manifest=None,
            )
    return found


def resolve_mapping_path(config_dir: Path, connector_name: str) -> Path | None:
    """按名称查找映射文件（兼容新目录式 file_import Manifest 与旧式平铺 YAML）。"""
    found = discover_connectors(config_dir).get(connector_name)
    if found is None:
        return None
    if found.kind == "legacy_mapping":
        return found.path
    assert found.manifest is not None
    if found.manifest.mode != "file_import" or not found.manifest.entrypoint.mapping_file:
        return None
    return (found.path.parent / found.manifest.entrypoint.mapping_file).resolve()
