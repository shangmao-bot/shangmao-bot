"""舟谱 ERP / 云管家（路线 A 离线授权导出）标准包适配器。"""

from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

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
    _extract_date_from_filename,
    _file_entry_meta,
    _filter_whitelisted_row,
    _fmt_price_preserve,
    _fmt_qty,
    _fmt_yuan,
    _merge_whitelisted_columns,
    _norm_dec_sig,
    add_customer,
    customer_key,
    customer_rows,
    declared_snapshot_scope,
)
from shangmao.connectors.adapters._zhoupu_parsers import (
    _PRODUCT_MASTER_HEADER_SETS,
    _PURE_AMOUNT_ATTR_TOKENS,
    _RETURN_HEADER_SETS,
    _SALES_COST_HEADER_SETS,
    _SALES_HEADER_SETS,
    _STOCK_HEADER_SETS,
    _VOIDED_RETURN_STATUSES,
    _check_return_footer_totals,
    _collapse_3tier_qty,
    _inspect_return_preamble,
    _parse_3tier_group,
    _parse_zhoupu_3tier_conv,
    _parse_zhoupu_conv_factor,
    _pick_zp,
    _pick_zp_opt,
    _record_empty_tail_notice,
)
from shangmao.connectors.adapters._zhoupu_supplements import (
    load_zhoupu_supplemental_tables,
)
from shangmao.connectors.manifest import ConnectorManifest
from shangmao.ingest.date_utils import (
    normalize_date_str,
    normalize_posted_at_str,
)
from shangmao.ingest.standard_package import StandardPackage


def _safe_norm_date(raw: Any, field_name: str, warnings: list[str] | None = None) -> str:
    if raw is None or not str(raw).strip():
        return ""
    try:
        return normalize_date_str(raw, field_name=field_name)
    except ValueError as exc:
        if warnings is not None:
            warnings.append(str(exc))
        return ""

__all__ = ["_record_empty_tail_notice", "load_zhoupu_package"]

_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
_ZHOUPU_EVIDENCE_KEYS: frozenset[str] = frozenset(
    {
        "orderId",
        "订单编号",
        "订单号",
        "doc_no",
        "originStr",
        "lineNo",
        "id",
        "行号",
        "line_no",
        "结算单号",
        "结算单编号",
        "settlementNo",
        "settlementId",
        "单据编号",
        "源订单号",
        "发货单号",
        "出库单号",
        "配送单号",
        "盘点盈亏单编号",
        "单据",
        "采购单号",
        "状态",
        "单据状态",
        "订单状态",
        "orderState",
        "业务属性",
        "businessAttrName",
        "订单类型",
        "单据类型",
        "结款状态",
        "发货单状态",
        "订单时间",
        "结算时间",
        "单据时间",
        "单据日期",
        "业务日期",
        "submitTime",
        "orderDate",
        "审核时间",
        "快照日期",
        "查询日期",
        "创建时间",
        "出库时间",
        "盘点时间",
        "计划数量",
        "结算数量",
        "planBaseQuantity",
        "financeSalesBaseQuantity",
        "结算价",
        "baseSalesPrice",
        "结算金额",
        "financeSalesAmount",
        "计划金额",
        "planAmount",
        "退货数量",
        "退货金额",
        "financeReturnBaseQuantity",
        "financeReturnAmount",
        "成本金额",
        "成本价",
        "采购入库数量",
        "采购入库金额",
        "采购价",
        "参考成本价",
        "已结款",
        "实退金额",
        "入库金额",
        "签收金额",
        "订单金额",
        "未结款",
        "费用金额(元)",
        "费用金额（元）",
        "费用金额",
        "期末余额",
        "应收余额",
        "当前应收",
        "预警库存数量",
        "库存数量",
        "实物库存",
        "现存量",
        "physicalQuantity",
        "可售库存",
        "可用库存",
        "availableQuantity",
        "占用库存",
        "锁定库存",
        "allocatedQuantity",
        "实物库存（小）",
        "实物库存（中）",
        "实物库存（大）",
        "可售库存（小）",
        "可售库存（中）",
        "可售库存（大）",
        "占用库存（小）",
        "占用库存（中）",
        "占用库存（大）",
        "单位名称（小）",
        "单位名称（中）",
        "单位名称（大）",
        "实物成本金额",
        "财务库存金额（元）",
        "财务库存金额",
        "库存成本金额",
        "记账成本金额",
        "盈亏数量（小）",
        "盈亏数量(小)",
        "盈亏数量",
        "收入",
        "收款金额",
        "商品名称",
        "商品",
        "商品编码",
        "条码",
        "条形码",
        "goodsId",
        "goodsName",
        "客户名称",
        "客户",
        "consumerId",
        "consumerName",
        "结算单位",
        "仓库",
        "仓库名称",
        "warehouseName",
        "片区",
        "线路",
        "客户区域",
        "业务员",
        "开单人",
        "专属业务员",
        "制单人",
        "供应商",
        "供应商名称",
        "规格",
        "specifications",
        "单位",
        "小单位",
        "中单位",
        "大单位",
        "类别",
        "品牌",
        "渠道",
        "费用类别",
        "费用类型",
        "费用项目",
        "账户名称",
        "盈亏类型",
        "数量",
        "金额",
        "单价",
        "生产日期",
        "到期日期",
        "批次号",
        "批号",
        "效期",
    }
)


_ZHOUPU_SALES_VOID_EN_RE = re.compile(
    r"\b(?:void(?:ed)?|cancel(?:led|ed)?|reject(?:ed)?|closed?)\b",
    re.IGNORECASE,
)
_ZHOUPU_SALES_PENDING_EN_RE = re.compile(
    r"\b(?:unconfirmed|unapproved|abnormal|unsettled|unfinished|"
    r"not[\s_-]?confirmed|pending|draft)\b",
    re.IGNORECASE,
)
_ZHOUPU_SALES_CONFIRMED_EN_RE = re.compile(
    r"\b(?:confirmed|approved|completed|settled|normal|finished)\b",
    re.IGNORECASE,
)
_ZHOUPU_SALES_STATUS_KEYS: tuple[str, ...] = (
    "orderStateName",
    "订单状态",
    "单据状态",
    "orderState",
    "状态",
    "settlementStateName",
    "settlementState",
    "statusName",
    "status",
)


def _normalize_zhoupu_sales_status(raw: Any, *, allow_empty_default: bool = True) -> str:
    """舟谱销售状态 Fail-Closed 归一化：先判作废与待确认/否定词，再按整词边界判已确认。"""
    txt = str(raw or "").strip().lower()
    if not txt:
        return "confirmed" if allow_empty_default else "pending_confirmation"
    if _ZHOUPU_SALES_VOID_EN_RE.search(txt) or any(
        k in txt
        for k in (
            "作废",
            "取消",
            "撤单",
            "撤销",
            "阻断",
            "驳回",
            "关闭",
        )
    ):
        return "voided"
    if _ZHOUPU_SALES_PENDING_EN_RE.search(txt) or any(
        k in txt
        for k in (
            "待财务",
            "待审核",
            "待审批",
            "待确认",
            "待结算",
            "草稿",
            "审核中",
            "确认中",
            "审批中",
            "异常",
            "非正常",
            "不正常",
            "未审核",
            "未确认",
            "未结算",
            "未完成",
            "未审",
        )
    ):
        return "pending_confirmation"
    if (
        txt in {"确认", "完成", "出库", "审核"}
        or _ZHOUPU_SALES_CONFIRMED_EN_RE.search(txt)
        or any(
            k in txt
            for k in (
                "财务确认",
                "已确认",
                "已完成",
                "已出库",
                "已审核",
                "已结算",
                "正常",
            )
        )
    ):
        return "confirmed"
    return "pending_confirmation"


def _resolve_zhoupu_sales_status(rec: dict[str, Any]) -> tuple[str, str]:
    """从舟谱销售记录的全部状态列解析归一化状态（优先人类可读 *Name，并校验多列最严状态）。"""
    has_status_col = any(k in rec for k in _ZHOUPU_SALES_STATUS_KEYS)
    if not has_status_col:
        return "confirmed", "财务确认"

    candidates: list[str] = []
    # (Name, Code) 成对字段优先采用非空可读名称，避免纯数字枚举码误判待确认
    for name_key, code_key in (
        ("orderStateName", "orderState"),
        ("settlementStateName", "settlementState"),
        ("statusName", "status"),
    ):
        name_val = str(rec.get(name_key) or "").strip()
        code_val = str(rec.get(code_key) or "").strip()
        if name_val:
            candidates.append(name_val)
        elif code_val:
            candidates.append(code_val)
    for cn_key in ("订单状态", "单据状态", "状态"):
        cn_val = str(rec.get(cn_key) or "").strip()
        if cn_val:
            candidates.append(cn_val)

    if not candidates:
        return "pending_confirmation", ""

    normalized = [
        _normalize_zhoupu_sales_status(val, allow_empty_default=False)
        for val in candidates
    ]
    joined_label = "/".join(dict.fromkeys(candidates))
    if "voided" in normalized:
        return "voided", joined_label
    if "pending_confirmation" in normalized:
        return "pending_confirmation", joined_label
    return "confirmed", joined_label


def load_zhoupu_package(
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

    sales_json_files = collect_unique_files(source_dir, ("*销售明细*.json",))
    stock_json_files = collect_unique_files(source_dir, ("*库存查询*.json",))
    return_json_files = collect_unique_files(source_dir, ("*退单*.json", "*退货*.json"))
    sales_tab_files = collect_unique_files(source_dir, ("*销售明细*.csv", "*销售明细*.xlsx"))
    sales_cost_tab_files = collect_unique_files(
        source_dir, ("*销售结算明细*.csv", "*销售结算明细*.xlsx")
    )
    stock_tab_files = collect_unique_files(source_dir, ("*库存查询*.csv", "*库存查询*.xlsx"))
    expiry_tab_files = collect_unique_files(
        source_dir,
        ("*临期库存明细*.csv", "*临期库存明细*.xlsx", "*临期预警*.csv", "*临期预警*.xlsx"),
    )
    return_tab_files = collect_unique_files(
        source_dir, ("*访销退单*.csv", "*访销退单*.xlsx", "*退单*.csv", "*退单*.xlsx")
    )
    product_master_files = collect_unique_files(
        source_dir, ("*商品档案*.csv", "*商品档案*.xlsx")
    )
    ar_tab_files = collect_unique_files(
        source_dir,
        (
            "*应收款汇总*.csv",
            "*应收款汇总*.xlsx",
            "*客户应收*.csv",
            "*客户应收*.xlsx",
            "*应收账龄*.csv",
            "*应收账龄*.xlsx",
        ),
    )
    ap_tab_files = collect_unique_files(
        source_dir,
        (
            "*应付款汇总*.csv",
            "*应付款汇总*.xlsx",
            "*供应商应付*.csv",
            "*供应商应付*.xlsx",
            "*应付账龄*.csv",
            "*应付账龄*.xlsx",
            "*应付到期*.csv",
            "*应付到期*.xlsx",
            "payables.csv",
            "payables_*.csv",
        ),
    )
    po_tab_files = collect_unique_files(
        source_dir,
        ("*采购订货明细*.csv", "*采购订货明细*.xlsx", "*采购明细*.csv", "*采购明细*.xlsx"),
    )
    delivery_tab_files = collect_unique_files(source_dir, ("*出库单*.csv", "*出库单*.xlsx"))
    customer_master_files = collect_unique_files(
        source_dir, ("*客户档案*.csv", "*客户档案*.xlsx")
    )
    profit_loss_tab_files = collect_unique_files(
        source_dir, ("*盈亏汇总*.csv", "*盈亏汇总*.xlsx")
    )
    fee_tab_files = collect_unique_files(
        source_dir,
        (
            "*费用单汇总*.csv",
            "*费用单汇总*.xlsx",
            "*按费用类别*.csv",
            "*按费用类别*.xlsx",
            "*费用明细*.csv",
            "*费用明细*.xlsx",
        ),
    )
    cashflow_tab_files = collect_unique_files(
        source_dir, ("*账户收支*.csv", "*账户收支*.xlsx")
    )
    stock_count_hdr_files = collect_unique_files(
        source_dir, ("*盘点盈亏单*.csv", "*盘点盈亏单*.xlsx")
    )
    dispatch_hdr_files = collect_unique_files(
        source_dir, ("*配送单*.csv", "*配送单*.xlsx")
    )
    transfer_summary_files = collect_unique_files(
        source_dir,
        ("*调拨汇总*.csv", "*调拨汇总*.xlsx", "*调拨报表汇总*.csv", "*调拨报表汇总*.xlsx"),
    )

    has_sales_files = bool(sales_json_files or sales_tab_files)
    has_stock_files = bool(stock_json_files or stock_tab_files)
    has_standalone_returns = bool(return_json_files or return_tab_files)
    has_extra_tables = bool(
        ar_tab_files
        or ap_tab_files
        or po_tab_files
        or expiry_tab_files
        or delivery_tab_files
        or customer_master_files
        or profit_loss_tab_files
        or fee_tab_files
        or cashflow_tab_files
        or stock_count_hdr_files
        or dispatch_hdr_files
        or transfer_summary_files
    )

    if (
        not has_sales_files
        and not has_stock_files
        and not has_standalone_returns
        and not has_extra_tables
    ):
        diagnostics.append(
            {
                "source": "品牌销售明细",
                "status": "missing_table",
                "detail": "未找到 *销售明细*、*库存查询*、*访销退单* 或补充业务导出文件",
            }
        )
        return AdapterResult(
            package=None,
            pre_errors=[
                "舟谱接入缺少可识别来源：未发现 *销售明细*、*库存查询*、*访销退单* 或补充表文件"
            ],
            source_diagnostics=diagnostics,
        )

    customers: dict[str, dict[str, Any]] = {}
    products: dict[str, dict[str, Any]] = {}
    warehouses: dict[str, dict[str, Any]] = {}
    sales_orders: dict[str, dict[str, Any]] = {}
    sales_order_lines: list[dict[str, Any]] = []
    returns_hdr: dict[str, dict[str, Any]] = {}
    return_lines: list[dict[str, Any]] = []
    inventory_snapshots: list[dict[str, Any]] = []
    inventory_moves: list[dict[str, Any]] = []
    ar_snapshots: list[dict[str, Any]] = []
    ap_snapshots: list[dict[str, Any]] = []
    assignments: list[dict[str, Any]] = []
    fee_items: list[dict[str, Any]] = []
    payments: list[dict[str, Any]] = []
    bank_receipts: list[dict[str, Any]] = []
    purchase_orders: dict[str, dict[str, Any]] = {}
    purchase_order_lines: list[dict[str, Any]] = []
    extra_raw_docs: list[tuple[str, dict[str, Any]]] = []
    files_read_meta: list[dict[str, Any]] = []
    warnings: list[str] = []

    # 可选加载同目录官表《商品档案》，提取大/中/小单位换算、标准条码与参考进价
    product_conv_map: dict[str, dict[str, Any]] = {}
    for pmf in product_master_files:
        pm_res = load_tabular_with_meta(
            pmf, expected_header_sets=_PRODUCT_MASTER_HEADER_SETS, file_role="舟谱商品档案"
        )
        if pm_res.blocking_error:
            warnings.append(
                f"商品档案 {pmf.name} 未能识别表头，已忽略换算辅助：{pm_res.blocking_error}"
            )
            continue
        files_read_meta.append(
            _file_entry_meta(
                pm_res,
                grain="product_master",
                key_columns=["商品名称", "小单位条码", "大单位条码", "大单位换算", "进价(大单位)"],
            )
        )
        _record_empty_tail_notice(
            pm_res, role="商品档案", warnings=warnings, diagnostics=diagnostics
        )
        for prec in pm_res.records:
            pname = str(prec.get("商品名称") or "").strip()
            s_code = str(prec.get("小单位条码") or "").strip()
            b_code = str(prec.get("大单位条码") or "").strip()
            big_f_dec = _parse_zhoupu_conv_factor(_pick_zp_opt(prec, ("大单位换算",)))
            raw_unit_conv = _pick_zp_opt(prec, ("单位换算",))
            t3_big, t3_mid = _parse_zhoupu_3tier_conv(raw_unit_conv)
            mid_f_dec = t3_mid if t3_mid is not None else _parse_zhoupu_conv_factor(raw_unit_conv)
            if big_f_dec is None and t3_big is not None:
                big_f_dec = t3_big
            small_unit = str(prec.get("小单位") or "").strip()
            big_unit = str(prec.get("大单位") or "").strip()
            has_big_unit = bool(big_unit)
            has_mid_unit = bool(str(prec.get("中单位") or "").strip()) or (t3_mid is not None)
            if big_f_dec is None and mid_f_dec is not None and has_big_unit and not has_mid_unit:
                big_f_dec = mid_f_dec
            # 从《商品档案》提取基础单位参考进价（仅作库存实物成本缺失时的兜底）
            small_cost_dec, small_cost_bad = parse_optional_decimal(
                _pick_zp_opt(prec, ("进价(小单位)", "进价（小单位）", "小单位进价", "参考进价"))
            )
            big_cost_dec, big_cost_bad = parse_optional_decimal(
                _pick_zp_opt(prec, ("进价(大单位)", "进价（大单位）", "大单位进价"))
            )
            master_unit_cost: Decimal | None = None
            if not small_cost_bad and small_cost_dec is not None and small_cost_dec > 0:
                master_unit_cost = small_cost_dec
            elif not big_cost_bad and big_cost_dec is not None and big_cost_dec > 0:
                if big_f_dec is not None and big_f_dec > 0:
                    master_unit_cost = big_cost_dec / big_f_dec
                elif not has_big_unit or small_unit == big_unit:
                    master_unit_cost = big_cost_dec
            entry_conv = {
                "big_factor": big_f_dec,
                "mid_factor": mid_f_dec,
                "small_unit": small_unit,
                "big_unit": big_unit,
                "category": str(prec.get("类别") or "").strip(),
                "brand": str(prec.get("品牌") or "").strip(),
                "preferred_sku": s_code or b_code or pname,
                "master_unit_cost": master_unit_cost,
            }
            for k in (s_code, b_code, pname):
                if k:
                    product_conv_map.setdefault(k, entry_conv)

    # 可选加载同目录官表《销售结算明细表》，按精确结算单号+商品+金额补齐逐行记账成本价
    settle_cost_exact: dict[tuple[str, str, int], list[Decimal]] = {}
    settle_cost_doc_prod: dict[tuple[str, str], list[Decimal]] = {}
    sales_cost_rows_loaded = 0
    for scf in sales_cost_tab_files:
        sc_res = load_tabular_with_meta(
            scf, expected_header_sets=_SALES_COST_HEADER_SETS, file_role="舟谱销售结算明细"
        )
        if sc_res.blocking_error:
            warnings.append(
                f"销售结算明细 {scf.name} 未能识别表头，已跳过逐行成本补全：{sc_res.blocking_error}"
            )
            continue
        files_read_meta.append(
            _file_entry_meta(
                sc_res,
                grain="sales_settlement_cost",
                key_columns=["单据编号", "商品名称", "结算金额", "成本金额"],
            )
        )
        _record_empty_tail_notice(
            sc_res, role="销售结算明细", warnings=warnings, diagnostics=diagnostics
        )
        for srec in sc_res.records:
            s_doc = str(_pick_zp_opt(srec, ("单据编号", "结算单编号", "结算单号")) or "").strip()
            s_prod = str(_pick_zp_opt(srec, ("商品名称", "商品")) or "").strip()
            if not s_doc or not s_prod:
                continue
            amt_raw = _pick_zp_opt(srec, ("结算金额",))
            cost_raw = _pick_zp_opt(srec, ("成本金额",))
            amt_clean = amt_raw.lstrip("¥￥").strip() if amt_raw is not None else None
            cost_clean = cost_raw.lstrip("¥￥").strip() if cost_raw is not None else None
            s_amt_dec, s_amt_bad = parse_optional_decimal(amt_clean)
            s_cost_dec, s_cost_bad = parse_optional_decimal(cost_clean)
            if s_amt_bad or s_cost_bad or s_amt_dec is None or s_cost_dec is None:
                continue
            s_amt_cents = int(
                (s_amt_dec * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            )
            settle_cost_exact.setdefault((s_doc, s_prod, s_amt_cents), []).append(s_cost_dec)
            settle_cost_doc_prod.setdefault((s_doc, s_prod), []).append(s_cost_dec)
            sales_cost_rows_loaded += 1
    if sales_cost_rows_loaded > 0:
        diagnostics.append(
            {
                "source": "销售结算明细（逐行记账成本）",
                "status": "ok",
                "detail": (
                    f"加载 {sales_cost_rows_loaded} 条官方记账成本明细，"
                    "用于按结算单精准补齐销售成本"
                ),
            }
        )
    sales_cost_matched_lines = 0
    confirmed_sales_lines_by_date: dict[str, int] = {}
    cost_matched_lines_by_date: dict[str, int] = {}

    raw_sales_entries: list[tuple[str, int, dict[str, Any], bool]] = []
    sales_json_payloads: dict[str, dict[str, Any]] = {}
    for jf in sales_json_files:
        data, jerr = load_json_dict(jf, file_role="舟谱品牌销售明细")
        if jerr or data is None:
            err_msg = jerr or f"舟谱品牌销售明细 {jf.name} JSON 解析失败"
            diagnostics.append(
                {"source": f"品牌销售明细({jf.name})", "status": "error", "detail": err_msg}
            )
            return AdapterResult(
                package=None, pre_errors=[err_msg], source_diagnostics=diagnostics
            )
        raw_recs = data.get("records")
        if raw_recs is not None and not isinstance(raw_recs, list):
            err_msg = f"舟谱品牌销售明细 {jf.name} records 字段必须为数组"
            diagnostics.append(
                {"source": f"品牌销售明细({jf.name})", "status": "error", "detail": err_msg}
            )
            return AdapterResult(
                package=None, pre_errors=[err_msg], source_diagnostics=diagnostics
            )
        sales_json_payloads[jf.name] = data
        recs = [dict(r) for r in (raw_recs or []) if isinstance(r, dict)]
        headers = sorted({k for r in recs[:10] for k in r})
        files_read_meta.append(
            {
                "file": jf.name,
                "sheet_name": None,
                "headers": headers,
                "grain": "sales_order_line",
                "key_columns": ["orderId", "goodsId", "lineNo", "结算单号"],
                "raw_row_count": len(recs),
                "page": data.get("page") or data.get("pageNo") or data.get("current"),
                "total_pages": data.get("total_pages")
                or data.get("totalPages")
                or data.get("pages"),
                "reported_total": (
                    data.get("total_count")
                    if data.get("total_count") is not None
                    else data.get("total")
                ),
                "status": "ok" if recs else "zero_rows_filtered",
            }
        )
        for idx, rec in enumerate(recs, 1):
            raw_sales_entries.append((jf.name, idx, rec, True))

    footer_verified_sales_files: set[str] = set()
    for tf in sales_tab_files:
        res = load_tabular_with_meta(
            tf, expected_header_sets=_SALES_HEADER_SETS, file_role="舟谱品牌销售明细"
        )
        files_read_meta.append(
            _file_entry_meta(
                res,
                grain="sales_order_line",
                key_columns=["订单编号", "商品/商品编码", "结算单号"],
            )
        )
        if res.blocking_error:
            diagnostics.append(
                {
                    "source": f"品牌销售明细({tf.name})",
                    "status": res.status,
                    "detail": res.blocking_error,
                }
            )
            return AdapterResult(
                package=None,
                pre_errors=[res.blocking_error],
                source_diagnostics=diagnostics,
            )
        _record_empty_tail_notice(
            res, role="品牌销售明细", warnings=warnings, diagnostics=diagnostics
        )
        # 仅当单份官方表存在总计尾行且全部明细结算金额精确等于尾行总计（容差 0.00）时，
        # 证明每行均为官表独立明细行（非手工复制重复行），允许以表内行序区分同结算单同品拆行。
        if (
            len(sales_tab_files) == 1
            and not sales_json_files
            and res.skipped_subtotals == 1
            and res.footer_totals
            and res.records
        ):
            footer_amt_raw = _pick_zp_opt(
                res.footer_totals, ("结算金额", "financeSalesAmount")
            )
            footer_amt_clean = (
                footer_amt_raw.lstrip("¥￥").strip() if footer_amt_raw is not None else None
            )
            footer_amt_dec, footer_amt_bad = parse_optional_decimal(footer_amt_clean)
            footer_qty_raw = _pick_zp_opt(
                res.footer_totals, ("结算数量", "financeSalesBaseQuantity")
            )
            footer_qty_dec, footer_qty_bad = parse_optional_decimal(footer_qty_raw)
            if footer_amt_dec is not None and not footer_amt_bad and not footer_qty_bad:
                rows_sum = Decimal(0)
                rows_qty_sum = Decimal(0)
                signed_rows_qty_sum = Decimal(0)
                zero_amt_qty_sum = Decimal(0)
                has_neg_amt_pos_qty = False
                has_frac_qty = False
                all_amt_ok = True
                all_qty_ok = True
                for rec_item in res.records:
                    ra_raw = _pick_zp_opt(rec_item, ("结算金额", "financeSalesAmount"))
                    ra_dec, ra_bad = parse_optional_decimal(ra_raw)
                    if ra_dec is None or ra_bad:
                        all_amt_ok = False
                        break
                    rows_sum += ra_dec
                    if footer_qty_dec is not None:
                        rq_raw = _pick_zp_opt(
                            rec_item, ("结算数量", "financeSalesBaseQuantity")
                        )
                        rq_dec, rq_bad = parse_optional_decimal(rq_raw)
                        if rq_bad:
                            all_qty_ok = False
                            break
                        if rq_dec is not None:
                            rows_qty_sum += rq_dec
                            if ra_dec < Decimal(0) and rq_dec > Decimal(0):
                                has_neg_amt_pos_qty = True
                                signed_rows_qty_sum -= rq_dec
                            else:
                                signed_rows_qty_sum += rq_dec
                            if ra_dec == Decimal(0):
                                zero_amt_qty_sum += abs(rq_dec)
                            if rq_dec != rq_dec.to_integral_value():
                                has_frac_qty = True
                amt_match = all_amt_ok and rows_sum.quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                ) == footer_amt_dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                exact_qty_match = footer_qty_dec is None or (
                    all_qty_ok
                    and (
                        rows_qty_sum == footer_qty_dec
                        or signed_rows_qty_sum == footer_qty_dec
                    )
                )
                # 舟谱多单位/含正数退货行官表：结算金额严格核平（0.00），明细数量混含不同单位或
                # 退货正数而尾行展示折算件数；仅当差异超过全部 0 元行数量和时放行并披露。
                mixed_unit_qty_disclosed = (
                    footer_qty_dec is not None
                    and all_qty_ok
                    and (has_neg_amt_pos_qty or has_frac_qty)
                    and abs(rows_qty_sum - footer_qty_dec) > zero_amt_qty_sum
                    and abs(signed_rows_qty_sum - footer_qty_dec) > zero_amt_qty_sum
                )
                if amt_match and (exact_qty_match or mixed_unit_qty_disclosed):
                    footer_verified_sales_files.add(tf.name)
                    if mixed_unit_qty_disclosed and not exact_qty_match:
                        qty_note = (
                            f"品牌销售明细({tf.name})尾行结算金额已精确核平"
                            f"（{_fmt_yuan(footer_amt_dec)}），"
                            f"结算数量列含多单位/退货正数混排"
                            f"（明细合计 {rows_qty_sum} vs 尾行 {footer_qty_dec}），"
                            "已按金额尾行精确核平启用官表行序键"
                        )
                        warnings.append(qty_note)
                        diagnostics.append(
                            {
                                "source": f"品牌销售明细({tf.name})-尾行口径说明",
                                "status": "ok",
                                "detail": qty_note,
                            }
                        )
        for idx, rec in enumerate(res.records, 1):
            raw_sales_entries.append((tf.name, idx, dict(rec), False))

    if has_sales_files and not raw_sales_entries:
        diagnostics.append(
            {
                "source": "品牌销售明细",
                "status": "zero_rows_filtered",
                "detail": "销售明细文件已读取，当前筛选条件返回 0 行",
            }
        )
        if not has_stock_files and not has_standalone_returns:
            return AdapterResult(
                package=None,
                pre_errors=["舟谱品牌销售明细当前筛选结果为 0 行，请核实查询期间与账套授权"],
                source_diagnostics=diagnostics,
            )
    elif has_sales_files:
        diagnostics.append(
            {
                "source": "品牌销售明细",
                "status": "ok",
                "detail": f"读取 {len(raw_sales_entries)} 条原始记录",
            }
        )
    else:
        diagnostics.append(
            {
                "source": "品牌销售明细",
                "status": "missing_table",
                "detail": "本次仅提供库存查询或退单（未导出品牌销售明细，销售指标暂不启用）",
            }
        )

    tabular_raw_sales_count = sum(1 for _, _, _, is_j in raw_sales_entries if not is_j)

    # 第一遍：三态解析并按业务对 (doc_no, sku) 脱离格式/文件名边界做去重与歧义传播判定
    parsed_sales: list[dict[str, Any]] = []
    entries_by_pair: dict[tuple[str, str], list[dict[str, Any]]] = {}
    header_conflict_rows: list[str] = []
    doc_status_seen: dict[str, str] = {}
    for entry_idx, (fname, row_idx, rec, is_json) in enumerate(raw_sales_entries):
        doc_no = str(
            rec.get("orderId") or rec.get("订单编号") or rec.get("originStr") or ""
        ).strip()
        sku = str(
            rec.get("goodsId")
            or rec.get("商品编码")
            or rec.get("条码")
            or rec.get("条形码")
            or rec.get("商品名称")
            or rec.get("商品")
            or ""
        ).strip()
        if not doc_no or not sku:
            continue
        raw_line_id = str(rec.get("lineNo") or rec.get("id") or "").strip()
        if not raw_line_id and fname in footer_verified_sales_files:
            raw_line_id = f"r{row_idx}"
        settlement_no = str(
            rec.get("结算单号")
            or rec.get("结算单编号")
            or rec.get("settlementNo")
            or rec.get("settlementId")
            or ""
        ).strip()
        business_attr = str(rec.get("业务属性") or rec.get("businessAttrName") or "").strip()
        if raw_line_id and settlement_no:
            explicit_sub = f"{settlement_no}:{raw_line_id}"
            key_kind = "line_settle"
        elif raw_line_id:
            explicit_sub = raw_line_id
            key_kind = "line"
        elif settlement_no:
            explicit_sub = (
                f"settle:{settlement_no}:{business_attr}"
                if business_attr
                else f"settle:{settlement_no}"
            )
            key_kind = "settle"
        else:
            explicit_sub = ""
            key_kind = "unkeyed"

        submit_raw = str(
            rec.get("submitTime") or rec.get("订单时间") or rec.get("结算时间") or ""
        ).strip()
        try:
            bdate = normalize_date_str(submit_raw, field_name="品牌销售明细日期")
        except ValueError as exc:
            msg = f"舟谱品牌销售明细存在无法识别的日期 {submit_raw!r}: {exc}"
            diagnostics.append(
                {"source": "品牌销售明细-日期异常", "status": "error", "detail": msg}
            )
            return AdapterResult(
                package=None, pre_errors=[msg], warnings=warnings, source_diagnostics=diagnostics
            )
        posted_at = normalize_posted_at_str(submit_raw, bdate, default_time="10:00:00")
        cust_code = str(
            rec.get("consumerId")
            or rec.get("客户唯一序号")
            or rec.get("客户编码")
            or rec.get("customer_code")
            or ""
        ).strip()
        cust_code = re.sub(r"^(\d+)\.0+$", r"\1", cust_code)
        cust_name = str(
            rec.get("consumerName") or rec.get("客户名称") or rec.get("客户") or cust_code
        ).strip()
        goods_name = str(rec.get("goodsName") or rec.get("商品名称") or rec.get("商品") or sku)
        base_cat = str(rec.get("baseCategory") or rec.get("类别") or rec.get("品牌") or "日配饮品")
        order_status, state_text = _resolve_zhoupu_sales_status(rec)
        is_pending = order_status == "pending_confirmation"
        # 同订单不同结算单（如正常销售结算 JS 与退货结算 THJS）允许独立处于不同审核状态；
        # 仅当同一 (doc_no, settlement_no)（或无结算单号的同 doc_no）出现冲突状态时整包拒收。
        status_scope_key = (
            f"{doc_no}::{settlement_no}" if settlement_no else doc_no
        )
        prev_doc_status = doc_status_seen.get(status_scope_key)
        if prev_doc_status is not None and prev_doc_status != order_status:
            header_conflict_rows.append(
                f"{status_scope_key}: 状态 {prev_doc_status} vs {order_status}（{state_text}）"
            )
        else:
            doc_status_seen.setdefault(status_scope_key, order_status)

        plan_qty_raw = _pick_zp_opt(rec, ("planBaseQuantity", "计划数量"))
        plan_qty_dec, plan_qty_bad = parse_optional_decimal(plan_qty_raw)
        confirmed_qty_raw = _pick_zp_opt(rec, ("financeSalesBaseQuantity", "结算数量"))
        confirmed_qty_dec, confirmed_qty_bad = parse_optional_decimal(confirmed_qty_raw)
        unit_price_raw = _pick_zp_opt(rec, ("baseSalesPrice", "结算价"))
        unit_price_dec, unit_price_bad = parse_optional_decimal(unit_price_raw)
        settle_amt_raw = _pick_zp_opt(rec, ("financeSalesAmount", "结算金额"))
        settle_amt_dec, settle_amt_bad = parse_optional_decimal(settle_amt_raw)
        plan_amt_raw = _pick_zp_opt(rec, ("planAmount", "计划金额"))
        plan_amt_dec, plan_amt_bad = parse_optional_decimal(plan_amt_raw)

        # 防止字符串 "0" 被当真值触发除零；仅在确认数量非零且有效时由结算金额反推单价
        if (
            unit_price_dec is None
            and not unit_price_bad
            and settle_amt_dec is not None
            and not settle_amt_bad
            and confirmed_qty_dec is not None
            and not confirmed_qty_bad
            and confirmed_qty_dec != Decimal(0)
        ):
            unit_price_dec = settle_amt_dec / confirmed_qty_dec

        has_ret_key = any(
            k in rec and rec[k] not in (None, "")
            for k in (
                "financeReturnBaseQuantity",
                "financeReturnAmount",
                "退货数量",
                "退货金额",
            )
        )
        ret_qty_raw = _pick_zp_opt(rec, ("financeReturnBaseQuantity", "退货数量"))
        ret_qty_dec, ret_qty_bad = parse_optional_decimal(ret_qty_raw)
        ret_amt_raw = _pick_zp_opt(rec, ("financeReturnAmount", "退货金额"))
        ret_amt_dec, ret_amt_bad = parse_optional_decimal(ret_amt_raw)

        qty_for_sig = (
            plan_qty_dec if (is_pending and plan_qty_dec is not None) else confirmed_qty_dec
        )
        amt_for_sig = (
            settle_amt_dec
            if settle_amt_dec is not None
            else (
                qty_for_sig * unit_price_dec
                if (qty_for_sig is not None and unit_price_dec is not None)
                else None
            )
        )
        ret_qty_sig = (
            _norm_dec_sig(ret_qty_dec)
            if (ret_qty_dec is not None and ret_qty_dec != Decimal(0))
            else "0"
        )
        ret_amt_sig = (
            _norm_dec_sig(ret_amt_dec, money=True)
            if (ret_amt_dec is not None and ret_amt_dec != Decimal(0))
            else "0.00"
        )
        content_sig = (
            bdate,
            customer_key(cust_code, cust_name),
            order_status,
            _norm_dec_sig(qty_for_sig),
            _norm_dec_sig(unit_price_dec, money=True),
            _norm_dec_sig(amt_for_sig, money=True),
            ret_qty_sig,
            ret_amt_sig,
        )
        item_entry: dict[str, Any] = {
            "entry_idx": entry_idx,
            "fname": fname,
            "row_idx": row_idx,
            "rec": rec,
            "is_json": is_json,
            "doc_no": doc_no,
            "sku": sku,
            "raw_line_id": raw_line_id,
            "settlement_no": settlement_no,
            "explicit_sub": explicit_sub,
            "key_kind": key_kind,
            "bdate": bdate,
            "posted_at": posted_at,
            "cust_code": cust_code,
            "cust_name": cust_name,
            "goods_name": goods_name,
            "base_cat": base_cat,
            "state_text": state_text,
            "is_pending": is_pending,
            "is_voided": order_status == "voided",
            "order_status": order_status,
            "plan_qty_dec": plan_qty_dec,
            "plan_qty_bad": plan_qty_bad,
            "confirmed_qty_dec": confirmed_qty_dec,
            "confirmed_qty_bad": confirmed_qty_bad,
            "unit_price_dec": unit_price_dec,
            "unit_price_bad": unit_price_bad,
            "settle_amt_dec": settle_amt_dec,
            "settle_amt_bad": settle_amt_bad,
            "plan_amt_dec": plan_amt_dec,
            "plan_amt_bad": plan_amt_bad,
            "has_ret_key": has_ret_key,
            "ret_qty_dec": ret_qty_dec,
            "ret_qty_bad": ret_qty_bad,
            "ret_amt_dec": ret_amt_dec,
            "ret_amt_bad": ret_amt_bad,
            "business_attr": business_attr,
            "sig": content_sig,
        }
        parsed_sales.append(item_entry)
        entries_by_pair.setdefault((doc_no, sku), []).append(item_entry)

    if header_conflict_rows:
        raise ValueError(
            f"舟谱销售明细存在同单号跨门店/跨营业日/状态单头冲突"
            f"（{', '.join(header_conflict_rows[:5])}），已整批拒收，请核对原单号"
        )

    ambiguous_pairs: set[tuple[str, str]] = set()
    keyed_conflicts: list[str] = []
    skip_entry_bucket: dict[int, str] = {}
    canonical_has_ret_key: dict[int, bool] = {}

    def _mark_skip_bucket(
        primary_entries: list[dict[str, Any]], dup_entry: dict[str, Any]
    ) -> None:
        if dup_entry["has_ret_key"]:
            for pe in primary_entries:
                canonical_has_ret_key[pe["entry_idx"]] = True
        same_fmt = any(pe["is_json"] == dup_entry["is_json"] for pe in primary_entries)
        if same_fmt:
            skip_entry_bucket[dup_entry["entry_idx"]] = (
                "json" if dup_entry["is_json"] else "tabular"
            )
        else:
            skip_entry_bucket[dup_entry["entry_idx"]] = "cross_format"

    for pair, group in entries_by_pair.items():
        line_settle_entries = [e for e in group if e["key_kind"] == "line_settle"]
        line_only_entries = [e for e in group if e["key_kind"] == "line"]
        settle_entries = [e for e in group if e["key_kind"] == "settle"]
        unkeyed_entries = [e for e in group if e["key_kind"] == "unkeyed"]

        # 结算单号是单据级键而非行级键：同文件内同结算单号多行（如拆行结算）不可静默去重，转待核
        if settle_entries:
            settle_per_file = Counter(
                (str(e["fname"]), str(e["explicit_sub"])) for e in settle_entries
            )
            if any(cnt > 1 for cnt in settle_per_file.values()):
                ambiguous_pairs.add(pair)
                continue

        if line_settle_entries:
            primary_kind = "line_settle"
            primary_raw = line_settle_entries
            secondary_raw = [*line_only_entries, *settle_entries, *unkeyed_entries]
        elif line_only_entries:
            primary_kind = "line"
            primary_raw = line_only_entries
            secondary_raw = [*settle_entries, *unkeyed_entries]
        elif settle_entries:
            primary_kind = "settle"
            primary_raw = settle_entries
            secondary_raw = list(unkeyed_entries)
        else:
            primary_kind = "unkeyed"
            primary_raw = unkeyed_entries
            secondary_raw = []

        # 同属 line/line_settle 但跨格式（JSON vs CSV）行键命名空间不相交（如 id vs lineNo）时，
        # 按首个格式作为主键组、另一格式并入副组做签名多重集核对，防止异构命名空间静默双计。
        if primary_kind in ("line_settle", "line"):
            json_p = [e for e in primary_raw if e["is_json"]]
            tab_p = [e for e in primary_raw if not e["is_json"]]
            if json_p and tab_p:
                j_subs = {str(e["explicit_sub"]) for e in json_p}
                t_subs = {str(e["explicit_sub"]) for e in tab_p}
                if j_subs.isdisjoint(t_subs):
                    primary_raw = json_p
                    secondary_raw = [*tab_p, *secondary_raw]

        canonical_primary: list[dict[str, Any]] = []
        if primary_kind in ("line_settle", "line", "settle"):
            by_sub: dict[str, dict[str, Any]] = {}
            for e in primary_raw:
                sub = str(e["explicit_sub"])
                if sub not in by_sub:
                    by_sub[sub] = e
                    canonical_has_ret_key[e["entry_idx"]] = bool(e["has_ret_key"])
                else:
                    first_e = by_sub[sub]
                    if first_e["sig"] != e["sig"]:
                        keyed_conflicts.append(f"{pair[0]}/{pair[1]}/{sub}")
                    else:
                        _mark_skip_bucket([first_e], e)
            canonical_primary = list(by_sub.values())
        else:
            by_file = Counter(e["fname"] for e in primary_raw)
            distinct_sigs = {e["sig"] for e in primary_raw}
            if any(cnt > 1 for cnt in by_file.values()) or len(distinct_sigs) > 1:
                ambiguous_pairs.add(pair)
                continue
            first_u = primary_raw[0]
            canonical_has_ret_key[first_u["entry_idx"]] = bool(first_u["has_ret_key"])
            for e in primary_raw[1:]:
                _mark_skip_bucket([first_u], e)
            canonical_primary = [first_u]

        if not secondary_raw:
            continue

        # 异构行键跨格式核对（例如 JSON lineNo 与 CSV 结算单号，或有键与无键并存）：
        # 仅当副组按文件划分与主键组无同文件重叠且签名多重集完全被主键组覆盖时按跨格式去重，
        # 否则 Fail-Closed 整组转待核，严禁双计。
        primary_fnames = {str(e["fname"]) for e in primary_raw}
        primary_sig_counts = Counter(e["sig"] for e in canonical_primary)
        sec_by_file: dict[str, list[dict[str, Any]]] = {}
        for e in secondary_raw:
            sec_by_file.setdefault(str(e["fname"]), []).append(e)
        can_dedup_all = True
        for sec_fname, sec_rows in sec_by_file.items():
            if sec_fname in primary_fnames:
                can_dedup_all = False
                break
            sec_sig_counts = Counter(e["sig"] for e in sec_rows)
            if any(cnt > primary_sig_counts.get(s, 0) for s, cnt in sec_sig_counts.items()):
                can_dedup_all = False
                break
        if can_dedup_all:
            for e in secondary_raw:
                matched_primary = [pe for pe in canonical_primary if pe["sig"] == e["sig"]]
                _mark_skip_bucket(matched_primary, e)
        else:
            ambiguous_pairs.add(pair)

    if keyed_conflicts:
        conflict_desc = ", ".join(sorted(set(keyed_conflicts))[:5])
        msg = f"舟谱销售明细存在重复行键且金额/数量冲突，已阻断入账: {conflict_desc}"
        diagnostics.append(
            {"source": "品牌销售明细-行键冲突", "status": "count_mismatch", "detail": msg}
        )
        return AdapterResult(
            package=None, pre_errors=[msg], warnings=warnings, source_diagnostics=diagnostics
        )

    ambiguous_lines: list[dict[str, Any]] = []
    ambiguous_dates: set[str] = set()
    order_line_seq: dict[str, int] = {}
    confirmed_dates: set[str] = set()
    dates_with_explicit_ret: set[str] = set()
    dates_missing_explicit_ret: set[str] = set()
    pending_return_dates: set[str] = set()
    has_unattributed_pending_return = False
    confirmed_standalone_return_dates: set[str] = set()
    cross_period_adjustments: list[dict[str, Any]] = []
    inline_return_orders: dict[str, tuple[str, Decimal]] = {}
    dedup_skipped = 0
    json_dedup_skipped = 0
    tabular_dedup_skipped = 0
    cross_format_dedup_skipped = 0
    missing_price_or_qty_rows = 0
    missing_price_or_qty_details: list[str] = []
    pure_amount_sales_lines = 0
    footer_verified_blank_qty_lines = 0
    inline_attr_return_lines = 0
    inline_attr_return_amt = Decimal(0)
    malformed_return_rows = 0
    malformed_return_details: list[str] = []
    voided_sales_docs: dict[str, dict[str, Any]] = {}
    control_sales_amt = Decimal(0)
    control_sales_valid = True
    control_return_amt = Decimal(0)

    # 若品牌销售明细官表自身包含「常规退货」等退货业务属性行或 TD/TH/THJS 退货结算单负金额行，
    # 表明该表内置完整已结算销退明细，可将退货/换货退回行拆分入 std_returns/std_return_lines
    # 并认定该文件覆盖全部所含业务日的退货核查。
    files_with_inline_attr_returns: set[str] = set()
    for _e in parsed_sales:
        _sa: Decimal | None = _e["settle_amt_dec"]
        _ba = str(_e.get("business_attr") or "")
        _dn = str(_e.get("doc_no") or "").upper()
        _sn = str(_e.get("settlement_no") or "").upper()
        if (
            str(_e.get("order_status") or "") == "confirmed"
            and (
                "退货" in _ba
                or _dn.startswith(("TD", "TH"))
                or _sn.startswith(("THJS", "TDJS"))
            )
            and not bool(_e["settle_amt_bad"])
            and _sa is not None
            and _sa < Decimal(0)
        ):
            files_with_inline_attr_returns.add(str(_e["fname"]))

    # 第二遍：确定性入湖，整组待核记录绝不因文件或格式差异进入已确认销售
    for entry in parsed_sales:
        entry_idx = int(entry["entry_idx"])
        fname = str(entry["fname"])
        row_idx = int(entry["row_idx"])
        rec = entry["rec"]
        doc_no = str(entry["doc_no"])
        sku = str(entry["sku"])
        raw_line_id = str(entry["raw_line_id"])
        settlement_no = str(entry["settlement_no"])
        bdate = str(entry["bdate"])
        posted_at = str(entry["posted_at"])
        cust_code = str(entry["cust_code"])
        cust_name = str(entry["cust_name"])
        goods_name = str(entry["goods_name"])
        base_cat = str(entry["base_cat"])
        is_pending = bool(entry["is_pending"])
        order_status = str(entry["order_status"])

        if order_status == "voided":
            if doc_no not in voided_sales_docs:
                voided_sales_docs[doc_no] = {
                    "doc_no": doc_no,
                    "business_date": bdate,
                    "posted_at": posted_at,
                    "customer_name": cust_name,
                    **({"customer_code": cust_code} if cust_code else {}),
                    "source_status": str(entry.get("state_text") or ""),
                }
            continue

        if (doc_no, sku) in ambiguous_pairs:
            amb_amt = str(
                rec.get("结算金额")
                or rec.get("financeSalesAmount")
                or rec.get("planAmount")
                or ""
            ).strip()
            amb_item = {
                "file": fname,
                "row_index": row_idx,
                "doc_no": doc_no,
                "sku": sku,
                "business_date": bdate,
                "customer_name": cust_name,
                **({"customer_code": cust_code} if cust_code else {}),
                "settlement_no": settlement_no,
                "amount": amb_amt,
                "reason": (
                    "同单同品在多行或跨格式文件间存在缺行号/结算单号歧义或内容冲突，"
                    "整组待核未计入已确认销售"
                ),
            }
            if doc_no in sales_orders:
                prev_hdr = sales_orders[doc_no]
                if (
                    str(prev_hdr.get("business_date") or "") != bdate
                    or str(prev_hdr.get("customer_name") or "") != cust_name
                    or str(prev_hdr.get("customer_code") or "") != cust_code
                ):
                    header_conflict_rows.append(
                        f"{doc_no}: {prev_hdr.get('business_date')}/{prev_hdr.get('customer_name')}"
                        f" vs {bdate}/{cust_name}"
                    )
                    continue
            ambiguous_lines.append(amb_item)
            if bdate:
                ambiguous_dates.add(bdate)
            add_customer(customers, cust_name, cust_code)
            products.setdefault(
                sku,
                {"sku": sku, "name": goods_name, "base_category": base_cat},
            )
            sales_orders.setdefault(
                doc_no,
                {
                    "doc_no": doc_no,
                    "business_date": bdate,
                    "posted_at": posted_at,
                    "customer_name": cust_name,
                    **({"customer_code": cust_code} if cust_code else {}),
                    "order_status": "pending_confirmation",
                    "header_order_amount": None,
                    "header_amount_source": "同单同品多行/跨格式歧义缺行号，整组待核",
                },
            )
            continue

        if entry_idx in skip_entry_bucket:
            bucket = skip_entry_bucket[entry_idx]
            dedup_skipped += 1
            if bucket == "json":
                json_dedup_skipped += 1
            elif bucket == "tabular":
                tabular_dedup_skipped += 1
            else:
                cross_format_dedup_skipped += 1
            continue

        add_customer(customers, cust_name, cust_code)
        products.setdefault(
            sku,
            {
                "sku": sku,
                "name": goods_name,
                "base_category": base_cat,
            },
        )
        wh_name = str(rec.get("warehouseName") or rec.get("仓库") or "").strip()
        if wh_name:
            warehouses.setdefault(wh_name, make_warehouse_record(wh_name))

        p_plan_qty: Decimal | None = entry["plan_qty_dec"]
        p_plan_qty_bad = bool(entry["plan_qty_bad"])
        p_conf_qty: Decimal | None = entry["confirmed_qty_dec"]
        p_conf_qty_bad = bool(entry["confirmed_qty_bad"])
        p_unit_price: Decimal | None = entry["unit_price_dec"]
        p_unit_price_bad = bool(entry["unit_price_bad"])
        p_settle_amt: Decimal | None = entry["settle_amt_dec"]
        p_settle_amt_bad = bool(entry["settle_amt_bad"])
        p_plan_amt: Decimal | None = entry["plan_amt_dec"]
        b_attr = str(entry.get("business_attr") or "")

        unit_label = str(rec.get("specifications") or rec.get("规格") or "件").lstrip("每") or "件"
        order_line_seq[doc_no] = order_line_seq.get(doc_no, 0) + 1
        if raw_line_id and settlement_no:
            cur_line_no = f"{settlement_no}-{raw_line_id}"
        elif raw_line_id:
            cur_line_no = raw_line_id
        elif settlement_no:
            cur_line_no = f"{settlement_no}-{order_line_seq[doc_no]}"
        else:
            cur_line_no = str(order_line_seq[doc_no])

        # 舟谱《品牌销售明细》内置「常规退货」/「换货退回（TD/THJS）」退单行，
        # 以及带数量的负金额调差行：原生拆入 std_returns/std_return_lines，防负单价锁瀑布。
        doc_no_upper = doc_no.upper()
        settle_no_upper = settlement_no.upper()
        is_return_doc_marker = (
            "退货" in b_attr
            or doc_no_upper.startswith(("TD", "TH"))
            or settle_no_upper.startswith(("THJS", "TDJS"))
        )
        is_inline_credit_adj = (
            order_status == "confirmed"
            and p_conf_qty is not None
            and any(tok in b_attr for tok in _PURE_AMOUNT_ATTR_TOKENS)
            and not p_settle_amt_bad
            and p_settle_amt is not None
            and p_settle_amt < Decimal(0)
        )
        is_inline_attr_return = (
            fname in files_with_inline_attr_returns
            and order_status == "confirmed"
            and is_return_doc_marker
            and not p_settle_amt_bad
            and not p_conf_qty_bad
            and not p_unit_price_bad
            and p_settle_amt is not None
            and p_settle_amt <= Decimal(0)
        )
        if (is_inline_attr_return or is_inline_credit_adj) and p_settle_amt is not None:
            abs_amt = abs(p_settle_amt)
            abs_qty = abs(p_conf_qty) if p_conf_qty is not None else None
            if (
                not is_inline_credit_adj
                and abs_qty is not None
                and abs_qty > Decimal(0)
                and p_unit_price is not None
            ):
                abs_price = abs(p_unit_price)
                price_cents_q = (abs_price * Decimal(100)).quantize(
                    Decimal("1"), rounding=ROUND_HALF_UP
                )
                amt_cents_q = (abs_amt * Decimal(100)).quantize(
                    Decimal("1"), rounding=ROUND_HALF_UP
                )
                if abs_qty * price_cents_q == amt_cents_q:
                    r_trade_unit = unit_label
                    r_trade_qty = _fmt_qty(abs_qty)
                    r_trade_price = _fmt_price_preserve(abs_price)
                else:
                    r_trade_unit = f"结算({unit_label})"
                    r_trade_qty = "1"
                    r_trade_price = _fmt_yuan(abs_amt)
                r_base_qty = _fmt_qty(abs_qty)
                r_rec_qty: str | None = None
                r_kind = "qty_and_amount"
            else:
                r_trade_unit = "项"
                r_trade_qty = "0" if abs_amt == Decimal(0) else "1"
                r_trade_price = "0.00" if abs_amt == Decimal(0) else _fmt_yuan(abs_amt)
                r_base_qty = "0"
                r_rec_qty = "0"
                r_kind = "amount_only"
            ret_doc_no = (
                f"ZP-RET-{doc_no}-{settlement_no}" if settlement_no else f"ZP-RET-{doc_no}"
            )
            q_abs = abs_amt.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if ret_doc_no in returns_hdr:
                prev_ret = returns_hdr[ret_doc_no]
                if (
                    str(prev_ret.get("business_date") or "") != bdate
                    or str(prev_ret.get("customer_name") or "") != cust_name
                    or str(prev_ret.get("customer_code") or "") != cust_code
                ):
                    header_conflict_rows.append(
                        f"{ret_doc_no}: {prev_ret.get('business_date')}/"
                        f"{prev_ret.get('customer_name')} vs {bdate}/{cust_name}"
                    )
                    continue
            returns_hdr.setdefault(
                ret_doc_no,
                {
                    "doc_no": ret_doc_no,
                    "business_date": bdate,
                    "posted_at": posted_at,
                    "customer_name": cust_name,
                    **({"customer_code": cust_code} if cust_code else {}),
                    "return_status": "confirmed",
                },
            )
            if is_inline_attr_return and not is_inline_credit_adj:
                prev_inline_ret_doc, prev_inline_ret_amt = inline_return_orders.get(
                    doc_no, (ret_doc_no, Decimal(0))
                )
                inline_return_orders[doc_no] = (prev_inline_ret_doc, prev_inline_ret_amt + q_abs)
            ret_line_row: dict[str, Any] = {
                "doc_no": ret_doc_no,
                "line_no": cur_line_no,
                "sku": sku,
                "trade_unit": r_trade_unit,
                "trade_qty": r_trade_qty,
                "trade_unit_price": r_trade_price,
                "base_unit": unit_label if r_kind == "qty_and_amount" else "项",
                "base_qty": r_base_qty,
                "received_base_qty": r_rec_qty,
                "refund_kind": r_kind,
            }
            _merge_whitelisted_columns(ret_line_row, rec, _ZHOUPU_EVIDENCE_KEYS)
            return_lines.append(ret_line_row)
            control_return_amt += q_abs
            inline_attr_return_lines += 1
            inline_attr_return_amt += q_abs
            if bdate:
                confirmed_dates.add(bdate)
                dates_with_explicit_ret.add(bdate)
            continue
        if is_return_doc_marker and is_pending:
            ret_doc_no = (
                f"ZP-RET-{doc_no}-{settlement_no}" if settlement_no else f"ZP-RET-{doc_no}"
            )
            returns_hdr.setdefault(
                ret_doc_no,
                {
                    "doc_no": ret_doc_no,
                    "business_date": bdate,
                    "posted_at": posted_at,
                    "customer_name": cust_name,
                    **({"customer_code": cust_code} if cust_code else {}),
                    "return_status": "pending_confirmation",
                },
            )
            extra_raw_docs.append(
                (
                    "zhoupu_pending_return_line",
                    _filter_whitelisted_row(rec, _ZHOUPU_EVIDENCE_KEYS),
                )
            )
            if bdate:
                pending_return_dates.add(bdate)
            continue

        if doc_no not in sales_orders:
            route_val = str(
                rec.get("片区") or rec.get("线路") or rec.get("客户区域") or ""
            ).strip()
            salesman_val = str(
                rec.get("业务员") or rec.get("开单人") or rec.get("专属业务员") or ""
            ).strip()
            creator_val = str(rec.get("制单人") or "").strip()
            sales_orders[doc_no] = {
                "doc_no": doc_no,
                "business_date": bdate,
                "posted_at": posted_at,
                "customer_name": cust_name,
                **({"customer_code": cust_code} if cust_code else {}),
                "order_status": order_status,
                **({"route_name": route_val} if route_val else {}),
                **({"salesman_ref": salesman_val} if salesman_val else {}),
                **({"creator_ref": creator_val} if creator_val else {}),
                "header_order_amount": (
                    _fmt_yuan(p_plan_amt) if (is_pending and p_plan_amt is not None) else None
                ),
                "header_amount_source": "舟谱待财务确认计划额" if is_pending else None,
            }
            _merge_whitelisted_columns(sales_orders[doc_no], rec, _ZHOUPU_EVIDENCE_KEYS)
        else:
            prev_hdr = sales_orders[doc_no]
            prev_status = str(prev_hdr.get("order_status") or "")
            if prev_status != order_status:
                header_conflict_rows.append(
                    f"{doc_no}: 状态 {prev_status} vs {order_status}"
                )
                continue
            if (
                str(prev_hdr.get("business_date") or "") != bdate
                or str(prev_hdr.get("customer_name") or "") != cust_name
                or str(prev_hdr.get("customer_code") or "") != cust_code
            ):
                header_conflict_rows.append(
                    f"{doc_no}: {prev_hdr.get('business_date')}/{prev_hdr.get('customer_name')}"
                    f" vs {bdate}/{cust_name}"
                )
                continue

        if is_pending:
            pend_qty = p_plan_qty if p_plan_qty is not None else p_conf_qty
            if (
                pend_qty is not None
                and not p_plan_qty_bad
                and not p_conf_qty_bad
                and p_unit_price is not None
                and not p_unit_price_bad
            ):
                ordered_qty = p_plan_qty if p_plan_qty is not None else pend_qty
                sol_row: dict[str, Any] = {
                    "doc_no": doc_no,
                    "line_no": cur_line_no,
                    "sku": sku,
                    "trade_unit": unit_label,
                    "trade_qty": _fmt_qty(pend_qty),
                    "trade_unit_price": _fmt_yuan(p_unit_price),
                    "base_unit": unit_label,
                    "base_qty": _fmt_qty(pend_qty),
                    "ordered_base_qty": _fmt_qty(ordered_qty),
                }
                _merge_whitelisted_columns(sol_row, rec, _ZHOUPU_EVIDENCE_KEYS)
                sales_order_lines.append(sol_row)
            else:
                # 待财务确认单缺单价或计划数量时保留原始待核证据，绝不捏造 0.00 商品行
                extra_raw_docs.append(
                    (
                        "zhoupu_pending_sales_line",
                        _filter_whitelisted_row(rec, _ZHOUPU_EVIDENCE_KEYS),
                    )
                )
        else:
            is_gift_line = (
                any(tok in b_attr for tok in ("赠品", "搭赠", "赠送"))
                and p_settle_amt is not None
                and p_settle_amt == Decimal(0)
            )
            explicit_pure_amount_marker = (
                p_unit_price is None
                or p_unit_price == Decimal(0)
                or is_gift_line
                or any(tok in b_attr for tok in _PURE_AMOUNT_ATTR_TOKENS)
            )
            is_pure_amount_line = (
                not p_conf_qty_bad
                and not p_unit_price_bad
                and not p_settle_amt_bad
                and p_settle_amt is not None
                and p_conf_qty is None
                and (explicit_pure_amount_marker or fname in footer_verified_sales_files)
            )
            if is_pure_amount_line and p_settle_amt is not None:
                pure_amount_sales_lines += 1
                if not explicit_pure_amount_marker:
                    footer_verified_blank_qty_lines += 1
                if p_settle_amt == Decimal(0):
                    pa_qty = "0"
                    pa_price = "0.00"
                else:
                    pa_qty = "1"
                    pa_price = _fmt_yuan(p_settle_amt)
                sol_row = {
                    "doc_no": doc_no,
                    "line_no": cur_line_no,
                    "sku": sku,
                    "trade_unit": "项",
                    "trade_qty": pa_qty,
                    "trade_unit_price": pa_price,
                    "base_unit": "项",
                    "base_qty": "0",
                    "ordered_base_qty": "0",
                    **({"is_free_gift": True} if is_gift_line else {}),
                }
                _merge_whitelisted_columns(sol_row, rec, _ZHOUPU_EVIDENCE_KEYS)
                sales_order_lines.append(sol_row)
                control_sales_amt += p_settle_amt.quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
            else:
                qty_missing_or_bad = p_conf_qty is None or p_conf_qty_bad
                price_missing_or_bad = p_unit_price is None or p_unit_price_bad or (
                    p_unit_price is None and p_settle_amt_bad
                )
                if qty_missing_or_bad or price_missing_or_bad:
                    missing_price_or_qty_rows += 1
                    missing_price_or_qty_details.append(f"{doc_no}/{sku}")
                    control_sales_valid = False
                    ordered_qty_val = (
                        _fmt_qty(p_plan_qty)
                        if p_plan_qty is not None
                        else (_fmt_qty(p_conf_qty) if p_conf_qty is not None else None)
                    )
                    sol_row = {
                        "doc_no": doc_no,
                        "line_no": cur_line_no,
                        "sku": sku,
                        "trade_unit": unit_label,
                        "trade_qty": _fmt_qty(p_conf_qty) if p_conf_qty is not None else None,
                        "trade_unit_price": (
                            _fmt_price_preserve(p_unit_price)
                            if p_unit_price is not None
                            else None
                        ),
                        "base_unit": unit_label,
                        "base_qty": _fmt_qty(p_conf_qty) if p_conf_qty is not None else None,
                        "ordered_base_qty": ordered_qty_val,
                    }
                    _merge_whitelisted_columns(sol_row, rec, _ZHOUPU_EVIDENCE_KEYS)
                    sales_order_lines.append(sol_row)
                elif p_conf_qty is not None and p_unit_price is not None:
                    if not is_pending and bdate and not is_gift_line and p_conf_qty > Decimal(0):
                        confirmed_sales_lines_by_date[bdate] = (
                            confirmed_sales_lines_by_date.get(bdate, 0) + 1
                        )
                    ordered_qty = p_plan_qty if p_plan_qty is not None else p_conf_qty
                    # 校验 trade_qty * round(unit_price_cents) 是否与权威结算金额一致；
                    # 若有行级折扣/0量调差/小数单价分差，按权威结算金额入账并保留物理 base_qty。
                    price_cents_q = (p_unit_price * Decimal(100)).quantize(
                        Decimal("1"), rounding=ROUND_HALF_UP
                    )
                    sql_amt_cents = p_conf_qty * price_cents_q
                    settle_amt_cents = (
                        (p_settle_amt * Decimal(100)).quantize(
                            Decimal("1"), rounding=ROUND_HALF_UP
                        )
                        if p_settle_amt is not None
                        else None
                    )
                    exact_line_cents = (p_conf_qty * p_unit_price * Decimal(100)).quantize(
                        Decimal("1"), rounding=ROUND_HALF_UP
                    )
                    if (
                        p_settle_amt is not None
                        and settle_amt_cents is not None
                        and not is_gift_line
                        and sql_amt_cents != settle_amt_cents
                    ):
                        eff_trade_unit = "项" if p_conf_qty == Decimal(0) else f"结算({unit_label})"
                        eff_trade_qty = "1"
                        eff_trade_price = _fmt_yuan(p_settle_amt)
                    elif (
                        p_settle_amt is None
                        and not is_gift_line
                        and sql_amt_cents != exact_line_cents
                    ):
                        eff_trade_unit = (
                            "项" if p_conf_qty == Decimal(0) else f"结算({unit_label})"
                        )
                        eff_trade_qty = "1"
                        eff_trade_price = _fmt_yuan(
                            (p_conf_qty * p_unit_price).quantize(
                                Decimal("0.01"), rounding=ROUND_HALF_UP
                            )
                        )
                    else:
                        eff_trade_unit = unit_label
                        eff_trade_qty = _fmt_qty(p_conf_qty)
                        eff_trade_price = _fmt_price_preserve(p_unit_price)
                    matched_unit_cost_str: str | None = None
                    matched_cost_amt_str: str | None = None
                    if (
                        p_conf_qty > Decimal(0)
                        and settlement_no
                        and (settle_cost_exact or settle_cost_doc_prod)
                    ):
                        eff_amt_cents = int(
                            settle_amt_cents
                            if settle_amt_cents is not None
                            else sql_amt_cents.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
                        )
                        exact_bucket = settle_cost_exact.get(
                            (settlement_no, goods_name, eff_amt_cents)
                        )
                        matched_cost_dec: Decimal | None = None
                        if exact_bucket:
                            matched_cost_dec = exact_bucket.pop(0)
                        else:
                            dp_bucket = settle_cost_doc_prod.get((settlement_no, goods_name))
                            if dp_bucket:
                                matched_cost_dec = dp_bucket.pop(0)
                        if matched_cost_dec is not None and matched_cost_dec >= Decimal(0):
                            matched_unit_cost_str = _fmt_price_preserve(
                                (matched_cost_dec / p_conf_qty).quantize(
                                    Decimal("0.00000001"), rounding=ROUND_HALF_UP
                                )
                            )
                            matched_cost_amt_str = _fmt_yuan(matched_cost_dec)
                            sales_cost_matched_lines += 1
                            if (
                                not is_pending
                                and bdate
                                and not is_gift_line
                                and p_conf_qty > Decimal(0)
                            ):
                                cost_matched_lines_by_date[bdate] = (
                                    cost_matched_lines_by_date.get(bdate, 0) + 1
                                )
                    sol_row = {
                        "doc_no": doc_no,
                        "line_no": cur_line_no,
                        "sku": sku,
                        "trade_unit": eff_trade_unit,
                        "trade_qty": eff_trade_qty,
                        "trade_unit_price": eff_trade_price,
                        "base_unit": unit_label,
                        "base_qty": _fmt_qty(p_conf_qty),
                        "ordered_base_qty": _fmt_qty(ordered_qty),
                        **({"unit_cost": matched_unit_cost_str} if matched_unit_cost_str else {}),
                        **({"cost_amount": matched_cost_amt_str} if matched_cost_amt_str else {}),
                        **({"is_free_gift": True} if is_gift_line else {}),
                    }
                    _merge_whitelisted_columns(sol_row, rec, _ZHOUPU_EVIDENCE_KEYS)
                    sales_order_lines.append(sol_row)
                    raw_line_amt = (
                        p_settle_amt if p_settle_amt is not None else (p_conf_qty * p_unit_price)
                    )
                    control_sales_amt += raw_line_amt.quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP
                    )
                else:
                    missing_price_or_qty_rows += 1
                    missing_price_or_qty_details.append(f"{doc_no}/{sku}")
                    control_sales_valid = False

        if not is_pending and bdate:
            confirmed_dates.add(bdate)

        has_ret_key = bool(canonical_has_ret_key.get(entry_idx, entry["has_ret_key"]))
        if not is_pending and bdate:
            if has_ret_key or fname in files_with_inline_attr_returns:
                dates_with_explicit_ret.add(bdate)
            else:
                dates_missing_explicit_ret.add(bdate)

        if has_ret_key:
            p_ret_qty: Decimal | None = entry["ret_qty_dec"]
            p_ret_qty_bad = bool(entry["ret_qty_bad"])
            p_ret_amt: Decimal | None = entry["ret_amt_dec"]
            p_ret_amt_bad = bool(entry["ret_amt_bad"])
            if p_ret_qty_bad or p_ret_amt_bad:
                malformed_return_rows += 1
                malformed_return_details.append(f"{doc_no}/{sku}")
                continue
            ret_qty = p_ret_qty or Decimal(0)
            ret_amt = p_ret_amt or Decimal(0)
            if ret_qty > 0 or ret_amt > 0:
                if ret_qty > 0:
                    ret_unit_price = ret_amt / ret_qty
                    ret_trade_qty = _fmt_qty(ret_qty)
                    ret_base_qty = _fmt_qty(ret_qty)
                    rec_base_qty: str | None = None
                    ret_kind = "qty_and_amount"
                else:
                    ret_unit_price = ret_amt
                    ret_trade_qty = "1"
                    ret_base_qty = "0"
                    rec_base_qty = "0"
                    ret_kind = "amount_only"
                control_return_amt += ret_amt
                ret_doc_no = f"RET-{doc_no}"
                if ret_doc_no in returns_hdr:
                    prev_ret = returns_hdr[ret_doc_no]
                    if (
                        str(prev_ret.get("business_date") or "") != bdate
                        or str(prev_ret.get("customer_name") or "") != cust_name
                        or str(prev_ret.get("customer_code") or "") != cust_code
                    ):
                        header_conflict_rows.append(
                            f"{ret_doc_no}: {prev_ret.get('business_date')}/"
                            f"{prev_ret.get('customer_name')} vs {bdate}/{cust_name}"
                        )
                        continue
                prev_ret_doc, prev_ret_amt = inline_return_orders.get(
                    doc_no, (ret_doc_no, Decimal(0))
                )
                inline_return_orders[doc_no] = (prev_ret_doc, prev_ret_amt + ret_amt)
                returns_hdr.setdefault(
                    ret_doc_no,
                    {
                        "doc_no": ret_doc_no,
                        "business_date": bdate,
                        "posted_at": posted_at,
                        "customer_name": cust_name,
                        **({"customer_code": cust_code} if cust_code else {}),
                        "return_status": "confirmed",
                    },
                )
                ret_line: dict[str, Any] = {
                    "doc_no": ret_doc_no,
                    "line_no": cur_line_no,
                    "sku": sku,
                    "order_doc_no": doc_no,
                    "order_line_no": cur_line_no,
                    "trade_unit": unit_label,
                    "trade_qty": ret_trade_qty,
                    "trade_unit_price": _fmt_yuan(ret_unit_price),
                    "base_unit": unit_label,
                    "base_qty": ret_base_qty,
                    "received_base_qty": rec_base_qty,
                    "refund_kind": ret_kind,
                }
                return_lines.append(ret_line)

    if header_conflict_rows:
        raise ValueError(
            f"舟谱销售明细存在同单号跨门店/跨营业日/状态单头冲突"
            f"（{', '.join(header_conflict_rows[:5])}），已整批拒收，请核对原单号"
        )

    for _vdoc, _vinfo in voided_sales_docs.items():
        extra_raw_docs.append(
            (
                "sales_cancelled",
                {
                    "doc_no": _vdoc,
                    "business_date": _vinfo["business_date"],
                    "posted_at": _vinfo["posted_at"],
                    "customer_name": _vinfo["customer_name"],
                    "customer_code": _vinfo.get("customer_code"),
                    "source_system": manifest.system_code,
                    "source_status": _vinfo["source_status"] or "voided",
                },
            )
        )
        extra_raw_docs.append(
            (
                "zhoupu_voided_sales",
                {
                    "doc_no": _vdoc,
                    "business_date": _vinfo["business_date"],
                    "posted_at": _vinfo["posted_at"],
                    "customer_name": _vinfo["customer_name"],
                    "customer_code": _vinfo.get("customer_code"),
                    "order_status": "voided",
                    "source_status": _vinfo["source_status"] or "voided",
                },
            )
        )

    if inline_attr_return_lines > 0:
        diagnostics.append(
            {
                "source": "品牌销售明细-内置退货行",
                "status": "ok",
                "detail": (
                    f"识别并拆分 {inline_attr_return_lines} 条内置退货明细行"
                    f"（合计 {_fmt_yuan(inline_attr_return_amt)} 元）至标准退货单"
                ),
            }
        )
    if voided_sales_docs:
        diagnostics.append(
            {
                "source": "品牌销售明细-作废/取消单",
                "status": "ok",
                "detail": (
                    f"识别 {len(voided_sales_docs)} 张作废/取消销售单，"
                    "已退出成交口径并留存作废证据"
                ),
            }
        )

    if footer_verified_blank_qty_lines > 0:
        blank_qty_note = (
            f"品牌销售明细中 {footer_verified_blank_qty_lines} 行"
            "在官表尾行金额精确核平前提下缺少结算数量，"
            "已按纯金额行（base_qty=0）保真入账，严禁反推虚构数量，建议核实原系统商品计量单位"
        )
        warnings.append(blank_qty_note)
        diagnostics.append(
            {
                "source": "品牌销售明细-缺数量纯金额行说明",
                "status": "ok",
                "detail": blank_qty_note,
            }
        )

    # 顺序无关落盘待核同单同品行（明细原行仅落本地 raw_documents，诊断报告严禁携带客户明细原行）
    if ambiguous_lines:
        sorted_amb = sorted(
            ambiguous_lines,
            key=lambda x: (str(x["doc_no"]), str(x["sku"]), str(x["amount"]), str(x["file"])),
        )
        for amb_item in sorted_amb:
            extra_raw_docs.append(("zhoupu_ambiguous_sales_line", amb_item))
        diagnostics.append(
            {
                "source": "品牌销售明细-待核重复行",
                "status": "ambiguous_rows",
                "detail": (
                    f"发现 {len(sorted_amb)} 条同单同 SKU 缺行号/结算单号或跨格式歧义记录，"
                    "已整组挂起待核（未计入已确认销售；明细已脱敏留存本地库 raw_documents）"
                ),
                "ambiguous_row_count": len(sorted_amb),
            }
        )

    page_dedup_count = json_dedup_skipped if sales_json_files else tabular_dedup_skipped
    tabular_record_cnt = tabular_raw_sales_count if sales_tab_files else None
    total_sales_dedup = json_dedup_skipped + tabular_dedup_skipped + cross_format_dedup_skipped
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
    sales_page_info = extract_page_info_from_files(
        [*sales_json_files, *sales_tab_files],
        sales_json_payloads,
        deduped_count=total_sales_dedup,
        tabular_record_count=tabular_record_cnt,
        declared_total_count=declared_total_cnt,
        declared_total_pages=declared_total_pgs,
        pagination_grain="sales_order_line",
    )
    missing_sales_pages: list[int] = list(sales_page_info["missing_pages"])
    page_count_reconciled = str(sales_page_info.get("page_count_reconciled") or "unavailable")
    pagination_note = sales_page_info.get("pagination_note")
    excess_sales_rows = int(sales_page_info.get("excess_record_count") or 0)
    unparseable_pg = list(sales_page_info.get("unparseable_pagination_fields") or [])
    if excess_sales_rows > 0 or page_count_reconciled == "excess":
        msg = (
            f"品牌销售明细条数超额阻断："
            f"{pagination_note or f'超出声明总数 {excess_sales_rows} 条'}"
        )
        warnings.append(msg)
        diagnostics.append(
            {"source": "品牌销售明细-分页完整性", "status": "count_mismatch", "detail": msg}
        )
    elif missing_sales_pages:
        msg = (
            f"品牌销售明细导出页不连续：已读取页 {sales_page_info['pages_detected']}，"
            f"缺第 {', '.join(str(p) for p in missing_sales_pages)} 页，数据完整性待核"
        )
        warnings.append(msg)
        diagnostics.append(
            {"source": "品牌销售明细-分页完整性", "status": "incomplete_coverage", "detail": msg}
        )
    elif page_count_reconciled == "missing" or unparseable_pg:
        msg = (
            f"品牌销售明细{pagination_note or '声明总条数与去重后实读行数不一致'}，数据完整性待核"
        )
        warnings.append(msg)
        diagnostics.append(
            {"source": "品牌销售明细-分页完整性", "status": "incomplete_coverage", "detail": msg}
        )

    standalone_return_dedup_skipped = 0
    inline_standalone_return_dedup_skipped = 0
    unlinked_standalone_returns = 0
    dup_return_conflicts: list[str] = []
    inline_return_conflicts: list[str] = []
    standalone_return_ranges: list[tuple[str, str]] = []
    voided_standalone_return_dates: set[str] = set()
    has_unverified_return_scope = False
    standalone_return_clean = False
    if has_standalone_returns:
        raw_ret_entries: list[tuple[dict[str, Any], str | None]] = []
        return_json_payloads: dict[str, dict[str, Any]] = {}
        tabular_raw_ret_count = 0
        for jf in return_json_files:
            rdata, rerr = load_json_dict(jf, file_role="舟谱访销退单")
            if rerr or rdata is None:
                err_msg = rerr or f"舟谱访销退单 {jf.name} JSON 解析失败"
                diagnostics.append(
                    {"source": f"访销退单({jf.name})", "status": "error", "detail": err_msg}
                )
                return AdapterResult(
                    package=None, pre_errors=[err_msg], source_diagnostics=diagnostics
                )
            raw_rrecs = rdata.get("records")
            if raw_rrecs is not None and not isinstance(raw_rrecs, list):
                err_msg = f"舟谱访销退单 {jf.name} records 字段必须为数组"
                diagnostics.append(
                    {"source": f"访销退单({jf.name})", "status": "error", "detail": err_msg}
                )
                return AdapterResult(
                    package=None, pre_errors=[err_msg], source_diagnostics=diagnostics
                )
            return_json_payloads[jf.name] = rdata
            rrecs = [dict(r) for r in (raw_rrecs or []) if isinstance(r, dict)]
            files_read_meta.append(
                {
                    "file": jf.name,
                    "sheet_name": None,
                    "headers": sorted({k for r in rrecs[:10] for k in r}),
                    "grain": "return_header",
                    "key_columns": ["单据编号", "状态", "已结款"],
                    "raw_row_count": len(rrecs),
                    "status": "ok" if rrecs else "zero_rows_filtered",
                }
            )
            raw_ret_entries.extend((r, None) for r in rrecs)
        for tf in return_tab_files:
            res = load_tabular_with_meta(
                tf, expected_header_sets=_RETURN_HEADER_SETS, file_role="舟谱访销退单"
            )
            files_read_meta.append(
                _file_entry_meta(
                    res,
                    grain="return_header",
                    key_columns=["单据编号", "状态", "已结款"],
                )
            )
            if res.blocking_error:
                diagnostics.append(
                    {
                        "source": f"访销退单({tf.name})",
                        "status": res.status,
                        "detail": res.blocking_error,
                    }
                )
                return AdapterResult(
                    package=None,
                    pre_errors=[res.blocking_error],
                    source_diagnostics=diagnostics,
                )
            _record_empty_tail_notice(
                res, role="访销退单", warnings=warnings, diagnostics=diagnostics
            )
            tabular_raw_ret_count += len(res.records)
            file_ranges, file_date_col, reject_reason = _inspect_return_preamble(
                res.preamble_rows, res.headers
            )
            if not reject_reason:
                reject_reason = _check_return_footer_totals(res)
            if not reject_reason and file_ranges and file_date_col:
                r_start, r_end = file_ranges[0]
                for rec in res.records:
                    dn_chk, _ = _pick_zp(rec, ("单据编号", "doc_no"))
                    if not dn_chk:
                        continue
                    dt_raw, _ = _pick_zp(rec, (file_date_col,))
                    dt_iso = _safe_norm_date(dt_raw, f"访销退单.{file_date_col}", warnings)
                    if dt_iso and (dt_iso < r_start or dt_iso > r_end):
                        reject_reason = (
                            f"退单 {dn_chk} 的 {file_date_col}({dt_iso}) 超出表头声明区间"
                            f"({r_start}..{r_end})，表头与明细口径不一致"
                        )
                        break
            if reject_reason:
                has_unverified_return_scope = True
                warnings.append(f"访销退单({tf.name}): {reject_reason}")
                diagnostics.append(
                    {
                        "source": f"访销退单({tf.name})-筛选核验",
                        "status": "incomplete_coverage",
                        "detail": reject_reason,
                    }
                )
            else:
                standalone_return_ranges.extend(file_ranges)
            raw_ret_entries.extend((r, file_date_col) for r in res.records)

        seen_standalone_returns: dict[str, tuple[str, str, str | None, str, str | None]] = {}
        confirmed_hdr_returns = 0

        def _lookup_inline_return(
            return_doc_no: str, orig_order_no: str
        ) -> tuple[Decimal | None, str | None]:
            # 优先精确匹配退单自身编号（如 TH-001/TD-001）或剥离 RET-/ZP-RET- 前缀后的单号，
            # 其次才回退到原订单号，避免同原订单下其他独立退单误挂。
            doc_candidates: list[str] = []
            if return_doc_no:
                doc_candidates.append(return_doc_no)
            if return_doc_no.startswith("RET-"):
                doc_candidates.append(return_doc_no[4:])
            elif return_doc_no.startswith("ZP-RET-"):
                rest = return_doc_no[len("ZP-RET-") :]
                doc_candidates.append(rest)
                for key_in in inline_return_orders:
                    if rest == key_in or rest.startswith(key_in + "-"):
                        doc_candidates.append(key_in)
            for cand in sorted(set(doc_candidates), key=len, reverse=True):
                if cand in inline_return_orders:
                    return inline_return_orders[cand][1], cand
            if orig_order_no and orig_order_no in inline_return_orders:
                return inline_return_orders[orig_order_no][1], orig_order_no
            return None, None

        inline_matched_groups: dict[str, list[tuple[str, str, Decimal | None, str, str]]] = {}
        pending_hdr_returns = 0
        voided_hdr_returns = 0
        for rrec, row_date_col in raw_ret_entries:
            dn, _ = _pick_zp(rrec, ("单据编号", "doc_no"))
            if not dn:
                continue
            if row_date_col:
                bdate_raw, _ = _pick_zp(rrec, (row_date_col,))
            else:
                bdate_raw, _ = _pick_zp(
                    rrec, ("审核时间", "单据时间", "单据日期", "业务日期", "business_date")
                )
            bdate = _safe_norm_date(bdate_raw, "访销退单日期", warnings)
            if not bdate and bdate_raw:
                msg = f"访销退单 {dn} 日期格式无法识别: {bdate_raw!r}"
                diagnostics.append(
                    {"source": "访销退单-日期异常", "status": "error", "detail": msg}
                )
                return AdapterResult(
                    package=None,
                    pre_errors=[msg],
                    warnings=warnings,
                    source_diagnostics=diagnostics,
                )
            orig_date_raw, _ = _pick_zp(rrec, ("原订单日期", "关联销售日期", "orig_order_date"))
            orig_order_no, _ = _pick_zp(
                rrec, ("原订单号", "关联订单号", "来源订单号", "orderId", "order_doc_no")
            )
            cname, _ = _pick_zp(rrec, ("客户", "客户名称", "customer_name"))
            return_code, _ = _pick_zp(
                rrec, ("客户唯一序号", "客户编码", "customer_code", "consumerId")
            )
            return_code = re.sub(r"^(\d+)\.0+$", r"\1", return_code)
            status_text, _ = _pick_zp(rrec, ("状态", "单据状态", "审核状态", "结款状态"))
            settled_str, settled_col = _pick_zp(rrec, ("已结款", "实退金额", "退货金额"))
            inbound_str, inbound_col = _pick_zp(rrec, ("入库金额", "签收金额", "订单金额"))
            unsettled_str, _ = _pick_zp(rrec, ("未结款",))

            settled_dec, settled_bad = parse_optional_decimal(
                settled_str if settled_str != "" else None
            )
            inbound_dec, inbound_bad = parse_optional_decimal(
                inbound_str if inbound_str != "" else None
            )
            unsettled_dec, unsettled_bad = parse_optional_decimal(
                unsettled_str if unsettled_str != "" else None
            )
            unsettled_eff = (
                Decimal(0) if (unsettled_str == "" and not unsettled_bad) else unsettled_dec
            )

            # 已作废/已取消/已驳回且无实退、无入库、无未结款的退单按作废留痕，不污染当期净销售
            if (
                status_text in _VOIDED_RETURN_STATUSES
                and not settled_bad
                and not inbound_bad
                and not unsettled_bad
                and (settled_dec is None or settled_dec == Decimal(0))
                and (inbound_dec is None or inbound_dec == Decimal(0))
                and (unsettled_eff is None or unsettled_eff == Decimal(0))
            ):
                voided_hdr_returns += 1
                if bdate:
                    voided_standalone_return_dates.add(bdate)
                extra_raw_docs.append(
                    (
                        "zhoupu_voided_return",
                        _filter_whitelisted_row(rrec, _ZHOUPU_EVIDENCE_KEYS),
                    )
                )
                continue

            is_confirmed_status = status_text in {"已结款", "已完成", "已审核", "已入库"}
            is_pending_status = status_text in {
                "待审核",
                "未审核",
                "待结款",
                "草稿",
                "待确认",
                "异常",
            }
            amt_dec = settled_dec if settled_dec is not None else inbound_dec
            amt_bad = settled_bad or (settled_dec is None and inbound_bad)
            amt_col = settled_col or inbound_col
            if (
                is_confirmed_status
                and not is_pending_status
                and not amt_bad
                and not unsettled_bad
                and amt_dec is not None
                and unsettled_eff == Decimal(0)
                and bdate
            ):
                ret_status = "confirmed"
            else:
                ret_status = "pending"

            ret_sig = (
                bdate,
                cname,
                _norm_dec_sig(amt_dec, money=True),
                ret_status,
                _norm_dec_sig(unsettled_eff, money=True),
            )
            if dn in seen_standalone_returns:
                if seen_standalone_returns[dn] != ret_sig:
                    dup_return_conflicts.append(dn)
                else:
                    standalone_return_dedup_skipped += 1
                continue
            seen_standalone_returns[dn] = ret_sig

            # 防线：检测独立退单与销售行内嵌退货（RET-/ZP-RET-{order_no}）的重叠，杜绝双重计数；
            # 按匹配键分组汇总独立退单总额后再核对，防止同原订单第二笔独立退单被静默吞掉。
            inline_hit_amt, inline_matched_order = _lookup_inline_return(dn, orig_order_no)

            if inline_hit_amt is not None and inline_matched_order is not None:
                inline_matched_groups.setdefault(inline_matched_order, []).append(
                    (dn, orig_order_no, amt_dec, ret_status, bdate)
                )
                continue

            # Fail-Closed 防线：包内同时存在销售行内嵌退货时，缺少原订单号关联的独立退单
            # 无法排除与行内退货重叠，一律降级为待核而不直接计入已确认退货。
            if inline_return_orders and ret_status == "confirmed" and not orig_order_no:
                ret_status = "pending"
                unlinked_standalone_returns += 1
                warnings.append(
                    f"访销退单 {dn} 缺少关联原订单号且同包存在销售行内嵌退货，"
                    "为防止双重计退已降级为待核"
                )

            orig_date_norm = _safe_norm_date(orig_date_raw, "访销退单原订单日期")
            if orig_date_norm and bdate and orig_date_norm[:7] != bdate[:7]:
                cross_period_adjustments.append(
                    {
                        "doc_no": dn,
                        "return_date": bdate,
                        "orig_order_date": orig_date_norm,
                        "note": "退货审核日与原订单业务日跨期",
                    }
                )

            if ret_status == "confirmed" and amt_dec is not None:
                confirmed_hdr_returns += 1
                confirmed_standalone_return_dates.add(bdate)
                control_return_amt += amt_dec
            else:
                pending_hdr_returns += 1
                if bdate:
                    pending_return_dates.add(bdate)
                else:
                    has_unattributed_pending_return = True

            if cname:
                add_customer(customers, cname, return_code)
            if dn and bdate and cname:
                returns_hdr[dn] = {
                    "doc_no": dn,
                    "business_date": bdate,
                    "customer_name": cname,
                    **({"customer_code": return_code} if return_code else {}),
                    "header_return_amount": _fmt_yuan(amt_dec) if amt_dec is not None else None,
                    "header_amount_source": (
                        f"访销退单单头（{status_text or '状态未知'}·{amt_col or '无金额列'}）"
                    ),
                    "return_status": ret_status,
                }
            else:
                extra_raw_docs.append(
                    (
                        "zhoupu_pending_return",
                        _filter_whitelisted_row(rrec, _ZHOUPU_EVIDENCE_KEYS),
                    )
                )

        for matched_key, grp in inline_matched_groups.items():
            inline_amt = inline_return_orders[matched_key][1]
            if all(st == "confirmed" and amt is not None for _d, _o, amt, st, _bd in grp):
                grp_total = sum(
                    (amt for _d, _o, amt, _st, _bd in grp if amt is not None), Decimal(0)
                )
                if _norm_dec_sig(grp_total, money=True) == _norm_dec_sig(inline_amt, money=True):
                    inline_standalone_return_dedup_skipped += len(grp)
                    for _d, _o, _amt, _st, bd in grp:
                        if bd:
                            confirmed_standalone_return_dates.add(bd)
                    continue
                doc_list = ",".join(d for d, _o, _a, _st, _bd in grp)
                inline_return_conflicts.append(
                    f"{doc_list}(关联订单 {matched_key}"
                    f" 行内退货 {_fmt_yuan(inline_amt)}"
                    f" vs 独立退单合计 {_fmt_yuan(grp_total)})"
                )
            else:
                doc_list = ",".join(d for d, _o, _a, _st, _bd in grp)
                inline_return_conflicts.append(
                    f"{doc_list}(关联订单 {matched_key}"
                    f" 行内退货 {_fmt_yuan(inline_amt)} vs 独立退单待核/金额缺失)"
                )

        if dup_return_conflicts:
            conflict_desc = ", ".join(sorted(set(dup_return_conflicts))[:5])
            msg = f"舟谱访销退单单号重复且内容冲突，已阻断入账: {conflict_desc}"
            diagnostics.append(
                {"source": "访销退单-重复冲突", "status": "count_mismatch", "detail": msg}
            )
            return AdapterResult(
                package=None, pre_errors=[msg], warnings=warnings, source_diagnostics=diagnostics
            )
        if inline_return_conflicts:
            conflict_desc = "; ".join(inline_return_conflicts[:5])
            msg = f"舟谱访销退单与销售明细行内退货金额或状态冲突，已阻断入账: {conflict_desc}"
            diagnostics.append(
                {"source": "访销退单-行内重叠冲突", "status": "count_mismatch", "detail": msg}
            )
            return AdapterResult(
                package=None, pre_errors=[msg], warnings=warnings, source_diagnostics=diagnostics
            )

        ret_page_info = extract_page_info_from_files(
            [*return_json_files, *return_tab_files],
            return_json_payloads,
            deduped_count=standalone_return_dedup_skipped,
            tabular_record_count=tabular_raw_ret_count if return_tab_files else None,
            pagination_grain="return_header",
        )
        ret_missing_pages: list[int] = list(ret_page_info["missing_pages"])
        ret_pg_state = str(ret_page_info.get("page_count_reconciled") or "unavailable")
        ret_unparseable_pg = list(ret_page_info.get("unparseable_total_fields") or [])
        if ret_missing_pages or ret_pg_state in ("missing", "excess") or ret_unparseable_pg:
            has_unverified_return_scope = True
            ret_pg_msg = (
                f"访销退单分页完整性异常（缺页={ret_missing_pages}，"
                f"状态={ret_pg_state}），已拒认退单全量覆盖"
            )
            warnings.append(ret_pg_msg)
            diagnostics.append(
                {
                    "source": "访销退单-分页完整性",
                    "status": "incomplete_coverage",
                    "detail": ret_pg_msg,
                }
            )

        ret_diag_status = (
            "incomplete_coverage"
            if has_unverified_return_scope
            else ("partial_grain" if pending_hdr_returns else "ok")
        )
        dedup_ret_note = (
            f"，去重 {standalone_return_dedup_skipped} 条"
            if standalone_return_dedup_skipped
            else ""
        )
        inline_dedup_note = (
            f"，与行内退货重叠去重 {inline_standalone_return_dedup_skipped} 条"
            if inline_standalone_return_dedup_skipped
            else ""
        )
        if (
            pending_hdr_returns == 0
            and not has_unattributed_pending_return
            and malformed_return_rows == 0
            and not has_unverified_return_scope
            and (confirmed_hdr_returns > 0 or voided_hdr_returns > 0 or standalone_return_ranges)
        ):
            standalone_return_clean = True
        voided_ret_note = f"，作废/取消留痕 {voided_hdr_returns} 张" if voided_hdr_returns else ""
        diagnostics.append(
            {
                "source": "访销退单",
                "status": ret_diag_status,
                "detail": (
                    f"读取 {len(raw_ret_entries)} 条退单"
                    f"（已确认单头退货 {confirmed_hdr_returns} 张，"
                    f"待核 {pending_hdr_returns} 张"
                    f"{voided_ret_note}{dedup_ret_note}{inline_dedup_note}）"
                ),
            }
        )

    unwh_stock_cnt = 0
    multiunit_pending_stock_cnt = 0
    missing_avail_cnt = 0
    zero_avail_cnt = 0
    missing_phys_stock_cnt = 0
    missing_phys_stock_details: list[str] = []
    malformed_stock_rows = 0
    stock_incomplete = False
    for jf in stock_json_files:
        sdata, serr = load_json_dict(jf, file_role="舟谱库存查询")
        if serr or sdata is None:
            err_msg = serr or f"舟谱库存查询 {jf.name} JSON 解析失败"
            diagnostics.append(
                {"source": f"库存查询({jf.name})", "status": "error", "detail": err_msg}
            )
            return AdapterResult(
                package=None, pre_errors=[err_msg], source_diagnostics=diagnostics
            )
        raw_cap = sdata.get("capturedAt")
        snap_date = _safe_norm_date(raw_cap, "库存capturedAt")
        if raw_cap not in (None, "") and not snap_date:
            warnings.append(
                f"库存查询({jf.name}) capturedAt={raw_cap!r} 日期格式无效，已回退文件名/修改时间"
            )
        json_mtime_fallback = False
        if not snap_date:
            snap_date = _extract_date_from_filename(jf) or ""
        if not snap_date:
            snap_date = datetime.fromtimestamp(
                jf.stat().st_mtime, tz=_SHANGHAI_TZ
            ).date().isoformat()
            json_mtime_fallback = True
            warnings.append(
                f"库存查询({jf.name}) 缺少显式快照日期且文件名无日期，"
                f"已使用文件修改时间 {snap_date}（Asia/Shanghai）兜底（不覆盖已有同键快照）"
            )
        raw_srecs = sdata.get("records")
        if raw_srecs is not None and not isinstance(raw_srecs, list):
            err_msg = f"舟谱库存查询 {jf.name} records 字段必须为数组"
            diagnostics.append(
                {"source": f"库存查询({jf.name})", "status": "error", "detail": err_msg}
            )
            return AdapterResult(
                package=None, pre_errors=[err_msg], source_diagnostics=diagnostics
            )
        srecs = [dict(r) for r in (raw_srecs or []) if isinstance(r, dict)]
        if len(srecs) != len(raw_srecs or []):
            stock_incomplete = True
        files_read_meta.append(
            {
                "file": jf.name,
                "sheet_name": None,
                "headers": sorted({k for r in srecs[:10] for k in r}),
                "grain": "inventory_snapshot",
                "key_columns": [
                    "goodsId",
                    "warehouseName",
                    "physicalQuantity",
                    "availableQuantity",
                ],
                "raw_row_count": len(srecs),
                "status": "ok" if srecs else "zero_rows_filtered",
            }
        )
        for srec in srecs:
            sku = str(srec.get("goodsId") or srec.get("商品编码") or "").strip()
            wh_name = str(srec.get("warehouseName") or srec.get("仓库") or "").strip()
            if not sku:
                stock_incomplete = True
                continue
            if not wh_name:
                extra_raw_docs.append(
                    (
                        "zhoupu_inventory_raw",
                        _filter_whitelisted_row(srec, _ZHOUPU_EVIDENCE_KEYS),
                    )
                )
                unwh_stock_cnt += 1
                continue
            products.setdefault(
                sku,
                {
                    "sku": sku,
                    "name": str(srec.get("goodsName") or sku),
                    "base_category": str(srec.get("baseCategory") or "日配饮品"),
                },
            )
            warehouses.setdefault(wh_name, make_warehouse_record(wh_name))
            phys_s = _pick_zp_opt(srec, ("physicalQuantity", "实物库存", "现存量"))
            phys_dec, phys_bad = parse_optional_decimal(phys_s)
            avail_s = _pick_zp_opt(srec, ("availableQuantity", "可售库存", "可用库存"))
            avail_dec, avail_bad = parse_optional_decimal(avail_s)
            alloc_s = _pick_zp_opt(srec, ("allocatedQuantity", "占用库存", "锁定库存"))
            alloc_dec, alloc_bad = parse_optional_decimal(alloc_s)
            if phys_dec is None or phys_bad:
                missing_phys_stock_cnt += 1
                missing_phys_stock_details.append(f"{wh_name}/{sku}")
                continue
            if avail_bad or alloc_bad:
                malformed_stock_rows += 1
                missing_phys_stock_details.append(f"{wh_name}/{sku}")
                continue
            if alloc_dec is None and avail_dec is not None:
                alloc_dec = max(Decimal(0), phys_dec - avail_dec)
            if avail_dec is None:
                missing_avail_cnt += 1
            elif avail_dec == 0:
                zero_avail_cnt += 1
            json_snap: dict[str, Any] = {
                "snapshot_scope": declared_snapshot_scope({**sdata, **srec}),
                "snapshot_date": snap_date,
                "warehouse_name": wh_name,
                "sku": sku,
                "on_hand": _fmt_qty(phys_dec),
                "allocated": _fmt_qty(alloc_dec) if alloc_dec is not None else None,
                "available": _fmt_qty(avail_dec) if avail_dec is not None else None,
            }
            if json_mtime_fallback:
                json_snap["snapshot_date_source"] = "mtime_fallback"
            inventory_snapshots.append(json_snap)
    stock_cost_acc: dict[str, list[Decimal]] = {}
    for tf in stock_tab_files:
        file_mtime_date = datetime.fromtimestamp(
            tf.stat().st_mtime, tz=_SHANGHAI_TZ
        ).date().isoformat()
        filename_date = _extract_date_from_filename(tf)
        used_mtime_fallback = False
        res = load_tabular_with_meta(
            tf, expected_header_sets=_STOCK_HEADER_SETS, file_role="舟谱库存查询"
        )
        files_read_meta.append(
            _file_entry_meta(
                res,
                grain="inventory_snapshot",
                key_columns=["仓库", "商品编码/条码", "实物库存", "占用库存", "可售库存"],
            )
        )
        if res.blocking_error:
            diagnostics.append(
                {
                    "source": f"库存查询({tf.name})",
                    "status": res.status,
                    "detail": res.blocking_error,
                }
            )
            return AdapterResult(
                package=None,
                pre_errors=[res.blocking_error],
                source_diagnostics=diagnostics,
            )
        _record_empty_tail_notice(
            res, role="库存查询", warnings=warnings, diagnostics=diagnostics
        )
        for srec in res.records:
            sku = str(
                srec.get("商品编码")
                or srec.get("条形码")
                or srec.get("条码")
                or srec.get("商品名称")
                or ""
            ).strip()
            wh_name = str(srec.get("仓库") or srec.get("仓库名称") or "").strip()
            row_snap_raw = srec.get("快照日期") or srec.get("查询日期")
            raw_sd = (
                _safe_norm_date(row_snap_raw, "库存快照日期")
                if row_snap_raw not in (None, "")
                else ""
            )
            if row_snap_raw not in (None, "") and not raw_sd:
                warnings.append(
                    f"库存查询({tf.name}) 行内快照日期 {row_snap_raw!r} 格式无效，"
                    "已回退文件名/修改时间"
                )
            row_mtime_fallback = False
            if raw_sd:
                snap_date = raw_sd
            elif filename_date:
                snap_date = filename_date
            else:
                snap_date = file_mtime_date
                used_mtime_fallback = True
                row_mtime_fallback = True
            if not sku:
                stock_incomplete = True
                continue
            if not wh_name:
                extra_raw_docs.append(
                    (
                        "zhoupu_inventory_raw",
                        _filter_whitelisted_row(srec, _ZHOUPU_EVIDENCE_KEYS),
                    )
                )
                unwh_stock_cnt += 1
                continue
            products.setdefault(
                sku,
                {
                    "sku": sku,
                    "name": str(srec.get("商品名称") or sku),
                    "base_category": str(srec.get("类别") or "日配饮品"),
                },
            )
            warehouses.setdefault(wh_name, make_warehouse_record(wh_name))
            has_single_phys = any(
                k in srec for k in ("实物库存", "现存量", "on_hand")
            )
            has_3tier_phys = any(
                k in srec
                for k in (
                    "实物库存（小）",
                    "实物库存（中）",
                    "实物库存（大）",
                    "实物库存(小)",
                    "实物库存(中)",
                    "实物库存(大)",
                )
            )
            if has_single_phys or not has_3tier_phys:
                phys_s = _pick_zp_opt(srec, ("实物库存", "现存量", "on_hand"))
                phys_dec, phys_bad = parse_optional_decimal(phys_s)
                avail_s = _pick_zp_opt(srec, ("可售库存", "可用库存", "available"))
                avail_dec, avail_bad = parse_optional_decimal(avail_s)
                alloc_s = _pick_zp_opt(srec, ("占用库存", "锁定库存", "allocated"))
                alloc_dec, alloc_bad = parse_optional_decimal(alloc_s)
            else:
                pb, pm, ps, p_any, p_bad = _parse_3tier_group(srec, "实物库存")
                ab, am, as_, a_any, a_bad = _parse_3tier_group(srec, "可售库存")
                lb, lm, ls, l_any, l_bad = _parse_3tier_group(srec, "占用库存")
                phys_bad = p_bad
                avail_bad = a_bad
                alloc_bad = l_bad
                if p_bad or a_bad or l_bad:
                    phys_dec, avail_dec, alloc_dec = None, None, None
                else:
                    conv = (
                        product_conv_map.get(sku)
                        or product_conv_map.get(str(srec.get("条形码") or "").strip())
                        or product_conv_map.get(str(srec.get("商品名称") or "").strip())
                        or {}
                    )
                    big_f = conv.get("big_factor")
                    mid_f = conv.get("mid_factor")
                    phys_dec, p_mix = _collapse_3tier_qty(
                        pb, pm, ps, has_any=p_any, big_factor=big_f, mid_factor=mid_f
                    )
                    avail_dec, a_mix = _collapse_3tier_qty(
                        ab, am, as_, has_any=a_any, big_factor=big_f, mid_factor=mid_f
                    )
                    alloc_dec, l_mix = _collapse_3tier_qty(
                        lb, lm, ls, has_any=l_any, big_factor=big_f, mid_factor=mid_f
                    )
                    if p_mix or a_mix or l_mix:
                        extra_raw_docs.append(
                            (
                                "zhoupu_inventory_multiunit_pending",
                                _filter_whitelisted_row(srec, _ZHOUPU_EVIDENCE_KEYS),
                            )
                        )
                        multiunit_pending_stock_cnt += 1
                        continue
            if phys_dec is None or phys_bad:
                missing_phys_stock_cnt += 1
                missing_phys_stock_details.append(f"{wh_name}/{sku}")
                continue
            if avail_bad or alloc_bad:
                malformed_stock_rows += 1
                missing_phys_stock_details.append(f"{wh_name}/{sku}")
                continue
            if alloc_dec is None and avail_dec is not None:
                alloc_dec = max(Decimal(0), phys_dec - avail_dec)
            if avail_dec is None:
                missing_avail_cnt += 1
            elif avail_dec == 0:
                zero_avail_cnt += 1
            raw_scost = _pick_zp_opt(
                srec, ("实物成本金额", "财务库存金额（元）", "财务库存金额", "库存成本金额")
            )
            if raw_scost is not None and phys_dec > Decimal(0):
                sc_dec, sc_bad = parse_optional_decimal(raw_scost.lstrip("¥￥").strip())
                if not sc_bad and sc_dec is not None and sc_dec >= Decimal(0):
                    acc = stock_cost_acc.setdefault(sku, [Decimal(0), Decimal(0)])
                    acc[0] += sc_dec
                    acc[1] += phys_dec
            tab_snap: dict[str, Any] = {
                "snapshot_scope": declared_snapshot_scope(srec),
                "snapshot_date": snap_date,
                "warehouse_name": wh_name,
                "sku": sku,
                "on_hand": _fmt_qty(phys_dec),
                "allocated": _fmt_qty(alloc_dec) if alloc_dec is not None else None,
                "available": _fmt_qty(avail_dec) if avail_dec is not None else None,
            }
            if raw_scost is not None and phys_dec > Decimal(0):
                sc_dec2, sc_bad2 = parse_optional_decimal(raw_scost.lstrip("¥￥").strip())
                if not sc_bad2 and sc_dec2 is not None and sc_dec2 >= Decimal(0):
                    tab_snap["book_value"] = f"{sc_dec2:.2f}"
                    tab_snap["unit_cost"] = f"{(sc_dec2 / phys_dec):.2f}"
                    tab_snap["cost_source"] = "snapshot_total"
            if row_mtime_fallback:
                tab_snap["snapshot_date_source"] = "mtime_fallback"
            inventory_snapshots.append(tab_snap)
        if used_mtime_fallback:
            warnings.append(
                f"库存查询({tf.name}) 缺少显式快照日期且文件名无日期，"
                f"已使用文件修改时间 {file_mtime_date}（Asia/Shanghai）作为快照日期兜底"
            )

    if (stock_incomplete or unwh_stock_cnt or multiunit_pending_stock_cnt
            or missing_phys_stock_cnt or malformed_stock_rows):
        for snap in inventory_snapshots:
            snap["snapshot_scope"] = "unknown"
    if inventory_snapshots or unwh_stock_cnt or multiunit_pending_stock_cnt:
        notes_s = []
        if unwh_stock_cnt:
            notes_s.append(f"另有 {unwh_stock_cnt} 条缺仓库字段留原始快照")
        if multiunit_pending_stock_cnt:
            notes_s.append(
                f"另有 {multiunit_pending_stock_cnt} 条多档混合单位库存待补《商品档案》换算关系"
            )
        if zero_avail_cnt:
            notes_s.append(f"其中 {zero_avail_cnt} 条显式可售为 0 已按 0 保留")
        if missing_avail_cnt:
            notes_s.append(f"其中 {missing_avail_cnt} 条缺可售库存列已标待核")
        tail_s = f"（{'，'.join(notes_s)}）" if notes_s else ""
        diagnostics.append(
            {
                "source": "库存查询",
                "status": (
                    "partial_grain"
                    if ((unwh_stock_cnt or multiunit_pending_stock_cnt) and not inventory_snapshots)
                    else "ok"
                ),
                "detail": f"读取 {len(inventory_snapshots)} 条标准库存快照{tail_s}",
            }
        )
    else:
        diagnostics.append(
            {"source": "库存查询", "status": "missing_table", "detail": "未提供库存查询快照"}
        )


    expiry_enriched_snapshots = load_zhoupu_supplemental_tables(
        products=products,
        product_conv_map=product_conv_map,
        warehouses=warehouses,
        customers=customers,
        inventory_snapshots=inventory_snapshots,
        inventory_moves=inventory_moves,
        ar_snapshots=ar_snapshots,
        ap_snapshots=ap_snapshots,
        purchase_orders=purchase_orders,
        purchase_order_lines=purchase_order_lines,
        assignments=assignments,
        fee_items=fee_items,
        payments=payments,
        bank_receipts=bank_receipts,
        extra_raw_docs=extra_raw_docs,
        stock_cost_acc=stock_cost_acc,
        confirmed_dates=confirmed_dates,
        files_read_meta=files_read_meta,
        warnings=warnings,
        diagnostics=diagnostics,
        expiry_tab_files=expiry_tab_files,
        ar_tab_files=ar_tab_files,
        ap_tab_files=ap_tab_files,
        po_tab_files=po_tab_files,
        delivery_tab_files=delivery_tab_files,
        customer_master_files=customer_master_files,
        profit_loss_tab_files=profit_loss_tab_files,
        fee_tab_files=fee_tab_files,
        cashflow_tab_files=cashflow_tab_files,
        stock_count_hdr_files=stock_count_hdr_files,
        dispatch_hdr_files=dispatch_hdr_files,
        transfer_summary_files=transfer_summary_files,
    )
    if (
        not sales_orders
        and not inventory_snapshots
        and not inventory_moves
        and not ar_snapshots
        and not ap_snapshots
        and not purchase_orders
        and not assignments
        and not fee_items
        and not payments
        and not bank_receipts
        and not extra_raw_docs
        and not returns_hdr
    ):
        return AdapterResult(
            package=None,
            pre_errors=["舟谱本次未读取到有效销售、库存、退单、应收、采购或管辖数据"],
            source_diagnostics=diagnostics,
        )

    def _is_standalone_date_covered(bd: str) -> bool:
        if not standalone_return_clean:
            return False
        if bd in confirmed_standalone_return_dates or bd in voided_standalone_return_dates:
            return True
        return any(s_d <= bd <= e_d for s_d, e_d in standalone_return_ranges)

    coverage: list[dict[str, Any]] = []
    all_sales_dates = sorted(confirmed_dates | pending_return_dates | ambiguous_dates)
    for bd in all_sales_dates:
        if missing_sales_pages or page_count_reconciled in ("missing", "excess") or unparseable_pg:
            miss_p_str = ", ".join(str(p) for p in missing_sales_pages)
            pg_reason = (
                f"品牌销售明细缺页（缺第 {miss_p_str} 页），期间完整净销售待核"
                if missing_sales_pages
                else (
                    f"品牌销售明细分页完整性异常（{pagination_note or page_count_reconciled}），"
                    "期间完整净销售待核"
                )
            )
            coverage.append(
                {
                    "domain": "returns",
                    "business_date": bd,
                    "status": "missing",
                    "reason": pg_reason,
                }
            )
            continue
        if has_unattributed_pending_return or bd in pending_return_dates:
            coverage.append(
                {
                    "domain": "returns",
                    "business_date": bd,
                    "status": "missing",
                    "reason": "访销退单存在状态或金额归属待核凭据，当期销退与净销售待核",
                }
            )
            continue
        row_explicit_ok = (bd in dates_with_explicit_ret) and (bd not in dates_missing_explicit_ret)
        standalone_ok = _is_standalone_date_covered(bd)
        if bd in ambiguous_dates and not row_explicit_ok and not confirmed_standalone_return_dates:
            coverage.append(
                {
                    "domain": "returns",
                    "business_date": bd,
                    "status": "missing",
                    "reason": "同单同品无行号/结算号整组待核且未见明确售后列覆盖",
                }
            )
        elif row_explicit_ok or standalone_ok:
            coverage.append(
                {
                    "domain": "returns",
                    "business_date": bd,
                    "status": "complete",
                    "reason": "该业务日已明确核查退货数量/金额或已结款访销退单",
                }
            )
        else:
            coverage.append(
                {
                    "domain": "returns",
                    "business_date": bd,
                    "status": "missing",
                    "reason": "品牌销售明细未含退货列且未导出对应日访销退单",
                }
            )
        if bd in confirmed_dates and bd not in ambiguous_dates:
            coverage.append(
                {
                    "domain": "sales_lines",
                    "business_date": bd,
                    "status": "complete",
                    "reason": "该业务日已导入官方确认销售商品明细行",
                }
            )
            if (
                confirmed_sales_lines_by_date.get(bd, 0) > 0
                and cost_matched_lines_by_date.get(bd, 0) >= confirmed_sales_lines_by_date[bd]
            ):
                coverage.append(
                    {
                        "domain": "cost",
                        "business_date": bd,
                        "status": "complete",
                        "reason": "该业务日已按官方《销售结算明细表》补齐逐行记账成本",
                    }
                )

    expected_dates: list[str] = []
    for d in source_meta.get("expected_dates") or []:
        if str(d).strip():
            expected_dates.append(str(d).strip()[:10])
    missing_dates_in_period = sorted(set(expected_dates) - set(all_sales_dates))

    tables: dict[str, list[dict[str, Any]]] = {}
    if customers:
        tables["customers"] = customer_rows(customers)
    if assignments:
        tables["assignments"] = assignments
    if products:
        tables["products"] = list(products.values())
    if warehouses:
        tables["warehouses"] = list(warehouses.values())
    if sales_orders:
        tables["sales_orders"] = list(sales_orders.values())
    if sales_order_lines:
        tables["sales_order_lines"] = sales_order_lines
    if returns_hdr:
        tables["returns"] = list(returns_hdr.values())
    if return_lines:
        tables["return_lines"] = return_lines
    if inventory_snapshots:
        tables["inventory_snapshots"] = inventory_snapshots
    if inventory_moves:
        tables["inventory_moves"] = inventory_moves
    if ar_snapshots:
        tables["ar_snapshots"] = ar_snapshots
    if ap_snapshots:
        tables["ap_snapshots"] = ap_snapshots
    if fee_items:
        tables["fee_items"] = fee_items
    if payments:
        tables["payments"] = payments
    if bank_receipts:
        tables["bank_receipts"] = bank_receipts
    if purchase_orders:
        tables["purchase_orders"] = list(purchase_orders.values())
    if purchase_order_lines:
        tables["purchase_order_lines"] = purchase_order_lines

    cutoff_at = datetime.now(timezone.utc).isoformat()
    official_ctrl = source_meta.get("official_control_total")
    missing_ret_dates = sorted(
        bd for bd in dates_missing_explicit_ret if not _is_standalone_date_covered(bd)
    )
    has_any_return_evidence = bool(
        dates_with_explicit_ret
        or confirmed_standalone_return_dates
        or (
            standalone_return_clean
            and (voided_standalone_return_dates or standalone_return_ranges)
        )
    )
    return_total_complete = (
        has_any_return_evidence
        and not missing_ret_dates
        and not pending_return_dates
        and not has_unattributed_pending_return
        and malformed_return_rows == 0
    )
    ctrl_sales_str = (
        _fmt_yuan(control_sales_amt) if (has_sales_files and control_sales_valid) else None
    )
    ctrl_ret_str = _fmt_yuan(control_return_amt) if return_total_complete else None
    pending_ret_headers_cnt = sum(
        1 for r in returns_hdr.values() if r.get("return_status") != "confirmed"
    ) + sum(1 for dt, _ in extra_raw_docs if dt == "zhoupu_pending_return")

    eval_int = evaluate_source_integrity(
        page_info=sales_page_info,
        official_ctrl=official_ctrl,
        computed_sales_yuan=ctrl_sales_str,
        computed_return_yuan=ctrl_ret_str,
        missing_dates_in_period=missing_dates_in_period,
        ambiguous_count=len(ambiguous_lines),
        pending_return_count=pending_ret_headers_cnt,
        has_unattributed_pending_return=has_unattributed_pending_return,
    )
    receipt = build_reconciliation_receipt(
        source_dir=source_dir,
        vendor="舟谱",
        connector_id=manifest.connector_id,
        tenant_id=tenant_id,
        account_name=account_name,
        files_read=files_read_meta,
        business_dates=[
            *all_sales_dates,
            *[str(s["snapshot_date"]) for s in inventory_snapshots],
            *[str(r["business_date"]) for r in returns_hdr.values()],
            *[str(a["snapshot_date"]) for a in ar_snapshots],
            *[str(ap["snapshot_date"]) for ap in ap_snapshots],
            *[str(po["business_date"]) for po in purchase_orders.values()],
            *[str(mv["business_date"]) for mv in inventory_moves],
            *[str(fi["business_date"]) for fi in fee_items],
            *[str(pm["business_date"]) for pm in payments],
            *[str(br["business_date"]) for br in bank_receipts],
        ],
        cutoff_at=cutoff_at,
        source_totals={
            "unique_headers": len(sales_orders) + len(returns_hdr) + len(purchase_orders),
            "sales_orders": len(sales_orders),
            "sales_order_lines": len(sales_order_lines),
            "return_headers": len(returns_hdr),
            "return_lines": len(return_lines),
            "inventory_snapshots": len(inventory_snapshots),
            "inventory_moves": len(inventory_moves),
            "ar_snapshots": len(ar_snapshots),
            "ap_snapshots": len(ap_snapshots),
            "assignments": len(assignments),
            "fee_items": len(fee_items),
            "payments": len(payments),
            "bank_receipts": len(bank_receipts),
            "purchase_orders": len(purchase_orders),
            "purchase_order_lines": len(purchase_order_lines),
            "sales_cost_matched_lines": sales_cost_matched_lines,
            "expiry_enriched_snapshots": expiry_enriched_snapshots,
            "control_sales_amount_yuan": ctrl_sales_str,
            "control_return_amount_yuan": ctrl_ret_str,
            "official_control_total": official_ctrl,
            "official_control_check": eval_int["official_control_check"],
            "integrity_status": eval_int["integrity_status"],
            "integrity_note": eval_int["integrity_note"],
            "source_integrity_ok": eval_int["source_integrity_ok"],
        },
        ingestion_breakdown={
            "confirmed_sales_lines": sum(
                1
                for ln in sales_order_lines
                if sales_orders.get(ln["doc_no"], {}).get("order_status") == "confirmed"
            ),
            "pending_confirmation_orders": sum(
                1 for o in sales_orders.values() if o.get("order_status") == "pending_confirmation"
            ),
            "ambiguous_pending_rows": len(ambiguous_lines),
            "confirmed_return_headers": sum(
                1 for r in returns_hdr.values() if r.get("return_status") == "confirmed"
            ),
            "pending_return_headers": pending_ret_headers_cnt,
            "pagination_deduped_rows": page_dedup_count,
            "cross_format_deduped_rows": cross_format_dedup_skipped,
            "standalone_return_deduped_rows": standalone_return_dedup_skipped,
            "inline_standalone_return_deduped_rows": inline_standalone_return_dedup_skipped,
            "unlinked_standalone_returns": unlinked_standalone_returns,
            "missing_price_or_qty_rows": missing_price_or_qty_rows,
            "pure_amount_sales_lines": pure_amount_sales_lines,
            "multiunit_pending_stock_rows": multiunit_pending_stock_cnt,
        },
        coverage_and_gaps={
            "missing_pages": missing_sales_pages,
            "excess_record_count": excess_sales_rows,
            "page_count_reconciled": page_count_reconciled,
            "pagination_note": pagination_note,
            "pagination_grain": sales_page_info.get("pagination_grain"),
            "unparseable_pagination_fields": unparseable_pg,
            "missing_dates_in_period": missing_dates_in_period,
            "missing_return_coverage_dates": missing_ret_dates,
            "has_unattributed_pending_return": has_unattributed_pending_return,
            "cross_period_return_adjustments": cross_period_adjustments,
            "evidenced_zero_stock_rows": zero_avail_cnt,
            "missing_available_stock_rows": missing_avail_cnt,
            "no_permission_tables": [
                d["source"] for d in diagnostics if d.get("status") == "no_permission"
            ],
            "missing_tables": [
                d["source"] for d in diagnostics if d.get("status") == "missing_table"
            ],
            "zero_rows_filtered": [
                d["source"] for d in diagnostics if d.get("status") == "zero_rows_filtered"
            ],
        },
        business_confirmations=confirm_meta,
    )
    block_errors: list[str] = []
    if excess_sales_rows > 0 or page_count_reconciled == "excess":
        block_errors.append(
            f"品牌销售明细条数超额阻断：{pagination_note or f'超出声明 {excess_sales_rows} 条'}"
        )
    if missing_price_or_qty_rows > 0:
        sample_miss = ", ".join(missing_price_or_qty_details[:5])
        msg = (
            f"舟谱已确认销售明细存在 {missing_price_or_qty_rows} 行缺失或格式异常的单价/数量"
            f"（{sample_miss}），严禁默认补 0，已阻断入账"
        )
        diagnostics.append({"source": "品牌销售明细-缺价缺量", "status": "error", "detail": msg})
        block_errors.append(msg)
    if malformed_return_rows > 0:
        sample_mret = ", ".join(malformed_return_details[:5])
        msg = (
            f"舟谱销售明细存在 {malformed_return_rows} 行退货金额/数量格式异常"
            f"（{sample_mret}），已阻断入账"
        )
        diagnostics.append(
            {"source": "品牌销售明细-退货数值异常", "status": "error", "detail": msg}
        )
        block_errors.append(msg)
    if missing_phys_stock_cnt > 0 or malformed_stock_rows > 0:
        sample_stk = ", ".join(missing_phys_stock_details[:5])
        bad_stk_cnt = missing_phys_stock_cnt + malformed_stock_rows
        msg = (
            f"舟谱库存查询存在 {bad_stk_cnt} 行实物/可售/占用库存缺失或格式异常"
            f"（{sample_stk}），严禁默认补 0，已阻断入账"
        )
        diagnostics.append({"source": "库存查询-数值异常", "status": "error", "detail": msg})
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
        (
            "舟谱接入遵循“一户一授权、核完账套再导出”："
            f"本次处理 {len(sales_orders)} 单 {len(sales_order_lines)} 行销售明细"
            f"（翻页去重 {dedup_skipped} 条），库存快照 {len(inventory_snapshots)} 条。"
        ),
        (
            "退单与待核边界：待财务确认单与已确认销售分开披露；"
            "同单同品无行号/结算号记录整组挂起待核；按业务日逐日核验售后，显式可售 0 按 0 保留。"
        ),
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
