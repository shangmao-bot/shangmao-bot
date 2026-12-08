"""净额台账毛利二 + 漏跟检测 + 口径变更流（WO-07）。"""

from __future__ import annotations

from datetime import date

import pytest

from shangmao.finance.fee_ledger import gross_profit_two_cents, upsert_fee_entry
from shangmao.finance.leak_detector import detect_leaks
from shangmao.finance.report_alignment import (
    CaliberStateError,
    active_caliber,
    confirm_caliber_change,
    propose_caliber_change,
)

pytestmark = pytest.mark.unit


class TestGrossProfitTwo:
    def test_gp2_hand_computed(self, seed):
        """手算：毛利一 500.00 + 确认补偿 30.00 − 实际垫付 20.00 = 510.00。"""
        with seed.session() as s:
            upsert_fee_entry(
                s, seed.tenant_id, "2026-11", "厂家甲", "陈列费",
                receivable_cents=5000, received_cents=3000,
                confirmed_comp_cents=3000, advanced_cents=2000,
                due_date="2026-11-30", owner_dept="销售部",
            )
            upsert_fee_entry(
                s, seed.tenant_id, "2026-11", "厂家甲", "进货返利冲减",
                cost_offset_cents=1500, owner_dept="财务部",
            )
            s.commit()
        with seed.session() as s:
            gp2, offset = gross_profit_two_cents(s, seed.tenant_id, "2026-11", 500_00)
            assert gp2 == 510_00
            assert offset == 1500  # 已冲减成本只披露，不加进毛利二

    def test_multiple_entries_sum(self, seed):
        """手算：两笔台账 补偿 10+40=50 垫付 5+15=20 -> gp2 = 1000+50-20=1030.00。"""
        with seed.session() as s:
            upsert_fee_entry(s, seed.tenant_id, "2026-11", "厂家甲", "堆头费",
                             confirmed_comp_cents=1000, advanced_cents=500)
            upsert_fee_entry(s, seed.tenant_id, "2026-11", "平台乙", "服务费",
                             confirmed_comp_cents=4000, advanced_cents=1500)
            s.commit()
        with seed.session() as s:
            gp2, _ = gross_profit_two_cents(s, seed.tenant_id, "2026-11", 1000_00)
            assert gp2 == 1030_00


class TestLeakDetector:
    def test_overdue_and_missing_evidence(self, seed):
        today = date(2026, 11, 25)
        with seed.session() as s:
            upsert_fee_entry(
                s, seed.tenant_id, "2026-10", "厂家甲", "到期未收款",
                receivable_cents=10000, received_cents=4000,
                due_date="2026-11-20", owner_dept="财务部", evidence_status="pending",
            )
            upsert_fee_entry(
                s, seed.tenant_id, "2026-10", "厂家乙", "未到期正常款",
                receivable_cents=8000, received_cents=0,
                due_date="2026-12-31", owner_dept="财务部", evidence_status="complete",
            )
            s.commit()
        with seed.session() as s:
            leaks = detect_leaks(s, seed.tenant_id, today=today)
            kinds = {(le.kind, le.counterparty) for le in leaks}
            assert ("overdue_receivable", "厂家甲") in kinds
            assert ("missing_evidence", "厂家甲") in kinds
            assert not any(cp == "厂家乙" for _, cp in kinds)
            overdue = next(le for le in leaks if le.kind == "overdue_receivable")
            assert overdue.amount_cents == 6000  # 手算：10000-4000


class TestCaliberFlow:
    def test_unconfirmed_change_not_active(self, seed):
        with seed.session() as s:
            nid = propose_caliber_change(
                s, seed.tenant_id, "net_sales", "旧口径", "新口径", proposed_by="finance-1")
            s.commit()
        with seed.session() as s:
            assert active_caliber(s, seed.tenant_id, "net_sales") is None
        with seed.session() as s:
            confirm_caliber_change(s, nid, confirmed_by="ops-1")
            s.commit()
        with seed.session() as s:
            assert active_caliber(s, seed.tenant_id, "net_sales") == "新口径"

    def test_double_confirm_rejected(self, seed):
        with seed.session() as s:
            nid = propose_caliber_change(
                s, seed.tenant_id, "gp1", "旧", "新", proposed_by="finance-1")
            confirm_caliber_change(s, nid, confirmed_by="ops-1")
            s.commit()
        with seed.session() as s, pytest.raises(CaliberStateError):
            confirm_caliber_change(s, nid, confirmed_by="ops-1")
