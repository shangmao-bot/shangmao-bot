"""WO-63 原始门店退货问题的 PostgreSQL RLS 与全集计数契约。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text

from tests.contract.test_wo60_mcp_tools_rls_contract import _PERIOD, _seed_wo60, _toolset

pytestmark = pytest.mark.contract


def _insert_store_b_return(seed: Any, tenant_id: str) -> None:
    with seed.session() as session, session.begin():
        batch_id = session.execute(
            text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t LIMIT 1"),
            {"t": tenant_id},
        ).scalar_one()
        customer_id = session.execute(
            text(
                "SELECT customer_id FROM std_customers "
                "WHERE tenant_id = :t AND external_code = 'STORE-B'"
            ),
            {"t": tenant_id},
        ).scalar_one()
        product_id = session.execute(
            text("SELECT product_id FROM std_products WHERE tenant_id = :t AND sku = 'WLJ-01'"),
            {"t": tenant_id},
        ).scalar_one()
        return_id = session.execute(
            text(
                """
                INSERT INTO std_returns
                  (tenant_id, doc_no, business_date, posted_at, customer_id,
                   batch_id, return_status)
                VALUES (:t, 'RET-STORE-B', '2026-12-14', now(), :cid, :bid, 'confirmed')
                RETURNING return_id
                """
            ),
            {"t": tenant_id, "cid": customer_id, "bid": batch_id},
        ).scalar_one()
        session.execute(
            text(
                """
                INSERT INTO std_return_lines
                  (tenant_id, return_id, product_id, trade_unit, trade_qty,
                   trade_unit_price_cents, base_unit, base_qty)
                VALUES (:t, :rid, :pid, '罐', 4, 250, '罐', 4)
                """
            ),
            {"t": tenant_id, "rid": return_id, "pid": product_id},
        )


def test_store_return_ranking_full_count_sort_rls_and_null_semantics(
    seed: Any, tmp_path: Path
) -> None:
    tenant_id = _seed_wo60(seed)
    _insert_store_b_return(seed, tenant_id)
    boss = _toolset(tenant_id, "boss", tmp_path)
    response = boss.get_returns_analysis(**_PERIOD, group_by="store", top_n=1)
    data = response["data"]

    assert [row["store_name"] for row in data["top_return_stores"]] == ["桥西超市"]
    assert data["store_returns"] == data["top_return_stores"]
    assert data["top_return_stores"][0]["returns_cents"] == 1_000
    assert data["top_return_stores_total_count"] == 2
    assert data["top_return_stores"][0]["return_doc_count"] == 1
    assert data["summary"]["returns_cents"] == 1_600

    sales = _toolset(tenant_id, "sales", tmp_path)
    sales_data = sales.get_returns_analysis(**_PERIOD, group_by="store")["data"]
    assert [row["store_name"] for row in sales_data["top_return_stores"]] == ["昆明测试超市"]
    assert sales_data["top_return_stores_total_count"] == 1
    assert sales_data["top_return_stores"][0]["returns_cents"] == 600

    other_tenant = _toolset("t-original-questions-other", "boss", tmp_path)
    other = other_tenant.get_returns_analysis(**_PERIOD, group_by="store")["data"]
    assert other["top_return_stores"] == []
    assert other["top_return_stores_total_count"] is None
    assert other["summary"]["returns_cents"] is None

    outside = boss.get_returns_analysis(
        period_start="2020-01-01", period_end="2020-02-01", group_by="store"
    )["data"]
    assert outside["top_return_stores"] == []
    assert outside["top_return_stores_total_count"] is None
    assert outside["summary"]["returns_cents"] is None
