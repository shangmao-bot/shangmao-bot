"""V21-WO-06 契约测试：局域网 Host 防护、离线手机扫码、60 秒一次性票据与外网 HTTPS 配置。"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.app import create_app
from shangmao.auth.rate_limit import get_login_rate_limiter
from shangmao.auth.service import create_user_account
from shangmao.auth.sessions import SESSION_COOKIE_NAME

pytestmark = pytest.mark.contract

_CSRF = {"X-SMB-CSRF": "1"}


def _seed_wo06_users(admin_engine, seed) -> tuple[str, int, int]:
    t = seed.tenant_id
    with Session(admin_engine) as s, s.begin():
        s.execute(text("DELETE FROM sys_users"))
        s.execute(text("DELETE FROM sys_auth_audit_logs"))
        boss = create_user_account(
            s,
            tenant_id=t,
            username="boss_qr",
            display_name="林老板",
            role="boss",
            password="BossQrPass2026!",
        )
        sales = create_user_account(
            s,
            tenant_id=t,
            username="sales_qr",
            display_name="小陈业务员",
            role="sales",
            sales_rep_id="陈小二",
            password="SalesQrPass2026!",
        )
    return t, boss.user_pk, sales.user_pk


def test_qr_login_page_and_mobile_qr_offline_svg_end_to_end(
    admin_engine, seed, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """全链路验证：离线 SVG 二维码、60 秒一次性票据与外网 HTTPS + Host 白名单联动。"""
    monkeypatch.delenv("SMB_PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("SMB_ALLOWED_HOSTS", raising=False)
    get_login_rate_limiter().reset()

    _t, boss_pk, sales_pk = _seed_wo06_users(admin_engine, seed)
    # 模拟局域网受保护模式：显式启用 Host 白名单 + 独立实例配置目录
    app = create_app(config_dir=tmp_path, allowed_hosts=["192.168.10.88"])

    # 1) 局域网 Host 白名单放行 192.168.10.88 与 127.0.0.1，拒绝陌生恶意 Host（防 DNS Rebinding）
    lan_hdr = {"Host": "192.168.10.88:8000"}
    boss_client = TestClient(app)
    assert boss_client.get("/healthz", headers=lan_hdr).status_code == 200
    assert boss_client.get("/healthz", headers={"Host": "attacker.evil.invalid"}).status_code == 400

    # 2) /qr-login 落地页零外链、strict CSP、no-referrer、AGPL 页脚
    qr_page = boss_client.get("/qr-login", headers=lan_hdr)
    assert qr_page.status_code == 200
    assert "MITNC-1.0" in qr_page.text
    assert qr_page.headers.get("referrer-policy") == "no-referrer"
    assert "no-store" in qr_page.headers.get("cache-control", "")
    assert "script-src 'self'" in qr_page.headers.get("content-security-policy", "")
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", qr_page.text, re.I)

    # 未登录访问 /cockpit 服务端 302 跳转至 /login
    unauth_ck = boss_client.get("/cockpit", headers=lan_hdr, follow_redirects=False)
    assert unauth_ck.status_code == 302
    assert unauth_ck.headers["location"] == "/login?next=/cockpit"

    # 3) 老板登录 -> 检查 /cockpit 手机扫码入口 -> 获取局域网离线 SVG 二维码
    login_r = boss_client.post(
        "/api/auth/login",
        headers={**lan_hdr, **_CSRF},
        json={"username": "boss_qr", "password": "BossQrPass2026!"},
    )
    assert login_r.status_code == 200

    # /cockpit 含手机扫码按钮与离线二维码脚本
    ck_html = boss_client.get("/cockpit", headers=lan_hdr).text
    assert 'id="btn-mobile-qr"' in ck_html
    assert "/static/cockpit/mobile_qr.js" in ck_html

    mq = boss_client.get("/api/access/mobile-qr", headers=lan_hdr)
    assert mq.status_code == 200
    mq_body = mq.json()
    assert mq_body["one_click_qr_supported"] is True
    assert mq_body["can_manage_remote"] is True
    assert mq_body["public_entry"] is None
    assert len(mq_body["lan_entries"]) >= 1
    assert mq_body["lan_entries"][0]["svg"].startswith("<svg ")

    # 4) 签发 60 秒一次性手机扫码授权码 -> 手机端核销 -> 获取真实 Session Cookie -> 重放被拒
    issue_r = boss_client.post(
        "/api/auth/qr/issue",
        headers={**lan_hdr, **_CSRF},
        json={"mode": "current", "ttl_seconds": 60},
    )
    assert issue_r.status_code == 201, issue_r.text
    issued = issue_r.json()
    assert issued["svg"].startswith("<svg ")
    raw_ticket = parse_qs(urlparse(issued["login_url"]).query)["t"][0]
    assert raw_ticket.startswith("smb_qr_")

    mobile_client = TestClient(app)
    redeem_r = mobile_client.post(
        "/api/auth/qr/redeem",
        headers={**lan_hdr, **_CSRF},
        json={"token": raw_ticket},
    )
    assert redeem_r.status_code == 200, redeem_r.text
    assert redeem_r.json()["redirect"] == "/m"
    assert SESSION_COOKIE_NAME in mobile_client.cookies
    assert mobile_client.get("/api/auth/me", headers=lan_hdr).json()["username"] == "boss_qr"

    # 重放同一票据 -> 401 拒绝
    replay_r = TestClient(app).post(
        "/api/auth/qr/redeem",
        headers={**lan_hdr, **_CSRF},
        json={"token": raw_ticket},
    )
    assert replay_r.status_code == 401

    # 5) 过期票据 -> 401 拒绝
    issue_exp = boss_client.post(
        "/api/auth/qr/issue",
        headers={**lan_hdr, **_CSRF},
        json={"mode": "current", "ttl_seconds": 60},
    )
    assert issue_exp.status_code == 201
    exp_qr_id = issue_exp.json()["qr_id"]
    exp_token = parse_qs(urlparse(issue_exp.json()["login_url"]).query)["t"][0]
    with Session(admin_engine) as s, s.begin():
        s.execute(
            text(
                "UPDATE sys_qr_login_tokens SET expires_at = now() - interval '5 seconds'"
                " WHERE qr_id = :qid"
            ),
            {"qid": exp_qr_id},
        )
    assert (
        TestClient(app)
        .post("/api/auth/qr/redeem", headers={**lan_hdr, **_CSRF}, json={"token": exp_token})
        .status_code
        == 401
    )

    # 6) 主动撤销票据 -> 401 拒绝
    issue_rev = boss_client.post(
        "/api/auth/qr/issue",
        headers={**lan_hdr, **_CSRF},
        json={"mode": "current", "ttl_seconds": 60},
    )
    rev_qr_id = issue_rev.json()["qr_id"]
    rev_token = parse_qs(urlparse(issue_rev.json()["login_url"]).query)["t"][0]
    rev_r = boss_client.post(f"/api/auth/qr/{rev_qr_id}/revoke", headers={**lan_hdr, **_CSRF})
    assert rev_r.status_code == 200
    assert rev_r.json()["revoked"] is True
    assert (
        TestClient(app)
        .post("/api/auth/qr/redeem", headers={**lan_hdr, **_CSRF}, json={"token": rev_token})
        .status_code
        == 401
    )

    # 7) 业务员登录：禁止代老板签发扫码票据（403），禁止修改外网配置（403）
    sales_client = TestClient(app)
    assert (
        sales_client.post(
            "/api/auth/login",
            headers={**lan_hdr, **_CSRF},
            json={"username": "sales_qr", "password": "SalesQrPass2026!"},
        ).status_code
        == 200
    )
    forbid_qr = sales_client.post(
        "/api/auth/qr/issue",
        headers={**lan_hdr, **_CSRF},
        json={"mode": "current", "target_user_pk": boss_pk},
    )
    assert forbid_qr.status_code == 403
    assert (
        sales_client.put(
            "/api/admin/remote-access",
            headers={**lan_hdr, **_CSRF},
            json={"public_base_url": "https://bot.company-demo.example"},
        ).status_code
        == 403
    )

    # 8) 老板配置外网 HTTPS 域名：拒明文 http://，保存 https:// 后动态生效于 Host 白名单与扫码接口
    bad_http = boss_client.put(
        "/api/admin/remote-access",
        headers={**lan_hdr, **_CSRF},
        json={"public_base_url": "http://bot.company-demo.example"},
    )
    assert bad_http.status_code == 422

    save_ok = boss_client.put(
        "/api/admin/remote-access",
        headers={**lan_hdr, **_CSRF},
        json={"public_base_url": "https://bot.company-demo.example"},
    )
    assert save_ok.status_code == 200
    assert save_ok.json()["public_base_url"] == "https://bot.company-demo.example"

    # 无需重启，Host 白名单立刻放行已保存的外网 HTTPS 域名！
    assert (
        boss_client.get("/healthz", headers={"Host": "bot.company-demo.example"}).status_code == 200
    )

    # 手机扫码接口立刻返回外网 HTTPS 离线 SVG 二维码，并支持按 public 模式签发 60 秒扫码授权码
    mq2 = boss_client.get("/api/access/mobile-qr", headers=lan_hdr).json()
    assert mq2["public_entry"] is not None
    assert mq2["public_entry"]["base_url"] == "https://bot.company-demo.example"
    assert mq2["public_entry"]["svg"].startswith("<svg ")

    pub_issue = boss_client.post(
        "/api/auth/qr/issue",
        headers={**lan_hdr, **_CSRF},
        json={"mode": "public", "target_user_pk": sales_pk, "ttl_seconds": 60},
    )
    assert pub_issue.status_code == 201
    assert pub_issue.json()["login_url"].startswith(
        "https://bot.company-demo.example/qr-login?t=smb_qr_"
    )
    # 核销后获得 sales 身份（严守 RLS，财务接口 403）
    sales_mob = TestClient(app)
    s_tok = parse_qs(urlparse(pub_issue.json()["login_url"]).query)["t"][0]
    s_red = sales_mob.post(
        "/api/auth/qr/redeem",
        headers={"Host": "bot.company-demo.example", **_CSRF},
        json={"token": s_tok},
    )
    assert s_red.status_code == 200
    assert s_red.json()["user"]["role"] == "sales"
    pub_hdr = {"Host": "bot.company-demo.example"}
    assert sales_mob.get("/api/workbench/finance", headers=pub_hdr).status_code == 403

    get_login_rate_limiter().reset()
    with Session(admin_engine) as s, s.begin():
        s.execute(text("DELETE FROM sys_auth_audit_logs"))
