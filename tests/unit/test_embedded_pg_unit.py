"""免 Docker 便携原生 PostgreSQL 16 单元回归测试。"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest

from shangmao.cli import doctor
from shangmao.db.embedded_pg import (
    EMBEDDED_PG_CATALOG,
    PG_VERSION,
    BinarySpec,
    EmbeddedPgError,
    detect_platform_key,
    render_managed_pg_conf_block,
    resolve_embedded_pg_paths,
    unpack_verified_jar_archive,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.unit


def _build_fake_pg_jar(
    out_jar: Path,
    *,
    txz_name: str,
    tar_entries: dict[str, bytes],
) -> tuple[int, str]:
    txz_buf = io.BytesIO()
    with tarfile.open(fileobj=txz_buf, mode="w:xz") as tf:
        for name, data in tar_entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = 0o755
            tf.addfile(info, io.BytesIO(data))
    txz_bytes = txz_buf.getvalue()
    with zipfile.ZipFile(out_jar, "w") as zf:
        zf.writestr(txz_name, txz_bytes)
    raw = out_jar.read_bytes()
    return len(raw), hashlib.sha256(raw).hexdigest().lower()


def test_detect_platform_key_and_catalog_integrity() -> None:
    assert detect_platform_key(system_name="Windows", machine_name="AMD64") == "windows-amd64"
    assert detect_platform_key(system_name="Darwin", machine_name="arm64") == "darwin-arm64v8"
    assert detect_platform_key(system_name="Darwin", machine_name="x86_64") == "darwin-amd64"
    assert detect_platform_key(system_name="Linux", machine_name="x86_64") == "linux-amd64"
    assert detect_platform_key(system_name="Linux", machine_name="aarch64") == "linux-arm64v8"

    with pytest.raises(EmbeddedPgError):
        detect_platform_key(system_name="FreeBSD", machine_name="amd64")

    assert len(EMBEDDED_PG_CATALOG) == 5
    for pkey, spec in EMBEDDED_PG_CATALOG.items():
        assert spec.platform_key == pkey
        assert spec.size_bytes > 10_000_000
        assert re.fullmatch(r"[0-9a-f]{64}", spec.sha256)
        primary, fallback = spec.download_urls
        assert primary.startswith("https://maven.aliyun.com/repository/public/")
        assert fallback.startswith("https://repo1.maven.org/maven2/")
        assert PG_VERSION in primary
        assert PG_VERSION in fallback


def test_unpack_verified_jar_checks_sha256_and_blocks_traversal(tmp_path: Path) -> None:
    jar_ok = tmp_path / "pg-ok.jar"
    txz_name = "postgres-test.txz"
    bin_suffix = ".exe" if shutil.which("cmd.exe") and "\\" in str(tmp_path) else ""
    entries = {
        f"bin/initdb{bin_suffix}": b"initdb",
        f"bin/pg_ctl{bin_suffix}": b"pg_ctl",
        f"bin/postgres{bin_suffix}": b"postgres",
    }
    size, digest = _build_fake_pg_jar(jar_ok, txz_name=txz_name, tar_entries=entries)
    spec = BinarySpec(
        platform_key="test",
        artifact_id="test",
        size_bytes=size,
        sha256=digest,
        inner_txz_name=txz_name,
    )
    rt = tmp_path / "pg-runtime" / PG_VERSION
    unpack_verified_jar_archive(jar_ok, spec, rt, source_label="unit")
    assert (rt / ".installed-ok").read_text(encoding="utf-8").strip() == f"{PG_VERSION}:{digest}"

    bad_spec = BinarySpec(
        platform_key="test",
        artifact_id="test",
        size_bytes=size,
        sha256="0" * 64,
        inner_txz_name=txz_name,
    )
    with pytest.raises(EmbeddedPgError, match="SHA-256"):
        unpack_verified_jar_archive(jar_ok, bad_spec, tmp_path / "bad-rt", source_label="unit")

    jar_evil = tmp_path / "pg-evil.jar"
    e_size, e_digest = _build_fake_pg_jar(
        jar_evil,
        txz_name=txz_name,
        tar_entries={**entries, "../escape.txt": b"pwned"},
    )
    evil_spec = BinarySpec(
        platform_key="test",
        artifact_id="test",
        size_bytes=e_size,
        sha256=e_digest,
        inner_txz_name=txz_name,
    )
    with pytest.raises(EmbeddedPgError, match="路径穿越"):
        unpack_verified_jar_archive(jar_evil, evil_spec, tmp_path / "evil-rt", source_label="unit")


def test_windows_non_ascii_fallback_and_managed_pg_conf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cn_home = tmp_path / "张老板桌面" / ".smb"
    pub = tmp_path / "Public"
    monkeypatch.setenv("SHANGMAO_HOME", str(cn_home))
    paths = resolve_embedded_pg_paths(is_windows=True, public_root=pub)
    assert paths.ascii_fallback_used is True
    assert paths.pg_root.parent == pub / ".shangmao-pg"
    assert paths.socket_dir is None

    win_conf = render_managed_pg_conf_block(port=5445, socket_dir=None)
    assert "listen_addresses = '127.0.0.1'" in win_conf
    assert "port = 5445" in win_conf
    assert "unix_socket_directories = ''" in win_conf

    long_posix = tmp_path / ("long_segment_" * 8) / ".smb"
    monkeypatch.setenv("SHANGMAO_HOME", str(long_posix))
    posix_paths = resolve_embedded_pg_paths(is_windows=False)
    assert posix_paths.socket_dir is not None
    assert len(str(posix_paths.socket_dir).encode("utf-8")) <= 76


def test_doctor_no_longer_fails_on_docker_and_preflight_zero_docker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    monkeypatch.setenv("SHANGMAO_HOME", str(cfg))
    monkeypatch.setenv("SMB_PG_PORT", "59998")
    monkeypatch.delenv("SMB_DATABASE_URL", raising=False)
    monkeypatch.delenv("SMB_MIGRATION_DATABASE_URL", raising=False)

    rc = doctor(config=cfg)
    out = capsys.readouterr().out
    assert rc == 1
    assert "Docker 服务" not in out
    assert "uv run smb db start" in out

    from shangmao.db.embedded_pg import status_embedded_pg

    monkeypatch.setenv("SMB_PG_PORT", "59997")
    monkeypatch.delenv("SMB_DB_PORT", raising=False)
    st = status_embedded_pg(config_dir=cfg)
    assert st.port == 59997

    ps1 = (REPO_ROOT / "scripts" / "preflight.ps1").read_text(encoding="utf-8")
    assert "aliyun_maven_reachable" in ps1
    assert "docker_required = $false" in ps1
    assert "smb db start" in ps1
    assert 'Test-UrlReachable "https://maven.aliyun.com/repository/public/"' not in ps1
    assert (
        "https://maven.aliyun.com/repository/public/io/zonky/test/postgres/"
        "embedded-postgres-binaries-windows-amd64/maven-metadata.xml"
    ) in ps1

    sh_txt = (REPO_ROOT / "scripts" / "preflight.sh").read_text(encoding="utf-8")
    assert "aliyun_maven_reachable" in sh_txt
    assert '"docker_required": false' in sh_txt
    assert "smb db start" in sh_txt
    assert 'probe_url "https://maven.aliyun.com/repository/public/"' not in sh_txt
    assert (
        'probe_url "https://maven.aliyun.com/repository/public/io/zonky/test/postgres/'
        '${PG_MAVEN_ARTIFACT}/maven-metadata.xml"'
    ) in sh_txt
    for artifact in (
        "embedded-postgres-binaries-darwin-arm64v8",
        "embedded-postgres-binaries-darwin-amd64",
        "embedded-postgres-binaries-linux-amd64",
        "embedded-postgres-binaries-linux-arm64v8",
    ):
        assert artifact in sh_txt

    bash = shutil.which("bash")
    if bash:
        script = (REPO_ROOT / "scripts" / "preflight.sh").as_posix()
        if os.path.normcase(bash) == os.path.normcase(
            os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32", "bash.exe")
        ):
            script = f"/mnt/{script[0].lower()}/{script[3:]}"
        res = subprocess.run(
            ["bash", script],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, (res.stdout, res.stderr)
        data: dict[str, Any] = json.loads(res.stdout)
        assert data["database_modes"]["docker_required"] is False
        assert data["database_modes"]["recommended"] == "embedded_pg16"
        assert isinstance(data["network"]["aliyun_maven_reachable"], bool)
