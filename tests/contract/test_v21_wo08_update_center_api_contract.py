"""V21-WO-08 契约测试：后台看板市场与热更新中心 API、权限隔离、离线包热装与回滚。"""

from __future__ import annotations

import base64
import json
import re
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.app import create_app
from shangmao.auth.rate_limit import get_login_rate_limiter
from shangmao.auth.service import create_user_account
from shangmao.updater.app_updater import clear_cached_app_update
from shangmao.updater.trust import (
    canonical_json_bytes,
    generate_ed25519_keypair,
    sha256_hex,
    sign_ed25519,
)
from tests.contract.test_v21_wo07_board_pack_hotfix_contract import (
    EXAMPLES_DIR,
    _make_catalog_bytes,
    _pack_example_dir_to_bytes,
)

pytestmark = pytest.mark.contract
_CSRF = {"X-SMB-CSRF": "1"}


def _make_releases_bytes(priv_b64: str, key_id: str) -> bytes:
    unsigned = {
        "schema_version": "1.0",
        "generated_at": "2026-12-01T00:00:00Z",
        "key_id": key_id,
        "latest": {
            "version": "2.2.0",
            "published_at": "2026-12-01T00:00:00Z",
            "changelog": "新增核心版本特性",
            "release_notes_url": "https://github.com/shangmao-bot/shangmao-bot/releases/tag/v2.2.0",
            "wheel_url": "https://releases.shangmao-demo.example/shangmao_bot-2.2.0-py3-none-any.whl",
            "mirror_wheel_url": None,
            "wheel_sha256": sha256_hex(b"dummy-wheel"),
            "min_python": "3.11",
            "requires_migration": True,
            "git_tag": "v2.2.0",
        },
    }
    sig = sign_ed25519(canonical_json_bytes(unsigned), priv_b64)
    return json.dumps({**unsigned, "signature": sig}, ensure_ascii=False).encode("utf-8")


def test_update_center_api_rbac_hot_install_offline_upgrade_and_rollback(
    admin_engine, seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear_cached_app_update()
    get_login_rate_limiter().reset()
    priv, pub = generate_ed25519_keypair()
    key_id = "wo08-official"
    monkeypatch.setenv("SMB_EXTRA_TRUSTED_PUBKEY", f"{key_id}:{pub}")
    monkeypatch.setenv("SMB_DEMO_MODE", "1")
    monkeypatch.setenv(
        "SMB_RELEASES_MANIFEST_URL",
        "https://releases.shangmao-demo.example/releases-manifest.json",
    )

    t = seed.tenant_id
    with Session(admin_engine) as s, s.begin():
        s.execute(text("DELETE FROM sys_users"))
        s.execute(text("DELETE FROM sys_auth_audit_logs"))
        create_user_account(
            s,
            tenant_id=t,
            username="boss8",
            display_name="八号老板",
            role="boss",
            password="BossUpdate2026!",
        )
        create_user_account(
            s,
            tenant_id=t,
            username="fin8",
            display_name="八号财务",
            role="finance",
            password="FinUpdate2026!",
        )

    p1_v1 = _pack_example_dir_to_bytes(
        Path(EXAMPLES_DIR) / "expiry-slow-moving-monitor",
        priv_b64=priv,
        key_id=key_id,
    )
    p1_v11 = _pack_example_dir_to_bytes(
        Path(EXAMPLES_DIR) / "expiry-slow-moving-monitor",
        priv_b64=priv,
        key_id=key_id,
        version_override="1.1.0",
        title_override="临期与滞销专项监控包 v1.1",
        module_title_override="临期与滞销监控（热升级版）",
    )
    base = "https://releases.shangmao-demo.example"
    mock_blobs = {
        f"{base}/packs-manifest.json": _make_catalog_bytes(
            [
                (
                    "expiry-slow-moving-monitor",
                    "1.0.0",
                    "临期与滞销专项监控包",
                    p1_v1,
                    ["boss", "finance", "scm", "admin"],
                )
            ],
            priv_b64=priv,
            key_id=key_id,
        ),
        f"{base}/expiry-slow-moving-monitor-1.0.0.smbpack.zip": p1_v1,
        f"{base}/releases-manifest.json": _make_releases_bytes(priv, key_id),
    }

    def _client_factory() -> httpx.Client:
        return httpx.Client(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, content=mock_blobs[str(req.url)])
                if str(req.url) in mock_blobs
                else httpx.Response(404)
            )
        )

    app = create_app(updater_http_client_factory=_client_factory)

    # 1) 未登录访问 /cockpit 服务端 302 跳转至 /login
    boss_c = TestClient(app)
    ck_unauth = boss_c.get("/cockpit", follow_redirects=False)
    assert ck_unauth.status_code == 302
    assert ck_unauth.headers["location"] == "/login?next=/cockpit"

    # 2) 登录 boss 与 finance；登录后 /cockpit 挂载更新中心入口；非 boss/admin 与 Demo 一律 403
    assert (
        boss_c.post(
            "/api/auth/login",
            headers=_CSRF,
            json={"username": "boss8", "password": "BossUpdate2026!"},
        ).status_code
        == 200
    )
    ck = boss_c.get("/cockpit")
    assert ck.status_code == 200
    assert 'id="btn-updates-center"' in ck.text
    assert "/static/cockpit/updates_center.js" in ck.text
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", ck.text, re.I)
    fin_c = TestClient(app)
    assert (
        fin_c.post(
            "/api/auth/login",
            headers=_CSRF,
            json={"username": "fin8", "password": "FinUpdate2026!"},
        ).status_code
        == 200
    )
    assert fin_c.get("/api/admin/updates/summary").status_code == 403
    assert TestClient(app).get("/api/admin/updates/summary?demo=1").status_code == 403
    assert (
        boss_c.post("/api/admin/updates/check", json={"source_id": "official"}).status_code == 403
    )  # 缺 CSRF

    # 3) 配置更新源 -> 检查在线看板包 + 核心版本 -> 热安装 v1.0.0
    assert boss_c.get("/api/admin/updates/summary").status_code == 200
    save_src = boss_c.put(
        "/api/admin/updates/source",
        headers=_CSRF,
        json={
            "source_id": "official",
            "name": "测试官方源",
            "manifest_url": f"{base}/packs-manifest.json",
        },
    )
    assert save_src.status_code == 200

    chk = boss_c.post("/api/admin/updates/check", headers=_CSRF, json={"source_id": "official"})
    assert chk.status_code == 200, chk.text
    chk_body = chk.json()
    assert chk_body["available_packs"][0]["pack_id"] == "expiry-slow-moving-monitor"
    assert chk_body["available_packs"][0]["status"] == "new"
    assert chk_body["app_update"]["update_available"] is True
    assert chk_body["app_update"]["latest_version"] == "2.2.0"

    inst = boss_c.post(
        "/api/admin/updates/packs/install",
        headers=_CSRF,
        json={"pack_id": "expiry-slow-moving-monitor", "source_id": "official"},
    )
    assert inst.status_code == 200, inst.text
    slug = inst.json()["result"]["module_slugs"][0]
    assert boss_c.get(f"/api/workbench/modules/{slug}").status_code == 200

    # 4) 纯内网离线导入已签名 v1.1.0 升级包 -> 免重启热升级
    up = boss_c.post(
        "/api/admin/updates/packs/install-local",
        headers=_CSRF,
        json={"pack_b64": base64.b64encode(p1_v11).decode("ascii")},
    )
    assert up.status_code == 200, up.text
    assert up.json()["result"]["action"] == "upgrade"
    assert up.json()["result"]["version"] == "1.1.0"

    # 5) 一键原子回滚回 v1.0.0 + 下架
    rb = boss_c.post(
        "/api/admin/updates/packs/expiry-slow-moving-monitor/rollback",
        headers=_CSRF,
        json={},
    )
    assert rb.status_code == 200
    assert rb.json()["result"]["version"] == "1.0.0"

    un = boss_c.post(
        "/api/admin/updates/packs/expiry-slow-moving-monitor/uninstall",
        headers=_CSRF,
    )
    assert un.status_code == 200
    assert un.json()["result"]["action"] == "uninstall"
    boss_active_slugs = {
        m["slug"] for m in boss_c.get("/api/workbench/bootstrap").json()["custom_modules"]
    }
    assert slug not in boss_active_slugs
    assert fin_c.get(f"/api/workbench/modules/{slug}").status_code == 404

    clear_cached_app_update()
    get_login_rate_limiter().reset()
