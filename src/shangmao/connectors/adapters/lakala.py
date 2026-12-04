"""拉卡拉（云掌柜 B2B 分页 JSON / 离线快照 CSV / 原始 JSONL + 云收银库存出库）标准包适配器。"""

from __future__ import annotations

import codecs
import csv
import json
import re
from collections.abc import Iterator
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from shangmao.connectors.adapters import (
    AdapterResult,
    build_package_digest,
    build_reconciliation_receipt,
    collect_unique_files,
    evaluate_source_integrity,
    extract_page_info_from_files,
    load_json_dict,
    load_tabular_with_meta,
    parse_optional_decimal,
    read_connector_confirmation,
    read_source_auth_status,
)
from shangmao.connectors.manifest import ConnectorManifest
from shangmao.ingest.standard_package import StandardPackage

_POS_STOCK_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("商品名", "总库存"),
    ("商品名称", "总库存"),
    ("商品名", "仓库库存"),
    ("商品名称", "仓库库存"),
)
_POS_OUT_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("出库单号", "出库类型"),
    ("出库单号", "出库数量/重量"),
    ("出库单号", "出库数量"),
)
_SALES_SUMMARY_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("日期", "销售额"),
    ("日期", "净销售额"),
    ("日期", "实收金额"),
    ("日期", "销售金额"),
    ("业务日期", "销售额"),
    ("统计日期", "销售额"),
)
_HANDOVER_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("交接单号", "实发件数"),
    ("交接单号", "来源订单号"),
    ("交接单号", "货号"),
    ("doc_no", "base_qty"),
)
_STD_SALES_CSV_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("order_id", "order_date", "store_name", "quantity", "amount"),
    ("order_id", "order_date", "store_name", "quantity", "net_amount"),
    ("order_id", "business_date", "customer_name", "quantity", "amount"),
)
_STD_INV_CSV_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("sku_code", "warehouse", "quantity"),
    ("sku_id", "warehouse", "quantity"),
    ("sku_name", "warehouse", "quantity"),
)
_STD_STORE_CSV_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("store_id", "store_name"),
    ("customer_code", "store_name"),
)
_STD_PROMO_CSV_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("promotion_id", "name"),
    ("promotion_id", "type"),
)

_SUBTOTAL_LABELS = ("合计", "总计", "小计")
_NUMERIC_TOKEN_RE = re.compile(r"^[+-]?[\d,]+(?:\.\d+)?$")
_FILENAME_DATE_RE = re.compile(r"(20\d{2})[-_]?([01]\d)[-_]?([0-3]\d)")
_REP_SPLIT_RE = re.compile(r"[,，、;/|\s]+")
_DATE_CLEAN_RE = re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})")
_DATE_8DIGIT_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")
_ISO_TS_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.\d+)?(Z|[+-]\d{2}:?\d{2})?$"
)

_CANCELLED_STATUS_TOKENS: frozenset[str] = frozenset(
    {"8", "cancelled", "canceled", "已取消", "作废", "已作废"}
)
_DELETED_STORE_TOKENS: tuple[str, ...] = ("停用", "禁用", "删除", "作废")

_PII_EXACT_KEYS: frozenset[str] = frozenset(
    {
        "contact_name",
        "contact_tel",
        "staff_phone",
        "contact_phone",
        "address",
        "addressname",
        "recipientaddress",
        "recipientname",
        "recipientphone",
        "recipientpostcode",
        "driverphone",
        "drivername",
        "staff1phone",
        "stafftel1",
        "stafftel2",
        "mobile",
        "creatorphonenumber",
        "promotorphone",
        "order_note",
        "customerremark",
        "staffremark",
        "cashreceiptmemo",
        "memo",
        "remark",
        "customerdetails",
        "birthday",
        "sex",
        "businesslicenseno",
        "客户电话",
        "联系电话",
        "手机号",
        "联系人",
        "收货地址",
        "详细地址",
        "门店地址",
        "备注",
    }
)
_PII_SUBSTRINGS: tuple[str, ...] = ("phone", "mobile", "address", "tel", "remark", "memo")
_PII_SAFE_EXCEPTIONS: frozenset[str] = frozenset({"warehouse_area", "area_name", "areaname"})


def _strip_lakala_pii(rec: dict[str, Any]) -> dict[str, Any]:
    """严格剔除拉卡拉导出中的个人隐私字段（手机号、联系人、详细地址、个人备注等）。"""
    out: dict[str, Any] = {}
    for k, v in rec.items():
        kl = str(k).strip().lower()
        if kl in _PII_SAFE_EXCEPTIONS:
            out[k] = v
            continue
        if kl in _PII_EXACT_KEYS or any(sub in kl for sub in _PII_SUBSTRINGS):
            continue
        out[k] = v
    return out


def _cents_to_yuan_str(val: Any) -> str:
    d = val if isinstance(val, Decimal) else Decimal(str(val))
    return f"{(d / Decimal(100)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}"


def _fmt_yuan(val: Decimal) -> str:
    return f"{val.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}"


def _fmt_qty(val: Any) -> str:
    d = val if isinstance(val, Decimal) else Decimal(str(val))
    return str(int(d)) if d == d.to_integral_value() else str(d.normalize())


def _round_cents(val: Decimal) -> int:
    return int(val.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _normalize_lakala_date(raw: Any) -> str | None:
    """将常见日期格式（含 8 位 YYYYMMDD）规整为 YYYY-MM-DD；'0' 与非法日期返回 None。"""
    if raw is None or isinstance(raw, bool):
        return None
    s = str(raw).strip()
    if not s or s.lower() in ("0", "0.0", "00000000", "0000-00-00", "none", "null", "-", "—"):
        return None
    if re.fullmatch(r"\d{8}\.0+", s):
        s = s.split(".", 1)[0]
    m8 = _DATE_8DIGIT_RE.match(s)
    if m8:
        cand = f"{m8.group(1)}-{m8.group(2)}-{m8.group(3)}"
    else:
        head = s.split("T", 1)[0].split(" ", 1)[0]
        m = _DATE_CLEAN_RE.match(head)
        if not m:
            return None
        cand = f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    try:
        dt = datetime.strptime(cand, "%Y-%m-%d")
    except ValueError:
        return None
    if dt.year < 1990 or dt.year > 2100:
        return None
    return cand


def _normalize_posted_at(raw: Any, fallback_date: str) -> str:
    s = str(raw or "").strip()
    if s:
        m = _ISO_TS_RE.match(s)
        if m:
            d_ok = _normalize_lakala_date(m.group(1))
            if d_ok:
                tz = m.group(3) or "+08:00"
                return f"{d_ok}T{m.group(2)}{tz}"
    return f"{fallback_date}T12:00:00+08:00"


def _parse_expiration_days(raw: Any) -> int | None:
    """解析保质期天数（仅接受 1~3650 天的合理正整数，防 0/异常值污染效期）。"""
    dec, bad = parse_optional_decimal(raw)
    if bad or dec is None or dec <= Decimal(0):
        return None
    days = int(dec.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if days < 1 or days > 3650:
        return None
    return days


def _add_days_to_iso_date(iso_date: str, days: int) -> str | None:
    try:
        return (date.fromisoformat(iso_date) + timedelta(days=days)).isoformat()
    except ValueError:
        return None


def _extract_date_from_filename(path: Path) -> str | None:
    m = _FILENAME_DATE_RE.search(path.name)
    if not m:
        return None
    return _normalize_lakala_date(f"{m.group(1)}-{m.group(2)}-{m.group(3)}")


def _exact_trade_fields(
    qty: Decimal,
    total_yuan: Decimal,
    unit: str,
    *,
    fallback_prefix: str = "整行",
) -> tuple[str, str, str]:
    """确保 trade_qty * round_cents(trade_unit_price) 精确等于行总金额（0 分误差）。"""
    total_cents = _round_cents(total_yuan * Decimal(100))
    if qty > Decimal(0):
        unit_yuan = (total_yuan / qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        unit_cents = _round_cents(unit_yuan * Decimal(100))
        if qty * Decimal(unit_cents) == Decimal(total_cents):
            return unit, _fmt_qty(qty), f"{unit_yuan:.2f}"
    return f"{fallback_prefix}({unit})", "1", _cents_to_yuan_str(total_cents)


def _is_cancelled_order(order_status: Any, canceled_time: Any = None) -> bool:
    st = str(order_status or "").strip().lower()
    if st in _CANCELLED_STATUS_TOKENS:
        return True
    ct = str(canceled_time or "").strip()
    return bool(ct and ct.lower() not in ("none", "null", "0"))


def _is_deleted_store(status: Any, is_deleted: Any = False) -> bool:
    if isinstance(is_deleted, bool) and is_deleted:
        return True
    if str(is_deleted or "").strip().lower() in ("true", "1", "yes"):
        return True
    st = str(status or "").strip()
    return any(tok in st for tok in _DELETED_STORE_TOKENS)


def _is_csv_subtotal_row(values: list[str]) -> bool:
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


def _detect_csv_encoding_and_delimiter(path: Path) -> tuple[str, str]:
    chunk_size = 65536
    with path.open("rb") as fb:
        sample_bytes = fb.read(chunk_size)
        is_eof = len(fb.read(1)) == 0
    encoding = "utf-8-sig"
    for enc in ("utf-8-sig", "gb18030"):
        try:
            # 固定块末尾可能恰好切在多字节中文字符中间，非文件尾时以 final=False 避免误判
            decoded = codecs.getincrementaldecoder(enc)().decode(sample_bytes, final=is_eof)
            encoding = enc
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ValueError(f"{path.name} 无法按 UTF-8 或 GB18030 解码")
    sniff_sample = decoded[:8192]
    try:
        delimiter = csv.Sniffer().sniff(sniff_sample, delimiters=",;\t|").delimiter
    except csv.Error:
        delimiter = ","
    return encoding, delimiter


def _open_csv_stream_with_meta(
    path: Path,
    *,
    expected_header_sets: tuple[tuple[str, ...], ...],
    file_role: str,
    grain: str,
    key_columns: list[str],
    max_header_scan_rows: int = 12,
) -> tuple[dict[str, Any], Iterator[dict[str, str]] | None, str | None]:
    """流式扫描并校验 CSV 表头（支持百兆大文件 O(1) 内存读取），返回 (meta, iterator, error)。"""
    try:
        encoding, delimiter = _detect_csv_encoding_and_delimiter(path)
    except ValueError as exc:
        meta = {
            "file": path.name,
            "sheet_name": None,
            "header_row_index": None,
            "headers": [],
            "grain": grain,
            "key_columns": key_columns,
            "raw_row_count": 0,
            "skipped_cover_sheets": [],
            "status": "error",
        }
        return meta, None, str(exc)

    matched_idx: int | None = None
    cleaned_header: list[str] = []
    first_nonempty: list[str] = []
    try:
        with path.open("r", encoding=encoding, newline="") as fh:
            reader = csv.reader(fh, delimiter=delimiter)
            for idx, row in enumerate(reader):
                if idx >= max_header_scan_rows:
                    break
                cand = [str(c).strip() for c in row]
                cset = {c for c in cand if c}
                if not cset:
                    continue
                if not first_nonempty:
                    first_nonempty = [c for c in cand if c]
                if any(all(req in cset for req in req_set) for req_set in expected_header_sets):
                    matched_idx = idx
                    cleaned_header = cand
                    break
    except UnicodeDecodeError:
        err = f"{path.name} 存在无法按 {encoding} 解码的字节"
        meta = {
            "file": path.name,
            "sheet_name": None,
            "header_row_index": None,
            "headers": [],
            "grain": grain,
            "key_columns": key_columns,
            "raw_row_count": 0,
            "skipped_cover_sheets": [],
            "status": "error",
        }
        return meta, None, err

    if matched_idx is None:
        req_desc = " 或 ".join("(" + "+".join(s) + ")" for s in expected_header_sets)
        err = (
            f"{file_role} {path.name} 未找到有效表头（需包含 {req_desc}；"
            f"首行表头为 {first_nonempty[:10]}）"
        )
        meta = {
            "file": path.name,
            "sheet_name": None,
            "header_row_index": None,
            "headers": first_nonempty,
            "grain": grain,
            "key_columns": key_columns,
            "raw_row_count": 0,
            "skipped_cover_sheets": [],
            "status": "invalid_header",
        }
        return meta, None, err

    meta = {
        "file": path.name,
        "sheet_name": None,
        "header_row_index": matched_idx + 1,
        "headers": [h for h in cleaned_header if h],
        "grain": grain,
        "key_columns": key_columns,
        "raw_row_count": 0,
        "skipped_cover_sheets": [],
        "status": "ok",
    }

    def _gen() -> Iterator[dict[str, str]]:
        count = 0
        with path.open("r", encoding=encoding, newline="") as fh:
            reader = csv.reader(fh, delimiter=delimiter)
            for _ in range(matched_idx + 1):
                next(reader, None)
            for raw in reader:
                if not any(str(v).strip() for v in raw):
                    continue
                if _is_csv_subtotal_row(raw):
                    continue
                count += 1
                yield {
                    cleaned_header[i]: str(raw[i]).strip() if i < len(raw) else ""
                    for i in range(len(cleaned_header))
                    if cleaned_header[i]
                }
        meta["raw_row_count"] = count
        if count == 0:
            meta["status"] = "zero_rows_filtered"

    return meta, _gen(), None


def _iter_jsonl_dicts(path: Path) -> Iterator[tuple[int, dict[str, Any]]]:
    with path.open("r", encoding="utf-8-sig") as fh:
        for lineno, raw in enumerate(fh, 1):
            s = raw.strip()
            if not s:
                continue
            obj = json.loads(s)
            if not isinstance(obj, dict):
                raise ValueError(f"{path.name} 第 {lineno} 行不是 JSON 对象")
            yield lineno, obj


def _parse_conv_factor(raw: Any) -> Decimal:
    dec, bad = parse_optional_decimal(raw)
    if bad or dec is None or dec <= Decimal(0):
        return Decimal(1)
    return dec


def _split_reps(raw: Any) -> list[str]:
    s = str(raw or "").strip()
    if not s:
        return []
    out: list[str] = []
    for tok in _REP_SPLIT_RE.split(s):
        t = tok.strip()
        if t and t not in ("无", "-", "—", "none", "null"):
            out.append(t)
    return out


def load_lakala_package(
    source_dir: Path,
    *,
    tenant_id: str,
    manifest: ConnectorManifest,
    instance_dir: Path | None = None,
) -> AdapterResult:
    auth_ok, diagnostics, pre_errors, source_meta = read_source_auth_status(source_dir)
    confirm_meta = read_connector_confirmation(instance_dir, manifest.connector_id)
    account_name = (
        str(source_meta.get("account") or confirm_meta.get("account_name") or "").strip() or None
    )
    if not auth_ok:
        return AdapterResult(package=None, pre_errors=pre_errors, source_diagnostics=diagnostics)

    if not source_dir.is_dir():
        return AdapterResult(
            package=None,
            pre_errors=[f"来源目录不存在: {source_dir}"],
            source_diagnostics=[
                {"source": str(source_dir), "status": "missing_table", "detail": "导出目录不存在"}
            ],
        )

    # 1) 经典云掌柜 B2B 分页 JSON + 交接单 + 云收银渠道文件
    b2b_order_files = collect_unique_files(source_dir, ("*订单查询*.json", "*order*list*.json"))
    handover_files = collect_unique_files(source_dir, ("*交接单*.csv", "*交接单*.xlsx"))
    pos_stock_files = collect_unique_files(
        source_dir,
        ("*商品列表*.csv", "*商品列表*.xlsx", "*商品库存*.csv", "*商品库存*.xlsx"),
    )
    pos_out_files = collect_unique_files(source_dir, ("*出库明细*.csv", "*出库明细*.xlsx"))
    sales_summary_files = collect_unique_files(
        source_dir,
        (
            "*sales_summary*.csv",
            "*sales_summary*.xlsx",
            "*sales_summary*.json",
            "*销售汇总*.csv",
            "*销售汇总*.xlsx",
            "*销售综合*.csv",
        ),
    )

    # 2) 拉卡拉标准化离线快照 CSV（与云收银/汇总/交接单严格互斥）
    reserved_paths = {
        p.resolve()
        for p in (*sales_summary_files, *pos_stock_files, *pos_out_files, *handover_files)
    }
    std_sales_csv_files = [
        p
        for p in collect_unique_files(
            source_dir, ("sales.csv", "sales_*.csv", "*_sales.csv", "*sales_detail*.csv")
        )
        if p.resolve() not in reserved_paths and "summary" not in p.name.lower()
    ]
    std_inv_csv_files = [
        p
        for p in collect_unique_files(
            source_dir, ("inventory.csv", "inventory_*.csv", "*_inventory.csv")
        )
        if p.resolve() not in reserved_paths
    ]
    std_store_csv_files = [
        p
        for p in collect_unique_files(source_dir, ("stores.csv", "stores_*.csv", "*_stores.csv"))
        if p.resolve() not in reserved_paths
    ]
    std_promo_csv_files = [
        p
        for p in collect_unique_files(
            source_dir, ("promotions.csv", "promotions_*.csv", "*_promotions.csv")
        )
        if p.resolve() not in reserved_paths
    ]

    # 3) 拉卡拉原始 JSONL 归档
    jsonl_sales_files = collect_unique_files(
        source_dir, ("*sales_orders*.jsonl", "*sales_order*.jsonl")
    )
    jsonl_inv_files = collect_unique_files(source_dir, ("*inventory*.jsonl",))
    jsonl_store_files = collect_unique_files(source_dir, ("*stores*.jsonl", "*store*.jsonl"))
    jsonl_promo_files = collect_unique_files(
        source_dir, ("*promotions*.jsonl", "*promotion*.jsonl")
    )

    extra_raw_docs: list[tuple[str, dict[str, Any]]] = []
    files_read_meta: list[dict[str, Any]] = []
    warnings: list[str] = []
    pos_dates: set[str] = set()

    # 云收银（b2c-merchant-admin）通道诊断与记录保留
    pos_stock_cnt = 0
    pos_out_cnt = 0
    sum_cnt = 0
    for psf in pos_stock_files:
        res = load_tabular_with_meta(
            psf, expected_header_sets=_POS_STOCK_HEADER_SETS, file_role="云收银商品库存列表"
        )
        files_read_meta.append(
            {
                "file": res.file,
                "sheet_name": res.sheet_name,
                "header_row_index": res.header_row_index,
                "headers": res.headers,
                "grain": "pos_inventory_snapshot",
                "key_columns": ["商品名", "条码", "总库存", "仓库库存"],
                "raw_row_count": res.raw_row_count,
                "skipped_cover_sheets": res.skipped_sheets,
                "status": res.status,
            }
        )
        if res.blocking_error:
            diagnostics.append(
                {
                    "source": f"云收银商品列表({psf.name})",
                    "status": res.status,
                    "detail": res.blocking_error,
                }
            )
            return AdapterResult(
                package=None, pre_errors=[res.blocking_error], source_diagnostics=diagnostics
            )
        for sr in res.records:
            extra_raw_docs.append(("lakala_pos_product_stock", _strip_lakala_pii(dict(sr))))
            pos_stock_cnt += 1
        diagnostics.append(
            {
                "source": "云收银商户后台-商品库存列表",
                "status": "ok" if res.records else "zero_rows_filtered",
                "detail": f"读取 {len(res.records)} 行商品库存（需与 B2B 权限定界区分）",
            }
        )
    for pof in pos_out_files:
        res = load_tabular_with_meta(
            pof, expected_header_sets=_POS_OUT_HEADER_SETS, file_role="云收银仓储出库明细"
        )
        files_read_meta.append(
            {
                "file": res.file,
                "sheet_name": res.sheet_name,
                "header_row_index": res.header_row_index,
                "headers": res.headers,
                "grain": "pos_outbound",
                "key_columns": ["出库单号", "创建时间", "出库数量/重量"],
                "raw_row_count": res.raw_row_count,
                "skipped_cover_sheets": res.skipped_sheets,
                "status": res.status,
            }
        )
        if res.blocking_error:
            diagnostics.append(
                {
                    "source": f"云收银出库明细({pof.name})",
                    "status": res.status,
                    "detail": res.blocking_error,
                }
            )
            return AdapterResult(
                package=None, pre_errors=[res.blocking_error], source_diagnostics=diagnostics
            )
        for o_row in res.records:
            extra_raw_docs.append(("lakala_pos_outbound", _strip_lakala_pii(dict(o_row))))
            pos_out_cnt += 1
            od = _normalize_lakala_date(o_row.get("创建时间") or o_row.get("出库时间"))
            if od:
                pos_dates.add(od)
        diagnostics.append(
            {
                "source": "云收银商户后台-仓储出库明细",
                "status": "ok" if res.records else "zero_rows_filtered",
                "detail": (
                    f"读取 {len(res.records)} 行出库明细"
                    if res.records
                    else "当前筛选条件返回 0 行出库明细"
                ),
            }
        )
    for ssf in sales_summary_files:
        if ssf.suffix.lower() in (".csv", ".xlsx"):
            res = load_tabular_with_meta(
                ssf, expected_header_sets=_SALES_SUMMARY_HEADER_SETS, file_role="拉卡拉官方销售汇总"
            )
            files_read_meta.append(
                {
                    "file": res.file,
                    "sheet_name": res.sheet_name,
                    "header_row_index": res.header_row_index,
                    "headers": res.headers,
                    "grain": "official_sales_summary",
                    "key_columns": ["日期", "销售额", "退款金额", "净销售额"],
                    "raw_row_count": res.raw_row_count,
                    "skipped_cover_sheets": res.skipped_sheets,
                    "status": res.status,
                }
            )
            if res.blocking_error:
                diagnostics.append(
                    {
                        "source": f"官方销售汇总({ssf.name})",
                        "status": res.status,
                        "detail": res.blocking_error,
                    }
                )
                return AdapterResult(
                    package=None, pre_errors=[res.blocking_error], source_diagnostics=diagnostics
                )
            sum_rows: list[dict[str, Any]] = list(res.records)
        else:
            sdata, serr = load_json_dict(ssf, file_role="拉卡拉官方销售汇总")
            if serr or sdata is None:
                err_msg = serr or f"拉卡拉官方销售汇总 {ssf.name} JSON 解析失败"
                diagnostics.append(
                    {"source": f"官方销售汇总({ssf.name})", "status": "error", "detail": err_msg}
                )
                return AdapterResult(
                    package=None, pre_errors=[err_msg], source_diagnostics=diagnostics
                )
            raw_srows = sdata.get("records")
            if raw_srows is not None and not isinstance(raw_srows, list):
                err_msg = f"拉卡拉官方销售汇总 {ssf.name} records 字段必须为数组"
                diagnostics.append(
                    {"source": f"官方销售汇总({ssf.name})", "status": "error", "detail": err_msg}
                )
                return AdapterResult(
                    package=None, pre_errors=[err_msg], source_diagnostics=diagnostics
                )
            sum_rows = [dict(r) for r in (raw_srows or []) if isinstance(r, dict)]
            files_read_meta.append(
                {
                    "file": ssf.name,
                    "sheet_name": None,
                    "headers": sorted({k for r in sum_rows[:5] for k in r}),
                    "grain": "official_sales_summary",
                    "key_columns": ["日期", "净销售额"],
                    "raw_row_count": len(sum_rows),
                    "status": "ok" if sum_rows else "zero_rows_filtered",
                }
            )
        for sr in sum_rows:
            extra_raw_docs.append(("lakala_sales_summary", _strip_lakala_pii(dict(sr))))
            sum_cnt += 1
            sd = _normalize_lakala_date(sr.get("日期") or sr.get("业务日期"))
            if sd:
                pos_dates.add(sd)
        diagnostics.append(
            {
                "source": "拉卡拉官方销售汇总（对账基准）",
                "status": "ok" if sum_rows else "zero_rows_filtered",
                "detail": f"读取 {len(sum_rows)} 条官方销售汇总记录（仅作同期对账基准）",
            }
        )

    cutoff_at = datetime.now(timezone.utc).isoformat()
    official_ctrl = source_meta.get("official_control_total")

    has_sales_source = bool(b2b_order_files or std_sales_csv_files or jsonl_sales_files)
    has_inv_source = bool(std_inv_csv_files or jsonl_inv_files)
    has_store_source = bool(std_store_csv_files or jsonl_store_files)
    has_promo_source = bool(std_promo_csv_files or jsonl_promo_files)
    has_structured_source = bool(
        has_sales_source or has_inv_source or has_store_source or has_promo_source
    )

    # 仅含云收银 POS 文件且无任何 B2B/CSV/JSONL 业务文件时保持原权限定界路径
    if not has_structured_source:
        diagnostics.append(
            {
                "source": "云掌柜 B2B-销售订单/退款",
                "status": "missing_table",
                "detail": (
                    "未发现 B2B 订单导出（若仅使用云收银商品库存/出库与销售汇总，已按现有范围接入）"
                ),
            }
        )
        if not extra_raw_docs:
            return AdapterResult(
                package=None,
                pre_errors=[
                    "未发现拉卡拉 B2B 订单、标准化 CSV/JSONL 快照或云收银导出文件"
                    "（请先检查导出目录或核准云掌柜 B2B / 云收银权限）"
                ],
                source_diagnostics=diagnostics,
            )
        pos_eval = evaluate_source_integrity(
            page_info={
                "page_count_reconciled": "unavailable",
                "missing_pages": [],
                "excess_record_count": 0,
            },
            official_ctrl=official_ctrl,
            computed_sales_yuan=None,
            computed_return_yuan=None,
        )
        digest = build_package_digest({}, [], extra_raw_docs)
        disclosure = [
            (
                "权限定界：当前仅提供云收银商户后台导出（商品库存/仓储出库明细）"
                "及可选官方销售汇总，已在该范围内入库留痕。"
            ),
            (
                "未接云掌柜 B2B 订单/退款/交接单（如实际有开通需单独核权与导出），"
                "逐单原单、B2B 履约达成率与净销售暂不启用，绝不虚构仓库或订单行。"
            ),
        ]
        receipt = build_reconciliation_receipt(
            source_dir=source_dir,
            vendor="拉卡拉",
            connector_id=manifest.connector_id,
            tenant_id=tenant_id,
            account_name=account_name,
            files_read=files_read_meta,
            business_dates=sorted(pos_dates),
            cutoff_at=cutoff_at,
            source_totals={
                "unique_headers": 0,
                "control_sales_amount_yuan": None,
                "control_refund_amount_yuan": None,
                "pos_stock_rows": pos_stock_cnt,
                "pos_outbound_rows": pos_out_cnt,
                "sales_summary_rows": sum_cnt,
                "official_control_total": official_ctrl,
                "official_control_check": pos_eval["official_control_check"],
                "integrity_status": pos_eval["integrity_status"],
                "integrity_note": pos_eval["integrity_note"],
                "source_integrity_ok": pos_eval["source_integrity_ok"],
                "source_mode": "pos_only",
            },
            ingestion_breakdown={
                "pos_stock_rows": pos_stock_cnt,
                "pos_outbound_rows": pos_out_cnt,
                "sales_summary_rows": sum_cnt,
            },
            coverage_and_gaps={
                "missing_tables": ["云掌柜 B2B 订单与交接单"],
                "no_permission_tables": [
                    d["source"] for d in diagnostics if d.get("status") == "no_permission"
                ],
            },
            business_confirmations=confirm_meta,
        )
        if pos_eval["official_control_check"]["status"] == "mismatch":
            msg = str(pos_eval["official_control_check"]["note"])
            diagnostics.append(
                {"source": "官方控制总数核对", "status": "count_mismatch", "detail": msg}
            )
            return AdapterResult(
                package=None,
                pre_errors=[msg],
                source_diagnostics=diagnostics,
                reconciliation_receipt=receipt,
            )
        pkg = StandardPackage(
            tenant_id=tenant_id,
            batch_hash=digest,
            data_cutoff_at=cutoff_at,
            exporter_name=manifest.connector_id,
            tables={},
            source_system=manifest.system_code,
            coverage=[],
            extra_raw_docs=extra_raw_docs,
        )
        return AdapterResult(
            package=pkg,
            source_diagnostics=diagnostics,
            capability_disclosure=disclosure,
            reconciliation_receipt=receipt,
        )

    # 核心标准表构建容器
    customers: dict[str, dict[str, Any]] = {}
    products: dict[str, dict[str, Any]] = {}
    warehouses: dict[str, dict[str, Any]] = {}
    sales_orders: dict[str, dict[str, Any]] = {}
    sales_order_lines: list[dict[str, Any]] = []
    returns_hdr: dict[str, dict[str, Any]] = {}
    return_lines: list[dict[str, Any]] = []
    deliveries_hdr: dict[str, dict[str, Any]] = {}
    delivery_lines: list[dict[str, Any]] = []
    inventory_snapshots: list[dict[str, Any]] = []
    assignments: list[dict[str, Any]] = []

    store_area_map: dict[str, str] = {}
    rep_links_from_stores: list[tuple[str, str]] = []
    sales_sku_cost_acc: dict[str, tuple[Decimal, Decimal]] = {}
    inv_sku_val_qty: dict[str, tuple[Decimal, Decimal]] = {}

    seen_order_sigs: dict[str, tuple[Any, ...]] = {}
    seen_item_sigs: dict[tuple[str, str, str], tuple[Any, ...]] = {}
    dup_order_conflicts: list[str] = []
    dedup_pages = 0
    order_dates: set[str] = set()
    inv_dates: set[str] = set()
    cross_period_adjustments: list[dict[str, Any]] = []
    b2b_json_payloads: dict[str, dict[str, Any]] = {}

    control_sales_cents = 0
    control_sales_valid = True
    control_refund_cents = 0
    control_refund_valid = True
    missing_price_or_qty_rows = 0
    missing_price_or_qty_details: list[str] = []
    malformed_refund_rows = 0
    malformed_refund_details: list[str] = []
    sales_cost_rows_loaded = 0
    cancelled_order_ids: set[str] = set()
    cancelled_order_lines = 0
    promo_rows_loaded = 0
    raw_inv_lot_rows = 0
    inv_expiry_parsed_lots = 0
    inv_expiry_zero_or_invalid = 0
    inv_expiry_recomputed_lots = 0
    inv_expired_dead_lots = 0
    inv_expired_dead_qty = Decimal(0)
    inv_expired_dead_value_yuan = Decimal(0)

    # =========================================================================
    # A. 门店档案与专属业务员（优先标准化 stores*.csv，其次 stores_*.jsonl；严格脱敏）
    # =========================================================================
    active_store_files: list[Path] = []
    store_mode = "none"
    if std_store_csv_files:
        active_store_files = std_store_csv_files
        store_mode = "csv"
        if jsonl_store_files:
            diagnostics.append(
                {
                    "source": "拉卡拉门店档案去重",
                    "status": "ok",
                    "detail": "已优先读取标准化 stores.csv，自动跳过同目录 stores JSONL 以防重复",
                }
            )
    elif jsonl_store_files:
        active_store_files = jsonl_store_files
        store_mode = "jsonl"

    stores_loaded_cnt = 0
    if store_mode == "csv":
        for sf in active_store_files:
            s_meta, s_iter, s_err = _open_csv_stream_with_meta(
                sf,
                expected_header_sets=_STD_STORE_CSV_HEADER_SETS,
                file_role="拉卡拉门店档案",
                grain="customer_master",
                key_columns=["store_id", "store_name", "area", "salesperson", "status"],
            )
            files_read_meta.append(s_meta)
            if s_err or s_iter is None:
                err_msg = s_err or f"拉卡拉门店档案 {sf.name} 读取失败"
                diagnostics.append(
                    {
                        "source": f"门店档案({sf.name})",
                        "status": s_meta["status"],
                        "detail": err_msg,
                    }
                )
                return AdapterResult(
                    package=None, pre_errors=[err_msg], source_diagnostics=diagnostics
                )
            for srec in s_iter:
                if _is_deleted_store(srec.get("status")):
                    continue
                s_name = (srec.get("store_name") or "").strip()
                if not s_name:
                    continue
                s_code = (srec.get("store_id") or srec.get("customer_code") or s_name).strip()
                customers.setdefault(
                    s_name,
                    {"external_code": s_code, "name": s_name, "customer_role": "terminal"},
                )
                stores_loaded_cnt += 1
                s_area = (srec.get("area") or "").strip()
                if s_area and s_name not in store_area_map:
                    store_area_map[s_name] = s_area
                for rep in _split_reps(srec.get("salesperson")):
                    rep_links_from_stores.append((s_name, rep))
    elif store_mode == "jsonl":
        for sf in active_store_files:
            row_cnt = 0
            try:
                for _, srec in _iter_jsonl_dicts(sf):
                    row_cnt += 1
                    if _is_deleted_store(srec.get("status"), srec.get("isDeleted")):
                        continue
                    s_name = str(srec.get("name") or "").strip()
                    if not s_name:
                        continue
                    s_code = str(srec.get("id") or srec.get("code") or s_name).strip()
                    customers.setdefault(
                        s_name,
                        {"external_code": s_code, "name": s_name, "customer_role": "terminal"},
                    )
                    stores_loaded_cnt += 1
                    s_area = str(srec.get("areaName") or srec.get("blockName") or "").strip()
                    if s_area and s_name not in store_area_map:
                        store_area_map[s_name] = s_area
                    for field_key in ("staffName1", "staffName2"):
                        for rep in _split_reps(srec.get(field_key)):
                            rep_links_from_stores.append((s_name, rep))
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                err_msg = f"拉卡拉门店 JSONL {sf.name} 解析失败: {exc}"
                diagnostics.append(
                    {"source": f"门店档案({sf.name})", "status": "error", "detail": err_msg}
                )
                return AdapterResult(
                    package=None, pre_errors=[err_msg], source_diagnostics=diagnostics
                )
            files_read_meta.append(
                {
                    "file": sf.name,
                    "sheet_name": None,
                    "headers": ["id", "code", "name", "areaName", "staffName1", "status"],
                    "grain": "customer_master_jsonl",
                    "key_columns": ["id", "name", "areaName", "staffName1"],
                    "raw_row_count": row_cnt,
                    "status": "ok" if row_cnt else "zero_rows_filtered",
                }
            )

    if stores_loaded_cnt > 0:
        diagnostics.append(
            {
                "source": "拉卡拉门店档案（已脱敏）",
                "status": "ok",
                "detail": (
                    f"读取 {stores_loaded_cnt} 条有效门店记录（归并 {len(customers)} 家唯一门店，"
                    "已自动剥离手机号/地址/备注等个人隐私列）"
                ),
            }
        )

    # =========================================================================
    # B. 销售订单与内嵌退款（优先级：B2B 分页 JSON > 标准化 sales*.csv > 原始 JSONL）
    # =========================================================================
    sales_mode = "none"
    if b2b_order_files:
        sales_mode = "b2b_paged_json"
        if std_sales_csv_files or jsonl_sales_files:
            diagnostics.append(
                {
                    "source": "拉卡拉销售通道去重",
                    "status": "ok",
                    "detail": (
                        "已优先读取云掌柜 B2B 分页订单 JSON，跳过同目录 CSV/JSONL 以防重复入账"
                    ),
                }
            )
    elif std_sales_csv_files:
        sales_mode = "standardized_csv"
        if jsonl_sales_files:
            diagnostics.append(
                {
                    "source": "拉卡拉销售通道去重",
                    "status": "ok",
                    "detail": (
                        "已优先读取标准化 sales.csv，自动跳过同目录 sales_orders JSONL 以防重复入账"
                    ),
                }
            )
    elif jsonl_sales_files:
        sales_mode = "raw_jsonl"

    if sales_mode == "b2b_paged_json":
        for jf in b2b_order_files:
            payload, jerr = load_json_dict(jf, file_role="云掌柜 B2B 订单查询")
            if jerr or payload is None:
                err_msg = jerr or f"云掌柜 B2B 订单查询 {jf.name} JSON 解析失败"
                diagnostics.append(
                    {
                        "source": f"云掌柜 B2B-销售订单({jf.name})",
                        "status": "error",
                        "detail": err_msg,
                    }
                )
                return AdapterResult(
                    package=None, pre_errors=[err_msg], source_diagnostics=diagnostics
                )
            raw_orders = payload.get("orders")
            if raw_orders is not None and not isinstance(raw_orders, list):
                err_msg = f"云掌柜 B2B 订单查询 {jf.name} orders 字段必须为数组"
                diagnostics.append(
                    {
                        "source": f"云掌柜 B2B-销售订单({jf.name})",
                        "status": "error",
                        "detail": err_msg,
                    }
                )
                return AdapterResult(
                    package=None, pre_errors=[err_msg], source_diagnostics=diagnostics
                )
            b2b_json_payloads[jf.name] = payload
            orders_raw = [dict(o) for o in (raw_orders or []) if isinstance(o, dict)]
            files_read_meta.append(
                {
                    "file": jf.name,
                    "sheet_name": None,
                    "headers": [
                        "shopId",
                        "dataNumber",
                        "salesOrderItems",
                        "actualUnitPrice",
                        "refundAmount",
                    ],
                    "grain": "b2b_sales_order_and_items",
                    "key_columns": ["shopId", "dataNumber", "item.id"],
                    "raw_row_count": len(orders_raw),
                    "page": payload.get("page") or payload.get("pageNo"),
                    "total_pages": payload.get("total_pages") or payload.get("totalPages"),
                    "status": "ok" if orders_raw else "zero_rows_filtered",
                }
            )
            for order in orders_raw:
                shop_id = str(order.get("shopId") or "")
                doc_no = str(order.get("dataNumber") or "").strip()
                if not doc_no:
                    continue
                ctime = str(order.get("creationTime") or "")
                bdate = _normalize_lakala_date(ctime) or ctime[:10]
                if _is_cancelled_order(order.get("orderStatus"), order.get("canceledTime")):
                    cancelled_order_ids.add(doc_no)
                    raw_citems = [
                        it for it in (order.get("salesOrderItems") or []) if isinstance(it, dict)
                    ]
                    cancelled_order_lines += max(1, len(raw_citems))
                    extra_raw_docs.append(
                        (
                            "lakala_cancelled_order",
                            {
                                "doc_no": doc_no,
                                "business_date": bdate,
                                "order_status": str(order.get("orderStatus") or ""),
                                "line_count": len(raw_citems),
                            },
                        )
                    )
                    continue
                posted_at = _normalize_posted_at(ctime, bdate)
                cust_id = str(order.get("customerId") or doc_no)
                cust_name = str(order.get("customerName") or cust_id)
                raw_items = [
                    dict(it) for it in (order.get("salesOrderItems") or []) if isinstance(it, dict)
                ]
                items_sig = tuple(
                    (
                        str(it.get("id") or f"{doc_no}-{i}"),
                        str(it.get("skuCode") or "").strip(),
                        str(it.get("quantity")),
                        str(it.get("actualUnitPrice")),
                        str(it.get("refundedQuantity")),
                        str(it.get("refundAmount")),
                    )
                    for i, it in enumerate(raw_items, 1)
                )
                order_sig = (
                    shop_id,
                    bdate,
                    cust_name,
                    str(order.get("actualTotalPrice")),
                    items_sig,
                )
                if doc_no in seen_order_sigs:
                    if seen_order_sigs[doc_no] != order_sig:
                        dup_order_conflicts.append(doc_no)
                    else:
                        dedup_pages += 1
                    continue
                seen_order_sigs[doc_no] = order_sig

                order_dates.add(bdate)
                customers.setdefault(
                    cust_name,
                    {"external_code": cust_id, "name": cust_name, "customer_role": "terminal"},
                )
                o_route = (
                    str(order.get("areaName") or order.get("blockName") or "").strip()
                    or store_area_map.get(cust_name)
                    or None
                )
                so_hdr: dict[str, Any] = {
                    "doc_no": doc_no,
                    "business_date": bdate,
                    "posted_at": posted_at,
                    "customer_name": cust_name,
                    "shopId": shop_id,
                    "orderExternalId": str(order.get("id") or ""),
                    "actualTotalPrice_cents": (
                        str(order.get("actualTotalPrice"))
                        if order.get("actualTotalPrice") is not None
                        else ""
                    ),
                }
                if o_route:
                    so_hdr["route_name"] = o_route
                staff_ref = str(order.get("staff1Name") or "").strip()
                if staff_ref:
                    so_hdr["salesman_ref"] = staff_ref
                sales_orders[doc_no] = so_hdr

                for idx, item in enumerate(raw_items, 1):
                    item_id = str(item.get("id") or f"{doc_no}-{idx}")
                    sku = str(item.get("skuCode") or "").strip()
                    sku_name = str(item.get("skuName") or sku)
                    unit = str(item.get("salesUnit") or "件")
                    conv_dec = _parse_conv_factor(item.get("unitChangeRatio"))
                    base_unit = (
                        str(item.get("mainUnit") or "最小单位").strip()
                        if conv_dec > Decimal(1)
                        else unit
                    )
                    qty_dec, qty_bad = parse_optional_decimal(item.get("quantity"))
                    price_cents_dec, price_bad = parse_optional_decimal(item.get("actualUnitPrice"))
                    ikey = (shop_id, doc_no, item_id)
                    isig = (
                        sku,
                        str(qty_dec),
                        str(price_cents_dec),
                        str(item.get("refundedQuantity")),
                        str(item.get("refundAmount")),
                    )
                    if ikey in seen_item_sigs:
                        if seen_item_sigs[ikey] != isig:
                            dup_order_conflicts.append(f"{doc_no}/{item_id}")
                        continue
                    seen_item_sigs[ikey] = isig

                    products.setdefault(
                        sku,
                        {
                            "sku": sku,
                            "name": sku_name,
                            "base_category": str(item.get("categoryName") or "日配食品"),
                        },
                    )
                    if qty_dec is None or qty_bad or price_cents_dec is None or price_bad:
                        missing_price_or_qty_rows += 1
                        missing_price_or_qty_details.append(f"{doc_no}/{sku or item_id}")
                        control_sales_valid = False
                        sales_order_lines.append(
                            {
                                "doc_no": doc_no,
                                "line_no": item_id,
                                "sku": sku,
                                "trade_unit": unit,
                                "trade_qty": _fmt_qty(qty_dec) if qty_dec is not None else None,
                                "trade_unit_price": (
                                    _cents_to_yuan_str(price_cents_dec)
                                    if price_cents_dec is not None
                                    else None
                                ),
                                "base_unit": base_unit,
                                "base_qty": (
                                    _fmt_qty(qty_dec * conv_dec) if qty_dec is not None else None
                                ),
                                "ordered_base_qty": (
                                    _fmt_qty(qty_dec * conv_dec) if qty_dec is not None else None
                                ),
                                "lakala_item_id": item_id,
                            }
                        )
                        continue

                    base_qty = qty_dec * conv_dec
                    control_sales_cents += _round_cents(qty_dec * price_cents_dec)
                    sol_row: dict[str, Any] = {
                        "doc_no": doc_no,
                        "line_no": item_id,
                        "sku": sku,
                        "trade_unit": unit,
                        "trade_qty": _fmt_qty(qty_dec),
                        "trade_unit_price": _cents_to_yuan_str(price_cents_dec),
                        "base_unit": base_unit,
                        "base_qty": _fmt_qty(base_qty),
                        "ordered_base_qty": _fmt_qty(base_qty),
                        "lakala_item_id": item_id,
                        "actualUnitPrice_cents": str(_round_cents(price_cents_dec)),
                        "actualTotalPrice_cents": (
                            str(item.get("actualTotalPrice"))
                            if item.get("actualTotalPrice") is not None
                            else ""
                        ),
                    }
                    tc_dec, tc_bad = parse_optional_decimal(item.get("totalCost"))
                    if not tc_bad and tc_dec is not None and tc_dec > Decimal(0) and base_qty > 0:
                        uc_yuan = (tc_dec / Decimal(100)) / base_qty
                        sol_row["unit_cost"] = _fmt_yuan(uc_yuan)
                        sales_cost_rows_loaded += 1
                        prev_c, prev_q = sales_sku_cost_acc.get(sku, (Decimal(0), Decimal(0)))
                        sales_sku_cost_acc[sku] = (
                            prev_c + tc_dec / Decimal(100),
                            prev_q + base_qty,
                        )
                    if bool(item.get("isGift")):
                        sol_row["is_free_gift"] = True
                    sales_order_lines.append(sol_row)

                    ref_qty_dec, ref_qty_bad = parse_optional_decimal(item.get("refundedQuantity"))
                    ref_amt_dec, ref_amt_bad = parse_optional_decimal(item.get("refundAmount"))
                    if (
                        ref_qty_bad
                        or ref_amt_bad
                        or (ref_qty_dec is not None and ref_qty_dec < 0)
                        or (ref_amt_dec is not None and ref_amt_dec < 0)
                    ):
                        malformed_refund_rows += 1
                        malformed_refund_details.append(f"{doc_no}/{sku or item_id}")
                        control_refund_valid = False
                        continue
                    has_pos_ref_qty = ref_qty_dec is not None and ref_qty_dec > 0
                    has_pos_ref_amt = ref_amt_dec is not None and ref_amt_dec > 0
                    if has_pos_ref_qty and ref_amt_dec is None:
                        malformed_refund_rows += 1
                        malformed_refund_details.append(f"{doc_no}/{sku or item_id}(缺退款金额)")
                        control_refund_valid = False
                        continue
                    if has_pos_ref_qty or has_pos_ref_amt:
                        ref_qty = ref_qty_dec if ref_qty_dec is not None else Decimal(0)
                        ref_amt_cents = ref_amt_dec if ref_amt_dec is not None else Decimal(0)
                        ret_date = (
                            _normalize_lakala_date(
                                item.get("refundDate") or order.get("refundDate")
                            )
                            or bdate
                        )
                        if ret_date[:7] != bdate[:7]:
                            cross_period_adjustments.append(
                                {
                                    "order_doc_no": doc_no,
                                    "order_date": bdate,
                                    "refund_date": ret_date,
                                    "refund_amount_yuan": _cents_to_yuan_str(ref_amt_cents),
                                    "note": "B2B 退款日期与原下单月份跨期",
                                }
                            )
                        if has_pos_ref_qty:
                            effective_ref_amt_cents = ref_amt_cents
                            ret_unit_cents = ref_amt_cents / ref_qty
                            ret_trade_qty = ref_qty
                            ret_base_qty = ref_qty * conv_dec
                            refund_kind = "qty_and_amount"
                        else:
                            effective_ref_amt_cents = ref_amt_cents
                            ret_unit_cents = ref_amt_cents
                            ret_trade_qty = Decimal("1")
                            ret_base_qty = Decimal("0")
                            refund_kind = "amount_only"
                        eff_ref_int = _round_cents(effective_ref_amt_cents)
                        control_refund_cents += eff_ref_int
                        ret_doc = f"RET-{doc_no}"
                        returns_hdr.setdefault(
                            ret_doc,
                            {
                                "doc_no": ret_doc,
                                "business_date": ret_date,
                                "posted_at": posted_at,
                                "customer_name": cust_name,
                            },
                        )
                        return_lines.append(
                            {
                                "doc_no": ret_doc,
                                "line_no": item_id,
                                "sku": sku,
                                "order_doc_no": doc_no,
                                "order_line_no": item_id,
                                "trade_unit": unit,
                                "trade_qty": _fmt_qty(ret_trade_qty),
                                "trade_unit_price": _cents_to_yuan_str(ret_unit_cents),
                                "base_unit": base_unit,
                                "base_qty": _fmt_qty(ret_base_qty),
                                "received_base_qty": "0" if refund_kind == "amount_only" else None,
                                "refund_kind": refund_kind,
                                "refundAmount_cents": str(eff_ref_int),
                            }
                        )

    elif sales_mode == "standardized_csv":
        line_seq_by_order: dict[str, int] = {}
        for sf in std_sales_csv_files:
            s_meta, s_iter, s_err = _open_csv_stream_with_meta(
                sf,
                expected_header_sets=_STD_SALES_CSV_HEADER_SETS,
                file_role="拉卡拉标准化销售明细",
                grain="std_sales_order_line_csv",
                key_columns=[
                    "order_id",
                    "order_line_id",
                    "order_date",
                    "store_name",
                    "sku_code",
                    "quantity",
                    "amount",
                    "line_refund_amount",
                    "cost_price",
                ],
            )
            files_read_meta.append(s_meta)
            if s_err or s_iter is None:
                err_msg = s_err or f"拉卡拉销售 CSV {sf.name} 读取失败"
                diagnostics.append(
                    {
                        "source": f"标准化销售CSV({sf.name})",
                        "status": s_meta["status"],
                        "detail": err_msg,
                    }
                )
                return AdapterResult(
                    package=None, pre_errors=[err_msg], source_diagnostics=diagnostics
                )
            for row in s_iter:
                doc_no = (row.get("order_id") or "").strip()
                if not doc_no:
                    continue
                bdate_opt = _normalize_lakala_date(
                    row.get("order_date") or row.get("business_date")
                )
                if not bdate_opt:
                    missing_price_or_qty_rows += 1
                    missing_price_or_qty_details.append(f"{doc_no}(日期非法)")
                    control_sales_valid = False
                    continue
                bdate = bdate_opt

                line_seq = line_seq_by_order.get(doc_no, 0) + 1
                line_seq_by_order[doc_no] = line_seq
                line_no = (row.get("order_line_id") or "").strip() or f"{doc_no}-{line_seq}"
                sku = (row.get("sku_code") or row.get("sku_id") or row.get("sku") or "").strip()
                cust_id = (row.get("store_id") or doc_no).strip()
                cust_name = (row.get("store_name") or row.get("customer_name") or cust_id).strip()

                if _is_cancelled_order(row.get("order_status_code")):
                    cancelled_order_ids.add(doc_no)
                    cancelled_order_lines += 1
                    extra_raw_docs.append(
                        (
                            "lakala_cancelled_order_line",
                            {
                                "order_id": doc_no,
                                "order_line_id": line_no,
                                "order_date": bdate,
                                "store_id": cust_id,
                                "store_name": cust_name,
                                "sku": sku,
                                "quantity": row.get("quantity") or "",
                                "display_amount": row.get("display_amount") or "",
                                "line_refund_amount": row.get("line_refund_amount") or "",
                                "order_status_code": row.get("order_status_code") or "",
                            },
                        )
                    )
                    continue

                qty_dec, qty_bad = parse_optional_decimal(row.get("quantity"))
                net_raw = row.get("amount")
                if net_raw in (None, ""):
                    net_raw = row.get("net_amount")
                net_dec, net_bad = parse_optional_decimal(net_raw)

                ref_amt_raw = row.get("line_refund_amount")
                if ref_amt_raw in (None, ""):
                    ref_amt_raw = row.get("return_amount")
                ref_qty_raw = row.get("line_refund_quantity")
                if ref_qty_raw in (None, ""):
                    ref_qty_raw = row.get("return_quantity")
                ref_amt_dec, ref_amt_bad = parse_optional_decimal(ref_amt_raw)
                ref_qty_dec, ref_qty_bad = parse_optional_decimal(ref_qty_raw)

                if (
                    qty_bad
                    or qty_dec is None
                    or qty_dec <= Decimal(0)
                    or net_bad
                    or net_dec is None
                    or not sku
                ):
                    missing_price_or_qty_rows += 1
                    missing_price_or_qty_details.append(f"{doc_no}/{sku or line_no}")
                    control_sales_valid = False
                    continue

                if (
                    ref_amt_bad
                    or ref_qty_bad
                    or (ref_amt_dec is not None and ref_amt_dec < Decimal(0))
                    or (ref_qty_dec is not None and ref_qty_dec < Decimal(0))
                ):
                    malformed_refund_rows += 1
                    malformed_refund_details.append(f"{doc_no}/{sku}")
                    control_refund_valid = False
                    continue

                ref_amt = ref_amt_dec if ref_amt_dec is not None else Decimal(0)
                ref_qty = ref_qty_dec if ref_qty_dec is not None else Decimal(0)
                pre_return_yuan = net_dec + ref_amt
                if pre_return_yuan < Decimal(0):
                    missing_price_or_qty_rows += 1
                    missing_price_or_qty_details.append(f"{doc_no}/{sku}(负额)")
                    control_sales_valid = False
                    continue

                ikey = (str(row.get("shop_id") or ""), doc_no, line_no)
                isig = (sku, str(qty_dec), str(net_dec), str(ref_qty), str(ref_amt))
                if ikey in seen_item_sigs:
                    if seen_item_sigs[ikey] != isig:
                        dup_order_conflicts.append(f"{doc_no}/{line_no}")
                    else:
                        dedup_pages += 1
                    continue
                seen_item_sigs[ikey] = isig

                order_dates.add(bdate)
                customers.setdefault(
                    cust_name,
                    {"external_code": cust_id, "name": cust_name, "customer_role": "terminal"},
                )
                sku_name = (row.get("sku_name") or sku).strip()
                cat = (row.get("category") or "").strip() or "未分类"
                if sku not in products:
                    products[sku] = {"sku": sku, "name": sku_name, "base_category": cat}
                elif products[sku].get("base_category") == "未分类" and cat != "未分类":
                    products[sku]["base_category"] = cat

                posted_at = _normalize_posted_at(
                    row.get("complete_time") or row.get("approve_time") or row.get("submit_time"),
                    bdate,
                )
                o_route = (
                    (row.get("area_name") or "").strip() or store_area_map.get(cust_name) or None
                )
                if doc_no not in sales_orders:
                    so_hdr = {
                        "doc_no": doc_no,
                        "business_date": bdate,
                        "posted_at": posted_at,
                        "customer_name": cust_name,
                    }
                    if o_route:
                        so_hdr["route_name"] = o_route
                    sm_ref = str(row.get("salesman_name") or "").strip()
                    if sm_ref:
                        so_hdr["salesman_ref"] = sm_ref
                    sales_orders[doc_no] = so_hdr
                elif not sales_orders[doc_no].get("salesman_ref"):
                    sm_ref = str(row.get("salesman_name") or "").strip()
                    if sm_ref:
                        sales_orders[doc_no]["salesman_ref"] = sm_ref

                sale_unit = (row.get("sale_unit") or "件").strip() or "件"
                conv_dec = _parse_conv_factor(row.get("unit_conversion"))
                base_qty = qty_dec * conv_dec
                base_unit = "最小单位" if conv_dec > Decimal(1) else sale_unit
                t_unit, t_qty, t_price = _exact_trade_fields(qty_dec, pre_return_yuan, sale_unit)

                # 成本按最小单位折算并四舍五入至分（0 成本付费行绝不伪造 0，保持 NULL）
                cost_amt_dec, cost_amt_bad = parse_optional_decimal(row.get("cost_amount"))
                cost_price_dec, cost_price_bad = parse_optional_decimal(row.get("cost_price"))
                raw_base_cost: Decimal | None = None
                if (
                    not cost_amt_bad
                    and cost_amt_dec is not None
                    and cost_amt_dec > Decimal(0)
                    and base_qty > Decimal(0)
                ):
                    raw_base_cost = cost_amt_dec / base_qty
                elif (
                    not cost_price_bad
                    and cost_price_dec is not None
                    and cost_price_dec > Decimal(0)
                ):
                    raw_base_cost = cost_price_dec / conv_dec

                is_gift = pre_return_yuan == Decimal(0) and ref_amt == Decimal(0)
                sol_row = {
                    "doc_no": doc_no,
                    "line_no": line_no,
                    "sku": sku,
                    "trade_unit": t_unit,
                    "trade_qty": t_qty,
                    "trade_unit_price": t_price,
                    "base_unit": base_unit,
                    "base_qty": _fmt_qty(base_qty),
                    "ordered_base_qty": _fmt_qty(base_qty),
                }
                if is_gift:
                    sol_row["is_free_gift"] = True
                if raw_base_cost is not None and raw_base_cost > Decimal(0):
                    sol_row["unit_cost"] = _fmt_yuan(raw_base_cost)
                    sales_cost_rows_loaded += 1
                    prev_c, prev_q = sales_sku_cost_acc.get(sku, (Decimal(0), Decimal(0)))
                    sales_sku_cost_acc[sku] = (
                        prev_c + raw_base_cost * base_qty,
                        prev_q + base_qty,
                    )
                sales_order_lines.append(sol_row)
                control_sales_cents += _round_cents(pre_return_yuan * Decimal(100))

                has_pos_ref_qty = ref_qty > Decimal(0)
                has_pos_ref_amt = ref_amt > Decimal(0)
                if has_pos_ref_qty or has_pos_ref_amt:
                    ret_date = (
                        _normalize_lakala_date(row.get("return_date") or row.get("refund_date"))
                        or bdate
                    )
                    if ret_date[:7] != bdate[:7]:
                        cross_period_adjustments.append(
                            {
                                "order_doc_no": doc_no,
                                "order_date": bdate,
                                "refund_date": ret_date,
                                "refund_amount_yuan": _fmt_yuan(ref_amt),
                                "note": "拉卡拉 CSV 内嵌退款日期与原下单月份跨期",
                            }
                        )
                    if has_pos_ref_qty:
                        rt_unit, rt_qty, rt_price = _exact_trade_fields(
                            ref_qty, ref_amt, sale_unit, fallback_prefix="退货整行"
                        )
                        ret_base_qty = ref_qty * conv_dec
                        refund_kind = "qty_and_amount"
                        recv_qty: str | None = None
                    else:
                        rt_unit = sale_unit
                        rt_qty = "1"
                        rt_price = _fmt_yuan(ref_amt)
                        ret_base_qty = Decimal(0)
                        refund_kind = "amount_only"
                        recv_qty = "0"
                    eff_ref_cents = _round_cents(ref_amt * Decimal(100))
                    control_refund_cents += eff_ref_cents
                    ret_doc = f"RET-{doc_no}"
                    returns_hdr.setdefault(
                        ret_doc,
                        {
                            "doc_no": ret_doc,
                            "business_date": ret_date,
                            "posted_at": posted_at,
                            "customer_name": cust_name,
                        },
                    )
                    return_lines.append(
                        {
                            "doc_no": ret_doc,
                            "line_no": line_no,
                            "sku": sku,
                            "order_doc_no": doc_no,
                            "order_line_no": line_no,
                            "trade_unit": rt_unit,
                            "trade_qty": rt_qty,
                            "trade_unit_price": rt_price,
                            "base_unit": base_unit,
                            "base_qty": _fmt_qty(ret_base_qty),
                            "received_base_qty": recv_qty,
                            "refund_kind": refund_kind,
                            "refundAmount_cents": str(eff_ref_cents),
                        }
                    )

    elif sales_mode == "raw_jsonl":
        for jf in jsonl_sales_files:
            row_cnt = 0
            try:
                for _, order in _iter_jsonl_dicts(jf):
                    row_cnt += 1
                    shop_id = str(order.get("shopId") or "")
                    doc_no = str(
                        order.get("dataNumber") or order.get("orderNumber") or order.get("id") or ""
                    ).strip()
                    if not doc_no:
                        continue
                    ctime = str(order.get("creationTime") or "")
                    bdate_opt = _normalize_lakala_date(ctime)
                    if not bdate_opt:
                        missing_price_or_qty_rows += 1
                        missing_price_or_qty_details.append(f"{doc_no}(日期非法)")
                        control_sales_valid = False
                        continue
                    bdate = bdate_opt
                    raw_items = [
                        dict(it)
                        for it in (order.get("salesOrderItems") or [])
                        if isinstance(it, dict)
                    ]
                    if _is_cancelled_order(order.get("orderStatus"), order.get("canceledTime")):
                        cancelled_order_ids.add(doc_no)
                        cancelled_order_lines += max(1, len(raw_items))
                        extra_raw_docs.append(
                            (
                                "lakala_cancelled_order",
                                {
                                    "doc_no": doc_no,
                                    "business_date": bdate,
                                    "order_status": str(order.get("orderStatus") or ""),
                                    "line_count": len(raw_items),
                                },
                            )
                        )
                        continue

                    posted_at = _normalize_posted_at(ctime, bdate)
                    cust_id = str(order.get("customerId") or doc_no).strip()
                    cust_name = str(order.get("customerName") or cust_id).strip()
                    items_sig = tuple(
                        (
                            str(it.get("id") or f"{doc_no}-{i}"),
                            str(it.get("skuCode") or it.get("skuId") or "").strip(),
                            str(it.get("quantity")),
                            str(it.get("actualTotalPrice")),
                            str(it.get("refundedQuantity")),
                            str(it.get("refundAmount")),
                        )
                        for i, it in enumerate(raw_items, 1)
                    )
                    order_sig = (
                        shop_id,
                        bdate,
                        cust_name,
                        str(order.get("actualTotalPrice")),
                        items_sig,
                    )
                    if doc_no in seen_order_sigs:
                        if seen_order_sigs[doc_no] != order_sig:
                            dup_order_conflicts.append(doc_no)
                        else:
                            dedup_pages += 1
                        continue
                    seen_order_sigs[doc_no] = order_sig

                    order_dates.add(bdate)
                    customers.setdefault(
                        cust_name,
                        {"external_code": cust_id, "name": cust_name, "customer_role": "terminal"},
                    )
                    o_route = (
                        str(order.get("areaName") or order.get("blockName") or "").strip()
                        or store_area_map.get(cust_name)
                        or None
                    )
                    so_hdr = {
                        "doc_no": doc_no,
                        "business_date": bdate,
                        "posted_at": posted_at,
                        "customer_name": cust_name,
                        "shopId": shop_id,
                    }
                    if o_route:
                        so_hdr["route_name"] = o_route
                    staff_ref = str(order.get("staff1Name") or "").strip()
                    if staff_ref:
                        so_hdr["salesman_ref"] = staff_ref
                    sales_orders[doc_no] = so_hdr

                    for idx, item in enumerate(raw_items, 1):
                        item_id = str(item.get("id") or f"{doc_no}-{idx}")
                        sku = str(item.get("skuCode") or item.get("skuId") or "").strip()
                        sku_name = str(
                            item.get("skuName") or item.get("productName") or sku
                        ).strip()
                        sale_unit = str(item.get("salesUnit") or "件").strip() or "件"
                        conv_dec = _parse_conv_factor(item.get("unitChangeRatio"))
                        base_unit = (
                            str(item.get("mainUnit") or "最小单位").strip()
                            if conv_dec > Decimal(1)
                            else sale_unit
                        )
                        qty_dec, qty_bad = parse_optional_decimal(item.get("quantity"))
                        atp_dec, atp_bad = parse_optional_decimal(item.get("actualTotalPrice"))
                        aup_dec, aup_bad = parse_optional_decimal(item.get("actualUnitPrice"))
                        ref_amt_dec, ref_amt_bad = parse_optional_decimal(item.get("refundAmount"))
                        ref_qty_dec, ref_qty_bad = parse_optional_decimal(
                            item.get("refundedQuantity")
                        )

                        if qty_bad or qty_dec is None or qty_dec <= Decimal(0) or not sku:
                            missing_price_or_qty_rows += 1
                            missing_price_or_qty_details.append(f"{doc_no}/{sku or item_id}")
                            control_sales_valid = False
                            continue
                        if (
                            ref_amt_bad
                            or ref_qty_bad
                            or (ref_amt_dec is not None and ref_amt_dec < Decimal(0))
                            or (ref_qty_dec is not None and ref_qty_dec < Decimal(0))
                        ):
                            malformed_refund_rows += 1
                            malformed_refund_details.append(f"{doc_no}/{sku}")
                            control_refund_valid = False
                            continue

                        ref_amt_cents = ref_amt_dec if ref_amt_dec is not None else Decimal(0)
                        ref_qty = ref_qty_dec if ref_qty_dec is not None else Decimal(0)

                        # 实测拉卡拉原始 JSONL 中 item.actualTotalPrice 为退后净额（分）
                        if not atp_bad and atp_dec is not None:
                            pre_return_cents = atp_dec + ref_amt_cents
                        elif not aup_bad and aup_dec is not None:
                            pre_return_cents = qty_dec * aup_dec
                        else:
                            missing_price_or_qty_rows += 1
                            missing_price_or_qty_details.append(f"{doc_no}/{sku}")
                            control_sales_valid = False
                            continue

                        if pre_return_cents < Decimal(0):
                            missing_price_or_qty_rows += 1
                            missing_price_or_qty_details.append(f"{doc_no}/{sku}(负额)")
                            control_sales_valid = False
                            continue

                        ikey = (shop_id, doc_no, item_id)
                        isig = (
                            sku,
                            str(qty_dec),
                            str(pre_return_cents),
                            str(ref_qty),
                            str(ref_amt_cents),
                        )
                        if ikey in seen_item_sigs:
                            if seen_item_sigs[ikey] != isig:
                                dup_order_conflicts.append(f"{doc_no}/{item_id}")
                            continue
                        seen_item_sigs[ikey] = isig

                        products.setdefault(
                            sku,
                            {
                                "sku": sku,
                                "name": sku_name,
                                "base_category": str(item.get("categoryName") or "未分类"),
                            },
                        )

                        pre_return_yuan = pre_return_cents / Decimal(100)
                        base_qty = qty_dec * conv_dec
                        t_unit, t_qty, t_price = _exact_trade_fields(
                            qty_dec, pre_return_yuan, sale_unit
                        )
                        is_gift = bool(item.get("isGift")) or (
                            pre_return_cents == Decimal(0) and ref_amt_cents == Decimal(0)
                        )
                        sol_row = {
                            "doc_no": doc_no,
                            "line_no": item_id,
                            "sku": sku,
                            "trade_unit": t_unit,
                            "trade_qty": t_qty,
                            "trade_unit_price": t_price,
                            "base_unit": base_unit,
                            "base_qty": _fmt_qty(base_qty),
                            "ordered_base_qty": _fmt_qty(base_qty),
                            "lakala_item_id": item_id,
                        }
                        if is_gift:
                            sol_row["is_free_gift"] = True
                        tc_dec, tc_bad = parse_optional_decimal(item.get("totalCost"))
                        if (
                            not tc_bad
                            and tc_dec is not None
                            and tc_dec > Decimal(0)
                            and base_qty > Decimal(0)
                        ):
                            uc_yuan = (tc_dec / Decimal(100)) / base_qty
                            sol_row["unit_cost"] = _fmt_yuan(uc_yuan)
                            sales_cost_rows_loaded += 1
                            prev_c, prev_q = sales_sku_cost_acc.get(sku, (Decimal(0), Decimal(0)))
                            sales_sku_cost_acc[sku] = (
                                prev_c + tc_dec / Decimal(100),
                                prev_q + base_qty,
                            )
                        sales_order_lines.append(sol_row)
                        control_sales_cents += _round_cents(pre_return_cents)

                        has_pos_ref_qty = ref_qty > Decimal(0)
                        has_pos_ref_amt = ref_amt_cents > Decimal(0)
                        if has_pos_ref_qty or has_pos_ref_amt:
                            ret_date = (
                                _normalize_lakala_date(
                                    item.get("refundDate")
                                    or order.get("returnTime")
                                    or order.get("refundDate")
                                )
                                or bdate
                            )
                            if ret_date[:7] != bdate[:7]:
                                cross_period_adjustments.append(
                                    {
                                        "order_doc_no": doc_no,
                                        "order_date": bdate,
                                        "refund_date": ret_date,
                                        "refund_amount_yuan": _cents_to_yuan_str(ref_amt_cents),
                                        "note": "拉卡拉 JSONL 内嵌退款日期与原下单月份跨期",
                                    }
                                )
                            ref_yuan = ref_amt_cents / Decimal(100)
                            if has_pos_ref_qty:
                                rt_unit, rt_qty, rt_price = _exact_trade_fields(
                                    ref_qty, ref_yuan, sale_unit, fallback_prefix="退货整行"
                                )
                                ret_base_qty = ref_qty * conv_dec
                                refund_kind = "qty_and_amount"
                                recv_qty = None
                            else:
                                rt_unit = sale_unit
                                rt_qty = "1"
                                rt_price = _fmt_yuan(ref_yuan)
                                ret_base_qty = Decimal(0)
                                refund_kind = "amount_only"
                                recv_qty = "0"
                            eff_ref_int = _round_cents(ref_amt_cents)
                            control_refund_cents += eff_ref_int
                            ret_doc = f"RET-{doc_no}"
                            returns_hdr.setdefault(
                                ret_doc,
                                {
                                    "doc_no": ret_doc,
                                    "business_date": ret_date,
                                    "posted_at": posted_at,
                                    "customer_name": cust_name,
                                },
                            )
                            return_lines.append(
                                {
                                    "doc_no": ret_doc,
                                    "line_no": item_id,
                                    "sku": sku,
                                    "order_doc_no": doc_no,
                                    "order_line_no": item_id,
                                    "trade_unit": rt_unit,
                                    "trade_qty": rt_qty,
                                    "trade_unit_price": rt_price,
                                    "base_unit": base_unit,
                                    "base_qty": _fmt_qty(ret_base_qty),
                                    "received_base_qty": recv_qty,
                                    "refund_kind": refund_kind,
                                    "refundAmount_cents": str(eff_ref_int),
                                }
                            )
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                err_msg = f"拉卡拉原始订单 JSONL {jf.name} 解析失败: {exc}"
                diagnostics.append(
                    {"source": f"原始订单JSONL({jf.name})", "status": "error", "detail": err_msg}
                )
                return AdapterResult(
                    package=None, pre_errors=[err_msg], source_diagnostics=diagnostics
                )
            files_read_meta.append(
                {
                    "file": jf.name,
                    "sheet_name": None,
                    "headers": [
                        "shopId",
                        "dataNumber",
                        "orderStatus",
                        "actualTotalPrice",
                        "salesOrderItems",
                        "totalCost",
                        "refundAmount",
                    ],
                    "grain": "raw_jsonl_sales_order_and_items",
                    "key_columns": ["shopId", "dataNumber", "item.id"],
                    "raw_row_count": row_cnt,
                    "status": "ok" if row_cnt else "zero_rows_filtered",
                }
            )

    if dup_order_conflicts:
        conflict_list = ", ".join(sorted(set(dup_order_conflicts))[:5])
        msg = f"拉卡拉订单单号/行标识重复且内容冲突，已阻断入账: {conflict_list}"
        diagnostics.append(
            {"source": "云掌柜 B2B-销售订单", "status": "count_mismatch", "detail": msg}
        )
        return AdapterResult(
            package=None, pre_errors=[msg], warnings=warnings, source_diagnostics=diagnostics
        )

    # =========================================================================
    # C. 多批次库存聚合（优先标准化 inventory*.csv，其次 inventory_*.jsonl）
    # =========================================================================
    active_inv_files: list[Path] = []
    inv_mode = "none"
    if std_inv_csv_files:
        active_inv_files = std_inv_csv_files
        inv_mode = "csv"
        if jsonl_inv_files:
            diagnostics.append(
                {
                    "source": "拉卡拉库存通道去重",
                    "status": "ok",
                    "detail": (
                        "已优先读取标准化 inventory.csv，自动跳过同目录 inventory JSONL 以防重复"
                    ),
                }
            )
    elif jsonl_inv_files:
        active_inv_files = jsonl_inv_files
        inv_mode = "jsonl"

    # key = (snapshot_date, warehouse_name, sku)
    inv_agg: dict[tuple[str, str, str], dict[str, Any]] = {}
    default_sales_max_date = max(order_dates) if order_dates else None

    def _accumulate_inv_lot(
        *,
        snap_date: str,
        wh_name: str,
        sku: str,
        sku_name: str,
        category: str,
        qty: Decimal,
        usable: Decimal | None,
        occupied: Decimal | None,
        lot_value_yuan: Decimal | None,
        raw_expiry: Any,
        raw_production_date: Any = None,
        raw_expiration_days: Any = None,
        batch_no: str = "",
        treat_expiry_col_as_prod: bool = False,
    ) -> None:
        nonlocal raw_inv_lot_rows, inv_expiry_parsed_lots, inv_expiry_zero_or_invalid
        nonlocal inv_expiry_recomputed_lots, inv_expired_dead_lots
        nonlocal inv_expired_dead_qty, inv_expired_dead_value_yuan
        raw_inv_lot_rows += 1
        inv_dates.add(snap_date)
        warehouses.setdefault(wh_name, {"name": wh_name, "warehouse_type": "main"})
        cat_clean = category.strip() or "未分类"
        if sku not in products:
            products[sku] = {
                "sku": sku,
                "name": sku_name.strip() or sku,
                "base_category": cat_clean,
            }
        elif products[sku].get("base_category") == "未分类" and cat_clean != "未分类":
            products[sku]["base_category"] = cat_clean

        exp_days = _parse_expiration_days(raw_expiration_days)
        parsed_prod = _normalize_lakala_date(raw_production_date)
        parsed_exp = _normalize_lakala_date(raw_expiry)
        prod_date: str | None = parsed_prod
        exp_date: str | None = None
        if treat_expiry_col_as_prod:
            if parsed_exp and exp_days is not None:
                prod_date = parsed_exp
                exp_date = _add_days_to_iso_date(parsed_exp, exp_days)
                if exp_date:
                    inv_expiry_recomputed_lots += 1
            elif parsed_prod and exp_days is not None:
                prod_date = parsed_prod
                exp_date = _add_days_to_iso_date(parsed_prod, exp_days)
                if exp_date:
                    inv_expiry_recomputed_lots += 1
            else:
                exp_date = None
        else:
            if (
                parsed_prod
                and exp_days is not None
                and (parsed_exp is None or parsed_exp == parsed_prod)
            ):
                exp_date = _add_days_to_iso_date(parsed_prod, exp_days)
                if exp_date:
                    inv_expiry_recomputed_lots += 1
            else:
                exp_date = parsed_exp

        if exp_date:
            inv_expiry_parsed_lots += 1
        elif str(raw_expiry or "").strip() or str(raw_production_date or "").strip():
            inv_expiry_zero_or_invalid += 1

        is_expired_lot = bool(exp_date is not None and exp_date < snap_date and qty > Decimal(0))

        k = (snap_date, wh_name, sku)
        bucket = inv_agg.get(k)
        if bucket is None:
            bucket = {
                "on_hand": Decimal(0),
                "sellable_on_hand": Decimal(0),
                "available": Decimal(0),
                "sellable_available": Decimal(0),
                "has_available": False,
                "allocated": Decimal(0),
                "has_allocated": False,
                "expiry_date": None,
                "sellable_min_expiry": None,
                "expired_min_expiry": None,
                "expired_qty": Decimal(0),
                "expired_lot_count": 0,
                "lot_count": 0,
            }
            inv_agg[k] = bucket
        bucket["on_hand"] += qty
        bucket["lot_count"] += 1
        if occupied is not None:
            bucket["allocated"] += occupied
            bucket["has_allocated"] = True

        if is_expired_lot:
            assert exp_date is not None
            inv_expired_dead_lots += 1
            inv_expired_dead_qty += qty
            if lot_value_yuan is not None and lot_value_yuan > Decimal(0):
                inv_expired_dead_value_yuan += lot_value_yuan
            bucket["expired_qty"] += qty
            bucket["expired_lot_count"] += 1
            prev_dead_exp = bucket["expired_min_expiry"]
            if prev_dead_exp is None or exp_date < prev_dead_exp:
                bucket["expired_min_expiry"] = exp_date
            if usable is not None:
                bucket["available"] += usable
                bucket["has_available"] = True
            days_expired = (date.fromisoformat(snap_date) - date.fromisoformat(exp_date)).days
            extra_raw_docs.append(
                (
                    "lakala_expired_inventory_lot",
                    {
                        "snapshot_date": snap_date,
                        "warehouse_name": wh_name,
                        "sku": sku,
                        "sku_name": sku_name.strip() or sku,
                        "category": cat_clean,
                        "batch_no": batch_no.strip(),
                        "production_date": prod_date,
                        "expiry_date": exp_date,
                        "expiration_days": exp_days,
                        "days_expired": days_expired,
                        "expired_qty": _fmt_qty(qty),
                        "expired_value_yuan": (
                            _fmt_yuan(lot_value_yuan)
                            if (lot_value_yuan is not None and lot_value_yuan > Decimal(0))
                            else None
                        ),
                    },
                )
            )
        else:
            bucket["sellable_on_hand"] += qty
            if usable is not None:
                bucket["available"] += usable
                bucket["sellable_available"] += usable
                bucket["has_available"] = True
            if exp_date is not None:
                prev_exp = bucket["sellable_min_expiry"]
                if prev_exp is None or exp_date < prev_exp:
                    bucket["sellable_min_expiry"] = exp_date

        if lot_value_yuan is not None and lot_value_yuan > Decimal(0) and qty > Decimal(0):
            prev_v, prev_q = inv_sku_val_qty.get(sku, (Decimal(0), Decimal(0)))
            inv_sku_val_qty[sku] = (prev_v + lot_value_yuan, prev_q + qty)

    if inv_mode == "csv":
        for ivf in active_inv_files:
            i_meta, i_iter, i_err = _open_csv_stream_with_meta(
                ivf,
                expected_header_sets=_STD_INV_CSV_HEADER_SETS,
                file_role="拉卡拉标准化库存快照",
                grain="std_inventory_snapshot_csv",
                key_columns=[
                    "warehouse",
                    "sku_code",
                    "quantity",
                    "usable_quantity",
                    "unit_cost",
                    "total_value",
                    "expiry_date",
                    "batch_no",
                ],
            )
            files_read_meta.append(i_meta)
            if i_err or i_iter is None:
                err_msg = i_err or f"拉卡拉库存 CSV {ivf.name} 读取失败"
                diagnostics.append(
                    {
                        "source": f"标准化库存CSV({ivf.name})",
                        "status": i_meta["status"],
                        "detail": err_msg,
                    }
                )
                return AdapterResult(
                    package=None, pre_errors=[err_msg], source_diagnostics=diagnostics
                )
            file_fallback_date = (
                _extract_date_from_filename(ivf)
                or default_sales_max_date
                or datetime.fromtimestamp(ivf.stat().st_mtime, tz=timezone.utc).date().isoformat()
            )
            csv_rows = list(i_iter)
            # 自动检测拉卡拉导出中把 WMS 生产日期(x14)误标到 expiry_date 列的情形：
            # 若 production_date 为空/'0' 且存在保质期天数(expiration_days>0)，
            # 且 >=85% 的 expiry_date 早于或等于快照日（<5% 在快照日 30 天以后），
            # 则自动按「生产日期 + 保质期天数」还原真实到期日，杜绝全盘假过期。
            n_exp_with_days = 0
            n_exp_le_snap = 0
            n_exp_gt_snap_30 = 0
            for irec in csv_rows:
                p_days = _parse_expiration_days(
                    irec.get("expiration_days")
                    or irec.get("shelf_life_days")
                    or irec.get("保质期天数")
                )
                p_prod = _normalize_lakala_date(
                    irec.get("production_date") or irec.get("生产日期")
                )
                p_exp = _normalize_lakala_date(irec.get("expiry_date"))
                if p_exp and p_days is not None and p_prod is None:
                    n_exp_with_days += 1
                    row_snap = (
                        _normalize_lakala_date(
                            irec.get("stocktake_at")
                            or irec.get("snapshot_date")
                            or irec.get("快照日期")
                        )
                        or file_fallback_date
                    )
                    if p_exp <= row_snap:
                        n_exp_le_snap += 1
                    snap_plus_30 = _add_days_to_iso_date(row_snap, 30)
                    if snap_plus_30 and p_exp > snap_plus_30:
                        n_exp_gt_snap_30 += 1
            csv_expiry_is_prod = bool(
                n_exp_with_days >= 3
                and (n_exp_le_snap / n_exp_with_days) >= 0.85
                and (n_exp_gt_snap_30 / n_exp_with_days) < 0.05
            )
            if csv_expiry_is_prod:
                diagnostics.append(
                    {
                        "source": f"拉卡拉库存效期字段自动纠偏({ivf.name})",
                        "status": "ok",
                        "detail": (
                            f"检测到 {ivf.name} 中 expiry_date 列实为 WMS 生产日期"
                            f"（{n_exp_le_snap}/{n_exp_with_days} 批早于快照日且含保质期天数），"
                            "已自动按「生产日期 + 保质期天数」还原真实到期日"
                        ),
                    }
                )
            for irec in csv_rows:
                sku = (irec.get("sku_code") or irec.get("sku_id") or "").strip()
                wh_name = (irec.get("warehouse") or "").strip() or "默认仓"
                if not sku:
                    continue
                qty_dec, qty_bad = parse_optional_decimal(irec.get("quantity"))
                if qty_bad or qty_dec is None:
                    continue
                usable_dec, usable_bad = parse_optional_decimal(irec.get("usable_quantity"))
                occ_dec, occ_bad = parse_optional_decimal(irec.get("occupied_quantity"))
                tv_dec, tv_bad = parse_optional_decimal(irec.get("total_value"))
                uc_dec, uc_bad = parse_optional_decimal(irec.get("unit_cost"))
                lot_val: Decimal | None = None
                if not tv_bad and tv_dec is not None and tv_dec > Decimal(0):
                    lot_val = tv_dec
                elif not uc_bad and uc_dec is not None and uc_dec > Decimal(0) and qty_dec > 0:
                    lot_val = uc_dec * qty_dec
                snap_date = (
                    _normalize_lakala_date(
                        irec.get("stocktake_at")
                        or irec.get("snapshot_date")
                        or irec.get("快照日期")
                    )
                    or file_fallback_date
                )
                _accumulate_inv_lot(
                    snap_date=snap_date,
                    wh_name=wh_name,
                    sku=sku,
                    sku_name=irec.get("sku_name") or sku,
                    category=irec.get("category") or "",
                    qty=qty_dec,
                    usable=None if usable_bad else usable_dec,
                    occupied=None if occ_bad else occ_dec,
                    lot_value_yuan=lot_val,
                    raw_expiry=irec.get("expiry_date"),
                    raw_production_date=irec.get("production_date") or irec.get("生产日期"),
                    raw_expiration_days=(
                        irec.get("expiration_days")
                        or irec.get("shelf_life_days")
                        or irec.get("保质期天数")
                    ),
                    batch_no=str(irec.get("batch_no") or ""),
                    treat_expiry_col_as_prod=csv_expiry_is_prod,
                )
    elif inv_mode == "jsonl":
        for ivf in active_inv_files:
            row_cnt = 0
            file_fallback_date = (
                _extract_date_from_filename(ivf)
                or default_sales_max_date
                or datetime.fromtimestamp(ivf.stat().st_mtime, tz=timezone.utc).date().isoformat()
            )
            try:
                for _, irec in _iter_jsonl_dicts(ivf):
                    row_cnt += 1
                    sku = str(irec.get("skuCode") or irec.get("skuId") or "").strip()
                    wh_name = str(
                        irec.get("warehouseName") or irec.get("warehouseCode") or "默认仓"
                    ).strip()
                    if not sku:
                        continue
                    qty_dec, qty_bad = parse_optional_decimal(irec.get("qty"))
                    if qty_bad or qty_dec is None:
                        continue
                    usable_dec, usable_bad = parse_optional_decimal(irec.get("usableQty"))
                    usable_v = None if usable_bad else usable_dec
                    occ_v: Decimal | None = None
                    if usable_v is not None:
                        occ_v = max(Decimal(0), qty_dec - usable_v)
                    # 实测拉卡拉原始 inventory_*.jsonl 中 amount 为该批次总金额（元）
                    amt_dec, amt_bad = parse_optional_decimal(irec.get("amount"))
                    up_dec, up_bad = parse_optional_decimal(irec.get("unitPrice"))
                    lot_val = None
                    if not amt_bad and amt_dec is not None and amt_dec > Decimal(0):
                        lot_val = amt_dec
                    elif not up_bad and up_dec is not None and up_dec > Decimal(0) and qty_dec > 0:
                        lot_val = up_dec * qty_dec
                    explicit_exp = irec.get("expiryDate") or irec.get("expiry_date")
                    raw_exp_days = (
                        irec.get("expirationDays")
                        or irec.get("shelfLifeDays")
                        or irec.get("shelfLife")
                        or irec.get("expiration_days")
                    )
                    raw_exp: Any
                    if explicit_exp not in (None, "", "0", 0):
                        raw_exp = explicit_exp
                        jsonl_x14_is_prod = False
                    else:
                        raw_exp = irec.get("x14")
                        jsonl_x14_is_prod = _parse_expiration_days(raw_exp_days) is not None
                    _accumulate_inv_lot(
                        snap_date=file_fallback_date,
                        wh_name=wh_name,
                        sku=sku,
                        sku_name=str(irec.get("skuName") or sku),
                        category=str(irec.get("categoryName") or ""),
                        qty=qty_dec,
                        usable=usable_v,
                        occupied=occ_v,
                        lot_value_yuan=lot_val,
                        raw_expiry=raw_exp,
                        raw_production_date=irec.get("productionDate")
                        or irec.get("production_date"),
                        raw_expiration_days=raw_exp_days,
                        batch_no=str(irec.get("batchNo") or irec.get("batch_no") or ""),
                        treat_expiry_col_as_prod=jsonl_x14_is_prod,
                    )
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                err_msg = f"拉卡拉原始库存 JSONL {ivf.name} 解析失败: {exc}"
                diagnostics.append(
                    {"source": f"原始库存JSONL({ivf.name})", "status": "error", "detail": err_msg}
                )
                return AdapterResult(
                    package=None, pre_errors=[err_msg], source_diagnostics=diagnostics
                )
            files_read_meta.append(
                {
                    "file": ivf.name,
                    "sheet_name": None,
                    "headers": [
                        "warehouseName",
                        "skuCode",
                        "skuName",
                        "qty",
                        "usableQty",
                        "amount",
                        "x14",
                    ],
                    "grain": "raw_jsonl_inventory_snapshot",
                    "key_columns": ["warehouseName", "skuCode", "qty", "amount", "x14"],
                    "raw_row_count": row_cnt,
                    "status": "ok" if row_cnt else "zero_rows_filtered",
                }
            )

    for (snap_date, wh_name, sku), bucket in sorted(inv_agg.items()):
        has_sellable = bucket["sellable_on_hand"] > Decimal(0) or bucket["expired_lot_count"] == 0
        snap_row: dict[str, Any] = {
            "snapshot_date": snap_date,
            "warehouse_name": wh_name,
            "sku": sku,
            "on_hand": _fmt_qty(bucket["on_hand"]),
            "allocated": _fmt_qty(bucket["allocated"]) if bucket["has_allocated"] else "0",
            "lot_count": bucket["lot_count"],
        }
        if has_sellable:
            if bucket["has_available"]:
                snap_row["available"] = _fmt_qty(bucket["sellable_available"])
            elif bucket["expired_lot_count"] > 0:
                snap_row["available"] = _fmt_qty(bucket["sellable_on_hand"])
            if bucket["sellable_min_expiry"]:
                snap_row["expiry_date"] = bucket["sellable_min_expiry"]
        else:
            # 整品全部批次均已过期：可售量严格归 0，保留到期日以标记「已过期死货（待核销）」
            snap_row["available"] = "0"
            if bucket["expired_min_expiry"]:
                snap_row["expiry_date"] = bucket["expired_min_expiry"]
        inventory_snapshots.append(snap_row)

    inv_multi_lot_merged = max(0, raw_inv_lot_rows - len(inventory_snapshots))
    inv_snaps_with_expiry = sum(1 for s in inventory_snapshots if s.get("expiry_date"))

    # 为商品主档补齐最小单位加权进价：优先库存快照（保证库存估价 0 放大失真），次选销售最小单位成本
    for sku, pdict in products.items():
        if pdict.get("unit_cost") not in (None, ""):
            continue
        inv_pair = inv_sku_val_qty.get(sku)
        if inv_pair and inv_pair[0] > Decimal(0) and inv_pair[1] > Decimal(0):
            pdict["unit_cost"] = _fmt_yuan(inv_pair[0] / inv_pair[1])
            continue
        sales_pair = sales_sku_cost_acc.get(sku)
        if sales_pair and sales_pair[0] > Decimal(0) and sales_pair[1] > Decimal(0):
            pdict["unit_cost"] = _fmt_yuan(sales_pair[0] / sales_pair[1])

    if inventory_snapshots:
        dead_note = (
            f"，隔离账面已过期未核销死货 {inv_expired_dead_lots} 批"
            f"（共 {_fmt_qty(inv_expired_dead_qty)} 件，"
            f"账面值约 ¥{_fmt_yuan(inv_expired_dead_value_yuan)}，已从可售库存中剔除）"
            if inv_expired_dead_lots > 0
            else ""
        )
        recomp_note = (
            f"，按「生产日期+保质期」还原真实到期日 {inv_expiry_recomputed_lots} 批"
            if inv_expiry_recomputed_lots > 0
            else ""
        )
        diagnostics.append(
            {
                "source": "拉卡拉多批次仓库库存快照",
                "status": "ok",
                "detail": (
                    f"原始 {raw_inv_lot_rows} 条批次按(仓,品,日)聚合为 "
                    f"{len(inventory_snapshots)} 条快照"
                    f"（合并多批次 {inv_multi_lot_merged} 行，"
                    f"解析效期 {inv_expiry_parsed_lots} 批 / "
                    f"覆盖 {inv_snaps_with_expiry} 条仓品{recomp_note}，"
                    f"清洗 '0'/异常日期 {inv_expiry_zero_or_invalid} 处{dead_note}）"
                ),
            }
        )

    # =========================================================================
    # D. 促销活动留痕（去隐私后保留在 extra_raw_docs）
    # =========================================================================
    if std_promo_csv_files:
        for pf in std_promo_csv_files:
            p_meta, p_iter, p_err = _open_csv_stream_with_meta(
                pf,
                expected_header_sets=_STD_PROMO_CSV_HEADER_SETS,
                file_role="拉卡拉促销活动表",
                grain="promotion_catalog",
                key_columns=["promotion_id", "name", "type", "status", "valid_time", "expire_time"],
            )
            files_read_meta.append(p_meta)
            if p_err or p_iter is None:
                warnings.append(f"促销表 {pf.name} 未能识别，已跳过: {p_err}")
                continue
            for prec in p_iter:
                extra_raw_docs.append(
                    (
                        "lakala_promotion",
                        {
                            "promotion_id": prec.get("promotion_id") or "",
                            "shop_id": prec.get("shop_id") or "",
                            "name": prec.get("name") or "",
                            "type": prec.get("type") or "",
                            "status": prec.get("status") or "",
                            "valid_time": prec.get("valid_time") or "",
                            "expire_time": prec.get("expire_time") or "",
                            "rule_summary": prec.get("rule_summary") or "",
                            "flash_price_cents": prec.get("flash_price_cents") or "",
                            "original_price_cents": prec.get("original_price_cents") or "",
                        },
                    )
                )
                promo_rows_loaded += 1
    elif jsonl_promo_files:
        for pf in jsonl_promo_files:
            p_cnt = 0
            try:
                for _, prec in _iter_jsonl_dicts(pf):
                    p_cnt += 1
                    extra_raw_docs.append(
                        (
                            "lakala_promotion",
                            {
                                "promotion_id": str(prec.get("id") or ""),
                                "shop_id": str(prec.get("shopId") or ""),
                                "name": str(prec.get("name") or ""),
                                "type": str(prec.get("type") or ""),
                                "status": str(prec.get("status") or ""),
                                "valid_time": str(prec.get("validTime") or ""),
                                "expire_time": str(prec.get("expireTime") or ""),
                            },
                        )
                    )
                    promo_rows_loaded += 1
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                warnings.append(f"促销 JSONL {pf.name} 解析异常，已跳过: {exc}")
                continue
            files_read_meta.append(
                {
                    "file": pf.name,
                    "sheet_name": None,
                    "headers": [
                        "id",
                        "shopId",
                        "name",
                        "type",
                        "status",
                        "validTime",
                        "expireTime",
                    ],
                    "grain": "promotion_catalog_jsonl",
                    "key_columns": ["id", "name", "validTime", "expireTime"],
                    "raw_row_count": p_cnt,
                    "status": "ok" if p_cnt else "zero_rows_filtered",
                }
            )

    if promo_rows_loaded > 0:
        diagnostics.append(
            {
                "source": "拉卡拉促销政策（只读留痕）",
                "status": "ok",
                "detail": f"留痕 {promo_rows_loaded} 条促销政策记录",
            }
        )

    # =========================================================================
    # E. 门店-业务员管辖归属（std_assignments）
    # =========================================================================
    all_dates_for_assign = sorted(order_dates | inv_dates)
    assign_valid_from = (
        all_dates_for_assign[0]
        if all_dates_for_assign
        else datetime.now(timezone.utc).date().isoformat()
    )
    # 仅消费门店主档归属（rep_links_from_stores）并显式标注 erp_master；
    # 严禁将销售订单开单人混入 std_assignments（开单人改走 sales_orders.salesman_ref -> 伴生表）
    seen_assign: set[tuple[str, str]] = set()
    for cust_name, rep in rep_links_from_stores:
        if cust_name not in customers:
            continue
        ak = (cust_name, rep)
        if ak in seen_assign:
            continue
        seen_assign.add(ak)
        assignments.append(
            {
                "customer_name": cust_name,
                "rep_user_id": rep,
                "product_line_id": "ALL",
                "valid_from": assign_valid_from,
                "assignment_source": "erp_master",
            }
        )
    if assignments:
        diagnostics.append(
            {
                "source": "门店-业务员管辖归属",
                "status": "ok",
                "detail": f"建立 {len(assignments)} 条门店-业务员归属（解锁团队人效视角）",
            }
        )

    # =========================================================================
    # F. 分页完整性校验（仅对 B2B 分页 JSON 通道生效）
    # =========================================================================
    declared_total_cnt = (
        source_meta.get("declared_total_count")
        if source_meta.get("declared_total_count") is not None
        else source_meta.get("total_count")
    )
    declared_total_pgs = (
        source_meta.get("declared_total_pages")
        if source_meta.get("declared_total_pages") is not None
        else source_meta.get("total_pages")
    )
    if sales_mode == "b2b_paged_json":
        b2b_page_info = extract_page_info_from_files(
            b2b_order_files,
            b2b_json_payloads,
            deduped_count=dedup_pages,
            declared_total_count=declared_total_cnt,
            declared_total_pages=declared_total_pgs,
            pagination_grain="order",
        )
    else:
        b2b_page_info = {
            "pages_detected": [],
            "missing_pages": [],
            "page_count_reconciled": "unavailable",
            "pagination_note": None,
            "pagination_grain": "line" if sales_mode == "standardized_csv" else "order",
            "excess_record_count": 0,
            "unparseable_pagination_fields": [],
        }

    missing_b2b_pages = list(b2b_page_info["missing_pages"])
    b2b_page_reconciled = str(b2b_page_info.get("page_count_reconciled") or "unavailable")
    b2b_pagination_note = b2b_page_info.get("pagination_note")
    excess_b2b_rows = int(b2b_page_info.get("excess_record_count") or 0)
    b2b_unparseable_pg = list(b2b_page_info.get("unparseable_pagination_fields") or [])
    if excess_b2b_rows > 0 or b2b_page_reconciled == "excess":
        msg = (
            f"云掌柜 B2B 订单条数超额阻断："
            f"{b2b_pagination_note or f'超出声明总数 {excess_b2b_rows} 条'}"
        )
        warnings.append(msg)
        diagnostics.append(
            {"source": "云掌柜 B2B-分页完整性", "status": "count_mismatch", "detail": msg}
        )
    elif missing_b2b_pages:
        msg = (
            f"云掌柜 B2B 订单导出缺页：已读取页 {b2b_page_info['pages_detected']}，"
            f"缺第 {', '.join(str(p) for p in missing_b2b_pages)} 页，全量销售与退款完整性待核"
        )
        warnings.append(msg)
        diagnostics.append(
            {"source": "云掌柜 B2B-分页完整性", "status": "incomplete_coverage", "detail": msg}
        )
    elif b2b_page_reconciled == "missing" or b2b_unparseable_pg:
        msg = (
            f"云掌柜 B2B 订单{b2b_pagination_note or '去重后明细数少于声明总数'}，"
            "全量销售与退款完整性待核"
        )
        warnings.append(msg)
        diagnostics.append(
            {"source": "云掌柜 B2B-分页完整性", "status": "incomplete_coverage", "detail": msg}
        )

    if sales_mode != "none":
        cancel_note = (
            f"，已剔除取消单 {len(cancelled_order_ids)} 单/{cancelled_order_lines} 行"
            if cancelled_order_ids
            else ""
        )
        cost_note = (
            f"，含 {sales_cost_rows_loaded} 行最小单位成本" if sales_cost_rows_loaded > 0 else ""
        )
        mode_label = {
            "b2b_paged_json": "云掌柜 B2B 分页 JSON",
            "standardized_csv": "拉卡拉标准化 CSV",
            "raw_jsonl": "拉卡拉原始 JSONL",
        }.get(sales_mode, sales_mode)
        diagnostics.append(
            {
                "source": "云掌柜 B2B-销售订单/退款",
                "status": "ok",
                "detail": (
                    f"[{mode_label}] 读取 {len(sales_orders)} 单 {len(sales_order_lines)} 行"
                    f"（去重 {dedup_pages} 次，含 {len(return_lines)} 条已确认退款行"
                    f"{cost_note}{cancel_note}）"
                ),
            }
        )
    else:
        diagnostics.append(
            {
                "source": "云掌柜 B2B-销售订单/退款",
                "status": "missing_table",
                "detail": "本批未包含销售订单文件，仅导入库存/门店档案",
            }
        )

    # =========================================================================
    # G. 仓库另附交接单
    # =========================================================================
    missing_wh_deliveries = 0
    missing_handover_qty_rows = 0
    missing_handover_qty_details: list[str] = []
    for hf in handover_files:
        hres = load_tabular_with_meta(
            hf, expected_header_sets=_HANDOVER_HEADER_SETS, file_role="拉卡拉仓库交接单"
        )
        files_read_meta.append(
            {
                "file": hres.file,
                "sheet_name": hres.sheet_name,
                "header_row_index": hres.header_row_index,
                "headers": hres.headers,
                "grain": "delivery_handover",
                "key_columns": ["交接单号", "来源订单号", "来源行标识", "货号", "实发件数"],
                "raw_row_count": hres.raw_row_count,
                "skipped_cover_sheets": hres.skipped_sheets,
                "status": hres.status,
            }
        )
        if hres.blocking_error:
            diagnostics.append(
                {
                    "source": f"仓库交接单({hf.name})",
                    "status": hres.status,
                    "detail": hres.blocking_error,
                }
            )
            return AdapterResult(
                package=None, pre_errors=[hres.blocking_error], source_diagnostics=diagnostics
            )
        for hrec in hres.records:
            d_doc = str(hrec.get("交接单号") or hrec.get("doc_no") or "").strip()
            o_doc = str(hrec.get("来源订单号") or hrec.get("order_doc_no") or "").strip()
            o_line = str(hrec.get("来源行标识") or hrec.get("order_line_no") or "").strip()
            sku = str(hrec.get("货号") or hrec.get("商品编码") or hrec.get("sku") or "").strip()
            h_qty_raw = hrec.get("实发件数")
            if h_qty_raw is None or str(h_qty_raw).strip() == "":
                h_qty_raw = hrec.get("base_qty")
            h_qty_dec, h_qty_bad = parse_optional_decimal(h_qty_raw)
            ddate = _normalize_lakala_date(hrec.get("出库日期") or hrec.get("business_date")) or ""
            wh_name = str(hrec.get("仓库名称") or hrec.get("warehouse_name") or "").strip()
            if not d_doc or not sku or not ddate:
                continue
            if h_qty_dec is None or h_qty_bad:
                missing_handover_qty_rows += 1
                missing_handover_qty_details.append(f"{d_doc}/{sku}")
                continue
            if wh_name:
                warehouses.setdefault(wh_name, {"name": wh_name, "warehouse_type": "main"})
            else:
                missing_wh_deliveries += 1
            if d_doc not in deliveries_hdr:
                deliveries_hdr[d_doc] = {
                    "doc_no": d_doc,
                    "business_date": ddate,
                    "posted_at": f"{ddate}T12:00:00+08:00",
                    "sales_order_doc": o_doc or None,
                    "warehouse_name": wh_name or None,
                }
            else:
                if deliveries_hdr[d_doc]["business_date"] != ddate:
                    return AdapterResult(
                        package=None,
                        pre_errors=[f"交接单 {d_doc} 在同批内存在不同出库日期冲突"],
                        source_diagnostics=diagnostics,
                    )
                if deliveries_hdr[d_doc]["sales_order_doc"] != (o_doc or None):
                    deliveries_hdr[d_doc]["sales_order_doc"] = None
            dline: dict[str, Any] = {
                "doc_no": d_doc,
                "line_no": o_line or str(len(delivery_lines) + 1),
                "sku": sku,
                "base_qty": _fmt_qty(h_qty_dec),
                "order_doc_no": o_doc or None,
                "order_line_no": o_line or None,
                "signed_base_qty": None,
            }
            for hk, hv in _strip_lakala_pii(dict(hrec)).items():
                if hk not in dline and hv != "":
                    dline[hk] = hv
            delivery_lines.append(dline)

    if deliveries_hdr:
        no_wh_cnt = len(
            {d["doc_no"] for d in deliveries_hdr.values() if not d.get("warehouse_name")}
        )
        wh_note = (
            f"（其中 {no_wh_cnt} 张缺仓库字段，按「仓库未知交接证据」保留原单行关联，未虚构仓库）"
            if missing_wh_deliveries
            else ""
        )
        diagnostics.append(
            {
                "source": "仓库另附交接单",
                "status": "partial_grain" if missing_wh_deliveries else "ok",
                "detail": (
                    f"加载 {len(deliveries_hdr)} 单 {len(delivery_lines)} 行实发交接凭据{wh_note}"
                ),
            }
        )
    else:
        diagnostics.append(
            {
                "source": "仓库另附交接单",
                "status": "missing_table",
                "detail": "未提供出库交接单，实发基础量将保持待核",
            }
        )

    # =========================================================================
    # H. 全域覆盖声明（returns + sales_lines + cost）与标准包拼装
    # =========================================================================
    b2b_pg_incomplete = bool(
        missing_b2b_pages or b2b_page_reconciled in ("missing", "excess") or b2b_unparseable_pg
    )
    coverage: list[dict[str, Any]] = []
    for bd in sorted(order_dates):
        coverage.append(
            {
                "domain": "returns",
                "business_date": bd,
                "status": "missing" if b2b_pg_incomplete else "complete",
                "reason": (
                    (
                        f"B2B 分页导出缺第 {', '.join(str(p) for p in missing_b2b_pages)} 页，"
                        "当期净销待核"
                    )
                    if missing_b2b_pages
                    else (
                        f"B2B 分页完整性异常（{b2b_pagination_note or b2b_page_reconciled}），"
                        "当期净销待核"
                        if b2b_pg_incomplete
                        else "拉卡拉订单行内嵌当期退款金额与数量，退前销售与退货已守恒拆分"
                    )
                ),
            }
        )
        if not b2b_pg_incomplete:
            coverage.append(
                {
                    "domain": "sales_lines",
                    "business_date": bd,
                    "status": "complete",
                    "reason": "该业务日已导入已确认销售商品明细行",
                }
            )
            if sales_cost_rows_loaded > 0:
                coverage.append(
                    {
                        "domain": "cost",
                        "business_date": bd,
                        "status": "complete",
                        "reason": "该业务日已导入最小单位逐行记账成本",
                    }
                )

    tables: dict[str, list[dict[str, Any]]] = {}
    if customers:
        tables["customers"] = list(customers.values())
    if assignments:
        tables["assignments"] = assignments
    if products:
        tables["products"] = list(products.values())
    if warehouses:
        tables["warehouses"] = list(warehouses.values())
    if sales_orders:
        tables["sales_orders"] = list(sales_orders.values())
    if sales_order_lines:
        tables["sales_order_lines"] = sales_order_lines
    if returns_hdr:
        tables["returns"] = list(returns_hdr.values())
    if return_lines:
        tables["return_lines"] = return_lines
    if deliveries_hdr:
        tables["deliveries"] = list(deliveries_hdr.values())
    if delivery_lines:
        tables["delivery_lines"] = delivery_lines
    if inventory_snapshots:
        tables["inventory_snapshots"] = inventory_snapshots

    expected_dates = [
        str(d).strip()[:10] for d in (source_meta.get("expected_dates") or []) if str(d).strip()
    ]
    missing_dates_in_period = sorted(set(expected_dates) - order_dates)

    has_sales_ctrl = sales_mode != "none" and control_sales_valid
    has_ref_ctrl = sales_mode != "none" and control_refund_valid
    ctrl_sales_str = _cents_to_yuan_str(control_sales_cents) if has_sales_ctrl else None
    ctrl_refund_str = _cents_to_yuan_str(control_refund_cents) if has_ref_ctrl else None
    ctrl_net_str = (
        _cents_to_yuan_str(control_sales_cents - control_refund_cents)
        if (has_sales_ctrl and has_ref_ctrl)
        else None
    )
    eval_int = evaluate_source_integrity(
        page_info=b2b_page_info,
        official_ctrl=official_ctrl,
        computed_sales_yuan=ctrl_sales_str,
        computed_return_yuan=ctrl_refund_str,
        computed_net_yuan=ctrl_net_str,
        missing_dates_in_period=missing_dates_in_period,
    )

    receipt = build_reconciliation_receipt(
        source_dir=source_dir,
        vendor="拉卡拉",
        connector_id=manifest.connector_id,
        tenant_id=tenant_id,
        account_name=account_name,
        files_read=files_read_meta,
        business_dates=[*order_dates, *inv_dates, *pos_dates],
        cutoff_at=cutoff_at,
        source_totals={
            "unique_headers": len(sales_orders) + len(returns_hdr) + len(deliveries_hdr),
            "sales_orders": len(sales_orders),
            "sales_order_lines": len(sales_order_lines),
            "return_headers": len(returns_hdr),
            "delivery_headers": len(deliveries_hdr),
            "delivery_lines": len(delivery_lines),
            "return_lines": len(return_lines),
            "inventory_snapshots": len(inventory_snapshots),
            "assignments": len(assignments),
            "cancelled_orders": len(cancelled_order_ids),
            "cancelled_order_lines": cancelled_order_lines,
            "control_sales_amount_yuan": ctrl_sales_str,
            "control_refund_amount_yuan": ctrl_refund_str,
            "control_net_amount_yuan": ctrl_net_str,
            "official_control_total": official_ctrl,
            "official_control_check": eval_int["official_control_check"],
            "integrity_status": eval_int["integrity_status"],
            "integrity_note": eval_int["integrity_note"],
            "source_integrity_ok": eval_int["source_integrity_ok"],
            "source_mode": sales_mode if sales_mode != "none" else "inventory_only",
        },
        ingestion_breakdown={
            "confirmed_sales_lines": len(sales_order_lines),
            "confirmed_return_lines": len(return_lines),
            "delivery_lines": len(delivery_lines),
            "deliveries_missing_warehouse": sum(
                1 for d in deliveries_hdr.values() if not d.get("warehouse_name")
            ),
            "inventory_raw_lots": raw_inv_lot_rows,
            "inventory_snapshots": len(inventory_snapshots),
            "inventory_multi_lot_merged_rows": inv_multi_lot_merged,
            "inventory_expiry_dates_parsed": inv_expiry_parsed_lots,
            "inventory_expiry_recomputed_from_prod_days": inv_expiry_recomputed_lots,
            "inventory_expired_dead_stock_lots": inv_expired_dead_lots,
            "inventory_expired_dead_stock_value_yuan": _fmt_yuan(inv_expired_dead_value_yuan),
            "inventory_snapshots_with_expiry": inv_snaps_with_expiry,
            "cost_lines_loaded": sales_cost_rows_loaded,
            "assignments_loaded": len(assignments),
            "cancelled_orders_skipped": len(cancelled_order_ids),
            "cancelled_order_lines_skipped": cancelled_order_lines,
            "promotions_retained": promo_rows_loaded,
            "pagination_deduped_orders": dedup_pages,
            "missing_price_or_qty_rows": missing_price_or_qty_rows,
            "missing_handover_qty_rows": missing_handover_qty_rows,
        },
        coverage_and_gaps={
            "missing_pages": missing_b2b_pages,
            "excess_record_count": excess_b2b_rows,
            "page_count_reconciled": b2b_page_reconciled,
            "pagination_note": b2b_pagination_note,
            "pagination_grain": b2b_page_info.get("pagination_grain"),
            "unparseable_pagination_fields": b2b_unparseable_pg,
            "missing_dates_in_period": missing_dates_in_period,
            "cross_period_return_adjustments": cross_period_adjustments,
            "no_permission_tables": [
                d["source"] for d in diagnostics if d.get("status") == "no_permission"
            ],
            "missing_tables": [
                d["source"] for d in diagnostics if d.get("status") == "missing_table"
            ],
        },
        business_confirmations=confirm_meta,
    )

    block_errors: list[str] = []
    if excess_b2b_rows > 0 or b2b_page_reconciled == "excess":
        block_errors.append(
            f"云掌柜 B2B 订单条数超额阻断："
            f"{b2b_pagination_note or f'超出声明 {excess_b2b_rows} 条'}"
        )
    if missing_price_or_qty_rows > 0:
        sample_miss = ", ".join(missing_price_or_qty_details[:5])
        msg = (
            f"拉卡拉订单明细存在 {missing_price_or_qty_rows} 行缺失或格式异常的单价/数量/日期"
            f"（{sample_miss}），严禁默认补 0，已阻断入账"
        )
        diagnostics.append({"source": "云掌柜 B2B-缺价缺量", "status": "error", "detail": msg})
        block_errors.append(msg)
    if malformed_refund_rows > 0:
        sample_mref = ", ".join(malformed_refund_details[:5])
        msg = (
            f"拉卡拉订单明细存在 {malformed_refund_rows} 行退款数值格式异常"
            f"（{sample_mref}），已阻断入账"
        )
        diagnostics.append({"source": "云掌柜 B2B-退款数值异常", "status": "error", "detail": msg})
        block_errors.append(msg)
    if missing_handover_qty_rows > 0:
        sample_hq = ", ".join(missing_handover_qty_details[:5])
        msg = (
            f"拉卡拉仓库交接单存在 {missing_handover_qty_rows} 行实发件数缺失或格式异常"
            f"（{sample_hq}），严禁默认补 0 或静默丢弃，已阻断入账"
        )
        diagnostics.append({"source": "仓库交接单-数值异常", "status": "error", "detail": msg})
        block_errors.append(msg)
    if eval_int["official_control_check"]["status"] == "mismatch":
        msg = str(eval_int["official_control_check"]["note"])
        diagnostics.append(
            {"source": "官方控制总数核对", "status": "count_mismatch", "detail": msg}
        )
        block_errors.append(msg)
    if block_errors:
        return AdapterResult(
            package=None,
            pre_errors=block_errors,
            warnings=warnings,
            source_diagnostics=diagnostics,
            reconciliation_receipt=receipt,
        )

    digest = build_package_digest(tables, coverage, extra_raw_docs)
    disclosure = [
        (
            "权限分界：已单独识别云收银商户后台（商品库存/出库明细）、云掌柜 B2B 分页 JSON、"
            "标准化离线 CSV 及原始 JSONL 归档。"
        ),
        (
            "已按 0 分误差原则处理内嵌退款拆分、4 位小数最小单位成本进位、取消单隔离留痕，"
            "以及多批次库存按(仓,品,日)聚合与 YYYYMMDD 效期规整，"
            "全程自动剥离手机号/地址/备注等个人隐私字段。"
        ),
        "无仓库名的交接单按「仓库未知」入库保留原单行交接证据，绝不虚构仓库；未覆盖订单、签收与退货回仓继续标待核。",
    ]
    pkg = StandardPackage(
        tenant_id=tenant_id,
        batch_hash=digest,
        data_cutoff_at=cutoff_at,
        exporter_name=manifest.connector_id,
        tables=tables,
        source_system=manifest.system_code,
        coverage=coverage,
        extra_raw_docs=extra_raw_docs,
    )
    return AdapterResult(
        package=pkg,
        warnings=warnings,
        source_diagnostics=diagnostics,
        capability_disclosure=disclosure,
        reconciliation_receipt=receipt,
    )
