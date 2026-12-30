"""V21-WO-08 单元测试：核心版本签名检测、wheel 哈希核验、pg_dump 备份前置与失败回滚指引。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest

from shangmao.updater.app_updater import (
    AppUpdateError,
    apply_app_update,
    check_app_update,
    clear_cached_app_update,
    get_cached_app_update,
)
from shangmao.updater.trust import (
    SignatureVerificationError,
    canonical_json_bytes,
    generate_ed25519_keypair,
    sha256_hex,
    sign_ed25519,
)

pytestmark = pytest.mark.unit


def _make_signed_releases_manifest(
    *,
    priv_b64: str,
    key_id: str,
    version: str,
    wheel_bytes: bytes,
    wheel_url: str = "https://releases.shangmao-demo.example/shangmao_bot-2.2.0-py3-none-any.whl",
) -> bytes:
    unsigned = {
        "schema_version": "1.0",
        "generated_at": "2026-12-01T00:00:00Z",
        "key_id": key_id,
        "latest": {
            "version": version,
            "published_at": "2026-12-01T00:00:00Z",
            "changelog": "新增飞书/钉钉长连接双向机器人",
            "release_notes_url": "https://github.com/shangmao-bot/shangmao-bot/releases/tag/v2.2.0",
            "wheel_url": wheel_url,
            "mirror_wheel_url": None,
            "wheel_sha256": sha256_hex(wheel_bytes),
            "min_python": "3.11",
            "requires_migration": True,
            "git_tag": f"v{version}",
        },
    }
    sig = sign_ed25519(canonical_json_bytes(unsigned), priv_b64)
    return json.dumps({**unsigned, "signature": sig}, ensure_ascii=False).encode("utf-8")


def test_check_app_update_signature_cache_and_tamper_rejection() -> None:
    clear_cached_app_update()
    priv, pub = generate_ed25519_keypair()
    wheel_bytes = b"PK\x03\x04synthetic-wheel-payload"
    manifest_bytes = _make_signed_releases_manifest(
        priv_b64=priv, key_id="rel-k1", version="2.2.0", wheel_bytes=wheel_bytes
    )

    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, content=manifest_bytes)
        )
    )
    res = check_app_update(
        manifest_url="https://releases.shangmao-demo.example/releases-manifest.json",
        http_client=client,
        extra_pubkeys={"rel-k1": pub},
        current_version="2.1.0",
    )
    assert res.update_available is True
    assert res.latest_version == "2.2.0"
    assert res.signer_key_id == "rel-k1"
    assert get_cached_app_update() is not None

    # 篡改版本号 -> Ed25519 验签拒绝
    bad_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, content=manifest_bytes.replace(b"2.2.0", b"9.9.9"))
        )
    )
    with pytest.raises(SignatureVerificationError):
        check_app_update(
            manifest_url="https://releases.shangmao-demo.example/releases-manifest.json",
            http_client=bad_client,
            extra_pubkeys={"rel-k1": pub},
            current_version="2.1.0",
        )


def test_apply_app_update_backup_first_hash_check_and_rollback_hints(tmp_path: Path) -> None:
    priv, pub = generate_ed25519_keypair()
    wheel_url = "https://releases.shangmao-demo.example/shangmao_bot-2.2.0-py3-none-any.whl"
    manifest_url = "https://releases.shangmao-demo.example/releases-manifest.json"
    wheel_bytes = b"PK\x03\x04valid-wheel-v220"
    manifest_bytes = _make_signed_releases_manifest(
        priv_b64=priv,
        key_id="rel-k2",
        version="2.2.0",
        wheel_bytes=wheel_bytes,
        wheel_url=wheel_url,
    )

    def _mock_http(tamper_wheel: bool = False) -> httpx.Client:
        blobs = {
            manifest_url: manifest_bytes,
            wheel_url: wheel_bytes + (b"X" if tamper_wheel else b""),
        }
        return httpx.Client(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, content=blobs[str(req.url)])
            )
        )

    # 1) 篡改 wheel 哈希 -> 在动数据库之前直接拒绝
    with pytest.raises(AppUpdateError, match="SHA-256"):
        apply_app_update(
            manifest_url=manifest_url,
            backup_dir=tmp_path / "b1",
            dry_run=True,
            http_client=_mock_http(tamper_wheel=True),
            extra_pubkeys={"rel-k2": pub},
            current_version="2.1.0",
        )

    # 2) dry-run 验签 + 哈希通过，不执行任何命令
    called: list[list[str]] = []

    def _never_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        called.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, b"PGDMP_SYNTH", b"")

    dry_rep = apply_app_update(
        manifest_url=manifest_url,
        backup_dir=tmp_path / "b2",
        dry_run=True,
        http_client=_mock_http(),
        extra_pubkeys={"rel-k2": pub},
        current_version="2.1.0",
        runner=_never_run,
    )
    assert dry_rep.ok is True
    assert dry_rep.status == "dry_run_verified"
    assert called == []

    # 3) 备份失败 -> 立即中止，绝不继续执行 pip / alembic
    def _fail_backup(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        called.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, b"", b"pg_dump connection refused")

    with pytest.raises(AppUpdateError, match="备份失败"):
        apply_app_update(
            manifest_url=manifest_url,
            backup_dir=tmp_path / "b3",
            dry_run=False,
            http_client=_mock_http(),
            extra_pubkeys={"rel-k2": pub},
            current_version="2.1.0",
            runner=_fail_backup,
        )
    assert len(called) == 1
    assert "pg_dump" in " ".join(called[0])

    # 4) 完整升级链路：pg_dump -> pip install --no-deps -> alembic upgrade head -> smb doctor
    called.clear()

    def _ok_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        called.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, b"PGDMP_OK_BYTES", b"")

    ok_rep = apply_app_update(
        manifest_url=manifest_url,
        backup_dir=tmp_path / "b4",
        dry_run=False,
        http_client=_mock_http(),
        extra_pubkeys={"rel-k2": pub},
        current_version="2.1.0",
        runner=_ok_runner,
    )
    assert ok_rep.ok is True
    assert ok_rep.status == "upgraded"
    assert ok_rep.backup is not None
    assert ok_rep.backup.backup_path.is_file()
    assert len(called) == 4
    assert "pg_dump" in " ".join(called[0])
    assert "--no-deps" in called[1]
    assert "alembic" in called[2]
    assert "doctor" in called[3]

    # 5) 迁移步骤失败 -> 返回详细回滚恢复命令（含 pg_restore 备份路径）
    def _fail_alembic(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        if "alembic" in cmd:
            return subprocess.CompletedProcess(cmd, 1, b"", b"migration failed")
        return subprocess.CompletedProcess(cmd, 0, b"PGDMP_OK_BYTES", b"")

    fail_rep = apply_app_update(
        manifest_url=manifest_url,
        backup_dir=tmp_path / "b5",
        dry_run=False,
        http_client=_mock_http(),
        extra_pubkeys={"rel-k2": pub},
        current_version="2.1.0",
        runner=_fail_alembic,
    )
    assert fail_rep.ok is False
    assert fail_rep.status == "failed"
    assert fail_rep.backup is not None
    assert any("pg_restore" in h for h in fail_rep.rollback_hints)
    clear_cached_app_update()
