"""V22-WO-02 单元测试：高德企业版客户端 QPS/配额/脱敏、500m 省流网格、四叉树分裂与三层去重。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from shangmao.geo import (
    AmapApiError,
    AmapClient,
    AmapNotConfiguredError,
    AmapQuotaExceededError,
    ExistingStoreGeo,
    GeoPoint,
    collect_grid_prior,
    coord_to_grid_key,
    doctor_check_amap,
    estimate_grid_scan_cost,
    match_poi_against_customers,
    redact_amap_key,
    scan_polygon_adaptive,
)

pytestmark = pytest.mark.unit


def _make_mock_client(
    handler_fn: Any,
    *,
    key: str = "TEST_SECRET_AMAP_KEY_XYZ",
    monthly_cap: int = 100,
    max_qps: float = 2.5,
    quota_state_path: Path | None = None,
) -> tuple[AmapClient, list[float]]:
    sleeps: list[float] = []
    now_ref = [100.0]

    def _clock() -> float:
        return now_ref[0]

    def _sleep(sec: float) -> None:
        sleeps.append(sec)
        now_ref[0] += sec

    transport = httpx.MockTransport(handler_fn)
    http_cli = httpx.Client(transport=transport)
    client = AmapClient(
        api_key=key,
        max_qps=max_qps,
        monthly_cap=monthly_cap,
        http_client=http_cli,
        clock=_clock,
        sleeper=_sleep,
        quota_state_path=quota_state_path,
    )
    return client, sleeps


def test_amap_doctor_and_missing_key_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SMB_AMAP_KEY", raising=False)
    info = doctor_check_amap()
    assert info["amap_configured"] is False
    with pytest.raises(AmapNotConfiguredError):
        AmapClient()

    monkeypatch.setenv("SMB_AMAP_KEY", "ENT_KEY_1234567890")
    info2 = doctor_check_amap()
    assert info2["amap_configured"] is True
    assert "ENT_KEY_1234567890" not in json.dumps(info2)


def test_amap_qps_throttle_quota_cap_and_error_redaction(tmp_path: Path) -> None:
    secret_key = "SUPER_SECRET_KEY_999"

    def _handler(request: httpx.Request) -> httpx.Response:
        if "fail" in str(request.url):
            return httpx.Response(
                200,
                json={"status": "0", "infocode": "10001", "info": f"INVALID_KEY {secret_key}"},
            )
        return httpx.Response(200, json={"status": "1", "count": "3", "pois": []})

    client, sleeps = _make_mock_client(
        _handler,
        key=secret_key,
        monthly_cap=3,
        max_qps=2.5,
        quota_state_path=tmp_path / "amap_quota.json",
    )
    # 2.5 QPS -> min interval 0.4s between calls
    client.around_search(118.1, 31.2, types="120300")
    client.around_search(118.1, 31.2, types="120200")
    assert len(sleeps) == 1
    assert sleeps[0] == pytest.approx(0.4, abs=1e-6)

    # Error redacts key cleanly
    with pytest.raises(AmapApiError) as exc_info:
        client.geocode("fail_addr")
    assert secret_key not in str(exc_info.value)
    assert "[REDACTED]" in redact_amap_key(f"https://restapi.amap.com/v3/a?key={secret_key}&x=1")

    # 4th call exceeds monthly_cap=3
    with pytest.raises(AmapQuotaExceededError):
        client.around_search(118.1, 31.2, types="141200")


def test_500m_grid_sharing_saves_over_75_percent_calls() -> None:
    # 20 stores clustered into 3 500m grids -> 85% API call savings
    points = [
        GeoPoint(lng=118.1001 + (i % 3) * 0.01, lat=31.2001 + (i % 3) * 0.01)
        for i in range(20)
    ]
    est = estimate_grid_scan_cost(points, monthly_cap=1500)
    assert est.input_store_count == 20
    assert est.unique_grid_count == 3
    assert est.savings_ratio >= 0.80
    assert est.fits_monthly_cap is True


def test_collect_grid_prior_buckets_and_quadtree_splits_at_200(tmp_path: Path) -> None:
    split_calls = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal split_calls
        if request.url.path.endswith("/place/around"):
            t = request.url.params.get("types", "")
            if t == "120200|170100":
                return httpx.Response(200, json={"status": "1", "count": "18", "pois": []})
            if t == "060200|060400":
                return httpx.Response(
                    200,
                    json={
                        "status": "1",
                        "count": "4",
                        "pois": [
                            {"id": "c1", "distance": "120"},
                            {"id": "c2", "distance": "450"},
                            {"id": "c3", "distance": "800"},
                            {"id": "c4", "distance": "950"},
                        ],
                    },
                )
            return httpx.Response(200, json={"status": "1", "count": "2", "pois": []})

        # polygon_search: root returns 210 (>=200 -> splits into 4), children return 1 POI each
        split_calls += 1
        if split_calls == 1:
            return httpx.Response(200, json={"status": "1", "count": "210", "pois": []})
        return httpx.Response(
            200,
            json={
                "status": "1",
                "count": "1",
                "pois": [
                    {
                        "id": f"POI_{split_calls}",
                        "name": f"合成便利店{split_calls}",
                        "typecode": "060200",
                        "location": "118.101000,31.201000",
                    }
                ],
            },
        )

    client, _ = _make_mock_client(
        _handler, monthly_cap=100, quota_state_path=tmp_path / "amap_quota.json"
    )
    gkey = coord_to_grid_key(118.101, 31.201)
    fb, cb = collect_grid_prior(client, gkey)
    assert fb["office"] == "gt_10"
    assert fb["residential"] == "1_2"
    assert cb == {"lt_300m": "1_2", "300_600m": "1_2", "600_1000m": "1_2"}

    pois = scan_polygon_adaptive(client, 118.10, 31.20, 118.12, 31.22, max_depth=2)
    assert split_calls == 5  # 1 root + 4 child quadrants
    assert len(pois) == 4


def test_three_layer_poi_deduplication_and_chain_detection() -> None:
    existing = [
        ExistingStoreGeo(
            customer_id=101,
            name="宏达副食便利店",
            format_code="mini_mart",
            lng=118.1000,
            lat=31.2000,
            phone_digits="13800138000",
            amap_poi_id="B000EXACT1",
        ),
        ExistingStoreGeo(
            customer_id=102,
            name="星辰烟酒店",
            format_code="tobacco_liquor",
            lng=118.1050,
            lat=31.2000,
        ),
    ]

    # Layer 1a: exact POI ID match
    d1 = match_poi_against_customers(
        {"id": "B000EXACT1", "name": "完全改名了", "location": "118.1001,31.2001"},
        existing,
    )
    assert d1 is not None
    assert d1.status == "matched_existing"
    assert d1.matched_customer_id == 101

    # Layer 1b: phone match within 150m
    d2 = match_poi_against_customers(
        {
            "id": "B000NEW1",
            "name": "宏达小卖部",
            "tel": "138-0013-8000",
            "location": "118.1003,31.2002",
        },
        existing,
    )
    assert d2 is not None
    assert d2.status == "matched_existing"
    assert d2.matched_customer_id == 101

    # Layer 2: name similarity < 80m auto-matches; > 300m NEVER auto-merges
    d3 = match_poi_against_customers(
        {"id": "B000NEW2", "name": "星辰烟酒商行", "location": "118.1052,31.2001"},
        existing,
    )
    assert d3 is not None
    assert d3.status == "matched_existing"
    assert d3.matched_customer_id == 102

    d4_far = match_poi_against_customers(
        {"id": "B000FAR", "name": "星辰烟酒商行", "location": "118.1120,31.2000"},
        existing,
    )
    assert d4_far is not None
    assert d4_far.status == "blank_prospect"

    # Layer 3: blank prospect detects chain central buy + bucketed distance + nearby peers
    d5_chain = match_poi_against_customers(
        {
            "id": "B000CHAIN",
            "name": "美宜佳(科技园店)",
            "typecode": "060200",
            "location": "118.1010,31.2005",
        },
        existing,
    )
    assert d5_chain is not None
    assert d5_chain.status == "blank_prospect"
    assert d5_chain.chain_signal == "known_central_buy"
    assert d5_chain.nearest_customer_id == 101
    assert d5_chain.nearest_distance_band == "le_300m"
