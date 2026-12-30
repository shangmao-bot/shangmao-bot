"""WO-43 契约测试：只读区域/开单人派生、库存筛选同口径、全量门店中位线与热销商品热力图。"""

from __future__ import annotations

import base64
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from shangmao.api.app import create_app
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.instance import init_instance

pytestmark = pytest.mark.contract


def _auth(user: str, password: str) -> dict[str, str]:
    tok = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {tok}"}


def _seed_wo43_tenant(seed, tmp_path: Path) -> tuple[str, Path]:
    t = seed.tenant_id
    cfg = tmp_path / "inst_wo43"
    init_instance(cfg)

    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"wo43-{t}",
                data_cutoff_at="2026-10-31T23:59:59+08:00",
                exporter_name="zhoupu-test",
                source_system="zhoupu",
                tables={
                    "customers": [
                        {
                            "external_code": "C1",
                            "name": "北区好又多超市",
                            "customer_role": "terminal",
                        },
                        {
                            "external_code": "C2",
                            "name": "南区旺家便利店",
                            "customer_role": "terminal",
                        },
                    ],
                    "products": [
                        {
                            "sku": "691044299011",
                            "name": "伊利纯牛奶250ml",
                            "base_category": "常温奶",
                            "unit_cost": "3.00",
                        },
                        {
                            "sku": "6922577705307",
                            "name": "君乐宝老酸奶139g",
                            "base_category": "低温奶",
                            "unit_cost": "4.00",
                        },
                    ],
                    "warehouses": [
                        {"name": "一号主仓", "warehouse_type": "main"},
                        {"name": "二号分仓", "warehouse_type": "main"},
                    ],
                    "sales_orders": [
                        {
                            "doc_no": "SO-W1",
                            "business_date": "2026-10-05",
                            "customer_name": "北区好又多超市",
                            "route_name": "城北片区",
                            "业务员": "张开单",
                        },
                        {
                            "doc_no": "SO-W2",
                            "business_date": "2026-10-12",
                            "customer_name": "南区旺家便利店",
                            "route_name": "城南片区",
                            "业务员": "李开单",
                        },
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "SO-W1",
                            "line_no": "1",
                            "sku": "691044299011",
                            "trade_qty": "20",
                            "trade_unit": "箱",
                            "trade_unit_price": "50.00",
                            "base_unit": "箱",
                            "base_qty": "20",
                            "unit_cost": "35.00",
                        },
                        {
                            "doc_no": "SO-W2",
                            "line_no": "1",
                            "sku": "6922577705307",
                            "trade_qty": "10",
                            "trade_unit": "箱",
                            "trade_unit_price": "60.00",
                            "base_unit": "箱",
                            "base_qty": "10",
                            "unit_cost": "40.00",
                        },
                    ],
                    "returns": [
                        {
                            "doc_no": "RT-W1",
                            "business_date": "2026-10-12",
                            "customer_name": "南区旺家便利店",
                            "original_order_doc_no": "SO-W2",
                        }
                    ],
                    "return_lines": [
                        {
                            "doc_no": "RT-W1",
                            "line_no": "1",
                            "sku": "6922577705307",
                            "trade_qty": "1",
                            "trade_unit": "箱",
                            "trade_unit_price": "60.00",
                            "base_unit": "箱",
                            "base_qty": "1",
                        }
                    ],
                    "inventory_snapshots": [
                        {
                            "snapshot_date": "2026-10-31",
                            "warehouse_name": "一号主仓",
                            "sku": "691044299011",
                            "on_hand": "2",
                            "allocated": "0",
                            "available": "2",
                        },
                        {
                            "snapshot_date": "2026-10-31",
                            "warehouse_name": "二号分仓",
                            "sku": "6922577705307",
                            "on_hand": "500",
                            "allocated": "0",
                            "available": "500",
                        },
                    ],
                },
            ),
        )
    return t, cfg


def test_wo43_readonly_route_and_order_taker_derivation_with_zero_db_writes(
    seed, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """无维度/归属表时，线路与开单人只读点亮且绝不写库、不泄漏给 sales。"""
    t, cfg = _seed_wo43_tenant(seed, tmp_path)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "wo43-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "wo43-secret-synthetic-32bytes-test-k")
    boss_client = TestClient(create_app(config_dir=cfg, local_identity=(t, "owner", "boss")))
    sales_client = TestClient(create_app(config_dir=cfg, local_identity=(t, "rep1", "sales")))
    bh = _auth("owner", "wo43-pass")
    sh = _auth("rep1", "wo43-pass")

    # 1. boss bootstrap：efficiency 状态为 partial，skus_total_count == 2
    r_boot = boss_client.get("/api/workbench/bootstrap", headers=bh)
    assert r_boot.status_code == 200
    boot = r_boot.json()
    assert boot["filters"]["skus_total_count"] == 2
    eff_tab = next(x for x in boot["tabs"] if x["id"] == "efficiency")
    assert eff_tab["status"] == "partial"

    # 2. sales bootstrap：绝不暴露其他开单人，efficiency 保持 locked
    r_boot_s = sales_client.get("/api/workbench/bootstrap", headers=sh)
    assert r_boot_s.status_code == 200
    eff_tab_s = next(x for x in r_boot_s.json()["tabs"] if x["id"] == "efficiency")
    assert eff_tab_s["status"] == "locked"

    q = {"period_start": "2026-10-01", "period_end": "2026-11-01"}

    # 3. overview / weekly / finance 只读降级为 order_route
    r_ov = boss_client.get("/api/workbench/overview", params=q, headers=bh)
    assert r_ov.status_code == 200
    ov = r_ov.json()["data"]
    assert ov["distribution_mode"] == "order_route"
    route_map = {x["name"]: x["net_sales_cents"] for x in ov["route_distribution"]}
    assert route_map == {"城北片区": 100000, "城南片区": 54000}

    r_wk = boss_client.get("/api/workbench/weekly", params=q, headers=bh)
    assert r_wk.status_code == 200
    wk = r_wk.json()["data"]
    assert wk["matrix_mode"] == "order_route"
    assert {x["name"] for x in wk["dimension_week_matrix"]} == {"城北片区", "城南片区"}
    # SKU 周矩阵行名必须是干净中文品名，不带 13 位条码前缀
    sku_names = {x["name"] for x in wk["sku_week_matrix"]}
    assert sku_names == {"伊利纯牛奶250ml", "君乐宝老酸奶139g"}

    r_fn = boss_client.get("/api/workbench/finance", params=q, headers=bh)
    assert r_fn.status_code == 200
    fn = r_fn.json()["data"]
    assert fn["dimension_margin_mode"] == "order_route"
    assert {x["node_name"] for x in fn["dimension_margins"]} == {"城北片区", "城南片区"}

    # 4. efficiency：boss 看到 order_taker_derived 且 net_sales_cents 诚实置 None；sales 保持 locked
    r_ef = boss_client.get("/api/workbench/efficiency", params=q, headers=bh)
    assert r_ef.status_code == 200
    ef = r_ef.json()
    assert ef["availability"]["status"] == "partial"
    assert ef["data"]["scope"] == "order_taker_derived"
    reps = {r["rep_name"]: r for r in ef["data"]["rep_rows"]}
    assert set(reps.keys()) == {"张开单", "李开单"}
    assert reps["张开单"]["gross_sales_cents"] == 100000
    assert reps["张开单"]["net_sales_cents"] is None

    r_ef_s = sales_client.get("/api/workbench/efficiency", params=q, headers=sh)
    assert r_ef_s.status_code == 200
    assert r_ef_s.json()["availability"]["status"] == "locked"

    # 5. products：heatmap_col_labels 与 sku_trend_heatmap 均为干净中文品名
    r_pr = boss_client.get("/api/workbench/products", params=q, headers=bh)
    assert r_pr.status_code == 200
    pr = r_pr.json()["data"]
    assert set(pr["heatmap_col_labels"]) == {"伊利纯牛奶250ml", "君乐宝老酸奶139g"}
    assert pr["sku_trend_heatmap"]["cols"] == ["10-05", "10-12"]
    assert {r["name"] for r in pr["sku_trend_heatmap"]["rows"]} == {
        "伊利纯牛奶250ml",
        "君乐宝老酸奶139g",
    }

    # 6. procurement：按仓库筛选时 KPI 缺货/积压与明细同口径，且 DOS 图带中文品名
    r_proc_all = boss_client.get("/api/workbench/procurement", params=q, headers=bh)
    assert r_proc_all.status_code == 200
    k_all = r_proc_all.json()["data"]["kpi"]
    assert k_all["stockout_risk"] == 1
    assert k_all["overstock_risk"] == 1

    r_proc_wh1 = boss_client.get(
        "/api/workbench/procurement",
        params={**q, "warehouse": "一号主仓"},
        headers=bh,
    )
    assert r_proc_wh1.status_code == 200
    proc1 = r_proc_wh1.json()["data"]
    assert proc1["kpi"]["stockout_risk"] == 1
    assert proc1["kpi"]["overstock_risk"] == 0
    assert len(proc1["stock_items"]) == 1
    assert proc1["stock_items"][0]["product_name"] == "伊利纯牛奶250ml"
    assert proc1["sku_chart"][0]["display_label"] == "伊利纯牛奶250ml"

    # 7. 严格红线校验：全程零写入 std_assignments 与 ont_dimension_nodes
    with seed.session() as s:
        cnt_a = s.scalar(
            text("SELECT COUNT(*) FROM std_assignments WHERE tenant_id = :t"), {"t": t}
        )
        cnt_d = s.scalar(
            text("SELECT COUNT(*) FROM ont_dimension_nodes WHERE tenant_id = :t"), {"t": t}
        )
        assert cnt_a == 0
        assert cnt_d == 0
