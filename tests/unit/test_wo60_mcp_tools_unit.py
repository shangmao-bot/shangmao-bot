"""WO-60/63：21 工具注册、参数/权限与三态输出的轻量单测。"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy.exc import DBAPIError

import shangmao.mcp_server.tools as tools_module
from shangmao.api.cockpit_auth import ViewerContext, contains_sensitive_sales_keys
from shangmao.api.cockpit_queries import CockpitFilters
from shangmao.api.cockpit_queries_core import gp1_agg_select_sql
from shangmao.mcp_server.server import _surface_zero_egress, create_shangmao_mcp_server
from shangmao.mcp_server.tools import (
    ALL_MCP_TOOL_NAMES,
    ShangmaoMcpToolset,
    ZeroEgressBlockedError,
)

pytestmark = pytest.mark.unit

_NEW_TOOLS = {
    "search_entities",
    "get_returns_analysis",
    "get_profit_and_loss_ranking",
    "get_ar_and_fee_summary",
    "get_sales_rep_performance",
    "compare_periods_or_entities",
    "get_data_completeness_audit",
    "get_distill_insights",
    "get_target_and_rebate_progress",
    "get_roi_analysis",
}
_ALL_TOOLS = set(ALL_MCP_TOOL_NAMES)


def _viewer(role: str = "boss") -> ViewerContext:
    return ViewerContext(
        tenant_id="t-wo60-unit",
        user_id="张三" if role == "sales" else f"{role}-1",
        role=role,
        is_demo=False,
        auth_method="api_token",
        read_only_token=True,
    )


def _toolset(tmp_path: Path, role: str = "boss") -> ShangmaoMcpToolset:
    return ShangmaoMcpToolset(lambda: _viewer(role), config_dir=tmp_path)


def _filters() -> CockpitFilters:
    return CockpitFilters(
        period_start="2026-12-01",
        period_end="2026-12-19",
        as_of_date="2026-12-18",
    )


class _Envelope:
    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def model_dump(self, *, mode: str) -> dict[str, Any]:
        assert mode == "json"
        return self._data


@pytest.fixture(autouse=True)
def _allow_egress(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tools_module, "is_zero_egress_locked", lambda *_args: (False, ""))


def test_server_registers_exact_21_read_only_tools() -> None:
    server = create_shangmao_mcp_server(stdio_token="not-used-for-list", enable_http_auth=False)
    listed = asyncio.run(server.list_tools())
    assert {tool.name for tool in listed} == _ALL_TOOLS
    assert {tool.name for tool in listed} >= _NEW_TOOLS
    for tool in listed:
        for param in (tool.input_schema or {}).get("properties", {}):
            assert not any(marker in param.lower() for marker in ("password", "secret", "token"))


@pytest.mark.parametrize(
    ("method", "kwargs", "message"),
    [
        (
            "search_entities",
            {"query": "王老吉", "entity_types": ["employee"]},
            "entity_types 含非法枚举",
        ),
        ("get_returns_analysis", {"group_by": "warehouse"}, "group_by 仅支持"),
        ("get_profit_and_loss_ranking", {"sort_by": "highest_revenue"}, "sort_by 仅支持"),
        ("compare_periods_or_entities", {"mode": "sales_rep"}, "mode 仅支持"),
    ],
)
def test_new_tool_enum_validation_happens_before_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    kwargs: dict[str, Any],
    message: str,
) -> None:
    monkeypatch.setattr(
        tools_module,
        "rls_session",
        lambda *_args, **_kwargs: pytest.fail("非法枚举不得打开数据库"),
    )
    with pytest.raises(ValueError, match=message):
        getattr(_toolset(tmp_path), method)(**kwargs)


@pytest.mark.parametrize("role", ["ops", "sales"])
@pytest.mark.parametrize(
    "method", ["get_profit_and_loss_ranking", "get_ar_and_fee_summary", "get_roi_analysis"]
)
def test_finance_tools_hard_deny_non_finance_before_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    role: str,
    method: str,
) -> None:
    monkeypatch.setattr(
        tools_module,
        "rls_session",
        lambda *_args, **_kwargs: pytest.fail("403 不得打开数据库"),
    )
    with pytest.raises(PermissionError, match="403"):
        getattr(_toolset(tmp_path, role), method)()


def test_all_new_tools_zero_egress_block_before_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tools_module, "is_zero_egress_locked", lambda *_args: (True, "unit-lock"))
    monkeypatch.setattr(
        tools_module,
        "rls_session",
        lambda *_args, **_kwargs: pytest.fail("ZERO_EGRESS_BLOCKED 前不得打开数据库"),
    )
    calls: list[tuple[str, dict[str, Any]]] = [
        ("search_entities", {"query": "王老吉"}),
        ("get_returns_analysis", {}),
        ("get_profit_and_loss_ranking", {}),
        ("get_ar_and_fee_summary", {}),
        ("get_sales_rep_performance", {}),
        ("compare_periods_or_entities", {"mode": "period_mom"}),
        ("get_data_completeness_audit", {}),
        ("get_distill_insights", {}),
        ("get_target_and_rebate_progress", {}),
        ("get_roi_analysis", {"analysis_scope": "general_financial"}),
    ]
    for method, kwargs in calls:
        with pytest.raises(ZeroEgressBlockedError, match=r"^ZERO_EGRESS_BLOCKED"):
            getattr(_toolset(tmp_path), method)(**kwargs)


def test_top_products_net_sales_sort_and_slow_moving_projection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @contextmanager
    def fake_rls(*_args: Any, **_kwargs: Any):
        yield SimpleNamespace()

    monkeypatch.setattr(tools_module, "rls_session", fake_rls)
    monkeypatch.setattr(tools_module, "resolve_filters", lambda *_args, **_kwargs: _filters())
    sku_items = [
        {
            "sku": "SKU-RETURN",
            "product_name": "只退货品",
            "net_sales_cents": -300,
            "gross_sales_cents": 0,
        },
        {
            "sku": "SKU-LOW",
            "product_name": "低动销品",
            "net_sales_cents": 100,
            "gross_sales_cents": 100,
        },
        {
            "sku": "SKU-HIGH",
            "product_name": "畅销品",
            "net_sales_cents": 20000,
            "gross_sales_cents": 21000,
        },
        {
            "sku": "SKU-ZERO",
            "product_name": "滞销品",
            "net_sales_cents": 0,
            "gross_sales_cents": 0,
        },
    ]
    products_payload = {
        "data": {
            "kpi": {"return_coverage_status": "complete"},
            "sku_items": sku_items,
            "pareto": deepcopy(sku_items),
        }
    }
    original_products = deepcopy(products_payload)
    monkeypatch.setattr(
        tools_module,
        "query_products",
        lambda *_args: _Envelope(products_payload),
    )
    monkeypatch.setattr(
        tools_module,
        "query_operations",
        lambda *_args: _Envelope({"data": {}}),
    )
    result = _toolset(tmp_path).get_top_products_and_customers()
    assert result["products"] == original_products
    assert [row["sku"] for row in result["top_products_by_net_sales"]] == [
        "SKU-HIGH",
        "SKU-LOW",
        "SKU-ZERO",
        "SKU-RETURN",
    ]
    assert result["top_products_by_net_sales_total_count"] == 4
    assert result["slow_moving_products"][0]["sku"] == "SKU-RETURN"
    assert result["slow_moving_products"][0]["kind"] == "return_only"
    assert result["slow_moving_products"][1]["kind"] == "low_turnover"

    products_payload["data"]["sku_items"] = [
        {
            "sku": f"SKU-{index:02d}",
            "product_name": f"商品 {index}",
            "net_sales_cents": index,
            "gross_sales_cents": index,
        }
        for index in range(55)
    ]
    capped = _toolset(tmp_path).get_top_products_and_customers()
    assert len(capped["top_products_by_net_sales"]) == 50
    assert capped["top_products_by_net_sales_total_count"] == 55
    assert capped["top_products_by_net_sales"][0]["sku"] == "SKU-54"
    assert capped["top_products_by_net_sales"][-1]["sku"] == "SKU-05"


def test_sales_inventory_missing_expiry_is_pending_not_zero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @contextmanager
    def fake_rls(*_args: Any, **_kwargs: Any):
        yield SimpleNamespace()

    concept = SimpleNamespace(
        items=[
            {
                "sku": "SKU-1",
                "product_name": "无效期品",
                "stock_status": "overstock_risk",
                "days_of_supply": 99.0,
            }
        ],
        disclosure=SimpleNamespace(caliber_note="合成库存口径"),
    )
    monkeypatch.setattr(tools_module, "rls_session", fake_rls)
    monkeypatch.setattr(tools_module, "stock_health_alerts", lambda *_args, **_kwargs: concept)
    monkeypatch.setattr(
        tools_module,
        "_latest_inventory_coverage",
        lambda *_args, **_kwargs: {
            "total_rows": 2,
            "missing_expiry_rows": 1,
            "covered_rows": 1,
            "status": "partial",
            "note": "有 1/2 行库存未在源 ERP 维护效期，临期/过期状态标待核，严禁报 0 批。",
        },
    )
    result = _toolset(tmp_path, "sales").get_inventory_and_expiry_alerts()
    assert result["expiry_coverage"]["status"] == "partial"
    assert result["expiry_coverage"]["missing_expiry_rows"] == 1
    assert "严禁报 0 批" in result["expiry_coverage"]["note"]
    assert result["overstock_samples"][0]["sku"] == "SKU-1"
    assert contains_sensitive_sales_keys(result) == []


def test_compare_strips_all_cost_and_margin_fields_for_ops(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @contextmanager
    def fake_rls(*_args: Any, **_kwargs: Any):
        yield SimpleNamespace()

    monkeypatch.setattr(tools_module, "rls_session", fake_rls)
    monkeypatch.setattr(tools_module, "resolve_filters", lambda *_args, **_kwargs: _filters())
    toolset = _toolset(tmp_path, "ops")
    monkeypatch.setattr(
        toolset,
        "_compare_metrics",
        lambda *_args, **_kwargs: {
            **_filters().__dict__,
            "gross_sales_cents": 1000,
            "returns_cents": 100,
            "net_sales_cents": 900,
            "return_rate_pct": 10.0,
            "order_count": 1,
            "active_stores": 1,
            "active_skus": 1,
            "gross_profit_one_cents": 200,
            "gross_margin_one_pct": 20.0,
            "missing_cost_rows": 1,
        },
    )
    result = toolset.compare_periods_or_entities(
        mode="period_custom",
        baseline_start="2026-11-01",
        baseline_end="2026-12-01",
    )
    serialized = repr(result)
    assert "gross_profit" not in serialized
    assert "gross_margin" not in serialized
    assert "cost" not in serialized
    assert result["data"]["left_metrics"]["net_sales_cents"] == 900


def test_top_products_pending_coverage_keeps_http_parity_and_no_fake_ranking(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @contextmanager
    def fake_rls(*_args: Any, **_kwargs: Any):
        yield SimpleNamespace()

    payload = {
        "data": {
            "kpi": {"return_coverage_status": "partial"},
            "sku_items": [{"sku": "SKU-1", "net_sales_cents": None}],
            "pareto": [],
        }
    }
    original = deepcopy(payload)
    monkeypatch.setattr(tools_module, "rls_session", fake_rls)
    monkeypatch.setattr(tools_module, "resolve_filters", lambda *_args, **_kwargs: _filters())
    monkeypatch.setattr(tools_module, "query_products", lambda *_args: _Envelope(payload))
    monkeypatch.setattr(tools_module, "query_operations", lambda *_args: _Envelope({"data": {}}))

    result = _toolset(tmp_path).get_top_products_and_customers()
    assert result["products"] == original
    assert result["top_products_by_net_sales"] is None
    assert result["top_products_by_net_sales_total_count"] is None
    assert result["top_products_by_net_sales_status"] == "待核"
    assert "不生成畅销榜" in result["top_products_by_net_sales_note"]
    assert result["slow_moving_products"] == []


def test_sales_rep_self_view_never_fabricates_rank(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @contextmanager
    def fake_rls(*_args: Any, **_kwargs: Any):
        yield SimpleNamespace()

    efficiency = {
        "data": {
            "scope": "self",
            "self_kpi": {
                "rep_user_id": "张三",
                "rep_display_name": "张三",
                "net_sales_cents": 1000,
                "order_count": 1,
                "ordered_terminals": 1,
            },
            "rep_rows": [
                {
                    "rep_user_id": "张三",
                    "rep_display_name": "张三",
                    "net_sales_cents": 1000,
                    "order_count": 1,
                    "ordered_terminals": 1,
                }
            ],
        }
    }
    monkeypatch.setattr(tools_module, "rls_session", fake_rls)
    monkeypatch.setattr(tools_module, "resolve_filters", lambda *_args, **_kwargs: _filters())
    monkeypatch.setattr(tools_module, "query_efficiency", lambda *_args: _Envelope(efficiency))

    response = _toolset(tmp_path, "sales").get_sales_rep_performance()
    assert "rep_items" not in response
    result = response["data"]
    assert result["scope"] == "self"
    assert result["team_summary"]["scope"] == "self"
    assert result["team_summary"]["team_ranking_visible"] is False
    assert result["ranking_status"] == "self_only_no_rank"
    assert result["rep_items"][0]["rank"] is None


def test_new_envelope_is_single_data_payload() -> None:
    result = tools_module._wrap_envelope("search_entities", _viewer(), {"products": [1]})
    assert set(result) == {
        "tool",
        "role",
        "tenant_id",
        "null_semantics",
        "caliber_notice",
        "data",
    }
    assert result["data"] == {"products": [1]}
    assert "products" not in result


def test_ilike_contains_escapes_all_wildcards() -> None:
    assert tools_module._ilike_contains("100%_\\") == "%100\\%\\_\\\\%"


@pytest.mark.parametrize("alias", ["", "fl"])
@pytest.mark.parametrize("round_int", [False, True])
def test_gp1_agg_select_sql_matches_cockpit_core_exactly(alias: str, round_int: bool) -> None:
    assert tools_module._gp1_agg_select_sql(alias, round_int=round_int) == gp1_agg_select_sql(
        alias, round_int=round_int
    )


def test_growth_methodology_fields_are_not_stripped_or_flagged() -> None:
    payload = {"steps": [{"check_cost_level": "low", "lowest_cost_check": "核查库存"}]}
    cleaned = tools_module._strip_forbidden_keys_for_role(
        payload, "ops", preserve_methodology_fields=True
    )
    assert cleaned == payload
    tools_module._assert_role_clean(cleaned, "ops", tool_name="run_growth_meta_diagnosis")


@pytest.mark.parametrize(
    ("orig", "expected"),
    [
        (SimpleNamespace(sqlstate="57014"), "数据库查询超时"),
        (SimpleNamespace(sqlstate="XX000"), "数据库查询失败"),
    ],
)
def test_server_dbapi_error_is_safe_tool_error(orig: Any, expected: str) -> None:
    @_surface_zero_egress
    def fail() -> dict[str, Any]:
        raise DBAPIError("SELECT 'do-not-leak'", {}, orig)

    with pytest.raises(ToolError, match=expected) as exc_info:
        fail()
    assert "do-not-leak" not in str(exc_info.value)
    assert "SELECT" not in str(exc_info.value)


def test_profit_query_timeout_has_actionable_safe_degradation() -> None:
    class _Session:
        def execute(self, *_args: Any, **_kwargs: Any) -> Any:
            raise DBAPIError("SELECT 'do-not-leak'", {}, SimpleNamespace(sqlstate="57014"))

    with pytest.raises(ValueError, match="请缩小起止日期") as exc_info:
        tools_module._execute_profit_query(_Session(), object(), {})
    assert "do-not-leak" not in str(exc_info.value)


def test_search_entities_adds_brand_query_hint_when_brands_matched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Result:
        def __init__(self, rows: list[dict[str, Any]]) -> None:
            self._rows = rows

        def mappings(self) -> list[dict[str, Any]]:
            return self._rows

    class _Session:
        def execute(self, *_args: Any, **_kwargs: Any) -> _Result:
            return _Result(
                [
                    {
                        "sku": "W001",
                        "name": "王老吉凉茶植物饮料(20*310mL铝罐)",
                        "base_category": "饮品",
                    }
                ]
            )

    @contextmanager
    def fake_rls(*_args: Any, **_kwargs: Any) -> Any:
        yield _Session()

    monkeypatch.setattr(tools_module, "rls_session", fake_rls)
    out = _toolset(tmp_path).search_entities(query="王老吉", entity_types=["brands"])["data"]
    assert out["brands"][0]["brand_keyword"] == "王老吉"
    assert "dim_key='brand'" in out["brand_query_hint"]
    assert "compare_periods_or_entities" in out["brand_query_hint"]
