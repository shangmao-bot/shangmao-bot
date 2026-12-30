"""WO-49 回归：中科订单分页（短页收口 / 空页 / 重复单号 / 超额 / 总数变化熔断）。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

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


zk = _load_mod("wo49_zksr_auto_refresh", "fetchers/zhongke_b2b/zksr_auto_refresh.py")


def _patch_io(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """屏蔽落盘与日志：save_csv 只记录文件名，sleep/log 置空。"""
    saved_files: list[str] = []

    def _fake_save_csv(rows: Any, filename: str, fields: Any) -> None:
        saved_files.append(filename)

    monkeypatch.setattr(zk, "save_csv", _fake_save_csv)
    monkeypatch.setattr(zk, "log", lambda *a, **k: None)
    monkeypatch.setattr(zk.time, "sleep", lambda *a, **k: None)
    return saved_files


def _patch_api(monkeypatch: pytest.MonkeyPatch, pages: dict[int, Any]) -> list[dict[str, Any]]:
    """按 POST body 里的 pageNo 返回合成页，并记录每次调用。"""
    calls: list[dict[str, Any]] = []

    def _fake_api_request(
        path: str,
        token: Any,
        method: str = "GET",
        body: Any = None,
        timeout: int = 30,
        **_kw: Any,
    ) -> Any:
        calls.append({"path": path, "method": method, "body": dict(body or {})})
        page = int((body or {}).get("pageNo", 1))
        assert method == "POST", "订单接口必须走 POST（GET 会 500）"
        assert page in pages, f"未预期的第 {page} 页请求"
        return pages[page]

    monkeypatch.setattr(zk, "api_request", _fake_api_request)
    return calls


def test_fetch_orders_short_pages_total3_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """总量 3、页大小 200 语义下按 2+1 短页返回，恰好两页收口、不多翻页。"""
    saved = _patch_io(monkeypatch)
    pages = {
        1: {"code": 0, "data": {"total": 3, "list": [{"orderNo": "A"}, {"orderNo": "B"}]}},
        2: {"code": 0, "data": {"total": 3, "list": [{"orderNo": "C"}]}},
    }
    calls = _patch_api(monkeypatch, pages)

    rows = zk.fetch_orders(None, 30)

    assert [r["orderNo"] for r in rows] == ["A", "B", "C"]
    assert saved == ["orders.csv", "order_items.csv"]
    assert len(calls) == 2, "达到声明总数后不得再翻页"
    assert calls[0]["body"]["pageNo"] == 1
    assert calls[1]["body"]["pageNo"] == 2
    assert calls[0]["body"]["dateType"] == 1
    assert len(calls[0]["body"]["startTime"]) == 10
    assert len(calls[0]["body"]["endTime"]) == 10


def test_fetch_orders_early_empty_page_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """提前空页：声明 3 个只到 2 个就遇到空页，必须阻断入库。"""
    _patch_io(monkeypatch)
    pages = {
        1: {"code": 0, "data": {"total": 3, "list": [{"orderNo": "A"}, {"orderNo": "B"}]}},
        2: {"code": 0, "data": {"total": 3, "list": []}},
    }
    calls = _patch_api(monkeypatch, pages)

    with pytest.raises(RuntimeError, match="订单数不符") as exc_info:
        zk.fetch_orders(None, 30)
    assert "实际取得 2 个唯一订单" in str(exc_info.value)
    assert "声明总数 3" in str(exc_info.value)
    assert "差额 1" in str(exc_info.value)
    assert len(calls) == 2, "空页即停，不得继续请求"


def test_fetch_orders_duplicate_order_no_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """同一页出现重复 orderNo 必须立即熔断。"""
    _patch_io(monkeypatch)
    pages = {
        1: {"code": 0, "data": {"total": 2, "list": [{"orderNo": "A"}, {"orderNo": "A"}]}},
    }
    _patch_api(monkeypatch, pages)

    with pytest.raises(RuntimeError, match="重复") as exc_info:
        zk.fetch_orders(None, 30)
    assert "第 1 页订单缺编号或重复" in str(exc_info.value)
    assert "声明总数 2" in str(exc_info.value)


def test_fetch_orders_rows_exceed_declared_total_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """服务端超额返回：唯一订单数超过声明总数必须阻断。"""
    _patch_io(monkeypatch)
    pages = {
        1: {"code": 0, "data": {"total": 3, "list": [{"orderNo": "A"}, {"orderNo": "B"}]}},
        2: {
            "code": 0,
            "data": {"total": 3, "list": [{"orderNo": "C"}, {"orderNo": "D"}, {"orderNo": "E"}]},
        },
    }
    calls = _patch_api(monkeypatch, pages)

    with pytest.raises(RuntimeError, match="订单数不符") as exc_info:
        zk.fetch_orders(None, 30)
    assert "实际取得 5 个唯一订单" in str(exc_info.value)
    assert "声明总数 3" in str(exc_info.value)
    assert len(calls) == 2


def test_fetch_orders_total_changes_mid_pagination_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """翻页期间声明总数变化必须熔断重抓。"""
    _patch_io(monkeypatch)
    pages = {
        1: {"code": 0, "data": {"total": 3, "list": [{"orderNo": "A"}, {"orderNo": "B"}]}},
        2: {"code": 0, "data": {"total": 4, "list": [{"orderNo": "C"}, {"orderNo": "D"}]}},
    }
    _patch_api(monkeypatch, pages)

    with pytest.raises(RuntimeError, match="订单总数在翻页期间变化") as exc_info:
        zk.fetch_orders(None, 30)
    assert "3 → 4" in str(exc_info.value)


def test_inventory_source_dates_never_come_from_replay_clock() -> None:
    rows = zk.standard_inventory_rows(
        [{"spuId": "P", "stock": 12, "snapshotDate": "2026-11-03"}],
        [{"skuId": "K", "stock": 12}],
    )
    assert rows[0]["stocktake_at"] == ""
    assert rows[0]["data_confidence"] == "partial"
    assert rows[1]["stocktake_at"] == "2026-11-03"
