"""待审金额、预演边界与交易行暂缓签收回归。"""

import json
from datetime import date, timedelta

from sqlalchemy import text

from shangmao.api.cockpit_queries_core import CockpitFilters, _pending_order_totals
from shangmao.auth.viewer import ViewerContext
from shangmao.connectors.adapters import is_source_integrity_ok, render_finance_signoff_markdown
from shangmao.connectors.runner import _verify_mapped_amounts, run_file_import_connector
from shangmao.sales.briefing import build_evening_summary, format_evening_text
from shangmao.semantic.answer import answer_question
from tests.contract.test_target_profit_engine_contract import (
    _seed_batch,
    _seed_customer,
    _seed_order,
    _seed_order_line,
    _seed_product,
)
from tests.contract.test_wo49_ingest_facts import SALE, _import, _kpi, _write
from tests.e2e.test_wo41_reconcile_and_systematic_fixes import _configure


def test_pending_missing_price_and_dry_run(seed, as_role, tmp_path):
    _write(tmp_path / "sales.csv", SALE, dict(SALE, sku_id="H", amount="", unit_price=""))
    dry = _import(seed, tmp_path, dry_run=True)
    assert dry.ok
    assert "未写库" in dry.message
    assert "未检查冻结期和重复批次" in dry.message
    with seed.session() as s:
        assert not s.scalar(
            text("SELECT 1 FROM sync_batches WHERE tenant_id=:t"), {"t": seed.tenant_id}
        )
    assert _import(seed, tmp_path).ok
    assert _kpi(seed, as_role)["pending_confirmation_order_count"] == 1
    assert _kpi(seed, as_role)["pending_confirmation_amount_cents"] is None
    assert _kpi(seed, as_role, sku="K")["pending_confirmation_amount_cents"] == 10000
    assert _kpi(seed, as_role, sku="H")["pending_confirmation_amount_cents"] is None


def test_pending_reversal_and_header_amount(seed, as_role):
    t = seed.tenant_id
    with seed.session() as db, db.begin():
        batch = _seed_batch(db, t, "pending")
        cid = _seed_customer(db, t, "甲")
        pid = _seed_product(db, t, "K", "甲品", "测试", 600, [])
        orig = _seed_order(db, t, batch, cid, "A", "2026-11-01")
        _seed_order_line(db, t, orig, pid, 2, 1000, 600)
        rev = _seed_order(
            db,
            t,
            batch,
            cid,
            "REV",
            "2026-11-10",
            status="pending_confirmation",
            is_reversal=True,
            original_doc_id=orig,
        )
        _seed_order_line(db, t, rev, pid, 2, 1000, 600)
        _seed_order(
            db, t, batch, cid, "HDR", "2026-11-10", status="pending_confirmation", header_amt=500
        )
    with as_role(t, "boss", "boss") as s:
        for sku, expected in (("K", (1, -2000)), (None, (2, -1500)), ("H", (0, 0))):
            f = CockpitFilters("2026-11-01", "2026-12-01", "2026-11-30", sku=sku)
            assert _pending_order_totals(s, ViewerContext(t, "boss", "boss", False), f) == expected


def test_quarantine_precedes_report_check_on_first_and_duplicate_import(seed, tmp_path):
    inst = tmp_path / "inst"
    manifest = _configure(inst, "generic-l1-erp")
    src = tmp_path / "source"
    src.mkdir()
    (src / "customers.csv").write_text("客户编码,名称,客户类型\nC,甲,terminal\n")
    (src / "products.csv").write_text("商品编码,名称,品类\nK,甲品,测试\n")
    (src / "warehouses.csv").write_text("名称,仓库类型\n主仓,main\n")
    (src / "sales_orders.csv").write_text(
        "单据号,业务日期,客户名称,线路\nA,2026-11-16,未知店,测试\n"
    )
    (src / "sales_order_lines.csv").write_text(
        "单据号,行号,商品编码,交易单位,交易数量,成交单价,基础单位,基础数量\nA,1,K,瓶,2,15.00,瓶,2\n"
    )
    (src / "inventory_snapshots.csv").write_text(
        "快照日期,仓库名称,商品编码,现存数量\n2026-11-16,主仓,K,10\n"
    )
    (src / "_source_status.json").write_text(
        json.dumps(
            {
                "authorized": True,
                "official_control_total": {"sales": "30.00"},
                "settlement_grain": "line",
            }
        )
    )
    for duplicate in (False, True):
        with seed.session() as s, s.begin():
            result = run_file_import_connector(
                manifest,
                source_dir=src,
                tenant_id=seed.tenant_id,
                session=s,
                instance_dir=inst,
                quarantine_unresolved=True,
            )
            receipt = result.report.reconciliation_receipt
            recon = receipt["db_reconciliation"]
            assert recon["skipped_as_duplicate"] is duplicate
            assert not recon["reconciled"]
            assert recon["source_integrity_reason"] == "pending_source_items"
            assert receipt["source_totals"]["report_control_check"]["matched"] is None
            signoff = render_finance_signoff_markdown(result.report.to_dict())
            assert "解挂回放" in signoff
            assert "暂缓财务终签" in signoff
            assert "报表金额与控制数不符" not in signoff


def test_report_controls_distinguish_existing_rows_from_real_difference(seed):
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        batch = _seed_batch(s, t, "verify")
        cid = _seed_customer(s, t, "甲")
        pid = _seed_product(s, t, "K", "甲品", "测试", 600, [])
        oid = _seed_order(s, t, batch, cid, "A", "2026-11-01")
        _seed_order_line(s, t, oid, pid, 2, 1000, 600)
        totals = {
            "integrity_status": "verified",
            "settlement_grain": "line",
            "official_control_total": {"sales": "20.01"},
            "official_control_check": {"matched": True, "status": "matched"},
        }
        receipt = {"source_totals": totals}
        _verify_mapped_amounts(s, t, batch, receipt, pending={}, skipped={"sales_order_lines": 1})
        assert is_source_integrity_ok(receipt) == (False, "skipped_existing")
        signoff = render_finance_signoff_markdown({"reconciliation_receipt": receipt})
        assert "请跨批核对" in signoff
        assert "报表金额与控制数不符" not in signoff
        _verify_mapped_amounts(s, t, batch, receipt, pending={}, skipped={})
        assert is_source_integrity_ok(receipt) == (False, "report_control_mismatch")
        assert "报表金额与控制数不符" in render_finance_signoff_markdown(
            {"reconciliation_receipt": receipt}
        )
        totals["official_control_total"]["sales"] = "20.00"
        _verify_mapped_amounts(s, t, batch, receipt, pending={}, skipped={"customers": 1})
        assert is_source_integrity_ok(receipt) == (True, "verified")


def test_evening_and_semantic_share_pending_values(seed, as_role, tmp_path):
    _write(tmp_path / "sales.csv", SALE, dict(SALE, sku_id="H", amount="", unit_price=""))
    assert _import(seed, tmp_path).ok
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        b = _seed_batch(s, t, "pending-test")
        c = _seed_customer(s, t, "乙")
        p = _seed_product(s, t, "V", "乙", "测试", 600, [])
        orig = _seed_order(s, t, b, c, "BASE", "2026-11-10")
        _seed_order_line(s, t, orig, p, 1, 1000, 600)
        rev = _seed_order(
            s,
            t,
            b,
            c,
            "REV",
            "2026-11-11",
            status="pending_confirmation",
            is_reversal=True,
            original_doc_id=orig,
        )
        _seed_order_line(s, t, rev, p, 1, 1000, 600)
    with as_role(t, "boss", "boss") as s:
        for day, value, label in (
            (11, -1000, "-10.00 元"),
            (16, None, "金额待核"),
            (17, None, "销售同步范围待核"),
        ):
            d = date(2026, 11, day)
            ev = build_evening_summary(s, t, d, cutoff_at=str(d))
            ans = answer_question(
                s,
                template_name="period_net_sales",
                params={"period_start": str(d), "period_end": str(d + timedelta(days=1))},
                footnote_obj="全公司",
                footnote_caliber="净销",
                footnote_period=str(d),
                cutoff_at=str(d),
            )
            assert label in format_evening_text(ev)
            assert label in ans.text
            if day == 17:
                assert ev.gross_sales_cents is None
                assert ans.rows[0]["gross_sales_cents"] is None
                assert "售后" not in format_evening_text(ev) + ans.text
            else:
                assert (
                    ev.pending_confirmation_amount_cents
                    == ans.rows[0]["pending_confirmation_amount_cents"]
                    == value
                )
