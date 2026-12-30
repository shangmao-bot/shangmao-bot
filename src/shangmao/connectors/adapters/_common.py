"""多厂商适配器共享确定性解析、格式化与流式 CSV/JSONL 工具层。"""

from __future__ import annotations

import codecs
import csv
import json
import re
from collections.abc import Iterator
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from shangmao.connectors.adapters import TabularReadResult, parse_optional_decimal
from shangmao.ingest.redaction import filter_whitelisted as _filter_whitelisted_row
from shangmao.ingest.redaction import is_pii_key as _is_pii_key
from shangmao.ingest.redaction import merge_whitelisted as _merge_whitelisted_columns
from shangmao.ingest.redaction import sanitize_payload as _sanitize_raw_payload
from shangmao.ingest.standard_package import snapshot_page_complete

__all__ = [
    "_filter_whitelisted_row",
    "_is_pii_key",
    "_merge_whitelisted_columns",
    "_sanitize_raw_payload",
]

_SUBTOTAL_LABELS = ("合计", "总计", "小计")
_NUMERIC_TOKEN_RE = re.compile(r"^[+-]?[\d,]+(?:\.\d+)?$")
_FILENAME_DATE_RE = re.compile(r"(20\d{2})[-_]?([01]\d)[-_]?([0-3]\d)")
_REP_SPLIT_RE = re.compile(r"[,，、;/；|\s]+")
_DOC_NO_DATE_RE = re.compile(r"^[A-Za-z]{2,6}(\d{2})(\d{2})(\d{2})")
_QTY_WITH_UNIT_RE = re.compile(r"^\s*([+-]?\d+(?:\.\d+)?)\s*([^\d\s,]+)?\s*$")
_DATE_RANGE_RE = re.compile(
    r"^\s*(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:\s+(\d{2}:\d{2}(?::\d{2})?))?"
    r"\s*(?:至|到|~|～|—|–|\.{2})\s*"
    r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:\s+(\d{2}:\d{2}(?::\d{2})?))?\s*$"
)


def customer_key(code: str, name: str) -> str:
    """仅用于适配器内归并。缺码的名称键不能覆盖真实编码。"""
    return f"code:{code.strip()}" if code.strip() else f"name:{name.strip()}"


def add_customer(
    customers: dict[str, dict[str, Any]],
    name: str,
    code: str,
    *,
    prefer_name: bool = False,
) -> str:
    """按编码归并客户主档：收集同码全部历史别名，并保证主档名与记录行序无关。"""
    clean_code = code.strip()
    clean_name = name.strip() or clean_code
    key = customer_key(clean_code, clean_name)
    existing = customers.get(key)
    if existing is None:
        customers[key] = {
            "external_code": clean_code or clean_name,
            "name": clean_name,
            "customer_role": "terminal",
            "aliases": [],
            "_master_named": bool(prefer_name),
            **({} if clean_code else {"key_quality": "name_fallback"}),
        }
        return key
    cur_name = str(existing.get("name") or "")
    cur_master = bool(existing.get("_master_named"))
    if prefer_name and clean_name and not cur_master:
        existing["_master_named"] = True
    if clean_name and clean_name != cur_name:
        aliases: list[str] = list(existing.get("aliases") or [])
        if prefer_name and not cur_master:
            # 主档名（如 stores.csv）优先于流水名；原流水名保留进历史别名
            if cur_name and cur_name not in aliases:
                aliases.append(cur_name)
            existing["name"] = clean_name
        elif prefer_name == cur_master:
            # 同等级多次出现不同名称时按字典序确定性定主名，彻底消除 CSV 行序依赖
            all_names = sorted({cur_name, clean_name, *aliases} - {""})
            existing["name"] = all_names[0]
            aliases = all_names[1:]
        else:
            if clean_name not in aliases:
                aliases.append(clean_name)
        existing["aliases"] = sorted(
            {a for a in aliases if a and a != existing["name"]}
        )
    return key


def customer_rows(customers: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    # 同批有实名编码时，只有名字的旁表不新增影子主档（含匹配到已编码主档的历史别名）。
    coded_names: set[str] = set()
    for k, r in customers.items():
        if k.startswith("code:"):
            coded_names.add(str(r["name"]))
            for al in r.get("aliases") or ():
                if al:
                    coded_names.add(str(al))
    out: list[dict[str, Any]] = []
    for k, r in customers.items():
        if k.startswith("code:") or r["name"] not in coded_names:
            row = {rk: rv for rk, rv in r.items() if rk != "_master_named"}
            if not row.get("aliases"):
                row.pop("aliases", None)
            out.append(row)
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


def _fmt_price_preserve(value: Any) -> str:
    """保留超过 2 位小数的源单价精度，避免落库单价提前量化导致与控制额产生分差。"""
    d = value if isinstance(value, Decimal) else Decimal(str(value))
    norm = d.normalize()
    exp = int(norm.as_tuple().exponent) if isinstance(norm.as_tuple().exponent, int) else 0
    if exp < -2:
        return format(norm, "f")
    return _fmt_yuan(d)


def _norm_dec_sig(d: Decimal | None, *, money: bool = False) -> str | None:
    if d is None:
        return None
    if money:
        return f"{d.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}"
    return _fmt_qty(d)


def _add_days_to_iso_date(iso_date: str, days: int) -> str | None:
    try:
        return (date.fromisoformat(iso_date) + timedelta(days=days)).isoformat()
    except ValueError:
        return None


def _extract_date_from_filename(path: Path) -> str | None:
    """从文件名提取日期；若包含日期区间（如 20261001-20261031），取最晚有效日期防时间穿越。"""
    valid_dates: list[date] = []
    for m in _FILENAME_DATE_RE.finditer(path.name):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if y < 1990 or y > 2100:
            continue
        try:
            valid_dates.append(date(y, mo, d))
        except ValueError:
            continue
    return max(valid_dates).isoformat() if valid_dates else None


def _normalize_po_status(raw: str) -> str:
    status = raw.strip().lower()
    if any(k in status for k in ("cancel", "void", "作废", "取消", "驳回")):
        return "cancelled"
    if "草稿" in status or "draft" in status:
        return "draft"
    if any(k in status for k in ("待审", "未审", "待确认", "未确认", "待入库", "未入库")):
        return "pending"
    if status in ("confirmed", "approved", "received", "completed") or any(
        k in status for k in ("已审核", "已确认", "已完成", "已入库", "已收货", "已结算")
    ):
        return "confirmed"
    return "pending"


def _parse_qty_with_unit(raw: str | None) -> tuple[Decimal | None, str]:
    """解析带单位后缀的数量（如 '50袋' -> (50, '袋')，'12.5kg' -> (12.5, 'kg')）。"""
    if raw is None:
        return None, "个"
    cleaned = str(raw).replace(",", "").strip()
    if not cleaned:
        return None, "个"
    m = _QTY_WITH_UNIT_RE.match(cleaned)
    if not m:
        return None, "个"
    dec, bad = parse_optional_decimal(m.group(1))
    if bad or dec is None:
        return None, "个"
    unit = (m.group(2) or "个").strip() or "个"
    return dec, unit


def _extract_doc_date(doc_no: str) -> str | None:
    """从舟谱标准单号（如 SK261101000001 / YS261101...）解析业务日期。"""
    m = _DOC_NO_DATE_RE.match(doc_no.strip())
    if not m:
        return None
    try:
        return date(2000 + int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
    except ValueError:
        return None


def _parse_iso_date_range(raw_val: str) -> tuple[str, str] | None:
    """严格解析并校验日历合法的完整日期区间；带非整日时分秒时收缩排除半截边界日。"""
    m = _DATE_RANGE_RE.match(str(raw_val or ""))
    if not m:
        return None
    try:
        d1 = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        d2 = date(int(m.group(5)), int(m.group(6)), int(m.group(7)))
    except ValueError:
        return None
    t1 = m.group(4)
    t2 = m.group(8)
    if t1 and t1 not in ("00:00", "00:00:00"):
        d1 = d1 + timedelta(days=1)
    if t2 and t2 not in ("23:59", "23:59:59"):
        d2 = d2 - timedelta(days=1)
    if d1 > d2:
        return None
    return d1.isoformat(), d2.isoformat()


def _split_kv_cell(cell: str) -> tuple[str, str] | None:
    for sep in ("：", ":"):
        if sep in cell:
            k, v = cell.split(sep, 1)
            k_s = k.strip()
            if k_s:
                return k_s, v.strip()
    return None


def _file_entry_meta(
    res: TabularReadResult,
    *,
    grain: str,
    key_columns: list[str],
) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "file": res.file,
        "sheet_name": res.sheet_name,
        "header_row_index": res.header_row_index,
        "headers": res.headers,
        "grain": grain,
        "key_columns": key_columns,
        "raw_row_count": res.raw_row_count,
        "skipped_subtotals": res.skipped_subtotals,
        "skipped_cover_sheets": res.skipped_sheets,
        "status": res.status,
    }
    if res.truncated_empty_tail:
        meta["truncated_empty_tail"] = True
    return meta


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


_CONV_EQ_RE = re.compile(r"^\s*1\s*[^\d=×*xX/]+\s*[=×*xX]\s*(\d+(?:\.\d+)?)\s*[^\d\s]*\s*$")
_CONV_SLASH_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*[^\d/]+/\s*[^\d/]+\s*$")


def parse_conv_factor_checked(raw: Any) -> tuple[Decimal, bool]:
    """解析换算系数，支持正小数与'1箱=12瓶'/'12瓶/箱'；0/负/乱码标 bad=True（ING-20）。"""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return Decimal(1), False
    dec, bad = parse_optional_decimal(raw)
    if not bad and dec is not None:
        if dec > Decimal(0):
            return dec, False
        return Decimal(1), True
    s = str(raw).strip()
    if "," in s:
        parts = [p.strip() for p in s.split(",") if p.strip()]
        if parts and all(_CONV_SLASH_RE.match(p) or _CONV_EQ_RE.match(p) for p in parts):
            acc = Decimal(1)
            for p in parts:
                m_eq = _CONV_EQ_RE.match(p)
                m_sl = _CONV_SLASH_RE.match(p)
                val_s = m_eq.group(1) if m_eq else (m_sl.group(1) if m_sl else "0")
                val_d = Decimal(val_s)
                if val_d <= Decimal(0):
                    return Decimal(1), True
                acc *= val_d
            return acc, False
    for pat in (_CONV_EQ_RE, _CONV_SLASH_RE):
        m = pat.match(s)
        if m:
            val_d = Decimal(m.group(1))
            if val_d > Decimal(0):
                return val_d, False
            return Decimal(1), True
    return Decimal(1), True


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


_AR_AGING_FIELD_ALIASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("bucket_0_30", ("bucket_0_30", "0-30天", "0~30天", "30天以内", "30天内", "0-30")),
    ("bucket_31_60", ("bucket_31_60", "31-60天", "31~60天", "31-60")),
    ("bucket_61_90", ("bucket_61_90", "61-90天", "61~90天", "61-90")),
    (
        "bucket_91_plus",
        ("bucket_91_plus", "bucket_90_plus", "91天以上", "90天以上", "90+", "91+", "超90天"),
    ),
    ("bucket_unknown", ("bucket_unknown", "未知账龄", "无日期账龄", "缺日期余额")),
    ("credit_balance", ("credit_balance", "预收余额", "贷方余额", "预收款")),
    ("overdue_1_30", ("overdue_1_30", "逾期1-30天", "逾期1~30天", "逾期30天内")),
    ("overdue_31_60", ("overdue_31_60", "逾期31-60天", "逾期31~60天")),
    (
        "overdue_61_plus",
        ("overdue_61_plus", "overdue_60_plus", "逾期61天以上", "逾期60天以上", "超60天逾期"),
    ),
    ("overdue_unknown", ("overdue_unknown", "缺账期余额", "逾期未知")),
)

_AP_OPTIONAL_MONEY_ALIASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("payable", ("payable", "应付毛额", "应付款", "应付货款", "货款应付")),
    ("prepayment", ("prepayment", "预付款", "预付厂家款", "预付余额", "预付货款")),
    ("overdue", ("overdue", "已逾期", "逾期应付", "已到期未付")),
    ("due_7d", ("due_7d", "0-7天", "本周到期", "7天内到期", "0-7天到期")),
    ("due_30d", ("due_30d", "8-30天", "本月到期", "30天内到期", "8-30天到期")),
    ("due_later", ("due_later", "31天以上", "其余", "其余到期", "30天以上到期")),
    ("due_unknown", ("due_unknown", "缺到期日", "缺到期日待核", "未知到期")),
)


def _pick_first_present(row: dict[str, Any], aliases: tuple[str, ...]) -> Any:
    for key in aliases:
        if key in row and row[key] not in (None, ""):
            return row[key]
    return None


def declared_snapshot_scope(row: dict[str, Any]) -> str:
    scope = str(
        _pick_first_present(row, ("snapshot_scope", "快照范围", "覆盖范围")) or ""
    ).strip().lower()
    return scope if scope in ("full", "partial") and snapshot_page_complete(row) else "unknown"


def _clean_currency_raw(raw: Any) -> Any:
    if isinstance(raw, str):
        return raw.strip().lstrip("¥￥").strip()
    return raw


def extract_ar_aging_extras(
    row: dict[str, Any],
) -> tuple[dict[str, Decimal], str | None, list[str]]:
    """从应收快照行解析可选自然账龄、贷方预收与合同逾期列（纯 Decimal，坏数报错）。"""
    parsed: dict[str, Decimal] = {}
    bad_fields: list[str] = []
    for field_name, aliases in _AR_AGING_FIELD_ALIASES:
        raw = _pick_first_present(row, aliases)
        if raw is None:
            continue
        dec, bad = parse_optional_decimal(_clean_currency_raw(raw))
        if bad or dec is None:
            bad_fields.append(f"{field_name}={raw!r}")
            continue
        if dec < Decimal(0):
            bad_fields.append(f"{field_name}<0({raw!r})")
            continue
        parsed[field_name] = dec
    return parsed, declared_snapshot_scope(row), bad_fields


def extract_ap_snapshot_dict(
    row: dict[str, Any],
    *,
    default_snapshot_date: str | None,
) -> tuple[dict[str, Any] | None, list[str]]:
    """从应付快照行解析标准 ap_snapshots 字典（纯 Decimal，坏数与负毛额 Fail-Closed）。"""
    errors: list[str] = []
    sup_name = str(
        _pick_first_present(
            row, ("supplier_name", "供应商名称", "供应商", "往来单位", "厂家名称")
        )
        or ""
    ).strip()
    if not sup_name:
        return None, errors
    sup_code = str(
        _pick_first_present(row, ("supplier_code", "供应商编码", "供应商ID", "往来编码")) or ""
    ).strip()
    bal_raw = _pick_first_present(
        row, ("balance", "期末余额", "应付余额", "当前应付", "往来余额")
    )
    if bal_raw is None:
        return None, errors
    bal_dec, bal_bad = parse_optional_decimal(_clean_currency_raw(bal_raw))
    if bal_bad or bal_dec is None:
        errors.append(f"{sup_name}:balance={bal_raw!r}")
        return None, errors
    snap_raw = str(
        _pick_first_present(row, ("snapshot_date", "快照日期", "截止日期", "日期")) or ""
    ).strip()
    snap_date = (
        snap_raw[:10]
        if len(snap_raw) >= 10 and snap_raw[4:5] == "-"
        else default_snapshot_date
    )
    if not snap_date:
        errors.append(f"{sup_name}:missing_snapshot_date")
        return None, errors

    out: dict[str, Any] = {
        "snapshot_date": snap_date,
        "supplier_name": sup_name,
        "balance": _fmt_yuan(bal_dec),
    }
    if sup_code:
        out["supplier_code"] = sup_code
    brand_raw = str(
        _pick_first_present(row, ("brand_code", "brand", "品牌", "品牌编码")) or ""
    ).strip()
    if brand_raw:
        out["brand_code"] = brand_raw
    party_raw = str(_pick_first_present(row, ("party_key",)) or "").strip()
    if party_raw:
        out["party_key"] = party_raw
    out["snapshot_scope"] = declared_snapshot_scope(row)

    for field_name, aliases in _AP_OPTIONAL_MONEY_ALIASES:
        raw = _pick_first_present(row, aliases)
        if raw is None:
            continue
        dec, bad = parse_optional_decimal(_clean_currency_raw(raw))
        if bad or dec is None or dec < Decimal(0):
            errors.append(f"{sup_name}:{field_name}={raw!r}")
            continue
        out[field_name] = _fmt_yuan(dec)
    return out, errors
