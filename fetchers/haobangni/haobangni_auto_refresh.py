#!/usr/bin/env python3
"""好帮你 D 系列（浙江奋德软件 ERP）只读自动抓取脚本。

支持两种使用方式：
1. 集成于「啄客AI（商贸Bot）」一键抓取并入库：
   `uv run smb fetch run haobangni --tenant default --host <好帮你地址> --days 30`
   （支持中文别名：`好帮你`、`好帮你D系列`、`奋德`；终端无回显输密码或走 `--creds-stdin`）
2. 经销商本机独立运行（纯 Python 3 标准库、零第三方依赖）：
   `python3 haobangni_auto_refresh.py`
   运行后按提示输入好帮你系统地址、账号、密码（无回显），自动登录并拉取标准 CSV 到输出目录。

严格只读与安全边界：
- 仅调用固定的认证接口（`/api/auth/login`、`/api/auth/refresh`）与经只读守卫放行的报表/查询接口；
- 每次业务请求均经过 `assert_readonly_request()` 校验（禁 PUT/PATCH/DELETE 与写操作关键词、禁云元数据 IP）；
- 明文密码仅驻内存（前端同等 SHA-1 摘要提交），绝不落盘、绝不写入命令行参数或日志；
- 严格跳过客户联系人、联系电话、地址、银行账号、税号等个人隐私（PII）字段；
- 核心 3 表（`sales.csv`、`inventory.csv`、`stores.csv`）与 5 张扩展表
  （`receivables.csv`、`payables.csv`、`payments.csv`、`purchases.csv`、`fees.csv`）
  按 8 表标准契约原子写入，扩展模块单点权限缺失时优雅降级且清理过期旧表。
"""

from __future__ import annotations

import argparse
import csv
import getpass
import hashlib
import json
import math
import os
import re
import socket
import ssl
import sys
import time
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib import error, parse, request

# 优先加载仓库内共享安全与抓取底座；脱离仓库独立单文件运行时自动使用内置兜底实现。
_SMB_SHARED = Path(__file__).resolve().parent.parent / "_shared"
if _SMB_SHARED.is_dir() and str(_SMB_SHARED) not in sys.path:
    sys.path.insert(0, str(_SMB_SHARED))

try:
    from constants import (
        FEES_COLUMNS,
        INVENTORY_COLUMNS,
        PAYABLES_COLUMNS,
        PAYMENTS_COLUMNS,
        PURCHASES_COLUMNS,
        RECEIVABLES_COLUMNS,
        SALES_COLUMNS,
        STORES_COLUMNS,
    )
    from fetch_kit import (
        DEFAULT_MAX_PAGES,
        atomic_write_csv,
        clean_erp_number,
        iter_date_chunks,
        page_fingerprint_sha256,
        record_module_warning,
        urlopen_with_retry,
    )
    from metric_contract import build_core_fact_support, build_metric_support
    from readonly_guard import (
        ReadOnlyGuardError,
        assert_readonly_request,
        redact_secrets,
        validate_http_url,
        write_secure_json,
    )

    _SHARED_LOADED = True
except ImportError:
    _SHARED_LOADED = False
    DEFAULT_MAX_PAGES = 500

    SALES_COLUMNS = [
        "order_id", "order_date", "store_id", "store_name",
        "sku_id", "sku_name", "category", "brand",
        "quantity", "unit_price", "cost_price",
        "amount", "cost_amount", "gross_profit",
        "delivery_cost", "promotion_cost",
        "origin_order_no", "salesman_id", "salesman_name",
        "deliver_id", "deliver_name", "business_attr", "business_attr_name",
        "area_id", "area_name", "warehouse", "store_group", "store_grade",
        "settle_method", "bill_from", "dept_name", "order_note",
        "contact_name", "contact_tel",
        "submit_time", "approve_time", "stock_time",
        "sign_time", "settle_time", "complete_time",
        "return_amount", "return_quantity",
        "sign_diff_amount", "sign_diff_quantity",
        "source_system", "source_table", "account_set",
        "return_source", "data_confidence",
        "order_status", "unit_basis",
        "line_no", "order_doc_no", "order_line_no",
    ]
    INVENTORY_COLUMNS = [
        "sku_id", "sku_name", "category", "brand",
        "quantity", "available_quantity", "unit_cost", "total_value",
        "expiry_date", "last_sale_date", "avg_daily_sales",
        "days_of_stock", "warehouse",
        "stock_basis", "stocktake_at", "unit_basis", "data_confidence",
    ]
    STORES_COLUMNS = [
        "store_id", "store_name", "area", "store_type",
        "tier", "salesperson", "monthly_target",
    ]
    RECEIVABLES_COLUMNS = [
        "snapshot_date", "store_id", "store_name",
        "begin_balance", "period_ar", "period_paid", "balance",
        "days_since_last_sale", "salesman_name", "area_name",
    ]
    PAYABLES_COLUMNS = [
        "snapshot_date", "supplier_code", "supplier_name", "brand_code",
        "balance", "payable", "prepayment",
        "overdue", "due_7d", "due_30d", "due_later", "due_unknown",
        "snapshot_scope",
    ]
    PAYMENTS_COLUMNS = [
        "doc_no", "business_date", "posted_at",
        "bill_type", "trader_type", "trader_id", "trader_name",
        "account_name", "income", "expenditure", "fee_amount",
        "related_doc_no", "salesman_name", "dept_name", "note",
    ]
    PURCHASES_COLUMNS = [
        "doc_no", "business_date", "supplier_id", "supplier_name", "warehouse",
        "sku_id", "sku_name", "category", "brand", "unit_basis",
        "quantity", "amount", "return_quantity", "return_amount", "po_status",
    ]
    FEES_COLUMNS = [
        "doc_no", "line_no", "business_date",
        "charge_type", "bill_type_name",
        "amount", "no_tax_amount", "tax_amount",
        "counterparty", "note",
    ]

    class ReadOnlyGuardError(RuntimeError):  # type: ignore[no-redef]
        pass

    def validate_http_url(  # type: ignore[misc]
        url: str, *, allowed_hosts: Any = None, allow_http: bool = False
    ) -> str:
        raw = (url or "").strip()
        parsed = parse.urlparse(raw)
        if parsed.scheme not in ("https", "http") or (parsed.scheme == "http" and not allow_http):
            raise ReadOnlyGuardError(f"非法或受禁协议 URL: {raw}")
        host = (parsed.hostname or "").strip().lower()
        if not host or host in {"169.254.169.254", "169.254.170.2", "100.100.100.200", "metadata"}:
            raise ReadOnlyGuardError(f"安全拦截：非法主机名 {host}")
        if allowed_hosts:
            allowed_list = [h.strip().lower() for h in allowed_hosts if h]
            if allowed_list and not any(host == a or host.endswith(f".{a}") for a in allowed_list):
                raise ReadOnlyGuardError(f"安全拦截：目标主机 {host} 不在白名单内")
        return raw

    def assert_readonly_request(  # type: ignore[misc]
        url: str, method: str = "GET", *, allowed_hosts: Any = None, allow_http: bool = False
    ) -> None:
        validate_http_url(url, allowed_hosts=allowed_hosts, allow_http=allow_http)
        verb = (method or "GET").strip().upper()
        if verb not in ("GET", "HEAD", "OPTIONS", "POST"):
            raise ReadOnlyGuardError(f"只读守卫拦截写方法 HTTP {verb}")
        low_path = parse.urlparse(url).path.lower()
        for bad in ("/delete", "/remove", "/save", "/create", "/update", "/audit", "/cancel"):
            if bad in low_path:
                raise ReadOnlyGuardError(f"只读守卫拦截写路径关键词 {bad}")

    def redact_secrets(text: str, secrets_list: Any) -> str:  # type: ignore[misc]
        out = str(text or "")
        for s in secrets_list or ():
            val = str(s or "")
            if len(val) >= 3:
                out = out.replace(val, "***REDACTED***")
        return out

    def write_secure_json(path: Any, payload: Any) -> None:  # type: ignore[misc]
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        data = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        try:
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.replace(tmp, target)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def atomic_write_csv(  # type: ignore[misc]
        path: Any, fieldnames: list[str], rows: list[dict[str, Any]], *, encoding: str = "utf-8-sig"
    ) -> None:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        try:
            with tmp.open("w", encoding=encoding, newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=fieldnames)
                writer.writeheader()
                for row in rows:
                    writer.writerow({col: row.get(col, "") for col in fieldnames})
            os.replace(tmp, target)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def clean_erp_number(val: Any, *, default: float | None = 0.0) -> float | None:  # type: ignore[misc]
        if val is None or isinstance(val, bool):
            return default
        if isinstance(val, (int, float)):
            return float(val) if math.isfinite(float(val)) else default
        s = str(val).strip().replace(",", "").replace("¥", "").replace("￥", "")
        if not s:
            return default
        try:
            f = float(s)
            return f if math.isfinite(f) else default
        except ValueError:
            return default

    def iter_date_chunks(  # type: ignore[misc]
        start_date: str, end_date: str, *, chunk_days: int = 7
    ) -> list[tuple[str, str]]:
        d1 = date.fromisoformat(start_date[:10])
        d2 = date.fromisoformat(end_date[:10])
        if d2 < d1:
            return [(d1.isoformat(), d2.isoformat())]
        chunks: list[tuple[str, str]] = []
        cur = d1
        step = max(1, int(chunk_days))
        while cur <= d2:
            seg = min(d2, cur + timedelta(days=step - 1))
            chunks.append((cur.isoformat(), seg.isoformat()))
            cur = seg + timedelta(days=1)
        return chunks

    def page_fingerprint_sha256(records: Any) -> str:  # type: ignore[misc]
        raw = json.dumps(records, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def record_module_warning(  # type: ignore[misc]
        warnings_list: list[str],
        code: str,
        message: str,
        *,
        exc: Exception | None = None,
        secrets: Any = (),
    ) -> str:
        suffix = f"（{redact_secrets(f'{type(exc).__name__}: {exc}', secrets)[:120]}）" if exc else ""
        entry = redact_secrets(f"{code}: {message}{suffix}", secrets)[:200]
        warnings_list.append(entry)
        return entry

    def urlopen_with_retry(  # type: ignore[misc]
        req: request.Request,
        *,
        timeout: float = 45.0,
        context: ssl.SSLContext | None = None,
        max_retries: int = 3,
        raise_for_http_error: bool = False,
        **kwargs: Any,
    ) -> tuple[int, dict[str, str], bytes]:
        last_err: Exception | None = None
        for attempt in range(1, max_retries + 2):
            try:
                with request.urlopen(req, timeout=timeout, context=context) as resp:
                    return int(resp.getcode() or 200), dict(resp.headers), bytes(resp.read())
            except error.HTTPError as exc:
                if exc.code in {429, 500, 502, 503, 504} and attempt <= max_retries:
                    time.sleep(min(20.0, 1.5 * (2 ** (attempt - 1))))
                    continue
                if raise_for_http_error:
                    raise
                return int(exc.code), dict(exc.headers or {}), bytes(exc.read())
            except (error.URLError, TimeoutError, OSError) as exc:
                last_err = exc
                if attempt <= max_retries:
                    time.sleep(min(20.0, 1.5 * (2 ** (attempt - 1))))
                    continue
                raise
        raise RuntimeError(f"HTTP 请求失败: {last_err}")

    def build_core_fact_support(*args: Any, **kwargs: Any) -> dict[str, Any]:  # type: ignore[misc]
        return {}

    def build_metric_support(*args: Any, **kwargs: Any) -> dict[str, Any]:  # type: ignore[misc]
        return {}


# ---------------------------------------------------------------------------
# 常量与好帮你 D 系列 API 路径定义（全量只读白名单）
# ---------------------------------------------------------------------------

SOURCE_SYSTEM = "haobangni"
CONTRACT_VERSION = "dealer-erp-contract.v1"
PAGE_SIZE = 200
DATE_CHUNK_DAYS = 7

AUTH_LOGIN_PATH = "/api/auth/login"
AUTH_REFRESH_PATH = "/api/auth/refresh"
USER_INFO_PATH = "/api/platform/system/accounts/userInfo"

SALES_FLOW_PATH = "/api/invoicing/report/salesFlowReport/search"
SALES_REPORT_PATH = "/api/invoicing/report/salesReport/search"
STOCK_STATS_PATH = "/api/invoicing/report/StorageStatisticsReport/search"
SHELF_LIFE_PATH = "/api/invoicing/report/shelfLifeAlertReport/search"
STOCK_BATCH_PATH = "/api/invoicing/storage/stockBatch/search"
CUSTOMER_INFO_PATH = "/api/basisfiles/customer/info/search"
GOODS_INFO_PATH = "/api/basisfiles/goods/goodsInfo/search"
AR_REPORT_PATH = "/api/invoicing/report/customerReceivableReport/search"
AP_REPORT_PATH = "/api/invoicing/report/supplierPayableReport/search"
AP_DUE_PATH = "/api/invoicing/report/supplierPayableDueReport/search"
COLLECTION_ORDERS_PATH = "/api/invoicing/receivable/collectionOrders/search"
PURCHASE_FLOW_PATH = "/api/invoicing/report/purchaseArrivalFlowReport/search"
FEE_DETAIL_PATH = "/api/fee/report/allFeeDetailReport/search"

# 好帮你客户类型码表（来自 /api/platform/system/code/all -> customerType）
CUSTOMER_TYPE_MAP: dict[str, str] = {
    "1": "国际性KA",
    "2": "全国性KA",
    "3": "地方性KA",
    "4": "中小型商超",
    "5": "便利店",
    "6": "港货零批店",
    "7": "母婴渠道",
    "8": "批发渠道",
    "9": "特殊渠道",
}

# 收款单无效/未生效状态（-2 暂存、-1 删除、2 保存草稿、5 中止、6 作废）
INACTIVE_DOC_STATUSES = frozenset({"-2", "-1", "2", "5", "6"})

_DATE_RE = re.compile(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})")
_TRAILING_ZERO_RE = re.compile(r"^(\d+)\.0+$")
_CN_TZ = timezone(timedelta(hours=8))


def _beijing_today_iso() -> str:
    """统一使用中国北京时间（UTC+8）营业日，防止海外/美西时区 Windows 机器日期滞后 1 天。"""
    return datetime.now(_CN_TZ).date().isoformat()


def _configure_console_streams() -> None:
    """防止 Windows GBK/CP1252 控制台在未设 PYTHONUTF8=1 时输出中文或箭头符号抛 UnicodeEncodeError。"""
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(errors="replace")
            except Exception:
                pass


def _read_stdin_text() -> str:
    """兼容 Windows 无 PYTHONUTF8 时 PowerShell UTF-8 BOM 或 GB18030 管道读取 stdin。"""
    buf = getattr(sys.stdin, "buffer", None)
    if buf is not None:
        raw_bytes = buf.read()
        for enc in ("utf-8-sig", "gb18030"):
            try:
                return raw_bytes.decode(enc)
            except UnicodeDecodeError:
                continue
        return raw_bytes.decode("utf-8-sig", errors="replace")
    return sys.stdin.read().lstrip("\ufeff")

KEY_FIELDS: dict[str, list[str]] = {
    "sales": ["order_id", "order_date", "store_id", "store_name", "sku_id", "sku_name", "quantity", "amount"],
    "inventory": ["sku_id", "sku_name", "quantity", "total_value"],
    "stores": ["store_id", "store_name"],
}

BLOCKED_LLM_SCOPES = ["data_governance_only"]
WARN_LLM_SCOPES = ["data_governance", "limited_sales_inventory_advice", "confidence_labeled_advice"]
PASS_LLM_SCOPES = ["sales_analysis", "inventory_analysis", "store_analysis", "confidence_labeled_advice"]


# ---------------------------------------------------------------------------
# 数值、日期与编码格式化工具（严格 Decimal ROUND_HALF_UP 与三态 NULL ≠ 0）
# ---------------------------------------------------------------------------

def _clean_text(val: Any) -> str:
    if val is None or isinstance(val, bool):
        return ""
    return str(val).strip()


def _clean_code(val: Any) -> str:
    s = _clean_text(val)
    if not s:
        return ""
    m = _TRAILING_ZERO_RE.match(s)
    return m.group(1) if m else s


def _to_ymd(val: Any) -> str:
    s = _clean_text(val)
    if not s:
        return ""
    m = _DATE_RE.search(s)
    if not m:
        return ""
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
    except ValueError:
        return ""


def _to_dec(val: Any) -> Decimal | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, Decimal):
        return val if val.is_finite() else None
    if isinstance(val, int):
        return Decimal(val)
    if isinstance(val, float):
        if not math.isfinite(val):
            return None
        return Decimal(str(val))
    s = str(val).strip().replace(",", "").replace("¥", "").replace("￥", "").strip()
    if not s or s.lower() in {"none", "null", "nan", "n/a", "-", "--"}:
        return None
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def _fmt_yuan(dec: Decimal | None) -> str:
    if dec is None:
        return ""
    q = dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return "0.00" if q == 0 else f"{q:.2f}"


def _fmt_price(dec: Decimal | None) -> str:
    if dec is None:
        return ""
    norm = dec.normalize()
    exp = int(norm.as_tuple().exponent) if isinstance(norm.as_tuple().exponent, int) else 0
    if exp < -4:
        text = format(norm, "f")
        return "0.0000" if dec == 0 else text
    q = dec.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    return "0.0000" if q == 0 else f"{q:.4f}"


def _fmt_qty(dec: Decimal | None) -> str:
    if dec is None:
        return ""
    norm = dec.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP).normalize()
    text = format(norm, "f")
    return "0" if text in {"-0", "-0.0", "0.0"} else text


def _to_cents(dec: Decimal) -> int:
    return int((dec * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _sha1_hex(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _md5_hex(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def _sha1_password(password: str) -> str:
    """与好帮你前端 CryptoJS.SHA1(password).toString() 逐字节一致（40 位小写 hex）。"""
    return hashlib.sha1(password.encode("utf-8")).hexdigest()


def _default_device_id(username: str) -> str:
    """生成本机稳定的 32 位设备指纹，避免每次登录变更设备标识。"""
    seed = f"zhuoke-haobangni|{socket.gethostname()}|{username.strip()}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]


def _normalize_base_url(raw_url: str) -> str:
    """清洗并校验好帮你系统根地址（允许独立部署 http://host:port 或 https://domain）。"""
    raw = (raw_url or "").strip()
    if not raw:
        raise ValueError("好帮你系统地址不能为空（例如 http://你的好帮你域名或地址:8001）")
    if "://" not in raw:
        raw = "http://" + raw
    parsed = parse.urlparse(raw)
    root = f"{parsed.scheme.lower()}://{parsed.netloc}".rstrip("/")
    validate_http_url(root, allow_http=True)
    return root


def _encode_form_body(params: dict[str, Any]) -> str:
    """与前端 requestParam(e) 保持一致的 application/x-www-form-urlencoded 编码。"""
    parts: list[str] = []
    for key, val in params.items():
        v_str = "" if val is None else str(val)
        parts.append(f"{parse.quote(str(key), safe='')}={parse.quote(v_str, safe='')}")
    return "&".join(parts)


def compute_hbn_nonce(
    *,
    method: str,
    url_path: str,
    body_for_sign: Any,
    user_id: str = "",
    timestamp: int | None = None,
    query_params: dict[str, Any] | None = None,
) -> tuple[int, str]:
    """复现好帮你前端 Axios 请求拦截器的 timestamp + nonce 防重放签名算法。

    前端源码（core.js interceptors.request）：
    - `ts = Math.floor(Date.now() / 1000)`
    - `step = (method in {"PUT", "DELETE"}) ? 3 : 60`
    - `bucket = String(Math.floor(ts / step))`
    - `raw = JSON.stringify(data) + userId + url + (params ? JSON.stringify(params) : "") + bucket`
    - `nonce = md5(raw)`
    """
    ts = int(time.time()) if timestamp is None else int(timestamp)
    verb = (method or "GET").strip().upper()
    step = 3 if verb in ("PUT", "DELETE") else 60
    bucket = str(ts // step)
    if isinstance(body_for_sign, str):
        data_json = json.dumps(body_for_sign, ensure_ascii=False)
    else:
        data_json = json.dumps(body_for_sign, ensure_ascii=False, separators=(",", ":"))
    if query_params:
        params_json = json.dumps(query_params, ensure_ascii=False, separators=(",", ":"))
        raw = f"{data_json}{user_id}{url_path}{params_json}{bucket}"
    else:
        raw = f"{data_json}{user_id}{url_path}{bucket}"
    return ts, _md5_hex(raw)


# ---------------------------------------------------------------------------
# 好帮你 D 系列严格只读 HTTP 客户端
# ---------------------------------------------------------------------------

class HaoBangNiClient:
    """好帮你 D 系列（浙江奋德软件）纯标准库只读客户端。"""

    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        *,
        device_id: str = "",
        timeout: float = 45.0,
    ) -> None:
        self.base_url = _normalize_base_url(base_url)
        parsed = parse.urlparse(self.base_url)
        self.host = (parsed.hostname or "").strip().lower()
        self.username = (username or "").strip()
        self.password = password or ""
        if not self.username or not self.password:
            raise ValueError("好帮你登录账号与密码不能为空")
        self.device_id = (device_id or "").strip() or _default_device_id(self.username)
        self.timeout = float(timeout)
        self.token: str = ""
        self.refresh_token: str = ""
        self.user_id: str = ""
        self.tenant_id: str = ""
        self.dateline: str = ""
        self._ssl_ctx: ssl.SSLContext | None = (
            ssl.create_default_context() if self.base_url.startswith("https://") else None
        )

    def secret_values(self) -> tuple[str, ...]:
        vals = [
            self.password,
            _sha1_password(self.password),
            self.token,
            self.refresh_token,
        ]
        return tuple(v for v in vals if v and len(v) >= 3)

    def _safe_err(self, msg: str) -> str:
        return redact_secrets(msg, self.secret_values())

    def login(self) -> dict[str, Any]:
        """调用 PUT /api/auth/login 登录换取只读会话令牌，并拉取 userId。"""
        url = f"{self.base_url}{AUTH_LOGIN_PATH}"
        validate_http_url(url, allowed_hosts=(self.host,), allow_http=True)

        form_str = _encode_form_body(
            {
                "username": self.username,
                "password": _sha1_password(self.password),
                "deviceId": self.device_id,
            }
        )
        ts, nonce = compute_hbn_nonce(
            method="PUT",
            url_path=AUTH_LOGIN_PATH,
            body_for_sign=form_str,
            user_id="",
        )
        headers = {
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            "Accept": "application/json, text/plain, */*",
            "timestamp": str(ts),
            "nonce": nonce,
            "User-Agent": "Mozilla/5.0 (compatible; ZhuokeAI-ReadOnlyFetcher/1.0)",
        }
        req = request.Request(
            url,
            data=form_str.encode("utf-8"),
            headers=headers,
            method="PUT",
        )
        try:
            status, _hdrs, raw = urlopen_with_retry(
                req,
                timeout=min(self.timeout, 30.0),
                context=self._ssl_ctx,
                max_retries=2,
            )
        except Exception as exc:
            raise RuntimeError(self._safe_err(f"连接好帮你登录接口失败: {exc}")) from exc

        try:
            resp = json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                self._safe_err(f"好帮你登录接口返回非 JSON（HTTP {status}）")
            ) from exc

        if not isinstance(resp, dict) or not resp.get("flag"):
            msg = str((resp or {}).get("msg") if isinstance(resp, dict) else "未知错误")
            code = (resp or {}).get("code") if isinstance(resp, dict) else status
            raise RuntimeError(
                self._safe_err(f"好帮你登录失败（code={code}）：{msg}")
            )

        data = resp.get("data") or {}
        tok = _clean_text(data.get("token"))
        rtok = _clean_text(data.get("refreshToken"))
        if not tok:
            raise RuntimeError("好帮你登录成功但未返回会话令牌（token）")
        self.token = tok
        self.refresh_token = rtok

        # 立即拉取 userInfo 获取 userId（后续所有 POST 签名依赖 userId）
        user_info = self.get_json(USER_INFO_PATH, _allow_reauth=False)
        if not isinstance(user_info, dict) or not user_info.get("userId"):
            raise RuntimeError("好帮你登录后获取 userInfo 失败（缺少 userId）")
        self.user_id = _clean_text(user_info.get("userId"))
        self.tenant_id = _clean_text(user_info.get("tenantId"))
        self.dateline = _to_ymd(user_info.get("dateline"))
        return {
            "ok": True,
            "tenant_id_present": bool(self.tenant_id),
            "user_id_present": bool(self.user_id),
            "dateline": self.dateline,
        }

    def _refresh_or_relogin(self) -> bool:
        """Token 过期（code=-15001 / HTTP 401）时优先刷新，失败则重新登录一次。"""
        if self.refresh_token:
            url = f"{self.base_url}{AUTH_REFRESH_PATH}"
            validate_http_url(url, allowed_hosts=(self.host,), allow_http=True)
            body_str = f"refresh_token={parse.quote(self.refresh_token, safe='')}"
            ts, nonce = compute_hbn_nonce(
                method="PUT",
                url_path=AUTH_REFRESH_PATH,
                body_for_sign=body_str,
                user_id="",
            )
            headers = {
                "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
                "Accept": "application/json, text/plain, */*",
                "timestamp": str(ts),
                "nonce": nonce,
            }
            req = request.Request(
                url,
                data=body_str.encode("utf-8"),
                headers=headers,
                method="PUT",
            )
            try:
                _status, _hdrs, raw = urlopen_with_retry(
                    req, timeout=20.0, context=self._ssl_ctx, max_retries=1
                )
                resp = json.loads(raw.decode("utf-8", errors="replace"))
                if isinstance(resp, dict) and resp.get("flag") and isinstance(resp.get("data"), dict):
                    new_tok = _clean_text(resp["data"].get("token"))
                    new_rt = _clean_text(resp["data"].get("refreshToken"))
                    if new_tok:
                        self.token = new_tok
                        if new_rt:
                            self.refresh_token = new_rt
                        return True
            except Exception:
                pass
        try:
            self.login()
            return True
        except Exception:
            return False

    def get_json(self, path: str, *, _allow_reauth: bool = True) -> Any:
        """发送严格只读 GET 请求（经 readonly_guard 强制放行校验）。"""
        rel_path = path if path.startswith("/") else f"/{path}"
        url = f"{self.base_url}{rel_path}"
        assert_readonly_request(url, "GET", allowed_hosts=(self.host,), allow_http=True)

        headers = {
            "Accept": "application/json, text/plain, */*",
            "Authorization": self.token,
            "User-Agent": "Mozilla/5.0 (compatible; ZhuokeAI-ReadOnlyFetcher/1.0)",
        }
        req = request.Request(url, headers=headers, method="GET")
        status, _hdrs, raw = urlopen_with_retry(
            req, timeout=self.timeout, context=self._ssl_ctx, max_retries=3
        )
        if status == 401 and _allow_reauth and self._refresh_or_relogin():
            return self.get_json(rel_path, _allow_reauth=False)
        if status >= 400:
            raise RuntimeError(self._safe_err(f"GET {rel_path} 返回 HTTP {status}"))
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
        if (
            isinstance(parsed, dict)
            and parsed.get("code") in (-15001, 901, 903)
            and _allow_reauth
            and self._refresh_or_relogin()
        ):
            return self.get_json(rel_path, _allow_reauth=False)
        return parsed

    def post_json(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        _allow_reauth: bool = True,
    ) -> dict[str, Any]:
        """发送严格只读 POST 查询请求（附 timestamp + MD5 nonce + readonly_guard）。"""
        rel_path = path if path.startswith("/") else f"/{path}"
        url = f"{self.base_url}{rel_path}"
        assert_readonly_request(url, "POST", allowed_hosts=(self.host,), allow_http=True)

        body_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        ts, nonce = compute_hbn_nonce(
            method="POST",
            url_path=rel_path,
            body_for_sign=payload,
            user_id=self.user_id,
        )
        headers = {
            "Content-Type": "application/json;charset=UTF-8",
            "Accept": "application/json, text/plain, */*",
            "Authorization": self.token,
            "timestamp": str(ts),
            "nonce": nonce,
            "User-Agent": "Mozilla/5.0 (compatible; ZhuokeAI-ReadOnlyFetcher/1.0)",
        }
        req = request.Request(
            url,
            data=body_json.encode("utf-8"),
            headers=headers,
            method="POST",
        )
        status, _hdrs, raw = urlopen_with_retry(
            req, timeout=self.timeout, context=self._ssl_ctx, max_retries=3
        )
        if status == 401 and _allow_reauth and self._refresh_or_relogin():
            return self.post_json(rel_path, payload, _allow_reauth=False)
        if status >= 400:
            raise RuntimeError(self._safe_err(f"POST {rel_path} 返回 HTTP {status}"))
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
        if not isinstance(parsed, dict):
            raise RuntimeError(self._safe_err(f"POST {rel_path} 返回非字典 JSON"))
        if (
            parsed.get("code") in (-15001, 901, 903)
            and _allow_reauth
            and self._refresh_or_relogin()
        ):
            return self.post_json(rel_path, payload, _allow_reauth=False)
        if parsed.get("flag") is False:
            err_code = parsed.get("code")
            err_msg = _clean_text(parsed.get("msg")) or "接口返回失败"
            raise RuntimeError(
                self._safe_err(f"POST {rel_path} 失败（code={err_code}）：{err_msg}")
            )
        return parsed

    def fetch_all_pages(
        self,
        path: str,
        base_payload: dict[str, Any],
        *,
        page_size: int = PAGE_SIZE,
        max_pages: int = DEFAULT_MAX_PAGES,
        warnings_list: list[str] | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any], int]:
        """通用分页拉取（支持整页 SHA-256 去重熔断与自动适配实际页长）。

        返回 `(all_rows, last_summary, declared_total)`。
        """
        rows: list[dict[str, Any]] = []
        summary: dict[str, Any] = {}
        declared_total = 0
        seen_fps: set[str] = set()
        eff_size = max(1, int(page_size))

        for page_no in range(1, max_pages + 1):
            body = dict(base_payload)
            body["page"] = page_no
            body["rows"] = eff_size
            resp = self.post_json(path, body)
            data = resp.get("data")
            if isinstance(data, list):
                batch = [r for r in data if isinstance(r, dict)]
                declared_total = len(batch)
                rows.extend(batch)
                break
            if not isinstance(data, dict):
                break
            if isinstance(data.get("summary"), dict) and not summary:
                summary = data["summary"]
            raw_list = data.get("list")
            batch = [r for r in raw_list if isinstance(r, dict)] if isinstance(raw_list, list) else []
            raw_total = data.get("total")
            if raw_total is not None:
                try:
                    declared_total = max(declared_total, int(raw_total))
                except (TypeError, ValueError):
                    pass
            if not batch:
                break
            fp = page_fingerprint_sha256(batch)
            if fp in seen_fps:
                if warnings_list is not None:
                    record_module_warning(
                        warnings_list,
                        "pagination_loop",
                        f"{path} 第 {page_no} 页与前页指纹重复，已熔断停止翻页",
                        secrets=self.secret_values(),
                    )
                break
            seen_fps.add(fp)
            rows.extend(batch)

            is_last = data.get("isLastPage")
            if is_last is True:
                break
            if declared_total > 0 and len(rows) >= declared_total:
                break
            # 若首页实际吐出条数小于请求 page_size 且仍有后续页，记录真实页长；若未超总量且不足页长则已到尾页
            if page_no == 1 and len(batch) < eff_size and declared_total > len(batch):
                eff_size = len(batch)
            elif len(batch) < eff_size and declared_total <= 0:
                break
        else:
            if warnings_list is not None and declared_total > len(rows):
                record_module_warning(
                    warnings_list,
                    "pagination_truncated",
                    f"{path} 达到最大页数上限 {max_pages}（已拉 {len(rows)}/{declared_total}），请缩短日期窗口",
                    secrets=self.secret_values(),
                )

        return rows, summary, declared_total


# ---------------------------------------------------------------------------
# 8 张标准 CSV 转换函数（纯函数，便于单元测试与严格三态守恒）
# ---------------------------------------------------------------------------

def _is_subtotal_row(row: dict[str, Any], *, required_code_key: str) -> bool:
    """识别好帮你报表偶发的单据小计行（无 id、无业务日期、无商品编码）。"""
    bdate = _to_ymd(row.get("businessDate"))
    gcode = _clean_code(row.get(required_code_key))
    if not bdate or not gcode:
        return True
    if not _clean_text(row.get("id")) and not _clean_text(
        row.get("salesFlowBillType") or row.get("billType")
    ):
        return True
    return False


def transform_stores(raw_customers: list[dict[str, Any]]) -> list[dict[str, str]]:
    """客户档案 → 标准 stores.csv（严格零 PII：绝不读取联系人、电话、地址、税号）。"""
    out: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for r in raw_customers:
        code = _clean_code(r.get("code") or r.get("customerCode") or r.get("id"))
        name = _clean_text(r.get("name") or r.get("customerName"))
        if not code and not name:
            continue
        dedup_key = f"{code}|{name}"
        if dedup_key in seen_ids:
            continue
        seen_ids.add(dedup_key)

        area = _clean_text(r.get("salesAreaName") or r.get("deptName"))
        ctype_code = _clean_text(r.get("customerType"))
        store_type = (
            _clean_text(r.get("customerCategoryName"))
            or CUSTOMER_TYPE_MAP.get(ctype_code, "")
        )
        tier = _clean_text(r.get("creditRating"))
        salesperson = _clean_text(r.get("salesUserName"))
        out.append(
            {
                "store_id": code,
                "store_name": name,
                "area": area,
                "store_type": store_type,
                "tier": tier,
                "salesperson": salesperson,
                "monthly_target": "",
            }
        )
    return out


def build_goods_index(raw_goods: list[dict[str, Any]]) -> dict[str, dict[str, str]]:
    """商品档案索引（code -> unitName / category / brand），用于补齐库存与销售计量单位。"""
    index: dict[str, dict[str, str]] = {}
    for g in raw_goods:
        code = _clean_code(g.get("code") or g.get("goodsCode"))
        if not code:
            continue
        index[code] = {
            "unit": _clean_text(g.get("unitName") or g.get("unit") or g.get("minSalesUnitName")),
            "category": _clean_text(g.get("goodsCategoryName") or g.get("goodsCategoryAllName")),
            "brand": _clean_text(g.get("brandName")),
            "name": _clean_text(g.get("name") or g.get("goodsName")),
        }
    return index


def build_earliest_expiry_index(
    shelf_rows: list[dict[str, Any]],
    batch_rows: list[dict[str, Any]],
) -> dict[tuple[str, str], str]:
    """从保质期预警与批次表提取在库正数量（existingNum > 0）的最早合法到期日。"""
    earliest: dict[tuple[str, str], str] = {}
    for src in (shelf_rows, batch_rows):
        for r in src:
            qty = _to_dec(r.get("existingNum"))
            if qty is None or qty <= 0:
                continue
            exp = _to_ymd(r.get("deadlineDate"))
            if not exp:
                continue
            wh = _clean_text(r.get("storageName"))
            gcode = _clean_code(r.get("goodsCode"))
            if not gcode:
                continue
            for key in ((wh, gcode), ("", gcode)):
                prev = earliest.get(key)
                if prev is None or exp < prev:
                    earliest[key] = exp
    return earliest


def transform_inventory(
    raw_stock: list[dict[str, Any]],
    *,
    goods_index: dict[str, dict[str, str]],
    expiry_index: dict[tuple[str, str], str],
    snapshot_date: str,
) -> list[dict[str, str]]:
    """StorageStatisticsReport → 标准 inventory.csv（保留显式 0，严守移动平均成本 1 分守恒）。"""
    out: list[dict[str, str]] = []
    for r in raw_stock:
        sku_id = _clean_code(r.get("goodsCode") or r.get("goodsId"))
        gmeta = goods_index.get(sku_id, {})
        sku_name = _clean_text(r.get("goodsName")) or gmeta.get("name", "")
        if not sku_id and not sku_name:
            continue

        qty = _to_dec(r.get("existingNum"))
        if qty is None:
            continue
        avail = _to_dec(r.get("usableNum"))
        cost_price = _to_dec(r.get("costPrice") if r.get("costPrice") not in (None, "") else r.get("costTaxPrice"))
        cost_amount = _to_dec(r.get("costAmount") if r.get("costAmount") not in (None, "") else r.get("costTaxAmount"))

        # 严格校验单价 × 数量 与库存总额 1 分钱守恒；如源单价四舍五入产生 >0.015 偏差，
        # 仅保留精确 total_value 让下游精确反推 total_value / qty，杜绝 cost_conflict！
        out_unit_cost = ""
        out_total_val = ""
        if cost_amount is not None and cost_amount > 0:
            out_total_val = _fmt_yuan(cost_amount)
            if cost_price is not None and cost_price > 0 and qty > 0:
                if abs((qty * cost_price) - cost_amount) <= Decimal("0.015"):
                    out_unit_cost = _fmt_price(cost_price)
                else:
                    out_unit_cost = ""
        elif cost_amount is not None and cost_amount == 0 and qty == 0:
            out_total_val = "0.00"
            if cost_price is not None and cost_price > 0:
                out_unit_cost = _fmt_price(cost_price)
        elif cost_price is not None and cost_price > 0:
            out_unit_cost = _fmt_price(cost_price)
            if qty >= 0:
                out_total_val = _fmt_yuan(qty * cost_price)

        wh = _clean_text(r.get("storageName")) or "默认仓"
        exp = expiry_index.get((wh, sku_id)) or expiry_index.get(("", sku_id)) or ""
        unit_basis = _clean_text(r.get("unitName")) or gmeta.get("unit", "")
        category = _clean_text(r.get("goodsCategoryName")) or gmeta.get("category", "")
        brand = _clean_text(r.get("brandName")) or gmeta.get("brand", "")

        out.append(
            {
                "sku_id": sku_id,
                "sku_name": sku_name,
                "category": category,
                "brand": brand,
                "quantity": _fmt_qty(qty),
                "available_quantity": _fmt_qty(avail) if avail is not None else "",
                "unit_cost": out_unit_cost,
                "total_value": out_total_val,
                "expiry_date": exp,
                "last_sale_date": "",
                "avg_daily_sales": "",
                "days_of_stock": "",
                "warehouse": wh,
                "stock_basis": "earliest_expiry_only" if exp else "erp_realtime_snapshot",
                "stocktake_at": snapshot_date,
                "unit_basis": unit_basis,
                "data_confidence": "erp_verified",
            }
        )
    return out


def transform_sales(
    raw_flow: list[dict[str, Any]],
    *,
    goods_index: dict[str, dict[str, str]],
    warnings_list: list[str] | None = None,
) -> tuple[list[dict[str, str]], dict[str, Any]]:
    """salesFlowReport → 标准 sales.csv（发货单 + 直退/售后退货 + 折扣单，严格零 PII）。"""
    out: list[dict[str, str]] = []
    seen_row_ids: set[str] = set()
    # 同单号单头一致性守卫：防止不同客户或不同日期误共用同一 billNo 导致整批拒收
    doc_header_seen: dict[str, tuple[str, str]] = {}

    skipped_subtotals = 0
    skipped_non_sales = 0
    header_disambiguated = 0
    net_amount_acc = Decimal("0")
    net_cost_acc = Decimal("0")

    for r in raw_flow:
        if _is_subtotal_row(r, required_code_key="goodsCode"):
            skipped_subtotals += 1
            continue

        bill_type = _clean_text(r.get("salesFlowBillType"))
        # 仅保留 1=发货单, 2=直退退货, 3=售后退货, 4=折扣单；跳过 5=期初 / 6=核销等非流水行
        if bill_type and bill_type not in {"1", "2", "3", "4"}:
            skipped_non_sales += 1
            continue

        bdate = _to_ymd(r.get("businessDate"))
        sku_id = _clean_code(r.get("goodsCode") or r.get("goodsId"))
        gmeta = goods_index.get(sku_id, {})
        sku_name = _clean_text(r.get("goodsName")) or gmeta.get("name", "")
        store_id = _clean_code(r.get("customerCode") or r.get("customerId"))
        store_name = _clean_text(r.get("customerName"))
        if not store_id and not store_name:
            skipped_subtotals += 1
            continue

        row_id = _clean_code(r.get("id"))
        raw_bill_no = _clean_code(r.get("billNo"))
        source_no = _clean_code(r.get("sourceNo"))
        if not raw_bill_no:
            sig = f"{bdate}|{store_id}|{sku_id}|{bill_type}|{r.get('unitNum')}|{r.get('taxAmount')}"
            raw_bill_no = f"HBN-{bdate}-{_sha1_hex(sig)[:10]}"

        line_no = row_id or _sha1_hex(
            f"{raw_bill_no}|{bdate}|{store_id}|{sku_id}|{bill_type}|{r.get('unitNum')}|{r.get('taxAmount')}"
        )[:12]
        if row_id:
            if row_id in seen_row_ids:
                continue
            seen_row_ids.add(row_id)

        # 单头一致性防冲突：同 billNo 若跨营业日或跨客户则附加内容短哈希避免整批失败
        hdr_sig = (bdate, store_id or store_name)
        prev_hdr = doc_header_seen.get(raw_bill_no)
        if prev_hdr is None:
            doc_header_seen[raw_bill_no] = hdr_sig
            doc_no = raw_bill_no
        elif prev_hdr == hdr_sig:
            doc_no = raw_bill_no
        else:
            header_disambiguated += 1
            doc_no = f"{raw_bill_no}-{_sha1_hex(f'{bdate}|{store_id}|{store_name}')[:6]}"

        qty = _to_dec(r.get("unitNum"))
        tax_price = _to_dec(r.get("taxPrice"))
        tax_amount = _to_dec(r.get("taxAmount"))
        cost_price = _to_dec(r.get("costTaxPrice"))
        cost_amount = _to_dec(r.get("costTaxAmount"))
        profit_amount = _to_dec(r.get("profitAmount"))

        is_return = bill_type in {"2", "3"}
        is_discount = bill_type == "4"

        if is_return:
            # 退货单确保负数进入 dealer_bundle 独立退货分支
            if qty is not None and qty > 0:
                qty = -qty
            if tax_amount is not None and tax_amount > 0:
                tax_amount = -tax_amount
            if cost_amount is not None and cost_amount > 0:
                cost_amount = -cost_amount
        elif is_discount:
            # 折扣单：数量置 0，保留负金额（若为正金额折扣跳过不虚构负退货）
            qty = Decimal("0")
            cost_price = None
            cost_amount = None
            if tax_amount is None or tax_amount == 0:
                continue

        if tax_amount is not None:
            net_amount_acc += tax_amount
        if cost_amount is not None:
            net_cost_acc += cost_amount

        # 仅在正向销售行写入精确核对通过的记账成本（abs(qty * cost_price - cost_amount) <= 1 分）
        out_cost_price = ""
        out_cost_amount = ""
        if not is_return and not is_discount:
            if cost_amount is not None and cost_amount > 0:
                out_cost_amount = _fmt_yuan(cost_amount)
                if cost_price is not None and cost_price > 0 and qty is not None and qty > 0:
                    if abs(_to_cents(qty * cost_price) - _to_cents(cost_amount)) <= 1:
                        out_cost_price = _fmt_price(cost_price)
                    else:
                        out_cost_price = ""
                elif cost_price is not None and cost_price > 0:
                    out_cost_price = _fmt_price(cost_price)
            elif cost_price is not None and cost_price > 0 and qty is not None and qty > 0:
                out_cost_price = _fmt_price(cost_price)
                out_cost_amount = _fmt_yuan(qty * cost_price)

        # 三态铁律：salesFlowReport 全量覆盖当日发货/退货/折扣，正向行无同行内嵌退货故标 0.00/0
        ret_amt_col = "" if (is_return or is_discount) else "0.00"
        ret_qty_col = "" if (is_return or is_discount) else "0"
        unit_basis = _clean_text(r.get("unitName")) or gmeta.get("unit", "")
        category = _clean_text(r.get("goodsCategoryName")) or gmeta.get("category", "")
        brand = _clean_text(r.get("brandName")) or gmeta.get("brand", "")
        is_promo = _clean_text(r.get("isPromotion"))

        out.append(
            {
                "order_id": doc_no,
                "order_date": bdate,
                "store_id": store_id,
                "store_name": store_name,
                "sku_id": sku_id,
                "sku_name": sku_name,
                "category": category,
                "brand": brand,
                "quantity": _fmt_qty(qty) if qty is not None else "",
                "unit_price": _fmt_price(tax_price) if (tax_price is not None and not is_discount) else "",
                "cost_price": out_cost_price,
                "amount": _fmt_yuan(tax_amount) if tax_amount is not None else "",
                "cost_amount": out_cost_amount,
                "gross_profit": _fmt_yuan(profit_amount) if (profit_amount is not None and not is_discount) else "",
                "delivery_cost": "",
                "promotion_cost": "",
                "origin_order_no": doc_no,
                "salesman_id": _clean_code(r.get("salesUserId")),
                "salesman_name": _clean_text(r.get("salesUserName")),
                "deliver_id": "",
                "deliver_name": "",
                "business_attr": "CX" if is_promo in {"1", "true", "True"} else "SX",
                "business_attr_name": _clean_text(r.get("salesTypeName")) or ("促销" if is_promo in {"1", "true", "True"} else "常规"),
                "area_id": _clean_code(r.get("salesAreaId")),
                "area_name": _clean_text(r.get("salesAreaName")),
                "warehouse": _clean_text(r.get("storageName")),
                "store_group": _clean_text(r.get("customerCategoryName")),
                "store_grade": "",
                "settle_method": _clean_text(r.get("settlementName")),
                "bill_from": _clean_text(r.get("salesFlowBillTypeName")),
                "dept_name": _clean_text(r.get("salesDeptName")),
                "order_note": "",
                "contact_name": "",
                "contact_tel": "",
                "submit_time": _clean_text(r.get("createTime")),
                "approve_time": _clean_text(r.get("auditTime")),
                "stock_time": "",
                "sign_time": "",
                "settle_time": "",
                "complete_time": "",
                "return_amount": ret_amt_col,
                "return_quantity": ret_qty_col,
                "sign_diff_amount": "",
                "sign_diff_quantity": "",
                "source_system": SOURCE_SYSTEM,
                "source_table": "invoicing_report_salesFlowReport",
                "account_set": "",
                "return_source": "erp_sales_flow_report",
                "data_confidence": "erp_verified",
                "order_status": "confirmed",
                "unit_basis": unit_basis,
                "line_no": line_no,
                "order_doc_no": source_no if is_return else "",
                "order_line_no": "",
            }
        )

    if header_disambiguated > 0 and warnings_list is not None:
        warnings_list.append(
            f"sales_header_disambiguated: {header_disambiguated} 行同单号跨日期/客户已自动加后缀隔离"
        )
    stats = {
        "rows_out": len(out),
        "skipped_subtotals": skipped_subtotals,
        "skipped_non_sales": skipped_non_sales,
        "net_amount": str(net_amount_acc.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
        "net_cost": str(net_cost_acc.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
    }
    return out, stats


def transform_receivables(
    raw_ar: list[dict[str, Any]],
    *,
    snapshot_date: str,
) -> list[dict[str, str]]:
    """customerReceivableReport → 标准 receivables.csv（保留正负号：正=欠款，负=预收）。"""
    out: list[dict[str, str]] = []
    for r in raw_ar:
        code = _clean_code(r.get("customerCode") or r.get("customerId"))
        name = _clean_text(r.get("customerName"))
        if not code and not name:
            continue
        bal = _to_dec(r.get("receivableEndAmount"))
        if bal is None:
            continue
        begin_bal = _to_dec(r.get("receivableBeginAmount"))
        period_ar = _to_dec(r.get("salesAmount"))
        period_paid = _to_dec(r.get("receivableAmount"))
        out.append(
            {
                "snapshot_date": snapshot_date,
                "store_id": code,
                "store_name": name,
                "begin_balance": _fmt_yuan(begin_bal) if begin_bal is not None else "",
                "period_ar": _fmt_yuan(period_ar) if period_ar is not None else "",
                "period_paid": _fmt_yuan(period_paid) if period_paid is not None else "",
                "balance": _fmt_yuan(bal),
                "days_since_last_sale": "",
                "salesman_name": _clean_text(r.get("customerSalesUserName") or r.get("salesUserName")),
                "area_name": _clean_text(r.get("salesAreaName")),
            }
        )
    return out


def transform_payables(
    raw_ap: list[dict[str, Any]],
    raw_ap_due: list[dict[str, Any]],
    *,
    snapshot_date: str,
) -> list[dict[str, str]]:
    """supplierPayableReport + supplierPayableDueReport → 标准 payables.csv。

    严格遵守 std_ap_snapshots 守恒约束：
    - `balance` = 净应付（`apReport.payableAmount` = 应付金额减余额，正=净欠供应商，负=净预付）；
    - 仅当 `apDue.payableAmount >= 0`、`apReport.balance >= 0` 且
      `cents(payable) - cents(prepayment) == cents(balance)` 严格相等时才同时写入 `payable` 与 `prepayment`；
    - 好帮你仅分正常期/超账期两档，未拆分 7天/30天/31天+ 到期明细，故到期列留空（maturity_source='missing'），
      绝不臆造 0 元到期桶。
    """
    due_by_code: dict[str, dict[str, Any]] = {}
    for d in raw_ap_due:
        key = _clean_code(d.get("supplierCode") or d.get("supplierId")) or _clean_text(d.get("supplierName"))
        if key:
            due_by_code[key] = d

    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for r in raw_ap:
        sup_code = _clean_code(r.get("supplierCode") or r.get("supplierId"))
        sup_name = _clean_text(r.get("supplierName"))
        if not sup_name:
            continue
        if not sup_code:
            sup_code = f"SUP-{_sha1_hex(sup_name)[:10]}"
        if sup_code in seen:
            continue
        seen.add(sup_code)

        net_bal = _to_dec(r.get("payableAmount"))
        if net_bal is None:
            continue

        due_row = due_by_code.get(sup_code) or due_by_code.get(sup_name) or {}
        gross_pay = _to_dec(due_row.get("payableAmount"))
        prepay = _to_dec(r.get("balance"))
        if prepay is None:
            prepay = _to_dec(due_row.get("endAmount"))

        out_payable = ""
        out_prepayment = ""
        if (
            gross_pay is not None
            and prepay is not None
            and gross_pay >= 0
            and prepay >= 0
            and (_to_cents(gross_pay) - _to_cents(prepay)) == _to_cents(net_bal)
        ):
            out_payable = _fmt_yuan(gross_pay)
            out_prepayment = _fmt_yuan(prepay)

        out.append(
            {
                "snapshot_date": snapshot_date,
                "supplier_code": sup_code,
                "supplier_name": sup_name,
                "brand_code": "",
                "balance": _fmt_yuan(net_bal),
                "payable": out_payable,
                "prepayment": out_prepayment,
                "overdue": "",
                "due_7d": "",
                "due_30d": "",
                "due_later": "",
                "due_unknown": "",
                "snapshot_scope": "full",
            }
        )
    return out


def transform_payments(raw_collections: list[dict[str, Any]]) -> list[dict[str, str]]:
    """collectionOrders → 标准 payments.csv（仅计已生效收款单，剔除草稿/作废/删除）。"""
    out: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for r in raw_collections:
        status_code = _clean_text(r.get("status"))
        if status_code in INACTIVE_DOC_STATUSES:
            continue
        bdate = _to_ymd(r.get("businessDate"))
        if not bdate:
            continue
        amt = _to_dec(r.get("collectionAmount"))
        if amt is None or amt == 0:
            continue
        rid = _clean_code(r.get("id"))
        if rid:
            if rid in seen_ids:
                continue
            seen_ids.add(rid)

        doc_no = _clean_code(r.get("billNo"))
        cust_code = _clean_code(r.get("customerCode") or r.get("customerId"))
        cust_name = _clean_text(r.get("customerName"))
        acct_name = _clean_text(r.get("bankName") or r.get("collectionTypeName"))
        posted_at = _clean_text(r.get("auditTime") or r.get("createTime")) or f"{bdate} 18:00:00"
        if not doc_no:
            doc_no = f"PAY-{bdate}-{_sha1_hex(f'{bdate}|{cust_code}|{cust_name}|{acct_name}|{amt}')[:10]}"

        out.append(
            {
                "doc_no": doc_no,
                "business_date": bdate,
                "posted_at": posted_at,
                "bill_type": "CONSUMER_PAID",
                "trader_type": "STORE",
                "trader_id": cust_code,
                "trader_name": cust_name,
                "account_name": acct_name,
                "income": _fmt_yuan(amt) if amt > 0 else "0.00",
                "expenditure": _fmt_yuan(abs(amt)) if amt < 0 else "0.00",
                "fee_amount": "0.00",
                "related_doc_no": _clean_code(r.get("sourceNo")),
                "salesman_name": _clean_text(r.get("salesUserName")),
                "dept_name": _clean_text(r.get("salesDeptName") or r.get("collectionDeptName")),
                "note": "",
            }
        )
    return out


def transform_purchases(
    raw_purchases: list[dict[str, Any]],
    *,
    goods_index: dict[str, dict[str, str]],
) -> list[dict[str, str]]:
    """purchaseArrivalFlowReport → 标准 purchases.csv（进货单 + 采购退货验收单，剔除小计与期初）。"""
    out: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for r in raw_purchases:
        if _is_subtotal_row(r, required_code_key="goodsCode"):
            continue
        btype = _clean_text(r.get("billType"))
        # 1=采购进货单, 2=采购退货验收单; 跳过 3=供应商应付款期初
        if btype == "3":
            continue
        if btype and btype not in {"1", "2"}:
            continue

        rid = _clean_code(r.get("id"))
        if rid:
            if rid in seen_ids:
                continue
            seen_ids.add(rid)

        bdate = _to_ymd(r.get("businessDate"))
        sku_id = _clean_code(r.get("goodsCode") or r.get("goodsId"))
        gmeta = goods_index.get(sku_id, {})
        sku_name = _clean_text(r.get("goodsName")) or gmeta.get("name", "")
        sup_id = _clean_code(r.get("supplierCode") or r.get("supplierId"))
        sup_name = _clean_text(r.get("supplierName"))
        wh = _clean_text(r.get("storageName")) or "默认仓"
        doc_no = _clean_code(r.get("billNo"))
        unit_basis = _clean_text(r.get("unitName")) or gmeta.get("unit", "")
        category = _clean_text(r.get("goodsCategoryName")) or gmeta.get("category", "")
        brand = _clean_text(r.get("brandName")) or gmeta.get("brand", "")

        qty = _to_dec(r.get("unitNum"))
        amt = _to_dec(r.get("realTaxAmount"))
        if amt is None:
            amt = _to_dec(r.get("taxAmount"))
        if qty is None and amt is None:
            continue

        is_ret = (btype == "2") or (qty is not None and qty < 0) or (amt is not None and amt < 0)
        if is_ret:
            out.append(
                {
                    "doc_no": doc_no,
                    "business_date": bdate,
                    "supplier_id": sup_id,
                    "supplier_name": sup_name,
                    "warehouse": wh,
                    "sku_id": sku_id,
                    "sku_name": sku_name,
                    "category": category,
                    "brand": brand,
                    "unit_basis": unit_basis,
                    "quantity": "",
                    "amount": "",
                    "return_quantity": _fmt_qty(abs(qty)) if (qty is not None and qty != 0) else "",
                    "return_amount": _fmt_yuan(abs(amt)) if (amt is not None and amt != 0) else "",
                    "po_status": "confirmed",
                }
            )
        else:
            out.append(
                {
                    "doc_no": doc_no,
                    "business_date": bdate,
                    "supplier_id": sup_id,
                    "supplier_name": sup_name,
                    "warehouse": wh,
                    "sku_id": sku_id,
                    "sku_name": sku_name,
                    "category": category,
                    "brand": brand,
                    "unit_basis": unit_basis,
                    "quantity": _fmt_qty(qty) if qty is not None else "",
                    "amount": _fmt_yuan(amt) if amt is not None else "",
                    "return_quantity": "",
                    "return_amount": "",
                    "po_status": "confirmed",
                }
            )
    return out


def transform_fees(raw_fees: list[dict[str, Any]]) -> list[dict[str, str]]:
    """allFeeDetailReport → 标准 fees.csv（零行序依赖：以内容哈希生成 line_no）。"""
    out: list[dict[str, str]] = []
    seen_keys: dict[tuple[str, str], int] = {}
    for r in raw_fees:
        bdate = _to_ymd(r.get("businessDate") or r.get("actualCostDate"))
        amt = _to_dec(r.get("taxAmount"))
        if not bdate or amt is None or amt == 0:
            continue
        charge_type = (
            _clean_text(r.get("subjectName"))
            or _clean_text(r.get("seBillTypeName"))
            or "经营费用"
        )
        bill_type_name = _clean_text(r.get("seBillTypeName") or r.get("payTypeName"))
        counterparty = _clean_text(
            r.get("customerName") or r.get("supplierName") or r.get("deptName")
        )
        raw_doc = _clean_code(r.get("billNo") or r.get("processNo"))
        content_sig = f"{bdate}|{raw_doc}|{charge_type}|{bill_type_name}|{counterparty}|{amt}"
        chash = _sha1_hex(content_sig)[:10]
        doc_no = raw_doc or f"FEE-{bdate}-{chash}"
        base_line = _clean_code(r.get("id")) or chash
        key = (doc_no, base_line)
        dup_n = seen_keys.get(key, 0) + 1
        seen_keys[key] = dup_n
        line_no = base_line if dup_n == 1 else f"{base_line}-{dup_n}"

        out.append(
            {
                "doc_no": doc_no,
                "line_no": line_no,
                "business_date": bdate,
                "charge_type": charge_type,
                "bill_type_name": bill_type_name,
                "amount": _fmt_yuan(amt),
                "no_tax_amount": "",
                "tax_amount": "",
                "counterparty": counterparty,
                "note": "",
            }
        )
    return out


# ---------------------------------------------------------------------------
# 数据契约体检报告（summary.json）
# ---------------------------------------------------------------------------

def _field_coverage(rows: list[dict[str, str]], columns: list[str]) -> dict[str, int]:
    cov: dict[str, int] = {}
    for col in columns:
        cov[col] = sum(1 for r in rows if _clean_text(r.get(col)) != "")
    return cov


def build_summary_report(
    *,
    sales_rows: list[dict[str, str]],
    inv_rows: list[dict[str, str]],
    store_rows: list[dict[str, str]],
    extra_row_counts: dict[str, int],
    start_date: str,
    end_date: str,
    snapshot_date: str,
    warnings_list: list[str],
    reconciliation: dict[str, Any],
) -> dict[str, Any]:
    row_counts = {
        "sales": len(sales_rows),
        "inventory": len(inv_rows),
        "stores": len(store_rows),
        **extra_row_counts,
    }
    field_cov = {
        "sales": _field_coverage(sales_rows, SALES_COLUMNS),
        "inventory": _field_coverage(inv_rows, INVENTORY_COLUMNS),
        "stores": _field_coverage(store_rows, STORES_COLUMNS),
    }

    blocking_errors: list[str] = []
    if len(sales_rows) == 0 and len(inv_rows) == 0 and len(store_rows) == 0:
        blocking_errors.append("核心三表（sales/inventory/stores）均为空，无法支撑经营分析")

    if blocking_errors:
        contract_status = "blocked"
        llm_scopes = list(BLOCKED_LLM_SCOPES)
    elif warnings_list or len(sales_rows) == 0 or len(inv_rows) == 0:
        contract_status = "warn_limited"
        llm_scopes = list(WARN_LLM_SCOPES)
    else:
        contract_status = "pass"
        llm_scopes = list(PASS_LLM_SCOPES)

    rows_by_table = {
        "sales": sales_rows,
        "inventory": inv_rows,
        "stores": store_rows,
    }
    core_fact_support = build_core_fact_support(
        field_cov,
        row_counts,
        contract_status=contract_status,
        source_system=SOURCE_SYSTEM,
        rows_by_table=rows_by_table,
        return_policy_confirmed=True,
        blocking_errors=blocking_errors,
        llm_allowed_scopes=llm_scopes,
    )
    metric_support = build_metric_support(
        core_fact_support,
        contract_status=contract_status,
        blocking_errors=blocking_errors,
        llm_allowed_scopes=llm_scopes,
    )
    return {
        "contract_version": CONTRACT_VERSION,
        "source_system": SOURCE_SYSTEM,
        "generated_at": datetime.now(_CN_TZ).isoformat(timespec="seconds"),
        "date_range": {"start": start_date, "end": end_date},
        "snapshot_date": snapshot_date,
        "contract_status": contract_status,
        "blocking_errors": blocking_errors,
        "warnings": list(warnings_list),
        "llm_allowed_scopes": llm_scopes,
        "standard_rows": row_counts,
        "field_coverage": field_cov,
        "reconciliation": reconciliation,
        "core_fact_support": core_fact_support,
        "metric_support": metric_support,
    }


# ---------------------------------------------------------------------------
# 全流程只读拉数主控
# ---------------------------------------------------------------------------

def _remove_stale_csv(out_dir: Path, filename: str) -> None:
    target = out_dir / filename
    if target.is_file():
        try:
            target.unlink()
        except OSError:
            pass


def run_fetch(
    client: HaoBangNiClient,
    *,
    out_dir: Path,
    start_date: str,
    end_date: str,
    dry_run: bool = False,
    skip_extended: bool = False,
) -> dict[str, Any]:
    """执行登录 → 只读拉数 → 原子落盘（dry-run 时只做连通与只读预检，零落盘）。"""
    warnings_list: list[str] = []
    snapshot_date = _beijing_today_iso()

    print(f"[好帮你] 正在登录 {client.base_url} ...", file=sys.stderr)
    _login_info = client.login()
    print(
        f"[好帮你] 登录成功（快照基准日：{snapshot_date}）",
        file=sys.stderr,
    )

    if dry_run:
        # 只读连通性预检：对三大核心接口各探 1 行，零落盘
        probe_counts: dict[str, int] = {}
        for label, path, body in (
            ("sales_flow", SALES_FLOW_PATH, {"startDate": start_date, "endDate": end_date, "page": 1, "rows": 1}),
            (
                "inventory",
                STOCK_STATS_PATH,
                {"groupCols": [], "goodsStatusList": ["0", "1", "2"], "isSave": 0, "page": 1, "rows": 1},
            ),
            ("stores", CUSTOMER_INFO_PATH, {"page": 1, "rows": 1}),
        ):
            resp = client.post_json(path, body)
            data = resp.get("data") or {}
            probe_counts[label] = int(data.get("total") or 0) if isinstance(data, dict) else 0
        print(
            f"[好帮你] 只读预检通过（dry-run 未写盘）：销售流水 {probe_counts['sales_flow']} 行 / "
            f"实时库存 {probe_counts['inventory']} 条 / 客户档案 {probe_counts['stores']} 家",
            file=sys.stderr,
        )
        return {"ok": True, "dry_run": True, "probe_counts": probe_counts}

    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. 商品主档案（用于补全单位/分类/品牌）
    print("[好帮你] 1/8 正在拉取商品档案（补全基本单位与分类）...", file=sys.stderr)
    try:
        raw_goods, _gs, _gt = client.fetch_all_pages(
            GOODS_INFO_PATH, {}, warnings_list=warnings_list
        )
    except Exception as exc:
        raw_goods = []
        record_module_warning(
            warnings_list,
            "goods_master_failed",
            "商品主档案拉取失败，计量单位将仅从流水与库存行提取",
            exc=exc,
            secrets=client.secret_values(),
        )
    goods_index = build_goods_index(raw_goods)

    # 2. 客户/门店主档案（核心表 stores.csv）
    print("[好帮你] 2/8 正在拉取客户档案 → stores.csv ...", file=sys.stderr)
    raw_customers, _cs, _ct = client.fetch_all_pages(
        CUSTOMER_INFO_PATH, {}, warnings_list=warnings_list
    )
    store_rows = transform_stores(raw_customers)

    # 3. 实时库存 + 可选批次效期（核心表 inventory.csv）
    print("[好帮你] 3/8 正在拉取实时分仓库存 → inventory.csv ...", file=sys.stderr)
    raw_stock, _ss, _st = client.fetch_all_pages(
        STOCK_STATS_PATH,
        {
            "brandIdList": [],
            "goodsIdList": [],
            "storageIdList": [],
            "storageGroupIdList": [],
            "supplierIdList": [],
            "goodsCategoryIdList": [],
            "deptIdList": [],
            "groupCols": [],
            "goodsLevelList": [],
            "stockShow": None,
            "goodsStatusList": ["0", "1", "2"],
            "goodsTypeList": [],
            "usableNumStart": "",
            "usableNumEnd": "",
            "usableAmountStart": "",
            "usableAmountEnd": "",
            "isSave": 0,
            "storageTypes": [],
            "buyDeptIdList": [],
        },
        warnings_list=warnings_list,
    )
    raw_shelf: list[dict[str, Any]] = []
    raw_batch: list[dict[str, Any]] = []
    try:
        raw_shelf, _, _ = client.fetch_all_pages(
            SHELF_LIFE_PATH,
            {"stockShow": "0", "rate": 100, "alertRate": 100},
            warnings_list=warnings_list,
        )
    except Exception as exc:
        record_module_warning(
            warnings_list,
            "shelf_life_optional_failed",
            "保质期预警接口不可用，已自动跳过效期合并",
            exc=exc,
            secrets=client.secret_values(),
        )
    try:
        raw_batch, _, _ = client.fetch_all_pages(
            STOCK_BATCH_PATH, {}, warnings_list=warnings_list
        )
    except Exception:
        raw_batch = []
    expiry_index = build_earliest_expiry_index(raw_shelf, raw_batch)
    inv_rows = transform_inventory(
        raw_stock,
        goods_index=goods_index,
        expiry_index=expiry_index,
        snapshot_date=snapshot_date,
    )

    # 4. 销售明细/退货/折扣（核心表 sales.csv，按 7 天切片防超时）
    chunks = iter_date_chunks(start_date, end_date, chunk_days=DATE_CHUNK_DAYS)
    print(
        f"[好帮你] 4/8 正在按 {DATE_CHUNK_DAYS} 天切段拉取销售流水（{start_date} ~ {end_date}，共 {len(chunks)} 段）→ sales.csv ...",
        file=sys.stderr,
    )
    raw_sales_all: list[dict[str, Any]] = []
    for seg_start, seg_end in chunks:
        seg_rows, _seg_sum, _seg_tot = client.fetch_all_pages(
            SALES_FLOW_PATH,
            {"startDate": seg_start, "endDate": seg_end},
            warnings_list=warnings_list,
        )
        raw_sales_all.extend(seg_rows)
    sales_rows, sales_stats = transform_sales(
        raw_sales_all, goods_index=goods_index, warnings_list=warnings_list
    )

    # 官方销售汇总守恒校验（只记录聚合比值，绝不写隐私）
    reconciliation: dict[str, Any] = {
        "sales_rows": sales_stats["rows_out"],
        "skipped_subtotals": sales_stats["skipped_subtotals"],
    }
    try:
        sr_resp = client.post_json(
            SALES_REPORT_PATH,
            {"startDate": start_date, "endDate": end_date, "groupCols": [], "page": 1, "rows": 1},
        )
        sr_sum = (sr_resp.get("data") or {}).get("summary") or {}
        official_sales = _to_dec(sr_sum.get("salesAmount"))
        fetched_sales = _to_dec(sales_stats["net_amount"])
        if official_sales is not None and official_sales != 0 and fetched_sales is not None:
            ratio = float(
                (fetched_sales / official_sales).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
            )
            reconciliation["sales_vs_official_ratio"] = ratio
            if abs(ratio - 1.0) > 0.01:
                warnings_list.append(
                    f"sales_reconciliation_drift: 销售流水净额与官方销售汇总比值={ratio:.4f}，请与财务核对"
                )
    except Exception as exc:
        record_module_warning(
            warnings_list,
            "sales_reconciliation_skipped",
            "官方销售汇总守恒对照接口未响应，明细已正常保留",
            exc=exc,
            secrets=client.secret_values(),
        )

    # 原子落盘核心三表
    atomic_write_csv(out_dir / "stores.csv", STORES_COLUMNS, store_rows)
    atomic_write_csv(out_dir / "inventory.csv", INVENTORY_COLUMNS, inv_rows)
    atomic_write_csv(out_dir / "sales.csv", SALES_COLUMNS, sales_rows)

    extra_counts: dict[str, int] = {}
    if not skip_extended:
        # 5. 客户应收快照 → receivables.csv
        print("[好帮你] 5/8 正在拉取客户应收快照 → receivables.csv ...", file=sys.stderr)
        try:
            raw_ar, _, _ = client.fetch_all_pages(
                AR_REPORT_PATH,
                {
                    "startDate": start_date,
                    "endDate": snapshot_date,
                    "customerStatusList": ["0", "1"],
                    "groupCols": [],
                },
                warnings_list=warnings_list,
            )
            ar_rows = transform_receivables(raw_ar, snapshot_date=snapshot_date)
            atomic_write_csv(out_dir / "receivables.csv", RECEIVABLES_COLUMNS, ar_rows)
            extra_counts["receivables"] = len(ar_rows)
        except Exception as exc:
            _remove_stale_csv(out_dir, "receivables.csv")
            record_module_warning(
                warnings_list,
                "receivables_fetch_failed",
                "客户应收快照拉取失败（已降级跳过）",
                exc=exc,
                secrets=client.secret_values(),
            )

        # 6. 供应商应付快照 → payables.csv
        print("[好帮你] 6/8 正在拉取供应商应付快照 → payables.csv ...", file=sys.stderr)
        try:
            raw_ap, _, _ = client.fetch_all_pages(
                AP_REPORT_PATH,
                {
                    "startDate": start_date,
                    "endDate": snapshot_date,
                    "groupCols": ["supplier_id"],
                },
                warnings_list=warnings_list,
            )
            raw_ap_due: list[dict[str, Any]] = []
            try:
                raw_ap_due, _, _ = client.fetch_all_pages(
                    AP_DUE_PATH,
                    {
                        "startDate": start_date,
                        "endDate": snapshot_date,
                        "groupCols": ["supplier_id"],
                    },
                    warnings_list=warnings_list,
                )
            except Exception:
                raw_ap_due = []
            ap_rows = transform_payables(raw_ap, raw_ap_due, snapshot_date=snapshot_date)
            if ap_rows:
                atomic_write_csv(out_dir / "payables.csv", PAYABLES_COLUMNS, ap_rows)
                extra_counts["payables"] = len(ap_rows)
            else:
                _remove_stale_csv(out_dir, "payables.csv")
        except Exception as exc:
            _remove_stale_csv(out_dir, "payables.csv")
            record_module_warning(
                warnings_list,
                "payables_fetch_failed",
                "供应商应付快照拉取失败（已降级跳过）",
                exc=exc,
                secrets=client.secret_values(),
            )

        # 7. 客户收款与采购流水 → payments.csv & purchases.csv
        print("[好帮你] 7/8 正在拉取客户收款与采购进货流水 → payments.csv / purchases.csv ...", file=sys.stderr)
        try:
            raw_col_all: list[dict[str, Any]] = []
            for seg_start, seg_end in chunks:
                seg_rows, _, _ = client.fetch_all_pages(
                    COLLECTION_ORDERS_PATH,
                    {"billType": "1", "startDate": seg_start, "endDate": seg_end},
                    warnings_list=warnings_list,
                )
                raw_col_all.extend(seg_rows)
            pay_rows = transform_payments(raw_col_all)
            atomic_write_csv(out_dir / "payments.csv", PAYMENTS_COLUMNS, pay_rows)
            extra_counts["payments"] = len(pay_rows)
        except Exception as exc:
            _remove_stale_csv(out_dir, "payments.csv")
            record_module_warning(
                warnings_list,
                "payments_fetch_failed",
                "客户收款单拉取失败（已降级跳过）",
                exc=exc,
                secrets=client.secret_values(),
            )

        try:
            raw_po_all: list[dict[str, Any]] = []
            for seg_start, seg_end in chunks:
                seg_rows, _, _ = client.fetch_all_pages(
                    PURCHASE_FLOW_PATH,
                    {"startDate": seg_start, "endDate": seg_end},
                    warnings_list=warnings_list,
                )
                raw_po_all.extend(seg_rows)
            po_rows = transform_purchases(raw_po_all, goods_index=goods_index)
            atomic_write_csv(out_dir / "purchases.csv", PURCHASES_COLUMNS, po_rows)
            extra_counts["purchases"] = len(po_rows)
        except Exception as exc:
            _remove_stale_csv(out_dir, "purchases.csv")
            record_module_warning(
                warnings_list,
                "purchases_fetch_failed",
                "采购进货流水拉取失败（已降级跳过）",
                exc=exc,
                secrets=client.secret_values(),
            )

        # 8. 总费用明细 → fees.csv
        print("[好帮你] 8/8 正在拉取经营费用明细 → fees.csv ...", file=sys.stderr)
        try:
            raw_fee_all: list[dict[str, Any]] = []
            for seg_start, seg_end in chunks:
                seg_rows, _, _ = client.fetch_all_pages(
                    FEE_DETAIL_PATH,
                    {"startDate": seg_start, "endDate": seg_end},
                    warnings_list=warnings_list,
                )
                raw_fee_all.extend(seg_rows)
            fee_rows = transform_fees(raw_fee_all)
            atomic_write_csv(out_dir / "fees.csv", FEES_COLUMNS, fee_rows)
            extra_counts["fees"] = len(fee_rows)
        except Exception as exc:
            _remove_stale_csv(out_dir, "fees.csv")
            record_module_warning(
                warnings_list,
                "fees_fetch_failed",
                "经营费用明细拉取失败（已降级跳过）",
                exc=exc,
                secrets=client.secret_values(),
            )

    summary = build_summary_report(
        sales_rows=sales_rows,
        inv_rows=inv_rows,
        store_rows=store_rows,
        extra_row_counts=extra_counts,
        start_date=start_date,
        end_date=end_date,
        snapshot_date=snapshot_date,
        warnings_list=warnings_list,
        reconciliation=reconciliation,
    )
    write_secure_json(out_dir / "summary.json", summary)

    print(
        f"[好帮你] 抓取完成 -> {out_dir} | "
        f"销售 {len(sales_rows)} 行 / 库存 {len(inv_rows)} 条 / 客户 {len(store_rows)} 家 / "
        f"应收 {extra_counts.get('receivables', 0)} / 应付 {extra_counts.get('payables', 0)} / "
        f"回款 {extra_counts.get('payments', 0)} / 采购 {extra_counts.get('purchases', 0)} / "
        f"费用 {extra_counts.get('fees', 0)}",
        file=sys.stderr,
    )
    return summary


# ---------------------------------------------------------------------------
# 凭据加载与交互入口（绝不通过命令行 argv 接收密码，绝不落盘明文密码）
# ---------------------------------------------------------------------------

def _load_runtime_creds(args: argparse.Namespace) -> tuple[str, str, str, str, int]:
    """按优先级解析 (base_url, username, password, device_id, fetch_days)。"""
    base_url = (args.host or os.environ.get("SMB_ERP_HOST") or "").strip()
    username = (args.account or os.environ.get("SMB_ERP_ACCOUNT") or "").strip()
    password = os.environ.get("SMB_ERP_PASSWORD") or ""
    device_id = (os.environ.get("SMB_HBN_DEVICE_ID") or "").strip()
    fetch_days = int(args.days) if args.days is not None else 30

    if args.config:
        cfg_path = Path(args.config).expanduser()
        if not cfg_path.is_file():
            raise FileNotFoundError(f"找不到配置文件：{cfg_path}")
        cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        section = cfg.get("haobangni") if isinstance(cfg, dict) else None
        if not isinstance(section, dict):
            raise ValueError("配置文件缺少 `haobangni` 节")
        base_url = base_url or _clean_text(section.get("base_url") or section.get("host"))
        username = username or _clean_text(section.get("username") or section.get("account"))
        password = password or str(section.get("password") or "")
        device_id = device_id or _clean_text(section.get("device_id"))
        if args.days is None and cfg.get("fetch_days"):
            fetch_days = int(cfg["fetch_days"])

    if args.creds_stdin:
        raw_in = _read_stdin_text().strip()
        if raw_in:
            obj = json.loads(raw_in)
            if not isinstance(obj, dict):
                raise ValueError("--creds-stdin 必须传入 JSON 对象")
            base_url = base_url or _clean_text(obj.get("host") or obj.get("base_url"))
            username = username or _clean_text(obj.get("account") or obj.get("username"))
            password = password or str(obj.get("password") or "")
            device_id = device_id or _clean_text(obj.get("device_id"))

    # 独立终端自助模式：缺少参数且处于交互终端时，引导经销商亲自输入（密码无回显、不进历史）
    if sys.stdin.isatty() and (args.interactive or not (base_url and username and password)):
        print("=== 好帮你 D 系列 · 经销商自助只读取数工具 ===", file=sys.stderr)
        print("（严格只读查询，明文密码仅驻内存，绝不保存到磁盘或日志）", file=sys.stderr)
        if not base_url:
            base_url = input("1) 请输入好帮你系统网址（如 http://你的好帮你地址:8001）: ").strip()
        if not username:
            username = input("2) 请输入好帮你登录账号: ").strip()
        if not password:
            password = getpass.getpass("3) 请输入好帮你登录密码（输入时不显示）: ")
        if args.days is None and not args.start_date and not args.config:
            days_in = input("4) 请输入拉取最近天数（直接回车默认 30 天，首次试拉建议 7）: ").strip()
            if days_in.isdigit() and int(days_in) > 0:
                fetch_days = int(days_in)

    if not base_url:
        raise ValueError("缺少好帮你系统地址（请通过 --host、SMB_ERP_HOST、--config 或交互输入提供）")
    if not username or not password:
        raise ValueError("缺少好帮你登录账号或密码（请通过终端无回显交互、--creds-stdin 或 --config 提供）")
    return base_url, username, password, device_id, max(1, fetch_days)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="好帮你 D 系列（浙江奋德 ERP）只读自动拉数脚本（产出标准 8 表 CSV + summary.json）"
    )
    parser.add_argument("--config", default="", help="临时或本地 JSON 配置文件路径（含 haobangni 节）")
    parser.add_argument("--host", default="", help="好帮你系统根地址（如 http://xxx:8001 或 https://xxx）")
    parser.add_argument("--account", default="", help="好帮你登录账号（明文密码绝不接受命令行参数）")
    parser.add_argument("--creds-stdin", action="store_true", help="从 stdin 读取 JSON 凭据对象")
    parser.add_argument("--interactive", action="store_true", help="强制开启终端交互引导输入")
    parser.add_argument(
        "--out-dir",
        default="",
        help="标准 CSV 输出目录（默认读取 DEALER_DATA_DIR 或 ~/.dealer-data/haobangni）",
    )
    parser.add_argument("--days", type=int, default=None, help="拉取最近 N 天数据（默认 30）")
    parser.add_argument("--start-date", default="", help="开始日期 YYYY-MM-DD（优先于 --days）")
    parser.add_argument("--end-date", default="", help="结束日期 YYYY-MM-DD（默认今日）")
    parser.add_argument("--dry-run", action="store_true", help="仅做登录与核心三表只读连通性预检，不落盘")
    parser.add_argument("--skip-extended", action="store_true", help="仅拉取核心三表（跳过应收/应付/回款/采购/费用）")
    parser.add_argument("--timeout", type=float, default=45.0, help="单次 HTTP 请求超时秒数（默认 45）")
    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_console_streams()
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        base_url, username, password, device_id, fetch_days = _load_runtime_creds(args)
        end_d = _to_ymd(args.end_date) or _beijing_today_iso()
        if args.start_date:
            start_d = _to_ymd(args.start_date)
            if not start_d:
                raise ValueError(f"非法 --start-date 格式：{args.start_date!r}（应为 YYYY-MM-DD）")
        else:
            start_d = (date.fromisoformat(end_d) - timedelta(days=fetch_days)).isoformat()

        raw_out = (
            args.out_dir
            or os.environ.get("DEALER_DATA_DIR")
            or os.path.expanduser("~/.dealer-data/haobangni")
        )
        out_dir = Path(raw_out).expanduser().resolve()

        client = HaoBangNiClient(
            base_url=base_url,
            username=username,
            password=password,
            device_id=device_id,
            timeout=args.timeout,
        )
        result = run_fetch(
            client,
            out_dir=out_dir,
            start_date=start_d,
            end_date=end_d,
            dry_run=bool(args.dry_run),
            skip_extended=bool(args.skip_extended),
        )
        print(json.dumps({"ok": True, "system_id": SOURCE_SYSTEM, "out_dir": str(out_dir), "summary": result}, ensure_ascii=False))
        return 0
    except (ValueError, FileNotFoundError, ReadOnlyGuardError, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("已取消抓取", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
