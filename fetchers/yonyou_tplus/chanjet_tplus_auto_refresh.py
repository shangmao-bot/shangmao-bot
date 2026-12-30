#!/usr/bin/env python3
"""用友畅捷通 T+ 只读自动抓取脚本。"""

from __future__ import annotations

import argparse
import csv
import gzip
import http.cookiejar
import json
import os
import re
import ssl
import sys
import sys as _smb_sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from pathlib import Path as _smb_Path
from typing import Any
from urllib import request
from urllib.parse import urlparse

_smb_shared = _smb_Path(__file__).resolve().parent.parent / '_shared'
if _smb_shared.is_dir() and str(_smb_shared) not in _smb_sys.path:
    _smb_sys.path.insert(0, str(_smb_shared))

from fetch_kit import urlopen_with_retry  # noqa: E402
from metric_contract import build_core_fact_support, build_metric_support  # noqa: E402
from readonly_guard import assert_readonly_request, validate_http_url  # noqa: E402

DATA_DIR = Path(os.environ.get("DEALER_DATA_DIR", "~/.dealer-data")).expanduser()
RAW_DIR = DATA_DIR / "raw"
REPORTS_DIR = DATA_DIR / "reports"
CONFIG_FILE = DATA_DIR / "config.json"
LAST_REFRESH_FILE = DATA_DIR / ".last_refresh"
LOG_FILE = REPORTS_DIR / "chanjet_tplus_refresh.log"
SSL_CONTEXT = ssl.create_default_context()
_ALLOWED_TPLUS_HOSTS: tuple[str, ...] = ()

SALES_COLUMNS = [
    "order_id", "order_date", "store_id", "store_name", "sku_id", "sku_name", "category", "brand",
    "quantity", "unit_price", "cost_price", "amount", "cost_amount", "gross_profit",
    "delivery_cost", "promotion_cost", "origin_order_no", "salesman_id", "salesman_name",
    "deliver_id", "deliver_name", "business_attr", "business_attr_name", "area_id", "area_name",
    "store_group", "store_grade", "settle_method", "bill_from", "dept_name", "order_note",
    "contact_name", "contact_tel", "submit_time", "approve_time", "stock_time", "sign_time",
    "settle_time", "complete_time", "return_amount", "return_quantity",
    "sign_diff_amount", "sign_diff_quantity",
]
INVENTORY_COLUMNS = [
    "sku_id", "sku_name", "category", "brand", "quantity", "unit_cost", "total_value",
    "expiry_date", "last_sale_date", "avg_daily_sales", "days_of_stock", "warehouse",
]
STORES_COLUMNS = [
    "store_id", "store_name", "area", "store_type", "tier", "salesperson", "monthly_target",
]
KEY_FIELDS: dict[str, list[str]] = {
    "sales": [
        "order_id", "order_date", "store_id", "store_name", "sku_id", "sku_name",
        "quantity", "amount",
    ],
    "inventory": ["sku_id", "sku_name", "quantity", "total_value"],
    "stores": ["store_id", "store_name"],
}
CONTRACT_VERSION = "dealer-erp-contract.v1"
BLOCKED_LLM_SCOPES = ["data_governance_only"]
WARN_LLM_SCOPES = [
    "data_governance", "limited_sales_inventory_advice", "confidence_labeled_advice",
]
PASS_LLM_SCOPES = [
    "sales_analysis", "inventory_analysis", "store_analysis", "confidence_labeled_advice",
]


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)


def log(msg: str) -> None:
    ensure_dirs()
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")
    print(msg, flush=True)


def load_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise RuntimeError(f"找不到配置文件: {path}")
    cfg = json.loads(path.read_text(encoding="utf-8"))
    if cfg.get("data_source") != "chanjet_tplus":
        raise RuntimeError(f"data_source 必须是 chanjet_tplus, 当前是: {cfg.get('data_source')}")
    node = cfg.get("chanjet_tplus") or {}
    if not node.get("app_home"):
        raise RuntimeError("配置缺少 chanjet_tplus.app_home")
    return dict(cfg)


def make_cookie_header(cookie_map: dict[str, Any]) -> str:
    parts = []
    for k, v in (cookie_map or {}).items():
        if k and v is not None and str(v) != "":
            parts.append(f"{k}={v}")
    return "; ".join(parts)


def read_http_response(req: request.Request, timeout: int = 45, opener: Any = None) -> Any:
    if opener:
        return opener.open(req, timeout=timeout)
    return request.urlopen(req, timeout=timeout, context=SSL_CONTEXT)


def http_call(
    url: str,
    method: str,
    headers: dict[str, str],
    body: str = "",
    timeout: float = 45,
) -> tuple[int, Any]:
    assert_readonly_request(
        url,
        method,
        allowed_hosts=_ALLOWED_TPLUS_HOSTS or None,
        allow_http=True,
    )
    data = None
    req_headers = dict(headers)
    if body:
        data = body.encode("utf-8")
        if "/tplusapi/list/" in url:
            req_headers.setdefault("Content-Type", "text/json")
        else:
            req_headers.setdefault("Content-Type", "application/json; charset=utf-8")
    req = request.Request(url=url, method=method.upper(), headers=req_headers, data=data)
    code, _resp_headers, raw = urlopen_with_retry(
        req, timeout=timeout, context=SSL_CONTEXT, raise_for_http_error=False
    )
    if raw.startswith(b"\x1f\x8b"):
        raw = gzip.decompress(raw)
    text = raw.decode("utf-8", errors="ignore")
    try:
        payload = json.loads(text)
    except Exception:
        payload = {"_raw_text": text}
    return code, payload


def app_base_url(app_home: str) -> str:
    m = re.match(r"^(https?://[^/]+)", app_home or "")
    if not m:
        raise RuntimeError(f"无法从 app_home 解析域名: {app_home}")
    return m.group(1)


def login_templates(node: dict[str, Any]) -> dict[str, Any]:
    direct = node.get("direct_login") or {}
    templates: dict[str, Any] = dict(direct.get("templates") or {})
    for item in node.get("api_discovery", {}).get("candidates", []):
        url = item.get("url") or ""
        body = item.get("body")
        m = re.search(r"[?&]method=([^&]+)", url)
        if "LoginManager" in url and m and body:
            templates.setdefault(m.group(1), body)
    return templates


def login_ajax_call(
    base_url: str, opener: Any, method: str, body: str = "{}"
) -> dict[str, Any]:
    url = (
        f"{base_url}/tplus/ajaxpro/Ufida.T.SM.Login.UIP.LoginManager,"
        f"Ufida.T.SM.Login.UIP.ashx?method={method}"
    )
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json; charset=utf-8",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": f"{base_url}/tplus/view/login.html",
    }
    req = request.Request(
        url=url, method="POST", headers=headers, data=(body or "{}").encode("utf-8")
    )
    with read_http_response(req, 45, opener) as resp:
        raw = resp.read()
        if raw.startswith(b"\x1f\x8b"):
            raw = gzip.decompress(raw)
        text = raw.decode("utf-8", errors="ignore")
    loaded = json.loads(text)
    if not isinstance(loaded, dict):
        raise RuntimeError(f"T+ 直登 {method} 返回非对象 JSON: {type(loaded).__name__}")
    return dict(loaded)


def normalize_captured_api(item: dict[str, Any]) -> dict[str, Any]:
    body = item.get("body", "")
    if isinstance(body, (dict, list)):
        body = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    extract = dict(item.get("extract") or {})
    if item.get("record_path") and not extract.get("record_path"):
        extract["record_path"] = item["record_path"]
    return {
        "name": item.get("name") or item.get("endpoint") or "",
        "kind": item.get("kind") or item.get("category") or "unknown",
        "method": item.get("method") or "GET",
        "url": item.get("url") or "",
        "body": body or "",
        "extract": extract,
        "enabled": item.get("enabled", True),
    }


def candidate_items(node: dict[str, Any]) -> list[dict[str, Any]]:
    candidates = [
        item
        for item in node.get("api_discovery", {}).get("candidates", [])
        if item.get("enabled", True)
    ]
    by_name = {item.get("name") for item in candidates if item.get("name")}
    for captured in node.get("captured_apis", []) or []:
        item = normalize_captured_api(captured)
        if item.get("enabled", True) and item.get("name") not in by_name:
            candidates.append(item)
            by_name.add(item.get("name"))
    return candidates


def refresh_login_cookies(
    node: dict[str, Any], business_date: datetime | None = None
) -> dict[str, str]:
    templates = login_templates(node)
    required = ["GetAccountsByUserLogin", "ValidCloudUser", "CheckAuthCode", "ReLoginIn"]
    if any(k not in templates for k in required):
        return {}

    base_url = app_base_url(str(node.get("app_home") or ""))
    jar = http.cookiejar.CookieJar()
    opener = request.build_opener(
        request.HTTPCookieProcessor(jar),
        request.HTTPSHandler(context=SSL_CONTEXT),
    )
    opener.addheaders = [
        (
            "User-Agent",
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
        ),
        ("Accept", "application/json, text/plain, */*"),
    ]
    opener.open(f"{base_url}/tplus/view/login.html", timeout=45).read()

    for method in [
        "GetLoginInit", "GetVersionType", "IsLoadCheckCode", "HasDemoAccount",
        "GetLoginCompanyNameandAQD",
    ]:
        login_ajax_call(base_url, opener, method, templates.get(method, "{}"))
    login_ajax_call(
        base_url, opener, "GetCurentV", templates.get("GetCurentV", '{"accountNum":"4"}')
    )
    accounts = login_ajax_call(
        base_url, opener, "GetAccountsByUserLogin", templates["GetAccountsByUserLogin"]
    )
    try:
        auth_code = accounts["value"][0][3]
    except Exception as exc:
        raise RuntimeError(f"T+ 直登失败，未拿到账套 authCode: {accounts}") from exc

    valid = login_ajax_call(base_url, opener, "ValidCloudUser", templates["ValidCloudUser"])
    if valid.get("error"):
        raise RuntimeError(f"T+ 直登校验失败: {valid['error'].get('Message')}")

    check_body = json.loads(templates["CheckAuthCode"])
    now = business_date or datetime.now()
    check_body.update({
        "authCode": auth_code,
        "rdpYear": str(now.year),
        "rdpMonth": str(now.month),
        "rdpDate": str(now.day),
    })
    checked = login_ajax_call(
        base_url,
        opener,
        "CheckAuthCode",
        json.dumps(check_body, ensure_ascii=False, separators=(",", ":")),
    )
    if checked.get("error"):
        msg = checked["error"].get("Message", "")
        if "已登录" in msg:
            login_ajax_call(base_url, opener, "ReLoginIn", templates["ReLoginIn"])
        else:
            raise RuntimeError(f"T+ 直登授权失败: {msg}")

    cookies = {c.name: (c.value or "") for c in jar}
    identity = node.get("identity") or {}
    if identity.get("AIPortal_Res_Account"):
        cookies["AIPortal_Res_Account"] = str(identity["AIPortal_Res_Account"])
    cookies["HOST"] = "null"
    return cookies


def build_headers(
    node: dict[str, Any], cfg: dict[str, Any], cookies: dict[str, Any]
) -> dict[str, str]:
    headers: dict[str, str] = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Referer": str(node.get("referer") or node.get("app_home") or ""),
        "Cookie": make_cookie_header(cookies),
    }
    bearer = (node.get("identity") or {}).get("x_session_id_bearer")
    if bearer and jwt_is_valid(str((cfg.get("_meta") or {}).get("jwt_expiry") or "")):
        headers["Authorization"] = str(bearer)
    return headers


def jwt_is_valid(expiry: str) -> bool:
    if not expiry:
        return False
    try:
        dt = datetime.fromisoformat(expiry)
    except ValueError:
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt > datetime.now(dt.tzinfo)


def get_by_path(data: Any, path: str) -> Any:
    if not path:
        return data
    cur = data
    for seg in path.split("."):
        if not seg:
            continue
        m = re.match(r"^([^\[\]]+)(?:\[(\d+)\])?$", seg)
        if not m or not isinstance(cur, dict) or m.group(1) not in cur:
            return None
        cur = cur[m.group(1)]
        if m.group(2) is not None:
            if not isinstance(cur, list):
                return None
            idx = int(m.group(2))
            if idx < 0 or idx >= len(cur):
                return None
            cur = cur[idx]
    return cur


def flatten_record(rec: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}

    def walk(prefix: str, value: Any) -> None:
        if isinstance(value, dict):
            for k, v in value.items():
                walk(f"{prefix}.{k}" if prefix else str(k), v)
        elif isinstance(value, list):
            out[prefix] = json.dumps(value, ensure_ascii=False)
        else:
            out[prefix] = "" if value is None else str(value)

    walk("", rec)
    return out


def pick_rows(payload: Any, record_path: str) -> list[Any]:
    node = get_by_path(payload, record_path) if record_path else payload
    if isinstance(node, list):
        return node
    if isinstance(node, dict):
        columns = node.get("columns") or node.get("Columns")
        rows = node.get("Rows") or node.get("rows")
        if isinstance(columns, list) and isinstance(rows, list):
            return [
                {
                    str(columns[i]).replace(".", "_"): row[i]
                    for i in range(min(len(columns), len(row)))
                }
                for row in rows
                if isinstance(row, list)
            ]
        for key in ("list", "rows", "records", "items", "data", "resultdata", "value"):
            val = node.get(key)
            if isinstance(val, list):
                return list(val)
    return []


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def write_csv(path: Path, columns: list[str], rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def first_value(flat: dict[str, str], *keys: str) -> str:
    for key in keys:
        value = flat.get(key)
        if value not in (None, ""):
            return value
    return ""


def multiply_values(left: str, right: str) -> str:
    try:
        return str(round(float(left) * float(right), 6))
    except Exception:
        return ""


def infer_kind_from_payload(item: dict[str, Any], payload: Any) -> str:
    if item.get("kind") and item.get("kind") != "unknown":
        return str(item["kind"])
    extract = item.get("extract") or {}
    rows = pick_rows(payload, str(extract.get("record_path") or ""))
    keys: list[Any] = []
    if rows and isinstance(rows[0], dict):
        keys = list(rows[0].keys())
    hay = " ".join(
        [str(item.get("url") or ""), str(extract.get("record_path") or "")] + [str(k) for k in keys]
    ).lower()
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
    }
    kind, score = max(scores.items(), key=lambda x: x[1])
    return kind if score else "unknown"


def dedupe_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        key = json.dumps(row, ensure_ascii=False, sort_keys=True)
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out


def normalize_rows(rows: list[Any], kind: str) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        flat = flatten_record(row)
        if kind == "inventory":
            out.append({
                "sku_id": first_value(
                    flat, "inventoryId", "Inventory.ID", "Inventory.Code", "Inventory_id",
                    "Inventory_Code", "skuId", "productId", "Code", "code", "id",
                ),
                "sku_name": first_value(
                    flat, "inventoryName", "Inventory.Name", "Inventory_Name", "skuName",
                    "productName", "Name", "name",
                ),
                "category": first_value(
                    flat, "category", "categoryName", "InventoryClass.Name",
                    "InventoryClass_Name", "Class.Name",
                ),
                "brand": first_value(flat, "brand", "brandName", "Brand.Name"),
                "quantity": first_value(
                    flat, "quantity", "Quantity", "qty", "baseQuantity", "ExistingQuantity",
                    "AvaliableQuantity", "AvailableQuantity", "stockQty",
                ),
                "unit_cost": first_value(flat, "unitCost", "costPrice", "AvgCost", "Price"),
                "total_value": (
                    first_value(flat, "totalValue", "amount", "Amount", "CostAmount")
                    or multiply_values(first_value(flat, "Quantity"), first_value(flat, "Price"))
                ),
                "expiry_date": first_value(flat, "expiryDate", "expireDate"),
                "last_sale_date": first_value(flat, "lastSaleDate", "latestSaleDate"),
                "avg_daily_sales": "",
                "days_of_stock": "",
                "warehouse": first_value(
                    flat, "warehouse", "warehouseName", "Warehouse.Name", "Warehouse_Name",
                    "Store.Name",
                ),
            })
        elif kind == "stores":
            out.append({
                "store_id": first_value(
                    flat, "customerId", "Customer.ID", "partnerId", "storeId", "Value",
                    "Code", "code", "id",
                ),
                "store_name": first_value(
                    flat, "customerName", "Customer.Name", "partnerName", "storeName",
                    "Text", "Name", "name",
                ),
                "area": first_value(flat, "area", "areaName", "region", "Region.Name"),
                "store_type": first_value(
                    flat, "type", "storeType", "customerType", "PartnerClass.Name"
                ),
                "tier": first_value(flat, "tier", "level", "gradeName", "Grade.Name"),
                "salesperson": first_value(
                    flat, "salesman", "salesmanName", "SaleMan.Name", "operatorName"
                ),
                "monthly_target": first_value(flat, "target", "monthlyTarget"),
            })
        else:
            quantity = first_value(flat, "quantity", "Quantity", "qty", "baseQuantity", "Quantity")
            unit_price = first_value(flat, "price", "unitPrice", "Price", "TaxPrice")
            out.append({
                "order_id": first_value(
                    flat, "id", "orderId", "billNo", "Code", "VoucherCode", "VoucherNo",
                    "RDRecord_Code", "RDRecord_Code1", "SaleDelivery_Code", "SaleOrder_Code",
                ),
                "order_date": first_value(
                    flat, "date", "orderDate", "voucherDate", "VoucherDate", "createTime",
                    "CreateTime", "RDRecord_VoucherDate", "SaleDelivery_VoucherDate",
                    "SaleOrder_VoucherDate",
                ),
                "store_id": first_value(
                    flat, "customerId", "Customer.ID", "storeId", "partnerId",
                    "RDRecord_Partner_id", "SaleDelivery_Customer_Code", "SaleOrder_Customer_Code",
                ),
                "store_name": first_value(
                    flat, "customerName", "Customer.Name", "storeName", "partnerName",
                    "RDRecord_Partner_PartnerAbbName", "SaleDelivery_Customer_Name",
                    "SaleDelivery_Customer_PartnerAbbName", "SaleOrder_Customer_Name",
                ),
                "sku_id": first_value(
                    flat, "inventoryId", "Inventory.ID", "Inventory_id", "Inventory_Code",
                    "skuId", "productId", "Inventory.Code",
                ),
                "sku_name": first_value(
                    flat, "inventoryName", "Inventory.Name", "Inventory_Name", "skuName",
                    "productName",
                ),
                "category": first_value(
                    flat, "category", "categoryName", "InventoryClass.Name", "InventoryClass_Name"
                ),
                "brand": first_value(flat, "brand", "brandName", "Brand.Name"),
                "quantity": quantity,
                "unit_price": unit_price,
                "cost_price": first_value(flat, "costPrice", "CostPrice"),
                "amount": (
                    first_value(flat, "amount", "totalAmount", "Amount", "TaxAmount")
                    or multiply_values(quantity, unit_price)
                ),
                "cost_amount": first_value(flat, "costAmount", "CostAmount"),
                "gross_profit": first_value(flat, "grossProfit", "GrossProfit", "profit"),
                "origin_order_no": first_value(
                    flat, "sourceBillNo", "originOrderNo", "VoucherCode", "RDRecord_Code"
                ),
                "salesman_id": first_value(flat, "salesmanId", "SaleMan.ID"),
                "salesman_name": first_value(
                    flat, "salesmanName", "SaleMan.Name", "operatorName", "SaleDelivery_Clerk_Name"
                ),
                "return_amount": first_value(flat, "returnAmount", "ReturnAmount"),
                "return_quantity": first_value(flat, "returnQuantity", "ReturnQuantity"),
                "sign_diff_amount": first_value(
                    flat, "signDiffAmount", "signDifferenceAmount"
                ),
                "sign_diff_quantity": first_value(
                    flat, "signDiffQuantity", "signDifferenceQuantity"
                ),
                "bill_from": "chanjet_tplus",
            })
    return out


def menu_summary(payload: Any) -> list[dict[str, Any]]:
    menus = get_by_path(payload, "value.GetMenuTable") or get_by_path(payload, "value") or []
    rows: list[dict[str, Any]] = []

    def walk(nodes: Any, path: str = "") -> None:
        if not isinstance(nodes, list):
            return
        for node in nodes:
            if not isinstance(node, dict):
                continue
            text = node.get("Text") or node.get("Name") or ""
            code = node.get("Code") or ""
            url = node.get("Url") or ""
            cur = f"{path}/{text}" if path else text
            if text or code or url:
                rows.append({"path": cur, "code": code, "url": url})
            walk(node.get("Items"), cur)

    walk(menus)
    return rows


def write_menu_report(rows: list[dict[str, Any]]) -> None:
    lines = [
        "用友T+菜单发现",
        f"生成时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
    ]
    for row in rows:
        lines.append(f"{row.get('code','')}\t{row.get('path','')}\t{row.get('url','')}")
    menu_path = REPORTS_DIR / "chanjet_tplus_menu_summary.txt"
    menu_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def collect_business_rows(
    node: dict[str, Any],
    candidates: list[dict[str, Any]],
    pulled: dict[str, dict[str, Any]],
) -> dict[str, list[Any]]:
    grouped: dict[str, list[Any]] = {"sales": [], "inventory": [], "stores": []}
    exports = node.get("exports") or {}
    by_name = {item.get("name"): item for item in candidates}

    for kind in grouped:
        conf = exports.get(kind) or {}
        source_name = conf.get("endpoint") or conf.get("source_api")
        if conf.get("enabled") and source_name in pulled:
            item = by_name.get(source_name) or {}
            record_path = conf.get("record_path") or (item.get("extract") or {}).get(
                "record_path", ""
            )
            grouped[kind].extend(pick_rows(pulled[source_name]["payload"], record_path))

    return grouped


def summarize_business_rows(grouped: dict[str, list[Any]]) -> dict[str, int]:
    return {kind: len(rows) for kind, rows in grouped.items()}


def normalize_grouped_rows(grouped: dict[str, list[Any]]) -> dict[str, list[dict[str, Any]]]:
    return {
        "sales": dedupe_rows(normalize_rows(grouped.get("sales", []), "sales")),
        "inventory": dedupe_rows(normalize_rows(grouped.get("inventory", []), "inventory")),
        "stores": dedupe_rows(normalize_rows(grouped.get("stores", []), "stores")),
    }


def key_field_non_empty(rows_by_kind: dict[str, list[dict[str, Any]]]) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    columns_by_kind: dict[str, list[str]] = {
        "sales": SALES_COLUMNS,
        "inventory": INVENTORY_COLUMNS,
        "stores": STORES_COLUMNS,
    }
    for kind, fields in columns_by_kind.items():
        rows = rows_by_kind.get(kind, [])
        out[kind] = {
            field: sum(1 for row in rows if str(row.get(field, "")).strip())
            for field in fields
        }
    return out


def build_contract_check(
    rows_by_kind: dict[str, list[dict[str, Any]]],
    business_rows: dict[str, int],
    dry_run: bool,
) -> dict[str, Any]:
    blocking_errors: list[str] = []
    warnings: list[str] = []
    standard_rows = {
        kind: len(rows_by_kind.get(kind, [])) for kind in ("sales", "inventory", "stores")
    }
    field_coverage = key_field_non_empty(rows_by_kind)

    for kind, count in standard_rows.items():
        if count <= 0:
            blocking_errors.append(f"{kind} 标准表为空")
        if business_rows.get(kind, 0) <= 0:
            blocking_errors.append(f"{kind} 业务原始记录为空")
        for field in KEY_FIELDS[kind]:
            filled = int(field_coverage.get(kind, {}).get(field) or 0)
            if filled <= 0:
                blocking_errors.append(f"{kind}.{field} 关键字段为空")
            elif filled < count:
                warnings.append(f"{kind}.{field} 覆盖不完整: {filled}/{count}")

    if dry_run:
        warnings.append("dry-run 只验证接口和字段，不写标准 CSV，不能作为客户正式经营分析依据")

    if blocking_errors:
        status = "blocked"
        scopes = BLOCKED_LLM_SCOPES
    elif warnings:
        status = "warn_limited"
        scopes = WARN_LLM_SCOPES
    else:
        status = "pass"
        scopes = PASS_LLM_SCOPES
    fact_support = build_core_fact_support(
        field_coverage,
        standard_rows,
        contract_status=status,
        source_system="chanjet_tplus",
    )
    metric_support = build_metric_support(fact_support, contract_status=status)

    return {
        "contract_version": CONTRACT_VERSION,
        "contract_status": status,
        "blocking_errors": sorted(set(blocking_errors)),
        "warnings": sorted(set(warnings)),
        "field_coverage": field_coverage,
        "fact_support": fact_support,
        "metric_support": metric_support,
        "counting_basis": {
            "standard_rows.sales": (
                "T+ sales.csv 来自配置 exports.sales 指向的候选接口；"
                "业务日期重试只用于补齐空数据，不代表完整历史回补"
            ),
            "standard_rows.inventory": (
                "inventory.csv 来自 exports.inventory 指向的库存候选接口；"
                "未确认盘点前不得声称库存平衡准确"
            ),
            "standard_rows.stores": "stores.csv 来自 exports.stores 指向的客户/门店候选接口",
            "business_rows": business_rows,
        },
        "llm_allowed_scopes": sorted(set(scopes)),
    }


def run_exports(
    rows_by_kind: dict[str, list[dict[str, Any]]], dry_run: bool
) -> dict[str, int]:
    counts: dict[str, int] = {"sales": 0, "inventory": 0, "stores": 0}
    if dry_run:
        return counts
    specs: dict[str, tuple[list[str], Path]] = {
        "sales": (SALES_COLUMNS, DATA_DIR / "sales.csv"),
        "inventory": (INVENTORY_COLUMNS, DATA_DIR / "inventory.csv"),
        "stores": (STORES_COLUMNS, DATA_DIR / "stores.csv"),
    }
    for kind, (columns, path) in specs.items():
        rows = rows_by_kind.get(kind, [])
        write_csv(path, columns, rows)
        counts[kind] = len(rows)
    return counts


def main() -> None:
    global DATA_DIR, RAW_DIR, REPORTS_DIR, CONFIG_FILE, LAST_REFRESH_FILE, LOG_FILE
    global _ALLOWED_TPLUS_HOSTS
    parser = argparse.ArgumentParser(description="用友畅捷通 T+ 自动抓取")
    parser.add_argument("--config", default=str(CONFIG_FILE))
    parser.add_argument("--out-dir", default="", help="输出目录（默认读 DEALER_DATA_DIR）")
    parser.add_argument(
        "--dry-run", action="store_true", help="只验证登录态和候选接口，不写标准 CSV"
    )
    args = parser.parse_args()

    if args.out_dir:
        DATA_DIR = Path(args.out_dir).expanduser()
        RAW_DIR = DATA_DIR / "raw"
        REPORTS_DIR = DATA_DIR / "reports"
        CONFIG_FILE = DATA_DIR / "config.json"
        LAST_REFRESH_FILE = DATA_DIR / ".last_refresh"
        LOG_FILE = REPORTS_DIR / "chanjet_tplus_refresh.log"

    ensure_dirs()
    cfg = load_config(Path(args.config))
    node: dict[str, Any] = cfg["chanjet_tplus"]
    app_home_url = str(node.get("app_home") or "").strip()
    validate_http_url(app_home_url, allow_http=True)
    host_name = (urlparse(app_home_url).hostname or "").strip().lower()
    _ALLOWED_TPLUS_HOSTS = (host_name,) if host_name else ()
    base_cookies: dict[str, Any] = node.get("session", {}).get("cookies") or {}
    if not base_cookies:
        raise RuntimeError(
            "配置里没有 session.cookies，请先在本机重新执行 smb fetch login yonyou-tplus 捕获登录态"
        )
    fresh_cookies = refresh_login_cookies(node)
    cookies = base_cookies
    if fresh_cookies:
        cookies = {**base_cookies, **fresh_cookies}

    headers = build_headers(node, cfg, cookies)
    candidates: list[dict[str, Any]] = [
        x for x in candidate_items(node) if x.get("enabled", True)
    ]
    if not candidates:
        raise RuntimeError("api_discovery.candidates 为空，请重新抓取会话配置")

    log("=" * 50)
    log("用友T+抓取开始")
    pulled: dict[str, dict[str, Any]] = {}
    ok: list[str] = []
    status_by_kind: dict[str, int] = {
        "sales": 0, "inventory": 0, "stores": 0, "products": 0, "staff": 0, "unknown": 0,
    }
    for item in candidates:
        name = item.get("name") or f"api_{len(pulled) + 1}"
        code, payload = http_call(
            item.get("url", ""), item.get("method", "GET"), headers, item.get("body", "")
        )
        kind = infer_kind_from_payload(item, payload)
        if code == 200:
            status_by_kind[kind] = status_by_kind.get(kind, 0) + 1
        pulled[name] = {
            "status": code, "url": item.get("url"), "kind": kind, "payload": payload,
        }
        write_json(RAW_DIR / f"chanjet_tplus_{name}.json", pulled[name])
        if code == 200:
            ok.append(name)
            rows = menu_summary(payload)
            if rows:
                write_json(RAW_DIR / "chanjet_tplus_menu.json", rows)
                write_menu_report(rows)
        log(f"  {name}: HTTP {code}")

    if not ok:
        raise RuntimeError(
            "没有任何 200 响应，请先在本机重新执行 smb fetch login yonyou-tplus 捕获会话配置"
        )

    grouped = collect_business_rows(node, candidates, pulled)
    business_rows = summarize_business_rows(grouped)
    if any(business_rows.get(k, 0) == 0 for k in ("sales", "inventory")):
        exports = node.get("exports") or {}
        retry_names = {
            (exports.get(kind) or {}).get("endpoint")
            for kind in ("sales", "inventory")
            if (exports.get(kind) or {}).get("enabled")
        }
        retry_items = [item for item in candidates if item.get("name") in retry_names]
        max_retry_days = min(int(cfg.get("fetch_days") or 7), 7)
        for day_offset in range(1, max_retry_days + 1):
            retry_date = datetime.now() - timedelta(days=day_offset)
            retry_cookies = {**base_cookies, **refresh_login_cookies(node, retry_date)}
            retry_headers = build_headers(node, cfg, retry_cookies)
            for item in retry_items:
                name = item.get("name") or f"api_{len(pulled) + 1}"
                code, payload = http_call(
                    item.get("url", ""),
                    item.get("method", "GET"),
                    retry_headers,
                    item.get("body", ""),
                )
                kind = infer_kind_from_payload(item, payload)
                pulled[name] = {
                    "status": code, "url": item.get("url"), "kind": kind, "payload": payload,
                }
                write_json(RAW_DIR / f"chanjet_tplus_{name}.json", pulled[name])
                if code == 200 and name not in ok:
                    ok.append(name)
                log(f"  {name}: HTTP {code} (业务日期 {retry_date.strftime('%Y-%m-%d')})")
            grouped = collect_business_rows(node, candidates, pulled)
            business_rows = summarize_business_rows(grouped)
            if all(business_rows.get(k, 0) > 0 for k in ("sales", "inventory")):
                break

    standard_rows = normalize_grouped_rows(grouped)
    standard_row_counts = {kind: len(rows) for kind, rows in standard_rows.items()}
    missing = [k for k in ("sales", "inventory", "stores") if business_rows.get(k, 0) == 0]
    counts = run_exports(standard_rows, args.dry_run or bool(missing))
    contract_check = build_contract_check(standard_rows, business_rows, args.dry_run)
    write_json(
        REPORTS_DIR / "chanjet_tplus_api_summary.json",
        {
            "time": datetime.now().isoformat(),
            "dry_run": args.dry_run,
            "status": (
                "missing_business_data" if missing else ("dry_run" if args.dry_run else "success")
            ),
            "contract_version": contract_check["contract_version"],
            "contract_status": contract_check["contract_status"],
            "blocking_errors": contract_check["blocking_errors"],
            "warnings": contract_check["warnings"],
            "field_coverage": contract_check["field_coverage"],
            "fact_support": contract_check["fact_support"],
            "metric_support": contract_check["metric_support"],
            "counting_basis": contract_check["counting_basis"],
            "llm_allowed_scopes": contract_check["llm_allowed_scopes"],
            "contract_check": contract_check,
            "ok_endpoints": ok,
            "total_candidates": len(candidates),
            "business_endpoint_success": status_by_kind,
            "business_rows": business_rows,
            "standard_rows": standard_row_counts,
            "key_field_non_empty": contract_check["field_coverage"],
            "export_counts": counts,
            "missing_business_kinds": missing,
        },
    )
    write_json(REPORTS_DIR / "chanjet_tplus_contract_check.json", contract_check)
    LAST_REFRESH_FILE.write_text(datetime.now().isoformat(), encoding="utf-8")
    log(f"✓ raw 接口成功: {len(ok)}/{len(candidates)}")
    if args.dry_run:
        log(
            f"DRY-RUN: 业务样本 sales={business_rows['sales']} "
            f"inventory={business_rows['inventory']} stores={business_rows['stores']}"
        )
        if missing:
            log(
                f"! 还缺业务数据: {', '.join(missing)}；"
                "请在本机重新执行 smb fetch login yonyou-tplus 并进入对应菜单"
            )
    else:
        if missing:
            raise RuntimeError(
                f"缺少业务数据: {', '.join(missing)}；未写标准 CSV，"
                "请在本机重新执行 smb fetch login yonyou-tplus 并进入对应菜单"
            )
        log(f"✓ sales.csv: {counts['sales']} 行")
        log(f"✓ inventory.csv: {counts['inventory']} 行")
        log(f"✓ stores.csv: {counts['stores']} 行")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        log(f"✗ 异常: {exc}")
        sys.exit(1)
