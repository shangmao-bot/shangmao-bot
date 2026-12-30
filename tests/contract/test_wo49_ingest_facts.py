"""WO-49：合成标准包经 PostgreSQL 入账后验证跨批次更正和驾驶舱口径。"""

import csv
import json
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import text

from shangmao.api.alert_radar import query_alert_radar
from shangmao.api.cockpit_queries_core import CockpitFilters
from shangmao.api.cockpit_queries_overview import query_overview
from shangmao.auth.viewer import ViewerContext
from shangmao.connectors.adapters.dealer_bundle import build_standard_package_from_dealer_bundle
from shangmao.connectors.auto_fetch import import_existing_bundle
from shangmao.ingest.tabular_importer import ImportRejected, import_package
from shangmao.inventory.expiry_clearance_estimator import evaluate_expiry_clearance
from shangmao.reconcile.freeze import freeze_period

SALE = {
    "order_id": "A",
    "order_status": "confirmed",
    "store_id": "S",
    "store_name": "合成店",
    "sku_id": "K",
    "sku_name": "合成货品",
    "quantity": "10",
    "amount": "100",
    "unit_price": "10",
    "cost_price": "6",
    "source_system": "zhoupu",
    "source_table": "toliman_report_sales_detail",
    "data_confidence": "baseCostPrice",
    "source_base_qty": "10",
    "source_base_unit": "袋",
    "source_cost_price": "6",
    "order_date": "2026-11-16",
    "return_quantity": "0",
    "return_amount": "0",
    "unit_basis": "袋",
}


def _write(path: Path, *rows: dict) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as out:
        writer = csv.DictWriter(out, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)


def _import(seed, path, **kwargs):
    with seed.session() as s:
        return import_existing_bundle(
            path, system="zhoupu", tenant_id=seed.tenant_id, session=s, **kwargs
        )


def _kpi(seed, as_role, **filters):
    with as_role(seed.tenant_id, "boss-1", "boss") as s:
        return query_overview(
            s,
            ViewerContext(seed.tenant_id, "boss-1", "boss", False),
            CockpitFilters("2026-11-01", "2026-12-01", "2026-11-30", **filters),
        ).data["kpi"]


def test_pending_return_repaired_in_place_and_ambiguous_change_rejected(seed, as_role, tmp_path):
    path = tmp_path / "sales.csv"
    sale = dict(SALE, line_no="L1")
    _write(path, dict(sale, return_quantity="2", return_amount=""))
    assert _import(seed, tmp_path).ok
    assert _kpi(seed, as_role)["net_sales_cents"] is None
    _write(path, dict(sale, return_quantity="3", return_amount="20"))
    with pytest.raises(ImportRejected, match="唯一匹配"):
        _import(seed, tmp_path)
    assert _kpi(seed, as_role)["net_sales_cents"] is None
    _write(path, dict(sale, return_quantity="2", return_amount="20"))
    mismatch = build_standard_package_from_dealer_bundle(
        tmp_path, tenant_id=seed.tenant_id, source_system="zhoupu"
    ).package
    mismatch.tables["returns"][0]["header_return_amount"] = "20.01"
    with seed.session() as s, s.begin(), pytest.raises(ImportRejected, match="相差 1 分"):
        import_package(s, mismatch)
    assert _kpi(seed, as_role)["net_sales_cents"] is None
    assert _import(seed, tmp_path).ok
    assert _import(seed, tmp_path).skipped_as_duplicate
    k = _kpi(seed, as_role)
    assert (k["returns_cents"], k["net_sales_cents"], k["gross_profit_one_cents"]) == (
        2000,
        8000,
        3200,
    )
    with seed.session() as session:
        assert (
            session.execute(
                text("SELECT trade_unit_price_cents FROM std_return_lines WHERE tenant_id=:t"),
                {"t": seed.tenant_id},
            ).scalar_one()
            == 1000
        )


def test_explicit_cancel_restore_replay_and_frozen_month(seed, as_role, tmp_path):
    path = tmp_path / "sales.csv"
    b = dict(SALE, order_id="B")
    _write(path, SALE, b)
    assert _import(seed, tmp_path).ok
    _write(path, b)
    assert _import(seed, tmp_path).ok
    assert _kpi(seed, as_role)["valid_order_count"] == 2
    _write(path, dict(SALE, order_status="已取消"), b)
    assert _import(seed, tmp_path, allow_confirmed_update=True).ok
    assert _import(seed, tmp_path, allow_confirmed_update=True).skipped_as_duplicate
    k = _kpi(seed, as_role)
    assert (k["valid_order_count"], k["net_sales_cents"]) == (1, 10000)
    assert k["pending_confirmation_order_count"] == 0
    _write(path, SALE, b)
    assert _import(seed, tmp_path, allow_confirmed_update=True).ok
    assert _import(seed, tmp_path, allow_confirmed_update=True).skipped_as_duplicate
    assert _kpi(seed, as_role)["net_sales_cents"] == 20000
    with seed.session() as s, s.begin():
        cov_batch = int(
            s.execute(
                text(
                    "INSERT INTO sync_batches"
                    " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                    " VALUES (:t, '2026-11-30T23:59:59+08:00', 'zhoupu', :h)"
                    " RETURNING batch_id"
                ),
                {"t": seed.tenant_id, "h": f"cov-nov-{seed.tenant_id}"},
            ).scalar_one()
        )
        s.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status, reason)"
                " SELECT :t, :b, d, day::date, 'complete', 'full Nov coverage'"
                " FROM (VALUES ('sales_lines'), ('returns')) AS domains(d)"
                " CROSS JOIN generate_series(DATE '2026-11-01', DATE '2026-11-30', '1 day') AS day"
            ),
            {"t": seed.tenant_id, "b": cov_batch},
        )
        assert (
            freeze_period(
                s,
                seed.tenant_id,
                "net_sales",
                "2026-11",
                "2026-11-01",
                "2026-12-01",
                "2026-12-01T00:00:00+08:00",
            )
            == 20000
        )
    _write(path, dict(SALE, order_status="已取消"), b)
    with pytest.raises(ImportRejected, match="冻结"):
        _import(seed, tmp_path, allow_confirmed_update=True)
    assert _kpi(seed, as_role)["net_sales_cents"] == 20000


def test_estimated_cost_and_missing_price_not_verified(seed, as_role, tmp_path):
    _write(
        tmp_path / "sales.csv",
        dict(SALE, data_confidence="current_cost_estimate"),
        dict(SALE, order_id="B", sku_id="H", unit_price="", amount=""),
        dict(SALE, order_id="C", sku_id="G", unit_price="0", amount="0"),
    )
    assert _import(seed, tmp_path).ok
    k = _kpi(seed, as_role, sku="K")
    assert k["gross_profit_one_cents"] is None
    assert k["pending_confirmation_order_count"] == 0
    with seed.session() as session:
        rows = session.execute(
            text(
                "SELECT doc_no, order_status, is_free_gift, unit_cost_cents "
                "FROM std_sales_order_lines l JOIN std_sales_orders o USING(order_id) "
                "WHERE o.tenant_id=:t ORDER BY doc_no"
            ),
            {"t": seed.tenant_id},
        ).all()
        assert rows == [
            ("A", "confirmed", False, None),
            ("B", "pending_confirmation", False, 600),
            ("C", "confirmed", True, 600),
        ]


@pytest.mark.parametrize("nested", [False, True])
def test_expiry_lots_and_capture_day_identity(seed, as_role, tmp_path, nested):
    stock = {
        "sku_id": "K",
        "sku_name": "合成货品",
        "warehouse": "主仓",
        "quantity": "1",
        "unit_cost": "6",
        "stocktake_at": "",
        "expiry_date": "2026-12-01",
    }
    path = tmp_path / "inventory.csv"
    if nested:
        lots = [
            {"on_hand": "1", "expiry_date": "2026-12-01"},
            {"on_hand": "99", "expiry_date": "2027-12-01"},
        ]
        _write(path, dict(stock, quantity="100", expiry_lots=json.dumps(lots)))
    else:
        _write(path, stock, dict(stock, quantity="99", expiry_date="2027-12-01", unit_cost="8"))
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        for day, duplicate in (("2026-11-29", False), ("2026-11-30", False), ("2026-11-30", True)):
            package = build_standard_package_from_dealer_bundle(
                tmp_path,
                tenant_id=t,
                source_system="zhoupu",
                snapshot_date_fallback=day,
            ).package
            assert import_package(s, package).skipped_as_duplicate is duplicate
        assert s.scalars(
            text("SELECT on_hand FROM std_inventory_snapshots WHERE tenant_id=:t"), {"t": t}
        ).all() == [100, 100]
        assert not s.scalar(
            text(
                "SELECT has_column_privilege('smb_sales', 'std_inventory_snapshots', "
                "'expiry_lots', 'SELECT')"
            )
        )
    with as_role(t, "boss-1", "boss") as s:
        report = evaluate_expiry_clearance(s, t, as_of_date=date(2026, 11, 30))
        assert [x.on_hand for x in report.sellable_near_expiry] == [1]
        assert report.total_known_book_cost_cents == 600


def test_monthly_shipments_are_not_orders(seed, as_role, tmp_path):
    _write(
        tmp_path / "sales.csv",
        dict(SALE, order_date="2026-11-01", data_confidence="monthly_summary"),
    )
    with seed.session() as session:
        assert import_existing_bundle(
            tmp_path, system="qince", tenant_id=seed.tenant_id, session=session
        ).ok
        assert (
            session.scalar(
                text("SELECT count(*) FROM std_sales_orders WHERE tenant_id=:t"),
                {"t": seed.tenant_id},
            )
            == 0
        )
    assert _kpi(seed, as_role)["monthly_report_count"] == 1


def test_purchase_quantity_precheck_and_cancel(seed, tmp_path):
    path = tmp_path / "purchases.csv"
    po = {
        "doc_no": "PO-1",
        "business_date": "2026-11-16",
        "supplier_name": "合成",
        "sku_id": "K",
        "sku_name": "合成品",
        "quantity": "",
        "amount": "200",
        "po_status": "confirmed",
        "warehouse": "主仓",
    }
    _write(path, po)
    for dry_run in (True, False):
        with pytest.raises(ImportRejected, match=r"PO-1.*采购数量"):
            _import(seed, tmp_path, dry_run=dry_run)
    for status in ("pending", "confirmed", "cancelled"):
        _write(path, dict(po, quantity="20", po_status=status))
        assert _import(seed, tmp_path).ok
        with seed.session() as s:
            assert s.scalar(
                text("SELECT po_status FROM std_purchase_orders WHERE tenant_id=:t"),
                {"t": seed.tenant_id},
            ) == (None if status == "pending" else status)


def test_order_pending_when_second_line_has_no_price(seed, as_role, tmp_path):
    _write(tmp_path / "sales.csv", SALE, dict(SALE, sku_id="H", amount="", unit_price=""))
    assert _import(seed, tmp_path).ok
    k = _kpi(seed, as_role)
    assert k["pending_confirmation_order_count"] == 1
    assert (k["valid_order_count"], k["gross_profit_one_cents"]) == (0, None)


def test_lot_conflict_discloses_risk_without_counting_all_stock(seed, as_role, tmp_path):
    _write(
        tmp_path / "inventory.csv",
        {
            "sku_id": "K",
            "sku_name": "测试品",
            "warehouse": "主仓",
            "quantity": "10",
            "stocktake_at": "2026-11-30",
            "expiry_date": "2026-12-01",
            "expiry_lots": json.dumps([{"expiry_date": "2026-12-01", "on_hand": 12}]),
        },
    )
    result = _import(seed, tmp_path)
    assert result.ok
    assert any("超过结存" in warning for warning in result.warnings)
    with as_role(seed.tenant_id, "boss-1", "boss") as s:
        report = evaluate_expiry_clearance(s, seed.tenant_id, as_of_date=date(2026, 11, 30))
        assert not report.sellable_near_expiry
        assert "最早效期" in "".join(report.disclosures)
    with as_role(seed.tenant_id, "sales-1", "sales") as s:
        assert s.scalar(text("SELECT on_hand FROM std_inventory_snapshots")) == 10


def test_purchase_status_descriptions(seed, tmp_path):
    po = {
        "doc_no": "P1",
        "business_date": "2026-11-16",
        "supplier_name": "测试供应商",
        "sku_id": "K",
        "sku_name": "测试品",
        "quantity": "10",
        "amount": "120",
        "po_status": "已审核通过",
        "warehouse": "主仓",
    }
    _write(
        tmp_path / "purchases.csv",
        po,
        dict(po, doc_no="P2", po_status="已完成(部分入库)"),
        dict(po, doc_no="P3", po_status="上报中"),
    )
    result = _import(seed, tmp_path)
    assert result.ok
    assert "上报中" in "".join(result.warnings)
    with seed.session() as s:
        assert s.execute(
            text(
                "SELECT o.doc_no, l.trade_qty * l.trade_unit_price_cents "
                "FROM std_purchase_orders o JOIN std_purchase_order_lines l USING(po_id) "
                "WHERE o.tenant_id=:t ORDER BY o.doc_no"
            ),
            {"t": seed.tenant_id},
        ).all() == [("P1", 12000), ("P2", 12000)]


@pytest.mark.parametrize(
    ("grain", "header_amount", "expected_cents", "full_controls"),
    [
        ("line", "", None, False),
        ("line", "0.00", 2504, True),
        ("aggregate", "0.00", 2503, True),
        ("line", "0.00", 2504, False),
    ],
)
def test_generic_coverage_privacy_and_settlement(
    seed, as_role, tmp_path, grain, header_amount, expected_cents, full_controls
):
    import shutil

    import yaml

    from shangmao.connectors.adapters import render_finance_signoff_markdown
    from shangmao.connectors.runner import run_file_import_connector

    cfg = Path(__file__).resolve().parents[2] / "configs/connectors/generic-l1-erp"
    manifest = yaml.safe_load((cfg / "manifest.yaml").read_text())
    for output in manifest["outputs"]:
        if output.get("amount_unit") == "yuan":
            output.update(amount_unit_verified=True, amount_unit_evidence="合成数据按元记账")
    (tmp_path / "manifest.yaml").write_text(yaml.safe_dump(manifest))
    shutil.copyfile(cfg / "mapping.yaml", tmp_path / "mapping.yaml")
    (tmp_path / "customers.csv").write_text(
        "客户编码,名称,客户类型,手机号,联系微信,家庭地址,私有扩展\nS,合成店,terminal,X,Y,Z,W\n"
    )
    (tmp_path / "products.csv").write_text("商品编码,名称,品类\nK,合成品,测试\n")
    (tmp_path / "warehouses.csv").write_text("名称,仓库类型\n主仓,main\n")
    (tmp_path / "sales_orders.csv").write_text(
        "单据号,业务日期,客户名称,线路\nA,2026-11-16,合成店,测试\nB,2026-11-16,合成店,测试\n"
    )
    (tmp_path / "inventory_snapshots.csv").write_text(
        "快照日期,仓库名称,商品编码,现存数量\n2026-11-16,主仓,K,10\n"
    )
    header = "单据号,行号,商品编码,交易单位,交易数量,成交单价,基础单位,基础数量\n"
    (tmp_path / "sales_order_lines.csv").write_text(
        header + "A,1,K,kg,1.5,10.01,kg,1.5\nB,1,K,kg,1.5,10.01,kg,1.5\n"
    )
    (tmp_path / "returns.csv").write_text(
        "单据号,业务日期,客户名称,退货金额\nR1,2026-11-16,合成店,\n"
        f"R2,2026-11-16,合成店,{header_amount}\n"
    )
    (tmp_path / "return_lines.csv").write_text(header + "R1,1,K,kg,1,5,kg,1\n")
    ctrl = {"sales": "30.04" if grain == "line" else "30.03"}
    if full_controls:
        ctrl.update(returns="5.00", net=f"{expected_cents / 100:.2f}")
    (tmp_path / "_source_status.json").write_text(
        json.dumps(
            {
                "authorized": True,
                "official_control_total": ctrl,
                "settlement_grain": grain,
            }
        )
    )
    with seed.session() as s, s.begin():
        result = run_file_import_connector(
            tmp_path / "manifest.yaml", source_dir=tmp_path, tenant_id=seed.tenant_id, session=s
        )
        assert result.import_summary, result.report.blocking_errors
        receipt = result.report.reconciliation_receipt
        assert receipt["db_reconciliation"]["reconciled"] is full_controls
        assert receipt["source_totals"]["verified_metrics"] == {
            "sales": True,
            "returns": full_controls,
            "net": full_controls,
        }
        signoff = render_finance_signoff_markdown(result.report.to_dict())
        assert ("可供财务签收" in signoff) is full_controls
        if expected_cents and not full_controls:
            assert "禁止整批签收" in signoff
            assert "销售已核 / 退货待核 / 净销待核" in signoff
        assert s.scalar(
            text("SELECT payload FROM raw_documents WHERE tenant_id=:t AND doc_type='customers'"),
            {"t": seed.tenant_id},
        ) == {"external_code": "S", "name": "合成店", "customer_role": "terminal"}
    assert _kpi(seed, as_role)["net_sales_cents"] == expected_cents


@pytest.mark.parametrize("lots", [[], [{"expiry_date": "2026-12-01", "available": "5"}]])
def test_missing_lot_quantities_never_use_entire_snapshot(seed, as_role, tmp_path, lots):
    t = seed.tenant_id
    _write(
        tmp_path / "inventory.csv",
        {
            "sku_id": "K",
            "sku_name": "测试品",
            "warehouse": "主仓",
            "quantity": "100",
            "unit_cost": "6",
            "expiry_date": "2026-12-01",
            "stocktake_at": "2026-11-30",
        },
    )
    package = build_standard_package_from_dealer_bundle(
        tmp_path,
        tenant_id=t,
        source_system="zhoupu",
    ).package
    package.tables["inventory_snapshots"][0]["expiry_lots"] = lots
    with seed.session() as s, s.begin():
        import_package(s, package)
        assert (
            s.scalar(
                text("SELECT expiry_lots FROM std_inventory_snapshots WHERE tenant_id=:t"), {"t": t}
            )
            == lots
        )
    with as_role(t, "boss-1", "boss") as s:
        report = evaluate_expiry_clearance(s, t, as_of_date=date(2026, 11, 30))
        assert not report.sellable_near_expiry
        assert "临期数量与货值待核" in "".join(report.disclosures)
        assert not report.total_known_book_cost_cents
        radar = query_alert_radar(
            s, ViewerContext(t, "boss-1", "boss", False),
            CockpitFilters("2026-11-01", "2026-12-01", "2026-11-30"),
        )
        assert "效期或批次数量" in radar["summary"]["coverage_note"]
        assert not radar["active_alerts"]


def test_explicit_reversal_link_same_batch_and_invalid_link_rollback(seed, tmp_path):
    t = seed.tenant_id
    _write(tmp_path / "sales.csv", dict(SALE, order_id="R"), SALE)
    package = build_standard_package_from_dealer_bundle(
        tmp_path, tenant_id=t, source_system="zhoupu"
    ).package
    reversal = package.tables["sales_orders"][0]
    reversal.update(is_reversal=True, original_doc_no="missing")
    with seed.session() as s, s.begin():
        with pytest.raises(ImportRejected, match="原单"):
            import_package(s, package)
        assert not s.scalar(
            text("SELECT count(*) FROM std_sales_orders WHERE tenant_id=:t"), {"t": t}
        )
        reversal["original_doc_no"] = "A"
        import_package(s, package)
        assert (
            s.scalar(
                text(
                    "SELECT orig.doc_no FROM std_sales_orders rev JOIN std_sales_orders orig "
                    "ON orig.order_id=rev.original_doc_id WHERE rev.tenant_id=:t AND rev.doc_no='R'"
                ),
                {"t": t},
            )
            == "A"
        )


@pytest.mark.parametrize("purchase", [False, True])
def test_cancellation_arrives_before_order(seed, tmp_path, purchase):
    if purchase:
        path = tmp_path / "purchases.csv"
        order = {
            "doc_no": "A",
            "business_date": "2026-11-16",
            "supplier_name": "合成",
            "sku_id": "K",
            "sku_name": "合成品",
            "quantity": "10",
            "amount": "120",
            "po_status": "confirmed",
            "warehouse": "主仓",
        }
        cancel = dict(order, po_status="cancelled")
        status, table = "po_status", "std_purchase_orders"
    else:
        path = tmp_path / "sales.csv"
        order, cancel = SALE, dict(SALE, order_status="已取消")
        status, table = "order_status", "std_sales_orders"
    _write(path, cancel)
    assert _import(seed, tmp_path).ok
    _write(path, order)
    with pytest.raises(ImportRejected, match="A 已先收到作废记录"):
        _import(seed, tmp_path)
    query = text(f"SELECT {status} FROM {table} WHERE tenant_id=:t AND doc_no='A'")
    with seed.session() as s:
        assert s.scalar(query, {"t": seed.tenant_id}) is None
    wrong_date = "business_date" if purchase else "order_date"
    _write(path, {**order, wrong_date: "2026-11-17"})
    with pytest.raises(ImportRejected, match="日期与原单不符"):
        _import(seed, tmp_path, allow_confirmed_update=True)
    _write(path, order)
    assert _import(seed, tmp_path, allow_confirmed_update=True).ok
    assert _import(seed, tmp_path).skipped_as_duplicate
    with seed.session() as s:
        assert s.scalar(query, {"t": seed.tenant_id}) == "confirmed"


def test_same_day_inventory_partial_refresh_preserves_only_compatible_lots(seed, tmp_path):
    stock = {
        "sku_id": "K",
        "sku_name": "合成品",
        "warehouse": "主仓",
        "quantity": "100",
        "available_quantity": "100",
        "unit_cost": "6",
        "stocktake_at": "2026-11-30",
    }
    lots = [
        {"expiry_date": "2026-12-01", "on_hand": "96", "available": "96"},
        {"expiry_date": "2026-11-29", "on_hand": "4", "available": "4"},
    ]
    query = text("SELECT expiry_date, expiry_lots FROM std_inventory_snapshots WHERE tenant_id=:t")

    def reload_stock(**changes):
        _write(tmp_path / "inventory.csv", {**stock, **changes})
        assert _import(seed, tmp_path).ok
        with seed.session() as s:
            return s.execute(query, {"t": seed.tenant_id}).one()

    original = reload_stock(expiry_lots=json.dumps(lots))
    assert original.expiry_date == date(2026, 11, 29)
    assert [lot["on_hand"] for lot in original.expiry_lots] == ["96", "4"]
    assert reload_stock() == original
    assert reload_stock(expiry_lots="[]") == original
    revised = reload_stock(expiry_date="2026-12-02", expiry_lots="[]")
    assert revised.expiry_date == date(2026, 12, 2)
    assert all(not lot["expiry_date"] for lot in revised.expiry_lots)
    assert reload_stock(available_quantity="90") == (None, None)
    corrected = reload_stock(expiry_date="2027-01-01")
    assert corrected.expiry_date == date(2027, 1, 1)
    assert reload_stock(quantity="105") == (None, None)
