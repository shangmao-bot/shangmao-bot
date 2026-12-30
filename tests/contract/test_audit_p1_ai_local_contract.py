"""Phase 1 深度对抗审计 PG16 契约回归测试：验证本地 AI 参谋全链路修复与角色隔离。"""

from __future__ import annotations

import time
from datetime import date
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from shangmao.actions.loop import get_role_home_today_todos
from shangmao.api import ai_advisor
from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_queries import CockpitFilters
from shangmao.auth.rate_limit import get_login_rate_limiter
from shangmao.auth.service import create_user_account
from shangmao.db.session import http_readonly_rls_session
from shangmao.demo import DEMO_TENANT, seed_demo

pytestmark = pytest.mark.contract


class _EchoGateway:
    """原样复读已核摘要的桩网关：验证 3 意图不再 100% 自我拒收。"""

    def __init__(self) -> None:
        self.called = 0

    def chat(self, messages: list[dict[str, str]], **kwargs: object) -> str:
        self.called += 1
        user_msg = messages[-1]["content"]
        marker = "已核摘要："
        idx = user_msg.find(marker)
        assert idx != -1
        return user_msg[idx + len(marker) :].strip()


def _cleanup_users(admin_engine: Engine, tid: str, usernames: list[str]) -> None:
    if not usernames:
        return
    with Session(admin_engine) as s, s.begin():
        pks = [
            int(r[0])
            for r in s.execute(
                text("SELECT user_pk FROM sys_users WHERE tenant_id = :t AND username = ANY(:u)"),
                {"t": tid, "u": usernames},
            ).all()
        ]
        if pks:
            s.execute(text("DELETE FROM sys_sessions WHERE user_pk = ANY(:pks)"), {"pks": pks})
            s.execute(text("DELETE FROM sys_users WHERE user_pk = ANY(:pks)"), {"pks": pks})


def test_p1_ai_local_full_chain_contract(
    admin_engine: Engine, app_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    get_login_rate_limiter().reset()
    ai_advisor.reset_advisor_rate_limits()
    monkeypatch.setenv("SMB_ENVIRONMENT", "local")
    monkeypatch.setenv("SMB_DEMO_MODE", "0")
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    monkeypatch.setenv("SMB_LINK_SECRET", "p1-audit-contract-secret-0123456789")

    tag = uuid4().hex[:6]
    csrf = {"X-SMB-CSRF": "1"}
    u_boss = f"p1_boss_{tag}"
    u_admin = f"p1_admin_{tag}"
    u_ops = f"p1_ops_{tag}"
    u_sales_cn = f"p1_sales_cn_{tag}"
    u_sales_empty = f"p1_sales_empty_{tag}"
    usernames = [u_boss, u_admin, u_ops, u_sales_cn, u_sales_empty]

    with Session(admin_engine) as s, s.begin():
        seed_demo(s)
        create_user_account(
            s,
            tenant_id=DEMO_TENANT,
            username=u_boss,
            display_name="审计老板",
            role="boss",
            password="P1BossPass2026!",
        )
        create_user_account(
            s,
            tenant_id=DEMO_TENANT,
            username=u_admin,
            display_name="审计管理员",
            role="admin",
            password="P1AdminPass2026!",
        )
        create_user_account(
            s,
            tenant_id=DEMO_TENANT,
            username=u_ops,
            display_name="审计运营",
            role="ops",
            password="P1OpsPass2026!",
        )
        create_user_account(
            s,
            tenant_id=DEMO_TENANT,
            username=u_sales_cn,
            display_name="审计业务员林青",
            role="sales",
            sales_rep_id="林青（城东一线）",
            password="P1SalesPass2026!",
        )
        create_user_account(
            s,
            tenant_id=DEMO_TENANT,
            username=u_sales_empty,
            display_name="零门店业务员",
            role="sales",
            sales_rep_id="p1_unassigned_rep",
            password="P1SalesEmptyPass2026!",
        )

    app = create_app()
    try:
        def _login(uname: str, pwd: str) -> TestClient:
            c = TestClient(app)
            lr = c.post(
                "/api/auth/login",
                headers=csrf,
                json={"username": uname, "password": pwd},
            )
            assert lr.status_code == 200, lr.text
            return c

        boss_c = _login(u_boss, "P1BossPass2026!")
        admin_c = _login(u_admin, "P1AdminPass2026!")
        ops_c = _login(u_ops, "P1OpsPass2026!")
        sales_cn_c = _login(u_sales_cn, "P1SalesPass2026!")
        sales_empty_c = _login(u_sales_empty, "P1SalesEmptyPass2026!")

        def _ask(c: TestClient, payload: dict[str, object]) -> dict[str, object]:
            ai_advisor.reset_advisor_rate_limits()
            r = c.post("/api/workbench/advisor/chat", headers=csrf, json=payload)
            assert r.status_code == 200, (payload, r.status_code, r.text)
            return dict(r.json())

        # 1) 带中文括号业务员（林青（城东一线））全流程不报 400/500 且 0 成本泄露
        for msg in ("这段时间生意怎么样", "今天先办哪几件事", "老店为什么不拿货了"):
            ans = _ask(sales_cn_c, {"message": msg})
            blob = f"{ans['reply']} {' '.join(ans['bullets'])}"
            assert "毛利" not in blob
            assert "单位成本" not in blob

        # 2) 0 管辖门店业务员查老店停购不崩 500
        ans_empty_diag = _ask(sales_empty_c, {"message": "老店为什么不拿货了"})
        assert ans_empty_diag["intent"] == "growth_meta_diagnosis"
        assert "暂无" in str(ans_empty_diag["reply"]) or "还没有可见门店" in str(
            ans_empty_diag["reply"]
        )

        # 3) 老板切换 role_lens 与原生 admin 查 today_actions 不崩 403；切 sales 有提示
        for lens in ("finance", "ops", "scm", "sales"):
            ans_lens = _ask(boss_c, {"message": "今天先办什么", "role_lens": lens})
            assert ans_lens["intent"] == "today_actions"
        ans_admin_today = _ask(admin_c, {"message": "今天先办什么"})
        assert ans_admin_today["intent"] == "today_actions"
        ans_sales_lens_ov = _ask(boss_c, {"message": "这段时间生意怎么样", "role_lens": "sales"})
        assert "预览视角" in str(ans_sales_lens_ov["reply"])

        # 非老板绝不能越权使用 allow_admin_role_lens=True
        with (
            http_readonly_rls_session(DEMO_TENANT, u_ops, "ops", engine=app_engine) as ops_sess,
            pytest.raises(PermissionError, match="角色上下文不匹配"),
        ):
            get_role_home_today_todos(
                ops_sess,
                DEMO_TENANT,
                role="finance",
                user_id=u_ops,
                as_of_date=date(2026, 9, 30),
                allow_admin_role_lens=True,
            )

        # 4) 毛利变动/毛利率排行/死货/履约签收/安全带 cents 与 ops 去重
        ans_margin = _ask(boss_c, {"message": "赚了多少毛利，对比上月差在哪"})
        assert "变动 待核" not in str(ans_margin["reply"])
        gross_profits = []
        for month in (8, 9):
            result = boss_c.get(
                "/api/workbench/finance",
                params={
                    "period_start": f"2026-{month:02}-01",
                    "period_end": f"2026-{month + 1:02}-01",
                },
            )
            assert result.status_code == 200
            gross_profits.append(result.json()["data"]["kpi"]["gross_profit_one_cents"])
        delta = gross_profits[1] - gross_profits[0]
        assert delta > 0
        assert f"变动 ¥{delta / 100:,.2f}" in str(ans_margin["reply"])
        assert "净额毛利二" in str(ans_margin["metrics"])
        ans_sku_hi = _ask(boss_c, {"message": "毛利率最高的商品有哪些"})
        assert any("毛利率最高商品 TOP1" in str(b) for b in ans_sku_hi["bullets"])
        ans_sku_lo = _ask(boss_c, {"message": "毛利率最低的商品有哪些"})
        assert any("毛利率最低商品 TOP1" in str(b) for b in ans_sku_lo["bullets"])

        ans_exp = _ask(boss_c, {"message": "有哪些临期和过期死货"})
        assert "数量 待核" not in " ".join(str(b) for b in ans_exp["bullets"])

        ans_ful = _ask(boss_c, {"message": "发货时效怎么样"})
        assert "短缺未发数量" not in str(ans_ful["metrics"])
        assert "发后签收短缺" in str(ans_ful["metrics"])
        assert "签收" in str(ans_ful["reply"])

        ans_sf_boss = _ask(boss_c, {"message": "资金安全带有什么提醒"})
        assert "cents" not in str(ans_sf_boss).lower()
        ans_sf_ops = _ask(ops_c, {"message": "资金安全带有什么提醒"})
        sf_bullets = list(ans_sf_ops["bullets"])
        assert len(sf_bullets) == len(set(sf_bullets))
        ops_sf_blob = f"{ans_sf_ops['reply']} {' '.join(sf_bullets)}"
        assert "¥" not in ops_sf_blob

        # P1-6: ops 查预警雷达绝不出现库存估值金额（¥）或成本/毛利禁词（逐条与 metrics 校验）
        ans_alerts_ops = _ask(ops_c, {"message": "目前有哪些待处理风险预警"})
        assert ans_alerts_ops["intent"] == "alerts"
        alerts_ops_blob = (
            f"{ans_alerts_ops['reply']} {' '.join(str(b) for b in ans_alerts_ops['bullets'])} "
            f"{ans_alerts_ops['metrics']}"
        )
        assert "临期与滞销风险" not in alerts_ops_blob
        assert "货值" not in alerts_ops_blob
        for b in ans_alerts_ops["bullets"]:
            b_str = str(b)
            if any(k in b_str for k in ("临期", "死货", "到期", "滞销")):
                assert "¥" not in b_str, b_str

        # P1-8: 低权岗位（sales）尝试传 role_lens="finance" 必须 HTTP 403
        ai_advisor.reset_advisor_rate_limits()
        r_esc = sales_cn_c.post(
            "/api/workbench/advisor/chat",
            headers=csrf,
            json={"message": "赚了多少毛利", "role_lens": "finance"},
        )
        assert r_esc.status_code == 403

        # 5) 最差业务员、不存在人名、时间短语误杀防护、跨期前置提示、不存在门店
        ans_worst = _ask(boss_c, {"message": "哪个业务员最差"})
        assert "何川" in str(ans_worst["reply"]) or "何川" in " ".join(
            str(b) for b in ans_worst["bullets"]
        )

        # P1-A + P1-3: 常见时间/代词/泛指问法绝不可误判成人名；“业务员张三”才提示未找到
        for non_rep_q, expected_intent in (
            ("上个月的业绩怎么样", "overview"),
            ("这个月的销量怎么样", "overview"),
            ("本周销售额怎么样", "overview"),
            ("这段时间业绩怎么样", "overview"),
            ("今天的业绩怎么样", "overview"),
            ("我的业绩怎么样", "overview"),
            ("新品表现怎么样", "overview"),
            ("谁的业绩最好", "overview"),
        ):
            ans_t = _ask(boss_c, {"message": non_rep_q})
            assert ans_t["intent"] == expected_intent, (non_rep_q, ans_t["intent"])
            assert "业务员名单中找到" not in str(ans_t["reply"]), (non_rep_q, ans_t["reply"])
        ans_lm = _ask(boss_c, {"message": "上个月的业绩怎么样"})
        assert ans_lm["query_scope"]["period_start"] == "2026-08-01"
        assert ans_lm["query_scope"]["period_end"] == "2026-09-01"
        assert "284,502.00" in ans_lm["reply"]

        # R4 P1-1: “业务员+时间词”同样不可当成人名
        for rep_time_q in (
            "业务员昨天的业绩怎么样",
            "业务员今天的业绩怎么样",
            "业务员当天的业绩怎么样",
        ):
            ans_rt = _ask(boss_c, {"message": rep_time_q})
            assert "业务员名单中找到" not in str(ans_rt["reply"]), (rep_time_q, ans_rt["reply"])

        # P1-1: 真实业务员即使问“销量”也能精确识别
        ans_lin_q = _ask(boss_c, {"message": "林青的销量怎么样"})
        assert ans_lin_q["intent"] == "efficiency"
        assert "林青" in str(ans_lin_q["reply"])

        ans_zhang = _ask(boss_c, {"message": "业务员张三的业绩怎么样"})
        assert ans_zhang["intent"] == "efficiency"
        assert "未在当前账套业务员名单中找到「张三」" in str(ans_zhang["reply"])

        # P1-D + R4 P1-2: 泛指及括号内泛称/品牌名均不误报未找到门店，且不阻断 SKU 四层诊断
        for generic_payload in (
            {"message": "为什么小超市不拿货了"},
            {"message": "连锁便利店为什么不拿货"},
            {"message": "为什么小超市不进货了", "intent": "growth_meta_diagnosis"},
            {"message": "「超市」为什么不拿货了"},
            {"message": "「重点门店」为什么不拿货了"},
            {"message": "「农夫山泉」为什么不拿货了"},
            {"message": "「农夫山泉」为什么停购了", "intent": "growth_meta_diagnosis"},
        ):
            ans_gs = _ask(boss_c, generic_payload)
            assert ans_gs["intent"] == "growth_meta_diagnosis"
            assert "没有找到门店" not in str(ans_gs["reply"]), (generic_payload, ans_gs["reply"])

        ans_fake_store = _ask(boss_c, {"message": "不存在的宇宙超市为什么不拿货"})
        assert ans_fake_store["intent"] == "growth_meta_diagnosis"
        assert "没有找到门店" in str(ans_fake_store["reply"])
        assert "你没点具体店名" not in str(ans_fake_store["reply"])

        ans_bh = _ask(boss_c, {"message": "公司经营主要问题出在哪，为什么不赚钱"})
        assert "重点包括" in str(ans_bh["reply"]) or "未触发明显高危红线" in str(ans_bh["reply"])

        # 6) 本地模式全通道：闲聊/符号拦截（含显式 intent 覆盖）、方言重分类、10 分钟短追问继承
        for chitchat in ("   ", "🙂🙂🔥", "12345", "你好", "今天天气怎么样"):
            ans_c = _ask(boss_c, {"message": chitchat})
            assert ans_c["intent"] == "help", chitchat
        # P1-B: 路由层传入 explicit_intent="overview" 同样不可绕过闲聊/表情拦截
        ans_c_override = _ask(boss_c, {"message": "🙂", "intent": "overview"})
        assert ans_c_override["intent"] == "help", ans_c_override

        ans_dialect = _ask(boss_c, {"message": "本月毛里多少"})
        assert ans_dialect["intent"] == "margin_waterfall"

        ans_followup = _ask(
            boss_c,
            {
                "message": "那上个月呢",
                "prev_intent": "margin_waterfall",
                "prev_turn_ts": int(time.time()) - 20,
            },
        )
        assert ans_followup["intent"] == "margin_waterfall"

        # R4 P2-3: 未来时间戳不视为新鲜上下文（纯数字应落 help 而非继承旧意图）
        ans_future_ts = _ask(
            boss_c,
            {
                "message": "8000",
                "prev_intent": "overview",
                "prev_turn_ts": int(time.time()) + 30,
            },
        )
        assert ans_future_ts["intent"] == "help"

        # 7) 3 个曾经 100% 自我拒收的意图在原样复读下全部 llm_verified
        monkeypatch.setenv("SMB_ZERO_EGRESS", "0")
        filters = CockpitFilters(
            period_start="2026-09-01",
            period_end="2026-10-01",
            as_of_date="2026-09-30",
        )
        boss_viewer = ViewerContext(
            tenant_id=DEMO_TENANT,
            user_id=u_boss,
            username=u_boss,
            display_name="审计老板",
            role="boss",
            auth_method="session",
            is_demo=False,
        )
        for echo_intent, echo_msg in (
            ("top_products_customers", "畅销商品和沉默门店有哪些？"),
            ("fulfillment", "仓配发货时效怎么样？"),
            ("weekly", "最近几周销售走势如何？"),
        ):
            with http_readonly_rls_session(
                DEMO_TENANT, boss_viewer.user_id, "boss", engine=app_engine
            ) as sess:
                draft, pctx = ai_advisor.build_advisor_draft(
                    sess,
                    boss_viewer,
                    filters,
                    message=echo_msg,
                    explicit_intent=echo_intent,
                    allow_llm_polish=True,
                )
                assert "top_rank_count" not in pctx.safe_tool_rows[0]
                assert "top_n" not in pctx.safe_tool_rows[0]
            gw = _EchoGateway()
            polished = ai_advisor.maybe_polish_advisor_reply(
                draft, pctx, gateway=gw, authenticated_role="boss"  # type: ignore[arg-type]
            )
            assert gw.called == 1, echo_intent
            assert polished.engine_mode == "llm_verified", (echo_intent, polished.reply)
    finally:
        _cleanup_users(admin_engine, DEMO_TENANT, usernames)
