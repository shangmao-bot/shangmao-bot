"""V21-WO-12 总联调零到一发版演练：初始化 → 分权 → 扫码 → 热更新 → MCP → 群早晚报 → 离职秒踢。"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import contains_sensitive_sales_keys
from shangmao.auth.api_tokens import lookup_api_token
from shangmao.auth.rate_limit import get_login_rate_limiter
from shangmao.mcp_server.server import _session_to_viewer
from shangmao.mcp_server.tools import ShangmaoMcpToolset
from shangmao.updater.trust import generate_ed25519_keypair
from tests.contract.test_v21_wo07_board_pack_hotfix_contract import (
    EXAMPLES_DIR,
    _pack_example_dir_to_bytes,
)
from tests.contract.test_v21_wo10_mcp_server_and_tokens_contract import (
    _seed_wo10_business_data,
)
from tests.contract.test_v21_wo11_im_webhooks_contract import _cleanup_wo11_tenant

pytestmark = pytest.mark.contract
_CSRF = {"X-SMB-CSRF": "1"}
_IPHONE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
)
_PC_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def test_v21_end_to_end_zero_to_one_launch_drill(
    admin_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """端到端模拟首装企业从 /setup 到全链路闭环的完整 V2.1 演练。"""
    get_login_rate_limiter().reset()
    monkeypatch.setenv("SMB_ENVIRONMENT", "local")
    monkeypatch.setenv("SMB_DEMO_MODE", "0")
    monkeypatch.setenv("SMB_LINK_SECRET", "wo12-launch-drill-secret-32-bytes-ok!")
    tid = f"t_wo12_{uuid4().hex[:6]}"
    priv_b64, pub_b64 = generate_ed25519_keypair()
    key_id = "wo12-drill-key"
    monkeypatch.setenv("SMB_EXTRA_TRUSTED_PUBKEY", f"{key_id}:{pub_b64}")

    sent_webhooks: list[tuple[str, dict]] = []

    def _wh_handler(req: httpx.Request) -> httpx.Response:
        sent_webhooks.append((str(req.url), json.loads(req.content.decode("utf-8"))))
        return httpx.Response(200, json={"errcode": 0, "code": 0, "errmsg": "ok"})

    try:
        # 0. 清空历史测试账号模拟全新空白安装，并灌入 L1 合成经营账套
        with Session(admin_engine) as s, s.begin():
            s.execute(text("DELETE FROM sys_qr_login_tokens"))
            s.execute(text("DELETE FROM sys_api_tokens"))
            s.execute(text("DELETE FROM sys_sessions"))
            s.execute(text("DELETE FROM sys_auth_audit_logs"))
            s.execute(text("DELETE FROM sys_users"))
        _seed_wo10_business_data(admin_engine, tid)

        app = create_app(
            webhook_http_client_factory=lambda: httpx.Client(
                transport=httpx.MockTransport(_wh_handler)
            )
        )

        # 1. /setup 开箱初始化首位老板账号（电脑端自动进 /cockpit），二次重复初始化被 409 阻断
        boss_c = TestClient(app)
        r_setup = boss_c.post(
            "/api/auth/setup",
            headers={**_CSRF, "User-Agent": _PC_UA},
            json={
                "tenant_id": tid,
                "username": "boss_launch",
                "display_name": "首发老板",
                "role": "boss",
                "password": "LaunchBoss2026!Pass",
            },
        )
        assert r_setup.status_code == 201, r_setup.text
        assert r_setup.json()["redirect"] == "/cockpit"
        assert (
            boss_c.post(
                "/api/auth/setup",
                headers=_CSRF,
                json={
                    "tenant_id": tid,
                    "username": "hacker",
                    "display_name": "抢注者",
                    "role": "admin",
                    "password": "HackerPass2026!",
                },
            ).status_code
            == 409
        )

        # 2. 老板创建业务员账号；业务员手机登录自动进 /m 且仅见自己片区、零成本泄露
        r_mk_sales = boss_c.post(
            "/api/admin/users",
            headers=_CSRF,
            json={
                "username": "rep_launch",
                "display_name": "首发业务员",
                "role": "sales",
                "sales_rep_id": "张三",
                "password": "LaunchSales2026!",
            },
        )
        assert r_mk_sales.status_code == 201, r_mk_sales.text
        sales_pk = r_mk_sales.json()["user"]["user_pk"]

        sales_c = TestClient(app)
        r_sl = sales_c.post(
            "/api/auth/login",
            headers={**_CSRF, "User-Agent": _IPHONE_UA},
            json={"username": "rep_launch", "password": "LaunchSales2026!"},
        )
        assert r_sl.status_code == 200
        assert r_sl.json()["redirect"] == "/m"
        assert sales_c.get("/api/workbench/finance").status_code == 403

        # 3. 老板签发 60 秒手机扫码授权码 -> 手机扫码解析并核销成功 -> 重放被拒（401）
        from urllib.parse import parse_qs, urlparse

        r_qr = boss_c.post("/api/auth/qr/issue", headers=_CSRF, json={"mode": "current"})
        assert r_qr.status_code == 201, r_qr.text
        qr_body = r_qr.json()
        assert "<svg" in qr_body["svg"]
        qr_token = parse_qs(urlparse(qr_body["login_url"]).query)["t"][0]
        phone_c = TestClient(app)
        r_red = phone_c.post("/api/auth/qr/redeem", headers=_CSRF, json={"token": qr_token})
        assert r_red.status_code == 200, r_red.text
        assert r_red.json()["redirect"] == "/m"
        assert (
            phone_c.post("/api/auth/qr/redeem", headers=_CSRF, json={"token": qr_token}).status_code
            == 401
        )

        # 4. 老板免重启热安装签名官方看板包 -> 老板可读，业务员被硬拦截 -> 验证正常存在
        pack_zip = _pack_example_dir_to_bytes(
            Path(EXAMPLES_DIR) / "expiry-slow-moving-monitor",
            priv_b64=priv_b64,
            key_id=key_id,
        )
        r_pack = boss_c.post(
            "/api/admin/updates/packs/install-local",
            headers=_CSRF,
            json={"pack_b64": base64.b64encode(pack_zip).decode("ascii")},
        )
        assert r_pack.status_code == 200, r_pack.text

        # 5. 老板与业务员各自生成个人只读 API Token -> 通过 MCP 核验数值 100% 一致与权限硬隔离
        boss_tok = boss_c.post(
            "/api/auth/api-tokens",
            headers=_CSRF,
            json={"label": "老板MCP演练", "ttl_days": 90},
        ).json()["token"]
        sales_tok = sales_c.post(
            "/api/auth/api-tokens",
            headers=_CSRF,
            json={"label": "业务员MCP演练", "ttl_days": 30},
        ).json()["token"]

        def _resolve_tok(raw: str):
            sess = lookup_api_token(raw, touch=True)
            if sess is None:
                raise PermissionError("401: revoked")
            return _session_to_viewer(sess)

        boss_mcp = ShangmaoMcpToolset(lambda: _resolve_tok(boss_tok))
        sales_mcp = ShangmaoMcpToolset(lambda: _resolve_tok(sales_tok))

        ov_http = boss_c.get(
            "/api/workbench/overview?period_start=2026-06-01&period_end=2026-07-01"
        ).json()["data"]
        ov_mcp = boss_mcp.get_company_overview(
            period_start="2026-06-01", period_end="2026-07-01"
        )
        assert ov_mcp["data"] == ov_http
        assert ov_mcp["data"]["kpi"]["gross_sales_cents"] == 150000

        boards = boss_mcp.list_and_query_custom_boards()["boards"]
        hotfix_slug = next(
            b["slug"] for b in boards if b.get("source_pack_id") == "expiry-slow-moving-monitor"
        )
        assert (
            boss_mcp.list_and_query_custom_boards(slug=hotfix_slug)["board_data"]["module"]["slug"]
            == hotfix_slug
        )

        sales_ov = sales_mcp.get_company_overview(
            period_start="2026-06-01", period_end="2026-07-01"
        )
        assert sales_ov["data"]["kpi"]["gross_sales_cents"] == 50000
        assert contains_sensitive_sales_keys(sales_ov) == []
        with pytest.raises(PermissionError, match="403"):
            sales_mcp.get_gross_margin_waterfall(
                baseline_period="2026-05", current_period="2026-06"
            )
        with pytest.raises(PermissionError, match=r"403|404"):
            sales_mcp.list_and_query_custom_boards(slug=hotfix_slug)

        # 6. 老板配置企微高管群 & 飞书业务群早晚报并发送测试日报（业务群零成本毛利泄露）
        wc_sub = boss_c.post(
            "/api/admin/webhooks",
            headers=_CSRF,
            json={
                "name": "演练高管群",
                "channel": "wecom_webhook",
                "webhook_url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=drill123456",
                "audience_level": "executive",
            },
        ).json()["subscription"]["subscription_id"]
        fs_sub = boss_c.post(
            "/api/admin/webhooks",
            headers=_CSRF,
            json={
                "name": "演练业务群",
                "channel": "feishu_webhook",
                "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/drill123456",
                "audience_level": "sales_team",
            },
        ).json()["subscription"]["subscription_id"]
        assert (
            boss_c.post(
                f"/api/admin/webhooks/{wc_sub}/test",
                headers=_CSRF,
                json={"report_date": "2026-06-15"},
            ).json()["ok"]
            is True
        )
        r_fs_test = boss_c.post(
            f"/api/admin/webhooks/{fs_sub}/test",
            headers=_CSRF,
            json={"report_date": "2026-06-15"},
        ).json()
        assert r_fs_test["ok"] is True
        assert "毛利" not in json.dumps(r_fs_test["brief_preview"], ensure_ascii=False)
        assert len(sent_webhooks) == 2

        # 7. 离职停用业务员 -> 网页会话与 MCP 只读密钥同步秒级失效
        assert (
            boss_c.patch(
                f"/api/admin/users/{sales_pk}",
                headers=_CSRF,
                json={"is_active": False},
            ).status_code
            == 200
        )
        assert sales_c.get("/api/workbench/bootstrap").status_code == 401
        with pytest.raises(PermissionError, match="401"):
            sales_mcp.get_cockpit_links()
    finally:
        _cleanup_wo11_tenant(admin_engine, tid)
