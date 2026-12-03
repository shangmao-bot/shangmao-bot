#!/usr/bin/env python3
"""数据导入脚本 — 解析 Excel/CSV 并标准化为统一格式"""


import sys as _smb_sys
from pathlib import Path as _smb_Path
_smb_shared = _smb_Path(__file__).resolve().parent.parent / '_shared'
if _smb_shared.is_dir() and str(_smb_shared) not in _smb_sys.path:
    _smb_sys.path.insert(0, str(_smb_shared))

import argparse
import base64
import csv
import hashlib
import json
import os
import shutil
import ssl
import sys
import time
from datetime import datetime, timedelta
from http.client import HTTPException
from urllib import error, parse, request

_SSL_CTX = ssl.create_default_context()

# 定位共享常量目录
SKILL_DIR = os.path.dirname(os.path.abspath(__file__))

from constants import (
    DATA_DIR, RAW_DIR, REPORTS_DIR, CONFIG_FILE,
    SALES_CSV, INVENTORY_CSV, STORES_CSV,
    SALES_COLUMNS, INVENTORY_COLUMNS, STORES_COLUMNS,
    COLUMN_ALIASES,
)
from data_loader import ensure_dirs, save_csv, safe_float
from readonly_guard import validate_http_url, write_secure_json


DEFAULT_ZHOUPU_HOST = "https://portal.zhoupudata.com"


def normalize_jwt(token):
    """统一清理 Bearer 前缀。"""
    raw = (token or "").strip()
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip()
    return raw


def is_placeholder_jwt(token):
    """识别安装包里的占位 JWT。"""
    raw = normalize_jwt(token)
    if not raw:
        return True
    if raw.upper() == "PLACEHOLDER":
        return True
    return any(part.upper() == "PLACEHOLDER" for part in raw.split("."))


def decode_jwt_payload(token):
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
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return {}


def pick_first(d, keys, default=""):
    """按候选字段顺序取值，支持大小写忽略"""
    if not isinstance(d, dict):
        return default
    for key in keys:
        if key in d and d[key] not in (None, ""):
            return d[key]
    lower_map = {str(k).lower(): k for k in d.keys()}
    for key in keys:
        src = lower_map.get(str(key).lower())
        if src is not None and d[src] not in (None, ""):
            return d[src]
    return default


def to_ymd(value):
    """将日期时间值转为 YYYY-MM-DD"""
    if value in (None, ""):
        return ""
    text = str(value).strip().replace("T", " ")
    if not text:
        return ""
    # 毫秒时间戳
    if text.isdigit() and len(text) >= 10:
        try:
            ts = int(text[:10])
            return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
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


def write_csv_with_header(filepath, rows, fieldnames):
    """即使 rows 为空也写表头，避免文件缺失"""
    os.makedirs(os.path.dirname(filepath), exist_ok=True)
    with open(filepath, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        if rows:
            writer.writerows(rows)


def load_existing_config():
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

    def __init__(self, jwt_token, cid=None, uid=None, host=DEFAULT_ZHOUPU_HOST, env_a=""):
        self.jwt_token = normalize_jwt(jwt_token)
        if is_placeholder_jwt(self.jwt_token):
            raise RuntimeError("当前配置里的舟谱 JWT 还是占位值，请先运行：uv run smb fetch login zhoupu")
        validate_http_url(host, allowed_hosts=("zhoupudata.com",), allow_http=False)
        self.host = host.rstrip("/")
        self.cid = cid
        self.uid = uid
        self.env_a = env_a

    def _headers(self):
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
        method,
        path,
        data=None,
        params=None,
        *,
        max_retries=5,
        base_backoff=1.5,
        sleep_fn=time.sleep,
    ):
        """发送只读 HTTP 请求并返回 JSON，对 429/502/503/504 及瞬时断链自动指数退避重试。"""
        url = path if path.startswith("http") else f"{self.host}{path}"
        if params:
            qs = parse.urlencode(params)
            url = f"{url}?{qs}"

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
                    delay = retry_after if retry_after is not None else min(
                        25.0, base_backoff * (2 ** (attempt - 1))
                    )
                    print(
                        f"  ⏳ 舟谱接口瞬时限流/繁忙（HTTP {status}），{delay:.1f}s 后自动重试（第 {attempt}/{attempts - 1} 次）...",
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
                        f"  ⏳ 舟谱网络瞬时抖动（{type(e).__name__}），{delay:.1f}s 后自动重试（第 {attempt}/{attempts - 1} 次）...",
                        file=sys.stderr,
                        flush=True,
                    )
                    sleep_fn(delay)
                    continue
                raise RuntimeError(f"网络请求失败（已重试 {attempts - 1} 次）: {e}") from e

            if status in self._RETRYABLE_STATUSES:
                if attempt < attempts:
                    delay = retry_after if retry_after is not None else min(
                        25.0, base_backoff * (2 ** (attempt - 1))
                    )
                    print(
                        f"  ⏳ 舟谱接口瞬时繁忙（HTTP {status}），{delay:.1f}s 后自动重试（第 {attempt}/{attempts - 1} 次）...",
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
            except Exception:
                raise RuntimeError(f"接口返回非 JSON（HTTP {status}）: {url}")

        raise RuntimeError(f"舟谱接口多次重试仍失败: {last_err or url}")

    @staticmethod
    def extract_records(resp):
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

        records = []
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

    def fetch_paged(self, path, base_payload, page_size=100, name="接口"):
        """分页拉全量 records"""
        all_records = []
        page = 1
        last_signature = None

        while page <= 500:
            payload = dict(base_payload or {})
            payload["current"] = page
            payload["pageNum"] = page
            payload["pageSize"] = page_size
            payload["size"] = page_size

            resp = {}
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
                        f"  ⏳ {name} 第 {page} 页服务端瞬时异常（code={code}），{wait_s:.1f}s 后重试（第 {page_try}/2 次）...",
                        file=sys.stderr,
                        flush=True,
                    )
                    time.sleep(wait_s)
                    continue
                raise RuntimeError(f"{name}失败（HTTP {status} / code={code}）: {msg}")

            records, total = self.extract_records(resp)
            print(f"  {name} 第{page}页: {len(records)} 条", flush=True)
            if page == 1 or page % 10 == 0 or (total and len(all_records) + len(records) >= total) or len(records) < page_size:
                total_txt = f" / 共 {total} 条" if total else ""
                print(
                    f"[舟谱抓取] {name} 第 {page} 页（本段已拉 {len(all_records) + len(records)} 条{total_txt}）",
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
            if total and len(all_records) >= total:
                break
            if len(records) < page_size:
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

        return all_records


def build_goods_index(goods_records):
    """构建商品索引，补全 category/brand/基本单位成本（绝不把箱/包装进价混作基本单位成本）"""
    by_id = {}
    by_name = {}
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
        base_cost = safe_float(raw_base_cost) if raw_base_cost not in (None, "") else 0.0
        item = {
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


def _clean_number(val):
    """清洗舟谱数值字段：去逗号、去单位文字、去百分号"""
    if val in (None, ""):
        return 0
    s = str(val).replace(",", "").replace("%", "").strip()
    # 去掉尾部中文单位（如 "16587袋"）
    import re
    m = re.match(r"^([+-]?\d+\.?\d*)", s)
    return float(m.group(1)) if m else 0


def pick_number(d, keys, default=0, skip_zero=False):
    """按候选字段顺序取数值；skip_zero=True 时跳过 0，继续找后备字段。"""
    for key in keys:
        raw = pick_first(d, (key,), None)
        if raw in (None, ""):
            continue
        value = _clean_number(raw)
        if skip_zero and value == 0:
            continue
        return value
    return default


def normalize_sales_rows(sales_records, goods_index_by_id, goods_index_by_name, default_date):
    """舟谱销售记录 -> 标准 sales.csv

    数据源已从 /toliman/report/sales/summary（按 SKU 聚合）切换为
    /toliman/report/sales/detail（订单×SKU 明细）。后者每条记录是一行订单明细，
    含真实订单号、业务员、配送员、促销/常规标记、6 个时间节点、退货、签收差异等。
    """
    rows = []
    for idx, src in enumerate(sales_records, 1):
        row = {k: "" for k in SALES_COLUMNS}

        row["order_id"] = str(
            pick_first(
                src,
                ("orderId", "orderNo", "billNo", "saleOrderNo", "salesOrderNo", "documentId", "id"),
                "",
            )
        ) or f"ZP-{idx}"
        row["origin_order_no"] = str(pick_first(src, ("originStr", "originNo", "outerOrderNo"), ""))
        row["order_date"] = to_ymd(
            pick_first(
                src,
                ("orderDate", "workDate", "billDate", "saleDate", "submitTime", "submitTimeFrom", "createTime", "date"),
                default_date,
            )
        ) or default_date
        row["store_id"] = str(pick_first(src, ("consumerId", "customerId", "storeId", "buyerId"), ""))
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
        if any(tok in raw_state_txt for tok in ("作废", "已取消", "取消", "关闭", "驳回", "cancel", "void")):
            order_status = "cancelled"
        elif any(
            tok in raw_state_txt
            for tok in ("待审", "待审核", "待财务", "待确认", "草稿", "未审", "未确认", "pending", "draft")
        ) or (fin_amount_raw == 0 and plan_amount_raw != 0):
            order_status = "pending"
        else:
            order_status = "confirmed"
        row["order_status"] = order_status

        # detail 端点字段名跟 summary 略有差别，做并集兼容；严格保持基本单位口径一致。
        qty = pick_number(
            src,
            (
                "financeSalesBaseQuantity", "financeSalesQuantity",
                "salesPlanBaseQuantity", "salesPlanQuantity",
                "planBaseQuantity", "planQuantity",
                "saleNum", "quantity", "qty", "num",
            ),
            0,
            skip_zero=True,
        )
        raw_price = pick_first(src, ("baseSalesPrice", "salePrice", "unitPrice", "price"), None)
        raw_price_present = raw_price not in ("", None)
        unit_price = safe_float(raw_price) if raw_price_present else 0.0
        # 严格仅取基本单位成本价（绝不把 pkgPurchase 整箱进价混入基本单位数量！）
        cost_price = safe_float(
            pick_first(src, ("baseCostPrice", "basePurchase", "costPrice", "purchasePrice"), 0)
        )
        raw_amount_present = (
            pick_first(
                src,
                (
                    "financeSalesAmount",
                    "salesPlanAmount", "planAmount",
                    "saleAmount", "amount", "totalAmount",
                ),
                None,
            )
            not in ("", None)
        )
        amount = pick_number(
            src,
            (
                "financeSalesAmount",
                "salesPlanAmount", "planAmount",
                "saleAmount", "amount", "totalAmount",
            ),
            0,
            skip_zero=True,
        )
        cost_amount = pick_number(
            src,
            ("financeCostAmount", "costAmount", "totalCost"),
            0,
            skip_zero=True,
        )
        gross_profit = pick_number(
            src,
            ("financeProfit", "estimatedProfit", "grossProfit", "profitAmount", "profit"),
            0,
            skip_zero=True,
        )

        # 用商品档案补 category/brand/基本单位成本/基本单位名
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
            if not cost_price and goods_ref.get("cost_price"):
                cost_price = safe_float(goods_ref.get("cost_price"))
            if not row["sku_id"]:
                row["sku_id"] = goods_ref.get("sku_id", "")

        row["unit_basis"] = str(
            pick_first(src, ("baseUnitName", "unitName", "unit"), "")
            or (goods_ref.get("base_unit", "") if goods_ref else "")
        )

        if not amount and qty and unit_price:
            amount = qty * unit_price
        if not cost_amount and qty and cost_price:
            cost_amount = qty * cost_price
        if cost_amount and qty and not cost_price:
            cost_price = cost_amount / qty
        # 严禁缺成本时伪造 100% 毛利：仅当存在有效记账成本时才推算毛利
        if not gross_profit and amount and cost_amount:
            gross_profit = amount - cost_amount

        row["quantity"] = str(round(qty, 4)) if qty else ""
        # 严守显式 0（如免费赠品 0 元）与缺失 None 区分：有字段且为 0 时保留 "0.00"
        row["unit_price"] = (
            str(round(unit_price, 4))
            if unit_price
            else ("0.00" if raw_price_present else "")
        )
        row["cost_price"] = str(round(cost_price, 4)) if cost_price else ""
        row["amount"] = (
            str(round(amount, 2))
            if amount
            else ("0.00" if raw_amount_present else "")
        )
        row["cost_amount"] = str(round(cost_amount, 2)) if cost_amount else ""
        row["gross_profit"] = str(round(gross_profit, 2)) if gross_profit else ""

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
        # 舟谱 /toliman/report/sales/detail 端点在 schema 中逐行包含退货字段，
        # 未发生退货的行其 JSON 值为 null（None）；仅当键存在且值为 None 时规范为 "0.00"/"0"，
        # 若键缺失或为未知空字符串 "" 则保持空串（严守 NULL ≠ 0）。
        raw_ret_amt = pick_first(src, ("financeReturnAmount", "returnAmount"), None)
        ret_amt_vals = [src[k] for k in ("financeReturnAmount", "returnAmount") if k in src]
        has_ret_amt_null = bool(ret_amt_vals) and all(v is None for v in ret_amt_vals)
        if raw_ret_amt not in ("", None):
            row["return_amount"] = str(round(_clean_number(raw_ret_amt), 2))
        elif has_ret_amt_null:
            row["return_amount"] = "0.00"
        else:
            row["return_amount"] = ""

        raw_ret_qty = pick_first(src, ("financeReturnBaseQuantity", "returnQuantity"), None)
        ret_qty_vals = [
            src[k] for k in ("financeReturnBaseQuantity", "returnQuantity") if k in src
        ]
        has_ret_qty_null = bool(ret_qty_vals) and all(v is None for v in ret_qty_vals)
        if raw_ret_qty not in ("", None):
            row["return_quantity"] = str(round(_clean_number(raw_ret_qty), 4))
        elif has_ret_qty_null:
            row["return_quantity"] = "0"
        else:
            row["return_quantity"] = ""

        row["sign_diff_amount"] = str(
            round(_clean_number(pick_first(src, ("signDifferenceAmount",), 0)), 2)
        ) if pick_first(src, ("signDifferenceAmount",), "") not in ("", None) else ""
        row["sign_diff_quantity"] = str(
            round(_clean_number(pick_first(src, ("signDifferenceBaseQuantity",), 0)), 4)
        ) if pick_first(src, ("signDifferenceBaseQuantity",), "") not in ("", None) else ""
        row["source_system"] = "zhoupu"
        row["source_table"] = "toliman_report_sales_detail"
        if row["return_amount"] or row["return_quantity"]:
            row["return_source"] = "zhoupu_sales_detail_inline"

        rows.append(row)
    return rows


def normalize_inventory_rows(inv_records, goods_index_by_id, goods_index_by_name):
    """舟谱库存记录 -> 标准 inventory.csv
    真实API: /toliman/stock/report/query-realtime-stock-search
    关键字段: physicalQuantity(实物库存), baseCostPrice(成本单价),
              physicalCostAmount(成本总额), brandName, categoryName, warehouseName
    """
    rows = []
    for src in inv_records:
        row = {k: "" for k in INVENTORY_COLUMNS}
        row["sku_id"] = str(
            pick_first(src, ("goodsId", "skuId", "productId", "articleNumber", "barcode"), "")
        )
        row["sku_name"] = str(pick_first(src, ("goodsName", "skuName", "name", "productName"), ""))
        row["category"] = str(
            pick_first(src, ("categoryName", "typeNameLevel", "goodsTypeName", "category", "typeName"), "")
        )
        row["brand"] = str(pick_first(src, ("brandName", "brand"), ""))

        # 舟谱实时库存接口: physicalQuantity=实物数量, availableQuantity=可用数量
        # 严格区分显式 0（有库存字段且值为 0）与真正缺失（None/"" → 留空待核）
        raw_qty = pick_first(
            src,
            ("physicalQuantity", "availableQuantity", "stockQty", "stockNum", "quantity", "qty", "num"),
            None,
        )
        qty_present = raw_qty not in (None, "")
        qty = safe_float(raw_qty) if qty_present else 0.0
        # 仅取基本单位成本价（绝不把 pkgCostPrice / pkgPurchase 整箱成本混作基本单位成本！）
        raw_unit_cost = pick_first(
            src,
            ("baseCostPrice", "unitCost", "costPrice", "purchasePrice", "basePurchase"),
            None,
        )
        unit_cost = safe_float(raw_unit_cost) if raw_unit_cost not in (None, "") else 0.0
        # physicalCostAmount=实物库存成本总额
        raw_total_value = pick_first(
            src,
            ("physicalCostAmount", "availableCostAmount", "stockAmount", "totalValue", "stockValue", "amount"),
            None,
        )
        total_value = safe_float(raw_total_value) if raw_total_value not in (None, "") else 0.0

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
            if not unit_cost and goods_ref.get("cost_price"):
                unit_cost = safe_float(goods_ref.get("cost_price"))
            if not row["sku_id"]:
                row["sku_id"] = goods_ref.get("sku_id", "")

        if not total_value and qty_present and qty and unit_cost:
            total_value = qty * unit_cost

        row["quantity"] = str(round(qty, 4)) if qty_present else ""
        row["unit_cost"] = str(round(unit_cost, 4)) if unit_cost > 0 else ""
        row["total_value"] = str(round(total_value, 2)) if (total_value > 0 or (qty_present and qty == 0 and unit_cost > 0)) else ""
        row["unit_basis"] = str(
            pick_first(src, ("baseUnitName", "unitName", "unit"), "")
            or (goods_ref.get("base_unit", "") if goods_ref else "")
        )
        row["expiry_date"] = to_ymd(pick_first(src, ("expiryDate", "expireDate", "shelfLifeDate"), ""))
        row["last_sale_date"] = to_ymd(
            pick_first(src, ("lastSaleDate", "latestSaleDate", "lastOutDate"), "")
        )
        row["avg_daily_sales"] = str(
            safe_float(pick_first(src, ("avgDailySales", "avgDailySale", "dailySales"), 0))
        ) if pick_first(src, ("avgDailySales", "avgDailySale", "dailySales"), "") not in ("", None) else ""
        row["days_of_stock"] = str(
            safe_float(pick_first(src, ("daysOfStock", "stockDays", "availableDays"), 0))
        ) if pick_first(src, ("daysOfStock", "stockDays", "availableDays"), "") not in ("", None) else ""
        row["warehouse"] = str(
            pick_first(
                src,
                ("warehouseName", "warehouse", "consumerWarehouseName", "storehouseName"),
                "",
            )
        )
        rows.append(row)
    return rows


def derive_store_rows(store_records, sales_rows, inv_records):
    """优先使用门店接口；没有时从销售/库存数据反推门店列表"""
    result = []
    seen = set()

    def add_row(store_id, store_name, area="", store_type="", tier="", salesperson="", monthly_target=""):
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
            pick_first(src, ("groupName", "storeType", "consumerType", "customerType", "channelName"), ""),
            pick_first(src, ("gradeName", "tier", "levelName"), ""),
            pick_first(src, ("consumerManagerName", "serviceStaffName", "salesmanName", "managerName", "workOperName"), ""),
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


def _mask_id(val):
    s = str(val or "").strip()
    if len(s) <= 4:
        return "***"
    return f"{s[:2]}***{s[-2:]}"


def _iter_date_chunks(start_date, end_date, chunk_days=7):
    """将跨度较长的销售明细按 <=7 天切段，避免深分页超时及 500 页截断上限。"""
    try:
        d_start = datetime.strptime(start_date[:10], "%Y-%m-%d").date()
        d_end = datetime.strptime(end_date[:10], "%Y-%m-%d").date()
    except Exception:
        return [(start_date, end_date)]
    if d_end < d_start or (d_end - d_start).days + 1 <= chunk_days:
        return [(d_start.isoformat(), d_end.isoformat())]
    chunks = []
    cur = d_start
    step = max(1, int(chunk_days))
    while cur <= d_end:
        seg_end = min(d_end, cur + timedelta(days=step - 1))
        chunks.append((cur.isoformat(), seg_end.isoformat()))
        cur = seg_end + timedelta(days=1)
    return chunks


def import_from_zhoupu(jwt_token, cid=None, uid=None, host=DEFAULT_ZHOUPU_HOST, start_date="", end_date="", page_size=200, env_a=""):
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
        uid = (
            jwt_info.get("uid")
            or jwt_info.get("userId")
            or jwt_info.get("id")
            or 1
        )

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
    sales_records = []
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

    # 客户档案：已确认真实 API 为 /redcoast/store-query/search
    store_records = []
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
    inventory_rows = normalize_inventory_rows(inventory_records, by_id, by_name)
    store_rows = derive_store_rows(store_records, sales_rows, inventory_records)

    # 严守「NULL ≠ 0」铁律：若库存接口未返回数据，绝不拿商品档案捏造 quantity=0，
    # 只写表头，让下游看板将库存总额与临期指标严格标为「待核」。
    if not inventory_rows:
        print(
            "  ⚠️ 实时库存接口未返回库存行（可能无库存权限或筛选为空）；已保持空表标「待核」，绝不补 0",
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

    print("\n✅ 舟谱数据导入完成！")
    print(f"  • 销售数据: {len(sales_rows)} 条 → {SALES_CSV}")
    print(f"  • 库存数据: {len(inventory_rows)} 条 → {INVENTORY_CSV}")
    print(f"  • 门店数据: {len(store_rows)} 条 → {STORES_CSV}")
    print_data_summary()


def detect_file_type(filepath):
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


def read_excel(filepath):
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

    headers = [str(h).strip() if h else f"列{i+1}" for i, h in enumerate(rows[0])]
    data = []
    for row in rows[1:]:
        if all(v is None for v in row):
            continue
        record = {}
        for i, h in enumerate(headers):
            val = row[i] if i < len(row) else None
            record[h] = str(val).strip() if val is not None else ""
        data.append(record)
    return data


def read_csv_file(filepath):
    """读取 CSV 文件"""
    encodings = ["utf-8-sig", "utf-8", "gbk", "gb2312", "gb18030", "latin1"]
    decode_success = False
    for enc in encodings:
        try:
            with open(filepath, "r", encoding=enc) as f:
                # 检测分隔符
                sample = f.read(4096)
                f.seek(0)
                if "\t" in sample and "," not in sample:
                    delimiter = "\t"
                else:
                    delimiter = ","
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


def map_columns(data, target_columns):
    """智能列名映射"""
    if not data:
        return data, {}

    source_cols = list(data[0].keys())
    mapping = {}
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
        found = False
        for alias in aliases:
            if alias in source_cols:
                mapping[target] = alias
                found = True
                break

        if not found:
            # 模糊匹配（包含关键词）
            for src in source_cols:
                if target in src or src in target:
                    mapping[target] = src
                    found = True
                    break

    # 应用映射
    mapped_data = []
    for row in data:
        new_row = {}
        for target in target_columns:
            source = mapping.get(target)
            if source and source in row:
                new_row[target] = row[source]
            else:
                new_row[target] = ""
        mapped_data.append(new_row)

    return mapped_data, mapping


def auto_fill_computed(data, data_type):
    """自动填充可计算的字段"""
    for row in data:
        if data_type == "sales":
            # 如果有单价和数量但没有金额
            qty = safe_float(row.get("quantity"))
            price = safe_float(row.get("unit_price"))
            cost = safe_float(row.get("cost_price"))

            if not safe_float(row.get("amount")) and qty and price:
                row["amount"] = str(round(qty * price, 2))
            if not safe_float(row.get("cost_amount")) and qty and cost:
                row["cost_amount"] = str(round(qty * cost, 2))
            if not safe_float(row.get("gross_profit")):
                amt = safe_float(row.get("amount"))
                cost_amt = safe_float(row.get("cost_amount"))
                if amt and cost_amt:
                    row["gross_profit"] = str(round(amt - cost_amt, 2))

        elif data_type == "inventory":
            qty = safe_float(row.get("quantity"))
            cost = safe_float(row.get("unit_cost"))
            if not safe_float(row.get("total_value")) and qty and cost:
                row["total_value"] = str(round(qty * cost, 2))

    return data


def validate_data(data, data_type):
    """数据校验"""
    errors = []
    warnings = []

    if not data:
        errors.append("文件中没有数据行")
        return errors, warnings

    if data_type == "sales":
        required = ["sku_name", "quantity", "unit_price"]
        for i, row in enumerate(data):
            for field in required:
                if not row.get(field):
                    errors.append(f"第{i+2}行: 缺少必需字段 [{field}]")
                    if len(errors) > 10:
                        errors.append("...（错误过多，仅显示前10条）")
                        return errors, warnings
            if not row.get("order_date"):
                warnings.append(f"第{i+2}行: 缺少日期，将使用今天的日期")
                row["order_date"] = datetime.now().strftime("%Y-%m-%d")

    elif data_type == "inventory":
        required = ["sku_name", "quantity"]
        for i, row in enumerate(data):
            for field in required:
                if not row.get(field):
                    errors.append(f"第{i+2}行: 缺少必需字段 [{field}]")
                    if len(errors) > 10:
                        return errors, warnings

    return errors, warnings


def import_file(filepath, data_type):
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


def print_data_summary():
    """打印已导入数据概要"""
    print("\n📊 已导入数据概要:")

    if os.path.exists(SALES_CSV):
        with open(SALES_CSV, "r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            rows = list(reader)
            dates = sorted(set(r.get("order_date", "") for r in rows if r.get("order_date")))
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


def main():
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
    parser.add_argument("--page-size", type=int, default=100, help="分页大小，默认100")
    parser.add_argument("--env-a", default="", help="可选请求头 Env-a")
    args = parser.parse_args()

    if args.source == "zhoupu":
        if not args.jwt:
            print("❌ 舟谱模式必须传 --jwt")
            print("   示例：python3 import_data.py --source zhoupu --jwt '你的token' --cid 99999999")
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
        print("  舟谱自动拉数:  python3 import_data.py --source zhoupu --jwt '你的token' --cid 99999999")
        print("  导入销售数据:  python3 import_data.py --type sales --file 你的文件.xlsx")
        print("  导入库存数据:  python3 import_data.py --type inventory --file 你的文件.xlsx")
        print("  导入门店数据:  python3 import_data.py --type stores --file 你的文件.csv")


if __name__ == "__main__":
    main()
