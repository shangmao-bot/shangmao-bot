"""拉卡拉补充业务域入湖阶段（门店主档与管辖、促销留痕与归属绑定、仓库交接单）。"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from shangmao.connectors.adapters import (
    AdapterResult,
    load_tabular_with_meta,
    make_warehouse_record,
    parse_optional_decimal,
)
from shangmao.connectors.adapters._common import (
    _extract_date_from_filename,
    _fmt_qty,
    _fmt_yuan,
    _iter_jsonl_dicts,
    _open_csv_stream_with_meta,
    _split_reps,
    add_customer,
    extract_ap_snapshot_dict,
    extract_ar_aging_extras,
)
from shangmao.connectors.adapters._lakala_parsers import (
    _HANDOVER_HEADER_SETS,
    _STD_AP_CSV_HEADER_SETS,
    _STD_AR_CSV_HEADER_SETS,
    _STD_PROMO_CSV_HEADER_SETS,
    _STD_STORE_CSV_HEADER_SETS,
    _is_deleted_store,
    _normalize_lakala_date,
    _strip_lakala_pii,
)


def load_lakala_stores_and_reps(
    *,
    std_store_csv_files: list[Path],
    jsonl_store_files: list[Path],
    customers: dict[str, dict[str, Any]],
    rep_links_from_stores: list[tuple[str, str]],
    store_area_map: dict[str, str],
    files_read_meta: list[dict[str, Any]],
    diagnostics: list[dict[str, Any]],
) -> AdapterResult | None:
    """阶段 A：加载标准化 stores*.csv 或 stores_*.jsonl 门店档案与专属业务员。"""
    # =========================================================================
    # A. 门店档案与专属业务员（优先标准化 stores*.csv，其次 stores_*.jsonl；严格脱敏）
    # =========================================================================
    active_store_files: list[Path] = []
    store_mode = "none"
    if std_store_csv_files:
        active_store_files = std_store_csv_files
        store_mode = "csv"
        if jsonl_store_files:
            diagnostics.append(
                {
                    "source": "拉卡拉门店档案去重",
                    "status": "ok",
                    "detail": "已优先读取标准化 stores.csv，自动跳过同目录 stores JSONL 以防重复",
                }
            )
    elif jsonl_store_files:
        active_store_files = jsonl_store_files
        store_mode = "jsonl"

    stores_loaded_cnt = 0
    if store_mode == "csv":
        for sf in active_store_files:
            s_meta, s_iter, s_err = _open_csv_stream_with_meta(
                sf,
                expected_header_sets=_STD_STORE_CSV_HEADER_SETS,
                file_role="拉卡拉门店档案",
                grain="customer_master",
                key_columns=["store_id", "store_name", "area", "salesperson", "status"],
            )
            files_read_meta.append(s_meta)
            if s_err or s_iter is None:
                err_msg = s_err or f"拉卡拉门店档案 {sf.name} 读取失败"
                diagnostics.append(
                    {
                        "source": f"门店档案({sf.name})",
                        "status": s_meta["status"],
                        "detail": err_msg,
                    }
                )
                return AdapterResult(
                    package=None, pre_errors=[err_msg], source_diagnostics=diagnostics
                )
            for srec in s_iter:
                if _is_deleted_store(srec.get("status")):
                    continue
                s_name = (srec.get("store_name") or "").strip()
                if not s_name:
                    continue
                s_code = (srec.get("store_id") or srec.get("customer_code") or "").strip()
                store_key = add_customer(customers, s_name, s_code, prefer_name=True)
                stores_loaded_cnt += 1
                s_area = (srec.get("area") or "").strip()
                if s_area and store_key not in store_area_map:
                    store_area_map[store_key] = s_area
                for rep in _split_reps(srec.get("salesperson")):
                    rep_links_from_stores.append((store_key, rep))
    elif store_mode == "jsonl":
        for sf in active_store_files:
            row_cnt = 0
            try:
                for _, srec in _iter_jsonl_dicts(sf):
                    row_cnt += 1
                    if _is_deleted_store(srec.get("status"), srec.get("isDeleted")):
                        continue
                    s_name = str(srec.get("name") or "").strip()
                    if not s_name:
                        continue
                    s_code = str(srec.get("id") or srec.get("code") or "").strip()
                    store_key = add_customer(customers, s_name, s_code, prefer_name=True)
                    stores_loaded_cnt += 1
                    s_area = str(srec.get("areaName") or srec.get("blockName") or "").strip()
                    if s_area and store_key not in store_area_map:
                        store_area_map[store_key] = s_area
                    for field_key in ("staffName1", "staffName2"):
                        for rep in _split_reps(srec.get(field_key)):
                            rep_links_from_stores.append((store_key, rep))
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                err_msg = f"拉卡拉门店 JSONL {sf.name} 解析失败: {exc}"
                diagnostics.append(
                    {"source": f"门店档案({sf.name})", "status": "error", "detail": err_msg}
                )
                return AdapterResult(
                    package=None, pre_errors=[err_msg], source_diagnostics=diagnostics
                )
            files_read_meta.append(
                {
                    "file": sf.name,
                    "sheet_name": None,
                    "headers": ["id", "code", "name", "areaName", "staffName1", "status"],
                    "grain": "customer_master_jsonl",
                    "key_columns": ["id", "name", "areaName", "staffName1"],
                    "raw_row_count": row_cnt,
                    "status": "ok" if row_cnt else "zero_rows_filtered",
                }
            )

    if stores_loaded_cnt > 0:
        diagnostics.append(
            {
                "source": "拉卡拉门店档案（已脱敏）",
                "status": "ok",
                "detail": (
                    f"读取 {stores_loaded_cnt} 条有效门店记录（归并 {len(customers)} 家唯一门店，"
                    "已自动剥离手机号/地址/备注等个人隐私列）"
                ),
            }
        )
    return None


def load_lakala_promotions_and_assignments(
    *,
    std_promo_csv_files: list[Path],
    jsonl_promo_files: list[Path],
    customers: dict[str, dict[str, Any]],
    rep_links_from_stores: list[tuple[str, str]],
    order_dates: set[str],
    inv_dates: set[str],
    assignments: list[dict[str, Any]],
    extra_raw_docs: list[tuple[str, dict[str, Any]]],
    files_read_meta: list[dict[str, Any]],
    warnings: list[str],
    diagnostics: list[dict[str, Any]],
) -> int:
    """阶段 D+E：加载促销活动留痕并构建门店-业务员 erp_master 管辖归属。"""
    promo_rows_loaded = 0
    # =========================================================================
    # D. 促销活动留痕（去隐私后保留在 extra_raw_docs）
    # =========================================================================
    if std_promo_csv_files:
        for pf in std_promo_csv_files:
            p_meta, p_iter, p_err = _open_csv_stream_with_meta(
                pf,
                expected_header_sets=_STD_PROMO_CSV_HEADER_SETS,
                file_role="拉卡拉促销活动表",
                grain="promotion_catalog",
                key_columns=["promotion_id", "name", "type", "status", "valid_time", "expire_time"],
            )
            files_read_meta.append(p_meta)
            if p_err or p_iter is None:
                warnings.append(f"促销表 {pf.name} 未能识别，已跳过: {p_err}")
                continue
            for prec in p_iter:
                extra_raw_docs.append(
                    (
                        "lakala_promotion",
                        {
                            "promotion_id": prec.get("promotion_id") or "",
                            "shop_id": prec.get("shop_id") or "",
                            "name": prec.get("name") or "",
                            "type": prec.get("type") or "",
                            "status": prec.get("status") or "",
                            "valid_time": prec.get("valid_time") or "",
                            "expire_time": prec.get("expire_time") or "",
                            "rule_summary": prec.get("rule_summary") or "",
                            "flash_price_cents": prec.get("flash_price_cents") or "",
                            "original_price_cents": prec.get("original_price_cents") or "",
                        },
                    )
                )
                promo_rows_loaded += 1
    elif jsonl_promo_files:
        for pf in jsonl_promo_files:
            p_cnt = 0
            try:
                for _, prec in _iter_jsonl_dicts(pf):
                    p_cnt += 1
                    extra_raw_docs.append(
                        (
                            "lakala_promotion",
                            {
                                "promotion_id": str(prec.get("id") or ""),
                                "shop_id": str(prec.get("shopId") or ""),
                                "name": str(prec.get("name") or ""),
                                "type": str(prec.get("type") or ""),
                                "status": str(prec.get("status") or ""),
                                "valid_time": str(prec.get("validTime") or ""),
                                "expire_time": str(prec.get("expireTime") or ""),
                            },
                        )
                    )
                    promo_rows_loaded += 1
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                warnings.append(f"促销 JSONL {pf.name} 解析异常，已跳过: {exc}")
                continue
            files_read_meta.append(
                {
                    "file": pf.name,
                    "sheet_name": None,
                    "headers": [
                        "id",
                        "shopId",
                        "name",
                        "type",
                        "status",
                        "validTime",
                        "expireTime",
                    ],
                    "grain": "promotion_catalog_jsonl",
                    "key_columns": ["id", "name", "validTime", "expireTime"],
                    "raw_row_count": p_cnt,
                    "status": "ok" if p_cnt else "zero_rows_filtered",
                }
            )

    if promo_rows_loaded > 0:
        diagnostics.append(
            {
                "source": "拉卡拉促销政策（只读留痕）",
                "status": "ok",
                "detail": f"留痕 {promo_rows_loaded} 条促销政策记录",
            }
        )

    # =========================================================================
    # E. 门店-业务员管辖归属（std_assignments）
    # =========================================================================
    all_dates_for_assign = sorted(order_dates | inv_dates)
    assign_valid_from = (
        all_dates_for_assign[0]
        if all_dates_for_assign
        else datetime.now(UTC).date().isoformat()
    )
    # 仅消费门店主档归属（rep_links_from_stores）并显式标注 erp_master；
    # 严禁将销售订单开单人混入 std_assignments（开单人改走 sales_orders.salesman_ref -> 伴生表）
    seen_assign: set[tuple[str, str]] = set()
    for store_key, rep in rep_links_from_stores:
        customer = customers[store_key]
        cust_name = customer["name"]
        code = "" if customer.get("key_quality") == "name_fallback" else customer["external_code"]
        ak = (store_key, rep)
        if ak in seen_assign:
            continue
        seen_assign.add(ak)
        assignments.append(
            {
                "customer_name": cust_name,
                **({"customer_code": code} if code else {}),
                "rep_user_id": rep,
                "product_line_id": "ALL",
                "valid_from": assign_valid_from,
                "assignment_source": "erp_master",
            }
        )
    if assignments:
        diagnostics.append(
            {
                "source": "门店-业务员管辖归属",
                "status": "ok",
                "detail": f"建立 {len(assignments)} 条门店-业务员归属（解锁团队人效视角）",
            }
        )


    return promo_rows_loaded


def load_lakala_handover_deliveries(
    *,
    handover_files: list[Path],
    warehouses: dict[str, dict[str, Any]],
    deliveries_hdr: dict[str, dict[str, Any]],
    delivery_lines: list[dict[str, Any]],
    files_read_meta: list[dict[str, Any]],
    diagnostics: list[dict[str, Any]],
) -> tuple[int, list[str], AdapterResult | None]:
    """阶段 G：加载仓库另附交接单并统计缺件数明细。"""
    # =========================================================================
    # G. 仓库另附交接单
    # =========================================================================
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
            return (
                0,
                [],
                AdapterResult(
                    package=None, pre_errors=[hres.blocking_error], source_diagnostics=diagnostics
                ),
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
            ddate = _normalize_lakala_date(hrec.get("出库日期") or hrec.get("business_date")) or ""
            wh_name = str(hrec.get("仓库名称") or hrec.get("warehouse_name") or "").strip()
            if not d_doc or not sku or not ddate:
                continue
            if h_qty_dec is None or h_qty_bad:
                missing_handover_qty_rows += 1
                missing_handover_qty_details.append(f"{d_doc}/{sku}")
                continue
            if wh_name:
                warehouses.setdefault(wh_name, make_warehouse_record(wh_name))
            else:
                missing_wh_deliveries += 1
            if d_doc not in deliveries_hdr:
                deliveries_hdr[d_doc] = {
                    "doc_no": d_doc,
                    "business_date": ddate,
                    "posted_at": f"{ddate}T12:00:00+08:00",
                    "sales_order_doc": o_doc or None,
                    "warehouse_name": wh_name or None,
                }
            else:
                if deliveries_hdr[d_doc]["business_date"] != ddate:
                    return (
                        0,
                        [],
                        AdapterResult(
                            package=None,
                            pre_errors=[f"交接单 {d_doc} 在同批内存在不同出库日期冲突"],
                            source_diagnostics=diagnostics,
                        ),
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
            for hk, hv in _strip_lakala_pii(dict(hrec)).items():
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


    return missing_handover_qty_rows, missing_handover_qty_details, None


def load_lakala_ar_ap_snapshots(
    *,
    ar_files: list[Path],
    ap_files: list[Path],
    customers: dict[str, dict[str, Any]],
    ar_snapshots: list[dict[str, Any]],
    ap_snapshots: list[dict[str, Any]],
    files_read_meta: list[dict[str, Any]],
    diagnostics: list[dict[str, Any]],
) -> AdapterResult | None:
    """加载拉卡拉目录内的应收账龄与供应商应付到期表（严格 Decimal，坏数 Fail-Closed）。"""
    from decimal import Decimal

    seen_ar: set[tuple[str, str]] = set()
    ar_incomplete = False
    for arf in ar_files:
        res = load_tabular_with_meta(
            arf, expected_header_sets=_STD_AR_CSV_HEADER_SETS, file_role="拉卡拉应收账龄表"
        )
        files_read_meta.append(
            {
                "file": res.file,
                "sheet_name": res.sheet_name,
                "header_row_index": res.header_row_index,
                "headers": res.headers,
                "grain": "ar_snapshot",
                "key_columns": ["customer_name/结算单位", "balance/期末余额"],
                "raw_row_count": res.raw_row_count,
                "skipped_cover_sheets": res.skipped_sheets,
                "status": res.status,
            }
        )
        if res.blocking_error:
            return AdapterResult(
                package=None,
                pre_errors=[res.blocking_error],
                source_diagnostics=diagnostics,
            )
        file_date = _extract_date_from_filename(arf)
        bad_ar: list[str] = []
        for idx, rec in enumerate(res.records, start=1):
            c_name = str(
                rec.get("customer_name")
                or rec.get("store_name")
                or rec.get("结算单位")
                or rec.get("客户名称")
                or ""
            ).strip()
            bal_raw = (
                rec.get("balance")
                if rec.get("balance") not in (None, "")
                else (
                    rec.get("期末余额")
                    if rec.get("期末余额") not in (None, "")
                    else rec.get("应收余额")
                )
            )
            if not c_name or bal_raw in (None, ""):
                ar_incomplete = True
                continue
            bal_dec, bal_bad = parse_optional_decimal(str(bal_raw).strip().lstrip("¥￥"))
            if bal_bad or bal_dec is None:
                bad_ar.append(f"第{idx}行({c_name})")
                continue
            snap_raw = str(
                rec.get("snapshot_date") or rec.get("快照日期") or rec.get("截止日期") or ""
            ).strip()
            snap_d = _normalize_lakala_date(snap_raw) or file_date
            if not snap_d:
                bad_ar.append(f"第{idx}行({c_name}:缺截止日期)")
                continue
            extras, row_scope, bad_ex = extract_ar_aging_extras(rec)
            if bad_ex:
                bad_ar.append(f"第{idx}行({', '.join(bad_ex[:2])})")
                continue
            c_code = str(
                rec.get("store_id") or rec.get("customer_code") or rec.get("客户编码") or ""
            ).strip()
            store_key = add_customer(customers, c_name, c_code)
            ak = (snap_d, store_key)
            if ak in seen_ar:
                bad_ar.append(f"第{idx}行(同日重复客户:{c_name})")
                continue
            seen_ar.add(ak)
            item: dict[str, Any] = {
                "snapshot_date": snap_d,
                "customer_name": c_name,
                **({"customer_code": c_code} if c_code else {}),
                "balance": _fmt_yuan(bal_dec),
                "snapshot_scope": row_scope or "unknown",
            }
            for ek, ev in extras.items():
                item[ek] = _fmt_yuan(ev)
            ar_snapshots.append(item)
        if bad_ar:
            return AdapterResult(
                package=None,
                pre_errors=[
                    f"拉卡拉应收表 {arf.name} 存在 {len(bad_ar)} 处非法余额/账龄/日期"
                    f"（{', '.join(bad_ar[:4])}），已 Fail-Closed 阻断"
                ],
                source_diagnostics=diagnostics,
            )

    seen_ap: set[tuple[str, str]] = set()
    ap_total = Decimal(0)
    ap_incomplete = False
    for apf in ap_files:
        res = load_tabular_with_meta(
            apf, expected_header_sets=_STD_AP_CSV_HEADER_SETS, file_role="拉卡拉应付到期表"
        )
        files_read_meta.append(
            {
                "file": res.file,
                "sheet_name": res.sheet_name,
                "header_row_index": res.header_row_index,
                "headers": res.headers,
                "grain": "ap_snapshot",
                "key_columns": ["supplier_name/供应商", "balance/期末余额"],
                "raw_row_count": res.raw_row_count,
                "skipped_cover_sheets": res.skipped_sheets,
                "status": res.status,
            }
        )
        if res.blocking_error:
            return AdapterResult(
                package=None,
                pre_errors=[res.blocking_error],
                source_diagnostics=diagnostics,
            )
        file_date = _extract_date_from_filename(apf)
        bad_ap: list[str] = []
        for idx, rec in enumerate(res.records, start=1):
            ap_item, ap_errs = extract_ap_snapshot_dict(rec, default_snapshot_date=file_date)
            if ap_errs:
                bad_ap.extend(f"第{idx}行({e})" for e in ap_errs[:2])
                continue
            if ap_item is None:
                ap_incomplete = True
                continue
            ap_k = (
                str(ap_item["snapshot_date"]),
                str(ap_item.get("supplier_code") or ap_item["supplier_name"]),
            )
            if ap_k in seen_ap:
                bad_ap.append(f"第{idx}行(同日重复供应商:{ap_k[1]})")
                continue
            seen_ap.add(ap_k)
            ap_snapshots.append(ap_item)
            ap_total += Decimal(str(ap_item["balance"]))
        if bad_ap:
            return AdapterResult(
                package=None,
                pre_errors=[
                    f"拉卡拉应付表 {apf.name} 存在 {len(bad_ap)} 处非法金额/日期或重复行"
                    f"（{', '.join(bad_ap[:4])}），已 Fail-Closed 阻断"
                ],
                source_diagnostics=diagnostics,
            )

    if ar_incomplete:
        for ar in ar_snapshots:
            ar["snapshot_scope"] = "unknown"
    if ap_incomplete:
        for ap in ap_snapshots:
            ap["snapshot_scope"] = "unknown"
    if ar_snapshots:
        diagnostics.append(
            {
                "source": "拉卡拉客户应收账龄表",
                "status": "ok",
                "detail": f"加载 {len(ar_snapshots)} 条客户应收快照",
            }
        )
    if ap_snapshots:
        diagnostics.append(
            {
                "source": "拉卡拉供应商应付到期表",
                "status": "ok",
                "detail": (
                    f"加载 {len(ap_snapshots)} 条供应商应付快照"
                    f"（净额合计 {_fmt_yuan(ap_total)} 元）"
                ),
            }
        )
    return None
