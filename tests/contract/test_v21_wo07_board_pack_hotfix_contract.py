"""V21-WO-07 契约测试：签名看板包端到端拉取、验签、免重启热生效、权限隔离、升级与原子回滚。"""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session

from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import ViewerContext, contains_sensitive_sales_keys
from shangmao.auth.service import authenticate_password, create_user_account
from shangmao.auth.sessions import SESSION_COOKIE_NAME
from shangmao.db.engine import app_engine
from shangmao.modules.compiler import ModuleCompileError
from shangmao.updater.pack_manager import (
    check_available_packs,
    install_or_upgrade_pack,
    install_or_upgrade_pack_bytes,
    list_installed_packs,
    rollback_pack,
    uninstall_pack,
    upsert_update_source,
)
from shangmao.updater.trust import (
    canonical_json_bytes,
    generate_ed25519_keypair,
    sha256_hex,
    sign_ed25519,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
EXAMPLES_DIR = REPO_ROOT / "examples" / "board_packs"
pytestmark = pytest.mark.contract


def _pack_example_dir_to_bytes(
    src_dir: Path,
    *,
    priv_b64: str,
    key_id: str,
    version_override: str | None = None,
    title_override: str | None = None,
    module_title_override: str | None = None,
    force_sales_role: bool = False,
) -> bytes:
    meta = json.loads((src_dir / "pack.json").read_text(encoding="utf-8"))
    if version_override:
        meta["version"] = version_override
    if title_override:
        meta["title"] = title_override
    if force_sales_role:
        for m in meta["modules"]:
            if "sales" not in m["requested_roles"]:
                m["requested_roles"].append("sales")

    blobs: dict[str, bytes] = {}
    for mod in meta["modules"]:
        raw_obj = json.loads((src_dir / mod["path"]).read_text(encoding="utf-8"))
        if module_title_override:
            raw_obj["title"] = module_title_override
        blobs[mod["path"]] = json.dumps(raw_obj, ensure_ascii=False).encode("utf-8")

    manifest_obj = {
        "schema_version": "1.0",
        "pack_id": meta["pack_id"],
        "version": meta["version"],
        "title": meta["title"],
        "summary": meta.get("summary", ""),
        "changelog": meta.get("changelog", ""),
        "min_app_version": meta.get("min_app_version", "1.0.0"),
        "key_id": key_id,
        "published_at": "2026-12-01T00:00:00Z",
        "modules": meta["modules"],
        "strategy_cards": [],
        "insight_cards": [],
        "files_sha256": {k: sha256_hex(v) for k, v in sorted(blobs.items())},
    }
    m_bytes = canonical_json_bytes(manifest_obj)
    sig_b64 = sign_ed25519(m_bytes, priv_b64)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", m_bytes)
        zf.writestr("manifest.sig", (sig_b64 + "\n").encode("ascii"))
        for rel, data in sorted(blobs.items()):
            zf.writestr(rel, data)
    return buf.getvalue()


def _make_catalog_bytes(
    items: list[tuple[str, str, str, bytes, list[str]]],
    *,
    priv_b64: str,
    key_id: str,
) -> bytes:
    pack_entries = []
    for pack_id, version, title, zbytes, roles in items:
        pack_entries.append(
            {
                "pack_id": pack_id,
                "version": version,
                "title": title,
                "summary": f"{title} 摘要",
                "changelog": f"v{version} 更新",
                "min_app_version": "1.0.0",
                "download_url": f"https://releases.shangmao-demo.example/{pack_id}-{version}.smbpack.zip",
                "mirror_download_url": None,
                "sha256": sha256_hex(zbytes),
                "size_bytes": len(zbytes),
                "roles_preview": roles,
                "published_at": "2026-12-01T00:00:00Z",
            }
        )
    unsigned = {
        "schema_version": "1.0",
        "generated_at": "2026-12-01T00:00:00Z",
        "key_id": key_id,
        "packs": pack_entries,
    }
    sig = sign_ed25519(canonical_json_bytes(unsigned), priv_b64)
    return json.dumps({**unsigned, "signature": sig}, ensure_ascii=False).encode("utf-8")


def _seed_tenant_for_hotfix(admin_engine, seed) -> tuple[str, str, str]:
    t = seed.tenant_id
    with Session(admin_engine) as s, s.begin():
        s.execute(
            text(
                "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                " VALUES (:t, now(), 'wo07', :h)"
            ),
            {"t": t, "h": f"wo07-{t}"},
        )
        bid = s.execute(
            text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t"), {"t": t}
        ).scalar_one()
        cid = s.execute(
            text(
                "INSERT INTO std_customers (tenant_id, name, customer_role)"
                " VALUES (:t, '康宁便利', 'terminal') RETURNING customer_id"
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
                "valid_from, assignment_source, import_batch_id) VALUES (:t, :c, 'rep-z', "
                "'2026-01-01', 'erp_master', (SELECT batch_id FROM _b LIMIT 1))"
            ),
            {"t": t, "c": cid},
        )
        pid = s.execute(
            text(
                "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                " VALUES (:t, 'SKU-7', '鲜橙汁', '饮料') RETURNING product_id"
            ),
            {"t": t},
        ).scalar_one()
        oid = s.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id, batch_id)"
                " VALUES (:t, 'S7-01', '2026-11-22', now(), :c, :b) RETURNING order_id"
            ),
            {"t": t, "c": cid, "b": bid},
        ).scalar_one()
        s.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, unit_cost_cents, base_unit, base_qty)"
                " VALUES (:t, :o, :p, '箱', 4, 8000, 5000, '瓶', 48)"
            ),
            {"t": t, "o": oid, "p": pid},
        )
        boss_u = f"boss7_{t[-6:]}"
        sales_u = f"sales7_{t[-6:]}"
        create_user_account(
            s,
            tenant_id=t,
            username=boss_u,
            display_name="七号老板",
            role="boss",
            password="BossHotfix2026!",
        )
        create_user_account(
            s,
            tenant_id=t,
            username=sales_u,
            display_name="七号业务员",
            role="sales",
            sales_rep_id="rep-z",
            password="SalesHotfix2026!",
        )
    return t, boss_u, sales_u


def test_hotfix_tables_rls_and_append_only_revisions(admin_engine, as_role, seed) -> None:
    """hotfix 三表受 FORCE RLS 保护；sales 零权限；修订表禁止 UPDATE/DELETE。"""
    t = seed.tenant_id
    with as_role(t, "rep-1", "sales") as ss:
        for tbl in ("hotfix_update_sources", "hotfix_installed_packs", "hotfix_pack_revisions"):
            with pytest.raises(ProgrammingError):
                ss.execute(text(f"SELECT * FROM {tbl}"))
            ss.rollback()

    with as_role(t, "boss-1", "boss") as sb:
        with pytest.raises(ProgrammingError):
            sb.execute(text("DELETE FROM hotfix_pack_revisions"))
        sb.rollback()


def test_board_pack_end_to_end_hot_install_isolation_upgrade_rollback_uninstall(
    admin_engine, as_role, seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """完整闭环：拉取清单、验签、免重启热加载、业务员零成本隔离、升级、一键回滚与下架。"""
    priv, pub = generate_ed25519_keypair()
    key_id = "test-official-v21"
    monkeypatch.setenv("SMB_EXTRA_TRUSTED_PUBKEY", f"{key_id}:{pub}")

    t, boss_u, sales_u = _seed_tenant_for_hotfix(admin_engine, seed)
    boss_viewer = ViewerContext(tenant_id=t, user_id=boss_u, role="boss", is_demo=False)

    # 1) 打包两个内置官方示例看板包（v1.0.0）以及升级包（v1.1.0）
    pack1_v1 = _pack_example_dir_to_bytes(
        EXAMPLES_DIR / "expiry-slow-moving-monitor",
        priv_b64=priv,
        key_id=key_id,
    )
    pack1_v11 = _pack_example_dir_to_bytes(
        EXAMPLES_DIR / "expiry-slow-moving-monitor",
        priv_b64=priv,
        key_id=key_id,
        version_override="1.1.0",
        title_override="临期与滞销专项监控包（升级版）",
        module_title_override="临期与滞销专项监控 v1.1",
    )
    pack2_v1 = _pack_example_dir_to_bytes(
        EXAMPLES_DIR / "vip-churn-alert-pack",
        priv_b64=priv,
        key_id=key_id,
    )

    # 构造离线模拟 HTTPS 官方发布源
    base_dl = "https://releases.shangmao-demo.example"
    blobs_v1: dict[str, bytes] = {
        f"{base_dl}/packs-manifest.json": _make_catalog_bytes(
            [
                (
                    "expiry-slow-moving-monitor",
                    "1.0.0",
                    "临期与滞销专项监控包",
                    pack1_v1,
                    ["boss", "finance", "scm", "admin"],
                ),
                (
                    "vip-churn-alert-pack",
                    "1.0.0",
                    "高价值客户流失预警包",
                    pack2_v1,
                    ["boss", "finance", "ops", "scm", "admin", "sales"],
                ),
            ],
            priv_b64=priv,
            key_id=key_id,
        ),
        f"{base_dl}/expiry-slow-moving-monitor-1.0.0.smbpack.zip": pack1_v1,
        f"{base_dl}/vip-churn-alert-pack-1.0.0.smbpack.zip": pack2_v1,
    }

    def _mock_handler_v1(request: httpx.Request) -> httpx.Response:
        data = blobs_v1.get(str(request.url))
        return httpx.Response(200, content=data) if data is not None else httpx.Response(404)

    mock_client_v1 = httpx.Client(transport=httpx.MockTransport(_mock_handler_v1))

    # 在同一个已启动的 FastAPI 实例下（全程零重启）测试免重启热生效！
    app = create_app()
    boss_login = authenticate_password(
        username=boss_u, password="BossHotfix2026!", engine=app_engine()
    )
    sales_login = authenticate_password(
        username=sales_u, password="SalesHotfix2026!", engine=app_engine()
    )

    boss_http = TestClient(app)
    boss_http.cookies.set(SESSION_COOKIE_NAME, boss_login.raw_token)
    sales_http = TestClient(app)
    sales_http.cookies.set(SESSION_COOKIE_NAME, sales_login.raw_token)

    assert boss_http.get("/api/workbench/bootstrap").json()["custom_modules"] == []

    # 2) 配置更新源并检查可用包 -> 两个包均显示 new -> 热安装两个包
    with as_role(t, boss_u, "boss") as s:
        upsert_update_source(
            s,
            boss_viewer,
            source_id="official",
            name="测试官方源",
            manifest_url="https://releases.shangmao-demo.example/packs-manifest.json",
        )
        _cat, avail = check_available_packs(
            s, boss_viewer, source_id="official", http_client=mock_client_v1
        )
        assert {a.pack_id: a.status for a in avail} == {
            "expiry-slow-moving-monitor": "new",
            "vip-churn-alert-pack": "new",
        }
        r1 = install_or_upgrade_pack(
            s,
            boss_viewer,
            pack_id="expiry-slow-moving-monitor",
            source_id="official",
            http_client=mock_client_v1,
        )
        r2 = install_or_upgrade_pack(
            s,
            boss_viewer,
            pack_id="vip-churn-alert-pack",
            source_id="official",
            http_client=mock_client_v1,
        )
        assert r1.action == "install"
        assert len(r1.module_slugs) == 1
        assert r2.action == "install"
        assert len(r2.module_slugs) == 2

    expiry_slug = r1.module_slugs[0]
    radar_slug, margin_slug = r2.module_slugs[0], r2.module_slugs[1]

    # 3) 免重启立即生效 + 严格岗位权限隔离验证
    boss_boot = boss_http.get("/api/workbench/bootstrap").json()
    boss_slugs = {m["slug"]: m["title"] for m in boss_boot["custom_modules"]}
    assert expiry_slug in boss_slugs
    assert boss_slugs[expiry_slug] == "临期与滞销专项监控"
    assert radar_slug in boss_slugs
    assert margin_slug in boss_slugs
    assert boss_http.get(f"/api/workbench/modules/{expiry_slug}").status_code == 200
    assert boss_http.get(f"/api/workbench/modules/{margin_slug}").status_code == 200

    # 业务员只能看到无成本的流失雷达，含成本估值与毛利应收的两张包看板彻底不可见（404）
    sales_boot = sales_http.get("/api/workbench/bootstrap").json()
    sales_slugs = {m["slug"] for m in sales_boot["custom_modules"]}
    assert radar_slug in sales_slugs
    assert expiry_slug not in sales_slugs
    assert margin_slug not in sales_slugs
    assert sales_http.get(f"/api/workbench/modules/{expiry_slug}").status_code == 404
    assert sales_http.get(f"/api/workbench/modules/{margin_slug}").status_code == 404
    sales_radar = sales_http.get(f"/api/workbench/modules/{radar_slug}")
    assert sales_radar.status_code == 200
    assert contains_sensitive_sales_keys(sales_radar.json()) == []

    # 4) 恶意包试图给 sales 开放含成本组件 -> 编译门禁 G4 拦截，整包回滚不落库
    evil_pack = _pack_example_dir_to_bytes(
        EXAMPLES_DIR / "expiry-slow-moving-monitor",
        priv_b64=priv,
        key_id=key_id,
        version_override="1.0.9",
        force_sales_role=True,
    )
    with pytest.raises(ModuleCompileError), as_role(t, boss_u, "boss") as s:
        install_or_upgrade_pack_bytes(s, boss_viewer, evil_pack)

    # 5) 检测到 v1.1.0 更新 -> 热升级 -> 标题立刻变化 -> 一键回滚回 v1.0.0 -> 一键下架
    blobs_v11 = {
        "https://releases.shangmao-demo.example/packs-manifest.json": _make_catalog_bytes(
            [
                (
                    "expiry-slow-moving-monitor",
                    "1.1.0",
                    "临期与滞销专项监控包（升级版）",
                    pack1_v11,
                    ["boss", "finance", "scm", "admin"],
                ),
            ],
            priv_b64=priv,
            key_id=key_id,
        ),
        f"{base_dl}/expiry-slow-moving-monitor-1.1.0.smbpack.zip": pack1_v11,
    }
    mock_client_v11 = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, content=blobs_v11[str(req.url)])
            if str(req.url) in blobs_v11
            else httpx.Response(404)
        )
    )
    with as_role(t, boss_u, "boss") as s:
        _, avail2 = check_available_packs(
            s, boss_viewer, source_id="official", http_client=mock_client_v11
        )
        assert avail2[0].status == "update_available"
        up = install_or_upgrade_pack(
            s,
            boss_viewer,
            pack_id="expiry-slow-moving-monitor",
            source_id="official",
            http_client=mock_client_v11,
        )
        assert up.action == "upgrade"
        assert up.version == "1.1.0"
        assert up.module_slugs == [expiry_slug]

    boss_boot_up = boss_http.get("/api/workbench/bootstrap").json()
    up_map = {m["slug"]: m["title"] for m in boss_boot_up["custom_modules"]}
    assert up_map[expiry_slug] == "临期与滞销专项监控 v1.1"

    # 一键回滚到 v1.0.0
    with as_role(t, boss_u, "boss") as s:
        rb = rollback_pack(s, boss_viewer, "expiry-slow-moving-monitor")
        assert rb.action == "rollback"
        assert rb.version == "1.0.0"
        installed_list = list_installed_packs(s, boss_viewer)
        exp_rec = next(p for p in installed_list if p["pack_id"] == "expiry-slow-moving-monitor")
        assert exp_rec["current_version"] == "1.0.0"
        assert len(exp_rec["revisions"]) == 3  # install -> upgrade -> rollback

    boss_boot_rb = boss_http.get("/api/workbench/bootstrap").json()
    rb_map = {m["slug"]: m["title"] for m in boss_boot_rb["custom_modules"]}
    assert rb_map[expiry_slug] == "临期与滞销专项监控"

    # 一键下架 -> 该包模块立刻从导航消失
    with as_role(t, boss_u, "boss") as s:
        un = uninstall_pack(s, boss_viewer, "expiry-slow-moving-monitor")
        assert un.action == "uninstall"
    boss_boot_un = boss_http.get("/api/workbench/bootstrap").json()
    assert expiry_slug not in {m["slug"] for m in boss_boot_un["custom_modules"]}
