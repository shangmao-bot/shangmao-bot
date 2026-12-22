"""WO-66 端侧 V3.1 三层轻量诊断引擎接通商贸Bot实时业务链路 PostgreSQL / RLS / API / MCP 契约测试。

全链路验证（100% 纯本地进程内、零云端外传、零模型算账、FORCE RLS 岗位隔离）：
1. 核心枢纽 `diagnose_hidden_churn_from_db`：有包启用 V3.1，无包 100% 静默回退确定性规则；
2. 驾驶舱预警雷达 `query_alert_radar`：大户掉单卡片自动携带 `local_model_v3_1` 且岗位脱敏；
3. 每日 08:15 自动巡检 `run_v2_daily_patrol`：抑制备货假流失误报，捕获高危掉单与早期衰减；
4. AI 参谋 MCP `run_growth_meta_diagnosis`：双角色激活 `local_diag_engine` 且通过安全守门；
5. V2 API `local-model-status`、`growth`、`meta-think` 全链路闭环。
"""

from __future__ import annotations

import base64
import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from shangmao.api.alert_radar import query_alert_radar
from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import ViewerContext, contains_sensitive_keys
from shangmao.api.cockpit_queries import CockpitFilters
from shangmao.db.session import rls_session
from shangmao.diagnosis import diagnose_hidden_churn_from_db
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.mcp_server.tools import ShangmaoMcpToolset
from shangmao.scheduler.jobs import run_v2_daily_patrol
from tests.unit.test_wo66_local_diag_wiring_unit import _build_test_v31_bundle

pytestmark = pytest.mark.contract

_CSRF = {"X-SMB-CSRF": "1"}


def _basic_auth(user: str, password: str) -> dict[str, str]:
    tok = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {tok}"}


def _seed_wo66_tenant(seed: Any) -> dict[str, str]:
    t = str(seed.tenant_id)
    orders: list[dict[str, Any]] = []
    lines: list[dict[str, Any]] = []

    cust_names = {
        "ST-V31-CHURN": "城南高危掉单大户",
        "ST-V31-STOCK": "城南备货消化老店",
        "ST-V31-DRIFT": "城南早期衰减老店",
        "ST-V31-ANCHOR": "城南稳健标杆大户",
    }

    def _add_ord(
        doc_no: str, cust_code: str, bdate: str, qty: int, price_yuan: str = "100.00"
    ) -> None:
        orders.append(
            {
                "doc_no": doc_no,
                "business_date": bdate,
                "customer_name": cust_names[cust_code],
            }
        )
        lines.append(
            {
                "doc_no": doc_no,
                "line_no": "1",
                "sku": "SKU-TEA-500",
                "trade_qty": str(qty),
                "trade_unit": "箱",
                "trade_unit_price": price_yuan,
                "base_qty": str(qty),
                "base_unit": "箱",
                "unit_cost": "65.00",
            }
        )

    # 1) ST-V31-CHURN：中位间隔 10 天，停购 36 天（mu_r=3.6），末单未囤货 -> TRUE_CHURN_HIGH_RISK
    for idx, (d_str, qty) in enumerate(
        [
            ("2026-09-15", 50),
            ("2026-09-25", 50),
            ("2026-10-05", 50),
            ("2026-10-15", 50),
            ("2026-10-25", 40),
        ],
        1,
    ):
        _add_ord(f"SO-CHURN-{idx:02d}", "ST-V31-CHURN", d_str, qty)

    # 2) ST-V31-STOCK：间隔10天，静默16天（1.6x），末单1.75倍 -> FALSE_CHURN_POST_STOCKING
    for idx, (d_str, qty) in enumerate(
        [
            ("2026-09-25", 20),
            ("2026-10-05", 20),
            ("2026-10-15", 20),
            ("2026-10-25", 20),
            ("2026-11-04", 20),
            ("2026-11-14", 35),
        ],
        1,
    ):
        _add_ord(f"SO-STOCK-{idx:02d}", "ST-V31-STOCK", d_str, qty)

    # 3) ST-V31-DRIFT：中位间隔 10 天，静默 12 天（<1.5x），后半程单量暴跌 -> EARLY_DRIFT_WARNING
    for idx, (d_str, qty) in enumerate(
        [
            ("2026-10-09", 40),
            ("2026-10-19", 40),
            ("2026-10-29", 40),
            ("2026-11-08", 8),
            ("2026-11-18", 8),
        ],
        1,
    ):
        _add_ord(f"SO-DRIFT-{idx:02d}", "ST-V31-DRIFT", d_str, qty)

    # 4) ST-V31-ANCHOR：保持近期活跃对冲大盘噪声，确保非季节性整体塌方
    for idx, (d_str, qty) in enumerate(
        [
            ("2026-10-05", 60),
            ("2026-10-20", 60),
            ("2026-11-05", 65),
            ("2026-11-20", 65),
            ("2026-11-29", 65),
        ],
        1,
    ):
        _add_ord(f"SO-ANC-{idx:02d}", "ST-V31-ANCHOR", d_str, qty)

    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"wo66-{t}",
                data_cutoff_at="2026-11-30T23:59:59+08:00",
                exporter_name="erp-wo66-test",
                source_system="erp_demo",
                tables={
                    "customers": [
                        {
                            "external_code": "ST-V31-CHURN",
                            "name": "城南高危掉单大户",
                            "customer_role": "terminal",
                        },
                        {
                            "external_code": "ST-V31-STOCK",
                            "name": "城南备货消化老店",
                            "customer_role": "terminal",
                        },
                        {
                            "external_code": "ST-V31-DRIFT",
                            "name": "城南早期衰减老店",
                            "customer_role": "terminal",
                        },
                        {
                            "external_code": "ST-V31-ANCHOR",
                            "name": "城南稳健标杆大户",
                            "customer_role": "terminal",
                        },
                    ],
                    "products": [
                        {
                            "sku": "SKU-TEA-500",
                            "name": "无糖乌龙茶500ml",
                            "base_category": "即饮茶",
                            "unit_cost": "65.00",
                        }
                    ],
                    "warehouses": [{"name": "城南中心仓", "warehouse_type": "main"}],
                    "sales_orders": orders,
                    "sales_order_lines": lines,
                    "assignments": [
                        {
                            "customer_name": "城南高危掉单大户",
                            "rep_user_id": "rep-south",
                            "valid_from": "2026-01-01",
                            "assignment_source": "erp_master",
                        },
                        {
                            "customer_name": "城南备货消化老店",
                            "rep_user_id": "rep-south",
                            "valid_from": "2026-01-01",
                            "assignment_source": "erp_master",
                        },
                        {
                            "customer_name": "城南早期衰减老店",
                            "rep_user_id": "rep-south",
                            "valid_from": "2026-01-01",
                            "assignment_source": "erp_master",
                        },
                        {
                            "customer_name": "城南稳健标杆大户",
                            "rep_user_id": "rep-north",
                            "valid_from": "2026-01-01",
                            "assignment_source": "erp_master",
                        },
                    ],
                },
            ),
        )
        rows = s.execute(
            text(
                "SELECT external_code, canonical_key FROM v_canonical_customers"
                " WHERE tenant_id = :t"
            ),
            {"t": t},
        ).all()
        ck_map = {str(r[0]): str(r[1]) for r in rows}
    return {"tenant_id": t, **ck_map}


def test_wo66_end_to_end_local_v31_wiring_and_fallback(
    app_engine: Any,
    seed: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SMB_LOCAL_DIAG_MODEL_DIR", raising=False)
    monkeypatch.delenv("SMB_CONFIG_DIR", raising=False)
    monkeypatch.delenv("SHANGMAO_HOME", raising=False)

    meta = _seed_wo66_tenant(seed)
    t = meta["tenant_id"]
    as_of = date(2026, 11, 30)

    cfg_v31 = tmp_path / "instance_with_v31"
    _build_test_v31_bundle(cfg_v31)
    cfg_empty = tmp_path / "instance_no_model"
    cfg_empty.mkdir(parents=True, exist_ok=True)

    # ── 1) 核心诊断枢纽：V3.1 激活 vs 无包 100% 静默回退 ──
    with rls_session(t, "boss-01", "boss", engine=app_engine, read_only=True) as ro_s:
        # (a) 无模型包时 ST-V31-DRIFT（静默 12 天 < 15 天）走静态规则判为正常周期内 none_detected
        rep_drift_fb = diagnose_hidden_churn_from_db(
            ro_s,
            t,
            case_id="FB-DRIFT",
            store_canonical_key=meta["ST-V31-DRIFT"],
            as_of_date=as_of,
            role="boss",
            config_dir=cfg_empty,
        )
        assert rep_drift_fb.model_binding == "none_deterministic_default"
        assert rep_drift_fb.local_model_diagnosis is None
        assert rep_drift_fb.current_judgment.fault_stage == "none_detected"

        # (b) 装入本地 V3.1 包后，ST-V31-DRIFT 提前捕获 EARLY_DRIFT_WARNING！
        rep_drift_v31 = diagnose_hidden_churn_from_db(
            ro_s,
            t,
            case_id="V31-DRIFT",
            store_canonical_key=meta["ST-V31-DRIFT"],
            as_of_date=as_of,
            role="boss",
            config_dir=cfg_v31,
        )
        assert rep_drift_v31.model_binding == "local_diag_v3_1:v3.1.0"
        assert rep_drift_v31.local_model_diagnosis is not None
        assert rep_drift_v31.local_model_diagnosis["source"] == "local_model"
        assert rep_drift_v31.local_model_diagnosis["label"] == "EARLY_DRIFT_WARNING"
        assert rep_drift_v31.current_judgment.fault_stage == "reorder_gap_signal"
        assert rep_drift_v31.current_judgment.status == "supported"

        # (c) ST-V31-STOCK（静默 16 天 >= 15 天，末单 1.75 倍 < 2.0 倍）：
        #     旧静态规则误判 reorder_gap_signal，V3.1 精准识别备货消化期 FALSE_CHURN_POST_STOCKING！
        rep_stock_fb = diagnose_hidden_churn_from_db(
            ro_s,
            t,
            case_id="FB-STOCK",
            store_canonical_key=meta["ST-V31-STOCK"],
            as_of_date=as_of,
            role="boss",
            config_dir=cfg_empty,
        )
        assert rep_stock_fb.current_judgment.fault_stage == "reorder_gap_signal"

        rep_stock_v31 = diagnose_hidden_churn_from_db(
            ro_s,
            t,
            case_id="V31-STOCK",
            store_canonical_key=meta["ST-V31-STOCK"],
            as_of_date=as_of,
            role="boss",
            config_dir=cfg_v31,
        )
        assert rep_stock_v31.local_model_diagnosis is not None
        assert rep_stock_v31.local_model_diagnosis["label"] == "FALSE_CHURN_POST_STOCKING"
        assert rep_stock_v31.current_judgment.fault_stage == "overstock_digest_check"
        assert rep_stock_v31.current_judgment.status == "hold_no_action"

    # ── 2) 驾驶舱预警雷达（boss / ops / sales 三视角 + 严格岗位脱敏）──
    flt = CockpitFilters(
        period_start="2026-11-01",
        period_end="2026-12-01",
        as_of_date="2026-11-30",
    )
    boss_v = ViewerContext(tenant_id=t, user_id="boss-01", role="boss", is_demo=False)
    ops_v = ViewerContext(tenant_id=t, user_id="ops-01", role="ops", is_demo=False)
    sales_v = ViewerContext(tenant_id=t, user_id="rep-south", role="sales", is_demo=False)

    with rls_session(t, "boss-01", "boss", engine=app_engine, read_only=True) as s:
        radar_boss = query_alert_radar(s, boss_v, flt, config_dir=cfg_v31)
        drops = [a for a in radar_boss["active_alerts"] if a["category"] == "core_customer_drop"]
        assert drops
        churn_card = next(a for a in drops if a["entity_name"] == "城南高危掉单大户")
        gd = churn_card["growth_diagnosis"]
        assert gd["model_binding"] == "local_diag_v3_1:v3.1.0"
        assert gd["local_model_v3_1"]["source"] == "local_model"
        assert gd["local_model_v3_1"]["label"] == "TRUE_CHURN_HIGH_RISK"

    with rls_session(t, "ops-01", "ops", engine=app_engine, read_only=True) as s:
        radar_ops = query_alert_radar(s, ops_v, flt, config_dir=cfg_v31)
        assert contains_sensitive_keys(radar_ops, "ops") == []

    with rls_session(t, "rep-south", "sales", engine=app_engine, read_only=True) as s:
        radar_sales = query_alert_radar(s, sales_v, flt, config_dir=cfg_v31)
        assert contains_sensitive_keys(radar_sales, "sales") == []
        sales_json = json.dumps(radar_sales, ensure_ascii=False)
        for forbidden in ("毛利", "应收", "授信", "坏账", "进价"):
            assert forbidden not in sales_json
        s_drops = [a for a in radar_sales["active_alerts"] if a["category"] == "core_customer_drop"]
        assert s_drops
        assert s_drops[0]["growth_diagnosis"]["local_model_v3_1"]["source"] == "local_model"

    # ── 3) 每日 08:15 自动巡检：抑制备货消化假流失，捕获高危掉单与早期衰减 ──
    with rls_session(t, "boss-01", "boss", engine=app_engine) as patrol_s:
        patrol_out = run_v2_daily_patrol(patrol_s, t, as_of, config_dir=cfg_v31)
        findings = patrol_out["growth_patrol_findings"]
        flagged_names = {f["store_name"] for f in findings}
        assert "城南高危掉单大户" in flagged_names
        assert "城南早期衰减老店" in flagged_names
        # 备货消化老店被 V3.1 判为 hold_no_action，绝不误报刷屏！
        assert "城南备货消化老店" not in flagged_names
        assert any("本地V3.1：" in f["detail"] for f in findings)

    # ── 4) AI 参谋本机 MCP 工具箱 `run_growth_meta_diagnosis`（老板 + 业务员）──
    boss_mcp = ShangmaoMcpToolset(
        lambda: boss_v,
        config_dir=cfg_v31,
        engine=app_engine,
    )
    mcp_b = boss_mcp.run_growth_meta_diagnosis(
        query="城南高危掉单大户最近为什么一直没拿货，是真流失还是压货消化？",
        store_key="ST-V31-CHURN",
        as_of_date="2026-11-30",
    )
    assert mcp_b["tool"] == "run_growth_meta_diagnosis"
    assert mcp_b["local_diag_engine"]["source"] == "local_model"
    assert mcp_b["local_diag_engine"]["label"] == "TRUE_CHURN_HIGH_RISK"

    sales_mcp = ShangmaoMcpToolset(
        lambda: sales_v,
        config_dir=cfg_v31,
        engine=app_engine,
    )
    mcp_s = sales_mcp.run_growth_meta_diagnosis(
        query="帮我排查城南备货消化老店为什么半个月没补货",
        store_key="ST-V31-STOCK",
        as_of_date="2026-11-30",
    )
    assert contains_sensitive_keys(mcp_s, "sales") == []
    assert mcp_s["local_diag_engine"]["label"] == "FALSE_CHURN_POST_STOCKING"

    # ── 5) FastAPI `/api/v2/diagnosis/{local-model-status,growth,meta-think}` 与无包对比 ──
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "wo66-pass-123456")
    app_v31 = create_app(
        config_dir=cfg_v31,
        local_identity=(t, "boss-01", "boss"),
    )
    boss_basic = _basic_auth("boss-01", "wo66-pass-123456")
    boss_hdr = {**boss_basic, **_CSRF}

    with TestClient(app_v31) as client:
        r_st = client.get("/api/v2/diagnosis/local-model-status", headers=boss_basic)
        assert r_st.status_code == 200
        st_body = r_st.json()
        assert st_body["installed"] is True
        assert st_body["active_in_process"] is True
        assert st_body["zero_cloud_egress"] is True
        assert st_body["model_id"] == "zhuoke-diag-v3.1-hybrid"

        r_gr = client.post(
            "/api/v2/diagnosis/growth",
            headers=boss_hdr,
            json={
                "skill_id": "apparent_churn_hidden_blocker",
                "case_id": "API-V31-CHURN",
                "store_canonical_key": meta["ST-V31-CHURN"],
                "as_of_date": "2026-11-30",
            },
        )
        assert r_gr.status_code == 200
        gr_body = r_gr.json()
        assert gr_body["model_binding"] == "local_diag_v3_1:v3.1.0"
        assert gr_body["local_model_diagnosis"]["label"] == "TRUE_CHURN_HIGH_RISK"

        r_mt = client.post(
            "/api/v2/diagnosis/meta-think",
            headers=boss_hdr,
            json={
                "case_id": "API-MT-DRIFT",
                "query": "城南早期衰减老店最近补货节奏是不是变慢了",
                "store_canonical_key": meta["ST-V31-DRIFT"],
                "as_of_date": "2026-11-30",
            },
        )
        assert r_mt.status_code == 200
        mt_reps = r_mt.json()["executed_reports"]
        assert any(
            r.get("local_model_diagnosis", {}).get("label") == "EARLY_DRIFT_WARNING"
            for r in mt_reps
            if isinstance(r.get("local_model_diagnosis"), dict)
        )

    app_empty = create_app(
        config_dir=cfg_empty,
        local_identity=(t, "boss-01", "boss"),
    )
    with TestClient(app_empty) as client_fb:
        r_st_fb = client_fb.get("/api/v2/diagnosis/local-model-status", headers=boss_basic)
        assert r_st_fb.status_code == 200
        assert r_st_fb.json()["installed"] is False
        assert r_st_fb.json()["active_in_process"] is False
