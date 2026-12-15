"""标准接入契约报告与 Fail-Closed 门禁校验。"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from shangmao.connectors.manifest import ConnectorManifest, ConnectorMode
from shangmao.ingest.standard_package import (
    REQUIRED_COLUMNS,
    PackageContractError,
    StandardPackage,
)

ContractStatus = Literal["passed", "passed_with_quarantine", "blocked"]

HEADER_LINE_PAIRS: dict[str, tuple[str, str]] = {
    "sales_order": ("sales_orders", "sales_order_lines"),
    "delivery": ("deliveries", "delivery_lines"),
    "return": ("returns", "return_lines"),
    "purchase_order": ("purchase_orders", "purchase_order_lines"),
    "stock_count": ("stock_counts", "stock_count_lines"),
    "settlement": ("settlements", "settlement_lines"),
}

CODE_FIELDS: tuple[str, ...] = (
    "doc_no",
    "sku",
    "source_sku",
    "external_code",
    "source_doc_no",
    "settlement_doc_no",
    "payment_doc_no",
    "order_doc_no",
)

_FLOAT_SUFFIX_OR_SCI_RE = re.compile(r"^[+-]?(?:\d+\.0+|\d+(?:\.\d+)?e[+-]?\d+)$", re.IGNORECASE)


class ContractReport(BaseModel):
    """每次连接器取数或预检产出的标准契约报告。"""

    model_config = ConfigDict(extra="forbid")

    connector_id: str
    mode: ConnectorMode
    tenant_id: str
    dry_run: bool
    generated_at: str
    contract_status: ContractStatus
    blocking_errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    row_counts: dict[str, int] = Field(default_factory=dict)
    missing_fields: dict[str, list[str]] = Field(default_factory=dict)
    field_coverage: dict[str, dict[str, float]] = Field(default_factory=dict)
    amount_unit_verified: bool = False
    amount_units_by_table: dict[str, str] = Field(default_factory=dict)
    header_line_relations: dict[str, dict[str, int]] = Field(default_factory=dict)
    # 启发式检测标志：True 仅表示“未发现浮点 .0 或非字符串数值化污染迹象”，不能替代按文本导出。
    no_numeric_coercion_detected: bool = True
    allowed_downstream_scope: list[str] = Field(default_factory=list)
    quarantine_summary: dict[str, Any] | None = None
    source_diagnostics: list[dict[str, Any]] = Field(default_factory=list)
    capability_disclosure: list[str] = Field(default_factory=list)
    reconciliation_receipt: dict[str, Any] = Field(default_factory=dict)

    def allows_business_conclusions(self) -> bool:
        """非通过状态严禁进入任何经营结论。"""
        return self.contract_status in ("passed", "passed_with_quarantine")

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump()


def evaluate_contract(
    pkg: StandardPackage | None,
    *,
    manifest: ConnectorManifest,
    tenant_id: str,
    dry_run: bool,
    pre_errors: list[str] | None = None,
    warnings: list[str] | None = None,
    source_diagnostics: list[dict[str, Any]] | None = None,
    capability_disclosure: list[str] | None = None,
    reconciliation_receipt: dict[str, Any] | None = None,
) -> ContractReport:
    """评估连接器产出数据包，生成标准契约报告（Fail-Closed）。"""
    blocking_errors = list(pre_errors or [])
    report_warnings = list(warnings or [])
    now_iso = datetime.now(timezone.utc).isoformat()

    amount_units_by_table = {
        out.table: out.amount_unit for out in manifest.outputs if out.amount_unit != "none"
    }
    output_by_table = {out.table: out for out in manifest.outputs}

    tables_present = set(pkg.tables.keys()) if pkg is not None else set()
    has_minimal_adapter_data = bool(
        pkg is not None
        and manifest.entrypoint.adapter is not None
        and (
            pkg.tables.get("inventory_snapshots")
            or pkg.tables.get("ar_snapshots")
            or pkg.tables.get("ap_snapshots")
            or pkg.tables.get("purchase_orders")
            or pkg.tables.get("deliveries")
            or pkg.tables.get("assignments")
            or pkg.tables.get("inventory_moves")
            or pkg.tables.get("stock_counts")
            or pkg.tables.get("fee_items")
            or pkg.tables.get("payments")
            or pkg.tables.get("bank_receipts")
            or pkg.tables.get("settlements")
            or pkg.extra_raw_docs
        )
    )
    relevant_amount_outputs = [
        out
        for out in manifest.outputs
        if out.amount_unit != "none" and (out.required or out.table in tables_present)
    ]
    all_units_verified = bool(relevant_amount_outputs) and all(
        out.amount_unit_verified for out in relevant_amount_outputs
    )
    if not relevant_amount_outputs and not amount_units_by_table:
        all_units_verified = True
    if relevant_amount_outputs and has_minimal_adapter_data and not tables_present.intersection(
        {o.table for o in relevant_amount_outputs}
    ):
        # 最小单表接入（如纯库存/纯发货单/纯月报/纯云收银）未导出销售金额表时，以配置已核为准不误拦
        all_units_verified = all(
            o.amount_unit_verified for o in manifest.outputs if o.amount_unit != "none"
        )
    for out in relevant_amount_outputs:
        if not out.amount_unit_verified:
            blocking_errors.append(
                f"表 {out.table} 金额单位 ({out.amount_unit}) 尚未核实："
                "请在企业实例副本中核对原单后将 amount_unit_verified 设为 true "
                "并填写 amount_unit_evidence"
                f"（可直接执行：smb connectors configure {manifest.connector_id} "
                '--verify-unit "<核对原单依据>"）'
            )

    if pkg is None:
        if not blocking_errors:
            blocking_errors.append("未能读取或生成标准数据包")
        return ContractReport(
            connector_id=manifest.connector_id,
            mode=manifest.mode,
            tenant_id=tenant_id,
            dry_run=dry_run,
            generated_at=now_iso,
            contract_status="blocked",
            blocking_errors=blocking_errors,
            warnings=report_warnings,
            amount_unit_verified=all_units_verified,
            amount_units_by_table=amount_units_by_table,
            allowed_downstream_scope=[],
            quarantine_summary=None,
            source_diagnostics=list(source_diagnostics or []),
            capability_disclosure=list(capability_disclosure or []),
            reconciliation_receipt=dict(reconciliation_receipt or {}),
        )

    row_counts: dict[str, int] = {}
    missing_fields: dict[str, list[str]] = {}
    field_coverage: dict[str, dict[str, float]] = {}
    no_numeric_coercion_detected = True

    for table_name, rows in pkg.tables.items():
        row_counts[table_name] = len(rows)
        required = REQUIRED_COLUMNS.get(table_name, ())
        table_missing: set[str] = set()
        coverage: dict[str, float] = {}
        if rows:
            for col in required:
                present = sum(1 for r in rows if r.get(col) not in (None, ""))
                coverage[col] = round(present / len(rows), 4)
                if present < len(rows):
                    table_missing.add(col)
            for idx, r in enumerate(rows):
                for code_col in CODE_FIELDS:
                    if code_col not in r or r[code_col] in (None, ""):
                        continue
                    val = r[code_col]
                    if not isinstance(val, str) or _FLOAT_SUFFIX_OR_SCI_RE.search(val.strip()):
                        no_numeric_coercion_detected = False
                        blocking_errors.append(
                            f"{table_name}[{idx}].{code_col} 疑似发生数值化污染"
                            f"（应为纯文本）: {val!r}"
                        )
        else:
            for col in required:
                coverage[col] = 0.0
                table_missing.add(col)
        if table_missing:
            missing_fields[table_name] = sorted(table_missing)
        field_coverage[table_name] = coverage

    for out in manifest.outputs:
        if out.required and row_counts.get(out.table, 0) == 0:
            if (
                manifest.entrypoint.adapter == "qince"
                and out.table in ("sales_order_lines", "products")
                and row_counts.get("sales_orders", 0) > 0
            ):
                continue
            if (
                manifest.entrypoint.adapter == "zhoupu"
                and out.table == "sales_order_lines"
                and row_counts.get("sales_orders", 0) > 0
                and any(dt == "zhoupu_ambiguous_sales_line" for dt, _ in pkg.extra_raw_docs)
            ):
                report_warnings.append(
                    "全部销售明细行因同单同 SKU 缺行号/结算单号整组待核，sales_order_lines 为 0"
                )
                continue
            if has_minimal_adapter_data and (
                row_counts.get("inventory_snapshots", 0) > 0
                or row_counts.get("ar_snapshots", 0) > 0
                or row_counts.get("purchase_orders", 0) > 0
                or row_counts.get("deliveries", 0) > 0
                or row_counts.get("assignments", 0) > 0
                or row_counts.get("inventory_moves", 0) > 0
                or row_counts.get("stock_counts", 0) > 0
                or row_counts.get("fee_items", 0) > 0
                or row_counts.get("payments", 0) > 0
                or row_counts.get("bank_receipts", 0) > 0
                or row_counts.get("settlements", 0) > 0
                or len(pkg.extra_raw_docs) > 0
            ):
                report_warnings.append(
                    f"最小单表模式：未包含 {out.table}（仅开放已导出范围，销售指标暂不启用）"
                )
                continue
            blocking_errors.append(
                f"必需表 {out.table} 数据行数为 0（仅表头或缺失文件不算接通）"
            )

    try:
        from shangmao.ingest.tabular_importer import ImportRejected, precheck_package

        precheck_package(pkg)
    except (PackageContractError, ImportRejected) as exc:
        blocking_errors.append(f"标准包契约校验失败: {exc}")

    header_line_relations: dict[str, dict[str, int]] = {}
    for rel_name, (header_table, line_table) in HEADER_LINE_PAIRS.items():
        has_header = header_table in pkg.tables
        has_lines = line_table in pkg.tables
        if not has_header and not has_lines:
            continue
        header_rows = pkg.tables.get(header_table, [])
        line_rows = pkg.tables.get(line_table, [])
        doc_counts: dict[str, int] = {}
        for r in header_rows:
            if r.get("doc_no") not in (None, ""):
                dn = str(r["doc_no"]).strip()
                doc_counts[dn] = doc_counts.get(dn, 0) + 1
        header_docs = set(doc_counts)
        dup_header_docs = sorted(d for d, cnt in doc_counts.items() if cnt > 1)
        line_docs = [
            str(r["doc_no"]).strip() for r in line_rows if r.get("doc_no") not in (None, "")
        ]
        orphan_docs = sorted({d for d in line_docs if d not in header_docs}) if has_header else []
        header_line_relations[rel_name] = {
            "header_rows": len(header_rows),
            "line_rows": len(line_rows),
            "distinct_header_docs": len(header_docs),
            "orphan_line_docs": len(orphan_docs),
        }
        if header_table == "returns":
            line_doc_set = set(line_docs)
            unpriced_header_docs = sum(
                1 for r in header_rows if r.get("doc_no")
                and str(r["doc_no"]).strip() not in line_doc_set
                and r.get("header_return_amount") in (None, "")
            )
            header_line_relations[rel_name]["unpriced_header_docs"] = unpriced_header_docs
            if unpriced_header_docs:
                report_warnings.append(
                    f"有 {unpriced_header_docs} 张退单缺明细与金额，本期退货与净销售待核"
                )
        if dup_header_docs:
            sample_dup = ", ".join(dup_header_docs[:5])
            blocking_errors.append(
                f"{header_table} 存在 {len(dup_header_docs)} 个同批重复单据头"
                f"（请去重单头后重试）: {sample_dup}"
            )
        if has_lines and not has_header and header_table in output_by_table:
            blocking_errors.append(
                f"存在明细表 {line_table} 但缺少对应的单据头表 {header_table}，无法保证头/行分离"
            )
        elif orphan_docs:
            sample = ", ".join(orphan_docs[:3])
            blocking_errors.append(
                f"{line_table} 存在 {len(orphan_docs)} 个找不到单据头的孤儿单号: {sample}"
            )

    if blocking_errors:
        status: ContractStatus = "blocked"
        allowed_scope: list[str] = []
    else:
        status = "passed"
        allowed_scope = sorted(t for t, cnt in row_counts.items() if cnt > 0)
        for doc_type, _ in pkg.extra_raw_docs:
            tag = f"raw:{doc_type}"
            if tag not in allowed_scope:
                allowed_scope.append(tag)
        allowed_scope.sort()

    return ContractReport(
        connector_id=manifest.connector_id,
        mode=manifest.mode,
        tenant_id=tenant_id,
        dry_run=dry_run,
        generated_at=now_iso,
        contract_status=status,
        blocking_errors=blocking_errors,
        warnings=report_warnings,
        row_counts=row_counts,
        missing_fields=missing_fields,
        field_coverage=field_coverage,
        amount_unit_verified=all_units_verified,
        amount_units_by_table=amount_units_by_table,
        header_line_relations=header_line_relations,
        no_numeric_coercion_detected=no_numeric_coercion_detected,
        allowed_downstream_scope=allowed_scope,
        quarantine_summary=None,
        source_diagnostics=list(source_diagnostics or []),
        capability_disclosure=list(capability_disclosure or []),
        reconciliation_receipt=dict(reconciliation_receipt or {}),
    )
