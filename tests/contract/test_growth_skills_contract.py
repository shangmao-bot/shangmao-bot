"""三大 ERP 原生增长机制诊断技能 + 自优化飞轮 PostgreSQL / RLS / FastAPI / CLI 契约测试。

验证点：
1. 直接复用现有 PostgreSQL FORCE RLS 表（std_customers / v_canonical_customers / std_products /
   std_sales_orders / std_sales_order_lines / std_returns / std_return_lines / std_payments /
   std_ar_snapshots / std_inventory_snapshots / std_warehouses / std_assignments），零新建迁移；
2. 内核只读事务强锁（transaction_read_only=on），非只读事务直接抛 PermissionError；
3. FORCE RLS 岗位隔离与权限边界：
   - sales 仅能查本人管辖门店（跨片区 404/LookupError），返回零敏感键；
   - sales 严禁调用赊销虚假繁荣诊断（403/PermissionError）；
4. FastAPI `/api/v2/diagnosis/{skills,growth,flywheel-demo}`（含 CSRF 与岗位门禁）与
   CLI `smb v2 {growth-skills,diagnose-growth,flywheel-demo}` 全链路跑通。
"""

from __future__ import annotations

import base64
import json
import sys
from datetime import date
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import contains_sensitive_keys
from shangmao.cli import main as cli_main
from shangmao.db.session import rls_session
from shangmao.diagnosis import (
    diagnose_credit_stuffing_from_db,
    diagnose_hidden_churn_from_db,
    diagnose_whitespace_from_db,
    render_report_for_role,
)
from shangmao.eval_v2.fluff_lint import lint_media_fluff
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.llm.verifier import verify_text

pytestmark = pytest.mark.contract

_CSRF = {"X-SMB-CSRF": "1"}


def _basic_auth(user: str, password: str) -> dict[str, str]:
    tok = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {tok}"}


def _seed_growth_tenant(seed: Any) -> dict[str, str]:
    """造齐可卖未卖空白店、同业态标杆店、欠款假流失店、退货假流失店、赊销放量店。"""
    t = str(seed.tenant_id)
    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"growth-{t}",
                data_cutoff_at="2026-11-30T23:59:59+08:00",
                exporter_name="erp-growth-test",
                source_system="erp_demo",
                tables={
                    "customers": [
                        {
                            "external_code": "ST-GAP",
                            "name": "东区空白活跃店",
                            "customer_role": "terminal",
                        },
                        {
                            "external_code": "ST-P1",
                            "name": "东区标杆一店",
                            "customer_role": "terminal",
                        },
                        {
                            "external_code": "ST-P2",
                            "name": "东区标杆二店",
                            "customer_role": "terminal",
                        },
                        {
                            "external_code": "ST-P3",
                            "name": "东区标杆三店",
                            "customer_role": "terminal",
                        },
                        {
                            "external_code": "ST-AR",
                            "name": "西区欠款停购店",
                            "customer_role": "terminal",
                        },
                        {
                            "external_code": "ST-RET",
                            "name": "西区退货停购店",
                            "customer_role": "terminal",
                        },
                        {
                            "external_code": "ST-CR",
                            "name": "北区赊销放量店",
                            "customer_role": "terminal",
                        },
                    ],
                    "assignments": [
                        {
                            "customer_name": "东区空白活跃店",
                            "rep_user_id": "rep-1",
                            "valid_from": "2026-01-01",
                            "assignment_source": "erp_master",
                        },
                        {
                            "customer_name": "西区欠款停购店",
                            "rep_user_id": "rep-1",
                            "valid_from": "2026-01-01",
                            "assignment_source": "erp_master",
                        },
                        {
                            "customer_name": "西区退货停购店",
                            "rep_user_id": "rep-1",
                            "valid_from": "2026-01-01",
                            "assignment_source": "erp_master",
                        },
                        {
                            "customer_name": "东区标杆一店",
                            "rep_user_id": "rep-2",
                            "valid_from": "2026-01-01",
                            "assignment_source": "erp_master",
                        },
                        {
                            "customer_name": "东区标杆二店",
                            "rep_user_id": "rep-2",
                            "valid_from": "2026-01-01",
                            "assignment_source": "erp_master",
                        },
                        {
                            "customer_name": "东区标杆三店",
                            "rep_user_id": "rep-2",
                            "valid_from": "2026-01-01",
                            "assignment_source": "erp_master",
                        },
                        {
                            "customer_name": "北区赊销放量店",
                            "rep_user_id": "rep-2",
                            "valid_from": "2026-01-01",
                            "assignment_source": "erp_master",
                        },
                    ],
                    "products": [
                        {
                            "sku": "SKU-BASE",
                            "name": "基础纯净水 550ml",
                            "base_category": "饮用水",
                            "unit_cost": "1.00",
                        },
                        {
                            "sku": "SKU-CORE",
                            "name": "核心无糖乌龙 500ml",
                            "base_category": "无糖茶饮",
                            "unit_cost": "2.50",
                        },
                    ],
                    "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
                    "sales_orders": [
                        # 1) 可卖未卖窗口 [2026-11-01, 2026-11-30)
                        {
                            "doc_no": "SO-GAP-1",
                            "business_date": "2026-11-05",
                            "customer_name": "东区空白活跃店",
                        },
                        {
                            "doc_no": "SO-GAP-2",
                            "business_date": "2026-11-18",
                            "customer_name": "东区空白活跃店",
                        },
                        {
                            "doc_no": "SO-P1-1",
                            "business_date": "2026-11-06",
                            "customer_name": "东区标杆一店",
                        },
                        {
                            "doc_no": "SO-P2-1",
                            "business_date": "2026-11-07",
                            "customer_name": "东区标杆二店",
                        },
                        {
                            "doc_no": "SO-P3-1",
                            "business_date": "2026-11-08",
                            "customer_name": "东区标杆三店",
                        },
                        # 2) ST-AR 欠款假流失店（每 10 天一单，末单 11-01，截至 11-28 已 27 天）
                        {
                            "doc_no": "SO-AR-1",
                            "business_date": "2026-10-02",
                            "customer_name": "西区欠款停购店",
                        },
                        {
                            "doc_no": "SO-AR-2",
                            "business_date": "2026-10-12",
                            "customer_name": "西区欠款停购店",
                        },
                        {
                            "doc_no": "SO-AR-3",
                            "business_date": "2026-10-22",
                            "customer_name": "西区欠款停购店",
                        },
                        {
                            "doc_no": "SO-AR-4",
                            "business_date": "2026-11-01",
                            "customer_name": "西区欠款停购店",
                        },
                        # 3) ST-RET 退货假流失店（每 10 天一单，末单 11-02，11-05 有退货）
                        {
                            "doc_no": "SO-RET-1",
                            "business_date": "2026-10-03",
                            "customer_name": "西区退货停购店",
                        },
                        {
                            "doc_no": "SO-RET-2",
                            "business_date": "2026-10-13",
                            "customer_name": "西区退货停购店",
                        },
                        {
                            "doc_no": "SO-RET-3",
                            "business_date": "2026-10-23",
                            "customer_name": "西区退货停购店",
                        },
                        {
                            "doc_no": "SO-RET-4",
                            "business_date": "2026-11-02",
                            "customer_name": "西区退货停购店",
                        },
                        # 4) ST-CR 赊销放量店（基期 10 月 1000 元，本期 11 月 2500 元，收款 300 元）
                        {
                            "doc_no": "SO-CR-BASE",
                            "business_date": "2026-10-15",
                            "customer_name": "北区赊销放量店",
                        },
                        {
                            "doc_no": "SO-CR-CUR",
                            "business_date": "2026-11-20",
                            "customer_name": "北区赊销放量店",
                        },
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "SO-GAP-1",
                            "line_no": "1",
                            "sku": "SKU-BASE",
                            "trade_unit": "箱",
                            "trade_qty": "5",
                            "trade_unit_price": "24.00",
                            "base_unit": "瓶",
                            "base_qty": "60",
                            "unit_cost": "1.00",
                        },
                        {
                            "doc_no": "SO-GAP-2",
                            "line_no": "1",
                            "sku": "SKU-BASE",
                            "trade_unit": "箱",
                            "trade_qty": "5",
                            "trade_unit_price": "24.00",
                            "base_unit": "瓶",
                            "base_qty": "60",
                            "unit_cost": "1.00",
                        },
                        {
                            "doc_no": "SO-P1-1",
                            "line_no": "1",
                            "sku": "SKU-CORE",
                            "trade_unit": "箱",
                            "trade_qty": "4",
                            "trade_unit_price": "48.00",
                            "base_unit": "瓶",
                            "base_qty": "48",
                            "unit_cost": "2.50",
                        },
                        {
                            "doc_no": "SO-P2-1",
                            "line_no": "1",
                            "sku": "SKU-CORE",
                            "trade_unit": "箱",
                            "trade_qty": "4",
                            "trade_unit_price": "48.00",
                            "base_unit": "瓶",
                            "base_qty": "48",
                            "unit_cost": "2.50",
                        },
                        {
                            "doc_no": "SO-P3-1",
                            "line_no": "1",
                            "sku": "SKU-CORE",
                            "trade_unit": "箱",
                            "trade_qty": "4",
                            "trade_unit_price": "48.00",
                            "base_unit": "瓶",
                            "base_qty": "48",
                            "unit_cost": "2.50",
                        },
                        *[
                            {
                                "doc_no": doc,
                                "line_no": "1",
                                "sku": "SKU-BASE",
                                "trade_unit": "箱",
                                "trade_qty": "10",
                                "trade_unit_price": "24.00",
                                "base_unit": "瓶",
                                "base_qty": "120",
                                "unit_cost": "1.00",
                            }
                            for doc in (
                                "SO-AR-1",
                                "SO-AR-2",
                                "SO-AR-3",
                                "SO-AR-4",
                                "SO-RET-1",
                                "SO-RET-2",
                                "SO-RET-3",
                                "SO-RET-4",
                            )
                        ],
                        {
                            "doc_no": "SO-CR-BASE",
                            "line_no": "1",
                            "sku": "SKU-CORE",
                            "trade_unit": "箱",
                            "trade_qty": "20",
                            "trade_unit_price": "50.00",
                            "base_unit": "瓶",
                            "base_qty": "240",
                            "unit_cost": "2.50",
                        },
                        {
                            "doc_no": "SO-CR-CUR",
                            "line_no": "1",
                            "sku": "SKU-CORE",
                            "trade_unit": "箱",
                            "trade_qty": "50",
                            "trade_unit_price": "50.00",
                            "base_unit": "瓶",
                            "base_qty": "600",
                            "unit_cost": "2.50",
                        },
                    ],
                    "returns": [
                        {
                            "doc_no": "RET-W-01",
                            "business_date": "2026-11-05",
                            "customer_name": "西区退货停购店",
                        },
                    ],
                    "return_lines": [
                        {
                            "doc_no": "RET-W-01",
                            "line_no": "1",
                            "sku": "SKU-BASE",
                            "trade_unit": "箱",
                            "trade_qty": "2",
                            "trade_unit_price": "24.00",
                            "base_unit": "瓶",
                            "base_qty": "24",
                        },
                    ],
                    "payments": [
                        {
                            "doc_no": "PAY-CR-01",
                            "business_date": "2026-11-25",
                            "customer_name": "北区赊销放量店",
                            "amount": "300.00",
                        },
                    ],
                    "ar_snapshots": [
                        {
                            "snapshot_date": "2026-11-28",
                            "customer_name": "东区空白活跃店",
                            "balance": "100.00",
                        },
                        {
                            "snapshot_date": "2026-11-28",
                            "customer_name": "西区欠款停购店",
                            "balance": "8000.00",
                        },
                        {
                            "snapshot_date": "2026-11-28",
                            "customer_name": "西区退货停购店",
                            "balance": "0.00",
                        },
                        {
                            "snapshot_date": "2026-11-28",
                            "customer_name": "北区赊销放量店",
                            "balance": "2200.00",
                        },
                    ],
                    "inventory_snapshots": [
                        {
                            "snapshot_date": "2026-11-28",
                            "warehouse_name": "主仓",
                            "sku": "SKU-CORE",
                            "on_hand": "500",
                            "allocated": "0",
                            "available": "500",
                        },
                    ],
                },
            ),
        )

        # 有当期售后覆盖证明，才能把该客户退货空集记为 0。
        s.execute(text("""
            INSERT INTO sync_batch_coverage (tenant_id, batch_id, domain, business_date, status)
            SELECT :t, (SELECT MAX(batch_id) FROM sync_batches WHERE tenant_id=:t),
                   'returns', d::date, 'complete'
              FROM generate_series('2026-11-01'::date,'2026-11-30'::date,'1 day') d
        """), {"t": t})
        keys: dict[str, str] = {"tenant": t}
        for code in ("ST-GAP", "ST-P1", "ST-AR", "ST-RET", "ST-CR"):
            ck = str(
                s.execute(
                    text(
                        "SELECT canonical_key FROM v_canonical_customers"
                        " WHERE tenant_id = :t AND external_code = :c"
                    ),
                    {"t": t, "c": code},
                ).scalar_one()
            )
            keys[code] = ck
    return keys


def test_db_growth_skills_readonly_rls_and_verifier_contract(seed: Any, app_engine: Any) -> None:
    keys = _seed_growth_tenant(seed)
    t = keys["tenant"]

    # 1) 非只读事务一律 Fail-Closed 拦截
    with (
        rls_session(t, "boss-1", "boss", engine=app_engine, read_only=False) as rw_sess,
        pytest.raises(PermissionError, match="transaction_read_only=on"),
    ):
        diagnose_whitespace_from_db(
            rw_sess,
            t,
            case_id="RW-BLOCK",
            store_canonical_key=keys["ST-GAP"],
            canonical_sku="SKU-CORE",
            window_start=date(2026, 11, 1),
            window_end=date(2026, 11, 30),
            role="boss",
        )

    # 2) 只读事务下执行三大 ERP 原生增长技能并过 Verifier 2.0
    with rls_session(t, "boss-1", "boss", engine=app_engine, read_only=True) as ro_sess:
        rep_ws = diagnose_whitespace_from_db(
            ro_sess,
            t,
            case_id="DB-WS-1",
            store_canonical_key=keys["ST-GAP"],
            canonical_sku="SKU-CORE",
            window_start=date(2026, 11, 1),
            window_end=date(2026, 11, 30),
            role="boss",
            credit_limit_cents=500_000,
        )
        assert rep_ws.current_judgment.fault_stage == "peer_proven_gap"
        assert rep_ws.priority_action.action_kind == "pitch_portfolio_assortment"
        assert verify_text(rep_ws.render_verified_summary_text(), [rep_ws.to_verifier_facts()]).ok
        assert lint_media_fluff(
            rep_ws.render_verified_summary_text(), tool_facts=rep_ws.to_verifier_facts()
        ).ok

        rep_ar = diagnose_hidden_churn_from_db(
            ro_sess,
            t,
            case_id="DB-CHURN-AR",
            store_canonical_key=keys["ST-AR"],
            as_of_date=date(2026, 11, 28),
            role="boss",
            credit_limit_cents=500_000,
        )
        assert rep_ar.current_judgment.fault_stage == "ar_lock_check"
        assert rep_ar.priority_action.action_kind == "reconcile_ar_and_unlock"
        assert verify_text(rep_ar.render_verified_summary_text(), [rep_ar.to_verifier_facts()]).ok

        rep_ret = diagnose_hidden_churn_from_db(
            ro_sess,
            t,
            case_id="DB-CHURN-RET",
            store_canonical_key=keys["ST-RET"],
            as_of_date=date(2026, 11, 28),
            role="boss",
            credit_limit_cents=500_000,
        )
        assert rep_ret.current_judgment.fault_stage == "return_dispute_check"
        assert rep_ret.priority_action.action_kind == "close_return_dispute"
        assert any(e.record_id == "RET-W-01" for e in rep_ret.case_evidence)
        assert verify_text(rep_ret.render_verified_summary_text(), [rep_ret.to_verifier_facts()]).ok

        rep_cr = diagnose_credit_stuffing_from_db(
            ro_sess,
            t,
            case_id="DB-CS-1",
            store_canonical_key=keys["ST-CR"],
            baseline_start=date(2026, 10, 1),
            baseline_end=date(2026, 11, 1),
            current_start=date(2026, 11, 1),
            current_end=date(2026, 12, 1),
            role="boss",
        )
        assert rep_cr.current_judgment.fault_stage == "cash_collection_match"
        assert rep_cr.priority_action.action_kind == "tighten_credit_and_reconcile"
        assert verify_text(rep_cr.render_verified_summary_text(), [rep_cr.to_verifier_facts()]).ok

    # 3) sales(rep-1) 权限与片区隔离校验
    with rls_session(t, "rep-1", "sales", engine=app_engine, read_only=True) as sales_sess:
        rep_s = diagnose_whitespace_from_db(
            sales_sess,
            t,
            case_id="DB-WS-SALES",
            store_canonical_key=keys["ST-GAP"],
            canonical_sku="SKU-CORE",
            window_start=date(2026, 11, 1),
            window_end=date(2026, 11, 30),
            role="sales",
        )
        assert contains_sensitive_keys(render_report_for_role(rep_s, "sales"), "sales") == []

        with pytest.raises(LookupError):
            diagnose_whitespace_from_db(
                sales_sess,
                t,
                case_id="DB-WS-CROSS",
                store_canonical_key=keys["ST-P1"],
                canonical_sku="SKU-CORE",
                window_start=date(2026, 11, 1),
                window_end=date(2026, 11, 30),
                role="sales",
            )

        with pytest.raises(PermissionError, match="403"):
            diagnose_credit_stuffing_from_db(
                sales_sess,
                t,
                case_id="DB-CS-DENY",
                store_canonical_key=keys["ST-GAP"],
                baseline_start=date(2026, 10, 1),
                baseline_end=date(2026, 11, 1),
                current_start=date(2026, 11, 1),
                current_end=date(2026, 12, 1),
                role="sales",
            )


def test_v2_api_and_cli_for_growth_skills_and_flywheel(
    seed: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "pw-growth")
    keys = _seed_growth_tenant(seed)
    t = keys["tenant"]

    boss_client = TestClient(create_app(local_identity=(t, "boss-1", "boss")))
    sales_client = TestClient(create_app(local_identity=(t, "rep-1", "sales")))
    boss_basic = _basic_auth("boss-1", "pw-growth")
    sales_basic = _basic_auth("rep-1", "pw-growth")
    boss_hdr = {**boss_basic, **_CSRF}
    sales_hdr = {**sales_basic, **_CSRF}

    # 1) GET /api/v2/diagnosis/skills 列出全部 4 个技能
    r_sk = boss_client.get("/api/v2/diagnosis/skills", headers=boss_basic)
    assert r_sk.status_code == 200
    skill_ids = {s["skill_id"] for s in r_sk.json()["skills"]}
    assert {
        "stocked_not_selling",
        "sellable_not_sold_whitespace",
        "apparent_churn_hidden_blocker",
        "credit_fueled_growth_or_stuffing",
    }.issubset(skill_ids)

    # 2) POST /api/v2/diagnosis/growth（CSRF + 三技能 + 岗位隔离）
    ws_req = {
        "skill_id": "sellable_not_sold_whitespace",
        "case_id": "API-WS-1",
        "store_canonical_key": keys["ST-GAP"],
        "canonical_sku": "SKU-CORE",
        "window_start": "2026-11-01",
        "window_end": "2026-11-30",
        "credit_limit_cents": 500_000,
    }
    assert (
        boss_client.post("/api/v2/diagnosis/growth", headers=boss_basic, json=ws_req).status_code
        == 403
    )
    r_ws = boss_client.post("/api/v2/diagnosis/growth", headers=boss_hdr, json=ws_req)
    assert r_ws.status_code == 200, r_ws.text
    assert r_ws.json()["current_judgment"]["fault_stage"] == "peer_proven_gap"

    r_churn = boss_client.post(
        "/api/v2/diagnosis/growth",
        headers=boss_hdr,
        json={
            "skill_id": "apparent_churn_hidden_blocker",
            "case_id": "API-CHURN-AR",
            "store_canonical_key": keys["ST-AR"],
            "as_of_date": "2026-11-28",
            "credit_limit_cents": 500_000,
        },
    )
    assert r_churn.status_code == 200, r_churn.text
    assert r_churn.json()["current_judgment"]["fault_stage"] == "ar_lock_check"

    cs_req = {
        "skill_id": "credit_fueled_growth_or_stuffing",
        "case_id": "API-CS-1",
        "store_canonical_key": keys["ST-CR"],
        "baseline_start": "2026-10-01",
        "baseline_end": "2026-11-01",
        "window_start": "2026-11-01",
        "window_end": "2026-12-01",
    }
    r_cs = boss_client.post("/api/v2/diagnosis/growth", headers=boss_hdr, json=cs_req)
    assert r_cs.status_code == 200, r_cs.text
    assert r_cs.json()["current_judgment"]["fault_stage"] == "cash_collection_match"

    # sales：自己门店 200 无敏感键，跨片区 404，赊销诊断 403
    r_sales_ok = sales_client.post("/api/v2/diagnosis/growth", headers=sales_hdr, json=ws_req)
    assert r_sales_ok.status_code == 200
    assert contains_sensitive_keys(r_sales_ok.json(), "sales") == []

    r_sales_404 = sales_client.post(
        "/api/v2/diagnosis/growth",
        headers=sales_hdr,
        json={**ws_req, "store_canonical_key": keys["ST-P1"]},
    )
    assert r_sales_404.status_code == 404

    r_sales_403 = sales_client.post("/api/v2/diagnosis/growth", headers=sales_hdr, json=cs_req)
    assert r_sales_403.status_code == 403

    # 3) GET /api/v2/diagnosis/flywheel-demo（管理岗 200，业务员 403）
    r_fw = boss_client.get("/api/v2/diagnosis/flywheel-demo", headers=boss_basic)
    assert r_fw.status_code == 200
    assert r_fw.json()["promotion_gate"]["promotion_status"] == "ready_for_human_approval"
    assert (
        sales_client.get("/api/v2/diagnosis/flywheel-demo", headers=sales_basic).status_code == 403
    )

    # 4) CLI 三命令验证
    monkeypatch.setattr(sys, "argv", ["smb", "v2", "growth-skills", "--json"])
    assert cli_main() == 0
    gs_json = json.loads(capsys.readouterr().out)
    assert gs_json["count"] >= 4

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "smb",
            "v2",
            "diagnose-growth",
            "--skill",
            "hidden-churn",
            "--tenant",
            t,
            "--store",
            keys["ST-RET"],
            "--as-of",
            "2026-11-28",
            "--json",
        ],
    )
    assert cli_main() == 0
    dg_json = json.loads(capsys.readouterr().out)
    assert dg_json["current_judgment"]["fault_stage"] == "return_dispute_check"

    monkeypatch.setattr(sys, "argv", ["smb", "v2", "flywheel-demo", "--json"])
    assert cli_main() == 0
    fd_json = json.loads(capsys.readouterr().out)
    assert fd_json["data_authenticity"] == "simulated"
    assert fd_json["is_business_acceptance"] is False
