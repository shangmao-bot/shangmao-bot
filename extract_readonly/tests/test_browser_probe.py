"""网页只读表头核验探针（独立测试，不接触真实网页或主应用）。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from verify_authorized_views import (
    ALLOWED_VENDOR_HOSTS,
    PROBE_SCRIPT,
    classify_probe_status,
    run_browser_probe,
)


def test_probe_hosts_and_script_exist() -> None:
    assert PROBE_SCRIPT.is_file()
    assert ALLOWED_VENDOR_HOSTS["舟谱"] == ("portal.zhoupudata.com",)
    assert ALLOWED_VENDOR_HOSTS["勤策"] == ("cloud.region2.qince.com",)
    assert "yxd.lakala.com" in ALLOWED_VENDOR_HOSTS["拉卡拉"]
    src = PROBE_SCRIPT.read_text(encoding="utf-8")
    assert "rawRowsSaved: false" in src
    assert "listTaskSpaces" in src
    assert "taskSpace(1)" not in src
    assert "takeOverTaskSpace" not in src
    assert "evaluate(extractViewSummary, {" in src
    assert "account_unverified" in src


def test_classify_probe_states() -> None:
    assert classify_probe_status({"diagnosticStatus": "ok", "renderedPageRows": 20}) == "ok"
    assert (
        classify_probe_status({"diagnosticStatus": "zero_rows_filtered", "renderedPageRows": 0})
        == "zero_rows_filtered"
    )
    assert classify_probe_status({"diagnosticStatus": "unauthorized"}) == "unauthorized"
    assert classify_probe_status({"diagnosticStatus": "no_permission"}) == "no_permission"
    assert classify_probe_status({"diagnosticStatus": "wrong_space"}) == "wrong_space"
    assert classify_probe_status({"diagnosticStatus": "space_ended"}) == "space_ended"
    assert (
        classify_probe_status({"diagnosticStatus": "account_unverified", "accountVerified": False})
        == "account_unverified"
    )
    assert classify_probe_status({}) == "missing_table"


def test_dry_run_supports_space_tab_vendor_account(tmp_path: Path) -> None:
    res = run_browser_probe(
        tmp_path / "receipt.json",
        space_id=4,
        vendor="qince",
        tab="0",
        account="华东演示商贸",
        skip_vendors=["演示跳过系统"],
        dry_run=True,
    )
    assert res["dry_run"] is True
    assert res["space_id"] == 4
    assert res["vendor"] == "qince"
    assert res["tab"] == "0"
    assert res["account"] == "华东演示商贸"
    assert not (tmp_path / "receipt.json").exists()
    assert json.loads(json.dumps(res))["allowed_hosts"]["勤策"] == ["cloud.region2.qince.com"]


def test_list_spaces_parses_stderr(monkeypatch, tmp_path: Path) -> None:
    import types

    import verify_authorized_views as vav

    fake_bin = tmp_path / "ego-browser"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(vav.shutil, "which", lambda _name: str(fake_bin))

    def _fake_run(*_args, **_kwargs):
        payload = {"rawRowsSaved": False, "spaces": [{"spaceId": 4, "ownership": "agent"}]}
        return types.SimpleNamespace(
            returncode=0,
            stdout="",
            stderr="EGO_SPACES_JSON:" + json.dumps(payload) + "\nEGO_PROBE_LISTED:1\n",
        )

    monkeypatch.setattr(vav.subprocess, "run", _fake_run)
    res = vav.run_browser_probe(None, list_spaces=True)
    assert res["spaces"][0]["spaceId"] == 4
