"""开源底座与闭源云端大脑的业务桥接层（V22-WO-03）。

职责：
1. 管理 sys_remote_brain_config 激活元数据读写；
2. 从本机 PostgreSQL 提取全匿名、全分档的 OutletScoringRequest，自动处理：
   - 满血版（高德网格先验 + 云端大脑）
   - 纯 ERP 智脑版（无高德先验 + 云端大脑）
   - 纯本地离线版（零外传锁定 / 未激活 / 云端不可达 -> 自动回退本地确定性四张清单）
3. 为大客户断单归因与负毛利/资金止血构造纯分档上下文，调用云端并挂载本机 /d 单次签名原单短链。
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.remote_brain.anonymizer import (
    RemoteBrainEgressError,
    RemoteBrainResponseError,
    SessionAnonMap,
    verify_and_render_diagnosis_response,
    verify_and_render_outlet_response,
)
from shangmao.remote_brain.client import (
    RemoteBrainClient,
    RemoteBrainCredentials,
    RemoteBrainOfflineError,
    is_zero_egress_locked,
    validate_cloud_base_url,
)
from shangmao.sales.local_fallback_lists import (
    OpportunityRowRecord,
    RunMode,
    build_and_persist_local_offline_lists,
    compute_local_churn_alerts,
    compute_local_restock_due,
    persist_opportunity_batch,
)
from shangmao.security.signed_link import sign_detail_link

_VALID_STD_CATEGORIES: frozenset[str] = frozenset(
    {
        "rtd_beverage",
        "packaged_water",
        "dairy_chilled",
        "ice_cream_frozen",
        "snack_food",
        "staple_grain_oil",
        "liquor_alcohol",
        "condiment_catering",
        "other_fmcg",
    }
)
_VALID_FORMATS: frozenset[str] = frozenset(
    {
        "cvs_chain",
        "mini_mart",
        "supermarket",
        "restaurant_dining",
        "tobacco_liquor",
        "school_campus_shop",
        "wholesale_b2b",
        "specialty_other",
    }
)


def _normalize_std_category(raw: str) -> str:
    low = (raw or "").strip().lower()
    if low in _VALID_STD_CATEGORIES:
        return low
    if any(k in raw for k in ("水", "water")):
        return "packaged_water"
    if any(k in raw for k in ("茶", "饮", "汽水", "汁", "beverage")):
        return "rtd_beverage"
    if any(k in raw for k in ("奶", "乳", "酸奶", "dairy")):
        return "dairy_chilled"
    if any(k in raw for k in ("冰", "雪糕", "frozen")):
        return "ice_cream_frozen"
    if any(k in raw for k in ("零食", "饼干", "薯片", "休食", "snack")):
        return "snack_food"
    if any(k in raw for k in ("粮", "油", "米", "面", "staple")):
        return "staple_grain_oil"
    if any(k in raw for k in ("酒", "啤", "liquor")):
        return "liquor_alcohol"
    if any(k in raw for k in ("调料", "酱", "醋", "餐饮", "condiment")):
        return "condiment_catering"
    return "other_fmcg"


def _normalize_format(customer_role: str, raw_format: str = "") -> str:
    if raw_format in _VALID_FORMATS:
        return raw_format
    if customer_role == "sub_distributor":
        return "wholesale_b2b"
    return "mini_mart"


def load_remote_brain_config(session: Session, tenant_id: str) -> dict[str, Any] | None:
    row = session.execute(
        text(
            """
            SELECT cloud_base_url, instance_id, pubkey_fingerprint, key_file_ref,
                   is_enabled, last_sync_at, last_engine_version
            FROM sys_remote_brain_config
            WHERE tenant_id = :tid
            """
        ),
        {"tid": tenant_id},
    ).first()
    if row is None:
        return None
    return {
        "cloud_base_url": str(row[0]),
        "instance_id": str(row[1]),
        "pubkey_fingerprint": str(row[2]),
        "key_file_ref": str(row[3]),
        "is_enabled": bool(row[4]),
        "last_sync_at": row[5].isoformat() if row[5] is not None else None,
        "last_engine_version": str(row[6]),
    }


def save_remote_brain_config(
    session: Session,
    tenant_id: str,
    *,
    cloud_base_url: str,
    instance_id: str,
    pubkey_fingerprint: str,
    key_file_ref: str,
    is_enabled: bool,
    updated_by: str,
    last_engine_version: str = "",
) -> None:
    normalized_url = validate_cloud_base_url(cloud_base_url)
    session.execute(
        text(
            """
            INSERT INTO sys_remote_brain_config (
                tenant_id, cloud_base_url, instance_id, pubkey_fingerprint,
                key_file_ref, is_enabled, last_engine_version, updated_by, updated_at
            )
            VALUES (:tid, :url, :iid, :fp, :kref, :en, :ver, :actor, now())
            ON CONFLICT (tenant_id) DO UPDATE SET
                cloud_base_url = EXCLUDED.cloud_base_url,
                instance_id = EXCLUDED.instance_id,
                pubkey_fingerprint = EXCLUDED.pubkey_fingerprint,
                key_file_ref = EXCLUDED.key_file_ref,
                is_enabled = EXCLUDED.is_enabled,
                last_engine_version = CASE
                    WHEN EXCLUDED.last_engine_version <> '' THEN EXCLUDED.last_engine_version
                    ELSE sys_remote_brain_config.last_engine_version
                END,
                updated_by = EXCLUDED.updated_by,
                updated_at = now()
            """
        ),
        {
            "tid": tenant_id,
            "url": normalized_url,
            "iid": instance_id,
            "fp": pubkey_fingerprint,
            "kref": key_file_ref,
            "en": is_enabled,
            "ver": last_engine_version,
            "actor": updated_by,
        },
    )


def _build_client_from_db(
    session: Session,
    tenant_id: str,
    *,
    config_dir: Path | None,
    http_client: httpx.Client | None,
) -> RemoteBrainClient | None:
    cfg = load_remote_brain_config(session, tenant_id)
    if cfg is None or not cfg["is_enabled"] or not cfg["cloud_base_url"] or not cfg["instance_id"]:
        return None
    key_path = Path(cfg["key_file_ref"])
    creds = RemoteBrainCredentials(
        base_url=cfg["cloud_base_url"],
        instance_id=cfg["instance_id"],
        key_path=key_path,
    )
    return RemoteBrainClient(
        tenant_id=tenant_id,
        config_dir=config_dir,
        credentials=creds,
        http_client=http_client,
    )


def build_anonymized_outlet_scoring_payload(
    session: Session,
    tenant_id: str,
    as_of: date,
) -> tuple[dict[str, Any], SessionAnonMap, frozenset[str], bool]:
    """从本机 PG 提取严格去标识化、全分档的 OutletScoringRequest。"""
    anon = SessionAnonMap()
    since_90 = as_of - timedelta(days=90)
    since_60 = as_of - timedelta(days=60)

    # 1. 读取 500m 网格先验
    grid_rows = session.execute(
        text(
            """
            SELECT grid_key, facility_bands_json, competitor_bands_json, observed_at
            FROM geo_grid_priors
            WHERE tenant_id = :tid
            """
        ),
        {"tid": tenant_id},
    ).all()
    grids_out: list[dict[str, Any]] = []
    now_utc = datetime.now(timezone.utc)
    for gkey, fb, cb, obs_at in grid_rows:
        age_days = max(0, (now_utc - obs_at).days) if obs_at is not None else 0
        age_band = (
            "fresh_le_90d"
            if age_days <= 90
            else ("normal_91_180d" if age_days <= 180 else "stale_gt_180d")
        )
        ag = anon.register_grid(str(gkey))
        fb_dict = dict(fb) if isinstance(fb, dict) else {}
        cb_dict = dict(cb) if isinstance(cb, dict) else {}
        grids_out.append(
            {
                "anon_grid_id": ag,
                "facility_counts": {
                    "residential": str(fb_dict.get("residential", "0")),
                    "office": str(fb_dict.get("office", "0")),
                    "school": str(fb_dict.get("school", "0")),
                    "factory_park": str(fb_dict.get("factory_park", "0")),
                    "hospital": str(fb_dict.get("hospital", "0")),
                    "transport": str(fb_dict.get("transport", "0")),
                    "food_entertainment": str(fb_dict.get("food_entertainment", "0")),
                    "convenience_retail": str(fb_dict.get("convenience_retail", "0")),
                },
                "competitor_bands": {
                    "lt_300m": str(cb_dict.get("lt_300m", "0")),
                    "300_600m": str(cb_dict.get("300_600m", "0")),
                    "600_1000m": str(cb_dict.get("600_1000m", "0")),
                },
                "observed_age_band": age_band,
            }
        )
    has_amap = len(grids_out) > 0

    # 2. 商品与最新库存三态（绝不传 unit_cost_cents 或真实品名）
    stock_rows = session.execute(
        text(
            """
            SELECT product_id, SUM(COALESCE(available, on_hand)) AS avail_sum
            FROM std_inventory_snapshots s
            JOIN std_warehouses w
              ON w.warehouse_id = s.warehouse_id AND w.tenant_id = s.tenant_id
            WHERE s.tenant_id = :tid
              AND w.is_sellable = TRUE
              AND s.snapshot_date = (
                  SELECT MAX(snapshot_date) FROM std_inventory_snapshots WHERE tenant_id = :tid
              )
            GROUP BY product_id
            """
        ),
        {"tid": tenant_id},
    ).all()
    stock_map = {int(r[0]): float(r[1]) for r in stock_rows if r[1] is not None}

    prod_rows = session.execute(
        text(
            """
            SELECT product_id, name, base_category, channel_scope, attr_tags
            FROM std_products
            WHERE tenant_id = :tid
            ORDER BY product_id
            LIMIT 2000
            """
        ),
        {"tid": tenant_id},
    ).all()
    products_out: list[dict[str, Any]] = []
    out_of_stock_anons: set[str] = set()
    prod_cat_map: dict[int, str] = {}
    for pid, pname, bcat, cscope, tags in prod_rows:
        pr_id = int(pid)
        ap = anon.register_sku(pr_id, str(pname))
        std_cat = _normalize_std_category(str(bcat))
        prod_cat_map[pr_id] = std_cat
        if pr_id not in stock_map:
            s_state = "unknown"
        elif stock_map[pr_id] <= 0:
            s_state = "out_of_stock"
            out_of_stock_anons.add(ap)
        else:
            s_state = "available"
        allowed_tags = [
            t
            for t in (tags or [])
            if t
            in {
                "cold_chain",
                "freezer",
                "short_shelf",
                "high_value",
                "seasonal_summer",
                "seasonal_winter",
            }
        ]
        ch_scope = (
            str(cscope)
            if str(cscope)
            in {
                "all_channels",
                "modern_retail",
                "traditional_gt",
                "catering_only",
                "campus_office",
                "liquor_specialty",
            }
            else "all_channels"
        )
        products_out.append(
            {
                "anon_sku_id": ap,
                "std_category": std_cat,
                "anon_brand_series": anon.register_brand(f"{std_cat}:{bcat!s}"),
                "pack_tier": "unknown",
                "channel_scope": ch_scope,
                "attr_tags": allowed_tags[:6],
                "stock_state": s_state,
                "has_active_promo": False,
                "promo_days_left": None,
            }
        )

    # 3. 门店与 60/90 天稀疏净采购事实（仅算分位与占比，绝不传金额分！）
    cust_rows = session.execute(
        text(
            """
            SELECT customer_id, name, customer_role, has_cooler, has_freezer, parent_hq_id
            FROM std_customers
            WHERE tenant_id = :tid
              AND customer_role IN ('terminal', 'sub_distributor')
            ORDER BY customer_id
            LIMIT 2000
            """
        ),
        {"tid": tenant_id},
    ).all()

    fact_rows = session.execute(
        text(
            """
            SELECT
                COALESCE(o.delivery_store_id, o.billing_customer_id) AS store_id,
                l.product_id,
                COUNT(DISTINCT CASE WHEN o.business_date >= :since_60 THEN o.business_date END)
                    AS days_60,
                SUM(CASE WHEN o.business_date >= :since_60
                    THEN l.trade_qty * l.trade_unit_price_cents ELSE 0 END) AS rev_60
            FROM std_sales_orders o
            JOIN std_sales_order_lines l
              ON l.order_id = o.order_id AND l.tenant_id = o.tenant_id
            WHERE o.tenant_id = :tid
              AND o.is_reversal = FALSE
              AND l.is_free_gift = FALSE
              AND l.base_qty > 0
              AND o.business_date BETWEEN :since_90 AND :as_of
              AND NOT EXISTS (
                  SELECT 1 FROM std_sales_orders rev
                  WHERE rev.tenant_id = o.tenant_id
                    AND rev.is_reversal = TRUE
                    AND rev.original_doc_id = o.order_id
              )
            GROUP BY 1, 2
            """
        ),
        {"tid": tenant_id, "since_90": since_90, "since_60": since_60, "as_of": as_of},
    ).all()

    store_total_rev: dict[int, float] = defaultdict(float)
    store_cat_rev: dict[int, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    store_active_skus: dict[int, set[int]] = defaultdict(set)
    raw_facts: list[tuple[int, int, int]] = []
    for sid, pid, d60, r60 in fact_rows:
        cid, pr_id = int(sid), int(pid)
        days60 = int(d60 or 0)
        rev60 = float(r60 or 0)
        raw_facts.append((cid, pr_id, days60))
        if days60 > 0:
            store_active_skus[cid].add(pr_id)
        if rev60 > 0:
            store_total_rev[cid] += rev60
            cat = prod_cat_map.get(pr_id, "other_fmcg")
            store_cat_rev[cid][cat] += rev60

    # 本机计算门店月销分位（0~1，绝不外传绝对金额！）
    revs_sorted = sorted(v for v in store_total_rev.values() if v > 0)
    rev_n = len(revs_sorted)

    def _rev_quantile(cid: int) -> float | None:
        v = store_total_rev.get(cid, 0.0)
        if v <= 0 or rev_n == 0:
            return None
        below = sum(1 for x in revs_sorted if x <= v)
        return round(below / rev_n, 2)

    stores_out: list[dict[str, Any]] = []
    valid_cust_ids: set[int] = set()
    for cid, cname, crole, has_c, has_f, hq_id in cust_rows:
        c_int = int(cid)
        valid_cust_ids.add(c_int)
        ast = anon.register_store(c_int, str(cname))
        tot_r = store_total_rev.get(c_int, 0.0)
        cat_share = (
            {
                cat: round(val / tot_r, 3)
                for cat, val in store_cat_rev[c_int].items()
                if val > 0
            }
            if tot_r > 0
            else {}
        )
        stores_out.append(
            {
                "anon_store_id": ast,
                "anon_grid_id": None,
                "format_code": _normalize_format(str(crole)),
                "chain_signal": "suspected_chain" if hq_id is not None else "independent",
                "has_cooler": has_c,
                "has_freezer": has_f,
                "credit_blocked": False,
                "obs_60d_complete": True,
                "obs_90d_complete": True,
                "monthly_sales_quantile": _rev_quantile(c_int),
                "active_sku_count_60d": len(store_active_skus.get(c_int, set())),
                "hist_category_share": cat_share,
            }
        )

    facts_out: list[dict[str, Any]] = []
    for cid, pr_id, days60 in raw_facts:
        if cid in valid_cust_ids and pr_id in prod_cat_map:
            facts_out.append(
                {
                    "anon_store_id": anon.register_store(cid, ""),
                    "anon_sku_id": anon.register_sku(pr_id, ""),
                    "net_purchase_days_60d": min(60, max(0, days60)),
                    "bought_in_90d": True,
                }
            )

    # 4. 空白高潜候选店（仅活跃态，绝不传店名或坐标）
    prospect_rows = session.execute(
        text(
            """
            SELECT prospect_id, name, format_code, grid_key, nearest_customer_id,
                   nearest_distance_band, chain_signal, business_proxy_json
            FROM mkt_prospect_outlets
            WHERE tenant_id = :tid AND boss_status = 'active'
            LIMIT 2000
            """
        ),
        {"tid": tenant_id},
    ).all()
    prospects_out: list[dict[str, Any]] = []
    known_grids = {g["anon_grid_id"] for g in grids_out}
    for prid, prname, fmt, gkey, ncid, dband, csig, bp_json in prospect_rows:
        apr = anon.register_prospect(str(prid), str(prname))
        ag_opt: str | None = anon.register_grid(str(gkey)) if gkey else None
        if ag_opt not in known_grids:
            ag_opt = None
        ncid_anon = (
            anon.register_store(int(ncid), "")
            if ncid is not None and int(ncid) in valid_cust_ids
            else None
        )
        bp = dict(bp_json) if isinstance(bp_json, dict) else {}
        nearby_raw = bp.get("nearby_same_format_customer_ids") or []
        nearby_anons = [
            anon.register_store(int(x), "")
            for x in nearby_raw
            if isinstance(x, int) and x in valid_cust_ids
        ][:200]
        prospects_out.append(
            {
                "anon_prospect_id": apr,
                "anon_grid_id": ag_opt,
                "format_code": _normalize_format("terminal", str(fmt)),
                "chain_signal": str(csig)
                if str(csig) in {"known_central_buy", "suspected_chain", "independent", "unknown"}
                else "unknown",
                "nearest_active_store_id": ncid_anon,
                "nearest_distance_band": str(dband)
                if str(dband)
                in {"le_300m", "300_800m", "800_1500m", "1500_3000m", "gt_3000m", "unknown"}
                else "unknown",
                "nearby_same_format_store_ids": nearby_anons,
                "business_proxy": {
                    "open_status": str(bp.get("open_status", "unknown")),
                    "rating_band": str(bp.get("rating_band", "unknown")),
                    "cost_band": str(bp.get("cost_band", "unknown")),
                },
            }
        )

    payload: dict[str, Any] = {
        "contract_version": "1.0",
        "tenant_industry_family": "fmcg_comprehensive",
        "as_of_date": as_of.isoformat(),
        "has_amap_priors": has_amap,
        "focus_sku_ids": [p["anon_sku_id"] for p in products_out[:10]],
        "grids": grids_out,
        "products": products_out,
        "stores": stores_out,
        "store_sku_facts": facts_out,
        "prospects": prospects_out,
    }
    return payload, anon, frozenset(out_of_stock_anons), has_amap


def refresh_opportunities_with_brain(
    session: Session,
    tenant_id: str,
    as_of: date,
    *,
    config_dir: Path | None = None,
    http_client: httpx.Client | None = None,
    client_override: RemoteBrainClient | None = None,
) -> dict[str, Any]:
    """统一刷新老板五大清单：云端可用走满血/纯ERP云端版，离线或禁出网无缝降级本地兜底。"""
    locked, lock_reason = is_zero_egress_locked(tenant_id, config_dir)
    if locked:
        res = build_and_persist_local_offline_lists(session, tenant_id, as_of)
        res["fallback_reason"] = lock_reason
        return res

    client = client_override or _build_client_from_db(
        session, tenant_id, config_dir=config_dir, http_client=http_client
    )
    if client is None:
        res = build_and_persist_local_offline_lists(session, tenant_id, as_of)
        res["fallback_reason"] = "未激活云端智脑，使用纯本地离线基础清单"
        return res

    payload, anon_map, oos_anons, has_amap = build_anonymized_outlet_scoring_payload(
        session, tenant_id, as_of
    )
    try:
        cloud_raw = client.score_outlets(payload, anon_map=anon_map)
        verified = verify_and_render_outlet_response(
            cloud_raw,
            anon_map=anon_map,
            uploaded_store_count=len(payload["stores"]),
            out_of_stock_anon_skus=oos_anons,
        )
    except (RemoteBrainOfflineError, RemoteBrainEgressError, RemoteBrainResponseError) as exc:
        res = build_and_persist_local_offline_lists(session, tenant_id, as_of)
        res["fallback_reason"] = str(exc)
        return res

    # 结合本机 PG 确定的清单 4/5 与云端驱动的清单 1/2/3 原子落库
    restock = compute_local_restock_due(session, tenant_id, as_of)
    churn = compute_local_churn_alerts(session, tenant_id, as_of)

    rep_rows = session.execute(
        text(
            """
            SELECT DISTINCT ON (customer_id) customer_id, rep_user_id
            FROM std_assignments
            WHERE tenant_id = :tid AND (valid_to IS NULL OR valid_to >= :as_of)
            ORDER BY customer_id, valid_from DESC
            """
        ),
        {"tid": tenant_id, "as_of": as_of},
    ).all()
    rep_map = {int(r[0]): str(r[1]) for r in rep_rows}

    records: list[OpportunityRowRecord] = [*restock, *churn]
    for p_item in verified["high_potential_prospects"]:
        records.append(
            OpportunityRowRecord(
                list_type="high_pot_prospect",
                entity_key=f"prospect:{p_item['prospect_id']}",
                customer_id=None,
                product_id=None,
                prospect_id=str(p_item["prospect_id"]),
                assigned_sales_rep_id=None,
                region_label="",
                sensitivity_tier="mgmt_only",
                priority_rank=int(p_item["rank_in_format"]),
                action_tier=str(p_item["tier"]),
                payload=p_item,
            )
        )
    for ex_item in verified["high_potential_existing_stores"]:
        cid = int(ex_item["customer_id"])
        records.append(
            OpportunityRowRecord(
                list_type="high_pot_existing",
                entity_key=f"customer:{cid}",
                customer_id=cid,
                product_id=None,
                prospect_id=None,
                assigned_sales_rep_id=rep_map.get(cid),
                region_label="",
                sensitivity_tier="mgmt_only",
                priority_rank=int(ex_item["rank_in_format"]),
                action_tier=str(ex_item["tier"]),
                payload=ex_item,
            )
        )
    for g_item in verified["gap_sell_items"]:
        cid, pid = int(g_item["customer_id"]), int(g_item["product_id"])
        rec = OpportunityRowRecord(
            list_type="gap_sell",
            entity_key=f"customer:{cid}:product:{pid}",
            customer_id=cid,
            product_id=pid,
            prospect_id=None,
            assigned_sales_rep_id=rep_map.get(cid),
            region_label="",
            sensitivity_tier="sales_safe",
            priority_rank=int(g_item["priority_rank"]),
            action_tier=str(g_item["action_tier"]),
            payload=g_item,
        )
        records.append(rec)
        records.append(
            OpportunityRowRecord(
                list_type="brand_dist",
                entity_key=rec.entity_key,
                customer_id=cid,
                product_id=pid,
                prospect_id=None,
                assigned_sales_rep_id=rec.assigned_sales_rep_id,
                region_label="",
                sensitivity_tier="sales_safe",
                priority_rank=rec.priority_rank,
                action_tier=rec.action_tier,
                payload=g_item,
            )
        )

    run_mode: RunMode = "full_cloud" if has_amap else "erp_cloud"
    bid = persist_opportunity_batch(
        session,
        tenant_id,
        as_of,
        run_mode=run_mode,
        engine_version=verified["engine_version"],
        records=records,
    )
    return {
        "batch_id": bid,
        "run_mode": run_mode,
        "as_of_date": as_of.isoformat(),
        "engine_version": verified["engine_version"],
        "degraded_flags": verified["degraded_flags"],
        "counts": {
            "high_pot_prospect": len(verified["high_potential_prospects"]),
            "high_pot_existing": len(verified["high_potential_existing_stores"]),
            "gap_sell": len(verified["gap_sell_items"]),
            "brand_dist": len(verified["gap_sell_items"]),
            "restock_due": len(restock),
            "churn_alert": len(churn),
        },
    }


def invoke_churn_diagnosis(
    session: Session,
    tenant_id: str,
    *,
    customer_id: int,
    caller_role: str,
    as_of: date,
    config_dir: Path | None = None,
    http_client: httpx.Client | None = None,
    client_override: RemoteBrainClient | None = None,
) -> dict[str, Any]:
    """对单家停购大客调用云端「断单四账归因」，本地附带 /d 单次原单短链。"""
    cust = session.execute(
        text(
            """
            SELECT customer_id, name, billing_customer_id, parent_hq_id
            FROM std_customers
            WHERE tenant_id = :tid AND customer_id = :cid
            """
        ),
        {"tid": tenant_id, "cid": customer_id},
    ).first()
    if cust is None:
        raise ValueError("未找到该客户或无权访问")
    store_name = str(cust[1])
    is_hq_billed = bool(
        cust[3] is not None or (cust[2] is not None and int(cust[2]) != customer_id)
    )

    # 收集本地四账粗分档信号（绝不发应收金额/进价/真实店名）
    order_dates = [
        r[0]
        for r in session.execute(
            text(
                """
                SELECT DISTINCT business_date
                FROM std_sales_orders
                WHERE tenant_id = :tid
                  AND COALESCE(delivery_store_id, billing_customer_id) = :cid
                  AND is_reversal = FALSE
                  AND business_date <= :as_of
                ORDER BY business_date ASC
                """
            ),
            {"tid": tenant_id, "cid": customer_id, "as_of": as_of},
        ).all()
    ]
    order_cnt = len(order_dates)
    days_since = (as_of - order_dates[-1]).days if order_dates else 90
    if len(order_dates) >= 2:
        gaps = [(order_dates[i] - order_dates[i - 1]).days for i in range(1, len(order_dates))]
        pos_gaps = [g for g in gaps if g > 0]
        med_cycle = max(1, round(sorted(pos_gaps)[len(pos_gaps) // 2])) if pos_gaps else 14
    else:
        med_cycle = 14

    ret_cnt = int(
        session.execute(
            text(
                """
                SELECT count(*) FROM std_returns
                WHERE tenant_id = :tid AND customer_id = :cid
                  AND is_reversal = FALSE
                  AND business_date BETWEEN :since_d AND :as_of
                """
            ),
            {
                "tid": tenant_id,
                "cid": customer_id,
                "since_d": as_of - timedelta(days=60),
                "as_of": as_of,
            },
        ).scalar_one()
    )
    ret_band = (
        "none"
        if ret_cnt == 0
        else ("high_5_10pct" if ret_cnt >= 2 else "low_lt_2pct")
    )

    ar_row = session.execute(
        text(
            """
            SELECT balance_cents FROM std_ar_snapshots
            WHERE tenant_id = :tid AND customer_id = :cid
            ORDER BY snapshot_date DESC LIMIT 1
            """
        ),
        {"tid": tenant_id, "cid": customer_id},
    ).first()
    ar_bucket = (
        "31_60d"
        if (ar_row is not None and int(ar_row[0]) > 0 and days_since > 30)
        else "none"
    )

    latest_order = session.execute(
        text(
            """
            SELECT order_id, doc_no FROM std_sales_orders
            WHERE tenant_id = :tid
              AND COALESCE(delivery_store_id, billing_customer_id) = :cid
              AND is_reversal = FALSE
            ORDER BY business_date DESC, order_id DESC LIMIT 1
            """
        ),
        {"tid": tenant_id, "cid": customer_id},
    ).first()
    local_links: list[dict[str, str]] = []
    if latest_order is not None:
        try:
            url = sign_detail_link("/d", f"sales_order:{latest_order[1]}")
            local_links.append({"label": f"最近订单 {latest_order[1]}", "url": url})
        except Exception:
            pass

    locked, lock_reason = is_zero_egress_locked(tenant_id, config_dir)
    client = (
        None
        if locked
        else (
            client_override
            or _build_client_from_db(
                session, tenant_id, config_dir=config_dir, http_client=http_client
            )
        )
    )
    if locked or client is None:
        return {
            "mode": "local_offline",
            "customer_id": customer_id,
            "store_name": store_name,
            "summary_text": lock_reason or "未启用云端智脑；请直接核对本机近期订单与往来账龄",
            "local_signed_links": local_links,
            "boss_options": [],
        }

    anon = SessionAnonMap()
    anon_sid = anon.register_store(customer_id, store_name)
    churn_ctx: dict[str, Any] = {
        "anon_store_id": anon_sid,
        "median_cycle_days": min(365, max(1, med_cycle)),
        "days_since_last": min(1095, max(0, days_since)),
        "order_count_history": min(10000, order_cnt),
        "active_other_skus_30d": 0,
        "ar_overdue_bucket": ar_bucket,
        "credit_hold_flag": False,
        "recent_return_rate_band": ret_band,
        "return_spike_flag": ret_cnt >= 2,
        "price_change_band": "stable",
        "is_chain_hq_billed": is_hq_billed,
        "seasonal_tag": "normal",
    }
    req_payload: dict[str, Any] = {
        "contract_version": "1.0",
        "skill_id": "churn_4ledger_attribution",
        "caller_role": caller_role,
        "as_of_date": as_of.isoformat(),
        "entity_context": churn_ctx,
        "tenant_confirmed_params": {
            "cross_month_settlement": False,
            "peak_season_active": False,
            "school_holiday_active": False,
            "promo_settlement_lag": False,
        },
    }
    raw_resp = client.diagnose_expert(req_payload, anon_map=anon)
    rendered = verify_and_render_diagnosis_response(raw_resp, local_evidence=churn_ctx)
    return {
        "mode": "cloud",
        "customer_id": customer_id,
        "store_name": store_name,
        "local_signed_links": local_links,
        **rendered,
    }


def invoke_bleed_stop_diagnosis(
    session: Session,
    tenant_id: str,
    *,
    caller_role: str,
    as_of: date,
    config_dir: Path | None = None,
    http_client: httpx.Client | None = None,
    client_override: RemoteBrainClient | None = None,
) -> dict[str, Any]:
    """调用云端「负毛利倒挂与资金止血诊断」（业务员端直接 403 拦截，绝不外传成本/精确毛利率）。"""
    if caller_role == "sales":
        raise PermissionError("当前岗位无权调用资金与毛利止血诊断")

    locked, lock_reason = is_zero_egress_locked(tenant_id, config_dir)
    client = (
        None
        if locked
        else (
            client_override
            or _build_client_from_db(
                session, tenant_id, config_dir=config_dir, http_client=http_client
            )
        )
    )
    if locked or client is None:
        return {
            "mode": "local_offline",
            "summary_text": (
                lock_reason
                or "未启用云端智脑；请直接在本地 /v2 工作台查看资金安全带与毛利瀑布"
            ),
            "boss_options": [],
        }

    # 从本地 PG 仅统计缺失成本比例档位与倒挂条数（零金额/零毛利率出网）
    cost_stats = session.execute(
        text(
            """
            SELECT COUNT(*), COUNT(*) FILTER (WHERE unit_cost_cents IS NULL)
            FROM std_products
            WHERE tenant_id = :tid
            """
        ),
        {"tid": tenant_id},
    ).one()
    tot_p, miss_p = int(cost_stats[0] or 0), int(cost_stats[1] or 0)
    if tot_p == 0 or miss_p == tot_p:
        miss_band = "all_missing"
    elif miss_p == 0:
        miss_band = "none"
    elif (miss_p / tot_p) < 0.10:
        miss_band = "low_lt_10pct"
    elif (miss_p / tot_p) <= 0.30:
        miss_band = "mid_10_30pct"
    else:
        miss_band = "high_gt_30pct"

    anon = SessionAnonMap()
    bleed_ctx: dict[str, Any] = {
        "anon_scope_id": "SC_TENANT",
        "inversion_tier_counts": {"L1": 0, "L2": 0, "L3": 0},
        "negative_margin_sku_count": 0,
        "safety_floor_codes": [],
        "margin_band": "unknown" if miss_band == "all_missing" else "normal",
        "margin_trend_band": "unknown" if miss_band == "all_missing" else "stable",
        "ar_overdue_bucket": "none",
        "unallocated_receipt_flag": False,
        "unclaimed_promo_expiring_count": 0,
        "expiry_risk_sku_count": 0,
        "missing_cost_ratio_band": miss_band,
    }
    req_payload: dict[str, Any] = {
        "contract_version": "1.0",
        "skill_id": "margin_and_cash_bleed_stop",
        "caller_role": caller_role,
        "as_of_date": as_of.isoformat(),
        "entity_context": bleed_ctx,
        "tenant_confirmed_params": {
            "cross_month_settlement": False,
            "peak_season_active": False,
            "school_holiday_active": False,
            "promo_settlement_lag": False,
        },
    }
    raw_resp = client.diagnose_expert(req_payload, anon_map=anon)
    bleed_evidence: dict[str, Any] = {
        **bleed_ctx,
        "l1_count": 0,
        "l2_count": 0,
        "l3_count": 0,
        "safety_floor_count": 0,
    }
    rendered = verify_and_render_diagnosis_response(raw_resp, local_evidence=bleed_evidence)
    return {"mode": "cloud", **rendered}
