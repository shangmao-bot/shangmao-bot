"""生成两种来源格式的同一组合成业务。输出到新目录，供本机导入演练。"""

import argparse
import csv
from decimal import Decimal
from pathlib import Path

import yaml
from openpyxl import Workbook

from shangmao.config import template_dir

DAY = "2026-01-02"


def generate(folder: Path, source: str) -> None:
    folder.mkdir(parents=True, exist_ok=False)
    mapping = yaml.safe_load((template_dir() / "customers/_template/erp_mapping.yaml").read_text())
    order = {"doc_no": "S1", "business_date": DAY, "customer_name": "合成茶店"}
    order["route_name"] = "城东线"
    line = {
        "doc_no": "S1",
        "sku": "0007",
        "trade_unit": "件",
        "trade_qty": "100",
        "trade_unit_price": "10",
        "base_unit": "件",
        "base_qty": "100",
    }
    moves = [
        ("M0", "OPEN1", "opening", "", "主仓", 0),
        ("M1", "P1", "purchase_in", "", "主仓", 100),
        ("M2", "D1", "shipment", "主仓", "", 80),
        ("M3", "R1", "sale_return", "", "主仓", 5),
        ("M4", "T1", "transfer", "主仓", "副仓", 3),
        ("M5", "T2", "transfer", "副仓", "主仓", 3),
        ("M6", "P2", "purchase_in", "", "主仓", 2),
        ("M7", "PR1", "purchase_return", "主仓", "", 2),
    ]
    data = {
        "customers": [{"external_code": "C1", "name": "合成茶店", "customer_role": "terminal"}],
        "products": [{"sku": "0007", "name": "合成茶", "base_category": "茶"}],
        "warehouses": [{"name": w, "warehouse_type": "main"} for w in ("主仓", "副仓")],
        "purchase_orders": [{"doc_no": "P1", "business_date": DAY, "supplier_name": "合成茶厂"}],
        "purchase_order_lines": [{**line, "doc_no": "P1"}],
        "sales_orders": [order],
        "sales_order_lines": [line],
        "deliveries": [
            {
                "doc_no": "D1",
                "business_date": DAY,
                "warehouse_name": "主仓",
                "sales_order_doc": "S1",
            }
        ],
        "delivery_lines": [
            {"doc_no": "D1", "sku": "0007", "base_qty": "80", "signed_base_qty": "78"}
        ],
        "returns": [{**order, "doc_no": "R1"}],
        "return_lines": [{**line, "doc_no": "R1", "trade_qty": "5", "base_qty": "5"}],
        "inventory_moves": [
            {
                "doc_no": doc,
                "line_no": "1",
                "source_doc_no": ref,
                "business_date": DAY,
                "move_kind": kind,
                "sku": "0007",
                "from_warehouse": fw,
                "to_warehouse": tw,
                "base_qty": qty,
            }
            for doc, ref, kind, fw, tw, qty in moves
        ],
        "stock_counts": [{"doc_no": "K1", "business_date": DAY, "warehouse_name": "主仓"}],
        "stock_count_lines": [
            {
                "doc_no": "K1",
                "line_no": "1",
                "business_date": DAY,
                "sku": "0007",
                "counted_qty": "24",
            }
        ],
        "settlements": [{"doc_no": "PAYOUT1", "business_date": DAY, "counterparty": "合成平台"}],
        "settlement_lines": [
            {
                "doc_no": "PAYOUT1",
                "line_no": "1",
                "business_date": DAY,
                "source_doc_no": "D1",
                "amount": "800",
            },
            {
                "doc_no": "PAYOUT1",
                "line_no": "2",
                "business_date": DAY,
                "source_doc_no": "R1",
                "amount": "-50",
            },
        ],
        "fee_items": [
            {
                "doc_no": "F1",
                "line_no": "1",
                "business_date": DAY,
                "charge_type": "服务费",
                "amount": "30",
                "settlement_doc_no": "PAYOUT1",
            }
        ],
        "bank_receipts": [
            {"doc_no": "B1", "business_date": DAY, "amount": "720", "settlement_doc_no": "PAYOUT1"}
        ],
    }
    mapping["tables"]["sales_orders"]["columns"]["route_name"] = {"source": "线路名称"}
    mapping["tables"]["deliveries"]["columns"]["sales_order_doc"] = {"source": "关联订单号"}
    mapping["tables"]["delivery_lines"]["columns"]["signed_base_qty"] = {"source": "签收数量"}
    book = Workbook()
    book.remove(book.active)
    for table, rows in data.items():
        spec = mapping["tables"][table]
        cols = spec["columns"]
        if source == "xlsx":
            spec.update(file="演示.xlsx", sheet=table, header_row=2, amount_unit="cents")
            for col in cols.values():
                col["source"] = "系统乙_" + col["source"]
        headers = [col["source"] for col in cols.values()]
        records = []
        for row in rows:
            values = []
            for name, col in cols.items():
                value = row.get(name, "")
                if col.get("convert") == "amount" and source == "xlsx":
                    value = str(int(Decimal(value) * 100))
                values.append(value)
            records.append(values)
        if source == "xlsx":
            sheet = book.create_sheet(table)
            sheet.append(["企业乙合成导出"])
            sheet.append(headers)
            for values in records:
                sheet.append(values)
        else:
            with (folder / spec["file"]).open("w", newline="", encoding="gb18030") as stream:
                writer = csv.writer(stream)
                writer.writerow(headers)
                writer.writerows(records)
    if source == "xlsx":
        book.save(folder / "演示.xlsx")
    (folder / "mapping.yaml").write_text(
        yaml.safe_dump(mapping, allow_unicode=True, sort_keys=False)
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--source", choices=["csv", "xlsx"], default="csv")
    args = parser.parse_args()
    generate(args.directory, args.source)
