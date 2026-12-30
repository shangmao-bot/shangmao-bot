"""跨平台桌面快捷方式（啄客 Logo + 本地联网智能入口 HTML）单元测试。"""

from __future__ import annotations

import argparse
import json
import os
import re
import struct
import subprocess
import sys
import webbrowser
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from shangmao.auth import qr_login, service
from shangmao.brand_icons import build_zhuoke_logo_ico, get_zhuoke_logo_png
from shangmao.cli_cmds.admin_ops import _run_open_cockpit_cmd
from shangmao.desktop_shortcut import (
    DEFAULT_SHORTCUT_NAME,
    ShortcutError,
    build_target_urls,
    create_cockpit_shortcut,
    render_launcher_html,
    sanitize_shortcut_name,
    should_auto_create_shortcut,
)

ROOT = Path(__file__).resolve().parents[2]


def test_brand_icons_png_and_ico_structure() -> None:
    """内嵌多分辨率 PNG 与 Windows .ico 容器字节结构合法且无二进制仓库依赖。"""
    for sz in (16, 32, 48, 64, 256):
        png = get_zhuoke_logo_png(sz)
        assert png[:8] == b"\x89PNG\r\n\x1a\n"
        width, height = struct.unpack(">II", png[16:24])
        assert (width, height) == (sz, sz)

    with pytest.raises(ValueError, match="不支持的图标尺寸"):
        get_zhuoke_logo_png(999)

    ico = build_zhuoke_logo_ico()
    reserved, ico_type, count = struct.unpack("<HHH", ico[:6])
    assert (reserved, ico_type, count) == (0, 1, 5)
    seen_dims: list[int] = []
    for idx in range(count):
        base = 6 + idx * 16
        w, h, _cc, _res, planes, bpp, size, offset = struct.unpack(
            "<BBBBHHII", ico[base : base + 16]
        )
        dim = 256 if w == 0 else w
        assert h == w
        assert planes == 1
        assert bpp == 32
        payload = ico[offset : offset + size]
        assert payload[:8] == b"\x89PNG\r\n\x1a\n"
        seen_dims.append(dim)
    assert seen_dims == [16, 32, 48, 64, 256]


def test_build_target_urls_validation_and_safety() -> None:
    """校验目标 URL 规范化，拒绝危险协议、凭据嵌入与控制字符注入。"""
    url, origin, probe, port = build_target_urls(host="127.0.0.1", port=8000, route="/cockpit")
    assert url == "http://127.0.0.1:8000/cockpit"
    assert origin == "http://127.0.0.1:8000"
    assert probe == "http://127.0.0.1:8000/static/brand/logo-favicon.svg"
    assert port == 8000

    # 0.0.0.0 与 :: 统一归一回环 127.0.0.1，避免 Windows 浏览器无法打开 0.0.0.0
    assert build_target_urls(host="0.0.0.0", port=8080)[0] == "http://127.0.0.1:8080/cockpit"
    assert build_target_urls(host="::1", port=8080)[0] == "http://[::1]:8080/cockpit"
    assert (
        build_target_urls(host="192.168.1.25", port=8011, route="v2")[0]
        == "http://192.168.1.25:8011/v2"
    )

    custom_url, custom_origin, custom_probe, custom_port = build_target_urls(
        target_url="https://bi.example.com:8443/cockpit"
    )
    assert custom_url == "https://bi.example.com:8443/cockpit"
    assert custom_origin == "https://bi.example.com:8443"
    assert custom_probe == "https://bi.example.com:8443/static/brand/logo-favicon.svg"
    assert custom_port == 8443

    for bad_kwargs in (
        {"target_url": "javascript:alert(1)"},
        {"target_url": "file:///etc/passwd"},
        {"target_url": "http://boss:secret@127.0.0.1:8000/cockpit"},
        {"target_url": "http://127.0.0.1:8000/cockpit\r\nIconFile=evil"},
        {"host": "127.0.0.1", "port": 0},
        {"host": "127.0.0.1", "port": 70000},
        {"host": "127.0.0.1", "port": 8000, "route": "//evil.example/x"},
        {"host": "bad host/path", "port": 8000},
    ):
        with pytest.raises(ShortcutError):
            build_target_urls(**bad_kwargs)  # type: ignore[arg-type]


def test_sanitize_shortcut_name() -> None:
    assert sanitize_shortcut_name(None) == DEFAULT_SHORTCUT_NAME
    assert sanitize_shortcut_name("  ") == DEFAULT_SHORTCUT_NAME
    assert sanitize_shortcut_name("啄客AI看板.html") == "啄客AI看板"
    assert sanitize_shortcut_name("啄客AI看板.url") == "啄客AI看板"
    assert sanitize_shortcut_name("CON") == DEFAULT_SHORTCUT_NAME
    cleaned = sanitize_shortcut_name("../财务:看板*?2026..")
    assert "/" not in cleaned
    assert "\\" not in cleaned
    assert ".." not in cleaned
    assert ":" not in cleaned


def test_render_launcher_html_embeds_logo_and_escapes_script() -> None:
    """智能入口页内嵌啄客 Logo、零外链 CDN、无凭据泄露，并阻断 </script> 闭合注入。"""
    doc = render_launcher_html(
        target_url="http://127.0.0.1:8012/cockpit?tab=</script><script>alert(1)</script>",
        probe_url="http://127.0.0.1:8012/static/brand/logo-favicon.svg",
        origin="http://127.0.0.1:8012",
        port=8012,
        title="啄客<测试>看板",
        platform_name="darwin",
    )
    assert "data:image/svg+xml;base64," in doc
    assert "<svg " in doc
    assert "啄客&lt;测试&gt;看板" in doc
    assert "</script><script>alert(1)</script>" not in doc
    assert "http://127.0.0.1:8012/static/brand/logo-favicon.svg" in doc
    assert "window.location.replace(CONFIG.targetUrl)" in doc
    # 不允许引入外网 CDN 资源（仅允许本机服务地址与 SVG XML 命名空间声明）
    external_urls = [
        u
        for u in re.findall(r"https?://[^\s\"'<>]+", doc)
        if u != "http://www.w3.org/2000/svg"
    ]
    assert external_urls
    assert all(u.startswith("http://127.0.0.1:8012") for u in external_urls)


def test_create_shortcut_windows_url_zero_com_and_ico(tmp_path: Path) -> None:
    """Windows 默认生成零 COM 纯文本 .url，桌面绑定啄客 .ico，指向实例内智能 HTML。"""
    desktop = tmp_path / "Desktop"
    cfg = tmp_path / "shangmao_home"
    desktop.mkdir()

    res = create_cockpit_shortcut(
        port=8008,
        output_dir=desktop,
        config_dir=cfg,
        platform_name="win32",
    )
    assert res.ok is True
    assert res.shortcut_format == "url"
    assert res.icon_applied is True
    assert res.shortcut_path == desktop / "啄客AI看板.url"
    assert res.launcher_html_path == cfg / "shortcuts" / "zhuoke-cockpit.html"
    assert res.icon_path == cfg / "shortcuts" / "zhuoke-logo.ico"
    assert res.shortcut_path.is_file()
    assert res.launcher_html_path.is_file()
    assert res.icon_path.is_file()

    raw_url = res.shortcut_path.read_bytes()
    assert b"\r\n" in raw_url
    text_url = raw_url.decode("utf-8")
    assert "[InternetShortcut]" in text_url
    assert f"URL={res.launcher_html_path.resolve().as_uri()}" in text_url
    assert "IconIndex=0" in text_url
    assert "zhuoke-logo.ico" in text_url

    html_txt = res.launcher_html_path.read_text(encoding="utf-8")
    assert "http://127.0.0.1:8008/cockpit" in html_txt
    assert "windows-local.ps1 -Action Start -WebPort 8008" in html_txt

    # 第二个自定义名称不覆盖默认底层 HTML
    res2 = create_cockpit_shortcut(
        port=8009,
        name="财务看板",
        output_dir=desktop,
        config_dir=cfg,
        platform_name="win32",
    )
    assert res2.shortcut_path == desktop / "财务看板.url"
    assert res2.launcher_html_path != res.launcher_html_path

    # 显式 --no-icon 不写 IconFile
    res_no_icon = create_cockpit_shortcut(
        port=8008,
        name="无图标测试",
        output_dir=desktop,
        config_dir=cfg,
        apply_icon=False,
        platform_name="win32",
    )
    assert res_no_icon.icon_applied is False
    assert "IconFile=" not in res_no_icon.shortcut_path.read_text(encoding="utf-8")

    # 显式 --format html 输出纯 HTML 文件并如实提示图标限制
    res_html = create_cockpit_shortcut(
        port=8008,
        name="纯网页",
        output_dir=desktop,
        config_dir=cfg,
        shortcut_format="html",
        platform_name="win32",
    )
    assert res_html.shortcut_path == desktop / "纯网页.html"
    assert res_html.shortcut_format == "html"
    assert res_html.icon_applied is False


def test_create_shortcut_macos_html_and_icon_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """macOS 直接生成 .html 并通过 osascript argv 写啄客自定义图标，异常时优雅降级。"""
    import shangmao.desktop_shortcut as ds

    desktop = tmp_path / "Desktop"
    cfg = tmp_path / "shangmao_home"
    desktop.mkdir()

    calls: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kw: object) -> SimpleNamespace:
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="OK\n", stderr="")

    monkeypatch.setattr(ds.shutil, "which", lambda _name: "/usr/bin/osascript")
    monkeypatch.setattr(ds.subprocess, "run", _fake_run)

    res = create_cockpit_shortcut(
        port=8000,
        output_dir=desktop,
        config_dir=cfg,
        platform_name="darwin",
    )
    assert res.ok is True
    assert res.shortcut_format == "html"
    assert res.shortcut_path == desktop / "啄客AI看板.html"
    assert res.launcher_html_path == res.shortcut_path
    assert res.icon_applied is True
    assert res.icon_path == cfg / "shortcuts" / "zhuoke-logo.png"
    assert len(calls) == 1
    assert calls[0][0] == "/usr/bin/osascript"
    assert calls[0][-2] == str(res.icon_path)
    assert calls[0][-1] == str(res.shortcut_path)

    # 模拟 osascript 失败：不中断安装流程，优雅降级
    monkeypatch.setattr(
        ds.subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(returncode=1, stdout="", stderr="no GUI session"),
    )
    res_fail = create_cockpit_shortcut(
        port=8000,
        output_dir=desktop,
        config_dir=cfg,
        platform_name="darwin",
    )
    assert res_fail.ok is True
    assert res_fail.icon_applied is False
    assert res_fail.shortcut_path.is_file()


def test_create_shortcut_host_platform_real_output(tmp_path: Path) -> None:
    """在当前宿主机真实执行快捷方式落盘，验证跨平台产物与系统图标行为。"""
    desktop = tmp_path / "Desktop"
    cfg = tmp_path / "shangmao_home"
    desktop.mkdir()
    res = create_cockpit_shortcut(port=8000, output_dir=desktop, config_dir=cfg)
    assert res.ok is True
    assert res.shortcut_path.is_file()
    assert res.launcher_html_path.is_file()
    assert "http://127.0.0.1:8000/cockpit" in res.launcher_html_path.read_text(encoding="utf-8")

    if sys.platform == "darwin":
        assert res.shortcut_format == "html"
        assert res.icon_applied is True
        xa = subprocess.run(
            ["xattr", str(res.shortcut_path)],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        attrs = set(xa.stdout.splitlines())
        assert "com.apple.FinderInfo" in attrs
        assert "com.apple.ResourceFork" in attrs
    elif sys.platform == "win32":
        assert res.shortcut_format == "url"
        assert res.icon_applied is True
        assert res.icon_path is not None
        assert res.icon_path.is_file()
        shortcut_txt = res.shortcut_path.read_text(encoding="utf-8", errors="ignore")
        assert "[InternetShortcut]" in shortcut_txt
    else:
        assert res.shortcut_format == "html"
        assert res.icon_path is not None
        assert res.icon_path.is_file()


def test_create_shortcut_linux_html_and_desktop(tmp_path: Path) -> None:
    desktop = tmp_path / "Desktop"
    cfg = tmp_path / "shangmao_home"
    desktop.mkdir()

    res_html = create_cockpit_shortcut(
        port=8000, output_dir=desktop, config_dir=cfg, platform_name="linux"
    )
    assert res_html.shortcut_path == desktop / "啄客AI看板.html"
    assert res_html.shortcut_format == "html"

    res_desk = create_cockpit_shortcut(
        port=8000,
        output_dir=desktop,
        config_dir=cfg,
        shortcut_format="desktop",
        platform_name="linux",
    )
    assert res_desk.shortcut_path == desktop / "啄客AI看板.desktop"
    assert res_desk.icon_applied is True
    content = res_desk.shortcut_path.read_text(encoding="utf-8")
    assert "[Desktop Entry]" in content
    assert "Exec=xdg-open file://" in content
    assert "zhuoke-logo.png" in content


def test_should_auto_create_shortcut_guards(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # pytest 环境下未传显式目录时自动跳过，避免污染真实桌面
    assert should_auto_create_shortcut() is False
    assert should_auto_create_shortcut(explicit_output_dir=tmp_path) is True
    assert should_auto_create_shortcut(no_shortcut=True, explicit_output_dir=tmp_path) is False
    monkeypatch.setenv("SMB_AUTO_SHORTCUT", "0")
    assert should_auto_create_shortcut(explicit_output_dir=tmp_path) is False
    monkeypatch.delenv("SMB_AUTO_SHORTCUT")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("SMB_ENVIRONMENT", raising=False)
    assert should_auto_create_shortcut() is True


def test_cli_create_shortcut_and_open_cockpit_auto_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """验证 `smb create-shortcut` 无库独立运行，以及 `smb open-cockpit` 自动生成且零票据泄露。"""
    out_dir = tmp_path / "desk"
    cfg_dir = tmp_path / "cfg"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "shangmao.cli",
            "--config-dir",
            str(cfg_dir),
            "create-shortcut",
            "--port",
            "8015",
            "--output-dir",
            str(out_dir),
            "--no-icon",
            "--json",
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["target_url"] == "http://127.0.0.1:8015/cockpit"
    assert Path(data["shortcut_path"]).is_file()
    assert Path(data["launcher_html_path"]).is_file()

    # 验证 open-cockpit 自动生成快捷方式且绝不把一次性票据写进快捷方式
    monkeypatch.setattr(
        httpx, "get", Mock(return_value=httpx.Response(200, json={"status": "ready"}))
    )
    account = {
        "tenant_id": "test",
        "username": "boss",
        "user_pk": 1,
        "display_name": "老板",
        "role": "boss",
        "created": False,
    }
    ticket = SimpleNamespace(
        raw_token="fake-secret-ticket-999", ttl_seconds=60, expires_at=datetime.now(UTC)
    )
    monkeypatch.setattr(service, "ensure_local_boss_account", Mock(return_value=account))
    monkeypatch.setattr(qr_login, "issue_qr_ticket", Mock(return_value=ticket))
    browser = Mock(return_value=True)
    monkeypatch.setattr(webbrowser, "open", browser)
    monkeypatch.setattr(os, "startfile", browser, raising=False)

    sc_dir = tmp_path / "auto_desk"
    args = argparse.Namespace(
        host="127.0.0.1",
        port=18079,
        config_dir=cfg_dir,
        tenant="test",
        ttl=60,
        shortcut_dir=sc_dir,
        shortcut_name="啄客AI看板",
        no_shortcut=False,
    )
    assert _run_open_cockpit_cmd(args, argparse.ArgumentParser()) == 0
    captured = capsys.readouterr()
    assert ticket.raw_token not in captured.out + captured.err
    assert "已生成桌面快捷方式（啄客 Logo）" in captured.out
    generated_files = list(sc_dir.iterdir())
    assert len(generated_files) == 1
    assert ticket.raw_token not in generated_files[0].read_text(encoding="utf-8", errors="ignore")

    # --no-shortcut 跳过生成
    sc_dir_skip = tmp_path / "skip_desk"
    args_skip = argparse.Namespace(
        host="127.0.0.1",
        port=18079,
        config_dir=cfg_dir,
        tenant="test",
        ttl=60,
        shortcut_dir=sc_dir_skip,
        no_shortcut=True,
    )
    assert _run_open_cockpit_cmd(args_skip, argparse.ArgumentParser()) == 0
    assert not sc_dir_skip.exists()


def test_windows_local_script_and_workbuddy_guides_wire_shortcut() -> None:
    """确认 Windows 安装脚本（零 COM + UTF-8 BOM）与 WorkBuddy 引导文档均已接通。"""
    ps_bytes = (ROOT / "scripts/windows-local.ps1").read_bytes()
    assert ps_bytes.startswith(b"\xef\xbb\xbf")
    ps_text = ps_bytes.decode("utf-8-sig")
    assert "ComObject" not in ps_text
    assert "create-shortcut --port $WebPort" in ps_text
    assert "[switch]$NoShortcut" in ps_text

    # 发布构建会将两份公开入口从 docs/ 映射到包根目录。
    internal_tree = (ROOT / "scripts/build_public_tree.py").is_file()
    for rel in (
        "啄客AI_项目说明与AI自动部署指南.md",
        "START_HERE.md",
        "docs/public-agents.md" if internal_tree else "AGENTS.md",
        "docs/public-claude.md" if internal_tree else "CLAUDE.md",
    ):
        txt = (ROOT / rel).read_text(encoding="utf-8")
        assert "create-shortcut" in txt, rel
        assert "啄客 Logo" in txt or "啄客图标" in txt, rel
