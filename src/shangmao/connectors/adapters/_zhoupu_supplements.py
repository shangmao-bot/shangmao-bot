"""舟谱 ERP 补充业务表入湖阶段（临期/应收/采购/出库/成本回填/客户管辖/盈亏/费用/资金/盘点）。"""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from shangmao.connectors.adapters import (
    load_tabular_with_meta,
    make_warehouse_record,
    parse_optional_decimal,
)
from shangmao.connectors.adapters._common import (
    _REP_SPLIT_RE,
    _extract_date_from_filename,
    _extract_doc_date,
    _file_entry_meta,
    _fmt_qty,
    _fmt_yuan,
    _normalize_po_status,
    _parse_qty_with_unit,
    add_customer,
    extract_ap_snapshot_dict,
    extract_ar_aging_extras,
)
from shangmao.connectors.adapters._zhoupu_parsers import (
    _AP_HEADER_SETS,
    _AR_HEADER_SETS,
    _BANK_ACCOUNT_TOKENS,
    _CASHFLOW_HEADER_SETS,
    _CUSTOMER_MASTER_HEADER_SETS,
    _DELIVERY_HEADER_SETS,
    _DISPATCH_HEADER_SETS,
    _EXPIRY_HEADER_SETS,
    _FEE_SUMMARY_HEADER_SETS,
    _PO_HEADER_SETS,
    _PROFIT_LOSS_HEADER_SETS,
    _STOCK_COUNT_HEADER_SETS,
    _TRANSFER_SUMMARY_HEADER_SETS,
    _extract_period_end_date,
    _extract_preamble_end_date,
    _extract_preamble_warehouse,
    _pick_zp_opt,
    _record_empty_tail_notice,
)


def load_zhoupu_supplemental_tables(
    *,
    products: dict[str, dict[str, Any]],
    product_conv_map: dict[str, dict[str, Any]],
    warehouses: dict[str, dict[str, Any]],
    customers: dict[str, dict[str, Any]],
    inventory_snapshots: list[dict[str, Any]],
    inventory_moves: list[dict[str, Any]],
    ar_snapshots: list[dict[str, Any]],
    ap_snapshots: list[dict[str, Any]] | None = None,
    purchase_orders: dict[str, dict[str, Any]],
    purchase_order_lines: list[dict[str, Any]],
    assignments: list[dict[str, Any]],
    fee_items: list[dict[str, Any]],
    payments: list[dict[str, Any]],
    bank_receipts: list[dict[str, Any]],
    extra_raw_docs: list[tuple[str, dict[str, Any]]],
    stock_cost_acc: dict[str, list[Decimal]],
    confirmed_dates: set[str],
    files_read_meta: list[dict[str, Any]],
    warnings: list[str],
    diagnostics: list[dict[str, Any]],
    expiry_tab_files: list[Path],
    ar_tab_files: list[Path],
    ap_tab_files: list[Path] | None = None,
    po_tab_files: list[Path],
    delivery_tab_files: list[Path],
    customer_master_files: list[Path],
    profit_loss_tab_files: list[Path],
    fee_tab_files: list[Path],
    cashflow_tab_files: list[Path],
    stock_count_hdr_files: list[Path],
    dispatch_hdr_files: list[Path],
    transfer_summary_files: list[Path],
) -> int:
    """加载全部 9 类舟谱补充表与单头留痕凭据，原地填充标准表容器并返回临期挂接快照数。"""
    # 商品名称 -> 标准 SKU 索引（统一商品档案、销售明细、库存查询的条码口径）
    name_to_sku: dict[str, str] = {}
    for _sk, _pinfo in products.items():
        _pn = str(_pinfo.get("name") or "").strip()
        if _pn:
            name_to_sku.setdefault(_pn, _sk)
    for _pm_key, _pm_val in product_conv_map.items():
        _pref = str(_pm_val.get("preferred_sku") or "").strip()
        if _pref:
            name_to_sku.setdefault(_pm_key, _pref)

    # 临期预警 / 临期库存明细：将最早到期日期精准挂接到同仓同品库存快照（不重复累加库存量）
    expiry_by_wh_sku: dict[tuple[str, str], str] = {}
    expiry_by_wh_name: dict[tuple[str, str], str] = {}
    expiry_rows_loaded = 0
    expiry_enriched_snapshots = 0
    expiry_groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for exf in expiry_tab_files:
        ex_date_fb = datetime.fromtimestamp(exf.stat().st_mtime, tz=timezone.utc).date().isoformat()
        ex_res = load_tabular_with_meta(
            exf, expected_header_sets=_EXPIRY_HEADER_SETS, file_role="舟谱临期库存明细"
        )
        if ex_res.blocking_error:
            warnings.append(
                f"临期库存明细 {exf.name} 未能识别表头，已忽略：{ex_res.blocking_error}"
            )
            continue
        files_read_meta.append(
            _file_entry_meta(
                ex_res,
                grain="inventory_expiry",
                key_columns=["商品名称", "小单位条码", "仓库", "到期日期", "预警库存数量"],
            )
        )
        _record_empty_tail_notice(
            ex_res, role="临期库存明细", warnings=warnings, diagnostics=diagnostics
        )
        ex_snap_date = (
            _extract_preamble_end_date(ex_res.preamble_rows)
            or _extract_date_from_filename(exf)
            or ex_date_fb
        )
        for erec in ex_res.records:
            e_name = str(_pick_zp_opt(erec, ("商品名称", "商品")) or "").strip()
            e_wh = str(_pick_zp_opt(erec, ("仓库", "仓库名称")) or "").strip()
            e_exp_raw = str(_pick_zp_opt(erec, ("到期日期", "失效日期", "效期")) or "").strip()[:10]
            if not e_name or not e_wh or len(e_exp_raw) < 10:
                continue
            try:
                e_exp = date.fromisoformat(e_exp_raw).isoformat()
            except ValueError:
                continue
            e_sku = str(
                _pick_zp_opt(erec, ("小单位条码", "条形码", "条码", "商品编码"))
                or name_to_sku.get(e_name)
                or e_name
            ).strip()
            expiry_rows_loaded += 1
            prev_ws = expiry_by_wh_sku.get((e_wh, e_sku))
            if prev_ws is None or e_exp < prev_ws:
                expiry_by_wh_sku[(e_wh, e_sku)] = e_exp
            prev_wn = expiry_by_wh_name.get((e_wh, e_name))
            if prev_wn is None or e_exp < prev_wn:
                expiry_by_wh_name[(e_wh, e_name)] = e_exp
            quantity, unit = _parse_qty_with_unit(_pick_zp_opt(erec, ("预警库存数量", "库存数量")))
            if quantity is None or quantity <= 0:
                continue
            conv = product_conv_map.get(e_sku) or product_conv_map.get(e_name) or {}
            if unit == conv.get("big_unit") and unit != conv.get("small_unit"):
                if not conv.get("big_factor"):
                    continue
                quantity *= conv["big_factor"]
            elif conv.get("small_unit") and unit not in ("个", conv["small_unit"]):
                continue
            expiry_groups.setdefault((ex_snap_date, e_wh, e_sku), []).append(
                {
                    "snapshot_date": ex_snap_date,
                    "warehouse_name": e_wh,
                    "sku": e_sku,
                    "name": e_name,
                    "category": str(_pick_zp_opt(erec, ("类别",)) or "日配饮品"),
                    "expiry_date": e_exp,
                    "on_hand": _fmt_qty(quantity),
                }
            )
    if expiry_rows_loaded > 0:
        if not inventory_snapshots:
            for (sd, warehouse, sku_code), entries in expiry_groups.items():
                first = entries[0]
                warehouses.setdefault(warehouse, make_warehouse_record(warehouse))
                products.setdefault(
                    sku_code,
                    {"sku": sku_code, "name": first["name"], "base_category": first["category"]},
                )
                inventory_snapshots.append({
                    "snapshot_date": sd,
                    "warehouse_name": warehouse,
                    "sku": sku_code,
                    "on_hand": _fmt_qty(sum(Decimal(er["on_hand"]) for er in entries)),
                })
        for snap_item in inventory_snapshots:
            s_wh = str(snap_item["warehouse_name"])
            s_sku = str(snap_item["sku"])
            s_pname = str(products.get(s_sku, {}).get("name") or "")
            matched_exp = expiry_by_wh_sku.get((s_wh, s_sku)) or (
                expiry_by_wh_name.get((s_wh, s_pname)) if s_pname else None
            )
            if not matched_exp:
                continue
            snap_item["expiry_date"] = matched_exp
            expiry_enriched_snapshots += 1
            # 跨日最早效期仅作预警，只有同日、同仓、同品的实物数量可用于清库。
            entries = expiry_groups.get((str(snap_item["snapshot_date"]), s_wh, s_sku), [])
            stock_qty = Decimal(snap_item["on_hand"])
            lot_qty = sum((Decimal(er["on_hand"]) for er in entries), Decimal(0))
            if lot_qty > stock_qty:
                warnings.append(f"{s_wh}/{s_sku} 批次合计超过结存，临期数量待核")
                entries, lot_qty = [], Decimal(0)
            acc = stock_cost_acc.get(s_sku)
            unit_cents = (
                int((acc[0] * 100 / acc[1]).quantize(Decimal(1), rounding=ROUND_HALF_UP))
                if acc and acc[1] > 0 else None
            )
            lots = [
                {"expiry_date": er["expiry_date"], "on_hand": er["on_hand"],
                 "unit_cost_cents": unit_cents}
                for er in entries
            ]
            if stock_qty > lot_qty:
                lots.append({"expiry_date": None, "on_hand": _fmt_qty(stock_qty - lot_qty)})
            snap_item["expiry_lots"] = lots
        diagnostics.append(
            {
                "source": "临期库存明细",
                "status": "ok",
                "detail": (
                    f"读取 {expiry_rows_loaded} 条临期批次记录，"
                    f"已为 {expiry_enriched_snapshots} 条仓品库存补齐最早到期日期"
                ),
            }
        )

    # 客户应收款汇总表（含可选原生账龄列） -> std_ar_snapshots
    seen_ar_keys: set[tuple[str, str]] = set()
    ar_incomplete = False
    ar_total_yuan = Decimal(0)
    for arf in ar_tab_files:
        ar_res = load_tabular_with_meta(
            arf, expected_header_sets=_AR_HEADER_SETS, file_role="舟谱应收款汇总表"
        )
        if ar_res.blocking_error:
            ar_incomplete = True
            warnings.append(
                f"应收款汇总表 {arf.name} 未能识别表头，已忽略：{ar_res.blocking_error}"
            )
            continue
        files_read_meta.append(
            _file_entry_meta(
                ar_res,
                grain="ar_snapshot",
                key_columns=["结算单位", "期末余额"],
            )
        )
        _record_empty_tail_notice(
            ar_res, role="应收款汇总表", warnings=warnings, diagnostics=diagnostics
        )
        ar_snap_date = (
            _extract_preamble_end_date(ar_res.preamble_rows)
            or _extract_date_from_filename(arf)
        )
        if not ar_snap_date:
            ar_incomplete = True
            ar_snap_date = (
                datetime.fromtimestamp(arf.stat().st_mtime, tz=timezone.utc).date().isoformat()
            )
            warnings.append(
                f"应收款汇总表 {arf.name} 缺少抬头/文件名截止日期，"
                f"暂按文件日期 {ar_snap_date} 标注，建议在表头补齐截止日"
            )
        ar_bad_rows = 0
        for arec in ar_res.records:
            c_name = str(_pick_zp_opt(arec, ("结算单位", "客户名称", "客户")) or "").strip()
            bal_raw = _pick_zp_opt(arec, ("期末余额", "应收余额", "当前应收"))
            if not c_name or bal_raw is None:
                ar_incomplete = True
                continue
            bal_dec, bal_bad = parse_optional_decimal(bal_raw.lstrip("¥￥").strip())
            if bal_bad or bal_dec is None:
                ar_bad_rows += 1
                continue
            extras, row_scope, bad_extras = extract_ar_aging_extras(arec)
            if bad_extras:
                ar_bad_rows += 1
                continue
            c_code = str(
                _pick_zp_opt(arec, ("客户唯一序号", "客户编码", "结算单位编码")) or ""
            ).strip()
            c_code = re.sub(r"^(\d+)\.0+$", r"\1", c_code)
            store_key = add_customer(customers, c_name, c_code)
            ak = (ar_snap_date, store_key)
            if ak in seen_ar_keys:
                ar_incomplete = True
                continue
            seen_ar_keys.add(ak)
            ar_entry: dict[str, Any] = {
                "snapshot_date": ar_snap_date,
                "customer_name": c_name,
                **({"customer_code": c_code} if c_code else {}),
                "balance": _fmt_yuan(bal_dec),
                "snapshot_scope": row_scope or "unknown",
            }
            for ek, ev in extras.items():
                ar_entry[ek] = _fmt_yuan(ev)
            ar_snapshots.append(ar_entry)
            ar_total_yuan += bal_dec
        if ar_bad_rows:
            ar_incomplete = True
            warnings.append(
                f"应收款汇总表 {arf.name} 有 {ar_bad_rows} 行非法余额/账龄格式已跳过，请核对原表"
            )
    if ar_incomplete:
        for ar in ar_snapshots:
            ar["snapshot_scope"] = "unknown"
    if ar_snapshots:
        diagnostics.append(
            {
                "source": "应收款汇总表",
                "status": "ok",
                "detail": (
                    f"读取 {len(ar_snapshots)} 家客户应收快照"
                    f"（期末合计 {_fmt_yuan(ar_total_yuan)} 元）"
                ),
            }
        )

    # 供应商应付款汇总/到期表 -> std_ap_snapshots（可选）
    if ap_snapshots is not None and ap_tab_files:
        seen_ap_keys: set[tuple[str, str]] = set()
        ap_incomplete = False
        ap_total_yuan = Decimal(0)
        for apf in ap_tab_files:
            ap_res = load_tabular_with_meta(
                apf, expected_header_sets=_AP_HEADER_SETS, file_role="舟谱应付款汇总表"
            )
            if ap_res.blocking_error:
                ap_incomplete = True
                warnings.append(
                    f"应付款汇总表 {apf.name} 未能识别表头，已忽略：{ap_res.blocking_error}"
                )
                continue
            files_read_meta.append(
                _file_entry_meta(
                    ap_res,
                    grain="ap_snapshot",
                    key_columns=["供应商", "期末余额"],
                )
            )
            _record_empty_tail_notice(
                ap_res, role="应付款汇总表", warnings=warnings, diagnostics=diagnostics
            )
            ap_snap_date = _extract_preamble_end_date(
                ap_res.preamble_rows
            ) or _extract_date_from_filename(apf)
            if not ap_snap_date:
                ap_incomplete = True
                warnings.append(
                    f"应付款汇总表 {apf.name} 缺少明确财务截止日期"
                    "（抬头/文件名/日期列），已拒收防错期"
                )
                continue
            ap_bad_rows: list[str] = []
            for aprec in ap_res.records:
                ap_item, ap_errs = extract_ap_snapshot_dict(
                    aprec, default_snapshot_date=ap_snap_date
                )
                if ap_errs:
                    ap_bad_rows.extend(ap_errs[:2])
                    continue
                if ap_item is None:
                    ap_incomplete = True
                    continue
                ap_k = (
                    str(ap_item["snapshot_date"]),
                    str(ap_item.get("supplier_code") or ap_item["supplier_name"]),
                )
                if ap_k in seen_ap_keys:
                    ap_incomplete = True
                    continue
                seen_ap_keys.add(ap_k)
                ap_snapshots.append(ap_item)
                ap_total_yuan += Decimal(str(ap_item["balance"]))
            if ap_bad_rows:
                ap_incomplete = True
                warnings.append(
                    f"应付款汇总表 {apf.name} 存在 {len(ap_bad_rows)} 处非法金额格式"
                    f"（{', '.join(ap_bad_rows[:3])}），已隔离未计入"
                )
        if ap_incomplete:
            for ap in ap_snapshots:
                ap["snapshot_scope"] = "unknown"
        if ap_snapshots:
            diagnostics.append(
                {
                    "source": "供应商应付款汇总表",
                    "status": "ok",
                    "detail": (
                        f"读取 {len(ap_snapshots)} 家供应商应付快照"
                        f"（净余额合计 {_fmt_yuan(ap_total_yuan)} 元）"
                    ),
                }
            )

    # 采购订货明细表 -> std_purchase_orders + std_purchase_order_lines
    po_unit_cost_fallback: dict[str, Decimal] = {}
    po_line_seq_by_doc: dict[str, int] = {}
    po_total_yuan = Decimal(0)
    unconfirmed_states: set[str] = set()
    for pof in po_tab_files:
        po_res = load_tabular_with_meta(
            pof, expected_header_sets=_PO_HEADER_SETS, file_role="舟谱采购订货明细"
        )
        if po_res.blocking_error:
            warnings.append(
                f"采购订货明细 {pof.name} 未能识别表头，已忽略：{po_res.blocking_error}"
            )
            continue
        files_read_meta.append(
            _file_entry_meta(
                po_res,
                grain="purchase_order_line",
                key_columns=["单据", "商品名称", "供应商", "单据时间", "采购入库金额"],
            )
        )
        _record_empty_tail_notice(
            po_res, role="采购订货明细", warnings=warnings, diagnostics=diagnostics
        )
        for porec in po_res.records:
            po_doc = str(_pick_zp_opt(porec, ("单据", "采购单号", "单据编号")) or "").strip()
            po_prod = str(_pick_zp_opt(porec, ("商品名称", "商品")) or "").strip()
            po_supp = str(_pick_zp_opt(porec, ("供应商", "供应商名称")) or "").strip()
            po_dt_raw = str(_pick_zp_opt(porec, ("单据时间", "单据日期", "业务日期")) or "").strip()
            if not po_doc or not po_prod or not po_supp or len(po_dt_raw) < 10:
                continue
            po_status_raw = str(_pick_zp_opt(porec, ("订单状态", "状态")) or "").strip()
            po_bdate = po_dt_raw[:10].replace("/", "-")
            try:
                po_bdate = date.fromisoformat(po_bdate).isoformat()
            except ValueError:
                continue
            state = _normalize_po_status(po_status_raw)
            if not po_status_raw:
                received, _ = _parse_qty_with_unit(_pick_zp_opt(porec, ("采购入库数量",)))
                if received and received > 0:
                    state = "confirmed"
            if state != "confirmed":
                extra_raw_docs.append((f"purchase_{state}", {
                    "doc_no": po_doc, "business_date": po_bdate, "source_status": po_status_raw,
                }))
                unconfirmed_states.add(po_status_raw or "空白")
                continue
            po_posted = (
                f"{po_dt_raw.replace('/', '-')}+08:00"
                if len(po_dt_raw) >= 19
                else f"{po_bdate}T12:00:00+08:00"
            )
            po_qty_dec, po_unit = _parse_qty_with_unit(
                _pick_zp_opt(porec, ("采购入库数量", "订单数量", "采购数量"))
            )
            amt_raw = _pick_zp_opt(porec, ("采购入库金额", "订单金额", "采购结算金额"))
            price_raw = _pick_zp_opt(porec, ("采购价", "成本价", "参考成本价"))
            po_amt_dec, po_amt_bad = parse_optional_decimal(
                amt_raw.lstrip("¥￥").strip() if amt_raw is not None else None
            )
            po_price_dec, po_price_bad = parse_optional_decimal(
                price_raw.lstrip("¥￥").strip() if price_raw is not None else None
            )
            if po_amt_bad or po_price_bad:
                continue
            if po_qty_dec is None or po_qty_dec <= Decimal(0):
                if po_amt_dec is None or po_amt_dec == Decimal(0):
                    continue
                po_qty_dec = Decimal(1)
            if po_amt_dec is None:
                if po_price_dec is None:
                    continue
                po_amt_dec = po_qty_dec * po_price_dec
            if po_price_dec is None:
                po_price_dec = po_amt_dec / po_qty_dec

            po_sku = name_to_sku.get(po_prod) or po_prod
            conv_entry = product_conv_map.get(po_sku) or product_conv_map.get(po_prod) or {}
            po_cat = str(conv_entry.get("category") or "日配饮品") or "日配饮品"
            products.setdefault(
                po_sku, {"sku": po_sku, "name": po_prod, "base_category": po_cat}
            )
            po_wh = str(_pick_zp_opt(porec, ("仓库", "仓库名称")) or "").strip()
            if po_wh:
                warehouses.setdefault(po_wh, make_warehouse_record(po_wh))
            purchase_orders.setdefault(
                po_doc,
                {
                    "doc_no": po_doc,
                    "business_date": po_bdate,
                    "posted_at": po_posted,
                    "supplier_name": po_supp,
                    "po_status": "confirmed",
                },
            )
            po_seq = po_line_seq_by_doc.get(po_doc, 0) + 1
            po_line_seq_by_doc[po_doc] = po_seq

            # 确保 trade_qty * round(trade_unit_price_cents) 精确等于采购入库金额（0 分误差）
            po_price_q = (po_price_dec * Decimal(100)).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
            po_amt_q = (po_amt_dec * Decimal(100)).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
            if po_qty_dec * po_price_q != po_amt_q:
                po_trade_unit = f"采购({po_unit})"
                po_trade_qty = "1"
                po_trade_price = _fmt_yuan(po_amt_dec)
            else:
                po_trade_unit = po_unit
                po_trade_qty = _fmt_qty(po_qty_dec)
                po_trade_price = _fmt_yuan(po_price_dec)

            purchase_order_lines.append(
                {
                    "doc_no": po_doc,
                    "line_no": f"PO-{po_seq}",
                    "sku": po_sku,
                    "trade_unit": po_trade_unit,
                    "trade_qty": po_trade_qty,
                    "trade_unit_price": po_trade_price,
                    "base_unit": po_unit,
                    "base_qty": _fmt_qty(po_qty_dec),
                }
            )
            po_total_yuan += po_amt_dec
            cost_p_raw = _pick_zp_opt(porec, ("成本价", "参考成本价", "采购价"))
            cp_dec, cp_bad = parse_optional_decimal(
                cost_p_raw.lstrip("¥￥").strip() if cost_p_raw is not None else None
            )
            if not cp_bad and cp_dec is not None and cp_dec > Decimal(0):
                po_unit_cost_fallback.setdefault(po_sku, cp_dec)
    if unconfirmed_states:
        warnings.append(f"未计入已确认采购的原状态：{'、'.join(sorted(unconfirmed_states))}")
    if purchase_orders:
        diagnostics.append(
            {
                "source": "采购订货明细",
                "status": "ok",
                "detail": (
                    f"读取 {len(purchase_orders)} 张采购单 / {len(purchase_order_lines)} 行明细"
                    f"（入库金额合计 {_fmt_yuan(po_total_yuan)} 元）"
                ),
            }
        )

    # 出库单单头（若仅含单头不含 SKU 行，按 Fail-Closed 留存 raw_documents，不虚开缺行履约看板）
    delivery_headers_loaded = 0
    for dlf in delivery_tab_files:
        dl_res = load_tabular_with_meta(
            dlf, expected_header_sets=_DELIVERY_HEADER_SETS, file_role="舟谱出库单"
        )
        if dl_res.blocking_error:
            warnings.append(f"出库单 {dlf.name} 未能识别表头，已忽略：{dl_res.blocking_error}")
            continue
        files_read_meta.append(
            _file_entry_meta(
                dl_res,
                grain="delivery_header",
                key_columns=["出库单号", "源订单号", "订单类型", "状态", "仓库"],
            )
        )
        _record_empty_tail_notice(
            dl_res, role="出库单", warnings=warnings, diagnostics=diagnostics
        )
        for drec in dl_res.records:
            d_doc = str(_pick_zp_opt(drec, ("出库单号",)) or "").strip()
            d_type = str(_pick_zp_opt(drec, ("订单类型",)) or "").strip()
            d_stat = str(_pick_zp_opt(drec, ("状态",)) or "").strip()
            if not d_doc or "取消" in d_stat or "作废" in d_stat:
                continue
            if d_type and "销售" not in d_type:
                continue
            extra_raw_docs.append(
                (
                    "zhoupu_delivery_header",
                    {
                        "doc_no": d_doc,
                        "source_order_no": str(_pick_zp_opt(drec, ("源订单号",)) or "").strip(),
                        "warehouse": str(_pick_zp_opt(drec, ("仓库",)) or "").strip(),
                        "status": d_stat,
                        "out_time": str(_pick_zp_opt(drec, ("出库时间", "创建时间")) or "").strip(),
                    },
                )
            )
            delivery_headers_loaded += 1
    if delivery_headers_loaded > 0:
        diagnostics.append(
            {
                "source": "出库单（单头）",
                "status": "partial_grain",
                "detail": (
                    f"已留存 {delivery_headers_loaded} 张销售出库单头至原始凭据；"
                    "因出库单表头不含商品明细行，仓配履约数量保持待核"
                ),
            }
        )

    # 统一回填商品档案单位成本：优先库存查询实物加权移动成本 -> 商品档案进价 -> 采购成本兜底
    product_cost_filled = 0
    for _sku, _pdict in products.items():
        if _pdict.get("unit_cost") not in (None, ""):
            continue
        sku_acc = stock_cost_acc.get(_sku)
        if sku_acc is not None and sku_acc[1] > Decimal(0):
            _pdict["unit_cost"] = _fmt_yuan(sku_acc[0] / sku_acc[1])
            product_cost_filled += 1
            continue
        _pname = str(_pdict.get("name") or "").strip()
        _conv = product_conv_map.get(_sku) or product_conv_map.get(_pname) or {}
        _mc = _conv.get("master_unit_cost")
        if isinstance(_mc, Decimal) and _mc > Decimal(0):
            _pdict["unit_cost"] = _fmt_yuan(_mc)
            product_cost_filled += 1
            continue
        _pc = po_unit_cost_fallback.get(_sku)
        if _pc is not None and _pc > Decimal(0):
            _pdict["unit_cost"] = _fmt_yuan(_pc)
            product_cost_filled += 1
    if product_cost_filled > 0:
        diagnostics.append(
            {
                "source": "商品单位成本",
                "status": "ok",
                "detail": (
                    f"已为 {product_cost_filled} 个商品补齐已核实单位成本"
                    "（用于库存估值与成本校验）"
                ),
            }
        )

    # 客户档案（仅提取业务字段，严禁读取/留存老板姓名、电话、详细地址等个人隐私）-> std_assignments
    seen_assign_keys: set[tuple[str, str]] = set()
    assign_valid_from_default = (
        min(confirmed_dates)
        if confirmed_dates
        else datetime.now(timezone.utc).date().isoformat()
    )
    for cmf in customer_master_files:
        cm_res = load_tabular_with_meta(
            cmf, expected_header_sets=_CUSTOMER_MASTER_HEADER_SETS, file_role="舟谱客户档案"
        )
        if cm_res.blocking_error:
            warnings.append(
                f"客户档案 {cmf.name} 未能识别表头，已忽略片区管辖补全：{cm_res.blocking_error}"
            )
            continue
        files_read_meta.append(
            _file_entry_meta(
                cm_res,
                grain="customer_master",
                key_columns=["客户名称", "片区", "渠道", "专属员工"],
            )
        )
        _record_empty_tail_notice(
            cm_res, role="客户档案", warnings=warnings, diagnostics=diagnostics
        )
        for crec in cm_res.records:
            c_name = str(_pick_zp_opt(crec, ("客户名称", "客户")) or "").strip()
            if not c_name:
                continue
            c_status = str(_pick_zp_opt(crec, ("门店状态", "状态")) or "").strip()
            if any(tok in c_status for tok in ("停用", "禁用", "删除", "作废")):
                continue
            raw_c_code = str(_pick_zp_opt(crec, ("客户唯一序号", "客户编码")) or "").strip()
            c_code = re.sub(r"^(\d+)\.0+$", r"\1", raw_c_code)
            store_key = add_customer(customers, c_name, c_code)
            raw_reps = str(_pick_zp_opt(crec, ("专属员工", "专属业务员", "业务员")) or "").strip()
            if not raw_reps:
                continue
            for rep_tok in _REP_SPLIT_RE.split(raw_reps):
                rep = rep_tok.strip()
                if not rep or rep in ("无", "-", "—"):
                    continue
                ak = (store_key, rep)
                if ak in seen_assign_keys:
                    continue
                seen_assign_keys.add(ak)
                assignments.append(
                    {
                        "customer_name": c_name,
                        **({"customer_code": c_code} if c_code else {}),
                        "rep_user_id": rep,
                        "product_line_id": "ALL",
                        "valid_from": assign_valid_from_default,
                        "assignment_source": "erp_master",
                    }
                )
    if assignments:
        diagnostics.append(
            {
                "source": "客户档案（专属员工管辖）",
                "status": "ok",
                "detail": (
                    f"读取 {len(assignments)} 条门店-专属业务员管辖归属"
                    "（已自动忽略手机号/地址等个人隐私列）"
                ),
            }
        )

    # 盈亏汇总表（按商品盘盈/盘亏小单位数量）-> std_inventory_moves (move_kind='adjust')
    prod_name_to_sku = {
        str(p.get("name") or "").strip(): sk
        for sk, p in products.items()
        if str(p.get("name") or "").strip()
    }
    fallback_period_date = (
        max(confirmed_dates)
        if confirmed_dates
        else datetime.now(timezone.utc).date().isoformat()
    )
    for plf in profit_loss_tab_files:
        pl_res = load_tabular_with_meta(
            plf, expected_header_sets=_PROFIT_LOSS_HEADER_SETS, file_role="舟谱盈亏汇总表"
        )
        if pl_res.blocking_error:
            warnings.append(f"盈亏汇总表 {plf.name} 未能识别表头，已跳过：{pl_res.blocking_error}")
            continue
        files_read_meta.append(
            _file_entry_meta(
                pl_res,
                grain="inventory_adjust_move",
                key_columns=["商品名称", "盈亏类型", "盈亏数量（小）"],
            )
        )
        _record_empty_tail_notice(
            pl_res, role="盈亏汇总表", warnings=warnings, diagnostics=diagnostics
        )
        pl_bdate = _extract_period_end_date(pl_res.preamble_rows) or fallback_period_date
        pl_wh = _extract_preamble_warehouse(pl_res.preamble_rows)
        pl_wh_type = "virtual" if pl_wh == "全仓汇总" else "main"
        for plrec in pl_res.records:
            pname = str(_pick_zp_opt(plrec, ("商品名称", "商品")) or "").strip()
            if not pname or any(tok in pname for tok in ("合计", "总计")):
                continue
            pl_type = str(_pick_zp_opt(plrec, ("盈亏类型", "类型")) or "").strip()
            raw_qty = _pick_zp_opt(plrec, ("盈亏数量（小）", "盈亏数量(小)", "盈亏数量"))
            q_dec, q_bad = parse_optional_decimal(raw_qty)
            if q_bad or q_dec is None or q_dec == Decimal(0):
                continue
            row_wh = str(_pick_zp_opt(plrec, ("仓库",)) or "").strip() or pl_wh
            row_wh_type = "virtual" if row_wh == "全仓汇总" else pl_wh_type
            warehouses.setdefault(
                row_wh, make_warehouse_record(row_wh, default_type=row_wh_type)
            )
            conv = product_conv_map.get(pname) or {}
            raw_sku = str(
                _pick_zp_opt(plrec, ("条形码", "条码", "商品编号"))
                or conv.get("preferred_sku")
                or prod_name_to_sku.get(pname)
                or pname
            ).strip()
            sku = re.sub(r"^(\d+)\.0+$", r"\1", raw_sku)
            products.setdefault(
                sku,
                {
                    "sku": sku,
                    "name": pname,
                    "base_category": str(conv.get("category") or "未分类"),
                },
            )
            is_loss = ("亏" in pl_type) or (q_dec < Decimal(0))
            inventory_moves.append(
                {
                    "doc_no": f"ZP-ADJ-{pl_bdate}",
                    "line_no": str(len(inventory_moves) + 1),
                    "business_date": pl_bdate,
                    "source_doc_no": f"ZP-YK-{pl_bdate}",
                    "move_kind": "adjust",
                    "sku": sku,
                    "base_qty": _fmt_qty(abs(q_dec)),
                    "from_warehouse": row_wh if is_loss else None,
                    "to_warehouse": None if is_loss else row_wh,
                }
            )
    if inventory_moves:
        diagnostics.append(
            {
                "source": "盈亏汇总表（库存盈亏调整流水）",
                "status": "ok",
                "detail": f"读取 {len(inventory_moves)} 条盘盈/盘亏商品级库存调整流水",
            }
        )

    # 费用单汇总表 / 费用明细 -> std_fee_items
    for ff in fee_tab_files:
        f_res = load_tabular_with_meta(
            ff, expected_header_sets=_FEE_SUMMARY_HEADER_SETS, file_role="舟谱费用单汇总表"
        )
        if f_res.blocking_error:
            warnings.append(f"费用单汇总表 {ff.name} 未能识别表头，已跳过：{f_res.blocking_error}")
            continue
        files_read_meta.append(
            _file_entry_meta(
                f_res,
                grain="fee_item",
                key_columns=["单据类型", "费用类别", "费用金额(元)"],
            )
        )
        _record_empty_tail_notice(
            f_res, role="费用单汇总表", warnings=warnings, diagnostics=diagnostics
        )
        f_bdate_default = _extract_period_end_date(f_res.preamble_rows) or fallback_period_date
        for frec in f_res.records:
            f_doc_type = str(_pick_zp_opt(frec, ("单据类型",)) or "").strip()
            f_cat = str(_pick_zp_opt(frec, ("费用类别", "费用类型", "费用项目")) or "").strip()
            if not (f_doc_type or f_cat) or any(
                tok in (f_doc_type + f_cat) for tok in ("合计", "总计")
            ):
                continue
            amt_raw = _pick_zp_opt(frec, ("费用金额(元)", "费用金额（元）", "费用金额", "金额"))
            amt_clean = amt_raw.lstrip("¥￥").strip() if amt_raw is not None else None
            amt_dec, amt_bad = parse_optional_decimal(amt_clean)
            if amt_bad or amt_dec is None or amt_dec == Decimal(0):
                continue
            row_date = str(_pick_zp_opt(frec, ("单据时间", "业务日期", "日期")) or "").strip()[:10]
            bdate = row_date if len(row_date) == 10 and row_date[4:5] == "-" else f_bdate_default
            row_doc = str(_pick_zp_opt(frec, ("单据编号", "费用单号")) or "").strip()
            charge_lbl = (
                f"{f_doc_type} · {f_cat}" if (f_doc_type and f_cat) else (f_cat or f_doc_type)
            )
            fee_items.append(
                {
                    "doc_no": row_doc or f"ZP-FEE-{bdate}",
                    "line_no": str(len(fee_items) + 1),
                    "business_date": bdate,
                    "charge_type": charge_lbl,
                    "amount": _fmt_yuan(amt_dec),
                }
            )
    if fee_items:
        diagnostics.append(
            {
                "source": "费用单汇总表（已确认费用）",
                "status": "ok",
                "detail": f"读取 {len(fee_items)} 条官方费用记录入湖标准费用表",
            }
        )

    # 账户收支明细表 -> std_payments（客户收款/预收款）+ std_bank_receipts（银行账户入账）
    seen_payment_docs: set[str] = set()
    seen_bank_docs: set[str] = set()
    for cff in cashflow_tab_files:
        cf_res = load_tabular_with_meta(
            cff, expected_header_sets=_CASHFLOW_HEADER_SETS, file_role="舟谱账户收支明细"
        )
        if cf_res.blocking_error:
            warnings.append(
                f"账户收支明细 {cff.name} 未能识别表头，已跳过：{cf_res.blocking_error}"
            )
            continue
        files_read_meta.append(
            _file_entry_meta(
                cf_res,
                grain="cashflow_receipt",
                key_columns=["账户名称", "单据编号", "单据类型", "收入", "结算单位"],
            )
        )
        _record_empty_tail_notice(
            cf_res, role="账户收支明细", warnings=warnings, diagnostics=diagnostics
        )
        cf_bdate_default = _extract_period_end_date(cf_res.preamble_rows) or fallback_period_date
        for crec in cf_res.records:
            c_doc = str(_pick_zp_opt(crec, ("单据编号",)) or "").strip()
            c_type = str(_pick_zp_opt(crec, ("单据类型",)) or "").strip()
            c_status = str(_pick_zp_opt(crec, ("单据状态", "状态")) or "").strip()
            c_acct = str(_pick_zp_opt(crec, ("账户名称",)) or "").strip()
            if (
                not c_doc
                or not c_type
                or c_type == "期初余额"
                or any(tok in (c_acct + c_doc) for tok in ("小计", "合计", "总计"))
                or any(tok in c_status for tok in ("作废", "取消", "驳回"))
            ):
                continue
            in_raw = _pick_zp_opt(crec, ("收入", "收款金额"))
            in_clean = in_raw.lstrip("¥￥").strip() if in_raw is not None else None
            in_dec, in_bad = parse_optional_decimal(in_clean)
            if in_bad or in_dec is None or in_dec <= Decimal(0):
                continue
            c_bdate = _extract_doc_date(c_doc) or cf_bdate_default
            c_cust = str(_pick_zp_opt(crec, ("结算单位", "客户名称", "客户")) or "").strip()
            if c_type in ("收款单", "预收款单") and c_cust and c_doc not in seen_payment_docs:
                seen_payment_docs.add(c_doc)
                payment_code = str(
                    _pick_zp_opt(crec, ("客户唯一序号", "客户编码", "结算单位编码")) or ""
                ).strip()
                payment_code = re.sub(r"^(\d+)\.0+$", r"\1", payment_code)
                add_customer(customers, c_cust, payment_code)
                payments.append(
                    {
                        "doc_no": c_doc,
                        "business_date": c_bdate,
                        "customer_name": c_cust,
                        **({"customer_code": payment_code} if payment_code else {}),
                        "amount": _fmt_yuan(in_dec),
                    }
                )
            if any(tok in c_acct for tok in _BANK_ACCOUNT_TOKENS):
                br_doc = f"BR-{c_doc}"
                if br_doc not in seen_bank_docs:
                    seen_bank_docs.add(br_doc)
                    bank_receipts.append(
                        {
                            "doc_no": br_doc,
                            "business_date": c_bdate,
                            "amount": _fmt_yuan(in_dec),
                        }
                    )
    if payments or bank_receipts:
        diagnostics.append(
            {
                "source": "账户收支明细（实收回款与银行入账）",
                "status": "ok",
                "detail": (
                    f"读取 {len(payments)} 笔客户实收/预收款及 {len(bank_receipts)} 笔银行账户入账"
                ),
            }
        )

    # 盘点盈亏单（单头）、配送单（单头）、调拨汇总表（无双向仓明细）按 Fail-Closed 留存原始凭据
    sc_hdr_cnt = 0
    for scf in stock_count_hdr_files:
        sc_res = load_tabular_with_meta(
            scf, expected_header_sets=_STOCK_COUNT_HEADER_SETS, file_role="舟谱盘点盈亏单"
        )
        if sc_res.blocking_error:
            continue
        files_read_meta.append(
            _file_entry_meta(
                sc_res,
                grain="stock_count_header",
                key_columns=["盘点盈亏单编号", "单据时间", "仓库", "状态"],
            )
        )
        for srec in sc_res.records:
            sdn = str(_pick_zp_opt(srec, ("盘点盈亏单编号",)) or "").strip()
            sst = str(_pick_zp_opt(srec, ("状态",)) or "").strip()
            if not sdn or any(tok in sst for tok in ("作废", "取消")):
                continue
            extra_raw_docs.append(
                (
                    "zhoupu_stock_count_header",
                    {
                        "doc_no": sdn,
                        "doc_time": str(_pick_zp_opt(srec, ("单据时间", "盘点时间")) or "").strip(),
                        "warehouse": str(_pick_zp_opt(srec, ("仓库",)) or "").strip(),
                        "status": sst,
                        "cost_amount": str(_pick_zp_opt(srec, ("记账成本金额",)) or "").strip(),
                    },
                )
            )
            sc_hdr_cnt += 1
    if sc_hdr_cnt:
        diagnostics.append(
            {
                "source": "盘点盈亏单（单头凭据）",
                "status": "partial_grain",
                "detail": f"已留存 {sc_hdr_cnt} 张已审核盘点单头凭据（明细由盈亏汇总表承载）",
            }
        )

    disp_hdr_cnt = 0
    for dpf in dispatch_hdr_files:
        dp_res = load_tabular_with_meta(
            dpf, expected_header_sets=_DISPATCH_HEADER_SETS, file_role="舟谱配送单"
        )
        if dp_res.blocking_error:
            continue
        files_read_meta.append(
            _file_entry_meta(
                dp_res,
                grain="dispatch_header",
                key_columns=["配送单号", "源订单号", "仓库", "状态", "签收时间"],
            )
        )
        for drec in dp_res.records:
            ddn = str(_pick_zp_opt(drec, ("配送单号",)) or "").strip()
            dst = str(_pick_zp_opt(drec, ("状态",)) or "").strip()
            if not ddn or "取消" in dst or "作废" in dst:
                continue
            extra_raw_docs.append(
                (
                    "zhoupu_dispatch_header",
                    {
                        "doc_no": ddn,
                        "source_order_no": str(_pick_zp_opt(drec, ("源订单号",)) or "").strip(),
                        "warehouse": str(_pick_zp_opt(drec, ("仓库",)) or "").strip(),
                        "status": dst,
                        "signed_time": str(_pick_zp_opt(drec, ("签收时间",)) or "").strip(),
                    },
                )
            )
            disp_hdr_cnt += 1
    if disp_hdr_cnt:
        diagnostics.append(
            {
                "source": "配送单（签收单头凭据）",
                "status": "partial_grain",
                "detail": f"已留存 {disp_hdr_cnt} 张配送签收单头（缺商品级行量不虚构履约行）",
            }
        )

    tr_sum_cnt = 0
    for trf in transfer_summary_files:
        tr_res = load_tabular_with_meta(
            trf, expected_header_sets=_TRANSFER_SUMMARY_HEADER_SETS, file_role="舟谱调拨汇总表"
        )
        if tr_res.blocking_error:
            continue
        files_read_meta.append(
            _file_entry_meta(
                tr_res,
                grain="transfer_summary",
                key_columns=["商品名称", "条形码", "入库数量"],
            )
        )
        for trec in tr_res.records:
            tname = str(_pick_zp_opt(trec, ("商品名称",)) or "").strip()
            if not tname or any(tok in tname for tok in ("合计", "总计")):
                continue
            extra_raw_docs.append(
                (
                    "zhoupu_transfer_summary",
                    {
                        "sku": str(_pick_zp_opt(trec, ("条形码", "商品编号")) or tname).strip(),
                        "qty": str(_pick_zp_opt(trec, ("入库数量",)) or "").strip(),
                        "unit": str(_pick_zp_opt(trec, ("单位名称",)) or "").strip(),
                    },
                )
            )
            tr_sum_cnt += 1
    if tr_sum_cnt:
        diagnostics.append(
            {
                "source": "调拨汇总表（汇总凭据）",
                "status": "partial_grain",
                "detail": f"已留存 {tr_sum_cnt} 条商品调拨汇总凭据（无双向仓明细不虚构调入调出仓）",
            }
        )


    return expiry_enriched_snapshots
