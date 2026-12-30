"""WO-23 端到端验收：仅接入 L1 三表 + 2 份管理表格 -> inspect 点亮 -> 工作台预置场景与原单下钻。"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from shangmao.api.app import create_app
from shangmao.ingest.source_reader import load_mapping, read_package
from shangmao.ingest.tabular_importer import import_package
from shangmao.instance import events_log_path, init_instance
from shangmao.ontology.event_log import OntologyEvent, record_and_apply
from shangmao.ontology.importer import import_ontology_table
from shangmao.ontology.inspect import inspect_ontology
from shangmao.ontology.lint import lint_ontology
from shangmao.ontology.quarantine import replay_quarantine

pytestmark = pytest.mark.e2e


def test_l1_three_tables_onboarding_to_workbench_drilldown(
    seed, as_role, tmp_path: Path, monkeypatch
) -> None:
    t = seed.tenant_id
    inst = tmp_path / "instance"
    init_instance(inst)
    log = events_log_path(inst)

    # 1. 仅准备 L1 三张合成 CSV（客户、商品+仓库+库存快照、销售订单+行）
    src_dir = tmp_path / "erp_export"
    src_dir.mkdir()
    (src_dir / "customers.csv").write_text(
        "客户编码,名称,客户类型\nC001,兴旺便利店,terminal\nC002,顺丰小超,terminal\n",
        encoding="utf-8",
    )
    (src_dir / "products.csv").write_text(
        "商品编码,名称,品类\nTEA-01,青禾无糖茶,茶饮\n", encoding="utf-8"
    )
    (src_dir / "warehouses.csv").write_text("名称,仓库类型\n主仓,main\n", encoding="utf-8")
    (src_dir / "inventory_snapshots.csv").write_text(
        "快照日期,仓库名称,商品编码,账面数量\n2026-11-25,主仓,TEA-01,10\n", encoding="utf-8"
    )
    (src_dir / "sales_orders.csv").write_text(
        "单据号,业务日期,客户名称\nSO-101,2026-11-24,兴旺便利店\nSO-102,2026-11-25,顺丰小超\n",
        encoding="utf-8",
    )
    (src_dir / "sales_order_lines.csv").write_text(
        "单据号,商品编码,交易单位,交易数量,成交单价,基础单位,基础数量\n"
        "SO-101,TEA-01,箱,2,48.00,瓶,24\n"
        "SO-102,TEA-01,箱,3,48.00,瓶,36\n",
        encoding="utf-8",
    )

    mapping = load_mapping(inst / "erp_mapping.yaml")
    pkg, _ = read_package(src_dir, mapping, t, [], source_system="erp-a", defer_catalog_check=True)

    # 2. 两份管理表格（线路表 + 包装表）
    routes_csv = tmp_path / "routes.csv"
    routes_csv.write_text("客户编码,线路\nC001,城东线\nC002,城西线\n", encoding="utf-8")
    packs_csv = tmp_path / "packs.csv"
    packs_csv.write_text(
        "来源货号,本地SKU,交易单位,基础单位,箱规换算\nTEA-01,TEA-01,箱,瓶,12\n",
        encoding="utf-8",
    )

    with seed.session() as s, s.begin():
        imp = import_package(s, pkg, quarantine_unresolved=True)
        assert imp.quarantined_rows == 2
        import_ontology_table(
            "packs",
            packs_csv,
            log,
            s,
            t,
            actor="owner",
            evidence="包装表",
            source_system="erp-a",
        )
        rep_q = replay_quarantine(s, t)
        assert rep_q.resolved_count == 2
        import_ontology_table(
            "dimensions",
            routes_csv,
            log,
            s,
            t,
            actor="owner",
            evidence="线路表",
            source_system="erp-a",
        )
        for tid, title in (("route_weekly", "线路周度经营"), ("silent_stores", "沉默与流失门店")):
            record_and_apply(
                s,
                log,
                OntologyEvent(
                    tenant_id=t,
                    event_type="ENABLE_SCENARIO",
                    actor="owner",
                    payload={"template_id": tid, "title": title, "params": {"dim_key": "route"}},
                ),
            )
        c1 = s.scalar(
            text(
                "SELECT customer_id FROM std_customers WHERE tenant_id = :t AND name = '兴旺便利店'"
            ),
            {"t": t},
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
                "valid_from, assignment_source, import_batch_id) VALUES (:t, :c, 'rep-east', "
                "'2026-01-01', 'erp_master', (SELECT batch_id FROM _b LIMIT 1))"
            ),
            {"t": t, "c": c1},
        )

    # 3. inspect 与 lint 验证（含 CLI 冒烟：sales 拒访，boss --json 正常）
    repo_root = Path(__file__).resolve().parents[2]
    denied_cli = subprocess.run(
        [
            sys.executable,
            "-m",
            "shangmao.cli",
            "--config-dir",
            str(inst),
            "ontology",
            "inspect",
            "--tenant",
            t,
            "--role",
            "sales",
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    assert denied_cli.returncode == 2
    boss_cli = subprocess.run(
        [
            sys.executable,
            "-m",
            "shangmao.cli",
            "--config-dir",
            str(inst),
            "ontology",
            "inspect",
            "--tenant",
            t,
            "--role",
            "boss",
            "--json",
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    assert boss_cli.returncode == 0
    cli_data = json.loads(boss_cli.stdout)
    assert {x["key"]: x["status"] for x in cli_data["scenarios"]}["route_weekly"] == "ready"

    with as_role(t, "boss-1", "boss") as s:
        insp = inspect_ontology(s, t, role="boss")
        sc_status = {x.key: x.status for x in insp.scenarios}
        assert sc_status["route_weekly"] == "ready"
        assert sc_status["brand_distribution"] == "ready"
        assert sc_status["stock_health"] == "ready"
        assert sc_status["fulfillment_gap"] == "locked"
        assert sc_status["settlement_trace"] == "locked"
        lrep = lint_ontology(s, t, role="boss")
        assert lrep.ok

    # 4. 本地工作台访问与 /d 单次签名原单下钻
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "test-pw")
    monkeypatch.setenv("SMB_LINK_SECRET", "test-secret-l1-synthetic-32bytes-tes")

    boss_client = TestClient(create_app(config_dir=inst, local_identity=(t, "boss-1", "boss")))
    boss_auth = ("boss-1", "test-pw")
    resp = boss_client.get("/?page=route_weekly", auth=boss_auth)
    assert resp.status_code == 200
    assert "线路净销售额" in resp.text
    assert "城东线" in resp.text
    assert "城西线" in resp.text
    assert "首次配置溯及历史" in resp.text

    # 筛选城东线（在场景卡片部分精确排除顺丰小超）
    filtered = boss_client.get("/?page=route_weekly&selector=城东线", auth=boss_auth).text
    scenario_section = filtered.split("<caption>终端门店状态与末单下钻</caption>")[1]
    assert "兴旺便利店" in scenario_section
    assert "顺丰小超" not in scenario_section

    # 点击末单号 SO-101 签名链接下钻，第二次点击失效 (410)
    links = re.findall(r"href='(/d\?doc=sales_order%3ASO-101[^']+)'", scenario_section)
    assert len(links) == 1
    d1 = boss_client.get(links[0].replace("&amp;", "&"), auth=boss_auth)
    assert d1.status_code == 200
    assert d1.json()["detail"]["doc_no"] == "SO-101"
    d2 = boss_client.get(links[0].replace("&amp;", "&"), auth=boss_auth)
    assert d2.status_code == 410

    # 业务员角色进入工作台：只能看到城东线的兴旺便利店，整页均看不到城西线顺丰小超
    rep_client = TestClient(create_app(config_dir=inst, local_identity=(t, "rep-east", "sales")))
    rep_html = rep_client.get("/?page=route_weekly", auth=("rep-east", "test-pw")).text
    assert "兴旺便利店" in rep_html
    assert "顺丰小超" not in rep_html
    assert "全局挂起金额仅管理岗可见" in rep_html
