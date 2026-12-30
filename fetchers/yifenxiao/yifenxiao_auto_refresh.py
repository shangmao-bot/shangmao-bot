#!/usr/bin/env python3
"""益分销经销商版数据自动刷新脚本。"""

from __future__ import annotations

import argparse
import base64
import csv
import json
import os
import sys
import sys as _smb_sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, TypeVar
from urllib import parse, request

T = TypeVar("T")

_smb_shared = Path(__file__).resolve().parent.parent / '_shared'
if _smb_shared.is_dir() and str(_smb_shared) not in _smb_sys.path:
    _smb_sys.path.insert(0, str(_smb_shared))

# 日志轮转 + config 安全读写（同目录 vendored 公共件）
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config_io import rotate_if_needed  # noqa: E402
from fetch_kit import clean_erp_number, urlopen_with_retry  # noqa: E402
from readonly_guard import assert_readonly_request, validate_http_url  # noqa: E402

DATA_DIR = Path(os.environ.get("DEALER_DATA_DIR", "~/.dealer-data")).expanduser()
RAW_DIR = DATA_DIR / "raw" / "yifenxiao"
REPORTS_DIR = DATA_DIR / "reports"
CONFIG_FILE = DATA_DIR / "config.json"
LAST_REFRESH_FILE = DATA_DIR / ".last_refresh"
LOG_FILE = REPORTS_DIR / "yifenxiao_refresh.log"
CST = timezone(timedelta(hours=8))

SALES_COLUMNS = [
    "order_id", "order_date", "store_id", "store_name", "sku_id", "sku_name", "category", "brand",
    "quantity", "unit_price", "cost_price", "amount", "cost_amount", "gross_profit",
    "delivery_cost", "promotion_cost", "origin_order_no", "salesman_id", "salesman_name",
    "deliver_id", "deliver_name", "business_attr", "business_attr_name", "area_id", "area_name",
    "store_group", "store_grade", "settle_method", "bill_from", "dept_name", "order_note",
    "contact_name", "contact_tel", "submit_time", "approve_time", "stock_time", "sign_time",
    "settle_time", "complete_time", "return_amount", "return_quantity", "sign_diff_amount",
    "sign_diff_quantity",
]
INVENTORY_COLUMNS = [
    "sku_id", "sku_name", "category", "brand", "quantity", "unit_cost", "total_value",
    "expiry_date", "last_sale_date", "avg_daily_sales", "days_of_stock", "warehouse",
    "stocktake_at",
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


@dataclass
class ApiSpec:
    name: str
    method: str
    path: str
    kind: str = "raw"
    body_kind: str = ""
    paged: bool = False
    page_size: int = 200
    max_pages: int = 500
    required: bool = False


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)


def log(msg: str) -> None:
    ensure_dirs()
    line = f"[{datetime.now(CST).strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(line + "\n")
    # 超过 10MB 轮转，保留 5 份历史
    rotate_if_needed(LOG_FILE)
    print(msg, flush=True)


def load_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise RuntimeError(f"找不到配置文件: {path}")
    cfg: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    if cfg.get("data_source") not in (None, "yifenxiao"):
        raise RuntimeError(f"data_source 必须是 yifenxiao, 当前是: {cfg.get('data_source')}")
    node = cfg.get("yifenxiao") or {}
    if not node:
        raise RuntimeError("配置缺少 yifenxiao 节点")
    return cfg


def decode_jwt_payload(authorization: str) -> dict[str, Any]:
    token = (authorization or "").replace("Bearer ", "", 1).strip()
    parts = token.split(".")
    if len(parts) < 2:
        return {}
    payload = parts[1] + "=" * ((4 - len(parts[1]) % 4) % 4)
    try:
        decoded = json.loads(base64.urlsafe_b64decode(payload.encode("utf-8")))
    except Exception:
        return {}
    return decoded if isinstance(decoded, dict) else {}


def token_expiry_cst(payload: dict[str, Any]) -> str:
    exp = payload.get("exp")
    if not exp:
        return ""
    return datetime.fromtimestamp(int(exp), CST).isoformat(timespec="seconds")


def validate_token(payload: dict[str, Any]) -> None:
    exp = payload.get("exp")
    if not exp:
        return
    if datetime.fromtimestamp(int(exp), CST) <= datetime.now(CST):
        raise RuntimeError(f"益分销 token 已过期: {token_expiry_cst(payload)}")


def cookie_header(cookies: list[dict[str, Any]]) -> str:
    parts = []
    for item in cookies or []:
        name = item.get("name")
        value = item.get("value")
        if name and value is not None:
            parts.append(f"{name}={value}")
    return "; ".join(parts)


def build_headers(cfg: dict[str, Any]) -> dict[str, Any]:
    node = cfg["yifenxiao"]
    session = node.get("session") or {}
    headers: dict[str, Any] = dict(node.get("default_headers") or {})
    authorization: Any = headers.get("authorization") or session.get("authorization")
    if not authorization:
        ss = session.get("session_storage") or {}
        authorization = ss.get("token") or ss.get("WMP_token")
    payload = session.get("jwt_payload") or decode_jwt_payload(authorization)
    validate_token(payload)

    headers.update({
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
        "Accept": "application/json, text/plain, */*",
        "Referer": (
            node.get("portal_url")
            or cfg.get("_meta", {}).get("portal_url")
            or "https://kdsa1.wilmar.cn/"
        ),
        "dms-platform": headers.get("dms-platform") or "web-kds",
        "accept-language": headers.get("accept-language") or "c=zh-CN|uic=zh-CN",
        "x-requested-with": headers.get("x-requested-with") or "XMLHttpRequest",
    })
    if authorization:
        headers["Authorization"] = authorization
    cookies = session.get("cookies") or []
    if cookies:
        headers["Cookie"] = cookie_header(cookies)
    return headers


def api_base(cfg: dict[str, Any]) -> str:
    base = (
        cfg.get("yifenxiao", {}).get("api_base")
        or cfg.get("_meta", {}).get("api_base")
        or "https://kdsa1-api.wilmar.cn"
    ).rstrip("/")
    validate_http_url(base, allowed_hosts=("wilmar.cn",), allow_http=False)
    return base


def company_id(cfg: dict[str, Any]) -> str:
    return str((cfg.get("yifenxiao", {}).get("identity") or {}).get("company_id") or "")


def business_line_id(cfg: dict[str, Any]) -> str:
    lines = cfg.get("yifenxiao", {}).get("business_lines") or []
    if lines and isinstance(lines[0], dict):
        return str(lines[0].get("Id") or "")
    return ""


def date_back(days: int) -> str:
    return (datetime.now(CST) - timedelta(days=days)).strftime("%Y-%m-%d")


def to_jsonable_text(raw: bytes) -> str:
    for enc in ("utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", errors="ignore")


def http_json(
    method: str,
    url: str,
    headers: dict[str, Any],
    body: Any = None,
    timeout: int = 60,
) -> tuple[int, Any]:
    assert_readonly_request(url, method, allowed_hosts=("wilmar.cn",), allow_http=False)
    data = None
    req_headers = dict(headers)
    if body is not None:
        data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json; charset=UTF-8")
    req = request.Request(url=url, method=method.upper(), headers=req_headers, data=data)
    status, _resp_headers, raw = urlopen_with_retry(
        req, timeout=timeout, raise_for_http_error=False
    )
    text = to_jsonable_text(raw)
    try:
        payload = json.loads(text) if text else None
    except Exception:
        payload = {"_raw_text": text}
    return status, payload


def page_url(path: str, page_size: int, page_num: int) -> str:
    parsed = parse.urlsplit(path)
    q = parse.parse_qs(parsed.query, keep_blank_values=True)
    page_size_key = next((k for k in q if k.lower() == "pagesize"), "pagesize")
    page_num_key = next((k for k in q if k.lower() == "pagenum"), "pagenum")
    q[page_size_key] = [str(page_size)]
    q[page_num_key] = [str(page_num)]
    return parse.urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, parse.urlencode(q, doseq=True), parsed.fragment)
    )


def page_body(body: dict[str, Any], page_size: int, page_num: int) -> dict[str, Any]:
    out = dict(body or {})
    if "PageSize" in out or "PageNum" in out:
        out["PageSize"] = page_size
        out["PageNum"] = page_num
    elif "pagesize" in out or "pagenum" in out:
        out["pagesize"] = page_size
        out["pagenum"] = page_num
    return out


def get_items(payload: Any) -> list[Any]:
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []
    for key in ("Items", "items", "Rows", "rows", "records", "list", "data", "value"):
        value = payload.get(key)
        if isinstance(value, list):
            return value
    return []


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def write_csv(
    path: Path, rows: list[dict[str, Any]], *, default_columns: list[str] | None = None
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    columns = list(default_columns or [])
    for row in rows:
        for key in row:
            if key not in columns:
                columns.append(key)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=columns or ["empty"], extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def flatten(row: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}

    def walk(prefix: str, value: Any) -> None:
        if isinstance(value, dict):
            for k, v in value.items():
                walk(f"{prefix}.{k}" if prefix else str(k), v)
        elif isinstance(value, list):
            out[prefix] = json.dumps(value, ensure_ascii=False)
        else:
            out[prefix] = "" if value is None else str(value)

    walk("", row)
    return out


def first(flat: dict[str, str], *keys: str) -> str:
    for key in keys:
        value = flat.get(key)
        if value not in (None, ""):
            return value
    return ""


def fmt_num(value: Any) -> str:
    if value in (None, ""):
        return ""
    num = clean_erp_number(value, default=None)
    if num is None:
        return str(value)
    if num.is_integer():
        return str(int(num))
    return str(round(num, 6))


def normalize_sales(rows: list[Any]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for row in rows:
        flat = flatten(row)
        out.append({
            "order_id": first(flat, "BillNo", "BillId", "Id", "OrderNo", "Code"),
            "order_date": first(flat, "BillDate", "DoBillDate", "OrderDate", "CreateTime")[:10],
            "store_id": first(
                flat, "CustId", "CustomerId", "CustCode", "CustomerCode", "DistributorId"
            ),
            "store_name": first(flat, "CustName", "CustomerName", "DistributorName", "BranchName"),
            "sku_id": first(flat, "ProdId", "ProductId", "ProdCode", "ProductCode", "MaterialCode"),
            "sku_name": first(flat, "ProdName", "ProductName", "MaterialName", "ProductFullName"),
            "category": first(flat, "ProdLineName", "CategoryName", "KindName"),
            "brand": first(flat, "BrandName", "ProductBrandName"),
            "quantity": fmt_num(first(flat, "Qty", "Quantity", "MinUnitQty", "Num")),
            "unit_price": fmt_num(first(flat, "Price", "UnitPrice", "TaxPrice")),
            "cost_price": fmt_num(first(flat, "CostPrice", "CurrentTruchCost")),
            "amount": fmt_num(first(flat, "Amount", "TaxAmount", "TotalAmount", "Money")),
            "cost_amount": fmt_num(first(flat, "CostAmount")),
            "gross_profit": fmt_num(first(flat, "GrossProfit", "Profit")),
            "origin_order_no": first(flat, "SourceBillNo", "OriginalBillNo", "BillNo"),
            "salesman_id": first(flat, "EmpId", "EmployeeId"),
            "salesman_name": first(flat, "EmpName", "EmployeeName", "SalesmanName"),
            "deliver_id": "",
            "deliver_name": "",
            "business_attr": first(flat, "BussLineId", "BusinessLineId"),
            "business_attr_name": first(flat, "BussLineName", "BusinessLineName"),
            "area_id": first(flat, "RegionId", "AreaId"),
            "area_name": first(flat, "RegionName", "AreaName"),
            "store_group": first(flat, "ChannelTypeName", "CustChannelTypeName"),
            "store_grade": first(flat, "CustTypeName", "CustomerTypeName"),
            "settle_method": first(flat, "PayTypeName", "SettleModeName"),
            "bill_from": "yifenxiao",
            "dept_name": first(flat, "DepartmentName", "OrgName"),
            "order_note": first(flat, "Remark", "Memo"),
            # 门店联系人/电话属于 PII，不落标准销售表
            "contact_name": "",
            "contact_tel": "",
            "submit_time": first(flat, "SubmitTime", "CreateTime"),
            "approve_time": first(flat, "AuditTime"),
            "stock_time": first(flat, "StockTime"),
            "sign_time": first(flat, "SignTime"),
            "settle_time": first(flat, "SettleTime"),
            "complete_time": first(flat, "CompleteTime"),
            "return_amount": fmt_num(first(flat, "ReturnAmount")),
            "return_quantity": fmt_num(first(flat, "ReturnQty", "ReturnQuantity")),
            "sign_diff_amount": fmt_num(first(flat, "SignDiffAmount")),
            "sign_diff_quantity": fmt_num(first(flat, "SignDiffQty", "SignDiffQuantity")),
        })
    return out


def normalize_inventory(rows: list[Any]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for row in rows:
        flat = flatten(row)
        out.append({
            "sku_id": first(
                flat, "ProdId", "ProductId", "ProdCode", "ProductCode", "MaterialCode", "Id"
            ),
            "sku_name": first(
                flat, "ProdName", "ProductName", "MaterialName", "ProductFullName", "Name"
            ),
            "category": first(flat, "ProdLineName", "CategoryName", "KindName"),
            "brand": first(flat, "BrandName", "ProductBrandName"),
            "quantity": fmt_num(
                first(flat, "Quantity", "Qty", "MinUnitQty", "UnitTruchQty", "RealityTruchQty")
            ),
            "unit_cost": fmt_num(first(flat, "CurrentTruchCost", "CostPrice", "TruchPrice")),
            "total_value": fmt_num(first(flat, "Amount", "CostAmount", "CurrentTruchCostAmount")),
            "expiry_date": first(flat, "ExpDate", "ExpireDate")[:10],
            "last_sale_date": "",
            "avg_daily_sales": "",
            "days_of_stock": "",
            "warehouse": first(
                flat, "WarehouseName", "WareHouseName", "Warehouse", "BranchName"
            ),
            "stocktake_at": first(
                flat, "DoBillDate", "BillDate", "StocktakeAt", "BusinessDate", "CreateTime"
            )[:10],
        })
    return out


def normalize_stores(rows: list[Any]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for row in rows:
        flat = flatten(row)
        out.append({
            "store_id": first(flat, "Id", "CustomerId", "CustId", "DistributorId", "Code"),
            "store_name": first(
                flat, "Name", "CustomerName", "CustName", "DistributorName", "BranchName"
            ),
            "area": first(flat, "RegionName", "AreaName", "OrgName"),
            "store_type": first(flat, "CustTypeName", "CustomerTypeName", "ChannelTypeName"),
            "tier": first(flat, "GradeName", "LevelName"),
            "salesperson": first(flat, "EmpName", "EmployeeName", "SalesmanName"),
            "monthly_target": "",
        })
    return out


def body_for(
    kind: str, cfg: dict[str, Any], start_date: str, end_date: str
) -> dict[str, Any] | None:
    line_id = business_line_id(cfg)
    if kind == "business_line_type":
        return {"BussLineId": line_id, "Type": 1}
    if kind == "business_line":
        return {"BussLineId": line_id}
    if kind == "valid_lookup":
        return {"IsValid": None}
    if kind == "empty":
        return {}
    if kind == "product_attribute":
        return {"productAttributeEnum": 1}
    if kind == "transregion_sale":
        return {"PageSize": 200, "PageNum": 1, "IsForNotice": False}
    if kind == "sale_order_detail":
        return {
            "BeginBillDate": start_date,
            "EndBillDate": end_date,
            "DistributorContractIds": [],
            "DistributorIds": [],
            "BranchIds": [],
            "BillTypeSubIds": [],
            "BillStatuss": ["3", "4", "5", "6"],
            "ItemTypes": [],
            "CustChannelTypeIds": [],
            "CustTypeIds": [],
            "CustDefinedTypeIds": [],
            "CustIds": [],
            "WareHouseIds": [],
            "CustSystemIds": [],
            "EmpIds": [],
            "BussLineIds": [],
            "ProdLineIds": [],
            "ProdIds": [],
            "SourceSysTypes": [],
            "BillTypeIds": [5],
        }
    if kind == "purchase_order_detail":
        return {
            "BranchIds": [],
            "BeginDoBillDate": start_date,
            "EndDoBillDate": end_date,
            "BillTypeSubIds": [],
            "BillStatus": [],
            "SuppIds": [],
            "ProdIds": [],
            "SuppStatusList": [],
            "BusinessLineIds": [],
            "ProdLineIds": [],
            "SaleOrgIdList": [],
            "DeliveryTypeCodes": [],
            "ItemTypes": [],
            "NewSupplierIds": [],
            "BillTypeIds": [1],
        }
    if kind == "stock_balance":
        return {
            "WarehouseIds": [],
            "ProdIds": [],
            "StockMoveTypes": [],
            "DoBeginTime": start_date,
            "DoEndTime": end_date,
            "UnitType": 1,
        }
    return None


def build_specs(cfg: dict[str, Any]) -> list[ApiSpec]:
    cid = company_id(cfg)
    return [
        ApiSpec(
            "permissions_mainmenus", "GET", "/api/sso/permissions/mainmenus", required=True
        ),
        ApiSpec("identity_profile", "GET", "/api/sso/identity/profile", required=True),
        ApiSpec(
            "business_lines",
            "GET",
            "/api/basedata/businessline/getuserbusinesslines",
            required=True,
        ),
        ApiSpec("navigation", "GET", "/api/basedata/navigation"),
        ApiSpec(
            "company",
            "GET",
            f"/api/basedata/company/{cid}" if cid else "/api/basedata/company/0",
        ),
        ApiSpec(
            "home_customer_statistic",
            "POST",
            "/api/analysis/customerstatistic/_search",
            "home",
            "business_line_type",
        ),
        ApiSpec(
            "home_sedo_statistic",
            "POST",
            "/api/analysis/sedostatistic/_search",
            "home",
            "business_line_type",
        ),
        ApiSpec(
            "home_sedo_day_statistic",
            "POST",
            "/api/analysis/sedodaystatistic/_search",
            "home",
            "business_line",
        ),
        ApiSpec(
            "distributor_contracts",
            "POST",
            "/api/basedata/distributorcontract/lookup?pagesize=200&pagenum=1",
            "stores",
            "valid_lookup",
            True,
        ),
        ApiSpec(
            "distributors",
            "POST",
            "/api/basedata/distributor/lookup?pagesize=200&pagenum=1",
            "stores",
            "valid_lookup",
            True,
        ),
        ApiSpec(
            "branches",
            "POST",
            "/api/basedata/branch/lookup?pagesize=200&pagenum=1",
            "stores",
            "valid_lookup",
            True,
        ),
        ApiSpec(
            "customers",
            "POST",
            "/api/basedata/customers/lookup?pagesize=200&pagenum=1",
            "stores",
            "empty",
            True,
        ),
        ApiSpec(
            "warehouses",
            "POST",
            "/api/basedata/warehouses/lookup?pagesize=200&pagenum=1",
            "raw",
            "empty",
            True,
        ),
        ApiSpec(
            "employees",
            "POST",
            "/api/basedata/employees/lookup?pagesize=200&pagenum=1",
            "raw",
            "empty",
            True,
        ),
        ApiSpec(
            "products",
            "POST",
            "/api/basedata/product/_search/attribute?pagesize=200&pagenum=1",
            "inventory",
            "product_attribute",
            True,
        ),
        ApiSpec(
            "product_lines",
            "POST",
            "/api/basedata/productline/lookup?pagesize=200&pagenum=1",
            "raw",
            "empty",
            True,
        ),
        ApiSpec(
            "suppliers",
            "POST",
            "/api/basedata/supplier/lookup?pagesize=200&pagenum=1",
            "raw",
            "empty",
            True,
        ),
        ApiSpec(
            "businessline_lookup",
            "POST",
            "/api/basedata/businessline/lookup?pagesize=200&pagenum=1",
            "raw",
            "empty",
            True,
        ),
        ApiSpec(
            "saleorg_lookup",
            "POST",
            "/api/basedata/saleorg/lookup?Pagesize=200&Pagenum=1",
            "raw",
            "empty",
            True,
        ),
        ApiSpec(
            "customer_channel_types",
            "POST",
            "/api/basedata/customerchanneltype/lookup?pagesize=200&pagenum=1",
            "raw",
            "empty",
            True,
        ),
        ApiSpec(
            "customer_types",
            "POST",
            "/api/basedata/customertype/lookup?pagesize=200&pagenum=1",
            "raw",
            "empty",
            True,
        ),
        ApiSpec(
            "customer_defined_types",
            "POST",
            "/api/basedata/customerdefinedtype/lookup?pagesize=200&pagenum=1",
            "raw",
            "empty",
            True,
        ),
        ApiSpec(
            "sale_order_detail",
            "POST",
            "/api/analysis/saleordertable/detail/search?pageSize=200&pageNum=1",
            "sales",
            "sale_order_detail",
            True,
            200,
            500,
            True,
        ),
        ApiSpec(
            "sale_order_exec_detail",
            "POST",
            "/api/analysis/saleordertable/execdetail/search?pageSize=200&pageNum=1",
            "sales",
            "sale_order_detail",
            True,
            200,
            500,
        ),
        ApiSpec(
            "transregion_sale_orders",
            "POST",
            "/api/sale/transregionsaleorder/pc/_search",
            "sales",
            "transregion_sale",
            True,
            200,
            500,
        ),
        ApiSpec(
            "purchase_order_detail",
            "POST",
            "/api/purchase/order/table/detail?PageSize=200&PageNum=1",
            "raw",
            "purchase_order_detail",
            True,
            200,
            500,
        ),
        ApiSpec(
            "inventory_stock_balance_log",
            "POST",
            "/api/inventory/icstockballog/_search?pagesize=200&pagenum=1",
            "inventory",
            "stock_balance",
            True,
            200,
            500,
            True,
        ),
    ]


def fetch_spec(
    cfg: dict[str, Any],
    headers: dict[str, Any],
    spec: ApiSpec,
    start_date: str,
    end_date: str,
    dry_run: bool,
) -> dict[str, Any]:
    base = api_base(cfg)
    body = body_for(spec.body_kind, cfg, start_date, end_date)
    pages: list[dict[str, Any]] = []
    all_items: list[Any] = []
    page_limit = 1 if dry_run and spec.paged else spec.max_pages
    failures: list[str] = []
    seen_page_keys: set[str] = set()

    for page_num in range(1, page_limit + 1):
        path = spec.path
        req_body = body
        if spec.paged:
            path = page_url(path, spec.page_size, page_num)
            req_body = page_body(body or {}, spec.page_size, page_num)
        url = path if path.startswith("http") else f"{base}{path}"
        status, payload = None, None
        for attempt in range(1, 4):
            try:
                status, payload = http_json(spec.method, url, headers, req_body)
                break
            except Exception as exc:
                if attempt == 3:
                    failures.append(str(exc))
                time.sleep(attempt)
        items = get_items(payload)
        total_count: Any = payload.get("TotalCount") if isinstance(payload, dict) else ""
        page_record = {
            "page": page_num,
            "status": status,
            "count": len(items),
            "total_count": total_count,
        }
        pages.append(page_record)

        if page_num == 1:
            write_json(RAW_DIR / f"{spec.name}.page1.json", payload)
        if status != 200:
            break
        if spec.paged:
            page_key = json.dumps(items[:2], ensure_ascii=False, sort_keys=True)
            if page_num > 1 and page_key in seen_page_keys:
                break
            seen_page_keys.add(page_key)
            all_items.extend([x for x in items if isinstance(x, dict)])
            if len(items) < spec.page_size:
                break
        else:
            all_items = items if isinstance(items, list) else []
            break

    full_payload = {
        "name": spec.name,
        "path": spec.path,
        "method": spec.method,
        "kind": spec.kind,
        "start_date": start_date,
        "end_date": end_date,
        "pages": pages,
        "items": all_items,
        "failures": failures,
    }
    write_json(RAW_DIR / f"{spec.name}.json", full_payload)
    if all_items and all(isinstance(x, dict) for x in all_items):
        write_csv(REPORTS_DIR / f"yifenxiao_{spec.name}.csv", all_items)
    return full_payload


def dedupe(rows: list[T]) -> list[T]:
    out: list[T] = []
    seen: set[str] = set()
    for row in rows:
        key = json.dumps(row, ensure_ascii=False, sort_keys=True)
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out


def build_standard_rows(results: dict[str, Any]) -> dict[str, list[dict[str, str]]]:
    # 销售以 sale_order_detail 为权威主表；仅当订单未在主表出现时才从执行明细/跨区订单补充，
    # 绝不拼接翻倍
    primary_sales = normalize_sales(list(results.get("sale_order_detail", {}).get("items") or []))
    seen_order_ids = {r.get("order_id", "") for r in primary_sales if r.get("order_id")}
    merged_sales = list(primary_sales)
    for aux_name in ("sale_order_exec_detail", "transregion_sale_orders"):
        aux_rows = normalize_sales(list(results.get(aux_name, {}).get("items") or []))
        if aux_name == "sale_order_exec_detail" and not primary_sales:
            for row in aux_rows:
                merged_sales.append(row)
                if row.get("order_id"):
                    seen_order_ids.add(row["order_id"])
            continue
        new_oids: set[str] = set()
        for row in aux_rows:
            oid = row.get("order_id", "")
            if oid and oid not in seen_order_ids:
                merged_sales.append(row)
                new_oids.add(oid)
        seen_order_ids.update(new_oids)

    # 严禁将库存结存流水与商品主档目录混拼成库存快照：优先使用库存结存，
    # 且按 (warehouse, sku_id) 仅保留最新营业日快照
    stock_log_items = list(results.get("inventory_stock_balance_log", {}).get("items") or [])
    inventory: list[dict[str, str]]
    if stock_log_items:
        norm_inv = normalize_inventory(stock_log_items)
        latest_by_key: dict[tuple[str, str], tuple[str, list[dict[str, str]]]] = {}
        passthrough_inv: list[dict[str, str]] = []
        for row in norm_inv:
            sku_id = str(row.get("sku_id") or "").strip()
            wh = str(row.get("warehouse") or "").strip()
            snap_dt = str(row.get("stocktake_at") or "").strip()
            if not sku_id:
                passthrough_inv.append(row)
                continue
            key = (wh, sku_id)
            cur = latest_by_key.get(key)
            if cur is None:
                latest_by_key[key] = (snap_dt, [row])
            else:
                best_dt, bucket = cur
                if snap_dt > best_dt:
                    latest_by_key[key] = (snap_dt, [row])
                elif snap_dt == best_dt:
                    bucket.append(row)
        collapsed_inv = passthrough_inv
        for _key, (best_dt, bucket) in latest_by_key.items():
            if best_dt:
                collapsed_inv.extend(bucket)
            else:
                collapsed_inv.append(bucket[-1])
        inventory = dedupe(collapsed_inv)
    else:
        inventory_raw = list(results.get("products", {}).get("items") or [])
        inventory = dedupe(normalize_inventory(inventory_raw))

    stores_raw: list[Any] = []
    for name in ("customers", "distributors", "branches", "distributor_contracts"):
        stores_raw.extend(results.get(name, {}).get("items") or [])

    sales = dedupe(merged_sales)
    stores = dedupe(normalize_stores(stores_raw))
    return {"sales": sales, "inventory": inventory, "stores": stores}


def key_field_non_empty(
    rows_by_kind: dict[str, list[dict[str, str]]],
) -> dict[str, dict[str, int]]:
    return {
        kind: {
            field: sum(1 for row in rows_by_kind.get(kind, []) if str(row.get(field, "")).strip())
            for field in fields
        }
        for kind, fields in KEY_FIELDS.items()
    }


def build_contract_check(
    rows_by_kind: dict[str, list[dict[str, str]]],
    results: dict[str, Any],
    dry_run: bool,
) -> dict[str, Any]:
    blocking_errors: list[str] = []
    warnings: list[str] = []
    standard_rows = {
        kind: len(rows_by_kind.get(kind, [])) for kind in ("sales", "inventory", "stores")
    }
    field_coverage = key_field_non_empty(rows_by_kind)
    raw_counts = {
        name: len(result.get("items") or [])
        for name, result in results.items()
    }

    for kind, count in standard_rows.items():
        if count <= 0:
            blocking_errors.append(f"{kind} 标准表为空")
        for field in KEY_FIELDS[kind]:
            filled = int(field_coverage.get(kind, {}).get(field) or 0)
            if filled <= 0:
                blocking_errors.append(f"{kind}.{field} 关键字段为空")
            elif filled < count:
                warnings.append(f"{kind}.{field} 覆盖不完整: {filled}/{count}")

    probe_cfg: dict[str, Any] = {"yifenxiao": {"identity": {"company_id": ""}}}
    required_failures = [
        name for name, result in results.items()
        if next(
            (spec.required for spec in build_specs(probe_cfg) if spec.name == name),
            False,
        )
        and not any(page.get("status") == 200 for page in result.get("pages") or [])
    ]
    if required_failures:
        blocking_errors.append("必需接口失败: " + ", ".join(sorted(required_failures)))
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

    return {
        "contract_version": CONTRACT_VERSION,
        "contract_status": status,
        "blocking_errors": sorted(set(blocking_errors)),
        "warnings": sorted(set(warnings)),
        "field_coverage": field_coverage,
        "counting_basis": {
            "standard_rows.sales": (
                "益分销 sales.csv 来自销售订单明细、执行明细和跨区销售订单接口；"
                "未覆盖退货/作废/冲销时不得称为完整净销售"
            ),
            "standard_rows.inventory": (
                "inventory.csv 来自库存流水和商品接口；商品主数据只作为库存候选，不代表盘点确认"
            ),
            "standard_rows.stores": (
                "stores.csv 来自客户、经销商、分公司和合同 lookup；联系人和电话不进入标准输出"
            ),
            "raw_counts": raw_counts,
            "standard_rows": standard_rows,
        },
        "llm_allowed_scopes": sorted(set(scopes)),
    }


def write_standard_tables(
    rows_by_kind: dict[str, list[dict[str, str]]], dry_run: bool
) -> dict[str, int]:
    counts = {
        kind: len(rows_by_kind.get(kind, [])) for kind in ("sales", "inventory", "stores")
    }
    if dry_run:
        return counts
    write_csv(DATA_DIR / "sales.csv", rows_by_kind["sales"], default_columns=SALES_COLUMNS)
    write_csv(
        DATA_DIR / "inventory.csv", rows_by_kind["inventory"], default_columns=INVENTORY_COLUMNS
    )
    write_csv(DATA_DIR / "stores.csv", rows_by_kind["stores"], default_columns=STORES_COLUMNS)
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description="益分销经销商版自动抓取")
    parser.add_argument("--config", default=str(CONFIG_FILE))
    parser.add_argument("--start-date", default="")
    parser.add_argument("--end-date", default=datetime.now(CST).strftime("%Y-%m-%d"))
    parser.add_argument("--fetch-days", type=int, default=0)
    parser.add_argument("--full-year", action="store_true", help="从当年 1 月 1 日抓到 end-date")
    parser.add_argument(
        "--dry-run", action="store_true", help="只抓每个分页接口第一页，不写标准 CSV"
    )
    args = parser.parse_args()

    ensure_dirs()
    cfg = load_config(Path(args.config))
    fetch_days = args.fetch_days or int(cfg.get("fetch_days") or 30)
    if args.start_date:
        start_date = args.start_date
    elif args.full_year:
        start_date = f"{datetime.now(CST).year}-01-01"
    else:
        start_date = date_back(fetch_days)
    end_date = args.end_date

    headers = build_headers(cfg)
    specs = build_specs(cfg)
    log("=" * 50)
    log(f"益分销抓取开始: {start_date} ~ {end_date}")

    results: dict[str, dict[str, Any]] = {}
    for spec in specs:
        log(f"  {spec.name}: 开始")
        result = fetch_spec(cfg, headers, spec, start_date, end_date, args.dry_run)
        results[spec.name] = result
        ok_pages = [p for p in result["pages"] if p["status"] == 200]
        failed_pages = [p for p in result["pages"] if p["status"] != 200]
        row_count = len(result.get("items") or [])
        status_text = "OK" if (ok_pages and not failed_pages) else "FAIL"
        log(f"  {spec.name}: {status_text}, rows={row_count}, pages={len(result['pages'])}")
        if spec.required and (not ok_pages or failed_pages):
            raise RuntimeError(
                f"必需接口抓取不完整或失败: {spec.name}（失败页数={len(failed_pages)}）"
            )

    rows_by_kind = build_standard_rows(results)
    counts = write_standard_tables(rows_by_kind, args.dry_run)
    contract_check = build_contract_check(rows_by_kind, results, args.dry_run)
    yifenxiao_node = cfg.get("yifenxiao", {}) or {}
    session_node = yifenxiao_node.get("session") or {}
    jwt_payload: Any = session_node.get("jwt_payload") or decode_jwt_payload(
        str(headers.get("Authorization") or "")
    )
    summary: dict[str, Any] = {
        "time_cst": datetime.now(CST).isoformat(timespec="seconds"),
        "dry_run": args.dry_run,
        "start_date": start_date,
        "end_date": end_date,
        "company": (cfg.get("yifenxiao", {}).get("identity") or {}).get("company_name"),
        "account": (cfg.get("yifenxiao", {}).get("identity") or {}).get("user_name"),
        "jwt_expiry_cst": token_expiry_cst(jwt_payload),
        "contract_version": contract_check["contract_version"],
        "contract_status": contract_check["contract_status"],
        "blocking_errors": contract_check["blocking_errors"],
        "warnings": contract_check["warnings"],
        "field_coverage": contract_check["field_coverage"],
        "counting_basis": contract_check["counting_basis"],
        "llm_allowed_scopes": contract_check["llm_allowed_scopes"],
        "contract_check": contract_check,
        "api_count": len(specs),
        "apis": [
            {
                "name": name,
                "kind": result.get("kind"),
                "pages": len(result.get("pages") or []),
                "rows": len(result.get("items") or []),
                "first_status": (result.get("pages") or [{}])[0].get("status"),
                "failures": result.get("failures") or [],
            }
            for name, result in results.items()
        ],
        "standard_rows": counts,
        "raw_dir": str(RAW_DIR),
        "standard_files": {
            "sales": str(DATA_DIR / "sales.csv"),
            "inventory": str(DATA_DIR / "inventory.csv"),
            "stores": str(DATA_DIR / "stores.csv"),
        },
    }
    write_json(REPORTS_DIR / "yifenxiao_api_summary.json", summary)
    write_json(REPORTS_DIR / "yifenxiao_contract_check.json", contract_check)
    LAST_REFRESH_FILE.write_text(datetime.now(CST).isoformat(timespec="seconds"), encoding="utf-8")
    log(
        f"✓ 标准表 rows: sales={counts['sales']} "
        f"inventory={counts['inventory']} stores={counts['stores']}"
    )
    log(f"✓ 摘要: {REPORTS_DIR / 'yifenxiao_api_summary.json'}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        log(f"✗ 异常: {exc}")
        sys.exit(1)
