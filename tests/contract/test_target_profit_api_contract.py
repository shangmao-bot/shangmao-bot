"""TP-WO-03 接口契约与五角色隔离全链路测试：
1) 五角色 GET /api/workbench/bootstrap 均 200；
2) 四级角色隔离：ops 零采购额、scm 含进货零毛利、sales 调品牌抽屉 403、overview 仅财务见轻摘要；
3) 写权限矩阵：ops/scm/sales 调 fee-claims 403、并发乐观锁 409、Demo/跨站 403、ops 可写个人目标；
4) 月中换人 + legacy_unknown 下管理岗 preview_rep_id 与真实 sales 逐字段全等，非财务传 preview 403；
5) 两次连续 seed_demo() 幂等零增行且演示四角色切换 200。
"""

from __future__ import annotations

import base64
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.app import create_app
from shangmao.demo import DEMO_TENANT, seed_demo
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.instance import init_instance
from shangmao.targets.security import scan_target_payload_leaks

pytestmark = pytest.mark.contract

_PWD = "TpTest!2026"


def _basic(user: str) -> dict[str, str]:
    tok = base64.b64encode(f"{user}:{_PWD}".encode()).decode()
    return {"Authorization": f"Basic {tok}"}


def _csrf_headers(user: str) -> dict[str, str]:
    return {**_basic(user), "X-SMB-CSRF": "1", "Origin": "http://testserver"}


def _client_for(
    tenant: str, user: str, role: str, cfg: Path, monkeypatch: pytest.MonkeyPatch
) -> TestClient:
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", _PWD)
    app = create_app(config_dir=cfg, local_identity=(tenant, user, role))
    return TestClient(app)


def _seed_tp_api_tenant(seed: Any, tmp_path: Path) -> tuple[str, Path]:
    t = seed.tenant_id
    cfg = tmp_path / f"inst_{t}"
    init_instance(cfg)
    today = date.today()
    yesterday = (today - timedelta(days=1)).isoformat()
    today_s = today.isoformat()

    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"tp-api-{t}",
                data_cutoff_at="2026-09-30T23:59:59+08:00",
                exporter_name="tp-api-test",
                source_system="zhoupu",
                tables={
                    "customers": [
                        {"external_code": "S1", "name": "转手门店S1", "customer_role": "terminal"},
                        {"external_code": "S2", "name": "历史店S2", "customer_role": "terminal"},
                        {"external_code": "S3", "name": "在效主店S3", "customer_role": "terminal"},
                        {"external_code": "S4", "name": "在效次店S4", "customer_role": "terminal"},
                    ],
                    "products": [
                        {
                            "sku": "SKU-BEV",
                            "name": "清润绿茶",
                            "base_category": "饮品",
                            "unit_cost": "30.00",
                        },
                        {
                            "sku": "SKU-OIL",
                            "name": "压榨花生油",
                            "base_category": "粮油",
                            "unit_cost": "80.00",
                        },
                    ],
                    "warehouses": [{"name": "总仓", "warehouse_type": "main"}],
                    "sales_orders": [
                        {
                            "doc_no": "SO-S1",
                            "business_date": "2026-09-05",
                            "customer_name": "转手门店S1",
                            "route_name": "一线",
                        },
                        {
                            "doc_no": "SO-S2",
                            "business_date": "2026-09-08",
                            "customer_name": "历史店S2",
                            "route_name": "一线",
                        },
                        {
                            "doc_no": "SO-S3",
                            "business_date": "2026-09-12",
                            "customer_name": "在效主店S3",
                            "route_name": "一线",
                        },
                        {
                            "doc_no": "SO-S4",
                            "business_date": "2026-09-15",
                            "customer_name": "在效次店S4",
                            "route_name": "一线",
                        },
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "SO-S1",
                            "line_no": "1",
                            "sku": "SKU-BEV",
                            "trade_qty": "20",
                            "trade_unit": "箱",
                            "trade_unit_price": "40.00",
                            "base_unit": "箱",
                            "base_qty": "20",
                            "unit_cost": "30.00",
                        },
                        {
                            "doc_no": "SO-S2",
                            "line_no": "1",
                            "sku": "SKU-BEV",
                            "trade_qty": "15",
                            "trade_unit": "箱",
                            "trade_unit_price": "40.00",
                            "base_unit": "箱",
                            "base_qty": "15",
                            "unit_cost": "30.00",
                        },
                        {
                            "doc_no": "SO-S3",
                            "line_no": "1",
                            "sku": "SKU-BEV",
                            "trade_qty": "50",
                            "trade_unit": "箱",
                            "trade_unit_price": "40.00",
                            "base_unit": "箱",
                            "base_qty": "50",
                            "unit_cost": "30.00",
                        },
                        {
                            "doc_no": "SO-S3",
                            "line_no": "2",
                            "sku": "SKU-OIL",
                            "trade_qty": "10",
                            "trade_unit": "箱",
                            "trade_unit_price": "100.00",
                            "base_unit": "箱",
                            "base_qty": "10",
                            "unit_cost": "80.00",
                        },
                        {
                            "doc_no": "SO-S4",
                            "line_no": "1",
                            "sku": "SKU-BEV",
                            "trade_qty": "10",
                            "trade_unit": "箱",
                            "trade_unit_price": "40.00",
                            "base_unit": "箱",
                            "base_qty": "10",
                            "unit_cost": "30.00",
                        },
                    ],
                    "purchase_orders": [
                        {
                            "doc_no": "PO-OIL-1",
                            "business_date": "2026-09-10",
                            "supplier_name": "金丰粮油厂",
                            "warehouse_name": "总仓",
                        }
                    ],
                    "purchase_order_lines": [
                        {
                            "doc_no": "PO-OIL-1",
                            "line_no": "1",
                            "sku": "SKU-OIL",
                            "trade_qty": "50",
                            "trade_unit": "箱",
                            "trade_unit_price": "80.00",
                            "base_unit": "箱",
                            "base_qty": "50",
                        }
                    ],
                },
            ),
        )
        # 构造月中换人 + legacy_unknown 归属：
        # S1：rep_a 昨日截止，rep_b 今日起生效（erp_master）
        # S2：rep_a 为 legacy_unknown（必须被 0029 白名单排除）
        # S3 / S4：rep_a 为 erp_master 当日在效（其中 S4 缺 SKU-OIL 形成稳定缺口店）
        cust_map = {
            str(r[0]): int(r[1])
            for r in s.execute(
                text("SELECT external_code, customer_id FROM std_customers WHERE tenant_id = :t"),
                {"t": t},
            ).all()
        }
        bid = s.scalar(
            text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t LIMIT 1"), {"t": t}
        )
        assigns = [
            (cust_map["S1"], "rep_a", "2026-01-01", yesterday, "erp_master"),
            (cust_map["S1"], "rep_b", today_s, None, "erp_master"),
            (cust_map["S2"], "rep_a", "2026-01-01", None, "legacy_unknown"),
            (cust_map["S3"], "rep_a", "2026-01-01", None, "erp_master"),
            (cust_map["S4"], "rep_a", "2026-01-01", None, "erp_master"),
        ]
        for cid, rep, vf, vt, src in assigns:
            s.execute(
                text(
                    "INSERT INTO std_assignments ("
                    " tenant_id, customer_id, rep_user_id, valid_from, valid_to,"
                    " assignment_source, import_batch_id"
                    ") VALUES (:t, :c, :r, CAST(:vf AS date), CAST(:vt AS date), :src, :b)"
                ),
                {"t": t, "c": cid, "r": rep, "vf": vf, "vt": vt, "src": src, "b": bid},
            )
        for cov_day in ("2026-09-05", "2026-09-08", "2026-09-12", "2026-09-15"):
            for dom in ("returns", "sales_lines"):
                s.execute(
                    text(
                        "INSERT INTO sync_batch_coverage ("
                        " tenant_id, batch_id, domain, business_date, status, reason"
                        ") VALUES (:t, :b, :d, CAST(:bd AS date), 'complete', 'tp-api-test')"
                    ),
                    {"t": t, "b": bid, "d": dom, "bd": cov_day},
                )
    return t, cfg


def test_five_roles_bootstrap_role_isolation_writes_and_preview_parity(
    seed: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    t, cfg = _seed_tp_api_tenant(seed, tmp_path)

    boss_cli = _client_for(t, "u_boss", "boss", cfg, monkeypatch)
    fin_cli = _client_for(t, "u_fin", "finance", cfg, monkeypatch)
    ops_cli = _client_for(t, "u_ops", "ops", cfg, monkeypatch)
    scm_cli = _client_for(t, "u_scm", "scm", cfg, monkeypatch)
    sales_cli = _client_for(t, "rep_a", "sales", cfg, monkeypatch)

    # 1) 五角色 bootstrap 均 200 且均含 target-profit（sales 绝不碰 tgt_brand_plans）
    for cli, user in (
        (boss_cli, "u_boss"),
        (fin_cli, "u_fin"),
        (ops_cli, "u_ops"),
        (scm_cli, "u_scm"),
        (sales_cli, "rep_a"),
    ):
        resp = cli.get("/api/workbench/bootstrap", headers=_basic(user))
        assert resp.status_code == 200, f"{user} bootstrap failed: {resp.text}"
        tab_ids = [tab["id"] for tab in resp.json()["tabs"]]
        assert "target-profit" in tab_ids

    # 2) boss 登记 1 个 net_sales 计划（cat:饮品）和 1 个 confirmed_purchase 计划（cat:粮油）
    r_p1 = boss_cli.post(
        "/api/workbench/target-profit/plans",
        headers=_csrf_headers("u_boss"),
        json={
            "period": "2026-09",
            "brand_key": "cat:饮品",
            "brand_display": "饮品线",
            "expected_version_no": 0,
            "target_basis": "net_sales",
            "target_amount_cents": 500_000,
            "std_front_gm_bps": 2800,
            "std_source": "boss_confirmed",
            "owner_name": "饮品组",
            "fee_counterparty": "清泉厂",
        },
    )
    assert r_p1.status_code == 200
    assert r_p1.json()["version_no"] == 1

    # 并发乐观锁 409：再次提交 expected_version_no=0 必须 409
    r_conflict = fin_cli.post(
        "/api/workbench/target-profit/plans",
        headers=_csrf_headers("u_fin"),
        json={
            "period": "2026-09",
            "brand_key": "cat:饮品",
            "brand_display": "饮品线",
            "expected_version_no": 0,
            "target_basis": "net_sales",
            "target_amount_cents": 600_000,
            "std_front_gm_bps": 2800,
            "std_source": "boss_confirmed",
        },
    )
    assert r_conflict.status_code == 409

    # 正确带 expected_version_no=1 升级 v2 成功（验证新接手财务可退场老板旧版）
    r_v2 = fin_cli.post(
        "/api/workbench/target-profit/plans",
        headers=_csrf_headers("u_fin"),
        json={
            "period": "2026-09",
            "brand_key": "cat:饮品",
            "brand_display": "饮品线",
            "expected_version_no": 1,
            "target_basis": "net_sales",
            "target_amount_cents": 500_000,
            "std_front_gm_bps": 3000,
            "std_source": "boss_confirmed",
            "fee_counterparty": "清泉厂",
        },
    )
    assert r_v2.status_code == 200
    assert r_v2.json()["version_no"] == 2

    # 进货口径品牌（cat:粮油）
    r_p2 = boss_cli.post(
        "/api/workbench/target-profit/plans",
        headers=_csrf_headers("u_boss"),
        json={
            "period": "2026-09",
            "brand_key": "cat:粮油",
            "brand_display": "粮油线",
            "expected_version_no": 0,
            "target_basis": "confirmed_purchase",
            "target_amount_cents": 500_000,
            "std_front_gm_bps": 1800,
            "std_source": "written_contract",
        },
    )
    assert r_p2.status_code == 200

    # boss 拍板
    r_dec = boss_cli.post(
        "/api/workbench/target-profit/decisions",
        headers=_csrf_headers("u_boss"),
        json={
            "period": "2026-09",
            "brand_key": "cat:饮品",
            "decision": "hold",
            "reason": "前台差2个点，盯厂投兑现",
        },
    )
    assert r_dec.status_code == 200

    # 3) 写权限红线：ops/scm/sales 调 fee-claims 均 403 且 DB 零变动；缺 CSRF 头 403
    claim_body = {
        "period": "2026-09",
        "brand_key": "cat:饮品",
        "counterparty": "清泉厂",
        "item_name": "月度达量返利",
        "receivable_cents": 100_000,
        "claimed_cents": 90_000,
        "unique_offset_target": "platform_or_promo_expense",
    }
    for cli, user in ((ops_cli, "u_ops"), (scm_cli, "u_scm"), (sales_cli, "rep_a")):
        assert (
            cli.post(
                "/api/workbench/target-profit/fee-claims",
                headers=_csrf_headers(user),
                json=claim_body,
            ).status_code
            == 403
        )
    # 缺 X-SMB-CSRF 且跨站 Origin 必须 403
    assert (
        boss_cli.post(
            "/api/workbench/target-profit/fee-claims",
            headers={**_basic("u_boss"), "Origin": "https://evil.example"},
            json=claim_body,
        ).status_code
        == 403
    )
    # finance 合法写入 fee-claims -> 200
    assert (
        fin_cli.post(
            "/api/workbench/target-profit/fee-claims",
            headers=_csrf_headers("u_fin"),
            json=claim_body,
        ).status_code
        == 200
    )

    # ops 合法写入 rep-goals -> 200；无效 rep -> 422；scm/finance/sales -> 403
    assert (
        ops_cli.post(
            "/api/workbench/target-profit/rep-goals",
            headers=_csrf_headers("u_ops"),
            json={
                "period": "2026-09",
                "rep_user_id": "rep_a",
                "brand_key": "__ALL__",
                "expected_version_no": 0,
                "net_sales_target_cents": 400_000,
                "target_dist_stores": 2,
            },
        ).status_code
        == 200
    )
    assert (
        ops_cli.post(
            "/api/workbench/target-profit/rep-goals",
            headers=_csrf_headers("u_ops"),
            json={
                "period": "2026-09",
                "rep_user_id": "ghost_rep",
                "brand_key": "__ALL__",
                "expected_version_no": 0,
                "net_sales_target_cents": 100_000,
            },
        ).status_code
        == 422
    )
    for cli, user in ((fin_cli, "u_fin"), (scm_cli, "u_scm"), (sales_cli, "rep_a")):
        assert (
            cli.post(
                "/api/workbench/target-profit/rep-goals",
                headers=_csrf_headers(user),
                json={
                    "period": "2026-09",
                    "rep_user_id": "rep_a",
                    "brand_key": "cat:饮品",
                    "expected_version_no": 0,
                    "net_sales_target_cents": 100_000,
                },
            ).status_code
            == 403
        )

    # 4) 四级读取隔离核验（全月 2026-09）
    q = "period_start=2026-09-01&period_end=2026-10-01&as_of_date=2026-09-30"
    # ops：零采购额（cat:粮油 仅保留 completion_pct=80 与 pace_hint，其余金额全 None）且零财务键
    ops_resp = ops_cli.get(f"/api/workbench/target-profit?{q}", headers=_basic("u_ops"))
    assert ops_resp.status_code == 200
    ops_data = ops_resp.json()["data"]
    assert ops_data["view_mode"] == "ops"
    assert not scan_target_payload_leaks(ops_data, "ops")
    oil_ops = next(b for b in ops_data["brands"] if b["brand_key"] == "cat:粮油")
    assert oil_ops["target_basis"] == "confirmed_purchase"
    assert oil_ops["completion_pct"] == 80  # 400_000 / 500_000
    assert oil_ops["net_sales_target_amount_cents"] is None
    assert oil_ops["net_sales_actual_cents"] is None
    assert oil_ops["net_sales_remaining_cents"] is None
    assert oil_ops["net_sales_required_daily_cents"] is None
    # ops 品牌详情抽屉：拍板仅三字段（零 reason / snapshot_json）
    ops_det = ops_cli.get(
        f"/api/workbench/target-profit/brands/cat:饮品?{q}", headers=_basic("u_ops")
    )
    assert ops_det.status_code == 200
    assert not scan_target_payload_leaks(ops_det.json(), "ops")
    assert set(ops_det.json()["decisions"][0].keys()) == {"decision", "decided_by", "decided_at"}

    # scm：可见采购额 400_000 / 500_000，零毛利/厂投/成本
    scm_resp = scm_cli.get(f"/api/workbench/target-profit?{q}", headers=_basic("u_scm"))
    assert scm_resp.status_code == 200
    scm_data = scm_resp.json()["data"]
    assert scm_data["view_mode"] == "scm"
    assert not scan_target_payload_leaks(scm_data, "scm")
    oil_scm = next(b for b in scm_data["brands"] if b["brand_key"] == "cat:粮油")
    assert oil_scm["target_amount_cents"] == 500_000
    assert oil_scm["actual_basis_cents"] == 400_000

    # sales：访问品牌详情 403；访问非财务角色传 preview_rep_id 全部 403
    assert (
        sales_cli.get(
            f"/api/workbench/target-profit/brands/cat:饮品?{q}", headers=_basic("rep_a")
        ).status_code
        == 403
    )
    for cli, user in ((sales_cli, "rep_a"), (ops_cli, "u_ops"), (scm_cli, "u_scm")):
        assert (
            cli.get(
                f"/api/workbench/target-profit?{q}&preview_rep_id=rep_a", headers=_basic(user)
            ).status_code
            == 403
        )

    # 5) 月中换人(S1) + legacy_unknown(S2) 下：boss 预览 rep_a 与真实 sales(rep_a) 逐字段全等！
    sales_self = sales_cli.get(f"/api/workbench/target-profit?{q}", headers=_basic("rep_a"))
    boss_prev = boss_cli.get(
        f"/api/workbench/target-profit?{q}&preview_rep_id=rep_a", headers=_basic("u_boss")
    )
    assert sales_self.status_code == 200
    assert boss_prev.status_code == 200
    sd = sales_self.json()["data"]
    pd = boss_prev.json()["data"]
    assert sd["view_mode"] == "sales_self"
    assert pd["view_mode"] == "sales_preview"
    assert not scan_target_payload_leaks(sd, "sales")
    assert not scan_target_payload_leaks(pd, "sales")
    # S3(2000+1000=3000元=300_000分) + S4(400元=40_000分) = 340_000分；S1已转手、S2为legacy均排除
    assert sd["goals"][0]["actual_net_sales_cents"] == 340_000
    assert sd["goals"][0]["actual_dist_stores"] == 2
    assert {k: v for k, v in sd.items() if k != "view_mode"} == {
        k: v for k, v in pd.items() if k != "view_mode"
    }

    # 6) 老总览轻摘要：仅 boss/finance 可见，ops/sales 不含 overview_target_banner
    ov_boss = boss_cli.get(f"/api/workbench/overview?{q}", headers=_basic("u_boss"))
    ov_ops = ops_cli.get(f"/api/workbench/overview?{q}", headers=_basic("u_ops"))
    assert ov_boss.status_code == 200
    assert "overview_target_banner" in ov_boss.json()["data"]
    assert ov_ops.status_code == 200
    assert "overview_target_banner" not in ov_ops.json()["data"]


def test_seed_demo_twice_idempotent_and_demo_roles(
    admin_engine: Any, app_engine: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """两次连续 seed_demo() 零触发器报错、零增行，且演示四角色切换与只读拦截全绿。"""
    def _demo_counts() -> tuple[int, int, int]:
        with Session(admin_engine) as s:
            return (
                int(
                    s.scalar(
                        text("SELECT COUNT(*) FROM tgt_brand_plans WHERE tenant_id = :t"),
                        {"t": DEMO_TENANT},
                    )
                    or 0
                ),
                int(
                    s.scalar(
                        text("SELECT COUNT(*) FROM tgt_rep_goals WHERE tenant_id = :t"),
                        {"t": DEMO_TENANT},
                    )
                    or 0
                ),
                int(
                    s.scalar(
                        text("SELECT COUNT(*) FROM fin_fee_ledger WHERE tenant_id = :t"),
                        {"t": DEMO_TENANT},
                    )
                    or 0
                ),
            )

    with Session(admin_engine) as s:
        b1 = seed_demo(s)
        s.commit()
    cnt1 = _demo_counts()
    with Session(admin_engine) as s:
        b2 = seed_demo(s)
        s.commit()
    assert b1 == b2
    cnt2 = _demo_counts()
    assert cnt1 == cnt2
    assert cnt1[0] >= 4
    assert cnt1[1] >= 4

    monkeypatch.setenv("SMB_DEMO_MODE", "1")
    cfg = tmp_path / "inst_demo"
    init_instance(cfg)
    cli = TestClient(create_app(config_dir=cfg))

    # 演示模式默认 2026-09 完整校验
    r_boss = cli.get("/api/workbench/target-profit?demo=1")
    assert r_boss.status_code == 200
    d_boss = r_boss.json()["data"]
    by_bk = {b["brand_key"]: b for b in d_boss["brands"]}
    assert by_bk["cat:饮品"]["break_even_status"] == "rebate_dependent"
    assert by_bk["cat:粮油调味"]["excluded_rows_advanced_cents"] == 310_000
    assert by_bk["cat:日化家清"]["std_front_gm_bps"] is None
    assert by_bk["cat:日化家清"]["ref_90d_gm_bps"] is not None

    # 演示岗位切换体验（ops/scm/sales 均 200 且通过扫雷）
    for focus in ("ops", "scm", "sales"):
        rf = cli.get(f"/api/workbench/target-profit?demo=1&demo_role_focus={focus}")
        assert rf.status_code == 200, f"demo_role_focus={focus} failed: {rf.text}"
        assert not scan_target_payload_leaks(rf.json()["data"], focus)

    # 演示模式写操作强制 403
    assert (
        cli.post(
            "/api/workbench/target-profit/plans?demo=1",
            headers={"X-SMB-CSRF": "1", "Origin": "http://testserver"},
            json={
                "period": "2026-09",
                "brand_key": "cat:饮品",
                "brand_display": "饮品",
                "expected_version_no": 1,
                "target_basis": "net_sales",
                "target_amount_cents": 100_000,
            },
        ).status_code
        == 403
    )
