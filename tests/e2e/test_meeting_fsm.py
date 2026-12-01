"""议事状态机 3 大必测压测（WO-07 放行门禁）。

1. 现货够信用超限 -> PENDING_DECISION（需老板特批）；
2. 政策过期 -> PENDING_DECISION（需重谈或特批），绝不按有效执行；
3. 只查一个数 -> 不走议事，不产出结论，如实回答事实。
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import text

from shangmao.orchestrator.meeting_fsm import Conclusion, MeetingRequest, run_meeting

pytestmark = pytest.mark.e2e

TODAY = date(2026, 11, 25)


@pytest.fixture()
def fsm_seed(seed):
    tenant = seed.tenant_id
    with seed.session() as s:
        s.execute(text("INSERT INTO meeting_approvers (tenant_id, user_id, intent)"
                       " VALUES (:t, 'boss-1', 'approve_order')"), {"t": tenant})
        s.execute(
            text("INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                 " VALUES (:t, now(), 'seed', :h)"),
            {"t": tenant, "h": f"fsm-{tenant}"},
        )
        s.execute(
            text("INSERT INTO std_customers (tenant_id, name, customer_role)"
                 " VALUES (:t, '议事客户', 'terminal')"),
            {"t": tenant},
        )
        cid = s.execute(
            text("SELECT customer_id FROM std_customers WHERE tenant_id = :t"), {"t": tenant}
        ).scalar()
        s.execute(
            text("INSERT INTO std_products (tenant_id, sku, name, base_category)"
                 " VALUES (:t, 'P-FSM', '议事商品', '乳品')"),
            {"t": tenant},
        )
        pid = s.execute(
            text("SELECT product_id FROM std_products WHERE tenant_id = :t"), {"t": tenant}
        ).scalar()
        s.execute(
            text("INSERT INTO std_warehouses (tenant_id, name, warehouse_type)"
                 " VALUES (:t, '主仓', 'main')"),
            {"t": tenant},
        )
        wh = s.execute(
            text("SELECT warehouse_id FROM std_warehouses WHERE tenant_id = :t"), {"t": tenant}
        ).scalar()
        # 现货 100 箱（可售=在库-占用）
        s.execute(
            text("INSERT INTO std_inventory_snapshots"
                 " (tenant_id, snapshot_date, warehouse_id, product_id,"
                 "  on_hand, allocated, available)"
                 " VALUES (:t, '2026-11-24', :w, :p, 120, 20, 100)"),
            {"t": tenant, "w": wh, "p": pid},
        )
        # 应收 900.00 元
        s.execute(
            text("INSERT INTO std_ar_snapshots"
                 " (tenant_id, snapshot_date, customer_id, balance_cents)"
                 " VALUES (:t, '2026-11-24', :c, 90000)"),
            {"t": tenant, "c": cid},
        )
        # 已过期政策（11-11 截止）与有效政策
        s.execute(
            text("INSERT INTO std_policies (tenant_id, name, valid_from, valid_to) VALUES"
                 " (:t, '双十一搭赠', '2026-11-01', '2026-11-11'),"
                 " (:t, '全年陈列', '2026-01-01', '2026-12-31')"),
            {"t": tenant},
        )
        expired_pid = s.execute(
            text("SELECT policy_id FROM std_policies WHERE tenant_id = :t AND name = '双十一搭赠'"),
            {"t": tenant},
        ).scalar()
        s.commit()
    return tenant, int(cid), int(expired_pid)


class TestStressScenarios:
    def test_stock_ok_but_credit_exceeded(self, fsm_seed, as_role):
        """现货 100 箱够 50 箱；但应收 900 + 本单 200 > 额度 1000 -> 待老板特批。"""
        tenant, cid, _ = fsm_seed
        with as_role(tenant, "boss-1", "boss") as s:
            result = run_meeting(s, tenant, MeetingRequest(
                intent="approve_order", tenant_id=tenant, customer_id=cid,
                sku="P-FSM", qty=Decimal("50"), order_amount_cents=200_00,
                credit_limit_cents=1000_00, today=TODAY,
            ))
            assert result.conclusion is Conclusion.PENDING_DECISION
            assert any("信用超限" in r for r in result.reasons)
            assert result.steps_executed == [
                "prefetch_facts", "analyze_sales", "analyze_stock",
                "analyze_credit", "draft_options", "conclude",
            ]

    def test_stock_ok_credit_ok_needs_human_approval(self, fsm_seed, as_role):
        """条件全满足也只是建议：无有权人批准 -> PENDING；老板明确批准 -> APPROVED。"""
        tenant, cid, _ = fsm_seed
        with as_role(tenant, "boss-1", "boss") as s:
            result = run_meeting(s, tenant, MeetingRequest(
                intent="approve_order", tenant_id=tenant, customer_id=cid,
                sku="P-FSM", qty=Decimal("50"), order_amount_cents=50_00,
                credit_limit_cents=1000_00, today=TODAY,
            ))
            assert result.conclusion is Conclusion.PENDING_DECISION
            assert any("待有权人" in r for r in result.reasons)
            approved = run_meeting(s, tenant, MeetingRequest(
                intent="approve_order", tenant_id=tenant, customer_id=cid,
                sku="P-FSM", qty=Decimal("50"), order_amount_cents=50_00,
                credit_limit_cents=1000_00, today=TODAY,
                approver_user_id="boss-1",
            ))
            assert approved.conclusion is Conclusion.APPROVED_DECISION

    def test_approval_requires_current_authorized_user(self, fsm_seed, as_role):
        tenant, cid, _ = fsm_seed
        with as_role(tenant, "finance-1", "finance") as s:
            result = run_meeting(s, tenant, MeetingRequest(
                intent="approve_order", tenant_id=tenant, customer_id=cid, sku="P-FSM",
                qty=Decimal("10"), order_amount_cents=50_00, credit_limit_cents=1000_00,
                today=TODAY, approver_user_id="finance-1"))
            assert result.conclusion is Conclusion.PENDING_DECISION

    def test_not_yet_effective_policy_cannot_execute(self, fsm_seed, as_role):
        """审计场景：11-25 评议 12-01 才生效的政策 -> 不可执行。"""
        tenant, cid, _ = fsm_seed
        with as_role(tenant, "boss-1", "boss") as s:
            pid = s.execute(
                text("INSERT INTO std_policies (tenant_id, name, valid_from, valid_to)"
                     " VALUES (:t, '十二月满减', '2026-12-01', '2026-12-31')"
                     " RETURNING policy_id"),
                {"t": tenant},
            ).scalar()
            s.commit()
        with as_role(tenant, "boss-1", "boss") as s:
            result = run_meeting(s, tenant, MeetingRequest(
                intent="apply_policy", tenant_id=tenant, customer_id=cid,
                policy_id=int(pid), today=TODAY, approver_user_id="boss-1",
            ))
            assert result.conclusion is Conclusion.PENDING_DECISION
            assert any("才生效" in r for r in result.reasons)
            assert result.facts.policy_valid is False

    def test_expired_policy_never_executed(self, fsm_seed, as_role):
        tenant, cid, expired_pid = fsm_seed
        with as_role(tenant, "boss-1", "boss") as s:
            result = run_meeting(s, tenant, MeetingRequest(
                intent="apply_policy", tenant_id=tenant, customer_id=cid,
                policy_id=expired_pid, today=TODAY,
            ))
            assert result.conclusion is Conclusion.PENDING_DECISION
            assert any("过期" in r for r in result.reasons)
            assert result.facts.policy_valid is False

    def test_query_only_returns_fact_no_verdict(self, fsm_seed, as_role):
        tenant, cid, _ = fsm_seed
        with as_role(tenant, "boss-1", "boss") as s:
            result = run_meeting(s, tenant, MeetingRequest(
                intent="query", tenant_id=tenant,
                query_template="customer_ar_detail", query_params={"customer_id": cid},
                today=TODAY,
            ))
            assert result.conclusion is None
            assert result.fact_answer is not None
            assert "prefetch_facts" in result.steps_executed
            assert len(result.steps_executed) == 1  # 纯查询不跑六步
