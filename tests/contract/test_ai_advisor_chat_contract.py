"""啄客AI 参谋契约测试：全岗位真实有数隔离、脱敏出网、零出网锁、Bearer 令牌、限流与离线单源真相。"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from scripts.export_standalone_demo_html import export_standalone_demo_html
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from shangmao.api.ai_advisor import reset_advisor_rate_limits
from shangmao.api.app import create_app
from shangmao.auth.rate_limit import get_login_rate_limiter
from shangmao.auth.service import create_readonly_api_token, create_user_account
from shangmao.demo import DEMO_TENANT, seed_demo
from shangmao.llm.gateway import LLMGateway
from shangmao.v2_config.compiler import ConfigCandidate, compile_config, write_lock_file

pytestmark = pytest.mark.contract
_REPO_ROOT = Path(__file__).resolve().parents[2]

_OPS_FORBIDDEN_WORDS = (
    "已核毛利",
    "毛利一",
    "毛利二",
    "前台毛利率",
    "价格倒挂",
    "累计亏损",
    "单位成本",
    "账面成本",
    "在库总估值",
    "在库账面估值",
    "应收欠款",
    "费销比",
)
_SCM_FORBIDDEN_WORDS = (
    "已核毛利",
    "毛利一",
    "毛利二",
    "前台毛利率",
    "价格倒挂",
    "累计亏损",
    "应收欠款",
    "费销比",
)
_SALES_FORBIDDEN_WORDS = (
    *_OPS_FORBIDDEN_WORDS,
    "进价",
)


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
                text("DELETE FROM sys_qr_login_tokens WHERE tenant_id = :t"),
                {"t": tid},
            )
            s.execute(
                text(
                    "DELETE FROM sys_auth_audit_logs"
                    " WHERE tenant_id = :t AND username = ANY(:u)"
                ),
                {"t": tid, "u": usernames},
            )
            s.execute(
                text("DELETE FROM sys_users WHERE tenant_id = :t AND user_pk = ANY(:pks)"),
                {"t": tid, "pks": pks},
            )


def _flatten_response_text(ans: dict[str, Any]) -> str:
    parts: list[str] = [str(ans.get("reply") or ""), *(str(b) for b in ans.get("bullets") or [])]
    for m in ans.get("metrics") or []:
        parts.extend(
            str(m.get(k) or "") for k in ("label", "value", "sub")
        )
    parts.extend(str(d.get("label") or "") for d in ans.get("doc_refs") or [])
    return "\n".join(parts)


def test_advisor_chat_demo_mode_all_intents_and_role_focus(
    seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    reset_advisor_rate_limits()
    monkeypatch.setenv("SMB_DEMO_MODE", "1")
    monkeypatch.setenv("SMB_LINK_SECRET", "advisor-contract-demo-secret-0123456789")
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")

    with seed.session() as session, session.begin():
        seed_demo(session)

    app = create_app()
    csrf = {"X-SMB-CSRF": "1"}
    with TestClient(app) as client:
        # 1. 核对方案 C 全部 8 个品牌矢量资源、双主题联动与 PC / Mobile / V2 三端挂载
        for brand_path in (
            "/static/brand/logo-favicon.svg",
            "/static/brand/logo-mark.svg",
            "/static/brand/logo-mark-light.svg",
            "/static/brand/logo-mark-dark.svg",
            "/static/brand/logo-mark-micro-light.svg",
            "/static/brand/logo-mark-micro-dark.svg",
            "/static/brand/logo-avatar-light.svg",
            "/static/brand/logo-avatar-dark.svg",
        ):
            r_svg = client.get(brand_path)
            assert r_svg.status_code == 200, brand_path
            assert "image/svg+xml" in r_svg.headers.get("content-type", "")
            assert "<svg" in r_svg.text
            assert "</svg>" in r_svg.text

        for page_path in ("/cockpit?demo=1", "/m?demo=1", "/v2?demo=1"):
            r_page = client.get(page_path)
            assert r_page.status_code == 200, page_path
            assert "/static/cockpit/ai_advisor.js" in r_page.text, page_path
            assert "/static/cockpit/ai_advisor.css" in r_page.text, page_path
            assert "/static/brand/logo-mark-light.svg" in r_page.text, page_path
            assert "/static/brand/logo-mark-dark.svg" in r_page.text, page_path
            assert "🤖" not in r_page.text, page_path
            assert "script-src 'self'" in r_page.headers.get("content-security-policy", "")

        # 1b. 演示岗位切换同步：切到 ops 时背景预警雷达与今日要办同步隔离（零倒挂/零进价/零毛利）
        al_boss = client.get("/api/workbench/alerts?demo=1&demo_role_focus=boss").json()
        al_ops = client.get("/api/workbench/alerts?demo=1&demo_role_focus=ops").json()
        assert al_boss["summary"]["active_count"] > al_ops["summary"]["active_count"]
        assert not any(
            a.get("category") == "price_inversion_margin_bleed"
            for a in al_ops.get("active_alerts") or []
        )
        ops_al_blob = json.dumps(al_ops, ensure_ascii=False)
        for bad_w in ("价格倒挂", "毛利一", "毛利流失", "累计亏损", "进价"):
            assert bad_w not in ops_al_blob, f"演示 ops 预警雷达泄露 {bad_w}"

        ta_ops = client.get("/api/v2/today-actions?demo=1&demo_role_focus=ops").json()
        for it in ta_ops.get("items") or []:
            assert it.get("signal_code") != "S4"
            assert "amount_cents" not in it
            it_blob = f"{it.get('title', '')} {it.get('detail', '')}"
            for bad_w in ("进价", "成本价", "毛利", "倒挂"):
                assert bad_w not in it_blob, f"演示 ops 今日要办泄露 {bad_w}: {it_blob}"

        # 2. 缺 CSRF 头必须被拦截
        r_no_csrf = client.post(
            "/api/workbench/advisor/chat?demo=1",
            json={"message": "本期卖了多少钱？"},
        )
        assert r_no_csrf.status_code == 403

        # 3. 与 /api/workbench/overview 金额口径 100% 同源一致
        ov = client.get("/api/workbench/overview?demo=1").json()["data"]
        expected_net = int(ov["kpi"]["net_sales_cents"])
        expected_net_str = f"¥{expected_net / 100:,.2f}"

        reset_advisor_rate_limits()
        r_ov = client.post(
            "/api/workbench/advisor/chat?demo=1",
            headers=csrf,
            json={"message": "本期生意怎么样？净销售多少？"},
        )
        assert r_ov.status_code == 200
        assert "no-store" in r_ov.headers.get("cache-control", "")
        ov_ans = r_ov.json()
        assert ov_ans["intent"] == "overview"
        assert ov_ans["engine_mode"] == "deterministic"
        assert any(m["sub"] == expected_net_str for m in ov_ans["metrics"])

        # 启用路线维度时，底部说明由本体原语提供。展示期末应与答复一致。
        for days, first in ((7, "2026-09-24"), (30, "2026-09-01")):
            answer = client.post(
                "/api/workbench/advisor/chat?demo=1",
                headers=csrf,
                json={"message": f"近{days}天的净销售额是多少？", "advisor_channel": "local"},
            ).json()
            assert answer["query_scope"]["period_end"] == "2026-10-01"
            assert f"{first} ~ 2026-09-30" in answer["reply"]
            assert f"{first} ~ 2026-09-30" in answer["disclosure"]
            assert "2026-10-01" not in answer["disclosure"]

        # 4. 全部核心业务意图均返回结构化非空响应
        for msg, exp_intent in (
            ("目前有哪些高危预警？", "alerts"),
            ("毛利三因子瀑布怎么拆解？", "margin_waterfall"),
            ("营收为什么波动？", "attribution"),
            ("今天要办哪些事？", "today_actions"),
            ("畅销商品和沉默门店有哪些？", "top_products_customers"),
            ("临期库存和过期死货有哪些？", "inventory_expiry"),
            ("客户应收欠款和费用投产怎么样？", "expenses"),
            ("做一次资金安全带体检", "safety_floor"),
            ("业务员人效排行怎么样？", "efficiency"),
            ("仓配发货时效和盘点差异", "fulfillment"),
            ("最近几周趋势怎么样？", "weekly"),
            ("怎么接入我的ERP？", "help"),
        ):
            reset_advisor_rate_limits()
            r = client.post(
                "/api/workbench/advisor/chat?demo=1",
                headers=csrf,
                json={"message": msg},
            )
            assert r.status_code == 200, (msg, r.text)
            body = r.json()
            assert body["intent"] == exp_intent, (msg, body)
            assert body["engine_mode"] == "deterministic"
            assert body["reply"].strip()
            assert len(body["suggestions"]) >= 2


def test_advisor_chat_seeded_multi_role_isolation_admin_and_rate_limit(
    admin_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """带真实全量 L1+L2+L3 数据的六岗位严格防漏测试（boss/admin/ops/scm/sales + 429 频控）。"""
    get_login_rate_limiter().reset()
    reset_advisor_rate_limits()
    monkeypatch.setenv("SMB_ENVIRONMENT", "local")
    monkeypatch.setenv("SMB_DEMO_MODE", "0")
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    tag = uuid4().hex[:6]
    csrf = {"X-SMB-CSRF": "1"}

    usernames = [
        f"adv_boss_{tag}",
        f"adv_admin_{tag}",
        f"adv_ops_{tag}",
        f"adv_scm_{tag}",
        f"adv_sales_{tag}",
    ]

    with Session(admin_engine) as s, s.begin():
        seed_demo(s)
        # 确认租户内确实有真实成本、毛利、价格倒挂、临期与业务员片区数据（杜绝空库假绿）
        order_cnt = int(
            s.execute(
                text("SELECT COUNT(*) FROM std_sales_orders WHERE tenant_id = :t"),
                {"t": DEMO_TENANT},
            ).scalar()
            or 0
        )
        assert order_cnt > 20

        create_user_account(
            s,
            tenant_id=DEMO_TENANT,
            username=usernames[0],
            display_name="参谋老板",
            role="boss",
            password="AdvBossPass2026!",
        )
        create_user_account(
            s,
            tenant_id=DEMO_TENANT,
            username=usernames[1],
            display_name="参谋管理员",
            role="admin",
            password="AdvAdminPass2026!",
        )
        create_user_account(
            s,
            tenant_id=DEMO_TENANT,
            username=usernames[2],
            display_name="参谋运营",
            role="ops",
            password="AdvOpsPass2026!",
        )
        create_user_account(
            s,
            tenant_id=DEMO_TENANT,
            username=usernames[3],
            display_name="参谋仓配",
            role="scm",
            password="AdvScmPass2026!",
        )
        create_user_account(
            s,
            tenant_id=DEMO_TENANT,
            username=usernames[4],
            display_name="参谋业务员",
            role="sales",
            sales_rep_id="rep_demo_east",
            password="AdvSalesPass2026!",
        )
        # 为该测试业务员挂接 1 家真实有单终端，确保业务员测试跑在有数 RLS 路径上
        first_cid = s.execute(
            text(
                "SELECT DISTINCT COALESCE(delivery_store_id, billing_customer_id)"
                " FROM std_sales_orders WHERE tenant_id = :t"
                "   AND COALESCE(delivery_store_id, billing_customer_id) IS NOT NULL LIMIT 1"
            ),
            {"t": DEMO_TENANT},
        ).scalar()
        if first_cid is not None:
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
                    ":cid, 'rep_demo_east', DATE '2026-01-01', 'erp_master', (SELECT batch_id "
                    'FROM _b LIMIT 1))'
                ),
                {"t": DEMO_TENANT, "cid": int(first_cid)},
            )

    try:
        app = create_app()

        def _login(uname: str, pwd: str) -> TestClient:
            c = TestClient(app)
            r_lg = c.post(
                "/api/auth/login",
                headers=csrf,
                json={"username": uname, "password": pwd},
            )
            assert r_lg.status_code == 200, (uname, r_lg.text)
            return c

        # 1. admin 问「今日要办」必须返回 200（修复 P2-1 不再 500）
        admin_c = _login(usernames[1], "AdvAdminPass2026!")
        reset_advisor_rate_limits()
        r_adm_ta = admin_c.post(
            "/api/workbench/advisor/chat",
            headers=csrf,
            json={"message": "今天要办哪些事？"},
        )
        assert r_adm_ta.status_code == 200, r_adm_ta.text
        assert r_adm_ta.json()["role"] == "admin"
        assert r_adm_ta.json()["intent"] == "today_actions"

        # 2. ops 在有真实毛利/倒挂/成本数据的库上：全意图零成本毛利泄露 + 伪造 boss 无效
        ops_c = _login(usernames[2], "AdvOpsPass2026!")
        # 正式模式传 demo_role_focus=boss 绝不可越权提权到老板（预警雷达与今日要办同理）
        r_ops_al_esc = ops_c.get("/api/workbench/alerts?demo_role_focus=boss")
        assert r_ops_al_esc.status_code == 200
        assert not any(
            a.get("category") == "price_inversion_margin_bleed"
            for a in r_ops_al_esc.json().get("active_alerts") or []
        )
        r_ops_ta_esc = ops_c.get("/api/v2/today-actions?demo_role_focus=boss")
        assert r_ops_ta_esc.status_code == 200
        assert r_ops_ta_esc.json().get("role") == "ops"
        for it in r_ops_ta_esc.json().get("items") or []:
            assert it.get("signal_code") != "S4"
            assert "amount_cents" not in it

        for forbidden_q in ("毛利率怎么样？", "客户应收欠款和费用投产是多少？"):
            reset_advisor_rate_limits()
            r = ops_c.post(
                "/api/workbench/advisor/chat",
                headers=csrf,
                json={"message": forbidden_q, "demo_role_focus": "boss"},
            )
            assert r.status_code == 200
            assert r.json()["role"] == "ops"
            assert r.json()["engine_mode"] == "permission_denied"
            assert r.json()["metrics"] == []

        for ops_intent in (
            "overview",
            "alerts",
            "today_actions",
            "safety_floor",
            "inventory_expiry",
        ):
            reset_advisor_rate_limits()
            r = ops_c.post(
                "/api/workbench/advisor/chat",
                headers=csrf,
                json={"message": "请查数", "intent": ops_intent, "demo_role_focus": "boss"},
            )
            assert r.status_code == 200, (ops_intent, r.text)
            ans = r.json()
            assert ans["role"] == "ops"
            blob = _flatten_response_text(ans)
            for bad_w in _OPS_FORBIDDEN_WORDS:
                assert bad_w not in blob, f"ops/{ops_intent} 泄露敏感词 {bad_w}: {blob}"

        # 3. scm 在有数库上：可见库存估值，但严禁看到毛利/倒挂/应收/费用
        scm_c = _login(usernames[3], "AdvScmPass2026!")
        for scm_intent in ("overview", "alerts", "today_actions", "safety_floor", "fulfillment"):
            reset_advisor_rate_limits()
            r = scm_c.post(
                "/api/workbench/advisor/chat",
                headers=csrf,
                json={"message": "请查数", "intent": scm_intent, "demo_role_focus": "boss"},
            )
            assert r.status_code == 200, (scm_intent, r.text)
            ans = r.json()
            assert ans["role"] == "scm"
            blob = _flatten_response_text(ans)
            for bad_w in _SCM_FORBIDDEN_WORDS:
                assert bad_w not in blob, f"scm/{scm_intent} 泄露敏感词 {bad_w}: {blob}"

        reset_advisor_rate_limits()
        r_scm_inv = scm_c.post(
            "/api/workbench/advisor/chat",
            headers=csrf,
            json={"message": "临期和库存估值", "intent": "inventory_expiry"},
        )
        assert r_scm_inv.status_code == 200
        assert any(m["label"] == "在库总估值" for m in r_scm_inv.json()["metrics"])

        # 4. sales 在有数库上：只能看本人片区，严禁毛利/成本/估值/安全带/他区客户
        sales_c = _login(usernames[4], "AdvSalesPass2026!")
        for denied_q in (
            "毛利和进价怎么样？",
            "应收欠款和费用投产是多少？",
            "资金安全带体检",
            "仓配盘点差异怎么样？",
        ):
            reset_advisor_rate_limits()
            r = sales_c.post(
                "/api/workbench/advisor/chat",
                headers=csrf,
                json={"message": denied_q, "demo_role_focus": "boss"},
            )
            assert r.status_code == 200
            assert r.json()["role"] == "sales"
            assert r.json()["engine_mode"] == "permission_denied"

        for sales_intent in ("overview", "alerts", "today_actions", "inventory_expiry"):
            reset_advisor_rate_limits()
            r = sales_c.post(
                "/api/workbench/advisor/chat",
                headers=csrf,
                json={"message": "请查数", "intent": sales_intent, "demo_role_focus": "boss"},
            )
            assert r.status_code == 200, (sales_intent, r.text)
            ans = r.json()
            assert ans["role"] == "sales"
            blob = _flatten_response_text(ans)
            for bad_w in _SALES_FORBIDDEN_WORDS:
                assert bad_w not in blob, f"sales/{sales_intent} 泄露敏感词 {bad_w}: {blob}"

        # 5. boss 可正常看全盘，且连续突发 11 次请求必触发 HTTP 429 + Retry-After
        boss_c = _login(usernames[0], "AdvBossPass2026!")
        reset_advisor_rate_limits()
        r_boss = boss_c.post(
            "/api/workbench/advisor/chat",
            headers=csrf,
            json={"message": "本期生意全貌怎么样？"},
        )
        assert r_boss.status_code == 200
        boss_ans = r_boss.json()
        assert boss_ans["role"] == "boss"
        assert "已核毛利一" in boss_ans["reply"]

        got_429 = False
        for _ in range(11):
            rr = boss_c.post(
                "/api/workbench/advisor/chat",
                headers=csrf,
                json={"message": "你能做什么？", "intent": "help"},
            )
            if rr.status_code == 429:
                got_429 = True
                assert int(rr.headers.get("retry-after", "0")) >= 1
                break
        assert got_429, "超过单用户 60s 频控上限必须返回 HTTP 429"
    finally:
        reset_advisor_rate_limits()
        with Session(admin_engine) as s, s.begin():
            s.execute(
                text(
                    "DELETE FROM std_assignments"
                    " WHERE tenant_id = :t AND rep_user_id = 'rep_demo_east'"
                ),
                {"t": DEMO_TENANT},
            )
        _cleanup_users(admin_engine, DEMO_TENANT, usernames)


def test_advisor_e2e_outbound_redaction_lock_enforcement_and_bearer_token(
    admin_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-1 + P0-2 + P1-3 端到端实测：外发脱敏零真名零毛利、租户锁/篡改零调用、Bearer 禁外发。"""
    get_login_rate_limiter().reset()
    reset_advisor_rate_limits()
    monkeypatch.setenv("SMB_ENVIRONMENT", "local")
    monkeypatch.setenv("SMB_DEMO_MODE", "0")
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    tag = uuid4().hex[:6]
    uname = f"adv_egress_{tag}"
    csrf = {"X-SMB-CSRF": "1"}

    captured_calls: list[list[dict[str, str]]] = []

    class _EchoSafeGateway:
        def chat(
            self,
            messages: list[dict[str, str]],
            *,
            temperature: float = 0.0,
            max_tokens: int | None = None,
            timeout_seconds: float | None = None,
        ) -> str:
            _ = (temperature, max_tokens, timeout_seconds)
            captured_calls.append(list(messages))
            # 从脱敏 user_prompt 中提取已核摘要并原样忠实复述，模拟合规外部模型
            user_txt = messages[-1]["content"]
            draft = user_txt.split("已核摘要：", 1)[-1].strip()
            return f"综合来看，{draft}"

    monkeypatch.setattr(
        LLMGateway,
        "from_settings",
        classmethod(lambda cls, allow_external_calls=False: _EchoSafeGateway()),
    )

    with Session(admin_engine) as s, s.begin():
        seed_demo(s)
        sample_cust = str(
            s.execute(
                text(
                    "SELECT name FROM std_customers"
                    " WHERE tenant_id = :t AND name IS NOT NULL LIMIT 1"
                ),
                {"t": DEMO_TENANT},
            ).scalar()
            or ""
        )
        sample_prod = str(
            s.execute(
                text(
                    "SELECT name FROM std_products"
                    " WHERE tenant_id = :t AND name IS NOT NULL LIMIT 1"
                ),
                {"t": DEMO_TENANT},
            ).scalar()
            or ""
        )
        assert sample_cust
        assert sample_prod
        u = create_user_account(
            s,
            tenant_id=DEMO_TENANT,
            username=uname,
            display_name="外发测试老板",
            role="boss",
            password="AdvEgressPass2026!",
        )
        user_pk = u.user_pk

    _, raw_bearer = create_readonly_api_token(
        tenant_id=DEMO_TENANT,
        user_pk=user_pk,
        label="test_advisor_bearer",
        engine=admin_engine,
    )

    try:
        # 1. 无锁允许外发时：用户提问夹带真实门店名/商品名/手机号，外发消息必须 100% 脱敏且不含毛利
        app_open = create_app(config_dir=tmp_path)
        boss_c = TestClient(app_open)
        assert (
            boss_c.post(
                "/api/auth/login",
                headers=csrf,
                json={"username": uname, "password": "AdvEgressPass2026!"},
            ).status_code
            == 200
        )

        reset_advisor_rate_limits()
        r_ov = boss_c.post(
            "/api/workbench/advisor/chat",
            headers=csrf,
            json={
                "message": f"{sample_cust}的{sample_prod}本期生意怎么样？联系13812345678",
                "intent": "overview",
                "allow_llm_polish": True,
            },
        )
        assert r_ov.status_code == 200, r_ov.text
        ov_ans = r_ov.json()
        assert len(captured_calls) == 1
        outbound_blob = "\n".join(m["content"] for m in captured_calls[0])
        assert sample_cust not in outbound_blob, "客户真名不得外发给外部 LLM"
        assert sample_prod not in outbound_blob, "商品真名不得外发给外部 LLM"
        assert "13812345678" not in outbound_blob, "手机号不得外发给外部 LLM"
        assert "毛利" not in outbound_blob, "毛利金额不得经 overview 绕道外发"
        assert ov_ans["engine_mode"] == "llm_verified"
        assert "已核毛利一" in ov_ans["reply"]  # 老板本地仍能看到完整毛利后缀

        # 2. 商品与客户意图外发：商品名不得外发
        captured_calls.clear()
        reset_advisor_rate_limits()
        r_prod = boss_c.post(
            "/api/workbench/advisor/chat",
            headers=csrf,
            json={
                "message": f"{sample_prod}卖得怎么样？",
                "intent": "top_products_customers",
                "allow_llm_polish": True,
            },
        )
        assert r_prod.status_code == 200
        assert len(captured_calls) == 1
        prod_blob = "\n".join(m["content"] for m in captured_calls[0])
        assert sample_prod not in prod_blob
        assert "毛利" not in prod_blob

        # 3. Bearer 只读 API Token 调参谋：可读确定性回答，但严禁触发外部大模型润色
        captured_calls.clear()
        reset_advisor_rate_limits()
        token_c = TestClient(app_open)
        r_tok = token_c.post(
            "/api/workbench/advisor/chat",
            headers={**csrf, "Authorization": f"Bearer {raw_bearer}"},
            json={"message": "本期生意怎么样？", "intent": "overview", "allow_llm_polish": True},
        )
        assert r_tok.status_code == 200, r_tok.text
        assert r_tok.json()["engine_mode"] == "deterministic"
        assert len(captured_calls) == 0, "Bearer 只读令牌严禁触发外部 LLM"

        # 4. 标准目录 <config_dir>/<tenant_id>/ 放置 pure_on_premise 锁 -> 外部模型零调用
        tenant_dir = tmp_path / DEMO_TENANT
        tenant_dir.mkdir(parents=True, exist_ok=True)
        compiled_local = compile_config(
            DEMO_TENANT,
            [
                ConfigCandidate(
                    "security.deployment_mode",
                    "pure_on_premise_template_only",
                    "L1_security_and_safety_floor",
                    "q_sec_lock",
                    signoff_owner="老板",
                    evidence_ref="EV-LOCK-1",
                )
            ],
            available_evidence_refs={"EV-LOCK-1"},
            allowed_signoff_owners={"老板"},
        )
        lock_path = write_lock_file(compiled_local, tenant_dir)

        captured_calls.clear()
        reset_advisor_rate_limits()
        r_locked = boss_c.post(
            "/api/workbench/advisor/chat",
            headers=csrf,
            json={"message": "本期生意怎么样？", "intent": "overview", "allow_llm_polish": True},
        )
        assert r_locked.status_code == 200
        assert r_locked.json()["engine_mode"] == "deterministic"
        assert len(captured_calls) == 0, "pure_on_premise 锁必须彻底阻断外发"

        # 5. 篡改锁文件正文（试图把纯本地模式改成允许出网）-> 哈希校验失败，Fail-Closed 零调用
        lock_path.write_text(
            lock_path.read_text(encoding="utf-8").replace(
                "pure_on_premise_template_only", "local_db_masked_domestic_api"
            ),
            encoding="utf-8",
        )
        captured_calls.clear()
        reset_advisor_rate_limits()
        r_tamp = boss_c.post(
            "/api/workbench/advisor/chat",
            headers=csrf,
            json={"message": "本期生意怎么样？", "intent": "overview", "allow_llm_polish": True},
        )
        assert r_tamp.status_code == 200
        assert r_tamp.json()["engine_mode"] == "deterministic"
        assert "Fail-Closed" in r_tamp.json()["disclosure"]
        assert len(captured_calls) == 0, "锁文件篡改后严禁外发"
    finally:
        reset_advisor_rate_limits()
        _cleanup_users(admin_engine, DEMO_TENANT, [uname])


def test_standalone_demo_html_advisor_matrix_role_isolation_and_period_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-2 & P2-7：离线单文件 HTML 单源矩阵验证——ops/scm 零毛利成本侧漏，切换区间数值同步。"""
    reset_advisor_rate_limits()
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    out_file = tmp_path / "offline_demo_verify.html"
    stats = export_standalone_demo_html(out_file)
    assert stats["captured_advisor_cells"] == 4 * 4 * 16
    assert stats["captured_visit_stores"] >= 1
    assert stats["captured_tp_brands"] >= 1
    assert stats["captured_role_overrides"] >= 1

    html_src = out_file.read_text(encoding="utf-8")
    assert ".ds-wrap" in html_src, "离线 HTML 必须内联 distill_insights.css"
    assert "global.SMBDistillInsights =" in html_src, "离线 HTML 必须内联 distill_insights.js"
    assert "/api/workbench/distill-insights" in html_src
    assert "/api/workbench/distill-visit-cards" in html_src
    m_vc = re.search(
        r"const OFFLINE_DISTILL_VISIT_CARDS = (\{.*?\});\n  const OFFLINE_TP_MODES =",
        html_src,
        re.S,
    )
    assert m_vc is not None, "离线 HTML 必须内嵌一店三卡快照"
    from shangmao.auth.viewer import contains_sensitive_keys, contains_sensitive_sales_keys

    vc_obj = json.loads(m_vc.group(1).replace(r"<\/", "</"))
    assert contains_sensitive_sales_keys(vc_obj) == []
    m_api = re.search(
        r"const OFFLINE_API = (\{.*?\});\n  const OFFLINE_PERIODS =",
        html_src,
        re.S,
    )
    m_periods = re.search(
        r"const OFFLINE_PERIODS = (\{.*?\});\n  const OFFLINE_RECEIPTS =",
        html_src,
        re.S,
    )
    assert m_api is not None
    assert m_periods is not None
    base_api = json.loads(m_api.group(1).replace(r"<\/", "</"))
    periods_obj = json.loads(m_periods.group(1).replace(r"<\/", "</"))
    m_role_api = re.search(
        r"const OFFLINE_ROLE_API = (\{.*?\});\n  const OFFLINE_DISTILL_VISIT_CARDS =",
        html_src,
        re.S,
    )
    assert m_role_api is not None, "离线 HTML 必须内嵌岗位隔离接口快照"
    role_api = json.loads(m_role_api.group(1).replace(r"<\/", "</"))

    def _deref_ep(val: Any, bucket_k: str, ep_name: str) -> Any:
        if isinstance(val, dict) and "__ref__" in val:
            ref_r = str(val["__ref__"])
            if ref_r == "boss":
                if bucket_k != "default" and ep_name in (periods_obj.get(bucket_k) or {}):
                    return periods_obj[bucket_k][ep_name]
                return base_api[ep_name]
            return _deref_ep(role_api[ref_r][bucket_k][ep_name], bucket_k, ep_name)
        return val

    for role_k in ("ops", "scm"):
        assert role_k in role_api
        ds_def = _deref_ep(
            role_api[role_k]["default"]["/api/workbench/distill-insights"],
            "default",
            "/api/workbench/distill-insights",
        )
        assert ds_def["data"]["metric_basis"] == "carton"
        for bucket_k, ep_map in role_api[role_k].items():
            for ep_name, ep_pl in ep_map.items():
                resolved = _deref_ep(ep_pl, bucket_k, ep_name)
                assert contains_sensitive_keys(resolved, role_k) == [], (
                    f"离线 {role_k}/{bucket_k}/{ep_name} 含敏感键泄露"
                )
    m_tp_modes = re.search(
        r"const OFFLINE_TP_MODES = (\{.*?\});\n  const OFFLINE_TP_BRANDS =",
        html_src,
        re.S,
    )
    m_tp_brands = re.search(
        r"const OFFLINE_TP_BRANDS = (\{.*?\});\n  const OFFLINE_ADVISOR =",
        html_src,
        re.S,
    )
    assert m_tp_modes is not None
    assert m_tp_brands is not None
    tp_modes_obj = json.loads(m_tp_modes.group(1).replace(r"<\/", "</"))
    tp_brands_obj = json.loads(m_tp_brands.group(1).replace(r"<\/", "</"))

    def _deref_nested(table: dict[str, Any], val: Any, k1: str, k2: str) -> Any:
        if isinstance(val, dict) and "__ref__" in val:
            return _deref_nested(table, table[str(val["__ref__"])][k1][k2], k1, k2)
        return val

    for role_k in ("ops", "scm"):
        for bk, mm in (tp_modes_obj.get(role_k) or {}).items():
            for wm, pl in mm.items():
                resolved_tm = _deref_nested(tp_modes_obj, pl, bk, wm)
                assert contains_sensitive_keys(resolved_tm, role_k) == []
        for wm, bm in (tp_brands_obj.get(role_k) or {}).items():
            for bkey, pl in bm.items():
                assert (
                    contains_sensitive_keys(_deref_nested(tp_brands_obj, pl, wm, bkey), role_k)
                    == []
                )
        assert role_k in tp_brands_obj
        assert "" in tp_brands_obj[role_k]
    m = re.search(r"const OFFLINE_ADVISOR = (\{.*?\});\n  const LOGO_URI =", html_src, re.S)
    assert m is not None, "离线 HTML 必须内嵌单源预计算 OFFLINE_ADVISOR 矩阵"
    matrix = json.loads(m.group(1).replace(r"<\/", "</"))

    assert set(matrix.keys()) == {"boss", "finance", "ops", "scm"}
    for bucket in ("default", "30d", "90d", "all"):
        # ops 在全部区间、全部允许意图下绝不出现毛利/倒挂亏损/单位成本/库存估值
        for intent in ("overview", "alerts", "today_actions", "safety_floor", "inventory_expiry"):
            blob = _flatten_response_text(matrix["ops"][bucket][intent])
            for bad_w in _OPS_FORBIDDEN_WORDS:
                assert bad_w not in blob, f"离线 ops/{bucket}/{intent} 泄露 {bad_w}: {blob}"
        assert matrix["ops"][bucket]["margin_waterfall"]["engine_mode"] == "permission_denied"
        assert matrix["ops"][bucket]["expenses"]["engine_mode"] == "permission_denied"
        assert matrix["ops"][bucket]["working_capital"]["engine_mode"] == "permission_denied"

        # scm 在全部区间绝不出现毛利/倒挂亏损/应收/费用
        for intent in ("overview", "alerts", "today_actions", "safety_floor"):
            blob = _flatten_response_text(matrix["scm"][bucket][intent])
            for bad_w in _SCM_FORBIDDEN_WORDS:
                assert bad_w not in blob, f"离线 scm/{bucket}/{intent} 泄露 {bad_w}: {blob}"
        assert matrix["scm"][bucket]["margin_waterfall"]["engine_mode"] == "permission_denied"
        assert matrix["scm"][bucket]["expenses"]["engine_mode"] == "permission_denied"
        assert matrix["scm"][bucket]["working_capital"]["engine_mode"] == "permission_denied"
        assert matrix["boss"][bucket]["working_capital"]["engine_mode"] == "offline_demo"
        assert matrix["finance"][bucket]["working_capital"]["engine_mode"] == "offline_demo"
        assert matrix["boss"][bucket]["target_progress"]["engine_mode"] == "offline_demo"
        assert matrix["ops"][bucket]["target_progress"]["engine_mode"] == "offline_demo"
        assert matrix["scm"][bucket]["target_progress"]["engine_mode"] == "offline_demo"

    # 切换 30d 与 all 区间时，overview 与 attribution 返回真实不同区间数据
    assert matrix["boss"]["30d"]["overview"]["reply"] != matrix["boss"]["all"]["overview"]["reply"]
    assert (
        matrix["boss"]["30d"]["attribution"]["reply"]
        != matrix["boss"]["all"]["attribution"]["reply"]
    )
    # 离线 HTML 中仍应保留全部方案 C 双主题品牌矢量，且零 🤖 表情
    assert "🤖" not in html_src
    m_al = re.search(
        r"const OFFLINE_ALERTS_BY_ROLE = (\{.*?\});\n  const OFFLINE_V2_TODOS_BY_ROLE =",
        html_src,
        re.S,
    )
    assert m_al is not None, "离线 HTML 必须内嵌按岗位隔离的 OFFLINE_ALERTS_BY_ROLE"
    al_by_role = json.loads(m_al.group(1).replace(r"<\/", "</"))
    assert set(al_by_role.keys()) == {"boss", "finance", "ops", "scm"}
    ops_al_default = al_by_role["ops"]["default"]
    boss_al_default = al_by_role["boss"]["default"]
    assert (
        boss_al_default["summary"]["active_count"]
        > ops_al_default["summary"]["active_count"]
    )
    assert not any(
        a.get("category") == "price_inversion_margin_bleed"
        for a in ops_al_default.get("active_alerts") or []
    )
    m_brand = re.search(
        r"const BRAND_URIS = (\{.*?\});\n\n  global\.__SMB_OFFLINE_STANDALONE__",
        html_src,
        re.S,
    )
    assert m_brand is not None, "离线 HTML 必须内嵌方案 C 全部深浅品牌 SVG 映射"
    brand_map = json.loads(m_brand.group(1).replace(r"<\/", "</"))
    for req_k in (
        "/static/brand/logo-mark-light.svg",
        "/static/brand/logo-mark-dark.svg",
        "/static/brand/logo-mark-micro-light.svg",
        "/static/brand/logo-mark-micro-dark.svg",
        "/static/brand/logo-avatar-light.svg",
        "/static/brand/logo-avatar-dark.svg",
    ):
        assert req_k in brand_map
        assert brand_map[req_k].startswith("data:image/svg+xml;base64,")


def test_deploy_guide_uses_smb_setup_security_runtime_env_and_no_repo_dotenv() -> None:
    """部署指南与 v1.1.2 对齐：禁仓库 .env、setup-security 落盘 runtime.env、仅用 SMB_PG_PORT。"""
    guide = (_REPO_ROOT / "啄客AI_项目说明与AI自动部署指南.md").read_text(encoding="utf-8")
    assert "pathlib.Path('.env')" not in guide
    assert "不自动读取 `.env`" in guide
    assert "SMB_PG_PORT" in guide
    assert "SMB_DB_PORT" not in guide
    assert "SMB_LINK_SECRET" in guide
    assert "runtime.env" in guide
    assert "SMB_COMPOSE_PROJECT" in guide
    assert "windows-local.ps1 -Action Start" in guide
    launcher = (_REPO_ROOT / "scripts/windows-local.ps1").read_text(encoding="utf-8-sig")
    assert launcher.index("$env:SMB_DEMO_MODE = $null") < launcher.index("Start-Process")
    assert "Remove-Item Env:SMB_DEMO_MODE" not in guide
    # 建库前必须先执行 setup-security --skip-db-alter 落盘强口令，建库后再二次执行同步 ALTER ROLE
    first_setup = guide.index(
        "smb setup-security --pg-port 5433 --compose-project dealer_ai_advisor --skip-db-alter"
    )
    compose_up = guide.index("docker compose -p dealer_ai_advisor up -d --wait")
    second_setup = guide.index(
        "smb setup-security --pg-port 5433 --compose-project dealer_ai_advisor\n"
    )
    assert first_setup < compose_up < second_setup
