"""WO-53 回归契约（一）：ERP 导入保真、成本精度、快照估值与冻结
覆盖 F01-F08、F10-F11。
"""

from __future__ import annotations

import json
import runpy
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from shangmao.actions import create_action_from_signal, upsert_signal_event
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_queries_core import CockpitFilters
from shangmao.api.cockpit_queries_l23 import query_finance, query_procurement
from shangmao.connectors.adapters.dealer_bundle import build_standard_package_from_dealer_bundle
from shangmao.connectors.adapters.zhoupu import load_zhoupu_package
from shangmao.connectors.manifest import load_manifest
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import ImportRejected, import_package
from shangmao.ontology.concepts import stock_health_alerts
from shangmao.reconcile.freeze import freeze_period
from shangmao.reconcile.metrics import (
    inventory_value_cents,
    return_coverage_for_period,
)
from shangmao.targets.models import BrandPlanUpsertRequest, classify_target_period
from shangmao.targets.service import query_target_profit_overview, upsert_brand_plan

pytestmark = pytest.mark.contract
_ZP = runpy.run_path(str(Path(__file__).resolve().parents[2] / "fetchers/zhoupu/import_data.py"))


def _seed_batch(db, t: str, tag: str) -> int:
    return int(
        db.execute(
            text(
                "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                " VALUES (:t, now(), 'wo53-test', :h) RETURNING batch_id"
            ),
            {"t": t, "h": f"wo53-{t}-{tag}"},
        ).scalar_one()
    )


def _seed_cust(db, t: str, name: str) -> int:
    return int(
        db.execute(
            text(
                "INSERT INTO std_customers (tenant_id, name, customer_role)"
                " VALUES (:t, :n, 'terminal') RETURNING customer_id"
            ),
            {"t": t, "n": name},
        ).scalar_one()
    )


def _seed_prod(db, t: str, sku: str, cost: int | None, tags: list[str] | None = None) -> int:
    return int(
        db.execute(
            text(
                "INSERT INTO std_products (tenant_id, sku, name, base_category,"
                " channel_scope, attr_tags, unit_cost_cents)"
                " VALUES (:t, :s, :n, '饮料', 'ALL', :tags, :c) RETURNING product_id"
            ),
            {"t": t, "s": sku, "n": f"测试品-{sku}", "tags": tags or ["brand:A"], "c": cost},
        ).scalar_one()
    )


def test_f05_f06_f07_f10_f11_ingest_precision_moves_and_backfill(seed, tmp_path: Path) -> None:
    """F05 同单号跨客户不合并、F06 非法数值显式报错、F07 整分成本精度、F10 调拨与F11 回填。"""
    t = seed.tenant_id

    # F05: zhoupu 同 order_id 跨客户/跨营业日冲突在打包校验时整批拒收（不静默合并单头）
    f05_dir = tmp_path / "zp_f05"
    f05_dir.mkdir()
    dup_rows = _ZP["normalize_sales_rows"](
        [
            {
                "orderId": "SAME-1",
                "lineNo": "1",
                "orderDate": "2026-11-10",
                "consumerId": "C1",
                "consumerName": "门店一",
                "goodsId": "SKU1",
                "goodsName": "可乐",
                "baseUnitName": "箱",
                "financeSalesBaseQuantity": 2,
                "financeSalesAmount": 100,
                "financeCostAmount": 60,
            },
            {
                "orderId": "SAME-1",
                "lineNo": "1",
                "orderDate": "2026-11-11",
                "consumerId": "C2",
                "consumerName": "门店二",
                "goodsId": "SKU1",
                "goodsName": "可乐",
                "baseUnitName": "箱",
                "financeSalesBaseQuantity": 3,
                "financeSalesAmount": 150,
                "financeCostAmount": 90,
            },
        ],
        {},
        {},
        "",
    )
    _ZP["write_csv_with_header"](f05_dir / "sales.csv", dup_rows, _ZP["SALES_COLUMNS"])
    with pytest.raises(ValueError, match="同单号跨门店/跨营业日单头冲突"):
        build_standard_package_from_dealer_bundle(f05_dir, tenant_id=t, source_system="zhoupu")

    # F06: 非法数值（not-a-num）在打包校验时显式报错，绝不静默清零
    f06_dir = tmp_path / "zp_f06"
    f06_dir.mkdir()
    bad_rows = _ZP["normalize_sales_rows"](
        [
            {
                "orderId": "BAD-1",
                "lineNo": "1",
                "orderDate": "2026-11-10",
                "consumerId": "C1",
                "consumerName": "门店一",
                "goodsId": "SKU1",
                "goodsName": "可乐",
                "baseUnitName": "箱",
                "financeSalesBaseQuantity": "not-a-num",
                "financeSalesAmount": 100,
                "financeCostAmount": 60,
            }
        ],
        {},
        {},
        "",
    )
    _ZP["write_csv_with_header"](f06_dir / "sales.csv", bad_rows, _ZP["SALES_COLUMNS"])
    with pytest.raises(ValueError, match="非法数值格式"):
        build_standard_package_from_dealer_bundle(f06_dir, tenant_id=t, source_system="zhoupu")

    # F07 + F10 + F11: 非舟谱 package 保留 cost_amount 整分精度，调拨入 std_inventory_moves，
    # 且同包开启 allow_confirmed_update 可更新非冻结窗口已确认行
    d1 = tmp_path / "pkg1"
    d1.mkdir()
    (d1 / "stores.csv").write_text(
        "store_name,customer_role\n测试店甲,terminal\n", encoding="utf-8"
    )
    (d1 / "sales.csv").write_text(
        "order_id,line_no,order_date,store_name,sku_id,sku_name,category,"
        "unit_name,quantity,amount,cost_amount,order_status\n"
        "SO-100,1,2026-11-15,测试店甲,SKU-A,可乐,饮料,箱,3,30.00,10.00,confirmed\n",
        encoding="utf-8",
    )
    (d1 / "inventory_moves.csv").write_text(
        "doc_no,business_date,move_kind,sku_id,sku_name,quantity,from_warehouse,to_warehouse\n"
        "MV-1,2026-11-15,transfer,SKU-A,可乐,5,主仓,分仓\n",
        encoding="utf-8",
    )
    pkg1 = build_standard_package_from_dealer_bundle(
        d1, source_system="erp_custom", tenant_id=t
    ).package
    with seed.session() as s, s.begin():
        res1 = import_package(s, pkg1)
        assert not res1.skipped_as_duplicate
        cost_cents = s.scalar(
            text("SELECT cost_amount_cents FROM std_sales_order_lines WHERE tenant_id = :t"),
            {"t": t},
        )
        assert int(cost_cents or 0) == 1000
        mv_kind = s.scalar(
            text("SELECT move_kind FROM std_inventory_moves WHERE tenant_id = :t"),
            {"t": t},
        )
        assert mv_kind == "transfer"

    # F07 冲突处理：dealer_bundle 披露成本冲突并置空，StandardPackage 导入期直接拒收
    d_bad = tmp_path / "pkg_conflict"
    d_bad.mkdir()
    (d_bad / "stores.csv").write_text(
        (d1 / "stores.csv").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (d_bad / "sales.csv").write_text(
        "order_id,line_no,order_date,store_name,sku_id,sku_name,category,"
        "unit_name,quantity,amount,cost_price,cost_amount,order_status\n"
        "SO-100,1,2026-11-15,测试店甲,SKU-A,可乐,饮料,箱,3,30.00,5.00,10.00,confirmed\n",
        encoding="utf-8",
    )
    pkg_conflict = build_standard_package_from_dealer_bundle(
        d_bad, source_system="erp_custom", tenant_id=t
    )
    assert any("成本单价与总成本冲突" in d for d in pkg_conflict.disclosures)
    bad_direct = StandardPackage(
        tenant_id=t,
        batch_hash="wo53-bad-cost",
        data_cutoff_at="2026-11-20T09:00:00+08:00",
        exporter_name="erp_custom",
        source_system="erp_custom",
        tables={
            "customers": [
                {"external_code": "C-BAD", "name": "测试店甲", "customer_role": "terminal"}
            ],
            "products": [{"sku": "SKU-A", "name": "可乐", "base_category": "饮料"}],
            "sales_orders": [
                {
                    "doc_no": "SO-100",
                    "business_date": "2026-11-15",
                    "posted_at": "2026-11-15T18:00:00+08:00",
                    "customer_name": "测试店甲",
                    "order_status": "confirmed",
                }
            ],
            "sales_order_lines": [
                {
                    "doc_no": "SO-100",
                    "line_no": "1",
                    "sku": "SKU-A",
                    "trade_unit": "箱",
                    "trade_qty": "3",
                    "trade_unit_price": "10.00",
                    "base_unit": "箱",
                    "base_qty": "3",
                    "unit_cost": "5.00",
                    "cost_amount": "10.00",
                }
            ],
        },
    )
    with seed.session() as s, pytest.raises(ImportRejected):
        import_package(s, bad_direct, allow_confirmed_update=True)

    # F11: 同包改动（含 allow_confirmed_update=True）可更新并产出 updated_rows_per_table
    (d1 / "sales.csv").write_text(
        "order_id,line_no,order_date,store_name,sku_id,sku_name,category,"
        "unit_name,quantity,amount,cost_amount,order_status\n"
        "SO-100,1,2026-11-15,测试店甲,SKU-A,可乐,饮料,箱,3,36.00,15.00,confirmed\n",
        encoding="utf-8",
    )
    pkg2 = build_standard_package_from_dealer_bundle(
        d1, source_system="erp_custom", tenant_id=t
    ).package
    with seed.session() as s, s.begin():
        res2 = import_package(s, pkg2, allow_confirmed_update=True)
        assert not res2.skipped_as_duplicate
        assert res2.updated_rows_per_table.get("sales_order_lines", 0) >= 1
        assert (
            int(
                s.scalar(
                    text(
                        "SELECT cost_amount_cents FROM std_sales_order_lines WHERE tenant_id = :t"
                    ),
                    {"t": t},
                )
                or 0
            )
            == 1500
        )


def test_f01_f02_f04_partial_expiry_snapshot_valuation_and_confirmed_orders(seed, as_role) -> None:
    """F01 部分效期精确拆分、F02 快照优先估值不受后续销单漂移、F04 未确认单不压低缺货/虚高销量。"""
    t = seed.tenant_id
    with seed.session() as db:
        b = _seed_batch(db, t, "f0124")
        c = _seed_cust(db, t, "门店甲")
        p = _seed_prod(db, t, "SKU-EXP", 600)
        wh = int(
            db.execute(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                    " VALUES (:t, '主仓', 'main', TRUE) RETURNING warehouse_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        # 10 瓶总可用，其中 1 瓶已过期、9 瓶在效；快照总估值 90.00 元 (9000 分)
        db.execute(
            text(
                "INSERT INTO std_inventory_snapshots"
                " (tenant_id, snapshot_date, warehouse_id, product_id, on_hand, allocated,"
                "  available, expiry_date, expiry_lots, book_value_cents, unit_cost_cents,"
                "  cost_source)"
                " VALUES (:t, '2026-11-30', :w, :p, 10, 0, 10, '2026-11-20',"
                "  CAST(:lots AS jsonb), 9000, 900, 'snapshot_total')"
            ),
            {
                "t": t,
                "w": wh,
                "p": p,
                "lots": (
                    '[{"qty": 1, "expiry_date": "2026-11-20"},'
                    ' {"qty": 9, "expiry_date": "2027-06-30"}]'
                ),
            },
        )
        # 全批过期单品（无在效批次且 available <= expired_lot_qty）必须整品隔离，不得留存可售列表
        p_whole = _seed_prod(db, t, "SKU-ALL-EXP", 500)
        db.execute(
            text(
                "INSERT INTO std_inventory_snapshots"
                " (tenant_id, snapshot_date, warehouse_id, product_id, on_hand, allocated,"
                "  available, expiry_date, expiry_lots, book_value_cents, unit_cost_cents,"
                "  cost_source)"
                " VALUES (:t, '2026-11-30', :w, :p, 10, 0, 10, '2026-11-28',"
                "  CAST(:w_lots AS jsonb), 5000, 500, 'snapshot_total')"
            ),
            {"t": t, "w": wh, "p": p_whole, "w_lots": '[{"qty": 10, "expiry_date": "2026-11-28"}]'},
        )
        # 仅写入 1 张 pending_confirmation 订单，不应压低 stockout / 虚高 30d 销量
        po_id = int(
            db.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, batch_id, order_status)"
                    " VALUES (:t, 'SO-PEND', '2026-11-25', now(), :c, :c, :b,"
                    "  'pending_confirmation') RETURNING order_id"
                ),
                {"t": t, "c": c, "b": b},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, cost_amount_cents)"
                " VALUES (:t, :o, :p, '瓶', 100, 1000, '瓶', 100, 10000)"
            ),
            {"t": t, "o": po_id, "p": p},
        )
        db.commit()

    with as_role(t, "fin-1", "finance") as s:
        s.execute(text("SET TRANSACTION READ ONLY"))
        val, missing_skus = inventory_value_cents(s, t, "2026-11-30")
        assert val == 14000
        assert missing_skus == 0
        alerts = stock_health_alerts(s, t, "2026-11-30")
        by_sku = {it["sku"]: it for it in alerts.items}
        assert by_sku["SKU-EXP"]["has_partial_expiry"] is True
        assert by_sku["SKU-EXP"]["expired_lot_qty"] == "1"
        assert by_sku["SKU-ALL-EXP"]["stock_status"] == "expired_dead_stock"
        assert alerts.summary["expired_dead_stock"] == 1
        viewer = ViewerContext(t, "fin-1", "finance", False)
        proc = query_procurement(
            s,
            viewer,
            CockpitFilters(
                period_start="2026-11-01", period_end="2026-12-01", as_of_date="2026-11-30"
            ),
        )
        assert proc.data["kpi"]["inventory_value_cents"] == 14000
        dead = proc.data["expired_dead_stock"]
        assert dead["lot_count"] == 2
        assert float(dead["total_qty"]) == 11.0
        assert [it["sku"] for it in proc.data["stock_items"]] == ["SKU-EXP"]
        assert float(proc.data["stock_items"][0]["available"]) == 9.0
        assert float(proc.data["stock_items"][0]["source_available"]) == 10.0
        # F04: 未确认的 100 瓶不计入日均销量
        assert proc.data["stock_items"][0]["daily_avg_base_qty"] == "0.00"


def test_f03_f06_path2_and_f08_return_coverage_and_all_missing_frozen_display(
    seed, as_role
) -> None:
    """F03 缺退货覆盖锁定毛利/目标、F06 路径2 sales_lines 缺口标记、F08 冻结全缺成本不报 0。"""
    t = seed.tenant_id
    with seed.session() as db:
        b = _seed_batch(db, t, "f038")
        c = _seed_cust(db, t, "区域门店")
        p = _seed_prod(db, t, "SKU-MISS", None)
        oid = int(
            db.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, batch_id, order_status, route_name)"
                    " VALUES (:t, 'SO-OK', '2026-11-10', '2026-11-10T12:00:00Z', :c, :c, :b,"
                    "  'confirmed', '东区线') RETURNING order_id"
                ),
                {"t": t, "c": c, "b": b},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty)"
                " VALUES (:t, :o, :p, '箱', 10, 1000, '箱', 10)"
            ),
            {"t": t, "o": oid, "p": p},
        )
        # 只覆盖到 2026-11-29 的 sales_lines（11-30 为 missing），11-10 无 returns 完整覆盖
        db.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status)"
                " VALUES (:t, :b, 'sales_lines', '2026-11-30', 'missing')"
            ),
            {"t": t, "b": b},
        )
        db.commit()

    viewer = ViewerContext(t, "fin-1", "finance", False)
    with as_role(t, "fin-1", "finance") as s:
        s.execute(text("SET TRANSACTION READ ONLY"))
        cov = return_coverage_for_period(s, t, "2026-11-01", "2026-12-01")
        assert not cov["complete"]
        assert cov["status"] == "unverified"

        fin = query_finance(
            s,
            viewer,
            CockpitFilters(
                period_start="2026-11-01", period_end="2026-12-01", as_of_date="2026-11-30"
            ),
        )
        # F03: 缺退货覆盖下分区域行不放出确定的 GP1
        for row in fin.data.get("dimension_margins") or []:
            assert row["gross_profit_one_cents"] is None

    # F03 目标毛利锁定
    with as_role(t, "fin-1", "finance") as s:
        upsert_brand_plan(
            s,
            viewer,
            BrandPlanUpsertRequest(
                period="2026-11",
                brand_key="tag:A",
                brand_display="A",
                target_basis="net_sales",
                target_amount_cents=10000,
                std_front_gm_bps=2000,
            ),
        )
        period = classify_target_period(
            period_start="2026-11-01",
            period_end="2026-12-01",
            as_of_date="2026-11-30",
            window_mode="mtd",
            today_sh=date(2026, 11, 30),
        )
        tgt = query_target_profit_overview(s, viewer, period)
        assert tgt.kpi["total_net_sales_cents"] is None
        assert tgt.brands[0].net_sales_cents is None
        assert tgt.brands[0].risk_code == "return_unverified"

    # F06 Path 2: 当 11-10 有退货覆盖但 11-30 存在 sales_lines=missing 时，仍拦截 complete=True
    with seed.session() as db2:
        db2.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status)"
                " VALUES (:t, :b, 'returns', '2026-11-10', 'complete')"
                " ON CONFLICT DO NOTHING"
            ),
            {"t": t, "b": b},
        )
        db2.commit()
    with as_role(t, "fin-1", "finance") as s2:
        s2.execute(text("SET TRANSACTION READ ONLY"))
        cov_p2 = return_coverage_for_period(s2, t, "2026-11-01", "2026-12-01")
        assert not cov_p2["complete"]
        assert "2026-11-30" in cov_p2["missing_dates"]
        assert any("销售明细" in r for r in cov_p2["reasons"])

    # F08: 全量缺成本月份即使冻结，cost_coverage 标记 all_cost_missing，财报不报 GP1=0
    with seed.session() as db:
        db.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status)"
                " SELECT :t, :b, d.dom, gs::date, 'complete'"
                " FROM generate_series(DATE '2026-11-01', DATE '2026-11-30', INTERVAL '1 day') gs"
                " CROSS JOIN (VALUES ('returns'), ('sales_lines')) AS d(dom)"
            ),
            {"t": t, "b": b},
        )
        freeze_period(
            db,
            t,
            "gross_profit_one",
            "2026-11",
            "2026-11-01",
            "2026-12-01",
            (date(2026, 11, 30) + timedelta(days=1)).isoformat() + "T00:00:00Z",
        )
        db.commit()

    with as_role(t, "fin-1", "finance") as s:
        s.execute(text("SET TRANSACTION READ ONLY"))
        fin2 = query_finance(
            s,
            viewer,
            CockpitFilters(
                period_start="2026-11-01", period_end="2026-12-01", as_of_date="2026-11-30"
            ),
        )
        snaps = [
            fr
            for fr in (fin2.data.get("frozen_snapshots") or [])
            if fr["metric_name"] == "gross_profit_one" and fr["period"] == "2026-11"
        ]
        assert len(snaps) == 1
        assert snaps[0]["value_cents"] is None
        assert "全量缺成本" in (snaps[0].get("status_note") or "")


def test_f01_zero_qty_lots_isolated_from_near_expiry_and_whole_lot_expired(seed, as_role) -> None:
    """F01 回归(D1/D2)：零数量过期批次不伪报临期，零数量无期批次不破坏整批过期隔离。"""
    t = seed.tenant_id
    with seed.session() as db:
        _seed_batch(db, t, "f01z")
        p_d1 = _seed_prod(db, t, "SKU-D1", 500)
        p_d1_allz = _seed_prod(db, t, "SKU-D1Z", 500)
        p_d2 = _seed_prod(db, t, "SKU-D2", 500)
        wh = int(
            db.execute(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                    " VALUES (:t, '主仓', 'main', TRUE) RETURNING warehouse_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        rows_cfg = [
            # D1 混批：已清空 0 件过期批 + 5 件长期正常批 -> 不应报临期
            (
                p_d1,
                5,
                "2027-06-30",
                '[{"qty": 0, "expiry_date": "2026-11-20"},'
                ' {"qty": 5, "expiry_date": "2027-06-30"}]',
            ),
            # D1 全零批回退行标量效期：不应报“临期（剩余 -10 天）”
            (p_d1_allz, 5, "2027-06-30", '[{"qty": 0, "expiry_date": "2026-11-20"}]'),
            # D2 整批过期 + 0 件缺效期历史空批 -> 仍属整批过期隔离
            (p_d2, 10, "2026-11-28", '[{"qty": 10, "expiry_date": "2026-11-28"}, {"qty": 0}]'),
        ]
        for pid, qty, exp_d, lots_json in rows_cfg:
            db.execute(
                text(
                    "INSERT INTO std_inventory_snapshots"
                    " (tenant_id, snapshot_date, warehouse_id, product_id, on_hand, allocated,"
                    "  available, expiry_date, expiry_lots, book_value_cents, unit_cost_cents,"
                    "  cost_source)"
                    " VALUES (:t, '2026-11-30', :w, :p, :q, 0, :q, CAST(:exp AS date),"
                    "  CAST(:lots AS jsonb), :q * 500, 500, 'snapshot_total')"
                ),
                {"t": t, "w": wh, "p": pid, "q": qty, "exp": exp_d, "lots": lots_json},
            )
        db.commit()

    with as_role(t, "fin-1", "finance") as s:
        s.execute(text("SET TRANSACTION READ ONLY"))
        alerts = stock_health_alerts(s, t, "2026-11-30")
        by_sku = {it["sku"]: it for it in alerts.items}
        assert by_sku["SKU-D1"]["stock_status"] != "expired_dead_stock"
        assert "临期" not in str(by_sku["SKU-D1"]["expiry_status"])
        assert int(by_sku["SKU-D1"]["days_to_expiry"] or 0) > 0
        assert by_sku["SKU-D1Z"]["stock_status"] != "expired_dead_stock"
        assert "临期" not in str(by_sku["SKU-D1Z"]["expiry_status"])
        assert by_sku["SKU-D2"]["stock_status"] == "expired_dead_stock"
        assert alerts.summary["expired_dead_stock"] == 1
        assert alerts.summary["near_expiry"] == 0


def test_f06_path2_sales_lines_tracked_tenant_blocks_empty_window_and_db_gate(
    seed, as_role
) -> None:
    """F06 Path 2(D3)：已启用 sales_lines 的租户在缺当期 sales_lines 覆盖时全链路阻断放行与冻结。"""
    t = seed.tenant_id
    with seed.session() as db:
        b = _seed_batch(db, t, "f06d3")
        c = _seed_cust(db, t, "店甲")
        p = _seed_prod(db, t, "SKU-S1", 500)
        oid = int(
            db.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, batch_id, order_status)"
                    " VALUES (:t, 'SO-D3', '2026-11-15', now(), :c, :c, :b, 'confirmed')"
                    " RETURNING order_id"
                ),
                {"t": t, "c": c, "b": b},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents, cost_amount_cents)"
                " VALUES (:t, :o, :p, '瓶', 10, 1000, '瓶', 10, 500, 5000)"
            ),
            {"t": t, "o": oid, "p": p},
        )
        # 该租户 10 月已启用 sales_lines，但 11 月仅有 returns=complete 且全月 zero sales_lines
        db.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status)"
                " VALUES (:t, :b, 'sales_lines', '2026-10-01', 'complete')"
            ),
            {"t": t, "b": b},
        )
        today_sh = datetime.now(ZoneInfo("Asia/Shanghai")).date()
        ret_start = min(date(2026, 10, 1), today_sh - timedelta(days=30))
        ret_end = max(date(2026, 11, 30), today_sh)
        db.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status)"
                " SELECT :t, :b, 'returns', gs::date, 'complete'"
                " FROM generate_series(CAST(:rs AS date), CAST(:re AS date), INTERVAL '1 day') gs"
            ),
            {"t": t, "b": b, "rs": ret_start.isoformat(), "re": ret_end.isoformat()},
        )
        db.commit()

    with as_role(t, "boss-1", "boss") as s:
        cov = return_coverage_for_period(s, t, "2026-11-01", "2026-12-01")
        assert cov["complete"] is False
        assert cov.get("sales_missing") is True
        assert "2026-11-15" in cov["missing_dates"]

        up = upsert_signal_event(
            s,
            t,
            dedup_key="s5:d3:net",
            signal_code="S5",
            entity_type="customer",
            entity_id=str(c),
            billing_customer_id=c,
            severity="high",
            title="断单核验",
            detail="缺失当月 sales_lines 覆盖不得放行 Level B net_sales_cents",
        )
        act = create_action_from_signal(
            s,
            t,
            signal_id=up.signal_id,
            card_id="SC-05",
            selected_option="opt_rep_visit",
            owner_user_id="rep-1",
            owner_role_override="sales",
            due_date=date(2026, 11, 25),
            as_of_date=date(2026, 11, 15),
            unlocked_capability_bits={"net_sales_ready", "terminal_baseline"},
        )
        s.execute(
            text(
                "UPDATE act_action_records SET status = 'in_progress'"
                " WHERE tenant_id = :t AND action_id = :aid"
            ),
            {"t": t, "aid": act.action_id},
        )
        s.commit()

    seed.backdate_action(
        act.action_id,
        f"{(today_sh - timedelta(days=6)).isoformat()}T00:00:00+08:00",
    )

    with as_role(t, "fin-1", "finance") as s:
        ev_json = json.dumps(
            {
                "confidence_tier": "level_b_indirect_observation",
                "computed_by_server": True,
                "metric_key": "net_sales_cents",
                "observation_window_days": 7,
                "as_of_date": today_sh.isoformat(),
                "baseline_value": 0,
                "observed_value": 5000,
            }
        )
        with (
            pytest.raises(IntegrityError, match="Level B return or sales coverage is incomplete"),
            s.begin_nested(),
        ):
            s.execute(
                text(
                    "UPDATE act_action_records"
                    " SET status = 'verified_closed', closed_by = 'fin-1',"
                    "     verification_evidence = CAST(:ev AS jsonb)"
                    " WHERE tenant_id = :t AND action_id = :aid"
                ),
                {"t": t, "aid": act.action_id, "ev": ev_json},
            )
        s.commit()

    with seed.session() as db, pytest.raises(ValueError, match="缺少完整销售/售后覆盖"):
        freeze_period(
            db,
            t,
            "net_sales",
            "2026-11",
            "2026-11-01",
            "2026-12-01",
            "2026-12-01T00:00:00Z",
        )

    # 正向对照：补齐 sales_lines 覆盖后不再命中缺覆盖拦截，证明前一步确由 sales_lines 触发
    with seed.session() as db:
        db.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status)"
                " SELECT :t, :b, 'sales_lines', gs::date, 'complete'"
                " FROM generate_series(CAST(:rs AS date), CAST(:re AS date), INTERVAL '1 day') gs"
                " ON CONFLICT DO NOTHING"
            ),
            {"t": t, "b": b, "rs": ret_start.isoformat(), "re": ret_end.isoformat()},
        )
        db.commit()
    with as_role(t, "fin-1", "finance") as s:
        with pytest.raises(
            IntegrityError, match="Level B observation values do not match DB recomputation"
        ):
            s.execute(
                text(
                    "UPDATE act_action_records"
                    " SET status = 'verified_closed', closed_by = 'fin-1',"
                    "     verification_evidence = CAST(:ev AS jsonb)"
                    " WHERE tenant_id = :t AND action_id = :aid"
                ),
                {"t": t, "aid": act.action_id, "ev": ev_json},
            )
        s.rollback()


def test_batch1b_zhoupu_f05_f06_fetchers_f07_subcent_f10_reject_and_f11_diff_frozen(
    seed, tmp_path: Path
) -> None:
    """Batch 1B：舟谱 F05 冲突、Fetcher F06 拒零、F07 亚分单价、F10 拒收与 F11 留痕/冻结阻断。"""
    manifest = load_manifest(
        Path(__file__).resolve().parents[2] / "configs/connectors/zhoupu-erp/manifest.yaml"
    )
    zp_dir = tmp_path / "zp_f05"
    zp_dir.mkdir()
    (zp_dir / "_source_status.json").write_text('{"authorized": true}', encoding="utf-8")
    (zp_dir / "品牌销售明细.csv").write_text(
        "商品名称,类别,条码,客户名称,仓库,结算数量,结算价,结算金额,订单编号,订单时间,业务属性\n"
        "青茶,饮品,SKU-1,门店甲,总仓,1,10.00,10.00,ZP-CONF-1,2026-11-10 09:00:00,常规销售\n"
        "青茶,饮品,SKU-1,门店乙,总仓,1,10.00,10.00,ZP-CONF-1,2026-11-10 09:05:00,常规销售\n",
        encoding="utf-8-sig",
    )
    with pytest.raises(ValueError, match="单头冲突"):
        load_zhoupu_package(zp_dir, tenant_id=seed.tenant_id, manifest=manifest)

    # F05 正常路径（带不同行号，直击 sales_orders 非歧义分支）同单号跨客户冲突也必须拒收
    (zp_dir / "品牌销售明细.csv").write_text(
        "商品名称,类别,条码,客户名称,仓库,结算数量,结算价,结算金额,订单编号,行号,订单时间,业务属性\n"
        "青茶,饮品,SKU-1,门店甲,总仓,1,10.00,10.00,ZP-CONF-3,1,2026-11-10 09:00:00,常规销售\n"
        "青茶,饮品,SKU-1,门店乙,总仓,1,10.00,10.00,ZP-CONF-3,2,2026-11-10 09:05:00,常规销售\n",
        encoding="utf-8-sig",
    )
    with pytest.raises(ValueError, match="单头冲突"):
        load_zhoupu_package(zp_dir, tenant_id=seed.tenant_id, manifest=manifest)

    (zp_dir / "品牌销售明细.csv").write_text(
        "商品名称,类别,条码,客户名称,仓库,结算数量,结算价,结算金额,订单编号,订单时间,业务属性\n"
        "青茶,饮品,SKU-1,门店甲,总仓,1,10.00,10.00,ZP-CONF-2,2026-11-10 09:00:00,常规销售\n"
        "青茶,饮品,SKU-1,门店甲,总仓,1,10.00,10.00,ZP-CONF-2,2026-11-11 09:00:00,常规销售\n",
        encoding="utf-8-sig",
    )
    with pytest.raises(ValueError, match="单头冲突"):
        load_zhoupu_package(zp_dir, tenant_id=seed.tenant_id, manifest=manifest)

    # F05 正常路径（带不同行号，直击 sales_orders 非歧义分支）同单号跨客户冲突也必须拒收
    (zp_dir / "品牌销售明细.csv").write_text(
        "商品名称,类别,条码,客户名称,仓库,结算数量,结算价,结算金额,订单编号,行号,订单时间,业务属性\n"
        "青茶,饮品,SKU-1,门店甲,总仓,1,10.00,10.00,ZP-CONF-3,1,2026-11-10 09:00:00,常规销售\n"
        "青茶,饮品,SKU-1,门店乙,总仓,1,10.00,10.00,ZP-CONF-3,2,2026-11-10 09:05:00,常规销售\n",
        encoding="utf-8-sig",
    )
    with pytest.raises(ValueError, match="单头冲突"):
        load_zhoupu_package(zp_dir, tenant_id=seed.tenant_id, manifest=manifest)

    # F06 Path 1: fetchers 不得对采购/移库/批次效期/商品进价/签收差静默清零
    po_rows = _ZP["normalize_purchases_rows"](
        [
            (
                "2026-11-10",
                {"goodsId": "S1", "goodsName": "茶", "financePurchaseBaseQuantity": "待核"},
            )
        ],
        {},
        {},
    )
    assert len(po_rows) == 1
    assert po_rows[0]["quantity"] == "待核"
    mv_rows = _ZP["normalize_inventory_moves_rows"](
        [("2026-11-10", {"goodsId": "S1", "goodsName": "茶", "baseQuantity": "待核"})],
        {},
        {},
    )
    assert len(mv_rows) == 1
    assert mv_rows[0]["quantity"] == "待核"
    sale_rows = _ZP["normalize_sales_rows"](
        [
            {
                "orderId": "ZS1",
                "orderDate": "2026-11-10",
                "consumerName": "门店甲",
                "goodsId": "S1",
                "goodsName": "茶",
                "financeSalesBaseQuantity": 1,
                "financeSalesAmount": 10,
                "signDifferenceAmount": "待结",
                "financeProfit": "待算",
            }
        ],
        {},
        {},
        "",
    )
    assert sale_rows[0]["sign_diff_amount"] == "待结"
    assert sale_rows[0]["gross_profit"] == "待算"
    with pytest.raises(ValueError, match="批次库存数量格式非法"):
        _ZP["build_batch_expiry_index"](
            [{"physicalAllBaseQuantity": "待核", "expiredDate": "2026-12-01"}]
        )
    with pytest.raises(ValueError, match="商品档案进价格式非法"):
        _ZP["build_goods_index"]([{"goodsId": "S1", "goodsName": "茶", "basePurchase": "待核"}])

    # dealer_bundle 对 purchases.csv 与 inventory_moves.csv 非法数值/F10 异常调拨与未知类型严格拒收
    bad_po_dir = tmp_path / "bad_po"
    bad_po_dir.mkdir()
    (bad_po_dir / "stores.csv").write_text("store_id,store_name\nC1,门店甲\n", encoding="utf-8")
    (bad_po_dir / "sales.csv").write_text(
        "order_id,line_no,order_date,store_name,sku_id,sku_name,unit_name,quantity,amount\n"
        "SO-PO,1,2026-11-10,门店甲,SKU-1,茶,瓶,1,10.00\n",
        encoding="utf-8",
    )
    (bad_po_dir / "inventory.csv").write_text(
        "snapshot_date,warehouse,sku_id,sku_name,quantity\n2026-11-10,主仓,SKU-1,茶,5\n",
        encoding="utf-8",
    )
    (bad_po_dir / "purchases.csv").write_text(
        "business_date,supplier_name,warehouse,sku_id,sku_name,quantity,amount\n"
        "2026-11-10,供应商A,主仓,SKU-1,茶,待核,10.00\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="非法数值"):
        build_standard_package_from_dealer_bundle(
            bad_po_dir, source_system="erp_custom", tenant_id=seed.tenant_id
        )
    (bad_po_dir / "purchases.csv").unlink()

    (bad_po_dir / "inventory_moves.csv").write_text(
        "business_date,move_kind,warehouse,sku_id,sku_name,quantity,cost_amount\n"
        "2026-11-10,adjust,主仓,SKU-1,茶,2,待定\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="成本金额格式非法"):
        build_standard_package_from_dealer_bundle(
            bad_po_dir, source_system="erp_custom", tenant_id=seed.tenant_id
        )

    for mv_line, err_pat in (
        ("2026-11-10,weird_kind,主仓,,,SKU-1,茶,2\n", "不支持的异动类型"),
        ("2026-11-10,transfer,,主仓,,SKU-1,茶,2\n", "互异的调出仓与调入仓"),
        ("2026-11-10,transfer,,主仓,主仓,SKU-1,茶,2\n", "互异的调出仓与调入仓"),
    ):
        (bad_po_dir / "inventory_moves.csv").write_text(
            "business_date,move_kind,warehouse,from_warehouse,to_warehouse,sku_id,sku_name,quantity\n"
            + mv_line,
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match=err_pat):
            build_standard_package_from_dealer_bundle(
                bad_po_dir, source_system="erp_custom", tenant_id=seed.tenant_id
            )
    (bad_po_dir / "inventory_moves.csv").unlink()

    # F07 亚分单价(5.0050 * 10 = 50.05) 不误杀 + F11 默认留痕 + 冻结禁 --allow-confirmed-update
    (bad_po_dir / "sales.csv").write_text(
        "order_id,line_no,order_date,store_name,sku_id,sku_name,unit_name,"
        "quantity,amount,cost_price,cost_amount,order_status\n"
        "SO-SUB,1,2026-11-15,门店甲,SKU-1,茶,瓶,10,80.00,5.005,50.05,confirmed\n",
        encoding="utf-8",
    )
    sub_pkg = build_standard_package_from_dealer_bundle(
        bad_po_dir, source_system="erp_custom", tenant_id=seed.tenant_id
    ).package
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        res_sub = import_package(s, sub_pkg)
        assert not res_sub.skipped_as_duplicate
        assert (
            int(
                s.scalar(
                    text(
                        "SELECT cost_amount_cents FROM std_sales_order_lines WHERE tenant_id=:t"
                    ),
                    {"t": t},
                )
                or 0
            )
            == 5005
        )
    sub_conflict = StandardPackage(
        tenant_id=t,
        batch_hash="f07-sub-conflict",
        data_cutoff_at="2026-11-20T09:00:00+08:00",
        exporter_name="erp_custom",
        source_system="erp_custom",
        tables={
            **sub_pkg.tables,
            "sales_order_lines": [
                {
                    **sub_pkg.tables["sales_order_lines"][0],
                    "unit_cost": "5.0050",
                    "cost_amount": "55.00",
                }
            ],
        },
    )
    with seed.session() as s, pytest.raises(ImportRejected, match="unit_cost 与 cost_amount 冲突"):
        import_package(s, sub_conflict, allow_confirmed_update=True)

    # F07 高精度（>4位小数）大批量单价及仅传 unit_cost 推导 cost_amount 不得误杀或舍入丢分
    hi_prec_dir = tmp_path / "f07_hi_prec"
    hi_prec_dir.mkdir()
    (hi_prec_dir / "stores.csv").write_text("store_id,store_name\nC1,门店甲\n", encoding="utf-8")
    (hi_prec_dir / "inventory.csv").write_text(
        "snapshot_date,warehouse,sku_id,sku_name,quantity\n2026-11-10,主仓,SKU-1,茶,5\n",
        encoding="utf-8",
    )
    (hi_prec_dir / "sales.csv").write_text(
        "order_id,line_no,order_date,store_name,sku_id,sku_name,unit_name,"
        "quantity,amount,cost_price,cost_amount,order_status\n"
        "SO-HI-1,1,2026-11-15,门店甲,SKU-1,茶,瓶,1000,3000.00,2.345678,2345.68,confirmed\n"
        "SO-HI-2,1,2026-11-15,门店甲,SKU-1,茶,瓶,500,100.00,0.12345,61.73,confirmed\n"
        "SO-HI-3,1,2026-11-15,门店甲,SKU-1,茶,瓶,1000,3000.00,2.345678,,confirmed\n",
        encoding="utf-8",
    )
    hi_pkg = build_standard_package_from_dealer_bundle(
        hi_prec_dir, source_system="erp_custom", tenant_id=t
    ).package
    with seed.session() as s, s.begin():
        assert not import_package(s, hi_pkg).skipped_as_duplicate
        hi_rows = dict(
            s.execute(
                text(
                    "SELECT o.doc_no, l.cost_amount_cents FROM std_sales_order_lines l"
                    " JOIN std_sales_orders o ON o.order_id = l.order_id"
                    " WHERE o.tenant_id = :t AND o.doc_no LIKE 'SO-HI-%'"
                ),
                {"t": t},
            ).all()
        )
        assert hi_rows == {"SO-HI-1": 234568, "SO-HI-2": 6173, "SO-HI-3": 234568}
    # 直接调用 import_package（不传 cost_amount）同样按高精度 unit_cost * base_qty 算分
    direct_hi = StandardPackage(
        tenant_id=t,
        batch_hash="f07-direct-unit-only",
        data_cutoff_at="2026-11-20T09:00:00+08:00",
        exporter_name="erp_custom",
        source_system="erp_custom",
        tables={
            "customers": [{"external_code": "C1", "name": "门店甲", "customer_role": "terminal"}],
            "products": [{"sku": "SKU-1", "name": "茶", "base_category": "饮品"}],
            "sales_orders": [
                {
                    "doc_no": "SO-HI-4",
                    "business_date": "2026-11-15",
                    "posted_at": "2026-11-15T18:00:00+08:00",
                    "customer_name": "门店甲",
                    "order_status": "confirmed",
                }
            ],
            "sales_order_lines": [
                {
                    "doc_no": "SO-HI-4",
                    "line_no": "1",
                    "sku": "SKU-1",
                    "trade_unit": "瓶",
                    "trade_qty": "10",
                    "trade_unit_price": "10.00",
                    "base_unit": "瓶",
                    "base_qty": "10",
                    "unit_cost": "5.005",
                }
            ],
        },
    )
    with seed.session() as s, s.begin():
        assert not import_package(s, direct_hi).skipped_as_duplicate
        assert (
            int(
                s.scalar(
                    text(
                        "SELECT l.cost_amount_cents FROM std_sales_order_lines l"
                        " JOIN std_sales_orders o ON o.order_id = l.order_id"
                        " WHERE o.tenant_id = :t AND o.doc_no = 'SO-HI-4'"
                    ),
                    {"t": t},
                )
                or 0
            )
            == 5005
        )

    # F11 默认不覆盖但披露 backfill_diffs；冻结后加 allow_confirmed_update=True 也必须被拒绝
    (bad_po_dir / "sales.csv").write_text(
        "order_id,line_no,order_date,store_name,sku_id,sku_name,unit_name,"
        "quantity,amount,cost_price,cost_amount,order_status\n"
        "SO-SUB,1,2026-11-15,门店甲,SKU-1,茶,瓶,10,80.00,6.00,60.00,confirmed\n",
        encoding="utf-8",
    )
    upd_pkg = build_standard_package_from_dealer_bundle(
        bad_po_dir, source_system="erp_custom", tenant_id=seed.tenant_id
    ).package
    with seed.session() as s, s.begin():
        res_keep = import_package(s, upd_pkg, allow_confirmed_update=False)
        assert res_keep.backfill_diffs
        assert (
            int(
                s.scalar(
                    text(
                        "SELECT cost_amount_cents FROM std_sales_order_lines WHERE tenant_id=:t"
                    ),
                    {"t": t},
                )
                or 0
            )
            == 5005
        )
        bid = _seed_batch(s, t, "frz11")
        s.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status)"
                " SELECT :t, :b, d.dom, gs::date, 'complete'"
                " FROM generate_series(DATE '2026-11-01', DATE '2026-11-30', INTERVAL '1 day') gs"
                " CROSS JOIN (VALUES ('returns'), ('sales_lines')) AS d(dom)"
            ),
            {"t": t, "b": bid},
        )
        freeze_period(
            s, t, "net_sales", "2026-11", "2026-11-01", "2026-12-01", "2026-12-01T00:00:00Z"
        )
    with seed.session() as s, pytest.raises(ImportRejected, match="已结账冻结"):
        import_package(s, upd_pkg, allow_confirmed_update=True)
