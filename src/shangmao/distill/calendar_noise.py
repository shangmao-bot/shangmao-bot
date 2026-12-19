"""离线法定假日与区域节庆、连续大雨排噪宽限引擎（100% 离线零出网）。

职责：
- `load_national_festival_packs()`：经 `shangmao.paths` 定位内置
  `configs_v2/context_packs/national_festivals_2025_2027.yaml`，严禁 `parents[3]` 硬编码；
- `evaluate_store_noise_grace()`：结合离线节假日窗口与（若表已存在）
  `distill_area_context_configs` + `distill_rain_shock_events`，按门店自身采购周期返回
  顺延宽限天数与排噪标签。缺表/空表时优雅回退离线日历，绝不报错。
"""

from __future__ import annotations

import functools
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.paths import v2_configs_dir

_CONTEXT_PACK_PATH = Path("context_packs") / "national_festivals_2025_2027.yaml"

# 门店自身采购周期参与动态封顶的上限（与 0042 大雨 grace_days CHECK 上限一致）
_MAX_GRACE_DAYS = 15
# 长周期门店放宽阈值：采购周期超过该天数后，每 5 天加 1 天宽限
_LONG_CYCLE_FLOOR_DAYS = 15


@functools.lru_cache(maxsize=1)
def load_national_festival_packs() -> dict[str, Any]:
    """加载内置离线节庆包。仅经 `shangmao.paths` 解析路径，零出网、零硬编码。"""
    path = v2_configs_dir() / _CONTEXT_PACK_PATH
    raw = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict):
        raise ValueError(f"节庆包格式非法: {path}")
    return raw


def _table_exists(session: Session, table_name: str) -> bool:
    """当前会话内轻量查系统目录，零额外连接、零 try/except 吞错。"""
    return bool(
        session.scalar(
            text("SELECT to_regclass(:qualified) IS NOT NULL"),
            {"qualified": f"public.{table_name}"},
        )
    )


def _load_area_context(
    session: Session, tenant_id: str, area_key: str
) -> dict[str, Any] | None:
    if not _table_exists(session, "distill_area_context_configs"):
        return None
    row = (
        session.execute(
            text(
                "SELECT county_adcode, festival_pack_code, enabled_festivals,"
                "       rain_grace_enabled"
                " FROM distill_area_context_configs"
                " WHERE tenant_id = :t AND area_key = :ak"
            ),
            {"t": tenant_id, "ak": area_key},
        )
        .mappings()
        .first()
    )
    return dict(row) if row is not None else None


def _latest_rain_event(
    session: Session, tenant_id: str, county_adcode: str, as_of_date: date
) -> dict[str, Any] | None:
    if not county_adcode or not _table_exists(session, "distill_rain_shock_events"):
        return None
    row = (
        session.execute(
            text(
                "SELECT grace_days, label FROM distill_rain_shock_events"
                " WHERE tenant_id = :t AND county_adcode = :c"
                "   AND start_date <= :d AND (end_date + grace_days) >= :d"
                " ORDER BY start_date DESC, event_id DESC LIMIT 1"
            ),
            {"t": tenant_id, "c": county_adcode, "d": as_of_date},
        )
        .mappings()
        .first()
    )
    return dict(row) if row is not None else None


def _adjust_grace(base_grace: int, median_interval_days: int) -> int:
    """门店自身采购周期动态封顶/顺延：保持节庆/大雨基础宽限基线，长周期门店适度
    放宽，且总宽限上限 `_MAX_GRACE_DAYS` 天。"""
    if base_grace <= 0:
        return 0
    grace = base_grace
    if median_interval_days > _LONG_CYCLE_FLOOR_DAYS:
        grace += (median_interval_days - _LONG_CYCLE_FLOOR_DAYS) // 5
    return min(grace, _MAX_GRACE_DAYS)


def evaluate_store_noise_grace(
    session: Session,
    tenant_id: str,
    *,
    as_of_date: date,
    area_key: str | None = None,
    median_interval_days: int = 10,
) -> tuple[int, str | None]:
    """返回 `(extra_grace_days, noise_reason_label)`。

    命中任一来源即给出最大宽限天数与对应排噪标签；当节庆与大雨同时命中时，
    取实际宽限天数更大的来源标签（相等时优先大雨标签）。无命中返回 `(0, None)`。
    """
    packs = load_national_festival_packs()

    best_grace = 0
    best_label: str | None = None
    best_is_rain = False

    def consider(grace: int, label: str | None, *, is_rain: bool = False) -> None:
        nonlocal best_grace, best_label, best_is_rain
        if grace <= 0:
            return
        if grace > best_grace or (grace == best_grace and is_rain and not best_is_rain):
            best_grace = grace
            best_label = label
            best_is_rain = is_rain

    for fest in packs.get("national_festivals", []):
        start = date.fromisoformat(fest["start_date"])
        end = date.fromisoformat(fest["end_date"])
        grace = int(fest.get("grace_days", 0))
        if start <= as_of_date <= end + timedelta(days=grace):
            consider(grace, f"{fest['name']}休市顺延")

    if area_key is not None:
        ctx = _load_area_context(session, tenant_id, area_key)
        if ctx is not None:
            enabled = ctx.get("enabled_festivals") or []
            region = packs.get("regional_contexts", {}).get(
                ctx.get("festival_pack_code") or "", {}
            )
            # 白名单语义：enabled_festivals 为空列表 => 不启用任何可选区域节庆；
            # 非空时按 key（兼容节庆中文 name）放行对应可选节庆。
            if enabled:
                enabled_keys = {str(item) for item in enabled}
                for opt in region.get("optional_festivals", []):
                    opt_key = opt.get("key")
                    opt_name = opt.get("name")
                    if opt_key not in enabled_keys and opt_name not in enabled_keys:
                        continue
                    if as_of_date.month in (opt.get("months") or []):
                        consider(int(opt.get("grace_days", 0)), opt.get("name"))
            if ctx.get("rain_grace_enabled") and ctx.get("county_adcode"):
                rain = _latest_rain_event(
                    session, tenant_id, ctx["county_adcode"], as_of_date
                )
                if rain is not None:
                    consider(int(rain["grace_days"]), rain["label"], is_rain=True)

    best_grace = _adjust_grace(best_grace, median_interval_days)
    return (best_grace, best_label)
