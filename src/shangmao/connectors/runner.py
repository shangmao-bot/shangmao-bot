"""标准接入运行器：契约预检（--dry-run）、Fail-Closed 门禁与入库衔接。"""

from __future__ import annotations

import csv
import json
import xml.etree.ElementTree as ET
import zipfile
import zlib
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from openpyxl.utils.exceptions import InvalidFileException
from sqlalchemy import text
from sqlalchemy.exc import DataError, IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from shangmao.connectors.adapters import (
    build_reconciliation_receipt,
    evaluate_official_control_total,
    is_source_integrity_ok,
    read_connector_confirmation,
    read_source_auth_status,
    run_vendor_adapter,
)
from shangmao.connectors.contract import ContractReport, evaluate_contract
from shangmao.connectors.local_mcp_demo import (
    CaptchaRequiredError,
    LocalDemoReadonlyClient,
    SyntheticLocalErpSource,
    TokenExpiredOrMissingError,
)
from shangmao.connectors.manifest import ConnectorManifest, load_manifest, validate_manifest_file
from shangmao.connectors.token_store import TokenStore
from shangmao.ingest.source_reader import SourceMapping, load_mapping, read_package
from shangmao.ingest.standard_package import PackageContractError, StandardPackage
from shangmao.ingest.tabular_importer import (
    ALL_RECONCILED_TABLES,
    CORE_RECONCILED_TABLES,
    ImportRejected,
    ImportSummary,
    import_package,
    measure_batch_db_rows,
    measure_batch_pending_quarantine,
    measure_batch_raw_rows,
    parse_cents,
    parse_qty,
)


@dataclass
class ConnectorRunResult:
    """连接器一次执行（含 --dry-run）的完整结果。"""

    report: ContractReport
    package: StandardPackage | None = None
    import_summary: ImportSummary | None = None
    skipped_subtotals: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "contract_status": self.report.contract_status,
            "blocking_errors": list(self.report.blocking_errors),
            "warnings": list(self.report.warnings),
            "contract_report": self.report.to_dict(),
            "skipped_subtotals": self.skipped_subtotals,
            "imported": self.import_summary is not None,
        }
        if self.import_summary is not None:
            payload["import_summary"] = {
                "batch_id": self.import_summary.batch_id,
                "skipped_as_duplicate": self.import_summary.skipped_as_duplicate,
                "rows_per_table": self.import_summary.rows_per_table,
                "db_rows_per_table": self.import_summary.db_rows_per_table,
                "skipped_existing_rows_per_table": (
                    self.import_summary.skipped_existing_rows_per_table
                ),
                "raw_rows_per_table": self.import_summary.raw_rows_per_table,
                "quarantined_rows_per_table": self.import_summary.quarantined_rows_per_table,
                "existing_batch_rows_per_table": self.import_summary.existing_batch_rows_per_table,
                "quarantined_rows": self.import_summary.quarantined_rows,
                "quarantine_reasons": self.import_summary.quarantine_reasons,
                "pending_quarantined_rows": self.import_summary.pending_quarantined_rows,
                "pending_quarantine_reasons": self.import_summary.pending_quarantine_reasons,
                "repaired_docs": self.import_summary.repaired_docs,
                "backfill_diffs": self.import_summary.backfill_diffs,
            }
        return payload


def build_db_reconciliation(
    *,
    batch_id: int,
    skipped_as_duplicate: bool,
    expected_rows_per_table: dict[str, int],
    raw_rows_per_table: dict[str, int],
    db_rows_per_table: dict[str, int],
    skipped_existing_rows_per_table: dict[str, int],
    pending_q_per_table: dict[str, int],
    pending_q_total: int,
    receipt: dict[str, Any],
) -> dict[str, Any]:
    """基于 PostgreSQL 实测行数与来源完整性构造统一 db_reconciliation 状态机。"""
    tracked = sorted(
        set(expected_rows_per_table)
        | {t for t in ALL_RECONCILED_TABLES if t in db_rows_per_table}
        | {t for t in ALL_RECONCILED_TABLES if t in skipped_existing_rows_per_table}
    )
    variance_per_table = {
        tbl: expected_rows_per_table.get(tbl, 0) - int(db_rows_per_table.get(tbl, 0))
        for tbl in tracked
    }
    unexplained_variance_per_table = {
        tbl: (
            expected_rows_per_table.get(tbl, 0)
            - int(db_rows_per_table.get(tbl, 0))
            - int(pending_q_per_table.get(tbl, 0))
        )
        for tbl in variance_per_table
    }
    loaded_hdr_breakdown = {
        "sales_orders": int(db_rows_per_table.get("sales_orders", 0)),
        "returns": int(db_rows_per_table.get("returns", 0)),
        "deliveries": int(db_rows_per_table.get("deliveries", 0)),
    }
    loaded_hdrs = sum(loaded_hdr_breakdown.values())
    quarantined_hdrs = sum(
        int(pending_q_per_table.get(t, 0)) for t in ("sales_orders", "returns", "deliveries")
    )
    expected_hdrs = sum(
        expected_rows_per_table.get(t, 0) for t in ("sales_orders", "returns", "deliveries")
    )
    src_hdrs = (
        receipt.get("source_totals", {}).get("unique_headers") if receipt else None
    )
    table_var_total = sum(abs(v) for v in variance_per_table.values())
    unexplained_var_total = sum(abs(v) for v in unexplained_variance_per_table.values())
    hdr_var = (
        abs(int(src_hdrs) - loaded_hdrs)
        if isinstance(src_hdrs, int)
        else abs(expected_hdrs - loaded_hdrs)
    )
    unexplained_hdr_var = (
        abs(int(src_hdrs) - loaded_hdrs - quarantined_hdrs)
        if isinstance(src_hdrs, int)
        else abs(expected_hdrs - loaded_hdrs - quarantined_hdrs)
    )
    variance_rows = max(table_var_total, hdr_var)
    unexplained_variance_rows = max(unexplained_var_total, unexplained_hdr_var)

    row_count_reconciled = variance_rows == 0 and pending_q_total == 0
    source_integrity_ok, source_integrity_reason = is_source_integrity_ok(receipt)
    reconciled = row_count_reconciled and source_integrity_ok

    if skipped_as_duplicate:
        if pending_q_total > 0:
            recon_status = "duplicate_batch_skipped_with_pending_quarantine"
        elif variance_rows > 0:
            recon_status = "variance_detected"
        elif not source_integrity_ok:
            recon_status = (
                "duplicate_batch_skipped_source_unverified"
                if source_integrity_reason == "source_unverified"
                else "source_incomplete"
            )
        else:
            recon_status = "duplicate_batch_skipped"
    else:
        if reconciled:
            recon_status = "reconciled"
        elif pending_q_total > 0 and unexplained_variance_rows == 0:
            recon_status = "quarantine_pending"
        elif variance_rows > 0:
            recon_status = "variance_detected"
        elif source_integrity_reason == "source_unverified":
            recon_status = "rows_reconciled_source_unverified"
        else:
            recon_status = "source_incomplete"

    return {
        "batch_id": batch_id,
        "status": recon_status,
        "skipped_as_duplicate": skipped_as_duplicate,
        "expected_rows_per_table": expected_rows_per_table,
        "raw_rows_per_table": raw_rows_per_table,
        "db_rows_per_table": dict(db_rows_per_table),
        "loaded_rows_per_table": dict(db_rows_per_table),
        "newly_loaded_rows_per_table": {} if skipped_as_duplicate else dict(db_rows_per_table),
        "skipped_existing_rows_per_table": dict(skipped_existing_rows_per_table),
        "quarantined_rows_per_table": dict(pending_q_per_table),
        "pending_quarantined_rows": pending_q_total,
        "variance_per_table": variance_per_table,
        "unexplained_variance_per_table": unexplained_variance_per_table,
        "header_reconciliation": {
            "source_unique_headers": src_hdrs,
            "expected_standard_headers": expected_hdrs,
            "loaded": loaded_hdr_breakdown,
            "loaded_total": loaded_hdrs,
            "quarantined_total": quarantined_hdrs,
        },
        "variance_rows": variance_rows,
        "unexplained_variance_rows": unexplained_variance_rows,
        "row_count_reconciled": row_count_reconciled,
        "source_integrity_ok": source_integrity_ok,
        "source_integrity_reason": source_integrity_reason,
        "reconciled": reconciled,
    }


def persist_batch_reconciliation_receipt(
    session: Session, tenant_id: str, batch_id: int, receipt: dict[str, Any]
) -> None:
    """持久化批次对账回执至 raw_documents（每次首导、复导或解挂刷新均留痕最新状态）。"""
    if not receipt:
        return
    session.execute(
        text(
            "INSERT INTO raw_documents (tenant_id, batch_id, doc_type, payload)"
            " VALUES (:t, :b, 'batch_reconciliation_receipt', CAST(:p AS jsonb))"
        ),
        {
            "t": tenant_id,
            "b": batch_id,
            "p": json.dumps(receipt, ensure_ascii=False, allow_nan=False),
        },
    )


def _extract_pkg_business_dates(pkg: StandardPackage) -> list[str]:
    """从标准包全部单据/快照表中提取有效业务日期列表（YYYY-MM-DD）。"""
    dates: list[str] = []
    for rows in pkg.tables.values():
        for row in rows:
            for key in ("business_date", "snapshot_date"):
                val = row.get(key)
                if val is None:
                    continue
                s = str(val).strip()
                if len(s) >= 10:
                    dates.append(s[:10])
    return dates


def _is_gift_flag(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return False
    return str(val).strip().lower() in {"true", "1", "yes", "y", "是"}


def _compute_mapped_control_yuan(rows: list[dict[str, Any]]) -> str | None:
    """按约定的行结算或合计结算粒度取整，缺价返回 None。"""
    total_cents = Decimal(0)
    for row in rows:
        if _is_gift_flag(row.get("is_free_gift")):
            continue
        raw_qty = row.get("trade_qty")
        raw_price = row.get("trade_unit_price")
        if raw_qty is None or raw_price is None:
            return None
        if (isinstance(raw_qty, str) and not raw_qty.strip()) or (
            isinstance(raw_price, str) and not raw_price.strip()
        ):
            return None
        try:
            qty = parse_qty(raw_qty, "trade_qty")
            unit_cents = parse_cents(raw_price, "trade_unit_price")
        except (ImportRejected, ValueError, ArithmeticError):
            return None
        line_cents = qty * unit_cents
        if row.get("settlement_grain") != "aggregate":
            line_cents = line_cents.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        total_cents += line_cents
    yuan = (Decimal(total_cents) / Decimal(100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"{yuan:.2f}"


def _verify_mapped_amounts(
    session: Session,
    tenant_id: str,
    batch_id: int,
    receipt: dict[str, Any],
    *,
    pending: dict[str, int],
    skipped: dict[str, int],
) -> None:
    """用本批已入账的标准行独立复核控制额，解挂和重放时同样重算。"""
    totals = receipt.get("source_totals") or {}
    if not totals.get("settlement_grain") or totals.get("official_control_total") is None:
        return
    # 挂起和跨批复用的交易行未计入当前 batch_id，不能拿部分金额与全量控制数比较。
    tracked = ("sales_orders", "sales_order_lines", "returns", "return_lines")
    has_pending = any(pending.get(k) for k in tracked)
    if has_pending or any(skipped.get(k) for k in tracked):
        totals["report_control_check"] = {
            "status": "pending_quarantine" if has_pending else "skipped_existing",
            "matched": None,
            "comparisons": [],
        }
        totals["verified_metrics"] = dict.fromkeys(("sales", "returns", "net"), False)
        return
    sales, returns = session.execute(
        text("""
            SELECT
              COALESCE((
                SELECT SUM((CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
                           * l.trade_qty * l.trade_unit_price_cents)
                FROM std_sales_orders o JOIN std_sales_order_lines l USING (order_id)
                WHERE o.tenant_id = :t AND o.batch_id = :b AND NOT l.is_free_gift
                  AND o.order_status IN ('confirmed', 'header_only')
              ), 0),
              COALESCE((
                SELECT SUM((CASE WHEN r.is_reversal THEN -1 ELSE 1 END)
                           * CASE WHEN l.line_id IS NULL THEN r.header_return_amount_cents
                                  WHEN l.is_free_gift THEN 0
                                  ELSE l.trade_qty * l.trade_unit_price_cents END)
                FROM std_returns r LEFT JOIN std_return_lines l USING (return_id)
                WHERE r.tenant_id = :t AND r.batch_id = :b AND r.return_status = 'confirmed'
              ), 0)
        """),
        {"t": tenant_id, "b": batch_id},
    ).one()
    priced = totals.get("control_return_amount_yuan") is not None
    check = evaluate_official_control_total(
        totals["official_control_total"],
        computed_sales_yuan=str(sales / 100),
        computed_return_yuan=str(returns / 100) if priced else None,
        computed_net_yuan=str((sales - returns) / 100) if priced else None,
    )
    totals["report_control_check"] = check
    verified = {c["metric"] for c in check["comparisons"] if c["matched"]}
    totals["verified_metrics"] = {
        metric: metric in verified for metric in ("sales", "returns", "net")
    }


def refresh_batch_reconciliation_receipt(
    session: Session, tenant_id: str, batch_id: int
) -> dict[str, Any] | None:
    """按数据库当前真实 std_* 与挂起表重算并刷新批次对账回执（供 replay_quarantine 调用）。"""
    latest = session.execute(
        text(
            "SELECT payload FROM raw_documents"
            " WHERE tenant_id = :t AND batch_id = :b"
            "   AND doc_type = 'batch_reconciliation_receipt'"
            " ORDER BY id DESC LIMIT 1"
        ),
        {"t": tenant_id, "b": batch_id},
    ).scalar()
    if not isinstance(latest, dict):
        return None
    receipt = dict(latest)
    prev_db = dict(receipt.get("db_reconciliation") or {})
    raw_rows = measure_batch_raw_rows(session, tenant_id, batch_id)
    expected = dict(prev_db.get("expected_rows_per_table") or {})
    if not expected:
        expected = {
            tbl: raw_rows[tbl]
            for tbl in ALL_RECONCILED_TABLES
            if tbl in raw_rows
        }
    tracked_tables = set(expected) | {t for t in ALL_RECONCILED_TABLES if t in raw_rows}
    db_rows = measure_batch_db_rows(session, tenant_id, batch_id, tables=tracked_tables)
    pending_by_table, _ = measure_batch_pending_quarantine(session, tenant_id, batch_id)
    skipped_existing = dict(prev_db.get("skipped_existing_rows_per_table") or {})
    _verify_mapped_amounts(
        session, tenant_id, batch_id, receipt, pending=pending_by_table, skipped=skipped_existing
    )
    receipt["db_reconciliation"] = build_db_reconciliation(
        batch_id=batch_id,
        skipped_as_duplicate=False,
        expected_rows_per_table=expected,
        raw_rows_per_table=raw_rows,
        db_rows_per_table=db_rows,
        skipped_existing_rows_per_table=skipped_existing,
        pending_q_per_table=pending_by_table,
        pending_q_total=sum(pending_by_table.values()),
        receipt=receipt,
    )
    persist_batch_reconciliation_receipt(session, tenant_id, batch_id, receipt)
    return receipt


def _safe_db_error_summary(exc: SQLAlchemyError) -> str:
    """提取不含敏感取值的数据库错误摘要（仅异常类型与约束名）。"""
    orig = getattr(exc, "orig", None)
    diag = getattr(orig, "diag", None)
    parts = [type(exc).__name__]
    if diag is not None and getattr(diag, "constraint_name", None):
        parts.append(str(diag.constraint_name)[:120])
    elif orig is not None:
        parts.append(type(orig).__name__)
    return " / ".join(parts)


def _finalize_import(
    report: ContractReport,
    pkg: StandardPackage | None,
    *,
    dry_run: bool,
    quarantine_unresolved: bool,
    fallback_catalog: Any,
    session: Session | None,
    skipped_subtotals: dict[str, int],
    allow_confirmed_update: bool = False,
    config_dir: Path | None = None,
) -> ConnectorRunResult:
    if dry_run or not report.allows_business_conclusions() or pkg is None:
        return ConnectorRunResult(
            report=report,
            package=pkg,
            import_summary=None,
            skipped_subtotals=skipped_subtotals,
        )
    if session is None:
        raise ValueError("非 dry-run 模式写入数据库时必须提供 session")

    try:
        with session.begin_nested():
            summary = import_package(
                session,
                pkg,
                quarantine_unresolved=quarantine_unresolved,
                fallback_catalog=fallback_catalog if quarantine_unresolved else None,
                allow_confirmed_update=allow_confirmed_update,
                config_dir=config_dir,
            )
    except (ImportRejected, PackageContractError) as exc:
        report.blocking_errors.append(f"标准包导入阻断: {exc}")
        report.contract_status = "blocked"
        report.allowed_downstream_scope = []
        return ConnectorRunResult(
            report=report,
            package=pkg,
            import_summary=None,
            skipped_subtotals=skipped_subtotals,
        )
    except (DataError, IntegrityError) as exc:
        report.blocking_errors.append(
            f"标准包入库数据库校验失败，已整批拒收: {_safe_db_error_summary(exc)}"
        )
        report.contract_status = "blocked"
        report.allowed_downstream_scope = []
        return ConnectorRunResult(
            report=report,
            package=pkg,
            import_summary=None,
            skipped_subtotals=skipped_subtotals,
        )

    active_pending_q = summary.pending_quarantined_rows
    active_q_reasons = dict(summary.pending_quarantine_reasons)
    active_q_per_table = dict(summary.pending_quarantined_rows_per_table)
    if active_pending_q > 0:
        report.contract_status = "passed_with_quarantine"
    report.quarantine_summary = {
        "quarantined_rows": active_pending_q,
        "newly_quarantined_rows": summary.quarantined_rows,
        "pending_quarantined_rows": active_pending_q,
        "reasons": active_q_reasons,
        "quarantined_rows_per_table": active_q_per_table,
        "batch_id": summary.batch_id,
        "skipped_as_duplicate": summary.skipped_as_duplicate,
    }
    tracked_reconciled = set(CORE_RECONCILED_TABLES) | {
        tbl for tbl in ALL_RECONCILED_TABLES if tbl in pkg.tables
    }
    expected_rows_per_table = {
        tbl: len(pkg.tables[tbl])
        for tbl in ALL_RECONCILED_TABLES
        if tbl in pkg.tables and tbl in tracked_reconciled
    }
    effective_loaded = (
        summary.existing_batch_rows_per_table
        if summary.skipped_as_duplicate
        else summary.db_rows_per_table
    )
    skipped_existing = dict(summary.skipped_existing_rows_per_table)
    if summary.skipped_as_duplicate and not skipped_existing:
        prev_receipt = session.execute(
            text(
                "SELECT payload FROM raw_documents"
                " WHERE tenant_id = :t AND batch_id = :b"
                "   AND doc_type = 'batch_reconciliation_receipt'"
                " ORDER BY id DESC LIMIT 1"
            ),
            {"t": pkg.tenant_id, "b": summary.batch_id},
        ).scalar()
        if isinstance(prev_receipt, dict):
            prev_db = prev_receipt.get("db_reconciliation") or {}
            if isinstance(prev_db, dict):
                skipped_existing = dict(prev_db.get("skipped_existing_rows_per_table") or {})
    _verify_mapped_amounts(
        session, pkg.tenant_id, summary.batch_id, report.reconciliation_receipt,
        pending=active_q_per_table, skipped=skipped_existing,
    )
    report.reconciliation_receipt["db_reconciliation"] = build_db_reconciliation(
        batch_id=summary.batch_id,
        skipped_as_duplicate=summary.skipped_as_duplicate,
        expected_rows_per_table=expected_rows_per_table,
        raw_rows_per_table=summary.raw_rows_per_table,
        db_rows_per_table=effective_loaded,
        skipped_existing_rows_per_table=skipped_existing,
        pending_q_per_table=active_q_per_table,
        pending_q_total=active_pending_q,
        receipt=report.reconciliation_receipt,
    )
    if report.reconciliation_receipt:
        should_persist = True
        if summary.skipped_as_duplicate:
            has_existing_receipt = bool(
                session.execute(
                    text(
                        "SELECT 1 FROM raw_documents"
                        " WHERE tenant_id = :t AND batch_id = :b"
                        "   AND doc_type = 'batch_reconciliation_receipt'"
                        " LIMIT 1"
                    ),
                    {"t": pkg.tenant_id, "b": summary.batch_id},
                ).scalar()
            )
            should_persist = not has_existing_receipt
        if should_persist:
            persist_batch_reconciliation_receipt(
                session, pkg.tenant_id, summary.batch_id, report.reconciliation_receipt
            )
    return ConnectorRunResult(
        report=report,
        package=pkg,
        import_summary=summary,
        skipped_subtotals=skipped_subtotals,
    )


def run_file_import_connector(
    manifest_path: Path,
    *,
    source_dir: Path,
    tenant_id: str,
    dry_run: bool = False,
    quarantine_unresolved: bool = False,
    selected_tables: list[str] | None = None,
    source_system: str | None = None,
    session: Session | None = None,
    instance_dir: Path | None = None,
    allow_confirmed_update: bool = False,
) -> ConnectorRunResult:
    """运行路线 A（file_import）连接器：校验、读包、契约门禁、按需入库。"""
    pre_errors: list[str] = []
    warnings: list[str] = []
    manifest: ConnectorManifest
    try:
        manifest, warnings = validate_manifest_file(manifest_path)
    except (OSError, ValueError) as exc:
        manifest = load_manifest(manifest_path)
        pre_errors.append(f"清单或映射校验失败: {exc}")

    if manifest.mode != "file_import":
        pre_errors.append(f"连接器 {manifest.connector_id} 模式为 {manifest.mode}，非 file_import")

    pkg: StandardPackage | None = None
    skipped: dict[str, int] = {}
    mapping: SourceMapping | None = None
    source_diagnostics: list[dict[str, Any]] = []
    capability_disclosure: list[str] = []
    reconciliation_receipt: dict[str, Any] = {}
    if not pre_errors and manifest.entrypoint.adapter is not None:
        try:
            ares = run_vendor_adapter(
                manifest.entrypoint.adapter,
                source_dir=source_dir,
                tenant_id=tenant_id,
                manifest=manifest,
                instance_dir=instance_dir,
            )
            pkg = ares.package
            pre_errors.extend(ares.pre_errors)
            warnings.extend(ares.warnings)
            source_diagnostics = ares.source_diagnostics
            capability_disclosure = ares.capability_disclosure
            reconciliation_receipt = ares.reconciliation_receipt
        except (
            OSError,
            ValueError,
            ArithmeticError,
            KeyError,
            csv.Error,
            ET.ParseError,
            zlib.error,
            EOFError,
            zipfile.BadZipFile,
            InvalidFileException,
        ) as exc:
            err_msg = (
                f"适配器 {manifest.entrypoint.adapter} 解析来源失败"
                f"（{type(exc).__name__}）: {exc}"
            )
            pre_errors.append(err_msg)
            source_diagnostics = [
                {
                    "source": manifest.entrypoint.adapter,
                    "status": "error",
                    "detail": err_msg,
                }
            ]
            confirm_meta = read_connector_confirmation(instance_dir, manifest.connector_id)
            reconciliation_receipt = build_reconciliation_receipt(
                source_dir=source_dir if source_dir.exists() else Path(source_dir),
                vendor=manifest.system_code,
                connector_id=manifest.connector_id,
                tenant_id=tenant_id,
                account_name=str(confirm_meta.get("account_name") or "").strip() or None,
                files_read=[],
                business_dates=[],
                cutoff_at="",
                source_totals={
                    "integrity_status": "adapter_error",
                    "integrity_note": err_msg,
                },
                ingestion_breakdown={},
                coverage_and_gaps={},
                business_confirmations=confirm_meta,
            )
    elif not pre_errors:
        if manifest.entrypoint.mapping_file is None:
            pre_errors.append(f"连接器 {manifest.connector_id} 缺少 mapping_file 配置")
        else:
            mapping_path = (manifest_path.parent / manifest.entrypoint.mapping_file).resolve()
            try:
                auth_ok, auth_diags, auth_errs, source_meta = read_source_auth_status(source_dir)
                source_diagnostics.extend(auth_diags)
                if not auth_ok:
                    pre_errors.extend(auth_errs)
                else:
                    mapping = load_mapping(mapping_path)
                    pkg, skipped = read_package(
                        source_dir,
                        mapping,
                        tenant_id,
                        selected_tables or [],
                        source_system=source_system or manifest.system_code,
                        defer_catalog_check=quarantine_unresolved,
                        settlement_grain=source_meta.get("settlement_grain", "line"),
                    )
                    source_diagnostics.extend(
                        {
                            "source": tbl,
                            "status": "ok" if rows else "zero_rows_filtered",
                            "detail": f"读取 {len(rows)} 行",
                        }
                        for tbl, rows in pkg.tables.items()
                    )
                    computed_sales_yuan: str | None = None
                    computed_return_yuan: str | None = None
                    if "sales_order_lines" in pkg.tables:
                        so_rows = pkg.tables["sales_order_lines"]
                        if so_rows or not pkg.tables.get("sales_orders"):
                            computed_sales_yuan = _compute_mapped_control_yuan(so_rows)
                    ret_headers = pkg.tables.get("returns", [])
                    ret_rows = pkg.tables.get("return_lines", [])
                    pending = [r for r in ret_headers if r.get("return_status") == "pending"]
                    if pending:
                        source_diagnostics.append({
                            "source": "returns", "status": "partial_grain",
                            "detail": f"{len(pending)} 张退单无明细且无金额，退货及净销售待核",
                        })
                    elif "returns" in pkg.tables:
                        with_lines = {row["doc_no"] for row in ret_rows}
                        header_only = [
                            {"trade_qty": "1", "trade_unit_price": ret["header_return_amount"]}
                            for ret in ret_headers if ret["doc_no"] not in with_lines
                        ]
                        computed_return_yuan = _compute_mapped_control_yuan(
                            [*ret_rows, *header_only]
                        )
                    official_ctrl = source_meta.get("official_control_total")
                    ctrl_check = evaluate_official_control_total(
                        official_ctrl,
                        computed_sales_yuan=computed_sales_yuan,
                        computed_return_yuan=computed_return_yuan,
                    )
                    if ctrl_check["status"] == "mismatch":
                        mapped_integrity = "control_total_mismatch"
                        pre_errors.append(str(ctrl_check["note"]))
                    elif pending:
                        mapped_integrity = "incomplete_coverage"
                    elif ctrl_check["status"] == "matched":
                        mapped_integrity = "verified"
                    else:
                        mapped_integrity = "integrity_unverified"
                    confirm_meta = read_connector_confirmation(instance_dir, manifest.connector_id)
                    account_name = (
                        str(
                            source_meta.get("account")
                            or confirm_meta.get("account_name")
                            or ""
                        ).strip()
                        or None
                    )
                    files_read_meta = [
                        {
                            "file": mapping[tbl].file if tbl in mapping else f"{tbl}.csv",
                            "sheet_name": mapping[tbl].sheet if tbl in mapping else None,
                            "grain": tbl,
                            "raw_row_count": len(rows),
                            "skipped_subtotals": int(skipped.get(tbl, 0)),
                            "status": "ok" if rows else "zero_rows_filtered",
                        }
                        for tbl, rows in pkg.tables.items()
                    ]
                    reconciliation_receipt = build_reconciliation_receipt(
                        source_dir=source_dir,
                        vendor=manifest.system_code,
                        connector_id=manifest.connector_id,
                        tenant_id=tenant_id,
                        account_name=account_name,
                        files_read=files_read_meta,
                        business_dates=_extract_pkg_business_dates(pkg),
                        cutoff_at=pkg.data_cutoff_at,
                        source_totals={
                            "unique_headers": (
                                len(pkg.tables.get("sales_orders", []))
                                + len(pkg.tables.get("returns", []))
                                + len(pkg.tables.get("deliveries", []))
                            ),
                            "rows_per_table": {k: len(v) for k, v in pkg.tables.items()},
                            "control_sales_amount_yuan": computed_sales_yuan,
                            "control_return_amount_yuan": computed_return_yuan,
                            "official_control_total": official_ctrl,
                            "official_control_check": ctrl_check,
                            "settlement_grain": source_meta.get("settlement_grain", "line"),
                            "reconciliation_scope": (
                                "sales_only" if "returns" not in pkg.tables else "sales_and_returns"
                            ),
                            "integrity_status": mapped_integrity,
                            "integrity_note": str(ctrl_check["note"]),
                        },
                        ingestion_breakdown={
                            "skipped_subtotals": sum(int(v) for v in skipped.values()),
                            "pending_return_headers": len(pending),
                        },
                        coverage_and_gaps={
                            "missing_pages": [],
                            "page_count_reconciled": "unavailable",
                            "missing_tables": (
                                ["returns"]
                                if ("sales_orders" in pkg.tables and "returns" not in pkg.tables)
                                else []
                            ),
                        },
                        business_confirmations=confirm_meta,
                    )
            except (ImportRejected, PackageContractError) as exc:
                pre_errors.append(f"来源包契约校验阻断: {exc}")
            except (
                OSError,
                ValueError,
                ArithmeticError,
                KeyError,
                csv.Error,
                ET.ParseError,
                zlib.error,
                EOFError,
                zipfile.BadZipFile,
                InvalidFileException,
            ) as exc:
                pre_errors.append(f"读取来源文件失败（{type(exc).__name__}）: {exc}")

    report = evaluate_contract(
        pkg,
        manifest=manifest,
        tenant_id=tenant_id,
        dry_run=dry_run,
        pre_errors=pre_errors,
        warnings=warnings,
        source_diagnostics=source_diagnostics,
        capability_disclosure=capability_disclosure,
        reconciliation_receipt=reconciliation_receipt,
    )
    return _finalize_import(
        report,
        pkg,
        dry_run=dry_run,
        quarantine_unresolved=quarantine_unresolved,
        fallback_catalog=mapping.catalog if mapping is not None else None,
        session=session,
        skipped_subtotals=skipped,
        allow_confirmed_update=allow_confirmed_update,
        config_dir=instance_dir,
    )


def run_local_mcp_demo_connector(
    manifest_path: Path,
    *,
    instance_dir: Path,
    tenant_id: str,
    dry_run: bool = False,
    quarantine_unresolved: bool = False,
    include_unconfirmed_sku: bool = False,
    source: SyntheticLocalErpSource | None = None,
    session: Session | None = None,
    allow_confirmed_update: bool = False,
) -> ConnectorRunResult:
    """运行路线 E（local_mcp）参考样板连接器。"""
    manifest = load_manifest(manifest_path)
    pre_errors: list[str] = []
    if manifest.mode != "local_mcp":
        pre_errors.append(f"连接器 {manifest.connector_id} 模式为 {manifest.mode}，非 local_mcp")

    pkg: StandardPackage | None = None
    if not pre_errors:
        store = TokenStore(instance_dir, subdir=manifest.security.token_store_dir)
        src = source or SyntheticLocalErpSource(include_unconfirmed_sku=include_unconfirmed_sku)
        client = LocalDemoReadonlyClient(
            source=src,
            token_store=store,
            connector_id=manifest.connector_id,
            max_pages=manifest.security.max_pages,
            request_interval_ms=manifest.security.request_interval_ms,
        )
        try:
            pkg = client.export_standard_package(tenant_id)
        except (CaptchaRequiredError, TokenExpiredOrMissingError, ValueError) as exc:
            pre_errors.append(str(exc))

    confirm_meta = read_connector_confirmation(instance_dir, manifest.connector_id)
    mcp_receipt: dict[str, Any] = {}
    if pkg is not None:
        mcp_sales_yuan = (
            _compute_mapped_control_yuan(pkg.tables["sales_order_lines"])
            if "sales_order_lines" in pkg.tables
            else None
        )
        mcp_receipt = build_reconciliation_receipt(
            source_dir=instance_dir,
            vendor=manifest.system_code,
            connector_id=manifest.connector_id,
            tenant_id=tenant_id,
            account_name=str(confirm_meta.get("account_name") or "").strip() or None,
            files_read=[],
            business_dates=_extract_pkg_business_dates(pkg),
            cutoff_at=pkg.data_cutoff_at,
            source_totals={
                "unique_headers": (
                    len(pkg.tables.get("sales_orders", []))
                    + len(pkg.tables.get("returns", []))
                    + len(pkg.tables.get("deliveries", []))
                ),
                "rows_per_table": {k: len(v) for k, v in pkg.tables.items()},
                "control_sales_amount_yuan": mcp_sales_yuan,
                "integrity_status": "integrity_unverified",
            },
            ingestion_breakdown={},
            coverage_and_gaps={"missing_pages": [], "page_count_reconciled": "unavailable"},
            business_confirmations=confirm_meta,
        )

    report = evaluate_contract(
        pkg,
        manifest=manifest,
        tenant_id=tenant_id,
        dry_run=dry_run,
        pre_errors=pre_errors,
        reconciliation_receipt=mcp_receipt,
    )
    return _finalize_import(
        report,
        pkg,
        dry_run=dry_run,
        quarantine_unresolved=quarantine_unresolved,
        fallback_catalog=None,
        session=session,
        skipped_subtotals={},
        allow_confirmed_update=allow_confirmed_update,
    )


def run_connector(
    manifest_path: Path,
    *,
    instance_dir: Path,
    tenant_id: str,
    source_dir: Path | None = None,
    dry_run: bool = False,
    quarantine_unresolved: bool = False,
    selected_tables: list[str] | None = None,
    source_system: str | None = None,
    include_unconfirmed_sku: bool = False,
    session: Session | None = None,
    allow_confirmed_update: bool = False,
) -> ConnectorRunResult:
    """统一连接器调度入口；readonly_api 明确阻断并提示走独立只读导出进程。"""
    manifest = load_manifest(manifest_path)
    if manifest.mode == "readonly_api":
        report = evaluate_contract(
            None,
            manifest=manifest,
            tenant_id=tenant_id,
            dry_run=dry_run,
            pre_errors=[
                "readonly_api 模式仅支持清单校验，暂未在主程序运行器中执行；"
                "接口只读取数须走独立只读导出进程（extract_readonly/）。"
            ],
        )
        return ConnectorRunResult(report=report)

    if manifest.mode == "file_import":
        if source_dir is None:
            report = evaluate_contract(
                None,
                manifest=manifest,
                tenant_id=tenant_id,
                dry_run=dry_run,
                pre_errors=["file_import 连接器必须提供 --dir 来源数据目录"],
            )
            return ConnectorRunResult(report=report)
        return run_file_import_connector(
            manifest_path,
            source_dir=source_dir,
            tenant_id=tenant_id,
            dry_run=dry_run,
            quarantine_unresolved=quarantine_unresolved,
            selected_tables=selected_tables,
            source_system=source_system,
            session=session,
            instance_dir=instance_dir,
            allow_confirmed_update=allow_confirmed_update,
        )

    return run_local_mcp_demo_connector(
        manifest_path,
        instance_dir=instance_dir,
        tenant_id=tenant_id,
        dry_run=dry_run,
        quarantine_unresolved=quarantine_unresolved,
        include_unconfirmed_sku=include_unconfirmed_sku,
        session=session,
        allow_confirmed_update=allow_confirmed_update,
    )
