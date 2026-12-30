"""WO-29 全链路集成验收：连接器(WO-27) → 本体解挂与规则确认 → 十视角驾驶舱(WO-28)。"""

from __future__ import annotations

import base64
import csv
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import text

from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import contains_sensitive_sales_keys
from shangmao.connectors.runner import run_file_import_connector
from shangmao.instance import events_log_path, init_instance
from shangmao.ontology.importer import import_ontology_table

pytestmark = pytest.mark.e2e


def _auth(user: str, password: str) -> dict[str, str]:
    tok = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {tok}"}


def _write_csv(path: Path, headers: list[str], rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(headers)
        writer.writerows(rows)


def _enable_verified(manifest_path: Path, evidence: str) -> None:
    raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    for out in raw["outputs"]:
        if out.get("amount_unit", "none") != "none":
            out["amount_unit_verified"] = True
            out["amount_unit_evidence"] = evidence
    manifest_path.write_text(
        yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )


def test_full_chain_connector_to_cockpit_and_rls(seed, monkeypatch, tmp_path: Path) -> None:
    t = seed.tenant_id
    instance_dir = tmp_path / "instance"
    init_instance(instance_dir)
    log_path = events_log_path(instance_dir)

    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "wo29-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "wo29-link-secret-synthetic-32bytes-t")

    l1_dir = tmp_path / "l1_export"
    _write_csv(
        l1_dir / "customers.csv",
        ["客户编码", "名称", "客户类型"],
        [["001", "青禾便利东店", "terminal"]],
    )
    _write_csv(
        l1_dir / "products.csv",
        ["商品编码", "名称", "品类"],
        [["000088", "合成清茶", "茶饮"]],
    )
    _write_csv(l1_dir / "warehouses.csv", ["名称", "仓库类型"], [["中心主仓", "main"]])
    _write_csv(
        l1_dir / "sales_orders.csv",
        ["单据号", "业务日期", "客户名称", "线路"],
        [["000101", "2026-10-15", "青禾便利东店", "城东线"]],
    )
    _write_csv(
        l1_dir / "sales_order_lines.csv",
        ["单据号", "行号", "商品编码", "交易单位", "交易数量", "成交单价", "基础单位", "基础数量"],
        [
            ["000101", "1", "000088", "瓶", "10", "10.00", "瓶", "10"],
            ["000101", "2", "SRC-NEW-99", "箱", "1", "120.00", "瓶", "12"],
        ],
    )
    _write_csv(
        l1_dir / "inventory_snapshots.csv",
        ["快照日期", "仓库名称", "商品编码", "现存数量"],
        [["2026-10-16", "中心主仓", "000088", "50"]],
    )
    _write_csv(
        l1_dir / "deliveries.csv",
        ["单据号", "业务日期", "仓库名称", "关联订单号"],
        [["000101", "2026-10-15", "中心主仓", "000101"]],
    )
    _write_csv(
        l1_dir / "delivery_lines.csv",
        ["单据号", "行号", "商品编码", "基础数量", "签收数量"],
        [["000101", "1", "000088", "10", "10"]],
    )
    _write_csv(
        l1_dir / "returns.csv",
        ["单据号", "业务日期", "客户名称"],
        [],
    )

    l3_dir = tmp_path / "l3_export"
    _write_csv(
        l3_dir / "settlements.csv",
        ["单据号", "业务日期", "结算方"],
        [["000ST1", "2026-10-20", "合成平台"]],
    )
    _write_csv(
        l3_dir / "settlement_lines.csv",
        ["单据号", "行号", "业务日期", "来源单号", "金额"],
        [["000ST1", "1", "2026-10-20", "CK-000101", "100.00"]],
    )
    _write_csv(
        l3_dir / "fee_items.csv",
        ["单据号", "行号", "业务日期", "费用性质", "金额", "结算单号", "商品编码", "返利凭据号"],
        [["000FEE1", "1", "2026-10-20", "平台服务费", "10.00", "000ST1", "000088", ""]],
    )

    l1_manifest = instance_dir / "connectors" / "generic-l1-erp" / "manifest.yaml"
    l3_manifest = instance_dir / "connectors" / "generic-l3-settlement" / "manifest.yaml"
    _enable_verified(l1_manifest, "全链路合成测试核对为人民币元")
    _enable_verified(l3_manifest, "全链路结算合成测试核对为人民币元")

    with seed.session() as s, s.begin():
        res_l1 = run_file_import_connector(
            l1_manifest,
            source_dir=l1_dir,
            tenant_id=t,
            dry_run=False,
            quarantine_unresolved=True,
            session=s,
        )
        assert res_l1.report.contract_status == "passed_with_quarantine"
        assert res_l1.import_summary is not None
        assert res_l1.import_summary.quarantined_rows == 1

        res_l3 = run_file_import_connector(
            l3_manifest,
            source_dir=l3_dir,
            tenant_id=t,
            dry_run=False,
            quarantine_unresolved=True,
            session=s,
        )
        assert res_l3.report.contract_status == "passed"

        cid = s.scalar(
            text(
                "SELECT customer_id FROM std_customers"
                " WHERE tenant_id=:t AND external_code='001'"
            ),
            {"t": t},
        )
        assert cid is not None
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
            {"t": t, "cid": int(cid)},
        )

    fin_app = create_app(config_dir=instance_dir, local_identity=(t, "fin-1", "finance"))
    fin_client = TestClient(fin_app)
    hdr = _auth("fin-1", "wo29-pass")

    assert fin_client.get("/cockpit", headers=hdr).status_code == 200
    ont = fin_client.get("/api/workbench/data-ontology", headers=hdr).json()
    conn_names = {c["name"] for c in ont["data"]["connectors"]}
    assert {"generic-l1-erp", "generic-l3-settlement", "local-mcp-readonly-demo"} <= conn_names
    assert ont["data"]["kpi"]["registered_connectors_count"] >= 3
    assert ont["data"]["kpi"]["quarantine_pending_rows"] == 1

    # 缺银行回单时严格保留“到账待核”（bank_cents 为 None）
    exp = fin_client.get(
        "/api/workbench/expenses-roi?period_start=2026-10-01&period_end=2026-11-01",
        headers=hdr,
    ).json()
    assert exp["data"]["settlements"][0]["doc_no"] == "000ST1"
    assert exp["data"]["settlements"][0]["bank_cents"] is None

    # 导入箱规与客户线路管理表后，通过驾驶舱轻交互 API 解挂并确认跨源规则
    packs_csv = tmp_path / "packs.csv"
    _write_csv(
        packs_csv,
        ["来源货号", "本地SKU", "交易单位", "基础单位", "箱规换算"],
        [["SRC-NEW-99", "000088", "箱", "瓶", "12"]],
    )
    dims_csv = tmp_path / "routes.csv"
    _write_csv(dims_csv, ["客户编码", "线路"], [["001", "城东线"]])
    with seed.session() as s, s.begin():
        import_ontology_table(
            "packs",
            packs_csv,
            log_path,
            s,
            t,
            actor="fin-1",
            evidence="合成本地箱规",
            source_system="generic-l1-erp",
        )
        import_ontology_table(
            "dimensions", dims_csv, log_path, s, t, actor="fin-1", evidence="合成线路"
        )

    replay = fin_client.post(
        "/api/workbench/ontology/replay-quarantine",
        headers={**hdr, "X-SMB-CSRF": "1"},
        json={},
    )
    assert replay.status_code == 200
    assert replay.json()["resolved_count"] == 1
    assert replay.json()["still_pending_count"] == 0

    disc = fin_client.get("/api/workbench/ontology/discover?focus=links", headers=hdr).json()
    assert disc["rule_candidates"]
    cand = disc["rule_candidates"][0]
    pv = fin_client.post(
        "/api/workbench/ontology/preview-rule",
        headers={**hdr, "X-SMB-CSRF": "1"},
        json={"rule_spec": cand["rule_spec"], "sample_size": 5},
    )
    assert pv.status_code == 200
    assert pv.json()["matched_count"] == 1
    cr = fin_client.post(
        "/api/workbench/ontology/confirm-rule",
        headers={**hdr, "X-SMB-CSRF": "1"},
        json={
            "rule_id": cand["suggested_rule_id"],
            "rule_spec": cand["rule_spec"],
            "evidence": "财务确认CK前缀关联",
        },
    )
    assert cr.status_code == 200
    assert cr.json()["confirmed_count"] == 1

    # 解挂生效后净销售额精确为 10000 + 12000 = 22000 分，且 /d 单次链接有效、二次 410
    ov = fin_client.get(
        "/api/workbench/overview?period_start=2026-10-01&period_end=2026-11-01",
        headers=hdr,
    ).json()
    assert ov["data"]["kpi"]["net_sales_cents"] == 22000

    d_res = fin_client.get(
        "/api/workbench/detail-link?doc_ref=sales_order:000101", headers=hdr
    )
    assert d_res.status_code == 200
    d_url = d_res.json()["detail_url"]
    assert fin_client.get(d_url, headers=hdr).status_code == 200
    assert fin_client.get(d_url, headers=hdr).status_code == 410

    # sales 权限边界：data-ontology / finance 返回 403，overview 零敏感字段
    sales_app = create_app(config_dir=instance_dir, local_identity=(t, "rep-1", "sales"))
    sales_client = TestClient(sales_app)
    sh = _auth("rep-1", "wo29-pass")
    assert sales_client.get("/api/workbench/data-ontology", headers=sh).status_code == 403
    assert sales_client.get("/api/workbench/finance", headers=sh).status_code == 403
    s_ov = sales_client.get(
        "/api/workbench/overview?period_start=2026-10-01&period_end=2026-11-01",
        headers=sh,
    )
    assert s_ov.status_code == 200
    assert contains_sensitive_sales_keys(s_ov.json()) == []
