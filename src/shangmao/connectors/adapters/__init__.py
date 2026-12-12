"""厂商内置只读文件适配器注册表、智能工作表发现与批次对账回执辅助。"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import math
import re
import warnings
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from shangmao.connectors.manifest import ConnectorManifest
from shangmao.ingest.source_reader import file_rows
from shangmao.ingest.standard_package import StandardPackage

_SUBTOTAL_LABELS = ("合计", "总计", "小计")
_NUMERIC_TOKEN_RE = re.compile(r"^[+-]?[\d,]+(?:\.\d+)?$")
_PAGE_NAME_RE = re.compile(r"(?:第\s*(\d+)\s*页|page[_\-\s]*(\d+))", re.IGNORECASE)
_ASCII_INT_RE = re.compile(r"^[0-9]+(?:\.0+)?$")
_INT_UNIT_SUFFIX_RE = re.compile(r"(?:条|行|页|单|笔|件)$")


@dataclass
class TabularReadResult:
    """单份 CSV/XLSX 文件智能工作表识别与表头读取结果。"""

    file: str
    status: str  # ok / invalid_header / multiple_candidate_sheets / zero_rows_filtered / error
    sheet_name: str | None = None
    header_row_index: int | None = None
    headers: list[str] = field(default_factory=list)
    records: list[dict[str, str]] = field(default_factory=list)
    raw_row_count: int = 0
    skipped_subtotals: int = 0
    footer_totals: dict[str, str] = field(default_factory=dict)
    preamble_rows: list[list[str]] = field(default_factory=list)
    skipped_sheets: list[str] = field(default_factory=list)
    candidate_sheets: list[dict[str, Any]] = field(default_factory=list)
    truncated_empty_tail: bool = False
    blocking_error: str | None = None


@dataclass
class AdapterResult:
    package: StandardPackage | None
    pre_errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    source_diagnostics: list[dict[str, Any]] = field(default_factory=list)
    capability_disclosure: list[str] = field(default_factory=list)
    reconciliation_receipt: dict[str, Any] = field(default_factory=dict)


def _cell_to_str(value: Any, number_format: str | None = None) -> str:
    if isinstance(value, datetime):
        value = value.date() if value.time() == datetime.min.time() else value
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, int) and re.fullmatch("0+", number_format or ""):
        return str(value).zfill(len(number_format or ""))
    return "" if value is None else str(value)


def _is_subtotal_row(values: Sequence[str]) -> bool:
    if not values:
        return False
    first = str(values[0]).strip()
    is_label = (
        first in _SUBTOTAL_LABELS
        or first.startswith(_SUBTOTAL_LABELS)
        or first.endswith(_SUBTOTAL_LABELS)
    )
    return is_label and any(
        _NUMERIC_TOKEN_RE.fullmatch(str(v).strip().lstrip("¥￥").strip()) for v in values[1:]
    )


def _extract_records_from_rows(
    rows: list[list[str]],
    expected_header_sets: Sequence[Sequence[str]],
    *,
    max_scan_rows: int = 12,
) -> tuple[int | None, list[str], list[dict[str, str]], int, dict[str, str], list[list[str]]]:
    """在二维表中定位满足必需业务列集合的真实表头行并提取数据字典列表。"""
    if not rows:
        return None, [], [], 0, {}, []
    limit = min(max_scan_rows, len(rows))
    matched_idx: int | None = None
    cleaned_header: list[str] = []
    for idx in range(limit):
        candidate = [str(c).strip() for c in rows[idx]]
        cset = {c for c in candidate if c}
        if not cset:
            continue
        if any(all(req in cset for req in req_set) for req_set in expected_header_sets):
            matched_idx = idx
            cleaned_header = candidate
            break
    if matched_idx is None:
        first_nonempty: list[str] = []
        for r in rows[:limit]:
            c = [str(x).strip() for x in r if str(x).strip()]
            if c:
                first_nonempty = c
                break
        return None, first_nonempty, [], 0, {}, []

    preamble_rows: list[list[str]] = []
    for r in rows[:matched_idx]:
        cells = [str(x).strip() for x in r]
        while cells and not cells[-1]:
            cells.pop()
        if any(cells):
            preamble_rows.append(cells)
    records: list[dict[str, str]] = []
    skipped_subtotals = 0
    footer_totals: dict[str, str] = {}
    for raw in rows[matched_idx + 1 :]:
        if not any(str(v).strip() for v in raw):
            continue
        if _is_subtotal_row(raw):
            skipped_subtotals += 1
            footer_totals = {
                cleaned_header[i]: str(raw[i]).strip() if i < len(raw) else ""
                for i in range(len(cleaned_header))
                if cleaned_header[i] and i < len(raw) and str(raw[i]).strip()
            }
            continue
        item = {
            cleaned_header[i]: str(raw[i]).strip() if i < len(raw) else ""
            for i in range(len(cleaned_header))
            if cleaned_header[i]
        }
        records.append(item)
    return (
        matched_idx + 1,
        [h for h in cleaned_header if h],
        records,
        skipped_subtotals,
        footer_totals,
        preamble_rows,
    )


def _read_csv_matrix(path: Path) -> list[list[str]]:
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


_logger = logging.getLogger(__name__)
_MAX_CONSECUTIVE_EMPTY_ROWS = 2000


def _read_xlsx_sheet_matrix(book: Any, sheet_name: str) -> tuple[list[list[str]], bool]:
    ws = book[sheet_name]
    if hasattr(ws, "reset_dimensions"):
        ws.reset_dimensions()
    rows: list[list[str]] = []
    empty_run = 0
    truncated_empty_tail = False
    for row in ws.iter_rows():
        vals = [_cell_to_str(cell.value, cell.number_format) for cell in row]
        if not any(v.strip() for v in vals):
            empty_run += 1
            if empty_run > _MAX_CONSECUTIVE_EMPTY_ROWS:
                truncated_empty_tail = True
                _logger.warning(
                    "XLSX 工作表 %s 连续出现超过 %d 行空白行，已停止尾部空行扫描（已读 %d 行）",
                    sheet_name,
                    _MAX_CONSECUTIVE_EMPTY_ROWS,
                    len(rows),
                )
                break
            rows.append(vals)
            continue
        empty_run = 0
        rows.append(vals)
    return rows, truncated_empty_tail


def load_tabular_records(path: Path) -> list[dict[str, str]]:
    """读取 CSV 或 XLSX 第一张表，返回首行为表头的字典列表（全字符串去首尾空白）。"""
    rows = file_rows(path, None)
    if not rows:
        return []
    header = [h.strip() for h in rows[0]]
    records: list[dict[str, str]] = []
    for raw in rows[1:]:
        if not any(str(v).strip() for v in raw):
            continue
        item = {
            header[i]: str(raw[i]).strip() if i < len(raw) else ""
            for i in range(len(header))
            if header[i]
        }
        records.append(item)
    return records


def load_tabular_with_meta(
    path: Path,
    *,
    expected_header_sets: Sequence[Sequence[str]],
    sheet: str | None = None,
    file_role: str = "来源表",
    max_header_scan_rows: int = 12,
) -> TabularReadResult:
    """智能扫描 CSV/XLSX 工作表，跳过封面并识别唯一业务表头；缺失或歧义时阻断。"""
    suffix = path.suffix.lower()
    if suffix == ".csv":
        try:
            rows = _read_csv_matrix(path)
        except ValueError as exc:
            return TabularReadResult(file=path.name, status="error", blocking_error=str(exc))
        hdr_row, headers, records, skipped, footer_totals, preamble_rows = (
            _extract_records_from_rows(
                rows, expected_header_sets, max_scan_rows=max_header_scan_rows
            )
        )
        if hdr_row is None:
            req_desc = " 或 ".join("(" + "+".join(s) + ")" for s in expected_header_sets)
            return TabularReadResult(
                file=path.name,
                status="invalid_header",
                headers=headers,
                blocking_error=(
                    f"{file_role} {path.name} 未找到有效业务表头"
                    f"（实际首行字段：{headers[:10]}；必需包含：{req_desc}）"
                ),
            )
        return TabularReadResult(
            file=path.name,
            status="ok" if records else "zero_rows_filtered",
            sheet_name=None,
            header_row_index=hdr_row,
            headers=headers,
            records=records,
            raw_row_count=len(records),
            skipped_subtotals=skipped,
            footer_totals=footer_totals,
            preamble_rows=preamble_rows,
        )

    if suffix != ".xlsx":
        return TabularReadResult(
            file=path.name,
            status="error",
            blocking_error=f"{path.name} 仅支持 CSV 或 XLSX",
        )

    try:
        with warnings.catch_warnings():
            warnings.filterwarnings(
                "ignore",
                message=r"Workbook contains no default style.*",
                category=UserWarning,
            )
            book = load_workbook(path, read_only=True, data_only=True)
    except (OSError, ValueError, zipfile.BadZipFile, InvalidFileException) as exc:
        return TabularReadResult(
            file=path.name,
            status="error",
            blocking_error=f"{file_role} {path.name} 工作簿读取失败: {exc}",
        )
    try:
        target_sheets = [sheet] if sheet else list(book.sheetnames)
        if sheet and sheet not in book.sheetnames:
            return TabularReadResult(
                file=path.name,
                status="invalid_header",
                blocking_error=(
                    f"{file_role} {path.name} 缺少指定工作表 {sheet!r}（现有：{book.sheetnames}）"
                ),
            )
        matched: list[dict[str, Any]] = []
        scanned: list[dict[str, Any]] = []
        for sname in target_sheets:
            matrix, truncated_empty_tail = _read_xlsx_sheet_matrix(book, sname)
            hdr_row, headers, records, skipped, footer_totals, preamble_rows = (
                _extract_records_from_rows(
                    matrix, expected_header_sets, max_scan_rows=max_header_scan_rows
                )
            )
            info = {
                "sheet_name": sname,
                "header_row_index": hdr_row,
                "headers": headers,
                "row_count": len(records),
                "matched": hdr_row is not None,
            }
            scanned.append(info)
            if hdr_row is not None:
                matched.append(
                    {
                        **info,
                        "records": records,
                        "skipped_subtotals": skipped,
                        "footer_totals": footer_totals,
                        "preamble_rows": preamble_rows,
                        "truncated_empty_tail": truncated_empty_tail,
                    }
                )

        if len(matched) == 1:
            hit = matched[0]
            skipped_sheets = [
                s["sheet_name"] for s in scanned if s["sheet_name"] != hit["sheet_name"]
            ]
            recs = hit["records"]
            return TabularReadResult(
                file=path.name,
                status="ok" if recs else "zero_rows_filtered",
                sheet_name=str(hit["sheet_name"]),
                header_row_index=int(hit["header_row_index"]),
                headers=list(hit["headers"]),
                records=recs,
                raw_row_count=len(recs),
                skipped_subtotals=int(hit["skipped_subtotals"]),
                footer_totals=dict(hit.get("footer_totals") or {}),
                preamble_rows=list(hit.get("preamble_rows") or []),
                skipped_sheets=skipped_sheets,
                candidate_sheets=scanned,
                truncated_empty_tail=bool(hit.get("truncated_empty_tail")),
            )
        if len(matched) > 1:
            cand_names = [str(m["sheet_name"]) for m in matched]
            return TabularReadResult(
                file=path.name,
                status="multiple_candidate_sheets",
                candidate_sheets=[
                    {k: v for k, v in m.items() if k not in ("records",)} for m in matched
                ],
                blocking_error=(
                    f"{file_role} {path.name} 存在多个可识别工作表 {cand_names}，"
                    "请明确选择唯一业务工作表后重导，绝不猜测读取第一页"
                ),
            )
        req_desc = " 或 ".join("(" + "+".join(s) + ")" for s in expected_header_sets)
        sheet_preview = "; ".join(
            f"{s['sheet_name']}: {s['headers'][:6]}" for s in scanned
        )
        return TabularReadResult(
            file=path.name,
            status="invalid_header",
            candidate_sheets=scanned,
            blocking_error=(
                f"{file_role} {path.name} 所有工作表均未命中业务表头"
                f"（已扫描：{sheet_preview}；必需列：{req_desc}），"
                "已拒绝将封面或无关工作表写入业务库"
            ),
        )
    finally:
        book.close()


def load_json_dict(
    path: Path, *, file_role: str = "来源JSON"
) -> tuple[dict[str, Any] | None, str | None]:
    """安全读取 JSON 对象文件，损坏或非对象结构返回结构化阻断错误而非裸奔抛异常。"""
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        return None, f"{file_role} {path.name} JSON 解析失败: {exc}"
    if not isinstance(raw, dict):
        return None, f"{file_role} {path.name} JSON 根节点必须为对象"
    return raw, None


def parse_optional_decimal(val: Any) -> tuple[Decimal | None, bool]:
    """三态十进制解析：返回 (Decimal | None, is_malformed)。

    - None 或空白字符串 -> (None, False)（缺失）
    - 显式 0 / '0' / '0.00' -> (Decimal('0'), False)（真实零，绝不混淆为缺失）
    - 不可解析、bool、NaN/Infinity -> (None, True)（格式污染）
    """
    if val is None:
        return None, False
    if isinstance(val, bool):
        return None, True
    if isinstance(val, Decimal):
        return (val, False) if val.is_finite() else (None, True)
    if isinstance(val, int):
        return Decimal(val), False
    if isinstance(val, float):
        if not math.isfinite(val):
            return None, True
        return Decimal(str(val)), False
    s = str(val).strip()
    if s == "":
        return None, False
    cleaned = re.sub(r"[,\s]", "", s)
    if cleaned.startswith(("¥", "￥")):
        cleaned = cleaned[1:]
    if cleaned.endswith("元"):
        cleaned = cleaned[:-1]
    if not cleaned:
        return None, True
    try:
        dec = Decimal(cleaned)
    except InvalidOperation:
        return None, True
    if not dec.is_finite():
        return None, True
    return dec, False


def _parse_int_field_checked(val: Any) -> tuple[int | None, bool]:
    """解析非负整数字段，返回 (int | None, is_malformed)。

    支持千分位与常见单位后缀（如 '1,234'、'1,234 条'）；
    防止 Unicode 上标数字（如 '²'）通过 str.isdigit() 引发 ValueError，
    且对格式异常显式返回 is_malformed=True 供分页门禁披露为 unavailable。
    """
    if val is None:
        return None, False
    if isinstance(val, bool):
        return None, True
    if isinstance(val, int):
        return (int(val), False) if val >= 0 else (None, True)
    if isinstance(val, float):
        if math.isfinite(val) and val.is_integer() and val >= 0:
            return int(val), False
        return None, True
    if isinstance(val, str):
        s = val.strip()
        if s == "":
            return None, False
        cleaned = re.sub(r"[,\s]", "", s)
        cleaned = _INT_UNIT_SUFFIX_RE.sub("", cleaned)
        if _ASCII_INT_RE.fullmatch(cleaned):
            if "." in cleaned:
                cleaned = cleaned.split(".", 1)[0]
            return int(cleaned), False
        return None, True
    return None, True


def _parse_int_field(val: Any) -> int | None:
    parsed, _ = _parse_int_field_checked(val)
    return parsed


def extract_page_info_from_files(
    files: Sequence[Path],
    json_payloads: dict[str, dict[str, Any]] | None = None,
    *,
    deduped_count: int = 0,
    tabular_record_count: int | None = None,
    declared_total_count: Any = None,
    declared_total_pages: Any = None,
    pagination_grain: str | None = None,
) -> dict[str, Any]:
    """检查分页导出文件的页码连续性与官网报告总数，区分去重后唯一明细数并识别缺页。

    page_count_reconciled 显式四态：
    - 'ok'：声明总数与去重后唯一实读数严格相等且无缺页；
    - 'missing'：存在缺页，或去重后唯一实读数少于声明总数；
    - 'excess'：去重后唯一实读数超出声明总数（Fail-Closed 阻断）；
    - 'unavailable'：未声明可比对总数、或分页字段无法解析、或有声明总数却无法实测行数。
    """
    seen_pages: set[int] = set()
    reported_total_pages: int | None = None
    reported_total_count: int | None = None
    page_sizes: list[int] = []
    actual_record_count = 0
    has_payload_records = False
    unparseable_fields: list[str] = []

    if declared_total_count is not None:
        dtc, bad_dtc = _parse_int_field_checked(declared_total_count)
        if bad_dtc:
            unparseable_fields.append(f"declared_total_count={declared_total_count!r}")
        elif dtc is not None:
            reported_total_count = max(reported_total_count or 0, dtc)

    if declared_total_pages is not None:
        dtp, bad_dtp = _parse_int_field_checked(declared_total_pages)
        if bad_dtp:
            unparseable_fields.append(f"declared_total_pages={declared_total_pages!r}")
        elif dtp is not None:
            reported_total_pages = max(reported_total_pages or 0, dtp)

    for f in files:
        m = _PAGE_NAME_RE.search(f.name)
        if m:
            pnum = int(m.group(1) or m.group(2))
            seen_pages.add(pnum)
        if json_payloads and f.name in json_payloads:
            pl = json_payloads[f.name]
            for page_key in ("page", "pageNo", "current"):
                if page_key in pl and pl.get(page_key) not in (None, ""):
                    pv, bad_pv = _parse_int_field_checked(pl.get(page_key))
                    if bad_pv:
                        unparseable_fields.append(f"{f.name}.{page_key}={pl.get(page_key)!r}")
                    elif pv is not None:
                        seen_pages.add(pv)
                    break
            for tp_key in ("total_pages", "totalPages", "pages"):
                if tp_key in pl and pl.get(tp_key) not in (None, ""):
                    tpv, bad_tp = _parse_int_field_checked(pl.get(tp_key))
                    if bad_tp:
                        unparseable_fields.append(f"{f.name}.{tp_key}={pl.get(tp_key)!r}")
                    elif tpv is not None:
                        reported_total_pages = max(reported_total_pages or 0, tpv)
                    break
            for sz_key in ("size", "pageSize", "page_size"):
                if sz_key in pl and pl.get(sz_key) not in (None, ""):
                    szv, bad_sz = _parse_int_field_checked(pl.get(sz_key))
                    if bad_sz:
                        unparseable_fields.append(f"{f.name}.{sz_key}={pl.get(sz_key)!r}")
                    elif szv is not None and szv > 0:
                        page_sizes.append(szv)
                    break
            if "total_count" in pl and pl.get("total_count") not in (None, ""):
                tc_val, bad_tc = _parse_int_field_checked(pl.get("total_count"))
                if bad_tc:
                    unparseable_fields.append(f"{f.name}.total_count={pl.get('total_count')!r}")
                elif tc_val is not None:
                    reported_total_count = max(reported_total_count or 0, tc_val)
            elif "total" in pl and pl.get("total") not in (None, ""):
                t_val, bad_t = _parse_int_field_checked(pl.get("total"))
                if bad_t:
                    unparseable_fields.append(f"{f.name}.total={pl.get('total')!r}")
                elif t_val is not None:
                    reported_total_count = max(reported_total_count or 0, t_val)
            recs = (
                pl.get("records")
                if isinstance(pl.get("records"), list)
                else (pl.get("orders") if isinstance(pl.get("orders"), list) else pl.get("rows"))
            )
            if isinstance(recs, list):
                has_payload_records = True
                actual_record_count += len(recs)

    payload_record_count = actual_record_count if has_payload_records else 0
    tabular_count_clean = (
        max(0, int(tabular_record_count)) if tabular_record_count is not None else None
    )
    has_actual_records = has_payload_records or (tabular_count_clean is not None)
    if has_payload_records and tabular_count_clean is not None:
        actual_record_count = payload_record_count + tabular_count_clean
    elif not has_payload_records and tabular_count_clean is not None:
        actual_record_count = tabular_count_clean

    if reported_total_pages is None and reported_total_count is not None and page_sizes:
        inferred = math.ceil(reported_total_count / max(page_sizes))
        if inferred >= 1:
            reported_total_pages = inferred

    missing_pages: list[int] = []
    if seen_pages:
        max_p = max(reported_total_pages or 0, max(seen_pages))
        missing_pages = [p for p in range(1, max_p + 1) if p not in seen_pages]
    elif reported_total_pages and reported_total_pages > 1 and len(files) < reported_total_pages:
        missing_pages = list(range(len(files) + 1, reported_total_pages + 1))

    clean_dedup = max(0, int(deduped_count))
    unique_record_count: int | None = (
        max(0, actual_record_count - clean_dedup) if has_actual_records else None
    )
    page_count_reconciled: str = "unavailable"
    pagination_note: str | None = None
    excess_record_count = (
        max(0, unique_record_count - reported_total_count)
        if (reported_total_count is not None and unique_record_count is not None)
        else 0
    )

    if unparseable_fields:
        page_count_reconciled = "unavailable"
        pagination_note = (
            f"分页元信息存在无法解析字段（{', '.join(unparseable_fields[:5])}），分页完整性不可核实"
        )
    elif reported_total_count is not None and unique_record_count is not None:
        if excess_record_count > 0:
            page_count_reconciled = "excess"
            miss_suffix = (
                f"，且缺第 {', '.join(str(p) for p in missing_pages)} 页" if missing_pages else ""
            )
            pagination_note = (
                f"去重后实读 {unique_record_count} 条唯一明细超出声明总数 "
                f"{reported_total_count}（多出 {excess_record_count} 条未证实记录"
                f"{miss_suffix}，疑似串页、混入他期或口径冲突，禁止直接入账）"
            )
        elif missing_pages:
            page_count_reconciled = "missing"
            miss_txt = ", ".join(str(p) for p in missing_pages)
            dedup_msg = (
                f"（去重 {clean_dedup} 条后余 {unique_record_count} 条）"
                if clean_dedup > 0
                else ""
            )
            pagination_note = (
                f"声明记录总数 {reported_total_count}，实读 {actual_record_count} 条"
                f"{dedup_msg}，且缺少第 {miss_txt} 页"
            )
        elif unique_record_count < reported_total_count:
            page_count_reconciled = "missing"
            if clean_dedup > 0:
                short_cnt = reported_total_count - unique_record_count
                pagination_note = (
                    f"原始实读 {actual_record_count} 条，分页去重 {clean_dedup} 条后"
                    f"仅余 {unique_record_count} 条唯一明细，少于声明总数 "
                    f"{reported_total_count}（跨页重叠可能掩盖漏导 {short_cnt} 条，"
                    "须对照官方控制总数核实）"
                )
            else:
                pagination_note = (
                    f"声明记录总数 {reported_total_count} 大于实读 "
                    f"{unique_record_count} 条，可能存在未导页"
                )
        else:
            page_count_reconciled = "ok"
            if clean_dedup > 0:
                pagination_note = (
                    f"原始实读 {actual_record_count} 条，分页去重 {clean_dedup} 条后"
                    f"唯一明细 {unique_record_count} 条与声明总数 {reported_total_count} 一致"
                )
            else:
                pagination_note = (
                    f"声明记录总数 {reported_total_count} 与实读 "
                    f"{unique_record_count} 条一致，无缺页"
                )
    elif missing_pages:
        page_count_reconciled = "missing"
        miss_txt = ", ".join(str(p) for p in missing_pages)
        pagination_note = f"导出页不连续，缺少第 {miss_txt} 页"
    elif reported_total_count is not None and unique_record_count is None:
        page_count_reconciled = "unavailable"
        pagination_note = (
            f"声明总条数 {reported_total_count}，但未能实测来源文件记录条数，无法核对分页完整性"
        )

    return {
        "pages_detected": sorted(seen_pages),
        "reported_total_pages": reported_total_pages,
        "reported_total_count": reported_total_count,
        "payload_record_count": payload_record_count if has_payload_records else None,
        "tabular_record_count": tabular_count_clean,
        "actual_record_count": actual_record_count if has_actual_records else None,
        "unique_record_count": unique_record_count,
        "deduped_count": clean_dedup,
        "excess_record_count": excess_record_count,
        "missing_pages": missing_pages,
        "page_count_reconciled": page_count_reconciled,
        "pagination_note": pagination_note,
        "unparseable_pagination_fields": unparseable_fields,
        "pagination_grain": pagination_grain,
    }


def _quantize_yuan(val: Decimal) -> Decimal:
    return val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def evaluate_official_control_total(
    official_ctrl: Any,
    *,
    computed_sales_yuan: str | None = None,
    computed_return_yuan: str | None = None,
    computed_net_yuan: str | None = None,
    computed_header_order_yuan: str | None = None,
) -> dict[str, Any]:
    """对官方控制总数执行容差 0.00 的确定性数值比对，严禁只判断键存在。"""
    if official_ctrl is None or (isinstance(official_ctrl, str) and official_ctrl.strip() == ""):
        return {
            "status": "unverified",
            "matched": None,
            "comparisons": [],
            "note": "官方未提供独立控制总数",
        }

    def _to_q(raw: str | None) -> Decimal | None:
        if raw is None:
            return None
        d, bad = parse_optional_decimal(raw)
        if bad or d is None:
            return None
        return _quantize_yuan(d)

    sales_q = _to_q(computed_sales_yuan)
    ret_q = _to_q(computed_return_yuan)
    hdr_q = _to_q(computed_header_order_yuan)
    net_q = _to_q(computed_net_yuan)
    if net_q is None and sales_q is not None and ret_q is not None:
        net_q = _quantize_yuan(sales_q - ret_q)

    primary_label: str | None = None
    primary_val: Decimal | None = None
    if sales_q is not None:
        primary_label, primary_val = "sales", sales_q
    elif hdr_q is not None:
        primary_label, primary_val = "header_orders", hdr_q
    elif ret_q is not None:
        primary_label, primary_val = "returns", ret_q

    comparisons: list[dict[str, Any]] = []

    def _compare_pair(metric: str, declared_raw: Any, computed_q: Decimal | None) -> bool:
        decl_dec, bad = parse_optional_decimal(declared_raw)
        if bad or decl_dec is None:
            comparisons.append(
                {
                    "metric": metric,
                    "declared_yuan": None,
                    "computed_yuan": f"{computed_q:.2f}" if computed_q is not None else None,
                    "diff_yuan": None,
                    "matched": False,
                    "error": f"官方控制数 {metric}={declared_raw!r} 无法解析为有效金额",
                }
            )
            return False
        decl_q = _quantize_yuan(decl_dec)
        if computed_q is None:
            comparisons.append(
                {
                    "metric": metric,
                    "declared_yuan": f"{decl_q:.2f}",
                    "computed_yuan": None,
                    "diff_yuan": None,
                    "matched": False,
                    "error": f"系统缺少对应的 {metric} 实算控制数，无法核对官方值 {decl_q:.2f}",
                }
            )
            return False
        diff = _quantize_yuan(computed_q - decl_q)
        ok = diff == Decimal("0.00")
        comparisons.append(
            {
                "metric": metric,
                "declared_yuan": f"{decl_q:.2f}",
                "computed_yuan": f"{computed_q:.2f}",
                "diff_yuan": f"{diff:.2f}",
                "matched": ok,
            }
        )
        return ok

    if isinstance(official_ctrl, dict):
        key_map: list[tuple[tuple[str, ...], str, Decimal | None]] = [
            (("sales_amount_yuan", "control_sales_amount_yuan", "sales"), "sales", sales_q),
            (
                (
                    "return_amount_yuan",
                    "control_return_amount_yuan",
                    "refund_amount_yuan",
                    "control_refund_amount_yuan",
                    "returns",
                ),
                "returns",
                ret_q,
            ),
            (("net_amount_yuan", "control_net_amount_yuan", "net"), "net", net_q),
            (
                ("header_order_amount_yuan", "control_header_order_amount_yuan", "header_orders"),
                "header_orders",
                hdr_q,
            ),
            (
                ("amount", "amount_yuan", "total", "total_yuan"),
                primary_label or "primary",
                primary_val,
            ),
        ]
        for keys, metric, comp_val in key_map:
            for k in keys:
                if k in official_ctrl and official_ctrl[k] not in (None, ""):
                    _compare_pair(metric, official_ctrl[k], comp_val)
                    break
        if not comparisons:
            return {
                "status": "mismatch",
                "matched": False,
                "comparisons": [],
                "note": f"官方控制总数对象缺少可识别金额键: {sorted(official_ctrl.keys())}",
            }
    else:
        _compare_pair(primary_label or "primary", official_ctrl, primary_val)

    all_ok = bool(comparisons) and all(c["matched"] for c in comparisons)
    if all_ok:
        detail = "；".join(
            f"{c['metric']}={c['computed_yuan']}（差额 0.00）" for c in comparisons
        )
        return {
            "status": "matched",
            "matched": True,
            "comparisons": comparisons,
            "note": f"官方控制总数核对一致：{detail}",
        }
    mismatches = [c for c in comparisons if not c["matched"]]
    detail = "；".join(
        c.get("error")
        or (
            f"{c['metric']} 声明 {c['declared_yuan']} vs 实算 {c['computed_yuan']}"
            f"（差额 {c['diff_yuan']}）"
        )
        for c in mismatches
    )
    return {
        "status": "mismatch",
        "matched": False,
        "comparisons": comparisons,
        "note": f"官方控制总数核对不一致：{detail}",
    }


def evaluate_source_integrity(
    *,
    page_info: dict[str, Any],
    official_ctrl: Any,
    computed_sales_yuan: str | None = None,
    computed_return_yuan: str | None = None,
    computed_net_yuan: str | None = None,
    computed_header_order_yuan: str | None = None,
    missing_dates_in_period: Sequence[str] = (),
    ambiguous_count: int = 0,
    pending_return_count: int = 0,
    has_unattributed_pending_return: bool = False,
) -> dict[str, Any]:
    """统一评估三家适配器的来源完整性状态、官方控制数核对与披露说明。"""
    ctrl_check = evaluate_official_control_total(
        official_ctrl,
        computed_sales_yuan=computed_sales_yuan,
        computed_return_yuan=computed_return_yuan,
        computed_net_yuan=computed_net_yuan,
        computed_header_order_yuan=computed_header_order_yuan,
    )
    missing_pages = list(page_info.get("missing_pages") or [])
    excess_rows = int(page_info.get("excess_record_count") or 0)
    page_status = str(page_info.get("page_count_reconciled") or "unavailable")
    pagination_note = page_info.get("pagination_note")
    unparseable_fields = list(page_info.get("unparseable_pagination_fields") or [])
    reported_total_count = page_info.get("reported_total_count")
    missing_dates = list(missing_dates_in_period)

    page_problem = (
        page_status == "missing"
        or bool(unparseable_fields)
        or (reported_total_count is not None and page_status == "unavailable")
    )

    if excess_rows > 0 or page_status == "excess":
        integrity_status = "count_mismatch"
    elif ctrl_check["status"] == "mismatch":
        integrity_status = "control_total_mismatch"
    elif missing_pages:
        integrity_status = "missing_page"
    elif page_problem or missing_dates:
        integrity_status = "incomplete_coverage"
    elif ctrl_check["status"] == "matched":
        integrity_status = "verified"
    else:
        integrity_status = "integrity_unverified"

    notes: list[str] = []
    if excess_rows > 0 or page_status == "excess":
        notes.append(
            str(pagination_note or f"实读唯一明细超出声明总数 {excess_rows} 条，已阻断入账")
        )
    if ctrl_check["status"] == "mismatch":
        notes.append(str(ctrl_check["note"]))
    if missing_pages:
        notes.append(
            f"存在缺页导出（缺第 {', '.join(str(p) for p in missing_pages)} 页），需补齐后重核"
        )
    if unparseable_fields:
        notes.append(str(pagination_note or f"分页字段不可解析: {unparseable_fields}"))
    elif (
        (page_status == "missing" and not missing_pages)
        or (reported_total_count is not None and page_status == "unavailable")
    ) and pagination_note:
        notes.append(str(pagination_note))
    if missing_dates:
        notes.append(f"存在声明期间缺日（{', '.join(missing_dates[:5])}），仅已导日期纳入覆盖")
    if not notes:
        if ctrl_check["status"] == "matched":
            notes.append(str(ctrl_check["note"]))
        else:
            notes.append(
                "官方未提供独立控制总数，当前标为完整性未证实（仅核对源文件实读行数）"
            )

    source_integrity_ok = (
        integrity_status == "verified"
        and not missing_pages
        and page_status not in ("missing", "excess")
        and not unparseable_fields
        and not missing_dates
        and ambiguous_count == 0
        and pending_return_count == 0
        and not has_unattributed_pending_return
    )
    return {
        "integrity_status": integrity_status,
        "integrity_note": "；".join(notes),
        "official_control_check": ctrl_check,
        "source_integrity_ok": source_integrity_ok,
    }


def is_source_integrity_ok(receipt: dict[str, Any]) -> tuple[bool, str]:
    """统一判断批次对账回执的来源完整性是否已证实，供状态机与签收单共用（消除分裂）。"""
    st = dict(receipt.get("source_totals") or {})
    gaps = dict(receipt.get("coverage_and_gaps") or {})
    breakdown = dict(receipt.get("ingestion_breakdown") or {})

    integrity_status = str(st.get("integrity_status") or "integrity_unverified")
    page_status = gaps.get("page_count_reconciled")
    has_missing_pages = bool(gaps.get("missing_pages"))
    has_missing_dates = bool(gaps.get("missing_dates_in_period"))
    has_unparseable_pg = bool(gaps.get("unparseable_pagination_fields"))
    ambiguous_cnt = int(breakdown.get("ambiguous_pending_rows") or 0)
    pending_ret_cnt = int(breakdown.get("pending_return_headers") or 0)
    has_unattrib_ret = bool(gaps.get("has_unattributed_pending_return"))
    ctrl_check = st.get("official_control_check")
    report_check = st.get("report_control_check")
    if integrity_status == "control_total_mismatch" or (
        isinstance(ctrl_check, dict) and ctrl_check.get("status") == "mismatch"
    ):
        return False, "control_total_mismatch"
    if (
        integrity_status
        in ("missing_page", "incomplete_coverage", "count_mismatch", "adapter_error")
        or page_status in (False, "missing", "excess")
        or has_missing_pages
        or has_missing_dates
        or has_unparseable_pg
    ):
        return False, "source_incomplete"
    if ambiguous_cnt > 0 or pending_ret_cnt > 0 or has_unattrib_ret:
        return False, "pending_source_items"
    if report_check and report_check.get("matched") is not True:
        if report_check.get("status") == "pending_quarantine":
            return False, "pending_source_items"
        if report_check.get("status") == "skipped_existing":
            return False, "skipped_existing"
        return False, "report_control_mismatch"
    verified = st.get("verified_metrics")
    if st.get("reconciliation_scope") == "sales_and_returns" and verified and not all(
        verified.values()
    ):
        return False, "partial_controls"
    if integrity_status == "verified":
        if isinstance(ctrl_check, dict):
            if ctrl_check.get("status") == "matched" and ctrl_check.get("matched") is True:
                return True, "verified"
            if ctrl_check.get("status") == "mismatch" or ctrl_check.get("matched") is False:
                return False, "control_total_mismatch"
            return False, "source_unverified"
        return False, "source_unverified"
    return False, "source_unverified"


def read_source_auth_status(
    source_dir: Path,
) -> tuple[bool, list[dict[str, Any]], list[str], dict[str, Any]]:
    """检查离线目录是否附带授权与期间说明（_source_status.json / authorization_receipt.json）。"""
    diagnostics: list[dict[str, Any]] = []
    errors: list[str] = []
    meta: dict[str, Any] = {}
    for fname in ("_source_status.json", "authorization_receipt.json"):
        p = source_dir / fname
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            errors.append(f"读取授权状态文件 {fname} 失败: {exc}")
            return False, diagnostics, errors, meta
        meta.update(data)
        if data.get("authorized") is False:
            reason = str(data.get("reason") or "当前账套尚未完成登录或人工验证授权")
            diagnostics.append(
                {
                    "source": str(data.get("account") or source_dir.name),
                    "status": "unauthorized",
                    "detail": reason,
                }
            )
            errors.append(f"尚未授权接入: {reason}")
        for denied in data.get("denied_tables") or []:
            tbl = str(denied.get("table") if isinstance(denied, dict) else denied)
            detail = (
                str(denied.get("reason") or "账号角色无此报表/接口权限")
                if isinstance(denied, dict)
                else "账号角色无此报表/接口权限"
            )
            diagnostics.append({"source": tbl, "status": "no_permission", "detail": detail})
    return len(errors) == 0, diagnostics, errors, meta


def read_connector_confirmation(instance_dir: Path | None, connector_id: str) -> dict[str, Any]:
    """读取本机企业实例目录下保存的本户业务口径确认记录。"""
    if instance_dir is None:
        return {}
    cfg = instance_dir / "connector_confirmations" / f"{connector_id}.json"
    if not cfg.is_file():
        return {}
    try:
        return dict(json.loads(cfg.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}


def write_connector_confirmation(
    instance_dir: Path, connector_id: str, updates: dict[str, Any]
) -> Path:
    """将每户业务口径确认依据持久化到实例目录（非源码模板）。"""
    cfg_dir = instance_dir / "connector_confirmations"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg = cfg_dir / f"{connector_id}.json"
    cur: dict[str, Any] = {}
    if cfg.is_file():
        try:
            cur = dict(json.loads(cfg.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            cur = {}
    for k, v in updates.items():
        if v not in (None, ""):
            cur[k] = v
    cur["updated_at"] = datetime.now(timezone.utc).isoformat()
    cfg.write_text(json.dumps(cur, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return cfg


def build_reconciliation_receipt(
    *,
    source_dir: Path,
    vendor: str,
    connector_id: str,
    tenant_id: str,
    account_name: str | None,
    files_read: list[dict[str, Any]],
    business_dates: Sequence[str],
    cutoff_at: str,
    source_totals: dict[str, Any],
    ingestion_breakdown: dict[str, Any],
    coverage_and_gaps: dict[str, Any],
    business_confirmations: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构造单批次结构化采集与入湖对账回执。"""
    clean_dates = sorted({str(d)[:10] for d in business_dates if str(d).strip()})
    return {
        "source_dir": str(source_dir.resolve()),
        "vendor": vendor,
        "connector_id": connector_id,
        "tenant_id": tenant_id,
        "account_name": account_name or "unverified",
        "business_confirmations": business_confirmations or {},
        "business_date_range": {
            "min_date": clean_dates[0] if clean_dates else None,
            "max_date": clean_dates[-1] if clean_dates else None,
            "distinct_dates": clean_dates,
        },
        "data_cutoff_at": cutoff_at,
        "files_read": files_read,
        "source_totals": source_totals,
        "ingestion_breakdown": ingestion_breakdown,
        "coverage_and_gaps": coverage_and_gaps,
        "db_reconciliation": {},
    }


def inspect_source_lakehouse_directory(
    source_dir: Path,
    *,
    connector_id: str,
) -> dict[str, Any]:
    """只读盘点本机导出目录中已有的文件、扩展名与授权元信息，供增量补采决策。"""
    if not source_dir.is_dir():
        return {
            "source_dir": str(source_dir),
            "exists": False,
            "file_count": 0,
            "files": [],
            "gaps": ["导出目录不存在"],
        }
    files: list[dict[str, Any]] = []
    for p in sorted(source_dir.iterdir()):
        if not p.is_file() or p.name.startswith("."):
            continue
        files.append(
            {
                "name": p.name,
                "size_bytes": p.stat().st_size,
                "ext": p.suffix.lower(),
            }
        )
    auth_ok, diags, _, meta = read_source_auth_status(source_dir)
    page_info = extract_page_info_from_files([source_dir / f["name"] for f in files])
    return {
        "source_dir": str(source_dir.resolve()),
        "connector_id": connector_id,
        "exists": True,
        "file_count": len(files),
        "files": files,
        "authorized": auth_ok,
        "account": meta.get("account"),
        "expected_period": (
            [meta.get("period_start"), meta.get("period_end")]
            if meta.get("period_start") or meta.get("period_end")
            else None
        ),
        "official_control_total": meta.get("official_control_total"),
        "denied_tables": [d["source"] for d in diags if d.get("status") == "no_permission"],
        "pages_detected": page_info["pages_detected"],
        "missing_pages": page_info["missing_pages"],
    }


def collect_unique_files(source_dir: Path, patterns: Sequence[str]) -> list[Path]:
    """收集目录下匹配多种命名通配符的常规文件，按真实路径去重并按文件名排序。"""
    seen: dict[Path, Path] = {}
    for pat in patterns:
        for match in source_dir.glob(pat):
            if match.is_file():
                resolved = match.resolve()
                seen.setdefault(resolved, match)
    return sorted(seen.values(), key=lambda p: (p.name, str(p)))


def render_finance_signoff_markdown(report_dict: dict[str, Any]) -> str:
    """将 ContractReport 字典渲染为面向财务现场核对签收的《财务批次对账签收单》。"""
    rcpt = dict(report_dict.get("reconciliation_receipt") or {})
    recon = dict(rcpt.get("db_reconciliation") or {})
    qsum = dict(report_dict.get("quarantine_summary") or {})
    st = dict(rcpt.get("source_totals") or {})
    dr = dict(rcpt.get("business_date_range") or {})
    gaps = dict(rcpt.get("coverage_and_gaps") or {})
    conf = dict(rcpt.get("business_confirmations") or {})

    status = str(recon.get("status") or ("dry_run" if report_dict.get("dry_run") else "unknown"))
    reconciled = recon.get("reconciled")
    raw_pq = recon.get("pending_quarantined_rows")
    if raw_pq is None:
        raw_pq = qsum.get("quarantined_rows")
    pending_q = int(raw_pq) if raw_pq is not None else 0
    breakdown = dict(rcpt.get("ingestion_breakdown") or {})
    ambiguous_cnt = int(breakdown.get("ambiguous_pending_rows") or 0)
    pending_ret_cnt = int(breakdown.get("pending_return_headers") or 0)
    has_unattributed_pending_ret = bool(gaps.get("has_unattributed_pending_return"))
    missing_ret_dates = list(gaps.get("missing_return_coverage_dates") or [])
    ret_raw = (
        st["control_return_amount_yuan"]
        if "control_return_amount_yuan" in st
        else st.get("control_refund_amount_yuan")
    )
    has_sales_control = st.get("control_sales_amount_yuan") is not None
    has_hdr_control = st.get("control_header_order_amount_yuan") is not None
    source_ok, source_reason = is_source_integrity_ok(rcpt)
    row_count_reconciled = recon.get("row_count_reconciled")
    if row_count_reconciled is None:
        var_val = recon.get("variance_rows")
        row_count_reconciled = (
            (var_val == 0 and pending_q == 0) if var_val is not None else (reconciled is True)
        )

    if report_dict.get("dry_run"):
        verdict = "预检（未写库，不可用于财务签收）"
    elif report_dict.get("contract_status") == "blocked":
        blockers = "; ".join(str(x) for x in (report_dict.get("blocking_errors") or []))
        verdict = f"已阻断（契约门禁拦截，未写库，禁止签收；{blockers or '见阻塞原因'}）"
    elif pending_q > 0 or status in (
        "quarantine_pending",
        "duplicate_batch_skipped_with_pending_quarantine",
    ):
        verdict = (
            f"未核平（含 {pending_q} 行待核挂起未进入正式表；请先解挂回放后再财务终签）"
        )
    elif source_reason == "partial_controls":
        verdict = "未核平（仅部分指标有独立控制数，禁止整批签收）"
    elif source_reason == "skipped_existing":
        verdict = "未核平（有交易行已在其他批次入账，请跨批核对，禁止整批签收）"
    elif source_reason == "report_control_mismatch":
        verdict = f"未核平（报表金额与控制数不符，禁止签收。{st['report_control_check']['note']}）"
    elif source_reason == "control_total_mismatch":
        ctrl_note = (
            (st.get("official_control_check") or {}).get("note")
            if isinstance(st.get("official_control_check"), dict)
            else None
        )
        verdict = f"未核平（{ctrl_note or '官方控制总数核对不一致'}，禁止直接签收）"
    elif source_reason == "source_incomplete":
        if st.get("settlement_grain") and ret_raw is None:
            sales_note = (
                "退前销售已核平" if st.get("verified_metrics", {}).get("sales")
                else "退前销售待核"
            )
            verdict = f"未核平（{sales_note}，退货与净销售待核，禁止整批签收）"
        else:
            verdict = "未核平（来源分页或覆盖完整性异常，禁止直接签收）"
    elif source_reason == "pending_source_items":
        pending_ret_disp = pending_ret_cnt or (1 if has_unattributed_pending_ret else 0)
        verdict = (
            f"未核平（存在歧义待核行 {ambiguous_cnt} 条 / "
            f"待核退单 {pending_ret_disp} 张未确认，禁止直接签收）"
        )
    elif row_count_reconciled is True and source_ok and reconciled is True:
        if not has_sales_control and has_hdr_control:
            verdict = (
                "单头订货已核平（缺商品明细行，已确认销售与净销售待核；"
                "仅供核对订货单头与官方控制总数）"
            )
        elif missing_ret_dates or (has_sales_control and ret_raw is None):
            verdict = (
                "库表行数已核平（缺售后资料，退货与净销售待核；"
                "仅供核对退前销售与官方控制总数）"
            )
        else:
            verdict = "已核平（零差额、零待核挂起、官方控制总数一致，可供财务签收）"
    elif row_count_reconciled is True and source_reason == "source_unverified":
        if not has_sales_control and has_hdr_control:
            verdict = (
                "单头订货行数已核平（来源完整性未证实；缺商品明细行，已确认销售与净销售待核）"
            )
        elif missing_ret_dates or (has_sales_control and ret_raw is None):
            verdict = (
                "库表行数已核平（缺售后资料，来源完整性未证实；退货与净销售待核）"
            )
        else:
            verdict = (
                "行数已核平（来源完整性未证实；零差额、零待核挂起，"
                "须财务对照官方控制总数核验后签收）"
            )
    else:
        verdict = (
            f"未核平（差额 variance_rows={recon.get('variance_rows', '-')}，"
            f"挂起 {pending_q} 行，禁止直接签收）"
        )

    lines: list[str] = [
        "# 财务批次对账签收单",
        "",
        "## 1. 批次与口径信息",
        f"- **连接器 / 厂商**：`{report_dict.get('connector_id', '-')}`"
        f"（{rcpt.get('vendor', '-')}）",
        f"- **已核实账套**：{rcpt.get('account_name') or conf.get('account_name') or 'unverified'}",
        f"- **本机租户 / 批次号**：`{report_dict.get('tenant_id', '-')}` / "
        f"`batch_id={recon.get('batch_id', qsum.get('batch_id', '-'))}`"
        f"（原样复导跳过：`{recon.get('skipped_as_duplicate', False)}`）",
        f"- **契约状态 / 对账状态**：`{report_dict.get('contract_status', '-')}` / "
        f"`{status}`",
        f"- **覆盖业务日期**：{dr.get('min_date') or '-'} .. {dr.get('max_date') or '-'}"
        f"（截数：{rcpt.get('data_cutoff_at') or report_dict.get('generated_at', '-')}）",
        f"- **口径确认记录**：单位 `{conf.get('unit_evidence') or '见连接器确认'}`"
        f"；业务日 `{conf.get('period_rule') or '-'}`；状态 `{conf.get('status_rule') or '-'}`",
        f"- **机器核对结论**：**{verdict}**",
        "",
        "## 2. 实际读取文件与表头清单",
        "| 文件名 | 工作表 / 跳过封面 | 粒度 | 实读行数 | 状态 |",
        "|---|---|---|---:|---|",
    ]
    for fr in rcpt.get("files_read") or []:
        sheet = fr.get("sheet_name") or "-"
        skipped = fr.get("skipped_cover_sheets") or []
        if skipped:
            sheet = f"{sheet}（已跳过：{', '.join(str(x) for x in skipped)}）"
        lines.append(
            f"| {fr.get('file', '-')} | {sheet} | {fr.get('grain', '-')} | "
            f"{fr.get('raw_row_count', '-')} | {fr.get('status', '-')} |"
        )
    if not (rcpt.get("files_read") or []):
        lines.append("| （无文件明细，见 source_totals.rows_per_table） | - | - | - | - |")

    lines.extend(
        [
            "",
            "## 3. 分表入湖与挂起待核明细",
            "| 标准表 | 预期行 | 原始留痕行 | 当前正式入库 | 待核挂起行 | 账表差额 | 未解释差额 |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
    )
    exp_map = dict(recon.get("expected_rows_per_table") or {})
    raw_map = dict(recon.get("raw_rows_per_table") or {})
    loaded_map = dict(recon.get("loaded_rows_per_table") or {})
    q_map = dict(recon.get("quarantined_rows_per_table") or {})
    var_map = dict(recon.get("variance_per_table") or {})
    unexp_map = dict(recon.get("unexplained_variance_per_table") or {})
    all_tables = sorted(set(exp_map) | set(raw_map) | set(loaded_map) | set(q_map) | set(var_map))
    if all_tables:
        for tbl in all_tables:
            lines.append(
                f"| `{tbl}` | {exp_map.get(tbl, '-')} | {raw_map.get(tbl, '-')} | "
                f"{loaded_map.get(tbl, 0)} | {q_map.get(tbl, 0)} | "
                f"{var_map.get(tbl, 0)} | {unexp_map.get(tbl, 0)} |"
            )
    else:
        lines.append("| （预检模式未写库） | - | - | - | - | - | - |")

    sales_display = (
        st["control_sales_amount_yuan"]
        if st.get("control_sales_amount_yuan") is not None
        else (
            "待核（缺商品明细行）"
            if st.get("control_header_order_amount_yuan") is not None
            else "-"
        )
    )
    if ret_raw is not None:
        ret_display = str(ret_raw)
    elif (
        missing_ret_dates
        or pending_ret_cnt > 0
        or has_unattributed_pending_ret
        or has_sales_control
        or any("退单" in str(m) for m in (gaps.get("missing_tables") or []))
    ):
        ret_display = "待核（缺售后资料或存在待核退单）"
    else:
        ret_display = "-"
    hdr_display = (
        st["control_header_order_amount_yuan"]
        if st.get("control_header_order_amount_yuan") is not None
        else "-"
    )
    ctrl_check = st.get("official_control_check")
    if verified := st.get("verified_metrics"):
        grain = "按行" if st["settlement_grain"] == "line" else "按合计"
        checks = " / ".join(
            f"{title}{'已核' if verified[key] else '待核'}"
            for key, title in (("sales", "销售"), ("returns", "退货"), ("net", "净销"))
        )
        lines.append(f"- **本批报表复核**（{grain}结算） {checks}")
    ctrl_check_line = (
        f"；核对：`{ctrl_check.get('status')}`（{ctrl_check.get('note') or '-'}）"
        if isinstance(ctrl_check, dict)
        else ""
    )
    lines.extend(
        [
            "",
            "## 4. 来源控制数与缺口披露",
            f"- **来源完整性状态**：`{st.get('integrity_status', 'unknown')}`"
            + (f"（{st['integrity_note']}）" if st.get("integrity_note") else ""),
            f"- **官方控制总数**：`{st.get('official_control_total')}`{ctrl_check_line}",
            f"- **来源金额汇总**：销售 `{sales_display}` / "
            f"退货 `{ret_display}` / 订货单头 `{hdr_display}`",
            f"- **缺页**：{gaps.get('missing_pages') or []}；**分页核对**："
            f"`{gaps.get('page_count_reconciled')}`（{gaps.get('pagination_note') or '-'}）",
            f"- **缺失报表 / 无权限**：缺失 `{gaps.get('missing_tables') or []}` / "
            f"无权限 `{gaps.get('no_permission_tables') or []}`",
            f"- **缺失业务日**：{gaps.get('missing_dates_in_period') or []}",
            "",
        ]
    )
    if report_dict.get("dry_run"):
        lines.extend(
            [
                "## 5. 财务现场签收确认（预检不可签收）",
                "- 本次仅预检（`dry_run=True`）未写库，**禁止用于财务签收**。",
            ]
        )
    elif (
        report_dict.get("contract_status") == "blocked"
        or source_reason in (
            "control_total_mismatch", "source_incomplete", "report_control_mismatch"
        )
    ):
        lines.extend(
            [
                "## 5. 财务现场签收确认（禁止签收）",
                f"- 本批次已阻断或来源完整性异常"
                f"（当前待核挂起 `pending_quarantined_rows={pending_q}`），"
                "**禁止财务签收**；请先修正来源导出并重新导入。",
            ]
        )
    elif (
        pending_q > 0
        or status in ("quarantine_pending", "duplicate_batch_skipped_with_pending_quarantine")
        or source_reason == "pending_source_items"
    ):
        lines.extend(
            [
                "## 5. 财务现场签收确认（待核暂缓终签）",
                f"- 本批次当前仍有待核挂起 `pending_quarantined_rows={pending_q}` 行"
                "（或存在来源歧义/待核退单），**暂缓财务终签**；"
                "请先解挂回放至挂起清零后再生成终签单。",
                f"- [ ] 已核对当前待核挂起清单（实测 {pending_q} 行），确认暂不计入已确认净销售",
                "- **暂存复核人**：______________　**日期**：____-__-__",
            ]
        )
    elif source_reason == "skipped_existing":
        lines.extend([
            "## 5. 财务现场签收确认（禁止整批签收）",
            "- 请先核对跨批复用的交易行，不能仅按本批新增金额签收。",
        ])
    elif source_reason == "partial_controls":
        lines.extend([
            "## 5. 财务现场签收确认（禁止整批签收）",
            "- 请补齐缺失指标的官方控制数后重新核对。",
        ])
    elif st.get("reconciliation_scope") == "sales_only":
        lines.extend([
            "## 5. 财务现场签收确认（仅限核对退前销售）",
            "- 本次未提供退货表，退货与净销待核，禁止整批签收。",
        ])
    elif row_count_reconciled is not True:
        lines.extend(
            [
                "## 5. 财务现场签收确认（未核平禁止终签）",
                f"- 本批次账表尚未核平（`variance_rows={recon.get('variance_rows', '-')}`，"
                f"`pending_quarantined_rows={pending_q}`），**禁止财务终签**；"
                "请先排查账表差额并核平后再签收。",
            ]
        )
    else:
        lines.extend(
            [
                "## 5. 财务现场签收确认（人工填写）",
                "- [ ] 已对照厂商后台/官方导出核对本期控制总数与营业区间",
                "- [ ] 已确认本批待核挂起已清零（实测 `pending_quarantined_rows=0`），"
                "账表行数已核平",
                "- **财务复核人 / 经办人签字**：______________　**日期**：____-__-__",
            ]
        )
    return "\n".join(lines) + "\n"


def build_package_digest(
    tables: dict[str, list[dict[str, Any]]],
    coverage: list[dict[str, Any]],
    extra_raw_docs: list[tuple[str, dict[str, Any]]],
) -> str:
    payload = {
        "tables": tables,
        "coverage": coverage,
        "extra_raw_docs": extra_raw_docs,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


_DAMAGED_WAREHOUSE_RE = re.compile(r"(残次|破损|退货|报损|次品|隔离|临期|过期|不良)")
_VAN_WAREHOUSE_RE = re.compile(r"(车销|车库|流动|配送车)")
_VIRTUAL_WAREHOUSE_RE = re.compile(r"(虚拟|在途|中转|账面|全仓汇总)")


def classify_warehouse(name: str) -> tuple[str, bool]:
    """统一按仓名识别仓库类型与是否可售，防止残次/退货/隔离/虚拟仓被默认写为可售主仓。"""
    cleaned = (name or "").strip()
    if _DAMAGED_WAREHOUSE_RE.search(cleaned):
        return "damaged", False
    if _VAN_WAREHOUSE_RE.search(cleaned):
        return "van", True
    if _VIRTUAL_WAREHOUSE_RE.search(cleaned):
        return "virtual", False
    return "main", True


def make_warehouse_record(name: str, *, default_type: str | None = None) -> dict[str, Any]:
    """构造标准包 warehouses 行（强制 damaged/virtual 不可售）。"""
    wt, sellable = classify_warehouse(name)
    if wt == "main" and default_type in ("damaged", "virtual", "van"):
        wt = default_type
        sellable = wt == "van"
    return {"name": name, "warehouse_type": wt, "is_sellable": sellable}


def run_vendor_adapter(
    adapter_name: str,
    *,
    source_dir: Path,
    tenant_id: str,
    manifest: ConnectorManifest,
    instance_dir: Path | None = None,
) -> AdapterResult:
    from shangmao.connectors.adapters.lakala import load_lakala_package
    from shangmao.connectors.adapters.qince import load_qince_package
    from shangmao.connectors.adapters.zhoupu import load_zhoupu_package

    if adapter_name == "zhoupu":
        return load_zhoupu_package(
            source_dir, tenant_id=tenant_id, manifest=manifest, instance_dir=instance_dir
        )
    if adapter_name == "qince":
        return load_qince_package(
            source_dir, tenant_id=tenant_id, manifest=manifest, instance_dir=instance_dir
        )
    if adapter_name == "lakala":
        return load_lakala_package(
            source_dir, tenant_id=tenant_id, manifest=manifest, instance_dir=instance_dir
        )
    return AdapterResult(package=None, pre_errors=[f"未登记的连接器适配器: {adapter_name}"])
