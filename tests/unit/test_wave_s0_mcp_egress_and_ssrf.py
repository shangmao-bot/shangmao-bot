"""Wave S0 任务组 B 回归：MCP 零外传 Fail-Closed 门禁（B1）与云端大脑地址防 SSRF/明文传输（B2）。

B1：SMB_ZERO_EGRESS 全局开关、customers/ 与 tenants/ 两套租户目录的 pure_on_premise 锁、
锁文件损坏/缺失/篡改一律 Fail-Closed、MCP 21 个工具在打开数据库前统一拦截且绝不泄露经营数据与金额、
未锁定租户正常放行，以及经 create_shangmao_mcp_server 协议层（streamable-http + Bearer）的拦截验证。
B2：validate_cloud_base_url 生产默认强校验（https、禁凭据、禁查询串、禁本机/内网/云元数据、
禁非标准 IP 写法、DNS 解析 Fail-Closed）、测试模式显式放行，以及激活接口、客户端、落库三处接入。

全部使用合成数据与 monkeypatch 的假令牌，不依赖任何生产账号；仅文件末尾两组用例需要本地测试库。
"""

from __future__ import annotations

import asyncio
import json
import shutil
import socket
from collections.abc import Callable
from pathlib import Path
from types import FunctionType
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from sqlalchemy import text
from sqlalchemy.orm import Session

import shangmao.mcp_server.server as mcp_server_module
import shangmao.mcp_server.tools as mcp_tools_module
from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.auth.rate_limit import get_login_rate_limiter
from shangmao.auth.service import create_user_account
from shangmao.auth.sessions import AuthenticatedSession
from shangmao.mcp_server.server import create_shangmao_mcp_server
from shangmao.mcp_server.tools import ShangmaoMcpToolset, ZeroEgressBlockedError
from shangmao.remote_brain import (
    RemoteBrainClient,
    RemoteBrainCredentials,
    RemoteBrainOfflineError,
    RemoteBrainUrlError,
    save_remote_brain_config,
    validate_cloud_base_url,
)
from shangmao.remote_brain.client import is_zero_egress_locked
from shangmao.v2_config import CompiledConfig, ConfigCandidate, compile_config, write_lock_file
from tests.contract.test_v21_wo10_mcp_server_and_tokens_contract import (
    _cleanup_wo10_tenant,
    _lookup_viewer_or_raise,
    _seed_wo10_business_data,
)

pytestmark = pytest.mark.unit

_TENANT = "t-wave-s0"
_PURE_LOCAL = "pure_on_premise_template_only"
_MASKED_EGRESS = "local_db_masked_domestic_api"
_DEDICATED_EGRESS = "dedicated_cloud_masked_domestic_api"
_BLOCK_PREFIX = "ZERO_EGRESS_BLOCKED: 企业已启用零外传/纯本地模板模式，MCP 禁止输出经营数据与金额"
_RPC_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
_CSRF = {"X-SMB-CSRF": "1"}

# MCP 21 个工具及其合法最小入参：全部用合法入参，确保拦截发生在工具函数体而非参数校验层
_TOOLS: dict[str, dict[str, Any]] = {
    "get_company_overview": {"period_start": "2026-06-01", "period_end": "2026-07-01"},
    "get_weekly_trend": {"period_start": "2026-06-01", "period_end": "2026-07-01"},
    "get_gross_margin_waterfall": {"baseline_period": "2026-05", "current_period": "2026-06"},
    "get_top_products_and_customers": {"period_start": "2026-06-01", "period_end": "2026-07-01"},
    "get_inventory_and_expiry_alerts": {"as_of_date": "2026-06-15"},
    "get_safety_floor_and_dirty_check": {"as_of_date": "2026-06-15"},
    "get_today_actions": {"as_of_date": "2026-06-15"},
    "list_and_query_custom_boards": {},
    "get_cockpit_links": {},
    "run_growth_meta_diagnosis": {"query": "老店最近为什么不拿货了"},
    "get_working_capital_and_aging": {"as_of_date": "2026-06-15", "unit_dim": "store"},
    "search_entities": {"query": "冰红茶"},
    "get_returns_analysis": {"period_start": "2026-06-01", "period_end": "2026-07-01"},
    "get_profit_and_loss_ranking": {
        "period_start": "2026-06-01",
        "period_end": "2026-07-01",
    },
    "get_ar_and_fee_summary": {"period_start": "2026-06-01", "period_end": "2026-07-01"},
    "get_sales_rep_performance": {
        "period_start": "2026-06-01",
        "period_end": "2026-07-01",
    },
    "compare_periods_or_entities": {
        "mode": "period_mom",
        "period_start": "2026-06-01",
        "period_end": "2026-07-01",
    },
    "get_data_completeness_audit": {
        "period_start": "2026-06-01",
        "period_end": "2026-07-01",
    },
    "get_distill_insights": {
        "period_start": "2026-06-01",
        "period_end": "2026-07-01",
    },
    "get_target_and_rebate_progress": {
        "period_start": "2026-06-01",
        "period_end": "2026-07-01",
    },
    "get_roi_analysis": {"analysis_scope": "general_financial"},
}
# 合成经营数据里的店名、品名与金额，任何拦截输出中都不得出现
_SECRET_MARKERS = (
    "桥东超市",
    "桥西便利",
    "冰红茶500ml",
    "150000",
    "50000",
    "gross_sales_cents",
    "Traceback (most recent call last)",
    "site-packages",
)


# ── 公共夹具与工具 ───────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _clean_egress_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """清掉开发机可能残留的两个开关，保证每条用例都从生产默认模式起步。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    monkeypatch.delenv("SMB_ALLOW_INSECURE_CLOUD_URL", raising=False)


@pytest.fixture
def forbid_db(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """把工具集的 rls_session 换成一触即炸的哨兵，证明拦截发生在打开数据库连接之前。"""
    touched: list[str] = []

    def _poison(*args: Any, **kwargs: Any) -> Any:
        touched.append(repr(args[:3]))
        raise AssertionError("ZERO_EGRESS_BLOCKED 拦截前不得打开 rls_session 数据库会话")

    monkeypatch.setattr(mcp_tools_module, "rls_session", _poison)
    return touched


class _PoisonedEngine:
    """任何属性访问立即失败，用于证明门禁拦截前绝不触碰数据库引擎。"""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(
            f"ZERO_EGRESS_BLOCKED 拦截前不得触碰数据库引擎（访问了 Engine.{name}）"
        )


class _RecordingSession:
    """记录 SQL 与参数的假 Session，用于证明非法地址在落库前即被拒绝。"""

    def __init__(self) -> None:
        self.statements: list[tuple[str, dict[str, Any]]] = []

    def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> None:
        self.statements.append((str(stmt), dict(params or {})))


def _viewer(tenant_id: str, role: str = "boss") -> ViewerContext:
    return ViewerContext(
        tenant_id=tenant_id,
        user_id="boss-1",
        role=role,
        is_demo=False,
        auth_method="api_token",
    )


def _fake_session(tenant_id: str) -> AuthenticatedSession:
    return AuthenticatedSession(
        session_id=1,
        user_pk=1,
        tenant_id=tenant_id,
        username="boss-1",
        display_name="Wave S0 老板",
        role="boss",
        sales_rep_id=None,
        kind="api_token",
        read_only=True,
        must_change_password=False,
    )


def _compile_lock(tenant_id: str, mode: str) -> CompiledConfig:
    return compile_config(
        tenant_id,
        [
            ConfigCandidate(
                "security.deployment_mode",
                mode,
                "L1_security_and_safety_floor",
                "wave_s0",
                signoff_owner="老板",
                evidence_ref="EV-WAVE-S0",
            )
        ],
        available_evidence_refs={"EV-WAVE-S0"},
        allowed_signoff_owners={"老板"},
    )


def _write_lock(config_root: Path, parent: str, tenant_id: str, mode: str) -> Path:
    return write_lock_file(_compile_lock(tenant_id, mode), config_root / parent / tenant_id)


def _tamper(path: Path, original: str) -> None:
    """改动 1 个字符模拟绕过：锁文本被编辑后哈希不再匹配。"""
    raw = path.read_text(encoding="utf-8")
    assert original in raw
    path.write_text(raw.replace(original, original[:-1] + "X"), encoding="utf-8")


def _lock_via_env(monkeypatch: pytest.MonkeyPatch, root: Path, tid: str) -> None:
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")


def _lock_via_tenants_dir(monkeypatch: pytest.MonkeyPatch, root: Path, tid: str) -> None:
    _write_lock(root, "tenants", tid, _PURE_LOCAL)


def _lock_via_customers_dir(monkeypatch: pytest.MonkeyPatch, root: Path, tid: str) -> None:
    _write_lock(root, "customers", tid, _PURE_LOCAL)


def _lock_via_tampered_lock(monkeypatch: pytest.MonkeyPatch, root: Path, tid: str) -> None:
    _tamper(_write_lock(root, "customers", tid, _MASKED_EGRESS), _MASKED_EGRESS)


def _lock_via_missing_lock(monkeypatch: pytest.MonkeyPatch, root: Path, tid: str) -> None:
    (root / "tenants" / tid).mkdir(parents=True)


# 各类零外传锁定场景的布置函数，参数为 (monkeypatch, config_root, tenant_id)
_LOCK_TRIGGERS: dict[str, Callable[[pytest.MonkeyPatch, Path, str], None]] = {
    "env_flag": _lock_via_env,
    "tenants_dir": _lock_via_tenants_dir,
    "customers_dir": _lock_via_customers_dir,
    "tampered_lock": _lock_via_tampered_lock,
    "missing_lock": _lock_via_missing_lock,
}


def _reset_locks(config_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shutil.rmtree(config_root / "customers", ignore_errors=True)
    shutil.rmtree(config_root / "tenants", ignore_errors=True)
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)


def _build_http_mcp(
    config_dir: Path,
    engine: Any = None,
    *,
    enable_http_auth: bool = True,
    stdio_token: str | None = None,
) -> tuple[Any, Any]:
    server = create_shangmao_mcp_server(
        enable_http_auth=enable_http_auth,
        resource_server_url="http://127.0.0.1:8100/mcp",
        config_dir=config_dir,
        engine=engine,
        stdio_token=stdio_token,
    )
    app = server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        host="127.0.0.1",
    )
    return server, app


def _rpc_call(
    client: TestClient, token: str, name: str, arguments: dict[str, Any], req_id: int
) -> dict[str, Any]:
    headers = dict(_RPC_HEADERS)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    resp = client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _rpc_text(payload: dict[str, Any]) -> str:
    return "".join(str(block.get("text", "")) for block in payload["result"]["content"])


def _assert_no_secrets(text_out: str) -> None:
    for marker in _SECRET_MARKERS:
        assert marker not in text_out, f"拦截输出疑似泄露经营数据或堆栈：{marker}"


def _forbid_getaddrinfo(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("该路径不应触发 DNS 解析")


def _fake_getaddrinfo(*ips: str) -> Callable[..., list[tuple[Any, ...]]]:
    def _resolve(host: str, port: int, *args: Any, **kwargs: Any) -> list[tuple[Any, ...]]:
        return [
            (
                socket.AF_INET6 if ":" in ip else socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                (ip, port),
            )
            for ip in ips
        ]

    return _resolve


def _unresolvable(host: str, port: int, *args: Any, **kwargs: Any) -> list[tuple[Any, ...]]:
    raise socket.gaierror(socket.EAI_NONAME, "nodename nor servname provided")


# ── B1：is_zero_egress_locked 统一 Fail-Closed 门禁 ──────────────────────────


@pytest.mark.parametrize("flag", ["1", "true", "TRUE", "yes", "on", " 1 "])
def test_b1_env_flag_blocks_even_without_any_tenant_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    monkeypatch.setenv("SMB_ZERO_EGRESS", flag)
    locked, reason = is_zero_egress_locked(_TENANT, tmp_path)
    assert locked is True
    assert "SMB_ZERO_EGRESS" in reason


@pytest.mark.parametrize("flag", ["", "0", "false", "no", "off"])
def test_b1_non_truthy_env_flag_does_not_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    monkeypatch.setenv("SMB_ZERO_EGRESS", flag)
    assert is_zero_egress_locked(_TENANT, tmp_path) == (False, "")


@pytest.mark.parametrize("parent", ["customers", "tenants"])
def test_b1_pure_on_premise_lock_blocks_in_both_tenant_dirs(tmp_path: Path, parent: str) -> None:
    _write_lock(tmp_path, parent, _TENANT, _PURE_LOCAL)
    locked, reason = is_zero_egress_locked(_TENANT, tmp_path)
    assert locked is True
    assert "pure_on_premise_template_only" in reason
    assert f"{parent}/{_TENANT}" in reason


@pytest.mark.parametrize("parent", ["customers", "tenants"])
@pytest.mark.parametrize("corruption", ["tampered", "garbage", "empty", "tenant_mismatch"])
def test_b1_corrupted_lock_fails_closed(tmp_path: Path, parent: str, corruption: str) -> None:
    tenant_dir = tmp_path / parent / _TENANT
    lock_path = _write_lock(tmp_path, parent, _TENANT, _PURE_LOCAL)
    if corruption == "tampered":
        _tamper(lock_path, _PURE_LOCAL)
    elif corruption == "garbage":
        lock_path.write_text("tenant_id: [unclosed\n  ::: \x00\n", encoding="utf-8")
    elif corruption == "empty":
        lock_path.write_text("", encoding="utf-8")
    else:
        write_lock_file(_compile_lock("t-other-tenant", _MASKED_EGRESS), tenant_dir)
    locked, reason = is_zero_egress_locked(_TENANT, tmp_path)
    assert locked is True
    assert "Fail-Closed" in reason


@pytest.mark.parametrize("parent", ["customers", "tenants"])
def test_b1_tampered_egress_permitted_lock_fails_closed(tmp_path: Path, parent: str) -> None:
    """手工编辑合法锁文本（改后再想借放行模式出网）的绕过尝试：哈希失配后必须按锁定处理。"""
    lock_path = _write_lock(tmp_path, parent, _TENANT, _MASKED_EGRESS)
    assert is_zero_egress_locked(_TENANT, tmp_path) == (False, "")
    _tamper(lock_path, _MASKED_EGRESS)
    locked, reason = is_zero_egress_locked(_TENANT, tmp_path)
    assert locked is True
    assert "Fail-Closed" in reason


def test_b1_missing_lock_dangling_symlink_and_stray_file_fail_closed(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    tenant_path = tmp_path / "customers" / _TENANT

    tenant_path.mkdir(parents=True)
    locked, reason = is_zero_egress_locked(_TENANT, tmp_path)
    assert locked is True
    assert "策略锁文件缺失" in reason

    shutil.rmtree(tenant_path)
    tenant_path.symlink_to(tmp_path / "nowhere")
    assert is_zero_egress_locked(_TENANT, tmp_path)[0] is True

    tenant_path.unlink()
    tenant_path.write_text("not a dir", encoding="utf-8")
    assert is_zero_egress_locked(_TENANT, tmp_path)[0] is True

    outside = tmp_path_factory.mktemp("wave_s0_outside")
    _write_lock(outside, "customers", _TENANT, _MASKED_EGRESS)
    tenant_path.unlink()
    tenant_path.symlink_to(outside / "customers" / _TENANT)
    locked, reason = is_zero_egress_locked(_TENANT, tmp_path)
    assert locked is True
    assert "Fail-Closed" in reason


def test_b1_signed_off_lock_and_absent_dir_allow(tmp_path: Path) -> None:
    assert is_zero_egress_locked(_TENANT, tmp_path) == (False, "")

    for mode in (_MASKED_EGRESS, _DEDICATED_EGRESS):
        _write_lock(tmp_path, "customers", _TENANT, mode)
        assert is_zero_egress_locked(_TENANT, tmp_path) == (False, "")

    _write_lock(tmp_path, "tenants", _TENANT, _PURE_LOCAL)
    assert is_zero_egress_locked(_TENANT, tmp_path)[0] is True


def test_b1_default_config_dir_used_when_not_passed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SHANGMAO_HOME", str(tmp_path))
    assert is_zero_egress_locked(_TENANT) == (False, "")
    _write_lock(tmp_path, "tenants", _TENANT, _PURE_LOCAL)
    assert is_zero_egress_locked(_TENANT)[0] is True


# ── B1：MCP 工具集 21 个工具在打开数据库前统一拦截 ────────────────────────────


def test_b1_regression_enumerates_every_public_toolset_method() -> None:
    public_methods = {
        name
        for name, member in vars(ShangmaoMcpToolset).items()
        if isinstance(member, FunctionType) and not name.startswith("_")
    }
    assert public_methods == set(_TOOLS)
    assert set(_TOOLS) == set(mcp_tools_module.ALL_MCP_TOOL_NAMES)


def test_b1_authentication_precedes_zero_egress_gate(tmp_path: Path) -> None:
    _write_lock(tmp_path, "tenants", _TENANT, _PURE_LOCAL)

    def _revoked() -> ViewerContext:
        raise PermissionError("401: API 令牌已吊销、过期或对应账号已停用")

    toolset = ShangmaoMcpToolset(_revoked, config_dir=tmp_path, engine=_PoisonedEngine())
    with pytest.raises(PermissionError, match="401") as exc_info:
        toolset.get_company_overview()
    assert "ZERO_EGRESS_BLOCKED" not in str(exc_info.value)


@pytest.mark.parametrize("trigger", sorted(_LOCK_TRIGGERS))
def test_b1_all_21_tools_blocked_before_touching_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    forbid_db: list[str],
    trigger: str,
) -> None:
    _LOCK_TRIGGERS[trigger](monkeypatch, tmp_path, _TENANT)
    toolset = ShangmaoMcpToolset(
        lambda: _viewer(_TENANT), config_dir=tmp_path, engine=_PoisonedEngine()
    )
    for name, arguments in _TOOLS.items():
        with pytest.raises(PermissionError, match=r"^ZERO_EGRESS_BLOCKED: ") as exc_info:
            getattr(toolset, name)(**arguments)
        assert isinstance(exc_info.value, ZeroEgressBlockedError)
        assert str(exc_info.value).startswith(_BLOCK_PREFIX)
        _assert_no_secrets(str(exc_info.value))
    assert forbid_db == []


def test_b1_signed_off_tenant_passes_gate_and_gets_normal_result(tmp_path: Path) -> None:
    _write_lock(tmp_path, "customers", _TENANT, _MASKED_EGRESS)
    toolset = ShangmaoMcpToolset(
        lambda: _viewer(_TENANT), config_dir=tmp_path, engine=_PoisonedEngine()
    )
    links = toolset.get_cockpit_links()
    assert links["viewer"]["read_only"] is True
    assert links["links"]["pc_cockpit_url"].endswith("/cockpit")
    toolset._assert_zero_egress_allowed(_viewer(_TENANT))


@pytest.mark.parametrize("trigger", sorted(_LOCK_TRIGGERS))
def test_b1_mcp_protocol_blocks_all_tools_with_zero_egress_blocked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    forbid_db: list[str],
    trigger: str,
) -> None:
    _LOCK_TRIGGERS[trigger](monkeypatch, tmp_path, _TENANT)
    monkeypatch.setattr(
        mcp_server_module, "lookup_api_token", lambda *args, **kwargs: _fake_session(_TENANT)
    )
    server, app = _build_http_mcp(tmp_path, engine=_PoisonedEngine())
    assert {t.name for t in asyncio.run(server.list_tools())} == set(_TOOLS)

    with TestClient(app, base_url="http://127.0.0.1:8100") as client:
        for req_id, (name, arguments) in enumerate(_TOOLS.items(), start=1):
            payload = _rpc_call(client, "smb_pat_wave_s0_fake_token", name, arguments, req_id)
            assert payload["result"]["isError"] is True
            text_out = _rpc_text(payload)
            assert text_out.startswith(f"Error executing tool {name}: {_BLOCK_PREFIX}")
            assert "structuredContent" not in payload["result"]
            _assert_no_secrets(text_out)
        assert forbid_db == []

        unauth = client.post(
            "/mcp",
            headers=dict(_RPC_HEADERS),
            json={
                "jsonrpc": "2.0",
                "id": 999,
                "method": "tools/call",
                "params": {"name": "get_company_overview", "arguments": {}},
            },
        )
        assert unauth.status_code == 401
        assert "ZERO_EGRESS_BLOCKED" not in unauth.text


def test_b1_mcp_protocol_lets_signed_off_tenant_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_lock(tmp_path, "customers", _TENANT, _MASKED_EGRESS)
    monkeypatch.setattr(
        mcp_server_module, "lookup_api_token", lambda *args, **kwargs: _fake_session(_TENANT)
    )
    _, app = _build_http_mcp(tmp_path, engine=_PoisonedEngine())
    rpc_headers = {**_RPC_HEADERS, "Authorization": "Bearer smb_pat_wave_s0_fake_token"}
    with TestClient(app, base_url="http://127.0.0.1:8100") as client:
        payload = _rpc_call(client, "smb_pat_wave_s0_fake_token", "get_cockpit_links", {}, 1)
        initialized = client.post(
            "/mcp",
            headers=rpc_headers,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "wave-s0", "version": "1"},
                },
            },
        )
    assert payload["result"].get("isError") is not True
    assert json.loads(_rpc_text(payload))["links"]["pc_cockpit_url"].endswith("/cockpit")
    assert "ZERO_EGRESS_BLOCKED" in initialized.json()["result"]["instructions"]


def test_b1_call_tool_surfaces_zero_egress_as_tool_error_not_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """直接走 MCPServer.call_tool（stdio 鉴权路径）：拦截必须是带错误码的 ToolError，
    而不是被 SDK 当成崩溃、只回传通用文案的 UnexpectedToolError。"""
    _write_lock(tmp_path, "tenants", _TENANT, _PURE_LOCAL)
    monkeypatch.setattr(
        mcp_server_module, "lookup_api_token", lambda *args, **kwargs: _fake_session(_TENANT)
    )
    server, _ = _build_http_mcp(
        tmp_path,
        engine=_PoisonedEngine(),
        enable_http_auth=False,
        stdio_token="smb_pat_wave_s0_stdio_token",
    )

    async def _call_each() -> None:
        for name, arguments in _TOOLS.items():
            with pytest.raises(ToolError, match="ZERO_EGRESS_BLOCKED") as exc_info:
                await server.call_tool(name, arguments)
            assert not isinstance(exc_info.value, UnexpectedToolError)

    asyncio.run(_call_each())


# ── B2：validate_cloud_base_url 生产默认强校验 ────────────────────────────────


_UNSAFE_URLS = [
    "http://brain.example.com",
    "http://127.0.0.1",
    "https://127.0.0.1",
    "https://localhost",
    "https://10.0.0.1",
    "https://172.16.0.1",
    "https://192.168.1.1",
    "https://169.254.169.254",
    "https://[::1]",
    "https://[::ffff:127.0.0.1]",
    "https://user:pass@api.example.com",
    "https://api.example.com?token=abc",
    "https://api.example.com#frag",
    "file:///etc/passwd",
    "ftp://brain.example.com",
    "javascript:alert(1)",
    "https://",
    "https://brain.example.com:0",
    "https://brain.example.com:99999",
    "https://brain.example.com:abc",
    "https://foo.localhost",
    "https://svc.internal",
    "https://printer.local",
    "https://metadata.google.internal",
    "https://intranet",
    "https://0.0.0.0",
    "https://[::]",
    "https://[fe80::1]",
    "https://[fc00::1]",
    "https://100.64.0.1",
    "https://0177.0.0.1",
    "https://127.1",
    "https://2130706433",
    "https://0x7f.0.0.1",
    "https://[2002:a00:1::]",
    "https://[64:ff9b::a00:5]",
    "https://224.0.0.1",
    "https://240.0.0.1",
    "https://198.18.0.1",
    "https://brain..example.com",
    "https://-brain.example.com",
    "https://brain_example.com",
    "https://brain example.com",
    "https://[bad",
    "https://大脑.example.com",
    "https://brain.example.com.",
    "https://metadata",
    "https://instance-data",
    "https://x.home.arpa",
    "https://[fec0::1]",
    "https://192.0.2.1",
    "https://255.255.255.255",
    "brain.example.com",
    "//brain.example.com",
    "https:/brain.example.com",
    "https://brain.example.com\\@127.0.0.1",
    "https://[::ffff:169.254.169.254]",
    "https://user@api.example.com",
    "",
    "   ",
]


@pytest.mark.parametrize("url", _UNSAFE_URLS)
def test_b2_cloud_url_rejects_unsafe_targets_in_prod_mode(url: str) -> None:
    with pytest.raises(RemoteBrainUrlError) as exc_info:
        validate_cloud_base_url(url)
    assert "云端智脑" in str(exc_info.value)


def test_b2_cloud_url_accepts_public_https_and_normalizes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", _forbid_getaddrinfo)
    accepted = {
        "https://brain.example.com": "https://brain.example.com",
        "  https://brain.example.com/  ": "https://brain.example.com",
        "https://brain.example.com///": "https://brain.example.com",
        "https://brain.example.com:8443/prefix/": "https://brain.example.com:8443/prefix",
        "https://api.example.com/v1": "https://api.example.com/v1",
        "https://1.1.1.1": "https://1.1.1.1",
        "https://[2606:4700:4700::1111]": "https://[2606:4700:4700::1111]",
        "HTTPS://Brain.Example.com": "HTTPS://Brain.Example.com",
        # 静态校验不做 DNS，mock http_client 联调用的 .invalid 域名不受影响
        "https://brain.example.invalid": "https://brain.example.invalid",
    }
    for raw, expected in accepted.items():
        assert validate_cloud_base_url(raw) == expected, raw


def test_b2_cloud_url_dns_resolution_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    url = "https://brain.example.com"

    for public in ("93.184.216.34", "93.184.216.34 2606:4700::1", "64:ff9b::5db8:d822"):
        monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo(*public.split(" ")))
        assert validate_cloud_base_url(url, resolve_dns=True) == url

    for private in (
        "10.1.2.3",
        "::1",
        "fe80::1",
        "169.254.169.254",
        "64:ff9b::a00:5",
        "198.18.0.5",
    ):
        monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo(private))
        with pytest.raises(RemoteBrainUrlError, match="解析到本机"):
            validate_cloud_base_url(url, resolve_dns=True)

    # 公网与内网混合结果同样拒绝
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo("93.184.216.34", "10.1.2.3"))
    with pytest.raises(RemoteBrainUrlError, match="解析到本机"):
        validate_cloud_base_url(url, resolve_dns=True)

    monkeypatch.setattr(socket, "getaddrinfo", _unresolvable)
    with pytest.raises(RemoteBrainUrlError, match="无法解析"):
        validate_cloud_base_url(url, resolve_dns=True)

    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [])
    with pytest.raises(RemoteBrainUrlError, match="未解析到任何地址"):
        validate_cloud_base_url(url, resolve_dns=True)

    # 未开启 DNS 校验时绝不触发解析；IP 字面量即使开启也不做解析
    monkeypatch.setattr(socket, "getaddrinfo", _forbid_getaddrinfo)
    assert validate_cloud_base_url(url) == url
    assert validate_cloud_base_url("https://8.8.8.8", resolve_dns=True) == "https://8.8.8.8"


def test_b2_cloud_url_insecure_dev_requires_explicit_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loopback = "http://127.0.0.1:9"
    with pytest.raises(RemoteBrainUrlError):
        validate_cloud_base_url(loopback, allow_insecure_dev=False)
    assert validate_cloud_base_url(loopback, allow_insecure_dev=True) == loopback

    monkeypatch.setenv("SMB_ALLOW_INSECURE_CLOUD_URL", "0")
    with pytest.raises(RemoteBrainUrlError):
        validate_cloud_base_url(loopback)

    for flag in ("1", "true", "yes", "on"):
        monkeypatch.setenv("SMB_ALLOW_INSECURE_CLOUD_URL", flag)
        for local_url in (
            "http://localhost:8000",
            "http://192.168.1.5",
            "http://10.0.0.1",
            "http://[::1]:8000",
            "http://brain.internal",
            "https://brain.example.com",
        ):
            assert validate_cloud_base_url(local_url) == local_url

    monkeypatch.setenv("SMB_ALLOW_INSECURE_CLOUD_URL", "1")
    for url in (
        "https://169.254.169.254",
        "http://[fe80::1]",
        "http://[::ffff:169.254.169.254]",
        "http://brain.example.com\\@10.0.0.1",
        "http://user:pw@127.0.0.1",
        "http://127.0.0.1:9?x=1",
        "http://127.0.0.1:9#f",
        "ftp://127.0.0.1",
        "file:///etc/passwd",
        "http://127.1",
        "http://2130706433",
        "https://metadata.google.internal",
        "http://metadata",
    ):
        with pytest.raises(RemoteBrainUrlError):
            validate_cloud_base_url(url)


# ── B2：客户端、激活接口与落库三处接入 ──────────────────────────────────────


def _credentials(base_url: str, key_path: Path) -> RemoteBrainCredentials:
    return RemoteBrainCredentials(
        base_url=base_url, instance_id="inst_0000000000000001", key_path=key_path
    )


def test_b2_client_refuses_unsafe_url_before_any_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key_path = tmp_path / "rb.key"
    seen: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.method} {request.url}")
        return httpx.Response(
            200, json={"engine_version": "cloud-1.0", "instance_id": "inst_wave_s0_000001"}
        )

    mock_http = httpx.Client(transport=httpx.MockTransport(_handler))

    def _client(base_url: str) -> RemoteBrainClient:
        return RemoteBrainClient(
            tenant_id=_TENANT,
            config_dir=tmp_path,
            credentials=_credentials(base_url, key_path),
            http_client=mock_http,
        )

    # 明文 http / 内网 / 携带凭据：在任何出网与密钥落盘之前即被拒绝
    for base_url, hint in (
        ("http://127.0.0.1:9", "必须使用 https"),
        ("https://10.0.0.1", "本机、内网"),
        ("https://user:pass@brain.example.com", "用户名或密码"),
    ):
        with pytest.raises(RemoteBrainOfflineError, match=hint):
            _client(base_url).get_capabilities()
        with pytest.raises(RemoteBrainOfflineError, match=hint):
            _client(base_url).activate(
                base_url=base_url, activation_code="WAVE-S0-CODE-0001", key_path=key_path
            )
    assert seen == []
    assert not key_path.exists()

    # 注入 http_client 的 mock 联调不强制 DNS：.invalid 域名照常进入 mock 传输层
    monkeypatch.setattr(socket, "getaddrinfo", _forbid_getaddrinfo)
    assert _client("https://brain.example.invalid").get_capabilities() == {
        "engine_version": "cloud-1.0",
        "instance_id": "inst_wave_s0_000001",
    }
    activated = _client("").activate(
        base_url="https://brain.example.invalid/",
        activation_code="WAVE-S0-CODE-0001",
        key_path=key_path,
    )
    assert activated["instance_id"] == "inst_wave_s0_000001"
    assert (key_path.stat().st_mode & 0o777) == 0o600
    assert seen == [
        "GET https://brain.example.invalid/v1/brain/capabilities",
        "POST https://brain.example.invalid/v1/auth/activate",
    ]
    mock_http.close()


def test_b2_client_real_network_path_resolves_dns_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key_path = tmp_path / "rb.key"
    requested: list[str] = []

    class _FakeHttpClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> _FakeHttpClient:
            return self

        def __exit__(self, *exc: Any) -> None:
            return None

        def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
            requested.append(url)
            return httpx.Response(200, json={"engine_version": "cloud-1.0"})

    def _connect_must_not_happen(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("地址校验通过前不得建立真实 HTTP 连接")

    def _client(base_url: str) -> RemoteBrainClient:
        return RemoteBrainClient(
            tenant_id=_TENANT, config_dir=tmp_path, credentials=_credentials(base_url, key_path)
        )

    monkeypatch.setattr(httpx, "Client", _connect_must_not_happen)
    for base_url in (
        "http://brain.example.com",
        "https://127.0.0.1",
        "https://169.254.169.254",
        "https://user:pw@brain.example.com",
    ):
        with pytest.raises(RemoteBrainOfflineError):
            _client(base_url).get_capabilities()

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo("10.1.2.3"))
    with pytest.raises(RemoteBrainOfflineError, match="解析到本机"):
        _client("https://brain.example.com").get_capabilities()

    monkeypatch.setattr(socket, "getaddrinfo", _unresolvable)
    with pytest.raises(RemoteBrainOfflineError, match="无法解析"):
        _client("https://brain.example.com").get_capabilities()
    with pytest.raises(RemoteBrainOfflineError, match="无法解析"):
        _client("").activate(
            base_url="https://brain.example.invalid",
            activation_code="WAVE-S0-CODE-0001",
            key_path=key_path,
        )
    assert not key_path.exists()

    # 合法公网域名解析通过后才建立连接
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo("93.184.216.34"))
    monkeypatch.setattr(httpx, "Client", _FakeHttpClient)
    capabilities = _client("https://brain.example.com").get_capabilities()
    assert capabilities == {"engine_version": "cloud-1.0"}
    assert requested == ["https://brain.example.com/v1/brain/capabilities"]


def test_b2_save_remote_brain_config_validates_before_db_write() -> None:
    session = _RecordingSession()
    kwargs: dict[str, Any] = {
        "instance_id": "inst_1",
        "pubkey_fingerprint": "0" * 16,
        "key_file_ref": "/tmp/x.key",
        "is_enabled": True,
        "updated_by": "boss-1",
    }
    for bad_url in (
        "http://127.0.0.1:9",
        "https://10.0.0.1",
        "https://user:pass@brain.example.com",
    ):
        with pytest.raises(RemoteBrainUrlError):
            save_remote_brain_config(session, _TENANT, cloud_base_url=bad_url, **kwargs)
    assert session.statements == []

    save_remote_brain_config(
        session, _TENANT, cloud_base_url=" https://brain.example.com/ ", **kwargs
    )
    assert len(session.statements) == 1
    assert session.statements[0][1]["url"] == "https://brain.example.com"


# ── 以下两组用例依赖本地测试库 ────────────────────────────────────────────────


def _cleanup_remote_brain_rows(admin_engine, tenant_id: str) -> None:
    with Session(admin_engine) as session, session.begin():
        session.execute(
            text("DELETE FROM sys_remote_brain_config WHERE tenant_id = :tid"), {"tid": tenant_id}
        )


def test_b2_radar_activate_rejects_unsafe_cloud_url_and_stores_normalized_https(
    admin_engine, seed, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "StrongWaveS0Pass!2026")
    monkeypatch.setenv("SMB_LINK_SECRET", "wave_s0_link_secret_for_signed_detail_links_32b!")
    tid = f"t-wave-s0-act-{seed.tenant_id}"
    seen: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(
            200, json={"instance_id": "inst_wave_s0_000001", "engine_version": "cloud-1.0"}
        )

    def _app(role: str = "boss") -> FastAPI:
        user_id = "boss-1" if role == "boss" else "rep-1"
        return create_app(
            config_dir=tmp_path,
            local_identity=(tid, user_id, role),
            brain_http_client_factory=lambda: httpx.Client(transport=httpx.MockTransport(_handler)),
        )

    auth = ("boss-1", "StrongWaveS0Pass!2026")
    csrf = {**_CSRF, "Origin": "http://testserver"}
    activate_body = {"activation_code": "WAVE-S0-CODE-0001", "instance_label": "wave_s0_dealer"}
    try:
        client = TestClient(_app())
        for bad_url in (
            "http://127.0.0.1:9",
            "http://brain.example.com",
            "https://10.0.0.1",
            "https://169.254.169.254",
            "https://user:pass@brain.example.com",
            "https://brain.example.com?x=1",
        ):
            resp = client.post(
                "/api/workbench/radar/activate",
                auth=auth,
                headers=csrf,
                json={**activate_body, "cloud_base_url": bad_url},
            )
            assert resp.status_code in (400, 422), (bad_url, resp.status_code, resp.text)
            assert "云端智脑" in resp.json()["detail"]
        assert seen == []
        key_file = tmp_path / "keys" / f"{tid}_remote_brain_ed25519.key"
        assert not key_file.exists()
        with Session(admin_engine) as session:
            stored_count = session.execute(
                text("SELECT count(*) FROM sys_remote_brain_config WHERE tenant_id = :tid"),
                {"tid": tid},
            ).scalar_one()
        assert stored_count == 0

        ok = client.post(
            "/api/workbench/radar/activate",
            auth=auth,
            headers=csrf,
            json={**activate_body, "cloud_base_url": "  https://brain.example.com/  "},
        )
        assert ok.status_code == 200, ok.text
        assert ok.json() == {
            "ok": True,
            "instance_id": "inst_wave_s0_000001",
            "engine_version": "cloud-1.0",
        }
        assert seen == ["https://brain.example.com/v1/auth/activate"]
        with Session(admin_engine) as session:
            stored_url = session.execute(
                text("SELECT cloud_base_url FROM sys_remote_brain_config WHERE tenant_id = :tid"),
                {"tid": tid},
            ).scalar_one()
        assert stored_url == "https://brain.example.com"

        # 落库层独立兜底：绕过接口直接写库同样被拒
        with (
            Session(admin_engine) as session,
            session.begin(),
            pytest.raises(RemoteBrainUrlError),
        ):
            save_remote_brain_config(
                session,
                tid,
                cloud_base_url="http://127.0.0.1:9",
                instance_id="inst_x",
                pubkey_fingerprint="0" * 16,
                key_file_ref="/tmp/x.key",
                is_enabled=True,
                updated_by="boss-1",
            )

        # 仅显式本地联调模式才放行 http 回环地址
        monkeypatch.setenv("SMB_ALLOW_INSECURE_CLOUD_URL", "1")
        dev = client.post(
            "/api/workbench/radar/activate",
            auth=auth,
            headers=csrf,
            json={**activate_body, "cloud_base_url": "http://127.0.0.1:9"},
        )
        assert dev.status_code == 200, dev.text
        assert seen == [
            "https://brain.example.com/v1/auth/activate",
            "http://127.0.0.1:9/v1/auth/activate",
        ]

        # 业务员无论地址合法与否都无权激活
        sales_client = TestClient(_app("sales"))
        forbidden = sales_client.post(
            "/api/workbench/radar/activate",
            auth=("rep-1", "StrongWaveS0Pass!2026"),
            headers=csrf,
            json={**activate_body, "cloud_base_url": "https://brain.example.com"},
        )
        assert forbidden.status_code == 403
        assert len(seen) == 2
    finally:
        _cleanup_remote_brain_rows(admin_engine, tid)


def test_b1_real_token_mcp_tools_blocked_when_locked_and_pass_when_unlocked(
    admin_engine, seed, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    get_login_rate_limiter().reset()
    monkeypatch.setenv("SMB_ENVIRONMENT", "local")
    monkeypatch.setenv("SMB_DEMO_MODE", "0")
    tid = f"t-wave-s0-mcp-{seed.tenant_id}"
    boss_password = "BossWaveS0Pass2026!"
    try:
        _seed_wo10_business_data(admin_engine, tid)
        with Session(admin_engine) as session, session.begin():
            create_user_account(
                session,
                tenant_id=tid,
                username="bossw0",
                display_name="Wave S0 老板",
                role="boss",
                password=boss_password,
            )

        app = create_app()
        boss_client = TestClient(app)
        assert (
            boss_client.post(
                "/api/auth/login",
                headers=_CSRF,
                json={"username": "bossw0", "password": boss_password},
            ).status_code
            == 200
        )
        issued = boss_client.post(
            "/api/auth/api-tokens", headers=_CSRF, json={"label": "Wave S0 回归", "ttl_days": 1}
        )
        assert issued.status_code == 201, issued.text
        boss_raw_token = issued.json()["token"]

        # 统计工具集真正打开的 RLS 只读会话数
        opened: list[str] = []
        real_rls_session = mcp_tools_module.rls_session

        def _counting_rls_session(*args: Any, **kwargs: Any) -> Any:
            opened.append(repr(args[:3]))
            return real_rls_session(*args, **kwargs)

        monkeypatch.setattr(mcp_tools_module, "rls_session", _counting_rls_session)
        toolset = ShangmaoMcpToolset(
            lambda: _lookup_viewer_or_raise(boss_raw_token), config_dir=tmp_path
        )

        def _overview_kwargs() -> dict[str, Any]:
            return dict(_TOOLS["get_company_overview"])

        def _assert_overview_works() -> None:
            opened.clear()
            overview = toolset.get_company_overview(**_overview_kwargs())
            assert overview["data"]["kpi"]["gross_sales_cents"] == 150000
            assert len(opened) == 1

        # 未锁定：正常放行并出数；显式签认脱敏出网的合法锁同样放行
        _assert_overview_works()
        _write_lock(tmp_path, "customers", tid, _MASKED_EGRESS)
        _assert_overview_works()

        # 各类锁定场景：21 个工具全部拦截，且一次数据库会话都没有打开
        for trigger in sorted(_LOCK_TRIGGERS):
            _reset_locks(tmp_path, monkeypatch)
            _LOCK_TRIGGERS[trigger](monkeypatch, tmp_path, tid)
            opened.clear()
            for name, arguments in _TOOLS.items():
                with pytest.raises(PermissionError, match=r"^ZERO_EGRESS_BLOCKED: ") as exc_info:
                    getattr(toolset, name)(**arguments)
                assert isinstance(exc_info.value, ZeroEgressBlockedError)
                _assert_no_secrets(str(exc_info.value))
            assert opened == []

        # 协议层：真实 Bearer 令牌 + streamable-http
        _reset_locks(tmp_path, monkeypatch)
        _lock_via_tenants_dir(monkeypatch, tmp_path, tid)
        server, starlette_app = _build_http_mcp(tmp_path)
        assert {t.name for t in asyncio.run(server.list_tools())} == set(_TOOLS)
        rpc_headers = {**_RPC_HEADERS, "Authorization": f"Bearer {boss_raw_token}"}
        with TestClient(starlette_app, base_url="http://127.0.0.1:8100") as mcp_client:
            for req_id, (name, arguments) in enumerate(_TOOLS.items(), start=1):
                resp = mcp_client.post(
                    "/mcp",
                    headers=rpc_headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "method": "tools/call",
                        "params": {"name": name, "arguments": arguments},
                    },
                )
                assert resp.status_code == 200, resp.text
                payload = resp.json()
                assert payload["result"]["isError"] is True
                assert _rpc_text(payload).startswith(
                    f"Error executing tool {name}: {_BLOCK_PREFIX}"
                )
                _assert_no_secrets(resp.text)

            # 解除锁定后，同一令牌经协议层恢复正常出数
            shutil.rmtree(tmp_path / "tenants")
            payload = _rpc_call(
                mcp_client, boss_raw_token, "get_company_overview", _overview_kwargs(), 99
            )
        assert payload["result"].get("isError") is not True
        assert json.loads(_rpc_text(payload))["data"]["kpi"]["gross_sales_cents"] == 150000
    finally:
        _cleanup_wo10_tenant(admin_engine, tid)
