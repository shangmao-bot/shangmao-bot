"""WO-54 Wave 2A 回归契约：ERP 接入、多厂商适配器与幂等入库（W2-01 ~ W2-07）。"""

from __future__ import annotations

import csv
import json
import os
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DataError

from shangmao.connectors import runner as runner_mod
from shangmao.connectors.adapters.lakala import load_lakala_package
from shangmao.connectors.adapters.qince import load_qince_package
from shangmao.connectors.adapters.zhoupu import load_zhoupu_package
from shangmao.connectors.contract import ContractReport
from shangmao.connectors.manifest import load_manifest
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import (
    ImportRejected,
    import_package,
    precheck_package,
)

pytestmark = pytest.mark.contract
REPO_ROOT = Path(__file__).resolve().parents[2]


def _manifest(name: str) -> Any:
    return load_manifest(REPO_ROOT / "configs" / "connectors" / name / "manifest.yaml")


def _write_csv(path: Path, headers: list[str], rows: list[list[Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(headers)
        writer.writerows(rows)


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _package(
    tenant_id: str, tables: dict[str, list[dict[str, Any]]], *, hash_: str
) -> StandardPackage:
    return StandardPackage(
        tenant_id=tenant_id,
        batch_hash=hash_,
        data_cutoff_at="2026-12-01T00:00:00+08:00",
        exporter_name="wo54-test",
        source_system="default",
        tables=tables,
    )


# ── W2-01：未知/PII 原始列禁止直通落库 ─────────────────────────────────────


def test_w2_01_zhoupu_qince_never_pass_through_unmapped_pii(tmp_path: Path) -> None:
    secrets = [
        "13800001111",
        "张三联系人",
        "合成隐私路18号",
        "严禁落库备注XYZ",
        "wx_secret_001",
        "secret@example.com",
        "110101199001011234",
        "私有扩展值",
    ]
    zp_dir = tmp_path / "zp_pii"
    _write_csv(
        zp_dir / "品牌销售明细.csv",
        [
            "商品名称",
            "条码",
            "客户名称",
            "仓库",
            "结算数量",
            "结算价",
            "结算金额",
            "订单编号",
            "结算单编号",
            "订单时间",
            "业务属性",
            "手机号",
            "联系人",
            "地址",
            "整单备注",
            "明细备注",
            "联系微信",
            "邮箱",
            "身份证号",
            "私有扩展",
        ],
        [
            [
                "合成青茶",
                "SKU-1",
                "合成甲店",
                "主仓",
                2,
                10,
                20.00,
                "ZP-PII-1",
                "JS-PII-1",
                "2026-10-10 09:00:00",
                "常规销售",
                *secrets,
            ]
        ],
    )
    _write_csv(
        zp_dir / "库存查询_20261031.csv",
        [
            "商品名称",
            "商品编码",
            "仓库",
            "实物库存",
            "占用库存",
            "可售库存",
            "手机号",
            "备注",
            "联系人地址",
        ],
        [["合成青茶", "SKU-1", "", 5, 0, 5, secrets[0], secrets[3], secrets[2]]],
    )
    zp_res = load_zhoupu_package(zp_dir, tenant_id="t-w2-01-zp", manifest=_manifest("zhoupu-erp"))
    assert zp_res.package is not None, zp_res.pre_errors
    zp_dump = json.dumps(
        {"tables": zp_res.package.tables, "extra": zp_res.package.extra_raw_docs},
        ensure_ascii=False,
    )
    for secret in secrets:
        assert secret not in zp_dump
    zp_line = zp_res.package.tables["sales_order_lines"][0]
    assert zp_line["业务属性"] == "常规销售"
    forbidden_keys = {
        "手机号",
        "联系人",
        "地址",
        "整单备注",
        "明细备注",
        "联系微信",
        "邮箱",
        "身份证号",
    }
    assert not (set(zp_line) & forbidden_keys)
    assert not (set(zp_res.package.tables["sales_orders"][0]) & forbidden_keys)
    raw_stock = [p for dt, p in zp_res.package.extra_raw_docs if dt == "zhoupu_inventory_raw"]
    assert raw_stock
    assert raw_stock[0]["商品编码"] == "SKU-1"
    assert not (set(raw_stock[0]) & forbidden_keys)

    qc_dir = tmp_path / "qc_pii"
    _write_csv(
        qc_dir / "直营订单.csv",
        [
            "订单号",
            "订单日期",
            "客户名称",
            "订货金额（元）",
            "状态",
            "手机号",
            "联系人",
            "家庭地址",
            "联系微信",
            "邮箱",
            "身份证号",
            "备注",
            "私有扩展",
        ],
        [["QC-PII-1", "2026-10-10", "合成乙店", "40.00", "已确认", *secrets]],
    )
    _write_csv(
        qc_dir / "直营订单商品行.csv",
        [
            "订单号",
            "行号",
            "商品编码",
            "商品名称",
            "交易单位",
            "基础单位",
            "交易数量",
            "基础数量",
            "成交单价",
            "手机号",
            "备注",
        ],
        [["QC-PII-1", "1", "SKU-1", "合成青茶", "件", "件", 4, 4, 10, secrets[0], secrets[3]]],
    )
    _write_csv(
        qc_dir / "拜访日报.csv",
        ["客户", "拜访时间", "业务员手机号", "备注"],
        [["合成乙店", "2026-10-10 10:00:00", secrets[0], secrets[3]]],
    )
    _write_csv(
        qc_dir / "员工月报.csv",
        ["月份", "业务员", "销售金额", "联系电话", "备注"],
        [["2026-10", "业务员甲", "1200.00", secrets[0], secrets[3]]],
    )
    _write_csv(
        qc_dir / "发货单.csv",
        ["发货单号", "订单号", "客户", "发货日期", "发货金额", "收货地址", "联系人"],
        [["FH-PII-1", "QC-PII-1", "合成乙店", "2026-10-10", "40.00", secrets[2], secrets[1]]],
    )
    qc_res = load_qince_package(qc_dir, tenant_id="t-w2-01-qc", manifest=_manifest("qince-sfa"))
    assert qc_res.package is not None, qc_res.pre_errors
    qc_dump = json.dumps(
        {"tables": qc_res.package.tables, "extra": qc_res.package.extra_raw_docs},
        ensure_ascii=False,
    )
    for secret in secrets:
        assert secret not in qc_dump
    qc_order = qc_res.package.tables["sales_orders"][0]
    qc_line = qc_res.package.tables["sales_order_lines"][0]
    assert qc_order["doc_no"] == "QC-PII-1"
    assert not (set(qc_order) & forbidden_keys)
    assert not (set(qc_line) & forbidden_keys)


def test_w2_01_raw_insert_many_redacts_pii_defense_in_depth(seed: Any) -> None:
    t = seed.tenant_id
    secret = "13800002222-严禁落库"
    pkg = _package(
        t,
        {
            "customers": [{"external_code": "C1", "name": "合成甲店", "customer_role": "terminal"}],
            "products": [{"sku": "SKU-1", "name": "合成青茶", "base_category": "饮品"}],
            "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
            "sales_orders": [
                {
                    "doc_no": "SO-1",
                    "business_date": "2026-10-10",
                    "customer_name": "合成甲店",
                }
            ],
            "sales_order_lines": [
                {
                    "doc_no": "SO-1",
                    "line_no": "1",
                    "sku": "SKU-1",
                    "trade_unit": "件",
                    "trade_qty": "1",
                    "trade_unit_price": "10.00",
                    "base_unit": "件",
                    "base_qty": "1",
                    "备注": secret,
                    "手机号": secret,
                }
            ],
        },
        hash_="w2-01-raw-sanitize",
    )
    pkg.extra_raw_docs = [
        (
            "zhoupu_inventory_raw",
            {
                "商品编码": "SKU-1",
                "仓库": "主仓",
                "实物库存": "5",
                "备注": secret,
                "联系电话": secret,
                "地址": secret,
                "联系人": "张三",
            },
        )
    ]
    with seed.session() as session, session.begin():
        import_package(session, pkg)
    with seed.session() as session:
        leaked = int(
            session.scalar(
                text(
                    "SELECT COUNT(*) FROM raw_documents"
                    " WHERE tenant_id = :t AND payload::text LIKE :pat"
                ),
                {"t": t, "pat": f"%{secret}%"},
            )
            or 0
        )
        assert leaked == 0
        raw_extra = session.scalar(
            text(
                "SELECT payload FROM raw_documents"
                " WHERE tenant_id = :t AND doc_type = 'zhoupu_inventory_raw'"
            ),
            {"t": t},
        )
        assert raw_extra == {"商品编码": "SKU-1", "仓库": "主仓", "实物库存": "5"}


# ── W2-02：舟谱销售状态 Fail-Closed 与同单多行状态冲突 ─────────────────────


def test_w2_02_zhoupu_status_mapping_and_header_status_conflict(tmp_path: Path) -> None:
    headers = [
        "商品名称",
        "条码",
        "客户名称",
        "仓库",
        "结算数量",
        "结算价",
        "结算金额",
        "订单编号",
        "订单时间",
        "业务属性",
        "状态",
    ]
    d_void = tmp_path / "zp_void"
    _write_csv(
        d_void / "品牌销售明细.csv",
        headers,
        [
            [
                "青茶",
                "SKU-1",
                "甲店",
                "主仓",
                2,
                10,
                20.00,
                "ZP-V",
                "2026-10-10 09:00:00",
                "常规销售",
                "已作废",
            ],
            [
                "青茶",
                "SKU-1",
                "甲店",
                "主仓",
                3,
                10,
                30.00,
                "ZP-C",
                "2026-10-10 10:00:00",
                "常规销售",
                "财务确认",
            ],
            [
                "青茶",
                "SKU-1",
                "甲店",
                "主仓",
                1,
                10,
                10.00,
                "ZP-P",
                "2026-10-10 11:00:00",
                "常规销售",
                "待财务确认",
            ],
            [
                "青茶",
                "SKU-1",
                "甲店",
                "主仓",
                1,
                10,
                10.00,
                "ZP-U",
                "2026-10-10 12:00:00",
                "常规销售",
                "未知新状态",
            ],
        ],
    )
    res = load_zhoupu_package(d_void, tenant_id="t-w2-02-void", manifest=_manifest("zhoupu-erp"))
    assert res.package is not None, res.pre_errors
    by_doc = {o["doc_no"]: o for o in res.package.tables["sales_orders"]}
    assert "ZP-V" not in by_doc
    assert by_doc["ZP-C"]["order_status"] == "confirmed"
    assert by_doc["ZP-P"]["order_status"] == "pending_confirmation"
    assert by_doc["ZP-U"]["order_status"] == "pending_confirmation"
    assert res.reconciliation_receipt["source_totals"]["control_sales_amount_yuan"] == "30.00"
    extra_kinds = {dt for dt, _ in res.package.extra_raw_docs}
    assert "sales_cancelled" in extra_kinds
    assert "zhoupu_voided_sales" in extra_kinds

    d_conflict = tmp_path / "zp_status_conflict"
    _write_csv(
        d_conflict / "品牌销售明细.csv",
        headers,
        [
            [
                "青茶",
                "SKU-1",
                "甲店",
                "主仓",
                2,
                10,
                20.00,
                "ZP-CONF",
                "2026-10-10 09:00:00",
                "常规销售",
                "财务确认",
            ],
            [
                "青茶",
                "SKU-1",
                "甲店",
                "主仓",
                1,
                10,
                10.00,
                "ZP-CONF",
                "2026-10-10 09:05:00",
                "常规销售",
                "待财务确认",
            ],
        ],
    )
    with pytest.raises(ValueError, match="单头冲突"):
        load_zhoupu_package(d_conflict, tenant_id="t-w2-02-conf", manifest=_manifest("zhoupu-erp"))


# ── W2-03：拉卡拉三通道高精度成本与 cost_amount ────────────────────────────


def test_w2_03_lakala_three_channels_preserve_unit_cost_and_write_cost_amount(
    tmp_path: Path,
) -> None:
    manifest = _manifest("lakala-yunzhanggui")

    b2b = tmp_path / "lk_b2b"
    _write_json(
        b2b / "订单查询_第1页.json",
        {
            "page": 1,
            "total": 1,
            "orders": [
                {
                    "shopId": "S1",
                    "dataNumber": "LK-B2B-1",
                    "creationTime": "2026-10-27 10:00:00",
                    "orderStatus": 5,
                    "customerId": "C1",
                    "customerName": "甲店",
                    "actualTotalPrice": 300,
                    "salesOrderItems": [
                        {
                            "id": "IT-1",
                            "skuCode": "SKU-1",
                            "skuName": "青茶",
                            "quantity": 3,
                            "salesUnit": "箱",
                            "mainUnit": "瓶",
                            "unitChangeRatio": 100,
                            "actualUnitPrice": 100,
                            "actualTotalPrice": 300,
                            "totalCost": 1000,
                            "refundedQuantity": 0,
                            "refundAmount": 0,
                        }
                    ],
                }
            ],
        },
    )
    res_b2b = load_lakala_package(b2b, tenant_id="t-w2-03-b2b", manifest=manifest)
    assert res_b2b.package is not None, res_b2b.pre_errors
    b2b_line = res_b2b.package.tables["sales_order_lines"][0]
    assert b2b_line["unit_cost"].startswith("0.0333")
    assert b2b_line["unit_cost"] != "0.03"
    assert b2b_line["cost_amount"] == "10.00"

    csv_dir = tmp_path / "lk_csv"
    _write_csv(
        csv_dir / "sales.csv",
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
                "LK-CSV-1",
                "L1",
                "2026-10-27",
                "C1",
                "甲店",
                "SKU-1",
                "青茶",
                "饮品",
                "瓶",
                "1",
                "300",
                "300.00",
                "0.00",
                "0",
                "10.00",
                "5",
            ]
        ],
    )
    res_csv = load_lakala_package(csv_dir, tenant_id="t-w2-03-csv", manifest=manifest)
    assert res_csv.package is not None, res_csv.pre_errors
    csv_line = res_csv.package.tables["sales_order_lines"][0]
    assert csv_line["unit_cost"].startswith("0.0333")
    assert csv_line["unit_cost"] != "0.03"
    assert csv_line["cost_amount"] == "10.00"

    jsonl_dir = tmp_path / "lk_jsonl"
    jsonl_dir.mkdir()
    (jsonl_dir / "sales_orders_20261028.jsonl").write_text(
        json.dumps(
            {
                "shopId": "S1",
                "dataNumber": "LK-JSONL-1",
                "creationTime": "2026-10-27 10:00:00",
                "orderStatus": 5,
                "customerId": "C1",
                "customerName": "甲店",
                "actualTotalPrice": 3000,
                "salesOrderItems": [
                    {
                        "id": "IT-J1",
                        "skuCode": "SKU-1",
                        "skuName": "青茶",
                        "quantity": 300,
                        "salesUnit": "瓶",
                        "mainUnit": "瓶",
                        "unitChangeRatio": 1,
                        "actualUnitPrice": 10,
                        "actualTotalPrice": 3000,
                        "totalCost": 1000,
                        "refundedQuantity": 0,
                        "refundAmount": 0,
                    }
                ],
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    res_jsonl = load_lakala_package(jsonl_dir, tenant_id="t-w2-03-jsonl", manifest=manifest)
    assert res_jsonl.package is not None, res_jsonl.pre_errors
    jsonl_line = res_jsonl.package.tables["sales_order_lines"][0]
    assert jsonl_line["unit_cost"].startswith("0.0333")
    assert jsonl_line["unit_cost"] != "0.03"
    assert jsonl_line["cost_amount"] == "10.00"


# ── W2-04：库存快照数量变化禁止沿用旧货值/单位成本 ─────────────────────────


def test_w2_04_inventory_snapshot_cost_guard_on_qty_change(seed: Any) -> None:
    t = seed.tenant_id

    def _inv_pkg(hash_: str, rows: list[dict[str, Any]]) -> StandardPackage:
        return _package(
            t,
            {
                "products": [{"sku": "SKU-1", "name": "青茶", "base_category": "饮品"}],
                "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
                "inventory_snapshots": rows,
            },
            hash_=hash_,
        )

    base_row = {
        "snapshot_date": "2026-11-30",
        "warehouse_name": "主仓",
        "sku": "SKU-1",
        "on_hand": "10",
        "allocated": "0",
        "available": "10",
        "book_value": "90.00",
        "unit_cost": "9.00",
        "cost_source": "snapshot_total",
    }
    with seed.session() as session, session.begin():
        import_package(session, _inv_pkg("w2-04-1", [base_row]))
    with seed.session() as session, session.begin():
        # 数量不变且新快照未声明成本：允许保留旧成本
        import_package(
            session,
            _inv_pkg(
                "w2-04-2",
                [
                    {
                        "snapshot_date": "2026-11-30",
                        "warehouse_name": "主仓",
                        "sku": "SKU-1",
                        "on_hand": "10",
                        "allocated": "0",
                        "available": "10",
                    }
                ],
            ),
        )
    with seed.session() as session:
        row = session.execute(
            text(
                "SELECT on_hand, book_value_cents, unit_cost_cents, cost_source"
                " FROM std_inventory_snapshots WHERE tenant_id = :t"
            ),
            {"t": t},
        ).one()
        assert Decimal(str(row[0])) == Decimal("10")
        assert row[1] == 9000
        assert row[2] == 900
        assert row[3] == "snapshot_total"

    with seed.session() as session, session.begin():
        # 数量变化且新快照未提供成本：必须清空旧货值与单位成本并标 missing
        import_package(
            session,
            _inv_pkg(
                "w2-04-3",
                [
                    {
                        "snapshot_date": "2026-11-30",
                        "warehouse_name": "主仓",
                        "sku": "SKU-1",
                        "on_hand": "5",
                        "allocated": "0",
                        "available": "5",
                    }
                ],
            ),
        )
    with seed.session() as session:
        row = session.execute(
            text(
                "SELECT on_hand, book_value_cents, unit_cost_cents, cost_source"
                " FROM std_inventory_snapshots WHERE tenant_id = :t"
            ),
            {"t": t},
        ).one()
        assert Decimal(str(row[0])) == Decimal("5")
        assert row[1] is None
        assert row[2] is None
        assert row[3] == "missing"

    with seed.session() as session, session.begin():
        import_package(session, _inv_pkg("w2-04-4", [base_row]))
    with seed.session() as session, session.begin():
        explicit_missing = {
            **base_row,
            "book_value": None,
            "unit_cost": None,
            "cost_source": "missing",
        }
        import_package(session, _inv_pkg("w2-04-5", [explicit_missing]))
    with seed.session() as session:
        row = session.execute(
            text(
                "SELECT book_value_cents, unit_cost_cents, cost_source"
                " FROM std_inventory_snapshots WHERE tenant_id = :t"
            ),
            {"t": t},
        ).one()
        assert row[0] is None
        assert row[1] is None
        assert row[2] == "missing"

    with seed.session() as session, session.begin():
        # 此前为 missing，重导补回新 book_value 且未显式声明 cost_source 时，
        # 不得残留旧 missing 屏蔽新成本
        recovered = {
            "snapshot_date": "2026-11-30",
            "warehouse_name": "主仓",
            "sku": "SKU-1",
            "on_hand": "10",
            "allocated": "0",
            "available": "10",
            "book_value": "80.00",
        }
        import_package(session, _inv_pkg("w2-04-6", [recovered]))
    with seed.session() as session:
        row = session.execute(
            text(
                "SELECT book_value_cents, unit_cost_cents, cost_source"
                " FROM std_inventory_snapshots WHERE tenant_id = :t"
            ),
            {"t": t},
        ).one()
        assert row[0] == 8000
        assert row[1] is None
        assert row[2] is None


# ── W2-05：舟谱库存缺日期不得借用销售日期 ──────────────────────────────────


def test_w2_05_zhoupu_inventory_snapshot_date_priority_and_disclosure(tmp_path: Path) -> None:
    manifest = _manifest("zhoupu-erp")
    sales_headers = [
        "商品名称",
        "条码",
        "客户名称",
        "仓库",
        "结算数量",
        "结算价",
        "结算金额",
        "订单编号",
        "订单时间",
        "业务属性",
    ]
    stock_headers = ["商品名称", "商品编码", "仓库", "实物库存", "占用库存", "可售库存"]

    d_name = tmp_path / "zp_snap_name"
    _write_csv(
        d_name / "品牌销售明细.csv",
        sales_headers,
        [["青茶", "SKU-1", "甲店", "主仓", 1, 10, 10, "ZP-S1", "2026-10-10 09:00:00", "常规销售"]],
    )
    _write_csv(
        d_name / "库存查询_20261031.csv",
        stock_headers,
        [["青茶", "SKU-1", "主仓", 5, 0, 5]],
    )
    res_name = load_zhoupu_package(d_name, tenant_id="t-w2-05-name", manifest=manifest)
    assert res_name.package is not None, res_name.pre_errors
    assert res_name.package.tables["inventory_snapshots"][0]["snapshot_date"] == "2026-10-31"

    d_explicit = tmp_path / "zp_snap_explicit"
    _write_csv(
        d_explicit / "库存查询_20261031.csv",
        [*stock_headers, "快照日期"],
        [["青茶", "SKU-1", "主仓", 5, 0, 5, "2026-09-09"]],
    )
    res_explicit = load_zhoupu_package(d_explicit, tenant_id="t-w2-05-exp", manifest=manifest)
    assert res_explicit.package is not None, res_explicit.pre_errors
    assert res_explicit.package.tables["inventory_snapshots"][0]["snapshot_date"] == "2026-09-09"

    d_mtime = tmp_path / "zp_snap_mtime"
    stock_path = d_mtime / "库存查询.csv"
    _write_csv(stock_path, stock_headers, [["青茶", "SKU-1", "主仓", 5, 0, 5]])
    ts = datetime(2026, 10, 31, 16, 30, tzinfo=UTC).timestamp()
    os.utime(stock_path, (ts, ts))
    res_mtime = load_zhoupu_package(d_mtime, tenant_id="t-w2-05-mtime", manifest=manifest)
    assert res_mtime.package is not None, res_mtime.pre_errors
    assert res_mtime.package.tables["inventory_snapshots"][0]["snapshot_date"] == "2026-11-01"
    assert any("文件修改时间" in w for w in res_mtime.warnings)


# ── W2-06：行内常规退货与独立访销退单重叠去重 / 冲突 / 缺原单降级 ────────────


def _inline_return_dir(tmp_path: Path, name: str, *, return_doc: str, orig: str, amt: str) -> Path:
    d = tmp_path / name
    _write_csv(
        d / "品牌销售明细.csv",
        [
            "商品名称",
            "条码",
            "客户名称",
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
                "甲店",
                "主仓",
                2,
                -10,
                -20.00,
                "XD-500",
                "JS-500",
                "2026-10-10 09:00:00",
                "常规退货",
            ]
        ],
    )
    headers = ["单据编号", "客户", "状态", "已结款", "未结款", "审核时间"]
    row = [return_doc, "甲店", "已结款", amt, "0", "2026-10-10 15:00:00"]
    if orig:
        headers.insert(1, "原订单号")
        row.insert(1, orig)
    _write_csv(d / "访销退单.csv", headers, [row])
    return d


def test_w2_06_inline_attr_return_overlap_dedup_conflict_and_unlinked_pending(
    tmp_path: Path,
) -> None:
    manifest = _manifest("zhoupu-erp")
    d_ok = _inline_return_dir(
        tmp_path, "zp_overlap_ok", return_doc="RT-1", orig="XD-500", amt="20.00"
    )
    res_ok = load_zhoupu_package(d_ok, tenant_id="t-w2-06-ok", manifest=manifest)
    assert res_ok.package is not None, res_ok.pre_errors
    assert res_ok.reconciliation_receipt["source_totals"]["control_return_amount_yuan"] == "20.00"
    assert (
        res_ok.reconciliation_receipt["ingestion_breakdown"][
            "inline_standalone_return_deduped_rows"
        ]
        == 1
    )

    d_prefix = _inline_return_dir(
        tmp_path, "zp_overlap_prefix", return_doc="RET-XD-500", orig="", amt="20.00"
    )
    res_prefix = load_zhoupu_package(d_prefix, tenant_id="t-w2-06-prefix", manifest=manifest)
    assert res_prefix.package is not None, res_prefix.pre_errors
    assert (
        res_prefix.reconciliation_receipt["ingestion_breakdown"][
            "inline_standalone_return_deduped_rows"
        ]
        == 1
    )

    d_conflict = _inline_return_dir(
        tmp_path, "zp_overlap_conflict", return_doc="RT-2", orig="XD-500", amt="25.00"
    )
    res_conflict = load_zhoupu_package(d_conflict, tenant_id="t-w2-06-conflict", manifest=manifest)
    assert res_conflict.package is None
    assert any("冲突" in e for e in res_conflict.pre_errors)

    d_pending = _inline_return_dir(
        tmp_path, "zp_overlap_unlinked", return_doc="RT-3", orig="", amt="20.00"
    )
    res_pending = load_zhoupu_package(d_pending, tenant_id="t-w2-06-pending", manifest=manifest)
    assert res_pending.package is not None, res_pending.pre_errors
    assert any("降级为待核" in w for w in res_pending.warnings)
    assert all(
        r.get("return_status") == "pending"
        for r in res_pending.package.tables["returns"]
        if r["doc_no"] == "RT-3"
    )


# ── W2-07：precheck FACT_TABLES 校验、解析与数据库异常受控拒收 ─────────────


def test_w2_07_precheck_fact_tables_rejects_invalid_values() -> None:
    def _base_tables() -> dict[str, list[dict[str, Any]]]:
        return {
            "inventory_moves": [
                {
                    "doc_no": "MV-1",
                    "line_no": "1",
                    "business_date": "2026-10-10",
                    "source_doc_no": "MV-1",
                    "move_kind": "transfer",
                    "sku": "SKU-1",
                    "base_qty": "5",
                    "from_warehouse": "主仓",
                    "to_warehouse": "分仓",
                }
            ],
            "stock_count_lines": [
                {
                    "doc_no": "SC-1",
                    "line_no": "1",
                    "business_date": "2026-10-10",
                    "sku": "SKU-1",
                    "counted_qty": "8",
                }
            ],
            "settlement_lines": [
                {
                    "doc_no": "ST-1",
                    "line_no": "1",
                    "business_date": "2026-10-10",
                    "source_doc_no": "PO-1",
                    "amount": "10.00",
                }
            ],
            "fee_items": [
                {
                    "doc_no": "FEE-1",
                    "line_no": "1",
                    "business_date": "2026-10-10",
                    "charge_type": "运费",
                    "amount": "2.50",
                }
            ],
            "bank_receipts": [
                {
                    "doc_no": "BR-1",
                    "business_date": "2026-10-10",
                    "amount": "100.00",
                }
            ],
        }

    valid = _package("t-w2-07", _base_tables(), hash_="w2-07-valid")
    precheck_package(valid)

    cases: list[tuple[str, dict[str, Any], str]] = [
        ("inventory_moves", {"base_qty": "待核"}, "base_qty"),
        ("inventory_moves", {"base_qty": "-1"}, "不得为负"),
        ("inventory_moves", {"move_kind": "weird"}, "move_kind"),
        (
            "inventory_moves",
            {"move_kind": "shipment", "from_warehouse": None, "to_warehouse": "主仓"},
            "仓向",
        ),
        ("stock_count_lines", {"counted_qty": "坏数"}, "counted_qty"),
        ("stock_count_lines", {"counted_qty": "-2"}, "不得为负"),
        ("settlement_lines", {"amount": "坏数"}, "amount"),
        ("fee_items", {"amount": "%10"}, "amount"),
        ("bank_receipts", {"amount": "NaN"}, "amount"),
    ]
    for table, patch, pattern in cases:
        tables = _base_tables()
        tables[table][0].update(patch)
        pkg = _package("t-w2-07", tables, hash_=f"w2-07-bad-{table}")
        with pytest.raises(ImportRejected, match=pattern):
            precheck_package(pkg)

    sales_line = {
        "doc_no": "SO-1",
        "line_no": "1",
        "sku": "SKU-1",
        "trade_unit": "件",
        "trade_qty": "1",
        "trade_unit_price": "10.00",
        "base_unit": "件",
        "base_qty": "1",
        "cost_amount": "-1.00",
    }
    with pytest.raises(ImportRejected, match="cost_amount 不得为负"):
        precheck_package(
            _package(
                "t-w2-07",
                {
                    "sales_orders": [
                        {
                            "doc_no": "SO-1",
                            "business_date": "2026-10-10",
                            "customer_name": "甲店",
                        }
                    ],
                    "sales_order_lines": [sales_line],
                },
                hash_="w2-07-neg-cost",
            )
        )
    delivery_line = {
        "doc_no": "DLV-1",
        "line_no": "1",
        "sku": "SKU-1",
        "base_qty": "1",
        "signed_base_qty": "坏数",
    }
    with pytest.raises(ImportRejected, match="signed_base_qty"):
        precheck_package(
            _package(
                "t-w2-07",
                {
                    "deliveries": [{"doc_no": "DLV-1", "business_date": "2026-10-10"}],
                    "delivery_lines": [delivery_line],
                },
                hash_="w2-07-bad-signed",
            )
        )


def test_w2_07_fact_tables_parse_and_import_plus_runner_db_error_guard(
    seed: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    t = seed.tenant_id
    pkg = _package(
        t,
        {
            "products": [{"sku": "SKU-1", "name": "青茶", "base_category": "饮品"}],
            "warehouses": [
                {"name": "主仓", "warehouse_type": "main"},
                {"name": "分仓", "warehouse_type": "main"},
            ],
            "inventory_moves": [
                {
                    "doc_no": "MV-1",
                    "line_no": "1",
                    "business_date": "2026-10-10",
                    "source_doc_no": "MV-1",
                    "move_kind": "transfer",
                    "sku": "SKU-1",
                    "base_qty": "5",
                    "from_warehouse": "主仓",
                    "to_warehouse": "分仓",
                }
            ],
            "stock_counts": [
                {
                    "doc_no": "SC-1",
                    "business_date": "2026-10-10",
                    "warehouse_name": "主仓",
                }
            ],
            "stock_count_lines": [
                {
                    "doc_no": "SC-1",
                    "line_no": "1",
                    "business_date": "2026-10-10",
                    "sku": "SKU-1",
                    "counted_qty": "8",
                }
            ],
            "settlements": [
                {
                    "doc_no": "ST-1",
                    "business_date": "2026-10-10",
                    "counterparty": "供应商甲",
                }
            ],
            "settlement_lines": [
                {
                    "doc_no": "ST-1",
                    "line_no": "1",
                    "business_date": "2026-10-10",
                    "source_doc_no": "PO-1",
                    "amount": "10.00",
                }
            ],
            "fee_items": [
                {
                    "doc_no": "FEE-1",
                    "line_no": "1",
                    "business_date": "2026-10-10",
                    "charge_type": "运费",
                    "amount": "2.50",
                    "settlement_doc_no": "ST-1",
                }
            ],
            "bank_receipts": [
                {
                    "doc_no": "BR-1",
                    "business_date": "2026-10-10",
                    "amount": "100.00",
                    "settlement_doc_no": "ST-1",
                }
            ],
        },
        hash_="w2-07-fact-import",
    )
    with seed.session() as session, session.begin():
        import_package(session, pkg)
    with seed.session() as session:
        assert Decimal(
            str(
                session.scalar(
                    text("SELECT base_qty FROM std_inventory_moves WHERE tenant_id=:t"), {"t": t}
                )
            )
        ) == Decimal("5")
        assert Decimal(
            str(
                session.scalar(
                    text("SELECT counted_qty FROM std_stock_count_lines WHERE tenant_id=:t"),
                    {"t": t},
                )
            )
        ) == Decimal("8")
        assert (
            session.scalar(
                text("SELECT amount_cents FROM std_fee_items WHERE tenant_id=:t"), {"t": t}
            )
            == 250
        )
        assert (
            session.scalar(
                text("SELECT amount_cents FROM std_bank_receipts WHERE tenant_id=:t"), {"t": t}
            )
            == 10000
        )

    report = ContractReport(
        connector_id="zhoupu-erp",
        mode="file_import",
        tenant_id=t,
        dry_run=False,
        generated_at="2026-12-01T00:00:00+00:00",
        contract_status="passed",
    )

    def _raise_db_error(*_args: Any, **_kwargs: Any) -> Any:
        raise DataError("INSERT ...", {}, Exception("sensitive 13800009999"))

    monkeypatch.setattr(runner_mod, "import_package", _raise_db_error)
    with seed.session() as session:
        result = runner_mod._finalize_import(
            report,
            pkg,
            dry_run=False,
            quarantine_unresolved=False,
            fallback_catalog=None,
            session=session,
            skipped_subtotals={},
        )
    assert result.report.contract_status == "blocked"
    assert result.import_summary is None
    assert any("数据库校验失败" in e for e in result.report.blocking_errors)
    assert all("13800009999" not in e for e in result.report.blocking_errors)


def test_p4_p1_8_9_zhoupu_credit_adj_and_return_dedup_consumption(tmp_path: Path) -> None:
    """P1-#8/#9a/#9b：折让行不注册为行内退货、TH 单号直连去重、同原单两笔独立退单防吞单。"""
    sales_headers = [
        "商品名称",
        "条码",
        "客户名称",
        "仓库",
        "结算数量",
        "结算价",
        "结算金额",
        "订单编号",
        "订单时间",
        "业务属性",
        "状态",
    ]
    ret_headers = ["单据编号", "单据日期", "原订单号", "客户名称", "状态", "实退金额", "未结款"]

    # 1) P1-#8：折让/调差负金额行不计入 inline_return_orders，不误冲突独立退单也不降级无原单退单
    d_adj = tmp_path / "zp_credit_adj"
    _write_csv(
        d_adj / "品牌销售明细.csv",
        sales_headers,
        [
            [
                "青茶", "SKU-1", "甲店", "主仓", 10, 10, 100.00,
                "XD-ADJ-1", "2026-10-10 09:00:00", "常规销售", "财务确认",
            ],
            [
                "青茶", "SKU-1", "甲店", "主仓", 1, -10, -10.00,
                "XD-ADJ-1", "2026-10-10 09:05:00", "价差折让", "财务确认",
            ],
        ],
    )
    _write_csv(
        d_adj / "访销退单.csv",
        ret_headers,
        [
            ["TH-ADJ-1", "2026-10-11", "XD-ADJ-1", "甲店", "已结款", "20.00", "0"],
            ["TH-ADJ-UNLINKED", "2026-10-11", "", "甲店", "已结款", "15.00", "0"],
        ],
    )
    res_adj = load_zhoupu_package(d_adj, tenant_id="t-p4-adj", manifest=_manifest("zhoupu-erp"))
    assert res_adj.package is not None, res_adj.pre_errors
    ret_by_doc = {r["doc_no"]: r for r in res_adj.package.tables["returns"]}
    assert ret_by_doc["TH-ADJ-1"]["return_status"] == "confirmed"
    assert ret_by_doc["TH-ADJ-UNLINKED"]["return_status"] == "confirmed"

    # 2) P1-#9a：行内退货用 TH-001 作订单编号，独立退单单据编号=TH-001/原订单号=XD-2 -> 直接去重
    d_th = tmp_path / "zp_th_match"
    _write_csv(
        d_th / "品牌销售明细.csv",
        sales_headers,
        [
            [
                "青茶", "SKU-1", "甲店", "主仓", 10, 10, 100.00,
                "XD-2", "2026-10-10 09:00:00", "常规销售", "财务确认",
            ],
            [
                "青茶", "SKU-1", "甲店", "主仓", -3, 10, -30.00,
                "TH-001", "2026-10-11 09:00:00", "常规退货", "财务确认",
            ],
        ],
    )
    _write_csv(
        d_th / "访销退单.csv",
        ret_headers,
        [
            ["TH-001", "2026-10-11", "XD-2", "甲店", "已结款", "30.00", "0"],
            ["TH-005", "2026-10-12", "XD-2", "甲店", "已结款", "30.00", "0"],
        ],
    )
    res_th = load_zhoupu_package(d_th, tenant_id="t-p4-th", manifest=_manifest("zhoupu-erp"))
    assert res_th.package is not None, res_th.pre_errors
    th_ret_docs = {r["doc_no"] for r in res_th.package.tables["returns"]}
    # TH-001 已被行内 ZP-RET-TH-001 去重，而独立的 TH-005 完整保留！
    assert "ZP-RET-TH-001" in th_ret_docs
    assert "TH-001" not in th_ret_docs
    assert "TH-005" in th_ret_docs
    assert res_th.reconciliation_receipt["source_totals"]["control_return_amount_yuan"] == "60.00"

    # 3) P1-#9b：行内退货挂在原单 XD-2=30，独立退单同指 XD-2 两笔各 30（合计 60 != 30）-> 阻断冲突
    d_dup_orig = tmp_path / "zp_multi_standalone_conflict"
    _write_csv(
        d_dup_orig / "品牌销售明细.csv",
        [*sales_headers, "结算单号"],
        [
            [
                "青茶", "SKU-1", "甲店", "主仓", 10, 10, 100.00,
                "XD-2", "2026-10-10 09:00:00", "常规销售", "财务确认", "JS-XD2-1",
            ],
            [
                "青茶", "SKU-1", "甲店", "主仓", -3, 10, -30.00,
                "XD-2", "2026-10-10 09:05:00", "常规退货", "财务确认", "THJS-XD2-1",
            ],
        ],
    )
    _write_csv(
        d_dup_orig / "访销退单.csv",
        ret_headers,
        [
            ["TH-001", "2026-10-11", "XD-2", "甲店", "已结款", "30.00", "0"],
            ["TH-005", "2026-10-12", "XD-2", "甲店", "已结款", "30.00", "0"],
        ],
    )
    res_conf = load_zhoupu_package(
        d_dup_orig, tenant_id="t-p4-conf", manifest=_manifest("zhoupu-erp")
    )
    assert res_conf.package is None
    assert any("行内退货" in e for e in res_conf.pre_errors)


def test_p4_p1_10_zhoupu_status_columns_and_english_negation_boundaries(tmp_path: Path) -> None:
    """P1-#10：识别 订单状态/orderStateName/单据状态，空白状态不默认 confirmed，否定词不误放行。"""
    headers = [
        "商品名称",
        "条码",
        "客户名称",
        "仓库",
        "结算数量",
        "结算价",
        "结算金额",
        "订单编号",
        "订单时间",
        "业务属性",
        "订单状态",
    ]
    d = tmp_path / "zp_status_p1_10"
    status_cases = [
        ("ZP-V1", "2026-10-10 09:00:00", 1, 10.0, "已作废"),
        ("ZP-UNCONF", "2026-10-10 09:01:00", 1, 10.0, "unconfirmed"),
        ("ZP-UNAPP", "2026-10-10 09:02:00", 1, 10.0, "unapproved"),
        ("ZP-ABN", "2026-10-10 09:03:00", 1, 10.0, "abnormal"),
        ("ZP-NONORM", "2026-10-10 09:04:00", 1, 10.0, "非正常"),
        ("ZP-ING", "2026-10-10 09:05:00", 1, 10.0, "财务确认中"),
        ("ZP-BLANK", "2026-10-10 09:06:00", 1, 10.0, ""),
        ("ZP-OK", "2026-10-10 09:07:00", 2, 20.0, "confirmed"),
    ]
    _write_csv(
        d / "品牌销售明细.csv",
        headers,
        [
            ["青茶", "SKU-1", "甲店", "主仓", qty, 10, amt, doc, ts, "常规销售", st]
            for doc, ts, qty, amt, st in status_cases
        ],
    )
    res = load_zhoupu_package(d, tenant_id="t-p4-st", manifest=_manifest("zhoupu-erp"))
    assert res.package is not None, res.pre_errors
    by_doc = {o["doc_no"]: o["order_status"] for o in res.package.tables["sales_orders"]}
    assert "ZP-V1" not in by_doc
    for pending_doc in ("ZP-UNCONF", "ZP-UNAPP", "ZP-ABN", "ZP-NONORM", "ZP-ING", "ZP-BLANK"):
        assert by_doc[pending_doc] == "pending_confirmation", f"{pending_doc}={by_doc[pending_doc]}"
    assert by_doc["ZP-OK"] == "confirmed"
    assert res.reconciliation_receipt["source_totals"]["control_sales_amount_yuan"] == "20.00"


def test_p2_w2a_3_4_redaction_precision_value_mask_and_shared_adapters() -> None:
    """W2A-P2-3/4：is_pii_key 零漏判零误伤、NFKC/繁简归一、值域脱敏、拉卡拉共享脱敏器。"""
    from shangmao.connectors.adapters._lakala_parsers import _strip_lakala_pii
    from shangmao.ingest.redaction import is_pii_key, sanitize_payload

    # 必判 PII（含新增中英文、全角、繁体）
    for pii_k in (
        "联络人",
        "收件人",
        "签收人",
        "店主",
        "负责人",
        "法人",
        "姓名",
        "consignee",
        "receiver_name",
        "id_no",
        "idno",
        "cert_no",
        "证件",
        "经纬度",
        "坐标",
        "GPS",
        "location",
        "门牌",
        "街道",
        "银行卡",
        "bank_account",
        "卡号",
        "openid",
        "unionid",
        "wx",
        "fax",
        "postcode",
        "zip",
        "ＰＨＯＮＥ",
        "ｍｏｂｉｌｅ",
        "電話",
        "手機",
        "mobile_no",
        "tel_no",
        "notes",
    ):
        assert is_pii_key(pii_k) is True, f"应判为 PII: {pii_k}"

    # 必放行非 PII 业务键（不再子串误杀）
    for safe_k in (
        "hotel",
        "intel",
        "telemetry",
        "telecom",
        "mailNo",
        "mailbox",
        "qqty",
        "qquantity",
        "notebook_sku",
        "memory",
        "private_label",
        "identity_type",
        "addressable",
        "address_code",
        "warehouse_area",
    ):
        assert is_pii_key(safe_k) is False, f"不应误杀业务键: {safe_k}"

    # 值域脱敏：自由文本里的手机号/邮箱被确定性掩码，业务单号/金额原样保留
    cleaned = sanitize_payload(
        {
            "doc_no": "SO-20261010-01",
            "desc": "客户张三 13800138000 邮箱 boss@example.com",
            "consignee": "李四",
        }
    )
    assert "consignee" not in cleaned
    assert "13800138000" not in cleaned["desc"]
    assert "boss@example.com" not in cleaned["desc"]
    assert cleaned["doc_no"] == "SO-20261010-01"

    # 拉卡拉脱敏复用共享脱敏器，保留 warehouse_area 同时剥离 bank_account/openid
    lk = _strip_lakala_pii(
        {
            "warehouse_area": "华东仓",
            "bank_account": "6222021234567890123",
            "openid": "oX123",
            "goodsName": "饮品 13912345678",
        }
    )
    assert lk["warehouse_area"] == "华东仓"
    assert "bank_account" not in lk
    assert "openid" not in lk
    assert "13912345678" not in lk["goodsName"]


def test_p2_w2a_2_5_filename_range_bad_date_mtime_no_overwrite_and_mixed_settlement(
    seed: Any, tmp_path: Path
) -> None:
    """W2A-P2-2/5：区间文件名取末日、错日期告警、mtime 快照不覆盖已有快照、跨结算单状态不误拒。"""
    from shangmao.connectors.adapters._common import _extract_date_from_filename

    assert _extract_date_from_filename(Path("库存查询_20261001-20261031.xlsx")) == "2026-10-31"

    # 1) 同订单不同结算单（JS 确认 + THJS 待审）允许通过不误拒
    d_mix = tmp_path / "zp_mix_settle"
    headers = [
        "商品名称",
        "条码",
        "客户名称",
        "仓库",
        "结算数量",
        "结算价",
        "结算金额",
        "订单编号",
        "结算单号",
        "订单时间",
        "业务属性",
        "订单状态",
    ]
    _write_csv(
        d_mix / "品牌销售明细.csv",
        headers,
        [
            [
                "青茶", "SKU-M1", "甲店", "主仓", 5, 10, 50,
                "XD-M1", "JS-1", "2026-10-10", "常规销售", "财务确认",
            ],
            [
                "青茶", "SKU-M1", "甲店", "主仓", 1, 10, -10,
                "XD-M1", "THJS-1", "2026-10-10", "常规退货", "待财务确认",
            ],
        ],
    )
    res_mix = load_zhoupu_package(d_mix, tenant_id="t-mix", manifest=_manifest("zhoupu-erp"))
    assert res_mix.package is not None, res_mix.pre_errors

    # 2) 行内快照日期非法必须给 warning，且无日期 mtime 快照入库不得覆盖已有同键真快照
    d_stk = tmp_path / "zp_bad_snap"
    _write_csv(
        d_stk / "库存查询.csv",
        ["商品编码", "商品名称", "仓库", "实物库存", "可售库存", "快照日期"],
        [["SKU-ST1", "青茶", "主仓", "99", "99", "2026/13/45"]],
    )
    res_stk = load_zhoupu_package(d_stk, tenant_id=seed.tenant_id, manifest=_manifest("zhoupu-erp"))
    assert res_stk.package is not None
    assert any("格式无效" in w for w in res_stk.warnings)
    snaps = res_stk.package.tables["inventory_snapshots"]
    assert len(snaps) == 1
    assert snaps[0].get("snapshot_date_source") == "mtime_fallback"
    snap_dt = snaps[0]["snapshot_date"]

    # 先写入一条同日期的真实快照（on_hand=12），再导入 mtime_fallback 快照（on_hand=99）不得覆盖
    pkg_real = _package(
        seed.tenant_id,
        {
            "products": [{"sku": "SKU-ST1", "name": "青茶", "base_category": "饮品"}],
            "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
            "inventory_snapshots": [
                {
                    "snapshot_date": snap_dt,
                    "warehouse_name": "主仓",
                    "sku": "SKU-ST1",
                    "on_hand": "12",
                    "allocated": "0",
                    "available": "12",
                }
            ],
        },
        hash_="p2-real-snap",
    )
    with seed.session() as s, s.begin():
        import_package(s, pkg_real)
    with seed.session() as s, s.begin():
        import_package(s, res_stk.package)
    with seed.session() as s:
        oh = Decimal(
            str(
                s.scalar(
                    text(
                        "SELECT on_hand FROM std_inventory_snapshots"
                        " WHERE tenant_id = :t AND snapshot_date = CAST(:sd AS date)"
                    ),
                    {"t": seed.tenant_id, "sd": snap_dt},
                )
            )
        )
        assert oh == Decimal("12")


def test_p2_w2a_6_7_precheck_fk_scale_dup_and_runner_operational_error(
    seed: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W2A-P2-6/7：precheck 校验外键/3位小数/盘点重复；runner 不把 OperationalError 误判坏数据。"""
    from sqlalchemy.exc import OperationalError

    t = seed.tenant_id
    # 1) NUMERIC(18,6) 超 6 位小数直接拒收（WO-71 从 3 位扩展至 6 位以兼容云掌柜 4 位退货件数）
    with pytest.raises(ImportRejected, match="6 位"):
        precheck_package(
            _package(
                t,
                {
                    "products": [{"sku": "SKU-1", "name": "青茶", "base_category": "饮品"}],
                    "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
                    "inventory_moves": [
                        {
                            "doc_no": "MV-DEC",
                            "line_no": "1",
                            "business_date": "2026-10-10",
                            "source_doc_no": "MV-DEC",
                            "move_kind": "opening",
                            "sku": "SKU-1",
                            "base_qty": "1.0000005",
                            "to_warehouse": "主仓",
                        }
                    ],
                },
                hash_="p2-dec7",
            )
        )

    # 2) 外键预检：未登记商品/仓库/盘点单头/结算单号及重复盘点行均在 precheck 拦截
    #    （覆盖带 session 校验及同包主表校验两种口径）
    with seed.session() as session:
        with pytest.raises(ImportRejected, match="未登记商品"):
            precheck_package(
                _package(
                    t,
                    {
                        "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
                        "inventory_moves": [
                            {
                                "doc_no": "MV-FK",
                                "line_no": "1",
                                "business_date": "2026-10-10",
                                "source_doc_no": "MV-FK",
                                "move_kind": "opening",
                                "sku": "SKU-MISSING",
                                "base_qty": "5",
                                "to_warehouse": "主仓",
                            }
                        ],
                    },
                    hash_="p2-fk-sku",
                ),
                session=session,
            )
        with pytest.raises(ImportRejected, match="未登记结算单号"):
            precheck_package(
                _package(
                    t,
                    {
                        "fee_items": [
                            {
                                "doc_no": "FEE-1",
                                "line_no": "1",
                                "business_date": "2026-10-10",
                                "charge_type": "运费",
                                "amount": "10.00",
                                "settlement_doc_no": "ST-NONE",
                            }
                        ]
                    },
                    hash_="p2-fk-st",
                ),
                session=session,
            )
    with pytest.raises(ImportRejected, match="重复盘点行"):
        precheck_package(
            _package(
                t,
                {
                    "products": [{"sku": "SKU-1", "name": "青茶", "base_category": "饮品"}],
                    "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
                    "stock_counts": [
                        {"doc_no": "SC-D", "business_date": "2026-10-10", "warehouse_name": "主仓"}
                    ],
                    "stock_count_lines": [
                        {
                            "doc_no": "SC-D",
                            "line_no": "1",
                            "business_date": "2026-10-10",
                            "sku": "SKU-1",
                            "counted_qty": "3",
                        },
                        {
                            "doc_no": "SC-D",
                            "line_no": "2",
                            "business_date": "2026-10-10",
                            "sku": "SKU-1",
                            "counted_qty": "4",
                        },
                    ],
                },
                hash_="p2-sc-dup",
            )
        )

    # 3) runner 对 OperationalError（基础设施断连/超时）不再误吞成数据校验失败，而是向上抛出
    pkg_ok = _package(
        t,
        {"products": [{"sku": "SKU-1", "name": "青茶", "base_category": "饮品"}]},
        hash_="p2-op",
    )
    report = ContractReport(
        connector_id="zhoupu-erp",
        mode="file_import",
        tenant_id=t,
        dry_run=False,
        generated_at="2026-12-01T00:00:00+00:00",
        contract_status="passed",
    )

    def _raise_op(*_a: Any, **_kw: Any) -> Any:
        raise OperationalError("SELECT 1", {}, Exception("connection reset"))

    monkeypatch.setattr(runner_mod, "import_package", _raise_op)
    with seed.session() as session, pytest.raises(OperationalError):
        runner_mod._finalize_import(
            report,
            pkg_ok,
            dry_run=False,
            quarantine_unresolved=False,
            fallback_catalog=None,
            session=session,
            skipped_subtotals={},
        )
