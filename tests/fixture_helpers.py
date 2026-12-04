"""测试造数公共辅助函数：显式创建 sync_batches 批次供 std_assignments(erp_master) 引用。"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text


def ensure_test_batch(session: Any, tenant_id: str) -> int:
    """为测试租户返回合法 sync_batches.batch_id（优先复用已有批次），满足 0027 归属三态硬约束。"""
    existing = session.execute(
        text(
            "SELECT batch_id FROM sync_batches"
            " WHERE tenant_id = :t ORDER BY batch_id LIMIT 1"
        ),
        {"t": tenant_id},
    ).scalar()
    if existing is not None:
        return int(existing)
    bid = session.execute(
        text(
            "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
            " VALUES (:t, now(), 'test-fixture', :bh)"
            " ON CONFLICT (tenant_id, batch_hash) DO NOTHING"
            " RETURNING batch_id"
        ),
        {"t": tenant_id, "bh": f"test-assign-batch-{tenant_id}"},
    ).scalar()
    if bid is not None:
        return int(bid)
    return int(
        session.execute(
            text(
                "SELECT batch_id FROM sync_batches"
                " WHERE tenant_id = :t ORDER BY batch_id LIMIT 1"
            ),
            {"t": tenant_id},
        ).scalar_one()
    )


def seed_erp_assignment(
    session: Any,
    tenant_id: str,
    customer_id: int,
    rep_user_id: str,
    valid_from: str = "2026-01-01",
    *,
    product_line_id: str = "ALL",
    valid_to: str | None = None,
    batch_id: int | None = None,
) -> None:
    """显式写入 erp_master 归属测试夹具（严禁依赖任何数据库 DEFAULT）。"""
    bid = batch_id if batch_id is not None else ensure_test_batch(session, tenant_id)
    session.execute(
        text(
            "INSERT INTO std_assignments"
            " (tenant_id, customer_id, product_line_id, rep_user_id,"
            "  valid_from, valid_to, assignment_source, import_batch_id)"
            " VALUES (:t, :c, :pl, :r, CAST(:vf AS date), CAST(:vt AS date), 'erp_master', :bid)"
        ),
        {
            "t": tenant_id,
            "c": customer_id,
            "pl": product_line_id,
            "r": rep_user_id,
            "vf": valid_from,
            "vt": valid_to,
            "bid": bid,
        },
    )
