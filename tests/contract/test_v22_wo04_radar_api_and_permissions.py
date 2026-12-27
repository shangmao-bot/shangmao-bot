"""V22-WO-04 契约测试：售点雷达页零外链/CSP/AGPL 页脚、5 岗权限矩阵、屏蔽与转入 /v2 闭环。"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.app import create_app

pytestmark = pytest.mark.contract


def _seed_radar_tenant(admin_engine, tenant_id: str) -> dict[str, int]:
    as_of = date(2026, 11, 30)
    with Session(admin_engine) as s, s.begin():
        bid = int(
            s.execute(
                text(
                    "INSERT INTO sync_batches"
                    " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                    " VALUES (:tid, :cut, 'synth_radar', :bh) RETURNING batch_id"
                ),
                {
                    "tid": tenant_id,
                    "cut": datetime(2026, 11, 30, 18, 0, tzinfo=timezone.utc),
                    "bh": f"radar-{tenant_id}",
                },
            ).scalar_one()
        )
        c1 = int(
            s.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:tid, :n, 'terminal') RETURNING customer_id"
                ),
                {"tid": tenant_id, "n": f"雷达老店甲_{tenant_id}"},
            ).scalar_one()
        )
        c2 = int(
            s.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:tid, :n, 'terminal') RETURNING customer_id"
                ),
                {"tid": tenant_id, "n": f"雷达老店乙_{tenant_id}"},
            ).scalar_one()
        )
        s.execute(
            text(
                'WITH _ins AS (INSERT INTO sync_batches (tenant_id, data_cutoff_at, '
                "exporter_name, batch_hash) SELECT CAST(:tid AS text), now(), 'test-fixture', "
                "'test-assign-' || CAST(:tid AS text) WHERE NOT EXISTS (SELECT 1 FROM "
                'sync_batches WHERE tenant_id = CAST(:tid AS text)) ON CONFLICT (tenant_id, '
                'batch_hash) DO NOTHING RETURNING batch_id), _b AS (SELECT batch_id FROM _ins '
                'UNION ALL SELECT batch_id FROM sync_batches WHERE tenant_id = CAST(:tid AS '
                'text)) INSERT INTO std_assignments (tenant_id, customer_id, rep_user_id, '
                "valid_from, assignment_source, import_batch_id) VALUES (:tid, :c1, 'rep-1', "
                "DATE '2026-01-01', 'erp_master', (SELECT batch_id FROM _b LIMIT 1)),        "
                "(:tid, :c2, 'rep-2', DATE '2026-01-01', 'erp_master', (SELECT batch_id FROM _b"
                ' LIMIT 1))'
            ),
            {"tid": tenant_id, "c1": c1, "c2": c2},
        )
        p1 = int(
            s.execute(
                text(
                    "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                    " VALUES (:tid, :sku, '无糖茶500ml', 'rtd_beverage') RETURNING product_id"
                ),
                {"tid": tenant_id, "sku": f"RAD-P1-{tenant_id}"},
            ).scalar_one()
        )
        for cid, prefix in ((c1, "R1"), (c2, "R2")):
            for idx, offset in enumerate((65, 55, 45, 35, 25), start=1):
                bd = as_of - timedelta(days=offset)
                oid = int(
                    s.execute(
                        text(
                            "INSERT INTO std_sales_orders"
                            " (tenant_id, doc_no, business_date, posted_at,"
                            "  billing_customer_id, delivery_store_id, batch_id)"
                            " VALUES (:tid, :doc, :bd, :pa, :cid, :cid, :bid) RETURNING order_id"
                        ),
                        {
                            "tid": tenant_id,
                            "doc": f"{prefix}-{idx}-{tenant_id}",
                            "bd": bd,
                            "pa": datetime(bd.year, bd.month, bd.day, 9, 0, tzinfo=timezone.utc),
                            "cid": cid,
                            "bid": bid,
                        },
                    ).scalar_one()
                )
                s.execute(
                    text(
                        "INSERT INTO std_sales_order_lines"
                        " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                        "  trade_unit_price_cents, base_unit, base_qty)"
                        " VALUES (:tid, :oid, :pid, '箱', 2, 4800, '瓶', 24)"
                    ),
                    {"tid": tenant_id, "oid": oid, "pid": p1},
                )
    return {"c1": c1, "c2": c2, "p1": p1}


def test_radar_html_zero_cdn_csp_and_5_role_permission_matrix(
    admin_engine, seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "StrongTestPass!2026")
    monkeypatch.setenv("SMB_LINK_SECRET", "a_very_strong_test_link_secret_32_bytes_long!")
    tid = f"t-v22-wo04-{seed.tenant_id}"
    ids = _seed_radar_tenant(admin_engine, tid)
    boss_auth = ("boss-1", "StrongTestPass!2026")
    sales_auth = ("rep-1", "StrongTestPass!2026")
    csrf = {"X-SMB-CSRF": "1", "Origin": "http://testserver"}

    # 1. 老板端：零外链 HTML、刷新清单、离线深查、屏蔽与转入 /v2 闭环全通
    boss_app = create_app(local_identity=(tid, "boss-1", "boss"))
    boss_cli = TestClient(boss_app)

    html_resp = boss_cli.get("/radar")
    assert html_resp.status_code == 200
    assert "http://" not in html_resp.text and "https://cdn" not in html_resp.text
    assert "MITNC-1.0" in html_resp.text
    assert "/static/radar/radar.js" in html_resp.text
    assert "script-src 'self'" in html_resp.headers.get("content-security-policy", "")

    ref = boss_cli.post(
        "/api/workbench/radar/refresh",
        auth=boss_auth,
        headers=csrf,
        json={"as_of_date": "2026-11-30"},
    )
    assert ref.status_code == 200
    assert ref.json()["run_mode"] == "local_fallback"

    boss_sum = boss_cli.get("/api/workbench/radar/summary", auth=boss_auth)
    assert boss_sum.status_code == 200
    assert boss_sum.json()["capabilities"]["can_manage_radar"] is True
    assert boss_sum.json()["capabilities"]["can_dismiss"] is True

    boss_churn = boss_cli.get("/api/workbench/radar/lists/churn_alert", auth=boss_auth)
    assert boss_churn.status_code == 200
    assert len(boss_churn.json()["items"]) == 2

    # 离线状态调断单归因与资金止血返回明确降级说明且不报错
    d_churn = boss_cli.post(
        "/api/workbench/radar/diagnose/churn",
        auth=boss_auth,
        headers=csrf,
        json={"customer_id": ids["c1"], "as_of_date": "2026-11-30"},
    )
    assert d_churn.status_code == 200
    assert d_churn.json()["mode"] == "local_offline"
    assert len(d_churn.json()["local_signed_links"]) == 1

    d_bleed = boss_cli.post(
        "/api/workbench/radar/diagnose/bleed-stop",
        auth=boss_auth,
        headers=csrf,
        json={"as_of_date": "2026-11-30"},
    )
    assert d_bleed.status_code == 200

    # 一键转入 /v2 行动闭环
    adopt = boss_cli.post(
        "/api/workbench/radar/adopt-to-v2",
        auth=boss_auth,
        headers=csrf,
        json={
            "kind": "churn",
            "title": "回访停购老店甲",
            "detail": "按四账排查停购原因并核对最近订单",
            "customer_id": ids["c1"],
        },
    )
    assert adopt.status_code == 200
    assert adopt.json()["ok"] is True
    assert adopt.json()["action_id"] > 0

    # 2. 业务员端（rep-1）：零按钮能力、全管理接口 403、仅能看自己片区门店（看不到 c2）
    sales_app = create_app(local_identity=(tid, "rep-1", "sales"))
    sales_cli = TestClient(sales_app)

    s_sum = sales_cli.get("/api/workbench/radar/summary", auth=sales_auth)
    assert s_sum.status_code == 200
    caps = s_sum.json()["capabilities"]
    assert caps["can_manage_radar"] is False
    assert caps["can_dismiss"] is False
    assert caps["can_diagnose_churn"] is False
    assert caps["can_diagnose_bleed_stop"] is False
    assert caps["can_adopt_to_v2"] is False

    s_churn = sales_cli.get("/api/workbench/radar/lists/churn_alert", auth=sales_auth)
    assert s_churn.status_code == 200
    assert [it["customer_id"] for it in s_churn.json()["items"]] == [ids["c1"]]

    # 业务员尝试调用任意管理/诊断/屏蔽/转闭环接口一律 403
    for path, body in (
        ("/api/workbench/radar/refresh", {}),
        (
            "/api/workbench/radar/dismiss",
            {
                "list_type": "churn_alert",
                "entity_key": f"customer:{ids['c1']}",
                "reason_code": "not_target",
            },
        ),
        ("/api/workbench/radar/diagnose/churn", {"customer_id": ids["c1"]}),
        ("/api/workbench/radar/diagnose/bleed-stop", {}),
        (
            "/api/workbench/radar/adopt-to-v2",
            {"kind": "churn", "title": "越权", "detail": "越权测试", "customer_id": ids["c1"]},
        ),
    ):
        resp = sales_cli.post(path, auth=sales_auth, headers=csrf, json=body)
        assert resp.status_code == 403, f"sales 调用 {path} 应返回 403，实际 {resp.status_code}"

    # 3. 老板屏蔽 c1 后，老板列表仅剩 c2
    dis = boss_cli.post(
        "/api/workbench/radar/dismiss",
        auth=boss_auth,
        headers=csrf,
        json={
            "list_type": "churn_alert",
            "entity_key": f"customer:{ids['c1']}",
            "reason_code": "store_closed",
        },
    )
    assert dis.status_code == 200
    after_dis = boss_cli.get("/api/workbench/radar/lists/churn_alert", auth=boss_auth)
    assert [it["customer_id"] for it in after_dis.json()["items"]] == [ids["c2"]]
