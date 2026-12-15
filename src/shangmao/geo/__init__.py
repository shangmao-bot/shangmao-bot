"""客户自带高德企业版 Key 采集与本地去重包（V22-WO-02）。"""

from __future__ import annotations

from shangmao.geo.amap_client import (
    AmapApiError,
    AmapClient,
    AmapNotConfiguredError,
    AmapQuotaExceededError,
    AmapZeroEgressBlockedError,
    GeoPoint,
    doctor_check_amap,
    redact_amap_key,
)
from shangmao.geo.grid_scanner import (
    DryRunScanEstimate,
    collect_grid_prior,
    coord_to_grid_key,
    count_to_competitor_band,
    count_to_facility_band,
    distance_m_to_band,
    estimate_grid_scan_cost,
    estimate_polygon_scan_max_calls,
    haversine_m,
    scan_polygon_adaptive,
    upsert_grid_prior,
)
from shangmao.geo.poi_matcher import (
    ExistingStoreGeo,
    PoiMatchDecision,
    match_poi_against_customers,
    persist_blank_prospect,
)

__all__ = [
    "AmapApiError",
    "AmapClient",
    "AmapNotConfiguredError",
    "AmapQuotaExceededError",
    "AmapZeroEgressBlockedError",
    "DryRunScanEstimate",
    "ExistingStoreGeo",
    "GeoPoint",
    "PoiMatchDecision",
    "collect_grid_prior",
    "coord_to_grid_key",
    "count_to_competitor_band",
    "count_to_facility_band",
    "distance_m_to_band",
    "doctor_check_amap",
    "estimate_grid_scan_cost",
    "estimate_polygon_scan_max_calls",
    "haversine_m",
    "match_poi_against_customers",
    "persist_blank_prospect",
    "redact_amap_key",
    "scan_polygon_adaptive",
    "upsert_grid_prior",
]
