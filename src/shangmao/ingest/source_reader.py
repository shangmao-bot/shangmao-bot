"""从企业授权的文件读取一批事实。金额在进入旧标准包时统一为精确到分的元字符串。"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import math
import re
import warnings
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

import yaml
from openpyxl import load_workbook
from pydantic import BaseModel, ConfigDict, Field

from shangmao.ingest.date_utils import (
    SH_TZ,
    has_time_component,
    normalize_date_str,
    normalize_optional_date_str,
    normalize_posted_at_str,
)
from shangmao.ingest.standard_package import (
    CUSTOMER_CODE_COLUMNS,
    REQUIRED_COLUMNS,
    StandardPackage,
)

_SCI_CODE_RE = re.compile(r"^\d+(?:\.\d+)?[eE][+-]?\d+$")
_SUMMARY_LABEL_RE = re.compile(
    r"^(?:总|小|本[月年]|全[部年])?(?:合\s*计|总\s*计|小\s*计|累\s*计|total|subtotal|grand\s*total)[:：]?$",
    re.IGNORECASE,
)
_NUMERIC_SUMMARY_CELL_RE = re.compile(r"^[+-]?[¥￥$]?\(?[\d,]+(?:\.\d+)?\)?$")
_REQUIRED_DATE_KEYS = frozenset({"business_date", "snapshot_date", "valid_from"})
_OPTIONAL_DATE_KEYS = frozenset({"expiry_date", "batch_expiry_date", "valid_to"})
_CODE_GUARD_KEYS = frozenset(
    {"sku", "external_code", "barcode", "customer_code", "delivery_store_code"}
)
_POSTED_AT_TABLES = frozenset({"sales_orders", "returns", "deliveries", "payments"})
# 原单佐证字段只保留中科订货量、实发量与签收量，其他扩展列须显式映射。
_SALES_EVIDENCE = frozenset({"demandNum", "totalNum", "signQty"})


def _clean_xlsx_float(value: float) -> str:
    if not math.isfinite(value):
        raise ValueError(f"表格包含非有限浮点数: {value!r}")
    if value.is_integer():
        return str(int(value))
    txt = f"{Decimal(str(round(value, 10))):f}"
    if "." in txt:
        txt = txt.rstrip("0").rstrip(".")
    return txt or "0"


def _clean_amount_text(raw: str) -> str:
    s = raw.strip()
    if s in ("-", "--", "—"):
        return ""
    s = s.replace(",", "").replace("¥", "").replace("￥", "").replace("$", "").strip()
    if (s.startswith("(") and s.endswith(")")) or (s.startswith("（") and s.endswith("）")):
        inner = s[1:-1].strip()
        if not inner:
            return ""
        return f"-{inner}"
    return s


class Column(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: str | None = None
    default: str | int | bool | None = None
    convert: Literal["text", "amount", "bool"] = "text"


class Table(BaseModel):
    model_config = ConfigDict(extra="forbid")
    file: str
    sheet: str | None = None
    header_row: int = Field(default=1, ge=1)
    amount_unit: Literal["yuan", "cents"] = "yuan"
    columns: dict[str, Column]


class Pack(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_sku: str
    sku: str
    unit: str
    base_unit: str
    units_per_trade: Decimal = Field(gt=0)
    evidence: str = Field(min_length=1)
    barcode: str | None = None


class SourceMapping(dict[str, Table]):
    def __init__(self, tables: dict[str, Table], packs: list[Pack]) -> None:
        super().__init__(tables)
        self.catalog: dict[str, dict[str, Pack]] = {}
        barcodes: dict[str, tuple[str, str, Decimal]] = {}
        for pack in packs:
            units = self.catalog.setdefault(pack.source_sku, {})
            if pack.unit in units:
                raise ValueError(f"货号 {pack.source_sku} / {pack.unit} 对应重复，请核对包装原单")
            units[pack.unit] = pack
            if pack.barcode:
                trade_item = (pack.sku, pack.base_unit, pack.units_per_trade)
                if barcodes.setdefault(pack.barcode, trade_item) != trade_item:
                    raise ValueError(f"条码 {pack.barcode} 对应商品或箱规冲突，请核对包装标签")


OPTIONAL_COLUMNS = {
    "customers": {"payment_term_days", "has_cooler", "has_freezer"},
    "products": {"unit_cost", "channel_scope"},
    "warehouses": {"is_sellable"},
    "sales_orders": {
        "posted_at", "delivery_store_name", "is_reversal", "route_name",
        "header_order_amount", "header_amount_source", "order_status", "original_doc_no",
    },
    "sales_order_lines": {
        "line_no", "unit_cost", "is_free_gift", "gift_promo_id", "batch_expiry_date",
        "ordered_base_qty",
    },
    "returns": {"posted_at", "is_reversal", "header_return_amount", "header_amount_source"},
    "return_lines": {
        "line_no", "order_doc_no", "order_line_no", "line_trade_qty",
        "is_free_gift", "received_base_qty",
    },
    "deliveries": {"warehouse_name", "sales_order_doc", "posted_at", "is_reversal"},
    "delivery_lines": {
        "line_no", "order_doc_no", "order_line_no", "line_trade_qty", "signed_base_qty",
    },
    "payments": {"posted_at"},
    "inventory_snapshots": {
        "allocated", "available", "expiry_date", "snapshot_scope",
        "snapshot_complete", "page_count", "has_more",
    },
    "ar_snapshots": {"snapshot_scope", "snapshot_complete", "page_count", "has_more"},
    "ap_snapshots": {
        "snapshot_scope", "supplier_code", "snapshot_complete", "page_count", "has_more",
    },
    "purchase_orders": {"is_reversal"},
    "purchase_order_lines": {"line_no"},
    "inventory_moves": {"from_warehouse", "to_warehouse"},
    "fee_items": {"sku", "settlement_doc_no", "benefit_ref"},
    "bank_receipts": {"settlement_doc_no"},
}

for _table, _fields in CUSTOMER_CODE_COLUMNS.items():
    OPTIONAL_COLUMNS.setdefault(_table, set()).update(_fields)


def load_mapping(path: Path) -> SourceMapping:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        location = f" 第 {mark.line + 1} 行" if mark else ""
        raise ValueError(f"{path.name}{location} YAML 格式有误") from None
    if not isinstance(data, dict) or not isinstance(data.get("tables"), dict):
        raise ValueError(f"{path.name} 需要 tables 表级映射")
    if not data["tables"]:
        raise ValueError(f"{path.name} 的 tables 不能为空")
    tables = {name: Table.model_validate(config) for name, config in data["tables"].items()}
    errors = []
    for name, table in tables.items():
        if name not in REQUIRED_COLUMNS:
            errors.append(f"{name} 未登记的标准表")
            continue
        required = REQUIRED_COLUMNS[name]
        cols = table.columns
        for key in required:
            if key not in cols or (not cols[key].source and cols[key].default is None):
                errors.append(f"{name}.{key} 未映射")
        for key in cols.keys() - set(required) - OPTIONAL_COLUMNS.get(name, set()):
            errors.append(f"{name}.{key} 未登记的标准列")
    if errors:
        raise ValueError("\n".join(errors))
    return SourceMapping(tables, [Pack.model_validate(p) for p in data.get("catalog", [])])


def file_rows(path: Path, sheet: str | None) -> list[list[str]]:
    if path.suffix.lower() == ".csv":
        content = path.read_bytes()
        for encoding in ("utf-8-sig", "gb18030"):
            try:
                decoded = content.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        else:
            raise ValueError(f"{path.name} 无法按 UTF-8 或 GB18030 解码")
        sample = decoded[:8192]
        try:
            delimiter = csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
        except csv.Error:
            delimiter = ","
        return list(csv.reader(io.StringIO(decoded, newline=""), delimiter=delimiter))
    if path.suffix.lower() != ".xlsx":
        raise ValueError(f"{path.name} 需要 CSV 或 XLSX")
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message=r"Workbook contains no default style.*",
            category=UserWarning,
        )
        book = load_workbook(path, read_only=True, data_only=True)
    try:
        if sheet and sheet not in book.sheetnames:
            raise ValueError(f"{path.name} 缺工作表 {sheet}")
        ws = book[sheet or book.sheetnames[0]]
        if hasattr(ws, "reset_dimensions"):
            ws.reset_dimensions()
        rows: list[list[str]] = []
        empty_run = 0
        for row in ws.iter_rows():
            values = []
            for cell in row:
                value = cell.value
                if isinstance(value, datetime):
                    if value.tzinfo is not None:
                        value = value.astimezone(SH_TZ).isoformat(timespec="seconds")
                    elif value.time() == datetime.min.time():
                        value = value.date().isoformat()
                    else:
                        value = value.isoformat(timespec="seconds")
                elif isinstance(value, date):
                    value = value.isoformat()
                elif isinstance(value, int) and re.fullmatch("0+", cell.number_format or ""):
                    value = str(value).zfill(len(cell.number_format))
                elif isinstance(value, float):
                    value = _clean_xlsx_float(value)
                values.append("" if value is None else str(value))
            if not any(v.strip() for v in values):
                empty_run += 1
                if empty_run > 2000:
                    logging.getLogger(__name__).warning(
                        "XLSX 文件 %s 连续出现超过 2000 行空白行，已停止尾部空行扫描（已读 %d 行）",
                        path.name,
                        len(rows),
                    )
                    break
                rows.append(values)
                continue
            empty_run = 0
            rows.append(values)
        return rows
    finally:
        book.close()


_LINE_TABLES_WITH_ORDINAL = {
    "sales_order_lines",
    "delivery_lines",
    "return_lines",
    "purchase_order_lines",
}


def read_package(
    root: Path,
    mapping: SourceMapping,
    tenant: str,
    selected: list[str],
    *,
    source_system: str = "default",
    defer_catalog_check: bool = False,
    settlement_grain: str = "line",
) -> tuple[StandardPackage, dict[str, int]]:
    if settlement_grain not in ("line", "aggregate"):
        raise ValueError("结算粒度 settlement_grain 仅支持 line（按行）或 aggregate（按合计）")
    tables: dict[str, list[dict[str, Any]]] = {}
    skipped: dict[str, int] = {}
    for name in selected or list(mapping):
        if name not in mapping:
            raise ValueError(f"映射没有标准表 {name}")
        spec = mapping[name]
        path = root / spec.file
        if not path.is_file():
            if selected:
                raise ValueError(f"{name} 缺来源文件 {spec.file}")
            continue
        rows = file_rows(path, spec.sheet)
        if len(rows) < spec.header_row:
            raise ValueError(f"{name} 缺第 {spec.header_row} 行表头")
        header = [v.strip() for v in rows[spec.header_row - 1]]
        for key, column in spec.columns.items():
            if key == "header_return_amount" and column.source not in header:
                continue
            if column.source and header.count(column.source) != 1:
                raise ValueError(f"{name}.{key} 需要唯一来源列 {column.source}")
        tables[name] = []
        skipped[name] = 0
        line_ordinals: dict[str, int] = {}
        for number, values in enumerate(rows[spec.header_row :], spec.header_row + 1):
            if not any(str(v).strip() for v in values):
                continue
            non_empty_cells = [str(v).strip() for v in values if str(v).strip()]
            has_summary_kw = any(_SUMMARY_LABEL_RE.match(c) for c in non_empty_cells[:3])
            has_numeric_cell = any(
                _NUMERIC_SUMMARY_CELL_RE.match(c) and not _SUMMARY_LABEL_RE.match(c)
                for c in non_empty_cells[1:]
            )
            if has_summary_kw and has_numeric_cell:
                skipped[name] += 1
                continue
            source = dict(zip(header, values, strict=False))
            row: dict[str, Any] = {}
            raw_bd_with_time: str | None = None
            for key, col in spec.columns.items():
                raw = source.get(col.source, "") if col.source else ""
                val: Any = raw.strip() or col.default
                if val is None:
                    if key in REQUIRED_COLUMNS[name]:
                        raise ValueError(f"{name}.{key} 第 {number} 行缺值")
                    continue
                loc = f"{name}.{key} 第 {number} 行"
                if col.convert == "amount":
                    cleaned_amt = _clean_amount_text(str(val))
                    if not cleaned_amt:
                        val = col.default
                        if val is None:
                            if key in REQUIRED_COLUMNS[name]:
                                raise ValueError(f"{name}.{key} 第 {number} 行缺值")
                            continue
                        cleaned_amt = _clean_amount_text(str(val))
                    try:
                        amount = Decimal(cleaned_amt)
                    except InvalidOperation as exc:
                        raise ValueError(f"{loc} 无法识别金额") from exc
                    cents = amount * (100 if spec.amount_unit == "yuan" else 1)
                    if not cents.is_finite() or cents != cents.to_integral_value():
                        raise ValueError(f"{loc} 金额必须精确到整数分")
                    val = str(cents / 100)
                elif col.convert == "bool":
                    tokens = {
                        "true": True,
                        "false": False,
                        "1": True,
                        "0": False,
                        "是": True,
                        "否": False,
                    }
                    if str(val).lower() not in tokens:
                        raise ValueError(f"{loc} 需要明确的是/否")
                    val = tokens[str(val).lower()]
                else:
                    val_str = str(val).strip()
                    if key in _CODE_GUARD_KEYS and _SCI_CODE_RE.match(val_str):
                        raise ValueError(
                            f"{loc} 禁止科学计数法编码（请先设为文本格式）: {val_str!r}"
                        )
                    if key in _REQUIRED_DATE_KEYS:
                        if key == "business_date" and has_time_component(val_str):
                            raw_bd_with_time = val_str
                        val = normalize_date_str(val_str, field_name=loc)
                    elif key in _OPTIONAL_DATE_KEYS:
                        opt_d = normalize_optional_date_str(val_str, field_name=loc)
                        if opt_d is None:
                            continue
                        val = opt_d
                    elif key == "posted_at":
                        # 延后至整行读完后统一补齐 fallback business_date
                        val = val_str
                row[key] = val
            if name in _POSTED_AT_TABLES:
                if "posted_at" in row and row["posted_at"] is not None:
                    row["posted_at"] = normalize_posted_at_str(
                        row["posted_at"], str(row.get("business_date") or "")
                    )
                elif raw_bd_with_time and row.get("business_date"):
                    row["posted_at"] = normalize_posted_at_str(
                        raw_bd_with_time, str(row["business_date"])
                    )
            if name == "sales_order_lines":
                for evidence_key in _SALES_EVIDENCE:
                    if value := source.get(evidence_key, "").strip():
                        row[evidence_key] = value
            if name in ("sales_order_lines", "return_lines"):
                row["settlement_grain"] = settlement_grain
            if name in _LINE_TABLES_WITH_ORDINAL:
                doc_no = str(row.get("doc_no", ""))
                if row.get("line_no") is not None and str(row["line_no"]).strip():
                    row["line_no"] = str(row["line_no"]).strip()
                    row["line_key_kind"] = "explicit"
                else:
                    line_ordinals[doc_no] = line_ordinals.get(doc_no, 0) + 1
                    row["line_no"] = str(line_ordinals[doc_no])
                    row["line_key_kind"] = "file_ordinal"
            if not defer_catalog_check and mapping.catalog and "sku" in row:
                source_sku = str(row["sku"])
                packs = mapping.catalog.get(source_sku, {})
                targets = {p.sku for p in packs.values()}
                if not packs:
                    raise ValueError(f"{name} 第 {number} 行货号 {source_sku} 尚未确认")
                if "trade_unit" in row:
                    pack = packs.get(row["trade_unit"])
                    if pack is None or pack.base_unit != row["base_unit"]:
                        raise ValueError(f"{name} 第 {number} 行 {source_sku} 包装单位待核")
                    if Decimal(str(row["trade_qty"])) * pack.units_per_trade != Decimal(
                        row["base_qty"]
                    ):
                        raise ValueError(f"{name} 第 {number} 行 {source_sku} 箱规与基础数量不符")
                    row["sku"] = pack.sku
                elif len(targets) == 1:
                    row["sku"] = targets.pop()
                else:
                    raise ValueError(f"{name} 第 {number} 行 {source_sku} 需要包装单位以确定商品")
                row["source_sku"] = source_sku
            elif defer_catalog_check and "sku" in row:
                row["source_sku"] = str(row["sku"])
            tables[name].append(row)
    if not tables:
        raise ValueError("没有找到映射中的来源文件，请核对导出目录及 file 配置")
    coverage: list[dict[str, Any]] = []
    if "sales_orders" in tables or "returns" in tables:
        b_dates = sorted(
            {
                normalize_date_str(r["business_date"])
                for tbl_k in ("sales_orders", "returns")
                for r in tables.get(tbl_k, [])
                if r.get("business_date")
            }
        )
        has_returns_table = "returns" in tables
        priced_docs = {line["doc_no"] for line in tables.get("return_lines", [])}
        missing_days = set()
        for ret in tables.get("returns", []):
            if ret["doc_no"] not in priced_docs and ret.get("header_return_amount") in (None, ""):
                ret["return_status"] = "pending"
                missing_days.add(ret["business_date"])
        for bd in b_dates:
            covered = has_returns_table and bd not in missing_days
            coverage.append(
                {
                    "domain": "returns",
                    "business_date": bd,
                    "status": "complete" if covered else "missing",
                    "reason": (
                        "通用映射导出包含退货表，退单金额均可核对"
                        if covered
                        else "缺退货表或存在无明细且无金额的退单，当期售后与净销售待核"
                    ),
                }
            )
    digest_payload = {
        "tables": tables,
        "coverage": coverage,
        "extra_raw_docs": [],
    }
    digest = hashlib.sha256(
        json.dumps(digest_payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    )
    return StandardPackage(
        tenant,
        digest.hexdigest(),
        datetime.now(timezone.utc).isoformat(),
        "mapped-files",
        tables,
        source_system=source_system,
        coverage=coverage,
    ), skipped
