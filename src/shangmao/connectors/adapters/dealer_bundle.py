"""标准三表抓取产物（sales.csv / inventory.csv / stores.csv）→ 啄客AI StandardPackage 无损转译器。

用于无缝衔接 `fetchers/` 下的 10 大 ERP 自动抓取器与啄客AI 本地 PostgreSQL 入库链路：
- 严格遵守确定性算账与 1 分钱守恒原则（Decimal ROUND_HALF_UP；
  若 `qty × round_cents(price) != amount_cents` 则用 `trade_qty=1, price=amount, base_qty=qty`
  保证总金额精确到分且物理件数不失真）；
- 严格三态（NULL 待核 ≠ 显式 0）：缺成本/缺退货/缺库存均保留 None 并在逐日覆盖度中标 missing；
  显式 0 库存原样保留；缺单价行绝不误判为免费赠品；
- 保留来源计量单位与订单状态（作废/取消单剔除不入账，待财务确认单记 `pending_confirmation` 分列）；
- 自动拆分订单单头（sales_orders）、明细行（sales_order_lines）及退货单（returns + return_lines），
  同行内嵌退货带精确 `order_line_no`，负金额调账与负数退货列均无损拆入退货单；
- 读取并强制执行抓取器契约门禁（`summary.json` `contract_status=blocked` 默认阻断，告警透传）；
- 剥离 contact_name / contact_tel 等个人隐私字段，编码列全部按文本保前导零。
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from shangmao.connectors.adapters._common import (
    _normalize_po_status,
    declared_snapshot_scope,
    extract_ap_snapshot_dict,
    extract_ar_aging_extras,
)
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ontology.discovery_probes import clean_rep_tokens, clean_single_rep_ref

_DATE_RE = re.compile(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})")
_DATETIME_RE = re.compile(
    r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:[T\s]+(\d{1,2}):(\d{1,2})(?::(\d{1,2}))?)?"
)
_TRAILING_DOT_ZERO_RE = re.compile(r"^(\d+)\.0+$")
_SUMMARY_TOKEN_RE = re.compile(
    r"^(合\s*计|总\s*计|小\s*计|汇\s*总|total|subtotal|summary)[:：]?$",
    re.IGNORECASE,
)
_DAMAGED_WH_RE = re.compile(r"(残次|破损|退货|报损|次品|隔离|临期|过期|不良)")
_VAN_WH_RE = re.compile(r"(车销|车库|流动|配送车)")
_VIRTUAL_WH_RE = re.compile(r"(虚拟|在途|中转|账面)")
_ROLE_MAP: dict[str, str] = {
    "terminal": "terminal",
    "终端": "terminal",
    "终端门店": "terminal",
    "零售": "terminal",
    "小店": "terminal",
    "便利店": "terminal",
    "商超": "terminal",
    "sub_distributor": "sub_distributor",
    "二批": "sub_distributor",
    "二批商": "sub_distributor",
    "批发": "sub_distributor",
    "分销": "sub_distributor",
    "chain_hq": "chain_hq",
    "总部": "chain_hq",
    "连锁总部": "chain_hq",
    "walk_in_pool": "walk_in_pool",
    "散客": "walk_in_pool",
    "散客池": "walk_in_pool",
}


@dataclass
class BundleConvertResult:
    """标准三表转译结果（含标准包、行数摘要、覆盖日期与待核披露）。"""

    package: StandardPackage
    files_read: list[str] = field(default_factory=list)
    source_rows: dict[str, int] = field(default_factory=dict)
    date_range: tuple[str | None, str | None] = (None, None)
    disclosures: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    has_cost_data: bool = False
    has_return_data: bool = False


def _clean_code(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    m = _TRAILING_DOT_ZERO_RE.match(s)
    return m.group(1) if m else s


def _parse_date(raw: Any) -> str | None:
    s = str(raw or "").strip()
    if not s:
        return None
    m = _DATE_RE.search(s)
    if not m:
        return None
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    try:
        return date(y, mo, d).isoformat()
    except ValueError:
        return None


def _parse_posted_at(raw: Any, fallback_date: str) -> str:
    s = str(raw or "").strip()
    m = _DATETIME_RE.search(s) if s else None
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        hh = int(m.group(4) or 18)
        mm = int(m.group(5) or 0)
        ss = int(m.group(6) or 0)
        try:
            dt = datetime(y, mo, d, min(23, hh), min(59, mm), min(59, ss))
            return dt.strftime("%Y-%m-%dT%H:%M:%S+08:00")
        except ValueError:
            pass
    return f"{fallback_date}T18:00:00+08:00"


def _parse_decimal_checked(raw: Any) -> tuple[Decimal | None, bool]:
    """三态数值解析：空/占位符返回 (None, False)，会计括号负数转负，非法文本标 bad=True。"""
    if raw is None or isinstance(raw, bool):
        return None, False
    s = str(raw).strip().replace(",", "").replace("¥", "").replace("￥", "").strip()
    if not s or s.lower() in {"none", "null", "nan", "n/a", "-", "--", "—"}:
        return None, False
    if (s.startswith("(") and s.endswith(")")) or (s.startswith("（") and s.endswith("）")):
        inner = s[1:-1].strip()
        if not inner:
            return None, True
        s = f"-{inner}"
    try:
        dec = Decimal(s)
    except InvalidOperation:
        return None, True
    if not dec.is_finite():
        return None, True
    return dec, False


def _parse_decimal(raw: Any) -> Decimal | None:
    dec, _bad = _parse_decimal_checked(raw)
    return dec


def _zhoupu_sales_cost(
    row: dict[str, str], qty: Decimal | None, price: Decimal | None, total: Decimal | None
) -> tuple[Decimal | None, str]:
    """标准列只用于核对。已核价格须能追溯到交易行的基本数量、单位和成本。"""
    source = row.get("data_confidence", "")
    if source == "current_cost_estimate":
        return None, source
    if price is None and total is None:
        return None, "missing_cost"
    if (
        row.get("source_system") != "zhoupu"
        or row.get("source_table") != "toliman_report_sales_detail"
        or not (row.get("source_cost_amount") or row.get("source_cost_price"))
        or not source
    ):
        return None, "missing_evidence"
    base_qty = _parse_decimal(row.get("source_base_qty"))
    if base_qty is None or base_qty <= 0 or qty is None:
        return None, "missing_base_qty"
    if source not in ("financeCostAmount", "baseCostPrice"):
        return None, "unknown_source"
    if not row.get("source_base_unit") or row["source_base_unit"] != row.get("unit_basis"):
        return None, "unit_mismatch"
    if base_qty != base_qty.quantize(Decimal("0.001")):
        return None, "inexact_cost"
    if base_qty != qty:
        return None, "cost_conflict"

    booked = _parse_decimal(row.get("source_cost_amount"))
    unit = _parse_decimal(row.get("source_cost_price"))
    if (booked is None and (source == "financeCostAmount" or row.get("source_cost_amount"))) or (
        unit is None and (source == "baseCostPrice" or row.get("source_cost_price"))
    ):
        return None, "missing_evidence"
    if booked == 0 or unit == 0:
        if booked or unit:
            return None, "cost_conflict"
        return None, "zero_cost"
    if booked is not None:
        if booked != booked.quantize(Decimal("0.01")):
            return None, "inexact_cost"
        if booked != total:
            return None, "cost_conflict"
    if price != unit:
        return None, "cost_conflict"
    if unit is None:
        assert booked is not None
        unit = booked / base_qty
    if unit <= 0:
        return None, "cost_conflict"
    exact_total = base_qty * unit
    if unit != unit.quantize(Decimal("0.01")) or exact_total != exact_total.quantize(
        Decimal("0.01")
    ):
        return None, "inexact_cost"
    if total is not None and total != exact_total:
        return None, "cost_conflict"
    return unit, source


def _is_summary_row(row: dict[str, Any]) -> bool:
    return any(
        _SUMMARY_TOKEN_RE.match(str(row.get(k) or "").strip())
        for k in ("order_id", "order_date", "store_id", "store_name", "sku_id", "sku_name")
    )


def _fmt_price(dec: Decimal) -> str:
    return str(dec.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


def _fmt_cost_price(dec: Decimal) -> str:
    """至少保留 4 位小数（兼容 6.0000 契约），超过 4 位小数的来源成本单价保真不截断。"""
    norm = dec.normalize()
    exp = int(norm.as_tuple().exponent) if isinstance(norm.as_tuple().exponent, int) else 0
    if exp < -4:
        return format(norm, "f")
    return _fmt_price(dec)


def _fmt_yuan(dec: Decimal) -> str:
    return str(dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _fmt_qty(dec: Decimal) -> str:
    norm = dec.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP).normalize()
    text = format(norm, "f")
    return "0" if text in {"-0", "-0.0", "0.0"} else text


def _pack_trade_fields(
    qty: Decimal | None,
    amount: Decimal | None,
    unit_price: Decimal | None,
    unit_label: str,
) -> tuple[str, str, str, str, str]:
    """按 1 分钱守恒原则打包 (trade_unit, trade_qty, trade_unit_price, base_unit, base_qty)。

    规则（与 `zhoupu.py` 完全同源）：
    - 若存在正数量与非负源金额，检验 `qty × round_cents(price) == amount_cents`；
      - 精确相等：保留原始 `qty` 与 `price`；
      - 存在半厘/舍入误差（如 16587 袋 × 0.8550 = 14181.89）：令 `trade_unit=结算(<单位>)`、
        `trade_qty="1"`、`trade_unit_price=_fmt_yuan(amount)`，并保留 `base_qty=_fmt_qty(qty)`，
        保证入库总金额与源单 100% 精确到分且物理动销与成本乘法不失真；
    - 仅金额无数量：使用 `trade_unit="项", trade_qty="1", base_qty="0"`，绝不伪造物理数量 1。
    """
    u = unit_label.strip() or "基本单位"
    if qty is not None and qty > 0:
        if amount is not None and amount >= 0:
            amt_cents = (amount * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            implied_price = amount / qty
            price_cents = (implied_price * Decimal(100)).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
            if qty * price_cents == amt_cents:
                return u, _fmt_qty(qty), _fmt_price(implied_price), u, _fmt_qty(qty)
            return f"结算({u})", "1", _fmt_yuan(amount), u, _fmt_qty(qty)
        if unit_price is not None and unit_price >= 0:
            exact_cents = ((qty * unit_price) * Decimal(100)).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
            rounded_unit_cents = (unit_price * Decimal(100)).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
            if qty * rounded_unit_cents != exact_cents:
                return (
                    f"结算({u})",
                    "1",
                    _fmt_yuan(qty * unit_price),
                    u,
                    _fmt_qty(qty),
                )
            return u, _fmt_qty(qty), _fmt_price(unit_price), u, _fmt_qty(qty)
        return u, _fmt_qty(qty), "0.00", u, _fmt_qty(qty)

    # 无有效物理数量，仅存在金额（费用/调账/汇总额）
    if amount is not None and amount > 0:
        return "项", "1", _fmt_yuan(amount), "项", "0"
    return "项", "0", "0.00", "项", "0"


def _normalize_order_status(raw: str) -> str:
    txt = (raw or "").strip().lower()
    if not txt:
        return "confirmed"
    if any(k in txt for k in ("cancel", "void", "作废", "已取消", "取消", "关闭", "驳回")):
        return "cancelled"
    if any(
        k in txt
        for k in (
            "pending",
            "draft",
            "待审",
            "待审核",
            "待财务",
            "待确认",
            "草稿",
            "未审",
            "未确认",
        )
    ):
        return "pending_confirmation"
    return "confirmed"


def _read_csv_rows(path: Path, *, key_salt: str = "") -> list[dict[str, str]]:
    if not path.is_file():
        return []
    raw_bytes = path.read_bytes()
    text: str | None = None
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            text = raw_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        text = raw_bytes.decode("utf-8", errors="replace")
    from shangmao.ingest.redaction import (
        STRUCTURED_KEY_COLUMNS,
        is_pii_key,
        redact_pii_text,
        redact_structured_key,
    )

    reader = csv.DictReader(text.splitlines())
    raw_fields = reader.fieldnames or []
    # WO-72: 表头 PII / 主键列分类在循环外只算一次，避免 50 万+行 CSV 重复计算千万次
    col_specs: list[tuple[str, str, bool]] = []
    for raw_k in raw_fields:
        if raw_k is None:
            continue
        ks = str(raw_k).strip()
        if is_pii_key(ks):
            continue
        col_specs.append((raw_k, ks, ks.lower() in STRUCTURED_KEY_COLUMNS))
    rows: list[dict[str, str]] = []
    for row in reader:
        if not row:
            continue
        cleaned: dict[str, str] = {}
        has_val = False
        for raw_k, ks, is_struct_key in col_specs:
            raw_v = row.get(raw_k)
            vs = str(raw_v or "").strip() if raw_v else ""
            if not vs:
                cleaned[ks] = ""
                continue
            has_val = True
            if is_struct_key:
                cleaned[ks] = redact_structured_key(vs, salt=key_salt)
            else:
                cleaned[ks] = redact_pii_text(vs)
        if has_val:
            rows.append(cleaned)
    return rows


def _classify_warehouse(name: str) -> tuple[str, bool]:
    if _DAMAGED_WH_RE.search(name):
        return "damaged", False
    if _VAN_WH_RE.search(name):
        return "van", True
    if _VIRTUAL_WH_RE.search(name):
        return "virtual", False
    return "main", True


def _map_customer_role(raw_type: str) -> str:
    cleaned = raw_type.strip()
    if not cleaned:
        return "terminal"
    lowered = cleaned.lower()
    if lowered in _ROLE_MAP:
        return _ROLE_MAP[lowered]
    for kw, role in _ROLE_MAP.items():
        if kw in cleaned:
            return role
    return "terminal"


def _is_true_flag(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    return str(raw or "").strip().lower() in {"1", "true", "yes", "y", "t", "是"}


def _classify_return_kind(
    sources: list[dict[str, str]],
    lines: list[dict[str, Any]],
    disclosures: list[str] | None = None,
) -> str:
    """按整单物理数量与来源单据性质区分真退货、折让和调差。"""
    has_goods_movement = False
    has_price_adjust = False
    explicit_rebate = False
    for source in sources:
        qty = _parse_decimal(source.get("quantity"))
        amount = _parse_decimal(source.get("amount"))
        ret_qty = _parse_decimal(source.get("return_quantity"))
        if (qty is not None and qty < 0) or (ret_qty is not None and ret_qty != 0):
            has_goods_movement = True
        if qty is not None and qty > 0 and amount is not None and amount < 0:
            has_price_adjust = True
        bill_from = str(source.get("bill_from") or "")
        if str(source.get("bill_type") or "").strip() == "4" or any(
            token in bill_from for token in ("折扣", "返利")
        ):
            explicit_rebate = True
    if has_goods_movement:
        if disclosures is not None and (explicit_rebate or has_price_adjust):
            disclosures.append("检测到混合退货折让单据，已按实物退货优先归类")
        return "goods_return"
    if has_price_adjust:
        return "price_adjust"
    all_amount_only = bool(lines) and all(
        line.get("refund_kind") == "amount_only"
        or (_parse_decimal(line.get("base_qty")) == Decimal("0"))
        for line in lines
    )
    if explicit_rebate or all_amount_only:
        return "rebate_discount"
    return "goods_return"


def _compute_bundle_hash(source_system: str, files: list[Path], fallback_day: str | None) -> str:
    hasher = hashlib.sha256()
    hasher.update(f"dealer_bundle:v4:{source_system}\n".encode())
    if fallback_day:
        hasher.update(f"snapshot_date={fallback_day}\n".encode())
    for fp in sorted(files, key=lambda p: p.name):
        hasher.update(fp.name.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(fp.read_bytes())
        hasher.update(b"\n")
    return hasher.hexdigest()


def _load_contract_summaries(
    bundle_dir: Path,
    *,
    allow_corrupt: bool = False,
) -> tuple[list[tuple[str, dict[str, Any]]], list[str]]:
    """读取全部契约报告（summary.json 与 reports/*_contract_check.json），坏文件 Fail-Closed。"""
    warnings: list[str] = []
    loaded: list[tuple[str, dict[str, Any]]] = []
    candidates: list[Path] = [bundle_dir / "summary.json"]
    reports_dir = bundle_dir / "reports"
    if reports_dir.is_dir():
        candidates.extend(sorted(reports_dir.glob("*_contract_check.json")))
    for path in candidates:
        if not path.is_file():
            continue
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            if allow_corrupt:
                warnings.append(f"{path.name} 解析失败（--allow-blocked 放行排障）：{exc}")
                continue
            raise ValueError(
                f"契约校验文件 {path.name} 损坏或无法解析，已 Fail-Closed 阻断入库"
                "（排障可显式传入 --allow-blocked）"
            ) from None
        if not isinstance(obj, dict):
            if allow_corrupt:
                warnings.append(f"{path.name} 非法 JSON 对象（--allow-blocked 放行排障）")
                continue
            raise ValueError(
                f"契约校验文件 {path.name} 结构非法（非 JSON 对象），已 Fail-Closed 阻断入库"
            )
        loaded.append((path.name, obj))
    return loaded, warnings


def build_standard_package_from_dealer_bundle(
    bundle_dir: Path,
    *,
    tenant_id: str,
    source_system: str,
    snapshot_date_fallback: str | None = None,
    allow_blocked: bool = False,
    export_date_range: tuple[str, str] | None = None,
) -> BundleConvertResult:
    """将抓取器产出的标准三表目录转换为可直接入库的 StandardPackage。"""
    # 中科直导与抓取器是同一已登记来源，避免同一系统的别名拆出第二套客户。
    if source_system == "zksr_b2b":
        source_system = "zhongke-b2b"
    sales_path = bundle_dir / "sales.csv"
    inv_path = bundle_dir / "inventory.csv"
    stores_path = bundle_dir / "stores.csv"
    receivables_path = bundle_dir / "receivables.csv"
    payables_path = bundle_dir / "payables.csv"
    payments_path = bundle_dir / "payments.csv"
    purchases_path = bundle_dir / "purchases.csv"
    fees_path = bundle_dir / "fees.csv"
    moves_path = bundle_dir / "inventory_moves.csv"

    core_csvs = [p for p in (sales_path, inv_path, stores_path) if p.is_file()]
    optional_csvs = [
        p
        for p in (
            receivables_path,
            payables_path,
            payments_path,
            purchases_path,
            fees_path,
            moves_path,
        )
        if p.is_file()
    ]
    existing_csvs = [*core_csvs, *optional_csvs]
    if not existing_csvs:
        raise ValueError(
            f"目录 {bundle_dir} 中未找到任何标准抓取产物（sales.csv / inventory.csv / stores.csv）"
        )

    warnings: list[str] = []
    disclosures: list[str] = []
    extra_raw_docs: list[tuple[str, dict[str, Any]]] = []

    # 0. 读取并强制校验全部抓取器契约摘要（防止任一 contract_status=blocked 或坏文件静默穿透入库）
    loaded_summaries, summary_parse_warnings = _load_contract_summaries(
        bundle_dir, allow_corrupt=allow_blocked
    )
    warnings.extend(summary_parse_warnings)
    for src_name, summary_obj in loaded_summaries:
        doc_key = "fetcher_summary" if src_name == "summary.json" else f"contract:{src_name}"
        extra_raw_docs.append((doc_key, summary_obj))
        for w in summary_obj.get("warnings") or []:
            w_txt = str(w).strip()
            if w_txt and w_txt not in warnings:
                warnings.append(w_txt)
        contract_status = str(summary_obj.get("contract_status") or "").strip().lower()
        if contract_status == "blocked":
            block_errs = [str(e) for e in (summary_obj.get("blocking_errors") or []) if str(e)]
            detail = "；".join(block_errs) if block_errs else f"{src_name} 标记数据契约阻断"
            if not allow_blocked:
                raise ValueError(
                    f"抓取产物未通过数据契约门禁（{src_name} contract_status=blocked）：{detail}"
                )
            warnings.append(f"已显式放行 blocked 契约产物（{src_name}）：{detail}")

    from shangmao.ingest.redaction import load_or_create_redaction_secret

    key_salt = f"{load_or_create_redaction_secret()}:{tenant_id}:{source_system}"
    sales_rows = _read_csv_rows(sales_path, key_salt=key_salt)
    inv_rows = _read_csv_rows(inv_path, key_salt=key_salt)
    store_rows = _read_csv_rows(stores_path, key_salt=key_salt)
    receivable_rows = _read_csv_rows(receivables_path, key_salt=key_salt)
    payable_rows = _read_csv_rows(payables_path, key_salt=key_salt)
    payment_rows = _read_csv_rows(payments_path, key_salt=key_salt)
    purchase_rows = _read_csv_rows(purchases_path, key_salt=key_salt)
    fee_rows = _read_csv_rows(fees_path, key_salt=key_salt)
    move_rows = _read_csv_rows(moves_path, key_salt=key_salt)

    if any(w.startswith("fees_fetch_failed") for w in warnings):
        disclosures.append("费用抓取失败，经营费用和费销比待核，银行手续费不能代表全部费用")
    elif source_system == "zhoupu" and fees_path.is_file() and not fee_rows:
        disclosures.append("本批舟谱费用表为 0 行，未提供其他费用的控制数")

    files_read = [p.name for p in existing_csvs]
    source_rows: dict[str, int] = {
        "sales.csv": len(sales_rows),
        "inventory.csv": len(inv_rows),
        "stores.csv": len(store_rows),
    }
    for opt_path, opt_data in (
        (receivables_path, receivable_rows),
        (payables_path, payable_rows),
        (payments_path, payment_rows),
        (purchases_path, purchase_rows),
        (fees_path, fee_rows),
        (moves_path, move_rows),
    ):
        if opt_path.is_file():
            source_rows[opt_path.name] = len(opt_data)

    customers_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    customer_key_by_code: dict[str, tuple[str, str]] = {}
    customer_keys_by_raw_name: dict[str, list[tuple[str, str]]] = {}
    used_display_names: set[str] = set()
    products_by_sku: dict[str, dict[str, Any]] = {}
    warehouses_by_name: dict[str, dict[str, Any]] = {}
    orders_by_doc: dict[str, dict[str, Any]] = {}
    order_lines: list[dict[str, Any]] = []
    returns_by_doc: dict[str, dict[str, Any]] = {}
    return_lines: list[dict[str, Any]] = []
    return_sources_by_doc: dict[str, list[dict[str, str]]] = {}
    deliveries_by_doc: dict[str, dict[str, Any]] = {}
    delivery_doc_by_key: dict[tuple[str, str, str], str] = {}
    delivery_split_seq_by_order: dict[str, int] = {}
    delivery_lines: list[dict[str, Any]] = []
    seen_assign_keys: set[tuple[str, str, str]] = set()
    raw_assignments: list[tuple[str, str, str]] = []
    line_seq_by_order: dict[str, int] = {}
    line_seq_by_return: dict[str, int] = {}
    erp_return_costs_by_doc: dict[str, dict[str, int]] = {}

    inv_warehouses = {
        (r.get("warehouse") or "").strip() for r in inv_rows if (r.get("warehouse") or "").strip()
    }
    default_delivery_wh = next(iter(inv_warehouses)) if len(inv_warehouses) == 1 else "全仓汇总"

    def _ensure_warehouse(raw_name: str) -> str:
        wh_name = raw_name.strip() or "全仓汇总"
        if wh_name not in warehouses_by_name:
            wh_type, is_sellable = _classify_warehouse(wh_name)
            warehouses_by_name[wh_name] = {
                "name": wh_name,
                "warehouse_type": wh_type,
                "is_sellable": is_sellable,
            }
        return wh_name

    def _record_master_assignments(cust_name: str, code: str, raw_reps: str) -> None:
        """仅处理 stores.csv 客户主档中的名义专属业务员（严禁混入 sales.csv 开单人）。"""
        for rep in clean_rep_tokens(raw_reps):
            key = (cust_name, code, rep)
            if key not in seen_assign_keys:
                seen_assign_keys.add(key)
                raw_assignments.append(key)

    min_date: str | None = None
    max_date: str | None = None
    has_cost_data = False
    has_return_data = False
    has_pending_orders = False

    # 按营业日逐日统计覆盖度（严禁 1 行有成本/退货就把整批所有日期标 complete！）
    total_sale_lines_by_date: dict[str, int] = {}
    cost_lines_by_date: dict[str, int] = {}
    return_evidence_lines_by_date: dict[str, int] = {}
    referenced_returns_by_date: dict[str, int] = {}
    missing_return_refs = 0

    def _record_standalone_return(
        item: dict[str, Any],
        source: dict[str, str],
        day: str,
        *,
        has_amount: bool,
        has_verified_cost: bool = False,
    ) -> None:
        nonlocal missing_return_refs
        original = _clean_code(source.get("order_doc_no"))
        if original:
            item["order_doc_no"] = original
            item["order_line_no"] = _clean_code(source.get("order_line_no"))
            item["standalone_return"] = True
            referenced_returns_by_date[day] = referenced_returns_by_date.get(day, 0) + 1
        else:
            missing_return_refs += 1
        total_sale_lines_by_date[day] = total_sale_lines_by_date.get(day, 0) + 1
        if has_amount:
            return_evidence_lines_by_date[day] = return_evidence_lines_by_date.get(day, 0) + 1
        if has_verified_cost:
            cost_lines_by_date[day] = cost_lines_by_date.get(day, 0) + 1

    def _track_date(d: str) -> None:
        nonlocal min_date, max_date
        if min_date is None or d < min_date:
            min_date = d
        if max_date is None or d > max_date:
            max_date = d

    def _ensure_customer(
        code: str,
        name: str,
        *,
        role: str = "terminal",
        route: str = "",
        erp_category_raw: str = "",
    ) -> str:
        """以 (external_code, name) 为规范归并键；缺码显式标 key_quality='name_fallback'。"""
        clean_code = code.strip()
        raw_name = name.strip() or (f"客户_{clean_code}" if clean_code else "未命名客户")
        category_raw = erp_category_raw.strip()[:64]

        if clean_code:
            existing_key = customer_key_by_code.get(clean_code)
            if existing_key is not None:
                existing = customers_by_key[existing_key]
                if not existing.get("route_name") and route:
                    existing["route_name"] = route
                if category_raw and not existing.get("erp_category_raw"):
                    existing["erp_category_raw"] = category_raw
                return str(existing["name"])

            display_name = raw_name
            aliases: list[str] = []
            if display_name in used_display_names:
                # 同名异码客户绝不默默合并：加编码尾缀区分并保留原名别名，交由卡 1 显式确认合并
                display_name = f"{raw_name}（{clean_code}）"
                suffix = 1
                while display_name in used_display_names:
                    suffix += 1
                    display_name = f"{raw_name}（{clean_code}/{suffix}）"
                aliases = [raw_name]
            used_display_names.add(display_name)
            ckey = (clean_code, raw_name)
            customers_by_key[ckey] = {
                "external_code": clean_code,
                "name": display_name,
                "customer_role": role,
                "route_name": route or None,
                "key_quality": "external_code",
                **({"erp_category_raw": category_raw} if category_raw else {}),
                "aliases": aliases,
            }
            customer_key_by_code[clean_code] = ckey
            customer_keys_by_raw_name.setdefault(raw_name, []).append(ckey)
            return display_name

        # 缺失 external_code：若同原名已有唯一已编码主档客户则复用，否则按 name_fallback 建档
        matched_keys = customer_keys_by_raw_name.get(raw_name) or []
        if len(matched_keys) > 1:
            # 保留歧义给统一的客户解析器处理，不新增一个虚假的缺码客户。
            return raw_name
        if len(matched_keys) == 1:
            existing = customers_by_key[matched_keys[0]]
            if not existing.get("route_name") and route:
                existing["route_name"] = route
            if category_raw and not existing.get("erp_category_raw"):
                existing["erp_category_raw"] = category_raw
            return str(existing["name"])

        fb_key = ("", raw_name)
        existing_fb = customers_by_key.get(fb_key)
        if existing_fb is not None:
            if not existing_fb.get("route_name") and route:
                existing_fb["route_name"] = route
            if category_raw and not existing_fb.get("erp_category_raw"):
                existing_fb["erp_category_raw"] = category_raw
            return str(existing_fb["name"])

        display_name = raw_name
        if display_name in used_display_names:
            display_name = f"{raw_name}（缺码）"
        used_display_names.add(display_name)
        fb_code = f"CUST-{hashlib.sha1(raw_name.encode('utf-8')).hexdigest()[:10]}"
        customers_by_key[fb_key] = {
            "external_code": fb_code,
            "name": display_name,
            "customer_role": role,
            "route_name": route or None,
            "key_quality": "name_fallback",
            **({"erp_category_raw": category_raw} if category_raw else {}),
            "aliases": [],
        }
        customer_keys_by_raw_name.setdefault(raw_name, []).append(fb_key)
        return display_name

    def _ensure_product(
        sku: str, name: str, *, category: str = "", unit_cost: Decimal | None = None
    ) -> str:
        fallback_hash = hashlib.sha1((name or "unknown").encode("utf-8")).hexdigest()[:10]
        p_sku = sku.strip() or f"SKU-{fallback_hash}"
        p_name = name.strip() or p_sku
        p_cat = category.strip() or "未分类"
        existing = products_by_sku.get(p_sku)
        if existing is None:
            row: dict[str, Any] = {
                "sku": p_sku,
                "name": p_name,
                "base_category": p_cat,
            }
            if unit_cost is not None and unit_cost > 0:
                row["unit_cost"] = _fmt_price(unit_cost)
            products_by_sku[p_sku] = row
        else:
            if existing["name"] == existing["sku"] and p_name != p_sku:
                existing["name"] = p_name
            if existing["base_category"] == "未分类" and p_cat != "未分类":
                existing["base_category"] = p_cat
            if existing.get("unit_cost") is None and unit_cost is not None and unit_cost > 0:
                existing["unit_cost"] = _fmt_price(unit_cost)
        return p_sku

    # 1. 门店/客户档案（同时提取专属业务员归属 → std_assignments）
    for r in store_rows:
        code = _clean_code(r.get("store_id"))
        name = (r.get("store_name") or "").strip()
        if not code and not name:
            continue
        role = _map_customer_role(r.get("store_type") or "")
        route = (r.get("area") or "").strip()
        c_name = _ensure_customer(
            code,
            name,
            role=role,
            route=route,
            erp_category_raw=r.get("store_type") or "",
        )
        _record_master_assignments(
            c_name, code, r.get("salesperson") or r.get("salesman_name") or ""
        )

    # 2. 销售明细（自动拆单头 + 明细行 + 显式退货行 + 负金额调账）
    skipped_bad_sales = 0
    skipped_summary_sales = 0
    skipped_cancelled_sales = 0
    missing_unit_rows = 0
    missing_price_docs: set[str] = set()
    estimated_cost_lines = 0
    legacy_zhoupu_costs = 0
    unverified_zhoupu_costs = 0
    inline_ret_missing_amt = 0
    malformed_numeric_rows: list[str] = []
    header_conflict_rows: list[str] = []
    cost_conflict_rows: list[str] = []

    zhoupu = source_system == "zhoupu"
    if zhoupu:
        extra_raw_docs.append(("zhoupu_sales_evidence", {"version": 1}))
        explicit_numbers = {r.get("line_no") for r in sales_rows}

    for idx, r in enumerate(sales_rows, start=1):
        if not zhoupu and r.get("data_confidence") == "monthly_summary":
            # 兼容旧桥接文件的月初占位日期；只保留原始月份和客户×商品粒度。
            extra_raw_docs.append(
                (
                    "qince_monthly_report",
                    {
                        "月份": (r.get("period") or r.get("order_date") or "")[:7],
                        "客户编码": r.get("store_id"),
                        "客户名称": r.get("store_name"),
                        "商品编码": r.get("sku_id"),
                        "商品名称": r.get("sku_name"),
                        "数量": r.get("quantity"),
                        "金额": r.get("amount"),
                    },
                )
            )
            continue
        biz_date = _parse_date(r.get("order_date"))
        if biz_date is None:
            if _is_summary_row(r):
                skipped_summary_sales += 1
            else:
                skipped_bad_sales += 1
            continue

        raw_doc = _clean_code(r.get("origin_order_no")) or _clean_code(r.get("order_id"))
        row_status = _normalize_order_status(r.get("order_status") or "")
        if row_status == "cancelled":
            skipped_cancelled_sales += 1
            if raw_doc:
                extra_raw_docs.append(
                    (
                        "sales_cancelled",
                        {
                            "doc_no": raw_doc,
                            "business_date": biz_date,
                            "source_system": source_system,
                            "source_status": r["order_status"],
                        },
                    )
                )
            else:
                warnings.append(f"sales.csv 第 {idx} 行作废单无原单号，无法核销，需人工核对")
            continue
        if row_status == "pending_confirmation":
            has_pending_orders = True

        _track_date(biz_date)

        doc_no = raw_doc or f"{source_system.upper()}-{biz_date}-{idx:06d}"
        line_no = _clean_code(r.get("line_no"))
        line_evidence: dict[str, Any] = {}
        if zhoupu:
            # 销售和同行退货共用定位号，文件位置仅供本包内关联。
            line_evidence = {
                "bundle_row": idx,
                "line_key_kind": "explicit" if line_no else "file_ordinal",
            }
            if not line_no:
                line_no = f"@{idx}"
                while line_no in explicit_numbers:
                    line_no = "@" + line_no

        cust_code = _clean_code(r.get("store_id"))
        cust_name = _ensure_customer(
            cust_code,
            r.get("store_name") or "",
            route=(r.get("area_name") or "").strip(),
            erp_category_raw=r.get("store_group") or "",
        )
        # 严格红线：sales.csv 开单人/制单人绝不污染 std_assignments，只写入订单伴生表
        order_salesman_ref = clean_single_rep_ref(
            r.get("salesman_name") or r.get("salesperson") or ""
        )
        order_creator_ref = clean_single_rep_ref(
            r.get("creator_name") or r.get("operator") or r.get("maker") or r.get("制单人") or ""
        )

        sku_code = _clean_code(r.get("sku_id"))
        sku_name = (r.get("sku_name") or "").strip()
        category = (r.get("category") or r.get("brand") or "").strip()
        unit_label = (
            r.get("unit_basis") or r.get("base_unit") or r.get("trade_unit") or r.get("unit") or ""
        ).strip()
        if not unit_label:
            missing_unit_rows += 1
            unit_label = "基本单位"

        qty, qty_bad = _parse_decimal_checked(r.get("quantity"))
        amount, amt_bad = _parse_decimal_checked(r.get("amount"))
        unit_price, price_bad = _parse_decimal_checked(r.get("unit_price"))
        cost_price, cost_price_bad = _parse_decimal_checked(r.get("cost_price"))
        cost_amount, cost_amt_bad = _parse_decimal_checked(r.get("cost_amount"))
        gross_profit_dec, gp_bad = _parse_decimal_checked(r.get("gross_profit"))
        ret_qty, ret_qty_bad = _parse_decimal_checked(r.get("return_quantity"))
        ret_amt, ret_amt_bad = _parse_decimal_checked(r.get("return_amount"))

        if (
            qty_bad
            or amt_bad
            or price_bad
            or ret_qty_bad
            or ret_amt_bad
            or cost_price_bad
            or cost_amt_bad
            or gp_bad
        ):
            malformed_numeric_rows.append(f"第{idx}行({doc_no})")
            continue

        is_erp_flow_report = (r.get("return_source") or "").strip() == "erp_sales_flow_report"
        row_has_return_evidence = (
            ("return_amount" in r or "return_quantity" in r)
            and (
                bool((r.get("return_amount") or "").strip())
                or bool((r.get("return_quantity") or "").strip())
            )
        ) or is_erp_flow_report

        # 确定成本单价与行总成本（严禁缺成本补 0，单价与总额冲突时标待核）
        resolved_cost: Decimal | None = None
        resolved_cost_amount: Decimal | None = None
        confidence = (r.get("data_confidence") or "").strip()
        estimated_cost = confidence == "current_cost_estimate"
        if zhoupu:
            resolved_cost, cost_evidence = _zhoupu_sales_cost(r, qty, cost_price, cost_amount)
            if resolved_cost is not None and qty is not None and qty > 0:
                resolved_cost_amount = (qty * resolved_cost).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
            if estimated_cost:
                estimated_cost_lines += 1
            elif (
                cost_evidence == "missing_evidence"
                and not confidence
                and r.get("source_table") == "toliman_report_sales_detail"
            ):
                legacy_zhoupu_costs += 1
            elif resolved_cost is None and cost_evidence != "missing_cost" and qty and qty > 0:
                unverified_zhoupu_costs += 1
        elif estimated_cost:
            estimated_cost_lines += 1
        elif cost_price is not None and cost_amount is not None:
            if cost_price <= 0 and cost_amount <= 0:
                pass
            elif cost_price <= 0 or cost_amount <= 0:
                cost_conflict_rows.append(f"第{idx}行({doc_no})")
            elif qty is not None and qty > 0:
                cp_total_cents = int(
                    (qty * cost_price * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
                )
                ca_total_cents = int(
                    (cost_amount * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
                )
                if abs(cp_total_cents - ca_total_cents) > 1:
                    cost_conflict_rows.append(f"第{idx}行({doc_no})")
                else:
                    resolved_cost = cost_price
                    resolved_cost_amount = cost_amount.quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP
                    )
            else:
                resolved_cost = cost_price
                resolved_cost_amount = cost_amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        elif cost_amount is not None and cost_amount > 0:
            resolved_cost_amount = cost_amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if qty is not None and qty > 0:
                total_cents = int(
                    (cost_amount * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
                )
                per_unit_cents = int(
                    ((cost_amount / qty) * Decimal(100)).quantize(
                        Decimal("1"), rounding=ROUND_HALF_UP
                    )
                )
                if (qty * Decimal(per_unit_cents)) == Decimal(total_cents):
                    resolved_cost = Decimal(per_unit_cents) / Decimal(100)
        elif cost_price is not None and cost_price > 0:
            resolved_cost = cost_price
            if qty is not None and qty > 0:
                resolved_cost_amount = (qty * cost_price).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )

        is_verified_erp_row = confidence == "erp_verified"
        if (
            not zhoupu
            and is_verified_erp_row
            and resolved_cost is None
            and resolved_cost_amount is None
        ):
            # 1) 0 实物量正向价差/折扣调整行 或 2) ERP 核实的 0 元 0 成本/0 毛利赠品：成本确定为 0
            if ((qty is None or qty == 0) and amount is not None and amount > 0) or (
                qty is not None
                and qty > 0
                and amount is not None
                and amount == 0
                and (
                    (cost_amount is not None and cost_amount == 0)
                    or (gross_profit_dec is not None and gross_profit_dec == 0)
                )
            ):
                resolved_cost = Decimal("0")
                resolved_cost_amount = Decimal("0.00")
            # 3) 正向销售行未填 cost_amount 但 ERP 同时给出销售额与毛利且差额 > 0：精确还原记账成本
            elif (
                qty is not None
                and qty > 0
                and amount is not None
                and amount > 0
                and gross_profit_dec is not None
            ):
                derived_pos_ca = (amount - gross_profit_dec).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                if derived_pos_ca > 0:
                    resolved_cost_amount = derived_pos_ca
                    tot_c = int(
                        (derived_pos_ca * Decimal(100)).quantize(
                            Decimal("1"), rounding=ROUND_HALF_UP
                        )
                    )
                    per_c = int(
                        ((derived_pos_ca / qty) * Decimal(100)).quantize(
                            Decimal("1"), rounding=ROUND_HALF_UP
                        )
                    )
                    if (qty * Decimal(per_c)) == Decimal(tot_c):
                        resolved_cost = Decimal(per_c) / Decimal(100)

        if resolved_cost is not None or resolved_cost_amount is not None:
            has_cost_data = True

        # 销售行成本绝不写入商品档案默认进价（防止随销售行序漂移库存估值）
        sku = _ensure_product(sku_code, sku_name, category=category)

        # 2a. 负数量或负金额行（含 qty > 0 且 amount < 0 的负调账行）统一拆入退货单
        is_negative_return = (qty is not None and qty < 0) or (amount is not None and amount < 0)
        if is_negative_return:
            has_return_data = True
            r_doc = f"RET-{doc_no}"
            abs_amt = abs(amount) if amount is not None else None
            # qty > 0 且 amount < 0 为金额负调账（不虚构退货件数）；qty < 0 为正常退货
            abs_qty = abs(qty) if (qty is not None and qty < 0) else None
            t_unit, t_qty, t_price, b_unit, b_qty = _pack_trade_fields(
                abs_qty,
                abs_amt,
                abs(unit_price) if unit_price is not None else None,
                unit_label,
            )
            if r_doc not in returns_by_doc:
                returns_by_doc[r_doc] = {
                    "doc_no": r_doc,
                    "business_date": biz_date,
                    "customer_name": cust_name,
                    **({"customer_code": cust_code} if cust_code else {}),
                    "return_status": "confirmed",
                }
            else:
                prev_r = returns_by_doc[r_doc]
                if prev_r["business_date"] != biz_date or prev_r["customer_name"] != cust_name:
                    header_conflict_rows.append(
                        f"第{idx}行({r_doc}: {prev_r['business_date']}/{prev_r['customer_name']}"
                        f" vs {biz_date}/{cust_name})"
                    )
                    continue
            line_seq_by_return[r_doc] = line_seq_by_return.get(r_doc, 0) + 1
            neg_ret_row: dict[str, Any] = {
                "doc_no": r_doc,
                "line_no": line_no if zhoupu else str(line_seq_by_return[r_doc]),
                **line_evidence,
                "sku": sku,
                "trade_unit": t_unit,
                "trade_qty": t_qty,
                "trade_unit_price": t_price,
                "base_unit": b_unit,
                "base_qty": b_qty,
            }
            is_amt_only_ret = abs_qty is None and b_qty == "0" and t_qty != "0"
            if is_amt_only_ret:
                neg_ret_row["refund_kind"] = "amount_only"
                neg_ret_row["received_base_qty"] = "0"
            ret_verified_cost_cents: int | None = None
            if is_amt_only_ret:
                ret_verified_cost_cents = 0
            elif not zhoupu and is_verified_erp_row:
                ret_ca_dec: Decimal | None = None
                if cost_amount is not None and abs(cost_amount) > 0:
                    ret_ca_dec = abs(cost_amount)
                elif (
                    cost_amount is not None
                    and cost_amount == 0
                    and amount is not None
                    and amount == 0
                ):
                    ret_ca_dec = Decimal("0.00")
                elif amount is not None and gross_profit_dec is not None:
                    # 退货行 amount <= 0, gross_profit <= 0，signed_cost <= 0
                    signed_rc = (amount - gross_profit_dec).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP
                    )
                    if signed_rc < 0 or (signed_rc == 0 and amount == 0):
                        ret_ca_dec = abs(signed_rc)
                if ret_ca_dec is not None:
                    ret_verified_cost_cents = int(
                        (ret_ca_dec * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
                    )
                    neg_ret_row["erp_cost_amount_cents"] = ret_verified_cost_cents
                    erp_return_costs_by_doc.setdefault(r_doc, {})[str(neg_ret_row["line_no"])] = (
                        ret_verified_cost_cents
                    )
                    has_cost_data = True
            _record_standalone_return(
                neg_ret_row,
                r,
                biz_date,
                has_amount=abs_amt is not None or unit_price is not None,
                has_verified_cost=(ret_verified_cost_cents is not None),
            )
            return_lines.append(neg_ret_row)
            return_sources_by_doc.setdefault(r_doc, []).append(r)
            continue

        # 2b. 正常销售单头 + 明细行
        sale_qty = qty if qty is not None else Decimal("0")
        current_order_line_no: str | None = None
        has_inline_ret = (ret_qty is not None and ret_qty != 0) or (
            ret_amt is not None and ret_amt != 0
        )

        if sale_qty == 0 and (amount is None or amount == 0):
            if not has_inline_ret:
                continue
        else:
            t_unit, t_qty, t_price, b_unit, b_qty = _pack_trade_fields(
                sale_qty if sale_qty > 0 else None,
                amount,
                unit_price,
                unit_label,
            )
            # 仅当源数据显式标 0 金额或 0 单价且存在正销量时标赠品；缺价行绝不标赠品！
            explicit_zero_price = (amount is not None and amount == 0) or (
                amount is None and unit_price is not None and unit_price == 0
            )
            is_gift = explicit_zero_price and sale_qty > 0
            if amount is None and unit_price is None:
                missing_price_docs.add(doc_no)
                row_status = "pending_confirmation"
                has_pending_orders = True

            posted_iso_order = _parse_posted_at(
                r.get("submit_time") or r.get("order_date"), biz_date
            )
            if doc_no not in orders_by_doc:
                route_name = (r.get("area_name") or "").strip() or None
                order_hdr: dict[str, Any] = {
                    "doc_no": doc_no,
                    "business_date": biz_date,
                    "posted_at": posted_iso_order,
                    "customer_name": cust_name,
                    **({"customer_code": cust_code} if cust_code else {}),
                    "route_name": route_name,
                    "order_status": row_status,
                    **{
                        field: r[field].strip()
                        for field in ("delivery_store_name", "delivery_store_code")
                        if r.get(field)
                    },
                }
                if order_salesman_ref:
                    order_hdr["salesman_ref"] = order_salesman_ref
                if order_creator_ref:
                    order_hdr["creator_ref"] = order_creator_ref
                orders_by_doc[doc_no] = order_hdr
            else:
                prev_hdr = orders_by_doc[doc_no]
                if prev_hdr["business_date"] != biz_date or prev_hdr["customer_name"] != cust_name:
                    header_conflict_rows.append(
                        f"第{idx}行({doc_no}: {prev_hdr['business_date']}/"
                        f"{prev_hdr['customer_name']} vs {biz_date}/{cust_name})"
                    )
                    continue
                if (
                    str(orders_by_doc[doc_no].get("posted_at") or "").endswith("T18:00:00+08:00")
                    and (r.get("submit_time") or "").strip()
                ):
                    orders_by_doc[doc_no]["posted_at"] = posted_iso_order
                if row_status == "pending_confirmation":
                    orders_by_doc[doc_no]["order_status"] = "pending_confirmation"
                if order_salesman_ref and not orders_by_doc[doc_no].get("salesman_ref"):
                    orders_by_doc[doc_no]["salesman_ref"] = order_salesman_ref
                if order_creator_ref and not orders_by_doc[doc_no].get("creator_ref"):
                    orders_by_doc[doc_no]["creator_ref"] = order_creator_ref

            line_seq_by_order[doc_no] = line_seq_by_order.get(doc_no, 0) + 1
            current_order_line_no = line_no or str(line_seq_by_order[doc_no])
            line_row: dict[str, Any] = {
                "doc_no": doc_no,
                "line_no": current_order_line_no,
                "sku": sku,
                "trade_unit": t_unit,
                "trade_qty": t_qty,
                "trade_unit_price": t_price,
                "base_unit": b_unit,
                "base_qty": b_qty,
                "is_free_gift": is_gift,
            }
            if str(r.get("business_attr") or "").strip().lower() == "cx" or _is_true_flag(
                r.get("is_promo")
            ):
                line_row["is_promo_line"] = True
            if zhoupu:
                line_row.update(line_evidence, cost_evidence=cost_evidence)
            elif not line_no:
                line_row["line_key_kind"] = "file_ordinal"
            if resolved_cost is not None:
                line_row["unit_cost"] = _fmt_cost_price(resolved_cost)
            if resolved_cost_amount is not None:
                line_row["cost_amount"] = _fmt_yuan(resolved_cost_amount)
            elif resolved_cost is None and estimated_cost:
                line_row["data_confidence"] = "current_cost_estimate"
                line_row["estimated_unit_cost"] = r.get("cost_price")
            order_lines.append(line_row)

            # 若销售明细自带真实出库时间（如舟谱 stock_time），生成 L2 出库单（std_deliveries）
            # 按 (订单号, 出库日, 仓库) 拆单，避免多仓/分日发货被折叠到首行
            stock_date = _parse_date(r.get("stock_time"))
            if stock_date is not None and row_status == "confirmed" and sale_qty > 0:
                deliv_wh = _ensure_warehouse(
                    (r.get("warehouse") or "").strip() or default_delivery_wh
                )
                d_key = (doc_no, stock_date, deliv_wh)
                posted_iso = _parse_posted_at(r.get("stock_time"), stock_date)
                d_doc = delivery_doc_by_key.get(d_key)
                if d_doc is None:
                    split_seq = delivery_split_seq_by_order.get(doc_no, 0) + 1
                    delivery_split_seq_by_order[doc_no] = split_seq
                    d_doc = f"DLV-{doc_no}" if split_seq == 1 else f"DLV-{doc_no}-{split_seq}"
                    delivery_doc_by_key[d_key] = d_doc
                    deliveries_by_doc[d_doc] = {
                        "doc_no": d_doc,
                        "business_date": stock_date,
                        "posted_at": posted_iso,
                        "sales_order_doc": doc_no,
                        "warehouse_name": deliv_wh,
                    }
                elif posted_iso < str(deliveries_by_doc[d_doc]["posted_at"]):
                    deliveries_by_doc[d_doc]["posted_at"] = posted_iso
                d_line: dict[str, Any] = {
                    "doc_no": d_doc,
                    "line_no": current_order_line_no,
                    "sku": sku,
                    "base_qty": b_qty,
                    "order_doc_no": doc_no,
                    "order_line_no": current_order_line_no,
                    **line_evidence,
                }
                if _parse_date(r.get("sign_time")) is not None:
                    sd_qty = _parse_decimal(r.get("sign_diff_quantity"))
                    # 仅当签收差异数量明确存在（含显式 0）时计算签收量；
                    # 缺失差异列时留空待核，绝不臆造 100% 签收
                    if sd_qty is not None:
                        signed_dec = max(Decimal("0"), sale_qty - abs(sd_qty))
                        d_line["signed_base_qty"] = _fmt_qty(signed_dec)
                delivery_lines.append(d_line)

            total_sale_lines_by_date[biz_date] = total_sale_lines_by_date.get(biz_date, 0) + 1
            if resolved_cost is not None or resolved_cost_amount is not None:
                cost_lines_by_date[biz_date] = cost_lines_by_date.get(biz_date, 0) + 1
            if (row_has_return_evidence or has_inline_ret) and not (
                has_inline_ret
                and ret_qty is not None
                and ret_qty != 0
                and (ret_amt is None or ret_amt == 0)
            ):
                return_evidence_lines_by_date[biz_date] = (
                    return_evidence_lines_by_date.get(biz_date, 0) + 1
                )

        # 2c. 同行内嵌的显式退货列（正数或负数均取绝对值，并带精确 order_line_no）
        if has_inline_ret:
            has_return_data = True
            r_doc = f"RET-{doc_no}"
            r_qty_abs = abs(ret_qty) if (ret_qty is not None and ret_qty != 0) else None
            r_amt_abs = abs(ret_amt) if (ret_amt is not None and ret_amt != 0) else None
            inline_ret_missing_amount = r_qty_abs is not None and r_amt_abs is None
            if inline_ret_missing_amount:
                inline_ret_missing_amt += 1
            rt_unit, rt_qty, rt_price, rb_unit, rb_qty = _pack_trade_fields(
                r_qty_abs,
                r_amt_abs,
                None,
                unit_label,
            )
            ret_status = "pending" if inline_ret_missing_amount else "confirmed"
            if r_doc not in returns_by_doc:
                returns_by_doc[r_doc] = {
                    "doc_no": r_doc,
                    "business_date": biz_date,
                    "customer_name": cust_name,
                    **({"customer_code": cust_code} if cust_code else {}),
                    "return_status": ret_status,
                }
            else:
                prev_r = returns_by_doc[r_doc]
                if prev_r["business_date"] != biz_date or prev_r["customer_name"] != cust_name:
                    header_conflict_rows.append(
                        f"第{idx}行({r_doc}: {prev_r['business_date']}/{prev_r['customer_name']}"
                        f" vs {biz_date}/{cust_name})"
                    )
                    continue
                if ret_status == "pending":
                    returns_by_doc[r_doc]["return_status"] = "pending"
            line_seq_by_return[r_doc] = line_seq_by_return.get(r_doc, 0) + 1
            ret_row: dict[str, Any] = {
                "doc_no": r_doc,
                "line_no": line_no if zhoupu else str(line_seq_by_return[r_doc]),
                **line_evidence,
                "sku": sku,
                "trade_unit": rt_unit,
                "trade_qty": rt_qty,
                "trade_unit_price": rt_price,
                "base_unit": rb_unit,
                "base_qty": rb_qty,
            }
            if r_qty_abs is None and rb_qty == "0" and rt_qty != "0":
                ret_row["refund_kind"] = "amount_only"
                ret_row["received_base_qty"] = "0"
            if current_order_line_no is not None:
                ret_row["order_doc_no"] = doc_no
                ret_row["order_line_no"] = current_order_line_no
            else:
                _record_standalone_return(
                    ret_row, r, biz_date, has_amount=not inline_ret_missing_amount
                )
            return_lines.append(ret_row)
            return_sources_by_doc.setdefault(r_doc, []).append(r)

    return_lines_by_doc: dict[str, list[dict[str, Any]]] = {}
    for return_line in return_lines:
        return_lines_by_doc.setdefault(str(return_line["doc_no"]), []).append(return_line)
    for r_doc, return_header in returns_by_doc.items():
        return_header["return_kind"] = _classify_return_kind(
            return_sources_by_doc.get(r_doc, []),
            return_lines_by_doc.get(r_doc, []),
            disclosures,
        )

    for r_doc_key, r_line_costs in sorted(erp_return_costs_by_doc.items()):
        extra_raw_docs.append(("erp_return_cost", {"doc_no": r_doc_key, "lines": r_line_costs}))
    if missing_return_refs:
        disclosures.append(
            f"{missing_return_refs} 行独立退货未提供原销售单号，保留退货金额，原销售成本待核"
        )
    if any(kind == "qince_monthly_report" for kind, _ in extra_raw_docs):
        disclosures.append("勤策月报仅保留客户与商品发货汇总，不推算日销售和订单数")
    if malformed_numeric_rows:
        raise ValueError(
            f"sales.csv 存在 {len(malformed_numeric_rows)} 行非法数值格式"
            f"（{', '.join(malformed_numeric_rows[:5])}），严禁静默清零或捏造数量"
        )
    if header_conflict_rows:
        raise ValueError(
            f"sales.csv 存在同单号跨门店/跨营业日单头冲突"
            f"（{', '.join(header_conflict_rows[:5])}），已整批拒收，请核对原单号"
        )
    if cost_conflict_rows:
        disclosures.append(
            f"sales.csv 有 {len(cost_conflict_rows)} 行成本单价与总成本冲突"
            f"（{', '.join(cost_conflict_rows[:5])}），对应毛利标待核"
        )
    if skipped_summary_sales:
        disclosures.append(f"sales.csv 已自动过滤 {skipped_summary_sales} 行合计/小计汇总行")
    if inline_ret_missing_amt:
        warnings.append(
            f"sales.csv 有 {inline_ret_missing_amt} 行仅含退货数量缺少退货金额，"
            "已标 pending 待核，不伪造 0 元退货"
        )

    if missing_price_docs:
        warnings.append(
            f"sales.csv 有 {len(missing_price_docs)} 单缺单价及金额，整单待核，"
            f"请补全成交金额（{', '.join(sorted(missing_price_docs)[:5])}）"
        )
    if estimated_cost_lines:
        disclosures.append(
            f"销售中 {estimated_cost_lines} 行成本来自当前进价估算，未作为交易时点已核成本"
        )
    if legacy_zhoupu_costs:
        disclosures.append(
            f"旧版舟谱快照有 {legacy_zhoupu_costs} 行无法区分记账成本与档案进价，成本待核。"
            "请用新版抓取器从销售明细重新生成快照"
        )
    if unverified_zhoupu_costs:
        disclosures.append(
            f"舟谱销售有 {unverified_zhoupu_costs} 行成本缺证、为零或无法逐分核对，未计入已核毛利"
        )
    if skipped_bad_sales:
        warnings.append(f"sales.csv 有 {skipped_bad_sales} 行缺合法营业日期，已跳过未计入")
    if skipped_cancelled_sales:
        warnings.append(
            f"sales.csv 有 {skipped_cancelled_sales} 行作废/取消记录，按来源和原单号核对"
        )
    if has_pending_orders:
        disclosures.append(
            "存在待审批/待财务确认订单，已按 pending_confirmation 状态分列，不混入已确认成交额"
        )
    if missing_unit_rows and sales_rows:
        disclosures.append(
            f"sales.csv 有 {missing_unit_rows} 行未显式标注计量单位，"
            "已按「基本单位」入库（未臆造件/箱换算）"
        )

    # 3. 库存快照（按 (snapshot_date, warehouse_name, sku) 聚合多批次并保留来源金额与最早效期）
    # 实时库存快照默认取今日日期（绝不用历史查询截止日冒充当日盘点）
    default_snap_date = snapshot_date_fallback or date.today().isoformat()
    fallback_day = None
    inv_agg: dict[tuple[str, str, str], dict[str, Any]] = {}
    malformed_inv_rows: list[str] = []
    skipped_inv = False
    for inv_idx, r in enumerate(inv_rows, start=1):
        sku_code = _clean_code(r.get("sku_id"))
        sku_name = (r.get("sku_name") or "").strip()
        if not sku_code and not sku_name:
            skipped_inv = True
            continue
        qty, qty_bad = _parse_decimal_checked(r.get("quantity"))
        unit_cost_raw, uc_bad = _parse_decimal_checked(r.get("unit_cost"))
        total_val_raw, tv_bad = _parse_decimal_checked(r.get("total_value"))
        avail_raw = r.get("available_quantity") if "available_quantity" in r else r.get("available")
        avail_dec, avail_bad = _parse_decimal_checked(avail_raw)
        if qty_bad or uc_bad or tv_bad or avail_bad:
            malformed_inv_rows.append(f"第{inv_idx}行({sku_code or sku_name})")
            continue
        if qty is None:
            skipped_inv = True
            continue

        row_cost_src: str | None = None
        row_book_val: Decimal | None = None
        row_unit_cost: Decimal | None = None
        row_cost_missing = False
        row_cost_conflict = False
        has_uc = unit_cost_raw is not None and unit_cost_raw > 0
        has_tv = total_val_raw is not None and (
            total_val_raw > 0 or (qty < 0 and total_val_raw < 0)
        )
        if has_uc and has_tv and qty != 0:
            assert unit_cost_raw is not None and total_val_raw is not None
            if abs((qty * unit_cost_raw) - total_val_raw) > Decimal("0.015"):
                row_cost_conflict = True
            else:
                row_book_val = total_val_raw
                row_unit_cost = abs(total_val_raw / qty)
                row_cost_src = "snapshot_total"
        elif has_tv:
            assert total_val_raw is not None
            row_book_val = total_val_raw
            row_unit_cost = abs(total_val_raw / qty) if qty != 0 else unit_cost_raw
            row_cost_src = "snapshot_total"
        elif has_uc:
            assert unit_cost_raw is not None
            row_unit_cost = unit_cost_raw
            row_book_val = qty * unit_cost_raw
            row_cost_src = "snapshot_unit"
        elif qty == 0 and total_val_raw is not None and total_val_raw == 0:
            row_book_val = Decimal("0.00")
            row_cost_src = "snapshot_total"
        elif qty != 0:
            row_cost_missing = True

        if row_unit_cost is not None and row_unit_cost > 0:
            has_cost_data = True

        sku = _ensure_product(
            sku_code,
            sku_name,
            category=(r.get("category") or r.get("brand") or "").strip(),
            unit_cost=row_unit_cost,
        )
        wh_name = _ensure_warehouse((r.get("warehouse") or "").strip() or "全仓汇总")
        snap_date = _parse_date(r.get("stocktake_at"))
        if not snap_date:
            snap_date = fallback_day = default_snap_date
        exp_date = _parse_date(r.get("expiry_date"))

        key = (snap_date, wh_name, sku)
        inv_scope = declared_snapshot_scope(r)
        cur = inv_agg.get(key)
        if cur is None:
            inv_agg[key] = {
                "snapshot_date": snap_date,
                "snapshot_scope": inv_scope,
                "warehouse_name": wh_name,
                "sku": sku,
                "on_hand_dec": qty,
                "available_dec": avail_dec,
                "available_missing": avail_dec is None,
                "expiry_date": exp_date,
                "expiry_lots": [],
                "book_value_dec": (
                    None if (row_cost_missing or row_cost_conflict) else row_book_val
                ),
                "has_priced_lot": (
                    not row_cost_missing
                    and not row_cost_conflict
                    and row_book_val is not None
                ),
                "cost_missing": row_cost_missing,
                "cost_conflict": row_cost_conflict,
                "cost_sources": {row_cost_src} if row_cost_src else set(),
            }
        else:
            if cur["snapshot_scope"] != inv_scope:
                cur["snapshot_scope"] = "unknown"
            cur["on_hand_dec"] = cur["on_hand_dec"] + qty
            if avail_dec is None or cur["available_missing"]:
                cur["available_missing"] = True
                cur["available_dec"] = None
            else:
                cur["available_dec"] = cur["available_dec"] + avail_dec
            if exp_date and (cur["expiry_date"] is None or exp_date < cur["expiry_date"]):
                cur["expiry_date"] = exp_date
            if row_cost_conflict:
                cur["cost_conflict"] = True
                cur["book_value_dec"] = None
                cur["has_priced_lot"] = False
            elif row_cost_missing:
                cur["cost_missing"] = True
            elif not cur["cost_conflict"] and row_book_val is not None:
                cur["book_value_dec"] = (cur["book_value_dec"] or Decimal("0")) + row_book_val
                cur["has_priced_lot"] = True
                if row_cost_src:
                    cur["cost_sources"].add(row_cost_src)
        unit_cents = (
            int((row_unit_cost * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            if row_unit_cost is not None and row_unit_cost > 0
            else None
        )
        row_unit_cost_str = (
            _fmt_price(row_unit_cost) if row_unit_cost is not None and row_unit_cost > 0 else None
        )
        lots = inv_agg[key]["expiry_lots"]
        if r.get("expiry_lots"):
            detail = json.loads(r["expiry_lots"])
            if not isinstance(detail, list) or not all(isinstance(x, dict) for x in detail):
                raise ValueError(f"库存 {sku} 批次格式无效")
            remaining = qty
            start_lot = len(lots)
            for lot in detail:
                lot_qty = _parse_decimal(lot.get("on_hand"))
                if lot_qty is None:
                    lot_qty = _parse_decimal(lot.get("available"))
                    if lot_qty is not None:
                        disclosures.append(f"{wh_name}/{sku} 批次仅有可售数量，实物数待核")
                if lot_qty is None or not 0 < lot_qty <= remaining:
                    warnings.append(f"{wh_name}/{sku} 批次数量无效或超过结存，临期数量与货值待核")
                    del lots[start_lot:]
                    remaining = qty
                    break
                remaining -= lot_qty
                lot_avail = _parse_decimal(lot.get("available"))
                lot_uc_yuan_raw = _parse_decimal(lot.get("unit_cost"))
                lot_uc_raw = _parse_decimal(lot.get("unit_cost_cents"))
                if lot_uc_yuan_raw is not None and lot_uc_yuan_raw > 0:
                    lot_uc_str: str | None = _fmt_price(lot_uc_yuan_raw)
                    rounded_uc = int(
                        (lot_uc_yuan_raw * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
                    )
                    lot_uc: int | None = rounded_uc if rounded_uc > 0 else unit_cents
                elif lot_uc_raw is not None and lot_uc_raw > 0:
                    lot_uc = int(lot_uc_raw)
                    lot_uc_str = _fmt_price(lot_uc_raw / Decimal(100))
                else:
                    lot_uc = unit_cents
                    lot_uc_str = row_unit_cost_str
                lot_entry: dict[str, Any] = {
                    "expiry_date": _parse_date(lot.get("expiry_date")),
                    "on_hand": _fmt_qty(lot_qty) if lot.get("on_hand") else None,
                    "available": _fmt_qty(lot_avail) if lot_avail is not None else None,
                    "unit_cost_cents": lot_uc,
                }
                if lot_uc_str is not None:
                    lot_entry["unit_cost"] = lot_uc_str
                lots.append(lot_entry)
            if remaining:
                rem_entry: dict[str, Any] = {"expiry_date": None, "on_hand": _fmt_qty(remaining)}
                if unit_cents is not None:
                    rem_entry["unit_cost_cents"] = unit_cents
                if row_unit_cost_str is not None:
                    rem_entry["unit_cost"] = row_unit_cost_str
                lots.append(rem_entry)
        else:
            single_entry: dict[str, Any] = {
                "expiry_date": None if r.get("stock_basis") == "earliest_expiry_only" else exp_date,
                "on_hand": _fmt_qty(qty),
                "available": _fmt_qty(avail_dec) if avail_dec is not None else None,
                "unit_cost_cents": unit_cents,
            }
            if row_unit_cost_str is not None:
                single_entry["unit_cost"] = row_unit_cost_str
            lots.append(single_entry)

    if malformed_inv_rows:
        raise ValueError(
            f"inventory.csv 存在 {len(malformed_inv_rows)} 行非法数值格式"
            f"（{', '.join(malformed_inv_rows[:5])}），严禁静默丢行或清零"
        )
    if fallback_day:
        disclosures.append(f"库存缺源端盘点日的记录按采集日 {fallback_day} 归档，未核实实盘时间")
    inventory_snapshots: list[dict[str, Any]] = []
    for item in inv_agg.values():
        if not item["expiry_date"]:
            item["expiry_date"] = min(
                (lot["expiry_date"] for lot in item["expiry_lots"] if lot["expiry_date"]),
                default=None,
            )
        snap_row: dict[str, Any] = {
            "snapshot_date": item["snapshot_date"],
            "snapshot_scope": "unknown" if skipped_inv else item["snapshot_scope"],
            "warehouse_name": item["warehouse_name"],
            "sku": item["sku"],
            "on_hand": _fmt_qty(item["on_hand_dec"]),
            "expiry_date": item["expiry_date"],
        }
        if item["cost_conflict"]:
            snap_row["cost_source"] = "conflict"
        elif item["cost_missing"] and item["has_priced_lot"] and item["book_value_dec"] is not None:
            # 同仓同品混有已核价与缺价批次时，保留已知货值并标 partial_lots_sum
            snap_row["book_value"] = _fmt_yuan(item["book_value_dec"])
            snap_row["cost_source"] = "partial_lots_sum"
        elif item["cost_missing"]:
            snap_row["cost_source"] = "missing"
        elif item["book_value_dec"] is not None:
            snap_row["book_value"] = _fmt_yuan(item["book_value_dec"])
            if item["on_hand_dec"] != 0:
                snap_row["unit_cost"] = _fmt_price(
                    abs(item["book_value_dec"] / item["on_hand_dec"])
                )
            srcs = item["cost_sources"]
            snap_row["cost_source"] = (
                "lots_sum"
                if len(item["expiry_lots"]) > 1
                else (next(iter(srcs)) if len(srcs) == 1 else "snapshot_unit")
            )
        if item["expiry_date"]:
            snap_row["expiry_lots"] = item["expiry_lots"]
        if not item["available_missing"] and item["available_dec"] is not None:
            snap_row["available"] = _fmt_qty(item["available_dec"])
        inventory_snapshots.append(snap_row)

    # 3b. 客户应收快照（receivables.csv → std_ar_snapshots，含可选原生账龄/逾期）
    ar_agg: dict[tuple[str, str, str], dict[str, Any]] = {}
    malformed_ar_rows: list[str] = []
    skipped_ar = False
    for ar_idx, r in enumerate(receivable_rows, start=1):
        bal, bal_bad = _parse_decimal_checked(r.get("balance"))
        if bal_bad:
            malformed_ar_rows.append(
                f"第{ar_idx}行({r.get('store_id') or r.get('store_name') or '未知客户'})"
            )
            continue
        if bal is None:
            skipped_ar = True
            continue
        code = _clean_code(r.get("store_id"))
        name = (r.get("store_name") or "").strip()
        if not code and not name:
            skipped_ar = True
            continue
        extras, row_scope, bad_extras = extract_ar_aging_extras(r)
        if bad_extras:
            malformed_ar_rows.append(f"第{ar_idx}行({', '.join(bad_extras[:3])})")
            continue
        c_name = _ensure_customer(code, name, route=(r.get("area_name") or "").strip())
        # 应收快照行上的 salesman_name 不污染 stores 主档归属 std_assignments
        snap_d = _parse_date(r.get("snapshot_date"))
        if not snap_d:
            snap_d = fallback_day = default_snap_date
        ar_key = (snap_d, c_name, code)
        slot = ar_agg.get(ar_key)
        if slot is None:
            ar_agg[ar_key] = {
                "balance": bal,
                "extras": dict(extras),
                "has_aging": bool(extras),
                "aging_mixed": False,
                "scope": row_scope or "unknown",
            }
        else:
            slot["balance"] += bal
            if slot["scope"] != row_scope:
                slot["scope"] = "unknown"
            if bool(extras) != bool(slot["has_aging"]):
                slot["aging_mixed"] = True
            for ek, ev in extras.items():
                slot["extras"][ek] = slot["extras"].get(ek, Decimal("0")) + ev
    if malformed_ar_rows:
        raise ValueError(
            f"receivables.csv 存在 {len(malformed_ar_rows)} 行非法应收或账龄金额格式"
            f"（{', '.join(malformed_ar_rows[:5])}），严禁静默丢行或清零"
        )

    ar_snapshots: list[dict[str, Any]] = []
    for (sd, c_name, code), slot in ar_agg.items():
        ar_item: dict[str, Any] = {
            "snapshot_date": sd,
            "customer_name": c_name,
            **({"customer_code": code} if code else {}),
            "balance": _fmt_yuan(slot["balance"]),
            "snapshot_scope": "unknown" if skipped_ar else slot["scope"],
        }
        if slot["aging_mixed"]:
            ar_item["aging_source"] = "conflict"
        elif slot["extras"]:
            for ek, ev in slot["extras"].items():
                ar_item[ek] = _fmt_yuan(ev)
        ar_snapshots.append(ar_item)

    # 3b2. 供应商应付/预付快照（payables.csv → std_ap_snapshots）
    ap_snapshots: list[dict[str, Any]] = []
    malformed_ap_rows: list[str] = []
    skipped_ap = False
    seen_ap_keys: set[tuple[str, str]] = set()
    for ap_idx, r in enumerate(payable_rows, start=1):
        ap_rec, ap_errs = extract_ap_snapshot_dict(r, default_snapshot_date=default_snap_date)
        if ap_errs:
            malformed_ap_rows.append(f"第{ap_idx}行({', '.join(ap_errs[:3])})")
            continue
        if ap_rec is None:
            skipped_ap = True
            continue
        ap_k = (
            str(ap_rec["snapshot_date"]),
            str(ap_rec.get("supplier_code") or ap_rec["supplier_name"]),
        )
        if ap_k in seen_ap_keys:
            malformed_ap_rows.append(f"第{ap_idx}行(同日同供应商重复:{ap_k[1]})")
            continue
        seen_ap_keys.add(ap_k)
        ap_snapshots.append(ap_rec)
    if skipped_ap:
        for ap in ap_snapshots:
            ap["snapshot_scope"] = "unknown"
    if malformed_ap_rows:
        raise ValueError(
            f"payables.csv 存在 {len(malformed_ap_rows)} 行非法应付金额或重复行"
            f"（{', '.join(malformed_ap_rows[:5])}），严禁静默丢行或清零"
        )

    # 3c. 资金收支明细（payments.csv → std_payments + std_bank_receipts + 银行手续费 fee_items）
    # 按 (原单号, 客户哈希, 账户哈希) 全内容确定性分键，零行序依赖，跨批/部分重跑 100% 幂等。
    payments_agg: dict[str, dict[str, Any]] = {}
    bank_receipts_agg: dict[str, dict[str, Any]] = {}
    fee_items_agg: dict[tuple[str, str], dict[str, Any]] = {}
    non_customer_cashflow_count = 0

    def _accum_fee_item(
        doc_no: str,
        line_no: str,
        biz_date: str,
        charge_type: str,
        amt: Decimal,
        posted_at: str | None = None,
    ) -> None:
        fkey = (doc_no, line_no)
        cur = fee_items_agg.get(fkey)
        if cur is None:
            item: dict[str, Any] = {
                "doc_no": doc_no,
                "line_no": line_no,
                "business_date": biz_date,
                "charge_type": charge_type,
                "amount_dec": amt,
            }
            if posted_at is not None:
                item["posted_at"] = posted_at
            fee_items_agg[fkey] = item
        else:
            cur["amount_dec"] = cur["amount_dec"] + amt
            if posted_at is not None and (
                cur.get("posted_at") is None or posted_at < str(cur["posted_at"])
            ):
                cur["posted_at"] = posted_at

    for r in payment_rows:
        biz_date = _parse_date(r.get("business_date"))
        if biz_date is None:
            continue
        bill_type = (r.get("bill_type") or "").strip().upper()
        if bill_type == "INIT":
            continue
        trader_type = (r.get("trader_type") or "").strip().upper()
        posted_iso = _parse_posted_at(r.get("posted_at"), biz_date)
        inc = _parse_decimal(r.get("income"))
        exp_out = _parse_decimal(r.get("expenditure"))
        fee_amt = _parse_decimal(r.get("fee_amount"))
        acct_name = (r.get("account_name") or "").strip()
        raw_doc = _clean_code(r.get("doc_no"))
        if not raw_doc:
            fb_sig = "|".join(
                [
                    biz_date,
                    bill_type,
                    _clean_code(r.get("trader_id")),
                    (r.get("trader_name") or "").strip(),
                    acct_name,
                    str(inc or ""),
                    str(exp_out or ""),
                    str(fee_amt or ""),
                ]
            )
            raw_doc = f"PAY-{biz_date}-{hashlib.sha1(fb_sig.encode('utf-8')).hexdigest()[:12]}"

        is_customer_receipt = trader_type == "STORE" or (
            not trader_type
            and bill_type in {"CONSUMER_PAID", "CONSUMER_PREPAY", "SALE_RECEIPT", "RECEIPT"}
        )
        if is_customer_receipt and inc is not None and inc > 0:
            c_code = _clean_code(r.get("trader_id"))
            c_name = _ensure_customer(c_code, r.get("trader_name") or "")
            # 资金流水上的 salesman_name 不污染 stores 主档归属 std_assignments

            # 客户与资金账户均使用纯内容哈希入键，彻底消除行序依赖与客户串账风险
            cust_tag = hashlib.sha1((c_code or c_name).encode("utf-8")).hexdigest()[:6]
            if acct_name:
                acct_tag = hashlib.sha1(acct_name.encode("utf-8")).hexdigest()[:6]
                pay_doc = f"{raw_doc}#{cust_tag}@{acct_tag}"
            else:
                pay_doc = f"{raw_doc}#{cust_tag}"

            old_tag = hashlib.sha1(c_name.encode("utf-8")).hexdigest()[:6]
            prior_doc = f"{raw_doc}#{old_tag}" + (f"@{acct_tag}" if acct_name else "")
            cur_pay = payments_agg.get(pay_doc)
            if cur_pay is None:
                payments_agg[pay_doc] = {
                    "doc_no": pay_doc,
                    "business_date": biz_date,
                    "posted_at": posted_iso,
                    "customer_name": c_name,
                    "customer_code": c_code,
                    "prior_doc": prior_doc,
                    "amount_dec": inc,
                }
            else:
                if cur_pay["customer_code"] != c_code:
                    raise ValueError(f"收款单 {raw_doc} 客户编码冲突")
                cur_pay["amount_dec"] = cur_pay["amount_dec"] + inc
                if posted_iso < str(cur_pay["posted_at"]):
                    cur_pay["posted_at"] = posted_iso

            cur_br = bank_receipts_agg.get(pay_doc)
            if cur_br is None:
                bank_receipts_agg[pay_doc] = {
                    "doc_no": pay_doc,
                    "business_date": biz_date,
                    "posted_at": posted_iso,
                    "amount_dec": inc,
                }
            else:
                cur_br["amount_dec"] = cur_br["amount_dec"] + inc
                if posted_iso < str(cur_br["posted_at"]):
                    cur_br["posted_at"] = posted_iso
        elif (exp_out is not None and exp_out != 0) or (inc is not None and inc != 0):
            non_customer_cashflow_count += 1

        if fee_amt is not None and fee_amt != 0:
            f_doc = f"BNKFEE-{raw_doc}"
            f_sig = f"{raw_doc}|{acct_name}|{posted_iso}"
            f_line = hashlib.sha1(f_sig.encode("utf-8")).hexdigest()[:8]
            _accum_fee_item(
                f_doc,
                f_line,
                biz_date,
                "资金手续费",
                fee_amt,
                posted_at=posted_iso,
            )

    payments: list[dict[str, Any]] = [
        {
            "doc_no": item["doc_no"],
            "business_date": item["business_date"],
            "posted_at": item["posted_at"],
            "customer_name": item["customer_name"],
            **({"customer_code": item["customer_code"]} if item["customer_code"] else {}),
            **({"previous_doc_no": item["prior_doc"]}
               if item["prior_doc"] != item["doc_no"] else {}),
            "amount": _fmt_yuan(item["amount_dec"]),
        }
        for _, item in sorted(payments_agg.items())
    ]
    bank_receipts: list[dict[str, Any]] = [
        {
            "doc_no": item["doc_no"],
            "business_date": item["business_date"],
            "posted_at": item["posted_at"],
            "amount": _fmt_yuan(item["amount_dec"]),
        }
        for _, item in sorted(bank_receipts_agg.items())
    ]
    if payments:
        disclosures.append("本批资金流水没有逐单核销分配，收款已单列，核销金额待核")
    if non_customer_cashflow_count > 0:
        disclosures.append(
            f"资金流水含 {non_customer_cashflow_count} 笔非正向客户收款"
            "（客户退款/预付退回或供应商付款），已保留原始留痕；"
            "客户回款表 std_payments 仅统计正向客户收款"
        )

    # 3d. 采购入库（purchases.csv → std_purchase_orders + std_purchase_order_lines）
    # 按 (doc_no, sku, unit_label) 内存聚合后以内容哈希生成 line_no，零行序依赖，跨批幂等。
    po_headers_by_doc: dict[str, dict[str, Any]] = {}
    po_line_agg: dict[tuple[str, str, str], dict[str, Any]] = {}
    skipped_unconfirmed_po_rows = 0

    unconfirmed_states: set[str] = set()
    malformed_po_rows: list[str] = []

    def _accum_po_line(
        doc_no: str,
        sku: str,
        unit_label: str,
        line_qty: Decimal | None,
        line_amt: Decimal | None,
    ) -> None:
        key = (doc_no, sku, unit_label)
        cur = po_line_agg.get(key)
        if cur is None:
            po_line_agg[key] = {
                "doc_no": doc_no,
                "sku": sku,
                "unit_label": unit_label,
                "qty": line_qty if (line_qty is not None and line_qty > 0) else Decimal("0"),
                "amt": line_amt if (line_amt is not None and line_amt >= 0) else None,
            }
        else:
            if line_qty is not None and line_qty > 0:
                cur["qty"] = cur["qty"] + line_qty
            if line_amt is not None and line_amt >= 0:
                cur["amt"] = (cur["amt"] or Decimal("0")) + line_amt

    for po_idx, r in enumerate(purchase_rows, start=1):
        raw_po_bdate = r.get("business_date")
        biz_date = _parse_date(raw_po_bdate)
        if biz_date is None:
            if str(raw_po_bdate or "").strip():
                malformed_po_rows.append(f"第{po_idx}行日期={raw_po_bdate!r}")
            continue
        raw_status = (r.get("po_status") or "").strip()
        po_status = _normalize_po_status(raw_status) if "po_status" in r else "confirmed"
        # 严禁作废/草稿/待审采购计划单混入已确认采购单与采购总额
        if po_status in {"cancelled", "pending", "draft"}:
            skipped_unconfirmed_po_rows += 1
            unconfirmed_states.add(raw_status or "空白")
            if r.get("doc_no"):
                extra_raw_docs.append(
                    (
                        f"purchase_{po_status}",
                        {
                            "doc_no": _clean_code(r["doc_no"]),
                            "business_date": biz_date,
                            "source_system": source_system,
                            "source_status": r.get("po_status"),
                        },
                    )
                )
            continue
        supplier = (r.get("supplier_name") or "").strip() or "未标注供应商"
        wh_po = _ensure_warehouse((r.get("warehouse") or "").strip() or "全仓汇总")
        sku_code = _clean_code(r.get("sku_id"))
        sku_name = (r.get("sku_name") or "").strip()
        if not sku_code and not sku_name:
            continue
        qty, qty_bad = _parse_decimal_checked(r.get("quantity"))
        amt, amt_bad = _parse_decimal_checked(r.get("amount"))
        ret_qty, ret_qty_bad = _parse_decimal_checked(r.get("return_quantity"))
        ret_amt, ret_amt_bad = _parse_decimal_checked(r.get("return_amount"))
        if qty_bad or amt_bad or ret_qty_bad or ret_amt_bad:
            malformed_po_rows.append(f"第{po_idx}行({r.get('doc_no') or sku_name or sku_code})")
            continue
        unit_label = (r.get("unit_basis") or "").strip() or "基本单位"

        implied_cost: Decimal | None = None
        if amt is not None and amt > 0 and qty is not None and qty > 0:
            implied_cost = amt / qty
        sku = _ensure_product(
            sku_code,
            sku_name,
            category=(r.get("category") or r.get("brand") or "").strip(),
            unit_cost=implied_cost,
        )
        raw_po_doc = _clean_code(r.get("doc_no"))
        if not raw_po_doc:
            po_sig = f"{biz_date}|{supplier}|{wh_po}"
            raw_po_doc = f"PO-{biz_date}-{hashlib.sha1(po_sig.encode('utf-8')).hexdigest()[:8]}"

        if (qty is not None and qty > 0) or (amt is not None and amt > 0):
            if raw_po_doc not in po_headers_by_doc:
                po_headers_by_doc[raw_po_doc] = {
                    "doc_no": raw_po_doc,
                    "business_date": biz_date,
                    "supplier_name": supplier,
                    "is_reversal": False,
                    "po_status": po_status,
                }
            _accum_po_line(raw_po_doc, sku, unit_label, qty, amt)

        if (ret_qty is not None and ret_qty != 0) or (ret_amt is not None and ret_amt != 0):
            rev_doc = f"PORET-{raw_po_doc}"
            if rev_doc not in po_headers_by_doc:
                po_headers_by_doc[rev_doc] = {
                    "doc_no": rev_doc,
                    "business_date": biz_date,
                    "supplier_name": supplier,
                    "is_reversal": True,
                    "po_status": po_status,
                }
            _accum_po_line(
                rev_doc,
                sku,
                unit_label,
                abs(ret_qty) if (ret_qty is not None and ret_qty != 0) else None,
                abs(ret_amt) if (ret_amt is not None and ret_amt != 0) else None,
            )

    po_lines: list[dict[str, Any]] = []
    for (p_doc, p_sku, p_unit), item in sorted(po_line_agg.items()):
        pt_unit, pt_qty, pt_price, pb_unit, pb_qty = _pack_trade_fields(
            item["qty"] if item["qty"] > 0 else None,
            item["amt"],
            None,
            p_unit,
        )
        l_hash = hashlib.sha1(f"{p_doc}|{p_sku}|{p_unit}".encode()).hexdigest()[:10]
        po_lines.append(
            {
                "doc_no": p_doc,
                "line_no": l_hash,
                "sku": p_sku,
                "trade_unit": pt_unit,
                "trade_qty": pt_qty,
                "trade_unit_price": pt_price,
                "base_unit": pb_unit,
                "base_qty": pb_qty,
            }
        )

    if malformed_po_rows:
        raise ValueError(
            f"purchases.csv 存在 {len(malformed_po_rows)} 行非法数值/日期格式"
            f"（{', '.join(malformed_po_rows[:5])}），严禁静默清零"
        )
    if skipped_unconfirmed_po_rows > 0:
        warnings.append(f"未计入已确认采购的原状态：{'、'.join(sorted(unconfirmed_states))}")
        disclosures.append(
            f"purchases.csv 有 {skipped_unconfirmed_po_rows} 行草稿/待审/作废采购计划，"
            "已剔除未计入已确认采购单与采购总额"
        )
    if po_headers_by_doc and any(d.startswith(("ZP-PO-", "PO-")) for d in po_headers_by_doc):
        disclosures.append(
            "采购数据按「营业日 × 供应商 × 仓库」汇总入库（总采购金额与商品数量 100% 精确对账，"
            "采购单笔数口径为日批次单数，不等同原始 ERP 单据张数）"
        )

    # 3e. 经营费用支出（fees.csv → std_fee_items；未归属单品者不强行均摊，同键聚合零行序依赖）
    parsed_fees = [(r, _parse_decimal(r.get("amount"))) for r in fee_rows]
    if source_system == "zhoupu" and any(amt is None for _, amt in parsed_fees):
        issue = "舟谱费用金额缺失或格式无效，本批经营费用与费销比待核"
        disclosures.append(issue)
        warning = f"fees_fetch_failed: {issue}"
        warnings.append(warning)
        extra_raw_docs.append(("fee_import_check", {"warnings": [warning]}))
        parsed_fees.clear()
    elif source_system == "zhoupu" and parsed_fees and not loaded_summaries:
        # 纯 CSV 包补齐费用后，也可解除同期间上批的金额缺失告警。
        extra_raw_docs.append(("fee_import_check", {"standard_rows": {"fees": len(fee_rows)}}))
    for r, amt in parsed_fees:
        biz_date = _parse_date(r.get("business_date"))
        if biz_date is None or amt is None or amt == 0:
            continue
        charge_type = (
            (r.get("charge_type") or "").strip()
            or (r.get("bill_type_name") or "").strip()
            or "经营费用"
        )
        cparty = (r.get("counterparty") or "").strip()
        fee_sig = f"{biz_date}|{charge_type}|{cparty}"
        fee_hash = hashlib.sha1(fee_sig.encode("utf-8")).hexdigest()[:10]
        f_doc = _clean_code(r.get("doc_no")) or f"FEE-{biz_date}-{fee_hash}"
        f_line = _clean_code(r.get("line_no")) or fee_hash
        _accum_fee_item(f_doc, f_line, biz_date, charge_type, amt)

    fee_items: list[dict[str, Any]] = []
    for _fkey, item in sorted(fee_items_agg.items()):
        if item["amount_dec"] == 0:
            continue
        row_out: dict[str, Any] = {
            "doc_no": item["doc_no"],
            "line_no": item["line_no"],
            "business_date": item["business_date"],
            "charge_type": item["charge_type"],
            "amount": _fmt_yuan(item["amount_dec"]),
        }
        if item.get("posted_at") is not None:
            row_out["posted_at"] = item["posted_at"]
        fee_items.append(row_out)

    # 3f. 库存盘盈盘亏/调整异动（inventory_moves.csv → std_inventory_moves）
    inventory_moves: list[dict[str, Any]] = []
    seen_move_keys: set[tuple[str, str]] = set()
    _MOVE_KIND_ALIASES: dict[str, str] = {
        "opening": "opening",
        "期初": "opening",
        "purchase_in": "purchase_in",
        "采购入库": "purchase_in",
        "purchase_return": "purchase_return",
        "采购退货": "purchase_return",
        "shipment": "shipment",
        "出库": "shipment",
        "发货": "shipment",
        "sale_return": "sale_return",
        "销售退货": "sale_return",
        "transfer": "transfer",
        "调拨": "transfer",
        "移库": "transfer",
        "仓间调拨": "transfer",
        "adjust": "adjust",
        "调整": "adjust",
        "盘盈": "adjust",
        "盘亏": "adjust",
    }
    for move_idx, r in enumerate(move_rows, start=1):
        raw_bdate = r.get("business_date")
        biz_date = _parse_date(raw_bdate)
        if biz_date is None and str(raw_bdate or "").strip():
            raise ValueError(f"inventory_moves.csv 第{move_idx}行营业日期格式非法: {raw_bdate!r}")
        qty, qty_bad = _parse_decimal_checked(r.get("quantity"))
        if qty_bad:
            raise ValueError(
                f"inventory_moves.csv 第{move_idx}行数量格式非法: {r.get('quantity')!r}"
            )
        _, move_cost_bad = _parse_decimal_checked(r.get("cost_amount"))
        if move_cost_bad:
            raise ValueError(
                f"inventory_moves.csv 第{move_idx}行成本金额格式非法: {r.get('cost_amount')!r}"
            )
        if biz_date is None or qty is None or qty == 0:
            continue
        sku_code = _clean_code(r.get("sku_id"))
        sku_name = (r.get("sku_name") or "").strip()
        if not sku_code and not sku_name:
            continue
        sku = _ensure_product(
            sku_code,
            sku_name,
            category=(r.get("category") or r.get("brand") or "").strip(),
        )
        raw_kind = (r.get("move_kind") or "adjust").strip()
        move_kind = _MOVE_KIND_ALIASES.get(raw_kind.lower())
        if move_kind is None:
            raise ValueError(
                f"inventory_moves.csv 第{move_idx}行不支持的异动类型 {raw_kind!r}，"
                "严禁降级计入盘盈/盘亏"
            )
        direction = (r.get("direction") or "").strip().lower()
        if not direction:
            if raw_kind == "盘盈":
                direction = "gain"
            elif raw_kind == "盘亏":
                direction = "loss"
            else:
                direction = "gain" if qty > 0 else "loss"

        from_wh: str | None = None
        to_wh: str | None = None
        if move_kind == "transfer":
            raw_from = (
                r.get("from_warehouse") or r.get("out_warehouse") or r.get("source_warehouse") or ""
            ).strip()
            raw_to = (
                r.get("to_warehouse") or r.get("in_warehouse") or r.get("target_warehouse") or ""
            ).strip()
            if not raw_from or not raw_to or raw_from == raw_to:
                raise ValueError(
                    f"inventory_moves.csv 第{move_idx}行调拨必须提供互异的调出仓与调入仓"
                    f"（收到 from={raw_from!r}, to={raw_to!r}）"
                )
            from_wh = _ensure_warehouse(raw_from)
            to_wh = _ensure_warehouse(raw_to)
            wh_name = from_wh
        else:
            wh_name = _ensure_warehouse((r.get("warehouse") or "").strip() or "全仓汇总")
            if move_kind in {"opening", "purchase_in", "sale_return"}:
                to_wh = wh_name
            elif move_kind in {"shipment", "purchase_return"}:
                from_wh = wh_name
            else:
                if direction in {"gain", "in", "盘盈"}:
                    to_wh = wh_name
                else:
                    from_wh = wh_name

        wh_sig = hashlib.sha1(wh_name.encode("utf-8")).hexdigest()[:8]
        m_doc = _clean_code(r.get("doc_no")) or f"ADJ-{biz_date}-{wh_sig}"
        m_src = _clean_code(r.get("source_doc_no")) or m_doc
        m_line = _clean_code(r.get("line_no")) or f"{direction}-{sku}"
        base_m_line = m_line
        m_seq = 1
        while (m_doc, m_line) in seen_move_keys:
            m_seq += 1
            m_line = f"{base_m_line}-{m_seq}"
        seen_move_keys.add((m_doc, m_line))
        inventory_moves.append(
            {
                "doc_no": m_doc,
                "line_no": m_line,
                "business_date": biz_date,
                "source_doc_no": m_src,
                "move_kind": move_kind,
                "sku": sku,
                "base_qty": _fmt_qty(abs(qty)),
                "from_warehouse": from_wh,
                "to_warehouse": to_wh,
            }
        )

    assign_valid_from = min_date or date.today().isoformat()
    assignments: list[dict[str, Any]] = [
        {
            "customer_name": c_name,
            **({"customer_code": code} if code else {}),
            "rep_user_id": rep,
            "product_line_id": "ALL",
            "valid_from": assign_valid_from,
            "assignment_source": "erp_master",
            "provenance": "stores_master",
        }
        for c_name, code, rep in raw_assignments
    ]

    # 4. 组装 StandardPackage 表与逐营业日覆盖度/待核披露
    tables: dict[str, list[dict[str, Any]]] = {}
    if customers_by_key:
        tables["customers"] = list(customers_by_key.values())
    if assignments:
        tables["assignments"] = assignments
    if products_by_sku:
        tables["products"] = list(products_by_sku.values())
    if warehouses_by_name:
        tables["warehouses"] = list(warehouses_by_name.values())
    if orders_by_doc:
        tables["sales_orders"] = list(orders_by_doc.values())
    if order_lines:
        tables["sales_order_lines"] = order_lines
    if deliveries_by_doc:
        tables["deliveries"] = list(deliveries_by_doc.values())
    if delivery_lines:
        tables["delivery_lines"] = delivery_lines
    if returns_by_doc:
        tables["returns"] = list(returns_by_doc.values())
    if return_lines:
        tables["return_lines"] = return_lines
    if inventory_snapshots:
        tables["inventory_snapshots"] = inventory_snapshots
    if ar_snapshots:
        tables["ar_snapshots"] = ar_snapshots
    if ap_snapshots:
        tables["ap_snapshots"] = ap_snapshots
    if payments:
        tables["payments"] = payments
    if bank_receipts:
        tables["bank_receipts"] = bank_receipts
    if po_headers_by_doc:
        tables["purchase_orders"] = list(po_headers_by_doc.values())
    if po_lines:
        tables["purchase_order_lines"] = po_lines
    if fee_items:
        tables["fee_items"] = fee_items
    if inventory_moves:
        tables["inventory_moves"] = inventory_moves

    if not tables and not any(
        kind
        in {
            "sales_cancelled",
            "purchase_cancelled",
            "purchase_pending",
            "purchase_draft",
            "qince_monthly_report",
        }
        for kind, _ in extra_raw_docs
    ):
        raise ValueError("抓取产物中无任何可入库的有效业务行（sales/inventory/stores 均为空）")

    coverage: list[dict[str, Any]] = []
    covered_dates = sorted(
        {
            str(r["business_date"])[:10]
            for tbl_k in ("sales_orders", "returns")
            for r in tables.get(tbl_k, [])
            if r.get("business_date")
        }
    )
    any_missing_cost_day = False
    any_missing_return_day = False
    for bd in covered_dates:
        day_total = total_sale_lines_by_date.get(bd, 0)
        day_ret = return_evidence_lines_by_date.get(bd, 0)
        day_cost = cost_lines_by_date.get(bd, 0)

        ret_complete = day_total > 0 and day_ret >= day_total
        cost_complete = day_total > 0 and day_cost >= day_total
        if not ret_complete:
            any_missing_return_day = True
        if not cost_complete:
            any_missing_cost_day = True

        if day_total > 0 or skipped_bad_sales > 0:
            # 销售循环中除作废单/空零行外，任何缺合法营业日期的行都会计入 skipped_bad_sales；
            # 只要全批存在缺日期跳行即保守将各日 sales_lines 标为 missing（防漏单误判完整）
            sales_lines_ok = skipped_bad_sales == 0
            coverage.append(
                {
                    "domain": "sales_lines",
                    "business_date": bd,
                    "status": "complete" if sales_lines_ok else "missing",
                    "reason": (
                        f"auto_fetch:{source_system} 该营业日已导入逐行销售商品明细"
                        if sales_lines_ok
                        else (
                            f"auto_fetch:{source_system} 存在 {skipped_bad_sales} 行缺合法营业日期"
                            "被跳过，销售明细覆盖标待核"
                        )
                    ),
                }
            )
        coverage.append(
            {
                "domain": "returns",
                "business_date": bd,
                "status": "complete" if ret_complete else "missing",
                "reason": (
                    f"auto_fetch:{source_system} 该营业日逐行提供售后/退货口径"
                    if ret_complete
                    else (
                        f"auto_fetch:{source_system} 该营业日退货覆盖不全"
                        f"（{day_ret}/{day_total}），标待核"
                    )
                ),
            }
        )
        coverage.append(
            {
                "domain": "cost",
                "business_date": bd,
                "status": "complete" if cost_complete else "missing",
                "reason": (
                    f"auto_fetch:{source_system} 该营业日逐行提供记账成本价"
                    if cost_complete
                    else (
                        f"auto_fetch:{source_system} 该营业日成本覆盖不全"
                        f"（{day_cost}/{day_total}），毛利标待核"
                    )
                ),
            }
        )
        # 独立退货只可冲回已核实的原销售成本，待入库核对原行后确认覆盖。
        if not cost_complete and day_cost + referenced_returns_by_date.get(bd, 0) == day_total:
            coverage[-1]["check_return_cost"] = True

    if export_date_range is not None and skipped_bad_sales == 0:
        try:
            rng_start = date.fromisoformat(export_date_range[0][:10])
            rng_end = date.fromisoformat(export_date_range[1][:10])
        except ValueError:
            rng_start = date.max
            rng_end = date.min
        covered_set = set(covered_dates)
        ret_gapless = (not any_missing_return_day) and bool(covered_dates)
        cur_day = rng_start
        while cur_day <= rng_end:
            bd_iso = cur_day.isoformat()
            if bd_iso not in covered_set:
                coverage.append(
                    {
                        "domain": "sales_lines",
                        "business_date": bd_iso,
                        "status": "complete",
                        "reason": (
                            f"auto_fetch:{source_system} 该营业日（抓取窗口 "
                            f"{rng_start.isoformat()}..{rng_end.isoformat()}）确认无新增销售行"
                        ),
                    }
                )
                if ret_gapless:
                    coverage.append(
                        {
                            "domain": "returns",
                            "business_date": bd_iso,
                            "status": "complete",
                            "reason": (
                                f"auto_fetch:{source_system} 该营业日（抓取窗口 "
                                f"{rng_start.isoformat()}..{rng_end.isoformat()}）确认无退货行"
                            ),
                        }
                    )
            cur_day += timedelta(days=1)

    if referenced_returns_by_date:
        disclosures.append("独立退货仅按唯一匹配的原销售行冲回成本，原单缺失或关联冲突时成本待核")
    if not has_cost_data and order_lines:
        disclosures.append("本批销售明细缺少可核实的交易成本，无法据此确认毛利与毛利率")
    elif any_missing_cost_day and any(
        "unit_cost" not in line and "cost_amount" not in line for line in order_lines
    ):
        disclosures.append("部分营业日存在缺成本销售行，对应期间毛利将按缺口标「待核」（NULL ≠ 0）")
    if any_missing_return_day and orders_by_doc:
        disclosures.append(
            "部分或全部营业日缺少完整售后/退货证据，对应期间销退与净销售将标「待核」"
        )
    if not inventory_snapshots:
        disclosures.append("本次未抓到库存快照行，库存总额与临期预警暂为「待核」（绝不补 0）")

    pkg = StandardPackage(
        tenant_id=tenant_id,
        batch_hash=_compute_bundle_hash(source_system, existing_csvs, fallback_day),
        data_cutoff_at=datetime.now(UTC).isoformat(),
        exporter_name=f"auto_fetch:{source_system}",
        tables=tables,
        source_system=source_system,
        coverage=coverage,
        extra_raw_docs=extra_raw_docs,
    )
    return BundleConvertResult(
        package=pkg,
        files_read=files_read,
        source_rows=source_rows,
        date_range=(min_date, max_date),
        disclosures=disclosures,
        warnings=warnings,
        has_cost_data=has_cost_data,
        has_return_data=has_return_data,
    )
