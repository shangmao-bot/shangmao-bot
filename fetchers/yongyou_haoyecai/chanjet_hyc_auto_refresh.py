#!/usr/bin/env python3
"""畅捷通好业财只读自动抓取脚本。

当前版本定位:
1) 用 cookie 会话拉取已配置只读 API,落地 raw json
2) 可选把指定接口导出为 sales/inventory/stores.csv
3) 默认先支持会话验证 + 原始数据留存,避免盲写业务映射
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys as _smb_sys
from datetime import datetime
from pathlib import Path
from pathlib import Path as _smb_Path
from typing import Any
from urllib import request

_smb_shared = _smb_Path(__file__).resolve().parent.parent / '_shared'
if _smb_shared.is_dir() and str(_smb_shared) not in _smb_sys.path:
    _smb_sys.path.insert(0, str(_smb_shared))

from fetch_kit import urlopen_with_retry  # noqa: E402
from metric_contract import build_core_fact_support, build_metric_support  # noqa: E402
from readonly_guard import assert_readonly_request  # noqa: E402

DATA_DIR = Path(os.environ.get("DEALER_DATA_DIR", "~/.dealer-data")).expanduser()
RAW_DIR = DATA_DIR / "raw"
REPORTS_DIR = DATA_DIR / "reports"
CONFIG_FILE = DATA_DIR / "config.json"
LAST_REFRESH_FILE = DATA_DIR / ".last_refresh"
LOG_FILE = REPORTS_DIR / "chanjet_hyc_refresh.log"

SALES_COLUMNS = [
    "order_id", "order_date", "store_id", "store_name",
    "sku_id", "sku_name", "category", "brand",
    "quantity", "unit_price", "cost_price",
    "amount", "cost_amount", "gross_profit",
    "delivery_cost", "promotion_cost",
    "origin_order_no", "salesman_id", "salesman_name",
    "deliver_id", "deliver_name", "business_attr", "business_attr_name",
    "area_id", "area_name", "store_group", "store_grade",
    "settle_method", "bill_from", "dept_name", "order_note",
    "contact_name", "contact_tel",
    "submit_time", "approve_time", "stock_time", "sign_time",
    "settle_time", "complete_time",
    "return_amount", "return_quantity",
    "sign_diff_amount", "sign_diff_quantity",
]
INVENTORY_COLUMNS = [
    "sku_id", "sku_name", "category", "brand",
    "quantity", "unit_cost", "total_value",
    "expiry_date", "last_sale_date", "avg_daily_sales",
    "days_of_stock", "warehouse",
]
STORES_COLUMNS = [
    "store_id", "store_name", "area", "store_type",
    "tier", "salesperson", "monthly_target",
]
KEY_FIELDS: dict[str, list[str]] = {
    "sales": [
        "order_id", "order_date", "store_id", "store_name",
        "sku_id", "sku_name", "quantity", "amount",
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
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    if cfg.get("data_source") != "chanjet_hyc":
        raise RuntimeError(f"data_source 必须是 chanjet_hyc, 当前是: {cfg.get('data_source')}")
    node = cfg.get("chanjet_hyc") or {}
    if not node.get("app_home"):
        raise RuntimeError("配置缺少 chanjet_hyc.app_home")
    return dict(cfg)


def make_cookie_header(cookie_map: dict[str, Any]) -> str:
    parts = []
    for k, v in (cookie_map or {}).items():
        if not k:
            continue
        s = str(v) if v is not None else ""
        if s == "":
            continue
        parts.append(f"{k}={s}")
    return "; ".join(parts)


def http_json(
    url: str, method: str, headers: dict[str, str], body: str = "", timeout: float = 45
) -> tuple[int, Any]:
    assert_readonly_request(url, method, allowed_hosts=("chanjet.com",), allow_http=False)
    data = body.encode("utf-8") if body else None
    req_headers = dict(headers)
    if data:
        req_headers.setdefault("Content-Type", "application/json; charset=utf-8")
    req = request.Request(url=url, method=method.upper(), headers=req_headers, data=data)
    code, _resp_headers, raw = urlopen_with_retry(
        req, timeout=timeout, raise_for_http_error=False
    )
    text = raw.decode("utf-8", errors="ignore")
    try:
        payload = json.loads(text)
    except Exception:
        payload = {"_raw_text": text}
    return code, payload


def get_by_path(data: Any, path: str) -> Any:
    if not path:
        return data
    cur = data
    for seg in path.split('.'):
        if seg == "":
            continue
        m = re.match(r"^([^[\]]+)(?:\[(\d+)\])?$", seg)
        if not m:
            return None
        key = m.group(1)
        idx = m.group(2)
        if not isinstance(cur, dict) or key not in cur:
            return None
        cur = cur[key]
        if idx is not None:
            if not isinstance(cur, list):
                return None
            i = int(idx)
            if i < 0 or i >= len(cur):
                return None
            cur = cur[i]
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


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


def write_csv(path: Path, columns: list[str], rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def first_value(flat: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = flat.get(key)
        if value not in (None, ""):
            return str(value)
    return ""


def infer_kind_from_payload(item: dict[str, Any], payload: Any) -> str:
    if item.get("kind") and item.get("kind") != "unknown":
        return str(item["kind"])
    extract = item.get("extract") or {}
    rows = pick_rows_for_export(payload, str(extract.get("record_path") or ""))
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


def pick_rows_for_export(raw_payload: Any, record_path: str) -> list[Any]:
    node = get_by_path(raw_payload, record_path) if record_path else raw_payload
    if isinstance(node, list):
        return node
    if isinstance(node, dict):
        for k in ("list", "rows", "records", "items", "data"):
            val = node.get(k)
            if isinstance(val, list):
                return list(val)
    return []


def to_sales_rows(rows: list[Any]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        flat = flatten_record(r)
        out.append({
            "order_id": first_value(
                flat, "id", "orderId", "billNo", "billCode", "voucherCode", "code"
            ),
            "order_date": first_value(
                flat, "date", "orderDate", "billDate", "voucherDate", "createTime"
            ),
            "store_id": first_value(
                flat, "storeId", "customerId", "partnerId", "customerCode"
            ),
            "store_name": first_value(
                flat, "storeName", "customerName", "partnerName", "customer.name"
            ),
            "sku_id": first_value(
                flat, "skuId", "productId", "inventoryId", "goodsId", "productCode"
            ),
            "sku_name": first_value(flat, "skuName", "productName", "inventoryName", "goodsName"),
            "category": first_value(flat, "category", "categoryName", "productCategoryName"),
            "brand": first_value(flat, "brand", "brandName"),
            "quantity": first_value(flat, "quantity", "qty", "num", "baseQuantity"),
            "unit_price": first_value(flat, "unitPrice", "price", "taxPrice"),
            "cost_price": first_value(flat, "costPrice", "unitCost"),
            "amount": first_value(flat, "amount", "totalAmount", "taxAmount", "saleAmount"),
            "cost_amount": first_value(flat, "costAmount", "totalCost"),
            "gross_profit": first_value(flat, "grossProfit", "profit", "profitAmount"),
            "delivery_cost": "",
            "promotion_cost": "",
            "origin_order_no": first_value(flat, "sourceBillNo", "originOrderNo"),
            "salesman_id": first_value(flat, "salesmanId", "employeeId"),
            "salesman_name": first_value(flat, "salesmanName", "employeeName", "operatorName"),
            "deliver_id": "",
            "deliver_name": "",
            "business_attr": "",
            "business_attr_name": "",
            "area_id": "",
            "area_name": "",
            "store_group": "",
            "store_grade": "",
            "settle_method": "",
            "bill_from": "chanjet_hyc",
            "dept_name": "",
            "order_note": "",
            "contact_name": "",
            "contact_tel": "",
            "submit_time": first_value(flat, "submitTime", "createTime"),
            "approve_time": first_value(flat, "approveTime", "auditTime"),
            "stock_time": "",
            "sign_time": "",
            "settle_time": "",
            "complete_time": "",
            "return_amount": first_value(flat, "returnAmount", "refundAmount"),
            "return_quantity": first_value(flat, "returnQuantity", "refundQuantity"),
            "sign_diff_amount": first_value(flat, "signDiffAmount", "signDifferenceAmount"),
            "sign_diff_quantity": first_value(flat, "signDiffQuantity", "signDifferenceQuantity"),
        })
    return out


def to_inventory_rows(rows: list[Any]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        flat = flatten_record(r)
        out.append({
            "sku_id": first_value(
                flat, "skuId", "productId", "inventoryId", "goodsId", "code", "id"
            ),
            "sku_name": first_value(
                flat, "skuName", "productName", "inventoryName", "goodsName", "name"
            ),
            "category": first_value(flat, "category", "categoryName", "productCategoryName"),
            "brand": first_value(flat, "brand", "brandName"),
            "quantity": first_value(flat, "quantity", "stockQty", "availableQty", "onHandQty"),
            "unit_cost": first_value(flat, "unitCost", "costPrice"),
            "total_value": first_value(flat, "totalValue", "amount", "stockAmount"),
            "expiry_date": first_value(flat, "expiryDate", "expireDate"),
            "last_sale_date": first_value(flat, "lastSaleDate", "latestSaleDate"),
            "avg_daily_sales": "",
            "days_of_stock": "",
            "warehouse": first_value(flat, "warehouse", "warehouseName", "stockName"),
        })
    return out


def to_store_rows(rows: list[Any]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for r in rows:
        if not isinstance(r, dict):
            continue
        flat = flatten_record(r)
        sid = first_value(flat, "storeId", "customerId", "partnerId", "customerCode", "code", "id")
        sname = first_value(flat, "storeName", "customerName", "partnerName", "name")
        key = (sid, sname)
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "store_id": sid,
            "store_name": sname,
            "area": first_value(flat, "area", "areaName", "regionName"),
            "store_type": first_value(flat, "storeType", "type", "customerType", "channelName"),
            "tier": first_value(flat, "tier", "level", "gradeName"),
            "salesperson": first_value(flat, "salesmanName", "ownerName", "employeeName"),
            "monthly_target": "",
        })
    return out


def resolve_endpoint(
    candidates: list[dict[str, Any]], endpoint_name_or_url: str
) -> dict[str, Any] | None:
    if not endpoint_name_or_url:
        return None
    if endpoint_name_or_url.startswith("http://") or endpoint_name_or_url.startswith("https://"):
        return {"name": endpoint_name_or_url, "url": endpoint_name_or_url, "method": "GET"}
    for c in candidates:
        if c.get("name") == endpoint_name_or_url:
            return c
    return None


def collect_business_rows(
    node: dict[str, Any], candidates: list[dict[str, Any]], pulled: dict[str, dict[str, Any]]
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
            grouped[kind].extend(
                pick_rows_for_export(pulled[source_name]["payload"], record_path)
            )

    return grouped


def normalize_standard_rows(grouped: dict[str, list[Any]]) -> dict[str, list[dict[str, str]]]:
    return {
        "sales": dedupe_rows(to_sales_rows(grouped.get("sales", []))),
        "inventory": dedupe_rows(to_inventory_rows(grouped.get("inventory", []))),
        "stores": dedupe_rows(to_store_rows(grouped.get("stores", []))),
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
        source_system="chanjet_hyc",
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
                "好业财 sales.csv 来自配置 exports.sales 指向的候选接口；"
                "未配置或记录为空时不得输出经营结论"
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


def write_standard_csvs(
    rows_by_kind: dict[str, list[dict[str, Any]]], dry_run: bool
) -> dict[str, int]:
    counts: dict[str, int] = {"sales": 0, "inventory": 0, "stores": 0}
    if dry_run:
        return counts
    write_csv(DATA_DIR / "sales.csv", SALES_COLUMNS, rows_by_kind.get("sales", []))
    write_csv(DATA_DIR / "inventory.csv", INVENTORY_COLUMNS, rows_by_kind.get("inventory", []))
    write_csv(DATA_DIR / "stores.csv", STORES_COLUMNS, rows_by_kind.get("stores", []))
    return {
        "sales": len(rows_by_kind.get("sales", [])),
        "inventory": len(rows_by_kind.get("inventory", [])),
        "stores": len(rows_by_kind.get("stores", [])),
    }


def main() -> int:
    global DATA_DIR, RAW_DIR, REPORTS_DIR, CONFIG_FILE, LAST_REFRESH_FILE, LOG_FILE
    parser = argparse.ArgumentParser(description="畅捷通好业财自动刷新")
    parser.add_argument("--config", default=str(CONFIG_FILE))
    parser.add_argument("--out-dir", default="", help="输出目录（默认读 DEALER_DATA_DIR）")
    parser.add_argument("--dry-run", action="store_true", help="只拉取 API 并写 raw,不写 CSV")
    args = parser.parse_args()

    if args.out_dir:
        DATA_DIR = Path(args.out_dir).expanduser()
        RAW_DIR = DATA_DIR / "raw"
        REPORTS_DIR = DATA_DIR / "reports"
        CONFIG_FILE = DATA_DIR / "config.json"
        LAST_REFRESH_FILE = DATA_DIR / ".last_refresh"
        LOG_FILE = REPORTS_DIR / "chanjet_hyc_refresh.log"

    ensure_dirs()
    cfg = load_config(Path(args.config))
    node = cfg["chanjet_hyc"]

    cookies = ((node.get("session") or {}).get("cookies") or {})
    cookie_header = make_cookie_header(cookies)
    if not cookie_header:
        raise RuntimeError(
            "配置里没有 session.cookies，请先在本机执行 smb fetch login yongyou-haoyecai 捕获登录态"
        )

    headers: dict[str, str] = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Referer": node.get("referer") or node.get("app_home") or "https://hyc.chanjet.com/",
        "Cookie": cookie_header,
    }

    candidates = (node.get("api_discovery") or {}).get("candidates") or []
    enabled_candidates: list[dict[str, Any]] = [
        x for x in candidates if x.get("enabled", True)
    ]
    if not enabled_candidates:
        raise RuntimeError("api_discovery.candidates 为空")

    log("=" * 50)
    log("畅捷通好业财会话抓取开始")

    pulled: dict[str, dict[str, Any]] = {}
    status_by_kind: dict[str, int] = {
        "sales": 0, "inventory": 0, "stores": 0, "products": 0, "staff": 0, "unknown": 0,
    }
    for item in enabled_candidates:
        name = item.get("name") or f"api_{len(pulled)+1}"
        url = item.get("url")
        method = item.get("method", "GET")
        if not url:
            continue
        code, payload = http_json(
            url=url, method=method, headers=headers, body=item.get("body", "")
        )
        kind = infer_kind_from_payload(item, payload)
        if code == 200:
            status_by_kind[kind] = status_by_kind.get(kind, 0) + 1
        pulled[name] = {
            "status": code,
            "url": url,
            "kind": kind,
            "payload": payload,
            "extract": item.get("extract") or {},
        }
        write_json(RAW_DIR / f"chanjet_{name}.json", pulled[name])
        log(f"  {name}: HTTP {code}")

    ok_200 = [k for k, v in pulled.items() if v.get("status") == 200]
    if not ok_200:
        log("! 没有任何 200 响应，请重新抓取会话配置")
        return 1

    grouped = collect_business_rows(node, enabled_candidates, pulled)
    business_rows = {kind: len(rows) for kind, rows in grouped.items()}
    standard_rows = normalize_standard_rows(grouped)
    standard_row_counts = {kind: len(rows) for kind, rows in standard_rows.items()}
    missing = [k for k in ("sales", "inventory", "stores") if business_rows.get(k, 0) == 0]
    export_counts = write_standard_csvs(standard_rows, args.dry_run or bool(missing))
    contract_check = build_contract_check(standard_rows, business_rows, args.dry_run)
    summary: dict[str, Any] = {
        "time": datetime.now().isoformat(),
        "status": (
            "missing_business_data" if missing else ("dry_run" if args.dry_run else "success")
        ),
        "data_source": "chanjet_hyc",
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
        "ok_endpoints": ok_200,
        "total_candidates": len(enabled_candidates),
        "business_endpoint_success": status_by_kind,
        "business_rows": business_rows,
        "standard_rows": standard_row_counts,
        "key_field_non_empty": contract_check["field_coverage"],
        "export_counts": export_counts,
        "missing_business_kinds": missing,
    }
    write_json(REPORTS_DIR / "chanjet_hyc_api_summary.json", summary)
    write_json(REPORTS_DIR / "chanjet_hyc_contract_check.json", contract_check)

    if args.dry_run:
        log(f"DRY-RUN: 成功接口 {len(ok_200)}/{len(pulled)}")
        log(
            f"DRY-RUN: 业务样本 sales={business_rows['sales']} "
            f"inventory={business_rows['inventory']} stores={business_rows['stores']}"
        )
        if missing:
            log(
                f"! 还缺业务数据: {', '.join(missing)}；"
                "请在本机重新执行 smb fetch login yongyou-haoyecai 并进入对应菜单"
            )
        LAST_REFRESH_FILE.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return 0

    LAST_REFRESH_FILE.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if missing:
        log(
            f"! 缺少业务数据: {', '.join(missing)}；未写标准 CSV，"
            "请在本机重新执行 smb fetch login yongyou-haoyecai 并进入对应菜单"
        )
        return 1
    log(f"✓ raw 接口成功: {len(ok_200)}")
    log(f"✓ sales.csv: {export_counts['sales']} 行")
    log(f"✓ inventory.csv: {export_counts['inventory']} 行")
    log(f"✓ stores.csv: {export_counts['stores']} 行")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:
        log(f"✗ 异常: {exc}")
        raise
