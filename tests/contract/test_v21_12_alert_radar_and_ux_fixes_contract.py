"""V2.1.12 契约测试：拉卡拉真效期还原、死货隔离、中文小票、连续四象限与数据自适应预警雷达。"""

from __future__ import annotations

import csv
import json
import shutil
from datetime import date
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.alert_radar import execute_alert_action, query_alert_radar
from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import ViewerContext, contains_sensitive_keys
from shangmao.api.cockpit_queries import (
    CockpitFilters,
    issue_detail_link,
    query_operations,
    query_products,
)
from shangmao.api.cockpit_queries_l23 import query_procurement
from shangmao.connectors.adapters import write_connector_confirmation
from shangmao.connectors.adapters.lakala import load_lakala_package
from shangmao.connectors.manifest import load_manifest
from shangmao.connectors.runner import run_file_import_connector
from shangmao.db.session import rls_session
from shangmao.im.webhooks import assert_sales_team_safe, build_group_brief, render_webhook_payload

pytestmark = pytest.mark.contract
REPO_ROOT = Path(__file__).resolve().parents[2]


def _write_csv(path: Path, rows: list[list[str]]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        csv.writer(f).writerows(rows)


def _prepare_lakala_instance(tmp_path: Path, name: str = "inst_v2112") -> tuple[Path, Path]:
    inst_dir = tmp_path / name
    inst_dir.mkdir(parents=True, exist_ok=True)
    src_cfg = REPO_ROOT / "configs" / "connectors" / "lakala-yunzhanggui"
    conn_dir = inst_dir / "lakala-yunzhanggui"
    shutil.copytree(src_cfg, conn_dir)
    mpath = conn_dir / "manifest.yaml"
    raw = yaml.safe_load(mpath.read_text(encoding="utf-8"))
    for out in raw.get("outputs", []):
        if out.get("amount_unit") not in (None, "none"):
            out["amount_unit_verified"] = True
            out["amount_unit_evidence"] = "v2.1.12 合成契约测试核实人民币元口径"
    mpath.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    write_connector_confirmation(
        inst_dir,
        "lakala-yunzhanggui",
        {
            "amount_unit_verified": True,
            "amount_unit_evidence": "v2.1.12 合成契约测试核实人民币元口径",
        },
    )
    return inst_dir, mpath


def test_v2112_lakala_true_expiry_and_dead_stock_isolation(tmp_path: Path) -> None:
    """拉卡拉 CSV 误标生产日期自动纠偏 + JSONL x14+expirationDays 还原 + 过期死货批次隔离。"""
    manifest = load_manifest(REPO_ROOT / "configs/connectors/lakala-yunzhanggui/manifest.yaml")

    # 1) CSV 路径：production_date="0"、expiry_date 实为生产日期、带 expiration_days
    src_csv = tmp_path / "lkl_csv_exp"
    src_csv.mkdir()
    _write_csv(
        src_csv / "inventory_20260930.csv",
        [
            [
                "sku_code",
                "sku_name",
                "category",
                "warehouse",
                "quantity",
                "usable_quantity",
                "occupied_quantity",
                "unit_cost",
                "total_value",
                "production_date",
                "expiry_date",
                "expiration_days",
                "batch_no",
            ],
            # 同一 SKU 混合批次：24 瓶已过期（2024-06-01 + 360天 = 2025-05-27）
            # + 840 瓶新鲜（2026-07-01 + 360天 = 2027-06-26）
            [
                "SKU-MIX",
                "合成微醺苹果",
                "饮品",
                "合成总仓",
                "24",
                "24",
                "0",
                "5.00",
                "120.00",
                "0",
                "20240601",
                "360",
                "B-OLD",
            ],
            [
                "SKU-MIX",
                "合成微醺苹果",
                "饮品",
                "合成总仓",
                "840",
                "840",
                "0",
                "5.00",
                "4200.00",
                "0",
                "20260701",
                "360",
                "B-NEW",
            ],
            # 真临期（2025-11-15 + 360天 = 2026-11-10，距 2026-09-30 剩 41 天）
            [
                "SKU-NEAR",
                "合成临期苏打",
                "饮品",
                "合成总仓",
                "300",
                "300",
                "0",
                "4.00",
                "1200.00",
                "0",
                "20251115",
                "360",
                "B-NEAR",
            ],
            # 100% 全部过期死货（2024-01-01 + 360天 = 2024-12-26）
            [
                "SKU-DEAD",
                "合成全过期老货",
                "零食",
                "合成总仓",
                "50",
                "50",
                "0",
                "10.00",
                "500.00",
                "0",
                "20240101",
                "360",
                "B-DEAD",
            ],
        ],
    )
    res_csv = load_lakala_package(src_csv, tenant_id="t_exp_csv", manifest=manifest)
    assert res_csv.package is not None, res_csv.pre_errors
    snaps = {s["sku"]: s for s in res_csv.package.tables["inventory_snapshots"]}
    # 混合 SKU：新鲜 840 瓶绝不被 24 瓶过期货污染效期或可售量
    assert snaps["SKU-MIX"]["on_hand"] == "864"
    assert snaps["SKU-MIX"]["available"] == "840"
    assert snaps["SKU-MIX"]["expiry_date"] == "2027-06-26"
    # 真临期 SKU：还原出真实到期日 2026-11-10
    assert snaps["SKU-NEAR"]["expiry_date"] == "2026-11-10"
    # 100% 过期死货：可售量严格归 0，保留到期日供死货隔离展示
    assert snaps["SKU-DEAD"]["available"] == "0"
    assert snaps["SKU-DEAD"]["expiry_date"] == "2024-12-26"
    # 2 批过期死货完整写入 extra_raw_docs 供待核销清单展示
    dead_docs = [
        p for dt, p in res_csv.package.extra_raw_docs if dt == "lakala_expired_inventory_lot"
    ]
    assert len(dead_docs) == 2
    assert {d["sku"] for d in dead_docs} == {"SKU-MIX", "SKU-DEAD"}
    bd = res_csv.reconciliation_receipt["ingestion_breakdown"]
    assert bd["inventory_expiry_recomputed_from_prod_days"] == 4
    assert bd["inventory_expired_dead_stock_lots"] == 2
    assert bd["inventory_expired_dead_stock_value_yuan"] == "620.00"

    # 2) JSONL 路径：x14 + expirationDays 自动换算真实到期日
    src_jsonl = tmp_path / "lkl_jsonl_exp"
    src_jsonl.mkdir()
    (src_jsonl / "inventory_20260930.jsonl").write_text(
        json.dumps(
            {
                "warehouseName": "总仓",
                "skuCode": "SKU-JEXP",
                "skuName": "JSONL效期品",
                "qty": 100,
                "usableQty": 100,
                "amount": 500.0,
                "x14": "20260601",
                "expirationDays": 360,
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    res_j = load_lakala_package(src_jsonl, tenant_id="t_exp_jsonl", manifest=manifest)
    assert res_j.package is not None, res_j.pre_errors
    assert res_j.package.tables["inventory_snapshots"][0]["expiry_date"] == "2027-05-27"


def test_v2112_alert_radar_ux_fixes_and_rls_end_to_end(
    admin_engine: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """全链路验证：五大硬伤修复、自适应预警雷达、处置持久化、sales 零成本泄露与群早晚报。"""
    tid = f"t_v2112_{uuid4().hex[:6]}"
    tid_other = f"t_v2112_other_{uuid4().hex[:6]}"
    inst_dir, mpath = _prepare_lakala_instance(tmp_path)
    src = tmp_path / "synth_radar_src"
    src.mkdir()

    # 1) 门店档案：含核心利润大户、正常高频店、内部业务员虚拟号、业务员下滑对比
    _write_csv(
        src / "stores.csv",
        [
            ["store_id", "store_name", "area", "salesperson", "status"],
            ["C1", "城西核心大商超", "城西片区", "rep_a", "1"],
            ["C2", "城南稳健便利店", "城南片区", "rep_a", "1"],
            ["C3", "城东持续活跃店", "城东片区", "rep_b", "1"],
            ["C4", "业务员-测试内部号", "内部虚拟", "rep_a", "1"],
        ],
    )

    # 2) 销售订单（覆盖 2026-08 与 2026-09 两整月）：
    # - C1 核心利润大户：8月每 5 天进货一次，9月停单 34 天 -> 必触发核心掉单预警！
    # - C2/C3 9月保持高频进货；但业务乙在 9月业绩环比下滑 > 50% -> 触发团队异动预警！
    # - C4 内部号（业务员-测试内部号）：8月10日下单后停单 -> 自动剔除，不入警告！
    # - SKU-INV 价格倒挂（6元 < 进价10元，亏200元）-> 仅老板可见，sales/ops 严禁泄露！
    sales_hdr = [
        "order_id",
        "order_line_id",
        "order_date",
        "store_id",
        "store_name",
        "sku_code",
        "sku_name",
        "category",
        "quantity",
        "unit_price",
        "cost_price",
        "amount",
        "cost_amount",
        "line_refund_amount",
        "line_refund_quantity",
        "order_status_code",
        "sale_unit",
        "unit_conversion",
        "salesman_name",
        "area_name",
    ]
    sales_rows = [sales_hdr]
    # C1：8月每 5 天下 1 大单（100 件 @ 50元=5000元，成本 30元=3000元，毛利 2000元）
    for idx, d in enumerate(
        ["2026-08-02", "2026-08-07", "2026-08-12", "2026-08-17", "2026-08-22", "2026-08-27"], 1
    ):
        sales_rows.append(
            [
                f"SO-C1-{idx}",
                f"L-C1-{idx}",
                d,
                "C1",
                "城西核心大商超",
                "SKU-FAST",
                "合成畅销气泡水",
                "饮料",
                "100",
                "50.00",
                "30.00",
                "5000.00",
                "3000.00",
                "0.00",
                "0",
                "5",
                "箱",
                "1",
                "rep_a",
                "城西片区",
            ]
        )
    # C4 内部虚拟号（8月 05/10 两次小单，停单 51 天 -> 必须被自动剔除！）
    for idx, d in enumerate(["2026-08-05", "2026-08-10"], 1):
        sales_rows.append(
            [
                f"SO-INT-{idx}",
                f"L-INT-{idx}",
                d,
                "C4",
                "业务员-测试内部号",
                "SKU-FAST",
                "合成畅销气泡水",
                "饮料",
                "1",
                "63.00",
                "30.00",
                "63.00",
                "30.00",
                "0.00",
                "0",
                "5",
                "箱",
                "1",
                "rep_a",
                "内部虚拟",
            ]
        )
    # C2（rep_a，8月与9月稳定复购，保证 SKU-FAST 9月高流速：30天卖 600 箱 -> 日均 20 箱）
    for idx, d in enumerate(
        [
            "2026-08-10",
            "2026-08-20",
            "2026-09-03",
            "2026-09-12",
            "2026-09-21",
            "2026-09-29",
        ],
        1,
    ):
        sales_rows.append(
            [
                f"SO-C2-{idx}",
                f"L-C2-{idx}",
                d,
                "C2",
                "城南稳健便利店",
                "SKU-FAST",
                "合成畅销气泡水",
                "饮料",
                "150",
                "50.00",
                "30.00",
                "7500.00",
                "4500.00",
                "0.00",
                "0",
                "5",
                "箱",
                "1",
                "rep_a",
                "城南片区",
            ]
        )
    # C3（rep_b）：8月买 20000 元，9月骤降到 3000 元，并含一笔 SKU-INV 价格倒挂单（亏 200 元）
    sales_rows.append(
        [
            "SO-C3-AUG",
            "L-C3-AUG",
            "2026-08-15",
            "C3",
            "城东持续活跃店",
            "SKU-FAST",
            "合成畅销气泡水",
            "饮料",
            "400",
            "50.00",
            "30.00",
            "20000.00",
            "12000.00",
            "0.00",
            "0",
            "5",
            "箱",
            "1",
            "rep_b",
            "城东片区",
        ]
    )
    sales_rows.append(
        [
            "SO-C3-SEP-1",
            "L-C3-SEP-1",
            "2026-09-20",
            "C3",
            "城东持续活跃店",
            "SKU-FAST",
            "合成畅销气泡水",
            "饮料",
            "54",
            "50.00",
            "30.00",
            "2700.00",
            "1620.00",
            "0.00",
            "0",
            "5",
            "箱",
            "1",
            "rep_b",
            "城东片区",
        ]
    )
    sales_rows.append(
        [
            "SO-C3-INV",
            "L-C3-INV",
            "2026-09-25",
            "C3",
            "城东持续活跃店",
            "SKU-INV",
            "合成倒挂低价零食",
            "零食",
            "50",
            "6.00",
            "10.00",
            "300.00",
            "500.00",
            "0.00",
            "0",
            "5",
            "箱",
            "1",
            "rep_b",
            "城东片区",
        ]
    )
    _write_csv(src / "sales.csv", sales_rows)

    # 3) 库存快照（2026-09-30，expiry_date 误标生产日期 + expiration_days）：
    # - SKU-FAST：剩 45 天到期，库存 200 箱，近30天日均销 21.8 箱 -> 10 天内卖光，绝不误报临期预警！
    # - SKU-SLOW：剩 40 天到期，库存 300 箱，近30天日均销 0 -> 300 箱全卖不完，必触发真临期预警！
    # - SKU-DEAD：已过期 200 天，50 箱 @ 10 元 = 500 元 -> 隔离到死货清单 + 触发死货核销提醒！
    _write_csv(
        src / "inventory_20260930.csv",
        [
            [
                "sku_code",
                "sku_name",
                "category",
                "warehouse",
                "quantity",
                "usable_quantity",
                "occupied_quantity",
                "unit_cost",
                "total_value",
                "production_date",
                "expiry_date",
                "expiration_days",
                "batch_no",
            ],
            # 2025-11-19 + 360 = 2026-11-14 (剩 45 天，畅销卖得完)
            [
                "SKU-FAST",
                "合成畅销气泡水",
                "饮料",
                "合成总仓",
                "200",
                "200",
                "0",
                "30.00",
                "6000.00",
                "0",
                "20251119",
                "360",
                "BF1",
            ],
            # 2025-11-14 + 360 = 2026-11-09 (剩 40 天，滞销卖不完)
            [
                "SKU-SLOW",
                "合成慢销临期茶",
                "饮料",
                "合成总仓",
                "300",
                "300",
                "0",
                "12.00",
                "3600.00",
                "0",
                "20251114",
                "360",
                "BS1",
            ],
            # 2024-03-01 + 360 = 2025-02-24 (已过期死货)
            [
                "SKU-DEAD",
                "合成账面过期死货",
                "零食",
                "合成总仓",
                "50",
                "50",
                "0",
                "10.00",
                "500.00",
                "0",
                "20240301",
                "360",
                "BD1",
            ],
        ],
    )

    with Session(admin_engine) as s:
        res = run_file_import_connector(
            mpath,
            source_dir=src,
            tenant_id=tid,
            dry_run=False,
            session=s,
            instance_dir=inst_dir,
        )
        # 补齐无交易日的采集凭据，允许判断整月掉单和人效。
        s.execute(text(
            "INSERT INTO sync_batch_coverage (tenant_id, batch_id, domain, business_date, status)"
            " SELECT :t, (SELECT MIN(batch_id) FROM sync_batches WHERE tenant_id=:t),"
            " 'sales_lines', d, 'complete'"
            " FROM generate_series(date '2026-09-01', date '2026-09-30', '1 day') d"
            " ON CONFLICT DO NOTHING"
        ), {"t": tid})
        s.commit()
    rep = res.to_dict()
    assert rep["contract_status"] == "passed", rep

    boss = ViewerContext(tenant_id=tid, user_id="boss_t", role="boss", is_demo=False)
    ops = ViewerContext(tenant_id=tid, user_id="ops_t", role="ops", is_demo=False)
    sales_a = ViewerContext(tenant_id=tid, user_id="rep_a", role="sales", is_demo=False)
    flt = CockpitFilters(
        period_start="2026-09-01",
        period_end="2026-10-01",
        as_of_date="2026-09-30",
    )

    with rls_session(tid, "boss_t", "boss", engine=admin_engine) as s:
        # A. 运营页硬伤修复：区域/线路回落 route_name + 自动剔除内部号 + 历史贡献降序
        op = query_operations(s, boss, flt)
        warn_names = [w["customer_name"] for w in op.data["warning_stores"]]
        assert "城西核心大商超" in warn_names
        assert "业务员-测试内部号" not in warn_names
        assert op.data["excluded_internal_warning_count"] >= 1
        c1_warn = next(
            w for w in op.data["warning_stores"] if w["customer_name"] == "城西核心大商超"
        )
        assert c1_warn["dim_node_name"] == "城西片区"
        assert c1_warn["hist_sales_cents"] == 3000000

        # B. 商品页硬伤修复：连续净销售额 X 轴 + 品类汇总
        pr = query_products(s, boss, flt)
        assert pr.data["product_quadrant"]["x_metric"] == "net_sales_cents"
        assert len(pr.data["category_summary"]) >= 2

        # C. 库存页硬伤修复：死货隔离 + 绝不出现「临期（剩余 -X 天）」
        proc = query_procurement(s, boss, flt)
        assert proc.data["expired_dead_stock"]["lot_count"] == 1
        assert proc.data["expired_dead_stock"]["total_value_cents"] == 50000
        assert proc.data["kpi"]["sellable_inventory_value_cents"] == 960000
        for st_it in proc.data["stock_items"]:
            assert "临期（剩余 -" not in str(st_it.get("expiry_status") or "")

        # D. 数据自适应经营预警雷达（老板视角）：5 类预警全部自动推导并按金额排序
        radar = query_alert_radar(s, boss, flt)
        active = radar["active_alerts"]
        cats_hit = {a["category"] for a in active}
        assert "core_customer_drop" in cats_hit
        assert "near_expiry_unsellable" in cats_hit
        assert "price_inversion_margin_bleed" in cats_hit
        assert "expired_dead_stock_writeoff" in cats_hit
        assert "rep_performance_anomaly" in cats_hit

        # 畅销品 SKU-FAST 虽剩 45 天但 10 天卖光 -> 绝不误报真临期预警！
        near_skus = {a["entity_key"] for a in active if a["category"] == "near_expiry_unsellable"}
        assert "SKU-SLOW" in near_skus
        assert "SKU-FAST" not in near_skus
        assert radar["thresholds_derived"]["near_expiry_unsellable"]["filtered_fast_movers"] >= 1

        # 内部号绝不出现在核心掉单预警
        drop_names = {a["entity_name"] for a in active if a["category"] == "core_customer_drop"}
        assert "城西核心大商超" in drop_names
        assert "业务员-测试内部号" not in drop_names

        # E. 一键闭环处置持久化：派人跟进 -> 已处理 -> 撤销恢复 -> 忽略30天
        c1_alert = next(a for a in active if a["entity_name"] == "城西核心大商超")
        execute_alert_action(
            s,
            boss,
            alert_key=c1_alert["alert_key"],
            action="follow_up",
            assignee="业务甲",
            note="今天下午回访",
        )
        r_after_fu = query_alert_radar(s, boss, flt)
        c1_fu = next(
            a for a in r_after_fu["active_alerts"] if a["alert_key"] == c1_alert["alert_key"]
        )
        assert c1_fu["disposition"]["action"] == "follow_up"
        assert c1_fu["disposition"]["assignee"] == "业务甲"

        execute_alert_action(s, boss, alert_key=c1_alert["alert_key"], action="dismissed")
        r_after_dis = query_alert_radar(s, boss, flt)
        assert all(a["alert_key"] != c1_alert["alert_key"] for a in r_after_dis["active_alerts"])
        assert any(a["alert_key"] == c1_alert["alert_key"] for a in r_after_dis["handled_alerts"])

        execute_alert_action(s, boss, alert_key=c1_alert["alert_key"], action="reopen")
        r_reopened = query_alert_radar(s, boss, flt)
        assert any(a["alert_key"] == c1_alert["alert_key"] for a in r_reopened["active_alerts"])

        # F. 群早晚报推送（高管群含预警，业务群严格零成本/毛利泄露）
        brief_exec = build_group_brief(
            s,
            tenant_id=tid,
            actor_user_id="boss_t",
            report_kind="morning",
            report_date=date(2026, 9, 30),
            audience_level="executive",
        )
        assert any("经营预警雷达" in h for h in brief_exec.highlights)

        brief_sales = build_group_brief(
            s,
            tenant_id=tid,
            actor_user_id="ops_t",
            report_kind="morning",
            report_date=date(2026, 9, 30),
            audience_level="sales_team",
        )
        rendered_sales, _ = render_webhook_payload("wecom_webhook", brief_sales)
        assert_sales_team_safe(brief_sales.structured_metrics, rendered_sales)

    # G. 岗位权限防泄露：ops 与 sales 零敏感键、零毛利/倒挂泄露
    with rls_session(tid, "ops_t", "ops", engine=admin_engine) as s:
        r_ops = query_alert_radar(s, ops, flt)
        assert contains_sensitive_keys(r_ops, "ops") == []
        assert all(
            a["category"] != "price_inversion_margin_bleed" for a in r_ops["active_alerts"]
        )
        proc_ops = query_procurement(s, ops, flt)
        assert contains_sensitive_keys(proc_ops.model_dump(), "ops") == []

    with rls_session(tid, "rep_a", "sales", engine=admin_engine) as s:
        r_sales = query_alert_radar(s, sales_a, flt)
        assert contains_sensitive_keys(r_sales, "sales") == []
        assert all(a["category"] == "core_customer_drop" for a in r_sales["active_alerts"])
        assert "毛利" not in json.dumps(r_sales, ensure_ascii=False)
        assert r_sales["can_action"] is False

    # H. RLS 跨租户隔离：另一租户看不到本租户任何预警或处置
    with rls_session(tid_other, "boss_other", "boss", engine=admin_engine) as s:
        boss_other = ViewerContext(
            tenant_id=tid_other, user_id="boss_other", role="boss", is_demo=False
        )
        r_other = query_alert_radar(s, boss_other, flt)
        assert r_other["active_alerts"] == []
        assert r_other["handled_alerts"] == []

    # I. /d 原单中文电子小票接口（含明细行、线路、零 unit_cost_cents，且 sales 可查本人片区）
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "test-v2112-pw")
    monkeypatch.setenv("SMB_LINK_SECRET", "test-link-secret-v2112-32bytes-minimum-ok!")
    monkeypatch.setattr("shangmao.api.app.app_engine", lambda: admin_engine)
    monkeypatch.setattr("shangmao.api.cockpit_routes.app_engine", lambda: admin_engine)

    with rls_session(tid, "rep_a", "sales", engine=admin_engine) as s:
        sales_d_url = issue_detail_link(s, sales_a, "sales_order:SO-C1-1")

    app_sales = create_app(local_identity=(tid, "rep_a", "sales"))
    client_sales = TestClient(app_sales)
    d_resp = client_sales.get(sales_d_url, auth=("rep_a", "test-v2112-pw"))
    assert d_resp.status_code == 200, d_resp.text
    det = d_resp.json()["detail"]
    assert det["doc_no"] == "SO-C1-1"
    assert det["route_name"] == "城西片区"
    assert len(det["lines"]) == 1
    assert det["lines"][0]["product_name"] == "合成畅销气泡水"
    assert det["lines"][0]["line_amount_cents"] == 500000
    assert contains_sensitive_keys(det, "sales") == []

    # sales 调用预警处置写接口必须 403
    act_denied = client_sales.post(
        "/api/workbench/alerts/action",
        auth=("rep_a", "test-v2112-pw"),
        headers={"X-SMB-CSRF": "1"},
        json={"alert_key": "core_drop:customer:x", "action": "dismissed"},
    )
    assert act_denied.status_code == 403

    # boss 调用 GET /api/workbench/alerts + POST /api/workbench/alerts/action 全链路 200
    app_boss = create_app(local_identity=(tid, "boss_t", "boss"))
    client_boss = TestClient(app_boss)
    al_params = {
        "period_start": "2026-09-01",
        "period_end": "2026-10-01",
        "as_of_date": "2026-09-30",
    }
    al_resp = client_boss.get(
        "/api/workbench/alerts",
        params=al_params,
        auth=("boss_t", "test-v2112-pw"),
    )
    assert al_resp.status_code == 200, al_resp.text
    al_json = al_resp.json()
    assert al_json["summary"]["active_count"] >= 4

    # 测试把城西核心大商超加入白名单 -> 立即从预警与运营沉默清单中永久剔除
    c1_k = next(
        a["entity_key"]
        for a in al_json["active_alerts"]
        if a["entity_name"] == "城西核心大商超"
    )
    wl_resp = client_boss.post(
        "/api/workbench/alerts/action",
        auth=("boss_t", "test-v2112-pw"),
        headers={"X-SMB-CSRF": "1"},
        json={
            "alert_key": f"core_drop:customer:{c1_k}",
            "action": "whitelist_customer",
            "entity_type": "customer",
            "entity_key": c1_k,
        },
    )
    assert wl_resp.status_code == 200, wl_resp.text
    al_after_wl = client_boss.get(
        "/api/workbench/alerts",
        params=al_params,
        auth=("boss_t", "test-v2112-pw"),
    ).json()
    assert all(a["entity_name"] != "城西核心大商超" for a in al_after_wl["active_alerts"])

    # 验证审计日志落库留痕
    with Session(admin_engine) as s:
        cnt = s.scalar(
            text(
                "SELECT COUNT(*) FROM telemetry_events"
                " WHERE tenant_id = :t AND event_type = 'alert_radar_action'"
            ),
            {"t": tid},
        )
        assert int(cnt or 0) >= 4
