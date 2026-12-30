"""WO-28A 驾驶舱多岗位 FORCE RLS 渗透、人效防重计、缺表降级与确定性对平契约测试。"""

from __future__ import annotations

import base64
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import contains_sensitive_sales_keys
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.instance import events_log_path, init_instance
from shangmao.ontology.event_log import OntologyEvent, record_and_apply
from shangmao.ontology.keys import customer_natural_key, dim_node_key
from shangmao.reconcile.metrics import gross_profit_one_cents, net_sales_cents

pytestmark = pytest.mark.contract


def _auth(user: str, password: str) -> dict[str, str]:
    tok = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {tok}"}


def _seed_cockpit_tenant(seed, tmp_path: Path) -> tuple[str, Path]:
    t = seed.tenant_id
    cfg = tmp_path / "inst_cockpit"
    init_instance(cfg)
    log = events_log_path(cfg)

    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"ck-{t}",
                data_cutoff_at="2026-10-31T23:59:59+08:00",
                exporter_name="erp-ck",
                source_system="erp-ck",
                tables={
                    "customers": [
                        {"external_code": "C1", "name": "东线门店甲", "customer_role": "terminal"},
                        {"external_code": "C2", "name": "共管门店乙", "customer_role": "terminal"},
                        {"external_code": "C3", "name": "西线门店丙", "customer_role": "terminal"},
                        {
                            "external_code": "D1",
                            "name": "二批商丁",
                            "customer_role": "sub_distributor",
                        },
                    ],
                    "products": [
                        {
                            "sku": "SKU-A",
                            "name": "绿茶",
                            "base_category": "茶饮",
                            "unit_cost": "2.00",
                        },
                        {
                            "sku": "SKU-B",
                            "name": "矿泉水",
                            "base_category": "水饮",
                        },
                    ],
                    "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
                    "sales_orders": [
                        {
                            "doc_no": "SO-01",
                            "business_date": "2026-10-05",
                            "customer_name": "东线门店甲",
                        },
                        {
                            "doc_no": "SO-02",
                            "business_date": "2026-10-12",
                            "customer_name": "共管门店乙",
                        },
                        {
                            "doc_no": "SO-03",
                            "business_date": "2026-10-19",
                            "customer_name": "西线门店丙",
                        },
                    ],
                    "sales_order_lines": [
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
                            "unit_cost": "2.00",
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
                        },
                    ],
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
                        }
                    ],
                },
            ),
        )
        cids = {
            row[0]: int(row[1])
            for row in s.execute(
                text("SELECT external_code, customer_id FROM std_customers WHERE tenant_id = :t"),
                {"t": t},
            ).all()
        }
        # rep-a 管 C1 和 C2；rep-b 管 C2（共管店）和 C3
        s.execute(
            text(
                'WITH _ins AS (INSERT INTO sync_batches (tenant_id, data_cutoff_at, '
                "exporter_name, batch_hash) SELECT CAST(:t AS text), now(), 'test-fixture', "
                "'test-assign-' || CAST(:t AS text) WHERE NOT EXISTS (SELECT 1 FROM "
                'sync_batches WHERE tenant_id = CAST(:t AS text)) ON CONFLICT (tenant_id, '
                'batch_hash) DO NOTHING RETURNING batch_id), _b AS (SELECT batch_id FROM _ins '
                'UNION ALL SELECT batch_id FROM sync_batches WHERE tenant_id = CAST(:t AS '
                'text)) INSERT INTO std_assignments (tenant_id, customer_id, product_line_id, '
                'rep_user_id, valid_from, assignment_source, import_batch_id) VALUES (:t, :c1, '
                "'ALL', 'rep-a', '2026-01-01', 'erp_master', (SELECT batch_id FROM _b LIMIT "
                "1)),        (:t, :c2, '茶饮', 'rep-a', '2026-01-01', 'erp_master', (SELECT "
                "batch_id FROM _b LIMIT 1)),        (:t, :c2, '水饮', 'rep-b', '2026-01-01', "
                "'erp_master', (SELECT batch_id FROM _b LIMIT 1)),        (:t, :c3, 'ALL', "
                "'rep-b', '2026-01-01', 'erp_master', (SELECT batch_id FROM _b LIMIT 1))"
            ),
            {"t": t, "c1": cids["C1"], "c2": cids["C2"], "c3": cids["C3"]},
        )

        # 绑定 route 维度
        record_and_apply(
            s,
            log,
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION",
                actor="boss",
                payload={"dim_key": "route", "name": "业务线路", "target_entity_type": "customer"},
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
            ("C2", "共管门店乙", "R-E"),
            ("C3", "西线门店丙", "R-W"),
        ):
            nk, _ = customer_natural_key("erp-ck", ext, cname)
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
    return t, cfg


def test_wo28a_role_rls_penetration_and_metrics_consistency(
    seed, monkeypatch, tmp_path: Path
) -> None:
    t, cfg = _seed_cockpit_tenant(seed, tmp_path)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "ck-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "ck-secret-synthetic-32bytes-test-key")

    # 1. boss 视图：全量 + 毛利一 + 团队人效去重
    boss_client = TestClient(create_app(config_dir=cfg, local_identity=(t, "boss-1", "boss")))
    bh = _auth("boss-1", "ck-pass")
    assert boss_client.get("/cockpit", headers=bh).status_code == 200

    boot = boss_client.get("/api/workbench/bootstrap", headers=bh).json()
    # WO-58 新增「商圈洞察」页签（仅管理岗可见）：boss 可见页签 11 -> 12
    assert len(boot["tabs"]) == 12
    assert boot["coverage_summary"] is not None
    assert "distill-insights" in {tab["id"] for tab in boot["tabs"]}

    ov = boss_client.get("/api/workbench/overview", headers=bh).json()
    wk = boss_client.get("/api/workbench/weekly", headers=bh).json()
    op = boss_client.get("/api/workbench/operations", headers=bh).json()
    pr = boss_client.get("/api/workbench/products", headers=bh).json()
    ef = boss_client.get("/api/workbench/efficiency", headers=bh).json()
    do = boss_client.get("/api/workbench/data-ontology", headers=bh).json()

    # 与 metrics.py 分毫不差（100+50+60-20 = 190 元 = 19000 分）
    with seed.session() as s:
        expected_net = net_sales_cents(s, t, "2026-10-01", "2026-11-01")
        expected_gp1, expected_miss_rows, expected_miss_rev = gross_profit_one_cents(
            s, t, "2026-10-01", "2026-11-01"
        )
    assert ov["data"]["kpi"]["net_sales_cents"] == expected_net == 19000
    assert ov["data"]["kpi"]["gross_profit_one_cents"] == expected_gp1
    assert ov["data"]["kpi"]["missing_cost_rows"] == expected_miss_rows == 2
    assert ov["data"]["kpi"]["missing_cost_revenue_cents"] == expected_miss_rev == 4000
    assert sum(w["net_sales_cents"] for w in wk["data"]["weeks"]) == expected_net
    assert op["data"]["kpi"]["total_terminals"] == 3  # 剔除 D1 二批商
    assert pr["data"]["kpi"]["active_sku_count"] == 2

    # 人效 N:M 共管去重校验：rep-a 15000，rep-b 9000，但团队总额严禁是 24000，必须是 19000！
    assert ef["data"]["scope"] == "team"
    assert ef["data"]["team_kpi"]["active_rep_count"] == 2
    assert ef["data"]["team_kpi"]["team_net_sales_cents"] == 19000
    assert ef["data"]["team_kpi"]["shared_terminal_count"] == 1
    assert ef["data"]["team_kpi"]["avg_net_sales_per_rep_cents"] == 9500
    assert do["data"]["lint"]["ok"] is True

    # 2. ops / scm 剥离成本毛利；finance / expenses-roi 仍 403
    ops_client = TestClient(create_app(config_dir=cfg, local_identity=(t, "ops-1", "ops")))
    oh = _auth("ops-1", "ck-pass")
    ops_boot = ops_client.get("/api/workbench/bootstrap", headers=oh).json()
    ops_tab_ids = {x["id"] for x in ops_boot["tabs"]}
    assert "finance" not in ops_tab_ids
    assert "expenses-roi" not in ops_tab_ids
    # ops 可见页签 9 -> 10（含 WO-58「商圈洞察」）
    assert len(ops_boot["tabs"]) == 10
    assert "distill-insights" in ops_tab_ids
    ops_ef = ops_client.get("/api/workbench/efficiency", headers=oh).json()
    assert "team_gross_profit_one_cents" not in ops_ef["data"]["team_kpi"]
    assert all("gross_profit_one_cents" not in r for r in ops_ef["data"]["rep_rows"])

    # 3. sales（rep-a）：严格只能看本片区，彻底剥离成本/毛利/团队他人/挂起金额
    sales_client = TestClient(create_app(config_dir=cfg, local_identity=(t, "rep-a", "sales")))
    sh = _auth("rep-a", "ck-pass")
    s_boot = sales_client.get("/api/workbench/bootstrap", headers=sh).json()
    assert s_boot["coverage_summary"] is None
    assert {x["id"] for x in s_boot["tabs"]} == {
        "overview",
        "target-profit",
        "weekly",
        "operations",
        "products",
        "efficiency",
    }
    assert sales_client.get("/api/workbench/data-ontology", headers=sh).status_code == 403

    for path in (
        "/api/workbench/overview",
        "/api/workbench/weekly",
        "/api/workbench/operations",
        "/api/workbench/products",
        "/api/workbench/efficiency",
    ):
        resp = sales_client.get(path, headers=sh)
        assert resp.status_code == 200, path
        payload = resp.json()
        assert contains_sensitive_sales_keys(payload) == [], f"{path} 泄漏敏感键"
        assert "西线门店丙" not in resp.text
        assert "rep-b" not in resp.text

    s_ov = sales_client.get("/api/workbench/overview", headers=sh).json()
    assert s_ov["data"]["kpi"]["net_sales_cents"] == 15000  # 仅 C1(10000)+C2(5000)
    s_ef = sales_client.get("/api/workbench/efficiency", headers=sh).json()
    assert s_ef["data"]["scope"] == "self"
    assert "team_kpi" not in s_ef["data"]
    assert s_ef["data"]["self_kpi"]["net_sales_cents"] == 15000


def test_wo28a_graceful_degradation_when_tables_missing(
    seed, monkeypatch, tmp_path: Path
) -> None:
    t = seed.tenant_id
    cfg = tmp_path / "inst_empty"
    init_instance(cfg)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "empty-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "empty-sec-synthetic-32bytes-test-key")

    client = TestClient(create_app(config_dir=cfg, local_identity=(t, "boss-1", "boss")))
    hdr = _auth("boss-1", "empty-pass")

    for path in (
        "/api/workbench/overview",
        "/api/workbench/weekly",
        "/api/workbench/operations",
        "/api/workbench/products",
        "/api/workbench/efficiency",
    ):
        r = client.get(path, headers=hdr)
        assert r.status_code == 200
        assert r.json()["availability"]["status"] == "locked"

    assert client.get("/api/workbench/data-ontology", headers=hdr).status_code == 200


def test_wo28b_l2_l3_views_permissions_and_reconcile(
    seed, as_role, monkeypatch, tmp_path: Path
) -> None:
    from shangmao.finance.fee_ledger import gross_profit_two_cents, upsert_fee_entry
    from shangmao.reconcile.business_facts import (
        count_differences,
        evidenced_shipped_base_qty,
        net_shipped_base_qty,
        ordered_base_qty,
        settlement_evidence,
        shipped_base_qty,
    )
    from shangmao.reconcile.metrics import ar_balance_cents, inventory_value_cents

    t, cfg = _seed_cockpit_tenant(seed, tmp_path)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "l23-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "l23-sec-synthetic-32bytes-test-key-0")

    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"l23-{t}",
                data_cutoff_at="2026-10-31T23:59:59+08:00",
                exporter_name="erp-l23",
                source_system="erp-l23",
                tables={
                    "deliveries": [
                        {
                            "doc_no": "D-01",
                            "business_date": "2026-10-06",
                            "warehouse_name": "主仓",
                            "sales_order_doc": "SO-01",
                        }
                    ],
                    "delivery_lines": [
                        {
                            "doc_no": "D-01",
                            "line_no": "1",
                            "sku": "SKU-A",
                            "base_qty": "24",
                        }
                    ],
                    "purchase_orders": [
                        {
                            "doc_no": "PO-01",
                            "business_date": "2026-10-02",
                            "supplier_name": "厂家甲",
                        }
                    ],
                    "purchase_order_lines": [
                        {
                            "doc_no": "PO-01",
                            "line_no": "1",
                            "sku": "SKU-A",
                            "trade_unit": "箱",
                            "trade_qty": "10",
                            "trade_unit_price": "24.00",
                            "base_unit": "瓶",
                            "base_qty": "120",
                        }
                    ],
                    "inventory_snapshots": [
                        {
                            "snapshot_date": "2026-10-31",
                            "warehouse_name": "主仓",
                            "sku": "SKU-A",
                            "on_hand": "96",
                            "available": "96",
                        }
                    ],
                    "inventory_moves": [
                        {
                            "doc_no": "MV-01",
                            "line_no": "1",
                            "business_date": "2026-10-01",
                            "source_doc_no": "OPEN-1",
                            "move_kind": "opening",
                            "sku": "SKU-A",
                            "to_warehouse": "主仓",
                            "base_qty": "100",
                        }
                    ],
                    "stock_counts": [
                        {
                            "doc_no": "SC-01",
                            "business_date": "2026-10-31",
                            "warehouse_name": "主仓",
                        }
                    ],
                    "stock_count_lines": [
                        {
                            "doc_no": "SC-01",
                            "line_no": "1",
                            "business_date": "2026-10-31",
                            "sku": "SKU-A",
                            "counted_qty": "99",
                        }
                    ],
                    "ar_snapshots": [
                        {
                            "snapshot_date": "2026-10-31",
                            "snapshot_scope": "full",
                            "customer_name": "东线门店甲",
                            "balance": "100.00",
                        }
                    ],
                    "settlements": [
                        {
                            "doc_no": "ST-01",
                            "business_date": "2026-10-25",
                            "counterparty": "平台渠道A",
                        }
                    ],
                    "settlement_lines": [
                        {
                            "doc_no": "ST-01",
                            "line_no": "1",
                            "business_date": "2026-10-25",
                            "source_doc_no": "D-01",
                            "amount": "100.00",
                        }
                    ],
                    "fee_items": [
                        {
                            "doc_no": "FEE-01",
                            "line_no": "1",
                            "business_date": "2026-10-25",
                            "charge_type": "服务费",
                            "amount": "8.00",
                            "settlement_doc_no": "ST-01",
                        }
                    ],
                },
            ),
        )
        upsert_fee_entry(
            s,
            t,
            "2026-10",
            "厂家甲",
            "月度返利",
            confirmed_comp_cents=1500,
            advanced_cents=200,
            cost_offset_cents=300,
            evidence_status="complete",
        )

    fin_client = TestClient(create_app(config_dir=cfg, local_identity=(t, "fin-1", "finance")))
    fh = _auth("fin-1", "l23-pass")
    fin = fin_client.get("/api/workbench/finance", headers=fh).json()
    proc = fin_client.get("/api/workbench/procurement", headers=fh).json()
    ful = fin_client.get("/api/workbench/fulfillment", headers=fh).json()
    exp = fin_client.get("/api/workbench/expenses-roi", headers=fh).json()

    with as_role(t, "fin-1", "finance") as s:
        exp_gp1, _, _ = gross_profit_one_cents(s, t, "2026-10-01", "2026-11-01")
        exp_gp2, exp_offset = gross_profit_two_cents(s, t, "2026-10", exp_gp1)
        exp_ar, _ = ar_balance_cents(s, t, "2026-10-31")
        exp_inv, _ = inventory_value_cents(s, t)
        exp_ord = float(ordered_base_qty(s, "SKU-A", period=("2026-10-01", "2026-11-01")) or 0)
        exp_ev_shp = float(
            evidenced_shipped_base_qty(s, "SKU-A", period=("2026-10-01", "2026-11-01")) or 0
        )
        exp_shp = shipped_base_qty(s, "SKU-A", period=("2026-10-01", "2026-11-01"))
        exp_net = net_shipped_base_qty(s, "SKU-A", period=("2026-10-01", "2026-11-01"))
        exp_cd = count_differences(s, "SKU-A")
        exp_st = settlement_evidence(s, "ST-01")

    assert fin["data"]["kpi"]["gross_profit_one_cents"] == exp_gp1
    assert fin["data"]["kpi"]["gross_profit_two_cents"] == exp_gp2
    assert fin["data"]["kpi"]["cost_offset_cents"] == exp_offset == 300
    assert fin["data"]["kpi"]["ar_balance_cents"] == exp_ar == 10000
    assert proc["data"]["kpi"]["inventory_value_cents"] == exp_inv == 19200
    assert proc["data"]["stock_items"][0]["expiry_status"] == "待核（缺效期依据）"

    # SO-02 缺出库凭据 & D-01 缺 signed_base_qty -> 已证实发 24，全量实发/签收/净发均为 None（待核）
    ful_sku = fin_client.get("/api/workbench/fulfillment?sku=SKU-A", headers=fh).json()
    assert ful_sku["data"]["kpi"]["ordered_base_qty"] == exp_ord == 36.0
    assert ful_sku["data"]["kpi"]["evidenced_shipped_base_qty"] == exp_ev_shp == 24.0
    assert exp_shp is None
    assert ful_sku["data"]["kpi"]["shipped_base_qty"] is None
    assert ful_sku["data"]["kpi"]["signed_base_qty"] is None
    assert exp_net is None
    assert ful_sku["data"]["kpi"]["net_shipped_base_qty"] is None
    assert [u["doc_no"] for u in ful_sku["data"]["uncovered_orders"]] == ["SO-02"]
    assert ful["data"]["count_differences"][0]["difference"] == float(exp_cd[0]["difference"])

    # 缺银行回单时，到账状态标「到账待核」且 bank_cents=None，未分配费用单列
    assert exp["availability"]["status"] == "partial"
    assert "std_bank_receipts" in exp["availability"]["missing_tables"]
    assert exp["data"]["kpi"]["unallocated_fee_cents"] == 800
    assert exp["data"]["settlements"][0]["settled_cents"] == exp_st[0]["settled"]
    assert exp["data"]["settlements"][0]["bank_cents"] is None
    assert exp["data"]["settlements"][0]["bank_status"] == "到账待核"

    # 权限渗透：ops 对 finance / expenses-roi 返回 403；procurement 剥离估值与进价
    ops_client = TestClient(create_app(config_dir=cfg, local_identity=(t, "ops-1", "ops")))
    oh = _auth("ops-1", "l23-pass")
    assert ops_client.get("/api/workbench/finance", headers=oh).status_code == 403
    assert ops_client.get("/api/workbench/expenses-roi", headers=oh).status_code == 403
    assert ops_client.get("/api/workbench/fulfillment", headers=oh).status_code == 200
    ops_proc = ops_client.get("/api/workbench/procurement", headers=oh).json()
    assert ops_proc["data"]["kpi"]["cost_visible"] is False
    assert "inventory_value_cents" not in ops_proc["data"]["kpi"]
    assert "amount_cents" not in ops_proc["data"]["purchase_orders"][0]

    # sales 对 4 个 L2/L3 接口全部返回 403
    sales_client = TestClient(create_app(config_dir=cfg, local_identity=(t, "rep-a", "sales")))
    sh = _auth("rep-a", "l23-pass")
    for blocked in ("finance", "procurement", "fulfillment", "expenses-roi"):
        assert sales_client.get(f"/api/workbench/{blocked}", headers=sh).status_code == 403


def test_wo28d_operations_over_100_terminals_no_truncation_bias(
    seed, monkeypatch, tmp_path: Path
) -> None:
    """超过 100 家终端时，开单率与单品依赖占比必须基于全量门店计算，不受散点 LIMIT 100 截断影响。"""
    t = seed.tenant_id
    cfg = tmp_path / "inst_scale"
    init_instance(cfg)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "scale-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "scale-sec-synthetic-32bytes-test-key")

    customers = [
        {"external_code": f"S{i:03d}", "name": f"门店-{i:03d}", "customer_role": "terminal"}
        for i in range(1, 121)
    ]
    orders = []
    lines = []
    for i in range(1, 116):  # 115 家有单，5 家从未下单
        doc = f"SO-{i:03d}"
        orders.append(
            {"doc_no": doc, "business_date": "2026-10-10", "customer_name": f"门店-{i:03d}"}
        )
        lines.append(
            {
                "doc_no": doc,
                "line_no": "1",
                "sku": "SKU-1",
                "trade_unit": "箱",
                "trade_qty": "1",
                "trade_unit_price": "10.00",
                "base_unit": "瓶",
                "base_qty": "12",
            }
        )
        if i <= 10:  # 前 10 家买 2 个 SKU，其余 105 家只买 1 个 SKU
            lines.append(
                {
                    "doc_no": doc,
                    "line_no": "2",
                    "sku": "SKU-2",
                    "trade_unit": "箱",
                    "trade_qty": "1",
                    "trade_unit_price": "10.00",
                    "base_unit": "瓶",
                    "base_qty": "12",
                }
            )

    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"scale-{t}",
                data_cutoff_at="2026-10-31T23:59:59+08:00",
                exporter_name="erp-scale",
                source_system="erp-scale",
                tables={
                    "customers": customers,
                    "products": [
                        {"sku": "SKU-1", "name": "品1", "base_category": "饮品"},
                        {"sku": "SKU-2", "name": "品2", "base_category": "饮品"},
                    ],
                    "sales_orders": orders,
                    "sales_order_lines": lines,
                },
            ),
        )

    client = TestClient(create_app(config_dir=cfg, local_identity=(t, "boss-1", "boss")))
    op = client.get("/api/workbench/operations", headers=_auth("boss-1", "scale-pass")).json()
    kpi = op["data"]["kpi"]
    assert kpi["total_terminals"] == 120
    assert kpi["ordered_terminal_count"] == 115
    assert kpi["terminal_order_rate_pct"] == 95.83
    assert kpi["single_sku_store_ratio_pct"] == 91.3
    assert len(op["data"]["store_quadrant"]["items"]) == 100
    assert op["data"]["store_quadrant"]["total_ordered_stores"] == 115
    assert op["data"]["store_quadrant"]["truncated"] is True


def test_wo28e_caliber_gating_waterfall_and_l23_panels(
    seed, as_role, monkeypatch, tmp_path: Path
) -> None:
    """WO-28E: 瀑布桥实算、筛选下 GP2/费销比门禁、台账过滤、缺项面板及 422/400 校验。"""
    from shangmao.finance.fee_ledger import upsert_fee_entry

    t, cfg = _seed_cockpit_tenant(seed, tmp_path)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "e-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "e-sec-synthetic-32bytes-test-key-012")

    with seed.session() as s, s.begin():
        # 导入 10 月费用 + 9 月与 10 月台账（验证 10 月查询绝不混入 9 月台账）
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"wo28e-fee-{t}",
                data_cutoff_at="2026-10-31T23:59:59+08:00",
                exporter_name="erp-ck",
                source_system="erp-ck",
                tables={
                    "inventory_moves": [
                        {
                            "doc_no": "MV-E1",
                            "line_no": "1",
                            "business_date": "2026-10-01",
                            "source_doc_no": "OPEN-E1",
                            "move_kind": "opening",
                            "sku": "SKU-A",
                            "to_warehouse": "主仓",
                            "base_qty": "100",
                        }
                    ],
                    "fee_items": [
                        {
                            "doc_no": "FEE-10",
                            "line_no": "1",
                            "business_date": "2026-10-15",
                            "charge_type": "促销陈列费",
                            "amount": "12.00",
                            "sku": "SKU-A",
                        }
                    ],
                },
            ),
        )
        upsert_fee_entry(
            s,
            t,
            "2026-09",
            "厂家甲",
            "上月旧返利",
            confirmed_comp_cents=99900,
            advanced_cents=0,
            cost_offset_cents=0,
            evidence_status="complete",
        )
        upsert_fee_entry(
            s,
            t,
            "2026-10",
            "厂家甲",
            "本月返利",
            confirmed_comp_cents=1500,
            advanced_cents=200,
            evidence_status="complete",
        )
        upsert_fee_entry(
            s,
            t,
            "2026-10",
            "厂家甲",
            "本月进货返利冲减",
            cost_offset_cents=300,
            evidence_status="complete",
        )

    boss = TestClient(create_app(config_dir=cfg, local_identity=(t, "boss-1", "boss")))
    bh = _auth("boss-1", "e-pass")

    # 1. Finance 损益瀑布桥（含退货 RT-01=2000 且含缺成本行 6000 时严格自洽，累计连续无断崖）
    fin = boss.get("/api/workbench/finance", headers=bh).json()
    wf_rows = fin["data"]["waterfall"]
    running = wf_rows[0]["value"]
    for idx, row in enumerate(wf_rows[1:], start=1):
        if row.get("total"):
            assert row["value"] == running, f"waterfall discontinuity at #{idx} {row['label']}"
        else:
            running += row["value"]
    wf = {row["label"]: row["value"] for row in wf_rows}
    assert wf["毛销售额"] == 21000
    assert wf["销退扣减"] == -2000
    assert wf["净销售额"] == 19000
    assert "销退不计GP1口径调回" not in wf
    assert wf["缺成本销售收入剔除"] == -4000
    assert wf["已核成本销售收入"] == 15000
    assert wf["已核销售成本"] == -(15000 - fin["data"]["kpi"]["gross_profit_one_cents"])
    assert wf["毛利一(已核)"] == fin["data"]["kpi"]["gross_profit_one_cents"]
    assert wf["净额毛利二"] == fin["data"]["kpi"]["gross_profit_two_cents"]
    assert fin["data"]["kpi"]["gp2_applicable"] is True
    assert len(fin["data"]["fee_mix"]) == 1

    # 多月整月跨期时，总览与财务的 GP2 必须走同一多月台账口径
    ov_multi = boss.get(
        "/api/workbench/overview?period_start=2026-09-01&period_end=2026-11-01", headers=bh
    ).json()
    fin_multi = boss.get(
        "/api/workbench/finance?period_start=2026-09-01&period_end=2026-11-01", headers=bh
    ).json()
    assert (
        ov_multi["data"]["kpi"]["gross_profit_two_cents"]
        == fin_multi["data"]["kpi"]["gross_profit_two_cents"]
        == fin_multi["data"]["kpi"]["gross_profit_one_cents"] + 99900 + 1500 - 200
    )

    # N1 非整月期间（preset=7d 或月中起算）禁止将整月返利台账混入毛利二
    ov_7d = boss.get("/api/workbench/overview?preset=7d", headers=bh).json()
    assert ov_7d["data"]["kpi"]["gp2_applicable"] is False
    assert "gross_profit_two_cents" not in ov_7d["data"]["kpi"]
    fin_7d = boss.get("/api/workbench/finance?preset=7d", headers=bh).json()
    assert fin_7d["data"]["kpi"]["gp2_applicable"] is False
    assert fin_7d["data"]["kpi"]["gross_profit_two_cents"] is None
    fin_mid = boss.get(
        "/api/workbench/finance?period_start=2026-10-15&period_end=2026-11-01", headers=bh
    ).json()
    assert fin_mid["data"]["kpi"]["gp2_applicable"] is False
    assert fin_mid["data"]["kpi"]["gross_profit_two_cents"] is None

    # 2. 按 SKU 或线路节点筛选时，禁止将全盘公司级台账混入 GP2 与全盘费用率
    fin_sku = boss.get("/api/workbench/finance?sku=SKU-A", headers=bh).json()
    assert fin_sku["data"]["kpi"]["gp2_applicable"] is False
    assert fin_sku["data"]["kpi"]["gross_profit_two_cents"] is None
    assert fin_sku["data"]["kpi"]["confirmed_comp_cents"] is None

    ov_node = boss.get("/api/workbench/overview?dim_key=route&dim_node=R-E", headers=bh).json()
    assert ov_node["data"]["kpi"]["gp2_applicable"] is False
    assert "gross_profit_two_cents" not in ov_node["data"]["kpi"]

    # 3. Expenses-ROI: 仅返回 2026-10 台账，且 sku_roi 含 net_sales_cents / fee_rate_pct，补充日序
    exp = boss.get("/api/workbench/expenses-roi", headers=bh).json()
    assert len(exp["data"]["ledger_entries"]) == 2
    assert all(e["period"] == "2026-10" for e in exp["data"]["ledger_entries"])
    assert exp["data"]["kpi"]["confirmed_comp_cents"] == 1500
    assert exp["data"]["kpi"]["fee_rate_applicable"] is True
    assert len(exp["data"]["daily_fee_series"]) == 1
    sku_a_roi = next(x for x in exp["data"]["sku_roi"] if x["sku"] == "SKU-A")
    assert sku_a_roi["fee_cents"] == 1200
    assert sku_a_roi["net_sales_cents"] > 0
    assert sku_a_roi["fee_rate_pct"] is not None

    assert exp["data"]["kpi"]["fee_total_scope"] == "company"
    exp_sku = boss.get("/api/workbench/expenses-roi?sku=SKU-A", headers=bh).json()
    assert exp_sku["data"]["kpi"]["fee_total_scope"] == "company"
    assert exp_sku["data"]["kpi"]["fee_rate_applicable"] is False
    assert exp_sku["data"]["kpi"]["fee_rate_pct"] is None
    assert [x["sku"] for x in exp_sku["data"]["sku_roi"]] == ["SKU-A"]

    exp_node = boss.get(
        "/api/workbench/expenses-roi?dim_key=route&dim_node=R-E", headers=bh
    ).json()
    assert exp_node["data"]["sku_roi"]
    assert all(x["net_sales_cents"] is None for x in exp_node["data"]["sku_roi"])
    assert all(x["fee_rate_pct"] is None for x in exp_node["data"]["sku_roi"])
    assert exp_node["data"]["sku_roi_scope_note"]

    # 4. Operations 日热力图 / Products 后端四象限+线路热力图 / Fulfillment 退货率排行
    op = boss.get("/api/workbench/operations", headers=bh).json()
    assert op["data"]["daily_heatmap"]["cols"]
    assert op["data"]["daily_heatmap"]["rows"]

    pr = boss.get("/api/workbench/products", headers=bh).json()
    assert "product_quadrant" in pr["data"]
    assert len(pr["data"]["product_quadrant"]["items"]) == 2
    assert pr["data"]["heatmap_mode"] == "dimension"

    ful = boss.get("/api/workbench/fulfillment", headers=bh).json()
    assert ful["data"]["return_rate_ranking"]
    assert ful["data"]["return_rate_ranking"][0]["return_rate_pct"] > 0

    # 5. M5 日期输入校验 (422)
    assert (
        boss.get(
            "/api/workbench/overview?period_start=bad&period_end=2026-11-01",
            headers=bh,
        ).status_code
        == 422
    )
    assert (
        boss.get(
            "/api/workbench/overview?period_start=2026-11-01&period_end=2026-10-01",
            headers=bh,
        ).status_code
        == 422
    )
    assert (
        boss.get(
            "/api/workbench/overview?period_start=2026-10-01",
            headers=bh,
        ).status_code
        == 422
    )
    assert (
        boss.get(
            "/api/workbench/overview?period_start=2026-10-01&period_end=2026-11-01"
            "&as_of_date=2026-09-15",
            headers=bh,
        ).status_code
        == 422
    )
    assert (
        boss.get(
            "/api/workbench/overview?period_start=2026-10-01&period_end=2026-11-01"
            "&as_of_date=2026-11-01",
            headers=bh,
        ).status_code
        == 422
    )
    # L4 归因未认证请求优先返回鉴权拒绝(403) 而非先于鉴权返回 422
    assert (
        boss.get(
            "/api/workbench/attribution?current_start=2026-11-01&current_end=2026-10-01",
        ).status_code
        == 403
    )
    assert (
        boss.get(
            "/api/workbench/attribution?current_start=2026-11-01&current_end=2026-10-01",
            headers=bh,
        ).status_code
        == 422
    )

    # 6. M6 模板目录写保护 (400)
    from shangmao.config import template_dir

    tpl_client = TestClient(
        create_app(config_dir=template_dir(), local_identity=(t, "boss-1", "boss"))
    )
    assert (
        tpl_client.post(
            "/api/workbench/ontology/replay-quarantine",
            headers={**bh, "X-SMB-CSRF": "1"},
            json={},
        ).status_code
        == 400
    )
    assert (
        tpl_client.post(
            "/api/workbench/ontology/confirm-rule",
            headers={**bh, "X-SMB-CSRF": "1"},
            json={
                "rule_id": "R-BAD",
                "rule_spec": {
                    "link_type": "order_to_delivery",
                    "matcher_kind": "doc_prefix",
                    "prefix": "CK",
                },
                "evidence": "test",
            },
        ).status_code
        == 400
    )
    assert (
        tpl_client.post(
            "/api/workbench/ontology/revoke-rule",
            headers={**bh, "X-SMB-CSRF": "1"},
            json={"rule_id": "R-BAD", "rule_version": 1, "reason": "test"},
        ).status_code
        == 400
    )
    tpl_sub_client = TestClient(
        create_app(config_dir=template_dir() / "ontology", local_identity=(t, "boss-1", "boss"))
    )
    assert (
        tpl_sub_client.post(
            "/api/workbench/ontology/replay-quarantine",
            headers={**bh, "X-SMB-CSRF": "1"},
            json={},
        ).status_code
        == 400
    )


def test_wo28e_efficiency_open_rate_cap_and_partial_week_daily_avg(
    seed, monkeypatch, tmp_path: Path
) -> None:
    """WO-28E: 未分配终端/二批商不得推高团队开单率>100%，且残周连续下滑按日均比较不误报。"""
    t = seed.tenant_id
    cfg = tmp_path / "inst_m39"
    init_instance(cfg)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "m39-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "m39-sec-synthetic-32bytes-test-key-0")

    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"m39-{t}",
                data_cutoff_at="2026-10-21T23:59:59+08:00",
                exporter_name="erp-m39",
                source_system="erp-m39",
                tables={
                    "customers": [
                        {"external_code": "T1", "name": "已归属门店", "customer_role": "terminal"},
                        {"external_code": "T2", "name": "未归属门店", "customer_role": "terminal"},
                        {
                            "external_code": "D1",
                            "name": "二批客户",
                            "customer_role": "sub_distributor",
                        },
                    ],
                    "products": [
                        {"sku": "SKU-1", "name": "主品1", "base_category": "饮品"},
                    ],
                    # 2026-W42 (10-12..10-18, 7天): 共 700 元 -> 日均 100 元
                    # 2026-W43 (10-19..10-21, 3天残周): 共 450 元 -> 日均 150 元（高于上周日均！）
                    "sales_orders": [
                        {
                            "doc_no": "SO-W1",
                            "business_date": "2026-10-14",
                            "customer_name": "已归属门店",
                        },
                        {
                            "doc_no": "SO-W1U",
                            "business_date": "2026-10-15",
                            "customer_name": "未归属门店",
                        },
                        {
                            "doc_no": "SO-W2",
                            "business_date": "2026-10-20",
                            "customer_name": "已归属门店",
                        },
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "SO-W1",
                            "line_no": "1",
                            "sku": "SKU-1",
                            "trade_unit": "箱",
                            "trade_qty": "7",
                            "trade_unit_price": "100.00",
                            "base_unit": "瓶",
                            "base_qty": "70",
                        },
                        {
                            "doc_no": "SO-W1U",
                            "line_no": "1",
                            "sku": "SKU-1",
                            "trade_unit": "箱",
                            "trade_qty": "1",
                            "trade_unit_price": "50.00",
                            "base_unit": "瓶",
                            "base_qty": "10",
                        },
                        {
                            "doc_no": "SO-W2",
                            "line_no": "1",
                            "sku": "SKU-1",
                            "trade_unit": "箱",
                            "trade_qty": "4.5",
                            "trade_unit_price": "100.00",
                            "base_unit": "瓶",
                            "base_qty": "45",
                        },
                    ],
                },
            ),
        )
        t1_id = int(
            s.scalar(
                text(
                    "SELECT customer_id FROM std_customers"
                    " WHERE tenant_id = :t AND external_code = 'T1'"
                ),
                {"t": t},
            )
        )
        s.execute(
            text(
                'WITH _ins AS (INSERT INTO sync_batches (tenant_id, data_cutoff_at, '
                "exporter_name, batch_hash) SELECT CAST(:t AS text), now(), 'test-fixture', "
                "'test-assign-' || CAST(:t AS text) WHERE NOT EXISTS (SELECT 1 FROM "
                'sync_batches WHERE tenant_id = CAST(:t AS text)) ON CONFLICT (tenant_id, '
                'batch_hash) DO NOTHING RETURNING batch_id), _b AS (SELECT batch_id FROM _ins '
                'UNION ALL SELECT batch_id FROM sync_batches WHERE tenant_id = CAST(:t AS '
                'text)) INSERT INTO std_assignments (tenant_id, customer_id, rep_user_id, '
                "valid_from, assignment_source, import_batch_id) VALUES (:t, :cid, 'rep-1', "
                "'2026-01-01', 'erp_master', (SELECT batch_id FROM _b LIMIT 1))"
            ),
            {"t": t, "cid": t1_id},
        )

    boss = TestClient(create_app(config_dir=cfg, local_identity=(t, "boss-1", "boss")))
    bh = _auth("boss-1", "m39-pass")

    # 1. T2 未归属也下单，但 team_terminal_open_rate_pct 绝不超过 100%
    ef = boss.get(
        "/api/workbench/efficiency?period_start=2026-10-12&period_end=2026-10-22", headers=bh
    ).json()
    assert ef["data"]["team_kpi"]["team_terminal_open_rate_pct"] == 100.0
    assert ef["data"]["team_kpi"]["avg_terminals_per_rep"] == 1.0
    # W43 残周日均 150 元 > W42 全周日均 100 元，不应误报 consecutive_drop_weeks > 0
    assert ef["data"]["weekly_matrix"][0]["consecutive_drop_weeks"] == 0

    wk = boss.get(
        "/api/workbench/weekly?period_start=2026-10-12&period_end=2026-10-22", headers=bh
    ).json()
    assert wk["data"]["weeks"][-1]["is_partial_week"] is True
    assert wk["data"]["dimension_week_matrix"][0]["consecutive_drop_weeks"] == 0
    assert wk["data"]["sku_week_matrix"][0]["consecutive_drop_weeks"] == 0


def test_wo28g_dimension_as_of_event_date_vs_current(
    seed, monkeypatch, tmp_path: Path
) -> None:
    """L5: 验证 dimension_as_of=event_date 与 current 在周度/运营/商品/履约 4 处正确切换。"""
    t = seed.tenant_id
    cfg = tmp_path / "inst_dim_asof"
    init_instance(cfg)
    log = events_log_path(cfg)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "dim-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "dim-sec-synthetic-32bytes-test-key-0")

    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"dim-asof-{t}",
                data_cutoff_at="2026-10-31T23:59:59+08:00",
                exporter_name="erp-dim",
                source_system="erp-dim",
                tables={
                    "customers": [
                        {"external_code": "CM1", "name": "迁线门店", "customer_role": "terminal"},
                    ],
                    "products": [
                        {"sku": "SKU-M1", "name": "品M1", "base_category": "饮品"},
                    ],
                    "warehouses": [
                        {"name": "主仓", "warehouse_type": "main"},
                    ],
                    "sales_orders": [
                        {
                            "doc_no": "SO-M1",
                            "business_date": "2026-10-10",
                            "customer_name": "迁线门店",
                        },
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "SO-M1",
                            "line_no": "1",
                            "sku": "SKU-M1",
                            "trade_unit": "箱",
                            "trade_qty": "2",
                            "trade_unit_price": "100.00",
                            "base_unit": "瓶",
                            "base_qty": "24",
                        },
                    ],
                    "returns": [
                        {
                            "doc_no": "RT-M1",
                            "business_date": "2026-10-10",
                            "customer_name": "迁线门店",
                        },
                    ],
                    "return_lines": [
                        {
                            "doc_no": "RT-M1",
                            "line_no": "1",
                            "sku": "SKU-M1",
                            "trade_unit": "箱",
                            "trade_qty": "1",
                            "trade_unit_price": "20.00",
                            "base_unit": "瓶",
                            "base_qty": "12",
                        },
                    ],
                    "inventory_moves": [
                        {
                            "doc_no": "MV-M1",
                            "line_no": "1",
                            "business_date": "2026-10-01",
                            "source_doc_no": "OPEN-M1",
                            "move_kind": "opening",
                            "sku": "SKU-M1",
                            "to_warehouse": "主仓",
                            "base_qty": "50",
                        },
                    ],
                },
            ),
        )
        record_and_apply(
            s,
            log,
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION",
                actor="boss",
                payload={"dim_key": "route", "name": "业务线路", "target_entity_type": "customer"},
            ),
        )
        for code, name in (("R-E", "城东线"), ("R-W", "城西线")):
            record_and_apply(
                s,
                log,
                OntologyEvent(
                    tenant_id=t,
                    event_type="UPSERT_DIMENSION_NODE",
                    actor="boss",
                    payload={
                        "dim_key": "route",
                        "node_key": dim_node_key("route", code),
                        "code": code,
                        "name": name,
                    },
                ),
            )
        nk, _ = customer_natural_key("erp-dim", "CM1", "迁线门店")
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
                    "node_code": "R-E",
                },
            ),
        )
        record_and_apply(
            s,
            log,
            OntologyEvent(
                tenant_id=t,
                event_type="REASSIGN_DIMENSION",
                actor="boss",
                payload={
                    "entity_type": "customer",
                    "entity_key": nk,
                    "dim_key": "route",
                    "node_code": "R-W",
                    "valid_from": "2026-10-16",
                },
            ),
        )

    boss = TestClient(create_app(config_dir=cfg, local_identity=(t, "boss-1", "boss")))
    bh = _auth("boss-1", "dim-pass")
    q_ev = "period_start=2026-10-01&period_end=2026-11-01&dim_key=route&dimension_as_of=event_date"
    q_cur = "period_start=2026-10-01&period_end=2026-11-01&dim_key=route&dimension_as_of=current"

    # event_date (2026-10-10) -> 全部归属 城东线
    wk_ev = boss.get(f"/api/workbench/weekly?{q_ev}", headers=bh).json()
    op_ev = boss.get(f"/api/workbench/operations?{q_ev}", headers=bh).json()
    pr_ev = boss.get(f"/api/workbench/products?{q_ev}", headers=bh).json()
    ful_ev = boss.get(f"/api/workbench/fulfillment?{q_ev}", headers=bh).json()
    assert [r["name"] for r in wk_ev["data"]["dimension_week_matrix"]] == ["城东线"]
    assert [r["name"] for r in op_ev["data"]["daily_heatmap"]["rows"]] == ["城东线"]
    assert [r["name"] for r in pr_ev["data"]["heatmap_rows"]] == ["城东线"]
    assert [r["name"] for r in ful_ev["data"]["return_rate_ranking"]] == ["城东线"]

    # current (as_of=2026-10-31) -> 全部切换至 城西线
    wk_cur = boss.get(f"/api/workbench/weekly?{q_cur}", headers=bh).json()
    op_cur = boss.get(f"/api/workbench/operations?{q_cur}", headers=bh).json()
    pr_cur = boss.get(f"/api/workbench/products?{q_cur}", headers=bh).json()
    ful_cur = boss.get(f"/api/workbench/fulfillment?{q_cur}", headers=bh).json()
    assert [r["name"] for r in wk_cur["data"]["dimension_week_matrix"]] == ["城西线"]
    assert [r["name"] for r in op_cur["data"]["daily_heatmap"]["rows"]] == ["城西线"]
    assert [r["name"] for r in pr_cur["data"]["heatmap_rows"]] == ["城西线"]
    assert [r["name"] for r in ful_cur["data"]["return_rate_ranking"]] == ["城西线"]
