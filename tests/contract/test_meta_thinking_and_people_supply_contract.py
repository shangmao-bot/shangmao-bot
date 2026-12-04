"""阶段 2 契约测试：PostgreSQL FORCE RLS + 只读事务锁 + 人/组织主动控供 + 四层元思考 API & CLI。"""

from __future__ import annotations

import base64
import json
import sys
from datetime import date
from typing import Any

import pytest
from fastapi.testclient import TestClient

from shangmao.api.ai_advisor import reset_advisor_rate_limits
from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import ViewerContext, contains_sensitive_sales_keys
from shangmao.cli import main as cli_main
from shangmao.db.session import rls_session
from shangmao.diagnosis import (
    diagnose_people_supply_from_db,
    evaluate_erp_noise_filter,
    run_meta_thinking_diagnosis_from_db,
)
from shangmao.eval_v2.fluff_lint import lint_media_fluff
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.llm.verifier import verify_text
from shangmao.mcp_server.tools import ShangmaoMcpToolset

pytestmark = pytest.mark.contract

_CSRF = {"X-SMB-CSRF": "1"}


def _basic_auth(user: str, password: str) -> dict[str, str]:
    tok = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {tok}"}


def _ord(doc_no: str, business_date: str, customer_name: str) -> dict[str, str]:
    return {"doc_no": doc_no, "business_date": business_date, "customer_name": customer_name}


def _line(doc_no: str, qty: str, sku: str = "SKU-TEA", price: str = "40.00") -> dict[str, str]:
    return {
        "doc_no": doc_no,
        "line_no": "1",
        "sku": sku,
        "trade_unit": "箱",
        "trade_qty": qty,
        "trade_unit_price": price,
        "base_unit": "瓶",
        "base_qty": str(int(qty) * 12),
        "unit_cost": "2.00",
    }


def _seed_phase2_tenant(seed: Any) -> dict[str, str]:
    """构造合成测试租户：高应收主动控供店、换人交接断档店、大单排噪店与同业务员活跃对照店。"""
    t = str(seed.tenant_id)
    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"phase2-{t}",
                data_cutoff_at="2026-11-30T23:59:59+08:00",
                exporter_name="erp-phase2-test",
                source_system="erp_demo",
                tables={
                    "customers": [
                        {
                            "external_code": "ST-SUP",
                            "name": "华东高应收停供店",
                            "customer_role": "terminal",
                        },
                        {
                            "external_code": "ST-ACT1",
                            "name": "华东对照活跃一店",
                            "customer_role": "terminal",
                        },
                        {
                            "external_code": "ST-ACT2",
                            "name": "华东对照活跃二店",
                            "customer_role": "terminal",
                        },
                        {
                            "external_code": "ST-HO",
                            "name": "华南换人断档店",
                            "customer_role": "terminal",
                        },
                        {
                            "external_code": "ST-BULK",
                            "name": "华北大单尖峰店",
                            "customer_role": "terminal",
                        },
                    ],
                    "assignments": [
                        # ST-SUP 及两个活跃对照店均稳定归属 rep-active
                        {
                            "customer_name": "华东高应收停供店",
                            "rep_user_id": "rep-active",
                            "valid_from": "2026-01-01",
                            "assignment_source": "erp_master",
                        },
                        {
                            "customer_name": "华东对照活跃一店",
                            "rep_user_id": "rep-active",
                            "valid_from": "2026-01-01",
                            "assignment_source": "erp_master",
                        },
                        {
                            "customer_name": "华东对照活跃二店",
                            "rep_user_id": "rep-active",
                            "valid_from": "2026-01-01",
                            "assignment_source": "erp_master",
                        },
                        # ST-HO：11 月 18 日刚由 rep-old 换为 rep-new
                        {
                            "customer_name": "华南换人断档店",
                            "rep_user_id": "rep-old",
                            "valid_from": "2026-01-01",
                            "valid_to": "2026-11-17",
                            "assignment_source": "erp_master",
                        },
                        {
                            "customer_name": "华南换人断档店",
                            "rep_user_id": "rep-new",
                            "valid_from": "2026-11-18",
                            "assignment_source": "erp_master",
                        },
                        # ST-BULK 归属 rep-bulk
                        {
                            "customer_name": "华北大单尖峰店",
                            "rep_user_id": "rep-bulk",
                            "valid_from": "2026-01-01",
                            "assignment_source": "erp_master",
                        },
                    ],
                    "products": [
                        {
                            "sku": "SKU-TEA",
                            "name": "无糖绿茶 500ml",
                            "base_category": "茶饮",
                            "unit_cost": "2.00",
                        },
                    ],
                    "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
                    "sales_orders": [
                        # ST-SUP：基期 [2026-09-02, 2026-11-01) 有 4 笔，近期 0 笔
                        _ord("SO-SUP-1", "2026-09-10", "华东高应收停供店"),
                        _ord("SO-SUP-2", "2026-09-25", "华东高应收停供店"),
                        _ord("SO-SUP-3", "2026-10-10", "华东高应收停供店"),
                        _ord("SO-SUP-4", "2026-10-25", "华东高应收停供店"),
                        # ST-ACT1 & ST-ACT2：基期与近期均活跃（证明属选择性控供）
                        _ord("SO-A1-B", "2026-10-05", "华东对照活跃一店"),
                        _ord("SO-A1-C", "2026-11-15", "华东对照活跃一店"),
                        _ord("SO-A2-B", "2026-10-08", "华东对照活跃二店"),
                        _ord("SO-A2-C", "2026-11-20", "华东对照活跃二店"),
                        # ST-HO：基期 3 笔，换人后近期 0 笔
                        _ord("SO-HO-1", "2026-09-15", "华南换人断档店"),
                        _ord("SO-HO-2", "2026-10-05", "华南换人断档店"),
                        _ord("SO-HO-3", "2026-10-25", "华南换人断档店"),
                        # ST-BULK：3 笔常态小单 + 1 笔大单尖峰
                        _ord("SO-BK-1", "2026-09-20", "华北大单尖峰店"),
                        _ord("SO-BK-2", "2026-10-05", "华北大单尖峰店"),
                        _ord("SO-BK-3", "2026-10-20", "华北大单尖峰店"),
                        _ord("SO-BK-SPIKE", "2026-11-05", "华北大单尖峰店"),
                    ],
                    "sales_order_lines": [
                        _line("SO-SUP-1", "20"),
                        _line("SO-SUP-2", "20"),
                        _line("SO-SUP-3", "20"),
                        _line("SO-SUP-4", "20"),
                        _line("SO-A1-B", "15"),
                        _line("SO-A1-C", "15"),
                        _line("SO-A2-B", "15"),
                        _line("SO-A2-C", "15"),
                        _line("SO-HO-1", "10"),
                        _line("SO-HO-2", "10"),
                        _line("SO-HO-3", "10"),
                        _line("SO-BK-1", "10"),
                        _line("SO-BK-2", "10"),
                        _line("SO-BK-3", "10"),
                        _line("SO-BK-SPIKE", "60"),
                    ],
                    "ar_snapshots": [
                        # ST-SUP 高应收 9000 元（授信上限 10000 元 -> 90% 高压力区）
                        {
                            "snapshot_date": "2026-11-28",
                            "customer_name": "华东高应收停供店",
                            "balance": "9000.00",
                        },
                        {
                            "snapshot_date": "2026-11-28",
                            "customer_name": "华南换人断档店",
                            "balance": "300.00",
                        },
                    ],
                },
            ),
        )
    return {
        "ST-SUP": "ST-SUP",
        "ST-HO": "ST-HO",
        "ST-BULK": "ST-BULK",
    }


def test_people_supply_and_meta_thinking_db_rls_and_readonly(
    app_engine: Any, seed: Any
) -> None:
    t = str(seed.tenant_id)
    _seed_phase2_tenant(seed)

    # 1) 非只读事务硬拒绝
    with (
        rls_session(t, "boss-1", "boss", engine=app_engine, read_only=False) as rw_s,
        pytest.raises(PermissionError, match="transaction_read_only=on"),
    ):
        diagnose_people_supply_from_db(
            rw_s,
            t,
            case_id="RW-DENY",
            store_canonical_key="ST-SUP",
            as_of_date=date(2026, 11, 30),
            role="boss",
        )

    # 2) sales 岗位直接调用人/组织控供诊断 -> 403 PermissionError
    with (
        rls_session(t, "rep-active", "sales", engine=app_engine, read_only=True) as s_sales,
        pytest.raises(PermissionError, match="403"),
    ):
        diagnose_people_supply_from_db(
            s_sales,
            t,
            case_id="SALES-DENY",
            store_canonical_key="ST-SUP",
            as_of_date=date(2026, 11, 30),
            role="sales",
        )

    # 3) boss 只读事务：高应收选择性主动控供 + 换人交接断档 + 排噪大单尖峰 + Verifier 2.0
    with rls_session(t, "boss-1", "boss", engine=app_engine, read_only=True) as s_boss:
        rep_sup = diagnose_people_supply_from_db(
            s_boss,
            t,
            case_id="DB-SUP-1",
            store_canonical_key="ST-SUP",
            as_of_date=date(2026, 11, 30),
            role="boss",
            credit_limit_cents=1_000_000,
            business_posture="balanced",
        )
        assert rep_sup.current_judgment.fault_stage == "ar_pressure_suppression"
        assert rep_sup.risk_growth_dual_path is not None
        assert rep_sup.risk_growth_dual_path.triggered is True
        v_sup = verify_text(rep_sup.render_verified_summary_text(), [rep_sup.to_verifier_facts()])
        assert v_sup.ok, v_sup.unverified
        assert lint_media_fluff(rep_sup.render_verified_summary_text()).ok

        rep_ho = diagnose_people_supply_from_db(
            s_boss,
            t,
            case_id="DB-HO-1",
            store_canonical_key="ST-HO",
            as_of_date=date(2026, 11, 30),
            role="boss",
        )
        assert rep_ho.current_judgment.fault_stage == "assignment_continuity"
        v_ho = verify_text(rep_ho.render_verified_summary_text(), [rep_ho.to_verifier_facts()])
        assert v_ho.ok, v_ho.unverified

        noise_bulk = evaluate_erp_noise_filter(
            s_boss,
            t,
            store_canonical_key="ST-BULK",
            as_of_date=date(2026, 11, 30),
        )
        assert noise_bulk.noise_detected is True
        assert "one_off_bulk_order_spike" in noise_bulk.noise_tags
        assert noise_bulk.peer_baseline_checked is True
        assert "regional_market_wide_dip" in noise_bulk.noise_tags
        assert any("SO-BK-SPIKE" in ref for ref in noise_bulk.evidence_refs)

        meta_res = run_meta_thinking_diagnosis_from_db(
            s_boss,
            t,
            query="老店超期未下单停购，怀疑业务员高应收主动控供，该保现金还是放货冲量？",
            store_canonical_key="ST-SUP",
            as_of_date=date(2026, 11, 30),
            role="boss",
            credit_limit_cents=1_000_000,
            business_posture="balanced",
        )
        assert meta_res.read_only is True
        assert meta_res.auto_writeback_allowed is False
        assert len(meta_res.executed_reports) >= 2
        assert meta_res.risk_growth_dual_path is not None
        assert meta_res.risk_growth_dual_path.triggered is True
        assert "人" in meta_res.six_dimensions_covered
        assert "财" in meta_res.six_dimensions_covered


def test_phase2_api_and_cli_roundtrip_and_sales_isolation(
    seed: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    t = str(seed.tenant_id)
    _seed_phase2_tenant(seed)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "pw-p2")

    boss_client = TestClient(create_app(local_identity=(t, "boss-1", "boss")))
    sales_client = TestClient(create_app(local_identity=(t, "rep-active", "sales")))
    boss_hdr = {**_basic_auth("boss-1", "pw-p2"), **_CSRF}
    sales_hdr = {**_basic_auth("rep-active", "pw-p2"), **_CSRF}

    # 1) POST /api/v2/diagnosis/growth -> sales_org_incentive_supply_diag（boss 200, sales 403）
    ps_req = {
        "skill_id": "sales_org_incentive_supply_diag",
        "case_id": "API-PS-1",
        "store_canonical_key": "ST-SUP",
        "as_of_date": "2026-11-30",
        "credit_limit_cents": 1_000_000,
        "business_posture": "defensive",
    }
    r_ps_sales = sales_client.post("/api/v2/diagnosis/growth", headers=sales_hdr, json=ps_req)
    assert r_ps_sales.status_code == 403
    r_ps = boss_client.post("/api/v2/diagnosis/growth", headers=boss_hdr, json=ps_req)
    assert r_ps.status_code == 200
    body_ps = r_ps.json()
    assert body_ps["current_judgment"]["fault_stage"] == "ar_pressure_suppression"
    assert body_ps["risk_growth_dual_path"]["business_posture"] == "defensive"

    # 2) POST /api/v2/diagnosis/meta-think（boss 跑六维交叉 + 双路径；sales 零敏感键）
    mt_req = {
        "query": "老店超期未下单停购，怀疑业务员高应收主动控供，保现金还是放货冲量？",
        "store_canonical_key": "ST-SUP",
        "as_of_date": "2026-11-30",
        "credit_limit_cents": 1_000_000,
        "business_posture": "balanced",
    }
    r_mt_boss = boss_client.post("/api/v2/diagnosis/meta-think", headers=boss_hdr, json=mt_req)
    assert r_mt_boss.status_code == 200
    mt_boss = r_mt_boss.json()
    assert mt_boss["paradigm_version"] == "2.0.0"
    assert mt_boss["risk_growth_dual_path"]["triggered"] is True

    r_mt_sales = sales_client.post("/api/v2/diagnosis/meta-think", headers=sales_hdr, json=mt_req)
    assert r_mt_sales.status_code == 200
    mt_sales = r_mt_sales.json()
    assert "sales_org_incentive_supply_diag" in mt_sales["routing_plan"]["blocked_by_role_skills"]
    assert contains_sensitive_sales_keys(mt_sales) == []

    # 3) CLI: smb v2 diagnose-growth --skill people-supply & smb v2 meta-diagnose
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "smb",
            "v2",
            "diagnose-growth",
            "--skill",
            "people-supply",
            "--tenant",
            t,
            "--store",
            "ST-SUP",
            "--as-of",
            "2026-11-30",
            "--credit-limit-cents",
            "1000000",
            "--posture",
            "balanced",
            "--json",
        ],
    )
    assert cli_main() == 0
    cli_ps = json.loads(capsys.readouterr().out)
    assert cli_ps["current_judgment"]["fault_stage"] == "ar_pressure_suppression"

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "smb",
            "v2",
            "meta-diagnose",
            "--query",
            "老店停购且换人断档怎么排查？",
            "--tenant",
            t,
            "--store",
            "ST-HO",
            "--as-of",
            "2026-11-30",
            "--json",
        ],
    )
    assert cli_main() == 0
    cli_mt = json.loads(capsys.readouterr().out)
    assert cli_mt["routing_plan"]["paradigm_version"] == "2.0.0"

    # 4) 同片区/租户大盘排噪基线对照（ST-SUP 之外有 ST-ACT1/ST-ACT2/ST-HO/ST-BULK 共 4 家参照店）
    assert mt_boss["noise_filter"]["peer_baseline_checked"] is True
    assert mt_boss["noise_filter"]["peer_store_count"] >= 3
    assert mt_boss["noise_filter"]["peer_trend_summary"] is not None

    # 5) 啄客AI 工作台主对话框 POST /api/workbench/advisor/chat 接入四层增长元思考
    reset_advisor_rate_limits()
    adv_req = {
        "message": (
            "华东高应收停供店超期未下单停购，是不是业务员高应收主动控供？"
            "旺季保现金还是放货冲量？"
        ),
        "allow_llm_polish": True,
    }
    r_adv_boss = boss_client.post(
        "/api/workbench/advisor/chat?as_of_date=2026-11-30",
        headers=boss_hdr,
        json=adv_req,
    )
    assert r_adv_boss.status_code == 200, r_adv_boss.text
    adv_boss = r_adv_boss.json()
    assert adv_boss["intent"] == "growth_meta_diagnosis"
    assert adv_boss["engine_mode"] == "deterministic"
    assert "华东高应收停供店" in adv_boss["reply"]
    assert any("防守/保现金" in b for b in adv_boss["bullets"])
    assert any("进攻/抢增长" in b for b in adv_boss["bullets"])

    reset_advisor_rate_limits()
    r_adv_sales = sales_client.post(
        "/api/workbench/advisor/chat?as_of_date=2026-11-30",
        headers=sales_hdr,
        json=adv_req,
    )
    assert r_adv_sales.status_code == 200, r_adv_sales.text
    adv_sales = r_adv_sales.json()
    assert adv_sales["intent"] == "growth_meta_diagnosis"
    assert adv_sales["engine_mode"] == "deterministic"
    assert contains_sensitive_sales_keys(adv_sales) == []
    assert not any("防守/保现金" in b for b in adv_sales["bullets"])

    # 6) 只读 MCP 工具箱第 10 号工具 run_growth_meta_diagnosis（老板全链 + 业务员隔离）
    boss_mcp = ShangmaoMcpToolset(
        lambda: ViewerContext(
            tenant_id=t,
            user_id="boss-1",
            role="boss",
            is_demo=False,
            auth_method="api_token",
            read_only_token=True,
        )
    )
    mcp_boss_out = boss_mcp.run_growth_meta_diagnosis(
        query="华东高应收停供店超期未下单停购，怀疑业务员高应收主动控供，保现金还是放货冲量？",
        as_of_date="2026-11-30",
        credit_limit_cents=1_000_000,
        business_posture="balanced",
    )
    assert mcp_boss_out["tool"] == "run_growth_meta_diagnosis"
    assert mcp_boss_out["viewer"]["read_only"] is True
    assert mcp_boss_out["risk_growth_dual_path"]["triggered"] is True
    assert mcp_boss_out["noise_filter"]["peer_baseline_checked"] is True

    sales_mcp = ShangmaoMcpToolset(
        lambda: ViewerContext(
            tenant_id=t,
            user_id="rep-active",
            role="sales",
            is_demo=False,
            auth_method="api_token",
            read_only_token=True,
        )
    )
    mcp_sales_out = sales_mcp.run_growth_meta_diagnosis(
        query="华东高应收停供店超期未下单停购，怀疑业务员高应收主动控供",
        as_of_date="2026-11-30",
    )
    assert "sales_org_incentive_supply_diag" in (
        mcp_sales_out["routing_plan"]["blocked_by_role_skills"]
    )
    assert contains_sensitive_sales_keys(mcp_sales_out) == []

    # sales 通过 MCP 查询非本人辖区门店 ST-HO -> FORCE RLS 严格拦截
    with pytest.raises(LookupError):
        sales_mcp.run_growth_meta_diagnosis(
            query="老店停购怎么排查",
            store_key="ST-HO",
            as_of_date="2026-11-30",
        )
