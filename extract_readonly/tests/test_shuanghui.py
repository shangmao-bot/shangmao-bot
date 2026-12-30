"""双汇云商取数与月结的合成反例。无生产凭据、无需浏览器或网络。"""

from __future__ import annotations

import csv
import json
import shutil
import subprocess
from decimal import Decimal
from pathlib import Path

import pytest

from extract_readonly import shuanghui as grab
from extract_readonly import shuanghui_demo as demo
from extract_readonly import shuanghui_reconcile as rec


def single(kind):
    return demo.sample(kind, demo.BEGIN, demo.END)


@pytest.fixture
def folder(tmp_path):
    work = tmp_path / "inputs"
    work.mkdir()
    demo.create(work)
    return work


def test_time_ranges_are_inclusive_and_non_overlapping():
    for month, days in [("2024-02", 29), ("2026-02", 28), ("2026-04", 30), ("2026-12", 31)]:
        jobs = grab.plan([month], ["sales"])
        flat = [i for _, left, right in jobs for i in range(int(left[-2:]), int(right[-2:]) + 1)]
        assert sorted(flat) == list(range(1, days + 1))
        assert all(0 <= int(b[-2:]) - int(a[-2:]) <= 6 for _, a, b in jobs)


@pytest.mark.parametrize(
    ("months", "reports"),
    [
        (["2024-13"], ["sales"]),
        (["2024-02"] * 2, ["brand"]),
        (["2026-12"], ["save"]),
        ([], ["sales"]),
        (["2026-03"], ["sales", "sales"]),
    ],
)
def test_reject_invalid_plan(months, reports):
    with pytest.raises(ValueError, match=r"月份格式|重复月份|缺少月份"):
        grab.plan(months, reports)


def test_immutable_files_and_scope(folder):
    with pytest.raises(FileExistsError):
        grab.make_directory(folder)
    original = next(folder.glob("sales_*"))
    original.write_bytes(original.read_bytes() + b" ")
    with pytest.raises(ValueError, match="摘要"):
        rec.read_batches([folder])


def test_no_repository_output(tmp_path):
    (tmp_path / ".git").mkdir()
    with pytest.raises(ValueError, match="代码仓之外"):
        grab.make_directory(tmp_path / "assets")


def test_mixed_company_or_duplicate(folder, tmp_path):
    with pytest.raises(ValueError, match="重复月份"):
        rec.read_batches([folder, folder])
    foreign = tmp_path / "other"
    shutil.copytree(folder, foreign)
    path = foreign / "receipt.json"
    data = json.loads(path.read_text())
    data["scope"] = "d" * 64
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="混合账套"):
        rec.read_batches([folder, foreign])


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("costAmt", None),
        ("costAmt", True),
        ("costAmt", "NaN"),
        ("costAmt", "60.001"),
        ("minUnitqty", 59),
        ("itemCovRatio", 0),
        ("billDate", "2024-03-01"),
        ("billStatus", "草稿"),
        ("isRed", "Y"),
        ("isGifts", "是"),
        ("itemCode", ""),
        ("customerCode", None),
        ("billTypeName", "订单"),
        ("grossAmt", 39.99),
    ],
)
def test_row_boundary(field, replacement):
    doc = demo.sample("sales", demo.BEGIN, demo.BEGIN)
    doc["rows"][0][field] = replacement
    with pytest.raises(ValueError, match=r"金额|换算|越界|未记账|赠品|缺少|未知销售|合计不符"):
        rec.verify(doc)


def test_metadata_drift_fails():
    doc = single("brand")
    doc["filters"]["isContainRed"] = "N"
    with pytest.raises(ValueError, match="筛选"):
        rec.verify(doc)
    doc = single("stock")
    doc["pages"] = 2
    with pytest.raises(ValueError, match="缺页"):
        rec.verify(doc)
    doc = single("product")
    doc["control"]["itemSaleProfitAmt"] = "33.01"
    with pytest.raises(ValueError, match="合计"):
        rec.verify(doc)
    doc = single("fees")
    doc["rows"][0]["dayFee"][0]["feeDayAmt"] = "23.99"
    with pytest.raises(ValueError, match="日明细"):
        rec.verify(doc)


def test_exact_money_and_snapshot(folder, tmp_path):
    batches = rec.read_batches([folder])
    out = rec.analyse(batches)
    m = out["months"][0]
    assert (m["net_sales"], m["net_cost"], m["line_gross"]) == (90, 57, 33)
    assert (m["brand_reported"], m["item_reported"]) == (-8, -6)
    assert m["gifts"] == 1
    assert m["included_gift_cost"] == 3
    assert m["reversal_check"]["original_net"] == 20
    assert m["reversal_check"]["reversal_net"] == -20
    assert m["pool_balance"] == 13
    assert m["pool_has_detail"]
    assert m["final_profit"] is None
    assert out["release"] is False
    assert not any(m["differences"].values())
    a, b = out["claims"]
    assert a["booked"] == 15
    assert a["bank_receipt"] is None
    assert b["state"] == "pending"
    assert b["repeat_risk"]
    assert b["booked"] is None
    rec.bundle(tmp_path, batches)
    text = (tmp_path / "sales.csv").read_text("utf-8-sig")
    assert "DEMO-CLIENT" not in text
    assert "SYNTH" not in text
    assert demo.BRAND not in text
    rows = list(csv.DictReader(text.splitlines()))
    assert len(rows) == 5
    assert sum(Decimal(r["quantity"]) for r in rows) == 60
    assert sum(Decimal(r["amount"]) for r in rows) == 90
    assert max(r["order_date"] for r in rows) == "2024-02-29"
    assert sum(r["source_red"] == "Y" for r in rows) == 1
    assert sum(r["source_reversed"] == "是" for r in rows) == 1


def test_missing_pair_preserves_original_and_blocks_preview(folder, tmp_path):
    batches = rec.read_batches([folder])
    batch = batches[demo.MONTH]
    first = next(doc for key, doc in batch.items() if key[0] == "sales" and key[2].endswith("-08"))
    first["rows"][0]["isRedFlush"] = "否"
    assert rec.analyse(batches)["months"][0]["reversal_check"]["unpaired_reversal"] == 1
    with pytest.raises(ValueError, match="红冲"):
        rec.bundle(tmp_path, batches)


def test_mixed_accounts_no_silent_netting():
    heads = single("applications")["rows"]
    details = single("support")["rows"]
    moves = single("movements")["rows"]
    heads[0]["account"] = "linked"
    out = rec.reconcile_support(heads, details, moves)
    assert out["matched_movements"] == 0
    assert out["claims"][0]["booked"] is None


def test_same_amount_wrong_source_bills_and_partial_transfer():
    heads = single("applications")["rows"]
    details = single("support")["rows"]
    moves = single("movements")["rows"]
    moves.append({**moves[1], "billno": "other"})
    moves[1]["inAmt"] = 14
    out = rec.reconcile_support(heads, details, moves)
    assert out["claims"][0]["matching"] == "conflict"
    assert out["claims"][0]["booked"] == 14
    assert len(out["unmatched_movements"]) == 2
    heads[0]["applyStatusName"] = "已作废"
    assert rec.reconcile_support(heads, details, [])["claims"][0]["state"] == "excluded"


def test_duplicate_line_keys_and_missing_parent():
    d = single("support")
    d["rows"][1]["rowNo"] = 1
    with pytest.raises(ValueError, match="重复"):
        rec.verify(d)
    with pytest.raises(ValueError, match="无单头"):
        rec.reconcile_support([], d["rows"], [])


def test_collections_correspondence_and_optional_absence(folder):
    batches = rec.read_batches([folder])
    key = ("collections", demo.BEGIN, demo.END)
    d = batches[demo.MONTH][key]
    c = rec.analyse(batches)["months"][0]["collection_check"]
    assert c["bank_receipt"] is None
    assert c["discount_less_brand"] == 0
    assert c["recorded_received"] == 92
    assert c["discounted_rows"] == 1
    # 两张表只差 1 分也要显示，不能把源表改到一致。
    d["rows"][0]["recAccountAmt"] = d["control"]["RecAccountAmt"] = "91.99"
    d["rows"][0]["discountAmt"] = d["control"]["DiscountAmt"] = "1.01"
    rec.verify(d)
    m = rec.analyse(batches)["months"][0]
    assert m["collection_check"]["discount_less_brand"] == Decimal("0.01")
    assert m["brand_reported"] == -8
    assert m["final_profit"] is None
    del batches[demo.MONTH][key]
    assert rec.analyse(batches)["months"][0]["collection_check"] is None


def test_collections_duplicate_and_offset():
    d = single("collections")
    d["total"] = 2
    d["rows"].append(dict(d["rows"][0]))
    for k in d["control"]:
        d["control"][k] *= 2
    with pytest.raises(ValueError, match="重复"):
        rec.verify(d)
    d["rows"][1]["customerCode"] = "DEMO-OTHER"
    d["rows"][0]["feeTotalAmt"] = 1
    d["rows"][1]["feeTotalAmt"] = 3
    with pytest.raises(ValueError, match="冲抵"):
        rec.verify(d)


def test_unassigned_collection_needs_a_separate_matching_other_income_query():
    d = single("collections")
    row = d["rows"][0]
    row.update(customerCode=None, recAccountAmt=100, discountAmt=0, preRecAmt=0, feeTotalAmt=0)
    d["control"].update(RecAccountAmt=100, DiscountAmt=0, PreRecAmt=0, FeeTotalAmt=0)
    with pytest.raises(ValueError, match="其他收入凭证"):
        rec.verify(d)
    d["otherIncome"] = {
        "filters": dict(d["filters"], recType="OTH"),
        "total": 1,
        "row": dict(row),
        "control": dict(d["control"]),
    }
    d["requests"] += 1
    rec.verify(d)
    d["otherIncome"]["control"]["RecAccountAmt"] = 99
    with pytest.raises(ValueError, match="其他收入控制数"):
        rec.verify(d)
    d["otherIncome"]["filters"]["recType"] = "DEB"
    with pytest.raises(ValueError, match="其他收入凭证"):
        rec.verify(d)


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("itemCode", None),
        ("basicUnitName", ""),
        ("unitName", None),
        ("billDate", "2024-03-01"),
        ("billType", "采购订单"),
        ("billType", "采购退货单"),
        ("isRed", "Y"),
        ("isRedFlush", "是"),
        ("isGifts", "Y"),
        ("itemGoodsAmt", 99),
        ("itemTaxAmt", "9.99"),
        ("basicUnitQty", 65),
    ],
)
def test_purchase_malformed(field, replacement):
    doc = single("purchases")
    doc["rows"][0][field] = replacement
    with pytest.raises(ValueError, match=r"缺少采购|越界|未知采购|方向不符|赠品标志|合计不符"):
        rec.verify(doc)


def test_purchase_wrong_tax_hidden_by_netting_and_red_conflict():
    d = single("purchases")
    d["rows"][1]["itemTaxAmt"] = 6
    d["rows"][2]["itemTaxAmt"] = -6
    with pytest.raises(ValueError, match="采购价税"):
        rec.verify(d)
    d = single("purchases")
    d["rows"][2]["isRedFlush"] = "Y"
    with pytest.raises(ValueError, match="红冲"):
        rec.verify(d)


def test_purchase_original_and_red_not_applied_twice(folder):
    data = rec.read_batches([folder])
    m = rec.analyse(data)["months"][0]
    purchase = m["purchase_check"]
    assert purchase["net_tax_inclusive"] == 100
    assert purchase["net_goods"] == 91
    assert purchase["net_tax"] == 9
    assert purchase["reversal_net_with_originals"] == 0
    assert purchase["original_rows"] == purchase["reversal_rows"] == 1
    assert purchase["gift_rows_including_red"] == 1
    assert m["net_cost"] == 57
    assert m["final_profit"] is None
    key = ("purchases", demo.BEGIN, demo.END)
    data[demo.MONTH][key]["rows"][2]["itemCode"] = "UNRELATED"
    check = rec.analyse(data)["months"][0]["purchase_check"]
    assert check["unpaired_original"] == check["unpaired_reversal"] == 1
    del data[demo.MONTH][key]
    assert rec.analyse(data)["months"][0]["purchase_check"] is None


def test_clearing_per_header_before_discount_rollup(folder):
    batches = rec.read_batches([folder])
    m = rec.analyse(batches)["months"][0]["clearing_check"]
    assert m["receipt_bills"] == 1
    assert m["sales_matched"] == 2
    assert m["discount_on_rows"] == 2
    assert m["discount_once"] == 1
    assert m["by_sales_period"]["current"] == {"bills": 1, "discount": 1}
    assert m["current_single_brand"] == {demo.BRAND: {"bills": 1, "discount": 1}}
    assert m["customer_discounts_matched"]
    assert m["bank_receipt"] is None
    assert m["receipts_on_sales"] == 100
    assert m["recorded_received"] == 92
    del batches[demo.MONTH][("collections", demo.BEGIN, demo.END)]
    m = rec.analyse(batches)["months"][0]["clearing_check"]
    assert m["customer_discounts_matched"] is None
    assert m["customers_in_dispute"] is None


@pytest.mark.parametrize(
    ("field", "v"),
    [
        ("billStatus", "草稿"),
        ("sourceBillNo", "DEMO-01"),
        ("billTypeCode", "费用单"),
        ("isRed", "Y"),
        ("customerCode", "other"),
        ("isRedFlush", None),
        ("realClearAmt", 9),
        ("clearSourceType", "FEE"),
        ("recAccountAmt", 91),
        ("billDate", "2024-03-02"),
    ],
)
def test_clearing_wrong_link_or_header(field, v):
    d = single("clearing")
    d["rows"][1][field] = v
    with pytest.raises(ValueError, match=r"清欠|对应关系|合计不符"):
        rec.verify(d)


def test_clearing_same_total_different_customer_and_wrong_sale(folder):
    batches = rec.read_batches([folder])
    batch = batches[demo.MONTH]
    batch[("collections", demo.BEGIN, demo.END)]["rows"][0]["customerCode"] = "another"
    report = rec.analyse(batches)
    m = report["months"][0]["clearing_check"]
    assert m["customers_in_dispute"] == 2
    assert m["absolute_discount_difference"] == 2
    assert m["customer_discounts_matched"] is False
    assert report["release"] is False
    batch[("clearing", demo.BEGIN, demo.END)]["rows"][0]["sourceBillNo"] = "BAD"
    with pytest.raises(ValueError, match="原销售单"):
        rec.analyse(batches)


def test_clearing_cross_period_and_non_sale_are_not_sales(folder):
    batches = rec.read_batches([folder])
    batch = batches[demo.MONTH]
    row = batch[("clearing", demo.BEGIN, demo.END)]["rows"][0]
    row["sourceBillDate"] = "2024-01-31"
    m = rec.analyse(batches)["months"][0]["clearing_check"]
    assert m["by_sales_period"]["mixed"] == {"bills": 1, "discount": 1}
    assert m["current_single_brand"] == {}
    assert m["discount_unallocated"] == 1
    assert m["outside_supplied_months"] == 1
    row["billTypeCode"] = "借还货出库单"
    result = rec.analyse(batches)
    m = result["months"][0]["clearing_check"]
    assert m["sales_matched"] == 1
    assert m["loan_rows"] == 1
    assert m["loan_cleared"] == 90
    assert result["period_sum"]["net_sales"] == 90


def test_period_sum_no_made_up_missing_month_or_distinct_counts(folder):
    a = rec.analyse(rec.read_batches([folder]))["months"][0]
    totals = rec.summarize_period([a, dict(a, month="2024-04", purchase_check=None)])
    assert not totals["consecutive"]
    assert totals["sales_count"] == 10
    assert totals["purchase_net"] is None
    assert totals["receipts_discount"] == 2
    assert totals["brand_less_lines"] == 0
    assert totals["final_profit"] is None
    assert "customers" not in totals
    assert "pool_balance" not in totals


def test_ledger_can_be_grouped_out_of_order_without_mutating_source():
    d = single("movements")
    rows = d["rows"]
    rows[1:] = reversed(rows[1:])
    rec.verify(d)
    assert rows[1]["billno"] == "DEMO-OFF"


@pytest.mark.parametrize("problem", ["broken", "date", "ambiguous"])
def test_ledger_preserves_period_totals_but_has_no_unique_running_balance(problem):
    d = single("movements")
    rows = d["rows"]
    if problem == "broken":
        rows[1]["endAmt"] = "19.99"
    elif problem == "date":
        rows[2]["date"] = demo.BEGIN
    else:
        rows[2]["endAmt"] = -2  # Both entries now start at 5.
    with pytest.raises(ValueError, match="逐笔余额"):
        rec.verify(d)


def test_off_by_one_cent_and_missing_month():
    d = single("movements")
    d["control"]["periodEndAmt"] = "13.01"
    with pytest.raises(ValueError, match="余额"):
        rec.verify(d)
    with pytest.raises(ValueError, match="单月报表"):
        rec.analyse_month(demo.MONTH, {})


@pytest.mark.parametrize("channel", ["out", "err"])
def test_ego_both_receipt_channels(monkeypatch, tmp_path, channel):
    raw = b"{}"
    job = ("brand", demo.BEGIN, demo.END)
    (tmp_path / ("_".join(job) + ".json")).write_bytes(raw)
    receipt = {
        "report": "brand",
        "start": demo.BEGIN,
        "end": demo.END,
        "sha256": grab.hashlib.sha256(raw).hexdigest(),
    }

    class Proc:
        returncode = 0

        def __init__(self, *args, **kw):
            pass

        def communicate(self, script):
            assert b"/*__REPORT_CODE__*/" not in script
            data = ("EGO_SHYS_RECEIPT:" + json.dumps(receipt) + "\n").encode()
            return (data, b"") if channel == "out" else (b"", data)

    monkeypatch.setattr(grab.shutil, "which", lambda _: "ego-browser")
    monkeypatch.setattr(grab.subprocess, "Popen", Proc)
    config = {"plan": [job], "directory": str(tmp_path)}
    grab.run_ego(config)
    receipt["sha256"] = "a" * 64
    with pytest.raises(ValueError, match="指纹"):
        grab.run_ego(config)


def test_read_only_browser_rejects_other_domains_and_companies():
    source = (Path(grab.__file__).parent / "shuanghui_browser.js").read_text("utf-8")
    for forbidden in [
        "fetch(",
        "XMLHttpRequest(",
        "localStorage",
        "sessionStorage",
        "document.cookie",
        "exportExcel(",
        ".submit(",
        ".save(",
        ".ajax(",
        "eval(",
    ]:
        assert forbidden not in source
    js = (
        source
        + """
    const args={company:'演示',report:'brand',start:'2024-02-01',end:'2024-02-29',dryRun:true};
    global.location={origin:'https://cloud.shuanghuicloud.com',pathname:'/index.html'};
    global.document={querySelector:s=>s==='#enterpriseName0'?{innerText:'演示'}:null};
    (async()=>{
      if(!(await shuanghuiRead(args)).dryRun)throw Error('dry run');
      for(const extra of [{company:'其他'},{report:'submit'},{end:'2024-02-30'},
        {start:'2024-02-02'},{report:'sales'},{report:'toString'}]){
        try{await shuanghuiRead({...args,...extra});throw Error('allowed');}
        catch(e){if(!e.message.startsWith('SHYS '))throw e;}
      }
      location.origin='https://wrong.invalid';
      try{await shuanghuiRead(args);throw Error('allowed');}
      catch(e){if(!e.message.startsWith('SHYS '))throw e;}
    })().catch(e=>{console.error(e);process.exit(1)});
    """
    )
    if shutil.which("node"):
        subprocess.run(["node", "-"], input=js, text=True, check=True, capture_output=True)
