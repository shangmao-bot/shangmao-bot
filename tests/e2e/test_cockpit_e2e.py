"""WO-28C 经营驾驶舱全链路端到端测试（10视角 + /d 下钻 + 轻交互规则闭环 + 归因 + Demo隔离）。"""

from __future__ import annotations

import base64
from pathlib import Path

import pytest
from examples.make_ontology_trial import build_trial_package
from fastapi.testclient import TestClient
from sqlalchemy import text

from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import contains_sensitive_sales_keys
from shangmao.ingest.source_reader import load_mapping, read_package
from shangmao.ingest.tabular_importer import import_package
from shangmao.instance import events_log_path, init_instance
from shangmao.knowledge.confirmation import confirm_matter
from shangmao.knowledge.personal_kb import add_record
from shangmao.ontology.attribution import tag_fact_products
from shangmao.ontology.importer import import_ontology_table

pytestmark = pytest.mark.e2e


def _auth(user: str, password: str) -> dict[str, str]:
    tok = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {tok}"}


def test_wo28c_cockpit_full_e2e_trial_flow(
    seed, as_role, monkeypatch, tmp_path: Path
) -> None:
    t = seed.tenant_id
    trial_dir = build_trial_package(tmp_path / "trial")
    cfg = tmp_path / "inst_e2e"
    init_instance(cfg)
    log_path = events_log_path(cfg)

    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "e2e-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "e2e-link-secret-synthetic-32bytes-te")
    monkeypatch.setenv("SMB_DEMO_MODE", "1")

    mapping = load_mapping(trial_dir / "mapping.yaml")
    pkg, _ = read_package(trial_dir / "erp_export", mapping, t, [])

    with seed.session() as s, s.begin():
        # 开启挂起模式导入：含未确认货号 SRC-NEW-99 进挂起区
        imp_res = import_package(s, pkg, quarantine_unresolved=True)
        assert imp_res.quarantined_rows > 0

        # 导入管理表（箱规 + 客户线路）后先保留挂起，待工作台内回放解挂
        import_ontology_table(
            "packs",
            trial_dir / "mgmt_tables" / "商品箱规.csv",
            log_path,
            s,
            t,
            actor="boss-1",
            evidence="试装箱规",
        )
        import_ontology_table(
            "dimensions",
            trial_dir / "mgmt_tables" / "客户线路.csv",
            log_path,
            s,
            t,
            actor="boss-1",
            evidence="试装线路",
        )

        # 配置业务员归属（rep-1 负责 001，rep-2 负责 002）
        cids = {
            row[0]: int(row[1])
            for row in s.execute(
                text("SELECT external_code, customer_id FROM std_customers WHERE tenant_id = :t"),
                {"t": t},
            ).all()
        }
        s.execute(
            text(
                'WITH _ins AS (INSERT INTO sync_batches (tenant_id, data_cutoff_at, '
                "exporter_name, batch_hash) SELECT CAST(:t AS text), now(), 'test-fixture', "
                "'test-assign-' || CAST(:t AS text) WHERE NOT EXISTS (SELECT 1 FROM "
                'sync_batches WHERE tenant_id = CAST(:t AS text)) ON CONFLICT (tenant_id, '
                'batch_hash) DO NOTHING RETURNING batch_id), _b AS (SELECT batch_id FROM _ins '
                'UNION ALL SELECT batch_id FROM sync_batches WHERE tenant_id = CAST(:t AS '
                'text)) INSERT INTO std_assignments (tenant_id, customer_id, rep_user_id, '
                "valid_from, assignment_source, import_batch_id) VALUES (:t, :c1, 'rep-1', "
                "'2026-01-01', 'erp_master', (SELECT batch_id FROM _b LIMIT 1)), (:t, :c2, "
                "'rep-2', '2026-01-01', 'erp_master', (SELECT batch_id FROM _b LIMIT 1))"
            ),
            {"t": t, "c1": cids["001"], "c2": cids["002"]},
        )

    boss_app = create_app(config_dir=cfg, local_identity=(t, "boss-1", "boss"))
    client = TestClient(boss_app)
    hdr = _auth("boss-1", "e2e-pass")

    # 1. 静态壳体与全部离线资源均返回 200
    assert client.get("/cockpit", headers=hdr).status_code == 200
    for asset in ("cockpit.css", "charts.js", "api.js", "app.js"):
        assert client.get(f"/static/cockpit/{asset}").status_code == 200

    # 2. WO-28C 挂起样本查看 -> 工作台内回放解挂
    q_before = client.get("/api/workbench/ontology/quarantine", headers=hdr).json()
    assert q_before["count"] > 0

    rep_resp = client.post(
        "/api/workbench/ontology/replay-quarantine",
        headers={**hdr, "X-SMB-CSRF": "1"},
        json={},
    )
    assert rep_resp.status_code == 200
    assert rep_resp.json()["resolved_count"] == q_before["count"]

    q_after = client.get("/api/workbench/ontology/quarantine", headers=hdr).json()
    assert q_after["count"] == 0

    # 3. WO-28C 轻交互规则闭环：discover -> preview -> confirm -> revoke
    disc = client.get("/api/workbench/ontology/discover?focus=links", headers=hdr).json()
    assert disc["rule_candidates"]
    cand = disc["rule_candidates"][0]

    pv = client.post(
        "/api/workbench/ontology/preview-rule",
        headers={**hdr, "X-SMB-CSRF": "1"},
        json={"rule_spec": cand["rule_spec"], "sample_size": 10},
    )
    assert pv.status_code == 200
    assert pv.json()["matched_count"] > 0

    cr = client.post(
        "/api/workbench/ontology/confirm-rule",
        headers={**hdr, "X-SMB-CSRF": "1"},
        json={
            "rule_id": cand["suggested_rule_id"],
            "rule_spec": cand["rule_spec"],
            "evidence": "工作台确认CK前缀规则",
        },
    )
    assert cr.status_code == 200
    assert cr.json()["confirmed_count"] > 0
    assert "CONFIRM_LINK_RULE" in log_path.read_text(encoding="utf-8")

    # 4. 遍历全部 12 个视角接口（含 WO-58「商圈洞察」），并验证 /d 单次签名下钻 + 重签
    boot = client.get("/api/workbench/bootstrap", headers=hdr).json()
    assert len(boot["tabs"]) == 12
    assert "distill-insights" in {tab["id"] for tab in boot["tabs"]}
    for tab in boot["tabs"]:
        resp = client.get(f"/api/workbench/{tab['id']}", headers=hdr)
        assert resp.status_code == 200, tab["id"]

    exp = client.get("/api/workbench/expenses-roi", headers=hdr).json()
    issuer_url = exp["data"]["settlements"][0]["detail_url"]
    assert "sig=" not in issuer_url
    issued_first = client.get(issuer_url, headers=hdr)
    assert issued_first.status_code == 200
    d_url = issued_first.json()["detail_url"]
    assert "sig=" in d_url
    assert client.get(d_url, headers=hdr).status_code == 200
    assert client.get(d_url, headers=hdr).status_code == 410

    re_link = client.get(
        f"/api/workbench/detail-link?doc_ref=evidence:{exp['data']['settlements'][0]['doc_no']}",
        headers=hdr,
    )
    assert re_link.status_code == 200
    assert client.get(re_link.json()["detail_url"], headers=hdr).status_code == 200

    # 5. 按版本撤销规则
    rv = client.post(
        "/api/workbench/ontology/revoke-rule",
        headers={**hdr, "X-SMB-CSRF": "1"},
        json={
            "rule_id": cr.json()["rule_id"],
            "rule_version": cr.json()["rule_version"],
            "reason": "E2E验证撤销",
        },
    )
    assert rv.status_code == 200
    assert rv.json()["revoked_count"] == cr.json()["confirmed_count"]

    # 6. SKU 波动归因：无事实 -> INSUFFICIENT_EVIDENCE；已核事实后 -> PENDING_DECISION
    att_empty = client.get(
        "/api/workbench/attribution?sku=TEA-01"
        "&current_start=2026-10-01&current_end=2026-11-01"
        "&baseline_start=2026-09-01&baseline_end=2026-10-01",
        headers=hdr,
    ).json()
    assert att_empty["conclusion"] == "INSUFFICIENT_EVIDENCE"

    with as_role(t, "rep-1", "sales") as s_rep:
        rec = add_record(
            s_rep,
            t,
            "rep-1",
            source="wecom_note",
            content="客户反馈TEA-01陈列位调整",
            recorded_at="2026-10-15T10:00:00+08:00",
            idempotency_key=f"e2e-{t}",
        )
        from shangmao.knowledge.confirmation import create_matter

        mid = create_matter(
            s_rep,
            t,
            cids["001"],
            matter_text="客户反馈TEA-01陈列位调整",
            source_record_id=rec.record_id,
            created_by="rep-1",
        )
        fact_id = confirm_matter(s_rep, mid, confirmed_by="rep-1")
    with as_role(t, "boss-1", "boss") as s_boss:
        tag_fact_products(s_boss, t, fact_id, ["TEA-01"])

    # 合成场景的确认日及覆盖时点须落在被检查的月份。
    with seed.session() as s, s.begin():
        s.execute(text(
            "UPDATE kb_customer_matters SET confirmed_at='2026-10-15T10:00:00+08:00'"
            " WHERE tenant_id=:t AND matter_id=:m"
        ), {"t": t, "m": mid})
        s.execute(text(
            "INSERT INTO sync_batch_coverage (tenant_id, batch_id, domain, business_date, status)"
            " SELECT :t, (SELECT MIN(batch_id) FROM sync_batches WHERE tenant_id=:t),"
            " 'sales_lines', d, 'complete'"
            " FROM generate_series(date '2026-09-01', date '2026-10-31', '1 day') d"
            " ON CONFLICT DO NOTHING"
        ), {"t": t})

    att_full = client.get(
        "/api/workbench/attribution?sku=TEA-01"
        "&current_start=2026-10-01&current_end=2026-11-01"
        "&baseline_start=2026-09-01&baseline_end=2026-10-01",
        headers=hdr,
    ).json()
    assert att_full["conclusion"] == "PENDING_DECISION"
    assert len(att_full["verified_facts"]) >= 1

    # 7. Demo 模式禁调写接口；sales 越权查 evidence 及他人片区订单均返回 404
    demo_client = TestClient(create_app(config_dir=cfg))
    assert (
        demo_client.post(
            "/api/workbench/ontology/replay-quarantine?demo=1",
            headers={"X-SMB-CSRF": "1"},
            json={},
        ).status_code
        == 403
    )

    with seed.session() as s:
        other_rep_doc = str(
            s.scalar(
                text(
                    "SELECT o.doc_no FROM std_sales_orders o"
                    " WHERE o.tenant_id = :t"
                    "   AND COALESCE(o.delivery_store_id, o.billing_customer_id) = :c2"
                    " LIMIT 1"
                ),
                {"t": t, "c2": cids["002"]},
            )
        )
    boss_other_link = client.get(
        f"/api/workbench/detail-link?doc_ref=sales_order:{other_rep_doc}", headers=hdr
    ).json()["detail_url"]

    sales_client = TestClient(create_app(config_dir=cfg, local_identity=(t, "rep-1", "sales")))
    sh = _auth("rep-1", "e2e-pass")
    assert (
        sales_client.get(
            f"/api/workbench/detail-link?doc_ref=evidence:{exp['data']['settlements'][0]['doc_no']}",
            headers=sh,
        ).status_code
        == 404
    )
    assert (
        sales_client.get(
            f"/api/workbench/detail-link?doc_ref=sales_order:{other_rep_doc}", headers=sh
        ).status_code
        == 404
    )
    assert sales_client.get(boss_other_link, headers=sh).status_code == 404
    s_att = sales_client.get(
        "/api/workbench/attribution?sku=TEA-01"
        "&current_start=2026-10-01&current_end=2026-11-01"
        "&baseline_start=2026-09-01&baseline_end=2026-10-01",
        headers=sh,
    )
    assert s_att.status_code == 200
    assert contains_sensitive_sales_keys(s_att.json()) == []
