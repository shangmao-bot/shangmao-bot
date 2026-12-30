"""审计补修 1 复验：RLS 归属矩阵全表覆盖 + 个人库确认边界。

复验条件（审计 §三.1）：A、B 两线的订单、退货、出库、收款、应收及明细
逐单符合各自归属；销售能存取自己的个人记录；同事在确认前/拒绝后看不到
摘录，确认后只看到授权事实。
"""

from __future__ import annotations

import pytest
from sqlalchemy import text

from shangmao.knowledge.confirmation import (
    MatterStateError,
    confirm_matter,
    create_matter,
    reject_matter,
)
from shangmao.knowledge.personal_kb import add_record, list_own_records
from shangmao.roles.scm import detect_stock_commit_gaps

pytestmark = pytest.mark.contract

TABLES_SCOPED = [
    "std_sales_orders", "std_sales_order_lines", "std_returns", "std_return_lines",
    "std_deliveries", "std_delivery_lines", "std_payments", "std_payment_allocations",
    "std_ar_snapshots",
]


@pytest.fixture
def two_lines(seed):
    """两客户（A/B 线）、各一条订单+退货+出库+收款+应收，归属两名业务员。"""
    t = seed.tenant_id
    with seed.session() as s:
        s.execute(
            text("INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                 " VALUES (:t, now(), 'seed', :h)"),
            {"t": t, "h": f"rls2-{t}"},
        )
        batch = s.execute(text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t"),
                          {"t": t}).scalar()
        ids = {}
        for name in ("A线店", "B线店"):
            ids[name] = s.execute(
                text("INSERT INTO std_customers (tenant_id, name, customer_role)"
                     " VALUES (:t, :n, 'terminal') RETURNING customer_id"),
                {"t": t, "n": name},
            ).scalar()
        pid = s.execute(
            text("INSERT INTO std_products (tenant_id, sku, name, base_category)"
                 " VALUES (:t, 'P1', '品', '乳品') RETURNING product_id"),
            {"t": t},
        ).scalar()
        wh = s.execute(
            text("INSERT INTO std_warehouses (tenant_id, name, warehouse_type)"
                 " VALUES (:t, '主仓', 'main') RETURNING warehouse_id"),
            {"t": t},
        ).scalar()
        for name, rep in (("A线店", "rep-a"), ("B线店", "rep-b")):
            c = ids[name]
            s.execute(
                text('WITH _ins AS (INSERT INTO sync_batches (tenant_id, data_cutoff_at, '
                     'exporter_name, batch_hash) SELECT CAST(:t AS text), now(), '
                     "'test-fixture', 'test-assign-' || CAST(:t AS text) WHERE NOT EXISTS "
                     '(SELECT 1 FROM sync_batches WHERE tenant_id = CAST(:t AS text)) ON '
                     'CONFLICT (tenant_id, batch_hash) DO NOTHING RETURNING batch_id), _b AS '
                     '(SELECT batch_id FROM _ins UNION ALL SELECT batch_id FROM sync_batches '
                     'WHERE tenant_id = CAST(:t AS text)) INSERT INTO std_assignments '
                     '(tenant_id, customer_id, rep_user_id, valid_from, assignment_source, '
                     "import_batch_id) VALUES (:t, :c, :r, '2026-01-01', 'erp_master', (SELECT "
                     'batch_id FROM _b LIMIT 1))'),
                {"t": t, "c": c, "r": rep},
            )
            oid = s.execute(
                text("INSERT INTO std_sales_orders"
                     " (tenant_id, doc_no, business_date, posted_at,"
                     "  billing_customer_id, batch_id)"
                     " VALUES (:t, :dn, '2026-11-10', now(), :c, :b) RETURNING order_id"),
                {"t": t, "dn": f"SO-{name}", "c": c, "b": batch},
            ).scalar()
            lid = s.execute(
                text("INSERT INTO std_sales_order_lines"
                     " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                     "  trade_unit_price_cents, base_unit, base_qty)"
                     " VALUES (:t, :o, :p, '箱', 1, 10000, '瓶', 12) RETURNING line_id"),
                {"t": t, "o": oid, "p": pid},
            ).scalar()
            rid = s.execute(
                text("INSERT INTO std_returns"
                     " (tenant_id, doc_no, business_date, posted_at, customer_id, batch_id)"
                     " VALUES (:t, :dn, '2026-11-11', now(), :c, :b) RETURNING return_id"),
                {"t": t, "dn": f"RT-{name}", "c": c, "b": batch},
            ).scalar()
            s.execute(
                text("INSERT INTO std_return_lines"
                     " (tenant_id, return_id, product_id, trade_unit, trade_qty,"
                     "  trade_unit_price_cents, base_unit, base_qty)"
                     " VALUES (:t, :r, :p, '箱', 1, 10000, '瓶', 12)"),
                {"t": t, "r": rid, "p": pid},
            )
            did = s.execute(
                text("INSERT INTO std_deliveries"
                     " (tenant_id, doc_no, business_date, posted_at, sales_order_id,"
                     "  warehouse_id, batch_id)"
                     " VALUES (:t, :dn, '2026-11-10', now(), :o, :w, :b) RETURNING delivery_id"),
                {"t": t, "dn": f"DL-{name}", "o": oid, "w": wh, "b": batch},
            ).scalar()
            s.execute(
                text("INSERT INTO std_delivery_lines"
                     " (tenant_id, delivery_id, product_id, base_qty, source_line_id)"
                     " VALUES (:t, :d, :p, 12, :l)"),
                {"t": t, "d": did, "p": pid, "l": lid},
            )
            pay = s.execute(
                text("INSERT INTO std_payments"
                     " (tenant_id, doc_no, business_date, posted_at, customer_id,"
                     "  amount_cents, batch_id)"
                     " VALUES (:t, :dn, '2026-11-15', now(), :c, 10000, :b)"
                     " RETURNING payment_id"),
                {"t": t, "dn": f"PAY-{name}", "c": c, "b": batch},
            ).scalar()
            s.execute(
                text("INSERT INTO std_payment_allocations"
                     " (tenant_id, payment_id, order_id, amount_cents)"
                     " VALUES (:t, :p, :o, 10000)"),
                {"t": t, "p": pay, "o": oid},
            )
            s.execute(
                text("INSERT INTO std_ar_snapshots"
                     " (tenant_id, snapshot_date, customer_id, balance_cents)"
                     " VALUES (:t, '2026-11-24', :c, 5000)"),
                {"t": t, "c": c},
            )
        s.commit()
    return t


class TestRepScopeAllTables:
    @pytest.mark.parametrize("table", TABLES_SCOPED)
    def test_rep_a_sees_only_own_line(self, as_role, two_lines, table):
        with as_role(two_lines, "rep-a", "sales") as s:
            cnt = s.execute(text(f'SELECT count(*) FROM {table}')).scalar()
            assert cnt == 1, f"{table} 应只见 A 线 1 行，实际 {cnt}"

    @pytest.mark.parametrize("table", TABLES_SCOPED)
    def test_boss_sees_both_lines(self, as_role, two_lines, table):
        with as_role(two_lines, "boss-1", "boss") as s:
            cnt = s.execute(text(f'SELECT count(*) FROM {table}')).scalar()
            assert cnt == 2, f"{table} 职员应见 2 行，实际 {cnt}"

    def test_unassigned_rep_sees_nothing(self, as_role, two_lines):
        with as_role(two_lines, "rep-none", "sales") as s:
            for table in TABLES_SCOPED:
                cnt = s.execute(text(f'SELECT count(*) FROM {table}')).scalar()
                assert cnt == 0, f"{table} 未归属业务员应见 0 行，实际 {cnt}"


def test_fulfilled_orders_are_not_pending_commitments(seed, two_lines, as_role):
    with seed.session() as session:
        session.execute(text(
            "INSERT INTO std_inventory_snapshots"
            " (tenant_id, snapshot_date, warehouse_id, product_id, on_hand, allocated, available)"
            " SELECT w.tenant_id, '2026-11-10', w.warehouse_id, p.product_id, 0, 0, 0"
            " FROM std_warehouses w JOIN std_products p ON p.tenant_id = w.tenant_id"
            " WHERE w.tenant_id = :t"), {"t": two_lines})
        session.commit()
    with as_role(two_lines, "scm-1", "scm") as session:
        assert detect_stock_commit_gaps(session, two_lines, "2026-11-10") == []


class TestPersonalKbAndConfirmation:
    def test_sales_can_save_and_read_own_reminder(self, as_role, seed):
        """销售 A 能保存并取回自己的周五提醒（审计要求正向可写）。"""
        t = seed.tenant_id
        with as_role(t, "rep-a", "sales") as s:
            rec = add_record(s, t, "rep-a", source="voice_memo",
                             content="周五提醒：回访桥西店",
                             recorded_at="2026-11-24T18:00:00+08:00",
                             idempotency_key="memo-1")
            assert rec.record_id > 0
            own = list_own_records(s, t, "rep-a")
            assert len(own) == 1
            assert "周五提醒" in own[0]["content_text"]

    def test_colleague_cannot_see_pending_or_rejected_excerpts(self, as_role, seed):
        """同事在确认前和拒绝后看不到摘录；确认后只看到授权事实。"""
        t = seed.tenant_id
        with seed.session() as s:
            cid = s.execute(
                text("INSERT INTO std_customers (tenant_id, name, customer_role)"
                     " VALUES (:t, '桥西店', 'terminal') RETURNING customer_id"),
                {"t": t},
            ).scalar()
            s.execute(
                text('WITH _ins AS (INSERT INTO sync_batches (tenant_id, data_cutoff_at, '
                     'exporter_name, batch_hash) SELECT CAST(:t AS text), now(), '
                     "'test-fixture', 'test-assign-' || CAST(:t AS text) WHERE NOT EXISTS "
                     '(SELECT 1 FROM sync_batches WHERE tenant_id = CAST(:t AS text)) ON '
                     'CONFLICT (tenant_id, batch_hash) DO NOTHING RETURNING batch_id), _b AS '
                     '(SELECT batch_id FROM _ins UNION ALL SELECT batch_id FROM sync_batches '
                     'WHERE tenant_id = CAST(:t AS text)) INSERT INTO std_assignments '
                     '(tenant_id, customer_id, rep_user_id, valid_from, assignment_source, '
                     "import_batch_id) VALUES (:t, :c, 'rep-a', '2026-01-01', 'erp_master', "
                     '(SELECT batch_id FROM _b LIMIT 1))'),
                {"t": t, "c": cid},
            )
            s.execute(
                text('WITH _ins AS (INSERT INTO sync_batches (tenant_id, data_cutoff_at, '
                     'exporter_name, batch_hash) SELECT CAST(:t AS text), now(), '
                     "'test-fixture', 'test-assign-' || CAST(:t AS text) WHERE NOT EXISTS "
                     '(SELECT 1 FROM sync_batches WHERE tenant_id = CAST(:t AS text)) ON '
                     'CONFLICT (tenant_id, batch_hash) DO NOTHING RETURNING batch_id), _b AS '
                     '(SELECT batch_id FROM _ins UNION ALL SELECT batch_id FROM sync_batches '
                     'WHERE tenant_id = CAST(:t AS text)) INSERT INTO std_assignments '
                     '(tenant_id, customer_id, rep_user_id, valid_from, assignment_source, '
                     "import_batch_id) VALUES (:t, :c, 'rep-b', '2026-01-01', 'erp_master', "
                     '(SELECT batch_id FROM _b LIMIT 1))'),
                {"t": t, "c": cid},
            )
            s.commit()
        with as_role(t, "rep-a", "sales") as s:
            rec = add_record(s, t, "rep-a", source="wecom_note",
                             content="桥西店想要试订新品", recorded_at="2026-11-24T10:00:00+08:00",
                             idempotency_key="note-1")
            mid = create_matter(s, t, cid, matter_text="桥西店想试订新品（摘录）",
                                source_record_id=rec.record_id, created_by="rep-a")
        # 同事 rep-b 同片区：pending 时看不到摘录
        with as_role(t, "rep-b", "sales") as s:
            cnt = s.execute(
                text("SELECT count(*) FROM kb_customer_matters WHERE tenant_id = :t"),
                {"t": t},
            ).scalar()
            assert cnt == 0
        # 非所有者不能确认
        with as_role(t, "rep-b", "sales") as s, pytest.raises(MatterStateError):
            confirm_matter(s, mid, confirmed_by="rep-b")
        # 所有者确认后：同事看到公司档事实，仍看不到个人原文
        with as_role(t, "rep-a", "sales") as s:
            confirm_matter(s, mid, confirmed_by="rep-a")
            rejected = create_matter(s, t, cid, matter_text="只留本人",
                                     source_record_id=rec.record_id, created_by="rep-a")
            reject_matter(s, rejected, rejected_by="rep-a")
        with as_role(t, "finance-1", "finance") as s:
            assert s.scalar(text("SELECT count(*) FROM kb_customer_matters"
                                 " WHERE matter_id = :m"), {"m": rejected}) == 0
        with as_role(t, "rep-b", "sales") as s:
            facts = s.execute(
                text("SELECT count(*) FROM kb_company_customer_facts WHERE tenant_id = :t"),
                {"t": t},
            ).scalar()
            assert facts == 1
            personal = s.execute(
                text("SELECT count(*) FROM kb_personal_records WHERE tenant_id = :t"),
                {"t": t},
            ).scalar()
            assert personal == 0  # RLS 锁本人
