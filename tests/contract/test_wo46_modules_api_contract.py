"""WO-46 接口契约与端到端流程测试：403 安全矩阵、全链路发布回滚、岗位扫雷与原生 0.00 一致。"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import contains_sensitive_keys
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.instance import init_instance

pytestmark = pytest.mark.contract


def _auth(user: str, password: str) -> dict[str, str]:
    tok = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {tok}"}


def _seed_wo46_tenant(seed, tmp_path: Path) -> tuple[str, Path]:
    t = seed.tenant_id
    cfg = tmp_path / "inst_wo46"
    init_instance(cfg)
    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"wo46-{t}",
                data_cutoff_at="2026-10-31T23:59:59+08:00",
                exporter_name="zhoupu-test",
                source_system="zhoupu",
                tables={
                    "customers": [
                        {
                            "external_code": "C1",
                            "name": "城东利民超市",
                            "customer_role": "terminal",
                        },
                        {
                            "external_code": "C2",
                            "name": "城西大发便利",
                            "customer_role": "terminal",
                        },
                    ],
                    "products": [
                        {
                            "sku": "P100",
                            "name": "蒙牛特仑苏纯牛奶",
                            "base_category": "常温奶",
                            "unit_cost": "35.00",
                        },
                        {
                            "sku": "P200",
                            "name": "农夫山泉550ml整箱",
                            "base_category": "水饮",
                            "unit_cost": "18.00",
                        },
                    ],
                    "warehouses": [{"name": "总仓", "warehouse_type": "main"}],
                    "sales_orders": [
                        {
                            "doc_no": "SO-4601",
                            "business_date": "2026-10-08",
                            "customer_name": "城东利民超市",
                            "route_name": "东区线",
                            "业务员": "王开单",
                        },
                        {
                            "doc_no": "SO-4602",
                            "business_date": "2026-10-15",
                            "customer_name": "城西大发便利",
                            "route_name": "西区线",
                            "业务员": "赵开单",
                        },
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "SO-4601",
                            "line_no": "1",
                            "sku": "P100",
                            "trade_qty": "25",
                            "trade_unit": "箱",
                            "trade_unit_price": "50.00",
                            "base_unit": "箱",
                            "base_qty": "25",
                            "unit_cost": "35.00",
                        },
                        {
                            "doc_no": "SO-4602",
                            "line_no": "1",
                            "sku": "P200",
                            "trade_qty": "40",
                            "trade_unit": "箱",
                            "trade_unit_price": "25.00",
                            "base_unit": "箱",
                            "base_qty": "40",
                            "unit_cost": "18.00",
                        },
                    ],
                    "returns": [
                        {
                            "doc_no": "RT-4601",
                            "business_date": "2026-10-15",
                            "customer_name": "城西大发便利",
                            "original_order_doc_no": "SO-4602",
                        }
                    ],
                    "return_lines": [
                        {
                            "doc_no": "RT-4601",
                            "line_no": "1",
                            "sku": "P200",
                            "trade_qty": "2",
                            "trade_unit": "箱",
                            "trade_unit_price": "25.00",
                            "base_unit": "箱",
                            "base_qty": "2",
                        }
                    ],
                    "inventory_snapshots": [
                        {
                            "snapshot_date": "2026-10-31",
                            "warehouse_name": "总仓",
                            "sku": "P100",
                            "on_hand": "10",
                            "allocated": "0",
                            "available": "10",
                        }
                    ],
                },
            ),
        )
        c1_id = s.scalar(
            text(
                "SELECT customer_id FROM std_customers"
                " WHERE tenant_id = :t AND name = '城东利民超市'"
            ),
            {"t": t},
        )
        s.execute(
            text(
                'WITH _ins AS (INSERT INTO sync_batches (tenant_id, data_cutoff_at, '
                "exporter_name, batch_hash) SELECT CAST(:t AS text), now(), 'test-fixture', "
                "'test-assign-' || CAST(:t AS text) WHERE NOT EXISTS (SELECT 1 FROM "
                'sync_batches WHERE tenant_id = CAST(:t AS text)) ON CONFLICT (tenant_id, '
                'batch_hash) DO NOTHING RETURNING batch_id), _b AS (SELECT batch_id FROM _ins '
                'UNION ALL SELECT batch_id FROM sync_batches WHERE tenant_id = CAST(:t AS '
                'text)) INSERT INTO std_assignments (tenant_id, customer_id, rep_user_id, '
                "valid_from, assignment_source, import_batch_id) VALUES (:t, :cid, 'sales-1', "
                "'2026-01-01', 'erp_master', (SELECT batch_id FROM _b LIMIT 1))"
            ),
            {"t": t, "cid": c1_id},
        )
    return t, cfg


def _public_module_spec(title: str = "销售与热销巡检") -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "title": title,
        "subtitle": "零成本敏感字段，可共享给运营与业务员",
        "icon": "activity",
        "menu_group": "custom",
        "pinned": False,
        "sections": [
            {
                "id": "sec_1",
                "title": "核心销售指标",
                "widgets": [
                    {
                        "id": "w_kpi",
                        "widget_type": "kpi_strip",
                        "title": "期间净销与铺货",
                        "dataset_id": "sales.kpi_summary",
                        "params": {},
                        "layout": {"pc_cols": 12, "mobile_priority": 1},
                    },
                    {
                        "id": "w_pareto",
                        "widget_type": "pareto",
                        "title": "热销商品排行",
                        "dataset_id": "products.pareto_abc",
                        "params": {"limit": 10},
                        "layout": {"pc_cols": 6, "mobile_priority": 2},
                    },
                ],
            }
        ],
    }


def test_wo46_security_403_matrix_demo_csrf_cross_site_and_roles(
    seed, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """闭环 WO-46 验收项 1：Demo/跨站/缺 CSRF/sales/ops 发布全部返回 403。"""
    t, cfg = _seed_wo46_tenant(seed, tmp_path)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "wo46-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "wo46-sec-synthetic-32bytes-test-key-")
    monkeypatch.setenv("SMB_DEMO_MODE", "1")

    boss_c = TestClient(create_app(config_dir=cfg, local_identity=(t, "boss-1", "boss")))
    ops_c = TestClient(create_app(config_dir=cfg, local_identity=(t, "ops-1", "ops")))
    sales_c = TestClient(create_app(config_dir=cfg, local_identity=(t, "sales-1", "sales")))

    bh = _auth("boss-1", "wo46-pass")
    oh = _auth("ops-1", "wo46-pass")
    sh = _auth("sales-1", "wo46-pass")
    spec = _public_module_spec()

    # 1. Demo 模式写与预览全 403
    assert (
        boss_c.post(
            "/api/workbench/modules/preview?demo=1",
            headers={"X-SMB-CSRF": "1"},
            json={"spec": spec},
        ).status_code
        == 403
    )
    assert (
        boss_c.post(
            "/api/workbench/modules?demo=1",
            headers={"X-SMB-CSRF": "1"},
            json={"spec": spec},
        ).status_code
        == 403
    )

    # 2. 缺 CSRF 头 -> 403；跨站 Origin / Sec-Fetch-Site -> 403
    assert boss_c.post("/api/workbench/modules", headers=bh, json={"spec": spec}).status_code == 403
    assert (
        boss_c.post(
            "/api/workbench/modules",
            headers={**bh, "X-SMB-CSRF": "1", "Origin": "https://evil.example"},
            json={"spec": spec},
        ).status_code
        == 403
    )
    assert (
        boss_c.post(
            "/api/workbench/modules",
            headers={**bh, "X-SMB-CSRF": "1", "Sec-Fetch-Site": "cross-site"},
            json={"spec": spec},
        ).status_code
        == 403
    )

    # 3. sales 全部写/目录/预览接口 -> 403
    assert sales_c.get("/api/workbench/modules/catalog", headers=sh).status_code == 403
    assert (
        sales_c.post(
            "/api/workbench/modules/preview",
            headers={**sh, "X-SMB-CSRF": "1"},
            json={"spec": spec},
        ).status_code
        == 403
    )
    assert (
        sales_c.post(
            "/api/workbench/modules",
            headers={**sh, "X-SMB-CSRF": "1"},
            json={"spec": spec},
        ).status_code
        == 403
    )

    # 4. ops 可建私有草稿，严禁发布/下架/回滚/排序（全 403），草稿对 sales 返回 404
    r_ops = ops_c.post(
        "/api/workbench/modules",
        headers={**oh, "X-SMB-CSRF": "1"},
        json={"spec": spec},
    )
    assert r_ops.status_code == 200
    assert r_ops.headers.get("cache-control") == "no-store"
    ops_slug = r_ops.json()["module"]["slug"]

    assert (
        ops_c.post(
            f"/api/workbench/modules/{ops_slug}/publish",
            headers={**oh, "X-SMB-CSRF": "1", "If-Match": "1"},
            json={"visibility_scope": "role_shared", "allowed_roles": ["ops"]},
        ).status_code
        == 403
    )
    assert (
        ops_c.post(
            f"/api/workbench/modules/{ops_slug}/archive",
            headers={**oh, "X-SMB-CSRF": "1", "If-Match": "1"},
            json={"reason": "ops试下架"},
        ).status_code
        == 403
    )
    assert (
        ops_c.post(
            "/api/workbench/modules/reorder",
            headers={**oh, "X-SMB-CSRF": "1"},
            json={"items": [{"slug": ops_slug, "sort_order": 1, "pinned": False}]},
        ).status_code
        == 403
    )
    assert sales_c.get(f"/api/workbench/modules/{ops_slug}", headers=sh).status_code == 404
    assert sales_c.get(f"/api/workbench/modules/{ops_slug}/data", headers=sh).status_code == 404


def test_wo46_end_to_end_publish_role_parity_archive_rollback_and_bootstrap(
    seed, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """闭环 WO-46 验收项 2 & 3：全链路增预发→多岗位扫雷+0.00一致→下架回滚重发→bootstrap 兼容。"""
    t, cfg = _seed_wo46_tenant(seed, tmp_path)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "wo46-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "wo46-sec-synthetic-32bytes-test-key-")

    boss_c = TestClient(create_app(config_dir=cfg, local_identity=(t, "boss-1", "boss")))
    ops_c = TestClient(create_app(config_dir=cfg, local_identity=(t, "ops-1", "ops")))
    sales_c = TestClient(create_app(config_dir=cfg, local_identity=(t, "sales-1", "sales")))

    bh = {**_auth("boss-1", "wo46-pass"), "X-SMB-CSRF": "1"}
    oh = {**_auth("ops-1", "wo46-pass"), "X-SMB-CSRF": "1"}
    sh = {**_auth("sales-1", "wo46-pass"), "X-SMB-CSRF": "1"}

    # 1. 无模块时 bootstrap：各岗位原生 tabs 不变，custom_modules 为 []，sales 200 不报 500
    # （WO-58「商圈洞察」仅管理岗可见：boss 11 -> 12，ops 9 -> 10，sales 保持 6）
    for c, h, exp_tabs, exp_create in (
        (boss_c, bh, 12, True),
        (ops_c, oh, 10, True),
        (sales_c, sh, 6, False),
    ):
        boot = c.get("/api/workbench/bootstrap", headers=h)
        assert boot.status_code == 200
        bj = boot.json()
        assert len(bj["tabs"]) == exp_tabs
        assert bj["custom_modules"] == []
        assert bj["module_caps"]["can_create"] is exp_create

    # 2. 预览零写库
    spec1 = _public_module_spec("全员销售巡检")
    pv = boss_c.post(
        "/api/workbench/modules/preview",
        headers=bh,
        json={
            "spec": spec1,
            "visibility_scope": "role_shared",
            "allowed_roles": ["boss", "ops", "sales"],
        },
    )
    assert pv.status_code == 200
    assert pv.headers.get("cache-control") == "no-store"
    assert "sales" in pv.json()["compiled_effective_roles"]
    assert boss_c.get("/api/workbench/modules", headers=bh).json()["modules"] == []

    # 3. 老板建草稿 -> 发布给 boss + ops + sales（钉主栏）
    cr = boss_c.post("/api/workbench/modules", headers=bh, json={"spec": spec1})
    assert cr.status_code == 200
    slug = cr.json()["module"]["slug"]
    assert cr.json()["module"]["spec_version"] == 1

    # 乐观锁冲突 -> 409；非法 If-Match（含 0 / 非数字 / latin-1 原始字节 0xb2）-> 400（绝不 500）
    from fastapi import HTTPException as FastAPIHTTPException
    from starlette.requests import Request as StarletteRequest

    from shangmao.modules.routes import _resolve_expected_version

    fake_req = StarletteRequest(
        {"type": "http", "headers": [(b"if-match", b"\xb2")], "method": "POST", "path": "/"}
    )
    with pytest.raises(FastAPIHTTPException) as bad_ei:
        _resolve_expected_version(fake_req, None)
    assert bad_ei.value.status_code == 400

    bad_hdr = boss_c.post(
        f"/api/workbench/modules/{slug}/publish",
        headers={**bh, "If-Match": "0"},
        json={"visibility_scope": "role_shared", "allowed_roles": ["boss", "ops", "sales"]},
    )
    assert bad_hdr.status_code == 400

    bad_pub = boss_c.post(
        f"/api/workbench/modules/{slug}/publish",
        headers={**bh, "If-Match": "99"},
        json={"visibility_scope": "role_shared", "allowed_roles": ["boss", "ops", "sales"]},
    )
    assert bad_pub.status_code == 409

    pub = boss_c.post(
        f"/api/workbench/modules/{slug}/publish",
        headers={**bh, "If-Match": "1"},
        json={
            "visibility_scope": "role_shared",
            "allowed_roles": ["boss", "ops", "sales"],
            "pinned": True,
        },
    )
    assert pub.status_code == 200
    assert pub.json()["module"]["spec_version"] == 2
    assert pub.json()["module"]["pinned"] is True

    # 4. sales 与 ops 读取 bootstrap 与 /data：零敏感键泄漏 + 与原生 overview/products 0.00 一致
    for role, client, hdr, exp_tabs in (
        ("ops", ops_c, oh, 10),
        ("sales", sales_c, sh, 6),
        ("boss", boss_c, bh, 12),
    ):
        b_resp = client.get("/api/workbench/bootstrap", headers=hdr)
        assert b_resp.status_code == 200
        assert len(b_resp.json()["tabs"]) == exp_tabs
        assert any(m["slug"] == slug for m in b_resp.json()["custom_modules"])

        d_resp = client.get(f"/api/workbench/modules/{slug}/data", headers=hdr)
        assert d_resp.status_code == 200
        assert d_resp.headers.get("cache-control") == "no-store"
        dj = d_resp.json()
        assert contains_sensitive_keys(dj, role) == [], f"{role} 响应泄漏敏感键"

        ov_native = client.get("/api/workbench/overview", headers=hdr).json()
        kpi_widget = next(w for w in dj["widgets"] if w["widget_id"] == "w_kpi")
        ns_item = next(
            it for it in kpi_widget["payload"]["items"] if it["key"] == "net_sales_cents"
        )
        assert ns_item["value"] == ov_native["data"]["kpi"]["net_sales_cents"]
        if role == "sales":
            assert kpi_widget["scope_note"] == "按本人辖区客户计算"
            assert "quarantine_pending_rows" not in kpi_widget["disclosure"]
            # sales 获取详情时 revisions 返回空数组（不触发 500）
            detail_s = client.get(f"/api/workbench/modules/{slug}", headers=hdr)
            assert detail_s.status_code == 200
            assert detail_s.json()["revisions"] == []

    # 5. 更新标题 -> 下架 -> 回滚到 v1 -> 重新发布 -> 排序
    spec2 = _public_module_spec("新版销售巡检")
    upd = boss_c.put(
        f"/api/workbench/modules/{slug}",
        headers={**bh, "If-Match": "2"},
        json={"spec": spec2},
    )
    assert upd.status_code == 200
    assert upd.json()["module"]["spec_version"] == 3

    arch = boss_c.post(
        f"/api/workbench/modules/{slug}/archive",
        headers={**bh, "If-Match": "3"},
        json={"reason": "阶段下架"},
    )
    assert arch.status_code == 200
    assert arch.json()["module"]["status"] == "archived"
    # 下架后 sales 不可见（404）
    assert sales_c.get(f"/api/workbench/modules/{slug}/data", headers=sh).status_code == 404

    rb = boss_c.post(
        f"/api/workbench/modules/{slug}/rollback",
        headers={**bh, "If-Match": "4"},
        json={"target_version": 1, "reason": "恢复第一版"},
    )
    assert rb.status_code == 200
    assert rb.json()["module"]["spec_version"] == 5
    assert rb.json()["module"]["title"] == "全员销售巡检"
    assert rb.json()["module"]["status"] == "draft"

    repub = boss_c.post(
        f"/api/workbench/modules/{slug}/publish",
        headers={**bh, "If-Match": "5"},
        json={"visibility_scope": "role_shared", "allowed_roles": ["boss", "ops"], "pinned": True},
    )
    assert repub.status_code == 200
    assert repub.json()["module"]["spec_version"] == 6

    reord = boss_c.post(
        "/api/workbench/modules/reorder",
        headers=bh,
        json={"items": [{"slug": slug, "sort_order": 5, "pinned": True}]},
    )
    assert reord.status_code == 200
    assert reord.json()["modules"][0]["sort_order"] == 5
