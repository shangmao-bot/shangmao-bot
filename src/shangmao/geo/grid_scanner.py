"""500m 网格共享省流采集与自适应四叉树区域空白扫描（V22-WO-02）。

合规与隐私红线：
- 仅落库 500m 网格分档计数（geo_grid_priors），不囤积全城原始 POI 底层库；
- 同 500m 网格内多家老店共享一次环境查询，典型可省 ~80% 配额；
- 设施数与竞品数一律分档（0 / 1_2 / 3_5 / 6_10 / gt_10），防止后续出网时反推精确位置。
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.geo.amap_client import AmapClient, GeoPoint

FacilityBand = Literal["0", "1_2", "3_5", "6_10", "gt_10"]
CompetitorBand = Literal["0", "1_2", "3_5", "gt_5"]
DistanceBand = Literal["le_300m", "300_800m", "800_1500m", "1500_3000m", "gt_3000m", "unknown"]

# 约 500m 网格步长（纬度 0.0045° ≈ 500m，经度 0.0052° ≈ 500m@中纬）
_LAT_STEP = 0.0045
_LNG_STEP = 0.0052

# 快消终端重点 POI 分类码（便利店/超市/烟酒副食/餐饮）
FMCG_OUTLET_TYPECODES = "060100|060200|060400|050100|050200|050300"

# 7 组周边环境设施查询类型码
FACILITY_TYPECODE_GROUPS: dict[str, str] = {
    "residential": "120300",
    "office": "120200|170100",
    "school": "141200",
    "factory_park": "170300|120100",
    "hospital": "090100|090200",
    "transport": "150100|150200|150500",
    "food_entertainment": "050100|050300|080300",
    "convenience_retail": "060200|060400",
}

_QUADTREE_SPLIT_LIMIT = 200
_QUADTREE_MAX_DEPTH = 4
_GRID_PRIOR_TTL_DAYS = 180


def coord_to_grid_key(lng: float, lat: float) -> str:
    """将经纬度映射为 500m 粗格键（仅用于本地共享与去重，不直接出网）。"""
    gx = math.floor(lng / _LNG_STEP)
    gy = math.floor(lat / _LAT_STEP)
    return f"g500_{gx}_{gy}"


def grid_key_center(grid_key: str) -> GeoPoint:
    parts = grid_key.split("_")
    if len(parts) != 3 or parts[0] != "g500":
        raise ValueError(f"非法网格键: {grid_key!r}")
    gx, gy = int(parts[1]), int(parts[2])
    return GeoPoint(lng=(gx + 0.5) * _LNG_STEP, lat=(gy + 0.5) * _LAT_STEP)


def haversine_m(lng1: float, lat1: float, lng2: float, lat2: float) -> float:
    """两点球面距离（米），纯本机计算。"""
    r = 6371000.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lng2 - lng1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def count_to_facility_band(count: int) -> FacilityBand:
    if count <= 0:
        return "0"
    if count <= 2:
        return "1_2"
    if count <= 5:
        return "3_5"
    if count <= 10:
        return "6_10"
    return "gt_10"


def count_to_competitor_band(count: int) -> CompetitorBand:
    if count <= 0:
        return "0"
    if count <= 2:
        return "1_2"
    if count <= 5:
        return "3_5"
    return "gt_5"


def distance_m_to_band(distance_m: float | None) -> DistanceBand:
    if distance_m is None or distance_m < 0:
        return "unknown"
    if distance_m <= 300:
        return "le_300m"
    if distance_m <= 800:
        return "300_800m"
    if distance_m <= 1500:
        return "800_1500m"
    if distance_m <= 3000:
        return "1500_3000m"
    return "gt_3000m"


def estimate_polygon_scan_max_calls(
    *,
    max_depth: int = _QUADTREE_MAX_DEPTH,
    max_pages_per_leaf: int = 8,
) -> int:
    """按自适应四叉树最大深度与单叶最多翻页数给出多边形扫描最坏调用上界。"""
    depth = max(0, int(max_depth))
    pages = max(1, int(max_pages_per_leaf))
    internal_nodes = sum(4**d for d in range(depth))
    leaf_calls = (4**depth) * pages
    return internal_nodes + leaf_calls


@dataclass(frozen=True)
class DryRunScanEstimate:
    input_store_count: int
    unique_grid_count: int
    calls_without_sharing: int
    estimated_calls: int
    savings_ratio: float
    fits_monthly_cap: bool
    monthly_cap: int
    used_this_month: int = 0
    remaining_monthly_cap: int = 1500


def estimate_grid_scan_cost(
    store_points: list[GeoPoint],
    *,
    monthly_cap: int = 1500,
    polygon_scan_calls: int = 0,
    used_this_month: int = 0,
) -> DryRunScanEstimate:
    """--dry-run 预估 500m 网格共享 + 多边形扫描后的高德调用次数与月度剩余额度（零出网）。"""
    calls_per_grid = len(FACILITY_TYPECODE_GROUPS) + 1  # 8 设施组 + 1 竞品圈
    unique_grids = {coord_to_grid_key(pt.lng, pt.lat) for pt in store_points}
    poly_calls = max(0, int(polygon_scan_calls))
    used_cnt = max(0, int(used_this_month))
    raw_calls = len(store_points) * calls_per_grid + poly_calls
    est_calls = len(unique_grids) * calls_per_grid + poly_calls
    savings = round(1.0 - (est_calls / raw_calls), 4) if raw_calls > 0 else 0.0
    remaining = max(0, monthly_cap - used_cnt)
    return DryRunScanEstimate(
        input_store_count=len(store_points),
        unique_grid_count=len(unique_grids),
        calls_without_sharing=raw_calls,
        estimated_calls=est_calls,
        savings_ratio=savings,
        fits_monthly_cap=(used_cnt + est_calls <= monthly_cap),
        monthly_cap=monthly_cap,
        used_this_month=used_cnt,
        remaining_monthly_cap=remaining,
    )


def collect_grid_prior(
    client: AmapClient, grid_key: str
) -> tuple[dict[str, FacilityBand], dict[str, CompetitorBand]]:
    """采集单个 500m 网格的分档设施计数与三圈竞品密度（仅保留分档统计，不落原始 POI）。"""
    center = grid_key_center(grid_key)
    facility_bands: dict[str, FacilityBand] = {}
    for group_name, typecodes in FACILITY_TYPECODE_GROUPS.items():
        total, _ = client.around_search(
            center.lng, center.lat, types=typecodes, radius_m=500, page=1, offset=1
        )
        facility_bands[group_name] = count_to_facility_band(total)

    # 一次 1000m 搜索估算三圈同类竞品密度
    _, comp_pois = client.around_search(
        center.lng,
        center.lat,
        types="060200|060400",
        radius_m=1000,
        page=1,
        offset=25,
    )
    c_300, c_600, c_1000 = 0, 0, 0
    for poi in comp_pois:
        raw_dist = poi.get("distance")
        try:
            d = float(raw_dist) if raw_dist not in (None, "", []) else 1001.0
        except (TypeError, ValueError):
            d = 1001.0
        if d < 300:
            c_300 += 1
        elif d < 600:
            c_600 += 1
        elif d <= 1000:
            c_1000 += 1
    comp_bands: dict[str, CompetitorBand] = {
        "lt_300m": count_to_competitor_band(c_300),
        "300_600m": count_to_competitor_band(c_600),
        "600_1000m": count_to_competitor_band(c_1000),
    }
    return facility_bands, comp_bands


def upsert_grid_prior(
    session: Session,
    tenant_id: str,
    grid_key: str,
    facility_bands: dict[str, FacilityBand],
    competitor_bands: dict[str, CompetitorBand],
    *,
    observed_at: datetime | None = None,
) -> None:
    now = observed_at or datetime.now(timezone.utc)
    expires = now + timedelta(days=_GRID_PRIOR_TTL_DAYS)
    session.execute(
        text(
            """
            INSERT INTO geo_grid_priors (
                tenant_id, grid_key, facility_bands_json, competitor_bands_json,
                observed_at, expires_at, updated_at
            )
            VALUES (
                :tid, :gkey, CAST(:fb AS JSONB), CAST(:cb AS JSONB),
                :obs, :exp, now()
            )
            ON CONFLICT (tenant_id, grid_key) DO UPDATE SET
                facility_bands_json = EXCLUDED.facility_bands_json,
                competitor_bands_json = EXCLUDED.competitor_bands_json,
                observed_at = EXCLUDED.observed_at,
                expires_at = EXCLUDED.expires_at,
                updated_at = now()
            """
        ),
        {
            "tid": tenant_id,
            "gkey": grid_key,
            "fb": json.dumps(facility_bands, ensure_ascii=False),
            "cb": json.dumps(competitor_bands, ensure_ascii=False),
            "obs": now,
            "exp": expires,
        },
    )


def scan_polygon_adaptive(
    client: AmapClient,
    lng_min: float,
    lat_min: float,
    lng_max: float,
    lat_max: float,
    *,
    types: str = FMCG_OUTLET_TYPECODES,
    max_depth: int = _QUADTREE_MAX_DEPTH,
) -> list[dict[str, Any]]:
    """自适应四叉树扫描片区快消 POI：单格满 200 条自动 4 分裂，自动按 POI ID 去重。"""
    seen_ids: set[str] = set()
    collected: list[dict[str, Any]] = []

    def _recurse(x0: float, y0: float, x1: float, y1: float, depth: int) -> None:
        total, first_page = client.polygon_search(x0, y0, x1, y1, types=types, page=1, offset=25)
        if total >= _QUADTREE_SPLIT_LIMIT and depth < max_depth:
            mx = (x0 + x1) / 2.0
            my = (y0 + y1) / 2.0
            _recurse(x0, y0, mx, my, depth + 1)
            _recurse(mx, y0, x1, my, depth + 1)
            _recurse(x0, my, mx, y1, depth + 1)
            _recurse(mx, my, x1, y1, depth + 1)
            return

        pages = min(8, math.ceil(total / 25)) if total > 0 else 0
        for p in first_page:
            pid = str(p.get("id", ""))
            if pid and pid not in seen_ids:
                seen_ids.add(pid)
                collected.append(p)
        for page_idx in range(2, pages + 1):
            _, more = client.polygon_search(x0, y0, x1, y1, types=types, page=page_idx, offset=25)
            for p in more:
                pid = str(p.get("id", ""))
                if pid and pid not in seen_ids:
                    seen_ids.add(pid)
                    collected.append(p)

    _recurse(lng_min, lat_min, lng_max, lat_max, 0)
    return collected
