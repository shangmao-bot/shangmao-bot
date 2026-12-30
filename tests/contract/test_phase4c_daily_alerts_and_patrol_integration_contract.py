"""阶段 4C 契约测试：四层增长思考 + 自学习飞轮接入日常预警雷达、群早报与每日 08:15 自动巡检。"""

from __future__ import annotations

import json
from datetime import date
from typing import Any

import pytest
from sqlalchemy import text

from shangmao.api.alert_radar import execute_alert_action, query_alert_radar
from shangmao.api.cockpit_auth import ViewerContext, contains_sensitive_keys
from shangmao.api.cockpit_queries import CockpitFilters
from shangmao.db.session import rls_session
from shangmao.diagnosis import rollback_skill_policy_db
from shangmao.im.webhooks import assert_sales_team_safe, build_group_brief, render_webhook_payload
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.scheduler.jobs import run_v2_daily_patrol_cycle

pytestmark = pytest.mark.contract


def _ord(doc_no: str, business_date: str, customer_name: str) -> dict[str, str]:
    return {"doc_no": doc_no, "business_date": business_date, "customer_name": customer_name}


def _line(doc_no: str, qty: str = "10", price: str = "50.00") -> dict[str, str]:
    return {
        "doc_no": doc_no,
        "line_no": "1",
        "sku": "SKU-DRINK",
        "trade_unit": "箱",
        "trade_qty": qty,
        "trade_unit_price": price,
        "base_unit": "瓶",
        "base_qty": str(int(qty) * 12),
        "unit_cost": "2.50",
    }


def _seed_daily_warning_tenant(seed: Any) -> str:
    """构造含高应收主动控供大户 + 边界超期老店 + 稳定参照店的测试租户。"""
    t = str(seed.tenant_id)
    orders = [
        # ST-AR-DROP: 核心大户，末单 10-25（距 11-30 为 36 天）且高额逾期应收 -> 预警 + 主动控供
        _ord("DW-AR-1", "2026-09-10", "华东核心大户一店"),
        _ord("DW-AR-2", "2026-09-20", "华东核心大户一店"),
        _ord("DW-AR-3", "2026-09-30", "华东核心大户一店"),
        _ord("DW-AR-4", "2026-10-10", "华东核心大户一店"),
        _ord("DW-AR-5", "2026-10-25", "华东核心大户一店"),
        # ST-EDGE: 自身中位复购 10 天，末单 11-12（距 11-30 为 18 天 = 1.8x）
        # 默认 2.0x 下阈值 max(10, 20, 17)=20 天（不报）；校准 1.5x 后阈值 17 天（18 > 17 触发！）
        _ord("DW-ED-1", "2026-10-03", "边界节奏核心老店"),
        _ord("DW-ED-2", "2026-10-13", "边界节奏核心老店"),
        _ord("DW-ED-3", "2026-10-23", "边界节奏核心老店"),
        _ord("DW-ED-4", "2026-11-02", "边界节奏核心老店"),
        _ord("DW-ED-5", "2026-11-12", "边界节奏核心老店"),
        # 3 家正常活跃参照店（中位 10 天，持续复购至 11-28）
        _ord("DW-OK1-1", "2026-10-08", "参照活跃一店"),
        _ord("DW-OK1-2", "2026-10-18", "参照活跃一店"),
        _ord("DW-OK1-3", "2026-10-28", "参照活跃一店"),
        _ord("DW-OK1-4", "2026-11-08", "参照活跃一店"),
        _ord("DW-OK1-5", "2026-11-18", "参照活跃一店"),
        _ord("DW-OK1-6", "2026-11-28", "参照活跃一店"),
        _ord("DW-OK2-1", "2026-10-09", "参照活跃二店"),
        _ord("DW-OK2-2", "2026-10-19", "参照活跃二店"),
        _ord("DW-OK2-3", "2026-10-29", "参照活跃二店"),
        _ord("DW-OK2-4", "2026-11-09", "参照活跃二店"),
        _ord("DW-OK2-5", "2026-11-19", "参照活跃二店"),
        _ord("DW-OK2-6", "2026-11-29", "参照活跃二店"),
        _ord("DW-OK3-1", "2026-10-07", "参照活跃三店"),
        _ord("DW-OK3-2", "2026-10-17", "参照活跃三店"),
        _ord("DW-OK3-3", "2026-10-27", "参照活跃三店"),
        _ord("DW-OK3-4", "2026-11-07", "参照活跃三店"),
        _ord("DW-OK3-5", "2026-11-17", "参照活跃三店"),
        _ord("DW-OK3-6", "2026-11-27", "参照活跃三店"),
    ]
    lines = [
        _line(o["doc_no"], qty="40" if "AR-" in o["doc_no"] or "ED-" in o["doc_no"] else "15")
        for o in orders
    ]

    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                source_system="erp_demo",
                exporter_name="erp-phase4c-test",
                data_cutoff_at="2026-11-30T23:59:59+08:00",
                batch_hash=f"phase4c-{t}",
                tables={
                    "customers": [
                        {
                            "external_code": "ST-AR-DROP",
                            "name": "华东核心大户一店",
                            "customer_role": "terminal",
                            "route_name": "华东主线",
                        },
                        {
                            "external_code": "ST-EDGE",
                            "name": "边界节奏核心老店",
                            "customer_role": "terminal",
                            "route_name": "华东主线",
                        },
                        {
                            "external_code": "ST-OK1",
                            "name": "参照活跃一店",
                            "customer_role": "terminal",
                            "route_name": "华东主线",
                        },
                        {
                            "external_code": "ST-OK2",
                            "name": "参照活跃二店",
                            "customer_role": "terminal",
                            "route_name": "华东主线",
                        },
                        {
                            "external_code": "ST-OK3",
                            "name": "参照活跃三店",
                            "customer_role": "terminal",
                            "route_name": "华东主线",
                        },
                    ],
                    "assignments": [
                        {
                            "customer_name": nm,
                            "rep_user_id": "rep-dw",
                            "valid_from": "2026-01-01",
                            "assignment_source": "erp_master",
                        }
                        for nm in (
                            "华东核心大户一店",
                            "边界节奏核心老店",
                            "参照活跃一店",
                            "参照活跃二店",
                            "参照活跃三店",
                        )
                    ],
                    "products": [
                        {
                            "sku": "SKU-DRINK",
                            "name": "无糖茉莉茶500ml",
                            "base_category": "饮品",
                        }
                    ],
                    "warehouses": [{"name": "总仓", "warehouse_type": "main"}],
                    "sales_orders": orders,
                    "sales_order_lines": lines,
                    "ar_snapshots": [
                        {
                            "snapshot_date": "2026-11-30",
                            "customer_name": "华东核心大户一店",
                            "balance": "18000.00",
                            "overdue_amount": "12000.00",
                        }
                    ],
                },
            ),
        )
    return t


def test_phase4c_alert_radar_im_brief_and_daily_patrol_integration(
    app_engine: Any,
    seed: Any,
) -> None:
    """全链路验证：预警雷达阈值联动 + 四层深挖初判 + 处置自动喂飞轮 + 早报 + 每日自动巡检。"""
    t = _seed_daily_warning_tenant(seed)
    as_of = date(2026, 11, 30)
    flt = CockpitFilters(
        period_start="2026-11-01",
        period_end="2026-12-01",
        as_of_date="2026-11-30",
    )
    boss = ViewerContext(tenant_id=t, user_id="boss-dw", role="boss", is_demo=False)
    ops = ViewerContext(tenant_id=t, user_id="ops-dw", role="ops", is_demo=False)
    sales = ViewerContext(tenant_id=t, user_id="rep-dw", role="sales", is_demo=False)

    # 1) 未校准前：默认 2.0× 倍数，捕获 36 天停购的华东高应收大户并附带四层初判（控供 + 双路径）
    with rls_session(t, "boss-dw", "boss", engine=app_engine, read_only=True) as s:
        r_base = query_alert_radar(s, boss, flt)
        cd_meta = r_base["thresholds_derived"]["core_customer_drop"]
        assert cd_meta["overdue_gap_multiplier"] == 2.0
        assert cd_meta["policy_calibrated"] is False

        drop_by_name = {
            a["entity_name"]: a
            for a in r_base["active_alerts"]
            if a["category"] == "core_customer_drop"
        }
        assert "华东核心大户一店" in drop_by_name
        assert "边界节奏核心老店" not in drop_by_name

        ar_drop = drop_by_name["华东核心大户一店"]
        gd = ar_drop.get("growth_diagnosis")
        assert isinstance(gd, dict)
        assert gd["primary_conclusion"]
        assert gd["strongest_alternative"]
        assert gd["priority_action"]
        assert gd["primary_skill"] == "sales_org_incentive_supply_diag"
        assert gd["dual_path_summary"] is not None
        assert gd["dual_path_summary"]["defense"]
        assert gd["dual_path_summary"]["offense"]

        # 高管早报附带「初判：」
        brief_exec = build_group_brief(
            s,
            tenant_id=t,
            actor_user_id="boss-dw",
            report_kind="morning",
            report_date=as_of,
            audience_level="executive",
        )
        assert any("初判：" in h for h in brief_exec.highlights)

    # 2) 业务群早报 + ops/sales 视角严格零成本/毛利/应收/授信泄露，且双路径不漏给非财务岗
    with rls_session(t, "ops-dw", "ops", engine=app_engine, read_only=True) as s:
        r_ops = query_alert_radar(s, ops, flt)
        assert contains_sensitive_keys(r_ops, "ops") == []
        ops_drops = [a for a in r_ops["active_alerts"] if a["category"] == "core_customer_drop"]
        assert ops_drops
        assert ops_drops[0]["growth_diagnosis"]["dual_path_summary"] is None

        brief_sales = build_group_brief(
            s,
            tenant_id=t,
            actor_user_id="ops-dw",
            report_kind="morning",
            report_date=as_of,
            audience_level="sales_team",
        )
        rendered_sales, _ = render_webhook_payload("wecom_webhook", brief_sales)
        assert_sales_team_safe(brief_sales.structured_metrics, rendered_sales)

    with rls_session(t, "rep-dw", "sales", engine=app_engine, read_only=True) as s:
        r_sales = query_alert_radar(s, sales, flt)
        assert contains_sensitive_keys(r_sales, "sales") == []
        sales_blob = json.dumps(r_sales, ensure_ascii=False)
        for bad in ("毛利", "应收", "授信", "坏账"):
            assert bad not in sales_blob
        sales_drops = [
            a for a in r_sales["active_alerts"] if a["category"] == "core_customer_drop"
        ]
        assert sales_drops
        assert sales_drops[0]["growth_diagnosis"]["dual_path_summary"] is None

    # 3) 老板签认校准 1.5× 倍数后，预警雷达立即捕获「边界节奏核心老店」，回滚即刻恢复 2.0×
    with rls_session(t, "boss-dw", "boss", engine=app_engine) as wr:
        wr.execute(
            text(
                """
                INSERT INTO diag_skill_policy_versions (
                    tenant_id, skill_id, version, is_active, params_json,
                    rollback_to_version, approved_by
                )
                VALUES (
                    :t, 'apparent_churn_hidden_blocker', '1.1.0', TRUE,
                    '{"overdue_gap_multiplier": "1.5"}'::jsonb,
                    '1.0.0', 'boss-dw'
                )
                """
            ),
            {"t": t},
        )
    with rls_session(t, "boss-dw", "boss", engine=app_engine, read_only=True) as s:
        r_cal = query_alert_radar(s, boss, flt)
        assert r_cal["thresholds_derived"]["core_customer_drop"]["overdue_gap_multiplier"] == 1.5
        assert r_cal["thresholds_derived"]["core_customer_drop"]["policy_calibrated"] is True
        assert "自学习校准版本 v1.1.0" in r_cal["thresholds_derived"]["methodology_note"]
        cal_names = {
            a["entity_name"]
            for a in r_cal["active_alerts"]
            if a["category"] == "core_customer_drop"
        }
        assert "边界节奏核心老店" in cal_names

    with rls_session(t, "boss-dw", "boss", engine=app_engine) as wr:
        rollback_skill_policy_db(
            wr,
            t,
            "apparent_churn_hidden_blocker",
            actor_id="boss-dw",
            role="boss",
            reason="测试一键回滚恢复雷达阈值",
        )
    with rls_session(t, "boss-dw", "boss", engine=app_engine, read_only=True) as s:
        r_rb = query_alert_radar(s, boss, flt)
        assert r_rb["thresholds_derived"]["core_customer_drop"]["overdue_gap_multiplier"] == 2.0
        assert r_rb["thresholds_derived"]["core_customer_drop"]["policy_calibrated"] is False

    # 4) 预警雷达日常处置（派人跟进 + 忽略改判）自动喂入自学习飞轮（快照 + 反馈）
    with rls_session(t, "boss-dw", "boss", engine=app_engine) as wr:
        fu_res = execute_alert_action(
            wr,
            boss,
            alert_key=ar_drop["alert_key"],
            action="follow_up",
            entity_type="customer",
            entity_key=ar_drop["entity_key"],
            assignee="主管老周",
            note="核对账期并安排联合拜访",
            as_of_date=as_of,
        )
        assert fu_res["flywheel_feedback_recorded"] is True
        assert fu_res["flywheel_decision"] == "adopted"
        assert fu_res["flywheel_snapshot_id"]

        dis_res = execute_alert_action(
            wr,
            boss,
            alert_key=ar_drop["alert_key"],
            action="dismissed",
            entity_type="customer",
            entity_key=ar_drop["entity_key"],
            note="门前道路围挡施工两周导致暂缓进货",
            reclassify_stage="市政修路封门",
            as_of_date=as_of,
        )
        assert dis_res["flywheel_feedback_recorded"] is True
        assert dis_res["flywheel_decision"] == "reclassified"

    with rls_session(t, "boss-dw", "boss", engine=app_engine, read_only=True) as ro:
        fb_rows = (
            ro.execute(
                text(
                    "SELECT decision, actual_fault_stage FROM diag_feedbacks"
                    " WHERE tenant_id = :t ORDER BY id ASC"
                ),
                {"t": t},
            )
            .mappings()
            .all()
        )
        assert ("adopted", "") in [(r["decision"], r["actual_fault_stage"]) for r in fb_rows]
        assert ("reclassified", "市政修路封门") in [
            (r["decision"], r["actual_fault_stage"]) for r in fb_rows
        ]

    # 5) 每日 08:15 自动巡检接入四层增长风险（识别控供落 S4 + 留存快照 + 幂等 + 业务员隔离）
    patrol1 = run_v2_daily_patrol_cycle(
        t,
        as_of,
        patrol_user_id="boss-dw",
        patrol_role="boss",
        im=None,
        recipients_by_role=None,
        engine=app_engine,
    )
    assert patrol1["growth_patrol_alert_count"] >= 1
    assert patrol1["growth_patrol_alert_count"] <= 3
    ar_finding = next(
        f
        for f in patrol1["growth_patrol_findings"]
        if f["fault_stage"] == "ar_pressure_suppression"
    )
    assert ar_finding["signal_code"] == "S4"
    assert ar_finding["snapshot_id"]

    # 同日重跑完全幂等，信号 ID 集合不变
    patrol2 = run_v2_daily_patrol_cycle(
        t,
        as_of,
        patrol_user_id="boss-dw",
        patrol_role="boss",
        im=None,
        recipients_by_role=None,
        engine=app_engine,
    )
    assert set(patrol2["upserted_signal_ids"]) == set(patrol1["upserted_signal_ids"])

    # 业务员岗位在 FORCE RLS 下绝不可见 S4（高应收主动控供）信号
    with rls_session(t, "rep-dw", "sales", engine=app_engine, read_only=True) as s_sales:
        s4_cnt = s_sales.execute(
            text(
                "SELECT COUNT(*) FROM sig_signal_events"
                " WHERE tenant_id = :t AND signal_code = 'S4'"
            ),
            {"t": t},
        ).scalar_one()
        assert int(s4_cnt) == 0
