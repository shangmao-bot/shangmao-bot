"""拉卡拉云掌柜专用表头声明、PII 剥离、日期效期与订单状态解析器。"""

from __future__ import annotations

import re
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from zoneinfo import ZoneInfo

from shangmao.connectors.adapters import parse_optional_decimal
from shangmao.connectors.adapters._common import (
    _cents_to_yuan_str,
    _fmt_qty,
    _round_cents,
)

_SH_TZ = ZoneInfo("Asia/Shanghai")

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
_STD_AR_CSV_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("store_name", "balance"),
    ("customer_name", "balance"),
    ("结算单位", "期末余额"),
    ("客户名称", "期末余额"),
    ("客户名称", "应收余额"),
)
_STD_AP_CSV_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("supplier_name", "balance"),
    ("供应商", "期末余额"),
    ("供应商名称", "期末余额"),
    ("供应商", "应付余额"),
    ("供应商名称", "应付余额"),
)
_STD_PROMO_CSV_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("promotion_id", "name"),
    ("promotion_id", "type"),
)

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
_PII_SAFE_EXCEPTIONS: frozenset[str] = frozenset({"warehouse_area", "area_name", "areaname"})


def _strip_lakala_pii(rec: dict[str, Any]) -> dict[str, Any]:
    """复用全仓共享脱敏器剔除拉卡拉导出中的个人隐私字段，并叠加拉卡拉专有扩展键剥离。"""
    from shangmao.ingest.redaction import is_pii_key, sanitize_payload

    out: dict[str, Any] = {}
    for k, v in rec.items():
        kl = str(k).strip().lower()
        if kl in _PII_SAFE_EXCEPTIONS:
            out[k] = sanitize_payload(v, safe_exceptions=_PII_SAFE_EXCEPTIONS)
            continue
        if kl in _PII_EXACT_KEYS or is_pii_key(k, safe_exceptions=_PII_SAFE_EXCEPTIONS):
            continue
        out[k] = sanitize_payload(v, safe_exceptions=_PII_SAFE_EXCEPTIONS)
    return out


def _normalize_lakala_date(raw: Any) -> str | None:
    """将常见日期格式（含 UTC 带时区 ISO 与 8 位 YYYYMMDD）规整为 +08:00 的 YYYY-MM-DD。"""
    if raw is None or isinstance(raw, bool):
        return None
    s = str(raw).strip()
    if not s or s.lower() in ("0", "0.0", "00000000", "0000-00-00", "none", "null", "-", "—"):
        return None
    m_ts = _ISO_TS_RE.match(s)
    if m_ts and m_ts.group(3):
        try:
            iso_s = s[:-1] + "+00:00" if s.endswith("Z") else s
            if len(m_ts.group(3)) == 5 and m_ts.group(3)[0] in "+-":
                iso_s = f"{iso_s[:-2]}:{iso_s[-2:]}"
            dt_sh = datetime.fromisoformat(iso_s).astimezone(_SH_TZ)
            if 1990 <= dt_sh.year <= 2100:
                return dt_sh.date().isoformat()
            return None
        except ValueError:
            pass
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
            if m.group(3):
                try:
                    iso_s = s[:-1] + "+00:00" if s.endswith("Z") else s
                    if len(m.group(3)) == 5 and m.group(3)[0] in "+-":
                        iso_s = f"{iso_s[:-2]}:{iso_s[-2:]}"
                    dt_sh = datetime.fromisoformat(iso_s).astimezone(_SH_TZ)
                    if 1990 <= dt_sh.year <= 2100:
                        return dt_sh.isoformat(timespec="seconds")
                except ValueError:
                    pass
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
