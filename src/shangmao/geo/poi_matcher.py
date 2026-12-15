"""三层确定性本地 POI 去重与空白高潜售点落库（V22-WO-02）。

去重规则（全在客户本机完成，零原始坐标或店名出网）：
1. 第一层：已有 amap_poi 外链映射，或规范化电话命中且距离 < 150m -> 确定老客；
2. 第二层：清洗泛词后的店名二元组相似度 + 距离衰减（< 80m 高置信归并，> 300m 绝不自动合并，
   中间灰区单列 ambiguous_review 待核）；
3. 第三层：未匹配快消终端落入 mkt_prospect_outlets，本机算好顺路最近老客档位与同业态邻域。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.geo.grid_scanner import (
    DistanceBand,
    coord_to_grid_key,
    distance_m_to_band,
    haversine_m,
)

FormatCode = Literal[
    "cvs_chain",
    "mini_mart",
    "supermarket",
    "restaurant_dining",
    "tobacco_liquor",
    "school_campus_shop",
    "wholesale_b2b",
    "specialty_other",
]
ChainSignal = Literal["known_central_buy", "suspected_chain", "independent", "unknown"]

_NON_WORD_RE = re.compile(r"[^\u4e00-\u9fffA-Za-z0-9]+")
_GENERIC_SHOP_WORDS = (
    "有限公司",
    "有限责任公司",
    "经营部",
    "门市部",
    "便利店",
    "小卖部",
    "副食店",
    "烟酒店",
    "大超市",
    "超市",
    "百货",
    "商行",
    "商店",
    "副食",
    "烟酒",
    "分店",
    "直营店",
    "总店",
)
_KNOWN_CENTRAL_BUY_PREFIXES = (
    "美宜佳",
    "罗森",
    "全家",
    "7-ELEVEN",
    "711",
    "盒马",
    "沃尔玛",
    "永辉",
    "大润发",
    "华润万家",
    "瑞幸",
    "蜜雪冰城",
    "绝味",
)


@dataclass(frozen=True)
class ExistingStoreGeo:
    customer_id: int
    name: str
    format_code: FormatCode
    lng: float | None = None
    lat: float | None = None
    phone_digits: str = ""
    amap_poi_id: str = ""
    assigned_sales_rep_id: str | None = None
    region_label: str = ""


@dataclass(frozen=True)
class PoiMatchDecision:
    status: Literal["matched_existing", "ambiguous_review", "blank_prospect"]
    matched_customer_id: int | None
    similarity: float
    distance_m: float | None
    prospect_id: str | None = None
    nearest_customer_id: int | None = None
    nearest_distance_band: DistanceBand = "unknown"
    nearby_same_format_customer_ids: tuple[int, ...] = ()
    format_code: FormatCode = "mini_mart"
    chain_signal: ChainSignal = "unknown"
    grid_key: str = ""


def normalize_phone_digits(raw: str) -> str:
    digits = "".join(ch for ch in raw if ch.isdigit())
    return digits[-11:] if len(digits) >= 11 else digits


def clean_shop_name(name: str) -> str:
    cleaned = _NON_WORD_RE.sub("", name).lower()
    for word in _GENERIC_SHOP_WORDS:
        cleaned = cleaned.replace(word.lower(), "")
    return cleaned.strip() or _NON_WORD_RE.sub("", name).lower()


def bigram_similarity(a: str, b: str) -> float:
    sa, sb = clean_shop_name(a), clean_shop_name(b)
    if not sa or not sb:
        return 0.0
    if sa == sb:
        return 1.0
    if len(sa) == 1 or len(sb) == 1:
        return 1.0 if sa in sb or sb in sa else 0.0
    bg_a = {sa[i : i + 2] for i in range(len(sa) - 1)}
    bg_b = {sb[i : i + 2] for i in range(len(sb) - 1)}
    return (2.0 * len(bg_a & bg_b)) / (len(bg_a) + len(bg_b))


def map_typecode_to_format(typecode: str, name: str = "") -> FormatCode:
    tc = typecode.strip()
    if tc.startswith("0602"):
        return "cvs_chain" if detect_chain_signal(name) != "independent" else "mini_mart"
    if tc.startswith("0604"):
        return "supermarket"
    if tc.startswith("050"):
        return "restaurant_dining"
    if "烟酒" in name or "酒行" in name:
        return "tobacco_liquor"
    if "校园" in name or "学校" in name or "小卖部" in name:
        return "school_campus_shop"
    if "批发" in name:
        return "wholesale_b2b"
    if tc.startswith("0601"):
        return "mini_mart"
    return "specialty_other"


def detect_chain_signal(name: str) -> ChainSignal:
    upper = name.upper()
    for prefix in _KNOWN_CENTRAL_BUY_PREFIXES:
        if prefix.upper() in upper:
            return "known_central_buy"
    if ("(" in name and "店)" in name) or ("（" in name and "店）" in name):
        return "suspected_chain"
    return "independent"


def parse_poi_coord(poi: dict[str, Any]) -> tuple[float, float] | None:
    loc = str(poi.get("location") or "")
    parts = loc.split(",")
    if len(parts) != 2:
        return None
    try:
        return float(parts[0]), float(parts[1])
    except ValueError:
        return None


def match_poi_against_customers(
    poi: dict[str, Any],
    existing_stores: list[ExistingStoreGeo],
) -> PoiMatchDecision | None:
    """三层确定性本地匹配；无法解析坐标的 POI 返回 None。"""
    coord = parse_poi_coord(poi)
    if coord is None:
        return None
    lng, lat = coord
    poi_id = str(poi.get("id") or "").strip()
    poi_name = str(poi.get("name") or "").strip()
    poi_phone = normalize_phone_digits(str(poi.get("tel") or ""))
    poi_typecode = str(poi.get("typecode") or "")
    fmt = map_typecode_to_format(poi_typecode, poi_name)
    chain_sig = detect_chain_signal(poi_name)
    grid_key = coord_to_grid_key(lng, lat)

    # Layer 1: exact external POI ID link
    if poi_id:
        for st in existing_stores:
            if st.amap_poi_id and st.amap_poi_id == poi_id:
                dist = (
                    haversine_m(lng, lat, st.lng, st.lat)
                    if st.lng is not None and st.lat is not None
                    else None
                )
                return PoiMatchDecision(
                    status="matched_existing",
                    matched_customer_id=st.customer_id,
                    similarity=1.0,
                    distance_m=round(dist, 1) if dist is not None else None,
                    format_code=fmt,
                    chain_signal=chain_sig,
                    grid_key=grid_key,
                )

    best_nearest_id: int | None = None
    best_nearest_dist: float | None = None
    nearby_same_fmt: list[int] = []
    best_name_match: tuple[float, float | None, ExistingStoreGeo] | None = None
    best_no_coord_match: tuple[float, ExistingStoreGeo] | None = None

    for st in existing_stores:
        if st.lng is None or st.lat is None:
            sim_nc = bigram_similarity(poi_name, st.name)
            if sim_nc >= 0.72 and (best_no_coord_match is None or sim_nc > best_no_coord_match[0]):
                best_no_coord_match = (sim_nc, st)
            continue

        dist = haversine_m(lng, lat, st.lng, st.lat)
        if best_nearest_dist is None or dist < best_nearest_dist:
            best_nearest_dist = dist
            best_nearest_id = st.customer_id
        if dist <= 1500.0 and st.format_code == fmt:
            nearby_same_fmt.append(st.customer_id)

        # Layer 1b: normalized phone match within 150m
        if poi_phone and st.phone_digits and poi_phone == st.phone_digits and dist <= 150.0:
            return PoiMatchDecision(
                status="matched_existing",
                matched_customer_id=st.customer_id,
                similarity=1.0,
                distance_m=dist,
                format_code=fmt,
                chain_signal=chain_sig,
                grid_key=grid_key,
            )

        # Layer 2: cleaned name similarity within 300m (> 300m NEVER auto-merged)
        if dist <= 300.0:
            sim = bigram_similarity(poi_name, st.name)
            if best_name_match is None or sim > best_name_match[0]:
                best_name_match = (sim, dist, st)

    if best_name_match is not None:
        sim, dist_opt, st = best_name_match
        if dist_opt is not None and dist_opt <= 80.0 and sim >= 0.72:
            return PoiMatchDecision(
                status="matched_existing",
                matched_customer_id=st.customer_id,
                similarity=round(sim, 3),
                distance_m=round(dist_opt, 1),
                format_code=fmt,
                chain_signal=chain_sig,
                grid_key=grid_key,
            )
        if sim >= 0.55:
            return PoiMatchDecision(
                status="ambiguous_review",
                matched_customer_id=st.customer_id,
                similarity=round(sim, 3),
                distance_m=round(dist_opt, 1) if dist_opt is not None else None,
                format_code=fmt,
                chain_signal=chain_sig,
                grid_key=grid_key,
            )

    if best_no_coord_match is not None:
        sim_nc, st_nc = best_no_coord_match
        return PoiMatchDecision(
            status="ambiguous_review",
            matched_customer_id=st_nc.customer_id,
            similarity=round(sim_nc, 3),
            distance_m=None,
            format_code=fmt,
            chain_signal=chain_sig,
            grid_key=grid_key,
        )

    # Layer 3: blank prospect candidate (deterministic local prospect ID)
    raw_key = f"{poi_id or poi_name}|{grid_key}".encode()
    prospect_id = f"PR_{hashlib.sha256(raw_key).hexdigest()[:12]}"
    return PoiMatchDecision(
        status="blank_prospect",
        matched_customer_id=None,
        similarity=0.0,
        distance_m=round(best_nearest_dist, 1) if best_nearest_dist is not None else None,
        prospect_id=prospect_id,
        nearest_customer_id=best_nearest_id,
        nearest_distance_band=distance_m_to_band(best_nearest_dist),
        nearby_same_format_customer_ids=tuple(nearby_same_fmt[:200]),
        format_code=fmt,
        chain_signal=chain_sig,
        grid_key=grid_key,
    )


def persist_blank_prospect(
    session: Session,
    tenant_id: str,
    *,
    decision: PoiMatchDecision,
    poi_name: str,
    business_proxy: dict[str, Any] | None = None,
    assigned_sales_rep_id: str | None = None,
    region_label: str = "",
) -> str:
    """将去重后的空白高潜候选店写入 mkt_prospect_outlets（不触碰 std_customers）。"""
    if decision.prospect_id is None:
        raise ValueError("仅 blank_prospect 决策允许写入 mkt_prospect_outlets")
    proxy = dict(business_proxy or {})
    proxy["nearby_same_format_customer_ids"] = list(decision.nearby_same_format_customer_ids)
    session.execute(
        text(
            """
            INSERT INTO mkt_prospect_outlets (
                tenant_id, prospect_id, name, format_code, grid_key,
                nearest_customer_id, nearest_distance_band, chain_signal,
                assigned_sales_rep_id, region_label, business_proxy_json, updated_at
            )
            VALUES (
                :tid, :prid, :name, :fmt, :gkey,
                :ncid, :dband, :csig,
                :rep, :region, CAST(:proxy AS JSONB), now()
            )
            ON CONFLICT (tenant_id, prospect_id) DO UPDATE SET
                name = EXCLUDED.name,
                format_code = EXCLUDED.format_code,
                grid_key = EXCLUDED.grid_key,
                nearest_customer_id = EXCLUDED.nearest_customer_id,
                nearest_distance_band = EXCLUDED.nearest_distance_band,
                chain_signal = EXCLUDED.chain_signal,
                business_proxy_json = EXCLUDED.business_proxy_json,
                updated_at = now()
            """
        ),
        {
            "tid": tenant_id,
            "prid": decision.prospect_id,
            "name": poi_name[:120],
            "fmt": decision.format_code,
            "gkey": decision.grid_key,
            "ncid": decision.nearest_customer_id,
            "dband": decision.nearest_distance_band,
            "csig": decision.chain_signal,
            "rep": assigned_sales_rep_id,
            "region": region_label,
            "proxy": json.dumps(proxy, ensure_ascii=False),
        },
    )
    return decision.prospect_id
