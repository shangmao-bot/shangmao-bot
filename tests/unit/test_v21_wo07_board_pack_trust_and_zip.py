"""V21-WO-07 单元测试：Ed25519 验签、Zip Slip / Zip Bomb 拦截、哈希校验与 SSRF 阻断。"""

from __future__ import annotations

import io
import json
import socket
import stat
import zipfile

import pytest

from shangmao.updater.pack_manager import (
    PackInstallError,
    safe_https_fetch_bytes,
    validate_https_source_url,
)
from shangmao.updater.pack_schema import (
    PackValidationError,
    extract_verified_pack_zip,
    is_version_compatible,
    verify_catalog_manifest,
)
from shangmao.updater.trust import (
    SignatureVerificationError,
    canonical_json_bytes,
    generate_ed25519_keypair,
    parse_extra_trusted_pubkeys,
    sha256_hex,
    sign_ed25519,
    verify_ed25519_signature,
)

pytestmark = pytest.mark.unit


def _make_signed_zip(
    *,
    priv_b64: str,
    key_id: str,
    mod_bytes: bytes,
    pack_id: str = "unit-demo-pack",
    version: str = "1.0.0",
    min_app_version: str = "2.1.0",
    tamper_mod: bytes | None = None,
    extra_entries: list[tuple[zipfile.ZipInfo | str, bytes]] | None = None,
) -> bytes:
    manifest_obj = {
        "schema_version": "1.0",
        "pack_id": pack_id,
        "version": version,
        "title": "测试签名看板包",
        "summary": "单元测试合成包",
        "changelog": "初始版本",
        "min_app_version": min_app_version,
        "key_id": key_id,
        "published_at": "2026-12-01T00:00:00Z",
        "modules": [
            {
                "module_key": "unit-demo-board",
                "path": "modules/unit-demo-board.json",
                "requested_roles": ["boss", "admin"],
                "menu_group": "custom",
                "pinned": False,
                "sort_order": 100,
            }
        ],
        "strategy_cards": [],
        "insight_cards": [],
        "files_sha256": {"modules/unit-demo-board.json": sha256_hex(mod_bytes)},
    }
    m_bytes = canonical_json_bytes(manifest_obj)
    sig_b64 = sign_ed25519(m_bytes, priv_b64)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", m_bytes)
        zf.writestr("manifest.sig", sig_b64.encode("ascii"))
        zf.writestr(
            "modules/unit-demo-board.json",
            tamper_mod if tamper_mod is not None else mod_bytes,
        )
        for item_info, data in extra_entries or []:
            zf.writestr(item_info, data)
    return buf.getvalue()


def test_ed25519_trust_fail_closed_and_extra_pubkeys(monkeypatch: pytest.MonkeyPatch) -> None:
    priv, pub = generate_ed25519_keypair()
    payload = b'{"hello":"world"}'
    sig = sign_ed25519(payload, priv)

    # 未登记 key_id 一律拒绝
    with pytest.raises(SignatureVerificationError):
        verify_ed25519_signature(payload, sig, key_id="untrusted-key")

    # 通过 SMB_EXTRA_TRUSTED_PUBKEY 登记后验签通过
    monkeypatch.setenv("SMB_EXTRA_TRUSTED_PUBKEY", f"ent-key-1:{pub}")
    assert parse_extra_trusted_pubkeys() == {"ent-key-1": pub}
    assert verify_ed25519_signature(payload, sig, key_id="ent-key-1") == "ent-key-1"

    # 篡改载荷 1 字节 -> Fail-Closed 拒绝
    with pytest.raises(SignatureVerificationError):
        verify_ed25519_signature(payload + b" ", sig, key_id="ent-key-1")


def test_extract_verified_pack_zip_blocks_tamper_zip_slip_symlink_and_bomb() -> None:
    priv, pub = generate_ed25519_keypair()
    mod_bytes = json.dumps({"schema_version": "1.0", "title": "测试"}).encode("utf-8")

    # 1) 正常签名包校验通过
    good_zip = _make_signed_zip(priv_b64=priv, key_id="k1", mod_bytes=mod_bytes)
    verified = extract_verified_pack_zip(
        good_zip, expected_zip_sha256=sha256_hex(good_zip), extra_pubkeys={"k1": pub}
    )
    assert verified.manifest.pack_id == "unit-demo-pack"
    assert verified.signer_key_id == "k1"

    # 2) 包内模块内容篡改 -> SHA-256 拒绝
    tampered_zip = _make_signed_zip(
        priv_b64=priv, key_id="k1", mod_bytes=mod_bytes, tamper_mod=mod_bytes + b" "
    )
    with pytest.raises(PackValidationError, match="SHA-256"):
        extract_verified_pack_zip(tampered_zip, extra_pubkeys={"k1": pub})

    # 3) Zip Slip 路径遍历拦截
    slip_zip = _make_signed_zip(
        priv_b64=priv,
        key_id="k1",
        mod_bytes=mod_bytes,
        extra_entries=[("../evil.txt", b"pwn")],
    )
    with pytest.raises(PackValidationError, match="Zip Slip"):
        extract_verified_pack_zip(slip_zip, extra_pubkeys={"k1": pub})

    # 4) 符号链接条目拦截
    sym_info = zipfile.ZipInfo("modules/link.json")
    sym_info.create_system = 3
    sym_info.external_attr = (stat.S_IFLNK | 0o777) << 16
    sym_zip = _make_signed_zip(
        priv_b64=priv,
        key_id="k1",
        mod_bytes=mod_bytes,
        extra_entries=[(sym_info, b"/etc/passwd")],
    )
    with pytest.raises(PackValidationError, match="符号链接"):
        extract_verified_pack_zip(sym_zip, extra_pubkeys={"k1": pub})

    # 5) 未登记多余文件拦截
    extra_zip = _make_signed_zip(
        priv_b64=priv,
        key_id="k1",
        mod_bytes=mod_bytes,
        extra_entries=[("modules/unlisted.json", b"{}")],
    )
    with pytest.raises(PackValidationError, match="未登记多余文件"):
        extract_verified_pack_zip(extra_zip, extra_pubkeys={"k1": pub})

    # 6) Zip Bomb 流式解压上限拦截
    big_bytes = b"0" * (200 * 1024)
    bomb_zip = _make_signed_zip(priv_b64=priv, key_id="k1", mod_bytes=big_bytes)
    with pytest.raises(PackValidationError, match="解压总大小超过上限"):
        extract_verified_pack_zip(
            bomb_zip, extra_pubkeys={"k1": pub}, max_uncompressed_bytes=64 * 1024
        )


def test_catalog_manifest_verification_version_compat_and_ssrf_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    priv, pub = generate_ed25519_keypair()
    unsigned = {
        "schema_version": "1.0",
        "generated_at": "2026-12-01T00:00:00Z",
        "key_id": "cat-key",
        "packs": [],
    }
    sig = sign_ed25519(canonical_json_bytes(unsigned), priv)
    raw = json.dumps({**unsigned, "signature": sig}).encode("utf-8")
    cat = verify_catalog_manifest(raw, extra_pubkeys={"cat-key": pub})
    assert cat.key_id == "cat-key"

    with pytest.raises(SignatureVerificationError):
        tampered_cat = raw.replace(b"2026-12-01T00:00:00Z", b"2026-12-01T00:00:01Z")
        verify_catalog_manifest(tampered_cat, extra_pubkeys={"cat-key": pub})

    assert is_version_compatible("2.1.0", "2.1.0") is True
    assert is_version_compatible("2.1.0", "2.2.0") is False

    # URL 校验与防 SSRF
    for bad_url in (
        "http://releases.example.com/packs.json",
        "https://127.0.0.1/packs.json",
        "https://10.0.0.8/packs.json",
        "https://localhost/packs.json",
    ):
        with pytest.raises(PackValidationError):
            validate_https_source_url(bad_url)

    def _fake_private_dns(host: str, port: int, type: int = 0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port))]

    monkeypatch.setattr(socket, "getaddrinfo", _fake_private_dns)
    with pytest.raises(PackInstallError, match=r"SSRF|非公网"):
        safe_https_fetch_bytes("https://evil.example.com/packs.json", max_bytes=1024)
