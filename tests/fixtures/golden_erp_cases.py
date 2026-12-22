"""10 类财务可手算黄金样例（全部合成数据，金额单位：元，测试里转 cents）。

每个样例给出：标准包片段 + 手算期望值。任何一条对不上都说明口径漂移，
必须停下来查，不允许"调期望值凑绿"。
"""

from __future__ import annotations

from typing import Any


def base_manifest(tenant: str, case: str) -> dict[str, Any]:
    return {
        "tenant_id": tenant,
        "batch_hash": f"golden-{case}",
        "data_cutoff_at": "2026-11-24T23:59:59+08:00",
        "exporter_name": "golden-fixture",
    }


def cust(code: str, name: str, role: str = "terminal", **kw: Any) -> dict[str, Any]:
    return {"external_code": code, "name": name, "customer_role": role, **kw}


def prod(sku: str, name: str, cat: str, cost: str | None = None) -> dict[str, Any]:
    r: dict[str, Any] = {"sku": sku, "name": name, "base_category": cat}
    if cost is not None:
        r["unit_cost"] = cost
    return r


def so(doc: str, date: str, cust_name: str, **kw: Any) -> dict[str, Any]:
    return {"doc_no": doc, "business_date": date, "customer_name": cust_name, **kw}


def sol(doc: str, sku: str, tq: str, tp: str, bq: str, **kw: Any) -> dict[str, Any]:
    return {
        "doc_no": doc, "sku": sku, "trade_unit": "箱", "trade_qty": tq,
        "trade_unit_price": tp, "base_unit": "瓶", "base_qty": bq, **kw,
    }


# ── 样例 1：拆单（一单拆两张出库）─────────────────────────────
CASE_01_SPLIT = {
    "tables": {
        "customers": [cust("C1", "拆单便利店")],
        "products": [prod("A", "商品A", "乳品", "50.00"), prod("B", "商品B", "饮料", "20.00")],
        "sales_orders": [so("S-101", "2026-11-02", "拆单便利店")],
        "sales_order_lines": [
            sol("S-101", "A", "2", "100.00", "24"),   # 200.00
            sol("S-101", "B", "1", "30.00", "12"),    #  30.00
        ],
    },
    "expect_net_sales_cents": 230_00,  # 手算：200 + 30 = 230.00 元
}

# ── 样例 2：整单全退 ─────────────────────────────────────────
CASE_02_FULL_RETURN = {
    "tables": {
        "customers": [cust("C1", "退货超市")],
        "products": [prod("A", "商品A", "乳品", "50.00")],
        "sales_orders": [so("S-102", "2026-11-03", "退货超市")],
        "sales_order_lines": [sol("S-102", "A", "5", "100.00", "60")],  # 500.00
        "returns": [{"doc_no": "R-102", "business_date": "2026-11-05",
                     "customer_name": "退货超市"}],
        "return_lines": [{"doc_no": "R-102", "sku": "A", "trade_unit": "箱", "trade_qty": "5",
                          "trade_unit_price": "100.00", "base_unit": "瓶",
                          "base_qty": "60"}],                            # 500.00
    },
    "expect_net_sales_cents": 0,  # 手算：500 - 500 = 0
}

# ── 样例 3：跨期红冲 ─────────────────────────────────────────
CASE_03_CROSS_PERIOD_REVERSAL = {
    "tables": {
        "customers": [cust("C1", "红冲客户")],
        "products": [prod("A", "商品A", "乳品", "50.00")],
        "sales_orders": [
            so("S-103", "2026-10-15", "红冲客户"),
            so("S-103R", "2026-11-06", "红冲客户", is_reversal=True),
        ],
        "sales_order_lines": [
            sol("S-103", "A", "2", "100.00", "24"),    # 10 月 +200.00
            sol("S-103R", "A", "2", "100.00", "24"),   # 11 月红冲 -200.00
        ],
    },
    "expect_oct_net_cents": 200_00,    # 手算：10 月 +200.00
    "expect_nov_net_cents": -200_00,   # 手算：11 月 -200.00（红冲按业务日归 11 月）
}

# ── 样例 4：跨品搭赠 ─────────────────────────────────────────
CASE_04_FREE_GIFT = {
    "tables": {
        "customers": [cust("C1", "搭赠客户")],
        "products": [prod("A", "商品A", "乳品", "50.00"), prod("G", "赠品G", "饮料")],
        "sales_orders": [so("S-104", "2026-11-07", "搭赠客户")],
        "sales_order_lines": [
            sol("S-104", "A", "1", "100.00", "12"),                          # 100.00
            sol("S-104", "G", "1", "99.99", "1", is_free_gift=True, gift_promo_id=1),
        ],
    },
    "expect_net_sales_cents": 100_00,  # 手算：赠品不计，净销售 = 100.00
}

# ── 样例 5：箱瓶混开 ─────────────────────────────────────────
CASE_05_MIXED_UNITS = {
    "tables": {
        "customers": [cust("C1", "混开客户")],
        "products": [prod("A", "商品A", "乳品", "50.00")],
        "sales_orders": [
            so("S-105", "2026-11-08", "混开客户"),
            so("S-106", "2026-11-08", "混开客户"),
        ],
        "sales_order_lines": [
            sol("S-105", "A", "1", "120.00", "12"),   # 整箱 120.00（1箱=12瓶）
            {"doc_no": "S-106", "sku": "A", "trade_unit": "瓶", "trade_qty": "36",
             "trade_unit_price": "10.00", "base_unit": "瓶", "base_qty": "36"},  # 散瓶 360.00
        ],
    },
    "expect_net_sales_cents": 480_00,  # 手算：120 + 360 = 480.00
}

# ── 样例 6：总部统配（开票给总部，送货到门店）─────────────────
CASE_06_HQ_BILLING = {
    "tables": {
        "customers": [
            cust("HQ1", "便利连锁总部", "chain_hq"),
            cust("S1", "总部旗下门店", "terminal"),
        ],
        "products": [prod("A", "商品A", "乳品", "50.00")],
        "sales_orders": [
            so("S-107", "2026-11-09", "便利连锁总部", delivery_store_name="总部旗下门店"),
        ],
        "sales_order_lines": [sol("S-107", "A", "1", "100.00", "12")],
    },
    "expect_net_sales_cents": 100_00,          # 手算：净销售 100.00（只记一次）
    "expect_terminal_only_cents": 0,           # 手算：开票方是总部，终端口径为 0
}

# ── 样例 7：跨仓占用 ─────────────────────────────────────────
CASE_07_CROSS_WAREHOUSE = {
    "tables": {
        "customers": [cust("C1", "占位客户")],
        "products": [prod("A", "商品A", "乳品", "5.00")],
        "warehouses": [
            {"name": "主仓", "warehouse_type": "main"},
            {"name": "车仓1", "warehouse_type": "van"},
        ],
        "inventory_snapshots": [
            {"snapshot_date": "2026-11-24", "warehouse_name": "主仓", "sku": "A",
             "on_hand": "10", "allocated": "4"},
            {"snapshot_date": "2026-11-24", "warehouse_name": "车仓1", "sku": "A",
             "on_hand": "20", "allocated": "0"},
        ],
    },
    "expect_inventory_cents": 150_00,  # 手算：(10+20) × 5.00 = 150.00
}

# ── 样例 8：一收多单 ─────────────────────────────────────────
CASE_08_ONE_PAYMENT_MULTI_ORDER = {
    "tables": {
        "customers": [cust("C1", "回款客户")],
        "products": [prod("A", "商品A", "乳品", "50.00")],
        "sales_orders": [
            so("S-108a", "2026-11-10", "回款客户"),
            so("S-108b", "2026-11-11", "回款客户"),
        ],
        "sales_order_lines": [
            sol("S-108a", "A", "1", "120.00", "12"),
            sol("S-108b", "A", "1", "180.00", "12"),
        ],
        "payments": [{"doc_no": "P-108", "business_date": "2026-11-15",
                      "customer_name": "回款客户", "amount": "300.00"}],
        "payment_allocations": [
            {"payment_doc_no": "P-108", "order_doc_no": "S-108a", "amount": "120.00"},
            {"payment_doc_no": "P-108", "order_doc_no": "S-108b", "amount": "180.00"},
        ],
        "ar_snapshots": [{"snapshot_date": "2026-11-24", "customer_name": "回款客户",
                          "snapshot_scope": "full",
                          "balance": "0.00"}],
    },
    "expect_allocation_sum_cents": 300_00,  # 手算：120 + 180 = 300.00 = 收款额
    "expect_ar_cents": 0,
}

# ── 样例 9：缺成本 / 无账期降级 ───────────────────────────────
CASE_09_MISSING_COST_DEGRADE = {
    "tables": {
        "customers": [cust("C1", "降级客户")],  # payment_term_days 缺失 -> 必须留 NULL
        "products": [prod("NC", "无成本品", "乳品")],  # unit_cost 缺失
        "sales_orders": [so("S-109", "2026-11-12", "降级客户")],
        "sales_order_lines": [sol("S-109", "NC", "1", "200.00", "12")],
    },
    "expect_net_sales_cents": 200_00,
    "expect_gp1_cents": 200_00,       # 手算：成本缺失行按 NULL 处理，不估 0 成本以外的值
    "expect_missing_cost_lines": 1,   # 缺成本行单列披露
}

# ── 样例 10：二批商混入剥离 ───────────────────────────────────
CASE_10_SUB_DISTRIBUTOR_EXCLUDE = {
    "tables": {
        "customers": [
            cust("T1", "终端小店", "terminal"),
            cust("SD1", "下游二批商", "sub_distributor"),
        ],
        "products": [prod("A", "商品A", "乳品", "50.00")],
        "sales_orders": [
            so("S-110a", "2026-11-13", "终端小店"),
            so("S-110b", "2026-11-13", "下游二批商"),
        ],
        "sales_order_lines": [
            sol("S-110a", "A", "1", "100.00", "12"),   # 终端 100.00
            sol("S-110b", "A", "7", "100.00", "84"),   # 二批 700.00
        ],
    },
    "expect_all_net_cents": 800_00,       # 手算：全口径 800.00
    "expect_terminal_only_cents": 100_00,  # 手算：分群基线剥离二批后 100.00
}

ALL_CASES = {
    "01_split": CASE_01_SPLIT,
    "02_full_return": CASE_02_FULL_RETURN,
    "03_cross_period_reversal": CASE_03_CROSS_PERIOD_REVERSAL,
    "04_free_gift": CASE_04_FREE_GIFT,
    "05_mixed_units": CASE_05_MIXED_UNITS,
    "06_hq_billing": CASE_06_HQ_BILLING,
    "07_cross_warehouse": CASE_07_CROSS_WAREHOUSE,
    "08_one_payment_multi_order": CASE_08_ONE_PAYMENT_MULTI_ORDER,
    "09_missing_cost_degrade": CASE_09_MISSING_COST_DEGRADE,
    "10_sub_distributor_exclude": CASE_10_SUB_DISTRIBUTOR_EXCLUDE,
}
