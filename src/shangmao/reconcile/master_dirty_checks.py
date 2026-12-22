"""8 类主数据高频脏点扫描（V2-WO-01 Part B）。

脏点不清洗，指标必失真：换算缺失会把件当瓶算、一码多品会把同品拆成两品、
离职遗留客户会变成无人认领的坏账。扫描支持两种输入：
- scan_master_dirty_db：真实 PostgreSQL（在调用者 RLS 会话内逐表 savepoint 隔离，权限受限记披露）；
- scan_master_dirty_snapshot：离线字典快照（探针与纯单测用）。

纪律：
- 任一表不可访问时，显式写入 `disclosures` 并跳过依赖该表的检查，绝不误报或静默报平安；
- md_05 严格区分"历史归属全部过期（离职遗留 -> BLOCKING）"与"从未建归属记录（降级 HIGH + 披露）"，
  且订单与应收统一按结算主体归并（与 sf_01 同口径）；
- 输出按 (severity_rank, -affected_amount_cents) 排出价值优先待办。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from shangmao.auth.viewer import FINANCE_ROLES
from shangmao.money import round_cents_decimal
from shangmao.reconcile.snapshots import snapshot_filter

RECENT_DAYS = 90
_HOUSE_ACCOUNT_ROLES: frozenset[str] = frozenset({"chain_hq", "hq", "direct", "house_account"})


class DirtySeverity(str, Enum):
    BLOCKING = "blocking"
    HIGH = "high"
    MEDIUM = "medium"


_SEVERITY_RANK: dict[DirtySeverity, int] = {
    DirtySeverity.BLOCKING: 0,
    DirtySeverity.HIGH: 1,
    DirtySeverity.MEDIUM: 2,
}

MASTER_DIRTY_CHECKS: tuple[tuple[str, DirtySeverity, str, str], ...] = (
    (
        "md_01_pack_conversion_missing",
        DirtySeverity.HIGH,
        "订单行双单位但缺已确认换算",
        "补录并确认 ont_product_packs 换算关系，回补 base_qty",
    ),
    (
        "md_02_multi_sku_single_barcode",
        DirtySeverity.HIGH,
        "同一条码对应多个 SKU",
        "一物一码：拆分条码或合并归一 SKU",
    ),
    (
        "md_03_unit_price_3x_mismatch",
        DirtySeverity.HIGH,
        "同 SKU 非赠品单价 3 倍以上离散",
        "核对件/箱单位混用，统一计价单位",
    ),
    (
        "md_04_spec_family_unmerged",
        DirtySeverity.MEDIUM,
        "同品多规格疑似未归族",
        "确认是否同一商品族，必要时归一",
    ),
    (
        "md_05_terminated_rep_orphan_customer",
        DirtySeverity.BLOCKING,
        "离职业务员遗留客户无人接管",
        "指派接管业务员或转入公共池，冻结新增授信",
    ),
    (
        "md_06_duplicate_customer_candidate",
        DirtySeverity.MEDIUM,
        "客户疑似重复建档",
        "人工合并或拆分客户档案",
    ),
    (
        "md_07_missing_payment_term_or_role",
        DirtySeverity.MEDIUM,
        "活跃客户缺账期或客户角色",
        "补录 payment_term_days 与 customer_role",
    ),
    (
        "md_08_expired_policy_still_transacting",
        DirtySeverity.HIGH,
        "过期政策仍被订单引用",
        "停用过期政策并追补核对费用",
    ),
)

_CHECK_META = {c[0]: c for c in MASTER_DIRTY_CHECKS}

_CHECK_REQUIRED_TABLES: dict[str, tuple[str, ...]] = {
    "md_01_pack_conversion_missing": ("products", "packs", "sales_order_lines"),
    "md_02_multi_sku_single_barcode": ("packs",),
    "md_03_unit_price_3x_mismatch": ("products", "sales_order_lines"),
    "md_04_spec_family_unmerged": ("products",),
    "md_05_terminated_rep_orphan_customer": (
        "customers",
        "sales_orders",
        "sales_order_lines",
        "assignments",
        "ar_snapshots",
    ),
    "md_06_duplicate_customer_candidate": ("customers",),
    "md_07_missing_payment_term_or_role": (
        "customers",
        "sales_orders",
        "sales_order_lines",
        "ar_snapshots",
    ),
    "md_08_expired_policy_still_transacting": ("policies", "sales_order_lines"),
}


@dataclass(frozen=True)
class DirtyFinding:
    check_id: str
    severity: DirtySeverity
    entity_type: str
    entity_key: str
    detail: str
    affected_amount_cents: int
    remediation_action: str


@dataclass(frozen=True)
class DirtyCheckReport:
    findings: list[DirtyFinding]
    blocking_count: int
    todo_ranked: list[DirtyFinding]
    disclosures: list[str] = field(default_factory=list)
    unconfirmed_checks: tuple[str, ...] = ()
    data_complete: bool = True


def build_dirty_check_report(
    findings: list[DirtyFinding],
    *,
    disclosures: list[str] | None = None,
    unconfirmed_checks: Sequence[str] | None = None,
    data_complete: bool = True,
) -> DirtyCheckReport:
    """按（严重级、金额降序）排出价值优先待办；同序保持发现顺序。"""
    ranked = sorted(
        findings, key=lambda f: (_SEVERITY_RANK[f.severity], -f.affected_amount_cents)
    )
    blocking = sum(1 for f in findings if f.severity is DirtySeverity.BLOCKING)
    unconf = tuple(unconfirmed_checks or ())
    return DirtyCheckReport(
        findings=findings,
        blocking_count=blocking,
        todo_ranked=ranked,
        disclosures=list(disclosures or []),
        unconfirmed_checks=unconf,
        data_complete=bool(data_complete) and len(unconf) == 0,
    )


def _to_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_text(value: Any) -> str | None:
    if value is None:
        return None
    text_value = str(value).strip()
    return text_value or None


def _to_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in ("false", "0", "no", "off", "n", ""):
            return False
        if norm in ("true", "1", "yes", "on", "y"):
            return True
    return False


_CUST_NAME_CLEAN_RE = re.compile(
    r"[\s()（）【】\[\]《》〈〉、，,。.．·:：;；!！?？'\"“”‘’\-—_/\\]+"
)

_SPEC_UNIT_TOKENS = (
    "毫升", "千克", "公斤", "箱装", "听装", "ml", "克", "kg", "瓶", "箱", "听",
    "支", "袋", "包", "罐", "桶", "盒", "个", "只", "提", "升", "g", "l",
)
_SPEC_CLEAN_RE = re.compile(
    "|".join(_SPEC_UNIT_TOKENS) + r"|[\d\s.,，、×*()（）\-]+",
    re.IGNORECASE,
)


def _customer_name_key(name: str) -> str:
    return _CUST_NAME_CLEAN_RE.sub("", name)


def _spec_family_key(name: str) -> str:
    return _SPEC_CLEAN_RE.sub("", name).casefold()


def _load_db_snapshot(
    session: Session, tenant_id: str, as_of_date: date
) -> tuple[dict[str, list[dict[str, Any]]], set[str], list[str]]:
    """逐表 savepoint 隔离读取最小列集；权限受限记披露并标记不可达表（Opus P1-8）。"""
    queries: dict[str, str] = {
        "customers": """
            SELECT customer_id, name, billing_customer_id, platform_store_id,
                   payment_term_days, customer_role
            FROM std_customers WHERE tenant_id = :t
        """,
        "products": """
            SELECT product_id, sku, name FROM std_products WHERE tenant_id = :t
        """,
        "packs": """
            SELECT pack_key, canonical_sku, unit_name, base_unit, units_per_trade,
                   gtin, status, valid_from, valid_to
            FROM ont_product_packs WHERE tenant_id = :t
        """,
        "sales_orders": """
            SELECT order_id, doc_no, business_date, billing_customer_id,
                   delivery_store_id, is_reversal
            FROM std_sales_orders WHERE tenant_id = :t
        """,
        "sales_order_lines": """
            SELECT l.order_id, l.product_id, l.trade_unit, l.trade_qty,
                   l.trade_unit_price_cents, l.base_unit, l.base_qty, l.is_free_gift,
                   l.gift_promo_id, o.doc_no, o.business_date
            FROM std_sales_order_lines l
            JOIN std_sales_orders o ON o.order_id = l.order_id
            WHERE o.tenant_id = :t
        """,
        "assignments": """
            SELECT customer_id, rep_user_id, valid_from, valid_to
            FROM std_assignments WHERE tenant_id = :t
        """,
        "policies": """
            SELECT policy_id, name, valid_from, valid_to FROM std_policies WHERE tenant_id = :t
        """,
        "ar_snapshots": f"""
            SELECT DISTINCT ON (customer_id) customer_id, balance_cents, snapshot_date
            FROM std_ar_snapshots ar WHERE tenant_id = :t AND ar.snapshot_date <= :as_of
              AND {snapshot_filter(session, "ar", "ar", as_of_date)}
            ORDER BY customer_id, snapshot_date DESC, snapshot_id DESC
        """,
    }
    raw: dict[str, list[dict[str, Any]]] = {}
    inaccessible: set[str] = set()
    disclosures: list[str] = []
    for key, stmt in queries.items():
        try:
            with session.begin_nested():
                rows = session.execute(
                    text(stmt), {"t": tenant_id, "as_of": as_of_date}
                ).mappings().all()
                raw[key] = [dict(row) for row in rows]
        except SQLAlchemyError as exc:
            inaccessible.add(key)
            raw[key] = []
            disclosures.append(
                f"表 {key} 权限不可见或查询失败（{exc.__class__.__name__}）："
                "依赖该表的主数据脏点检查本次未确认，不视为无脏点"
            )
    return raw, inaccessible, disclosures


def _normalize(
    snapshot: dict[str, list[dict[str, Any]]], disclosures: list[str]
) -> dict[str, list[dict[str, Any]]]:
    customers = [
        {
            "customer_id": _to_int(r.get("customer_id")),
            "name": _to_text(r.get("name")) or "",
            "billing_customer_id": _to_int(r.get("billing_customer_id")),
            "platform_store_id": _to_text(r.get("platform_store_id")),
            "payment_term_days": _to_int(r.get("payment_term_days")),
            "customer_role": _to_text(r.get("customer_role")),
        }
        for r in snapshot.get("customers", [])
    ]
    products = [
        {
            "product_id": _to_int(r.get("product_id")),
            "sku": _to_text(r.get("sku")) or "",
            "name": _to_text(r.get("name")) or "",
        }
        for r in snapshot.get("products", [])
    ]
    packs = [
        {
            "pack_key": _to_text(r.get("pack_key")) or "",
            "canonical_sku": _to_text(r.get("canonical_sku")) or "",
            "unit_name": _to_text(r.get("unit_name")) or "",
            "base_unit": _to_text(r.get("base_unit")) or "",
            "units_per_trade": _to_float(r.get("units_per_trade")),
            "gtin": _to_text(r.get("gtin")),
            # 缺 status 不默认放行 confirmed（Opus P2-14）
            "status": _to_text(r.get("status")),
            "valid_from": _to_date(r.get("valid_from")),
            "valid_to": _to_date(r.get("valid_to")),
        }
        for r in snapshot.get("packs", [])
    ]
    orders: list[dict[str, Any]] = [
        {
            "order_id": _to_int(r.get("order_id")),
            "doc_no": _to_text(r.get("doc_no")) or "",
            "business_date": _to_date(r.get("business_date")),
            "billing_customer_id": _to_int(r.get("billing_customer_id")),
            "delivery_store_id": _to_int(r.get("delivery_store_id")),
            "is_reversal": _to_bool(r.get("is_reversal", False)),
        }
        for r in snapshot.get("sales_orders", [])
    ]
    order_meta = {o["order_id"]: o for o in orders if o["order_id"] is not None}
    lines: list[dict[str, Any]] = []
    for r in snapshot.get("sales_order_lines", []):
        order_id = _to_int(r.get("order_id"))
        meta = order_meta.get(order_id, {}) if order_id is not None else {}
        lines.append(
            {
                "order_id": order_id,
                "product_id": _to_int(r.get("product_id")),
                "trade_unit": _to_text(r.get("trade_unit")),
                "trade_qty": _to_float(r.get("trade_qty")),
                "trade_unit_price_cents": _to_int(r.get("trade_unit_price_cents")),
                "base_unit": _to_text(r.get("base_unit")),
                "base_qty": _to_float(r.get("base_qty")),
                "is_free_gift": _to_bool(r.get("is_free_gift", False)),
                "gift_promo_id": _to_int(r.get("gift_promo_id")),
                "doc_no": _to_text(r.get("doc_no")) or meta.get("doc_no", ""),
                "business_date": _to_date(r.get("business_date")) or meta.get("business_date"),
            }
        )
    assignments = [
        {
            "customer_id": _to_int(r.get("customer_id")),
            "rep_user_id": _to_text(r.get("rep_user_id")) or "",
            "valid_from": _to_date(r.get("valid_from")),
            "valid_to": _to_date(r.get("valid_to")),
        }
        for r in snapshot.get("assignments", [])
    ]
    policies: list[dict[str, Any]] = []
    null_policy_cnt = 0
    for r in snapshot.get("policies", []):
        pid = _to_int(r.get("policy_id"))
        if pid is None:
            null_policy_cnt += 1
            continue
        policies.append(
            {
                "policy_id": pid,
                "name": _to_text(r.get("name")) or "",
                "valid_from": _to_date(r.get("valid_from")),
                "valid_to": _to_date(r.get("valid_to")),
            }
        )
    if null_policy_cnt > 0:
        disclosures.append(
            f"存在 {null_policy_cnt} 条缺失 policy_id 的政策记录，已隔离未纳入 md_08"
        )

    # 离线快照 AR 去重：同一客户存在多期 snapshot_date 时仅保留最新一期（Opus P2-13）
    latest_ar: dict[int, tuple[date | None, int]] = {}
    for r in snapshot.get("ar_snapshots", []):
        cid = _to_int(r.get("customer_id"))
        if cid is None:
            continue
        snap_dt = _to_date(r.get("snapshot_date"))
        bal = _to_int(r.get("balance_cents")) or 0
        prev = latest_ar.get(cid)
        if prev is None or (
            snap_dt is not None and (prev[0] is None or snap_dt >= prev[0])
        ):
            latest_ar[cid] = (snap_dt, bal)
    ar_snapshots = [
        {"customer_id": cid, "balance_cents": bal} for cid, (_dt, bal) in sorted(latest_ar.items())
    ]

    return {
        "customers": customers,
        "products": products,
        "packs": packs,
        "sales_orders": orders,
        "sales_order_lines": lines,
        "assignments": assignments,
        "policies": policies,
        "ar_snapshots": ar_snapshots,
    }


def _finding(
    check_id: str,
    entity_type: str,
    entity_key: str,
    detail: str,
    amount: int,
    *,
    severity_override: DirtySeverity | None = None,
) -> DirtyFinding:
    meta = _CHECK_META[check_id]
    return DirtyFinding(
        check_id=check_id,
        severity=severity_override or meta[1],
        entity_type=entity_type,
        entity_key=entity_key,
        detail=detail,
        affected_amount_cents=max(amount, 0),
        remediation_action=meta[3],
    )


def _pack_active(pack: dict[str, Any], as_of_date: date) -> bool:
    valid_from = pack["valid_from"]
    valid_to = pack["valid_to"]
    if valid_from is not None and valid_from > as_of_date:
        return False
    return valid_to is None or valid_to >= as_of_date


def _md_01_pack_conversion_missing(
    data: dict[str, list[dict[str, Any]]], as_of_date: date, disclosures: list[str]
) -> list[DirtyFinding]:
    sku_by_pid = {
        p["product_id"]: p["sku"]
        for p in data["products"]
        if p["product_id"] is not None and p["sku"]
    }
    confirmed = {
        (p["canonical_sku"], p["unit_name"], p["base_unit"])
        for p in data["packs"]
        if str(p["status"] or "").strip().lower() == "confirmed"
        and _pack_active(p, as_of_date)
        and p["canonical_sku"]
    }
    findings: list[DirtyFinding] = []
    missing_sku_lines = 0
    for line in data["sales_order_lines"]:
        trade_unit = line["trade_unit"]
        base_unit = line["base_unit"]
        if trade_unit is None or base_unit is None or trade_unit == base_unit:
            continue
        sku = sku_by_pid.get(line["product_id"])
        if not sku:
            missing_sku_lines += 1
            continue
        has_pack = (sku, trade_unit, base_unit) in confirmed
        has_base_qty = line["base_qty"] is not None
        if has_pack and has_base_qty:
            continue
        amount = _line_amount(line)
        reason = "base_qty 缺失" if not has_base_qty else "缺已确认包装换算"
        findings.append(
            _finding(
                "md_01_pack_conversion_missing",
                "sales_order_line",
                f"{line['doc_no']}/{sku}",
                f"订单 {line['doc_no']} 的 {sku}：{trade_unit}≠{base_unit} 且 {reason}",
                amount,
            )
        )
    if missing_sku_lines > 0:
        disclosures.append(
            f"md_01 有 {missing_sku_lines} 行订单缺商品 SKU 映射，已单列未并入换算判定"
        )
    return findings


def _format_sku_preview(skus: set[str], *, cap: int = 10) -> str:
    ordered = sorted(skus)
    if len(ordered) <= cap:
        return str(ordered)
    return f"{ordered[:cap]} 等共 {len(ordered)} 个 SKU"


def _md_02_multi_sku_single_barcode(
    data: dict[str, list[dict[str, Any]]], as_of_date: date, disclosures: list[str]
) -> list[DirtyFinding]:
    del disclosures
    by_gtin: dict[str, set[str]] = {}
    for pack in data["packs"]:
        gtin = pack["gtin"]
        if (
            gtin
            and pack["canonical_sku"]
            and str(pack["status"] or "").strip().lower() == "confirmed"
            and _pack_active(pack, as_of_date)
        ):
            by_gtin.setdefault(gtin, set()).add(pack["canonical_sku"])
    return [
        _finding(
            "md_02_multi_sku_single_barcode",
            "pack",
            gtin,
            f"条码 {gtin} 同时对应 {len(skus)} 个有效 SKU：{_format_sku_preview(skus)}",
            0,
        )
        for gtin, skus in sorted(by_gtin.items())
        if len(skus) >= 2
    ]


def _line_amount(line: dict[str, Any]) -> int:
    qty = line["trade_qty"]
    price = line["trade_unit_price_cents"]
    if qty is None or price is None:
        return 0
    return round_cents_decimal(Decimal(str(qty)) * Decimal(str(price)))


def _md_03_unit_price_3x_mismatch(
    data: dict[str, list[dict[str, Any]]], as_of_date: date, disclosures: list[str]
) -> list[DirtyFinding]:
    del as_of_date
    sku_by_pid = {
        p["product_id"]: p["sku"]
        for p in data["products"]
        if p["product_id"] is not None and p["sku"]
    }
    prices: dict[str, list[int]] = {}
    amounts: dict[str, int] = {}
    empty_sku_lines = 0
    for line in data["sales_order_lines"]:
        if line["is_free_gift"]:
            continue
        price = line["trade_unit_price_cents"]
        if price is None or price <= 0:
            continue
        sku = sku_by_pid.get(line["product_id"])
        if not sku:
            empty_sku_lines += 1
            continue
        prices.setdefault(sku, []).append(price)
        amounts[sku] = max(amounts.get(sku, 0), _line_amount(line))
    if empty_sku_lines > 0:
        disclosures.append(f"md_03 有 {empty_sku_lines} 行非赠品缺商品 SKU，未并入价格离散检测")
    findings: list[DirtyFinding] = []
    for sku, values in sorted(prices.items()):
        low, high = min(values), max(values)
        if low > 0 and high / low >= 3.0:
            findings.append(
                _finding(
                    "md_03_unit_price_3x_mismatch",
                    "product",
                    sku,
                    f"{sku} 非赠品单价 {low}~{high} cents（{round(high / low, 1)} 倍），"
                    "疑似件/箱计价单位混用",
                    amounts.get(sku, 0),
                )
            )
    return findings


def _md_04_spec_family_unmerged(
    data: dict[str, list[dict[str, Any]]], as_of_date: date, disclosures: list[str]
) -> list[DirtyFinding]:
    del as_of_date, disclosures
    families: dict[str, set[str]] = {}
    for product in data["products"]:
        if not product["sku"]:
            continue
        key = _spec_family_key(product["name"])
        if key:
            families.setdefault(key, set()).add(product["sku"])
    return [
        _finding(
            "md_04_spec_family_unmerged",
            "product_family",
            key,
            f"规格归一后同名「{key}」对应多个 SKU：{_format_sku_preview(skus)}",
            0,
        )
        for key, skus in sorted(families.items())
        if len(skus) >= 2
    ]


def _customer_activity(
    data: dict[str, list[dict[str, Any]]], as_of_date: date
) -> dict[int, dict[str, Any]]:
    """按结算主体（COALESCE(billing_customer_id, customer_id)）汇总近期活跃成交与最新应收。"""
    recent_from = date.fromordinal(as_of_date.toordinal() - RECENT_DAYS)
    billing_of: dict[int, int] = {}
    for c in data["customers"]:
        cid = c["customer_id"]
        if cid is not None:
            billing_of[cid] = c["billing_customer_id"] or cid

    line_total_by_order: dict[int, int] = {}
    for line in data["sales_order_lines"]:
        if line["order_id"] is None:
            continue
        line_total_by_order[line["order_id"]] = (
            line_total_by_order.get(line["order_id"], 0) + _line_amount(line)
        )
    activity: dict[int, dict[str, Any]] = {}
    for order in data["sales_orders"]:
        # 与 sf_01 严格同口径：优先送货门店再回退账单客户，再按主数据归并到结算主体（Fable B P1-N1）
        raw_cid = order.get("delivery_store_id") or order["billing_customer_id"]
        if raw_cid is None:
            continue
        entity_id = billing_of.get(raw_cid, raw_cid)
        biz_date = order["business_date"]
        recent = (
            biz_date is not None
            and recent_from <= biz_date <= as_of_date
            and not order["is_reversal"]
        )
        info = activity.setdefault(entity_id, {"recent_sales": 0, "recent_order_count": 0})
        if recent:
            info["recent_sales"] += line_total_by_order.get(order["order_id"], 0)
            info["recent_order_count"] += 1
    for ar in data["ar_snapshots"]:
        raw_cid = ar["customer_id"]
        if raw_cid is None:
            continue
        entity_id = billing_of.get(raw_cid, raw_cid)
        info = activity.setdefault(entity_id, {"recent_sales": 0, "recent_order_count": 0})
        info["ar_balance"] = info.get("ar_balance", 0) + ar["balance_cents"]
    return activity


def _md_05_terminated_rep_orphan_customer(
    data: dict[str, list[dict[str, Any]]], as_of_date: date, disclosures: list[str]
) -> list[DirtyFinding]:
    """O(N+M) 预建归属索引，严格区分历史归属全部过期（BLOCKING）与从未建档归属（HIGH+披露）。"""
    activity = _customer_activity(data, as_of_date)
    cust_by_id = {
        c["customer_id"]: c for c in data["customers"] if c["customer_id"] is not None
    }
    billing_of = {cid: (c["billing_customer_id"] or cid) for cid, c in cust_by_id.items()}

    active_entities: set[int] = set()
    expired_entities: set[int] = set()
    for a in data["assignments"]:
        cid = a["customer_id"]
        if cid is None:
            continue
        eid = billing_of.get(cid, cid)
        valid_from = a["valid_from"]
        valid_to = a["valid_to"]
        if valid_from is not None and valid_from > as_of_date:
            continue
        if valid_to is None or valid_to >= as_of_date:
            active_entities.add(eid)
        else:
            expired_entities.add(eid)

    if not data["assignments"] and activity:
        disclosures.append(
            "md_05 当前无任何 std_assignments 归属记录，"
            "无法确认离职遗留状态，未分配客户降级为 HIGH 提示"
        )

    findings: list[DirtyFinding] = []
    for entity_id, info in sorted(activity.items()):
        has_activity = info["recent_order_count"] > 0 or info.get("ar_balance", 0) != 0
        if not has_activity or entity_id in active_entities:
            continue
        cust = cust_by_id.get(entity_id, {})
        role = cust.get("customer_role")
        name = cust.get("name") or str(entity_id)
        amount = max(info["recent_sales"], info.get("ar_balance", 0), 0)

        if entity_id in expired_entities:
            # 有明确的历史业务员归属且已全部过期 -> 确凿离职/调岗遗留 -> BLOCKING
            findings.append(
                _finding(
                    "md_05_terminated_rep_orphan_customer",
                    "customer",
                    f"{name}#{entity_id}",
                    f"客户 {name} 近期有成交/应收"
                    f"（近期销售 {info['recent_sales']} cents、"
                    f"应收 {info.get('ar_balance', 0)} cents），"
                    "但历史业务员归属已全部过期，离职业务员遗留无人接管",
                    amount,
                    severity_override=DirtySeverity.BLOCKING,
                )
            )
        elif role not in _HOUSE_ACCOUNT_ROLES:
            # 从未建归属记录的非直营/非总部客户 -> 降级 HIGH 并披露（Opus P1-9）
            findings.append(
                _finding(
                    "md_05_terminated_rep_orphan_customer",
                    "customer",
                    f"{name}#{entity_id}",
                    f"客户 {name} 近期有成交/应收但从未建立业务员归属记录"
                    "（待核是否离职遗留或总部直管）",
                    amount,
                    severity_override=DirtySeverity.HIGH,
                )
            )
    return findings


def _md_06_duplicate_customer_candidate(
    data: dict[str, list[dict[str, Any]]], as_of_date: date, disclosures: list[str]
) -> list[DirtyFinding]:
    del as_of_date, disclosures
    by_name: dict[str, set[int]] = {}
    by_store: dict[str, set[int]] = {}
    for customer in data["customers"]:
        cid = customer["customer_id"]
        if cid is None:
            continue
        name_key = _customer_name_key(customer["name"])
        if name_key:
            by_name.setdefault(name_key, set()).add(cid)
        store = customer["platform_store_id"]
        if store:
            by_store.setdefault(store, set()).add(cid)
    findings: list[DirtyFinding] = []
    for name_key, cids in sorted(by_name.items()):
        if len(cids) >= 2:
            findings.append(
                _finding(
                    "md_06_duplicate_customer_candidate",
                    "customer",
                    f"name:{name_key}",
                    f"去标点后重名「{name_key}」：{sorted(cids)}",
                    0,
                )
            )
    for store, cids in sorted(by_store.items()):
        if len(cids) >= 2:
            findings.append(
                _finding(
                    "md_06_duplicate_customer_candidate",
                    "customer",
                    f"store:{store}",
                    f"共享平台店 ID {store}：{sorted(cids)}",
                    0,
                )
            )
    return findings


def _md_07_missing_payment_term_or_role(
    data: dict[str, list[dict[str, Any]]], as_of_date: date, disclosures: list[str]
) -> list[DirtyFinding]:
    del disclosures
    activity = _customer_activity(data, as_of_date)
    active_ids = {
        cid
        for cid, info in activity.items()
        if info["recent_order_count"] > 0 or info.get("ar_balance", 0) != 0
    }
    cust_by_id = {
        c["customer_id"]: c for c in data["customers"] if c["customer_id"] is not None
    }
    billing_of = {cid: (c["billing_customer_id"] or cid) for cid, c in cust_by_id.items()}
    findings: list[DirtyFinding] = []
    for customer in data["customers"]:
        cid = customer["customer_id"]
        if cid is None:
            continue
        eid = billing_of.get(cid, cid)
        if cid not in active_ids and eid not in active_ids:
            continue
        missing: list[str] = []
        billing_cust = cust_by_id.get(eid)
        effective_term = customer["payment_term_days"]
        if effective_term is None and eid != cid and billing_cust is not None:
            effective_term = billing_cust["payment_term_days"]
        if effective_term is None:
            missing.append("payment_term_days")
        if customer["customer_role"] is None or customer["customer_role"] == "unknown":
            missing.append("customer_role")
        if not missing:
            continue
        act = activity.get(cid) or activity.get(eid) or {"recent_sales": 0}
        amount = max(act["recent_sales"], act.get("ar_balance", 0), 0)
        findings.append(
            _finding(
                "md_07_missing_payment_term_or_role",
                "customer",
                f"{customer['name']}#{cid}",
                f"活跃客户 {customer['name']} 缺 {' 与 '.join(missing)}",
                amount,
            )
        )
    return findings


def _md_08_expired_policy_still_transacting(
    data: dict[str, list[dict[str, Any]]], as_of_date: date, disclosures: list[str]
) -> list[DirtyFinding]:
    del disclosures
    expired = {
        p["policy_id"]: p
        for p in data["policies"]
        if p["policy_id"] is not None and p["valid_to"] is not None and p["valid_to"] < as_of_date
    }
    per_policy: dict[int, dict[str, Any]] = {}
    for line in data["sales_order_lines"]:
        policy_id = line["gift_promo_id"]
        if policy_id is None or policy_id not in expired:
            continue
        biz_date = line["business_date"]
        valid_to = expired[policy_id]["valid_to"]
        if biz_date is None or valid_to is None or biz_date <= valid_to:
            continue
        info = per_policy.setdefault(policy_id, {"docs": set(), "amount": 0})
        info["docs"].add(line["doc_no"])
        info["amount"] += _line_amount(line)
    return [
        _finding(
            "md_08_expired_policy_still_transacting",
            "policy",
            f"{expired[policy_id]['name']}#{policy_id}",
            f"政策 {expired[policy_id]['name']}（valid_to {expired[policy_id]['valid_to']}）"
            f"过期后仍被 {len(info['docs'])} 张订单引用",
            info["amount"],
        )
        for policy_id, info in sorted(per_policy.items())
    ]


_Data = dict[str, list[dict[str, Any]]]
_CheckFn = Callable[[_Data, date, list[str]], list[DirtyFinding]]

_CHECKS: tuple[tuple[str, _CheckFn], ...] = (
    ("md_01_pack_conversion_missing", _md_01_pack_conversion_missing),
    ("md_02_multi_sku_single_barcode", _md_02_multi_sku_single_barcode),
    ("md_03_unit_price_3x_mismatch", _md_03_unit_price_3x_mismatch),
    ("md_04_spec_family_unmerged", _md_04_spec_family_unmerged),
    ("md_05_terminated_rep_orphan_customer", _md_05_terminated_rep_orphan_customer),
    ("md_06_duplicate_customer_candidate", _md_06_duplicate_customer_candidate),
    ("md_07_missing_payment_term_or_role", _md_07_missing_payment_term_or_role),
    ("md_08_expired_policy_still_transacting", _md_08_expired_policy_still_transacting),
)


def _run_checks(
    snapshot: dict[str, list[dict[str, Any]]],
    as_of_date: date,
    *,
    inaccessible_tables: set[str] | None = None,
    initial_disclosures: list[str] | None = None,
    all_empty: bool = False,
) -> DirtyCheckReport:
    disclosures = list(initial_disclosures or [])
    inaccessible = set(inaccessible_tables or ())
    data = _normalize(snapshot, disclosures)
    findings: list[DirtyFinding] = []
    unconfirmed: list[str] = []
    for check_id, fn in _CHECKS:
        missing_tbls = [t for t in _CHECK_REQUIRED_TABLES[check_id] if t in inaccessible]
        if missing_tbls:
            unconfirmed.append(check_id)
            disclosures.append(
                f"{check_id} 因表 {missing_tbls} 缺失或不可访问而跳过，本次未确认，绝不视为无脏点"
            )
            continue
        findings.extend(fn(data, as_of_date, disclosures))
    return build_dirty_check_report(
        findings,
        disclosures=disclosures,
        unconfirmed_checks=unconfirmed,
        data_complete=(not unconfirmed and not all_empty),
    )


def scan_master_dirty_snapshot(
    snapshot: dict[str, list[dict[str, Any]]], *, as_of_date: date
) -> DirtyCheckReport:
    """离线字典快照扫描：区分缺失表与空表，缺表时输出 unconfirmed 与 data_complete=False。"""
    required_all = {tbl for tbls in _CHECK_REQUIRED_TABLES.values() for tbl in tbls}
    missing_keys = {tbl for tbl in required_all if tbl not in snapshot}
    init_disc: list[str] = []
    if missing_keys:
        init_disc.append(
            f"离线快照缺少必需表 {sorted(missing_keys)}，对应脏点检查本次未确认，绝不报零脏点"
        )
    all_empty = not missing_keys and all(not snapshot.get(tbl) for tbl in required_all)
    if all_empty:
        init_disc.append("离线快照全部必需表均为 0 行，无法确认主数据质量，不视为已完成体检")
    return _run_checks(
        snapshot,
        as_of_date,
        inaccessible_tables=missing_keys,
        initial_disclosures=init_disc,
        all_empty=all_empty,
    )


_MD05_AMOUNT_CLAUSE_RE = re.compile(
    r"（[^（）]*(?:近期销售|应收)[^（）]*）"
)
_MD03_PRICE_RANGE_RE = re.compile(
    r"非赠品单价\s*\d+\s*~\s*\d+\s*cents（([0-9.]+)\s*倍）"
)
_GENERIC_CENTS_RE = re.compile(r"-?\d[\d,]*(?:\.\d+)?\s*cents", re.IGNORECASE)
_GENERIC_YUAN_RE = re.compile(r"[¥￥]\s*-?\d[\d,]*(?:\.\d+)?")


def _scrub_dirty_amounts(text_value: str) -> str:
    cleaned = _MD05_AMOUNT_CLAUSE_RE.sub("", text_value)
    cleaned = _MD03_PRICE_RANGE_RE.sub(
        r"非赠品单价离散达 \1 倍（具体单价已按岗位权限隐藏）", cleaned
    )
    cleaned = cleaned.replace("近期有成交/应收", "近期仍有业务往来")
    cleaned = _GENERIC_CENTS_RE.sub("（金额已隐藏）", cleaned)
    cleaned = _GENERIC_YUAN_RE.sub("（金额已隐藏）", cleaned)
    return cleaned


def _sanitize_finding_for_role(finding: DirtyFinding, role: str) -> DirtyFinding:
    norm_role = (role or "").strip().lower()
    if norm_role in FINANCE_ROLES:
        return finding

    if norm_role == "scm":
        if finding.check_id == "md_05_terminated_rep_orphan_customer":
            if finding.severity is DirtySeverity.BLOCKING:
                detail = (
                    "存在历史业务员归属已全部过期的离职遗留活跃客户"
                    "（客户明细与财务金额已按仓配岗位权限隐藏）"
                )
            else:
                detail = (
                    "存在从未建立业务员归属记录的活跃客户"
                    "（客户明细与财务金额已按仓配岗位权限隐藏）"
                )
            return replace(
                finding,
                entity_key="redacted_customer",
                detail=detail,
                affected_amount_cents=0,
            )
        if finding.check_id == "md_06_duplicate_customer_candidate":
            return replace(
                finding,
                entity_key="redacted_customer",
                detail="存在疑似重名或共享平台店 ID 的客户主数据（客户明细已按仓配岗位权限隐藏）",
                affected_amount_cents=0,
            )
        if finding.check_id == "md_07_missing_payment_term_or_role":
            return replace(
                finding,
                entity_key="redacted_customer",
                detail="存在活跃客户缺账期或客户角色字段（客户明细与财务金额已按仓配岗位权限隐藏）",
                affected_amount_cents=0,
            )

    clean_detail = _scrub_dirty_amounts(finding.detail)
    if (
        finding.check_id == "md_05_terminated_rep_orphan_customer"
        and "财务金额已按岗位权限隐藏" not in clean_detail
    ):
        clean_detail = f"{clean_detail}（财务金额已按岗位权限隐藏）"
    return replace(
        finding,
        detail=clean_detail,
        affected_amount_cents=0,
    )


def sanitize_master_dirty_for_role(report: DirtyCheckReport, role: str) -> DirtyCheckReport:
    """按岗位对主数据体检报告执行纵深脱敏（Z-P0-01）。

    - boss / finance / admin：保留完整财务金额与客户明细；
    - ops：保留运营排障所需客户名，彻底剥离近期销售/应收/单价金额并清零 affected_amount_cents；
    - scm：同时剥离客户明细与全部财务金额，仅保留仓配可见的异常数量与非客户类商品体检；
    - sales / 未知岗位：按最严非财务口径剥离全部财务金额并清零 affected_amount_cents。
    """
    norm_role = (role or "").strip().lower()
    if norm_role in FINANCE_ROLES:
        return report

    sanitized_findings = [_sanitize_finding_for_role(f, norm_role) for f in report.findings]
    sanitized_ranked = [_sanitize_finding_for_role(f, norm_role) for f in report.todo_ranked]
    sanitized_disclosures = [_scrub_dirty_amounts(d) for d in report.disclosures]
    return DirtyCheckReport(
        findings=sanitized_findings,
        blocking_count=report.blocking_count,
        todo_ranked=sanitized_ranked,
        disclosures=sanitized_disclosures,
        unconfirmed_checks=tuple(report.unconfirmed_checks),
        data_complete=report.data_complete,
    )


def scan_master_dirty_db(
    session: Session, tenant_id: str, *, as_of_date: date
) -> DirtyCheckReport:
    """真实 PostgreSQL 扫描：校验 tenant_id，逐表 savepoint 隔离，权限受限显式披露。"""
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise ValueError("tenant_id 必须为非空字符串")
    raw, inaccessible, disclosures = _load_db_snapshot(session, tenant_id, as_of_date)
    all_empty = not inaccessible and all(not rows for rows in raw.values())
    if all_empty and not disclosures:
        disclosures.append("本次无可评估主数据（全部表返回 0 行），不视为无脏点")
    report = _run_checks(
        raw,
        as_of_date,
        inaccessible_tables=inaccessible,
        initial_disclosures=disclosures,
        all_empty=all_empty,
    )
    app_role: str | None = None
    try:
        with session.begin_nested():
            val = session.execute(text("SELECT current_setting('app.role', true)")).scalar()
            if isinstance(val, str) and val.strip():
                app_role = val.strip().lower()
    except SQLAlchemyError:
        app_role = None
    if app_role and app_role not in FINANCE_ROLES:
        return sanitize_master_dirty_for_role(report, app_role)
    return report
