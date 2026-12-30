"""只读白名单拦截测试（独立运行：uv run pytest extract_readonly/tests -v）。

本目录与 tests/ 物理隔离，不导入 src/shangmao/，也不依赖数据库。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from whitelist import (
    EndpointNotWhitelisted,
    WhitelistEntry,
    WhitelistGuard,
    WriteOperationBlocked,
    default_guard,
)


@pytest.fixture
def guard() -> WhitelistGuard:
    return WhitelistGuard([WhitelistEntry("/api/report/list", "报表列表")])


class TestMethodBlocking:
    @pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "post"])
    def test_write_methods_blocked(self, guard: WhitelistGuard, method: str) -> None:
        with pytest.raises(WriteOperationBlocked):
            guard.guard(method, "https://erp.example/api/report/list")

    def test_get_allowed(self, guard: WhitelistGuard) -> None:
        assert guard.guard("GET", "https://erp.example/api/report/list") == "/api/report/list"


class TestPathBlocking:
    @pytest.mark.parametrize(
        "path",
        [
            "/api/order/create",
            "/api/order/update",
            "/api/order/audit",
            "/api/order/submit",
            "/api/order/delete",
            "/api/stock/approve",
            "/api/doc/confirm",
            "/api/data/import",
            "/api/order/新增",
            "/api/order/审核",
            "/api/order/提交",
        ],
    )
    def test_write_keyword_paths_blocked(self, path: str) -> None:
        # 即使把写端点登记进白名单，关键词硬拦截仍然生效
        g = WhitelistGuard([WhitelistEntry("/api/report/list", "报表")])
        with pytest.raises(WriteOperationBlocked):
            g.guard("GET", f"https://erp.example{path}")

    def test_unwhitelisted_path_blocked(self, guard: WhitelistGuard) -> None:
        with pytest.raises(EndpointNotWhitelisted):
            guard.guard("GET", "https://erp.example/api/order/list")

    def test_path_prefix_with_params_allowed(self, guard: WhitelistGuard) -> None:
        path = guard.guard("GET", "https://erp.example/api/report/list?page=1&date=2026-11-25")
        assert path == "/api/report/list"


class TestWhitelistRegistration:
    def test_write_keyword_entry_rejected_at_registration(self) -> None:
        with pytest.raises(ValueError, match="写操作关键词"):
            WhitelistEntry("/api/order/create", "试图登记写端点")

    def test_non_read_verb_rejected(self) -> None:
        with pytest.raises(ValueError, match="只读动词"):
            WhitelistEntry("/api/orders", "缺只读动词")

    def test_empty_whitelist_rejected(self) -> None:
        with pytest.raises(ValueError, match="白名单不能为空"):
            WhitelistGuard([])

    def test_default_guard_is_read_only(self) -> None:
        g = default_guard()
        for entry in g.entries:
            assert entry.path_prefix.startswith("/api/report/")


class TestExporterDryRun:
    def test_dry_run_sends_nothing(self, tmp_path: Path) -> None:
        from exporter import ExportTask, run_export

        rc = run_export(
            "https://erp.example",
            [ExportTask(path="/api/report/list", params={"date": "2026-11-25"})],
            tmp_path,
            dry_run=True,
        )
        assert rc == 0
        assert list(tmp_path.iterdir()) == []  # dry-run 不落任何文件

    def test_dry_run_blocks_bad_endpoint(self, tmp_path: Path) -> None:
        from exporter import ExportTask, run_export

        with pytest.raises((WriteOperationBlocked, EndpointNotWhitelisted)):
            run_export(
                "https://erp.example",
                [ExportTask(path="/api/order/create")],
                tmp_path,
                dry_run=True,
            )

    def test_mask_record_strips_deny_fields(self) -> None:
        from exporter import mask_record

        rec = {"customer": "A", "phone": "13800000000", "amount": "12.5"}
        masked = mask_record(rec, {"phone"})
        assert masked == {"customer": "A", "amount": "12.5"}
