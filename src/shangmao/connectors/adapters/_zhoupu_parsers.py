"""舟谱 ERP 专用表头声明、抬头/尾行对账与三档单位换算解析器。"""

from __future__ import annotations

import contextlib
import re
from datetime import date
from decimal import Decimal
from typing import Any

from shangmao.connectors.adapters import TabularReadResult, parse_optional_decimal
from shangmao.connectors.adapters._common import (
    _fmt_yuan,
    _parse_iso_date_range,
    _split_kv_cell,
)

_SALES_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("商品", "结算金额"),
    ("商品名称", "结算金额"),
    ("商品编码", "结算金额"),
    ("goodsId", "financeSalesAmount"),
    ("orderId", "goodsId"),
    ("订单编号", "商品"),
)
_STOCK_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("商品名称", "实物库存"),
    ("商品名称", "实物库存（小）"),
    ("商品名称", "实物库存（大）"),
    ("商品名称", "实物库存(小)"),
    ("商品名称", "实物库存(大)"),
    ("商品编码", "实物库存"),
    ("商品", "实物库存"),
    ("goodsId", "physicalQuantity"),
)
_RETURN_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("单据编号", "客户"),
    ("单据编号", "客户名称"),
    ("单据编号", "已结款"),
    ("单据编号", "订单金额"),
    ("doc_no", "customer_name"),
)
_PRODUCT_MASTER_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("商品名称", "小单位", "大单位"),
    ("商品名称", "单位换算"),
    ("商品名称", "大单位换算"),
)
_SALES_COST_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("单据编号", "商品名称", "结算金额", "成本金额"),
    ("单据编号", "商品", "结算金额", "成本金额"),
)
_EXPIRY_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("商品名称", "仓库", "到期日期", "预警库存数量"),
    ("商品名称", "仓库", "到期日期"),
)
_AR_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("结算单位", "期末余额"),
    ("客户名称", "期末余额"),
    ("结算单位", "应收余额"),
    ("客户名称", "应收余额"),
    ("客户", "期末余额"),
)
_AP_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("供应商", "期末余额"),
    ("供应商名称", "期末余额"),
    ("供应商", "应付余额"),
    ("供应商名称", "应付余额"),
    ("supplier_name", "balance"),
)
_PO_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("单据", "商品名称", "供应商", "单据时间"),
    ("采购单号", "商品名称", "供应商"),
)
_DELIVERY_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("出库单号", "源订单号", "订单类型", "状态"),
    ("出库单号", "源订单号", "仓库"),
)
_CUSTOMER_MASTER_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("客户名称", "专属员工"),
    ("客户名称", "片区", "渠道"),
)
_PROFIT_LOSS_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("商品名称", "盈亏类型", "盈亏数量（小）"),
    ("商品名称", "盈亏类型", "盈亏数量"),
    ("商品名称", "盈亏数量（小）"),
)
_FEE_SUMMARY_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("单据类型", "费用类别", "费用金额(元)"),
    ("单据类型", "费用类别", "费用金额"),
    ("费用类别", "费用金额(元)"),
    ("费用类别", "费用金额"),
    ("费用类别", "金额"),
)
_CASHFLOW_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("账户名称", "单据编号", "单据类型", "收入", "支出"),
    ("单据编号", "单据类型", "收入", "结算单位"),
)
_STOCK_COUNT_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("盘点盈亏单编号", "单据时间", "仓库", "状态"),
    ("盘点盈亏单编号", "仓库", "状态"),
)
_DISPATCH_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("配送单号", "源订单号", "仓库", "状态"),
    ("配送单号", "源订单号", "状态"),
)
_TRANSFER_SUMMARY_HEADER_SETS: tuple[tuple[str, ...], ...] = (
    ("商品名称", "条形码", "入库数量"),
    ("商品名称", "商品编号", "入库数量"),
)

_BANK_ACCOUNT_TOKENS: tuple[str, ...] = ("银行", "对公", "网银", "支付宝", "微信", "公户")
_CONV_3TIER_RE = re.compile(
    r"^\s*(\d+(?:\.\d+)?)\D+=\s*(\d+(?:\.\d+)?)\D+=\s*(\d+(?:\.\d+)?)\D*\s*$"
)
_SINGLE_ISO_DATE_RE = re.compile(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})")
_VOIDED_RETURN_STATUSES: frozenset[str] = frozenset(
    {"已作废", "已取消", "已驳回", "已拒绝", "已关闭", "已撤销", "作废", "取消", "驳回"}
)
_PURE_AMOUNT_ATTR_TOKENS: tuple[str, ...] = (
    "折让",
    "调差",
    "返利",
    "补差",
    "扣款",
    "价差",
    "折扣折让",
    "现金折扣",
)
_CONV_EQ_RE = re.compile(r"^1\D*=\s*(\d+(?:\.\d+)?)\D*$")
_RETURN_PREAMBLE_TITLES: frozenset[str] = frozenset(
    {
        "退货订单-访销",
        "退货订单",
        "访销退单",
        "销售退货单",
        "销售退货",
    }
)
_RETURN_EXPORT_META_RE = re.compile(
    r"^(?:导出时间|导出日期|制表时间|制表日期|打印时间)\s*[:：]\s*"
    r"\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:\s+\d{2}:\d{2}(?::\d{2})?)?\s*$"
)
_RETURN_DATE_FILTER_COL_MAP: dict[str, tuple[str, ...]] = {
    "单据日期": ("单据日期", "单据时间"),
    "单据时间": ("单据时间", "单据日期"),
    "退货日期": ("退货日期", "退货时间"),
    "退货时间": ("退货时间", "退货日期"),
    "下单日期": ("下单日期", "下单时间"),
    "下单时间": ("下单时间", "下单日期"),
    "创建日期": ("创建日期", "创建时间"),
    "创建时间": ("创建时间", "创建日期"),
    "业务日期": ("业务日期", "business_date"),
    "审核日期": ("审核日期", "审核时间"),
    "审核时间": ("审核时间", "审核日期"),
}
_RETURN_UNFILTERED_FILTER_LABELS: frozenset[str] = frozenset(
    {
        "单据状态",
        "状态",
        "审核状态",
        "结款状态",
        "仓库",
        "退货仓库",
        "客户",
        "客户名称",
        "客户分类",
        "客户类型",
        "业务员",
        "经手人",
        "部门",
        "品牌",
        "商品",
        "商品名称",
        "单据编号",
        "单据类型",
        "制单人",
        "提交人",
        "线路",
        "片区",
        "区域",
        "配送员",
        "车销员",
    }
)
_RETURN_UNFILTERED_VALUES: frozenset[str] = frozenset({"", "全部", "不限", "所有", "all"})


def _extract_period_end_date(preamble_rows: list[list[str]]) -> str | None:
    """优先从表头前筛选区提取业务区间止日（自动跳过导出/制表/打印时间行）。"""
    found: list[str] = []
    for row in preamble_rows:
        row_joined = " ".join(str(c or "") for c in row)
        if any(tok in row_joined for tok in ("导出时间", "导出日期", "制表时间", "打印时间")):
            continue
        for cell in row:
            for y, mo, dy in _SINGLE_ISO_DATE_RE.findall(str(cell or "")):
                with contextlib.suppress(ValueError):
                    found.append(date(int(y), int(mo), int(dy)).isoformat())
    if found:
        return max(found)
    return _extract_preamble_end_date(preamble_rows)


def _extract_preamble_warehouse(preamble_rows: list[list[str]]) -> str:
    """从官表筛选区提取明确筛选的仓库名；若为「全部」或未筛选则返回「全仓汇总」。"""
    for row in preamble_rows:
        for i, cell in enumerate(row):
            s = str(cell or "").strip()
            if not s:
                continue
            kv = _split_kv_cell(s)
            if kv and kv[0] in ("仓库", "盘点仓库"):
                val = kv[1].strip()
                if val and val not in ("全部", "不限", "所有", "all"):
                    return val
            if s.rstrip("：:") in ("仓库", "盘点仓库") and i + 1 < len(row):
                val = str(row[i + 1] or "").strip()
                if val and val not in ("全部", "不限", "所有", "all"):
                    return val
    return "全仓汇总"


def _extract_preamble_end_date(preamble_rows: list[list[str]]) -> str | None:
    """从官表表头前筛选区提取区间止日或导出日期（YYYY-MM-DD）。"""
    fallback_date: str | None = None
    for row in preamble_rows:
        for cell in row:
            s = str(cell or "").strip()
            if not s:
                continue
            kv = _split_kv_cell(s)
            candidate = kv[1] if kv else s
            rng = _parse_iso_date_range(candidate)
            if rng is not None:
                return rng[1]
            dates_found = _SINGLE_ISO_DATE_RE.findall(s)
            if len(dates_found) >= 2:
                y, mo, dy = dates_found[-1]
                try:
                    return date(int(y), int(mo), int(dy)).isoformat()
                except ValueError:
                    pass
            elif len(dates_found) == 1 and fallback_date is None:
                y, mo, dy = dates_found[0]
                with contextlib.suppress(ValueError):
                    fallback_date = date(int(y), int(mo), int(dy)).isoformat()
    return fallback_date


def _inspect_return_preamble(
    preamble_rows: list[list[str]],
    table_headers: list[str],
) -> tuple[list[tuple[str, str]], str | None, str | None]:
    """严格解析退单官表表头前筛选元信息（Fail-Closed）。

    返回 (ranges, matched_date_col, reject_reason)：
    - 仅当所有非日期筛选项均在白名单内且值为全部/空/不限、无未识别标签或额外筛选文本、
      且日期筛选标签与表内唯一归日列精确对应时，才采纳其覆盖区间。
    - 出现任意状态/仓库/客户等过滤条件、未知标签或口径不一致时，返回 reject_reason 并阻断区间放行。
    """
    non_empty_rows: list[list[str]] = []
    for row in preamble_rows:
        cells = [str(c).strip() for c in row]
        while cells and not cells[-1]:
            cells.pop()
        if any(cells):
            non_empty_rows.append(cells)

    if not non_empty_rows:
        return [], None, None

    filter_pairs: list[tuple[str, str]] = []
    idx = 0
    while idx < len(non_empty_rows):
        row = non_empty_rows[idx]
        nz = [(ci, c) for ci, c in enumerate(row) if c]
        if len(nz) == 1:
            cell = nz[0][1]
            if _RETURN_EXPORT_META_RE.match(cell):
                idx += 1
                continue
            if idx == 0 and cell in _RETURN_PREAMBLE_TITLES:
                idx += 1
                continue
            kv = _split_kv_cell(cell)
            if kv is not None:
                filter_pairs.append(kv)
                idx += 1
                continue
            if idx + 1 < len(non_empty_rows):
                next_row = non_empty_rows[idx + 1]
                width = max(len(row), len(next_row))
                for ci in range(width):
                    lbl = row[ci] if ci < len(row) else ""
                    val = next_row[ci] if ci < len(next_row) else ""
                    if not lbl and not val:
                        continue
                    if not lbl and val:
                        return [], None, f"表头筛选存在无标签取值({val})"
                    filter_pairs.append((lbl, val))
                idx += 2
                continue
            return [], None, f"表头存在未识别筛选文本({cell})"

        # 多列非空行：支持全行「标签:值」或「标签行 + 取值行」两行配对
        if all(_split_kv_cell(c) is not None for _, c in nz):
            for _, c in nz:
                kv = _split_kv_cell(c)
                if kv is not None:
                    filter_pairs.append(kv)
            idx += 1
            continue

        if idx + 1 >= len(non_empty_rows):
            return [], None, f"表头筛选行缺少配对取值({','.join(c for _, c in nz[:4])})"
        next_row = non_empty_rows[idx + 1]
        width = max(len(row), len(next_row))
        for ci in range(width):
            lbl = row[ci] if ci < len(row) else ""
            val = next_row[ci] if ci < len(next_row) else ""
            if not lbl and not val:
                continue
            if not lbl and val:
                return [], None, f"表头筛选存在无标签取值({val})"
            filter_pairs.append((lbl, val))
        idx += 2

    if not filter_pairs:
        return [], None, None

    header_set = {str(h).strip() for h in table_headers if str(h).strip()}
    ranges: list[tuple[str, str]] = []
    matched_date_col: str | None = None
    for lbl, val in filter_pairs:
        if lbl in _RETURN_DATE_FILTER_COL_MAP:
            if val.lower() in _RETURN_UNFILTERED_VALUES:
                continue
            parsed = _parse_iso_date_range(val)
            if parsed is None:
                return [], None, f"退单日期筛选格式无法确定完整区间({lbl}={val})"
            cand_cols = _RETURN_DATE_FILTER_COL_MAP[lbl]
            col_hit = next((col for col in cand_cols if col in header_set), None)
            if col_hit is None:
                return (
                    [],
                    None,
                    f"退单筛选口径({lbl})与表内日期列不一致，未采纳区间覆盖",
                )
            if matched_date_col is not None and matched_date_col != col_hit:
                return [], None, "退单表头同时存在多个不同日期筛选列，口径冲突"
            matched_date_col = col_hit
            ranges.append(parsed)
        elif lbl in _RETURN_UNFILTERED_FILTER_LABELS:
            if val.lower() not in _RETURN_UNFILTERED_VALUES:
                return [], None, f"退单导出带有筛选条件({lbl}={val})，非全量期间退单"
        else:
            return [], None, f"退单表头存在未识别筛选标签({lbl}={val or '空'})"

    if len(ranges) > 1:
        inter_s = max(r[0] for r in ranges)
        inter_e = min(r[1] for r in ranges)
        if inter_s > inter_e:
            return [], None, "退单表头存在多个无交集的日期筛选区间，口径冲突"
        ranges = [(inter_s, inter_e)]

    return ranges, matched_date_col, None


_RETURN_FOOTER_MONEY_COLS: tuple[str, ...] = (
    "订单金额",
    "签收金额",
    "入库金额",
    "已结款",
    "未结款",
    "实退金额",
    "退货金额",
)


def _check_return_footer_totals(res: TabularReadResult) -> str | None:
    """若退单官表存在总计尾行金额列，逐列核对明细合计与尾行总计（容差 0.00）。"""
    if not res.footer_totals:
        return None
    for col in _RETURN_FOOTER_MONEY_COLS:
        raw_foot = res.footer_totals.get(col)
        if not raw_foot or not str(raw_foot).strip():
            continue
        foot_dec, foot_bad = parse_optional_decimal(raw_foot)
        if foot_bad or foot_dec is None:
            continue
        row_sum = Decimal(0)
        for rec in res.records:
            raw_v = rec.get(col)
            if raw_v is None or not str(raw_v).strip():
                continue
            d_val, d_bad = parse_optional_decimal(raw_v)
            if d_bad or d_val is None:
                return f"退单 {col} 存在无法解析金额({raw_v!r})，无法核平尾行总计"
            row_sum += d_val
        if _fmt_yuan(row_sum) != _fmt_yuan(foot_dec):
            return (
                f"退单 {col} 明细合计({_fmt_yuan(row_sum)})"
                f"与尾行总计({_fmt_yuan(foot_dec)})不一致，"
                "疑存在分页遗漏或截断，已拒认区间覆盖"
            )
    return None


def _record_empty_tail_notice(
    res: TabularReadResult,
    *,
    role: str,
    warnings: list[str],
    diagnostics: list[dict[str, Any]],
) -> None:
    if not res.truncated_empty_tail:
        return
    msg = (
        f"{role}({res.file}) 工作表连续空行超过 2000 行已停止尾部空行扫描，"
        "请确认表格下方无遗漏汇总行或明细"
    )
    warnings.append(msg)
    diagnostics.append(
        {"source": f"{role}({res.file})-空行截断", "status": "warning", "detail": msg}
    )


def _parse_zhoupu_3tier_conv(raw: str | None) -> tuple[Decimal | None, Decimal | None]:
    """解析舟谱三档等式换算（如 '1件=20袋=5kg' -> (big_factor=5, mid_factor=0.25)）。"""
    if raw is None:
        return None, None
    m = _CONV_3TIER_RE.fullmatch(str(raw).strip())
    if not m:
        return None, None
    a, b_a = parse_optional_decimal(m.group(1))
    b, b_b = parse_optional_decimal(m.group(2))
    c, b_c = parse_optional_decimal(m.group(3))
    if b_a or b_b or b_c or a is None or b is None or c is None or a <= 0 or b <= 0 or c <= 0:
        return None, None
    return c / a, c / b


def _parse_zhoupu_conv_factor(raw: str | None) -> Decimal | None:
    """解析舟谱商品档案换算值（纯正数或 '1箱=12瓶' 明确等式），无法确定返回 None。"""
    if raw is None:
        return None
    txt = str(raw).strip()
    if not txt:
        return None
    dec, bad = parse_optional_decimal(txt)
    if not bad and dec is not None and dec > 0:
        return dec
    m = _CONV_EQ_RE.fullmatch(txt)
    if m:
        dec2, bad2 = parse_optional_decimal(m.group(1))
        if not bad2 and dec2 is not None and dec2 > 0:
            return dec2
    return None


def _parse_3tier_group(
    rec: dict[str, Any],
    prefix: str,
) -> tuple[Decimal | None, Decimal | None, Decimal | None, bool, bool]:
    """解析舟谱大/中/小三档库存列，返回 (big, mid, small, has_any, has_bad)。"""
    s_small = _pick_zp_opt(rec, (f"{prefix}（小）", f"{prefix}(小)"))
    s_mid = _pick_zp_opt(rec, (f"{prefix}（中）", f"{prefix}(中)"))
    s_big = _pick_zp_opt(rec, (f"{prefix}（大）", f"{prefix}(大)"))
    d_small, b_small = parse_optional_decimal(s_small)
    d_mid, b_mid = parse_optional_decimal(s_mid)
    d_big, b_big = parse_optional_decimal(s_big)
    has_bad = b_small or b_mid or b_big
    has_any = (d_small is not None) or (d_mid is not None) or (d_big is not None)
    return d_big, d_mid, d_small, has_any, has_bad


def _collapse_3tier_qty(
    big: Decimal | None,
    mid: Decimal | None,
    small: Decimal | None,
    *,
    has_any: bool,
    big_factor: Decimal | None,
    mid_factor: Decimal | None,
) -> tuple[Decimal | None, bool]:
    """按已核实换算关系或纯小档位折算基础单位库存，无换算依据的大/中档一律挂起待核。"""
    if not has_any:
        return None, False
    b = big or Decimal(0)
    m = mid or Decimal(0)
    s = small or Decimal(0)
    if b == 0 and m == 0 and s == 0:
        return Decimal(0), False
    if b == 0 and m == 0:
        return s, False
    if (b == 0 or big_factor is not None) and (m == 0 or mid_factor is not None):
        total = s + (m * (mid_factor or Decimal(0))) + (b * (big_factor or Decimal(0)))
        return total, False
    return None, True


def _pick_zp(rec: dict[str, Any], keys: tuple[str, ...]) -> tuple[str, str]:
    for k in keys:
        if k in rec and rec[k] is not None and str(rec[k]).strip() != "":
            return str(rec[k]).strip(), k
    return "", ""


def _pick_zp_opt(rec: dict[str, Any], keys: tuple[str, ...]) -> str | None:
    """精确区分显式 0（返回 '0'）与缺失/空值（返回 None），严禁把 0 当成假值。"""
    for k in keys:
        if k not in rec:
            continue
        val = rec[k]
        if val is None:
            continue
        s = str(val).strip()
        if s != "":
            return s
    return None
