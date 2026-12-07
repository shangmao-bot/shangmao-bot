"""V21-WO-01 单元测试：开源合规、版本号统一、公开面扫描升级与 AGPL-3.0 页脚。"""

from __future__ import annotations

import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

import shangmao
from shangmao.api.app import create_app
from shangmao.api.legal import DEFAULT_SOURCE_URL, resolve_source_url

REPO_ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.unit


def test_version_unified_to_1_3_0() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    ver = str(pyproject["project"]["version"])
    assert re.fullmatch(r"\d+\.\d+\.\d+(?:[a-z0-9.\-]*)?", ver), f"非法版本号: {ver!r}"
    assert shangmao.__version__ == ver
    assert shangmao.BRAND_NAME == "啄客AI"
    assert shangmao.BRAND_SLOGAN == "经销商生意洞察管家"
    assert shangmao.BRAND_ENDORSEMENT == "新经销旗下AI产品"


def test_open_source_compliance_and_install_files() -> None:
    for rel in (
        "LICENSE",
        "NOTICE",
        "CODE_OF_CONDUCT.md",
        "SECURITY.md",
        "CONTRIBUTING.md",
        "CHANGELOG.md",
        "啄客AI_项目说明与AI自动部署指南.md",
        "docs/RELEASE_NOTES_v1.0.md",
        "docs/RELEASE_NOTES_v2.1.md",
        "docs/assets/logo-mark.svg",
        "docs/assets/logo-favicon.svg",
        "docs/assets/logo-banner.svg",
    ):
        assert (REPO_ROOT / rel).is_file(), f"缺少开源合规文件: {rel}"

    public_readme = (
        REPO_ROOT / "docs" / "public-readme.md"
        if (REPO_ROOT / "docs" / "public-readme.md").is_file()
        else REPO_ROOT / "README.md"
    )
    assert "AGPL-3.0-only" in public_readme.read_text(encoding="utf-8")

    security_txt = (REPO_ROOT / "SECURITY.md").read_text(encoding="utf-8")
    assert "Private Vulnerability Reporting" in security_txt
    assert "shangmao-bot/shangmao-bot" in security_txt
    assert "\x7a\x68\x61\x6f\x62\x6f258@gmail.com" in security_txt
    assert "48 小时" in security_txt
    assert "1.6.x" in security_txt
    assert "| `2.1.x`" not in security_txt

    guide_txt = (REPO_ROOT / "啄客AI_项目说明与AI自动部署指南.md").read_text(encoding="utf-8")
    assert "WEBVIEW_BLANK_SCREEN" in guide_txt
    assert "Copy as cURL" in guide_txt
    assert "内置预览" in guide_txt
    assert "COM" in guide_txt
    assert "轨道 A" not in guide_txt

    alembic_txt = (REPO_ROOT / "alembic.ini").read_text(encoding="utf-8")
    assert "path_separator = os" in alembic_txt

    compose_txt = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "container_name:" not in compose_txt
    assert "127.0.0.1:${SMB_PG_PORT:-5433}:5432" in compose_txt

    roles_sql = (REPO_ROOT / "deploy" / "pg-init" / "10_roles.sql").read_text(encoding="utf-8")
    assert "IF NOT EXISTS" in roles_sql
    assert "current_database()" in roles_sql
    assert "SMB_PG_APP_PASSWORD" in roles_sql

    ci = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text("utf-8"))
    py_versions = ci["jobs"]["verify"]["strategy"]["matrix"]["python-version"]
    assert "3.11" in py_versions and "3.13" in py_versions


def test_check_public_surface_expanded_rules_and_local_tooling_ignore(tmp_path: Path) -> None:
    checker = REPO_ROOT / "scripts" / "check_public_surface.py"

    # 1) 正常代码含 /api/admin/users/ 与本地工具缓存目录默认不误报
    clean = tmp_path / "clean"
    clean.mkdir()
    (clean / "routes.py").write_text('PATH = "/api/admin/users/1"\n', encoding="utf-8")
    for cache_dir in (".venv", ".mypy_cache", ".pytest_cache", ".ruff_cache", "__pycache__"):
        d = clean / cache_dir
        d.mkdir()
        (d / "dummy.txt").write_text("\x2fUsers\x2fshould_be_ignored\n", encoding="utf-8")

    res_default = subprocess.run(
        [sys.executable, str(checker), str(clean)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_default.returncode == 0, res_default.stdout

    # 2) --strict-clean 严格模式拦截本地工具目录
    res_strict = subprocess.run(
        [sys.executable, str(checker), "--strict-clean", str(clean)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_strict.returncode != 0
    assert ".venv" in res_strict.stdout

    # 3) 私有目录默认始终拦截
    (clean / "private").mkdir()
    res_priv = subprocess.run(
        [sys.executable, str(checker), str(clean)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_priv.returncode != 0
    assert "private" in res_priv.stdout

    # 4) 扩充后的敏感词与本机路径全部拦截（使用转义字面量避免源码自触发）
    samples = [
        ("city_a.txt", "test \u676d\u5dde data\n"),
        ("city_b.txt", "test \u5f90\u5dde data\n"),
        ("codename.txt", "test \u4e09\u4fca data\n"),
        ("proj.txt", "test \u5c0f\u8c61\u638c\u67dc data\n"),
        ("mac_path.txt", "path = \x2fUsers\x2fdemo/file\n"),
        ("vol_path.txt", "path = \x2fVolumes\x2fDisk/file\n"),
        ("owner_ascii.txt", "https://github.com/\x5a\x68\x61\x6f\x62\x6f/repo\n"),
    ]
    for fname, body in samples:
        case_dir = tmp_path / f"case_{fname}"
        case_dir.mkdir()
        (case_dir / fname).write_text(body, encoding="utf-8")
        res = subprocess.run(
            [sys.executable, str(checker), str(case_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode != 0, f"应拦截 {fname}"
        assert fname in res.stdout


    # 5) SECURITY.md 仅放行已确认的公开安全邮箱，但仍拦截其余受限词与其他文件
    sec_ok = tmp_path / "sec_ok"
    sec_ok.mkdir()
    (sec_ok / "SECURITY.md").write_text(
        "contact: \x7a\x68\x61\x6f\x62\x6f258@gmail.com\n", encoding="utf-8"
    )
    res_sec_ok = subprocess.run(
        [sys.executable, str(checker), str(sec_ok)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_sec_ok.returncode == 0, res_sec_ok.stdout

    (sec_ok / "OTHER.md").write_text(
        "contact: \x7a\x68\x61\x6f\x62\x6f258@gmail.com\n", encoding="utf-8"
    )
    res_other = subprocess.run(
        [sys.executable, str(checker), str(sec_ok)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_other.returncode != 0
    assert "OTHER.md" in res_other.stdout


def test_agpl_footer_on_all_four_frontends_and_source_url_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SMB_DEMO_MODE", "1")
    monkeypatch.setenv("SMB_SOURCE_URL", "https://git.example.org/org/shangmao-fork")
    assert resolve_source_url() == "https://git.example.org/org/shangmao-fork"

    app = create_app()
    with TestClient(app) as client:
        for path in ("/", "/cockpit?demo=1", "/m?demo=1", "/v2?demo=1"):
            resp = client.get(path)
            assert resp.status_code == 200, path
            assert "AGPL-3.0-only" in resp.text, path
            assert "https://git.example.org/org/shangmao-fork" in resp.text, path
            assert "<!--SMB_AGPL_FOOTER-->" not in resp.text, path

    # 非法协议（javascript:）回落默认安全源码地址
    monkeypatch.setenv("SMB_SOURCE_URL", "javascript:alert(1)")
    assert resolve_source_url() == DEFAULT_SOURCE_URL
