"""拉卡拉（云掌柜 B2B 分页订单/退款/交接单 + 云收银库存/出库）标准包适配器。"""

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
    parse_optional_decimal,
    read_connector_confirmation,
    read_source_auth_status,
)
from shangmao.connectors.manifest import ConnectorManifest
from shangmao.ingest.standard_package import StandardPackage

_POS_STOCK_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("商品名", "总库存"),
    ("商品名称", "总库存"),
    ("商品名", "仓库库存"),
    ("商品名称", "仓库库存"),
)
_POS_OUT_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("出库单号", "出库类型"),
    ("出库单号", "出库数量/重量"),
    ("出库单号", "出库数量"),
)
_SALES_SUMMARY_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("日期", "销售额"),
    ("日期", "净销售额"),
    ("日期", "实收金额"),
    ("日期", "销售金额"),
    ("业务日期", "销售额"),
    ("统计日期", "销售额"),
)
_HANDOVER_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("交接单号", "实发件数"),
    ("交接单号", "来源订单号"),
    ("交接单号", "货号"),
    ("doc_no", "base_qty"),
)


def _cents_to_yuan_str(val: Any) -> str:
    d = val if isinstance(val, Decimal) else Decimal(str(val))
    return f"{(d / Decimal(100)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}"


def _fmt_qty(val: Any) -> str:
    d = val if isinstance(val, Decimal) else Decimal(str(val))
    return str(int(d)) if d == d.to_integral_value() else str(d.normalize())


def _round_cents(val: Decimal) -> int:
    return int(val.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def load_lakala_package(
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

    b2b_order_files = collect_unique_files(source_dir, ("*订单查询*.json", "*order*list*.json"))
    handover_files = collect_unique_files(source_dir, ("*交接单*.csv", "*交接单*.xlsx"))
    pos_stock_files = collect_unique_files(
        source_dir,
        ("*商品列表*.csv", "*商品列表*.xlsx", "*商品库存*.csv", "*商品库存*.xlsx"),
    )
    pos_out_files = collect_unique_files(source_dir, ("*出库明细*.csv", "*出库明细*.xlsx"))
    sales_summary_files = collect_unique_files(
        source_dir,
        (
            "*sales_summary*.csv",
            "*sales_summary*.xlsx",
            "*sales_summary*.json",
            "*销售汇总*.csv",
            "*销售汇总*.xlsx",
            "*销售综合*.csv",
        ),
    )

    extra_raw_docs: list[tuple[str, dict[str, Any]]] = []
    files_read_meta: list[dict[str, Any]] = []
    warnings: list[str] = []
    pos_dates: set[str] = set()

    # 云收银（b2c-merchant-admin）通道诊断与记录保留
    pos_stock_cnt = 0
    pos_out_cnt = 0
    sum_cnt = 0
    for psf in pos_stock_files:
        res = load_tabular_with_meta(
            psf, expected_header_sets=_POS_STOCK_HEADER_SETS, file_role="云收银商品库存列表"
        )
        files_read_meta.append(
            {
                "file": res.file,
                "sheet_name": res.sheet_name,
                "header_row_index": res.header_row_index,
                "headers": res.headers,
                "grain": "pos_inventory_snapshot",
                "key_columns": ["商品名", "条码", "总库存", "仓库库存"],
                "raw_row_count": res.raw_row_count,
                "skipped_cover_sheets": res.skipped_sheets,
                "status": res.status,
            }
        )
        if res.blocking_error:
            diagnostics.append(
                {
                    "source": f"云收银商品列表({psf.name})",
                    "status": res.status,
                    "detail": res.blocking_error,
                }
            )
            return AdapterResult(
                package=None, pre_errors=[res.blocking_error], source_diagnostics=diagnostics
            )
        for sr in res.records:
            extra_raw_docs.append(("lakala_pos_product_stock", dict(sr)))
            pos_stock_cnt += 1
        diagnostics.append(
            {
                "source": "云收银商户后台-商品库存列表",
                "status": "ok" if res.records else "zero_rows_filtered",
                "detail": f"读取 {len(res.records)} 行商品库存（需与 B2B 权限定界区分）",
            }
        )
    for pof in pos_out_files:
        res = load_tabular_with_meta(
            pof, expected_header_sets=_POS_OUT_HEADER_SETS, file_role="云收银仓储出库明细"
        )
        files_read_meta.append(
            {
                "file": res.file,
                "sheet_name": res.sheet_name,
                "header_row_index": res.header_row_index,
                "headers": res.headers,
                "grain": "pos_outbound",
                "key_columns": ["出库单号", "创建时间", "出库数量/重量"],
                "raw_row_count": res.raw_row_count,
                "skipped_cover_sheets": res.skipped_sheets,
                "status": res.status,
            }
        )
        if res.blocking_error:
            diagnostics.append(
                {
                    "source": f"云收银出库明细({pof.name})",
                    "status": res.status,
                    "detail": res.blocking_error,
                }
            )
            return AdapterResult(
                package=None, pre_errors=[res.blocking_error], source_diagnostics=diagnostics
            )
        for o_row in res.records:
            extra_raw_docs.append(("lakala_pos_outbound", dict(o_row)))
            pos_out_cnt += 1
            od = str(o_row.get("创建时间") or o_row.get("出库时间") or "")[:10]
            if od:
                pos_dates.add(od)
        diagnostics.append(
            {
                "source": "云收银商户后台-仓储出库明细",
                "status": "ok" if res.records else "zero_rows_filtered",
                "detail": (
                    f"读取 {len(res.records)} 行出库明细"
                    if res.records
                    else "当前筛选条件返回 0 行出库明细"
                ),
            }
        )
    for ssf in sales_summary_files:
        if ssf.suffix.lower() in (".csv", ".xlsx"):
            res = load_tabular_with_meta(
                ssf, expected_header_sets=_SALES_SUMMARY_HEADER_SETS, file_role="拉卡拉官方销售汇总"
            )
            files_read_meta.append(
                {
                    "file": res.file,
                    "sheet_name": res.sheet_name,
                    "header_row_index": res.header_row_index,
                    "headers": res.headers,
                    "grain": "official_sales_summary",
                    "key_columns": ["日期", "销售额", "退款金额", "净销售额"],
                    "raw_row_count": res.raw_row_count,
                    "skipped_cover_sheets": res.skipped_sheets,
                    "status": res.status,
                }
            )
            if res.blocking_error:
                diagnostics.append(
                    {
                        "source": f"官方销售汇总({ssf.name})",
                        "status": res.status,
                        "detail": res.blocking_error,
                    }
                )
                return AdapterResult(
                    package=None, pre_errors=[res.blocking_error], source_diagnostics=diagnostics
                )
            sum_rows: list[dict[str, Any]] = list(res.records)
        else:
            sdata, serr = load_json_dict(ssf, file_role="拉卡拉官方销售汇总")
            if serr or sdata is None:
                err_msg = serr or f"拉卡拉官方销售汇总 {ssf.name} JSON 解析失败"
                diagnostics.append(
                    {"source": f"官方销售汇总({ssf.name})", "status": "error", "detail": err_msg}
                )
                return AdapterResult(
                    package=None, pre_errors=[err_msg], source_diagnostics=diagnostics
                )
            raw_srows = sdata.get("records")
            if raw_srows is not None and not isinstance(raw_srows, list):
                err_msg = f"拉卡拉官方销售汇总 {ssf.name} records 字段必须为数组"
                diagnostics.append(
                    {"source": f"官方销售汇总({ssf.name})", "status": "error", "detail": err_msg}
                )
                return AdapterResult(
                    package=None, pre_errors=[err_msg], source_diagnostics=diagnostics
                )
            sum_rows = [dict(r) for r in (raw_srows or []) if isinstance(r, dict)]
            files_read_meta.append(
                {
                    "file": ssf.name,
                    "sheet_name": None,
                    "headers": sorted({k for r in sum_rows[:5] for k in r}),
                    "grain": "official_sales_summary",
                    "key_columns": ["日期", "净销售额"],
                    "raw_row_count": len(sum_rows),
                    "status": "ok" if sum_rows else "zero_rows_filtered",
                }
            )
        for sr in sum_rows:
            extra_raw_docs.append(("lakala_sales_summary", dict(sr)))
            sum_cnt += 1
            sd = str(sr.get("日期") or sr.get("业务日期") or "")[:10]
            if sd:
                pos_dates.add(sd)
        diagnostics.append(
            {
                "source": "拉卡拉官方销售汇总（对账基准）",
                "status": "ok" if sum_rows else "zero_rows_filtered",
                "detail": f"读取 {len(sum_rows)} 条官方销售汇总记录（仅作同期对账基准）",
            }
        )

    cutoff_at = datetime.now(timezone.utc).isoformat()
    official_ctrl = source_meta.get("official_control_total")

    if not b2b_order_files:
        diagnostics.append(
            {
                "source": "云掌柜 B2B-销售订单/退款",
                "status": "missing_table",
                "detail": (
                    "未发现 B2B 订单导出（若仅使用云收银商品库存/出库与销售汇总，已按现有范围接入）"
                ),
            }
        )
        if not extra_raw_docs:
            return AdapterResult(
                package=None,
                pre_errors=[
                    "未发现拉卡拉 B2B 订单或云收银库存/出库/汇总导出文件"
                    "（请先检查导出目录或核准云掌柜 B2B / 云收银权限）"
                ],
                source_diagnostics=diagnostics,
            )
        pos_eval = evaluate_source_integrity(
            page_info={
                "page_count_reconciled": "unavailable",
                "missing_pages": [],
                "excess_record_count": 0,
            },
            official_ctrl=official_ctrl,
            computed_sales_yuan=None,
            computed_return_yuan=None,
        )
        digest = build_package_digest({}, [], extra_raw_docs)
        disclosure = [
            (
                "权限定界：当前仅提供云收银商户后台导出（商品库存/仓储出库明细）"
                "及可选官方销售汇总，已在该范围内入库留痕。"
            ),
            (
                "未接云掌柜 B2B 订单/退款/交接单（如实际有开通需单独核权与导出），"
                "逐单原单、B2B 履约达成率与净销售暂不启用，绝不虚构仓库或订单行。"
            ),
        ]
        receipt = build_reconciliation_receipt(
            source_dir=source_dir,
            vendor="拉卡拉",
            connector_id=manifest.connector_id,
            tenant_id=tenant_id,
            account_name=account_name,
            files_read=files_read_meta,
            business_dates=sorted(pos_dates),
            cutoff_at=cutoff_at,
            source_totals={
                "unique_headers": 0,
                "control_sales_amount_yuan": None,
                "control_refund_amount_yuan": None,
                "pos_stock_rows": pos_stock_cnt,
                "pos_outbound_rows": pos_out_cnt,
                "sales_summary_rows": sum_cnt,
                "official_control_total": official_ctrl,
                "official_control_check": pos_eval["official_control_check"],
                "integrity_status": pos_eval["integrity_status"],
                "integrity_note": pos_eval["integrity_note"],
                "source_integrity_ok": pos_eval["source_integrity_ok"],
            },
            ingestion_breakdown={
                "pos_stock_rows": pos_stock_cnt,
                "pos_outbound_rows": pos_out_cnt,
                "sales_summary_rows": sum_cnt,
            },
            coverage_and_gaps={
                "missing_tables": ["云掌柜 B2B 订单与交接单"],
                "no_permission_tables": [
                    d["source"] for d in diagnostics if d.get("status") == "no_permission"
                ],
            },
            business_confirmations=confirm_meta,
        )
        if pos_eval["official_control_check"]["status"] == "mismatch":
            msg = str(pos_eval["official_control_check"]["note"])
            diagnostics.append(
                {"source": "官方控制总数核对", "status": "count_mismatch", "detail": msg}
            )
            return AdapterResult(
                package=None,
                pre_errors=[msg],
                source_diagnostics=diagnostics,
                reconciliation_receipt=receipt,
            )
        pkg = StandardPackage(
            tenant_id=tenant_id,
            batch_hash=digest,
            data_cutoff_at=cutoff_at,
            exporter_name=manifest.connector_id,
            tables={},
            source_system=manifest.system_code,
            coverage=[],
            extra_raw_docs=extra_raw_docs,
        )
        return AdapterResult(
            package=pkg,
            source_diagnostics=diagnostics,
            capability_disclosure=disclosure,
            reconciliation_receipt=receipt,
        )

    customers: dict[str, dict[str, Any]] = {}
    products: dict[str, dict[str, Any]] = {}
    warehouses: dict[str, dict[str, Any]] = {}
    sales_orders: dict[str, dict[str, Any]] = {}
    sales_order_lines: list[dict[str, Any]] = []
    returns_hdr: dict[str, dict[str, Any]] = {}
    return_lines: list[dict[str, Any]] = []
    deliveries_hdr: dict[str, dict[str, Any]] = {}
    delivery_lines: list[dict[str, Any]] = []

    seen_order_sigs: dict[str, tuple[Any, ...]] = {}
    seen_item_sigs: dict[tuple[str, str, str], tuple[Any, ...]] = {}
    dup_order_conflicts: list[str] = []
    dedup_pages = 0
    order_dates: set[str] = set()
    cross_period_adjustments: list[dict[str, Any]] = []
    b2b_json_payloads: dict[str, dict[str, Any]] = {}
    control_sales_cents = 0
    control_sales_valid = True
    control_refund_cents = 0
    control_refund_valid = True
    missing_price_or_qty_rows = 0
    missing_price_or_qty_details: list[str] = []
    malformed_refund_rows = 0
    malformed_refund_details: list[str] = []

    for jf in b2b_order_files:
        payload, jerr = load_json_dict(jf, file_role="云掌柜 B2B 订单查询")
        if jerr or payload is None:
            err_msg = jerr or f"云掌柜 B2B 订单查询 {jf.name} JSON 解析失败"
            diagnostics.append(
                {"source": f"云掌柜 B2B-销售订单({jf.name})", "status": "error", "detail": err_msg}
            )
            return AdapterResult(
                package=None, pre_errors=[err_msg], source_diagnostics=diagnostics
            )
        raw_orders = payload.get("orders")
        if raw_orders is not None and not isinstance(raw_orders, list):
            err_msg = f"云掌柜 B2B 订单查询 {jf.name} orders 字段必须为数组"
            diagnostics.append(
                {"source": f"云掌柜 B2B-销售订单({jf.name})", "status": "error", "detail": err_msg}
            )
            return AdapterResult(
                package=None, pre_errors=[err_msg], source_diagnostics=diagnostics
            )
        b2b_json_payloads[jf.name] = payload
        orders_raw = [dict(o) for o in (raw_orders or []) if isinstance(o, dict)]
        files_read_meta.append(
            {
                "file": jf.name,
                "sheet_name": None,
                "headers": [
                    "shopId",
                    "dataNumber",
                    "salesOrderItems",
                    "actualUnitPrice",
                    "refundAmount",
                ],
                "grain": "b2b_sales_order_and_items",
                "key_columns": ["shopId", "dataNumber", "item.id"],
                "raw_row_count": len(orders_raw),
                "page": payload.get("page") or payload.get("pageNo"),
                "total_pages": payload.get("total_pages") or payload.get("totalPages"),
                "status": "ok" if orders_raw else "zero_rows_filtered",
            }
        )
        for order in orders_raw:
            shop_id = str(order.get("shopId") or "")
            doc_no = str(order.get("dataNumber") or "").strip()
            if not doc_no:
                continue
            ctime = str(order.get("creationTime") or "")
            bdate = ctime[:10]
            posted_at = ctime if "T" in ctime else f"{bdate}T12:00:00+08:00"
            cust_id = str(order.get("customerId") or doc_no)
            cust_name = str(order.get("customerName") or cust_id)
            raw_items = [
                dict(it) for it in (order.get("salesOrderItems") or []) if isinstance(it, dict)
            ]
            items_sig = tuple(
                (
                    str(it.get("id") or f"{doc_no}-{i}"),
                    str(it.get("skuCode") or "").strip(),
                    str(it.get("quantity")),
                    str(it.get("actualUnitPrice")),
                    str(it.get("refundedQuantity")),
                    str(it.get("refundAmount")),
                )
                for i, it in enumerate(raw_items, 1)
            )
            order_sig = (
                shop_id,
                bdate,
                cust_name,
                str(order.get("actualTotalPrice")),
                items_sig,
            )
            if doc_no in seen_order_sigs:
                if seen_order_sigs[doc_no] != order_sig:
                    dup_order_conflicts.append(doc_no)
                else:
                    dedup_pages += 1
                continue
            seen_order_sigs[doc_no] = order_sig

            order_dates.add(bdate)
            customers.setdefault(
                cust_name,
                {"external_code": cust_id, "name": cust_name, "customer_role": "terminal"},
            )
            sales_orders[doc_no] = {
                "doc_no": doc_no,
                "business_date": bdate,
                "posted_at": posted_at,
                "customer_name": cust_name,
                "shopId": shop_id,
                "orderExternalId": str(order.get("id") or ""),
                "actualTotalPrice_cents": (
                    str(order.get("actualTotalPrice"))
                    if order.get("actualTotalPrice") is not None
                    else ""
                ),
            }

            for idx, item in enumerate(raw_items, 1):
                item_id = str(item.get("id") or f"{doc_no}-{idx}")
                sku = str(item.get("skuCode") or "").strip()
                sku_name = str(item.get("skuName") or sku)
                unit = str(item.get("salesUnit") or "件")
                qty_dec, qty_bad = parse_optional_decimal(item.get("quantity"))
                price_cents_dec, price_bad = parse_optional_decimal(item.get("actualUnitPrice"))
                ikey = (shop_id, doc_no, item_id)
                isig = (
                    sku,
                    str(qty_dec),
                    str(price_cents_dec),
                    str(item.get("refundedQuantity")),
                    str(item.get("refundAmount")),
                )
                if ikey in seen_item_sigs:
                    if seen_item_sigs[ikey] != isig:
                        dup_order_conflicts.append(f"{doc_no}/{item_id}")
                    continue
                seen_item_sigs[ikey] = isig

                products.setdefault(
                    sku,
                    {
                        "sku": sku,
                        "name": sku_name,
                        "base_category": str(item.get("categoryName") or "日配食品"),
                    },
                )
                if qty_dec is None or qty_bad or price_cents_dec is None or price_bad:
                    missing_price_or_qty_rows += 1
                    missing_price_or_qty_details.append(f"{doc_no}/{sku or item_id}")
                    control_sales_valid = False
                    sol_row: dict[str, Any] = {
                        "doc_no": doc_no,
                        "line_no": item_id,
                        "sku": sku,
                        "trade_unit": unit,
                        "trade_qty": _fmt_qty(qty_dec) if qty_dec is not None else None,
                        "trade_unit_price": (
                            _cents_to_yuan_str(price_cents_dec)
                            if price_cents_dec is not None
                            else None
                        ),
                        "base_unit": unit,
                        "base_qty": _fmt_qty(qty_dec) if qty_dec is not None else None,
                        "ordered_base_qty": _fmt_qty(qty_dec) if qty_dec is not None else None,
                        "lakala_item_id": item_id,
                    }
                    sales_order_lines.append(sol_row)
                    continue

                control_sales_cents += _round_cents(qty_dec * price_cents_dec)
                sol_row = {
                    "doc_no": doc_no,
                    "line_no": item_id,
                    "sku": sku,
                    "trade_unit": unit,
                    "trade_qty": _fmt_qty(qty_dec),
                    "trade_unit_price": _cents_to_yuan_str(price_cents_dec),
                    "base_unit": unit,
                    "base_qty": _fmt_qty(qty_dec),
                    "ordered_base_qty": _fmt_qty(qty_dec),
                    "lakala_item_id": item_id,
                    "actualUnitPrice_cents": str(_round_cents(price_cents_dec)),
                    "actualTotalPrice_cents": (
                        str(item.get("actualTotalPrice"))
                        if item.get("actualTotalPrice") is not None
                        else ""
                    ),
                }
                sales_order_lines.append(sol_row)

                ref_qty_dec, ref_qty_bad = parse_optional_decimal(item.get("refundedQuantity"))
                ref_amt_dec, ref_amt_bad = parse_optional_decimal(item.get("refundAmount"))
                if (
                    ref_qty_bad
                    or ref_amt_bad
                    or (ref_qty_dec is not None and ref_qty_dec < 0)
                    or (ref_amt_dec is not None and ref_amt_dec < 0)
                ):
                    malformed_refund_rows += 1
                    malformed_refund_details.append(f"{doc_no}/{sku or item_id}")
                    control_refund_valid = False
                    continue
                has_pos_ref_qty = ref_qty_dec is not None and ref_qty_dec > 0
                has_pos_ref_amt = ref_amt_dec is not None and ref_amt_dec > 0
                if has_pos_ref_qty and ref_amt_dec is None:
                    malformed_refund_rows += 1
                    malformed_refund_details.append(f"{doc_no}/{sku or item_id}(缺退款金额)")
                    control_refund_valid = False
                    continue
                if has_pos_ref_qty or has_pos_ref_amt:
                    ref_qty = ref_qty_dec if ref_qty_dec is not None else Decimal(0)
                    ref_amt_cents = ref_amt_dec if ref_amt_dec is not None else Decimal(0)
                    ret_date = str(item.get("refundDate") or order.get("refundDate") or bdate)[:10]
                    if ret_date[:7] != bdate[:7]:
                        cross_period_adjustments.append(
                            {
                                "order_doc_no": doc_no,
                                "order_date": bdate,
                                "refund_date": ret_date,
                                "refund_amount_yuan": _cents_to_yuan_str(ref_amt_cents),
                                "note": "B2B 退款日期与原下单月份跨期",
                            }
                        )
                    if has_pos_ref_qty:
                        # 严格三态：显式 0 退款额（如换货不退款）保留 0，绝不改写为 数量×单价
                        effective_ref_amt_cents = ref_amt_cents
                        ret_unit_cents = ref_amt_cents / ref_qty
                        ret_trade_qty = ref_qty
                        ret_base_qty = ref_qty
                        refund_kind = "qty_and_amount"
                    else:
                        effective_ref_amt_cents = ref_amt_cents
                        ret_unit_cents = ref_amt_cents
                        ret_trade_qty = Decimal("1")
                        ret_base_qty = Decimal("0")
                        refund_kind = "amount_only"
                    eff_ref_int = _round_cents(effective_ref_amt_cents)
                    control_refund_cents += eff_ref_int
                    ret_doc = f"RET-{doc_no}"
                    returns_hdr.setdefault(
                        ret_doc,
                        {
                            "doc_no": ret_doc,
                            "business_date": ret_date,
                            "posted_at": posted_at,
                            "customer_name": cust_name,
                        },
                    )
                    return_lines.append(
                        {
                            "doc_no": ret_doc,
                            "line_no": item_id,
                            "sku": sku,
                            "order_doc_no": doc_no,
                            "order_line_no": item_id,
                            "trade_unit": unit,
                            "trade_qty": _fmt_qty(ret_trade_qty),
                            "trade_unit_price": _cents_to_yuan_str(ret_unit_cents),
                            "base_unit": unit,
                            "base_qty": _fmt_qty(ret_base_qty),
                            "received_base_qty": "0" if refund_kind == "amount_only" else None,
                            "refund_kind": refund_kind,
                            "refundAmount_cents": str(eff_ref_int),
                        }
                    )

    if dup_order_conflicts:
        conflict_list = ", ".join(sorted(set(dup_order_conflicts))[:5])
        msg = f"云掌柜 B2B 订单单号/行标识重复且内容冲突，已阻断入账: {conflict_list}"
        diagnostics.append(
            {"source": "云掌柜 B2B-销售订单", "status": "count_mismatch", "detail": msg}
        )
        return AdapterResult(
            package=None, pre_errors=[msg], warnings=warnings, source_diagnostics=diagnostics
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
    b2b_page_info = extract_page_info_from_files(
        b2b_order_files,
        b2b_json_payloads,
        deduped_count=dedup_pages,
        declared_total_count=declared_total_cnt,
        declared_total_pages=declared_total_pgs,
        pagination_grain="order",
    )
    missing_b2b_pages = list(b2b_page_info["missing_pages"])
    b2b_page_reconciled = str(b2b_page_info.get("page_count_reconciled") or "unavailable")
    b2b_pagination_note = b2b_page_info.get("pagination_note")
    excess_b2b_rows = int(b2b_page_info.get("excess_record_count") or 0)
    b2b_unparseable_pg = list(b2b_page_info.get("unparseable_pagination_fields") or [])
    if excess_b2b_rows > 0 or b2b_page_reconciled == "excess":
        msg = (
            f"云掌柜 B2B 订单条数超额阻断："
            f"{b2b_pagination_note or f'超出声明总数 {excess_b2b_rows} 条'}"
        )
        warnings.append(msg)
        diagnostics.append(
            {"source": "云掌柜 B2B-分页完整性", "status": "count_mismatch", "detail": msg}
        )
    elif missing_b2b_pages:
        msg = (
            f"云掌柜 B2B 订单导出缺页：已读取页 {b2b_page_info['pages_detected']}，"
            f"缺第 {', '.join(str(p) for p in missing_b2b_pages)} 页，全量销售与退款完整性待核"
        )
        warnings.append(msg)
        diagnostics.append(
            {"source": "云掌柜 B2B-分页完整性", "status": "incomplete_coverage", "detail": msg}
        )
    elif b2b_page_reconciled == "missing" or b2b_unparseable_pg:
        msg = (
            f"云掌柜 B2B 订单{b2b_pagination_note or '去重后明细数少于声明总数'}，"
            "全量销售与退款完整性待核"
        )
        warnings.append(msg)
        diagnostics.append(
            {"source": "云掌柜 B2B-分页完整性", "status": "incomplete_coverage", "detail": msg}
        )

    diagnostics.append(
        {
            "source": "云掌柜 B2B-销售订单/退款",
            "status": "ok",
            "detail": (
                f"读取 {len(sales_orders)} 单 {len(sales_order_lines)} 行"
                f"（分页去重 {dedup_pages} 次，分->元精确换算，"
                f"含 {len(return_lines)} 条已确认退款行）"
            ),
        }
    )

    missing_wh_deliveries = 0
    missing_handover_qty_rows = 0
    missing_handover_qty_details: list[str] = []
    for hf in handover_files:
        hres = load_tabular_with_meta(
            hf, expected_header_sets=_HANDOVER_HEADER_SETS, file_role="拉卡拉仓库交接单"
        )
        files_read_meta.append(
            {
                "file": hres.file,
                "sheet_name": hres.sheet_name,
                "header_row_index": hres.header_row_index,
                "headers": hres.headers,
                "grain": "delivery_handover",
                "key_columns": ["交接单号", "来源订单号", "来源行标识", "货号", "实发件数"],
                "raw_row_count": hres.raw_row_count,
                "skipped_cover_sheets": hres.skipped_sheets,
                "status": hres.status,
            }
        )
        if hres.blocking_error:
            diagnostics.append(
                {
                    "source": f"仓库交接单({hf.name})",
                    "status": hres.status,
                    "detail": hres.blocking_error,
                }
            )
            return AdapterResult(
                package=None, pre_errors=[hres.blocking_error], source_diagnostics=diagnostics
            )
        for hrec in hres.records:
            d_doc = str(hrec.get("交接单号") or hrec.get("doc_no") or "").strip()
            o_doc = str(hrec.get("来源订单号") or hrec.get("order_doc_no") or "").strip()
            o_line = str(hrec.get("来源行标识") or hrec.get("order_line_no") or "").strip()
            sku = str(hrec.get("货号") or hrec.get("商品编码") or hrec.get("sku") or "").strip()
            h_qty_raw = hrec.get("实发件数")
            if h_qty_raw is None or str(h_qty_raw).strip() == "":
                h_qty_raw = hrec.get("base_qty")
            h_qty_dec, h_qty_bad = parse_optional_decimal(h_qty_raw)
            ddate = str(hrec.get("出库日期") or hrec.get("business_date") or "").strip()[:10]
            wh_name = str(hrec.get("仓库名称") or hrec.get("warehouse_name") or "").strip()
            if not d_doc or not sku or not ddate:
                continue
            if h_qty_dec is None or h_qty_bad:
                missing_handover_qty_rows += 1
                missing_handover_qty_details.append(f"{d_doc}/{sku}")
                continue
            if wh_name:
                warehouses.setdefault(wh_name, {"name": wh_name, "warehouse_type": "main"})
            else:
                missing_wh_deliveries += 1
            if d_doc not in deliveries_hdr:
                hdr: dict[str, Any] = {
                    "doc_no": d_doc,
                    "business_date": ddate,
                    "posted_at": f"{ddate}T12:00:00+08:00",
                    "sales_order_doc": o_doc or None,
                    "warehouse_name": wh_name or None,
                }
                deliveries_hdr[d_doc] = hdr
            else:
                if deliveries_hdr[d_doc]["business_date"] != ddate:
                    return AdapterResult(
                        package=None,
                        pre_errors=[f"交接单 {d_doc} 在同批内存在不同出库日期冲突"],
                        source_diagnostics=diagnostics,
                    )
                if deliveries_hdr[d_doc]["sales_order_doc"] != (o_doc or None):
                    deliveries_hdr[d_doc]["sales_order_doc"] = None
            dline: dict[str, Any] = {
                "doc_no": d_doc,
                "line_no": o_line or str(len(delivery_lines) + 1),
                "sku": sku,
                "base_qty": _fmt_qty(h_qty_dec),
                "order_doc_no": o_doc or None,
                "order_line_no": o_line or None,
                "signed_base_qty": None,
            }
            for hk, hv in hrec.items():
                if hk not in dline and hv != "":
                    dline[hk] = hv
            delivery_lines.append(dline)

    if deliveries_hdr:
        no_wh_cnt = len(
            {d["doc_no"] for d in deliveries_hdr.values() if not d.get("warehouse_name")}
        )
        wh_note = (
            f"（其中 {no_wh_cnt} 张缺仓库字段，按「仓库未知交接证据」保留原单行关联，未虚构仓库）"
            if missing_wh_deliveries
            else ""
        )
        diagnostics.append(
            {
                "source": "仓库另附交接单",
                "status": "partial_grain" if missing_wh_deliveries else "ok",
                "detail": (
                    f"加载 {len(deliveries_hdr)} 单 {len(delivery_lines)} 行实发交接凭据{wh_note}"
                ),
            }
        )
    else:
        diagnostics.append(
            {
                "source": "仓库另附交接单",
                "status": "missing_table",
                "detail": "未提供出库交接单，实发基础量将保持待核",
            }
        )

    b2b_pg_incomplete = bool(
        missing_b2b_pages
        or b2b_page_reconciled in ("missing", "excess")
        or b2b_unparseable_pg
    )
    coverage = [
        {
            "domain": "returns",
            "business_date": bd,
            "status": "missing" if b2b_pg_incomplete else "complete",
            "reason": (
                f"B2B 分页导出缺第 {', '.join(str(p) for p in missing_b2b_pages)} 页，当期净销待核"
                if missing_b2b_pages
                else (
                    f"B2B 分页完整性异常（{b2b_pagination_note or b2b_page_reconciled}），"
                    "当期净销待核"
                    if b2b_pg_incomplete
                    else "拉卡拉 B2B 订单行内嵌经办人确认的当期退款金额与数量"
                )
            ),
        }
        for bd in sorted(order_dates)
    ]

    tables: dict[str, list[dict[str, Any]]] = {
        "customers": list(customers.values()),
        "products": list(products.values()),
        "sales_orders": list(sales_orders.values()),
        "sales_order_lines": sales_order_lines,
    }
    if warehouses:
        tables["warehouses"] = list(warehouses.values())
    if returns_hdr:
        tables["returns"] = list(returns_hdr.values())
    if return_lines:
        tables["return_lines"] = return_lines
    if deliveries_hdr:
        tables["deliveries"] = list(deliveries_hdr.values())
    if delivery_lines:
        tables["delivery_lines"] = delivery_lines

    expected_dates = [
        str(d).strip()[:10] for d in (source_meta.get("expected_dates") or []) if str(d).strip()
    ]
    missing_dates_in_period = sorted(set(expected_dates) - order_dates)

    ctrl_sales_str = _cents_to_yuan_str(control_sales_cents) if control_sales_valid else None
    ctrl_refund_str = _cents_to_yuan_str(control_refund_cents) if control_refund_valid else None
    ctrl_net_str = (
        _cents_to_yuan_str(control_sales_cents - control_refund_cents)
        if (control_sales_valid and control_refund_valid)
        else None
    )
    eval_int = evaluate_source_integrity(
        page_info=b2b_page_info,
        official_ctrl=official_ctrl,
        computed_sales_yuan=ctrl_sales_str,
        computed_return_yuan=ctrl_refund_str,
        computed_net_yuan=ctrl_net_str,
        missing_dates_in_period=missing_dates_in_period,
    )

    receipt = build_reconciliation_receipt(
        source_dir=source_dir,
        vendor="拉卡拉",
        connector_id=manifest.connector_id,
        tenant_id=tenant_id,
        account_name=account_name,
        files_read=files_read_meta,
        business_dates=[*order_dates, *pos_dates],
        cutoff_at=cutoff_at,
        source_totals={
            "unique_headers": len(sales_orders) + len(returns_hdr) + len(deliveries_hdr),
            "sales_orders": len(sales_orders),
            "sales_order_lines": len(sales_order_lines),
            "return_headers": len(returns_hdr),
            "delivery_headers": len(deliveries_hdr),
            "delivery_lines": len(delivery_lines),
            "return_lines": len(return_lines),
            "control_sales_amount_yuan": ctrl_sales_str,
            "control_refund_amount_yuan": ctrl_refund_str,
            "control_net_amount_yuan": ctrl_net_str,
            "official_control_total": official_ctrl,
            "official_control_check": eval_int["official_control_check"],
            "integrity_status": eval_int["integrity_status"],
            "integrity_note": eval_int["integrity_note"],
            "source_integrity_ok": eval_int["source_integrity_ok"],
        },
        ingestion_breakdown={
            "confirmed_sales_lines": len(sales_order_lines),
            "confirmed_return_lines": len(return_lines),
            "delivery_lines": len(delivery_lines),
            "deliveries_missing_warehouse": sum(
                1 for d in deliveries_hdr.values() if not d.get("warehouse_name")
            ),
            "pagination_deduped_orders": dedup_pages,
            "missing_price_or_qty_rows": missing_price_or_qty_rows,
            "missing_handover_qty_rows": missing_handover_qty_rows,
        },
        coverage_and_gaps={
            "missing_pages": missing_b2b_pages,
            "excess_record_count": excess_b2b_rows,
            "page_count_reconciled": b2b_page_reconciled,
            "pagination_note": b2b_pagination_note,
            "pagination_grain": b2b_page_info.get("pagination_grain"),
            "unparseable_pagination_fields": b2b_unparseable_pg,
            "missing_dates_in_period": missing_dates_in_period,
            "cross_period_return_adjustments": cross_period_adjustments,
            "no_permission_tables": [
                d["source"] for d in diagnostics if d.get("status") == "no_permission"
            ],
            "missing_tables": [
                d["source"] for d in diagnostics if d.get("status") == "missing_table"
            ],
        },
        business_confirmations=confirm_meta,
    )
    block_errors: list[str] = []
    if excess_b2b_rows > 0 or b2b_page_reconciled == "excess":
        block_errors.append(
            f"云掌柜 B2B 订单条数超额阻断："
            f"{b2b_pagination_note or f'超出声明 {excess_b2b_rows} 条'}"
        )
    if missing_price_or_qty_rows > 0:
        sample_miss = ", ".join(missing_price_or_qty_details[:5])
        msg = (
            f"云掌柜 B2B 订单明细存在 {missing_price_or_qty_rows} 行缺失或格式异常的单价/数量"
            f"（{sample_miss}），严禁默认补 0，已阻断入账"
        )
        diagnostics.append({"source": "云掌柜 B2B-缺价缺量", "status": "error", "detail": msg})
        block_errors.append(msg)
    if malformed_refund_rows > 0:
        sample_mref = ", ".join(malformed_refund_details[:5])
        msg = (
            f"云掌柜 B2B 订单明细存在 {malformed_refund_rows} 行退款数值格式异常"
            f"（{sample_mref}），已阻断入账"
        )
        diagnostics.append({"source": "云掌柜 B2B-退款数值异常", "status": "error", "detail": msg})
        block_errors.append(msg)
    if missing_handover_qty_rows > 0:
        sample_hq = ", ".join(missing_handover_qty_details[:5])
        msg = (
            f"拉卡拉仓库交接单存在 {missing_handover_qty_rows} 行实发件数缺失或格式异常"
            f"（{sample_hq}），严禁默认补 0 或静默丢弃，已阻断入账"
        )
        diagnostics.append({"source": "仓库交接单-数值异常", "status": "error", "detail": msg})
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
    disclosure = [
        "权限分界：已单独识别云收银商户后台（商品库存/出库明细）与云掌柜 B2B（订单/退款/交接单）。",
        (
            "已处理分→元精确换算、翻页订单头与订单行（shopId + dataNumber + item.id）去重，"
            "并保留原始行标识。"
        ),
        "无仓库名的交接单按「仓库未知」入库保留原单行交接证据，绝不虚构仓库；未覆盖订单、签收与退货回仓继续标待核。",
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
