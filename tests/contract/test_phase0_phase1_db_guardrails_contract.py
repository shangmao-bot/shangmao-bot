"""Phase 0 + Phase 1 真实 PostgreSQL 16 护栏与黄金快照契约测试。

覆盖核心回归：
1. 迁移 0031 残次仓不可售 DB CHECK 约束 + tabular_importer 自动纠正与 ON CONFLICT 自愈；
2. 管理员强踢/重置密码同步作废 `sys_api_tokens`（PAT 级联吊销）；
3. 本地隐私脱敏 `sanitize_single_prompt` 覆盖 `staff1Name`/`开单人`/`std_sales_order_actors`、
   零宽字符与多样分隔符，同时在 `sales` 角色下不越权报错；
4. 自学习飞轮四道门禁二次验真、乐观锁 CAS、禁止回滚锚点自指向、含敏感字段拦截；
5. 本体事件日志 `record_and_apply` 严格幂等 + `rebuild_projection` 遇数据库异常 Fail-Closed；
6. 调度器 `SchedulerRuntime` 使用 AUTOCOMMIT 持咨询锁（pg_stat_activity 严禁 idle in transaction）；
7. 核心财务驾驶舱黄金快照：GP1 毛利率分母使用已核成本销额，且忽略 pending/rejected 退货。
"""

from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError, OperationalError

from shangmao.api.app import create_app
from shangmao.api.cockpit_queries import CockpitFilters
from shangmao.api.cockpit_queries_l23 import query_finance
from shangmao.auth.api_tokens import create_personal_api_token
from shangmao.auth.service import admin_reset_user_password, create_user_account
from shangmao.auth.sessions import create_session
from shangmao.auth.viewer import ViewerContext
from shangmao.diagnosis.flywheel_store import (
    _persist_learning_proposal,
    approve_learning_proposal_db,
)
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.modules.sanitizer import sanitize_single_prompt
from shangmao.ontology.event_log import OntologyEvent, rebuild_projection, record_and_apply
from shangmao.scheduler.runtime import SchedulerRuntime
from tests.conftest import RoleSession, Seed

pytestmark = pytest.mark.contract


def test_0031_damaged_warehouse_db_constraint_and_importer_heal(
    seed: Seed, as_role: RoleSession
) -> None:
    """0031 约束严禁 damaged 仓 is_sellable=true；导入器必须自动转不可售并在冲突时自愈。"""
    t = seed.tenant_id

    # 1) DB CHECK 约束直接拦住 damaged + is_sellable=TRUE
    with seed.session() as s:
        with pytest.raises(IntegrityError):
            s.execute(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                    " VALUES (:t, '非法可售残次仓', 'damaged', TRUE)"
                ),
                {"t": t},
            )
            s.flush()
        s.rollback()

    # 2) 先预埋历史误标 main/true 的同名仓，再经导入器以 damaged 导入 -> 必须自愈为 damaged/false
    with seed.session() as s:
        s.execute(
            text(
                "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                " VALUES (:t, '退货残次隔离仓', 'main', TRUE)"
            ),
            {"t": t},
        )
        s.commit()

    pkg = StandardPackage(
        tenant_id=t,
        data_cutoff_at="2026-11-30T00:00:00+08:00",
        exporter_name="test_guardrail",
        batch_hash=f"b-{uuid.uuid4().hex[:12]}",
        tables={
            "warehouses": [
                # 故意传入 is_sellable=True 检验导入器强制纠偏
                {"name": "退货残次隔离仓", "warehouse_type": "damaged", "is_sellable": True},
                {"name": "纯虚拟汇总仓", "warehouse_type": "virtual", "is_sellable": True},
            ]
        },
    )
    with as_role(t, "boss-1", "boss") as s:
        import_package(s, pkg)

    with as_role(t, "boss-1", "boss") as s:
        rows = {
            str(r["name"]): (str(r["warehouse_type"]), bool(r["is_sellable"]))
            for r in s.execute(
                text(
                    "SELECT name, warehouse_type, is_sellable FROM std_warehouses"
                    " WHERE tenant_id = :t"
                ),
                {"t": t},
            )
            .mappings()
            .all()
        }
    assert rows["退货残次隔离仓"] == ("damaged", False)
    assert rows["纯虚拟汇总仓"] == ("virtual", False)


def test_admin_reset_and_force_logout_revoke_api_tokens(
    seed: Seed,
    as_role: RoleSession,
    app_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-6: 重置密码与强制下线必须同步吊销 sys_api_tokens（PAT 级联作废）。"""
    t = seed.tenant_id
    with as_role(t, "boss-1", "boss") as s:
        boss = create_user_account(
            s,
            tenant_id=t,
            username="boss_pat_admin",
            display_name="老板甲",
            role="boss",
            password="StrongPassword#2026A",
        )
        staff = create_user_account(
            s,
            tenant_id=t,
            username="ops_pat_target",
            display_name="运营乙",
            role="ops",
            password="StrongPassword#2026B",
        )
        staff_pk = staff.user_pk
        boss_pk = boss.user_pk

    # 签发 1 号 PAT + 1 个会话，然后管理员重置密码 -> 两者均被吊销
    tok1_id, _, _ = create_personal_api_token(
        tenant_id=t, user_pk=staff_pk, label="mcp-reset-test", engine=app_engine
    )
    create_session(tenant_id=t, user_pk=staff_pk, engine=app_engine)

    with as_role(t, "boss-1", "boss") as s:
        _, rev_sess = admin_reset_user_password(
            s,
            tenant_id=t,
            user_pk=staff_pk,
            new_password="NewStrongPassword#2026C",
        )
        assert rev_sess >= 1

    with as_role(t, "boss-1", "boss") as s:
        t1 = (
            s.execute(
                text(
                    "SELECT revoked_at, revoked_reason FROM sys_api_tokens"
                    " WHERE tenant_id = :t AND token_id = :tid"
                ),
                {"t": t, "tid": tok1_id},
            )
            .mappings()
            .one()
        )
        assert t1["revoked_at"] is not None
        assert t1["revoked_reason"] == "admin_password_reset"

    # 签发 2 号 PAT，走 HTTP POST /api/admin/users/{pk}/revoke-sessions -> PAT 同步吊销
    tok2_id, _, _ = create_personal_api_token(
        tenant_id=t, user_pk=staff_pk, label="mcp-kick-test", engine=app_engine
    )
    boss_sid, boss_cookie = create_session(tenant_id=t, user_pk=boss_pk, engine=app_engine)
    assert boss_sid

    monkeypatch.setenv("SMB_ENVIRONMENT", "test")
    app = create_app()
    client = TestClient(app)
    client.cookies.set("smb_session", boss_cookie)
    resp = client.post(
        f"/api/admin/users/{staff_pk}/revoke-sessions",
        headers={"X-SMB-CSRF": "1"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True

    with as_role(t, "boss-1", "boss") as s:
        t2 = (
            s.execute(
                text(
                    "SELECT revoked_at, revoked_reason FROM sys_api_tokens"
                    " WHERE tenant_id = :t AND token_id = :tid"
                ),
                {"t": t, "tid": tok2_id},
            )
            .mappings()
            .one()
        )
        assert t2["revoked_at"] is not None
        assert t2["revoked_reason"] == "admin_force_logout"


def test_sanitizer_masks_all_salesperson_fields_and_respects_sales_rls(
    seed: Seed, as_role: RoleSession
) -> None:
    """P1-3 (N5): 脱敏器须覆盖 staff1Name/开单人/std_sales_order_actors 且 sales 岗位不越权报错。"""
    t = seed.tenant_id
    with seed.session() as s:
        bid = int(
            s.execute(
                text(
                    "INSERT INTO sync_batches"
                    " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                    " VALUES (:t, '2026-11-30T00:00:00+08:00', 'zhoupu', :h) RETURNING batch_id"
                ),
                {"t": t, "h": f"san-{uuid.uuid4().hex[:10]}"},
            ).scalar_one()
        )
        cid = int(
            s.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '华东示范便利店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        oid = int(
            s.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, order_status, batch_id)"
                    " VALUES (:t, 'SO-SAN-01', '2026-11-05', '2026-11-05T10:00:00+08:00',"
                    "  :cid, :cid, 'confirmed', :bid) RETURNING order_id"
                ),
                {"t": t, "cid": cid, "bid": bid},
            ).scalar_one()
        )
        s.execute(
            text(
                "INSERT INTO raw_documents (tenant_id, batch_id, doc_type, payload)"
                " VALUES (:t, :bid, 'sales_orders', CAST(:pl AS jsonb))"
            ),
            {
                "t": t,
                "bid": bid,
                "pl": json.dumps(
                    {
                        "doc_no": "SO-SAN-01",
                        "staff1Name": "王明远",
                        "开单人": "李建国",
                    },
                    ensure_ascii=False,
                ),
            },
        )
        s.execute(
            text(
                "INSERT INTO std_sales_order_actors"
                " (tenant_id, order_id, salesman_ref, creator_ref, import_batch_id)"
                " VALUES (:t, :oid, '张志强', '赵大勇', :bid)"
            ),
            {"t": t, "oid": oid, "bid": bid},
        )
        s.execute(
            text(
                "INSERT INTO std_assignments"
                " (tenant_id, customer_id, rep_user_id, valid_from,"
                "  assignment_source, import_batch_id)"
                " VALUES (:t, :cid, 'sales-rep-1', '2026-01-01', 'erp_master', :bid)"
            ),
            {"t": t, "cid": cid, "bid": bid},
        )
        s.commit()

    probe = (
        "请分析华东示范便利店的订单：业务员王明远、开单人李建国、"
        "跟单张志强、审核赵大勇，联系电话 138\u200b1234\u200b5678，"
        "另一号码 139—8765—4321。"
    )

    # boss 视角：8 键 raw_documents + std_sales_order_actors + 零宽/破折号手机号全部脱敏
    boss_viewer = ViewerContext(tenant_id=t, user_id="boss-1", role="boss", is_demo=False)
    with as_role(t, "boss-1", "boss") as s:
        res_boss = sanitize_single_prompt(s, boss_viewer, probe)
    for secret in ("华东示范便利店", "王明远", "李建国", "张志强", "赵大勇", "13812345678", "139"):
        assert secret not in res_boss.redacted_text, (
            f"boss 脱敏泄漏 {secret!r}: {res_boss.redacted_text}"
        )

    # sales 视角：绝不因访问被 REVOKE 的 std_sales_order_actors 抛 SanitizerLoadError
    sales_viewer = ViewerContext(tenant_id=t, user_id="sales-rep-1", role="sales", is_demo=False)
    with as_role(t, "sales-rep-1", "sales") as s:
        res_sales = sanitize_single_prompt(s, sales_viewer, probe)
    assert "13812345678" not in res_sales.redacted_text
    assert "华东示范便利店" not in res_sales.redacted_text


def test_flywheel_approval_enforces_gates_cas_and_hygiene(
    seed: Seed, as_role: RoleSession
) -> None:
    """N1/N2: 审批提案必须二次核验四道门禁、敏感键与乐观锁 CAS，禁止回滚锚点自指向。"""
    t = seed.tenant_id

    with as_role(t, "boss-1", "boss") as s:
        # 案例 1: gate_2=False 企图绕过审批 -> 必须 ValueError
        _persist_learning_proposal(
            s,
            t,
            proposal_id="prop-bad-gate",
            proposal_kind="threshold_tuning",
            skill_id="churn_4ledger_attribution",
            source_version="v1.0.0",
            target_version="v1.0.1",
            title="未过门禁提案",
            plain_summary="测试拦截",
            backtest_run_id=None,
            payload={"overdue_gap_multiplier": 1.8},
            gate_results={
                "gate_1_sample_and_improvement": True,
                "gate_2_regression_zero_break": False,
                "gate_3_safety_and_desensitized": True,
                "gate_4_human_approval": False,
            },
            status="pending_human_promotion",
        )
        with pytest.raises(ValueError, match=r"门禁|gate"):
            approve_learning_proposal_db(
                s, t, "prop-bad-gate", approved_by="boss-1", role="boss"
            )

        # 案例 2: payload 夹带敏感财务键 unit_cost_cents -> 必须拦截
        _persist_learning_proposal(
            s,
            t,
            proposal_id="prop-sensitive",
            proposal_kind="threshold_tuning",
            skill_id="churn_4ledger_attribution",
            source_version="1.0.0",
            target_version="1.0.2",
            title="含敏感字段提案",
            plain_summary="测试拦截",
            backtest_run_id=None,
            payload={"overdue_gap_multiplier": 1.8, "unit_cost_cents": 500},
            gate_results={
                "gate_1_sample_and_improvement": True,
                "gate_2_regression_zero_break": True,
                "gate_3_safety_and_desensitized": True,
                "gate_4_human_promotion": "pending_human_promotion",
            },
            status="pending_human_promotion",
        )
        with pytest.raises(ValueError, match=r"敏感|脱敏"):
            approve_learning_proposal_db(
                s, t, "prop-sensitive", approved_by="boss-1", role="boss"
            )

        # 案例 3: 过期的 source_version（乐观锁 CAS 冲突）-> 必须拦截
        s.execute(
            text(
                "INSERT INTO diag_skill_policy_versions"
                " (tenant_id, skill_id, version, is_active, params_json, approved_by, approved_at)"
                " VALUES (:t, 'churn_4ledger_attribution', 'v2.0.0', TRUE,"
                "  '{\"overdue_gap_multiplier\": 1.8}'::jsonb, 'boss-1', now())"
            ),
            {"t": t},
        )
        _persist_learning_proposal(
            s,
            t,
            proposal_id="prop-stale-cas",
            proposal_kind="threshold_tuning",
            skill_id="churn_4ledger_attribution",
            source_version="v1.0.0",  # 已过期！当前 active 为 v2.0.0
            target_version="v2.0.1",
            title="过期基线提案",
            plain_summary="测试 CAS 拦截",
            backtest_run_id=None,
            payload={"overdue_gap_multiplier": 1.9},
            gate_results={
                "gate_1_sample_and_improvement": True,
                "gate_2_regression_zero_break": True,
                "gate_3_safety_and_desensitized": True,
                "gate_4_human_promotion": "pending_human_promotion",
            },
            status="pending_human_promotion",
        )
        with pytest.raises(ValueError, match=r"过期|CAS|基线|版本"):
            approve_learning_proposal_db(
                s, t, "prop-stale-cas", approved_by="boss-1", role="boss"
            )

        # 案例 4: target_version == active version（禁止回滚锚点自指向）-> 必须拦截
        _persist_learning_proposal(
            s,
            t,
            proposal_id="prop-self-anchor",
            proposal_kind="threshold_tuning",
            skill_id="churn_4ledger_attribution",
            source_version="v2.0.0",
            target_version="v2.0.0",
            title="同名版本自覆盖提案",
            plain_summary="测试拦截",
            backtest_run_id=None,
            payload={"overdue_gap_multiplier": 1.9},
            gate_results={
                "gate_1_sample_and_improvement": True,
                "gate_2_regression_zero_break": True,
                "gate_3_safety_and_desensitized": True,
                "gate_4_human_promotion": "pending_human_promotion",
            },
            status="pending_human_promotion",
        )
        with pytest.raises(ValueError, match=r"相同|覆盖|锚点|版本"):
            approve_learning_proposal_db(
                s, t, "prop-self-anchor", approved_by="boss-1", role="boss"
            )


def test_ontology_event_idempotency_and_rebuild_fail_closed(
    seed: Seed, as_role: RoleSession, tmp_path: Path
) -> None:
    """N6/N7: record_and_apply 重复提交严格幂等；rebuild_projection 遇 DB 异常必须 Fail-Closed。"""
    t = seed.tenant_id
    log_path = tmp_path / "events.jsonl"
    ev = OntologyEvent(
        event_id=f"ev-{uuid.uuid4().hex[:10]}",
        tenant_id=t,
        event_type="UPSERT_PARTY",
        actor="boss-1",
        occurred_at=datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc).isoformat(),
        evidence_ref="contract-test",
        payload={"party_kind": "supplier", "party_code": "SUP-01", "name": "示范饮品厂"},
    )

    with as_role(t, "boss-1", "boss") as s:
        record_and_apply(s, log_path, ev)
        # 相同 event_id 再次调用：必须幂等返回且不重复追加 events.jsonl
        record_and_apply(s, log_path, ev)
        cnt = int(
            s.scalar(
                text("SELECT COUNT(*) FROM ont_events WHERE tenant_id = :t AND event_id = :eid"),
                {"t": t, "eid": ev.event_id},
            )
            or 0
        )
    assert cnt == 1
    assert len(log_path.read_text(encoding="utf-8").strip().splitlines()) == 1

    # Fail-Closed: 若检查 ont_events 时发生 SQLAlchemyError，绝不允许清空 ont_* 投影
    class _BrokenSession:
        def begin_nested(self) -> Any:
            raise OperationalError("SELECT 1", {}, Exception("simulated db disconnect"))

    with pytest.raises(RuntimeError, match="安全阻断"):
        rebuild_projection(_BrokenSession(), t, [], force=False)  # type: ignore[arg-type]


def test_scheduler_advisory_lock_uses_autocommit_no_idle_in_transaction(
    admin_engine: Engine, app_engine: Engine
) -> None:
    """N8: 调度器咨询锁连接必须 AUTOCOMMIT（state != 'idle in transaction'），互斥生效。"""
    lock_key = 900_000_000 + (uuid.uuid4().int % 1_000_000)
    rt1 = SchedulerRuntime(enabled=True, engine=app_engine, advisory_lock_key=lock_key)
    rt2 = SchedulerRuntime(enabled=True, engine=app_engine, advisory_lock_key=lock_key)
    try:
        assert rt1._try_acquire_advisory_lock() == "acquired"
        assert rt1.lock_held is True
        # 第二个 worker 看到 held_by_other 而非 db_error
        assert rt2._try_acquire_advisory_lock() == "held_by_other"

        # 核查 pg_stat_activity：持有该 advisory lock 的连接绝不能处于 idle in transaction
        assert rt1._lock_conn is not None
        pid = int(rt1._lock_conn.execute(text("SELECT pg_backend_pid()")).scalar_one())
        with admin_engine.connect() as conn:
            state = conn.execute(
                text("SELECT state FROM pg_stat_activity WHERE pid = :pid"),
                {"pid": pid},
            ).scalar_one()
        assert state == "idle", f"咨询锁连接不应停留在事务中，实际 state={state!r}"
    finally:
        rt1._release_advisory_lock()
        rt2._release_advisory_lock()


def test_finance_cockpit_gp1_margin_denominator_and_return_status_golden_snapshot(
    seed: Seed, as_role: RoleSession
) -> None:
    """Phase 1 核心经营口径黄金快照：GP1 毛利率分母使用已核成本销额，严禁混入未确认/驳回退货。"""
    t = seed.tenant_id
    with seed.session() as s:
        cid = int(
            s.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:t, '黄金校验超市', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        pid = int(
            s.execute(
                text(
                    "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                    " VALUES (:t, 'SKU-GOLD-1', '黄金检验饮品', '饮料') RETURNING product_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        # 绑定本体维度节点，覆盖 cockpit_queries_l23.py:311-331 维度毛利率计算路径
        s.execute(
            text(
                "INSERT INTO ont_dimensions (tenant_id, dim_key, name, target_entity_type)"
                " VALUES (:t, 'route', '线路', 'customer')"
            ),
            {"t": t},
        )
        s.execute(
            text(
                "INSERT INTO ont_dimension_nodes"
                " (tenant_id, node_key, dim_key, code, name)"
                " VALUES (:t, 'route:R01', 'route', 'R01', '城东一线')"
            ),
            {"t": t},
        )
        canon_key = str(
            s.execute(
                text(
                    "SELECT canonical_key FROM v_canonical_customers"
                    " WHERE tenant_id = :t AND customer_id = :cid"
                ),
                {"t": t, "cid": cid},
            ).scalar_one()
        )
        s.execute(
            text(
                "INSERT INTO ont_entity_dimension_bindings"
                " (tenant_id, binding_key, entity_type, entity_key, dim_key, node_key, valid_from)"
                " VALUES (:t, :bk, 'customer', :ek, 'route', 'route:R01', '2026-01-01')"
            ),
            {"t": t, "bk": f"b:{cid}:route", "ek": canon_key},
        )

        # 销售 1000 元（100,000 分），成本 600 元（60,000 分）-> GP1 = 400 元，GP1 毛利率 = 40.0%
        bid = int(
            s.execute(
                text(
                    "INSERT INTO sync_batches"
                    " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                    " VALUES (:t, '2026-11-30T00:00:00+08:00', 'gold_test', :h) RETURNING batch_id"
                ),
                {"t": t, "h": f"gold-{uuid.uuid4().hex[:10]}"},
            ).scalar_one()
        )
        oid = int(
            s.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, order_status, batch_id)"
                    " VALUES (:t, 'SO-GOLD-1', '2026-11-10', '2026-11-10T10:00:00+08:00',"
                    "  :cid, :cid, 'confirmed', :bid) RETURNING order_id"
                ),
                {"t": t, "cid": cid, "bid": bid},
            ).scalar_one()
        )
        s.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents, is_free_gift)"
                " VALUES (:t, :oid, :pid, '箱', 10, 10000, '箱', 10, 6000, FALSE)"
            ),
            {"t": t, "oid": oid, "pid": pid},
        )

        # 2 张退货单：confirmed 500 元（计入净销）、rejected 300 元（绝不扣减）
        for doc_no, status, qty in (
            ("RT-CONF-1", "confirmed", 5),
            ("RT-REJ-1", "rejected", 3),
        ):
            rid = int(
                s.execute(
                    text(
                        "INSERT INTO std_returns"
                        " (tenant_id, doc_no, business_date, posted_at, customer_id,"
                        "  return_status, batch_id)"
                        " VALUES (:t, :doc, '2026-11-15', '2026-11-15T10:00:00+08:00',"
                        "  :cid, :st, :bid) RETURNING return_id"
                    ),
                    {"t": t, "doc": doc_no, "cid": cid, "st": status, "bid": bid},
                ).scalar_one()
            )
            s.execute(
                text(
                    "INSERT INTO std_return_lines"
                    " (tenant_id, return_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty, is_free_gift)"
                    " VALUES (:t, :rid, :pid, '箱', :q, 10000, '箱', :q, FALSE)"
                ),
                {"t": t, "rid": rid, "pid": pid, "q": qty},
            )
        for bdate in ("2026-11-10", "2026-11-15"):
            s.execute(
                text(
                    "INSERT INTO sync_batch_coverage"
                    " (tenant_id, batch_id, domain, business_date, status)"
                    " VALUES (:t, :bid, 'returns', :bd, 'complete')"
                ),
                {"t": t, "bid": bid, "bd": bdate},
            )
        s.commit()

    viewer = ViewerContext(tenant_id=t, user_id="boss-1", role="boss", is_demo=False)
    filters = CockpitFilters(
        period_start=date(2026, 11, 1).isoformat(),
        period_end=date(2026, 12, 1).isoformat(),
        as_of_date=date(2026, 11, 30).isoformat(),
        dim_key="route",
    )
    with as_role(t, "boss-1", "boss") as s:
        env = query_finance(s, viewer, filters)

    data = env.data
    kpi = data["kpi"]
    # 净销售额 = 1000 - 500 = 500 元（50,000 分），rejected 300 元绝不扣减
    assert kpi["gross_sales_cents"] == 100000
    assert kpi["returns_cents"] == 50000
    assert kpi["net_sales_cents"] == 50000
    assert kpi["gross_profit_one_cents"] == 40000
    assert kpi["gross_margin_one_pct"] == pytest.approx(40.0)

    # 维度毛利表：GP1 毛利率 = 40000 / 100000 = 40.0%（绝非旧 bug 的 40000 / 50000 = 80.0%）
    dim_rows = data["dimension_margins"]
    assert len(dim_rows) == 1
    r01 = dim_rows[0]
    assert r01["node_code"] == "R01"
    assert r01["net_sales_cents"] == 50000
    assert r01["gross_profit_one_cents"] == 40000
    assert r01["gross_margin_one_pct"] == pytest.approx(40.0)

    # 再插入一条 pending 待核退货单 -> 财务看板应 Fail-Closed 将净销/退货置 None 锁定
    with seed.session() as s:
        rid_p = int(
            s.execute(
                text(
                    "INSERT INTO std_returns"
                    " (tenant_id, doc_no, business_date, posted_at, customer_id,"
                    "  return_status, batch_id)"
                    " VALUES (:t, 'RT-PEND-1', '2026-11-15', '2026-11-15T10:00:00+08:00',"
                    "  :cid, 'pending', :bid) RETURNING return_id"
                ),
                {"t": t, "cid": cid, "bid": bid},
            ).scalar_one()
        )
        s.execute(
            text(
                "INSERT INTO std_return_lines"
                " (tenant_id, return_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, is_free_gift)"
                " VALUES (:t, :rid, :pid, '箱', 2, 10000, '箱', 2, FALSE)"
            ),
            {"t": t, "rid": rid_p, "pid": pid},
        )
        s.commit()

    with as_role(t, "boss-1", "boss") as s:
        env_pending = query_finance(s, viewer, filters)
    assert env_pending.data["kpi"]["net_sales_cents"] is None
    assert env_pending.data["kpi"]["returns_cents"] is None
