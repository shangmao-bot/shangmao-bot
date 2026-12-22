"""跨平台啄客AI 本地看板桌面快捷方式生成器（带啄客 Logo 图标，零 COM / 零凭据落盘）。

设计原则：
1. 生成可本地联网连接运行的智能 HTML 入口页：双击后自动探测本地看板服务，
   服务已运行时毫秒级无缝跳入 `/cockpit`；未启动时给出带啄客 Logo 的启动指引并每 3 秒自动重连。
2. 零明文凭据、零会话令牌、零外网 CDN 依赖，可安全放置于老板桌面。
3. 跨平台图标适配：
   - macOS：直接将 `啄客AI看板.html` 落盘到桌面，并用系统自带 `osascript`（AppKit NSWorkspace）
     为该 `.html` 文件写入啄客 Logo 自定义图标，替代访达默认空白网页预览。
   - Windows：在实例目录落盘智能 HTML 入口页与多分辨率 `zhuoke-logo.ico`，在桌面生成纯文本
     `啄客AI看板.url` 快捷方式（绝不使用 `New-Object -ComObject`，100% 兼容 WorkBuddy 沙箱），
     通过 `IconFile` 绑定啄客 Logo 图标并直指本地 HTML 入口页；同时支持 OneDrive 桌面重定向解析。
   - Linux：在桌面生成 `啄客AI看板.html`（可选 `--format desktop` 生成带图标的 `.desktop` 入口）。
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from shangmao.brand_icons import (
    build_zhuoke_logo_ico,
    get_zhuoke_favicon_svg,
    get_zhuoke_logo_png,
    get_zhuoke_mark_svg,
)
from shangmao.instance_env import trusted_instance_dir

DEFAULT_SHORTCUT_NAME = "啄客AI看板"
DEFAULT_COCKPIT_ROUTE = "/cockpit"
_SUPPORTED_FORMATS = ("auto", "html", "url", "desktop")
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
_INVALID_FILENAME_CHARS_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]+')
_CONTROL_OR_SPACE_RE = re.compile(r"[\s\x00-\x1f\x7f]")
_MACOS_SET_ICON_JXA = """
ObjC.import("AppKit");
function run(argv) {
  var iconPath = argv[0];
  var targetPath = argv[1];
  var ws = $.NSWorkspace.sharedWorkspace;
  var img = $.NSImage.alloc.initWithContentsOfFile(iconPath);
  if (!img) { return "ERR_LOAD_ICON"; }
  var ok = ws.setIconForFileOptions(img, targetPath, 0);
  return ok ? "OK" : "ERR_SET_ICON";
}
""".strip()


class ShortcutError(ValueError):
    """桌面快捷方式参数或目标路径不合法时抛出。"""


@dataclass(frozen=True)
class ShortcutResult:
    """桌面快捷方式生成结果（仅含非敏感路径与状态元数据）。"""

    ok: bool
    platform: str
    shortcut_path: Path
    launcher_html_path: Path
    icon_path: Path | None
    icon_applied: bool
    icon_note: str
    target_url: str
    probe_url: str
    shortcut_format: str
    used_desktop: bool

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "platform": self.platform,
            "shortcut_path": str(self.shortcut_path),
            "launcher_html_path": str(self.launcher_html_path),
            "icon_path": str(self.icon_path) if self.icon_path is not None else None,
            "icon_applied": self.icon_applied,
            "icon_note": self.icon_note,
            "target_url": self.target_url,
            "probe_url": self.probe_url,
            "shortcut_format": self.shortcut_format,
            "used_desktop": self.used_desktop,
        }


def should_auto_create_shortcut(
    *,
    no_shortcut: bool = False,
    explicit_output_dir: Path | str | None = None,
) -> bool:
    """判断 `open-cockpit` 等流程是否应自动生成桌面快捷方式。

    测试环境中未显式指定输出目录时自动跳过，避免污染开发者真实桌面。
    """
    if no_shortcut:
        return False
    env_flag = (os.getenv("SMB_AUTO_SHORTCUT") or "").strip().lower()
    if env_flag in {"0", "false", "off", "no"}:
        return False
    if explicit_output_dir is not None:
        return True
    is_test = bool(os.getenv("PYTEST_CURRENT_TEST")) or (
        (os.getenv("SMB_ENVIRONMENT") or "").strip() == "test"
    )
    return not is_test


def sanitize_shortcut_name(raw_name: str | None) -> str:
    """清理桌面快捷方式显示名称，防止路径穿越、非法文件名与保留设备名。"""
    text = (raw_name or "").strip()
    if not text:
        return DEFAULT_SHORTCUT_NAME
    for ext in (".html", ".htm", ".url", ".desktop"):
        if text.lower().endswith(ext):
            text = text[: -len(ext)].strip()
    text = text.replace("..", "")
    text = _INVALID_FILENAME_CHARS_RE.sub("_", text)
    text = text.strip(" .")
    if len(text) > 64:
        text = text[:64].strip(" .")
    if not text or text.upper() in _WINDOWS_RESERVED_NAMES:
        return DEFAULT_SHORTCUT_NAME
    return text


def build_target_urls(
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    route: str = DEFAULT_COCKPIT_ROUTE,
    target_url: str | None = None,
) -> tuple[str, str, str, int]:
    """校验并规范化看板目标地址，返回 `(target_url, origin, probe_url, port)`。

    严禁接受 `javascript:` / `file:` 等危险协议或携带账密 userinfo 的 URL。
    """
    if target_url is not None and target_url.strip():
        raw = target_url.strip()
        if _CONTROL_OR_SPACE_RE.search(raw):
            raise ShortcutError("目标网址不能包含空白或控制字符")
        parsed = urlsplit(raw)
        scheme = parsed.scheme.lower()
        if scheme not in {"http", "https"}:
            raise ShortcutError(f"仅支持 http:// 或 https:// 网址，拒绝协议：{parsed.scheme!r}")
        if not parsed.hostname:
            raise ShortcutError("目标网址缺少有效主机名")
        if parsed.username is not None or parsed.password is not None:
            raise ShortcutError("安全限制：桌面快捷方式网址严禁嵌入账号或密码")
        try:
            parsed_port = parsed.port
        except ValueError as exc:
            raise ShortcutError("目标网址端口号无效") from exc
        resolved_port = parsed_port or (443 if scheme == "https" else 80)
        if resolved_port < 1 or resolved_port > 65535:
            raise ShortcutError(f"端口号超出有效范围（1~65535）：{resolved_port}")
        origin = f"{scheme}://{parsed.netloc}"
        path = parsed.path or DEFAULT_COCKPIT_ROUTE
        if not path.startswith("/"):
            path = f"/{path}"
        if path.startswith("//"):
            raise ShortcutError("目标路径不能以双斜杠开头")
        rebuilt = f"{origin}{path}"
        if parsed.query:
            rebuilt = f"{rebuilt}?{parsed.query}"
        if parsed.fragment:
            rebuilt = f"{rebuilt}#{parsed.fragment}"
        probe_url = f"{origin}/static/brand/logo-favicon.svg"
        return rebuilt, origin, probe_url, resolved_port

    try:
        port_num = int(port)
    except (TypeError, ValueError) as exc:
        raise ShortcutError(f"无效端口号：{port!r}") from exc
    if port_num < 1 or port_num > 65535:
        raise ShortcutError(f"端口号超出有效范围（1~65535）：{port_num}")

    raw_host = (host or "127.0.0.1").strip()
    if raw_host in {"", "0.0.0.0", "::", "[::]"}:
        raw_host = "127.0.0.1"
    if raw_host.startswith("[") and raw_host.endswith("]"):
        raw_host = raw_host[1:-1]
    if (
        not raw_host
        or _CONTROL_OR_SPACE_RE.search(raw_host)
        or any(ch in raw_host for ch in "/\\?#@")
    ):
        raise ShortcutError(f"无效主机地址：{host!r}")
    formatted_host = f"[{raw_host}]" if ":" in raw_host else raw_host

    clean_route = (route or DEFAULT_COCKPIT_ROUTE).strip()
    if not clean_route:
        clean_route = DEFAULT_COCKPIT_ROUTE
    if _CONTROL_OR_SPACE_RE.search(clean_route):
        raise ShortcutError("目标路径不能包含空白或控制字符")
    if not clean_route.startswith("/"):
        clean_route = f"/{clean_route}"
    if clean_route.startswith("//"):
        raise ShortcutError("目标路径不能以双斜杠开头")

    origin = f"http://{formatted_host}:{port_num}"
    resolved = f"{origin}{clean_route}"
    probe_url = f"{origin}/static/brand/logo-favicon.svg"
    return resolved, origin, probe_url, port_num


def _resolve_windows_desktop_dir() -> Path | None:
    """在 Windows 上优先通过 Win32 KnownFolder / 注册表定位真实桌面（兼容 OneDrive 重定向）。"""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        # FOLDERID_Desktop = {B4BFCC3A-DB2C-424C-B029-7FE99A87C641}
        folder_id = _GUID(
            0xB4BFCC3A,
            0xDB2C,
            0x424C,
            (ctypes.c_ubyte * 8)(0xB0, 0x29, 0x7F, 0xE9, 0x9A, 0x87, 0xC6, 0x41),
        )
        windll: Any = getattr(ctypes, "windll", None)
        if windll is None:
            return None
        p_path = ctypes.c_wchar_p()
        hr = windll.shell32.SHGetKnownFolderPath(
            ctypes.byref(folder_id), 0, None, ctypes.byref(p_path)
        )
        try:
            if hr == 0 and p_path.value:
                candidate = Path(p_path.value)
                if candidate.is_dir():
                    return candidate
        finally:
            if p_path.value:
                windll.ole32.CoTaskMemFree(p_path)
    except Exception:
        pass

    try:
        import importlib

        winreg: Any = importlib.import_module("winreg")
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
        ) as key:
            raw_val, _ = winreg.QueryValueEx(key, "Desktop")
        expanded = os.path.expandvars(str(raw_val))
        candidate = Path(expanded)
        if candidate.is_dir():
            return candidate
    except Exception:
        pass
    return None


def _resolve_linux_desktop_dir() -> Path | None:
    """解析 Linux XDG_DESKTOP_DIR 配置，兼容中英文系统桌面目录名。"""
    xdg_cfg = Path(os.getenv("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    dirs_file = xdg_cfg / "user-dirs.dirs"
    if not dirs_file.is_file():
        return None
    try:
        for line in dirs_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.startswith("XDG_DESKTOP_DIR="):
                val = stripped.split("=", 1)[1].strip().strip('"').strip("'")
                val = val.replace("$HOME", str(Path.home()))
                candidate = Path(val)
                if candidate.is_dir():
                    return candidate
    except OSError:
        return None
    return None


def resolve_desktop_dir(*, platform_name: str | None = None) -> Path | None:
    """定位当前用户的真实桌面目录；若不存在返回 None。"""
    plat = platform_name or sys.platform
    if plat == "win32":
        resolved = _resolve_windows_desktop_dir()
        if resolved is not None:
            return resolved
    elif plat.startswith("linux"):
        resolved = _resolve_linux_desktop_dir()
        if resolved is not None:
            return resolved
    fallback = Path.home() / "Desktop"
    return fallback if fallback.is_dir() else None


def render_launcher_html(
    *,
    target_url: str,
    probe_url: str,
    origin: str,
    port: int,
    title: str = DEFAULT_SHORTCUT_NAME,
    platform_name: str | None = None,
) -> str:
    """生成带啄客 Logo 的智能本地联网看板入口 HTML（零外网依赖、零凭据）。"""
    plat = platform_name or sys.platform
    fav_svg = get_zhuoke_favicon_svg()
    mark_svg = get_zhuoke_mark_svg()
    fav_b64 = base64.b64encode(fav_svg.encode("utf-8")).decode("ascii")

    if plat == "win32":
        start_cmd = (
            "powershell -NoProfile -ExecutionPolicy Bypass "
            f"-File .\\scripts\\windows-local.ps1 -Action Start -WebPort {port}"
        )
        platform_label = "Windows"
    else:
        start_cmd = f"uv run smb db start && uv run smb serve --port {port}"
        platform_label = "macOS / Linux"

    open_cmd = f"uv run smb open-cockpit --port {port}"
    workbuddy_phrase = "帮我启动啄客AI本地看板并打开"

    cfg_json = json.dumps(
        {
            "targetUrl": target_url,
            "probeUrl": probe_url,
            "origin": origin,
            "port": port,
            "retryIntervalMs": 3000,
            "probeTimeoutMs": 2200,
            "maxAutoRetries": 200,
        },
        ensure_ascii=False,
    ).replace("</", "<\\/")

    safe_title = html.escape(title)
    safe_target = html.escape(target_url, quote=True)
    safe_origin = html.escape(origin)
    safe_start_cmd = html.escape(start_cmd)
    safe_open_cmd = html.escape(open_cmd)
    safe_wb_phrase = html.escape(workbuddy_phrase)
    safe_plat_label = html.escape(platform_label)

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>{safe_title} · 啄客AI 本地看板入口</title>
  <link rel="icon" type="image/svg+xml" href="data:image/svg+xml;base64,{fav_b64}">
  <noscript><meta http-equiv="refresh" content="1;url={safe_target}"></noscript>
  <style>
    :root {{
      --bg: #f4f6fa;
      --surface: #ffffff;
      --border: #e2e8f0;
      --text: #0f172a;
      --muted: #475569;
      --subtle: #64748b;
      --accent: #de3728;
      --accent-hover: #c52c1e;
      --code-bg: #f8fafc;
      --badge-ok-bg: #ecfdf5;
      --badge-ok-fg: #047857;
      --badge-wait-bg: #fef2f2;
      --badge-wait-fg: #b91c1c;
      --badge-ing-bg: #eff6ff;
      --badge-ing-fg: #1d4ed8;
      --shadow: 0 20px 50px rgba(15, 23, 42, 0.08);
    }}
    @media (prefers-color-scheme: dark) {{
      :root {{
        --bg: #0b0f17;
        --surface: #141a26;
        --border: rgba(255, 255, 255, 0.1);
        --text: #f8fafc;
        --muted: #cbd5e1;
        --subtle: #94a3b8;
        --accent: #e54334;
        --accent-hover: #f05446;
        --code-bg: #0d121c;
        --badge-ok-bg: rgba(16, 185, 129, 0.14);
        --badge-ok-fg: #6ee7b7;
        --badge-wait-bg: rgba(239, 68, 68, 0.14);
        --badge-wait-fg: #fca5a5;
        --badge-ing-bg: rgba(59, 130, 246, 0.16);
        --badge-ing-fg: #93c5fd;
        --shadow: 0 24px 60px rgba(0, 0, 0, 0.45);
      }}
    }}
    * {{ box-sizing: border-box; }}
    html, body {{
      margin: 0;
      padding: 0;
      min-height: 100%;
      font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei",
        "Segoe UI", Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      -webkit-font-smoothing: antialiased;
    }}
    body {{
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 24px 16px;
    }}
    .zk-card {{
      width: 100%;
      max-width: 540px;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 22px;
      padding: 32px 28px 26px;
      box-shadow: var(--shadow);
      text-align: center;
    }}
    .zk-logo-wrap {{
      width: 76px;
      height: 76px;
      margin: 0 auto 16px;
      border-radius: 20px;
      overflow: hidden;
      display: flex;
      align-items: center;
      justify-content: center;
      box-shadow: 0 10px 26px rgba(14, 19, 29, 0.24);
    }}
    .zk-logo-wrap svg {{
      width: 76px;
      height: 76px;
      display: block;
    }}
    .zk-card.is-connecting .zk-logo-wrap {{
      animation: zkPulse 1.6s ease-in-out infinite;
    }}
    @keyframes zkPulse {{
      0%, 100% {{ transform: scale(1); opacity: 1; }}
      50% {{ transform: scale(0.96); opacity: 0.88; }}
    }}
    .zk-badge {{
      display: inline-flex;
      align-items: center;
      gap: 7px;
      padding: 5px 12px;
      border-radius: 999px;
      font-size: 12.5px;
      font-weight: 600;
      background: var(--badge-ing-bg);
      color: var(--badge-ing-fg);
      margin-bottom: 12px;
    }}
    .zk-badge.ok {{
      background: var(--badge-ok-bg);
      color: var(--badge-ok-fg);
    }}
    .zk-badge.offline {{
      background: var(--badge-wait-bg);
      color: var(--badge-wait-fg);
    }}
    .zk-dot {{
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: currentColor;
    }}
    h1 {{
      margin: 0 0 8px;
      font-size: 22px;
      line-height: 1.3;
      letter-spacing: -0.01em;
    }}
    .zk-desc {{
      margin: 0 auto 18px;
      max-width: 440px;
      font-size: 14px;
      line-height: 1.65;
      color: var(--muted);
    }}
    .zk-addr {{
      display: inline-block;
      padding: 4px 10px;
      border-radius: 8px;
      background: var(--code-bg);
      border: 1px solid var(--border);
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 12.5px;
      color: var(--subtle);
      word-break: break-all;
      margin-bottom: 18px;
    }}
    .zk-actions {{
      display: flex;
      gap: 10px;
      justify-content: center;
      flex-wrap: wrap;
      margin-bottom: 10px;
    }}
    .zk-btn {{
      appearance: none;
      border: 1px solid var(--border);
      background: var(--surface);
      color: var(--text);
      font-size: 14px;
      font-weight: 600;
      padding: 10px 18px;
      border-radius: 11px;
      cursor: pointer;
      text-decoration: none;
      transition: background 0.15s ease, border-color 0.15s ease, transform 0.1s ease;
    }}
    .zk-btn:hover {{
      border-color: var(--subtle);
    }}
    .zk-btn:active {{
      transform: translateY(1px);
    }}
    .zk-btn-primary {{
      background: var(--accent);
      border-color: var(--accent);
      color: #ffffff;
    }}
    .zk-btn-primary:hover {{
      background: var(--accent-hover);
      border-color: var(--accent-hover);
    }}
    .zk-guide {{
      margin-top: 20px;
      padding: 16px;
      border-radius: 14px;
      background: var(--code-bg);
      border: 1px solid var(--border);
      text-align: left;
    }}
    .zk-guide.hidden {{
      display: none;
    }}
    .zk-guide-title {{
      font-size: 13.5px;
      font-weight: 700;
      margin: 0 0 10px;
    }}
    .zk-step {{
      margin: 0 0 12px;
      font-size: 13px;
      line-height: 1.6;
      color: var(--muted);
    }}
    .zk-step:last-child {{
      margin-bottom: 0;
    }}
    .zk-cmd-row {{
      display: flex;
      align-items: center;
      gap: 8px;
      margin-top: 6px;
      padding: 8px 10px;
      border-radius: 9px;
      background: var(--surface);
      border: 1px solid var(--border);
    }}
    .zk-cmd-row code {{
      flex: 1;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 12px;
      color: var(--text);
      word-break: normal;
      overflow-wrap: anywhere;
      user-select: all;
    }}
    .zk-copy {{
      flex-shrink: 0;
      border: 1px solid var(--border);
      background: var(--code-bg);
      color: var(--text);
      font-size: 12px;
      padding: 4px 9px;
      border-radius: 7px;
      cursor: pointer;
    }}
    .zk-meta {{
      margin-top: 16px;
      font-size: 12px;
      color: var(--subtle);
    }}
  </style>
</head>
<body>
  <main class="zk-card is-connecting" id="zk-card">
    <div class="zk-logo-wrap" aria-hidden="true">{mark_svg}</div>
    <div class="zk-badge" id="zk-badge">
      <span class="zk-dot" aria-hidden="true"></span>
      <span id="zk-badge-text">正在连接本地看板</span>
    </div>
    <h1 id="zk-title">{safe_title}</h1>
    <p class="zk-desc" id="zk-desc">正在探测本机啄客AI 经营看板服务，连接成功后将自动进入…</p>
    <div class="zk-addr" id="zk-addr">{safe_target}</div>

    <div class="zk-actions">
      <button type="button" class="zk-btn zk-btn-primary" id="btn-retry">立即重新连接</button>
      <a class="zk-btn" id="btn-direct" href="{safe_target}">直接打开看板</a>
    </div>

    <section class="zk-guide hidden" id="zk-guide" aria-label="本地看板启动指引">
      <p class="zk-guide-title">本地看板尚未运行？两种快捷启动方式</p>
      <div class="zk-step">
        <strong>方式 1（推荐）：告诉 WorkBuddy 或您的 AI 助手</strong>
        <div class="zk-cmd-row">
          <code id="cmd-wb">{safe_wb_phrase}</code>
          <button type="button" class="zk-copy" data-copy="cmd-wb">复制</button>
        </div>
      </div>
      <div class="zk-step">
        <strong>方式 2（{safe_plat_label} 终端直接启动）</strong>
        <div class="zk-cmd-row">
          <code id="cmd-cli">{safe_start_cmd}</code>
          <button type="button" class="zk-copy" data-copy="cmd-cli">复制</button>
        </div>
      </div>
      <div class="zk-step">
        若跳转后提示登录且忘记初始密码，可在终端运行 <code>{safe_open_cmd}</code>
        （或让 WorkBuddy 一键免密直达）。
      </div>
    </section>

    <div class="zk-meta" id="zk-meta">本地数据零外传 · 服务地址 {safe_origin}</div>
  </main>

  <script>
  (function () {{
    var CONFIG = {cfg_json};
    var card = document.getElementById("zk-card");
    var badge = document.getElementById("zk-badge");
    var badgeText = document.getElementById("zk-badge-text");
    var desc = document.getElementById("zk-desc");
    var guide = document.getElementById("zk-guide");
    var meta = document.getElementById("zk-meta");
    var retryBtn = document.getElementById("btn-retry");

    var attempts = 0;
    var probing = false;
    var retryTimer = null;

    function clearTimer() {{
      if (retryTimer !== null) {{
        clearTimeout(retryTimer);
        retryTimer = null;
      }}
    }}

    function probeLocalServer(done) {{
      var finished = false;
      var img = new Image();
      var timer = setTimeout(function () {{
        if (finished) return;
        finished = true;
        img.onload = null;
        img.onerror = null;
        done(false);
      }}, CONFIG.probeTimeoutMs || 2200);

      img.onload = function () {{
        if (finished) return;
        finished = true;
        clearTimeout(timer);
        done(true);
      }};
      img.onerror = function () {{
        if (finished) return;
        finished = true;
        clearTimeout(timer);
        done(false);
      }};
      var sep = CONFIG.probeUrl.indexOf("?") >= 0 ? "&" : "?";
      img.src = CONFIG.probeUrl + sep + "_zk_ping=" + String(Date.now());
    }}

    function runCheck(manual) {{
      if (probing) return;
      probing = true;
      clearTimer();
      if (manual) {{
        attempts = 0;
        card.classList.add("is-connecting");
        badge.className = "zk-badge";
        badgeText.textContent = "正在重新连接";
        desc.textContent = "正在检测本地看板服务是否已就绪…";
      }}
      probeLocalServer(function (reachable) {{
        probing = false;
        if (reachable) {{
          card.classList.remove("is-connecting");
          badge.className = "zk-badge ok";
          badgeText.textContent = "连接成功 · 正在进入看板";
          desc.textContent = "已检测到本地啄客AI 服务，正在为您自动跳转…";
          window.location.replace(CONFIG.targetUrl);
          return;
        }}
        attempts += 1;
        card.classList.remove("is-connecting");
        badge.className = "zk-badge offline";
        badgeText.textContent = "本地服务尚未启动";
        desc.textContent =
          "暂时无法连接 " + CONFIG.origin +
          "（重启电脑或关闭服务窗口后需先启动）。启动后本页面会自动进入看板。";
        guide.classList.remove("hidden");
        if (attempts < (CONFIG.maxAutoRetries || 200)) {{
          meta.textContent = "每 3 秒自动重连中（已检测 " + attempts + " 次）· 启动服务后自动跳转";
          retryTimer = setTimeout(
            function () {{ runCheck(false); }},
            CONFIG.retryIntervalMs || 3000
          );
        }} else {{
          meta.textContent = "已暂停自动检测，启动本地服务后点击“立即重新连接”即可进入。";
        }}
      }});
    }}

    retryBtn.addEventListener("click", function () {{
      runCheck(true);
    }});

    var copyBtns = document.querySelectorAll(".zk-copy");
    for (var i = 0; i < copyBtns.length; i += 1) {{
      copyBtns[i].addEventListener("click", function (ev) {{
        var btn = ev.currentTarget;
        var targetId = btn.getAttribute("data-copy");
        var node = targetId ? document.getElementById(targetId) : null;
        if (!node) return;
        var val = node.textContent || "";
        if (navigator.clipboard && navigator.clipboard.writeText) {{
          navigator.clipboard.writeText(val).then(function () {{
            btn.textContent = "已复制";
            setTimeout(function () {{ btn.textContent = "复制"; }}, 1800);
          }}).catch(function () {{
            btn.textContent = "请手动选中";
          }});
        }} else {{
          btn.textContent = "请手动选中";
        }}
      }});
    }}

    runCheck(false);
  }})();
  </script>
</body>
</html>
"""


def _atomic_write_bytes(path: Path, data: bytes, *, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
        with contextlib.suppress(OSError):
            tmp_path.chmod(mode)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _windows_icon_file_path(ico_path: Path) -> str:
    """在 Windows 上尽量返回短路径（8.3）以避免 `.url` ANSI 解析非 ASCII 路径失败。"""
    resolved = str(ico_path.resolve())
    if sys.platform != "win32" or resolved.isascii():
        return resolved
    try:
        import ctypes

        windll: Any = getattr(ctypes, "windll", None)
        if windll is None:
            return resolved
        buf = ctypes.create_unicode_buffer(1024)
        n = windll.kernel32.GetShortPathNameW(resolved, buf, len(buf))
        if 0 < n < len(buf) and buf.value:
            return buf.value
    except Exception:
        pass
    return resolved


def _encode_windows_url_file(content: str, *, platform_name: str) -> bytes:
    """Windows `.url` 为 INI 格式：在真实 Windows 上优先用系统 ANSI（mbcs），兼容中文路径。"""
    if platform_name == "win32" and sys.platform == "win32":
        try:
            return content.encode("mbcs")
        except UnicodeEncodeError:
            pass
    return content.encode("utf-8")


def _notify_windows_shell_refresh(folder: Path) -> None:
    """尽力通知 Windows Explorer 刷新桌面图标缓存（纯 Win32 API，零 COM）。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        windll: Any = getattr(ctypes, "windll", None)
        if windll is None:
            return
        # SHCNE_UPDATEDIR = 0x00001000, SHCNF_PATHW = 0x0005
        windll.shell32.SHChangeNotify(0x00001000, 0x0005, str(folder), None)
    except Exception:
        pass


def _apply_macos_file_icon(target_file: Path, icon_png: Path) -> tuple[bool, str]:
    """通过 macOS 内置 JXA（NSWorkspace.setIcon）直接为 HTML 快捷方式写入啄客 Logo 图标。"""
    osascript = shutil.which("osascript")
    if not osascript:
        return False, "未找到 osascript，已跳过 macOS 访达图标写入"
    try:
        proc = subprocess.run(
            [
                osascript,
                "-l",
                "JavaScript",
                "-e",
                _MACOS_SET_ICON_JXA,
                str(icon_png),
                str(target_file),
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"写入 macOS 文件图标失败（已降级保留快捷方式）：{exc}"
    out = (proc.stdout or "").strip()
    if proc.returncode == 0 and out == "OK":
        return True, "已写入 macOS 啄客 Logo 自定义图标"
    err = (proc.stderr or out or f"exit={proc.returncode}").strip()
    return False, f"未能写入 macOS 文件图标（已降级保留快捷方式）：{err}"


def _launcher_html_filename(clean_name: str) -> str:
    """Windows/Linux 实例内托管的智能 HTML 入口文件名（纯 ASCII，避免路径编码问题）。"""
    if clean_name == DEFAULT_SHORTCUT_NAME:
        return "zhuoke-cockpit.html"
    digest = hashlib.sha256(clean_name.encode("utf-8")).hexdigest()[:8]
    return f"zhuoke-cockpit-{digest}.html"


def _render_linux_desktop_entry(*, name: str, launcher_html: Path, icon_png: Path | None) -> str:
    lines = [
        "[Desktop Entry]",
        "Version=1.0",
        "Type=Application",
        f"Name={name}",
        "Comment=打开本地啄客AI 经营驾驶舱",
        f"Exec=xdg-open {launcher_html.resolve().as_uri()}",
        "Terminal=false",
        "Categories=Office;Finance;Network;",
    ]
    if icon_png is not None:
        lines.append(f"Icon={icon_png.resolve()}")
    return "\n".join(lines) + "\n"


def create_cockpit_shortcut(
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    route: str = DEFAULT_COCKPIT_ROUTE,
    target_url: str | None = None,
    name: str = DEFAULT_SHORTCUT_NAME,
    output_dir: Path | str | None = None,
    config_dir: Path | str | None = None,
    shortcut_format: str = "auto",
    apply_icon: bool = True,
    platform_name: str | None = None,
) -> ShortcutResult:
    """在桌面（或指定目录）生成带啄客 Logo 的本地联网看板网页快捷方式。"""
    plat = platform_name or sys.platform
    fmt = (shortcut_format or "auto").strip().lower()
    if fmt not in _SUPPORTED_FORMATS:
        raise ShortcutError(
            f"不支持的快捷方式格式 {shortcut_format!r}，可选：{', '.join(_SUPPORTED_FORMATS)}"
        )

    resolved_url, origin, probe_url, resolved_port = build_target_urls(
        host=host, port=port, route=route, target_url=target_url
    )
    clean_name = sanitize_shortcut_name(name)
    cfg_path = Path(config_dir) if config_dir is not None else None
    runtime_dir = trusted_instance_dir(cfg_path)
    shortcuts_dir = runtime_dir / "shortcuts"
    shortcuts_dir.mkdir(parents=True, exist_ok=True)

    used_desktop = False
    if output_dir is not None:
        dest_dir = Path(output_dir).expanduser()
        dest_dir.mkdir(parents=True, exist_ok=True)
    else:
        desktop = resolve_desktop_dir(platform_name=plat)
        if desktop is not None:
            dest_dir = desktop
            used_desktop = True
        else:
            dest_dir = shortcuts_dir
            used_desktop = False

    html_content = render_launcher_html(
        target_url=resolved_url,
        probe_url=probe_url,
        origin=origin,
        port=resolved_port,
        title=clean_name,
        platform_name=plat,
    )
    html_bytes = html_content.encode("utf-8")

    # 1) Windows 默认（或显式 --format url）.url 快捷方式（零 COM，桌面直显啄客 .ico 图标）
    if fmt == "url" or (plat == "win32" and fmt == "auto"):
        launcher_html_path = shortcuts_dir / _launcher_html_filename(clean_name)
        _atomic_write_bytes(launcher_html_path, html_bytes)

        icon_path: Path | None = None
        icon_applied = False
        icon_note = "已跳过桌面图标绑定（--no-icon）"
        url_lines = [
            "[InternetShortcut]",
            f"URL={launcher_html_path.resolve().as_uri()}",
        ]
        if apply_icon:
            icon_path = shortcuts_dir / "zhuoke-logo.ico"
            _atomic_write_bytes(icon_path, build_zhuoke_logo_ico())
            win_icon = _windows_icon_file_path(icon_path)
            url_lines.append("IconIndex=0")
            url_lines.append(f"IconFile={win_icon}")
            icon_applied = True
            icon_note = "已绑定 Windows 啄客 Logo 多分辨率 .ico 图标（纯文本 .url，零 COM）"

        shortcut_path = dest_dir / f"{clean_name}.url"
        url_payload = "\r\n".join(url_lines) + "\r\n"
        _atomic_write_bytes(
            shortcut_path, _encode_windows_url_file(url_payload, platform_name=plat)
        )
        _notify_windows_shell_refresh(dest_dir)
        return ShortcutResult(
            ok=True,
            platform=plat,
            shortcut_path=shortcut_path,
            launcher_html_path=launcher_html_path,
            icon_path=icon_path,
            icon_applied=icon_applied,
            icon_note=icon_note,
            target_url=resolved_url,
            probe_url=probe_url,
            shortcut_format="url",
            used_desktop=used_desktop,
        )

    # 2) Linux 显式要求 .desktop 快捷方式
    if fmt == "desktop":
        launcher_html_path = shortcuts_dir / _launcher_html_filename(clean_name)
        _atomic_write_bytes(launcher_html_path, html_bytes)
        icon_path = None
        icon_applied = False
        icon_note = "已跳过桌面图标绑定（--no-icon）"
        if apply_icon:
            icon_path = shortcuts_dir / "zhuoke-logo.png"
            _atomic_write_bytes(icon_path, get_zhuoke_logo_png(256))
            icon_applied = True
            icon_note = "已绑定 Linux .desktop 啄客 Logo 图标"
        shortcut_path = dest_dir / f"{clean_name}.desktop"
        entry = _render_linux_desktop_entry(
            name=clean_name, launcher_html=launcher_html_path, icon_png=icon_path
        )
        _atomic_write_bytes(shortcut_path, entry.encode("utf-8"))
        with contextlib.suppress(OSError):
            shortcut_path.chmod(0o755)
        return ShortcutResult(
            ok=True,
            platform=plat,
            shortcut_path=shortcut_path,
            launcher_html_path=launcher_html_path,
            icon_path=icon_path,
            icon_applied=icon_applied,
            icon_note=icon_note,
            target_url=resolved_url,
            probe_url=probe_url,
            shortcut_format="desktop",
            used_desktop=used_desktop,
        )

    # 3) macOS / Linux / 显式 --format html：直接落盘带内嵌 Favicon 的智能 HTML 文件
    shortcut_path = dest_dir / f"{clean_name}.html"
    _atomic_write_bytes(shortcut_path, html_bytes)

    icon_path = None
    icon_applied = False
    if plat == "darwin":
        if apply_icon:
            icon_path = shortcuts_dir / "zhuoke-logo.png"
            _atomic_write_bytes(icon_path, get_zhuoke_logo_png(256))
            icon_applied, icon_note = _apply_macos_file_icon(shortcut_path, icon_path)
        else:
            icon_note = "已跳过 macOS 文件图标写入（--no-icon）"
    elif plat == "win32":
        icon_note = (
            "已按要求生成纯 .html 文件（Windows 桌面原生 .html 会显示默认浏览器图标，"
            "如需桌面显示啄客 Logo 请使用默认格式）"
        )
    else:
        if apply_icon:
            icon_path = shortcuts_dir / "zhuoke-logo.png"
            _atomic_write_bytes(icon_path, get_zhuoke_logo_png(256))
        icon_note = (
            "已生成智能 HTML 快捷方式（含浏览器标签页啄客 Logo；"
            "Linux 桌面如需图标快捷方式可加 --format desktop）"
        )

    return ShortcutResult(
        ok=True,
        platform=plat,
        shortcut_path=shortcut_path,
        launcher_html_path=shortcut_path,
        icon_path=icon_path,
        icon_applied=icon_applied,
        icon_note=icon_note,
        target_url=resolved_url,
        probe_url=probe_url,
        shortcut_format="html",
        used_desktop=used_desktop,
    )
