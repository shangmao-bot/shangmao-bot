"""V22-WO-05 单元测试：开源/闭源物理隔离、冻结契约一致与 /radar AGPL 合规。"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from shangmao.api.app import create_app

REPO_ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.unit


def _find_sibling_brain_cloud_repo() -> Path | None:
    env_dir = os.environ.get("SMB_BRAIN_CLOUD_REPO", "").strip()
    if env_dir:
        p = Path(env_dir)
        if p.is_dir():
            return p
    for ancestor_idx in (3, 4):
        if len(Path(__file__).resolve().parents) > ancestor_idx:
            cand = Path(__file__).resolve().parents[ancestor_idx] / "shangmao-brain-cloud"
            if (cand / "contracts" / "remote_brain_v1.schema.json").is_file():
                return cand
    return None


def test_frozen_contract_schema_hash_matches_and_syncs_with_cloud_if_present() -> None:
    contract_dir = REPO_ROOT / "src" / "shangmao" / "remote_brain" / "contracts"
    schema_path = contract_dir / "remote_brain_v1.schema.json"
    sha_path = contract_dir / "remote_brain_v1.sha256"
    assert schema_path.is_file()
    assert sha_path.is_file()

    raw = schema_path.read_bytes()
    parsed = json.loads(raw.decode("utf-8"))
    assert "models" in parsed
    assert "OutletScoringRequest" in parsed["models"]
    assert "ExpertDiagnosisRequest" in parsed["models"]

    canonical = json.dumps(parsed, sort_keys=True, separators=(",", ":")).encode("utf-8")
    actual_sha = hashlib.sha256(canonical).hexdigest()
    recorded_sha = sha_path.read_text(encoding="utf-8").strip().split()[0]
    assert actual_sha == recorded_sha

    # 若本机同时存在闭源私有仓，校验双方冻结契约字节级严格一致
    cloud_repo = _find_sibling_brain_cloud_repo()
    if cloud_repo is not None:
        cloud_schema = (cloud_repo / "contracts" / "remote_brain_v1.schema.json").read_bytes()
        assert cloud_schema == raw
        cloud_parsed = json.loads(cloud_schema.decode("utf-8"))
        cloud_canonical = json.dumps(
            cloud_parsed, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        assert hashlib.sha256(cloud_canonical).hexdigest() == actual_sha


def test_public_surface_scanner_blocks_closed_source_and_tier_b_c_markers(tmp_path: Path) -> None:
    checker = REPO_ROOT / "scripts" / "check_public_surface.py"
    # 使用转义字面量构造样本，确保测试源码本身不触发公开面拦截
    samples = [
        ("matrix.py", 'CFG = "\x77_loc_matrix.yaml"\n'),
        ("affinity.py", 'KEY = "\x63ategory_facility_affinity"\n'),
        ("cap.py", 'CAP = "\x66ormat_suppression_cap"\n'),
        ("slot_dir.py", 'MOD = "\x73lots_tier_b"\n'),
        ("tier_b.py", 'SID = "\x7ahangyu_haiyou_channel_slot"\n'),
        ("tier_c_gn.md", "ref: \x67n_000036\n"),
        ("tier_c_fs.md", "ref: \x66s_000073\n"),
    ]
    for fname, body in samples:
        case_dir = tmp_path / f"leak_{fname}"
        case_dir.mkdir()
        (case_dir / fname).write_text(body, encoding="utf-8")
        res = subprocess.run(
            [sys.executable, str(checker), str(case_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode != 0, f"公开面扫描器未拦截闭源/版权词: {fname}"
        assert fname in res.stdout

    # 当前开源仓 src/ 与 docs/ 保持零闭源泄漏
    for rel in ("src", "docs"):
        res = subprocess.run(
            [sys.executable, str(checker), str(REPO_ROOT / rel)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stdout


def test_radar_page_agpl_footer_and_zero_inline_script_or_innerhtml() -> None:
    app = create_app(local_identity=("t-agpl", "u-agpl", "boss"))
    with TestClient(app) as client:
        resp = client.get("/radar")
    assert resp.status_code == 200
    assert "AGPL-3.0-only" in resp.text
    assert "<!--AGPL_FOOTER-->" not in resp.text
    assert "no-store" in resp.headers.get("cache-control", "")
    assert "script-src 'self'" in resp.headers.get("content-security-policy", "")
    assert "https://cdn" not in resp.text
    assert "<script>" not in resp.text

    radar_js = (
        REPO_ROOT / "src" / "shangmao" / "api" / "static" / "radar" / "radar.js"
    ).read_text(encoding="utf-8")
    assert ".innerHTML" not in radar_js
    assert "eval(" not in radar_js
