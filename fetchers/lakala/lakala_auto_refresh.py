#!/usr/bin/env python3
"""拉卡拉云掌柜只读自动抓取脚本。"""

from __future__ import annotations

import argparse
import base64
import contextlib
import csv
import json
import os
import ssl
import sys
import sys as _smb_sys
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from pathlib import Path as _smb_Path
from typing import Any
from urllib import error, parse, request

_smb_shared = _smb_Path(__file__).resolve().parent.parent / '_shared'
if _smb_shared.is_dir() and str(_smb_shared) not in _smb_sys.path:
    _smb_sys.path.insert(0, str(_smb_shared))

from fetch_kit import (  # noqa: E402
    DEFAULT_MAX_PAGES,
    RETRYABLE_HTTP_STATUSES,
    clean_erp_number,
    page_fingerprint_sha256,
    urlopen_with_retry,
)
from metric_contract import build_core_fact_support, build_metric_support  # noqa: E402
from readonly_guard import validate_http_url  # noqa: E402

DATA_DIR = Path(os.environ.get("DEALER_DATA_DIR", "~/.dealer-data")).expanduser()
CONFIG_FILE = DATA_DIR / "config.json"
SSL_CONTEXT = ssl.create_default_context()

PUBLIC_KEY = (
    "-----BEGIN PUBLIC KEY-----"
    "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAuqKCbDKbflpdDHyuIMNREJnWXt5Uk28tlDoHpY3rdPjZkYF0P4OpltAbhXAHoBDTXLK1/"
    "jToiObcpb6jJN2lcAdA2lv8IyAVIFSevUz5YGpOXrV9u7bBkWCWpcTNYNW5j63gu7Pww6FocjV/SOpEYOgE4J7Q0f7k/RgaAyAA1KUlVxmdiImA"
    "ne1+SQRGaZOYiFLTAxueXIU7GygUnWL0x4QYLEaW9yTMcNwBSUZb3vaXLUGiaCq5PlYPrEK6SFZqLKMZcgxuDyJySuRWz1UQt9Vcdv5h/XYkg6"
    "rcaSNZLT1gGFNQ63Byln1EOLJSbN3AVUot1gl1OYtcvjBg86JSEQIDAQAB"
    "-----END PUBLIC KEY-----"
)

SALES_COLUMNS = [
    "order_id", "order_date", "store_id", "store_name", "sku_id", "sku_name", "category", "brand",
    "quantity", "unit_price", "cost_price", "amount", "cost_amount", "gross_profit",
    "delivery_cost", "promotion_cost", "origin_order_no", "salesman_id", "salesman_name",
    "deliver_id", "deliver_name", "business_attr", "business_attr_name", "area_id", "area_name",
    "store_group", "store_grade", "settle_method", "bill_from", "dept_name", "order_note",
    "contact_name", "contact_tel", "submit_time", "approve_time", "stock_time", "sign_time",
    "settle_time", "complete_time", "return_amount", "return_quantity", "sign_diff_amount",
    "sign_diff_quantity",
    "source_system", "source_table", "account_set", "return_source", "data_confidence",
    "order_status_code", "unit_conversion", "sku_code", "sale_unit",
    "line_refund_amount", "line_refund_quantity", "display_amount", "net_amount", "shop_id",
]
INVENTORY_COLUMNS = [
    "sku_id", "sku_name", "category", "brand", "quantity", "unit_cost", "total_value",
    "expiry_date", "last_sale_date", "avg_daily_sales", "days_of_stock", "warehouse",
    "stock_basis", "stocktake_at", "unit_basis", "data_confidence",
    "usable_quantity", "occupied_quantity", "sku_code", "unit_conversion",
    "production_date", "expiration_days", "batch_no",
]
STORES_COLUMNS = [
    "store_id", "store_name", "area", "store_type", "tier", "salesperson", "monthly_target",
    "customer_code", "status",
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
WARN_LLM_SCOPES = ["data_governance", "limited_sales_inventory_advice", "confidence_labeled_advice"]
PASS_LLM_SCOPES = [
    "sales_analysis",
    "inventory_analysis",
    "store_analysis",
    "profit_estimate_with_boundary",
    "confidence_labeled_advice",
]
SALES_PAGE_SIZE_CAP = 100
OTHER_PAGE_SIZE_CAP = 100
DRY_RUN_PAGE_SIZE_CAP = 20
NETWORK_RETRIES = 3
NETWORK_RETRY_SLEEP_SECONDS = 1.5
RETRYABLE_HTTP_STATUS = set(RETRYABLE_HTTP_STATUSES)


def now_cst() -> datetime:
    return datetime.now()


def ensure_dirs(data_dir: Path) -> dict[str, Path]:
    raw_dir = data_dir / "raw" / "lakala"
    report_dir = data_dir / "reports"
    raw_dir.mkdir(parents=True, exist_ok=True)
    report_dir.mkdir(parents=True, exist_ok=True)
    return {"raw": raw_dir, "reports": report_dir}


def log(message: str) -> None:
    print(message, flush=True)


def load_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise RuntimeError(f"找不到配置文件: {path}")
    cfg = json.loads(path.read_text(encoding="utf-8"))
    if cfg.get("data_source") != "lakala":
        raise RuntimeError(f"data_source 必须是 lakala, 当前是: {cfg.get('data_source')}")
    node = cfg.get("lakala") or {}
    if not node:
        raise RuntimeError("配置缺少 lakala 节点")
    if not node.get("username") and not node.get("access_token"):
        raise RuntimeError("配置缺少 lakala.username 或 lakala.access_token")
    if node.get("username") and not node.get("password") and not node.get("access_token"):
        raise RuntimeError("配置缺少 lakala.password")
    return dict(cfg)


def json_dump(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


class RawTableWriter:
    def __init__(self, raw_dir: Path, key: str, stamp: str):
        self.json_path = raw_dir / f"{key}_{stamp}.json"
        self.csv_path = raw_dir / f"{key}_{stamp}.csv"
        self._jsonl_path = raw_dir / f"{key}_{stamp}.jsonl.tmp"
        self._jsonl = self._jsonl_path.open("w", encoding="utf-8")
        self._keys: list[str] = []
        self._seen: set[str] = set()
        self.count = 0

    def write_rows(self, rows: list[dict[str, Any]]) -> None:
        for row in rows:
            for key in (row.keys() if isinstance(row, dict) else ["value"]):
                if key not in self._seen:
                    self._seen.add(key)
                    self._keys.append(key)
            self._jsonl.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
            self.count += 1
        self._jsonl.flush()

    def close(self) -> None:
        if not self._jsonl.closed:
            self._jsonl.close()
        self._write_json_array()
        self._write_csv()
        self._jsonl_path.unlink(missing_ok=True)

    def _write_json_array(self) -> None:
        with self.json_path.open("w", encoding="utf-8") as out:
            out.write("[\n")
            first = True
            with self._jsonl_path.open("r", encoding="utf-8") as src:
                for line in src:
                    if not first:
                        out.write(",\n")
                    out.write(line.rstrip("\n"))
                    first = False
            out.write("\n]\n")

    def _write_csv(self) -> None:
        columns = self._keys or ["value"]
        with self.csv_path.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
            writer.writeheader()
            with self._jsonl_path.open("r", encoding="utf-8") as src:
                for line in src:
                    value = json.loads(line)
                    row = value if isinstance(value, dict) else {"value": value}
                    writer.writerow({
                        key: json.dumps(row.get(key), ensure_ascii=False, separators=(",", ":"))
                        if isinstance(row.get(key), (dict, list))
                        else safe_str(row.get(key))
                        for key in columns
                    })


class StandardTableWriter:
    def __init__(self, path: Path, columns: list[str], key_fields: list[str], enabled: bool):
        self.path = path
        self.columns = columns
        self.key_fields = key_fields
        self.count = 0
        self.coverage = dict.fromkeys(columns, 0)
        self._tmp_path = (
            path.parent / f".{path.name}.{os.getpid()}.tmp" if enabled else None
        )
        self._file = (
            self._tmp_path.open("w", encoding="utf-8-sig", newline="")
            if self._tmp_path is not None
            else None
        )
        self._writer = (
            csv.DictWriter(self._file, fieldnames=columns, extrasaction="ignore")
            if self._file
            else None
        )
        if self._writer:
            self._writer.writeheader()

    def write_rows(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        self.count += len(rows)
        for row in rows:
            for field in self.columns:
                if safe_str(row.get(field)).strip():
                    self.coverage[field] += 1
        if self._writer is not None and self._file is not None:
            self._writer.writerows(rows)
            self._file.flush()

    def close(self, *, commit: bool = True) -> None:
        if self._file:
            self._file.close()
            self._file = None
        if self._tmp_path is not None and self._tmp_path.exists():
            if commit:
                os.replace(self._tmp_path, self.path)
            else:
                with contextlib.suppress(OSError):
                    self._tmp_path.unlink()


def safe_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).replace("\r", " ").replace("\n", " ").strip()


def safe_float(value: Any) -> float:
    parsed = clean_erp_number(value, default=0.0)
    return 0.0 if parsed is None else parsed


def money_yuan(value: Any) -> str:
    if value in (None, ""):
        return ""
    amount = safe_float(value) / 100
    return f"{amount:.4f}".rstrip("0").rstrip(".")


def fmt_num(value: Any) -> str:
    if value in (None, ""):
        return ""
    number = safe_float(value)
    if number.is_integer():
        return str(int(number))
    return f"{number:.4f}".rstrip("0").rstrip(".")


def first_value(data: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in data and data[key] not in (None, ""):
            return data[key]
    return ""


def named_value(value: Any, *keys: str) -> str:
    if isinstance(value, dict):
        return safe_str(first_value(value, *keys))
    return safe_str(value)


def unit_conversion_text(item: dict[str, Any]) -> str:
    parts = []
    base_unit = safe_str(item.get("unit"))
    previous_unit = base_unit
    for qty_key, unit_key in (("nUnit1", "unit1"), ("nUnit2", "unit2"), ("nUnitSm", "unitSm")):
        qty = safe_str(item.get(qty_key))
        unit = safe_str(item.get(unit_key))
        if not qty or qty in ("0", "0.0"):
            continue
        if "/" in qty:
            parts.append(qty)
        elif unit and previous_unit:
            parts.append(f"{qty}{previous_unit}/{unit}")
        elif unit:
            parts.append(f"{qty}{unit}")
        previous_unit = unit or previous_unit
    return ",".join(parts)


def read_len(buf: bytes, idx: int) -> tuple[int, int]:
    first = buf[idx]
    idx += 1
    if first < 128:
        return first, idx
    size = first & 0x7F
    return int.from_bytes(buf[idx:idx + size], "big"), idx + size


def read_tlv(buf: bytes, idx: int) -> tuple[int, bytes, int]:
    tag = buf[idx]
    length, value_idx = read_len(buf, idx + 1)
    return tag, buf[value_idx:value_idx + length], value_idx + length


def parse_public_key() -> tuple[int, int]:
    body = PUBLIC_KEY.replace("-----BEGIN PUBLIC KEY-----", "").replace(
        "-----END PUBLIC KEY-----", ""
    )
    der = base64.b64decode("".join(body.split()))
    tag, seq, _ = read_tlv(der, 0)
    if tag != 0x30:
        raise RuntimeError("拉卡拉 RSA 公钥格式异常")
    _, _, idx = read_tlv(seq, 0)
    tag, bit_string, _ = read_tlv(seq, idx)
    if tag != 0x03:
        raise RuntimeError("拉卡拉 RSA 公钥缺少 bit string")
    tag, rsa_seq, _ = read_tlv(bit_string[1:], 0)
    if tag != 0x30:
        raise RuntimeError("拉卡拉 RSA 公钥主体格式异常")
    tag, modulus_bytes, idx = read_tlv(rsa_seq, 0)
    tag2, exponent_bytes, _ = read_tlv(rsa_seq, idx)
    if tag != 0x02 or tag2 != 0x02:
        raise RuntimeError("拉卡拉 RSA 公钥缺少 modulus/exponent")
    return int.from_bytes(modulus_bytes, "big"), int.from_bytes(exponent_bytes, "big")


def rsa_encrypt_password(username: str, password: str) -> str:
    modulus, exponent = parse_public_key()
    payload = json.dumps(
        {"userName": username, "password": password},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    key_size = (modulus.bit_length() + 7) // 8
    padding_len = key_size - len(payload) - 3
    if padding_len < 8:
        raise RuntimeError("拉卡拉登录 payload 过长")
    padding = bytearray()
    while len(padding) < padding_len:
        padding.extend(b for b in os.urandom(padding_len - len(padding)) if b)
    encoded = b"\x00\x02" + bytes(padding) + b"\x00" + payload
    encrypted = pow(int.from_bytes(encoded, "big"), exponent, modulus).to_bytes(key_size, "big")
    return base64.b64encode(encrypted).decode("ascii")


def decode_jwt_payload(token: str) -> dict[str, Any]:
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        parsed = json.loads(base64.urlsafe_b64decode(part.encode()).decode("utf-8"))
        return dict(parsed) if isinstance(parsed, dict) else {}
    except Exception:
        return {}


class LakalaClient:
    def __init__(self, node: dict[str, Any]):
        self.portal_url = (node.get("portal_url") or "https://xls.lakala.com").rstrip("/")
        self.api_base = (node.get("api_base") or f"{self.portal_url}/oms").rstrip("/")
        self.username = node.get("username") or ""
        self.password = node.get("password") or ""
        self.access_token = node.get("access_token") or ""
        self.refresh_token = node.get("refresh_token") or ""
        self.token_expires_at = node.get("token_expires_at") or ""

    def login(self) -> dict[str, Any]:
        if not self.username or not self.password:
            if self.access_token:
                return {"access_token": self.access_token, "token_type": "Bearer"}
            raise RuntimeError("没有账号密码，也没有可用 access_token")
        token = rsa_encrypt_password(self.username, self.password)
        payload = {
            "grant_type": "xpassword",
            "client_id": "B2B_Web",
            "client_secret": "abc123",
            "token": token,
        }
        data = self._post_form(f"{self.portal_url}/auth/connect/token", payload)
        self.access_token = data["access_token"]
        self.refresh_token = data.get("refresh_token") or self.refresh_token
        return data

    def _post_form(self, url: str, payload: dict[str, Any]) -> dict[str, Any]:
        body = parse.urlencode(payload).encode("utf-8")
        req = request.Request(
            url,
            method="POST",
            data=body,
            headers={
                "User-Agent": "Mozilla/5.0",
                "Accept": "application/json, text/plain, */*",
                "Content-Type": "application/x-www-form-urlencoded",
                "Referer": f"{self.portal_url}/admin/index-lkl.html",
            },
        )
        data = self._read_json(req, 30)
        return dict(data) if isinstance(data, dict) else {}

    def get_json(self, path: str, params: dict[str, Any], timeout: int = 45) -> Any:
        if not self.access_token:
            self.login()
        query = parse.urlencode(
            {k: v for k, v in params.items() if v not in (None, "")}, doseq=True
        )
        url = path if path.startswith("http") else f"{self.api_base}{path}"
        if query:
            url += ("&" if "?" in url else "?") + query
        raw = self._authorized_request_bytes(
            url,
            "application/json, text/javascript, */*; q=0.01",
            timeout,
            allow_reauth=True,
        )
        text = raw.decode("utf-8", errors="ignore")
        try:
            return json.loads(text)
        except Exception as exc:
            raise RuntimeError(f"接口返回不是 JSON: {text[:300]}") from exc

    def get_bytes(self, path: str, params: dict[str, Any], timeout: int = 180) -> bytes:
        if not self.access_token:
            self.login()
        query = parse.urlencode(
            {k: v for k, v in params.items() if v not in (None, "")}, doseq=True
        )
        url = path if path.startswith("http") else f"{self.api_base}{path}"
        if query:
            url += ("&" if "?" in url else "?") + query
        return self._authorized_request_bytes(
            url,
            "text/csv, application/octet-stream, */*",
            timeout,
            allow_reauth=True,
        )

    def _authorized_request_bytes(
        self, url: str, accept: str, timeout: int, *, allow_reauth: bool = True
    ) -> bytes:
        headers = {
            "User-Agent": "Mozilla/5.0",
            "Accept": accept,
            "Authorization": f"Bearer {self.access_token}",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": f"{self.portal_url}/admin/index-lkl.html",
        }
        req = request.Request(url, headers=headers)
        try:
            _status, _headers, raw = urlopen_with_retry(
                req,
                timeout=timeout,
                context=SSL_CONTEXT,
                max_retries=max(0, NETWORK_RETRIES - 1),
                base_backoff=NETWORK_RETRY_SLEEP_SECONDS,
                retryable_statuses=RETRYABLE_HTTP_STATUS,
                raise_for_http_error=True,
            )
            return raw
        except error.HTTPError as exc:
            if exc.code == 401 and allow_reauth and self.username and self.password:
                log("  ⚠ 拉卡拉令牌已失效（HTTP 401），自动重新登录并重试当前请求...")
                self.access_token = ""
                self.login()
                return self._authorized_request_bytes(
                    url, accept, timeout, allow_reauth=False
                )
            raw = exc.read() if hasattr(exc, "read") else b""
            text = raw.decode("utf-8", errors="ignore")
            raise RuntimeError(f"HTTP {exc.code}: {text[:300]}") from exc
        except Exception as exc:
            raise RuntimeError(f"请求失败: {exc}") from exc

    def _read_response_bytes(self, req: request.Request, timeout: int) -> bytes:
        try:
            _status, _headers, raw = urlopen_with_retry(
                req,
                timeout=timeout,
                context=SSL_CONTEXT,
                max_retries=max(0, NETWORK_RETRIES - 1),
                base_backoff=NETWORK_RETRY_SLEEP_SECONDS,
                retryable_statuses=RETRYABLE_HTTP_STATUS,
                raise_for_http_error=True,
            )
            return raw
        except error.HTTPError as exc:
            raw = exc.read() if hasattr(exc, "read") else b""
            text = raw.decode("utf-8", errors="ignore")
            raise RuntimeError(f"HTTP {exc.code}: {text[:300]}") from exc
        except Exception as exc:
            raise RuntimeError(f"请求失败: {exc}") from exc

    def _read_json(self, req: request.Request, timeout: int) -> Any:
        raw = self._read_response_bytes(req, timeout)
        text = raw.decode("utf-8", errors="ignore")
        try:
            return json.loads(text)
        except Exception as exc:
            raise RuntimeError(f"接口返回不是 JSON: {text[:300]}") from exc


def payload_rows(payload: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if isinstance(payload, list):
        return payload, {"total": len(payload), "fetched": len(payload), "payload_type": "list"}
    if not isinstance(payload, dict):
        return (
            [{"value": payload}],
            {"total": 1, "fetched": 1, "payload_type": type(payload).__name__},
        )
    for key in ("set", "data", "value"):
        rows = payload.get(key)
        if isinstance(rows, list):
            raw_total = (payload.get("paging") or {}).get("total")
            parsed_total = int(raw_total) if raw_total not in (None, "") else None
            return rows, {"total": parsed_total, "fetched": len(rows)}
        if isinstance(rows, dict):
            return [rows], {"total": 1, "fetched": 1}
    return [payload], {"total": 1, "fetched": 1}


def stream_pages(
    client: LakalaClient,
    path: str,
    params: dict[str, Any],
    label: str,
    page_size: int,
    on_rows: Callable[[list[dict[str, Any]]], None],
    max_pages: int = 0,
) -> dict[str, Any]:
    fetched = 0
    page = 0
    total: int | None = None
    has_explicit_total = False
    seen_fps: set[str] = set()
    eff_max_pages = max_pages if max_pages > 0 else DEFAULT_MAX_PAGES
    truncated = False
    truncate_reason = ""
    while True:
        page_params = dict(params)
        page_params.update({
            "pageSize": page_size,
            "pageNumber": page,
            "pageIndex": page,
            "_": int(time.time() * 1000),
        })
        payload = client.get_json(path, page_params)
        page_rows, page_meta = payload_rows(payload)
        if page == 0:
            if page_meta.get("total") is not None:
                total = int(page_meta["total"])
                has_explicit_total = True
                log(f"  {label}: 预计 {total} 行")
            else:
                log(f"  {label}: 接口未返回 total，按满页续翻直到空页/短页")
        if not page_rows:
            break
        fp = page_fingerprint_sha256(page_rows)
        if fp in seen_fps:
            truncated = True
            truncate_reason = "duplicate_page"
            log(f"  ⚠ {label}: 第 {page + 1} 页与前页完全重复，已熔断停止翻页")
            break
        seen_fps.add(fp)
        on_rows(page_rows)
        fetched += len(page_rows)
        if has_explicit_total and total is not None and fetched >= total:
            break
        if not has_explicit_total and len(page_rows) < page_size:
            break
        page += 1
        if page >= eff_max_pages:
            truncated = True
            truncate_reason = f"max_pages={eff_max_pages}"
            log(f"  ⚠ {label}: 达到安全翻页上限 {eff_max_pages} 页，已停止翻页")
            break
        time.sleep(0.05)
    log(f"  {label}: 已抓 {fetched} 行")
    return {
        "total": total if has_explicit_total and total is not None else fetched,
        "fetched": fetched,
        "truncated": truncated,
        "truncate_reason": truncate_reason,
    }


def discover_context(
    client: LakalaClient, node: dict[str, Any], token_payload: dict[str, Any]
) -> dict[str, list[dict[str, Any]] | dict[str, Any]]:
    context: dict[str, list[dict[str, Any]] | dict[str, Any]] = {}
    user_id = node.get("user_id") or token_payload.get("sub") or ""
    if user_id:
        try:
            user_info = client.get_json(
                "/api/aggregate/user/user-info", {"userId": user_id}, timeout=20
            )
            if isinstance(user_info, dict):
                context["user_info"] = user_info
                node.setdefault("user_id", user_id)
                if not node.get("area_id") and user_info.get("locatedAreaId"):
                    node["area_id"] = user_info["locatedAreaId"]
                if not node.get("area_name") and user_info.get("locatedAreaName"):
                    node["area_name"] = user_info["locatedAreaName"]
        except Exception as exc:
            log(f"  ⚠ 用户上下文抓取失败: {exc}")
        try:
            shops_payload = client.get_json(
                "/api/shop/shop-view/shop-owner/get-shops-by-user", {"userId": user_id}, timeout=20
            )
            shops, _ = payload_rows(shops_payload)
            context["user_shops"] = shops
            if shops and not node.get("shop_ids"):
                node["shop_ids"] = [safe_str(item.get("id")) for item in shops if item.get("id")]
            if shops and not node.get("shop_names"):
                node["shop_names"] = [
                    safe_str(item.get("name")) for item in shops if item.get("name")
                ]
            if shops and not node.get("warehouse_ids"):
                node["warehouse_ids"] = [
                    safe_str(item.get("warehouseId")) for item in shops if item.get("warehouseId")
                ]
            if shops and not node.get("warehouse_names"):
                node["warehouse_names"] = [
                    safe_str(item.get("warehouseName"))
                    for item in shops
                    if item.get("warehouseName")
                ]
        except Exception as exc:
            log(f"  ⚠ 用户店铺抓取失败: {exc}")
    if not node.get("area_id"):
        raise RuntimeError("无法自动识别 area_id，请在 lakala.area_id 中手工指定")
    if not node.get("shop_ids"):
        raise RuntimeError("无法自动识别 shop_ids，请在 lakala.shop_ids 中手工指定")
    return context


def sales_date_window(days: int) -> tuple[str, str]:
    end = now_cst()
    start = end - timedelta(days=max(days, 1) - 1)
    return start.strftime("%Y-%m-%d 00:00:00"), end.strftime("%Y-%m-%d 23:59:59")


def page_size_for(node: dict[str, Any], dry_run: bool, table: str) -> int:
    configured = int(node.get("page_size") or OTHER_PAGE_SIZE_CAP)
    cap = DRY_RUN_PAGE_SIZE_CAP if dry_run else (
        SALES_PAGE_SIZE_CAP if table == "sales" else OTHER_PAGE_SIZE_CAP
    )
    return max(1, min(configured, cap))


def write_small_raw_table(
    dirs: dict[str, Path], stamp: str, key: str, rows: list[dict[str, Any]]
) -> tuple[int, Path, Path]:
    writer = RawTableWriter(dirs["raw"], key, stamp)
    try:
        writer.write_rows(rows)
    finally:
        writer.close()
    return writer.count, writer.json_path, writer.csv_path


def stream_raw_table(
    client: LakalaClient,
    dirs: dict[str, Path],
    stamp: str,
    key: str,
    label: str,
    path: str,
    params: dict[str, Any],
    page_size: int,
    max_pages: int,
    standard_writer: StandardTableWriter | None = None,
    normalizer: Callable[[list[dict[str, Any]]], list[dict[str, Any]]] | None = None,
) -> tuple[int, Path, Path, dict[str, Any]]:
    writer = RawTableWriter(dirs["raw"], key, stamp)

    def on_rows(rows: list[dict[str, Any]]) -> None:
        writer.write_rows(rows)
        if standard_writer and normalizer:
            standard_writer.write_rows(normalizer(rows))

    try:
        meta = stream_pages(client, path, params, label, page_size, on_rows, max_pages=max_pages)
    finally:
        writer.close()
    return writer.count, writer.json_path, writer.csv_path, meta


def extra_table_specs(area_id: str) -> list[tuple[str, str, str, dict[str, Any]]]:
    return [
        ("categories", "商品品类", "/api/tproduct/category/list", {"areaId": area_id}),
        ("brands", "品牌", "/api/tproduct/brand/list", {"areaId": area_id}),
        ("products", "商品SPU/SKU", "/api/tproduct/product/list", {"areaId": area_id}),
        ("shops", "店铺", "/api/shop/list", {"areaId": area_id}),
        ("warehouses", "仓库", "/store/api/store/warehouse/warehouselist", {}),
        ("suppliers", "供应商", "/store/api/store/supplier/list", {}),
        ("wareowners", "货主", "/store/api/store/wareowner/list", {}),
    ]


def csv_text_and_rows(data: bytes) -> tuple[str, int]:
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = data.decode("utf-8", errors="replace")
    rows = list(csv.reader(text.splitlines()))
    return text, max(len(rows) - 1, 0)


def export_sales_summary(
    client: LakalaClient, node: dict[str, Any], data_dir: Path
) -> tuple[int, Path]:
    params = {
        "pageSize": int(node.get("sales_summary_page_size") or 20000),
        "pageNumber": 0,
        "pageIndex": 0,
        "areaId": node["area_id"],
    }
    data = client.get_bytes("/api/olap/sales-summary/export", params, timeout=240)
    text, count = csv_text_and_rows(data)
    path = data_dir / "sales_summary.csv"
    path.write_text(text, encoding="utf-8-sig")
    return count, path


def normalize_sales(orders: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for order in orders:
        items = order.get("salesOrderItems") or [{}]
        for item in items:
            raw_amt = first_value(item, "actualTotalPrice", "payAmount", "totalPrice")
            has_amt = raw_amt not in (None, "")
            amount = safe_float(raw_amt) / 100 if has_amt else None
            raw_cost = item.get("totalCost")
            has_cost = raw_cost not in (None, "")
            cost_amount = safe_float(raw_cost) / 100 if has_cost else None
            qty = item.get("quantity")
            qty_num = safe_float(qty) if qty not in (None, "") else 0.0
            row = {
                "order_id": order.get("id"),
                "order_date": order.get("creationTime"),
                "store_id": order.get("customerId"),
                "store_name": order.get("customerName"),
                "sku_id": first_value(item, "skuId", "skuCode"),
                "sku_name": first_value(item, "skuName", "productName", "saleMenuItemTitle"),
                "category": first_value(item, "categoryName", "categoryId"),
                "brand": first_value(item, "brandName", "wareOwnerName", "wareOwnerMerchantNo"),
                "quantity": fmt_num(qty),
                "unit_price": money_yuan(first_value(item, "actualUnitPrice", "price")),
                "cost_price": (
                    fmt_num(cost_amount / qty_num)
                    if (cost_amount is not None and qty_num)
                    else ""
                ),
                "amount": fmt_num(amount) if amount is not None else "",
                "cost_amount": fmt_num(cost_amount) if cost_amount is not None else "",
                "gross_profit": (
                    fmt_num(amount - cost_amount)
                    if (amount is not None and cost_amount is not None)
                    else ""
                ),
                "display_unit_price": money_yuan(
                    first_value(item, "unitPrice", "orgPrice", "price")
                ),
                "display_amount": money_yuan(first_value(item, "totalPrice", "orgAmount")),
                "net_unit_price": money_yuan(
                    first_value(item, "actualUnitPrice", "payAmount", "unitPrice")
                ),
                "net_amount": money_yuan(
                    first_value(item, "actualTotalPrice", "payAmount", "totalPrice")
                ),
                "discount_amount": money_yuan(item.get("totalDiscount")),
                "line_refund_amount": money_yuan(item.get("refundAmount")),
                "line_refund_quantity": fmt_num(item.get("refundedQuantity")),
                "order_product_amount": money_yuan(order.get("productTotalPrice")),
                "order_net_amount": money_yuan(order.get("actualTotalPrice")),
                "order_discount_amount": money_yuan(order.get("totalDiscount")),
                "order_refund_amount": money_yuan(
                    first_value(order, "refundAmount", "actualRefundAmount")
                ),
                "order_paid_amount": money_yuan(order.get("payAmount")),
                "order_status_code": order.get("orderStatus"),
                "payment_channel_code": order.get("paymentChannel"),
                "shop_id": order.get("shopId"),
                "shop_name": order.get("shopName"),
                "sku_code": item.get("skuCode"),
                "barcode": first_value(item, "barcode", "mainBarcode"),
                "sale_unit": first_value(item, "salesUnit", "mainUnit"),
                "unit_conversion": fmt_num(item.get("unitChangeRatio")),
                "delivery_cost": "",
                "promotion_cost": money_yuan(item.get("totalDiscount")),
                "origin_order_no": first_value(order, "dataNumber", "orderNo"),
                "salesman_id": first_value(order, "staff1Id", "promotorId"),
                "salesman_name": first_value(order, "staff1Name", "promotorName", "creatorName"),
                "deliver_id": first_value(order, "driverId"),
                "deliver_name": first_value(order, "driverName"),
                "business_attr": first_value(order, "orderStatus"),
                "business_attr_name": "",
                "area_id": order.get("areaId"),
                "area_name": order.get("blockName"),
                "store_group": order.get("shopName"),
                "store_grade": "",
                "settle_method": order.get("paymentChannel"),
                "bill_from": first_value(order, "source", "productType"),
                "dept_name": "",
                "order_note": first_value(order, "customerRemark", "staffRemark"),
                # 收件人姓名与手机号属于个人隐私 PII，不落标准销售表
                "contact_name": "",
                "contact_tel": "",
                "submit_time": order.get("creationTime"),
                "approve_time": order.get("paidTime"),
                "stock_time": order.get("outingTime"),
                "sign_time": order.get("deliveryTime"),
                "settle_time": "",
                "complete_time": order.get("completionTime"),
                "return_amount": money_yuan(item.get("refundAmount")),
                "return_quantity": fmt_num(item.get("refundedQuantity")),
                "sign_diff_amount": "",
                "sign_diff_quantity": "",
                "source_system": "lakala",
                "source_table": "sales_orders",
                "account_set": "",
                "return_source": "salesOrderItems.refundAmount/refundedQuantity",
                "data_confidence": "verified",
            }
            out.append({key: safe_str(row.get(key)) for key in SALES_COLUMNS})
    return out


def _parse_ymd(raw: Any) -> str:
    text = safe_str(raw)
    if not text or text.lower() in ("0", "0.0", "00000000", "0000-00-00", "none", "null", "-", "—"):
        return ""
    if text.endswith(".0") and text[:-2].isdigit():
        text = text[:-2]
    head = text.split("T", 1)[0].split(" ", 1)[0].strip()
    if len(head) == 8 and head.isdigit():
        cand = f"{head[:4]}-{head[4:6]}-{head[6:8]}"
    else:
        sep = "/" if "/" in head else ("." if "." in head else "-")
        parts = head.split(sep)
        if len(parts) == 3 and all(p.isdigit() for p in parts) and len(parts[0]) == 4:
            cand = f"{int(parts[0]):04d}-{int(parts[1]):02d}-{int(parts[2]):02d}"
        else:
            return ""
    try:
        dt = datetime.strptime(cand, "%Y-%m-%d")
    except ValueError:
        return ""
    if dt.year < 1990 or dt.year > 2100:
        return ""
    return cand


def normalize_inventory(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for item in rows:
        qty = safe_float(item.get("qty"))
        total = safe_float(item.get("amount"))
        raw_prod = (
            first_value(item, "displayProductionDate", "productionDate", "productionSn")
            or item.get("x14")
        )
        prod_iso = _parse_ymd(raw_prod)
        raw_prod_clean = safe_str(raw_prod)
        if raw_prod_clean.lower() in ("0", "0.0", "00000000", "0000-00-00", "none", "null"):
            raw_prod_clean = ""
        exp_days_raw = item.get("expirationDays")
        exp_days_num = (
            clean_erp_number(exp_days_raw, default=None) if exp_days_raw not in (None, "") else None
        )
        exp_days_int = (
            round(exp_days_num)
            if exp_days_num is not None and 1 <= exp_days_num <= 3650
            else None
        )
        explicit_exp = _parse_ymd(first_value(item, "expireDate", "expiryDate", "expirationDate"))
        if explicit_exp:
            expiry_date = explicit_exp
        elif prod_iso and exp_days_int is not None:
            expiry_date = (
                datetime.strptime(prod_iso, "%Y-%m-%d") + timedelta(days=exp_days_int)
            ).strftime("%Y-%m-%d")
        else:
            expiry_date = ""
        row = {
            "sku_id": first_value(item, "skuId", "skuCode"),
            "sku_name": first_value(item, "skuName", "spuName"),
            "category": first_value(item, "categoryName", "categoryId"),
            "brand": first_value(item, "wareOwnerName", "wareOwnerNo"),
            "quantity": fmt_num(qty),
            "unit_cost": fmt_num(total / qty) if qty else "",
            "total_value": fmt_num(total),
            "usable_quantity": fmt_num(item.get("usableQty")),
            "occupied_quantity": fmt_num(item.get("unReviewQty")),
            "sku_code": item.get("skuCode"),
            "barcode": first_value(item, "barcode", "barcode1", "barcode2", "mainBarcode"),
            "unit_conversion": unit_conversion_text(item),
            "production_date": prod_iso or raw_prod_clean,
            "expiry_date": expiry_date,
            "expiration_days": str(exp_days_int) if exp_days_int is not None else "",
            "last_sale_date": "",
            "avg_daily_sales": "",
            "days_of_stock": "",
            "warehouse": first_value(item, "warehouseName", "warehouseCode"),
            "warehouse_area": named_value(
                first_value(item, "wareField", "wareFieldCode"), "name", "code", "id"
            ),
            "warehouse_position": first_value(item, "warePositionCode", "recommendPositionCode"),
            "supplier_name": item.get("supplierName"),
            "ware_owner_name": item.get("wareOwnerName"),
            "batch_no": item.get("batchNo"),
            "stock_basis": "lakala_inventory_detail",
            "stocktake_at": "",
            "unit_basis": "source_unit",
            "data_confidence": "verified",
        }
        out.append({key: safe_str(row.get(key)) for key in INVENTORY_COLUMNS})
    return out


def normalize_stores(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for item in rows:
        detail = (item.get("customerDetails") or [{}])[0] or {}
        area = first_value(item, "areaName", "blockName", "district")
        address = " ".join(
            safe_str(detail.get(k)).strip()
            for k in ("province", "city", "district", "street", "address")
            if detail.get(k)
        )
        row = {
            "store_id": item.get("id"),
            "store_name": item.get("name"),
            "customer_code": first_value(item, "code", "_code", "tempCode"),
            "area": area,
            "store_type": item.get("customerType"),
            "tier": first_value(item, "customerLevel", "x8"),
            "salesperson": first_value(item, "staffName1", "staffName2"),
            "staff_phone": "",
            "contact_phone": "",
            "address": "",
            "status": item.get("status"),
            "monthly_target": "",
        }
        if address and not row["area"]:
            row["area"] = address
        out.append({key: safe_str(row.get(key)) for key in STORES_COLUMNS})
    return out


def field_coverage(rows: list[dict[str, Any]], fields: list[str]) -> dict[str, int]:
    return {field: sum(1 for row in rows if safe_str(row.get(field)).strip()) for field in fields}


def row_count_summary(
    raw_counts: dict[str, int], standard_counts: dict[str, int], meta: dict[str, Any]
) -> dict[str, Any]:
    sales_order_headers = int(raw_counts.get("sales_orders") or 0)
    sales_line_items = int(standard_counts.get("sales") or 0)
    raw_fetched = sum(int(value or 0) for value in raw_counts.values())
    raw_expected = 0
    for key, fetched in raw_counts.items():
        meta_key = "sales" if key == "sales_orders" else key
        table_meta = meta.get(meta_key) or {}
        raw_expected += int(table_meta.get("total") or fetched or 0)
    return {
        "business_raw_total_rows": raw_fetched,
        "business_raw_fetched_rows": raw_fetched,
        "business_raw_expected_rows": raw_expected,
        "standard_csv_total_rows": sum(int(value or 0) for value in standard_counts.values()),
        "sales_order_header_rows": sales_order_headers,
        "sales_line_item_rows": sales_line_items,
        "inventory_raw_rows": int(raw_counts.get("inventory") or 0),
        "stores_raw_rows": int(raw_counts.get("stores") or 0),
        "sales_expansion_ratio": (
            round(sales_line_items / sales_order_headers, 4) if sales_order_headers else 0
        ),
        "counting_basis": {
            "raw_rows": "拉卡拉接口原始表行数；sales_orders 是销售订单头",
            "standard_rows.sales": (
                "标准 sales.csv 是销售订单商品明细，一张订单会按 salesOrderItems 展开成多行"
            ),
            "business_raw_total_rows": "本次实际落盘的原始业务表合计行数",
            "business_raw_expected_rows": (
                "接口返回的预计原始业务表总行数；dry-run 或限页运行时会大于已落盘行数"
            ),
        },
    }


def build_contract_check(
    raw_counts: dict[str, int],
    standard_counts: dict[str, int],
    field_coverage_by_table: dict[str, dict[str, int]],
    counting_basis: dict[str, Any],
    dry_run: bool,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    blocking_errors: list[str] = []
    warnings: list[str] = []
    required_raw = {"sales": "sales_orders", "inventory": "inventory", "stores": "stores"}

    for table in ("sales", "inventory", "stores"):
        if int(standard_counts.get(table) or 0) <= 0:
            blocking_errors.append(f"{table} 标准表为空")
        raw_key = required_raw[table]
        if int(raw_counts.get(raw_key) or 0) <= 0:
            blocking_errors.append(f"{table} 原始业务表为空")
        table_meta = (meta or {}).get(table) or {}
        if not dry_run and table_meta.get("truncated"):
            blocking_errors.append(
                f"{table} 分页未拉全或触发熔断（"
                f"{table_meta.get('truncate_reason') or 'truncated'}）："
                f"已抓 {table_meta.get('fetched')}/{table_meta.get('total')}"
            )
        coverage = field_coverage_by_table.get(table) or {}
        for field in KEY_FIELDS[table]:
            if field not in coverage:
                continue
            count = int(coverage.get(field) or 0)
            if count <= 0:
                blocking_errors.append(f"{table}.{field} 关键字段为空")
            elif count < int(standard_counts.get(table) or 0):
                warnings.append(f"{table}.{field} 覆盖不完整: {count}/{standard_counts.get(table)}")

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
        field_coverage_by_table,
        standard_counts,
        contract_status=status,
        source_system="lakala",
    )
    metric_support = build_metric_support(fact_support, contract_status=status)

    return {
        "contract_version": CONTRACT_VERSION,
        "contract_status": status,
        "blocking_errors": sorted(set(blocking_errors)),
        "warnings": sorted(set(warnings)),
        "field_coverage": field_coverage_by_table,
        "fact_support": fact_support,
        "metric_support": metric_support,
        "counting_basis": counting_basis,
        "llm_allowed_scopes": scopes,
        "lobster_refusal_template": {
            "line1": "当前拉卡拉云掌柜数据未通过数据契约校验，不能输出经营结论。",
            "line2": "已发现的问题是：{失败规则}。",
            "line3": "下一步请先补：{配置/字段/样本/人工对账项}。",
            "line4": "在修复前，我只能做数据治理建议，不能判断销售、利润、库存或客户经营表现。",
        },
    }


def build_report(
    raw_counts: dict[str, int],
    standard_writers: dict[str, StandardTableWriter],
    meta: dict[str, Any],
    dry_run: bool,
    token_payload: dict[str, Any],
) -> dict[str, Any]:
    standard_counts = {key: writer.count for key, writer in standard_writers.items()}
    field_coverage = {
        key: dict(getattr(writer, "coverage", {}) or {})
        for key, writer in standard_writers.items()
    }
    counting_basis = row_count_summary(raw_counts, standard_counts, meta)
    contract_check = build_contract_check(
        raw_counts,
        standard_counts,
        field_coverage,
        counting_basis["counting_basis"],
        dry_run,
        meta=meta,
    )
    return {
        "data_source": "lakala",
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
        "captured_at_cst": now_cst().isoformat(timespec="seconds"),
        "dry_run": dry_run,
        "token_exp": token_payload.get("exp"),
        "raw_rows": raw_counts,
        "standard_rows": standard_counts,
        "row_count_summary": counting_basis,
        "business_tables": sorted(raw_counts.keys()),
        "fetch_meta": meta,
        "quality_summary": {
            "field_coverage": field_coverage,
            "fact_support": contract_check["fact_support"],
            "metric_support": contract_check["metric_support"],
            "contract_status": contract_check["contract_status"],
            "llm_allowed_scopes": contract_check["llm_allowed_scopes"],
        },
    }


def run(
    config_path: Path,
    data_dir: Path,
    dry_run: bool,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict[str, Any]:
    cfg = load_config(config_path)
    node = cfg["lakala"]
    portal_url = str(node.get("portal_url") or "https://xls.lakala.com").strip()
    validate_http_url(portal_url, allowed_hosts=("lakala.com",), allow_http=False)
    dirs = ensure_dirs(data_dir)
    stamp = now_cst().strftime("%Y%m%d_%H%M%S")
    client = LakalaClient(node)
    login_data = client.login()
    token_payload = decode_jwt_payload(login_data.get("access_token") or client.access_token)
    log("✓ 拉卡拉云掌柜登录成功")

    raw_counts: dict[str, int] = {}
    raw_files = {}
    raw_csv_files = {}
    official_counts: dict[str, int] = {}
    official_files = {}
    meta: dict[str, dict[str, Any]] = {}
    context = discover_context(client, node, token_payload)
    for key, value in context.items():
        rows = value if isinstance(value, list) else [value]
        count, raw_path, csv_path = write_small_raw_table(dirs, stamp, key, rows)
        raw_counts[key] = count
        raw_files[key] = raw_path
        raw_csv_files[key] = csv_path
        meta[key] = {"total": count, "fetched": count, "source": "context"}

    standard_writers = {
        "sales": StandardTableWriter(
            data_dir / "sales.csv", SALES_COLUMNS, KEY_FIELDS["sales"], not dry_run
        ),
        "inventory": StandardTableWriter(
            data_dir / "inventory.csv", INVENTORY_COLUMNS, KEY_FIELDS["inventory"], not dry_run
        ),
        "stores": StandardTableWriter(
            data_dir / "stores.csv", STORES_COLUMNS, KEY_FIELDS["stores"], not dry_run
        ),
    }
    succeeded = False
    try:
        sales_page_size = page_size_for(node, dry_run, "sales")
        other_page_size = page_size_for(node, dry_run, "other")
        log(f"  分页大小: 销售 {sales_page_size} / 其他 {other_page_size}")

        win_start, win_end = sales_date_window(
            int(node.get("fetch_days") or cfg.get("fetch_days") or 30)
        )
        if start_date:
            win_start = f"{start_date[:10]} 00:00:00"
        if end_date:
            win_end = f"{end_date[:10]} 23:59:59"
        count, raw_path, csv_path, meta["sales"] = stream_raw_table(
            client,
            dirs,
            stamp,
            "sales_orders",
            "销售订单",
            "/api/order/list",
            {
                "ShopIds": ",".join(str(x) for x in node.get("shop_ids") or []),
                "StartCreateDate": win_start,
                "EndCreateDate": win_end,
            },
            sales_page_size,
            max_pages=1 if dry_run else int(node.get("sales_max_pages") or 0),
            standard_writer=standard_writers["sales"],
            normalizer=normalize_sales,
        )
        raw_counts["sales_orders"] = count
        raw_files["sales_orders"] = raw_path
        raw_csv_files["sales_orders"] = csv_path
        meta["sales"]["date_window"] = {"start": win_start, "end": win_end}

        inventory_params = {"QtyType": 1 if node.get("positive_inventory_only", True) else ""}
        warehouse_ids = node.get("warehouse_ids") or []
        if len(warehouse_ids) == 1:
            inventory_params["WarehouseId"] = warehouse_ids[0]
        count, raw_path, csv_path, meta["inventory"] = stream_raw_table(
            client,
            dirs,
            stamp,
            "inventory",
            "库存明细",
            "/store/api/store/warestore/warestoreitemlist",
            inventory_params,
            other_page_size,
            max_pages=1 if dry_run else int(node.get("inventory_max_pages") or 0),
            standard_writer=standard_writers["inventory"],
            normalizer=normalize_inventory,
        )
        raw_counts["inventory"] = count
        raw_files["inventory"] = raw_path
        raw_csv_files["inventory"] = csv_path

        count, raw_path, csv_path, meta["stores"] = stream_raw_table(
            client,
            dirs,
            stamp,
            "stores",
            "区域客户",
            "/api/customer/customer/list",
            {"areaId": node["area_id"]},
            other_page_size,
            max_pages=1 if dry_run else int(node.get("stores_max_pages") or 0),
            standard_writer=standard_writers["stores"],
            normalizer=normalize_stores,
        )
        raw_counts["stores"] = count
        raw_files["stores"] = raw_path
        raw_csv_files["stores"] = csv_path

        for key, label, path, params in extra_table_specs(node["area_id"]):
            try:
                count, raw_path, csv_path, table_meta = stream_raw_table(
                    client,
                    dirs,
                    stamp,
                    key,
                    label,
                    path,
                    params,
                    other_page_size,
                    max_pages=1 if dry_run else int(node.get("extra_max_pages") or 0),
                )
                raw_counts[key] = count
                raw_files[key] = raw_path
                raw_csv_files[key] = csv_path
                meta[key] = table_meta
            except Exception as exc:
                raw_counts[key] = 0
                meta[key] = {"total": 0, "fetched": 0, "error": str(exc)}
                log(f"  ⚠ {label}: 抓取失败，已跳过: {exc}")

        if not dry_run:
            try:
                summary_count, summary_path = export_sales_summary(client, node, data_dir)
                official_counts["sales_summary"] = summary_count
                official_files["sales_summary"] = summary_path
                log(f"  销售综合报表: 已导出 {summary_count} 行")
            except Exception as exc:
                official_counts["sales_summary"] = 0
                log(f"  ⚠ 销售综合报表导出失败，已跳过: {exc}")
        any_core_truncated = (not dry_run) and any(
            bool((meta.get(k) or {}).get("truncated")) for k in ("sales", "inventory", "stores")
        )
        succeeded = not any_core_truncated
    finally:
        for writer in standard_writers.values():
            writer.close(commit=succeeded)

    report = build_report(raw_counts, standard_writers, meta, dry_run, token_payload)
    report["raw_files"] = {key: str(path) for key, path in raw_files.items()}
    report["raw_csv_files"] = {key: str(path) for key, path in raw_csv_files.items()}
    report["official_rows"] = official_counts
    report["official_files"] = {key: str(path) for key, path in official_files.items()}
    contract_path = dirs["reports"] / "lakala_contract_check.json"
    json_dump(contract_path, report["contract_check"])
    report["contract_check_file"] = str(contract_path)
    counts = report["row_count_summary"]
    raw_label = (
        f"原始业务表预计 {counts['business_raw_expected_rows']} 行，"
        f"已落盘 {counts['business_raw_fetched_rows']} 行"
        if counts["business_raw_expected_rows"] != counts["business_raw_fetched_rows"]
        else f"原始业务表合计 {counts['business_raw_fetched_rows']} 行"
    )
    log(
        "✓ 行数口径: "
        f"{raw_label}；"
        f"销售订单头 {counts['sales_order_header_rows']} 行；"
        f"标准 sales.csv 商品明细 {counts['sales_line_item_rows']} 行"
    )
    report_path = dirs["reports"] / "lakala_refresh_summary.json"
    json_dump(report_path, report)
    log(f"✓ 报告已写入: {report_path}")
    if dry_run:
        log("dry-run 完成：已验证登录和三类接口，未写标准 CSV")
    else:
        (data_dir / ".last_refresh").write_text(
            now_cst().isoformat(timespec="seconds"), encoding="utf-8"
        )
        log(f"✓ 标准 CSV 已写入: {data_dir}")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="拉卡拉云掌柜自动抓取")
    parser.add_argument(
        "--config", default=str(CONFIG_FILE), help="配置文件路径，默认 ~/.dealer-data/config.json"
    )
    parser.add_argument("--data-dir", default=str(DATA_DIR), help="输出目录，默认 ~/.dealer-data")
    parser.add_argument("--start-date", default="", help="抓取开始日期（YYYY-MM-DD）")
    parser.add_argument("--end-date", default="", help="抓取结束日期（YYYY-MM-DD）")
    parser.add_argument(
        "--dry-run", action="store_true", help="只抓每类第一页并写报告，不写标准 CSV"
    )
    args = parser.parse_args(argv)

    try:
        report = run(
            Path(args.config).expanduser(),
            Path(args.data_dir).expanduser(),
            args.dry_run,
            start_date=args.start_date.strip() or None,
            end_date=args.end_date.strip() or None,
        )
    except Exception as exc:
        print(f"拉卡拉抓取失败: {exc}", file=sys.stderr)
        return 1

    missing = [
        kind
        for kind in ("sales", "inventory", "stores")
        if report["standard_rows"].get(kind, 0) <= 0
    ]
    if missing:
        print(f"拉卡拉抓取不完整，缺少: {', '.join(missing)}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
