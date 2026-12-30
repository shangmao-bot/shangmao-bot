"""V21-WO-11 契约测试：群机器人早晚报 CRUD、测试推送、三平台送达重试、业务群防泄密与调度闭环。"""

from __future__ import annotations

import json
from datetime import date
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from shangmao.api.app import create_app
from shangmao.auth.rate_limit import get_login_rate_limiter
from shangmao.auth.service import create_user_account
from shangmao.db.engine import app_engine
from shangmao.db.session import rls_session
from shangmao.im.webhooks import (
    GroupBriefContent,
    WebhookSubscription,
    deliver_webhook_brief,
    get_webhook_subscription,
)
from shangmao.scheduler.jobs import (
    IM_EVENING_WEBHOOKS_JOB_ID,
    IM_MORNING_WEBHOOKS_JOB_ID,
    create_scheduler,
    run_im_webhook_briefs_cycle,
)
from tests.contract.test_v21_wo10_mcp_server_and_tokens_contract import (
    _cleanup_wo10_tenant,
    _seed_wo10_business_data,
)

pytestmark = pytest.mark.contract
_CSRF = {"X-SMB-CSRF": "1"}


def _cleanup_wo11_tenant(admin_engine: Engine, tid: str) -> None:
    with Session(admin_engine) as s, s.begin():
        s.execute(text("DELETE FROM im_webhook_delivery_logs WHERE tenant_id = :t"), {"t": tid})
        s.execute(text("DELETE FROM im_webhook_subscriptions WHERE tenant_id = :t"), {"t": tid})
    _cleanup_wo10_tenant(admin_engine, tid)


def test_webhook_admin_api_test_delivery_retry_sensitive_block_and_scheduler(
    admin_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    get_login_rate_limiter().reset()
    monkeypatch.setenv("SMB_ENVIRONMENT", "local")
    monkeypatch.setenv("SMB_DEMO_MODE", "0")
    tid = f"t_wo11_{uuid4().hex[:6]}"

    captured_requests: list[tuple[str, dict]] = []
    flaky_state = {"ding_fails_left": 2}

    def _mock_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        url_str = str(req.url)
        captured_requests.append((url_str, body))
        if "oapi.dingtalk.com" in url_str:
            if flaky_state["ding_fails_left"] > 0:
                flaky_state["ding_fails_left"] -= 1
                return httpx.Response(502, json={"errcode": 502, "errmsg": "upstream busy"})
            return httpx.Response(200, json={"errcode": 0, "errmsg": "ok"})
        if "open.feishu.cn" in url_str:
            return httpx.Response(200, json={"code": 0, "msg": "success"})
        return httpx.Response(200, json={"errcode": 0, "errmsg": "ok"})

    def _make_mock_client() -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(_mock_handler))

    try:
        _seed_wo10_business_data(admin_engine, tid)
        with Session(admin_engine) as s, s.begin():
            create_user_account(
                s,
                tenant_id=tid,
                username="boss11",
                display_name="十一号老板",
                role="boss",
                password="BossWebhook2026!",
            )
            create_user_account(
                s,
                tenant_id=tid,
                username="sales11",
                display_name="十一号业务员",
                role="sales",
                sales_rep_id="张三",
                password="SalesWebhook2026!",
            )

        app = create_app(webhook_http_client_factory=_make_mock_client)
        boss_c = TestClient(app)
        sales_c = TestClient(app)
        assert (
            boss_c.post(
                "/api/auth/login",
                headers=_CSRF,
                json={"username": "boss11", "password": "BossWebhook2026!"},
            ).status_code
            == 200
        )
        assert (
            sales_c.post(
                "/api/auth/login",
                headers=_CSRF,
                json={"username": "sales11", "password": "SalesWebhook2026!"},
            ).status_code
            == 200
        )

        # 1. 非老板/管理员一律 403
        assert sales_c.get("/api/admin/webhooks").status_code == 403
        assert (
            sales_c.post(
                "/api/admin/webhooks",
                headers=_CSRF,
                json={
                    "name": "非法",
                    "channel": "wecom_webhook",
                    "webhook_url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=12345678",
                },
            ).status_code
            == 403
        )

        # 2. SSRF 恶意地址创建即 422 拒绝
        r_ssrf = boss_c.post(
            "/api/admin/webhooks",
            headers=_CSRF,
            json={
                "name": "内网探测",
                "channel": "wecom_webhook",
                "webhook_url": "https://127.0.0.1/steal",
                "audience_level": "executive",
            },
        )
        assert r_ssrf.status_code == 422
        assert "SSRF" in r_ssrf.text

        # 3. 老板创建三平台订阅（企微高管群 / 飞书业务群 / 钉钉加签高管群）
        r_wc = boss_c.post(
            "/api/admin/webhooks",
            headers=_CSRF,
            json={
                "name": "企微老板经营群",
                "channel": "wecom_webhook",
                "webhook_url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=wecomsecret9999",
                "audience_level": "executive",
                "schedule_kind": "both",
                "cockpit_base_url": "https://bot.demo.example",
            },
        )
        assert r_wc.status_code == 201, r_wc.text
        wc_id = r_wc.json()["subscription"]["subscription_id"]
        assert "wecomsecret9999" not in r_wc.json()["subscription"]["webhook_url_masked"]

        r_fs = boss_c.post(
            "/api/admin/webhooks",
            headers=_CSRF,
            json={
                "name": "飞书业务动销群",
                "channel": "feishu_webhook",
                "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/feishutoken99999",
                "sign_secret": "feishu-sign-secret",
                "audience_level": "sales_team",
                "schedule_kind": "both",
                "cockpit_base_url": "https://bot.demo.example",
            },
        )
        assert r_fs.status_code == 201, r_fs.text
        fs_id = r_fs.json()["subscription"]["subscription_id"]
        assert r_fs.json()["subscription"]["has_sign_secret"] is True
        assert "feishu-sign-secret" not in r_fs.text

        r_dt = boss_c.post(
            "/api/admin/webhooks",
            headers=_CSRF,
            json={
                "name": "钉钉高管早晚报群",
                "channel": "dingtalk_webhook",
                "webhook_url": "https://oapi.dingtalk.com/robot/send?access_token=dingtoken99999",
                "sign_secret": "SEC_dingtalk_secret",
                "audience_level": "executive",
                "schedule_kind": "evening",
                "cockpit_base_url": "https://bot.demo.example",
            },
        )
        assert r_dt.status_code == 201, r_dt.text
        dt_id = r_dt.json()["subscription"]["subscription_id"]

        # 4. 点击「发送一条测试日报」：
        #    - 企微高管群含毛利与安全带；
        #    - 飞书业务群带签名且零成本毛利；
        #    - 钉钉前两次 502 自动重试并在第 3 次成功（attempts == 3）且携带签名参数
        r_t_wc = boss_c.post(
            f"/api/admin/webhooks/{wc_id}/test",
            headers=_CSRF,
            json={"report_date": "2026-06-15"},
        )
        assert r_t_wc.status_code == 200
        assert r_t_wc.json()["ok"] is True
        assert r_t_wc.json()["outcome"]["attempts"] == 1
        assert "毛利一" in json.dumps(r_t_wc.json()["brief_preview"], ensure_ascii=False)

        r_t_fs = boss_c.post(
            f"/api/admin/webhooks/{fs_id}/test",
            headers=_CSRF,
            json={"report_date": "2026-06-15"},
        )
        assert r_t_fs.status_code == 200
        assert r_t_fs.json()["ok"] is True
        fs_preview_str = json.dumps(r_t_fs.json()["brief_preview"], ensure_ascii=False)
        assert "毛利" not in fs_preview_str
        assert "成本" not in fs_preview_str

        r_t_dt = boss_c.post(
            f"/api/admin/webhooks/{dt_id}/test",
            headers=_CSRF,
            json={"report_date": "2026-06-15"},
        )
        assert r_t_dt.status_code == 200
        assert r_t_dt.json()["ok"] is True
        assert r_t_dt.json()["outcome"]["attempts"] == 3
        dt_sent_urls = [u for u, _ in captured_requests if "oapi.dingtalk.com" in u]
        assert len(dt_sent_urls) == 3
        assert "timestamp=" in dt_sent_urls[-1]
        assert "sign=" in dt_sent_urls[-1]

        # 5. 若业务群载荷误混入敏感词 -> 二次扫雷硬拦截、0 次外发、写 blocked_sensitive 日志
        req_count_before = len(captured_requests)
        with rls_session(tid, "boss11", "boss", engine=app_engine()) as rs:
            fs_sub = get_webhook_subscription(rs, tenant_id=tid, subscription_id=fs_id)
            assert isinstance(fs_sub, WebhookSubscription)
            leaky_brief = GroupBriefContent(
                title="业务群测试",
                report_kind="test",
                report_date="2026-06-15",
                audience_level="sales_team",
                highlights=("异常混入：本月毛利 12,000 元",),
                footnote="test",
                pc_url="https://bot.demo.example/cockpit",
                mobile_url="https://bot.demo.example/m",
                structured_metrics={"gross_profit_cents": 1200000},
            )
            blocked_out = deliver_webhook_brief(
                rs,
                fs_sub,
                leaky_brief,
                triggered_by="test_guard",
                http_client=_make_mock_client(),
                backoff_seconds=0.0,
            )
        assert blocked_out.status == "blocked_sensitive"
        assert blocked_out.attempts == 0
        assert len(captured_requests) == req_count_before

        # 6. 调度器早报/晚报任务注册 + run_im_webhook_briefs_cycle 仅触发匹配节奏的启用群
        sched = create_scheduler(
            im_morning_webhooks=lambda: None,
            im_evening_webhooks=lambda: None,
        )
        job_ids = {j.id for j in sched.get_jobs()}
        assert IM_MORNING_WEBHOOKS_JOB_ID in job_ids
        assert IM_EVENING_WEBHOOKS_JOB_ID in job_ids

        # morning 节奏只命中 wecom(both) + feishu(both)，不命中 dingtalk(evening)
        with _make_mock_client() as hc:
            cycle_res = run_im_webhook_briefs_cycle(
                tid,
                report_kind="morning",
                report_date=date(2026, 6, 15),
                http_client=hc,
                backoff_seconds=0.0,
            )
        assert cycle_res["total_matched"] == 2
        assert cycle_res["sent_count"] == 2
        assert cycle_res["blocked_count"] == 0

        # 7. 查询管理接口确认全部送达与拦截日志留痕完整
        list_resp = boss_c.get("/api/admin/webhooks")
        assert list_resp.status_code == 200
        statuses = [item["status"] for item in list_resp.json()["logs"]]
        assert "sent" in statuses
        assert "blocked_sensitive" in statuses

        # 8. 暂停 + 删除订阅
        assert (
            boss_c.patch(
                f"/api/admin/webhooks/{wc_id}", headers=_CSRF, json={"is_enabled": False}
            ).status_code
            == 200
        )
        assert (
            boss_c.delete(f"/api/admin/webhooks/{wc_id}", headers=_CSRF).status_code == 200
        )
    finally:
        _cleanup_wo11_tenant(admin_engine, tid)
