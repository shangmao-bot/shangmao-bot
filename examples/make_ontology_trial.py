"""生成纯合成的商贸本体基座 L1–L3 独立试装数据包（含新货号挂起、管理表、CK-前缀与回单拆核）。"""

from __future__ import annotations

import argparse
import csv
from pathlib import Path

import yaml


def _write_csv(path: Path, headers: list[str], rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(headers)
        writer.writerows(rows)


def _template_mapping_path() -> Path:
    repo_candidate = (
        Path(__file__).resolve().parents[1]
        / "configs"
        / "customers"
        / "_template"
        / "erp_mapping.yaml"
    )
    if repo_candidate.is_file():
        return repo_candidate
    from shangmao.config import template_dir

    return template_dir() / "customers" / "_template" / "erp_mapping.yaml"


def build_trial_package(out_dir: Path) -> Path:
    """在指定输出目录生成完整的合成试装包（erp_export / mgmt_tables / mapping.yaml）。"""
    out_dir.mkdir(parents=True, exist_ok=True)

    mapping_data = yaml.safe_load(_template_mapping_path().read_text(encoding="utf-8"))
    tables = mapping_data["tables"]
    tables["products"]["columns"]["unit_cost"] = {"source": "单位成本", "convert": "amount"}
    tables["sales_order_lines"]["columns"]["is_free_gift"] = {
        "source": "赠品",
        "convert": "bool",
    }
    tables["delivery_lines"]["columns"]["signed_base_qty"] = {"source": "签收数量"}
    tables["inventory_snapshots"]["columns"]["expiry_date"] = {"source": "效期"}
    (out_dir / "mapping.yaml").write_text(
        yaml.safe_dump(mapping_data, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )

    erp_dir = out_dir / "erp_export"
    _write_csv(
        erp_dir / "customers.csv",
        ["客户编码", "名称", "客户类型"],
        [
            ["001", "城东兴旺店", "terminal"],
            ["002", "城西顺发店", "terminal"],
            ["003", "城北二批商", "sub_distributor"],
        ],
    )
    _write_csv(
        erp_dir / "products.csv",
        ["商品编码", "名称", "品类", "单位成本"],
        [
            ["TEA-01", "青禾绿茶500ml", "茶饮", "2.50"],
            ["WATER-02", "清泉矿泉水550ml", "包装水", ""],
        ],
    )
    _write_csv(erp_dir / "warehouses.csv", ["名称", "仓库类型"], [["主仓", "main"]])
    _write_csv(
        erp_dir / "sales_orders.csv",
        ["单据号", "业务日期", "客户名称"],
        [
            ["SO-0901", "2026-09-05", "城东兴旺店"],
            ["SO-0902", "2026-09-08", "城西顺发店"],
            ["SO-0903", "2026-09-20", "城东兴旺店"],
            ["SO-1001", "2026-10-12", "城东兴旺店"],
            ["SO-1002", "2026-10-20", "城东兴旺店"],
            ["SO-1003", "2026-10-22", "城北二批商"],
        ],
    )
    _write_csv(
        erp_dir / "sales_order_lines.csv",
        ["单据号", "商品编码", "交易单位", "交易数量", "成交单价", "基础单位", "基础数量", "赠品"],
        [
            ["SO-0901", "TEA-01", "箱", "10", "50.00", "瓶", "120", "否"],
            ["SO-0902", "TEA-01", "箱", "6", "50.00", "瓶", "72", "否"],
            ["SO-0903", "WATER-02", "箱", "8", "24.00", "瓶", "192", "否"],
            ["SO-1001", "TEA-01", "箱", "4", "50.00", "瓶", "48", "否"],
            ["SO-1002", "SRC-NEW-99", "箱", "2", "50.00", "瓶", "24", "否"],
            ["SO-1002", "TEA-01", "瓶", "6", "0.00", "瓶", "6", "是"],
            ["SO-1003", "WATER-02", "箱", "5", "24.00", "瓶", "120", "否"],
        ],
    )
    _write_csv(
        erp_dir / "inventory_snapshots.csv",
        ["快照日期", "仓库名称", "商品编码", "账面数量", "效期"],
        [
            ["2026-10-25", "主仓", "TEA-01", "240", "2026-11-15"],
            ["2026-10-25", "主仓", "WATER-02", "100", ""],
        ],
    )
    _write_csv(
        erp_dir / "deliveries.csv",
        ["单据号", "业务日期", "仓库名称"],
        [["D-101", "2026-10-13", "主仓"], ["D-102", "2026-10-21", "主仓"]],
    )
    _write_csv(
        erp_dir / "delivery_lines.csv",
        ["单据号", "商品编码", "基础数量", "签收数量"],
        [["D-101", "TEA-01", "48", "48"], ["D-102", "WATER-02", "120", "115"]],
    )
    _write_csv(
        erp_dir / "returns.csv",
        ["单据号", "业务日期", "客户名称"],
        [["R-101", "2026-10-18", "城东兴旺店"]],
    )
    _write_csv(
        erp_dir / "return_lines.csv",
        ["单据号", "商品编码", "交易单位", "交易数量", "成交单价", "基础单位", "基础数量"],
        [["R-101", "TEA-01", "瓶", "12", "4.00", "瓶", "12"]],
    )
    _write_csv(
        erp_dir / "settlements.csv",
        ["单据号", "业务日期", "结算方"],
        [["ST-01", "2026-10-24", "华东便利渠道"], ["ST-02", "2026-10-25", "华东便利渠道"]],
    )
    _write_csv(
        erp_dir / "settlement_lines.csv",
        ["单据号", "行号", "业务日期", "来源单号", "金额"],
        [
            ["ST-01", "1", "2026-10-24", "CK-D-101", "600.00"],
            ["ST-02", "1", "2026-10-25", "CK-D-102", "400.00"],
        ],
    )
    _write_csv(
        erp_dir / "fee_items.csv",
        ["单据号", "行号", "业务日期", "费用性质", "金额", "结算单号", "商品编码"],
        [
            ["FEE-01", "1", "2026-10-24", "促销费", "30.00", "ST-01", "TEA-01"],
            ["FEE-02", "1", "2026-10-25", "陈列费", "50.00", "", ""],
        ],
    )
    _write_csv(
        erp_dir / "bank_receipts.csv",
        ["单据号", "业务日期", "金额", "结算单号"],
        [["RCP-SPLIT", "2026-10-26", "1000.00", ""]],
    )

    mgmt_dir = out_dir / "mgmt_tables"
    _write_csv(
        mgmt_dir / "客户线路.csv",
        ["客户编码", "线路"],
        [["001", "城东线"], ["002", "城西线"]],
    )
    _write_csv(
        mgmt_dir / "商品箱规.csv",
        ["来源货号", "本地SKU", "交易单位", "基础单位", "箱规换算"],
        [
            ["SRC-NEW-99", "TEA-01", "箱", "瓶", "12"],
            ["TEA-01", "TEA-01", "箱", "瓶", "12"],
            ["WATER-02", "WATER-02", "箱", "瓶", "24"],
        ],
    )

    memo = """# 合成经销商试装背景说明（青禾商贸测试账套）

本目录为纯合成的经销商试验数据包，不含任何真实客户、门店或账套凭据。

## 目录结构
- `erp_export/`：覆盖 2026-09 与 2026-10 两期销售、退货、出库、库存快照、渠道结算、费用、银行回单。
- `mapping.yaml`：字段映射配置。
- `mgmt_tables/`：`客户线路.csv`（保留前导零）与 `商品箱规.csv`
  （`SRC-NEW-99` 对应 `TEA-01`，1箱=12瓶）。

## 财务经办人已确认事实
1. 渠道结算明细“来源单号”在出库单号（`D-101`、`D-102`）前统一加 `CK-` 前缀。
2. 银行回单 `RCP-SPLIT`（1000.00 元）一笔拆核 `ST-01`（600.00 元）+ `ST-02`（400.00 元）。
"""
    (out_dir / "README_背景说明.txt").write_text(memo, encoding="utf-8")
    return out_dir


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out_dir", type=Path, help="生成合成试装包的目标目录")
    args = parser.parse_args()
    dest = build_trial_package(args.out_dir)
    print(f"已生成本体试装合成包：{dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
