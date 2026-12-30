#!/usr/bin/env python3
"""本机自助益分销经销商版只读会话抓取工具（Python Playwright 内存填表，零 argv 密码）。"""

from __future__ import annotations

import argparse
import base64
import contextlib
import json
import os
import shutil
import subprocess
import sys
import sys as _smb_sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_smb_shared = Path(__file__).resolve().parent.parent / "_shared"
if _smb_shared.is_dir() and str(_smb_shared) not in _smb_sys.path:
    _smb_sys.path.insert(0, str(_smb_shared))

from readonly_guard import (  # noqa: E402
    is_readonly_request,
    redact_secrets,
    validate_http_url,
    write_secure_json,
)

SCRIPT_DIR = Path(__file__).resolve().parent
OUT_BASE = SCRIPT_DIR.parent / "token_cache"
DEFAULT_LOGIN_URL = "https://kdsa1.wilmar.cn"
DEFAULT_API_BASE = "https://kdsa1-api.wilmar.cn"
CST = timezone(timedelta(hours=8))


def safe_dirname(name: str) -> str:
    bad = '/\\:*?"<>|\t\n\r'
    out = "".join("_" if c in bad else c for c in name).strip()
    return out or "unnamed"


def decode_jwt_payload(authorization: str) -> dict[str, Any]:
    token = (authorization or "").replace("Bearer ", "", 1).strip()
    parts = token.split(".")
    if len(parts) < 2:
        return {}
    payload = parts[1] + "=" * ((4 - len(parts[1]) % 4) % 4)
    try:
        decoded = json.loads(base64.urlsafe_b64decode(payload.encode("utf-8")))
        return decoded if isinstance(decoded, dict) else {}
    except Exception:
        return {}


def jwt_expiry_utc(payload: dict[str, Any]) -> str:
    exp = payload.get("exp")
    if not exp:
        return ""
    return datetime.fromtimestamp(int(exp), timezone.utc).isoformat()


def jwt_expiry_cst(payload: dict[str, Any]) -> str:
    exp = payload.get("exp")
    if not exp:
        return ""
    return datetime.fromtimestamp(int(exp), CST).isoformat(timespec="seconds")


def collect_session(
    account: str,
    password: str,
    login_url: str,
    wait_sec: int,
    business_wait_sec: int,
    headed: bool,
) -> dict[str, Any]:
    from playwright.sync_api import sync_playwright

    result: dict[str, Any] = {
        "ok": False,
        "finalUrl": "",
        "title": "",
        "cookies": [],
        "storage": {"ls": {}, "ss": {}},
        "apiHits": [],
        "errors": [],
    }
    api_hits: list[dict[str, Any]] = []

    with sync_playwright() as p:
        browser = None
        for channel in ("chrome", "msedge", None):
            try:
                kwargs: dict[str, Any] = {"headless": not headed}
                if channel is not None:
                    kwargs["channel"] = channel
                browser = p.chromium.launch(**kwargs)
                break
            except Exception:
                continue
        if browser is None:
            raise RuntimeError("无法启动本机 Chrome/Edge 浏览器")

        try:
            context = browser.new_context()
            page = context.new_page()

            def _on_response(resp: Any) -> None:
                try:
                    req = resp.request
                    if req.resource_type not in ("xhr", "fetch") or len(api_hits) >= 500:
                        return
                    url = resp.url
                    if "kdsa1-api.wilmar.cn/api/" not in url:
                        return
                    ro_ok, _ = is_readonly_request(
                        url, req.method, allowed_hosts=("wilmar.cn",), allow_http=False
                    )
                    if not ro_ok:
                        return
                    api_hits.append(
                        {
                            "url": url,
                            "method": req.method,
                            "status": resp.status,
                            "postData": req.post_data or "",
                            "contentType": resp.headers.get("content-type") or "",
                        }
                    )
                except Exception:
                    pass

            page.on("response", _on_response)
            page.goto(login_url, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(2000)

            text_inputs = page.locator('input[type="text"], input:not([type])')
            pwd_input = page.locator('input[type="password"]').first
            if text_inputs.count():
                text_inputs.nth(0).fill(account)
            if pwd_input.count():
                pwd_input.fill(password)

            checks = page.locator('input[type="checkbox"]')
            for i in range(checks.count()):
                with contextlib.suppress(Exception):
                    checks.nth(i).check(timeout=1000)

            login_btn = page.locator('button:has-text("登录"), button:has-text("登 录")').first
            if login_btn.count():
                login_btn.click()

            page.wait_for_timeout(max(1, wait_sec) * 1000)
            for nav_url in (
                "https://kdsa1.wilmar.cn/#/sedoOrderReport/list",
                "https://kdsa1.wilmar.cn/#/purchase/order/OrderDetailReport",
                "https://kdsa1.wilmar.cn/#/InventoryReport/InventoryAccountDetail",
            ):
                with contextlib.suppress(Exception):
                    page.goto(nav_url, wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(5000)
            if business_wait_sec > 0:
                page.wait_for_timeout(business_wait_sec * 1000)

            result["finalUrl"] = page.url
            result["title"] = page.title()
            result["cookies"] = list(context.cookies())
            with contextlib.suppress(Exception):
                result["storage"] = page.evaluate(
                    """() => {
                        const ls = {}, ss = {};
                        for (let i = 0; i < localStorage.length; i++) {
                            const k = localStorage.key(i);
                            ls[k] = localStorage.getItem(k);
                        }
                        for (let i = 0; i < sessionStorage.length; i++) {
                            const k = sessionStorage.key(i);
                            ss[k] = sessionStorage.getItem(k);
                        }
                        return { ls, ss };
                    }"""
                )
            ss = (result.get("storage") or {}).get("ss") or {}
            result["apiHits"] = api_hits
            result["ok"] = bool(ss.get("token") or ss.get("WMP_token"))
            return result
        finally:
            with contextlib.suppress(Exception):
                browser.close()


def render_config(company: str, account: str, result: dict[str, Any]) -> dict[str, Any]:
    ss = (result.get("storage") or {}).get("ss") or {}
    authorization = str(ss.get("token") or ss.get("WMP_token") or "")
    payload = decode_jwt_payload(authorization)
    profile: dict[str, Any] = {}
    for key in ("WMP_user_profile", "mall_profile"):
        value = ss.get(key)
        if value:
            try:
                parsed = json.loads(value)
                if isinstance(parsed, dict):
                    profile = parsed
                    break
            except Exception:
                pass
    business_lines = []
    if ss.get("WMP_getBissniss"):
        try:
            business_lines = json.loads(ss["WMP_getBissniss"])
        except Exception:
            business_lines = []
    exp_utc = jwt_expiry_utc(payload)
    return {
        "_meta": {
            "software": "益分销经销商版",
            "input_company_name": company,
            "actual_company_name": profile.get("CompanyName") or "",
            "portal_url": DEFAULT_LOGIN_URL,
            "api_base": DEFAULT_API_BASE,
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "expires_at": exp_utc,
            "jwt_expiry": exp_utc,
            "jwt_expiry_cst": jwt_expiry_cst(payload),
            "account": account,
            "tool": "yifenxiao/capture_session.py",
        },
        "data_source": "yifenxiao",
        "industry": "快消商贸",
        "fetch_days": 30,
        "yifenxiao": {
            "portal_url": DEFAULT_LOGIN_URL,
            "api_base": DEFAULT_API_BASE,
            "identity": {
                "user_id": profile.get("Id"),
                "user_name": profile.get("UserName") or account,
                "display_name": profile.get("Name"),
                "company_id": profile.get("CompanyId") or payload.get("companyid"),
                "company_name": profile.get("CompanyName"),
                "org_id": profile.get("OrgId"),
                "org_name": profile.get("OrgName"),
            },
            "business_lines": business_lines,
            "session": {
                "authorization": authorization,
                "jwt_payload": payload,
                "cookies": result.get("cookies") or [],
                "session_storage": ss,
            },
            "default_headers": {
                "authorization": authorization,
                "dms-platform": "web-kds",
                "accept-language": "c=zh-CN|uic=zh-CN",
                "x-requested-with": "XMLHttpRequest",
                "content-type": "application/json; charset=UTF-8",
                "referer": "https://kdsa1.wilmar.cn/",
            },
            "captured_apis": result.get("apiHits") or [],
        },
    }


def _bootstrap_via_uv_playwright(args: argparse.Namespace, password: str) -> int:
    uv_bin = shutil.which("uv")
    if not uv_bin:
        print("❌ 本机缺少 Python playwright 且未找到 uv，请先安装 playwright", file=sys.stderr)
        return 2
    cmd = [
        uv_bin,
        "run",
        "--no-project",
        "--with",
        "playwright",
        "python",
        str(Path(__file__).resolve()),
        "--company",
        args.company,
        "--account",
        args.account,
        "--login-url",
        args.login_url,
        "--wait",
        str(args.wait),
        "--business-wait",
        str(args.business_wait),
        "--stdin-json",
    ]
    if args.headed:
        cmd.append("--headed")
    if args.out:
        cmd += ["--out", args.out]
    env = os.environ.copy()
    env["SMB_PW_BOOTSTRAPPED"] = "1"
    env.pop("SMB_ERP_PASSWORD", None)
    proc = subprocess.run(
        cmd,
        input=json.dumps({"password": password}, ensure_ascii=False),
        env=env,
        text=True,
        timeout=max(args.wait + args.business_wait + 120, 240),
        check=False,
    )
    return int(proc.returncode)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="本机自助益分销只读会话抓取（Python Playwright 内存填表，零 argv 密码）"
    )
    parser.add_argument("--company", required=True)
    parser.add_argument("--account", required=True)
    parser.add_argument("--password", default=os.environ.get("SMB_ERP_PASSWORD", ""))
    parser.add_argument("--login-url", default=DEFAULT_LOGIN_URL)
    parser.add_argument("--wait", type=int, default=60)
    parser.add_argument("--business-wait", type=int, default=30)
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--out", default="")
    parser.add_argument("--stdin-json", action="store_true")
    args = parser.parse_args()

    password = args.password
    if args.stdin_json:
        raw = sys.stdin.read().lstrip("\ufeff").strip()
        if raw:
            obj = json.loads(raw)
            if isinstance(obj, dict) and obj.get("password"):
                password = str(obj["password"])

    if not password:
        print("❌ 缺少登录密码（请经 SMB_ERP_PASSWORD 或 --stdin-json 传入）", file=sys.stderr)
        return 2

    validate_http_url(args.login_url, allowed_hosts=("wilmar.cn",), allow_http=False)

    try:
        __import__("playwright")
    except Exception:
        if os.environ.get("SMB_PW_BOOTSTRAPPED") == "1":
            print("❌ Playwright 启动失败，请确认本机已安装 Chrome/Edge", file=sys.stderr)
            return 2
        return _bootstrap_via_uv_playwright(args, password)

    try:
        result = collect_session(
            args.account, password, args.login_url, args.wait, args.business_wait, args.headed
        )
    except Exception as exc:
        print(f"❌ 益分销会话抓取失败: {redact_secrets(str(exc), [password])}", file=sys.stderr)
        return 2

    if not result.get("ok"):
        print(
            "❌ 未捕获到益分销有效 token（未写入配置），请加 --headed 完成验证后重试",
            file=sys.stderr,
        )
        return 1

    config = render_config(args.company, args.account, result)
    out_path = (
        Path(args.out)
        if args.out
        else (OUT_BASE / safe_dirname(args.company) / "yifenxiao_config.json")
    )
    write_secure_json(out_path, config)
    print(f"✅ 益分销只读会话已原子写入（0600）: {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
