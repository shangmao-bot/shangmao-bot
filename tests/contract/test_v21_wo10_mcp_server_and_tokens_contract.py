"""V21-WO-10 契约测试：个人只读 API Token、商贸Bot 只读 MCP 10 大工具、权限硬隔离与即时吊销。"""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import contains_sensitive_sales_keys
from shangmao.auth.api_tokens import lookup_api_token
from shangmao.auth.rate_limit import get_login_rate_limiter
from shangmao.auth.service import create_user_account
from shangmao.mcp_server.server import create_shangmao_mcp_server
from shangmao.mcp_server.tools import ShangmaoMcpToolset
from shangmao.updater.trust import generate_ed25519_keypair
from tests.contract.test_v21_wo07_board_pack_hotfix_contract import (
    EXAMPLES_DIR,
    _pack_example_dir_to_bytes,
)

pytestmark = pytest.mark.contract
_CSRF = {"X-SMB-CSRF": "1"}

_EXPECTED_10_TOOLS = {
    "get_company_overview",
    "get_weekly_trend",
    "get_gross_margin_waterfall",
    "get_top_products_and_customers",
    "get_inventory_and_expiry_alerts",
    "get_safety_floor_and_dirty_check",
    "get_today_actions",
    "list_and_query_custom_boards",
    "get_cockpit_links",
    "run_growth_meta_diagnosis",
    "get_working_capital_and_aging",
}


def _seed_wo10_business_data(admin_engine: Engine, tid: str) -> None:
    """灌入最小完整 L1 合成经营数据（双业务员片区 + 含成本销售单 + 库存快照）。"""
    with Session(admin_engine) as s, s.begin():
        s.execute(text("DELETE FROM sys_auth_audit_logs"))
        bid = s.execute(
            text(
                "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                " VALUES (:t, now(), 'wo10', :h) RETURNING batch_id"
            ),
            {"t": tid, "h": f"wo10-{tid}"},
        ).scalar_one()
        cid_a = s.execute(
            text(
                "INSERT INTO std_customers (tenant_id, name, customer_role)"
                " VALUES (:t, '桥东超市', 'terminal') RETURNING customer_id"
            ),
            {"t": tid},
        ).scalar_one()
        cid_b = s.execute(
            text(
                "INSERT INTO std_customers (tenant_id, name, customer_role)"
                " VALUES (:t, '桥西便利', 'terminal') RETURNING customer_id"
            ),
            {"t": tid},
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
                "'2026-01-01', 'erp_master', (SELECT batch_id FROM _b LIMIT 1)),        (:t, "
                ":cb, '李四', '2026-01-01', 'erp_master', (SELECT batch_id FROM _b LIMIT 1))"
            ),
            {"t": tid, "ca": cid_a, "cb": cid_b},
        )
        pid = s.execute(
            text(
                "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                " VALUES (:t, 'SKU-01', '冰红茶500ml', '饮料') RETURNING product_id"
            ),
            {"t": tid},
        ).scalar_one()
        wh_id = s.execute(
            text(
                "INSERT INTO std_warehouses (tenant_id, name, warehouse_type)"
                " VALUES (:t, '主仓', 'main') RETURNING warehouse_id"
            ),
            {"t": tid},
        ).scalar_one()
        oid1 = s.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                "  delivery_store_id, route_name, batch_id)"
                " VALUES (:t, 'SO-M1', '2026-06-10', now(), :ca, :ca, '东线', :b)"
                " RETURNING order_id"
            ),
            {"t": tid, "ca": cid_a, "b": bid},
        ).scalar_one()
        oid2 = s.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                "  delivery_store_id, route_name, batch_id)"
                " VALUES (:t, 'SO-M2', '2026-06-12', now(), :cb, :cb, '西线', :b)"
                " RETURNING order_id"
            ),
            {"t": tid, "cb": cid_b, "b": bid},
        ).scalar_one()
        oid3 = s.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                "  delivery_store_id, route_name, batch_id)"
                " VALUES (:t, 'SO-M3', '2026-05-10', now(), :ca, :ca, '东线', :b)"
                " RETURNING order_id"
            ),
            {"t": tid, "ca": cid_a, "b": bid},
        ).scalar_one()
        s.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents, is_free_gift)"
                " VALUES"
                " (:t, :o1, :p, '箱', 10, 5000, '箱', 10, 3500, FALSE),"
                " (:t, :o2, :p, '箱', 20, 5000, '箱', 20, 3500, FALSE),"
                " (:t, :o3, :p, '箱', 8, 4800, '箱', 8, 3400, FALSE)"
            ),
            {"t": tid, "o1": oid1, "o2": oid2, "o3": oid3, "p": pid},
        )
        s.execute(
            text(
                "INSERT INTO std_inventory_snapshots"
                " (tenant_id, snapshot_date, warehouse_id, product_id, on_hand,"
                "  available, expiry_date)"
                " VALUES (:t, '2026-06-15', :w, :p, 120, 120, '2026-07-05')"
            ),
            {"t": tid, "w": wh_id, "p": pid},
        )


def _cleanup_wo10_tenant(admin_engine: Engine, tid: str) -> None:
    with Session(admin_engine) as s, s.begin():
        for tbl in (
            "hotfix_pack_revisions",
            "hotfix_installed_packs",
            "hotfix_update_sources",
            "cockpit_module_revisions",
            "cockpit_custom_modules",
            "std_inventory_snapshots",
            "std_sales_order_lines",
            "std_sales_order_actors",
            "std_sales_orders",
            "std_assignments",
            "sync_batches",
            "std_warehouses",
            "std_products",
            "std_customers",
            "sys_auth_audit_logs",
            "sys_qr_login_tokens",
            "sys_api_tokens",
            "sys_sessions",
            "sys_users",
        ):
            s.execute(text(f"DELETE FROM {tbl} WHERE tenant_id = :t"), {"t": tid})


def test_mcp_9_tools_parity_role_isolation_hotfix_board_and_instant_revoke(
    admin_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    get_login_rate_limiter().reset()
    monkeypatch.setenv("SMB_ENVIRONMENT", "local")
    monkeypatch.setenv("SMB_DEMO_MODE", "0")
    tid = f"t_wo10_{uuid4().hex[:6]}"
    priv_b64, pub_b64 = generate_ed25519_keypair()
    key_id = "wo10-test-key"
    monkeypatch.setenv("SMB_EXTRA_TRUSTED_PUBKEY", f"{key_id}:{pub_b64}")

    try:
        _seed_wo10_business_data(admin_engine, tid)
        with Session(admin_engine) as s, s.begin():
            boss_u = create_user_account(
                s,
                tenant_id=tid,
                username="boss10",
                display_name="十号老板",
                role="boss",
                password="BossMcpPass2026!",
            )
            sales_u = create_user_account(
                s,
                tenant_id=tid,
                username="sales10",
                display_name="十号业务员",
                role="sales",
                sales_rep_id="张三",
                password="SalesMcpPass2026!",
            )

        app = create_app()
        boss_c = TestClient(app)
        sales_c = TestClient(app)

        # 1. 老板与业务员分别通过账号登录并自助签发个人只读 API Token
        assert (
            boss_c.post(
                "/api/auth/login",
                headers=_CSRF,
                json={"username": "boss10", "password": "BossMcpPass2026!"},
            ).status_code
            == 200
        )
        assert (
            sales_c.post(
                "/api/auth/login",
                headers=_CSRF,
                json={"username": "sales10", "password": "SalesMcpPass2026!"},
            ).status_code
            == 200
        )

        # 确认 /cockpit 挂载了 ai_workbench.js 且零外链
        ck_html = boss_c.get("/cockpit").text
        assert 'id="btn-ai-workbench"' in ck_html
        assert "/static/cockpit/ai_workbench.js" in ck_html

        r_btok = boss_c.post(
            "/api/auth/api-tokens",
            headers=_CSRF,
            json={"label": "老板WorkBuddy", "ttl_days": 90},
        )
        assert r_btok.status_code == 201, r_btok.text
        btok_body = r_btok.json()
        boss_raw_token = btok_body["token"]
        boss_tok_id = btok_body["token_id"]
        assert boss_raw_token.startswith("smb_pat_")
        assert btok_body["read_only"] is True
        assert btok_body["scopes"] == ["readonly"]
        assert boss_raw_token in btok_body["snippets"]["stdio_json"]
        assert boss_raw_token in btok_body["snippets"]["streamable_http_json"]

        r_stok = sales_c.post(
            "/api/auth/api-tokens",
            headers=_CSRF,
            json={"label": "业务员WorkBuddy", "ttl_days": 30},
        )
        assert r_stok.status_code == 201, r_stok.text
        sales_raw_token = r_stok.json()["token"]
        sales_tok_id = r_stok.json()["token_id"]

        # 验证数据库 sys_api_tokens 只存 SHA-256 哈希，不存明文令牌
        with Session(admin_engine) as s:
            stored = s.execute(
                text("SELECT token_hash, scopes FROM sys_api_tokens WHERE tenant_id = :t"),
                {"t": tid},
            ).all()
            assert len(stored) == 2
            for th, sc in stored:
                assert len(str(th)) == 64
                assert boss_raw_token not in str(th)
                assert sales_raw_token not in str(th)
                assert list(sc) == ["readonly"]

        # 业务员不可访问管理员全员密钥审计，不可吊销老板密钥
        assert sales_c.get("/api/admin/api-tokens").status_code == 403
        assert (
            sales_c.post(f"/api/auth/api-tokens/{boss_tok_id}/revoke", headers=_CSRF).status_code
            == 404
        )
        # 只读 API Token 自身禁止调用写接口（403）
        ro_http = TestClient(app)
        assert (
            ro_http.post(
                "/api/auth/api-tokens",
                headers={**_CSRF, "Authorization": f"Bearer {boss_raw_token}"},
                json={"label": "forbidden"},
            ).status_code
            == 403
        )

        # 2. 热安装一个仅限管理/财务/供应链可见的含成本官方看板包（验证 MCP 能查询且业务员硬拦截）
        pack_zip = _pack_example_dir_to_bytes(
            Path(EXAMPLES_DIR) / "expiry-slow-moving-monitor",
            priv_b64=priv_b64,
            key_id=key_id,
        )
        r_inst = boss_c.post(
            "/api/admin/updates/packs/install-local",
            headers=_CSRF,
            json={
                "pack_b64": base64.b64encode(pack_zip).decode("ascii"),
            },
        )
        assert r_inst.status_code == 200, r_inst.text

        # 3. 校验 MCPServer 注册的全部 10 个工具清单与参数安全（严禁含 password/secret/token 参数）
        boss_mcp = create_shangmao_mcp_server(stdio_token=boss_raw_token, enable_http_auth=False)
        listed_tools = asyncio.run(boss_mcp.list_tools())
        tool_names = {t.name for t in listed_tools}
        assert tool_names == _EXPECTED_10_TOOLS
        for t in listed_tools:
            props = (t.input_schema or {}).get("properties") or {}
            for pname in props:
                pl = pname.lower()
                assert not any(
                    bad in pl for bad in ("password", "passwd", "secret", "token")
                ), f"工具 {t.name} 严禁暴露敏感参数 {pname}"

        # 4. 校验老板 Token 通过 MCP 查询与 /api/workbench/* 100% 数值一致
        boss_http_ov = boss_c.get(
            "/api/workbench/overview?period_start=2026-06-01&period_end=2026-07-01"
        )
        assert boss_http_ov.status_code == 200
        http_ov_data = boss_http_ov.json()["data"]

        boss_toolset = ShangmaoMcpToolset(
            lambda: _lookup_viewer_or_raise(boss_raw_token),
        )
        mcp_ov = boss_toolset.get_company_overview(
            period_start="2026-06-01", period_end="2026-07-01"
        )
        assert mcp_ov["viewer"]["read_only"] is True
        assert "NULL ≠ 0" in mcp_ov["caliber_notice"]
        assert mcp_ov["data"] == http_ov_data
        assert mcp_ov["data"]["kpi"]["gross_sales_cents"] == 150000

        # 周度趋势、畅滞销与门店排行一致性
        boss_http_wk = boss_c.get(
            "/api/workbench/weekly?period_start=2026-06-01&period_end=2026-07-01"
        ).json()
        mcp_wk = boss_toolset.get_weekly_trend(
            period_start="2026-06-01", period_end="2026-07-01"
        )
        assert mcp_wk["data"] == boss_http_wk["data"]

        mcp_top = boss_toolset.get_top_products_and_customers(
            period_start="2026-06-01", period_end="2026-07-01"
        )
        boss_http_prod = boss_c.get(
            "/api/workbench/products?period_start=2026-06-01&period_end=2026-07-01"
        ).json()
        assert mcp_top["products"]["data"] == boss_http_prod["data"]

        # 毛利瀑布、库存临期预警、资金安全带、今日要办、直达链接全部跑通
        mcp_wf = boss_toolset.get_gross_margin_waterfall(
            baseline_period="2026-05", current_period="2026-06"
        )
        assert "summary_text" in mcp_wf
        mcp_inv = boss_toolset.get_inventory_and_expiry_alerts(as_of_date="2026-06-15")
        assert mcp_inv["expiry_clearance"] is not None
        mcp_sf = boss_toolset.get_safety_floor_and_dirty_check(as_of_date="2026-06-15")
        assert mcp_sf["safety_floor"]["cannot_be_disabled"] is True
        mcp_todo = boss_toolset.get_today_actions(as_of_date="2026-06-15")
        assert "items" in mcp_todo
        mcp_links = boss_toolset.get_cockpit_links(tab="finance")
        assert mcp_links["links"]["pc_cockpit_url"].endswith("/cockpit#finance")

        # 老板通过 MCP 列出并查询热更新看板包数据
        mcp_boards = boss_toolset.list_and_query_custom_boards()
        assert mcp_boards["mode"] == "list"
        pack_slugs = [
            b["slug"]
            for b in mcp_boards["boards"]
            if b.get("source_pack_id") == "expiry-slow-moving-monitor"
        ]
        assert len(pack_slugs) == 1
        hotfix_slug = pack_slugs[0]
        mcp_board_data = boss_toolset.list_and_query_custom_boards(
            slug=hotfix_slug,
            period_start="2026-06-01",
            period_end="2026-07-01",
        )
        assert mcp_board_data["mode"] == "query"
        assert mcp_board_data["board_data"]["module"]["slug"] == hotfix_slug

        # 5. 业务员 Token 严格 RLS 隔离 + 毛利/安全带/含成本热更新看板全硬拦截
        sales_toolset = ShangmaoMcpToolset(
            lambda: _lookup_viewer_or_raise(sales_raw_token),
        )
        sales_ov = sales_toolset.get_company_overview(
            period_start="2026-06-01", period_end="2026-07-01"
        )
        # 张三只负责 桥东超市（50000 分），看不到 李四 的 桥西便利（100000 分）
        assert sales_ov["data"]["kpi"]["gross_sales_cents"] == 50000
        assert contains_sensitive_sales_keys(sales_ov) == []

        sales_top = sales_toolset.get_top_products_and_customers(
            period_start="2026-06-01", period_end="2026-07-01"
        )
        assert contains_sensitive_sales_keys(sales_top) == []
        assert "桥西便利" not in json.dumps(sales_top, ensure_ascii=False)

        sales_inv = sales_toolset.get_inventory_and_expiry_alerts(as_of_date="2026-06-15")
        assert contains_sensitive_sales_keys(sales_inv) == []
        assert sales_inv["expiry_clearance"] is None

        with pytest.raises(PermissionError, match="403"):
            sales_toolset.get_gross_margin_waterfall(
                baseline_period="2026-05", current_period="2026-06"
            )
        with pytest.raises(PermissionError, match="403"):
            sales_toolset.get_safety_floor_and_dirty_check(as_of_date="2026-06-15")
        with pytest.raises(PermissionError, match="403"):
            sales_toolset.get_cockpit_links(tab="finance")

        # 含成本热更新看板包对业务员既不可列出也不可直查
        sales_boards = sales_toolset.list_and_query_custom_boards()
        assert all(b["slug"] != hotfix_slug for b in sales_boards["boards"])
        with pytest.raises(PermissionError, match=r"403|404"):
            sales_toolset.list_and_query_custom_boards(slug=hotfix_slug)

        # 6. Streamable-HTTP MCP 传输层 Bearer Token 鉴权（无头 401 / 错令牌 401 / 有效令牌 200）
        http_mcp = create_shangmao_mcp_server(
            enable_http_auth=True,
            resource_server_url="http://127.0.0.1:8100/mcp",
        )
        mcp_starlette = http_mcp.streamable_http_app(
            streamable_http_path="/mcp",
            stateless_http=True,
            json_response=True,
            host="127.0.0.1",
        )
        rpc_headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        call_payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "get_cockpit_links", "arguments": {}},
        }
        with TestClient(mcp_starlette, base_url="http://127.0.0.1:8100") as mc:
            assert mc.post("/mcp", headers=rpc_headers, json=call_payload).status_code == 401
            assert (
                mc.post(
                    "/mcp",
                    headers={**rpc_headers, "Authorization": "Bearer smb_pat_invalid_token_xxxx"},
                    json=call_payload,
                ).status_code
                == 401
            )
            r_ok = mc.post(
                "/mcp",
                headers={**rpc_headers, "Authorization": f"Bearer {boss_raw_token}"},
                json=call_payload,
            )
            assert r_ok.status_code == 200, r_ok.text
            assert "/cockpit" in r_ok.text

            # 7. 管理员一键吊销业务员密钥 + 吊销老板密钥 -> 下一次调用立即 401 / 失效
            all_adm = boss_c.get("/api/admin/api-tokens")
            assert all_adm.status_code == 200
            assert len(all_adm.json()["tokens"]) == 2

            r_rev_sales = boss_c.post(
                f"/api/admin/api-tokens/{sales_tok_id}/revoke", headers=_CSRF
            )
            assert r_rev_sales.status_code == 200
            assert lookup_api_token(sales_raw_token, touch=False) is None
            with pytest.raises(PermissionError, match="401"):
                sales_toolset.get_cockpit_links()

            r_rev_boss = boss_c.post(
                f"/api/auth/api-tokens/{boss_tok_id}/revoke", headers=_CSRF
            )
            assert r_rev_boss.status_code == 200
            assert (
                mc.post(
                    "/mcp",
                    headers={**rpc_headers, "Authorization": f"Bearer {boss_raw_token}"},
                    json=call_payload,
                ).status_code
                == 401
            )

        # 8. 员工离职停用账号 -> 关联新建只读密钥同步秒级失效
        r_s2 = sales_c.post(
            "/api/auth/api-tokens",
            headers=_CSRF,
            json={"label": "离职前密钥", "ttl_days": 30},
        )
        assert r_s2.status_code == 201
        raw_s2 = r_s2.json()["token"]
        assert lookup_api_token(raw_s2, touch=False) is not None
        r_disable = boss_c.patch(
            f"/api/admin/users/{sales_u.user_pk}",
            headers=_CSRF,
            json={"is_active": False},
        )
        assert r_disable.status_code == 200
        assert lookup_api_token(raw_s2, touch=False) is None
        assert boss_u.user_pk > 0
    finally:
        _cleanup_wo10_tenant(admin_engine, tid)


def _lookup_viewer_or_raise(raw_token: str):
    from shangmao.mcp_server.server import _session_to_viewer

    sess = lookup_api_token(raw_token, touch=True)
    if sess is None:
        raise PermissionError("401: API 令牌无效或已吊销")
    return _session_to_viewer(sess)
