"""舟谱历史正成本与伪行号。模拟旧版已入库的数据，不靠新版重读旧文件。"""

import runpy
from pathlib import Path

import pytest
from sqlalchemy import text

from shangmao.connectors.adapters.dealer_bundle import build_standard_package_from_dealer_bundle
from shangmao.ingest.tabular_importer import ImportRejected, import_package

pytestmark = pytest.mark.contract
zp = runpy.run_path(str(Path(__file__).resolve().parents[2] / "fetchers/zhoupu/import_data.py"))
SALE = {
    "orderId": "S", "lineNo": "1", "orderDate": "2026-11-16",
    "consumerId": "C", "consumerName": "合成门店", "goodsId": "A", "goodsName": "试验商品",
    "baseUnitName": "瓶", "financeSalesBaseQuantity": 10, "financeSalesAmount": 100,
    "financeCostAmount": 60, "financeReturnBaseQuantity": 0, "financeReturnAmount": 0,
}
REFUND = dict(SALE, orderId="R", lineNo="R1", orderDate="2026-12-01",
              financeSalesBaseQuantity=-2, financeSalesAmount=-20, financeCostAmount=24,
              originalSalesOrderNo="S", originalSalesOrderLineNo="1")


def _package(seed, tmp_path, *entries):
    rows = zp["normalize_sales_rows"](entries, {}, {}, "")
    zp["write_csv_with_header"](tmp_path / "sales.csv", rows, zp["SALES_COLUMNS"])
    return build_standard_package_from_dealer_bundle(
        tmp_path, tenant_id=seed.tenant_id, source_system="zhoupu"
    ).package


def _legacy(seed, tmp_path):
    old = _package(seed, tmp_path, SALE)
    old.extra_raw_docs.clear()
    old.batch_hash = "wo51-before-upgrade"
    line = old.tables["sales_order_lines"][0]
    line.pop("cost_evidence", None)
    line.pop("cost_amount", None)
    line.update(line_no="1", line_key_kind="explicit", unit_cost="8.00")
    with seed.session() as s, s.begin():
        assert not import_package(s, old).skipped_as_duplicate
        assert import_package(s, old).skipped_as_duplicate


@pytest.mark.parametrize("authorize", [False, True])
def test_reimport_cannot_certify_or_append_legacy_order(seed, tmp_path, authorize):
    _legacy(seed, tmp_path)
    revised = _package(seed, tmp_path, dict(SALE, lineNo="L-001"))
    with seed.session() as s, pytest.raises(ImportRejected, match=r"旧.*空库"):
        import_package(s, revised, allow_confirmed_update=authorize)
    with seed.session() as s:
        assert s.execute(text(
            "SELECT count(*),sum(trade_unit_price_cents*trade_qty),sum(unit_cost_cents)"
            " FROM std_sales_order_lines WHERE tenant_id=:t"
        ), {"t": seed.tenant_id}).one() == (1, 10000, 800)
        assert s.scalar(text("SELECT count(*) FROM sync_batches WHERE tenant_id=:t"),
                        {"t": seed.tenant_id}) == 1


@pytest.mark.parametrize("ref", ["1", ""])
def test_standalone_return_does_not_reverse_legacy_cost(seed, tmp_path, ref):
    _legacy(seed, tmp_path)
    new = _package(seed, tmp_path, dict(REFUND, originalSalesOrderLineNo=ref))
    with seed.session() as s, s.begin():
        import_package(s, new)
        assert s.execute(text(
            "SELECT source_line_id, trade_unit_price_cents*trade_qty FROM std_return_lines"
            " WHERE tenant_id=:t"
        ), {"t": seed.tenant_id}).one() == (None, 2000)
        assert s.scalar(text(
            "SELECT status FROM sync_batch_coverage WHERE tenant_id=:t AND domain='cost'"
            " AND business_date='2026-12-01'"
        ), {"t": seed.tenant_id}) == "missing"


def test_explicit_line_change_never_matches_by_sku(seed, tmp_path):
    first = _package(seed, tmp_path, dict(SALE, lineNo="01"))
    altered = _package(seed, tmp_path, dict(SALE, lineNo="1", financeCostAmount=70))
    with seed.session() as s, s.begin():
        import_package(s, first)
        with pytest.raises(ImportRejected, match="行号"):
            import_package(s, altered, allow_confirmed_update=True)
        assert s.execute(text(
            "SELECT source_line_no, unit_cost_cents FROM std_sales_order_lines WHERE tenant_id=:t"
        ), {"t": seed.tenant_id}).all() == [("01", 600)]


def test_no_ordinal_repair_of_pending_refund(seed, tmp_path):
    sale = dict(SALE, lineNo="", financeReturnBaseQuantity=2, financeReturnAmount="")
    first = _package(seed, tmp_path, sale)
    second = _package(seed, tmp_path, dict(sale, financeReturnAmount=20))
    with seed.session() as s, s.begin():
        import_package(s, first)
        with pytest.raises(ImportRejected, match="唯一匹配"):
            import_package(s, second)


def test_ordinal_only_links_shipments_and_refunds_inside_batch(seed, tmp_path):
    no_id = dict(SALE, lineNo="")
    first = _package(seed, tmp_path, no_id)
    inline = dict(
        no_id, stockTime="2026-11-16", financeReturnBaseQuantity=2, financeReturnAmount=20
    )
    second = _package(seed, tmp_path, inline, dict(inline, orderId="T"))
    with seed.session() as s, s.begin():
        import_package(s, first)
        import_package(s, second)
        for table in ("std_return_lines", "std_delivery_lines"):
            assert s.execute(text(
                f"SELECT source_line_no, source_line_id IS NOT NULL FROM {table}"
                " WHERE tenant_id=:t ORDER BY source_line_no"
            ), {"t": seed.tenant_id}).all() == [("@1", False), ("@2", True)]


def test_reordering_explicit_rows_is_not_a_correction(seed, tmp_path):
    lines = [SALE, dict(SALE, lineNo="01")]
    first = _package(seed, tmp_path, *lines)
    second = _package(seed, tmp_path, *reversed(lines))
    with seed.session() as s, s.begin():
        import_package(s, first)
        summary = import_package(s, second)
        assert not summary.backfill_diffs
        assert s.scalar(text(
            "SELECT count(*) FROM std_sales_order_lines WHERE tenant_id=:t"
        ), {"t": seed.tenant_id}) == 2
