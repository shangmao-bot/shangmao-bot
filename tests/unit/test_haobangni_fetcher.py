"""好帮你 D 系列（奋德 ERP）只读自动抓取器单元测试。"""

from __future__ import annotations

import csv
import hashlib
import importlib.util
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import pytest

from shangmao.connectors.adapters.dealer_bundle import (
    build_standard_package_from_dealer_bundle,
)
from shangmao.connectors.auto_fetch import (
    AutoFetchCredentials,
    _build_ephemeral_config,
    resolve_fetcher_spec,
    run_auto_fetch,
    validate_erp_host,
)
from shangmao.ingest.tabular_importer import precheck_package

REPO_ROOT = Path(__file__).resolve().parents[2]
FETCHER_PATH = REPO_ROOT / "fetchers" / "haobangni" / "haobangni_auto_refresh.py"
pytestmark = pytest.mark.unit


def _load_hbn_module(mod_name: str = "_test_haobangni_mod") -> Any:
    spec = importlib.util.spec_from_file_location(mod_name, str(FETCHER_PATH))
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_mock_hbn_server(
    *,
    expected_user: str = "demo_boss",
    expected_pass: str = "Secret#2026",
    expire_once_on_sales: bool = False,
    forbid_fees: bool = False,
    forbid_inventory_moves: bool = False,
    enable_ar_bills: bool = False,
    enable_ar_analysis: bool = False,
    ar_analysis_straddling: bool = False,
    enable_ap_bills: bool = False,
    include_zero_normal_supplier: bool = False,
    sales_by_date: dict[str, list[dict[str, Any]]] | None = None,
    truncate_sales_span_gt_days: int | None = None,
    fail_sales_once_for_span: tuple[str, str] | None = None,
    crash_sales_after_calls: int | None = None,
) -> tuple[ThreadingHTTPServer, str, dict[str, Any]]:
    """启动纯本地合成好帮你 D 系列后端，验证签名、分页、自适应二分、账龄/到期与 9 表数据流。"""
    expected_sha1 = hashlib.sha1(expected_pass.encode("utf-8")).hexdigest()
    state: dict[str, Any] = {
        "login_calls": 0,
        "refresh_calls": 0,
        "sales_calls": 0,
        "sales_segments": [],
        "expired_once": False,
        "failed_span_once": False,
        "requests": [],
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, obj: Any) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _verify_nonce(self, method: str, raw_body: str, user_id: str) -> bool:
            ts_str = self.headers.get("timestamp", "")
            got_nonce = self.headers.get("nonce", "")
            if not ts_str.isdigit() or not got_nonce:
                return False
            ts = int(ts_str)
            step = 3 if method in ("PUT", "DELETE") else 60
            bucket = str(ts // step)
            data_for_sign = (
                json.dumps(raw_body, ensure_ascii=False)
                if method == "PUT"
                else raw_body
            )
            expected_nonce = hashlib.md5(
                f"{data_for_sign}{user_id}{self.path}{bucket}".encode()
            ).hexdigest()
            return got_nonce == expected_nonce

        def do_PUT(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw_body = self.rfile.read(length).decode("utf-8")
            state["requests"].append(("PUT", self.path))

            if self.path == "/api/auth/login":
                state["login_calls"] += 1
                if not self._verify_nonce("PUT", raw_body, ""):
                    self._send_json(200, {"flag": False, "code": 400, "msg": "nonce签名错误"})
                    return
                qs = parse_qs(raw_body)
                u = (qs.get("username") or [""])[0]
                p = (qs.get("password") or [""])[0]
                if u != expected_user or p != expected_sha1:
                    self._send_json(200, {"flag": False, "code": 401, "msg": "账号或密码错误"})
                    return
                self._send_json(
                    200,
                    {
                        "flag": True,
                        "code": 200,
                        "data": {
                            "token": "hbn-tok-initial-001",
                            "refreshToken": "hbn-rt-001",
                        },
                    },
                )
                return

            if self.path == "/api/auth/refresh":
                state["refresh_calls"] += 1
                if not self._verify_nonce("PUT", raw_body, ""):
                    self._send_json(
                        200, {"flag": False, "code": 400, "msg": "refresh nonce签名错误"}
                    )
                    return
                qs = parse_qs(raw_body)
                rt = (qs.get("refresh_token") or [""])[0]
                if rt != "hbn-rt-001":
                    self._send_json(200, {"flag": False, "code": 401, "msg": "refreshToken无效"})
                    return
                self._send_json(
                    200,
                    {
                        "flag": True,
                        "code": 200,
                        "data": {
                            "token": "hbn-tok-refreshed-002",
                            "refreshToken": "hbn-rt-002",
                        },
                    },
                )
                return

            self._send_json(404, {"flag": False, "code": 404, "msg": "not found"})

        def do_GET(self) -> None:
            state["requests"].append(("GET", self.path))
            tok = self.headers.get("Authorization", "")
            if tok not in ("hbn-tok-initial-001", "hbn-tok-refreshed-002"):
                self._send_json(401, {"flag": False, "code": 901, "msg": "未登录"})
                return
            if self.path == "/api/platform/system/accounts/userInfo":
                self._send_json(
                    200,
                    {
                        "accountId": "1001",
                        "userId": "880011223344",
                        "userName": expected_user,
                        "tenantId": "990011",
                        "dateline": "2026-12-18",
                    },
                )
                return
            self._send_json(404, {"flag": False, "code": 404, "msg": "not found"})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw_body = self.rfile.read(length).decode("utf-8")
            state["requests"].append(("POST", self.path))

            tok = self.headers.get("Authorization", "")
            if tok not in ("hbn-tok-initial-001", "hbn-tok-refreshed-002"):
                self._send_json(401, {"flag": False, "code": 901, "msg": "未登录"})
                return
            if not self._verify_nonce("POST", raw_body, "880011223344"):
                self._send_json(200, {"flag": False, "code": 400, "msg": "POST nonce签名失败"})
                return

            payload = json.loads(raw_body or "{}")
            page = int(payload.get("page") or 1)

            if self.path == "/api/basisfiles/goods/goodsInfo/search":
                rows = (
                    [
                        {
                            "code": "SKU001",
                            "name": "合成纯净水550ml",
                            "unitName": "瓶",
                            "goodsCategoryName": "饮料",
                            "brandName": "示例品牌A",
                        },
                        {
                            "code": "SKU002",
                            "name": "合成薯片原味",
                            "unitName": "袋",
                            "goodsCategoryName": "休闲食品",
                            "brandName": "示例品牌B",
                        },
                    ]
                    if page == 1
                    else []
                )
                self._send_json(
                    200, {"flag": True, "code": 200, "data": {"total": 2, "list": rows}}
                )
                return

            if self.path == "/api/basisfiles/customer/info/search":
                rows = (
                    [
                        {
                            "code": "C001",
                            "name": "合成示范便利店",
                            "salesAreaName": "城东片区",
                            "customerCategoryName": "便利店",
                            "creditRating": "A",
                            "salesUserName": "业务员甲",
                            # 以下为合成 PII，严禁出现在任何输出文件中
                            "addr": "绝密测试路88号",
                            "linkman": "绝密联系人张三",
                            "linkmanPhone": "13900001234",
                            "taxNumber": "91530000SECRET",
                            "accountNumber": "6222020000SECRET",
                        }
                    ]
                    if page == 1
                    else []
                )
                self._send_json(
                    200, {"flag": True, "code": 200, "data": {"total": 1, "list": rows}}
                )
                return

            if self.path == "/api/invoicing/report/StorageStatisticsReport/search":
                # 必须携带 groupCols: []
                if "groupCols" not in payload:
                    self._send_json(
                        200, {"flag": True, "code": 200, "data": {"total": 0, "list": []}}
                    )
                    return
                rows = (
                    [
                        {
                            "storageName": "一号主仓",
                            "goodsCode": "SKU001",
                            "goodsName": "合成纯净水550ml",
                            "goodsCategoryName": "饮料",
                            "brandName": "示例品牌A",
                            "existingNum": 500,
                            "usableNum": 460,
                            "costPrice": 1.2,
                            "costAmount": 600.0,
                        },
                        {
                            "storageName": "一号主仓",
                            "goodsCode": "SKU002",
                            "goodsName": "合成薯片原味",
                            "goodsCategoryName": "休闲食品",
                            "brandName": "示例品牌B",
                            "existingNum": 0,
                            "usableNum": 0,
                            "costPrice": 4.0,
                            "costAmount": 0.0,
                        },
                    ]
                    if page == 1
                    else []
                )
                self._send_json(
                    200, {"flag": True, "code": 200, "data": {"total": 2, "list": rows}}
                )
                return

            if self.path == "/api/invoicing/report/shelfLifeAlertReport/search":
                rows = (
                    [
                        {
                            "storageName": "一号主仓",
                            "goodsCode": "SKU001",
                            "existingNum": 120,
                            "deadlineDate": "2027-01-15",
                        },
                        {
                            "storageName": "一号主仓",
                            "goodsCode": "SKU001",
                            "existingNum": 0,
                            "deadlineDate": "2026-12-20",  # 零库存旧批绝不可误合并为最早效期
                        },
                    ]
                    if page == 1
                    else []
                )
                self._send_json(
                    200, {"flag": True, "code": 200, "data": {"total": 2, "list": rows}}
                )
                return

            if self.path == "/api/invoicing/storage/stockBatch/search":
                self._send_json(
                    200, {"flag": True, "code": 200, "data": {"total": 0, "list": []}}
                )
                return

            if self.path == "/api/invoicing/report/salesFlowReport/search":
                state["sales_calls"] += 1
                s_start = str(payload.get("startDate") or "")
                s_end = str(payload.get("endDate") or "")
                state["sales_segments"].append((s_start, s_end, page))
                if (
                    crash_sales_after_calls is not None
                    and state["sales_calls"] > crash_sales_after_calls
                ):
                    self._send_json(503, {"flag": False, "code": 503, "msg": "simulated crash"})
                    return
                if (
                    fail_sales_once_for_span is not None
                    and not state["failed_span_once"]
                    and (s_start, s_end) == fail_sales_once_for_span
                ):
                    state["failed_span_once"] = True
                    self._send_json(504, {"flag": False, "code": 504, "msg": "segment timeout"})
                    return
                if expire_once_on_sales and not state["expired_once"]:
                    state["expired_once"] = True
                    self._send_json(
                        200, {"flag": False, "code": -15001, "msg": "token expired"}
                    )
                    return
                if sales_by_date is not None:
                    from datetime import date as _d

                    d1 = _d.fromisoformat(s_start)
                    d2 = _d.fromisoformat(s_end)
                    span_days = (d2 - d1).days + 1
                    matched: list[dict[str, Any]] = []
                    for dk in sorted(sales_by_date.keys()):
                        if s_start <= dk <= s_end:
                            matched.extend(sales_by_date[dk])
                    if (
                        truncate_sales_span_gt_days is not None
                        and span_days > truncate_sales_span_gt_days
                    ):
                        # 模拟单周数据爆量触达 max_pages 截断：每页仅吐 1 条且 declared_total 巨大
                        page_rows = matched[(page - 1) : page]
                        self._send_json(
                            200,
                            {
                                "flag": True,
                                "code": 200,
                                "data": {
                                    "total": max(len(matched) + 50, 100),
                                    "list": page_rows,
                                    "isLastPage": False,
                                },
                            },
                        )
                        return
                    rows_out = matched if page == 1 else []
                    self._send_json(
                        200,
                        {
                            "flag": True,
                            "code": 200,
                            "data": {"total": len(matched), "list": rows_out, "isLastPage": True},
                        },
                    )
                    return
                rows = (
                    [
                        # 正常发货单
                        {
                            "id": "900101",
                            "businessDate": "2026-12-12",
                            "salesFlowBillType": "1",
                            "salesFlowBillTypeName": "发货单",
                            "billNo": "FH20261212001",
                            "sourceNo": "DD20261212001",
                            "storageName": "一号主仓",
                            "customerCode": "C001",
                            "customerName": "合成示范便利店",
                            "salesUserId": "U01",
                            "salesUserName": "业务员甲",
                            "salesAreaId": "A01",
                            "salesAreaName": "城东片区",
                            "salesDeptName": "销售一部",
                            "customerCategoryName": "便利店",
                            "settlementName": "月结",
                            "goodsCode": "SKU001",
                            "goodsName": "合成纯净水550ml",
                            "goodsCategoryName": "饮料",
                            "brandName": "示例品牌A",
                            "unitName": "瓶",
                            "unitNum": 100,
                            "taxPrice": 2.0,
                            "taxAmount": 200.0,
                            "costTaxPrice": 1.2,
                            "costTaxAmount": 120.0,
                            "profitAmount": 80.0,
                            "createTime": "2026-12-12 09:30:00",
                            "auditTime": "2026-12-12 10:00:00",
                            "linkman": "绝密联系人张三",
                            "linkmanPhone": "13900001234",
                            "addr": "绝密测试路88号",
                        },
                        # 售后退货单（负数）
                        {
                            "id": "900102",
                            "businessDate": "2026-12-12",
                            "salesFlowBillType": "3",
                            "salesFlowBillTypeName": "售后退货",
                            "billNo": "TH20261212001",
                            "sourceNo": "FH20261212001",
                            "storageName": "一号主仓",
                            "customerCode": "C001",
                            "customerName": "合成示范便利店",
                            "salesUserName": "业务员甲",
                            "salesAreaName": "城东片区",
                            "goodsCode": "SKU001",
                            "goodsName": "合成纯净水550ml",
                            "unitName": "瓶",
                            "unitNum": -10,
                            "taxPrice": 2.0,
                            "taxAmount": -20.0,
                            "costTaxPrice": 1.2,
                            "costTaxAmount": -12.0,
                        },
                        # 折扣单（数量0，负金额）
                        {
                            "id": "900103",
                            "businessDate": "2026-12-12",
                            "salesFlowBillType": "4",
                            "salesFlowBillTypeName": "折扣单",
                            "billNo": "ZK20261212001",
                            "sourceNo": "FH20261212001",
                            "customerCode": "C001",
                            "customerName": "合成示范便利店",
                            "goodsCode": "SKU001",
                            "goodsName": "合成纯净水550ml",
                            "unitName": "瓶",
                            "unitNum": 0,
                            "taxPrice": 0,
                            "taxAmount": -5.0,
                            "costTaxPrice": 0,
                            "costTaxAmount": 0,
                        },
                        # 小计噪声行（无 id / 无 businessDate / 无 goodsCode）必须自动过滤
                        {
                            "id": None,
                            "businessDate": None,
                            "salesFlowBillType": "",
                            "billNo": "小计",
                            "goodsCode": None,
                            "unitNum": 90,
                            "taxAmount": 175.0,
                        },
                        # 期初行（type=5）必须过滤
                        {
                            "id": "900104",
                            "businessDate": "2026-12-12",
                            "salesFlowBillType": "5",
                            "billNo": "QC001",
                            "customerCode": "C001",
                            "customerName": "合成示范便利店",
                            "goodsCode": "SKU001",
                            "unitNum": 1,
                            "taxAmount": 999.0,
                        },
                    ]
                    if page == 1
                    else []
                )
                self._send_json(
                    200, {"flag": True, "code": 200, "data": {"total": len(rows), "list": rows}}
                )
                return

            if self.path == "/api/invoicing/report/salesReport/search":
                # 净销售额 = 200 - 20 - 5 = 175.00
                self._send_json(
                    200,
                    {
                        "flag": True,
                        "code": 200,
                        "data": {"total": 1, "list": [], "summary": {"salesAmount": 175.0}},
                    },
                )
                return

            if self.path == "/api/invoicing/report/customerReceivableReport/search":
                rows = (
                    [
                        {
                            "customerCode": "C001",
                            "customerName": "合成示范便利店",
                            "receivableBeginAmount": 100.0,
                            "salesAmount": 175.0,
                            "receivableAmount": 80.0,
                            "receivableEndAmount": 195.0,
                            "customerSalesUserName": "业务员甲",
                            "salesAreaName": "城东片区",
                        }
                    ]
                    if page == 1
                    else []
                )
                self._send_json(
                    200, {"flag": True, "code": 200, "data": {"total": 1, "list": rows}}
                )
                return

            if self.path == "/api/invoicing/report/supplierPayableReport/search":
                ap_list = [
                    {
                        "supplierCode": "S001",
                        "supplierName": "合成厂家甲",
                        "payableAmount": 800.0,  # 净应付 = 1000 - 200
                        "balance": 200.0,  # 预付余额
                    }
                ]
                if include_zero_normal_supplier:
                    ap_list.append(
                        {
                            "supplierCode": "S002",
                            "supplierName": "合成厂家乙",
                            "payableAmount": 400.0,
                            "balance": 0.0,
                        }
                    )
                rows = ap_list if page == 1 else []
                self._send_json(
                    200, {"flag": True, "code": 200, "data": {"total": len(ap_list), "list": rows}}
                )
                return

            if self.path == "/api/invoicing/report/supplierPayableDueReport/search":
                due_list = [
                    {
                        "supplierCode": "S001",
                        "supplierName": "合成厂家甲",
                        "payableAmount": 1000.0,  # 毛应付
                        "normalAmount": 700.0,
                        "overDueAmount": 300.0,
                        "endAmount": 200.0,
                    }
                ]
                if include_zero_normal_supplier:
                    due_list.append(
                        {
                            "supplierCode": "S002",
                            "supplierName": "合成厂家乙",
                            "payableAmount": 400.0,
                            "normalAmount": 0.0,
                            "overDueAmount": 400.0,
                            "endAmount": 0.0,
                        }
                    )
                rows = due_list if page == 1 else []
                self._send_json(
                    200, {"flag": True, "code": 200, "data": {"total": len(due_list), "list": rows}}
                )
                return

            if self.path == "/api/invoicing/report/customerReceivableBillReport/search":
                if not enable_ar_bills:
                    self._send_json(404, {"flag": False, "code": 404, "msg": "not enabled"})
                    return
                from datetime import date as _d
                from datetime import timedelta as _td

                snap_d = _d.fromisoformat(str(payload.get("endDate") or "2026-12-18"))
                bill_rows = (
                    [
                        {
                            "customerCode": "C001",
                            "customerName": "合成示范便利店",
                            "businessDate": (snap_d - _td(days=10)).isoformat(),
                            "dueDate": (snap_d + _td(days=20)).isoformat(),
                            "unwriteoffAmount": 100.0,
                        },
                        {
                            "customerCode": "C001",
                            "customerName": "合成示范便利店",
                            "businessDate": (snap_d - _td(days=45)).isoformat(),
                            "dueDate": (snap_d - _td(days=15)).isoformat(),
                            "unwriteoffAmount": 95.0,
                        },
                    ]
                    if page == 1
                    else []
                )
                self._send_json(
                    200, {"flag": True, "code": 200, "data": {"total": 2, "list": bill_rows}}
                )
                return

            if self.path == "/api/invoicing/report/reportPaymentdaysSet/search":
                if not enable_ar_analysis:
                    self._send_json(404, {"flag": False, "code": 404, "msg": "not enabled"})
                    return
                pdays = (
                    [
                        {"seq": 1, "beginDay": 1, "endDay": 7, "days": "1至7天"},
                        {"seq": 2, "beginDay": 8, "endDay": 15, "days": "8至15天"},
                        {"seq": 3, "beginDay": 16, "endDay": 30, "days": "16至30天"},
                        {"seq": 4, "beginDay": 31, "endDay": None, "days": "超过31天"},
                    ]
                    if page == 1
                    else []
                )
                self._send_json(
                    200, {"flag": True, "code": 200, "data": {"total": 4, "list": pdays}}
                )
                return

            if self.path == "/api/invoicing/report/customerReceivableAnalysis/search":
                if not enable_ar_analysis:
                    self._send_json(404, {"flag": False, "code": 404, "msg": "not enabled"})
                    return
                ar_an = (
                    [
                        {
                            "customercode": "C001",
                            "customername": "合成示范便利店",
                            "receivableamount": 195.0,
                            "receivablenormalamount": 100.0 if ar_analysis_straddling else 195.0,
                            "overdueamount": 95.0 if ar_analysis_straddling else 0.0,
                            "unwriteoffamount": 0.0,
                            "amount1": 50.0,
                            "amount2": 45.0,
                            "amount3": 5.0 if ar_analysis_straddling else 100.0,
                            "amount4": 95.0 if ar_analysis_straddling else 0.0,
                        }
                    ]
                    if page == 1
                    else []
                )
                self._send_json(
                    200, {"flag": True, "code": 200, "data": {"total": 1, "list": ar_an}}
                )
                return

            if self.path == "/api/invoicing/report/supplierPayableBillReport/search":
                if not enable_ap_bills:
                    self._send_json(404, {"flag": False, "code": 404, "msg": "not enabled"})
                    return
                from datetime import date as _d
                from datetime import timedelta as _td

                snap_d = _d.fromisoformat(str(payload.get("endDate") or "2026-12-18"))
                ap_bills = (
                    [
                        {
                            "supplierCode": "S001",
                            "supplierName": "合成厂家甲",
                            "dueDate": (snap_d - _td(days=10)).isoformat(),
                            "unwriteoffAmount": 300.0,
                        },
                        {
                            "supplierCode": "S001",
                            "supplierName": "合成厂家甲",
                            "dueDate": (snap_d + _td(days=5)).isoformat(),
                            "unwriteoffAmount": 200.0,
                        },
                        {
                            "supplierCode": "S001",
                            "supplierName": "合成厂家甲",
                            "dueDate": (snap_d + _td(days=20)).isoformat(),
                            "unwriteoffAmount": 300.0,
                        },
                        {
                            "supplierCode": "S001",
                            "supplierName": "合成厂家甲",
                            "dueDate": (snap_d + _td(days=45)).isoformat(),
                            "unwriteoffAmount": 200.0,
                        },
                    ]
                    if page == 1
                    else []
                )
                self._send_json(
                    200, {"flag": True, "code": 200, "data": {"total": 4, "list": ap_bills}}
                )
                return

            if self.path == "/api/invoicing/receivable/collectionOrders/search":
                rows = (
                    [
                        {
                            "id": "CO01",
                            "billNo": "SK20261212001",
                            "businessDate": "2026-12-12",
                            "auditTime": "2026-12-12 16:00:00",
                            "status": "4",
                            "customerCode": "C001",
                            "customerName": "合成示范便利店",
                            "bankName": "建行对公户",
                            "collectionAmount": 80.0,
                            "salesUserName": "业务员甲",
                            "salesDeptName": "销售一部",
                        },
                        {
                            "id": "CO02",
                            "billNo": "SK20261212002",
                            "businessDate": "2026-12-12",
                            "status": "6",  # 作废单，必须剔除
                            "customerCode": "C001",
                            "customerName": "合成示范便利店",
                            "collectionAmount": 999.0,
                        },
                    ]
                    if page == 1
                    else []
                )
                self._send_json(
                    200, {"flag": True, "code": 200, "data": {"total": 2, "list": rows}}
                )
                return

            if self.path == "/api/invoicing/report/purchaseArrivalFlowReport/search":
                rows = (
                    [
                        {
                            "id": "PO01",
                            "businessDate": "2026-12-11",
                            "billType": "1",
                            "billNo": "CG20261211001",
                            "supplierCode": "S001",
                            "supplierName": "合成厂家甲",
                            "storageName": "一号主仓",
                            "goodsCode": "SKU001",
                            "goodsName": "合成纯净水550ml",
                            "unitName": "瓶",
                            "unitNum": 300,
                            "realTaxAmount": 360.0,
                            "taxAmount": 360.0,
                        },
                        {
                            "id": "PO02",
                            "businessDate": "2026-12-12",
                            "billType": "2",
                            "billNo": "CGT20261212001",
                            "supplierCode": "S001",
                            "supplierName": "合成厂家甲",
                            "storageName": "一号主仓",
                            "goodsCode": "SKU001",
                            "goodsName": "合成纯净水550ml",
                            "unitName": "瓶",
                            "unitNum": -20,
                            "realTaxAmount": -24.0,
                            "taxAmount": -24.0,
                        },
                        # 供应商应付款期初（billType=3），必须剔除
                        {
                            "id": "PO03",
                            "businessDate": "2026-12-12",
                            "billType": "3",
                            "billNo": "QC-S001",
                            "supplierCode": "S001",
                            "supplierName": "合成厂家甲",
                            "goodsCode": "SKU001",
                            "unitNum": 1,
                            "taxAmount": 5000.0,
                        },
                    ]
                    if page == 1
                    else []
                )
                self._send_json(
                    200, {"flag": True, "code": 200, "data": {"total": 3, "list": rows}}
                )
                return

            if self.path == "/api/fee/report/allFeeDetailReport/search":
                if forbid_fees:
                    self._send_json(403, {"flag": False, "code": 403, "msg": "无权查看费用"})
                    return
                rows = (
                    [
                        {
                            "id": "FEE01",
                            "billNo": "FY20261212001",
                            "businessDate": "2026-12-12",
                            "subjectName": "陈列费",
                            "seBillTypeName": "客户费用",
                            "taxAmount": 35.0,
                            "customerName": "合成示范便利店",
                        }
                    ]
                    if page == 1
                    else []
                )
                self._send_json(
                    200, {"flag": True, "code": 200, "data": {"total": 1, "list": rows}}
                )
                return

            if self.path == "/api/invoicing/report/storageProfitAndLossReport/search":
                if forbid_inventory_moves:
                    self._send_json(403, {"flag": False, "code": 403, "msg": "无权查看盘盈盘亏"})
                    return
                rows = (
                    [
                        {
                            "id": "PL01",
                            "billNo": "PD20261212001",
                            "businessDate": "2026-12-12",
                            "storageName": "一号主仓",
                            "goodsCode": "SKU001",
                            "goodsName": "合成纯净水550ml",
                            "brandName": "示例品牌A",
                            "unitName": "瓶",
                            "unitNum": 5,
                            "amount": 6.0,
                            "orderTypeName": "盘点盘盈",
                        },
                        {
                            "id": "PL02",
                            "billNo": "PD20261212002",
                            "businessDate": "2026-12-12",
                            "storageName": "一号主仓",
                            "goodsCode": "SKU002",
                            "goodsName": "合成薯片原味",
                            "brandName": "示例品牌B",
                            "unitName": "袋",
                            "unitNum": -2,
                            "amount": -8.0,
                            "orderTypeName": "破损盘亏",
                        },
                    ]
                    if page == 1
                    else []
                )
                self._send_json(
                    200, {"flag": True, "code": 200, "data": {"total": 2, "list": rows}}
                )
                return

            self._send_json(404, {"flag": False, "code": 404, "msg": f"unknown {self.path}"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    host, port = server.server_address
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://{host}:{port}", state


def test_haobangni_crypto_and_nonce_match_frontend_spec() -> None:
    mod = _load_hbn_module()
    assert mod._sha1_password("abc") == "a9993e364706816aba3e25717850c26c9cd0d89d"

    # PUT 登录：步长 3 秒 + JSON.stringify(form_str) + "" + path + bucket
    ts_put, nonce_put = mod.compute_hbn_nonce(
        method="PUT",
        url_path="/api/auth/login",
        body_for_sign="username=u&password=p&deviceId=d",
        user_id="",
        timestamp=1700000001,
    )
    assert ts_put == 1700000001
    expected_put = hashlib.md5(
        (
            '"username=u&password=p&deviceId=d"'
            + ""
            + "/api/auth/login"
            + str(1700000001 // 3)
        ).encode()
    ).hexdigest()
    assert nonce_put == expected_put

    # POST 查询：步长 60 秒 + 紧凑 JSON + userId + path + bucket
    payload = {"startDate": "2026-12-11", "page": 1}
    ts_post, nonce_post = mod.compute_hbn_nonce(
        method="POST",
        url_path="/api/invoicing/report/salesFlowReport/search",
        body_for_sign=payload,
        user_id="880011223344",
        timestamp=1700000123,
    )
    assert ts_post == 1700000123
    expected_post = hashlib.md5(
        (
            '{"startDate":"2026-12-11","page":1}'
            + "880011223344"
            + "/api/invoicing/report/salesFlowReport/search"
            + str(1700000123 // 60)
        ).encode()
    ).hexdigest()
    assert nonce_post == expected_post


def test_haobangni_readonly_guard_and_ssrf_blocking() -> None:
    spec = resolve_fetcher_spec("好帮你")
    assert spec.system_id == "haobangni"
    assert spec.allow_http_host is True
    assert validate_erp_host(spec, "http://erp.example.com:8001/") == "http://erp.example.com:8001"
    for bad, pattern in (
        ("file:///etc/passwd", "非法 ERP 地址协议"),
        ("javascript:alert(1)", "非法 ERP 地址协议"),
        ("http://169.254.169.254/latest/meta-data", "安全拦截"),
    ):
        with pytest.raises(ValueError, match=pattern):
            validate_erp_host(spec, bad)

    cfg = _build_ephemeral_config(
        spec,
        AutoFetchCredentials(host="http://erp.example.com:8001", account="u", password="p"),
        fetch_days=14,
    )
    assert cfg["data_source"] == "haobangni"
    assert cfg["haobangni"]["base_url"] == "http://erp.example.com:8001"

    mod = _load_hbn_module()
    client = mod.HaoBangNiClient("http://127.0.0.1:8001", "u", "p")
    for write_path in (
        "/api/invoicing/sales/salesOrders/delete",
        "/api/invoicing/sales/salesOrders/save",
        "/api/invoicing/sales/salesOrders/audit",
    ):
        with pytest.raises(mod.ReadOnlyGuardError):
            client.post_json(write_path, {})


def test_haobangni_full_8_table_fetch_refresh_pii_redaction_and_precheck(tmp_path: Path) -> None:
    server, base_url, state = _make_mock_hbn_server(expire_once_on_sales=True)
    try:
        mod = _load_hbn_module()
        out_dir = tmp_path / "fetched_hbn"

        # 1) 先验 dry-run：不写盘
        client_dry = mod.HaoBangNiClient(base_url, "demo_boss", "Secret#2026")
        dry_res = mod.run_fetch(
            client_dry,
            out_dir=out_dir,
            start_date="2026-12-11",
            end_date="2026-12-12",
            dry_run=True,
        )
        assert dry_res["ok"] is True
        assert dry_res["dry_run"] is True
        assert not (out_dir / "sales.csv").exists()

        # 2) 正式拉取（触发一次 -15001 自动 refreshToken 并完成全 8 表落盘）
        client = mod.HaoBangNiClient(base_url, "demo_boss", "Secret#2026")
        summary = mod.run_fetch(
            client,
            out_dir=out_dir,
            start_date="2026-12-11",
            end_date="2026-12-12",
            dry_run=False,
        )
        assert state["refresh_calls"] == 1
        assert summary["contract_status"] == "pass"
        assert summary["reconciliation"]["sales_vs_official_ratio"] == 1.0
        assert summary["standard_rows"] == {
            "sales": 3,
            "inventory": 2,
            "stores": 1,
            "receivables": 1,
            "payables": 1,
            "payments": 1,
            "purchases": 2,
            "fees": 1,
            "inventory_moves": 2,
        }

        # 3) 零 PII 泄露断言：所有产出文件不得包含联系人、手机号、地址、税号、银行账号或密码
        pii_tokens = [
            "绝密测试路88号",
            "绝密联系人张三",
            "13900001234",
            "91530000SECRET",
            "6222020000SECRET",
            "Secret#2026",
            "hbn-tok-",
        ]
        for fname in (
            "sales.csv",
            "inventory.csv",
            "stores.csv",
            "receivables.csv",
            "payables.csv",
            "payments.csv",
            "purchases.csv",
            "fees.csv",
            "inventory_moves.csv",
            "summary.json",
        ):
            content = (out_dir / fname).read_text(encoding="utf-8-sig")
            for tok in pii_tokens:
                assert tok not in content, f"{fname} 泄露敏感内容: {tok}"

        # 4) 库存显式 0 保留 + 仅合并正数量批次最早效期（跳过零库存旧批 2026-12-20）
        with (out_dir / "inventory.csv").open("r", encoding="utf-8-sig") as fh:
            inv_rows = list(csv.DictReader(fh))
        by_sku = {r["sku_id"]: r for r in inv_rows}
        assert by_sku["SKU001"]["expiry_date"] == "2027-01-15"
        assert by_sku["SKU001"]["available_quantity"] == "460"
        assert by_sku["SKU002"]["quantity"] == "0"

        # 5) 应付守恒：payable(1000) - prepayment(200) == balance(800)，到期列留空不造假 0
        with (out_dir / "payables.csv").open("r", encoding="utf-8-sig") as fh:
            ap_rows = list(csv.DictReader(fh))
        assert ap_rows[0]["balance"] == "800.00"
        assert ap_rows[0]["payable"] == "1000.00"
        assert ap_rows[0]["prepayment"] == "200.00"
        assert ap_rows[0]["due_7d"] == ""
        assert ap_rows[0]["overdue"] == ""

        # 6) 无损转译为 StandardPackage 并通过 precheck_package
        converted = build_standard_package_from_dealer_bundle(
            out_dir,
            tenant_id="tenant-hbn-unit",
            source_system="haobangni",
            snapshot_date_fallback="2026-12-18",
            export_date_range=("2026-12-11", "2026-12-12"),
        )
        precheck_package(converted.package)
        assert len(converted.package.tables["sales_orders"]) == 1
        assert len(converted.package.tables["returns"]) == 2
        assert len(converted.package.tables["inventory_snapshots"]) == 2
        assert len(converted.package.tables["ar_snapshots"]) == 1
        assert len(converted.package.tables["ap_snapshots"]) == 1
        assert len(converted.package.tables["payments"]) == 1
        assert len(converted.package.tables["purchase_orders"]) == 2
        assert len(converted.package.tables["fee_items"]) == 1
        assert len(converted.package.tables["inventory_moves"]) == 2
        moves_by_sku = {m["sku"]: m for m in converted.package.tables["inventory_moves"]}
        assert moves_by_sku["SKU001"]["to_warehouse"] == "一号主仓"
        assert moves_by_sku["SKU001"]["from_warehouse"] is None
        assert moves_by_sku["SKU001"]["base_qty"] == "5"
        assert moves_by_sku["SKU002"]["from_warehouse"] == "一号主仓"
        assert moves_by_sku["SKU002"]["to_warehouse"] is None
        assert moves_by_sku["SKU002"]["base_qty"] == "2"
    finally:
        server.shutdown()
        server.server_close()


def test_haobangni_graceful_degradation_and_auto_fetch_orchestration(tmp_path: Path) -> None:
    server, base_url, _state = _make_mock_hbn_server(forbid_fees=True)
    try:
        out_dir = tmp_path / "out_degrade"
        out_dir.mkdir(parents=True, exist_ok=True)
        # 预置一份过期旧 fees.csv，验证权限受限时自动清理
        (out_dir / "fees.csv").write_text(
            "doc_no,line_no,business_date,charge_type,amount\n",
            encoding="utf-8",
        )

        res = run_auto_fetch(
            "好帮你",
            tenant_id="tenant-hbn-orch",
            home_dir=tmp_path / "home",
            creds=AutoFetchCredentials(
                host=base_url,
                account="demo_boss",
                password="Secret#2026",
            ),
            start_date="2026-12-11",
            end_date="2026-12-12",
            out_dir=out_dir,
            import_to_db=False,
            repo_root=REPO_ROOT,
        )
        assert res.ok is True, res.message
        assert res.system_id == "haobangni"
        assert not (out_dir / "fees.csv").exists()
        assert any("fees_fetch_failed" in w for w in res.warnings)
        assert "Secret#2026" not in res.message
        assert "Secret#2026" not in res.fetcher_stderr_tail
    finally:
        server.shutdown()
        server.server_close()


def test_beijing_today_and_console_stream_safety() -> None:
    import io

    mod = _load_hbn_module("_test_hbn_tz_console")
    today_iso = mod._beijing_today_iso()
    assert len(today_iso) == 10
    assert today_iso[4] == "-"
    assert today_iso[7] == "-"

    # 模拟 Windows 英文 CP1252 终端输出中文与箭头符号时不崩溃
    buf = io.BytesIO()
    wrapper = io.TextIOWrapper(buf, encoding="cp1252", errors="strict")
    wrapper.reconfigure(errors="replace")
    wrapper.write("[好帮你] 2/8 正在拉取客户档案 → stores.csv\n")
    wrapper.flush()
    assert b"stores.csv" in buf.getvalue()


def test_creds_stdin_handles_windows_utf8_bom(monkeypatch: pytest.MonkeyPatch) -> None:
    """回归：Windows PowerShell 5.1 UTF-8 管道自带 BOM(\\ufeff)，--creds-stdin 必须自动兼容。"""
    import io

    mod = _load_hbn_module("_test_hbn_bom")
    bom_json = '\ufeff{"host":"http://127.0.0.1:8001","account":"u1","password":"p1"}'
    monkeypatch.setattr(sys, "stdin", io.StringIO(bom_json))
    parser = mod.build_arg_parser()
    args = parser.parse_args(["--creds-stdin"])
    base_url, username, password, _dev, days = mod._load_runtime_creds(args)
    assert base_url == "http://127.0.0.1:8001"
    assert username == "u1"
    assert password == "p1"
    assert days == 30

    # 回归：Windows 未设 PYTHONUTF8=1（默认 GBK stdin）接收 PowerShell UTF-8 BOM 原始字节流
    raw_bytes = (
        b'\xef\xbb\xbf{"host":"http://127.0.0.1:8001","account":"gbk_u","password":"p2"}'
    )
    gbk_stdin = io.TextIOWrapper(io.BytesIO(raw_bytes), encoding="gbk")
    monkeypatch.setattr(sys, "stdin", gbk_stdin)
    base_url2, username2, password2, _dev2, _days2 = mod._load_runtime_creds(args)
    assert base_url2 == "http://127.0.0.1:8001"
    assert username2 == "gbk_u"
    assert password2 == "p2"


def test_haobangni_ar_aging_overdue_and_straddling_fail_closed(tmp_path: Path) -> None:
    """验证 AR 自然账龄与合同逾期：逐单精确核算、无跨档分析对齐、跨界桶失败闭合。"""
    mod = _load_hbn_module("_test_hbn_ar_aging")

    # 1) 逐单明细精确核算：C001 余额 195.00 = 0-30(100.00) + 31-60(95.00)，合同逾期 1-30(95.00)
    srv1, url1, _ = _make_mock_hbn_server(enable_ar_bills=True)
    try:
        out1 = tmp_path / "ar_bills"
        summary1 = mod.run_fetch(
            mod.HaoBangNiClient(url1, "demo_boss", "Secret#2026"),
            out_dir=out1,
            start_date="2026-12-11",
            end_date="2026-12-12",
        )
        assert summary1["contract_status"] == "pass"
        assert summary1["reconciliation"]["enrichment"]["ar"]["aging_ready_rows"] == 1
        assert summary1["reconciliation"]["enrichment"]["ar"]["overdue_ready_rows"] == 1
        with (out1 / "receivables.csv").open("r", encoding="utf-8-sig") as fh:
            r1 = next(iter(csv.DictReader(fh)))
        assert r1["snapshot_scope"] == "full"
        assert r1["bucket_0_30"] == "100.00"
        assert r1["bucket_31_60"] == "95.00"
        assert r1["bucket_61_90"] == "0.00"
        assert r1["bucket_91_plus"] == "0.00"
        assert r1["bucket_unknown"] == "0.00"
        assert r1["credit_balance"] == "0.00"
        assert r1["overdue_1_30"] == "95.00"
        assert r1["overdue_31_60"] == "0.00"
        assert r1["overdue_61_plus"] == "0.00"
        assert r1["overdue_unknown"] == "0.00"
    finally:
        srv1.shutdown()
        srv1.server_close()

    # 2) 账龄分析无跨档（超过31天==0 且 逾期==0）：全部精确落入 0-30 与 0.00 逾期
    srv2, url2, _ = _make_mock_hbn_server(enable_ar_analysis=True, ar_analysis_straddling=False)
    try:
        out2 = tmp_path / "ar_analysis_aligned"
        mod.run_fetch(
            mod.HaoBangNiClient(url2, "demo_boss", "Secret#2026"),
            out_dir=out2,
            start_date="2026-12-11",
            end_date="2026-12-12",
        )
        with (out2 / "receivables.csv").open("r", encoding="utf-8-sig") as fh:
            r2 = next(iter(csv.DictReader(fh)))
        assert r2["bucket_0_30"] == "195.00"
        assert r2["bucket_31_60"] == "0.00"
        assert r2["overdue_1_30"] == "0.00"
        assert r2["overdue_unknown"] == "0.00"
    finally:
        srv2.shutdown()
        srv2.server_close()

    # 3) 跨界桶非零（超过31天=95.00）且未拆分逾期子桶：必须严格失败闭合（全部留空，绝不造假0）
    srv3, url3, _ = _make_mock_hbn_server(enable_ar_analysis=True, ar_analysis_straddling=True)
    try:
        out3 = tmp_path / "ar_analysis_straddling"
        mod.run_fetch(
            mod.HaoBangNiClient(url3, "demo_boss", "Secret#2026"),
            out_dir=out3,
            start_date="2026-12-11",
            end_date="2026-12-12",
        )
        with (out3 / "receivables.csv").open("r", encoding="utf-8-sig") as fh:
            r3 = next(iter(csv.DictReader(fh)))
        assert r3["bucket_0_30"] == ""
        assert r3["bucket_31_60"] == ""
        assert r3["overdue_1_30"] == ""
        assert r3["overdue_unknown"] == ""
    finally:
        srv3.shutdown()
        srv3.server_close()


def test_haobangni_ap_maturity_bill_level_and_zero_normal(tmp_path: Path) -> None:
    """验证 AP 五档到期节奏：逐单精确核算 + 全额超期/零正常精确推导。"""
    mod = _load_hbn_module("_test_hbn_ap_mat")
    srv, url, _ = _make_mock_hbn_server(enable_ap_bills=True, include_zero_normal_supplier=True)
    try:
        out_dir = tmp_path / "ap_mat"
        summary = mod.run_fetch(
            mod.HaoBangNiClient(url, "demo_boss", "Secret#2026"),
            out_dir=out_dir,
            start_date="2026-12-11",
            end_date="2026-12-12",
        )
        assert summary["contract_status"] == "pass"
        assert summary["reconciliation"]["enrichment"]["ap"]["maturity_ready_rows"] == 2
        with (out_dir / "payables.csv").open("r", encoding="utf-8-sig") as fh:
            ap_by_code = {r["supplier_code"]: r for r in csv.DictReader(fh)}
        # S001: 逐单到期 300/200/300/200，合计 1000.00
        s1 = ap_by_code["S001"]
        assert (s1["overdue"], s1["due_7d"], s1["due_30d"], s1["due_later"], s1["due_unknown"]) == (
            "300.00",
            "200.00",
            "300.00",
            "200.00",
            "0.00",
        )
        # S002: normalAmount=0, overDueAmount=400.00 -> 全额已超期，无需逐单也可精确落盘
        s2 = ap_by_code["S002"]
        assert (s2["overdue"], s2["due_7d"], s2["due_30d"], s2["due_later"], s2["due_unknown"]) == (
            "400.00",
            "0.00",
            "0.00",
            "0.00",
            "0.00",
        )
    finally:
        srv.shutdown()
        srv.server_close()


def test_haobangni_adaptive_bisection_and_resume_checkpoint(tmp_path: Path) -> None:
    """验证超页/超时自适应二分切段（7天→3天→1天）与 --resume 断点续拉（零 PII、完跑自动清盘）。"""
    mod = _load_hbn_module("_test_hbn_bisect")

    # 构造 10 天每日 1 单的销售数据（2026-12-01 ~ 2026-12-10，共 10 行）
    sales_by_date: dict[str, list[dict[str, Any]]] = {}
    for day_i in range(1, 11):
        dstr = f"2026-12-{day_i:02d}"
        sales_by_date[dstr] = [
            {
                "id": f"S-{day_i:02d}",
                "businessDate": dstr,
                "salesFlowBillType": "1",
                "salesFlowBillTypeName": "发货单",
                "billNo": f"FH202612{day_i:02d}01",
                "storageName": "一号主仓",
                "customerCode": "C001",
                "customerName": "合成示范便利店",
                "goodsCode": "SKU001",
                "goodsName": "合成纯净水550ml",
                "unitName": "瓶",
                "unitNum": 10,
                "taxPrice": 2.0,
                "taxAmount": 20.0,
                "costTaxPrice": 1.2,
                "costTaxAmount": 12.0,
                "linkmanPhone": "13900001234",
                "addr": "绝密测试路88号",
            }
        ]

    # 场景 A：>2 天区间触发超页截断 + 首段额外触发 HTTP 504，验证自动二分全量找回 10 行且零截断告警
    srv_a, url_a, state_a = _make_mock_hbn_server(
        sales_by_date=sales_by_date,
        truncate_sales_span_gt_days=2,
        fail_sales_once_for_span=("2026-12-01", "2026-12-07"),
    )
    try:
        out_a = tmp_path / "bisect_ok"
        summary_a = mod.run_fetch(
            mod.HaoBangNiClient(url_a, "demo_boss", "Secret#2026"),
            out_dir=out_a,
            start_date="2026-12-01",
            end_date="2026-12-10",
            chunk_days=7,
            max_pages=2,
            skip_extended=True,
        )
        assert summary_a["standard_rows"]["sales"] == 10
        assert not any("pagination_truncated" in w for w in summary_a["warnings"])
        assert summary_a["reconciliation"]["adaptive_bisections"]["sales"] >= 3
        assert state_a["failed_span_once"] is True
    finally:
        srv_a.shutdown()
        srv_a.server_close()

    # 场景 B：--resume 断点续拉——前 2 段后模拟 503 中断，验缓存零 PII，第 2 轮续跑并自动清盘
    out_b = tmp_path / "resume_ok"
    srv_b1, url_b1, _ = _make_mock_hbn_server(
        sales_by_date=sales_by_date,
        crash_sales_after_calls=2,
    )
    try:
        with pytest.raises(RuntimeError):
            mod.run_fetch(
                mod.HaoBangNiClient(url_b1, "demo_boss", "Secret#2026"),
                out_dir=out_b,
                start_date="2026-12-01",
                end_date="2026-12-10",
                chunk_days=3,
                skip_extended=True,
                resume=True,
            )
    finally:
        srv_b1.shutdown()
        srv_b1.server_close()

    resume_file = out_b / mod.RESUME_STATE_FILENAME
    assert resume_file.is_file()
    resume_raw = resume_file.read_text(encoding="utf-8")
    assert "13900001234" not in resume_raw
    assert "绝密测试路88号" not in resume_raw
    assert "Secret#2026" not in resume_raw
    assert "hbn-tok-" not in resume_raw
    saved_obj = json.loads(resume_raw)
    assert len(saved_obj["chunks"]) == 2

    # 重写 signature 对齐新临时端口，模拟同 ERP 地址中断后重跑恢复
    srv_b2, url_b2, state_b2 = _make_mock_hbn_server(sales_by_date=sales_by_date)
    try:
        new_sig = hashlib.sha256(
            f"{url_b2}|2026-12-01|2026-12-10|3|{mod.DEFAULT_MAX_PAGES}".encode()
        ).hexdigest()[:24]
        saved_obj["signature"] = new_sig
        resume_file.write_text(json.dumps(saved_obj, ensure_ascii=False), encoding="utf-8")

        summary_b = mod.run_fetch(
            mod.HaoBangNiClient(url_b2, "demo_boss", "Secret#2026"),
            out_dir=out_b,
            start_date="2026-12-01",
            end_date="2026-12-10",
            chunk_days=3,
            skip_extended=True,
            resume=True,
        )
        assert summary_b["standard_rows"]["sales"] == 10
        # 共 4 段（1-3, 4-6, 7-9, 10-10），前 2 段命中缓存，故仅向服务器发 2 次 sales 请求
        assert state_b2["sales_calls"] == 2
        assert not resume_file.exists()
    finally:
        srv_b2.shutdown()
        srv_b2.server_close()
