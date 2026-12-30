"""WO-25 完整第二段端到端测试：导入 -> 规则确认 -> 拆核 -> L2/L3与工作台 -> /d下钻 -> 越权拦截。"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import text

from shangmao.api.app import create_app
from shangmao.finance.fee_ledger import upsert_fee_entry
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.instance import init_instance

os.environ.setdefault("SMB_LINK_SECRET", "stage2-e2e-secret-synthetic-32bytes-")


def _cli(config_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "shangmao.cli", "--config-dir", str(config_dir), *args],
        capture_output=True,
        text=True,
    )


def _auth(user: str, password: str) -> dict[str, str]:
    tok = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {tok}"}


def test_stage2_end_to_end_rules_scenarios_workbench_and_roles(
    seed, monkeypatch, tmp_path: Path
) -> None:
    t = seed.tenant_id
    cfg = tmp_path / "inst"
    init_instance(cfg)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "boss-pass-stage2")
    monkeypatch.setenv("SMB_LINK_SECRET", "stage2-e2e-secret-synthetic-32bytes-")

    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"e2e-s2-{t}",
                data_cutoff_at="2026-10-31T23:59:59+08:00",
                exporter_name="erp-e2e",
                source_system="erp-e2e",
                tables={
                    "customers": [
                        {"external_code": "C1", "name": "东区旗舰店", "customer_role": "terminal"}
                    ],
                    "products": [
                        {
                            "sku": "SKU-TEA",
                            "name": "青禾绿茶",
                            "base_category": "茶饮",
                            "unit_cost": "2.00",
                        }
                    ],
                    "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
                    "sales_orders": [
                        {
                            "doc_no": "SO-10",
                            "business_date": "2026-10-10",
                            "customer_name": "东区旗舰店",
                        }
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "SO-10",
                            "line_no": "1",
                            "sku": "SKU-TEA",
                            "trade_unit": "箱",
                            "trade_qty": "5",
                            "trade_unit_price": "40.00",
                            "base_unit": "瓶",
                            "base_qty": "60",
                        }
                    ],
                    "deliveries": [
                        {
                            "doc_no": "SO-10",
                            "business_date": "2026-10-11",
                            "warehouse_name": "主仓",
                            "sales_order_doc": "SO-10",
                        }
                    ],
                    "delivery_lines": [
                        {
                            "doc_no": "SO-10",
                            "line_no": "1",
                            "sku": "SKU-TEA",
                            "base_qty": "60",
                            "signed_base_qty": "58",
                        }
                    ],
                    "inventory_moves": [
                        {
                            "doc_no": "MV-01",
                            "line_no": "1",
                            "business_date": "2026-10-01",
                            "source_doc_no": "INIT-1",
                            "move_kind": "opening",
                            "sku": "SKU-TEA",
                            "to_warehouse": "主仓",
                            "base_qty": "100",
                        }
                    ],
                    "stock_counts": [
                        {"doc_no": "SC-01", "business_date": "2026-10-15", "warehouse_name": "主仓"}
                    ],
                    "stock_count_lines": [
                        {
                            "doc_no": "SC-01",
                            "line_no": "1",
                            "business_date": "2026-10-15",
                            "sku": "SKU-TEA",
                            "counted_qty": "99",
                        }
                    ],
                    "settlements": [
                        {"doc_no": "ST-1", "business_date": "2026-10-18", "counterparty": "渠道A"},
                        {"doc_no": "ST-2", "business_date": "2026-10-19", "counterparty": "渠道A"},
                    ],
                    "settlement_lines": [
                        {
                            "doc_no": "ST-1",
                            "line_no": "1",
                            "business_date": "2026-10-18",
                            "source_doc_no": "CK-SO-10",
                            "amount": "200.00",
                        }
                    ],
                    "fee_items": [
                        {
                            "doc_no": "FEE-1",
                            "line_no": "1",
                            "business_date": "2026-10-18",
                            "charge_type": "促销费",
                            "amount": "15.00",
                            "settlement_doc_no": "ST-1",
                        }
                    ],
                    "bank_receipts": [
                        {"doc_no": "RCP-1", "business_date": "2026-10-20", "amount": "200.00"}
                    ],
                    "returns": [],
                },
            ),
        )
        cid = s.scalar(
            text(
                "SELECT customer_id FROM std_customers"
                " WHERE tenant_id = :t AND external_code = 'C1'"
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
                "valid_from, assignment_source, import_batch_id) VALUES (:t, :cid, 'rep-a', "
                "'2026-01-01', 'erp_master', (SELECT batch_id FROM _b LIMIT 1))"
            ),
            {"t": t, "cid": cid},
        )
        upsert_fee_entry(
            s,
            t,
            "2026-10",
            "青禾厂家",
            "季度返利",
            confirmed_comp_cents=1200,
            cost_offset_cents=300,
            evidence_status="complete",
        )

    # 1. CLI discover -> preview-rule -> confirm-rule -> confirm 回单与履约 -> lint 0
    dproc = _cli(cfg, "ontology", "discover", "--tenant", t, "--focus", "links", "--json")
    assert dproc.returncode == 0
    ddata = json.loads(dproc.stdout)
    rule_spec = next(
        rc["rule_spec"] for rc in ddata["rule_candidates"] if rc["link_type"] == "SETTLES_DOCUMENT"
    )
    pvproc = _cli(cfg, "ontology", "preview-rule", json.dumps(rule_spec), "--tenant", t, "--json")
    assert pvproc.returncode == 0
    assert json.loads(pvproc.stdout)["matched_count"] == 1
    crproc = _cli(
        cfg,
        "ontology",
        "confirm-rule",
        "r-ck",
        json.dumps(rule_spec),
        "--tenant",
        t,
        "--by",
        "finance",
        "--evidence",
        "财务确认CK前缀规则",
    )
    assert crproc.returncode == 0

    rcp_payload = {
        "receipt_doc_no": "RCP-1",
        "from_receipt_key": "doc:receipt:erp-e2e:RCP-1",
        "target_doc_type": "settlement",
        "target_doc_no": "ST-1",
        "target_doc_key": "doc:settlement:erp-e2e:ST-1",
        "allocated_cents": 20000,
    }
    c_rcp = _cli(
        cfg, "ontology", "confirm", "PAID_BY_RECEIPT", json.dumps(rcp_payload), "--tenant", t
    )
    assert c_rcp.returncode == 0
    assert _cli(cfg, "ontology", "lint", "--tenant", t).returncode == 0

    # 2. 启用 L2/L3 全套 4 个场景模板
    for tid in ("fulfillment_gap", "inventory_audit", "settlement_trace", "brand_margin_ledger"):
        assert _cli(cfg, "ontology", "scenario", "enable", tid, "--tenant", t).returncode == 0

    boss_app = create_app(config_dir=cfg, local_identity=(t, "boss-1", "boss"))
    client = TestClient(boss_app)
    hdr = _auth("boss-1", "boss-pass-stage2")

    # 3. 兼容旧页面 inventory / settlement + 本体覆盖度地图 + 4 个新 L2/L3 预置场景均可渲染
    home_html = client.get("/", headers=hdr).text
    assert "/?page=_ontology" in home_html
    assert "本体覆盖度地图" in home_html
    cov_resp = client.get("/?page=_ontology", headers=hdr)
    assert cov_resp.status_code == 200
    assert "本体覆盖度与数据摘要" in cov_resp.text
    assert "预置经营场景就绪矩阵" in cov_resp.text
    assert "/?page=settlement_trace" in cov_resp.text

    for page in (
        "inventory",
        "settlement",
        "fulfillment_gap",
        "inventory_audit",
        "settlement_trace",
        "brand_margin_ledger",
    ):
        resp = client.get(f"/?page={page}", headers=hdr)
        assert resp.status_code == 200, page

    st_html = client.get("/?page=settlement_trace", headers=hdr).text
    assert "20000" in st_html
    assert "1500" in st_html
    ml_html = client.get("/?page=brand_margin_ledger", headers=hdr).text
    assert "青禾厂家" in ml_html
    assert "已冲减成本=300分" in ml_html

    # 4. /d 签名原单下钻单次使用（200 -> 410）
    links = re.findall(r"/d\?doc=evidence(?:%3A|:)[^'\"]+", st_html)
    assert links
    d_url = links[0].replace("&amp;", "&")
    assert client.get(d_url, headers=hdr).status_code == 200
    assert client.get(d_url, headers=hdr).status_code == 410

    # 5. sales 角色对 L2/L3 场景及 _ontology 覆盖度地图返回 404，但可用本人片区 attribute CLI
    sales_app = create_app(config_dir=cfg, local_identity=(t, "rep-a", "sales"))
    s_client = TestClient(sales_app)
    s_hdr = _auth("rep-a", "boss-pass-stage2")
    assert "/?page=_ontology" not in s_client.get("/", headers=s_hdr).text
    for blocked_page in ("_ontology", "settlement_trace", "brand_margin_ledger", "fulfillment_gap"):
        assert s_client.get(f"/?page={blocked_page}", headers=s_hdr).status_code == 404

    att = _cli(
        cfg,
        "ontology",
        "attribute",
        "--tenant",
        t,
        "--current",
        "2026-10-01:2026-11-01",
        "--baseline",
        "2026-09-01:2026-10-01",
        "--sku",
        "SKU-TEA",
        "--role",
        "sales",
        "--user",
        "rep-a",
        "--json",
    )
    assert att.returncode == 0
    att_json = json.loads(att.stdout)
    assert att_json["conclusion"] == "INSUFFICIENT_EVIDENCE"
    assert att_json["current_cents"] == 20000


def test_wo26_trial_generator_mapping_dir_and_weak_model_cli(seed, tmp_path: Path) -> None:
    from examples.make_ontology_trial import build_trial_package

    t = seed.tenant_id
    trial_dir = build_trial_package(tmp_path / "trial")
    cfg = tmp_path / "inst_wo26"
    init_instance(cfg)

    # 1. mapping check --dir 同步列出实际文件与行数
    mchk = _cli(
        cfg,
        "mapping",
        "check",
        str(trial_dir / "mapping.yaml"),
        "--dir",
        str(trial_dir / "erp_export"),
    )
    assert mchk.returncode == 0
    assert "[有文件: 7行]" in mchk.stdout
    assert "[无文件]" in mchk.stdout
    assert "汇总：声明 23 表 / 目录存在 14 表" in mchk.stdout

    # 2. 挂起模式导入并校验 inspect / discover 逐行挂起样本与 .xlsx|csv 提示
    imp = _cli(
        cfg,
        "import",
        str(trial_dir / "erp_export"),
        "--tenant",
        t,
        "--mapping",
        str(trial_dir / "mapping.yaml"),
        "--quarantine-unresolved",
    )
    assert imp.returncode == 0
    assert '"挂起": 6' in imp.stdout

    insp_txt = _cli(cfg, "ontology", "inspect", "--tenant", t)
    assert insp_txt.returncode == 0
    assert "挂起样本：" in insp_txt.stdout
    assert ".xlsx|csv" in insp_txt.stdout

    insp_json = json.loads(
        _cli(cfg, "ontology", "inspect", "--tenant", t, "--json").stdout
    )
    assert len(insp_json["quarantine_samples"]) == 5

    dq = json.loads(
        _cli(cfg, "ontology", "discover", "--tenant", t, "--focus", "quarantine", "--json").stdout
    )
    assert dq["quarantine_summary"][0]["row_count"] == 6
    assert any(
        r["raw_preview"].get("source_sku") == "SRC-NEW-99"
        for r in dq["quarantine_summary"][0]["rows"]
    )

    # 3. 批导管理表并解挂
    assert (
        _cli(
            cfg,
            "ontology",
            "import",
            "packs",
            str(trial_dir / "mgmt_tables" / "商品箱规.csv"),
            "--tenant",
            t,
        ).returncode
        == 0
    )
    assert (
        _cli(
            cfg,
            "ontology",
            "import",
            "dimensions",
            str(trial_dir / "mgmt_tables" / "客户线路.csv"),
            "--tenant",
            t,
        ).returncode
        == 0
    )
    rep = _cli(cfg, "ontology", "replay-quarantine", "--tenant", t)
    assert rep.returncode == 0
    assert '"resolved": 6' in rep.stdout

    # 4. discover 给出 suggested_rule_id；缺 --evidence 必拒；省去 rule_id 自动沿用建议 ID
    dlinks = json.loads(
        _cli(cfg, "ontology", "discover", "--tenant", t, "--focus", "links", "--json").stdout
    )
    cand = dlinks["rule_candidates"][0]
    assert cand["suggested_rule_id"]
    spec_json = json.dumps(cand["rule_spec"], ensure_ascii=False)

    missing_ev = _cli(cfg, "ontology", "confirm-rule", spec_json, "--tenant", t)
    assert missing_ev.returncode == 2

    ok_cr = _cli(
        cfg,
        "ontology",
        "confirm-rule",
        spec_json,
        "--tenant",
        t,
        "--by",
        "finance",
        "--evidence",
        "财务确认CK前缀规则",
    )
    assert ok_cr.returncode == 0
    cr_payload = json.loads(ok_cr.stdout[ok_cr.stdout.find("{") :])
    assert cr_payload["rule_id"] == cand["suggested_rule_id"]
    assert cr_payload["confirmed_count"] == 2
