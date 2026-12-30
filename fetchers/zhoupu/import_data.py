#!/usr/bin/env python3
"""数据导入脚本 — 解析 Excel/CSV 并标准化为统一格式"""

from __future__ import annotations

import argparse
import base64
import contextlib
import csv
import hashlib
import json
import math
import os
import re
import shutil
import ssl
import sys
import sys as _smb_sys
import time
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from http.client import HTTPException
from pathlib import Path as _smb_Path
from typing import Any, Callable, Iterable, Sequence, cast
from urllib import error, parse, request

_smb_shared = _smb_Path(__file__).resolve().parent.parent / "_shared"
if _smb_shared.is_dir() and str(_smb_shared) not in _smb_sys.path:
    _smb_sys.path.insert(0, str(_smb_shared))

_SSL_CTX = ssl.create_default_context()

# 定位共享常量目录
SKILL_DIR = os.path.dirname(os.path.abspath(__file__))

from constants import (  # noqa: E402
    COLUMN_ALIASES,
    CONFIG_FILE,
    DATA_DIR,
    FEES_COLUMNS,
    FEES_CSV,
    INVENTORY_COLUMNS,
    INVENTORY_CSV,
    INVENTORY_MOVES_COLUMNS,
    INVENTORY_MOVES_CSV,
    PAYMENTS_COLUMNS,
    PAYMENTS_CSV,
    PURCHASES_COLUMNS,
    PURCHASES_CSV,
    RAW_DIR,
    RECEIVABLES_COLUMNS,
    RECEIVABLES_CSV,
    SALES_COLUMNS,
    SALES_CSV,
    STORES_COLUMNS,
    STORES_CSV,
)
from data_loader import ensure_dirs, safe_float, save_csv  # noqa: E402
from readonly_guard import (  # noqa: E402
    assert_readonly_request,
    redact_secrets,
    validate_http_url,
    write_secure_json,
)

INVENTORY_COLUMNS = [*INVENTORY_COLUMNS, "expiry_lots"]
SALES_COLUMNS = [
    *SALES_COLUMNS,
    "source_base_qty",
    "source_base_unit",
    "source_cost_amount",
    "source_cost_price",
]

DEFAULT_ZHOUPU_HOST = "https://portal.zhoupudata.com"


def normalize_jwt(token: str | None) -> str:
    """统一清理 Bearer 前缀。"""
    raw = (token or "").strip()
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip()
    return raw


def is_placeholder_jwt(token: str | None) -> bool:
    """识别安装包里的占位 JWT。"""
    raw = normalize_jwt(token)
    if not raw:
        return True
    if raw.upper() == "PLACEHOLDER":
        return True
    return any(part.upper() == "PLACEHOLDER" for part in raw.split("."))


def decode_jwt_payload(token: str | None) -> dict[str, Any]:
    """解码 JWT payload（不验签，仅用于读取 cid/uid 等信息）"""
    token = normalize_jwt(token)
    if not token or "." not in token:
        return {}
    parts = token.split(".")
    if len(parts) < 2:
        return {}
    payload = parts[1]
    payload += "=" * (-len(payload) % 4)
    try:
        raw = base64.urlsafe_b64decode(payload.encode("utf-8"))
        obj = json.loads(raw.decode("utf-8"))
    except Exception:
        return {}
    return obj if isinstance(obj, dict) else {}


def pick_first(d: Any, keys: Sequence[str], default: Any = "") -> Any:
    """按候选字段顺序取值，支持大小写忽略"""
    if not isinstance(d, dict):
        return default
    for key in keys:
        if key in d and d[key] not in (None, ""):
            return d[key]
    lower_map = {str(k).lower(): k for k in d}
    for key in keys:
        src = lower_map.get(str(key).lower())
        if src is not None and d[src] not in (None, ""):
            return d[src]
    return default


def to_ymd(value: Any) -> str:
    """将日期时间值转为 YYYY-MM-DD"""
    if value in (None, ""):
        return ""
    text = str(value).strip().replace("T", " ")
    if not text:
        return ""
    # 毫秒时间戳（固定按 Asia/Shanghai 换算业务日，防止 UTC 容器 00:00-07:59 跨日偏移）
    if text.isdigit() and len(text) >= 10:
        try:
            from zoneinfo import ZoneInfo

            ts = int(text[:10])
            return datetime.fromtimestamp(ts, tz=ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d")
        except Exception:
            pass
    # 常见日期格式
    for fmt in (
        "%Y-%m-%d",
        "%Y/%m/%d",
        "%Y.%m.%d",
        "%Y-%m-%d %H:%M:%S",
        "%Y/%m/%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y/%m/%d %H:%M",
    ):
        try:
            return datetime.strptime(text[:19], fmt).strftime("%Y-%m-%d")
        except Exception:
            continue
    # 兜底：取前10位
    if len(text) >= 10:
        return text[:10].replace("/", "-").replace(".", "-")
    return text


def write_csv_with_header(
    filepath: str | os.PathLike[str],
    rows: Iterable[dict[str, Any]],
    fieldnames: Sequence[str],
) -> None:
    """即使 rows 为空也写表头，并通过原子临时文件落 0600 权限（防 0644 竞争窗口与符号链接写入）。"""
    import secrets as _secrets

    parent = os.path.dirname(os.path.abspath(filepath))
    os.makedirs(parent, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(parent, 0o700)
    if os.path.islink(filepath):
        raise RuntimeError(f"安全拦截：拒绝向符号链接写入数据文件 {filepath}")

    tmp_path = os.path.join(parent, f".{os.path.basename(filepath)}.{_secrets.token_hex(6)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(tmp_path, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            if rows:
                writer.writerows(rows)
            f.flush()
        with contextlib.suppress(OSError):
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, filepath)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise


def load_existing_config() -> dict[str, Any]:
    """读取现有配置，避免导入后把 JWT 等运行配置覆盖掉。"""
    if not os.path.exists(CONFIG_FILE):
        return {}
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


class ZhoupuClient:
    """舟谱 API 客户端（JWT 鉴权）"""

    def __init__(
        self,
        jwt_token: str | None,
        cid: str | None = None,
        uid: str | None = None,
        host: str = DEFAULT_ZHOUPU_HOST,
        env_a: str = "",
    ) -> None:
        self.jwt_token = normalize_jwt(jwt_token)
        if is_placeholder_jwt(self.jwt_token):
            raise RuntimeError(
                "当前配置里的舟谱 JWT 还是占位值，请先运行：uv run smb fetch login zhoupu"
            )
        validate_http_url(host, allowed_hosts=("zhoupudata.com",), allow_http=False)
        self.host = host.rstrip("/")
        self.cid = cid
        self.uid = uid
        self.env_a = env_a

    def _headers(self) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.jwt_token}",
            "Content-Type": "application/json;charset=UTF-8",
            "Accept": "application/json, text/plain, */*",
            "apiversion": "51",
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/145.0.0.0 Safari/537.36"
            ),
        }
        if self.cid not in (None, ""):
            headers["cid"] = str(self.cid)
            headers["SaasCid"] = str(self.cid)
        if self.env_a:
            headers["Env-a"] = str(self.env_a)
        return headers

    _RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})

    def request_json(
        self,
        method: str,
        path: str,
        data: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        *,
        max_retries: int = 5,
        base_backoff: float = 1.5,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> tuple[dict[str, Any], int]:
        """发送只读 HTTP 请求并返回 JSON，对 429/502/503/504 及瞬时断链自动指数退避重试。"""
        url = path if path.startswith("http") else f"{self.host}{path}"
        if params:
            qs = parse.urlencode(params)
            url = f"{url}?{qs}"
        assert_readonly_request(
            url,
            method,
            allowed_hosts=("zhoupudata.com",),
            allow_http=False,
        )

        payload = None
        if method.upper() != "GET":
            payload_dict = dict(data or {})
            if self.cid not in (None, "") and "cid" not in payload_dict:
                payload_dict["cid"] = self.cid
            if self.uid not in (None, "") and "uid" not in payload_dict:
                payload_dict["uid"] = self.uid
            payload = json.dumps(payload_dict, ensure_ascii=False).encode("utf-8")

        attempts = max(1, int(max_retries) + 1)
        last_err = None
        for attempt in range(1, attempts + 1):
            req = request.Request(
                url=url,
                data=payload,
                headers=self._headers(),
                method=method.upper(),
            )
            body = ""
            status = 0
            retry_after = None
            try:
                with request.urlopen(req, timeout=35, context=_SSL_CTX) as resp:
                    status = resp.getcode()
                    body = resp.read().decode("utf-8", errors="ignore")
            except error.HTTPError as e:
                status = e.code
                body = e.read().decode("utf-8", errors="ignore")
                try:
                    ra = e.headers.get("Retry-After") if e.headers else None
                    if ra and str(ra).strip().isdigit():
                        retry_after = min(30.0, max(1.0, float(ra)))
                except Exception:
                    retry_after = None
                if status in self._RETRYABLE_STATUSES and attempt < attempts:
                    delay = (
                        retry_after
                        if retry_after is not None
                        else min(25.0, base_backoff * (2 ** (attempt - 1)))
                    )
                    print(
                        f"  ⏳ 舟谱接口瞬时限流/繁忙（HTTP {status}），{delay:.1f}s 后自动重试"
                        f"（第 {attempt}/{attempts - 1} 次）...",
                        file=sys.stderr,
                        flush=True,
                    )
                    sleep_fn(delay)
                    continue
            except (error.URLError, TimeoutError, HTTPException, OSError) as e:
                last_err = e
                if attempt < attempts:
                    delay = min(25.0, base_backoff * (2 ** (attempt - 1)))
                    print(
                        f"  ⏳ 舟谱网络瞬时抖动（{type(e).__name__}），{delay:.1f}s 后自动重试"
                        f"（第 {attempt}/{attempts - 1} 次）...",
                        file=sys.stderr,
                        flush=True,
                    )
                    sleep_fn(delay)
                    continue
                raise RuntimeError(f"网络请求失败（已重试 {attempts - 1} 次）: {e}") from e

            if status in self._RETRYABLE_STATUSES:
                if attempt < attempts:
                    delay = (
                        retry_after
                        if retry_after is not None
                        else min(25.0, base_backoff * (2 ** (attempt - 1)))
                    )
                    print(
                        f"  ⏳ 舟谱接口瞬时繁忙（HTTP {status}），{delay:.1f}s 后自动重试"
                        f"（第 {attempt}/{attempts - 1} 次）...",
                        file=sys.stderr,
                        flush=True,
                    )
                    sleep_fn(delay)
                    continue
                raise RuntimeError(f"舟谱接口多次重试后仍返回 HTTP {status}: {url}")

            if not body:
                if status >= 400:
                    raise RuntimeError(f"舟谱接口返回错误且响应为空（HTTP {status}）: {url}")
                return {}, status
            try:
                return json.loads(body), status
            except Exception as exc:
                raise RuntimeError(f"接口返回非 JSON（HTTP {status}）: {url}") from exc

        raise RuntimeError(f"舟谱接口多次重试仍失败: {last_err or url}")

    @staticmethod
    def extract_records(resp: Any) -> tuple[list[Any], int]:
        """从常见分页结构中提取 records 和 total"""
        if not isinstance(resp, dict):
            return [], 0
        container = resp.get("data")
        if container is None:
            container = resp.get("obj")
        if container is None:
            container = resp.get("result")

        if isinstance(container, list):
            return container, len(container)
        if not isinstance(container, dict):
            return [], 0

        records: list[Any] = []
        for key in ("records", "rows", "list", "items"):
            if isinstance(container.get(key), list):
                records = container.get(key) or []
                break

        # 严禁把分页大小字段 "size" 误当成总条数，也严禁在缺少 total 时把本页条数冒充 total
        # （否则会导致库存等不返回 total 的接口在第 1 页 100 条处被静默截断）
        total = pick_first(
            container,
            ("total", "totalCount", "totalNum", "totalRecords", "totalElements", "count"),
            0,
        )
        try:
            total = int(total)
        except Exception:
            total = 0
        if total < 0:
            total = 0
        return records, total

    @staticmethod
    def _extract_server_page_size(resp: Any) -> int:
        """提取服务端响应中显式回传的分页大小（用于识别服务端页长上限钳制）。"""
        if not isinstance(resp, dict):
            return 0
        container = resp.get("data")
        if container is None:
            container = resp.get("obj")
        if container is None:
            container = resp.get("result")
        if not isinstance(container, dict):
            return 0
        raw_sz = pick_first(container, ("size", "pageSize"), 0)
        try:
            sz = int(raw_sz)
        except Exception:
            return 0
        return sz if sz > 0 else 0

    def fetch_paged(
        self,
        path: str,
        base_payload: dict[str, Any] | None,
        page_size: int = 200,
        name: str = "接口",
    ) -> list[Any]:
        """分页拉全量 records（默认每页 200 条，防服务端页长钳制与整页 SHA-256 重复熔断）"""
        all_records: list[Any] = []
        page = 1
        req_page_size = max(1, int(page_size or 200))
        effective_page_size = req_page_size
        observed_total = 0
        last_signature: str | None = None

        while page <= 500:
            payload = dict(base_payload or {})
            payload["current"] = page
            payload["pageNum"] = page
            payload["pageSize"] = req_page_size
            payload["size"] = req_page_size

            resp: dict[str, Any] = {}
            status = 0
            for page_try in range(1, 4):
                resp, status = self.request_json("POST", path, data=payload)
                code = pick_first(resp, ("code",), 0)
                if code in (0, 200, "0", "200"):
                    break
                msg = str(pick_first(resp, ("message", "eMessage", "errorDescription"), "接口报错"))
                is_transient_code = str(code) in {"429", "500", "502", "503", "504"} or any(
                    k in msg.lower() for k in ("internal error", "timeout", "busy", "too many")
                )
                if is_transient_code and page_try < 3:
                    wait_s = 2.0 * page_try
                    print(
                        f"  ⏳ {name} 第 {page} 页服务端瞬时异常（code={code}），"
                        f"{wait_s:.1f}s 后重试（第 {page_try}/2 次）...",
                        file=sys.stderr,
                        flush=True,
                    )
                    time.sleep(wait_s)
                    continue
                raise RuntimeError(f"{name}失败（HTTP {status} / code={code}）: {msg}")

            records, raw_total = self.extract_records(resp)
            if raw_total > observed_total:
                observed_total = raw_total
            # 若服务端对请求的页长做上限钳制（如请求 200 但服务端限制 100），
            # 自动向下校准 effective_page_size，避免首轮被 len(records) < page_size 误判为末页。
            server_sz = self._extract_server_page_size(resp)
            if 0 < server_sz < effective_page_size:
                effective_page_size = server_sz
            elif (
                page == 1
                and observed_total > len(records)
                and 0 < len(records) < effective_page_size
            ):
                effective_page_size = len(records)

            print(f"  {name} 第{page}页: {len(records)} 条", flush=True)
            if (
                page == 1
                or page % 10 == 0
                or (observed_total and len(all_records) + len(records) >= observed_total)
                or len(records) < effective_page_size
            ):
                total_txt = f" / 共 {observed_total} 条" if observed_total else ""
                print(
                    f"[舟谱抓取] {name} 第 {page} 页（本段已拉 {len(all_records) + len(records)} 条"
                    f"{total_txt}）",
                    file=sys.stderr,
                    flush=True,
                )

            if not records:
                break

            # 防止接口不识别分页参数导致死循环：对整页记录计算完整 SHA-256 指纹，
            # 绝不截断前 N 字符（舟谱实时库存接口按 key 排序后前 300 字符完全一致，
            # 截断会导致第 2 页误判重复而静默丢弃后续全部库存）。
            signature = hashlib.sha256(
                json.dumps(records, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
            ).hexdigest()
            if signature == last_signature:
                break
            last_signature = signature

            all_records.extend(records)
            if observed_total > 0:
                if len(all_records) >= observed_total:
                    break
            elif len(records) < effective_page_size:
                break
            page += 1
            time.sleep(0.25)
        else:
            print(
                f"  ⚠️ 警告：{name} 已达到 500 页抓取上限（共 {len(all_records)} 条），"
                "可能存在截断，建议缩小时间范围分段拉取",
                file=sys.stderr,
                flush=True,
            )

        if observed_total > 0 and len(all_records) < observed_total:
            print(
                f"  ⚠️ 警告：{name} 已收 {len(all_records)}/{observed_total} 条，"
                "少于服务端声明总数，请复核是否发生截断",
                file=sys.stderr,
                flush=True,
            )

        return all_records


def build_goods_index(
    goods_records: Iterable[Any],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """构建商品索引，补全 category/brand/基本单位成本（绝不把箱/包装进价混作基本单位成本）"""
    by_id: dict[str, dict[str, Any]] = {}
    by_name: dict[str, dict[str, Any]] = {}
    for g in goods_records:
        gid = pick_first(g, ("goodsId", "id", "skuId", "articleNumber", "barcode"), "")
        name = pick_first(g, ("goodsName", "name", "skuName"), "")
        raw_base_cost = pick_first(
            g,
            (
                "basePurchase",
                "baseCostPrice",
                "costPrice",
                "purchasePrice",
            ),
            None,
        )
        if raw_base_cost in (None, ""):
            base_cost = 0.0
        else:
            parsed_bc, bc_bad = _clean_number_strict(raw_base_cost)
            if bc_bad:
                raise ValueError(f"商品档案进价格式非法: {raw_base_cost!r}")
            base_cost = float(parsed_bc) if parsed_bc is not None else 0.0
        item: dict[str, Any] = {
            "sku_id": str(gid) if gid not in (None, "") else "",
            "sku_name": str(name) if name not in (None, "") else "",
            "category": str(pick_first(g, ("goodsTypeName", "categoryName", "category"), "") or ""),
            "brand": str(pick_first(g, ("brandName", "brand"), "") or ""),
            "cost_price": base_cost if base_cost > 0 else None,
            "base_unit": str(pick_first(g, ("baseUnitName", "unitName"), "") or ""),
        }
        if item["sku_id"]:
            by_id[item["sku_id"]] = item
        if item["sku_name"]:
            by_name[item["sku_name"]] = item
    return by_id, by_name


def _clean_number_strict(val: Any) -> tuple[float | None, bool]:
    """严格数值清洗，返回 (float_or_none, is_invalid)。严禁把 '待结算' 等非数字文本静默清零。"""
    if val in (None, ""):
        return None, False
    if isinstance(val, bool):
        return None, True
    if isinstance(val, (int, float)):
        fval = float(val)
        return (fval, False) if math.isfinite(fval) else (None, True)
    s = str(val).replace(",", "").replace("%", "").replace("¥", "").replace("￥", "").strip()
    if not s:
        return None, False
    m = re.match(r"^([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)", s)
    if not m:
        return None, True
    try:
        parsed = float(m.group(1))
    except ValueError:
        return None, True
    return (parsed, False) if math.isfinite(parsed) else (None, True)


def _clean_number(val: Any) -> float:
    """清洗舟谱数值字段：去逗号、去单位文字、去百分号，并完整保留科学计数法指数。"""
    num, _bad = _clean_number_strict(val)
    return num if num is not None else 0


def pick_number(d: Any, keys: Sequence[str], default: float = 0, skip_zero: bool = False) -> float:
    """按候选字段顺序取数值；skip_zero=True 时跳过 0，继续找后备字段。"""
    for key in keys:
        raw = pick_first(d, (key,), None)
        if raw in (None, ""):
            continue
        value, bad = _clean_number_strict(raw)
        if bad or value is None:
            continue
        if skip_zero and value == 0:
            continue
        return value
    return default


def _pick_first_raw(d: Any, keys: Sequence[str]) -> Any:
    for key in keys:
        raw = pick_first(d, (key,), None)
        if raw not in (None, ""):
            return raw
    return None


def normalize_sales_rows(
    sales_records: Iterable[Any],
    goods_index_by_id: dict[str, dict[str, Any]],
    goods_index_by_name: dict[str, dict[str, Any]],
    default_date: str,
) -> list[dict[str, Any]]:
    """舟谱销售记录 -> 标准 sales.csv

    数据源已从 /toliman/report/sales/summary（按 SKU 聚合）切换为
    /toliman/report/sales/detail（订单×SKU 明细）。后者每条记录是一行订单明细，
    含真实订单号、业务员、配送员、促销/常规标记、6 个时间节点、退货、签收差异等。
    """
    rows: list[dict[str, Any]] = []
    for idx, src in enumerate(sales_records, 1):
        row = dict.fromkeys(SALES_COLUMNS, "")

        row["order_id"] = (
            str(
                pick_first(
                    src,
                    (
                        "orderId",
                        "orderNo",
                        "billNo",
                        "saleOrderNo",
                        "salesOrderNo",
                        "documentId",
                        "id",
                    ),
                    "",
                )
            )
            or f"ZP-{idx}"
        )
        row["origin_order_no"] = str(pick_first(src, ("originStr", "originNo", "outerOrderNo"), ""))
        # originStr 是本单业务号，不能把它当成退货关联的销售单号。
        row["line_no"] = str(pick_first(src, ("line_no", "lineNo")))
        row["order_doc_no"] = str(pick_first(src, ("order_doc_no", "originalSalesOrderNo")))
        row["order_line_no"] = str(pick_first(src, ("order_line_no", "originalSalesOrderLineNo")))
        row["order_date"] = (
            to_ymd(
                pick_first(
                    src,
                    (
                        "orderDate",
                        "workDate",
                        "billDate",
                        "saleDate",
                        "submitTime",
                        "submitTimeFrom",
                        "createTime",
                        "date",
                    ),
                    default_date,
                )
            )
            or default_date
        )
        row["store_id"] = str(
            pick_first(src, ("consumerId", "customerId", "storeId", "buyerId"), "")
        )
        row["store_name"] = str(
            pick_first(src, ("consumerName", "customerName", "storeName", "buyerName"), "")
        )
        row["sku_id"] = str(
            pick_first(src, ("goodsId", "skuId", "productId", "articleNumber", "barcode"), "")
        )
        row["sku_name"] = str(pick_first(src, ("goodsName", "skuName", "name", "productName"), ""))
        row["category"] = str(
            pick_first(src, ("categoryName", "goodsTypeName", "category", "typeName"), "")
        )
        row["brand"] = str(pick_first(src, ("brandName", "brand"), ""))

        # 显式识别订单/结算状态，绝不把作废或待财务确认订单静默记作已确认成交
        raw_state_txt = " ".join(
            str(
                pick_first(
                    src,
                    (k,),
                    "",
                )
            )
            for k in (
                "orderStateName",
                "orderState",
                "settlementStateName",
                "settlementState",
                "statusName",
                "status",
            )
        ).lower()
        fin_amount_raw = pick_number(src, ("financeSalesAmount",), 0, skip_zero=True)
        plan_amount_raw = pick_number(src, ("salesPlanAmount", "planAmount"), 0, skip_zero=True)
        if any(
            tok in raw_state_txt
            for tok in ("作废", "已取消", "取消", "关闭", "驳回", "cancel", "void")
        ):
            order_status = "cancelled"
        elif any(
            tok in raw_state_txt
            for tok in (
                "待审",
                "待审核",
                "待财务",
                "待确认",
                "草稿",
                "未审",
                "未确认",
                "pending",
                "draft",
            )
        ) or (fin_amount_raw == 0 and plan_amount_raw != 0):
            order_status = "pending"
        else:
            order_status = "confirmed"
        row["order_status"] = order_status

        # detail 端点字段名跟 summary 略有差别，做并集兼容；严格保持基本单位口径一致。
        qty_keys = (
            "financeSalesBaseQuantity",
            "financeSalesQuantity",
            "salesPlanBaseQuantity",
            "salesPlanQuantity",
            "planBaseQuantity",
            "planQuantity",
            "saleNum",
            "quantity",
            "qty",
            "num",
        )
        raw_qty = _pick_first_raw(src, qty_keys)
        raw_qty_present = raw_qty is not None
        qty_parsed, qty_bad = _clean_number_strict(raw_qty)
        qty = qty_parsed if qty_parsed is not None else 0.0
        base_qty_present = pick_first(src, ("financeSalesBaseQuantity",), None) is not None
        trade_qty_only = (
            not base_qty_present and pick_first(src, ("financeSalesQuantity",), None) is not None
        )
        price_keys = (
            ("salePrice", "unitPrice", "price")
            if trade_qty_only
            else ("baseSalesPrice", "salePrice", "unitPrice", "price")
        )
        raw_price = _pick_first_raw(src, price_keys)
        raw_price_present = raw_price is not None
        price_parsed, price_bad = _clean_number_strict(raw_price)
        unit_price = price_parsed if price_parsed is not None else 0.0
        amount_keys = (
            "financeSalesAmount",
            "salesPlanAmount",
            "planAmount",
            "saleAmount",
            "amount",
            "totalAmount",
        )
        raw_amount = _pick_first_raw(src, amount_keys)
        raw_amount_present = raw_amount is not None
        amount_parsed, amount_bad = _clean_number_strict(raw_amount)
        amount = amount_parsed if amount_parsed is not None else 0.0
        # 商品档案只补描述字段，当前进价不能替代历史销售成本。
        goods_ref = None
        if row["sku_id"]:
            goods_ref = goods_index_by_id.get(row["sku_id"])
        if not goods_ref and row["sku_name"]:
            goods_ref = goods_index_by_name.get(row["sku_name"])
        if goods_ref:
            if not row["category"]:
                row["category"] = goods_ref.get("category", "")
            if not row["brand"]:
                row["brand"] = goods_ref.get("brand", "")
            if not row["sku_id"]:
                row["sku_id"] = goods_ref.get("sku_id", "")

        if trade_qty_only:
            row["unit_basis"] = str(pick_first(src, ("unitName", "unit"), ""))
        else:
            row["unit_basis"] = str(
                pick_first(src, ("baseUnitName",))
                or (goods_ref.get("base_unit", "") if goods_ref else "")
                or pick_first(src, ("unitName", "unit"))
            )

        if qty_bad:
            row["quantity"] = str(raw_qty).strip()
        else:
            row["quantity"] = str(round(qty, 4)) if qty else ("0" if raw_qty_present else "")
        # 严守显式 0（如免费赠品 0 元）与缺失 None 及非法文本区分：
        # 非法原串透传给下游 Fail-Closed 拒收
        if price_bad:
            row["unit_price"] = str(raw_price).strip()
        else:
            row["unit_price"] = (
                str(round(unit_price, 4)) if unit_price else ("0.00" if raw_price_present else "")
            )
        if amount_bad:
            row["amount"] = str(raw_amount).strip()
        else:
            row["amount"] = (
                str(round(amount, 2)) if amount else ("0.00" if raw_amount_present else "")
            )
        # 单独保留交易凭据的原始精度，标准金额、数量和补全列不能替代来源值。
        raw_cost = pick_first(src, ("baseCostPrice",), None)
        raw_total = pick_first(src, ("financeCostAmount",), None)
        row["source_base_unit"] = str(pick_first(src, ("baseUnitName",))).strip()
        base_qty_text = str(pick_first(src, ("financeSalesBaseQuantity",))).strip()
        row["source_base_qty"] = base_qty_text.removesuffix(row["source_base_unit"]).strip()
        row["source_cost_price"] = str(raw_cost) if raw_cost is not None else ""
        row["source_cost_amount"] = str(raw_total) if raw_total is not None else ""
        if raw_cost not in (None, ""):
            cost_num, cost_bad = _clean_number_strict(raw_cost)
            row["cost_price"] = str(raw_cost).strip() if cost_bad else str(cost_num)
        if raw_total not in (None, ""):
            tot_num, tot_bad = _clean_number_strict(raw_total)
            row["cost_amount"] = (
                str(raw_total).strip()
                if tot_bad
                else str(Decimal(str(tot_num)).quantize(Decimal("0.01"), ROUND_HALF_UP))
            )
        confidence = pick_first(src, ("data_confidence", "dataConfidence"))
        if confidence:
            row["data_confidence"] = confidence
        elif not base_qty_present:
            row["data_confidence"] = "unverified_cost"
        elif raw_total is not None:
            row["data_confidence"] = "financeCostAmount"
        elif raw_cost is not None:
            row["data_confidence"] = "baseCostPrice"
        raw_profit = pick_first(src, ("financeProfit",), None)
        if raw_profit not in (None, ""):
            prof_num, prof_bad = _clean_number_strict(raw_profit)
            row["gross_profit"] = (
                str(raw_profit).strip()
                if prof_bad
                else str(Decimal(str(prof_num)).quantize(Decimal("0.01"), ROUND_HALF_UP))
            )

        # 舟谱不记配送/促销费金额，保留列名置空，等客户手填或使用代理变量
        row["delivery_cost"] = ""
        row["promotion_cost"] = ""

        # —— 订单级新字段 ——
        row["salesman_id"] = str(pick_first(src, ("salesmanId",), ""))
        row["salesman_name"] = str(pick_first(src, ("salesmanName",), ""))
        row["deliver_id"] = str(pick_first(src, ("deliverId",), ""))
        row["deliver_name"] = str(pick_first(src, ("deliverName",), ""))
        row["business_attr"] = str(pick_first(src, ("businessAttr",), ""))
        row["business_attr_name"] = str(pick_first(src, ("businessAttrName",), ""))
        row["area_id"] = str(pick_first(src, ("areaId",), ""))
        row["area_name"] = str(pick_first(src, ("areaName",), ""))
        row["warehouse"] = str(pick_first(src, ("warehouseName", "warehouse"), ""))
        row["store_group"] = str(pick_first(src, ("groupName",), ""))
        row["store_grade"] = str(pick_first(src, ("gradeName",), ""))
        row["settle_method"] = str(pick_first(src, ("settleMethodName", "settleMethod"), ""))
        row["bill_from"] = str(pick_first(src, ("billFrom", "billFromName"), ""))
        row["dept_name"] = str(pick_first(src, ("deptName",), ""))
        row["order_note"] = str(pick_first(src, ("orderNote", "remark"), ""))
        # 门店联系人/电话属于 PII，当前分析技能不使用；保留列名但不写入真实值。
        row["contact_name"] = ""
        row["contact_tel"] = ""

        # —— 时间链 ——
        for col, keys in (
            ("submit_time", ("submitTime",)),
            ("approve_time", ("approveTime",)),
            ("stock_time", ("stockTime",)),
            ("sign_time", ("signTime",)),
            ("settle_time", ("settleTime",)),
            ("complete_time", ("completeTime",)),
        ):
            val = pick_first(src, keys, "")
            row[col] = str(val).replace("T", " ").strip() if val not in (None, "") else ""

        # —— 退货 / 签收差异 ——
        # 实测舟谱 /toliman/report/sales/detail 端点逐行携带
        # financeReturnAmount / financeReturnBaseQuantity，
        # 未发生退货的行其 JSON 值为 ""（空串）或 null（None）；
        # 仅在本函数（舟谱 API JSON 专用）且源记录显式包含该键时规范为 "0.00"/"0"，
        # 若源接口根本不含退货键（如无退货列的汇总接口）则保持空串（严守 NULL ≠ 0）。
        raw_ret_amt = pick_first(src, ("financeReturnAmount", "returnAmount"), None)
        has_ret_amt_key = ("financeReturnAmount" in src) or ("returnAmount" in src)
        if raw_ret_amt not in ("", None):
            ret_amt_num, ret_amt_bad = _clean_number_strict(raw_ret_amt)
            row["return_amount"] = (
                str(raw_ret_amt).strip()
                if ret_amt_bad
                else str(round(float(cast(Any, ret_amt_num)), 2))
            )
        elif has_ret_amt_key:
            row["return_amount"] = "0.00"
        else:
            row["return_amount"] = ""

        raw_ret_qty = pick_first(src, ("financeReturnBaseQuantity", "returnQuantity"), None)
        has_ret_qty_key = ("financeReturnBaseQuantity" in src) or ("returnQuantity" in src)
        if raw_ret_qty not in ("", None):
            ret_qty_num, ret_qty_bad = _clean_number_strict(raw_ret_qty)
            row["return_quantity"] = (
                str(raw_ret_qty).strip()
                if ret_qty_bad
                else str(round(float(cast(Any, ret_qty_num)), 4))
            )
        elif has_ret_qty_key:
            row["return_quantity"] = "0"
        else:
            row["return_quantity"] = ""

        raw_sda = pick_first(src, ("signDifferenceAmount",), "")
        if raw_sda not in ("", None):
            sda_num, sda_bad = _clean_number_strict(raw_sda)
            row["sign_diff_amount"] = (
                str(raw_sda).strip() if sda_bad else str(round(float(sda_num or 0), 2))
            )
        else:
            row["sign_diff_amount"] = ""
        raw_sdq = pick_first(src, ("signDifferenceBaseQuantity",), "")
        if raw_sdq not in ("", None):
            sdq_num, sdq_bad = _clean_number_strict(raw_sdq)
            row["sign_diff_quantity"] = (
                str(raw_sdq).strip() if sdq_bad else str(round(float(sdq_num or 0), 4))
            )
        else:
            row["sign_diff_quantity"] = ""
        row["source_system"] = "zhoupu"
        row["source_table"] = "toliman_report_sales_detail"
        if row["return_amount"] or row["return_quantity"]:
            row["return_source"] = "zhoupu_sales_detail_inline"

        rows.append(row)
    return auto_fill_computed(rows, "sales")


_BatchExpiryIndex = dict[tuple[str, str], list[dict[str, Any]]]


def build_batch_expiry_index(
    batch_records: Iterable[Any] | None,
) -> tuple[_BatchExpiryIndex, _BatchExpiryIndex]:
    """从舟谱批次实时库存 (/toliman/stock/report/query-realtime-stock-batch) 保留批次效期和数量。

    仅统计实物库存 > 0 的在库批次，按 (warehouseId, goodsId) 与 (warehouseName, goodsId)
    双键匹配主库存。单列最早效期用于预警，批次明细用于清库测算。
    """
    by_wh_id: _BatchExpiryIndex = {}
    by_wh_name: _BatchExpiryIndex = {}
    for rec in batch_records or []:
        raw_qty = pick_first(
            rec,
            ("physicalAllBaseQuantity", "physicalQuantity"),
            None,
        )
        available = pick_first(rec, ("availableAllBaseQuantity", "availableQuantity"), "")
        raw_eff_qty = raw_qty if raw_qty not in (None, "") else available
        if raw_eff_qty in (None, ""):
            continue
        eff_qty_num, eff_qty_bad = _clean_number_strict(raw_eff_qty)
        if eff_qty_bad:
            raise ValueError(f"批次库存数量格式非法: {raw_eff_qty!r}")
        if eff_qty_num is None or eff_qty_num <= 0:
            continue
        exp = to_ymd(
            pick_first(rec, ("expiredDate", "expiryDate", "expireDate", "shelfLifeDate"), "")
        )
        if not exp or len(exp) < 10:
            continue
        gid = str(pick_first(rec, ("goodsId", "skuId", "productId"), "")).strip()
        if not gid:
            continue
        wh_id = str(pick_first(rec, ("warehouseId",), "")).strip()
        wh_name = str(pick_first(rec, ("warehouseName", "warehouse"), "")).strip()
        lot: dict[str, Any] = {
            "expiry_date": exp,
            "on_hand": str(raw_qty) if raw_qty not in (None, "") else None,
            "available": available,
        }
        if wh_id:
            by_wh_id.setdefault((wh_id, gid), []).append(lot)
        if wh_name:
            by_wh_name.setdefault((wh_name, gid), []).append(lot)
    return by_wh_id, by_wh_name


def normalize_inventory_rows(
    inv_records: Iterable[Any],
    goods_index_by_id: dict[str, dict[str, Any]],
    goods_index_by_name: dict[str, dict[str, Any]],
    batch_expiry_by_id: dict[tuple[str, str], list[dict[str, Any]]] | None = None,
    batch_expiry_by_name: dict[tuple[str, str], list[dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """舟谱库存记录 -> 标准 inventory.csv
    真实API: /toliman/stock/report/query-realtime-stock-search
             + /toliman/stock/report/query-realtime-stock-batch（合并最早效期）
    关键字段: physicalQuantity(实物库存), availableQuantity(可售库存), baseCostPrice(移动平均成本),
              physicalCostAmount(成本总额), brandName, categoryName, warehouseName, expiredDate
    """
    exp_by_id = batch_expiry_by_id or {}
    exp_by_name = batch_expiry_by_name or {}
    rows: list[dict[str, Any]] = []
    for src in inv_records:
        row = dict.fromkeys(INVENTORY_COLUMNS, "")
        row["sku_id"] = str(
            pick_first(src, ("goodsId", "skuId", "productId", "articleNumber", "barcode"), "")
        )
        row["sku_name"] = str(pick_first(src, ("goodsName", "skuName", "name", "productName"), ""))
        row["category"] = str(
            pick_first(
                src, ("categoryName", "typeNameLevel", "goodsTypeName", "category", "typeName"), ""
            )
        )
        row["brand"] = str(pick_first(src, ("brandName", "brand"), ""))

        # 舟谱实时库存接口: physicalQuantity=实物数量, availableQuantity=可用数量
        # 严格区分显式 0（有库存字段且值为 0）与真正缺失（None/"" → 留空待核），
        # 且绝不把 availableQuantity 混作实物 quantity
        raw_qty = pick_first(
            src,
            (
                "physicalQuantity",
                "physicalAllBaseQuantity",
                "stockQty",
                "stockNum",
                "quantity",
                "qty",
                "num",
            ),
            None,
        )
        qty_present = raw_qty not in (None, "")
        qty_parsed, qty_bad = _clean_number_strict(raw_qty)
        qty = qty_parsed if qty_parsed is not None else 0.0
        raw_avail = pick_first(
            src,
            ("availableQuantity", "availableBaseQuantity", "availableAllBaseQuantity"),
            None,
        )
        avail_present = raw_avail not in (None, "")
        avail_parsed, avail_bad = _clean_number_strict(raw_avail)
        avail_qty = avail_parsed if avail_parsed is not None else 0.0

        # 仅取移动平均基本单位成本（绝不把 pkgCostPrice 整箱成本或 baseReferenceCostPrice
        # 参考成本混作记账成本！）
        raw_unit_cost = pick_first(
            src,
            ("baseCostPrice", "unitCost", "costPrice", "purchasePrice", "basePurchase"),
            None,
        )
        uc_parsed, uc_bad = _clean_number_strict(raw_unit_cost)
        unit_cost = uc_parsed if uc_parsed is not None else 0.0
        # physicalCostAmount=实物库存移动平均成本总额
        # （严禁混用 physicalReferenceCostAmount 参考成本总额）
        raw_total_value = pick_first(
            src,
            (
                "physicalCostAmount",
                "availableCostAmount",
                "stockAmount",
                "totalValue",
                "stockValue",
                "amount",
            ),
            None,
        )
        tv_parsed, tv_bad = _clean_number_strict(raw_total_value)
        total_value = tv_parsed if tv_parsed is not None else 0.0

        goods_ref = None
        if row["sku_id"]:
            goods_ref = goods_index_by_id.get(row["sku_id"])
        if not goods_ref and row["sku_name"]:
            goods_ref = goods_index_by_name.get(row["sku_name"])
        if goods_ref:
            if not row["category"]:
                row["category"] = goods_ref.get("category", "")
            if not row["brand"]:
                row["brand"] = goods_ref.get("brand", "")
            if not row["sku_id"]:
                row["sku_id"] = goods_ref.get("sku_id", "")

        if (
            raw_total_value in (None, "")
            and not tv_bad
            and not qty_bad
            and qty_present
            and qty > 0
            and not uc_bad
            and unit_cost > 0
        ):
            total_value = qty * unit_cost

        row["quantity"] = (
            str(raw_qty).strip() if qty_bad else (str(round(qty, 4)) if qty_present else "")
        )
        row["available_quantity"] = (
            str(raw_avail).strip()
            if avail_bad
            else (str(round(avail_qty, 4)) if avail_present else "")
        )
        row["unit_cost"] = (
            str(raw_unit_cost).strip()
            if uc_bad
            else (str(round(unit_cost, 4)) if unit_cost > 0 else "")
        )
        row["total_value"] = (
            str(raw_total_value).strip()
            if tv_bad
            else (
                str(round(total_value, 2))
                if (total_value > 0 or (not qty_bad and qty_present and qty == 0 and unit_cost > 0))
                else ""
            )
        )
        row["unit_basis"] = str(
            pick_first(src, ("baseUnitName", "goodsBaseUnitName", "unitName", "unit"), "")
            or (goods_ref.get("base_unit", "") if goods_ref else "")
        )
        wh_id = str(pick_first(src, ("warehouseId",), "")).strip()
        wh_name = str(
            pick_first(
                src,
                ("warehouseName", "warehouse", "consumerWarehouseName", "storehouseName"),
                "",
            )
        ).strip()
        exp_val = to_ymd(
            pick_first(src, ("expiredDate", "expiryDate", "expireDate", "shelfLifeDate"), "")
        )
        lots = exp_by_id.get((wh_id, row["sku_id"])) or exp_by_name.get((wh_name, row["sku_id"]))
        if lots:
            exp_val = min(lot["expiry_date"] for lot in lots)
            row["expiry_lots"] = json.dumps(lots, ensure_ascii=False)
        elif exp_val:
            row["stock_basis"] = "earliest_expiry_only"
        row["expiry_date"] = exp_val
        row["last_sale_date"] = to_ymd(
            pick_first(src, ("lastSaleDate", "latestSaleDate", "lastOutDate"), "")
        )
        row["avg_daily_sales"] = (
            str(safe_float(pick_first(src, ("avgDailySales", "avgDailySale", "dailySales"), 0)))
            if pick_first(src, ("avgDailySales", "avgDailySale", "dailySales"), "")
            not in ("", None)
            else ""
        )
        row["days_of_stock"] = (
            str(safe_float(pick_first(src, ("daysOfStock", "stockDays", "availableDays"), 0)))
            if pick_first(src, ("daysOfStock", "stockDays", "availableDays"), "") not in ("", None)
            else ""
        )
        row["warehouse"] = wh_name
        rows.append(row)
    return rows


def normalize_receivables_rows(
    ar_records: Iterable[Any] | None, snapshot_date: str
) -> list[dict[str, Any]]:
    """舟谱客户应收汇总 (/toliman/funds/receipt-note-summary) -> 标准 receivables.csv"""
    rows: list[dict[str, Any]] = []
    for src in ar_records or []:
        store_id = str(
            pick_first(src, ("settlerId", "traderId", "settlerCode", "traderCode"), "")
        ).strip()
        store_name = str(pick_first(src, ("settlerName", "traderName"), "")).strip()
        if not store_id and not store_name:
            continue
        raw_left = pick_first(src, ("leftAmount",), None)
        if raw_left in (None, ""):
            continue
        row = dict.fromkeys(RECEIVABLES_COLUMNS, "")
        row["snapshot_date"] = snapshot_date
        row["store_id"] = store_id
        row["store_name"] = store_name
        for dst_k, src_k in (
            ("begin_balance", "beginAmount"),
            ("period_ar", "receiptAmount"),
            ("period_paid", "receiptPaidAmount"),
            ("balance", "leftAmount"),
        ):
            val = pick_first(src, (src_k,), None)
            if val not in (None, ""):
                v_num, v_bad = _clean_number_strict(val)
                if v_bad:
                    row[dst_k] = str(val).strip()
                else:
                    dec_v = Decimal(str(v_num)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                    row[dst_k] = f"{dec_v:.2f}"
        days_raw = pick_first(src, ("daysSinceLastSale",), None)
        if days_raw not in (None, ""):
            try:
                row["days_since_last_sale"] = str(round(_clean_number(days_raw)))
            except Exception:
                row["days_since_last_sale"] = ""
        row["salesman_name"] = str(
            pick_first(src, ("salesmanName", "traderManagerName"), "")
        ).strip()
        row["area_name"] = str(pick_first(src, ("areaName",), "")).strip()
        rows.append(row)
    return rows


def normalize_payments_rows(inout_records: Iterable[Any] | None) -> list[dict[str, Any]]:
    """舟谱资金收支明细 (/saas/pro/account/list-account-in-out-detail) -> 标准 payments.csv"""
    rows: list[dict[str, Any]] = []
    seen_ids: set[tuple[str, ...]] = set()
    for _idx, src in enumerate(inout_records or [], 1):
        bill_type = str(pick_first(src, ("billType",), "")).strip().upper()
        if bill_type == "INIT":
            continue
        state_txt = str(pick_first(src, ("state", "stateName"), "")).strip().lower()
        if any(tok in state_txt for tok in ("cancel", "void", "作废", "取消", "驳回")):
            continue
        bill_id = str(pick_first(src, ("billId", "id"), "")).strip()
        bill_str = str(pick_first(src, ("billStr", "billNo"), "")).strip()
        acct_id = str(pick_first(src, ("accountId", "accountCode"), "")).strip()
        work_raw = pick_first(src, ("workTime", "arrivalTime", "operateTime"), "")
        raw_inc_s = str(pick_first(src, ("income",), "") or "").strip()
        raw_exp_s = str(pick_first(src, ("expenditure",), "") or "").strip()
        raw_fee_s = str(pick_first(src, ("feeAmount",), "") or "").strip()
        rel_str = str(pick_first(src, ("relatedBillStr",), "")).strip()
        dedup_key = (
            bill_id,
            bill_str,
            bill_type,
            acct_id,
            str(work_raw),
            raw_inc_s,
            raw_exp_s,
            raw_fee_s,
            rel_str,
        )
        if bill_id and dedup_key in seen_ids:
            continue
        seen_ids.add(dedup_key)

        biz_date = to_ymd(work_raw)
        if not biz_date:
            continue
        trader_id_s = str(pick_first(src, ("traderId", "settlerCode"), "")).strip()
        trader_name_s = str(pick_first(src, ("traderName", "settlerName"), "")).strip()
        stable_fallback_hash = hashlib.sha1(
            f"{biz_date}|{bill_type}|{trader_id_s}|{trader_name_s}|{acct_id}|{raw_inc_s}|{raw_exp_s}|{raw_fee_s}|{rel_str}".encode(
                "utf-8"
            )
        ).hexdigest()[:12]
        doc_no = bill_str or (
            f"ZP-ACCT-{bill_id}" if bill_id else f"ZP-ACCT-{biz_date}-{stable_fallback_hash}"
        )
        row = dict.fromkeys(PAYMENTS_COLUMNS, "")
        row["doc_no"] = doc_no
        row["business_date"] = biz_date
        row["posted_at"] = (
            str(work_raw).replace("T", " ").strip() if work_raw not in (None, "") else ""
        )
        row["bill_type"] = bill_type
        row["trader_type"] = str(pick_first(src, ("traderType",), "")).strip().upper()
        row["trader_id"] = trader_id_s
        row["trader_name"] = trader_name_s
        row["account_name"] = str(pick_first(src, ("accountName",), "")).strip()
        for dst_k, src_k in (
            ("income", "income"),
            ("expenditure", "expenditure"),
            ("fee_amount", "feeAmount"),
        ):
            raw_v = pick_first(src, (src_k,), None)
            if raw_v not in (None, ""):
                num_v, bad_v = _clean_number_strict(raw_v)
                if bad_v:
                    row[dst_k] = str(raw_v).strip()
                elif num_v is not None and num_v != 0:
                    row[dst_k] = f"{num_v:.2f}"
        row["related_doc_no"] = str(pick_first(src, ("relatedBillStr",), "")).strip()
        row["salesman_name"] = str(pick_first(src, ("salesmanName",), "")).strip()
        row["dept_name"] = str(pick_first(src, ("deptName",), "")).strip()
        row["note"] = str(pick_first(src, ("note", "remark"), "")).strip()
        if not (row["income"] or row["expenditure"] or row["fee_amount"]):
            continue
        rows.append(row)
    return rows


def normalize_purchases_rows(
    records_by_date: Iterable[tuple[str, dict[str, Any]]] | None,
    goods_index_by_id: dict[str, dict[str, Any]],
    goods_index_by_name: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """舟谱采购汇总（按日精确聚合） -> 标准 purchases.csv

    严格仅采信已财务确认/入库口径（financePurchase* / purchase*），
    绝不把未审核的 planPurchase* 计划量冒充已确认采购入库；若仅含未审计划量则标 pending。
    """
    rows: list[dict[str, Any]] = []
    for biz_date, rec in records_by_date or []:
        sku_id = str(pick_first(rec, ("goodsId", "skuId", "barcode"), "")).strip()
        sku_name = str(pick_first(rec, ("goodsName", "skuName"), "")).strip()
        if not sku_id and not sku_name:
            continue

        raw_state = " ".join(
            str(pick_first(rec, (k,), ""))
            for k in ("state", "stateName", "orderState", "orderStateName")
        ).lower()
        if any(tok in raw_state for tok in ("cancel", "void", "作废", "取消", "驳回")):
            po_status = "cancelled"
        elif any(
            tok in raw_state for tok in ("un_approved", "pending", "draft", "待审", "未审", "草稿")
        ):
            po_status = "pending"
        else:
            po_status = "confirmed"

        # 严格以已确认财务/入库口径为准，绝不把未审计划量 planPurchaseBaseQuantity 混作已确认入库
        raw_po_qty = pick_first(rec, ("financePurchaseBaseQuantity", "purchaseBaseQuantity"), None)
        raw_po_amt = pick_first(rec, ("financePurchaseAmount", "purchaseAmount"), None)
        raw_po_rqty = pick_first(rec, ("financeReturnBaseQuantity", "returnBaseQuantity"), None)
        raw_po_ramt = pick_first(rec, ("financeReturnAmount", "returnAmount"), None)
        qty, qty_bad = _clean_number_strict(raw_po_qty)
        amt, amt_bad = _clean_number_strict(raw_po_amt)
        ret_qty, ret_qty_bad = _clean_number_strict(raw_po_rqty)
        ret_amt, ret_amt_bad = _clean_number_strict(raw_po_ramt)
        if (
            not (qty_bad or amt_bad or ret_qty_bad or ret_amt_bad)
            and (qty or 0) == 0
            and (amt or 0) == 0
            and (ret_qty or 0) == 0
            and (ret_amt or 0) == 0
        ):
            # 纯未审计划量（planPurchaseBaseQuantity）绝不作为已确认入库落盘
            continue

        goods_ref = goods_index_by_id.get(sku_id) if sku_id else None
        if not goods_ref and sku_name:
            goods_ref = goods_index_by_name.get(sku_name)

        supplier_id = str(pick_first(rec, ("supplierId",), "")).strip()
        supplier_name = str(pick_first(rec, ("supplierName",), "")).strip() or "未标注供应商"
        warehouse = str(pick_first(rec, ("warehouseName", "warehouse"), "")).strip() or "全仓汇总"
        doc_hash = hashlib.sha1(f"{supplier_name}|{warehouse}".encode("utf-8")).hexdigest()[:8]

        row = dict.fromkeys(PURCHASES_COLUMNS, "")
        row["doc_no"] = f"ZP-PO-{biz_date}-{doc_hash}"
        row["business_date"] = biz_date
        row["supplier_id"] = supplier_id
        row["supplier_name"] = supplier_name
        row["warehouse"] = warehouse
        row["sku_id"] = sku_id or (goods_ref.get("sku_id", "") if goods_ref else "")
        row["sku_name"] = sku_name or (goods_ref.get("sku_name", "") if goods_ref else "")
        row["category"] = str(pick_first(rec, ("categoryName",), "")).strip() or (
            goods_ref.get("category", "") if goods_ref else ""
        )
        row["brand"] = str(pick_first(rec, ("brandName",), "")).strip() or (
            goods_ref.get("brand", "") if goods_ref else ""
        )
        row["unit_basis"] = str(
            pick_first(rec, ("goodsBaseUnitName", "baseUnitName", "unitName"), "")
            or (goods_ref.get("base_unit", "") if goods_ref else "")
        ).strip()
        row["quantity"] = (
            str(raw_po_qty).strip() if qty_bad else (str(round(qty, 4)) if qty else "")
        )
        row["amount"] = str(raw_po_amt).strip() if amt_bad else (f"{amt:.2f}" if amt else "")
        row["return_quantity"] = (
            str(raw_po_rqty).strip() if ret_qty_bad else (str(round(ret_qty, 4)) if ret_qty else "")
        )
        row["return_amount"] = (
            str(raw_po_ramt).strip() if ret_amt_bad else (f"{ret_amt:.2f}" if ret_amt else "")
        )
        row["po_status"] = po_status
        rows.append(row)
    return rows


def _parse_fee_amount(rec: Any) -> float:
    amount: float | None = cast(Any, safe_float)(pick_first(rec, ("amount",)), default=None)
    if amount is None:
        raise _FeeFetchError("费用金额缺失或格式无效")
    return amount


def normalize_fees_rows(
    records_by_date: Iterable[tuple[str, dict[str, Any]]] | None,
) -> list[dict[str, Any]]:
    """舟谱支出分类汇总 (/saas/pro/report/expenditure/category-summary) -> 标准 fees.csv"""
    rows: list[dict[str, Any]] = []
    for _idx, (biz_date, rec) in enumerate(records_by_date or [], 1):
        amt = rec["_fee_amount"] if "_fee_amount" in rec else _parse_fee_amount(rec)
        if amt == 0:
            continue
        bill_type_name = str(pick_first(rec, ("billTypeName",), "")).strip()
        bill_type_id = (
            str(pick_first(rec, ("billTypeId",), "")).strip()
            or hashlib.sha1((bill_type_name or "default").encode("utf-8")).hexdigest()[:8]
        )
        subject_id = str(pick_first(rec, ("costSubjectTypeId",), "")).strip()
        charge_type = (
            str(pick_first(rec, ("costSubjectTypeName",), "")).strip()
            or bill_type_name
            or "经营费用"
        )
        line_no = (
            subject_id
            or hashlib.sha1(f"{bill_type_name}|{charge_type}".encode("utf-8")).hexdigest()[:8]
        )

        row = dict.fromkeys(FEES_COLUMNS, "")
        row["doc_no"] = f"ZP-FEE-{biz_date}-{bill_type_id}"
        row["line_no"] = line_no
        row["business_date"] = biz_date
        row["charge_type"] = charge_type
        row["bill_type_name"] = bill_type_name
        row["amount"] = f"{amt:.2f}"
        no_tax = pick_first(rec, ("noTaxAmount",), None)
        if no_tax not in (None, ""):
            nt_num, nt_bad = _clean_number_strict(no_tax)
            row["no_tax_amount"] = str(no_tax).strip() if nt_bad else f"{float(nt_num or 0):.2f}"
        tax = pick_first(rec, ("taxAmount",), None)
        if tax not in (None, ""):
            tx_num, tx_bad = _clean_number_strict(tax)
            row["tax_amount"] = str(tax).strip() if tx_bad else f"{float(tx_num or 0):.2f}"
        row["counterparty"] = bill_type_name
        row["note"] = f"舟谱费用分类汇总({bill_type_name})" if bill_type_name else ""
        rows.append(row)
    return rows


def normalize_inventory_moves_rows(
    records_by_date: Iterable[tuple[str, dict[str, Any]]] | None,
    goods_index_by_id: dict[str, dict[str, Any]],
    goods_index_by_name: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """舟谱盘盈盘亏调整汇总 (/toliman/stock/adjust/report/summary) -> 标准 inventory_moves.csv"""
    rows: list[dict[str, Any]] = []
    seen_doc_line: set[tuple[str, str]] = set()
    for _idx, (biz_date, rec) in enumerate(records_by_date or [], 1):
        sku_id = str(pick_first(rec, ("goodsId", "skuId", "barcode"), "")).strip()
        sku_name = str(pick_first(rec, ("goodsName", "skuName"), "")).strip()
        if not sku_id and not sku_name:
            continue
        raw_mv_qty = pick_first(rec, ("baseQuantity", "quantity"), None)
        raw_qty_num, qty_bad = _clean_number_strict(raw_mv_qty)
        abs_qty = abs(raw_qty_num or 0)
        if not qty_bad and abs_qty == 0:
            continue

        adj_type = str(pick_first(rec, ("adjustType",), "")).strip()
        adj_name = str(pick_first(rec, ("adjustTypeName",), "")).strip()
        if adj_type == "1" or "盈" in adj_name:
            direction = "gain"
        elif adj_type == "2" or "亏" in adj_name or "损" in adj_name:
            direction = "loss"
        else:
            direction = "gain" if (raw_qty_num or 0) > 0 else "loss"

        goods_ref = goods_index_by_id.get(sku_id) if sku_id else None
        if not goods_ref and sku_name:
            goods_ref = goods_index_by_name.get(sku_name)

        warehouse = str(pick_first(rec, ("warehouseName", "warehouse"), "")).strip() or "全仓汇总"
        wh_hash = hashlib.sha1(warehouse.encode("utf-8")).hexdigest()[:8]
        doc_no = f"ZP-ADJ-{biz_date}-{wh_hash}"
        sku_key = sku_id or hashlib.sha1(sku_name.encode("utf-8")).hexdigest()[:8]
        base_line_no = f"{direction}-{sku_key}"
        line_no = base_line_no
        seq = 1
        while (doc_no, line_no) in seen_doc_line:
            seq += 1
            line_no = f"{base_line_no}-{seq}"
        seen_doc_line.add((doc_no, line_no))

        raw_mv_cost = pick_first(rec, ("adjustCostTotal",), None)
        mv_cost_num, mv_cost_bad = _clean_number_strict(raw_mv_cost)
        cost_amt = abs(mv_cost_num or 0)
        row = dict.fromkeys(INVENTORY_MOVES_COLUMNS, "")
        row["doc_no"] = doc_no
        row["line_no"] = line_no
        row["business_date"] = biz_date
        row["source_doc_no"] = doc_no
        row["move_kind"] = "adjust"
        row["direction"] = direction
        row["warehouse"] = warehouse
        row["sku_id"] = sku_id or (goods_ref.get("sku_id", "") if goods_ref else "")
        row["sku_name"] = sku_name or (goods_ref.get("sku_name", "") if goods_ref else "")
        row["category"] = str(pick_first(rec, ("categoryName",), "")).strip() or (
            goods_ref.get("category", "") if goods_ref else ""
        )
        row["brand"] = str(pick_first(rec, ("brandName",), "")).strip() or (
            goods_ref.get("brand", "") if goods_ref else ""
        )
        row["unit_basis"] = str(
            pick_first(rec, ("goodsBaseUnitName", "baseUnitName"), "")
            or (goods_ref.get("base_unit", "") if goods_ref else "")
        ).strip()
        row["quantity"] = str(raw_mv_qty).strip() if qty_bad else str(round(abs_qty, 4))
        row["cost_amount"] = (
            str(raw_mv_cost).strip() if mv_cost_bad else (f"{cost_amt:.2f}" if cost_amt > 0 else "")
        )
        row["reason"] = adj_name or ("盘盈" if direction == "gain" else "盘亏")
        rows.append(row)
    return rows


def _iter_single_dates(start_date: str, end_date: str) -> list[str]:
    try:
        d1 = datetime.strptime(start_date[:10], "%Y-%m-%d").date()
        d2 = datetime.strptime(end_date[:10], "%Y-%m-%d").date()
    except Exception:
        return [start_date[:10]] if start_date else []
    out: list[str] = []
    cur = d1
    while cur <= d2:
        out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def _fetch_zhoupu_purchases_by_date(
    client: ZhoupuClient, start_date: str, end_date: str, page_size: int = 200
) -> list[tuple[str, dict[str, Any]]]:
    """先用采购单列表锁定有单日期，再逐日拉取采购汇总，实现 100% 精确日期与跨批幂等。"""
    active_dates: list[str] = []
    try:
        bills = client.fetch_paged(
            "/saas/pro/web/purchase-order-bill/bill-list",
            base_payload={
                "billType": "PURCHASE_ORDER",
                "workStartDate": start_date,
                "workEndDate": end_date,
                "filterCancelBill": True,
            },
            page_size=page_size,
            name="采购单日期索引",
        )
        active_dates = sorted(
            {
                to_ymd(pick_first(b, ("workDateTime", "stockInDateTime", "operDateTime"), ""))
                for b in bills
                if to_ymd(pick_first(b, ("workDateTime", "stockInDateTime", "operDateTime"), ""))
            }
        )
        active_dates = [d for d in active_dates if start_date[:10] <= d <= end_date[:10]]
    except Exception as e:
        print(f"  ⚠️ 采购单列表索引失败({e})，改按分段探测采购汇总", file=sys.stderr, flush=True)

    base_ps = {
        "goodsIds": "",
        "supplierIds": "",
        "warehouseIds": "",
        "dimList": "goods,supplier,warehouse",
        "type": "",
        "brandIds": "",
        "categoryIds": "",
        "deptIds": "",
        "submitTimeType": "submit_time",
        "unitDisplayType": "BASE_UNIT",
        "numUnitType": "NUM_UNIT",
        "orderStateIds": "",
        "salesmanIds": "",
        "orderBy": "",
        "orderType": "",
        "defaultSelectedIndex": 3,
        "orderQueryNote": "",
        "collectBillStr": "",
        "businessAttrIds": "",
    }
    if not active_dates:
        # 轻量探测全窗是否有采购（如采购退货/无单直接入库）
        probe_resp, _ = client.request_json(
            "POST",
            "/toliman/report/purchase/summary-new",
            data={
                **base_ps,
                "submitTimeFrom": start_date,
                "submitTimeTo": end_date,
                "current": 1,
                "pageNum": 1,
                "pageSize": 1,
                "size": 1,
            },
        )
        probe_recs, probe_tot = client.extract_records(probe_resp)
        if not probe_recs and not probe_tot:
            return []
        for w_s, w_e in _iter_date_chunks(start_date, end_date, chunk_days=7):
            wp, _ = client.request_json(
                "POST",
                "/toliman/report/purchase/summary-new",
                data={
                    **base_ps,
                    "submitTimeFrom": w_s,
                    "submitTimeTo": w_e,
                    "current": 1,
                    "pageNum": 1,
                    "pageSize": 1,
                    "size": 1,
                },
            )
            wr, wt = client.extract_records(wp)
            if wr or wt:
                active_dates.extend(_iter_single_dates(w_s, w_e))

    out: list[tuple[str, dict[str, Any]]] = []
    for d in active_dates:
        day_recs = client.fetch_paged(
            "/toliman/report/purchase/summary-new",
            base_payload={**base_ps, "submitTimeFrom": d, "submitTimeTo": d},
            page_size=page_size,
            name=f"采购汇总({d})",
        )
        for rec in day_recs:
            out.append((d, rec))
    return out


class _FeeFetchError(RuntimeError):
    """可写入抓取摘要的费用失败类型，不含响应正文、请求地址或业务金额。"""


def _fetch_zhoupu_fees_by_date(
    client: ZhoupuClient, start_date: str, end_date: str
) -> list[tuple[str, dict[str, Any]]]:
    """使用全分页 + 金额守恒稀疏二分拉取舟谱支出分类汇总，精确归属发生日期并杜绝截断或边界丢数。"""
    d_start = datetime.strptime(start_date[:10], "%Y-%m-%d").date()
    d_end = datetime.strptime(end_date[:10], "%Y-%m-%d").date()
    if d_end < d_start:
        raise _FeeFetchError("费用查询日期范围错误")

    def _query_range(a: date, b: date) -> list[dict[str, Any]]:
        all_rows: list[dict[str, Any]] = []
        page = 1
        page_size = 200
        effective_page_size = page_size
        observed_total = 0
        last_sig: str | None = None
        while page <= 50:
            resp, status = client.request_json(
                "GET",
                "/saas/pro/report/expenditure/category-summary",
                params={
                    "submitTimeFrom": a.isoformat(),
                    "submitTimeTo": b.isoformat(),
                    "submitTimeType": "submit_time",
                    "defaultSelectedIndex": "3",
                    "current": str(page),
                    "size": str(page_size),
                    "cid": str(client.cid),
                    "uid": str(client.uid),
                },
            )
            if not 200 <= status < 300:
                raise _FeeFetchError(f"HTTP {status}")
            code = pick_first(resp, ("code",), 0)
            if code not in (0, 200, "0", "200") or pick_first(resp, ("success",), True) is False:
                safe_code = str(code) if str(code).isdigit() and len(str(code)) <= 6 else "未知"
                raise _FeeFetchError(f"费用接口拒绝请求，业务码 {safe_code}")
            container = pick_first(resp, ("data", "obj", "result"), None)
            if not isinstance(container, list) and not (
                isinstance(container, dict)
                and any(
                    isinstance(container.get(k), list) for k in ("records", "rows", "list", "items")
                )
            ):
                raise _FeeFetchError("费用响应缺少明细列表")
            recs, raw_total = client.extract_records(resp)
            page_total = 0
            if cast(Any, raw_total) not in (None, ""):
                try:
                    page_total = int(str(raw_total).replace(",", "").strip())
                except Exception:
                    page_total = 0
            if page_total > observed_total:
                observed_total = page_total
            if not recs:
                break
            sig = hashlib.sha256(
                json.dumps(recs, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
            ).hexdigest()
            if sig == last_sig:
                break
            last_sig = sig
            all_rows.extend(recs)
            # 若服务端对 size=200 做上限钳制：
            # - 已知 total 时：首轮短页校准 effective_page_size，绝不提前短页退出；
            # - 未知 total（observed_total == 0）时：绝不凭短页提前 break，
            #   必须翻到空页或重复页才止步
            if observed_total > 0:
                if page == 1 and 0 < len(recs) < page_size and observed_total > len(recs):
                    effective_page_size = len(recs)
                if len(all_rows) >= observed_total:
                    break
                if len(recs) < effective_page_size and len(all_rows) >= observed_total:
                    break
            page += 1
        else:
            raise _FeeFetchError("费用分类汇总触达 50 页上限")
        if observed_total and len(all_rows) < observed_total:
            raise _FeeFetchError("费用分类汇总未拉全")
        rows: list[dict[str, Any]] = []
        for r in all_rows:
            amount = _parse_fee_amount(r)
            if amount != 0:
                rows.append({**r, "_fee_amount": amount})
        return rows

    def _sum_amt(items: list[dict[str, Any]]) -> float:
        return float(sum(float(r["_fee_amount"]) for r in items))

    def _bisect(
        a: date, b: date, preloaded: list[dict[str, Any]] | None = None
    ) -> list[tuple[str, dict[str, Any]]]:
        rows = preloaded if preloaded is not None else _query_range(a, b)
        if not rows:
            return []
        if a == b:
            return [(a.isoformat(), r) for r in rows]
        mid = a + timedelta(days=(b - a).days // 2)
        left = _bisect(a, mid)
        right = _bisect(mid + timedelta(days=1), b)
        top_sum = _sum_amt(rows)
        sub_sum = _sum_amt([r for _, r in left]) + _sum_amt([r for _, r in right])
        # 严格校验金额守恒：若左右子区间合计与父区间存在 >0.01 元差异，
        # 绝不强压到区间末日（避免换窗重跑生成新 doc_no 重复计费），直接抛错写入模块告警
        if abs(top_sum - sub_sum) > 0.01:
            raise _FeeFetchError("费用二分对账存在边界差异，已中止落库防重复计费")
        return left + right

    top = _query_range(d_start, d_end)
    if not top:
        return []
    return _bisect(d_start, d_end, preloaded=top)


def _fetch_zhoupu_inventory_moves_by_date(
    client: ZhoupuClient, start_date: str, end_date: str, page_size: int = 200
) -> list[tuple[str, dict[str, Any]]]:
    """按周跳过空窗、逐日拉取舟谱盘盈盘亏汇总，精确归属调整日期并保障跨批幂等。"""
    base_adj = {
        "dimList": ["goods", "warehouse"],
        "submitTimeType": "submit_time",
        "goodsIdList": [],
        "warehouseList": [],
        "brandIdList": [],
        "categoryIdList": [],
        "deptIdList": [],
        "costPriceType": "MOVE_COST_PRICE",
        "adjustTypeList": [],
        "unitDisplayType": "BASE_UNIT",
        "exportType": "mergeexport",
        "filterWmsMoveBill": False,
        "defaultSelectedIndex": 3,
        "orderBy": "",
        "orderType": "",
        "type": "STOCK_ADJUST",
    }
    probe_resp, _ = client.request_json(
        "POST",
        "/toliman/stock/adjust/report/summary",
        data={
            **base_adj,
            "operateTimeFrom": start_date,
            "operateTimeTo": end_date,
            "current": 1,
            "pageNum": 1,
            "pageSize": 1,
            "size": 1,
        },
    )
    probe_recs, probe_tot = client.extract_records(probe_resp)
    if not probe_recs and not probe_tot:
        return []

    chunks = _iter_date_chunks(start_date, end_date, chunk_days=7)
    active_days = []
    if len(chunks) == 1:
        active_days = _iter_single_dates(start_date, end_date)
    else:
        for w_s, w_e in chunks:
            wp, _ = client.request_json(
                "POST",
                "/toliman/stock/adjust/report/summary",
                data={
                    **base_adj,
                    "operateTimeFrom": w_s,
                    "operateTimeTo": w_e,
                    "current": 1,
                    "pageNum": 1,
                    "pageSize": 1,
                    "size": 1,
                },
            )
            wr, wt = client.extract_records(wp)
            if wr or wt:
                active_days.extend(_iter_single_dates(w_s, w_e))

    out: list[tuple[str, dict[str, Any]]] = []
    for d in active_days:
        day_recs = client.fetch_paged(
            "/toliman/stock/adjust/report/summary",
            base_payload={**base_adj, "operateTimeFrom": d, "operateTimeTo": d},
            page_size=page_size,
            name=f"库存盘点调整({d})",
        )
        for rec in day_recs:
            out.append((d, rec))
    return out


def derive_store_rows(
    store_records: Iterable[Any],
    sales_rows: Iterable[dict[str, Any]],
    inv_records: Iterable[Any],
) -> list[dict[str, Any]]:
    """优先使用门店接口；没有时从销售/库存数据反推门店列表"""
    result: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def add_row(
        store_id: Any,
        store_name: Any,
        area: Any = "",
        store_type: Any = "",
        tier: Any = "",
        salesperson: Any = "",
        monthly_target: Any = "",
    ) -> None:
        key = (str(store_id).strip(), str(store_name).strip())
        if key in seen:
            return
        if not key[0] and not key[1]:
            return
        seen.add(key)
        result.append(
            {
                "store_id": key[0],
                "store_name": key[1],
                "area": str(area or ""),
                "store_type": str(store_type or ""),
                "tier": str(tier or ""),
                "salesperson": str(salesperson or ""),
                "monthly_target": str(monthly_target or ""),
            }
        )

    for src in store_records:
        add_row(
            pick_first(src, ("id", "consumerId", "customerId", "storeId"), ""),
            pick_first(src, ("name", "consumerName", "customerName", "storeName"), ""),
            pick_first(src, ("areaName", "regionName", "area"), ""),
            pick_first(
                src, ("groupName", "storeType", "consumerType", "customerType", "channelName"), ""
            ),
            pick_first(src, ("gradeName", "tier", "levelName"), ""),
            pick_first(
                src,
                (
                    "consumerManagerName",
                    "serviceStaffName",
                    "salesmanName",
                    "managerName",
                    "workOperName",
                ),
                "",
            ),
            pick_first(src, ("monthlyTarget", "monthTarget", "targetAmount"), ""),
        )

    if not result:
        for row in sales_rows:
            add_row(row.get("store_id"), row.get("store_name"))

    if not result:
        for src in inv_records:
            add_row(
                pick_first(src, ("consumerId", "customerId", "storeId"), ""),
                pick_first(src, ("consumerName", "customerName", "storeName"), ""),
            )

    return result


def _mask_id(val: Any) -> str:
    s = str(val or "").strip()
    if len(s) <= 4:
        return "***"
    return f"{s[:2]}***{s[-2:]}"


def _iter_date_chunks(start_date: str, end_date: str, chunk_days: int = 7) -> list[tuple[str, str]]:
    """将跨度较长的销售明细按 <=7 天切段，避免深分页超时及 500 页截断上限。"""
    try:
        d_start = datetime.strptime(start_date[:10], "%Y-%m-%d").date()
        d_end = datetime.strptime(end_date[:10], "%Y-%m-%d").date()
    except Exception:
        return [(start_date, end_date)]
    if d_end < d_start or (d_end - d_start).days + 1 <= chunk_days:
        return [(d_start.isoformat(), d_end.isoformat())]
    chunks: list[tuple[str, str]] = []
    cur = d_start
    step = max(1, int(chunk_days))
    while cur <= d_end:
        seg_end = min(d_end, cur + timedelta(days=step - 1))
        chunks.append((cur.isoformat(), seg_end.isoformat()))
        cur = seg_end + timedelta(days=1)
    return chunks


def import_from_zhoupu(
    jwt_token: str | None,
    cid: Any = None,
    uid: Any = None,
    host: str = DEFAULT_ZHOUPU_HOST,
    start_date: str = "",
    end_date: str = "",
    page_size: int = 200,
    env_a: str = "",
) -> None:
    """舟谱模式：直接拉取 API 并生成标准 CSV"""
    ensure_dirs()
    today = datetime.now().strftime("%Y-%m-%d")
    if not end_date:
        end_date = today
    if not start_date:
        start_date = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d")

    jwt_info = decode_jwt_payload(jwt_token)
    if cid in (None, ""):
        cid = (
            jwt_info.get("cid")
            or jwt_info.get("saasCid")
            or jwt_info.get("companyId")
            or jwt_info.get("tenantId")
            or jwt_info.get("orgId")
        )
    if uid in (None, ""):
        uid = jwt_info.get("uid") or jwt_info.get("userId") or jwt_info.get("id") or 1

    if cid in (None, ""):
        print("❌ 未识别到 cid，请补充参数：--cid 你的企业ID")
        sys.exit(1)

    print("🔗 舟谱模式开始拉数", flush=True)
    print(f"  host: {host}", flush=True)
    print(f"  cid: {_mask_id(cid)}", flush=True)
    print(f"  销售时间范围: {start_date} ~ {end_date}", flush=True)

    client = ZhoupuClient(jwt_token=jwt_token, cid=cid, uid=uid, host=host, env_a=env_a)

    goods_records = client.fetch_paged(
        "/saas/pro/goods-price-plan/page",
        base_payload={},
        page_size=page_size,
        name="商品档案",
    )

    date_chunks = _iter_date_chunks(start_date, end_date, chunk_days=7)
    sales_records: list[Any] = []
    for idx, (seg_start, seg_end) in enumerate(date_chunks, 1):
        seg_label = (
            f"销售明细({seg_start}~{seg_end}, {idx}/{len(date_chunks)})"
            if len(date_chunks) > 1
            else "销售明细"
        )
        seg_rows = client.fetch_paged(
            "/toliman/report/sales/detail",
            base_payload={
                "submitTimeFrom": seg_start,
                "submitTimeTo": seg_end,
                "goodsIds": "",
                "consumerIds": "",
                "salesmanIds": "",
                "subTypeList": "",
                "orderStateIds": "",
                "settlementStateIds": "",
                "brandIds": "",
                "categoryIds": "",
                "costPriceType": "MOVE_COST_PRICE",
                "areaIds": "",
                "groupIds": "",
                "gradeIds": "",
                "deliverIds": "",
                "warehouseIds": "",
            },
            page_size=page_size,
            name=seg_label,
        )
        sales_records.extend(seg_rows)

    inventory_records = client.fetch_paged(
        "/toliman/stock/report/query-realtime-stock-search",
        base_payload={
            "warehouseIds": [],
            "cwmSourceCidList": [],
            "brandIds": [],
            "mainSupplierIdList": [],
            "goodsState": "ENABLE",
            "stockType": "PHYSICAL",
            "unitDisplayType": "MIX_UNIT",
            "costPriceType": "MOVE_COST_PRICE",
            "showZeroStock": False,
            "dimList": [""],
            "warehouseType": 0,
            "states": [],
        },
        page_size=page_size,
        name="库存明细",
    )

    # 批次实时库存（提取最早效期合并到主库存，保持主库存移动平均成本 100% 不漂移）
    batch_expiry_by_id: dict[tuple[str, str], list[dict[str, Any]]] = {}
    batch_expiry_by_name: dict[tuple[str, str], list[dict[str, Any]]] = {}
    try:
        batch_records = client.fetch_paged(
            "/toliman/stock/report/query-realtime-stock-batch",
            base_payload={
                "warehouseIds": [],
                "cwmSourceCidList": [],
                "brandIds": [],
                "mainSupplierIdList": [],
                "goodsState": "ENABLE",
                "stockType": "PHYSICAL",
                "unitDisplayType": "MIX_UNIT",
                "costPriceType": "MOVE_COST_PRICE",
                "showZeroStock": False,
                "dimList": [""],
                "warehouseType": 0,
                "states": [],
            },
            page_size=page_size,
            name="批次库存效期",
        )
        batch_expiry_by_id, batch_expiry_by_name = build_batch_expiry_index(batch_records)
    except Exception as e:
        print(
            f"  ⚠️ 批次库存效期接口暂不可用({e})，临期/过期预警将保持待核，主库存不受影响",
            file=sys.stderr,
            flush=True,
        )

    # 客户档案：已确认真实 API 为 /redcoast/store-query/search
    store_records: list[Any] = []
    try:
        store_records = client.fetch_paged(
            "/redcoast/store-query/search",
            base_payload={"docState": 1},
            page_size=page_size,
            name="客户档案",
        )
    except Exception as e:
        print(f"  ⚠️ 客户档案接口失败({e})，将从销售/库存反推门店列表")

    by_id, by_name = build_goods_index(goods_records)
    # 严禁缺营业日期时硬塞 end_date 污染趋势图：缺日期留空由下游明确计数并披露
    sales_rows = normalize_sales_rows(sales_records, by_id, by_name, default_date="")
    inventory_rows = normalize_inventory_rows(
        inventory_records,
        by_id,
        by_name,
        batch_expiry_by_id=batch_expiry_by_id,
        batch_expiry_by_name=batch_expiry_by_name,
    )
    store_rows = derive_store_rows(store_records, sales_rows, inventory_records)

    # 扩展只读财务/采购/仓配模块（按账号权限优雅降级：
    # 单个模块无权时记录结构化告警透传 summary.json，不影响核心三表）
    module_warnings: list[str] = []
    module_warnings_path = os.path.join(DATA_DIR, ".module_warnings.json")
    _secrets_for_redact = [s for s in (jwt_token, normalize_jwt(jwt_token)) if s]

    def _safe_err(exc: BaseException) -> str:
        return redact_secrets(f"{type(exc).__name__}: {exc}", _secrets_for_redact)[:180]

    def _unlink_if_exists(path_str: str) -> None:
        try:
            if os.path.exists(path_str):
                os.remove(path_str)
        except OSError:
            pass

    receivables_rows: list[dict[str, Any]] = []
    try:
        ar_records = client.fetch_paged(
            "/toliman/funds/receipt-note-summary",
            base_payload={
                "ifMergeShowReceive": False,
                "ifShowSubtotal": False,
                "ifShowZeroCurrent": False,
                "isAbnormal": False,
                "beginDate": "2015-01-01",
                "endDate": today,
                "contactType": 0,
                "groupingDims": ["settlerName"],
                "quickTimeType": 3,
                "ifShowZeroLeft": False,
            },
            page_size=page_size,
            name="客户应收快照",
        )
        receivables_rows = normalize_receivables_rows(ar_records, snapshot_date=today)
        write_csv_with_header(RECEIVABLES_CSV, receivables_rows, RECEIVABLES_COLUMNS)
    except Exception as e:
        _unlink_if_exists(RECEIVABLES_CSV)
        msg = (
            f"receivables_fetch_failed: 客户应收快照接口跳过（{_safe_err(e)}），"
            "财务应收区块保持待核"
        )
        module_warnings.append(msg)
        print(f"  ⚠️ {msg}", file=sys.stderr, flush=True)

    payments_rows: list[dict[str, Any]] = []
    try:
        inout_records: list[Any] = []
        for idx, (seg_start, seg_end) in enumerate(date_chunks, 1):
            seg_label = (
                f"资金收支明细({seg_start}~{seg_end}, {idx}/{len(date_chunks)})"
                if len(date_chunks) > 1
                else "资金收支明细"
            )
            seg_inout = client.fetch_paged(
                "/saas/pro/account/list-account-in-out-detail",
                base_payload={
                    "accountIds": [],
                    "ifContainsUnApproved": False,
                    "ifContainsNormalCollect": True,
                    "billTypes": [],
                    "salesmanIds": [],
                    "settlerIds": [],
                    "supplierIds": [],
                    "deptIds": [],
                    "operatorIds": [],
                    "startDate": seg_start,
                    "endDate": seg_end,
                },
                page_size=page_size,
                name=seg_label,
            )
            inout_records.extend(seg_inout)
        payments_rows = normalize_payments_rows(inout_records)
        write_csv_with_header(PAYMENTS_CSV, payments_rows, PAYMENTS_COLUMNS)
    except Exception as e:
        _unlink_if_exists(PAYMENTS_CSV)
        msg = (
            f"payments_fetch_failed: 资金收支明细接口跳过（{_safe_err(e)}），"
            "回款与银行到账区块保持待核"
        )
        module_warnings.append(msg)
        print(f"  ⚠️ {msg}", file=sys.stderr, flush=True)

    purchases_rows: list[dict[str, Any]] = []
    try:
        purch_by_date = _fetch_zhoupu_purchases_by_date(
            client, start_date, end_date, page_size=page_size
        )
        purchases_rows = normalize_purchases_rows(purch_by_date, by_id, by_name)
        write_csv_with_header(PURCHASES_CSV, purchases_rows, PURCHASES_COLUMNS)
    except Exception as e:
        _unlink_if_exists(PURCHASES_CSV)
        msg = f"purchases_fetch_failed: 采购汇总接口跳过（{_safe_err(e)}），采购单据区块保持待核"
        module_warnings.append(msg)
        print(f"  ⚠️ {msg}", file=sys.stderr, flush=True)

    fees_rows: list[dict[str, Any]] | None = None
    try:
        fees_rows = normalize_fees_rows(_fetch_zhoupu_fees_by_date(client, start_date, end_date))
        write_csv_with_header(FEES_CSV, fees_rows, FEES_COLUMNS)
    except Exception as e:
        _unlink_if_exists(FEES_CSV)
        fees_rows = None
        reason = str(e) if isinstance(e, _FeeFetchError) else type(e.__cause__ or e).__name__
        msg = f"fees_fetch_failed: 费用抓取失败（{reason}），经营费用与费销比待核"
        module_warnings.append(msg)
        print(f"  ⚠️ {msg}", file=sys.stderr, flush=True)

    moves_rows: list[dict[str, Any]] = []
    try:
        moves_by_date = _fetch_zhoupu_inventory_moves_by_date(
            client, start_date, end_date, page_size=page_size
        )
        moves_rows = normalize_inventory_moves_rows(moves_by_date, by_id, by_name)
        write_csv_with_header(INVENTORY_MOVES_CSV, moves_rows, INVENTORY_MOVES_COLUMNS)
    except Exception as e:
        _unlink_if_exists(INVENTORY_MOVES_CSV)
        msg = (
            f"inventory_moves_fetch_failed: 库存盘点调整接口跳过（{_safe_err(e)}），"
            "盘盈盘亏区块保持待核"
        )
        module_warnings.append(msg)
        print(f"  ⚠️ {msg}", file=sys.stderr, flush=True)

    if module_warnings:
        write_secure_json(module_warnings_path, {"warnings": module_warnings})
    else:
        _unlink_if_exists(module_warnings_path)

    # 严守「NULL ≠ 0」铁律：若库存接口未返回数据，绝不拿商品档案捏造 quantity=0，
    # 只写表头，让下游看板将库存总额与临期指标严格标为「待核」。
    if not inventory_rows:
        print(
            "  ⚠️ 实时库存接口未返回库存行（可能无库存权限或筛选为空）；"
            "已保持空表标「待核」，绝不补 0",
            file=sys.stderr,
            flush=True,
        )

    write_csv_with_header(SALES_CSV, sales_rows, SALES_COLUMNS)
    write_csv_with_header(INVENTORY_CSV, inventory_rows, INVENTORY_COLUMNS)
    write_csv_with_header(STORES_CSV, store_rows, STORES_COLUMNS)

    if os.environ.get("SMB_SKIP_CONFIG_WRITE") != "1":
        config = load_existing_config()
        config["industry"] = config.get("industry") or "副食"
        config["data_source"] = "zhoupu"
        config.setdefault("zhoupu", {})
        config["zhoupu"]["host"] = host
        config["zhoupu"]["cid"] = str(cid)
        config["zhoupu"]["uid"] = str(uid)
        config["zhoupu"]["sales_start_date"] = start_date
        config["zhoupu"]["sales_end_date"] = end_date
        config["zhoupu"]["jwt"] = normalize_jwt(jwt_token) or config["zhoupu"].get("jwt", "")
        config["imported_at"] = datetime.now().isoformat()
        write_secure_json(CONFIG_FILE, config)

    exp_filled = sum(1 for r in inventory_rows if r.get("expiry_date"))
    print("\n✅ 舟谱数据导入完成！")
    print(f"  • 销售数据: {len(sales_rows)} 条 → {SALES_CSV}")
    print(f"  • 库存数据: {len(inventory_rows)} 条（含效期 {exp_filled} 条） → {INVENTORY_CSV}")
    print(f"  • 门店数据: {len(store_rows)} 条 → {STORES_CSV}")
    print(f"  • 应收快照: {len(receivables_rows)} 条 → {RECEIVABLES_CSV}")
    print(f"  • 资金回款: {len(payments_rows)} 条 → {PAYMENTS_CSV}")
    print(f"  • 采购明细: {len(purchases_rows)} 条 → {PURCHASES_CSV}")
    if fees_rows is None:
        print("  • 费用支出: 抓取失败，待核")
    else:
        print(f"  • 费用支出: {len(fees_rows)} 条 → {FEES_CSV}")
    print(f"  • 盘点调整: {len(moves_rows)} 条 → {INVENTORY_MOVES_CSV}")
    print_data_summary()


def detect_file_type(filepath: str | os.PathLike[str]) -> str | None:
    """检测文件类型"""
    ext = os.path.splitext(filepath)[1].lower()
    if ext in (".xlsx",):
        return "excel"
    elif ext == ".xls":
        return "excel_legacy"
    elif ext in (".csv", ".tsv"):
        return "csv"
    else:
        return None


def read_excel(filepath: str | os.PathLike[str]) -> list[dict[str, Any]]:
    """读取 Excel 文件"""
    ext = os.path.splitext(filepath)[1].lower()
    if ext == ".xls":
        print("❌ 不支持旧版 .xls 格式（Excel 97-2003）")
        print("   请用 Excel 打开后「另存为」.xlsx 格式，再重新导入。")
        print("   操作步骤：打开文件 → 文件 → 另存为 → 选择 .xlsx 格式")
        sys.exit(1)

    try:
        import openpyxl
    except ImportError:
        print("❌ 需要安装 openpyxl 来读取 Excel 文件:")
        print("   pip3 install openpyxl")
        sys.exit(1)

    wb = openpyxl.load_workbook(filepath, read_only=True, data_only=True)
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    wb.close()

    if not rows:
        return []

    headers = [str(h).strip() if h else f"列{i + 1}" for i, h in enumerate(rows[0])]
    data: list[dict[str, Any]] = []
    for row in rows[1:]:
        if all(v is None for v in row):
            continue
        record: dict[str, Any] = {}
        for i, h in enumerate(headers):
            val = row[i] if i < len(row) else None
            record[h] = str(val).strip() if val is not None else ""
        data.append(record)
    return data


def read_csv_file(filepath: str | os.PathLike[str]) -> list[dict[str, Any]]:
    """读取 CSV 文件"""
    encodings = ["utf-8-sig", "utf-8", "gbk", "gb2312", "gb18030", "latin1"]
    decode_success = False
    for enc in encodings:
        try:
            with open(filepath, "r", encoding=enc) as f:
                # 检测分隔符
                sample = f.read(4096)
                f.seek(0)
                delimiter = "\t" if "\t" in sample and "," not in sample else ","
                reader = csv.DictReader(f, delimiter=delimiter)
                data = list(reader)
                decode_success = True
                if data:
                    return data
                else:
                    # 文件可以读取但没有数据行（只有表头或完全为空）
                    print(f"❌ 文件 {filepath} 没有数据行（可能只有表头），请检查文件内容")
                    sys.exit(1)
        except (UnicodeDecodeError, UnicodeError):
            continue
    if not decode_success:
        print(f"❌ 无法读取文件 {filepath}，请确认文件编码（支持UTF-8/GBK/GB2312）")
    else:
        print(f"❌ 文件 {filepath} 没有数据行，请检查文件内容")
    sys.exit(1)


def map_columns(
    data: list[dict[str, Any]], target_columns: Sequence[str]
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """智能列名映射"""
    if not data:
        return data, {}

    source_cols = list(data[0].keys())
    mapping: dict[str, str] = {}
    pii_skip_columns = {"contact_name", "contact_tel"}

    for target in target_columns:
        # 联系人和手机号属于门店 PII，目前没有任何分析技能使用。
        # 即使客户上传的本地表格里有这些列，也不落到标准 sales.csv。
        if target in pii_skip_columns:
            continue

        # 精确匹配
        if target in source_cols:
            mapping[target] = target
            continue

        # 别名匹配
        aliases = COLUMN_ALIASES.get(target, [])
        if target == "cost_price":
            aliases = ["成本价", "成本单价", "costPrice"]
        elif target == "cost_amount":
            aliases = ["成本金额", "成本合计", "costAmount", "totalCost"]
        found = False
        for alias in aliases:
            if alias in source_cols:
                mapping[target] = alias
                found = True
                break

        # 金额、售价和数量不能用子串互认，例如 amount 不能当成 cost_amount。
        if not found and target not in {
            "line_no",
            "order_doc_no",
            "order_line_no",
            "source_base_qty",
            "source_base_unit",
            "source_cost_amount",
            "source_cost_price",
            "quantity",
            "unit_price",
            "amount",
            "cost_price",
            "cost_amount",
            "gross_profit",
            "return_quantity",
            "return_amount",
        }:
            # 模糊匹配（包含关键词）
            for src in source_cols:
                if target in src or src in target:
                    mapping[target] = src
                    found = True
                    break

    # 应用映射
    mapped_data: list[dict[str, Any]] = []
    for row in data:
        new_row: dict[str, Any] = {}
        for target in target_columns:
            source = mapping.get(target)
            if source and source in row:
                new_row[target] = row[source]
            else:
                new_row[target] = ""
        mapped_data.append(new_row)

    return mapped_data, mapping


def auto_fill_computed(data: list[dict[str, Any]], data_type: str) -> list[dict[str, Any]]:
    """自动填充可计算的字段"""
    for row in data:
        if data_type == "sales":
            # 如果有单价和数量但没有金额
            qty = safe_float(row.get("quantity"))
            price = safe_float(row.get("unit_price"))
            cost = safe_float(row.get("cost_price"))

            if row.get("amount") in (None, "") and qty and price:
                sale = Decimal(str(qty)) * Decimal(str(price))
                row["amount"] = str(sale.quantize(Decimal("0.01"), ROUND_HALF_UP))
            if row.get("data_confidence") in ("current_cost_estimate", "unverified_cost"):
                continue
            if row.get("cost_amount") in (None, "") and qty > 0 and cost > 0:
                total = Decimal(str(qty)) * Decimal(str(cost))
                row["cost_amount"] = str(total.quantize(Decimal("0.01"), ROUND_HALF_UP))
            if row.get("gross_profit") in (None, "") and row.get("amount") not in (None, ""):
                amt_num, amt_bad = _clean_number_strict(row.get("amount"))
                cost_amt_num, cost_amt_bad = _clean_number_strict(row.get("cost_amount"))
                if (
                    not amt_bad
                    and not cost_amt_bad
                    and amt_num is not None
                    and cost_amt_num
                    and cost_amt_num > 0
                ):
                    profit = Decimal(str(amt_num)) - Decimal(str(cost_amt_num))
                    row["gross_profit"] = str(profit.quantize(Decimal("0.01"), ROUND_HALF_UP))

        elif data_type == "inventory":
            qty_num, qty_bad = _clean_number_strict(row.get("quantity"))
            cost_num, cost_bad = _clean_number_strict(row.get("unit_cost"))
            tv_num, tv_bad = _clean_number_strict(row.get("total_value"))
            if not tv_bad and not tv_num and not qty_bad and not cost_bad and qty_num and cost_num:
                row["total_value"] = str(round(qty_num * cost_num, 2))

    return data


def validate_data(data: list[dict[str, Any]], data_type: str) -> tuple[list[str], list[str]]:
    """数据校验"""
    errors: list[str] = []
    warnings: list[str] = []

    if not data:
        errors.append("文件中没有数据行")
        return errors, warnings

    if data_type == "sales":
        required = ["sku_name", "quantity", "unit_price"]
        for i, row in enumerate(data):
            for field in required:
                if not row.get(field):
                    errors.append(f"第{i + 2}行: 缺少必需字段 [{field}]")
                    if len(errors) > 10:
                        errors.append("...（错误过多，仅显示前10条）")
                        return errors, warnings
            if not row.get("order_date"):
                warnings.append(f"第{i + 2}行: 缺少日期，将使用今天的日期")
                row["order_date"] = datetime.now().strftime("%Y-%m-%d")

    elif data_type == "inventory":
        required = ["sku_name", "quantity"]
        for i, row in enumerate(data):
            for field in required:
                if not row.get(field):
                    errors.append(f"第{i + 2}行: 缺少必需字段 [{field}]")
                    if len(errors) > 10:
                        return errors, warnings

    return errors, warnings


def import_file(filepath: str, data_type: str) -> None:
    """导入用户数据文件"""
    ensure_dirs()

    if not os.path.exists(filepath):
        print(f"❌ 文件不存在: {filepath}")
        sys.exit(1)

    # 备份原始文件
    backup_name = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{os.path.basename(filepath)}"
    shutil.copy2(filepath, os.path.join(RAW_DIR, backup_name))

    # 读取文件
    file_type = detect_file_type(filepath)
    data: list[dict[str, Any]] = []
    if file_type == "excel":
        data = read_excel(filepath)
    elif file_type == "excel_legacy":
        read_excel(filepath)  # 会打印友好提示并退出
    elif file_type == "csv":
        data = read_csv_file(filepath)
    else:
        print(f"❌ 不支持的文件格式: {filepath}")
        print("   支持: .xlsx, .csv, .tsv")
        sys.exit(1)

    print(f"📄 读取到 {len(data)} 行数据")

    # 列名映射
    target_map = {
        "sales": SALES_COLUMNS,
        "inventory": INVENTORY_COLUMNS,
        "stores": STORES_COLUMNS,
    }
    target_cols = target_map.get(data_type, SALES_COLUMNS)
    mapped_data, mapping = map_columns(data, target_cols)

    mapped_count = sum(1 for v in mapping.values() if v)
    print(f"🔄 列名映射: {mapped_count}/{len(target_cols)} 个字段已匹配")
    if mapping:
        for target, source in mapping.items():
            if source and source != target:
                print(f"   {source} → {target}")

    # 自动补全计算字段
    mapped_data = auto_fill_computed(mapped_data, data_type)

    # 数据校验
    errors, warnings = validate_data(mapped_data, data_type)
    if warnings:
        for w in warnings[:5]:
            print(f"⚠️  {w}")
    if errors:
        for e in errors[:10]:
            print(f"❌ {e}")
        print("\n请修正数据后重新导入")
        sys.exit(1)

    # 保存标准化数据
    dest_map = {
        "sales": SALES_CSV,
        "inventory": INVENTORY_CSV,
        "stores": STORES_CSV,
    }
    dest = dest_map[data_type]
    save_csv(dest, mapped_data, target_cols)

    type_names = {"sales": "销售数据", "inventory": "库存数据", "stores": "门店数据"}
    print(f"\n✅ {type_names[data_type]}导入成功！共 {len(mapped_data)} 条")
    print(f"   保存至: {dest}")

    print_data_summary()


def print_data_summary() -> None:
    """打印已导入数据概要"""
    print("\n📊 已导入数据概要:")

    if os.path.exists(SALES_CSV):
        with open(SALES_CSV, "r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            rows = list(reader)
            dates = sorted({r.get("order_date", "") for r in rows if r.get("order_date")})
            total_amount = sum(safe_float(r.get("amount", 0)) for r in rows)
            print(f"  • 销售数据: {len(rows)} 条", end="")
            if dates:
                print(f"（{dates[0]} ~ {dates[-1]}）", end="")
            print(f"  总额: ¥{total_amount:,.0f}")
    else:
        print("  • 销售数据: 未导入")

    if os.path.exists(INVENTORY_CSV):
        with open(INVENTORY_CSV, "r", encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
            total_value = sum(safe_float(r.get("total_value", 0)) for r in rows)
            print(f"  • 库存数据: {len(rows)} 条  库存总值: ¥{total_value:,.0f}")
    else:
        print("  • 库存数据: 未导入")

    if os.path.exists(STORES_CSV):
        with open(STORES_CSV, "r", encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
            print(f"  • 门店数据: {len(rows)} 条")
    else:
        print("  • 门店数据: 未导入")


def main() -> None:
    parser = argparse.ArgumentParser(description="新经销生意参谋数据导入助手")
    parser.add_argument(
        "--source",
        choices=["file", "zhoupu"],
        default="file",
        help="数据来源：file=本地文件，zhoupu=舟谱API",
    )
    parser.add_argument("--type", choices=["sales", "inventory", "stores"], help="数据类型")
    parser.add_argument("--file", help="数据文件路径")
    parser.add_argument("--jwt", help="舟谱 JWT（仅 --source zhoupu 时必填）")
    parser.add_argument("--cid", help="舟谱企业 CID（可选，自动识别失败时再填）")
    parser.add_argument("--uid", help="舟谱用户 UID（可选，默认自动识别或1）")
    parser.add_argument("--host", default=DEFAULT_ZHOUPU_HOST, help="舟谱域名")
    parser.add_argument("--start-date", help="销售开始日期，格式 YYYY-MM-DD")
    parser.add_argument("--end-date", help="销售结束日期，格式 YYYY-MM-DD")
    parser.add_argument("--page-size", type=int, default=200, help="分页大小，默认200")
    parser.add_argument("--env-a", default="", help="可选请求头 Env-a")
    args = parser.parse_args()

    if args.source == "zhoupu":
        if not args.jwt:
            print("❌ 舟谱模式必须传 --jwt")
            print(
                "   示例：python3 import_data.py --source zhoupu --jwt '你的token' --cid 99999999"
            )
            sys.exit(1)
        if is_placeholder_jwt(args.jwt):
            print("❌ 当前 JWT 还是占位值，不能访问舟谱。")
            print("   请先运行：uv run smb fetch login zhoupu")
            sys.exit(1)
        try:
            import_from_zhoupu(
                jwt_token=args.jwt,
                cid=args.cid,
                uid=args.uid,
                host=args.host,
                start_date=args.start_date or "",
                end_date=args.end_date or "",
                page_size=args.page_size,
                env_a=args.env_a,
            )
        except Exception as e:
            print(f"❌ 舟谱导入失败: {e}")
            print("   请检查：")
            print("   1) JWT 是否有效（重新登录舟谱后更新 token 再试）")
            print("   2) CID 是否正确（可显式传 --cid）")
            print("   3) 网络是否可访问 portal.zhoupudata.com")
            sys.exit(1)
    elif args.file and args.type:
        import_file(args.file, args.type)
    else:
        print("用法:")
        print(
            "  舟谱自动拉数:  python3 import_data.py --source zhoupu "
            "--jwt '你的token' --cid 99999999"
        )
        print("  导入销售数据:  python3 import_data.py --type sales --file 你的文件.xlsx")
        print("  导入库存数据:  python3 import_data.py --type inventory --file 你的文件.xlsx")
        print("  导入门店数据:  python3 import_data.py --type stores --file 你的文件.csv")


if __name__ == "__main__":
    main()
