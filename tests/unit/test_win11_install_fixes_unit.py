"""Windows 11 中文区域与开箱安装回归测试。"""

from __future__ import annotations

import ast
import configparser
from pathlib import Path

from fastapi.testclient import TestClient

from shangmao.api.app import create_app

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_alembic_ini_pure_ascii_and_cp936_safe() -> None:
    """alembic.ini 必须保持纯 ASCII，防止 Alembic 按中文 Windows cp936 解码崩溃。"""
    ini_path = REPO_ROOT / "alembic.ini"
    raw = ini_path.read_bytes()
    raw.decode("ascii")

    parser = configparser.ConfigParser()
    with ini_path.open("r", encoding="cp936") as fh:
        parser.read_file(fh)
    assert parser.get("alembic", "script_location") == "migrations"
    assert parser.get("alembic", "timezone") == "Asia/Shanghai"


def test_src_read_and_write_text_explicit_utf8() -> None:
    """src/shangmao 下所有 Path.read_text/write_text 必须显式指定 encoding。"""
    src_root = REPO_ROOT / "src" / "shangmao"
    missing: list[str] = []
    for py_file in sorted(src_root.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr in {"read_text", "write_text"}:
                kw_names = {kw.arg for kw in node.keywords if kw.arg is not None}
                if "encoding" not in kw_names:
                    missing.append(f"{py_file.relative_to(REPO_ROOT)}:{node.lineno}:{func.attr}")
    assert missing == [], f"发现未显式指定 encoding 的文本读写调用: {missing}"


def test_home_route_returns_200_with_utf8_content() -> None:
    """根路径 / 必须正常读取 home.html 并返回 200。"""
    client = TestClient(create_app())
    resp = client.get("/")
    assert resp.status_code == 200
    assert "啄客AI" in resp.text


def test_preflight_ps1_silence_progress_and_driveinfo_disk_check() -> None:
    """preflight.ps1 需禁用进度 CLIXML 噪声并优先使用 DriveInfo 探测可用磁盘空间。"""
    ps1 = (REPO_ROOT / "scripts" / "preflight.ps1").read_text(encoding="utf-8")
    assert '$ProgressPreference = "SilentlyContinue"' in ps1
    assert "[System.IO.DriveInfo]::new($driveName)" in ps1
