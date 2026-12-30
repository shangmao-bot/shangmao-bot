"""WO-61 门店与区域绩效产出契约测试（真实 PostgreSQL 16 + FORCE RLS）。"""

from __future__ import annotations

import base64
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from shangmao.api.app import create_app
from shangmao.auth.viewer import contains_sensitive_keys
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.instance import events_log_path, init_instance
from shangmao.ontology.event_log import OntologyEvent, record_and_apply
from shangmao.ontology.keys import customer_natural_key, dim_node_key
from shangmao.reconcile.metrics import net_sales_cents

pytestmark = pytest.mark.contract


def _auth(user: str, pw: str) -> dict[str, str]:
    tok = base64.b64encode(f"{user}:{pw}".encode()).decode()
    return {"Authorization": f"Basic {tok}"}


def _seed_wo61_tenant(
    seed,
    tmp_path: Path,
    *,
    with_dim: bool = True,
    with_route: bool = False,
    include_missing_ret_day: bool = False,
) -> tuple[str, Path, dict[str, int]]:
    t = seed.tenant_id
    cfg = tmp_path / f"inst_wo61_{'dim' if with_dim else ('rt' if with_route else 'none')}"
    init_instance(cfg)
    log = events_log_path(cfg)

    orders = [
        {
            "doc_no": "SO-01",
            "business_date": "2026-10-10",
            "customer_name": "东线门店甲",
            **({"route_name": "订单东线"} if with_route else {}),
        },
        {
            "doc_no": "SO-02",
            "business_date": "2026-10-12",
            "customer_name": "东线门店乙",
            **({"route_name": "订单东线"} if with_route else {}),
        },
        {
            "doc_no": "SO-03",
            "business_date": "2026-10-15",
            "customer_name": "西线门店丙",
            **({"route_name": "订单西线"} if with_route else {}),
        },
        {
            "doc_no": "SO-D1",
            "business_date": "2026-10-18",
            "customer_name": "二批商丁",
            **({"route_name": "订单东线"} if with_route else {}),
        },
    ]
    order_lines = [
        {
            "doc_no": "SO-01",
            "line_no": "1",
            "sku": "SKU-A",
            "trade_unit": "箱",
            "trade_qty": "2",
            "trade_unit_price": "50.00",
            "base_unit": "瓶",
            "base_qty": "24",
            "unit_cost": "2.00",
        },
        {
            "doc_no": "SO-02",
            "line_no": "1",
            "sku": "SKU-A",
            "trade_unit": "箱",
            "trade_qty": "1",
            "trade_unit_price": "50.00",
            "base_unit": "瓶",
            "base_qty": "12",
            # 故意缺成本：测三态毛利待核
        },
        {
            "doc_no": "SO-03",
            "line_no": "1",
            "sku": "SKU-B",
            "trade_unit": "箱",
            "trade_qty": "3",
            "trade_unit_price": "20.00",
            "base_unit": "瓶",
            "base_qty": "72",
            "unit_cost": "0.50",
        },
        {
            "doc_no": "SO-D1",
            "line_no": "1",
            "sku": "SKU-A",
            "trade_unit": "箱",
            "trade_qty": "10",
            "trade_unit_price": "40.00",
            "base_unit": "瓶",
            "base_qty": "120",
            "unit_cost": "2.00",
        },
    ]
    if include_missing_ret_day:
        orders.append(
            {
                "doc_no": "SO-04",
                "business_date": "2026-10-25",
                "customer_name": "东线门店甲",
                **({"route_name": "订单东线"} if with_route else {}),
            }
        )
        order_lines.append(
            {
                "doc_no": "SO-04",
                "line_no": "1",
                "sku": "SKU-A",
                "trade_unit": "箱",
                "trade_qty": "1",
                "trade_unit_price": "50.00",
                "base_unit": "瓶",
                "base_qty": "12",
                "unit_cost": "2.00",
            }
        )

    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"wo61-b1-{t}",
                data_cutoff_at="2026-10-31T23:59:59+08:00",
                exporter_name="erp-wo61",
                source_system="erp-wo61",
                tables={
                    "customers": [
                        {"external_code": "C1", "name": "东线门店甲", "customer_role": "terminal"},
                        {"external_code": "C2", "name": "东线门店乙", "customer_role": "terminal"},
                        {"external_code": "C3", "name": "西线门店丙", "customer_role": "terminal"},
                        {
                            "external_code": "C4",
                            "name": "东线未开单店",
                            "customer_role": "terminal",
                        },
                        {
                            "external_code": "D1",
                            "name": "二批商丁",
                            "customer_role": "sub_distributor",
                        },
                    ],
                    "products": [
                        {"sku": "SKU-A", "name": "合成茶饮A", "base_category": "茶饮"},
                        {"sku": "SKU-B", "name": "合成水饮B", "base_category": "水饮"},
                    ],
                    "sales_orders": orders,
                    "sales_order_lines": order_lines,
                    "returns": [
                        {
                            "doc_no": "RT-01",
                            "business_date": "2026-10-20",
                            "customer_name": "西线门店丙",
                        }
                    ],
                    "return_lines": [
                        {
                            "doc_no": "RT-01",
                            "line_no": "1",
                            "sku": "SKU-B",
                            "trade_unit": "箱",
                            "trade_qty": "1",
                            "trade_unit_price": "20.00",
                            "base_unit": "瓶",
                            "base_qty": "24",
                            "order_doc_no": "SO-03",
                            "order_line_no": "1",
                        }
                    ],
                },
            ),
        )

        if include_missing_ret_day:
            # 显式标记 2026-10-25 缺售后覆盖，验证严格三态返回 None
            batch_id_cov = int(
                s.scalar(
                    text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t LIMIT 1"),
                    {"t": t},
                )
                or 0
            )
            for dt in ("2026-10-10", "2026-10-12", "2026-10-15", "2026-10-18", "2026-10-20"):
                s.execute(
                    text(
                        "INSERT INTO sync_batch_coverage ("
                        "  tenant_id, batch_id, domain, business_date, status"
                        ") VALUES (:t, :b, 'returns', CAST(:d AS date), 'complete')"
                        " ON CONFLICT DO NOTHING"
                    ),
                    {"t": t, "b": batch_id_cov, "d": dt},
                )
            s.execute(
                text(
                    "INSERT INTO sync_batch_coverage ("
                    "  tenant_id, batch_id, domain, business_date, status"
                    ") VALUES (:t, :b, 'returns', '2026-10-25', 'missing')"
                    " ON CONFLICT DO NOTHING"
                ),
                {"t": t, "b": batch_id_cov},
            )

        cids = {
            row[0]: int(row[1])
            for row in s.execute(
                text("SELECT external_code, customer_id FROM std_customers WHERE tenant_id = :t"),
                {"t": t},
            ).all()
        }
        batch_id = int(
            s.scalar(
                text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t LIMIT 1"),
                {"t": t},
            )
            or 0
        )
        s.execute(
            text(
                "INSERT INTO std_assignments ("
                "  tenant_id, customer_id, product_line_id, rep_user_id,"
                "  valid_from, assignment_source, import_batch_id"
                ") VALUES"
                "  (:t, :c1, 'ALL', 'rep-a', '2026-01-01', 'erp_master', :b),"
                "  (:t, :c2, 'ALL', 'rep-a', '2026-01-01', 'erp_master', :b),"
                "  (:t, :c3, 'ALL', 'rep-b', '2026-01-01', 'erp_master', :b)"
            ),
            {"t": t, "c1": cids["C1"], "c2": cids["C2"], "c3": cids["C3"], "b": batch_id},
        )
        # 注入应收快照：C1 有逾期欠款 1000 分，C2 正常 0 逾期
        s.execute(
            text(
                "INSERT INTO std_ar_snapshots ("
                "  tenant_id, snapshot_date, customer_id, balance_cents,"
                "  overdue_1_30_cents, overdue_31_60_cents, overdue_61_plus_cents"
                ") VALUES"
                "  (:t, '2026-10-20', :c1, 5000, 1000, 0, 0),"
                "  (:t, '2026-10-20', :c2, 2000, 0, 0, 0)"
            ),
            {"t": t, "c1": cids["C1"], "c2": cids["C2"]},
        )

        if with_dim:
            record_and_apply(
                s,
                log,
                OntologyEvent(
                    tenant_id=t,
                    event_type="UPSERT_DIMENSION",
                    actor="boss",
                    payload={
                        "dim_key": "route",
                        "name": "业务线路",
                        "target_entity_type": "customer",
                    },
                ),
            )
            for rcode, rname in (("R-E", "城东线"), ("R-W", "城西线")):
                record_and_apply(
                    s,
                    log,
                    OntologyEvent(
                        tenant_id=t,
                        event_type="UPSERT_DIMENSION_NODE",
                        actor="boss",
                        payload={
                            "dim_key": "route",
                            "node_key": dim_node_key("route", rcode),
                            "code": rcode,
                            "name": rname,
                        },
                    ),
                )
            for ext, cname, rcode in (
                ("C1", "东线门店甲", "R-E"),
                ("C2", "东线门店乙", "R-E"),
                ("C4", "东线未开单店", "R-E"),
                ("C3", "西线门店丙", "R-W"),
            ):
                nk, _ = customer_natural_key("erp-wo61", ext, cname)
                record_and_apply(
                    s,
                    log,
                    OntologyEvent(
                        tenant_id=t,
                        event_type="BIND_DIMENSION",
                        actor="boss",
                        payload={
                            "entity_type": "customer",
                            "entity_key": nk,
                            "dim_key": "route",
                            "node_key": dim_node_key("route", rcode),
                        },
                    ),
                )
    return t, cfg, cids


def test_wo61_five_roles_operations_performance_and_isolation(
    seed, monkeypatch, tmp_path: Path
) -> None:
    t, cfg, cids = _seed_wo61_tenant(seed, tmp_path, with_dim=True)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "wo61-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "wo61-secret-synthetic-32bytes-key")

    expected_term_net = 10000 + 5000 + 6000 - 2000  # 19000 分（排除二批商 D1 的 40000 分）
    with seed.session() as s:
        assert net_sales_cents(s, t, "2026-10-01", "2026-11-01") == expected_term_net + 40000

    # 1. boss / finance 视角：全量财务列、分区域守恒、单店逾期标记、向后兼容键齐全
    for role, uid in (("boss", "boss-1"), ("finance", "fin-1")):
        client = TestClient(create_app(config_dir=cfg, local_identity=(t, uid, role)))
        hdr = _auth(uid, "wo61-pass")
        boot = client.get("/api/workbench/bootstrap", headers=hdr).json()
        distill_tabs = [x for x in boot["tabs"] if x["id"] == "distill-insights"]
        assert len(distill_tabs) == 1
        assert distill_tabs[0]["title"] == "商圈与卖进"

        resp = client.get("/api/workbench/operations", headers=hdr)
        assert resp.status_code == 200
        data = resp.json()["data"]

        # 向后兼容原顶层字段
        for legacy_key in (
            "kpi",
            "return_coverage",
            "lifecycle_summary",
            "daily_series",
            "daily_heatmap",
            "store_quadrant",
            "warning_stores",
            "warning_stores_total_count",
            "excluded_internal_warning_count",
            "reorder_summary",
            "reorder_alerts",
            "fulfillment_card",
            "region_performance",
            "store_performance",
        ):
            assert legacy_key in data, f"缺少顶层键 {legacy_key}"

        kpi = data["kpi"]
        assert kpi["terminal_net_sales_cents"] == expected_term_net
        assert kpi["terminal_gross_sales_cents"] == 21000
        assert kpi["terminal_returns_cents"] == 2000
        assert kpi["terminal_order_count"] == 3
        assert kpi["overdue_ar_terminal_count"] == 1
        # C1 销10000 成本4800 -> gp1=5200；C2 缺成本(1行)；C3 净销4000 成本2400 -> gp1=1600
        assert kpi["terminal_gp1_cents"] == 6800
        assert kpi["terminal_missing_cost_rows"] == 1

        rp = data["region_performance"]
        assert rp["mode"] == "dimension"
        assert sum(r["net_sales_cents"] for r in rp["rows"]) == kpi["terminal_net_sales_cents"]
        by_reg = {r["region_name"]: r for r in rp["rows"]}
        assert by_reg["城东线"]["total_terminals"] == 3
        assert by_reg["城东线"]["ordered_terminals"] == 2
        assert by_reg["城东线"]["gross_profit_one_cents"] == 5200
        # 毛利率分母必须是已核收入 10000（绝不能用 15000）
        assert by_reg["城东线"]["gross_margin_one_pct"] == 52.0
        assert by_reg["城东线"]["missing_cost_rows"] == 1
        assert by_reg["城西线"]["net_sales_cents"] == 4000
        assert by_reg["城西线"]["gross_profit_one_cents"] == 1600

        sp = data["store_performance"]
        assert sp["total_count"] == 3
        assert sp["truncated"] is False
        by_cid = {s["customer_id"]: s for s in sp["items"]}
        assert by_cid[cids["C1"]]["has_overdue_ar"] is True
        assert by_cid[cids["C2"]]["has_overdue_ar"] is False
        # C2 全行缺进价 -> 毛利一与毛利率必须严格 None
        assert by_cid[cids["C2"]]["gross_profit_one_cents"] is None
        assert by_cid[cids["C2"]]["gross_margin_one_pct"] is None
        assert by_cid[cids["C2"]]["missing_cost_rows"] == 1
        assert by_cid[cids["C3"]]["gross_profit_one_cents"] == 1600

    # 2. ops / scm / sales 视角：200 OK（不触发 0041 AR RLS），零敏感键与零财务键名
    for role, uid in (("ops", "ops-1"), ("scm", "scm-1"), ("sales", "rep-a")):
        client = TestClient(create_app(config_dir=cfg, local_identity=(t, uid, role)))
        hdr = _auth(uid, "wo61-pass")
        boot = client.get("/api/workbench/bootstrap", headers=hdr).json()
        tab_ids = {x["id"] for x in boot["tabs"]}
        if role == "sales":
            assert "distill-insights" not in tab_ids
        else:
            assert "distill-insights" in tab_ids
            assert (
                next(x for x in boot["tabs"] if x["id"] == "distill-insights")["title"]
                == "商圈与卖进"
            )

        resp = client.get("/api/workbench/operations", headers=hdr)
        assert resp.status_code == 200, f"{role} 失败: {resp.text}"
        payload = resp.json()
        assert contains_sensitive_keys(payload, role) == [], f"{role} 泄漏敏感键"
        kpi = payload["data"]["kpi"]
        for forbidden in (
            "terminal_gp1_cents",
            "terminal_gm1_pct",
            "terminal_missing_cost_rows",
            "overdue_ar_terminal_count",
        ):
            assert forbidden not in kpi, f"{role} kpi 误含 {forbidden}"
        for r in payload["data"]["region_performance"]["rows"]:
            assert "gross_profit_one_cents" not in r
            assert "gross_margin_one_pct" not in r
            assert "missing_cost_rows" not in r
        for s_row in payload["data"]["store_performance"]["items"]:
            assert "gross_profit_one_cents" not in s_row
            assert "gross_margin_one_pct" not in s_row
            assert "missing_cost_rows" not in s_row
            assert "has_overdue_ar" not in s_row
        if role == "sales":
            sp_items = payload["data"]["store_performance"]["items"]
            assert all(x["store_name"] != "西线门店丙" for x in sp_items)


def test_wo61_order_route_and_unassigned_modes(seed, monkeypatch, tmp_path: Path) -> None:
    t, cfg, _ = _seed_wo61_tenant(seed, tmp_path, with_dim=False, with_route=True)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "wo61-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "wo61-secret-synthetic-32bytes-key")
    client = TestClient(create_app(config_dir=cfg, local_identity=(t, "boss-1", "boss")))
    resp = client.get("/api/workbench/operations", headers=_auth("boss-1", "wo61-pass"))
    assert resp.status_code == 200
    rp = resp.json()["data"]["region_performance"]
    assert rp["mode"] == "order_route"
    assert sum(r["net_sales_cents"] for r in rp["rows"]) == 19000
    assert all(r["total_terminals"] is None for r in rp["rows"])


def test_wo61_unassigned_region_mode(seed, monkeypatch, tmp_path: Path) -> None:
    t, cfg, _ = _seed_wo61_tenant(seed, tmp_path, with_dim=False, with_route=False)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "wo61-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "wo61-secret-synthetic-32bytes-key")
    client = TestClient(create_app(config_dir=cfg, local_identity=(t, "boss-1", "boss")))
    resp = client.get("/api/workbench/operations", headers=_auth("boss-1", "wo61-pass"))
    assert resp.status_code == 200
    rp = resp.json()["data"]["region_performance"]
    assert rp["mode"] == "unassigned"
    assert rp["rows"] == []


def test_wo61_missing_return_coverage_strict_none(seed, monkeypatch, tmp_path: Path) -> None:
    t, cfg, _ = _seed_wo61_tenant(
        seed, tmp_path, with_dim=True, include_missing_ret_day=True
    )
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "wo61-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "wo61-secret-synthetic-32bytes-key")
    client = TestClient(create_app(config_dir=cfg, local_identity=(t, "boss-1", "boss")))
    resp = client.get("/api/workbench/operations", headers=_auth("boss-1", "wo61-pass"))
    assert resp.status_code == 200
    data = resp.json()["data"]
    kpi = data["kpi"]
    assert kpi["return_coverage_status"] != "complete"
    for key in (
        "terminal_returns_cents",
        "terminal_net_sales_cents",
        "terminal_return_rate_pct",
        "avg_store_output_cents",
        "avg_order_value_cents",
        "terminal_gp1_cents",
        "terminal_gm1_pct",
    ):
        assert kpi[key] is None, f"缺售后日时 kpi.{key} 必须为 None"
    for r in data["region_performance"]["rows"]:
        for key in (
            "returns_cents",
            "net_sales_cents",
            "share_pct",
            "return_rate_pct",
            "avg_store_output_cents",
            "gross_profit_one_cents",
            "gross_margin_one_pct",
        ):
            assert r[key] is None, f"缺售后日时 region.{key} 必须为 None"
    for s_row in data["store_performance"]["items"]:
        for key in (
            "returns_cents",
            "net_sales_cents",
            "return_rate_pct",
            "avg_order_value_cents",
            "gross_profit_one_cents",
            "gross_margin_one_pct",
        ):
            assert s_row[key] is None, f"缺售后日时 store.{key} 必须为 None"


def test_wo61_multi_bind_dimension_never_doubles_store_revenue_or_gp1(
    seed, monkeypatch, tmp_path: Path
) -> None:
    """当门店在 allow_multi_bind=True 维度下共管绑定 2 个节点时，
    单店净销/毛利绝不翻倍，区域表禁用失真占比。"""
    t, cfg, cids = _seed_wo61_tenant(seed, tmp_path, with_dim=True)
    log = events_log_path(cfg)
    with seed.session() as s, s.begin():
        record_and_apply(
            s,
            log,
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION",
                actor="boss",
                payload={
                    "dim_key": "route",
                    "name": "业务线路与共管组",
                    "target_entity_type": "customer",
                    "allow_multi_bind": True,
                },
            ),
        )
        record_and_apply(
            s,
            log,
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION_NODE",
                actor="boss",
                payload={
                    "dim_key": "route",
                    "node_key": dim_node_key("route", "R-KA"),
                    "code": "R-KA",
                    "name": "重点KA组",
                },
            ),
        )
        nk_c1, _ = customer_natural_key("erp-wo61", "C1", "东线门店甲")
        record_and_apply(
            s,
            log,
            OntologyEvent(
                tenant_id=t,
                event_type="BIND_DIMENSION",
                actor="boss",
                payload={
                    "entity_type": "customer",
                    "entity_key": nk_c1,
                    "dim_key": "route",
                    "node_key": dim_node_key("route", "R-KA"),
                },
            ),
        )

    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "wo61-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "wo61-secret-synthetic-32bytes-key")
    client = TestClient(create_app(config_dir=cfg, local_identity=(t, "boss-1", "boss")))
    resp = client.get("/api/workbench/operations", headers=_auth("boss-1", "wo61-pass"))
    assert resp.status_code == 200
    data = resp.json()["data"]

    # 顶部去重终端净销与毛利一仍为 19000 与 6800
    assert data["kpi"]["terminal_net_sales_cents"] == 19000
    assert data["kpi"]["terminal_gp1_cents"] == 6800

    # 单店绩效榜与四象限：东线门店甲绝不可翻倍成 20000 / 10400
    by_cid = {s["customer_id"]: s for s in data["store_performance"]["items"]}
    c1_row = by_cid[cids["C1"]]
    assert c1_row["net_sales_cents"] == 10000
    assert c1_row["gross_sales_cents"] == 10000
    assert c1_row["gross_profit_one_cents"] == 5200
    assert c1_row["order_count"] == 1
    assert set(c1_row["region_names"]) == {"城东线", "重点KA组"}
    assert "城东线" in c1_row["region_name"]
    assert "重点KA组" in c1_row["region_name"]

    quad_c1 = next(x for x in data["store_quadrant"]["items"] if x["store_name"] == "东线门店甲")
    assert quad_c1["net_sales_cents"] == 10000
    assert quad_c1["gross_profit_one_cents"] == 5200

    # 区域绩效表：检出共管重叠，share_pct 全部置 None 防超 100% 或分母膨胀失真
    rp = data["region_performance"]
    assert rp["has_multi_bind_overlap"] is True
    assert all(r["share_pct"] is None for r in rp["rows"])

    # 非财务岗（ops / sales）同样 200 且零敏感键
    for role, uid in (("ops", "ops-1"), ("sales", "rep-a")):
        c_nonfin = TestClient(create_app(config_dir=cfg, local_identity=(t, uid, role)))
        r_nonfin = c_nonfin.get("/api/workbench/operations", headers=_auth(uid, "wo61-pass"))
        assert r_nonfin.status_code == 200
        assert contains_sensitive_keys(r_nonfin.json(), role) == []
