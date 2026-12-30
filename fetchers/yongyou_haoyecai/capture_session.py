#!/usr/bin/env python3
"""本机自助 畅捷通好业财 只读会话抓取工具（Python Playwright 内存填表，零 argv 密码）。"""

from __future__ import annotations

import argparse
import contextlib
import importlib
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_smb_shared = Path(__file__).resolve().parent.parent / "_shared"
if _smb_shared.is_dir() and str(_smb_shared) not in sys.path:
    sys.path.insert(0, str(_smb_shared))

from readonly_guard import (  # noqa: E402
    is_readonly_request,
    redact_secrets,
    validate_http_url,
    write_secure_json,
)

SCRIPT_DIR = Path(__file__).resolve().parent
OUT_BASE = SCRIPT_DIR.parent / "token_cache"
DEFAULT_LOGIN_URL = "https://hyclogin.chanjet.com/?source=hycgw"
DEFAULT_APP_HOME = "https://hyc.chanjet.com/"


def safe_dirname(name: str) -> str:
    bad = '/\\:*?"<>|\t\n\r'
    out = "".join("_" if c in bad else c for c in name).strip()
    return out or "unnamed"


def _summarize_payload(obj: Any, prefix: str = "", depth: int = 0) -> tuple[str, int, list[str]]:
    if depth > 5:
        return "", 0, []
    if isinstance(obj, list):
        first = next((x for x in obj if isinstance(x, dict)), None)
        return prefix, len(obj), list(first.keys())[:40] if first else []
    if not isinstance(obj, dict):
        return "", 0, []
    preferred = ("rows", "records", "items", "list", "data", "resultdata", "value", "Data", "Rows")
    keys = list(obj.keys())
    for key in preferred + tuple(k for k in keys if k not in preferred):
        if key not in obj:
            continue
        path = f"{prefix}.{key}" if prefix else key
        rec_path, count, sample_keys = _summarize_payload(obj[key], path, depth + 1)
        if count:
            return rec_path, count, sample_keys
    return "", 0, []


def collect_session(
    phone: str,
    password: str,
    login_url: str,
    app_home: str,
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
                    if req.resource_type not in ("xhr", "fetch") or len(api_hits) >= 300:
                        return
                    url = resp.url
                    method = req.method
                    ro_ok, _ = is_readonly_request(
                        url, method, allowed_hosts=("chanjet.com",), allow_http=False
                    )
                    if not ro_ok:
                        return
                    ct = (resp.headers.get("content-type") or "").lower()
                    item: dict[str, Any] = {
                        "url": url,
                        "method": method,
                        "status": resp.status,
                        "contentType": ct,
                        "postData": req.post_data or "",
                        "keys": [],
                        "recordPath": "",
                        "sampleCount": 0,
                        "sampleKeys": [],
                    }
                    if "json" in ct:
                        try:
                            obj = resp.json()
                            if isinstance(obj, list):
                                item["keys"] = ["__array__", str(len(obj))]
                            elif isinstance(obj, dict):
                                item["keys"] = list(obj.keys())[:30]
                            rec_path, cnt, sk = _summarize_payload(obj)
                            item["recordPath"] = rec_path
                            item["sampleCount"] = cnt
                            item["sampleKeys"] = sk
                        except Exception:
                            pass
                    api_hits.append(item)
                except Exception:
                    pass

            page.on("response", _on_response)
            page.goto(login_url, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(2000)

            user_loc = None
            for sel in (
                'input[placeholder*="手机号"]',
                'input[placeholder*="手机"]',
                'input[placeholder*="账号"]',
                'input[placeholder*="用户名"]',
                'input[type="text"]',
            ):
                loc = page.locator(sel).first
                if loc.count():
                    user_loc = loc
                    break
            pass_loc = None
            for sel in ('input[placeholder*="密码"]', 'input[type="password"]'):
                loc = page.locator(sel).first
                if loc.count():
                    pass_loc = loc
                    break

            if user_loc is not None and pass_loc is not None:
                user_loc.fill(phone)
                pass_loc.fill(password)
                cb = page.locator('input[type="checkbox"]').first
                if cb.count():
                    with contextlib.suppress(Exception):
                        cb.check(timeout=1500)
                btn = page.locator('button:has-text("登录"), button:has-text("登 录")').first
                if btn.count():
                    btn.click()
                else:
                    pass_loc.press("Enter")
            else:
                result["errors"].append("未识别到账号密码输入框")

            page.wait_for_timeout(max(1, wait_sec) * 1000)
            with contextlib.suppress(Exception):
                page.goto(app_home, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(6000)
            if business_wait_sec > 0:
                print(
                    "[好业财登录] 请在浏览器窗口中依次点开销售、库存、客户菜单"
                    "以捕获只读查询接口...",
                    file=sys.stderr,
                    flush=True,
                )
                page.wait_for_timeout(business_wait_sec * 1000)

            result["finalUrl"] = page.url
            result["title"] = page.title()
            result["cookies"] = list(context.cookies())
            with contextlib.suppress(Exception):
                result["storage"] = page.evaluate(
                    """() => {
                        const ls = {}, ss = {};
                        for (let i = 0; i < localStorage.length; i++) {
                            const k = localStorage.key(i); ls[k] = localStorage.getItem(k);
                        }
                        for (let i = 0; i < sessionStorage.length; i++) {
                            const k = sessionStorage.key(i); ss[k] = sessionStorage.getItem(k);
                        }
                        return { ls, ss };
                    }"""
                )
            result["apiHits"] = api_hits[:300]
            cookie_names = {c.get("name") for c in result["cookies"]}
            has_session = bool({"SESSION", "ciarest", "CID"} & cookie_names)
            has_user_api = any(
                "/gw/api/v1/user/currentUser" in str(x.get("url") or "") and x.get("status") == 200
                for x in result["apiHits"]
            )
            result["ok"] = has_session or has_user_api
            return result
        finally:
            with contextlib.suppress(Exception):
                browser.close()


def pick_cookie_map(cookies: list[dict[str, Any]]) -> dict[str, str]:
    keep: dict[str, str] = {}
    for c in cookies:
        name = c.get("name")
        value = c.get("value")
        if name and isinstance(value, str) and value.strip():
            keep[str(name)] = value
    return keep


def infer_kind(url: str, keys: list[str], record_path: str) -> str:
    hay = " ".join([url, record_path] + [str(k) for k in keys]).lower()
    scores = {
        "sales": sum(
            x in hay
            for x in (
                "sale", "sales", "order", "voucher", "bill", "amount", "gross",
                "销售", "订单", "销货", "出库", "毛利",
            )
        ),
        "inventory": sum(
            x in hay
            for x in (
                "stock", "warehouse", "onhand", "quantityonhand", "existingquantity",
                "库存", "仓库", "现存",
            )
        ),
        "stores": sum(
            x in hay
            for x in (
                "customer", "consumer", "client", "partner", "store", "member",
                "客户", "门店", "往来", "会员",
            )
        ),
        "products": sum(
            x in hay
            for x in (
                "product", "goods", "sku", "barcode", "inventoryclass", "brand",
                "商品", "存货", "货品", "条码",
            )
        ),
        "staff": sum(
            x in hay
            for x in (
                "staff", "employee", "person", "salesman", "operator", "user",
                "业务员", "员工", "人员",
            )
        ),
    }
    kind, score = max(scores.items(), key=lambda x: x[1])
    return kind if score else "unknown"


def select_api_candidates(api_hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for hit in api_hits:
        url = str(hit.get("url") or "")
        method = str(hit.get("method") or "GET").upper()
        if hit.get("status") != 200 or "/gw/api/v1/" not in url:
            continue
        ro_ok, _ = is_readonly_request(
            url, method, allowed_hosts=("chanjet.com",), allow_http=False
        )
        if not ro_ok:
            continue
        key = (method, url, str(hit.get("postData") or ""))
        if key in seen:
            continue
        seen.add(key)
        record_path = str(hit.get("recordPath") or "")
        sample_keys = list(hit.get("sampleKeys") or [])
        kind = infer_kind(url, list(hit.get("keys") or []) + sample_keys, record_path)
        candidates.append(
            {
                "name": f"api_{len(candidates) + 1}",
                "method": method,
                "url": url,
                "body": str(hit.get("postData") or ""),
                "enabled": True,
                "kind": kind,
                "sample_count": int(hit.get("sampleCount") or 0),
                "sample_keys": sample_keys,
                "extract": {
                    "data_path": "value",
                    "record_path": record_path,
                    "record_type": "auto",
                },
            }
        )
    candidates.sort(key=lambda x: (x.get("kind") == "unknown", -int(x.get("sample_count") or 0)))
    return candidates[:60]


def build_exports(candidates: list[dict[str, Any]]) -> dict[str, Any]:
    exports: dict[str, Any] = {}
    for kind in ("sales", "inventory", "stores"):
        match = next(
            (
                x
                for x in candidates
                if x.get("kind") == kind and int(x.get("sample_count") or 0) > 0
            ),
            None,
        )
        exports[kind] = {
            "enabled": bool(match),
            "endpoint": match.get("name", "") if match else "",
            "method": match.get("method", "GET") if match else "GET",
            "body": match.get("body", "") if match else "",
            "record_path": (match.get("extract") or {}).get("record_path", "") if match else "",
        }
    return exports


def render_config(
    company: str, phone: str, login_url: str, app_home: str, result: dict[str, Any]
) -> dict[str, Any]:
    cookies = result.get("cookies") or []
    cookie_map = pick_cookie_map(cookies)
    candidates = select_api_candidates(result.get("apiHits") or [])
    expire_iso = (datetime.now(timezone.utc) + timedelta(hours=12)).isoformat()
    return {
        "_meta": {
            "company": company,
            "phone": phone,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "expires_at": expire_iso,
            "jwt_expiry": expire_iso,
            "tool": "yongyou_haoyecai/capture_session.py",
        },
        "data_source": "chanjet_hyc",
        "industry": "快消商贸",
        "fetch_days": 30,
        "chanjet_hyc": {
            "login_url": login_url,
            "app_home": app_home,
            "referer": app_home,
            "account": phone,
            "session": {
                "cookies": cookie_map,
                "storage": result.get("storage") or {"ls": {}, "ss": {}},
            },
            "api_discovery": {
                "final_url": result.get("finalUrl", ""),
                "title": result.get("title", ""),
                "candidates": candidates,
            },
            "exports": build_exports(candidates),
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
        "--phone",
        args.phone,
        "--login-url",
        args.login_url,
        "--app-home",
        args.app_home,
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
        description="本机自助 畅捷通好业财 只读会话抓取（Python Playwright 内存填表，零 argv 密码）"
    )
    parser.add_argument("--company", required=True, help="企业标识")
    parser.add_argument("--phone", required=True, help="登录账号")
    parser.add_argument(
        "--password",
        default=os.environ.get("SMB_ERP_PASSWORD", ""),
        help="登录密码（建议经 SMB_ERP_PASSWORD 或 --stdin-json 传入）",
    )
    parser.add_argument("--login-url", default=DEFAULT_LOGIN_URL)
    parser.add_argument("--app-home", default=DEFAULT_APP_HOME)
    parser.add_argument("--wait", type=int, default=45)
    parser.add_argument("--business-wait", type=int, default=60)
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

    validate_http_url(args.login_url, allowed_hosts=("chanjet.com",), allow_http=False)
    validate_http_url(args.app_home, allowed_hosts=("chanjet.com",), allow_http=False)

    try:
        importlib.import_module("playwright")
    except Exception:
        if os.environ.get("SMB_PW_BOOTSTRAPPED") == "1":
            print("❌ Playwright 启动失败，请确认本机已安装 Chrome/Edge", file=sys.stderr)
            return 2
        return _bootstrap_via_uv_playwright(args, password)

    try:
        result = collect_session(
            phone=args.phone,
            password=password,
            login_url=args.login_url,
            app_home=args.app_home,
            wait_sec=args.wait,
            business_wait_sec=args.business_wait,
            headed=args.headed,
        )
    except Exception as exc:
        print(f"❌ 抓取失败: {redact_secrets(str(exc), [password])}", file=sys.stderr)
        return 2

    if not result.get("ok"):
        print(
            "❌ 未检测到有效好业财登录态（未写入配置），请加 --headed 完成验证后重试",
            file=sys.stderr,
        )
        return 1

    out_path = (
        Path(args.out)
        if args.out
        else (OUT_BASE / safe_dirname(args.company) / "chanjet_hyc_config.json")
    )
    config = render_config(args.company, args.phone, args.login_url, args.app_home, result)
    write_secure_json(out_path, config)
    print(f"✅ 好业财只读会话已原子写入（0600）: {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
