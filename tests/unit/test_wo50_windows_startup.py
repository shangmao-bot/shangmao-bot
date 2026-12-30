"""Windows 安装引导与看板启动回归。只使用合成响应，不连接实际服务。"""

from __future__ import annotations

import argparse
import os
import webbrowser
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from shangmao.auth import qr_login, service
from shangmao.cli_cmds.admin_ops import _run_open_cockpit_cmd

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    ("response", "hint"),
    [
        (httpx.Response(503, json={"database": "unavailable"}), "smb db start"),
        (httpx.Response(503, json={"database": "ok", "migrations": "missing"}), "smb db upgrade"),
        (httpx.Response(200, json={"status": "ok"}), "未就绪"),
        (httpx.Response(200, text="Other server"), "响应无效"),
    ],
)
def test_open_cockpit_refuses_before_creating_account(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    response: httpx.Response,
    hint: str,
) -> None:
    probe = Mock(return_value=response)
    account, ticket = Mock(), Mock()
    monkeypatch.setattr(httpx, "get", probe)
    monkeypatch.setattr(service, "ensure_local_boss_account", account)
    monkeypatch.setattr(qr_login, "issue_qr_ticket", ticket)
    args = argparse.Namespace(host="127.0.0.1", port=18079)
    with pytest.raises(SystemExit) as err:
        _run_open_cockpit_cmd(args, argparse.ArgumentParser())
    assert err.value.code == 2
    assert hint in capsys.readouterr().err
    probe.assert_called_once_with("http://127.0.0.1:18079/readyz", trust_env=False, timeout=3)
    account.assert_not_called()
    ticket.assert_not_called()


def test_ready_cockpit_opens_without_printing_ticket(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setattr(
        httpx, "get", Mock(return_value=httpx.Response(200, json={"status": "ready"}))
    )
    account = {
        "tenant_id": "test",
        "username": "boss",
        "user_pk": 1,
        "display_name": "老板",
        "role": "boss",
        "created": True,
    }
    ticket = SimpleNamespace(
        raw_token="fake-synthetic-ticket", ttl_seconds=60, expires_at=datetime.now(UTC)
    )
    monkeypatch.setattr(service, "ensure_local_boss_account", Mock(return_value=account))
    monkeypatch.setattr(qr_login, "issue_qr_ticket", Mock(return_value=ticket))
    browser = Mock(return_value=True)
    monkeypatch.setattr(webbrowser, "open", browser)
    monkeypatch.setattr(os, "startfile", browser, raising=False)
    args = argparse.Namespace(
        host="127.0.0.1", port=18079, config_dir=tmp_path, tenant="test", ttl=60
    )
    assert _run_open_cockpit_cmd(args, argparse.ArgumentParser()) == 0
    browser.assert_called_once()
    assert browser.call_args.args[0] == f"http://127.0.0.1:18079/local-enter?t={ticket.raw_token}"
    output = capsys.readouterr()
    assert ticket.raw_token not in output.out + output.err


def test_windows_scripts_compatible_with_workbuddy_and_powershell_51() -> None:
    launcher = (ROOT / "scripts/windows-local.ps1").read_text(encoding="utf-8")
    preflight = (ROOT / "scripts/preflight.ps1").read_text(encoding="utf-8")
    for code in (launcher, preflight):
        assert code.startswith("\ufeff"), "PowerShell 5.1 中文脚本需保留 UTF-8 BOM"
        assert "&&" not in code
        assert "Remove-Item" not in code
    for name in ("PYTHONPATH", "PYTHONHOME", "SMB_DATABASE_URL", "SMB_MIGRATION_DATABASE_URL"):
        assert launcher.index(f"$env:{name} = $null") < launcher.index("uv sync --locked")
    assert launcher.index("db current --json") < launcher.index("Start-Process")
    assert "$revision.up_to_date" in launcher
    assert "'Install','Resume'" in launcher
    assert "$installing -and $installed" in launcher
    assert "db status --json" in launcher
    assert "$db.data_dir" in launcher
    assert launcher.index("connectors validate --all") < launcher.rindex("Invoke-ZhuokeCli db stop")
    assert "-Action Resume" in preflight
    assert "/readyz" in launcher
    assert "-Action Install" in preflight
    assert "-Action Start" in preflight


def test_pg_ctl_start_is_independent_of_windows_console(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from shangmao.db import embedded_pg as pg

    monkeypatch.setenv("SHANGMAO_HOME", str(tmp_path))
    paths = pg.resolve_embedded_pg_paths(is_windows=True, public_root=tmp_path)
    paths.data_dir.mkdir(parents=True)
    (paths.data_dir / "PG_VERSION").write_text("16")
    (paths.data_dir / "postgresql.conf").touch()
    run = Mock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(pg, "_assert_not_root", Mock())
    monkeypatch.setattr(pg, "resolve_embedded_pg_paths", Mock(return_value=paths))
    monkeypatch.setattr(pg, "ensure_pg_binaries", Mock(return_value=("windows-amd64", False)))
    monkeypatch.setattr(pg, "_pg_ctl_is_running", Mock(side_effect=[
        (False, None, None), (True, 1234, 55474),
    ]))
    monkeypatch.setattr(pg, "_port_is_open", Mock(return_value=False))
    monkeypatch.setattr(pg, "_bootstrap_db_and_roles", Mock(return_value=False))
    monkeypatch.setattr(pg, "_resolve_target_params", Mock(
        return_value=("127.0.0.1", 55474, "test", "", ""),
    ))
    monkeypatch.setattr(pg.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(pg.subprocess, "run", run)
    assert pg.start_embedded_pg().running
    assert run.call_args.args[0][-1] == "start"
    assert run.call_args.kwargs["creationflags"] == 0x08000000
