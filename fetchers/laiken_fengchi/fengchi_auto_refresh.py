#!/usr/bin/env python3
"""来肯蜂翅只读自动抓取脚本。"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys as _smb_sys
from datetime import datetime
from pathlib import Path
from pathlib import Path as _smb_Path
from typing import Any
from urllib.parse import urlencode, urljoin
from urllib.request import Request

_smb_shared = _smb_Path(__file__).resolve().parent.parent / '_shared'
if _smb_shared.is_dir() and str(_smb_shared) not in _smb_sys.path:
    _smb_sys.path.insert(0, str(_smb_shared))

from fetch_kit import urlopen_with_retry  # noqa: E402
from metric_contract import build_core_fact_support, build_metric_support  # noqa: E402
from readonly_guard import assert_readonly_request  # noqa: E402

DATA_DIR = Path(os.environ.get("DEALER_DATA_DIR", "~/.dealer-data")).expanduser()
CONFIG_FILE = DATA_DIR / "config.json"
RAW_DIR = DATA_DIR / "raw"
REPORTS_DIR = DATA_DIR / "reports"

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
]
STORES_COLUMNS = [
    "store_id", "store_name", "area", "store_type", "tier", "salesperson", "monthly_target",
]
KEY_FIELDS = {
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


def load_config() -> tuple[dict[str, Any], dict[str, Any]]:
    if not CONFIG_FILE.exists():
        raise RuntimeError(f"配置不存在: {CONFIG_FILE}")
    cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    if cfg.get("data_source") != "fengchi":
        raise RuntimeError(f"data_source 必须是 fengchi, 当前是: {cfg.get('data_source')}")
    node = cfg.get("fengchi") or {}
    if not node.get("api_base"):
        raise RuntimeError("配置缺少 fengchi.api_base")
    has_tok = bool(node.get("tok") or (node.get("key_cookies") or {}).get("tok"))
    has_sign = bool(node.get("sign") or (node.get("key_cookies") or {}).get("s"))
    if not has_tok or not has_sign:
        raise RuntimeError("配置缺少 fengchi.tok/sign,请让老板重新抓 fengchi_config.json")
    return cfg, node


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def cookie_header(node: dict[str, Any]) -> str:
    pairs = []
    seen = set()
    for item in node.get("all_cookies") or []:
        name = item.get("name")
        value = item.get("value")
        if name and value and name not in seen:
            pairs.append(f"{name}={value}")
            seen.add(name)
    for name, value in (node.get("key_cookies") or {}).items():
        if name and value and name not in seen:
            pairs.append(f"{name}={value}")
            seen.add(name)
    return "; ".join(pairs)


def redact_url(url: str) -> str:
    for key in ("tok=", "s=", "sign=", "password="):
        if key in url:
            left, right = url.split(key, 1)
            tail = right.split("&", 1)
            url = left + key + "***" + (("&" + tail[1]) if len(tail) > 1 else "")
    return url


def request_sample(
    sample: dict[str, Any], node: dict[str, Any], timeout: int
) -> dict[str, Any]:
    url: Any = sample.get("url") or node.get("api_base")
    method = (sample.get("method") or "GET").upper()
    assert_readonly_request(url, method, allowed_hosts=("fengchi360.com",), allow_http=False)
    headers = {
        k: v for k, v in (sample.get("headers") or {}).items()
        if k.lower() not in {"host", "content-length", "cookie"}
    }
    headers.setdefault("User-Agent", "Mozilla/5.0")
    headers.setdefault("Referer", node.get("host") or "https://stable.fengchi360.com")
    cookies = cookie_header(node)
    if cookies:
        headers["Cookie"] = cookies
    data = sample.get("post_data")
    body = data.encode("utf-8") if data and method in {"POST", "PUT", "PATCH"} else None
    req = Request(url, data=body, method=method, headers=headers)
    status, resp_headers, raw = urlopen_with_retry(
        req, timeout=timeout, max_read_bytes=5_000_000, raise_for_http_error=True
    )
    text = raw.decode("utf-8", errors="replace")
    return {"status": status, "headers": resp_headers, "body": text}


def fallback_sample(node: dict[str, Any]) -> dict[str, Any] | None:
    example = node.get("api_call_example") or {}
    params = dict(example.get("query_params") or {})
    if any("{" in str(v) or "}" in str(v) for v in params.values()):
        return None
    url: Any = example.get("url") or node.get("api_base")
    if node.get("tok"):
        params["tok"] = node.get("tok")
    if node.get("sign"):
        params["s"] = node.get("sign")
    params = {k: v for k, v in params.items() if v and "{" not in str(v)}
    if params:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}{urlencode(params)}"
    method = (example.get("method") or "POST").upper()
    return {"url": url, "method": method, "headers": {}, "post_data": ""}


def dzurl_sample(node: dict[str, Any]) -> dict[str, Any] | None:
    url = node.get("dzurl_absolute")
    if not url and node.get("dzurl"):
        url = urljoin(node.get("host") or "https://stable.fengchi360.com", node["dzurl"])
    if not url:
        return None
    return {"url": url, "method": "GET", "headers": {}, "post_data": ""}


def parse_json_body(text: str) -> Any:
    try:
        return json.loads(text)
    except Exception:
        return None


def collect_records(value: Any) -> list[Any]:
    if isinstance(value, list):
        if all(isinstance(x, dict) for x in value):
            return value
        return []
    if not isinstance(value, dict):
        return []
    for key in ("data", "rows", "list", "items", "result", "records"):
        rows = collect_records(value.get(key))
        if rows:
            return rows
    for child in value.values():
        rows = collect_records(child)
        if rows:
            return rows
    return []


def flatten(row: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in row.items():
        name = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(value, dict):
            out.update(flatten(value, name))
        elif isinstance(value, list):
            out[name] = json.dumps(value, ensure_ascii=False)
        else:
            out[name] = value
    return out


def first_value(flat: dict[str, Any], *keys: str) -> Any:
    lowered = {str(k).lower(): v for k, v in flat.items()}
    for key in keys:
        if key in flat and flat[key] not in (None, ""):
            return flat[key]
        value = lowered.get(str(key).lower())
        if value not in (None, ""):
            return value
    return ""


def infer_business_type(sample: dict[str, Any], rows: list[Any]) -> tuple[str, str]:
    explicit = sample.get("business_type") or sample.get("kind")
    if explicit in {"sales", "inventory", "stores", "products", "staff"}:
        return explicit, "explicit"
    sample_keys = []
    if rows and isinstance(rows[0], dict):
        sample_keys = list(flatten(rows[0]).keys())[:80]
    hay = " ".join([
        sample.get("url", ""),
        sample.get("post_data", ""),
        sample.get("pagename", ""),
    ] + [str(k) for k in sample_keys]).lower()
    scores = {
        "sales": sum(
            x in hay
            for x in (
                "sale", "sales", "order", "bill", "amount", "money",
                "销售", "订单", "单据", "销货", "毛利", "金额",
            )
        ),
        "inventory": sum(
            x in hay
            for x in ("stock", "warehouse", "inventory", "qty", "库存", "仓库", "结存", "可用")
        ),
        "stores": sum(
            x in hay
            for x in (
                "customer", "client", "store", "member", "shop", "客户", "门店", "终端",
                "会员", "往来",
            )
        ),
        "products": sum(
            x in hay
            for x in ("product", "goods", "sku", "barcode", "brand", "商品", "货品", "条码", "品牌")
        ),
        "staff": sum(
            x in hay
            for x in ("staff", "employee", "salesman", "operator", "业务员", "员工", "人员")
        ),
    }
    kind, score = max(scores.items(), key=lambda x: x[1])
    return (kind, "inferred") if score >= 2 else ("unknown", "none")


def dedupe_rows(rows: list[Any]) -> list[Any]:
    out = []
    seen = set()
    for row in rows:
        key = json.dumps(row, ensure_ascii=False, sort_keys=True)
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out


def to_sales_rows(rows: list[Any]) -> list[dict[str, Any]]:
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        flat = flatten(row)
        out.append({
            "order_id": first_value(
                flat, "order_id", "orderId", "orderNo", "billNo", "billCode",
                "单据编号", "订单编号", "编号",
            ),
            "order_date": first_value(
                flat, "order_date", "orderDate", "billDate", "date", "createTime",
                "日期", "单据日期", "下单时间",
            ),
            "store_id": first_value(
                flat, "store_id", "customerId", "customerCode", "storeId", "clientId",
                "客户编号", "门店编号",
            ),
            "store_name": first_value(
                flat, "store_name", "customerName", "storeName", "clientName",
                "客户名称", "门店名称", "客户",
            ),
            "sku_id": first_value(
                flat, "sku_id", "goodsId", "productId", "skuId", "barcode",
                "商品编号", "货品编号", "条码",
            ),
            "sku_name": first_value(
                flat, "sku_name", "goodsName", "productName", "skuName",
                "商品名称", "货品名称", "品名",
            ),
            "category": first_value(flat, "category", "categoryName", "商品分类", "分类"),
            "brand": first_value(flat, "brand", "brandName", "品牌"),
            "quantity": first_value(flat, "quantity", "qty", "num", "count", "数量"),
            "unit_price": first_value(flat, "unitPrice", "price", "salePrice", "单价", "售价"),
            "cost_price": first_value(flat, "costPrice", "unitCost", "成本价"),
            "amount": first_value(
                flat, "amount", "totalAmount", "saleAmount", "money", "金额", "销售金额",
            ),
            "cost_amount": first_value(flat, "costAmount", "totalCost", "成本金额"),
            "gross_profit": first_value(flat, "grossProfit", "profit", "profitAmount", "毛利"),
            "delivery_cost": "",
            "promotion_cost": "",
            "origin_order_no": first_value(flat, "sourceBillNo", "originOrderNo", "原单号"),
            "salesman_id": first_value(flat, "salesmanId", "staffId", "业务员编号"),
            "salesman_name": first_value(
                flat, "salesmanName", "staffName", "operatorName", "业务员", "经手人",
            ),
            "deliver_id": "",
            "deliver_name": first_value(flat, "deliverName", "配送员"),
            "business_attr": "",
            "business_attr_name": "",
            "area_id": "",
            "area_name": first_value(flat, "areaName", "regionName", "区域"),
            "store_group": "",
            "store_grade": first_value(flat, "gradeName", "level", "等级"),
            "settle_method": first_value(flat, "payWay", "settleMethod", "结算方式"),
            "bill_from": "fengchi",
            "dept_name": "",
            "order_note": first_value(flat, "remark", "memo", "备注"),
            "contact_name": "",
            "contact_tel": "",
            "submit_time": first_value(flat, "submitTime", "createTime"),
            "approve_time": first_value(flat, "approveTime", "auditTime"),
            "stock_time": first_value(flat, "stockTime", "出库时间"),
            "sign_time": first_value(flat, "signTime", "签收时间"),
            "settle_time": first_value(flat, "settleTime"),
            "complete_time": first_value(flat, "completeTime", "finishTime"),
            "return_amount": first_value(flat, "returnAmount", "refundAmount", "退货金额"),
            "return_quantity": first_value(flat, "returnQuantity", "refundQuantity", "退货数量"),
            "sign_diff_amount": first_value(
                flat, "signDiffAmount", "signDifferenceAmount", "签收差异金额",
            ),
            "sign_diff_quantity": first_value(
                flat, "signDiffQuantity", "signDifferenceQuantity", "签收差异数量",
            ),
        })
    return out


def to_inventory_rows(rows: list[Any]) -> list[dict[str, Any]]:
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        flat = flatten(row)
        out.append({
            "sku_id": first_value(
                flat, "sku_id", "goodsId", "productId", "skuId", "barcode",
                "商品编号", "货品编号", "条码",
            ),
            "sku_name": first_value(
                flat, "sku_name", "goodsName", "productName", "skuName",
                "商品名称", "货品名称", "品名",
            ),
            "category": first_value(flat, "category", "categoryName", "商品分类", "分类"),
            "brand": first_value(flat, "brand", "brandName", "品牌"),
            "quantity": first_value(
                flat, "quantity", "stockQty", "qty", "stock", "库存数量", "库存",
            ),
            "unit_cost": first_value(flat, "unitCost", "costPrice", "成本价"),
            "total_value": first_value(flat, "totalValue", "stockAmount", "amount", "库存金额"),
            "expiry_date": first_value(flat, "expiryDate", "expireDate", "有效期"),
            "last_sale_date": first_value(flat, "lastSaleDate", "latestSaleDate", "最后销售日期"),
            "avg_daily_sales": "",
            "days_of_stock": "",
            "warehouse": first_value(flat, "warehouse", "warehouseName", "仓库"),
        })
    return out


def to_store_rows(rows: list[Any]) -> list[dict[str, Any]]:
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        flat = flatten(row)
        out.append({
            "store_id": first_value(
                flat, "store_id", "customerId", "customerCode", "storeId", "clientId",
                "客户编号", "门店编号",
            ),
            "store_name": first_value(
                flat, "store_name", "customerName", "storeName", "clientName",
                "客户名称", "门店名称", "客户",
            ),
            "area": first_value(flat, "area", "areaName", "regionName", "区域"),
            "store_type": first_value(
                flat, "storeType", "customerType", "type", "客户类型", "门店类型",
            ),
            "tier": first_value(flat, "tier", "gradeName", "level", "等级"),
            "salesperson": first_value(flat, "salesmanName", "staffName", "业务员"),
            "monthly_target": first_value(flat, "monthlyTarget", "target", "月目标"),
        })
    return out


def normalize_standard_rows(
    grouped: dict[str, list[Any]],
) -> dict[str, list[dict[str, Any]]]:
    inventory_source = list(grouped.get("inventory", [])) + list(grouped.get("products", []))
    return {
        "sales": dedupe_rows(to_sales_rows(grouped.get("sales", []))),
        "inventory": dedupe_rows(to_inventory_rows(inventory_source)),
        "stores": dedupe_rows(to_store_rows(grouped.get("stores", []))),
    }


def key_field_non_empty(
    rows_by_kind: dict[str, list[dict[str, Any]]],
) -> dict[str, dict[str, int]]:
    out = {}
    columns_by_kind = {
        "sales": SALES_COLUMNS, "inventory": INVENTORY_COLUMNS, "stores": STORES_COLUMNS,
    }
    for kind, fields in columns_by_kind.items():
        rows = rows_by_kind.get(kind, [])
        out[kind] = {
            field: sum(1 for row in rows if str(row.get(field, "")).strip())
            for field in fields
        }
    return out


def build_contract_check(
    rows_by_kind: dict[str, list[dict[str, Any]]], dry_run: bool,
) -> dict[str, Any]:
    blocking_errors = []
    warnings = []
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
        source_system="fengchi",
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
                "蜂翅 sales.csv 来自配置中可重放 API 样本识别出的销售/订单记录；"
                "无法识别业务类型时不得推断为销售"
            ),
            "standard_rows.inventory": (
                "inventory.csv 来自库存或商品 API 样本；商品样本只作为库存候选，不代表真实盘点"
            ),
            "standard_rows.stores": (
                "stores.csv 来自客户/门店 API 样本；联系人和电话不进入标准输出"
            ),
        },
        "llm_allowed_scopes": sorted(set(scopes)),
    }


def write_standard_csv(
    path: Path, columns: list[str], rows: list[dict[str, Any]],
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def write_standard_tables(
    rows_by_kind: dict[str, list[dict[str, Any]]],
) -> dict[str, int]:
    specs = {
        "sales": (DATA_DIR / "sales.csv", SALES_COLUMNS),
        "inventory": (DATA_DIR / "inventory.csv", INVENTORY_COLUMNS),
        "stores": (DATA_DIR / "stores.csv", STORES_COLUMNS),
    }
    counts = {}
    for kind, (path, columns) in specs.items():
        rows = rows_by_kind.get(kind, [])
        write_standard_csv(path, columns, rows)
        counts[kind] = len(rows)
    return counts


def write_csv(path: Path, rows: list[Any]) -> int:
    flat_rows = [flatten(r) for r in rows if isinstance(r, dict)]
    if not flat_rows:
        return 0
    fields = sorted({k for row in flat_rows for k in row})
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(flat_rows)
    return len(flat_rows)


def main() -> None:
    global DATA_DIR, CONFIG_FILE, RAW_DIR, REPORTS_DIR
    parser = argparse.ArgumentParser(description="来肯蜂翅自动刷新")
    parser.add_argument(
        "--config", default="", help="会话配置文件路径（默认读 DEALER_DATA_DIR/config.json）"
    )
    parser.add_argument("--out-dir", default="", help="输出目录（默认读 DEALER_DATA_DIR）")
    parser.add_argument(
        "--dry-run", action="store_true", help="重放 API 样本并输出覆盖率,不写标准 CSV"
    )
    parser.add_argument("--timeout", type=int, default=30)
    args = parser.parse_args()

    if args.out_dir:
        DATA_DIR = Path(args.out_dir).expanduser()
        RAW_DIR = DATA_DIR / "raw"
        REPORTS_DIR = DATA_DIR / "reports"
        CONFIG_FILE = DATA_DIR / "config.json"
    if args.config:
        CONFIG_FILE = Path(args.config).expanduser()

    _, node = load_config()
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)

    samples: list[dict[str, Any]] = list(node.get("api_samples") or [])
    if not samples and node.get("api_call_example"):
        sample = fallback_sample(node)
        samples = [sample] if sample else []
    if not samples:
        sample = dzurl_sample(node)
        samples = [sample] if sample else []
    if not samples:
        raise RuntimeError(
            "配置里没有可重放的 api_samples 或 dzurl。"
            "请老板重新运行 fetch_fengchi_session_for_customer.py。"
        )

    summary: dict[str, Any] = {
        "data_source": "fengchi",
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "dry_run": args.dry_run,
        "host": node.get("host"),
        "api_base": node.get("api_base"),
        "tok_configured": bool(node.get("tok") or (node.get("key_cookies") or {}).get("tok")),
        "sign_configured": bool(node.get("sign") or (node.get("key_cookies") or {}).get("s")),
        "sample_count": len(samples),
        "samples": [],
    }

    grouped: dict[str, list[Any]] = {
        "sales": [], "inventory": [], "stores": [], "products": [], "staff": [], "unknown": [],
    }
    total_records = 0
    for idx, sample in enumerate(samples, 1):
        try:
            result = request_sample(sample, node, args.timeout)
        except Exception as exc:
            summary["samples"].append({
                "index": idx,
                "method": sample.get("method") or "GET",
                "url": redact_url(sample.get("url") or node.get("api_base") or ""),
                "has_post_data": bool(sample.get("post_data")),
                "error": str(exc),
                "records": 0,
                "business_type": "unknown",
            })
            continue

        raw_path = RAW_DIR / f"fengchi_api_{idx}.json"
        write_json(raw_path, {
            "request": {
                "method": sample.get("method") or "GET",
                "url": redact_url(sample.get("url") or ""),
                "has_post_data": bool(sample.get("post_data")),
            },
            "response": result,
        })
        parsed = parse_json_body(result["body"])
        rows = collect_records(parsed) if parsed is not None else []
        kind, kind_source = infer_business_type(sample, rows)
        grouped.setdefault(kind, []).extend(rows)
        csv_path = RAW_DIR / f"fengchi_api_{idx}.csv"
        row_count = write_csv(csv_path, rows)
        total_records += row_count
        summary["samples"].append({
            "index": idx,
            "status": result["status"],
            "raw_file": str(raw_path),
            "csv_file": str(csv_path) if row_count else "",
            "records": row_count,
            "business_type": kind,
            "business_type_source": kind_source,
        })

    standard_rows = normalize_standard_rows(grouped)
    business_rows = {
        "sales": len(grouped.get("sales", [])),
        "inventory": len(grouped.get("inventory", [])) + len(grouped.get("products", [])),
        "stores": len(grouped.get("stores", [])),
        "products": len(grouped.get("products", [])),
        "unknown": len(grouped.get("unknown", [])),
    }
    standard_row_counts = {kind: len(rows) for kind, rows in standard_rows.items()}
    missing = [
        kind for kind in ("sales", "inventory", "stores") if standard_row_counts.get(kind, 0) == 0
    ]
    summary["records"] = total_records
    summary["business_rows"] = business_rows
    summary["standard_rows"] = standard_row_counts
    contract_check = build_contract_check(standard_rows, args.dry_run)
    summary["contract_version"] = contract_check["contract_version"]
    summary["contract_status"] = contract_check["contract_status"]
    summary["blocking_errors"] = contract_check["blocking_errors"]
    summary["warnings"] = contract_check["warnings"]
    summary["field_coverage"] = contract_check["field_coverage"]
    summary["fact_support"] = contract_check["fact_support"]
    summary["metric_support"] = contract_check["metric_support"]
    summary["counting_basis"] = contract_check["counting_basis"]
    summary["llm_allowed_scopes"] = contract_check["llm_allowed_scopes"]
    summary["contract_check"] = contract_check
    summary["key_field_non_empty"] = contract_check["field_coverage"]
    summary["missing_business_kinds"] = missing
    summary["export_counts"] = {"sales": 0, "inventory": 0, "stores": 0}

    if args.dry_run:
        summary["status"] = "dry_run" if not missing else "missing_business_data"
    elif missing:
        summary["status"] = "missing_business_data"
    else:
        summary["status"] = "request_ok"
        summary["export_counts"] = write_standard_tables(standard_rows)

    write_json(REPORTS_DIR / "fengchi_refresh_summary.json", summary)
    write_json(REPORTS_DIR / "fengchi_contract_check.json", contract_check)
    if missing and not args.dry_run:
        raise RuntimeError(
            f"缺少业务数据: {', '.join(missing)}；未写标准 CSV，"
            "请让老板重新抓含业务菜单的 fengchi_config.json"
        )
    print("来肯蜂翅抓取完成")
    print(
        f"标准样本: sales={standard_row_counts['sales']} "
        f"inventory={standard_row_counts['inventory']} stores={standard_row_counts['stores']}"
    )
    print(f"报告: {REPORTS_DIR / 'fengchi_refresh_summary.json'}")


if __name__ == "__main__":
    main()
