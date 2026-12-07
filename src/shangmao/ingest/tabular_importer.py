"""Fail-Closed 表格/快照导入器。

硬规则：
- 数字不可信（NaN / ±Infinity / 金额非整数分 / 必填缺列 / 同 benefit_ref 冲突）一律整包拒收；
- batch_hash 幂等：同 hash 重导直接跳过并返回已有 batch_id；
- 30 天回补窗口：同表同单号在回补窗口内出现内容变化，记入差异清单；
- 全部行先入 raw_documents（原始留痕），再映射进 std_*；
- 开启 quarantine_unresolved=True 时，货号未确认/箱规冲突/客户未知/原行歧义四类行级归属待核数据
  进入 ingest_quarantine_rows，绝不污染 std_* 与任何确定性指标。
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.ingest.source_reader import Pack
from shangmao.ingest.standard_package import REQUIRED_COLUMNS, StandardPackage, validate_package
from shangmao.ontology.keys import customer_natural_key, doc_key
from shangmao.ontology.pack_resolver import resolve_line_sku_and_pack

PURCHASE_TABLES = {
    "purchase_orders": "std_purchase_orders",
    "purchase_order_lines": "std_purchase_order_lines",
}
FACT_TABLES = {
    "inventory_moves": "std_inventory_moves",
    "stock_counts": "std_stock_counts",
    "stock_count_lines": "std_stock_count_lines",
    "settlements": "std_settlements",
    "settlement_lines": "std_settlement_lines",
    "fee_items": "std_fee_items",
    "bank_receipts": "std_bank_receipts",
}
FACT_OPTIONAL = {
    "inventory_moves": ("from_warehouse", "to_warehouse"),
    "fee_items": ("sku", "settlement_doc_no", "benefit_ref"),
    "bank_receipts": ("settlement_doc_no",),
}

BACKFILL_WINDOW_DAYS = 30


class ImportRejected(ValueError):
    """Fail-Closed：数据不可信，整包拒收。"""


_NUM_CLEAN = re.compile(r"[,\s]")


def _to_decimal(value: Any, field_name: str, *, allow_percent: bool = True) -> Decimal:
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        raise ImportRejected(f"{field_name} 出现 NaN/Infinity，整包拒收")
    text_value = _NUM_CLEAN.sub("", str(value))
    is_percent = text_value.endswith("%")
    if is_percent:
        if not allow_percent:
            raise ImportRejected(f"{field_name} 不允许百分比格式进入金额字段: {value!r}")
        text_value = text_value[:-1]
    try:
        dec = Decimal(text_value)
    except InvalidOperation as e:
        raise ImportRejected(f"{field_name} 无法解析为数字: {value!r}") from e
    if not dec.is_finite():
        raise ImportRejected(f"{field_name} 出现 NaN/Infinity，整包拒收")
    return dec / 100 if is_percent else dec


def parse_cents(value: Any, field_name: str = "amount") -> int:
    """元 -> cents。'1,234.56' -> 123456；含 '%' 百分比格式直接拒收。"""
    dec = _to_decimal(value, field_name, allow_percent=False)
    return int((dec * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def parse_qty(value: Any, field_name: str = "qty") -> Decimal:
    return _to_decimal(value, field_name, allow_percent=True)


CORE_RECONCILED_TABLES: tuple[str, ...] = (
    "sales_orders",
    "sales_order_lines",
    "returns",
    "return_lines",
    "deliveries",
    "delivery_lines",
    "inventory_snapshots",
)
EXTRA_RECONCILED_TABLES: tuple[str, ...] = (
    "payments",
    "purchase_orders",
    "purchase_order_lines",
    "ar_snapshots",
    *FACT_TABLES.keys(),
)
ALL_RECONCILED_TABLES: tuple[str, ...] = (
    *CORE_RECONCILED_TABLES,
    *EXTRA_RECONCILED_TABLES,
)


@dataclass
class ImportSummary:
    batch_id: int
    skipped_as_duplicate: bool = False
    rows_per_table: dict[str, int] = field(default_factory=dict)
    db_rows_per_table: dict[str, int] = field(default_factory=dict)
    skipped_existing_rows_per_table: dict[str, int] = field(default_factory=dict)
    raw_rows_per_table: dict[str, int] = field(default_factory=dict)
    quarantined_rows_per_table: dict[str, int] = field(default_factory=dict)
    existing_batch_rows_per_table: dict[str, int] = field(default_factory=dict)
    backfill_diffs: list[str] = field(default_factory=list)
    # 缺源过账时间的单据数（导入统一落 18:00，WO-08 时效分母须剔除并披露比例）
    posted_at_defaulted: int = 0
    posted_at_total: int = 0
    quarantined_rows: int = 0
    quarantine_reasons: dict[str, int] = field(default_factory=dict)
    pending_quarantined_rows: int = 0
    pending_quarantine_reasons: dict[str, int] = field(default_factory=dict)
    pending_quarantined_rows_per_table: dict[str, int] = field(default_factory=dict)
    repaired_docs: list[dict[str, Any]] = field(default_factory=list)


def measure_batch_db_rows(
    session: Session,
    tenant_id: str,
    batch_id: int,
    tables: set[str] | tuple[str, ...] | None = None,
) -> dict[str, int]:
    """按 batch_id 直接在 PostgreSQL 实测各标准表当前真实落库行数（严禁 raw-pending 倒推）。"""
    target_tables = (
        [t for t in ALL_RECONCILED_TABLES if t in tables]
        if tables is not None
        else list(CORE_RECONCILED_TABLES)
    )
    params = {"t": tenant_id, "b": batch_id}
    counts: dict[str, int] = {}
    _line_repair_meta: dict[str, tuple[str, str, str, str]] = {
        "sales_order_lines": ("std_sales_order_lines", "std_sales_orders", "order_id", "doc_no"),
        "return_lines": ("std_return_lines", "std_returns", "return_id", "doc_no"),
        "delivery_lines": ("std_delivery_lines", "std_deliveries", "delivery_id", "doc_no"),
        "purchase_order_lines": (
            "std_purchase_order_lines",
            "std_purchase_orders",
            "po_id",
            "doc_no",
        ),
    }

    def _measure_line_table_with_repairs(
        line_tbl: str, hdr_tbl: str, id_col: str, doc_col: str
    ) -> int:
        own_cnt = int(
            session.scalar(
                text(
                    f"SELECT COUNT(*) FROM {line_tbl} l"
                    f" JOIN {hdr_tbl} h ON h.{id_col} = l.{id_col}"
                    " WHERE l.tenant_id = :t AND h.batch_id = :b"
                ),
                params,
            )
            or 0
        )
        # 跨批空单头补录纠错：基于 PostgreSQL 实测行数与 batch_correction 留痕双向扣减/归集，
        # 保证“原空单头批次不靠他批补行凑平，纠错批次实测归集到自己补入的真实落库行数”。
        repaired_in = int(
            session.scalar(
                text(
                    "SELECT COALESCE(SUM(LEAST(doc_lines.cnt, bc.rep_cnt)), 0)"
                    " FROM ("
                    "     SELECT payload->>'doc_no' AS doc_no,"
                    "            COALESCE("
                    "              SUM(CAST(payload->>'repaired_line_count' AS int)), 0"
                    "            ) AS rep_cnt"
                    "     FROM raw_documents"
                    "     WHERE tenant_id = :t"
                    "       AND doc_type = 'batch_correction'"
                    "       AND payload->>'header_table' = :ht"
                    "       AND CAST(payload->>'prior_batch_id' AS bigint) = :b"
                    "       AND CAST(payload->>'correction_batch_id' AS bigint) <> :b"
                    "     GROUP BY payload->>'doc_no'"
                    " ) bc"
                    " JOIN ("
                    f"     SELECT h.{doc_col} AS doc_no, COUNT(*) AS cnt"
                    f"     FROM {line_tbl} l"
                    f"     JOIN {hdr_tbl} h ON h.{id_col} = l.{id_col}"
                    "     WHERE l.tenant_id = :t AND h.batch_id = :b"
                    f"     GROUP BY h.{doc_col}"
                    " ) doc_lines ON doc_lines.doc_no = bc.doc_no"
                ),
                {"t": tenant_id, "b": batch_id, "ht": hdr_tbl},
            )
            or 0
        )
        repaired_out = int(
            session.scalar(
                text(
                    "SELECT COALESCE(SUM(LEAST(doc_lines.cnt, bc.rep_cnt)), 0)"
                    " FROM ("
                    "     SELECT payload->>'doc_no' AS doc_no,"
                    "            CAST(payload->>'prior_batch_id' AS bigint) AS prior_b,"
                    "            COALESCE("
                    "              SUM(CAST(payload->>'repaired_line_count' AS int)), 0"
                    "            ) AS rep_cnt"
                    "     FROM raw_documents"
                    "     WHERE tenant_id = :t"
                    "       AND doc_type = 'batch_correction'"
                    "       AND payload->>'header_table' = :ht"
                    "       AND CAST(payload->>'correction_batch_id' AS bigint) = :b"
                    "       AND CAST(payload->>'prior_batch_id' AS bigint) <> :b"
                    "     GROUP BY payload->>'doc_no', CAST(payload->>'prior_batch_id' AS bigint)"
                    " ) bc"
                    " JOIN ("
                    f"     SELECT h.{doc_col} AS doc_no, h.batch_id AS hdr_b, COUNT(*) AS cnt"
                    f"     FROM {line_tbl} l"
                    f"     JOIN {hdr_tbl} h ON h.{id_col} = l.{id_col}"
                    "     WHERE l.tenant_id = :t"
                    f"     GROUP BY h.{doc_col}, h.batch_id"
                    " ) doc_lines"
                    "   ON doc_lines.doc_no = bc.doc_no AND doc_lines.hdr_b = bc.prior_b"
                ),
                {"t": tenant_id, "b": batch_id, "ht": hdr_tbl},
            )
            or 0
        )
        return max(0, own_cnt - repaired_in) + repaired_out

    for tbl in target_tables:
        if tbl in _line_repair_meta:
            l_tbl, h_tbl, id_col, doc_col = _line_repair_meta[tbl]
            counts[tbl] = _measure_line_table_with_repairs(l_tbl, h_tbl, id_col, doc_col)
            continue
        if tbl == "sales_orders":
            sql = "SELECT COUNT(*) FROM std_sales_orders WHERE tenant_id = :t AND batch_id = :b"
        elif tbl == "returns":
            sql = "SELECT COUNT(*) FROM std_returns WHERE tenant_id = :t AND batch_id = :b"
        elif tbl == "deliveries":
            sql = "SELECT COUNT(*) FROM std_deliveries WHERE tenant_id = :t AND batch_id = :b"
        elif tbl == "inventory_snapshots":
            sql = (
                "SELECT COUNT(DISTINCT s.snapshot_id)"
                " FROM std_inventory_snapshots s"
                " JOIN std_warehouses w"
                "   ON w.warehouse_id = s.warehouse_id AND w.tenant_id = s.tenant_id"
                " JOIN std_products p"
                "   ON p.product_id = s.product_id AND p.tenant_id = s.tenant_id"
                " JOIN ("
                "     SELECT DISTINCT"
                "         CAST(payload->>'snapshot_date' AS date) AS snapshot_date,"
                "         payload->>'warehouse_name' AS warehouse_name,"
                "         payload->>'sku' AS sku"
                "     FROM raw_documents"
                "     WHERE tenant_id = :t AND batch_id = :b"
                "       AND doc_type = 'inventory_snapshots'"
                " ) r"
                "   ON s.snapshot_date = r.snapshot_date"
                "  AND w.name = r.warehouse_name"
                "  AND p.sku = r.sku"
                " WHERE s.tenant_id = :t"
                "   AND NOT EXISTS ("
                "       SELECT 1 FROM raw_documents prev"
                "       WHERE prev.tenant_id = :t"
                "         AND prev.batch_id < :b"
                "         AND prev.doc_type = 'inventory_snapshots'"
                "         AND CAST(prev.payload->>'snapshot_date' AS date) = r.snapshot_date"
                "         AND prev.payload->>'warehouse_name' = r.warehouse_name"
                "         AND prev.payload->>'sku' = r.sku"
                "   )"
            )
        elif tbl == "ar_snapshots":
            sql = (
                "SELECT COUNT(DISTINCT s.snapshot_id)"
                " FROM std_ar_snapshots s"
                " JOIN std_customers c"
                "   ON c.customer_id = s.customer_id AND c.tenant_id = s.tenant_id"
                " JOIN ("
                "     SELECT DISTINCT"
                "         CAST(payload->>'snapshot_date' AS date) AS snapshot_date,"
                "         payload->>'customer_name' AS customer_name"
                "     FROM raw_documents"
                "     WHERE tenant_id = :t AND batch_id = :b"
                "       AND doc_type = 'ar_snapshots'"
                " ) r"
                "   ON s.snapshot_date = r.snapshot_date"
                "  AND c.name = r.customer_name"
                " WHERE s.tenant_id = :t"
                "   AND NOT EXISTS ("
                "       SELECT 1 FROM raw_documents prev"
                "       WHERE prev.tenant_id = :t"
                "         AND prev.batch_id < :b"
                "         AND prev.doc_type = 'ar_snapshots'"
                "         AND CAST(prev.payload->>'snapshot_date' AS date) = r.snapshot_date"
                "         AND prev.payload->>'customer_name' = r.customer_name"
                "   )"
            )
        elif tbl == "payments":
            sql = "SELECT COUNT(*) FROM std_payments WHERE tenant_id = :t AND batch_id = :b"
        elif tbl == "purchase_orders":
            sql = "SELECT COUNT(*) FROM std_purchase_orders WHERE tenant_id = :t AND batch_id = :b"
        elif tbl in FACT_TABLES:
            sql = f"SELECT COUNT(*) FROM {FACT_TABLES[tbl]} WHERE tenant_id = :t AND batch_id = :b"
        else:
            continue
        counts[tbl] = int(session.scalar(text(sql), params) or 0)
    return counts


def measure_batch_pending_quarantine(
    session: Session, tenant_id: str, batch_id: int
) -> tuple[dict[str, int], dict[str, int]]:
    """按 batch_id 实测当前仍处于 pending 状态的挂起行数（按表与按原因）。"""
    pending_by_table: dict[str, int] = {}
    pending_reasons: dict[str, int] = {}
    for tbl_name, r_code, cnt in session.execute(
        text(
            "SELECT table_name, reason_code, COUNT(*) "
            "FROM ingest_quarantine_rows "
            "WHERE tenant_id = :t AND batch_id = :b AND status = 'pending' "
            "GROUP BY table_name, reason_code"
        ),
        {"t": tenant_id, "b": batch_id},
    ).all():
        c_int = int(cnt or 0)
        t_str = str(tbl_name)
        r_str = str(r_code)
        pending_by_table[t_str] = pending_by_table.get(t_str, 0) + c_int
        pending_reasons[r_str] = pending_reasons.get(r_str, 0) + c_int
    return pending_by_table, pending_reasons


def measure_batch_raw_rows(session: Session, tenant_id: str, batch_id: int) -> dict[str, int]:
    """按 batch_id 实测 raw_documents 中各标准表原始留痕行数。"""
    return {
        str(dt): int(cnt or 0)
        for dt, cnt in session.execute(
            text(
                "SELECT doc_type, COUNT(*) "
                "FROM raw_documents "
                "WHERE tenant_id = :t AND batch_id = :b "
                "  AND doc_type <> 'batch_reconciliation_receipt' "
                "  AND doc_type <> 'batch_correction' "
                "GROUP BY doc_type"
            ),
            {"t": tenant_id, "b": batch_id},
        ).all()
    }


_BULK_CHUNK_SIZE = 2000


def _raw_insert(
    session: Session, tenant: str, batch_id: int, table: str, row: dict[str, Any]
) -> None:
    session.execute(
        text(
            "INSERT INTO raw_documents (tenant_id, batch_id, doc_type, payload)"
            " VALUES (:t, :b, :dt, CAST(:p AS jsonb))"
        ),
        {"t": tenant, "b": batch_id, "dt": table, "p": json.dumps(row, ensure_ascii=False)},
    )


def _raw_insert_many(
    session: Session,
    tenant: str,
    batch_id: int,
    items: list[tuple[str, dict[str, Any]]],
) -> None:
    """分块 executemany 批量写入 raw_documents，语义与逐行 _raw_insert 完全一致。"""
    if not items:
        return
    stmt = text(
        "INSERT INTO raw_documents (tenant_id, batch_id, doc_type, payload)"
        " VALUES (:t, :b, :dt, CAST(:p AS jsonb))"
    )
    for start in range(0, len(items), _BULK_CHUNK_SIZE):
        chunk = [
            {
                "t": tenant,
                "b": batch_id,
                "dt": dt,
                "p": json.dumps(row, ensure_ascii=False),
            }
            for dt, row in items[start : start + _BULK_CHUNK_SIZE]
        ]
        session.execute(stmt, chunk)


def _detect_backfill_diffs(
    session: Session, tenant: str, table: str, rows: list[dict[str, Any]], key_field: str
) -> list[str]:
    """回补窗口差异检测：同一 doc_no 在 30 天内再次导入且内容有变 -> 记录。

    按键集合分批下推到 PostgreSQL（ANY + DISTINCT ON），既避免大批量导入的 N+1 扫描，
    又避免将 30 天全量无关历史 payload 全部拉入 Python 内存。
    """
    diffs: list[str] = []
    incoming_keys = sorted({str(r.get(key_field, "")) for r in rows if str(r.get(key_field, ""))})
    if not incoming_keys:
        return diffs
    cutoff = datetime.now(timezone.utc) - timedelta(days=BACKFILL_WINDOW_DAYS)
    latest_by_key: dict[str, dict[str, Any]] = {}
    chunk_size = 2000
    # 针对 doc_no / name 两个白名单主键使用字面量表达式，确保命中 0014 表达式复合索引
    if key_field == "doc_no":
        stmt = text(
            "SELECT DISTINCT ON (payload->>'doc_no') payload->>'doc_no' AS k, payload"
            " FROM raw_documents"
            " WHERE tenant_id = :t AND doc_type = :dt AND ingested_at >= :c"
            "   AND (payload->>'doc_no') IS NOT NULL"
            "   AND (payload->>'doc_no') = ANY(:keys)"
            " ORDER BY (payload->>'doc_no'), id DESC"
        )
    elif key_field == "name":
        stmt = text(
            "SELECT DISTINCT ON (payload->>'name') payload->>'name' AS k, payload"
            " FROM raw_documents"
            " WHERE tenant_id = :t AND doc_type = :dt AND ingested_at >= :c"
            "   AND (payload->>'name') IS NOT NULL"
            "   AND (payload->>'name') = ANY(:keys)"
            " ORDER BY (payload->>'name'), id DESC"
        )
    else:
        stmt = text(
            "SELECT DISTINCT ON (payload->>:k) payload->>:k AS k, payload"
            " FROM raw_documents"
            " WHERE tenant_id = :t AND doc_type = :dt AND ingested_at >= :c"
            "   AND payload->>:k = ANY(:keys)"
            " ORDER BY payload->>:k, id DESC"
        )
    for start in range(0, len(incoming_keys), chunk_size):
        chunk = incoming_keys[start : start + chunk_size]
        params: dict[str, Any] = {"t": tenant, "dt": table, "c": cutoff, "keys": chunk}
        if key_field not in ("doc_no", "name"):
            params["k"] = key_field
        existing_rows = session.execute(stmt, params).all()
        for k_val, payload in existing_rows:
            if k_val is not None and isinstance(payload, dict):
                latest_by_key[str(k_val)] = payload
    if not latest_by_key:
        return diffs
    for row in rows:
        key = str(row.get(key_field, ""))
        if not key:
            continue
        existing = latest_by_key.get(key)
        if existing is not None:
            changed = [k for k, v in row.items() if str(existing.get(k)) != str(v)]
            if changed:
                diffs.append(f"{table}/{key} 回补字段变化: {changed}")
    return diffs


def precheck_package(pkg: StandardPackage) -> None:
    """导入与 --dry-run 共用的只读契约预检：校验必填列、同批重复单据头与数值合法性。"""
    validate_package(pkg)

    # 预检同批重复单据头（Fail-Closed：防止 ON CONFLICT DO NOTHING 触发误跳过明细）
    for hdr_tbl in (
        "sales_orders",
        "deliveries",
        "returns",
        "purchase_orders",
        "stock_counts",
        "settlements",
    ):
        seen_dn: set[str] = set()
        dups_dn: list[str] = []
        for row in pkg.tables.get(hdr_tbl, []):
            dn = str(row.get("doc_no", "")).strip()
            if not dn:
                continue
            if dn in seen_dn and dn not in dups_dn:
                dups_dn.append(dn)
            seen_dn.add(dn)
        if dups_dn:
            sample = ", ".join(dups_dn[:5])
            raise ImportRejected(f"{hdr_tbl} 存在同批重复单据头: {sample}，整包拒收")

    # 预解析全部数字：任何一行不可信即整包拒收（先验后写）
    for row in pkg.tables.get("sales_orders", []):
        if row.get("header_order_amount") not in (None, ""):
            parse_cents(row["header_order_amount"], "header_order_amount")
    for row in pkg.tables.get("returns", []):
        if row.get("header_return_amount") not in (None, ""):
            parse_cents(row["header_return_amount"], "header_return_amount")
    for row in pkg.tables.get("sales_order_lines", []):
        parse_cents(row["trade_unit_price"], "trade_unit_price")
        parse_qty(row["trade_qty"], "trade_qty")
        parse_qty(row["base_qty"], "base_qty")
        if row.get("ordered_base_qty") not in (None, ""):
            parse_qty(row["ordered_base_qty"], "ordered_base_qty")
    for row in pkg.tables.get("return_lines", []):
        parse_cents(row["trade_unit_price"], "trade_unit_price")
        parse_qty(row["trade_qty"], "trade_qty")
        parse_qty(row["base_qty"], "base_qty")
        if row.get("received_base_qty") not in (None, ""):
            parse_qty(row["received_base_qty"], "received_base_qty")
    for row in pkg.tables.get("payments", []):
        parse_cents(row["amount"], "amount")
    for row in pkg.tables.get("delivery_lines", []):
        parse_qty(row["base_qty"], "base_qty")
    for row in pkg.tables.get("purchase_order_lines", []):
        parse_cents(row["trade_unit_price"], "trade_unit_price")
        parse_qty(row["trade_qty"], "trade_qty")
        parse_qty(row["base_qty"], "base_qty")
    for row in pkg.tables.get("inventory_snapshots", []):
        parse_qty(row["on_hand"], "on_hand")
        if row.get("allocated") not in (None, ""):
            parse_qty(row["allocated"], "allocated")
        if row.get("available") not in (None, ""):
            parse_qty(row["available"], "available")

    # 预检明细行重复（WO-42 42.4）：
    # 1) 带显式行号的明细表：同批同 (doc_no, line_no) 严禁重复；
    # 2) 无显式行号（缺 line_no 或 file_ordinal）：同批完全重复业务行 Fail-Closed 拒收。
    for line_tbl in (
        "sales_order_lines",
        "return_lines",
        "delivery_lines",
        "purchase_order_lines",
    ):
        seen_explicit: set[tuple[str, str]] = set()
        dup_explicit: list[str] = []
        seen_unkeyed: set[tuple[Any, ...]] = set()
        dup_unkeyed: list[str] = []
        for row in pkg.tables.get(line_tbl, []):
            dn = str(row.get("doc_no", "")).strip()
            lno = str(row.get("line_no", "")).strip()
            lkind = str(row.get("line_key_kind") or ("explicit" if lno else "file_ordinal"))
            if lno and lkind != "file_ordinal":
                ekey = (dn, lno)
                if ekey in seen_explicit:
                    tag = f"{dn}#{lno}"
                    if tag not in dup_explicit:
                        dup_explicit.append(tag)
                seen_explicit.add(ekey)
            else:
                def _fp_num(val: Any) -> str:
                    if val is None:
                        return ""
                    if isinstance(val, str) and not val.strip():
                        return ""
                    try:
                        return str(_to_decimal(val, "fp", allow_percent=False).normalize())
                    except ImportRejected:
                        return str(val).strip()

                sku_k = str(row.get("source_sku") or row.get("sku") or "").strip()
                raw_gift = row.get("is_free_gift", False)
                is_gift = (
                    raw_gift
                    if isinstance(raw_gift, bool)
                    else str(raw_gift or "").strip().lower() in {"true", "1", "yes", "y", "是"}
                )
                if line_tbl == "delivery_lines":
                    fp: tuple[Any, ...] = (
                        dn,
                        sku_k,
                        _fp_num(row.get("base_qty")),
                        str(row.get("order_doc_no") or "").strip(),
                        str(row.get("order_line_no") or "").strip(),
                        _fp_num(row.get("signed_base_qty")),
                    )
                elif line_tbl == "purchase_order_lines":
                    fp = (
                        dn,
                        sku_k,
                        str(row.get("trade_unit") or "").strip(),
                        _fp_num(row.get("trade_qty")),
                        _fp_num(row.get("trade_unit_price") or row.get("unit_cost")),
                        str(row.get("base_unit") or "").strip(),
                        _fp_num(row.get("base_qty") or row.get("qty")),
                        _fp_num(row.get("unit_cost")),
                        _fp_num(row.get("ordered_base_qty")),
                        _fp_num(row.get("received_base_qty")),
                        str(row.get("batch_expiry_date") or "").strip(),
                    )
                else:
                    fp = (
                        dn,
                        sku_k,
                        str(row.get("trade_unit") or "").strip(),
                        _fp_num(row.get("trade_qty")),
                        _fp_num(row.get("trade_unit_price")),
                        str(row.get("base_unit") or "").strip(),
                        _fp_num(row.get("base_qty")),
                        is_gift,
                        str(row.get("gift_promo_id") or "").strip(),
                        str(row.get("batch_expiry_date") or "").strip(),
                        str(row.get("order_doc_no") or "").strip(),
                        str(row.get("order_line_no") or "").strip(),
                        _fp_num(row.get("unit_cost")),
                        _fp_num(row.get("ordered_base_qty")),
                        _fp_num(row.get("received_base_qty")),
                    )
                if fp in seen_unkeyed:
                    tag = f"{dn}/{sku_k}"
                    if tag not in dup_unkeyed:
                        dup_unkeyed.append(tag)
                seen_unkeyed.add(fp)
        if dup_explicit:
            sample = ", ".join(dup_explicit[:5])
            raise ImportRejected(
                f"{line_tbl} 存在同批重复显式行号（请去重后重导）: {sample}"
            )
        if dup_unkeyed:
            sample = ", ".join(dup_unkeyed[:5])
            raise ImportRejected(
                f"{line_tbl} 存在无显式行号的完全重复行"
                f"（疑似重复导出，请补充行号或去重后重导）: {sample}"
            )


def import_package(
    session: Session,
    pkg: StandardPackage,
    *,
    quarantine_unresolved: bool = False,
    fallback_catalog: dict[str, dict[str, Pack]] | None = None,
) -> ImportSummary:
    """导入一个标准包。数字不可信 -> ImportRejected；归属待核可走挂起区。

    整个新批次写入包在 Savepoint（session.begin_nested()）中，失败时零半批残留；
    全部入库行数由 PostgreSQL 实测 COUNT(*) 得出，严禁 raw - pending 倒推。
    """
    validate_package(pkg)

    existing = session.execute(
        text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t AND batch_hash = :h"),
        {"t": pkg.tenant_id, "h": pkg.batch_hash},
    ).scalar()
    if existing is not None:
        existing_bid = int(existing)
        pending_by_table, pending_reasons = measure_batch_pending_quarantine(
            session, pkg.tenant_id, existing_bid
        )
        raw_counts = measure_batch_raw_rows(session, pkg.tenant_id, existing_bid)
        existing_raw = {t: raw_counts.get(t, 0) for t in pkg.tables}
        measured_tables = set(pkg.tables) | set(raw_counts)
        db_rows = measure_batch_db_rows(
            session, pkg.tenant_id, existing_bid, tables=measured_tables
        )
        return ImportSummary(
            batch_id=existing_bid,
            skipped_as_duplicate=True,
            db_rows_per_table=db_rows,
            raw_rows_per_table=existing_raw,
            existing_batch_rows_per_table=dict(db_rows),
            pending_quarantined_rows=sum(pending_by_table.values()),
            pending_quarantine_reasons=pending_reasons,
            pending_quarantined_rows_per_table=pending_by_table,
        )

    precheck_package(pkg)

    with session.begin_nested():
        created = session.execute(
            text(
                "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                " VALUES (:t, CAST(:c AS timestamptz), :e, :h) RETURNING batch_id"
            ),
            {
                "t": pkg.tenant_id,
                "c": pkg.data_cutoff_at,
                "e": pkg.exporter_name,
                "h": pkg.batch_hash,
            },
        ).scalar()
        if created is None:
            raise RuntimeError("sync_batches 写入失败")
        batch_id = int(created)

        summary = ImportSummary(batch_id=batch_id)
        has_prior_raw = session.execute(
            text("SELECT 1 FROM raw_documents WHERE tenant_id = :t LIMIT 1"),
            {"t": pkg.tenant_id},
        ).scalar()
        for table, rows in pkg.tables.items():
            key_field = "doc_no" if "doc_no" in (rows[0] if rows else {}) else "name"
            if has_prior_raw and rows and key_field in rows[0]:
                summary.backfill_diffs.extend(
                    _detect_backfill_diffs(session, pkg.tenant_id, table, rows, key_field)
                )
            _raw_insert_many(
                session, pkg.tenant_id, batch_id, [(table, row) for row in rows]
            )
            summary.raw_rows_per_table[table] = len(rows)

        if pkg.extra_raw_docs:
            _raw_insert_many(session, pkg.tenant_id, batch_id, list(pkg.extra_raw_docs))

        effective_coverage = list(pkg.coverage)
        if not effective_coverage and "returns" in pkg.tables:
            cov_dates = sorted(
                {
                    str(r["business_date"])[:10]
                    for tbl_k in ("sales_orders", "returns")
                    for r in pkg.tables.get(tbl_k, [])
                    if r.get("business_date")
                }
            )
            for bd in cov_dates:
                effective_coverage.append(
                    {
                        "domain": "returns",
                        "business_date": bd,
                        "status": "complete",
                        "reason": "标准包已包含退货表",
                    }
                )

        for cov in effective_coverage:
            session.execute(
                text(
                    "INSERT INTO sync_batch_coverage"
                    " (tenant_id, batch_id, domain, business_date, status, reason)"
                    " VALUES (:t, :b, :d, CAST(:bd AS date), :st, :rsn)"
                ),
                {
                    "t": pkg.tenant_id,
                    "b": batch_id,
                    "d": str(cov["domain"]),
                    "bd": str(cov["business_date"])[:10],
                    "st": str(cov["status"]),
                    "rsn": str(cov.get("reason") or ""),
                },
            )

        _map_to_std(
            session,
            pkg,
            batch_id,
            summary,
            quarantine_unresolved=quarantine_unresolved,
            fallback_catalog=fallback_catalog,
        )

        # 按 batch_id 对标准表实测 COUNT(*)，彻底废弃 raw - pending 倒推
        measured = measure_batch_db_rows(
            session, pkg.tenant_id, batch_id, tables=set(pkg.tables)
        )
        summary.db_rows_per_table = dict(measured)
        for tbl, cnt in measured.items():
            summary.rows_per_table[tbl] = cnt

        pending_by_table, pending_reasons = measure_batch_pending_quarantine(
            session, pkg.tenant_id, batch_id
        )
        summary.pending_quarantined_rows = sum(pending_by_table.values())
        summary.pending_quarantine_reasons = pending_reasons
        summary.pending_quarantined_rows_per_table = pending_by_table
    return summary


def _customer_id(
    session: Session,
    tenant: str,
    name: str,
    cache: dict[str, int],
    *,
    allow_missing: bool = False,
) -> int | None:
    if name not in cache:
        cid = session.execute(
            text("SELECT customer_id FROM std_customers WHERE tenant_id = :t AND name = :n"),
            {"t": tenant, "n": name},
        ).scalar()
        if cid is None:
            if allow_missing:
                return None
            raise ImportRejected(f"单据引用了包内不存在的客户: {name}")
        cache[name] = int(cid)
    return cache[name]


def _resolve_customer_for_doc(
    session: Session,
    tenant: str,
    source_system: str,
    name: str,
    cache: dict[str, int],
) -> int | None:
    cid = _customer_id(session, tenant, name, cache, allow_missing=True)
    if cid is not None:
        return cid
    # 尝试通过已确认的公司级客户别名或 std_customers.aliases 解析
    hits = session.execute(
        text(
            "SELECT DISTINCT v.customer_id FROM v_canonical_customers v"
            " WHERE v.tenant_id = :t"
            "   AND (:n = ANY(v.aliases)"
            "        OR EXISTS ("
            "            SELECT 1 FROM ont_entity_aliases a"
            "            WHERE a.tenant_id = :t AND a.entity_type = 'customer'"
            "              AND a.scope = 'company' AND a.status = 'confirmed'"
            "              AND a.alias_text = :n"
            "              AND (a.entity_key = v.natural_key OR a.entity_key = v.canonical_key)"
            "        ))"
            " LIMIT 2"
        ),
        {"t": tenant, "n": name},
    ).scalars().all()
    if len(hits) == 1:
        cache[name] = int(hits[0])
        return int(hits[0])
    _ = source_system
    return None


def _product_id(
    session: Session,
    tenant: str,
    sku: str,
    cache: dict[str, int],
    *,
    allow_missing: bool = False,
) -> int | None:
    if sku not in cache:
        pid = session.execute(
            text("SELECT product_id FROM std_products WHERE tenant_id = :t AND sku = :s"),
            {"t": tenant, "s": sku},
        ).scalar()
        if pid is None:
            if allow_missing:
                return None
            raise ImportRejected(f"单据引用了包内不存在的商品: {sku}")
        cache[sku] = int(pid)
    return cache[sku]


def _quarantine_row(
    session: Session,
    *,
    tenant_id: str,
    batch_id: int,
    source_system: str,
    table_name: str,
    natural_doc_key: str,
    row_index: int,
    reason_code: str,
    reason_detail: str,
    raw_payload: dict[str, Any],
    affected_amount_cents: int | None,
    summary: ImportSummary | None,
) -> None:
    qid = session.execute(
        text(
            "INSERT INTO ingest_quarantine_rows"
            " (tenant_id, batch_id, source_system, table_name, natural_doc_key, row_index,"
            "  reason_code, reason_detail, raw_payload, affected_amount_cents, status)"
            " VALUES (:t, :b, :src, :tbl, :ndk, :idx, :rc, :rd,"
            "         CAST(:rp AS jsonb), :amt, 'pending')"
            " ON CONFLICT (tenant_id, batch_id, table_name, row_index) DO NOTHING"
            " RETURNING quarantine_id"
        ),
        {
            "t": tenant_id,
            "b": batch_id,
            "src": source_system,
            "tbl": table_name,
            "ndk": natural_doc_key,
            "idx": row_index,
            "rc": reason_code,
            "rd": reason_detail,
            "rp": json.dumps(raw_payload, ensure_ascii=False),
            "amt": affected_amount_cents,
        },
    ).scalar()
    if qid is not None and summary is not None:
        summary.quarantined_rows += 1
        summary.quarantine_reasons[reason_code] = summary.quarantine_reasons.get(reason_code, 0) + 1
        summary.quarantined_rows_per_table[table_name] = (
            summary.quarantined_rows_per_table.get(table_name, 0) + 1
        )


def _upsert_customer_record(
    session: Session,
    tenant: str,
    source_system: str,
    r: dict[str, Any],
    batch_seen_ext_codes: set[str] | None = None,
) -> None:
    ext = (str(r.get("external_code") or "")).strip()
    name = str(r["name"]).strip()
    explicit_kq = str(r.get("key_quality") or "").strip()
    _, key_quality = customer_natural_key(source_system, ext, name)
    if explicit_kq == "name_fallback":
        key_quality = "name_fallback"
    if ext and key_quality == "external_code" and batch_seen_ext_codes is not None:
        if ext in batch_seen_ext_codes:
            # 同批内多个客户共用同一 external_code（如合成测试或未规范编码），按名称回退建档
            key_quality = "name_fallback"
        else:
            batch_seen_ext_codes.add(ext)
    if ext and key_quality == "external_code":
        existing = session.execute(
            text(
                "SELECT customer_id, name, aliases FROM std_customers"
                " WHERE tenant_id = :t AND source_system = :src"
                "   AND external_code = :ec AND key_quality = 'external_code'"
            ),
            {"t": tenant, "src": source_system, "ec": ext},
        ).first()
        if existing is not None:
            cid, old_name, old_aliases = (
                int(existing[0]),
                str(existing[1]),
                list(existing[2] or []),
            )
            if old_name != name:
                name_taken = session.execute(
                    text(
                        "SELECT 1 FROM std_customers"
                        " WHERE tenant_id = :t AND name = :n AND customer_id <> :cid LIMIT 1"
                    ),
                    {"t": tenant, "n": name, "cid": cid},
                ).first()
                if name_taken is not None:
                    # 目标名称已被另一客户占用（跨月更名/同店多码），追加别名防唯一键冲突
                    if name not in old_aliases:
                        old_aliases.append(name)
                        session.execute(
                            text(
                                "UPDATE std_customers SET aliases = :al WHERE customer_id = :cid"
                            ),
                            {"al": old_aliases, "cid": cid},
                        )
                else:
                    if old_name not in old_aliases:
                        old_aliases.append(old_name)
                    session.execute(
                        text(
                            "UPDATE std_customers"
                            " SET name = :n, aliases = :al, key_quality = 'external_code'"
                            " WHERE customer_id = :cid"
                        ),
                        {"n": name, "al": old_aliases, "cid": cid},
                    )
            return
    session.execute(
        text(
            "INSERT INTO std_customers"
            " (tenant_id, source_system, external_code, name, customer_role, aliases,"
            "  has_cooler, has_freezer, payment_term_days, key_quality)"
            " VALUES (:t, :src, :ec, :n, :r, :al, :hc, :hf, :pt, :kq)"
            " ON CONFLICT (tenant_id, name) DO NOTHING"
        ),
        {
            "t": tenant,
            "src": source_system,
            "ec": ext or None,
            "n": name,
            "r": r["customer_role"],
            "al": list(r.get("aliases") or []),
            "hc": r.get("has_cooler"),
            "hf": r.get("has_freezer"),
            "pt": r.get("payment_term_days"),
            "kq": key_quality,
        },
    )


def _upsert_sales_order_header(
    session: Session,
    tenant: str,
    source_system: str,
    batch_id: int,
    r: dict[str, Any],
    billing_customer_id: int,
    delivery_store_id: int | None,
) -> tuple[int, bool]:
    hdr_amt = (
        parse_cents(r["header_order_amount"], "header_order_amount")
        if r.get("header_order_amount") not in (None, "")
        else None
    )
    hdr_src = str(r["header_amount_source"]) if r.get("header_amount_source") else None
    order_status = str(r.get("order_status") or "confirmed")
    oid = session.execute(
        text(
            "INSERT INTO std_sales_orders"
            " (tenant_id, source_system, doc_no, business_date, posted_at,"
            "  billing_customer_id, delivery_store_id, is_reversal, batch_id, route_name,"
            "  header_order_amount_cents, header_amount_source, order_status)"
            " VALUES (:t, :src, :dn, :bd, CAST(:pa AS timestamptz), :bc, :ds, :rev, :b, :route,"
            "         :hoa, :hasrc, :ost)"
            " ON CONFLICT (tenant_id, doc_no) DO NOTHING"
            " RETURNING order_id"
        ),
        {
            "t": tenant,
            "src": source_system,
            "dn": r["doc_no"],
            "bd": r["business_date"],
            "pa": r.get("posted_at") or f"{r['business_date']}T18:00:00+08:00",
            "bc": billing_customer_id,
            "route": r.get("route_name"),
            "ds": delivery_store_id,
            "rev": bool(r.get("is_reversal", False)),
            "b": batch_id,
            "hoa": hdr_amt,
            "hasrc": hdr_src,
            "ost": order_status,
        },
    ).scalar()
    if oid is not None:
        return int(oid), False
    existing_row = session.execute(
        text(
            "SELECT order_id, header_order_amount_cents, order_status"
            " FROM std_sales_orders WHERE tenant_id = :t AND doc_no = :d"
        ),
        {"t": tenant, "d": r["doc_no"]},
    ).first()
    if existing_row is None:
        raise RuntimeError(f"订单回查失败: {r['doc_no']}")
    existing_oid = int(existing_row[0])
    if existing_row[1] is None and hdr_amt is not None:
        session.execute(
            text(
                "UPDATE std_sales_orders"
                " SET header_order_amount_cents = :hoa,"
                "     header_amount_source = COALESCE(header_amount_source, :hasrc),"
                "     corrected_at = now()"
                " WHERE order_id = :oid"
            ),
            {"hoa": hdr_amt, "hasrc": hdr_src, "oid": existing_oid},
        )
    return existing_oid, True


_SALES_LINE_INSERT_STMT = text(
    "INSERT INTO std_sales_order_lines"
    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
    "  trade_unit_price_cents, base_unit, base_qty, ordered_base_qty, unit_cost_cents,"
    "  is_free_gift, gift_promo_id, batch_expiry_date, source_line_no, line_key_kind)"
    " VALUES (:t, :o, :p, :tu, :tq, :tp, :bu, :bq, :obq, :cost,"
    "         :gift, :gp, :exp, :sln, :lkk)"
)


def _sales_order_line_params(
    tenant: str, order_id: int, product_id: int, r: dict[str, Any]
) -> dict[str, Any]:
    ord_qty = (
        parse_qty(r["ordered_base_qty"], "ordered_base_qty")
        if r.get("ordered_base_qty") not in (None, "")
        else None
    )
    return {
        "t": tenant,
        "o": order_id,
        "p": product_id,
        "tu": r["trade_unit"],
        "tq": parse_qty(r["trade_qty"], "trade_qty"),
        "tp": parse_cents(r["trade_unit_price"], "trade_unit_price"),
        "bu": r["base_unit"],
        "bq": parse_qty(r["base_qty"], "base_qty"),
        "obq": ord_qty,
        "cost": (
            parse_cents(r["unit_cost"], "unit_cost") if r.get("unit_cost") is not None else None
        ),
        "gift": bool(r.get("is_free_gift", False)),
        "gp": r.get("gift_promo_id"),
        "exp": r.get("batch_expiry_date") or None,
        "sln": r.get("line_no"),
        "lkk": r.get("line_key_kind") or "explicit",
    }


def _insert_sales_order_line(
    session: Session,
    tenant: str,
    order_id: int,
    product_id: int,
    r: dict[str, Any],
    *,
    mark_header_corrected: bool = False,
) -> None:
    session.execute(
        _SALES_LINE_INSERT_STMT,
        _sales_order_line_params(tenant, order_id, product_id, r),
    )
    if mark_header_corrected:
        session.execute(
            text(
                "UPDATE std_sales_orders"
                " SET corrected_at = now(),"
                "     order_status = CASE WHEN order_status = 'header_only'"
                "                         THEN 'confirmed' ELSE order_status END"
                " WHERE order_id = :o"
            ),
            {"o": order_id},
        )


def _upsert_return_header(
    session: Session,
    tenant: str,
    source_system: str,
    batch_id: int,
    r: dict[str, Any],
    customer_id: int,
) -> tuple[int, bool]:
    hdr_amt = (
        parse_cents(r["header_return_amount"], "header_return_amount")
        if r.get("header_return_amount") not in (None, "")
        else None
    )
    hdr_src = str(r["header_amount_source"]) if r.get("header_amount_source") else None
    ret_status = str(r.get("return_status") or "confirmed")
    rid = session.execute(
        text(
            "INSERT INTO std_returns"
            " (tenant_id, source_system, doc_no, business_date, posted_at,"
            "  customer_id, batch_id, is_reversal,"
            "  header_return_amount_cents, header_amount_source, return_status)"
            " VALUES (:t, :src, :dn, :bd, CAST(:pa AS timestamptz), :c, :b, :rev,"
            "         :hra, :hasrc, :rst)"
            " ON CONFLICT (tenant_id, doc_no) DO NOTHING"
            " RETURNING return_id"
        ),
        {
            "t": tenant,
            "src": source_system,
            "dn": r["doc_no"],
            "bd": r["business_date"],
            "pa": r.get("posted_at") or f"{r['business_date']}T18:00:00+08:00",
            "c": customer_id,
            "b": batch_id,
            "rev": bool(r.get("is_reversal", False)),
            "hra": hdr_amt,
            "hasrc": hdr_src,
            "rst": ret_status,
        },
    ).scalar()
    if rid is not None:
        return int(rid), False
    existing_row = session.execute(
        text(
            "SELECT return_id, header_return_amount_cents, return_status"
            " FROM std_returns WHERE tenant_id = :t AND doc_no = :d"
        ),
        {"t": tenant, "d": r["doc_no"]},
    ).first()
    if existing_row is None:
        raise RuntimeError(f"退货单回查失败: {r['doc_no']}")
    existing_rid = int(existing_row[0])
    if (existing_row[1] is None and hdr_amt is not None) or (
        str(existing_row[2]) == "pending" and ret_status == "confirmed"
    ):
        session.execute(
            text(
                "UPDATE std_returns"
                " SET header_return_amount_cents = COALESCE(header_return_amount_cents, :hra),"
                "     header_amount_source = COALESCE(header_amount_source, :hasrc),"
                "     return_status = CASE WHEN return_status = 'pending' AND :rst = 'confirmed'"
                "                          THEN 'confirmed' ELSE return_status END,"
                "     corrected_at = now()"
                " WHERE return_id = :rid"
            ),
            {"hra": hdr_amt, "hasrc": hdr_src, "rst": ret_status, "rid": existing_rid},
        )
    return existing_rid, True


def _insert_return_line(
    session: Session,
    tenant: str,
    return_id: int,
    product_id: int,
    r: dict[str, Any],
    *,
    quarantine_on_ambiguous: bool = False,
    mark_header_corrected: bool = False,
) -> bool:
    gift = r.get("is_free_gift")
    source_order_id = None
    source_line_id = None
    if r.get("order_doc_no"):
        if r.get("order_line_no"):
            src = session.execute(
                text(
                    "SELECT o.order_id, l.line_id, l.is_free_gift FROM std_sales_orders o"
                    " JOIN std_sales_order_lines l ON l.order_id = o.order_id"
                    " WHERE o.tenant_id = :t AND o.doc_no = :od AND l.product_id = :p"
                    "   AND l.source_line_no = :oln"
                ),
                {
                    "t": tenant,
                    "od": r["order_doc_no"],
                    "p": product_id,
                    "oln": str(r["order_line_no"]),
                },
            ).all()
        else:
            src = session.execute(
                text(
                    "SELECT o.order_id, l.line_id, l.is_free_gift FROM std_sales_orders o"
                    " JOIN std_sales_order_lines l ON l.order_id = o.order_id"
                    " WHERE o.tenant_id = :t AND o.doc_no = :od AND l.product_id = :p"
                    "   AND (CAST(:q AS numeric) IS NULL OR l.trade_qty = CAST(:q AS numeric))"
                ),
                {
                    "t": tenant,
                    "od": r["order_doc_no"],
                    "p": product_id,
                    "q": str(r["line_trade_qty"]) if r.get("line_trade_qty") else None,
                },
            ).all()
        if len(src) > 1:
            if quarantine_on_ambiguous:
                return False
            raise ImportRejected(f"退货 {r['doc_no']} 的原销售行不唯一，请核对原单行号")
        if src:
            src_line = src[0]
            if gift is None:
                gift = src_line[2]
            source_order_id, source_line_id = int(src_line[0]), int(src_line[1])
    recv_qty = (
        parse_qty(r["received_base_qty"], "received_base_qty")
        if r.get("received_base_qty") not in (None, "")
        else None
    )
    session.execute(
        text(
            "INSERT INTO std_return_lines"
            " (tenant_id, return_id, product_id, trade_unit, trade_qty,"
            "  trade_unit_price_cents, base_unit, base_qty, received_base_qty,"
            "  source_order_id, source_line_id, is_free_gift, source_line_no, line_key_kind)"
            " VALUES (:t, :rid, :p, :tu, :tq, :tp, :bu, :bq, :rbq, :so, :sl, :gift, :sln, :lkk)"
        ),
        {
            "t": tenant,
            "rid": return_id,
            "p": product_id,
            "tu": r["trade_unit"],
            "tq": parse_qty(r["trade_qty"], "trade_qty"),
            "tp": parse_cents(r["trade_unit_price"], "trade_unit_price"),
            "bu": r["base_unit"],
            "bq": parse_qty(r["base_qty"], "base_qty"),
            "rbq": recv_qty,
            "so": source_order_id,
            "sl": source_line_id,
            "gift": bool(gift),
            "sln": r.get("line_no"),
            "lkk": r.get("line_key_kind") or "explicit",
        },
    )
    if mark_header_corrected:
        session.execute(
            text("UPDATE std_returns SET corrected_at = now() WHERE return_id = :r"),
            {"r": return_id},
        )
    return True


def _upsert_delivery_header(
    session: Session,
    tenant: str,
    source_system: str,
    batch_id: int,
    r: dict[str, Any],
    warehouse_id: int | None,
) -> tuple[int, bool]:
    so_id = None
    if r.get("sales_order_doc"):
        so_id = session.execute(
            text("SELECT order_id FROM std_sales_orders WHERE tenant_id = :t AND doc_no = :dn"),
            {"t": tenant, "dn": str(r["sales_order_doc"])},
        ).scalar()
    did = session.execute(
        text(
            "INSERT INTO std_deliveries"
            " (tenant_id, source_system, doc_no, business_date, posted_at, sales_order_id,"
            "  warehouse_id, batch_id, is_reversal)"
            " VALUES (:t, :src, :dn, :bd, CAST(:pa AS timestamptz), :so, :w, :b, :rev)"
            " ON CONFLICT (tenant_id, doc_no) DO NOTHING"
            " RETURNING delivery_id"
        ),
        {
            "t": tenant,
            "src": source_system,
            "dn": r["doc_no"],
            "bd": r["business_date"],
            "pa": r.get("posted_at") or f"{r['business_date']}T18:00:00+08:00",
            "so": so_id,
            "w": warehouse_id,
            "b": batch_id,
            "rev": bool(r.get("is_reversal", False)),
        },
    ).scalar()
    if did is not None:
        return int(did), False
    existing_did = session.execute(
        text("SELECT delivery_id FROM std_deliveries WHERE tenant_id = :t AND doc_no = :d"),
        {"t": tenant, "d": r["doc_no"]},
    ).scalar()
    if existing_did is None:
        raise RuntimeError(f"出库单回查失败: {r['doc_no']}")
    return int(existing_did), True


def _insert_delivery_line(
    session: Session,
    tenant: str,
    delivery_id: int,
    product_id: int,
    r: dict[str, Any],
) -> None:
    source_line_id: int | None = None
    if r.get("order_doc_no"):
        if r.get("order_line_no"):
            hits = session.scalars(
                text(
                    "SELECT l.line_id FROM std_sales_order_lines l"
                    " JOIN std_sales_orders o ON o.order_id = l.order_id"
                    " WHERE o.tenant_id = :t AND o.doc_no = :od"
                    "   AND l.product_id = :p AND l.source_line_no = :oln"
                    " LIMIT 2"
                ),
                {
                    "t": tenant,
                    "od": r["order_doc_no"],
                    "p": product_id,
                    "oln": str(r["order_line_no"]),
                },
            ).all()
            if len(hits) == 1:
                source_line_id = int(hits[0])
        elif r.get("line_trade_qty"):
            hits = session.scalars(
                text(
                    "SELECT l.line_id FROM std_sales_order_lines l"
                    " JOIN std_sales_orders o ON o.order_id = l.order_id"
                    " WHERE o.tenant_id = :t AND o.doc_no = :od"
                    "   AND l.product_id = :p AND l.trade_qty = :q"
                    " LIMIT 2"
                ),
                {
                    "t": tenant,
                    "od": r["order_doc_no"],
                    "p": product_id,
                    "q": parse_qty(r["line_trade_qty"], "line_trade_qty"),
                },
            ).all()
            if len(hits) == 1:
                source_line_id = int(hits[0])
        else:
            hits = session.scalars(
                text(
                    "SELECT l.line_id FROM std_sales_order_lines l"
                    " JOIN std_sales_orders o ON o.order_id = l.order_id"
                    " WHERE o.tenant_id = :t AND o.doc_no = :od AND l.product_id = :p"
                    " LIMIT 2"
                ),
                {"t": tenant, "od": r["order_doc_no"], "p": product_id},
            ).all()
            if len(hits) == 1:
                source_line_id = int(hits[0])
    session.execute(
        text(
            "INSERT INTO std_delivery_lines"
            " (tenant_id, delivery_id, product_id, base_qty, source_line_id,"
            "  signed_base_qty, source_line_no, line_key_kind)"
            " VALUES (:t, :d, :p, :q, :sl, :signed, :sln, :lkk)"
        ),
        {
            "t": tenant,
            "d": delivery_id,
            "p": product_id,
            "q": parse_qty(r["base_qty"], "base_qty"),
            "sl": source_line_id,
            "signed": r.get("signed_base_qty"),
            "sln": r.get("line_no"),
            "lkk": r.get("line_key_kind") or "explicit",
        },
    )


def _line_amount_cents(r: dict[str, Any]) -> int | None:
    if r.get("trade_qty") is None or r.get("trade_unit_price") is None:
        return None
    qty = parse_qty(r["trade_qty"], "trade_qty")
    price = parse_cents(r["trade_unit_price"], "trade_unit_price")
    return int((qty * price).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _assign_ordinal_if_missing(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ordinals: dict[str, int] = {}
    out: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        dn = str(item.get("doc_no", ""))
        if not item.get("line_no"):
            ordinals[dn] = ordinals.get(dn, 0) + 1
            item["line_no"] = str(ordinals[dn])
            item.setdefault("line_key_kind", "file_ordinal")
        else:
            item.setdefault("line_key_kind", "explicit")
        out.append(item)
    return out


def _check_existing_empty_header(
    session: Session,
    tenant: str,
    *,
    header_table: str,
    id_col: str,
    line_table: str,
    doc_id: int,
    has_incoming_lines: bool,
) -> int | None:
    """若已存在单据头无任何明细且本批带明细，返回原 batch_id 以便无损补录；否则返回 None。"""
    if not has_incoming_lines:
        return None
    line_cnt = int(
        session.scalar(
            text(f"SELECT COUNT(*) FROM {line_table} WHERE tenant_id = :t AND {id_col} = :id"),
            {"t": tenant, "id": doc_id},
        )
        or 0
    )
    if line_cnt > 0:
        return None
    prior_batch = session.scalar(
        text(f"SELECT batch_id FROM {header_table} WHERE tenant_id = :t AND {id_col} = :id"),
        {"t": tenant, "id": doc_id},
    )
    return int(prior_batch) if prior_batch is not None else 0


def _record_header_repair(
    session: Session,
    tenant: str,
    batch_id: int,
    summary: ImportSummary | None,
    *,
    header_table: str,
    id_col: str,
    repaired: dict[str, dict[str, Any]],
) -> None:
    """对空明细单头补录明细后，更新 corrected_at 并在 raw_documents 留存批纠错记录。"""
    for dn, info in repaired.items():
        lines = info["lines"]
        if not lines:
            continue
        if header_table == "std_sales_orders":
            session.execute(
                text(
                    "UPDATE std_sales_orders"
                    " SET corrected_at = now(),"
                    "     order_status = CASE WHEN order_status = 'header_only'"
                    "                         THEN 'confirmed' ELSE order_status END"
                    " WHERE tenant_id = :t AND order_id = :hid"
                ),
                {"t": tenant, "hid": info["header_id"]},
            )
        else:
            session.execute(
                text(
                    f"UPDATE {header_table} SET corrected_at = now()"
                    f" WHERE tenant_id = :t AND {id_col} = :hid"
                ),
                {"t": tenant, "hid": info["header_id"]},
            )
        payload = {
            "doc_no": dn,
            "header_table": header_table,
            "prior_batch_id": info["prior_batch_id"],
            "correction_batch_id": batch_id,
            "repaired_line_count": len(lines),
            "repaired_lines": lines,
        }
        _raw_insert(session, tenant, batch_id, "batch_correction", payload)
        if summary is not None:
            summary.repaired_docs.append(payload)
            summary.backfill_diffs.append(
                f"{header_table}/{dn} 空单头补录 {len(lines)} 行明细"
                f"（原批次 {info['prior_batch_id']} -> 纠正批次 {batch_id}）"
            )


def _map_to_std(
    session: Session,
    pkg: StandardPackage,
    batch_id: int,
    summary: ImportSummary | None = None,
    *,
    quarantine_unresolved: bool = False,
    fallback_catalog: dict[str, dict[str, Pack]] | None = None,
) -> None:
    """标准包 -> std_* 映射。"""
    t = pkg.tenant_id
    src = pkg.source_system or "default"
    cust_cache: dict[str, int] = {}
    prod_cache: dict[str, int] = {}

    def _record_skip(tbl: str) -> None:
        if summary is not None:
            summary.skipped_existing_rows_per_table[tbl] = (
                summary.skipped_existing_rows_per_table.get(tbl, 0) + 1
            )

    def _record_non_reconciled(tbl: str, inserted: bool) -> None:
        if summary is None:
            return
        if inserted:
            summary.rows_per_table[tbl] = summary.rows_per_table.get(tbl, 0) + 1
        else:
            _record_skip(tbl)

    batch_seen_ext_codes: set[str] = set()
    for r in pkg.tables.get("customers", []):
        _upsert_customer_record(session, t, src, r, batch_seen_ext_codes)
    if "customers" in pkg.tables and summary is not None:
        summary.rows_per_table["customers"] = len(pkg.tables["customers"])

    for r in pkg.tables.get("products", []):
        was_inserted_p = session.execute(
            text(
                "INSERT INTO std_products"
                " (tenant_id, sku, name, base_category, channel_scope, attr_tags, unit_cost_cents)"
                " VALUES (:t, :sku, :n, :bc, :cs, :tags, :cost)"
                " ON CONFLICT (tenant_id, sku) DO UPDATE"
                " SET unit_cost_cents = EXCLUDED.unit_cost_cents"
                " WHERE EXCLUDED.unit_cost_cents IS NOT NULL"
                "   AND std_products.unit_cost_cents IS DISTINCT FROM EXCLUDED.unit_cost_cents"
                " RETURNING (xmax = 0) AS inserted"
            ),
            {
                "t": t,
                "sku": r["sku"],
                "n": r["name"],
                "bc": r["base_category"],
                "cs": r.get("channel_scope", "ALL"),
                "tags": list(r.get("attr_tags") or []),
                "cost": (
                    parse_cents(r["unit_cost"], "unit_cost")
                    if r.get("unit_cost") is not None
                    else None
                ),
            },
        ).scalar()
        _record_non_reconciled("products", bool(was_inserted_p))
    for r in pkg.tables.get("warehouses", []):
        wt = str(r["warehouse_type"])
        is_sell = False if wt in ("damaged", "virtual") else bool(r.get("is_sellable", True))
        res_w = session.execute(
            text(
                "INSERT INTO std_warehouses"
                " (tenant_id, source_system, name, warehouse_type, is_sellable)"
                " VALUES (:t, :src, :n, :wt, :s)"
                " ON CONFLICT (tenant_id, name) DO UPDATE"
                " SET warehouse_type = EXCLUDED.warehouse_type,"
                "     is_sellable = EXCLUDED.is_sellable"
                " WHERE std_warehouses.warehouse_type = 'main'"
                "   AND EXCLUDED.warehouse_type IN ('damaged', 'virtual')"
            ),
            {
                "t": t,
                "src": src,
                "n": r["name"],
                "wt": wt,
                "s": is_sell,
            },
        )
        _record_non_reconciled("warehouses", int(getattr(res_w, "rowcount", 0) or 0) > 0)
    for r in pkg.tables.get("assignments", []):
        cid = _customer_id(session, t, r["customer_name"], cust_cache)
        if cid is None:
            raise ImportRejected(f"业务员归属引用了不存在的客户: {r['customer_name']}")
        rep_uid = str(r["rep_user_id"]).strip()
        pl_id = str(r.get("product_line_id") or "ALL").strip() or "ALL"
        raw_src = r.get("assignment_source")
        assign_src = (
            str(raw_src).strip()
            if raw_src is not None and str(raw_src).strip()
            else "legacy_unknown"
        )
        if assign_src not in ("erp_master", "legacy_unknown"):
            raise ImportRejected(
                f"ERP 导入不允许写入非主档归属来源: {assign_src!r}"
            )
        existing_row = session.execute(
            text(
                "SELECT assignment_id, assignment_source FROM std_assignments"
                " WHERE tenant_id = :t AND customer_id = :c"
                "   AND product_line_id = :pl AND rep_user_id = :rep"
                "   AND valid_to IS NULL"
                " ORDER BY assignment_id DESC LIMIT 1"
            ),
            {"t": t, "c": cid, "pl": pl_id, "rep": rep_uid},
        ).first()
        if existing_row is not None:
            # 存量 legacy_unknown 在收到带主档证明的 erp_master 重导时原地自愈升级（零重复行）
            if str(existing_row[1]) == "legacy_unknown" and assign_src == "erp_master":
                session.execute(
                    text(
                        "UPDATE std_assignments"
                        " SET assignment_source = 'erp_master', import_batch_id = :bid"
                        " WHERE assignment_id = :aid AND tenant_id = :t"
                    ),
                    {"bid": batch_id, "aid": int(existing_row[0]), "t": t},
                )
                _record_non_reconciled("assignments", True)
            else:
                _record_non_reconciled("assignments", False)
            continue
        session.execute(
            text(
                "INSERT INTO std_assignments"
                " (tenant_id, customer_id, product_line_id, rep_user_id,"
                "  valid_from, valid_to, assignment_source, import_batch_id)"
                " VALUES (:t, :c, :pl, :rep, CAST(:vf AS date), CAST(:vt AS date), :asrc, :bid)"
            ),
            {
                "t": t,
                "c": cid,
                "pl": pl_id,
                "rep": rep_uid,
                "vf": str(r["valid_from"])[:10],
                "vt": str(r["valid_to"])[:10] if r.get("valid_to") else None,
                "asrc": assign_src,
                "bid": batch_id if assign_src == "erp_master" else None,
            },
        )
        _record_non_reconciled("assignments", True)

    order_ids: dict[str, int] = {}
    order_dates: dict[str, str] = {}
    skipped_docs: set[str] = set()
    quarantined_orders: set[str] = set()
    repaired_orders: dict[str, dict[str, Any]] = {}
    incoming_order_line_docs = {
        str(x.get("doc_no", "")) for x in pkg.tables.get("sales_order_lines", [])
    }

    for idx, r in enumerate(pkg.tables.get("sales_orders", [])):
        dn = str(r["doc_no"])
        if quarantine_unresolved:
            bc = _resolve_customer_for_doc(session, t, src, r["customer_name"], cust_cache)
            ds = (
                _resolve_customer_for_doc(session, t, src, r["delivery_store_name"], cust_cache)
                if r.get("delivery_store_name")
                else None
            )
            missing_ds = bool(r.get("delivery_store_name")) and ds is None
            if bc is None or missing_ds:
                quarantined_orders.add(dn)
                _quarantine_row(
                    session,
                    tenant_id=t,
                    batch_id=batch_id,
                    source_system=src,
                    table_name="sales_orders",
                    natural_doc_key=doc_key("sales_order", src, dn),
                    row_index=idx,
                    reason_code="UNKNOWN_CUSTOMER",
                    reason_detail=f"订单 {dn} 客户未建档: {r['customer_name']}",
                    raw_payload=r,
                    affected_amount_cents=None,
                    summary=summary,
                )
                continue
        else:
            bc = _customer_id(session, t, r["customer_name"], cust_cache)
            ds = (
                _customer_id(session, t, r["delivery_store_name"], cust_cache)
                if r.get("delivery_store_name")
                else None
            )
        if bc is None:
            raise ImportRejected(f"订单 {dn} 缺少有效客户 ID")
        oid, skipped = _upsert_sales_order_header(session, t, src, batch_id, r, bc, ds)
        salesman_ref = str(r.get("salesman_ref") or r.get("salesman_name") or "").strip()
        creator_ref = str(r.get("creator_ref") or r.get("creator_name") or "").strip()
        if salesman_ref or creator_ref:
            session.execute(
                text(
                    "INSERT INTO std_sales_order_actors"
                    " (tenant_id, order_id, salesman_ref, creator_ref,"
                    "  source_system, import_batch_id, updated_at)"
                    " VALUES (:t, :oid, :sref, :cref, :src, :bid, now())"
                    " ON CONFLICT (tenant_id, order_id) DO UPDATE"
                    " SET salesman_ref = CASE WHEN EXCLUDED.salesman_ref <> ''"
                    "                         THEN EXCLUDED.salesman_ref"
                    "                         ELSE std_sales_order_actors.salesman_ref END,"
                    "     creator_ref = CASE WHEN EXCLUDED.creator_ref <> ''"
                    "                        THEN EXCLUDED.creator_ref"
                    "                        ELSE std_sales_order_actors.creator_ref END,"
                    "     import_batch_id = COALESCE(EXCLUDED.import_batch_id,"
                    "                                std_sales_order_actors.import_batch_id),"
                    "     updated_at = now()"
                ),
                {
                    "t": t,
                    "oid": oid,
                    "sref": salesman_ref,
                    "cref": creator_ref,
                    "src": src,
                    "bid": batch_id,
                },
            )
        if summary is not None:
            summary.posted_at_total += 1
            if not r.get("posted_at"):
                summary.posted_at_defaulted += 1
        if skipped:
            _record_skip("sales_orders")
            prior_bid = _check_existing_empty_header(
                session,
                t,
                header_table="std_sales_orders",
                id_col="order_id",
                line_table="std_sales_order_lines",
                doc_id=oid,
                has_incoming_lines=(dn in incoming_order_line_docs),
            )
            if prior_bid is not None:
                repaired_orders[dn] = {"header_id": oid, "prior_batch_id": prior_bid, "lines": []}
            else:
                skipped_docs.add(dn)
        order_ids[dn] = oid
        order_dates[dn] = str(r["business_date"])[:10]

    pending_sol_batch: list[dict[str, Any]] = []
    for idx, r in enumerate(_assign_ordinal_if_missing(pkg.tables.get("sales_order_lines", []))):
        dn = str(r["doc_no"])
        if dn in quarantined_orders:
            _quarantine_row(
                session,
                tenant_id=t,
                batch_id=batch_id,
                source_system=src,
                table_name="sales_order_lines",
                natural_doc_key=doc_key("sales_order", src, dn),
                row_index=idx,
                reason_code="UNKNOWN_CUSTOMER",
                reason_detail=f"订单 {dn} 头表因未知客户挂起",
                raw_payload=r,
                affected_amount_cents=_line_amount_cents(r),
                summary=summary,
            )
            continue
        oid_opt = order_ids.get(dn)
        bdate = order_dates.get(dn)
        if oid_opt is None:
            hdr = session.execute(
                text(
                    "SELECT order_id, business_date FROM std_sales_orders"
                    " WHERE tenant_id = :t AND doc_no = :dn"
                ),
                {"t": t, "dn": dn},
            ).first()
            if hdr is None:
                raise ImportRejected(f"销售行引用了未导入的订单: {dn}")
            oid_opt, bdate = int(hdr[0]), str(hdr[1])[:10]
        if bdate is None:
            raise ImportRejected(f"销售行订单 {dn} 缺少业务日期")

        if dn in skipped_docs:
            _record_skip("sales_order_lines")
            if r.get("ordered_base_qty") not in (None, ""):
                obq_val = parse_qty(r["ordered_base_qty"], "ordered_base_qty")
                target_sku = str(r["sku"])
                if quarantine_unresolved or fallback_catalog is not None:
                    pack_res = resolve_line_sku_and_pack(
                        session,
                        t,
                        source_system=src,
                        source_sku=str(r.get("source_sku") or r["sku"]),
                        trade_unit=str(r.get("trade_unit") or ""),
                        base_unit=str(r.get("base_unit") or ""),
                        trade_qty=parse_qty(r["trade_qty"], "trade_qty"),
                        base_qty=parse_qty(r["base_qty"], "base_qty"),
                        business_date=bdate,
                        fallback_catalog=fallback_catalog,
                    )
                    if pack_res.resolved and pack_res.canonical_sku is not None:
                        target_sku = pack_res.canonical_sku
                pid_opt = _product_id(session, t, target_sku, prod_cache, allow_missing=True)
                if pid_opt is not None:
                    matched = session.execute(
                        text(
                            "SELECT line_id, ordered_base_qty FROM std_sales_order_lines"
                            " WHERE tenant_id = :t AND order_id = :o AND product_id = :p"
                            "   AND (CAST(:sln AS text) IS NULL"
                            "        OR source_line_no = CAST(:sln AS text))"
                            " LIMIT 2"
                        ),
                        {"t": t, "o": oid_opt, "p": pid_opt, "sln": r.get("line_no")},
                    ).all()
                    if len(matched) != 1:
                        matched = session.execute(
                            text(
                                "SELECT line_id, ordered_base_qty FROM std_sales_order_lines"
                                " WHERE tenant_id = :t AND order_id = :o AND product_id = :p"
                                "   AND trade_qty = :tq AND base_qty = :bq"
                                " LIMIT 2"
                            ),
                            {
                                "t": t,
                                "o": oid_opt,
                                "p": pid_opt,
                                "tq": parse_qty(r["trade_qty"], "trade_qty"),
                                "bq": parse_qty(r["base_qty"], "base_qty"),
                            },
                        ).all()
                    if len(matched) == 1 and matched[0][1] is None:
                        lid_hit = int(matched[0][0])
                        session.execute(
                            text(
                                "UPDATE std_sales_order_lines"
                                " SET ordered_base_qty = :obq"
                                " WHERE line_id = :lid AND ordered_base_qty IS NULL"
                            ),
                            {"obq": obq_val, "lid": lid_hit},
                        )
                        repaired_orders.setdefault(
                            dn,
                            {
                                "header_id": oid_opt,
                                "prior_batch_id": session.scalar(
                                    text(
                                        "SELECT batch_id FROM std_sales_orders WHERE order_id = :o"
                                    ),
                                    {"o": oid_opt},
                                )
                                or 0,
                                "lines": [],
                            },
                        )["lines"].append(
                            {
                                "line_no": r.get("line_no"),
                                "sku": target_sku,
                                "ordered_base_qty": str(obq_val),
                            }
                        )
            continue

        if quarantine_unresolved or fallback_catalog is not None:
            pack_res = resolve_line_sku_and_pack(
                session,
                t,
                source_system=src,
                source_sku=str(r.get("source_sku") or r["sku"]),
                trade_unit=str(r.get("trade_unit") or ""),
                base_unit=str(r.get("base_unit") or ""),
                trade_qty=parse_qty(r["trade_qty"], "trade_qty"),
                base_qty=parse_qty(r["base_qty"], "base_qty"),
                business_date=bdate,
                fallback_catalog=fallback_catalog,
            )
            if not pack_res.resolved or pack_res.canonical_sku is None:
                if quarantine_unresolved:
                    _quarantine_row(
                        session,
                        tenant_id=t,
                        batch_id=batch_id,
                        source_system=src,
                        table_name="sales_order_lines",
                        natural_doc_key=doc_key("sales_order", src, dn),
                        row_index=idx,
                        reason_code=pack_res.reason_code or "UNCONFIRMED_SKU",
                        reason_detail=pack_res.reason_detail,
                        raw_payload=r,
                        affected_amount_cents=_line_amount_cents(r),
                        summary=summary,
                    )
                    continue
                raise ImportRejected(pack_res.reason_detail)
            resolved_sku = pack_res.canonical_sku
        else:
            resolved_sku = str(r["sku"])

        pid = _product_id(
            session, t, resolved_sku, prod_cache, allow_missing=quarantine_unresolved
        )
        if pid is None:
            _quarantine_row(
                session,
                tenant_id=t,
                batch_id=batch_id,
                source_system=src,
                table_name="sales_order_lines",
                natural_doc_key=doc_key("sales_order", src, dn),
                row_index=idx,
                reason_code="UNCONFIRMED_SKU",
                reason_detail=f"商品 {resolved_sku} 尚未在本地商品档建档",
                raw_payload=r,
                affected_amount_cents=_line_amount_cents(r),
                summary=summary,
            )
            continue
        pending_sol_batch.append(_sales_order_line_params(t, oid_opt, pid, r))
        if len(pending_sol_batch) >= _BULK_CHUNK_SIZE:
            session.execute(_SALES_LINE_INSERT_STMT, pending_sol_batch)
            pending_sol_batch.clear()
        if dn in repaired_orders:
            repaired_orders[dn]["lines"].append(
                {"line_no": r.get("line_no"), "sku": resolved_sku, "base_qty": str(r["base_qty"])}
            )
    if pending_sol_batch:
        session.execute(_SALES_LINE_INSERT_STMT, pending_sol_batch)
        pending_sol_batch.clear()
    _record_header_repair(
        session,
        t,
        batch_id,
        summary,
        header_table="std_sales_orders",
        id_col="order_id",
        repaired=repaired_orders,
    )

    skipped_returns: set[str] = set()
    quarantined_returns: set[str] = set()
    return_ids: dict[str, int] = {}
    return_dates: dict[str, str] = {}
    repaired_returns: dict[str, dict[str, Any]] = {}
    incoming_return_line_docs = {
        str(x.get("doc_no", "")) for x in pkg.tables.get("return_lines", [])
    }
    for idx, r in enumerate(pkg.tables.get("returns", [])):
        dn = str(r["doc_no"])
        if quarantine_unresolved:
            cid = _resolve_customer_for_doc(session, t, src, r["customer_name"], cust_cache)
            if cid is None:
                quarantined_returns.add(dn)
                _quarantine_row(
                    session,
                    tenant_id=t,
                    batch_id=batch_id,
                    source_system=src,
                    table_name="returns",
                    natural_doc_key=doc_key("return", src, dn),
                    row_index=idx,
                    reason_code="UNKNOWN_CUSTOMER",
                    reason_detail=f"退货单 {dn} 客户未建档: {r['customer_name']}",
                    raw_payload=r,
                    affected_amount_cents=None,
                    summary=summary,
                )
                continue
        else:
            cid = _customer_id(session, t, r["customer_name"], cust_cache)
        if cid is None:
            raise ImportRejected(f"退货单 {dn} 缺少有效客户 ID")
        rid, skipped = _upsert_return_header(session, t, src, batch_id, r, cid)
        if skipped:
            _record_skip("returns")
            prior_bid = _check_existing_empty_header(
                session,
                t,
                header_table="std_returns",
                id_col="return_id",
                line_table="std_return_lines",
                doc_id=rid,
                has_incoming_lines=(dn in incoming_return_line_docs),
            )
            if prior_bid is not None:
                repaired_returns[dn] = {"header_id": rid, "prior_batch_id": prior_bid, "lines": []}
            else:
                skipped_returns.add(dn)
        return_ids[dn] = rid
        return_dates[dn] = str(r["business_date"])[:10]

    for dn, rid, bd in session.execute(
        text("SELECT doc_no, return_id, business_date FROM std_returns WHERE tenant_id = :t"),
        {"t": t},
    ).all():
        return_ids.setdefault(str(dn), int(rid))
        return_dates.setdefault(str(dn), str(bd)[:10])

    for idx, r in enumerate(_assign_ordinal_if_missing(pkg.tables.get("return_lines", []))):
        dn = str(r["doc_no"])
        if dn in skipped_returns:
            _record_skip("return_lines")
            continue
        if dn in quarantined_returns:
            _quarantine_row(
                session,
                tenant_id=t,
                batch_id=batch_id,
                source_system=src,
                table_name="return_lines",
                natural_doc_key=doc_key("return", src, dn),
                row_index=idx,
                reason_code="UNKNOWN_CUSTOMER",
                reason_detail=f"退货单 {dn} 头表因未知客户挂起",
                raw_payload=r,
                affected_amount_cents=_line_amount_cents(r),
                summary=summary,
            )
            continue
        if dn not in return_ids:
            raise ImportRejected(f"退货行引用了未导入的退货单: {dn}")
        bdate = return_dates[dn]
        if quarantine_unresolved or fallback_catalog is not None:
            is_amt_only = str(r.get("refund_kind") or "") == "amount_only"
            pack_res = resolve_line_sku_and_pack(
                session,
                t,
                source_system=src,
                source_sku=str(r.get("source_sku") or r["sku"]),
                trade_unit=str(r.get("trade_unit") or ""),
                base_unit=str(r.get("base_unit") or ""),
                trade_qty=None if is_amt_only else parse_qty(r["trade_qty"], "trade_qty"),
                base_qty=None if is_amt_only else parse_qty(r["base_qty"], "base_qty"),
                business_date=bdate,
                fallback_catalog=fallback_catalog,
            )
            if not pack_res.resolved or pack_res.canonical_sku is None:
                if quarantine_unresolved:
                    _quarantine_row(
                        session,
                        tenant_id=t,
                        batch_id=batch_id,
                        source_system=src,
                        table_name="return_lines",
                        natural_doc_key=doc_key("return", src, dn),
                        row_index=idx,
                        reason_code=pack_res.reason_code or "UNCONFIRMED_SKU",
                        reason_detail=pack_res.reason_detail,
                        raw_payload=r,
                        affected_amount_cents=_line_amount_cents(r),
                        summary=summary,
                    )
                    continue
                raise ImportRejected(pack_res.reason_detail)
            resolved_sku = pack_res.canonical_sku
        else:
            resolved_sku = str(r["sku"])
        pid = _product_id(
            session, t, resolved_sku, prod_cache, allow_missing=quarantine_unresolved
        )
        if pid is None:
            _quarantine_row(
                session,
                tenant_id=t,
                batch_id=batch_id,
                source_system=src,
                table_name="return_lines",
                natural_doc_key=doc_key("return", src, dn),
                row_index=idx,
                reason_code="UNCONFIRMED_SKU",
                reason_detail=f"退货商品 {resolved_sku} 尚未建档",
                raw_payload=r,
                affected_amount_cents=_line_amount_cents(r),
                summary=summary,
            )
            continue
        ok = _insert_return_line(
            session,
            t,
            return_ids[dn],
            pid,
            r,
            quarantine_on_ambiguous=quarantine_unresolved,
        )
        if not ok:
            _quarantine_row(
                session,
                tenant_id=t,
                batch_id=batch_id,
                source_system=src,
                table_name="return_lines",
                natural_doc_key=doc_key("return", src, dn),
                row_index=idx,
                reason_code="AMBIGUOUS_SOURCE_LINE",
                reason_detail=f"退货 {dn} 匹配原销售行不唯一",
                raw_payload=r,
                affected_amount_cents=_line_amount_cents(r),
                summary=summary,
            )
        elif dn in repaired_returns:
            repaired_returns[dn]["lines"].append(
                {"line_no": r.get("line_no"), "sku": resolved_sku, "base_qty": str(r["base_qty"])}
            )
    _record_header_repair(
        session,
        t,
        batch_id,
        summary,
        header_table="std_returns",
        id_col="return_id",
        repaired=repaired_returns,
    )

    for r in pkg.tables.get("payments", []):
        cid = _customer_id(session, t, r["customer_name"], cust_cache)
        if cid is None:
            raise ImportRejected(f"收款单 {r['doc_no']} 缺少有效客户 ID")
        pay_id = session.execute(
            text(
                "INSERT INTO std_payments"
                " (tenant_id, source_system, doc_no, business_date, posted_at, customer_id,"
                "  amount_cents, batch_id)"
                " VALUES (:t, :src, :dn, :bd, CAST(:pa AS timestamptz), :c, :amt, :b)"
                " ON CONFLICT (tenant_id, doc_no) DO NOTHING"
                " RETURNING payment_id"
            ),
            {
                "t": t,
                "src": src,
                "dn": r["doc_no"],
                "bd": r["business_date"],
                "pa": r.get("posted_at") or f"{r['business_date']}T18:00:00+08:00",
                "c": cid,
                "amt": parse_cents(r["amount"], "amount"),
                "b": batch_id,
            },
        ).scalar()
        if pay_id is None:
            _record_skip("payments")
    payment_ids = {
        str(dn): int(pid)
        for dn, pid in session.execute(
            text("SELECT doc_no, payment_id FROM std_payments WHERE tenant_id = :t"), {"t": t}
        ).all()
    }
    order_doc_ids = {
        str(dn): int(oid)
        for dn, oid in session.execute(
            text("SELECT doc_no, order_id FROM std_sales_orders WHERE tenant_id = :t"),
            {"t": t},
        ).all()
    }
    for r in pkg.tables.get("payment_allocations", []):
        if str(r["order_doc_no"]) not in order_doc_ids:
            raise ImportRejected(f"收款分摊引用了未导入的订单: {r['order_doc_no']}")
        session.execute(
            text(
                "INSERT INTO std_payment_allocations"
                " (tenant_id, payment_id, order_id, amount_cents)"
                " VALUES (:t, :p, :o, :amt)"
                " ON CONFLICT (payment_id, order_id) DO UPDATE"
                " SET amount_cents = EXCLUDED.amount_cents"
            ),
            {
                "t": t,
                "p": payment_ids[str(r["payment_doc_no"])],
                "o": order_doc_ids[str(r["order_doc_no"])],
                "amt": parse_cents(r["amount"], "amount"),
            },
        )

    delivery_ids: dict[str, int] = {}
    delivery_dates: dict[str, str] = {}
    skipped_deliveries: set[str] = set()
    repaired_deliveries: dict[str, dict[str, Any]] = {}
    incoming_delivery_line_docs = {
        str(x.get("doc_no", "")) for x in pkg.tables.get("delivery_lines", [])
    }
    wh_lookup = {
        str(n): int(w)
        for n, w in session.execute(
            text("SELECT name, warehouse_id FROM std_warehouses WHERE tenant_id = :t"),
            {"t": t},
        ).all()
    }
    for r in pkg.tables.get("deliveries", []):
        wname_raw = r.get("warehouse_name")
        wname = str(wname_raw).strip() if wname_raw not in (None, "") else ""
        wid: int | None = None
        if wname:
            if wname not in wh_lookup:
                raise ImportRejected(f"出库单引用了包内不存在的仓库: {wname}")
            wid = wh_lookup[wname]
        dn = str(r["doc_no"])
        did, skipped = _upsert_delivery_header(session, t, src, batch_id, r, wid)
        if skipped:
            _record_skip("deliveries")
            prior_bid = _check_existing_empty_header(
                session,
                t,
                header_table="std_deliveries",
                id_col="delivery_id",
                line_table="std_delivery_lines",
                doc_id=did,
                has_incoming_lines=(dn in incoming_delivery_line_docs),
            )
            if prior_bid is not None:
                repaired_deliveries[dn] = {
                    "header_id": did,
                    "prior_batch_id": prior_bid,
                    "lines": [],
                }
            else:
                skipped_deliveries.add(dn)
        delivery_ids[dn] = did
        delivery_dates[dn] = str(r["business_date"])[:10]

    for idx, r in enumerate(_assign_ordinal_if_missing(pkg.tables.get("delivery_lines", []))):
        dn = str(r["doc_no"])
        if dn in skipped_deliveries:
            _record_skip("delivery_lines")
            continue
        did_opt = delivery_ids.get(dn)
        bdate_opt = delivery_dates.get(dn)
        if did_opt is None:
            hdr = session.execute(
                text(
                    "SELECT delivery_id, business_date FROM std_deliveries"
                    " WHERE tenant_id = :t AND doc_no = :dn"
                ),
                {"t": t, "dn": dn},
            ).first()
            if hdr is None:
                raise ImportRejected(f"出库行引用了未导入的出库单: {dn}")
            did_opt, bdate_opt = int(hdr[0]), str(hdr[1])[:10]
        if bdate_opt is None:
            raise ImportRejected(f"出库行出库单 {dn} 缺少业务日期")

        if quarantine_unresolved or fallback_catalog is not None:
            pack_res = resolve_line_sku_and_pack(
                session,
                t,
                source_system=src,
                source_sku=str(r.get("source_sku") or r["sku"]),
                trade_unit=r.get("trade_unit"),
                base_unit=r.get("base_unit"),
                trade_qty=Decimal(str(r["line_trade_qty"])) if r.get("line_trade_qty") else None,
                base_qty=parse_qty(r["base_qty"], "base_qty"),
                business_date=bdate_opt,
                fallback_catalog=fallback_catalog,
            )
            if not pack_res.resolved or pack_res.canonical_sku is None:
                if quarantine_unresolved:
                    _quarantine_row(
                        session,
                        tenant_id=t,
                        batch_id=batch_id,
                        source_system=src,
                        table_name="delivery_lines",
                        natural_doc_key=doc_key("delivery", src, dn),
                        row_index=idx,
                        reason_code=pack_res.reason_code or "UNCONFIRMED_SKU",
                        reason_detail=pack_res.reason_detail,
                        raw_payload=r,
                        affected_amount_cents=None,
                        summary=summary,
                    )
                    continue
                raise ImportRejected(pack_res.reason_detail)
            resolved_sku = pack_res.canonical_sku
        else:
            resolved_sku = str(r["sku"])
        pid = _product_id(
            session, t, resolved_sku, prod_cache, allow_missing=quarantine_unresolved
        )
        if pid is None:
            _quarantine_row(
                session,
                tenant_id=t,
                batch_id=batch_id,
                source_system=src,
                table_name="delivery_lines",
                natural_doc_key=doc_key("delivery", src, dn),
                row_index=idx,
                reason_code="UNCONFIRMED_SKU",
                reason_detail=f"出库商品 {resolved_sku} 尚未建档",
                raw_payload=r,
                affected_amount_cents=None,
                summary=summary,
            )
            continue
        _insert_delivery_line(session, t, did_opt, pid, r)
        if dn in repaired_deliveries:
            repaired_deliveries[dn]["lines"].append(
                {"line_no": r.get("line_no"), "sku": resolved_sku, "base_qty": str(r["base_qty"])}
            )
    _record_header_repair(
        session,
        t,
        batch_id,
        summary,
        header_table="std_deliveries",
        id_col="delivery_id",
        repaired=repaired_deliveries,
    )

    wh_cache: dict[str, int] = {}

    def _warehouse_id(name: str) -> int:
        if name not in wh_cache:
            wid = session.execute(
                text("SELECT warehouse_id FROM std_warehouses WHERE tenant_id = :t AND name = :n"),
                {"t": t, "n": name},
            ).scalar()
            if wid is None:
                raise ImportRejected(f"快照引用了包内不存在的仓库: {name}")
            wh_cache[name] = int(wid)
        return wh_cache[name]

    for r in pkg.tables.get("inventory_snapshots", []):
        pid = _product_id(session, t, r["sku"], prod_cache)
        if pid is None:
            raise ImportRejected(f"库存快照引用了不存在的商品: {r['sku']}")
        av_raw = r.get("available")
        av_val: Decimal | None = (
            parse_qty(av_raw, "available") if av_raw not in (None, "") else None
        )
        was_inserted = session.execute(
            text(
                "INSERT INTO std_inventory_snapshots"
                " (tenant_id, snapshot_date, warehouse_id, product_id,"
                "  on_hand, allocated, available, expiry_date)"
                " VALUES (:t, :sd, :w, :p, :oh, :al, :av, :exp)"
                " ON CONFLICT (tenant_id, snapshot_date, warehouse_id, product_id)"
                " DO UPDATE SET on_hand = EXCLUDED.on_hand, allocated = EXCLUDED.allocated,"
                "               available = EXCLUDED.available,"
                "               expiry_date = COALESCE("
                "                   EXCLUDED.expiry_date, std_inventory_snapshots.expiry_date)"
                " RETURNING (xmax = 0) AS inserted"
            ),
            {
                "t": t,
                "sd": r["snapshot_date"],
                "w": _warehouse_id(r["warehouse_name"]),
                "p": pid,
                "oh": parse_qty(r["on_hand"], "on_hand"),
                "al": parse_qty(r["allocated"], "allocated")
                if r.get("allocated") not in (None, "")
                else Decimal(0),
                "av": av_val,
                "exp": r.get("expiry_date") or None,
            },
        ).scalar()
        if not was_inserted:
            _record_skip("inventory_snapshots")
    for r in pkg.tables.get("ar_snapshots", []):
        cid = _customer_id(session, t, r["customer_name"], cust_cache)
        if cid is None:
            raise ImportRejected(f"应收快照引用了不存在的客户: {r['customer_name']}")
        ar_inserted = session.execute(
            text(
                "INSERT INTO std_ar_snapshots"
                " (tenant_id, snapshot_date, customer_id, balance_cents)"
                " VALUES (:t, :sd, :c, :bal)"
                " ON CONFLICT (tenant_id, snapshot_date, customer_id)"
                " DO UPDATE SET balance_cents = EXCLUDED.balance_cents"
                " RETURNING (xmax = 0) AS inserted"
            ),
            {
                "t": t,
                "sd": r["snapshot_date"],
                "c": cid,
                "bal": parse_cents(r["balance"], "balance"),
            },
        ).scalar()
        if not ar_inserted:
            _record_skip("ar_snapshots")

    purchases: dict[str, int] = {}
    old_purchases: set[str] = set()
    repaired_purchases: dict[str, dict[str, Any]] = {}
    incoming_po_line_docs = {
        str(x.get("doc_no", "")) for x in pkg.tables.get("purchase_order_lines", [])
    }
    for r in pkg.tables.get("purchase_orders", []):
        raw_po_status = r.get("po_status")
        po_status = (
            str(raw_po_status).strip().lower()
            if raw_po_status not in (None, "")
            else "confirmed"
        )
        if po_status not in ("confirmed", "draft", "pending", "cancelled"):
            raise ImportRejected(f"采购单 {r.get('doc_no')} 非法 po_status: {raw_po_status!r}")
        po_id = session.scalar(
            text(
                f"INSERT INTO {PURCHASE_TABLES['purchase_orders']} "
                "(tenant_id,source_system,doc_no,business_date,posted_at,"
                "supplier_name,is_reversal,po_status,batch_id) "
                "VALUES (:t,:src,:doc_no,:business_date,:posted,:supplier_name,"
                ":rev,:po_status,:b) "
                "ON CONFLICT (tenant_id,doc_no) DO NOTHING RETURNING po_id"
            ),
            {
                **r,
                "t": t,
                "src": src,
                "b": batch_id,
                "posted": r.get("posted_at") or r["business_date"],
                "rev": r.get("is_reversal", False),
                "po_status": po_status,
            },
        )
        dn = str(r["doc_no"])
        if po_id is None:
            _record_skip("purchase_orders")
            existing_po_id = session.scalar(
                text(
                    f"SELECT po_id FROM {PURCHASE_TABLES['purchase_orders']}"
                    " WHERE tenant_id = :t AND doc_no = :dn"
                ),
                {"t": t, "dn": dn},
            )
            if existing_po_id is None:
                raise RuntimeError(f"采购单回查失败: {dn}")
            prior_bid = _check_existing_empty_header(
                session,
                t,
                header_table=PURCHASE_TABLES["purchase_orders"],
                id_col="po_id",
                line_table=PURCHASE_TABLES["purchase_order_lines"],
                doc_id=int(existing_po_id),
                has_incoming_lines=(dn in incoming_po_line_docs),
            )
            if prior_bid is not None:
                purchases[dn] = int(existing_po_id)
                repaired_purchases[dn] = {
                    "header_id": int(existing_po_id),
                    "prior_batch_id": prior_bid,
                    "lines": [],
                }
            else:
                old_purchases.add(dn)
        else:
            purchases[dn] = int(po_id)
    for r in _assign_ordinal_if_missing(pkg.tables.get("purchase_order_lines", [])):
        dn = str(r["doc_no"])
        if dn in old_purchases:
            _record_skip("purchase_order_lines")
            continue
        if dn not in purchases:
            raise ImportRejected(f"采购行 {dn} 需要同批采购单头")
        pid = _product_id(session, t, r["sku"], prod_cache)
        if pid is None:
            raise ImportRejected(f"采购行引用了不存在的商品: {r['sku']}")
        session.execute(
            text(
                f"INSERT INTO {PURCHASE_TABLES['purchase_order_lines']} "
                "(tenant_id,po_id,product_id,trade_unit,trade_qty,"
                "trade_unit_price_cents,base_unit,base_qty,source_line_no,line_key_kind) "
                "VALUES (:t,:po,:p,:trade_unit,:trade_qty,:price,:base_unit,:base_qty,:sln,:lkk)"
            ),
            {
                **r,
                "t": t,
                "po": purchases[dn],
                "p": pid,
                "price": parse_cents(r["trade_unit_price"]),
                "sln": r.get("line_no"),
                "lkk": r.get("line_key_kind") or "explicit",
            },
        )
        if dn in repaired_purchases:
            repaired_purchases[dn]["lines"].append(
                {"line_no": r.get("line_no"), "sku": r["sku"], "base_qty": str(r["base_qty"])}
            )
    _record_header_repair(
        session,
        t,
        batch_id,
        summary,
        header_table=PURCHASE_TABLES["purchase_orders"],
        id_col="po_id",
        repaired=repaired_purchases,
    )

    for key, table in FACT_TABLES.items():
        for r in pkg.tables.get(key, []):
            fields = {k: r[k] for k in REQUIRED_COLUMNS[key]}
            fields.update({k: r.get(k) for k in FACT_OPTIONAL.get(key, ())})
            if "amount" in fields:
                fields["amount_cents"] = parse_cents(fields.pop("amount"))
            if key == "fee_items" and fields.get("benefit_ref"):
                prior = session.execute(
                    text(
                        "SELECT amount_cents FROM std_fee_items"
                        " WHERE tenant_id=:t AND benefit_ref=:ref"
                    ),
                    {"t": t, "ref": fields["benefit_ref"]},
                ).scalar_one_or_none()
                if prior is not None and prior != fields["amount_cents"]:
                    raise ImportRejected(f"同笔返利 {fields['benefit_ref']} 金额有差异，需要核对")
            fields.update(
                tenant_id=t,
                source_system=src,
                batch_id=batch_id,
                posted_at=r.get("posted_at"),
            )
            columns = ", ".join(fields)
            binds = ", ".join(f":{k}" for k in fields)
            res_fact = session.execute(
                text(f"INSERT INTO {table} ({columns}) VALUES ({binds}) ON CONFLICT DO NOTHING"),
                fields,
            )
            if int(getattr(res_fact, "rowcount", 0) or 0) == 0:
                _record_skip(key)

    for r in pkg.tables.get("policies", []):
        res_pol = session.execute(
            text(
                "INSERT INTO std_policies (tenant_id,source_system,name,valid_from,valid_to) "
                "SELECT :t,:src,:name,CAST(:valid_from AS date),CAST(:valid_to AS date) "
                "WHERE NOT EXISTS (SELECT 1 FROM std_policies WHERE tenant_id=:t AND name=:name "
                "AND valid_from=CAST(:valid_from AS date) AND valid_to=CAST(:valid_to AS date))"
            ),
            {**r, "t": t, "src": src},
        )
        _record_non_reconciled("policies", int(getattr(res_pol, "rowcount", 0) or 0) > 0)
