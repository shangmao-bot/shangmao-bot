"""V2.1.2 契约测试：缺进价商品库存估值严禁伪报 0，并自动切换可售数量绘图。"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_queries import resolve_filters
from shangmao.api.cockpit_queries_l23 import query_procurement
from shangmao.db.session import rls_session


def test_procurement_inventory_value_is_none_when_all_skus_lack_cost(
    admin_engine: Any,
    app_engine: Any,
) -> None:
    """当全部有库存商品缺进价时，inventory_value_cents 必须为 None（绝不为 0），图切可售量。"""
    tid = f"t_v212_val_{uuid4().hex[:6]}"
    with Session(admin_engine) as s, s.begin():
        wh_id = s.execute(
            text(
                "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable) "
                "VALUES (:t, '主仓', 'main', true) RETURNING warehouse_id"
            ),
            {"t": tid},
        ).scalar_one()
        prod_id = s.execute(
            text(
                "INSERT INTO std_products (tenant_id, sku, name, base_category, unit_cost_cents) "
                "VALUES (:t, 'SKU-NOCOST', '无进价合成饮料', '饮品', NULL) RETURNING product_id"
            ),
            {"t": tid},
        ).scalar_one()
        s.execute(
            text(
                "INSERT INTO std_inventory_snapshots "
                "(tenant_id, snapshot_date, warehouse_id, product_id, "
                "on_hand, allocated, available) "
                "VALUES (:t, '2026-11-28', :w, :p, 120, 0, 120)"
            ),
            {"t": tid, "w": wh_id, "p": prod_id},
        )

    viewer = ViewerContext(
        tenant_id=tid,
        user_id="boss_test",
        role="boss",
        is_demo=False,
        auth_method="session_cookie",
    )
    with rls_session(tid, "boss_test", "boss", engine=app_engine) as rs:
        flt = resolve_filters(
            rs,
            viewer,
            period_start="2026-11-01",
            period_end="2026-11-29",
            as_of_date="2026-11-28",
        )
        env = query_procurement(rs, viewer, flt)

    kpi = env.data["kpi"]
    assert kpi["inventory_value_cents"] is None
    assert kpi["missing_cost_skus"] == 1
    assert kpi["stock_chart_uses_qty"] is True
    assert env.data["sku_chart"][0]["barValue"] == 120.0
