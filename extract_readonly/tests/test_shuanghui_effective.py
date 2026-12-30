"""双汇完整流水与经营预检分开。只用合成数据。"""

import csv
import json
import sys
from decimal import Decimal

import pytest

from extract_readonly import shuanghui_demo as demo
from extract_readonly import shuanghui_reconcile as rec


def test_effective_previews_exclude_both_sides_but_preserve_the_raw_receipt(tmp_path, monkeypatch):
    source, out = tmp_path / "input", tmp_path / "checked"
    source.mkdir()
    demo.create(source)
    before = {p.name: p.read_bytes() for p in source.iterdir()}
    monkeypatch.setattr(
        sys, "argv", ["reconcile", str(source), "--out", str(out), "--effective-previews"]
    )
    rec.main()
    assert before == {p.name: p.read_bytes() for p in source.iterdir()}
    report = json.loads((out / "reconciliation.json").read_bytes(), parse_float=Decimal)
    totals = report["period_sum"]
    assert totals["sales_count"] == 5
    assert totals["effective_rows"] == 3
    assert Decimal(totals["effective_sales"]) == 100
    assert Decimal(totals["effective_returns"]) == 10
    assert Decimal(totals["net_sales"]) == 90
    assert Decimal(totals["net_cost"]) == 57
    assert totals["final_profit"] is None
    assert report["release"] is False
    folder = out / demo.MONTH
    summary = json.loads((folder / "summary.json").read_bytes())
    assert summary["effective_only"]
    assert summary["source_rows"] == 5
    assert summary["rows"] == 3
    with (folder / "sales.csv").open(encoding="utf-8-sig", newline="") as f:
        lines = list(csv.DictReader(f))
    assert sorted(Decimal(x["amount"]) for x in lines) == [-10, 0, 100]
    assert sum(Decimal(x["cost_amount"]) for x in lines) == 57
    assert all(x["source_red"] == "N" and x["source_reversed"] == "否" for x in lines)


def test_reversing_a_return_is_not_a_new_sale():
    def row(day):
        date = f"2024-02-{day}"
        return demo.sample("sales", date, date)["rows"][0]

    original = {**row("29"), "isRedFlush": "是"}
    reverse = {
        **original,
        "isRed": "Y",
        "isRedFlush": "否",
        "minUnitqty": 6,
        "itemQty": 1,
        "itemTotalAmt": 10,
        "costAmt": 6,
        "grossAmt": 4,
    }
    result = rec.reversals([row("01"), original, reverse, row("29")])
    assert result["effective_rows"] == 2
    assert result["effective_sales"] == 100
    assert result["effective_returns"] == 10
    foreign = rec.reversals([original, dict(reverse, customerCode="OTHER")])
    assert foreign["effective_sales"] is None
    assert foreign["effective_returns"] is None


def test_unpaired_reversal_never_becomes_zero_or_a_valid_import(tmp_path):
    folder = tmp_path / "inputs"
    folder.mkdir()
    demo.create(folder)
    batches = rec.read_batches([folder])
    for doc in batches[demo.MONTH].values():
        if doc["report"] == "sales" and doc["rows"][0]["isRedFlush"] == "是":
            doc["rows"][0]["isRedFlush"] = "否"
    totals = rec.analyse(batches)["period_sum"]
    assert all(
        totals[k] is None for k in ("effective_sales", "effective_returns", "effective_rows")
    )
    with pytest.raises(ValueError, match="未配对"):
        rec.bundle(tmp_path, batches, effective=True)
    assert not (tmp_path / "sales.csv").exists()
