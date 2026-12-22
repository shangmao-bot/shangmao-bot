"""V2.1.4 契约测试：应收快照日晚于销售截止日时保留待核，不得穿越或误显 0。"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from sqlalchemy.orm import Session

from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_queries import query_overview, resolve_filters
from shangmao.api.cockpit_queries_l23 import query_finance
from shangmao.db.session import rls_session
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package


def test_future_ar_snapshot_is_hidden_until_as_of_date(
    admin_engine: Any,
    app_engine: Any,
) -> None:
    """当应收快照日(12-01)晚于筛选截止日(11-28)时，总览与财务均待核。"""
    tid = f"t_v214_ar_{uuid4().hex[:6]}"
    pkg = StandardPackage(
        tenant_id=tid,
        batch_hash=f"ar-{tid}",
        data_cutoff_at="2026-12-01T12:00:00+08:00",
        exporter_name="zhoupu-erp",
        tables={
            "customers": [
                {"external_code": "C-AR-1", "name": "合成应收客户甲", "customer_role": "terminal"}
            ],
            "products": [
                {
                    "sku": "SKU-AR-1",
                    "name": "合成应收品",
                    "base_category": "饮品",
                    "unit_cost": "5.00",
                }
            ],
            "sales_orders": [
                {
                    "doc_no": "SO-AR-1",
                    "business_date": "2026-11-20",
                    "customer_name": "合成应收客户甲",
                }
            ],
            "sales_order_lines": [
                {
                    "doc_no": "SO-AR-1",
                    "line_no": "1",
                    "sku": "SKU-AR-1",
                    "trade_unit": "瓶",
                    "trade_qty": "10",
                    "trade_unit_price": "10.00",
                    "base_unit": "瓶",
                    "base_qty": "10",
                    "unit_cost": "5.00",
                }
            ],
            "ar_snapshots": [
                {
                    "snapshot_date": "2026-12-01",
                    "snapshot_scope": "full",
                    "customer_name": "合成应收客户甲",
                    "balance": "888.00",
                }
            ],
        },
    )
    with Session(admin_engine) as s, s.begin():
        import_package(s, pkg)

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
            period_end="2026-12-01",
            as_of_date="2026-11-28",
        )
        ov = query_overview(rs, viewer, flt)
        fin = query_finance(rs, viewer, flt)

        now = resolve_filters(
            rs, viewer, period_start="2026-11-01", period_end="2026-12-02",
            as_of_date="2026-12-01",
        )
        current = query_finance(rs, viewer, now)

    for env in (ov, fin):
        assert env.data["kpi"]["ar_balance_cents"] is None
        assert env.data["kpi"]["ar_snapshot_date"] is None
    assert fin.data["ar_customers"] == []
    assert current.data["kpi"]["ar_balance_cents"] == 88800
    assert current.data["kpi"]["ar_snapshot_date"] == "2026-12-01"
    assert current.data["ar_customers"][0]["balance_cents"] == 88800
