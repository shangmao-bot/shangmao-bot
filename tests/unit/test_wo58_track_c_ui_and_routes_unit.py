"""WO-58 交互轨单元测试：商圈洞察四条路由的权限与敏感键扫雷、纯 DOM 双端界面静态与运行时回归。

全程零 PostgreSQL 依赖：鉴权、数据库会话与计算引擎均以替身注入，
`shangmao.distill` 引擎未就位时按只读空结构回退的行为同样被覆盖。
"""

from __future__ import annotations

import contextlib
import json
import re
import shutil
import subprocess
from collections.abc import Callable, Iterator
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session

from shangmao.api import cockpit_assets, cockpit_routes, distill_routes
from shangmao.api.app import create_app
from shangmao.api.cockpit_queries import CockpitFilters
from shangmao.api.cockpit_schemas import BootstrapResponse, FilterOptions, TabDescriptor
from shangmao.auth.viewer import (
    ALL_ROLES,
    STAFF_ROLE_SET,
    TAB_ROLES,
    ViewerContext,
    contains_sensitive_keys,
    contains_sensitive_sales_keys,
)
from shangmao.ontology.concepts import Disclosure

# 前端运行时回归内嵌较长 JS 行，豁免行宽检查（与既有前端回归测试一致）
# ruff: noqa: E501

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SRC = _REPO_ROOT / "src" / "shangmao"
_COCKPIT = _SRC / "api" / "static" / "cockpit"
_MOBILE = _COCKPIT / "mobile"
_CSRF = {"X-SMB-CSRF": "1"}
_SVG_NS = "http://www.w3.org/2000/svg"

_FORBIDDEN_JS = (
    r"\.innerHTML\b",
    r"\.outerHTML\b",
    r"\binsertAdjacentHTML\b",
    r"\bsrcdoc\b",
    r"\beval\s*\(",
    r"\bnew\s+Function\s*\(",
    r"\bdocument\.write\s*\(",
    r"javascript:",
    r"\blocation\.href\s*=",
    r"\blocation\.(?:assign|replace)\s*\(",
    r"\bon(?:click|error|load|mouseover)\s*=",
    r'type\s*=\s*["\']file["\']',
)
_EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")
_NEW_JS = ("distill_insights.js", "mobile/mobile_visit_cards.js")


# ── 路由测试替身 ───────────────────────────────────────────────────────────────


class _FakeResult:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def mappings(self) -> _FakeResult:
        return self

    def all(self) -> list[dict[str, Any]]:
        return list(self._rows)

    def one(self) -> dict[str, Any]:
        return self._rows[0]

    def first(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None


class _FakeSession:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.statements: list[tuple[str, dict[str, Any]]] = []
        # 路由层「同租户存在性」守卫按表应答（默认视 11/12 门店与 5/7/8/9 商品存在）；
        # 其余查询（归属、禁推锁集、配置读写）一律沿用 rows
        self.exists: dict[str, set[int]] = {
            "std_customers": {11, 12},
            "std_products": {5, 7, 8, 9},
        }

    def in_transaction(self) -> bool:
        return False

    def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> _FakeResult:
        sql = str(stmt)
        values = dict(params or {})
        self.statements.append((sql, values))
        head = sql.lstrip()
        if head.startswith("SELECT 1 FROM std_customers"):
            return _FakeResult([{"?column?": 1}] if values.get("cid") in self.exists["std_customers"] else [])
        if head.startswith("SELECT 1 FROM std_products"):
            return _FakeResult([{"?column?": 1}] if values.get("pid") in self.exists["std_products"] else [])
        return _FakeResult(self.rows)


def _viewer(role: str, **kwargs: Any) -> ViewerContext:
    return ViewerContext(
        tenant_id="t_wo58_track_c",
        user_id=f"u_{role}",
        role=role,
        is_demo=kwargs.get("is_demo", False),
        auth_method="session",
        read_only_token=kwargs.get("read_only_token", False),
    )


def _resolve_filters(*_args: Any, **_kwargs: Any) -> CockpitFilters:
    return CockpitFilters(
        period_start="2026-11-19",
        period_end="2026-12-19",
        as_of_date="2026-12-18",
    )


def _data(resp: Any) -> dict[str, Any]:
    """商圈洞察接口必须返回标准 TabEnvelope，业务载荷在 data 内。"""
    body = resp.json()
    assert {"tab", "meta", "availability", "data", "disclosure"} <= set(body)
    assert body["tab"] == "distill-insights"
    return body["data"]


def _fake_disclosure(_session: Any, _tenant: str, *, caliber_note: str, **_kw: Any) -> Disclosure:
    return Disclosure(cutoff_at="2026-12-18T08:00:00+08:00", caliber_note=caliber_note, note="")


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """零数据库线束：独立路由器 + 替身鉴权 + 替身会话，返回 client / holder / session。"""
    session = _FakeSession()
    holder: dict[str, Any] = {"viewer": _viewer("boss")}
    app = FastAPI()
    router = APIRouter()
    distill_routes.register_distill_routes(router, local_identity=None, resolve_filters_fn=_resolve_filters)
    app.include_router(router)
    client = TestClient(app)

    @contextlib.contextmanager
    def _fake_session(*_a: Any, **_kw: Any) -> Iterator[Any]:
        yield session

    monkeypatch.setattr(distill_routes, "resolve_viewer", lambda *_a, **_kw: holder["viewer"])
    monkeypatch.setattr(distill_routes, "app_engine", lambda: object())
    monkeypatch.setattr(distill_routes, "http_readonly_rls_session", _fake_session)
    monkeypatch.setattr(distill_routes, "rls_session", _fake_session)
    monkeypatch.setattr(distill_routes, "_l1_ready", lambda *_a, **_kw: (True, []))
    monkeypatch.setattr(distill_routes, "_same_session_disclosure", _fake_disclosure)
    # 预置引擎导入缓存：无论 shangmao.distill 是否已就位，测试都只走显式注入的替身
    monkeypatch.setattr(
        distill_routes, "_imported_engine", dict.fromkeys(distill_routes._ENGINE_SPECS)
    )
    return {"client": client, "holder": holder, "session": session}


def _recording(calls: list[dict[str, Any]], result: Any = None) -> Callable[..., Any]:
    def _fn(*args: Any, **kwargs: Any) -> Any:
        calls.append({"args": args[1:], "kwargs": kwargs})
        return result

    return _fn


def _sql_error(sqlstate: str) -> ProgrammingError:
    class _Orig:
        pass

    orig = _Orig()
    orig.sqlstate = sqlstate  # type: ignore[attr-defined]
    return ProgrammingError("SELECT 1", {}, orig)  # type: ignore[arg-type]


_ENGINE_INSIGHTS: dict[str, Any] = {
    "view_mode": "boss_full",
    "x_median": 55,
    "y_median": 15,
    "product_quadrant": {
        "points": [
            {
                "product_id": 1,
                "sku": "SKU-A",
                "product_name": "清润绿茶",
                "quadrant": "star_pillar",
                "x": 72.0,
                "y": 21.5,
                "monthly_gp_cents": 900000,
                "distribution_pct": 62.0,
                "rebuy_rate_pct": 41.0,
                "net_margin_pct": 21.5,
            },
            {
                "product_id": 2,
                "sku": "SKU-B",
                "product_name": "压榨花生油",
                "quadrant": "loss_isolated",
                "x": 55.0,
                "net_margin_pct": -3.2,
                "gp_cents": -12000,
            },
            {
                "product_id": 3,
                "sku": "SKU-C",
                "product_name": "礼盒装坚果",
                "quadrant": "unverified_cost",
                "x": 20.0,
                "qty": 30,
            },
        ]
    },
    "store_triage": {
        "rows": [
            {
                "customer_id": 11,
                "customer_name": "高原古城烟酒店",
                "triage_kind": "true_churn",
                "days_since_last_order": 62,
                "median_interval_days": 21,
                "latest_doc_no": "SO-1",
                "basis_text": "超过自身 21 天进货中位间隔仍未回单",
                "gap_gp_cents": 300000,
            },
            {
                "customer_id": 12,
                "customer_name": "城东便利店",
                "triage_kind": "peer_gap",
                "gap_product_names": ["压榨花生油"],
                "gap_gp_cents": 45000,
                "area_name": "城东社区片区",
            },
            {
                "customer_id": 13,
                "customer_name": "江城写字楼超市",
                "triage_kind": "muted_noise",
                "noise_reason_label": "区县连续大雨物流顺延",
                "extra_grace_days": 5,
            },
        ]
    },
}


class _Gate:
    def __init__(self, with_checks: bool = False) -> None:
        self.with_checks = with_checks

    def to_dict(self, include_financial: bool = True) -> dict[str, Any]:
        if self.with_checks:
            return {
                "cost_trust_tier": "book_only_rebate_caveat",
                "checks": [
                    {
                        "code": "cost_rows",
                        "label": "成本行覆盖率",
                        "status": "pass",
                        "detail": "",
                        "value": 93.0,
                    },
                    {
                        "code": "zero_price",
                        "label": "零价赠品与返利折让占比",
                        "status": "warn",
                        "detail": "返利折让偏高，毛利仅作参考",
                        "value": 18.0,
                    },
                ],
            }
        out: dict[str, Any] = {
            "cost_trust_tier": "book_verified",
            "cost_row_coverage_pct": 93.0,
            "cost_amount_coverage_pct": 96.5,
            "rep_assignment_rate_pct": 88.0,
            "area_county_bound_rate_pct": 100.0,
            "checks": [],
        }
        if not include_financial:
            out.pop("cost_row_coverage_pct")
            out.pop("cost_amount_coverage_pct")
        return out


class _RepSummary:
    def __init__(self, row: dict[str, Any]) -> None:
        self._row = row

    def to_dict(self, include_financial: bool = False) -> dict[str, Any]:
        return dict(self._row)


def _full_engine(calls: dict[str, list[dict[str, Any]]], gate: Any = None) -> dict[str, Any]:
    return {
        "compute_distill_insights": _recording(calls["insights"], _ENGINE_INSIGHTS),
        "run_distill_health_gate": _recording(calls["gate"], gate or _Gate()),
        "compute_rep_anti_gaming_summary": _recording(
            calls["anti_gaming"],
            [
                _RepSummary(
                    {
                        "rep_user_id": "rep-1",
                        "rep_name": "王建国",
                        "muted_count": 3,
                        "total_count": 4,
                        "anti_gaming_downgraded": True,
                    }
                ),
                _RepSummary(
                    {
                        "rep_user_id": "rep-2",
                        "rep_name": "李春兰",
                        "muted_count": 1,
                        "total_count": 5,
                        "anti_gaming_downgraded": False,
                    }
                ),
            ],
        ),
    }


def _engine_calls() -> dict[str, list[dict[str, Any]]]:
    return {"insights": [], "gate": [], "anti_gaming": []}


# ── 权限矩阵、敏感键扫雷与引擎回退 ─────────────────────────────────────────────


def test_distill_tab_is_staff_only_and_routes_registered() -> None:
    assert TAB_ROLES["distill-insights"] == STAFF_ROLE_SET
    assert "sales" not in TAB_ROLES["distill-insights"]
    assert STAFF_ROLE_SET | {"sales"} == ALL_ROLES

    routes = {
        route.path: tuple(sorted(route.methods or []))
        for route in cockpit_routes.build_cockpit_router().routes
        if getattr(route, "path", "").startswith("/api/workbench/distill-")
    }
    assert routes == {
        "/api/workbench/distill-insights": ("GET",),
        "/api/workbench/distill-visit-cards": ("GET",),
        "/api/workbench/distill-visit-cards/feedback": ("POST",),
        "/api/workbench/distill-context-config": ("POST",),
    }


def test_insights_rejects_sales_and_unauthenticated(harness: dict[str, Any]) -> None:
    client: TestClient = harness["client"]
    harness["holder"]["viewer"] = _viewer("sales")
    resp = client.get("/api/workbench/distill-insights")
    assert resp.status_code == 403
    assert "业务员" in resp.json()["detail"] or "无权访问" in resp.json()["detail"]

    for role in sorted(STAFF_ROLE_SET):
        harness["holder"]["viewer"] = _viewer(role)
        ok = client.get("/api/workbench/distill-insights")
        assert ok.status_code == 200, role
        assert ok.headers["cache-control"] == "no-store"
        assert _data(ok)["availability"]["status"] == "engine_pending"


def test_insights_requires_authentication_without_stub(monkeypatch: pytest.MonkeyPatch) -> None:
    app = FastAPI()
    router = APIRouter()
    distill_routes.register_distill_routes(router, local_identity=None, resolve_filters_fn=_resolve_filters)
    app.include_router(router)
    monkeypatch.setattr(distill_routes, "app_engine", lambda: object())
    monkeypatch.setattr(distill_routes, "_l1_ready", lambda *_a, **_kw: (True, []))
    monkeypatch.setattr(
        distill_routes, "_imported_engine", dict.fromkeys(distill_routes._ENGINE_SPECS)
    )
    resp = TestClient(app).get("/api/workbench/distill-insights")
    assert resp.status_code == 403
    assert "已认证" in resp.json()["detail"]


def test_insights_engine_pending_returns_safe_empty_structure(harness: dict[str, Any]) -> None:
    client: TestClient = harness["client"]
    harness["holder"]["viewer"] = _viewer("ops")
    resp = client.get("/api/workbench/distill-insights")
    assert resp.status_code == 200
    payload = _data(resp)
    assert payload["availability"]["status"] == "engine_pending"
    assert payload["availability"]["unlock_hint"]
    envelope = resp.json()
    assert envelope["availability"]["status"] == "partial"
    assert envelope["meta"]["role"] == "ops"
    assert envelope["meta"]["period_end"] == "2026-12-19"
    assert envelope["disclosure"]["cutoff_at"] == "2026-12-18T08:00:00+08:00"
    assert payload["quadrant"]["points"] == []
    assert payload["triage"]["rows"] == []
    assert payload["health_gate"] is None
    assert payload["anti_gaming"] is None
    assert payload["kpi"]["true_churn_store_count"] == 0
    assert payload["metric_basis"] == "carton"
    assert contains_sensitive_keys(payload, "ops") == []


def test_insights_locked_when_sales_tables_missing(
    harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(distill_routes, "_l1_ready", lambda *_a, **_kw: (False, ["std_sales_orders"]))
    resp: Any = harness["client"].get("/api/workbench/distill-insights")
    assert resp.status_code == 200
    payload = _data(resp)
    assert resp.json()["availability"]["status"] == "locked"
    assert resp.json()["availability"]["missing_tables"] == ["std_sales_orders"]
    assert payload["availability"]["status"] == "locked"
    assert payload["availability"]["missing_tables"] == ["std_sales_orders"]
    assert set(payload["engine"].values()) == {"skipped"}


def test_insights_normalizes_engine_payload_for_boss(harness: dict[str, Any]) -> None:
    client: TestClient = harness["client"]
    harness["holder"]["viewer"] = _viewer("boss")
    calls = _engine_calls()
    with distill_routes.override_distill_engine(**_full_engine(calls)):
        resp = client.get("/api/workbench/distill-insights?preset=30d")
    assert resp.status_code == 200
    payload = _data(resp)
    assert resp.json()["availability"]["status"] == "ready"
    assert resp.json()["meta"]["period_start"] == "2026-11-19"
    assert payload["availability"]["status"] == "ready"
    assert payload["metric_basis"] == "margin"
    assert payload["include_financial"] is True
    assert payload["quadrant"]["summary"] == {
        "star_pillar": 1,
        "high_potential": 0,
        "volume_traffic": 0,
        "loss_isolated": 1,
        "unverified_cost": 1,
    }
    assert payload["triage"]["summary"] == {"peer_gap": 1, "true_churn": 1, "muted_noise": 1}
    assert payload["kpi"]["peer_gap_value_cents"] == 345000
    assert payload["kpi"]["downgraded_rep_count"] == 1
    churn = next(r for r in payload["triage"]["rows"] if r["_ui"]["triage_kind"] == "true_churn")
    assert churn["_ui"]["latest_doc_ref"] == "sales_order:SO-1"
    assert churn["_ui"]["days_since_last"] == 62
    muted = next(r for r in payload["triage"]["rows"] if r["_ui"]["triage_kind"] == "muted_noise")
    assert muted["_ui"]["extra_grace_days"] == 5
    star = next(p for p in payload["quadrant"]["points"] if p["_ui"]["quadrant"] == "star_pillar")
    assert star["_ui"]["y"] == 21.5
    assert {fact["label"] for fact in star["_ui"]["facts"]} >= {"账面净毛利率", "月均毛利额"}
    assert calls["insights"][0]["kwargs"]["as_of_date"] == date(2026, 12, 18)
    assert calls["gate"][0]["kwargs"]["include_financial"] is True
    assert len(payload["health_gate"]["checks"]) == 4
    assert payload["health_gate"]["cost_trust_tier"] == "book_verified"
    assert contains_sensitive_keys(payload, "boss") == []


def _insights_without_explicit_y() -> dict[str, Any]:
    """纵轴只剩毛利别名与复购别名：非成本岗位必须落到复购口径，绝不取毛利率。"""
    payload = json.loads(json.dumps(_ENGINE_INSIGHTS))
    star = payload["product_quadrant"]["points"][0]
    star.pop("y")
    return payload


def test_insights_strips_forbidden_keys_for_ops_and_scm(harness: dict[str, Any]) -> None:
    client: TestClient = harness["client"]
    for role in ("ops", "scm"):
        harness["holder"]["viewer"] = _viewer(role)
        calls = _engine_calls()
        engine = _full_engine(calls)
        engine["compute_distill_insights"] = _recording(calls["insights"], _insights_without_explicit_y())
        with distill_routes.override_distill_engine(**engine):
            resp = client.get("/api/workbench/distill-insights")
        assert resp.status_code == 200, role
        payload = _data(resp)
        assert contains_sensitive_keys(resp.json(), role) == []
        dumped = json.dumps(payload, ensure_ascii=False)
        for fragment in ("gp_cents", "gross_profit", "margin", "profit", "cost_amount"):
            assert fragment not in dumped.lower(), (role, fragment)
        assert payload["metric_basis"] == "carton"
        assert payload["kpi"]["peer_gap_value_cents"] is None
        assert all("gap_gp_cents" not in r["_ui"] for r in payload["triage"]["rows"])
        star = next(p for p in payload["quadrant"]["points"] if p["_ui"]["quadrant"] == "star_pillar")
        assert star["_ui"]["y"] == 41.0
        assert star["_ui"]["size_value"] is None
        assert all(fact["kind"] != "cents" for fact in star["_ui"]["facts"])
        assert calls["gate"][0]["kwargs"]["include_financial"] is False
        assert all(c["code"] != "cost_row_coverage_pct" for c in payload["health_gate"]["checks"])


def test_insights_degrades_each_engine_part_independently(harness: dict[str, Any]) -> None:
    client: TestClient = harness["client"]
    holder: dict[str, Any] = harness["holder"]
    holder["viewer"] = _viewer("finance")
    calls = _engine_calls()
    engine = _full_engine(calls, gate=_Gate(with_checks=True))

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise _sql_error("42P01")

    engine["compute_distill_insights"] = _boom
    with distill_routes.override_distill_engine(**engine):
        resp = client.get("/api/workbench/distill-insights")
    payload = _data(resp)
    assert resp.json()["availability"]["status"] == "partial"
    assert "迁移" in resp.json()["disclosure"]["note"]
    assert payload["availability"]["status"] == "partial"
    assert payload["engine"]["insights"] == "error"
    assert payload["engine"]["health_gate"] == "ready"
    assert payload["engine"]["anti_gaming"] == "ready"
    assert "迁移" in payload["notice"]
    assert payload["anti_gaming"]["downgraded_count"] == 1
    checks = {c["code"]: c["status"] for c in payload["health_gate"]["checks"]}
    assert checks == {"cost_rows": "pass", "zero_price": "warn"}
    assert payload["metric_basis"] == "margin"

    def _timeout(*_args: Any, **_kwargs: Any) -> Any:
        raise _sql_error("57014")

    engine["compute_distill_insights"] = _recording(calls["insights"], _ENGINE_INSIGHTS)
    engine["run_distill_health_gate"] = _timeout
    with distill_routes.override_distill_engine(**engine):
        payload = _data(client.get("/api/workbench/distill-insights"))
    assert payload["availability"]["status"] == "partial"
    assert "超时" in payload["notice"]
    assert payload["health_gate"] is None


@pytest.mark.parametrize(
    ("filters", "fragment"),
    [
        (
            CockpitFilters(
                period_start="2025-01-01", period_end="2026-06-01", as_of_date="2026-05-31"
            ),
            "最长",
        ),
        (
            CockpitFilters(
                period_start="2026-12-05", period_end="2026-12-01", as_of_date="2026-11-30"
            ),
            "非法",
        ),
        (
            CockpitFilters(
                period_start="2026-12-01", period_end="2026-12-19", as_of_date="2026-12-19"
            ),
            "非法",
        ),
    ],
)
def test_insights_rejects_invalid_or_oversized_period(
    harness: dict[str, Any], filters: CockpitFilters, fragment: str
) -> None:
    app = FastAPI()
    router = APIRouter()
    distill_routes.register_distill_routes(
        router, local_identity=None, resolve_filters_fn=lambda *_a, **_kw: filters
    )
    app.include_router(router)
    resp = TestClient(app).get("/api/workbench/distill-insights")
    assert resp.status_code == 422
    assert fragment in resp.json()["detail"]


def test_demo_role_focus_switches_to_non_financial_lens(harness: dict[str, Any]) -> None:
    client: TestClient = harness["client"]
    harness["holder"]["viewer"] = _viewer("boss", is_demo=True)
    with distill_routes.override_distill_engine(**_full_engine(_engine_calls())):
        resp = client.get("/api/workbench/distill-insights?demo_role_focus=ops")
    assert resp.status_code == 200
    payload = _data(resp)
    assert resp.json()["meta"]["role"] == "ops"
    assert resp.json()["meta"]["tenant_source"] == "演示数据"
    assert payload["role"] == "ops"
    assert payload["metric_basis"] == "carton"
    assert contains_sensitive_keys(payload, "ops") == []
    assert "gp_cents" not in json.dumps(payload).lower()
    assert payload["can_write_config"] is False


# ── 真实引擎（b56e03c）输出形态的归一化：键名别名、分诊合流、五连体检与防消音 ────────


_ENGINE_INSIGHTS_REAL: dict[str, Any] = {
    "tenant_id": "t_wo58_track_c",
    "as_of_date": "2026-12-18",
    "period": {"start": "2026-11-19", "end": "2026-12-19"},
    "cost_trust_tier": "book_verified",
    "quadrants": [
        {
            "product_id": 1,
            "name": "清润绿茶",
            "base_category": "茶饮",
            "quadrant": "star_pillar",
            "net_sales_cents": 500000,
            "net_margin_cents": 900000,
            "net_margin_pct": 21.5,
            "peer_coverage_pct": 72.0,
            "repurchase_pct": 41.0,
            "true_return_rate_pct": 0.0,
            "est_boxes": 120.0,
            "recommendation_excluded": False,
        },
        {
            "product_id": 2,
            "name": "压榨花生油",
            "base_category": "粮油",
            "quadrant": "loss_isolated",
            "net_sales_cents": 300000,
            "net_margin_cents": -12000,
            "net_margin_pct": -3.2,
            "peer_coverage_pct": 55.0,
            "repurchase_pct": 30.0,
            "true_return_rate_pct": 0.0,
            "est_boxes": 40.0,
            "recommendation_excluded": True,
        },
        {
            "product_id": 3,
            "name": "礼盒装坚果",
            "base_category": "休闲",
            "quadrant": "volume_traffic",
            "net_sales_cents": 200000,
            "net_margin_cents": 8000,
            "net_margin_pct": 4.0,
            "peer_coverage_pct": 20.0,
            "repurchase_pct": 12.0,
            "true_return_rate_pct": 3.0,
            "est_boxes": 30.0,
            "recommendation_excluded": False,
        },
    ],
    "peer_gaps": [
        {
            "customer_id": 12,
            "customer_name": "城东便利店",
            "category_group": "便利店",
            "route_name": "城东社区片区",
            "gap_products": [
                {
                    "product_id": 1,
                    "name": "清润绿茶",
                    "peer_coverage_pct": 80.0,
                    "peer_repurchase_pct": 50.0,
                    "tier_label": "高覆盖高复购",
                },
                {
                    "product_id": 3,
                    "name": "礼盒装坚果",
                    "peer_coverage_pct": 70.0,
                    "peer_repurchase_pct": 40.0,
                    "tier_label": "高覆盖高复购",
                },
            ],
            "credit_guard_label": None,
        },
        {
            "customer_id": 14,
            "customer_name": "环海文旅商店",
            "category_group": "便利店",
            "route_name": "城东社区片区",
            "gap_products": [],
            "credit_guard_label": "有逾期欠款，暂缓强推",
        },
        {
            "customer_id": 11,
            "customer_name": "高原古城烟酒店",
            "category_group": "烟酒店",
            "route_name": "城东社区片区",
            "gap_products": [
                {
                    "product_id": 3,
                    "name": "礼盒装坚果",
                    "peer_coverage_pct": 66.0,
                    "peer_repurchase_pct": 30.0,
                    "tier_label": "高覆盖高复购",
                }
            ],
            "credit_guard_label": None,
        },
        {
            "customer_id": 15,
            "customer_name": "无缺口门店",
            "category_group": "烟酒店",
            "route_name": "城东社区片区",
            "gap_products": [],
            "credit_guard_label": None,
        },
    ],
    "store_triage": [
        {
            "customer_id": 11,
            "customer_name": "高原古城烟酒店",
            "last_order_date": "2026-10-17",
            "days_since_last": 62,
            "median_interval_days": 21,
            "triage_kind": "true_churn",
            "noise_reason": None,
            "latest_doc_no": "SO-1",
        }
    ],
}

_NUT = {"product_id": 3, "name": "礼盒装坚果"}


def _engine_insights_real(role: str) -> dict[str, Any]:
    """非成本岗位的引擎输出：物理不含毛利键，坐标改由铺市率 × 复购率给出。"""
    payload = json.loads(json.dumps(_ENGINE_INSIGHTS_REAL))
    if role in {"boss", "finance", "admin"}:
        return payload
    for point in payload["quadrants"]:
        for key in ("net_sales_cents", "net_margin_cents", "net_margin_pct", "true_return_rate_pct"):
            point.pop(key)
        point["quadrant"] = "unverified_cost"
    for gap in payload["peer_gaps"]:
        gap["credit_guard_label"] = None
    return payload


class _RealGate:
    """health_gate.run_distill_health_gate 的真实输出：指标放在 checks[*].metrics 里。"""

    def to_dict(self, include_financial: bool = True) -> dict[str, Any]:
        cost_metrics: dict[str, Any] = {
            "paid_line_count": 40,
            "costed_paid_line_count": 38,
            "cost_line_coverage": 0.95,
            "amount_coverage": 0.971234,
            "gift_line_count": 2,
            "rebate_discount_count": 1,
            "special_line_ratio": 0.03,
            "paid_amount": 500000,
            "costed_paid_amount": 485000,
        }
        if not include_financial:
            cost_metrics.pop("paid_amount")
            cost_metrics.pop("costed_paid_amount")
        return {
            "tenant_id": "t_wo58_track_c",
            "period_start": "2026-11-19",
            "period_end": "2026-12-19",
            "cost_trust_tier": "book_verified",
            "attribution_granularity": "rep",
            "overall_status": "warn",
            "checks": [
                {
                    "check_code": "cost_coverage",
                    "status": "pass",
                    "title": "成本与特殊行体检",
                    "detail": "成本行与成交金额覆盖均达标",
                    "metrics": cost_metrics,
                },
                {
                    "check_code": "rep_assignment",
                    "status": "pass",
                    "title": "外勤归属体检",
                    "detail": "有效归属率达标，可按业务员下钻",
                    "metrics": {
                        "field_order_count": 50,
                        "valid_assigned_order_count": 44,
                        "valid_assignment_rate": Decimal("0.88"),
                        "attribution_granularity": "rep",
                    },
                },
                {
                    "check_code": "customer_peer_groups",
                    "status": "warn",
                    "title": "客户同群识别",
                    "detail": "非终端客户独立剥离，烟酒店独立同群；缺原始业态的终端需补录",
                    "metrics": {
                        "nonterminal_customer_count": 3,
                        "sub_distributor_count": 2,
                        "chain_hq_count": 1,
                        "tobacco_store_count": 8,
                        "uncategorized_terminal_count": 5,
                    },
                },
                {
                    "check_code": "return_kind_split",
                    "status": "pass",
                    "title": "退货性质拆分",
                    "detail": "真实商品退货、返利折让与调差单已按单头性质分别统计",
                    "metrics": {
                        "confirmed_return_count": 4,
                        "goods_return_count": 2,
                        "rebate_discount_count": 1,
                        "price_adjust_count": 1,
                    },
                },
                {
                    "check_code": "area_context_config",
                    "status": "warn",
                    "title": "片区情境配置",
                    "detail": "片区配置或区县代码不完整；排噪保持保守口径",
                    "metrics": {
                        "config_count": 2,
                        "missing_county_count": 1,
                        "invalid_county_count": 0,
                        "unlocked_weight_count": 0,
                    },
                },
            ],
        }


def _real_anti_gaming() -> list[dict[str, Any]]:
    return [
        {
            "rep_user_id": "rep-1",
            "business_date": "2026-12-18",
            "day_count": 4,
            "suppress_count": 3,
            "suppress_ratio": Decimal("0.75"),
            "falsified": False,
            "anti_gaming_downgraded": True,
        },
        {
            "rep_user_id": "rep-2",
            "business_date": "2026-12-18",
            "day_count": 2,
            "suppress_count": 0,
            "suppress_ratio": Decimal("0.00"),
            "falsified": True,
            "anti_gaming_downgraded": True,
        },
    ]


def _real_engine(calls: dict[str, list[dict[str, Any]]], role: str) -> dict[str, Any]:
    return {
        "compute_distill_insights": _recording(calls["insights"], _engine_insights_real(role)),
        "run_distill_health_gate": _recording(calls["gate"], _RealGate()),
        "compute_rep_anti_gaming_summary": _recording(calls["anti_gaming"], _real_anti_gaming()),
    }


def test_real_engine_keys_normalize_for_boss(harness: dict[str, Any]) -> None:
    client: TestClient = harness["client"]
    harness["holder"]["viewer"] = _viewer("boss")
    calls = _engine_calls()
    with distill_routes.override_distill_engine(**_real_engine(calls, "boss")):
        resp = client.get("/api/workbench/distill-insights?preset=30d")
    assert resp.status_code == 200
    assert resp.json()["availability"]["status"] == "ready"
    payload = _data(resp)
    points = {point["_ui"]["product_id"]: point["_ui"] for point in payload["quadrant"]["points"]}
    star = points[1]
    assert (star["x"], star["y"], star["size_value"]) == (72.0, 21.5, 900000.0)
    assert star["label"] == "清润绿茶"
    assert star["quadrant"] == "star_pillar"
    assert [(fact["label"], fact["value"]) for fact in star["facts"]] == [
        ("同群铺市率", 72.0),
        ("条件复购率", 41.0),
        ("账面净毛利率", 21.5),
        ("月均毛利额", 900000.0),
        ("期间销量", 120.0),
    ]
    # 负毛利亏损品进隔离带：不给纵轴坐标，但仍留在清单里硬锁禁推
    assert points[2]["quadrant"] == "loss_isolated"
    assert points[2]["y"] is None
    assert points[3]["y"] == 4.0
    assert points[3]["size_value"] == 8000.0
    assert payload["quadrant"]["summary"]["loss_isolated"] == 1
    # 中位线只按已落点的商品计算（亏损品不参与）
    assert payload["quadrant"]["x_median"] == 46.0
    assert payload["quadrant"]["y_median"] == 12.75

    # 门店分诊与同商圈缺口合流：每个 (customer_id, triage_kind) 只计一次
    rows = {row["_ui"]["customer_id"]: row["_ui"] for row in payload["triage"]["rows"]}
    assert set(rows) == {11, 12, 14}
    assert payload["triage"]["summary"] == {"peer_gap": 2, "true_churn": 1, "muted_noise": 0}
    churn = rows[11]
    assert churn["triage_kind"] == "true_churn"
    assert churn["area_label"] == "城东社区片区"
    assert churn["basis_text"] == "按平时每 21 天进一次货，这次已经 62 天没下单"
    assert churn["gap_summary"] == "礼盒装坚果"
    assert churn["latest_doc_ref"] == "sales_order:SO-1"
    gap = rows[12]
    assert gap["triage_kind"] == "peer_gap"
    assert gap["gap_summary"] == "清润绿茶、礼盒装坚果"
    assert gap["days_since_last"] is None
    assert gap["basis_text"] == "同群同业态门店都在卖，本店还没进"
    blocked = rows[14]
    assert blocked["triage_kind"] == "peer_gap"
    assert blocked["ar_blocked"] is True
    assert blocked["gap_summary"] == ""
    assert blocked["basis_text"] == "有逾期欠款，暂缓强推"
    assert blocked["suggested_action"] == "先对账催收，逾期结清后再谈补货缺口"
    assert payload["kpi"]["peer_gap_store_count"] == 2
    assert payload["kpi"]["store_total"] == 3

    # 防消音监控：真实键名 suppress_count / day_count / suppress_ratio 归一成 UI 契约
    reps = {rep["_ui"]["rep_user_id"]: rep["_ui"] for rep in payload["anti_gaming"]["reps"]}
    assert (reps["rep-1"]["muted_count"], reps["rep-1"]["total_count"]) == (3, 4)
    assert reps["rep-1"]["muted_ratio_pct"] == 75.0
    assert reps["rep-1"]["downgraded"] is True
    assert reps["rep-2"]["muted_ratio_pct"] == 0.0
    assert reps["rep-2"]["rep_name"] == "rep-2"
    assert payload["anti_gaming"]["downgraded_count"] == 2
    assert payload["kpi"]["downgraded_rep_count"] == 2
    # 截数日不早于上海今天：业务员今天提交的反馈在默认账期视图立即可见
    assert calls["anti_gaming"][0]["kwargs"]["as_of_date"] == max(
        date(2026, 12, 18), distill_routes.shanghai_today()
    )
    assert calls["insights"][0]["kwargs"]["as_of_date"] == date(2026, 12, 18)
    assert payload["can_write_config"] is True
    assert contains_sensitive_keys(payload, "boss") == []


def test_triage_blocked_action_wins_and_nonpositive_interval_is_blank() -> None:
    """P2：逾期拦截行的建议动作强制为催收优先；非正数的中位间隔归一为 None，不显示「0 天」。"""
    blocked_action = "先对账催收，逾期结清后再谈补货缺口"
    blocked = distill_routes._normalize_triage_row(
        {
            "customer_id": 21,
            "customer_name": "逾期欠款店",
            "triage_kind": "peer_gap",
            "days_since_last": 5,
            "median_interval_days": 0,
            "ar_blocked": True,
            "suggested_action": "优先回访补货缺口",
        },
        include_financial=True,
    )["_ui"]
    assert blocked["ar_blocked"] is True
    assert blocked["suggested_action"] == blocked_action
    assert blocked["median_interval_days"] is None
    # 引擎只给信用拦截标签、没给动作时同样落到催收优先文案
    labeled = distill_routes._normalize_triage_row(
        {
            "customer_id": 22,
            "customer_name": "只带标签的欠款店",
            "triage_kind": "peer_gap",
            "credit_guard_label": "有逾期欠款，暂缓强推",
            "suggested_action": "优先回访补货缺口",
        },
        include_financial=True,
    )["_ui"]
    assert labeled["ar_blocked"] is True
    assert labeled["suggested_action"] == blocked_action

    for raw in (-3, 0):
        row = distill_routes._normalize_triage_row(
            {
                "customer_id": 23,
                "customer_name": "间隔异常店",
                "triage_kind": "muted_noise",
                "days_since_last": 40,
                "median_interval_days": raw,
            },
            include_financial=False,
        )["_ui"]
        assert row["median_interval_days"] is None
        assert row["suggested_action"] == ""
        assert "每 0 天" not in row["basis_text"]
        assert "每 -3 天" not in row["basis_text"]
    normal = distill_routes._normalize_triage_row(
        {
            "customer_id": 24,
            "customer_name": "正常节奏店",
            "triage_kind": "true_churn",
            "days_since_last": 62,
            "median_interval_days": 21,
            "suggested_action": "优先回访",
        },
        include_financial=False,
    )["_ui"]
    assert normal["median_interval_days"] == 21
    assert normal["suggested_action"] == "优先回访"
    assert normal["basis_text"] == "按平时每 21 天进一次货，这次已经 62 天没下单"


def test_real_engine_health_gate_exposes_nested_metrics(harness: dict[str, Any]) -> None:
    client: TestClient = harness["client"]
    harness["holder"]["viewer"] = _viewer("boss")
    with distill_routes.override_distill_engine(**_real_engine(_engine_calls(), "boss")):
        payload = _data(client.get("/api/workbench/distill-insights?preset=30d"))
    checks = {check["code"]: check for check in payload["health_gate"]["checks"]}
    assert set(checks) == {
        "cost_coverage",
        "rep_assignment",
        "customer_peer_groups",
        "return_kind_split",
        "area_context_config",
    }
    assert checks["cost_coverage"]["value"] == 95.0
    assert checks["cost_coverage"]["value_kind"] == "pct"
    assert [(fact["label"], fact["value"]) for fact in checks["cost_coverage"]["facts"]] == [
        ("成本行覆盖率", 95.0),
        ("成本金额覆盖率", 97.1),
        ("零价赠品与返利折让占比", 3.0),
    ]
    assert checks["cost_coverage"]["metrics"]["paid_amount"] == 500000
    assert checks["rep_assignment"]["value"] == 88.0
    assert checks["rep_assignment"]["metrics"]["attribution_granularity"] == "rep"
    assert checks["customer_peer_groups"]["value"] == 3
    assert checks["customer_peer_groups"]["value_kind"] == "num"
    assert checks["return_kind_split"]["value"] == 2
    assert checks["area_context_config"]["value"] == 2
    assert checks["area_context_config"]["facts"] == [
        {"label": "片区已绑定区县代码占比", "kind": "pct", "value": 50.0}
    ]
    metrics = {metric["key"]: metric for metric in payload["health_gate"]["metrics"]}
    assert set(metrics) == {
        "cost_row_coverage_pct",
        "cost_amount_coverage_pct",
        "zero_price_rebate_ratio_pct",
        "rep_assignment_rate_pct",
        "non_terminal_excluded_count",
        "goods_return_count",
        "rebate_discount_count",
        "area_county_bound_rate_pct",
    }
    assert metrics["cost_row_coverage_pct"]["value"] == 95.0
    assert metrics["cost_row_coverage_pct"]["status"] == "pass"
    assert metrics["area_county_bound_rate_pct"]["status"] == "warn"
    assert metrics["non_terminal_excluded_count"]["value"] == 3
    assert payload["health_gate"]["cost_trust_tier"] == "book_verified"
    assert payload["metric_basis"] == "margin"


def test_real_engine_keys_normalize_for_ops_without_money(harness: dict[str, Any]) -> None:
    client: TestClient = harness["client"]
    for role in ("ops", "scm"):
        harness["holder"]["viewer"] = _viewer(role)
        calls = _engine_calls()
        with distill_routes.override_distill_engine(**_real_engine(calls, role)):
            resp = client.get("/api/workbench/distill-insights?preset=30d")
        assert resp.status_code == 200, role
        assert contains_sensitive_keys(resp.json(), role) == []
        payload = _data(resp)
        assert resp.json()["availability"]["status"] == "ready"
        assert payload["metric_basis"] == "carton"
        points = {point["_ui"]["product_id"]: point["_ui"] for point in payload["quadrant"]["points"]}
        # 成本待核品在箱数口径下照常落点：横轴铺市率、纵轴复购率、气泡按箱数
        assert (points[1]["x"], points[1]["y"], points[1]["size_value"]) == (72.0, 41.0, 120.0)
        assert points[1]["quadrant"] == "unverified_cost"
        assert all(fact["kind"] != "cents" for fact in points[1]["facts"])
        dumped = json.dumps(payload, ensure_ascii=False).lower()
        for fragment in ("net_margin", "gp_cents", "profit", "paid_amount", "costed_paid_amount"):
            assert fragment not in dumped, (role, fragment)
        # 非成本岗位的引擎输出不含逾期标记：缺口行不显示欠款拦截
        rows = {row["_ui"]["customer_id"]: row["_ui"] for row in payload["triage"]["rows"]}
        assert rows[12]["triage_kind"] == "peer_gap"
        assert rows[12]["ar_blocked"] is False
        assert 14 not in rows
        checks = {check["code"]: check for check in payload["health_gate"]["checks"]}
        assert checks["cost_coverage"]["value"] == 95.0
        assert "paid_amount" not in checks["cost_coverage"]["metrics"]
        assert [fact["label"] for fact in checks["cost_coverage"]["facts"]] == [
            "零价赠品与返利折让占比"
        ]
        assert checks["return_kind_split"]["value"] == 2
        keys = {metric["key"] for metric in payload["health_gate"]["metrics"]}
        assert "cost_row_coverage_pct" not in keys
        assert "rep_assignment_rate_pct" in keys
        assert payload["can_write_config"] is (role == "ops")
        assert calls["gate"][0]["kwargs"]["include_financial"] is False


def test_engine_self_check_failure_degrades_safely(harness: dict[str, Any]) -> None:
    client: TestClient = harness["client"]
    harness["holder"]["viewer"] = _viewer("boss")
    calls = _engine_calls()
    engine = _real_engine(calls, "boss")

    def _leak(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("岗位敏感键泄露（boss）: ['gross_profit_cents']")

    engine["compute_distill_insights"] = _leak
    engine["compute_rep_anti_gaming_summary"] = _leak
    with distill_routes.override_distill_engine(**engine):
        resp = client.get("/api/workbench/distill-insights?preset=30d")
    assert resp.status_code == 200
    payload = _data(resp)
    assert resp.json()["availability"]["status"] == "partial"
    assert payload["engine"] == {
        "insights": "error",
        "health_gate": "ready",
        "anti_gaming": "error",
        "context_config": "ready",
    }
    assert "自检未通过" in payload["notice"]
    assert "gross_profit" not in resp.text
    assert payload["quadrant"]["points"] == []
    assert payload["anti_gaming"] is None
    assert payload["health_gate"]["checks"]


# ── 区域气候节庆包目录与写权限标记 ─────────────────────────────────────────────


_YAML_PACKS: dict[str, Any] = {
    "calendar_data_version": "2026.12",
    "national_festivals": [{"key": "new_year_2026", "name": "元旦"}],
    "regional_contexts": {
        "plateau_dry_wet_tourism": {
            "code": "plateau_dry_wet_tourism",
            "name": "高原干湿季文旅区",
            "description": "干湿季分明",
            "default_grace_days": 2,
            "optional_festivals": [
                {"key": "torch_festival", "name": "火把节", "months": [7, 8], "grace_days": 2}
            ],
        },
        "east_central_monsoon": {
            "code": "east_central_monsoon",
            "name": "东中部季风区",
            "description": "梅雨与盛夏集中降雨",
            "default_grace_days": 2,
            "optional_festivals": [
                {"key": "university_winter_vacation", "name": "高校寒假窗口", "months": [1, 2], "grace_days": 2},
                {"key": "market_day", "name": "赶集日", "months": [], "grace_days": 0},
            ],
        },
    },
}


def test_festival_pack_catalog_and_write_access_flags(harness: dict[str, Any]) -> None:
    client: TestClient = harness["client"]
    holder: dict[str, Any] = harness["holder"]
    url = "/api/workbench/distill-insights?preset=30d"

    catalog = distill_routes.festival_pack_catalog()
    assert catalog["source"] == "builtin"
    assert [pack["code"] for pack in catalog["packs"]] == [
        "east_central_monsoon",
        "south_coastal_typhoon",
        "north_severe_winter",
        "plateau_dry_wet_tourism",
    ]
    builtin = {pack["code"]: pack for pack in catalog["packs"]}
    assert [opt["key"] for opt in builtin["east_central_monsoon"]["optional_festivals"]] == [
        "university_winter_vacation",
        "university_summer_vacation",
        "market_day",
    ]
    assert [opt["key"] for opt in builtin["south_coastal_typhoon"]["optional_festivals"]] == [
        "typhoon_season",
        "market_day",
    ]
    assert [opt["key"] for opt in builtin["north_severe_winter"]["optional_festivals"]] == [
        "severe_winter",
        "university_winter_vacation",
    ]
    assert [opt["key"] for opt in builtin["plateau_dry_wet_tourism"]["optional_festivals"]] == [
        "march_street_fair",
        "torch_festival",
        "market_day",
    ]

    holder["viewer"] = _viewer("boss")
    payload = _data(client.get(url))
    assert payload["festival_pack_catalog"]["source"] == "builtin"
    assert payload["can_write_config"] is True
    assert contains_sensitive_keys(payload, "boss") == []

    with distill_routes.override_distill_engine(
        load_national_festival_packs=lambda: dict(_YAML_PACKS)
    ):
        payload = _data(client.get(url))
    catalog = payload["festival_pack_catalog"]
    assert catalog["source"] == "engine"
    assert [pack["code"] for pack in catalog["packs"]] == [
        "east_central_monsoon",
        "plateau_dry_wet_tourism",
    ]
    assert catalog["packs"][0]["optional_festivals"] == [
        {"key": "university_winter_vacation", "name": "高校寒假窗口", "months": [1, 2], "grace_days": 2},
        {"key": "market_day", "name": "赶集日", "months": [], "grace_days": 0},
    ]

    def _broken_pack() -> Any:
        raise OSError("context pack missing")

    with distill_routes.override_distill_engine(load_national_festival_packs=_broken_pack):
        payload = _data(client.get(url))
    assert payload["festival_pack_catalog"]["source"] == "builtin"
    assert len(payload["festival_pack_catalog"]["packs"]) == 4

    # 只读访问令牌：配置不可写标记随载荷下发，界面据此禁用写按钮
    holder["viewer"] = _viewer("boss", read_only_token=True)
    assert _data(client.get(url))["can_write_config"] is False
    holder["viewer"] = _viewer("ops")
    assert _data(client.get(url))["can_write_config"] is True
    for role in ("finance", "scm"):
        holder["viewer"] = _viewer(role)
        assert _data(client.get(url))["can_write_config"] is False
    holder["viewer"] = _viewer("boss", is_demo=True)
    assert _data(client.get(url))["can_write_config"] is False
    holder["viewer"] = _viewer("boss")
    assert _data(client.get(url))["can_write_config"] is True


def test_locked_payload_still_carries_catalog_and_write_flag(
    harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    client: TestClient = harness["client"]
    harness["holder"]["viewer"] = _viewer("ops")
    monkeypatch.setattr(distill_routes, "_l1_ready", lambda *_a, **_kw: (False, ["std_sales_orders"]))
    payload = _data(client.get("/api/workbench/distill-insights"))
    assert payload["availability"]["status"] == "locked"
    # 销售三表未齐的锁定空结构同样带目录与写权限标记，前端不会拿到 undefined
    assert [pack["code"] for pack in payload["festival_pack_catalog"]["packs"]] == [
        "east_central_monsoon",
        "south_coastal_typhoon",
        "north_severe_winter",
        "plateau_dry_wet_tourism",
    ]
    assert payload["can_write_config"] is True
    assert contains_sensitive_keys(payload, "ops") == []


# ── 一店三卡 ───────────────────────────────────────────────────────────────────

_ENGINE_CARDS: dict[str, Any] = {
    "as_of_date": "2026-12-18",
    "stores": [
        {
            "customer_id": 11,
            "customer_name": "城东便利店",
            "cards": [
                {
                    "card_kind": "store_churn",
                    "title": "整店停购排查",
                    "basis_text": "上次进货后 45 天没回单",
                    "opening_pitch": "老板，好久没进货了，货架空了吧？",
                    "product_id": None,
                    "implicit_verified_28d": False,
                    "unit_cost_cents": 300,
                },
                {
                    "card_kind": "peer_gap",
                    "title": "同商圈都在卖的绿茶",
                    "basis_text": "周边同业态 8 家有 6 家在卖",
                    "opening_pitch": "这款绿茶隔壁都在卖，今天补两箱？",
                    "product_id": 5,
                    "gross_margin_pct": 0.2,
                },
                {
                    "card_kind": "routine_replenish",
                    "title": "花生油日常补货",
                    "basis_text": "按你的进货节奏这周该补",
                    "opening_pitch": "花生油按老规矩来一箱？",
                    "product_id": 7,
                },
                {
                    "card_kind": "routine_replenish",
                    "title": "第四张应被截断",
                    "basis_text": "x",
                    "opening_pitch": "y",
                    "product_id": 8,
                },
            ],
        },
        {
            "customer_id": 12,
            "customer_name": "江城写字楼超市",
            "cards": [
                {
                    "card_kind": "peer_gap",
                    "title": "坚果礼盒缺口",
                    "basis_text": "同群 5 家有 4 家在卖",
                    "opening_pitch": "坚果礼盒摆到收银台旁边试试？",
                    "product_id": 9,
                }
            ],
        },
    ],
}


def test_visit_cards_open_to_all_roles_and_physically_sensitive_free(
    harness: dict[str, Any],
) -> None:
    client: TestClient = harness["client"]
    for role in sorted(ALL_ROLES):
        harness["holder"]["viewer"] = _viewer(role)
        calls: list[dict[str, Any]] = []
        with distill_routes.override_distill_engine(
            query_store_visit_three_cards=_recording(calls, _ENGINE_CARDS)
        ):
            resp = client.get("/api/workbench/distill-visit-cards")
        assert resp.status_code == 200, role
        assert resp.headers["cache-control"] == "no-store"
        payload = resp.json()
        assert contains_sensitive_sales_keys(payload) == []
        dumped = json.dumps(payload).lower()
        assert "unit_cost" not in dumped
        assert "gross_margin" not in dumped
        assert payload["store_count"] == 2
        assert payload["card_count"] == 4
        first = next(s for s in payload["stores"] if s["customer_id"] == 11)
        assert len(first["cards"]) == 3
        churn = next(c for c in first["cards"] if c["_ui"]["card_kind"] == "store_churn")
        assert churn["_ui"]["kind_label"] == "整店停购排查"
        assert churn["_ui"]["customer_name"] == "城东便利店"
        expected_mode = "sales_self" if role == "sales" else "staff_all"
        assert payload["scope"]["mode"] == expected_mode


def test_visit_cards_scope_guards_for_sales_and_staff(harness: dict[str, Any]) -> None:
    client: TestClient = harness["client"]
    session: _FakeSession = harness["session"]
    holder: dict[str, Any] = harness["holder"]

    holder["viewer"] = _viewer("sales")
    calls: list[dict[str, Any]] = []
    with distill_routes.override_distill_engine(
        query_store_visit_three_cards=_recording(calls, _ENGINE_CARDS)
    ):
        assert client.get("/api/workbench/distill-visit-cards?rep_id=rep-9").status_code == 403
        session.rows = []
        assert client.get("/api/workbench/distill-visit-cards?customer_id=99").status_code == 403
        assert calls == []
        session.rows = [{"?column?": 1}]
        ok = client.get("/api/workbench/distill-visit-cards?customer_id=11")
        assert ok.status_code == 200
        assert calls[-1]["kwargs"]["customer_id"] == 11
        assert calls[-1]["kwargs"]["rep_filter"] is None
        ownership_sql = next(sql for sql, _ in session.statements if "std_assignments" in sql)
        assert "assignment_source IN ('erp_master', 'admin_grant')" in ownership_sql
        assert "valid_to IS NULL OR a.valid_to >= :as_of" in ownership_sql

    holder["viewer"] = _viewer("ops")
    calls = []
    with distill_routes.override_distill_engine(
        query_store_visit_three_cards=_recording(calls, {"stores": []})
    ):
        preview = client.get("/api/workbench/distill-visit-cards?customer_id=12&rep_id=rep-2")
    assert preview.status_code == 200
    assert calls[-1]["kwargs"] == {
        "as_of_date": distill_routes.shanghai_today(),
        "customer_id": 12,
        "rep_filter": "rep-2",
    }
    assert preview.json()["scope"]["mode"] == "store_preview"
    assert client.get("/api/workbench/distill-visit-cards?as_of_date=2999-01-01").status_code == 422
    assert client.get("/api/workbench/distill-visit-cards?customer_id=0").status_code == 422


def test_visit_cards_sales_text_redaction_and_engine_pending(harness: dict[str, Any]) -> None:
    client: TestClient = harness["client"]
    holder: dict[str, Any] = harness["holder"]
    leaky = {
        "stores": [
            {
                "customer_id": 11,
                "customer_name": "城东便利店",
                "cards": [
                    {
                        "card_kind": "peer_gap",
                        "basis_text": "这款毛利高，周边都在卖",
                        "opening_pitch": "成本价很低的绿茶补两箱？",
                    }
                ],
            }
        ]
    }
    holder["viewer"] = _viewer("sales")
    with distill_routes.override_distill_engine(
        query_store_visit_three_cards=_recording([], leaky)
    ):
        payload = client.get("/api/workbench/distill-visit-cards").json()
    card = payload["stores"][0]["cards"][0]["_ui"]
    assert card["basis_text"] == ""
    assert card["opening_pitch"] == ""
    assert "毛利" not in json.dumps(payload, ensure_ascii=False)

    holder["viewer"] = _viewer("boss")
    with distill_routes.override_distill_engine(
        query_store_visit_three_cards=_recording([], leaky)
    ):
        payload = client.get("/api/workbench/distill-visit-cards").json()
    assert payload["stores"][0]["cards"][0]["_ui"]["basis_text"].startswith("这款毛利高")

    pending = client.get("/api/workbench/distill-visit-cards").json()
    assert pending["availability"]["status"] == "engine_pending"
    assert pending["stores"] == []
    assert pending["card_count"] == 0
    assert contains_sensitive_sales_keys(pending) == []


def test_visit_cards_db_error_maps_to_safe_hint(harness: dict[str, Any]) -> None:
    client: TestClient = harness["client"]

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise _sql_error("42P01")

    with distill_routes.override_distill_engine(query_store_visit_three_cards=_boom):
        resp = client.get("/api/workbench/distill-visit-cards")
    assert resp.status_code == 503
    assert "迁移" in resp.json()["detail"]

    def _self_check_failed(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("岗位敏感键泄露（sales）: ['unit_cost_cents']")

    with distill_routes.override_distill_engine(query_store_visit_three_cards=_self_check_failed):
        resp = client.get("/api/workbench/distill-visit-cards")
    assert resp.status_code == 503
    assert "自检未通过" in resp.json()["detail"]
    assert "unit_cost" not in resp.json()["detail"]


# ── 禁推硬锁与真实引擎输出形态（b56e03c 基线引擎只给 product_ids、不剔亏损品）────────


_ENGINE_CARDS_REAL: dict[str, Any] = {
    "as_of_date": "2026-12-18",
    "cards": [
        {
            "card_kind": "peer_gap",
            "customer_id": 11,
            "customer_name": "城东便利店",
            "product_ids": [21, 22, 23],
            "title": "同片区的店都在卖 亏损果汁，你家还没上",
            "basis_text": "同片区同类型店里有 80% 都在进 亏损果汁，回头客也多。",
            "opening_pitch": "老板，旁边几家店最近 亏损果汁 卖得挺好，要不要给您也放两箱试试？",
            "feedback_options": [{"code": "restock_now", "label": "当场要补"}],
            "implicit_verified_28d": False,
        },
        {
            "card_kind": "routine_replenish",
            "customer_id": 11,
            "customer_name": "城东便利店",
            "product_ids": [24],
            "title": "常买的老品 亏损牛奶，顺手补个货",
            "basis_text": "您家之前常进 亏损牛奶，最近 28 天没补了。",
            "opening_pitch": "老板，您常拿的 亏损牛奶 是不是快见底了？",
            "feedback_options": [],
            "implicit_verified_28d": False,
        },
        {
            "card_kind": "store_churn",
            "customer_id": 12,
            "customer_name": "逾期小超市",
            "product_ids": None,
            "title": "这家店好久没进货了，去问问原因",
            "basis_text": "按您家平时每 12 天进一次货算，这次已经 40 天没下单了。",
            "opening_pitch": "老板，最近忙啥呢？",
            "feedback_options": [],
            "implicit_verified_28d": False,
        },
        {
            "card_kind": "peer_gap",
            "customer_id": 12,
            "customer_name": "逾期小超市",
            "product_ids": [25],
            "title": "同片区的店都在卖 苏打水，你家还没上",
            "basis_text": "同片区同类型店里有 90% 都在进 苏打水。",
            "opening_pitch": "老板，旁边几家店最近 苏打水 卖得挺好。",
            "feedback_options": [],
            "implicit_verified_28d": False,
        },
        {
            "card_kind": "peer_gap",
            "customer_id": 13,
            "customer_name": "新品便利店",
            "product_ids": [26, 21],
            "title": "同片区的店都在卖 气泡水，你家还没上",
            "basis_text": "同片区同类型店里有 70% 都在进 气泡水。",
            "opening_pitch": "老板，要不要来两箱气泡水？",
            "feedback_options": [],
            "implicit_verified_28d": False,
        },
    ],
}


def test_visit_cards_loss_products_and_blocked_stores_never_reach_screen(
    harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-1：引擎未剔亏损品时，路由出口层用内置兜底锁集整卡剔除，亏损字样绝不出现。"""
    client: TestClient = harness["client"]
    session: _FakeSession = harness["session"]
    opened: list[tuple[Any, ...]] = []

    @contextlib.contextmanager
    def _recording_session(*args: Any, **_kw: Any) -> Iterator[Any]:
        opened.append(args)
        yield session

    monkeypatch.setattr(distill_routes, "http_readonly_rls_session", _recording_session)
    # 兜底锁集：21/24 为亏损或禁推商品，12 为逾期欠款门店
    session.rows = [{"product_id": 21, "customer_id": None}, {"product_id": 24, "customer_id": 12}]
    harness["holder"]["viewer"] = _viewer("sales")
    with distill_routes.override_distill_engine(
        query_store_visit_three_cards=_recording([], _ENGINE_CARDS_REAL)
    ):
        resp = client.get("/api/workbench/distill-visit-cards")
    assert resp.status_code == 200
    payload = resp.json()
    assert "亏损" not in json.dumps(payload, ensure_ascii=False)
    assert payload["store_count"] == 2
    assert payload["card_count"] == 2
    stores = {store["customer_id"]: store for store in payload["stores"]}
    assert set(stores) == {12, 13}
    # 逾期门店只保留整店停购卡（不强推缺口），停购卡没有商品
    assert [card["_ui"]["card_kind"] for card in stores[12]["cards"]] == ["store_churn"]
    # 文案点名的是气泡水（26）：卡片保留，候选列表里的亏损品 21 同步剔除
    fresh = stores[13]["cards"][0]
    assert fresh["_ui"]["product_id"] == 26
    assert fresh["product_ids"] == [26]
    assert contains_sensitive_sales_keys(payload) == []
    # 业务员本人会话看不到成本：锁集改由内部只读 boss 守卫会话取得，租户与访问者一致
    assert opened[0] == ("t_wo58_track_c", "u_sales", "sales")
    assert opened[1:] == [("t_wo58_track_c", "__distill_guard__", "boss")]
    lock_sql = next(sql for sql, _ in session.statements if "costed_line_cnt" in sql)
    assert re.search(r"SELECT s\.product_id FROM sales s", lock_sql)
    blocked_sql = next(sql for sql, _ in session.statements if "overdue_1_30_cents" in sql)
    assert "SELECT ar.customer_id FROM std_ar_snapshots ar" in blocked_sql
    lock_params = next(params for sql, params in session.statements if "costed_line_cnt" in sql)
    assert lock_params["t"] == "t_wo58_track_c"
    assert lock_params["toxic"] == 25
    assert lock_params["ps"] == distill_routes.shanghai_today() - timedelta(days=90)
    # 兜底锁集同样按双窗口取并集：近 90 天候选窗 + 近 30 天老板端默认视图窗
    today = distill_routes.shanghai_today()
    assert [params["ps"] for sql, params in session.statements if "costed_line_cnt" in sql] == [
        today - timedelta(days=90),
        today - timedelta(days=30),
    ]

    # 成本可见岗位直接复用当前会话取锁集，不开守卫会话
    opened.clear()
    harness["holder"]["viewer"] = _viewer("finance")
    with distill_routes.override_distill_engine(
        query_store_visit_three_cards=_recording([], _ENGINE_CARDS_REAL)
    ):
        boss_payload = client.get("/api/workbench/distill-visit-cards").json()
    assert opened == [("t_wo58_track_c", "u_finance", "finance")]
    assert "亏损" not in json.dumps(boss_payload, ensure_ascii=False)
    assert boss_payload["can_submit_feedback"] is True


def test_visit_cards_without_locks_take_first_listed_product(
    harness: dict[str, Any],
) -> None:
    client: TestClient = harness["client"]
    holder: dict[str, Any] = harness["holder"]
    session: _FakeSession = harness["session"]
    session.rows = []
    holder["viewer"] = _viewer("boss")
    with distill_routes.override_distill_engine(
        query_store_visit_three_cards=_recording([], _ENGINE_CARDS_REAL)
    ):
        payload = client.get("/api/workbench/distill-visit-cards").json()
    assert payload["store_count"] == 3
    assert payload["card_count"] == 5
    cards = {
        (card["_ui"]["customer_id"], card["_ui"]["card_kind"], card["_ui"]["product_id"])
        for store in payload["stores"]
        for card in store["cards"]
    }
    assert (11, "peer_gap", 21) in cards
    assert (11, "routine_replenish", 24) in cards
    assert (12, "store_churn", None) in cards
    assert (13, "peer_gap", 26) in cards
    assert payload["stores"][0]["cards"][0]["product_ids"] == [21, 22, 23]

    holder["viewer"] = _viewer("boss", read_only_token=True)
    with distill_routes.override_distill_engine(
        query_store_visit_three_cards=_recording([], _ENGINE_CARDS_REAL)
    ):
        assert client.get("/api/workbench/distill-visit-cards").json()["can_submit_feedback"] is False
    pending = client.get("/api/workbench/distill-visit-cards").json()
    assert pending["availability"]["status"] == "engine_pending"
    assert pending["can_submit_feedback"] is False
    assert contains_sensitive_sales_keys(pending) == []


def test_visit_cards_pass_locks_to_engine_when_seam_available(
    harness: dict[str, Any],
) -> None:
    """合流后：引擎声明了锁集入参且窗口 B 函数就位，锁集按冻结签名直接传给引擎。

    锁集取近 90 天候选窗与近 30 天短窗的并集：短窗内由盈转亏的商品同样进锁。
    """
    client: TestClient = harness["client"]
    session: _FakeSession = harness["session"]
    seen: list[dict[str, Any]] = []
    excl_calls: list[dict[str, Any]] = []

    def _engine_cards(
        _s: Any,
        _v: Any,
        *,
        as_of_date: date,
        customer_id: int | None = None,
        rep_filter: str | None = None,
        excluded_product_ids: frozenset[int] | None = None,
        blocked_customer_ids: frozenset[int] | None = None,
    ) -> dict[str, Any]:
        seen.append(
            {
                "as_of_date": as_of_date,
                "customer_id": customer_id,
                "rep_filter": rep_filter,
                "excluded_product_ids": excluded_product_ids,
                "blocked_customer_ids": blocked_customer_ids,
            }
        )
        # 替身故意原样返回未过滤的卡片，验证出口归一化层的二次剔除
        return _ENGINE_CARDS_REAL

    session.rows = []
    today = distill_routes.shanghai_today()
    short_start = today - timedelta(days=30)

    def _exclusions(
        _s: Any,
        tenant_id: str,
        *,
        period_start: date,
        period_end: date,
        as_of_date: date,
    ) -> tuple[frozenset[int], frozenset[int]]:
        excl_calls.append(
            {
                "tenant_id": tenant_id,
                "period_start": period_start,
                "period_end": period_end,
                "as_of_date": as_of_date,
            }
        )
        # 短窗多锁一个「近 30 天由盈转亏」的商品 27 与一家逾期门店 14，验证路由层取并集
        if period_start == short_start:
            return (frozenset({24, 27}), frozenset({12, 14}))
        return (frozenset({21, 24}), frozenset({12}))

    with distill_routes.override_distill_engine(
        query_store_visit_three_cards=_engine_cards,
        compute_recommendation_exclusions=_exclusions,
    ):
        payload = client.get("/api/workbench/distill-visit-cards").json()
    assert excl_calls == [
        {
            "tenant_id": "t_wo58_track_c",
            "period_start": today - timedelta(days=90),
            "period_end": today,
            "as_of_date": today,
        },
        {
            "tenant_id": "t_wo58_track_c",
            "period_start": short_start,
            "period_end": today,
            "as_of_date": today,
        },
    ]
    assert seen == [
        {
            "as_of_date": today,
            "customer_id": None,
            "rep_filter": None,
            "excluded_product_ids": frozenset({21, 24, 27}),
            "blocked_customer_ids": frozenset({12, 14}),
        }
    ]
    assert "亏损" not in json.dumps(payload, ensure_ascii=False)
    # 窗口 B 函数就位时不再执行路由内置兜底 SQL
    assert not any("costed_line_cnt" in sql for sql, _ in session.statements)


def test_visit_cards_fail_closed_when_locks_unavailable(harness: dict[str, Any]) -> None:
    """锁集算不出来时宁可不给卡，也不在无锁状态下放行，且不回显原始报错。"""
    client: TestClient = harness["client"]

    def _sql_boom(*_args: Any, **_kwargs: Any) -> Any:
        raise _sql_error("42P01")

    with distill_routes.override_distill_engine(
        query_store_visit_three_cards=_recording([], _ENGINE_CARDS_REAL),
        compute_recommendation_exclusions=_sql_boom,
    ):
        resp = client.get("/api/workbench/distill-visit-cards")
    assert resp.status_code == 503
    assert "迁移" in resp.json()["detail"]

    def _self_check_failed(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("岗位敏感键泄露（boss）: ['unit_cost_cents']")

    with distill_routes.override_distill_engine(
        query_store_visit_three_cards=_recording([], _ENGINE_CARDS_REAL),
        compute_recommendation_exclusions=_self_check_failed,
    ):
        resp = client.get("/api/workbench/distill-visit-cards")
    assert resp.status_code == 503
    assert "禁推校验" in resp.json()["detail"]
    assert "unit_cost" not in resp.json()["detail"]
    assert "亏损" not in resp.json()["detail"]


# ── 进店反馈与片区排噪配置写保护 ───────────────────────────────────────────────


def test_feedback_write_guards(harness: dict[str, Any]) -> None:
    client: TestClient = harness["client"]
    holder: dict[str, Any] = harness["holder"]
    session: _FakeSession = harness["session"]
    url = "/api/workbench/distill-visit-cards/feedback"
    body = {
        "customer_id": 11,
        "product_id": 5,
        "card_kind": "peer_gap",
        "feedback_code": "restock_now",
        "note": "  老板说周末补货  ",
    }
    engine = {"submit_visit_card_feedback": _recording([], {"accepted": True})}

    with distill_routes.override_distill_engine(**engine):
        holder["viewer"] = _viewer("sales", is_demo=True)
        assert client.post(url, json=body, headers=_CSRF).status_code == 403
        holder["viewer"] = _viewer("sales", read_only_token=True)
        assert client.post(url, json=body, headers=_CSRF).status_code == 403
        holder["viewer"] = _viewer("sales")
        assert client.post(url, json=body).status_code == 403
        assert (
            client.post(url, json=body, headers={**_CSRF, "Origin": "https://evil.example"}).status_code
            == 403
        )
        for bad in (
            {**body, "feedback_code": "maybe_later"},
            {**body, "card_kind": "unknown_card"},
            {**body, "note": "换行\n不允许"},
            {**body, "weather_temp_weight_locked": False},
        ):
            assert client.post(url, json=bad, headers=_CSRF).status_code == 422

        calls: list[dict[str, Any]] = []
        # 业务员归属查询命中（std_assignments 守卫），门店 11 / 商品 5 在替身库里存在
        session.rows = [{"?column?": 1}]
        with distill_routes.override_distill_engine(
            submit_visit_card_feedback=_recording(calls, {"accepted": True})
        ):
            for role in sorted(ALL_ROLES):
                holder["viewer"] = _viewer(role)
                ok = client.post(url, json=body, headers=_CSRF)
                assert ok.status_code == 200, role
                assert ok.headers["cache-control"] == "no-store"
                assert contains_sensitive_sales_keys(ok.json()) == []
        kwargs = calls[-1]["kwargs"]
        assert kwargs["feedback_code"] == "restock_now"
        assert kwargs["note"] == "老板说周末补货"
        assert kwargs["card_kind"] == "peer_gap"
        assert kwargs["customer_id"] == 11
        assert kwargs["product_id"] == 5
        assert kwargs["as_of_date"] == distill_routes.shanghai_today()

    unavailable = client.post(url, json=body, headers=_CSRF)
    assert unavailable.status_code == 503


def test_feedback_blocks_cross_tenant_and_unauthorized_ids(
    harness: dict[str, Any],
) -> None:
    """P1-8：跨租户 / 越权 ID 在路由层拦下，与 RLS WITH CHECK 双保险；引擎绝不被调用。"""
    client: TestClient = harness["client"]
    holder: dict[str, Any] = harness["holder"]
    session: _FakeSession = harness["session"]
    url = "/api/workbench/distill-visit-cards/feedback"
    calls: list[dict[str, Any]] = []

    def _engine(session_arg: Any, viewer_arg: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {"status": "accepted", "feedback_id": len(calls)}

    def _post(role: str, customer_id: int, product_id: int | None) -> Any:
        holder["viewer"] = _viewer(role)
        body: dict[str, Any] = {
            "customer_id": customer_id,
            "card_kind": "peer_gap" if product_id else "store_churn",
            "feedback_code": "restock_now",
        }
        if product_id is not None:
            body["product_id"] = product_id
        return client.post(url, json=body, headers=_CSRF)

    # 租户 A 的 boss 提交租户 B 的门店（替身库不存在）-> 404，引擎零调用
    session.rows = []
    with distill_routes.override_distill_engine(submit_visit_card_feedback=_engine):
        tenant_b_customer = _post("boss", 991, None)
        assert tenant_b_customer.status_code == 404
        assert tenant_b_customer.json()["detail"] == "未找到该门店"
        assert "迁移" not in tenant_b_customer.json()["detail"]

        # 门店存在但商品属于别的租户 -> 404「未找到该商品」
        cross_product = _post("boss", 11, 882)
        assert cross_product.status_code == 404
        assert cross_product.json()["detail"] == "未找到该商品"

        # 业务员提交非管辖门店 -> 403（与跨租户门店同为 403，消除存在性探测 oracle）
        session.rows = []  # 无归属
        not_owned = _post("sales", 11, None)
        assert not_owned.status_code == 403
        assert not_owned.json()["detail"] == "该门店不在你的管辖范围内"
        foreign_store = _post("sales", 991, None)
        assert foreign_store.status_code == 403
        assert foreign_store.json()["detail"] == not_owned.json()["detail"]

        # 业务员提交本人门店 + 别的租户的商品 -> 404
        session.rows = [{"?column?": 1}]  # 归属命中
        own_store_foreign_product = _post("sales", 11, 882)
        assert own_store_foreign_product.status_code == 404
        assert own_store_foreign_product.json()["detail"] == "未找到该商品"
        assert calls == []

        # 同租户门店 + 同租户商品 -> 200
        ok = _post("sales", 11, 5)
        assert ok.status_code == 200
        assert len(calls) == 1
        assert calls[0]["customer_id"] == 11
        assert calls[0]["product_id"] == 5

    # 引擎内部异常同样安全降级，不抛裸 500
    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("岗位敏感键泄露（sales）: ['unit_cost_cents']")

    holder["viewer"] = _viewer("boss")
    with distill_routes.override_distill_engine(submit_visit_card_feedback=_boom):
        resp = client.post(url, json={"customer_id": 11, "feedback_code": "skip_today", "card_kind": "store_churn"}, headers=_CSRF)
    assert resp.status_code == 503
    assert "自检未通过" in resp.json()["detail"]
    assert "unit_cost" not in resp.json()["detail"]


def test_feedback_engine_and_db_errors_translate(harness: dict[str, Any]) -> None:
    client: TestClient = harness["client"]
    url = "/api/workbench/distill-visit-cards/feedback"
    body = {"customer_id": 11, "card_kind": "store_churn", "feedback_code": "skip_today"}

    def _deny(*_args: Any, **_kwargs: Any) -> Any:
        raise PermissionError("该门店不在你的管辖范围内")

    with distill_routes.override_distill_engine(submit_visit_card_feedback=_deny):
        assert client.post(url, json=body, headers=_CSRF).status_code == 403

    def _rls(*_args: Any, **_kwargs: Any) -> Any:
        raise _sql_error("42501")

    with distill_routes.override_distill_engine(submit_visit_card_feedback=_rls):
        resp = client.post(url, json=body, headers=_CSRF)
    assert resp.status_code == 403
    assert "行级权限" in resp.json()["detail"]


def test_context_config_roles_csrf_and_weather_lock(harness: dict[str, Any]) -> None:
    client: TestClient = harness["client"]
    holder: dict[str, Any] = harness["holder"]
    session: _FakeSession = harness["session"]
    url = "/api/workbench/distill-context-config"
    body = {
        "area_key": "高原古城片区",
        "zone_type": "scenic",
        "county_adcode": "530102",
        "festival_pack_code": "east_central_monsoon",
        "enabled_festivals": ["火把节", "spring_festival", "火把节"],
        "rain_grace_enabled": True,
    }
    session.rows = [
        {
            "config_id": 1,
            "area_key": "高原古城片区",
            "zone_type": "scenic",
            "county_adcode": "530102",
            "festival_pack_code": "east_central_monsoon",
            "enabled_festivals": ["火把节", "spring_festival"],
            "rain_grace_enabled": True,
            "weather_temp_weight_locked": False,
            "updated_at": "2026-12-18T10:00:00+08:00",
        }
    ]

    for role in ("scm", "finance", "sales"):
        holder["viewer"] = _viewer(role)
        assert client.post(url, json=body, headers=_CSRF).status_code == 403, role
    holder["viewer"] = _viewer("boss", is_demo=True)
    assert client.post(url, json=body, headers=_CSRF).status_code == 403
    holder["viewer"] = _viewer("ops", read_only_token=True)
    assert client.post(url, json=body, headers=_CSRF).status_code == 403
    holder["viewer"] = _viewer("ops")
    assert client.post(url, json=body).status_code == 403
    for bad in (
        {**body, "county_adcode": "5301"},
        {**body, "enabled_festivals": ["含 空格"]},
        {**body, "zone_type": "Bad Zone"},
        {**body, "weather_temp_weight_locked": False},
    ):
        assert client.post(url, json=bad, headers=_CSRF).status_code == 422

    for role in ("boss", "admin", "ops"):
        holder["viewer"] = _viewer(role)
        ok = client.post(url, json=body, headers=_CSRF)
        assert ok.status_code == 200, role
        payload = ok.json()
        config = payload["config"]
        assert payload["weather_temp_weight_locked"] is True
        assert config["weather_temp_weight_locked"] is True
        assert config["enabled_festivals"] == ["火把节", "spring_festival"]
        assert config["updated_at"] == "2026-12-18T10:00:00+08:00"
        assert session.statements[-1][1]["updated_by"] == f"u_{role}"

    sql, params = session.statements[-1]
    assert "weather_temp_weight_locked" in sql
    assert re.search(r"weather_temp_weight_locked\s*=\s*TRUE", sql)
    assert "ON CONFLICT (tenant_id, area_key) DO UPDATE" in sql
    assert json.loads(params["enabled_festivals"]) == ["火把节", "spring_festival"]
    assert not any("weather" in key for key in params)

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise _sql_error("42P01")

    session.execute = _boom  # type: ignore[method-assign]
    resp = client.post(url, json=body, headers=_CSRF)
    assert resp.status_code == 503
    assert "迁移" in resp.json()["detail"]


def test_outlet_helpers_strip_and_block() -> None:
    payload = {
        "a": {"gross_profit_cents": 1, "keep": 2},
        "b": [{"unit_cost_cents": 3}, "plain"],
        "c": "text",
    }
    cleaned, removed = distill_routes.strip_forbidden_keys(payload, ("gross_profit", "unit_cost"))
    assert cleaned == {"a": {"keep": 2}, "b": [{}, "plain"], "c": "text"}
    assert sorted(removed) == ["gross_profit_cents", "unit_cost_cents"]
    assert distill_routes.enforce_role_safe({"gross_margin_pct": 1.5}, "ops") == {}
    assert distill_routes.enforce_role_safe({"gross_margin_pct": 1.5}, "boss") == {"gross_margin_pct": 1.5}
    assert distill_routes._redact_sensitive_text({"x": ["成本 10 元", "正常文案"]}) == {
        "x": ["", "正常文案"]
    }
    for code in distill_routes.FEEDBACK_CODES:
        assert code in {
            "restock_now",
            "stock_plenty",
            "bought_elsewhere",
            "switched_sku",
            "skip_today",
        }
    with pytest.raises(KeyError):
        distill_routes.resolve_distill_engine("not_a_real_engine_function")


def test_savepoint_helper_tolerates_unbound_session() -> None:
    visited = False
    with distill_routes._engine_savepoint(Session()):
        visited = True
    assert visited is True


# ── bootstrap 页签暴露 ─────────────────────────────────────────────────────────


def _boot() -> BootstrapResponse:
    return BootstrapResponse(
        tenant_source="企业数据",
        role="ops",
        user_id="u_ops",
        is_demo=False,
        can_write_ontology=False,
        tabs=[
            TabDescriptor(id="overview", title="总览", stage="L1", status="ready"),
            TabDescriptor(id="products", title="商品(铺货&动销)", stage="L1", status="ready"),
            TabDescriptor(id="finance", title="财务(毛利与应收)", stage="L3", status="ready"),
        ],
        filters=FilterOptions(
            default_period_start="2026-12-01",
            default_period_end="2027-01-01",
            default_as_of_date="2026-12-18",
        ),
    )


def test_bootstrap_exposes_distill_tab_only_for_staff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cockpit_routes, "probe_distill_tab_status", lambda *_a, **_kw: "locked")
    boot = _boot()
    cockpit_routes._append_distill_tab(boot, None, None)  # type: ignore[arg-type]
    assert [tab.id for tab in boot.tabs] == ["overview", "products", "distill-insights", "finance"]
    assert boot.tabs[2].title == "商圈与卖进"
    assert boot.tabs[2].status == "locked"
    cockpit_routes._append_distill_tab(boot, None, None)  # type: ignore[arg-type]
    assert len(boot.tabs) == 4

    @contextlib.contextmanager
    def _fake_session(*_a: Any, **_kw: Any) -> Iterator[None]:
        yield None

    monkeypatch.setattr(cockpit_routes, "http_readonly_rls_session", _fake_session)
    monkeypatch.setattr(cockpit_routes, "app_engine", lambda: object())
    monkeypatch.setattr(cockpit_routes, "query_bootstrap", lambda *_a, **_kw: _boot())
    client = TestClient(create_app())

    monkeypatch.setattr(cockpit_routes, "resolve_viewer", lambda *_a, **_kw: _viewer("ops"))
    boot_json = client.get("/api/workbench/bootstrap").json()
    tabs = boot_json["tabs"]
    assert [tab["id"] for tab in tabs] == ["overview", "products", "distill-insights", "finance"]
    assert tabs[2] == {
        "id": "distill-insights",
        "title": "商圈与卖进",
        "stage": "L2",
        "status": "locked",
        "badge_count": 0,
        "badge_level": "none",
    }
    # 只读访问令牌标记随 bootstrap 下发（默认 False），手机端据此禁用反馈按钮
    assert boot_json["read_only_token"] is False
    assert _boot().read_only_token is False

    monkeypatch.setattr(cockpit_routes, "resolve_viewer", lambda *_a, **_kw: _viewer("sales"))
    sales_boot = client.get("/api/workbench/bootstrap").json()
    assert "distill-insights" not in {tab["id"] for tab in sales_boot["tabs"]}
    assert sales_boot["read_only_token"] is False

    monkeypatch.setattr(
        cockpit_routes, "resolve_viewer", lambda *_a, **_kw: _viewer("sales", read_only_token=True)
    )
    assert client.get("/api/workbench/bootstrap").json()["read_only_token"] is True


def test_probe_distill_tab_status(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(distill_routes, "_l1_ready", lambda *_a, **_kw: (True, []))
    assert distill_routes.probe_distill_tab_status(None, _viewer("boss")) == "ready"  # type: ignore[arg-type]
    monkeypatch.setattr(distill_routes, "_l1_ready", lambda *_a, **_kw: (False, ["std_products"]))
    assert distill_routes.probe_distill_tab_status(None, _viewer("boss")) == "locked"  # type: ignore[arg-type]


# ── 前端静态守卫 ───────────────────────────────────────────────────────────────


def _node() -> str:
    node = shutil.which("node")
    if not node:
        pytest.fail("前端行为测试要求本机安装 node（禁止静默跳过导致 0 覆盖假绿）")
    return node


def test_new_frontend_files_are_pure_dom_zero_emoji_zero_cdn() -> None:
    for rel in _NEW_JS:
        text = (_COCKPIT / rel).read_text(encoding="utf-8")
        for pattern in _FORBIDDEN_JS:
            assert not re.search(pattern, text, flags=re.IGNORECASE), f"{rel} 违规: {pattern}"
        assert _EMOJI_RE.search(text) is None, f"{rel} 禁止使用系统 Emoji"
        assert not re.search(r"https?://", text.replace(_SVG_NS, "")), f"{rel} 存在外网地址"
        assert "textContent" in text
        assert "createElement" in text

    for rel in ("distill_insights.css", "mobile/mobile.css"):
        css = (_COCKPIT / rel).read_text(encoding="utf-8")
        assert not re.search(r"url\s*\(\s*[\"']?https?://", css, flags=re.IGNORECASE)
        assert "@import" not in css
        assert not re.search(r"#000\b|#000000\b", css, flags=re.IGNORECASE), f"{rel} 禁止纯黑"
        assert _EMOJI_RE.search(css) is None
        assert "data-theme" in css or "var(--" in css


def test_html_wiring_and_app_integration() -> None:
    desktop = (_COCKPIT / "index.html").read_text(encoding="utf-8")
    assert "/static/cockpit/distill_insights.css" in desktop
    order = [
        "/static/cockpit/api.js",
        "/static/cockpit/target_profit.js",
        "/static/cockpit/distill_insights.js",
        "/static/cockpit/app.js",
    ]
    positions = [desktop.index(src) for src in order]
    assert positions == sorted(positions), "distill_insights.js 必须先于 app.js 加载"
    assert not re.search(r'<script(?![^>]*\bsrc=)[^>]*>', desktop, flags=re.IGNORECASE)

    app_src = (_COCKPIT / "app.js").read_text(encoding="utf-8")
    guard = 'global.SMBDistillInsights && typeof global.SMBDistillInsights.render === "function"'
    assert guard in app_src, "app.js 必须对商圈洞察组件做安全防御判断"
    assert '"/api/workbench/distill-insights"' in app_src
    assert '"distill-insights": "商圈与卖进"' in app_src
    assert '"distill-insights": svgIc(' in app_src
    assert '"distill-insights", "efficiency"' in app_src

    mobile_html = _MOBILE.joinpath("index.html").read_text(encoding="utf-8")
    assert not re.search(r'(?:src|href)\s*=\s*["\']https?://', mobile_html, flags=re.IGNORECASE)
    mobile_order = [
        "/static/cockpit/api.js",
        "/static/cockpit/mobile/mobile_ui.js",
        "/static/cockpit/mobile/mobile_visit_cards.js",
        "/static/cockpit/mobile/mobile_app.js",
    ]
    mobile_positions = [mobile_html.index(src) for src in mobile_order]
    assert mobile_positions == sorted(mobile_positions)

    mobile_app = _MOBILE.joinpath("mobile_app.js").read_text(encoding="utf-8")
    for pattern in _FORBIDDEN_JS:
        assert not re.search(pattern, mobile_app, flags=re.IGNORECASE), f"mobile_app.js 违规: {pattern}"
    assert "SMBMobileVisitCards" in mobile_app
    assert 'const VISIT_CARDS_VIEW = "visit-cards"' in mobile_app
    assert "!VIRTUAL_VIEWS.has(viewId)" in mobile_app


def test_all_touched_js_pass_node_syntax_check() -> None:
    node = _node()
    for rel in (
        "distill_insights.js",
        "app.js",
        "mobile/mobile_visit_cards.js",
        "mobile/mobile_app.js",
    ):
        proc = subprocess.run(
            [node, "--check", str(_COCKPIT / rel)], capture_output=True, text=True, check=False
        )
        assert proc.returncode == 0, f"{rel} JS 语法错误:\n{proc.stderr}"


def test_manifest_in_sync_and_pages_serve_versioned_assets() -> None:
    on_disk = json.loads(cockpit_assets.MANIFEST_PATH.read_text(encoding="utf-8"))
    assert on_disk == cockpit_assets.compute_cockpit_assets_manifest()
    for rel in _NEW_JS:
        assert rel in on_disk["files"]
        assert on_disk["files"][rel]
    build = on_disk["build_hash"]

    client = TestClient(create_app())
    desktop = client.get("/cockpit?demo=1")
    mobile = client.get("/cockpit/m?demo=1")
    assert desktop.status_code == 200
    assert mobile.status_code == 200
    assert f'/static/cockpit/distill_insights.js?v={build}"' in desktop.text
    assert f'/static/cockpit/distill_insights.css?v={build}"' in desktop.text
    assert f'/static/cockpit/mobile/mobile_visit_cards.js?v={build}"' in mobile.text
    for asset in (
        "/static/cockpit/distill_insights.js",
        "/static/cockpit/distill_insights.css",
        "/static/cockpit/mobile/mobile_visit_cards.js",
    ):
        served = client.get(f"{asset}?v={build}")
        assert served.status_code == 200
        assert "no-cache" in served.headers.get("cache-control", "").lower()


# ── 前端运行时回归（Node 沙盒，假 DOM 一旦写入 HTML 字符串即抛错）────────────────


_FAKE_DOM_JS = r"""
class FakeNode {
  constructor(tag, ns) {
    // 与真实 DOM 一致：HTML 标签名大写，SVG 标签保留大小写
    this.tagName = ns ? tag : String(tag).toUpperCase();
    this.namespace = ns || "";
    this.childNodes = [];
    this.parentNode = null;
    this.attrs = {};
    this.listeners = {};
    this.style = {};
    this.dataset = {};
    this.value = "";
    this.disabled = false;
    this.checked = false;
    this.selected = false;
    this._text = "";
    this._cls = new Set();
    // 与真实 DOM 一致：input.type 属性会反映到 type 属性
    Object.defineProperty(this, "type", {
      get() { return this.attrs.type || ""; },
      set(v) { this.attrs.type = String(v); },
    });
    if (this.tagName === "SELECT") {
      // 与真实 DOM 一致：select.value 取当前选中 option，未显式选中时取第一项
      Object.defineProperty(this, "value", {
        get() {
          const opts = this.childNodes.filter((c) => c.tagName === "OPTION");
          const hit = opts.find((o) => o.selected);
          return hit ? hit.value : (opts[0] ? opts[0].value : "");
        },
        set(v) {
          this.childNodes.forEach((o) => {
            if (o.tagName === "OPTION") o.selected = o.value === String(v);
          });
        },
      });
    }
  }
  get className() { return Array.from(this._cls).join(" "); }
  set className(v) { this._cls = new Set(String(v).split(/\s+/).filter(Boolean)); }
  _syncClass() { this.attrs.class = Array.from(this._cls).join(" "); }
  get classList() {
    const self = this;
    const sync = () => self._syncClass();
    return {
      add(...cs) { cs.forEach((c) => self._cls.add(c)); sync(); },
      remove(...cs) { cs.forEach((c) => self._cls.delete(c)); sync(); },
      toggle(c, f) {
        const on = f === undefined ? !self._cls.has(c) : Boolean(f);
        if (on) self._cls.add(c); else self._cls.delete(c);
        sync();
        return on;
      },
      contains(c) { return self._cls.has(c); },
    };
  }
  get textContent() { return this._text + this.childNodes.map((c) => c.textContent).join(""); }
  set textContent(v) {
    this.childNodes.forEach((c) => { c.parentNode = null; });
    this.childNodes = [];
    this._text = String(v);
  }
  get firstChild() { return this.childNodes[0] || null; }
  appendChild(c) {
    if (!c) return c;
    if (c.tagName === "#FRAGMENT") {
      c.childNodes.slice().forEach((x) => this.appendChild(x));
      c.childNodes = [];
      return c;
    }
    if (c.parentNode) c.parentNode.childNodes = c.parentNode.childNodes.filter((x) => x !== c);
    c.parentNode = this;
    this.childNodes.push(c);
    return c;
  }
  removeChild(c) {
    this.childNodes = this.childNodes.filter((x) => x !== c);
    if (c.parentNode === this) c.parentNode = null;
    return c;
  }
  insertBefore(c, ref) {
    if (c.tagName === "#FRAGMENT") {
      c.childNodes.slice().forEach((x) => this.insertBefore(x, ref));
      c.childNodes = [];
      return c;
    }
    if (c.parentNode) c.parentNode.childNodes = c.parentNode.childNodes.filter((x) => x !== c);
    c.parentNode = this;
    const idx = ref ? this.childNodes.indexOf(ref) : -1;
    if (idx < 0) this.childNodes.push(c); else this.childNodes.splice(idx, 0, c);
    return c;
  }
  replaceChildren(...nodes) {
    this.childNodes.forEach((n) => { n.parentNode = null; });
    this.childNodes = [];
    this._text = "";
    nodes.forEach((n) => this.appendChild(n));
  }
  setAttribute(k, v) {
    this.attrs[k] = String(v);
    if (k === "class") this.className = String(v);
  }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  fire(ev, extra) {
    (this.listeners[ev] || []).slice().forEach((fn) => fn(Object.assign({
      target: this, currentTarget: this, preventDefault() {}, stopPropagation() {},
    }, extra || {})));
  }
  contains(other) {
    if (other === this) return true;
    return this.childNodes.some((c) => c.contains(other));
  }
  focus() {}
  getBoundingClientRect() { return { left: 10, top: 10, right: 28, bottom: 28 }; }
  set innerHTML(v) { throw new Error("unsafe HTML string assignment is forbidden"); }
}
function walk(node, fn) { fn(node); (node.childNodes || []).forEach((c) => walk(c, fn)); }
function byCls(node, cls) {
  const out = [];
  walk(node, (n) => { if (n._cls && n._cls.has(cls)) out.push(n); });
  return out;
}
function hasCls(node, cls) { return Boolean(node._cls && node._cls.has(cls)); }
function textOf(node) { return node.textContent; }
function find(node, pred) {
  const out = [];
  walk(node, (n) => { if (pred(n)) out.push(n); });
  return out;
}
function check(cond, msg) { if (!cond) throw new Error(msg); }
function tick() { return new Promise((r) => setTimeout(r, 10)); }
"""

_DESKTOP_RUNTIME_JS = r"""
const fs = require("fs");
const vm = require("vm");
const modulePath = process.argv[1];
__FAKE_DOM__
const getCalls = [];
const postCalls = [];
const ctxCalls = [];
let reloads = 0;
const document = {
  body: new FakeNode("body"),
  createElement: (t) => new FakeNode(t),
  createElementNS: (ns, t) => new FakeNode(t, ns),
  createDocumentFragment: () => new FakeNode("#FRAGMENT"),
  createTextNode: (t) => { const n = new FakeNode("#TEXT"); n._text = String(t); return n; },
  getElementById: () => null,
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener: () => {},
};
const window = {
  innerWidth: 1280,
  innerHeight: 800,
  location: { search: "" },
  SMBAPI: {
    get: async (path, params) => {
      getCalls.push({ path, params });
      return {
        availability: { status: "ready", missing_tables: [], unlock_hint: "" },
        stores: [{ customer_id: 11, customer_name: "门店甲", cards: [
          { card_kind: "store_churn", _ui: { title: "整店停购排查", kind_label: "整店停购排查",
            basis_text: "依据", opening_pitch: "话术", implicit_verified_28d: true } },
        ] }],
      };
    },
    post: async (path, body) => { postCalls.push({ path, body }); return { config: {} }; },
  },
};
window.window = window;
const sandbox = { window, document, console, setTimeout };
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(modulePath, "utf8"), sandbox);
const DS = window.SMBDistillInsights;

const point = (id, sku, name, kind, x, y, size) => ({
  product_id: id, sku, product_name: name, quadrant: kind,
  _ui: { label: name, product_id: id, sku, quadrant: kind, x, y, size_value: size, facts: [
    { label: "账面净毛利率", kind: "pct", value: y },
  ] },
});
const rowUi = (o) => Object.assign({
  customer_name: "", area_label: "", days_since_last: null, median_interval_days: null,
  extra_grace_days: 0, latest_doc_no: "", latest_doc_ref: "", latest_order_date: "",
  basis_text: "", gap_summary: "", noise_reason: "", gap_gp_cents: null, gap_qty: null,
  suggested_action: "", ar_blocked: null,
}, o);
const sample = {
  tab: "distill-insights",
  availability: { status: "ready", missing_tables: [], unlock_hint: "" },
  period: { period_start: "2026-11-19", period_end: "2026-12-19", as_of_date: "2026-12-18" },
  role: "boss", include_financial: true, metric_basis: "margin",
  engine: { insights: "ready", health_gate: "ready", anti_gaming: "ready", context_config: "ready" },
  kpi: { peer_gap_store_count: 2, true_churn_store_count: 1, muted_noise_store_count: 1,
    store_total: 4, downgraded_rep_count: 1, peer_gap_value_cents: 1234500, peer_gap_qty: null },
  quadrant: {
    points: [
      point(1, "SKU-A", "清润绿茶", "star_pillar", 72, 21.5, 900000),
      point(2, "SKU-B", "压榨花生油", "high_potential", 30, 24, 400000),
      point(3, "SKU-C", "礼盒装坚果", "volume_traffic", 80, 8, 200000),
      point(4, "SKU-D", "临期果汁", "loss_isolated", 55, null, 50000),
      point(5, "SKU-E", "新到饼干", "unverified_cost", null, null, null),
    ],
    summary: { star_pillar: 1, high_potential: 1, volume_traffic: 1, loss_isolated: 1, unverified_cost: 1 },
    x_median: 55, y_median: 15,
    axis_labels: { x: "同群铺市广度", y: "账面净毛利率" },
  },
  triage: { rows: [
    { triage_kind: "true_churn", gap_product_names: ["清润绿茶"], _ui: rowUi({
      customer_id: 11, customer_name: "<img src=x onerror=alert(1)>", area_label: "高原古城片区",
      triage_kind: "true_churn", days_since_last: 62, median_interval_days: 21, latest_doc_no: "SO-1",
      latest_doc_ref: "sales_order:SO-1", latest_order_date: "2026-10-17", basis_text: "超过自身进货节奏",
      gap_summary: "清润绿茶", gap_gp_cents: 300000, suggested_action: "优先回访" }) },
    { triage_kind: "peer_gap", _ui: rowUi({ customer_id: 12, customer_name: "城东便利店",
      area_label: "城东社区片区", triage_kind: "peer_gap", days_since_last: 18, median_interval_days: 20,
      gap_summary: "压榨花生油", gap_gp_cents: 45000 }) },
    { triage_kind: "muted_noise", _ui: rowUi({ customer_id: 13, customer_name: "江城写字楼超市",
      area_label: "江城写字楼片区", triage_kind: "muted_noise", days_since_last: 40, median_interval_days: 22,
      extra_grace_days: 5, noise_reason: "区县连续大雨" }) },
    { triage_kind: "peer_gap", _ui: rowUi({ customer_id: 14, customer_name: "环海文旅商店",
      area_label: "环海文旅片区", triage_kind: "peer_gap", days_since_last: 25, median_interval_days: 24,
      gap_summary: "清润绿茶、压榨花生油", ar_blocked: true }) },
  ], summary: { peer_gap: 2, true_churn: 1, muted_noise: 1 } },
  health_gate: { cost_trust_tier: "book_verified", notes: [], metrics: [], checks: [
    { code: "cost_rows", label: "成本行覆盖率", status: "pass", detail: "", value: 93.2 },
    { code: "zero_price", label: "零价赠品与返利折让占比", status: "warn", detail: "返利折让偏高", value: 18,
      value_kind: "num" },
    { code: "rep_assign", label: "外勤业务员有效归属率", status: "pass", detail: "", value: 88,
      value_kind: "pct", facts: [
        { label: "外勤业务员有效归属率", kind: "pct", value: 88 },
        { label: "外勤下单数", kind: "num", value: 50 },
      ] },
  ] },
  anti_gaming: { fallback_window_days: 28, downgraded_count: 1, reps: [
    { rep_user_id: "rep-1", _ui: { rep_user_id: "rep-1", rep_name: "王建国", muted_count: 3,
      total_count: 4, muted_ratio_pct: 75, downgraded: true, verified_28d_count: null } },
    { rep_user_id: "rep-2", _ui: { rep_user_id: "rep-2", rep_name: "李春兰", muted_count: 1,
      total_count: 5, muted_ratio_pct: 20, downgraded: false, verified_28d_count: 2 } },
  ] },
  area_context_configs: [{ config_id: 1, area_key: "高原古城片区", zone_type: "community",
    county_adcode: "530102", festival_pack_code: "east_central_monsoon", enabled_festivals: ["火把节"],
    rain_grace_enabled: true, weather_temp_weight_locked: true, updated_at: "2026-12-01T00:00:00" }],
  // 后端下发的区域气候节庆包目录（引擎离线节庆包为准），配置弹窗据此渲染下拉与多选
  festival_pack_catalog: { source: "engine", packs: [
    { code: "east_central_monsoon", name: "东中部季风区", description: "梅雨与盛夏集中降雨", optional_festivals: [
      { key: "university_winter_vacation", name: "高校寒假窗口", months: [1, 2], grace_days: 2 },
      { key: "university_summer_vacation", name: "高校暑假窗口", months: [7, 8], grace_days: 2 },
      { key: "market_day", name: "赶集日", months: [], grace_days: 0 } ] },
    { code: "south_coastal_typhoon", name: "南部沿海台风区", description: "夏秋台风季降雨集中", optional_festivals: [
      { key: "typhoon_season", name: "台风季窗口", months: [7, 8, 9], grace_days: 3 } ] },
    { code: "north_severe_winter", name: "北部严寒越冬区", description: "冬季严寒与降雪影响配送", optional_festivals: [
      { key: "severe_winter", name: "严寒越冬窗口", months: [12, 1], grace_days: 3 } ] },
    { code: "plateau_dry_wet_tourism", name: "高原干湿季文旅区", description: "干湿季分明", optional_festivals: [
      { key: "march_street_fair", name: "三月街", months: [4], grace_days: 2 },
      { key: "torch_festival", name: "火把节", months: [7, 8], grace_days: 2 } ] },
  ] },
  can_write_config: true,
  insights_meta: {}, notice: "",
};

function dataRows() {
  const table = byCls(container, "ds-table")[0];
  const tbody = find(table, (n) => n.tagName === "TBODY")[0];
  return tbody.childNodes.filter((tr) => !byCls(tr, "ds-empty").length);
}
function segButton(label) {
  return byCls(container, "ds-seg-btn").find((b) => textOf(b).indexOf(label) >= 0);
}
const ctx = {
  reload: () => { reloads += 1; },
  isDemo: false, role: "boss",
  openDetailLink: (ref) => ctxCalls.push(ref),
  openLockedTabGuide: () => ctxCalls.push("guide"),
};
const envelope = (data, status) => ({
  tab: "distill-insights",
  availability: { status, missing_tables: [], unlock_hint: data.availability.unlock_hint },
  data,
  disclosure: { cutoff_at: "2026-12-18T08:00:00+08:00", caliber_note: "口径", note: "" },
});
const container = new FakeNode("main");
DS.render(container, envelope(sample, "ready"), ctx);
const all = textOf(container);
check(byCls(container, "ds-kpi").length === 4, "expected 4 KPI cards");
check(byCls(container, "ds-kpi")[0].childNodes.every((c) => c.tagName === "DIV"), "kpi structure");
check(all.indexOf("同商圈可补空间") >= 0 && all.indexOf("可补毛利额约 ¥1.23万") >= 0, "kpi gap");
check(all.indexOf("真停购高危抢救老店") >= 0, "kpi churn");
check(byCls(container, "ds-kpi")[1].childNodes.some((c) => hasCls(c, "is-danger")), "churn red digits");
check(all.indexOf("节庆 / 大雨排噪免打扰") >= 0, "kpi muted");
check(all.indexOf("五连数据体检与气候定级") >= 0 && all.indexOf("2 / 3 项通过") >= 0, "kpi health");
check(all.indexOf("跨年气温加权已自动锁定零权重") >= 0, "weather lock note");
check(all.indexOf("1 人已降权") >= 0 && all.indexOf("已降权 · 回退 28 天实单核验") >= 0, "anti gaming");
check(all.indexOf("五连数据体检") >= 0 && all.indexOf("零价赠品与返利折让占比") >= 0, "health checks");
check(all.indexOf("外勤业务员有效归属率 88.0%") >= 0 && all.indexOf("外勤下单数 50") >= 0, "health facts formatted");
check(all.indexOf("返利折让偏高 · 现值 18") >= 0 && all.indexOf("现值 18.0%") === -1, "count value never shown as percent");
check(all.indexOf("同商圈缺口：清润绿茶") >= 0, "churn row carries peer gap line");
check(all.indexOf("东中部季风区") >= 0 && all.indexOf("启用节庆 火把节") >= 0, "config row shows pack label");
check(all.indexOf("高原古城片区") >= 0 && all.indexOf("气温加权已锁定") >= 0, "config rows");
check(byCls(container, "ds-quad-chip").length === 5, "quadrant summary chips");

const svg = byCls(container, "ds-quadrant")[0];
const svgTexts = find(svg, (n) => n.tagName === "text").map((n) => n.textContent);
check(svgTexts.indexOf("负毛利亏损隔离区 · 硬锁禁推") >= 0, "loss zone label");
check(svgTexts.indexOf("高毛利 · 铺市不足") >= 0 && svgTexts.indexOf("广铺市 · 高毛利") >= 0, "top corners");
check(svgTexts.indexOf("薄利 · 小众品") >= 0 && svgTexts.indexOf("广铺市 · 薄利走量") >= 0, "bottom corners");
check(svgTexts.indexOf("成本待核 · 暂不判毛利") >= 0, "unverified zone");
const bubbles = find(svg, (n) => hasCls(n, "ds-qz-bubble"));
check(bubbles.length === 5, "expected 5 bubbles, got " + bubbles.length);
check(bubbles.filter((b) => hasCls(b, "ds-qz-k-loss_isolated")).length === 1, "loss bubble class");
check(bubbles.every((b) => b.namespace === "http://www.w3.org/2000/svg"), "svg namespace");

check(dataRows().length === 4, "4 triage rows");
check(all.indexOf("<img src=x onerror=alert(1)>") >= 0, "xss text preserved as text");
check(find(container, (n) => n.tagName === "IMG").length === 0, "xss must not create elements");
check(byCls(container, "ds-doc-link").length === 1, "doc link");
check(byCls(container, "ds-seg-btn").length === 4, "segments");

const greenBubble = bubbles.find((b) => (b.attrs["aria-label"] || "").indexOf("清润绿茶") === 0);
greenBubble.fire("click");
check(dataRows().length === 2, "bubble click filters table to 2 rows, got " + dataRows().length);
check(byCls(container, "ds-selected-bar").length === 1, "selected bar");
const clearBtn = byCls(container, "ds-selected-bar")[0].childNodes.find((n) => n.tagName === "BUTTON");
clearBtn.fire("click");
check(dataRows().length === 4, "clear filter restores rows");

segButton("真停购抢救").fire("click");
check(dataRows().length === 1 && textOf(dataRows()[0]).indexOf("<img src=x") >= 0, "segment churn");
segButton("节庆雨季已排噪").fire("click");
check(dataRows().length === 1 && textOf(dataRows()[0]).indexOf("江城写字楼超市") >= 0, "segment muted");
segButton("全部").fire("click");
check(dataRows().length === 4, "segment all");

const search = find(container, (n) => n.tagName === "INPUT" && n.attrs.type === "search")[0];
search.value = "环海";
search.fire("input");
check(dataRows().length === 1 && textOf(dataRows()[0]).indexOf("欠款暂缓铺货") >= 0, "search + ar badge");
search.value = "SO-1";
search.fire("input");
check(dataRows().length === 1 && textOf(dataRows()[0]).indexOf("SO-1") >= 0, "search by doc no");
search.value = "";
search.fire("input");
check(dataRows().length === 4, "search cleared");

byCls(container, "ds-doc-link")[0].fire("click");
check(ctxCalls.indexOf("sales_order:SO-1") >= 0, "doc link opens original order");

const previewBtn = find(container, (n) => n.tagName === "BUTTON" && textOf(n) === "预览该店手机三卡")[0];
previewBtn.fire("click");
check(getCalls.length === 1, "preview should fetch visit cards");
check(getCalls[0].path === "/api/workbench/distill-visit-cards" && getCalls[0].params.customer_id === 11, "preview params");
(async () => {
  await tick();
  const modal = byCls(document.body, "ds-modal")[0];
  check(Boolean(modal), "preview modal mounted");
  check(textOf(modal).indexOf("一店三卡（整店异常已归并） · 共 1 张") >= 0, "preview header");
  check(textOf(modal).indexOf("进店直接这样开口") >= 0, "preview pitch");
  check(byCls(modal, "ds-card").length === 1, "preview card");

  const addBtn = byCls(container, "ds-btn").find((n) => textOf(n) === "新增片区配置");
  check(Boolean(addBtn) && addBtn.disabled === false, "ops/boss can add config");
  addBtn.fire("click");
  let cfgModal = byCls(document.body, "ds-modal")[0];
  let saveBtn = byCls(cfgModal, "ds-btn-primary")[0];
  saveBtn.fire("click");
  await tick();
  check(textOf(cfgModal).indexOf("请填写片区名称") >= 0, "area required");
  const areaInput = find(cfgModal, (n) => n.tagName === "INPUT" && n.attrs.list === "ds-area-options")[0];
  areaInput.value = "高原古城片区";
  // 新表单：区域气候节庆包下拉 + 白名单标准节庆多选，自由文本输入已移除
  let packSel = find(cfgModal, (n) => n.tagName === "SELECT" && n.attrs["aria-label"] === "区域气候节庆包")[0];
  check(Boolean(packSel) && packSel.value === "east_central_monsoon", "default festival pack");
  check(
    textOf(cfgModal).indexOf("东中部季风区") >= 0 && textOf(cfgModal).indexOf("梅雨与盛夏集中降雨") >= 0,
    "pack label and description",
  );
  check(
    packSel.childNodes.filter((n) => n.tagName === "OPTION").length === 4,
    "four regional climate packs selectable",
  );
  check(find(cfgModal, (n) => n.tagName === "INPUT" && n.attrs.placeholder).length === 0, "no free-text festival input");
  const festBoxes = () => byCls(cfgModal, "ds-fest-check");
  check(festBoxes().length === 3, "east_central_monsoon lists 3 standard optional festivals");
  check(
    festBoxes().every((b) => b.checked === false && b.attrs.type === "checkbox"),
    "no festival checked by default",
  );
  check(textOf(cfgModal).indexOf("未勾选则不额外指定节庆") >= 0, "empty selection hint");
  check(
    textOf(cfgModal).indexOf("高校寒假窗口") >= 0 && textOf(cfgModal).indexOf("1、2 月 · 顺延 2 天") >= 0,
    "festival meta",
  );
  saveBtn.fire("click");
  await tick();
  check(postCalls.length === 1, "config posted");
  check(postCalls[0].path === "/api/workbench/distill-context-config", "config path");
  check(postCalls[0].body.area_key === "高原古城片区", "config area");
  check(postCalls[0].body.zone_type === "community", "config zone default");
  check(postCalls[0].body.festival_pack_code === "east_central_monsoon", "default pack posted");
  check(JSON.stringify(postCalls[0].body.enabled_festivals) === "[]", "unchecked festivals post empty array");
  check(postCalls[0].body.rain_grace_enabled === true, "rain grace");
  check(!("weather_temp_weight_locked" in postCalls[0].body), "weather lock never posted");
  check(reloads === 1, "reload after save");
  check(byCls(document.body, "ds-modal").length === 0, "modal closed");

  // 修改已保存配置：已保存的「火把节」不在东中部季风区标准项里，按已保存项回显且可移除
  const editBtn = byCls(container, "ds-btn").find((n) => textOf(n) === "修改");
  check(Boolean(editBtn) && editBtn.disabled === false, "boss can edit config");
  editBtn.fire("click");
  cfgModal = byCls(document.body, "ds-modal")[0];
  saveBtn = byCls(cfgModal, "ds-btn-primary")[0];
  packSel = find(cfgModal, (n) => n.tagName === "SELECT" && n.attrs["aria-label"] === "区域气候节庆包")[0];
  check(textOf(cfgModal).indexOf("已保存 火把节") >= 0, "saved custom festival echoed");
  check(byCls(cfgModal, "ds-chip").length === 1, "saved custom festival is a removable chip");
  check(festBoxes().every((b) => b.checked === false), "saved custom code checks no box");
  festBoxes()[0].checked = true;
  festBoxes()[0].fire("change");
  check(textOf(cfgModal).indexOf("已启用 2 项节庆") >= 0, "selection hint counts checked plus saved");
  // 切换节庆包：标准选项随包切换，原勾选转为「已保存」项保留
  packSel.value = "plateau_dry_wet_tourism";
  packSel.fire("change");
  check(festBoxes().length === 2, "options follow the selected pack");
  check(textOf(cfgModal).indexOf("干湿季分明") >= 0, "pack description follows selection");
  check(byCls(cfgModal, "ds-chip").length === 2, "previous choices kept as saved chips after pack switch");
  check(
    byCls(cfgModal, "ds-fest-check").map((b) => b.value).join("|") === "march_street_fair|torch_festival",
    "plateau pack standard keys",
  );
  check(textOf(cfgModal).indexOf("4 月 · 顺延 2 天") >= 0, "festival meta follows pack");
  festBoxes()[1].checked = true;
  byCls(cfgModal, "ds-chip-x").slice().forEach((x) => x.fire("click"));
  check(byCls(cfgModal, "ds-chip").length === 0 && textOf(cfgModal).indexOf("已启用 1 项节庆") >= 0, "chips removed");
  saveBtn.fire("click");
  await tick();
  check(postCalls.length === 2, "edit posted");
  check(postCalls[1].body.festival_pack_code === "plateau_dry_wet_tourism", "selected pack posted");
  check(JSON.stringify(postCalls[1].body.enabled_festivals) === '["torch_festival"]', "only checked standard keys posted");

  // 异常兜底：空值、占位串、无中文业务说明一律回退固定文案，绝不直出 null / undefined
  const okPost = window.SMBAPI.post;
  const okGet = window.SMBAPI.get;
  editBtn.fire("click");
  cfgModal = byCls(document.body, "ds-modal")[0];
  saveBtn = byCls(cfgModal, "ds-btn-primary")[0];
  for (const bad of [null, undefined, {}, new Error("undefined"), new Error("[object Object]"), new Error("HTTP 500"), "null"]) {
    window.SMBAPI.post = async () => { throw bad; };
    saveBtn.fire("click");
    await tick();
    check(textOf(cfgModal).indexOf("操作未完成，请稍后重试") >= 0, "fallback error text for " + String(bad));
    check(textOf(cfgModal).indexOf("undefined") === -1 && textOf(cfgModal).indexOf("[object") === -1, "raw placeholder never shown");
  }
  window.SMBAPI.post = async () => { throw new Error("只读 API 令牌禁止执行保存片区节庆与雨季排噪配置"); };
  saveBtn.fire("click");
  await tick();
  check(textOf(cfgModal).indexOf("只读 API 令牌禁止执行") >= 0, "chinese business message preserved");
  window.SMBAPI.post = okPost;
  DS.closeOverlays();
  window.SMBAPI.get = async () => { throw null; };
  find(container, (n) => n.tagName === "BUTTON" && textOf(n) === "预览该店手机三卡")[0].fire("click");
  await tick();
  const errModal = byCls(document.body, "ds-modal")[0];
  check(
    textOf(errModal).indexOf("操作未完成，请稍后重试") >= 0 && textOf(errModal).indexOf("null") === -1,
    "preview error fallback",
  );
  DS.closeOverlays();
  window.SMBAPI.get = okGet;

  // 只读访问令牌：写按钮保留但禁用并给出中文原因，点击不再打开弹窗
  const roBox = new FakeNode("main");
  DS.render(roBox, envelope(sample, "ready"), { isDemo: false, role: "boss", readOnlyToken: true });
  const roAdd = byCls(roBox, "ds-btn").find((n) => textOf(n) === "新增片区配置");
  check(Boolean(roAdd) && roAdd.disabled === true && roAdd.title === "只读访问令牌不可提交", "read-only add disabled");
  check(textOf(roBox).indexOf("只读访问令牌不可提交") >= 0, "read-only hint shown");
  const roEdit = byCls(roBox, "ds-btn").find((n) => textOf(n) === "修改");
  check(Boolean(roEdit) && roEdit.disabled === true && roEdit.title === "只读访问令牌不可提交", "read-only edit disabled");
  roAdd.fire("click");
  check(byCls(document.body, "ds-modal").length === 0, "read-only click never opens modal");
  // 服务端判定不可写（can_write_config=false）且岗位本身可写：同样按只读令牌处理
  const roPayload = JSON.parse(JSON.stringify(sample));
  roPayload.can_write_config = false;
  const roBox2 = new FakeNode("main");
  DS.render(roBox2, envelope(roPayload, "ready"), { isDemo: false, role: "ops" });
  check(
    byCls(roBox2, "ds-btn").find((n) => textOf(n) === "新增片区配置").disabled === true,
    "server flag disables add",
  );
  // 不可写岗位（财务）不是只读令牌：保持「只读」徽标，不渲染禁用按钮
  const finPayload = JSON.parse(JSON.stringify(sample));
  finPayload.can_write_config = false;
  const finBox = new FakeNode("main");
  DS.render(finBox, envelope(finPayload, "ready"), { isDemo: false, role: "finance" });
  check(
    !byCls(finBox, "ds-btn").some((n) => textOf(n) === "新增片区配置" || textOf(n) === "修改"),
    "finance keeps read-only badge",
  );
  check(textOf(finBox).indexOf("只读访问令牌不可提交") === -1, "finance is not a read-only token");

  const opsPayload = JSON.parse(JSON.stringify(sample));
  opsPayload.role = "ops"; opsPayload.include_financial = false; opsPayload.metric_basis = "carton";
  opsPayload.kpi = Object.assign(opsPayload.kpi, { peer_gap_value_cents: null, peer_gap_qty: 12.5 });
  opsPayload.triage.rows.forEach((r) => { r._ui.gap_gp_cents = 900000; });
  // 箱数口径：成本待核品只要有铺市率 × 复购率坐标就照常落点，不进无坐标隔离带
  opsPayload.quadrant.points[4]._ui.x = 60;
  opsPayload.quadrant.points[4]._ui.y = 30;
  opsPayload.quadrant.points[4]._ui.size_value = 12;
  opsPayload.quadrant.points.push(point(6, "SKU-F", "新到饼干", "unverified_cost", 70, 20, 9));
  const opsBox = new FakeNode("main");
  DS.render(opsBox, envelope(opsPayload, "ready"), { isDemo: false, role: "ops" });
  const opsText = textOf(opsBox);
  check(opsText.indexOf("箱数口径") >= 0 && opsText.indexOf("毛利口径") === -1, "ops carton badge");
  check(opsText.indexOf("可补约 12.5 箱") >= 0, "ops carton sub");
  check(opsText.indexOf("¥") === -1, "ops view must not show money");
  check(byCls(opsBox, "ds-btn").some((n) => textOf(n) === "新增片区配置"), "ops can write config");
  const opsSvg = byCls(opsBox, "ds-quadrant")[0];
  const opsSvgTexts = find(opsSvg, (n) => n.tagName === "text").map((n) => n.textContent);
  check(
    find(opsSvg, (n) => hasCls(n, "ds-qz-bubble")).length === 6,
    "carton view plots unverified_cost points with coordinates",
  );
  check(opsSvgTexts.indexOf("成本待核 · 暂不判毛利") === -1, "no unverified band in carton view");
  check(opsSvgTexts.indexOf("复购活跃 · 铺市不足") >= 0, "carton view uses repurchase axis labels");
  check(opsSvgTexts.indexOf("负毛利亏损隔离区 · 硬锁禁推") >= 0, "loss band stays in carton view");

  const salesBox = new FakeNode("main");
  DS.render(salesBox, envelope(sample, "ready"), { isDemo: true, role: "boss" });
  check(!byCls(salesBox, "ds-btn").some((n) => textOf(n) === "新增片区配置"), "demo read-only");

  const disabledPayload = JSON.parse(JSON.stringify(sample));
  disabledPayload.metric_basis = "cost_disabled";
  const disabledBox = new FakeNode("main");
  DS.render(disabledBox, envelope(disabledPayload, "partial"), ctx);
  check(textOf(disabledBox).indexOf("毛利轴已禁用：成本行覆盖不足，不以 0 冒充毛利") >= 0, "cost disabled");

  const pendingBox = new FakeNode("main");
  DS.render(pendingBox, envelope({ availability: { status: "engine_pending", unlock_hint: "尚未就绪" },
    notice: "尚未就绪", kpi: {}, quadrant: { points: [] }, triage: { rows: [] } }, "partial"), ctx);
  const pendingText = textOf(pendingBox);
  check(pendingText.indexOf("计算组件尚未就绪") >= 0 && pendingText.indexOf("尚未就绪") >= 0, "pending notice");
  const pendingVals = byCls(pendingBox, "ds-kpi-val").map((n) => textOf(n));
  check(pendingVals[0] === "—" && pendingVals[1] === "—" && pendingVals[2] === "—", "pending shows dash not zero");

  const lockedBox = new FakeNode("main");
  DS.render(lockedBox, envelope(
    { availability: { status: "locked", unlock_hint: "请先导入销售订单" } }, "locked"), ctx);
  check(textOf(lockedBox).indexOf("请先导入销售订单") >= 0, "locked hint");
  find(lockedBox, (n) => n.tagName === "BUTTON")[0].fire("click");
  check(ctxCalls.indexOf("guide") >= 0, "locked guide action");

  // P2：进货中位间隔为 0 或负数时统一渲染「—」，绝不显示「0 天」
  const oddIntervalPayload = JSON.parse(JSON.stringify(sample));
  oddIntervalPayload.triage.rows[1]._ui.median_interval_days = 0;
  oddIntervalPayload.triage.rows[2]._ui.median_interval_days = -3;
  const oddBox = new FakeNode("main");
  DS.render(oddBox, envelope(oddIntervalPayload, "ready"), ctx);
  const oddTbody = find(byCls(oddBox, "ds-table")[0], (n) => n.tagName === "TBODY")[0];
  const oddRows = oddTbody.childNodes.filter((tr) => textOf(tr).indexOf("城东便利店") >= 0
    || textOf(tr).indexOf("江城写字楼超市") >= 0);
  check(oddRows.length === 2, "non-positive interval rows rendered");
  check(textOf(oddRows[0].childNodes[4]) === "—", "zero median interval shows dash, got "
    + textOf(oddRows[0].childNodes[4]));
  check(textOf(oddRows[1].childNodes[4]).indexOf("—") === 0
    && textOf(oddRows[1].childNodes[4]).indexOf("-3 天") === -1, "negative median interval shows dash");

  check(DS.buildRequestParams({ period_start: "a" }, { demo_role_focus: "ops" }).demo_role_focus === "ops", "params");
  find(opsBox, (n) => n.tagName === "BUTTON" && textOf(n) === "预览该店手机三卡")[0].fire("click");
  await tick();
  check(byCls(document.body, "ds-modal").length === 1, "preview modal reopened");
  DS.closeOverlays();
  check(byCls(document.body, "ds-modal").length === 0, "closeOverlays removes modal");
  DS.resetTransientState();
  console.log("WO58_DESKTOP_RUNTIME_OK");
})().catch((e) => { console.error(e); process.exit(1); });
"""


def test_desktop_distill_view_runtime_in_node() -> None:
    script = _DESKTOP_RUNTIME_JS.replace("__FAKE_DOM__", _FAKE_DOM_JS)
    proc = subprocess.run(
        [_node(), "-e", script, str(_COCKPIT / "distill_insights.js")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert "WO58_DESKTOP_RUNTIME_OK" in proc.stdout


_MOBILE_RUNTIME_JS = r"""
const fs = require("fs");
const vm = require("vm");
const apiPath = process.argv[1];
const uiPath = process.argv[2];
const cardsPath = process.argv[3];
__FAKE_DOM__
const getCalls = [];
const postCalls = [];
let failNext = false;
let failWith;        // 非 undefined 时下一次 GET 以该值 reject（异常兜底回归）
let nextPayload;     // 非 undefined 时下一次 GET 返回该载荷（服务端写权限标记回归）
let deferMode = false;
const deferGets = [];  // deferMode 下挂起的入口请求，由测试手动乱序 resolve
const document = {
  body: new FakeNode("body"),
  createElement: (t) => new FakeNode(t),
  createElementNS: (ns, t) => new FakeNode(t, ns),
  createDocumentFragment: () => new FakeNode("#FRAGMENT"),
  createTextNode: (t) => { const n = new FakeNode("#TEXT"); n._text = String(t); return n; },
  getElementById: () => null,
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener: () => {},
};
const window = {
  location: { origin: "http://127.0.0.1:19381", search: "?demo=1", href: "http://127.0.0.1:19381/m" },
  addEventListener: () => {},
  echarts: { init: () => ({ setOption() {}, resize() {}, dispose() {} }) },
};
window.window = window;
const sandbox = { window, document, console, setTimeout, clearTimeout, URL, URLSearchParams };
vm.createContext(sandbox);
for (const p of [apiPath, uiPath]) vm.runInContext(fs.readFileSync(p, "utf8"), sandbox);
window.SMBAPI.get = async (path, params) => {
  getCalls.push({ path, params });
  if (deferMode) {
    return new Promise((resolve, reject) => deferGets.push({ resolve, reject }));
  }
  if (failWith !== undefined) {
    const bad = failWith;
    failWith = undefined;
    throw bad;
  }
  if (nextPayload !== undefined) {
    const hit = nextPayload;
    nextPayload = undefined;
    return hit;
  }
  if (failNext) { failNext = false; throw new Error("服务暂不可用"); }
  return mobilePayload;
};
const okGet = window.SMBAPI.get;
window.SMBAPI.post = async (path, body) => { postCalls.push({ path, body }); return { accepted: true }; };
vm.runInContext(fs.readFileSync(cardsPath, "utf8"), sandbox);
const Cards = window.SMBMobileVisitCards;

const cardUi = (o) => Object.assign({ title: "跟进卡", card_kind: "routine_replenish",
  kind_label: "日常补货提醒", basis_text: "依据", opening_pitch: "话术", recommended_action: "",
  customer_id: 11, customer_name: "城东便利店", product_id: null, implicit_verified_28d: false }, o);
const mobilePayload = {
  availability: { status: "ready", missing_tables: [], unlock_hint: "" },
  as_of_date: "2026-12-18",
  scope: { mode: "sales_self", customer_id: null, rep_filter: null },
  stores: [
    { customer_id: 11, customer_name: "城东便利店", cards: [
      { card_kind: "store_churn", unit_cost_cents: 300, _ui: cardUi({
        title: "整店停购排查", card_kind: "store_churn", kind_label: "整店停购排查",
        basis_text: "上次进货后 45 天没回单", opening_pitch: "老板，好久没进货了，货架空了吧？" }) },
      { card_kind: "peer_gap", _ui: cardUi({ title: "同商圈都在卖的绿茶", card_kind: "peer_gap",
        kind_label: "同商圈补货缺口", basis_text: "周边同业态 8 家有 6 家在卖",
        opening_pitch: "这款绿茶隔壁都在卖，今天补两箱？", product_id: 5, implicit_verified_28d: true }) },
      { card_kind: "routine_replenish", _ui: cardUi({ title: "花生油日常补货",
        basis_text: "按你的进货节奏这周该补", opening_pitch: "花生油按老规矩来一箱？", product_id: 7 }) },
    ] },
    { customer_id: 12, customer_name: "江城写字楼超市", cards: [
      { card_kind: "peer_gap", _ui: cardUi({ title: "坚果礼盒缺口", card_kind: "peer_gap",
        kind_label: "同商圈补货缺口", basis_text: "同群 5 家有 4 家在卖",
        opening_pitch: "坚果礼盒摆到收银台旁边试试？", customer_id: 12, product_id: 9 }) },
    ] },
  ],
  store_count: 2, card_count: 4,
  feedback_codes: ["restock_now", "stock_plenty", "bought_elsewhere", "switched_sku", "skip_today"],
};

(async () => {
  check(Cards.VIEW_ID === "visit-cards" && Cards.TITLE === "顺路三卡", "module constants");
  const ctx = { boot: { role: "sales", is_demo: false }, activeView: "visit-cards", goTab: () => {} };
  const main = new FakeNode("main");
  await Cards.renderView(main, ctx);
  check(getCalls.length === 1 && getCalls[0].path === "/api/workbench/distill-visit-cards", "fetch cards");
  const text = textOf(main);
  check(text.indexOf("顺路三卡") >= 0 && text.indexOf("2 家店 · 4 张卡") >= 0, "section title");
  check(text.indexOf("一店三卡（整店异常已归并）") >= 0, "verdict title");
  check(text.indexOf("¥") === -1 && text.indexOf("毛利") === -1 && text.indexOf("成本") === -1, "zero money");
  const select = byCls(main, "m-vc-store-select")[0];
  check(Boolean(select) && select.childNodes.filter((n) => n.tagName === "OPTION").length === 2, "store dropdown");
  const cards = byCls(main, "m-vc-card");
  check(cards.length === 3, "first store shows 3 cards");
  cards.forEach((card) => {
    check(byCls(card, "m-vc-card-title").length === 1, "card title");
    check(byCls(card, "m-vc-kind").length === 1, "low-key kind tag");
    check(textOf(card).indexOf("为什么是这家") >= 0, "basis label");
    const pitch = byCls(card, "m-vc-pitch")[0];
    check(Boolean(pitch) && textOf(pitch).indexOf("进店直接这样开口") >= 0, "pitch box");
    const fb = byCls(card, "m-vc-fb")[0];
    const grid = byCls(card, "m-vc-fb-grid")[0];
    const gridButtons = grid.childNodes.filter((n) => n.tagName === "BUTTON");
    check(gridButtons.length === 4, "2x2 grid holds 4 buttons");
    check(gridButtons.map((b) => textOf(b)).join("|") === "当场要补|余货还多|从别处进|换品了", "grid labels");
    check(hasCls(gridButtons[0], "m-vc-fb-main"), "restock_now is highlighted primary");
    const skip = fb.childNodes.filter((n) => hasCls(n, "m-vc-fb-skip"));
    check(skip.length === 1 && textOf(skip[0]) === "今日顺路来不及，先跳过", "skip button");
    check(!grid.contains(skip[0]), "skip button sits outside the grid");
    check(byCls(fb, "m-vc-fb-btn").length === 5, "5 feedback buttons");
  });
  check(text.indexOf("28 天内有实单") >= 0, "verified badge");

  const firstCard = cards[0];
  const fbArea = byCls(firstCard, "m-vc-fb")[0];
  const restock = byCls(fbArea, "m-vc-fb-main")[0];
  restock.fire("click");
  check(postCalls.length === 1, "feedback posted");
  check(postCalls[0].path === "/api/workbench/distill-visit-cards/feedback", "feedback path");
  check(JSON.stringify(postCalls[0].body) === JSON.stringify({ customer_id: 11, product_id: null,
    card_kind: "store_churn", feedback_code: "restock_now", note: "" }), "feedback body");
  await tick();
  check(byCls(fbArea, "m-vc-fb-btn").every((b) => b.disabled), "all buttons disabled after submit");
  check(textOf(fbArea).indexOf("已记录：当场要补") >= 0, "done hint");
  check(hasCls(restock, "is-done"), "active button marked done");

  select.value = "12";
  select.fire("change");
  check(getCalls.length === 1, "store switch must not refetch");
  const secondCards = byCls(main, "m-vc-card");
  check(secondCards.length === 1 && textOf(secondCards[0]).indexOf("坚果礼盒缺口") >= 0, "second store painted");
  const peerSkip = byCls(secondCards[0], "m-vc-fb-skip")[0];
  peerSkip.fire("click");
  await tick();
  check(postCalls[1].body.feedback_code === "skip_today" && postCalls[1].body.product_id === 9, "skip feedback");

  const demoCtx = { boot: { role: "boss", is_demo: true }, activeView: "visit-cards", goTab: () => {} };
  const demoMain = new FakeNode("main");
  await Cards.renderView(demoMain, demoCtx);
  const demoButtons = byCls(demoMain, "m-vc-fb-btn");
  check(demoButtons.length > 0 && demoButtons.every((b) => b.disabled), "demo read-only buttons");
  check(textOf(demoMain).indexOf("演示模式只读") >= 0, "demo hint");

  failNext = true;
  const errMain = new FakeNode("main");
  await Cards.renderView(errMain, ctx);
  check(textOf(errMain).indexOf("无法加载「顺路三卡」") >= 0, "error box");
  check(textOf(errMain).indexOf("服务暂不可用") >= 0, "chinese business error preserved");

  // 异常兜底：空值、占位串、无中文业务说明一律回退固定文案，绝不直出 null / undefined
  for (const bad of [null, {}, new Error("undefined"), new Error("[object Object]"), new Error("Network Error")]) {
    failWith = bad;
    const badMain = new FakeNode("main");
    await Cards.renderView(badMain, ctx);
    const badText = textOf(badMain);
    check(
      badText.indexOf("无法加载「顺路三卡」") >= 0 && badText.indexOf("操作未完成，请稍后重试") >= 0,
      "error fallback for " + String(bad),
    );
    check(
      badText.indexOf("undefined") === -1 && badText.indexOf("[object") === -1 && badText.indexOf("null") === -1,
      "raw placeholder never shown",
    );
  }
  // 以 undefined 作为拒绝原因：同样回退固定文案
  window.SMBAPI.get = async () => { throw undefined; };
  const undefMain = new FakeNode("main");
  await Cards.renderView(undefMain, ctx);
  check(
    textOf(undefMain).indexOf("操作未完成，请稍后重试") >= 0 && textOf(undefMain).indexOf("undefined") === -1,
    "undefined rejection falls back",
  );
  window.SMBAPI.get = okGet;

  // 只读访问令牌（bootstrap 标记）：反馈按钮全部禁用并提示原因，点击不再发请求
  const postsBefore = postCalls.length;
  const roCtx = { boot: { role: "sales", is_demo: false, read_only_token: true }, activeView: "visit-cards", goTab: () => {} };
  const roMain = new FakeNode("main");
  await Cards.renderView(roMain, roCtx);
  const roButtons = byCls(roMain, "m-vc-fb-btn");
  check(roButtons.length === 15, "read-only token still shows all cards of the current store");
  check(
    roButtons.every((b) => b.disabled === true && b.title === "只读访问令牌不可提交"),
    "read-only token disables every feedback button",
  );
  check(textOf(roMain).indexOf("只读访问令牌不可提交") >= 0, "read-only hint shown");
  roButtons[0].fire("click");
  await tick();
  check(postCalls.length === postsBefore, "read-only click never posts feedback");

  // 服务端写权限标记 can_submit_feedback=false：同样禁用
  nextPayload = Object.assign({}, mobilePayload, { can_submit_feedback: false });
  const flagCtx = { boot: { role: "sales", is_demo: false }, activeView: "visit-cards", goTab: () => {} };
  const flagMain = new FakeNode("main");
  await Cards.renderView(flagMain, flagCtx);
  check(
    byCls(flagMain, "m-vc-fb-btn").every((b) => b.disabled === true && b.title === "只读访问令牌不可提交"),
    "server flag disables feedback buttons",
  );
  // 演示模式优先显示演示提示，不误报为只读令牌
  const demoCtx2 = { boot: { role: "sales", is_demo: true, read_only_token: true }, activeView: "visit-cards", goTab: () => {} };
  const demoMain2 = new FakeNode("main");
  await Cards.renderView(demoMain2, demoCtx2);
  check(textOf(demoMain2).indexOf("演示模式只读") >= 0, "demo hint wins over read-only hint");

  const hubGo = [];
  const grid = new FakeNode("div");
  grid.className = "m-more-grid";
  const oldTile = new FakeNode("button");
  grid.appendChild(oldTile);
  const hubMain = new FakeNode("main");
  hubMain.appendChild(grid);
  hubMain.querySelector = (sel) => (sel === ".m-more-grid" ? grid : null);
  Cards.decorateMoreHub(hubMain, { goTab: (id) => hubGo.push(id) });
  check(grid.childNodes.length === 2 && grid.childNodes[0] !== oldTile, "hub tile inserted first");
  check(textOf(grid.childNodes[0]).indexOf("顺路三卡") >= 0 && grid.childNodes[0].dataset.moreTab === "visit-cards", "hub tile");
  check(find(grid.childNodes[0], (n) => n.tagName === "svg" && n.namespace === "http://www.w3.org/2000/svg").length === 1, "hub vector icon");
  grid.childNodes[0].fire("click");
  check(hubGo[0] === "visit-cards", "hub tile navigates");

  const ovMain = new FakeNode("main");
  const firstChild = new FakeNode("div");
  ovMain.appendChild(firstChild);
  ovMain.querySelector = () => null;
  const ovCtx = { boot: { role: "sales", is_demo: false }, activeView: "overview", goTab: () => {} };
  Cards.injectOverviewEntry(ovMain, ovCtx);
  await tick();
  check(ovMain.childNodes.length === 2 && hasCls(ovMain.childNodes[0], "m-vc-entry"), "sales entry on overview");
  check(ovMain.childNodes[1] === firstChild && textOf(ovMain.childNodes[0]).indexOf("2 家店 · 4 张卡待看") >= 0, "entry text");
  // 入口已存在：再次注入时原地刷新，不重复插入、也不跳过旧节点
  const entryNode = ovMain.childNodes[0];
  const getsBefore = getCalls.length;
  Cards.injectOverviewEntry(ovMain, ovCtx);
  await tick();
  check(ovMain.childNodes.length === 2 && ovMain.childNodes[0] === entryNode, "existing entry refreshed in place");
  check(getCalls.length === getsBefore, "fresh cache does not refetch");
  const bossMain = new FakeNode("main");
  bossMain.querySelector = () => null;
  Cards.injectOverviewEntry(bossMain, { boot: { role: "boss" }, activeView: "overview", goTab: () => {} });
  await tick();
  check(bossMain.childNodes.length === 0, "boss has no sales entry");

  // 请求代次保护：连续两次注入只认最后一次，先返回的旧代次响应一律丢弃
  const seqCtx = { boot: { role: "sales", is_demo: false }, activeView: "overview", goTab: () => {} };
  Cards.resetTransientState();
  deferMode = true;
  deferGets.length = 0;
  const seqMainA = new FakeNode("main");
  const seqMainB = new FakeNode("main");
  Cards.injectOverviewEntry(seqMainA, seqCtx);
  Cards.injectOverviewEntry(seqMainB, seqCtx);
  const staleReq = deferGets[0];
  const latestReq = deferGets[1];
  deferMode = false;
  staleReq.resolve({ store_count: 9, card_count: 9 });
  await tick();
  check(seqMainA.childNodes.length === 0 && seqMainB.childNodes.length === 0, "stale entry response discarded");
  latestReq.resolve({ store_count: 3, card_count: 7 });
  await tick();
  check(
    seqMainB.childNodes.length === 1 && textOf(seqMainB).indexOf("3 家店 · 7 张卡待看") >= 0,
    "latest entry response mounts",
  );
  Cards.resetTransientState();
  deferMode = true;
  deferGets.length = 0;
  const lateMain = new FakeNode("main");
  Cards.injectOverviewEntry(lateMain, seqCtx);
  Cards.injectOverviewEntry(lateMain, seqCtx);
  const olderReq = deferGets[0];
  const newerReq = deferGets[1];
  deferMode = false;
  newerReq.resolve({ store_count: 2, card_count: 5 });
  await tick();
  olderReq.resolve({ store_count: 8, card_count: 1 });
  await tick();
  check(
    lateMain.childNodes.length === 1 && textOf(lateMain).indexOf("2 家店 · 5 张卡待看") >= 0,
    "late stale response never overwrites the entry",
  );
  Cards.resetTransientState();
  const leaveCtx = { boot: { role: "sales" }, activeView: "products", goTab: () => {} };
  const goneMain = new FakeNode("main");
  Cards.injectOverviewEntry(goneMain, leaveCtx);
  await tick();
  check(goneMain.childNodes.length === 0, "no entry when user already left overview");
  console.log("WO58_MOBILE_RUNTIME_OK");
})().catch((e) => { console.error(e); process.exit(1); });
"""


def test_mobile_visit_cards_runtime_in_node() -> None:
    script = _MOBILE_RUNTIME_JS.replace("__FAKE_DOM__", _FAKE_DOM_JS)
    proc = subprocess.run(
        [
            _node(),
            "-e",
            script,
            str(_COCKPIT / "api.js"),
            str(_MOBILE / "mobile_ui.js"),
            str(_MOBILE / "mobile_visit_cards.js"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert "WO58_MOBILE_RUNTIME_OK" in proc.stdout
