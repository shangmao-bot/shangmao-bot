"""客户编码、独立批次、营业员归属及解挂回放的实库对照。"""

import csv

import pytest
from sqlalchemy import text

from shangmao.connectors.adapters.dealer_bundle import build_standard_package_from_dealer_bundle
from shangmao.ingest.tabular_importer import ImportRejected, import_package
from shangmao.ontology.quarantine import list_quarantine_rows, replay_quarantine
from tests.contract.test_credibility import _customer_package

pytestmark = pytest.mark.contract


def _import(seed, pkg, *, quarantine=True):
    with seed.session() as s:
        result = import_package(s, pkg, quarantine_unresolved=quarantine)
        s.commit()
        return result


def _pkg(t, i):
    pkg = _customer_package(t, i)
    header = pkg.tables["sales_orders"][0]
    who = {k: v for k, v in header.items() if k.startswith("customer_")}
    header.update(
        delivery_store_name=who["customer_name"], delivery_store_code=who["customer_code"]
    )
    pkg.tables.update(
        returns=[dict(doc_no=f"RET{i}", business_date=header["business_date"], **who)],
        assignments=[
            dict(
                rep_user_id=f"rep-{i}",
                valid_from="2020-01-01",
                assignment_source="erp_master",
                **who,
            )
        ],
        ar_snapshots=[
            dict(
                snapshot_date=header["business_date"],
                balance=f"{i}.00",
                snapshot_scope="full",
                **who,
            )
        ],
    )
    return pkg


@pytest.mark.parametrize("order", [(1, 2), (2, 1)])
@pytest.mark.parametrize("quarantine", [False, True])
def test_roles_and_documents_match_code(seed, as_role, order, quarantine):
    t = seed.tenant_id
    for i in order:
        _import(seed, _pkg(t, i), quarantine=quarantine)
    assert _import(seed, _pkg(t, order[-1])).skipped_as_duplicate
    with as_role(t, "owner", "boss") as s:
        rows = s.execute(
            text("""SELECT c.external_code,o.doc_no,p.doc_no,r.doc_no,ar.balance_cents,
                           a.rep_user_id,d.external_code
            FROM std_customers c JOIN std_sales_orders o ON o.billing_customer_id=c.customer_id
            JOIN std_customers d ON d.customer_id=o.delivery_store_id
            JOIN std_returns r ON r.customer_id=c.customer_id
            JOIN std_payments p ON p.customer_id=c.customer_id
            JOIN std_ar_snapshots ar ON ar.customer_id=c.customer_id
            JOIN std_assignments a ON a.customer_id=c.customer_id
            WHERE c.tenant_id=:t ORDER BY 1"""),
            {"t": t},
        ).all()
        assert rows == [
            (f"C-{i:03}", f"BILL-{i}", f"PAY{i}", f"RET{i}", i * 100, f"rep-{i}", f"C-{i:03}")
            for i in (1, 2)
        ]
        assert (
            s.scalar(
                text("""SELECT SUM(trade_qty*trade_unit_price_cents)
                              FROM std_sales_order_lines""")
            )
            == 3000
        )
    for i in (1, 2):
        with as_role(t, f"rep-{i}", "sales") as s:
            assert s.scalar(text("SELECT current_user")) == "smb_sales"
            assert s.scalars(text("SELECT external_code FROM std_customers")).all() == [f"C-{i:03}"]
            assert s.scalars(text("SELECT doc_no FROM std_sales_orders")).all() == [f"BILL-{i}"]
            assert s.scalars(text("SELECT doc_no FROM std_returns")).all() == [f"RET{i}"]
            assert s.scalars(text("SELECT doc_no FROM std_payments")).all() == [f"PAY{i}"]
            assert s.scalars(text("SELECT balance_cents FROM std_ar_snapshots")).all() == [100 * i]


def test_quarantined_headers_replay_their_own_customer(seed):
    t = seed.tenant_id
    _import(seed, _pkg(t, 1))
    pkg = _pkg(t, 2)
    for key in ["customers", "payments", "ar_snapshots", "assignments"]:
        pkg.tables.pop(key)
    _import(seed, pkg)
    with seed.session() as s:
        pending = list_quarantine_rows(s, t)
        assert {x["table_name"] for x in pending} == {
            "sales_orders",
            "sales_order_lines",
            "returns",
        }
        assert all(
            "C-001" in x["reason_detail"] and "C-002" in x["reason_detail"]
            for x in pending
            if x["table_name"] != "sales_order_lines"
        )
        assert replay_quarantine(s, t).still_pending_count == 3
    master = _pkg(t, 2)
    master.batch_hash += "-only"
    master.tables = {"customers": master.tables["customers"]}
    _import(seed, master)
    with seed.session() as s:
        assert replay_quarantine(s, t).resolved_count == 3
        assert replay_quarantine(s, t).resolved_count == 0
        assert s.execute(
            text("""SELECT c.external_code,o.doc_no,r.doc_no FROM std_customers c
            JOIN std_sales_orders o ON c.customer_id=o.billing_customer_id
                                    AND c.customer_id=o.delivery_store_id
            JOIN std_returns r ON c.customer_id=r.customer_id
            WHERE c.tenant_id=:t ORDER BY 1"""),
            {"t": t},
        ).all() == [("C-001", "BILL-1", "RET1"), ("C-002", "BILL-2", "RET2")]


def test_suffix_conflict_and_multi_source_identity(seed):
    t = seed.tenant_id
    pkg = _customer_package(t, 1)
    pkg.tables["customers"].append(
        {"external_code": "C-003", "name": "幸福便利店（C-002）", "customer_role": "terminal"}
    )
    _import(seed, pkg)
    _import(seed, _customer_package(t, 2))
    pkg = _customer_package(t, 3)
    pkg.tables["customers"][0]["external_code"] = "C-001"
    for tbl in ("sales_orders", "payments"):
        pkg.tables[tbl][0]["customer_code"] = "C-001"
    pkg.source_system = "other"
    _import(seed, pkg)
    with seed.session() as s:
        assert (
            s.scalar(text("SELECT COUNT(*) FROM std_customers WHERE tenant_id=:t"), {"t": t}) == 4
        )
        rows = s.execute(
            text("""SELECT c.source_system,c.external_code,o.doc_no FROM std_customers c
            JOIN std_sales_orders o ON c.customer_id=o.billing_customer_id WHERE c.tenant_id=:t
            ORDER BY 3"""),
            {"t": t},
        ).all()
        assert rows == [
            ("neutral_erp", "C-001", "BILL-1"),
            ("neutral_erp", "C-002", "BILL-2"),
            ("other", "C-001", "BILL-3"),
        ]


@pytest.mark.parametrize(
    "table", ["payments", "assignments", "ar_snapshots", "sales_orders", "returns"]
)
def test_uncoded_ambiguous_never_picks_first(seed, table):
    t = seed.tenant_id
    for i in (1, 2):
        _import(seed, _customer_package(t, i))
    pkg = _pkg(t, 3)
    pkg.tables = {table: pkg.tables[table]}
    row = pkg.tables[table][0]
    for k in ["customer_code", "delivery_store_code", "delivery_store_name"]:
        row.pop(k, None)
    if table in ("sales_orders", "returns"):
        result = _import(seed, pkg)
        assert result.pending_quarantined_rows == 1
        with seed.session() as s:
            detail = list_quarantine_rows(s, t)[0]["reason_detail"]
            assert "C-001" in detail and "C-002" in detail
            assert replay_quarantine(s, t).still_pending_count == 1
    else:
        try:
            _import(seed, pkg)
        except ImportRejected as exc:
            assert "C-001" in str(exc) and "C-002" in str(exc)
        else:
            raise AssertionError("无编码的重名客户未拒收")


def test_dealer_bundle_two_batches(seed, tmp_path):
    t = seed.tenant_id
    for i in (1, 2):
        code = f"C-{i:03}"
        doc = f"BILL-{i}"
        day = f"2026-12-0{i}"
        folder = tmp_path / str(i)
        folder.mkdir()
        with (folder / "stores.csv").open("w", encoding="utf-8", newline="") as fp:
            csv.writer(fp).writerows(
                [
                    ["store_id", "store_name", "area", "store_type", "salesperson"],
                    [code, "幸福便利店", f"区域{i}", "终端门店", f"业务员{i}"],
                ]
            )
        with (folder / "sales.csv").open("w", encoding="utf-8", newline="") as fp:
            csv.writer(fp).writerows(
                [
                    [
                        "order_id",
                        "origin_order_no",
                        "order_date",
                        "store_id",
                        "store_name",
                        "sku_id",
                        "sku_name",
                        "category",
                        "quantity",
                        "unit_price",
                        "cost_price",
                        "amount",
                        "return_quantity",
                        "return_amount",
                        "order_status",
                        "unit_basis",
                        "line_no",
                    ],
                    [
                        doc,
                        doc,
                        day,
                        code,
                        "幸福便利店",
                        "P1",
                        "茶饮",
                        "饮料",
                        i,
                        10,
                        6,
                        10 * i,
                        0,
                        0,
                        "confirmed",
                        "瓶",
                        "1",
                    ],
                ]
            )
        pkg = build_standard_package_from_dealer_bundle(
            folder, tenant_id=t, source_system="neutral_erp"
        ).package
        _import(seed, pkg)
        assert pkg.tables["sales_orders"][0].get("customer_code") == code
        assert pkg.tables["assignments"][0].get("customer_code") == code
    assert _import(seed, pkg).skipped_as_duplicate
    with seed.session() as s:
        assert s.execute(
            text("""SELECT c.external_code,o.doc_no,l.trade_qty*l.trade_unit_price_cents
            FROM std_customers c JOIN std_sales_orders o ON c.customer_id=o.billing_customer_id
            JOIN std_sales_order_lines l USING(order_id)
            WHERE c.tenant_id=:t ORDER BY 2"""),
            {"t": t},
        ).all() == [("C-001", "BILL-1", 1000), ("C-002", "BILL-2", 2000)]


@pytest.mark.parametrize("kind", ["lakala-yunzhanggui", "zhoupu-erp", "qince-sfa"])
def test_native_connectors_keep_codes_for_homonyms(tmp_path, seed, kind):
    from tests.contract.test_wo54_wave2a_ingest_adapters import (
        _manifest,
        _write_csv,
        load_lakala_package,
        load_qince_package,
        load_zhoupu_package,
    )

    t = seed.tenant_id
    folder = tmp_path / kind
    if kind == "lakala-yunzhanggui":
        loader = load_lakala_package
        _write_csv(
            folder / "sales.csv",
            [
                "order_id",
                "order_line_id",
                "order_date",
                "store_id",
                "store_name",
                "sku_code",
                "sku_name",
                "category",
                "sale_unit",
                "unit_conversion",
                "quantity",
                "amount",
                "line_refund_amount",
                "line_refund_quantity",
                "cost_amount",
                "order_status_code",
            ],
            [
                [
                    f"L{i}",
                    "L1",
                    "2026-10-27",
                    f"C{i}",
                    "同名店",
                    "SKU-1",
                    "青茶",
                    "饮品",
                    "瓶",
                    "1",
                    "300",
                    "300.00",
                    "1.00",
                    "1",
                    "10.00",
                    "5",
                ]
                for i in (1, 2)
            ],
        )
        _write_csv(
            folder / "stores.csv",
            ["store_id", "store_name", "salesperson", "status"],
            [[f"C{i}", "同名店", f"业务员{i}", "1"] for i in (1, 2)],
        )
    elif kind == "zhoupu-erp":
        loader = load_zhoupu_package
        _write_csv(
            folder / "品牌销售明细.csv",
            [
                "商品名称",
                "条码",
                "客户名称",
                "客户编码",
                "仓库",
                "结算数量",
                "结算价",
                "结算金额",
                "订单编号",
                "结算单编号",
                "订单时间",
                "业务属性",
            ],
            [
                [
                    "青茶",
                    "SKU-1",
                    "同名店",
                    f"C{i}",
                    "主仓",
                    2,
                    10,
                    20,
                    f"ZP-{i}",
                    f"JS-{i}",
                    "2026-11-03 09:00:00",
                    "常规销售",
                ]
                for i in (1, 2)
            ],
        )
        _write_csv(
            folder / "客户档案.csv",
            ["客户名称", "客户编码", "专属员工", "片区", "渠道"],
            [["同名店", f"C{i}", f"业务员{i}", "城区", "便利店"] for i in (1, 2)],
        )
    else:
        loader = load_qince_package
        _write_csv(
            folder / "直营订单.csv",
            ["订单号", "订单日期", "客户名称", "客户编码", "订货金额（元）", "状态"],
            [[f"Q{i}", "2026-11-03", "同名店", f"C{i}", "10.00", "已审核"] for i in (1, 2)],
        )
    result = loader(folder, tenant_id=t, manifest=_manifest(kind))
    assert result.package is not None, result.pre_errors
    tbl = result.package.tables
    assert {r["external_code"] for r in tbl["customers"]} == {"C1", "C2"}
    assert {r["customer_code"] for r in tbl["sales_orders"]} == {"C1", "C2"}
    if kind != "qince-sfa":
        assert {(r["customer_code"], r["rep_user_id"]) for r in tbl["assignments"]} == {
            ("C1", "业务员1"),
            ("C2", "业务员2"),
        }
    if kind == "lakala-yunzhanggui":
        assert {r["customer_code"] for r in tbl["returns"]} == {"C1", "C2"}
    _import(seed, result.package)
    with seed.session() as s:
        assert (
            s.scalar(
                text("""SELECT COUNT(DISTINCT billing_customer_id) FROM std_sales_orders
            WHERE tenant_id=:t"""),
                {"t": t},
            )
            == 2
        )


def test_master_rename_delivery_and_readmission(seed):
    t = seed.tenant_id
    pkg = _customer_package(t, 1)
    pkg.tables["customers"].extend(_customer_package(t, 2).tables["customers"])
    pkg.tables["sales_orders"][0].update(
        delivery_store_name="幸福便利店", delivery_store_code="C-002"
    )
    _import(seed, pkg)
    renamed = _customer_package(t, 2)
    renamed.tables["customers"][0]["name"] = "更名店"
    renamed.tables["sales_orders"][0]["customer_name"] = "更名店"
    _import(seed, renamed)

    def counts():
        with seed.session() as s:
            return tuple(
                s.scalar(text(f"SELECT COUNT(*) FROM {table} WHERE tenant_id=:t"), {"t": t})
                for table in (
                    "raw_documents",
                    "std_sales_orders",
                    "std_sales_order_lines",
                    "std_customers",
                    "std_payments",
                )
            )

    before = counts()
    assert _import(seed, renamed).skipped_as_duplicate
    assert counts() == before
    with seed.session() as s:
        assert s.execute(
            text("""SELECT b.external_code,d.external_code,d.name
            FROM std_sales_orders h JOIN std_customers b ON b.customer_id=h.billing_customer_id
            JOIN std_customers d ON d.customer_id=h.delivery_store_id
            JOIN std_sales_orders h2 ON h2.billing_customer_id=d.customer_id
            WHERE h.tenant_id=:t AND h.doc_no='BILL-1' AND h2.doc_no='BILL-2'"""),
            {"t": t},
        ).one() == ("C-001", "C-002", "更名店")
    legacy = _customer_package(t, 3)
    legacy.tables.pop("customers")
    for table in ("sales_orders", "payments"):
        legacy.tables[table][0].pop("customer_code")
        legacy.tables[table][0]["customer_name"] = "更名店"
    assert _import(seed, legacy).pending_quarantined_rows == 0
    with seed.session() as s:
        assert (
            s.scalar(
                text("""SELECT c.external_code FROM std_payments p JOIN std_customers c
            USING(customer_id) WHERE p.tenant_id=:t AND p.doc_no='PAY3'"""),
                {"t": t},
            )
            == "C-002"
        )


def test_same_name_shipping_code_missing_remains_pending(seed):
    t = seed.tenant_id
    pkg = _customer_package(t, 1)
    pkg.tables["sales_orders"][0].update(
        delivery_store_code="C-002", delivery_store_name="幸福便利店"
    )
    assert _import(seed, pkg).pending_quarantined_rows == 2
    with seed.session() as s:
        assert replay_quarantine(s, t).still_pending_count == 2
    _import(seed, _customer_package(t, 2))
    with seed.session() as s:
        assert replay_quarantine(s, t).resolved_count == 2
        assert s.execute(
            text("""SELECT b.external_code,d.external_code FROM std_sales_orders o
        JOIN std_customers b ON b.customer_id=o.billing_customer_id
        JOIN std_customers d ON d.customer_id=o.delivery_store_id
        WHERE o.tenant_id=:t AND o.doc_no='BILL-1'"""),
            {"t": t},
        ).one() == ("C-001", "C-002")


def test_coded_conflict_stays_pending_and_receipt_reuse(seed):
    t = seed.tenant_id
    pkg = _customer_package(t, 1)
    pkg.exporter_name = "auto_fetch:neutral_erp"
    _import(seed, pkg)
    pkg.batch_hash += "-copy"
    pkg.tables = {
        "payments": [
            {**pkg.tables["payments"][0], "doc_no": "renumbered", "previous_doc_no": "PAY1"}
        ]
    }
    _import(seed, pkg)
    pkg = _customer_package(t, 2)
    pkg.tables["customers"][0]["name"] = "不同店"
    pkg.tables.pop("payments")
    assert _import(seed, pkg).pending_quarantined_rows == 2
    with seed.session() as s:
        assert s.scalars(
            text("SELECT doc_no FROM std_payments WHERE tenant_id=:t"), {"t": t}
        ).all() == ["PAY1"]
        assert replay_quarantine(s, t).still_pending_count == 2


def test_generic_mapping_accepts_optional_codes(tmp_path):
    import yaml

    from shangmao.ingest.source_reader import load_mapping
    from shangmao.ingest.standard_package import CUSTOMER_CODE_COLUMNS, REQUIRED_COLUMNS

    tables = {}
    for table, codes in CUSTOMER_CODE_COLUMNS.items():
        tables[table] = {
            "file": "synthetic.csv",
            "columns": {col: {"source": col} for col in (*REQUIRED_COLUMNS[table], *codes)},
        }
    path = tmp_path / "map.yaml"
    path.write_text(yaml.safe_dump({"tables": tables}), encoding="utf-8")
    mapping = load_mapping(path)
    assert all("customer_code" in mapping[k].columns for k in CUSTOMER_CODE_COLUMNS)
    assert "delivery_store_code" in mapping["sales_orders"].columns
