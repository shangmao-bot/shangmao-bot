#!/usr/bin/env python3
"""舟谱云管家（portal.zhoupudata.com）本机自助登录抓 14 天 JWT 工具。

安全与体验约定：
1. 支持三种零落盘授权方式（绝不绕过验证码、绝不伪造浏览器反爬标记、默认绝不启用无痕模式）：
   - 电脑原生默认正常浏览器（推荐最稳，--open-system-browser 唤起系统 Edge/Chrome/Safari
     正常窗口）+ --token-stdin：
     严禁使用 AI 内置浏览器、无痕/隐私模式或 Playwright 过滑块；直接在日常浏览器正常窗口登录并
      手动拖滑块后，经 stdin 一次性导入 authorization JWT
      （支持原始 JWT / Bearer / Cookie 串 / JSON）；
   - 系统原生桌面登录窗（--manual 或 --headed 在 macOS/Windows 下自动启用）：
     调用操作系统原生 WebView（macOS Apple WKWebView / Windows Edge WebView2），
     程序不注入自动化控制、不改写指纹，默认 `private_mode=False` 使用独立非无痕目录运行
     （防止 Windows WebView2 InPrivate 无痕导致阿里云滑块失败），
     由经办人亲自输入账号密码（或右上角扫码）并手动完成滑块/短信验证；
   - 自动填表模式：账号与密码仅通过 stdin JSON、环境变量或终端无回显输入传入，
     全程驻内存填表后立即丢弃，绝不进命令行参数（argv）、绝不落盘、绝不打印进异常日志。
2. 仅通过原子 0600（O_NOFOLLOW）写入 JWT、企业编号（cid）、用户编号（uid）及过期时间；
   缺失合法过期时间（exp）时严格 Fail-Closed 拒绝落盘。
3. 遇到滑块/短信验证码时绝不自动绕过：保持可见窗口等待经办人手动完成验证，通过后自动继续。
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import getpass
import hashlib
import importlib
import inspect
import json
import os
import re
import shutil
import subprocess
import sys
import sys as _smb_sys
import threading
import time
import webbrowser
from datetime import datetime, timezone
from http.cookies import SimpleCookie
from pathlib import Path
from pathlib import Path as _smb_Path
from typing import Any
from urllib.parse import urlsplit

_smb_shared = _smb_Path(__file__).resolve().parent.parent / "_shared"
if _smb_shared.is_dir() and str(_smb_shared) not in _smb_sys.path:
    _smb_sys.path.insert(0, str(_smb_shared))

from native_browser_cdp import launch_isolated_browser_and_poll_cookies  # noqa: E402
from readonly_guard import redact_secrets, validate_http_url, write_secure_json  # noqa: E402
from token_parser import normalize_jwt_token, parse_zhoupu_token_input  # noqa: E402

DEFAULT_HOST = "https://portal.zhoupudata.com"
ALLOWED_ZHOUPU_HOSTS = ("zhoupudata.com",)


def normalize_jwt(token: str) -> str:
    return normalize_jwt_token(token)


def _sanitize_url(url: str) -> str:
    """剥离 URL 查询参数、片段与 userinfo，避免日志泄露任何会话或凭据参数。"""
    cleaned = (url or "").strip()
    if not cleaned:
        return ""
    parts = urlsplit(cleaned)
    if parts.scheme and parts.hostname:
        host_part = parts.hostname
        if parts.port is not None:
            host_part = f"{host_part}:{parts.port}"
        return f"{parts.scheme}://{host_part}{parts.path}"
    return cleaned.split("?", 1)[0].split("#", 1)[0]


def decode_jwt_payload(token: str) -> dict[str, Any]:
    token = normalize_jwt(token)
    if not token or "." not in token:
        return {}
    parts = token.split(".")
    if len(parts) < 2:
        return {}
    payload = parts[1]
    payload += "=" * (-len(payload) % 4)
    try:
        decoded = base64.urlsafe_b64decode(payload.encode("utf-8")).decode("utf-8")
        obj = json.loads(decoded)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _clean_id(val: Any) -> str:
    if isinstance(val, bool) or not isinstance(val, (str, int)):
        return ""
    s = str(val).strip()
    return s if _SAFE_ID_RE.fullmatch(s) else ""


def _pick_nested(data: dict[str, Any], paths: list[str], default: str = "") -> str:
    for path in paths:
        cur: Any = data
        ok = True
        for key in path.split("."):
            if not isinstance(cur, dict) or key not in cur or cur[key] in (None, ""):
                ok = False
                break
            cur = cur[key]
        if ok:
            cleaned = _clean_id(cur)
            if cleaned:
                return cleaned
    return default


def infer_ids(token: str, cid_hint: str = "", uid_hint: str = "") -> tuple[str, str]:
    payload = decode_jwt_payload(token)
    cid = _clean_id(cid_hint) or _pick_nested(
        payload,
        [
            "cid",
            "saasCid",
            "companyId",
            "tenantId",
            "orgId",
            "u.cid",
            "u.saasCid",
            "u.companyId",
            "u.tenantId",
            "u.orgId",
        ],
        "",
    )
    uid = _clean_id(uid_hint) or _pick_nested(
        payload,
        ["uid", "userId", "id", "u.uid", "u.userId", "u.id"],
        "1",
    )
    return cid, uid


def infer_exp_iso(token: str) -> str:
    payload = decode_jwt_payload(token)
    exp = payload.get("exp")
    if not exp and isinstance(payload.get("u"), dict):
        exp = payload["u"].get("exp")
    if isinstance(exp, str) and exp.isdigit():
        exp = int(exp)
    if isinstance(exp, (int, float)) and exp > 10_000_000_000:
        exp = exp / 1000
    if isinstance(exp, (int, float)) and exp > 0:
        return datetime.fromtimestamp(exp, tz=timezone.utc).isoformat()
    return ""


def parse_token_input(raw_text: str) -> dict[str, str]:
    """解析 stdin 传入的令牌载荷。

    支持 JSON / Copy as cURL / PowerShell / fetch / 请求头 / Cookie 串 / 裸 JWT。
    """
    parsed = parse_zhoupu_token_input(raw_text)
    if not parsed:
        return {}
    return {
        "jwt": str(parsed.get("jwt") or parsed.get("token") or ""),
        "cid": str(parsed.get("cid") or ""),
        "uid": str(parsed.get("uid") or ""),
        "host": str(parsed.get("host") or ""),
    }


def _extract_auth_from_cookie_objects(cookie_objs: Any) -> tuple[str, str]:
    """从 pywebview.get_cookies() 提取 authorization 与 cid。

    入参可为单个 SimpleCookie、SimpleCookie 列表或 dict 列表。
    """
    auth_candidates: list[str] = []
    cid = ""
    if not cookie_objs:
        return "", cid
    if isinstance(cookie_objs, SimpleCookie):
        items: list[Any] = [cookie_objs]
    elif isinstance(cookie_objs, dict):
        items = [cookie_objs]
    else:
        items = list(cookie_objs)
    for item in items:
        if isinstance(item, SimpleCookie):
            for name, morsel in item.items():
                val = str(morsel.value or "").strip()
                if not val:
                    continue
                if name == "authorization":
                    auth_candidates.append(val)
                elif name == "cid":
                    cid = val
        elif isinstance(item, dict):
            name = str(item.get("name") or "")
            val = str(item.get("value") or "").strip()
            if not val:
                continue
            if name == "authorization":
                auth_candidates.append(val)
            elif name == "cid":
                cid = val
    # 存在多个同名 authorization Cookie（如旧过期 + 新有效）时优先选未过期合法 JWT，不盲目取最后一个
    auth = ""
    for cand in reversed(auth_candidates):
        if _is_valid_unexpired_jwt(cand):
            auth = cand
            break
    if not auth and auth_candidates:
        auth = auth_candidates[-1]
    return auth, cid


def _extract_auth_from_cookie_header(cookie_str: str) -> tuple[str, str]:
    auth = ""
    cid = ""
    for part in (cookie_str or "").split(";"):
        seg = part.strip()
        if "=" not in seg:
            continue
        k, v = seg.split("=", 1)
        kl = k.strip()
        val = v.strip()
        if not val:
            continue
        if kl == "authorization":
            auth = val
        elif kl == "cid":
            cid = val
    return auth, cid


def _resolve_isolated_profile_dir(
    base_dir: Path | None = None,
    *,
    default_subpath: tuple[str, ...] = ("webview_profile", "zhoupu"),
    win_pub_sub: str = ".shangmao-webview",
) -> Path:
    """解析非无痕独立配置目录（Windows 非 ASCII 路径自动退避至 Public）。"""
    if base_dir is not None:
        candidate = base_dir.expanduser().resolve()
    else:
        env_home = (os.environ.get("SHANGMAO_HOME") or "").strip()
        root = Path(env_home).expanduser().resolve() if env_home else (Path.home() / ".shangmao")
        candidate = root.joinpath(*default_subpath)
    if os.name == "nt" and not str(candidate).isascii():
        # 优先保留用户私有目录（若系统开启 8.3 短路径则取短路径），
        # 仅在必须回退 Public 时收紧 NTFS ACL
        short_ok = False
        try:
            import ctypes

            candidate.mkdir(parents=True, exist_ok=True)
            buf = ctypes.create_unicode_buffer(1024)
            windll = getattr(ctypes, "windll", None)
            if windll is not None:
                get_short = windll.kernel32.GetShortPathNameW
                n = get_short(str(candidate), buf, len(buf))
                if n and buf.value.isascii():
                    candidate = Path(buf.value)
                    short_ok = True
        except Exception:
            short_ok = False
        if not short_ok:
            digest = hashlib.sha256(str(candidate).encode("utf-8")).hexdigest()[:12]
            pub = Path(os.environ.get("PUBLIC", r"C:\Users\Public"))
            candidate = pub / win_pub_sub / digest
    candidate.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(candidate, 0o700)
    else:
        try:
            username = (os.environ.get("USERNAME") or "").strip()
            domain = (os.environ.get("USERDOMAIN") or "").strip()
            principal = f"{domain}\\{username}" if (domain and username) else username
            icacls = shutil.which("icacls")
            if icacls and principal:
                subprocess.run(
                    [
                        icacls,
                        str(candidate),
                        "/inheritance:r",
                        "/grant:r",
                        f"{principal}:(OI)(CI)F",
                    ],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    check=False,
                )
        except OSError:
            pass
    return candidate


def _resolve_webview_storage_dir(base_dir: Path | None = None) -> Path:
    """解析非无痕系统 WebView 独立配置目录（Windows 非 ASCII 路径自动退避至 Public）。"""
    return _resolve_isolated_profile_dir(
        base_dir,
        default_subpath=("webview_profile", "zhoupu"),
        win_pub_sub=".shangmao-webview",
    )


def _is_valid_unexpired_jwt(raw_token: str) -> bool:
    jwt = normalize_jwt(raw_token)
    exp_iso = infer_exp_iso(jwt)
    if not exp_iso:
        return False
    try:
        exp_dt = datetime.fromisoformat(exp_iso.replace("Z", "+00:00"))
        return exp_dt > datetime.now(timezone.utc)
    except ValueError:
        return False


def _login_via_dedicated_browser(
    host: str,
    timeout_sec: int,
    *,
    profile_dir: Path | None = None,
    startup_timeout_sec: float = 15.0,
    poll_interval_sec: float = 1.0,
    browser_binary: tuple[str, str] | None = None,
) -> dict[str, Any]:
    """使用独立非无痕 Edge/Chrome 窗口 + 本机回环 CDP 捕获 14 天令牌（零 F12、零扫日常库）。"""
    login_url = f"{host.rstrip('/')}/saas/tologin"
    target_host = (urlsplit(login_url).hostname or "portal.zhoupudata.com").lower()
    resolved_dir = _resolve_isolated_profile_dir(
        profile_dir,
        default_subpath=("browser_profile", "zhoupu"),
        win_pub_sub=".shangmao-browser",
    )

    def _extract_valid_cookies(cookies: list[dict[str, Any]]) -> tuple[str, str] | None:
        auth, cid = _extract_auth_from_cookie_objects(cookies)
        if auth and _is_valid_unexpired_jwt(auth):
            return normalize_jwt(auth), cid
        return None

    print(
        f"[舟谱登录] STATUS: engine=browser target={target_host}",
        file=sys.stderr,
        flush=True,
    )
    return launch_isolated_browser_and_poll_cookies(
        login_url=login_url,
        target_host=target_host,
        profile_dir=resolved_dir,
        cookie_extractor=_extract_valid_cookies,
        timeout_sec=timeout_sec,
        startup_timeout_sec=startup_timeout_sec,
        poll_interval_sec=poll_interval_sec,
        browser_binary=browser_binary,
    )


def _login_via_native_webview(
    phone: str,
    password: str,
    host: str,
    timeout_sec: int,
    *,
    manual: bool = False,
    private_mode: bool = False,
    storage_dir: Path | None = None,
    blank_check_sec: float = 20.0,
) -> dict[str, Any]:
    """使用系统原生桌面 WebView（macOS WKWebView / Windows Edge WebView2）完成登录。

    说明：
    - 使用操作系统原生桌面 WebView 供真人亲自登录，不注入自动化控制、不改写浏览器指纹；
    - 真人手动完成滑块/短信或扫码验证；
    - 默认 `private_mode=False`（独立非无痕 storage_path）：Windows Edge WebView2 在 InPrivate
      无痕下极易被阿里云滑块判定高风险拦截，故禁用默认无痕，
      并仍通过 `initial_auth_norm` 快照与事后清理防范串号；
    - 内置 Windows 零 COM 置顶、IE (`mshtml`) 内核熔断及 20 秒白屏自检快退，绝不死等 10 分钟。
    """
    import webview

    window_title = "啄客AI · 舟谱云管家登录（本地只读授权）"
    result: dict[str, Any] = {
        "ok": False,
        "url": "",
        "authorization": "",
        "cid": "",
        "message": "",
        "error_code": "",
        "fallback_hint": "",
        "captcha_detected": False,
    }
    login_url = f"{host.rstrip('/')}/saas/tologin"
    loaded_event = threading.Event()
    closed_event = threading.Event()

    def _activate_macos_window() -> None:
        if sys.platform != "darwin":
            return
        try:
            import AppKit
            from PyObjCTools import AppHelper

            AppHelper.callAfter(
                lambda: AppKit.NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
            )
        except Exception:
            pass

    def _activate_windows_window(title: str) -> None:
        # 纯 Win32 FindWindowW + SetForegroundWindow，零 COM 实例化（避开沙箱禁止 COM 策略）
        if sys.platform != "win32":
            return
        try:
            import ctypes

            user32 = ctypes.windll.user32
            hwnd = user32.FindWindowW(None, title)
            if hwnd:
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                user32.SetForegroundWindow(hwnd)
        except Exception:
            pass

    def _safe_destroy(win: Any) -> None:
        with contextlib.suppress(Exception):
            win.destroy()

    def _is_page_rendered(win: Any) -> bool:
        try:
            raw = win.evaluate_js(
                """(() => {
                    const rs = document.readyState || '';
                    const body = document.body;
                    const txt = (body && body.innerText ? body.innerText : '').trim();
                    const nodes = document.querySelectorAll(
                        'input, button, canvas, iframe, img, svg'
                    ).length;
                    return JSON.stringify({rs, len: txt.length, nodes});
                })()"""
            )
            if not raw:
                return False
            info = json.loads(raw) if isinstance(raw, str) else raw
            if not isinstance(info, dict):
                return False
            return int(info.get("len", 0)) > 0 or int(info.get("nodes", 0)) > 0
        except Exception:
            return False

    def _safe_clear_cookies(win: Any) -> None:
        # 仅在 macOS Cocoa 主线程安全的 clear_cookies 上清理残留；
        # Windows Edge WebView2 非 UI 线程避免直接调 COM。
        if sys.platform == "darwin":
            try:
                win.clear_cookies()
                time.sleep(0.3)
            except Exception:
                pass

    def _safe_read_cookies(win: Any) -> tuple[str, str]:
        auth = ""
        cid = ""
        try:
            a1, c1 = _extract_auth_from_cookie_objects(win.get_cookies())
            auth = auth or a1
            cid = cid or c1
        except Exception:
            pass
        if not auth or not cid:
            try:
                doc_ck = win.evaluate_js("document.cookie || ''")
                if isinstance(doc_ck, str) and doc_ck:
                    a2, c2 = _extract_auth_from_cookie_header(doc_ck)
                    auth = auth or a2
                    cid = cid or c2
            except Exception:
                pass
        return auth, cid

    def _prefill_if_needed(win: Any) -> None:
        # 仅在用户主动提供账号密码（非 --manual）时内存填表，绝不碰任何滑块/验证码控件
        if manual or not phone or not password:
            return
        js = f"""
        (() => {{
            const setVal = (el, val) => {{
                if (!el) return false;
                const setter = Object.getOwnPropertyDescriptor(
                    window.HTMLInputElement.prototype, 'value'
                )?.set;
                if (setter) setter.call(el, val);
                else el.value = val;
                el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                el.dispatchEvent(new Event('change', {{ bubbles: true }}));
                return true;
            }};
            for (const btn of document.querySelectorAll('button, a, span')) {{
                if ((btn.textContent || '').trim() === '同意并继续') {{
                    btn.click();
                    break;
                }}
            }}
            const phoneEl = document.querySelector('input[placeholder="请输入手机号"]');
            const pwdEl = document.querySelector('input[placeholder="请输入密码"]');
            if (!phoneEl || !pwdEl) return 'not_ready';
            setVal(phoneEl, {json.dumps(phone)});
            setVal(pwdEl, {json.dumps(password)});
            const agree = document.querySelector('#agreePA');
            if (agree && !agree.checked) agree.click();
            for (const lbl of document.querySelectorAll('label, span')) {{
                if ((lbl.textContent || '').includes('两周内免登录')) {{
                    const cb = lbl.querySelector('input[type="checkbox"]');
                    if (cb && !cb.checked) cb.click();
                    break;
                }}
            }}
            const loginBtn = Array.from(document.querySelectorAll('button')).find(
                b => /登\\s*录/.test((b.textContent || '').trim())
            );
            if (loginBtn) loginBtn.click();
            return 'submitted';
        }})();
        """
        for _ in range(15):
            if closed_event.is_set():
                return
            try:
                status = win.evaluate_js(js)
                if status == "submitted":
                    return
            except Exception:
                pass
            time.sleep(0.6)

    def _poll_login(win: Any) -> None:
        start_ts = time.time()
        blank_limit = max(0.2, float(blank_check_sec))
        renderer = str(getattr(webview, "renderer", "") or "unknown")
        print(
            f"[舟谱登录] STATUS: renderer={renderer} private_mode={bool(private_mode)}",
            file=sys.stderr,
            flush=True,
        )
        if sys.platform == "win32" and renderer.lower() == "mshtml":
            result["error_code"] = "WEBVIEW_MSHTML_FALLBACK"
            result["fallback_hint"] = "open_system_browser_or_token_stdin"
            result["message"] = (
                "本机未检测到 Edge WebView2 运行时（窗口退化为 IE mshtml 内核），已自动关闭窗口；"
                "请改用原生 Edge/Chrome 正常窗口（--open-system-browser + --token-stdin）"
                "或导表入库。"
            )
            _safe_destroy(win)
            return

        loaded_event.wait(timeout=min(15.0, blank_limit))
        _activate_macos_window()
        _activate_windows_window(window_title)

        initial_auth_norm = ""
        if loaded_event.is_set():
            # 先检查是否存在残留 authorization（避免清掉当前登录页刚下发的 CSRF/滑块会话 Cookie）；
            # 仅当确实残留旧令牌时才清仓并重新加载登录页。
            initial_auth, _ = _safe_read_cookies(win)
            initial_auth_norm = normalize_jwt(initial_auth)
            if initial_auth_norm:
                _safe_clear_cookies(win)
                try:
                    loaded_event.clear()
                    win.load_url(login_url)
                    loaded_event.wait(timeout=min(15.0, blank_limit))
                except Exception:
                    pass
                recheck_auth, _ = _safe_read_cookies(win)
                initial_auth_norm = normalize_jwt(recheck_auth)

        if manual:
            print(
                "[舟谱登录] 已打开系统原生桌面登录窗（零对话密码模式，程序不注入自动化控制），"
                "请直接输入手机号密码（或点右上角扫码）并手动完成验证，"
                "登录成功后自动抓取 14 天令牌并继续...",
                file=sys.stderr,
                flush=True,
            )
        else:
            print(
                "[舟谱登录] 已打开系统原生桌面登录窗并自动填入账号密码，"
                "如弹出滑块/短信验证码请手动完成验证，通过后将自动抓取 14 天令牌并继续...",
                file=sys.stderr,
                flush=True,
            )
            _prefill_if_needed(win)

        deadline = time.time() + timeout_sec
        prompted_captcha = False
        page_ready_reported = False
        try:
            while time.time() < deadline and not closed_event.is_set():
                auth, cid = _safe_read_cookies(win)
                auth_norm = normalize_jwt(auth)
                if auth_norm and auth_norm != initial_auth_norm:
                    if not cid:
                        time.sleep(0.5)
                        auth2, cid2 = _safe_read_cookies(win)
                        auth = auth2 or auth
                        cid = cid2 or cid
                    result["ok"] = True
                    result["authorization"] = auth
                    result["cid"] = cid
                    try:
                        result["url"] = _sanitize_url(str(win.get_current_url() or ""))
                    except Exception:
                        result["url"] = _sanitize_url(login_url)
                    _safe_clear_cookies(win)
                    _safe_destroy(win)
                    return

                if not page_ready_reported:
                    if loaded_event.is_set() and _is_page_rendered(win):
                        page_ready_reported = True
                        print("[舟谱登录] STATUS: page_ready=true", file=sys.stderr, flush=True)
                    elif time.time() - start_ts >= blank_limit:
                        sec_txt = (
                            str(int(blank_limit))
                            if blank_limit >= 1
                            else str(round(blank_limit, 1))
                        )
                        result["error_code"] = "WEBVIEW_BLANK_SCREEN"
                        result["fallback_hint"] = "open_system_browser_or_token_stdin"
                        result["message"] = (
                            f"系统原生桌面登录窗（WebView2）超过 {sec_txt} 秒仍白屏无内容"
                            f"（loaded={loaded_event.is_set()}, renderer={renderer}），"
                            "已自动关闭空白窗口不再等待；请立即改用原生 Edge/Chrome 正常窗口"
                            "（--open-system-browser + --token-stdin）或导表入库。"
                        )
                        _safe_destroy(win)
                        return

                if not manual:
                    try:
                        body = str(
                            win.evaluate_js("document.body ? document.body.innerText : ''") or ""
                        )
                    except Exception:
                        body = ""
                    if any(
                        k in body for k in ("滑块", "拖动", "验证码", "安全验证", "请完成验证")
                    ):
                        result["captcha_detected"] = True
                        if not prompted_captcha:
                            print(
                                "[舟谱登录] 检测到滑块/短信验证码，"
                                "请在系统原生登录窗内手动完成验证，通过后自动继续...",
                                file=sys.stderr,
                                flush=True,
                            )
                            prompted_captcha = True
                    if any(
                        k in body
                        for k in ("密码错误", "账号不存在", "账号或密码错误", "手机号格式")
                    ):
                        result["error_code"] = "INVALID_CREDENTIALS"
                        result["message"] = " ".join(body.split())[:200]
                        _safe_clear_cookies(win)
                        _safe_destroy(win)
                        return

                sleep_sec = (
                    min(1.0, max(0.05, blank_limit / 4.0))
                    if not page_ready_reported
                    else 1.0
                )
                time.sleep(sleep_sec)

            if closed_event.is_set():
                result["error_code"] = "WINDOW_CLOSED"
                result["fallback_hint"] = "open_system_browser_or_token_stdin"
                result["message"] = (
                    "登录窗口已被关闭且未捕获到 authorization 令牌；"
                    "可在常用浏览器登录后使用 --token-stdin 导入 14 天令牌或切换导表入库"
                )
            else:
                result["error_code"] = "LOGIN_TIMEOUT"
                result["fallback_hint"] = "open_system_browser_or_token_stdin"
                result["message"] = (
                    "等待舟谱登录超时（未捕获到 authorization cookie）；"
                    "也可在常用浏览器登录舟谱后使用 `smb fetch login zhoupu --token-stdin` 导入令牌"
                )
                _safe_clear_cookies(win)
                _safe_destroy(win)
        except Exception as exc:
            if not result.get("ok"):
                result["error_code"] = "WEBVIEW_EXCEPTION"
                result["fallback_hint"] = "open_system_browser_or_token_stdin"
                result["message"] = f"原生登录窗异常：{type(exc).__name__}: {exc}"
            _safe_destroy(win)

    win = webview.create_window(
        window_title,
        url=login_url,
        width=1080,
        height=740,
        resizable=True,
        focus=True,
        text_select=True,
    )
    if win is None:
        raise RuntimeError("无法创建系统原生登录窗口（pywebview 返回空窗口）")
    win.events.loaded += lambda: loaded_event.set()
    win.events.closed += lambda: closed_event.set()
    start_params = inspect.signature(webview.start).parameters
    start_kwargs: dict[str, Any] = {"private_mode": bool(private_mode)}
    if sys.platform == "win32" and "gui" in start_params:
        start_kwargs["gui"] = "edgechromium"
    if not private_mode and "storage_path" in start_params:
        resolved_storage = _resolve_webview_storage_dir(storage_dir)
        start_kwargs["storage_path"] = str(resolved_storage)
    webview.start(_poll_login, (win,), **start_kwargs)
    return result


def _login_via_python_playwright(
    phone: str,
    password: str,
    host: str,
    headed: bool,
    timeout_sec: int,
    *,
    manual: bool = False,
) -> dict[str, Any]:
    print(
        "[舟谱登录] WARN：Playwright / 无痕自动化上下文极易触发阿里云滑块失败；"
        "遇到滑块请立即改用电脑原生正常浏览器（--open-system-browser + --token-stdin）"
        "或默认系统原生窗（--manual）。",
        file=sys.stderr,
        flush=True,
    )
    from playwright.sync_api import sync_playwright

    result: dict[str, Any] = {
        "ok": False,
        "url": "",
        "authorization": "",
        "cid": "",
        "message": "",
        "captcha_detected": False,
    }
    with sync_playwright() as p:
        browser = None
        launch_errors: list[str] = []
        # 优先复用本机已安装的 Chrome / Edge，免去下载 200MB 浏览器内核
        for channel in ("chrome", "msedge", None):
            try:
                kwargs: dict[str, Any] = {"headless": not (headed or manual)}
                if channel is not None:
                    kwargs["channel"] = channel
                browser = p.chromium.launch(**kwargs)
                break
            except Exception as exc:
                launch_errors.append(f"{channel or 'chromium'}: {type(exc).__name__}")
        if browser is None:
            raise RuntimeError(
                "无法启动本机 Chrome/Edge 浏览器（" + " | ".join(launch_errors[:3]) + "）。"
                "请确认已安装 Google Chrome 或 Microsoft Edge，或使用 --token-stdin 导入令牌。"
            )

        try:
            context = browser.new_context()
            page = context.new_page()
            login_url = f"{host.rstrip('/')}/saas/tologin"
            page.goto(login_url, wait_until="domcontentloaded", timeout=30000)

            agree = page.get_by_text("同意并继续")
            try:
                if agree.is_visible(timeout=2000):
                    agree.click()
            except Exception:
                pass

            if manual:
                print(
                    "[舟谱登录] 已打开 Playwright 备用浏览器窗口，请完成登录"
                    "（若滑块持续拒绝，请改用默认原生窗 --engine native 或 --token-stdin）...",
                    file=sys.stderr,
                    flush=True,
                )
            else:
                phone_input = page.locator('input[placeholder="请输入手机号"]').first
                pwd_input = page.locator('input[placeholder="请输入密码"]').first
                phone_input.wait_for(timeout=15000)
                phone_input.fill(phone)
                pwd_input.fill(password)

                stay = page.get_by_text("两周内免登录")
                try:
                    if stay.is_visible(timeout=1500):
                        stay.click()
                except Exception:
                    pass

                terms = page.locator("#agreePA").first
                try:
                    if terms.is_visible(timeout=1500) and not terms.is_checked():
                        terms.click()
                except Exception:
                    pass

                login_btn = page.locator('button:has-text("登录"), button:has-text("登 录")').first
                login_btn.click()

            deadline = time.time() + timeout_sec
            prompted_captcha = False
            while time.time() < deadline:
                cookies = context.cookies()
                auth = ""
                cid = ""
                for ck in cookies:
                    if ck.get("name") == "authorization" and ck.get("value"):
                        auth = str(ck["value"])
                    elif ck.get("name") == "cid" and ck.get("value"):
                        cid = str(ck["value"])
                if auth:
                    result["ok"] = True
                    result["url"] = _sanitize_url(page.url)
                    result["authorization"] = auth
                    result["cid"] = cid
                    return result

                try:
                    body = page.locator("body").inner_text(timeout=1000)
                except Exception:
                    body = ""
                if not manual and any(
                    k in body for k in ("滑块", "拖动", "验证码", "安全验证", "请完成验证")
                ):
                    result["captcha_detected"] = True
                    if not headed:
                        result["message"] = (
                            "检测到舟谱滑块/短信验证码，请使用可见系统原生登录窗由人工手动完成验证"
                        )
                        return result
                    if not prompted_captcha:
                        print(
                            "[舟谱登录] 检测到滑块/短信验证码，"
                            "请在弹出的浏览器窗口内手动完成验证，完成后将自动继续...",
                            file=sys.stderr,
                            flush=True,
                        )
                        prompted_captcha = True
                if not manual and any(
                    k in body for k in ("密码错误", "账号不存在", "账号或密码错误", "手机号格式")
                ):
                    result["message"] = " ".join(body.split())[:200]
                    return result
                time.sleep(1.0)

            result["url"] = _sanitize_url(page.url)
            try:
                body = page.locator("body").inner_text(timeout=1000)
                result["message"] = " ".join(body.split())[:260]
            except Exception:
                result["message"] = "等待登录超时（未捕获到 authorization cookie）"
            return result
        finally:
            with contextlib.suppress(Exception):
                browser.close()


def _bootstrap_via_uv(
    args: argparse.Namespace,
    *,
    package: str,
    engine_flag: str,
    host: str,
    account: str,
    password: str,
) -> int:
    """使用 `uv run --no-project --with <pkg>` 自动拉起隔离依赖子进程。

    凭据只通过 stdin 管道传递，绝不进 argv 或环境变量。
    """
    uv_bin = shutil.which("uv")
    if not uv_bin:
        raise RuntimeError(
            f"本机 Python 环境尚未安装 {package} 且未找到 uv。"
            f"请安装 uv 或运行 `pip install {package}`，或改用 `--token-stdin` 导入常规浏览器令牌。"
        )
    if package == "pywebview":
        print(
            "[舟谱登录] 正在按需准备系统原生桌面登录窗组件"
            "（首次需联网拉取，自动调用系统 Safari/Edge WebView）...",
            file=sys.stderr,
            flush=True,
        )
    else:
        print(
            "[舟谱登录] 正在按需准备轻量化浏览器驱动（首次约需数秒，自动复用系统 Chrome/Edge）...",
            file=sys.stderr,
            flush=True,
        )
    cmd = [
        uv_bin,
        "run",
        "--no-project",
        "--with",
        package,
        "python",
        str(Path(__file__).resolve()),
        "--out",
        str(args.out),
        "--host",
        host,
        "--timeout",
        str(args.timeout),
        "--engine",
        engine_flag,
        "--stdin-json",
    ]
    if args.cid:
        cmd += ["--cid", args.cid]
    if args.uid:
        cmd += ["--uid", args.uid]
    if args.manual:
        cmd.append("--manual")
    elif args.headless and not args.headed:
        cmd.append("--headless")
    else:
        cmd.append("--headed")
    if getattr(args, "private_webview", False):
        cmd.append("--private-webview")

    env = os.environ.copy()
    env["SMB_WEBVIEW_BOOTSTRAPPED" if package == "pywebview" else "SMB_PW_BOOTSTRAPPED"] = "1"
    env["PYTHONUTF8"] = "1"
    env.pop("SMB_ERP_PASSWORD", None)
    env.pop("SMB_ERP_ACCOUNT", None)

    stdin_payload = json.dumps(
        {"host": host, "account": account, "password": password},
        ensure_ascii=False,
    )
    proc = subprocess.run(
        cmd,
        input=stdin_payload,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=None,  # 实时透传登录/验证提示至父进程 stderr
        timeout=max(int(args.timeout) + 90, 300),
        check=False,
    )
    if proc.stdout:
        sys.stdout.write(redact_secrets(proc.stdout, [password]))
        sys.stdout.flush()
    return int(proc.returncode)


def _prefer_dedicated_browser(engine: str, *, headed: bool, manual: bool) -> bool:
    if engine == "browser":
        return True
    return engine == "auto" and manual


def _prefer_native_webview(engine: str, *, headed: bool, manual: bool) -> bool:
    if engine == "native":
        return True
    if engine in ("playwright", "browser"):
        return False
    # auto 模式：macOS / Windows 下有界面登录（含 --manual 与默认 --headed）一律优先原生 WebView
    return sys.platform in ("darwin", "win32") and (manual or headed)


def _mask_account(account: str) -> str:
    clean = account.strip()
    if not clean:
        return "manual-browser"
    if len(clean) <= 4:
        return "***"
    return f"{clean[:3]}****{clean[-2:]}"


def _mask_cid(cid: str) -> str:
    clean = (cid or "").strip()
    if not clean:
        return ""
    if len(clean) <= 4:
        return "***"
    return f"{clean[:2]}***{clean[-2:]}"


def write_token_config(
    out_path: Path,
    *,
    host: str,
    cid: str,
    uid: str,
    jwt: str,
    account: str,
    login_mode: str = "local-native",
) -> str:
    cid_clean = _clean_id(cid)
    if not cid_clean:
        raise RuntimeError("企业 CID 非法或为空，已拒绝落盘")
    uid_clean = _clean_id(uid) or "1"
    exp_iso = infer_exp_iso(jwt)
    if not exp_iso:
        raise RuntimeError(
            "该令牌不是有效的舟谱 JWT（无法解析过期时间 exp），已拒绝落盘；"
            "请确认复制的是登录后的 authorization Cookie 值"
        )
    exp_dt = datetime.fromisoformat(exp_iso.replace("Z", "+00:00"))
    if exp_dt <= datetime.now(timezone.utc):
        raise RuntimeError(f"该舟谱令牌已过期（{exp_iso}），已拒绝落盘；请重新登录获取新令牌")
    payload = {
        "_meta": {
            "software": "舟谱云管家",
            "jwt_expiry": exp_iso,
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "login_mode": login_mode,
        },
        "data_source": "zhoupu",
        "zhoupu": {
            "host": host.rstrip("/"),
            "cid": cid_clean,
            "uid": uid_clean,
            "jwt": jwt,
            "account_masked": _mask_account(account),
            "expires_at": exp_iso,
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "login_mode": login_mode,
        },
    }
    write_secure_json(out_path, payload)
    return exp_iso


def login_and_grab_jwt(
    phone: str,
    password: str,
    host: str,
    *,
    headed: bool = True,
    timeout_sec: int = 240,
    manual: bool = False,
    engine: str = "auto",
    private_mode: bool = False,
    storage_dir: Path | None = None,
    blank_check_sec: float = 20.0,
) -> dict[str, Any]:
    """兼容入口：按平台与参数分发独立原生浏览器 CDP、系统原生 WebView 或 Playwright 登录。"""
    if _prefer_dedicated_browser(engine, headed=headed, manual=manual):
        res = _login_via_dedicated_browser(
            host,
            timeout_sec,
            profile_dir=storage_dir,
        )
        if (
            res.get("ok")
            or engine == "browser"
            or res.get("error_code") != "BROWSER_CDP_UNAVAILABLE"
        ):
            return res
    if _prefer_native_webview(engine, headed=headed, manual=manual):
        return _login_via_native_webview(
            phone,
            password,
            host,
            timeout_sec,
            manual=manual,
            private_mode=private_mode,
            storage_dir=storage_dir,
            blank_check_sec=blank_check_sec,
        )
    return _login_via_python_playwright(phone, password, host, headed, timeout_sec, manual=manual)


def _read_credentials(args: argparse.Namespace) -> tuple[str, str, str]:
    host = (args.host or os.environ.get("SMB_ERP_HOST") or DEFAULT_HOST).strip()
    account = (os.environ.get("SMB_ERP_ACCOUNT") or "").strip()
    password = os.environ.get("SMB_ERP_PASSWORD") or ""

    if args.stdin_json:
        raw = sys.stdin.read().lstrip("\ufeff").strip()
        if raw:
            data = json.loads(raw)
            if isinstance(data, dict):
                account = str(data.get("account") or data.get("phone") or account).strip()
                password = str(data.get("password") or password)
                if data.get("host"):
                    host = str(data["host"]).strip()

    if not args.manual and not args.token_stdin:
        if not account and sys.stdin.isatty():
            account = input("请输入舟谱登录手机号: ").strip()
        if not password and sys.stdin.isatty():
            password = getpass.getpass("请输入舟谱登录密码（输入时不回显）: ")
    return host, account, password


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "舟谱本机自助登录抓 14 天 JWT"
            "（优先系统原生 WebView 供真人登录，支持 --token-stdin 导入令牌）"
        )
    )
    parser.add_argument(
        "--out", type=Path, required=True, help="令牌配置输出路径（原子 0600 权限）"
    )
    parser.add_argument("--host", default="", help=f"舟谱系统地址（默认 {DEFAULT_HOST}）")
    parser.add_argument("--cid", default="", help="可选：手动指定企业 CID")
    parser.add_argument("--uid", default="", help="可选：手动指定用户 UID")
    parser.add_argument(
        "--engine",
        choices=("auto", "browser", "native", "playwright"),
        default="auto",
        help=(
            "登录窗口引擎：auto（--manual 优先独立原生 Edge/Chrome CDP，失败回退 WebView）、"
            "browser、native、playwright"
        ),
    )
    parser.add_argument("--headless", action="store_true", help="优先无头模式（仅 Playwright）")
    parser.add_argument(
        "--headed", action="store_true", help="显示可见登录窗口（推荐，便于滑块验证）"
    )
    parser.add_argument(
        "--manual",
        action="store_true",
        help="零对话密码模式：直接弹出系统原生登录窗由经办人亲自输入账号密码（或扫码）并完成验证",
    )
    parser.add_argument(
        "--token-stdin",
        action="store_true",
        help=(
            "从标准输入导入在常用浏览器登录舟谱后复制的 authorization JWT"
            "（支持原始 JWT / Bearer / Cookie 串 / JSON）"
        ),
    )
    parser.add_argument(
        "--open-system-browser",
        action="store_true",
        help=(
            "直接唤起电脑原生默认非无痕浏览器（Edge/Chrome/Safari 正常窗口）打开舟谱登录页，"
            "配合 --token-stdin 导入令牌"
        ),
    )
    parser.add_argument(
        "--private-webview",
        action="store_true",
        help="仅高级排障：强制 pywebview 使用无痕隐私会话（默认禁用，因无痕易导致滑块验证失败）",
    )
    parser.add_argument("--timeout", type=int, default=240, help="等待登录完成超时秒数（默认 240）")
    parser.add_argument("--stdin-json", action="store_true", help="从标准输入读取 JSON 凭据")
    args = parser.parse_args(argv)

    result: dict[str, Any] = {
        "ok": False,
        "cid_masked": "",
        "uid": "",
        "expires_at": "",
        "captcha_detected": False,
        "error_code": "",
        "fallback_hint": "",
        "message": "",
    }
    password_for_redact = ""
    jwt_for_redact = ""
    try:
        # 路径 0：直接从 stdin 导入常用浏览器登录后复制的 14 天 JWT（零浏览器弹窗）
        if args.token_stdin:
            raw_token_text = sys.stdin.read().lstrip("\ufeff")
            parsed = parse_token_input(raw_token_text)
            host = (
                args.host
                or parsed.get("host")
                or os.environ.get("SMB_ERP_HOST")
                or DEFAULT_HOST
            ).strip()
            validate_http_url(host, allowed_hosts=ALLOWED_ZHOUPU_HOSTS, allow_http=False)
            jwt = normalize_jwt(parsed.get("jwt") or "")
            jwt_for_redact = jwt
            if not jwt:
                raise RuntimeError("stdin 中未解析到有效的舟谱 authorization JWT")
            cid, uid = infer_ids(
                jwt,
                cid_hint=args.cid or parsed.get("cid") or "",
                uid_hint=args.uid or parsed.get("uid") or "",
            )
            if not cid:
                raise RuntimeError("已解析到 JWT 但未能自动解出企业 CID，请补充 --cid 后重试")
            exp_iso = write_token_config(
                args.out,
                host=host,
                cid=cid,
                uid=uid,
                jwt=jwt,
                account="token-stdin",
                login_mode="token-supplied",
            )
            result.update(
                {
                    "ok": True,
                    "cid_masked": _mask_cid(cid),
                    "uid": uid,
                    "expires_at": exp_iso,
                    "config_path": str(args.out),
                    "message": "舟谱 14 天只读令牌已校验过期时间并原子写入本机 0600 缓存",
                }
            )
            print("RESULT:" + json.dumps(result, ensure_ascii=False))
            return 0

        host, account, password = _read_credentials(args)
        password_for_redact = password
        validate_http_url(host, allowed_hosts=ALLOWED_ZHOUPU_HOSTS, allow_http=False)
        if args.open_system_browser:
            login_url = f"{host.rstrip('/')}/saas/tologin"
            opened = webbrowser.open(login_url, new=2)
            print(
                "[舟谱登录] 已请求电脑原生默认非无痕浏览器打开："
                f"{login_url}（opened={opened}）。\n"
                "请在正常浏览器窗口亲自登录并拖过滑块后，"
                "复制 DevTools/Cookie 中的 authorization 令牌，再运行：\n"
                "  Windows: Get-Clipboard | uv run smb fetch run zhoupu"
                " --tenant default --days 30 --token-stdin\n"
                "  macOS:   pbpaste | uv run smb fetch run zhoupu"
                " --tenant default --days 30 --token-stdin",
                file=sys.stderr,
                flush=True,
            )
            result["message"] = (
                "已唤起电脑原生默认正常浏览器，请在登录后通过 --token-stdin 导入 14 天令牌"
            )
            print("RESULT:" + json.dumps(result, ensure_ascii=False))
            return 0 if opened else 1
        if not args.manual and (not account or not password):
            raise RuntimeError(
                "缺少舟谱登录手机号或密码"
                "（可通过 --manual 弹出系统原生窗口手输，或用 --token-stdin 导入常规浏览器令牌）"
            )

        headed = bool(args.manual or args.headed or not args.headless)
        use_dedicated_browser = _prefer_dedicated_browser(
            args.engine, headed=headed, manual=bool(args.manual)
        )
        use_native = _prefer_native_webview(args.engine, headed=headed, manual=bool(args.manual))
        login_res: dict[str, Any] | None = None
        login_mode = ""

        if use_dedicated_browser:
            browser_res = _login_via_dedicated_browser(
                host,
                timeout_sec=args.timeout,
                profile_dir=(args.out.parent / "browser_profile" / "zhoupu"),
            )
            if (
                not browser_res.get("ok")
                and args.engine == "auto"
                and browser_res.get("error_code") == "BROWSER_CDP_UNAVAILABLE"
            ):
                print(
                    "[舟谱登录] 独立原生浏览器 CDP 不可用，自动回退一次至系统桌面 WebView 窗口...",
                    file=sys.stderr,
                    flush=True,
                )
            else:
                login_res = browser_res
                login_mode = "local-browser-manual" if args.manual else "local-browser-auto"

        if login_res is not None:
            pass
        elif use_native:
            webview_available = False
            try:
                importlib.import_module("webview")
                webview_available = True
            except Exception:
                webview_available = False

            if not webview_available:
                if os.environ.get("SMB_WEBVIEW_BOOTSTRAPPED") == "1":
                    raise RuntimeError(
                        "系统原生登录窗组件（pywebview）引导失败；"
                        "可在常用浏览器登录舟谱后使用 `--token-stdin` 导入 14 天令牌"
                    )
                return _bootstrap_via_uv(
                    args,
                    package="pywebview",
                    engine_flag="native",
                    host=host,
                    account=account,
                    password=password,
                )

            login_res = _login_via_native_webview(
                account,
                password,
                host,
                timeout_sec=args.timeout,
                manual=bool(args.manual),
                private_mode=bool(args.private_webview),
                storage_dir=(args.out.parent / "webview_profile" / "zhoupu"),
            )
            login_mode = "local-native-manual" if args.manual else "local-native-auto"
        else:
            py_pw_available = False
            try:
                importlib.import_module("playwright")
                py_pw_available = True
            except Exception:
                py_pw_available = False

            if not py_pw_available:
                if os.environ.get("SMB_PW_BOOTSTRAPPED") == "1":
                    raise RuntimeError(
                        "Playwright 驱动引导失败，请改用默认系统原生登录窗或 --token-stdin"
                    )
                return _bootstrap_via_uv(
                    args,
                    package="playwright",
                    engine_flag="playwright",
                    host=host,
                    account=account,
                    password=password,
                )

            login_res = _login_via_python_playwright(
                account,
                password,
                host,
                headed=headed,
                timeout_sec=args.timeout,
                manual=bool(args.manual),
            )
            if (
                not args.manual
                and not login_res.get("ok")
                and login_res.get("captcha_detected")
                and not headed
            ):
                if sys.platform in ("darwin", "win32") and args.engine == "auto":
                    # 无头遇滑块：在 macOS/Windows 下自动升级为系统原生桌面 WebView 供真人完成验证
                    args.headless = False
                    args.headed = True
                    return _bootstrap_via_uv(
                        args,
                        package="pywebview",
                        engine_flag="native",
                        host=host,
                        account=account,
                        password=password,
                    )
                print(
                    "[舟谱登录] 检测到滑块验证码，自动切换为可见浏览器窗口等待人工完成验证...",
                    file=sys.stderr,
                    flush=True,
                )
                login_res = _login_via_python_playwright(
                    account,
                    password,
                    host,
                    headed=True,
                    timeout_sec=max(args.timeout, 240),
                    manual=False,
                )
            login_mode = "local-manual" if args.manual else "local-auto"

        result["captcha_detected"] = bool(login_res.get("captcha_detected"))
        if not login_res.get("ok"):
            result["error_code"] = str(login_res.get("error_code") or "")
            result["fallback_hint"] = str(login_res.get("fallback_hint") or "")
            result["message"] = redact_secrets(
                str(login_res.get("message") or "舟谱登录未完成，请核对手机号/密码或完成滑块验证"),
                [password_for_redact],
            )
            print("RESULT:" + json.dumps(result, ensure_ascii=False))
            return 1

        jwt = normalize_jwt(str(login_res.get("authorization") or ""))
        jwt_for_redact = jwt
        if not jwt:
            raise RuntimeError("登录成功但未抓到 authorization JWT")
        cid, uid = infer_ids(
            jwt,
            cid_hint=args.cid or str(login_res.get("cid") or ""),
            uid_hint=args.uid,
        )
        if not cid:
            raise RuntimeError("已拿到 JWT 但未能自动解出企业 CID，请补充 --cid 后重试")
        exp_iso = write_token_config(
            args.out,
            host=host,
            cid=cid,
            uid=uid,
            jwt=jwt,
            account=account,
            login_mode=login_mode,
        )
        result.update(
            {
                "ok": True,
                "cid_masked": _mask_cid(cid),
                "uid": uid,
                "expires_at": exp_iso,
                "config_path": str(args.out),
                "message": (
                    "舟谱登录成功，约 14 天只读令牌已原子写入本机 0600 缓存（明文密码未落盘）"
                ),
            }
        )
        print("RESULT:" + json.dumps(result, ensure_ascii=False))
        return 0
    except Exception as exc:
        result["message"] = redact_secrets(str(exc), [password_for_redact, jwt_for_redact])
        print("RESULT:" + json.dumps(result, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
