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

import hashlib
import json
import logging
import math
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from sqlalchemy import TextClause, text
from sqlalchemy.orm import Session

from shangmao.ingest.customer_identity import (
    CustomerDirectory,
    _resolve_customer_for_doc,
    has_delivery_customer,
    normalize_code,
)
from shangmao.ingest.date_utils import (
    has_time_component,
    normalize_date_str,
    normalize_optional_date_str,
    normalize_posted_at_str,
)
from shangmao.ingest.redaction import sanitize_payload
from shangmao.ingest.snapshot_editions import InvalidSnapshot, SnapshotEditions
from shangmao.ingest.source_reader import Pack
from shangmao.ingest.standard_package import REQUIRED_COLUMNS, StandardPackage, validate_package
from shangmao.ontology.keys import customer_natural_key, doc_key
from shangmao.ontology.pack_resolver import resolve_line_sku_and_pack
from shangmao.reconcile.cost_evidence import LEGACY_ZHOUPU_BATCHES_SQL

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
_INVENTORY_MOVE_KINDS = frozenset(
    {
        "opening",
        "purchase_in",
        "purchase_return",
        "shipment",
        "sale_return",
        "transfer",
        "adjust",
    }
)

BACKFILL_WINDOW_DAYS = 30
_ANALYZE_BATCH_THRESHOLD = 50
_ANALYZE_STD_TABLES_SQL = (
    "ANALYZE raw_documents, std_sales_orders, std_sales_order_lines, std_products, std_customers, "
    "std_returns, std_return_lines, std_deliveries, std_delivery_lines, "
    "std_inventory_snapshots, std_ar_snapshots, std_ap_snapshots, std_payments, std_fee_items"
)
logger = logging.getLogger(__name__)


def _maybe_analyze_ingested_tables(session: Session, total_db_rows: int) -> None:
    """大批量导入完成后由表所有者连接刷新 PG 统计信息，避免冷库计划误选全表嵌套循环。"""
    if total_db_rows < _ANALYZE_BATCH_THRESHOLD:
        return
    try:
        is_owner = session.execute(
            text(
                "SELECT tableowner = current_user FROM pg_tables"
                " WHERE schemaname = 'public' AND tablename = 'std_sales_orders'"
            )
        ).scalar()
        if not is_owner:
            return
        with session.begin_nested():
            session.execute(text(_ANALYZE_STD_TABLES_SQL))
    except Exception as exc:  # pragma: no cover - 统计更新失败不阻断导入主流程
        logger.debug("跳过批量入库后 ANALYZE: %s", exc)


class ImportRejected(ValueError):
    """Fail-Closed：数据不可信，整包拒收。"""


_NUM_CLEAN = re.compile(r"[,\s]")
_SCI_CODE_RE = re.compile(r"^\d+(?:\.\d+)?[eE][+-]?\d+$")
_BACKFILL_LINE_TABLES = frozenset(
    {"sales_order_lines", "return_lines", "delivery_lines", "purchase_order_lines"}
)
_BOOL_TRUE_TOKENS = frozenset({"true", "1", "yes", "y", "t", "是"})
_BOOL_FALSE_TOKENS = frozenset({"false", "0", "no", "n", "f", "否"})
_WO58_STD_COLUMNS = frozenset(
    {
        "std_customers.erp_category_raw",
        "std_sales_order_lines.is_promo_line",
        "std_sales_order_lines.cost_state",
        "std_returns.return_kind",
        "std_return_lines.erp_cost_amount_cents",
    }
)


def _has_wo58_std_column(session: Session, qualified_name: str) -> bool:
    """历史迁移自愈合纵期间允许旧 schema 导入；每个会话只探测一次系统目录。"""
    if qualified_name not in _WO58_STD_COLUMNS:
        raise ValueError(f"未登记的可选标准列: {qualified_name}")
    cache_key = "_wo58_available_std_columns"
    available = session.info.get(cache_key)
    if available is None:
        available = frozenset(
            str(row[0])
            for row in session.execute(
                text(
                    "SELECT table_name || '.' || column_name"
                    " FROM information_schema.columns"
                    " WHERE table_schema = 'public'"
                    "   AND table_name IN"
                    "       ('std_customers', 'std_sales_order_lines',"
                    "        'std_returns', 'std_return_lines')"
                    "   AND column_name IN"
                    "       ('erp_category_raw', 'is_promo_line', 'cost_state',"
                    "        'return_kind', 'erp_cost_amount_cents')"
                )
            )
        )
        session.info[cache_key] = available
    return qualified_name in available


def _parse_bool(value: Any, field_name: str, *, default: bool = False) -> bool:
    """严格解析中文/英文布尔标记，禁用 Python bool('否')==True 陷阱（ING-07）。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float, Decimal)):
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            raise ImportRejected(f"{field_name} 出现 NaN/Infinity，整包拒收")
        if value == 1:
            return True
        if value == 0:
            return False
        raise ImportRejected(f"{field_name} 非法布尔数值: {value!r}")
    s = str(value).strip().lower()
    if not s:
        return default
    if s in _BOOL_TRUE_TOKENS:
        return True
    if s in _BOOL_FALSE_TOKENS:
        return False
    raise ImportRejected(f"{field_name} 无法识别为布尔值: {value!r}")


def _to_date_str(value: Any, field_name: str = "business_date") -> str:
    try:
        return normalize_date_str(value, field_name=field_name)
    except ValueError as exc:
        raise ImportRejected(str(exc)) from exc


def _to_optional_date_str(value: Any, field_name: str = "date") -> str | None:
    try:
        return normalize_optional_date_str(value, field_name=field_name)
    except ValueError as exc:
        raise ImportRejected(str(exc)) from exc


def _row_posted_at(row: Mapping[str, Any], bdate_norm: str) -> str:
    raw_pa = row.get("posted_at")
    if raw_pa in (None, ""):
        raw_bd = row.get("business_date")
        if raw_bd is not None and has_time_component(raw_bd):
            raw_pa = raw_bd
    try:
        return normalize_posted_at_str(raw_pa, bdate_norm)
    except ValueError as exc:
        raise ImportRejected(str(exc)) from exc


def _assert_line_qty_invariants(table_name: str, row: Mapping[str, Any]) -> None:
    if table_name not in {"sales_order_lines", "return_lines", "purchase_order_lines"}:
        return
    tq = parse_qty(row["trade_qty"], "trade_qty")
    bq = parse_qty(row["base_qty"], "base_qty")
    if (tq > 0 and bq < 0) or (tq < 0 and bq > 0):
        raise ImportRejected(
            f"{table_name} 单据 {row.get('doc_no')} trade_qty({tq}) 与 base_qty({bq}) 正负号相反"
        )
    if tq != 0 and bq == 0:
        tu = str(row.get("trade_unit") or "").strip()
        is_amt_only_unit = tu == "项" or tu.startswith(("整行(", "结算("))
        if table_name == "purchase_order_lines":
            raise ImportRejected(f"采购单据 {row.get('doc_no')} 缺少有效采购数量（base_qty=0）")
        if table_name == "return_lines" and (
            str(row.get("refund_kind") or "") == "amount_only" or is_amt_only_unit
        ):
            return
        if table_name == "sales_order_lines" and is_amt_only_unit and abs(tq) == Decimal("1"):
            return
        raise ImportRejected(
            f"{table_name} 单据 {row.get('doc_no')} trade_qty={tq} 非零但 base_qty=0，"
            "禁止零成本虚增毛利"
        )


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
    dec = _to_decimal(value, field_name, allow_percent=False)
    norm = dec.normalize()
    exp = norm.as_tuple().exponent
    if isinstance(exp, int) and exp < -6:
        raise ImportRejected(
            f"{field_name} 小数位超过数据库 NUMERIC(18,6) 上限 6 位: {value!r}，整包拒收"
        )
    if abs(dec) >= Decimal("1000000000000"):
        raise ImportRejected(
            f"{field_name} 数值超出数据库 NUMERIC(18,6) 上限: {value!r}，整包拒收"
        )
    return dec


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
    "ap_snapshots",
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
    updated_rows_per_table: dict[str, int] = field(default_factory=dict)
    db_rows_per_table: dict[str, int] = field(default_factory=dict)
    skipped_existing_rows_per_table: dict[str, int] = field(default_factory=dict)
    raw_rows_per_table: dict[str, int] = field(default_factory=dict)
    quarantined_rows_per_table: dict[str, int] = field(default_factory=dict)
    existing_batch_rows_per_table: dict[str, int] = field(default_factory=dict)
    backfill_diffs: list[str] = field(default_factory=list)
    applied_status_changes: list[str] = field(default_factory=list)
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
                "WITH cur_raw AS MATERIALIZED ("
                "    SELECT DISTINCT"
                "        CAST(payload->>'snapshot_date' AS date) AS snapshot_date,"
                "        payload->>'warehouse_name' AS warehouse_name,"
                "        payload->>'sku' AS sku"
                "    FROM raw_documents"
                "    WHERE tenant_id = :t AND batch_id = :b"
                "      AND doc_type = 'inventory_snapshots'"
                "),"
                "prev_raw AS MATERIALIZED ("
                "    SELECT DISTINCT"
                "        CAST(payload->>'snapshot_date' AS date) AS snapshot_date,"
                "        payload->>'warehouse_name' AS warehouse_name,"
                "        payload->>'sku' AS sku"
                "    FROM raw_documents"
                "    WHERE tenant_id = :t AND batch_id < :b"
                "      AND doc_type = 'inventory_snapshots'"
                ")"
                "SELECT COUNT(DISTINCT s.snapshot_id)"
                " FROM std_inventory_snapshots s"
                " JOIN std_warehouses w"
                "   ON w.warehouse_id = s.warehouse_id AND w.tenant_id = s.tenant_id"
                " JOIN std_products p"
                "   ON p.product_id = s.product_id AND p.tenant_id = s.tenant_id"
                " JOIN cur_raw r"
                "   ON s.snapshot_date = r.snapshot_date"
                "  AND w.name = r.warehouse_name"
                "  AND p.sku = r.sku"
                " LEFT JOIN prev_raw prev"
                "   ON prev.snapshot_date = r.snapshot_date"
                "  AND prev.warehouse_name = r.warehouse_name"
                "  AND prev.sku = r.sku"
                " WHERE s.tenant_id = :t"
                "   AND prev.sku IS NULL"
            )
        elif tbl == "ar_snapshots":
            sql = (
                "WITH cur_raw AS MATERIALIZED ("
                "    SELECT DISTINCT"
                "        CAST(payload->>'snapshot_date' AS date) AS snapshot_date,"
                "        payload->>'customer_name' AS customer_name,"
                "        NULLIF(btrim(payload->>'customer_code'), '') AS code,"
                "        payload->>'_package_source' AS src"
                "    FROM raw_documents"
                "    WHERE tenant_id = :t AND batch_id = :b"
                "      AND doc_type = 'ar_snapshots'"
                "),"
                "prev_raw AS MATERIALIZED ("
                "    SELECT DISTINCT"
                "        CAST(payload->>'snapshot_date' AS date) AS snapshot_date,"
                "        payload->>'customer_name' AS customer_name,"
                "        NULLIF(btrim(payload->>'customer_code'), '') AS code,"
                "        payload->>'_package_source' AS src"
                "    FROM raw_documents"
                "    WHERE tenant_id = :t AND batch_id < :b"
                "      AND doc_type = 'ar_snapshots'"
                ")"
                "SELECT COUNT(DISTINCT s.snapshot_id)"
                " FROM std_ar_snapshots s"
                " JOIN std_customers c"
                "   ON c.customer_id = s.customer_id AND c.tenant_id = s.tenant_id"
                " JOIN cur_raw r"
                "   ON s.snapshot_date = r.snapshot_date"
                "  AND ((r.code IS NOT NULL AND c.external_code = r.code"
                "        AND c.source_system = r.src AND c.key_quality='external_code')"
                "       OR (r.code IS NULL AND c.name = r.customer_name))"
                " LEFT JOIN prev_raw prev"
                "   ON prev.snapshot_date = r.snapshot_date"
                "  AND ((prev.code IS NOT NULL AND prev.code = c.external_code"
                "        AND prev.src = c.source_system)"
                "       OR (prev.code IS NULL AND prev.customer_name = c.name))"
                " WHERE s.tenant_id = :t"
                "   AND prev.customer_name IS NULL"
            )
        elif tbl == "ap_snapshots":
            sql = (
                "WITH cur_raw AS MATERIALIZED ("
                "    SELECT DISTINCT"
                "        CAST(payload->>'snapshot_date' AS date) AS snapshot_date,"
                "        COALESCE("
                "            NULLIF(btrim(payload->>'supplier_code'), ''),"
                "            btrim(payload->>'supplier_name')"
                "        ) AS raw_key,"
                "        btrim(payload->>'supplier_name') AS supplier_name"
                "    FROM raw_documents"
                "    WHERE tenant_id = :t AND batch_id = :b"
                "      AND doc_type = 'ap_snapshots'"
                "),"
                "prev_raw AS MATERIALIZED ("
                "    SELECT DISTINCT"
                "        CAST(payload->>'snapshot_date' AS date) AS snapshot_date,"
                "        COALESCE(NULLIF(btrim(payload->>'supplier_code'), ''), '') AS prev_code,"
                "        btrim(payload->>'supplier_name') AS supplier_name"
                "    FROM raw_documents"
                "    WHERE tenant_id = :t AND batch_id < :b"
                "      AND doc_type = 'ap_snapshots'"
                ")"
                "SELECT COUNT(DISTINCT s.snapshot_id)"
                " FROM std_ap_snapshots s"
                " JOIN cur_raw r"
                "   ON s.snapshot_date = r.snapshot_date"
                "  AND (s.supplier_code = r.raw_key OR s.supplier_name = r.supplier_name)"
                " WHERE s.tenant_id = :t"
                "   AND NOT EXISTS ("
                "       SELECT 1 FROM prev_raw prev"
                "       WHERE prev.snapshot_date = r.snapshot_date"
                "         AND (prev.prev_code = s.supplier_code"
                "              OR prev.supplier_name = r.supplier_name)"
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
    safe_row = sanitize_payload(row)
    session.execute(
        text(
            "INSERT INTO raw_documents (tenant_id, batch_id, doc_type, payload)"
            " VALUES (:t, :b, :dt, CAST(:p AS jsonb))"
        ),
        {"t": tenant, "b": batch_id, "dt": table, "p": json.dumps(safe_row, ensure_ascii=False)},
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
                "p": json.dumps(sanitize_payload(row), ensure_ascii=False),
            }
            for dt, row in items[start : start + _BULK_CHUNK_SIZE]
        ]
        session.execute(stmt, chunk)


def _detect_backfill_diffs(
    session: Session,
    tenant: str,
    table: str,
    rows: list[dict[str, Any]],
    key_field: str,
    *,
    applied_status_docs: set[tuple[str, str]] | None = None,
) -> list[str]:
    """回补窗口差异检测：同一 doc_no 在 30 天内再次导入且内容有变 -> 记录。

    按键集合分批下推到 PostgreSQL（ANY + DISTINCT ON），既避免大批量导入的 N+1 扫描，
    又避免将 30 天全量无关历史 payload 全部拉入 Python 内存。
    """
    diffs: list[str] = []
    incoming_keys = sorted({str(r.get(key_field, "")) for r in rows if str(r.get(key_field, ""))})
    if not incoming_keys:
        return diffs
    cutoff = datetime.now(UTC) - timedelta(days=BACKFILL_WINDOW_DAYS)
    latest_by_key: dict[str, dict[str, Any]] = {}
    chunk_size = 2000
    if table in _BACKFILL_LINE_TABLES and key_field == "doc_no":
        norm_rows = _assign_ordinal_if_missing(rows)
        stmt = text(
            "SELECT DISTINCT ON"
            "  (payload->>'doc_no', COALESCE(NULLIF(payload->>'line_no', ''), '1'))"
            "  payload->>'doc_no' AS dn,"
            "       COALESCE(NULLIF(payload->>'line_no', ''), '1') AS ln,"
            "       payload"
            " FROM raw_documents"
            " WHERE tenant_id = :t AND doc_type = :dt AND ingested_at >= :c"
            "   AND (payload->>'doc_no') IS NOT NULL"
            "   AND (payload->>'doc_no') = ANY(:keys)"
            " ORDER BY (payload->>'doc_no'),"
            "          COALESCE(NULLIF(payload->>'line_no', ''), '1'), id DESC"
        )
        latest_by_line: dict[tuple[str, str], dict[str, Any]] = {}
        for start in range(0, len(incoming_keys), chunk_size):
            chunk = incoming_keys[start : start + chunk_size]
            existing_rows = session.execute(
                stmt, {"t": tenant, "dt": table, "c": cutoff, "keys": chunk}
            ).all()
            for dn_val, ln_val, payload in existing_rows:
                if dn_val is not None and isinstance(payload, dict):
                    latest_by_line[(str(dn_val), str(ln_val or "1"))] = payload
        if not latest_by_line:
            return diffs
        for row in norm_rows:
            dn = str(row.get("doc_no", ""))
            ln = str(row.get("line_no") or "1")
            if not dn:
                continue
            # 舟谱文件位置随导出顺序变化，不能据此认定跨批更正。
            if "bundle_row" in row and row.get("line_key_kind") == "file_ordinal":
                continue
            existing = latest_by_line.get((dn, ln))
            if existing is not None:
                changed = [
                    k
                    for k, v in row.items()
                    if k not in ("line_key_kind", "bundle_row")
                    and not (
                        k == "line_no"
                        and row.get("line_key_kind") == "file_ordinal"
                        and "line_no" not in existing
                    )
                    and str(existing.get(k)) != str(v)
                ]
                if changed:
                    diffs.append(f"{table}/{dn}#{ln} 回补字段变化: {changed}")
        return diffs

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
            ignored_status_fields = (
                {"order_status", "return_status", "po_status"}
                if (applied_status_docs and (table, key) in applied_status_docs)
                else set()
            )
            changed = [
                k
                for k, v in row.items()
                if k not in ignored_status_fields and str(existing.get(k)) != str(v)
            ]
            if changed:
                diffs.append(f"{table}/{key} 回补字段变化: {changed}")
    return diffs


def _declared_coverage(
    pkg: StandardPackage, session: Session | None
) -> list[dict[str, Any]]:
    """保留逐日包，显式区间按 [period_start, period_end) 展开。空表不推断休市。"""
    if not any("period_start" in c or "period_end" in c for c in pkg.coverage):
        return list(pkg.coverage)
    from datetime import date
    from zoneinfo import ZoneInfo

    try:
        cutoff = datetime.fromisoformat(pkg.data_cutoff_at)
    except ValueError as exc:
        raise ImportRejected("区间 coverage 需要有效截数时间") from exc
    local = ZoneInfo("Asia/Shanghai")
    cutoff_day = (cutoff if cutoff.tzinfo is None else cutoff.astimezone(local)).date()
    result: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for c in pkg.coverage:
        domain, status = str(c.get("domain", "")), str(c.get("status", ""))
        if "period_start" not in c and "period_end" not in c:
            rows = [c]
        else:
            if "business_date" in c or domain not in ("sales_lines", "returns"):
                raise ImportRejected("区间 coverage 只能声明销售或退货域，且不可混入单日")
            start = date.fromisoformat(_to_date_str(c.get("period_start"), "coverage 起日"))
            end = date.fromisoformat(_to_date_str(c.get("period_end"), "coverage 止日"))
            reason = str(c.get("reason") or "").strip()
            if end <= start or end - timedelta(days=1) > cutoff_day or not reason:
                raise ImportRejected("coverage 区间须非空、不晚于截数日，并有来源依据")
            if status not in ("complete", "no_trade", "closed", "missing", "unknown"):
                raise ImportRejected("不支持的区间 coverage 状态")
            if status in ("no_trade", "closed"):
                table = "sales_orders" if domain == "sales_lines" else "returns"
                if any(
                    str(start) <= _to_date_str(r["business_date"]) < str(end)
                    for r in pkg.tables.get(table, [])
                ) or (session is not None and session.scalar(text(
                    f"SELECT 1 FROM std_{table} WHERE tenant_id=:t"
                    " AND business_date>=:ps AND business_date<:pe LIMIT 1"
                ), {"t": pkg.tenant_id, "ps": start, "pe": end})):
                    raise ImportRejected(f"{domain} 休市或无交易声明与已有单据冲突")
                reason = f"{status} {reason}"
                status = "complete"
            rows = [
                {"domain": domain, "business_date": str(start + timedelta(days=i)),
                 "status": status, "reason": reason}
                for i in range((end - start).days)
            ]
        for row in rows:
            key = domain, _to_date_str(row.get("business_date"), "coverage 日期")
            if key in seen:
                raise ImportRejected(f"同批 coverage 日期重叠 {key}")
            seen.add(key)
            result.append(row)
    return result


def precheck_package(
    pkg: StandardPackage,
    *,
    line_conflicts: list[dict[str, Any]] | None = None,
    session: Session | None = None,
) -> None:
    """导入与 --dry-run 共用的只读契约预检：校验必填列、同批重复单据头与数值合法性。"""
    validate_package(pkg)
    _declared_coverage(pkg, session)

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

    # 预解析数字、数量同号、布尔、日期及科学计数编码：任何一行不可信即整包拒收（先验后写）
    for tbl_name, rows_list in pkg.tables.items():
        for row in rows_list:
            for dkey in ("business_date", "snapshot_date", "valid_from"):
                if row.get(dkey) not in (None, ""):
                    _to_date_str(row[dkey], f"{tbl_name}.{dkey}")
            for odkey in ("expiry_date", "batch_expiry_date", "valid_to"):
                if row.get(odkey) not in (None, ""):
                    _to_optional_date_str(row[odkey], f"{tbl_name}.{odkey}")
            if row.get("posted_at") not in (None, ""):
                bd_ref = (
                    _to_date_str(row["business_date"], f"{tbl_name}.business_date")
                    if row.get("business_date") not in (None, "")
                    else "2000-01-01"
                )
                _row_posted_at(row, bd_ref)
            for bkey in (
                "is_reversal",
                "is_free_gift",
                "is_promo_line",
                "has_cooler",
                "has_freezer",
                "is_sellable",
            ):
                if bkey in row and row[bkey] is not None:
                    _parse_bool(row[bkey], f"{tbl_name}.{bkey}")
            for ckey in ("sku", "external_code", "barcode", "customer_code", "delivery_store_code"):
                raw_code = row.get(ckey)
                if raw_code not in (None, "") and _SCI_CODE_RE.match(str(raw_code).strip()):
                    raise ImportRejected(
                        f"{tbl_name}.{ckey} 禁止科学计数法编码（请先设为文本格式）: {raw_code!r}"
                    )

    for row in pkg.tables.get("sales_orders", []):
        if row.get("header_order_amount") not in (None, ""):
            parse_cents(row["header_order_amount"], "header_order_amount")
    for row in pkg.tables.get("returns", []):
        if row.get("header_return_amount") not in (None, ""):
            parse_cents(row["header_return_amount"], "header_return_amount")
        return_kind = str(row.get("return_kind") or "goods_return")
        if return_kind not in ("goods_return", "rebate_discount", "price_adjust"):
            raise ImportRejected(f"returns.return_kind 非法值: {return_kind!r}")
    for row in pkg.tables.get("products", []):
        if row.get("unit_cost") not in (None, ""):
            parse_cents(row["unit_cost"], "products.unit_cost")
    for row in pkg.tables.get("sales_order_lines", []):
        parse_cents(row["trade_unit_price"], "trade_unit_price")
        _assert_line_qty_invariants("sales_order_lines", row)
        if row.get("ordered_base_qty") not in (None, ""):
            parse_qty(row["ordered_base_qty"], "ordered_base_qty")
        uc_raw = row.get("unit_cost")
        ca_raw = row.get("cost_amount")
        uc_dec = (
            _to_decimal(uc_raw, "unit_cost", allow_percent=False)
            if uc_raw not in (None, "")
            else None
        )
        if uc_dec is not None and uc_dec < 0:
            raise ImportRejected("sales_order_lines.unit_cost 不得为负，整包拒收")
        ca_cents = parse_cents(ca_raw, "cost_amount") if ca_raw not in (None, "") else None
        if ca_cents is not None and ca_cents < 0:
            raise ImportRejected("sales_order_lines.cost_amount 不得为负，整包拒收")
        if uc_dec is not None and ca_cents is not None and uc_dec > 0 and ca_cents > 0:
            bq = parse_qty(row["base_qty"], "base_qty")
            if bq > 0:
                unit_x_qty = int(
                    (bq * uc_dec * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
                )
                if abs(unit_x_qty - ca_cents) > 1:
                    raise ImportRejected(
                        f"sales_order_lines({row.get('doc_no')}) "
                        "unit_cost 与 cost_amount 冲突，整包拒收"
                    )
    for row in pkg.tables.get("return_lines", []):
        parse_cents(row["trade_unit_price"], "trade_unit_price")
        _assert_line_qty_invariants("return_lines", row)
        if row.get("received_base_qty") not in (None, ""):
            parse_qty(row["received_base_qty"], "received_base_qty")
        if row.get("line_trade_qty") not in (None, ""):
            parse_qty(row["line_trade_qty"], "line_trade_qty")
    for row in pkg.tables.get("payments", []):
        parse_cents(row["amount"], "amount")
    for row in pkg.tables.get("payment_allocations", []):
        parse_cents(row["amount"], "payment_allocations.amount")
    for row in pkg.tables.get("delivery_lines", []):
        parse_qty(row["base_qty"], "base_qty")
        if row.get("signed_base_qty") not in (None, ""):
            parse_qty(row["signed_base_qty"], "delivery_lines.signed_base_qty")
    for row in pkg.tables.get("purchase_order_lines", []):
        parse_cents(row["trade_unit_price"], "trade_unit_price")
        _assert_line_qty_invariants("purchase_order_lines", row)
    for row in pkg.tables.get("inventory_snapshots", []):
        parse_qty(row["on_hand"], "on_hand")
        if row.get("allocated") not in (None, ""):
            parse_qty(row["allocated"], "allocated")
        if row.get("available") not in (None, ""):
            parse_qty(row["available"], "available")
        if row.get("book_value") not in (None, ""):
            parse_cents(row["book_value"], "inventory_snapshots.book_value")
        if row.get("unit_cost") not in (None, ""):
            parse_cents(row["unit_cost"], "inventory_snapshots.unit_cost")
        cs_val = row.get("cost_source")
        if cs_val not in (None, "") and str(cs_val) not in (
            "snapshot_total",
            "snapshot_unit",
            "lots_sum",
            "partial_lots_sum",
            "missing",
            "conflict",
        ):
            raise ImportRejected(f"inventory_snapshots.cost_source 非法值: {cs_val!r}")
    for row in pkg.tables.get("ar_snapshots", []):
        parse_cents(row["balance"], "ar_snapshots.balance")

    pkg_skus = {
        str(r.get("sku") or "").strip()
        for r in pkg.tables.get("products", [])
        if str(r.get("sku") or "").strip()
    }
    pkg_whs = {
        str(r.get("name") or "").strip()
        for r in pkg.tables.get("warehouses", [])
        if str(r.get("name") or "").strip()
    }
    pkg_sc_docs = {
        str(r.get("doc_no") or "").strip()
        for r in pkg.tables.get("stock_counts", [])
        if str(r.get("doc_no") or "").strip()
    }
    pkg_settle_docs = {
        str(r.get("doc_no") or "").strip()
        for r in pkg.tables.get("settlements", [])
        if str(r.get("doc_no") or "").strip()
    }
    db_skus: set[str] = set()
    db_whs: set[str] = set()
    db_sc_docs: set[str] = set()
    db_settle_docs: set[str] = set()
    if session is not None:
        t_chk = pkg.tenant_id
        if pkg.tables.get("inventory_moves") or pkg.tables.get("stock_count_lines"):
            db_skus = {
                str(x)
                for x in session.scalars(
                    text("SELECT sku FROM std_products WHERE tenant_id = :t"), {"t": t_chk}
                ).all()
                if x
            }
        if pkg.tables.get("inventory_moves"):
            db_whs = {
                str(x)
                for x in session.scalars(
                    text("SELECT name FROM std_warehouses WHERE tenant_id = :t"), {"t": t_chk}
                ).all()
                if x
            }
        if pkg.tables.get("stock_count_lines"):
            db_sc_docs = {
                str(x)
                for x in session.scalars(
                    text("SELECT doc_no FROM std_stock_counts WHERE tenant_id = :t"), {"t": t_chk}
                ).all()
                if x
            }
        if (
            pkg.tables.get("settlement_lines")
            or pkg.tables.get("fee_items")
            or pkg.tables.get("bank_receipts")
        ):
            db_settle_docs = {
                str(x)
                for x in session.scalars(
                    text("SELECT doc_no FROM std_settlements WHERE tenant_id = :t"), {"t": t_chk}
                ).all()
                if x
            }
    known_skus = pkg_skus | db_skus
    known_whs = pkg_whs | db_whs
    known_sc_docs = pkg_sc_docs | db_sc_docs
    known_settle_docs = pkg_settle_docs | db_settle_docs
    check_sku_fk = session is not None or bool(pkg_skus)
    check_wh_fk = session is not None or bool(pkg_whs)
    check_sc_fk = session is not None or bool(pkg_sc_docs)
    check_settle_fk = session is not None or bool(pkg_settle_docs)

    for row in pkg.tables.get("inventory_moves", []):
        move_kind = str(row.get("move_kind") or "").strip()
        if move_kind not in _INVENTORY_MOVE_KINDS:
            raise ImportRejected(f"inventory_moves.move_kind 非法值: {move_kind!r}")
        base_qty = parse_qty(row["base_qty"], "inventory_moves.base_qty")
        if base_qty < 0:
            raise ImportRejected("inventory_moves.base_qty 不得为负，整包拒收")
        mv_sku = str(row.get("sku") or "").strip()
        if not mv_sku or (check_sku_fk and mv_sku not in known_skus):
            raise ImportRejected(
                f"inventory_moves({row.get('doc_no')}) 引用未登记商品 sku={mv_sku!r}，整包拒收"
            )
        from_wh_raw = row.get("from_warehouse")
        to_wh_raw = row.get("to_warehouse")
        from_wh = (
            str(from_wh_raw).strip()
            if from_wh_raw is not None and str(from_wh_raw).strip()
            else None
        )
        to_wh = str(to_wh_raw).strip() if to_wh_raw is not None and str(to_wh_raw).strip() else None
        if check_wh_fk and from_wh is not None and from_wh not in known_whs:
            raise ImportRejected(
                f"inventory_moves({row.get('doc_no')}) 引用未登记出库仓 {from_wh!r}，整包拒收"
            )
        if check_wh_fk and to_wh is not None and to_wh not in known_whs:
            raise ImportRejected(
                f"inventory_moves({row.get('doc_no')}) 引用未登记入库仓 {to_wh!r}，整包拒收"
            )
        if move_kind in ("opening", "purchase_in", "sale_return"):
            warehouse_ok = from_wh is None and to_wh is not None
        elif move_kind in ("shipment", "purchase_return"):
            warehouse_ok = from_wh is not None and to_wh is None
        elif move_kind == "transfer":
            warehouse_ok = from_wh is not None and to_wh is not None and from_wh != to_wh
        else:
            warehouse_ok = (from_wh is None) != (to_wh is None)
        if not warehouse_ok:
            raise ImportRejected(
                f"inventory_moves({row.get('doc_no')}) move_kind={move_kind} "
                "仓向字段不合法，整包拒收"
            )
    seen_sc_pairs: set[tuple[str, str]] = set()
    for row in pkg.tables.get("stock_count_lines", []):
        counted_qty = parse_qty(row["counted_qty"], "stock_count_lines.counted_qty")
        if counted_qty < 0:
            raise ImportRejected("stock_count_lines.counted_qty 不得为负，整包拒收")
        sc_dn = str(row.get("doc_no") or "").strip()
        sc_sku = str(row.get("sku") or "").strip()
        if not sc_dn or (check_sc_fk and sc_dn not in known_sc_docs):
            raise ImportRejected(f"stock_count_lines 引用未登记盘点单号 doc_no={sc_dn!r}，整包拒收")
        if not sc_sku or (check_sku_fk and sc_sku not in known_skus):
            raise ImportRejected(
                f"stock_count_lines({sc_dn}) 引用未登记商品 sku={sc_sku!r}，整包拒收"
            )
        if (sc_dn, sc_sku) in seen_sc_pairs:
            raise ImportRejected(
                f"stock_count_lines 存在同批重复盘点行 ({sc_dn}, {sc_sku})，整包拒收"
            )
        seen_sc_pairs.add((sc_dn, sc_sku))
    for row in pkg.tables.get("settlement_lines", []):
        parse_cents(row["amount"], "settlement_lines.amount")
        st_dn = str(row.get("doc_no") or "").strip()
        if not st_dn or (check_settle_fk and st_dn not in known_settle_docs):
            raise ImportRejected(f"settlement_lines 引用未登记结算单号 doc_no={st_dn!r}，整包拒收")
    for row in pkg.tables.get("fee_items", []):
        parse_cents(row["amount"], "fee_items.amount")
        st_ref = str(row.get("settlement_doc_no") or "").strip()
        if check_settle_fk and st_ref and st_ref not in known_settle_docs:
            raise ImportRejected(
                f"fee_items({row.get('doc_no')}) 引用未登记结算单号 {st_ref!r}，整包拒收"
            )
    for row in pkg.tables.get("bank_receipts", []):
        parse_cents(row["amount"], "bank_receipts.amount")
        st_ref = str(row.get("settlement_doc_no") or "").strip()
        if check_settle_fk and st_ref and st_ref not in known_settle_docs:
            raise ImportRejected(
                f"bank_receipts({row.get('doc_no')}) 引用未登记结算单号 {st_ref!r}，整包拒收"
            )

    # 预检明细行重复（WO-42 42.4）：
    # 1) 带显式行号的明细表：同批同 (doc_no, line_no) 严禁重复；
    # 2) 无显式行号（缺 line_no 或 file_ordinal）：同批完全重复业务行 Fail-Closed 拒收。
    first_error = ""
    for line_tbl in (
        "sales_order_lines",
        "return_lines",
        "delivery_lines",
        "purchase_order_lines",
    ):
        explicit: Counter[tuple[Any, ...]] = Counter()
        unkeyed: Counter[tuple[Any, ...]] = Counter()
        positions: dict[tuple[Any, ...], list[int]] = {}
        for row in pkg.tables.get(line_tbl, []):
            dn = str(row.get("doc_no", "")).strip()
            lno = str(row.get("line_no", "")).strip()
            lkind = str(row.get("line_key_kind") or ("explicit" if lno else "file_ordinal"))
            if lno and lkind != "file_ordinal":
                fp: tuple[Any, ...] = (dn, lno)
                explicit[fp] += 1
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
                    fp = (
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
                unkeyed[fp] += 1
            if line_conflicts is not None and "bundle_row" in row:
                positions.setdefault(fp, []).append(row["bundle_row"])

        for reason, counts in (
            ("duplicate_source_line", explicit),
            ("missing_source_line", unkeyed),
        ):
            duplicates = {key: n for key, n in counts.items() if n > 1}
            if not duplicates:
                continue
            documents = len({key[0] for key in duplicates})
            rows = sum(duplicates.values())
            if reason == "duplicate_source_line":
                message = f"{line_tbl} 存在同批重复显式行号，请核对原单并重新导出。"
            else:
                message = (
                    f"{line_tbl} 存在无显式行号的完全重复行，涉及 {documents} 张单据、"
                    f"{len(duplicates)} 组、{rows} 行。本批未写入。"
                    "请核对原单，正常拆行须补充来源行号 line_no，确认重复导出后才可去重。"
                    "请勿将文件顺序当作来源行号。"
                )
            if line_conflicts is None:
                raise ImportRejected(message)
            # 取证模式收齐各表冲突再拒收，只保留计数和标准文件位置。
            line_conflicts.append(
                {
                    "table": line_tbl,
                    "reason": reason,
                    "documents": documents,
                    "rows": rows,
                    "groups": [positions.get(key, []) for key in duplicates],
                }
            )
            first_error = first_error or message
    if first_error:
        raise ImportRejected(first_error)


def _has_unapplied_confirmed_updates(
    session: Session,
    pkg: StandardPackage,
) -> bool:
    """检查同批重导是否携带与现有已确认单据不同的未落库更新（先验冻结再放行）。"""
    t = pkg.tenant_id
    hdr_map: dict[str, tuple[int, int | None, str, str]] = {}
    doc_nos = sorted(
        {
            str(r["doc_no"])
            for r in (
                list(pkg.tables.get("sales_orders", []))
                + list(pkg.tables.get("sales_order_lines", []))
            )
            if r.get("doc_no")
        }
    )
    if not doc_nos:
        return False
    for row in session.execute(
        text(
            "SELECT doc_no, order_id, header_order_amount_cents, order_status, business_date"
            " FROM std_sales_orders WHERE tenant_id = :t AND doc_no = ANY(:docs)"
        ),
        {"t": t, "docs": doc_nos},
    ).all():
        hdr_map[str(row[0])] = (
            int(row[1]),
            int(row[2]) if row[2] is not None else None,
            str(row[3]),
            str(row[4]),
        )

    for r in pkg.tables.get("sales_orders", []):
        dn = str(r["doc_no"])
        hit = hdr_map.get(dn)
        if hit is None:
            continue
        _oid, old_amt, old_st, old_bd = hit
        new_st = str(r.get("order_status") or "confirmed")
        if old_st == "pending_confirmation" and new_st == "confirmed":
            _assert_period_not_frozen(session, t, old_bd[:7], dn)
            return True
        if r.get("header_order_amount") not in (None, ""):
            new_amt = parse_cents(r["header_order_amount"], "header_order_amount")
            if old_amt != new_amt:
                _assert_period_not_frozen(session, t, old_bd[:7], dn)
                return True

    lines_by_doc: dict[str, list[dict[str, Any]]] = {}
    for lr in pkg.tables.get("sales_order_lines", []):
        lines_by_doc.setdefault(str(lr["doc_no"]), []).append(lr)
    if not lines_by_doc:
        return False

    prod_ids = {
        str(sku): int(pid)
        for sku, pid in session.execute(
            text("SELECT sku, product_id FROM std_products WHERE tenant_id = :t"),
            {"t": t},
        ).all()
    }
    has_promo_column = _has_wo58_std_column(session, "std_sales_order_lines.is_promo_line")
    has_cstate_column = _has_wo58_std_column(session, "std_sales_order_lines.cost_state")
    promo_select = ", is_promo_line" if has_promo_column else ", FALSE"
    cstate_select = ", cost_state" if has_cstate_column else ", NULL"
    for dn, rows_in_doc in lines_by_doc.items():
        hit = hdr_map.get(dn)
        if hit is None:
            continue
        oid, _old_amt, _old_st, old_bd = hit
        existing_lines = session.execute(
            text(
                "SELECT line_id, product_id, trade_unit, trade_qty,"
                "       trade_unit_price_cents, base_unit, base_qty,"
                "       unit_cost_cents, is_free_gift, batch_expiry_date,"
                "       source_line_no, line_key_kind, cost_amount_cents"
                + promo_select
                + cstate_select
                + " FROM std_sales_order_lines"
                + " WHERE tenant_id = :t AND order_id = :o ORDER BY line_id ASC"
            ),
            {"t": t, "o": oid},
        ).all()
        consumed: set[int] = set()
        for lr in rows_in_doc:
            pid = prod_ids.get(str(lr.get("sku") or ""))
            if pid is None:
                continue
            new_p = _sales_order_line_params(t, oid, pid, lr)
            unconsumed = [er for er in existing_lines if int(er[0]) not in consumed]
            lno_str = str(new_p["sln"] or "").strip()
            lkind_str = str(new_p["lkk"] or "explicit")
            matched = None
            if lno_str and lkind_str != "file_ordinal":
                matched = next(
                    (er for er in unconsumed if str(er[10] or "").strip() == lno_str),
                    None,
                )
            if pkg.exporter_name == "auto_fetch:zhoupu":
                if lkind_str == "file_ordinal":
                    hits = [
                        er
                        for er in unconsumed
                        if er[11] == "file_ordinal"
                        and int(er[1]) == pid
                        and str(er[2]) == new_p["tu"]
                        and Decimal(str(er[3])) == new_p["tq"]
                        and int(er[4]) == int(new_p["tp"])
                        and str(er[5]) == new_p["bu"]
                        and Decimal(str(er[6])) == new_p["bq"]
                        and bool(er[8]) == bool(new_p["gift"])
                    ]
                    matched = hits[0] if len(hits) == 1 else None
            elif matched is None:
                same_unit = [
                    er
                    for er in unconsumed
                    if int(er[1]) == pid and str(er[2]) == new_p["tu"] and str(er[5]) == new_p["bu"]
                ]
                if same_unit:
                    exact = next(
                        (
                            er
                            for er in same_unit
                            if Decimal(str(er[3])) == new_p["tq"]
                            and int(er[4]) == int(new_p["tp"])
                            and Decimal(str(er[6])) == new_p["bq"]
                        ),
                        None,
                    )
                    matched = exact or same_unit[0]
                else:
                    same_sku = [er for er in unconsumed if int(er[1]) == pid]
                    if len(same_sku) == 1:
                        matched = same_sku[0]
            if matched is None:
                _assert_period_not_frozen(session, t, old_bd[:7], dn)
                return True
            consumed.add(int(matched[0]))
            db_exp = matched[9].isoformat() if matched[9] is not None else None
            db_cost = int(matched[7]) if matched[7] is not None else None
            db_camt = int(matched[12]) if matched[12] is not None else None
            same_core = (
                int(matched[1]) == pid
                and str(matched[2]) == new_p["tu"]
                and Decimal(str(matched[3])) == new_p["tq"]
                and int(matched[4]) == int(new_p["tp"])
                and str(matched[5]) == new_p["bu"]
                and Decimal(str(matched[6])) == new_p["bq"]
                and db_cost == new_p["cost"]
                and db_camt == new_p["camt"]
                and bool(matched[8]) == bool(new_p["gift"])
                and db_exp == new_p["exp"]
                and (not has_promo_column or bool(matched[13]) == bool(new_p["promo"]))
                and (not has_cstate_column or matched[14] == new_p["cstate"])
            )
            if not same_core:
                _assert_period_not_frozen(session, t, old_bd[:7], dn)
                return True
    return False


def _mapped_quantity_replay(session: Session, pkg: StandardPackage) -> StandardPackage:
    """旧映射重导仅新增订货量时，沿用原批来源，不因映射换名创建第二套客户。

    限定为没有单头编码的老映射。移除新增列后必须逐表与同一批的原始摘要完全相等，
    且每行新增量均有原 demandNum 佐证。普通跨来源同码、增单或改价均不满足。
    """
    lines = pkg.tables.get("sales_order_lines", [])
    if pkg.exporter_name != "mapped-files" or not lines or pkg.extra_raw_docs:
        return pkg
    if any(
        row.get("customer_code") or row.get("delivery_store_code")
        for table in pkg.tables.values() for row in table
    ) or any(
        not row.get("demandNum") or row.get("ordered_base_qty") != row["demandNum"]
        for row in lines
    ):
        return pkg
    prior_lines = [{k: v for k, v in r.items() if k != "ordered_base_qty"} for r in lines]
    payload = {
        "tables": {**pkg.tables, "sales_order_lines": prior_lines},
        "coverage": pkg.coverage,
        "extra_raw_docs": [],
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    sources = session.execute(
        text("""
            SELECT o.source_system, count(*) FROM sync_batches b
            JOIN std_sales_orders o USING (tenant_id, batch_id)
            WHERE b.tenant_id=:t AND b.exporter_name='mapped-files' AND b.batch_hash=:h
              AND o.order_status='confirmed'
            GROUP BY o.source_system
        """),
        {"t": pkg.tenant_id, "h": digest},
    ).all()
    if len(sources) == 1 and sources[0][1] == len(pkg.tables.get("sales_orders", [])):
        return replace(pkg, source_system=sources[0][0])
    return pkg


def _legacy_assignment_replay(session: Session, pkg: StandardPackage) -> StandardPackage:
    """0028 过渡库的无来源主档重导。仅在原归属和编码共同唯一时沿用旧来源。"""
    customers = pkg.tables.get("customers", [])
    assignments = pkg.tables.get("assignments", [])
    if (
        (pkg.source_system or "default") != "default"
        or not assignments
        or not customers
        or any(rows for k, rows in pkg.tables.items() if k not in {"customers", "assignments"})
        or not session.scalar(text("SELECT has_table_privilege('alembic_version','SELECT')"))
        or session.scalar(text("SELECT version_num FROM alembic_version"))
        != "0028_ontology_rls_perf_bridge"
    ):
        return pkg
    codes = {str(r["name"]).strip(): normalize_code(r.get("external_code")) for r in customers}
    if len(codes) != len(customers) or not all(codes.values()):
        return pkg
    sources: set[str] = set()
    seen: set[str] = set()
    for r in assignments:
        name = str(r["customer_name"]).strip()
        code = codes.get(name)
        if not code or r.get("assignment_source") != "erp_master":
            return pkg
        if normalize_code(r.get("customer_code")) not in ("", code):
            return pkg
        matches = session.scalars(
            text("""
                SELECT c.source_system FROM std_customers c
                JOIN std_assignments a USING(tenant_id,customer_id)
                WHERE c.tenant_id=:t AND c.external_code=:code AND c.name=:name
                  AND c.key_quality='external_code' AND a.assignment_source='legacy_unknown'
                  AND a.valid_to IS NULL AND a.valid_from=CAST(:start AS date)
                  AND a.rep_user_id=:rep AND a.product_line_id=:pl
            """),
            {"t": pkg.tenant_id, "code": code, "name": name, "start": r["valid_from"],
             "rep": r["rep_user_id"], "pl": r.get("product_line_id") or "ALL"},
        ).all()
        if len(matches) != 1:
            return pkg
        sources.add(matches[0])
        seen.add(name)
    if len(sources) == 1 and seen == set(codes):
        return replace(pkg, source_system=next(iter(sources)))
    return pkg


def _reuse_receipt_numbers(session: Session, pkg: StandardPackage) -> StandardPackage:
    """三表适配器由名称摘要改为编码摘要，重叠导出时保留已存在的旧单号并复核客户。"""
    if pkg.exporter_name != f"auto_fetch:{pkg.source_system}":
        return pkg
    keys = {
        r["doc_no"]: r["previous_doc_no"] for r in pkg.tables.get("payments", [])
        if r.get("previous_doc_no")
    }
    if not keys:
        return pkg
    previous = set(session.scalars(
        text("SELECT doc_no FROM std_payments WHERE tenant_id=:t AND source_system=:src"
             " AND doc_no = ANY(:keys)"),
        {"t": pkg.tenant_id, "src": pkg.source_system, "keys": list(keys.values())},
    ))
    if not previous:
        return pkg
    tables = pkg.tables.copy()
    for name in ("payments", "bank_receipts"):
        if name in tables:
            tables[name] = [
                {**row, "doc_no": keys[row["doc_no"]]}
                if keys.get(row["doc_no"]) in previous else row
                for row in tables[name]
            ]
    return replace(pkg, tables=tables)


def import_package(
    session: Session,
    pkg: StandardPackage,
    *,
    quarantine_unresolved: bool = False,
    fallback_catalog: dict[str, dict[str, Pack]] | None = None,
    allow_confirmed_update: bool = False,
    config_dir: Path | None = None,
) -> ImportSummary:
    """导入一个标准包。数字不可信 -> ImportRejected；归属待核可走挂起区。

    整个新批次写入包在 Savepoint（session.begin_nested()）中，失败时零半批残留；
    全部入库行数由 PostgreSQL 实测 COUNT(*) 得出，严禁 raw - pending 倒推。
    """
    precheck_package(pkg, session=session)
    pkg = _legacy_assignment_replay(session, pkg)
    pkg = _mapped_quantity_replay(session, pkg)
    pkg = _reuse_receipt_numbers(session, pkg)

    batch_hash = pkg.batch_hash
    existing = session.execute(
        text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t AND batch_hash = :h"),
        {"t": pkg.tenant_id, "h": batch_hash},
    ).scalar()

    # 仅有明确来源单号的作废记录可冲销；恢复须显式允许改写，防止重放旧文件复活订单。
    transitions: list[tuple[str, str, str, str, str]] = []
    for table, status_key, evidence in (
        ("sales_orders", "order_status", "sales_cancelled"),
        ("purchase_orders", "po_status", "purchase_cancelled"),
    ):
        cancelled = {str(d["doc_no"]): d for k, d in pkg.extra_raw_docs if k == evidence}
        incoming = {str(r["doc_no"]): r for r in pkg.tables.get(table, [])}
        if cancelled.keys() & incoming.keys():
            raise ImportRejected(f"{table} 同一批次存在作废与确认冲突，需先核对来源")
        restored = {
            dn: row
            for dn, row in incoming.items()
            if allow_confirmed_update and (row.get(status_key) or "confirmed") == "confirmed"
        }
        # 先到的作废凭证虽未命中正式单，仍约束后到的原单。整批按来源查一次。
        if incoming:
            prior = session.execute(
                text(
                    "SELECT DISTINCT d.payload->>'doc_no', d.payload->>'business_date'"
                    " FROM raw_documents d WHERE d.tenant_id = :t AND d.doc_type = :kind"
                    " AND d.payload->>'source_system' = :src"
                    " AND d.payload->>'doc_no' = ANY(:docs)"
                    f" AND NOT EXISTS (SELECT 1 FROM std_{table} o"
                    " WHERE o.tenant_id = :t AND o.source_system = :src"
                    " AND o.doc_no = d.payload->>'doc_no')"
                ),
                {
                    "t": pkg.tenant_id,
                    "kind": evidence,
                    "src": pkg.source_system,
                    "docs": list(incoming),
                },
            )
            for dn, bd in prior:
                if dn not in restored:
                    raise ImportRejected(f"单据 {dn} 已先收到作废记录，需核对并授权恢复")
                if _to_date_str(restored[dn]["business_date"]) != bd:
                    raise ImportRejected(f"单据 {dn} 作废或恢复日期与原单不符，需核对")
                _assert_period_not_frozen(session, pkg.tenant_id, bd[:7], dn)
                transitions.append((table, status_key, dn, "cancelled", "confirmed"))
        if not cancelled and not restored:
            continue
        changes = session.execute(
            text(
                f"SELECT doc_no, business_date, {status_key} FROM std_{table}"
                " WHERE tenant_id = :t AND source_system = :src"
                f" AND ((doc_no = ANY(:cancel) AND {status_key} <> 'cancelled')"
                f"   OR (doc_no = ANY(:restore) AND {status_key} = 'cancelled'))"
            ),
            {
                "t": pkg.tenant_id,
                "src": pkg.source_system,
                "cancel": list(cancelled),
                "restore": list(restored),
            },
        ).all()
        for dn, bd, old in changes:
            record = cancelled.get(dn) or restored[dn]
            if _to_date_str(record["business_date"]) != str(bd):
                raise ImportRejected(f"单据 {dn} 作废或恢复日期与原单不符，需核对")
            _assert_period_not_frozen(session, pkg.tenant_id, str(bd)[:7], dn)
            new = "cancelled" if dn in cancelled else "confirmed"
            transitions.append((table, status_key, dn, old, new))
    if transitions and existing is not None:
        # A→作废→A：相同文件包含新的状态变更，按前一批次记录更正，状态不变仍走幂等。
        last = session.scalar(
            text("SELECT MAX(batch_id) FROM sync_batches WHERE tenant_id = :t"),
            {"t": pkg.tenant_id},
        )
        batch_hash = hashlib.sha256(f"{batch_hash}:correction:{last}".encode()).hexdigest()
        existing = None
    elif (
        existing is not None
        and allow_confirmed_update
        and _has_unapplied_confirmed_updates(session, pkg)
    ):
        last = session.scalar(
            text("SELECT MAX(batch_id) FROM sync_batches WHERE tenant_id = :t"),
            {"t": pkg.tenant_id},
        )
        batch_hash = hashlib.sha256(f"{batch_hash}:confirmed_update:{last}".encode()).hexdigest()
        existing = None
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

    # 旧版把文件序号当作原行号。同哈希已在上面跳过，变更过的包不能借补证覆盖旧单。
    if pkg.exporter_name == "auto_fetch:zhoupu":
        for table in ("sales_orders", "returns"):
            docs = [r["doc_no"] for r in pkg.tables.get(table, [])]
            if docs and session.scalar(
                text(
                    f"SELECT 1 FROM std_{table} WHERE tenant_id=:t AND doc_no=ANY(:docs)"
                    f" AND (source_system<>:src OR batch_id IN ({LEGACY_ZHOUPU_BATCHES_SQL}))"
                    " LIMIT 1"
                ),
                {"t": pkg.tenant_id, "src": pkg.source_system, "docs": docs},
            ):
                raise ImportRejected(
                    "舟谱单号与旧批次或其他来源冲突，本批未写入。请在独立空库复核补证包。"
                )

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
                "h": batch_hash,
            },
        ).scalar()
        if created is None:
            raise RuntimeError("sync_batches 写入失败")
        batch_id = int(created)

        summary = ImportSummary(batch_id=batch_id)
        applied_status_docs: set[tuple[str, str]] = set()
        for table, status_key, dn, old, new in transitions:
            corrected = ", corrected_at = now()" if table == "sales_orders" else ""
            session.execute(
                text(
                    f"UPDATE std_{table} SET {status_key} = :new{corrected}"
                    " WHERE tenant_id = :t AND source_system = :src AND doc_no = :dn"
                ),
                {"t": pkg.tenant_id, "src": pkg.source_system, "dn": dn, "new": new},
            )
            _raw_insert(
                session,
                pkg.tenant_id,
                batch_id,
                "order_state_change",
                {
                    "table": table,
                    "source_system": pkg.source_system,
                    "doc_no": dn,
                    "before": old,
                    "after": new,
                },
            )
            applied_status_docs.add((table, dn))
            summary.applied_status_changes.append(f"std_{table}/{dn} 状态更正: {old} → {new}")

        incoming_confirmed_so = [
            str(r["doc_no"])
            for r in pkg.tables.get("sales_orders", [])
            if (r.get("order_status") or "confirmed") == "confirmed"
        ]
        if incoming_confirmed_so:
            upgrading_dns = session.scalars(
                text(
                    "SELECT doc_no FROM std_sales_orders"
                    " WHERE tenant_id = :t AND doc_no = ANY(:docs)"
                    "   AND order_status = 'pending_confirmation'"
                ),
                {"t": pkg.tenant_id, "docs": incoming_confirmed_so},
            ).all()
            for u_dn in upgrading_dns:
                applied_status_docs.add(("sales_orders", str(u_dn)))

        has_prior_raw = session.execute(
            text("SELECT 1 FROM raw_documents WHERE tenant_id = :t LIMIT 1"),
            {"t": pkg.tenant_id},
        ).scalar()
        for table, rows in pkg.tables.items():
            key_field = "doc_no" if "doc_no" in (rows[0] if rows else {}) else "name"
            raw_rows_to_store = (
                _assign_ordinal_if_missing(rows) if table in _BACKFILL_LINE_TABLES else rows
            )
            if table in {"ar_snapshots", "assignments"}:
                raw_rows_to_store = [
                    {**r, "_package_source": pkg.source_system or "default"}
                    for r in raw_rows_to_store
                ]
            if has_prior_raw and rows and key_field in rows[0]:
                summary.backfill_diffs.extend(
                    _detect_backfill_diffs(
                        session,
                        pkg.tenant_id,
                        table,
                        rows,
                        key_field,
                        applied_status_docs=applied_status_docs,
                    )
                )
            _raw_insert_many(
                session, pkg.tenant_id, batch_id, [(table, row) for row in raw_rows_to_store]
            )
            summary.raw_rows_per_table[table] = len(rows)

        if pkg.extra_raw_docs:
            _raw_insert_many(session, pkg.tenant_id, batch_id, list(pkg.extra_raw_docs))

        effective_coverage = _declared_coverage(pkg, session)
        if not effective_coverage and "returns" in pkg.tables:
            cov_dates = sorted(
                {
                    _to_date_str(r["business_date"])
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
            line_docs = {
                str(r.get("doc_no") or "").strip()
                for r in pkg.tables.get("sales_order_lines", [])
                if str(r.get("doc_no") or "").strip()
            }
            sales_cov_dates = sorted(
                {
                    _to_date_str(r["business_date"])
                    for r in pkg.tables.get("sales_orders", [])
                    if r.get("business_date") and str(r.get("doc_no") or "").strip() in line_docs
                }
            )
            for bd in sales_cov_dates:
                effective_coverage.append(
                    {
                        "domain": "sales_lines",
                        "business_date": bd,
                        "status": "complete",
                        "reason": "标准包已包含销售明细表",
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
                    "bd": _to_date_str(cov["business_date"], "coverage.business_date"),
                    "st": str(cov["status"]),
                    "rsn": str(cov.get("reason") or ""),
                },
            )

        try:
            _map_to_std(
                session,
                pkg,
                batch_id,
                summary,
                quarantine_unresolved=quarantine_unresolved,
                fallback_catalog=fallback_catalog,
                allow_confirmed_update=allow_confirmed_update,
                config_dir=config_dir,
            )
        except InvalidSnapshot as exc:
            raise ImportRejected(str(exc)) from exc
        pending_dates = [
            c["business_date"] for c in effective_coverage if c.get("check_return_cost")
        ]
        if pending_dates:
            session.execute(
                text(
                    "UPDATE sync_batch_coverage SET status='complete',"
                    " reason='销售与退货均已核对原销售行成本'"
                    " WHERE tenant_id=:t AND batch_id=:b AND domain='cost'"
                    " AND business_date = ANY(CAST(:dates AS date[]))"
                    " AND business_date IN ("
                    "   SELECT r.business_date FROM std_returns r"
                    "   LEFT JOIN std_return_lines rl USING (tenant_id,return_id)"
                    "   LEFT JOIN std_sales_order_lines sl"
                    "     ON sl.tenant_id=r.tenant_id AND sl.line_id=rl.source_line_id"
                    "   WHERE r.tenant_id=:t AND r.batch_id=:b GROUP BY r.business_date"
                    "   HAVING bool_and(r.return_status='confirmed'"
                    "                   AND COALESCE(NULLIF(sl.cost_amount_cents,0),"
                    "                                NULLIF(sl.unit_cost_cents,0),0)>0)"
                    " )"
                ),
                {"t": pkg.tenant_id, "b": batch_id, "dates": pending_dates},
            )

        # 先刷新 PG 统计再做批次核对，避免空库首导走 4 层 Nested Loop 卡顿（ZK-E-IMPORT-SQL）
        _maybe_analyze_ingested_tables(session, sum(len(rows) for rows in pkg.tables.values()))

        # WO-72 Wave 3: 含销售/退货写入时在 SAVEPOINT 内刷新 RLS 普通日汇总表，失败不拖垮导入
        if (
            any(
                pkg.tables.get(k)
                for k in ("sales_orders", "sales_order_lines", "returns", "return_lines")
            )
            and session.scalar(text("SELECT to_regclass('public.rpt_daily_store_sales')"))
            is not None
        ):
            from shangmao.reconcile.daily_rollup import refresh_daily_sales_rollup

            try:
                with session.begin_nested():
                    refresh_daily_sales_rollup(session, pkg.tenant_id)
                    session.execute(
                        text(
                            "ANALYZE public.rpt_daily_store_sales,"
                            " public.rpt_daily_product_sales, public.rpt_rollup_state,"
                            " public.rpt_rollup_dirty_marks"
                        )
                    )
            except Exception:
                logger.warning(
                    "refresh_daily_sales_rollup 失败（已保留脏标记回退实时 SQL）: tenant=%s",
                    pkg.tenant_id,
                    exc_info=True,
                )

        # 按 batch_id 对标准表实测 COUNT(*)，彻底废弃 raw - pending 倒推
        measured = measure_batch_db_rows(session, pkg.tenant_id, batch_id, tables=set(pkg.tables))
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


def _required_customer(
    directory: CustomerDirectory, source: str, row: dict[str, Any], kind: str
) -> int:
    match = _resolve_customer_for_doc(directory, source, row)
    if match.customer_id is None:
        raise ImportRejected(f"{kind}引用了不存在的客户或非唯一客户。{match.detail()}")
    return match.customer_id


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
) -> bool:
    ext = normalize_code(r.get("external_code"))
    name = str(r["name"]).strip()
    explicit_kq = str(r.get("key_quality") or "").strip()
    erp_category_raw = str(r.get("erp_category_raw") or "").strip()[:64] or None
    has_category_column = _has_wo58_std_column(session, "std_customers.erp_category_raw")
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
        category_select = ", erp_category_raw" if has_category_column else ", NULL"
        existing = session.execute(
            text(
                "SELECT customer_id, name, aliases" + category_select + " FROM std_customers"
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
            category_changed = (
                has_category_column
                and erp_category_raw is not None
                and existing[3] != erp_category_raw
            )
            if category_changed:
                session.execute(
                    text(
                        "UPDATE std_customers SET erp_category_raw = :ecr"
                        " WHERE customer_id = :cid"
                    ),
                    {"ecr": erp_category_raw, "cid": cid},
                )
            if old_name != name:
                name_taken = session.execute(
                    text(
                        "SELECT 1 FROM std_customers"
                        " WHERE tenant_id = :t AND name = :n AND customer_id <> :cid LIMIT 1"
                    ),
                    {"t": tenant, "n": name, "cid": cid},
                ).first()
                incoming_aliases = [
                    str(a).strip() for a in (r.get("aliases") or ()) if str(a).strip()
                ]
                if name_taken is not None:
                    # 目标名称已被另一客户占用（跨月更名/同店多码），追加别名防唯一键冲突
                    merged = list(old_aliases)
                    for cand_al in (name, *incoming_aliases):
                        if cand_al and cand_al != old_name and cand_al not in merged:
                            merged.append(cand_al)
                    if merged != old_aliases:
                        session.execute(
                            text("UPDATE std_customers SET aliases = :al WHERE customer_id = :cid"),
                            {"al": merged, "cid": cid},
                        )
                        return True
                    return category_changed
                merged = list(old_aliases)
                for cand_al in (old_name, *incoming_aliases):
                    if cand_al and cand_al != name and cand_al not in merged:
                        merged.append(cand_al)
                session.execute(
                    text(
                        "UPDATE std_customers"
                        " SET name = :n, aliases = :al, key_quality = 'external_code'"
                        " WHERE customer_id = :cid"
                    ),
                    {"n": name, "al": merged, "cid": cid},
                )
                return True
            incoming_aliases = [
                str(a).strip() for a in (r.get("aliases") or ()) if str(a).strip()
            ]
            if incoming_aliases:
                merged = list(old_aliases)
                for cand_al in incoming_aliases:
                    if cand_al and cand_al != old_name and cand_al not in merged:
                        merged.append(cand_al)
                if merged != old_aliases:
                    session.execute(
                        text("UPDATE std_customers SET aliases = :al WHERE customer_id = :cid"),
                        {"al": merged, "cid": cid},
                    )
                    return True
            return category_changed

    insert_name = name
    aliases = list(r.get("aliases") or [])
    if ext and key_quality == "external_code":
        # 仅为兼容租户内展示名唯一约束。不同来源可使用相同编码。
        suffix = 0
        while session.scalar(
            text("SELECT 1 FROM std_customers WHERE tenant_id = :t AND name = :n"),
            {"t": tenant, "n": insert_name},
        ):
            if name not in aliases:
                aliases.append(name)
            suffix += 1
            if suffix == 1:
                insert_name = f"{name}（{ext}）"
            elif suffix == 2:
                insert_name = f"{name}（{source_system}/{ext}）"
            else:
                insert_name = f"{name}（{source_system}/{ext}/{suffix}）"

    hc = (
        _parse_bool(r["has_cooler"], "customers.has_cooler")
        if r.get("has_cooler") is not None
        else None
    )
    hf = (
        _parse_bool(r["has_freezer"], "customers.has_freezer")
        if r.get("has_freezer") is not None
        else None
    )
    category_insert = ", erp_category_raw" if has_category_column else ""
    category_value = ", :ecr" if has_category_column else ""
    inserted_cid = session.execute(
        text(
            "INSERT INTO std_customers"
            " (tenant_id, source_system, external_code, name, customer_role, aliases,"
            "  has_cooler, has_freezer, payment_term_days, key_quality"
            + category_insert
            + ")"
            " VALUES (:t, :src, :ec, :n, :r, :al, :hc, :hf, :pt, :kq"
            + category_value
            + ")"
            " ON CONFLICT (tenant_id, name) DO NOTHING"
            " RETURNING customer_id"
        ),
        {
            "t": tenant,
            "src": source_system,
            "ec": ext or None,
            "n": insert_name,
            "r": r["customer_role"],
            "al": aliases,
            "hc": hc,
            "hf": hf,
            "pt": r.get("payment_term_days"),
            "kq": key_quality,
            "ecr": erp_category_raw,
        },
    ).scalar()
    if inserted_cid is None and key_quality == "external_code":
        raise ImportRejected(f"客户展示名并发冲突，请重试。{source_system}/{ext}")
    return inserted_cid is not None


def _assert_period_not_frozen(session: Session, tenant: str, period: str, doc_no: str) -> None:
    frozen = session.execute(
        text("SELECT 1 FROM metric_frozen_snapshots WHERE tenant_id = :t AND period = :p LIMIT 1"),
        {"t": tenant, "p": period},
    ).scalar()
    if frozen is not None:
        raise ImportRejected(f"期间 {period} 已结账冻结，禁止重导改写单据 {doc_no}")


def _upsert_sales_order_header(
    session: Session,
    tenant: str,
    source_system: str,
    batch_id: int,
    r: dict[str, Any],
    billing_customer_id: int,
    delivery_store_id: int | None,
    *,
    allow_confirmed_update: bool = False,
) -> tuple[int, bool, bool, bool, bool]:
    hdr_amt = (
        parse_cents(r["header_order_amount"], "header_order_amount")
        if r.get("header_order_amount") not in (None, "")
        else None
    )
    hdr_src = str(r["header_amount_source"]) if r.get("header_amount_source") else None
    order_status = str(r.get("order_status") or "confirmed")
    bd_str = _to_date_str(r["business_date"], "sales_orders.business_date")
    has_explicit_pa = r.get("posted_at") not in (None, "") or has_time_component(r["business_date"])
    pa_str = _row_posted_at(r, bd_str)
    is_rev = _parse_bool(r.get("is_reversal"), "sales_orders.is_reversal", default=False)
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
            "bd": bd_str,
            "pa": pa_str,
            "bc": billing_customer_id,
            "route": r.get("route_name"),
            "ds": delivery_store_id,
            "rev": is_rev,
            "b": batch_id,
            "hoa": hdr_amt,
            "hasrc": hdr_src,
            "ost": order_status,
        },
    ).scalar()
    if oid is not None:
        return int(oid), False, True, False, False
    existing_row = session.execute(
        text(
            "SELECT order_id, header_order_amount_cents, order_status, business_date,"
            "        source_system, billing_customer_id, delivery_store_id"
            " FROM std_sales_orders WHERE tenant_id = :t AND doc_no = :d"
        ),
        {"t": tenant, "d": r["doc_no"]},
    ).first()
    if existing_row is None:
        raise RuntimeError(f"订单回查失败: {r['doc_no']}")
    if existing_row[4:6] != (source_system, billing_customer_id) or (
        delivery_store_id is not None and existing_row[6] != delivery_store_id
    ):
        raise ImportRejected(f"订单 {r['doc_no']} 客户或来源冲突，原单待核")
    existing_oid = int(existing_row[0])
    old_status = str(existing_row[2])
    was_unconfirmed = old_status in ("pending_confirmation", "header_only")
    upgraded = old_status == "pending_confirmation" and order_status == "confirmed"
    need_hdr_amt = existing_row[1] is None and hdr_amt is not None
    if upgraded:
        _assert_period_not_frozen(session, tenant, str(existing_row[3])[:7], str(r["doc_no"]))
        session.execute(
            text(
                "UPDATE std_sales_orders"
                " SET order_status = 'confirmed',"
                "     header_order_amount_cents = COALESCE(:hoa, header_order_amount_cents),"
                "     header_amount_source = COALESCE(header_amount_source, :hasrc),"
                "     posted_at = CASE WHEN :has_pa THEN CAST(:pa AS timestamptz)"
                "                      ELSE posted_at END,"
                "     corrected_at = now()"
                " WHERE order_id = :oid"
            ),
            {
                "hoa": hdr_amt,
                "hasrc": hdr_src,
                "has_pa": has_explicit_pa,
                "pa": pa_str,
                "oid": existing_oid,
            },
        )
    elif need_hdr_amt:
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
    elif (
        allow_confirmed_update
        and hdr_amt is not None
        and existing_row[1] is not None
        and int(existing_row[1]) != hdr_amt
    ):
        _assert_period_not_frozen(session, tenant, str(existing_row[3])[:7], str(r["doc_no"]))
        session.execute(
            text(
                "UPDATE std_sales_orders"
                " SET header_order_amount_cents = :hoa,"
                "     header_amount_source = COALESCE(:hasrc, header_amount_source),"
                "     corrected_at = now()"
                " WHERE order_id = :oid"
            ),
            {"hoa": hdr_amt, "hasrc": hdr_src, "oid": existing_oid},
        )
        return existing_oid, True, True, False, True
    elif allow_confirmed_update and hdr_amt is not None and existing_row[1] is not None:
        return existing_oid, True, True, False, False
    return existing_oid, True, bool(was_unconfirmed or allow_confirmed_update), upgraded, False


def _pack_subcent_price(
    trade_unit: str,
    trade_qty: Decimal,
    raw_price: Any,
    *,
    field_name: str = "trade_unit_price",
    settle_line: bool = False,
) -> tuple[str, Decimal, int]:
    """厘级单价守恒打包：当 qty × round_cents(price) != round_cents(qty × price) 时，
    按结算总金额折为单笔数量 ±1 与精确分额，保持 base_qty 不失真（ING-12）。"""
    price_dec = _to_decimal(raw_price, field_name, allow_percent=False)
    rounded_unit_cents = parse_cents(raw_price, field_name)
    if trade_qty == Decimal(0):
        return trade_unit, trade_qty, rounded_unit_cents
    exact_cents = int(
        (trade_qty * price_dec * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    )
    naive_cents = int(
        (trade_qty * Decimal(rounded_unit_cents)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    )
    if exact_cents != naive_cents or (
        settle_line and trade_qty * rounded_unit_cents != exact_cents
    ):
        eff_unit = trade_unit if trade_unit.startswith("结算(") else f"结算({trade_unit})"
        eff_qty = Decimal("1") if trade_qty > Decimal(0) else Decimal("-1")
        eff_tp = exact_cents if trade_qty > Decimal(0) else -exact_cents
        return eff_unit, eff_qty, eff_tp
    return trade_unit, trade_qty, rounded_unit_cents


_SALES_LINE_INSERT_STMT_WITH_COST_STATE = text(
    "INSERT INTO std_sales_order_lines"
    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
    "  trade_unit_price_cents, base_unit, base_qty, ordered_base_qty,"
    "  unit_cost_cents, cost_amount_cents, cost_state,"
    "  is_free_gift, is_promo_line, gift_promo_id, batch_expiry_date,"
    "  source_line_no, line_key_kind)"
    " VALUES (:t, :o, :p, :tu, :tq, :tp, :bu, :bq, :obq, :cost, :camt, :cstate,"
    "         :gift, :promo, :gp, :exp, :sln, :lkk)"
)
_SALES_LINE_INSERT_STMT = text(
    "INSERT INTO std_sales_order_lines"
    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
    "  trade_unit_price_cents, base_unit, base_qty, ordered_base_qty,"
    "  unit_cost_cents, cost_amount_cents,"
    "  is_free_gift, is_promo_line, gift_promo_id, batch_expiry_date,"
    "  source_line_no, line_key_kind)"
    " VALUES (:t, :o, :p, :tu, :tq, :tp, :bu, :bq, :obq, :cost, :camt,"
    "         :gift, :promo, :gp, :exp, :sln, :lkk)"
)
_LEGACY_SALES_LINE_INSERT_STMT = text(
    "INSERT INTO std_sales_order_lines"
    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
    "  trade_unit_price_cents, base_unit, base_qty, ordered_base_qty,"
    "  unit_cost_cents, cost_amount_cents,"
    "  is_free_gift, gift_promo_id, batch_expiry_date, source_line_no, line_key_kind)"
    " VALUES (:t, :o, :p, :tu, :tq, :tp, :bu, :bq, :obq, :cost, :camt,"
    "         :gift, :gp, :exp, :sln, :lkk)"
)


def _sales_line_insert_stmt(session: Session) -> TextClause:
    if _has_wo58_std_column(session, "std_sales_order_lines.cost_state"):
        return _SALES_LINE_INSERT_STMT_WITH_COST_STATE
    if _has_wo58_std_column(session, "std_sales_order_lines.is_promo_line"):
        return _SALES_LINE_INSERT_STMT
    return _LEGACY_SALES_LINE_INSERT_STMT


def _sales_order_line_params(
    tenant: str, order_id: int, product_id: int, r: dict[str, Any]
) -> dict[str, Any]:
    ord_qty = (
        parse_qty(r["ordered_base_qty"], "ordered_base_qty")
        if r.get("ordered_base_qty") not in (None, "")
        else None
    )
    raw_tq = parse_qty(r["trade_qty"], "trade_qty")
    eff_tu, eff_tq, eff_tp = _pack_subcent_price(
        str(r["trade_unit"]),
        raw_tq,
        r["trade_unit_price"],
        settle_line=r.get("settlement_grain") == "line",
    )
    bq_val = parse_qty(r["base_qty"], "base_qty")
    uc_dec = (
        _to_decimal(r["unit_cost"], "unit_cost", allow_percent=False)
        if r.get("unit_cost") not in (None, "")
        else None
    )
    uc_cents = (
        int((uc_dec * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        if uc_dec is not None
        else None
    )
    ca_cents = (
        parse_cents(r["cost_amount"], "cost_amount")
        if r.get("cost_amount") not in (None, "")
        else None
    )
    if ca_cents is None and uc_dec is not None and uc_dec > 0 and bq_val > 0:
        ca_cents = int((bq_val * uc_dec * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    is_gift = _parse_bool(r.get("is_free_gift"), "sales_order_lines.is_free_gift", default=False)
    raw_cstate = str(r.get("cost_state") or "").strip()
    valid_cstates = {
        "known_positive",
        "known_sub_cent",
        "confirmed_zero",
        "missing",
        "suspicious_placeholder",
    }
    has_pos_cost = (ca_cents is not None and ca_cents > 0) or (
        uc_cents is not None and uc_cents > 0
    )
    has_nonzero_cost = (ca_cents is not None and ca_cents != 0) or (
        uc_cents is not None and uc_cents != 0
    )
    if raw_cstate:
        if raw_cstate not in valid_cstates:
            raise ValueError(f"非法的 cost_state: {raw_cstate!r}")
        if raw_cstate in {"confirmed_zero", "known_sub_cent"} and has_nonzero_cost:
            raise ValueError(f"cost_state={raw_cstate} 与非零成本金额/单价矛盾")
        if raw_cstate == "known_positive" and not has_pos_cost:
            raise ValueError("cost_state=known_positive 缺少正成本金额/单价")
        if raw_cstate in {"suspicious_placeholder", "missing"} and has_pos_cost:
            raise ValueError(f"cost_state={raw_cstate} 不得同时携带正成本金额/单价")
        cstate = raw_cstate
    elif has_pos_cost:
        cstate = "known_positive"
    elif is_gift and ca_cents == 0:
        cstate = "confirmed_zero"
    else:
        cstate = "missing"
    return {
        "t": tenant,
        "o": order_id,
        "p": product_id,
        "tu": eff_tu,
        "tq": eff_tq,
        "tp": eff_tp,
        "bu": r["base_unit"],
        "bq": bq_val,
        "obq": ord_qty,
        "cost": uc_cents,
        "camt": ca_cents,
        "cstate": cstate,
        "gift": is_gift,
        "promo": _parse_bool(
            r.get("is_promo_line"), "sales_order_lines.is_promo_line", default=False
        ),
        "gp": r.get("gift_promo_id"),
        "exp": _to_optional_date_str(
            r.get("batch_expiry_date"), "sales_order_lines.batch_expiry_date"
        ),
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
        _sales_line_insert_stmt(session),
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
    lines: Sequence[dict[str, Any]] = (),
) -> tuple[int, bool]:
    hdr_amt = (
        parse_cents(r["header_return_amount"], "header_return_amount")
        if r.get("header_return_amount") not in (None, "")
        else None
    )
    hdr_src = str(r["header_amount_source"]) if r.get("header_amount_source") else None
    ret_status = str(r.get("return_status") or "confirmed")
    bd_str = _to_date_str(r["business_date"], "returns.business_date")
    pa_str = _row_posted_at(r, bd_str)
    is_rev = _parse_bool(r.get("is_reversal"), "returns.is_reversal", default=False)
    return_kind = str(r.get("return_kind") or "goods_return")
    has_kind_column = _has_wo58_std_column(session, "std_returns.return_kind")
    kind_insert = ", return_kind" if has_kind_column else ""
    kind_value = ", :rk" if has_kind_column else ""
    rid = session.execute(
        text(
            "INSERT INTO std_returns"
            " (tenant_id, source_system, doc_no, business_date, posted_at,"
            "  customer_id, batch_id, is_reversal"
            + kind_insert
            + ", header_return_amount_cents, header_amount_source, return_status)"
            " VALUES (:t, :src, :dn, :bd, CAST(:pa AS timestamptz), :c, :b, :rev"
            + kind_value
            + ", :hra, :hasrc, :rst)"
            " ON CONFLICT (tenant_id, doc_no) DO NOTHING"
            " RETURNING return_id"
        ),
        {
            "t": tenant,
            "src": source_system,
            "dn": r["doc_no"],
            "bd": bd_str,
            "pa": pa_str,
            "c": customer_id,
            "b": batch_id,
            "rev": is_rev,
            "rk": return_kind,
            "hra": hdr_amt,
            "hasrc": hdr_src,
            "rst": ret_status,
        },
    ).scalar()
    if rid is not None:
        return int(rid), False
    kind_select = ", return_kind" if has_kind_column else ", 'goods_return'"
    existing_row = session.execute(
        text(
            "SELECT return_id, header_return_amount_cents, return_status, business_date,"
            "       source_system, customer_id"
            + kind_select
            + " FROM std_returns WHERE tenant_id = :t AND doc_no = :d"
        ),
        {"t": tenant, "d": r["doc_no"]},
    ).first()
    if existing_row is None:
        raise RuntimeError(f"退货单回查失败: {r['doc_no']}")
    if existing_row[4:6] != (source_system, customer_id):
        raise ImportRejected(f"退货单 {r['doc_no']} 客户或来源冲突，原单待核")
    existing_rid = int(existing_row[0])
    if has_kind_column and "return_kind" in r and str(existing_row[6]) != return_kind:
        session.execute(
            text("UPDATE std_returns SET return_kind = :rk WHERE return_id = :rid"),
            {"rk": return_kind, "rid": existing_rid},
        )
    upgraded_return = str(existing_row[2]) == "pending" and ret_status == "confirmed"
    if upgraded_return:
        dn = str(r["doc_no"])
        _assert_period_not_frozen(session, tenant, str(existing_row[3])[:7], dn)
        if (str(existing_row[3]), existing_row[4], existing_row[5]) != (
            bd_str,
            source_system,
            customer_id,
        ):
            raise ImportRejected(f"退货单 {dn} 的来源、日期或客户不一致，保留待核")
        old_lines = session.execute(
            text(
                "SELECT l.line_id, l.source_line_no, p.sku, l.base_unit, l.base_qty,"
                "       o.doc_no, sol.source_line_no, l.line_key_kind"
                " FROM std_return_lines l JOIN std_products p USING (product_id)"
                " LEFT JOIN std_sales_orders o ON o.order_id = l.source_order_id"
                " LEFT JOIN std_sales_order_lines sol ON sol.line_id = l.source_line_id"
                " WHERE l.tenant_id = :t AND l.return_id = :rid"
            ),
            {"t": tenant, "rid": existing_rid},
        ).all()
        if old_lines:
            incoming = {str(line.get("line_no") or ""): line for line in lines}
            if len(old_lines) != len(incoming):
                raise ImportRejected(f"退货单 {dn} 补录明细不全，保留待核")
            updates = []
            total = Decimal(0)
            for lid, lno, sku, bu, bq, od, ol, kind in old_lines:
                line = incoming.pop(str(lno or ""), None)
                if (
                    not line
                    or not lno
                    or kind == "file_ordinal"
                    or (line["sku"], line["base_unit"], parse_qty(line["base_qty"], "base_qty"))
                    != (sku, bu, bq)
                    or (od and od != line.get("order_doc_no"))
                    or (ol and str(ol) != str(line.get("order_line_no")))
                ):
                    raise ImportRejected(f"退货单 {dn} 原行无法唯一匹配，保留待核")
                tu, tq, tp = _pack_subcent_price(
                    line["trade_unit"],
                    parse_qty(line["trade_qty"], "trade_qty"),
                    line["trade_unit_price"],
                    settle_line=line.get("settlement_grain") == "line",
                )
                total += tq * tp
                updates.append({"lid": lid, "tu": tu, "tq": tq, "tp": tp})
            settled = total.quantize(Decimal(1), rounding=ROUND_HALF_UP)
            if hdr_amt is not None and settled != hdr_amt:
                raise ImportRejected(
                    f"退货单 {dn} 单头与明细金额相差 {abs(hdr_amt - settled)} 分，保留待核"
                )
            session.execute(
                text(
                    "UPDATE std_return_lines SET trade_unit = :tu, trade_qty = :tq,"
                    " trade_unit_price_cents = :tp WHERE line_id = :lid"
                ),
                updates,
            )
            _raw_insert(
                session,
                tenant,
                batch_id,
                "return_price_correction",
                {
                    "doc_no": dn,
                    "return_id": existing_rid,
                    "line_count": len(updates),
                    "amount_cents": str(total),
                },
            )
        elif not lines and hdr_amt is None:
            raise ImportRejected(f"退货单 {dn} 无金额也无明细，保留待核")
    if (existing_row[1] is None and hdr_amt is not None) or upgraded_return:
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
    erp_cost_amount_cents: int | None = None,
) -> bool:
    gift = r.get("is_free_gift")
    source_order_id = None
    source_line_id = None
    if r.get("standalone_return"):
        # 退货金额独立成立。原单在窗口外、关联冲突或同品多行不唯一，只保留金额。
        matches = session.execute(
            text(
                "SELECT o.order_id,l.line_id,l.is_free_gift"
                " FROM std_returns r JOIN std_sales_orders o"
                "   ON o.tenant_id=r.tenant_id AND o.source_system=r.source_system"
                "   AND r.customer_id=COALESCE(o.delivery_store_id,o.billing_customer_id)"
                "   AND o.business_date<=r.business_date AND o.order_status='confirmed'"
                "   AND NOT o.is_reversal"
                " JOIN std_sales_order_lines l ON l.order_id=o.order_id AND l.tenant_id=o.tenant_id"
                " WHERE r.tenant_id=:t AND r.return_id=:rid"
                "   AND r.return_status IN ('confirmed','pending')"
                "   AND o.doc_no=:od AND l.product_id=:p AND l.base_unit=:bu"
                f"   AND o.batch_id NOT IN ({LEGACY_ZHOUPU_BATCHES_SQL})"
                "   AND (:oln='' OR (l.source_line_no=:oln AND l.line_key_kind='explicit'))"
            ),
            {
                "t": tenant,
                "rid": return_id,
                "od": r["order_doc_no"],
                "p": product_id,
                "bu": r["base_unit"],
                "oln": r["order_line_no"],
            },
        ).all()
        if len(matches) == 1:
            source_order_id, source_line_id, gift = matches[0]
    elif r.get("order_doc_no"):
        if r.get("order_line_no"):
            src = session.execute(
                text(
                    "SELECT o.order_id, l.line_id, l.is_free_gift FROM std_sales_orders o"
                    " JOIN std_sales_order_lines l ON l.order_id = o.order_id"
                    " JOIN std_returns rr ON rr.tenant_id=o.tenant_id AND rr.return_id=:rid"
                    " WHERE o.tenant_id = :t AND o.doc_no = :od AND l.product_id = :p"
                    "   AND rr.return_status IN ('confirmed','pending')"
                    "   AND (rr.source_system<>'zhoupu' OR rr.batch_id=o.batch_id"
                    "        OR (:kind='explicit' AND l.line_key_kind='explicit'))"
                    "   AND l.source_line_no = :oln"
                ),
                {
                    "t": tenant,
                    "rid": return_id,
                    "kind": r.get("line_key_kind"),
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
    raw_rtq = parse_qty(r["trade_qty"], "trade_qty")
    eff_rtu, eff_rtq, eff_rtp = _pack_subcent_price(
        str(r["trade_unit"]),
        raw_rtq,
        r["trade_unit_price"],
        settle_line=r.get("settlement_grain") == "line",
    )
    raw_erp_cost = r.get("erp_cost_amount_cents")
    resolved_erp_cost: int | None = None
    if raw_erp_cost not in (None, ""):
        resolved_erp_cost = int(
            Decimal(str(raw_erp_cost)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        )
    elif erp_cost_amount_cents is not None:
        resolved_erp_cost = int(erp_cost_amount_cents)
    has_erp_cost_col = _has_wo58_std_column(session, "std_return_lines.erp_cost_amount_cents")
    erp_cost_col = ", erp_cost_amount_cents" if has_erp_cost_col else ""
    erp_cost_val = ", :ec" if has_erp_cost_col else ""
    session.execute(
        text(
            "INSERT INTO std_return_lines"
            " (tenant_id, return_id, product_id, trade_unit, trade_qty,"
            "  trade_unit_price_cents, base_unit, base_qty, received_base_qty,"
            "  source_order_id, source_line_id, is_free_gift, source_line_no, line_key_kind"
            + erp_cost_col
            + ") VALUES (:t, :rid, :p, :tu, :tq, :tp, :bu, :bq, :rbq, :so, :sl,"
            "  :gift, :sln, :lkk"
            + erp_cost_val
            + ")"
        ),
        {
            "t": tenant,
            "rid": return_id,
            "p": product_id,
            "tu": eff_rtu,
            "tq": eff_rtq,
            "tp": eff_rtp,
            "bu": r["base_unit"],
            "bq": parse_qty(r["base_qty"], "base_qty"),
            "rbq": recv_qty,
            "so": source_order_id,
            "sl": source_line_id,
            "gift": _parse_bool(gift, "return_lines.is_free_gift", default=False),
            "sln": r.get("line_no"),
            "lkk": r.get("line_key_kind") or "explicit",
            "ec": resolved_erp_cost,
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
    bd_str = _to_date_str(r["business_date"], "deliveries.business_date")
    pa_str = _row_posted_at(r, bd_str)
    is_rev = _parse_bool(r.get("is_reversal"), "deliveries.is_reversal", default=False)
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
            "bd": bd_str,
            "pa": pa_str,
            "so": so_id,
            "w": warehouse_id,
            "b": batch_id,
            "rev": is_rev,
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
                    " JOIN std_deliveries d ON d.tenant_id=o.tenant_id AND d.delivery_id=:did"
                    " WHERE o.tenant_id = :t AND o.doc_no = :od"
                    "   AND (d.source_system<>'zhoupu' OR d.batch_id=o.batch_id"
                    "        OR (:kind='explicit' AND l.line_key_kind='explicit'))"
                    "   AND l.product_id = :p AND l.source_line_no = :oln"
                    " LIMIT 2"
                ),
                {
                    "t": tenant,
                    "did": delivery_id,
                    "kind": r.get("line_key_kind"),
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
    _tu, eff_qty, eff_tp = _pack_subcent_price(
        str(r.get("trade_unit") or "项"), qty, r["trade_unit_price"]
    )
    return int((eff_qty * Decimal(eff_tp)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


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
    allow_confirmed_update: bool = False,
    config_dir: Path | None = None,
) -> None:
    """标准包 -> std_* 映射。"""
    t = pkg.tenant_id
    src = pkg.source_system or "default"
    directory = CustomerDirectory(session, t)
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
        cust_changed = _upsert_customer_record(session, t, src, r, batch_seen_ext_codes)
        _record_non_reconciled("customers", cust_changed)

    from shangmao.ontology.gtin_catalog import (
        lookup_gtin_batch,
        merge_gtin_attr_tags,
        normalize_gtin,
    )

    raw_products = list(pkg.tables.get("products", []))
    sku_to_unique_base_gtin: dict[str, str] = {}
    ambiguous_pack_skus: set[str] = set()
    if fallback_catalog:
        for units_map in fallback_catalog.values():
            for pack_item in units_map.values():
                if pack_item.units_per_trade != Decimal("1"):
                    continue
                p_sku = str(pack_item.sku or "").strip()
                p_gtin = normalize_gtin(pack_item.barcode)
                if not p_sku or p_gtin is None or p_sku in ambiguous_pack_skus:
                    continue
                prev = sku_to_unique_base_gtin.get(p_sku)
                if prev is not None and prev != p_gtin:
                    sku_to_unique_base_gtin.pop(p_sku, None)
                    ambiguous_pack_skus.add(p_sku)
                else:
                    sku_to_unique_base_gtin[p_sku] = p_gtin

    product_candidate_gtins: dict[int, str] = {}
    for idx_p, prod_row in enumerate(raw_products):
        sku_str = str(prod_row.get("sku") or "").strip()
        cand_gtin = (
            normalize_gtin(prod_row.get("barcode"))
            or normalize_gtin(prod_row.get("gtin"))
            or normalize_gtin(sku_str)
            or sku_to_unique_base_gtin.get(sku_str)
        )
        if cand_gtin is not None:
            product_candidate_gtins[idx_p] = cand_gtin

    gtin_lookup_map = (
        lookup_gtin_batch(
            list(product_candidate_gtins.values()),
            config_dir=config_dir,
        )
        if product_candidate_gtins
        else {}
    )

    existing_prod_tags: dict[str, list[str]] = {}
    incoming_skus = list(
        dict.fromkeys(str(r["sku"]) for r in raw_products if r.get("sku") is not None)
    )
    if incoming_skus:
        for ex_sku, ex_tags in session.execute(
            text(
                "SELECT sku, attr_tags FROM std_products"
                " WHERE tenant_id = :t AND sku = ANY(:skus)"
            ),
            {"t": t, "skus": incoming_skus},
        ).all():
            existing_prod_tags[str(ex_sku)] = list(ex_tags or [])

    for idx_p, r in enumerate(raw_products):
        sku_s = str(r["sku"])
        raw_n = str(r["name"])
        raw_bc = str(r["base_category"])
        cand_g = product_candidate_gtins.get(idx_p)
        lookup_res = gtin_lookup_map.get(cand_g) if cand_g is not None else None
        rec = (
            lookup_res.record
            if (lookup_res is not None and lookup_res.status == "matched")
            else None
        )
        gtin_n = rec.canonical_name.strip() if rec is not None else ""
        gtin_bc = rec.standard_category if rec is not None else ""
        ins_n = (
            raw_n
            if (raw_n != "" and raw_n != sku_s)
            else (gtin_n if gtin_n != "" else raw_n)
        )
        ins_bc = (
            raw_bc
            if raw_bc not in ("", "未分类", "日配饮品", "日配商品", "日配食品")
            else (gtin_bc if gtin_bc != "" else raw_bc)
        )
        merged_tags = merge_gtin_attr_tags(
            existing_prod_tags.get(sku_s, ()),
            list(r.get("attr_tags") or []),
            lookup_res,
        )
        existing_prod_tags[sku_s] = merged_tags

        p_touched = session.execute(
            text(
                "INSERT INTO std_products"
                " (tenant_id, sku, name, base_category, channel_scope, attr_tags, unit_cost_cents)"
                " VALUES (:t, :sku, :ins_n, :ins_bc, :cs, :tags, :cost)"
                " ON CONFLICT (tenant_id, sku) DO UPDATE"
                " SET name = CASE"
                "         WHEN CAST(:raw_n AS text) <> ''"
                "              AND CAST(:raw_n AS text) <> std_products.sku"
                "              THEN CAST(:raw_n AS text)"
                "         WHEN (std_products.name = '' OR std_products.name = std_products.sku)"
                "              AND CAST(:gtin_n AS text) <> ''"
                "              THEN CAST(:gtin_n AS text)"
                "         ELSE std_products.name END,"
                "     base_category = CASE"
                "         WHEN CAST(:raw_bc AS text) NOT IN"
                "              ('', '未分类', '日配饮品', '日配商品', '日配食品')"
                "              THEN CAST(:raw_bc AS text)"
                "         WHEN std_products.base_category IN"
                "              ('', '未分类', '日配饮品', '日配商品', '日配食品')"
                "              AND CAST(:gtin_bc AS text) <> ''"
                "              THEN CAST(:gtin_bc AS text)"
                "         WHEN std_products.base_category IN ('', '未分类')"
                "              AND CAST(:raw_bc AS text) <> ''"
                "              THEN CAST(:raw_bc AS text)"
                "         ELSE std_products.base_category END,"
                "     attr_tags = EXCLUDED.attr_tags,"
                "     unit_cost_cents = COALESCE(EXCLUDED.unit_cost_cents,"
                "                                std_products.unit_cost_cents)"
                " WHERE (EXCLUDED.unit_cost_cents IS NOT NULL AND"
                "        std_products.unit_cost_cents IS DISTINCT FROM EXCLUDED.unit_cost_cents)"
                "    OR (CASE"
                "            WHEN CAST(:raw_n AS text) <> ''"
                "                 AND CAST(:raw_n AS text) <> std_products.sku"
                "                 THEN CAST(:raw_n AS text)"
                "            WHEN (std_products.name = '' OR std_products.name = std_products.sku)"
                "                 AND CAST(:gtin_n AS text) <> ''"
                "                 THEN CAST(:gtin_n AS text)"
                "            ELSE std_products.name END"
                "        IS DISTINCT FROM std_products.name)"
                "    OR (CASE"
                "            WHEN CAST(:raw_bc AS text) NOT IN"
                "                 ('', '未分类', '日配饮品', '日配商品', '日配食品')"
                "                 THEN CAST(:raw_bc AS text)"
                "            WHEN std_products.base_category IN"
                "                 ('', '未分类', '日配饮品', '日配商品', '日配食品')"
                "                 AND CAST(:gtin_bc AS text) <> ''"
                "                 THEN CAST(:gtin_bc AS text)"
                "            WHEN std_products.base_category IN ('', '未分类')"
                "                 AND CAST(:raw_bc AS text) <> ''"
                "                 THEN CAST(:raw_bc AS text)"
                "            ELSE std_products.base_category END"
                "        IS DISTINCT FROM std_products.base_category)"
                "    OR (std_products.attr_tags IS DISTINCT FROM EXCLUDED.attr_tags)"
                " RETURNING product_id"
            ),
            {
                "t": t,
                "sku": sku_s,
                "ins_n": ins_n,
                "ins_bc": ins_bc,
                "raw_n": raw_n,
                "raw_bc": raw_bc,
                "gtin_n": gtin_n,
                "gtin_bc": gtin_bc,
                "cs": r.get("channel_scope", "ALL"),
                "tags": merged_tags,
                "cost": (
                    parse_cents(r["unit_cost"], "unit_cost")
                    if r.get("unit_cost") is not None
                    else None
                ),
            },
        ).scalar()
        _record_non_reconciled("products", p_touched is not None)
    for r in pkg.tables.get("warehouses", []):
        wt = str(r["warehouse_type"])
        is_sell = (
            False
            if wt in ("damaged", "virtual")
            else _parse_bool(r.get("is_sellable"), "warehouses.is_sellable", default=True)
        )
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
        cid = _required_customer(directory, src, r, "业务员归属")
        rep_uid = str(r["rep_user_id"]).strip()
        pl_id = str(r.get("product_line_id") or "ALL").strip() or "ALL"
        raw_src = r.get("assignment_source")
        assign_src = (
            str(raw_src).strip()
            if raw_src is not None and str(raw_src).strip()
            else "legacy_unknown"
        )
        if assign_src not in ("erp_master", "legacy_unknown"):
            raise ImportRejected(f"ERP 导入不允许写入非主档归属来源: {assign_src!r}")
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
                "vf": _to_date_str(r["valid_from"], "assignments.valid_from"),
                "vt": _to_optional_date_str(r.get("valid_to"), "assignments.valid_to"),
                "asrc": assign_src,
                "bid": batch_id if assign_src == "erp_master" else None,
            },
        )
        _record_non_reconciled("assignments", True)

    order_ids: dict[str, int] = {}
    order_dates: dict[str, str] = {}
    existing_order_policy: dict[str, bool] = {}
    quarantined_orders: set[str] = set()
    repaired_orders: dict[str, dict[str, Any]] = {}
    incoming_order_line_docs = {
        str(x.get("doc_no", "")) for x in pkg.tables.get("sales_order_lines", [])
    }

    for idx, r in enumerate(pkg.tables.get("sales_orders", [])):
        dn = str(r["doc_no"])
        customer = _resolve_customer_for_doc(directory, src, r)
        delivery = (
            _resolve_customer_for_doc(directory, src, r, delivery=True)
            if has_delivery_customer(r)
            else None
        )
        bc = customer.customer_id
        ds = delivery.customer_id if delivery else None
        if bc is None or (delivery and ds is None):
            problems = [customer.detail()] if bc is None else []
            if delivery and ds is None:
                problems.append("送达门店" + delivery.detail())
            detail = f"订单 {dn} " + "。".join(problems)
            if not quarantine_unresolved:
                raise ImportRejected(detail)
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
                reason_detail=detail,
                raw_payload=r,
                affected_amount_cents=None,
                summary=summary,
            )
            continue
        oid, existed, mutable_lines, upgraded, hdr_updated = _upsert_sales_order_header(
            session,
            t,
            src,
            batch_id,
            r,
            bc,
            ds,
            allow_confirmed_update=allow_confirmed_update,
        )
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
            if not r.get("posted_at") and not has_time_component(r["business_date"]):
                summary.posted_at_defaulted += 1
        if existed:
            if not upgraded and not hdr_updated:
                _record_skip("sales_orders")
            elif summary is not None:
                if upgraded:
                    summary.applied_status_changes.append(
                        f"std_sales_orders/{dn} 状态转正: confirmed"
                    )
                if hdr_updated:
                    summary.updated_rows_per_table["sales_orders"] = (
                        summary.updated_rows_per_table.get("sales_orders", 0) + 1
                    )
                    summary.backfill_diffs.append(f"std_sales_orders/{dn} 订单头金额更正")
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
                existing_order_policy[dn] = mutable_lines
        order_ids[dn] = oid
        order_dates[dn] = _to_date_str(r["business_date"], "sales_orders.business_date")

    # 同批原单可能晚于红冲单出现，待单头齐全后只按明确引用绑定。
    for r in pkg.tables.get("sales_orders", []):
        original = str(r.get("original_doc_no") or "").strip()
        dn = str(r["doc_no"])
        if not original or dn in quarantined_orders:
            continue
        if not _parse_bool(r.get("is_reversal"), "sales_orders.is_reversal", default=False):
            raise ImportRejected(f"销售单 {dn} 非红冲单，不得指定红冲原单号")
        _assert_period_not_frozen(session, t, order_dates[dn][:7], dn)
        linked = session.scalar(
            text("""
                UPDATE std_sales_orders rev SET original_doc_id = orig.order_id
                FROM std_sales_orders orig
                WHERE rev.tenant_id = :t AND rev.order_id = :oid AND rev.source_system = :src
                  AND rev.is_reversal AND orig.tenant_id = :t AND orig.source_system = :src
                  AND orig.doc_no = :original AND NOT orig.is_reversal
                  AND orig.billing_customer_id = rev.billing_customer_id
                  AND orig.delivery_store_id IS NOT DISTINCT FROM rev.delivery_store_id
                  AND (rev.original_doc_id IS NULL OR rev.original_doc_id = orig.order_id)
                RETURNING rev.order_id
            """),
            {"t": t, "oid": order_ids[dn], "src": src, "original": original},
        )
        if linked is None:
            raise ImportRejected(f"销售红冲单 {dn} 原单 {original} 不存在或关联不符")

    pending_sol_batch: list[dict[str, Any]] = []
    sales_line_insert_stmt = _sales_line_insert_stmt(session)
    has_promo_column = _has_wo58_std_column(session, "std_sales_order_lines.is_promo_line")
    existing_sol_cache: dict[int, Sequence[Any]] = {}
    consumed_sol_ids: set[int] = set()
    updated_existing_oids: set[int] = set()
    reimport_audit_events: list[dict[str, Any]] = []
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
                    "SELECT order_id, business_date, order_status FROM std_sales_orders"
                    " WHERE tenant_id = :t AND doc_no = :dn"
                ),
                {"t": t, "dn": dn},
            ).first()
            if hdr is None:
                raise ImportRejected(f"销售行引用了未导入的订单: {dn}")
            oid_opt, bdate = int(hdr[0]), str(hdr[1])[:10]
            line_cnt_existing = int(
                session.scalar(
                    text(
                        "SELECT COUNT(*) FROM std_sales_order_lines"
                        " WHERE tenant_id = :t AND order_id = :o"
                    ),
                    {"t": t, "o": oid_opt},
                )
                or 0
            )
            if line_cnt_existing > 0:
                existing_order_policy[dn] = (
                    str(hdr[2]) in ("pending_confirmation", "header_only") or allow_confirmed_update
                )
        if bdate is None:
            raise ImportRejected(f"销售行订单 {dn} 缺少业务日期")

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
                if dn in existing_order_policy:
                    _record_skip("sales_order_lines")
                    continue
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

        pid = _product_id(session, t, resolved_sku, prod_cache, allow_missing=quarantine_unresolved)
        if pid is None:
            if dn in existing_order_policy:
                _record_skip("sales_order_lines")
                continue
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

        new_p = _sales_order_line_params(t, oid_opt, pid, r)
        if dn in existing_order_policy:
            mutable_lines = existing_order_policy[dn]
            has_cstate_column = _has_wo58_std_column(session, "std_sales_order_lines.cost_state")
            if oid_opt not in existing_sol_cache:
                promo_select = ", is_promo_line" if has_promo_column else ", FALSE"
                cstate_select = ", cost_state" if has_cstate_column else ", NULL"
                existing_sol_cache[oid_opt] = session.execute(
                    text(
                        "SELECT line_id, product_id, trade_unit, trade_qty,"
                        "       trade_unit_price_cents, base_unit, base_qty,"
                        "       ordered_base_qty, unit_cost_cents, is_free_gift,"
                        "       batch_expiry_date, source_line_no, line_key_kind,"
                        "       cost_amount_cents"
                        + promo_select
                        + cstate_select
                        + " FROM std_sales_order_lines"
                        + " WHERE tenant_id = :t AND order_id = :o ORDER BY line_id ASC"
                    ),
                    {"t": t, "o": oid_opt},
                ).all()
            unconsumed = [
                erow for erow in existing_sol_cache[oid_opt] if int(erow[0]) not in consumed_sol_ids
            ]
            lno_str = str(new_p["sln"] or "").strip()
            lkind_str = str(new_p["lkk"] or "explicit")
            matched_row = None
            if lno_str and lkind_str != "file_ordinal":
                matched_row = next(
                    (er for er in unconsumed if str(er[11] or "").strip() == lno_str),
                    None,
                )
            if pkg.exporter_name == "auto_fetch:zhoupu":
                if lkind_str == "file_ordinal":
                    # 文件位置不是跨批键。无号只能按唯一且相同的业务行复用。
                    hits = [
                        er
                        for er in unconsumed
                        if er[12] == "file_ordinal"
                        and er[1] == pid
                        and er[2] == new_p["tu"]
                        and er[3] == new_p["tq"]
                        and er[4] == new_p["tp"]
                        and er[5] == new_p["bu"]
                        and er[6] == new_p["bq"]
                        and er[9] == new_p["gift"]
                    ]
                    matched_row = hits[0] if len(hits) == 1 else None
                if matched_row is None or matched_row[12] != lkind_str:
                    raise ImportRejected("舟谱销售行号或明细与原单无法唯一匹配，请核实来源行号")
            elif matched_row is None:
                same_sku_unit = [
                    er
                    for er in unconsumed
                    if int(er[1]) == pid and str(er[2]) == new_p["tu"] and str(er[5]) == new_p["bu"]
                ]
                if same_sku_unit:
                    exact_hit = next(
                        (
                            er
                            for er in same_sku_unit
                            if Decimal(str(er[3])) == new_p["tq"]
                            and int(er[4]) == int(new_p["tp"])
                            and Decimal(str(er[6])) == new_p["bq"]
                        ),
                        None,
                    )
                    matched_row = exact_hit or same_sku_unit[0]
                else:
                    same_sku = [er for er in unconsumed if int(er[1]) == pid]
                    if len(same_sku) == 1:
                        matched_row = same_sku[0]
            if matched_row is None:
                if mutable_lines:
                    _assert_period_not_frozen(session, t, bdate[:7], dn)
                    pending_sol_batch.append(new_p)
                    updated_existing_oids.add(oid_opt)
                    if summary is not None:
                        summary.updated_rows_per_table["sales_order_lines"] = (
                            summary.updated_rows_per_table.get("sales_order_lines", 0) + 1
                        )
                    reimport_audit_events.append(
                        {
                            "doc_no": dn,
                            "action": "append_line",
                            "line_no": lno_str or None,
                            "sku": resolved_sku,
                        }
                    )
                else:
                    _record_skip("sales_order_lines")
                continue

            lid_hit = int(matched_row[0])
            consumed_sol_ids.add(lid_hit)
            db_exp = matched_row[10].isoformat() if matched_row[10] is not None else None
            db_cost = int(matched_row[8]) if matched_row[8] is not None else None
            db_camt = int(matched_row[13]) if matched_row[13] is not None else None
            same_core = (
                int(matched_row[1]) == pid
                and str(matched_row[2]) == new_p["tu"]
                and Decimal(str(matched_row[3])) == new_p["tq"]
                and int(matched_row[4]) == int(new_p["tp"])
                and str(matched_row[5]) == new_p["bu"]
                and Decimal(str(matched_row[6])) == new_p["bq"]
                and db_cost == new_p["cost"]
                and db_camt == new_p["camt"]
                and bool(matched_row[9]) == bool(new_p["gift"])
                and db_exp == new_p["exp"]
                and (not has_promo_column or bool(matched_row[14]) == bool(new_p["promo"]))
                and (not has_cstate_column or matched_row[15] == new_p["cstate"])
            )
            if same_core:
                _record_skip("sales_order_lines")
                if matched_row[7] is None and new_p["obq"] is not None:
                    session.execute(
                        text(
                            "UPDATE std_sales_order_lines"
                            " SET ordered_base_qty = :obq"
                            " WHERE line_id = :lid AND ordered_base_qty IS NULL"
                        ),
                        {"obq": new_p["obq"], "lid": lid_hit},
                    )
                    repaired_orders.setdefault(
                        dn,
                        {
                            "header_id": oid_opt,
                            "prior_batch_id": session.scalar(
                                text("SELECT batch_id FROM std_sales_orders WHERE order_id = :o"),
                                {"o": oid_opt},
                            )
                            or 0,
                            "lines": [],
                        },
                    )["lines"].append(
                        {
                            "line_no": r.get("line_no"),
                            "sku": resolved_sku,
                            "ordered_base_qty": str(new_p["obq"]),
                        }
                    )
            elif mutable_lines:
                _assert_period_not_frozen(session, t, bdate[:7], dn)
                promo_update = ", is_promo_line = :promo" if has_promo_column else ""
                cstate_update = ", cost_state = :cstate" if has_cstate_column else ""
                session.execute(
                    text(
                        "UPDATE std_sales_order_lines"
                        " SET product_id = :p, trade_unit = :tu, trade_qty = :tq,"
                        "     trade_unit_price_cents = :tp, base_unit = :bu, base_qty = :bq,"
                        "     ordered_base_qty = COALESCE(:obq, ordered_base_qty),"
                        "     unit_cost_cents = :cost, cost_amount_cents = :camt,"
                        "     is_free_gift = :gift"
                        + promo_update
                        + cstate_update
                        + ", batch_expiry_date = CAST(:exp AS date)"
                        " WHERE line_id = :lid AND tenant_id = :t"
                    ),
                    {**new_p, "lid": lid_hit},
                )
                updated_existing_oids.add(oid_opt)
                if summary is not None:
                    summary.updated_rows_per_table["sales_order_lines"] = (
                        summary.updated_rows_per_table.get("sales_order_lines", 0) + 1
                    )
                reimport_audit_events.append(
                    {
                        "doc_no": dn,
                        "action": "update_line",
                        "line_id": lid_hit,
                        "line_no": lno_str or None,
                        "sku": resolved_sku,
                    }
                )
            else:
                _record_skip("sales_order_lines")
            continue

        pending_sol_batch.append(new_p)
        if len(pending_sol_batch) >= _BULK_CHUNK_SIZE:
            session.execute(sales_line_insert_stmt, pending_sol_batch)
            pending_sol_batch.clear()
        if dn in repaired_orders:
            repaired_orders[dn]["lines"].append(
                {"line_no": r.get("line_no"), "sku": resolved_sku, "base_qty": str(r["base_qty"])}
            )
    if pending_sol_batch:
        session.execute(sales_line_insert_stmt, pending_sol_batch)
        pending_sol_batch.clear()
    for upd_oid in sorted(updated_existing_oids):
        session.execute(
            text(
                "UPDATE std_sales_orders SET corrected_at = now()"
                " WHERE tenant_id = :t AND order_id = :o"
            ),
            {"t": t, "o": upd_oid},
        )
    if reimport_audit_events:
        _raw_insert(
            session,
            t,
            batch_id,
            "order_reimport_update",
            {"correction_batch_id": batch_id, "events": reimport_audit_events},
        )
        if summary is not None:
            for ev in reimport_audit_events:
                summary.backfill_diffs.append(
                    f"std_sales_order_lines/{ev['doc_no']}/{ev['sku']} {ev['action']}"
                )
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
    incoming_return_lines: dict[str, list[dict[str, Any]]] = {}
    for ret_line in pkg.tables.get("return_lines", []):
        incoming_return_lines.setdefault(str(ret_line["doc_no"]), []).append(ret_line)
    for idx, r in enumerate(pkg.tables.get("returns", [])):
        dn = str(r["doc_no"])
        customer = _resolve_customer_for_doc(directory, src, r)
        if customer.customer_id is None:
            detail = f"退货单 {dn} {customer.detail()}"
            if not quarantine_unresolved:
                raise ImportRejected(detail)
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
                reason_detail=detail,
                raw_payload=r,
                affected_amount_cents=None,
                summary=summary,
            )
            continue
        rid, skipped = _upsert_return_header(
            session, t, src, batch_id, r, customer.customer_id, incoming_return_lines.get(dn, [])
        )
        if skipped:
            _record_skip("returns")
            prior_bid = _check_existing_empty_header(
                session,
                t,
                header_table="std_returns",
                id_col="return_id",
                line_table="std_return_lines",
                doc_id=rid,
                has_incoming_lines=(dn in incoming_return_lines),
            )
            if prior_bid is not None:
                repaired_returns[dn] = {"header_id": rid, "prior_batch_id": prior_bid, "lines": []}
            else:
                skipped_returns.add(dn)
        return_ids[dn] = rid
        return_dates[dn] = _to_date_str(r["business_date"], "returns.business_date")

    for dn, rid, bd in session.execute(
        text("SELECT doc_no, return_id, business_date FROM std_returns WHERE tenant_id = :t"),
        {"t": t},
    ).all():
        return_ids.setdefault(str(dn), int(rid))
        return_dates.setdefault(str(dn), str(bd)[:10])

    erp_return_costs_map: dict[tuple[str, str], int] = {}
    for kind, doc in pkg.extra_raw_docs:
        if kind != "erp_return_cost" or not isinstance(doc, Mapping):
            continue
        rc_doc_no = str(doc.get("doc_no") or "").strip()
        rc_lines = doc.get("lines")
        if not rc_doc_no or not isinstance(rc_lines, Mapping):
            continue
        for ln_key, ln_val in rc_lines.items():
            if ln_val in (None, ""):
                continue
            erp_return_costs_map[(rc_doc_no, str(ln_key))] = int(
                Decimal(str(ln_val)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            )

    for idx, r in enumerate(_assign_ordinal_if_missing(pkg.tables.get("return_lines", []))):
        dn = str(r["doc_no"])
        if dn in skipped_returns:
            # WO-72: 原位重导（allow_confirmed_update）或补录时同步回填退货行 erp_cost_amount_cents
            raw_ec = r.get("erp_cost_amount_cents")
            new_ec: int | None = None
            if raw_ec not in (None, ""):
                new_ec = int(Decimal(str(raw_ec)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            else:
                new_ec = erp_return_costs_map.get((dn, str(r.get("line_no") or "")))
            if (
                new_ec is not None
                and dn in return_ids
                and _has_wo58_std_column(session, "std_return_lines.erp_cost_amount_cents")
            ):
                where_guard = (
                    "erp_cost_amount_cents IS DISTINCT FROM :ec"
                    if allow_confirmed_update
                    else "erp_cost_amount_cents IS NULL"
                )
                session.execute(
                    text(
                        "UPDATE std_return_lines"
                        " SET erp_cost_amount_cents = :ec"
                        " WHERE tenant_id = :t AND return_id = :rid"
                        "   AND COALESCE(source_line_no, '') = :sln"
                        f"   AND {where_guard}"
                    ),
                    {
                        "t": t,
                        "rid": return_ids[dn],
                        "sln": str(r.get("line_no") or ""),
                        "ec": new_ec,
                    },
                )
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
        pid = _product_id(session, t, resolved_sku, prod_cache, allow_missing=quarantine_unresolved)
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
            erp_cost_amount_cents=erp_return_costs_map.get((dn, str(r.get("line_no") or ""))),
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
        cid = _required_customer(directory, src, r, "收款单")
        p_bd = _to_date_str(r["business_date"], "payments.business_date")
        p_pa = _row_posted_at(r, p_bd)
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
                "bd": p_bd,
                "pa": p_pa,
                "c": cid,
                "amt": parse_cents(r["amount"], "amount"),
                "b": batch_id,
            },
        ).scalar()
        if pay_id is None:
            stored = session.execute(
                text("SELECT source_system, customer_id FROM std_payments"
                     " WHERE tenant_id=:t AND doc_no=:doc"),
                {"t": t, "doc": r["doc_no"]},
            ).one()
            if tuple(stored) != (src, cid):
                raise ImportRejected(f"收款单 {r['doc_no']} 客户或来源冲突，原单待核")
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
        delivery_dates[dn] = _to_date_str(r["business_date"], "deliveries.business_date")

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
        pid = _product_id(session, t, resolved_sku, prod_cache, allow_missing=quarantine_unresolved)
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

    editions = SnapshotEditions(session, pkg, batch_id)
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

    # 同日同量重抓若缺效期，保留原凭据。结存或可用量一旦变化，不沿用旧批次数量。
    keep_expiry = (
        "EXCLUDED.expiry_date IS NULL"
        " AND (EXCLUDED.expiry_lots IS NULL OR EXCLUDED.expiry_lots = '[]'::jsonb)"
        " AND (old.on_hand, old.allocated, old.available) IS NOT DISTINCT FROM"
        " (EXCLUDED.on_hand, EXCLUDED.allocated, EXCLUDED.available)"
    )
    same_qty = (
        "(old.on_hand, old.allocated, old.available) IS NOT DISTINCT FROM"
        " (EXCLUDED.on_hand, EXCLUDED.allocated, EXCLUDED.available)"
    )
    keep_cost = (
        "EXCLUDED.cost_source IS NULL"
        " AND EXCLUDED.book_value_cents IS NULL"
        " AND EXCLUDED.unit_cost_cents IS NULL"
        f" AND {same_qty}"
    )
    incoming_no_cost = "EXCLUDED.book_value_cents IS NULL AND EXCLUDED.unit_cost_cents IS NULL"
    for r in pkg.tables.get("inventory_snapshots", []):
        pid = _product_id(session, t, r["sku"], prod_cache)
        if pid is None:
            raise ImportRejected(f"库存快照引用了不存在的商品: {r['sku']}")
        inv_day = _to_date_str(r["snapshot_date"], "inventory_snapshots.snapshot_date")
        warehouse_id = _warehouse_id(r["warehouse_name"])
        inv_scope = editions.add("inventory", inv_day, r, f"{warehouse_id}/{pid}", None)
        av_raw = r.get("available")
        av_val: Decimal | None = (
            parse_qty(av_raw, "available") if av_raw not in (None, "") else None
        )
        bv_raw = r.get("book_value")
        bv_val: int | None = (
            parse_cents(bv_raw, "inventory_snapshots.book_value")
            if bv_raw not in (None, "")
            else None
        )
        uc_raw = r.get("unit_cost")
        uc_val: int | None = (
            parse_cents(uc_raw, "inventory_snapshots.unit_cost")
            if uc_raw not in (None, "")
            else None
        )
        cs_raw = str(r.get("cost_source") or "").strip() or None
        is_mtime_fallback = str(r.get("snapshot_date_source") or "") == "mtime_fallback"
        if is_mtime_fallback:
            snap_conflict_clause = (
                " ON CONFLICT (tenant_id, snapshot_date, warehouse_id, product_id) DO NOTHING"
                " RETURNING (xmax = 0) AS inserted"
            )
        else:
            snap_conflict_clause = (
                " ON CONFLICT (tenant_id, snapshot_date, warehouse_id, product_id)"
                " DO UPDATE SET on_hand = EXCLUDED.on_hand, allocated = EXCLUDED.allocated,"
                " batch_id=EXCLUDED.batch_id, source_system=EXCLUDED.source_system,"
                " cutoff_at=EXCLUDED.cutoff_at, snapshot_scope=EXCLUDED.snapshot_scope,"
                " legacy_scope=false,"
                "               available = EXCLUDED.available,"
                f" expiry_date = CASE WHEN {keep_expiry} THEN old.expiry_date"
                "                    ELSE EXCLUDED.expiry_date END,"
                f" expiry_lots = CASE WHEN {keep_expiry} THEN old.expiry_lots"
                "                    ELSE EXCLUDED.expiry_lots END,"
                " book_value_cents = CASE"
                "   WHEN EXCLUDED.cost_source IN ('missing', 'conflict') THEN NULL"
                "   WHEN EXCLUDED.book_value_cents IS NOT NULL THEN EXCLUDED.book_value_cents"
                f"   WHEN {keep_cost} THEN old.book_value_cents"
                "   ELSE NULL END,"
                " unit_cost_cents = CASE"
                "   WHEN EXCLUDED.cost_source IN ('missing', 'conflict') THEN NULL"
                "   WHEN EXCLUDED.unit_cost_cents IS NOT NULL THEN EXCLUDED.unit_cost_cents"
                f"   WHEN {keep_cost} THEN old.unit_cost_cents"
                "   ELSE NULL END,"
                " cost_source = CASE"
                "   WHEN EXCLUDED.cost_source IN ('missing', 'conflict')"
                "     THEN EXCLUDED.cost_source"
                "   WHEN EXCLUDED.cost_source IS NOT NULL THEN EXCLUDED.cost_source"
                f"   WHEN {keep_cost} THEN old.cost_source"
                f"   WHEN {incoming_no_cost} THEN 'missing'"
                "   ELSE NULL END"
                " WHERE (EXCLUDED.cutoff_at, EXCLUDED.batch_id) >= "
                "       (old.cutoff_at, COALESCE(old.batch_id,0))"
                " RETURNING (xmax = 0) AS inserted"
            )
        was_inserted = session.execute(
            text(
                "INSERT INTO std_inventory_snapshots AS old"
                " (tenant_id, snapshot_date, warehouse_id, product_id,"
                "  on_hand, allocated, available, expiry_date, expiry_lots,"
                "  book_value_cents, unit_cost_cents, cost_source,"
                "  batch_id, source_system, cutoff_at, snapshot_scope)"
                " VALUES (:t, :sd, :w, :p, :oh, :al, :av, :exp, CAST(:lots AS jsonb),"
                "         :bv, :uc, :cs, :b, :src, :cut, :scope)" + snap_conflict_clause
            ),
            {
                "t": t,
                "sd": inv_day,
                "w": warehouse_id,
                "b": batch_id,
                "src": src,
                "cut": pkg.data_cutoff_at,
                "scope": inv_scope,
                "p": pid,
                "oh": parse_qty(r["on_hand"], "on_hand"),
                "al": parse_qty(r["allocated"], "allocated")
                if r.get("allocated") not in (None, "")
                else Decimal(0),
                "av": av_val,
                "lots": (
                    json.dumps(
                        [
                            (
                                {
                                    lk: (
                                        None
                                        if (
                                            lk
                                            in {
                                                "on_hand",
                                                "qty",
                                                "available",
                                                "allocated",
                                                "unit_cost",
                                                "unit_cost_cents",
                                                "expiry_date",
                                                "production_date",
                                            }
                                            and isinstance(lv, str)
                                            and lv.strip() == ""
                                        )
                                        else lv
                                    )
                                    for lk, lv in lot_item.items()
                                }
                                if isinstance(lot_item, dict)
                                else lot_item
                            )
                            for lot_item in r["expiry_lots"]
                        ]
                        if isinstance(r["expiry_lots"], list)
                        else r["expiry_lots"]
                    )
                    if r.get("expiry_lots") is not None
                    else None
                ),
                "exp": _to_optional_date_str(
                    r.get("expiry_date"), "inventory_snapshots.expiry_date"
                ),
                "bv": bv_val,
                "uc": uc_val,
                "cs": cs_raw,
            },
        ).scalar()
        if not was_inserted:
            _record_skip("inventory_snapshots")
    def _opt_nonneg_cents(row: Mapping[str, Any], key: str, label: str) -> int | None:
        raw = row.get(key)
        if raw in (None, ""):
            return None
        val = parse_cents(raw, label)
        if val < 0:
            raise ImportRejected(f"{label} 不允许为负数: {raw!r}")
        return val

    for r in pkg.tables.get("ar_snapshots", []):
        cid = _required_customer(directory, src, r, "应收快照")
        ar_bal = parse_cents(r["balance"], "balance")
        ar_day = _to_date_str(r["snapshot_date"], "ar_snapshots.snapshot_date")
        ar_scope = editions.add("ar", ar_day, r, str(cid), ar_bal)
        b0 = _opt_nonneg_cents(r, "bucket_0_30", "ar_snapshots.bucket_0_30")
        b1 = _opt_nonneg_cents(r, "bucket_31_60", "ar_snapshots.bucket_31_60")
        b2 = _opt_nonneg_cents(r, "bucket_61_90", "ar_snapshots.bucket_61_90")
        b3 = _opt_nonneg_cents(r, "bucket_91_plus", "ar_snapshots.bucket_91_plus")
        bu = _opt_nonneg_cents(r, "bucket_unknown", "ar_snapshots.bucket_unknown")
        cred = _opt_nonneg_cents(r, "credit_balance", "ar_snapshots.credit_balance")
        any_aging = any(x is not None for x in (b0, b1, b2, b3, bu, cred))
        explicit_aging_src = str(r.get("aging_source") or "").strip().lower() or None
        if explicit_aging_src not in (None, "erp_native", "missing", "conflict"):
            raise ImportRejected(f"ar_snapshots.aging_source 非法: {explicit_aging_src!r}")
        if not any_aging:
            aging_src = explicit_aging_src if explicit_aging_src == "conflict" else "missing"
        else:
            core_all = all(x is not None for x in (b0, b1, b2, b3))
            if core_all:
                bu_eff = bu if bu is not None else 0
                cred_eff = cred if cred is not None else 0
                reconciles = (
                    (b0 or 0) + (b1 or 0) + (b2 or 0) + (b3 or 0) + bu_eff - cred_eff == ar_bal
                )
                if reconciles and explicit_aging_src != "conflict":
                    bu = bu_eff
                    cred = cred_eff
                    aging_src = "erp_native"
                else:
                    aging_src = "conflict"
            else:
                aging_src = "conflict"

        ov1 = _opt_nonneg_cents(r, "overdue_1_30", "ar_snapshots.overdue_1_30")
        ov2 = _opt_nonneg_cents(r, "overdue_31_60", "ar_snapshots.overdue_31_60")
        ov3 = _opt_nonneg_cents(r, "overdue_61_plus", "ar_snapshots.overdue_61_plus")
        ovu = _opt_nonneg_cents(r, "overdue_unknown", "ar_snapshots.overdue_unknown")
        any_overdue = any(x is not None for x in (ov1, ov2, ov3, ovu))
        explicit_ov_src = str(r.get("overdue_source") or "").strip().lower() or None
        if explicit_ov_src not in (None, "erp_native", "term_derived", "missing", "conflict"):
            raise ImportRejected(f"ar_snapshots.overdue_source 非法: {explicit_ov_src!r}")
        if not any_overdue:
            overdue_src = explicit_ov_src if explicit_ov_src == "conflict" else "missing"
        else:
            # Z-P1-07：合同逾期四档必须全非空且合计不超过可用应收毛额才可标 erp_native/term_derived
            all_ov_present = all(x is not None for x in (ov1, ov2, ov3, ovu))
            if not all_ov_present:
                overdue_src = "conflict"
            else:
                ov_sum = (ov1 or 0) + (ov2 or 0) + (ov3 or 0) + (ovu or 0)
                max_allowed = max(ar_bal, 0) + (cred or 0)
                if ov_sum > max_allowed or explicit_ov_src == "conflict":
                    overdue_src = "conflict"
                elif explicit_ov_src in ("erp_native", "term_derived"):
                    overdue_src = explicit_ov_src
                else:
                    overdue_src = "erp_native"

        editions.overdue[ar_day, str(cid)] = sum(v or 0 for v in (ov1, ov2, ov3))
        ar_inserted = session.execute(
            text(
                "INSERT INTO std_ar_snapshots AS old"
                " (tenant_id, snapshot_date, customer_id, balance_cents, snapshot_scope,"
                "  bucket_0_30_cents, bucket_31_60_cents, bucket_61_90_cents,"
                "  bucket_91_plus_cents, bucket_unknown_cents, credit_balance_cents,"
                "  overdue_1_30_cents, overdue_31_60_cents, overdue_61_plus_cents,"
                "  overdue_unknown_cents, aging_source, overdue_source, batch_id,"
                "  source_system, cutoff_at)"
                " VALUES (:t, :sd, :c, :bal, :scope,"
                "         :b0, :b1, :b2, :b3, :bu, :cred,"
                "         :ov1, :ov2, :ov3, :ovu, :asrc, :osrc, :b, :src, :cut)"
                " ON CONFLICT (tenant_id, snapshot_date, customer_id)"
                " DO UPDATE SET balance_cents = EXCLUDED.balance_cents,"
                "               batch_id=EXCLUDED.batch_id,source_system=EXCLUDED.source_system,"
                "               cutoff_at=EXCLUDED.cutoff_at,legacy_scope=false,"
                "               snapshot_scope = EXCLUDED.snapshot_scope,"
                "               bucket_0_30_cents = EXCLUDED.bucket_0_30_cents,"
                "               bucket_31_60_cents = EXCLUDED.bucket_31_60_cents,"
                "               bucket_61_90_cents = EXCLUDED.bucket_61_90_cents,"
                "               bucket_91_plus_cents = EXCLUDED.bucket_91_plus_cents,"
                "               bucket_unknown_cents = EXCLUDED.bucket_unknown_cents,"
                "               credit_balance_cents = EXCLUDED.credit_balance_cents,"
                "               overdue_1_30_cents = EXCLUDED.overdue_1_30_cents,"
                "               overdue_31_60_cents = EXCLUDED.overdue_31_60_cents,"
                "               overdue_61_plus_cents = EXCLUDED.overdue_61_plus_cents,"
                "               overdue_unknown_cents = EXCLUDED.overdue_unknown_cents,"
                "               aging_source = EXCLUDED.aging_source,"
                "               overdue_source = EXCLUDED.overdue_source,"
                "               synced_at = now()"
                " WHERE (EXCLUDED.cutoff_at, EXCLUDED.batch_id) >="
                "       (old.cutoff_at, COALESCE(old.batch_id,0))"
                " RETURNING (xmax = 0) AS inserted"
            ),
            {
                "t": t,
                "sd": ar_day,
                "b": batch_id,
                "src": src,
                "cut": pkg.data_cutoff_at,
                "c": cid,
                "bal": ar_bal,
                "scope": ar_scope,
                "b0": b0,
                "b1": b1,
                "b2": b2,
                "b3": b3,
                "bu": bu,
                "cred": cred,
                "ov1": ov1,
                "ov2": ov2,
                "ov3": ov3,
                "ovu": ovu,
                "asrc": aging_src,
                "osrc": overdue_src,
            },
        ).scalar()
        if not ar_inserted:
            _record_skip("ar_snapshots")

    for r in pkg.tables.get("ap_snapshots", []):
        sup_name = str(r.get("supplier_name") or "").strip()
        if not sup_name:
            raise ImportRejected("ap_snapshots.supplier_name 不能为空")
        sup_code_raw = str(r.get("supplier_code") or "").strip()
        sup_code = (
            sup_code_raw
            if sup_code_raw
            else f"SUP-{hashlib.sha1(sup_name.encode('utf-8')).hexdigest()[:12]}"
        )
        ap_bal = parse_cents(r["balance"], "ap_snapshots.balance")
        ap_day = _to_date_str(r["snapshot_date"], "ap_snapshots.snapshot_date")
        ap_scope = editions.add("ap", ap_day, r, sup_code, ap_bal)
        pay_raw = _opt_nonneg_cents(r, "payable", "ap_snapshots.payable")
        pre_raw = _opt_nonneg_cents(r, "prepayment", "ap_snapshots.prepayment")
        gross_conflict = False
        if pay_raw is None and pre_raw is None:
            pay_val: int | None = None
            pre_val: int | None = None
        elif pay_raw is not None and pre_raw is not None and (pay_raw - pre_raw) == ap_bal:
            pay_val = pay_raw
            pre_val = pre_raw
        else:
            # 毛额单边缺失或与净余额不平：不得倒推，毛额留空并标 conflict
            pay_val = None
            pre_val = None
            gross_conflict = True

        due_ov = _opt_nonneg_cents(r, "overdue", "ap_snapshots.overdue")
        due_7 = _opt_nonneg_cents(r, "due_7d", "ap_snapshots.due_7d")
        due_30 = _opt_nonneg_cents(r, "due_30d", "ap_snapshots.due_30d")
        due_later = _opt_nonneg_cents(r, "due_later", "ap_snapshots.due_later")
        due_unk = _opt_nonneg_cents(r, "due_unknown", "ap_snapshots.due_unknown")
        any_due = any(x is not None for x in (due_ov, due_7, due_30, due_later, due_unk))
        explicit_mat_src = str(r.get("maturity_source") or "").strip().lower() or None
        if explicit_mat_src not in (None, "erp_native", "missing", "conflict"):
            raise ImportRejected(f"ap_snapshots.maturity_source 非法: {explicit_mat_src!r}")
        if gross_conflict or explicit_mat_src == "conflict":
            mat_src = "conflict"
        elif not any_due:
            mat_src = "missing"
        elif pay_val is not None and all(x is not None for x in (due_ov, due_7, due_30, due_later)):
            due_unk_eff = due_unk if due_unk is not None else 0
            due_sum = (
                (due_ov or 0)
                + (due_7 or 0)
                + (due_30 or 0)
                + (due_later or 0)
                + due_unk_eff
            )
            if due_sum == pay_val:
                due_unk = due_unk_eff
                mat_src = "erp_native"
            else:
                mat_src = "conflict"
        else:
            mat_src = "conflict"

        party_key = str(r.get("party_key") or "").strip() or None
        brand_code = str(r.get("brand_code") or "").strip() or None
        ap_inserted = session.execute(
            text(
                "INSERT INTO std_ap_snapshots AS old"
                " (tenant_id, snapshot_date, snapshot_scope, supplier_code, supplier_name,"
                "  party_key, brand_code, balance_cents, payable_cents, prepayment_cents,"
                "  overdue_cents, due_7d_cents, due_30d_cents, due_later_cents,"
                "  due_unknown_cents, maturity_source, batch_id, source_system, cutoff_at)"
                " VALUES (:t, :sd, :scope, :scode, :sname,"
                "         :pkey, :brand, :bal, :pay, :pre,"
                "         :dov, :d7, :d30, :dlater, :dunk, :msrc, :b, :src, :cut)"
                " ON CONFLICT (tenant_id, snapshot_date, supplier_code)"
                " DO UPDATE SET snapshot_scope = EXCLUDED.snapshot_scope,"
                "               source_system=EXCLUDED.source_system,"
                "               cutoff_at=EXCLUDED.cutoff_at,legacy_scope=false,"
                "               supplier_name = EXCLUDED.supplier_name,"
                "               party_key = EXCLUDED.party_key,"
                "               brand_code = EXCLUDED.brand_code,"
                "               balance_cents = EXCLUDED.balance_cents,"
                "               payable_cents = EXCLUDED.payable_cents,"
                "               prepayment_cents = EXCLUDED.prepayment_cents,"
                "               overdue_cents = EXCLUDED.overdue_cents,"
                "               due_7d_cents = EXCLUDED.due_7d_cents,"
                "               due_30d_cents = EXCLUDED.due_30d_cents,"
                "               due_later_cents = EXCLUDED.due_later_cents,"
                "               due_unknown_cents = EXCLUDED.due_unknown_cents,"
                "               maturity_source = EXCLUDED.maturity_source,"
                "               batch_id = EXCLUDED.batch_id,"
                "               synced_at = now()"
                " WHERE (EXCLUDED.cutoff_at, EXCLUDED.batch_id) >="
                "       (old.cutoff_at, COALESCE(old.batch_id,0))"
                " RETURNING (xmax = 0) AS inserted"
            ),
            {
                "t": t,
                "sd": ap_day,
                "src": src,
                "cut": pkg.data_cutoff_at,
                "scope": ap_scope,
                "scode": sup_code,
                "sname": sup_name,
                "pkey": party_key,
                "brand": brand_code,
                "bal": ap_bal,
                "pay": pay_val,
                "pre": pre_val,
                "dov": due_ov,
                "d7": due_7,
                "d30": due_30,
                "dlater": due_later,
                "dunk": due_unk,
                "msrc": mat_src,
                "b": batch_id,
            },
        ).scalar()
        if not ap_inserted:
            _record_skip("ap_snapshots")

    editions.publish()

    purchases: dict[str, int] = {}
    old_purchases: set[str] = set()
    repaired_purchases: dict[str, dict[str, Any]] = {}
    incoming_po_line_docs = {
        str(x.get("doc_no", "")) for x in pkg.tables.get("purchase_order_lines", [])
    }
    for r in pkg.tables.get("purchase_orders", []):
        raw_po_status = r.get("po_status")
        po_status = (
            str(raw_po_status).strip().lower() if raw_po_status not in (None, "") else "confirmed"
        )
        if po_status not in ("confirmed", "draft", "pending", "cancelled"):
            raise ImportRejected(f"采购单 {r.get('doc_no')} 非法 po_status: {raw_po_status!r}")
        po_bd = _to_date_str(r["business_date"], "purchase_orders.business_date")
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
                "business_date": po_bd,
                "t": t,
                "src": src,
                "b": batch_id,
                "posted": _row_posted_at(r, po_bd),
                "rev": _parse_bool(
                    r.get("is_reversal"), "purchase_orders.is_reversal", default=False
                ),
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
        raw_ptq = parse_qty(r["trade_qty"], "trade_qty")
        eff_ptu, eff_ptq, eff_ptp = _pack_subcent_price(
            str(r["trade_unit"]), raw_ptq, r["trade_unit_price"]
        )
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
                "trade_unit": eff_ptu,
                "trade_qty": eff_ptq,
                "price": eff_ptp,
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
            if key == "inventory_moves":
                fields["base_qty"] = parse_qty(fields["base_qty"], "inventory_moves.base_qty")
                fields["move_kind"] = str(fields["move_kind"]).strip()
                for wh_key in ("from_warehouse", "to_warehouse"):
                    if fields.get(wh_key) is not None:
                        cleaned_wh = str(fields[wh_key]).strip()
                        fields[wh_key] = cleaned_wh or None
            elif key == "stock_count_lines":
                fields["counted_qty"] = parse_qty(
                    fields["counted_qty"], "stock_count_lines.counted_qty"
                )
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
            if "business_date" in fields and fields["business_date"] not in (None, ""):
                fields["business_date"] = _to_date_str(
                    fields["business_date"], f"{key}.business_date"
                )
            if "snapshot_date" in fields and fields["snapshot_date"] not in (None, ""):
                fields["snapshot_date"] = _to_date_str(
                    fields["snapshot_date"], f"{key}.snapshot_date"
                )
            fields.update(
                tenant_id=t,
                source_system=src,
                batch_id=batch_id,
                posted_at=(
                    _row_posted_at(r, fields["business_date"])
                    if r.get("posted_at") not in (None, "") and "business_date" in fields
                    else r.get("posted_at")
                ),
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
