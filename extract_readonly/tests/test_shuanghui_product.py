"""只用样例，对照单品数量、历史名称与金额，不能仅凭品牌横向对平。"""

import json
from decimal import Decimal

import pytest

from extract_readonly import shuanghui_demo as demo
from extract_readonly import shuanghui_reconcile as rec


@pytest.fixture
def month(tmp_path):
    src = tmp_path / "input"
    src.mkdir()
    demo.create(src)
    batches = rec.read_batches([src])
    docs = batches[demo.MONTH]
    product = docs[("product", demo.BEGIN, demo.END)]["rows"][0]
    product.update(itemName="样例原名", itemSpec="1*6", salQty=66, returnQty=6, itemSaleQty=60)
    for doc in docs.values():
        if doc["report"] == "sales":
            doc["rows"][0].update(itemName="样例原名", itemSpec="1*6")
    return batches, product


def test_minimum_units_count_gift_and_return_but_neither_side_of_a_reversal(month, tmp_path):
    batches, product = month
    docs = batches[demo.MONTH]
    ret = next(d for k, d in docs.items() if k[0] == "sales" and k[2].endswith("-29"))
    ret["rows"][0].update(unitName="瓶", itemQty=-6, itemCovRatio=1)
    ret["control"]["sumItemQty"] = -6
    rec.verify(ret)
    result = rec.analyse(batches)
    data = result["months"][0]["product_check"]
    assert data["products"] == data["with_sales"] == 1
    assert data["name_changes"] == []
    assert data["name_rows"] == 0
    assert data["cost_delta_abs"] == data["gross_delta_abs"] == 0
    assert product["itemSaleQty"] == 60
    assert result["release"] is False
    rec.bundle(tmp_path, batches, effective=True)
    assert json.loads((tmp_path / "summary.json").read_text())["name_review_rows"] == 0


@pytest.mark.parametrize(
    "delta",
    [
        {"salQty": 67},
        {"returnQty": 7},
        {"itemSaleQty": 58},
        {"salQty": 72, "returnQty": 12},
        {"salQty": None},
        {"salQty": "", "returnQty": "", "itemSaleQty": ""},
    ],
)
def test_amounts_and_net_alone_cannot_justify_quantity(month, tmp_path, delta):
    batches, product = month
    product.update(delta)
    with pytest.raises(ValueError, match="数量"):
        rec.bundle(tmp_path, batches, effective=True)
    assert not (tmp_path / "sales.csv").exists()


def test_unit_conflict_and_mismatched_spec_reject_before_writing(month, tmp_path):
    batches, product = month
    first = batches[demo.MONTH][("sales", demo.BEGIN, demo.BEGIN)]["rows"][0]
    first["minUnitName"] = "个"
    with pytest.raises(ValueError, match="单位"):
        rec.bundle(tmp_path, batches)
    first["minUnitName"] = "瓶"
    product["itemSpec"] = "1*8"
    with pytest.raises(ValueError, match="规格"):
        rec.bundle(tmp_path, batches, effective=True)
    assert not (tmp_path / "sales.csv").exists()


def test_opposite_product_amount_errors_cannot_cancel_within_a_brand(month, tmp_path):
    batches, product = month
    doc = batches[demo.MONTH][("product", demo.BEGIN, demo.END)]
    other = dict(
        product,
        itemID=84,
        itemCode="OTHER",
        itemSaleAmt=1,
        salQty=0,
        returnQty=0,
        itemSaleQty=0,
        itemSaleCost=0,
        itemSaleProfitAmt=1,
        disAmt=0,
        groupItemBrandAmt=0,
        fullAmt=0,
        lossAmt=0,
        profitsAmt=1,
    )
    product.update(itemSaleAmt=89, itemSaleProfitAmt=32, profitsAmt=-7)
    doc["rows"].append(other)
    doc["total"] = 2
    rec.verify(doc)
    with pytest.raises(ValueError, match="商品销售额"):
        rec.bundle(tmp_path, batches)
    assert not (tmp_path / "sales.csv").exists()


def test_historical_names_are_local_only_and_do_not_rewrite_money(month, tmp_path):
    batches, product = month
    product["itemName"] = "另一个品种"
    result = rec.analyse(batches)
    m = result["months"][0]
    data = m["product_check"]
    assert data["name_rows"] == 3
    assert len(data["name_changes"]) == 1
    diff = data["name_changes"][0]
    assert diff["original"] == "样例原名"
    assert diff["reported"] == "另一个品种"
    assert diff["net_sales"] == 90
    assert diff["line_gross"] == 33
    assert m["brand_reported"] == -8
    assert m["final_profit"] is None
    rec.bundle(tmp_path, batches, effective=True)
    for name in ("summary.json", "sales.csv"):
        text = (tmp_path / name).read_text(encoding="utf-8-sig")
        assert "另一个品种" not in text
        assert "样例原名" not in text
        assert "SYNTH" not in text
    info = json.loads((tmp_path / "summary.json").read_text())
    assert info["name_review_rows"] == 3
    assert any("品名" in w for w in info["warnings"])


def test_report_cost_difference_is_visible_without_overwriting_sales(month):
    batches, product = month
    product["itemSaleCost"] = Decimal("56.98")
    product["itemSaleProfitAmt"] = Decimal("33.02")
    view = rec.analyse(batches)["months"][0]
    assert view["net_cost"] == 57
    assert view["line_gross"] == 33
    p = view["product_check"]
    assert p["cost_delta_count"] == p["gross_delta_count"] == 1
    assert p["cost_delta_abs"] == p["gross_delta_abs"] == Decimal("0.02")
    assert p["differences"][0]["cost_delta"] == Decimal("-0.02")
    assert p["differences"][0]["gross_delta"] == Decimal("0.02")
