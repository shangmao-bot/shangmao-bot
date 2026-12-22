"""两道对账 + 两级体检 + 冻结快照跨月披露（WO-04 放行门禁）。"""

from __future__ import annotations

import pytest
from sqlalchemy import text

from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.reconcile.freeze import freeze_period, recalc_and_disclose
from shangmao.reconcile.quality import Severity, run_quality_checks
from shangmao.reconcile.reconcile import drill_through, run_reconciliation

pytestmark = pytest.mark.unit

NOV = ("2026-11-01", "2026-12-01")


def _import(
    seed,
    tables: dict,
    batch_hash: str,
    *,
    cutoff_at: str = "2026-11-24T23:59:59+08:00",
) -> None:
    pkg = StandardPackage(
        tenant_id=seed.tenant_id,
        batch_hash=batch_hash,
        data_cutoff_at=cutoff_at,
        exporter_name="test",
        tables=tables,
    )
    with seed.session() as s:
        import_package(s, pkg)
        s.commit()


def _basic_tables(amount: str = "100.00") -> dict:
    return {
        "customers": [{"external_code": "C1", "name": "对账客户", "customer_role": "terminal"}],
        "products": [{"sku": "A", "name": "商品A", "base_category": "乳品", "unit_cost": "50.00"}],
        "sales_orders": [{"doc_no": "S-1", "business_date": "2026-11-02",
                          "customer_name": "对账客户"}],
        "sales_order_lines": [{"doc_no": "S-1", "sku": "A", "trade_unit": "箱",
                               "trade_qty": "1", "trade_unit_price": amount,
                               "base_unit": "瓶", "base_qty": "12"}],
        "returns": [],
    }


class TestFirstReconciliation:
    def test_three_numbers_tie_out(self, seed):
        tables = _basic_tables("100.00")
        tables["ar_snapshots"] = [{"snapshot_date": "2026-11-24",
                                   "snapshot_scope": "full",
                                   "customer_name": "对账客户", "balance": "100.00"}]
        _import(seed, tables, "h-rec-1")
        with seed.session() as s:
            report = run_reconciliation(
                s, seed.tenant_id, *NOV,
                reported_net_sales_cents=100_00,
                reported_inventory_cents=0,
                reported_ar_cents=100_00,
            )
            assert report.all_matched

    def test_mismatch_is_reported_not_hidden(self, seed):
        _import(seed, _basic_tables("100.00"), "h-rec-2")
        with seed.session() as s:
            report = run_reconciliation(
                s, seed.tenant_id, *NOV,
                reported_net_sales_cents=99_00,  # 报表错 1 元
                reported_inventory_cents=0,
                reported_ar_cents=0,
            )
            assert not report.all_matched
            net = next(c for c in report.checks if c.name == "net_sales")
            assert net.diff_cents == 100


class TestDrillThrough:
    def test_doc_to_raw_chain(self, seed):
        _import(seed, _basic_tables(), "h-drill")
        with seed.session() as s:
            chain = drill_through(s, seed.tenant_id, "S-1")
            levels = [c["level"] for c in chain]
            assert levels[0] == "std_sales_orders"
            assert "std_sales_order_lines" in levels
            assert "raw_documents" in levels
            assert "sync_batches" in levels


class TestQualityMatrix:
    def test_main_sku_zero_cost_is_blocking(self, seed):
        tables = _basic_tables("999999.00")
        tables["products"] = [{"sku": "A", "name": "无成本主销品", "base_category": "乳品"}]
        _import(seed, tables, "h-q-1")
        with seed.session() as s:
            issues = run_quality_checks(s, seed.tenant_id)
            assert any(i.severity is Severity.BLOCKING and i.code == "main_sku_zero_cost"
                       for i in issues)

    def test_tail_zero_cost_is_tolerable(self, seed):
        tables = _basic_tables("1.00")  # 长尾小额
        tables["products"] = [{"sku": "A", "name": "无成本长尾品", "base_category": "乳品"}]
        _import(seed, tables, "h-q-2")
        with seed.session() as s:
            issues = run_quality_checks(s, seed.tenant_id)
            blocking = [i for i in issues if i.severity is Severity.BLOCKING]
            tolerable = [i for i in issues if i.severity is Severity.TOLERABLE]
            assert not blocking
            assert any(i.code == "tail_zero_cost" for i in tolerable)


def _cover_november(session, tenant_id: str, tag: str) -> None:
    bid = int(
        session.execute(
            text(
                "INSERT INTO sync_batches"
                " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                " VALUES (:t, '2026-11-30T23:59:59+08:00', 'test', :h)"
                " RETURNING batch_id"
            ),
            {"t": tenant_id, "h": f"cov-nov-{tag}-{tenant_id}"},
        ).scalar_one()
    )
    session.execute(
        text(
            "INSERT INTO sync_batch_coverage"
            " (tenant_id, batch_id, domain, business_date, status, reason)"
            " SELECT :t, :b, d, day::date, 'complete', 'full Nov coverage'"
            " FROM (VALUES ('sales_lines'), ('returns')) AS domains(d)"
            " CROSS JOIN generate_series(DATE '2026-11-01', DATE '2026-11-30', '1 day') AS day"
        ),
        {"t": tenant_id, "b": bid},
    )


class TestFreezeAndDisclosure:
    def test_freeze_then_unchanged_recalc_is_silent(self, seed):
        _import(seed, _basic_tables("100.00"), "h-f-1")
        with seed.session() as s:
            _cover_november(s, seed.tenant_id, "silent")
            v = freeze_period(s, seed.tenant_id, "net_sales", "2026-11", *NOV,
                              "2026-11-30T23:59:59+08:00")
            assert v == 100_00
            s.commit()
        with seed.session() as s:
            assert recalc_and_disclose(s, seed.tenant_id, "net_sales", "2026-11", *NOV) is None

    def test_reversal_after_freeze_discloses_diff(self, seed):
        tables = _basic_tables("100.00")
        _import(seed, tables, "h-f-2")
        with seed.session() as s:
            _cover_november(s, seed.tenant_id, "rev")
            freeze_period(s, seed.tenant_id, "net_sales", "2026-11", *NOV,
                          "2026-11-30T23:59:59+08:00")
            s.commit()
        # 月底后反过账：红冲单进 11 月
        reversal = _basic_tables("100.00")
        reversal["sales_orders"] = [{"doc_no": "S-1R", "business_date": "2026-11-30",
                                     "customer_name": "对账客户", "is_reversal": True}]
        reversal["sales_order_lines"] = [{"doc_no": "S-1R", "sku": "A", "trade_unit": "箱",
                                          "trade_qty": "1", "trade_unit_price": "100.00",
                                          "base_unit": "瓶", "base_qty": "12"}]
        _import(seed, reversal, "h-f-3", cutoff_at="2026-11-30T23:59:59+08:00")
        with seed.session() as s:
            disclosure = recalc_and_disclose(s, seed.tenant_id, "net_sales", "2026-11", *NOV)
            assert disclosure is not None
            assert disclosure.old_value_cents == 100_00
            assert disclosure.new_value_cents == 0
            cnt = s.execute(
                text("SELECT count(*) FROM metric_recalc_diffs WHERE tenant_id = :t"),
                {"t": seed.tenant_id},
            ).scalar()
            assert cnt == 1
