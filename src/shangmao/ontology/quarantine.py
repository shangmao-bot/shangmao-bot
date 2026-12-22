"""待归属挂起区查询与解挂回放。

当原始单据因货号未确认、箱规冲突、客户未知或原行匹配歧义进入 ingest_quarantine_rows 后，
经办人完成确认即可调用 replay_quarantine 将挂起行幂等回放进 std_*。
若解挂行落入已冻结会计期间，绝不静默覆盖冻结快照，严格走差异披露。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.ingest.customer_identity import (
    CustomerDirectory,
    _resolve_customer_for_doc,
    has_delivery_customer,
)
from shangmao.ingest.source_reader import Pack
from shangmao.ingest.tabular_importer import (
    _insert_delivery_line,
    _insert_return_line,
    _insert_sales_order_line,
    _product_id,
    _upsert_delivery_header,
    _upsert_return_header,
    _upsert_sales_order_header,
    parse_qty,
)
from shangmao.ontology.pack_resolver import resolve_line_sku_and_pack
from shangmao.reconcile.freeze import FrozenConflict, RecalcDisclosure, recalc_and_disclose


@dataclass
class ReplaySummary:
    resolved_count: int = 0
    still_pending_count: int = 0
    disclosures: list[RecalcDisclosure] = field(default_factory=list)


def list_quarantine_rows(
    session: Session,
    tenant_id: str,
    *,
    status: str = "pending",
    limit: int = 50,
) -> list[dict[str, Any]]:
    rows = (
        session.execute(
            text(
                "SELECT quarantine_id, batch_id, source_system, table_name, natural_doc_key,"
                "       row_index, reason_code, reason_detail, raw_payload,"
                "       affected_amount_cents, status, created_at"
                " FROM ingest_quarantine_rows"
                " WHERE tenant_id = :t AND status = :st"
                " ORDER BY quarantine_id"
                " LIMIT :lim"
            ),
            {"t": tenant_id, "st": status, "lim": limit},
        )
        .mappings()
        .all()
    )
    return [dict(r) for r in rows]


def _month_bounds(period: str) -> tuple[str, str]:
    year_s, month_s = period.split("-")
    y, m = int(year_s), int(month_s)
    start = date(y, m, 1).isoformat()
    end = date(y + 1, 1, 1).isoformat() if m == 12 else date(y, m + 1, 1).isoformat()
    return start, end


def replay_quarantine(
    session: Session,
    tenant_id: str,
    *,
    on_frozen: Literal["disclose", "raise"] = "disclose",
    fallback_catalog: dict[str, dict[str, Pack]] | None = None,
) -> ReplaySummary:
    """重新解析待归属区中的挂起行，满足条件的幂等写入 std_* 并处理冻结披露。"""
    rows = (
        session.execute(
            text(
                "SELECT quarantine_id, batch_id, source_system, table_name, raw_payload"
                " FROM ingest_quarantine_rows"
                " WHERE tenant_id = :t AND status = 'pending'"
                " ORDER BY (CASE table_name"
                "           WHEN 'sales_orders' THEN 1"
                "           WHEN 'returns' THEN 2"
                "           WHEN 'deliveries' THEN 3"
                "           WHEN 'sales_order_lines' THEN 4"
                "           WHEN 'return_lines' THEN 5"
                "           WHEN 'delivery_lines' THEN 6 ELSE 9 END), quarantine_id"
            ),
            {"t": tenant_id},
        )
        .mappings()
        .all()
    )

    summary = ReplaySummary()
    touched_periods: set[str] = set()
    touched_batch_ids: set[int] = set()
    directory = CustomerDirectory(session, tenant_id)
    pending_headers: set[tuple[int, str, str]] = set()
    prod_cache: dict[str, int] = {}

    for item in rows:
        qid = int(item["quarantine_id"])
        batch_id = int(item["batch_id"])
        src = str(item["source_system"])
        table = str(item["table_name"])
        r: dict[str, Any] = dict(item["raw_payload"])

        resolved_ok = False
        bdate_str: str | None = None

        if table == "sales_orders":
            cid = _resolve_customer_for_doc(directory, src, r).customer_id
            if cid is not None:
                ds_id = None
                if has_delivery_customer(r):
                    ds_id = _resolve_customer_for_doc(directory, src, r, delivery=True).customer_id
                    if ds_id is None:
                        pending_headers.add((batch_id, table, str(r["doc_no"])))
                        summary.still_pending_count += 1
                        continue
                _upsert_sales_order_header(session, tenant_id, src, batch_id, r, cid, ds_id)
                bdate_str = str(r["business_date"])[:10]
                resolved_ok = True

        elif table == "returns":
            cid = _resolve_customer_for_doc(directory, src, r).customer_id
            if cid is not None:
                _upsert_return_header(session, tenant_id, src, batch_id, r, cid)
                bdate_str = str(r["business_date"])[:10]
                resolved_ok = True

        elif table == "deliveries":
            wname = r.get("warehouse_name")
            if wname:
                wid = session.execute(
                    text(
                        "SELECT warehouse_id FROM std_warehouses WHERE tenant_id = :t AND name = :n"
                    ),
                    {"t": tenant_id, "n": wname},
                ).scalar()
            else:
                wid = None
            if not wname or wid is not None:
                _upsert_delivery_header(
                    session, tenant_id, src, batch_id, r, int(wid) if wid is not None else None
                )
                bdate_str = str(r["business_date"])[:10]
                resolved_ok = True

        elif table == "sales_order_lines":
            if (batch_id, "sales_orders", str(r["doc_no"])) in pending_headers:
                summary.still_pending_count += 1
                continue
            hdr = session.execute(
                text(
                    "SELECT order_id, business_date FROM std_sales_orders"
                    " WHERE tenant_id = :t AND doc_no = :dn AND source_system = :src"
                ),
                {"t": tenant_id, "dn": str(r["doc_no"]), "src": src},
            ).first()
            if hdr is not None:
                oid, bdate_obj = int(hdr[0]), hdr[1]
                bdate_str = str(bdate_obj)[:10]
                pack_res = resolve_line_sku_and_pack(
                    session,
                    tenant_id,
                    source_system=src,
                    source_sku=str(r.get("source_sku") or r["sku"]),
                    trade_unit=str(r.get("trade_unit") or ""),
                    base_unit=str(r.get("base_unit") or ""),
                    trade_qty=parse_qty(r["trade_qty"], "trade_qty"),
                    base_qty=parse_qty(r["base_qty"], "base_qty"),
                    business_date=bdate_str,
                    fallback_catalog=fallback_catalog,
                )
                if pack_res.resolved and pack_res.canonical_sku is not None:
                    pid = _product_id(
                        session, tenant_id, pack_res.canonical_sku, prod_cache, allow_missing=True
                    )
                    if pid is not None:
                        _insert_sales_order_line(
                            session, tenant_id, oid, pid, r, mark_header_corrected=True
                        )
                        resolved_ok = True

        elif table == "return_lines":
            if (batch_id, "returns", str(r["doc_no"])) in pending_headers:
                summary.still_pending_count += 1
                continue
            hdr = session.execute(
                text(
                    "SELECT return_id, business_date FROM std_returns"
                    " WHERE tenant_id = :t AND doc_no = :dn AND source_system = :src"
                ),
                {"t": tenant_id, "dn": str(r["doc_no"]), "src": src},
            ).first()
            if hdr is not None:
                rid, bdate_obj = int(hdr[0]), hdr[1]
                bdate_str = str(bdate_obj)[:10]
                is_amt_only = str(r.get("refund_kind") or "") == "amount_only"
                pack_res = resolve_line_sku_and_pack(
                    session,
                    tenant_id,
                    source_system=src,
                    source_sku=str(r.get("source_sku") or r["sku"]),
                    trade_unit=str(r.get("trade_unit") or ""),
                    base_unit=str(r.get("base_unit") or ""),
                    trade_qty=None if is_amt_only else parse_qty(r["trade_qty"], "trade_qty"),
                    base_qty=None if is_amt_only else parse_qty(r["base_qty"], "base_qty"),
                    business_date=bdate_str,
                    fallback_catalog=fallback_catalog,
                )
                if pack_res.resolved and pack_res.canonical_sku is not None:
                    pid = _product_id(
                        session, tenant_id, pack_res.canonical_sku, prod_cache, allow_missing=True
                    )
                    if pid is not None and _insert_return_line(
                        session,
                        tenant_id,
                        rid,
                        pid,
                        r,
                        quarantine_on_ambiguous=True,
                        mark_header_corrected=True,
                    ):
                        resolved_ok = True

        elif table == "delivery_lines":
            hdr = session.execute(
                text(
                    "SELECT delivery_id, business_date FROM std_deliveries"
                    " WHERE tenant_id = :t AND doc_no = :dn"
                ),
                {"t": tenant_id, "dn": str(r["doc_no"])},
            ).first()
            if hdr is not None:
                did, bdate_obj = int(hdr[0]), hdr[1]
                bdate_str = str(bdate_obj)[:10]
                trade_q = (
                    Decimal(str(r["line_trade_qty"])) if r.get("line_trade_qty") else None
                )
                pack_res = resolve_line_sku_and_pack(
                    session,
                    tenant_id,
                    source_system=src,
                    source_sku=str(r.get("source_sku") or r["sku"]),
                    trade_unit=r.get("trade_unit"),
                    base_unit=r.get("base_unit"),
                    trade_qty=trade_q,
                    base_qty=parse_qty(r["base_qty"], "base_qty"),
                    business_date=bdate_str,
                    fallback_catalog=fallback_catalog,
                )
                if pack_res.resolved and pack_res.canonical_sku is not None:
                    pid = _product_id(
                        session, tenant_id, pack_res.canonical_sku, prod_cache, allow_missing=True
                    )
                    if pid is not None:
                        _insert_delivery_line(session, tenant_id, did, pid, r)
                        resolved_ok = True

        if resolved_ok:
            session.execute(
                text(
                    "UPDATE ingest_quarantine_rows"
                    " SET status = 'resolved', resolved_at = now()"
                    " WHERE tenant_id = :t AND quarantine_id = :qid"
                ),
                {"t": tenant_id, "qid": qid},
            )
            summary.resolved_count += 1
            touched_batch_ids.add(batch_id)
            if bdate_str:
                touched_periods.add(bdate_str[:7])
        else:
            if table in ("sales_orders", "returns"):
                pending_headers.add((batch_id, table, str(r["doc_no"])))
            summary.still_pending_count += 1

    # 基于数据库真实状态刷新受影响批次的对账回执
    if touched_batch_ids:
        from shangmao.connectors.runner import refresh_batch_reconciliation_receipt

        for bid in sorted(touched_batch_ids):
            refresh_batch_reconciliation_receipt(session, tenant_id, bid)

    # 检查是否落入已冻结期间
    for period in sorted(touched_periods):
        frozen_metrics = session.execute(
            text(
                "SELECT metric_name FROM metric_frozen_snapshots"
                " WHERE tenant_id = :t AND period = :p"
            ),
            {"t": tenant_id, "p": period},
        ).scalars().all()
        if not frozen_metrics:
            continue
        if on_frozen == "raise":
            raise FrozenConflict(f"解挂回放落入已冻结期间 {period}，须走差异披露后再刷新")
        ps, pe = _month_bounds(period)
        for mname in frozen_metrics:
            disc = recalc_and_disclose(session, tenant_id, str(mname), period, ps, pe)
            if disc is not None:
                summary.disclosures.append(disc)

    return summary


# 保留给外部显式调用的便捷函数
def resolve_customer_id_for_replay(
    session: Session, tenant_id: str, source_system: str, name: str,
    customer_code: str | None = None,
) -> int | None:
    directory = CustomerDirectory(session, tenant_id)
    return directory.resolve(source_system, name, customer_code).customer_id
