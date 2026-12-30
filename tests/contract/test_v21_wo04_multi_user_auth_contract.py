"""V21-WO-04 契约测试：多账号 RLS、会话/只读令牌、防爆破锁定、扫码票据与 CLI 运维。"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session

from shangmao.api.app import create_app
from shangmao.auth.qr_login import (
    QrTicketError,
    issue_qr_ticket,
    redeem_qr_ticket,
    revoke_qr_ticket,
)
from shangmao.auth.rate_limit import LoginRateLimiter
from shangmao.auth.service import (
    AuthError,
    admin_reset_user_password,
    authenticate_password,
    bootstrap_initial_admin,
    change_own_password,
    create_readonly_api_token,
    create_user_account,
    has_any_admin,
    list_auth_audit_logs,
    update_user_account,
)
from shangmao.auth.sessions import SESSION_COOKIE_NAME, revoke_session_by_token, validate_token
from shangmao.db.engine import app_engine

pytestmark = pytest.mark.contract


def _seed_two_reps_orders(seed) -> tuple[str, int, int]:
    t = seed.tenant_id
    with seed.session() as s:
        s.execute(
            text(
                "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                " VALUES (:t, now(), 'wo04', :h)"
            ),
            {"t": t, "h": f"wo04-{t}"},
        )
        bid = s.execute(
            text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t"), {"t": t}
        ).scalar_one()
        c_a = s.execute(
            text(
                "INSERT INTO std_customers (tenant_id, name, customer_role)"
                " VALUES (:t, '桥东超市', 'terminal') RETURNING customer_id"
            ),
            {"t": t},
        ).scalar_one()
        c_b = s.execute(
            text(
                "INSERT INTO std_customers (tenant_id, name, customer_role)"
                " VALUES (:t, '桥西便利', 'terminal') RETURNING customer_id"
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
                " VALUES (:t, 'SKU-A', '畅销奶', '乳品') RETURNING product_id"
            ),
            {"t": t},
        ).scalar_one()
        o_a = s.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id, batch_id)"
                " VALUES (:t, 'SO-A1', '2026-11-18', now(), :c, :b) RETURNING order_id"
            ),
            {"t": t, "c": c_a, "b": bid},
        ).scalar_one()
        o_b = s.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id, batch_id)"
                " VALUES (:t, 'SO-B1', '2026-11-18', now(), :c, :b) RETURNING order_id"
            ),
            {"t": t, "c": c_b, "b": bid},
        ).scalar_one()
        s.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, unit_cost_cents, base_unit, base_qty)"
                " VALUES (:t, :oa, :p, '箱', 3, 10000, 6500, '瓶', 36),"
                "        (:t, :ob, :p, '箱', 5, 10000, 6500, '瓶', 60)"
            ),
            {"t": t, "oa": o_a, "ob": o_b, "p": pid},
        )
        s.commit()
    return t, int(c_a), int(c_b)


def test_auth_tables_force_rls_and_role_isolation(admin_engine, as_role, seed) -> None:
    """认证四表受 FORCE RLS 保护：非 boss/admin 与跨租户均不可直读，smb_sales 零权限。"""
    t_a = f"{seed.tenant_id}-a"
    t_b = f"{seed.tenant_id}-b"
    with Session(admin_engine) as s, s.begin():
        create_user_account(
            s,
            tenant_id=t_a,
            username="boss_a",
            display_name="甲老板",
            role="boss",
            password="BossPassword1",
        )
        create_user_account(
            s,
            tenant_id=t_b,
            username="boss_b",
            display_name="乙老板",
            role="boss",
            password="BossPassword2",
        )

    # 1) 甲老板只能看到甲租户账号
    with as_role(t_a, "boss_a", "boss") as sa:
        seen = sa.scalars(text("SELECT username FROM sys_users")).all()
        assert seen == ["boss_a"]

    # 2) 运营/财务/业务员不能直读 sys_users
    with as_role(t_a, "ops_a", "ops") as s_ops:
        assert s_ops.scalars(text("SELECT username FROM sys_users")).all() == []
    with as_role(t_a, "rep_a", "sales") as s_sales:
        with pytest.raises(ProgrammingError):
            s_sales.execute(text("SELECT * FROM sys_users"))
        s_sales.rollback()
    with as_role(t_a, "rep_a", "sales") as s_sales:
        with pytest.raises(ProgrammingError):
            s_sales.execute(text("SELECT * FROM fn_auth_lookup_login('boss_a', '')"))
        s_sales.rollback()


def test_session_cookie_sales_rls_and_instant_revocation(
    admin_engine, seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """多账号会话登录、业务员精确映射 sales_rep_id 且零成本泄露、改密/停用即时踢下线。"""
    monkeypatch.setenv("SMB_LINK_SECRET", "wo04-contract-link-secret-32bytes!!")
    t, _, _ = _seed_two_reps_orders(seed)
    with Session(admin_engine) as s, s.begin():
        boss = create_user_account(
            s,
            tenant_id=t,
            username=f"boss_{t[-6:]}",
            display_name="张总",
            role="boss",
            password="BossSecure2026!",
        )
        rep = create_user_account(
            s,
            tenant_id=t,
            username=f"rep_{t[-6:]}",
            display_name="小张业务员",
            role="sales",
            sales_rep_id="张三",
            password="SalesSecure2026!",
        )

    limiter = LoginRateLimiter()
    boss_login = authenticate_password(
        username=boss.username,
        password="BossSecure2026!",
        client_ip="127.0.0.1",
        limiter=limiter,
        engine=app_engine(),
    )
    rep_login = authenticate_password(
        username=rep.username,
        password="SalesSecure2026!",
        client_ip="127.0.0.1",
        limiter=limiter,
        engine=app_engine(),
    )

    app = create_app()
    with TestClient(app) as client:
        # 业务员携带 Session Cookie：仅见自己负责门店（桥东超市 / SO-A1），禁看财务页
        client.cookies.set(SESSION_COOKIE_NAME, rep_login.raw_token)
        boot = client.get("/api/workbench/bootstrap")
        assert boot.status_code == 200
        assert boot.json()["role"] == "sales"
        assert boot.json()["user_id"] == "张三"

        home = client.get("/")
        assert home.status_code == 200
        assert "SO-A1" in home.text
        assert "桥东超市" in home.text
        assert "SO-B1" not in home.text
        assert "桥西便利" not in home.text

        fin_denied = client.get("/api/workbench/finance")
        assert fin_denied.status_code == 403

        # 老板携带 Session Cookie：可见全公司订单与财务视角
        client.cookies.set(SESSION_COOKIE_NAME, boss_login.raw_token)
        boss_home = client.get("/")
        assert "SO-A1" in boss_home.text
        assert "SO-B1" in boss_home.text
        assert client.get("/api/workbench/finance").status_code == 200

        # 管理员停用业务员账号 -> 业务员旧会话秒失效（401）
        with Session(admin_engine) as s, s.begin():
            _, revoked = update_user_account(s, tenant_id=t, user_pk=rep.user_pk, is_active=False)
            assert revoked is True

        client.cookies.set(SESSION_COOKIE_NAME, rep_login.raw_token)
        assert client.get("/api/workbench/bootstrap").status_code == 401

        # 老板自助改密（传入 keep_raw_token='' 作废全部旧会话）-> 旧会话立刻失效
        change_own_password(
            tenant_id=t,
            user_pk=boss.user_pk,
            username=boss.username,
            current_password="BossSecure2026!",
            new_password="BossNewPass2027!",
            keep_raw_token="",
            engine=app_engine(),
        )
        client.cookies.set(SESSION_COOKIE_NAME, boss_login.raw_token)
        assert client.get("/api/workbench/bootstrap").status_code == 401

        # 注销单条会话立即生效
        boss_login2 = authenticate_password(
            username=boss.username,
            password="BossNewPass2027!",
            client_ip="127.0.0.1",
            limiter=limiter,
            engine=app_engine(),
        )
        assert validate_token(boss_login2.raw_token, kind="web", engine=app_engine()) is not None
        assert revoke_session_by_token(boss_login2.raw_token, engine=app_engine()) == 1
        assert validate_token(boss_login2.raw_token, kind="web", engine=app_engine()) is None


def test_readonly_api_token_qr_ticket_and_brute_force_lockout(
    admin_engine, seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证只读 API Bearer Token 写操作被拒、扫码票据单次核销/撤销与防爆破 429 锁定。"""
    monkeypatch.setenv("SMB_LOGIN_MAX_FAILURES", "5")
    monkeypatch.setenv("SMB_LOGIN_LOCKOUT_SECONDS", "900")
    t, _, _ = _seed_two_reps_orders(seed)
    with Session(admin_engine) as s, s.begin():
        boss = create_user_account(
            s,
            tenant_id=t,
            username=f"adm_{t[-6:]}",
            display_name="王老板",
            role="boss",
            password="AdminStrong2026!",
        )
        sales = create_user_account(
            s,
            tenant_id=t,
            username=f"sal_{t[-6:]}",
            display_name="小李",
            role="sales",
            sales_rep_id="李四",
            password="SalesStrong2026!",
        )

    # 1) 受控只读 API Bearer Token：可读接口放行，写操作一律 403，伪造令牌 401
    _, raw_pat = create_readonly_api_token(
        tenant_id=t, user_pk=boss.user_pk, label="mcp-test", engine=app_engine()
    )
    app = create_app()
    with TestClient(app) as client:
        ok = client.get("/api/workbench/bootstrap", headers={"Authorization": f"Bearer {raw_pat}"})
        assert ok.status_code == 200
        assert ok.json()["role"] == "boss"

        bad_tok = client.get(
            "/api/workbench/bootstrap",
            headers={"Authorization": "Bearer smb_pat_forged_token_value_123456"},
        )
        assert bad_tok.status_code == 401

        write_blocked = client.post(
            "/api/workbench/ontology/preview-rule",
            headers={"Authorization": f"Bearer {raw_pat}", "X-SMB-CSRF": "1"},
            json={
                "rule_spec": {
                    "link_type": "order_to_delivery",
                    "target_doc_type": "sales_orders",
                    "match_field": "doc_no",
                    "pattern": "^SO-",
                }
            },
        )
        assert write_blocked.status_code == 403
        assert "只读 API 令牌" in write_blocked.json()["detail"]

    # 2) 60 秒一次性扫码票据：签发 -> 核销 -> 重放拒绝；非管理员不能代他人签发；撤销后失效
    ticket = issue_qr_ticket(
        tenant_id=t,
        issuer_user_pk=boss.user_pk,
        ttl_seconds=60,
        client_ip="127.0.0.1",
        actor_username=boss.username,
        engine=app_engine(),
    )
    redeemed = redeem_qr_ticket(ticket.raw_token, client_ip="192.168.1.9", engine=app_engine())
    assert redeemed.session.username == boss.username
    assert validate_token(redeemed.raw_session_token, kind="web", engine=app_engine()) is not None

    with pytest.raises(QrTicketError):
        redeem_qr_ticket(ticket.raw_token, client_ip="192.168.1.9", engine=app_engine())

    with pytest.raises(QrTicketError):
        issue_qr_ticket(
            tenant_id=t,
            issuer_user_pk=sales.user_pk,
            target_user_pk=boss.user_pk,
            engine=app_engine(),
        )

    ticket2 = issue_qr_ticket(
        tenant_id=t,
        issuer_user_pk=boss.user_pk,
        engine=app_engine(),
    )
    assert revoke_qr_ticket(
        tenant_id=t,
        qr_id=ticket2.qr_id,
        actor_user_pk=boss.user_pk,
        actor_is_admin=True,
        engine=app_engine(),
    )
    with pytest.raises(QrTicketError):
        redeem_qr_ticket(ticket2.raw_token, engine=app_engine())

    # 3) 防爆破锁定：连续 5 次输错密码 -> 第 6 次即使输对也返回 429 并记录审计日志
    limiter = LoginRateLimiter()
    lock_ip = f"198.51.100.{int(t[-2:], 16) % 200 + 10}"
    for _ in range(5):
        with pytest.raises(AuthError) as exc_info:
            authenticate_password(
                username=sales.username,
                password="WrongPassword999!",
                client_ip=lock_ip,
                limiter=limiter,
                engine=app_engine(),
            )
        assert exc_info.value.status_code == 401

    with pytest.raises(AuthError) as lock_exc:
        authenticate_password(
            username=sales.username,
            password="SalesStrong2026!",
            client_ip=lock_ip,
            limiter=limiter,
            engine=app_engine(),
        )
    assert lock_exc.value.status_code == 429

    with Session(admin_engine) as s:
        logs = list_auth_audit_logs(s, tenant_id=t, limit=50)
        event_types = {row["event_type"] for row in logs}
        assert "login_failed" in event_types
        assert "qr_issued" in event_types
        assert "qr_redeemed" in event_types


def test_bootstrap_initial_admin_and_cli_users_commands(
    admin_engine, seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证首位管理员防并发抢注，以及 smb users CLI 兜底建号/列表/重置密码/停用。"""
    t = seed.tenant_id
    # 先清空本测试库 sys_users 以验证首次 bootstrap_initial_admin 闭环
    with Session(admin_engine) as s, s.begin():
        s.execute(text("DELETE FROM sys_users"))

    assert has_any_admin(engine=app_engine()) is False
    res = bootstrap_initial_admin(
        tenant_id=t,
        username="founder",
        display_name="创始老板",
        password="FounderPass2026!",
        role="boss",
        client_ip="127.0.0.1",
        engine=app_engine(),
    )
    assert res.session.username == "founder"
    assert has_any_admin(engine=app_engine()) is True

    # 二次初始化被咨询锁 + 存在性校验硬拦（409）
    with pytest.raises(AuthError) as dup:
        bootstrap_initial_admin(
            tenant_id=t,
            username="hacker",
            display_name="抢注者",
            password="HackerPass2026!",
            role="admin",
            engine=app_engine(),
        )
    assert dup.value.status_code == 409

    # 管理员重置密码作废旧会话
    with Session(admin_engine) as s, s.begin():
        _, revoked = admin_reset_user_password(
            s,
            tenant_id=t,
            user_pk=res.session.user_pk,
            new_password="FounderReset2027!",
        )
        assert revoked >= 1
    assert validate_token(res.raw_token, kind="web", engine=app_engine()) is None

    # CLI smb users 完整闭环
    env = dict(os.environ)
    env["SMB_CLI_TEST_PW"] = "FinanceCli2026!"
    r_create = subprocess.run(
        [
            sys.executable,
            "-m",
            "shangmao.cli",
            "users",
            "create",
            "--tenant",
            t,
            "--username",
            "fin_cli",
            "--display-name",
            "陈财务",
            "--role",
            "finance",
            "--password-env",
            "SMB_CLI_TEST_PW",
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert r_create.returncode == 0, r_create.stderr + r_create.stdout
    created = json.loads(r_create.stdout)
    assert created["username"] == "fin_cli"
    assert created["role"] == "finance"

    r_list = subprocess.run(
        [sys.executable, "-m", "shangmao.cli", "users", "list", "--tenant", t, "--json"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert r_list.returncode == 0, r_list.stderr
    listed = json.loads(r_list.stdout)
    assert {u["username"] for u in listed["users"]} == {"founder", "fin_cli"}

    env["SMB_CLI_NEW_PW"] = "FinanceCli2027!"
    r_reset = subprocess.run(
        [
            sys.executable,
            "-m",
            "shangmao.cli",
            "users",
            "reset-password",
            "--tenant",
            t,
            "--username",
            "fin_cli",
            "--password-env",
            "SMB_CLI_NEW_PW",
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert r_reset.returncode == 0, r_reset.stderr

    r_tok = subprocess.run(
        [
            sys.executable,
            "-m",
            "shangmao.cli",
            "users",
            "create-token",
            "--tenant",
            t,
            "--username",
            "fin_cli",
            "--label",
            "workbuddy-mcp",
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert r_tok.returncode == 0, r_tok.stderr
    tok_out = json.loads(r_tok.stdout)
    assert tok_out["token"].startswith("smb_pat_")
    assert tok_out["read_only"] is True

    r_dis = subprocess.run(
        [
            sys.executable,
            "-m",
            "shangmao.cli",
            "users",
            "disable",
            "--tenant",
            t,
            "--username",
            "fin_cli",
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert r_dis.returncode == 0, r_dis.stderr
    assert json.loads(r_dis.stdout)["is_active"] is False
    # 停用后刚签发的只读 API 令牌也立即失效
    assert validate_token(tok_out["token"], kind="api_token", engine=app_engine()) is None
