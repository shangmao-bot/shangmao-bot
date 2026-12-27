"""对原始批次复核。模型只选类型、归属和异常，不能修改订单或解除挂起。"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass
from decimal import DecimalException
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.ingest.tabular_importer import (
    _line_amount_cents,
    _parse_bool,
    parse_cents,
    parse_qty,
)

Row = dict[str, Any]
_LINES = {
    "sales_order_lines": "sales_orders",
    "return_lines": "returns",
    "purchase_order_lines": "purchase_orders",
}
_STATUS = {
    "sales_cancelled": "销售作废",
    "purchase_cancelled": "采购作废",
    "purchase_pending": "采购待审",
    "purchase_draft": "采购草稿",
}
_HEADERS = ("sales_orders", "returns", "purchase_orders", *_STATUS)
_TYPES = [*_HEADERS, *_LINES]


@dataclass
class Item:
    cloud_task: Row
    doc_no: str
    line: str
    expected: str
    party_index: int | None
    sku_index: int | None
    reasons: list[str]


@dataclass
class Batch:
    orders: int
    lines: int
    digest: str
    items: list[Item]


def list_batches(session: Session, tenant_id: str) -> list[Row]:
    """只列有订单留痕的批次，不按看板日期、单据状态或是否挂起筛选。"""
    rows = session.execute(
        text("""
        SELECT b.batch_id,b.data_cutoff_at,
          count(*) FILTER (WHERE d.doc_type = ANY(:headers)) AS orders,
          count(*) FILTER (WHERE d.doc_type = ANY(:lines)) AS lines
        FROM sync_batches b JOIN raw_documents d
          ON d.tenant_id=b.tenant_id AND d.batch_id=b.batch_id
        WHERE b.tenant_id=:tenant AND d.doc_type = ANY(:types)
        GROUP BY b.batch_id ORDER BY b.batch_id DESC
    """),
        {"tenant": tenant_id, "headers": list(_HEADERS), "lines": list(_LINES), "types": _TYPES},
    )
    return [
        {"batch_id": b, "cutoff": cutoff.isoformat(), "orders": n, "lines": m}
        for b, cutoff, n, m in rows
    ]


def read_batch(session: Session, tenant_id: str, batch_id: int) -> Batch:
    params = {"tenant": tenant_id, "batch": batch_id, "types": _TYPES}
    records = session.execute(
        text("""
        SELECT d.doc_type, d.payload FROM raw_documents d
        JOIN sync_batches b ON b.tenant_id=d.tenant_id AND b.batch_id=d.batch_id
        WHERE d.tenant_id=:tenant AND d.batch_id=:batch AND d.doc_type = ANY(:types)
        ORDER BY d.id
    """),
        params,
    )
    pending = {
        (_LINES.get(k, k), str(doc))
        for k, doc in session.execute(
            text("""
        SELECT table_name,raw_payload->>'doc_no' FROM ingest_quarantine_rows
        WHERE tenant_id=:tenant AND batch_id=:batch AND status='pending'
          AND table_name = ANY(:types)
    """),
            params,
        )
    }
    headers: dict[tuple[str, str], list[Row]] = defaultdict(list)
    lines: dict[tuple[str, str], list[Row]] = defaultdict(list)
    digest = hashlib.sha256()
    for k, row in records:
        digest.update(json.dumps([k, row], sort_keys=True, ensure_ascii=False).encode())
        doc_no = str(row.get("doc_no") or "")
        if k in _LINES:
            lines[_LINES[k], doc_no].append(row)
        else:
            headers[k, doc_no].append(row)
    digest.update(json.dumps(sorted(pending)).encode())
    items: list[Item] = []
    for key in dict.fromkeys([*headers, *lines]):
        table, doc = key
        heads = headers.get(key, [])
        details = lines.get(key, [])
        issues: list[str] = []
        if key in pending:
            issues.append("本单含挂起数据，须回原流程核实")
        if len(heads) > 1:
            issues.append("同类单号有多条单头记录")
        if not heads or not doc:
            issues.append("缺少单头或单号")
        head = heads[0] if heads else {}
        if details:
            issues.extend(_check_total(table, head, details))
        # 多个单头不做笛卡尔积，明细只分析一次，多出的单头单列。
        for detail in details:
            items.append(_item(len(items) + 1, table, doc, head, detail, issues.copy()))
        for other in heads[1 if details else 0 :]:
            items.append(_item(len(items) + 1, table, doc, other, {}, issues.copy()))
    return Batch(
        sum(map(len, headers.values())), sum(map(len, lines.values())), digest.hexdigest(), items
    )


def _check_total(table: str, head: Row, rows: list[Row]) -> list[str]:
    column = {"sales_orders": "header_order_amount", "returns": "header_return_amount"}
    raw = head.get(column.get(table, ""))
    if raw in (None, ""):
        return []
    try:
        amounts = [
            _line_amount_cents(r)
            for r in rows
            if not _parse_bool(r.get("is_free_gift"), "is_free_gift")
        ]
        if None not in amounts and sum(n for n in amounts if n is not None) != parse_cents(raw):
            return ["单头金额与非赠品明细合计不一致，请核对折扣和口径"]
    except (ValueError, DecimalException):
        return ["无法核对单头金额"]
    return []


def _item(index: int, table: str, doc: str, head: Row, row: Row, issues: list[str]) -> Item:
    """即使 ERP 自由字段中有指令，也只有固定词、枚举和程序解析的数值进入模型。"""
    purchase = table.startswith("purchase")
    party_field = "supplier_name" if purchase else "customer_name"
    party = head.get(party_field)
    missing = (None, "", "未标注供应商", "未标注客户")
    if party in missing:
        issues.append("缺少结算方")
    if not row:
        issues.append(_STATUS.get(table, "只有单头，没有明细"))
    elif not row.get("sku"):
        issues.append("缺少商品")
    if any(
        head.get(k) not in (None, "", "confirmed")
        for k in ("order_status", "return_status", "po_status")
    ):
        issues.append("原单状态未确认")
    gift = reversal = False
    try:
        gift = _parse_bool(row.get("is_free_gift"), "is_free_gift")
        reversal = _parse_bool(head.get("is_reversal"), "is_reversal")
    except ValueError:
        issues.append("赠品或红冲标记不明确")
    if reversal and not purchase:
        issues.append("红冲单需核对原单")
    # 每行独立别名。备选仅为模型词表，不能据此推断存在第二个客户或商品。
    parties = ["甲厂", "乙厂"] if purchase else ["甲店", "乙店"]
    skus = ["甲品", "乙品"]
    p, k = index % 2, (index // 2) % 2
    who = "未报往来方" if party in missing else parties[p]
    if purchase:
        kind, action = ("采退", f"我方退货给{who}") if reversal else ("采购", f"我方向{who}进货")
    elif table == "returns":
        kind, action = "销退", f"{who}退货给我方"
    else:
        kind, action = ("赠品", f"我方赠送给{who}") if gift else ("销售", f"我方发货给{who}")
        if head.get("delivery_store_name") and head["delivery_store_name"] != party:
            action += f"，{parties[1 - p]}收货，{who}结算"
    if table in _STATUS:
        action = _STATUS[table]
    if row.get(party_field) and party not in missing and row[party_field] != party:
        action += f"，单头结算方{who}，明细结算方{parties[1 - p]}"
        issues.append("单头与明细的结算方不一致")
    sku = skus[k] if row.get("sku") else "商品未报"
    if head.get("sku") and row.get("sku") and row["sku"] != head["sku"]:
        action += f"，单头商品为{skus[1 - k]}"
        issues.append("单头与明细的商品不一致")
    qty_state = amount_state = "MISSING"
    if row:
        try:
            qty = parse_qty(row.get("trade_qty"))
            qty_state = "POSITIVE" if qty > 0 else ("ZERO" if qty == 0 else "NEGATIVE")
            if qty <= 0:
                issues.append("交易数量非正数")
            cents = _line_amount_cents(row)
            if cents is None or abs(cents) >= 10**16:
                raise ValueError
            amount_state = "POSITIVE" if cents > 0 else ("ZERO" if cents == 0 else "NEGATIVE")
            if gift and cents != 0:
                issues.append("赠品存在非零金额，请核对计价口径")
            elif not gift and cents == 0:
                issues.append("零金额未标赠品")
            if cents < 0:
                issues.append("负金额需核对折扣或退货方向")
        except (ValueError, DecimalException):
            issues.append("缺数量、金额或数字格式异常")
    # 仅传状态码，避免用数量和金额反推出进价。
    cloud_task = {
        "id": str(index),
        "text": f"{action}，{sku}，数量{qty_state}，金额{amount_state}",
        "parties": parties,
        "skus": skus,
    }
    return Item(
        cloud_task,
        doc,
        str(row.get("line_no") or ("—" if not row else index)),
        kind,
        None if party in missing else p,
        k if row.get("sku") else None,
        issues,
    )


def summarize(batch: Batch, predictions: list[Row]) -> Row:
    """按本机顺序逐条对齐。缺答、归属不符和程序已知异常不能被模型放行。"""
    by_id = {p["id"]: p for p in predictions}
    results = []
    analyzed = 0
    for item in batch.items:
        reasons = item.reasons.copy()
        pred = by_id.get(item.cloud_task["id"])
        if pred is None:
            kind, flag = "未识别", "未完成"
            reasons.append("未取得有效结果")
        else:
            analyzed += 1
            kind, flag = pred["kind"], pred["flag"]
            if kind != item.expected:
                reasons.append(f"模型与原单类型（{item.expected}）不一致")
            if pred["party"] != item.party_index:
                reasons.append("结算方未识别或不一致")
            if pred["sku"] != item.sku_index:
                reasons.append("商品未识别或不一致")
            if flag != "正常":
                reasons.append(f"模型提示{flag}")
        results.append(
            {
                "doc_no": item.doc_no,
                "line": item.line,
                "kind": kind,
                "flag": flag,
                "reasons": reasons,
                "review": bool(reasons),
            }
        )
    return {"results": results, "review": sum(r["review"] for r in results), "analyzed": analyzed}
