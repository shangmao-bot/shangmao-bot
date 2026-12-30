"""v1.6.5 回归：全 ERP/财务抓取器共享底座 fetch_kit、重试/脏数契约与全仓静态门禁。"""

from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
import time
from email.message import Message
from pathlib import Path
from typing import Any
from urllib import error, request

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SHARED_DIR = REPO_ROOT / "fetchers" / "_shared"


def _load_mod(name: str, rel_path: str) -> Any:
    if str(SHARED_DIR) not in sys.path:
        sys.path.insert(0, str(SHARED_DIR))
    target = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, target)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _seq_urlopen(items: list[Any]):
    it = iter(items)

    def _opener(*_args: object, **_kwargs: object) -> Any:
        item = next(it)
        if isinstance(item, BaseException):
            raise item
        return item

    return _opener


class _FakeResponse:
    def __init__(self, payload: bytes, status: int = 200, headers: dict[str, str] | None = None):
        self._payload = payload
        self._status = status
        self.headers = headers or {}

    def getcode(self) -> int:
        return self._status

    def read(self, n: int | None = None) -> bytes:
        return self._payload if n is None else self._payload[:n]

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


def _http_err(
    url: str,
    code: int,
    body: bytes = b"",
    *,
    retry_after: str | None = None,
) -> error.HTTPError:
    hdrs = Message()
    if retry_after is not None:
        hdrs["Retry-After"] = retry_after
    return error.HTTPError(url, code, f"HTTP {code}", hdrs, io.BytesIO(body))


def test_fetch_kit_retry_and_cleaning_contracts(monkeypatch: pytest.MonkeyPatch) -> None:
    fetch_kit = _load_mod("_t_fetch_kit", "fetchers/_shared/fetch_kit.py")
    data_loader = _load_mod("_t_data_loader", "fetchers/_shared/data_loader.py")

    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", sleeps.append)

    # 1) 429 + Retry-After -> recover cleanly on attempt 2
    monkeypatch.setattr(
        request,
        "urlopen",
        _seq_urlopen(
            [
                _http_err("https://erp.example/api", 429, b"rate", retry_after="2"),
                _FakeResponse(b'{"ok":true}', status=200),
            ]
        ),
    )
    status, _hdrs, raw = fetch_kit.urlopen_with_retry(
        request.Request("https://erp.example/api"),
        max_retries=2,
    )
    assert status == 200
    assert raw == b'{"ok":true}'
    assert sleeps == [2.0]

    # 2) 503 then URLError then 200
    sleeps.clear()
    monkeypatch.setattr(
        request,
        "urlopen",
        _seq_urlopen(
            [
                _http_err("https://erp.example/api", 503, b"busy"),
                error.URLError("reset by peer"),
                _FakeResponse(b"ok", status=200),
            ]
        ),
    )
    status2, _, raw2 = fetch_kit.urlopen_with_retry(
        request.Request("https://erp.example/api"),
        max_retries=3,
        base_backoff=0.5,
    )
    assert status2 == 200
    assert raw2 == b"ok"
    assert sleeps == [0.5, 1.0]

    # 3) Non-retryable 404 returns immediately without sleeping
    sleeps.clear()
    err_404 = _http_err("https://erp.example/x", 404, b"missing")
    monkeypatch.setattr(
        request,
        "urlopen",
        lambda *_a, **_kw: (_ for _ in ()).throw(err_404),
    )
    s404, _, b404 = fetch_kit.urlopen_with_retry(
        request.Request("https://erp.example/x"),
        raise_for_http_error=False,
    )
    assert s404 == 404
    assert b404 == b"missing"
    assert sleeps == []
    with pytest.raises(error.HTTPError):
        fetch_kit.urlopen_with_retry(
            request.Request("https://erp.example/x"),
            raise_for_http_error=True,
        )

    # 4) clean_erp_number & NULL != 0 preservation & scientific notation & Chinese units
    assert fetch_kit.clean_erp_number("9,000.00") == pytest.approx(9000.0)
    assert fetch_kit.clean_erp_number("¥1,234.50") == pytest.approx(1234.5)
    assert fetch_kit.clean_erp_number("16587袋") == pytest.approx(16587.0)
    assert fetch_kit.clean_erp_number("-12.5%", default=None) is None
    assert fetch_kit.clean_erp_number("50%") == pytest.approx(0.0)
    assert fetch_kit.clean_erp_number("(12.50)") == pytest.approx(-12.5)
    assert fetch_kit.clean_erp_number("1e-05") == pytest.approx(1e-5)
    assert fetch_kit.clean_erp_number("1.5e+06") == pytest.approx(1_500_000.0)
    assert fetch_kit.clean_erp_number("", default=None) is None
    assert fetch_kit.clean_erp_number(None, default=None) is None
    assert fetch_kit.clean_erp_number("NaN", default=None) is None
    assert fetch_kit.clean_erp_number("inf", default=None) is None
    assert data_loader.safe_float("¥2,500.5元") == pytest.approx(2500.5)

    # 5) iter_date_chunks, page_fingerprint_sha256, and record_module_warning
    assert fetch_kit.iter_date_chunks("2026-11-01", "2026-11-10", chunk_days=7) == [
        ("2026-11-01", "2026-11-07"),
        ("2026-11-08", "2026-11-10"),
    ]
    fp1 = fetch_kit.page_fingerprint_sha256([{"b": 2, "a": 1}])
    fp2 = fetch_kit.page_fingerprint_sha256([{"a": 1, "b": 2}])
    assert fp1 == fp2
    assert len(fp1) == 64

    warns: list[str] = []
    entry = fetch_kit.record_module_warning(
        warns,
        "fees_fetch_failed",
        "跳过费用模块",
        exc=RuntimeError("Bearer super-secret-jwt-value-123456"),
        secrets=["super-secret-jwt-value-123456"],
    )
    assert "super-secret" not in entry
    assert len(warns) == 1


def test_all_seven_erp_fetchers_retry_and_clean_numbers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    def _run_after_one_transient(status_code: int, payload: bytes):
        calls = 0

        def _fake_urlopen(*_a: object, **_kw: object) -> _FakeResponse:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise _http_err("https://erp.example/test", status_code, b"retry")
            return _FakeResponse(payload, status=200)

        monkeypatch.setattr(request, "urlopen", _fake_urlopen)
        return lambda: calls

    # 1) 好业财
    hyc = _load_mod("_t_hyc", "fetchers/yongyou_haoyecai/chanjet_hyc_auto_refresh.py")
    cnt = _run_after_one_transient(503, b'{"code":0,"data":[1]}')
    code, body = hyc.http_json("https://h.chanjet.com/report/query", "GET", {})
    assert code == 200
    assert body == {"code": 0, "data": [1]}
    assert cnt() == 2

    # 2) 用友 T+
    tplus = _load_mod("_t_tplus", "fetchers/yonyou_tplus/chanjet_tplus_auto_refresh.py")
    cnt = _run_after_one_transient(429, b'{"data":{"rows":[{"id":9}]}}')
    code, body = tplus.http_call("https://tplus.chanjet.com/tplusapi/list/query", "POST", {}, "{}")
    assert code == 200
    assert body == {"data": {"rows": [{"id": 9}]}}
    assert cnt() == 2

    # 3) 益分销
    yfx = _load_mod("_t_yfx", "fetchers/yifenxiao/yifenxiao_auto_refresh.py")
    cnt = _run_after_one_transient(502, b'{"items":[{"id":1}]}')
    code, body = yfx.http_json("GET", "https://erp.wilmar.cn/api/report/list", {})
    assert code == 200
    assert body == {"items": [{"id": 1}]}
    assert cnt() == 2
    assert yfx.fmt_num("16,587袋") == "16587"

    # 4) 来肯蜂翅
    fc = _load_mod("_t_fc", "fetchers/laiken_fengchi/fengchi_auto_refresh.py")
    cnt = _run_after_one_transient(503, b'{"rows":[{"ok":1}]}')
    resp_fc = fc.request_sample(
        {"url": "https://stable.fengchi360.com/api/query", "method": "GET"},
        {},
        timeout=10,
    )
    assert resp_fc["status"] == 200
    assert json.loads(resp_fc["body"])["rows"] == [{"ok": 1}]
    assert cnt() == 2

    # 5) 拉卡拉云掌柜
    lkl = _load_mod("_t_lkl", "fetchers/lakala/lakala_auto_refresh.py")
    assert 429 in lkl.RETRYABLE_HTTP_STATUS
    assert lkl.safe_float("1,234.5袋") == pytest.approx(1234.5)
    cnt = _run_after_one_transient(429, b'{"set":[{"id":11}]}')
    cli_lkl = lkl.LakalaClient(
        {
            "portal_url": "https://portal.lakala.com",
            "api_base": "https://api.lakala.com",
            "access_token": "tok",
        }
    )
    res_lkl = cli_lkl.get_json("/report/sales", {})
    assert res_lkl == {"set": [{"id": 11}]}
    assert cnt() == 2

    # 6) 中科商软 B2B
    zksr = _load_mod("_t_zksr", "fetchers/zhongke_b2b/zksr_auto_refresh.py")
    cnt = _run_after_one_transient(503, b'{"code":0,"data":{"list":[{"x":1}]}}')
    res_zksr = zksr.api_request("https://b2badmin.zksr.cn/prod-api/report/list", "tok")
    assert res_zksr == {"code": 0, "data": {"list": [{"x": 1}]}}
    assert cnt() == 2
    assert zksr.number_value({"qty": "1,200箱"}, "qty") == pytest.approx(1200.0)
    monkeypatch.setattr(request, "urlopen", lambda *_a, **_kw: _FakeResponse(b"[]", status=200))
    assert zksr.login("u", "p") is None  # non-dict guard

    # 7) 助航 ERP
    zh = _load_mod("_t_zh", "fetchers/zhuhang/zhuhang_auto_refresh.py")
    assert zh.fmt_num("¥1,200.50元") == "1200.5"
    cli_zh = zh.ZhuhangClient("https://erp.zhuhang.example", "u", "p")
    zh_calls = 0

    def _fake_zh_open(*_a: object, **_kw: object) -> _FakeResponse:
        nonlocal zh_calls
        zh_calls += 1
        if zh_calls == 1:
            raise _http_err("https://erp.zhuhang.example/report", 503, b"wait")
        return _FakeResponse(b'{"ok":true}', status=200)

    monkeypatch.setattr(cli_zh.opener, "open", _fake_zh_open)
    assert cli_zh.get("/report") == '{"ok":true}'
    assert zh_calls == 2


def test_fetchers_ruff_static_gate_passes() -> None:
    res = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--select", "F,E9,B", "fetchers"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stdout or res.stderr
