#!/usr/bin/env python3
"""本机自助 用友畅捷通 T+ 会话抓取工具 (Plan B 版)。

改进点 vs 旧版:
1. auto-nav 不再注入 iframe (会被 T+ 清掉),改成在 context 里新开 tab 直接打开报表 URL
2. 报表页加载后,递归穿透 (iframe -> 内层 iframe) 找"查询/搜索"按钮自动点击触发数据请求
3. 接口分类排除 RefInfo / captions / search / GetSearchPlan 等辅助接口,只保留真正的报表数据接口
4. exports 选接口时优先选 GetReportData / ReportApi / GetGridData 这类典型业务接口
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import re
import sys
import sys as _smb_sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from pathlib import Path as _smb_Path
from typing import Any
from urllib.parse import urlparse

_smb_shared = _smb_Path(__file__).resolve().parent.parent / '_shared'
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
DEFAULT_APP_HOME = ""

# (label, path, kind_hint, is_report)
#   kind_hint: 此菜单期望抓到的业务类别(用于命中校验)
#   is_report : 是否需要点"查询"按钮(报表类 True,档案列表类 False,列表页自动加载)
AUTO_NAV_TARGETS = [
    (
        "往来单位档案",
        "BAPView/BaseInfoList.aspx?sysId=aa&mId=aa1003&pId=baseInfoList&SourceType=FromMenu",
        "stores",
        False,
    ),
    (
        "现存量查询",
        "BAPView/ReportWithSimpleSearch.aspx?ReportName=ST_CurrentStockRpt",
        "inventory",
        True,
    ),
    (
        "销售出库单明细表",
        "BAPView/ReportWithSimpleSearch.aspx?ReportName=ST_SaleDispatchDetailRpt",
        "sales",
        True,
    ),
    (
        "销售出库单统计表",
        "BAPView/ReportWithSimpleSearch.aspx?ReportName=ST_SaleDispatchSumRpt",
        "sales",
        True,
    ),
    (
        "销售订单明细表",
        "BAPView/ReportWithSimpleSearch.aspx?ReportName=SA_SaleOrderDetailRpt",
        "sales",
        True,
    ),
    (
        "业务员毛利分析",
        "BAPView/ReportWithSimpleSearch.aspx?ReportName=SA_GrossProfitAnalysisRpt",
        "sales",
        True,
    ),
    (
        "采购入库单明细表",
        "BAPView/ReportWithSimpleSearch.aspx?ReportName=ST_PurchaseReceiveDetailRpt",
        "purchase",
        True,
    ),
    (
        "应收明细账",
        "BAPView/ReportWithSimpleSearch.aspx?ReportName=ARAP_ReceiveAccountDetailRpt",
        "receivable",
        True,
    ),
    (
        "应收账龄分析",
        "BAPView/ReportWithSimpleSearch.aspx?ReportName=ARAP_ReceiveAgeAnalysisSumRpt",
        "receivable",
        True,
    ),
    (
        "存货档案",
        "BAPView/BaseInfoList.aspx?sysId=aa&mId=aa1002&pId=baseInfoList&SourceType=FromMenu",
        "products",
        False,
    ),
]

# 排除关键词:命中即视为"辅助接口",不进入候选
NOISE_PATTERNS = (
    "/RefInfo/",                    # 参照下拉数据
    "captions",                     # 表头字段定义
    "refFields", "refbaseinfo",     # 参照字段
    "GetSearchPlan", "GetOnlySearchPlan", "GetSearchPlanItemData",  # 查询方案
    "GetSearchGroupItems",          # 查询分组
    "GetMsgNotifyList", "UpdateMessageCount",                       # 消息
    "GetTodoJson", "GetIndicator", "GetIndicatorInfo",              # 首页指标卡
    "GetPublishMenus", "GetPublishLocations", "HasMBAuth",          # 移动报表
    "GetUserSolution", "GetAccountsByUserLogin", "GetPersonName",   # 用户/账套
    "GetUserAllWizard", "GetUserFubaoSet", "GetFuBaoArguemnt",      # 用户向导
    "GetReportConfig",              # 报表配置
    "LoadPortalData", "GetVersionNum", "getPortalLogo", "GetAccInformation",
    "GetAdvert", "ShowCreateAccount", "GetPortalSkinAll", "GetB2BHostUrl",
    "GetMarketingOrgans", "AjaxGetRedirect", "GetAppSetup",
    "IsUseNewDesktop", "IsEnterpriseAdmin", "GetOrgNameInfos",
    "/getLogo",
    "Init.InitNavigation",          # 导航元数据
    "GetItem",                      # 单项查询
    "Ufida.T.EAP.Portal.UIP.Portal,Ufida.T.EAP.Portal.UIP.ashx",  # portal自身接口
)

# 真业务接口的"加分"关键词:命中越多优先级越高
BUSINESS_HINTS = (
    "GetReportData", "ReportApi/GetGridData", "ReportApi/QueryData",
    "GetReport", "QueryReport", "BAPView/Service",
    "ReportData", "GridData", "ListData",
    "GetDataList", "QueryDataList",
    "PartnerList", "BaseInfoList",  # 档案列表
    "SaleDispatch", "SaleOrder", "PurchaseReceive", "CurrentStock",
    "ReceiveAccount", "ReceiveAge", "GrossProfit",
)


def safe_dirname(name: str) -> str:
    bad = '/\\:*?"<>|\t\n\r'
    out = "".join("_" if c in bad else c for c in name).strip()
    return out or "unnamed"


def same_site(url: str, base_url: str) -> bool:
    return urlparse(url).netloc == urlparse(base_url).netloc


def pick_cookie_map(cookies: list[dict[str, Any]]) -> dict[str, str]:
    keep: dict[str, str] = {}
    for c in cookies:
        name = c.get("name")
        value = c.get("value")
        if name and isinstance(value, str) and value:
            keep[name] = value
    return keep


def find_record_sample(
    payload: Any, prefix: str = "", depth: int = 0
) -> tuple[str, int, list[str]]:
    if depth > 5:
        return "", 0, []
    if isinstance(payload, list):
        first = next((x for x in payload if isinstance(x, dict)), None)
        if first:
            return prefix, len(payload), list(first.keys())[:40]
        return prefix, len(payload), []
    if not isinstance(payload, dict):
        return "", 0, []

    preferred = ("rows", "records", "items", "list", "data", "resultdata", "value", "Data", "Rows")
    keys = list(payload.keys())
    for key in preferred + tuple(k for k in keys if k not in preferred):
        if key not in payload:
            continue
        path = f"{prefix}.{key}" if prefix else key
        record_path, count, sample_keys = find_record_sample(payload[key], path, depth + 1)
        if count:
            return record_path, count, sample_keys
    return "", 0, []


def infer_kind_from_referer(referer: str) -> str:
    """根据触发请求的来源页(referer或frame url)猜分类。"""
    r = (referer or "").lower()
    if "currentstock" in r or "stockrpt" in r or "现存" in r or "/aa1023" in r:
        return "inventory"
    if "saledispatch" in r or "saleorder" in r or "grossprofit" in r or "salesrpt" in r:
        return "sales"
    if "purchasereceive" in r or "purchaserpt" in r:
        return "purchase"
    if "receiveaccount" in r or "receiveage" in r or "arap_" in r:
        return "receivable"
    if "baseinfolist.aspx" in r and "aa1003" in r:
        return "stores"
    if "baseinfolist.aspx" in r and "aa1002" in r:
        return "products"
    if "partnerlist" in r:
        return "stores"
    return "unknown"


def infer_kind(url: str, keys: list[str], record_path: str, referer: str = "") -> str:
    # 1) 先用 referer/frame 上下文(最可靠)
    by_ref = infer_kind_from_referer(referer)
    if by_ref != "unknown":
        return by_ref
    # 2) 兜底再用关键词
    hay = " ".join([url, record_path] + [str(k) for k in keys]).lower()
    scores = {
        "sales": sum(
            x in hay for x in ("saledispatch", "saleorder", "grossprofit", "销售", "出库", "毛利")
        ),
        "inventory": sum(
            x in hay
            for x in (
                "currentstock", "stockrpt", "warehouse", "onhand", "existingquantity",
                "库存", "现存",
            )
        ),
        "stores": sum(
            x in hay
            for x in ("partnerlist", "customer", "client", "partner", "客户", "门店", "往来")
        ),
        "products": sum(
            x in hay
            for x in ("inventoryclass", "product", "sku", "barcode", "商品", "存货")
        ),
        "purchase":   sum(x in hay for x in ("purchasereceive", "purchaserpt", "采购", "入库")),
        "receivable": sum(x in hay for x in ("receiveaccount", "receiveage", "应收", "账龄")),
    }
    kind, score = max(scores.items(), key=lambda x: x[1])
    return kind if score else "unknown"


def is_noise(url: str) -> bool:
    return any(p in url for p in NOISE_PATTERNS)


def business_score(url: str) -> int:
    s = 0
    for h in BUSINESS_HINTS:
        if h in url:
            s += 2
    # /tapi/v1/ 或 /tplusapi/ + 带 ReportName 的也加分
    if "/tapi/v1/" in url:
        s += 1
    if "ReportName=" in url:
        s += 1
    return s


def select_api_candidates(
    api_hits: list[dict[str, Any]], app_home: str
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for hit in api_hits:
        url = hit.get("url") or ""
        status = hit.get("status")
        if status != 200 or not same_site(url, app_home):
            continue
        if "/tplusapi/" not in url and "/ajaxpro/" not in url and "/tapi/" not in url:
            continue
        if is_noise(url):
            continue
        ro_ok, _ro_reason = is_readonly_request(
            url,
            hit.get("method", "GET"),
            allowed_hosts=(urlparse(app_home).hostname or "",),
            allow_http=True,
        )
        if not ro_ok:
            continue
        key = (hit.get("method", "GET"), url, hit.get("post_data", ""))
        if key in seen:
            continue
        seen.add(key)
        name = re.sub(r"[^a-zA-Z0-9]+", "_", url.split("/")[-1])[:40].strip("_") or "api"
        candidates.append({
            "name": f"api_{len(candidates) + 1}_{name}",
            "method": hit.get("method", "GET"),
            "url": url,
            "body": hit.get("post_data", ""),
            "enabled": True,
            "kind": hit.get("kind", "unknown"),
            "sample_count": hit.get("sample_count", 0),
            "sample_keys": hit.get("sample_keys", []),
            "referer": hit.get("referer", ""),
            "business_score": business_score(url),
            "extract": {
                "data_path": "",
                "record_path": hit.get("record_path", ""),
                "record_type": "auto",
            },
        })
    # 排序: 已知kind优先 > business_score高优先 > sample_count多优先
    candidates.sort(key=lambda x: (
        x.get("kind") == "unknown",
        -int(x.get("business_score") or 0),
        -int(x.get("sample_count") or 0),
    ))
    return candidates[:100]


def build_exports(candidates: list[dict[str, Any]]) -> dict[str, Any]:
    exports: dict[str, Any] = {}
    for kind in ("sales", "inventory", "stores", "products", "purchase", "receivable"):
        # 选有数据 + business_score 高 + 是 POST(报表通常 POST) 的接口
        pool = [
            x
            for x in candidates
            if x.get("kind") == kind
            and (x.get("sample_count") or 0) > 0
            and (x.get("business_score") or 0) > 0
        ]
        if not pool:
            # 兜底:只要 kind 命中即可
            pool = [
                x for x in candidates if x.get("kind") == kind and (x.get("sample_count") or 0) > 0
            ]
        match = pool[0] if pool else None
        exports[kind] = {
            "enabled": bool(match),
            "endpoint": match.get("name", "") if match else "",
            "method": match.get("method", "GET") if match else "GET",
            "url": match.get("url", "") if match else "",
            "body": match.get("body", "") if match else "",
            "record_path": (match.get("extract") or {}).get("record_path", "") if match else "",
            "sample_count": match.get("sample_count", 0) if match else 0,
            "sample_keys": match.get("sample_keys", []) if match else [],
        }
    return exports


async def click_query_in_page(target_page: Any, label: str, log: list[str]) -> bool:
    """递归穿透 target_page 及其所有 iframe,找'查询/搜索'按钮点击。"""
    selectors = [
        'button:has-text("查询")',
        'a:has-text("查询")',
        'input[type="button"][value="查询"]',
        'input[type="submit"][value="查询"]',
        'span:has-text("查询")',
        'button:has-text("搜索")',
        'a:has-text("搜索")',
        '[id$="btnSearch"]',
        '[id*="btnQuery"]',
        '[id*="btnSearch"]',
        '[onclick*="search" i]',
        '[onclick*="query" i]',
    ]
    # 先试主页面
    contexts: list[tuple[str, Any]] = [("main", target_page)]
    # 加上所有 frame(递归)
    with contextlib.suppress(Exception):
        for fr in target_page.frames:
            contexts.append((fr.url[-50:], fr))

    for ctx_name, ctx in contexts:
        for sel in selectors:
            try:
                loc = ctx.locator(sel).first
                if await loc.count():
                    try:
                        await loc.click(timeout=3000)
                        log.append(f"     [{label}] 在 {ctx_name} 找到并点击: {sel}")
                        return True
                    except Exception:
                        continue
            except Exception:
                continue
    log.append(f"     [{label}] 未找到查询按钮,跳过点击 (报表可能自动加载)")
    return False


async def collect_session(phone: str, password: str, app_home: str, wait_sec: int,
                          business_wait_sec: int, headed: bool, auto_nav: bool,
                          per_report_wait: int) -> dict[str, Any]:
    try:
        from playwright.async_api import async_playwright
    except Exception:
        print(
            "❌ 缺少 python playwright。先执行: "
            "python3 -m pip install --user playwright && python3 -m playwright install chromium"
        )
        sys.exit(1)

    parsed = urlparse(app_home)
    base_origin = f"{parsed.scheme}://{parsed.netloc}/tplus/"

    async with async_playwright() as p:
        browser = None
        for channel in ("chrome", "msedge", None):
            try:
                kwargs: dict[str, Any] = {"headless": not headed}
                if channel is not None:
                    kwargs["channel"] = channel
                browser = await p.chromium.launch(**kwargs)
                break
            except Exception:
                continue
        if browser is None:
            raise RuntimeError("无法启动本机 Chrome/Edge 浏览器")
        context = await browser.new_context(
            viewport={"width": 1365, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
            ),
        )
        page = await context.new_page()
        api_hits: list[dict[str, Any]] = []

        async def on_response(resp: Any) -> None:
            try:
                req = resp.request
                if req.resource_type not in ("xhr", "fetch") or len(api_hits) >= 1200:
                    return
                ct = (resp.headers.get("content-type") or "").lower()
                # 取 referer(用于精确分类)
                referer = ""
                with contextlib.suppress(Exception):
                    referer = (req.headers or {}).get("referer", "") or ""
                # 也参考 frame URL
                frame_url = ""
                with contextlib.suppress(Exception):
                    fr = req.frame
                    if fr:
                        frame_url = fr.url
                ctx_url = referer or frame_url

                item: dict[str, Any] = {
                    "url": resp.url,
                    "method": req.method,
                    "status": resp.status,
                    "content_type": ct,
                    "post_data": req.post_data or "",
                    "referer": ctx_url,
                    "keys": [],
                    "record_path": "",
                    "sample_count": 0,
                    "sample_keys": [],
                    "kind": "unknown",
                }
                if "json" in ct or "text" in ct:
                    text = await resp.text()
                    try:
                        obj = json.loads(text)
                        item["keys"] = (
                            list(obj.keys())[:30]
                            if isinstance(obj, dict)
                            else ["__array__", str(len(obj))]
                        )
                        record_path, sample_count, sample_keys = find_record_sample(obj)
                        item["record_path"] = record_path
                        item["sample_count"] = sample_count
                        item["sample_keys"] = sample_keys
                        item["kind"] = infer_kind(
                            item["url"], item["keys"] + sample_keys, record_path, ctx_url
                        )
                    except Exception:
                        pass
                api_hits.append(item)
            except Exception:
                pass

        context.on("response", on_response)
        await page.goto(app_home, wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(2500)

        # ---- 登录 ----
        user_selectors = [
            'input[placeholder*="手机号"]',
            'input[placeholder*="手机"]',
            'input[placeholder*="账号"]',
            'input[placeholder*="用户名"]',
            'input[name*="user" i]',
            'input[name*="account" i]',
            'input[type="text"]',
        ]
        pass_selectors = [
            'input[placeholder*="密码"]',
            'input[type="password"]',
            'input[name*="pass" i]',
            'input[name*="pwd" i]',
        ]

        for selector in user_selectors:
            loc = page.locator(selector).first
            if await loc.count():
                try:
                    await loc.fill(phone, timeout=3000)
                    break
                except Exception:
                    pass
        for selector in pass_selectors:
            loc = page.locator(selector).first
            if await loc.count():
                try:
                    await loc.fill(password, timeout=3000)
                    break
                except Exception:
                    pass

        clicked = False
        for selector in [
            'button:has-text("登录")',
            'a:has-text("登录")',
            'input[type="button"][value="登录"]',
            'input[type="submit"]',
            'button',
        ]:
            loc = page.locator(selector).first
            if await loc.count():
                try:
                    await loc.click(timeout=5000)
                    clicked = True
                    break
                except Exception:
                    pass
        if not clicked:
            await page.keyboard.press("Enter")

        await page.wait_for_timeout(2500)
        yes = page.locator("button#yes").first
        if await yes.count():
            await yes.click(timeout=5000)

        await page.wait_for_timeout(wait_sec * 1000)
        if "portal.html" not in page.url:
            await page.goto(app_home, wait_until="domcontentloaded", timeout=60000)
            await page.wait_for_timeout(8000)

        nav_log: list[str] = []
        if auto_nav and "portal.html" in page.url:
            print(f"🤖 自动巡航 {len(AUTO_NAV_TARGETS)} 个业务菜单(每个菜单单独开 tab,自动点查询)")
            for label, path, kind_hint, is_report in AUTO_NAV_TARGETS:
                target_url = base_origin + path
                print(f"   → {label} ({kind_hint})")
                try:
                    # 关键改进:用 context.new_page() 新开一个 tab,完全独立加载,
                    # T+ 的 portal 不会去清这个 tab 的内容
                    sub_page = await context.new_page()
                    try:
                        await sub_page.goto(
                            target_url, wait_until="domcontentloaded", timeout=45000
                        )
                    except Exception as e:
                        print(f"     {label} 加载超时,继续等: {e}")
                    # 等报表外壳 + 内层 iframe 加载完
                    await sub_page.wait_for_timeout(
                        per_report_wait * 1000 if not is_report else 4000
                    )

                    if is_report:
                        # 多试几次点查询(可能加载慢)
                        for _attempt in range(3):
                            ok = await click_query_in_page(sub_page, label, nav_log)
                            if ok:
                                break
                            await sub_page.wait_for_timeout(2500)
                        # 不管有没有点到,都等数据返回
                        await sub_page.wait_for_timeout(per_report_wait * 1000)
                    else:
                        # 列表页:打开就触发 XHR,多等一会
                        await sub_page.wait_for_timeout(max(3000, per_report_wait * 1000))

                    # 关闭 tab 释放资源(不要保留太多 tab)
                    with contextlib.suppress(Exception):
                        await sub_page.close()
                except Exception as e:
                    print(f"     {label} 整体失败: {e}")

            # 打印查询按钮点击日志
            for line in nav_log:
                print(line)

        if business_wait_sec > 0:
            print(f"⏳ 留 {business_wait_sec}s 给老板手动补点(如果有报表没查到数据)")
            await page.wait_for_timeout(business_wait_sec * 1000)

        cookies = await context.cookies()
        storage = await page.evaluate("""() => {
            const ls = {}; const ss = {};
            for (let i = 0; i < localStorage.length; i++) {
                const k = localStorage.key(i); ls[k] = localStorage.getItem(k);
            }
            for (let i = 0; i < sessionStorage.length; i++) {
                const k = sessionStorage.key(i); ss[k] = sessionStorage.getItem(k);
            }
            return {ls, ss};
        }""")
        title = await page.title()
        final_url = page.url
        await browser.close()

    cookie_names = {c.get("name") for c in cookies}
    ok = (
        bool({"ASP.NET_SessionId", "CID", "CIC"} & cookie_names)
        and "portal.html" in final_url
    )
    return {
        "ok": ok,
        "final_url": final_url,
        "title": title,
        "cookies": cookies,
        "storage": storage,
        "api_hits": api_hits,
    }


def render_config(
    company: str, phone: str, app_home: str, result: dict[str, Any]
) -> dict[str, Any]:
    candidates = select_api_candidates(result.get("api_hits") or [], app_home)
    expire_iso = (datetime.now(timezone.utc) + timedelta(hours=12)).isoformat()
    return {
        "_meta": {
            "company": company,
            "account": phone,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "expires_at": expire_iso,
            "jwt_expiry": expire_iso,
            "tool": "yonyou_tplus/capture_session.py",
            "note": "只保存登录态,不保存登录密码;失效后在本机重登更新",
        },
        "data_source": "chanjet_tplus",
        "industry": "经销商",
        "fetch_days": 30,
        "refresh_cron": "0 7 * * *",
        "chanjet_tplus": {
            "app_home": app_home,
            "referer": app_home,
            "account": phone,
            "session": {
                "cookies": pick_cookie_map(result.get("cookies") or []),
                "storage": result.get("storage") or {"ls": {}, "ss": {}},
            },
            "api_discovery": {
                "final_url": result.get("final_url", ""),
                "title": result.get("title", ""),
                "capture_note": (
                    "业务接口需登录后进入销售/库存/客户/商品菜单触发;Plan B 已自动点击查询按钮"
                ),
                "candidates": candidates,
            },
            "exports": build_exports(candidates),
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "本机自助 用友畅捷通 T+ 会话抓取 (Plan B): 账号密码 -> chanjet_tplus_config.json"
        )
    )
    parser.add_argument("--company", required=True, help="客户公司名")
    parser.add_argument("--phone", required=True, help="登录账号")
    import os as _os

    parser.add_argument(
        "--password",
        default=_os.environ.get("SMB_ERP_PASSWORD", ""),
        help="登录密码（建议经 SMB_ERP_PASSWORD 环境变量传入）",
    )
    parser.add_argument(
        "--app-home", default=DEFAULT_APP_HOME, help=f"T+ 首页(默认 {DEFAULT_APP_HOME})"
    )
    parser.add_argument("--wait", type=int, default=18, help="登录后等待秒数(默认18)")
    parser.add_argument(
        "--per-report-wait", type=int, default=8, help="每个报表/列表点击查询后等待秒数(默认8)"
    )
    parser.add_argument(
        "--business-wait", type=int, default=0, help="auto-nav 跑完后,再留给人工补点的秒数(默认0)"
    )
    parser.add_argument("--headed", action="store_true", help="显示浏览器窗口,遇到验证码时使用")
    parser.add_argument(
        "--no-auto-nav", action="store_true", help="关闭 auto-nav,只靠 business-wait 期间人工点菜单"
    )
    parser.add_argument("--out", default="", help="自定义输出路径")
    args = parser.parse_args()

    validate_http_url(args.app_home, allow_http=True)
    print(f"🔐 正在登录用友 T+: {args.app_home}")
    auto_nav = not args.no_auto_nav
    if auto_nav:
        print("   auto-nav 已启用: 每个菜单单独开 tab,自动点击查询按钮触发只读业务接口")
    elif args.business_wait > 0:
        print("   登录成功后请依次进入销售、库存、客户/门店、商品菜单,工具会捕获只读业务 API")

    try:
        result = asyncio.run(collect_session(
            args.phone, args.password, args.app_home,
            args.wait, args.business_wait, args.headed, auto_nav,
            args.per_report_wait,
        ))
    except Exception as exc:
        print(
            f"❌ 捕获用友 T+ 登录态失败: {redact_secrets(str(exc), [args.password])}",
            file=sys.stderr,
        )
        sys.exit(2)

    if not result.get("ok"):
        print(
            "❌ 未检测到有效的用友 T+ 登录态（未写入配置文件），"
            "请确认账号密码或加 --headed 完成验证后重试",
            file=sys.stderr,
        )
        sys.exit(1)

    config = render_config(args.company, args.phone, args.app_home, result)

    out_path = (
        Path(args.out)
        if args.out
        else OUT_BASE / safe_dirname(args.company) / "chanjet_tplus_config.json"
    )
    write_secure_json(out_path, config)

    candidates = config["chanjet_tplus"]["api_discovery"]["candidates"]
    cookies = config["chanjet_tplus"]["session"]["cookies"]
    print(f"✅ 配置已原子写入（0600）: {out_path}")
    print("   登录结果: 成功")
    print(f"   最终页面: {result.get('final_url')}")
    print(f"   Cookie 数: {len(cookies)}")
    print(f"   候选只读 API: {len(candidates)}")
    for kind in ("sales", "inventory", "stores", "products", "purchase", "receivable"):
        conf = config["chanjet_tplus"]["exports"][kind]
        flag = "✅" if conf.get("enabled") else "❌"
        sc = conf.get("sample_count", 0)
        url_tail = conf.get("url", "")[-90:] if conf.get("url") else "(未识别)"
        print(f"   {flag} {kind:11s} sample_count={sc:>5} url={url_tail}")


if __name__ == "__main__":
    main()
