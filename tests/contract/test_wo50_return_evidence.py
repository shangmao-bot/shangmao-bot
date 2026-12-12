"""舟谱独立退货与核销证据。只使用合成数据。"""

import json
import runpy
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import text

from shangmao.api.cockpit_queries import CockpitFilters, query_overview
from shangmao.api.cockpit_queries_l23 import query_expenses_roi, query_finance
from shangmao.auth.viewer import ViewerContext
from shangmao.connectors.auto_fetch import import_existing_bundle
from shangmao.reconcile.safety_floor import evaluate_safety_floor

pytestmark = pytest.mark.contract
zp = runpy.run_path(str(Path(__file__).resolve().parents[2] / "fetchers/zhoupu/import_data.py"))
SALE = {
    "orderId": "S", "lineNo": "L1", "orderDate": "2026-11-16",
    "consumerId": "C", "consumerName": "合成门店",
    "goodsId": "G", "goodsName": "合成商品", "baseUnitName": "瓶",
    "financeSalesBaseQuantity": 10, "financeSalesAmount": 100, "financeCostAmount": 60,
    "financeReturnBaseQuantity": 0, "financeReturnAmount": 0,
}
RETURN = dict(
    SALE, orderId="R", originStr="RET01", lineNo="R1", orderDate="2026-11-17",
    financeSalesBaseQuantity=-2, financeSalesAmount=-20, financeCostAmount=16,
    originalSalesOrderNo="S", originalSalesOrderLineNo="L1",
)
PERIOD = CockpitFilters("2026-11-01", "2026-12-01", "2026-11-30")


def _load(seed, path, *sales):
    rows = zp["normalize_sales_rows"](sales, {}, {}, "")
    zp["write_csv_with_header"](path / "sales.csv", rows, zp["SALES_COLUMNS"])
    with seed.session() as s:
        result = import_existing_bundle(path, system="zhoupu", tenant_id=seed.tenant_id, session=s)
        assert result.ok
        return result


@pytest.mark.parametrize(
    ("order", "refund", "linked"),
    [
        (SALE, RETURN, True),
        (SALE, dict(RETURN, originalSalesOrderLineNo=""), True),
        (SALE, dict(RETURN, originalSalesOrderLineNo="L2"), False),
        (SALE, dict(RETURN, originalSalesOrderNo=""), False),
        (SALE, dict(RETURN, originalSalesOrderNo="outside"), False),
        (SALE, dict(RETURN, consumerId="C2", consumerName="另一家门店"), False),
        (SALE, dict(RETURN, baseUnitName="箱"), False),
        (dict(SALE, lineNo=""), dict(RETURN, originalSalesOrderLineNo="1"), False),
        (SALE, dict(RETURN, financeSalesBaseQuantity=0, financeSalesAmount=0,
                    financeReturnBaseQuantity=2, financeReturnAmount=20), True),
    ],
)
def test_standalone_return_only_verified_link_reverses_cost(
    seed, as_role, tmp_path, order, refund, linked
):
    _load(seed, tmp_path, order)
    result = _load(seed, tmp_path, refund)
    if not refund["originalSalesOrderNo"]:
        assert any("未提供原销售单号" in d for d in result.disclosures)
    assert _load(seed, tmp_path, refund).skipped_as_duplicate
    t = seed.tenant_id
    with as_role(t, "boss", "boss") as s:
        assert s.scalar(text(
            "SELECT source_line_id IS NOT NULL FROM std_return_lines WHERE tenant_id=:t"
        ), {"t": t}) is linked
        assert s.scalar(text(
            "SELECT status FROM sync_batch_coverage WHERE tenant_id=:t AND domain='cost'"
            " AND business_date='2026-11-17'"
        ), {"t": t}) == ("complete" if linked else "missing")
        kpi = query_overview(s, ViewerContext(t, "boss", "boss", False), PERIOD).data["kpi"]
        assert kpi["returns_cents"] == 2000
        assert kpi["net_sales_cents"] == 8000
        assert kpi["missing_cost_rows"] == (0 if linked else 1)
        if linked:
            assert kpi["gross_profit_one_cents"] == 3200


def test_same_sku_multiple_lines_cannot_guess_original(seed, tmp_path):
    _load(seed, tmp_path, SALE, dict(SALE, lineNo="L2", financeCostAmount=80),
          dict(RETURN, originalSalesOrderLineNo=""), dict(RETURN, originStr="RET02"))
    with seed.session() as s:
        assert s.execute(text(
            "SELECT r.doc_no, sl.source_line_no FROM std_return_lines rl"
            " JOIN std_returns r USING(return_id)"
            " LEFT JOIN std_sales_order_lines sl ON sl.line_id=rl.source_line_id"
            " WHERE r.tenant_id=:t ORDER BY r.doc_no"
        ), {"t": seed.tenant_id}).all() == [("RET-RET01", None), ("RET-RET02", "L1")]


def test_no_allocation_is_not_a_cash_loss(seed, as_role, tmp_path):
    (tmp_path / "payments.csv").write_text(
        "doc_no,business_date,trader_id,trader_name,trader_type,income,fee_amount\n"
        "P,2026-11-17,C,合成门店,STORE,500,1\n", encoding="utf-8"
    )
    (tmp_path / "summary.json").write_text(
        json.dumps({"warnings": ["fees_fetch_failed: HTTP 403"]})
    )
    result = _load(seed, tmp_path, SALE)
    assert any("费用抓取失败" in d for d in result.disclosures)
    assert any("核销金额待核" in d for d in result.disclosures)
    t = seed.tenant_id
    with as_role(t, "fin", "finance") as s:
        viewer = ViewerContext(t, "fin", "finance", False)
        finance = query_finance(s, viewer, PERIOD)
        assert finance.data["kpi"]["payment_total_cents"] == 50000
        assert finance.data["kpi"]["allocated_total_cents"] is None
        assert "std_payment_allocations" in finance.availability.missing_tables
        assert query_overview(s, viewer, PERIOD).data["fee_summary"] is None
        expenses = query_expenses_roi(s, viewer, PERIOD)
        assert expenses.availability.status == "locked"
        assert "抓取失败" in expenses.availability.unlock_hint
        report = evaluate_safety_floor(s, t, as_of_date=date(2026, 11, 30))
        assert not any(a.invariant_id.startswith("sf_02") for a in report.alerts)
        assert any("1 张收款单缺少核销" in d for d in report.disclosures)
    (tmp_path / "summary.json").write_text(json.dumps({"standard_rows": {"fees": 0}}))
    (tmp_path / "fees.csv").write_text("doc_no,amount\n", encoding="utf-8")
    recovered = _load(seed, tmp_path, SALE)
    assert any("费用表为 0 行" in d for d in recovered.disclosures)
    with as_role(t, "fin", "finance") as s:
        assert query_expenses_roi(s, viewer, PERIOD).data["kpi"]["total_fee_cents"] == 100


@pytest.mark.parametrize("amount", ["", "N/A", "0.00"])
def test_zhoupu_fee_amount_evidence(seed, as_role, tmp_path, amount):
    (tmp_path / "payments.csv").write_text(
        "doc_no,business_date,trader_id,trader_name,trader_type,income,fee_amount\n"
        "P,2026-11-17,C,合成门店,STORE,500,1\n", encoding="utf-8"
    )
    (tmp_path / "fees.csv").write_text(
        "doc_no,business_date,charge_type,amount\n"
        "F,2026-11-17,运输费,12.00\n"
        f"G,2026-11-17,陈列费,{amount}\n", encoding="utf-8"
    )
    if amount:
        (tmp_path / "summary.json").write_text(json.dumps({"standard_rows": {"fees": 2}}))
    result = _load(seed, tmp_path, SALE)
    t = seed.tenant_id
    with as_role(t, "fin", "finance") as s:
        viewer = ViewerContext(t, "fin", "finance", False)
        expenses = query_expenses_roi(s, viewer, PERIOD)
        if amount == "0.00":
            assert expenses.data["kpi"]["total_fee_cents"] == 1300
        else:
            assert any("费用金额" in d and "待核" in d for d in result.disclosures)
            assert expenses.availability.status == "locked"
            assert query_overview(s, viewer, PERIOD).data["fee_summary"] is None
    if amount != "0.00":
        (tmp_path / "fees.csv").write_text(
            "doc_no,business_date,charge_type,amount\n"
            "F,2026-11-17,运输费,12.00\nG,2026-11-17,陈列费,2.00\n", encoding="utf-8"
        )
        _load(seed, tmp_path, SALE)
        with as_role(t, "fin", "finance") as s:
            assert query_expenses_roi(s, viewer, PERIOD).data["kpi"]["total_fee_cents"] == 1500


def test_zhoupu_same_lines_need_source_numbers_before_import(seed, tmp_path):
    from shangmao.ingest.tabular_importer import ImportRejected

    no_key = dict(SALE, lineNo="")
    with pytest.raises(ImportRejected, match="1 张单据、1 组、3 行") as error:
        _load(seed, tmp_path, no_key, no_key, no_key)
    assert "line_no" in str(error.value)
    with seed.session() as s:
        assert s.scalar(text("SELECT count(*) FROM sync_batches WHERE tenant_id=:t"),
                        {"t": seed.tenant_id}) == 0
    orders = [dict(SALE, lineNo=n) for n in ("L1", "L2", "L3")]
    assert _load(seed, tmp_path, *orders).db_rows_per_table["sales_order_lines"] == 3
    assert _load(seed, tmp_path, *orders).skipped_as_duplicate
