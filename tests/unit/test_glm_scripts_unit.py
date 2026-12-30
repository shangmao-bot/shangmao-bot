"""scripts/ 关键门禁与签名脚本的离线纯单测（w2-scripts-unit）。"""

from __future__ import annotations

import argparse
import base64
import csv
import importlib.util
import json
import socket
import subprocess
import zipfile
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from shangmao.modules.sensitivity import KNOWN_ROLES
from shangmao.updater.app_updater import verify_releases_manifest
from shangmao.updater.pack_schema import (
    PackValidationError,
    extract_verified_pack_zip,
    verify_catalog_manifest,
)
from shangmao.updater.trust import (
    SignatureVerificationError,
    generate_ed25519_keypair,
    sha256_hex,
    sign_ed25519,
    verify_ed25519_signature,
)

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_script(name: str) -> ModuleType:
    path = REPO_ROOT / "scripts" / name
    if not path.is_file():
        pytest.skip(f"公开仓不含内部脚本: scripts/{name}")
    spec = importlib.util.spec_from_file_location(f"_smb_script_{path.stem}", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_result(
    returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    module = _load_script("check_fetchers_gate.py")
    monkeypatch.setattr(module, "__file__", str(tmp_path / "scripts" / "gate.py"))
    return module


def _make_fetcher(tmp_path: Path, name: str = "erp/demo.py") -> Path:
    target = tmp_path / "fetchers" / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("x = 1\n", encoding="utf-8")
    return target


# ---------------------------------------------------------------- check_fetchers_gate


def test_gate_critical_tags_are_mypy_error_codes() -> None:
    module = _load_script("check_fetchers_gate.py")
    tags = module.CRITICAL_MYPY_TAGS
    assert "[name-defined]" in tags
    assert "[operator]" in tags
    assert "[return-value]" in tags
    assert "[call-arg]" in tags
    assert "[syntax]" in tags


def test_gate_blocks_strict_mypy_error_and_checks_full_ruff(
    gate: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _make_fetcher(tmp_path)
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if "ruff" in cmd:
            return _run_result(0)
        return _run_result(1, stdout="a.py:1: error: Unsupported operand types  [arg-type]\n")

    monkeypatch.setattr(gate.subprocess, "run", fake_run)
    assert gate.main() == 1
    assert len(calls) == 2
    assert "check" in calls[0]
    assert "--disallow-untyped-defs" in calls[1]
    assert "--check-untyped-defs" in calls[1]
    assert "[arg-type]" in capsys.readouterr().err


def test_gate_fails_on_critical_mypy_tag(
    gate: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _make_fetcher(tmp_path)
    monkeypatch.setattr(gate.os, "environ", {"MYPYPATH": "prior"})
    seen_env: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "ruff" in cmd:
            return _run_result(0)
        seen_env.update(kwargs["env"])
        return _run_result(
            1,
            stdout="fetchers/erp/demo.py:3:1: error: Name 'foo' is not defined  [name-defined]\n",
            stderr="warning: stale cache",
        )

    monkeypatch.setattr(gate.subprocess, "run", fake_run)
    assert gate.main() == 1
    assert "[name-defined]" in capsys.readouterr().err
    assert "prior" in seen_env["MYPYPATH"]
    assert str(tmp_path / "fetchers" / "_shared") in seen_env["MYPYPATH"]
    assert gate.subprocess.run is not None


def test_gate_reports_each_mypy_error_line(
    gate: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _make_fetcher(tmp_path, "a/one.py")
    _make_fetcher(tmp_path, "b/two.py")

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "ruff" in cmd:
            return _run_result(0)
        return _run_result(
            1,
            stdout=(
                "x:1: error: bad op [operator]\n"
                "y:2: error: bad ret [return-value]\n"
                "note: info\n"
            ),
        )

    monkeypatch.setattr(gate.subprocess, "run", fake_run)
    assert gate.main() == 1
    err = capsys.readouterr().err
    assert err.count("[operator]") == 2
    assert err.count("[return-value]") == 2
    assert "note: info" not in err


def test_gate_fails_when_no_fetcher_files(
    gate: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise AssertionError("空目录不应调用子进程")

    monkeypatch.setattr(gate.subprocess, "run", fail_run)
    assert gate.main() == 2
    assert "未找到 fetchers" in capsys.readouterr().err


def test_gate_fails_on_ruff_error_without_running_mypy(
    gate: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _make_fetcher(tmp_path)
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return _run_result(1, stdout="F401 unused import\n")

    monkeypatch.setattr(gate.subprocess, "run", fake_run)
    assert gate.main() == 1
    assert len(calls) == 1
    err = capsys.readouterr().err
    assert "ruff check on fetchers/ failed" in err
    assert "F401" in err


def test_gate_pass_prints_summary(
    gate: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _make_fetcher(tmp_path, "a/one.py")
    _make_fetcher(tmp_path, "b/two.py")

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert kwargs["check"] is False
        return _run_result(0)

    monkeypatch.setattr(gate.subprocess, "run", fake_run)
    assert gate.main() == 0
    out = capsys.readouterr().out
    assert out.startswith("PASS")
    assert "2 fetcher files" in out


# ---------------------------------------------------------------- sign_board_pack


@pytest.fixture
def signer() -> Any:
    return _load_script("sign_board_pack.py")


def _make_pack_source(tmp_path: Path, pack_id: str = "demo-pack") -> Path:
    role = sorted(KNOWN_ROLES)[0]
    assert role
    source = tmp_path / pack_id
    (source / "modules").mkdir(parents=True)
    (source / "modules" / "demo-module.json").write_text("{}\n", encoding="utf-8")
    (source / "pack.json").write_text(
        json.dumps(
            {
                "pack_id": pack_id,
                "version": "1.0.0",
                "title": "演示包",
                "summary": "s",
                "modules": [
                    {
                        "module_key": "demo-module",
                        "path": "modules/demo-module.json",
                        "requested_roles": [role],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return source


@pytest.fixture
def keys() -> tuple[str, str]:
    return generate_ed25519_keypair()


def test_sign_keygen_command_prints_keypair(
    signer: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fixed = ("privB64==", "pubB64==")
    monkeypatch.setattr(signer, "generate_ed25519_keypair", lambda: fixed)
    assert signer.main(["keygen"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "private_key_b64": "privB64==",
        "public_key_b64": "pubB64==",
    }


def test_sign_generated_keypair_is_usable(keys: tuple[str, str]) -> None:

    priv, pub = keys
    assert len(base64.b64decode(priv)) == 32
    assert len(base64.b64decode(pub)) == 32
    sig = sign_ed25519(b"payload", priv)
    assert len(base64.b64decode(sig)) == 64
    assert verify_ed25519_signature(b"payload", sig, key_id="k1", extra_pubkeys={"k1": pub}) == "k1"


def test_sign_build_pack_writes_manifest_signature_and_files(
    signer: Any, tmp_path: Path, keys: tuple[str, str]
) -> None:
    priv, pub = keys
    source = _make_pack_source(tmp_path)
    out = signer.build_signed_pack(
        source, tmp_path / "o" / "p.smbpack.zip", private_key_b64=priv, key_id="k1"
    )
    assert out.is_file()
    verified = extract_verified_pack_zip(out.read_bytes(), extra_pubkeys={"k1": pub})
    assert verified.manifest.pack_id == "demo-pack"
    assert verified.manifest.key_id == "k1"
    assert verified.signer_key_id == "k1"
    module_bytes = (source / "modules" / "demo-module.json").read_bytes()
    assert verified.files == {"modules/demo-module.json": module_bytes}
    with zipfile.ZipFile(out) as zf:
        names = zf.namelist()
        assert "manifest.json" in names
        assert "manifest.sig" in names
        assert zf.read("manifest.sig").decode("ascii").strip() == verified.manifest_sig
    assert verified.manifest.files_sha256 == {"modules/demo-module.json": sha256_hex(module_bytes)}


def test_sign_build_pack_rejects_wrong_key(
    signer: Any, tmp_path: Path, keys: tuple[str, str]
) -> None:
    priv, _pub = keys
    _other_priv, other_pub = generate_ed25519_keypair()
    out = signer.build_signed_pack(
        _make_pack_source(tmp_path), tmp_path / "p.zip", private_key_b64=priv, key_id="k1"
    )
    with pytest.raises(SignatureVerificationError, match="校验失败"):
        extract_verified_pack_zip(out.read_bytes(), extra_pubkeys={"k1": other_pub})


def test_sign_build_pack_missing_meta_raises(
    signer: Any, tmp_path: Path, keys: tuple[str, str]
) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(FileNotFoundError, match=r"pack\.json"):
        signer.build_signed_pack(empty, tmp_path / "p.zip", private_key_b64=keys[0], key_id="k1")


def test_sign_tampered_zip_content_is_rejected(
    signer: Any, tmp_path: Path, keys: tuple[str, str]
) -> None:
    priv, pub = keys
    out = signer.build_signed_pack(
        _make_pack_source(tmp_path), tmp_path / "p.zip", private_key_b64=priv, key_id="k1"
    )
    with zipfile.ZipFile(out) as zf:
        manifest = zf.read("manifest.json")
        sig = zf.read("manifest.sig")
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr("manifest.json", manifest)
        zf.writestr("manifest.sig", sig)
        zf.writestr("modules/demo-module.json", '{"tampered": true}')
    with pytest.raises(PackValidationError, match=r"SHA-256|sha256|不一致|哈希"):
        extract_verified_pack_zip(out.read_bytes(), extra_pubkeys={"k1": pub})


def test_sign_tampered_manifest_signature_is_rejected(
    signer: Any, tmp_path: Path, keys: tuple[str, str]
) -> None:
    priv, pub = keys
    out = signer.build_signed_pack(
        _make_pack_source(tmp_path), tmp_path / "p.zip", private_key_b64=priv, key_id="k1"
    )
    with zipfile.ZipFile(out) as zf:
        sig = zf.read("manifest.sig")
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr("manifest.json", b'{"title":"swapped"}')
        zf.writestr("manifest.sig", sig)
    with pytest.raises(PackValidationError):
        extract_verified_pack_zip(out.read_bytes(), extra_pubkeys={"k1": pub})


def test_sign_catalog_verifies_with_matching_public_key(
    signer: Any, tmp_path: Path, keys: tuple[str, str]
) -> None:
    priv, pub = keys
    zip_a = signer.build_signed_pack(
        _make_pack_source(tmp_path, "pack-aaa"),
        tmp_path / "a.smbpack.zip",
        private_key_b64=priv,
        key_id="k1",
    )
    zip_b = signer.build_signed_pack(
        _make_pack_source(tmp_path, "pack-bbb"),
        tmp_path / "b.smbpack.zip",
        private_key_b64=priv,
        key_id="k1",
    )
    out = signer.build_signed_catalog(
        [zip_a, zip_b],
        base_download_url="https://dl.example.com/packs/",
        mirror_base_url="https://m.example.com/packs",
        out_manifest=tmp_path / "cat" / "packs-manifest.json",
        private_key_b64=priv,
        public_key_b64=pub,
        key_id="k1",
    )
    catalog = verify_catalog_manifest(out.read_bytes(), extra_pubkeys={"k1": pub})
    assert [p.pack_id for p in catalog.packs] == ["pack-aaa", "pack-bbb"]
    assert catalog.packs[0].download_url == "https://dl.example.com/packs/a.smbpack.zip"
    assert catalog.packs[1].mirror_download_url == "https://m.example.com/packs/b.smbpack.zip"
    assert catalog.packs[0].size_bytes == zip_a.stat().st_size
    assert catalog.packs[0].sha256 == sha256_hex(zip_a.read_bytes())
    assert sorted(catalog.packs[0].roles_preview) == [sorted(KNOWN_ROLES)[0]]


def test_sign_catalog_without_mirror_and_with_other_key_fails(
    signer: Any, tmp_path: Path, keys: tuple[str, str]
) -> None:
    priv, pub = keys
    zip_a = signer.build_signed_pack(
        _make_pack_source(tmp_path, "pack-aaa"),
        tmp_path / "a.smbpack.zip",
        private_key_b64=priv,
        key_id="k1",
    )
    out = signer.build_signed_catalog(
        [zip_a],
        base_download_url="https://dl.example.com",
        mirror_base_url=None,
        out_manifest=tmp_path / "packs-manifest.json",
        private_key_b64=priv,
        public_key_b64=pub,
        key_id="k1",
    )
    catalog = verify_catalog_manifest(out.read_bytes(), extra_pubkeys={"k1": pub})
    assert catalog.packs[0].mirror_download_url is None
    _oPriv, other_pub = generate_ed25519_keypair()
    with pytest.raises(SignatureVerificationError, match="校验失败"):
        verify_catalog_manifest(out.read_bytes(), extra_pubkeys={"k1": other_pub})


def test_sign_resolve_private_key_requires_env(
    signer: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SMB_TEST_SIGN_KEY", raising=False)
    args = argparse.Namespace(private_key_env="SMB_TEST_SIGN_KEY")
    with pytest.raises(SystemExit, match="SMB_TEST_SIGN_KEY"):
        signer._resolve_private_key(args)
    monkeypatch.setenv("SMB_TEST_SIGN_KEY", "  abc  ")
    assert signer._resolve_private_key(args) == "abc"


def test_sign_build_command_missing_key_exits(
    signer: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("SMB_TEST_SIGN_KEY", raising=False)
    with pytest.raises(SystemExit, match="私钥"):
        signer.main(
            [
                "build",
                str(_make_pack_source(tmp_path)),
                "--out",
                str(tmp_path / "p.zip"),
                "--private-key-env",
                "SMB_TEST_SIGN_KEY",
            ]
        )


def test_sign_build_command_success(
    signer: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    keys: tuple[str, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    priv, _pub = keys
    monkeypatch.setenv("SMB_TEST_SIGN_KEY", priv)
    out = tmp_path / "o" / "p.smbpack.zip"
    code = signer.main(
        [
            "build",
            str(_make_pack_source(tmp_path)),
            "--out",
            str(out),
            "--key-id",
            "k1",
            "--private-key-env",
            "SMB_TEST_SIGN_KEY",
        ]
    )
    assert code == 0
    assert out.is_file()
    assert sha256_hex(out.read_bytes()) in capsys.readouterr().out


def test_sign_release_manifest_roundtrip(
    signer: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, keys: tuple[str, str]
) -> None:
    priv, pub = keys
    monkeypatch.setenv("SMB_TEST_SIGN_KEY", priv)
    wheel = tmp_path / "shangmao_bot-2.1.0-py3-none-any.whl"
    wheel.write_bytes(b"fake-wheel-bytes")
    out = tmp_path / "releases-manifest.json"
    code = signer.main(
        [
            "release-manifest",
            str(wheel),
            "--version",
            "2.1.0",
            "--wheel-url",
            "https://dl.example.com/w.whl",
            "--out",
            str(out),
            "--key-id",
            "k1",
            "--private-key-env",
            "SMB_TEST_SIGN_KEY",
        ]
    )
    assert code == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["latest"]["wheel_sha256"] == sha256_hex(b"fake-wheel-bytes")
    assert data["latest"]["git_tag"] == "v2.1.0"
    manifest, key_id = verify_releases_manifest(out.read_bytes(), extra_pubkeys={"k1": pub})
    assert manifest.latest.wheel_sha256 == sha256_hex(b"fake-wheel-bytes")
    assert key_id == "k1"


# ---------------------------------------------------------------- release_gate


@pytest.fixture
def release() -> Any:
    return _load_script("release_gate.py")


def test_release_reserved_db_names_are_protected(release: Any) -> None:
    reserved = release.RESERVED_DB_NAMES
    assert "postgres" in reserved
    assert "shangmao" in reserved
    assert "shangmao_test" in reserved
    assert isinstance(reserved, frozenset)


@pytest.mark.parametrize("db_name", ["postgres", "shangmao", "shangmao_test", "shangmao_wb_x"])
def test_release_gate_rejects_reserved_db_names(release: Any, tmp_path: Path, db_name: str) -> None:
    with pytest.raises(ValueError, match="受保护"):
        release._run_gate(tmp_path, db_name, keep_unpacked=True, skip_browser=True)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "db_name", ["Bad-Name", "1abc", "a b", "", "a" * 52, "shangmao'; DROP", "中文名"]
)
def test_release_gate_rejects_malformed_db_names(
    release: Any, tmp_path: Path, db_name: str
) -> None:
    with pytest.raises(ValueError, match="--db-name"):
        release._run_gate(tmp_path, db_name, keep_unpacked=True, skip_browser=True)
    assert not list(tmp_path.iterdir())


def test_release_write_csv_roundtrip(release: Any, tmp_path: Path) -> None:
    csv_path = tmp_path / "nested" / "rows.csv"
    release._write_csv(csv_path, ["客户编码", "名称"], [["001", "青禾东店"], ["002", "a,b"]])
    raw = csv_path.read_bytes()
    assert raw.startswith("客户编码,名称".encode())
    assert '"a,b"' in raw.decode("utf-8")
    with csv_path.open(encoding="utf-8", newline="") as f:
        rows = list(csv.reader(f))
    assert rows == [["客户编码", "名称"], ["001", "青禾东店"], ["002", "a,b"]]


def test_release_write_json_roundtrip_and_overwrite(release: Any, tmp_path: Path) -> None:
    target = tmp_path / "nested" / "obj.json"
    release._write_json(target, {"a": 1, "pad": "x" * 200})
    release._write_json(target, {"authorized": True, "名称": "中文"})
    text = target.read_text(encoding="utf-8")
    assert text.endswith("\n")
    assert "中文" in text
    assert json.loads(text) == {"authorized": True, "名称": "中文"}


def test_release_free_port_is_loopback_and_bindable(release: Any) -> None:
    port = release._free_port()
    assert 0 < port < 65536
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", port))
    other = release._free_port()
    assert 0 < other < 65536


def test_release_locate_chromium_is_none_when_candidates_missing(
    release: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(release.Path, "home", lambda: tmp_path / "nohome")
    original_is_file = Path.is_file
    monkeypatch.setattr(
        Path,
        "is_file",
        lambda self: False if "Google Chrome.app" in str(self) else original_is_file(self),
    )
    assert release._locate_chromium_exe() is None


def test_release_locate_chromium_finds_existing_candidate(
    release: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_home = tmp_path / "home"
    exe = (
        fake_home
        / "Library/Caches/ms-playwright/chromium_headless_shell-1228/"
        / "chrome-headless-shell-mac-arm64/chrome-headless-shell"
    )
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    monkeypatch.setattr(release.Path, "home", lambda: fake_home)
    assert release._locate_chromium_exe() == exe


def test_release_psql_runs_docker_command_in_repo_root(
    release: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen["cmd"] = cmd
        seen.update(kwargs)
        return _run_result(0, stdout="  42  \n")

    monkeypatch.setattr(release.subprocess, "run", fake_run)
    assert release._psql("mydb", "SELECT 1;") == "42"
    assert seen["cmd"][:5] == ["docker", "compose", "exec", "-T", "pg"]
    assert "mydb" in seen["cmd"]
    assert "-tAc" in seen["cmd"]
    assert seen["cmd"][-1] == "SELECT 1;"
    assert seen["check"] is True
    assert seen["cwd"] == release.REPO_ROOT


def test_release_psql_propagates_command_failure(
    release: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.CalledProcessError(1, cmd, stderr="no such database")

    monkeypatch.setattr(release.subprocess, "run", fake_run)
    with pytest.raises(subprocess.CalledProcessError, match="docker"):
        release._psql("mydb", "SELECT 1;")


def test_release_default_db_name_passes_validation_then_fails_before_side_effects(
    release: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(release.subprocess, "check_output", None)
    with pytest.raises(TypeError):
        release._run_gate(tmp_path, "shangmao_release_gate", keep_unpacked=True, skip_browser=True)
    assert tmp_path.is_dir()
