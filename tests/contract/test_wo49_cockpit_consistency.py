"""WO-49 同一套合成单据跨页比对及空窗口回归。"""

import secrets

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from shangmao.api.app import create_app
from shangmao.demo import DEMO_TENANT, seed_demo
from shangmao.ontology.action_registry import RADAR_PROCESS_SCOPE_MAP

pytestmark = pytest.mark.contract


def test_scoped_amounts_preview_and_no_data(seed, monkeypatch) -> None:
    monkeypatch.setenv("SMB_DEMO_MODE", "1")
    monkeypatch.setenv("SMB_LINK_SECRET", secrets.token_urlsafe(32))
    with seed.session() as s, s.begin():
        seed_demo(s)
    with TestClient(create_app()) as client:

        def query(tab, **scope):
            res = client.get(
                f"/api/workbench/{tab}", params={"demo": 1, "dim_key": "route", **scope}
            )
            assert res.status_code == 200
            return res.json().get("data", res.json())

        for scope in ({}, {"category": "乳品"}, {"sku": "DM-DRY-03"}, {"dim_node": "route_1"}):
            ov = query("overview", **scope)
            attr = query("attribution", **scope)
            net = ov["kpi"]["net_sales_cents"]
            assert net == attr["current_cents"]
            assert net == sum(r["net_sales_cents"] for r in ov["route_distribution"])
            assert (ov["fee_summary"]["fee_rate_pct"] is None) == bool(scope)
            assert (
                ov["fee_summary"]["fee_rate_pct"]
                == query("expenses-roi", **scope)["kpi"]["fee_rate_pct"]
            )
            if "sku" in scope:
                assert ov["distribution_summary"]["active_sku_count"] == 1
        grain = query("attribution", category="粮油调味", preset="7d")
        assert grain["current_cents"] == 1872328
        assert grain["baseline_cents"] == 3288992
        assert grain["change_pct"] == -43.07
        assert not grain["verified_facts"]

        october = {"period_start": "2026-10-01", "period_end": "2026-11-01"}
        missing = query("overview", **october)["kpi"]
        assert missing["return_coverage_status"] == "no_data"
        assert missing["gross_sales_cents"] is missing["net_sales_cents"] is None
        assert query("attribution", **october)["change_pct"] is None
        assert not any(
            a["category"]
            in {"core_customer_drop", "rep_performance_anomaly", "near_expiry_unsellable"}
            for a in query("alerts", **october)["active_alerts"]
        )

        alerts = query("alerts", period_start="2026-08-02", period_end="2026-10-01")
        for code, kind in RADAR_PROCESS_SCOPE_MAP.items():
            hits = [a["entity_key"] for a in alerts["active_alerts"] if a["category"] == code]
            key = hits[0] if hits else "rep_1"
            for stype, value, expected in (
                ("company", "*", len(hits)),
                (kind, key, hits.count(key)),
            ):
                res = client.post(
                    "/api/v2/ontology/actions/preview?demo=1",
                    json={
                        "action_type": "UPSERT_PROCESS_EXCEPTION",
                        "as_of_date": "2026-09-30",
                        "payload": {
                            "process_code": code,
                            "scope_type": stype,
                            "scope_value": value,
                        },
                    },
                    headers={"X-SMB-CSRF": "1"},
                )
                assert res.status_code == 200, (code, res.text)
                assert res.json()["read_only_preview"]
                assert res.json()["metrics"]["affected_active_alerts"] == expected

        # 单收退货时无销售凭据。补齐完整的零销售覆盖后才能确认负净销。
        with seed.session() as s, s.begin():
            s.execute(text(
                "INSERT INTO std_returns (tenant_id, doc_no, business_date, posted_at,"
                " customer_id, header_return_amount_cents, is_reversal, batch_id)"
                " SELECT :t, 'RT-ONLY', '2026-10-01', '2026-10-01T12:00:00Z',"
                " customer_id, 1500, FALSE, batch_id FROM std_returns"
                " WHERE tenant_id=:t LIMIT 1"
            ), {"t": DEMO_TENANT})
        for domain in ("returns", "sales_lines"):
            with seed.session() as s, s.begin():
                s.execute(text(
                    "INSERT INTO sync_batch_coverage"
                    " (tenant_id, batch_id, domain, business_date, status)"
                    " SELECT :t, (SELECT MIN(batch_id) FROM sync_batches WHERE tenant_id=:t),"
                    " :domain, d, 'complete'"
                    " FROM generate_series(date '2026-10-01', date '2026-10-31', '1 day') d"
                ), {"t": DEMO_TENANT, "domain": domain})
            kpi = query("overview", **october)["kpi"]
            if domain == "returns":
                assert kpi["return_coverage_status"] == "partial"
                assert kpi["gross_sales_cents"] is kpi["net_sales_cents"] is None
            else:
                assert kpi["gross_sales_cents"] == 0
                assert kpi["net_sales_cents"] == -1500
