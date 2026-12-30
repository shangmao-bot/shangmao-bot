"""V21-WO-05 契约测试：开箱初始化、登录页、5+1 岗位真实登录权限矩阵、离职秒踢与防爆破 429。"""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import contains_sensitive_keys, contains_sensitive_sales_keys
from shangmao.auth.rate_limit import get_login_rate_limiter
from shangmao.auth.sessions import SESSION_COOKIE_NAME

pytestmark = pytest.mark.contract

_CSRF = {"X-SMB-CSRF": "1"}


def _seed_tenant_sales_data(seed) -> str:
    t = seed.tenant_id
    with seed.session() as s:
        s.execute(text("DELETE FROM sys_users"))
        s.execute(text("DELETE FROM sys_auth_audit_logs"))
        s.execute(
            text(
                "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                " VALUES (:t, now(), 'wo05', :h)"
            ),
            {"t": t, "h": f"wo05-{t}"},
        )
        bid = s.execute(
            text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t"), {"t": t}
        ).scalar_one()
        c_a = s.execute(
            text(
                "INSERT INTO std_customers (tenant_id, name, customer_role)"
                " VALUES (:t, '南门百货', 'terminal') RETURNING customer_id"
            ),
            {"t": t},
        ).scalar_one()
        c_b = s.execute(
            text(
                "INSERT INTO std_customers (tenant_id, name, customer_role)"
                " VALUES (:t, '北站商超', 'terminal') RETURNING customer_id"
            ),
            {"t": t},
        ).scalar_one()
        s.execute(
            text(
                'WITH _ins AS (INSERT INTO sync_batches (tenant_id, data_cutoff_at, '
                "exporter_name, batch_hash) SELECT CAST(:t AS text), now(), 'test-fixture', "
                "'test-assign-' || CAST(:t AS text) WHERE NOT EXISTS (SELECT 1 FROM "
                'sync_batches WHERE tenant_id = CAST(:t AS text)) ON CONFLICT (tenant_id, '
                'batch_hash) DO NOTHING RETURNING batch_id), _b AS (SELECT batch_id FROM _ins '
                'UNION ALL SELECT batch_id FROM sync_batches WHERE tenant_id = CAST(:t AS '
                'text)) INSERT INTO std_assignments (tenant_id, customer_id, rep_user_id, '
                "valid_from, assignment_source, import_batch_id) VALUES (:t, :ca, '张三', "
                "'2026-01-01', 'erp_master', (SELECT batch_id FROM _b LIMIT 1)), (:t, :cb, "
                "'李四', '2026-01-01', 'erp_master', (SELECT batch_id FROM _b LIMIT 1))"     ),
            {"t": t, "ca": c_a, "cb": c_b},
        )
        pid = s.execute(
            text(
                "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                " VALUES (:t, 'MILK-01', '特浓纯奶', '乳品') RETURNING product_id"
            ),
            {"t": t},
        ).scalar_one()
        o_a = s.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id, batch_id)"
                " VALUES (:t, 'S5-A1', '2026-11-20', now(), :c, :b) RETURNING order_id"
            ),
            {"t": t, "c": c_a, "b": bid},
        ).scalar_one()
        o_b = s.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id, batch_id)"
                " VALUES (:t, 'S5-B1', '2026-11-20', now(), :c, :b) RETURNING order_id"
            ),
            {"t": t, "c": c_b, "b": bid},
        ).scalar_one()
        s.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, unit_cost_cents, base_unit, base_qty)"
                " VALUES (:t, :oa, :p, '箱', 3, 10000, 6200, '瓶', 36),"
                "        (:t, :ob, :p, '箱', 5, 10000, 6200, '瓶', 60)"
            ),
            {"t": t, "oa": o_a, "ob": o_b, "p": pid},
        )
        s.commit()
    return t


def test_setup_login_pages_zero_external_links_and_strict_csp(admin_engine, seed) -> None:
    """/setup 与 /login 页面零外链、无内联脚本、含 AGPL 页脚与严格安全响应头。"""
    with seed.session() as s:
        s.execute(text("DELETE FROM sys_users"))
        s.commit()
    app = create_app()
    with TestClient(app) as client:
        for path in ("/setup", "/login", "/cockpit"):
            r = client.get(path)
            assert r.status_code == 200, path
            assert "MITNC-1.0" in r.text
            assert "<!--SMB_AGPL_FOOTER-->" not in r.text
            assert "script-src 'self'" in r.headers.get("content-security-policy", "")
            # 无外部脚本或外部样式链接
            assert not re.search(r'<script[^>]+src=["\']https?://', r.text, re.I)
            assert not re.search(r'<link[^>]+href=["\']https?://', r.text, re.I)
            # 无内联 <script> 代码块
            assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", r.text, re.I)
        cockpit_html = client.get("/cockpit").text
        assert "/static/cockpit/admin_users.js" in cockpit_html
        assert 'id="btn-admin-users"' in cockpit_html


def test_full_five_role_login_matrix_offboarding_and_brute_force(
    admin_engine, seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """完整闭环：首次初始化 -> 管理员建 5 岗 -> 5 岗真实登录矩阵 -> 离职秒踢 -> 6 次爆破 429。"""
    monkeypatch.setenv("SMB_DEMO_MODE", "1")
    monkeypatch.setenv("SMB_LOGIN_MAX_FAILURES", "5")
    monkeypatch.setenv("SMB_LOGIN_LOCKOUT_SECONDS", "900")
    get_login_rate_limiter().reset()

    t = _seed_tenant_sales_data(seed)
    app = create_app()

    # 1) 开箱首次初始化（防 CSRF + 防并发/二次抢注）
    boss_client = TestClient(app)
    st0 = boss_client.get("/api/auth/status")
    assert st0.status_code == 200
    assert st0.json()["needs_setup"] is True

    no_csrf = boss_client.post(
        "/api/auth/setup",
        json={
            "tenant_id": t,
            "username": "boss1",
            "display_name": "赵老板",
            "password": "BossInitPass2026!",
            "role": "boss",
        },
    )
    assert no_csrf.status_code == 403

    setup_ok = boss_client.post(
        "/api/auth/setup",
        headers=_CSRF,
        json={
            "tenant_id": t,
            "username": "boss1",
            "display_name": "赵老板",
            "password": "BossInitPass2026!",
            "role": "boss",
        },
    )
    assert setup_ok.status_code == 201, setup_ok.text
    assert SESSION_COOKIE_NAME in boss_client.cookies
    assert "httponly" in setup_ok.headers.get("set-cookie", "").lower()

    # 二次初始化返回 409
    setup_dup = boss_client.post(
        "/api/auth/setup",
        headers=_CSRF,
        json={
            "tenant_id": t,
            "username": "intruder",
            "display_name": "入侵者",
            "password": "IntruderPass2026!",
            "role": "admin",
        },
    )
    assert setup_dup.status_code == 409

    # 老板 /api/auth/me 与 /api/admin/users（含业务员候选名单）
    me_boss = boss_client.get("/api/auth/me")
    assert me_boss.status_code == 200
    assert me_boss.json()["can_manage_users"] is True
    assert me_boss.json()["role"] == "boss"

    list0 = boss_client.get("/api/admin/users")
    assert list0.status_code == 200
    assert set(list0.json()["sales_rep_candidates"]) == {"张三", "李四"}

    # Demo 身份禁止进入管理员接口
    demo_client = TestClient(app)
    assert demo_client.get("/api/admin/users?demo=1").status_code == 403

    # 2) 老板创建 5 个岗位员工账号
    staff_specs = [
        ("admin1", "王管", "admin", "AdminPass2026!", None),
        ("fin1", "陈会计", "finance", "FinancePass2026!", None),
        ("ops1", "孙运营", "ops", "OpsUserPass2026!", None),
        ("scm1", "周仓管", "scm", "ScmUserPass2026!", None),
        ("sales1", "小张业务员", "sales", "SalesPass2026!", "张三"),
    ]
    pks: dict[str, int] = {}
    for uname, dname, role, pw, rep_id in staff_specs:
        r = boss_client.post(
            "/api/admin/users",
            headers=_CSRF,
            json={
                "username": uname,
                "display_name": dname,
                "role": role,
                "password": pw,
                "sales_rep_id": rep_id,
            },
        )
        assert r.status_code == 201, r.text
        pks[uname] = int(r.json()["user"]["user_pk"])

    # 3) 5 岗位真实登录 + 权限矩阵验证 + 开放重定向拦截
    def _login_client(uname: str, pw: str, next_url: str = "/cockpit") -> tuple[TestClient, dict]:
        c = TestClient(app)
        resp = c.post(
            "/api/auth/login",
            headers=_CSRF,
            json={"username": uname, "password": pw, "next_url": next_url},
        )
        assert resp.status_code == 200, f"{uname}: {resp.text}"
        return c, resp.json()

    admin_c, admin_res = _login_client("admin1", "AdminPass2026!", next_url="https://evil.invalid")
    assert admin_res["redirect"] == "/cockpit"  # 开放重定向被洗回默认站内路径
    assert admin_c.get("/api/admin/users").status_code == 200
    assert admin_c.get("/api/workbench/finance").status_code == 200

    fin_c, _ = _login_client("fin1", "FinancePass2026!", next_url="/m")
    assert fin_c.get("/api/admin/users").status_code == 403
    assert fin_c.get("/api/workbench/finance").status_code == 200
    assert fin_c.get("/api/workbench/expenses-roi").status_code == 200

    ops_c, _ = _login_client("ops1", "OpsUserPass2026!")
    assert ops_c.get("/api/admin/users").status_code == 403
    assert ops_c.get("/api/workbench/finance").status_code == 403
    ops_ov = ops_c.get("/api/workbench/overview")
    assert ops_ov.status_code == 200
    assert contains_sensitive_keys(ops_ov.json(), "ops") == []

    scm_c, _ = _login_client("scm1", "ScmUserPass2026!")
    assert scm_c.get("/api/admin/users").status_code == 403
    assert scm_c.get("/api/workbench/finance").status_code == 403
    scm_proc = scm_c.get("/api/workbench/procurement")
    assert scm_proc.status_code == 200
    assert contains_sensitive_keys(scm_proc.json(), "scm") == []

    sales_c, _ = _login_client("sales1", "SalesPass2026!", next_url="/m")
    assert sales_c.get("/api/admin/users").status_code == 403
    assert sales_c.get("/api/workbench/finance").status_code == 403
    assert sales_c.get("/api/workbench/procurement").status_code == 403
    sales_ov = sales_c.get("/api/workbench/overview")
    assert sales_ov.status_code == 200
    sales_payload = sales_ov.json()
    assert contains_sensitive_sales_keys(sales_payload) == []
    # 业务员仅可见本人管辖门店（张三=3箱×100元=30000分，不可见李四的50000分）
    assert sales_payload["data"]["kpi"]["gross_sales_cents"] == 30000

    # 4) 离职停用秒踢下线：停用 sales1 -> 旧会话下一次请求立即 401，重新登录也被拒
    dis = boss_client.patch(
        f"/api/admin/users/{pks['sales1']}",
        headers=_CSRF,
        json={"is_active": False},
    )
    assert dis.status_code == 200
    assert dis.json()["sessions_revoked"] is True
    assert sales_c.get("/api/workbench/overview").status_code == 401
    assert sales_c.get("/api/auth/me").status_code == 401
    relogin_dis = TestClient(app).post(
        "/api/auth/login",
        headers=_CSRF,
        json={"username": "sales1", "password": "SalesPass2026!"},
    )
    assert relogin_dis.status_code == 401

    # 5) 管理员重置密码 + 自助改密 + 强制下线 + 签发只读令牌
    reset_r = boss_client.post(
        f"/api/admin/users/{pks['ops1']}/reset-password",
        headers=_CSRF,
        json={"new_password": "OpsResetPass2027!"},
    )
    assert reset_r.status_code == 200
    assert reset_r.json()["revoked_sessions"] >= 1
    assert ops_c.get("/api/auth/me").status_code == 401

    ops_c1, _ = _login_client("ops1", "OpsResetPass2027!")
    ops_c2, _ = _login_client("ops1", "OpsResetPass2027!")
    chg = ops_c1.post(
        "/api/auth/change-password",
        headers=_CSRF,
        json={
            "current_password": "OpsResetPass2027!",
            "new_password": "OpsSelfPass2028!",
            "keep_current_session": True,
        },
    )
    assert chg.status_code == 200
    assert ops_c1.get("/api/auth/me").status_code == 200  # 当前设备保留
    assert ops_c2.get("/api/auth/me").status_code == 401  # 其他设备旧会话立即失效

    # 强制下线 fin1
    kick = boss_client.post(f"/api/admin/users/{pks['fin1']}/revoke-sessions", headers=_CSRF)
    assert kick.status_code == 200
    assert kick.json()["revoked_sessions"] >= 1
    assert fin_c.get("/api/auth/me").status_code == 401

    # 签发只读 API 令牌：可读接口 200，管理写接口 403
    tok_r = boss_client.post(
        f"/api/admin/users/{pks['admin1']}/api-tokens",
        headers=_CSRF,
        json={"label": "mcp-ro", "ttl_days": 30},
    )
    assert tok_r.status_code == 201
    pat = tok_r.json()["token"]
    assert pat.startswith("smb_pat_")
    pat_client = TestClient(app)
    pat_hdr = {"Authorization": f"Bearer {pat}"}
    assert pat_client.get("/api/workbench/bootstrap", headers=pat_hdr).status_code == 200
    assert pat_client.get("/api/admin/users", headers=pat_hdr).status_code == 403

    # 6) 暴力破解防护：清空前序失败后连续 5 次输错密码 -> 第 6 次触发 HTTP 429 + Retry-After
    get_login_rate_limiter().reset()
    with Session(admin_engine) as s, s.begin():
        s.execute(text("DELETE FROM sys_auth_audit_logs WHERE event_type = 'login_failed'"))
    bf_client = TestClient(app)
    for _ in range(5):
        r_bad = bf_client.post(
            "/api/auth/login",
            headers=_CSRF,
            json={"username": "scm1", "password": "WrongPassword99!"},
        )
        assert r_bad.status_code == 401
    r_locked = bf_client.post(
        "/api/auth/login",
        headers=_CSRF,
        json={"username": "scm1", "password": "ScmUserPass2026!"},
    )
    assert r_locked.status_code == 429
    assert int(r_locked.headers.get("retry-after", "0")) > 0

    # 7) 退出登录注销 Cookie 会话
    out = admin_c.post("/api/auth/logout", headers=_CSRF)
    assert out.status_code == 200
    assert admin_c.get("/api/auth/me").status_code in {401, 403}

    # 8) 管理员查看审计日志：关键安全事件全部落库
    logs_r = boss_client.get("/api/admin/audit-logs?limit=100")
    assert logs_r.status_code == 200
    ev_types = {row["event_type"] for row in logs_r.json()["logs"]}
    for expected in (
        "setup_admin",
        "user_created",
        "user_updated",
        "password_reset",
        "password_changed",
        "sessions_revoked",
        "api_token_created",
        "login_success",
        "login_failed",
        "logout",
    ):
        assert expected in ev_types, f"审计日志缺少事件: {expected}"

    # 清理速率限制状态，避免影响同进程后续测试
    get_login_rate_limiter().reset()
    with Session(admin_engine) as s, s.begin():
        s.execute(text("DELETE FROM sys_auth_audit_logs"))
