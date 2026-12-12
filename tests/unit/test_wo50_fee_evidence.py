"""费用接口异常与成功空表必须区分。"""

import runpy
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.unit
zp = runpy.run_path(str(Path(__file__).resolve().parents[2] / "fetchers/zhoupu/import_data.py"))


@pytest.mark.parametrize(
    ("status", "payload", "error"),
    [
        (403, {"message": "private-response"}, "HTTP 403"),
        (200, {"code": 500, "message": "private-response"}, "业务码 500"),
        (200, {}, "缺少明细列表"),
        (200, {"data": [{"amount": None}]}, "费用金额"),
        (200, {"data": [{}]}, "费用金额"),
        (200, {"data": [{"amount": "12.00"}, {"amount": "N/A"}]}, "费用金额"),
        (200, {"data": [{"amount": 0}, {"amount": "0.00"}]}, ""),
        (200, {"code": 0, "data": {"records": [], "total": 0}}, ""),
    ],
)
def test_zhoupu_fees_response(status, payload, error):
    client = SimpleNamespace(
        cid=1, uid=1, request_json=lambda *a, **kw: (payload, status),
        extract_records=zp["ZhoupuClient"].extract_records,
    )
    fetch = zp["_fetch_zhoupu_fees_by_date"]
    if error:
        with pytest.raises(RuntimeError, match=error) as result:
            fetch(client, "2026-11-16", "2026-11-16")
        assert "private-response" not in str(result.value)
    else:
        assert fetch(client, "2026-11-16", "2026-11-16") == []


def test_zhoupu_fee_formatted_amount():
    payload = {"data": [{"amount": "1,230.50"}, {"amount": "(15.00)"}]}
    client = SimpleNamespace(
        cid=1, uid=1, request_json=lambda *a, **kw: (payload, 200),
        extract_records=zp["ZhoupuClient"].extract_records,
    )
    rows = zp["_fetch_zhoupu_fees_by_date"](client, "2026-11-16", "2026-11-16")
    assert [r["amount"] for r in zp["normalize_fees_rows"](rows)] == ["1230.50", "-15.00"]
