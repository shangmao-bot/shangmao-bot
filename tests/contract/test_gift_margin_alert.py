"""整单含赠毛利只在请求这项事实时展示，不能改变原预警金额或处置。"""

from __future__ import annotations

import secrets
from typing import Any

import pytest
from fastapi.testclient import TestClient

from shangmao.api.app import create_app
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package

pytestmark = pytest.mark.contract

_PERIOD = {"period_start": "2025-03-01", "period_end": "2025-04-01"}
_PATH = "/api/workbench/alerts"


def _load(seed: Any, *, copies: int = 1, exporter: str = "standard") -> None:
    headers: list[dict[str, Any]] = []
    lines: list[dict[str, Any]] = []

    def order(doc: str, *, day: str = "2025-03-18", **extra: Any) -> None:
        headers.append({"doc_no": doc, "business_date": day, "customer_name": "合成商贸", **extra})

    def item(doc: str, sku: str, price: str, cost: str | None, **extra: Any) -> None:
        lines.append(
            {
                "doc_no": doc,
                "line_no": str(len(lines) + 1),
                "sku": sku,
                "trade_unit": "箱",
                "trade_qty": "1",
                "trade_unit_price": price,
                "base_unit": "件",
                "base_qty": "1",
                "unit_cost": cost,
                **extra,
            }
        )

    def pair(doc: str, gift_cost: str | None = "3", **extra: Any) -> None:
        order(doc, **extra)
        item(doc, "A", "12", "2.5", base_qty="4")
        item(doc, "B", "0", gift_cost, is_free_gift=True)

    for n in range(copies):
        pair(f"OK-{n:03}")
    if exporter == "standard":
        pair("EVEN", "2")
        pair("POSITIVE", "1")
        pair("UNKNOWN", None)
        pair("ZERO", "0")
        pair("PENDING", order_status="pending_confirmation")
        pair("OTHER")
        item("OTHER", "A", "0", "1")
        pair("LOSS")
        item("LOSS", "C", "20", "80")  # 进入原有商品倒挂，不重复进入新行
        pair("HIGH")
        item("HIGH", "C", "35", "1")  # 筛选 A 时也必须核算整单
        pair("CANCEL")
        pair("RED", is_reversal=True, original_doc_no="CANCEL")
        pair("NEXT", day="2025-04-01")
        order("ONLY")
        item("ONLY", "B", "0", "3", is_free_gift=True)
        order("UNCLEAR")
        item("UNCLEAR", "A", "12", "10")
        item("UNCLEAR", "B", "0", "4")
    package = StandardPackage(
        tenant_id=seed.tenant_id,
        batch_hash=exporter + seed.tenant_id,
        exporter_name=exporter,
        source_system="erp_demo",
        data_cutoff_at="2025-04-02T12:00:00+08:00",
        tables={
            "customers": [
                {"name": "合成商贸", "external_code": "TEST", "customer_role": "terminal"}
            ],
            "products": [{"sku": p, "name": "合成品" + p, "base_category": p} for p in "ABC"],
            "sales_orders": headers,
            "sales_order_lines": lines,
        },
    )
    with seed.session() as s, s.begin():
        import_package(s, package)


@pytest.fixture
def get_radar(seed: Any, app_engine: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    password = secrets.token_urlsafe()
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", password)
    monkeypatch.setenv("SMB_LINK_SECRET", secrets.token_urlsafe(40))
    monkeypatch.setattr("shangmao.api.app.app_engine", lambda: app_engine)
    monkeypatch.setattr("shangmao.api.cockpit_routes.app_engine", lambda: app_engine)

    def get(role: str = "boss", *, tenant: str | None = None, **params: Any) -> dict[str, Any]:
        app = create_app(local_identity=(tenant or seed.tenant_id, "user", role))
        response = TestClient(app).get(_PATH, params={**_PERIOD, **params}, auth=("user", password))
        assert response.status_code == 200, response.text
        return response.json()

    return get


def test_gift_only_flip_is_disjoint_and_does_not_enter_action_totals(seed, get_radar):
    _load(seed)
    before = get_radar()
    assert "gift_margin" not in before
    # 只有 C 的 80 − 20 满足原本单品累计倒挂满 50 元的条件。
    assert before["summary"]["profit_loss_impact_cents"] == (80 - 20) * 100
    after = get_radar(gift_margin_page=1)
    assert "gift_margin" in after
    gift = after.pop("gift_margin")
    assert before == after
    assert (gift["order_count"], gift["customer_count"]) == (1, 1)
    assert (gift["paid_margin_cents"], gift["gift_cost_cents"], gift["margin_cents"]) == (
        200,
        300,
        -100,
    )
    (row,) = gift["orders"]
    assert row["doc_no"] == "OK-000"
    assert row["customer_name"] == "合成商贸"
    assert (row["sales_cents"], row["paid_cost_cents"], row["gift_cost_cents"]) == (1200, 1000, 300)
    assert row["margin_cents"] == -100
    assert row["detail_url"].startswith("/api/workbench/detail-link?doc_ref=sales_order:OK-000")


def test_gift_margin_scopes_and_roles(seed, get_radar):
    _load(seed)
    for role in ("finance", "admin", "boss"):
        gift = get_radar(role, gift_margin_page=1, sku="A")["gift_margin"]
        assert gift["order_count"] == 1
        assert gift["margin_cents"] == -100
    assert "gift_margin" not in get_radar(gift_margin_page=1, category="C")
    assert "gift_margin" not in get_radar(gift_margin_page=1, tenant="another-tenant")
    for role in ("ops", "scm", "sales"):
        assert "gift_margin" not in get_radar(role, gift_margin_page=1, demo_role_focus="boss")


def test_gift_margin_excludes_inferred_zero_price(seed, get_radar):
    _load(seed, exporter="auto_fetch:synthetic")
    assert "gift_margin" not in get_radar(gift_margin_page=1)


def test_gift_margin_page_does_not_truncate_totals_or_repeat_orders(seed, get_radar):
    _load(seed, copies=51)
    pages = [get_radar(gift_margin_page=p)["gift_margin"] for p in (1, 2)]
    assert all(g["order_count"] == 51 and g["margin_cents"] == -5100 for g in pages)
    assert all(g["customer_count"] == 1 for g in pages)
    assert [len(g["orders"]) for g in pages] == [50, 1]
    assert [r["doc_no"] for g in pages for r in g["orders"]] == [f"OK-{n:03}" for n in range(51)]
