"""WO-51 舟谱标准包来源凭据。仅使用合成行。"""

import runpy
from pathlib import Path

import pytest
from sqlalchemy import text

from shangmao.connectors.adapters.dealer_bundle import build_standard_package_from_dealer_bundle
from shangmao.ingest.tabular_importer import ImportRejected, import_package, precheck_package

pytestmark = pytest.mark.contract
zp = runpy.run_path(str(Path(__file__).resolve().parents[2] / "fetchers/zhoupu/import_data.py"))
SALE = {
    "orderId": "S", "orderDate": "2026-11-16", "consumerId": "C", "consumerName": "合成店",
    "goodsId": "K", "goodsName": "合成商品", "baseUnitName": "瓶",
    "financeSalesBaseQuantity": 10, "financeSalesAmount": 100, "financeCostAmount": 60,
    "financeReturnBaseQuantity": 0, "financeReturnAmount": 0,
}
RETURN = dict(
    SALE, orderId="R", financeSalesBaseQuantity=-2, financeSalesAmount=-20,
    originalSalesOrderNo="S", originalSalesOrderLineNo="01", financeCostAmount=24,
)


def _package(path, *sales, tenant="test", system="zhoupu", overrides=None):
    rows = zp["normalize_sales_rows"](sales, {"K": {"cost_price": 8}}, {}, "")
    if overrides:
        rows[0].update(overrides)
    zp["write_csv_with_header"](path / "sales.csv", rows, zp["SALES_COLUMNS"])
    return build_standard_package_from_dealer_bundle(
        path, tenant_id=tenant, source_system=system
    ).package


@pytest.mark.parametrize(
    ("source", "overrides", "expected"),
    [
        ({}, {}, "financeCostAmount"),
        ({"financeCostAmount": None, "baseCostPrice": "6.00"}, {}, "baseCostPrice"),
        ({"financeSalesBaseQuantity": "1,000瓶", "financeCostAmount": "6,000.00"},
         {}, "financeCostAmount"),
        ({"financeCostAmount": None}, {}, "missing_cost"),
        ({"financeCostAmount": 0, "baseCostPrice": 0}, {}, "zero_cost"),
        ({"financeCostAmount": 0, "baseCostPrice": 6}, {}, "cost_conflict"),
        ({"dataConfidence": "current_cost_estimate"}, {}, "current_cost_estimate"),
        ({"dataConfidence": "other"}, {}, "unknown_source"),
        ({}, {"data_confidence": "other"}, "unknown_source"),
        ({}, {"source_table": ""}, "missing_evidence"),
        ({}, {"source_cost_amount": ""}, "missing_evidence"),
        ({}, {"source_cost_amount": "N/A"}, "missing_evidence"),
        ({"financeCostAmount": "N/A", "baseCostPrice": 6}, {}, "missing_evidence"),
        ({"financeSalesBaseQuantity": "N/A"}, {}, "missing_base_qty"),
        ({"financeSalesBaseQuantity": None, "salesPlanBaseQuantity": 10},
         {}, "missing_base_qty"),
        ({"baseUnitName": None, "unitName": "箱"}, {}, "unit_mismatch"),
        ({}, {"unit_basis": "箱"}, "unit_mismatch"),
        ({"financeCostAmount": "60.01", "baseCostPrice": 6}, {}, "cost_conflict"),
        ({}, {"cost_amount": "60.01"}, "cost_conflict"),
        ({"financeCostAmount": "60.001"}, {}, "inexact_cost"),
        ({"financeCostAmount": None, "financeSalesBaseQuantity": "0.333",
          "baseCostPrice": 1}, {}, "inexact_cost"),
        ({"financeSalesBaseQuantity": "10.00001"}, {}, "inexact_cost"),
        ({"financeCostAmount": None, "baseCostPrice": "6.00001"}, {}, "inexact_cost"),
    ],
)
def test_cost_evidence(tmp_path, source, overrides, expected):
    pkg = _package(tmp_path, SALE | source, overrides=overrides)
    line, = pkg.tables["sales_order_lines"]
    assert line["cost_evidence"] == expected
    if expected in {"financeCostAmount", "baseCostPrice"}:
        assert line["unit_cost"] == "6.0000"
    else:
        assert "unit_cost" not in line
    assert pkg.extra_raw_docs == [("zhoupu_sales_evidence", {"version": 1})]
    assert pkg.exporter_name == "auto_fetch:zhoupu"


def test_manual_confidence_cannot_prove_cost(tmp_path):
    (tmp_path / "sales.csv").write_text(
        "order_id,order_date,store_id,store_name,sku_id,sku_name,quantity,amount,unit_basis,"
        "cost_price,cost_amount,source_system,source_table,data_confidence\n"
        "S,2026-11-16,C,合成店,K,合成商品,10,100,瓶,6,60,zhoupu,"
        "toliman_report_sales_detail,financeCostAmount\n", encoding="utf-8"
    )
    for system in ("zhoupu", "lakala"):
        pkg = build_standard_package_from_dealer_bundle(
            tmp_path, tenant_id="test", source_system=system
        ).package
        line, = pkg.tables["sales_order_lines"]
        if system == "zhoupu":
            assert "unit_cost" not in line
            assert line["cost_evidence"] == "missing_evidence"
        else:
            assert line["unit_cost"] == "6.0000"
            assert "cost_evidence" not in line
            assert not pkg.extra_raw_docs


@pytest.mark.parametrize("source", [
    SALE, RETURN, dict(RETURN, financeSalesBaseQuantity=0, financeSalesAmount=0,
                       financeReturnBaseQuantity=2, financeReturnAmount=20),
])
def test_key_origin_and_collisions(tmp_path, source):
    table = "sales_order_lines" if source == SALE else "return_lines"
    pkg = _package(tmp_path, dict(source, id="not-a-line"),
                   dict(source, lineNo=" 01.0 "), dict(source, lineNo="1"))
    a, b, c = pkg.tables[table]
    assert [r["bundle_row"] for r in (a, b, c)] == [1, 2, 3]
    assert [r["line_key_kind"] for r in (a, b, c)] == ["file_ordinal", "explicit", "explicit"]
    assert [b["line_no"], c["line_no"]] == ["01", "1"]
    assert a["line_no"] not in {"1", "01", "not-a-line"}
    if table == "return_lines":
        assert c["order_line_no"] == "01"
    precheck_package(pkg)
    for nums in (("01", " 01.0 "), ("", "")):
        with pytest.raises(ImportRejected):
            precheck_package(_package(tmp_path, *(dict(source, lineNo=n) for n in nums)))


def test_inline_return_keeps_source_line(seed, tmp_path):
    t = seed.tenant_id
    pkg = _package(tmp_path, *(dict(SALE, lineNo=n, financeReturnBaseQuantity=2,
                                     financeReturnAmount=20) for n in ("", "01", "1")), tenant=t)
    for sale, ret in zip(pkg.tables["sales_order_lines"], pkg.tables["return_lines"], strict=True):
        assert sale["line_no"] == ret["line_no"] == ret["order_line_no"]
        assert sale["line_key_kind"] == ret["line_key_kind"]
        assert sale["bundle_row"] == ret["bundle_row"]
    with seed.session() as s:
        assert not import_package(s, pkg).skipped_as_duplicate
        assert import_package(s, pkg).skipped_as_duplicate
        assert s.scalar(text(
            "SELECT count(*) FROM std_sales_order_lines l JOIN std_return_lines r"
            " ON r.source_line_id=l.line_id WHERE l.tenant_id=:t"
            " AND r.source_line_no=l.source_line_no AND r.line_key_kind=l.line_key_kind"
        ), {"t": t}) == 3
        assert s.scalar(text(
            "SELECT count(*) FROM raw_documents WHERE tenant_id=:t AND doc_type='sales_order_lines'"
            " AND payload->>'cost_evidence'='financeCostAmount' AND payload ? 'bundle_row'"
        ), {"t": t}) == 3


def test_reordered_source_and_local_keys_are_disjoint(tmp_path):
    sales = [dict(SALE, lineNo=n, stockTime="2026-11-16") for n in ("", "@1", "1")]
    for items in (sales, sales[::-1]):
        pkg = _package(tmp_path, *items)
        precheck_package(pkg)
        lines = pkg.tables["sales_order_lines"]
        assert len({r["line_no"] for r in lines}) == 3
        assert {r["line_no"] for r in lines if r["line_key_kind"] == "explicit"} == {"@1", "1"}
        for sale, dlv in zip(lines, pkg.tables["delivery_lines"], strict=True):
            assert dlv["line_key_kind"] == sale["line_key_kind"]
            assert dlv["bundle_row"] == sale["bundle_row"]


@pytest.mark.parametrize(
    ("line", "ref", "linked"), [("", "3", False), ("", "@3", False),
                               ("01", "1", False), ("01", " 01.0 ", True)]
)
def test_cross_batch_refund_requires_source_number(seed, tmp_path, line, ref, linked):
    t = seed.tenant_id
    sales = _package(tmp_path, dict(SALE, orderId="X"), dict(SALE, orderId="Y"),
                     dict(SALE, lineNo=line), tenant=t)
    refund = _package(tmp_path, dict(RETURN, lineNo="03", originalSalesOrderLineNo=ref), tenant=t)
    with seed.session() as s:
        import_package(s, sales)
        import_package(s, refund)
        assert s.execute(text(
            "SELECT source_line_no,line_key_kind,source_line_id IS NOT NULL,"
            " trade_qty*trade_unit_price_cents FROM std_return_lines WHERE tenant_id=:t"
        ), {"t": t}).one() == ("03", "explicit", linked, 2000)
