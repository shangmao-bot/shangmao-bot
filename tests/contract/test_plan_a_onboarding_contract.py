"""Plan A + Claude 审计合并修复契约测试（需要本地 PG16）。"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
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
from shangmao.scheduler.jobs import run_im_webhook_briefs_cycle
from shangmao.scheduler.runtime import SchedulerRuntime, discover_active_webhook_tenants
from tests.contract.test_v21_wo10_mcp_server_and_tokens_contract import (
    _cleanup_wo10_tenant,
    _seed_wo10_business_data,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.contract
_CSRF = {"X-SMB-CSRF": "1"}


def _cleanup_tenant(admin_engine: Engine, tid: str) -> None:
    with Session(admin_engine) as s, s.begin():
        s.execute(text("DELETE FROM im_webhook_delivery_logs WHERE tenant_id = :t"), {"t": tid})
        s.execute(text("DELETE FROM im_webhook_subscriptions WHERE tenant_id = :t"), {"t": tid})
    _cleanup_wo10_tenant(admin_engine, tid)


def test_detail_link_without_secret_returns_503_and_no_env_leak(
    admin_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    get_login_rate_limiter().reset()
    monkeypatch.setenv("SMB_ENVIRONMENT", "local")
    monkeypatch.setenv("SMB_DEMO_MODE", "0")
    monkeypatch.delenv("SMB_LINK_SECRET", raising=False)
    tid = f"t_pa_dl_{uuid4().hex[:6]}"
    try:
        _seed_wo10_business_data(admin_engine, tid)
        with Session(admin_engine) as s, s.begin():
            create_user_account(
                s,
                tenant_id=tid,
                username="boss_dl",
                display_name="回单测试老板",
                role="boss",
                password="BossDetailLink2026!",
            )
        app = create_app()
        client = TestClient(app)
        assert (
            client.post(
                "/api/auth/login",
                headers=_CSRF,
                json={"username": "boss_dl", "password": "BossDetailLink2026!"},
            ).status_code
            == 200
        )
        resp = client.get("/api/workbench/detail-link?doc_ref=sales_order:SO-M1")
        assert resp.status_code == 503
        assert "setup-security" in resp.json()["detail"]
        assert "SMB_LINK_SECRET" not in resp.text
        assert "RuntimeError" not in resp.text
    finally:
        _cleanup_tenant(admin_engine, tid)


def test_scheduler_default_off_advisory_lock_rls_discovery_and_idempotency(
    admin_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    get_login_rate_limiter().reset()
    monkeypatch.setenv("SMB_ENVIRONMENT", "local")
    monkeypatch.setenv("SMB_DEMO_MODE", "0")
    monkeypatch.delenv("SMB_SCHEDULER", raising=False)
    tid = f"t_pa_sc_{uuid4().hex[:6]}"
    sent_urls: list[str] = []

    def _mock_client() -> httpx.Client:
        def _handler(req: httpx.Request) -> httpx.Response:
            sent_urls.append(str(req.url))
            return httpx.Response(200, json={"errcode": 0, "errmsg": "ok"})

        return httpx.Client(transport=httpx.MockTransport(_handler))

    try:
        # 1) create_app() 默认关闭调度器，TestClient 不会误启后台线程
        app_default = create_app()
        with TestClient(app_default):
            assert app_default.state.scheduler_runtime.running is False
            assert app_default.state.scheduler_runtime.lock_held is False

        # 2) Demo 模式下强制不启调度器
        monkeypatch.setenv("SMB_DEMO_MODE", "1")
        demo_rt = SchedulerRuntime(enabled=True, engine=app_engine(), advisory_lock_key=99110011)
        assert demo_rt.start() is False
        assert demo_rt.running is False
        monkeypatch.setenv("SMB_DEMO_MODE", "0")

        # 3) 双实例争夺同一 PG 咨询锁 -> 仅 1 个进程获锁启动
        lock_key = 99110000 + int(uuid4().hex[:4], 16)
        rt1 = SchedulerRuntime(enabled=True, engine=app_engine(), advisory_lock_key=lock_key)
        rt2 = SchedulerRuntime(enabled=True, engine=app_engine(), advisory_lock_key=lock_key)
        try:
            assert rt1.start() is True
            assert rt1.running is True
            assert rt1.lock_held is True
            assert rt2.start() is False
            assert rt2.running is False
            assert rt2.lock_held is False
        finally:
            rt2.shutdown()
            rt1.shutdown()

        # 4) 灌入租户 + 启用订阅 -> 通过 SECURITY DEFINER 函数在 FORCE RLS 下安全发现活跃租户
        _seed_wo10_business_data(admin_engine, tid)
        with Session(admin_engine) as s, s.begin():
            create_user_account(
                s,
                tenant_id=tid,
                username="boss_sc",
                display_name="调度测试老板",
                role="boss",
                password="BossSched2026!",
            )
            create_user_account(
                s,
                tenant_id=tid,
                username="sales_sc",
                display_name="调度测试业务员",
                role="sales",
                sales_rep_id="张三",
                password="SalesSched2026!",
            )

        app = create_app(webhook_http_client_factory=_mock_client)
        boss_c = TestClient(app)
        sales_c = TestClient(app)
        assert (
            boss_c.post(
                "/api/auth/login",
                headers=_CSRF,
                json={"username": "boss_sc", "password": "BossSched2026!"},
            ).status_code
            == 200
        )
        assert (
            sales_c.post(
                "/api/auth/login",
                headers=_CSRF,
                json={"username": "sales_sc", "password": "SalesSched2026!"},
            ).status_code
            == 200
        )
        r_sub = boss_c.post(
            "/api/admin/webhooks",
            headers=_CSRF,
            json={
                "name": "早报幂等测试群",
                "channel": "wecom_webhook",
                "webhook_url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=schedsecret999",
                "audience_level": "executive",
                "schedule_kind": "morning",
            },
        )
        assert r_sub.status_code == 201, r_sub.text

        discovered = discover_active_webhook_tenants(engine=app_engine())
        assert tid in discovered
        assert "demo" not in discovered

        # 5) 同一天同一早报连续跑 2 次 -> 第 1 次成功，第 2 次幂等跳过（零重复 HTTP 外发）
        with _mock_client() as hc:
            c1 = run_im_webhook_briefs_cycle(
                tid,
                report_kind="morning",
                report_date=date(2026, 6, 15),
                http_client=hc,
                backoff_seconds=0.0,
            )
            c2 = run_im_webhook_briefs_cycle(
                tid,
                report_kind="morning",
                report_date=date(2026, 6, 15),
                http_client=hc,
                backoff_seconds=0.0,
            )
        assert c1["sent_count"] == 1
        assert c1["skipped_idempotent_count"] == 0
        assert c2["sent_count"] == 0
        assert c2["skipped_idempotent_count"] == 1
        assert len(sent_urls) == 1

        # 6) /api/admin/scheduler/status 权限矩阵（仅 boss/admin 可见，且不含 webhook URL）
        assert sales_c.get("/api/admin/scheduler/status").status_code == 403
        st_resp = boss_c.get("/api/admin/scheduler/status")
        assert st_resp.status_code == 200
        st_body = st_resp.json()
        assert "running" in st_body
        assert "lock_held" in st_body
        assert "next_runs" in st_body
        assert "schedsecret999" not in json.dumps(st_body, ensure_ascii=False)
    finally:
        _cleanup_tenant(admin_engine, tid)


def test_setup_remote_blocked_no_status_enum_and_sole_tenant_auto_align(
    admin_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    get_login_rate_limiter().reset()
    monkeypatch.setenv("SMB_ENVIRONMENT", "local")
    monkeypatch.setenv("SMB_DEMO_MODE", "0")
    monkeypatch.delenv("SMB_ALLOW_REMOTE_SETUP", raising=False)
    t1 = f"t_sole_{uuid4().hex[:6]}"
    t2 = f"t_second_{uuid4().hex[:6]}"

    try:
        # 清空现有业务与用户数据，营造干净首装场景（CASCADE 自动清理关联交付/退货等子表）
        with Session(admin_engine) as s, s.begin():
            s.execute(
                text(
                    "TRUNCATE sys_users, std_sales_orders, std_inventory_snapshots,"
                    " std_assignments, std_customers, sync_batches, kb_personal_records CASCADE"
                )
            )

        _seed_wo10_business_data(admin_engine, t1)
        app = create_app()

        # 1) /api/auth/status 绝不泄露租户名称（键集合固定）
        local_c = TestClient(app)
        st = local_c.get("/api/auth/status")
        assert st.status_code == 200
        assert set(st.json().keys()) == {"needs_setup", "demo_enabled"}
        assert st.json()["needs_setup"] is True
        assert t1 not in st.text

        # 2) 非回环来源调用 POST /api/auth/setup 即使伪造 X-Forwarded-For 也硬拒 403
        remote_c = TestClient(app, client=("192.168.1.88", 54321))
        r_rem = remote_c.post(
            "/api/auth/setup",
            headers={**_CSRF, "X-Forwarded-For": "127.0.0.1"},
            json={
                "tenant_id": "default",
                "username": "intruder",
                "display_name": "局域网抢注者",
                "password": "IntruderPass2026!",
                "role": "boss",
            },
        )
        assert r_rem.status_code == 403

        # 3) 库内存在多个非 demo 数据租户时，传 default 拒绝 409 且不列出租户名
        _seed_wo10_business_data(admin_engine, t2)
        r_multi = local_c.post(
            "/api/auth/setup",
            headers=_CSRF,
            json={
                "tenant_id": "default",
                "username": "boss_multi",
                "display_name": "多账套老板",
                "password": "BossMultiPass2026!",
                "role": "boss",
            },
        )
        assert r_multi.status_code == 409
        assert t1 not in r_multi.text
        assert t2 not in r_multi.text

        # 4) 仅剩唯一非 demo 数据租户 t1 时，传 default 自动对齐到 t1
        _cleanup_tenant(admin_engine, t2)
        r_sole = local_c.post(
            "/api/auth/setup",
            headers=_CSRF,
            json={
                "tenant_id": "default",
                "username": "boss_sole",
                "display_name": "单账套老板",
                "password": "BossSolePass2026!",
                "role": "boss",
            },
        )
        assert r_sole.status_code == 201, r_sole.text
        assert r_sole.json()["user"]["tenant_id"] == t1
    finally:
        _cleanup_tenant(admin_engine, t2)
        _cleanup_tenant(admin_engine, t1)


def test_guide_and_compose_plan_a_contracts() -> None:
    guide = (REPO_ROOT / "啄客AI_项目说明与AI自动部署指南.md").read_text(encoding="utf-8")
    assert "pathlib.Path('.env')" not in guide
    assert "不自动读取 `.env`" in guide
    assert "runtime.env" in guide
    assert "SMB_PG_PORT" in guide
    assert "SMB_LINK_SECRET" in guide
    assert "smb setup-security" in guide
    assert "scripts/preflight.sh" in guide
    assert "scripts/preflight.ps1" in guide

    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "name: ${SMB_COMPOSE_PROJECT:-shangmao-bot}" in compose
