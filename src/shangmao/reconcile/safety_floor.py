"""六项不可降级资金安全带（V2-WO-01 Part B）。

安全带是底线护栏：
- 所有 5 项告警阈值均内置不可越界的平台硬底线，任何调用方传参企图放大阈值或传负效期
  企图静默关闭安全带，一律立刻抛 `ValueError`；
- 全部查询在调用者的 RLS 会话内执行，绝不绕过、不另开连接；
- 数据缺失（缺账期、悬空结算主体、退货缺金额、缺成本/零成本、缺盘点、权限不可见、
  无可评估数据）一律显式披露，绝不报平安；
- 每条安全带独立异常隔离：一行脏数据或单表权限不足只记"本安全带本次未确认"披露，
  绝不阻断其余安全带运行。
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from shangmao.money import round_cents_decimal
from shangmao.reconcile.cost_evidence import COSTED_SALES_LINES_SQL
from shangmao.reconcile.snapshots import balance_snapshot, snapshot_filter


def _fmt_yuan(cents: int) -> str:
    val = (Decimal(int(cents)) / Decimal(100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"¥{val:,.2f}"

SEVERITY_CRITICAL = "critical"
SEVERITY_WARNING = "warning"
# 同类逐行披露上限：小账套保留逐行明细，大账套封顶并附精确余数汇总，防 JSON/DOM 爆炸
_MAX_PER_CATEGORY_DISCLOSURES = 10

# 不可逾越的平台硬底线：防止调用方通过极端阈值静默关掉 6 项资金安全带（Opus P0-1）
_HARD_CREDIT_LIMIT_MIN_CENTS = 1
_HARD_CREDIT_LIMIT_MAX_CENTS = 5_000_000
_HARD_AR_GAP_MIN_CENTS = 1
_HARD_AR_GAP_MAX_CENTS = 100_000
_HARD_NEG_STOCK_MIN = 0.001
_HARD_NEG_STOCK_MAX = 500.0
_HARD_LARGE_RETURN_MIN_CENTS = 1
_HARD_LARGE_RETURN_MAX_CENTS = 2_000_000
_HARD_NEAR_EXPIRY_MIN_DAYS = 7
_HARD_NEAR_EXPIRY_MAX_DAYS = 365

SAFETY_FLOOR_INVARIANTS: tuple[tuple[str, str, str], ...] = (
    (
        "sf_01_ar_overdue_or_credit_breach",
        "应收超账期或授信击穿（按结算主体累计）",
        "finance_private",
    ),
    ("sf_02_payment_vs_ar_gap", "收款与核销缺口", "finance_private"),
    ("sf_03_large_negative_stock", "大额负库存", "finance_and_scm_private"),
    ("sf_04_large_return_or_reversal", "大额退货或跨月红冲", "finance_private"),
    ("sf_05_expired_policy_in_use", "过期政策仍在成交", "ops_and_finance_private"),
    (
        "sf_06_verified_cost_inversion_and_near_expiry",
        "成本倒挂与临期预警",
        "finance_and_ops_private",
    ),
)

_INVARIANT_META = {inv[0]: (inv[1], inv[2]) for inv in SAFETY_FLOOR_INVARIANTS}


@dataclass(frozen=True)
class SafetyFloorAlert:
    invariant_id: str
    severity: str
    delivery_channel: str
    title: str
    detail: str
    amount_cents: int | None
    billing_customer_id: int | None
    evidence_docs: list[str]
    missing_data_disclosure: str | None
    source_entity_key: str | None = None


@dataclass(frozen=True)
class SafetyFloorReport:
    as_of_date: date
    alerts: list[SafetyFloorAlert]
    disclosures: list[str]
    cannot_be_disabled: bool = True


def _validate_bounds(
    tenant_id: str,
    *,
    credit_limit_cents: int,
    ar_gap_limit_cents: int,
    neg_stock_limit: float,
    large_return_cents: int,
    near_expiry_days: int,
) -> None:
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise ValueError("tenant_id 必须为非空字符串")
    int_checks: tuple[tuple[str, Any, int, int], ...] = (
        (
            "credit_limit_cents",
            credit_limit_cents,
            _HARD_CREDIT_LIMIT_MIN_CENTS,
            _HARD_CREDIT_LIMIT_MAX_CENTS,
        ),
        (
            "ar_gap_limit_cents",
            ar_gap_limit_cents,
            _HARD_AR_GAP_MIN_CENTS,
            _HARD_AR_GAP_MAX_CENTS,
        ),
        (
            "large_return_cents",
            large_return_cents,
            _HARD_LARGE_RETURN_MIN_CENTS,
            _HARD_LARGE_RETURN_MAX_CENTS,
        ),
        (
            "near_expiry_days",
            near_expiry_days,
            _HARD_NEAR_EXPIRY_MIN_DAYS,
            _HARD_NEAR_EXPIRY_MAX_DAYS,
        ),
    )
    for name, val, lo, hi in int_checks:
        if isinstance(val, bool) or not isinstance(val, int) or not (lo <= val <= hi):
            raise ValueError(
                f"安全带阈值 {name}={val!r} 超出不可削弱硬底线范围 [{lo}, {hi}]"
            )
    if (
        isinstance(neg_stock_limit, bool)
        or not isinstance(neg_stock_limit, (int, float))
        or not math.isfinite(float(neg_stock_limit))
        or not (_HARD_NEG_STOCK_MIN <= float(neg_stock_limit) <= _HARD_NEG_STOCK_MAX)
    ):
        raise ValueError(
            f"安全带阈值 neg_stock_limit={neg_stock_limit!r} 超出不可削弱硬底线范围 "
            f"[{_HARD_NEG_STOCK_MIN}, {_HARD_NEG_STOCK_MAX}]"
        )


def _alert(
    invariant_id: str,
    severity: str,
    detail: str,
    *,
    amount_cents: int | None = None,
    billing_customer_id: int | None = None,
    evidence_docs: list[str] | None = None,
    missing_data_disclosure: str | None = None,
    source_entity_key: str | None = None,
) -> SafetyFloorAlert:
    title, channel = _INVARIANT_META[invariant_id]
    return SafetyFloorAlert(
        invariant_id=invariant_id,
        severity=severity,
        delivery_channel=channel,
        title=title,
        detail=detail,
        amount_cents=amount_cents,
        billing_customer_id=billing_customer_id,
        evidence_docs=list(evidence_docs or []),
        missing_data_disclosure=missing_data_disclosure,
        source_entity_key=source_entity_key,
    )


def _emit_capped_disclosures(
    disclosures: list[str],
    items: list[str],
    overflow_builder: Callable[[int, int], str],
    *,
    limit: int = _MAX_PER_CATEGORY_DISCLOSURES,
) -> None:
    """将逐行披露封顶至 limit 条，超限时追加精确余数汇总，绝不静默丢弃计数。"""
    if not items:
        return
    disclosures.extend(items[:limit])
    if len(items) > limit:
        disclosures.append(overflow_builder(len(items) - limit, len(items)))


def _query(
    session: Session,
    stmt: str,
    params: dict[str, Any],
    disclosures: list[str],
    invariant_id: str,
    row_counter: list[int],
) -> list[tuple[Any, ...]] | None:
    """白名单查询：失败（权限或数据不可见）记披露并返回 None，不视为平安。"""
    try:
        with session.begin_nested():
            rows = session.execute(text(stmt), params).all()
            out = [tuple(row) for row in rows]
            row_counter[0] += len(out)
            return out
    except SQLAlchemyError as exc:
        disclosures.append(
            f"{invariant_id} 无法核验（{exc.__class__.__name__}）：本安全带本次未确认，"
            "不视为平安，请以更高权限角色复核"
        )
        return None


def _check_sf01(
    session: Session,
    tenant_id: str,
    as_of_date: date,
    credit_limit_cents: int,
    alerts: list[SafetyFloorAlert],
    disclosures: list[str],
    row_counter: list[int],
) -> None:
    try:
        with session.begin_nested():
            snapshot = balance_snapshot(session, tenant_id, as_of_date)
        if snapshot.current is None or snapshot.stale:
            disclosures.append(f"sf_01 {snapshot.note()}，账款风险待核")
    except SQLAlchemyError:
        disclosures.append("sf_01 无法核实应收范围，账款风险待核")
    # 双 LEFT JOIN 客户与结算主体：无论门店档案或父主体悬空/RLS不可见，应收余额绝不丢行（Opus P1-1）
    rows = _query(
        session,
        f"""
SELECT COALESCE(c.billing_customer_id, la.customer_id) AS entity_id,
       e.name AS entity_name,
       e.payment_term_days,
       SUM(CASE WHEN la.balance_cents > 0 THEN la.balance_cents ELSE 0 END) AS pos_balance,
       SUM(la.balance_cents) AS net_balance,
       COUNT(*) FILTER (WHERE la.balance_cents > 0) AS debtor_stores,
       BOOL_OR(c.customer_id IS NULL OR e.customer_id IS NULL) AS dangling_entity
FROM (
    SELECT DISTINCT ON (customer_id) customer_id, balance_cents
    FROM std_ar_snapshots ar
    WHERE tenant_id = :t AND ar.snapshot_date <= :as_of
              AND {snapshot_filter(session, "ar", "ar", as_of_date)}
    ORDER BY customer_id, snapshot_date DESC, snapshot_id DESC
) la
LEFT JOIN std_customers c
  ON c.customer_id = la.customer_id AND c.tenant_id = :t
LEFT JOIN std_customers e
  ON e.customer_id = COALESCE(c.billing_customer_id, la.customer_id) AND e.tenant_id = :t
GROUP BY COALESCE(c.billing_customer_id, la.customer_id), e.name, e.payment_term_days
""",
        {"t": tenant_id, "as_of": as_of_date},
        disclosures,
        "sf_01_ar_overdue_or_credit_breach",
        row_counter,
    )
    entities: dict[int, dict[str, Any]] = {}
    dangling_discs: list[str] = []
    if rows is not None:
        null_cust_cnt = 0
        for entity_id, entity_name, term, pos_bal, _net_bal, debtor_stores, dangling in rows:
            if entity_id is None:
                null_cust_cnt += 1
                continue
            eid = int(entity_id)
            entities[eid] = {
                "name": str(entity_name) if entity_name is not None else f"悬空客户#{eid}",
                "term": term,
                "total": int(pos_bal or 0),
                "debtor_stores": int(debtor_stores or 0),
                "dangling": bool(dangling),
            }
            if dangling and int(pos_bal or 0) > 0:
                dangling_discs.append(
                    f"sf_01 结算主体 {eid} 档案缺失或权限不可见"
                    f"（关联应收 {_fmt_yuan(int(pos_bal))}），"
                    "按缺账期处理，绝不报平安"
                )
        if null_cust_cnt > 0:
            disclosures.append(
                "sf_01 存在缺失 customer_id 的应收快照行，已单列隔离，不视为平安"
                if null_cust_cnt == 1
                else (
                    f"sf_01 存在 {null_cust_cnt} 条缺失 customer_id 的应收快照行，"
                    "已单列隔离，不视为平安"
                )
            )
    _emit_capped_disclosures(
        disclosures,
        dangling_discs,
        lambda rem, tot: (
            f"sf_01 另有 {rem} 个结算主体（合计 {tot} 个）档案缺失或权限不可见，"
            "均按缺账期处理，绝不报平安"
        ),
    )

    # 订单侧统一按客户主数据 COALESCE(c.billing_customer_id, c.customer_id) 归并（Opus P1-2）
    overdue_rows = _query(
        session,
        """
SELECT o.doc_no,
       COALESCE(c.billing_customer_id, COALESCE(o.delivery_store_id, o.billing_customer_id))
           AS entity_id,
       e.name AS entity_name,
       e.payment_term_days
FROM std_sales_orders o
LEFT JOIN std_customers c
  ON c.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
 AND c.tenant_id = :t
LEFT JOIN std_customers e
  ON e.customer_id = COALESCE(
       c.billing_customer_id,
       COALESCE(o.delivery_store_id, o.billing_customer_id)
     )
 AND e.tenant_id = :t
WHERE o.tenant_id = :t AND NOT o.is_reversal
  AND o.order_status = 'confirmed'
  AND NOT EXISTS (
      SELECT 1 FROM std_sales_orders rv
       WHERE rv.tenant_id = o.tenant_id AND rv.is_reversal = TRUE
         AND rv.order_status = 'confirmed' AND rv.original_doc_id = o.order_id
         AND rv.business_date <= :as_of
  )
  AND o.business_date <= :as_of
  AND e.payment_term_days IS NOT NULL
  AND o.business_date < :as_of - e.payment_term_days
ORDER BY o.business_date
""",
        {"t": tenant_id, "as_of": as_of_date},
        disclosures,
        "sf_01_ar_overdue_or_credit_breach",
        row_counter,
    )
    overdue_docs: dict[int, list[str]] = {}
    overdue_meta: dict[int, tuple[str, int]] = {}
    if overdue_rows is not None:
        for doc_no, entity_id, entity_name, term_days in overdue_rows:
            if entity_id is None:
                continue
            eid = int(entity_id)
            overdue_docs.setdefault(eid, []).append(str(doc_no))
            if eid not in overdue_meta:
                overdue_meta[eid] = (
                    str(entity_name) if entity_name is not None else f"悬空客户#{eid}",
                    int(term_days),
                )

    zero_ar_overdue_discs: list[str] = []
    for entity_id, info in sorted(entities.items()):
        total = info["total"]
        if total <= 0:
            docs_zero = overdue_docs.get(entity_id, [])
            if docs_zero:
                sample_docs = ",".join(docs_zero[:5])
                zero_ar_overdue_discs.append(
                    f"sf_01 结算主体 {info['name']}（#{entity_id}）"
                    f"最新应收快照余额 {_fmt_yuan(total)}，"
                    f"但存在超过账期订单 {len(docs_zero)} 张（样例单号：{sample_docs}），"
                    "请核对收款核销记录确认是否已清账"
                )
            continue
        if total >= credit_limit_cents:
            stores_cnt = int(info["debtor_stores"])
            store_note = (
                f"（{stores_cnt} 家门店有欠款，小额多门店累计）"
                if stores_cnt > 1
                else f"（{stores_cnt} 家门店有欠款）"
            )
            alerts.append(
                _alert(
                    "sf_01_ar_overdue_or_credit_breach",
                    SEVERITY_CRITICAL,
                    f"结算主体 {info['name']} 应收累计 {_fmt_yuan(total)}"
                    f"{store_note}"
                    f"达到应收预警线 {_fmt_yuan(credit_limit_cents)}",
                    amount_cents=total,
                    billing_customer_id=entity_id,
                    source_entity_key=f"credit:{entity_id}",
                )
            )
        if info["term"] is None:
            alerts.append(
                _alert(
                    "sf_01_ar_overdue_or_credit_breach",
                    SEVERITY_CRITICAL,
                    f"结算主体 {info['name']} 缺合同账期但仍有应收余额 {_fmt_yuan(total)}，"
                    "无法判定是否超账期，绝不报平安",
                    amount_cents=total,
                    billing_customer_id=entity_id,
                    missing_data_disclosure="缺合同账期，待核账期",
                    source_entity_key=f"noterm:{entity_id}",
                )
            )
            continue
        docs = overdue_docs.get(entity_id, [])
        if docs:
            alerts.append(
                _alert(
                    "sf_01_ar_overdue_or_credit_breach",
                    SEVERITY_CRITICAL,
                    f"结算主体 {info['name']} 有欠款 {_fmt_yuan(total)} 且存在超过账期"
                    f"（{int(info['term'])} 天）的订单 {len(docs)} 张（未核销状态待核）",
                    amount_cents=total,
                    billing_customer_id=entity_id,
                    evidence_docs=docs[:8],
                    source_entity_key=f"overdue:{entity_id}",
                )
            )
    _emit_capped_disclosures(
        disclosures,
        zero_ar_overdue_discs,
        lambda rem, tot: (
            f"sf_01 另有 {rem} 个结算主体（合计 {tot} 个）应收快照余额不大于 0 但存在超账期订单，"
            "请核对收款核销记录确认是否已清账"
        ),
    )

    # 有超账期订单但无任何应收快照的结算主体：绝不静默丢弃（Opus P1-A & P1-N1）
    orphan_overdue_ids = sorted(eid for eid in overdue_docs if eid not in entities)
    if rows is not None and len(rows) == 0:
        disclosures.append(
            "sf_01 应收快照表为空或当前权限不可见，授信与超账期余额判定不完整，不视为平安"
        )
    orphan_overdue_discs: list[str] = []
    for eid in orphan_overdue_ids:
        docs = overdue_docs[eid]
        ename, term_days = overdue_meta[eid]
        alerts.append(
            _alert(
                "sf_01_ar_overdue_or_credit_breach",
                SEVERITY_CRITICAL,
                f"结算主体 {ename} 无应收快照，存在超过账期（{term_days} 天）的订单 "
                f"{len(docs)} 张，余额待核",
                amount_cents=None,
                billing_customer_id=eid,
                evidence_docs=docs[:8],
                missing_data_disclosure="无应收快照，超账期订单余额待核",
                source_entity_key=f"orphan:{eid}",
            )
        )
        orphan_overdue_discs.append(
            f"sf_01 结算主体 {ename}（#{eid}）缺失应收快照，"
            f"存在超账期订单 {len(docs)} 张，余额待核"
        )
    _emit_capped_disclosures(
        disclosures,
        orphan_overdue_discs,
        lambda rem, tot: (
            f"sf_01 另有 {rem} 个结算主体（合计 {tot} 个）缺失应收快照且存在超账期订单，余额待核"
        ),
    )


def _check_sf02(
    session: Session,
    tenant_id: str,
    as_of_date: date,
    ar_gap_limit_cents: int,
    alerts: list[SafetyFloorAlert],
    disclosures: list[str],
    row_counter: list[int],
) -> None:
    # LEFT JOIN std_sales_orders + 核销不可解析额单列披露（Opus P1-3）
    # 按结算主体同向累计小额拆单缺口（严禁正负相抵，Fable P1-7）+ 按 as_of_date 截止
    rows = _query(
        session,
        """
WITH alloc AS (
    SELECT a.payment_id,
           SUM(a.amount_cents) AS allocated_cents,
           COALESCE(SUM(a.amount_cents) FILTER (WHERE o.order_id IS NULL), 0) AS unverified_cents,
           array_remove(array_agg(o.doc_no ORDER BY o.doc_no), NULL) AS order_docs
    FROM std_payment_allocations a
    LEFT JOIN std_sales_orders o ON o.order_id = a.order_id AND o.tenant_id = :t
    WHERE a.tenant_id = :t
    GROUP BY a.payment_id
)
SELECT p.doc_no, p.amount_cents,
       al.allocated_cents,
       COALESCE(al.unverified_cents, 0) AS unverified_cents,
       COALESCE(al.order_docs, '{}'::text[]) AS order_docs,
       COALESCE(c.billing_customer_id, p.customer_id) AS entity_id, p.source_system
FROM std_payments p
LEFT JOIN alloc al ON al.payment_id = p.payment_id
LEFT JOIN std_customers c ON c.customer_id = p.customer_id AND c.tenant_id = :t
WHERE p.tenant_id = :t AND p.business_date <= :as_of
ORDER BY p.doc_no
""",
        {"t": tenant_id, "as_of": as_of_date},
        disclosures,
        "sf_02_payment_vs_ar_gap",
        row_counter,
    )
    if rows is None:
        return
    # 追踪同结算主体下未达单笔阈值的同向拆单缺口（pos 与 neg 分开累计，绝不对冲）
    sub_pos: dict[int, tuple[int, list[str]]] = {}
    sub_neg: dict[int, tuple[int, list[str]]] = {}
    unverified_alloc_discs: list[str] = []
    sources_with_allocations = {row[6] for row in rows if row[2] is not None}
    missing = 0
    for doc_no, amount, allocated, unverified, order_docs, entity_id, source in rows:
        if allocated is None:
            missing += 1
            # 整个来源没有核销明细时只报一次资料缺口，避免按每笔回款误报损失。
            if source in sources_with_allocations and abs(amount) >= ar_gap_limit_cents:
                alerts.append(
                    _alert(
                        "sf_02_payment_vs_ar_gap",
                        SEVERITY_WARNING,
                        f"收款单 {doc_no} 缺少核销明细，请核对分配记录",
                        billing_customer_id=entity_id,
                        evidence_docs=[str(doc_no)],
                        missing_data_disclosure="核销金额及差额待核",
                        source_entity_key=f"pay:{doc_no}",
                    )
                )
            continue
        if int(unverified) > 0:
            unverified_alloc_discs.append(
                f"sf_02 收款单 {doc_no} 有 {_fmt_yuan(int(unverified))} "
                "核销对应订单不可见或不存在，无法核验核销去向"
            )
        gap = int(amount) - int(allocated)
        docs = [str(doc_no)] + [str(d) for d in order_docs]
        eid = int(entity_id) if entity_id is not None else None
        if abs(gap) >= ar_gap_limit_cents:
            direction = "收款未全额核销" if gap > 0 else "核销超过实收金额"
            alerts.append(
                _alert(
                    "sf_02_payment_vs_ar_gap",
                    SEVERITY_CRITICAL,
                    f"收款单 {doc_no} 实收 {_fmt_yuan(int(amount))}、"
                    f"已核销 {_fmt_yuan(int(allocated))}，"
                    f"{direction}，缺口 {_fmt_yuan(abs(gap))}",
                    amount_cents=abs(gap),
                    billing_customer_id=eid,
                    evidence_docs=docs[:8],
                    source_entity_key=f"pay:{doc_no}",
                )
            )
        elif gap != 0 and eid is not None:
            bucket = sub_pos if gap > 0 else sub_neg
            prev_sum, prev_docs = bucket.get(eid, (0, []))
            bucket[eid] = (prev_sum + abs(gap), prev_docs + docs)
    if missing:
        disclosures.append(f"sf_02 有 {missing} 张收款单缺少核销分配记录，核销金额及差额待核")
    _emit_capped_disclosures(
        disclosures,
        unverified_alloc_discs,
        lambda rem, tot: (
            f"sf_02 另有 {rem} 张收款单（合计 {tot} 张）存在不可见或不存在的核销订单，"
            "无法核验核销去向"
        ),
    )

    for direction, bucket in (
        ("收款未全额核销", sub_pos),
        ("核销超过实收金额", sub_neg),
    ):
        for eid, (cum_gap, ev_docs) in sorted(bucket.items()):
            if cum_gap < ar_gap_limit_cents:
                continue
            dedup_docs = list(dict.fromkeys(ev_docs))[:8]
            alerts.append(
                _alert(
                    "sf_02_payment_vs_ar_gap",
                    SEVERITY_CRITICAL,
                    f"结算主体 #{eid} 多笔收款单累计{direction}缺口 {_fmt_yuan(cum_gap)}"
                    f"（拆单累计已达阈值 {_fmt_yuan(ar_gap_limit_cents)}）",
                    amount_cents=cum_gap,
                    billing_customer_id=eid,
                    evidence_docs=dedup_docs,
                    source_entity_key=f"cum:{direction}:{eid}",
                )
            )


def _check_sf03(
    session: Session,
    tenant_id: str,
    as_of_date: date,
    neg_stock_limit: float,
    alerts: list[SafetyFloorAlert],
    disclosures: list[str],
    row_counter: list[int],
) -> None:
    rows = _query(
        session,
        f"""
SELECT DISTINCT ON (s.warehouse_id, s.product_id)
       s.snapshot_id, s.on_hand, s.warehouse_id, s.product_id,
       w.name AS warehouse_name, p.sku
FROM std_inventory_snapshots s
LEFT JOIN std_warehouses w ON w.warehouse_id = s.warehouse_id AND w.tenant_id = :t
LEFT JOIN std_products p ON p.product_id = s.product_id AND p.tenant_id = :t
WHERE s.tenant_id = :t AND s.snapshot_date <= :as_of
  AND {snapshot_filter(session, "inventory", "s", as_of_date)}
ORDER BY s.warehouse_id, s.product_id, s.snapshot_date DESC, s.snapshot_id DESC
""",
        {"t": tenant_id, "as_of": as_of_date},
        disclosures,
        "sf_03_large_negative_stock",
        row_counter,
    )
    if rows is None:
        return
    count_rows = _query(
        session,
        """
SELECT warehouse_name
FROM std_stock_counts
WHERE tenant_id = :t AND business_date >= :cutoff AND business_date <= :as_of
GROUP BY warehouse_name
""",
        {
            "t": tenant_id,
            "cutoff": date.fromordinal(as_of_date.toordinal() - 90),
            "as_of": as_of_date,
        },
        disclosures,
        "sf_03_large_negative_stock",
        row_counter,
    )
    counted: set[str] | None = (
        None if count_rows is None else {str(name).strip() for (name,) in count_rows}
    )

    sf03_invisible_discs: list[str] = []
    for snapshot_id, on_hand, wh_id, prod_id, warehouse_name, sku in rows:
        if on_hand is None or float(on_hand) >= 0 or abs(float(on_hand)) < neg_stock_limit:
            continue
        wh_label = str(warehouse_name) if warehouse_name is not None else f"warehouse#{wh_id}"
        sku_label = str(sku) if sku is not None else f"product#{prod_id}"
        notes: list[str] = []
        if warehouse_name is None or sku is None:
            notes.append("仓库或商品主数据不可见（已按外键编号留痕）")
            sf03_invisible_discs.append(
                f"sf_03 {wh_label}/{sku_label} 负库存快照主数据不可见，已按 ID 告警并单列披露"
            )
        if counted is None:
            notes.append("盘点记录权限不可见，未盘点状态无法确认")
        elif warehouse_name is None or str(warehouse_name).strip() not in counted:
            notes.append("账面未盘点")
        stock_note: str | None = "；".join(notes) if notes else None
        alerts.append(
            _alert(
                "sf_03_large_negative_stock",
                SEVERITY_CRITICAL,
                f"{wh_label}/{sku_label} 最新快照大额负库存 {on_hand}，暂停库存类指标",
                billing_customer_id=None,
                evidence_docs=[f"INV-{int(snapshot_id)}"],
                missing_data_disclosure=stock_note,
                source_entity_key=f"inv:{int(wh_id)}:{int(prod_id)}",
            )
        )
    _emit_capped_disclosures(
        disclosures,
        sf03_invisible_discs,
        lambda rem, tot: (
            f"sf_03 另有 {rem} 条负库存快照（合计 {tot} 条）主数据不可见，均已按 ID 告警并单列披露"
        ),
    )


def _check_sf04(
    session: Session,
    tenant_id: str,
    as_of_date: date,
    large_return_cents: int,
    alerts: list[SafetyFloorAlert],
    disclosures: list[str],
    row_counter: list[int],
) -> None:
    # 去掉末尾 , 0：缺金额退货单必须显式披露，绝不按 0 静默放行（Opus P1-4）；按 as_of_date 截止
    returns = _query(
        session,
        """
SELECT r.doc_no, r.business_date, r.is_reversal, r.original_doc_id, r.reason,
       COALESCE(
           r.header_return_amount_cents,
           (SELECT SUM(rl.trade_qty * rl.trade_unit_price_cents)
            FROM std_return_lines rl
            WHERE rl.return_id = r.return_id AND rl.tenant_id = :t)
       ) AS amount_cents,
       orig.business_date AS original_date,
       COALESCE(c.billing_customer_id, r.customer_id) AS entity_id
FROM std_returns r
LEFT JOIN std_returns orig ON orig.return_id = r.original_doc_id AND orig.tenant_id = :t
LEFT JOIN std_customers c ON c.customer_id = r.customer_id AND c.tenant_id = :t
WHERE r.tenant_id = :t
  AND r.return_status = 'confirmed'
  AND r.business_date <= :as_of
  AND (
      r.is_reversal = TRUE
      OR NOT EXISTS (
          SELECT 1 FROM std_returns rrv
           WHERE rrv.tenant_id = r.tenant_id AND rrv.is_reversal = TRUE
             AND rrv.return_status = 'confirmed' AND rrv.original_doc_id = r.return_id
             AND rrv.business_date <= :as_of
      )
  )
""",
        {"t": tenant_id, "as_of": as_of_date},
        disclosures,
        "sf_04_large_return_or_reversal",
        row_counter,
    )
    if returns is not None:
        missing_ret_amt_discs: list[str] = []
        missing_ret_orig_discs: list[str] = []
        for doc_no, biz_date, is_rev, orig_id, reason, amount, orig_date, entity_id in returns:
            if amount is None:
                missing_ret_amt_discs.append(
                    f"sf_04 退货单 {doc_no} 金额缺失（单头与明细均为空），"
                    "未判定是否大额，绝不报平安"
                )
            elif int(amount) >= large_return_cents:
                amt = int(amount)
                alerts.append(
                    _alert(
                        "sf_04_large_return_or_reversal",
                        SEVERITY_CRITICAL,
                        f"退货单 {doc_no} 单笔金额 {_fmt_yuan(amt)} "
                        f"超过大额线 {_fmt_yuan(large_return_cents)}（原因：{reason or '未填'}）",
                        amount_cents=amt,
                        billing_customer_id=int(entity_id) if entity_id is not None else None,
                        evidence_docs=[str(doc_no)],
                        source_entity_key=f"ret:{doc_no}",
                    )
                )
            if is_rev:
                _reversal_alert(
                    alerts,
                    "退货红冲单",
                    str(doc_no),
                    biz_date,
                    orig_date,
                    int(entity_id) if entity_id is not None else None,
                )
                if orig_id is None:
                    missing_ret_orig_discs.append(
                        f"sf_04 单列披露：退货红冲单 {doc_no} 缺 original_doc_id，"
                        "红冲与原单的对应关系无法核验"
                    )
        _emit_capped_disclosures(
            disclosures,
            missing_ret_amt_discs,
            lambda rem, tot: (
                f"sf_04 另有 {rem} 张退货单（合计 {tot} 张）金额缺失，未判定是否大额，绝不报平安"
            ),
        )
        _emit_capped_disclosures(
            disclosures,
            missing_ret_orig_discs,
            lambda rem, tot: (
                f"sf_04 单列披露：另有 {rem} 张退货红冲单（合计 {tot} 张）缺 original_doc_id，"
                "红冲与原单的对应关系无法核验"
            ),
        )

    orders = _query(
        session,
        """
SELECT o.doc_no, o.business_date, o.is_reversal, o.original_doc_id,
       orig.business_date AS original_date,
       o.billing_customer_id AS entity_id
FROM std_sales_orders o
LEFT JOIN std_sales_orders orig ON orig.order_id = o.original_doc_id AND orig.tenant_id = :t
WHERE o.tenant_id = :t AND o.is_reversal AND o.order_status = 'confirmed'
  AND o.business_date <= :as_of
""",
        {"t": tenant_id, "as_of": as_of_date},
        disclosures,
        "sf_04_large_return_or_reversal",
        row_counter,
    )
    if orders is not None:
        missing_ord_orig_discs: list[str] = []
        for doc_no, biz_date, is_rev, orig_id, orig_date, entity_id in orders:
            if is_rev:
                _reversal_alert(
                    alerts,
                    "订单红冲单",
                    str(doc_no),
                    biz_date,
                    orig_date,
                    int(entity_id) if entity_id is not None else None,
                )
                if orig_id is None:
                    missing_ord_orig_discs.append(
                        f"sf_04 单列披露：订单红冲单 {doc_no} 缺 original_doc_id，"
                        "红冲与原单的对应关系无法核验"
                    )
        _emit_capped_disclosures(
            disclosures,
            missing_ord_orig_discs,
            lambda rem, tot: (
                f"sf_04 单列披露：另有 {rem} 张订单红冲单（合计 {tot} 张）缺 original_doc_id，"
                "红冲与原单的对应关系无法核验"
            ),
        )


def _reversal_alert(
    alerts: list[SafetyFloorAlert],
    kind: str,
    doc_no: str,
    biz_date: Any,
    orig_date: Any,
    entity_id: int | None,
) -> None:
    cross_month = (
        biz_date is not None
        and orig_date is not None
        and (biz_date.year, biz_date.month) != (orig_date.year, orig_date.month)
    )
    detail = f"{kind} {doc_no}（业务日期 {biz_date or '缺失'}）"
    if cross_month:
        detail += f"为跨月红冲，原单业务日期 {orig_date}，影响已冻结月度指标"
    alerts.append(
        _alert(
            "sf_04_large_return_or_reversal",
            SEVERITY_CRITICAL if (cross_month or orig_date is None) else SEVERITY_WARNING,
            detail,
            billing_customer_id=entity_id,
            evidence_docs=[doc_no],
            source_entity_key=f"rev:{kind}:{doc_no}",
        )
    )


def _check_sf05(
    session: Session,
    tenant_id: str,
    as_of_date: date,
    alerts: list[SafetyFloorAlert],
    disclosures: list[str],
    row_counter: list[int],
) -> None:
    rows = _query(
        session,
        """
SELECT p.policy_id, p.name, p.valid_to, o.doc_no,
       (l.trade_qty * l.trade_unit_price_cents) AS line_amount_cents
FROM std_policies p
JOIN std_sales_order_lines l ON l.gift_promo_id = p.policy_id AND l.tenant_id = :t
JOIN std_sales_orders o ON o.order_id = l.order_id AND o.tenant_id = :t
WHERE p.tenant_id = :t
  AND o.order_status = 'confirmed'
  AND NOT o.is_reversal
  AND NOT EXISTS (
      SELECT 1 FROM std_sales_orders rv
       WHERE rv.tenant_id = o.tenant_id AND rv.is_reversal = TRUE
         AND rv.order_status = 'confirmed' AND rv.original_doc_id = o.order_id
         AND rv.business_date <= :as_of
  )
  AND p.valid_to < :as_of
  AND o.business_date > p.valid_to
  AND o.business_date <= :as_of
""",
        {"t": tenant_id, "as_of": as_of_date},
        disclosures,
        "sf_05_expired_policy_in_use",
        row_counter,
    )
    if rows is not None:
        per_policy: dict[int, dict[str, Any]] = {}
        for policy_id, name, valid_to, doc_no, line_amount in rows:
            info = per_policy.setdefault(
                int(policy_id), {"name": name, "valid_to": valid_to, "docs": [], "amount": 0}
            )
            info["docs"].append(str(doc_no))
            info["amount"] += int(line_amount or 0)
        for policy_id, info in sorted(per_policy.items()):
            alerts.append(
                _alert(
                    "sf_05_expired_policy_in_use",
                    SEVERITY_CRITICAL,
                    f"政策 {info['name']}（valid_to {info['valid_to']}）已过期，"
                    f"过期后仍有 {len(set(info['docs']))} 张订单引用其费用",
                    amount_cents=info["amount"],
                    evidence_docs=sorted(set(info["docs"]))[:8],
                    source_entity_key=f"pol:{policy_id}",
                )
            )

    unbounded = _query(
        session,
        """
SELECT name FROM std_policies
WHERE tenant_id = :t AND (valid_from IS NULL OR valid_to IS NULL)
ORDER BY policy_id
""",
        {"t": tenant_id},
        disclosures,
        "sf_05_expired_policy_in_use",
        row_counter,
    )
    if unbounded is not None:
        for (name,) in unbounded[:10]:
            disclosures.append(
                f"sf_05 政策 {name} 缺生效区间（valid_from/valid_to 为空），"
                "拒绝自动生效，待补录区间后复核"
            )
        if len(unbounded) > 10:
            disclosures.append(f"sf_05 另有 {len(unbounded) - 10} 条缺生效区间政策已拒绝自动生效")


def _check_sf06(
    session: Session,
    tenant_id: str,
    as_of_date: date,
    near_expiry_days: int,
    alerts: list[SafetyFloorAlert],
    disclosures: list[str],
    row_counter: list[int],
) -> None:
    inverted = _query(
        session,
        f"""
SELECT l.line_id, o.doc_no, l.product_id, p.sku,
       l.trade_qty, l.trade_unit_price_cents, l.base_qty,
       COALESCE(
           CASE WHEN NULLIF(l.cost_amount_cents, 0) IS NOT NULL AND l.base_qty > 0
                THEN l.cost_amount_cents::numeric / l.base_qty END,
           NULLIF(l.unit_cost_cents, 0)
       ) AS eff_unit_cost_cents,
       ROUND(COALESCE(NULLIF(l.cost_amount_cents, 0), l.base_qty * NULLIF(l.unit_cost_cents, 0))
             - (l.trade_qty * l.trade_unit_price_cents), 0)::BIGINT AS loss_cents
FROM {COSTED_SALES_LINES_SQL} l
JOIN std_sales_orders o ON o.order_id = l.order_id AND o.tenant_id = :t
LEFT JOIN std_products p ON p.product_id = l.product_id AND p.tenant_id = :t
WHERE l.tenant_id = :t AND NOT l.is_free_gift
  AND o.order_status = 'confirmed' AND COALESCE(o.is_reversal, FALSE) = FALSE
  AND NOT EXISTS (
      SELECT 1 FROM std_sales_orders rv
       WHERE rv.tenant_id = o.tenant_id AND rv.is_reversal = TRUE
         AND rv.order_status = 'confirmed' AND rv.original_doc_id = o.order_id
         AND rv.business_date <= :as_of
  )
  AND o.business_date <= :as_of
  AND l.trade_qty > 0 AND l.base_qty > 0
  AND COALESCE(NULLIF(l.cost_amount_cents, 0), NULLIF(l.unit_cost_cents, 0)) > 0
  AND (l.trade_qty * l.trade_unit_price_cents)
      < COALESCE(NULLIF(l.cost_amount_cents, 0), l.base_qty * NULLIF(l.unit_cost_cents, 0))
""",
        {"t": tenant_id, "as_of": as_of_date},
        disclosures,
        "sf_06_verified_cost_inversion_and_near_expiry",
        row_counter,
    )
    if inverted is not None:
        inv_invisible_discs: list[str] = []
        for line_id, doc_no, prod_id, sku, t_qty, price, b_qty, cost, loss in inverted:
            sku_label = str(sku) if sku is not None else f"product#{prod_id}"
            if sku is None:
                inv_invisible_discs.append(
                    f"sf_06 订单 {doc_no} 商品主数据不可见（{sku_label}），已保留倒挂告警"
                )
            if t_qty == b_qty:
                eff_uc = round_cents_decimal(Decimal(str(cost)))
                inv_detail = (
                    f"订单 {doc_no} 的 {sku_label} 成本倒挂：售价 {_fmt_yuan(int(price))} "
                    f"< 成本 {_fmt_yuan(eff_uc)}，行亏损 {_fmt_yuan(int(loss))}"
                )
            else:
                line_rev = round_cents_decimal(Decimal(str(t_qty)) * Decimal(int(price)))
                line_cost = round_cents_decimal(Decimal(str(b_qty)) * Decimal(str(cost)))
                inv_detail = (
                    f"订单 {doc_no} 的 {sku_label} 成本倒挂（多单位）："
                    f"行收入 {_fmt_yuan(line_rev)} "
                    f"< 行成本 {_fmt_yuan(line_cost)}，行亏损 {_fmt_yuan(int(loss))}"
                )
            alerts.append(
                _alert(
                    "sf_06_verified_cost_inversion_and_near_expiry",
                    SEVERITY_CRITICAL,
                    inv_detail,
                    amount_cents=int(loss),
                    evidence_docs=[str(doc_no)],
                    source_entity_key=f"sline:{int(line_id)}",
                )
            )
        _emit_capped_disclosures(
            disclosures,
            inv_invisible_discs,
            lambda rem, tot: (
                f"sf_06 另有 {rem} 条倒挂明细（合计 {tot} 条）商品主数据不可见，均已保留倒挂告警"
            ),
        )

    missing_cost = _query(
        session,
        f"""
SELECT COALESCE(p.sku, 'product#' || l.product_id::text) AS sku_label, COUNT(*) AS missing_lines
FROM {COSTED_SALES_LINES_SQL} l
JOIN std_sales_orders o ON o.order_id = l.order_id AND o.tenant_id = :t
LEFT JOIN std_products p ON p.product_id = l.product_id AND p.tenant_id = :t
WHERE l.tenant_id = :t AND NOT l.is_free_gift
  AND o.order_status = 'confirmed'
  AND NOT o.is_reversal
  AND NOT EXISTS (
      SELECT 1 FROM std_sales_orders rv
       WHERE rv.tenant_id = o.tenant_id AND rv.is_reversal = TRUE
         AND rv.order_status = 'confirmed' AND rv.original_doc_id = o.order_id
         AND rv.business_date <= :as_of
  )
  AND o.business_date <= :as_of
  AND (COALESCE(NULLIF(l.cost_amount_cents, 0), NULLIF(l.unit_cost_cents, 0)) IS NULL)
GROUP BY COALESCE(p.sku, 'product#' || l.product_id::text)
ORDER BY COUNT(*) DESC, COALESCE(p.sku, 'product#' || l.product_id::text) ASC
""",
        {"t": tenant_id, "as_of": as_of_date},
        disclosures,
        "sf_06_verified_cost_inversion_and_near_expiry",
        row_counter,
    )
    if missing_cost is not None:
        missing_cost_discs = [
            f"sf_06 {sku_label} 有 {int(missing_lines)} 行非赠品缺成本或零成本，"
            "亏损额不可推算（绝不推算），待补成本后复核"
            for sku_label, missing_lines in missing_cost
        ]
        rem_missing_lines = sum(
            int(ml) for _, ml in missing_cost[_MAX_PER_CATEGORY_DISCLOSURES:]
        )
        total_missing_lines = sum(int(ml) for _, ml in missing_cost)
        _emit_capped_disclosures(
            disclosures,
            missing_cost_discs,
            lambda rem, tot: (
                f"sf_06 另有 {rem} 个 SKU（{rem_missing_lines} 行；合计 {tot} 个 SKU / "
                f"{total_missing_lines} 行）缺成本或零成本，"
                "亏损额不可推算（绝不推算），待补成本后复核"
            ),
        )

    # LEFT JOIN std_warehouses / std_products，防主数据不可见静默漏报临期（Fable P1-4）；
    # 按 (warehouse_id, product_id) 取截至 as_of 的最新快照，防止已出清/替换的旧效期批次复活告警
    expiry_rows = _query(
        session,
        f"""
WITH latest_snap AS (
    SELECT warehouse_id, product_id, MAX(snapshot_date) AS max_date
    FROM std_inventory_snapshots inv
    WHERE tenant_id = :t AND snapshot_date <= :as_of
      AND {snapshot_filter(session, "inventory", "inv", as_of_date)}
    GROUP BY warehouse_id, product_id
)
SELECT s.snapshot_id, s.on_hand, s.expiry_date, s.warehouse_id, s.product_id,
       w.name AS warehouse_name, w.is_sellable, p.sku, p.unit_cost_cents
FROM std_inventory_snapshots s
JOIN latest_snap ls
  ON ls.warehouse_id = s.warehouse_id
 AND ls.product_id = s.product_id
 AND ls.max_date = s.snapshot_date
LEFT JOIN std_warehouses w ON w.warehouse_id = s.warehouse_id AND w.tenant_id = :t
LEFT JOIN std_products p ON p.product_id = s.product_id AND p.tenant_id = :t
WHERE s.tenant_id = :t
ORDER BY s.warehouse_id, s.product_id, s.expiry_date ASC NULLS LAST, s.snapshot_id DESC
""",
        {"t": tenant_id, "as_of": as_of_date},
        disclosures,
        "sf_06_verified_cost_inversion_and_near_expiry",
        row_counter,
    )
    if expiry_rows is None:
        return
    expiry_cutoff = date.fromordinal(as_of_date.toordinal() + near_expiry_days)
    invisible_wh_discs: list[str] = []
    missing_expiry_discs: list[str] = []
    for (
        snapshot_id,
        on_hand,
        expiry,
        wh_id,
        prod_id,
        warehouse_name,
        is_sellable,
        sku,
        cost,
    ) in expiry_rows:
        if on_hand is None or float(on_hand) <= 0:
            continue
        wh_label = str(warehouse_name) if warehouse_name is not None else f"warehouse#{wh_id}"
        sku_label = str(sku) if sku is not None else f"product#{prod_id}"
        if is_sellable is None:
            invisible_wh_discs.append(
                f"sf_06 {wh_label}/{sku_label} 仓库主数据不可见，"
                "可售属性与临期状态未能核验，单列披露"
            )
            continue
        if not is_sellable:
            continue
        if expiry is None:
            missing_expiry_discs.append(
                f"sf_06 {wh_label}/{sku_label} 可售仓有库存但缺效期数据，"
                "临期状态无法核验，单列披露"
            )
            continue
        if expiry > expiry_cutoff:
            continue
        amount: int | None = None
        if cost is not None and int(cost) > 0:
            amount = round_cents_decimal(Decimal(str(on_hand)) * Decimal(int(cost)))
        alerts.append(
            _alert(
                "sf_06_verified_cost_inversion_and_near_expiry",
                SEVERITY_WARNING,
                f"{wh_label}/{sku_label} 可售仓临期（效期 {expiry}，数量 {on_hand}）",
                amount_cents=amount,
                evidence_docs=[f"INV-{int(snapshot_id)}"],
                source_entity_key=f"exp:{int(wh_id)}:{int(prod_id)}:{expiry}",
            )
        )
    _emit_capped_disclosures(
        disclosures,
        invisible_wh_discs,
        lambda rem, tot: (
            f"sf_06 另有 {rem} 条库存记录（合计 {tot} 条）仓库主数据不可见，"
            "可售属性与临期状态未能核验，单列披露"
        ),
    )
    _emit_capped_disclosures(
        disclosures,
        missing_expiry_discs,
        lambda rem, tot: (
            f"sf_06 另有 {rem} 条可售仓有库存记录（合计 {tot} 条）缺效期数据，"
            "临期状态无法核验，单列披露"
        ),
    )


def evaluate_safety_floor(
    session: Session,
    tenant_id: str,
    *,
    as_of_date: date,
    credit_limit_cents: int = 500_000,
    ar_gap_limit_cents: int = 10_000,
    neg_stock_limit: float = 50.0,
    large_return_cents: int = 200_000,
    near_expiry_days: int = 30,
) -> SafetyFloorReport:
    """在调用者 RLS 会话内评估 6 项不可降级安全带（硬阈值校验 + 独立异常隔离 + 零数据必披露）。"""
    _validate_bounds(
        tenant_id,
        credit_limit_cents=credit_limit_cents,
        ar_gap_limit_cents=ar_gap_limit_cents,
        neg_stock_limit=neg_stock_limit,
        large_return_cents=large_return_cents,
        near_expiry_days=near_expiry_days,
    )
    alerts: list[SafetyFloorAlert] = []
    disclosures: list[str] = []
    row_counter = [0]
    checks: tuple[tuple[str, Callable[[], None]], ...] = (
        (
            "sf_01_ar_overdue_or_credit_breach",
            lambda: _check_sf01(
                session, tenant_id, as_of_date, credit_limit_cents, alerts, disclosures, row_counter
            ),
        ),
        (
            "sf_02_payment_vs_ar_gap",
            lambda: _check_sf02(
                session,
                tenant_id,
                as_of_date,
                ar_gap_limit_cents,
                alerts,
                disclosures,
                row_counter,
            ),
        ),
        (
            "sf_03_large_negative_stock",
            lambda: _check_sf03(
                session, tenant_id, as_of_date, neg_stock_limit, alerts, disclosures, row_counter
            ),
        ),
        (
            "sf_04_large_return_or_reversal",
            lambda: _check_sf04(
                session,
                tenant_id,
                as_of_date,
                large_return_cents,
                alerts,
                disclosures,
                row_counter,
            ),
        ),
        (
            "sf_05_expired_policy_in_use",
            lambda: _check_sf05(session, tenant_id, as_of_date, alerts, disclosures, row_counter),
        ),
        (
            "sf_06_verified_cost_inversion_and_near_expiry",
            lambda: _check_sf06(
                session, tenant_id, as_of_date, near_expiry_days, alerts, disclosures, row_counter
            ),
        ),
    )
    for inv_id, check in checks:
        try:
            check()
        except Exception as exc:
            disclosures.append(
                f"{inv_id} 执行异常（{exc.__class__.__name__}）：本安全带本次未确认，不视为平安"
            )
    if row_counter[0] == 0 and not alerts:
        disclosures.append("本次无可评估经营数据（6 项安全带均返回 0 行），不视为平安")
    return SafetyFloorReport(
        as_of_date=as_of_date,
        alerts=alerts,
        disclosures=disclosures,
        cannot_be_disabled=True,
    )
