"""Phase 6 契约测试：开箱建号、多账号运维、降级容错、移动端与热更新全链路回归（E2E-01..E2E-20）。"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.orm import Session

from shangmao.actions.loop import get_role_home_today_todos
from shangmao.api.app import create_app
from shangmao.auth.rate_limit import get_login_rate_limiter
from shangmao.auth.service import (
    admin_reset_user_password,
    create_user_account,
    detect_sole_data_tenant,
)
from shangmao.db.session import rls_session
from shangmao.demo import DEMO_TENANT, seed_demo
from shangmao.security.signed_link import sign_detail_link
from shangmao.updater.http_fetch import is_official_update_host

pytestmark = pytest.mark.contract

_CSRF = {"X-SMB-CSRF": "1", "Origin": "http://testserver"}
_IPHONE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1"
)


def _cleanup_auth_tenant(admin_engine, tenant_id: str) -> None:
    with Session(admin_engine) as s, s.begin():
        s.execute(text("DELETE FROM hotfix_installed_packs WHERE tenant_id = :t"), {"t": tenant_id})
        s.execute(text("DELETE FROM hotfix_update_sources WHERE tenant_id = :t"), {"t": tenant_id})
        s.execute(
            text(
                "DELETE FROM sys_qr_login_tokens WHERE issuer_user_pk IN ("
                "  SELECT user_pk FROM sys_users WHERE tenant_id = :t"
                ")"
            ),
            {"t": tenant_id},
        )
        s.execute(text("DELETE FROM sys_sessions WHERE tenant_id = :t"), {"t": tenant_id})
        s.execute(
            text("DELETE FROM sys_auth_audit_logs WHERE tenant_id = :t OR tenant_id = ''"),
            {"t": tenant_id},
        )
        s.execute(text("DELETE FROM sys_users WHERE tenant_id = :t"), {"t": tenant_id})


def _seed_one_order(admin_engine, tenant_id: str, doc_no: str) -> None:
    with Session(admin_engine) as s, s.begin():
        bid = s.execute(
            text(
                "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                " VALUES (:t, now(), 'p6-test', :h) RETURNING batch_id"
            ),
            {"t": tenant_id, "h": f"p6-{tenant_id}"},
        ).scalar_one()
        cust_id = s.execute(
            text(
                "INSERT INTO std_customers (tenant_id, name, customer_role)"
                " VALUES (:t, :n, 'terminal') RETURNING customer_id"
            ),
            {"t": tenant_id, "n": f"合成门店_{tenant_id[-4:]}"},
        ).scalar_one()
        prod_id = s.execute(
            text(
                "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                " VALUES (:t, :sku, :pname, '饮品') RETURNING product_id"
            ),
            {"t": tenant_id, "sku": f"SKU-{tenant_id[-4:]}", "pname": "合成测试饮品"},
        ).scalar_one()
        ord_id = s.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                "  batch_id, route_name, order_status, header_order_amount_cents, is_reversal)"
                " VALUES (:t, :doc, CURRENT_DATE, now(), :cid, :bid, '城西五线',"
                "         'confirmed', 123400, FALSE)"
                " RETURNING order_id"
            ),
            {"t": tenant_id, "doc": doc_no, "cid": cust_id, "bid": bid},
        ).scalar_one()
        s.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, source_line_no, product_id, trade_unit,"
                "  trade_qty, base_unit, base_qty, trade_unit_price_cents, unit_cost_cents,"
                "  is_free_gift)"
                " VALUES (:t, :oid, '1', :pid, '箱', 10, '箱', 10, 12340, 9000, FALSE)"
            ),
            {"t": tenant_id, "oid": ord_id, "pid": prod_id},
        )


def _cleanup_order_tenant(admin_engine, tenant_id: str) -> None:
    with Session(admin_engine) as s, s.begin():
        s.execute(text("DELETE FROM std_sales_order_lines WHERE tenant_id = :t"), {"t": tenant_id})
        s.execute(text("DELETE FROM std_sales_orders WHERE tenant_id = :t"), {"t": tenant_id})
        s.execute(text("DELETE FROM std_products WHERE tenant_id = :t"), {"t": tenant_id})
        s.execute(text("DELETE FROM std_customers WHERE tenant_id = :t"), {"t": tenant_id})
        s.execute(text("DELETE FROM sync_batches WHERE tenant_id = :t"), {"t": tenant_id})


def test_p6_e2e01_setup_ignores_synthetic_demo_tenant(admin_engine) -> None:
    """E2E-01：先 seed_demo 后再侦测唯一企业账套，绝不把 smb-synthetic-demo 误认成真实企业。"""
    with Session(admin_engine) as s:
        s.begin()
        try:
            s.execute(
                text(
                    "UPDATE sync_batches"
                    " SET tenant_id = :demo,"
                    "     batch_hash = batch_hash || '__p6_' || batch_id::text"
                    " WHERE tenant_id <> :demo"
                ),
                {"demo": DEMO_TENANT},
            )
            s.execute(
                text(
                    "UPDATE std_customers"
                    " SET tenant_id = :demo,"
                    "     name = name || '__p6_' || customer_id::text,"
                    "     external_code = CASE WHEN external_code IS NULL THEN NULL"
                    "                          ELSE external_code || '__p6_' || customer_id::text"
                    "                     END"
                    " WHERE tenant_id <> :demo"
                ),
                {"demo": DEMO_TENANT},
            )
            s.execute(
                text(
                    "UPDATE std_sales_orders"
                    " SET tenant_id = :demo, doc_no = doc_no || '__p6_' || order_id::text"
                    " WHERE tenant_id <> :demo"
                ),
                {"demo": DEMO_TENANT},
            )
            seed_demo(s)

            row_only_demo = s.execute(
                text(
                    "SELECT candidate_count, sole_tenant_id"
                    " FROM fn_setup_detect_sole_data_tenant()"
                )
            ).one()
            assert int(row_only_demo[0]) == 0
            assert row_only_demo[1] is None

            # 再塞入真实客户 default，仍然只算 1 个真实账套（不会报 2 个导致 409）
            s.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES ('default', '测试客户A', 'terminal')"
                )
            )
            row_with_default = s.execute(
                text(
                    "SELECT candidate_count, sole_tenant_id"
                    " FROM fn_setup_detect_sole_data_tenant()"
                )
            ).one()
            assert int(row_with_default[0]) == 1
            assert row_with_default[1] == "default"
        finally:
            s.rollback()
    # detect_sole_data_tenant 本身绝不能返回演示租户名
    _, sole_tid = detect_sole_data_tenant(engine=admin_engine)
    assert sole_tid != DEMO_TENANT


def test_p6_e2e02_e2e03_e2e04_e2e05_e2e07_e2e08_e2e11_e2e17_auth_and_routes(
    admin_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E2E-02/03/04/05/07/08/11/17：括号业务员、admin V2、无密钥、HTML回单与404页。"""
    get_login_rate_limiter().reset()
    monkeypatch.setenv("SMB_ENVIRONMENT", "local")
    monkeypatch.setenv("SMB_DEMO_MODE", "0")
    monkeypatch.setenv("SMB_LINK_SECRET", "p6-contract-link-secret-32-bytes!!")
    tid = f"t_p6_main_{uuid4().hex[:6]}"
    doc_no = f"SO-P6-{uuid4().hex[:6]}"
    try:
        with Session(admin_engine) as s, s.begin():
            s.execute(text("DELETE FROM sys_qr_login_tokens"))
            s.execute(text("DELETE FROM sys_sessions"))
            s.execute(text("DELETE FROM sys_auth_audit_logs"))
            s.execute(text("DELETE FROM sys_users"))
            create_user_account(
                s,
                tenant_id=tid,
                username="p6_boss",
                display_name="测试老板",
                role="boss",
                password="P6BossPass2026!",
            )
            admin_acct = create_user_account(
                s,
                tenant_id=tid,
                username="p6_admin",
                display_name="系统管理员",
                role="admin",
                password="P6AdminPass2026!",
            )
            create_user_account(
                s,
                tenant_id=tid,
                username="p6_sales_unbound",
                display_name="未绑定业务员",
                role="sales",
                sales_rep_id=None,
                password="P6SalesPass2026!",
                must_change_password=True,
            )
        _seed_one_order(admin_engine, tid, doc_no)

        app = create_app()
        boss_c = TestClient(app)
        admin_c = TestClient(app)
        sales_c = TestClient(app)
        anon_c = TestClient(app)

        assert (
            boss_c.post(
                "/api/auth/login",
                headers=_CSRF,
                json={"username": "p6_boss", "password": "P6BossPass2026!"},
            ).status_code
            == 200
        )
        assert (
            admin_c.post(
                "/api/auth/login",
                headers=_CSRF,
                json={"username": "p6_admin", "password": "P6AdminPass2026!"},
            ).status_code
            == 200
        )

        # E2E-02: 带中文括号的 sales_rep_id 建号成功
        r_create_rep = boss_c.post(
            "/api/admin/users",
            headers=_CSRF,
            json={
                "username": "p6_sales_rep",
                "display_name": "何川",
                "role": "sales",
                "sales_rep_id": "何川（城西五线）",
                "password": "P6SalesRep2026!",
            },
        )
        assert r_create_rep.status_code == 201, r_create_rep.text
        assert r_create_rep.json()["user"]["sales_rep_id"] == "何川（城西五线）"

        # E2E-03: admin 打开 /api/v2/today-actions 返回 200；What-If 沙盘仍严格 403
        ta_admin = admin_c.get("/api/v2/today-actions")
        assert ta_admin.status_code == 200, ta_admin.text
        with rls_session(tid, admin_acct.username, "admin", engine=admin_engine) as s:
            rep = get_role_home_today_todos(
                s,
                tid,
                role="admin",
                user_id=admin_acct.username,
                as_of_date=__import__("datetime").date(2026, 12, 9),
            )
            assert rep.role == "admin"
        sb_admin = admin_c.post(
            "/api/v2/sandbox/whatif",
            headers=_CSRF,
            json={"period": "2026-10"},
        )
        assert sb_admin.status_code == 403

        # E2E-04: 无 SMB_LINK_SECRET 时，GET / 仍返回 200 且显示纯文本单号与启用指引
        monkeypatch.delenv("SMB_LINK_SECRET", raising=False)
        r_home_nolink = boss_c.get("/")
        assert r_home_nolink.status_code == 200
        assert doc_no in r_home_nolink.text
        assert "smb setup-security" in r_home_nolink.text

        # E2E-05: 未登录浏览器访问 /d 提示前往登录（带 next），不消耗一次性链接
        monkeypatch.setenv("SMB_LINK_SECRET", "p6-contract-link-secret-32-bytes!!")
        d_url_html = sign_detail_link("/d", f"sales_order:{doc_no}")
        r_d_unauth = anon_c.get(
            d_url_html, headers={"Accept": "text/html,application/xhtml+xml"}
        )
        assert r_d_unauth.status_code == 403
        assert "前往登录" in r_d_unauth.text
        assert "/login?next=" in r_d_unauth.text

        # 登录后同一链接仍可打开（证明未登录请求未消耗单次签名）
        r_d_html = boss_c.get(d_url_html, headers={"Accept": "text/html,application/xhtml+xml"})
        assert r_d_html.status_code == 200
        assert "中文电子回单" in r_d_html.text
        assert "¥1,234.00" in r_d_html.text
        assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", r_d_html.text, re.I)

        # demo=1 下打开 /d HTML，返回链接应保留 demo=1
        monkeypatch.setenv("SMB_DEMO_MODE", "1")
        with Session(admin_engine) as s_demo, s_demo.begin():
            seed_demo(s_demo)
        d_url_demo = sign_detail_link("/d", "sales_order:DEMO-001") + "&demo=1"
        r_d_demo_html = TestClient(app).get(
            d_url_demo, headers={"Accept": "text/html,application/xhtml+xml"}
        )
        assert r_d_demo_html.status_code == 200
        assert "href='/cockpit?demo=1'" in r_d_demo_html.text
        monkeypatch.setenv("SMB_DEMO_MODE", "0")

        r_d_replay_html = boss_c.get(
            d_url_html, headers={"Accept": "text/html,application/xhtml+xml"}
        )
        assert r_d_replay_html.status_code == 410
        assert "一次性电子回单链接已使用或已失效" in r_d_replay_html.text

        # 非浏览器 Accept 仍严格返回 JSON（1st 200, 2nd 410 {"detail": "link already used"}）
        d_url_json = sign_detail_link("/d", f"sales_order:{doc_no}")
        assert boss_c.get(d_url_json).status_code == 200
        r_d_replay_json = boss_c.get(d_url_json)
        assert r_d_replay_json.status_code == 410
        assert r_d_replay_json.json()["detail"] == "link already used"

        # E2E-07: 手机 UA 访问 /cockpit 跳 /m，?desktop=1 保留桌面；next=/cockpit 转 /m
        r_mob_ck = boss_c.get(
            "/cockpit", headers={"User-Agent": _IPHONE_UA}, follow_redirects=False
        )
        assert r_mob_ck.status_code == 302
        assert r_mob_ck.headers["location"] == "/m"

        r_mob_desk = boss_c.get(
            "/cockpit?desktop=1", headers={"User-Agent": _IPHONE_UA}, follow_redirects=False
        )
        assert r_mob_desk.status_code == 200

        r_mob_login = TestClient(app).post(
            "/api/auth/login",
            headers={**_CSRF, "User-Agent": _IPHONE_UA},
            json={"username": "p6_boss", "password": "P6BossPass2026!", "next_url": "/cockpit"},
        )
        assert r_mob_login.status_code == 200
        assert r_mob_login.json()["redirect"] == "/m"

        # E2E-08: 未登录访问 /?page=_ontology 与 /radar 返回 302 /login；匿名 / 仍 200
        r_anon_root = anon_c.get("/", follow_redirects=False)
        assert r_anon_root.status_code == 200
        r_anon_ont = anon_c.get("/?page=_ontology", follow_redirects=False)
        assert r_anon_ont.status_code == 302
        assert r_anon_ont.headers["location"].startswith("/login?next=")
        r_anon_radar = anon_c.get("/radar", follow_redirects=False)
        assert r_anon_radar.status_code == 302
        assert r_anon_radar.headers["location"].startswith("/login?next=/radar")

        # E2E-11: must_change_password 标志从登录/me 下发并在改密后清零
        r_sales_login = sales_c.post(
            "/api/auth/login",
            headers=_CSRF,
            json={"username": "p6_sales_unbound", "password": "P6SalesPass2026!"},
        )
        assert r_sales_login.status_code == 200
        assert r_sales_login.json()["user"]["must_change_password"] is True
        me_before = sales_c.get("/api/auth/me").json()
        assert me_before["must_change_password"] is True
        assert me_before["sales_rep_id"] is None

        r_chg = sales_c.post(
            "/api/auth/change-password",
            headers=_CSRF,
            json={
                "current_password": "P6SalesPass2026!",
                "new_password": "P6SalesNew2027!",
                "keep_current_session": True,
            },
        )
        assert r_chg.status_code == 200
        assert sales_c.get("/api/auth/me").json()["must_change_password"] is False

        # 重置密码后再度恢复 must_change_password=True
        sales_pk = me_before["user_pk"]
        with Session(admin_engine) as s, s.begin():
            admin_reset_user_password(
                s,
                tenant_id=tid,
                user_pk=sales_pk,
                new_password="P6SalesReset2028!",
                must_change_password=True,
            )

        # E2E-17: 浏览器访问不存在页面返回 404 中文 HTML，/api/* 仍返回 JSON
        r_404_html = boss_c.get("/nonexistent-cockpit-page", headers={"Accept": "text/html"})
        assert r_404_html.status_code == 404
        assert "text/html" in r_404_html.headers["content-type"]
        assert "返回经营驾驶舱" in r_404_html.text
        assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", r_404_html.text, re.I)

        r_404_api = boss_c.get("/api/nonexistent-endpoint")
        assert r_404_api.status_code == 404
        assert r_404_api.json()["detail"] == "Not Found"

        # E2E-18: 回环模式下拒绝 mode='lan' 扫码签发，--lan 模式下放行
        r_qr_loop = boss_c.post("/api/auth/qr/issue", headers=_CSRF, json={"mode": "lan"})
        assert r_qr_loop.status_code == 400
        assert "--lan" in r_qr_loop.json()["detail"]

        lan_app = create_app(bound_host="0.0.0.0", allowed_hosts=["testserver", "127.0.0.1"])
        lan_boss = TestClient(lan_app)
        assert (
            lan_boss.post(
                "/api/auth/login",
                headers=_CSRF,
                json={"username": "p6_boss", "password": "P6BossPass2026!"},
            ).status_code
            == 200
        )
        r_qr_lan = lan_boss.post("/api/auth/qr/issue", headers=_CSRF, json={"mode": "lan"})
        assert r_qr_lan.status_code == 201
    finally:
        get_login_rate_limiter().reset()
        _cleanup_order_tenant(admin_engine, tid)
        _cleanup_auth_tenant(admin_engine, tid)


def test_p6_e2e06_rate_limit_decouple_and_cli_unlock(
    admin_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E2E-06：单账号 5 次失败不连坐同 NAT IP 其他员工；CLI 解锁立刻解封且保留审计留痕。"""
    get_login_rate_limiter().reset()
    monkeypatch.setenv("SMB_LOGIN_MAX_FAILURES", "5")
    monkeypatch.delenv("SMB_LOGIN_MAX_IP_FAILURES", raising=False)
    tid = f"t_p6_rl_{uuid4().hex[:6]}"
    try:
        with Session(admin_engine) as s, s.begin():
            s.execute(text("DELETE FROM sys_sessions"))
            s.execute(text("DELETE FROM sys_auth_audit_logs"))
            s.execute(text("DELETE FROM sys_users"))
            create_user_account(
                s,
                tenant_id=tid,
                username="rl_boss",
                display_name="老板",
                role="boss",
                password="RlBossPass2026!",
            )
            create_user_account(
                s,
                tenant_id=tid,
                username="rl_sales",
                display_name="业务员",
                role="sales",
                password="RlSalesPass2026!",
            )

        app = create_app()
        c_sales = TestClient(app)
        for _ in range(5):
            r_bad = c_sales.post(
                "/api/auth/login",
                headers=_CSRF,
                json={"username": "rl_sales", "password": "WrongPassword99!"},
            )
            assert r_bad.status_code == 401

        r_locked = c_sales.post(
            "/api/auth/login",
            headers=_CSRF,
            json={"username": "rl_sales", "password": "RlSalesPass2026!"},
        )
        assert r_locked.status_code == 429
        assert "分钟" in r_locked.json()["detail"] or "秒" in r_locked.json()["detail"]

        # 同 IP 下的 boss 账号不受业务员输错 5 次影响，照常 200 登录
        c_boss = TestClient(app)
        r_boss = c_boss.post(
            "/api/auth/login",
            headers=_CSRF,
            json={"username": "rl_boss", "password": "RlBossPass2026!"},
        )
        assert r_boss.status_code == 200

        # 跨进程 CLI 解锁：仅在子进程执行 smb users unlock，不调用进程内 unlock_login_failures
        # 检验同进程 app 在 check_db=True 下自动同步清除过期的内存锁定计数
        cli_proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "shangmao.cli",
                "users",
                "unlock",
                "--username",
                "rl_sales",
                "--json",
            ],
            capture_output=True,
            text=True,
            env=dict(os.environ),
            timeout=20,
            check=False,
        )
        assert cli_proc.returncode == 0, cli_proc.stderr
        cli_out = json.loads(cli_proc.stdout)
        assert cli_out["ok"] is True
        assert int(cli_out["cleared_failures"]) >= 5

        r_unlocked = TestClient(app).post(
            "/api/auth/login",
            headers=_CSRF,
            json={"username": "rl_sales", "password": "RlSalesPass2026!"},
        )
        assert r_unlocked.status_code == 200

        with Session(admin_engine) as s:
            ev_rows = s.execute(
                text("SELECT event_type, count(*) FROM sys_auth_audit_logs GROUP BY event_type")
            ).all()
            ev_map = {str(r[0]): int(r[1]) for r in ev_rows}
            assert ev_map.get("login_failed_unlocked", 0) >= 5
            assert ev_map.get("login_unlocked", 0) >= 1
            unlock_tid = s.execute(
                text(
                    "SELECT tenant_id FROM sys_auth_audit_logs"
                    " WHERE event_type = 'login_unlocked' ORDER BY log_id DESC LIMIT 1"
                )
            ).scalar_one()
            assert unlock_tid == tid
    finally:
        get_login_rate_limiter().reset()
        _cleanup_auth_tenant(admin_engine, tid)


def test_p6_e2e09_readyz_and_db_fault_503_handler(
    admin_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E2E-09：/healthz 200；/readyz 查库与迁移；DBAPIError 映射 503 中文 JSON。"""
    app = create_app()
    client = TestClient(app, raise_server_exceptions=False)

    assert client.get("/healthz").status_code == 200
    r_ready = client.get("/readyz")
    assert r_ready.status_code == 200
    assert r_ready.json()["status"] == "ready"

    # 模拟缺失迁移状态 -> /readyz 返回 503 中文提示
    class _FakeConnMissingMig:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def execute(self, *_a, **_kw):
            class _Res:
                def scalar(self):
                    return False

            return _Res()

    class _FakeEngineMissingMig:
        def connect(self):
            return _FakeConnMissingMig()

    monkeypatch.setattr("shangmao.api.app.app_engine", lambda: _FakeEngineMissingMig())
    r_nomig = client.get("/readyz")
    assert r_nomig.status_code == 503
    assert "smb db upgrade" in r_nomig.json()["detail"]

    # 模拟 PostgreSQL 宕机 -> /readyz 返回 503，/api/auth/status 返回 503 中文 JSON
    class _Orig42883(Exception):
        sqlstate = "42883"

    def _boom_missing_fn(*_a, **_kw):
        raise ProgrammingError(
            "SELECT fn_auth_has_admin",
            {},
            _Orig42883("function fn_auth_has_admin(text) does not exist"),
        )

    monkeypatch.setattr("shangmao.api.auth_routes.has_any_admin", _boom_missing_fn)
    r_st_42883 = client.get("/api/auth/status")
    assert r_st_42883.status_code == 503
    assert r_st_42883.json()["error_code"] == "db_not_migrated"

    # 非 fn_* 类 42883 代码缺陷不被误标为未迁移（交由服务端 500 暴露）
    def _boom_op_bug(*_a, **_kw):
        raise ProgrammingError(
            "SELECT 1 + 'x'", {}, _Orig42883("operator does not exist: integer + text")
        )

    monkeypatch.setattr("shangmao.api.auth_routes.has_any_admin", _boom_op_bug)
    r_st_bug = client.get("/api/auth/status")
    assert r_st_bug.status_code == 500

    def _boom_down(*_a, **_kw):
        raise OperationalError("SELECT 1", {}, ConnectionRefusedError("db down"))

    monkeypatch.setattr("shangmao.api.auth_routes.has_any_admin", _boom_down)
    r_st_down = client.get("/api/auth/status")
    assert r_st_down.status_code == 503
    assert r_st_down.json()["error_code"] == "db_unavailable"

    class _BrokenEngine:
        def connect(self):
            raise OperationalError("connect", {}, ConnectionRefusedError("down"))

    monkeypatch.setattr("shangmao.api.app.app_engine", lambda: _BrokenEngine())
    r_ready_down = client.get("/readyz")
    assert r_ready_down.status_code == 503
    assert "smb db start" in r_ready_down.json()["detail"]


def test_p6_e2e12_e2e16_updater_check_error_persistence_and_mirror(
    admin_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E2E-12/16：热更新离线检查持久化；xinjingxiao.com 放行；httpx 超时不报 500。"""
    assert is_official_update_host("xinjingxiao.com") is True
    assert is_official_update_host("www.xinjingxiao.com") is True

    get_login_rate_limiter().reset()
    monkeypatch.setenv("SMB_ENVIRONMENT", "local")
    monkeypatch.setenv("SMB_DEMO_MODE", "0")
    tid = f"t_p6_upd_{uuid4().hex[:6]}"
    try:
        with Session(admin_engine) as s, s.begin():
            s.execute(text("DELETE FROM sys_sessions"))
            s.execute(text("DELETE FROM sys_auth_audit_logs"))
            s.execute(text("DELETE FROM sys_users"))
            create_user_account(
                s,
                tenant_id=tid,
                username="p6_upd_boss",
                display_name="更新测试老板",
                role="boss",
                password="P6UpdBoss2026!",
            )

        def _offline_transport(_request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectTimeout("network offline")

        mock_client = httpx.Client(transport=httpx.MockTransport(_offline_transport))
        app = create_app(updater_http_client_factory=lambda: mock_client)
        c = TestClient(app)
        assert (
            c.post(
                "/api/auth/login",
                headers=_CSRF,
                json={"username": "p6_upd_boss", "password": "P6UpdBoss2026!"},
            ).status_code
            == 200
        )

        # 触发一次离线检查失败
        chk = c.post(
            "/api/admin/updates/check",
            headers=_CSRF,
            json={"source_id": "official", "check_packs": True, "check_app": False},
        )
        assert chk.status_code == 200
        assert chk.json()["packs_error"] is not None

        # 验证 last_checked_at 与 last_check_status 已持久写入 DB（绝不随异常回滚为 NULL）
        summ = c.get("/api/admin/updates/summary").json()["source"]
        assert summ["last_checked_at"] is not None
        assert summ["last_check_status"].startswith("error:")

        # 安装路径遇到 httpx.HTTPError 时返回 400 中文提示，绝不崩溃为 500
        inst = c.post(
            "/api/admin/updates/packs/install",
            headers=_CSRF,
            json={"source_id": "official", "pack_id": "missing_pack"},
        )
        assert inst.status_code == 400
        assert isinstance(json.loads(inst.text)["detail"], str)
    finally:
        get_login_rate_limiter().reset()
        _cleanup_auth_tenant(admin_engine, tid)


def test_p6_404_html_preserves_demo_query_only_in_demo_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2-3：通用 404 HTML 仅在开启 SMB_DEMO_MODE=1 且带 demo=1 时保留演示模式返回链接。"""
    monkeypatch.setenv("SMB_DEMO_MODE", "1")
    app = create_app()
    c = TestClient(app)

    r_demo = c.get("/no-such-page?demo=1", headers={"Accept": "text/html"})
    assert r_demo.status_code == 404
    assert "href='/cockpit?demo=1'" in r_demo.text
    assert "href='/?classic=1&demo=1'" in r_demo.text

    r_plain = c.get("/no-such-page", headers={"Accept": "text/html"})
    assert r_plain.status_code == 404
    assert "href='/cockpit'" in r_plain.text
    assert "href='/?classic=1'" in r_plain.text

    monkeypatch.setenv("SMB_DEMO_MODE", "0")
    r_disabled = c.get("/no-such-page?demo=1", headers={"Accept": "text/html"})
    assert r_disabled.status_code == 404
    assert "href='/cockpit'" in r_disabled.text
    assert "href='/?classic=1'" in r_disabled.text
