"""路线 E 参考样板：经销商本机自助只读 MCP 连接器（合成数据源演练）。

安全红线：
1. 登录只在终端或本机交互对话框完成（smb connectors login），密码仅驻内存换取短时令牌后即销毁；
2. 任何 MCP 工具严禁接收 password / passwd / secret / token 参数，防止密码进入 AI 对话记录；
3. 令牌只写入受控实例目录 <instance>/token_cache/（0o600 + TTL）；
4. 遇到验证码/滑块只允许阻断并交由经办人手动处理，严禁绕过；
5. 连接器全流程只读，严格限页、限速、失败退避并支持断点游标续拉。
"""

from __future__ import annotations

import getpass
import hashlib
import json
import secrets
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

from shangmao.connectors.contract import ContractReport, evaluate_contract
from shangmao.connectors.manifest import ConnectorManifest, load_manifest
from shangmao.connectors.token_store import TokenRecord, TokenStore
from shangmao.ingest.standard_package import StandardPackage

DEFAULT_DEMO_CONNECTOR_ID = "local-mcp-readonly-demo"
_TOKEN_PREFIX = "smbdemo_tok_"


class CaptchaRequiredError(RuntimeError):
    """遇到源系统验证码或滑块挑战：硬阻断并交由经办人手动处理。"""


class TokenExpiredOrMissingError(PermissionError):
    """令牌缺失或已过期，需在本机终端重新执行带外登录。"""


class TransientUpstreamError(RuntimeError):
    """模拟源系统瞬时限流或 503 故障，可供客户端退避重试。"""


def mask_account(account: str) -> str:
    cleaned = account.strip()
    if len(cleaned) <= 2:
        return "*" * len(cleaned)
    return cleaned[:2] + "***" + cleaned[-1:]


def prompt_password_native_or_terminal(prompt: str = "请输入本机源系统登录密码: ") -> str:
    """带外读取密码（仅内存）：优先终端 getpass；无 TTY 时仅在 macOS 尝试系统原生框。"""
    if sys.stdin.isatty():
        return getpass.getpass(prompt)
    if sys.platform == "darwin" and shutil.which("osascript"):
        script = (
            'display dialog "经销商AI参谋 本机连接器只读登录（密码仅在内存换取令牌，不会落盘）" '
            'default answer "" with hidden answer'
        )
        proc = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            for part in proc.stdout.strip().split(","):
                if part.strip().startswith("text returned:"):
                    return part.split("text returned:", 1)[1].strip()
    raise RuntimeError("当前无可用交互终端，请在本机终端执行 smb connectors login")


class SyntheticLocalErpSource:
    """纯合成本地只读数据源（无网络请求、无真实客户信息）。"""

    def __init__(
        self,
        *,
        simulate_captcha: bool = False,
        transient_failures_before_ok: int = 0,
        include_unconfirmed_sku: bool = False,
    ) -> None:
        self.simulate_captcha = simulate_captcha
        self._remaining_failures = transient_failures_before_ok
        self.include_unconfirmed_sku = include_unconfirmed_sku
        self._revoked_tokens: set[str] = set()

    def exchange_password_for_token(
        self,
        account: str,
        password: str,
        *,
        connector_id: str = DEFAULT_DEMO_CONNECTOR_ID,
        ttl_seconds: int = 3600,
    ) -> TokenRecord:
        if self.simulate_captcha:
            raise CaptchaRequiredError(
                "检测到源系统验证码/滑块挑战，已阻断自动登录；"
                "请由经办人在本机手动完成验证后再执行 smb connectors login。"
            )
        if not account.strip() or not password:
            raise ValueError("账号与密码不能为空")
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds 必须大于 0")
        now = datetime.now(timezone.utc)
        expires = now + timedelta(seconds=ttl_seconds)
        token = f"{_TOKEN_PREFIX}{secrets.token_hex(16)}"
        return TokenRecord(
            connector_id=connector_id,
            account_hint=mask_account(account),
            access_token=token,
            issued_at=now.isoformat(),
            expires_at=expires.isoformat(),
            scopes=["readonly"],
        )

    def revoke_token(self, token: str) -> None:
        self._revoked_tokens.add(token)

    def _dataset(self) -> dict[str, list[dict[str, Any]]]:
        order_lines: list[dict[str, Any]] = [
            {
                "doc_no": "000101",
                "line_no": "1",
                "sku": "000088",
                "trade_unit": "瓶",
                "trade_qty": "24",
                "trade_unit_price": "10.00",
                "base_unit": "瓶",
                "base_qty": "24",
            },
            {
                "doc_no": "000101",
                "line_no": "2",
                "sku": "TEA-01",
                "trade_unit": "瓶",
                "trade_qty": "12",
                "trade_unit_price": "5.00",
                "base_unit": "瓶",
                "base_qty": "12",
            },
            {
                "doc_no": "000102",
                "line_no": "1",
                "sku": "000088",
                "trade_unit": "瓶",
                "trade_qty": "36",
                "trade_unit_price": "10.00",
                "base_unit": "瓶",
                "base_qty": "36",
            },
        ]
        if self.include_unconfirmed_sku:
            order_lines.append(
                {
                    "doc_no": "000102",
                    "line_no": "2",
                    "sku": "SRC-NEW-99",
                    "trade_unit": "箱",
                    "trade_qty": "1",
                    "trade_unit_price": "48.00",
                    "base_unit": "瓶",
                    "base_qty": "12",
                }
            )
        return {
            "customers": [
                {"external_code": "001", "name": "青禾便利东店", "customer_role": "terminal"},
                {"external_code": "002", "name": "青禾便利西店", "customer_role": "terminal"},
            ],
            "products": [
                {"sku": "000088", "name": "合成清茶 500ml", "base_category": "茶饮"},
                {"sku": "TEA-01", "name": "合成乌龙 500ml", "base_category": "茶饮"},
            ],
            "warehouses": [
                {"name": "中心主仓", "warehouse_type": "main"},
            ],
            "sales_orders": [
                {
                    "doc_no": "000101",
                    "business_date": "2026-10-15",
                    "customer_name": "青禾便利东店",
                    "route_name": "城东线",
                },
                {
                    "doc_no": "000102",
                    "business_date": "2026-10-16",
                    "customer_name": "青禾便利西店",
                    "route_name": "城西线",
                },
            ],
            "sales_order_lines": order_lines,
            "inventory_snapshots": [
                {
                    "snapshot_date": "2026-10-16",
                    "warehouse_name": "中心主仓",
                    "sku": "000088",
                    "on_hand": "120",
                },
                {
                    "snapshot_date": "2026-10-16",
                    "warehouse_name": "中心主仓",
                    "sku": "TEA-01",
                    "on_hand": "48",
                },
            ],
        }

    def fetch_page(
        self,
        resource: str,
        *,
        token: str,
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, Any]:
        if (
            not token.startswith(_TOKEN_PREFIX)
            or len(token) < len(_TOKEN_PREFIX) + 16
            or token in self._revoked_tokens
        ):
            raise TokenExpiredOrMissingError("无效令牌，请在本机重新登录")
        if page < 1:
            raise ValueError("page 必须 >= 1")
        if page_size < 1 or page_size > 100:
            raise ValueError("page_size 必须在 1 到 100 之间")
        if self._remaining_failures > 0:
            self._remaining_failures -= 1
            raise TransientUpstreamError("模拟源系统临时限流 503，请退避重试")
        rows = self._dataset().get(resource)
        if rows is None:
            raise ValueError(f"未知的只读资源: {resource}")
        start = (page - 1) * page_size
        end = start + page_size
        items = rows[start:end]
        has_more = end < len(rows)
        return {
            "resource": resource,
            "items": items,
            "page": page,
            "page_size": page_size,
            "total": len(rows),
            "has_more": has_more,
            "next_cursor": str(page + 1) if has_more else None,
        }


class LocalDemoReadonlyClient:
    """带令牌校验、限页、限速、退避重试与断点续拉的只读客户端。"""

    def __init__(
        self,
        *,
        source: SyntheticLocalErpSource,
        token_store: TokenStore,
        connector_id: str = DEFAULT_DEMO_CONNECTOR_ID,
        max_pages: int = 50,
        request_interval_ms: int = 0,
        max_retries: int = 3,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.source = source
        self.token_store = token_store
        self.connector_id = connector_id
        self.max_pages = max_pages
        self.request_interval_ms = request_interval_ms
        self.max_retries = max_retries
        self.sleep_fn = sleep_fn

    def _require_valid_token(self) -> TokenRecord:
        record = self.token_store.load(self.connector_id)
        if record is None or record.is_expired():
            raise TokenExpiredOrMissingError(
                f"令牌缺失或已过期，请在本机终端运行 `smb connectors login {self.connector_id}`。"
            )
        return record

    def fetch_page_resilient(
        self, resource: str, *, page: int = 1, page_size: int = 20
    ) -> dict[str, Any]:
        record = self._require_valid_token()
        attempt = 0
        while True:
            try:
                return self.source.fetch_page(
                    resource, token=record.access_token, page=page, page_size=page_size
                )
            except TransientUpstreamError:
                attempt += 1
                if attempt > self.max_retries:
                    raise
                self.sleep_fn(0.01 * (2 ** (attempt - 1)))

    def fetch_all(
        self, resource: str, *, page_size: int = 2, start_page: int = 1
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        collected: list[dict[str, Any]] = []
        current_page = start_page
        pages_fetched = 0
        next_cursor: str | None = None
        while pages_fetched < self.max_pages:
            resp = self.fetch_page_resilient(resource, page=current_page, page_size=page_size)
            collected.extend(resp["items"])
            pages_fetched += 1
            next_cursor = resp["next_cursor"]
            if not resp["has_more"]:
                break
            current_page += 1
            if self.request_interval_ms > 0:
                self.sleep_fn(self.request_interval_ms / 1000.0)
        return collected, {
            "resource": resource,
            "pages_fetched": pages_fetched,
            "truncated_by_max_pages": next_cursor is not None,
            "next_cursor": next_cursor,
        }

    def export_standard_package(self, tenant_id: str) -> StandardPackage:
        tables: dict[str, list[dict[str, Any]]] = {}
        for res in (
            "customers",
            "products",
            "warehouses",
            "sales_orders",
            "sales_order_lines",
            "inventory_snapshots",
        ):
            rows, _ = self.fetch_all(res, page_size=2)
            tables[res] = rows
        digest = hashlib.sha256(
            json.dumps(tables, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        return StandardPackage(
            tenant_id=tenant_id,
            batch_hash=digest,
            data_cutoff_at=datetime.now(timezone.utc).isoformat(),
            exporter_name=self.connector_id,
            tables=tables,
            source_system=self.connector_id,
        )


def login_local_demo_connector(
    *,
    instance_dir: Path,
    account: str,
    connector_id: str = DEFAULT_DEMO_CONNECTOR_ID,
    token_store_dir: str = "token_cache",
    ttl_seconds: int = 3600,
    simulate_captcha: bool = False,
    password_provider: Callable[[str], str] = prompt_password_native_or_terminal,
    source: SyntheticLocalErpSource | None = None,
) -> dict[str, Any]:
    """带外交互登录：仅在内存换取令牌并写入 token_cache，返回脱敏状态。"""
    src = source or SyntheticLocalErpSource(simulate_captcha=simulate_captcha)
    secret_password = password_provider("请输入本机源系统登录密码（仅驻内存，不落盘）: ")
    try:
        record = src.exchange_password_for_token(
            account,
            secret_password,
            connector_id=connector_id,
            ttl_seconds=ttl_seconds,
        )
    finally:
        secret_password = ""
    store = TokenStore(instance_dir, subdir=token_store_dir)
    saved_path = store.save(record)
    status = store.status(connector_id)
    status["token_file"] = str(saved_path)
    return status


def _default_demo_manifest(connector_id: str = DEFAULT_DEMO_CONNECTOR_ID) -> ConnectorManifest:
    from shangmao.config import template_dir

    candidate = template_dir() / "connectors" / connector_id / "manifest.yaml"
    if candidate.is_file():
        return load_manifest(candidate)
    return ConnectorManifest.model_validate(
        {
            "schema_version": "1.0",
            "connector_id": connector_id,
            "system_code": connector_id,
            "display_name": "本机自助只读 MCP 参考样板",
            "version": "1.0.0",
            "route": "E",
            "mode": "local_mcp",
            "read_only": True,
            "capabilities": [
                "connector.mcp.local",
                "connector.dry_run",
                "connector.contract_report",
            ],
            "entrypoint": {
                "module": "shangmao.connectors.local_mcp_demo",
                "transport": "stdio",
                "tools": [
                    "token_status",
                    "query_customers",
                    "query_products",
                    "query_sales_orders",
                    "query_inventory",
                    "export_standard_package",
                ],
            },
            "outputs": [
                {
                    "table": "customers",
                    "stage": "L1",
                    "grain": "master",
                    "required": True,
                    "amount_unit": "none",
                },
                {
                    "table": "products",
                    "stage": "L1",
                    "grain": "master",
                    "required": True,
                    "amount_unit": "none",
                },
                {
                    "table": "warehouses",
                    "stage": "L1",
                    "grain": "master",
                    "required": True,
                    "amount_unit": "none",
                },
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
                    "amount_unit_verified": True,
                    "amount_unit_evidence": "纯合成只读演练数据源，金额固定为人民币元",
                },
                {
                    "table": "inventory_snapshots",
                    "stage": "L1",
                    "grain": "snapshot",
                    "required": True,
                    "amount_unit": "none",
                },
            ],
        }
    )


def create_demo_mcp_server(
    instance_dir: Path,
    *,
    connector_id: str = DEFAULT_DEMO_CONNECTOR_ID,
    source: SyntheticLocalErpSource | None = None,
    manifest: ConnectorManifest | None = None,
) -> MCPServer:
    """构建路线 E 本机自助只读 MCPServer（仅只读查询与导出，零密码参数）。"""
    resolved_manifest = manifest or _default_demo_manifest(connector_id)
    store = TokenStore(instance_dir, subdir=resolved_manifest.security.token_store_dir)
    src = source or SyntheticLocalErpSource()
    client = LocalDemoReadonlyClient(
        source=src,
        token_store=store,
        connector_id=connector_id,
        max_pages=resolved_manifest.security.max_pages,
        request_interval_ms=resolved_manifest.security.request_interval_ms,
    )
    server = MCPServer(f"shangmao-{connector_id}")

    @server.tool()
    def token_status() -> dict[str, Any]:
        """检查本机连接器令牌有效期（仅返回脱敏状态，缺令牌时提示在本机终端登录）。"""
        st = store.status(connector_id)
        if not st["valid"]:
            st["action_hint"] = f"请在本机终端运行 `smb connectors login {connector_id}` 完成登录"
        return st

    @server.tool()
    def query_customers(page: int = 1, page_size: int = 20) -> dict[str, Any]:
        """分页只读查询客户档案。"""
        return client.fetch_page_resilient("customers", page=page, page_size=page_size)

    @server.tool()
    def query_products(page: int = 1, page_size: int = 20) -> dict[str, Any]:
        """分页只读查询商品档案。"""
        return client.fetch_page_resilient("products", page=page, page_size=page_size)

    @server.tool()
    def query_sales_orders(page: int = 1, page_size: int = 20) -> dict[str, Any]:
        """分页只读查询销售订单头。"""
        return client.fetch_page_resilient("sales_orders", page=page, page_size=page_size)

    @server.tool()
    def query_inventory(page: int = 1, page_size: int = 20) -> dict[str, Any]:
        """分页只读查询库存快照。"""
        return client.fetch_page_resilient("inventory_snapshots", page=page, page_size=page_size)

    @server.tool()
    def export_standard_package(
        tenant_id: str,
        dry_run: bool = True,
        include_unconfirmed_sku: bool = False,
    ) -> dict[str, Any]:
        """将本机只读数据导出为商贸Bot StandardPackage 并产出标准契约报告（不直接写库）。"""
        src.include_unconfirmed_sku = include_unconfirmed_sku
        pkg = client.export_standard_package(tenant_id)
        report: ContractReport = evaluate_contract(
            pkg, manifest=resolved_manifest, tenant_id=tenant_id, dry_run=dry_run
        )
        return {
            "contract_report": report.to_dict(),
            "package_summary": {
                "tenant_id": pkg.tenant_id,
                "batch_hash": pkg.batch_hash,
                "source_system": pkg.source_system,
                "table_counts": {k: len(v) for k, v in pkg.tables.items()},
            },
        }

    return server


def run_stdio_server(instance_dir: Path, connector_id: str = DEFAULT_DEMO_CONNECTOR_ID) -> None:
    """以 stdio 方式启动本机只读 MCP 服务。"""
    server = create_demo_mcp_server(instance_dir, connector_id=connector_id)
    server.run(transport="stdio")
