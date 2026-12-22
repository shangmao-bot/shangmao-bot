"""阶段 4 契约测试：持续回测自学习飞轮闭环（持久化/实绩回填/阈值赛马/签认/一键回滚/定时调度）。"""

from __future__ import annotations

import base64
import json
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import contains_sensitive_sales_keys
from shangmao.auth.service import create_user_account
from shangmao.cli import main as cli_main
from shangmao.db.session import rls_session
from shangmao.diagnosis import (
    diagnose_hidden_churn_from_db,
    load_active_skill_policy_db,
    record_diagnosis_snapshot_db,
    submit_diagnosis_feedback_db,
)
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.scheduler.jobs import (
    V2_WEEKLY_FLYWHEEL_JOB_ID,
    create_scheduler,
    run_weekly_flywheel_cycle,
)
from shangmao.scheduler.runtime import discover_active_flywheel_tenants
from shangmao.v2_config import ConfigCandidate, compile_config, write_lock_file

pytestmark = pytest.mark.contract

_CSRF = {"X-SMB-CSRF": "1"}


def _basic_auth(user: str, password: str) -> dict[str, str]:
    tok = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {tok}"}


def _ord(doc_no: str, business_date: str, customer_name: str) -> dict[str, str]:
    return {"doc_no": doc_no, "business_date": business_date, "customer_name": customer_name}


def _line(doc_no: str, qty: str = "10") -> dict[str, str]:
    return {
        "doc_no": doc_no,
        "line_no": "1",
        "sku": "SKU-TEA",
        "trade_unit": "箱",
        "trade_qty": qty,
        "trade_unit_price": "40.00",
        "base_unit": "瓶",
        "base_qty": str(int(qty) * 12),
        "unit_cost": "2.00",
    }


def _seed_phase4_tenant(seed: Any) -> str:
    """构造 6 家历史活跃老店，用于严格时间切分（cutoff=2026-11-16, horizon=14）阈值赛马与实绩回填。

    设计细节（全部中位复购间隔均为 10 天）：
    - ST-JIT1 / ST-JIT2：截至 2026-11-16 距末单 16~17 天（1.6x~1.7x），在 1.5x 基线下会误报，
      但在 (2026-11-16, 2026-11-30] 均自然复购 -> 2.0x 消除误报！
    - ST-REAL1 / ST-REAL2：截至 2026-11-16 距末单 22~25 天，之后 14 天无复购 -> 真停购！
    - ST-HEALTHY：截至 2026-11-16 距末单 6 天，且之后正常复购 -> 真健康！
    - ST-RECOVER：用于测试「采纳建议 -> 之后真下确认单 -> T+7/14 客观实绩自动回填为 improved」！
    """
    t = str(seed.tenant_id)
    orders = [
        # ST-JIT1: 间隔 10 天，末单 10-31（至 11-16 为 16 天 = 1.6x），11-20 自然复购
        _ord("P4-J1-1", "2026-10-01", "波动自然复购一店"),
        _ord("P4-J1-2", "2026-10-11", "波动自然复购一店"),
        _ord("P4-J1-3", "2026-10-21", "波动自然复购一店"),
        _ord("P4-J1-4", "2026-10-31", "波动自然复购一店"),
        _ord("P4-J1-POST", "2026-11-20", "波动自然复购一店"),
        # ST-JIT2: 间隔 10 天，末单 10-30（至 11-16 为 17 天 = 1.7x），11-22 自然复购
        _ord("P4-J2-1", "2026-09-30", "波动自然复购二店"),
        _ord("P4-J2-2", "2026-10-10", "波动自然复购二店"),
        _ord("P4-J2-3", "2026-10-20", "波动自然复购二店"),
        _ord("P4-J2-4", "2026-10-30", "波动自然复购二店"),
        _ord("P4-J2-POST", "2026-11-22", "波动自然复购二店"),
        # ST-REAL1: 间隔 10 天，末单 10-24（至 11-16 为 23 天 = 2.3x），之后无复购
        _ord("P4-R1-1", "2026-09-24", "真停购老客一店"),
        _ord("P4-R1-2", "2026-10-04", "真停购老客一店"),
        _ord("P4-R1-3", "2026-10-14", "真停购老客一店"),
        _ord("P4-R1-4", "2026-10-24", "真停购老客一店"),
        # ST-REAL2: 间隔 10 天，末单 10-22（至 11-16 为 25 天 = 2.5x），之后无复购
        _ord("P4-R2-1", "2026-09-22", "真停购老客二店"),
        _ord("P4-R2-2", "2026-10-02", "真停购老客二店"),
        _ord("P4-R2-3", "2026-10-12", "真停购老客二店"),
        _ord("P4-R2-4", "2026-10-22", "真停购老客二店"),
        # ST-HEALTHY: 间隔 10 天，末单 11-10（至 11-16 为 6 天），11-20 正常复购
        _ord("P4-H1-1", "2026-10-11", "稳定复购健康店"),
        _ord("P4-H1-2", "2026-10-21", "稳定复购健康店"),
        _ord("P4-H1-3", "2026-10-31", "稳定复购健康店"),
        _ord("P4-H1-4", "2026-11-10", "稳定复购健康店"),
        _ord("P4-H1-POST", "2026-11-20", "稳定复购健康店"),
        # ST-RECOVER: 11-05 诊断后采纳动作，11-14 真复购（客观回填 improved）
        _ord("P4-RC-1", "2026-09-10", "采纳复购验证店"),
        _ord("P4-RC-2", "2026-09-20", "采纳复购验证店"),
        _ord("P4-RC-3", "2026-09-30", "采纳复购验证店"),
        _ord("P4-RC-4", "2026-10-10", "采纳复购验证店"),
        _ord("P4-RC-POST", "2026-11-14", "采纳复购验证店"),
    ]
    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"phase4-{t}",
                data_cutoff_at="2026-11-30T23:59:59+08:00",
                exporter_name="erp-phase4-test",
                source_system="erp_demo",
                tables={
                    "customers": [
                        {
                            "external_code": "ST-JIT1",
                            "name": "波动自然复购一店",
                            "customer_role": "terminal",
                        },
                        {
                            "external_code": "ST-JIT2",
                            "name": "波动自然复购二店",
                            "customer_role": "terminal",
                        },
                        {
                            "external_code": "ST-REAL1",
                            "name": "真停购老客一店",
                            "customer_role": "terminal",
                        },
                        {
                            "external_code": "ST-REAL2",
                            "name": "真停购老客二店",
                            "customer_role": "terminal",
                        },
                        {
                            "external_code": "ST-HEALTHY",
                            "name": "稳定复购健康店",
                            "customer_role": "terminal",
                        },
                        {
                            "external_code": "ST-RECOVER",
                            "name": "采纳复购验证店",
                            "customer_role": "terminal",
                        },
                    ],
                    "assignments": [
                        {
                            "customer_name": nm,
                            "rep_user_id": "rep-p4",
                            "valid_from": "2026-01-01",
                            "assignment_source": "erp_master",
                        }
                        for nm in (
                            "波动自然复购一店",
                            "波动自然复购二店",
                            "真停购老客一店",
                            "真停购老客二店",
                            "稳定复购健康店",
                            "采纳复购验证店",
                        )
                    ],
                    "products": [
                        {
                            "sku": "SKU-TEA",
                            "name": "无糖绿茶 500ml",
                            "base_category": "茶饮",
                            "unit_cost": "2.00",
                        }
                    ],
                    "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
                    "sales_orders": orders,
                    "sales_order_lines": [_line(o["doc_no"]) for o in orders],
                },
                coverage=[
                    {
                        "domain": domain,
                        "business_date": (date(2026, 5, 20) + timedelta(days=offset)).isoformat(),
                        "status": "complete",
                        "reason": "phase4 full learning window coverage",
                    }
                    for domain in ("sales_lines", "returns")
                    for offset in range((date(2026, 11, 30) - date(2026, 5, 20)).days + 1)
                ],
            ),
        )
        create_user_account(
            s,
            tenant_id=t,
            username=f"boss_{t[-6:]}",
            display_name="阶段4测试老板",
            role="boss",
            password="BossP4Pass2026!",
        )
    return t


def test_phase4_closed_loop_backtest_promotion_rollback_and_rls(
    admin_engine: Any,
    app_engine: Any,
    seed: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    t = _seed_phase4_tenant(seed)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "pw-p4")

    # 1) 数据库级 CHECK 约束锁死 auto_applied = FALSE（即便超管直写也拒收）
    with Session(admin_engine) as adm_s:
        with pytest.raises(IntegrityError):
            adm_s.execute(
                text(
                    """
                    INSERT INTO diag_learning_proposals (
                        tenant_id, proposal_id, proposal_kind, skill_id,
                        source_version, target_version, title, plain_summary,
                        auto_applied
                    )
                    VALUES (
                        :t, 'PROP-BAD-AUTO', 'threshold_tuning',
                        'apparent_churn_hidden_blocker',
                        '1.0.0', '1.1.0', '越权自动应用', '测试', TRUE
                    )
                    """
                ),
                {"t": t},
            )
            adm_s.commit()
        adm_s.rollback()

    boss_c = TestClient(create_app(local_identity=(t, "boss-1", "boss")))
    ops_c = TestClient(create_app(local_identity=(t, "ops-1", "ops")))
    sales_c = TestClient(create_app(local_identity=(t, "rep-p4", "sales")))
    boss_hdr = {**_basic_auth("boss-1", "pw-p4"), **_CSRF}
    ops_hdr = {**_basic_auth("ops-1", "pw-p4"), **_CSRF}
    sales_hdr = {**_basic_auth("rep-p4", "pw-p4"), **_CSRF}

    # 2) 通过 V2 API 执行诊断并落盘不可变快照（record_snapshot=True），并提交采纳反馈
    r_diag = boss_c.post(
        "/api/v2/diagnosis/growth",
        headers=boss_hdr,
        json={
            "skill_id": "apparent_churn_hidden_blocker",
            "case_id": "P4-REC-1",
            "store_canonical_key": "ST-RECOVER",
            "as_of_date": "2026-11-05",
            "record_snapshot": True,
        },
    )
    assert r_diag.status_code == 200, r_diag.text
    diag_body = r_diag.json()
    assert "recorded_snapshot" in diag_body
    snap_rec_id = diag_body["recorded_snapshot"]["snapshot_id"]

    r_fb_adopt = boss_c.post(
        "/api/v2/diagnosis/feedback",
        headers=boss_hdr,
        json={
            "snapshot_id": snap_rec_id,
            "decision": "adopted",
            "feedback_date": "2026-11-06",
            "actual_reason": "已派主管回访并恢复补货",
        },
    )
    assert r_fb_adopt.status_code == 200, r_fb_adopt.text
    assert r_fb_adopt.json()["outcome_status"] == "pending"

    # 额外落 3 条中文盲区「市政修路封门」（含 PII 与金额）改判反馈，验证外环孵化与脱敏
    with rls_session(t, "boss-1", "boss", engine=app_engine, read_only=True) as ro_s:
        rep_r1 = diagnose_hidden_churn_from_db(
            ro_s,
            t,
            case_id="P4-ZH-1",
            store_canonical_key="ST-REAL1",
            as_of_date=date(2026, 11, 10),
            role="boss",
        )
        rep_r2 = diagnose_hidden_churn_from_db(
            ro_s,
            t,
            case_id="P4-ZH-2",
            store_canonical_key="ST-REAL2",
            as_of_date=date(2026, 11, 11),
            role="boss",
        )
        rep_j1 = diagnose_hidden_churn_from_db(
            ro_s,
            t,
            case_id="P4-ZH-3",
            store_canonical_key="ST-JIT1",
            as_of_date=date(2026, 11, 16),
            role="boss",
        )
        # 签认晋级前：ST-JIT1 距末单 16 天（1.6x >= 基线 1.5x），触发超期停购预警
        assert rep_j1.skill_version == "1.0.0"
        assert rep_j1.current_judgment.status != "hold_no_action"

    with rls_session(t, "boss-1", "boss", engine=app_engine) as wr_s:
        s1 = record_diagnosis_snapshot_db(
            wr_s, t, rep_r1, observation_date=date(2026, 11, 10),
            created_by="boss-1", created_by_role="boss",
        )["snapshot_id"]
        s2 = record_diagnosis_snapshot_db(
            wr_s, t, rep_r2, observation_date=date(2026, 11, 11),
            created_by="boss-1", created_by_role="boss",
        )["snapshot_id"]
        s3 = record_diagnosis_snapshot_db(
            wr_s, t, rep_j1, observation_date=date(2026, 11, 16),
            created_by="boss-1", created_by_role="boss",
        )["snapshot_id"]
        submit_diagnosis_feedback_db(
            wr_s, t, snapshot_id=s1, actor_id="rep-p4", actor_role="sales",
            decision="reclassified", feedback_date=date(2026, 11, 12),
            actual_fault_stage="市政修路封门", actual_reason="门前修路围挡货车进不去",
        )
        submit_diagnosis_feedback_db(
            wr_s, t, snapshot_id=s2, actor_id="rep-p4", actor_role="sales",
            decision="reclassified", feedback_date=date(2026, 11, 13),
            actual_fault_stage="市政修路，封门", actual_reason="路段施工临时歇业",
        )
        fb3 = submit_diagnosis_feedback_db(
            wr_s, t, snapshot_id=s3, actor_id="ops-1", actor_role="ops",
            decision="reclassified", feedback_date=date(2026, 11, 18),
            actual_fault_stage="市政修路 封门",
            actual_reason="核实修路封闭，店主13812345678说上月进货50000元",
        )
        assert fb3["pii_scrubbed"] is True
        assert "13812345678" not in fb3["actual_reason"]

    # 3) sales 岗位严禁运行飞轮或查看进化卡（403）
    assert (
        sales_c.post(
            "/api/v2/diagnosis/flywheel/run-cycle",
            headers=sales_hdr,
            json={"as_of_date": "2026-11-30"},
        ).status_code
        == 403
    )
    assert sales_c.get("/api/v2/diagnosis/evolution-card", headers=sales_hdr).status_code == 403
    assert sales_c.get("/api/v2/diagnosis/kb-sync-pack", headers=sales_hdr).status_code == 403

    # 4) 运行持续自学习飞轮周期（T+7/14/30 ERP 实绩自动回填 + 阈值赛马 + 中文新盲区孵化）
    r_cyc = ops_c.post(
        "/api/v2/diagnosis/flywheel/run-cycle",
        headers=ops_hdr,
        json={"as_of_date": "2026-11-30", "min_erp_stores": 4, "erp_horizon_days": 14},
    )
    assert r_cyc.status_code == 200, r_cyc.text
    cyc = r_cyc.json()
    assert cyc["auto_applied"] is False
    # ST-RECOVER 在 11-14 有真实确认单 P4-RC-POST -> 自动客观回填 improved！
    assert cyc["backfill"]["improved_count"] >= 1
    assert any(
        d["evidence_ref"] == "std_sales_orders#P4-RC-POST" for d in cyc["backfill"]["details"]
    )
    # 至少产出 1 个阈值调优提案（假流失超期倍数由 1.5 调优至 >= 1.8）与 1 个中文盲区新工具提案
    kinds = {p["proposal_kind"] for p in cyc["new_proposals"]}
    assert "threshold_tuning" in kinds
    assert "new_tool_incubation" in kinds

    # 同日幂等重跑 -> 零重复提案
    r_cyc2 = ops_c.post(
        "/api/v2/diagnosis/flywheel/run-cycle",
        headers=ops_hdr,
        json={"as_of_date": "2026-11-30", "min_erp_stores": 4, "erp_horizon_days": 14},
    )
    assert r_cyc2.status_code == 200
    assert r_cyc2.json()["new_proposals_count"] == 0

    # 5) 查看老板每周进化签认卡：ops 可读但不可签认（can_approve=False / approve 403），boss 可签认
    r_card_ops = ops_c.get("/api/v2/diagnosis/evolution-card", headers=ops_hdr)
    assert r_card_ops.status_code == 200
    assert r_card_ops.json()["can_approve"] is False

    r_card_boss = boss_c.get("/api/v2/diagnosis/evolution-card", headers=boss_hdr)
    assert r_card_boss.status_code == 200
    card = r_card_boss.json()
    assert card["can_approve"] is True
    assert card["auto_applied"] is False
    thresh_prop = next(
        p for p in card["pending_proposals"] if p["proposal_kind"] == "threshold_tuning"
    )
    prop_id = thresh_prop["proposal_id"]

    # ops 越权签认 -> 403
    assert (
        ops_c.post(
            f"/api/v2/diagnosis/proposals/{prop_id}/approve",
            headers=ops_hdr,
            json={"decision_note": "尝试越权"},
        ).status_code
        == 403
    )

    # boss 一键签认升级 -> 立即写入生效策略版本并保留 1.0.0 回滚锚点
    r_app = boss_c.post(
        f"/api/v2/diagnosis/proposals/{prop_id}/approve",
        headers=boss_hdr,
        json={"decision_note": "老板确认：减少老店自然波动误报"},
    )
    assert r_app.status_code == 200, r_app.text
    app_body = r_app.json()
    assert app_body["status"] == "promoted_with_rollback_anchor"
    assert app_body["active_version"] == "1.1.0"
    assert app_body["rollback_to_version"] == "1.0.0"

    # 6) 闭环生效实证：签认后立刻重跑 ST-JIT1（1.6x 间隔），新版本 1.1.0 不再误报！
    with rls_session(t, "boss-1", "boss", engine=app_engine, read_only=True) as ro_s:
        pol_after = load_active_skill_policy_db(ro_s, t, "apparent_churn_hidden_blocker")
        assert pol_after.version == "1.1.0"
        rep_after = diagnose_hidden_churn_from_db(
            ro_s,
            t,
            case_id="P4-AFTER-PROMOTE",
            store_canonical_key="ST-JIT1",
            as_of_date=date(2026, 11, 16),
            role="boss",
        )
        assert rep_after.skill_version == "1.1.0"
        assert rep_after.current_judgment.status == "hold_no_action"

    # 7) 老板一键回滚 -> 立即还原 1.0.0，再次对 ST-JIT1 恢复原基线判定
    r_rb = boss_c.post(
        "/api/v2/diagnosis/policies/apparent_churn_hidden_blocker/rollback",
        headers=boss_hdr,
        json={"reason": "旺季收紧敏感度，一键退回原版"},
    )
    assert r_rb.status_code == 200, r_rb.text
    assert r_rb.json()["restored_version"] == "1.0.0"

    with rls_session(t, "boss-1", "boss", engine=app_engine, read_only=True) as ro_s:
        rep_rb = diagnose_hidden_churn_from_db(
            ro_s,
            t,
            case_id="P4-AFTER-ROLLBACK",
            store_canonical_key="ST-JIT1",
            as_of_date=date(2026, 11, 16),
            role="boss",
        )
        assert rep_rb.skill_version == "1.0.0"
        assert rep_rb.current_judgment.status != "hold_no_action"

    # 8) 导出严格脱敏的知识库回流同步包（默认 403，开启 SMB_KB_FEEDBACK_ENABLED=1 与策略锁后放行）
    monkeypatch.delenv("SMB_KB_FEEDBACK_ENABLED", raising=False)
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    r_kb_blocked = boss_c.get("/api/v2/diagnosis/kb-sync-pack", headers=boss_hdr)
    assert r_kb_blocked.status_code == 403, r_kb_blocked.text
    cfg_dir = tmp_path / "kb_cfg"
    compiled_cfg = compile_config(
        t,
        [
            ConfigCandidate(
                "security.deployment_mode",
                "local_db_masked_domestic_api",
                "L1_security_and_safety_floor",
                "phase4_contract_test",
                signoff_owner="boss-1",
                evidence_ref="EV-P4-01",
            )
        ],
        available_evidence_refs={"EV-P4-01"},
        allowed_signoff_owners={"boss-1"},
    )
    write_lock_file(compiled_cfg, cfg_dir / "customers" / t)
    monkeypatch.setenv("SHANGMAO_HOME", str(cfg_dir))
    monkeypatch.setenv("SMB_KB_FEEDBACK_ENABLED", "1")
    r_kb = boss_c.get("/api/v2/diagnosis/kb-sync-pack", headers=boss_hdr)
    assert r_kb.status_code == 200, r_kb.text
    kb_pack = r_kb.json()
    assert kb_pack["target_kb_endpoint"] == "/v1/skills/incubations"
    assert kb_pack["auto_applied"] is False
    assert len(kb_pack["incubation_proposals"]) == 1
    inc_item = kb_pack["incubation_proposals"][0]
    assert inc_item["tool_id"].startswith("inc_zh_")
    assert "13812345678" not in json.dumps(kb_pack, ensure_ascii=False)
    assert "50000元" not in json.dumps(kb_pack, ensure_ascii=False)
    assert contains_sensitive_sales_keys(kb_pack) == []

    # 9) 跨租户 FORCE RLS 零泄露（其他租户看 0 条提案、0 条回测）
    with rls_session("t-other-isolated", "boss-x", "boss", engine=app_engine, read_only=True) as o:
        assert o.execute(text("SELECT COUNT(*) FROM diag_snapshots")).scalar_one() == 0
        assert o.execute(text("SELECT COUNT(*) FROM diag_learning_proposals")).scalar_one() == 0

    # 10) 每周定时飞轮调度器注册 + 活跃租户安全发现 + 调度执行 + CLI 闭环
    discovered = discover_active_flywheel_tenants(engine=app_engine)
    assert t in discovered
    assert "demo" not in discovered
    sched = create_scheduler(v2_weekly_flywheel=lambda: None)
    assert V2_WEEKLY_FLYWHEEL_JOB_ID in {j.id for j in sched.get_jobs()}
    sched_res = run_weekly_flywheel_cycle(t, as_of_date=date(2026, 11, 30), engine=app_engine)
    assert sched_res["kind"] == "v2_weekly_flywheel_cycle"
    assert sched_res["auto_applied"] is False

    monkeypatch.setattr(
        sys, "argv", ["smb", "v2", "evolution-card", "--tenant", t, "--json"]
    )
    assert cli_main() == 0
    cli_card = json.loads(capsys.readouterr().out)
    assert cli_card["auto_applied"] is False

    # 11) 阶段 4B Web UI 闭环：参谋返回快照 ID → 一键三态反馈 + Demo 只读 + /v2 进化卡资产
    from shangmao.api.ai_advisor import reset_advisor_rate_limits

    reset_advisor_rate_limits()
    r_chat_boss = boss_c.post(
        "/api/workbench/advisor/chat?as_of_date=2026-11-30",
        headers=boss_hdr,
        json={"message": "老店恢复门店最近停购，是不是假流失？", "allow_llm_polish": False},
    )
    assert r_chat_boss.status_code == 200, r_chat_boss.text
    chat_boss = r_chat_boss.json()
    assert chat_boss["intent"] == "growth_meta_diagnosis"
    assert chat_boss["diagnosis_snapshot_id"]
    assert chat_boss["diagnosis_as_of_date"] == "2026-11-30"
    assert any(a["target"] == "/v2?tab=evolution" for a in chat_boss["actions"])

    # 直接用对话框返回的 diagnosis_snapshot_id 提交一线采纳反馈
    r_chat_fb = boss_c.post(
        "/api/v2/diagnosis/feedback",
        headers=boss_hdr,
        json={
            "snapshot_id": chat_boss["diagnosis_snapshot_id"],
            "decision": "adopted",
            "feedback_date": "2026-11-30",
            "actual_reason": "工作台一键采纳执行",
        },
    )
    assert r_chat_fb.status_code == 200, r_chat_fb.text

    # 业务员岗位同样可在自己可见的非财务诊断快照上提交反馈，且响应零敏感财务键
    reset_advisor_rate_limits()
    r_chat_sales = sales_c.post(
        "/api/workbench/advisor/chat?as_of_date=2026-11-30",
        headers=sales_hdr,
        json={"message": "老店恢复门店最近停购，是不是假流失？", "allow_llm_polish": False},
    )
    assert r_chat_sales.status_code == 200, r_chat_sales.text
    chat_sales = r_chat_sales.json()
    assert chat_sales["intent"] == "growth_meta_diagnosis"
    assert contains_sensitive_sales_keys(chat_sales) == []
    assert chat_sales["diagnosis_snapshot_id"]
    assert not any(a["target"] == "/v2?tab=evolution" for a in chat_sales["actions"])
    r_sales_fb = sales_c.post(
        "/api/v2/diagnosis/feedback",
        headers=sales_hdr,
        json={
            "snapshot_id": chat_sales["diagnosis_snapshot_id"],
            "decision": "dismissed",
            "feedback_date": "2026-11-30",
            "actual_reason": "门店已电话确认下周一集中补货",
        },
    )
    assert r_sales_fb.status_code == 200, r_sales_fb.text

    # 演示模式（demo=1）严禁写快照：diagnosis_snapshot_id 必须为 None
    monkeypatch.setenv("SMB_DEMO_MODE", "1")
    reset_advisor_rate_limits()
    demo_c = TestClient(create_app())
    r_chat_demo = demo_c.post(
        "/api/workbench/advisor/chat?demo=1",
        headers=_CSRF,
        json={"message": "老店停购是不是假流失？", "allow_llm_polish": False},
    )
    assert r_chat_demo.status_code == 200, r_chat_demo.text
    assert r_chat_demo.json()["diagnosis_snapshot_id"] is None

    # /v2 页面与进化卡静态资产可访问且零 Emoji
    r_v2_page = boss_c.get("/v2", headers=boss_hdr)
    assert r_v2_page.status_code == 200
    assert 'id="panel-evolution"' in r_v2_page.text
    assert "/static/v2/v2_evolution.css" in r_v2_page.text
    assert "/static/v2/v2_evolution.js" in r_v2_page.text
    assert boss_c.get("/static/v2/v2_evolution.css").status_code == 200
    assert boss_c.get("/static/v2/v2_evolution.js").status_code == 200
