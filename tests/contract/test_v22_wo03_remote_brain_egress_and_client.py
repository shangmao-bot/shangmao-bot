"""V22-WO-03 契约与红队测试：REMOTE_BRAIN 白名单脱敏、零外传锁、本地常识复核与断网降级。"""

from __future__ import annotations

import gzip
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.db.engine import app_engine
from shangmao.db.session import rls_session
from shangmao.remote_brain import (
    RemoteBrainClient,
    RemoteBrainCredentials,
    RemoteBrainEgressError,
    RemoteBrainOfflineError,
    RemoteBrainResponseError,
    SessionAnonMap,
    build_anonymized_outlet_scoring_payload,
    ensure_local_ed25519_keypair,
    invoke_bleed_stop_diagnosis,
    refresh_opportunities_with_brain,
    verify_and_render_outlet_response,
    verify_frozen_contract_hash,
)
from shangmao.remote_brain.anonymizer import validate_remote_brain_outbound
from shangmao.security.egress import DataEgressGuard, EgressContext, EgressPolicy

pytestmark = pytest.mark.contract


def test_frozen_contract_hash_and_remote_brain_egress_context() -> None:
    sha = verify_frozen_contract_hash()
    assert len(sha) == 64

    guard = DataEgressGuard(EgressPolicy(deny_fields=dict.fromkeys(EgressContext, frozenset())))
    res = guard.filter(
        {
            "unit_cost_cents": 1200,
            "gross_margin_rate": 0.25,
            "latitude": 31.23456,
            "longitude": 118.12345,
            "poi_id": "B000123",
            "store_name": "宏达烟酒店",
            "phone": "13800138000",
            "order_no": "SO-999",
            "safe_band": "3_5",
        },
        EgressContext.REMOTE_BRAIN,
    )
    assert res.payload == {"safe_band": "3_5"}
    assert len(res.stripped_fields) == 8


def test_redteam_outbound_allowlist_blocks_extra_cost_names_phones_and_coords() -> None:
    anon = SessionAnonMap()
    sid = anon.register_store(1, "宏达副食超市")
    pid = anon.register_sku(10, "无糖乌龙茶500ml")
    base = {
        "contract_version": "1.0",
        "tenant_industry_family": "fmcg_comprehensive",
        "as_of_date": "2026-11-30",
        "has_amap_priors": False,
        "focus_sku_ids": [pid],
        "grids": [],
        "products": [
            {
                "anon_sku_id": pid,
                "std_category": "rtd_beverage",
                "anon_brand_series": "B_001",
                "pack_tier": "unknown",
                "channel_scope": "all_channels",
                "attr_tags": [],
                "stock_state": "available",
                "has_active_promo": False,
                "promo_days_left": None,
            }
        ],
        "stores": [
            {
                "anon_store_id": sid,
                "anon_grid_id": None,
                "format_code": "mini_mart",
                "chain_signal": "independent",
                "has_cooler": True,
                "has_freezer": None,
                "credit_blocked": False,
                "obs_60d_complete": True,
                "obs_90d_complete": True,
                "monthly_sales_quantile": 0.5,
                "active_sku_count_60d": 3,
                "hist_category_share": {},
            }
        ],
        "store_sku_facts": [],
        "prospects": [],
    }
    raw_ok = validate_remote_brain_outbound(
        base, model_name="OutletScoringRequest", anon_map=anon
    )
    assert "宏达副食超市".encode() not in raw_ok
    assert "无糖乌龙茶500ml".encode() not in raw_ok

    # 1. Undeclared extra key blocked
    bad_extra = {**base, "sneaky_extra": 123}
    with pytest.raises(RemoteBrainEgressError):
        validate_remote_brain_outbound(bad_extra, model_name="OutletScoringRequest", anon_map=anon)

    # 2. Cost key blocked
    bad_cost = json.loads(json.dumps(base))
    bad_cost["products"][0]["unit_cost_cents"] = 350
    with pytest.raises(RemoteBrainEgressError):
        validate_remote_brain_outbound(bad_cost, model_name="OutletScoringRequest", anon_map=anon)

    # 3. Real store name smuggled into ID blocked
    bad_name = json.loads(json.dumps(base))
    bad_name["stores"][0]["anon_store_id"] = "宏达副食超市"
    with pytest.raises(RemoteBrainEgressError):
        validate_remote_brain_outbound(bad_name, model_name="OutletScoringRequest", anon_map=anon)


def test_local_sanity_checks_reject_tampered_cloud_responses() -> None:
    anon = SessionAnonMap()
    sid = anon.register_store(1, "宏达便利店")
    pid = anon.register_sku(10, "无糖茶")

    # 1. Out-of-stock SKU promoted to strong_evidence -> blocked
    bad_oos = {
        "engine_version": "cloud-1.0",
        "as_of_date": "2026-11-30",
        "gap_sell_items": [
            {
                "anon_store_id": sid,
                "anon_sku_id": pid,
                "gap_type": "category_missing",
                "action_tier": "strong_evidence",
                "priority_rank": 1,
                "missing_conditions": [],
                "evidence_facts": {"peer_n": 10, "peer_m": 6, "peer_r": 4, "seg_level": "L1"},
                "reason_template_key": "gap_strong_category_missing",
                "reason_slots": {"peer_n": 10, "peer_m": 6, "peer_r": 4, "seg_level": "L1"},
            }
        ],
    }
    with pytest.raises(RemoteBrainResponseError, match="缺货"):
        verify_and_render_outlet_response(
            bad_oos,
            anon_map=anon,
            uploaded_store_count=10,
            out_of_stock_anon_skus=frozenset({pid}),
        )

    # 2. peer_m > peer_n violates mathematical sanity -> blocked
    bad_math = json.loads(json.dumps(bad_oos))
    bad_math["gap_sell_items"][0]["evidence_facts"]["peer_m"] = 12
    with pytest.raises(RemoteBrainResponseError, match="常识边界"):
        verify_and_render_outlet_response(
            bad_math,
            anon_map=anon,
            uploaded_store_count=10,
            out_of_stock_anon_skus=frozenset(),
        )

    # 3. Unknown anon_store_id -> blocked
    bad_id = json.loads(json.dumps(bad_oos))
    bad_id["gap_sell_items"][0]["anon_store_id"] = "S_FAKE9999"
    with pytest.raises(RemoteBrainResponseError, match="未知"):
        verify_and_render_outlet_response(
            bad_id,
            anon_map=anon,
            uploaded_store_count=10,
            out_of_stock_anon_skus=frozenset(),
        )


def test_zero_egress_env_and_unreachable_cloud_degrade_cleanly(
    admin_engine, seed, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tid = f"t-v22-wo03-{seed.tenant_id}"
    as_of = date(2026, 11, 30)
    secret_store_name = f"绝密兴旺大超市_{seed.tenant_id}"
    secret_sku_name = f"绝密无糖茶品名_{seed.tenant_id}"

    with Session(admin_engine) as s, s.begin():
        bid = int(
            s.execute(
                text(
                    "INSERT INTO sync_batches"
                    " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                    " VALUES (:tid, :cut, 'synth', :bh) RETURNING batch_id"
                ),
                {
                    "tid": tid,
                    "cut": datetime(2026, 11, 30, 18, 0, tzinfo=timezone.utc),
                    "bh": f"wo03-{tid}",
                },
            ).scalar_one()
        )
        cid = int(
            s.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role)"
                    " VALUES (:tid, :n, 'terminal') RETURNING customer_id"
                ),
                {"tid": tid, "n": secret_store_name},
            ).scalar_one()
        )
        pid = int(
            s.execute(
                text(
                    "INSERT INTO std_products"
                    " (tenant_id, sku, name, base_category, unit_cost_cents)"
                    " VALUES (:tid, :sku, :n, 'rtd_beverage', 280) RETURNING product_id"
                ),
                {"tid": tid, "sku": f"SKU-{tid}", "n": secret_sku_name},
            ).scalar_one()
        )
        for idx, days_ago in enumerate((50, 40, 30, 20), start=1):
            bd = as_of - timedelta(days=days_ago)
            oid = int(
                s.execute(
                    text(
                        "INSERT INTO std_sales_orders"
                        " (tenant_id, doc_no, business_date, posted_at,"
                        "  billing_customer_id, delivery_store_id, batch_id)"
                        " VALUES (:tid, :doc, :bd, :pa, :cid, :cid, :bid) RETURNING order_id"
                    ),
                    {
                        "tid": tid,
                        "doc": f"SO-{idx}-{tid}",
                        "bd": bd,
                        "pa": datetime(bd.year, bd.month, bd.day, 10, 0, tzinfo=timezone.utc),
                        "cid": cid,
                        "bid": bid,
                    },
                ).scalar_one()
            )
            s.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents)"
                    " VALUES (:tid, :oid, :pid, '箱', 2, 4800, '瓶', 24, 280)"
                ),
                {"tid": tid, "oid": oid, "pid": pid},
            )

    # 1. Inspect serialized wire payload built from DB -> ZERO store/sku name or cost!
    captured_bodies: list[bytes] = []

    def _capture_handler(request: httpx.Request) -> httpx.Response:
        raw = request.content
        if request.headers.get("content-encoding") == "gzip":
            raw = gzip.decompress(raw)
        captured_bodies.append(raw)
        return httpx.Response(503, json={"error_code": "TEMP_DOWN"})

    key_file = tmp_path / "rb.key"
    ensure_local_ed25519_keypair(key_file)
    mock_http = httpx.Client(transport=httpx.MockTransport(_capture_handler))
    client = RemoteBrainClient(
        tenant_id=tid,
        credentials=RemoteBrainCredentials(
            base_url="https://brain.example.invalid",
            instance_id="inst_1234567890abcdef",
            key_path=key_file,
        ),
        http_client=mock_http,
    )

    with rls_session(tid, "boss-1", "boss", engine=app_engine()) as s:
        payload, anon, _, _ = build_anonymized_outlet_scoring_payload(s, tid, as_of)
        raw_out = validate_remote_brain_outbound(
            payload, model_name="OutletScoringRequest", anon_map=anon
        )
        wire_text = raw_out.decode("utf-8")
        assert secret_store_name not in wire_text
        assert secret_sku_name not in wire_text
        assert "unit_cost_cents" not in wire_text
        assert "280" not in wire_text

        # Cloud 503 triggers smooth local_fallback (zero crash!)
        res = refresh_opportunities_with_brain(s, tid, as_of, client_override=client)
        assert res["run_mode"] == "local_fallback"
        assert len(captured_bodies) == 1
        assert secret_store_name.encode() not in captured_bodies[0]

        # SMB_ZERO_EGRESS=1 blocks ANY network call before touching transport!
        monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
        captured_bodies.clear()
        res_offline = refresh_opportunities_with_brain(s, tid, as_of, client_override=client)
        assert res_offline["run_mode"] == "local_fallback"
        assert captured_bodies == []

        with pytest.raises(RemoteBrainOfflineError):
            client.get_capabilities()

        # Sales caller blocked from bleed-stop diagnosis
        with pytest.raises(PermissionError):
            invoke_bleed_stop_diagnosis(s, tid, caller_role="sales", as_of=as_of)
