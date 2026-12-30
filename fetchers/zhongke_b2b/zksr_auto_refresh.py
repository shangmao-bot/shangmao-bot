#!/usr/bin/env python3
"""中科B2B ERP 数据自动刷新脚本

设计要点：
- Token 有效期 720 分钟（12 小时），每次运行重新登录并落地
- /auth/login   返回 code=200；业务接口返回 code=0
- /trade/after/list **必须** POST，GET 会返回 500
- 列表接口分页字段：pageNo / pageSize，data.list + data.total
- 单接口失败不阻断后续接口（写 refresh.log 留存错误，主流程继续）
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import sys as _smb_sys
import time
import traceback
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path as _smb_Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request

_smb_shared = _smb_Path(__file__).resolve().parent.parent / '_shared'
if _smb_shared.is_dir() and str(_smb_shared) not in _smb_sys.path:
    _smb_sys.path.insert(0, str(_smb_shared))

from fetch_kit import (  # noqa: E402
    atomic_write_csv,
    clean_erp_number,
    page_fingerprint_sha256,
    urlopen_with_retry,
)
from metric_contract import (  # noqa: E402
    build_core_fact_support,
    build_metric_support,
    normalize_support_status,
)
from readonly_guard import validate_http_url, write_secure_json  # noqa: E402

# === 默认配置（优先读取 DEALER_DATA_DIR，绝不静默污染家目录） ===
DATA_DIR = os.path.expanduser(os.environ.get("DEALER_DATA_DIR", "~/.dealer-data"))
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
REPORTS_DIR = os.path.join(DATA_DIR, "reports")
DEFAULT_BASE_URL = "https://b2badmin.zksr.cn/prod-api"
LOG_FILE = os.path.join(DATA_DIR, "refresh.log")
TOKEN_FILE = os.path.join(DATA_DIR, ".token")
LAST_REFRESH_FILE = os.path.join(DATA_DIR, ".last_refresh")

Row = dict[str, Any]

_BASE_URL = DEFAULT_BASE_URL
_AUTH_CREDS: tuple[str, str] | None = None
_CURRENT_TOKEN: str = ""
_STALE_TOKENS: set[str] = set()
_PAGINATION_WARNINGS: list[str] = []

SALES_COLUMNS = [
    "order_id", "order_date", "store_id", "store_name", "sku_id", "sku_name", "category", "brand",
    "quantity", "unit_price", "cost_price", "amount", "cost_amount", "gross_profit",
    "delivery_cost", "promotion_cost", "origin_order_no", "salesman_id", "salesman_name",
    "deliver_id", "deliver_name", "business_attr", "business_attr_name", "area_id", "area_name",
    "store_group", "store_grade", "settle_method", "bill_from", "dept_name", "order_note",
    "contact_name", "contact_tel", "submit_time", "approve_time", "stock_time", "sign_time",
    "settle_time", "complete_time", "return_amount", "return_quantity",
    "sign_diff_amount", "sign_diff_quantity",
    "source_system", "source_table", "account_set", "return_source", "data_confidence",
]
INVENTORY_COLUMNS = [
    "sku_id", "sku_name", "category", "brand", "quantity", "unit_cost", "total_value",
    "expiry_date", "last_sale_date", "avg_daily_sales", "days_of_stock", "warehouse",
    "stock_basis", "stocktake_at", "unit_basis", "data_confidence",
]
STORES_COLUMNS = [
    "store_id", "store_name", "area", "store_type", "tier", "salesperson", "monthly_target",
]
KEY_FIELDS = {
    "sales": [
        "order_id", "order_date", "store_id", "store_name",
        "sku_id", "sku_name", "quantity", "amount",
    ],
    "inventory": ["sku_id", "sku_name", "quantity", "total_value"],
    "stores": ["store_id", "store_name", "area"],
}
CONTRACT_VERSION = "dealer-erp-contract.v1"
BLOCKED_LLM_SCOPES = ["data_governance_only"]
WARN_LLM_SCOPES = [
    "data_governance", "limited_sales_inventory_advice", "confidence_labeled_advice",
]
PASS_LLM_SCOPES = [
    "sales_analysis",
    "inventory_analysis",
    "store_analysis",
    "confidence_labeled_advice",
]
PRICE_LEVEL_FIELDS = (
    [f"salePrice{i}" for i in range(1, 11)]
    + [f"midSalePrice{i}" for i in range(1, 11)]
    + [f"largeSalePrice{i}" for i in range(1, 11)]
)


def log(msg: str, also_print: bool = True) -> None:
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    os.makedirs(DATA_DIR, exist_ok=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    if also_print:
        print(msg)


def load_config() -> dict[str, Any]:
    if not os.path.exists(CONFIG_PATH):
        log(f"❌ 配置文件不存在: {CONFIG_PATH}")
        sys.exit(1)
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        loaded = json.load(f)
        return dict(loaded) if isinstance(loaded, dict) else {}


def api_request(
    path: str,
    token: str,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    timeout: int = 30,
    *,
    _allow_reauth: bool = True,
) -> Any:
    """统一请求封装。path 以 / 开头或不带，都会自动拼到 base_url 后面。"""
    global _CURRENT_TOKEN
    eff_token = _CURRENT_TOKEN if (token in _STALE_TOKENS and _CURRENT_TOKEN) else token
    if path.startswith("http"):
        url = path
    else:
        url = f"{_BASE_URL}{path if path.startswith('/') else '/' + path}"
    headers = {
        "Authorization": f"Bearer {eff_token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = Request(url, data=data, headers=headers, method=method)
    try:
        _status, _headers, raw = urlopen_with_retry(
            req, timeout=timeout, raise_for_http_error=True
        )
        parsed = json.loads(raw.decode("utf-8"))
        if isinstance(parsed, dict) and parsed.get("code") == 401 and _allow_reauth and _AUTH_CREDS:
            log("  ⚠️ Token 失效（code=401），自动重新登录并重试...")
            _STALE_TOKENS.add(eff_token)
            new_tok = login(_AUTH_CREDS[0], _AUTH_CREDS[1], _BASE_URL)
            if new_tok:
                _CURRENT_TOKEN = new_tok
                return api_request(
                    path, new_tok, method=method, body=body, timeout=timeout, _allow_reauth=False
                )
        return parsed
    except HTTPError as e:
        if e.code == 401 and _allow_reauth and _AUTH_CREDS:
            log("  ⚠️ Token 失效（HTTP 401），自动重新登录并重试...")
            _STALE_TOKENS.add(eff_token)
            new_tok = login(_AUTH_CREDS[0], _AUTH_CREDS[1], _BASE_URL)
            if new_tok:
                _CURRENT_TOKEN = new_tok
                return api_request(
                    path, new_tok, method=method, body=body, timeout=timeout, _allow_reauth=False
                )
        log(f"  ⚠️ HTTP {e.code} {method} {path}")
        return None
    except URLError as e:
        log(f"  ⚠️ 网络错误 {method} {path}: {e.reason}")
        return None
    except Exception as e:
        log(f"  ⚠️ 异常 {method} {path}: {e}")
        return None


def is_ok(result: Any) -> bool:
    """中科B2B：业务接口 code=0，认证接口 code=200，两者都算成功。"""
    return isinstance(result, dict) and result.get("code") in (0, 200)


def login(username: str, password: str, base_url: str = DEFAULT_BASE_URL) -> str | None:
    global _AUTH_CREDS, _CURRENT_TOKEN
    url = f"{base_url}/auth/login"
    body = json.dumps({"username": username, "password": password}).encode("utf-8")
    req = Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    try:
        _status, _headers, raw = urlopen_with_retry(
            req, timeout=15, raise_for_http_error=True
        )
        result = json.loads(raw.decode("utf-8"))
    except Exception as e:
        log(f"❌ 登录异常: {e}")
        return None
    if not is_ok(result):
        err_code = result.get("code") if isinstance(result, dict) else None
        err_msg = result.get("msg") if isinstance(result, dict) else str(result)
        log(f"❌ 登录失败: code={err_code} msg={err_msg}")
        return None
    token = (result.get("data") or {}).get("access_token")
    expires_in = (result.get("data") or {}).get("expires_in")
    if not token:
        log("❌ 登录返回缺少 access_token")
        return None
    try:
        if os.environ.get("SMB_SKIP_CONFIG_WRITE") != "1":
            write_secure_json(
                TOKEN_FILE,
                {
                    "token": token,
                    "created_at": datetime.now().isoformat(),
                    "expires_in_min": expires_in or 720,
                },
            )
    except Exception:
        pass
    _AUTH_CREDS = (username, password)
    token_str = str(token) if token is not None else ""
    _CURRENT_TOKEN = token_str
    return token_str or None


def fetch_pages(
    path: str,
    token: str,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    page_size: int = 200,
    max_pages: int = 200,
) -> list[Row]:
    """通用分页拉取。GET 把 pageNo/pageSize 拼到 URL，POST 写进 body。"""
    items: list[Row] = []
    seen_fps: set[str] = set()
    is_orders = path == "/trade/order/getOperatorOrderPageListNew"
    order_ids: set[str] = set()
    declared: int | None = None
    page = 1
    while page <= max_pages:
        if method == "GET":
            sep = "&" if "?" in path else "?"
            url = f"{path}{sep}pageNo={page}&pageSize={page_size}"
            result = api_request(url, token)
        else:
            paged_body = dict(body or {})
            paged_body["pageNo"] = page
            paged_body["pageSize"] = page_size
            result = api_request(path, token, method="POST", body=paged_body)

        if not is_ok(result):
            msg = result.get("msg") if isinstance(result, dict) else "无响应"
            log(f"  ⚠️ {path} 第 {page} 页拉取失败: {msg}")
            raise RuntimeError(f"{path} 第 {page} 页拉取失败: {msg}")

        data = result.get("data") or {}
        if isinstance(data, dict):
            batch = data.get("list", [])
            total = data.get("total")
        else:
            batch = data if isinstance(data, list) else []
            total = None
        if is_orders:
            if total is not None:
                total = int(total)
                if declared is not None and total != declared:
                    raise RuntimeError(f"订单总数在翻页期间变化：{declared} → {total}，请重新抓取")
                declared = total
            for row in batch:
                key = text_value(row, "orderNo", "orderId")
                if not key or key in order_ids:
                    raise RuntimeError(
                        f"第 {page} 页订单缺编号或重复，已取得 {len(order_ids)} 个唯一订单，"
                        f"声明总数 {declared}，请重新抓取"
                    )
                order_ids.add(key)
            total = declared
        if not batch:
            break
        fp = page_fingerprint_sha256(batch)
        if fp in seen_fps:
            warn_msg = f"{path} 第 {page} 页与前页完全重复，已熔断停止翻页"
            _PAGINATION_WARNINGS.append(warn_msg)
            log(f"  ⚠️ {warn_msg}")
            break
        seen_fps.add(fp)

        items.extend(batch)
        if total is not None and len(items) >= total:
            break
        if len(batch) < page_size and declared is None:
            break
        page += 1
        time.sleep(0.2)
    else:
        if page > max_pages:
            warn_msg = f"{path} 达到安全翻页上限 {max_pages} 页，可能未抓全"
            _PAGINATION_WARNINGS.append(warn_msg)
            log(f"  ⚠️ {warn_msg}")
    if declared is not None and len(order_ids) != declared:
        raise RuntimeError(
            f"订单数不符：实际取得 {len(order_ids)} 个唯一订单，声明总数 {declared}，"
            f"差额 {declared - len(order_ids)}，停止入库"
        )
    return items


def save_csv(rows: list[Row], filename: str, fields: list[str]) -> None:
    path = os.path.join(DATA_DIR, filename)
    if not rows:
        log(f"  ⚠️ {filename}: 无数据，跳过")
        # 原子写入表头空文件，避免下游脚本读到半截或报错"文件不存在"
        atomic_write_csv(path, fields, [])
        return
    atomic_write_csv(path, fields, rows)
    log(f"  ✓ {filename}: {len(rows)} 条")


def first_value(row: Any, *keys: str) -> Any:
    if not isinstance(row, dict):
        return ""
    lowered = {str(k).lower(): v for k, v in row.items()}
    for key in keys:
        if key in row and row[key] not in (None, ""):
            return row[key]
        value = lowered.get(str(key).lower())
        if value not in (None, ""):
            return value
    return ""


def text_value(row: Any, *keys: str) -> str:
    value = first_value(row, *keys)
    return "" if value in (None, "") else str(value)


def number_value(row: Any, *keys: str) -> float | None:
    value = first_value(row, *keys)
    return clean_erp_number(value, default=None)


def format_number(value: float | None) -> str:
    if value is None:
        return ""
    return f"{value:.2f}".rstrip("0").rstrip(".")


def build_maps(rows: list[Row] | None, *keys: str) -> dict[str, Row]:
    out: dict[str, Row] = {}
    for row in rows or []:
        for key in keys:
            value = text_value(row, key)
            if value:
                out[value] = row
    return out


def build_cost_maps(
    products: list[Row] | None,
    skus: list[Row] | None,
    price_policies: list[Row] | None,
) -> tuple[dict[str, Row], dict[str, Row], dict[str, Row]]:
    product_map = build_maps(products, "spuId", "spuNo")
    sku_map = build_maps(skus, "skuId", "barcode", "spuId")
    price_map = build_maps(price_policies, "skuId", "barcode", "spuNo")
    return product_map, sku_map, price_map


def current_cost_for_detail(
    detail: Row,
    product_map: dict[str, Row],
    sku_map: dict[str, Row],
    price_map: dict[str, Row],
) -> float | None:
    sku_key = text_value(detail, "skuId", "barcode")
    spu_key = text_value(detail, "spuId", "spuNo")
    sku = sku_map.get(sku_key) or sku_map.get(spu_key) or {}
    product = product_map.get(spu_key) or product_map.get(text_value(sku, "spuId")) or {}
    price_policy = price_map.get(sku_key) or price_map.get(spu_key) or {}
    return (
        number_value(sku, "costPrice")
        or number_value(product, "costPrice")
        or number_value(price_policy, "costPrice", "midCostPrice", "largeCostPrice")
    )


def merge_return_rows(
    after_orders: list[Row] | None,
) -> tuple[dict[str, dict[str, Any]], list[Row]]:
    by_order: dict[str, dict[str, Any]] = {}
    orphans: list[Row] = []
    for row in after_orders or []:
        order_no = text_value(row, "sourceOrderNo", "orderNo", "supplierOrderNo")
        amount = number_value(row, "returnAmt", "refundAmt", "returnAmount")
        qty = number_value(row, "returnQty", "returnQtyTotal", "returnSkuQtyTotal")
        if not order_no:
            orphans.append(row)
            continue
        item = by_order.setdefault(
            order_no, {"return_amount": 0.0, "return_quantity": 0.0, "rows": []}
        )
        if amount is not None:
            item["return_amount"] += amount
        if qty is not None:
            item["return_quantity"] += qty
        item["rows"].append(row)
    return by_order, orphans


def standard_sales_rows(
    orders: list[Row] | None,
    after_orders: list[Row] | None,
    branches: list[Row] | None,
    colonels: list[Row] | None,
    areas: list[Row] | None,
    products: list[Row] | None = None,
    skus: list[Row] | None = None,
    price_policies: list[Row] | None = None,
) -> list[Row]:
    branch_map = build_maps(branches, "branchId", "branchNo")
    colonel_map = build_maps(colonels, "colonelId")
    area_map = build_maps(areas, "areaId")
    product_map, sku_map, price_map = build_cost_maps(
        products or [], skus or [], price_policies or []
    )
    returns_by_order, orphan_returns = merge_return_rows(after_orders)
    rows: list[Row] = []
    matched_returns: set[str] = set()

    for order in orders or []:
        order_id = text_value(order, "orderNo", "orderId", "id")
        branch_id = text_value(order, "branchId", "branchNo")
        branch = branch_map.get(branch_id, {})
        colonel_id = text_value(order, "colonelId", "pcolonelId")
        colonel = colonel_map.get(colonel_id, {})
        area_id = text_value(order, "areaId") or text_value(branch, "areaId")
        area = area_map.get(area_id, {})
        ret = (
            returns_by_order.get(order_id)
            or returns_by_order.get(text_value(order, "orderId"))
            or {}
        )
        if ret:
            matched_returns.add(order_id)

        details = order.get("supplierOrderDtlRespVOList")
        if not isinstance(details, list) or not details:
            details = [{}]

        order_has_detail_return = False
        for idx, detail in enumerate(details):
            if not isinstance(detail, dict):
                detail = {}
            quantity = number_value(detail, "demandNum", "totalNum", "signQty", "orderUnitQty")
            amount = number_value(detail, "demandAmt", "saleTotalAmt", "totalAmt")
            if amount is None and len(details) == 1:
                amount = number_value(
                    order, "orderAmt", "payAmt", "payAmount", "actualAmt", "realAmt",
                    "totalAmt", "totalAmount", "amount", "saleAmt", "saleTotalAmt", "subOrderAmt",
                )
            current_cost = (
                current_cost_for_detail(detail, product_map, sku_map, price_map) if detail else None
            )
            cost_amount = (
                quantity * current_cost
                if quantity is not None and current_cost is not None
                else None
            )
            gross_profit = (
                amount - cost_amount if amount is not None and cost_amount is not None else None
            )
            detail_return_amount = text_value(detail, "afterReturnAmtAfter", "afterReturnAmt")
            detail_return_quantity = text_value(detail, "returnQty", "afterReturnQty")
            if detail_return_amount or detail_return_quantity:
                order_has_detail_return = True
            order_level_return_amount = (
                format_number(ret.get("return_amount")) if idx == 0 and len(details) == 1 else ""
            )
            order_level_return_quantity = (
                format_number(ret.get("return_quantity")) if idx == 0 and len(details) == 1 else ""
            )
            raw_amount_text = (
                format_number(amount) or text_value(detail, "demandAmt", "saleTotalAmt", "totalAmt")
            )
            if not raw_amount_text and len(details) == 1:
                raw_amount_text = text_value(
                    order, "orderAmt", "payAmt", "payAmount", "actualAmt", "realAmt", "totalAmt",
                    "totalAmount", "amount", "saleAmt", "saleTotalAmt", "subOrderAmt",
                )
            rows.append({
                "order_id": order_id or text_value(order, "orderId"),
                "order_date": text_value(
                    order, "payTime", "orderCreateTime", "createTime", "orderTime"
                ),
                "store_id": branch_id,
                "store_name": text_value(order, "branchName") or text_value(branch, "branchName"),
                "sku_id": (
                    text_value(detail, "skuId", "barcode", "spuId")
                    or text_value(order, "skuId", "skuNo", "goodsId", "spuId", "skuCode", "barcode")
                ),
                "sku_name": (
                    text_value(detail, "spuName", "skuName", "goodsName", "productName")
                    or text_value(
                        order, "skuName", "goodsName", "spuName", "productName", "goodsTitle"
                    )
                ),
                "category": text_value(order, "categoryName", "catgoryName", "categoryId"),
                "brand": text_value(order, "brandName", "brandId"),
                "quantity": (
                    text_value(detail, "demandNum", "totalNum", "signQty", "orderUnitQty")
                    or (
                        text_value(order, "orderQty", "goodsQty", "skuQty", "totalQty")
                        if len(details) == 1
                        else ""
                    )
                ),
                "unit_price": text_value(detail, "price", "originalPrice", "minDemandPrice"),
                "cost_price": format_number(current_cost),
                "amount": raw_amount_text,
                "cost_amount": format_number(cost_amount),
                "gross_profit": format_number(gross_profit),
                "delivery_cost": "",
                "promotion_cost": text_value(
                    detail, "discountAmt", "couponDiscountAmt", "activityDiscountAmt"
                ),
                "origin_order_no": text_value(order, "supplierOrderNo", "sourceOrderNo"),
                "salesman_id": colonel_id,
                "salesman_name": (
                    text_value(order, "colonelName") or text_value(colonel, "colonelName")
                ),
                "deliver_id": "",
                "deliver_name": "",
                "business_attr": text_value(order, "platform"),
                "business_attr_name": text_value(order, "platformName", "source"),
                "area_id": area_id,
                "area_name": (
                    text_value(order, "areaName")
                    or text_value(colonel, "areaName")
                    or text_value(area, "areaName")
                ),
                "store_group": "",
                "store_grade": "",
                "settle_method": text_value(order, "payWay", "payWayName"),
                "bill_from": "zksr_b2b",
                "dept_name": "",
                "order_note": text_value(order, "memo", "remark"),
                # 联系人属于 PII，不落标准销售表
                "contact_name": "",
                "contact_tel": "",
                "submit_time": text_value(order, "createTime", "orderCreateTime"),
                "approve_time": "",
                "stock_time": "",
                "sign_time": text_value(order, "receiveTime"),
                "settle_time": text_value(order, "payTime"),
                "complete_time": text_value(order, "finishTime", "completeTime", "receiveTime"),
                "return_amount": detail_return_amount or order_level_return_amount,
                "return_quantity": detail_return_quantity or order_level_return_quantity,
                "sign_diff_amount": text_value(detail, "discrepancyAmt"),
                "sign_diff_quantity": text_value(detail, "shortageNum"),
                "source_system": "zksr_b2b",
                "source_table": "operator_order_details" if detail else "operator_orders",
                "account_set": "",
                "return_source": (
                    "order_detail"
                    if detail_return_amount or detail_return_quantity
                    else (
                        "after_orders_order_level"
                        if order_level_return_amount or order_level_return_quantity
                        else "unavailable"
                    )
                ),
                "data_confidence": (
                    "current_cost_estimate" if cost_amount is not None else "partial"
                ),
            })

        if ret and len(details) > 1 and not order_has_detail_return:
            rem_amt = format_number(ret.get("return_amount"))
            rem_qty = format_number(ret.get("return_quantity"))
            if rem_amt or rem_qty:
                rows.append({
                    "order_id": order_id or text_value(order, "orderId"),
                    "order_date": text_value(
                        order, "payTime", "orderCreateTime", "createTime", "orderTime"
                    ),
                    "store_id": branch_id,
                    "store_name": (
                        text_value(order, "branchName") or text_value(branch, "branchName")
                    ),
                    "sku_id": "",
                    "sku_name": "",
                    "category": text_value(order, "categoryName", "catgoryName", "categoryId"),
                    "brand": text_value(order, "brandName", "brandId"),
                    "quantity": "",
                    "unit_price": "",
                    "cost_price": "",
                    "amount": "",
                    "cost_amount": "",
                    "gross_profit": "",
                    "delivery_cost": "",
                    "promotion_cost": "",
                    "origin_order_no": (
                        text_value(order, "supplierOrderNo", "sourceOrderNo")
                        or (order_id or text_value(order, "orderId"))
                    ),
                    "salesman_id": colonel_id,
                    "salesman_name": (
                        text_value(order, "colonelName") or text_value(colonel, "colonelName")
                    ),
                    "deliver_id": "",
                    "deliver_name": "",
                    "business_attr": text_value(order, "platform"),
                    "business_attr_name": "整单售后退货",
                    "area_id": area_id,
                    "area_name": (
                        text_value(order, "areaName")
                        or text_value(colonel, "areaName")
                        or text_value(area, "areaName")
                    ),
                    "store_group": "",
                    "store_grade": "",
                    "settle_method": text_value(order, "payWay", "payWayName"),
                    "bill_from": "zksr_b2b_after",
                    "dept_name": "",
                    "order_note": "",
                    "contact_name": "",
                    "contact_tel": "",
                    "submit_time": text_value(order, "createTime", "orderCreateTime"),
                    "approve_time": "",
                    "stock_time": "",
                    "sign_time": "",
                    "settle_time": "",
                    "complete_time": "",
                    "return_amount": rem_amt,
                    "return_quantity": rem_qty,
                    "sign_diff_amount": "",
                    "sign_diff_quantity": "",
                    "source_system": "zksr_b2b",
                    "source_table": "after_orders",
                    "account_set": "",
                    "return_source": "after_orders_order_level",
                    "data_confidence": "partial",
                })

    for after in orphan_returns:
        branch_id = text_value(after, "branchId", "branchNo")
        colonel_id = text_value(after, "colonelId")
        rows.append({
            "order_id": text_value(after, "sourceOrderNo", "afterNo", "afterId"),
            "order_date": text_value(after, "orderCreateTime", "afterCreateTime", "returnTime"),
            "store_id": branch_id,
            "store_name": text_value(after, "branchName"),
            "sku_id": "",
            "sku_name": "",
            "category": "",
            "brand": "",
            "quantity": "",
            "unit_price": "",
            "cost_price": "",
            "amount": "",
            "cost_amount": "",
            "gross_profit": "",
            "delivery_cost": "",
            "promotion_cost": "",
            "origin_order_no": text_value(after, "sourceOrderNo"),
            "salesman_id": colonel_id,
            "salesman_name": text_value(after, "colonelName"),
            "deliver_id": "",
            "deliver_name": "",
            "business_attr": text_value(after, "source"),
            "business_attr_name": "售后",
            "area_id": "",
            "area_name": "",
            "store_group": "",
            "store_grade": "",
            "settle_method": text_value(after, "payWay"),
            "bill_from": "zksr_b2b_after",
            "dept_name": "",
            "order_note": text_value(after, "reason"),
            "contact_name": "",
            "contact_tel": "",
            "submit_time": text_value(after, "afterCreateTime"),
            "approve_time": "",
            "stock_time": "",
            "sign_time": "",
            "settle_time": "",
            "complete_time": text_value(after, "returnTime"),
            "return_amount": text_value(after, "returnAmt"),
            "return_quantity": text_value(
                after, "returnQty", "returnQtyTotal", "returnSkuQtyTotal"
            ),
            "sign_diff_amount": "",
            "sign_diff_quantity": "",
            "source_system": "zksr_b2b",
            "source_table": "after_orders",
            "account_set": "",
            "return_source": "after_orders",
            "data_confidence": "partial",
        })

    return rows


def standard_inventory_rows(
    products: list[Row] | None, skus: list[Row] | None
) -> list[Row]:
    product_map = build_maps(products, "spuId", "spuNo")
    rows: list[Row] = []
    seen_skus: set[str] = set()
    seen_spus: set[str] = set()
    for sku in skus or []:
        spu_id = text_value(sku, "spuId")
        product = product_map.get(spu_id, {})
        sku_id = text_value(sku, "skuId", "barcode")
        if sku_id:
            seen_skus.add(sku_id)
        if spu_id:
            seen_spus.add(spu_id)
        spu_no = text_value(product, "spuNo")
        if spu_no:
            seen_spus.add(spu_no)
        qty = number_value(sku, "stock")
        sku_cost = number_value(sku, "costPrice")
        cost = sku_cost if sku_cost is not None else number_value(product, "costPrice")
        cost_text = text_value(sku, "costPrice")
        if cost_text == "":
            cost_text = text_value(product, "costPrice")
        rows.append({
            "sku_id": sku_id,
            "sku_name": text_value(sku, "skuName", "name") or text_value(product, "spuName"),
            "category": text_value(product, "categoryName", "catgoryName", "catgoryId"),
            "brand": text_value(product, "brandName", "brandId"),
            "quantity": text_value(sku, "stock"),
            "unit_cost": cost_text,
            "total_value": (
                format_number(qty * cost) if qty is not None and cost is not None else ""
            ),
            "expiry_date": "",
            "last_sale_date": "",
            "avg_daily_sales": "",
            "days_of_stock": "",
            "warehouse": "",
            "stock_basis": "zksr_product_stock",
            "stocktake_at": text_value(
                sku, "stocktake_at", "stocktakeAt", "stockDate", "snapshotDate"
            ),
            "unit_basis": "source_unit",
            "data_confidence": "partial",
        })

    for product in products or []:
        spu_id = text_value(product, "spuId", "spuNo")
        spu_no = text_value(product, "spuNo")
        if (spu_id and (spu_id in seen_spus or spu_id in seen_skus)) or (
            spu_no and spu_no in seen_spus
        ):
            continue
        qty = number_value(product, "stock")
        cost = number_value(product, "costPrice")
        rows.append({
            "sku_id": spu_id,
            "sku_name": text_value(product, "spuName"),
            "category": text_value(product, "categoryName", "catgoryName", "catgoryId"),
            "brand": text_value(product, "brandName", "brandId"),
            "quantity": text_value(product, "stock"),
            "unit_cost": text_value(product, "costPrice"),
            "total_value": (
                format_number(qty * cost) if qty is not None and cost is not None else ""
            ),
            "expiry_date": "",
            "last_sale_date": "",
            "avg_daily_sales": "",
            "days_of_stock": "",
            "warehouse": "",
            "stock_basis": "zksr_product_stock",
            "stocktake_at": text_value(
                product, "stocktake_at", "stocktakeAt", "stockDate", "snapshotDate"
            ),
            "unit_basis": "source_unit",
            "data_confidence": "partial",
        })
    return rows


def standard_store_rows(
    branches: list[Row] | None, colonels: list[Row] | None, areas: list[Row] | None
) -> list[Row]:
    colonel_map = build_maps(colonels, "colonelId")
    area_map = build_maps(areas, "areaId")
    rows: list[Row] = []
    seen: set[tuple[str, str]] = set()
    for branch in branches or []:
        store_id = text_value(branch, "branchId", "branchNo")
        store_name = text_value(branch, "branchName")
        key = (store_id, store_name)
        if key in seen:
            continue
        seen.add(key)
        colonel = colonel_map.get(text_value(branch, "colonelId"), {})
        area = area_map.get(text_value(branch, "areaId"), {})
        rows.append({
            "store_id": store_id,
            "store_name": store_name,
            "area": (
                text_value(branch, "areaName")
                or text_value(colonel, "areaName")
                or text_value(area, "areaName")
            ),
            "store_type": text_value(branch, "channelName", "channelId"),
            "tier": text_value(branch, "branchLevel", "level", "auditState", "status"),
            "salesperson": text_value(colonel, "colonelName"),
            "monthly_target": "",
        })
    return rows


def key_field_non_empty(rows_by_kind: dict[str, list[Row]]) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    columns_by_kind = {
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


def build_fact_support(
    raw: dict[str, Any], rows_by_kind: dict[str, list[Row]]
) -> dict[str, Any]:
    debt_summary = raw.get("debt_summary") or []
    debt_details = raw.get("debt_details") or []
    price_policies = raw.get("price_policies") or []
    sales_rows = rows_by_kind.get("sales", [])
    cost_rows = [
        row for row in sales_rows
        if text_value(row, "cost_amount") and text_value(row, "gross_profit")
    ]

    return {
        "b2b_debt_orders": {
            "status": "warning" if debt_summary and debt_details else "unsupported",
            "source_files": (
                ["debt_summary.csv", "debt_details.csv"] if debt_summary and debt_details else []
            ),
            "source_objects": [
                "/trade/order/getBranchDebtSummaryWithPagination",
                "/trade/order/getDebtDetailsByBranchId",
            ],
            "rows": {"branch_summary": len(debt_summary), "order_details": len(debt_details)},
            "boundary": "只代表中科 B2B 欠款订单，不等同完整财务 AR/AP、账龄、回款或核销。",
        },
        "b2b_price_policy": {
            "status": "warning" if price_policies else "unsupported",
            "source_files": ["price_policies.csv"] if price_policies else [],
            "source_objects": ["/product/price/list"],
            "rows": len(price_policies),
            "boundary": (
                "salePrice1..10/mid/large 为系统价格档位；"
                "未确认档位名称前不得直接称为保护价或审批价。"
            ),
        },
        "estimated_margin_current_cost": {
            "status": "warning" if cost_rows else "unsupported",
            "source_files": ["sales.csv", "skus.csv", "products.csv"],
            "rows": len(cost_rows),
            "boundary": (
                "按当前 SKU/SPU 成本价估算毛利，不等同会计毛利、批次成本、费用后利润或净利。"
            ),
        },
        "fee_rebate_policy": {
            "status": "unsupported",
            "source_files": [],
            "source_objects": [],
            "rows": 0,
            "boundary": "当前中科接口未提供厂家费用、返利、扣点、核销闭环事实。",
        },
    }


def build_contract_check(
    rows_by_kind: dict[str, list[Row]],
    dry_run: bool,
    fact_support: dict[str, Any] | None = None,
) -> dict[str, Any]:
    blocking_errors: list[str] = []
    warnings: list[str] = []
    fact_support = fact_support or {}
    standard_rows = {
        kind: len(rows_by_kind.get(kind, [])) for kind in ("sales", "inventory", "stores")
    }
    field_coverage = key_field_non_empty(rows_by_kind)

    for kind, count in standard_rows.items():
        if count <= 0:
            blocking_errors.append(f"{kind} 标准表为空")
        for field in KEY_FIELDS[kind]:
            filled = int(field_coverage.get(kind, {}).get(field) or 0)
            if filled <= 0:
                blocking_errors.append(f"{kind}.{field} 关键字段为空")
            elif filled < count:
                warnings.append(f"{kind}.{field} 覆盖不完整: {filled}/{count}")

    if dry_run:
        warnings.append("dry-run 只验证接口和字段，不写标准 CSV，不能作为客户正式经营分析依据")
    else:
        warnings.extend(_PAGINATION_WARNINGS)

    if blocking_errors:
        status = "blocked"
        scopes = BLOCKED_LLM_SCOPES
    elif warnings:
        status = "warn_limited"
        scopes = WARN_LLM_SCOPES
    else:
        status = "pass"
        scopes = list(PASS_LLM_SCOPES)

    if status != "blocked":
        scope_by_fact = {
            "b2b_debt_orders": "b2b_debt_order_analysis",
            "b2b_price_policy": "b2b_price_policy_analysis",
            "estimated_margin_current_cost": "estimated_current_cost_margin_analysis",
        }
        for fact, scope in scope_by_fact.items():
            if normalize_support_status((fact_support.get(fact) or {}).get("status")) == "warning":
                scopes.append(scope)
    fact_support = build_core_fact_support(
        field_coverage,
        standard_rows,
        contract_status=status,
        existing_fact_support=fact_support,
        source_system="zksr_b2b",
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
                "中科 B2B sales.csv 应按可识别的订单/商品事实输出；"
                "缺 SKU 时阻断商品、品类和利润类分析"
            ),
            "standard_rows.inventory": "inventory.csv 来自商品/SPU/SKU 库存字段",
            "standard_rows.stores": "stores.csv 来自门店、团长和区域字段",
            "b2b_debt_orders": (
                "欠款来自门店欠款汇总和门店欠款明细；"
                "使用 startDate/endDate，不复用订单 startTime/endTime"
            ),
            "b2b_price_policy": (
                "价目表来自 /product/price/list；价格档位含义需由客户或前端字典确认"
            ),
            "estimated_margin_current_cost": (
                "销售行毛利按当前 SKU/SPU 成本价估算；费用、返利、扣点仍不计入"
            ),
        },
        "llm_allowed_scopes": sorted(set(scopes)),
    }


def build_standard_rows(raw: dict[str, Any]) -> dict[str, list[Row]]:
    return {
        "sales": standard_sales_rows(
            raw.get("orders", []),
            raw.get("after_orders", []),
            raw.get("branches", []),
            raw.get("colonels", []),
            raw.get("areas", []),
            raw.get("spu", []),
            raw.get("sku", []),
            raw.get("price_policies", []),
        ),
        "inventory": standard_inventory_rows(raw.get("spu", []), raw.get("sku", [])),
        "stores": standard_store_rows(
            raw.get("branches", []), raw.get("colonels", []), raw.get("areas", [])
        ),
    }


def write_standard_tables(
    rows_by_kind: dict[str, list[Row]],
    dry_run: bool,
    fact_support: dict[str, Any] | None = None,
) -> dict[str, Any]:
    standard_rows = {kind: len(rows) for kind, rows in rows_by_kind.items()}
    missing = [kind for kind, count in standard_rows.items() if count == 0]
    contract_check = build_contract_check(rows_by_kind, dry_run, fact_support)
    summary: dict[str, Any] = {
        "time": datetime.now().isoformat(),
        "dry_run": dry_run,
        "status": "missing_business_data" if missing else ("dry_run" if dry_run else "success"),
        "data_source": "zksr_b2b",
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
        "standard_rows": standard_rows,
        "key_field_non_empty": key_field_non_empty(rows_by_kind),
        "missing_business_kinds": missing,
        "export_counts": {"sales": 0, "inventory": 0, "stores": 0},
    }
    os.makedirs(REPORTS_DIR, exist_ok=True)
    with open(os.path.join(REPORTS_DIR, "zksr_standard_summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    with open(
        os.path.join(REPORTS_DIR, "zksr_b2b_contract_check.json"), "w", encoding="utf-8"
    ) as f:
        json.dump(contract_check, f, ensure_ascii=False, indent=2)
    with open(os.path.join(DATA_DIR, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    if dry_run:
        log(
            f"DRY-RUN: 标准样本 sales={standard_rows['sales']}"
            f" inventory={standard_rows['inventory']} stores={standard_rows['stores']}"
        )
        return summary

    save_csv(rows_by_kind["sales"], "sales.csv", SALES_COLUMNS)
    save_csv(rows_by_kind["inventory"], "inventory.csv", INVENTORY_COLUMNS)
    save_csv(rows_by_kind["stores"], "stores.csv", STORES_COLUMNS)
    summary["export_counts"] = dict(standard_rows)
    with open(os.path.join(REPORTS_DIR, "zksr_standard_summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    with open(
        os.path.join(REPORTS_DIR, "zksr_b2b_contract_check.json"), "w", encoding="utf-8"
    ) as f:
        json.dump(contract_check, f, ensure_ascii=False, indent=2)
    with open(os.path.join(DATA_DIR, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    return summary


def fetch_orders(
    token: str, days: int, *, start_date: str | None = None, end_date: str | None = None
) -> list[Row]:
    log("\n📦 拉取订单明细...")
    end = (end_date or "").strip()[:10] or datetime.now().strftime("%Y-%m-%d")
    start = (
        (start_date or "").strip()[:10]
        or (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    )
    rows = fetch_pages(
        "/trade/order/getOperatorOrderPageListNew",
        token,
        method="POST",
        body={"startTime": start, "endTime": end, "dateType": 1},
    )
    save_csv(rows, "orders.csv", [
        "orderId", "orderNo", "supplierOrderId", "supplierOrderNo",
        "branchId", "branchName", "branchAddr", "areaId",
        "colonelId", "colonelName", "pcolonelId", "pcolonelName",
        "payState", "payWay", "payTime", "createTime", "receiveTime",
        "saleTotalAmt", "subOrderAmt", "payTotalAmt", "actualPayTotalAmt",
        "discountAmt", "couponDiscountAmt", "activityDiscountAmt", "afterReturnTotalAmt",
        "demandTotalNum", "deliveryState", "orderType", "platform", "source", "memo",
    ])
    order_items: list[Row] = []
    for order in rows:
        details = order.get("supplierOrderDtlRespVOList")
        if not isinstance(details, list):
            continue
        for detail in details:
            if not isinstance(detail, dict):
                continue
            item = dict(detail)
            item["orderNo"] = text_value(order, "orderNo")
            item["supplierOrderNo"] = text_value(order, "supplierOrderNo")
            item["supplierOrderId"] = text_value(order, "supplierOrderId")
            order_items.append(item)
    save_csv(order_items, "order_items.csv", [
        "orderNo", "supplierOrderNo", "supplierOrderId",
        "supplierOrderDtlId", "supplierOrderDtlNo",
        "skuId", "spuId", "spuNo", "spuName", "barcode", "skuUnit",
        "price", "originalPrice", "demandNum", "demandAmt", "totalNum", "totalAmt",
        "saleTotalAmt", "discountAmt", "couponDiscountAmt", "activityDiscountAmt",
        "afterReturnAmt", "afterReturnAmtAfter", "signQty", "shortageNum",
        "discrepancyAmt", "unitConvert",
    ])
    return rows


def fetch_after_orders(
    token: str, days: int, *, start_date: str | None = None, end_date: str | None = None
) -> list[Row]:
    log("\n🔄 拉取售后...")
    end = (end_date or "").strip()[:10] or datetime.now().strftime("%Y-%m-%d")
    start = (
        (start_date or "").strip()[:10]
        or (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    )
    rows = fetch_pages(
        "/trade/after/list",
        token,
        method="POST",
        body={"startDate": start, "endDate": end},
    )
    save_csv(rows, "after_orders.csv", [
        "afterId", "afterNo", "afterType", "afterPhase",
        "approveState", "returnState", "refundState", "handleState",
        "returnQty", "returnAmt", "returnQtyTotal", "returnSkuQtyTotal",
        "branchId", "branchNo", "branchName", "branchAddress",
        "colonelId", "colonelName",
        "reason", "afterCreateTime", "orderCreateTime", "returnTime",
        "sourceOrderNo", "supplierId", "supplierName", "supplierOrderNo",
        "branchPhone", "payWay", "source",
    ])
    return rows


def fetch_spu(token: str) -> list[Row]:
    log("\n🏷️ 拉取商品SPU...")
    rows = fetch_pages("/product/spu/list", token, page_size=500)
    save_csv(rows, "products.csv", [
        "spuId", "spuNo", "spuName", "supplierId", "catgoryId",
        "brandId", "costPrice", "stock", "isDelete", "status",
    ])
    return rows


def fetch_sku(token: str) -> list[Row]:
    log("\n📋 拉取商品SKU...")
    rows = fetch_pages("/product/sku/list", token, page_size=500)
    save_csv(rows, "skus.csv", [
        "skuId", "spuId", "barcode", "stock", "markPrice",
        "suggestPrice", "costPrice", "unit", "minOq", "jumpOq",
        "maxOq", "status", "isDelete",
    ])
    return rows


def fetch_price_policies(token: str) -> list[Row]:
    log("\n🏷️ 拉取 B2B 价目表...")
    rows = fetch_pages("/product/price/list", token, page_size=500)
    save_csv(rows, "price_policies.csv", [
        "skuPriceId", "sysCode", "areaId", "skuId", "supplierId", "supplierName",
        "catgoryName", "brandName", "costPrice", "midCostPrice", "largeCostPrice",
        "barcode", "unit", "properties", "markPrice", "midMarkPrice", "largeMarkPrice",
        "spuNo", "spuName", *PRICE_LEVEL_FIELDS,
    ])
    return rows


def fetch_debt_orders(
    token: str, days: int, *, start_date: str | None = None, end_date: str | None = None
) -> dict[str, list[Row]]:
    log("\n💳 拉取 B2B 欠款订单...")
    end = (end_date or "").strip()[:10] or datetime.now().strftime("%Y-%m-%d")
    start = (
        (start_date or "").strip()[:10]
        or (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    )
    base_body: dict[str, Any] = {"startDate": start, "endDate": end, "dateType": 1}
    summaries = fetch_pages(
        "/trade/order/getBranchDebtSummaryWithPagination",
        token,
        method="POST",
        body=base_body,
        page_size=200,
    )
    save_csv(summaries, "debt_summary.csv", [
        "branchId", "branchNo", "branchName",
        "colonelName", "areaName", "provinceName", "cityName",
        "districtName", "streetName", "debtOrderCount", "totalDebtAmount",
    ])

    details: list[Row] = []
    for row in summaries:
        branch_id = text_value(row, "branchId")
        if not branch_id:
            continue
        body = dict(base_body)
        body["branchId"] = branch_id
        branch_details = fetch_pages(
            "/trade/order/getDebtDetailsByBranchId",
            token,
            method="POST",
            body=body,
            page_size=200,
        )
        for detail in branch_details:
            if not isinstance(detail, dict):
                continue
            item = dict(detail)
            item["debtBranchName"] = text_value(row, "branchName")
            item["debtTotalAmountByBranch"] = text_value(row, "totalDebtAmount")
            item["debtOrderCountByBranch"] = text_value(row, "debtOrderCount")
            details.append(item)

    save_csv(details, "debt_details.csv", [
        "orderNo", "createTime", "branchId", "branchName", "debtBranchName",
        "supplierId", "supplierName", "supplierOrderNo", "sourceOrderNo", "orderType",
        "saleTotalAmt", "discountAmt", "payTotalAmt", "deliveryState", "payWay",
        "payState", "colonelId", "colonelName", "pcolonelId", "pcolonelName",
        "branchAddr", "debtTotalAmountByBranch", "debtOrderCountByBranch",
    ])
    return {"summary": summaries, "details": details}


def fetch_branches(token: str) -> list[Row]:
    log("\n🏪 拉取门店...")
    rows = fetch_pages("/member/branch/getBranchDropdownPage", token, page_size=500)
    save_csv(rows, "branches.csv", [
        "branchId", "branchNo", "branchName", "areaId", "colonelId",
        "channelId",
        "status", "auditState", "lastLoginTime", "longitude", "latitude",
    ])
    return rows


def fetch_colonels(token: str) -> list[Row]:
    log("\n👥 拉取业务员...")
    rows = fetch_pages("/member/colonel/list?isPage=1", token)
    save_csv(rows, "colonels.csv", [
        "colonelId", "colonelName", "areaId", "areaName",
        "status", "percentageRate", "deptId", "entryDate",
        "colonelLevel", "pcolonelId",
    ])
    return rows


def fetch_suppliers(token: str) -> list[Row]:
    log("\n🏢 拉取供应商...")
    rows = fetch_pages("/system/supplier/getSupplierDropdown", token, page_size=500)
    save_csv(rows, "suppliers.csv", [
        "supplierId", "supplierCode", "supplierName",
        "status", "dcId",
    ])
    return rows


def fetch_areas(token: str) -> list[Row]:
    log("\n🗺️ 拉取区域...")
    result = api_request("/system/area/getAreaList", token)
    rows: Any = (result or {}).get("data") if is_ok(result) else None
    if not isinstance(rows, list):
        log("  ⚠️ 区域接口未返回 list，跳过")
        rows = []
    save_csv(rows, "areas.csv", [
        "areaId", "pid", "areaName", "level", "sortNum",
        "status", "dcId", "localFlag",
    ])
    return list(rows)


def fetch_homepage_summary(token: str) -> dict[str, Any]:
    log("\n📊 拉取经营汇总（首页+TOP10）...")
    today = datetime.now().strftime("%Y-%m-%d")
    qs = f"?startDate={today}&endDate={today}"

    endpoints = {
        "sales_summary":   f"/report/homePageController/getCurrentSalesData{qs}",
        "order_sales":     f"/report/homePageController/getHomePagesOrderSalesData{qs}",
        "branch_change":   f"/report/homePageController/getHomePagesBranchChangeData{qs}",
        "sku_data":        f"/report/homePageController/getHomePagesSkuData{qs}",
        "after_data":      f"/report/homePageController/getHomePagesOrderAfterData{qs}",
        "item_top10":      f"/report/homePageController/getHomePagesItemSalesTop10Data{qs}",
        "branch_top10":    f"/report/homePageController/getHomePagesBranchSalesTop10Data{qs}",
        "colonel_top10":   f"/report/homePageController/getHomePagesColonelSalesTop10Data{qs}",
        "supplier_top10":  f"/report/homePageController/getHomePagesSupplierSalesTop10Data{qs}",
    }

    summary = {"_meta": {"refreshed_at": datetime.now().isoformat(), "report_date": today}}
    for key, path in endpoints.items():
        result = api_request(path, token)
        if is_ok(result):
            summary[key] = result.get("data")
            log(f"  ✓ {key}")
        else:
            log(f"  ⚠️ {key}: 获取失败")

    with open(os.path.join(DATA_DIR, "homepage_summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    log("  ✓ homepage_summary.json 已保存")
    return summary


def main() -> None:
    global CONFIG_PATH, _BASE_URL, DATA_DIR, REPORTS_DIR, LOG_FILE, TOKEN_FILE, LAST_REFRESH_FILE
    _PAGINATION_WARNINGS.clear()

    parser = argparse.ArgumentParser(description="中科B2B ERP 数据刷新")
    parser.add_argument("--config", default=CONFIG_PATH, help="配置文件路径")
    parser.add_argument("--out-dir", default=None, help="产物输出目录（默认读 DEALER_DATA_DIR）")
    parser.add_argument("--start-date", default="", help="抓取开始日期（YYYY-MM-DD）")
    parser.add_argument("--end-date", default="", help="抓取结束日期（YYYY-MM-DD）")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="拉取业务数据并生成摘要,不写标准 sales/inventory/stores.csv",
    )
    args = parser.parse_args()
    CONFIG_PATH = os.path.expanduser(args.config)
    if args.out_dir:
        DATA_DIR = os.path.expanduser(args.out_dir)
        REPORTS_DIR = os.path.join(DATA_DIR, "reports")
        LOG_FILE = os.path.join(DATA_DIR, "refresh.log")
        TOKEN_FILE = os.path.join(DATA_DIR, ".token")
        LAST_REFRESH_FILE = os.path.join(DATA_DIR, ".last_refresh")

    print("=" * 50)
    print("🚀 中科B2B ERP 数据刷新")
    print(f"⏰ {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 50)

    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(REPORTS_DIR, exist_ok=True)

    config = load_config()
    if config.get("data_source") != "zksr_b2b":
        log(f"❌ 数据源不是中科B2B (当前: {config.get('data_source')})")
        sys.exit(1)

    b2b = config.get("zksr_b2b") or {}
    username, password = b2b.get("username"), b2b.get("password")
    _BASE_URL = b2b.get("base_url") or DEFAULT_BASE_URL
    validate_http_url(_BASE_URL, allowed_hosts=("zksr.cn",), allow_http=False)

    if not username or not password:
        log("❌ 配置缺少 zksr_b2b.username / zksr_b2b.password")
        sys.exit(1)

    log("\n🔑 登录中科B2B...")
    token = login(username, password, _BASE_URL)
    if not token:
        sys.exit(2)
    log("  ✓ 登录成功（Token 12 小时有效）")

    days = int(config.get("fetch_days", 30))
    start_date = (args.start_date or "").strip()[:10] or None
    end_date = (args.end_date or "").strip()[:10] or None
    failures: list[str] = []
    raw_results: dict[str, Any] = {}
    tasks: list[tuple[str, Callable[[], Any]]] = [
        ("homepage_summary", lambda: fetch_homepage_summary(token)),
        ("orders", lambda: fetch_orders(token, days, start_date=start_date, end_date=end_date)),
        (
            "after_orders",
            lambda: fetch_after_orders(token, days, start_date=start_date, end_date=end_date),
        ),
        ("spu", lambda: fetch_spu(token)),
        ("sku", lambda: fetch_sku(token)),
        ("price_policies", lambda: fetch_price_policies(token)),
        (
            "debt_orders",
            lambda: fetch_debt_orders(token, days, start_date=start_date, end_date=end_date),
        ),
        ("branches", lambda: fetch_branches(token)),
        ("colonels", lambda: fetch_colonels(token)),
        ("suppliers", lambda: fetch_suppliers(token)),
        ("areas", lambda: fetch_areas(token)),
    ]
    for name, fn in tasks:
        try:
            raw_results[name] = fn()
        except Exception:
            failures.append(name)
            raw_results[name] = []
            log(f"  ❌ {name} 异常:\n{traceback.format_exc()}", also_print=False)

    raw_debt = raw_results.get("debt_orders")
    debt_orders: dict[str, Any] = raw_debt if isinstance(raw_debt, dict) else {}
    raw_results["debt_summary"] = debt_orders.get("summary") or []
    raw_results["debt_details"] = debt_orders.get("details") or []
    rows_by_kind = build_standard_rows(raw_results)
    fact_support = build_fact_support(raw_results, rows_by_kind)
    standard_summary = write_standard_tables(rows_by_kind, args.dry_run, fact_support)

    with open(LAST_REFRESH_FILE, "w", encoding="utf-8") as f:
        json.dump({
            "time": datetime.now().isoformat(),
            "status": (
                "success"
                if not failures and not standard_summary["missing_business_kinds"]
                else "partial"
            ),
            "data_source": "zksr_b2b",
            "failures": failures,
            "fetch_days": days,
            "dry_run": args.dry_run,
            "standard_rows": standard_summary["standard_rows"],
            "missing_business_kinds": standard_summary["missing_business_kinds"],
        }, f, ensure_ascii=False, indent=2)

    print("\n" + "=" * 50)
    if failures:
        print(f"⚠️ 数据刷新未完全成功（{len(failures)} 个模块失败：{','.join(failures)}）")
    else:
        print("✅ 数据刷新完成！")
    print(f"📁 数据目录: {DATA_DIR}")
    print(f"📜 日志: {LOG_FILE}")
    print("=" * 50)
    core_failed = [
        name for name in failures if name in ("orders", "order_details", "spu", "sku", "branches")
    ]
    if core_failed or (failures and not any(standard_summary["standard_rows"].values())):
        sys.exit(2)


if __name__ == "__main__":
    main()
