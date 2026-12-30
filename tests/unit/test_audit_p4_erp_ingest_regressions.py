"""Phase 4 抓取器、适配器与表格读取器深度审计回归测试（ING-02~05, ING-09~22）。"""

from __future__ import annotations

import csv
import io
import json
import sys
from decimal import Decimal
from pathlib import Path

import openpyxl
import pytest

from shangmao.config import template_dir
from shangmao.connectors.adapters._common import parse_conv_factor_checked
from shangmao.connectors.adapters._lakala_parsers import (
    _normalize_lakala_date,
    _normalize_posted_at,
)
from shangmao.connectors.adapters.dealer_bundle import (
    build_standard_package_from_dealer_bundle,
)
from shangmao.connectors.adapters.lakala import load_lakala_package
from shangmao.connectors.adapters.qince import load_qince_package
from shangmao.connectors.adapters.zhoupu import load_zhoupu_package
from shangmao.connectors.auto_fetch import AutoFetchCredentials, run_auto_fetch
from shangmao.connectors.contract import evaluate_contract
from shangmao.connectors.manifest import load_manifest
from shangmao.ingest.date_utils import normalize_date_str, normalize_posted_at_str
from shangmao.ingest.source_reader import SourceMapping, load_mapping, read_package

REPO_ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.unit


def _import_fetcher(rel_path: str, mod_name: str):
    import importlib.util

    spec = importlib.util.spec_from_file_location(mod_name, REPO_ROOT / rel_path)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _write_csv(path: Path, header: list[str], rows: list[list[object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        w.writerows(rows)


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


# ---------------------------------------------------------------------------
# ING-02 / ING-03: 拉卡拉抓取器列保留、x14 生产日期转真实效期、401/500 断链保护
# ---------------------------------------------------------------------------


def test_ing02_lakala_fetcher_preserves_columns_and_recomputes_x14_expiry() -> None:
    lkl = _import_fetcher("fetchers/lakala/lakala_auto_refresh.py", "lkl_fetcher_ing02")
    sales = lkl.normalize_sales(
        [
            {
                "id": "O-8",
                "dataNumber": "LKL-CAN-8",
                "creationTime": "2026-10-10 10:00:00",
                "orderStatus": 8,
                "shopId": "SH-1",
                "customerId": "C1",
                "customerName": "甲店",
                "salesOrderItems": [
                    {
                        "id": "I1",
                        "skuId": "S1",
                        "skuCode": "SKU-BOX",
                        "skuName": "苏打水",
                        "salesUnit": "箱",
                        "unitChangeRatio": 12,
                        "quantity": 2,
                        "actualUnitPrice": 6000,
                        "actualTotalPrice": 12000,
                        "refundAmount": 0,
                        "refundedQuantity": 0,
                    }
                ],
            }
        ]
    )
    assert len(sales) == 1
    assert sales[0]["order_status_code"] == "8"
    assert sales[0]["unit_conversion"] == "12"
    assert sales[0]["sku_code"] == "SKU-BOX"
    assert sales[0]["shop_id"] == "SH-1"

    inv = lkl.normalize_inventory(
        [
            {
                "skuId": "S1",
                "skuCode": "SKU-BOX",
                "skuName": "苏打水",
                "qty": 24,
                "amount": 120,
                "usableQty": 20,
                "unReviewQty": 4,
                "x14": "2026-10-01",
                "expirationDays": 365,
                "warehouseName": "总仓",
            }
        ]
    )
    assert len(inv) == 1
    assert inv[0]["production_date"] == "2026-10-01"
    assert inv[0]["expiry_date"] == "2027-10-01"
    assert inv[0]["expiration_days"] == "365"
    assert inv[0]["usable_quantity"] == "20"
    assert inv[0]["occupied_quantity"] == "4"

    stores = lkl.normalize_stores(
        [{"id": "C1", "name": "停用老店", "code": "CODE1", "status": "停用"}]
    )
    assert stores[0]["status"] == "停用"
    assert stores[0]["customer_code"] == "CODE1"


def test_ing03_lakala_abort_preserves_existing_csvs(tmp_path: Path, monkeypatch) -> None:
    lkl = _import_fetcher("fetchers/lakala/lakala_auto_refresh.py", "lkl_fetcher_ing03")
    cfg = tmp_path / "config.json"
    _write_json(
        cfg,
        {
            "data_source": "lakala",
            "lakala": {
                "portal_url": "https://xls.lakala.com",
                "access_token": "tok",
                "area_id": "A1",
                "shop_ids": ["S1"],
            },
        },
    )
    old_sales = "order_id,amount\nOLD-1,99.00\n"
    (tmp_path / "sales.csv").write_text(old_sales, encoding="utf-8")
    old_inv = "sku_id,quantity\nOLD-SKU,10\n"
    (tmp_path / "inventory.csv").write_text(old_inv, encoding="utf-8")

    monkeypatch.setattr(lkl.LakalaClient, "login", lambda self: {"access_token": "tok"})
    monkeypatch.setattr(lkl, "discover_context", lambda client, node, tp: {"shops": [{"id": "S1"}]})

    def _boom_get_json(self, path, params, timeout=45):
        if params.get("pageIndex", 0) == 0:
            return {
                "data": [{"id": "N1", "dataNumber": "N1", "salesOrderItems": []}],
                "paging": {"total": 100},
            }
        raise RuntimeError("HTTP 500: upstream failure")

    monkeypatch.setattr(lkl.LakalaClient, "get_json", _boom_get_json)

    with pytest.raises(RuntimeError, match="HTTP 500"):
        lkl.run(cfg, tmp_path, dry_run=False)

    assert (tmp_path / "sales.csv").read_text(encoding="utf-8") == old_sales
    assert (tmp_path / "inventory.csv").read_text(encoding="utf-8") == old_inv
    assert not list(tmp_path.glob("*.tmp"))


# ---------------------------------------------------------------------------
# ING-04 / ING-05: 舟谱 0 元赠品保留 & 益分销销售防双算/库存仅取最新日
# ---------------------------------------------------------------------------


def test_ing04_zhoupu_preserves_explicit_zero_gift_without_plan_or_price_fallback() -> None:
    zp = _import_fetcher("fetchers/zhoupu/import_data.py", "zp_fetcher_ing04")
    rows = zp.normalize_sales_rows(
        [
            {
                "orderId": "ZP-GIFT-1",
                "orderDate": "2026-10-05",
                "goodsId": "SKU-G1",
                "goodsName": "赠品糖",
                "baseSalesPrice": "10",
                "financeSalesBaseQuantity": "0",
                "salesPlanBaseQuantity": "10",
                "financeSalesAmount": "0",
                "salesPlanAmount": "100",
                "financeProfit": "0",
                "estimatedProfit": "40",
            },
            {
                "orderId": "ZP-GIFT-2",
                "orderDate": "2026-10-05",
                "goodsId": "SKU-G2",
                "goodsName": "搭赠水",
                "baseSalesPrice": "10",
                "financeSalesBaseQuantity": "5",
                "financeSalesAmount": "0",
                "salesPlanAmount": "0",
            },
        ],
        {},
        {},
        "2026-10-05",
    )
    assert rows[0]["quantity"] == "0"
    assert rows[0]["amount"] == "0.00"
    assert rows[0]["gross_profit"] == "0.00"
    assert rows[1]["quantity"] == "5.0"
    assert rows[1]["amount"] == "0.00"


def test_ing05_yifenxiao_no_sales_double_count_and_latest_inventory_only() -> None:
    yfx = _import_fetcher("fetchers/yifenxiao/yifenxiao_auto_refresh.py", "yfx_fetcher_ing05")
    results = {
        "sale_order_detail": {
            "items": [
                {
                    "OrderId": "YFX-1",
                    "OrderDate": "2026-10-05",
                    "CreateTime": "2026-10-05 09:00:00",
                    "CustId": "C1",
                    "CustName": "甲店",
                    "ProdId": "SKU1",
                    "ProdName": "红茶",
                    "Quantity": "2",
                    "Amount": "50.00",
                }
            ]
        },
        "sale_order_exec_detail": {
            "items": [
                {
                    "OrderId": "YFX-1",
                    "OrderDate": "2026-10-05",
                    "SignTime": "2026-10-05 15:00:00",
                    "CustId": "C1",
                    "CustName": "甲店",
                    "ProdId": "SKU1",
                    "ProdName": "红茶",
                    "Quantity": "2",
                    "Amount": "50.00",
                }
            ]
        },
        "inventory_stock_balance_log": {
            "items": [
                {
                    "WarehouseName": "总仓",
                    "ProdId": "SKU1",
                    "ProdName": "红茶",
                    "Quantity": "100",
                    "Amount": "1000",
                    "DoBillDate": "2026-10-01",
                },
                {
                    "WarehouseName": "总仓",
                    "ProdId": "SKU1",
                    "ProdName": "红茶",
                    "Quantity": "95",
                    "Amount": "950",
                    "DoBillDate": "2026-10-02",
                },
                {
                    "WarehouseName": "总仓",
                    "ProdId": "SKU1",
                    "ProdName": "红茶",
                    "Quantity": "90",
                    "Amount": "900",
                    "DoBillDate": "2026-10-03",
                },
            ]
        },
        "customers": {"items": []},
    }
    std = yfx.build_standard_rows(results)
    assert len(std["sales"]) == 1
    assert len(std["inventory"]) == 1
    assert std["inventory"][0]["quantity"] == "90"
    assert std["inventory"][0]["stocktake_at"] == "2026-10-03"


# ---------------------------------------------------------------------------
# ING-09 / ING-15: 全链路日期解析与表格读取器鲁棒性
# ---------------------------------------------------------------------------


def test_ing09_and_ing15_dates_currencies_and_summary_rows(tmp_path: Path) -> None:
    assert normalize_date_str("2026/1/5 9:00:00") == "2026-01-05"
    assert normalize_date_str("2026年1月5日") == "2026-01-05"
    assert normalize_date_str(46027) == "2026-01-05"
    assert normalize_date_str("2026-01-31T16:30:00Z") == "2026-02-01"
    pa_sh = normalize_posted_at_str("2026-01-05T10:30:00", "2026-01-05")
    assert pa_sh == "2026-01-05T10:30:00+08:00"
    with pytest.raises(ValueError, match="歧义"):
        normalize_date_str("05/01/2026")

    # XLSX 浮点噪音 + 货币符号 + 括号负数 + 客户"小计零食铺"不被误删 + ",合计,,17"精确跳过
    from datetime import datetime as _dt

    mapping = load_mapping(template_dir() / "customers/_template/erp_mapping.yaml")
    mapping = SourceMapping(
        {k: mapping[k] for k in ("customers", "products", "sales_orders", "sales_order_lines")},
        [],
    )
    _write_csv(
        tmp_path / "customers.csv",
        ["客户编码", "名称", "客户类型"],
        [["C1", "小计零食铺", "terminal"], ["C2", "甲店", "terminal"]],
    )
    _write_csv(tmp_path / "products.csv", ["商品编码", "名称", "品类"], [["SKU-1", "可乐", "饮品"]])

    orders_xlsx = tmp_path / "sales_orders.xlsx"
    mapping["sales_orders"].file = "sales_orders.xlsx"
    wb_o = openpyxl.Workbook()
    ws_o = wb_o.active
    assert ws_o is not None
    ws_o.append([col.source for col in mapping["sales_orders"].columns.values()])
    ws_o.append(["O-1", _dt(2026, 1, 5, 10, 30, 0), "小计零食铺"])
    ws_o.append(["O-2", "2026年1月6日", "甲店"])
    ws_o.append(["   ", "  ", "  "])
    ws_o.append(["", "合计", "2"])
    wb_o.save(orders_xlsx)

    lines_xlsx = tmp_path / "sales_order_lines.xlsx"
    mapping["sales_order_lines"].file = "sales_order_lines.xlsx"
    wb_l = openpyxl.Workbook()
    ws_l = wb_l.active
    assert ws_l is not None
    ws_l.append([col.source for col in mapping["sales_order_lines"].columns.values()])
    ws_l.append(["O-1", "SKU-1", "箱", "1", 36.900000000000006, "箱", "1"])
    ws_l.append(["O-2", "SKU-1", "箱", "1", "¥12.00", "箱", "1"])
    ws_l.append(["", "合计", "", "", "48.90", "", ""])
    wb_l.save(lines_xlsx)

    pkg, skipped = read_package(tmp_path, mapping, "t-sr", [])
    assert skipped["sales_orders"] == 1
    assert skipped["sales_order_lines"] == 1
    assert [c["name"] for c in pkg.tables["customers"]] == ["小计零食铺", "甲店"]
    assert pkg.tables["sales_orders"][0]["business_date"] == "2026-01-05"
    assert pkg.tables["sales_orders"][0]["posted_at"] == "2026-01-05T10:30:00+08:00"
    assert pkg.tables["sales_orders"][1]["business_date"] == "2026-01-06"
    assert pkg.tables["sales_order_lines"][0]["trade_unit_price"] == "36.9"
    assert pkg.tables["sales_order_lines"][1]["trade_unit_price"] == "12.00"


# ---------------------------------------------------------------------------
# ING-10 / ING-11 / ING-20: 拉卡拉 B2B JSON 折扣/守恒/UTC + 舟谱/拉卡拉按日成本覆盖
# ---------------------------------------------------------------------------


def test_ing10_ing11_ing20_lakala_b2b_and_zhoupu_cost_coverage(tmp_path: Path) -> None:
    assert _normalize_lakala_date("2026-01-31T16:30:00Z") == "2026-02-01"
    assert _normalize_posted_at("2026-01-31T16:30:00Z", "2026-02-01") == "2026-02-01T00:30:00+08:00"
    assert parse_conv_factor_checked("1箱=12瓶") == (Decimal("12"), False)
    assert parse_conv_factor_checked("0") == (Decimal("1"), True)

    lk_dir = tmp_path / "lk_b2b"
    _write_json(
        lk_dir / "订单查询_第1页.json",
        {
            "total": 4,
            "orders": [
                {
                    "shopId": "S1",
                    "dataNumber": "LKL-DISC",
                    "creationTime": "2026-01-05 10:00:00",
                    "customerName": "甲店",
                    "actualTotalPrice": 1800,
                    "salesOrderItems": [
                        {
                            "id": "i1",
                            "skuCode": "SKU-1",
                            "skuName": "饮品",
                            "salesUnit": "箱",
                            "quantity": 2,
                            "actualUnitPrice": 1000,
                            "actualTotalPrice": 1800,
                            "totalCost": 1200,
                            "refundedQuantity": 0,
                            "refundAmount": 0,
                        }
                    ],
                },
                {
                    "shopId": "S1",
                    "dataNumber": "LKL-REF3",
                    "creationTime": "2026-01-06 10:00:00",
                    "customerName": "甲店",
                    "actualTotalPrice": 2000,
                    "salesOrderItems": [
                        {
                            "id": "i2",
                            "skuCode": "SKU-1",
                            "skuName": "饮品",
                            "salesUnit": "箱",
                            "quantity": 3,
                            "actualUnitPrice": 1000,
                            "actualTotalPrice": 2000,
                            "refundedQuantity": 3,
                            "refundAmount": 1000,
                        }
                    ],
                },
                {
                    "shopId": "S1",
                    "dataNumber": "LKL-PARTIAL",
                    "creationTime": "2026-01-06 11:00:00",
                    "customerName": "甲店",
                    "actualTotalPrice": 1800,
                    "salesOrderItems": [
                        {
                            "id": "i4",
                            "skuCode": "SKU-1",
                            "skuName": "饮品",
                            "salesUnit": "箱",
                            "quantity": 3,
                            "actualUnitPrice": 1000,
                            "actualTotalPrice": 1800,
                            "refundedQuantity": 1,
                            "refundAmount": 900,
                        }
                    ],
                },
                {
                    "shopId": "S1",
                    "dataNumber": "LKL-UTC",
                    "creationTime": "2026-01-31T16:30:00Z",
                    "customerName": "甲店",
                    "actualTotalPrice": 500,
                    "salesOrderItems": [
                        {
                            "id": "i3",
                            "skuCode": "SKU-1",
                            "skuName": "饮品",
                            "salesUnit": "箱",
                            "quantity": 1,
                            "actualUnitPrice": 500,
                            "actualTotalPrice": 500,
                            "refundedQuantity": 0,
                            "refundAmount": 0,
                        }
                    ],
                },
            ],
        },
    )
    lk_m = load_manifest(REPO_ROOT / "configs/connectors/lakala-yunzhanggui/manifest.yaml")
    res = load_lakala_package(lk_dir, tenant_id="t-lk", manifest=lk_m)
    assert res.package is not None
    by_doc = {o["doc_no"]: o for o in res.package.tables["sales_orders"]}
    assert by_doc["LKL-UTC"]["business_date"] == "2026-02-01"
    # LKL-DISC=18.00, LKL-REF3=20.00+10.00=30.00, LKL-PARTIAL=18.00+9.00=27.00, LKL-UTC=5.00
    assert res.reconciliation_receipt["source_totals"]["control_sales_amount_yuan"] == "80.00"
    assert (
        sum(
            Decimal(r["trade_qty"]) * Decimal(r["trade_unit_price"])
            for r in res.package.tables["return_lines"]
        )
        == Decimal("19.00")
    )
    # LKL-REF3 refund packs 3 items / 10.00 conservatively -> trade_qty=1, price=10.00
    ret_by_doc = {r["doc_no"]: r for r in res.package.tables["return_lines"]}
    ret_line = ret_by_doc["RET-LKL-REF3"]
    assert (
        Decimal(ret_line["trade_qty"]) * Decimal(ret_line["trade_unit_price"])
        == Decimal("10.00")
    )
    ret_partial = ret_by_doc["RET-LKL-PARTIAL"]
    assert (
        Decimal(ret_partial["trade_qty"]) * Decimal(ret_partial["trade_unit_price"])
        == Decimal("9.00")
    )
    # Cost complete ONLY on 2026-01-05, NOT on 2026-01-06 / 2026-02-01!
    cost_dates = {
        c["business_date"]
        for c in res.package.coverage
        if c["domain"] == "cost" and c["status"] == "complete"
    }
    assert cost_dates == {"2026-01-05"}

    # 舟谱有成本表：仅当某营业日 100% 匹配到结算成本才标 complete（部分匹配/0匹配不标）
    zp_dir = tmp_path / "zp_cost"
    _write_csv(
        zp_dir / "品牌销售明细.csv",
        [
            "订单编号",
            "结算单号",
            "订单时间",
            "客户",
            "商品编码",
            "商品",
            "单位",
            "状态",
            "结算数量",
            "结算价",
        ],
        [
            [
                "ZP-1",
                "JS-1",
                "2026/1/5 9:00:00",
                "甲店",
                "SKU-1",
                "青茶",
                "件",
                "财务确认",
                "2",
                "10.00",
            ],
            [
                "ZP-2",
                "JS-2",
                "2026/1/6 9:00:00",
                "甲店",
                "SKU-2",
                "绿茶",
                "件",
                "财务确认",
                "2",
                "10.00",
            ],
            [
                "ZP-2P",
                "JS-2P",
                "2026/1/6 10:00:00",
                "甲店",
                "SKU-3",
                "未核花茶",
                "件",
                "待财务确认",
                "2",
                "10.00",
            ],
        ],
    )
    _write_csv(
        zp_dir / "销售结算明细表.csv",
        ["单据编号", "商品名称", "结算金额", "成本金额"],
        [["JS-1", "青茶", "20.00", "12.00"], ["JS-2P", "未核花茶", "20.00", "12.00"]],
    )
    zp_m = load_manifest(REPO_ROOT / "configs/connectors/zhoupu-erp/manifest.yaml")
    r_zp = load_zhoupu_package(zp_dir, tenant_id="t-zp", manifest=zp_m)
    assert r_zp.package is not None
    assert r_zp.package.tables["sales_orders"][0]["business_date"] == "2026-01-05"
    zp_cost_dates = {
        c["business_date"]
        for c in r_zp.package.coverage
        if c["domain"] == "cost" and c["status"] == "complete"
    }
    assert zp_cost_dates == {"2026-01-05"}

    zp_zero = tmp_path / "zp_cost_zero"
    _write_csv(
        zp_zero / "品牌销售明细.csv",
        [
            "订单编号",
            "订单时间",
            "客户",
            "商品编码",
            "商品",
            "单位",
            "状态",
            "结算数量",
            "结算价",
        ],
        [["ZP-Z", "2026/1/5 9:00:00", "甲店", "SKU-1", "青茶", "件", "财务确认", "2", "10.00"]],
    )
    _write_csv(
        zp_zero / "销售结算明细表.csv",
        ["单据编号", "商品名称", "结算金额", "成本金额"],
        [["OTHER-SETTLE", "不匹配商品", "100.00", "60.00"]],
    )
    r_zp_zero = load_zhoupu_package(zp_zero, tenant_id="t-zp-z", manifest=zp_m)
    assert r_zp_zero.package is not None
    zp_zero_cost = [
        c
        for c in r_zp_zero.package.coverage
        if c["domain"] == "cost" and c["status"] == "complete"
    ]
    assert zp_zero_cost == []


# ---------------------------------------------------------------------------
# ING-12 / ING-13 / ING-14 / ING-21: 厘级单价、勤策发货/孤立行/作废单、dealer_bundle 校验
# ---------------------------------------------------------------------------


def test_ing12_ing13_ing14_ing21_adapters(tmp_path: Path) -> None:
    # ING-13 & ING-21: 勤策已作废剔除 + has_sku=True 发货单拆行 + 孤立行告警留存
    qc_dir = tmp_path / "qc"
    _write_csv(
        qc_dir / "直营订单.csv",
        ["订单号", "订单日期", "客户名称", "订货金额", "状态"],
        [
            ["QC-1", "2026/1/5 9:00:00", "甲店", "100.00", "已确认"],
            ["QC-VOID", "2026-01-05", "甲店", "500.00", "已作废"],
        ],
    )
    _write_csv(
        qc_dir / "直营订单商品行.csv",
        [
            "订单号",
            "商品编码",
            "商品名称",
            "交易单位",
            "基础单位",
            "交易数量",
            "基础数量",
            "成交单价",
        ],
        [
            ["QC-1", "SKU-1", "青茶", "件", "件", "10", "10", "10.00"],
            ["QC-VOID", "SKU-1", "青茶", "件", "件", "5", "5", "100.00"],
            ["QC-ORPHAN", "SKU-1", "青茶", "件", "件", "1", "1", "10.00"],
        ],
    )
    _write_csv(
        qc_dir / "发货单.csv",
        ["发货单号", "订单号", "商品编码", "商品名称", "发货日期", "实发数量", "仓库"],
        [["DLV-1", "QC-1", "SKU-1", "青茶", "2026-01-05", "10", "中心仓"]],
    )
    qc_m = load_manifest(REPO_ROOT / "configs/connectors/qince-sfa/manifest.yaml")
    r_qc = load_qince_package(qc_dir, tenant_id="t-qc", manifest=qc_m)
    assert r_qc.package is not None
    assert [o["doc_no"] for o in r_qc.package.tables["sales_orders"]] == ["QC-1"]
    assert len(r_qc.package.tables["delivery_lines"]) == 1
    assert len(r_qc.package.tables["sales_order_lines"]) == 2
    assert any(
        dt == "qince_voided_order_line" and d.get("订单号") == "QC-VOID"
        for dt, d in r_qc.package.extra_raw_docs
    )
    assert any("孤立行" in w and "QC-VOID" not in w for w in r_qc.warnings)

    # 仅含已确认单 + 已作废单及其商品行（无真孤立行）时，契约整体直接通过不阻断
    qc_clean = tmp_path / "qc_clean"
    _write_csv(
        qc_clean / "直营订单.csv",
        ["订单号", "订单日期", "客户名称", "订货金额", "状态"],
        [
            ["QC-1", "2026-01-05", "甲店", "100.00", "已确认"],
            ["QC-VOID", "2026-01-05", "甲店", "500.00", "已作废"],
        ],
    )
    _write_csv(
        qc_clean / "直营订单商品行.csv",
        [
            "订单号",
            "商品编码",
            "商品名称",
            "交易单位",
            "基础单位",
            "交易数量",
            "基础数量",
            "成交单价",
        ],
        [
            ["QC-1", "SKU-1", "青茶", "件", "件", "10", "10", "10.00"],
            ["QC-VOID", "SKU-1", "青茶", "件", "件", "5", "5", "100.00"],
        ],
    )
    r_qc_clean = load_qince_package(qc_clean, tenant_id="t-qc-clean", manifest=qc_m)
    assert r_qc_clean.package is not None
    assert len(r_qc_clean.package.tables["sales_order_lines"]) == 1
    assert r_qc_clean.warnings == []

    # ING-12 / ING-14 / ING-21: dealer_bundle 合计行过滤、括号负数、未核退货与厘级单价
    db_ok = tmp_path / "db_ok"
    _write_csv(
        db_ok / "sales.csv",
        [
            "order_id",
            "order_date",
            "submit_time",
            "store_id",
            "store_name",
            "sku_id",
            "sku_name",
            "quantity",
            "unit_price",
            "amount",
            "return_quantity",
            "return_amount",
        ],
        [
            [
                "DB-1",
                "2026-01-05",
                "2026-01-05 09:15:00",
                "S1",
                "甲店",
                "SKU-1",
                "散糖",
                "2400",
                "0.125",
                "",
                "",
                "",
            ],
            ["DB-2", "2026-01-05", "", "S1", "甲店", "SKU-2", "调账", "1", "", "(120.00)", "", ""],
            [
                "DB-3",
                "2026-01-06",
                "",
                "S1",
                "甲店",
                "SKU-1",
                "散糖",
                "10",
                "10.00",
                "100.00",
                "2",
                "",
            ],
            ["合计", "", "", "", "", "", "", "", "", "380.00", "", ""],
        ],
    )
    res_db = build_standard_package_from_dealer_bundle(
        db_ok, tenant_id="t-db", source_system="zksr_b2b"
    )
    sol0 = res_db.package.tables["sales_order_lines"][0]
    assert sol0["trade_qty"] == "1"
    assert sol0["trade_unit_price"] == "300.00"
    assert sol0["base_qty"] == "2400"
    hdr0 = {o["doc_no"]: o for o in res_db.package.tables["sales_orders"]}["DB-1"]
    assert hdr0["posted_at"] == "2026-01-05T09:15:00+08:00"
    sales_cov = {
        c["business_date"]: c["status"]
        for c in res_db.package.coverage
        if c["domain"] == "sales_lines"
    }
    assert sales_cov["2026-01-05"] == "complete"
    ret_hdrs = {r["doc_no"]: r for r in res_db.package.tables["returns"]}
    assert ret_hdrs["RET-DB-2"]["return_status"] == "confirmed"
    assert ret_hdrs["RET-DB-3"]["return_status"] == "pending"

    db_bad = tmp_path / "db_bad"
    _write_csv(
        db_bad / "sales.csv",
        [
            "order_id",
            "order_date",
            "store_id",
            "store_name",
            "sku_id",
            "sku_name",
            "quantity",
            "amount",
        ],
        [["DB-BAD", "2026-01-05", "S1", "甲店", "SKU-1", "糖", "10箱", "100.00"]],
    )
    with pytest.raises(ValueError, match="非法数值格式"):
        build_standard_package_from_dealer_bundle(
            db_bad, tenant_id="t-db2", source_system="zksr_b2b"
        )


# ---------------------------------------------------------------------------
# ING-16 / ING-17 / ING-20 / ING-21: 中科/助航/T+ 抓取器 & fetch_kit
# ---------------------------------------------------------------------------


def test_ing16_ing17_ing20_ing21_fetchers_and_kit(tmp_path: Path, monkeypatch) -> None:
    fetch_kit = _import_fetcher("fetchers/_shared/fetch_kit.py", "fetch_kit_ing20")
    assert fetch_kit.clean_erp_number("50%", default=None) is None
    assert fetch_kit.clean_erp_number("(12.50)") == pytest.approx(-12.5)

    # 中科 B2B：多 SKU 订单保留整单售后、不给赠品盖 orderAmt、重复页熔断、401 重登
    zksr = _import_fetcher("fetchers/zhongke_b2b/zksr_auto_refresh.py", "zksr_ing16")
    sales_rows = zksr.standard_sales_rows(
        [
            {
                "orderNo": "ZK-001",
                "createTime": "2026-01-05 10:00:00",
                "orderAmt": 100,
                "supplierOrderDtlRespVOList": [
                    {"skuId": "S1", "spuName": "主品", "demandNum": 10, "demandAmt": 100},
                    {"skuId": "S2", "spuName": "赠品", "demandNum": 1},
                ],
            }
        ],
        [
            {
                "sourceOrderNo": "ZK-001",
                "afterNo": "AF-1",
                "returnAmt": 50,
                "returnQty": 2,
            }
        ],
        [],
        [],
        [],
        [],
        [],
    )
    assert len(sales_rows) == 3
    assert sales_rows[1]["amount"] == ""
    assert sales_rows[2]["source_table"] == "after_orders"
    assert sales_rows[2]["return_amount"] == "50"
    assert sales_rows[2]["return_quantity"] == "2"

    # HTTP 401 auto re-login inside api_request (run before patching zksr.api_request)
    calls = {"n": 0, "relogin": 0}
    monkeypatch.setattr(zksr, "_AUTH_CREDS", ("u", "p"))
    monkeypatch.setattr(
        zksr,
        "login",
        lambda u, p, b: calls.__setitem__("relogin", calls["relogin"] + 1) or "new-tok",
    )
    req_attempts = {"n": 0}

    def _fake_urlopen(req, **kwargs):
        from urllib.error import HTTPError

        req_attempts["n"] += 1
        if req_attempts["n"] == 1:
            raise HTTPError(req.full_url, 401, "Unauthorized", None, io.BytesIO(b""))  # type: ignore[arg-type]
        return 200, {}, b'{"code": 0, "data": {"ok": true}}'

    monkeypatch.setattr(zksr, "urlopen_with_retry", _fake_urlopen)
    zksr._STALE_TOKENS.clear()
    res_401 = zksr.api_request("https://b2badmin.zksr.cn/prod-api/test", "old-tok")
    assert res_401 == {"code": 0, "data": {"ok": True}}
    assert calls["relogin"] == 1

    # 分页重复熔断
    def _fake_api(path, token, method="GET", body=None, timeout=30, *, _allow_reauth=True):
        calls["n"] += 1
        return {"code": 0, "data": {"list": [{"id": 1}], "total": 999}}

    monkeypatch.setattr(zksr, "api_request", _fake_api)
    paged = zksr.fetch_pages("/dummy", "tok", page_size=1, max_pages=10)
    assert len(paged) == 1
    assert calls["n"] == 2

    # 助航 _opt_num & T+ candidate_items
    zh = _import_fetcher("fetchers/zhuhang/zhuhang_auto_refresh.py", "zh_ing20")
    assert zh._opt_num("-") == ""
    assert zh._opt_num("N/A") == ""
    assert zh._opt_num("0") == "0"

    # 拉卡拉分页重复熔断/截断直接阻断契约且不覆盖已有完整 CSV
    lkl = _import_fetcher("fetchers/lakala/lakala_auto_refresh.py", "lkl_ing17")
    cc_trunc = lkl.build_contract_check(
        {"sales_orders": 1, "inventory": 1, "stores": 1},
        {"sales": 1, "inventory": 1, "stores": 1},
        {
            "sales": {"order_id": 1, "sku_id": 1, "amount": 1, "quantity": 1, "order_date": 1},
            "inventory": {"sku_id": 1, "quantity": 1},
            "stores": {"customer_id": 1, "customer_name": 1},
        },
        {},
        dry_run=False,
        meta={
            "sales": {
                "truncated": True,
                "truncate_reason": "duplicate_page",
                "fetched": 1,
                "total": 99,
            }
        },
    )
    assert cc_trunc["contract_status"] == "blocked"
    assert any("duplicate_page" in err for err in cc_trunc["blocking_errors"])

    lk_trunc_dir = tmp_path / "lk_trunc_keep"
    lk_trunc_dir.mkdir(parents=True, exist_ok=True)
    _write_json(
        lk_trunc_dir / "config.json",
        {
            "data_source": "lakala",
            "lakala": {
                "portal_url": "https://xls.lakala.com",
                "access_token": "tok",
                "area_id": "A1",
                "shop_ids": ["S1"],
            },
        },
    )
    old_sales_keep = "order_id,amount\nKEEP-1,88.00\n"
    (lk_trunc_dir / "sales.csv").write_text(old_sales_keep, encoding="utf-8")
    monkeypatch.setattr(lkl.LakalaClient, "login", lambda self: {"access_token": "tok"})
    monkeypatch.setattr(lkl, "discover_context", lambda client, node, tp: {"shops": [{"id": "S1"}]})
    sample_order = {
        "id": "1",
        "dataNumber": "1",
        "creationTime": "2026-01-05 10:00:00",
        "customerName": "店",
        "salesOrderItems": [
            {
                "id": "i1",
                "skuCode": "S1",
                "skuName": "水",
                "quantity": 1,
                "actualUnitPrice": 1000,
                "actualTotalPrice": 1000,
            }
        ],
    }
    monkeypatch.setattr(
        lkl.LakalaClient,
        "get_json",
        lambda self, path, params, timeout=45: {
            "data": (
                [sample_order]
                if "order" in path
                else [{"skuId": "S1", "skuCode": "S1", "skuName": "水", "qty": 1, "amount": 10}]
                if "warestore" in path
                else [{"id": "C1", "name": "店"}]
            ),
            "paging": {"total": 200},
        },
    )
    monkeypatch.setattr(lkl, "export_sales_summary", lambda client, node, dd: (0, dd / "none.csv"))
    rep_trunc = lkl.run(lk_trunc_dir / "config.json", lk_trunc_dir, dry_run=False)
    assert rep_trunc["contract_status"] == "blocked"
    assert (lk_trunc_dir / "sales.csv").read_text(encoding="utf-8") == old_sales_keep

    tp = _import_fetcher("fetchers/yonyou_tplus/chanjet_tplus_auto_refresh.py", "tp_ing21")
    node_cap = {
        "captured_apis": [{"name": "c1", "url": "https://tplus.example/api", "kind": "sales"}]
    }
    assert len(tp.candidate_items(node_cap)) == 1
    tp_src = (REPO_ROOT / "fetchers/yonyou_tplus/chanjet_tplus_auto_refresh.py").read_text(
        encoding="utf-8"
    )
    assert "candidate_items(node)" in tp_src


# ---------------------------------------------------------------------------
# ING-18 / ING-22: auto_fetch 日期透传、并发锁、拉卡拉兜底 manifest、contract 命令指引
# ---------------------------------------------------------------------------


def test_ing18_and_ing22_autofetch_and_contract_guidance(tmp_path: Path, monkeypatch) -> None:
    manifest = load_manifest(REPO_ROOT / "configs/connectors/zhoupu-erp/manifest.yaml")
    rep = evaluate_contract(None, manifest=manifest, tenant_id="t-c", dry_run=True)
    assert any(
        "smb connectors configure zhoupu-erp --verify-unit" in err for err in rep.blocking_errors
    )

    # 拉卡拉 fallback manifest 必填 capabilities 不抛 ValidationError
    from shangmao.connectors import auto_fetch as af_mod

    lakala_dir = tmp_path / "lakala_bundle"
    _write_csv(
        lakala_dir / "sales.csv",
        [
            "order_id",
            "order_date",
            "store_id",
            "store_name",
            "sku_id",
            "sku_name",
            "quantity",
            "amount",
        ],
        [["L-1", "2026-01-05", "S1", "甲店", "SKU-1", "水", "1", "10.00"]],
    )
    monkeypatch.setattr(af_mod, "config_directory", lambda: tmp_path / "no_cfg")
    orig_is_file = Path.is_file
    monkeypatch.setattr(
        Path,
        "is_file",
        lambda self: False if self.name == "manifest.yaml" else orig_is_file(self),
    )
    spec_lkl = af_mod.resolve_fetcher_spec("lakala")
    converted = af_mod._convert_bundle_for_spec(
        lakala_dir,
        spec=spec_lkl,
        tenant_id="t-lk-fb",
        snapshot_date_fallback="2026-01-05",
        allow_blocked=True,
    )
    assert converted.package.exporter_name == "lakala-yunzhanggui"
    monkeypatch.undo()

    # auto_fetch 透传 --start-date/--end-date 给 lakala & zhongke-b2b，并发锁互斥阻断
    captured_cmds: list[list[str]] = []

    def _fake_stream(cmd, *, env, timeout_sec, creds):
        captured_cmds.append(list(cmd))
        return 0, "ok", ""

    monkeypatch.setattr(af_mod, "_run_fetcher_with_progress", _fake_stream)
    for sys_name in ("lakala", "zhongke-b2b"):
        out_d = tmp_path / f"out_{sys_name}"
        r = run_auto_fetch(
            sys_name,
            tenant_id="t-lock",
            home_dir=tmp_path,
            creds=AutoFetchCredentials(account="u", password="p"),
            start_date="2026-01-01",
            end_date="2026-01-10",
            out_dir=out_d,
            dry_run=True,
            import_to_db=False,
        )
        assert r.ok is True
    assert "--start-date" in captured_cmds[0]
    assert "2026-01-01" in captured_cmds[0]
    assert "--start-date" in captured_cmds[1]
    assert "2026-01-01" in captured_cmds[1]


@pytest.mark.skipif(
    sys.platform == "win32", reason="auto_fetch 并发锁依赖 fcntl，仅 Unix 可用"
)
def test_ing18_autofetch_lock_is_held_by_other_task(tmp_path: Path, monkeypatch) -> None:
    """并发锁已占用时，第二次调用直接返回 stage='lock'。"""
    import fcntl

    from shangmao.connectors import auto_fetch as af_mod

    monkeypatch.setattr(
        af_mod, "_run_fetcher_with_progress", lambda *a, **k: (0, "ok", "")
    )
    lock_dir = tmp_path / "locked_dir"
    lock_dir.mkdir(parents=True, exist_ok=True)
    with (lock_dir / ".fetch.lock").open("w+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        r_busy = run_auto_fetch(
            "lakala",
            tenant_id="t-busy",
            home_dir=tmp_path,
            creds=AutoFetchCredentials(account="u", password="p"),
            out_dir=lock_dir,
            dry_run=True,
            import_to_db=False,
        )
        assert r_busy.ok is False
        assert r_busy.stage == "lock"
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
