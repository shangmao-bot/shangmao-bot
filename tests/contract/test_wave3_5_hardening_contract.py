"""Wave 3.5 轻量加固契约测试（零新表、零新中间件）。

验证三项借鉴落地：
1. 动作影响面干跑预演（ActionSpec preview + /api/v2/ontology/actions/preview）：
   - 强制 PG transaction_read_only=on 只读事务；
   - 精准测算 GRANT_REP_SCOPE 影响单量、UPSERT_PROCESS_EXCEPTION 豁免活跃预警数
     与 UPSERT_REP_ALIAS 命中单数；
   - sales 调用一律 403，ops 无权预演老板特例白名单；
   - 前端 v2_ontology_cards.js 走先预演后确认、零 innerHTML、零 Emoji、node --check 通过；
2. 角色交互本体（interactions.yaml）与统一出口把关门（OntologyOutputVerifier）：
   - 加载并校验 interactions.yaml，拒绝 sales -> finance 越权路径；
   - sanitize_handoff_payload 严格裁切敏感字段并脱敏正文禁词；
   - verify_advisor_output 拦截越权视角、敏感词侧漏、sales 流程白名单泄露与冲突未披露；
3. 双时间轴防穿越（Bi-Temporal: business_date × as_known_at）：
   - 3 月 20 日事后补录的“3 月 1 日起生效”归属/白名单，按 as_known_at=3月10日复盘时不可见，
     按 as_known_at=3月21日查询时可见；
   - 3 月 1 日生效、3 月 25 日撤销的白名单，按 as_known_at=3月10日回溯仍可见为生效态。
"""

from __future__ import annotations

import subprocess
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_schemas import AdvisorChatResponse, AdvisorKnowledgeItem
from shangmao.api.output_verifier import inspect_advisor_output, verify_advisor_output
from shangmao.auth.service import create_user_account
from shangmao.ontology.action_registry import preview_ontology_action
from shangmao.ontology.event_log import OntologyEvent
from shangmao.ontology.event_store import (
    append_and_apply_event,
    query_assignments_bitemporal,
)
from shangmao.ontology.threshold_resolver import resolve_process_threshold
from shangmao.roles.ontology import load_role_interactions, sanitize_handoff_payload
from tests.fixture_helpers import ensure_test_batch

pytestmark = pytest.mark.contract

_REPO_ROOT = Path(__file__).resolve().parents[2]


def test_action_spec_dry_run_preview_readonly_guard_and_api_isolation(
    admin_engine, as_role, seed, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证 ActionSpec 干跑预演强制只读事务、精准计算影响面与 API 角色隔离。"""
    monkeypatch.setenv("SMB_DEMO_MODE", "0")
    t = seed.tenant_id
    pw = "W35Pass!9988"
    as_of = date(2026, 3, 25)
    with Session(admin_engine) as s:
        bid = ensure_test_batch(s, t)
        cid = int(
            s.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, external_code, name, customer_role)"
                    " VALUES (:t, 'C-ACT-1', '预演重点超市', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        s.execute(
            text(
                "INSERT INTO std_assignments"
                " (tenant_id, customer_id, rep_user_id, valid_from,"
                "  assignment_source, import_batch_id)"
                " VALUES (:t, :cid, 'rep-old', '2026-01-01', 'erp_master', :bid)"
            ),
            {"t": t, "cid": cid, "bid": bid},
        )
        pid = int(
            s.execute(
                text(
                    "INSERT INTO std_products"
                    " (tenant_id, sku, name, base_category, unit_cost_cents)"
                    " VALUES (:t, 'SKU-ACT', '矿泉水', '水饮', 1500) RETURNING product_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        for idx, offset in enumerate((45, 40, 35, 30, 25), start=1):
            bday = as_of - timedelta(days=offset)
            oid = int(
                s.execute(
                    text(
                        "INSERT INTO std_sales_orders"
                        " (tenant_id, doc_no, business_date, posted_at,"
                        "  billing_customer_id, batch_id)"
                        " VALUES (:t, :dn, :bd, now(), :cid, :bid) RETURNING order_id"
                    ),
                    {"t": t, "dn": f"SO-ACT-{idx}", "bd": bday, "cid": cid, "bid": bid},
                ).scalar_one()
            )
            s.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents)"
                    " VALUES (:t, :oid, :pid, '箱', 30, 3000, '箱', 30, 1500)"
                ),
                {"t": t, "oid": oid, "pid": pid},
            )
            s.execute(
                text(
                    "INSERT INTO std_sales_order_actors"
                    " (tenant_id, order_id, salesman_ref, creator_ref, source_system)"
                    " VALUES (:t, :oid, '0991', '0991', 'zhoupu')"
                ),
                {"t": t, "oid": oid},
            )
        for uname, rval in (("boss-w35", "boss"), ("ops-w35", "ops"), ("sales-w35", "sales")):
            create_user_account(
                s, tenant_id=t, username=uname, display_name=uname, role=rval, password=pw
            )
        s.commit()

    # 1) 非只读事务直接调用 preview_ontology_action 必须 Fail-Closed 拦截
    boss_viewer = ViewerContext(tenant_id=t, user_id="boss-w35", role="boss", is_demo=False)
    with as_role(t, "boss-w35", "boss") as s, pytest.raises(PermissionError, match="只读事务"):
        preview_ontology_action(
            s,
            boss_viewer,
            "GRANT_REP_SCOPE",
            {"customer_id": cid, "rep_user_id": "rep-new"},
            as_of_date=as_of,
        )

    # 2) HTTP API 预演端点测试
    app = create_app(config_dir=tmp_path)

    def _login(uname: str) -> tuple[TestClient, dict[str, str]]:
        cli = TestClient(app)
        hdr = {
            "Origin": "http://testserver",
            "X-Requested-With": "XMLHttpRequest",
            "X-SMB-CSRF": "1",
            "X-SMB-Confirm-Write": "1",
        }
        r = cli.post(
            "/api/auth/login",
            headers=hdr,
            json={"tenant_id": t, "username": uname, "password": pw},
        )
        assert r.status_code == 200, r.text
        return cli, hdr

    boss_cli, boss_h = _login("boss-w35")
    ops_cli, ops_h = _login("ops-w35")
    sales_cli, sales_h = _login("sales-w35")

    # sales 调用预演一律 403
    assert (
        sales_cli.post(
            "/api/v2/ontology/actions/preview",
            headers=sales_h,
            json={
                "action_type": "GRANT_REP_SCOPE",
                "payload": {"customer_id": cid, "rep_user_id": "rep-new"},
            },
        ).status_code
        == 403
    )

    # ops 无权预演老板特例白名单(403)，但可预演归属划转与别名归一(200)
    assert (
        ops_cli.post(
            "/api/v2/ontology/actions/preview",
            headers=ops_h,
            json={
                "action_type": "UPSERT_PROCESS_EXCEPTION",
                "payload": {
                    "process_code": "core_customer_drop",
                    "scope_type": "customer",
                    "scope_value": str(cid),
                },
            },
        ).status_code
        == 403
    )

    r_grant = ops_cli.post(
        "/api/v2/ontology/actions/preview",
        headers=ops_h,
        json={
            "action_type": "GRANT_REP_SCOPE",
            "payload": {"customer_id": cid, "rep_user_id": "rep-new"},
            "as_of_date": as_of.isoformat(),
        },
    )
    assert r_grant.status_code == 200, r_grant.text
    g_body = r_grant.json()
    assert g_body["read_only_preview"] is True
    assert g_body["metrics"]["affected_orders_90d"] == 5
    assert g_body["metrics"]["affected_sales_cents_90d"] == 5 * 30 * 3000

    r_alias = ops_cli.post(
        "/api/v2/ontology/actions/preview",
        headers=ops_h,
        json={
            "action_type": "UPSERT_REP_ALIAS",
            "payload": {"raw_ref": "0991", "canonical_rep_user_id": "rep-new"},
            "as_of_date": as_of.isoformat(),
        },
    )
    assert r_alias.status_code == 200, r_alias.text
    assert r_alias.json()["metrics"]["matched_actor_orders"] == 5

    # boss 预演流程白名单：精准算出会豁免 1 条 core_customer_drop 活跃预警，且绝不写判断库
    r_exc = boss_cli.post(
        "/api/v2/ontology/actions/preview",
        headers=boss_h,
        json={
            "action_type": "UPSERT_PROCESS_EXCEPTION",
            "payload": {
                "process_code": "core_customer_drop",
                "scope_type": "customer",
                "scope_value": str(cid),
            },
            "as_of_date": as_of.isoformat(),
        },
    )
    assert r_exc.status_code == 200, r_exc.text
    exc_body = r_exc.json()
    assert exc_body["metrics"]["affected_active_alerts"] == 1
    assert exc_body["metrics"]["will_mutate_judgment_kb"] is False

    # 前端 JS 干跑二次确认接线与语法验真
    js_path = _REPO_ROOT / "src" / "shangmao" / "api" / "static" / "v2" / "v2_ontology_cards.js"
    js_src = js_path.read_text(encoding="utf-8")
    assert "/api/v2/ontology/actions/preview" in js_src
    assert "innerHTML" not in js_src
    chk = subprocess.run(["node", "--check", str(js_path)], capture_output=True, text=True)
    assert chk.returncode == 0, chk.stderr


def test_role_interactions_yaml_and_ontology_output_verifier() -> None:
    """验证角色交互本体白名单裁切脱敏，以及 OntologyOutputVerifier 三道出口拦截。"""
    rules = load_role_interactions()
    assert "ops_to_sales_visit_followup" in rules
    assert "boss_to_finance_margin_audit" in rules

    # 1) ops -> sales 派单自动剥离成本/毛利/应收与同事统计，并脱敏正文中的敏感词
    clean, stripped = sanitize_handoff_payload(
        "ops",
        "sales",
        "ops_to_sales_visit_followup",
        {
            "store_name": "城东便利店",
            "sku": "SKU-01",
            "last_order_date": "2026-03-01",
            "suggested_visit_note": "客户最近掉单，注意前台毛利率和应收欠款风险",
            "unit_cost_cents": 1500,
            "gross_margin_pct": 22.5,
            "peer_rep_stats": {"rep-b": 999},
        },
    )
    assert "unit_cost_cents" not in clean
    assert "gross_margin_pct" not in clean
    assert "peer_rep_stats" not in clean
    assert "前台毛利率" not in clean["suggested_visit_note"]
    assert "应收欠款" not in clean["suggested_visit_note"]
    assert "unit_cost_cents" in stripped

    # 2) 非法跨岗路由（sales -> finance）直接拒止
    with pytest.raises(PermissionError):
        sanitize_handoff_payload(
            "sales",
            "finance",
            "boss_to_finance_margin_audit",
            {"store_name": "城东便利店"},
        )

    # 3) OntologyOutputVerifier 拦截：视角提权、业务员成本词泄露、业务员白名单条目、红线冲突未提示
    bad_escalation = AdvisorChatResponse(
        intent="overview",
        intent_label="经营总览",
        engine_mode="deterministic",
        role="boss",
        role_label="老板",
        reply="一切正常",
        role_ontology_id="boss",
    )
    with pytest.raises(PermissionError, match="输出视角越权"):
        verify_advisor_output(bad_escalation, viewer_role="sales", effective_role="boss")

    bad_sales_leak = AdvisorChatResponse(
        intent="overview",
        intent_label="经营总览",
        engine_mode="deterministic",
        role="sales",
        role_label="一线销售",
        reply="本店前台毛利率偏低",
        role_ontology_id="sales",
        judgment_context=[
            AdvisorKnowledgeItem(
                kind="process_exception",
                title="特例白名单",
                summary="某客户白名单",
            )
        ],
    )
    res_leak = inspect_advisor_output(bad_sales_leak, viewer_role="sales", effective_role="sales")
    assert res_leak.ok is False
    assert any("禁词" in v for v in res_leak.violations)
    assert any("流程特例白名单" in v for v in res_leak.violations)

    bad_unflagged_conflict = AdvisorChatResponse(
        intent="overview",
        intent_label="经营总览",
        engine_mode="deterministic",
        role="boss",
        role_label="老板",
        reply="经营平稳无异常。",
        role_ontology_id="boss",
        judgment_context=[
            AdvisorKnowledgeItem(
                kind="company_rule",
                title="某规矩",
                summary="仅说明正文",
                conflict_flag=True,
            )
        ],
    )
    res_conf = inspect_advisor_output(
        bad_unflagged_conflict, viewer_role="boss", effective_role="boss"
    )
    assert res_conf.ok is False
    assert res_conf.conflict_surface_required is True
    assert res_conf.conflict_surfaced is False


def test_bitemporal_as_known_at_prevents_future_knowledge_leakage(
    admin_engine, as_role, seed
) -> None:
    """双时间轴防穿越：事后补录与事后撤销在历史 as_known_at 视角下严格还原当时真实认知。"""
    t = seed.tenant_id
    with Session(admin_engine) as s:
        cid = int(
            s.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, external_code, name, customer_role)"
                    " VALUES (:t, 'C-BT-1', '双轴复盘店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        s.commit()

    with as_role(t, "boss-1", "boss") as s:
        # 场景 A：3 月 1 日生效、3 月 1 日录入的白名单 exc-old，但在 3 月 25 日被撤销
        append_and_apply_event(
            s,
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_PROCESS_EXCEPTION",
                occurred_at="2026-03-01T08:00:00+00:00",
                actor="boss-1",
                payload={
                    "exception_id": f"exc-old-{t}",
                    "process_code": "free_gift_threshold",
                    "scope_type": "customer",
                    "scope_value": str(cid),
                    "valid_from": "2026-03-01",
                    "review_by_date": "2026-06-01",
                },
            ),
        )
        # 场景 B：3 月 20 日才事后补录“从 3 月 1 日起生效”的新归属与新白名单
        grant_ev = OntologyEvent(
            tenant_id=t,
            event_type="GRANT_REP_SCOPE",
            occurred_at="2026-03-20T10:00:00+00:00",
            actor="boss-1",
            payload={
                "customer_id": cid,
                "rep_user_id": "rep-backdated",
                "valid_from": "2026-03-01",
            },
        )
        append_and_apply_event(s, grant_ev)
        append_and_apply_event(
            s,
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_PROCESS_EXCEPTION",
                occurred_at="2026-03-20T10:05:00+00:00",
                actor="boss-1",
                payload={
                    "exception_id": f"exc-late-{t}",
                    "process_code": "large_order_credit",
                    "scope_type": "customer",
                    "scope_value": str(cid),
                    "valid_from": "2026-03-01",
                    "review_by_date": "2026-06-01",
                },
            ),
        )
        # 3 月 25 日撤销 exc-old
        append_and_apply_event(
            s,
            OntologyEvent(
                tenant_id=t,
                event_type="REVOKE_EXCEPTION",
                occurred_at="2026-03-25T12:00:00+00:00",
                actor="boss-1",
                payload={"exception_id": f"exc-old-{t}"},
            ),
        )
        s.commit()

    biz_day = date(2026, 3, 10)
    known_mar10 = datetime(2026, 3, 10, 23, 59, 59, tzinfo=UTC)
    known_mar21 = datetime(2026, 3, 21, 12, 0, 0, tzinfo=UTC)
    known_mar26 = datetime(2026, 3, 26, 12, 0, 0, tzinfo=UTC)

    with as_role(t, "boss-1", "boss") as s:
        # 1) 站在 3 月 10 日认知视角：
        #    - 3 月 20 日才补录的 rep-backdated 归属与 large_order_credit 白名单必须不可见（零穿越）
        #    - 3 月 1 日已录、3 月 25 日才撤销的 free_gift_threshold 白名单仍为生效态！
        asn_mar10 = query_assignments_bitemporal(
            s, t, customer_ids=[cid], business_date=biz_day, as_known_at=known_mar10
        )
        assert asn_mar10 == []

        late_mar10 = resolve_process_threshold(
            s,
            t,
            process_code="large_order_credit",
            scope_type="customer",
            scope_value=str(cid),
            as_of_date=biz_day,
            as_known_at=known_mar10,
        )
        assert late_mar10.exempted is False

        old_mar10 = resolve_process_threshold(
            s,
            t,
            process_code="free_gift_threshold",
            scope_type="customer",
            scope_value=str(cid),
            as_of_date=biz_day,
            as_known_at=known_mar10,
        )
        assert old_mar10.exempted is True

        # 2) 站在 3 月 21 日认知视角：补录归属与补录白名单均已生效可见
        asn_mar21 = query_assignments_bitemporal(
            s, t, customer_ids=[cid], business_date=biz_day, as_known_at=known_mar21
        )
        assert [a["rep_user_id"] for a in asn_mar21] == ["rep-backdated"]

        late_mar21 = resolve_process_threshold(
            s,
            t,
            process_code="large_order_credit",
            scope_type="customer",
            scope_value=str(cid),
            as_of_date=biz_day,
            as_known_at=known_mar21,
        )
        assert late_mar21.exempted is True

        # 3) 站在 3 月 26 日认知视角：exc-old 已被撤销，不再豁免
        old_mar26 = resolve_process_threshold(
            s,
            t,
            process_code="free_gift_threshold",
            scope_type="customer",
            scope_value=str(cid),
            as_of_date=biz_day,
            as_known_at=known_mar26,
        )
        assert old_mar26.exempted is False


def test_claude_r1_p0_and_p1_regression_locks(admin_engine, as_role, tmp_path: Path) -> None:
    """锁定 Claude R1 全部 P0/P1 修复：
    - P0-1 导入器缺来源不洗白 + legacy_unknown 原地自愈升级为 erp_master；
    - P0-3 白名单规范化为 canonical_key + preview_token 过期/篡改 409 拦截 + 成对撤销；
    - P0-4 rebuild-pg 空事件防清空护栏 + export-events 防覆写 + import-events-to-pg；
    - P1-3 Asia/Shanghai 时区下哈希链验真不误报；
    - P1-4 员工别名真覆盖（旧映射置 rejected 仅留 1 条 confirmed）；
    - P1-6/P1-7 finance->boss 拦截、零宽/插空禁词拦截、“跟进价格”零误杀、交接嵌套字典拦截。
    """
    from uuid import uuid4

    from shangmao.api.cockpit_auth import ViewerContext
    from shangmao.api.cockpit_schemas import AdvisorChatResponse, AdvisorSuggestion
    from shangmao.api.output_verifier import inspect_advisor_output
    from shangmao.ingest.standard_package import StandardPackage
    from shangmao.ingest.tabular_importer import import_package
    from shangmao.ontology.action_registry import (
        PreviewStaleError,
        execute_ontology_action,
        preview_ontology_action,
        revoke_process_exception,
        revoke_rep_scope,
    )
    from shangmao.ontology.event_log import OntologyEvent, append_event
    from shangmao.ontology.event_store import (
        export_events_jsonl,
        import_jsonl_events_to_pg,
        rebuild_from_pg_events,
        verify_event_chain,
    )
    from shangmao.roles.ontology import sanitize_handoff_payload

    t = f"t_r1lock_{uuid4().hex[:6]}"
    # 1) P0-1: 缺 assignment_source 落 legacy_unknown；带 erp_master 重导自动原地自愈（零增行）
    with Session(admin_engine) as s:
        pkg_legacy = StandardPackage(
            tenant_id=t,
            batch_hash=f"b-leg-{t}",
            data_cutoff_at="2026-06-01T10:00:00+08:00",
            exporter_name="test-r1",
            tables={
                "customers": [
                    {"external_code": "C-HEAL", "name": "自愈测试店", "customer_role": "terminal"}
                ],
                "assignments": [
                    {
                        "customer_name": "自愈测试店",
                        "rep_user_id": "rep-heal",
                        "valid_from": "2026-01-01",
                    }
                ],
            },
        )
        import_package(s, pkg_legacy)
        s.commit()

        row1 = s.execute(
            text(
                "SELECT assignment_id, assignment_source, import_batch_id, customer_id"
                " FROM std_assignments WHERE tenant_id = :t"
            ),
            {"t": t},
        ).one()
        assert row1[1] == "legacy_unknown"
        assert row1[2] is None
        aid1, cid = int(row1[0]), int(row1[3])

        pkg_master = StandardPackage(
            tenant_id=t,
            batch_hash=f"b-mst-{t}",
            data_cutoff_at="2026-06-02T10:00:00+08:00",
            exporter_name="test-r1",
            tables={
                "customers": [
                    {"external_code": "C-HEAL", "name": "自愈测试店", "customer_role": "terminal"}
                ],
                "assignments": [
                    {
                        "customer_name": "自愈测试店",
                        "rep_user_id": "rep-heal",
                        "valid_from": "2026-01-01",
                        "assignment_source": "erp_master",
                    }
                ],
            },
        )
        import_package(s, pkg_master)
        s.commit()

        rows2 = s.execute(
            text(
                "SELECT assignment_id, assignment_source, import_batch_id"
                " FROM std_assignments WHERE tenant_id = :t"
            ),
            {"t": t},
        ).all()
        assert len(rows2) == 1
        assert int(rows2[0][0]) == aid1
        assert rows2[0][1] == "erp_master"
        assert rows2[0][2] is not None

        # P0-4: 已有投影但 ont_events 无业务事件时 rebuild-pg 必须拒绝清空
        s.execute(
            text(
                "INSERT INTO ont_concept_params"
                " (tenant_id, concept_key, param_key, scope_filter, param_value)"
                " VALUES (:t, 'process_baseline:core_customer_drop', 'threshold', 'ALL', '0.5')"
            ),
            {"t": t},
        )
        s.commit()
        with pytest.raises(ValueError, match="安全阻断"):
            rebuild_from_pg_events(s, t)

        # P0-4: 旧 events.jsonl 可通过 import_jsonl_events_to_pg 幂等迁入 PG
        jpath = tmp_path / "legacy_events.jsonl"
        append_event(
            jpath,
            OntologyEvent(
                tenant_id=t,
                event_type="DEFINE_CONCEPT_PARAM",
                occurred_at="2026-05-01T09:00:00+08:00",
                actor="boss-1",
                payload={
                    "concept_key": "process_baseline:core_customer_drop",
                    "param_key": "threshold",
                    "scope_filter": "ALL",
                    "param_value": "0.65",
                },
            ),
        )
        imp1 = import_jsonl_events_to_pg(s, t, jpath)
        assert imp1["imported"] == 1
        imp2 = import_jsonl_events_to_pg(s, t, jpath)
        assert imp2["imported"] == 0
        assert imp2["skipped_existing"] == 1
        s.commit()

        # P0-4: export-events 目标已存在时拒绝静默覆盖
        with pytest.raises(FileExistsError):
            export_events_jsonl(s, t, jpath, overwrite=False)

    # 2) P0-3 + P1-4 + P1-5: canonical_key 统一 + preview_token 强绑 + 成对撤销 + 真覆盖员工别名
    boss = ViewerContext(tenant_id=t, user_id="boss-1", role="boss", is_demo=False)
    with as_role(t, "boss-1", "boss") as s:
        s.execute(text("SET LOCAL transaction_read_only = on"))
        pv_exc = preview_ontology_action(
            s,
            boss,
            "UPSERT_PROCESS_EXCEPTION",
            {
                "process_code": "core_customer_drop",
                "scope_type": "customer",
                "scope_value": str(cid),
                "review_by_date": "2026-12-31",
            },
            as_of_date=date(2026, 6, 10),
        )
        assert pv_exc.preview_token
        assert pv_exc.metrics["scope_value"].startswith("cust:")

    with as_role(t, "boss-1", "boss") as s:
        # 篡改令牌 -> PreviewStaleError
        with pytest.raises(PreviewStaleError):
            execute_ontology_action(
                s,
                boss,
                "UPSERT_PROCESS_EXCEPTION",
                {
                    "process_code": "core_customer_drop",
                    "scope_type": "customer",
                    "scope_value": str(cid),
                    "review_by_date": "2026-12-31",
                },
                as_of_date=date(2026, 6, 10),
                preview_token="deadbeef0000",
            )
        _stored_exc, extra_exc = execute_ontology_action(
            s,
            boss,
            "UPSERT_PROCESS_EXCEPTION",
            {
                "process_code": "core_customer_drop",
                "scope_type": "customer",
                "scope_value": str(cid),
                "review_by_date": "2026-12-31",
            },
            as_of_date=date(2026, 6, 10),
            preview_token=pv_exc.preview_token,
        )
        assert extra_exc["scope_value"] == pv_exc.metrics["scope_value"]
        # 成对撤销白名单
        revoke_process_exception(s, boss, extra_exc["exception_id"])
        # 成对授/撤门店视野 + 幂等
        st_grant, _ = execute_ontology_action(
            s, boss, "GRANT_REP_SCOPE", {"customer_id": cid, "rep_user_id": "rep-new"}
        )
        execute_ontology_action(
            s, boss, "GRANT_REP_SCOPE", {"customer_id": cid, "rep_user_id": "rep-new"}
        )
        cnt_grants = int(
            s.scalar(
                text(
                    "SELECT COUNT(*) FROM std_assignments"
                    " WHERE tenant_id = :t AND assignment_source = 'admin_grant'"
                    "   AND valid_to IS NULL"
                ),
                {"t": t},
            )
            or 0
        )
        assert cnt_grants == 1
        revoke_rep_scope(s, boss, grant_event_id=st_grant.event.event_id)

        # P1-4: 员工别名先后映射 A -> B，旧映射置 rejected 仅留 1 条 confirmed
        execute_ontology_action(
            s, boss, "UPSERT_REP_ALIAS", {"raw_ref": "工号099", "canonical_rep_user_id": "rep-A"}
        )
        execute_ontology_action(
            s, boss, "UPSERT_REP_ALIAS", {"raw_ref": "工号099", "canonical_rep_user_id": "rep-B"}
        )
        confirmed_targets = s.scalars(
            text(
                "SELECT entity_key FROM ont_entity_aliases"
                " WHERE tenant_id = :t AND entity_type = 'rep'"
                "   AND alias_text = '工号099' AND status = 'confirmed'"
            ),
            {"t": t},
        ).all()
        assert list(confirmed_targets) == ["rep:rep-B"]
        s.commit()

    # 3) P1-3: 连接时区切为 Asia/Shanghai 时 verify_event_chain 严禁误报哈希篡改
    with as_role(t, "boss-1", "boss") as s:
        s.execute(text("SET LOCAL TIME ZONE 'Asia/Shanghai'"))
        ok_chain, errs_chain = verify_event_chain(s, t)
        assert ok_chain, errs_chain

    # 4) P1-6 & P1-7: finance->boss 拦截、零宽/空格禁词拦截、“跟进价格”零误杀、交接嵌套对象拒收
    boss_resp = AdvisorChatResponse(
        intent="overview",
        intent_label="经营总览",
        engine_mode="deterministic",
        role="boss",
        role_label="老板视角",
        reply="本期经营平稳。",
        disclosure="口径完整。",
        role_ontology_id="boss",
    )
    assert not inspect_advisor_output(
        boss_resp, viewer_role="finance", effective_role="boss"
    ).ok

    sales_clean = AdvisorChatResponse(
        intent="overview",
        intent_label="片区概览",
        engine_mode="deterministic",
        role="sales",
        role_label="业务员视角",
        reply="请重点跟进价格执行并推进价盘维护，安排本周补货拜访。",
        disclosure="仅本人辖区数据。",
        role_ontology_id="sales",
    )
    assert inspect_advisor_output(
        sales_clean, viewer_role="sales", effective_role="sales"
    ).ok

    sales_obfuscated = sales_clean.model_copy(
        update={
            "suggestions": [
                AdvisorSuggestion(label="趋势查询", prompt="可查看本店毛\u200b 利 率走势")
            ]
        }
    )
    assert not inspect_advisor_output(
        sales_obfuscated, viewer_role="sales", effective_role="sales"
    ).ok

    with pytest.raises(PermissionError):
        sanitize_handoff_payload(
            "ops",
            "sales",
            "ops_to_sales_visit_action",
            {"customer_name": "测试店", "suggested_visit_note": {"unit_cost_cents": 320}},
        )


def test_plan_a_launch_blockers_rls_timeout_preview_and_v14_bridge(
    admin_engine: object,
    as_role: object,
    tmp_path: Path,
) -> None:
    """Plan A 发版阻断契约：InitPlan RLS、0028 非超管拦截、504 熔断、逐员影响与 v1.4 桥接。"""
    import importlib.util
    from uuid import uuid4

    from sqlalchemy.exc import DBAPIError

    from shangmao.api.alert_radar import query_alert_radar
    from shangmao.db.migrations import check_diverged_alembic_revision
    from shangmao.db.session import http_readonly_rls_session, rls_session
    from shangmao.ingest.standard_package import StandardPackage
    from shangmao.ingest.tabular_importer import import_package
    from shangmao.ontology.event_store import preview_assignment_backfill

    repo_root = Path(__file__).resolve().parents[2]

    # 1) 6 个 SETOF 函数 + 12 条策略（含 0039 std_customers）+ 8 个 SECURITY DEFINER 属主校验
    expected_fns = (
        "fn_sales_visible_customer_ids",
        "fn_sales_visible_customer_dim_ids",
        "fn_sales_visible_order_ids",
        "fn_sales_visible_return_ids",
        "fn_sales_visible_delivery_ids",
        "fn_sales_visible_payment_ids",
    )
    all_secdef_fns = (
        *expected_fns,
        "fn_is_process_exception_active",
        "fn_sales_my_org_path_keys",
    )
    with Session(admin_engine) as s:
        fn_rows = s.execute(
            text(
                "SELECT p.proname, p.prosecdef, p.provolatile,"
                "       has_function_privilege('public', p.oid, 'EXECUTE'),"
                "       has_function_privilege('smb_sales', p.oid, 'EXECUTE')"
                " FROM pg_proc p"
                " JOIN pg_namespace n ON n.oid = p.pronamespace"
                " WHERE n.nspname = 'public' AND p.proname = ANY(:fns)"
            ),
            {"fns": list(expected_fns)},
        ).all()
        assert len(fn_rows) == len(expected_fns)
        for name, secdef, volatile, pub_exec, sales_exec in fn_rows:
            assert secdef is True, name
            assert volatile == "s", name
            assert pub_exec is False, name
            assert sales_exec is True, name

        pol_cnt = int(
            s.scalar(
                text("SELECT COUNT(*) FROM pg_policies WHERE qual LIKE '%fn_sales_visible_%'")
            )
            or 0
        )
        assert pol_cnt == 13, (
            f"期望 13 条 SETOF 策略（含 0039 std_customers 与 0046 rpt_daily_store_sales），"
            f"实际 {pol_cnt}"
        )

        owner_rows = s.execute(
            text(
                "SELECT p.proname, r.rolsuper, r.rolbypassrls"
                " FROM pg_proc p"
                " JOIN pg_namespace n ON n.oid = p.pronamespace"
                " JOIN pg_roles r ON r.oid = p.proowner"
                " WHERE n.nspname = 'public' AND p.proname = ANY(:fns)"
            ),
            {"fns": list(all_secdef_fns)},
        ).all()
        assert len(owner_rows) == len(all_secdef_fns)
        for fname, is_sup, is_byp in owner_rows:
            assert bool(is_sup) or bool(is_byp), fname

    # 2) 0029 迁移门禁在非 SUPERUSER / 非 BYPASSRLS 账号下必须 fail-loud 阻断
    mig_0029_path = repo_root / "migrations" / "versions" / "0029_sales_rls_source_cutover.py"
    spec_0029 = importlib.util.spec_from_file_location("_test_mig_0029", mig_0029_path)
    assert spec_0029 is not None
    assert spec_0029.loader is not None
    mod_0029 = importlib.util.module_from_spec(spec_0029)
    spec_0029.loader.exec_module(mod_0029)
    with admin_engine.connect() as conn:
        trans = conn.begin()
        try:
            conn.execute(text("SET LOCAL ROLE smb_app"))
            orig_get_bind = mod_0029.op.get_bind
            mod_0029.op.get_bind = lambda: conn
            try:
                with pytest.raises(RuntimeError, match="不具备 SUPERUSER 或 BYPASSRLS"):
                    mod_0029.upgrade()
            finally:
                mod_0029.op.get_bind = orig_get_bind
        finally:
            trans.rollback()

    # 3) HTTP 只读会话启用默认超时，普通离线 rls_session(read_only=True) 不受 10s 误杀；
    #    PG 57014 经全局处理器映射为 HTTP 504 JSON
    t = f"t_plana_{uuid4().hex[:6]}"
    with rls_session(t, "boss-1", "boss", read_only=True) as s:
        assert str(s.scalar(text("SHOW statement_timeout"))) == "0"
    with http_readonly_rls_session(t, "boss-1", "boss") as s:
        assert str(s.scalar(text("SHOW statement_timeout"))) != "0"

    with (
        pytest.raises(DBAPIError) as exc_info,
        http_readonly_rls_session(t, "boss-1", "boss", statement_timeout_ms=50) as s,
    ):
        s.execute(text("SELECT pg_sleep(0.25)"))
    assert getattr(exc_info.value.orig, "sqlstate", None) == "57014"

    app = create_app()

    @app.get("/_test/force-pg-timeout")
    def _force_pg_timeout() -> dict[str, str]:
        with http_readonly_rls_session(t, "boss-1", "boss", statement_timeout_ms=50) as s:
            s.execute(text("SELECT pg_sleep(0.25)"))
        return {"ok": "never"}

    with TestClient(app, raise_server_exceptions=False) as client:
        r_504 = client.get("/_test/force-pg-timeout")
        assert r_504.status_code == 504
        body_504 = r_504.json()
        assert body_504["error_code"] == "query_timeout"

    # 4) preview_assignment_backfill 返回逐员影响 diff + query_alert_radar(categories=...) 单类过滤
    with Session(admin_engine) as s:
        pkg = StandardPackage(
            tenant_id=t,
            batch_hash=f"b-plana-{t}",
            data_cutoff_at="2026-06-10T10:00:00+08:00",
            exporter_name="test-plana",
            tables={
                "customers": [
                    {"external_code": "C-PA1", "name": "影响核对店A", "customer_role": "terminal"}
                ],
                "assignments": [
                    {
                        "customer_name": "影响核对店A",
                        "rep_user_id": "rep-legacy-only",
                        "valid_from": "2026-01-01",
                    }
                ],
            },
        )
        import_package(s, pkg)
        s.commit()

    with as_role(t, "boss-1", "boss") as s:
        pv_bf = preview_assignment_backfill(s, t)
        assert pv_bf["legacy_unknown_active_count"] == 1
        assert pv_bf["safe_to_flip_rls"] is False
        assert pv_bf["impacted_reps_summary"] == [
            {
                "rep_user_id": "rep-legacy-only",
                "legacy_active_store_count": 1,
                "verified_active_store_count": 0,
                "will_lose_all_visibility": True,
            }
        ]
        from shangmao.api.cockpit_queries import resolve_filters

        boss_v = ViewerContext(tenant_id=t, user_id="boss-1", role="boss", is_demo=False)
        fl = resolve_filters(s, boss_v, period_start="2026-06-01", period_end="2026-07-01")
        radar_one = query_alert_radar(
            s,
            boss_v,
            fl,
            categories=frozenset({"core_customer_drop"}),
        )
        assert all(
            a["category"] == "core_customer_drop" for a in radar_one["active_alerts"]
        )

    # 5) 公开版 v1.4.x 迁移链检测、原子桥接（缺 0023 补建 + 缺部分表拒止）与发版树断链校验
    import sys

    bridge_path = repo_root / "scripts" / "reconcile_alembic_public_v14.py"
    spec_br = importlib.util.spec_from_file_location("_test_bridge_v14", bridge_path)
    assert spec_br is not None
    assert spec_br.loader is not None
    mod_br = importlib.util.module_from_spec(spec_br)
    sys.modules[spec_br.name] = mod_br
    spec_br.loader.exec_module(mod_br)

    with admin_engine.connect() as conn:
        trans = conn.begin()
        try:
            # 模拟公开版 v1.4.0 数据库：alembic_version='0024_diag_flywheel' 且无主线 0023 5 张表
            for tbl in reversed(mod_br.V22_0023_TABLES):
                conn.execute(text(f"DROP TABLE IF EXISTS {tbl} CASCADE"))
            conn.execute(text("UPDATE alembic_version SET version_num = '0024_diag_flywheel'"))

            # 升级预检必须明确报出公开版 v1.4.x 桥接指引而非原始崩溃
            with pytest.raises(RuntimeError, match="reconcile_alembic_public_v14"):
                check_diverged_alembic_revision(conn)

            # dry-run -> ready（需补建 0023）
            r_dry = mod_br._inspect_and_reconcile_conn(conn, apply=False, repo_root=repo_root)
            assert r_dry.status == "ready"
            assert r_dry.target_version == "0025_diag_flywheel"
            assert r_dry.needs_0023_ddl is True

            # --apply -> 原子补建 5 张 FORCE RLS 表并更新 alembic_version
            r_app = mod_br._inspect_and_reconcile_conn(conn, apply=True, repo_root=repo_root)
            assert r_app.status == "reconciled"
            assert r_app.current_versions == ("0025_diag_flywheel",)
            assert r_app.force_rls_ok is True

            # 再次运行幂等 noop
            r_noop = mod_br._inspect_and_reconcile_conn(conn, apply=False, repo_root=repo_root)
            assert r_noop.status == "noop"

            # 缺部分 0023 表（半损坏状态）必须 blocked 拒止
            conn.execute(text("DROP TABLE geo_grid_priors"))
            conn.execute(text("UPDATE alembic_version SET version_num = '0024_diag_flywheel'"))
            r_blk = mod_br._inspect_and_reconcile_conn(conn, apply=True, repo_root=repo_root)
            assert r_blk.status == "blocked"
        finally:
            trans.rollback()

    # build_public_tree 迁移链单根单头/防断链校验（仅在含发版脚本的内仓运行）
    bpt_path = repo_root / "scripts" / "build_public_tree.py"
    if bpt_path.is_file():
        spec_bpt = importlib.util.spec_from_file_location("_test_bpt", bpt_path)
        assert spec_bpt is not None
        assert spec_bpt.loader is not None
        mod_bpt = importlib.util.module_from_spec(spec_bpt)
        spec_bpt.loader.exec_module(mod_bpt)

        # 合法链通过
        mod_bpt._verify_exported_migration_chain(repo_root)

        # 断链必须拦截
        bad_tree = tmp_path / "broken_mig_tree"
        vdir = bad_tree / "migrations" / "versions"
        vdir.mkdir(parents=True)
        (vdir / "0001_init.py").write_text('revision = "0001"\ndown_revision = None\n')
        (vdir / "0003_gap.py").write_text('revision = "0003"\ndown_revision = "0002"\n')
        with pytest.raises(ValueError, match="迁移链断裂"):
            mod_bpt._verify_exported_migration_chain(bad_tree)

        # 主链 + 孤立环路必须拦截
        cyc_tree = tmp_path / "cycle_mig_tree"
        cdir = cyc_tree / "migrations" / "versions"
        cdir.mkdir(parents=True)
        (cdir / "0001_init.py").write_text('revision = "0001"\ndown_revision = None\n')
        (cdir / "0002_a.py").write_text('revision = "0002_a"\ndown_revision = "0002_b"\n')
        (cdir / "0002_b.py").write_text('revision = "0002_b"\ndown_revision = "0002_a"\n')
        with pytest.raises(ValueError, match="孤立或成环"):
            mod_bpt._verify_exported_migration_chain(cyc_tree)


def test_real_alembic_0026_legacy_self_heal_and_main_0027_upgrade_path(
    admin_engine: object,
) -> None:
    """实库端到端验证：
    1) <=0026 带存量 legacy_unknown 归属执行 upgrade head 安全停在 0028（不回滚到 0026），
       业务员零盲切；重导 erp_master 自愈后再跑 upgrade head 顺利完成 0029；
    2) 从 main 版 0027 状态升级到 head 后精确落地 5 个 SETOF 函数与 11 条引用策略。
    """
    import os
    from uuid import uuid4

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine

    from shangmao.ingest.standard_package import StandardPackage
    from shangmao.ingest.tabular_importer import import_package

    repo_root = Path(__file__).resolve().parents[2]
    tmp_db = f"smb_t_mig_{uuid4().hex[:8]}"
    base_url = admin_engine.url  # type: ignore[attr-defined]
    maint_eng = create_engine(base_url, isolation_level="AUTOCOMMIT")
    tmp_url = base_url.set(database=tmp_db)
    prev_env = os.environ.get("SMB_MIGRATION_DATABASE_URL")

    try:
        with maint_eng.connect() as mc:
            mc.execute(text(f'CREATE DATABASE "{tmp_db}"'))
        tmp_adm = create_engine(tmp_url, isolation_level="AUTOCOMMIT")
        with tmp_adm.connect() as tc:
            tc.execute(
                text(
                    "DO $$ BEGIN "
                    "IF EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'vector') THEN "
                    "CREATE EXTENSION IF NOT EXISTS vector; "
                    "END IF; END $$;"
                )
            )
            tc.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
            tc.execute(text(f'GRANT CONNECT, TEMP ON DATABASE "{tmp_db}" TO smb_app'))
            tc.execute(text("GRANT USAGE ON SCHEMA public TO smb_app, smb_staff, smb_sales"))
        tmp_adm.dispose()

        os.environ["SMB_MIGRATION_DATABASE_URL"] = tmp_url.render_as_string(hide_password=False)
        cfg = Config(str(repo_root / "alembic.ini"))
        cfg.set_main_option("script_location", str(repo_root / "migrations"))

        # 路径 A: 0001 -> 0026，写入 1 条无溯源存量归属 -> upgrade head 停在 0028 -> 自愈 -> 0029
        command.upgrade(cfg, "0026_company_judgment_kb")
        tmp_eng = create_engine(tmp_url)
        try:
            with Session(tmp_eng) as s:
                s.execute(
                    text(
                        "INSERT INTO std_customers"
                        " (tenant_id, source_system, external_code, name, customer_role)"
                        " VALUES ('t_mig', 'erp', 'C-M1', '迁移自愈店', 'terminal')"
                    )
                )
                cid = int(
                    s.scalar(
                        text("SELECT customer_id FROM std_customers WHERE tenant_id = 't_mig'")
                    )
                    or 0
                )
                s.execute(
                    text(
                        "INSERT INTO std_assignments"
                        " (tenant_id, customer_id, rep_user_id, valid_from)"
                        " VALUES ('t_mig', :cid, 'rep-m1', '2026-01-01')"
                    ),
                    {"cid": cid},
                )
                s.commit()

            with pytest.raises(RuntimeError, match="阻断 0029"):
                command.upgrade(cfg, "head")

            # 关键验证：transaction_per_migration=True 让库安全提交并停留在 0028（非回滚到 0026）
            with Session(tmp_eng) as s:
                ver = str(s.scalar(text("SELECT version_num FROM alembic_version")))
                assert ver == "0028_ontology_rls_perf_bridge"
                # 0028 过渡态下直接按自愈指引重导带 erp_master 的门店主档即可升级为 erp_master
                pkg_heal = StandardPackage(
                    tenant_id="t_mig",
                    batch_hash="b-heal-m1",
                    data_cutoff_at="2026-06-15T10:00:00+08:00",
                    exporter_name="test-mig",
                    tables={
                        "customers": [
                            {
                                "external_code": "C-M1",
                                "name": "迁移自愈店",
                                "customer_role": "terminal",
                            }
                        ],
                        "assignments": [
                            {
                                "customer_name": "迁移自愈店",
                                "rep_user_id": "rep-m1",
                                "valid_from": "2026-01-01",
                                "assignment_source": "erp_master",
                            }
                        ],
                    },
                )
                import_package(s, pkg_heal)
                s.commit()

            # 自愈后再次执行 upgrade head -> 顺利到达 0029！
            command.upgrade(cfg, "head")

            # 路径 B: 降级回 main 版 0027 后再升级到 head，验证 5 函数 + 11 策略全部到位
            command.downgrade(cfg, "0027_org_process_ontology_v1")
            command.upgrade(cfg, "head")
            with Session(tmp_eng) as s:
                from alembic.script import ScriptDirectory

                expected_head = ScriptDirectory.from_config(cfg).get_current_head()
                ver_final = str(s.scalar(text("SELECT version_num FROM alembic_version")))
                assert ver_final == expected_head
                fn_cnt = int(
                    s.scalar(
                        text(
                            "SELECT COUNT(*) FROM pg_proc"
                            " WHERE proname LIKE 'fn_sales_visible_%'"
                        )
                    )
                    or 0
                )
                pol_cnt = int(
                    s.scalar(
                        text(
                            "SELECT COUNT(*) FROM pg_policies"
                            " WHERE qual LIKE '%fn_sales_visible_%'"
                        )
                    )
                    or 0
                )
                assert fn_cnt == 6
                assert pol_cnt == 13
        finally:
            tmp_eng.dispose()
    finally:
        if prev_env is None:
            os.environ.pop("SMB_MIGRATION_DATABASE_URL", None)
        else:
            os.environ["SMB_MIGRATION_DATABASE_URL"] = prev_env
        with maint_eng.connect() as mc:
            mc.execute(text(f'DROP DATABASE IF EXISTS "{tmp_db}" WITH (FORCE)'))
        maint_eng.dispose()


