"""好帮你流水折让/退货成本映射、待核完整度核查与自动模式 BYOK 对话分流回归测试。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

from shangmao.api import ai_advisor, cloud_advisor
from shangmao.api.advisor_router import route_advisor_message, should_auto_fallback_to_byok

REPO_ROOT = Path(__file__).resolve().parents[2]
FETCHER_PATH = REPO_ROOT / "fetchers" / "haobangni" / "haobangni_auto_refresh.py"
pytestmark = pytest.mark.unit


def _load_hbn_mod(mod_name: str = "_test_hbn_flow_regressions") -> Any:
    spec = importlib.util.spec_from_file_location(mod_name, str(FETCHER_PATH))
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_haobangni_transform_sales_positive_discount_zero_gift_and_return_cost() -> None:
    """正向折扣单不阻断退货覆盖，0元赠品保留0成本，独立退货按销售额减毛利还原正数退货成本。"""
    hbn = _load_hbn_mod()
    goods_idx = {
        "SKU01": {"unit": "箱", "category": "饮品", "brand": "合成品牌", "name": "合成饮品A"}
    }
    raw_flow = [
        # 1) 正常发货行：未给 costAmount，taxAmount=100, profitAmount=20 -> cost_amount=80.00
        {
            "id": "F1",
            "salesFlowBillType": "1",
            "businessDate": "2026-12-10",
            "billNo": "XS20261210001",
            "customerCode": "C01",
            "customerName": "合成便利店甲",
            "goodsCode": "SKU01",
            "goodsName": "合成饮品A",
            "baseUnit": "箱",
            "baseNum": 4,
            "taxAmount": 100.0,
            "profitAmount": 20.0,
        },
        # 2) 0 元 0 成本赠品行：保留显式 0.00 成本
        {
            "id": "F2",
            "salesFlowBillType": "1",
            "businessDate": "2026-12-10",
            "billNo": "XS20261210001",
            "customerCode": "C01",
            "customerName": "合成便利店甲",
            "goodsCode": "SKU01",
            "goodsName": "合成饮品A",
            "baseUnit": "箱",
            "baseNum": 1,
            "taxAmount": 0.0,
            "costAmount": 0.0,
            "profitAmount": 0.0,
        },
        # 3) 正向 0 数量折扣行（billType=4, taxAmount > 0）：return_amount=0.00 与 0 成本
        {
            "id": "F3",
            "salesFlowBillType": "4",
            "businessDate": "2026-12-11",
            "billNo": "ZK20261211001",
            "customerCode": "C01",
            "customerName": "合成便利店甲",
            "goodsCode": "SKU01",
            "goodsName": "合成饮品A",
            "baseUnit": "箱",
            "baseNum": 0,
            "taxAmount": 15.0,
            "costAmount": 0.0,
            "profitAmount": 0.0,
        },
        # 4) 售后退货行（billType=3, taxAmount=-14.00, profitAmount=-7.62）：退货成本 6.38
        {
            "id": "F4",
            "salesFlowBillType": "3",
            "businessDate": "2026-12-12",
            "billNo": "TH20261212001",
            "customerCode": "C01",
            "customerName": "合成便利店甲",
            "goodsCode": "SKU01",
            "goodsName": "合成饮品A",
            "baseUnit": "箱",
            "baseNum": -1,
            "taxAmount": -14.0,
            "costAmount": 0.0,
            "profitAmount": -7.62,
        },
    ]
    rows, _stats = hbn.transform_sales(raw_flow, goods_index=goods_idx)
    assert len(rows) == 4
    by_line = {r["order_id"]: r for r in rows}

    assert rows[0]["cost_amount"] == "80.00"
    assert rows[1]["amount"] == "0.00"
    assert rows[1]["cost_amount"] == "0.00"

    disc_row = by_line["ZK20261211001"]
    assert disc_row["quantity"] == "0"
    assert disc_row["amount"] == "15.00"
    assert disc_row["return_amount"] == "0.00"
    assert disc_row["return_quantity"] == "0"
    assert disc_row["cost_amount"] == "0.00"

    ret_row = by_line["TH20261212001"]
    assert ret_row["amount"] == "-14.00"
    assert ret_row["cost_amount"] == "6.38"


def test_haobangni_transform_inventory_zero_stock_preserves_zero_book_value() -> None:
    """零库存且 ERP 成本额为 0 的商品保留显式 total_value='0.00'，不误判为缺成本。"""
    hbn = _load_hbn_mod("_test_hbn_inv_zero")
    inv = hbn.transform_inventory(
        [
            {
                "storageName": "主仓",
                "goodsCode": "SKU_Z",
                "goodsName": "合成零库存品",
                "existingNum": 0,
                "usableNum": 0,
                "costPrice": 0,
                "costAmount": 0,
            }
        ],
        goods_index={},
        expiry_index={},
        snapshot_date="2026-12-18",
    )
    assert len(inv) == 1
    assert inv[0]["quantity"] == "0"
    assert inv[0]["total_value"] == "0.00"
    assert inv[0]["unit_cost"] == "0.00"


def test_pending_data_audit_routing_and_byok_conversational_fallback_rules() -> None:
    """待核原因核查走本机 0 积分确定性审计；开放式对话允许走 BYOK，纯查数与受限指令禁止走 BYOK。"""
    r_pending = route_advisor_message(
        "有大量的数据待核是怎么回事，数据没有拉完吗？",
        intent="overview",
    )
    assert r_pending.decision == "local_free"
    assert r_pending.reason == "pending_data_audit"
    assert r_pending.force_local_fact is True
    assert r_pending.forbid_polish is True
    assert should_auto_fallback_to_byok("有大量的数据待核是怎么回事？", r_pending) is False

    assert ai_advisor.classify_advisor_intent("我们目前最大的问题是什么？") == (
        "business_health_diagnosis"
    )
    r_open_no_waiver = route_advisor_message(
        "我们目前最大的问题是什么？",
        intent="business_health_diagnosis",
        cloud_sensitive_signal_waiver=False,
    )
    assert should_auto_fallback_to_byok("我们目前最大的问题是什么？", r_open_no_waiver) is False

    r_open = route_advisor_message(
        "我们目前最大的问题是什么？",
        intent="business_health_diagnosis",
        cloud_sensitive_signal_waiver=True,
    )
    assert r_open.decision == "local_free"
    assert should_auto_fallback_to_byok("我们目前最大的问题是什么？", r_open) is True

    r_lookup = route_advisor_message("本月净销售额是多少？", intent="overview")
    assert r_lookup.decision == "local_free"
    assert should_auto_fallback_to_byok("本月净销售额是多少？", r_lookup) is False

    r_list = route_advisor_message("前十名门店销售排行名单", intent="top_products_customers")
    assert r_list.decision == "local_free"
    assert should_auto_fallback_to_byok("前十名门店销售排行名单", r_list) is False

    r_local_only = route_advisor_message("只用本地，帮我看看整体情况", intent="overview")
    assert should_auto_fallback_to_byok("只用本地，帮我看看整体情况", r_local_only) is False


def test_sanitize_question_for_byok_strips_entities_numbers_and_sensitive_terms() -> None:
    """发往客户自配 BYOK 的提问焦点必须彻底剥离门店真名、引号专名、金额数字与未豁免敏感词。"""
    sanitized = cloud_advisor._sanitize_question_for_byok(
        "帮我看看松林超市和「星河便利店」卖了 ¥12,500.80、退货率 18.5% 为什么毛利这么低？",
        {"STORE_01": "松林超市"},
        allow_sensitive_terms=False,
    )
    assert "{{STORE_01}}" in sanitized
    assert "松林超市" not in sanitized
    assert "星河便利店" not in sanitized
    assert "12,500" not in sanitized
    assert "18.5" not in sanitized
    assert "毛利" not in sanitized


def test_make_engine_disables_psycopg_server_prepared_threshold(monkeypatch) -> None:
    """psycopg3 连接引擎必须显式置 prepare_threshold=None，防第 11 次复用退化为慢 generic plan。"""
    from shangmao.db import engine as db_engine

    captured: dict[str, object] = {}

    def _fake_create_engine(url: str, **kwargs: object) -> str:
        captured["url"] = url
        captured.update(kwargs)
        return "dummy_engine"

    monkeypatch.setattr(db_engine, "create_engine", _fake_create_engine)
    res = db_engine.make_engine("postgresql+psycopg://smb_app:pw@127.0.0.1:5433/shangmao")
    assert res == "dummy_engine"
    assert captured["connect_args"] == {"prepare_threshold": None}
