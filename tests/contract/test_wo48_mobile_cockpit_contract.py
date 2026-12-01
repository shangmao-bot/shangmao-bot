"""WO-48 移动端路由契约、静态资源与六岗安全边界回归测试。"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import contains_sensitive_keys
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.instance import init_instance

pytestmark = pytest.mark.contract


def _auth(user: str, password: str) -> dict[str, str]:
    tok = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {tok}"}


def _seed_mobile_tenant(seed: Any, tmp_path: Path) -> tuple[str, Path]:
    t = seed.tenant_id
    cfg = tmp_path / "inst_wo48"
    init_instance(cfg)
    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"wo48-{t}",
                data_cutoff_at="2026-10-31T23:59:59+08:00",
                exporter_name="zhoupu-test",
                source_system="zhoupu",
                tables={
                    "customers": [
                        {
                            "external_code": "MC1",
                            "name": "城北旺家超市",
                            "customer_role": "terminal",
                        },
                        {
                            "external_code": "MC2",
                            "name": "城南顺丰便利",
                            "customer_role": "terminal",
                        },
                    ],
                    "products": [
                        {
                            "sku": "690123450001",
                            "name": "蒙牛纯甄酸奶整箱",
                            "base_category": "低温奶",
                            "unit_cost": "36.00",
                        },
                        {
                            "sku": "690123450002",
                            "name": "农夫山泉东方树叶茉莉花茶",
                            "base_category": "茶饮",
                            "unit_cost": "42.00",
                        },
                    ],
                    "warehouses": [{"name": "主仓", "warehouse_type": "main", "is_sellable": True}],
                    "sales_orders": [
                        {
                            "doc_no": "MSO-1001",
                            "business_date": "2026-10-15",
                            "customer_name": "城北旺家超市",
                            "route_name": "城北线",
                        },
                        {
                            "doc_no": "MSO-1002",
                            "business_date": "2026-10-20",
                            "customer_name": "城南顺丰便利",
                            "route_name": "城南线",
                        },
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "MSO-1001",
                            "sku": "690123450001",
                            "trade_unit": "箱",
                            "trade_qty": "10",
                            "trade_unit_price": "50.00",
                            "base_unit": "箱",
                            "base_qty": "10",
                        },
                        {
                            "doc_no": "MSO-1002",
                            "sku": "690123450002",
                            "trade_unit": "箱",
                            "trade_qty": "5",
                            "trade_unit_price": "60.00",
                            "base_unit": "箱",
                            "base_qty": "5",
                        },
                    ],
                    "returns": [],
                    "inventory_snapshots": [
                        {
                            "snapshot_date": "2026-10-31",
                            "warehouse_name": "主仓",
                            "sku": "690123450001",
                            "on_hand": "12",
                            "allocated": "2",
                            "available": "10",
                        },
                    ],
                },
            ),
        )
    return t, cfg


def test_wo48_mobile_shell_auth_assets_and_desktop_intact(
    seed: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    t, cfg = _seed_mobile_tenant(seed, tmp_path)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "mob-secret-48")
    monkeypatch.setenv("SMB_DEMO_MODE", "1")

    app = create_app(config_dir=cfg, local_identity=(t, "boss-m", "boss"))
    client = TestClient(app)

    # 1. 未认证且带 local_identity：/cockpit/m 与 /cockpit/m?local=1 均 302 跳转至根路径 /m
    #    后返回 401 Basic（确保浏览器 Basic Auth 保护空间覆盖 "/" 下的 /api/workbench/* 与 /d/*）
    r_redir = client.get("/cockpit/m", follow_redirects=False)
    assert r_redir.status_code == 302
    assert r_redir.headers.get("location") == "/m"
    assert r_redir.headers.get("cache-control") == "no-store"

    r_redir_local = client.get("/cockpit/m?local=1", follow_redirects=False)
    assert r_redir_local.status_code == 302
    assert r_redir_local.headers.get("location") == "/m?local=1"
    assert r_redir_local.headers.get("cache-control") == "no-store"

    r_unauth = client.get("/cockpit/m")
    assert r_unauth.status_code == 401
    assert "Basic" in r_unauth.headers.get("www-authenticate", "")

    r_m_unauth = client.get("/m")
    assert r_m_unauth.status_code == 401
    assert "Basic" in r_m_unauth.headers.get("www-authenticate", "")

    # 1b. 输错本机口令或浏览器自动填充同主机旧口令时：HTML 入口重弹 401 Basic，API 保持 403
    wrong_hdr = _auth("boss-m", "wrong-stale-password")
    for shell_path in ("/cockpit", "/m", "/cockpit/m"):
        r_bad = client.get(shell_path, headers=wrong_hdr)
        assert r_bad.status_code == 401, f"{shell_path} 错口令应重弹 401 Basic"
        assert "Basic" in r_bad.headers.get("www-authenticate", "")
    assert client.get("/api/workbench/bootstrap", headers=wrong_hdr).status_code == 403

    # 2. 认证后 /cockpit/m 与 /m 均返回移动端壳子 HTML + Cache-Control: no-store
    for m_path in ("/cockpit/m", "/m"):
        r_ok = client.get(m_path, headers=_auth("boss-m", "mob-secret-48"))
        assert r_ok.status_code == 200
        assert r_ok.headers.get("cache-control") == "no-store"
        assert "/static/cockpit/mobile/mobile_app.js" in r_ok.text
        assert 'id="m-tabbar"' in r_ok.text

    # 3. Demo 模式可直接打开 /cockpit/m?demo=1
    r_demo = client.get("/cockpit/m?demo=1")
    assert r_demo.status_code == 200
    assert "/static/cockpit/mobile/mobile_app.js" in r_demo.text

    # 4. 桌面端 /cockpit 完全不受破坏
    r_pc = client.get("/cockpit", headers=_auth("boss-m", "mob-secret-48"))
    assert r_pc.status_code == 200
    assert 'id="ck-nav"' in r_pc.text
    assert 'id="ck-mobile-banner"' in r_pc.text

    # 5. 所有手机静态资源均 200 可读
    for asset in (
        "/static/cockpit/mobile/mobile.css",
        "/static/cockpit/mobile/mobile_ui.js",
        "/static/cockpit/mobile/mobile_charts.js",
        "/static/cockpit/mobile/mobile_views.js",
        "/static/cockpit/mobile/mobile_modules.js",
        "/static/cockpit/mobile/mobile_app.js",
    ):
        ra = client.get(asset)
        assert ra.status_code == 200, f"静态资源不可读: {asset}"


@pytest.mark.parametrize("role", ["boss", "admin", "finance", "scm", "ops", "sales"])
def test_wo48_six_roles_mobile_api_boundaries_and_sensitive_key_guard(
    seed: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    """确认移动端复用的全部接口在 6 个岗位下均零敏感字段泄露、权限边界严密。"""
    t, cfg = _seed_mobile_tenant(seed, tmp_path)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "mob-role-pass")

    user_id = f"u-{role}"
    app = create_app(config_dir=cfg, local_identity=(t, user_id, role))
    client = TestClient(app)
    hdrs = _auth(user_id, "mob-role-pass")

    # 手机页壳子对全部 6 个已认证岗位均可打开
    rm = client.get("/cockpit/m", headers=hdrs)
    assert rm.status_code == 200

    # Bootstrap 按岗位严格返回允许视角与 module_caps
    rb = client.get("/api/workbench/bootstrap", headers=hdrs)
    assert rb.status_code == 200
    boot = rb.json()
    tab_ids = {tab["id"] for tab in boot["tabs"]}
    caps = boot["module_caps"]

    if role == "sales":
        assert "finance" not in tab_ids
        assert "procurement" not in tab_ids
        assert "data-ontology" not in tab_ids
        assert caps["can_create"] is False
        assert caps["can_publish"] is False
    elif role in {"ops", "scm"}:
        assert "finance" not in tab_ids
        assert "expenses-roi" not in tab_ids
        assert "procurement" in tab_ids
        assert caps["can_create"] is True
        assert caps["can_publish"] is False
    elif role == "finance":
        assert "finance" in tab_ids
        assert caps["can_create"] is True
        assert caps["can_publish"] is False
    else:
        assert "finance" in tab_ids
        assert caps["can_create"] is True
        assert caps["can_publish"] is True

    # 对每个允许视角拉取载荷，执行按岗位敏感键扫雷（ops/scm/sales 绝不泄露成本/毛利）
    for tid in tab_ids:
        r_tab = client.get(f"/api/workbench/{tid}", headers=hdrs)
        assert r_tab.status_code == 200
        payload = r_tab.json()
        if role in {"sales", "ops", "scm"}:
            # 校验核心业务数据载荷与披露对象零越权键泄露
            if role == "sales":
                assert contains_sensitive_keys(payload["data"], "sales") == []
                assert contains_sensitive_keys(payload["disclosure"], "sales") == []
            elif role == "ops":
                # ops 在 procurement 可见库存状态但不见估值与采购额（后端彻底剔除敏感键）
                if tid == "procurement":
                    assert payload["data"]["kpi"]["cost_visible"] is False
                    assert "inventory_value_cents" not in payload["data"]["kpi"]
                assert contains_sensitive_keys(payload["data"], "ops") == []
            elif role == "scm":
                # scm 遵循 09 号方案四档敏感度：可看 SCM_COST，严禁泄露 FIN_COST
                if tid == "procurement":
                    assert payload["data"]["kpi"]["cost_visible"] is True
                assert contains_sensitive_keys(payload["data"], "scm") == []


def test_wo48_mobile_compose_atomic_publish_rollback_and_conflict(
    seed: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """闭环 P1-4 与 P2-15：compose→创建→原子更新发布→409/422 零污染→下架全链路。"""
    t, cfg = _seed_mobile_tenant(seed, tmp_path)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "mob-atom-pass")
    app = create_app(config_dir=cfg, local_identity=(t, "boss-atom", "boss"))
    client = TestClient(app)
    hdrs = {**_auth("boss-atom", "mob-atom-pass"), "X-SMB-CSRF": "1"}

    # 1. /compose 走离线确定性编排 + 脱敏
    rc = client.post(
        "/api/workbench/modules/compose",
        headers=hdrs,
        json={"prompt": "帮我建一个重点门店沉默预警看板", "prefer_offline": True},
    )
    assert rc.status_code == 200
    comp = rc.json()
    assert comp["mode"] == "compose"
    spec = comp["spec"]

    # 2. 创建私有草稿并上架
    r_cr = client.post("/api/workbench/modules", headers=hdrs, json={"spec": spec})
    assert r_cr.status_code == 200
    mod = r_cr.json()["module"]
    slug = mod["slug"]
    ver1 = mod["spec_version"]

    r_pub1 = client.post(
        f"/api/workbench/modules/{slug}/publish",
        headers={**hdrs, "If-Match": str(ver1)},
        json={
            "expected_version": ver1,
            "visibility_scope": "private_owner",
            "pinned": False,
        },
    )
    assert r_pub1.status_code == 200
    ver2 = r_pub1.json()["module"]["spec_version"]
    orig_title = r_pub1.json()["module"]["title"]

    # 3. 原子发布失败场景（版本冲突 409 / 非法 spec 422）：绝不得污染已上架线上模块
    bad_spec_title = {**spec, "title": "冲突测试标题"}
    r_409 = client.post(
        f"/api/workbench/modules/{slug}/publish",
        headers={**hdrs, "If-Match": str(ver1)},
        json={
            "expected_version": ver1,
            "spec": bad_spec_title,
            "visibility_scope": "private_owner",
            "pinned": False,
        },
    )
    assert r_409.status_code == 409

    bad_spec_422 = {**spec, "sections": []}
    r_422 = client.post(
        f"/api/workbench/modules/{slug}/publish",
        headers={**hdrs, "If-Match": str(ver2)},
        json={
            "expected_version": ver2,
            "spec": bad_spec_422,
            "visibility_scope": "private_owner",
            "pinned": False,
        },
    )
    assert r_422.status_code == 422

    # 校验线上模块版本与标题 100% 未被污染
    r_get_before = client.get(f"/api/workbench/modules/{slug}", headers=hdrs)
    assert r_get_before.status_code == 200
    assert r_get_before.json()["module"]["spec_version"] == ver2
    assert r_get_before.json()["module"]["title"] == orig_title

    # 4. 原子更新并发布（单次事务更新 spec + 共享岗位），再下架
    updated_spec = {**spec, "title": "原子更新后手机看板"}
    r_pub2 = client.post(
        f"/api/workbench/modules/{slug}/publish",
        headers={**hdrs, "If-Match": str(ver2)},
        json={
            "expected_version": ver2,
            "spec": updated_spec,
            "visibility_scope": "role_shared",
            "allowed_roles": ["boss", "ops"],
            "pinned": False,
        },
    )
    assert r_pub2.status_code == 200
    pub2_mod = r_pub2.json()["module"]
    assert pub2_mod["spec_version"] == ver2 + 1
    assert pub2_mod["title"] == "原子更新后手机看板"
    assert pub2_mod["visibility_scope"] == "role_shared"

    # 5. /data 正常返回且支持 warehouse 筛选参数
    r_data = client.get(
        f"/api/workbench/modules/{slug}/data?warehouse=%E4%B8%BB%E4%BB%93",
        headers=hdrs,
    )
    assert r_data.status_code == 200

    # 6. 下架归档
    r_arch = client.post(
        f"/api/workbench/modules/{slug}/archive",
        headers={**hdrs, "If-Match": str(pub2_mod["spec_version"])},
        json={"expected_version": pub2_mod["spec_version"], "reason": "测试下架"},
    )
    assert r_arch.status_code == 200
    assert r_arch.json()["module"]["status"] == "archived"
