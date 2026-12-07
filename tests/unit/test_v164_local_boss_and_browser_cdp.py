"""v1.6.4 单元测试：独立非无痕原生浏览器 CDP 抓牌 + 本机免填 /setup 直达看板。"""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import stat
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from shangmao.api.app import create_app
from shangmao.auth import service as auth_service
from shangmao.auth.passwords import validate_password_policy
from shangmao.auth.qr_login import QrTicketError, RedeemedQrResult
from shangmao.auth.sessions import AuthenticatedSession

REPO_ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.unit


def _make_jwt(exp_ts: int, cid: str = "90001") -> str:
    hdr = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode().rstrip("=")
    body = (
        base64.urlsafe_b64encode(json.dumps({"cid": cid, "exp": exp_ts}).encode())
        .decode()
        .rstrip("=")
    )
    return f"{hdr}.{body}.sig"


def _load_mod(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _write_mock_cdp_browser(tmp_path: Path, expired_jwt: str, valid_jwt: str) -> tuple[Path, Path]:
    """构建本机回环 HTTP + RFC 6455 WebSocket 模拟浏览器可执行脚本。"""
    argv_file = tmp_path / "browser_argv.json"
    script = tmp_path / "mock_cdp_browser.py"
    code = f"""#!{sys.executable}
import base64, hashlib, json, signal, socket, struct, sys, time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ARGV = sys.argv[1:]
Path({str(argv_file)!r}).write_text(json.dumps(ARGV), encoding="utf-8")

port = 0
for a in ARGV:
    if a.startswith("--remote-debugging-port="):
        port = int(a.split("=", 1)[1])

stop_flag = False
def _stop(_sig, _frm):
    global stop_flag
    stop_flag = True
    raise SystemExit(0)
signal.signal(signal.SIGTERM, _stop)

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
poll_count = 0

def _recv_exact(conn, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("eof")
        buf.extend(chunk)
    return bytes(buf)

def _read_ws_text(conn):
    b1, b2 = _recv_exact(conn, 2)
    opcode = b1 & 0x0F
    if opcode == 0x8:
        return None
    masked = bool(b2 & 0x80)
    ln = b2 & 0x7F
    if ln == 126:
        (ln,) = struct.unpack("!H", _recv_exact(conn, 2))
    elif ln == 127:
        (ln,) = struct.unpack("!Q", _recv_exact(conn, 8))
    mask = _recv_exact(conn, 4) if masked else b""
    data = _recv_exact(conn, ln)
    if masked:
        data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
    return data.decode("utf-8")

def _send_ws_text(conn, text):
    payload = text.encode("utf-8")
    hdr = bytearray([0x81])
    if len(payload) < 126:
        hdr.append(len(payload))
    elif len(payload) < 65536:
        hdr.append(126)
        hdr.extend(struct.pack("!H", len(payload)))
    else:
        hdr.append(127)
        hdr.extend(struct.pack("!Q", len(payload)))
    conn.sendall(bytes(hdr) + payload)

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *args):
        pass
    def do_GET(self):
        global poll_count
        if self.path == "/json/list":
            body = json.dumps([{{
                "type": "page",
                "url": "https://portal.zhoupudata.com/saas/main",
                "webSocketDebuggerUrl": f"ws://127.0.0.1:{{port}}/devtools/page/1",
            }}]).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/devtools/page/1":
            key = self.headers.get("Sec-WebSocket-Key", "")
            sha = hashlib.sha1((key + WS_GUID).encode("ascii")).digest()
            accept = base64.b64encode(sha).decode("ascii")
            resp = (
                "HTTP/1.1 101 Switching Protocols\\r\\n"
                "Upgrade: websocket\\r\\n"
                "Connection: Upgrade\\r\\n"
                f"Sec-WebSocket-Accept: {{accept}}\\r\\n\\r\\n"
            ).encode("ascii")
            self.connection.sendall(resp)
            raw_msg = _read_ws_text(self.connection)
            if raw_msg:
                req = json.loads(raw_msg)
                poll_count += 1
                jwt_val = {expired_jwt!r} if poll_count == 1 else {valid_jwt!r}
                cookies = [
                    {{"name": "authorization", "value": jwt_val, "httpOnly": True}},
                    {{"name": "cid", "value": "90001"}},
                ]
                reply = json.dumps({{"id": req["id"], "result": {{"cookies": cookies}}}})
                _send_ws_text(self.connection, reply)
                time.sleep(0.05)
            return
        self.send_response(404)
        self.end_headers()

srv = HTTPServer(("127.0.0.1", port), Handler)
srv.serve_forever()
"""
    script.write_text(code, encoding="utf-8")
    script.chmod(0o755)
    return script, argv_file


def test_native_browser_cdp_ssrf_guard_and_cookie_polling(tmp_path: Path) -> None:
    cdp_mod = _load_mod(
        "test_cdp_mod", REPO_ROOT / "fetchers" / "_shared" / "native_browser_cdp.py"
    )
    login_mod = _load_mod(
        "test_zp_login_mod", REPO_ROOT / "fetchers" / "zhoupu" / "login_grab_jwt.py"
    )

    with pytest.raises(ValueError, match="回环"):
        cdp_mod._CdpWebSocket("ws://evil.example.com:9222/devtools/page/1")

    now = datetime.now(timezone.utc)
    expired_jwt = _make_jwt(int((now - timedelta(hours=2)).timestamp()))
    valid_jwt = _make_jwt(int((now + timedelta(days=7)).timestamp()))

    mock_exe, argv_file = _write_mock_cdp_browser(tmp_path, expired_jwt, valid_jwt)
    profile_dir = tmp_path / "isolated_edge"

    res = login_mod._login_via_dedicated_browser(
        "https://portal.zhoupudata.com",
        timeout_sec=15,
        profile_dir=profile_dir,
        startup_timeout_sec=5.0,
        poll_interval_sec=0.1,
        browser_binary=("chrome", str(mock_exe)),
    )

    assert res["ok"] is True
    assert res["authorization"] == valid_jwt
    assert res["cid"] == "90001"
    assert res["browser_kind"] == "chrome"

    argv = json.loads(argv_file.read_text(encoding="utf-8"))
    assert any(a.startswith("--remote-debugging-port=") for a in argv)
    assert "--remote-debugging-address=127.0.0.1" in argv
    assert f"--user-data-dir={profile_dir.resolve()}" in argv
    assert "--no-first-run" in argv
    assert "--no-default-browser-check" in argv
    assert "--new-window" in argv
    for forbidden in ("--incognito", "--inprivate", "--headless", "--enable-automation"):
        assert forbidden not in argv


def test_native_browser_cdp_unavailable_and_window_closed(tmp_path: Path) -> None:
    cdp_mod = _load_mod(
        "test_cdp_mod2", REPO_ROOT / "fetchers" / "_shared" / "native_browser_cdp.py"
    )

    exiting_exe = tmp_path / "exit_fast.py"
    exiting_exe.write_text(f"#!{sys.executable}\nimport sys\nsys.exit(0)\n", encoding="utf-8")
    exiting_exe.chmod(0o755)
    res_unavail = cdp_mod.launch_isolated_browser_and_poll_cookies(
        login_url="https://portal.zhoupudata.com/saas/tologin",
        target_host="portal.zhoupudata.com",
        profile_dir=tmp_path / "p1",
        cookie_extractor=lambda _c: None,
        timeout_sec=5,
        startup_timeout_sec=2.0,
        browser_binary=("msedge", str(exiting_exe)),
    )
    assert res_unavail["ok"] is False
    assert res_unavail["error_code"] == "BROWSER_CDP_UNAVAILABLE"

    close_later_exe = tmp_path / "close_during_poll.py"
    close_later_exe.write_text(
        f"""#!{sys.executable}
import json, sys, threading, time
from http.server import BaseHTTPRequestHandler, HTTPServer

port = int(
    [a.split("=", 1)[1] for a in sys.argv[1:] if a.startswith("--remote-debugging-port=")][0]
)
class H(BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def do_GET(self):
        if self.path == "/json/list":
            payload = [{{
                "type": "page",
                "url": "https://portal.zhoupudata.com/saas/tologin",
                "webSocketDebuggerUrl": f"ws://127.0.0.1:{{port}}/devtools/page/1",
            }}]
            b = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
srv = HTTPServer(("127.0.0.1", port), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
time.sleep(0.45)
sys.exit(0)
""",
        encoding="utf-8",
    )
    close_later_exe.chmod(0o755)
    res_closed = cdp_mod.launch_isolated_browser_and_poll_cookies(
        login_url="https://portal.zhoupudata.com/saas/tologin",
        target_host="portal.zhoupudata.com",
        profile_dir=tmp_path / "p2",
        cookie_extractor=lambda _c: None,
        timeout_sec=10,
        startup_timeout_sec=3.0,
        poll_interval_sec=0.2,
        browser_binary=("msedge", str(close_later_exe)),
    )
    assert res_closed["ok"] is False
    assert res_closed["error_code"] == "WINDOW_CLOSED"


def test_login_grab_jwt_manual_prefers_browser_and_falls_back_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    login_mod = _load_mod(
        "test_zp_login_mod_fb", REPO_ROOT / "fetchers" / "zhoupu" / "login_grab_jwt.py"
    )
    calls: list[str] = []

    def _fake_browser(*_a: object, **_kw: object) -> dict[str, Any]:
        calls.append("browser")
        return {
            "ok": False,
            "error_code": "BROWSER_CDP_UNAVAILABLE",
            "fallback_hint": "open_system_browser_or_token_stdin",
            "message": "no cdp",
        }

    def _fake_webview(*_a: object, **_kw: object) -> dict[str, Any]:
        calls.append("native")
        return {"ok": True, "authorization": "tok", "cid": "90001"}

    monkeypatch.setattr(login_mod, "_prefer_native_webview", lambda *_a, **_kw: True)
    monkeypatch.setattr(login_mod, "_login_via_dedicated_browser", _fake_browser)
    monkeypatch.setattr(login_mod, "_login_via_native_webview", _fake_webview)

    res = login_mod.login_and_grab_jwt(
        "",
        "",
        "https://portal.zhoupudata.com",
        manual=True,
        engine="auto",
        storage_dir=tmp_path / "prof",
    )
    assert calls == ["browser", "native"]
    assert res["ok"] is True


def test_local_enter_loopback_csrf_and_single_use_ticket(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from shangmao.api import auth_routes

    monkeypatch.setenv("SMB_ALLOW_REMOTE_SETUP", "1")
    app = create_app(config_dir=tmp_path)

    remote_c = TestClient(app, client=("192.168.1.50", 54321))
    assert remote_c.get("/local-enter?t=smb_qr_dummy_1234567890123456").status_code == 403
    assert (
        remote_c.post(
            "/api/auth/local-enter",
            headers={"X-SMB-CSRF": "1"},
            json={"token": "smb_qr_dummy_1234567890123456"},
        ).status_code
        == 403
    )

    local_c = TestClient(app)
    r_page = local_c.get("/local-enter?t=smb_qr_dummy_1234567890123456")
    assert r_page.status_code == 200
    assert "local_enter.js" in r_page.text

    assert (
        local_c.post(
            "/api/auth/local-enter",
            json={"token": "smb_qr_dummy_1234567890123456"},
        ).status_code
        == 403
    )

    used: set[str] = set()

    def _fake_redeem(raw_token: str, **_kw: object) -> RedeemedQrResult:
        if raw_token in used:
            raise QrTicketError("该一次性授权码已使用或已失效")
        used.add(raw_token)
        return RedeemedQrResult(
            qr_id=1,
            session_id=9,
            raw_session_token="smb_web_test_token_001",
            session=AuthenticatedSession(
                session_id=9,
                user_pk=1,
                tenant_id="default",
                username="boss",
                display_name="本地老板",
                role="boss",
                sales_rep_id=None,
                kind="web",
                read_only=False,
                must_change_password=False,
            ),
        )

    monkeypatch.setattr(auth_routes, "redeem_qr_ticket", _fake_redeem)

    r_ok = local_c.post(
        "/api/auth/local-enter",
        headers={"X-SMB-CSRF": "1"},
        json={"token": "smb_qr_valid_ticket_1234567890"},
    )
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["ok"] is True
    assert body["redirect"] == "/cockpit"
    assert "smb_session" in r_ok.cookies

    r_replay = local_c.post(
        "/api/auth/local-enter",
        headers={"X-SMB-CSRF": "1"},
        json={"token": "smb_qr_valid_ticket_1234567890"},
    )
    assert r_replay.status_code == 401


def test_ensure_local_boss_account_and_open_cockpit_host_guard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state: dict[str, Any] = {"admin_exists": False, "boot_calls": 0}

    monkeypatch.setattr(auth_service, "app_engine", lambda: object())
    monkeypatch.setattr(auth_service, "has_any_admin", lambda **_kw: state["admin_exists"])
    monkeypatch.setattr(auth_service, "detect_sole_data_tenant", lambda **_kw: (0, None))

    def _fake_bootstrap(**kw: Any) -> auth_service.LoginResult:
        state["boot_calls"] += 1
        state["admin_exists"] = True
        assert validate_password_policy(kw["password"], username=kw["username"]) == []
        return auth_service.LoginResult(
            session_id=1,
            raw_token="smb_web_boot",
            session=AuthenticatedSession(
                session_id=1,
                user_pk=11,
                tenant_id=kw["tenant_id"],
                username=kw["username"],
                display_name=kw["display_name"],
                role=kw["role"],
                sales_rep_id=None,
                kind="web",
                read_only=False,
                must_change_password=False,
            ),
        )

    class _FakeRow:
        def mappings(self) -> "_FakeRow":
            return self

        def first(self) -> dict[str, Any]:
            return {
                "user_pk": 11,
                "tenant_id": "default",
                "username": "boss",
                "display_name": "本地老板",
                "role": "boss",
            }

    class _FakeSess:
        def __enter__(self) -> "_FakeSess":
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def execute(self, *_a: object, **_kw: object) -> _FakeRow:
            return _FakeRow()

    monkeypatch.setattr(auth_service, "bootstrap_initial_admin", _fake_bootstrap)
    monkeypatch.setattr(auth_service, "owner_session", lambda **_kw: _FakeSess())

    r1 = auth_service.ensure_local_boss_account(runtime_dir=tmp_path)
    assert r1["created"] is True
    assert r1["username"] == "boss"
    cred_path = Path(r1["credentials_file"])
    assert cred_path.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(cred_path.stat().st_mode) == 0o600
    cred_obj = json.loads(cred_path.read_text(encoding="utf-8"))
    assert cred_obj["username"] == "boss"
    assert validate_password_policy(cred_obj["password"], username="boss") == []

    r2 = auth_service.ensure_local_boss_account(runtime_dir=tmp_path)
    assert r2["created"] is False
    assert r2["user_pk"] == 11
    assert state["boot_calls"] == 1

    proc = subprocess.run(
        [sys.executable, "-m", "shangmao.cli", "open-cockpit", "--host", "0.0.0.0", "--no-open"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 2
