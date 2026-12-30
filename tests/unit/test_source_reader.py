from pathlib import Path

import pytest
from openpyxl import Workbook
from sqlalchemy import text

from shangmao.config import template_dir
from shangmao.ingest.source_reader import load_mapping, read_package
from shangmao.ingest.tabular_importer import import_package


@pytest.mark.parametrize("case", ["gbk", "double_header", "subtotal", "leading_zero"])
def test_file_to_database(case, tmp_path, seed):
    mapping = load_mapping(template_dir() / "customers/_template/erp_mapping.yaml")
    spec = mapping["sales_order_lines"]
    (tmp_path / "customers.csv").write_text("客户编码,名称,客户类型\nC,茶店,terminal\n")
    (tmp_path / "products.csv").write_text("商品编码,名称,品类\n0000123,青茶,茶\n")
    (tmp_path / "sales_orders.csv").write_text("单据号,业务日期,客户名称\n0001,2026-01-01,茶店\n")
    header = [col.source for col in spec.columns.values()]
    values = ["0001", "0000123", "件", "2", "123" if case == "gbk" else "1.23", "件", "2"]
    if case in ("double_header", "leading_zero"):
        spec.file, spec.sheet = "order.xlsx", "订单行"
        book = Workbook()
        sheet = book.active
        sheet.title = spec.sheet
        if case == "double_header":
            sheet.append(["订单", "商品"])
            sheet.merge_cells("B1:G1")
            spec.header_row = 2
        sheet.append(header)
        sheet.append(values)
        if case == "leading_zero":
            cell = sheet.cell(sheet.max_row, 2)
            cell.value, cell.number_format = 123, "0000000"
        book.save(tmp_path / spec.file)
    else:
        if case == "gbk":
            spec.amount_unit = "cents"
        data = ";".join(header) + "\n" + ";".join(values) + "\n"
        if case == "subtotal":
            data += "合计;;;2;2.46;;2\n"
        (tmp_path / spec.file).write_bytes(data.encode("gbk" if case == "gbk" else "utf8"))
    pkg, skipped = read_package(tmp_path, mapping, seed.tenant_id, [])
    assert skipped["sales_order_lines"] == int(case == "subtotal")
    with seed.session() as session, session.begin():
        import_package(session, pkg)
        repeated, _ = read_package(tmp_path, mapping, seed.tenant_id, [])
        assert import_package(session, repeated).skipped_as_duplicate
        row = session.execute(
            text(
                "SELECT o.doc_no,p.sku,l.trade_unit_price_cents,l.base_qty "
                "FROM std_sales_orders o JOIN std_sales_order_lines l USING(order_id) "
                "JOIN std_products p USING(product_id) WHERE o.tenant_id=:t"
            ),
            {"t": seed.tenant_id},
        ).one()
        assert tuple(row) == ("0001", "0000123", 123, 2)


def test_mapping_error_names_field(tmp_path: Path):
    template = template_dir() / "customers/_template/erp_mapping.yaml"
    original = template.read_text()
    tmp = tmp_path / "mapping.yaml"
    tmp.write_text(original.replace("      external_code: {source: 客户编码}", "      wrong: {}"))
    with pytest.raises(ValueError, match=r"customers.external_code 未映射") as exc:
        load_mapping(tmp)
    assert "customers.wrong 未登记" in str(exc.value)


def test_confirmed_pack_matches_and_conflicting_barcode_blocks(tmp_path):
    import yaml

    raw = yaml.safe_load((template_dir() / "customers/_template/erp_mapping.yaml").read_text())
    pack = {
        "source_sku": "001",
        "sku": "TEA",
        "unit": "箱",
        "base_unit": "瓶",
        "units_per_trade": 12,
        "evidence": "合成包装说明",
        "barcode": "0000001",
    }
    raw["catalog"] = [pack]
    path = tmp_path / "mapping.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True))
    (tmp_path / "sales_order_lines.csv").write_text(
        "单据号,商品编码,交易单位,交易数量,成交单价,基础单位,基础数量\nS1,001,箱,2,10,瓶,24\n"
    )
    mapping = load_mapping(path)
    pkg, _ = read_package(tmp_path, mapping, "company", ["sales_order_lines"])
    (row,) = pkg.tables["sales_order_lines"]
    assert row["source_sku"] == "001"
    assert row["sku"] == "TEA"
    raw["catalog"].append({**pack, "source_sku": "002", "units_per_trade": 24})
    path.write_text(yaml.safe_dump(raw, allow_unicode=True))
    with pytest.raises(ValueError, match="箱规冲突"):
        load_mapping(path)


def test_subset_mapping_l1_and_l3_loadable_and_empty_rejected(tmp_path: Path):
    l1 = tmp_path / "l1.yaml"
    l1.write_text(
        """
tables:
  customers:
    file: customers.csv
    columns:
      external_code: {source: 客户编码}
      name: {source: 名称}
      customer_role: {source: 客户类型}
  sales_orders:
    file: sales_orders.csv
    columns:
      doc_no: {source: 单据号}
      business_date: {source: 业务日期}
      customer_name: {source: 客户名称}
""",
        encoding="utf-8",
    )
    loaded_l1 = load_mapping(l1)
    assert set(loaded_l1.keys()) == {"customers", "sales_orders"}

    l3 = tmp_path / "l3.yaml"
    l3.write_text(
        """
tables:
  settlements:
    file: settlements.csv
    columns:
      doc_no: {source: 单据号}
      business_date: {source: 业务日期}
      counterparty: {source: 结算方}
""",
        encoding="utf-8",
    )
    loaded_l3 = load_mapping(l3)
    assert set(loaded_l3.keys()) == {"settlements"}

    empty = tmp_path / "empty.yaml"
    empty.write_text("tables: {}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="tables 不能为空"):
        load_mapping(empty)

    unknown = tmp_path / "unknown.yaml"
    unknown.write_text(
        "tables:\n  not_a_table:\n    file: x.csv\n    columns:\n      a: {source: A}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="not_a_table 未登记的标准表"):
        load_mapping(unknown)


def test_read_package_preserves_unmapped_raw_columns_and_ordered_qty(tmp_path: Path, seed) -> None:
    mapping_p = tmp_path / "mapping.yaml"
    mapping_p.write_text(
        """
tables:
  customers:
    file: customers.csv
    columns:
      external_code: {source: 客户编码}
      name: {source: 名称}
      customer_role: {source: 客户类型}
  products:
    file: products.csv
    columns:
      sku: {source: 商品编码}
      name: {source: 名称}
      base_category: {source: 品类}
  sales_orders:
    file: sales_orders.csv
    columns:
      doc_no: {source: 单据号}
      business_date: {source: 业务日期}
      customer_name: {source: 客户名称}
  sales_order_lines:
    file: sales_order_lines.csv
    columns:
      doc_no: {source: 单据号}
      sku: {source: 商品编码}
      trade_unit: {source: 交易单位}
      trade_qty: {source: 交易数量}
      trade_unit_price: {source: 成交单价, convert: amount}
      base_unit: {source: 基础单位}
      base_qty: {source: 基础数量}
      ordered_base_qty: {source: 订货数量}
""",
        encoding="utf-8",
    )
    (tmp_path / "customers.csv").write_text("客户编码,名称,客户类型\nM1,门店1,terminal\n")
    (tmp_path / "products.csv").write_text("商品编码,名称,品类\nSKU-A,乌龙茶,饮料\n")
    (tmp_path / "sales_orders.csv").write_text("单据号,业务日期,客户名称\nZK-1,2026-10-05,门店1\n")
    (tmp_path / "sales_order_lines.csv").write_text(
        "单据号,商品编码,交易单位,交易数量,成交单价,基础单位,基础数量,订货数量,demandNum,totalNum,signQty\n"
        "ZK-1,SKU-A,瓶,7,7.50,瓶,7,10,10,8,7\n"
    )
    mapping = load_mapping(mapping_p)
    pkg, _ = read_package(tmp_path, mapping, seed.tenant_id, [])
    line = pkg.tables["sales_order_lines"][0]
    assert line["ordered_base_qty"] == "10"
    assert line["demandNum"] == "10"
    assert line["totalNum"] == "8"
    assert line["signQty"] == "7"

    with seed.session() as s, s.begin():
        import_package(s, pkg)
        raw_payload = s.scalar(
            text(
                "SELECT payload FROM raw_documents"
                " WHERE tenant_id = :t AND doc_type = 'sales_order_lines'"
                " LIMIT 1"
            ),
            {"t": seed.tenant_id},
        )
        assert raw_payload["demandNum"] == "10"
        assert raw_payload["totalNum"] == "8"
        assert raw_payload["signQty"] == "7"
