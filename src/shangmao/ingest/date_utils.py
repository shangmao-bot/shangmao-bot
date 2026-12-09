"""全链路 ERP 日期与过账时间标准化工具（ING-09 / ING-10）。

统一处理 Excel 原生 datetime/序列号、ISO UTC(Z) 跨午夜转 Asia/Shanghai、
非补零斜杠/点号/中文年月日，并显式拒绝 DD/MM/YYYY 歧义格式与非法日历日。
"""

from __future__ import annotations

import math
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

SH_TZ = ZoneInfo("Asia/Shanghai")
_EXCEL_EPOCH = date(1899, 12, 30)

_AMBIGUOUS_DMY_RE = re.compile(r"^\d{1,2}[./-]\d{1,2}[./-]\d{4}(?:\b|[\sT])")
_NUMERIC_SERIAL_RE = re.compile(r"^\d+(?:\.\d+)?$")
_COMPACT_YMD_RE = re.compile(r"^(19\d{2}|20\d{2})(\d{2})(\d{2})$")
_FLEX_DT_RE = re.compile(
    r"^(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?"
    r"(?:[\sT]+(\d{1,2}):(\d{2})(?::(\d{2})(?:\.(\d{1,6}))?)?\s*(Z|[+-]\d{2}:?\d{2})?)?$"
)


def _parse_tz(tz_raw: str) -> timezone:
    if tz_raw == "Z":
        return timezone.utc
    compact = tz_raw.replace(":", "")
    sign = 1 if compact[0] == "+" else -1
    hh = int(compact[1:3])
    mm = int(compact[3:5])
    if hh > 23 or mm > 59:
        raise ValueError(f"非法时区偏移: {tz_raw!r}")
    return timezone(sign * timedelta(hours=hh, minutes=mm))


def _from_excel_serial(serial: float, field_name: str, raw: Any) -> str:
    if not math.isfinite(serial) or serial < 25569 or serial > 60000:
        raise ValueError(f"{field_name} 非法 Excel 日期序列号: {raw!r}")
    days = int(serial)
    frac = serial - days
    base_dt = datetime(_EXCEL_EPOCH.year, _EXCEL_EPOCH.month, _EXCEL_EPOCH.day) + timedelta(
        days=days,
        seconds=round(frac * 86400),
    )
    return base_dt.date().isoformat()


def has_time_component(value: Any) -> bool:
    """判断原始日期字段是否附带有效时分信息（供落账时间复用）。"""
    if isinstance(value, datetime):
        return True
    if not isinstance(value, str):
        return False
    m = _FLEX_DT_RE.match(value.strip())
    return bool(m and m.group(4) is not None)


def normalize_date_str(value: Any, *, field_name: str = "business_date") -> str:
    """将多种合法 ERP 日期表达统一归一化为 Asia/Shanghai YYYY-MM-DD。"""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{field_name} 缺少有效日期: {value!r}")
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(SH_TZ).date().isoformat()
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (int, float)):
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            raise ValueError(f"{field_name} 出现 NaN/Inf 日期: {value!r}")
        if float(value).is_integer():
            iv = int(value)
            m8 = _COMPACT_YMD_RE.match(str(iv))
            if m8:
                return date(int(m8.group(1)), int(m8.group(2)), int(m8.group(3))).isoformat()
        return _from_excel_serial(float(value), field_name, value)

    raw = str(value).strip()
    if not raw:
        raise ValueError(f"{field_name} 不能为空日期")
    if _AMBIGUOUS_DMY_RE.match(raw):
        raise ValueError(
            f"{field_name} 日期格式存在月/日歧义（禁止 DD/MM/YYYY 或 MM/DD/YYYY）: {value!r}"
        )
    m8 = _COMPACT_YMD_RE.match(raw)
    if m8:
        return date(int(m8.group(1)), int(m8.group(2)), int(m8.group(3))).isoformat()
    if _NUMERIC_SERIAL_RE.match(raw):
        return _from_excel_serial(float(raw), field_name, value)

    m = _FLEX_DT_RE.match(raw)
    if not m:
        raise ValueError(f"{field_name} 无法识别的日期格式: {value!r}")
    y, mon, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
    d_obj = date(y, mon, day)
    if m.group(4) is not None:
        hh, mm = int(m.group(4)), int(m.group(5))
        ss = int(m.group(6) or 0)
        us = int((m.group(7) or "0").ljust(6, "0"))
        if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
            raise ValueError(f"{field_name} 时刻超界: {value!r}")
        tz_raw = m.group(8)
        if tz_raw:
            dt_obj = datetime(y, mon, day, hh, mm, ss, us, tzinfo=_parse_tz(tz_raw))
            return dt_obj.astimezone(SH_TZ).date().isoformat()
    return d_obj.isoformat()


def normalize_optional_date_str(value: Any, *, field_name: str = "date") -> str | None:
    """允许为空的可选日期归一化；非空值仍走严格校验。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    return normalize_date_str(value, field_name=field_name)


def normalize_posted_at_str(
    value: Any, fallback_date: str, *, default_time: str = "18:00:00"
) -> str:
    """将过账时间标准化为带 +08:00 时区的 ISO 时间戳；空值或纯日期落当日 default_time+08:00。"""
    fb = normalize_date_str(fallback_date, field_name="business_date")
    if value is None or (isinstance(value, str) and not value.strip()):
        return f"{fb}T{default_time}+08:00"
    if isinstance(value, datetime):
        dt = value.astimezone(SH_TZ) if value.tzinfo is not None else value.replace(tzinfo=SH_TZ)
        return dt.isoformat(timespec="seconds")
    if isinstance(value, date):
        return f"{value.isoformat()}T{default_time}+08:00"

    raw = str(value).strip()
    if _AMBIGUOUS_DMY_RE.match(raw):
        raise ValueError(f"posted_at 日期格式存在月/日歧义: {value!r}")
    m = _FLEX_DT_RE.match(raw)
    if not m:
        # 兼容纯数字或紧凑 YYYYMMDD
        d_norm = normalize_date_str(raw, field_name="posted_at")
        return f"{d_norm}T{default_time}+08:00"
    y, mon, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
    d_obj = date(y, mon, day)
    if m.group(4) is None:
        return f"{d_obj.isoformat()}T{default_time}+08:00"
    hh, mm = int(m.group(4)), int(m.group(5))
    ss = int(m.group(6) or 0)
    if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
        raise ValueError(f"posted_at 时刻超界: {value!r}")
    tz_raw = m.group(8)
    tz = _parse_tz(tz_raw) if tz_raw else SH_TZ
    dt_obj = datetime(y, mon, day, hh, mm, ss, tzinfo=tz).astimezone(SH_TZ)
    return dt_obj.isoformat(timespec="seconds")
