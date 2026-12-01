"""商贸Bot 连接器底座与自助接入层。"""

from shangmao.connectors.contract import ContractReport, ContractStatus, evaluate_contract
from shangmao.connectors.local_mcp_demo import (
    DEFAULT_DEMO_CONNECTOR_ID,
    CaptchaRequiredError,
    LocalDemoReadonlyClient,
    SyntheticLocalErpSource,
    TokenExpiredOrMissingError,
    create_demo_mcp_server,
    login_local_demo_connector,
)
from shangmao.connectors.manifest import (
    ConnectorManifest,
    DiscoveredConnector,
    discover_connectors,
    load_manifest,
    redact_secrets,
    resolve_mapping_path,
    validate_manifest_file,
)
from shangmao.connectors.runner import (
    ConnectorRunResult,
    run_connector,
    run_file_import_connector,
    run_local_mcp_demo_connector,
)
from shangmao.connectors.token_store import TokenRecord, TokenStore

__all__ = [
    "DEFAULT_DEMO_CONNECTOR_ID",
    "CaptchaRequiredError",
    "ConnectorManifest",
    "ConnectorRunResult",
    "ContractReport",
    "ContractStatus",
    "DiscoveredConnector",
    "LocalDemoReadonlyClient",
    "SyntheticLocalErpSource",
    "TokenExpiredOrMissingError",
    "TokenRecord",
    "TokenStore",
    "create_demo_mcp_server",
    "discover_connectors",
    "evaluate_contract",
    "load_manifest",
    "login_local_demo_connector",
    "redact_secrets",
    "resolve_mapping_path",
    "run_connector",
    "run_file_import_connector",
    "run_local_mcp_demo_connector",
    "validate_manifest_file",
]
