"""WO-40 端到端测试：覆盖 Claude 终审 P1-2 / P1-3 / P1-4 / P1-5 与 P2-4 数据库与接口回归。"""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import text

from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_queries import CockpitFilters, query_bootstrap
from shangmao.api.cockpit_queries_l23 import query_procurement
from shangmao.connectors.adapters.lakala import load_lakala_package
from shangmao.connectors.manifest import load_manifest
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.orchestrator.meeting_fsm import Conclusion, MeetingRequest, run_meeting
from shangmao.reconcile.metrics import net_sales_cents

pytestmark = pytest.mark.e2e


def test_wo40_missing_available_column_imports_as_null_and_fsm_reports_insufficient(
    seed, as_role
) -> None:
    """P1-2 & P1-3：缺 available 列入 NULL，议事返回证据不足；显式 0 仍判现货不足。"""
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        s.execute(
            text(
                "INSERT INTO meeting_approvers (tenant_id, user_id, intent)"
                " VALUES (:t, 'boss-1', 'approve_order')"
            ),
            {"t": t},
        )
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"wo40-inv-{t}",
                data_cutoff_at="2026-10-20T18:00:00+08:00",
                exporter_name="wo40-test",
                source_system="wo40-test",
                tables={
                    "customers": [
                        {
                            "external_code": "C-AO",
                            "name": "测试门店",
                            "customer_role": "terminal",
                            "region_or_line": "线1",
                        }
                    ],
                    "products": [
                        {
                            "sku": "SKU-NULL-AV",
                            "name": "缺可售商品",
                            "base_category": "饮品",
                            "unit_cost": "10.00",
                        },
                        {
                            "sku": "SKU-ZERO-AV",
                            "name": "零可售商品",
                            "base_category": "饮品",
                            "unit_cost": "10.00",
                        },
                    ],
                    "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
                    "inventory_snapshots": [
                        {
                            "snapshot_date": "2026-10-20",
                            "warehouse_name": "主仓",
                            "sku": "SKU-NULL-AV",
                            "on_hand": "15",
                        },
                        {
                            "snapshot_date": "2026-10-20",
                            "warehouse_name": "主仓",
                            "sku": "SKU-ZERO-AV",
                            "on_hand": "8",
                            "allocated": "8",
                            "available": "0",
                        },
                    ],
                },
            ),
        )
        cid = int(
            s.execute(
                text("SELECT customer_id FROM std_customers WHERE tenant_id = :t"), {"t": t}
            ).scalar()
        )
        s.execute(
            text(
                "INSERT INTO std_ar_snapshots"
                " (tenant_id, snapshot_date, customer_id, balance_cents)"
                " VALUES (:t, '2026-10-20', :c, 10000)"
            ),
            {"t": t, "c": cid},
        )
        av_rows = dict(
            s.execute(
                text(
                    "SELECT p.sku, s.available FROM std_inventory_snapshots s"
                    " JOIN std_products p ON p.product_id = s.product_id"
                    " WHERE s.tenant_id = :t"
                ),
                {"t": t},
            ).all()
        )
        assert av_rows["SKU-NULL-AV"] is None
        assert av_rows["SKU-ZERO-AV"] == Decimal("0")

    with as_role(t, "boss-1", "boss") as s:
        res_null = run_meeting(
            s,
            t,
            MeetingRequest(
                intent="approve_order",
                tenant_id=t,
                customer_id=cid,
                sku="SKU-NULL-AV",
                qty=Decimal("5"),
                order_amount_cents=10000,
                credit_limit_cents=50000,
                today=date(2026, 10, 21),
            ),
        )
        assert res_null.facts.stock_available is None
        assert res_null.conclusion is Conclusion.INSUFFICIENT_EVIDENCE
        assert any("无库存快照" in r for r in res_null.reasons)

        res_zero = run_meeting(
            s,
            t,
            MeetingRequest(
                intent="approve_order",
                tenant_id=t,
                customer_id=cid,
                sku="SKU-ZERO-AV",
                qty=Decimal("5"),
                order_amount_cents=10000,
                credit_limit_cents=50000,
                today=date(2026, 10, 21),
            ),
        )
        assert res_zero.facts.stock_available == Decimal("0")
        assert res_zero.conclusion is Conclusion.PENDING_DECISION
        assert any("现货不足" in r for r in res_zero.reasons)

    # P1-5：采购页 sku_chart 对 NULL available 应返回 barValue=None，不可返回 0
    f = CockpitFilters(
        period_start="2026-10-01",
        period_end="2026-11-01",
        as_of_date="2026-10-20",
    )
    for role_name in ("boss", "sales"):
        viewer = ViewerContext(
            tenant_id=t,
            user_id=f"{role_name}-1",
            role=role_name,
            is_demo=False,
        )
        with as_role(t, f"{role_name}-1", role_name) as rs:
            proc_env = query_procurement(rs, viewer, f)
            by_sku = {r["label"]: r for r in proc_env.data["sku_chart"]}
            assert by_sku["SKU-NULL-AV"]["barValue"] is None
            assert by_sku["SKU-ZERO-AV"]["barValue"] == 0
            assert proc_env.data["kpi"]["pending_available"] == 1


def test_wo40_lakala_amount_only_refund_db_net_sales(seed, tmp_path: Path) -> None:
    """P1-4 & N-2 & N-3：仅退款不退货开启 quarantine 也能正常入库，净销 7.00 元且回仓=0。"""
    t = seed.tenant_id
    src = tmp_path / "lkl_ao"
    src.mkdir()
    b2b = {
        "total": 1,
        "page": 1,
        "total_pages": 1,
        "orders": [
            {
                "id": "O-402",
                "shopId": "S-1",
                "dataNumber": "LKL-AMTONLY-2",
                "customerId": "CUST-402",
                "customerName": "合成门店乙",
                "creationTime": "2026-10-12 09:00:00",
                "actualTotalPrice": 1200,
                "salesOrderItems": [
                    {
                        "id": "1",
                        "skuCode": "SKU-AO2",
                        "skuName": "仅退款商品乙",
                        "salesUnit": "箱",
                        "quantity": 3,
                        "actualUnitPrice": 400,
                        "actualTotalPrice": 1200,
                        "refundedQuantity": 0,
                        "refundAmount": 500,
                    }
                ],
            }
        ],
    }
    (src / "订单查询_p1.json").write_text(json.dumps(b2b, ensure_ascii=False), encoding="utf-8")
    manifest = load_manifest(
        Path(__file__).resolve().parents[2]
        / "configs/connectors/lakala-yunzhanggui/manifest.yaml"
    )
    res = load_lakala_package(src, tenant_id=t, manifest=manifest)
    assert res.package is not None
    with seed.session() as s, s.begin():
        imp_summary = import_package(s, res.package, quarantine_unresolved=True)
        assert imp_summary.quarantined_rows == 0
        ns = net_sales_cents(s, t, "2026-10-01", "2026-11-01")
        assert ns == 700
        rec_qty = s.execute(
            text("SELECT received_base_qty FROM std_return_lines WHERE tenant_id = :t"),
            {"t": t},
        ).scalar()
        assert rec_qty == Decimal("0")


def test_wo40_procurement_po_only_without_inventory_snapshots_no_500(seed, as_role) -> None:
    """N-1：仅有采购订单、无库存快照时，采购视角返回 partial 而非 UnboundLocalError。"""
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"wo40-po-only-{t}",
                data_cutoff_at="2026-10-20T18:00:00+08:00",
                exporter_name="wo40-test",
                source_system="wo40-test",
                tables={
                    "products": [
                        {
                            "sku": "SKU-PO-1",
                            "name": "纯采商品",
                            "base_category": "饮品",
                            "unit_cost": "8.00",
                        }
                    ],
                    "purchase_orders": [
                        {
                            "doc_no": "PO-40-1",
                            "business_date": "2026-10-15",
                            "posted_at": "2026-10-15T18:00:00+08:00",
                            "supplier_name": "测试供应商",
                        }
                    ],
                    "purchase_order_lines": [
                        {
                            "doc_no": "PO-40-1",
                            "line_no": "1",
                            "sku": "SKU-PO-1",
                            "trade_unit": "箱",
                            "trade_qty": "10",
                            "trade_unit_price": "8.00",
                            "base_unit": "箱",
                            "base_qty": "10",
                        }
                    ],
                },
            ),
        )
    f = CockpitFilters(
        period_start="2026-10-01",
        period_end="2026-11-01",
        as_of_date="2026-10-20",
    )
    viewer = ViewerContext(tenant_id=t, user_id="boss-1", role="boss", is_demo=False)
    with as_role(t, "boss-1", "boss") as s:
        env = query_procurement(s, viewer, f)
        assert env.availability.status == "partial"
        assert env.data["kpi"]["po_count"] == 1
        assert env.data["kpi"]["stockout_risk"] is None
        assert env.data["kpi"]["pending_available"] is None
        assert env.data["sku_chart"] == []


def test_wo40_bootstrap_overview_not_locked_when_pending_header_only_orders(
    seed, as_role
) -> None:
    """P2-4：仅待审批单头无商品行时，bootstrap overview 应为 partial 而非 locked。"""
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"wo40-ho-{t}",
                data_cutoff_at="2026-10-20T18:00:00+08:00",
                exporter_name="wo40-test",
                source_system="wo40-test",
                tables={
                    "customers": [
                        {
                            "external_code": "C-HO",
                            "name": "待审批门店",
                            "customer_role": "terminal",
                            "region_or_line": "线A",
                        }
                    ],
                    "sales_orders": [
                        {
                            "doc_no": "SO-PENDING-1",
                            "business_date": "2026-10-15",
                            "posted_at": "2026-10-15T18:00:00+08:00",
                            "customer_name": "待审批门店",
                            "order_status": "pending_confirmation",
                            "header_order_amount_cents": "4000",
                        }
                    ],
                },
            ),
        )
    with as_role(t, "boss-1", "boss") as s:
        viewer = ViewerContext(tenant_id=t, user_id="boss-1", role="boss", is_demo=False)
        boot = query_bootstrap(s, viewer)
        ov = next(tab for tab in boot.tabs if tab.id == "overview")
        assert ov.status == "partial"
