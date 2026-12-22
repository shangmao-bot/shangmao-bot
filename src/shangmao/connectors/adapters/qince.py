"""勤策 SFA（直营订单单头/商品行、发货单、月报、拜访与团队日报）标准包适配器。"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from shangmao.connectors.adapters import (
    AdapterResult,
    build_package_digest,
    build_reconciliation_receipt,
    collect_unique_files,
    evaluate_source_integrity,
    extract_page_info_from_files,
    load_json_dict,
    load_tabular_with_meta,
    make_warehouse_record,
    parse_optional_decimal,
    read_connector_confirmation,
    read_source_auth_status,
)
from shangmao.connectors.adapters._common import (
    _filter_whitelisted_row,
    _fmt_price_preserve,
    _fmt_qty,
    _fmt_yuan,
    _merge_whitelisted_columns,
    add_customer,
    customer_key,
    customer_rows,
)
from shangmao.connectors.manifest import ConnectorManifest
from shangmao.ingest.date_utils import normalize_date_str
from shangmao.ingest.standard_package import StandardPackage

_VOIDED_ORDER_STATUSES = frozenset({"已驳回", "已取消", "已作废", "作废", "取消"})
_PENDING_ORDER_STATUSES = frozenset({"待审批", "待审核", "未审核", "草稿", "待财务确认"})
_QINCE_EVIDENCE_KEYS: frozenset[str] = frozenset(
    {
        "订单号",
        "单据号",
        "doc_no",
        "orderNo",
        "订单编号",
        "发货单号",
        "出库单号",
        "单据编号",
        "原订单号",
        "来源订单号",
        "销售单号",
        "order_doc_no",
        "行号",
        "line_no",
        "来源行号",
        "order_line_no",
        "客户编码",
        "客户ID",
        "store_id",
        "客户",
        "客户名称",
        "customer_name",
        "商品编码",
        "货号",
        "sku",
        "skuCode",
        "商品名称",
        "品名",
        "name",
        "skuName",
        "品类",
        "类别",
        "base_category",
        "交易单位",
        "单位",
        "trade_unit",
        "salesUnit",
        "基础单位",
        "base_unit",
        "订单日期",
        "下单时间",
        "business_date",
        "订单状态",
        "审批状态",
        "状态",
        "发货单状态",
        "发货日期",
        "出库日期",
        "单据日期",
        "发货时间",
        "月份",
        "统计月份",
        "month",
        "订货数量",
        "交易数量",
        "数量",
        "trade_qty",
        "quantity",
        "基础数量",
        "base_qty",
        "订货基础数量",
        "ordered_base_qty",
        "实发数量",
        "发货数量",
        "出库数量",
        "单价",
        "成交单价",
        "trade_unit_price",
        "price",
        "订货金额（元）",
        "订货金额",
        "订单金额",
        "应支付金额",
        "发货金额",
        "金额",
        "销售金额",
        "直营订货总额",
        "订货总额",
        "销售额",
        "订单数",
        "销量",
        "业务员",
        "员工",
        "员工/客户",
        "temp_number",
        "visitor",
        "终端名称",
        "customer",
        "拜访时间",
        "拜访日期",
        "日期",
        "时间",
        "roster",
        "selected_reports",
        "submitted_employees",
        "employee",
        "reportDate",
        "仓库",
        "发货仓库",
        "仓库名称",
        "warehouse_name",
        "warehouse",
    }
)

_ORDER_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("订单号", "客户"),
    ("订单号", "客户名称"),
    ("订单号", "下单时间"),
    ("订单号", "订单日期"),
    ("doc_no", "customer_name"),
    ("orderNo", "business_date"),
)
_ORDER_LINE_SETS: tuple[tuple[str, ...], ...] = (
    ("订单号", "商品编码"),
    ("订单号", "货号"),
    ("单据号", "货号"),
    ("doc_no", "sku"),
)
_DELIVERY_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("发货单号", "订单号"),
    ("发货单号", "发货单状态"),
    ("发货单号", "发货金额"),
    ("发货单号", "客户"),
)
_MONTHLY_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("月份", "销售金额"),
    ("月份", "直营订货总额"),
    ("月份", "订货总额"),
    ("月份", "订货金额"),
    ("月份", "销售额"),
    ("月份", "订单数"),
    ("月份", "金额"),
    ("月份", "销量"),
    ("月份", "数量"),
    ("统计月份", "销售金额"),
    ("统计月份", "销售额"),
)
_VISIT_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("客户", "拜访时间"),
    ("客户名称", "拜访日期"),
    ("员工", "客户"),
    ("temp_number",),
)


def _pick(rec: dict[str, str], keys: tuple[str, ...]) -> str:
    for k in keys:
        if k in rec and rec[k] is not None and str(rec[k]).strip() != "":
            return str(rec[k]).strip()
    return ""


def load_qince_package(
    source_dir: Path,
    *,
    tenant_id: str,
    manifest: ConnectorManifest,
    instance_dir: Path | None = None,
) -> AdapterResult:
    auth_ok, diagnostics, pre_errors, source_meta = read_source_auth_status(source_dir)
    confirm_meta = read_connector_confirmation(instance_dir, manifest.connector_id)
    account_name = str(
        source_meta.get("account") or confirm_meta.get("account_name") or ""
    ).strip() or None
    if not auth_ok:
        return AdapterResult(package=None, pre_errors=pre_errors, source_diagnostics=diagnostics)

    if not source_dir.is_dir():
        return AdapterResult(
            package=None,
            pre_errors=[f"来源目录不存在: {source_dir}"],
            source_diagnostics=[
                {"source": str(source_dir), "status": "missing_table", "detail": "导出目录不存在"}
            ],
        )

    order_json_files = collect_unique_files(source_dir, ("*直营订单*.json", "*订单明细*.json"))
    order_tab_files = collect_unique_files(
        source_dir,
        ("*直营订单*.csv", "*直营订单*.xlsx", "*订单明细*.csv", "*订单明细*.xlsx"),
    )
    line_tab_files = collect_unique_files(source_dir, ("*商品行*.csv", "*商品行*.xlsx"))
    delivery_files = collect_unique_files(
        source_dir, ("*发货单*.csv", "*发货单*.xlsx", "*发货单*.json")
    )
    monthly_files = collect_unique_files(
        source_dir,
        ("*月报*.csv", "*月报*.xlsx", "*月报*.json", "*订单报表*.csv", "*订单报表*.xlsx"),
    )
    visit_daily_files = collect_unique_files(
        source_dir, ("*拜访*.json", "*日报*.json", "*拜访*.csv", "*日报*.csv")
    )

    if not (
        order_json_files or order_tab_files or delivery_files or monthly_files or visit_daily_files
    ):
        diagnostics.append(
            {
                "source": "勤策业务导出",
                "status": "missing_table",
                "detail": "未发现直营订单、发货单、月报或拜访日报文件",
            }
        )
        return AdapterResult(
            package=None,
            pre_errors=["勤策导出目录未发现可识别的直营订单、发货单、月报或拜访日报文件"],
            source_diagnostics=diagnostics,
        )

    customers: dict[str, dict[str, Any]] = {}
    products: dict[str, dict[str, Any]] = {}
    sales_orders: dict[str, dict[str, Any]] = {}
    sales_order_lines: list[dict[str, Any]] = []
    extra_raw_docs: list[tuple[str, dict[str, Any]]] = []
    dates_seen: set[str] = set()
    files_read_meta: list[dict[str, Any]] = []
    warnings: list[str] = []

    # 1. 直营订单单头
    header_records: list[tuple[dict[str, Any], bool]] = []
    json_payloads: dict[str, dict[str, Any]] = {}
    for jf in order_json_files:
        data, jerr = load_json_dict(jf, file_role="勤策直营订单")
        if jerr or data is None:
            err_msg = jerr or f"勤策直营订单 {jf.name} JSON 解析失败"
            diagnostics.append(
                {"source": f"直营订单({jf.name})", "status": "error", "detail": err_msg}
            )
            return AdapterResult(
                package=None, pre_errors=[err_msg], source_diagnostics=diagnostics
            )
        json_payloads[jf.name] = data
        headers = [str(h).strip() for h in (data.get("headers") or [])]
        recs: list[dict[str, Any]] = []
        if headers and "rows" in data:
            raw_rows = data.get("rows")
            if raw_rows is not None and not isinstance(raw_rows, list):
                err_msg = f"勤策直营订单 {jf.name} rows 字段必须为数组"
                diagnostics.append(
                    {"source": f"直营订单({jf.name})", "status": "error", "detail": err_msg}
                )
                return AdapterResult(
                    package=None, pre_errors=[err_msg], source_diagnostics=diagnostics
                )
            for row_vals in raw_rows or []:
                recs.append(
                    {
                        headers[i]: str(row_vals[i]).strip() if i < len(row_vals) else ""
                        for i in range(len(headers))
                    }
                )
        elif isinstance(data.get("records"), list):
            recs.extend(dict(x) for x in data["records"] if isinstance(x, dict))
            headers = sorted({k for r in recs[:10] for k in r})
        files_read_meta.append(
            {
                "file": jf.name,
                "sheet_name": None,
                "headers": headers,
                "grain": "sales_order_header",
                "key_columns": ["订单号", "订单日期/下单时间", "客户", "订单状态"],
                "raw_row_count": len(recs),
                "status": "ok" if recs else "zero_rows_filtered",
            }
        )
        for rec_item in recs:
            header_records.append((rec_item, True))

    for tf in order_tab_files:
        if "商品行" in tf.name:
            continue
        res = load_tabular_with_meta(
            tf, expected_header_sets=_ORDER_HEADER_SETS, file_role="勤策直营订单"
        )
        files_read_meta.append(
            {
                "file": res.file,
                "sheet_name": res.sheet_name,
                "header_row_index": res.header_row_index,
                "headers": res.headers,
                "grain": "sales_order_header",
                "key_columns": ["订单号", "订单日期/下单时间", "客户", "订单状态"],
                "raw_row_count": res.raw_row_count,
                "skipped_cover_sheets": res.skipped_sheets,
                "status": res.status,
            }
        )
        if res.blocking_error:
            diagnostics.append(
                {
                    "source": f"直营订单({tf.name})",
                    "status": res.status,
                    "detail": res.blocking_error,
                }
            )
            return AdapterResult(
                package=None, pre_errors=[res.blocking_error], source_diagnostics=diagnostics
            )
        for rec_item in res.records:
            header_records.append((rec_item, False))

    tabular_raw_order_count = sum(1 for _, is_j in header_records if not is_j)
    existing_order_sigs: dict[str, tuple[str, str, str, str]] = {}
    seen_json_order_docs: set[str] = set()
    seen_tab_order_docs: set[str] = set()
    json_order_dedup_skipped = 0
    tabular_order_dedup_skipped = 0
    cross_format_order_dedup_skipped = 0
    dup_order_conflicts: list[str] = []
    malformed_hdr_amt_docs: list[str] = []

    control_hdr_amt = Decimal(0)
    control_hdr_valid = True
    control_pending_amt = Decimal(0)
    voided_orders_skipped = 0
    voided_order_docs: set[str] = set()
    for rec, is_json in header_records:
        str_rec = {str(k): str(v).strip() for k, v in rec.items() if v is not None}
        doc_no = _pick(str_rec, ("订单号", "doc_no", "orderNo"))
        raw_bdate = _pick(str_rec, ("订单日期", "下单时间", "business_date"))
        cname = _pick(str_rec, ("客户名称", "客户", "customer_name"))
        code = _pick(str_rec, ("客户编码", "客户编号", "customer_code", "customerId"))
        if not doc_no or not raw_bdate or not cname:
            continue
        try:
            bdate = normalize_date_str(raw_bdate, field_name="直营订单日期")
        except ValueError as exc:
            msg = f"勤策直营订单 {doc_no} 日期格式异常 {raw_bdate!r}: {exc}"
            diagnostics.append({"source": "直营订单-日期异常", "status": "error", "detail": msg})
            return AdapterResult(
                package=None, pre_errors=[msg], warnings=warnings, source_diagnostics=diagnostics
            )
        amt = _pick(str_rec, ("订货金额（元）", "订货金额", "订单金额", "应支付金额"))
        raw_status = _pick(str_rec, ("订单状态", "审批状态", "状态"))
        if raw_status in _VOIDED_ORDER_STATUSES:
            voided_order_docs.add(doc_no)
            extra_raw_docs.append(
                ("qince_voided_order", _filter_whitelisted_row(str_rec, _QINCE_EVIDENCE_KEYS))
            )
            voided_orders_skipped += 1
            continue
        is_pending = raw_status in _PENDING_ORDER_STATUSES
        amt_dec, amt_bad = parse_optional_decimal(amt if amt != "" else None)
        amt_norm = _fmt_yuan(amt_dec) if amt_dec is not None else amt
        order_status = "pending_confirmation" if is_pending else "header_only"
        order_sig = (bdate, customer_key(code, cname), amt_norm, order_status)
        if doc_no in existing_order_sigs:
            if existing_order_sigs[doc_no] != order_sig:
                dup_order_conflicts.append(doc_no)
            elif is_json and doc_no in seen_json_order_docs:
                json_order_dedup_skipped += 1
            elif (not is_json) and doc_no in seen_tab_order_docs:
                tabular_order_dedup_skipped += 1
            else:
                cross_format_order_dedup_skipped += 1
            continue
        existing_order_sigs[doc_no] = order_sig
        if is_json:
            seen_json_order_docs.add(doc_no)
        else:
            seen_tab_order_docs.add(doc_no)

        dates_seen.add(bdate)
        add_customer(customers, cname, code)
        src_note = (
            f"直营订单单头快照（{raw_status}·不计入已确认销售）"
            if is_pending
            else "直营订单单头快照（订货金额）"
        )
        order_row: dict[str, Any] = {
            "doc_no": doc_no,
            "business_date": bdate,
            "posted_at": f"{bdate}T18:00:00+08:00",
            "customer_name": cname,
            **({"customer_code": code} if code else {}),
            "order_status": order_status,
            "header_amount_source": src_note,
        }
        _merge_whitelisted_columns(order_row, str_rec, _QINCE_EVIDENCE_KEYS)
        if amt_bad:
            malformed_hdr_amt_docs.append(f"{doc_no}={amt!r}")
            control_hdr_valid = False
        elif amt_dec is not None:
            order_row["header_order_amount"] = _fmt_yuan(amt_dec)
            if is_pending:
                control_pending_amt += amt_dec
            else:
                control_hdr_amt += amt_dec
        sales_orders[doc_no] = order_row

    if dup_order_conflicts:
        conflict_list = ", ".join(sorted(set(dup_order_conflicts))[:5])
        msg = f"直营订单单号重复且内容冲突（请核实去重后重导）: {conflict_list}"
        diagnostics.append({"source": "直营订单单头", "status": "count_mismatch", "detail": msg})
        return AdapterResult(
            package=None, pre_errors=[msg], warnings=warnings, source_diagnostics=diagnostics
        )
    if malformed_hdr_amt_docs:
        msg = f"直营订单单头订货金额格式异常，已阻断入账: {', '.join(malformed_hdr_amt_docs[:5])}"
        diagnostics.append({"source": "直营订单单头-金额异常", "status": "error", "detail": msg})
        return AdapterResult(
            package=None, pre_errors=[msg], warnings=warnings, source_diagnostics=diagnostics
        )

    order_page_dedup = (
        json_order_dedup_skipped if order_json_files else tabular_order_dedup_skipped
    )
    order_tab_cnt = tabular_raw_order_count if order_tab_files else None
    total_order_dedup = (
        json_order_dedup_skipped + tabular_order_dedup_skipped + cross_format_order_dedup_skipped
    )
    declared_total_cnt = (
        source_meta.get("declared_total_count")
        if source_meta.get("declared_total_count") is not None
        else source_meta.get("total_count")
    )
    declared_total_pgs = (
        source_meta.get("declared_total_pages")
        if source_meta.get("declared_total_pages") is not None
        else source_meta.get("total_pages")
    )
    page_info = extract_page_info_from_files(
        [*order_json_files, *[f for f in order_tab_files if "商品行" not in f.name]],
        json_payloads,
        deduped_count=total_order_dedup,
        tabular_record_count=order_tab_cnt,
        declared_total_count=declared_total_cnt,
        declared_total_pages=declared_total_pgs,
        pagination_grain="order",
    )
    missing_pages = list(page_info["missing_pages"])
    order_page_reconciled = str(page_info.get("page_count_reconciled") or "unavailable")
    order_pagination_note = page_info.get("pagination_note")
    excess_order_rows = int(page_info.get("excess_record_count") or 0)
    qc_unparseable_pg = list(page_info.get("unparseable_pagination_fields") or [])
    if excess_order_rows > 0 or order_page_reconciled == "excess":
        msg = (
            f"勤策直营订单条数超额阻断："
            f"{order_pagination_note or f'超出声明总数 {excess_order_rows} 条'}"
        )
        warnings.append(msg)
        diagnostics.append(
            {"source": "直营订单-分页完整性", "status": "count_mismatch", "detail": msg}
        )
    elif missing_pages:
        msg = f"勤策导出存在缺页（缺第 {', '.join(str(p) for p in missing_pages)} 页）"
        warnings.append(msg)
        diagnostics.append(
            {"source": "直营订单-分页完整性", "status": "incomplete_coverage", "detail": msg}
        )
    elif order_page_reconciled == "missing" or qc_unparseable_pg:
        msg = f"勤策直营订单{order_pagination_note or '声明总数与去重后实读行数不一致'}"
        warnings.append(msg)
        diagnostics.append(
            {"source": "直营订单-分页完整性", "status": "incomplete_coverage", "detail": msg}
        )

    if sales_orders:
        diagnostics.append(
            {
                "source": "直营订单单头",
                "status": "ok",
                "detail": f"已加载 {len(sales_orders)} 张直营订单单头"
                + ("（无商品明细行，净销售标待核）" if not line_tab_files else ""),
            }
        )
    elif order_json_files or order_tab_files:
        diagnostics.append(
            {
                "source": "直营订单单头",
                "status": "zero_rows_filtered",
                "detail": "直营订单页当前筛选结果为 0 行",
            }
        )

    # 1b. 可选直营订单商品明细行（*商品行*.csv/.xlsx）
    line_seq: dict[str, int] = {}
    missing_price_or_qty_rows = 0
    missing_price_or_qty_details: list[str] = []
    control_sales_lines_amt = Decimal(0)
    control_sales_lines_valid = True
    for ltf in line_tab_files:
        lres = load_tabular_with_meta(
            ltf, expected_header_sets=_ORDER_LINE_SETS, file_role="勤策订单商品行"
        )
        files_read_meta.append(
            {
                "file": lres.file,
                "sheet_name": lres.sheet_name,
                "header_row_index": lres.header_row_index,
                "headers": lres.headers,
                "grain": "sales_order_line",
                "key_columns": ["订单号", "商品编码/货号"],
                "raw_row_count": lres.raw_row_count,
                "skipped_cover_sheets": lres.skipped_sheets,
                "status": lres.status,
            }
        )
        if lres.blocking_error:
            diagnostics.append(
                {
                    "source": f"直营订单商品行({ltf.name})",
                    "status": lres.status,
                    "detail": lres.blocking_error,
                }
            )
            return AdapterResult(
                package=None, pre_errors=[lres.blocking_error], source_diagnostics=diagnostics
            )
        orphan_sales_lines: list[str] = []
        for lr in lres.records:
            doc_no = _pick(lr, ("订单号", "单据号", "doc_no", "orderNo"))
            sku = _pick(lr, ("商品编码", "货号", "sku", "skuCode"))
            if not doc_no or not sku:
                continue
            if doc_no in voided_order_docs:
                extra_raw_docs.append(
                    ("qince_voided_order_line", _filter_whitelisted_row(lr, _QINCE_EVIDENCE_KEYS))
                )
                continue
            if doc_no not in sales_orders:
                orphan_sales_lines.append(f"{doc_no}/{sku}")
            line_seq[doc_no] = line_seq.get(doc_no, 0) + 1
            line_no = _pick(lr, ("行号", "line_no")) or str(line_seq[doc_no])
            prod_name = _pick(lr, ("商品名称", "品名", "name", "skuName")) or sku
            cat = _pick(lr, ("品类", "类别", "base_category")) or "日配商品"
            products.setdefault(
                sku,
                {"sku": sku, "name": prod_name, "base_category": cat},
            )
            trade_unit = _pick(lr, ("交易单位", "单位", "trade_unit", "salesUnit")) or "件"
            base_unit = _pick(lr, ("基础单位", "base_unit")) or trade_unit
            tqty_raw = _pick(lr, ("交易数量", "订货数量", "数量", "trade_qty", "quantity"))
            tqty_dec, tqty_bad = parse_optional_decimal(tqty_raw if tqty_raw != "" else None)
            bqty_raw = _pick(lr, ("基础数量", "base_qty"))
            if bqty_raw != "":
                bqty_dec, bqty_bad = parse_optional_decimal(bqty_raw)
            elif base_unit == trade_unit:
                bqty_dec, bqty_bad = tqty_dec, False
            else:
                # 交易单位与基础单位不同且缺基础数量（缺折算率）时，严禁隐式按 1:1 补值
                bqty_dec, bqty_bad = None, False
            oqty_keys = (
                ("订货基础数量", "ordered_base_qty")
                if base_unit != trade_unit
                else ("订货基础数量", "ordered_base_qty", "订货数量")
            )
            oqty_raw = _pick(lr, oqty_keys)
            oqty_dec, oqty_bad = (
                parse_optional_decimal(oqty_raw) if oqty_raw != "" else (bqty_dec, False)
            )
            uprice_raw = _pick(lr, ("成交单价", "单价", "trade_unit_price", "price"))
            uprice_dec, uprice_bad = parse_optional_decimal(
                uprice_raw if uprice_raw != "" else None
            )

            if (
                tqty_dec is None
                or tqty_bad
                or bqty_dec is None
                or bqty_bad
                or uprice_dec is None
                or uprice_bad
                or oqty_bad
            ):
                missing_price_or_qty_rows += 1
                missing_price_or_qty_details.append(f"{doc_no}/{sku}")
                control_sales_lines_valid = False
                line_row: dict[str, Any] = {
                    "doc_no": doc_no,
                    "line_no": line_no,
                    "sku": sku,
                    "trade_unit": trade_unit,
                    "trade_qty": _fmt_qty(tqty_dec) if tqty_dec is not None else None,
                    "trade_unit_price": (
                        _fmt_price_preserve(uprice_dec) if uprice_dec is not None else None
                    ),
                    "base_unit": base_unit,
                    "base_qty": _fmt_qty(bqty_dec) if bqty_dec is not None else None,
                    "ordered_base_qty": _fmt_qty(oqty_dec) if oqty_dec is not None else None,
                }
            else:
                line_row = {
                    "doc_no": doc_no,
                    "line_no": line_no,
                    "sku": sku,
                    "trade_unit": trade_unit,
                    "trade_qty": _fmt_qty(tqty_dec),
                    "trade_unit_price": _fmt_price_preserve(uprice_dec),
                    "base_unit": base_unit,
                    "base_qty": _fmt_qty(bqty_dec),
                    "ordered_base_qty": (
                        _fmt_qty(oqty_dec) if oqty_dec is not None else _fmt_qty(bqty_dec)
                    ),
                }
                if (
                    doc_no in sales_orders
                    and sales_orders[doc_no]["order_status"] != "pending_confirmation"
                ):
                    line_amt_yuan = (tqty_dec * uprice_dec).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP
                    )
                    control_sales_lines_amt += line_amt_yuan
            _merge_whitelisted_columns(line_row, lr, _QINCE_EVIDENCE_KEYS)
            sales_order_lines.append(line_row)
            if doc_no in sales_orders and sales_orders[doc_no]["order_status"] == "header_only":
                sales_orders[doc_no]["order_status"] = "confirmed"

        if orphan_sales_lines:
            warnings.append(
                f"勤策直营订单商品行存在 {len(orphan_sales_lines)} 行缺少对应订单头（孤立行）："
                f"{', '.join(orphan_sales_lines[:5])}"
            )

    if sales_order_lines:
        diagnostics.append(
            {
                "source": "直营订单商品行",
                "status": "error" if missing_price_or_qty_rows else "ok",
                "detail": f"加载 {len(sales_order_lines)} 条直营订单商品明细行"
                + (
                    f"（其中 {missing_price_or_qty_rows} 行缺价/缺量或格式异常，已阻断）"
                    if missing_price_or_qty_rows
                    else ""
                ),
            }
        )

    # 2. 团队日报与拜访（执行记录，保留 temp_number 与业务日去重）
    seen_visits: set[tuple[str, str]] = set()
    visit_cnt = 0
    daily_cnt = 0
    for vf in visit_daily_files:
        if vf.suffix.lower() == ".json":
            vdata, verr = load_json_dict(vf, file_role="勤策团队日报与拜访")
            if verr or vdata is None:
                err_msg = verr or f"勤策团队日报与拜访 {vf.name} JSON 解析失败"
                diagnostics.append(
                    {"source": f"拜访日报({vf.name})", "status": "error", "detail": err_msg}
                )
                return AdapterResult(
                    package=None, pre_errors=[err_msg], source_diagnostics=diagnostics
                )
            v_bdate = str(vdata.get("business_date") or "")[:10]
            if vdata.get("daily"):
                daily_payload = {
                    "business_date": v_bdate,
                    **_filter_whitelisted_row(vdata["daily"], _QINCE_EVIDENCE_KEYS),
                }
                extra_raw_docs.append(("qince_daily", daily_payload))
                daily_cnt += 1
            vrows = ((vdata.get("visits") or {}).get("rows")) or []
            files_read_meta.append(
                {
                    "file": vf.name,
                    "sheet_name": None,
                    "headers": sorted({k for r in vrows[:5] for k in r}),
                    "grain": "visit_daily",
                    "key_columns": ["temp_number", "business_date"],
                    "raw_row_count": len(vrows),
                    "status": "ok" if (vrows or vdata.get("daily")) else "zero_rows_filtered",
                }
            )
            for vr in vrows:
                tnum = str(vr.get("temp_number") or "").strip()
                visit_key = (tnum, v_bdate)
                if tnum and visit_key in seen_visits:
                    continue
                if tnum:
                    seen_visits.add(visit_key)
                visit_payload = {
                    "business_date": v_bdate,
                    **_filter_whitelisted_row(vr, _QINCE_EVIDENCE_KEYS),
                }
                extra_raw_docs.append(("qince_visit", visit_payload))
                visit_cnt += 1
        else:
            vres = load_tabular_with_meta(
                vf, expected_header_sets=_VISIT_HEADER_SETS, file_role="勤策拜访日报"
            )
            files_read_meta.append(
                {
                    "file": vres.file,
                    "sheet_name": vres.sheet_name,
                    "headers": vres.headers,
                    "grain": "visit_daily",
                    "key_columns": ["客户", "拜访时间/日期"],
                    "raw_row_count": vres.raw_row_count,
                    "status": vres.status,
                }
            )
            if vres.blocking_error:
                diagnostics.append(
                    {
                        "source": f"拜访日报({vf.name})",
                        "status": vres.status,
                        "detail": vres.blocking_error,
                    }
                )
                return AdapterResult(
                    package=None, pre_errors=[vres.blocking_error], source_diagnostics=diagnostics
                )
            for vr in vres.records:
                extra_raw_docs.append(
                    ("qince_visit", _filter_whitelisted_row(vr, _QINCE_EVIDENCE_KEYS))
                )
                visit_cnt += 1

    if visit_cnt or daily_cnt:
        diagnostics.append(
            {
                "source": "团队日报与拜访",
                "status": "ok",
                "detail": f"保留执行证据：日报 {daily_cnt} 批、拜访 {visit_cnt} 次（不计为净销售）",
            }
        )

    # 3. 发货单（含 SKU 时同步拆分标准 deliveries + delivery_lines；无 SKU 仅留存单头）
    deliv_hdr_cnt = 0
    control_deliv_amt = Decimal(0)
    control_deliv_valid = True
    deliveries_hdr: dict[str, dict[str, Any]] = {}
    delivery_lines: list[dict[str, Any]] = []
    warehouses: dict[str, dict[str, Any]] = {}
    deliv_line_seq: dict[str, int] = {}
    for df in delivery_files:
        if df.suffix.lower() in (".csv", ".xlsx"):
            dres = load_tabular_with_meta(
                df, expected_header_sets=_DELIVERY_HEADER_SETS, file_role="勤策发货单"
            )
            files_read_meta.append(
                {
                    "file": dres.file,
                    "sheet_name": dres.sheet_name,
                    "header_row_index": dres.header_row_index,
                    "headers": dres.headers,
                    "grain": "delivery_header",
                    "key_columns": ["发货单号", "订单号", "发货日期", "发货金额"],
                    "raw_row_count": dres.raw_row_count,
                    "skipped_cover_sheets": dres.skipped_sheets,
                    "status": dres.status,
                }
            )
            if dres.blocking_error:
                diagnostics.append(
                    {
                        "source": f"发货单({df.name})",
                        "status": dres.status,
                        "detail": dres.blocking_error,
                    }
                )
                return AdapterResult(
                    package=None,
                    pre_errors=[dres.blocking_error],
                    source_diagnostics=diagnostics,
                )
            drows = list(dres.records)
            sheet_note = f"（工作表「{dres.sheet_name}」" + (
                f"，已跳过封面等非业务页 {dres.skipped_sheets}" if dres.skipped_sheets else ""
            ) + "）" if dres.sheet_name else ""
        else:
            ddata, derr = load_json_dict(df, file_role="勤策发货单")
            if derr or ddata is None:
                err_msg = derr or f"勤策发货单 {df.name} JSON 解析失败"
                diagnostics.append(
                    {"source": f"发货单({df.name})", "status": "error", "detail": err_msg}
                )
                return AdapterResult(
                    package=None, pre_errors=[err_msg], source_diagnostics=diagnostics
                )
            raw_drows = ddata.get("records")
            if raw_drows is not None and not isinstance(raw_drows, list):
                err_msg = f"勤策发货单 {df.name} records 字段必须为数组"
                diagnostics.append(
                    {"source": f"发货单({df.name})", "status": "error", "detail": err_msg}
                )
                return AdapterResult(
                    package=None, pre_errors=[err_msg], source_diagnostics=diagnostics
                )
            drows = [dict(r) for r in (raw_drows or []) if isinstance(r, dict)]
            files_read_meta.append(
                {
                    "file": df.name,
                    "sheet_name": None,
                    "headers": sorted({k for r in drows[:5] for k in r}),
                    "grain": "delivery_header",
                    "key_columns": ["发货单号", "订单号"],
                    "raw_row_count": len(drows),
                    "status": "ok" if drows else "zero_rows_filtered",
                }
            )
            sheet_note = ""

        if not drows:
            diagnostics.append(
                {
                    "source": "发货单",
                    "status": "zero_rows_filtered",
                    "detail": f"{df.name} 当前筛选为 0 行",
                }
            )
            continue
        has_sku = any(k in drows[0] for k in ("商品编码", "sku", "货号"))
        if not has_sku:
            cur_cnt = 0
            for dr in drows:
                extra_raw_docs.append(
                    ("qince_delivery_header", _filter_whitelisted_row(dr, _QINCE_EVIDENCE_KEYS))
                )
                deliv_hdr_cnt += 1
                cur_cnt += 1
                damt = _pick(dr, ("发货金额", "金额"))
                if damt:
                    damt_dec, damt_bad = parse_optional_decimal(damt)
                    if damt_bad:
                        control_deliv_valid = False
                        warnings.append(f"勤策发货单金额格式异常: {damt!r}")
                    elif damt_dec is not None:
                        control_deliv_amt += damt_dec
            diagnostics.append(
                {
                    "source": "发货单",
                    "status": "partial_grain",
                    "detail": (
                        f"读取 {cur_cnt} 条发货单单头{sheet_note}"
                        "（含订单号与发货金额，表头缺 SKU，无法拆分单品实发）"
                    ),
                }
            )
        else:
            cur_deliv_lines = 0
            for dr in drows:
                str_dr = {str(k): str(v).strip() for k, v in dr.items() if v is not None}
                deliv_doc = _pick(str_dr, ("发货单号", "出库单号", "单据编号", "doc_no"))
                order_doc = _pick(
                    str_dr, ("订单号", "来源订单号", "销售单号", "order_doc_no", "orderNo")
                )
                sku = _pick(str_dr, ("商品编码", "货号", "sku", "skuCode"))
                if not deliv_doc or not sku:
                    continue
                sku_name = _pick(str_dr, ("商品名称", "品名", "skuName", "name")) or sku
                wh_name = (
                    _pick(str_dr, ("仓库", "发货仓库", "仓库名称", "warehouse_name", "warehouse"))
                    or "仓库未知"
                )
                raw_ddate = _pick(str_dr, ("发货日期", "出库日期", "单据日期", "business_date"))
                ddate = ""
                if raw_ddate:
                    try:
                        ddate = normalize_date_str(raw_ddate, field_name="勤策发货日期")
                    except ValueError as exc:
                        msg = f"勤策发货单 {deliv_doc} 日期格式异常 {raw_ddate!r}: {exc}"
                        diagnostics.append(
                            {"source": "发货单-日期异常", "status": "error", "detail": msg}
                        )
                        return AdapterResult(
                            package=None,
                            pre_errors=[msg],
                            warnings=warnings,
                            source_diagnostics=diagnostics,
                        )
                elif order_doc and order_doc in sales_orders:
                    ddate = str(sales_orders[order_doc]["business_date"])
                if not ddate:
                    continue

                bqty_raw = _pick(
                    str_dr,
                    (
                        "实发数量",
                        "发货数量",
                        "出库数量",
                        "基础数量",
                        "数量",
                        "base_qty",
                        "quantity",
                    ),
                )
                bqty_dec, bqty_bad = parse_optional_decimal(
                    bqty_raw if bqty_raw != "" else None
                )
                if bqty_bad or bqty_dec is None:
                    control_deliv_valid = False
                    warnings.append(
                        f"勤策发货单 {deliv_doc}/{sku} 实发数量缺失或异常: {bqty_raw!r}"
                    )
                    continue

                warehouses.setdefault(wh_name, make_warehouse_record(wh_name))
                products.setdefault(
                    sku, {"sku": sku, "name": sku_name, "base_category": "日配商品"}
                )
                if deliv_doc not in deliveries_hdr:
                    deliveries_hdr[deliv_doc] = {
                        "doc_no": deliv_doc,
                        "business_date": ddate,
                        "posted_at": f"{ddate}T18:00:00+08:00",
                        "warehouse_name": wh_name,
                        **({"sales_order_doc": order_doc} if order_doc else {}),
                    }
                    deliv_hdr_cnt += 1
                    dates_seen.add(ddate)

                deliv_line_seq[deliv_doc] = deliv_line_seq.get(deliv_doc, 0) + 1
                line_no_d = _pick(str_dr, ("行号", "line_no")) or str(deliv_line_seq[deliv_doc])
                dline_row: dict[str, Any] = {
                    "doc_no": deliv_doc,
                    "line_no": line_no_d,
                    "sku": sku,
                    "base_qty": _fmt_qty(bqty_dec),
                }
                if order_doc:
                    dline_row["order_doc_no"] = order_doc
                    if _pick(str_dr, ("来源行号", "order_line_no")):
                        dline_row["order_line_no"] = _pick(str_dr, ("来源行号", "order_line_no"))
                delivery_lines.append(dline_row)
                cur_deliv_lines += 1

                damt = _pick(str_dr, ("发货金额", "金额"))
                if damt:
                    damt_dec, damt_bad = parse_optional_decimal(damt)
                    if damt_bad:
                        control_deliv_valid = False
                        warnings.append(f"勤策发货单金额格式异常: {damt!r}")
                    elif damt_dec is not None:
                        control_deliv_amt += damt_dec

            diagnostics.append(
                {
                    "source": "发货单",
                    "status": "ok" if cur_deliv_lines else "zero_rows_filtered",
                    "detail": f"读取 {cur_deliv_lines} 条含 SKU 发货单明细行{sheet_note}",
                }
            )

    # 4. 月报（保留月粒度）
    monthly_cnt = 0
    for mf in monthly_files:
        if mf.suffix.lower() in (".csv", ".xlsx"):
            mres = load_tabular_with_meta(
                mf, expected_header_sets=_MONTHLY_HEADER_SETS, file_role="勤策月报"
            )
            files_read_meta.append(
                {
                    "file": mres.file,
                    "sheet_name": mres.sheet_name,
                    "header_row_index": mres.header_row_index,
                    "headers": mres.headers,
                    "grain": "monthly_summary",
                    "key_columns": ["月份", "员工/客户", "销售金额"],
                    "raw_row_count": mres.raw_row_count,
                    "skipped_cover_sheets": mres.skipped_sheets,
                    "status": mres.status,
                }
            )
            if mres.blocking_error:
                diagnostics.append(
                    {
                        "source": f"月报({mf.name})",
                        "status": mres.status,
                        "detail": mres.blocking_error,
                    }
                )
                return AdapterResult(
                    package=None,
                    pre_errors=[mres.blocking_error],
                    source_diagnostics=diagnostics,
                )
            mrows = list(mres.records)
        else:
            mdata, merr = load_json_dict(mf, file_role="勤策月报")
            if merr or mdata is None:
                err_msg = merr or f"勤策月报 {mf.name} JSON 解析失败"
                diagnostics.append(
                    {"source": f"月报({mf.name})", "status": "error", "detail": err_msg}
                )
                return AdapterResult(
                    package=None, pre_errors=[err_msg], source_diagnostics=diagnostics
                )
            raw_mrows = mdata.get("records")
            if raw_mrows is not None and not isinstance(raw_mrows, list):
                err_msg = f"勤策月报 {mf.name} records 字段必须为数组"
                diagnostics.append(
                    {"source": f"月报({mf.name})", "status": "error", "detail": err_msg}
                )
                return AdapterResult(
                    package=None, pre_errors=[err_msg], source_diagnostics=diagnostics
                )
            mrows = [dict(r) for r in (raw_mrows or []) if isinstance(r, dict)]
            files_read_meta.append(
                {
                    "file": mf.name,
                    "sheet_name": None,
                    "headers": sorted({k for r in mrows[:5] for k in r}),
                    "grain": "monthly_summary",
                    "key_columns": ["月份"],
                    "raw_row_count": len(mrows),
                    "status": "ok" if mrows else "zero_rows_filtered",
                }
            )
        if not mrows:
            diagnostics.append(
                {
                    "source": f"月报({mf.name})",
                    "status": "zero_rows_filtered",
                    "detail": "月报默认筛选结果为 0 行",
                }
            )
            continue
        for mr in mrows:
            extra_raw_docs.append(
                ("qince_monthly_report", _filter_whitelisted_row(mr, _QINCE_EVIDENCE_KEYS))
            )
            monthly_cnt += 1
        diagnostics.append(
            {
                "source": f"月报({mf.name})",
                "status": "partial_grain",
                "detail": f"保留月报汇总粒度 {len(mrows)} 行（不拆作单笔原单）",
            }
        )

    if not sales_orders and not deliveries_hdr and not extra_raw_docs:
        return AdapterResult(
            package=None,
            pre_errors=["勤策本次未发现有效直营订单、发货单、月报或拜访日报记录"],
            source_diagnostics=diagnostics,
        )

    coverage = [
        {
            "domain": "returns",
            "business_date": bd,
            "status": "missing",
            "reason": "勤策 SFA 来源未导出售后退货、商品明细与到账凭据",
        }
        for bd in sorted(dates_seen)
    ]

    tables: dict[str, list[dict[str, Any]]] = {}
    if customers:
        tables["customers"] = customer_rows(customers)
    if warehouses:
        tables["warehouses"] = list(warehouses.values())
    if sales_orders:
        tables["sales_orders"] = list(sales_orders.values())
    if products:
        tables["products"] = list(products.values())
    if sales_order_lines:
        tables["sales_order_lines"] = sales_order_lines
    if deliveries_hdr:
        tables["deliveries"] = list(deliveries_hdr.values())
    if delivery_lines:
        tables["delivery_lines"] = delivery_lines

    expected_dates = [
        str(d).strip()[:10] for d in (source_meta.get("expected_dates") or []) if str(d).strip()
    ]
    missing_dates_in_period = sorted(set(expected_dates) - dates_seen)

    cutoff_at = datetime.now(timezone.utc).isoformat()
    official_ctrl = source_meta.get("official_control_total")
    ctrl_sales_str = (
        _fmt_yuan(control_sales_lines_amt)
        if (sales_order_lines and control_sales_lines_valid)
        else None
    )
    ctrl_hdr_str = _fmt_yuan(control_hdr_amt) if (sales_orders and control_hdr_valid) else None
    eval_int = evaluate_source_integrity(
        page_info=page_info,
        official_ctrl=official_ctrl,
        computed_sales_yuan=ctrl_sales_str,
        computed_return_yuan=None,
        computed_header_order_yuan=ctrl_hdr_str,
        missing_dates_in_period=missing_dates_in_period,
    )
    receipt = build_reconciliation_receipt(
        source_dir=source_dir,
        vendor="勤策",
        connector_id=manifest.connector_id,
        tenant_id=tenant_id,
        account_name=account_name,
        files_read=files_read_meta,
        business_dates=sorted(dates_seen),
        cutoff_at=cutoff_at,
        source_totals={
            "unique_headers": len(sales_orders),
            "sales_order_lines": len(sales_order_lines),
            "delivery_headers": deliv_hdr_cnt,
            "monthly_report_rows": monthly_cnt,
            "visit_rows": visit_cnt,
            "daily_batches": daily_cnt,
            "control_sales_amount_yuan": ctrl_sales_str,
            "control_return_amount_yuan": None,
            "control_header_order_amount_yuan": ctrl_hdr_str,
            "control_pending_approval_amount_yuan": _fmt_yuan(control_pending_amt),
            "control_delivery_header_amount_yuan": (
                _fmt_yuan(control_deliv_amt) if control_deliv_valid else None
            ),
            "official_control_total": official_ctrl,
            "official_control_check": eval_int["official_control_check"],
            "integrity_status": eval_int["integrity_status"],
            "integrity_note": eval_int["integrity_note"],
            "source_integrity_ok": eval_int["source_integrity_ok"],
        },
        ingestion_breakdown={
            "header_only_orders": sum(
                1 for o in sales_orders.values() if o.get("order_status") == "header_only"
            ),
            "confirmed_orders": sum(
                1 for o in sales_orders.values() if o.get("order_status") == "confirmed"
            ),
            "pending_confirmation_orders": sum(
                1 for o in sales_orders.values() if o.get("order_status") == "pending_confirmation"
            ),
            "confirmed_sales_lines": len(sales_order_lines),
            "voided_orders_skipped": voided_orders_skipped,
            "delivery_header_rows": deliv_hdr_cnt,
            "delivery_lines": len(delivery_lines),
            "monthly_report_rows": monthly_cnt,
            "pagination_deduped_rows": order_page_dedup,
            "cross_format_deduped_rows": cross_format_order_dedup_skipped,
            "missing_price_or_qty_rows": missing_price_or_qty_rows,
        },
        coverage_and_gaps={
            "missing_pages": missing_pages,
            "excess_record_count": excess_order_rows,
            "page_count_reconciled": order_page_reconciled,
            "pagination_note": order_pagination_note,
            "pagination_grain": page_info.get("pagination_grain"),
            "unparseable_pagination_fields": qc_unparseable_pg,
            "missing_dates_in_period": missing_dates_in_period,
            "no_permission_tables": [
                d["source"] for d in diagnostics if d.get("status") == "no_permission"
            ],
            "missing_tables": [
                *(["直营订单商品行"] if not sales_order_lines else []),
                *(["售后退单"] if sales_orders else []),
            ],
            "zero_rows_filtered": [
                d["source"] for d in diagnostics if d.get("status") == "zero_rows_filtered"
            ],
        },
        business_confirmations=confirm_meta,
    )
    block_errors: list[str] = []
    if excess_order_rows > 0 or order_page_reconciled == "excess":
        block_errors.append(
            f"勤策直营订单条数超额阻断："
            f"{order_pagination_note or f'超出声明 {excess_order_rows} 条'}"
        )
    if missing_price_or_qty_rows > 0:
        sample_miss = ", ".join(missing_price_or_qty_details[:5])
        msg = (
            f"勤策直营订单商品行存在 {missing_price_or_qty_rows} 行缺失或格式异常的单价/数量"
            f"（{sample_miss}），严禁默认补 0，已阻断入账"
        )
        diagnostics.append({"source": "直营订单商品行-缺价缺量", "status": "error", "detail": msg})
        block_errors.append(msg)
    if eval_int["official_control_check"]["status"] == "mismatch":
        msg = str(eval_int["official_control_check"]["note"])
        diagnostics.append(
            {"source": "官方控制总数核对", "status": "count_mismatch", "detail": msg}
        )
        block_errors.append(msg)
    if block_errors:
        return AdapterResult(
            package=None,
            pre_errors=block_errors,
            warnings=warnings,
            source_diagnostics=diagnostics,
            reconciliation_receipt=receipt,
        )

    digest = build_package_digest(tables, coverage, extra_raw_docs)
    if not sales_orders:
        parts = []
        if deliv_hdr_cnt:
            parts.append(f"发货单单头 {deliv_hdr_cnt} 条（保留单头与金额，缺 SKU 不拆商品行）")
        if monthly_cnt:
            parts.append(f"月报汇总 {monthly_cnt} 条（保留月粒度，不生成逐笔交易）")
        if visit_cnt or daily_cnt:
            parts.append(f"拜访 {visit_cnt} 次 / 日报 {daily_cnt} 批")
        disclosure = [
            f"能回答：仅按现有报表粒度展示 —— {'；'.join(parts)}。",
            "不能回答：因缺少直营订单商品明细与售后退单，净销售额、退货与毛利暂不计算；补导直营订单与商品行后可解锁。",
        ]
    elif sales_order_lines:
        disclosure = [
            "能回答：已加载直营订单商品明细行（待审批单已自动剔除出已确认退前销售）及单头/拜访/日报粒度；因缺退货凭据，净销售额仍保持待核。",
            "勤策发货单表头当前含订单号与发货金额但缺 SKU；月报保留汇总粒度，不拆单笔交易。",
        ]
    else:
        disclosure = [
            "能回答：期间直营订单单头数、逐单订货金额（可点开 /d 原单）及拜访/日报执行次数。",
            "不能回答：商品明细构成、期间净销售额、销退金额、实发/签收、毛利与银行回款均保持待核。",
            "勤策发货单表头当前含订单号与发货金额但缺 SKU；月报保留汇总粒度，不拆单笔交易。",
        ]
    pkg = StandardPackage(
        tenant_id=tenant_id,
        batch_hash=digest,
        data_cutoff_at=cutoff_at,
        exporter_name=manifest.connector_id,
        tables=tables,
        source_system=manifest.system_code,
        coverage=coverage,
        extra_raw_docs=extra_raw_docs,
    )
    return AdapterResult(
        package=pkg,
        warnings=warnings,
        source_diagnostics=diagnostics,
        capability_disclosure=disclosure,
        reconciliation_receipt=receipt,
    )
