"""Phase 5 驾驶舱/目标利润/售点雷达/预警综合回归契约测试（CK-02..CK-20）。"""

from __future__ import annotations

import base64
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from shangmao.api.alert_radar import query_alert_radar
from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_queries import CockpitFilters
from shangmao.api.cockpit_queries_core import _compute_delivery_timeliness
from shangmao.api.cockpit_queries_l23 import (
    query_expenses_roi,
    query_finance,
    query_fulfillment,
    query_procurement,
)
from shangmao.api.cockpit_queries_overview import query_overview
from shangmao.db.session import rls_session
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.instance import init_instance
from shangmao.targets.models import classify_target_period
from shangmao.targets.security import scan_target_payload_leaks
from shangmao.targets.service import (
    probe_target_profit_tab_status,
    query_target_profit_overview,
)

pytestmark = pytest.mark.contract

_PWD = "P5Test!2026"
_CSRF = {"X-SMB-CSRF": "1", "Origin": "http://testserver"}


def _basic(user: str) -> dict[str, str]:
    tok = base64.b64encode(f"{user}:{_PWD}".encode()).decode()
    return {"Authorization": f"Basic {tok}"}


def test_p5_target_profit_models_routes_and_service_regressions(
    seed: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CK-02/05/10/11/12/18：0订单业务员解锁、7日限月首不进short、ops无成本字段、决策校验。"""
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", _PWD)
    t = seed.tenant_id
    cfg = tmp_path / f"inst_tp_{t}"
    init_instance(cfg)

    p7 = classify_target_period(
        period_start="2026-10-01",
        period_end="2026-10-04",
        as_of_date="2026-10-03",
        window_mode="7d",
        today_sh=date(2026, 10, 3),
    )
    assert p7.window_type == "partial_month"
    assert p7.period_start == "2026-10-01"

    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"p5-tp-{t}",
                data_cutoff_at="2026-10-15T23:59:59+08:00",
                exporter_name="p5-test",
                source_system="zhoupu",
                tables={
                    "customers": [
                        {
                            "external_code": "C-TP-1",
                            "name": "核心门店A",
                            "customer_role": "terminal",
                        }
                    ],
                    "products": [
                        {
                            "sku": "SKU-TP-1",
                            "name": "测试大单品",
                            "brand_name": "测试品牌",
                            "base_category": "饮品",
                            "unit_cost": "30.00",
                        }
                    ],
                    "assignments": [
                        {
                            "customer_name": "核心门店A",
                            "rep_user_id": "rep-zero",
                            "valid_from": "2026-01-01",
                        }
                    ],
                    "sales_orders": [
                        {
                            "doc_no": "SO-TP-1",
                            "business_date": "2026-10-12",
                            "customer_name": "核心门店A",
                        }
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "SO-TP-1",
                            "line_no": "1",
                            "sku": "SKU-TP-1",
                            "trade_unit": "箱",
                            "trade_qty": "10",
                            "trade_unit_price": "50.00",
                            "base_unit": "箱",
                            "base_qty": "10",
                            "unit_cost": "30.00",
                        }
                    ],
                },
            ),
        )
        s.execute(
            text(
                "INSERT INTO tgt_rep_goals"
                "(tenant_id, period, rep_user_id, brand_key, version_no,"
                " net_sales_target_cents, target_dist_stores, confirmed_by)"
                " VALUES (:t, '2026-10', 'rep-zero2', 'cat:饮品', 1,"
                " 100000, 5, 'boss-1')"
            ),
            {"t": t},
        )
        s.execute(
            text(
                "INSERT INTO tgt_brand_plans"
                "(tenant_id, period, brand_key, brand_display, version_no,"
                " target_basis, target_amount_cents, std_source,"
                " fee_counterparty, note, confirmed_by)"
                " VALUES (:t, '2026-10', 'cat:饮品', '饮品品牌', 1,"
                " 'net_sales', 100000, 'boss_confirmed', '厂家X', '备注说明', 'boss-1')"
            ),
            {"t": t},
        )

    with rls_session(t, "rep-zero2", "sales", engine=seed.engine) as rs:
        sales_viewer = ViewerContext(tenant_id=t, user_id="rep-zero2", role="sales", is_demo=False)
        assert probe_target_profit_tab_status(rs, sales_viewer) == "ready"

    with rls_session(t, "ops-1", "ops", engine=seed.engine) as rs:
        ops_viewer = ViewerContext(tenant_id=t, user_id="ops-1", role="ops", is_demo=False)
        period_short = classify_target_period(
            period_start="2026-10-10",
            period_end="2026-10-13",
            as_of_date="2026-10-12",
            window_mode="3d",
            today_sh=date(2026, 10, 12),
        )
        ops_res = query_target_profit_overview(rs, ops_viewer, period_short)
        assert scan_target_payload_leaks(ops_res.model_dump(mode="json"), "ops") == []
        assert ops_res.short_window_behavior_only is True

    boss_app = create_app(config_dir=cfg, local_identity=(t, "boss-1", "boss"))
    with TestClient(boss_app) as cli:
        bad_brand = cli.post(
            "/api/workbench/target-profit/decisions",
            headers={**_basic("boss-1"), **_CSRF},
            json={
                "period": "2026-10",
                "brand_key": "cat:幽灵品牌",
                "decision": "hold",
                "reason": "观察",
            },
        )
        assert bad_brand.status_code == 422
        assert "extra_forbidden" not in bad_brand.text
        assert "cat:幽灵品牌" in bad_brand.text or "不存在" in bad_brand.text

        ok_brand = cli.post(
            "/api/workbench/target-profit/decisions",
            headers={**_basic("boss-1"), **_CSRF},
            json={
                "period": "2026-10",
                "brand_key": "cat:饮品",
                "decision": "hold",
                "reason": "已知品牌对照组",
            },
        )
        assert ok_brand.status_code == 200

        bad_date = cli.post(
            "/api/workbench/target-profit/fee-claims",
            headers={**_basic("boss-1"), **_CSRF},
            json={
                "period": "2026-10",
                "counterparty": "厂家X",
                "item_name": "测试返利",
                "due_date": "2026-02-30",
            },
        )
        assert bad_date.status_code == 422
        assert "extra_forbidden" not in bad_date.text
        assert "due_date" in bad_date.text
        assert any(
            kw in bad_date.text.lower() for kw in ("out of range", "date", "invalid", "day")
        )

        # P0 回归：boss/finance/admin 查看 3d 短窗总览与品牌详情均必须 200（不可 422/500）
        fin_3d_ov = cli.get(
            "/api/workbench/target-profit?period_start=2026-10-10&period_end=2026-10-13"
            "&as_of_date=2026-10-12&window_mode=3d",
            headers=_basic("boss-1"),
        )
        assert fin_3d_ov.status_code == 200
        fin_3d_d = fin_3d_ov.json()["data"]
        assert fin_3d_d["short_window_behavior_only"] is True
        assert "negative_margin_line_count" in fin_3d_d["short_window_behavior"]

        fin_3d_det = cli.get(
            "/api/workbench/target-profit/brands/cat%3A%E9%A5%AE%E5%93%81"
            "?period_start=2026-10-10&period_end=2026-10-13"
            "&as_of_date=2026-10-12&window_mode=3d",
            headers=_basic("boss-1"),
        )
        assert fin_3d_det.status_code == 200

        filtered_tp = cli.get(
            "/api/workbench/target-profit?period_start=2026-10-01&period_end=2026-11-01"
            "&as_of_date=2026-10-15&warehouse=主仓&sku=SKU-TP-1",
            headers=_basic("boss-1"),
        )
        assert filtered_tp.status_code == 200
        tp_json = filtered_tp.json()
        cnote = tp_json["disclosure"]["caliber_note"]
        assert "已忽略全局仓库/品类/SKU/维度筛选" in cnote
        assert "fee_counterparty" in tp_json["data"]["brands"][0]
        assert "note" in tp_json["data"]["brands"][0]


def test_p5_procurement_fulfillment_expenses_and_alert_contracts(
    seed: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CK-04/06/08/11/13/14/16/19/20：库存/死货/PO草稿/履约/返利/雷达。"""
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", _PWD)
    t = seed.tenant_id
    today = date.today()
    cur_start = today.replace(day=1).isoformat()
    next_m = (today.replace(day=28) + timedelta(days=4)).replace(day=1)
    cur_end = next_m.isoformat()
    prev_last = today.replace(day=1) - timedelta(days=1)

    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"p5-l23-{t}",
                data_cutoff_at=f"{today.isoformat()}T23:59:59+08:00",
                exporter_name="p5-l23",
                source_system="zhoupu",
                tables={
                    "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
                    "products": [
                        {
                            "sku": f"SKU-P5-{i:02d}",
                            "name": f"商品{i:02d}",
                            "brand_name": "测试品牌",
                            "base_category": "酒水" if i <= 21 else "零食",
                            "unit_cost": "20.00",
                        }
                        for i in range(1, 25)
                    ],
                    "customers": [
                        {
                            "external_code": "C-P5-1",
                            "name": "履约测试店",
                            "customer_role": "terminal",
                        },
                        {
                            "external_code": "C-P5-UNBOUND",
                            "name": "未绑线路店",
                            "customer_role": "terminal",
                        },
                    ],
                    "inventory_snapshots": [
                        {
                            "snapshot_date": today.isoformat(),
                            "warehouse_name": "主仓",
                            "sku": f"SKU-P5-{i:02d}",
                            "on_hand": "10",
                            "available": "5",
                        }
                        for i in range(1, 25)
                    ],
                    "sales_orders": [
                        {
                            "doc_no": "SO-PREV-CARRY",
                            "business_date": prev_last.isoformat(),
                            "customer_name": "履约测试店",
                        },
                        {
                            "doc_no": "SO-CUR-1",
                            "business_date": cur_start,
                            "customer_name": "履约测试店",
                        },
                        {
                            "doc_no": "SO-CUR-UNBOUND",
                            "business_date": cur_start,
                            "customer_name": "未绑线路店",
                        },
                        {
                            "doc_no": "SO-CUR-BRAND-UNBOUND",
                            "business_date": cur_start,
                            "customer_name": "履约测试店",
                        },
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "SO-PREV-CARRY",
                            "line_no": "1",
                            "sku": "SKU-P5-01",
                            "trade_unit": "箱",
                            "trade_qty": "5",
                            "trade_unit_price": "30.00",
                            "base_unit": "箱",
                            "base_qty": "5",
                            "unit_cost": "20.00",
                        },
                        {
                            "doc_no": "SO-CUR-1",
                            "line_no": "1",
                            "sku": "SKU-P5-01",
                            "trade_unit": "箱",
                            "trade_qty": "10",
                            "trade_unit_price": "30.00",
                            "base_unit": "箱",
                            "base_qty": "10",
                            "unit_cost": "20.00",
                        },
                        {
                            "doc_no": "SO-CUR-UNBOUND",
                            "line_no": "1",
                            "sku": "SKU-P5-01",
                            "trade_unit": "箱",
                            "trade_qty": "5",
                            "trade_unit_price": "30.00",
                            "base_unit": "箱",
                            "base_qty": "5",
                            "unit_cost": "20.00",
                        },
                        {
                            "doc_no": "SO-CUR-BRAND-UNBOUND",
                            "line_no": "1",
                            "sku": "SKU-P5-02",
                            "trade_unit": "箱",
                            "trade_qty": "5",
                            "trade_unit_price": "30.00",
                            "base_unit": "箱",
                            "base_qty": "5",
                            "unit_cost": "20.00",
                        },
                    ],
                    "deliveries": [
                        {
                            "doc_no": "DL-PREV-IN-CUR",
                            "business_date": today.isoformat(),
                            "warehouse_name": "主仓",
                            "sales_order_doc": "SO-PREV-CARRY",
                        },
                        {
                            "doc_no": "DL-CUR-1",
                            "business_date": today.isoformat(),
                            "warehouse_name": "主仓",
                            "sales_order_doc": "SO-CUR-1",
                        },
                        {
                            "doc_no": "DL-CUR-UNBOUND",
                            "business_date": today.isoformat(),
                            "warehouse_name": "主仓",
                            "sales_order_doc": "SO-CUR-UNBOUND",
                        },
                        {
                            "doc_no": "DL-CUR-BRAND-UNBOUND",
                            "business_date": today.isoformat(),
                            "warehouse_name": "主仓",
                            "sales_order_doc": "SO-CUR-BRAND-UNBOUND",
                        },
                    ],
                    "delivery_lines": [
                        {
                            "doc_no": "DL-PREV-IN-CUR",
                            "line_no": "1",
                            "sku": "SKU-P5-01",
                            "base_qty": "5",
                            "signed_base_qty": "5",
                        },
                        {
                            "doc_no": "DL-CUR-1",
                            "line_no": "1",
                            "sku": "SKU-P5-01",
                            "base_qty": "8",
                            "signed_base_qty": "8",
                        },
                        {
                            "doc_no": "DL-CUR-UNBOUND",
                            "line_no": "1",
                            "sku": "SKU-P5-01",
                            "base_qty": "5",
                            "signed_base_qty": "5",
                        },
                        {
                            "doc_no": "DL-CUR-BRAND-UNBOUND",
                            "line_no": "1",
                            "sku": "SKU-P5-02",
                            "base_qty": "5",
                            "signed_base_qty": "5",
                        },
                    ],
                    "purchase_orders": [
                        {
                            "doc_no": "PO-CONF",
                            "business_date": today.isoformat(),
                            "supplier_name": "供货商A",
                            "po_status": "confirmed",
                        },
                        {
                            "doc_no": "PO-DRAFT",
                            "business_date": today.isoformat(),
                            "supplier_name": "草稿供货商",
                            "po_status": "draft",
                        },
                    ],
                    "purchase_order_lines": [
                        {
                            "doc_no": "PO-CONF",
                            "line_no": "1",
                            "sku": "SKU-P5-01",
                            "trade_unit": "箱",
                            "trade_qty": "10",
                            "trade_unit_price": "10.00",
                            "base_unit": "箱",
                            "base_qty": "10",
                        },
                        {
                            "doc_no": "PO-DRAFT",
                            "line_no": "1",
                            "sku": "SKU-P5-01",
                            "trade_unit": "箱",
                            "trade_qty": "99",
                            "trade_unit_price": "10.00",
                            "base_unit": "箱",
                            "base_qty": "99",
                        },
                    ],
                },
                extra_raw_docs=[
                    (
                        "lakala_expired_inventory_lot",
                        {
                            "warehouse_name": "主仓",
                            "sku": "SKU-P5-01",
                            "expired_qty": 2,
                            "expiry_date": prev_last.isoformat(),
                        },
                    )
                ],
            ),
        )
        s.execute(
            text(
                "INSERT INTO fin_fee_ledger(tenant_id, period, counterparty, item_name,"
                " receivable_cents, received_cents, confirmed_comp_cents, advanced_cents,"
                " cost_offset_cents)"
                " VALUES (:t, :ym, '厂家A', '月度返利', 50000, 30000, 20000, 0, 10000)"
            ),
            {"t": t, "ym": cur_start[:7]},
        )
        # 仅给 履约测试店 绑定线路 route:R01；未绑线路店 不绑线路（回归验证默认 dim_key='route'）
        s.execute(
            text(
                "INSERT INTO ont_dimensions(tenant_id, dim_key, name, target_entity_type)"
                " VALUES (:t, 'route', '线路', 'customer')"
                " ON CONFLICT DO NOTHING"
            ),
            {"t": t},
        )
        s.execute(
            text(
                "INSERT INTO ont_dimension_nodes(tenant_id, node_key, dim_key, code, name)"
                " VALUES (:t, 'route:R01', 'route', 'R01', '城东一线')"
                " ON CONFLICT DO NOTHING"
            ),
            {"t": t},
        )
        bound_ek = str(
            s.scalar(
                text(
                    "SELECT v.canonical_key FROM v_canonical_customers v"
                    " JOIN std_customers c ON c.customer_id = v.customer_id"
                    " WHERE c.tenant_id = :t AND c.name = '履约测试店'"
                ),
                {"t": t},
            )
        )
        s.execute(
            text(
                "INSERT INTO ont_entity_dimension_bindings"
                "(tenant_id, binding_key, entity_type, entity_key, dim_key, node_key, valid_from)"
                " VALUES (:t, 'bind-r01', 'customer', :ek, 'route', 'route:R01', '2020-01-01')"
            ),
            {"t": t, "ek": bound_ek},
        )
        # 商品维度 brand (仅绑定 SKU-P5-01；SKU-P5-02 不绑定)
        s.execute(
            text(
                "INSERT INTO ont_dimensions(tenant_id, dim_key, name, target_entity_type)"
                " VALUES (:t, 'brand', '品牌', 'product')"
                " ON CONFLICT DO NOTHING"
            ),
            {"t": t},
        )
        s.execute(
            text(
                "INSERT INTO ont_dimension_nodes(tenant_id, node_key, dim_key, code, name)"
                " VALUES (:t, 'brand:B1', 'brand', 'B1', '核心品牌')"
                " ON CONFLICT DO NOTHING"
            ),
            {"t": t},
        )
        s.execute(
            text(
                "INSERT INTO ont_entity_dimension_bindings"
                "(tenant_id, binding_key, entity_type, entity_key, dim_key, node_key, valid_from)"
                " VALUES (:t, 'bind-b1', 'product', 'sku:SKU-P5-01',"
                "         'brand', 'brand:B1', '2020-01-01')"
            ),
            {"t": t},
        )

    boss = ViewerContext(tenant_id=t, user_id="boss-1", role="boss", is_demo=False)
    flt_cur = CockpitFilters(
        period_start=cur_start, period_end=cur_end, as_of_date=today.isoformat()
    )

    with rls_session(t, "boss-1", "boss", engine=seed.engine) as rs:
        proc = query_procurement(rs, boss, flt_cur)
        assert proc.data["kpi"]["po_count"] == 1
        assert all(it["doc_no"] != "PO-DRAFT" for it in proc.data["purchase_orders"])
        assert len(proc.data["stock_items"]) == 24
        assert proc.data["stock_items"][23]["stock_value_cents"] == 20000

        proc_snack = query_procurement(
            rs,
            boss,
            CockpitFilters(
                period_start=cur_start,
                period_end=cur_end,
                as_of_date=today.isoformat(),
                category="零食",
            ),
        )
        assert len(proc_snack.data["stock_items"]) == 3
        assert proc_snack.data["kpi"]["expired_dead_stock_lots"] == 0

        flt_old = CockpitFilters(
            period_start="2019-01-01", period_end="2019-02-01", as_of_date="2019-01-31"
        )
        proc_old = query_procurement(rs, boss, flt_old)
        assert proc_old.data["kpi"]["inventory_value_cents"] is None
        assert proc_old.data["kpi"]["expired_dead_stock_lots"] == 0
        ov_old = query_overview(rs, boss, flt_old)
        assert (ov_old.data.get("stock_summary") or {}).get("expired_dead_stock_lots", 0) == 0
        radar_old = query_alert_radar(rs, boss, flt_old)
        assert all(
            a["category"] != "expired_dead_stock_writeoff" for a in radar_old["active_alerts"]
        )

        # CK-06 (dim_key=None): 当月20箱、跨月上月尾单5箱+当月单8+5+5=18箱 => 90.0%
        ful = query_fulfillment(rs, boss, flt_cur)
        assert ful.data["kpi"]["ordered_base_qty"] == 20.0
        assert ful.data["kpi"]["fulfill_rate_pct"] == pytest.approx(90.0)

        # P1 回归 (客户维度 dim_key='route'): 剔除未绑线路店，15订13发 => 86.67%
        ful_route = query_fulfillment(
            rs,
            boss,
            CockpitFilters(
                period_start=cur_start,
                period_end=cur_end,
                as_of_date=today.isoformat(),
                dim_key="route",
                dim_node=None,
            ),
        )
        assert ful_route.data["kpi"]["ordered_base_qty"] == 15.0
        assert ful_route.data["kpi"]["fulfill_rate_pct"] == pytest.approx(86.67)

        # Round 2 P1 回归 (商品维度 dim_key='brand'): 15订13发 => 86.67%（绝不0.0%）
        for dnode in (None, "B1"):
            ful_brand = query_fulfillment(
                rs,
                boss,
                CockpitFilters(
                    period_start=cur_start,
                    period_end=cur_end,
                    as_of_date=today.isoformat(),
                    dim_key="brand",
                    dim_node=dnode,
                ),
            )
            assert ful_brand.data["kpi"]["ordered_base_qty"] == 15.0
            assert ful_brand.data["kpi"]["fulfill_rate_pct"] == pytest.approx(86.67)

        flt_wh = CockpitFilters(
            period_start=cur_start,
            period_end=cur_end,
            as_of_date=today.isoformat(),
            warehouse="主仓",
        )
        ful_wh = query_fulfillment(rs, boss, flt_wh)
        assert ful_wh.data["kpi"]["fulfill_rate_pct"] is None
        dt_wh = _compute_delivery_timeliness(rs, boss, flt_wh)
        assert dt_wh["order_delivery_rate_pct"] is None

        half_end = (today.replace(day=1) + timedelta(days=10)).isoformat()
        flt_half = CockpitFilters(period_start=cur_start, period_end=half_end, as_of_date=half_end)
        exp_half = query_expenses_roi(rs, boss, flt_half)
        assert exp_half.data["kpi"]["ledger_period_applicable"] is False
        assert exp_half.data["kpi"]["receivable_cents"] is None
        assert "自然月" in exp_half.data["ledger_period_note"]

        fin = query_finance(rs, boss, flt_cur)
        assert fin.tab == "finance"
        radar_cur = query_alert_radar(rs, boss, flt_cur)
        assert "profit_loss_impact_cents" in radar_cur["summary"]
        assert "inventory_value_impact_cents" in radar_cur["summary"]
        assert "sales_drop_impact_cents" in radar_cur["summary"]
        assert radar_cur["summary"]["impact_breakdown_note"]


def test_p5_radar_login_redirect_and_dismissal_summary(
    admin_engine: Any, seed: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CK-08/CK-16：匿名 GET /radar 返回 302 跳 /login；radar/summary 扣减已屏蔽条目。"""
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", _PWD)
    monkeypatch.setattr("shangmao.api.cockpit_auth.has_any_admin", lambda: True)

    t = seed.tenant_id
    cfg = tmp_path / f"inst_radar_{t}"
    init_instance(cfg)

    anon_app = create_app(config_dir=cfg)
    with TestClient(anon_app) as cli:
        r = cli.get("/radar", follow_redirects=False)
        assert r.status_code == 302
        assert r.headers["location"] == "/login?next=/radar"

    with rls_session(t, "boss-1", "boss", engine=admin_engine) as rs:
        import_package(
            rs,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"p5-rad-{t}",
                data_cutoff_at="2026-09-15T23:59:59+08:00",
                exporter_name="p5-radar",
                source_system="zhoupu",
                tables={
                    "products": [
                        {
                            "sku": "R-SKU-1",
                            "name": "雷达商品",
                            "base_category": "饮品",
                        }
                    ],
                    "customers": [
                        {
                            "external_code": "R-C1",
                            "name": "雷达断单店",
                            "customer_role": "terminal",
                        }
                    ],
                    "sales_orders": [
                        {
                            "doc_no": "SO-RAD-1",
                            "business_date": "2026-09-15",
                            "customer_name": "雷达断单店",
                        }
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "SO-RAD-1",
                            "line_no": "1",
                            "sku": "R-SKU-1",
                            "trade_unit": "箱",
                            "trade_qty": "2",
                            "trade_unit_price": "20.00",
                            "base_unit": "箱",
                            "base_qty": "2",
                        }
                    ],
                },
            ),
        )
        rs.commit()

    boss_app = create_app(config_dir=cfg, local_identity=(t, "boss-1", "boss"))
    with TestClient(boss_app) as cli:
        ref = cli.post(
            "/api/workbench/radar/refresh",
            headers={**_basic("boss-1"), **_CSRF},
            json={},
        )
        assert ref.status_code == 200
        assert ref.json()["as_of_date"] == "2026-09-15"

    with rls_session(t, "boss-1", "boss", engine=admin_engine) as rs:
        rs.execute(
            text(
                "INSERT INTO sales_opportunity_snapshots"
                "(tenant_id, batch_id, list_type, entity_key, priority_rank, action_tier,"
                " as_of_date, payload_json, run_mode, engine_version)"
                " VALUES (:t, :bid, 'churn_alert', 'store:1', 1, 'strong_evidence',"
                "        '2026-09-15', '{}'::jsonb, 'local_fallback', 'v1'),"
                "        (:t, :bid, 'churn_alert', 'store:2', 2, 'strong_evidence',"
                "        '2026-09-15', '{}'::jsonb, 'local_fallback', 'v1')"
            ),
            {"t": t, "bid": str(uuid4())},
        )
        rs.execute(
            text(
                "INSERT INTO opportunity_dismissals"
                "(tenant_id, list_type, entity_key, reason_code, note, dismissed_by)"
                " VALUES (:t, 'churn_alert', 'store:1', 'not_target', '不跟进', 'boss-1')"
            ),
            {"t": t},
        )
        rs.commit()

    with TestClient(boss_app) as cli:
        sum_r = cli.get("/api/workbench/radar/summary", headers=_basic("boss-1"))
        assert sum_r.status_code == 200
        assert sum_r.json()["list_counts"]["churn_alert"] == 1
