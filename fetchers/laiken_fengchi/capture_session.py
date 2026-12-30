#!/usr/bin/env python3
"""本机自助·来肯蜂翅（fengchi360.com）会话抓取工具 —— 纯 Python 标准库 API 直登版。

安全约定：
1. 零第三方依赖（纯 urllib.request + CookieJar，不依赖 requests）；
2. 密码优先通过环境变量 SMB_ERP_PASSWORD 或 stdin JSON 传入，不推荐进命令行参数；
3. 会话文件使用原子 0600（O_NOFOLLOW）写入，不生成明文 .bak.* 副本。
"""

from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import ssl
import sys
import sys as _smb_sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from pathlib import Path as _smb_Path
from typing import Any
from urllib import error, parse, request
from urllib.parse import parse_qs, urljoin, urlparse

_smb_shared = _smb_Path(__file__).resolve().parent.parent / "_shared"
if _smb_shared.is_dir() and str(_smb_shared) not in _smb_sys.path:
    _smb_sys.path.insert(0, str(_smb_shared))

from readonly_guard import redact_secrets, write_secure_json  # noqa: E402

PASSPORT_HOST = "https://www.fengchi360.com"
LOGIN_URL = f"{PASSPORT_HOST}/account/Auth"
LOGON_PAGE = f"{PASSPORT_HOST}/account/logon"
DEFAULT_CAPTCHA_ID = "77a29448570d458fb31f106383850cba"
DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36"
)

SCRIPT_DIR = Path(__file__).resolve().parent
DELIVERIES_DIR = SCRIPT_DIR.parent / "token_cache"
SSL_CTX = ssl.create_default_context()

KEY_COOKIE_NAMES = (
    "tok",
    "s",
    "ASP.NET_SessionId",
    "u_n",
    "cookieId",
    "fromurl",
    "fromhost",
    "acw_tc",
)


def safe_filename(name: str) -> str:
    bad = '<>:"/\\|?*'
    out = "".join("_" if c in bad else c for c in name).strip()
    return out or "dealer"


def parse_dzurl(dzurl: str) -> dict[str, Any]:
    if not dzurl:
        return {}
    abs_url = urljoin(PASSPORT_HOST, dzurl)
    qs = parse_qs(urlparse(abs_url).query)
    flat = {k: v[0] if v else "" for k, v in qs.items()}
    return {
        "raw": dzurl,
        "absolute": abs_url,
        "path": urlparse(abs_url).path,
        "params": flat,
    }


def fetch_fengchi_session(phone: str, password: str, login_type: int = 1) -> dict[str, Any]:
    """纯标准库直连 POST /account/Auth 获取只读会话令牌。"""
    jar = http.cookiejar.CookieJar()
    opener = request.build_opener(
        request.HTTPCookieProcessor(jar),
        request.HTTPSHandler(context=SSL_CTX),
    )
    base_headers = {
        "User-Agent": DEFAULT_UA,
        "Accept": "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Origin": PASSPORT_HOST,
        "Referer": LOGON_PAGE,
        "X-Requested-With": "XMLHttpRequest",
    }

    try:
        req_get = request.Request(LOGON_PAGE, headers=base_headers, method="GET")
        with opener.open(req_get, timeout=15) as resp:
            resp.read(4096)
    except Exception as exc:
        print(f"[!] 预热登录页失败（不致命，继续）: {exc}", file=sys.stderr)

    payload = parse.urlencode(
        {
            "username": phone,
            "password": password,
            "piccode": "",
            "captchaid": DEFAULT_CAPTCHA_ID,
            "vcode": "",
            "type": str(login_type),
        }
    ).encode("utf-8")
    post_headers = {
        **base_headers,
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
    }
    req_post = request.Request(LOGIN_URL, data=payload, headers=post_headers, method="POST")
    try:
        with opener.open(req_post, timeout=20) as resp:
            status_code = resp.getcode()
            raw_bytes = resp.read()
    except error.HTTPError as exc:
        status_code = exc.code
        raw_bytes = exc.read()
    except error.URLError as exc:
        raise RuntimeError(f"连接来肯蜂翅失败：{exc.reason}") from exc

    text = raw_bytes.decode("utf-8", errors="replace")
    print(f"    HTTP {status_code}  Content-Length={len(raw_bytes)}", flush=True)
    try:
        body = json.loads(text)
    except ValueError as exc:
        raise RuntimeError(f"服务端返回非 JSON（可能触发风控）：{text[:300]}") from exc

    if not body.get("success"):
        msg = body.get("msg") or body.get("message") or "登录失败"
        needv = body.get("needvcode")
        hint = "（触发图形/易盾验证码，请人工浏览器登录后再试）" if needv else ""
        raise RuntimeError(f"登录失败：{msg} {hint}")

    cookies = []
    key_cookies = dict.fromkeys(KEY_COOKIE_NAMES, "")
    for c in jar:
        cookies.append(
            {
                "name": c.name,
                "value": c.value or "",
                "domain": c.domain,
                "path": c.path or "/",
                "expires": c.expires,
            }
        )
        if c.name in key_cookies:
            key_cookies[c.name] = c.value or ""

    if body.get("token") and not key_cookies["tok"]:
        key_cookies["tok"] = body["token"]
    if body.get("sign") and not key_cookies["s"]:
        key_cookies["s"] = body["sign"]

    dzurl_parsed = parse_dzurl(body.get("dzurl", ""))
    return {
        "success": True,
        "msg": body.get("msg", ""),
        "needvcode": body.get("needvcode", False),
        "token": body.get("token", ""),
        "sign": body.get("sign", ""),
        "dzurl": body.get("dzurl", ""),
        "dzurl_parsed": dzurl_parsed,
        "companydata": body.get("companydata", {}),
        "is_try": body.get("is_try", False),
        "cookies": cookies,
        "key_cookies": key_cookies,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "phone": phone,
    }


def build_config(result: dict[str, Any], company_label: str) -> dict[str, Any]:
    cd = result.get("companydata") or {}
    dz = result.get("dzurl_parsed") or {}
    dz_params = dz.get("params") or {}
    expire_iso = (datetime.now(timezone.utc) + timedelta(days=14)).isoformat()

    return {
        "_meta": {
            "company_label": company_label,
            "company_id_from_server": cd.get("companyid"),
            "company_name_from_server": cd.get("companyname"),
            "fetched_at": result["fetched_at"],
            "expires_at": expire_iso,
            "jwt_expiry": expire_iso,
            "note": "蜂翅 tok/sign 为会话凭据，约 14 天有效，过期后重登更新（不含明文密码）",
        },
        "industry": "快消商贸",
        "data_source": "fengchi",
        "fetch_days": 30,
        "fengchi": {
            "host": "https://stable.fengchi360.com",
            "passport_host": PASSPORT_HOST,
            "api_base": "https://stable.fengchi360.com/v_stable/api.cc",
            "login_mode": "api_direct",
            "tok": result["token"],
            "sign": result["sign"],
            "dzurl": result["dzurl"],
            "dzurl_absolute": dz.get("absolute", ""),
            "dzurl_params": dz_params,
            "companyid": dz_params.get("companyid") or str(cd.get("companyid", "")),
            "opid": dz_params.get("username") or str(cd.get("opid", "")),
            "release_version": cd.get("releaseversion", "stable"),
            "lk_version": cd.get("lk_version"),
            "lk_version_name": cd.get("lk_version_name"),
            "key_cookies": result["key_cookies"],
            "all_cookies": result["cookies"],
        },
    }


def main() -> None:
    ap = argparse.ArgumentParser(
        description="来肯蜂翅会话抓取（纯标准库 API 直登版；密码经 SMB_ERP_PASSWORD 环境变量传入）"
    )
    ap.add_argument("--company", required=True, help="企业标识（用于默认输出目录名）")
    ap.add_argument("--phone", required=True, help="蜂翅手机号 / 操作员账号")
    ap.add_argument(
        "--password",
        default=os.environ.get("SMB_ERP_PASSWORD", ""),
        help="蜂翅密码（建议经 SMB_ERP_PASSWORD 环境变量传入，不进命令行）",
    )
    ap.add_argument(
        "--type",
        dest="login_type",
        type=int,
        default=1,
        choices=(1, 2),
        help="1=手机号（默认）；2=操作员账号",
    )
    ap.add_argument("--out", default=None, help="自定义输出路径（原子 0600 写入）")
    ap.add_argument("--no-write", action="store_true", help="只打印，不写文件")
    args = ap.parse_args()

    if not args.password:
        print("❌ 缺少登录密码（请经环境变量 SMB_ERP_PASSWORD 传入）", file=sys.stderr)
        sys.exit(2)

    company_label = args.company.strip()
    try:
        result = fetch_fengchi_session(args.phone, args.password, args.login_type)
    except Exception as exc:
        print(f"\n❌ {redact_secrets(str(exc), [args.password])}", file=sys.stderr)
        sys.exit(2)

    config = build_config(result, company_label)
    if args.no_write:
        print("[--no-write] 认证通过，跳过写文件。")
        return

    out_path = (
        Path(args.out)
        if args.out
        else (DELIVERIES_DIR / safe_filename(company_label) / "fengchi_config.json")
    )
    write_secure_json(out_path, config)
    print(f"✅ 来肯蜂翅会话已原子写入（0600）：{out_path}")


if __name__ == "__main__":
    main()
