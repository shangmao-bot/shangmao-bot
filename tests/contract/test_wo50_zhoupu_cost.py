"""舟谱合成销售行经抓取器、标准包和 PostgreSQL 后核对成本与毛利。"""

import runpy
from pathlib import Path

import pytest
from sqlalchemy import text

from shangmao.api.cockpit_queries import CockpitFilters, query_overview
from shangmao.api.cockpit_queries_l23 import query_finance
from shangmao.auth.viewer import ViewerContext
from shangmao.connectors.adapters.dealer_bundle import build_standard_package_from_dealer_bundle
from shangmao.connectors.auto_fetch import import_existing_bundle

pytestmark = pytest.mark.contract
zp = runpy.run_path(str(Path(__file__).resolve().parents[2] / "fetchers/zhoupu/import_data.py"))
SALE = {
    "orderId": "O", "orderDate": "2026-11-16", "consumerId": "S", "consumerName": "合成店",
    "goodsId": "K", "goodsName": "合成商品", "baseUnitName": "瓶",
    "financeSalesBaseQuantity": 10, "financeSalesAmount": 100,
    "financeReturnBaseQuantity": 0, "financeReturnAmount": 0,
}


@pytest.mark.parametrize(
    ("source", "catalog", "flag", "expected"),
    [
        ({}, 8, None, None),
        ({"financeCostAmount": 60}, 8, None, 600),
        ({"baseCostPrice": 8}, 8, "current_cost_estimate", None),
        ({"baseCostPrice": 0, "financeCostAmount": 0}, 8, None, None),
        ({"financeCostAmount": 60}, None, None, 600),
        ({"baseCostPrice": 6}, 8, None, 600),
        ({"baseCostPrice": 8, "financeCostAmount": 60}, None, None, None),
        ({"financeSalesBaseQuantity": 3, "financeCostAmount": 10}, None, None, None),
        ({"financeSalesBaseQuantity": 3, "baseCostPrice": "3.335"}, None, None, None),
        ({"baseCostPrice": 6, "dataConfidence": "current_cost_estimate"}, 8, None, None),
        ({"financeSalesBaseQuantity": None, "salesPlanBaseQuantity": 10,
          "financeCostAmount": 60}, 8, None, None),
        ({"financeSalesBaseQuantity": None, "financeSalesQuantity": 2,
          "unitName": "箱", "baseCostPrice": 6}, None, None, None),
        ({"pkgPurchase": 72, "purchasePrice": 72}, None, None, None),
    ],
)
def test_zhoupu_cost_provenance(seed, as_role, tmp_path, source, catalog, flag, expected):
    goods = {"K": {"cost_price": catalog}} if catalog else {}
    row, = zp["normalize_sales_rows"]([SALE | source], goods, {}, "")
    if flag:
        row["data_confidence"] = flag
    if source.get("financeCostAmount") == 0:
        assert row["cost_amount"] == "0.00"
    if "financeSalesQuantity" in source:
        assert row["unit_basis"] == "箱"
    zp["write_csv_with_header"](tmp_path / "sales.csv", [row], zp["SALES_COLUMNS"])
    tenant = seed.tenant_id
    with seed.session() as s:
        for repeat in (False, True):
            res = import_existing_bundle(tmp_path, system="zhoupu", tenant_id=tenant, session=s)
            assert res.ok
            assert res.skipped_as_duplicate is repeat
    with as_role(tenant, "boss-1", "boss") as s:
        assert s.scalars(text(
            "SELECT unit_cost_cents FROM std_sales_order_lines WHERE tenant_id=:t"
        ), {"t": tenant}).all() == [expected]
        assert s.scalar(text(
            "SELECT status FROM sync_batch_coverage WHERE tenant_id=:t AND domain='cost'"
        ), {"t": tenant}) == ("missing" if expected is None else "complete")
        viewer = ViewerContext(tenant, "boss-1", "boss", False)
        filters = CockpitFilters("2026-11-01", "2026-12-01", "2026-11-30")
        for query in (query_overview, query_finance):
            kpi = query(s, viewer, filters).data["kpi"]
            assert kpi["net_sales_cents"] == 10000
            assert kpi["gross_profit_one_cents"] == (None if expected is None else 4000)


def test_zhoupu_legacy_snapshot_without_cost_source(seed, tmp_path):
    row, = zp["normalize_sales_rows"]([SALE], {}, {}, "")
    row.update(cost_price="8", cost_amount="80", data_confidence="")
    zp["write_csv_with_header"](tmp_path / "sales.csv", [row], zp["SALES_COLUMNS"])
    result = build_standard_package_from_dealer_bundle(
        tmp_path, tenant_id="legacy", source_system="zhoupu"
    )
    assert "unit_cost" not in result.package.tables["sales_order_lines"][0]
    assert any("旧版舟谱" in d for d in result.disclosures)
    with seed.session() as s:
        for repeat in (False, True):
            receipt = import_existing_bundle(
                tmp_path, system="zhoupu", tenant_id=seed.tenant_id, session=s
            )
            assert receipt.skipped_as_duplicate is repeat
            assert ("未重算旧账" in receipt.message) is repeat
            assert not any("将严格标为" in d for d in receipt.disclosures)


def test_zhoupu_return_and_gift_use_booked_cost(seed, as_role, tmp_path):
    rows = zp["normalize_sales_rows"]([
        dict(SALE, financeCostAmount=60, financeReturnAmount=20, financeReturnBaseQuantity=2),
        dict(SALE, orderId="G", financeSalesAmount=0, financeSalesBaseQuantity=1,
             baseSalesPrice=10, baseCostPrice=6),
    ], {"K": {"cost_price": 8}}, {}, "")
    zp["auto_fill_computed"](rows, "sales")
    assert rows[1]["amount"] == "0.00"
    zp["write_csv_with_header"](tmp_path / "sales.csv", rows, zp["SALES_COLUMNS"])
    with seed.session() as s:
        assert import_existing_bundle(
            tmp_path, system="zhoupu", tenant_id=seed.tenant_id, session=s
        ).ok
    with as_role(seed.tenant_id, "boss-1", "boss") as s:
        kpi = query_overview(
            s, ViewerContext(seed.tenant_id, "boss-1", "boss", False),
            CockpitFilters("2026-11-01", "2026-12-01", "2026-11-30"),
        ).data["kpi"]
        assert kpi["net_sales_cents"] == 8000
        assert kpi["gross_profit_one_cents"] == 2600


def test_zhoupu_manual_file_does_not_invent_cost():
    rows, _ = zp["map_columns"](
        [{"quantity": "10", "amount": "100", "pkgPurchase": "72"}], zp["SALES_COLUMNS"]
    )
    assert rows[0]["cost_price"] == rows[0]["cost_amount"] == ""
    row = {
        "quantity": "10", "amount": "100", "cost_amount": "0", "cost_price": "8",
        "gross_profit": "0",
    }
    zp["auto_fill_computed"]([row], "sales")
    assert row["cost_amount"] == row["gross_profit"] == "0"
