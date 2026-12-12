"""V2.1.3 回归测试：舟谱逐行记账成本、实物库存估值、临期预警、应收、采购与单头出库单适配。"""

from __future__ import annotations

import csv
from pathlib import Path

from shangmao.connectors.adapters.zhoupu import load_zhoupu_package
from shangmao.connectors.manifest import load_manifest


def _write_csv(path: Path, headers: list[str], rows: list[list[str]]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(headers)
        w.writerows(rows)


def _zhoupu_manifest() -> object:
    root = Path(__file__).resolve().parents[2]
    return load_manifest(root / "configs" / "connectors" / "zhoupu-erp" / "manifest.yaml")


def test_zhoupu_full_enrichment_sales_cost_stock_expiry_ar_po_and_delivery_header(
    tmp_path: Path,
) -> None:
    """合成端到端测试：同目录 8 类官表一次解析并精确补齐逐行成本、库存成本、效期、应收、采购。"""
    # 1. 商品档案（含大单位进价 + 换算关系）
    _write_csv(
        tmp_path / "商品档案.csv",
        [
            "商品名称",
            "类别",
            "品牌",
            "小单位",
            "大单位",
            "大单位换算",
            "小单位条码",
            "进价(大单位)",
        ],
        [
            ["合成水饺A", "速冻", "品牌甲", "袋", "箱", "1箱=10袋", "SKU-A", "120.00"],
            ["合成汤圆B", "速冻", "品牌甲", "袋", "箱", "1箱=20袋", "SKU-B", "160.00"],
        ],
    )
    # 2. 品牌销售明细（含正向销售 + 内置退货）
    _write_csv(
        tmp_path / "品牌销售明细_202611.csv",
        [
            "商品名称",
            "类别",
            "条码",
            "客户名称",
            "仓库",
            "结算数量",
            "结算价",
            "结算金额",
            "订单编号",
            "结算单编号",
            "订单时间",
            "结算时间",
            "业务属性",
        ],
        [
            [
                "合成水饺A",
                "速冻",
                "SKU-A",
                "合成门店甲",
                "总仓",
                "10",
                "15.00",
                "150.00",
                "XD-001",
                "XSJS-001",
                "2026-11-10 09:00:00",
                "2026-11-10 10:00:00",
                "常规销售",
            ],
            [
                "合成水饺A",
                "速冻",
                "SKU-A",
                "合成门店甲",
                "总仓",
                "-2",
                "15.00",
                "-30.00",
                "XD-002",
                "XSJS-002",
                "2026-11-10 11:00:00",
                "2026-11-10 11:30:00",
                "常规退货",
            ],
        ],
    )
    # 3. 销售结算明细表（带官方记账成本金额 115.00 元 -> 单位成本 11.50 元）
    _write_csv(
        tmp_path / "销售结算明细_202611.csv",
        ["单据编号", "单据类型", "商品名称", "结算数量", "结算价", "结算金额", "成本金额", "毛利"],
        [
            ["XSJS-001", "销售结算单", "合成水饺A", "10", "15.00", "150.00", "115.00", "35.00"],
            ["XSJS-002", "退货结算单", "合成水饺A", "-2", "15.00", "-30.00", "-23.00", "-7.00"],
        ],
    )
    # 4. 库存查询（含实物成本金额 230.00 元 / 20 袋 -> 移动加权单位成本 11.50 元）
    _write_csv(
        tmp_path / "库存查询_20261128.csv",
        [
            "商品名称",
            "条形码",
            "类别",
            "仓库",
            "实物库存（小）",
            "可售库存（小）",
            "占用库存（小）",
            "实物成本金额",
        ],
        [
            ["合成水饺A", "SKU-A", "速冻", "总仓", "20", "18", "2", "230.00"],
        ],
    )
    # 5. 临期库存明细（两条同仓同品不同到期日，应合并最早到期日且不重复累加库存）
    _write_csv(
        tmp_path / "临期库存明细_20261201.csv",
        ["商品名称", "小单位条码", "仓库", "到期日期", "预警库存数量"],
        [
            ["合成水饺A", "SKU-A", "总仓", "2026-12-20", "5袋"],
            ["合成水饺A", "SKU-A", "总仓", "2026-12-12", "3袋"],
        ],
    )
    # 6. 应收款汇总表
    _write_csv(
        tmp_path / "应收款汇总表_20261201.csv",
        ["结算单位", "客户编码", "期末余额"],
        [
            ["合成门店甲", "C-001", "1280.50"],
            ["合成门店乙", "C-002", "-100.00"],
        ],
    )
    # 7. 采购订货明细（带中文单位后缀数量）
    _write_csv(
        tmp_path / "采购订货明细_202611.csv",
        [
            "单据",
            "商品名称",
            "供应商",
            "仓库",
            "单据时间",
            "订单状态",
            "采购入库数量",
            "采购入库金额",
            "采购价",
            "成本价",
        ],
        [
            [
                "CD-001",
                "合成汤圆B",
                "合成供应商甲",
                "总仓",
                "2026-11-05 14:20:00",
                "已完成",
                "50袋",
                "400.00",
                "8.00",
                "8.00",
            ],
            [
                "CD-CANCEL",
                "合成汤圆B",
                "合成供应商甲",
                "总仓",
                "2026-11-06 10:00:00",
                "已取消",
                "10袋",
                "80.00",
                "8.00",
                "8.00",
            ],
        ],
    )
    # 8. 单头出库单（不含 SKU 行，应仅入 raw_documents 不虚开 std_deliveries）
    _write_csv(
        tmp_path / "出库单_202611.csv",
        ["出库单号", "源订单号", "订单类型", "状态", "仓库", "出库时间"],
        [
            ["CK-001", "XD-001", "销售订单", "已出库(全量)", "总仓", "2026-11-10 12:00:00"],
            ["CK-002", "DB-001", "调拨订单", "已出库(全量)", "总仓", "2026-11-10 13:00:00"],
        ],
    )

    manifest = _zhoupu_manifest()
    res = load_zhoupu_package(tmp_path, tenant_id="t_zp_v213", manifest=manifest)  # type: ignore[arg-type]
    assert res.pre_errors == []
    assert res.package is not None
    t = res.package.tables

    # 销售逐行记账成本精准挂接（115.00 / 10 = 11.50）
    assert len(t["sales_order_lines"]) == 1
    assert t["sales_order_lines"][0]["unit_cost"] == "11.50"

    # 商品单位成本：SKU-A 来自库存实物成本 230/20=11.50；SKU-B 来自商品档案大单位进价 160/20=8.00
    prods = {p["sku"]: p for p in t["products"]}
    assert prods["SKU-A"]["unit_cost"] == "11.50"
    assert prods["SKU-B"]["unit_cost"] == "8.00"

    # 临期库存明细合并最早到期日（2026-12-12）且不重复累加库存量（仍为 20）
    assert len(t["inventory_snapshots"]) == 1
    assert t["inventory_snapshots"][0]["on_hand"] == "20"
    assert t["inventory_snapshots"][0]["expiry_date"] == "2026-12-12"

    # 应收款汇总表准确入湖
    ar_by_cust = {a["customer_name"]: a["balance"] for a in t["ar_snapshots"]}
    assert ar_by_cust == {"合成门店甲": "1280.50", "合成门店乙": "-100.00"}
    assert {a["snapshot_date"] for a in t["ar_snapshots"]} == {"2026-12-01"}

    # 采购订货明细跳过已取消单据，正常单据精准解析 50袋 & 统一解析为 SKU-B
    assert len(t["purchase_orders"]) == 1
    assert t["purchase_orders"][0]["doc_no"] == "CD-001"
    assert len(t["purchase_order_lines"]) == 1
    assert t["purchase_order_lines"][0]["sku"] == "SKU-B"
    assert t["purchase_order_lines"][0]["base_qty"] == "50"
    assert t["purchase_order_lines"][0]["trade_unit_price"] == "8.00"

    # 单头出库单仅保留销售出库单头至 extra_raw_docs，绝不虚开 deliveries
    assert "deliveries" not in t
    deliv_raw = [p for dt, p in res.package.extra_raw_docs if dt == "zhoupu_delivery_header"]
    assert len(deliv_raw) == 1
    assert deliv_raw[0]["doc_no"] == "CK-001"
