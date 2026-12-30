"""Wave 3 唯一阈值解析、参谋五级联合读取与 /v2 轻集成契约测试。

覆盖清单：
1. resolve_process_threshold() 三级解析顺序（白名单 -> 公司基线 -> 内置默认）
   与 alert_radar 自动白名单豁免接线；
2. hydrate_advisor_knowledge() 五级只读优先级（安全带 > 判断库 > 白名单 > 基线 > 行业卡），
   且严禁向 sales 暴露流程白名单、严禁自动双写 kb_company_judgment_rules；
3. /api/v2/ontology/* 全套 API 权限隔离（boss 闭环生效、sales 全 403、ops 不可签认财务白名单）；
4. v2_ontology_cards.js 纯 DOM API、零 innerHTML、零 Emoji、node --check 语法检核与 sales 隔离。
"""

from __future__ import annotations

import re
import subprocess
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.advisor_knowledge import hydrate_advisor_knowledge
from shangmao.api.alert_radar import query_alert_radar
from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_queries import CockpitFilters
from shangmao.auth.service import create_user_account
from shangmao.knowledge.judgment_kb import upsert_judgment_rule
from shangmao.ontology.event_log import OntologyEvent
from shangmao.ontology.event_store import append_and_apply_event
from shangmao.ontology.threshold_resolver import resolve_process_threshold
from tests.fixture_helpers import ensure_test_batch

pytestmark = pytest.mark.contract

_REPO_ROOT = Path(__file__).resolve().parents[2]
_EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")


def test_threshold_resolver_precedence_and_alert_radar_exemption(
    admin_engine, as_role, seed
) -> None:
    """验证唯一阈值解析器三级顺序，以及 alert_radar 命中老板白名单后自动移出活跃预警流。"""
    t = seed.tenant_id
    as_of = date(2026, 3, 25)
    with Session(admin_engine) as s:
        bid = ensure_test_batch(s, t)
        cid = int(
            s.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, external_code, name, customer_role)"
                    " VALUES (:t, 'C-DROP-1', '大户特例店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        s.execute(
            text(
                "INSERT INTO std_assignments"
                " (tenant_id, customer_id, rep_user_id, valid_from,"
                "  assignment_source, import_batch_id)"
                " VALUES (:t, :cid, 'rep-a', '2026-01-01', 'erp_master', :bid)"
            ),
            {"t": t, "cid": cid, "bid": bid},
        )
        pid = int(
            s.execute(
                text(
                    "INSERT INTO std_products"
                    " (tenant_id, sku, name, base_category, unit_cost_cents)"
                    " VALUES (:t, 'SKU-DROP', '主推水', '水饮', 2000) RETURNING product_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        # 构造稳定每 5 天下单一次、但已断单 25 天的大户，正常会触发 core_customer_drop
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
                    {"t": t, "dn": f"SO-W3-{idx}", "bd": bday, "cid": cid, "bid": bid},
                ).scalar_one()
            )
            s.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents)"
                    " VALUES (:t, :oid, :pid, '箱', 50, 4000, '箱', 50, 2000)"
                ),
                {"t": t, "oid": oid, "pid": pid},
            )
        s.commit()

    with as_role(t, "boss-1", "boss") as s:
        ck = str(
            s.execute(
                text(
                    "SELECT canonical_key FROM v_canonical_customers"
                    " WHERE tenant_id = :t AND customer_id = :cid"
                ),
                {"t": t, "cid": cid},
            ).scalar_one()
        )
        # 1) 无基线/无白名单 -> builtin_default
        r0 = resolve_process_threshold(
            s,
            t,
            process_code="core_customer_drop",
            scope_type="customer",
            scope_value=ck,
            param_key="overdue_gap_multiplier",
            builtin_default=2.0,
            as_of_date=as_of,
        )
        assert r0.source == "builtin_default"
        assert r0.exempted is False
        assert r0.threshold_value == 2.0

        # 2) 写入本公司流程基线 -> company_baseline
        append_and_apply_event(
            s,
            OntologyEvent(
                tenant_id=t,
                event_type="DEFINE_CONCEPT_PARAM",
                occurred_at="2026-03-20T08:00:00+00:00",
                actor="boss-1",
                payload={
                    "concept_key": "process_baseline:core_customer_drop",
                    "param_key": "overdue_gap_multiplier",
                    "param_value": 1.8,
                    "scope_filter": "ALL",
                },
            ),
        )
        r1 = resolve_process_threshold(
            s,
            t,
            process_code="core_customer_drop",
            scope_type="customer",
            scope_value=ck,
            param_key="overdue_gap_multiplier",
            builtin_default=2.0,
            as_of_date=as_of,
        )
        assert r1.source == "company_baseline"
        assert r1.exempted is False
        assert float(r1.threshold_value) == pytest.approx(1.8)

        # 未加白名单前，alert_radar 活跃流命中该客户
        viewer = ViewerContext(tenant_id=t, user_id="boss-1", role="boss", is_demo=False)
        flt = CockpitFilters(
            period_start=(as_of - timedelta(days=60)).isoformat(),
            period_end=as_of.isoformat(),
            as_of_date=as_of.isoformat(),
        )
        radar_before = query_alert_radar(s, viewer, flt)
        assert any(
            a["category"] == "core_customer_drop" and a["entity_key"] == ck
            for a in radar_before["active_alerts"]
        )

        # 3) 老板签认特例白名单 -> process_exception，alert_radar 自动移入 handled_alerts
        append_and_apply_event(
            s,
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_PROCESS_EXCEPTION",
                occurred_at="2026-03-25T08:00:00+00:00",
                actor="boss-1",
                payload={
                    "exception_id": f"exc-drop-{t}",
                    "process_code": "core_customer_drop",
                    "scope_type": "customer",
                    "scope_value": ck,
                    "reason": "装修闭店一个月，已提前报备",
                    "valid_from": "2026-03-01",
                    "review_by_date": "2026-04-30",
                },
            ),
        )
        r2 = resolve_process_threshold(
            s,
            t,
            process_code="core_customer_drop",
            scope_type="customer",
            scope_value=ck,
            as_of_date=as_of,
        )
        assert r2.source == "process_exception"
        assert r2.exempted is True

        radar_after = query_alert_radar(s, viewer, flt)
        assert not any(
            a["category"] == "core_customer_drop" and a["entity_key"] == ck
            for a in radar_after["active_alerts"]
        )
        assert any(
            a["category"] == "core_customer_drop"
            and a["entity_key"] == ck
            and (a.get("disposition") or {}).get("action") == "process_exception_exempted"
            for a in radar_after["handled_alerts"]
        )
        s.commit()


def test_advisor_five_level_precedence_and_sales_isolation(as_role, seed) -> None:
    """验证参谋只读五级联合消费优先级（安全带>判断库>白名单>基线>行业卡）且不泄露给 sales。"""
    t = seed.tenant_id
    aod = date(2026, 3, 25)
    with as_role(t, "boss-1", "boss") as s:
        upsert_judgment_rule(
            s,
            tenant_id=t,
            actor_user_id="boss-1",
            actor_role="boss",
            rule_code="SF_CASH_FLOOR",
            domain="boss_redline",
            authority_level="safety_floor",
            title="现金流底线不可突破",
            rule_statement="任何促销与赊销不得突破资金安全带底线。",
            visibility_tier="public",
            allowed_roles=["boss", "finance", "ops", "scm", "sales", "admin"],
            target_intents=["overview", "alerts"],
            valid_from=date(2026, 3, 1),
        )
        upsert_judgment_rule(
            s,
            tenant_id=t,
            actor_user_id="boss-1",
            actor_role="boss",
            rule_code="CO_RULE_MARGIN",
            domain="strategic_posture",
            authority_level="company_rule",
            title="稳盘保毛利优先",
            rule_statement="重点品先保成交稳盘，严控无底线低价放货。",
            visibility_tier="staff",
            allowed_roles=["boss", "finance", "ops", "admin"],
            target_intents=["overview", "alerts"],
            valid_from=date(2026, 3, 1),
        )
        append_and_apply_event(
            s,
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_PROCESS_EXCEPTION",
                occurred_at="2026-03-20T09:00:00+00:00",
                actor="boss-1",
                payload={
                    "exception_id": f"exc-adv-{t}",
                    "process_code": "free_gift_threshold",
                    "scope_type": "company",
                    "scope_value": "*",
                    "reason": "春季搭赠活动特批",
                    "valid_from": "2026-03-01",
                    "review_by_date": "2026-06-01",
                },
            ),
        )
        append_and_apply_event(
            s,
            OntologyEvent(
                tenant_id=t,
                event_type="DEFINE_CONCEPT_PARAM",
                occurred_at="2026-03-20T09:05:00+00:00",
                actor="boss-1",
                payload={
                    "concept_key": "process_baseline:delivery_lead_time",
                    "param_key": "p90_hours",
                    "param_value": 36,
                    "scope_filter": "ALL",
                },
            ),
        )
        s.commit()

    # 老板视图：严格按 Level 0 -> Level 1 -> Level 2 -> Level 3 -> Level 4 顺序水化
    with as_role(t, "boss-1", "boss") as s:
        hyd_boss = hydrate_advisor_knowledge(
            s,
            tenant_id=t,
            role="boss",
            intent="overview",
            as_of_date=aod,
            engine_mode="local_deterministic",
        )
        kinds = [it.kind for it in hyd_boss.items]
        assert hyd_boss.items[0].source_ref == "judgment_rule:SF_CASH_FLOOR"
        assert hyd_boss.items[1].source_ref == "judgment_rule:CO_RULE_MARGIN"
        assert "process_exception" in kinds
        assert "process_baseline" in kinds
        assert kinds.index("company_rule") < kinds.index("process_exception")
        assert kinds.index("process_exception") < kinds.index("process_baseline")
        if "industry_framing" in kinds:
            assert kinds.index("process_baseline") < kinds.index("industry_framing")

    # 业务员视图：零 process_exception 暴露
    with as_role(t, "rep-1", "sales") as s:
        hyd_sales = hydrate_advisor_knowledge(
            s,
            tenant_id=t,
            role="sales",
            intent="overview",
            as_of_date=aod,
            engine_mode="local_deterministic",
        )
        assert all(it.kind != "process_exception" for it in hyd_sales.items)


def test_v2_ontology_l1_api_roundtrip_and_role_isolation(
    admin_engine, seed, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证 /api/v2/ontology/* 全部端点：boss 闭环成功且零双写判断库、sales 403、ops 权责隔离。"""
    monkeypatch.setenv("SMB_DEMO_MODE", "0")
    t = seed.tenant_id
    pw = "W3Pass!9876"
    with Session(admin_engine) as s:
        bid = ensure_test_batch(s, t)
        cid = int(
            s.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, external_code, name, customer_role)"
                    " VALUES (:t, 'C-API-1', '测试大户店', 'chain_hq') RETURNING customer_id"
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
        for uname, role_val in (("boss-w3", "boss"), ("ops-w3", "ops"), ("sales-w3", "sales")):
            create_user_account(
                s,
                tenant_id=t,
                username=uname,
                display_name=uname,
                role=role_val,
                password=pw,
            )
        s.commit()

    app = create_app(config_dir=tmp_path)

    def _login(uname: str) -> tuple[TestClient, dict[str, str]]:
        cli = TestClient(app)
        csrf_hdr = {
            "Origin": "http://testserver",
            "X-Requested-With": "XMLHttpRequest",
            "X-SMB-CSRF": "1",
            "X-SMB-Confirm-Write": "1",
        }
        res = cli.post(
            "/api/auth/login",
            headers=csrf_hdr,
            json={"tenant_id": t, "username": uname, "password": pw},
        )
        assert res.status_code == 200, res.text
        return cli, csrf_hdr

    boss_cli, boss_h = _login("boss-w3")
    ops_cli, ops_h = _login("ops-w3")
    sales_cli, sales_h = _login("sales-w3")

    # 1) sales 调用 GET 与所有 POST 均 403
    assert sales_cli.get("/api/v2/ontology/l1-cards", headers=sales_h).status_code == 403
    assert (
        sales_cli.post(
            "/api/v2/ontology/exceptions",
            headers=sales_h,
            json={
                "process_code": "free_gift_threshold",
                "scope_type": "customer",
                "scope_value": str(cid),
            },
        ).status_code
        == 403
    )

    # 2) boss 读取 L1 三张卡
    r_cards = boss_cli.get("/api/v2/ontology/l1-cards", headers=boss_h)
    assert r_cards.status_code == 200, r_cards.text
    body = r_cards.json()
    assert body["can_write_exceptions"] is True
    assert body["card_2_exemptions"]["special_role_customers"][0]["customer_name"] == "测试大户店"

    # 3) ops 不能签认老板流程白名单(403)，但可做员工别名归一与归属划转(200)
    assert (
        ops_cli.post(
            "/api/v2/ontology/exceptions",
            headers=ops_h,
            json={
                "process_code": "channel_special_terms",
                "scope_type": "customer",
                "scope_value": str(cid),
            },
        ).status_code
        == 403
    )
    assert (
        ops_cli.post(
            "/api/v2/ontology/rep-aliases",
            headers=ops_h,
            json={"raw_ref": "0888", "canonical_rep_user_id": "rep-new"},
        ).status_code
        == 200
    )
    assert (
        ops_cli.post(
            "/api/v2/ontology/rep-scope/grant",
            headers=ops_h,
            json={"customer_id": cid, "rep_user_id": "rep-new"},
        ).status_code
        == 200
    )

    # 4) boss 签认白名单成功，且严禁自动双写 kb_company_judgment_rules
    r_exc = boss_cli.post(
        "/api/v2/ontology/exceptions",
        headers=boss_h,
        json={
            "process_code": "channel_special_terms",
            "scope_type": "customer",
            "scope_value": str(cid),
            "reason": "连锁总部年框特例",
        },
    )
    assert r_exc.status_code == 200, r_exc.text
    assert r_exc.json()["status"] == "active"

    with Session(admin_engine) as s:
        kb_cnt = int(
            s.execute(
                text("SELECT COUNT(*) FROM kb_company_judgment_rules WHERE tenant_id = :t"),
                {"t": t},
            ).scalar_one()
        )
        assert kb_cnt == 0, "签认流程特例白名单严禁自动双写 kb_company_judgment_rules"


def test_v2_ontology_cards_frontend_pure_dom_syntax_and_anti_surveillance() -> None:
    """前端纯 DOM API、零 innerHTML、零 Emoji、JS 语法校验与一线隔离防监控审计。"""
    js_path = _REPO_ROOT / "src" / "shangmao" / "api" / "static" / "v2" / "v2_ontology_cards.js"
    src = js_path.read_text(encoding="utf-8")

    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
        assert forbidden not in src, f"前端模块禁止使用 {forbidden}"
    assert _EMOJI_RE.search(src) is None, "前端模块禁止使用 Emoji"
    assert 'role === "sales"' in src, "前端模块必须硬阻断 sales 角色渲染三本体确认卡"
    assert "归属待对齐" in src
    assert "历史特例白名单确认" in src

    # 用 node --check 验真 JS 语法无误
    for rel in (
        "src/shangmao/api/static/v2/v2_ontology_cards.js",
        "src/shangmao/api/static/v2/v2_judgment_kb.js",
    ):
        chk = subprocess.run(
            ["node", "--check", str(_REPO_ROOT / rel)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert chk.returncode == 0, f"node --check 失败 ({rel}): {chk.stderr}"
