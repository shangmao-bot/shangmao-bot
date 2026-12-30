#!/usr/bin/env python3
"""助航 ERP 数据自动刷新脚本。

只做只读查询：
- 登录助航 ERP
- 拉毛利明细表 -> sales.csv
- 拉商品库存查询 -> inventory.csv
- 拉客户商资料 -> stores.csv
"""


from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import sys as _smb_sys
import time
from datetime import datetime, timedelta
from http.cookiejar import CookieJar
from pathlib import Path as _smb_Path
from typing import Any
from urllib import parse, request
from xml.etree import ElementTree as ET

_smb_shared = _smb_Path(__file__).resolve().parent.parent / '_shared'
if _smb_shared.is_dir() and str(_smb_shared) not in _smb_sys.path:
    _smb_sys.path.insert(0, str(_smb_shared))

from fetch_kit import clean_erp_number, page_fingerprint_sha256, urlopen_with_retry  # noqa: E402
from metric_contract import build_core_fact_support, build_metric_support  # noqa: E402
from readonly_guard import validate_http_url  # noqa: E402

DATA_DIR = os.path.expanduser(os.environ.get("DEALER_DATA_DIR", "~/.dealer-data"))
RAW_DIR = os.path.join(DATA_DIR, "raw")
REPORTS_DIR = os.path.join(DATA_DIR, "reports")
CONFIG_FILE = os.path.join(DATA_DIR, "config.json")
LAST_REFRESH_FILE = os.path.join(DATA_DIR, ".last_refresh")
LOG_FILE = os.path.join(REPORTS_DIR, "zhuhang_refresh.log")
_PAGINATION_WARNINGS: list[str] = []

DEFAULT_BASE_URL = ""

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


def ensure_dirs() -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(RAW_DIR, exist_ok=True)
    os.makedirs(REPORTS_DIR, exist_ok=True)


def log(msg: str) -> None:
    ensure_dirs()
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")
    print(msg)


def safe_float(value: Any) -> float:
    parsed = clean_erp_number(value, default=0.0)
    return 0.0 if parsed is None else parsed


def fmt_num(value: Any, digits: int = 4) -> str:
    num = clean_erp_number(value, default=None)
    if num is None:
        return ""
    if num == 0:
        return "0"
    rounded = round(num, digits)
    if float(rounded).is_integer():
        return str(int(rounded))
    return str(rounded)


def to_ymd(value: Any) -> str:
    if not value:
        return ""
    text = str(value).strip().replace("/", "-")
    return text[:10]


def date_back(days: int) -> str:
    return (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")


def load_config(path: str = CONFIG_FILE) -> dict[str, Any]:
    if not os.path.exists(path):
        raise RuntimeError(f"找不到配置文件: {path}")
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    if cfg.get("data_source") != "zhuhang_erp":
        raise RuntimeError(f"data_source 不是 zhuhang_erp，当前是: {cfg.get('data_source')}")
    erp = cfg.get("zhuhang_erp") or {}
    if not erp.get("username") or not erp.get("password"):
        raise RuntimeError("配置缺少 zhuhang_erp.username / zhuhang_erp.password")
    return dict(cfg)


class ZhuhangClient:
    def __init__(self, base_url: str, username: str, password: str) -> None:
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.username = username
        self.password = password
        self.cookie_jar = CookieJar()
        self.opener = request.build_opener(request.HTTPCookieProcessor(self.cookie_jar))

    @staticmethod
    def _decode(raw: bytes) -> str:
        for enc in ("utf-8", "gb18030"):
            try:
                return raw.decode(enc)
            except Exception:
                continue
        return raw.decode("utf-8", errors="ignore")

    def post(self, path: str, data: dict[str, str], timeout: int = 45) -> str:
        url = path if path.startswith("http") else f"{self.base_url}{path}"
        body = parse.urlencode(data).encode("utf-8")
        req = request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "User-Agent": "Mozilla/5.0",
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "Referer": self.base_url + "/mainc.aspx",
            },
        )
        _status, _headers, raw = urlopen_with_retry(
            req, timeout=timeout, opener=self.opener, raise_for_http_error=True
        )
        return self._decode(raw)

    def get(self, path: str, timeout: int = 45) -> str:
        url = path if path.startswith("http") else f"{self.base_url}{path}"
        req = request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        _status, _headers, raw = urlopen_with_retry(
            req, timeout=timeout, opener=self.opener, raise_for_http_error=True
        )
        return self._decode(raw)

    def login(self) -> None:
        self.post(
            "/checklogin.aspx?ajl=1",
            {
                "txtUserName": self.username,
                "txtPwd": self.password,
                "txtisIE": "",
                "txtSN": "",
                "txtsoftsn": "",
                "ispwdcheck": "0",
            },
            timeout=20,
        )
        if not list(self.cookie_jar):
            raise RuntimeError("登录失败：没有拿到登录会话。请确认账号密码是否正确。")
        html = self.get(f"/mainc.aspx?lg={parse.quote(str(self.username))}", timeout=20)
        if "退出" not in html and "单位:" not in html:
            raise RuntimeError("登录后未进入主页面。请确认账号密码是否正确，或是否需要验证码。")
        log("✓ 助航 ERP 登录成功")


def parse_prefix(text: str) -> dict[str, int]:
    before_xml = text.split("<?xml", 1)[0]
    parts = [p for p in before_xml.split("∏") if p != ""]
    nums: list[int] = []
    for part in parts[:4]:
        try:
            nums.append(int(part))
        except Exception:
            nums.append(0)
    while len(nums) < 4:
        nums.append(0)
    return {
        "page": nums[0],
        "total": nums[1],
        "page_size": nums[2],
        "page_rows": nums[3],
    }


def extract_xml_rows(text: str, last_detailsplit: bool = False) -> list[dict[str, str]]:
    source = text
    if last_detailsplit and "detailsplit∏" in source:
        source = source.split("detailsplit∏")[-1]
    start = source.find("<?xml")
    if start < 0:
        return []
    xml_text = source[start:].strip()
    xml_text = xml_text.replace('\\"', '"')
    xml_text = re.sub(r"∏.*$", "", xml_text, flags=re.S)
    root = ET.fromstring(xml_text)
    return [dict(row.attrib) for row in root.findall(".//row")]


def fetch_paged(
    client: ZhuhangClient,
    path: str,
    base_data: dict[str, str],
    name: str,
    max_pages: int = 500,
) -> list[dict[str, str]]:
    all_rows = []
    seen_fps: set[str] = set()
    total: int | None = None
    page_size: int | None = None
    page = 1
    while page <= max_pages:
        payload = dict(base_data)
        payload["hid_curpage"] = str(page)
        text = client.post(path, payload)
        meta = parse_prefix(text)
        rows = extract_xml_rows(text)
        if total is None:
            total = meta["total"] or len(rows)
            page_size = meta["page_size"] or len(rows) or 20
            log(f"  {name}: 预计 {total} 行，每页 {page_size} 行")
        if not rows:
            break
        fp = page_fingerprint_sha256(rows)
        if fp in seen_fps:
            warn_msg = f"{name} 第 {page} 页与前页完全重复，已熔断停止翻页"
            _PAGINATION_WARNINGS.append(warn_msg)
            log(f"  ⚠️ {warn_msg}")
            break
        seen_fps.add(fp)
        all_rows.extend(rows)
        if total and len(all_rows) >= total:
            break
        if page_size and page >= math.ceil(total / page_size):
            break
        page += 1
        time.sleep(0.1)
    else:
        if page > max_pages and total and len(all_rows) < total:
            warn_msg = (
                f"{name} 达到安全翻页上限 {max_pages} 页，"
                f"可能未抓全（已抓 {len(all_rows)}/{total}）"
            )
            _PAGINATION_WARNINGS.append(warn_msg)
            log(f"  ⚠️ {warn_msg}")
    log(f"  {name}: 已抓 {len(all_rows)} 行")
    return all_rows


def fetch_sales_rows(
    client: ZhuhangClient, start_date: str, end_date: str,
) -> list[dict[str, str]]:
    return fetch_paged(
        client,
        "/WebForm/xxzx/zdycx_ck.aspx?reportid=530005",
        {
            "ajaxflag": "2",
            "isf": "2",
            "hid_curpage": "1",
            "SEtdt_KDRQ_From": start_date,
            "SEtdt_KDRQ_To": end_date,
            "SEbtxtmc_KHSDM": "",
            "SEsddl_CARGOTYPEID": "",
            "MCsddl_CARGOTYPEID": "--请选择--",
            "SEbtxtmc_HPBM": "",
            "selectPX": "0",
        },
        "毛利明细表",
    )


def fetch_inventory_rows(client: ZhuhangClient) -> list[dict[str, str]]:
    return fetch_paged(
        client,
        "/WebForm/CKGL/KCCX.aspx",
        {
            "ajaxflag": "2",
            "isf": "2",
            "hid_curpage": "1",
            "seddl_ck": "",
            "seddl_lb": "",
            "seddl_kgkcsl": "0",
            "seddl_cppp": "",
            "seddl_ltfs": "",
            "sebtxt_hpbm": "",
            "sebtxt_gysdm": "",
            "serad_SLGS": "0",
            "sechk_XSZFCP": "1",
            "sebtxt_hpmc": "",
            "sebtxtmc_gysdm": "",
        },
        "商品库存查询",
    )


def fetch_store_rows(client: ZhuhangClient) -> list[dict[str, str]]:
    return fetch_paged(
        client,
        "/webform/public/searchbill.aspx?mbmc=WLDWZL006",
        {
            "ajaxflag": "2",
            "isf": "1",
            "hid_curpage": "1",
            "SEtxt_WLDWBH": "",
            "SEbtxtmc_ZDDM": "",
            "SEbddl_DWXZ": "",
            "MCbddl_DWXZ": "--全部--",
            "SEtxt_DWQC": "",
            "SEbddl_YWYDM": "",
            "MCbddl_YWYDM": "--全部--",
            "SEbddl_JGZ": "",
            "MCbddl_JGZ": "--全部--",
            "SEbddl_YFJSBZ": "",
            "MCbddl_YFJSBZ": "--全部--",
            "SEtxt_LXR": "",
            "SEtxt_SHDH": "",
            "SEbddl_CXYDM": "",
            "MCbddl_CXYDM": "--全部--",
            "hid_filterlist": "",
        },
        "客户商资料",
    )


def build_brand_index(inventory_rows: list[dict[str, str]]) -> dict[str, str]:
    brand_by_sku = {}
    for row in inventory_rows:
        sku = row.get("hpbh") or row.get("k_hpbm") or ""
        brand = row.get("cppp") or row.get("brand") or ""
        if sku and brand:
            brand_by_sku[sku] = brand
    return brand_by_sku


def _opt_num(raw: Any, digits: int | None = None) -> str:
    """三态保留：缺值或不可解析文本返回空串（待核），显式 0 保留为 '0'，严禁把缺失成本捏造为 0。"""
    if raw in (None, ""):
        return ""
    text = str(raw).strip()
    if not text:
        return ""
    parsed = clean_erp_number(text, default=None)
    if parsed is None:
        return ""
    return fmt_num(parsed, digits) if digits is not None else fmt_num(parsed)


def transform_sales(
    rows: list[dict[str, str]], inventory_rows: list[dict[str, str]],
) -> list[dict[str, Any]]:
    brand_by_sku = build_brand_index(inventory_rows)
    out = []
    for row in rows:
        sku_id = row.get("hpzlhpbh_HPBM3") or ""
        out.append({
            "order_id": row.get("a_CKDH1", ""),
            "order_date": to_ymd(row.get("a_KDRQ0")),
            "store_id": row.get("wldwbh_a_KHSDM2", ""),
            "store_name": row.get("a_KHSDM2", ""),
            "sku_id": sku_id,
            "sku_name": row.get("b_HPBM3", ""),
            "category": row.get("h_CARGOTYPEID4", ""),
            "brand": brand_by_sku.get(sku_id, ""),
            "quantity": _opt_num(row.get("b_CKSL7")),
            "unit_price": _opt_num(row.get("b_HSDJ8")),
            "cost_price": _opt_num(row.get("b_CBDJ10")),
            "amount": _opt_num(row.get("b_HSJE9"), 2),
            "cost_amount": _opt_num(row.get("b_CBJE11"), 2),
            "gross_profit": _opt_num(row.get("x_ZDY_ML2"), 2),
            "delivery_cost": "",
            "promotion_cost": "",
            "origin_order_no": row.get("a_CKDH1", ""),
            "salesman_id": "",
            "salesman_name": "",
            "deliver_id": "",
            "deliver_name": "",
            "business_attr": "",
            "business_attr_name": "",
            "area_id": "",
            "area_name": "",
            "store_group": "",
            "store_grade": "",
            "settle_method": "",
            "bill_from": "助航ERP-毛利明细表",
            "dept_name": "",
            "order_note": "",
            "contact_name": "",
            "contact_tel": "",
            "submit_time": "",
            "approve_time": "",
            "stock_time": "",
            "sign_time": "",
            "settle_time": "",
            "complete_time": "",
            "return_amount": "",
            "return_quantity": "",
            "sign_diff_amount": "",
            "sign_diff_quantity": "",
        })
    return out


def transform_inventory(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    out = []
    for row in rows:
        raw_qty = row.get("kcsl")
        raw_cost = row.get("hscksj2")
        raw_val = row.get("hscksj2kcje")
        qty_str = _opt_num(raw_qty)
        cost_str = _opt_num(raw_cost)
        val_str = _opt_num(raw_val, 2)
        if not val_str and qty_str != "" and cost_str != "":
            val_str = fmt_num(safe_float(raw_qty) * safe_float(raw_cost), 2)
        out.append({
            "sku_id": row.get("hpbh") or row.get("k_hpbm", ""),
            "sku_name": row.get("hpmc", ""),
            "category": row.get("cargotype") or row.get("cargotypedl", ""),
            "brand": row.get("cppp", ""),
            "quantity": qty_str,
            "unit_cost": cost_str,
            "total_value": val_str,
            "expiry_date": "",
            "last_sale_date": "",
            "avg_daily_sales": "",
            "days_of_stock": "",
            "warehouse": row.get("warehouse", ""),
        })
    return out


def transform_stores(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    out = []
    seen = set()
    for row in rows:
        store_id = row.get("WLDWBH2") or row.get("WLDWDM1", "")
        store_name = row.get("DWQC5", "")
        key = (store_id, store_name)
        if not store_id and not store_name:
            continue
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "store_id": store_id,
            "store_name": store_name,
            "area": "",
            "store_type": row.get("DWXZ4", ""),
            "tier": row.get("JGZ9", ""),
            "salesperson": row.get("YWYDM6", ""),
            "monthly_target": "",
        })
    return out


def redact_store_raw(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    """客户资料原始响应里可能带地址、电话；落 raw 前先清掉。"""
    pii_markers = ("SHDZ", "DWDZ", "LXR", "SHDH", "PHONE", "TEL", "LXDH", "SJHM")
    redacted = []
    for row in rows:
        clean = {}
        for key, value in row.items():
            upper_key = str(key).upper()
            clean[key] = "" if any(marker in upper_key for marker in pii_markers) else value
        redacted.append(clean)
    return redacted


def write_csv(path: str, columns: list[str], rows: list[dict[str, Any]]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def write_raw(name: str, rows: list[Any]) -> None:
    path = os.path.join(RAW_DIR, name)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=2)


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
    rows_by_kind: dict[str, list[dict[str, Any]]], raw_counts: dict[str, int], dry_run: bool,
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

    if raw_counts.get("sales", 0) <= 0:
        blocking_errors.append("助航毛利明细原始表为空")
    if raw_counts.get("inventory", 0) <= 0:
        blocking_errors.append("助航库存原始表为空")
    if raw_counts.get("stores", 0) <= 0:
        blocking_errors.append("助航客户资料原始表为空")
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
        scopes = PASS_LLM_SCOPES
    fact_support = build_core_fact_support(
        field_coverage,
        standard_rows,
        contract_status=status,
        source_system="zhuhang_erp",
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
                "助航 sales.csv 来自毛利明细表；金额和毛利沿用源表业务口径，"
                "缺退货/红冲口径时不得称为完整净销售"
            ),
            "standard_rows.inventory": (
                "inventory.csv 来自商品库存查询；库存是系统账面库存，"
                "未确认盘点前不得声称库存平衡准确"
            ),
            "standard_rows.stores": (
                "stores.csv 来自客户商资料；地址、联系人、电话在 raw 落地前脱敏"
            ),
            "raw.sales": raw_counts.get("sales", 0),
            "raw.inventory": raw_counts.get("inventory", 0),
            "raw.stores": raw_counts.get("stores", 0),
        },
        "llm_allowed_scopes": sorted(set(scopes)),
    }


def write_contract_reports(
    rows_by_kind: dict[str, list[dict[str, Any]]],
    raw_counts: dict[str, int],
    dry_run: bool,
    start_date: str,
    end_date: str,
) -> dict[str, Any]:
    contract_check = build_contract_check(rows_by_kind, raw_counts, dry_run)
    summary: dict[str, Any] = {
        "time": datetime.now().isoformat(),
        "status": (
            "missing_business_data"
            if contract_check["contract_status"] == "blocked"
            else ("dry_run" if dry_run else "success")
        ),
        "data_source": "zhuhang_erp",
        "start_date": start_date,
        "end_date": end_date,
        "dry_run": dry_run,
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
        "raw_rows": raw_counts,
        "standard_rows": {
            kind: len(rows_by_kind.get(kind, [])) for kind in ("sales", "inventory", "stores")
        },
        "export_counts": {"sales": 0, "inventory": 0, "stores": 0}
        if dry_run
        else {
            kind: len(rows_by_kind.get(kind, [])) for kind in ("sales", "inventory", "stores")
        },
    }
    with open(
        os.path.join(REPORTS_DIR, "zhuhang_refresh_summary.json"), "w", encoding="utf-8"
    ) as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    with open(os.path.join(REPORTS_DIR, "zhuhang_contract_check.json"), "w", encoding="utf-8") as f:
        json.dump(contract_check, f, ensure_ascii=False, indent=2)
    return summary


def main() -> int:
    global DATA_DIR, RAW_DIR, REPORTS_DIR, CONFIG_FILE, LAST_REFRESH_FILE, LOG_FILE
    _PAGINATION_WARNINGS.clear()
    parser = argparse.ArgumentParser(description="助航 ERP 数据自动刷新")
    parser.add_argument("--config", default=CONFIG_FILE)
    parser.add_argument("--out-dir", default="", help="输出目录（默认读 DEALER_DATA_DIR）")
    parser.add_argument("--days", type=int, default=None)
    parser.add_argument("--start", dest="start_date")
    parser.add_argument("--end", dest="end_date")
    parser.add_argument("--dry-run", action="store_true", help="只验证抓取，不写 CSV")
    args = parser.parse_args()

    if args.out_dir:
        DATA_DIR = os.path.expanduser(args.out_dir)
        RAW_DIR = os.path.join(DATA_DIR, "raw")
        REPORTS_DIR = os.path.join(DATA_DIR, "reports")
        CONFIG_FILE = os.path.join(DATA_DIR, "config.json")
        LAST_REFRESH_FILE = os.path.join(DATA_DIR, ".last_refresh")
        LOG_FILE = os.path.join(REPORTS_DIR, "zhuhang_refresh.log")

    ensure_dirs()
    cfg = load_config(args.config)
    erp = cfg["zhuhang_erp"]
    base_url = (erp.get("base_url") or DEFAULT_BASE_URL).strip()
    if not base_url:
        raise RuntimeError(
            "配置缺少 zhuhang_erp.base_url（请通过 --host 或 SMB_ERP_HOST 指定助航 ERP 地址）"
        )
    validate_http_url(base_url, allow_http=True)
    days = args.days or int(cfg.get("fetch_days", 30))
    end_date = args.end_date or datetime.now().strftime("%Y-%m-%d")
    start_date = args.start_date or date_back(days)

    log("=" * 50)
    log(f"助航 ERP 数据刷新：{start_date} ~ {end_date}")

    client = ZhuhangClient(
        base_url,
        erp["username"],
        erp["password"],
    )
    client.login()

    inventory_raw = fetch_inventory_rows(client)
    sales_raw = fetch_sales_rows(client, start_date, end_date)
    stores_raw = fetch_store_rows(client)

    sales_rows = transform_sales(sales_raw, inventory_raw)
    inventory_rows = transform_inventory(inventory_raw)
    store_rows = transform_stores(stores_raw)
    rows_by_kind: dict[str, list[dict[str, Any]]] = {
        "sales": sales_rows, "inventory": inventory_rows, "stores": store_rows,
    }
    raw_counts = {
        "sales": len(sales_raw), "inventory": len(inventory_raw), "stores": len(stores_raw),
    }
    summary = write_contract_reports(rows_by_kind, raw_counts, args.dry_run, start_date, end_date)

    if args.dry_run:
        log(
            f"DRY-RUN: sales={len(sales_rows)} inventory={len(inventory_rows)} "
            f"stores={len(store_rows)}"
        )
        log(f"DRY-RUN: contract_status={summary['contract_status']}")
        return 0

    write_csv(os.path.join(DATA_DIR, "sales.csv"), SALES_COLUMNS, sales_rows)
    write_csv(os.path.join(DATA_DIR, "inventory.csv"), INVENTORY_COLUMNS, inventory_rows)
    write_csv(os.path.join(DATA_DIR, "stores.csv"), STORES_COLUMNS, store_rows)

    write_raw("zhuhang_sales_raw.json", sales_raw)
    write_raw("zhuhang_inventory_raw.json", inventory_raw)
    write_raw("zhuhang_stores_raw.json", redact_store_raw(stores_raw))

    with open(LAST_REFRESH_FILE, "w", encoding="utf-8") as f:
        json.dump({
            "time": datetime.now().isoformat(),
            "status": "success",
            "data_source": "zhuhang_erp",
            "start_date": start_date,
            "end_date": end_date,
            "sales_rows": len(sales_rows),
            "inventory_rows": len(inventory_rows),
            "store_rows": len(store_rows),
            "contract_status": summary["contract_status"],
            "blocking_errors": summary["blocking_errors"],
        }, f, ensure_ascii=False, indent=2)

    log(f"✓ 写入 sales.csv: {len(sales_rows)} 行")
    log(f"✓ 写入 inventory.csv: {len(inventory_rows)} 行")
    log(f"✓ 写入 stores.csv: {len(store_rows)} 行")
    log("✓ 助航 ERP 刷新完成")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        log(f"✗ 刷新失败: {exc}")
        raise
