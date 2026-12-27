"""V21-WO-09 契约测试：四套工作台统一顶栏导航、手机 UA 智能分流、零外链/零 XSS 与首页一键直达。"""

from __future__ import annotations

import re
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from shangmao.api.app import create_app
from shangmao.api.auth_routes import is_mobile_user_agent
from shangmao.auth.rate_limit import get_login_rate_limiter
from shangmao.auth.service import create_user_account

pytestmark = pytest.mark.contract

IPHONE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
)
ANDROID_UA = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36"
)
DESKTOP_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

_SCRIPT_TAG_RE = re.compile(r"<script(?P<attrs>[^>]*)>(?P<body>.*?)</script>", re.I | re.S)
_EXTERNAL_ASSET_RE = re.compile(r"""<(?:script|link)\b[^>]+(?:src|href)=["']https?://""", re.I)


def _cleanup_tenant(admin_engine: Engine, tid: str) -> None:
    with Session(admin_engine) as s, s.begin():
        s.execute(text("DELETE FROM sys_auth_audit_logs WHERE tenant_id = :t"), {"t": tid})
        s.execute(text("DELETE FROM sys_qr_login_tokens WHERE tenant_id = :t"), {"t": tid})
        s.execute(text("DELETE FROM sys_sessions WHERE tenant_id = :t"), {"t": tid})
        s.execute(text("DELETE FROM sys_users WHERE tenant_id = :t"), {"t": tid})


def test_is_mobile_user_agent_detection() -> None:
    assert is_mobile_user_agent(IPHONE_UA) is True
    assert is_mobile_user_agent(ANDROID_UA) is True
    assert is_mobile_user_agent("MicroMessenger/8.0.48 Mobile") is True
    assert is_mobile_user_agent(DESKTOP_UA) is False
    assert is_mobile_user_agent("") is False


def test_four_workbenches_unified_nav_zero_cdn_zero_inline_js_and_xss_safe(monkeypatch) -> None:
    monkeypatch.setenv("SMB_ENVIRONMENT", "local")
    monkeypatch.setenv("SMB_DEMO_MODE", "1")
    monkeypatch.setenv("SMB_LINK_SECRET", "wo09-unified-nav-synthetic-32bytes!!")
    app = create_app()
    client = TestClient(app)

    # 1. 四套主前端（Demo 放行态）+ 认证页面均零外链、零内联脚本、严格 script-src 'self' CSP
    for path in (
        "/",
        "/cockpit?demo=1",
        "/v2?demo=1",
        "/m?demo=1",
        "/cockpit/m?demo=1",
        "/login",
        "/setup",
    ):
        resp = client.get(path)
        assert resp.status_code == 200, f"{path} 返回非 200: {resp.status_code}"
        csp = resp.headers.get("content-security-policy", "")
        assert "script-src 'self'" in csp, f"{path} 缺少严格 CSP"
        html = resp.text
        assert not _EXTERNAL_ASSET_RE.search(html), f"{path} 存在外部 CDN 资源引用"
        for m in _SCRIPT_TAG_RE.finditer(html):
            attrs = m.group("attrs")
            body = m.group("body").strip()
            assert 'src="/static/' in attrs, f"{path} 存在非站内静态脚本标签: {attrs}"
            assert body == "", f"{path} 存在内联脚本内容: {body[:60]}"

    # 2. 桌面三套工作台（/、/cockpit、/v2）均挂载统一顶栏容器与样式/脚本 + AGPL 页脚
    for path, active_key in (("/", "home"), ("/cockpit?demo=1", "cockpit"), ("/v2?demo=1", "v2")):
        html = client.get(path).text
        assert f'id="smb-unified-bar" data-active="{active_key}"' in html
        assert "/static/cockpit/unified_nav.css" in html
        assert "/static/cockpit/unified_nav.js" in html
        assert "MITNC-1.0" in html

    # 3. 手机端（/m、/cockpit/m）加载 unified_nav.js 并保留 #m-role-pill / #m-sheet 与 AGPL 页脚
    for path in ("/m?demo=1", "/cockpit/m?demo=1"):
        html = client.get(path).text
        assert 'id="m-role-pill"' in html
        assert 'id="m-sheet"' in html
        assert "/static/cockpit/unified_nav.js" in html
        assert "MITNC-1.0" in html

    # 4. 统一导航静态资源可读，且 unified_nav.js 零 innerHTML / eval（防 DOM XSS）
    js_resp = client.get("/static/cockpit/unified_nav.js")
    css_resp = client.get("/static/cockpit/unified_nav.css")
    assert js_resp.status_code == 200
    assert css_resp.status_code == 200
    js_src = js_resp.text
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert forbidden not in js_src, f"unified_nav.js 不得使用 {forbidden}"
    for nav_label in ("经营全貌驾驶舱", "今日要办与核验", "原单与本体", "权限管理", "看板热更新"):
        assert nav_label in js_src

    # 5. Demo 模式首页 CTA 自动透传 ?demo=1
    demo_home = client.get("/?demo=1")
    assert demo_home.status_code == 200
    assert 'href="/cockpit?demo=1"' in demo_home.text
    assert 'href="/v2?demo=1"' in demo_home.text
    assert 'href="/m?demo=1"' in demo_home.text


def test_mobile_ua_auto_redirect_and_role_aware_home_cta(
    admin_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    get_login_rate_limiter().reset()
    monkeypatch.setenv("SMB_ENVIRONMENT", "local")
    monkeypatch.setenv("SMB_DEMO_MODE", "0")
    tid = f"t_wo09_nav_{uuid4().hex[:6]}"
    try:
        with Session(admin_engine) as s, s.begin():
            s.execute(text("DELETE FROM sys_auth_audit_logs"))
            create_user_account(
                s,
                tenant_id=tid,
                username="boss_nav",
                display_name='张总<img src=x onerror="alert(1)">',
                role="boss",
                password="BossNavPass2026!",
            )
            create_user_account(
                s,
                tenant_id=tid,
                username="sales_nav",
                display_name="小王",
                role="sales",
                sales_rep_id="王五",
                password="SalesNavPass2026!",
            )

        app = create_app()
        csrf = {"X-SMB-CSRF": "1"}

        # 1. 未登录首页展示登录直达经营全貌按钮
        anon = TestClient(app)
        r_anon = anon.get("/")
        assert r_anon.status_code == 200
        assert "登录进入经营全貌" in r_anon.text
        assert 'href="/login"' in r_anon.text

        # 2. 电脑端登录（未指定 next_url）-> 自动直达 /cockpit
        pc_client = TestClient(app)
        r_pc = pc_client.post(
            "/api/auth/login",
            headers={**csrf, "User-Agent": DESKTOP_UA},
            json={"username": "boss_nav", "password": "BossNavPass2026!"},
        )
        assert r_pc.status_code == 200
        assert r_pc.json()["redirect"] == "/cockpit"

        # 老板登录后访问 / ：一键直达经营全貌 + 全盘描述 + /api/auth/me 权限标记正确
        r_boss_home = pc_client.get("/")
        assert r_boss_home.status_code == 200
        assert "进入经营全貌驾驶舱" in r_boss_home.text
        assert "3 秒看清公司全盘经营全貌" in r_boss_home.text
        assert '<img src=x onerror="alert(1)">' not in r_boss_home.text

        me_boss = pc_client.get("/api/auth/me").json()
        assert me_boss["role"] == "boss"
        assert me_boss["can_manage_users"] is True
        assert me_boss["auth_method"] == "session"
        assert me_boss["display_name"] == '张总<img src=x onerror="alert(1)">'

        # 3. 手机端（iPhone / Android）登录（未指定 next_url）-> 自动直达 /m
        for ua in (IPHONE_UA, ANDROID_UA):
            m_client = TestClient(app)
            r_m = m_client.post(
                "/api/auth/login",
                headers={**csrf, "User-Agent": ua},
                json={"username": "boss_nav", "password": "BossNavPass2026!"},
            )
            assert r_m.status_code == 200
            assert r_m.json()["redirect"] == "/m"

        # 4. 手机端显式指定合法 next_url="/v2" 时尊重用户目标；非法外站 URL 洗回 /m
        m_v2 = TestClient(app).post(
            "/api/auth/login",
            headers={**csrf, "User-Agent": IPHONE_UA},
            json={"username": "boss_nav", "password": "BossNavPass2026!", "next_url": "/v2"},
        )
        assert m_v2.status_code == 200
        assert m_v2.json()["redirect"] == "/v2"

        m_evil = TestClient(app).post(
            "/api/auth/login",
            headers={**csrf, "User-Agent": IPHONE_UA},
            json={
                "username": "boss_nav",
                "password": "BossNavPass2026!",
                "next_url": "https://evil.example/phish",
            },
        )
        assert m_evil.status_code == 200
        assert m_evil.json()["redirect"] == "/m"

        pc_evil = TestClient(app).post(
            "/api/auth/login",
            headers={**csrf, "User-Agent": DESKTOP_UA},
            json={
                "username": "boss_nav",
                "password": "BossNavPass2026!",
                "next_url": "//evil.example/phish",
            },
        )
        assert pc_evil.status_code == 200
        assert pc_evil.json()["redirect"] == "/cockpit"

        # 5. 业务员登录：首页文案收口为本人辖区，且无管理权限
        sales_c = TestClient(app)
        r_s = sales_c.post(
            "/api/auth/login",
            headers={**csrf, "User-Agent": DESKTOP_UA},
            json={"username": "sales_nav", "password": "SalesNavPass2026!"},
        )
        assert r_s.status_code == 200
        assert r_s.json()["redirect"] == "/cockpit"
        r_sales_home = sales_c.get("/")
        assert "查看本人辖区业绩看板" in r_sales_home.text
        assert "3 秒看清公司全盘经营全貌" not in r_sales_home.text
        me_sales = sales_c.get("/api/auth/me").json()
        assert me_sales["role"] == "sales"
        assert me_sales["can_manage_users"] is False
    finally:
        _cleanup_tenant(admin_engine, tid)


def test_setup_mobile_ua_redirects_to_mobile(
    admin_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    get_login_rate_limiter().reset()
    monkeypatch.setenv("SMB_ENVIRONMENT", "local")
    monkeypatch.setenv("SMB_DEMO_MODE", "0")
    tid = f"t_wo09_setup_{uuid4().hex[:6]}"
    try:
        with Session(admin_engine) as s, s.begin():
            s.execute(text("DELETE FROM sys_qr_login_tokens"))
            s.execute(text("DELETE FROM sys_sessions"))
            s.execute(text("DELETE FROM sys_auth_audit_logs"))
            s.execute(text("DELETE FROM sys_users"))

        app = create_app()
        client = TestClient(app)
        resp = client.post(
            "/api/auth/setup",
            headers={"X-SMB-CSRF": "1", "User-Agent": IPHONE_UA},
            json={
                "tenant_id": tid,
                "username": "setup_boss",
                "display_name": "手机初始化老板",
                "role": "boss",
                "password": "SetupMobilePass2026!",
            },
        )
        assert resp.status_code == 201
        assert resp.json()["redirect"] == "/m"
    finally:
        _cleanup_tenant(admin_engine, tid)
