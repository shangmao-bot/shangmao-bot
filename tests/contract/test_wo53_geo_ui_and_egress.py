"""WO-53 回归契约（四）：零外传、配额、去重、清理与前端门禁
覆盖 AR-F2、AR-F6、AR-F7、AR-F9、UI-01..03。
"""

from __future__ import annotations

import argparse
import io
import json
from contextlib import redirect_stdout
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import event, text

from shangmao.api.cockpit_assets import MANIFEST_FILENAME
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_queries_core import (
    CockpitFilters,
    _compute_period_summary,
    table_has_rows,
)
from shangmao.cli_cmds.data_ops import _run_geo_cmd
from shangmao.db.session import http_readonly_rls_session
from shangmao.diagnosis.meta_thinking import evaluate_erp_noise_filter
from shangmao.geo.amap_client import AmapClient, AmapQuotaExceededError, AmapZeroEgressBlockedError
from shangmao.geo.grid_scanner import (
    GeoPoint,
    estimate_grid_scan_cost,
    estimate_polygon_scan_max_calls,
)
from shangmao.geo.poi_matcher import ExistingStoreGeo, match_poi_against_customers
from shangmao.reconcile.metrics import return_coverage_for_period
from shangmao.scheduler.jobs import (
    TELEMETRY_PURGE_JOB_ID,
    create_scheduler,
    run_telemetry_purge_cycle,
)
from shangmao.security.egress import is_zero_egress_locked

pytestmark = pytest.mark.contract
_REPO_ROOT = Path(__file__).resolve().parents[2]
_STATIC_DIR = _REPO_ROOT / "src" / "shangmao" / "api" / "static"


def test_ar_f2_global_zero_egress_lock_blocks_amap_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AR-F2：租户配置零外传锁文件即使在进程未设环境变量时也阻断外网调用。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    monkeypatch.setenv("SMB_AMAP_KEY", "TEST_KEY_12345")
    t_dir = tmp_path / "customers" / "t-egress"
    t_dir.mkdir(parents=True)
    (t_dir / "effective_config.lock.yaml").write_text(
        "tenant_id: t-egress\ncloud_llm: false\n", encoding="utf-8"
    )
    locked, reason = is_zero_egress_locked("t-egress", tmp_path)
    assert locked
    assert "零外传" in reason
    cli = AmapClient(tenant_id="t-egress", config_dir=tmp_path)
    with pytest.raises(AmapZeroEgressBlockedError):
        cli.geocode("合成测试路1号")


def test_ar_f6_ar_f7_polygon_estimate_persistent_quota_and_null_coords(
    seed, admin_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AR-F6 全机配额/最坏估算/损坏熔断/CLI apply；AR-F7 缺失坐标现有门店进歧义复核。"""
    max_poly = estimate_polygon_scan_max_calls()
    assert max_poly == 2133
    est = estimate_grid_scan_cost(
        [GeoPoint(118.1, 31.2)],
        monthly_cap=2500,
        polygon_scan_calls=max_poly,
        used_this_month=400,
    )
    assert est.estimated_calls == 9 + 2133
    assert est.used_this_month == 400
    assert est.remaining_monthly_cap == 2100
    assert est.fits_monthly_cap is False  # 400 + 2142 = 2542 > 2500

    qfile = tmp_path / "amap_quota.json"
    ok_resp = httpx.MockTransport(
        lambda _req: httpx.Response(200, json={"status": "1", "count": "0", "pois": []})
    )
    sleeps: list[float] = []
    c1 = AmapClient(
        api_key="KEY-A",
        monthly_cap=2,
        http_client=httpx.Client(transport=ok_resp),
        sleeper=lambda sec: sleeps.append(sec),
        tenant_id="t-q1",
        quota_state_path=qfile,
    )
    c1.around_search(118.1, 31.2, types="060200")
    # 另一租户 t-q2 共享全机月度配额上限 monthly_cap=2
    c2 = AmapClient(
        api_key="KEY-A",
        monthly_cap=2,
        http_client=httpx.Client(transport=ok_resp),
        sleeper=lambda sec: sleeps.append(sec),
        tenant_id="t-q2",
        quota_state_path=qfile,
    )
    c2.around_search(118.1, 31.2, types="060200")
    assert AmapClient.read_monthly_usage(quota_state_path=qfile) == 2
    with pytest.raises(AmapQuotaExceededError):
        c2.around_search(118.1, 31.2, types="060200")

    # 损坏的配额文件必须 Fail-Closed 熔断，禁止重置清零
    bad_q = tmp_path / "corrupt_quota.json"
    bad_q.write_text("{bad-json", encoding="utf-8")
    with pytest.raises(AmapQuotaExceededError):
        AmapClient.read_monthly_usage(quota_state_path=bad_q)

    # AR-F7: 现有门店无经纬度坐标时不抛 TypeError，且名称高相似判为 ambiguous_review
    stores = [ExistingStoreGeo(customer_id=9, name="青禾生鲜便利店", format_code="mini_mart")]
    dec = match_poi_against_customers(
        {"id": "POI-X", "name": "青禾生鲜便利店", "location": "118.101,31.201"}, stores
    )
    assert dec is not None
    assert dec.status == "ambiguous_review"
    assert dec.matched_customer_id == 9

    # CLI scan-area --apply + 现有门店 SQL 加载 + 中途超配额保存已抓取空白点并返回 exit 2
    t = seed.tenant_id
    with seed.session() as db:
        db.execute(
            text(
                "INSERT INTO std_customers (tenant_id, name, customer_role)"
                " VALUES (:t, '青禾生鲜便利店', 'terminal')"
            ),
            {"t": t},
        )
        db.commit()
    cli_q = tmp_path / "cli_quota.json"
    monkeypatch.setenv("SMB_AMAP_KEY", "TEST_KEY_CLI")
    monkeypatch.setenv("SMB_AMAP_MONTHLY_CAP", "10")
    monkeypatch.setenv("SMB_AMAP_QUOTA_STATE", str(cli_q))
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    pois_payload = {
        "status": "1",
        "count": "2",
        "pois": [
            {"id": "POI-AMB", "name": "青禾生鲜便利店", "location": "118.101,31.201"},
            {"id": "POI-BLANK", "name": "新区未知便利店", "location": "118.111,31.211"},
        ],
    }

    def _cli_transport(req: httpx.Request) -> httpx.Response:
        if "polygon" in str(req.url):
            return httpx.Response(200, json=pois_payload)
        return httpx.Response(200, json={"status": "1", "count": "0", "pois": []})

    import shangmao.geo as geo_pkg

    real_amap = AmapClient
    monkeypatch.setattr(
        geo_pkg,
        "AmapClient",
        lambda **kw: real_amap(
            **{
                **kw,
                "http_client": httpx.Client(transport=httpx.MockTransport(_cli_transport)),
                "sleeper": lambda _s: None,
            }
        ),
    )
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = _run_geo_cmd(
            argparse.Namespace(
                geo_command="scan-area",
                tenant=t,
                bbox="118.10,31.20,118.12,31.22",
                dry_run=False,
                apply=True,
                config_dir=tmp_path,
            ),
            argparse.ArgumentParser(),
        )
    assert rc == 2
    out = json.loads(buf.getvalue())
    assert out["mode"] == "quota_exceeded"
    # cap=10 耗尽：第 1 个 POI 的网格先验已完成(1+9=10)，第 2 个 POI 触发熔断且已落库进度不丢
    assert out["amap_calls_used"] == 10
    assert out["grids_updated"] == 1
    assert out["ambiguous_review_count"] == 1


def test_ar_f9_telemetry_purge_cycle_and_scheduler_registration(seed, admin_engine) -> None:
    """AR-F9：调度器注册遥测清理定时任务并按租户 RLS 清除超期遥测记录。"""
    t = seed.tenant_id
    with seed.session() as db:
        db.execute(
            text(
                "INSERT INTO telemetry_events (tenant_id, event_type, actor_user_id, occurred_at)"
                " VALUES (:t, 'old_ev', 'u1', :old),"
                "        (:t, 'new_ev', 'u1', :recent)"
            ),
            {
                "t": t,
                "old": datetime.now(UTC) - timedelta(days=120),
                "recent": datetime.now(UTC) - timedelta(days=2),
            },
        )
        db.commit()

    sched = create_scheduler(telemetry_purge=lambda: run_telemetry_purge_cycle(engine=admin_engine))
    assert any(job.id == TELEMETRY_PURGE_JOB_ID for job in sched.get_jobs())

    res = run_telemetry_purge_cycle(engine=admin_engine)
    assert res["error_count"] == 0
    assert res["deleted_count"] >= 1
    with seed.session() as db:
        names = list(
            db.scalars(
                text("SELECT event_type FROM telemetry_events WHERE tenant_id = :t"), {"t": t}
            ).all()
        )
        assert names == ["new_ev"]


def test_ui01_to_ui03_static_asset_guards_and_contrast_fixes() -> None:
    """UI-01..03：校验顶栏防遮挡、503 提示、中文页签名、雷达权限空态与资产清单。"""
    cockpit_css = (_STATIC_DIR / "cockpit" / "cockpit.css").read_text(encoding="utf-8")
    assert "--muted: #5b6b82" in cockpit_css
    assert "--muted: #94a3b8" in cockpit_css
    assert "@media (max-width: 1380px)" in cockpit_css

    app_js = (_STATIC_DIR / "cockpit" / "app.js").read_text(encoding="utf-8")
    assert "预警接口暂时不可用" in app_js
    assert "bizTabTitle(tabObj || tab)" in app_js
    assert "无法加载「${esc(tabLabel)}」" in app_js

    radar_js = (_STATIC_DIR / "radar" / "radar.js").read_text(encoding="utf-8")
    assert ".innerHTML" not in radar_js
    assert "eval(" not in radar_js
    assert "res.reused" in radar_js
    assert "只读/演示模式" in radar_js
    assert "TIER_LABELS[it.action_tier]" in radar_js

    radar_css = (_STATIC_DIR / "radar" / "radar.css").read_text(encoding="utf-8")
    assert "@media (max-width: 560px)" in radar_css

    manifest_path = _STATIC_DIR / "cockpit" / MANIFEST_FILENAME
    assert manifest_path.is_file()


def test_perf_readonly_memoization_query_counts_and_tenant_isolation(
    seed, admin_engine, app_engine
) -> None:
    """性能.md：只读单会话去重减半 SQL，且跨租户/跨角色会话严格隔离互不串缓存。"""
    t1 = seed.tenant_id
    t2 = f"t-{uuid4().hex[:12]}"
    with seed.session() as db:
        for tid, doc_no, cname in ((t1, "SO-M1", "租户甲门店"), (t2, "SO-M2", "租户乙门店")):
            bid = int(
                db.execute(
                    text(
                        "INSERT INTO sync_batches"
                        " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                        " VALUES (:t, now(), 'wo53-perf', :h) RETURNING batch_id"
                    ),
                    {"t": tid, "h": f"perf-{tid}"},
                ).scalar_one()
            )
            cid = int(
                db.execute(
                    text(
                        "INSERT INTO std_customers (tenant_id, name, customer_role)"
                        " VALUES (:t, :cn, 'terminal') RETURNING customer_id"
                    ),
                    {"t": tid, "cn": cname},
                ).scalar_one()
            )
            pid = int(
                db.execute(
                    text(
                        "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                        " VALUES (:t, 'SKU-P1', '茶饮1号', '饮料') RETURNING product_id"
                    ),
                    {"t": tid},
                ).scalar_one()
            )
            oid = int(
                db.execute(
                    text(
                        "INSERT INTO std_sales_orders"
                        " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                        "  delivery_store_id, batch_id, order_status)"
                        " VALUES (:t, :dn, '2026-11-15', now(), :c, :c, :b, 'confirmed')"
                        " RETURNING order_id"
                    ),
                    {"t": tid, "dn": doc_no, "c": cid, "b": bid},
                ).scalar_one()
            )
            db.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty, cost_amount_cents)"
                    " VALUES (:t, :o, :p, '箱', 4, 2500, '箱', 4, 6000)"
                ),
                {"t": tid, "o": oid, "p": pid},
            )
        db.commit()

    sql_log: list[str] = []

    def _on_sql(_conn, _cursor, statement, *_rest) -> None:
        sql_log.append(statement)

    event.listen(app_engine, "before_cursor_execute", _on_sql)
    try:
        v1 = ViewerContext(t1, "boss-1", "boss", False)
        flt = CockpitFilters(
            period_start="2026-11-01", period_end="2026-12-01", as_of_date="2026-11-30"
        )
        with http_readonly_rls_session(t1, "boss-1", "boss", engine=app_engine) as s1:
            assert s1.info.get("_smb_ro_cache_key") == (t1, "boss-1", "boss")
            assert table_has_rows(s1, v1, "std_sales_orders") is True
            n_after_first_exists = len(sql_log)
            assert table_has_rows(s1, v1, "std_sales_orders") is True
            assert len(sql_log) == n_after_first_exists

            cov1 = return_coverage_for_period(s1, t1, "2026-11-01", "2026-12-01")
            n_after_cov = len(sql_log)
            cov2 = return_coverage_for_period(s1, t1, "2026-11-01", "2026-12-01")
            assert cov1 == cov2
            assert len(sql_log) == n_after_cov

            sum1 = _compute_period_summary(s1, v1, flt)
            n_after_sum = len(sql_log)
            sum2 = _compute_period_summary(s1, v1, flt)
            assert sum1["gross_sales_cents"] == 10000
            assert sum2["gross_sales_cents"] == 10000
            assert len(sql_log) == n_after_sum

            ck1 = str(
                s1.scalar(
                    text("SELECT canonical_key FROM v_canonical_customers WHERE tenant_id = :t"),
                    {"t": t1},
                )
            )
            evaluate_erp_noise_filter(
                s1,
                t1,
                store_canonical_key=ck1,
                as_of_date=date(2026, 11, 30),
                lookback_days=90,
            )
            n_after_noise = len(sql_log)
            evaluate_erp_noise_filter(
                s1,
                t1,
                store_canonical_key=ck1,
                as_of_date=date(2026, 11, 30),
                lookback_days=90,
            )
            # 同一只读会话内全店对比基线仅扫一次表
            peer_scans = [st for st in sql_log[n_after_noise:] if "GROUP BY v.canonical_key" in st]
            assert peer_scans == []

        # 跨租户只读会话绝不命中前一会话缓存，按自身租户事实重查
        with http_readonly_rls_session(t2, "boss-2", "boss", engine=app_engine) as s2:
            v2 = ViewerContext(t2, "boss-2", "boss", False)
            assert s2.info.get("_smb_ro_cache_key") == (t2, "boss-2", "boss")
            for k in (
                "_smb_ro_table_has_rows",
                "_smb_ro_period_summary",
                "_smb_ro_ret_cov",
                "_smb_ro_net_sales_cust",
            ):
                assert k not in s2.info
            sum_t2 = _compute_period_summary(s2, v2, flt)
            assert sum_t2["gross_sales_cents"] == 10000
    finally:
        event.remove(app_engine, "before_cursor_execute", _on_sql)
