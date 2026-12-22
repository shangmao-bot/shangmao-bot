"""效期覆盖按有效仓品统计，实物、可售、隔离及缺口可逐项追溯。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.reconcile.snapshots import inventory_rows_sql


def expiry_gap(
    lots: Any, expiry: date | None, on_hand: Decimal, available: Decimal | None
) -> str | None:
    if available is not None and (available < 0 or available > on_hand):
        return "可用量与在手不符"
    if lots is None:
        return "缺效期" if expiry is None else None
    if not isinstance(lots, list) or not lots:
        return "批次明细不完整"
    total = Decimal(0)
    for lot in lots:
        if not isinstance(lot, dict):
            return "批次格式异常"
        try:
            vals = [
                Decimal(str(lot[k])) if str(lot.get(k) or "").strip() or lot.get(k) == 0 else None
                for k in ("on_hand", "qty", "available")
            ]
            oh, qty, av = vals
            if any(v is not None and (not v.is_finite() or v < 0) for v in vals):
                return "批次数量异常"
            if oh is not None and qty is not None and oh != qty:
                return "批次数量冲突"
            amount = oh if oh is not None else qty
            if amount is None or (av is not None and av > amount):
                return "批次实物量待核"
            total += amount
            if amount > 0:
                date.fromisoformat(str(lot.get("expiry_date") or "").strip()[:10])
        except ValueError:
            return "批次缺效期或日期异常"
        except InvalidOperation:
            return "批次数量异常"
    return "批次合计与在手不符" if total != on_hand else None


def inventory_coverage(
    session: Session, tenant_id: str, as_of: date, *, include_cost: bool
) -> dict[str, Any]:
    relation = inventory_rows_sql(session, as_of, include_cost=include_cost)
    rows = (
        session.execute(
            text(f"""
        WITH latest AS ({relation})
        SELECT s.*,w.name AS warehouse_name,p.sku,
               (w.is_sellable AND w.warehouse_type <> 'damaged') AS sellable
        FROM latest s
        LEFT JOIN std_warehouses w ON w.tenant_id=s.tenant_id AND w.warehouse_id=s.warehouse_id
        LEFT JOIN std_products p ON p.tenant_id=s.tenant_id AND p.product_id=s.product_id
        ORDER BY s.warehouse_id,s.product_id
        """),
            {"t": tenant_id, "as_of": as_of},
        )
        .mappings()
        .all()
    )
    days = sorted({str(r["snapshot_date"]) for r in rows})
    complete = len(days) == 1 and all(r["snapshot_scope"] == "full" for r in rows)
    gaps = []
    stock = sellable = sell_missing = cost_missing = 0
    for r in rows:
        if r["on_hand"] <= 0:
            continue
        stock += 1
        sellable += int(bool(r["sellable"]))
        if include_cost and (
            r["cost_source"] in ("missing", "conflict")
            or ((r["book_value_cents"] or 0) <= 0 and (r["unit_cost_cents"] or 0) <= 0)
        ):
            cost_missing += 1
        reason = expiry_gap(r["expiry_lots"], r["expiry_date"], r["on_hand"], r["available"])
        if reason:
            sell_missing += int(bool(r["sellable"]))
            gaps.append(
                {
                    "warehouse_id": r["warehouse_id"],
                    "warehouse_name": r["warehouse_name"],
                    "product_id": r["product_id"],
                    "sku": r["sku"],
                    "snapshot_date": str(r["snapshot_date"]),
                    "sellable": bool(r["sellable"]),
                    "reason": reason,
                }
            )
    missing = len(gaps)
    note = (
        f"已见 {stock} 个正库存仓品，其中可售 {sellable} 个、隔离 {stock - sellable} 个。"
        f"可售仓效期待核 {sell_missing} 个，隔离仓待核 {missing - sell_missing} 个。"
    )
    if missing or not stock or not complete:
        note += "效期或范围待核，严禁报 0 批。"
    scope = "当日全量" if complete else "按仓品取截至查询日的最近快照，全仓范围待核"
    return {
        "total_rows": len(rows),
        "in_stock_rows": stock,
        "zero_or_neg_stock_rows": len(rows) - stock,
        "sellable_in_stock_rows": sellable,
        "unsellable_in_stock_rows": stock - sellable,
        "missing_expiry_rows": missing,
        "sellable_in_stock_missing_rows": sell_missing,
        "unsellable_in_stock_missing_rows": missing - sell_missing,
        "covered_rows": stock - missing,
        "missing_items": gaps,
        "snapshot_dates": days,
        "snapshot_scope": scope,
        "scope_complete": complete,
        "status": "complete"
        if sellable and not sell_missing and complete
        else ("partial" if sellable > sell_missing else "missing"),
        "note": note + scope,
        **({"missing_cost_rows": cost_missing} if include_cost else {}),
    }
