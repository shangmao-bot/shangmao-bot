"""六步议事状态机（交付四启用，骨架先行）。

约束：
- 预取三域事实（销售/库存/应收信用）置顶，分析步骤只消费事实，不补拍脑袋；
- 六步无环 DAG，每步最多执行一次（硬预算，防死循环防烧 token）；
- 结论只能是 INSUFFICIENT_EVIDENCE / PENDING_DECISION / APPROVED_DECISION；
- 纯查询（只查一个数）不走议事、不产出结论，如实回答事实即返回。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from enum import Enum
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session


class Conclusion(str, Enum):
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
    PENDING_DECISION = "PENDING_DECISION"
    APPROVED_DECISION = "APPROVED_DECISION"


STEPS = (
    "prefetch_facts",
    "analyze_sales",
    "analyze_stock",
    "analyze_credit",
    "draft_options",
    "conclude",
)
MAX_STEPS = len(STEPS)  # 硬预算：每步一次，绝不循环


@dataclass(frozen=True)
class MeetingRequest:
    intent: str                    # approve_order / apply_policy / query
    tenant_id: str
    customer_id: int | None = None
    sku: str | None = None
    qty: Decimal | None = None
    order_amount_cents: int | None = None
    credit_limit_cents: int | None = None  # 老板给定信用额度（首期无 ERP 字段）
    policy_id: int | None = None
    query_template: str | None = None
    query_params: dict[str, Any] | None = None
    today: date = field(default_factory=date.today)
    approver_user_id: str | None = None   # 有权人明确批准才允许 APPROVED


@dataclass
class FactsBundle:
    stock_available: Decimal | None = None
    ar_balance_cents: int | None = None
    policy_valid: bool | None = None
    policy_valid_from: date | None = None
    policy_valid_to: date | None = None
    query_rows: list[dict[str, Any]] | None = None


@dataclass
class MeetingResult:
    intent: str
    conclusion: Conclusion | None     # 纯查询为 None
    reasons: list[str]
    facts: FactsBundle
    steps_executed: list[str] = field(default_factory=list)
    fact_answer: str | None = None    # 纯查询的事实回答


class BudgetExceeded(RuntimeError):
    """超过硬预算：状态机实现出 bug 了，必须 fail。"""


def _prefetch(session: Session, tenant: str, req: MeetingRequest) -> FactsBundle:
    facts = FactsBundle()
    if req.sku is not None:
        row = session.execute(
            text(
                "SELECT SUM(s.available), COUNT(*),"
                "       COUNT(*) FILTER (WHERE s.available IS NULL)"
                " FROM std_inventory_snapshots s"
                " JOIN std_products p ON p.product_id = s.product_id"
                " JOIN std_warehouses w ON w.warehouse_id = s.warehouse_id"
                " WHERE s.tenant_id = :t AND p.sku = :sku AND w.is_sellable"
                "   AND s.snapshot_date = (SELECT MAX(snapshot_date) FROM std_inventory_snapshots"
                "                          WHERE tenant_id = :t)"
            ),
            {"t": tenant, "sku": req.sku},
        ).first()
        if row is None or int(row[1] or 0) == 0 or int(row[2] or 0) > 0 or row[0] is None:
            facts.stock_available = None
        else:
            facts.stock_available = Decimal(str(row[0]))
    if req.customer_id is not None:
        row = session.execute(
            text(
                "SELECT balance_cents FROM std_ar_snapshots"
                " WHERE tenant_id = :t AND customer_id = :c"
                " ORDER BY snapshot_date DESC LIMIT 1"
            ),
            {"t": tenant, "c": req.customer_id},
        ).scalar()
        facts.ar_balance_cents = int(row) if row is not None else None
    if req.policy_id is not None:
        row = session.execute(
            text(
                "SELECT valid_from, valid_to FROM std_policies"
                " WHERE tenant_id = :t AND policy_id = :p"
            ),
            {"t": tenant, "p": req.policy_id},
        ).first()
        if row is not None:
            vf = row[0] if isinstance(row[0], date) else date.fromisoformat(str(row[0]))
            vt = row[1] if isinstance(row[1], date) else date.fromisoformat(str(row[1]))
            facts.policy_valid_from = vf
            facts.policy_valid_to = vt
            facts.policy_valid = vf <= req.today <= vt  # 未生效/已过期都不可执行
    return facts


def run_meeting(session: Session, tenant: str, req: MeetingRequest) -> MeetingResult:
    # 纯查询：不议事、不编结论
    if req.intent == "query":
        from shangmao.semantic.registry import run_query

        if not req.query_template:
            raise ValueError("query 意图必须给 query_template")
        rows = run_query(session, req.query_template, req.query_params or {})
        return MeetingResult(
            intent=req.intent, conclusion=None, reasons=["纯查询，无需议事结论"],
            facts=FactsBundle(query_rows=rows),
            steps_executed=["prefetch_facts"], fact_answer=f"{len(rows)} 行",
        )

    result = MeetingResult(intent=req.intent, conclusion=None, reasons=[], facts=FactsBundle())
    steps_run = 0

    def step(name: str) -> None:
        nonlocal steps_run
        steps_run += 1
        if steps_run > MAX_STEPS:
            raise BudgetExceeded(f"议事超过 {MAX_STEPS} 步硬预算")
        result.steps_executed.append(name)

    step("prefetch_facts")
    result.facts = _prefetch(session, tenant, req)
    f = result.facts

    step("analyze_sales")
    if req.intent == "approve_order" and (req.qty is None or req.order_amount_cents is None):
        result.conclusion = Conclusion.INSUFFICIENT_EVIDENCE
        result.reasons.append("缺订单数量或金额，无法审议")
        return result
    if req.intent == "apply_policy" and f.policy_valid_to is None:
        step("analyze_stock")
        step("analyze_credit")
        step("draft_options")
        step("conclude")
        result.conclusion = Conclusion.INSUFFICIENT_EVIDENCE
        result.reasons.append("政策不存在，无证据可审议")
        return result

    step("analyze_stock")
    if req.intent == "approve_order" and f.stock_available is None:
        result.conclusion = Conclusion.INSUFFICIENT_EVIDENCE
        result.reasons.append("无库存快照，现货情况无证据")
        return result

    step("analyze_credit")
    if req.intent == "approve_order" and f.ar_balance_cents is None:
        result.conclusion = Conclusion.INSUFFICIENT_EVIDENCE
        result.reasons.append("无应收快照，信用情况无证据")
        return result

    step("draft_options")
    step("conclude")
    authorized = req.approver_user_id is not None and bool(session.scalar(
        text("SELECT EXISTS (SELECT FROM meeting_approvers"
             " WHERE tenant_id = :t AND intent = :intent AND user_id = :user"
             " AND user_id = current_setting('app.user_id', true))"),
        {"t": tenant, "intent": req.intent, "user": req.approver_user_id},
    ))
    if req.intent == "approve_order":
        assert req.qty is not None and req.order_amount_cents is not None
        assert f.stock_available is not None and f.ar_balance_cents is not None
        if f.stock_available < req.qty:
            result.conclusion = Conclusion.PENDING_DECISION
            result.reasons.append(
                f"现货不足：可售 {f.stock_available} < 要货 {req.qty}，需采购或调拨")
        elif req.credit_limit_cents is None:
            result.conclusion = Conclusion.INSUFFICIENT_EVIDENCE
            result.reasons.append("缺少客户信用额度")
        elif f.ar_balance_cents + req.order_amount_cents > req.credit_limit_cents:
            result.conclusion = Conclusion.PENDING_DECISION
            result.reasons.append(
                f"信用超限：应收 {f.ar_balance_cents} + 本单 {req.order_amount_cents}"
                f" > 额度 {req.credit_limit_cents}，需老板特批")
        elif not authorized:
            result.conclusion = Conclusion.PENDING_DECISION
            result.reasons.append("现货够、信用内，建议通过；待有权人明确批准")
        else:
            result.conclusion = Conclusion.APPROVED_DECISION
            result.reasons.append(f"现货够、信用内，由 {req.approver_user_id} 批准")
    elif req.intent == "apply_policy":
        if f.policy_valid and authorized:
            result.conclusion = Conclusion.APPROVED_DECISION
            result.reasons.append(
                f"政策在有效期内（{f.policy_valid_from} ~ {f.policy_valid_to}），"
                f"由 {req.approver_user_id} 批准执行")
        elif f.policy_valid:
            result.conclusion = Conclusion.PENDING_DECISION
            result.reasons.append("政策在有效期内，但待有权人明确批准")
        elif f.policy_valid_from is not None and req.today < f.policy_valid_from:
            result.conclusion = Conclusion.PENDING_DECISION
            result.reasons.append(f"政策 {f.policy_valid_from} 才生效，当前不可执行")
        else:
            result.conclusion = Conclusion.PENDING_DECISION
            result.reasons.append(f"政策已于 {f.policy_valid_to} 过期，需重谈或特批")
    else:
        result.conclusion = Conclusion.INSUFFICIENT_EVIDENCE
        result.reasons.append(f"未知意图 {req.intent}，无证据链可议事")
    return result
