"""本地确定性机会清单底座（V22-WO-01）：清单 4（该补未补）、清单 5（整店流失预警）与纯离线降级表。

严守开源/闭源隔离红线（AGPL-3.0 零闭源算法混入）：
- 清单 4（该补未补）与清单 5（流失与异常门店）完全由本机 PostgreSQL 确定性核算；
- 纯离线降级清单 2/3 仅使用透明的同客群未购品频次兜底，绝不包含任何闭源商圈权重或 OBPPC 系数；
- 面向 sales 角色的行严格标记 sensitivity_tier='sales_safe' 且不携带应收/成本/进价字段。
"""

from __future__ import annotations

import json
import secrets
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from statistics import median
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.orm import Session

RunMode = Literal["full_cloud", "erp_cloud", "local_fallback"]
ListType = Literal[
    "high_pot_prospect",
    "high_pot_existing",
    "gap_sell",
    "brand_dist",
    "restock_due",
    "churn_alert",
]
DismissReason = Literal[
    "store_closed",
    "chain_central_buy",
    "sku_discontinued",
    "not_target",
    "temporary_pause",
]


@dataclass(frozen=True)
class LocalOpportunityThresholds:
    """集中参数化的本地确定性阈值（避免写死魔数）。"""

    restock_min_purchase_days: int = 4
    restock_overdue_multiplier: float = 1.5
    restock_min_overdue_days: int = 7
    churn_min_order_days: int = 3
    churn_overdue_multiplier: float = 1.5
    churn_min_overdue_days: int = 14
    lookback_days: int = 180
    gap_active_window_days: int = 90
    max_gap_items_per_store: int = 10


@dataclass(frozen=True)
class OpportunityRowRecord:
    list_type: ListType
    entity_key: str
    customer_id: int | None
    product_id: int | None
    prospect_id: str | None
    assigned_sales_rep_id: str | None
    region_label: str
    sensitivity_tier: Literal["sales_safe", "mgmt_only"]
    priority_rank: int
    action_tier: str
    payload: dict[str, Any]


def _median_interval_days(sorted_dates: list[date]) -> int | None:
    if len(sorted_dates) < 2:
        return None
    gaps = [
        (sorted_dates[i] - sorted_dates[i - 1]).days
        for i in range(1, len(sorted_dates))
        if (sorted_dates[i] - sorted_dates[i - 1]).days > 0
    ]
    if not gaps:
        return None
    return max(1, round(median(gaps)))


def _load_active_rep_map(session: Session, tenant_id: str, as_of: date) -> dict[int, str]:
    rows = session.execute(
        text(
            """
            SELECT DISTINCT ON (customer_id) customer_id, rep_user_id
            FROM std_assignments
            WHERE tenant_id = :tid
              AND valid_from <= :as_of
              AND (valid_to IS NULL OR valid_to >= :as_of)
            ORDER BY customer_id, valid_from DESC, assignment_id DESC
            """
        ),
        {"tid": tenant_id, "as_of": as_of},
    ).all()
    return {int(r[0]): str(r[1]) for r in rows}


def _load_region_map(session: Session, tenant_id: str) -> dict[int, str]:
    """通过 v_canonical_customers 可 Hash-Join 键读取门店线路/区域名称。"""
    rows = session.execute(
        text(
            """
            SELECT DISTINCT ON (v.customer_id) v.customer_id, dn.name
            FROM v_canonical_customers v
            JOIN ont_entity_dimension_bindings b
              ON b.tenant_id = v.tenant_id
             AND b.entity_type = 'customer'
             AND b.entity_key = v.canonical_key
             AND (b.valid_to IS NULL OR b.valid_to >= CURRENT_DATE)
            JOIN ont_dimension_nodes dn
              ON dn.tenant_id = b.tenant_id
             AND dn.node_key = b.node_key
            WHERE v.tenant_id = :tid
              AND b.dim_key IN ('route', 'region', 'territory')
            ORDER BY v.customer_id, b.valid_from DESC
            """
        ),
        {"tid": tenant_id},
    ).all()
    return {int(r[0]): str(r[1]) for r in rows}


def compute_local_restock_due(
    session: Session,
    tenant_id: str,
    as_of: date,
    *,
    thresholds: LocalOpportunityThresholds | None = None,
) -> list[OpportunityRowRecord]:
    """清单 4（该补未补）：独立采购日 >=4 且超 1.5x 中位间隔的常购品断单预警。"""
    cfg = thresholds or LocalOpportunityThresholds()
    since_date = as_of - timedelta(days=cfg.lookback_days)
    rep_map = _load_active_rep_map(session, tenant_id, as_of)
    region_map = _load_region_map(session, tenant_id)

    rows = session.execute(
        text(
            """
            SELECT
                COALESCE(o.delivery_store_id, o.billing_customer_id) AS store_id,
                c.name AS store_name,
                c.customer_role,
                l.product_id,
                p.sku,
                p.name AS product_name,
                p.base_category,
                o.business_date,
                o.doc_no
            FROM std_sales_orders o
            JOIN std_sales_order_lines l
              ON l.order_id = o.order_id AND l.tenant_id = o.tenant_id
            JOIN std_customers c
              ON c.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
             AND c.tenant_id = o.tenant_id
            JOIN std_products p
              ON p.product_id = l.product_id AND p.tenant_id = o.tenant_id
            WHERE o.tenant_id = :tid
              AND o.order_status = 'confirmed'
              AND o.is_reversal = FALSE
              AND l.is_free_gift = FALSE
              AND l.base_qty > 0
              AND o.business_date BETWEEN :since_date AND :as_of
              AND NOT EXISTS (
                  SELECT 1 FROM std_sales_orders rev
                  WHERE rev.tenant_id = o.tenant_id
                    AND rev.order_status = 'confirmed'
                    AND rev.is_reversal = TRUE
                    AND rev.original_doc_id = o.order_id
                    AND rev.business_date <= :as_of
              )
            ORDER BY store_id, l.product_id, o.business_date ASC
            """
        ),
        {"tid": tenant_id, "since_date": since_date, "as_of": as_of},
    ).all()

    grouped_dates: dict[tuple[int, int], set[date]] = defaultdict(set)
    meta: dict[tuple[int, int], tuple[str, str, str, str, str]] = {}
    last_doc: dict[tuple[int, int], tuple[date, str]] = {}

    for sid, sname, crole, pid, sku, pname, bcat, bdate, doc_no in rows:
        key = (int(sid), int(pid))
        grouped_dates[key].add(bdate)
        meta[key] = (str(sname), str(crole), str(sku), str(pname), str(bcat))
        prev = last_doc.get(key)
        if prev is None or bdate >= prev[0]:
            last_doc[key] = (bdate, str(doc_no))

    candidates: list[tuple[float, OpportunityRowRecord]] = []
    for (sid, pid), dset in grouped_dates.items():
        if len(dset) < cfg.restock_min_purchase_days:
            continue
        ordered = sorted(dset)
        med_cycle = _median_interval_days(ordered)
        if med_cycle is None:
            continue
        days_since = (as_of - ordered[-1]).days
        threshold_days = max(
            cfg.restock_min_overdue_days,
            round(med_cycle * cfg.restock_overdue_multiplier),
        )
        if days_since < threshold_days:
            continue
        overdue_ratio = round(days_since / max(1, med_cycle), 2)
        sname, crole, sku, pname, bcat = meta[(sid, pid)]
        _, latest_doc_no = last_doc[(sid, pid)]
        tier = "strong_evidence" if overdue_ratio >= 2.0 else "normal_review"
        candidates.append(
            (
                overdue_ratio,
                OpportunityRowRecord(
                    list_type="restock_due",
                    entity_key=f"customer:{sid}:product:{pid}",
                    customer_id=sid,
                    product_id=pid,
                    prospect_id=None,
                    assigned_sales_rep_id=rep_map.get(sid),
                    region_label=region_map.get(sid, ""),
                    sensitivity_tier="sales_safe",
                    priority_rank=1,
                    action_tier=tier,
                    payload={
                        "customer_id": sid,
                        "store_name": sname,
                        "customer_role": crole,
                        "product_id": pid,
                        "sku": sku,
                        "product_name": pname,
                        "base_category": bcat,
                        "purchase_days_count": len(dset),
                        "median_cycle_days": med_cycle,
                        "days_since_last": days_since,
                        "overdue_ratio": overdue_ratio,
                        "last_order_date": ordered[-1].isoformat(),
                        "last_order_doc_no": latest_doc_no,
                        "reason_text": (
                            f"近{cfg.lookback_days}天累计采购{len(dset)}次，"
                            f"中位补货周期{med_cycle}天，已{days_since}天未补单"
                        ),
                    },
                ),
            )
        )

    candidates.sort(key=lambda x: (-x[0], x[1].entity_key))
    return [
        OpportunityRowRecord(
            list_type=rec.list_type,
            entity_key=rec.entity_key,
            customer_id=rec.customer_id,
            product_id=rec.product_id,
            prospect_id=rec.prospect_id,
            assigned_sales_rep_id=rec.assigned_sales_rep_id,
            region_label=rec.region_label,
            sensitivity_tier=rec.sensitivity_tier,
            priority_rank=idx,
            action_tier=rec.action_tier,
            payload=rec.payload,
        )
        for idx, (_, rec) in enumerate(candidates, start=1)
    ]


def compute_local_churn_alerts(
    session: Session,
    tenant_id: str,
    as_of: date,
    *,
    thresholds: LocalOpportunityThresholds | None = None,
) -> list[OpportunityRowRecord]:
    """清单 5（流失与异常门店）：整店停购合并成单行门店级预警，不拆几十条单品刷屏。"""
    cfg = thresholds or LocalOpportunityThresholds()
    since_date = as_of - timedelta(days=cfg.lookback_days)
    rep_map = _load_active_rep_map(session, tenant_id, as_of)
    region_map = _load_region_map(session, tenant_id)

    order_rows = session.execute(
        text(
            """
            SELECT
                COALESCE(o.delivery_store_id, o.billing_customer_id) AS store_id,
                c.name AS store_name,
                c.customer_role,
                c.billing_customer_id,
                c.parent_hq_id,
                o.business_date,
                o.doc_no
            FROM std_sales_orders o
            JOIN std_customers c
              ON c.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
             AND c.tenant_id = o.tenant_id
            WHERE o.tenant_id = :tid
              AND o.order_status = 'confirmed'
              AND o.is_reversal = FALSE
              AND o.business_date BETWEEN :since_date AND :as_of
              AND NOT EXISTS (
                  SELECT 1 FROM std_sales_orders rev
                  WHERE rev.tenant_id = o.tenant_id
                    AND rev.order_status = 'confirmed'
                    AND rev.is_reversal = TRUE
                    AND rev.original_doc_id = o.order_id
                    AND rev.business_date <= :as_of
              )
            ORDER BY store_id, o.business_date ASC
            """
        ),
        {"tid": tenant_id, "since_date": since_date, "as_of": as_of},
    ).all()

    store_dates: dict[int, set[date]] = defaultdict(set)
    store_meta: dict[int, tuple[str, str, int | None, int | None]] = {}
    store_last_doc: dict[int, tuple[date, str]] = {}

    for sid, sname, crole, bill_id, hq_id, bdate, doc_no in order_rows:
        cid = int(sid)
        store_dates[cid].add(bdate)
        store_meta[cid] = (
            str(sname),
            str(crole),
            int(bill_id) if bill_id is not None else None,
            int(hq_id) if hq_id is not None else None,
        )
        prev = store_last_doc.get(cid)
        if prev is None or bdate >= prev[0]:
            store_last_doc[cid] = (bdate, str(doc_no))

    # Recent 60d return counts per store (pure counts, zero cost leakage)
    ret_rows = session.execute(
        text(
            """
            SELECT customer_id, count(*) AS cnt
            FROM std_returns
            WHERE tenant_id = :tid
              AND return_status = 'confirmed'
              AND is_reversal = FALSE
              AND business_date BETWEEN :ret_since AND :as_of
            GROUP BY customer_id
            """
        ),
        {"tid": tenant_id, "ret_since": as_of - timedelta(days=60), "as_of": as_of},
    ).all()
    ret_count_map = {int(r[0]): int(r[1]) for r in ret_rows}

    candidates: list[tuple[float, OpportunityRowRecord]] = []
    for cid, dset in store_dates.items():
        if len(dset) < cfg.churn_min_order_days:
            continue
        ordered = sorted(dset)
        med_cycle = _median_interval_days(ordered)
        if med_cycle is None:
            continue
        days_since = (as_of - ordered[-1]).days
        threshold_days = max(
            cfg.churn_min_overdue_days,
            round(med_cycle * cfg.churn_overdue_multiplier),
        )
        if days_since < threshold_days:
            continue

        overdue_ratio = round(days_since / max(1, med_cycle), 2)
        sname, crole, bill_id, hq_id = store_meta[cid]
        _, latest_doc_no = store_last_doc[cid]
        ret_cnt = ret_count_map.get(cid, 0)
        is_hq_billed = bool(hq_id is not None or (bill_id is not None and bill_id != cid))
        tier = "strong_evidence" if overdue_ratio >= 2.0 else "normal_review"

        candidates.append(
            (
                overdue_ratio,
                OpportunityRowRecord(
                    list_type="churn_alert",
                    entity_key=f"customer:{cid}",
                    customer_id=cid,
                    product_id=None,
                    prospect_id=None,
                    assigned_sales_rep_id=rep_map.get(cid),
                    region_label=region_map.get(cid, ""),
                    sensitivity_tier="sales_safe",
                    priority_rank=1,
                    action_tier=tier,
                    payload={
                        "customer_id": cid,
                        "store_name": sname,
                        "customer_role": crole,
                        "order_days_count": len(dset),
                        "median_cycle_days": med_cycle,
                        "days_since_last": days_since,
                        "overdue_ratio": overdue_ratio,
                        "recent_return_count_60d": ret_cnt,
                        "is_chain_hq_billed": is_hq_billed,
                        "last_order_date": ordered[-1].isoformat(),
                        "last_order_doc_no": latest_doc_no,
                        "reason_text": (
                            f"整店历史采购{len(dset)}次（中位周期{med_cycle}天），"
                            f"已连续{days_since}天未下单"
                            + (f"，近60天有{ret_cnt}张退货单" if ret_cnt > 0 else "")
                        ),
                    },
                ),
            )
        )

    candidates.sort(key=lambda x: (-x[0], x[1].entity_key))
    return [
        OpportunityRowRecord(
            list_type=rec.list_type,
            entity_key=rec.entity_key,
            customer_id=rec.customer_id,
            product_id=rec.product_id,
            prospect_id=rec.prospect_id,
            assigned_sales_rep_id=rec.assigned_sales_rep_id,
            region_label=rec.region_label,
            sensitivity_tier=rec.sensitivity_tier,
            priority_rank=idx,
            action_tier=rec.action_tier,
            payload=rec.payload,
        )
        for idx, (_, rec) in enumerate(candidates, start=1)
    ]


def compute_local_fallback_gap_lists(
    session: Session,
    tenant_id: str,
    as_of: date,
    *,
    thresholds: LocalOpportunityThresholds | None = None,
) -> tuple[list[OpportunityRowRecord], list[OpportunityRowRecord]]:
    """纯本地离线兜底清单 2（gap_sell）与清单 3（brand_dist）：零闭源权重，纯同角色热销覆盖差。"""
    cfg = thresholds or LocalOpportunityThresholds()
    since_date = as_of - timedelta(days=cfg.gap_active_window_days)
    rep_map = _load_active_rep_map(session, tenant_id, as_of)
    region_map = _load_region_map(session, tenant_id)

    rows = session.execute(
        text(
            """
            SELECT DISTINCT
                COALESCE(o.delivery_store_id, o.billing_customer_id) AS store_id,
                c.name AS store_name,
                c.customer_role,
                l.product_id,
                p.sku,
                p.name AS product_name,
                p.base_category
            FROM std_sales_orders o
            JOIN std_sales_order_lines l
              ON l.order_id = o.order_id AND l.tenant_id = o.tenant_id
            JOIN std_customers c
              ON c.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
             AND c.tenant_id = o.tenant_id
            JOIN std_products p
              ON p.product_id = l.product_id AND p.tenant_id = o.tenant_id
            WHERE o.tenant_id = :tid
              AND o.order_status = 'confirmed'
              AND o.is_reversal = FALSE
              AND l.is_free_gift = FALSE
              AND l.base_qty > 0
              AND o.business_date BETWEEN :since_date AND :as_of
              AND NOT EXISTS (
                  SELECT 1 FROM std_sales_orders rev
                  WHERE rev.tenant_id = o.tenant_id
                    AND rev.order_status = 'confirmed'
                    AND rev.is_reversal = TRUE
                    AND rev.original_doc_id = o.order_id
                    AND rev.business_date <= :as_of
              )
            """
        ),
        {"tid": tenant_id, "since_date": since_date, "as_of": as_of},
    ).all()

    role_stores: dict[str, set[int]] = defaultdict(set)
    store_info: dict[int, tuple[str, str]] = {}
    prod_info: dict[int, tuple[str, str, str]] = {}
    store_skus: dict[int, set[int]] = defaultdict(set)
    role_sku_stores: dict[tuple[str, int], set[int]] = defaultdict(set)

    for sid, sname, crole, pid, sku, pname, bcat in rows:
        cid, pr_id = int(sid), int(pid)
        role_str = str(crole)
        role_stores[role_str].add(cid)
        store_info[cid] = (str(sname), role_str)
        prod_info[pr_id] = (str(sku), str(pname), str(bcat))
        store_skus[cid].add(pr_id)
        role_sku_stores[(role_str, pr_id)].add(cid)

    gap_candidates: list[tuple[float, OpportunityRowRecord]] = []
    for cid, (sname, crole) in sorted(store_info.items()):
        peer_stores = role_stores[crole]
        peer_n = len(peer_stores)
        if peer_n < 2:
            continue
        bought = store_skus[cid]
        per_store: list[tuple[float, OpportunityRowRecord]] = []
        for pid, (sku, pname, bcat) in prod_info.items():
            if pid in bought:
                continue
            peer_m = len(role_sku_stores.get((crole, pid), set()))
            if peer_m < 2:
                continue
            pen = round(peer_m / peer_n, 3)
            per_store.append(
                (
                    pen,
                    OpportunityRowRecord(
                        list_type="gap_sell",
                        entity_key=f"customer:{cid}:product:{pid}",
                        customer_id=cid,
                        product_id=pid,
                        prospect_id=None,
                        assigned_sales_rep_id=rep_map.get(cid),
                        region_label=region_map.get(cid, ""),
                        sensitivity_tier="sales_safe",
                        priority_rank=1,
                        action_tier="normal_review",
                        payload={
                            "customer_id": cid,
                            "store_name": sname,
                            "customer_role": crole,
                            "product_id": pid,
                            "sku": sku,
                            "product_name": pname,
                            "base_category": bcat,
                            "peer_n": peer_n,
                            "peer_m": peer_m,
                            "penetration_ratio": pen,
                            "source_mode": "local_fallback",
                            "reason_text": (
                                f"离线基础对照：同类型活跃店{peer_n}家中已有{peer_m}家"
                                f"近{cfg.gap_active_window_days}天进货，该店暂未采购"
                            ),
                        },
                    ),
                )
            )
        per_store.sort(key=lambda x: (-x[0], x[1].entity_key))
        gap_candidates.extend(per_store[: cfg.max_gap_items_per_store])

    gap_candidates.sort(key=lambda x: (-x[0], x[1].entity_key))
    gap_list = [
        OpportunityRowRecord(
            list_type="gap_sell",
            entity_key=rec.entity_key,
            customer_id=rec.customer_id,
            product_id=rec.product_id,
            prospect_id=None,
            assigned_sales_rep_id=rec.assigned_sales_rep_id,
            region_label=rec.region_label,
            sensitivity_tier="sales_safe",
            priority_rank=idx,
            action_tier=rec.action_tier,
            payload=rec.payload,
        )
        for idx, (_, rec) in enumerate(gap_candidates, start=1)
    ]

    # List 3 (brand_dist): mirror uncovered items grouped for per-SKU distribution reverse lookup
    brand_dist_list = [
        OpportunityRowRecord(
            list_type="brand_dist",
            entity_key=rec.entity_key,
            customer_id=rec.customer_id,
            product_id=rec.product_id,
            prospect_id=None,
            assigned_sales_rep_id=rec.assigned_sales_rep_id,
            region_label=rec.region_label,
            sensitivity_tier="sales_safe",
            priority_rank=idx,
            action_tier=rec.action_tier,
            payload=rec.payload,
        )
        for idx, rec in enumerate(gap_list, start=1)
    ]
    return gap_list, brand_dist_list


def persist_opportunity_batch(
    session: Session,
    tenant_id: str,
    as_of: date,
    *,
    run_mode: RunMode,
    engine_version: str,
    records: list[OpportunityRowRecord],
    batch_id: str | None = None,
    covered_list_types: Iterable[str] | None = None,
) -> str:
    """将一批逐行机会快照与批次元数据原子写入（即使空批也登记批头，避免回退陈旧快照）。"""
    bid = batch_id or f"opp_{as_of.strftime('%Y%m%d')}_{secrets.token_hex(4)}"
    list_types = sorted(
        set(covered_list_types)
        if covered_list_types is not None
        else {r.list_type for r in records}
    )
    counts_by_type: dict[str, int] = defaultdict(int)
    for rec in records:
        counts_by_type[rec.list_type] += 1
    if list_types:
        session.execute(
            text(
                """
                DELETE FROM sales_opportunity_snapshots
                WHERE tenant_id = :tid
                  AND as_of_date = :as_of
                  AND list_type = ANY(:ltypes)
                """
            ),
            {"tid": tenant_id, "as_of": as_of, "ltypes": list_types},
        )
    for ltype in list_types:
        session.execute(
            text(
                """
                INSERT INTO sales_opportunity_batches (
                    tenant_id, batch_id, list_type, as_of_date, run_mode,
                    engine_version, status, item_count, error_note
                )
                VALUES (:tid, :bid, :ltype, :as_of, :mode, :ever, 'succeeded', :cnt, '')
                ON CONFLICT (tenant_id, batch_id, list_type) DO UPDATE SET
                    as_of_date = EXCLUDED.as_of_date,
                    run_mode = EXCLUDED.run_mode,
                    engine_version = EXCLUDED.engine_version,
                    status = 'succeeded',
                    item_count = EXCLUDED.item_count,
                    error_note = '',
                    created_at = now()
                """
            ),
            {
                "tid": tenant_id,
                "bid": bid,
                "ltype": ltype,
                "as_of": as_of,
                "mode": run_mode,
                "ever": engine_version,
                "cnt": counts_by_type.get(ltype, 0),
            },
        )
    for rec in records:
        session.execute(
            text(
                """
                INSERT INTO sales_opportunity_snapshots (
                    tenant_id, batch_id, as_of_date, run_mode, list_type,
                    entity_key, customer_id, product_id, prospect_id,
                    assigned_sales_rep_id, region_label, sensitivity_tier,
                    priority_rank, action_tier, engine_version, payload_json
                )
                VALUES (
                    :tid, :bid, :as_of, :mode, :ltype,
                    :ekey, :cid, :pid, :prid,
                    :rep, :region, :tier,
                    :rank, :atier, :ever, CAST(:payload AS JSONB)
                )
                """
            ),
            {
                "tid": tenant_id,
                "bid": bid,
                "as_of": as_of,
                "mode": run_mode,
                "ltype": rec.list_type,
                "ekey": rec.entity_key,
                "cid": rec.customer_id,
                "pid": rec.product_id,
                "prid": rec.prospect_id,
                "rep": rec.assigned_sales_rep_id,
                "region": rec.region_label,
                "tier": rec.sensitivity_tier,
                "rank": rec.priority_rank,
                "atier": rec.action_tier,
                "ever": engine_version,
                "payload": json.dumps(rec.payload, ensure_ascii=False),
            },
        )
    return bid


def build_and_persist_local_offline_lists(
    session: Session,
    tenant_id: str,
    as_of: date,
    *,
    thresholds: LocalOpportunityThresholds | None = None,
) -> dict[str, Any]:
    """一键构建并落库纯本地离线基础四张清单（清单 2/3/4/5），供无云端或断网时无缝呈现。"""
    restock = compute_local_restock_due(session, tenant_id, as_of, thresholds=thresholds)
    churn = compute_local_churn_alerts(session, tenant_id, as_of, thresholds=thresholds)
    gap, brand_dist = compute_local_fallback_gap_lists(
        session, tenant_id, as_of, thresholds=thresholds
    )
    all_rows = [*gap, *brand_dist, *restock, *churn]
    bid = persist_opportunity_batch(
        session,
        tenant_id,
        as_of,
        run_mode="local_fallback",
        engine_version="local-fallback-2.2.0",
        records=all_rows,
        covered_list_types=("gap_sell", "brand_dist", "restock_due", "churn_alert"),
    )
    return {
        "batch_id": bid,
        "run_mode": "local_fallback",
        "as_of_date": as_of.isoformat(),
        "counts": {
            "gap_sell": len(gap),
            "brand_dist": len(brand_dist),
            "restock_due": len(restock),
            "churn_alert": len(churn),
        },
    }


def dismiss_opportunity(
    session: Session,
    tenant_id: str,
    *,
    list_type: ListType,
    entity_key: str,
    reason_code: DismissReason,
    dismissed_by: str,
    note: str = "",
    pause_days: int | None = None,
) -> int:
    """老板轻量屏蔽（“以后不看”），写入 opportunity_dismissals。"""
    expires_at = (
        datetime.now(timezone.utc) + timedelta(days=pause_days)
        if pause_days is not None and pause_days > 0
        else None
    )
    row = session.execute(
        text(
            """
            INSERT INTO opportunity_dismissals (
                tenant_id, list_type, entity_key, reason_code, note, dismissed_by, expires_at
            )
            VALUES (:tid, :ltype, :ekey, :reason, :note, :actor, :exp)
            ON CONFLICT (tenant_id, list_type, entity_key) DO UPDATE SET
                reason_code = EXCLUDED.reason_code,
                note = EXCLUDED.note,
                dismissed_by = EXCLUDED.dismissed_by,
                dismissed_at = now(),
                expires_at = EXCLUDED.expires_at
            RETURNING dismissal_id
            """
        ),
        {
            "tid": tenant_id,
            "ltype": list_type,
            "ekey": entity_key,
            "reason": reason_code,
            "note": note[:200],
            "actor": dismissed_by,
            "exp": expires_at,
        },
    ).one()
    return int(row[0])


def query_latest_opportunity_list(
    session: Session,
    tenant_id: str,
    *,
    list_type: ListType,
    region: str | None = None,
    sales_rep_id: str | None = None,
    product_id: int | None = None,
    include_dismissed: bool = False,
    limit: int = 200,
) -> dict[str, Any]:
    """查询最新批次的某张机会清单（自动遵循当前会话 FORCE RLS，默认过滤老板已屏蔽行）。"""
    latest = session.execute(
        text(
            """
            WITH legacy_untracked AS (
                SELECT DISTINCT ON (s.batch_id)
                       s.batch_id, s.as_of_date, s.created_at,
                       s.run_mode, s.engine_version, 1 AS item_count, 1 AS src_priority
                FROM sales_opportunity_snapshots s
                WHERE s.tenant_id = :tid
                  AND s.list_type = :ltype
                  AND NOT EXISTS (
                      SELECT 1 FROM sales_opportunity_batches bx
                      WHERE bx.tenant_id = s.tenant_id
                        AND bx.list_type = s.list_type
                        AND bx.batch_id = s.batch_id
                  )
                ORDER BY s.batch_id, s.created_at DESC
            ),
            combined_sources AS (
                SELECT b.batch_id, b.as_of_date, b.created_at,
                       b.run_mode, b.engine_version, b.item_count, 0 AS src_priority
                FROM sales_opportunity_batches b
                WHERE b.tenant_id = :tid
                  AND b.list_type = :ltype
                  AND b.status = 'succeeded'
                UNION ALL
                SELECT batch_id, as_of_date, created_at,
                       run_mode, engine_version, item_count, src_priority
                FROM legacy_untracked
            )
            SELECT batch_id, as_of_date, run_mode, engine_version, item_count, src_priority
            FROM combined_sources
            ORDER BY as_of_date DESC, created_at DESC, src_priority ASC
            LIMIT 1
            """
        ),
        {"tid": tenant_id, "ltype": list_type},
    ).first()
    if latest is None:
        return {
            "list_type": list_type,
            "batch_id": None,
            "as_of_date": None,
            "run_mode": "local_fallback",
            "engine_version": None,
            "items": [],
        }
    batch_id, as_of_date, run_mode, engine_version, item_count, src_priority = latest
    if int(src_priority) == 0 and int(item_count or 0) == 0:
        return {
            "list_type": list_type,
            "batch_id": str(batch_id),
            "as_of_date": (
                as_of_date.isoformat() if isinstance(as_of_date, date) else str(as_of_date)
            ),
            "run_mode": str(run_mode),
            "engine_version": str(engine_version),
            "items": [],
        }
    params: dict[str, Any] = {
        "tid": tenant_id,
        "bid": batch_id,
        "ltype": list_type,
        "lim": max(1, min(limit, 500)),
    }
    filters = ["s.tenant_id = :tid", "s.batch_id = :bid", "s.list_type = :ltype"]
    if region:
        filters.append("s.region_label = :region")
        params["region"] = region
    if sales_rep_id:
        filters.append("s.assigned_sales_rep_id = :rep")
        params["rep"] = sales_rep_id
    if product_id is not None:
        filters.append("s.product_id = :pid")
        params["pid"] = product_id

    # Note: smb_sales has zero SELECT privilege on opportunity_dismissals; only join for staff
    role = str(session.execute(text("SELECT current_setting('app.role', true)")).scalar_one() or "")
    if not include_dismissed and role != "sales":
        filters.append(
            """
            NOT EXISTS (
                SELECT 1 FROM opportunity_dismissals d
                WHERE d.tenant_id = s.tenant_id
                  AND d.list_type = s.list_type
                  AND d.entity_key = s.entity_key
                  AND (d.expires_at IS NULL OR d.expires_at > now())
            )
            """
        )

    sql = f"""
        SELECT
            s.snapshot_id, s.entity_key, s.customer_id, s.product_id, s.prospect_id,
            s.assigned_sales_rep_id, s.region_label, s.priority_rank, s.action_tier,
            s.payload_json
        FROM sales_opportunity_snapshots s
        WHERE {" AND ".join(filters)}
        ORDER BY s.priority_rank ASC, s.snapshot_id ASC
        LIMIT :lim
    """
    rows = session.execute(text(sql), params).all()
    items = [
        {
            "snapshot_id": int(r[0]),
            "entity_key": str(r[1]),
            "customer_id": int(r[2]) if r[2] is not None else None,
            "product_id": int(r[3]) if r[3] is not None else None,
            "prospect_id": str(r[4]) if r[4] is not None else None,
            "assigned_sales_rep_id": str(r[5]) if r[5] is not None else None,
            "region_label": str(r[6]),
            "priority_rank": int(r[7]),
            "action_tier": str(r[8]),
            "payload": dict(r[9]) if isinstance(r[9], dict) else {},
        }
        for r in rows
    ]
    return {
        "list_type": list_type,
        "batch_id": str(batch_id),
        "as_of_date": as_of_date.isoformat(),
        "run_mode": str(run_mode),
        "engine_version": str(engine_version),
        "items": items,
    }
