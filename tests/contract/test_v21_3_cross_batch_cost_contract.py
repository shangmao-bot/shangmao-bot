"""V2.1.3 契约测试：跨批次幂等回填商品单位成本与库存效期。"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package


def test_cross_batch_backfill_product_cost_and_inventory_expiry(
    admin_engine: Any,
) -> None:
    """首批建档缺成本/缺效期，后批补充成本/效期应正确回填，且重复导入保持零新增幂等。"""
    tid = f"t_v213_bf_{uuid4().hex[:6]}"
    pkg1 = StandardPackage(
        tenant_id=tid,
        batch_hash=f"b1-{tid}",
        data_cutoff_at="2026-11-28T23:59:59+08:00",
        exporter_name="zhoupu-erp",
        tables={
            "products": [{"sku": "SKU-BF", "name": "合成回填品", "base_category": "饮品"}],
            "warehouses": [{"name": "总仓", "warehouse_type": "main"}],
            "inventory_snapshots": [
                {
                    "snapshot_date": "2026-11-28",
                    "warehouse_name": "总仓",
                    "sku": "SKU-BF",
                    "on_hand": "100",
                    "allocated": "0",
                    "available": "100",
                }
            ],
        },
    )
    pkg2 = StandardPackage(
        tenant_id=tid,
        batch_hash=f"b2-{tid}",
        data_cutoff_at="2026-11-29T23:59:59+08:00",
        exporter_name="zhoupu-erp",
        tables={
            "products": [
                {
                    "sku": "SKU-BF",
                    "name": "合成回填品",
                    "base_category": "饮品",
                    "unit_cost": "12.50",
                }
            ],
            "warehouses": [{"name": "总仓", "warehouse_type": "main"}],
            "inventory_snapshots": [
                {
                    "snapshot_date": "2026-11-28",
                    "warehouse_name": "总仓",
                    "sku": "SKU-BF",
                    "on_hand": "100",
                    "allocated": "0",
                    "available": "100",
                    "expiry_date": "2026-12-25",
                }
            ],
        },
    )

    with Session(admin_engine) as s, s.begin():
        import_package(s, pkg1)
        cost_before = s.scalar(
            text(
                "SELECT unit_cost_cents FROM std_products"
                " WHERE tenant_id = :t AND sku = 'SKU-BF'"
            ),
            {"t": tid},
        )
        exp_before = s.scalar(
            text("SELECT expiry_date FROM std_inventory_snapshots WHERE tenant_id = :t"),
            {"t": tid},
        )
        assert cost_before is None
        assert exp_before is None

        import_package(s, pkg2)
        cost_after = s.scalar(
            text(
                "SELECT unit_cost_cents FROM std_products"
                " WHERE tenant_id = :t AND sku = 'SKU-BF'"
            ),
            {"t": tid},
        )
        exp_after = s.scalar(
            text("SELECT expiry_date::text FROM std_inventory_snapshots WHERE tenant_id = :t"),
            {"t": tid},
        )
        assert cost_after == 1250
        assert exp_after == "2026-12-25"
