"""契约门禁：公司价值判断知识库 FORCE RLS 渗透防线、版本回滚、角色视角单向切换与参谋知识水化。"""

from __future__ import annotations

import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.orm import Session

from shangmao.api.ai_advisor import reset_advisor_rate_limits
from shangmao.api.app import create_app
from shangmao.auth.rate_limit import get_login_rate_limiter
from shangmao.auth.service import create_user_account
from shangmao.demo import DEMO_TENANT, seed_demo
from shangmao.knowledge.confirmation import confirm_matter, create_matter
from shangmao.knowledge.judgment_kb import (
    JudgmentValidationError,
    archive_judgment_rule,
    list_judgment_revisions,
    list_judgment_rules,
    rollback_judgment_rule,
    upsert_judgment_rule,
)
from shangmao.knowledge.personal_kb import add_record

pytestmark = pytest.mark.contract


def _cleanup_users(admin_engine: Engine, tid: str, usernames: list[str]) -> None:
    if not usernames:
        return
    with Session(admin_engine) as s, s.begin():
        pks = [
            int(r[0])
            for r in s.execute(
                text(
                    "SELECT user_pk FROM sys_users"
                    " WHERE tenant_id = :t AND username = ANY(:u)"
                ),
                {"t": tid, "u": usernames},
            ).all()
        ]
        if pks:
            s.execute(
                text("DELETE FROM sys_api_tokens WHERE tenant_id = :t AND user_pk = ANY(:pks)"),
                {"t": tid, "pks": pks},
            )
            s.execute(
                text("DELETE FROM sys_sessions WHERE tenant_id = :t AND user_pk = ANY(:pks)"),
                {"t": tid, "pks": pks},
            )
            s.execute(
                text("DELETE FROM sys_auth_audit_logs WHERE tenant_id = :t AND username = ANY(:u)"),
                {"t": tid, "u": usernames},
            )
            s.execute(
                text("DELETE FROM sys_users WHERE tenant_id = :t AND user_pk = ANY(:pks)"),
                {"t": tid, "pks": pks},
            )


def _login_client(client: TestClient, username: str, password: str) -> None:
    r = client.post(
        "/api/auth/login",
        headers={"X-SMB-CSRF": "1"},
        json={"username": username, "password": password},
    )
    assert r.status_code == 200, r.text


def test_judgment_kb_force_rls_and_db_invariants(admin_engine: Engine, as_role, seed) -> None:
    """数据库层渗透测试：跨租户隔离、业务员仅见公开生效规则、禁止物理 DELETE/篡改历史版本。"""
    tenant_a = f"{seed.tenant_id}-ja"
    tenant_b = f"{seed.tenant_id}-jb"

    # 1) 老板写入 1 条公开规则 + 1 条仅财务规则 + 1 条草稿规则
    with as_role(tenant_a, "boss-a", "boss") as sa:
        r_pub = upsert_judgment_rule(
            sa,
            tenant_a,
            actor_user_id="boss-a",
            actor_role="boss",
            rule_code="PUB-FOCUS",
            domain="strategic_posture",
            title="公开阶段重心",
            rule_statement="先守老门店复购与铺货露出，避免盲目换品。",
            visibility_tier="public",
            status="active",
        )
        assert r_pub.rule_version == 1

        upsert_judgment_rule(
            sa,
            tenant_a,
            actor_user_id="boss-a",
            actor_role="boss",
            rule_code="FIN-SECRET",
            domain="boss_redline",
            title="毛利率底线红线",
            rule_statement="整体前台毛利率不得低于 15.0%，严禁无价保击穿进价倒挂。",
            visibility_tier="fin_cost",
            params={"floor_margin_pct": 15.0, "zero_inversion_redline": True},
            status="active",
        )

        upsert_judgment_rule(
            sa,
            tenant_a,
            actor_user_id="boss-a",
            actor_role="boss",
            rule_code="PUB-DRAFT",
            domain="product_role",
            title="未生效草稿",
            rule_statement="尚在内部商议的新品铺货节奏草案。",
            visibility_tier="public",
            status="draft",
        )

        # 试图把敏感词写进 public 规则 -> 写入前即 Fail-Closed 阻断
        with pytest.raises(JudgmentValidationError, match="财务敏感词"):
            upsert_judgment_rule(
                sa,
                tenant_a,
                actor_user_id="boss-a",
                actor_role="boss",
                rule_code="PUB-LEAK",
                domain="boss_redline",
                title="错误公开规则",
                rule_statement="全员记住单位成本和前台毛利率不能低于一成。",
                visibility_tier="public",
            )

    # 1b) 物理 DELETE 被 PostgreSQL 权限直接拒绝（独立事务验证，不影响上面已提交规则）
    with as_role(tenant_a, "boss-a", "boss") as sa:
        with pytest.raises(ProgrammingError):
            sa.execute(
                text("DELETE FROM kb_company_judgment_rules WHERE tenant_id = :t"),
                {"t": tenant_a},
            )
        sa.rollback()

    # 2) 修订历史表物理禁止 UPDATE / DELETE
    with as_role(tenant_a, "boss-a", "boss") as sa:
        with pytest.raises(ProgrammingError):
            sa.execute(text("UPDATE kb_company_judgment_revisions SET reason = 'hack'"))
        sa.rollback()

    # 3) 跨租户不可见
    with as_role(tenant_b, "boss-b", "boss") as sb:
        assert list_judgment_rules(sb, tenant_b, "boss", include_inactive=True) == []

    # 4) 业务员（smb_sales）库层物理隔离：仅见 PUB-FOCUS，0 行 fin_cost，0 行 draft，历史表无权读
    with as_role(tenant_a, "rep-a", "sales") as ss:
        vis = list_judgment_rules(ss, tenant_a, "sales", include_inactive=True)
        assert [r.rule_code for r in vis] == ["PUB-FOCUS"]
        raw_codes = list(
            ss.scalars(text("SELECT rule_code FROM kb_company_judgment_rules")).all()
        )
        assert raw_codes == ["PUB-FOCUS"]

        with pytest.raises(ProgrammingError):
            ss.execute(text("SELECT * FROM kb_company_judgment_revisions"))
        ss.rollback()

    # 5) 超级用户也无法绕过数据库 CHECK 约束把 sales 写进 fin_cost 规则
    with Session(admin_engine) as s:
        with pytest.raises(IntegrityError):
            s.execute(
                text(
                    "INSERT INTO kb_company_judgment_rules"
                    " (tenant_id, rule_code, domain, title, rule_statement,"
                    "  visibility_tier, allowed_roles, signed_off_by, signed_off_role)"
                    " VALUES (:t, 'BAD-CHECK', 'boss_redline', '坏规则', '违反库层约束',"
                    "  'fin_cost', ARRAY['boss', 'sales']::TEXT[], 'boss', 'boss')"
                ),
                {"t": tenant_a},
            )
            s.commit()
        s.rollback()

    # 6) 完整生命周期：更新 v2 -> 归档 v3 -> 查历史 -> 一键回滚至 v1 (v4)
    with as_role(tenant_a, "boss-a", "boss") as sa:
        v2 = upsert_judgment_rule(
            sa,
            tenant_a,
            actor_user_id="boss-a",
            actor_role="boss",
            rule_code="PUB-FOCUS",
            domain="strategic_posture",
            title="公开阶段重心 v2",
            rule_statement="先守老门店复购与顺路补品，核清停购真实原因。",
            visibility_tier="public",
            status="active",
            reason="现场复盘修订",
        )
        assert v2.rule_version == 2
        v3 = archive_judgment_rule(
            sa, tenant_a, "PUB-FOCUS", actor_user_id="boss-a", actor_role="boss", reason="暂下架"
        )
        assert v3.status == "archived" and v3.rule_version == 3
        v4 = rollback_judgment_rule(
            sa,
            tenant_a,
            "PUB-FOCUS",
            target_version=1,
            actor_user_id="boss-a",
            actor_role="boss",
            reason="恢复初版",
        )
        assert v4.status == "active" and v4.rule_version == 4
        assert v4.title == "公开阶段重心"
        revs = list_judgment_revisions(sa, tenant_a, "PUB-FOCUS", "boss")
        assert [(r.rule_version, r.action) for r in revs] == [
            (4, "rollback"),
            (3, "archive"),
            (2, "update"),
            (1, "create"),
        ]


def test_advisor_role_ontology_hydration_and_downward_lens_api(
    admin_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """端到端契约：参谋按角色本体水化公司规矩/冲突/已核事实/授权洞见卡 + 向下切视角防提权。"""
    get_login_rate_limiter().reset()
    reset_advisor_rate_limits()
    monkeypatch.setenv("SMB_ENVIRONMENT", "local")
    monkeypatch.setenv("SMB_DEMO_MODE", "1")
    monkeypatch.setenv("SMB_LINK_SECRET", "role-ontology-contract-secret-0123456789")
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")

    with Session(admin_engine) as s, s.begin():
        seed_demo(s)

    app = create_app()
    csrf = {"X-SMB-CSRF": "1"}

    # A. Demo 模式：老板看 alerts 应触发 FIN-MARGIN-FLOOR 规则-现实冲突 + 角色本体 + 授权洞见卡
    with TestClient(app) as client:
        r_ont = client.get("/api/v2/roles/ontologies?demo=1")
        assert r_ont.status_code == 200
        ont_body = r_ont.json()
        assert ont_body["can_switch_lens"] is True
        assert ont_body["can_manage_judgment_kb"] is False
        assert {r["role_id"] for r in ont_body["roles"]} >= {"boss", "finance", "sales"}

        r_kb = client.get("/api/v2/judgment-kb/rules?demo=1")
        assert r_kb.status_code == 200
        assert len(r_kb.json()["rules"]) >= 4

        # Demo 模式下禁止写入公司判断库（403）
        r_demo_write = client.post(
            "/api/v2/judgment-kb/rules?demo=1",
            headers=csrf,
            json={
                "rule_code": "DEMO-BLOCK",
                "domain": "strategic_posture",
                "title": "演示写拦截",
                "rule_statement": "演示模式下严禁写入任何公司判断规则。",
                "visibility_tier": "public",
            },
        )
        assert r_demo_write.status_code == 403

        reset_advisor_rate_limits()
        r_boss = client.post(
            "/api/workbench/advisor/chat?demo=1",
            headers=csrf,
            json={"message": "目前有哪些高危预警？", "role_lens": "boss"},
        )
        assert r_boss.status_code == 200, r_boss.text
        b_ans = r_boss.json()
        assert b_ans["role_ontology_id"] == "boss"
        assert b_ans["role_title"] == "老板全局参谋"
        assert b_ans["role_stance"]
        assert len(b_ans["role_boundaries"]) >= 2
        kb_items = b_ans["judgment_context"]
        assert any(it["kind"] == "company_rule" and it["conflict_flag"] is True for it in kb_items)
        # v1.7.2：正式版与演示版默认不把行业方法论参考框架卡片暴露到对话界面/响应中
        assert all(it["kind"] != "industry_framing" for it in kb_items)

        # 老板向下切到「一线销售」视角看 overview：必须零财务敏感词、零 fin_cost 规则
        reset_advisor_rate_limits()
        r_sales_lens = client.post(
            "/api/workbench/advisor/chat?demo=1",
            headers=csrf,
            json={"message": "这段时间生意怎么样？", "role_lens": "sales"},
        )
        assert r_sales_lens.status_code == 200, r_sales_lens.text
        s_ans = r_sales_lens.json()
        assert s_ans["role_ontology_id"] == "sales"
        assert s_ans["role_title"] == "一线销售参谋"
        assert "一线销售参谋" in s_ans["disclosure"]
        s_blob = json.dumps(s_ans, ensure_ascii=False)
        for bad in (
            "FIN-MARGIN-FLOOR",
            "FIN-CREDIT-GATE",
            "价格倒挂",
            "毛利一",
            "前台毛利率",
            "进价",
        ):
            assert bad not in s_blob, f"销售视角泄露敏感信息: {bad}"

    # B. 正式多账号模式：验证老板维护规矩、客户事实水化与业务员切视角 403 拦截
    monkeypatch.setenv("SMB_DEMO_MODE", "0")
    tag = uuid4().hex[:6]
    boss_user = f"ont_boss_{tag}"
    sales_user = f"ont_sales_{tag}"
    pw = f"RoleOnt!{tag}99"
    try:
        with Session(admin_engine) as s, s.begin():
            create_user_account(
                s,
                tenant_id=DEMO_TENANT,
                username=boss_user,
                display_name="本体老板",
                role="boss",
                password=pw,
            )
            create_user_account(
                s,
                tenant_id=DEMO_TENANT,
                username=sales_user,
                display_name="本体业务员",
                role="sales",
                password=pw,
            )
            # 确认一条公司级客户现场事实（无敏感词），验证参谋自动水化进 judgment_context
            cust_id = int(
                s.execute(
                    text(
                        "SELECT customer_id FROM std_customers"
                        " WHERE tenant_id = :t ORDER BY customer_id LIMIT 1"
                    ),
                    {"t": DEMO_TENANT},
                ).scalar_one()
            )
            s.execute(
                text(
                    'WITH _ins AS (INSERT INTO sync_batches (tenant_id, data_cutoff_at, '
                    "exporter_name, batch_hash) SELECT CAST(:t AS text), now(), 'test-fixture',"
                    " 'test-assign-' || CAST(:t AS text) WHERE NOT EXISTS (SELECT 1 FROM "
                    'sync_batches WHERE tenant_id = CAST(:t AS text)) ON CONFLICT (tenant_id, '
                    'batch_hash) DO NOTHING RETURNING batch_id), _b AS (SELECT batch_id FROM '
                    '_ins UNION ALL SELECT batch_id FROM sync_batches WHERE tenant_id = CAST(:t'
                    ' AS text)) INSERT INTO std_assignments (tenant_id, customer_id, '
                    'rep_user_id, valid_from, assignment_source, import_batch_id) VALUES (:t, '
                    ":c, :u, '2026-01-01', 'erp_master', (SELECT batch_id FROM _b LIMIT 1)) ON "
                    'CONFLICT DO NOTHING'
                ),
                {"t": DEMO_TENANT, "c": cust_id, "u": sales_user},
            )
            # 切到 boss 上下文写入个人库 -> 5 秒确认晋级公司档
            s.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": DEMO_TENANT})
            s.execute(text("SELECT set_config('app.user_id', :u, true)"), {"u": boss_user})
            s.execute(text("SELECT set_config('app.role', 'boss', true)"))
            rec = add_record(
                s,
                DEMO_TENANT,
                boss_user,
                source="wecom_note",
                content="门店冰柜位置已调到入口首位，老板反馈小规格无糖茶动销加快。",
                recorded_at="2026-09-26T10:00:00+08:00",
                idempotency_key=f"ont-fact-{tag}",
            )
            mid = create_matter(
                s,
                DEMO_TENANT,
                cust_id,
                matter_text="冰柜调至入口首位，小规格无糖茶动销明显加快。",
                source_record_id=rec.record_id,
                created_by=boss_user,
                speaker_role="店长反馈",
            )
            confirm_matter(s, mid, confirmed_by=boss_user)
            # 合成账截数为 9 月底；显式固定确认入档时间，避免依赖执行测试的系统日期。
            s.execute(
                text(
                    "UPDATE kb_company_customer_facts SET created_at='2026-09-26T11:00:00+08:00'"
                    " WHERE tenant_id=:t AND source_matter_id=:mid"
                ),
                {"t": DEMO_TENANT, "mid": mid},
            )

        app_live = create_app()
        with TestClient(app_live) as boss_cli:
            _login_client(boss_cli, boss_user, pw)
            rule_code = f"LIVE-RULE-{tag.upper()}"
            r_add = boss_cli.post(
                "/api/v2/judgment-kb/rules",
                headers=csrf,
                json={
                    "rule_code": rule_code,
                    "domain": "strategic_posture",
                    "title": "旺季陈列优先保主品",
                    "rule_statement": "入口冰柜陈列优先保证畅销水饮与高复购主品满陈列。",
                    "visibility_tier": "public",
                    "target_intents": ["overview"],
                    "reason": "现场试运行首条规矩",
                },
            )
            assert r_add.status_code == 200, r_add.text
            assert r_add.json()["rule"]["rule_code"] == rule_code

            reset_advisor_rate_limits()
            r_live_boss = boss_cli.post(
                "/api/workbench/advisor/chat",
                headers=csrf,
                json={"message": "这段时间生意怎么样？", "role_lens": "finance"},
            )
            assert r_live_boss.status_code == 200, r_live_boss.text
            lb = r_live_boss.json()
            assert lb["role_ontology_id"] == "finance"
            assert any(it["kind"] == "company_fact" for it in lb["judgment_context"])

            # 归档刚建的测试规则，不污染演示租户
            r_arch = boss_cli.post(
                f"/api/v2/judgment-kb/rules/{rule_code}/archive",
                headers=csrf,
                json={"reason": "测试清理"},
            )
            assert r_arch.status_code == 200

        with TestClient(app_live) as sales_cli:
            _login_client(sales_cli, sales_user, pw)
            # 业务员查看角色本体仅见自身，不可切视角
            r_s_ont = sales_cli.get("/api/v2/roles/ontologies")
            assert r_s_ont.status_code == 200
            assert r_s_ont.json()["can_switch_lens"] is False
            assert [r["role_id"] for r in r_s_ont.json()["roles"]] == ["sales"]

            # 业务员试图向上切换到 boss 或 finance 视角 -> 硬拦 403
            reset_advisor_rate_limits()
            r_esc = sales_cli.post(
                "/api/workbench/advisor/chat",
                headers=csrf,
                json={"message": "这段时间生意怎么样？", "role_lens": "boss"},
            )
            assert r_esc.status_code == 403

            # 业务员查自己视角正常返回 200 且看到已确认客户事实，绝不泄露财务规矩
            reset_advisor_rate_limits()
            r_s_ok = sales_cli.post(
                "/api/workbench/advisor/chat",
                headers=csrf,
                json={"message": "这段时间生意怎么样？"},
            )
            assert r_s_ok.status_code == 200, r_s_ok.text
            sok = r_s_ok.json()
            assert sok["role_ontology_id"] == "sales"
            assert any(it["kind"] == "company_fact" for it in sok["judgment_context"])
            assert "FIN-MARGIN-FLOOR" not in json.dumps(sok, ensure_ascii=False)

            # 业务员试图读取修订历史或新建规则 -> 403
            r_rev_403 = sales_cli.get("/api/v2/judgment-kb/rules/POSTURE-CORE/revisions")
            assert r_rev_403.status_code == 403
            assert (
                sales_cli.post(
                    "/api/v2/judgment-kb/rules",
                    headers=csrf,
                    json={
                        "rule_code": "SALES-TRY",
                        "domain": "product_role",
                        "title": "越权写入",
                        "rule_statement": "业务员尝试绕过权限写入规则。",
                        "visibility_tier": "public",
                    },
                ).status_code
                == 403
            )
    finally:
        _cleanup_users(admin_engine, DEMO_TENANT, [boss_user, sales_user])
