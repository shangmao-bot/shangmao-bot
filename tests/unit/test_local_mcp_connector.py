"""路线 E 本机自助只读 MCP 连接器与受控令牌缓存单元测试。"""

from __future__ import annotations

import asyncio
import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from shangmao.connectors.local_mcp_demo import (
    DEFAULT_DEMO_CONNECTOR_ID,
    CaptchaRequiredError,
    LocalDemoReadonlyClient,
    SyntheticLocalErpSource,
    TokenExpiredOrMissingError,
    create_demo_mcp_server,
    login_local_demo_connector,
)
from shangmao.connectors.token_store import TokenRecord, TokenStore


def test_token_store_permissions_ttl_and_forbids_password(tmp_path: Path) -> None:
    store = TokenStore(tmp_path)
    now = datetime.now(UTC)
    rec = TokenRecord(
        connector_id=DEFAULT_DEMO_CONNECTOR_ID,
        account_hint="de***r",
        access_token="smbdemo_tok_0123456789abcdef",
        issued_at=now.isoformat(),
        expires_at=(now + timedelta(seconds=300)).isoformat(),
    )
    saved = store.save(rec)
    assert saved.parent.name == "token_cache"
    if os.name != "nt":
        assert stat.S_IMODE(saved.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(saved.stat().st_mode) == 0o600

    st = store.status(DEFAULT_DEMO_CONNECTOR_ID, now=now)
    assert st["present"] is True
    assert st["valid"] is True
    assert st["expired"] is False
    assert "access_token" not in st
    assert "smbdemo_tok" not in str(st)

    expired_st = store.status(DEFAULT_DEMO_CONNECTOR_ID, now=now + timedelta(seconds=400))
    assert expired_st["valid"] is False
    assert expired_st["expired"] is True

    with pytest.raises(ValueError, match="密码类字段"):
        TokenRecord(
            connector_id=DEFAULT_DEMO_CONNECTOR_ID,
            account_hint="de***r",
            access_token="smbdemo_tok_0123456789abcdef",
            issued_at=now.isoformat(),
            expires_at=(now + timedelta(seconds=300)).isoformat(),
            extra={"login_password": "secret"},
        )


def test_login_captcha_blocked_and_resilient_pagination(tmp_path: Path) -> None:
    with pytest.raises(CaptchaRequiredError, match="验证码"):
        login_local_demo_connector(
            instance_dir=tmp_path,
            account="owner-1",
            simulate_captcha=True,
            password_provider=lambda _p: "in-memory-pass",
        )
    assert not (tmp_path / "token_cache" / f"{DEFAULT_DEMO_CONNECTOR_ID}.json").exists()

    login_status = login_local_demo_connector(
        instance_dir=tmp_path,
        account="owner-1",
        ttl_seconds=1800,
        password_provider=lambda _p: "in-memory-pass",
    )
    assert login_status["valid"] is True

    # 测试限流退避重试 + 限页上限 + 游标断点续拉
    sleep_calls: list[float] = []
    source = SyntheticLocalErpSource(transient_failures_before_ok=2)
    store = TokenStore(tmp_path)
    capped_client = LocalDemoReadonlyClient(
        source=source,
        token_store=store,
        max_pages=1,
        request_interval_ms=10,
        max_retries=3,
        sleep_fn=sleep_calls.append,
    )
    part1, meta1 = capped_client.fetch_all("sales_order_lines", page_size=2, start_page=1)
    assert len(part1) == 2
    assert meta1["truncated_by_max_pages"] is True
    assert meta1["next_cursor"] == "2"
    assert len(sleep_calls) >= 2  # 发生了退避 sleep

    part2, meta2 = capped_client.fetch_all(
        "sales_order_lines", page_size=2, start_page=int(meta1["next_cursor"])
    )
    assert len(part2) == 1
    assert meta2["truncated_by_max_pages"] is False
    assert {r["doc_no"] for r in part1 + part2} == {"000101", "000102"}


def test_mcp_server_tools_have_zero_password_params_and_enforce_token(tmp_path: Path) -> None:
    server = create_demo_mcp_server(tmp_path)

    async def _run_checks() -> None:
        tools = await server.list_tools()
        names = {t.name for t in tools}
        assert names == {
            "token_status",
            "query_customers",
            "query_products",
            "query_sales_orders",
            "query_inventory",
            "export_standard_package",
        }
        forbidden = ("password", "passwd", "pwd", "secret", "token")
        for tool in tools:
            props = (tool.input_schema or {}).get("properties", {})
            for param_name in props:
                assert not any(f in param_name.lower() for f in forbidden), (
                    f"MCP 工具 {tool.name} 违规暴露凭据参数 {param_name}"
                )

        unauth_status = await server.call_tool("token_status", {})
        assert unauth_status.structured_content is not None
        assert unauth_status.structured_content["valid"] is False
        assert "smb connectors login" in unauth_status.structured_content["action_hint"]

        with pytest.raises(ToolError, match="query_sales_orders") as exc_info:
            await server.call_tool("query_sales_orders", {"page": 1, "page_size": 10})
        assert isinstance(exc_info.value.__cause__, TokenExpiredOrMissingError)

        login_local_demo_connector(
            instance_dir=tmp_path,
            account="owner-1",
            password_provider=lambda _p: "in-memory-pass",
        )
        orders_res = await server.call_tool("query_sales_orders", {"page": 1, "page_size": 10})
        orders_data = orders_res.structured_content
        assert orders_data is not None
        assert [item["doc_no"] for item in orders_data["items"]] == ["000101", "000102"]

        pkg_res = await server.call_tool(
            "export_standard_package",
            {"tenant_id": "t-mcp-unit", "dry_run": True},
        )
        pkg_data = pkg_res.structured_content
        assert pkg_data is not None
        assert pkg_data["contract_report"]["contract_status"] == "passed"
        assert pkg_data["package_summary"]["table_counts"]["sales_orders"] == 2

    asyncio.run(_run_checks())
