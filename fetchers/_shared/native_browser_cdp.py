#!/usr/bin/env python3
"""独立非无痕系统原生浏览器（Edge / Chrome）+ 本机回环 CDP 只读抓取令牌工具。

设计边界（v1.6.4）：
1. 绝不触碰用户日常浏览器配置目录或扫描 Cookie 数据库，使用独立的 `--user-data-dir` 启动新窗口；
2. 绝不使用无痕模式（--incognito / --inprivate）、绝不使用 --headless 或 --enable-automation；
3. 仅绑定 `127.0.0.1` 随机空闲端口执行只读 `Network.getCookies`（支持 HttpOnly 令牌），
   且在拿到有效令牌、超时或退出时仅终止本函数拉起的子进程，绝不误杀用户日常浏览器；
4. 100% Python 标准库实现，零第三方依赖，全程 DEVNULL 非交互启动，彻底绕开 Windows ConPTY 拦截。
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})


def _sanitize_url(url: str) -> str:
    cleaned = (url or "").strip()
    if not cleaned:
        return ""
    parts = urlsplit(cleaned)
    if parts.scheme and parts.hostname:
        host_part = f"{parts.hostname}:{parts.port}" if parts.port is not None else parts.hostname
        return f"{parts.scheme}://{host_part}{parts.path}"
    return cleaned.split("?", 1)[0].split("#", 1)[0]


def find_system_chromium_browser() -> tuple[str, str] | None:
    """探测本机已安装的原生 Microsoft Edge / Google Chrome 可执行文件。"""
    candidates: list[tuple[str, str]] = []
    if sys.platform == "win32":
        pf86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
        pf = os.environ.get("PROGRAMFILES", r"C:\Program Files")
        lad = os.environ.get("LOCALAPPDATA", "")
        edge_paths = [
            Path(pf86) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        ]
        chrome_paths = [
            Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe",
            Path(pf86) / "Google" / "Chrome" / "Application" / "chrome.exe",
        ]
        if lad:
            edge_paths.append(Path(lad) / "Microsoft" / "Edge" / "Application" / "msedge.exe")
            chrome_paths.append(Path(lad) / "Google" / "Chrome" / "Application" / "chrome.exe")
        for p in edge_paths:
            if p.is_file():
                candidates.append(("msedge", str(p)))
        for exe_name in ("msedge", "msedge.exe"):
            found = shutil.which(exe_name)
            if found:
                candidates.append(("msedge", found))
        for p in chrome_paths:
            if p.is_file():
                candidates.append(("chrome", str(p)))
        for exe_name in ("chrome", "chrome.exe"):
            found = shutil.which(exe_name)
            if found:
                candidates.append(("chrome", found))
    elif sys.platform == "darwin":
        mac_paths = [
            ("chrome", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            ("msedge", "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
            ("chrome", "/Applications/Chromium.app/Contents/MacOS/Chromium"),
        ]
        for kind, raw_p in mac_paths:
            if Path(raw_p).is_file():
                candidates.append((kind, raw_p))
    else:
        for kind, exe_name in (
            ("msedge", "microsoft-edge"),
            ("chrome", "google-chrome"),
            ("chrome", "chromium"),
            ("chrome", "chromium-browser"),
        ):
            found = shutil.which(exe_name)
            if found:
                candidates.append((kind, found))

    for kind, path_str in candidates:
        if path_str:
            return kind, path_str
    return None


def _pick_free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_get_json_loopback(port: int, path: str, timeout: float = 2.0) -> Any:
    url = f"http://127.0.0.1:{port}{path}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, method="GET")
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    return json.loads(raw)


class _CdpWebSocket:
    """仅限本机回环（127.0.0.1 / localhost）的极简 RFC 6455 WebSocket 客户端。"""

    def __init__(self, ws_url: str, *, timeout: float = 3.0) -> None:
        parsed = urlsplit((ws_url or "").strip())
        if parsed.scheme != "ws":
            raise ValueError(f"CDP WebSocket 仅支持 ws:// 协议，拒绝：{parsed.scheme!r}")
        hostname = (parsed.hostname or "").lower()
        if hostname not in _LOOPBACK_HOSTS:
            raise ValueError(f"CDP WebSocket 仅允许本机回环地址，拒绝远端主机：{hostname!r}")
        if parsed.port is None:
            raise ValueError("CDP WebSocket 缺少端口号")

        self._host = hostname
        self._port = int(parsed.port)
        self._path = parsed.path or "/"
        if parsed.query:
            self._path = f"{self._path}?{parsed.query}"
        self._timeout = float(timeout)
        self._sock: socket.socket | None = None
        self._buf = bytearray()
        self._next_id = 1
        self._connect()

    def __enter__(self) -> _CdpWebSocket:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def close(self) -> None:
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self._send_frame(0x8, b"")
            with contextlib.suppress(OSError):
                self._sock.close()
            self._sock = None

    def _connect(self) -> None:
        sock = socket.create_connection((self._host, self._port), timeout=self._timeout)
        sock.settimeout(self._timeout)
        self._sock = sock

        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        host_hdr = f"{self._host}:{self._port}"
        req = (
            f"GET {self._path} HTTP/1.1\r\n"
            f"Host: {host_hdr}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        ).encode("ascii")
        sock.sendall(req)

        while b"\r\n\r\n" not in self._buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise ConnectionError("CDP WebSocket 握手被过早关闭")
            self._buf.extend(chunk)
            if len(self._buf) > 65536:
                raise ValueError("CDP WebSocket 握手响应头过长")

        sep = self._buf.index(b"\r\n\r\n")
        raw_hdr = bytes(self._buf[:sep]).decode("latin-1")
        del self._buf[: sep + 4]

        lines = raw_hdr.split("\r\n")
        status_line = lines[0] if lines else ""
        if " 101 " not in status_line and not status_line.endswith(" 101"):
            raise ConnectionError(f"CDP WebSocket 握手失败：{status_line}")

        expected_accept = base64.b64encode(
            hashlib.sha1((ws_key + _WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        hdrs: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                hdrs[k.strip().lower()] = v.strip()
        if hdrs.get("sec-websocket-accept") != expected_accept:
            raise ConnectionError("CDP WebSocket Sec-WebSocket-Accept 校验失败")

    def _read_exact(self, n: int) -> bytes:
        assert self._sock is not None
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise ConnectionError("CDP WebSocket 连接意外断开")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        assert self._sock is not None
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray()
        header.append(0x80 | (opcode & 0x0F))
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _recv_message(self) -> str | None:
        fragments: list[bytes] = []
        while True:
            b1, b2 = self._read_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                (length,) = struct.unpack("!H", self._read_exact(2))
            elif length == 127:
                (length,) = struct.unpack("!Q", self._read_exact(8))
            mask = self._read_exact(4) if masked else b""
            data = self._read_exact(length)
            if masked:
                data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))

            if opcode == 0x8:  # Close
                with contextlib.suppress(OSError):
                    self._send_frame(0x8, b"")
                return None
            if opcode == 0x9:  # Ping -> Pong
                self._send_frame(0xA, data)
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode in (0x0, 0x1, 0x2):
                fragments.append(data)
                if fin:
                    return b"".join(fragments).decode("utf-8", errors="replace")

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 3.0,
    ) -> dict[str, Any]:
        assert self._sock is not None
        self._sock.settimeout(timeout)
        req_id = self._next_id
        self._next_id += 1
        frame_data = json.dumps(
            {"id": req_id, "method": method, "params": params or {}},
            ensure_ascii=False,
        ).encode("utf-8")
        self._send_frame(0x1, frame_data)

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            remaining = max(0.05, deadline - time.monotonic())
            self._sock.settimeout(remaining)
            raw = self._recv_message()
            if raw is None:
                raise ConnectionError("CDP WebSocket 已关闭")
            msg = json.loads(raw)
            if msg.get("id") != req_id:
                continue
            if msg.get("error"):
                err = msg["error"]
                raise RuntimeError(f"CDP 调用 {method} 失败：{err}")
            res = msg.get("result")
            return res if isinstance(res, dict) else {}
        raise TimeoutError(f"CDP 调用 {method} 超时（{timeout}s）")


def cdp_get_cookies(
    ws_url: str,
    urls: list[str] | None = None,
    *,
    timeout: float = 3.0,
) -> list[dict[str, Any]]:
    """通过本机回环 CDP WebSocket 读取目标页面上下文 Cookies（含 HttpOnly）。"""
    with _CdpWebSocket(ws_url, timeout=timeout) as ws:
        params = {"urls": urls} if urls else {}
        res = ws.call("Network.getCookies", params, timeout=timeout)
    cookies = res.get("cookies")
    return [c for c in cookies if isinstance(c, dict)] if isinstance(cookies, list) else []


def _terminate_proc(proc: subprocess.Popen[Any]) -> None:
    if proc.poll() is not None:
        return
    with contextlib.suppress(Exception):
        proc.terminate()
    try:
        proc.wait(timeout=3.0)
    except Exception:
        with contextlib.suppress(Exception):
            proc.kill()
        with contextlib.suppress(Exception):
            proc.wait(timeout=2.0)


def _pick_page_target(targets: Any, target_host: str) -> dict[str, Any] | None:
    if not isinstance(targets, list):
        return None
    pages = [
        t
        for t in targets
        if isinstance(t, dict)
        and t.get("type") == "page"
        and str(t.get("webSocketDebuggerUrl") or "").startswith("ws://")
    ]
    if not pages:
        return None
    host_l = target_host.lower()
    for t in pages:
        if host_l and host_l in str(t.get("url") or "").lower():
            return t
    return pages[0]


def launch_isolated_browser_and_poll_cookies(
    login_url: str,
    target_host: str,
    profile_dir: Path,
    cookie_extractor: Callable[[list[dict[str, Any]]], tuple[str, str] | None],
    *,
    timeout_sec: int = 240,
    startup_timeout_sec: float = 15.0,
    poll_interval_sec: float = 1.0,
    browser_binary: tuple[str, str] | None = None,
) -> dict[str, Any]:
    """拉起独立非无痕 Edge/Chrome 窗口供用户登录，本机 CDP 轮询捕获有效令牌后自动收窗。"""
    resolved_browser = browser_binary or find_system_chromium_browser()
    if resolved_browser is None:
        return {
            "ok": False,
            "error_code": "BROWSER_CDP_UNAVAILABLE",
            "fallback_hint": "open_system_browser_or_token_stdin",
            "message": "本机未找到原生 Microsoft Edge 或 Google Chrome 浏览器。",
        }

    browser_kind, exe_path = resolved_browser
    resolved_profile = profile_dir.expanduser().resolve()
    resolved_profile.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(resolved_profile, 0o700)

    port = _pick_free_loopback_port()
    argv = [
        exe_path,
        f"--remote-debugging-port={port}",
        "--remote-debugging-address=127.0.0.1",
        f"--user-data-dir={resolved_profile}",
        "--no-first-run",
        "--no-default-browser-check",
        "--new-window",
        login_url,
    ]
    creationflags = (
        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if sys.platform == "win32" else 0
    )
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
    except Exception as exc:
        return {
            "ok": False,
            "error_code": "BROWSER_CDP_UNAVAILABLE",
            "fallback_hint": "open_system_browser_or_token_stdin",
            "browser_kind": browser_kind,
            "message": f"无法启动独立原生浏览器窗口：{type(exc).__name__}: {exc}",
        }

    try:
        startup_deadline = time.monotonic() + max(1.0, float(startup_timeout_sec))
        target: dict[str, Any] | None = None
        while time.monotonic() < startup_deadline:
            if proc.poll() is not None:
                return {
                    "ok": False,
                    "error_code": "BROWSER_CDP_UNAVAILABLE",
                    "fallback_hint": "open_system_browser_or_token_stdin",
                    "browser_kind": browser_kind,
                    "message": (
                        f"独立 {browser_kind} 调试端口未能就绪（子进程提前退出），"
                        "自动回退备用方式。"
                    ),
                }
            try:
                targets = _http_get_json_loopback(port, "/json/list", timeout=1.5)
                target = _pick_page_target(targets, target_host)
                if target is not None:
                    break
            except (OSError, ValueError, urllib.error.URLError):
                pass
            time.sleep(0.25)

        if target is None:
            _terminate_proc(proc)
            return {
                "ok": False,
                "error_code": "BROWSER_CDP_UNAVAILABLE",
                "fallback_hint": "open_system_browser_or_token_stdin",
                "browser_kind": browser_kind,
                "message": (
                    f"独立 {browser_kind} 调试接口在 {int(startup_timeout_sec)} 秒内未就绪，"
                    "自动切换备用登录方案。"
                ),
            }

        print(
            f"[舟谱登录] 已打开独立非无痕原生浏览器窗口（{browser_kind}），"
            "请在窗口内登录并手动完成滑块验证，登录成功后自动抓取 14 天令牌（无需按 F12 复制）...",
            file=sys.stderr,
            flush=True,
        )

        deadline = time.monotonic() + max(5, int(timeout_sec))
        cookie_urls = [f"https://{target_host}", login_url] if target_host else [login_url]
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                return {
                    "ok": False,
                    "error_code": "WINDOW_CLOSED",
                    "fallback_hint": "open_system_browser_or_token_stdin",
                    "browser_kind": browser_kind,
                    "message": (
                        "独立原生登录窗已被关闭且未捕获到 authorization 令牌；"
                        "可重试或改用常用浏览器 + --token-stdin 导入令牌。"
                    ),
                }

            try:
                targets = _http_get_json_loopback(port, "/json/list", timeout=1.5)
                fresh_target = _pick_page_target(targets, target_host) or target
                ws_url = str(fresh_target.get("webSocketDebuggerUrl") or "")
                if ws_url:
                    cookies = cdp_get_cookies(ws_url, cookie_urls, timeout=2.5)
                    extracted = cookie_extractor(cookies)
                    if extracted and extracted[0]:
                        auth, cid = extracted
                        t_url = _sanitize_url(str(fresh_target.get("url") or login_url))
                        _terminate_proc(proc)
                        return {
                            "ok": True,
                            "authorization": auth,
                            "cid": cid,
                            "url": t_url,
                            "browser_kind": browser_kind,
                        }
            except Exception:
                pass
            time.sleep(max(0.1, float(poll_interval_sec)))

        return {
            "ok": False,
            "error_code": "LOGIN_TIMEOUT",
            "fallback_hint": "open_system_browser_or_token_stdin",
            "browser_kind": browser_kind,
            "message": (
                "等待独立原生浏览器登录超时（未捕获到有效 authorization 令牌）；"
                "也可在常用浏览器登录舟谱后使用 `smb fetch login zhoupu --token-stdin` 导入令牌。"
            ),
        }
    finally:
        _terminate_proc(proc)
